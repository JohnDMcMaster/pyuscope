#!/usr/bin/env -S uv run
"""
Both web API families admit commands the same way (uscope.operations)
Busy: modern HTTP 409, legacy HTTP 200 with {"status": 409}

Run with:
    ./test/run_unit.py test_operations_web
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-operations-web-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ.setdefault("PYUSCOPE_MOCK_LATENCY", "0")

import base64
import io
import unittest

from fastapi.testclient import TestClient
from PIL import Image

from uscope.session import HeadlessSession
from uscope.subsystem import Subsystem
from uscope.web.server import make_app

API = "/api/v1"


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


class Shouter(Subsystem):

    def __init__(self, microscope):
        super().__init__(microscope)
        self.calls = []

    def name(self):
        return "shouter"

    def functions(self):
        return {"shout": {"n": {"type": int}}}

    def function_ts(self, name, kwargs):
        self.calls.append((name, kwargs))


class TestOperationsWeb(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager="mock",
                                      argus_state=False)
        cls.app = make_app(cls.session)
        cls.ctx = cls.app.state.web
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.session.shutdown()

    def setUp(self):
        self.assertIsNone(self.ctx.operations.busy_reason())

    def busy(self):
        return self.ctx.operations.reserve("script", "A script is running")

    def legacy(self, path, **params):
        r = self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def assertLegacy(self, j, status):
        self.assertEqual(j["status"], status, j)
        if status == 409:
            self.assertEqual(j["error"], "A script is running")

    def assertModern(self, r, status):
        self.assertEqual(r.status_code, status, r.text)
        if status == 409:
            self.assertEqual(r.json()["detail"], "A script is running")

    def pos(self):
        self.session.motion_thread.wait_idle()
        self.session.motion_thread.update_pos_cache()
        self.session.motion_thread.wait_idle()
        return self.session.motion_thread.get_pos_cache()

    def test_move(self):
        start = self.pos()
        with self.busy():
            self.assertLegacy(
                self.legacy("/run/move_absolute", **{"axis.x": 1.0}), 409)
            self.assertLegacy(
                self.legacy("/run/move_relative", **{"axis.x": 1.0}), 409)
            self.assertModern(
                self.client.post(API + "/motion/move", json={"x": 1.0}), 409)
        self.assertEqual(self.pos()["x"], start["x"])

        # Out of the soft limits. Legacy keeps its 500
        self.assertLegacy(
            self.legacy("/run/move_absolute", **{"axis.x": 1000}), 500)
        self.assertModern(
            self.client.post(API + "/motion/move", json={"x": 1000}), 400)
        self.assertEqual(self.pos()["x"], start["x"])

        self.assertLegacy(
            self.legacy("/run/move_absolute", **{"axis.x": 1.5}), 200)
        self.assertAlmostEqual(self.pos()["x"], 1.5, places=2)
        self.assertModern(
            self.client.post(API + "/motion/move",
                             json={
                                 "x": 0.5,
                                 "relative": True,
                                 "wait": True
                             }), 200)
        self.assertAlmostEqual(self.pos()["x"], 2.0, places=2)
        self.assertIsNone(self.ctx.operations.busy_reason())

    def test_objective(self):
        names = self.session.microscope.get_objectives().names()
        orig = self.session.get_active_objective()
        other = [name for name in names if name != orig][0]
        try:
            with self.busy():
                self.assertLegacy(
                    self.legacy(f"/set/active_objective/{other}"), 409)
                self.assertModern(
                    self.client.post(API + "/objective", json={"name": other}),
                    409)
            self.assertEqual(self.session.get_active_objective(), orig)

            self.assertLegacy(self.legacy("/set/active_objective/1000X"),
                              400)
            self.assertModern(
                self.client.post(API + "/objective", json={"name": "1000X"}),
                400)

            self.assertLegacy(self.legacy(f"/set/active_objective/{other}"),
                              200)
            self.assertEqual(self.session.get_active_objective(), other)
            self.assertModern(
                self.client.post(API + "/objective", json={"name": orig}),
                200)
            self.assertEqual(self.session.get_active_objective(), orig)
        finally:
            self.session.set_active_objective(orig)

    def test_image(self):
        snapshot_dir = self.session.snapshot_dir()
        before = set(os.listdir(snapshot_dir)) if os.path.isdir(
            snapshot_dir) else set()
        with self.busy():
            self.assertLegacy(self.legacy("/get/image"), 409)
            self.assertModern(
                self.client.post(API + "/snapshots", json={"name": "busy"}),
                409)
        after = set(os.listdir(snapshot_dir)) if os.path.isdir(
            snapshot_dir) else set()
        self.assertEqual(after, before)

        # Unknown PIL format
        self.assertLegacy(self.legacy("/get/image", format="NOPE"), 500)
        self.assertModern(
            self.client.post(API + "/snapshots",
                             json={
                                 "name": "x",
                                 "format": "nope"
                             }), 400)

        j = self.legacy("/get/image", wait_imaging_ok=0)
        self.assertLegacy(j, 200)
        im = Image.open(io.BytesIO(base64.b64decode(j["data"]["base64"])))
        self.assertEqual(im.format, "JPEG")
        self.assertModern(
            self.client.post(API + "/snapshots", json={"name": "ok"}), 201)
        self.assertIsNone(self.ctx.operations.busy_reason())

    def test_subsystem(self):
        # Legacy only: no /api/v1 equivalent
        shouter = Shouter(self.session.microscope)
        self.session.microscope.add_subsystem(shouter)
        self.addCleanup(self.session.microscope.remove_subsystem, "shouter")
        with self.busy():
            self.assertLegacy(self.legacy("/run/subsystem/shouter/shout", n=3),
                              409)
        for path, params in (
            ("/run/subsystem/nope/shout", {}),
            ("/run/subsystem/shouter/nope", {}),
            ("/run/subsystem/shouter/shout", {
                "m": 1
            }),
            ("/run/subsystem/shouter/shout", {
                "n": "abc"
            }),
        ):
            self.assertLegacy(self.legacy(path, **params), 500)
        self.assertEqual(shouter.calls, [])

        self.assertLegacy(self.legacy("/run/subsystem/shouter/shout", n=3),
                          200)
        self.assertEqual(shouter.calls, [("shout", {"n": 3})])
        self.assertIsNone(self.ctx.operations.busy_reason())

    def test_autofocus_busy(self):
        with self.busy():
            self.assertLegacy(self.legacy("/run/autofocus", block=0), 409)
        self.assertIsNone(self.ctx.operations.busy_reason())

    def test_imager_properties_busy(self):
        with self.busy():
            self.assertLegacy(
                self.legacy("/set/imager/disp_properties", exposure=1000),
                409)
            r = self.client.patch(API + "/imager/properties",
                                  json={"nope": 1})
            # Validated first
            self.assertModern(r, 400)


if __name__ == "__main__":
    unittest.main()
