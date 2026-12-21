#!/usr/bin/env -S uv run
"""
Web server API tests: FastAPI TestClient against a HeadlessSession

Run with:
    ./test/unit/test_web.py
or
    ./test/run_unit.py test_web
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-web-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ.setdefault("PYUSCOPE_MOCK_LATENCY", "0")

import io
import threading
import time
import unittest
from unittest import mock
import zipfile

from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect

from uscope.session import HeadlessSession
from uscope.web.server import make_app
from uscope.web import scan as web_scan

API = "/api/v1"


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def wait_for(ws, pred, timeout=10.0):
    """
    Return the first event matching pred(msg)
    Pings so receive never blocks forever (TestClient has no recv timeout)
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        ws.send_json({"type": "ping"})
        while True:
            msg = ws.receive_json()
            if pred(msg):
                return msg
            if msg["type"] == "pong":
                break
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for event")


class WebTestCase(unittest.TestCase):
    # None: microscope config imager (mock-grbl: gst-videotestsrc pipeline)
    imager = "mock"
    token = None

    @classmethod
    def setUpClass(cls):
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager=cls.imager,
                                      argus_state=False)
        cls.app = make_app(cls.session, token=cls.token)
        cls.ctx = cls.app.state.web
        cls.client = TestClient(cls.app)
        # Runs the lifespan (event hub, jogger)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.session.shutdown()

    def get(self, path, **kwargs):
        return self.client.get(API + path, **kwargs)

    def post(self, path, json=None, **kwargs):
        return self.client.post(API + path, json=json, **kwargs)

    def put(self, path, json=None, **kwargs):
        return self.client.put(API + path, json=json, **kwargs)

    def assertStatus(self, r, code):
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def wait_idle(self, timeout=30.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            scan = self.ctx.scans.status()
            if (scan["state"] == "idle" and not scan["postprocessing"]
                    and self.session.motion_thread.wait_idle(0.1)):
                return
            time.sleep(0.05)
        raise AssertionError("Timed out waiting for idle")

    def move_wait(self, **pos):
        self.assertStatus(self.post("/motion/move", {
            **pos, "wait": True
        }), 200)


class TestState(WebTestCase):

    def test_state(self):
        j = self.assertStatus(self.get("/state"), 200)
        for k in ("version", "microscope", "position", "limits", "objective",
                  "imager", "status", "scan", "xy3p", "snapshot", "jog"):
            self.assertIn(k, j)
        self.assertEqual(j["microscope"]["model"], "mock-grbl")
        self.assertEqual(j["limits"]["axes"], ["x", "y", "z"])
        self.assertEqual(j["limits"]["maxs"]["x"], 120.0)
        self.assertEqual(j["objective"]["name"], "5X")
        self.assertIn("busy", j["status"])
        self.assertEqual(j["scan"]["state"], "idle")
        self.assertEqual(j["snapshot"]["formats"], ["jpg", "tif"])

    def test_docs(self):
        self.assertEqual(self.client.get("/docs").status_code, 200)
        j = self.client.get("/openapi.json").json()
        self.assertIn(API + "/motion/move", j["paths"])

    def test_index(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("static/app.js", r.text)

    def test_log(self):
        self.session.log("test_log marker")
        lines = self.assertStatus(self.get("/log"), 200)["lines"]
        self.assertIn("test_log marker", [l["msg"] for l in lines])


class TestMotion(WebTestCase):

    def test_move_absolute(self):
        j = self.assertStatus(
            self.post("/motion/move", {
                "x": 2.0,
                "y": 3.0,
                "wait": True
            }), 200)
        self.assertEqual(j["target"], {"x": 2.0, "y": 3.0})
        pos = self.assertStatus(self.get("/motion/position"), 200)
        self.assertAlmostEqual(pos["x"], 2.0, places=3)
        self.assertAlmostEqual(pos["y"], 3.0, places=3)

    def test_move_relative(self):
        self.move_wait(x=5.0, y=5.0)
        j = self.assertStatus(
            self.post("/motion/move", {
                "x": 1.0,
                "relative": True,
                "wait": True
            }), 200)
        self.assertAlmostEqual(j["target"]["x"], 6.0, places=3)
        pos = self.assertStatus(self.get("/motion/position"), 200)
        self.assertAlmostEqual(pos["x"], 6.0, places=3)
        self.assertAlmostEqual(pos["y"], 5.0, places=3)

    def test_soft_limits(self):
        self.move_wait(x=1.0, y=1.0)
        j = self.assertStatus(self.post("/motion/move", {"x": 1000.0}), 400)
        self.assertIn("out of range", j["detail"])
        # Relative checked against the target
        self.assertStatus(
            self.post("/motion/move", {
                "x": -2.0,
                "relative": True
            }), 400)
        pos = self.assertStatus(self.get("/motion/position"), 200)
        self.assertAlmostEqual(pos["x"], 1.0, places=3)

    def test_bad_move(self):
        self.assertStatus(self.post("/motion/move", {}), 400)
        self.assertStatus(self.post("/motion/move", {"x": "abc"}), 422)

    def test_limits(self):
        j = self.assertStatus(self.get("/motion/limits"), 200)
        self.assertEqual(j["mins"], {"x": 0.0, "y": 0.0})

    def test_stop(self):
        self.assertStatus(self.post("/motion/stop"), 200)
        # Stop is asynchronous: a move right after may still be failed
        self.session.motion_thread.wait_idle(2.0)
        time.sleep(0.2)
        self.move_wait(x=1.0)

    def test_busy(self):
        self.ctx.scans.starting = True
        try:
            self.assertStatus(self.post("/motion/move", {"x": 1.0}), 409)
            self.assertStatus(self.post("/objective", {"name": "10X"}), 409)
            self.assertStatus(self.post("/snapshots", {}), 409)
            self.assertStatus(self.post("/scan", {}), 409)
        finally:
            self.ctx.scans.starting = False


class TestObjective(WebTestCase):

    def test_objective(self):
        j = self.assertStatus(self.get("/objective"), 200)
        self.assertEqual(j["names"], ["5X", "10X", "20X"])
        try:
            j = self.assertStatus(self.post("/objective", {"name": "10X"}),
                                  200)
            self.assertEqual(j["name"], "10X")
            self.assertEqual(j["config"]["magnification"], 10)
            self.assertEqual(self.session.get_active_objective(), "10X")
            self.assertStatus(self.post("/objective", {"name": "1000X"}), 400)
            self.assertEqual(self.session.get_active_objective(), "10X")
        finally:
            self.session.set_active_objective("5X")


class TestSnapshots(WebTestCase):

    def test_snapshot(self):
        j = self.assertStatus(self.post("/snapshots", {"name": "web"}), 201)
        self.assertTrue(j["id"].endswith("_web.jpg"), j["id"])
        self.assertTrue(
            os.path.exists(os.path.join(self.session.snapshot_dir(), j["id"])))
        listing = self.assertStatus(self.get("/snapshots"), 200)
        self.assertIn(j["id"], [s["id"] for s in listing["snapshots"]])
        r = self.client.get("/" + j["url"])
        self.assertEqual(r.status_code, 200)
        im = Image.open(io.BytesIO(r.content))
        self.assertEqual(im.size, (800, 750))
        r = self.client.get("/" + j["thumbnail_url"], params={"size": 64})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        im = Image.open(io.BytesIO(r.content))
        self.assertEqual(max(im.size), 64)

    def test_tif(self):
        j = self.assertStatus(
            self.post("/snapshots", {
                "name": "webtif",
                "format": "tif"
            }), 201)
        self.assertTrue(j["id"].endswith(".tif"), j["id"])
        r = self.client.get("/" + j["thumbnail_url"])
        self.assertEqual(r.status_code, 200)

    def test_bad(self):
        self.assertStatus(self.post("/snapshots", {"name": "../x"}), 400)
        self.assertStatus(self.post("/snapshots", {"name": ""}), 400)
        self.assertStatus(self.post("/snapshots", {"format": "bmp"}), 400)
        self.assertStatus(self.get("/snapshots/nope.jpg"), 404)
        # Clients normalize ".." away: check the name check itself
        for name in ("", ".", "..", "a/b", "a\\b"):
            with self.assertRaises(ValueError):
                web_scan.check_entry_name(name)
        self.assertStatus(self.get("/snapshots/nope.jpg/thumbnail"), 404)


class TestXY3P(WebTestCase):

    def setUp(self):
        self.wait_idle()
        self.session.xy3p.clear()

    def set_corners(self):
        return self.assertStatus(
            self.put(
                "/scan/xy3p/corners", {
                    "ll": {
                        "x": 10.0,
                        "y": 10.0,
                        "z": 0.0
                    },
                    "ul": {
                        "x": 10.0,
                        "y": 10.5,
                        "z": 0.0
                    },
                    "lr": {
                        "x": 10.5,
                        "y": 10.0,
                        "z": 0.0
                    },
                }), 200)

    def test_corners(self):
        j = self.set_corners()
        self.assertTrue(j["complete"])
        self.assertEqual(j["corners"]["ul"], {"x": 10.0, "y": 10.5, "z": 0.0})
        self.assertIsNone(j["plan_error"])
        plan = j["plan"]
        self.assertGreater(plan["cols"], 1)
        self.assertGreater(plan["rows"], 1)
        self.assertEqual(plan["images"], plan["cols"] * plan["rows"])
        self.assertEqual(self.get("/state").json()["xy3p"]["plan"], plan)
        j = self.assertStatus(
            self.client.delete(API + "/scan/xy3p/corners/ul"), 200)
        self.assertFalse(j["complete"])
        self.assertNotIn("ul", j["corners"])
        self.assertIsNone(j["plan"])
        self.assertIn("ul", j["plan_error"])
        j = self.assertStatus(self.client.delete(API + "/scan/xy3p/corners"),
                              200)
        self.assertEqual(j["corners"], {})

    def test_corner_from_position(self):
        self.move_wait(x=3.0, y=4.0)
        j = self.assertStatus(self.put("/scan/xy3p/corners/ll"), 200)
        self.assertAlmostEqual(j["corners"]["ll"]["x"], 3.0, places=3)
        self.assertAlmostEqual(j["corners"]["ll"]["y"], 4.0, places=3)
        j = self.assertStatus(
            self.put("/scan/xy3p/corners/lr", {
                "x": 5.0,
                "y": 4.0
            }), 200)
        self.assertEqual(j["corners"]["lr"], {"x": 5.0, "y": 4.0})

    def test_bad_corner(self):
        self.assertStatus(self.put("/scan/xy3p/corners/xx"), 404)
        self.assertStatus(self.put("/scan/xy3p/corners", {"xx": None}), 400)
        self.assertStatus(self.put("/scan/xy3p/corners/ll", {"x": 1.0}), 422)
        # Not set
        self.assertStatus(self.post("/scan/xy3p/corners/ul/goto"), 409)

    def test_goto(self):
        self.set_corners()
        j = self.assertStatus(
            self.post("/scan/xy3p/corners/ul/goto", params={"wait": True}),
            200)
        self.assertEqual(j["target"]["y"], 10.5)
        pos = self.session.motion_thread.get_pos_cache()
        self.assertAlmostEqual(pos["y"], 10.5, places=3)

    def test_scan_incomplete(self):
        self.assertStatus(self.post("/scan", {}), 400)
        self.assertStatus(self.post("/scan/pause"), 409)
        self.assertStatus(self.post("/scan/stop"), 409)

    def test_scan_bad_name(self):
        self.set_corners()
        self.assertStatus(self.post("/scan", {"name": "a/b"}), 400)

    def test_scan(self):
        plan = self.set_corners()["plan"]
        j = self.assertStatus(
            self.post("/scan", {
                "name": "webscan",
                "quick_pano": True
            }), 202)
        self.assertIn(j["state"], ("running", "idle"))
        self.wait_idle()
        scan = self.assertStatus(self.get("/scan"), 200)
        self.assertEqual(scan["state"], "idle")
        self.assertEqual(scan["last"]["result"], "ok")
        scan_id = scan["last"]["id"]
        self.assertTrue(scan_id.endswith("_webscan"), scan_id)

        scans = self.assertStatus(self.get("/scans"), 200)["scans"]
        self.assertIn(scan_id, [s["id"] for s in scans])
        info = self.assertStatus(self.get(f"/scans/{scan_id}"), 200)
        self.assertEqual(info["images"], plan["images"])
        self.assertTrue(info["quick_pano"])
        self.assertGreater(info["size"], 0)
        self.assertEqual(info["zip_url"], f"api/v1/scans/{scan_id}.zip")
        self.assertEqual(info["quick_pano_url"],
                         f"api/v1/scans/{scan_id}/quick_pano")

        r = self.get(f"/scans/{scan_id}/quick_pano")
        self.assertEqual(r.status_code, 200)
        Image.open(io.BytesIO(r.content))

        r = self.get(f"/scans/{scan_id}.zip")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/zip")
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        self.assertIsNone(zf.testzip())
        names = zf.namelist()
        self.assertIn(f"{scan_id}/uscan.log", names)
        self.assertIn(f"{scan_id}/{web_scan.QUICK_PANO}", names)
        images = [n for n in names if n.endswith(".jpg")]
        # + quick pano
        self.assertEqual(len(images), info["images"] + 1)

        self.assertStatus(self.get("/scans/nope"), 404)
        self.assertStatus(self.get("/scans/nope.zip"), 404)
        self.assertStatus(self.get("/scans/nope/quick_pano"), 404)

    def test_quick_pano_on_demand(self):
        self.set_corners()
        self.assertStatus(self.post("/scan", {"name": "webnopano"}), 202)
        self.wait_idle()
        scan_id = self.get("/scan").json()["last"]["id"]
        info = self.assertStatus(self.get(f"/scans/{scan_id}"), 200)
        self.assertFalse(info["quick_pano"])
        self.assertIsNone(info["quick_pano_url"])
        self.assertStatus(self.get(f"/scans/{scan_id}/quick_pano"), 404)
        info = self.assertStatus(self.post(f"/scans/{scan_id}/quick_pano"),
                                 200)
        self.assertTrue(info["quick_pano"])
        r = self.get(f"/scans/{scan_id}/quick_pano")
        self.assertEqual(r.status_code, 200)
        Image.open(io.BytesIO(r.content))
        self.assertStatus(self.post("/scans/nope/quick_pano"), 404)

    def test_quick_pano_bad_scan(self):
        os.makedirs(os.path.join(self.session.scan_dir(), "notascan"),
                    exist_ok=True)
        self.assertStatus(self.post("/scans/notascan/quick_pano"), 422)
        self.assertFalse(self.get("/scan").json()["postprocessing"])

    def test_scan_stop(self):
        # Big enough to still be running when stopped
        self.assertStatus(
            self.put(
                "/scan/xy3p/corners", {
                    "ll": {
                        "x": 10.0,
                        "y": 10.0
                    },
                    "ul": {
                        "x": 10.0,
                        "y": 40.0
                    },
                    "lr": {
                        "x": 40.0,
                        "y": 10.0
                    },
                }), 200)
        self.assertStatus(self.post("/scan", {"name": "webstop"}), 202)
        deadline = time.time() + 10
        while not self.session.scan_runner.progress_ts():
            self.assertLess(time.time(), deadline)
            time.sleep(0.01)
        j = self.assertStatus(self.post("/scan/pause"), 200)
        self.assertEqual(j["state"], "paused")
        self.assertStatus(self.post("/scan/resume"), 200)
        self.assertStatus(self.post("/scan/stop"), 200)
        self.wait_idle()
        scan = self.assertStatus(self.get("/scan"), 200)
        self.assertEqual(scan["last"]["result"], "stopped")


class TestDieSetup(WebTestCase):

    def setUp(self):
        self.plugin = self.ctx.die_setup.runner.plugin
        self.release = threading.Event()
        self.entered = threading.Event()

    def tearDown(self):
        self.release.set()
        self.wait_die_setup()
        # Instance attribute: back to the script's run_test()
        self.plugin.__dict__.pop("run_test", None)

    def wait_die_setup(self, timeout=60.0):
        deadline = time.time() + timeout
        while self.ctx.die_setup.is_running():
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        return self.assertStatus(self.get("/die_setup"), 200)

    def block_run(self):
        """
        Script run blocks until self.release: deterministic "running" state
        """

        def run_test():
            self.entered.set()
            while not self.release.wait(0.05):
                self.plugin.check_running()
            self.plugin.planner_set_xy3p_corners({
                "ll": {
                    "x": 1.0,
                    "y": 1.0
                },
                "ul": {
                    "x": 1.0,
                    "y": 3.0
                },
                "lr": {
                    "x": 3.0,
                    "y": 1.0
                },
            })

        self.plugin.run_test = run_test

    def start_blocked(self):
        self.block_run()
        self.assertStatus(self.post("/die_setup", {}), 202)
        self.assertTrue(self.entered.wait(10.0))

    def test_inputs(self):
        j = self.assertStatus(self.get("/die_setup"), 200)
        self.assertEqual(j["state"], "idle")
        inputs = {i["key"]: i for i in j["inputs"]}
        self.assertIn("border", inputs)
        self.assertIn("exposure", inputs)
        self.assertEqual(inputs["border"]["type"], "float")
        self.assertIn("values", inputs["exposure"])
        # Scan inputs: POST /scan owns these
        for key in ("after", "stacking", "drift", "name"):
            self.assertNotIn(key, inputs)
        state = self.assertStatus(self.get("/state"), 200)
        self.assertEqual(state["die_setup"]["state"], "idle")

    def test_bad_inputs(self):
        j = self.assertStatus(
            self.post("/die_setup", {"inputs": {"bogus": 1}}), 400)
        self.assertIn("bogus", j["detail"])
        self.assertStatus(
            self.post("/die_setup", {"inputs": {"border": "abc"}}), 400)
        self.assertStatus(
            self.post("/die_setup", {"inputs": {"exposure": "Maybe"}}), 400)
        # The script's own scan step can't be requested
        self.assertStatus(
            self.post("/die_setup", {"inputs": {"after": "Scan"}}), 400)
        self.assertFalse(self.ctx.die_setup.is_running())

    def test_interlocks(self):
        self.start_blocked()
        j = self.assertStatus(self.get("/die_setup"), 200)
        self.assertEqual(j["state"], "running")
        self.assertStatus(self.post("/die_setup", {}), 409)
        j = self.assertStatus(self.post("/motion/move", {"x": 1.0}), 409)
        self.assertIn("Die setup", j["detail"])
        self.assertStatus(self.post("/scan", {"name": "diebusy"}), 409)
        self.assertStatus(self.put("/scan/xy3p/corners", {}), 409)
        legacy = self.client.get("/run/move_absolute", params={"axis.x": 1})
        self.assertEqual(legacy.json()["status"], 409)
        with self.assertRaises(RuntimeError):
            self.ctx.jogger.jog(object(), {"x": 1.0})
        self.release.set()
        j = self.wait_die_setup()
        self.assertEqual(j["state"], "idle")
        self.assertEqual(j["last"]["result"], "ok")
        self.assertEqual(j["last"]["corners"]["ul"]["y"], 3.0)
        # Unlocked
        self.move_wait(x=1.0, y=1.0)

    def test_simultaneous_scan_and_die_setup(self):
        # Pause after admission but before ScanTracker publishes starting.
        def starting(**kwargs):
            self.entered.set()
            self.release.wait(5)

        results = []
        with mock.patch.object(self.ctx.scans, "start_xy3p", starting):
            worker = threading.Thread(
                target=lambda: results.append(self.post("/scan", {})))
            worker.start()
            try:
                self.assertTrue(self.entered.wait(5))
                self.assertStatus(self.post("/die_setup", {}), 409)
                self.assertStatus(self.get("/state"), 200)
            finally:
                self.release.set()
                worker.join(5)
        self.assertStatus(results[0], 202)
        self.assertIsNone(self.ctx.operations.busy_reason())

    def test_stop(self):
        self.assertStatus(self.post("/die_setup/stop"), 409)
        self.start_blocked()
        self.assertStatus(self.post("/die_setup/stop"), 200)
        j = self.wait_die_setup()
        self.assertEqual(j["last"]["result"], "failed")
        self.assertEqual(j["last"]["error"], "Aborted")
        self.assertIsNone(j["last"]["corners"])

    def test_events(self):
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            self.start_blocked()
            msg = wait_for(
                ws, lambda m: m["type"] == "die_setup" and m["die_setup"][
                    "state"] == "running")
            self.assertNotIn("inputs", msg["die_setup"])
            self.release.set()
            msg = wait_for(
                ws, lambda m: m["type"] == "die_setup" and m["die_setup"][
                    "state"] == "idle")
            self.assertEqual(msg["die_setup"]["last"]["result"], "ok")

    def test_no_die(self):
        # Mock imager test pattern: no die corner to find
        self.assertStatus(
            self.post("/die_setup", {"inputs": {
                "save_debug": "No"
            }}), 202)
        j = self.wait_die_setup()
        self.assertEqual(j["last"]["result"], "failed")
        self.assertTrue(j["last"]["error"])
        self.assertIsNone(j["last"]["corners"])
        self.assertTrue(j["milestone"])


class TestEvents(WebTestCase):

    def setUp(self):
        self.wait_idle()

    def test_hello(self):
        with self.client.websocket_connect(API + "/events") as ws:
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "hello")
            self.assertIn("position", msg["state"])
            self.assertIsInstance(msg["log"], list)

    def test_position_status_log(self):
        self.move_wait(x=1.0, y=1.0)
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            self.post("/motion/move", {"x": 4.0, "y": 2.0})
            wait_for(
                ws, lambda m: m["type"] == "position" and abs(m["pos"]["x"] -
                                                              4.0) < 1e-3)
            self.session.log("test_events marker")
            wait_for(
                ws, lambda m: m["type"] == "log" and m["msg"] ==
                "test_events marker")
            self.session.set_active_objective("20X")
            try:
                wait_for(
                    ws,
                    lambda m: m["type"] == "objective" and m["name"] == "20X")
            finally:
                self.session.set_active_objective("5X")

    def test_xy3p_and_scan_events(self):
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            self.put(
                "/scan/xy3p/corners", {
                    "ll": {
                        "x": 10.0,
                        "y": 10.0
                    },
                    "ul": {
                        "x": 10.0,
                        "y": 10.5
                    },
                    "lr": {
                        "x": 10.5,
                        "y": 10.0
                    },
                })
            wait_for(ws,
                     lambda m: m["type"] == "xy3p" and len(m["corners"]) == 3)
            self.assertStatus(self.post("/scan", {"name": "events"}), 202)
            msg = wait_for(
                ws, lambda m: m["type"] == "scan" and m["scan"]["last"] and m[
                    "scan"]["last"]["name"] == "events")
            self.assertEqual(msg["scan"]["last"]["result"], "ok")

    def test_bad_messages(self):
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            ws.send_json({"type": "bogus"})
            msg = wait_for(ws, lambda m: m["type"] == "error")
            self.assertIn("bogus", msg["detail"])
            ws.send_json([1, 2])
            wait_for(ws, lambda m: m["type"] == "error")
            ws.send_json({"type": "jog", "axes": {"q": 1.0}})
            msg = wait_for(ws, lambda m: m["type"] == "error")
            self.assertIn("axis", msg["detail"])

    def test_jog_deadman(self):
        self.move_wait(x=10.0, y=10.0)
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            for _i in range(4):
                ws.send_json({"type": "jog", "axes": {"x": 1.0}})
                time.sleep(0.15)
            self.assertTrue(self.ctx.jogger.is_jogging())
            # Stop sending keepalives
            msg = wait_for(ws, lambda m: m["type"] == "jog", timeout=5.0)
            self.assertEqual(msg["state"], "stopped")
            self.assertFalse(self.ctx.jogger.is_jogging())
        self.wait_idle()
        time.sleep(0.5)
        x1 = self.session.motion_thread.get_pos_cache()["x"]
        self.assertGreater(x1, 10.0)
        time.sleep(0.5)
        self.session.motion_thread.command("update_pos_cache", block=True)
        x2 = self.session.motion_thread.get_pos_cache()["x"]
        self.assertAlmostEqual(x1, x2, places=3)

    def test_jog_stop(self):
        self.move_wait(x=10.0, y=10.0)
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            ws.send_json({"type": "jog", "axes": {"y": 0.5}})
            time.sleep(0.3)
            ws.send_json({"type": "jog_stop"})
            wait_for(ws, lambda m: m["type"] == "pong")
            self.assertFalse(self.ctx.jogger.is_jogging())

    def test_jog_disconnect(self):
        self.move_wait(x=10.0, y=10.0)
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            ws.send_json({"type": "jog", "axes": {"x": 0.5}})
            wait_for(ws, lambda m: m["type"] == "pong")
            self.assertTrue(self.ctx.jogger.is_jogging())
        deadline = time.time() + 2.0
        while self.ctx.jogger.is_jogging():
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)

    def test_jog_refused_while_scanning(self):
        self.ctx.scans.starting = True
        try:
            with self.client.websocket_connect(API + "/events") as ws:
                ws.receive_json()
                ws.send_json({"type": "jog", "axes": {"x": 0.5}})
                msg = wait_for(ws, lambda m: m["type"] == "error")
                self.assertIn("scan", msg["detail"])
        finally:
            self.ctx.scans.starting = False

    def test_scan_refused_while_jogging(self):
        owner = object()
        self.ctx.jogger.jog(owner, {"x": 0.1})
        try:
            self.assertStatus(self.post("/scan", {"autofocus": True}), 409)
        finally:
            self.ctx.jogger.release(owner)

    def test_malformed_event_recovery(self):
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            for payload in ("{", "null"):
                ws.send_text(payload)
                wait_for(ws, lambda m: m["type"] == "error")
            # Not UTF-8
            ws.send_bytes(b"\xff\xfe")
            msg = wait_for(ws, lambda m: m["type"] == "error")
            self.assertIn("malformed JSON", msg["detail"])
            ws.send_json({"type": "ping"})
            wait_for(ws, lambda m: m["type"] == "pong")


class TestScanList(WebTestCase):

    def test_limit_one(self):
        scan_dir = self.session.scan_dir()
        # Newer than any scan another test made
        tnew = time.time() + 1000
        for i, name in enumerate(("list_a", "list_b", "list_c")):
            d = os.path.join(scan_dir, name)
            os.makedirs(d)
            self.addCleanup(shutil.rmtree, d, ignore_errors=True)
            Image.new("RGB", (4, 4)).save(os.path.join(d, "c000_r000.jpg"))
            os.utime(d, (tnew + i, tnew + i))
        with mock.patch.object(web_scan,
                               "scan_info",
                               wraps=web_scan.scan_info) as scan_info:
            j = self.assertStatus(self.get("/scans", params={"limit": 1}),
                                  200)
        self.assertEqual([s["id"] for s in j["scans"]], ["list_c"])
        self.assertEqual(j["scans"][0]["images"], 1)
        # Only the listed scan was walked
        self.assertEqual([c.args[1] for c in scan_info.call_args_list],
                         ["list_c"])
        self.assertStatus(self.get("/scans", params={"limit": 0}), 422)


class TestLegacy(WebTestCase):

    def test_position_move(self):
        r = self.client.get("/run/move_absolute",
                            params={
                                "axis.x": 2.5,
                                "axis.y": 1.5
                            })
        self.assertEqual(r.json(), {"status": 200})
        j = self.client.get("/get/position").json()
        self.assertEqual(j["status"], 200)
        self.assertAlmostEqual(j["data"]["x"], 2.5, places=3)
        r = self.client.post("/run/move_relative", params={"axis.x": 1.0})
        self.assertEqual(r.json(), {"status": 200})
        j = self.client.get("/get/position").json()
        self.assertAlmostEqual(j["data"]["x"], 3.5, places=3)
        # Errors: HTTP 200, status in the body
        r = self.client.get("/run/move_absolute", params={"axis.x": 1000})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], 500)

    def test_objective(self):
        try:
            self.assertEqual(
                self.client.get("/set/active_objective/10X").json(),
                {"status": 200})
            self.assertEqual(
                self.client.get("/get/active_objective").json()["data"], "10X")
            self.assertEqual(
                self.client.post("/set/active_objective/1000X").json(),
                {"status": 400})
            j = self.client.get("/get/objectives").json()
            self.assertIn("5X", j["data"])
        finally:
            self.session.set_active_objective("5X")

    def test_status(self):
        j = self.client.get("/get/system_status").json()
        self.assertIn("motion", j["data"])
        self.assertIn(
            self.client.get("/get/is_idle").json()["data"], (True, False))
        self.assertEqual(
            self.client.get("/get/pyuscope_version").json()["status"], 200)
        self.assertEqual(
            self.client.get("/run/wait_imaging_ok").json()["status"], 200)

    def test_image(self):
        j = self.client.get("/get/image").json()
        self.assertEqual(j["status"], 200)
        self.assertEqual(j["data"]["format"], "JPEG")
        import base64
        im = Image.open(io.BytesIO(base64.b64decode(j["data"]["base64"])))
        self.assertEqual(im.size, (800, 750))


class TestToken(WebTestCase):
    token = "test-token"

    def test_rejected(self):
        self.assertEqual(self.get("/state").status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 401)
        self.assertEqual(self.client.get("/get/position").status_code, 401)
        self.assertEqual(
            self.get("/state", headers={
                "Authorization": "Bearer wrong"
            }).status_code, 401)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(API + "/events") as ws:
                ws.receive_json()

    def test_accepted(self):
        self.assertEqual(
            self.get("/state", headers={
                "Authorization": "Bearer test-token"
            }).status_code, 200)
        client = TestClient(self.app)
        r = client.get("/", params={"token": "test-token"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("pyuscope_token", r.headers["set-cookie"])
        # Cookie from now on
        self.assertEqual(client.get(API + "/state").status_code, 200)
        with client.websocket_connect(API + "/events") as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")


class TestGstProperties(WebTestCase):
    imager = None

    def test_property_write_refused_during_metering(self):
        with self.ctx.operations.reserve("metering", "Metering exposure"):
            response = self.client.patch(API + "/imager/properties",
                                         json={"exposure": 2000})
            self.assertStatus(response, 409)

    def test_properties(self):
        j = self.assertStatus(self.get("/imager/properties"), 200)
        names = [p["name"] for p in j["schema"]]
        self.assertIn("exposure", names)
        self.assertEqual(j["exposure"], "exposure")
        self.assertEqual(j["auto_exposure"], "auto_exposure")
        exposure = [p for p in j["schema"] if p["name"] == "exposure"][0]
        self.assertEqual(exposure["type"], "int")
        self.assertIn("max", exposure)

        j = self.assertStatus(
            self.client.patch(API + "/imager/properties",
                              json={
                                  "exposure": 2000.4,
                                  "auto_exposure": False
                              }), 200)
        self.assertEqual(j, {"exposure": 2000, "auto_exposure": False})
        self.assertEqual(
            self.session.imager_properties.get_disp_property_ts("exposure"),
            2000)

    def test_bad_properties(self):
        self.client.patch(API + "/imager/properties", json={"exposure": 1000})
        for bad in ({
                "nope": 1
        }, {
                "exposure": "abc"
        }, {
                "exposure": 10**9
        }, {
                "pattern": 1,
                "exposure": True
        }):
            self.assertStatus(
                self.client.patch(API + "/imager/properties", json=bad), 400)
        # All or nothing
        values = self.session.imager_properties.get_disp_properties_ts()
        self.assertEqual(values["exposure"], 1000)
        self.assertEqual(values["pattern"], 0)

    def test_property_events(self):
        with self.client.websocket_connect(API + "/events") as ws:
            ws.receive_json()
            self.client.patch(API + "/imager/properties",
                              json={"exposure": 1234})
            # An earlier test's change can still be in flight
            wait_for(
                ws, lambda m: m["type"] == "properties" and m["values"].get(
                    "exposure") == 1234)

    def test_snapshot(self):
        j = self.assertStatus(self.post("/snapshots", {"name": "gst"}), 201)
        self.assertTrue(
            os.path.exists(os.path.join(self.session.snapshot_dir(), j["id"])))


if __name__ == "__main__":
    unittest.main()
