#!/usr/bin/env -S uv run
"""
ShineStacker focus stacking plugin, with a stand-in for its Python

./test/run_unit.py test_shinestacker
"""

import os
import stat
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from uscope import config
from uscope.imagep import shinestacker, stackers
from uscope.imagep.pipeline import EtherealImageR, EtherealImageW
from uscope.imagep.plugins import get_plugin_ctors
from uscope.microscope import Microscope

# Called as: python -I worker.py JSON
FAKE = """#!/bin/sh
exec /usr/bin/env python3 -c '
import json, shutil, sys
p = json.loads(sys.argv[3])
if p["algorithm"] == "depth-map":
    sys.exit("fake failure")
shutil.copy(p["images"][-1], p["output"])
' "$@"
"""


class TestShineStacker(unittest.TestCase):

    def setUp(self):
        self.microscope = Microscope(name="mock-grbl",
                                     make_motion=False,
                                     configure=False)
        self.usc = config.get_usc(microscope=self.microscope)
        self.usc.ipp.j = {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.python = os.path.join(self.dir, "python")
        with open(self.python, "w") as f:
            f.write(FAKE)
        os.chmod(self.python, stat.S_IRWXU)

    def stack(self, python=None, **options):
        self.usc.ipp.j["plugins"] = {"stack-shinestacker": options}
        fns = []
        for i in range(3):
            fns.append(os.path.join(self.dir, "%u.png" % i))
            cv2.imwrite(fns[-1], np.full((8, 8, 3), 50 * i, np.uint8))
        out = os.path.join(self.dir, "out.jpg")
        plugin = get_plugin_ctors()["stack-shinestacker"](
            log=lambda s: None, microscope=self.microscope)
        with mock.patch.object(shinestacker,
                               "find_python",
                               return_value=python):
            plugin.run({"images": [EtherealImageR(fn=fn) for fn in fns]},
                       {"image": EtherealImageW(want_fn=out)})
        return cv2.imread(out)

    def test_stack(self):
        self.assertAlmostEqual(self.stack(self.python).mean(), 100, delta=2)

    def test_errors(self):
        with self.assertRaisesRegex(RuntimeError, "isn't installed"):
            self.stack()
        with self.assertRaisesRegex(RuntimeError, "fake failure"):
            self.stack(self.python, algorithm="depth-map")
        with self.assertRaisesRegex(ValueError, "bad algorithm"):
            self.stack(self.python, algorithm="x")

    def test_selection(self):
        self.assertEqual(self.usc.ipp.stack_plugin(), "stack-enfuse")
        self.usc.ipp.j["stack_plugin"] = "stack-shinestacker"
        self.assertEqual(self.usc.ipp.stack_plugin(), "stack-shinestacker")
        self.usc.ipp.j["stack_plugin"] = "correct-ff1"
        with self.assertRaises(ValueError):
            self.usc.ipp.stack_plugin()

    def test_scan_stacker(self):
        """Asked for now, else chosen for the scan, else microscope default"""
        shine, enfuse = "stack-shinestacker", "stack-enfuse"
        scanj = {"pconfig": {"points-stacker": {"number": 3, "plugin": shine}}}
        self.assertEqual(
            stackers.scan_stacker({"stack_plugin": enfuse}, scanj), enfuse)
        self.assertEqual(stackers.scan_stacker({}, scanj), shine)
        # Chosen under Panorama
        self.assertEqual(
            stackers.scan_stacker(
                {}, {"pconfig": {
                    "ipp": {
                        "stack_plugin": shine
                    }
                }}), shine)
        # Older scans
        for old in (None, {}, {"pconfig": {}}, {"pconfig": {"ipp": None}},
                    {"pconfig": {"points-stacker": {"number": 3}}}):
            self.assertEqual(stackers.scan_stacker({}, old), enfuse)
        self.usc.ipp.j["stack_plugin"] = shine
        self.assertEqual(stackers.scan_stacker({}), shine)
        with self.assertRaisesRegex(ValueError, "Unknown stacker"):
            stackers.scan_stacker({"stack_plugin": "stack-x"})
        self.assertLessEqual(set(stackers.STACKERS), set(get_plugin_ctors()))

    def test_unavailable(self):
        env = "PYUSCOPE_SHINESTACKER_PYTHON"
        with mock.patch.dict(os.environ, {env: self.python}):
            self.assertIsNone(shinestacker.unavailable())
        with mock.patch.dict(os.environ, {env: self.python + "x"}):
            self.assertIn("doesn't exist", shinestacker.unavailable())
        with mock.patch.object(shinestacker, "find_python", return_value=None):
            self.assertIn("isn't installed", shinestacker.unavailable())


if __name__ == "__main__":
    unittest.main()
