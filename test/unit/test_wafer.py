import math
import unittest

import numpy as np
from PIL import Image

from uscope.imagep.wafer import WaferError, bounds, find_wafer, intersects


class TestWafer(unittest.TestCase):
    def setUp(self):
        y, x = np.mgrid[:256, :256]
        self.dx = (x - 128) / 128
        self.dy = (128 - y) / 128

    def camera(self, inside):
        def capture(pos):
            mask = inside(pos[0] + self.dx, pos[1] + self.dy)
            return Image.fromarray(np.uint8(mask * 150 + 20)).convert("RGB")
        return capture

    def test_auto(self):
        for r in (12.7, 50, 150):
            with self.subTest(radius=r):
                camera = self.camera(lambda x, y: x*x + y*y < r*r)
                wafer = find_wafer(camera, [-r*math.cos(.24), r*math.sin(.24)], 2)
                self.assertAlmostEqual(wafer["radius"], r, delta=.06)
                self.assertAlmostEqual(wafer["x"], 0, delta=.06)
                self.assertAlmostEqual(wafer["y"], 0, delta=.06)

    def test_hint_and_flat(self):
        camera = self.camera(lambda x, y: (x*x + y*y < 2500) & (y < 47))
        wafer = find_wafer(camera, [50, 0], 2, "Right", 100, "Top")
        self.assertAlmostEqual(wafer["top"], 47, delta=.06)
        wafer["margin"] = .25
        corners = bounds(wafer, (2, 2), 3)
        self.assertAlmostEqual(corners["ul"]["y"], 46.25, delta=.06)
        self.assertFalse(intersects(wafer, corners["ll"], 2, 2))
        self.assertTrue(intersects(wafer, dict(x=51, y=0), 2, 2))
        with self.assertRaises(WaferError):
            find_wafer(camera, [-50, 0], 2, diameter=150)

    def test_no_curvature(self):
        for camera in (self.camera(lambda x, y: x > 0),
                       self.camera(lambda x, y: x == x)):
            with self.assertRaises(WaferError):
                find_wafer(camera, [0, 0], 2)
