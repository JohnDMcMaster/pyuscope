#!/usr/bin/env python3
"""
v4l2 stream encoding selection (uncompressed / MJPEG), see
uscope/imager/plugins/gst_v4l2src/encoding.py
"""

import json
import os
import shutil
import tempfile
import unittest

from uscope.imager.plugins.gst_v4l2src import encoding as enc

# HY-800B units: newer ones only offer MJPEG
SIZES = [(3840, 2160), (1920, 1080), (1280, 960), (640, 480)]
MJPEG_ONLY = [{
    "esize": None,
    "width": w,
    "height": h,
    "encodings": ["mjpeg"]
} for w, h in SIZES]
BOTH = [{
    "esize": None,
    "width": w,
    "height": h,
    "encodings": ["raw", "mjpeg"]
} for w, h in SIZES]


class FakeUSCImager:
    def __init__(self, j):
        self.j = j

    def raw_wh(self):
        return self.j["width"], self.j["height"]


class TestEncoding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cache_fn = os.path.join(self.tmp, "argus.j5")
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def selector(self, resolutions, j=None, saved=None):
        if saved is not None:
            with open(self.cache_fn, "w") as f:
                json.dump(
                    {
                        "microscopes": {
                            "scope_sn-1": {
                                "imager": {
                                    "v4l2_encoding": saved
                                }
                            }
                        }
                    }, f)
        self.j = {"width": 1280, "height": 960}
        self.j.update(j or {})
        sel = enc.EncodingSelector(FakeUSCImager(self.j),
                                   cache_fn=self.cache_fn,
                                   model_serial_string="scope_sn-1",
                                   log=self.logs.append)
        sel.configure(resolutions)
        return sel

    def test_mjpeg_only(self):
        sel = self.selector(MJPEG_ONLY)
        self.assertEqual(sel.active(), "mjpeg")
        self.assertEqual(sel.how(), "auto")
        self.assertFalse(sel.can_select())
        self.assertIn("MJPEG", sel.unavailable_reason())

    def test_prefer_raw(self):
        sel = self.selector(BOTH)
        self.assertEqual(sel.active(), "raw")
        self.assertTrue(sel.can_select())
        self.assertIsNone(sel.unavailable_reason())

    def test_not_probed(self):
        sel = self.selector([])
        self.assertEqual(sel.active(), "raw")
        self.assertFalse(sel.can_select())
        sel = self.selector([], j={"v4l2_encoding": "mjpeg"})
        self.assertEqual(sel.active(), "mjpeg")

    def test_config(self):
        sel = self.selector(BOTH, j={"v4l2_encoding": "mjpeg"})
        self.assertEqual(sel.active(), "mjpeg")
        self.assertEqual(sel.how(), "config")
        with self.assertRaises(ValueError):
            self.selector(BOTH, j={"v4l2_encoding": "h264"})

    def test_fallback(self):
        # Saved for the older camera, newer one plugged in
        sel = self.selector(MJPEG_ONLY, saved="raw")
        self.assertEqual(sel.active(), "mjpeg")
        self.assertEqual(sel.how(), "fallback")
        # Only some sizes offer raw
        resolutions = [dict(r) for r in BOTH]
        resolutions[0]["encodings"] = ["mjpeg"]
        sel = self.selector(resolutions, j={"v4l2_encoding": "raw"})
        self.assertEqual(sel.active(), "raw")
        self.assertEqual(sel.active(wh=(3840, 2160)), "mjpeg")

    def test_saved(self):
        sel = self.selector(BOTH, saved="mjpeg")
        self.assertEqual(sel.override, "mjpeg")
        self.assertEqual(sel.active(), "mjpeg")
        self.assertEqual(sel.how(), "user")
        self.assertEqual(self.j["v4l2_encoding"], "mjpeg")
        sel = self.selector(BOTH, saved="bogus")
        self.assertIsNone(sel.override)
        self.assertEqual(sel.active(), "raw")
        self.assertTrue(any("ignoring" in l for l in self.logs))

    def test_set_override(self):
        sel = self.selector(BOTH)
        applied = []

        def apply(requested):
            applied.append(requested)
            self.j["v4l2_encoding"] = requested

        sel.set_override("mjpeg", apply=apply)
        self.assertEqual(applied, ["mjpeg"])
        self.assertEqual(sel.active(), "mjpeg")
        # Same stream: no restart
        sel.set_override("mjpeg", apply=apply)
        self.assertEqual(applied, ["mjpeg"])
        # Default (auto) is uncompressed
        sel.set_override(None, apply=apply)
        self.assertEqual(applied, ["mjpeg", "auto"])
        self.assertEqual(sel.active(), "raw")
        self.assertIsNone(sel.override)
        # auto => raw: already the stream in use
        sel.set_override("raw", apply=apply)
        self.assertEqual(applied, ["mjpeg", "auto"])
        self.assertEqual(self.j["v4l2_encoding"], "raw")
        with self.assertRaises(ValueError):
            sel.set_override("h264", apply=apply)

    def test_set_override_apply_fails(self):
        sel = self.selector(BOTH)

        def apply(requested):
            raise RuntimeError("camera didn't come back")

        with self.assertRaises(RuntimeError):
            sel.set_override("mjpeg", apply=apply)
        self.assertIsNone(sel.override)
        self.assertEqual(sel.active(), "raw")

    def test_unavailable(self):
        sel = self.selector(MJPEG_ONLY)
        with self.assertRaises(ValueError):
            sel.set_override("raw")

    def test_cache_sn_save(self):
        sel = self.selector(BOTH)
        cachej_sn = {}
        sel.set_override("mjpeg")
        sel.cache_sn_save(cachej_sn)
        self.assertEqual(cachej_sn["imager"]["v4l2_encoding"], "mjpeg")
        sel.set_override(None)
        sel.cache_sn_save(cachej_sn)
        self.assertNotIn("v4l2_encoding", cachej_sn["imager"])
        # Not probed: previous selection kept
        sel = self.selector([])
        cachej_sn = {"imager": {"v4l2_encoding": "mjpeg"}}
        sel.cache_sn_save(cachej_sn)
        self.assertEqual(cachej_sn["imager"]["v4l2_encoding"], "mjpeg")


if __name__ == "__main__":
    unittest.main()
