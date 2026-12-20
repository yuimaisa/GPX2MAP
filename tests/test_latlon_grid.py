from pathlib import Path
import unittest

from PIL import Image, ImageChops

from gpx2map import angular_step, coordinate_label, draw_frame_labels, draw_latlon_lines, generate_output
from map_plan import GPX2MapError, TARGET_HEIGHT, TARGET_WIDTH, plan_pdf


class GeographicGridTests(unittest.TestCase):
    data = (Path(__file__).parent / 'fixtures/sample.gpx').read_bytes()

    def test_spacing_and_hemispheres(self):
        self.assertEqual(angular_step(.09), 30)
        self.assertEqual(angular_step(.18), 60)
        self.assertEqual(coordinate_label(-3630, False), '1°00′30″S')
        self.assertEqual(coordinate_label(-3600, True), '1°00′W')
        self.assertEqual(coordinate_label(3599, True), '0°59′59″E')

    def test_grid_conflicts_and_stale_plan(self):
        with self.assertRaises(GPX2MapError):
            plan_pdf(self.data, draw_mgrs_grid=True, draw_latlon_grid=True)
        plan = plan_pdf(self.data, draw_latlon_grid=True)
        with self.assertRaises(GPX2MapError):
            generate_output(self.data, plan=plan)

    def test_frame_labels_align_with_lines(self):
        plan = plan_pdf(self.data, draw_latlon_grid=True)
        margin = 59
        with Image.new('RGBA', (TARGET_WIDTH - 118, TARGET_HEIGHT - 118), 'white') as image:
            labels = draw_latlon_lines(image, plan, *plan.grids[0])
            for longitude, pos, _ in labels:
                point = (pos, 0) if longitude else (0, pos)
                self.assertNotEqual(image.getpixel(point), (255,) * 4)
        with Image.new('RGB', (TARGET_WIDTH, TARGET_HEIGHT), 'white') as page:
            draw_frame_labels(page, labels, margin)
            for longitude in (True, False):
                pos = next(p for axis, p, _ in labels if axis == longitude and 300 < p < 2000)
                center = margin + pos
                for side in (margin, (page.height if longitude else page.width) - 2 * margin):
                    box = ((center - 80, side, center + 80, side + margin) if longitude else
                           (side, center - 80, side + margin, center + 80))
                    self.assertTrue(ImageChops.invert(page.crop(box)).getbbox())

    def test_labels_clear_margins_corners_and_legends(self):
        for margin in (0, 59, 236):
            labels = [(True, 300, '139°00′E'), (False, 300, '35°00′N'),
                      (True, 10, '139°01′E'), (False, 10, '35°01′N')]
            with Image.new('RGB', (1500, 1300), 'white') as page:
                draw_frame_labels(page, labels, margin, [(0, 0, 500, 150)])
                ink = ImageChops.invert(page)
                edge = max(60, margin + 12)
                x, y, right, bottom = ink.getbbox()
                self.assertGreaterEqual(min(x, y, page.width - right, page.height - bottom), edge)
                self.assertFalse(ink.crop((0, 0, page.width, margin + 150)).getbbox())
                self.assertTrue(ink.crop((0, page.height - edge - 44, page.width, page.height)).getbbox())
