#!/usr/bin/env -S uv run
"""
Video sink / Wayland platform selection and the appsink video widget
"""

import unittest
import os
import time

from uscope.gui import video_sink


class VideoSinkSelectTestCase(unittest.TestCase):
    def test_wayland_session(self):
        self.assertTrue(
            video_sink.is_wayland_session({"WAYLAND_DISPLAY": "wayland-0"}))
        self.assertTrue(
            video_sink.is_wayland_session({"XDG_SESSION_TYPE": "wayland"}))
        self.assertFalse(
            video_sink.is_wayland_session({
                "XDG_SESSION_TYPE": "x11",
                "DISPLAY": ":0"
            }))
        self.assertFalse(video_sink.is_wayland_session({}))

    def test_qt_platform_x11(self):
        self.assertIsNone(
            video_sink.wayland_qt_platform({
                "XDG_SESSION_TYPE": "x11",
                "DISPLAY": ":0"
            }))

    def test_qt_platform_wayland_xwayland(self):
        env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
        self.assertEqual(video_sink.wayland_qt_platform(env), "xcb")
        video_sink.setup_qt_platform(env)
        self.assertEqual(env["QT_QPA_PLATFORM"], "xcb")

    def test_qt_platform_wayland_no_xwayland(self):
        self.assertIsNone(
            video_sink.wayland_qt_platform({"WAYLAND_DISPLAY": "wayland-0"}))

    def test_qt_platform_wayland_native(self):
        self.assertIsNone(
            video_sink.wayland_qt_platform({
                "WAYLAND_DISPLAY": "wayland-0",
                "DISPLAY": ":0",
                "PYUSCOPE_WAYLAND": "native"
            }))

    def test_qt_platform_user_override(self):
        env = {
            "WAYLAND_DISPLAY": "wayland-0",
            "DISPLAY": ":0",
            "QT_QPA_PLATFORM": "wayland"
        }
        self.assertIsNone(video_sink.wayland_qt_platform(env))
        video_sink.setup_qt_platform(env)
        self.assertEqual(env["QT_QPA_PLATFORM"], "wayland")

    def test_qt_platform_bad(self):
        with self.assertRaises(ValueError):
            video_sink.wayland_qt_platform({
                "WAYLAND_DISPLAY": "wayland-0",
                "PYUSCOPE_WAYLAND": "bogus"
            })

    def test_sink_auto(self):
        self.assertEqual(video_sink.video_sink("xcb", {}, "linux"),
                         "ximagesink")
        self.assertEqual(video_sink.video_sink("wayland", {}, "linux"),
                         "appsink")
        self.assertEqual(video_sink.video_sink("offscreen", {}, "linux"),
                         "appsink")
        self.assertEqual(video_sink.video_sink("windows", {}, "win32"),
                         "ximagesink")

    def test_sink_override(self):
        env = {"PYUSCOPE_VIDEO_SINK": "appsink"}
        self.assertEqual(video_sink.video_sink("xcb", env, "linux"), "appsink")
        env = {"PYUSCOPE_VIDEO_SINK": "ximagesink"}
        self.assertEqual(video_sink.video_sink("wayland", env, "linux"),
                         "ximagesink")
        with self.assertRaises(ValueError):
            video_sink.video_sink("xcb", {"PYUSCOPE_VIDEO_SINK": "bogus"},
                                  "linux")


class AppsinkWidgetTestCase(unittest.TestCase):
    def make_widget(self, wh):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        from uscope.gui.gstwidget import AppsinkZoomableWidget, Gst

        self.Gst = Gst
        self.app = QApplication.instance() or QApplication([])
        player = Gst.Pipeline.new("player")
        src = Gst.ElementFactory.make("videotestsrc")
        src.set_property("is-live", True)
        capsfilter = Gst.ElementFactory.make("capsfilter")
        capsfilter.props.caps = Gst.Caps.from_string(
            "video/x-raw,width=%u,height=%u" % wh)
        player.add(src)
        player.add(capsfilter)
        self.assertTrue(src.link(capsfilter))
        widget = AppsinkZoomableWidget(player=player,
                                       config={
                                           "gst_element_name":
                                           "sinkx_zoomable",
                                           "incoming_wh_hint": wh,
                                       })
        widget.setupWidget()
        dsts = []
        widget.create_elements(player, dsts)
        widget.gst_link()
        self.assertTrue(capsfilter.link(dsts[0]))
        return player, widget

    def wait_image(self, widget, wh=None):
        """
        Wait for a frame (of size wh if given)
        """
        tend = time.time() + 10
        while time.time() < tend:
            self.app.processEvents()
            image = widget.image
            if image is not None and (wh is None or
                                      (image.width(), image.height()) == wh):
                return image
            time.sleep(0.01)
        return widget.image

    def test_frames(self):
        player, widget = self.make_widget((320, 240))
        widget.resize(400, 400)
        widget.show()
        player.set_state(self.Gst.State.PLAYING)
        try:
            self.wait_image(widget)
        finally:
            player.set_state(self.Gst.State.NULL)
        self.assertIsNotNone(widget.image)
        self.assertEqual(widget.image.width(), 320)
        self.assertEqual(widget.image.height(), 240)
        # Paint path doesn't crash and puts the frame on screen
        grabbed = widget.grab().toImage()
        self.assertEqual(grabbed.width(), 400)
        # videotestsrc top left is white
        self.assertNotEqual(grabbed.pixel(5, 200) & 0xFFFFFF, 0)

    def test_scaled_to_screen(self):
        """
        Frames larger than the screen are shrunk by gstreamer (aspect kept)
        Zoom and resize while playing keep the video flowing
        """
        from uscope.gui.gstwidget import AppsinkZoomableWidget
        orig = AppsinkZoomableWidget.max_wh
        AppsinkZoomableWidget.max_wh = lambda self: (800, 800)
        try:
            player, widget = self.make_widget((1600, 1200))
        finally:
            AppsinkZoomableWidget.max_wh = orig
        widget.resize(400, 400)
        widget.show()
        bus = player.get_bus()
        player.set_state(self.Gst.State.PLAYING)
        try:
            image = self.wait_image(widget, (800, 600))
            self.assertEqual((image.width(), image.height()), (800, 600))

            # Zoomed in: 800x600 of the frame now fits unscaled
            widget.change_roi_zoom(2.0)
            self.assertEqual(widget.crop["left"], 400)
            self.assertEqual(widget.crop["top"], 300)
            # Mix resizes with zoom changes without waiting for frames
            for i in range(40):
                widget.resize(150 + 13 * i, 700 - 11 * i)
                self.app.processEvents()
                widget.change_roi_zoom([1.0, 2.0, 4.0, 8.0][i % 4])
                self.app.processEvents()
            widget.change_roi_zoom(4.0)
            widget.image = None
            image = self.wait_image(widget, (400, 300))
            self.assertEqual((image.width(), image.height()), (400, 300))
            self.assertIsNone(bus.pop_filtered(self.Gst.MessageType.ERROR))
        finally:
            player.set_state(self.Gst.State.NULL)


if __name__ == "__main__":
    unittest.main()
