#!/usr/bin/env -S uv run
"""
Fixed exposure with every auto exposure off (ImagerProperties.lock_exposure(),
pconfig lock_exposure) on a camera with hardware and software auto
exposure (HY-800B: UVC "Exposure, Auto" + pyuscope's)
"""

from collections import OrderedDict
import unittest

from uscope.imager.properties import (AutoExposureSoftwareVP, ImagerProperties,
                                      V4L2_AUTO_EXPOSURE_VAL)


class FakeControlThread:
    def __init__(self):
        self.ae = False

    def set_auto_exposure(self, value):
        self.ae = bool(value)

    def auto_exposure(self):
        return self.ae


class FakeMicroscope:
    imager = None

    def __init__(self):
        self.logs = []

    def log(self, msg):
        self.logs.append(msg)


class FakeSession:
    def __init__(self):
        self.microscope = FakeMicroscope()
        self.imager_control_thread = FakeControlThread()


class FakeUVC:
    """
    Exposure writes are ignored and it reads back its default while the
    camera's auto exposure is on
    """
    DEFAULT = 157

    def __init__(self, auto=True, exposure=100):
        self.ctrls = {
            "Exposure, Auto": V4L2_AUTO_EXPOSURE_VAL if auto else 1,
            "Exposure Time, Absolute": exposure,
        }
        # Ignore writes to this control (stuck camera)
        self.stuck = None
        # Exposure frames are taken with
        self.actual = 80

    def auto(self):
        return self.ctrls["Exposure, Auto"] == V4L2_AUTO_EXPOSURE_VAL

    def read(self, name):
        if name == "Exposure Time, Absolute" and self.auto():
            return self.DEFAULT
        return self.ctrls[name]

    def write(self, name, value):
        if name == self.stuck:
            return
        if name == "Exposure Time, Absolute" and self.auto():
            return
        self.ctrls[name] = value
        if name == "Exposure Time, Absolute":
            self.actual = value


class HY800BLikeProperties(ImagerProperties):
    AUTO_EXPOSURE_OFF_SETTLE = 0

    def __init__(self, session, device):
        super().__init__(session,
                         groups=OrderedDict([("Controls", [
                             {
                                 "prop_name": "Exposure, Auto",
                                 "disp_name": "Auto Exposure (HW)",
                                 "default": True,
                                 "type": "bool",
                                 "conv": "v4l2_auto_exposure",
                             },
                             {
                                 "prop_name": "auto_exposure_sw",
                                 "disp_name": "Auto Exposure (SW)",
                                 "default": False,
                                 "type": "bool",
                                 "virtual": True,
                             },
                             {
                                 "prop_name": "Exposure Time, Absolute",
                                 "disp_name": "Exposure",
                                 "min": 1,
                                 "max": 5000,
                                 "default": 100,
                                 "type": "int",
                             },
                         ])]))
        self.device = device
        self.add_virtual_property(
            AutoExposureSoftwareVP(name="auto_exposure_sw", session=session))
        self.setup()

    def _raw_prop_read(self, name):
        return self.device.read(name)

    def _raw_prop_write(self, name, value):
        self.device.write(name, value)

    def get_auto_exposure_disp_property(self):
        return "Auto Exposure (SW)"

    def get_exposure_disp_property(self):
        return "Exposure"


class TestExposureLock(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.device = FakeUVC()
        self.props = HY800BLikeProperties(self.session, self.device)
        self.session.imager_properties = self.props

    def test_state(self):
        self.assertEqual(self.props.auto_exposure_disp_properties(),
                         ["Auto Exposure (SW)", "Auto Exposure (HW)"])
        self.assertEqual(self.props.auto_exposure_state(), {
            "Auto Exposure (SW)": False,
            "Auto Exposure (HW)": True,
        })
        # Hardware only counts
        self.assertTrue(self.props.auto_exposure_enabled())
        self.device.ctrls["Exposure, Auto"] = 1
        self.assertFalse(self.props.auto_exposure_enabled())
        self.session.imager_control_thread.ae = True
        self.assertTrue(self.props.auto_exposure_enabled())

    def test_lock(self):
        self.session.imager_control_thread.ae = True
        self.assertEqual(self.props.lock_exposure(173), 173)
        self.assertFalse(self.device.auto())
        self.assertFalse(self.session.imager_control_thread.ae)
        self.assertEqual(self.device.read("Exposure Time, Absolute"), 173)
        # Camera range
        self.assertEqual(self.props.lock_exposure(9999), 5000)

    def test_lock_current(self):
        # The device's value, not the 157 read while auto exposure was on
        self.assertEqual(self.props.lock_exposure(), 100)
        # Auto exposure's stays in effect until something is written
        self.assertEqual(self.device.actual, 100)

    def test_lock_fails(self):
        for stuck in ("Exposure, Auto", "Exposure Time, Absolute"):
            self.device.stuck = stuck
            with self.assertRaises(RuntimeError):
                self.props.lock_exposure(173)

    def test_recover_order(self):
        """
        Camera re-opened with its auto exposure back on: auto exposure is
        restored before the exposure or the exposure write is lost
        """
        self.props.lock_exposure(173)
        cache = self.props.get_prop_cache()
        # Exposure first as some caches have it
        cache["disp"] = OrderedDict(
            sorted(cache["disp"].items(), key=lambda kv: kv[0] != "Exposure"))
        self.device.ctrls["Exposure, Auto"] = V4L2_AUTO_EXPOSURE_VAL
        self.device.ctrls["Exposure Time, Absolute"] = 100
        self.props.recover_video_crash(cache)
        self.assertFalse(self.device.auto())
        self.assertEqual(self.device.read("Exposure Time, Absolute"), 173)


if __name__ == "__main__":
    unittest.main()
