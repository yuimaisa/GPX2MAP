import io
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader
from streamlit.testing.v1 import AppTest

import gpx2map
from map_plan import DEFAULT_LIMITS, GPX2MapError, Settings, latlon_to_tile, plan_pdf, validate_settings
from mgrs_grid import MGRSGrid, grid_regions, utm_transformers
from tests.test_ui import upload

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures'


def blank_tile(*args, **kwargs):
    return Image.new('RGBA', (256, 256), 'white')


class MGRSGeometryTests(unittest.TestCase):
    def test_known_wgs84_references_and_precision(self):
        # Eiffel Tower, Tokyo-area point, and central meridian at the equator.
        for lat, lon, reference in ((48.8582, 2.2945, '31U DQ 48 11'),
                                    (35, 139, '54S UD 17 74'), (0, 3, '31N EA 00 00')):
            self.assertEqual(MGRSGrid().reference(lat, lon), reference)
        self.assertEqual(MGRSGrid(100).reference(35, 139), '54S UD 174 748')
        self.assertEqual(MGRSGrid(10000).reference(35, 139), '54S UD 1 7')
        forward, inverse = utm_transformers(54, True)
        easting, northing = forward.transform(139, 35)
        self.assertAlmostEqual(easting, 317483.906, delta=0.001)
        self.assertAlmostEqual(northing, 3874870.635, delta=0.001)

    def test_lines_are_utm_metre_aligned_and_clipped(self):
        bounds = (138.98, 34.98, 139.02, 35.02)
        forward, _ = utm_transformers(54, True)
        for spacing in (100, 1000, 10000):
            count = 0
            for kind, points, _ in MGRSGrid(spacing).features(bounds):
                if kind != 'line':
                    continue
                for lon, lat in points:
                    self.assertTrue(bounds[0] - 1e-10 <= lon <= bounds[2] + 1e-10)
                    self.assertTrue(bounds[1] - 1e-10 <= lat <= bounds[3] + 1e-10)
                # The four geographic border lines are not UTM coordinate lines.
                if points[0][0] == points[1][0] in (bounds[0], bounds[2]) or points[0][1] == points[1][1] in (bounds[1], bounds[3]):
                    continue
                a, b = (forward.transform(*point) for point in points)
                error = min(max(abs(p[axis] - round(a[axis] / spacing) * spacing) for p in (a, b)) for axis in (0, 1))
                self.assertLess(error, 0.05)
                count += 1
            if spacing < 10000:
                self.assertGreater(count, 0)

    def test_overlapping_maps_share_curve_samples_and_intersection_references(self):
        shared = (139, 34.99, 139.02, 35.02)
        def interior_features(bounds):
            result = set()
            for kind, geometry, value in MGRSGrid().features(bounds):
                points = geometry if kind == 'line' else (geometry,)
                if all(shared[0] < lon < shared[2] and shared[1] < lat < shared[3] for lon, lat in points):
                    result.add((kind, geometry, value))
            return result
        first = interior_features((138.98, 34.98, 139.02, 35.02))
        second = interior_features((139, 34.99, 139.04, 35.03))
        self.assertTrue(first)
        self.assertEqual(first, second)
        self.assertTrue(any(feature[0] == 'label' for feature in first))

    def test_zone_and_band_boundaries_and_special_zones(self):
        cases = [((137.99, 34.99, 138.01, 35.01), {'53S', '54S'}),
                 ((138.99, 39.99, 139.01, 40.01), {'54S', '54T'}),
                 ((2.99, 59.99, 3.01, 60.01), {'31V', '32V'}),
                 ((8.99, 77.99, 9.01, 78.01), {'31X', '33X'}),
                 ((150.99, -33.99, 151.01, -33.97), {'56H'})]
        for bounds, expected in cases:
            with self.subTest(bounds=bounds):
                regions = list(grid_regions(*bounds))
                self.assertEqual({f'{zone}{band}' for zone, band, _ in regions}, expected)
                for zone, band, region in regions:
                    for kind, geometry, reference in MGRSGrid(100).features(region):
                        if kind == 'label':
                            self.assertTrue(reference.startswith(f'{zone}{band} '))

    def test_100km_square_rollover_has_correct_letters(self):
        _, inverse = utm_transformers(54, True)
        west, south = inverse.transform(399000, 3899000)
        east, north = inverse.transform(401000, 3901000)
        labels = {reference for kind, _, reference in MGRSGrid().features((west, south, east, north)) if kind == 'label'}
        self.assertIn('54S VE 00 00', labels)
        self.assertTrue(any('99' in reference for reference in labels))

    def test_validation_and_polar_coverage_fail_before_download(self):
        for settings in (Settings(draw_mgrs_grid=1), Settings(mgrs_spacing_m=True), Settings(mgrs_spacing_m=500)):
            with self.assertRaises(GPX2MapError):
                validate_settings(settings)
        for latitude in (-80, 84, 85):
            data = f'<gpx><wpt lat="{latitude}" lon="139"/></gpx>'.encode()
            limits = replace(DEFAULT_LIMITS, tiles=5000)
            plan_pdf(data, limits=limits)  # Existing maps without MGRS remain supported.
            with patch('gpx2map.download_tile') as tiles, self.assertRaisesRegex(GPX2MapError, 'UPS'):
                gpx2map.generate_pdf(data, draw_mgrs_grid=True, limits=limits)
            tiles.assert_not_called()


class MGRSPDFTests(unittest.TestCase):
    def test_pdf_switch_and_spacing_with_magnetic_lines_and_white_margins(self):
        data = (FIXTURES / 'coverage_gap.gpx').read_bytes()
        for enabled, spacing in ((False, 1000), (True, 1000), (True, 100)):
            with self.subTest(enabled=enabled, spacing=spacing), \
                 patch('gpx2map.download_tile', side_effect=blank_tile), \
                 patch('gpx2map.draw_mgrs_lines', wraps=gpx2map.draw_mgrs_lines) as grid, \
                 patch('gpx2map.draw_magnetic_lines', wraps=gpx2map.draw_magnetic_lines) as magnetic:
                result = gpx2map.generate_pdf(data, draw_mgrs_grid=enabled, mgrs_spacing_m=spacing)
            reader = PdfReader(io.BytesIO(result))
            self.assertEqual(len(reader.pages), 2)
            self.assertEqual(grid.call_count, 2 if enabled else 0)
            self.assertEqual(magnetic.call_count, 2)
            if enabled:
                self.assertEqual(grid.call_args.args[1].spacing_m, spacing)
            with reader.pages[0].images[0].image as image:
                self.assertEqual(image.size, (3508, 2480))
                self.assertTrue(all(min(image.getpixel(point)) >= 250 for point in ((0, 0), (50, 1200), (3457, 1200))))

    def test_grid_is_translucent_and_route_is_drawn_on_top(self):
        _, inverse = utm_transformers(54, True)
        lon, lat = inverse.transform(318000, 3875000)
        x, y = latlon_to_tile(lat, lon)
        with Image.new('RGBA', (1200, 900), 'white') as image:
            gpx2map.draw_mgrs_lines(image, MGRSGrid(), x - 2, y - 2, 4, 4)
            red, green, blue, alpha = image.getpixel((600, 470))
            self.assertTrue(150 < blue < green < red < 255)
            self.assertEqual(alpha, 255)
            gpx2map.draw_track_and_credits(image, [[(lat, lon - 0.01), (lat, lon + 0.01)]], x - 2, y - 2, 4, 4)
            self.assertEqual(image.getpixel((600, 450))[:3], (230, 10, 10))

    def test_stale_grid_settings_are_rejected(self):
        data = (FIXTURES / 'sample.gpx').read_bytes()
        plan = plan_pdf(data, draw_mgrs_grid=True)
        for changes in ({'draw_mgrs_grid': False}, {'draw_mgrs_grid': True, 'mgrs_spacing_m': 100}):
            with patch('gpx2map.download_tile') as tiles, self.assertRaises(GPX2MapError):
                gpx2map.generate_pdf(data, plan=plan, **changes)
            tiles.assert_not_called()

    def test_cli_grid_flags_produce_pdf(self):
        with tempfile.TemporaryDirectory() as folder, patch('gpx2map.download_tile', side_effect=blank_tile):
            path = Path(folder) / 'grid.pdf'
            self.assertEqual(gpx2map.main(['-i', str(FIXTURES / 'sample.gpx'), '-o', str(path),
                                          '--draw-mgrs-grid', '--mgrs-spacing', '10000', '--no-magnetic-north']), 0)
            self.assertEqual(len(PdfReader(path).pages), 1)


class MGRSUITests(unittest.TestCase):
    def test_grid_settings_invalidate_results_and_rebuild_plan(self):
        with patch('streamlit.file_uploader', return_value=upload((FIXTURES / 'sample.gpx').read_bytes())), \
             patch('gpx2map.download_tile', side_effect=blank_tile):
            app = AppTest.from_file(str(ROOT / 'app.py')).run()
            self.assertEqual(app.radio(key='grid_mode').value, 'なし')
            self.assertFalse(any(widget.key == 'mgrs_spacing_select' for widget in app.selectbox))
            app.radio(key='grid_mode').set_value('MGRS').run()
            self.assertEqual(app.selectbox(key='mgrs_spacing_select').value, 1000)
            self.assertEqual(app.selectbox(key='mgrs_spacing_select').options, ['100m', '1km', '10km'])
            app.button(key='generate_button').click().run(timeout=20)
            self.assertFalse(app.exception)
            self.assertTrue(app.success)
            directory = app.session_state.download_artifact.directory
            app.selectbox(key='mgrs_spacing_select').set_value(100).run()
            self.assertIsNone(app.session_state.download_artifact)
            self.assertFalse(directory.exists())
            self.assertEqual(app.session_state.generation_plan.settings.mgrs_spacing_m, 100)
            app.radio(key='grid_mode').set_value('緯度・経度').run()
            self.assertTrue(app.session_state.generation_plan.settings.draw_latlon_grid)
            self.assertFalse(any(widget.key == 'mgrs_spacing_select' for widget in app.selectbox))
            app.radio(key='grid_mode').set_value('なし').run()
            self.assertFalse(app.session_state.generation_plan.settings.draw_latlon_grid)
            self.assertFalse(app.session_state.generation_plan.settings.draw_mgrs_grid)
            self.assertFalse(app.exception)


if __name__ == '__main__':
    unittest.main()
