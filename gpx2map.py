"""GPX to landscape PDF, with bounded page-at-a-time rendering."""
import argparse
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading

import requests
from PIL import Image, ImageDraw, ImageFont

from map_plan import (
    DEFAULT_LIMITS, GPX2MapError, ResourceLimitError, Settings,
    PAPER_MM, paper_pixels, TARGET_WIDTH, TARGET_HEIGHT, ZOOM_LEVEL, calculate_grids, inspect_gpx,
    is_point_in_box, is_segment_intersecting_grid, latlon_to_tile, parse_gpx,
    plan_pdf, tile_bounds, tile_to_latlon,
)
from tile_store import MAP_URLS, TileDownloadError, download_tile
from pdf_output import PDFOutput, PDFPacker
from magnetic_north import MagneticGrid, MagneticNorthError, SPACING_OPTIONS_M, calculate_declination
from mgrs_grid import MGRSGrid, SPACING_OPTIONS_M as MGRS_SPACING_OPTIONS_M

# One render at a time per server process; sessions keep their own immutable plan.
_RENDER_SLOT = threading.BoundedSemaphore(1)


@dataclass(frozen=True)
class Progress:
    stage: str
    page: int
    pages: int
    tiles: int
    total_tiles: int


def parse_declination(value):
    """Parse signed decimal or degree/minute notation; east is positive."""
    text = str(value).strip().replace('−', '-')
    if '°' not in text:
        result = float(text)
    else:
        match = re.fullmatch(r'([+-]?\d+(?:\.\d+)?)\s*°\s*(\d+(?:\.\d+)?)\s*[\'′]?', text)
        if not match or float(match[2]) >= 60:
            raise GPX2MapError('偏角の度分表記が不正です。')
        result = (abs(float(match[1])) + float(match[2]) / 60) * (-1 if match[1].startswith('-') else 1)
    if not math.isfinite(result) or abs(result) > 180:
        raise GPX2MapError('偏角の値が不正です。')
    return result


def build_map_image(grid_x, grid_y, page_w_tiles, page_h_tiles, map_type, session=None,
                    *, target_size=(TARGET_WIDTH, TARGET_HEIGHT), cache_dir=None, tile_callback=None):
    """Composite tiles directly into print resolution, without a tile-size mosaic."""
    width, height = target_size
    image = Image.new('RGBA', target_size, 'white')
    x0, x1, y0, y1 = tile_bounds(grid_x, grid_y, page_w_tiles, page_h_tiles)
    try:
        for y in range(y0, y1):
            for x in range(x0, x1):
                tile = download_tile(x, y, ZOOM_LEVEL, map_type, session=session, cache_dir=cache_dir)
                try:
                    left = round((x - grid_x) / page_w_tiles * width)
                    right = round((x + 1 - grid_x) / page_w_tiles * width)
                    top = round((y - grid_y) / page_h_tiles * height)
                    bottom = round((y + 1 - grid_y) / page_h_tiles * height)
                    resized = tile.resize((max(1, right - left), max(1, bottom - top)), Image.Resampling.LANCZOS)
                    try:
                        image.paste(resized, (left, top))
                    finally:
                        resized.close()
                finally:
                    tile.close()
                if tile_callback is not None:
                    tile_callback(x, y)
        return image
    except BaseException:
        image.close()
        raise


def draw_magnetic_lines(image, magnetic_grid, grid_x, grid_y, page_w_tiles, page_h_tiles):
    """Composite faint magnetic lines inside the map, before routes and legends."""
    with Image.new('RGBA', image.size, (0, 0, 0, 0)) as overlay:
        draw = ImageDraw.Draw(overlay)
        for segment in magnetic_grid.segments(grid_x, grid_y, page_w_tiles, page_h_tiles, image.size):
            draw.line(segment, fill=(65, 100, 145, 80), width=2)
        image.alpha_composite(overlay)


def angular_step(seconds_per_pixel):
    """Aim for at least 25 mm between lines at 300 dpi."""
    return next(step for step in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
                if step >= 300 * seconds_per_pixel)


def coordinate_label(seconds, longitude):
    positive, negative = 'EW' if longitude else 'NS'
    degrees, rest = divmod(abs(seconds), 3600)
    minutes, seconds_part = divmod(rest, 60)
    suffix = f'{seconds_part:02d}″' if seconds_part else ''
    return f'{degrees}°{minutes:02d}′{suffix}{positive if seconds >= 0 else negative}'


def draw_latlon_lines(image, plan, gx, gy):
    """Use integer arcseconds and a common reference latitude across sheets."""
    width, height = plan.page_w_tiles, plan.page_h_tiles
    north, west = tile_to_latlon(gx, gy)
    south, east = tile_to_latlon(gx + width, gy + height)
    arcsec_per_tile = 360 * 3600 / 2**ZOOM_LEVEL
    cosine = math.cos(math.radians(plan.reference_latitude))
    labels = []
    with Image.new('RGBA', image.size) as overlay:
        draw = ImageDraw.Draw(overlay)
        for longitude, low, high, resolution in (
            (True, west, east, arcsec_per_tile * width / image.width),
            (False, south, north, arcsec_per_tile * cosine * height / image.height),
        ):
            step = angular_step(resolution)
            start = math.ceil(low * 3600 / step) * step
            for value in range(start, math.floor(high * 3600) + 1, step):
                if longitude:
                    x, _ = latlon_to_tile(0, value / 3600)
                    pos = round((x - gx) * image.width / width)
                    line = (pos, 0, pos, image.height)
                else:
                    _, y = latlon_to_tile(value / 3600, 0)
                    pos = round((y - gy) * image.height / height)
                    line = (0, pos, image.width, pos)
                draw.line(line, fill=(15, 80, 118, 115), width=2)
                labels.append((longitude, pos, coordinate_label(value, longitude)))
        image.alpha_composite(overlay)
    return labels


def draw_frame_labels(page, labels, margin, reserved=()):
    """Align with the grid, skipping individual sides blocked by legends or other labels."""
    font = ImageFont.truetype(str(Path(__file__).parent / 'assets/NotoSansJP-Regular.otf'), 28)
    # Keep at least 5 mm from the paper edge, and 1 mm inside the map.
    edge = max(60, margin + 12)
    occupied = [(x + margin, y + margin, r + margin, b + margin) for x, y, r, b in reserved]

    def place(image, x, y):
        right, bottom = x + image.width, y + image.height
        if min(x, y, page.width - right, page.height - bottom) < edge:
            return
        if any(x < r + 8 and right > l - 8 and y < b + 8 and bottom > t - 8
               for l, t, r, b in occupied):
            return
        page.paste(image, (x, y), image)
        occupied.append((x, y, right, bottom))

    for longitude, pos, text in labels:
        size = math.ceil(font.getlength(text)) + 12
        start = pos + margin - size // 2
        with Image.new('RGBA', (size, 44)) as label:
            ImageDraw.Draw(label).text((size // 2, 22), text, font=font, anchor='mm',
                                       fill='#123f56', stroke_width=3, stroke_fill='white')
            if longitude:
                for y in (edge, page.height - edge - label.height):
                    place(label, start, y)
            else:
                with label.transpose(Image.Transpose.ROTATE_90) as rotated:
                    for x in (edge, page.width - edge - rotated.width):
                        place(rotated, x, start)


def draw_mgrs_lines(image, mgrs_grid, grid_x, grid_y, page_w_tiles, page_h_tiles):
    """Draw projected MGRS lines and intersection references below GPX/legends."""
    north, west = tile_to_latlon(grid_x, grid_y)
    south, east = tile_to_latlon(grid_x + page_w_tiles, grid_y + page_h_tiles)
    center_lat, center_lon = tile_to_latlon(grid_x + page_w_tiles / 2, grid_y + page_h_tiles / 2)
    # At least ~180px between intersection labels, without dropping grid lines.
    ground_width = page_w_tiles * 2 * math.pi * 6378137 * math.cos(math.radians(center_lat)) / 2**ZOOM_LEVEL
    label_step = 1000
    while label_step / ground_width * image.width < 180:
        label_step *= 10
    font = ImageFont.truetype(str(Path(__file__).parent / 'assets/NotoSansJP-Regular.otf'), 22)
    def pixel(point):
        tx, ty = latlon_to_tile(point[1], point[0])
        return ((tx - grid_x) / page_w_tiles * image.width,
                (ty - grid_y) / page_h_tiles * image.height)
    labels = []
    try:
        with Image.new('RGBA', image.size, (0, 0, 0, 0)) as overlay:
            draw = ImageDraw.Draw(overlay)
            for kind, geometry, value in mgrs_grid.features((west, south, east, north), label_step):
                if kind == 'line':
                    draw.line(tuple(pixel(point) for point in geometry),
                              fill=(70, 65, 60, 140 if value else 95), width=3 if value else 2)
                else:
                    labels.append((pixel(geometry), value))
            image.alpha_composite(overlay)
        draw = ImageDraw.Draw(image)
        occupied = []
        for (x, y), reference in labels:
            position = (x + 5, y - 5)
            box = draw.textbbox(position, reference, font=font, anchor='lb', stroke_width=2)
            if box[0] < 0 or box[1] < 0 or box[2] >= image.width or box[3] >= image.height:
                continue
            if any(box[0] < b[2] + 8 and box[2] + 8 > b[0] and box[1] < b[3] + 8 and box[3] + 8 > b[1] for b in occupied):
                continue
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=(70, 65, 60, 255))
            draw.text(position, reference, font=font, anchor='lb', fill=(70, 65, 60, 255),
                      stroke_width=2, stroke_fill='white')
            occupied.append(box)
        spacing = f'{mgrs_grid.spacing_m // 1000}km' if mgrs_grid.spacing_m >= 1000 else f'{mgrs_grid.spacing_m}m'
        legend = [f'MGRS / WGS84 / {spacing}', f'中央: {mgrs_grid.reference(center_lat, center_lon)}',
                  '交点: 東距・北距の順']
        width = max(draw.textlength(line, font=font) for line in legend)
        left = image.width - width - 40
        draw.rectangle((left, 20, image.width - 20, 130), fill='white', outline=(200, 200, 200))
        for index, line in enumerate(legend):
            draw.text((left + 10, 30 + index * 30), line, font=font, anchor='lt', fill=(70, 65, 60))
    except Exception as error:
        raise GPX2MapError(f'MGRSグリッドを描画できませんでした: {error}') from error


def draw_track_and_credits(image, tracks_points, grid_x, grid_y, page_w_tiles, page_h_tiles, scale_factor=1.0, page_margin_mm=5.0, magnetic_info=None, *, paper='A4'):
    """
    画像上にGPXの軌跡と国土地理院のクレジットおよび縮尺（スケールバー）を描画する。
    """
    draw = ImageDraw.Draw(image)
    img_w, img_h = image.size
    printable_width_mm = PAPER_MM[paper][0] - 2 * page_margin_mm
    
    # GPX軌跡の描画
    # すべてのセグメントごとに線を描く
    for segment in tracks_points:
        points_px = []
        for lat, lon in segment:
            tx, ty = latlon_to_tile(lat, lon, ZOOM_LEVEL)
            # 画像サイズへのマッピング
            px = (tx - grid_x) / page_w_tiles * img_w
            py = (ty - grid_y) / page_h_tiles * img_h
            points_px.append((px, py))
            
        if len(points_px) >= 2:
            # 軌跡を描画: 赤色 (255, 0, 0, 200), 太さ 6px
            # joint="round" で角を丸くして滑らかにする
            draw.line(points_px, fill=(230, 10, 10, 220), width=6, joint="round")
        elif len(points_px) == 1:
            # ポイントが1つだけの場合は円を描画
            px, py = points_px[0]
            draw.ellipse([px-5, py-5, px+5, py+5], fill=(230, 10, 10, 220))
            
    # 日本語フォントの読み込みを試行
    font_large = None
    font_medium = None
    local_font_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
    font_paths = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "NotoSansJP-Regular.otf"),
        os.path.join(local_font_dir, "NotoSansJP-Regular.otf"),
        os.path.join(local_font_dir, "NotoSansJP-Regular.ttf"),
        "C:\\Windows\\Fonts\\msgothic.ttc",
        "C:\\Windows\\Fonts\\msmincho.ttc",
        "C:\\Windows\\Fonts\\meiryo.ttc"
    ]
    for fp in font_paths:
        if os.path.exists(fp):
            try:
                font_large = ImageFont.truetype(fp, 36)
                font_medium = ImageFont.truetype(fp, 28)
                break
            except Exception:
                pass
                
    if font_large is None:
        raise GPX2MapError('日本語フォントを読み込めません。assetsのフォントを配置し直してください。')

    reserved = []
    if magnetic_info is not None:
        lines = magnetic_info.legend_lines()
        line_height = 42
        text_width = max(draw.textlength(line, font=font_medium) for line in lines)
        reserved.append((20, 20, 40 + text_width, 30 + line_height * len(lines)))
        draw.rectangle(reserved[-1],
                       fill=(255, 255, 255, 255), outline=(200, 200, 200, 255))
        for index, line in enumerate(lines):
            draw.text((30, 25 + index * line_height), line,
                      fill=(50, 50, 50, 255), font=font_medium, anchor='lt')
        
    # 右下の出典クレジットの描画
    credit_text = "地図：国土地理院"
    
    # テキストサイズを取得して右下に配置
    # Pillowのバージョン差異に対応
    try:
        left, top, right, bottom = draw.textbbox((0, 0), credit_text, font=font_large)
        text_w = right - left
        text_h = bottom - top
    except AttributeError:
        # 古いPillow用のフォールバック
        text_w, text_h = draw.textsize(credit_text, font=font_large)
        
    margin = 20
    rect_padding = 10
    
    # クレジットテキストの座標
    tx = img_w - text_w - margin - rect_padding
    ty = img_h - text_h - margin - rect_padding
    
    # クレジット背景の白い半透明四角形
    bg_coords = [
        tx - rect_padding, 
        ty - rect_padding, 
        img_w - margin, 
        img_h - margin
    ]
    draw.rectangle(bg_coords, fill=(255, 255, 255, 180), outline=(200, 200, 200, 255), width=1)
    
    # クレジットテキスト描画
    draw.text((tx, ty), credit_text, fill=(50, 50, 50, 255), font=font_large, anchor="lt")

    # 左下の縮尺とスケールバーの算出と描画
    # 縮尺比率の算出
    scale_denom = int(round(25000.0 / scale_factor))
    scale_text = f"1:{scale_denom:,}"
    
    # 1ピクセルあたりの地上距離（メートル）
    target_width_m = (printable_width_mm / 1000.0) * scale_denom
    pixel_ground_meter = target_width_m / img_w
    
    # 適切なスケールバーの距離の選択 (目標: 300px程度の長さ)
    candidates = [10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000]
    best_candidate = candidates[0]
    min_diff = float('inf')
    for c in candidates:
        w_px = c / pixel_ground_meter
        if 150 <= w_px <= 500:
            diff = abs(w_px - 300)
            if diff < min_diff:
                min_diff = diff
                best_candidate = c
        else:
            diff = abs(w_px - 300)
            if diff < min_diff:
                min_diff = diff
                best_candidate = c
                
    bar_px = best_candidate / pixel_ground_meter
    
    if best_candidate >= 1000:
        bar_text = f"{best_candidate / 1000:.0f} km" if best_candidate % 1000 == 0 else f"{best_candidate / 1000:.1f} km"
    else:
        bar_text = f"{best_candidate} m"
        
    # テキストサイズ等の取得
    try:
        left, top, right, bottom = draw.textbbox((0, 0), scale_text, font=font_large)
        scale_w = right - left
        scale_h = bottom - top
    except AttributeError:
        scale_w, scale_h = draw.textsize(scale_text, font=font_large)
        
    try:
        left, top, right, bottom = draw.textbbox((0, 0), bar_text, font=font_medium)
        bar_text_w = right - left
        bar_text_h = bottom - top
    except AttributeError:
        bar_text_w, bar_text_h = draw.textsize(bar_text, font=font_medium)
        
    left_margin = 20
    left_padding = 15
    
    # 全体の幅と高さの計算
    content_width = max(scale_w, bar_px, bar_text_w)
    box_width = content_width + left_padding * 2
    
    # 縦方向レイアウト:
    # 縮尺比率テキスト + 間隔(10) + スケールバーテキスト + 間隔(5) + スケールバー領域(10px) + 余白
    box_height = scale_h + 10 + bar_text_h + 5 + 10 + left_padding * 2
    
    box_left = left_margin
    box_bottom = img_h - left_margin
    box_top = box_bottom - box_height
    box_right = box_left + box_width
    
    # 背景の白い半透明四角形
    left_bg_coords = [
        box_left,
        box_top,
        box_right,
        box_bottom
    ]
    draw.rectangle(left_bg_coords, fill=(255, 255, 255, 180), outline=(200, 200, 200, 255), width=1)
    
    # 1. 縮尺値テキスト描画
    scale_x = box_left + left_padding
    scale_y = box_top + left_padding
    draw.text((scale_x, scale_y), scale_text, fill=(50, 50, 50, 255), font=font_large, anchor="lt")
    
    # 2. スケールバーテキスト描画 (中央揃え)
    bar_center_x = box_left + left_padding + bar_px / 2
    bar_text_x = bar_center_x - bar_text_w / 2
    bar_text_y = scale_y + scale_h + 10
    draw.text((bar_text_x, bar_text_y), bar_text, fill=(50, 50, 50, 255), font=font_medium, anchor="lt")
    
    # 3. スケールバーの線描画
    bar_line_y = bar_text_y + bar_text_h + 5
    bar_start_x = box_left + left_padding
    bar_end_x = bar_start_x + bar_px
    
    # メイン横線
    draw.line(((bar_start_x, bar_line_y), (bar_end_x, bar_line_y)), fill=(50, 50, 50, 255), width=3)
    # 左縦線
    draw.line(((bar_start_x, bar_line_y - 5), (bar_start_x, bar_line_y + 5)), fill=(50, 50, 50, 255), width=3)
    # 右縦線
    draw.line(((bar_end_x, bar_line_y - 5), (bar_end_x, bar_line_y + 5)), fill=(50, 50, 50, 255), width=3)

    return reserved + [bg_coords, left_bg_coords]


def build_layout_preview(plan, size=(720, 420)):
    image = Image.new('RGB', size, 'white')
    draw = ImageDraw.Draw(image, 'RGBA')
    min_x = min(x for x, _ in plan.grids)
    min_y = min(y for _, y in plan.grids)
    max_x = max(x + plan.page_w_tiles for x, _ in plan.grids)
    max_y = max(y + plan.page_h_tiles for _, y in plan.grids)
    factor = min((size[0] - 40) / (max_x - min_x), (size[1] - 40) / (max_y - min_y))
    offset_x = (size[0] - (max_x - min_x) * factor) / 2
    offset_y = (size[1] - (max_y - min_y) * factor) / 2
    def pixel(x, y):
        return offset_x + (x - min_x) * factor, offset_y + (y - min_y) * factor
    for index, (x, y) in enumerate(plan.grids, 1):
        left, top = pixel(x, y)
        right, bottom = pixel(x + plan.page_w_tiles, y + plan.page_h_tiles)
        draw.rectangle((left, top, right, bottom), fill=(75, 130, 190, 25), outline=(45, 100, 170, 255), width=2)
        draw.text((left + 5, top + 5), str(index), fill=(20, 50, 90, 255))
    for segment in plan.document.segments:
        points = [pixel(*latlon_to_tile(*point)) for point in segment]
        if len(points) > 1:
            draw.line(points, fill=(220, 25, 25, 255), width=3)
        else:
            x, y = points[0]
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=(220, 25, 25, 255))
    return image


def generate_output(gpx_data: bytes, map_type='std', scale_factor=1.0, overlap=0.5,
                    page_margin_mm=5.0, draw_magnetic_north=True, *, magnetic_spacing_m=1000, cache_dir=None,
                    draw_mgrs_grid=False, mgrs_spacing_m=1000, draw_latlon_grid=False, paper='A4', progress_callback=None, plan=None, limits=DEFAULT_LIMITS):
    """Return an owned disk-backed PDF or ZIP; callers must close the result."""
    settings = Settings(map_type, scale_factor, overlap, page_margin_mm, draw_magnetic_north,
                        magnetic_spacing_m, draw_mgrs_grid, mgrs_spacing_m, draw_latlon_grid, paper)
    if plan is None:
        plan = plan_pdf(gpx_data, map_type, scale_factor, overlap, page_margin_mm, draw_magnetic_north,
                        magnetic_spacing_m=magnetic_spacing_m, draw_mgrs_grid=draw_mgrs_grid,
                        mgrs_spacing_m=mgrs_spacing_m, draw_latlon_grid=draw_latlon_grid, paper=paper, limits=limits)
    elif (plan.settings != settings or plan.document.digest != hashlib.sha256(gpx_data).hexdigest()
          or plan.limits != limits):
        raise GPX2MapError('GPXまたは設定が変更されました。生成内容を確認してやり直してください。')
    # Calculate once at the centre of all planned maps, before any tile fetch.
    # Keep the information legend on every page even when the lines are off.
    center_x = (min(x for x, y in plan.grids) + max(x for x, y in plan.grids) + plan.page_w_tiles) / 2
    center_y = (min(y for x, y in plan.grids) + max(y for x, y in plan.grids) + plan.page_h_tiles) / 2
    magnetic_info = calculate_declination(*tile_to_latlon(center_x, center_y))
    magnetic_grid = (MagneticGrid(magnetic_info.degrees, center_x, center_y, plan.reference_latitude,
                                  magnetic_spacing_m, ZOOM_LEVEL) if draw_magnetic_north else None)
    mgrs_grid = MGRSGrid(mgrs_spacing_m) if draw_mgrs_grid else None
    margin_px = round(page_margin_mm * 300 / 25.4)
    page_size = paper_pixels(paper)
    printable_size = tuple(side - 2 * margin_px for side in page_size)
    prepared = set()
    def report(stage, page):
        if progress_callback is not None:
            progress_callback(Progress(stage, page, plan.page_count, len(prepared), plan.tile_count))
    report('waiting', 0)
    output = PDFOutput()
    packer = PDFPacker(output, limits.pdf_bytes, paper)
    try:
        with _RENDER_SLOT, tempfile.TemporaryDirectory(prefix='gpx2map-pdf-') as temporary, requests.Session() as session:
            page_path = Path(temporary) / 'page.jpg'
            for index, (gx, gy) in enumerate(plan.grids, 1):
                report('tiles', index)
                def tile_ready(x, y):
                    if (x, y) not in prepared:
                        prepared.add((x, y))
                        report('tiles', index)
                with build_map_image(gx, gy, plan.page_w_tiles, plan.page_h_tiles, map_type, session,
                                     target_size=printable_size, cache_dir=cache_dir, tile_callback=tile_ready) as printable:
                    if draw_latlon_grid:
                        labels = draw_latlon_lines(printable, plan, gx, gy)
                    if magnetic_grid is not None:
                        draw_magnetic_lines(printable, magnetic_grid, gx, gy, plan.page_w_tiles, plan.page_h_tiles)
                    if mgrs_grid is not None:
                        draw_mgrs_lines(printable, mgrs_grid, gx, gy, plan.page_w_tiles, plan.page_h_tiles)
                    reserved = draw_track_and_credits(printable, plan.document.segments, gx, gy, plan.page_w_tiles, plan.page_h_tiles,
                                                      scale_factor, page_margin_mm, magnetic_info, paper=paper)
                    with Image.new('RGB', page_size, 'white') as page:
                        with printable.getchannel('A') as alpha:
                            page.paste(printable, (margin_px, margin_px), mask=alpha)
                        if draw_latlon_grid:
                            draw_frame_labels(page, labels, margin_px, reserved)
                        page.save(page_path, format='JPEG', quality=95, subsampling=0)
                # Copy the JPEG to disk-backed PDF streams after closing all raster buffers.
                packer.add(page_path)
                page_path.unlink()
                report('page', index)
            report('pdf', plan.page_count)
            packer.finish()
        report('complete', plan.page_count)
        return output
    except BaseException:
        try:
            packer.close()
        finally:
            output.close()
        raise


def generate_pdf(*args, **kwargs):
    """Compatibility bytes API. The UI/CLI use generate_output to bound memory.

    A split result is a ZIP. Call generate_output for large downloads rather
    than requesting the entire result as a Python bytes object.
    """
    with generate_output(*args, **kwargs) as output:
        return output.path.read_bytes()


def main(argv=None):
    parser = argparse.ArgumentParser(description='GPXから国土地理院地図の横向きPDFを作成します。')
    parser.add_argument('-i', '--input', required=True, help='入力GPXファイル')
    parser.add_argument('-o', '--output', default='output.pdf', help='出力PDFファイル（自動分割時は同名の.zip）')
    parser.add_argument('-s', '--scale', type=float, default=1.0, help='縮尺パラメータ（0.1〜2.0、1.0で1:25,000）')
    parser.add_argument('-m', '--margin', type=float, default=0.5, help='ページ間の重なり（0〜1タイル）')
    parser.add_argument('-t', '--type', choices=['std', 'pale', 'seamlessphoto'], default='std')
    parser.add_argument('--paper', choices=PAPER_MM, default='A4', help='用紙サイズ（横向き、B5はJIS）')
    parser.add_argument('--page-margin', type=float, default=5.0, help='四辺の余白（0〜20mm）')
    magnetic_flags = parser.add_mutually_exclusive_group()
    magnetic_flags.add_argument('--draw-magnetic-north', dest='draw_magnetic_north', action='store_true', help='磁北線を表示する（デフォルト）')
    magnetic_flags.add_argument('--no-magnetic-north', dest='draw_magnetic_north', action='store_false', help='磁北線を非表示（偏角情報は表示）')
    parser.set_defaults(draw_magnetic_north=True)
    parser.add_argument('--magnetic-spacing', type=int, choices=SPACING_OPTIONS_M, default=1000, help='磁北線の地上間隔（m）')
    grids = parser.add_mutually_exclusive_group()
    grids.add_argument('--draw-latlon-grid', action='store_true', help='緯度・経度のグリッドを表示する')
    grids.add_argument('--draw-mgrs-grid', action='store_true', help='MGRSグリッドを表示する（初期状態はOFF）')
    parser.add_argument('--mgrs-spacing', type=int, choices=MGRS_SPACING_OPTIONS_M, default=1000, help='MGRSグリッドの間隔（m）')
    parser.add_argument('--cache-dir', help='公開タイルのキャッシュ保存先')
    args = parser.parse_args(argv)
    try:
        path = Path(args.input)
        if path.stat().st_size > DEFAULT_LIMITS.input_bytes:
            raise ResourceLimitError('GPXの容量は5MiB以下にしてください。')
        with path.open('rb') as source:
            data = source.read(DEFAULT_LIMITS.input_bytes + 1)
        with generate_output(data, args.type, args.scale, args.margin, args.page_margin,
                             args.draw_magnetic_north, magnetic_spacing_m=args.magnetic_spacing,
                             paper=args.paper, draw_latlon_grid=args.draw_latlon_grid, draw_mgrs_grid=args.draw_mgrs_grid, mgrs_spacing_m=args.mgrs_spacing,
                             cache_dir=args.cache_dir) as result:
            output = Path(args.output)
            if result.is_zip:
                output = output.with_suffix('.zip')
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
                    temporary_path = Path(handle.name)
                    with result.path.open('rb') as source:
                        shutil.copyfileobj(source, handle, length=64 * 1024)
                os.replace(temporary_path, output)
                temporary_path = None
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            print(f'{"ZIP" if result.is_zip else "PDF"}を作成しました: {output}')
        return 0
    except (GPX2MapError, MagneticNorthError, OSError, requests.RequestException) as error:
        print(f'エラー: PDF生成に失敗しました: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
