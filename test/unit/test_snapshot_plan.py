"""No hardware, camera reads, image processing or calibration file decoding."""
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from uscope import config
from uscope.cal.store import CalEntry, CalStore
from uscope.gui.snapshot_plan import describe_snapshot
from uscope.imagep.snapshot import CaptureModifiers, frame_plan
from uscope.snapshot import snapshot_processing_options


class TestSnapshotPlan(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.store = CalStore(os.path.join(tmp.name, "calibration.j5"))
        scope = SimpleNamespace(name="test",
                                bc=Mock(),
                                cal_store=self.store,
                                get_active_objective=lambda: "5X")
        self.imager = config.USCImager(
            dict(width=5440,
                 height=3648,
                 scalar=0.5,
                 crop_fractions=dict(top=0.0548246,
                                     bottom=0.0548246,
                                     left=0.201471,
                                     right=0.201471)), scope)
        self.ipp = config.USCImageProcessingPipeline({})
        self.usc = scope.usc = SimpleNamespace(
            microscope=scope,
            imager=self.imager,
            ipp=self.ipp,
            get_microscope_data_dir=lambda: tmp.name)
        self.single = CaptureModifiers(None, None, None)
        self.multi = CaptureModifiers(
            {"properties_list": [{
                "exp": x
            } for x in (2000, 4000, 8000)]}, {"number": 5}, {"n": 3})

    def plan(self, modifiers=None, ext=".jpg", bar=True, qr=None):
        options = snapshot_processing_options(self.usc,
                                              "test" + ext,
                                              add_scalebar=bar,
                                              qr_regex=qr)
        plan = describe_snapshot(self.usc, dict(name="5X", um_per_pixel=0.8),
                                 modifiers or self.single, options)
        self.stages = {s.key: s for s in plan.stages}
        self.assertEqual(len(plan.stages), len(self.stages))
        self.active = [s.key for s in plan.stages if s.state != "Inactive"]
        return plan

    def set_cal(self, key, value, **kwargs):
        self.store.set(CalEntry(key=key, value=value, **kwargs),
                       save=False,
                       notify=False)

    def test_single_frame(self):
        plan = self.plan(qr="test")
        self.assertEqual(self.active, [
            "camera", "crop", "scale", "request:annotate-scalebar", "qr",
            "save"
        ])
        self.assertEqual(self.stages["crop"].value, "3248 × 3248")
        self.assertEqual(self.stages["scale"].value, "1624 × 1624")
        self.assertEqual(plan.output, "JPEG  ·  1624 × 1818 px")
        self.assertEqual(
            self.plan(bar=False).output, "JPEG  ·  1624 × 1624 px")
        self.assertEqual(os.listdir(self.directory), [])

    def test_composite(self):
        self.ipp.j["pipeline_first"] = [{"plugin": "correct-sharp1"}]
        plan = self.plan(self.multi, ".tif", qr="test")
        self.assertEqual(self.active, [
            "camera", "crop", "scale", "temp", "first:0", "stabilize", "hdr",
            "stack", "request:annotate-scalebar", "qr", "save"
        ])
        self.assertEqual(plan.summary, "45 frames → 1 file")
        self.assertEqual(
            [self.stages[k].value for k in ("stabilize", "hdr", "stack")],
            ["45 → 15", "15 → 5", "5 → 1"])
        self.assertEqual(self.stages["qr"].state, "Warning")
        self.assertIn("JPEG", self.stages["save"].detail)
        self.assertEqual(plan.output, "TIFF  ·  1624 × 1818 px")

    def test_correction_order_and_dedup(self):
        self.set_cal("imager.software_gain", 2.0)
        self.plan()
        self.assertIn("color", self.active)
        names = ["correct-wb", "correct-sharp1", "annotate-scalebar"]
        self.ipp.j["snapshot_correction"] = [{"plugin": p} for p in names]
        plan = frame_plan(self.usc, {"plugins": {
            "annotate-scalebar": {}
        }}, [2, 2, 2])
        self.assertEqual(plan.corrections, tuple(names))
        self.assertEqual(plan.request, ())
        self.assertIsNone(plan.auto_gains)
        self.assertEqual(self.plan().output, "JPEG  ·  1624 × 1818 px")
        self.assertNotIn("color", self.active)
        self.assertNotIn("request:annotate-scalebar", self.active)
        self.assertEqual([p["plugin"] for p in self.ipp.snapshot_correction()],
                         names)

    def test_illumination_selection(self):
        self.set_cal("imager.illumination", {},
                     file="ff.npz",
                     scope={
                         "objective": "5X",
                         "wh": [1824, 1216]
                     })
        self.plan()
        self.assertEqual(self.stages["flat"].state, "Skipped")
        self.assertIn("1824 × 1216", self.stages["flat"].detail)
        self.set_cal("imager.illumination", {},
                     file="ff.npz",
                     scope={
                         "objective": "5X",
                         "wh": [5440, 3648]
                     })
        self.plan()
        self.assertEqual(self.stages["flat"].state, "Warning")
        with open(os.path.join(self.directory, "ff.npz"), "wb"):
            pass
        with patch.object(self.imager,
                          "illumination_tables",
                          side_effect=AssertionError("pixel I/O")):
            self.plan()
        self.assertEqual(self.stages["flat"].state, "Planned")
        self.usc.microscope.get_active_objective = lambda: "20X"
        self.plan()
        self.assertEqual(self.stages["flat"].state, "Inactive")

    def test_raw_and_native_tiff(self):
        self.imager.active_capture_format = "GRAY16_LE"
        self.assertEqual(
            self.plan(ext=".tif").output, "TIFF  ·  3248 × 3248 px")
        for key in ("scale", "request:annotate-scalebar"):
            self.assertEqual(self.stages[key].state, "Preview only")
        self.assertEqual(self.plan().output, "JPEG  ·  1624 × 1818 px")
        self.imager.active_capture_format = "ARGB64"
        self.assertEqual(
            self.plan(ext=".tif").output, "TIFF  ·  1624 × 1818 px")
        self.assertEqual(self.stages["save"].value, "16-bit RGB")
        self.ipp.j["snapshot_correction"] = [{"plugin": "correct-sharp1"}]
        self.plan(ext=".tif")
        self.assertEqual(self.stages["save"].state, "Planned")
        self.ipp.j["snapshot_correction"] = [{"plugin": "correct-vm1v1"}]
        self.plan(ext=".tif")
        self.assertEqual(self.stages["save"].state, "Warning")
        self.assertIn("cannot be saved", self.stages["save"].detail)

    def test_flip_position_and_invalid_gains(self):
        self.imager.j.update(videoflip_method="rotate-180", software_gain=-2)
        self.plan()
        self.assertEqual(self.stages["flip"].group, "Capture")
        self.assertEqual(self.stages["color"].state, "Skipped")
        self.usc.microscope.imager = SimpleNamespace(FRAMES_FLIPPED=False)
        self.plan()
        self.assertEqual(self.stages["flip"].group, "Per frame")
        self.assertGreater(self.active.index("flip"),
                           self.active.index("scale"))
