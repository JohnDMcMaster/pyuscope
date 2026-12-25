#!/usr/bin/env -S uv run
import json
import os
import shutil
import tempfile
import unittest

from uscope.scan_util import index_scan_images
from uscope.imagep.pipeline import get_open_set


class TestOpenSet(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def touch(self, fn):
        open(os.path.join(self.dir, fn), "w").close()

    def test_grid_missing_tile(self):
        for fn in ("c000_r000.jpg", "c001_r000.jpg", "c000_r001.jpg"):
            self.touch(fn)
        self.assertEqual(get_open_set(index_scan_images(self.dir)), {(1, 1)})

    def test_wafer_grid(self):
        points = {str(i): dict(col=x, row=y)
                  for i, (x, y) in enumerate([(0, 1), (1, 1), (1, 0)])}
        scan = {"pconfig": {"points-xy3p": {"wafer": {"radius": 10}}},
                "points-xy3p": {"points": points}}
        with open(os.path.join(self.dir, "uscan.json"), "w") as f:
            json.dump(scan, f)
        dest = os.path.join(self.dir, "stack")
        os.mkdir(dest)
        for name in ("c000_r001.jpg", "c001_r000.jpg"):
            self.touch(os.path.join("stack", name))
        self.assertEqual(get_open_set(index_scan_images(dest)), {(1, 1)})
        self.touch("stack/c001_r001.jpg")
        self.assertFalse(get_open_set(index_scan_images(dest)))

    def test_singleton(self):
        # Composite snapshot output
        self.touch("image.jpg")
        self.assertEqual(get_open_set(index_scan_images(self.dir)), set())


if __name__ == "__main__":
    unittest.main()
