#!/usr/bin/env -S uv run
"""
Capture regressions from the 2026-12 cleanup
- Composite (HDR / stack) snapshot JPEG quality (uscope/gui/imager.py)
- Shutdown while a capture is pending (uscope/imager/thread.py, threads.py)
No pipeline / planner: everything below the code under test is mocked
"""

import os
import threading
import time
import types
import unittest
from unittest import mock

from PIL import Image

from uscope.gst_util import CaptureSink
from uscope.gui import imager as gui_imager
from uscope.imager.imager import ImageTimeout
from uscope.imager.gst_imager import GstImager
from uscope.imager.thread import SimpleImagerControlThread
from uscope.threads import (CommandThreadBase, CommandThreadDead,
                            ShutdownPhase, SimpleThread)

W, H = 4, 2
# Something is stuck if it takes this long
TIMEOUT = 10.0


def wait_until(pred, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out")


class TestCompositeQuality(unittest.TestCase):
    """
    The planner and image processing are mocked: the processing step leaves
    one image in the temporary directory, as the real stitcher does
    """
    QUALITY = 87

    def make_grabber(self):
        def imagep_add(directory, ippj, block):
            Image.new("RGB", (4, 4)).save(os.path.join(directory, "out.jpg"))

        microscope = types.SimpleNamespace(
            log=lambda s: None,
            bc=types.SimpleNamespace(dev_mode=lambda: False))
        ac = types.SimpleNamespace(
            microscope=microscope,
            bc=microscope.bc,
            usc=types.SimpleNamespace(imager=types.SimpleNamespace(
                save_quality=lambda: self.QUALITY)),
            objective_config=lambda: {},
            capture_modifier_pconfig=lambda name: {"n": 3}
            if name == "hdr" else None,
            stitcher_thread=types.SimpleNamespace(imagep_add=imagep_add),
            # No per request plugins requested
            image_processing_thread=types.SimpleNamespace(ip=None))
        return gui_imager.CompositeImageGrabber(ac, imager=None)

    def composite(self, processing_options):
        """Returns the CapturedImage.save() mock"""
        capim = mock.Mock()
        with mock.patch.object(gui_imager,
                               "microscope_to_planner_config",
                               return_value={"imager": {}}), \
                mock.patch.object(gui_imager, "get_planner"), \
                mock.patch.object(gui_imager.CapturedImage, "load",
                                  return_value=capim):
            ret = self.make_grabber().get_composite(
                processing_options=processing_options)
        self.assertIs(ret, capim)
        return capim.save

    def test_configured_quality(self):
        save = self.composite({"save_filename": "out.jpg"})
        save.assert_called_once_with("out.jpg", quality=self.QUALITY)
        save = self.composite({"save_filename": "OUT.JPEG"})
        save.assert_called_once_with("OUT.JPEG", quality=self.QUALITY)

    def test_requested_quality(self):
        save = self.composite({"save_filename": "out.jpg", "save_quality": 55})
        save.assert_called_once_with("out.jpg", quality=55)

    def test_lossless_no_quality(self):
        save = self.composite({"save_filename": "out.tif"})
        save.assert_called_once_with("out.tif")

    def test_composite_qr_suffix(self):
        for code, filename in (("ABC123", "out_ABC123.jpg"),
                               (None, "out.jpg"),
                               ("dir/file", "out.jpg")):
            options = {"save_filename": "out.jpg", "qr_regex": ".*"}
            with mock.patch("uscope.imagep.util.find_qr_code_match",
                            return_value=code) as decode:
                save = self.composite(options)
            decode.assert_called_once()
            save.assert_called_once_with(filename, quality=self.QUALITY)
            self.assertEqual(options["save_filename"], "out.jpg")

    def test_no_save(self):
        save = self.composite({})
        save.assert_not_called()


def make_imager(snapshot_timeout):
    """
    GstImager over a CaptureSink no frame ever arrives at
    """
    vidpip = types.SimpleNamespace(incoming_w=W,
                                   incoming_h=H,
                                   get_capture_format=lambda: None)
    session = types.SimpleNamespace(vidpip=vidpip, microscope=None)
    vidpip.capture_sink = CaptureSink(session=session,
                                      width=W,
                                      height=H,
                                      source_type="test")
    imager = object.__new__(GstImager)
    imager.session = session
    imager.usc = types.SimpleNamespace(imager=types.SimpleNamespace(
        snapshot_timeout=lambda: snapshot_timeout))
    imager.microscope = types.SimpleNamespace(
        log=lambda s: None,
        kinematics=types.SimpleNamespace(tsettle_video_pipeline=0.01))
    return imager, vidpip.capture_sink


class CaptureThread(CommandThreadBase, SimpleThread):
    def __init__(self, microscope, imager):
        SimpleThread.__init__(self)
        CommandThreadBase.__init__(self, microscope)
        self.command_map = {
            "capture": lambda: imager.get(recover_errors=False),
            "noop": lambda: None,
        }

    def log(self, msg=""):
        pass


class TestShutdownDuringCapture(unittest.TestCase):
    def assert_released(self, sink):
        self.assertEqual(sink.pending, [])
        self.assertEqual(sink.images_actual, {})

    def test_imager_control_thread(self):
        """
        Auto exposure blocked waiting for a frame: shutdown returns within
        its timeout, the thread exits once the capture gives up
        """
        imager, sink = make_imager(snapshot_timeout=0.05)
        microscope = types.SimpleNamespace(imager_ts=lambda: imager,
                                           log=lambda s: None)
        thread = SimpleImagerControlThread(microscope)
        thread.loop_time = 0.0
        thread.set_auto_exposure(True)
        thread.start()
        wait_until(lambda: sink.pending)
        tstart = time.monotonic()
        for phase in (ShutdownPhase.INITIAL, ShutdownPhase.FINAL):
            thread.shutdown_request(phase)
        thread.shutdown_join(timeout=0.2)
        self.assertLess(time.monotonic() - tstart, 0.5)
        # Retries are bounded (GET_MAX_TRIES)
        thread.join(TIMEOUT)
        self.assertFalse(thread.is_alive())
        self.assert_released(sink)

    def test_command_thread(self):
        """
        Command thread blocked in a capture: bounded shutdown, the capture
        caller gets its error, queued callers wake instead of hanging
        """
        imager, sink = make_imager(snapshot_timeout=0.3)
        microscope = types.SimpleNamespace(
            bc=types.SimpleNamespace(stress_test=lambda: False))
        thread = CaptureThread(microscope, imager)
        thread.start()
        results = {}
        done = {"capture": threading.Event(), "noop": threading.Event()}
        for command in ("capture", "noop"):
            thread.command(command,
                           callback=lambda c, a, r: results.__setitem__(c, r),
                           done=done[command])
        wait_until(lambda: sink.pending)
        tstart = time.monotonic()
        thread.shutdown(timeout=0.1)
        self.assertLess(time.monotonic() - tstart, 0.5)
        for event in done.values():
            self.assertTrue(event.wait(TIMEOUT))
        thread.join(TIMEOUT)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(results["capture"], ImageTimeout)
        self.assertIsInstance(results["noop"], CommandThreadDead)
        self.assert_released(sink)
        # Later requests fail fast
        with self.assertRaises(CommandThreadDead):
            thread.command("noop", block=True)


if __name__ == "__main__":
    unittest.main()
