#!/usr/bin/env -S uv run
"""
Web video stream tests (/api/v1/video): mock imager fallback and the
gst-videotestsrc pipeline (branch attach / detach / camera restarts)

Run with:
    ./test/unit/test_web_video.py
or
    ./test/run_unit.py test_web_video
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-web-video-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ.setdefault("PYUSCOPE_MOCK_LATENCY", "0")

import asyncio
import io
import json
import time
import unittest

from fastapi.testclient import TestClient
from PIL import Image

from uscope import config as uconfig
from uscope.session import HeadlessSession
from uscope.web.server import make_app
from uscope.web import video

API = "/api/v1"


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def recv(ws):
    """
    ("frame", JPEG bytes), ("msg", dict) or ("close", code)
    """
    m = ws.receive()
    if m["type"] == "websocket.close":
        return "close", m.get("code")
    if m.get("bytes") is not None:
        return "frame", m["bytes"]
    return "msg", json.loads(m["text"])


def collect(ws, frames=1, pred=None, timeout=10.0):
    """
    Read until frames frames arrived after a message matching pred (if any)
    Returns (messages, frames)
    Pings so receive never blocks forever (TestClient has no recv timeout)
    """
    messages = []
    got = []
    matched = pred is None
    deadline = time.time() + timeout
    while time.time() < deadline:
        ws.send_json({"type": "ping"})
        while True:
            kind, payload = recv(ws)
            if kind == "close":
                raise AssertionError(f"closed: {payload}")
            if kind == "frame":
                if matched:
                    got.append(payload)
                    if len(got) >= frames:
                        return messages, got
                continue
            messages.append(payload)
            if not matched and pred(payload):
                matched = True
            if payload["type"] == "pong":
                break
        time.sleep(0.02)
    raise AssertionError(
        f"Timed out: {len(got)} / {frames} frames, messages {messages}")


def jpeg_wh(frame):
    im = Image.open(io.BytesIO(frame))
    assert im.format == "JPEG"
    return im.size


class TestOptions(unittest.TestCase):

    def test_parse(self):
        opts = video.parse_options(video.DEFAULT_OPTIONS, {
            "width": "320",
            "fps": 1000,
            "quality": 1
        })
        self.assertEqual(opts["width"], 320)
        self.assertEqual(opts["height"], video.DEFAULT_OPTIONS["height"])
        self.assertEqual(opts["fps"], video.OPTION_CAPS["fps"][1])
        self.assertEqual(opts["quality"], video.OPTION_CAPS["quality"][0])
        with self.assertRaises(ValueError):
            video.parse_options(video.DEFAULT_OPTIONS, {"widht": 1})
        with self.assertRaises(ValueError):
            video.parse_options(video.DEFAULT_OPTIONS, {"width": "big"})
        with self.assertRaises(ValueError):
            video.parse_options(video.DEFAULT_OPTIONS, {"fps": None})
        # Query string: other parameters (ex: token) are not ours
        self.assertEqual(
            video.parse_options(video.DEFAULT_OPTIONS, {"token": "x"},
                                strict=False), video.DEFAULT_OPTIONS)

    def test_latest_frame_wins(self):

        async def run():
            client = video.VideoClient(asyncio.get_running_loop())
            client.offer_message({"type": "a"})
            for i in range(5):
                client.offer_frame(b"%d" % i)
            client.offer_message({"type": "b"})
            messages, frame, close = await client.next()
            self.assertEqual([m["type"] for m in messages], ["a", "b"])
            self.assertEqual(frame, b"4")
            self.assertIsNone(close)
            self.assertEqual(client.frames_dropped, 4)
            # From another thread
            await asyncio.get_running_loop().run_in_executor(
                None, client.offer_frame, b"5")
            _messages, frame, _close = await asyncio.wait_for(
                client.next(), 5.0)
            self.assertEqual(frame, b"5")
            client.offer_close("bye")
            _messages, frame, close = await client.next()
            self.assertIsNone(frame)
            self.assertEqual(close, "bye")

        asyncio.run(run())


class VideoTestCase(unittest.TestCase):
    # None: microscope config imager (mock-grbl: gst-videotestsrc pipeline)
    imager = "mock"
    imager_config = None

    @classmethod
    def setUpClass(cls):
        # Cached per microscope name: don't inherit another class' imager_config
        uconfig.usc = None
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager=cls.imager,
                                      imager_config=cls.imager_config,
                                      argus_state=False)
        cls.app = make_app(cls.session)
        cls.manager = cls.app.state.web.video
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.session.shutdown()

    def connect(self, query=""):
        return self.client.websocket_connect(API + "/video" + query)

    def status(self):
        r = self.client.get(API + "/video")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def wait_no_streams(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.status()["streams"]:
                return
            time.sleep(0.05)
        raise AssertionError(f"streams left: {self.status()}")


class TestFallback(VideoTestCase):

    def test_stream(self):
        self.assertEqual(self.status()["mode"], "fallback")
        with self.connect("?width=320&quality=50") as ws:
            kind, msg = recv(ws)
            self.assertEqual((kind, msg["type"]), ("msg", "config"))
            self.assertEqual(msg["options"]["width"], 320)
            self.assertEqual(msg["options"]["quality"], 50)
            messages, frames = collect(ws, frames=2)
            info = [m for m in messages if m["type"] == "info"][0]
            src_wh = self.session.imager.wh()
            self.assertEqual((info["source_width"], info["source_height"]),
                             src_wh)
            wh = jpeg_wh(frames[-1])
            self.assertEqual(wh, (info["width"], info["height"]))
            self.assertEqual(wh[0], 320)
            streams = self.status()["streams"]
            self.assertEqual(len(streams), 1)
            self.assertEqual(streams[0]["clients"], 1)
        self.wait_no_streams()

    def test_shared_streams(self):
        with self.connect("?width=200") as ws1, self.connect(
                "?width=200") as ws2, self.connect("?width=300") as ws3:
            for ws in (ws1, ws2, ws3):
                collect(ws)
            streams = sorted(self.status()["streams"],
                             key=lambda s: s["options"]["width"])
            self.assertEqual([(s["options"]["width"], s["clients"])
                              for s in streams], [(200, 2), (300, 1)])
            # Move ws3 to the shared stream
            ws3.send_json({"type": "config", "width": 200})
            messages, frames = collect(ws3,
                                       pred=lambda m: m["type"] == "config")
            self.assertEqual(jpeg_wh(frames[0])[0], 200)
            streams = self.status()["streams"]
            self.assertEqual([(s["options"]["width"], s["clients"])
                              for s in streams], [(200, 3)])
        self.wait_no_streams()

    def test_max_streams(self):
        n = video.VideoManager.MAX_STREAMS
        sockets = [
            self.connect("?width=%u" % (100 + 100 * i)) for i in range(n + 1)
        ]
        try:
            for ws in sockets:
                ws.__enter__()
                collect(ws)
            streams = self.status()["streams"]
            self.assertEqual(len(streams), n)
            # Got the closest one
            ws = sockets[-1]
            ws.send_json({"type": "config", "width": 100 + 100 * n})
            messages, _frames = collect(ws,
                                        pred=lambda m: m["type"] == "config")
            config = [m for m in messages if m["type"] == "config"][-1]
            self.assertEqual(config["options"]["width"], 100 * n)
        finally:
            for ws in sockets:
                ws.__exit__(None, None, None)
        self.wait_no_streams()

    def test_bad_config(self):
        with self.connect() as ws:
            for bad in ({
                    "type": "config",
                    "width": "x"
            }, {
                    "type": "config",
                    "bogus": 1
            }, {
                    "type": "nope"
            }, [1]):
                ws.send_json(bad)
                messages, _frames = collect(
                    ws, frames=0, pred=lambda m: m["type"] == "error")
            ws.send_json({"type": "config", "quality": 20})
            messages, _frames = collect(ws,
                                        pred=lambda m: m["type"] == "config")
            config = [m for m in messages if m["type"] == "config"][-1]
            self.assertEqual(config["options"]["quality"], 20)

    def test_invalid_json(self):
        with self.connect() as ws:
            for send, payload, detail in (
                (ws.send_text, "{", "invalid JSON"),
                (ws.send_text, "null", "expected object"),
                (ws.send_bytes, b'{"type": "ping"}', "text message"),
            ):
                send(payload)
                messages, _frames = collect(
                    ws, frames=0, pred=lambda m: m["type"] == "error")
                errors = [m for m in messages if m["type"] == "error"]
                self.assertIn(detail, errors[0]["detail"])
            # Still streaming and configurable
            ws.send_json({"type": "config", "quality": 30})
            messages, frames = collect(ws,
                                       pred=lambda m: m["type"] == "config")
            config = [m for m in messages if m["type"] == "config"][-1]
            self.assertEqual(config["options"]["quality"], 30)
            self.assertEqual(len(frames), 1)
        self.wait_no_streams()

    def test_busy_fps(self):
        stream = video.FallbackStream(self.manager,
                                      dict(video.DEFAULT_OPTIONS, fps=20))
        self.assertEqual(stream.fps(), 20)
        self.manager.busy = lambda: True
        try:
            self.assertEqual(stream.fps(), video.BUSY_FPS)
        finally:
            del self.manager.busy

    def test_state(self):
        r = self.client.get(API + "/state")
        self.assertEqual(r.json()["video"]["mode"], "fallback")
        self.assertEqual(r.json()["video"]["max_fps"], video.FALLBACK_MAX_FPS)


class GstVideoTestCase(VideoTestCase):
    imager = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # No video branch
        cls.pads = cls.tee_pads()
        cls.children = cls.session.vidpip.player.get_children_count()

    def tearDown(self):
        self.wait_detached()

    @classmethod
    def tee_pads(cls):
        tee = cls.session.vidpip.tee_vc or cls.session.vidpip.tee_raw
        return tee.numsrcpads

    def wait_detached(self, timeout=5.0):
        """
        Branch removed (finishes shortly after the stream is gone from status)
        """
        pads = self.pads
        children = self.children
        self.wait_no_streams()
        player = self.session.vidpip.player
        deadline = time.time() + timeout
        while time.time() < deadline:
            if (self.tee_pads(), player.get_children_count()) == (pads,
                                                                  children):
                return
            time.sleep(0.05)
        self.assertEqual(self.tee_pads(), pads)
        self.assertEqual(player.get_children_count(), children)

    def wait_info(self, ws, source_wh, timeout=20.0):
        """
        Wait for the geometry to change to source_wh, then return a frame from it
        """

        def pred(m):
            return m["type"] == "info" and (
                m["source_width"], m["source_height"]) == tuple(source_wh)

        messages, frames = collect(ws, frames=2, pred=pred, timeout=timeout)
        info = [m for m in messages if pred(m)][-1]
        # A frame or two from before the change may still be in flight
        self.assertEqual(jpeg_wh(frames[-1]), (info["width"], info["height"]))
        return info


class TestGst(GstVideoTestCase):

    def test_attach_detach(self):
        self.assertEqual(self.status()["mode"], "gst")
        pads = self.pads
        children = self.children
        with self.connect("?width=400&height=400&fps=30") as ws:
            messages, frames = collect(ws, frames=3)
            info = [m for m in messages if m["type"] == "info"][0]
            self.assertEqual((info["source_width"], info["source_height"]),
                             self.session.usc.imager.cropped_wh())
            # 800x750 => fit in 400x400, even
            self.assertEqual((info["width"], info["height"]), (400, 374))
            self.assertEqual(jpeg_wh(frames[-1]), (400, 374))
            self.assertEqual(self.tee_pads(), pads + 1)
            self.assertEqual(self.session.vidpip.player.get_children_count(),
                             children + 1)
        self.wait_detached()
        # Again: a fresh branch
        with self.connect("?width=200") as ws:
            _messages, frames = collect(ws)
            self.assertEqual(jpeg_wh(frames[0])[0], 200)
        self.wait_detached()

    def test_rate(self):
        with self.connect("?fps=4") as ws:
            collect(ws)
            tstart = time.time()
            _messages, frames = collect(ws, frames=8)
            dt = time.time() - tstart
            # 8 frames at 4 fps: ~2 s (videotestsrc is 30 fps)
            self.assertGreater(dt, 1.4)
            self.assertLess(dt, 4.0)

    def test_quality(self):
        sizes = {}
        for quality in (10, 95):
            with self.connect("?width=640&quality=%u" % quality) as ws:
                _messages, frames = collect(ws, frames=2)
                sizes[quality] = len(frames[-1])
        self.assertLess(sizes[10], sizes[95])

    def test_snapshot_while_streaming(self):
        with self.connect("?width=320&fps=30") as ws:
            collect(ws)
            capim = self.session.take_snapshot(user="video")
            self.assertEqual(capim.image.size,
                             self.session.usc.imager.final_wh())
            self.assertTrue(os.path.exists(capim.meta["save_filename"]))
            collect(ws, frames=3)

    def test_scan_while_streaming(self):
        corners = {
            "ll": {
                "x": 10.0,
                "y": 10.0,
                "z": 0.0
            },
            "ul": {
                "x": 10.0,
                "y": 11.0,
                "z": 0.0
            },
            "lr": {
                "x": 11.0,
                "y": 10.0,
                "z": 0.0
            },
        }
        with self.connect("?width=320&fps=30") as ws:
            collect(ws)
            r = self.client.put(API + "/scan/xy3p/corners", json=corners)
            self.assertEqual(r.status_code, 200, r.text)
            r = self.client.post(API + "/scan", json={"name": "video"})
            self.assertEqual(r.status_code, 202, r.text)
            scans = self.app.state.web.scans
            deadline = time.time() + 60.0
            while time.time() < deadline:
                scan = scans.status()
                if scan["state"] == "idle" and scan["last"]:
                    break
                if self.manager.busy():
                    # Reduced rate, not stopped
                    collect(ws)
                time.sleep(0.05)
            self.assertEqual(scans.status()["last"]["result"], "ok")
            # Still streaming at full rate after
            collect(ws, frames=5, timeout=2.0)

    def test_crash_recovery(self):
        with self.connect("?width=320") as ws:
            collect(ws)
            self.session.recover_video_crash()
            collect(ws, frames=3)
            self.assertTrue(self.session.vidpip.ok)
            self.assertEqual(len(self.status()["streams"]), 1)

    def test_failed_branch(self):
        """
        A broken preview branch must not stop the camera
        """
        with self.connect("?width=320") as ws:
            collect(ws)
            stream = list(self.manager.streams.values())[0]
            post_error(stream.convert_capsfilter)
            closed = None
            deadline = time.time() + 10.0
            while time.time() < deadline and closed is None:
                kind, payload = recv(ws)
                if kind == "close":
                    closed = payload
            self.assertEqual(closed, 1011)
        self.wait_detached()
        self.assertTrue(self.session.vidpip.ok)
        capim = self.session.take_snapshot(user="after_fail")
        self.assertTrue(os.path.exists(capim.meta["save_filename"]))
        # Reconnect: new stream
        with self.connect("?width=320") as ws:
            collect(ws, frames=2)


def post_error(element):
    from uscope.gst_util import Gst
    from gi.repository import GLib

    err = GLib.Error.new_literal(Gst.StreamError.quark(), "test error",
                                 Gst.StreamError.FAILED)
    element.post_message(Gst.Message.new_error(element, err, "test"))


class TestGstGeometry(GstVideoTestCase):
    imager_config = {
        "crop_fractions": {
            "top": 0.0,
            "bottom": 0.0,
            "left": 0.25,
            "right": 0.25
        }
    }

    def test_geometry_change(self):
        cropped = self.session.usc.imager.cropped_wh()
        self.assertEqual(cropped, (400, 750))
        with self.connect("?width=300&height=300") as ws:
            info = self.wait_info(ws, cropped)
            self.assertEqual((info["width"], info["height"]), (160, 300))
            self.assertTrue(self.session.set_crop_enabled(False))
            info = self.wait_info(ws, (800, 750))
            self.assertEqual((info["width"], info["height"]), (300, 280))
            self.assertTrue(self.session.set_crop_enabled(True))
            info = self.wait_info(ws, cropped)
            self.assertEqual((info["width"], info["height"]), (160, 300))
        self.wait_no_streams()


class TestGst16Bit(GstVideoTestCase):
    imager_config = {"format": "ARGB64"}

    def test_stream(self):
        self.assertEqual(self.session.vidpip.get_capture_format(), "ARGB64")
        with self.connect("?width=320") as ws:
            _messages, frames = collect(ws, frames=2)
            self.assertEqual(jpeg_wh(frames[-1]), (320, 300))
        self.wait_no_streams()


if __name__ == "__main__":
    unittest.main()
