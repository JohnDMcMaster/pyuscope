#!/usr/bin/env -S uv run
"""
CaptureSink request cancellation and callback isolation
(uscope/gst_util.py, uscope/imager/gst_imager.py)
No pipeline: frames are fed to render_cb() directly
"""

import types
import unittest
from unittest import mock

from uscope import gst_util
from uscope.gst_util import CaptureSink, CaptureRequest
from uscope.imager.imager import ImageTimeout
from uscope.imager.gst_imager import GstImager

W, H = 4, 2
FRAME = bytes(W * H * 3)


def make_session():
    aplugin = types.SimpleNamespace(gst_frame_meta=lambda d: None,
                                    gst_decode_image=lambda d: "image")
    vidpip = types.SimpleNamespace(imager_aplugin=aplugin,
                                   incoming_w=W,
                                   incoming_h=H,
                                   get_capture_format=lambda: None)
    session = types.SimpleNamespace(
        vidpip=vidpip,
        microscope=None,
        imager_properties=types.SimpleNamespace(
            get_disp_properties_ts=lambda: {}))
    vidpip.capture_sink = CaptureSink(session=session,
                                      width=W,
                                      height=H,
                                      source_type="test")
    return session


def make_imager(session):
    imager = object.__new__(GstImager)
    imager.session = session
    imager.microscope = types.SimpleNamespace(log=lambda s: None)
    return imager


class Fatal(Exception):
    pass


class BadBuffer:
    def __iter__(self):
        raise RuntimeError("bad buffer")


class TestCaptureSink(unittest.TestCase):
    def setUp(self):
        self.sink = make_session().vidpip.capture_sink

    def assert_baseline(self):
        self.assertEqual(self.sink.pending, [])
        self.assertEqual(self.sink.images_actual, {})

    def test_cancel_pending(self):
        calls = []
        request = self.sink.request_image(calls.append)
        self.assertTrue(self.sink.cancel_request(request))
        self.sink.render_cb(FRAME)
        self.assertEqual(calls, [])
        self.assertEqual(request.state, CaptureRequest.CANCELLED)
        self.assert_baseline()

    def test_cancel_after_stored(self):
        """
        Cancel lands after the frame was stored but before the callback
        """
        calls = []
        later = []

        def first(image_id):
            calls.append(("first", image_id))
            later.append(self.sink.cancel_request(second_request))
            self.sink.del_image(image_id)

        self.sink.request_image(first)
        second_request = self.sink.request_image(
            lambda image_id: calls.append(("second", image_id)))
        self.sink.render_cb(FRAME)
        self.assertEqual(later, [True])
        self.assertEqual([name for name, _ in calls], ["first"])
        self.assert_baseline()

    def test_cancel_after_called(self):
        """
        Callback already started: cancel loses, requester owns the image
        """
        results = []

        def cb(image_id):
            results.append(self.sink.cancel_request(request))

        request = self.sink.request_image(cb)
        self.sink.render_cb(FRAME)
        self.assertEqual(results, [False])
        self.assertEqual(list(self.sink.images_actual), [request.image_id])
        self.sink.del_image(request.image_id)
        self.assert_baseline()

    def test_cancel_twice(self):
        request = self.sink.request_image(lambda image_id: None)
        self.assertTrue(self.sink.cancel_request(request))
        self.assertTrue(self.sink.cancel_request(request))
        self.assert_baseline()

    def test_callback_failure_isolated(self):
        got = []

        def bad(image_id):
            raise Fatal("callback bug")

        self.sink.request_image(bad)
        self.sink.request_image(got.append)
        with mock.patch.object(gst_util.os, "_exit") as exit_, \
                mock.patch.object(gst_util.util,
                                  "run_emergency_stops") as estop, \
                mock.patch("traceback.print_exc"):
            self.sink.render_cb(FRAME)
        exit_.assert_not_called()
        estop.assert_not_called()
        # Failed request's frame released, the other delivered
        self.assertEqual(list(self.sink.images_actual), got)
        self.sink.del_image(got[0])
        self.assert_baseline()

    def test_pipeline_failure_still_fatal(self):
        self.sink.request_image(lambda image_id: None)
        with mock.patch.object(gst_util.os, "_exit",
                               side_effect=Fatal) as exit_, \
                mock.patch.object(gst_util.util,
                                  "run_emergency_stops") as estop, \
                mock.patch("traceback.print_exc"):
            with self.assertRaises(Fatal):
                self.sink.render_cb(BadBuffer())
        exit_.assert_called_once_with(1)
        estop.assert_called_once_with()


class TestImagerTimeout(unittest.TestCase):
    def setUp(self):
        self.session = make_session()
        self.sink = self.session.vidpip.capture_sink
        self.imager = make_imager(self.session)

    def assert_baseline(self):
        self.assertEqual(self.sink.pending, [])
        self.assertEqual(self.sink.images_actual, {})

    def deliver_on_request(self):
        """
        Frame arrives right after each request, before the caller waits
        """
        request_image = self.sink.request_image

        def request_and_deliver(cb, meta=None):
            request = request_image(cb, meta)
            self.sink.render_cb(FRAME)
            return request

        return mock.patch.object(self.sink, "request_image",
                                 request_and_deliver)

    def test_repeated_stalls_then_recovery(self):
        for _ in range(5):
            with self.assertRaises(ImageTimeout):
                self.imager.next_captured_image(timeout=0.01)
            self.assert_baseline()
        # Late frame after the requesters gave up
        self.sink.render_cb(FRAME)
        self.assert_baseline()
        with self.deliver_on_request():
            capim = self.imager.next_captured_image(timeout=1.0)
        self.assertEqual(capim.image, "image")
        self.assert_baseline()

    def test_timeout_loses_to_delivery(self):
        """
        Timeout expires but the callback already ran: use the frame
        """
        with self.deliver_on_request():
            capim = self.imager.next_captured_image(timeout=0)
        self.assertEqual(capim.image, "image")
        self.assert_baseline()


if __name__ == "__main__":
    unittest.main()
