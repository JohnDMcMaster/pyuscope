#!/usr/bin/env -S uv run
"""
uscope.xystitch: local stitching with a stand in xy-job, remote stitching
against an in memory stand in for the xystitch job server
"""

import hashlib
import json
import os
import psutil
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from uscope import xystitch
from uscope.imagep.streams import IPPConfigJ

try:
    import httpx
    from xystitch_client import Client
except ImportError:
    Client = None

FAKE_XY_JOB = """#!%s
import json, os, sys
cmd, job_dir = sys.argv[1], sys.argv[2]
assert cmd == "run"
job = json.load(open(os.path.join(job_dir, "job.json")))
def status(**kw):
    json.dump(kw, open(os.path.join(job_dir, "status.json"), "w"))
os.makedirs(os.path.join(job_dir, "log"))
open(os.path.join(job_dir, "log", "stitch.log"), "w").write("hello")
if job["name"] == "fail":
    status(state="failed", error="Exception: boom")
    sys.exit(1)
out = os.path.join(job_dir, "out")
os.makedirs(out)
open(os.path.join(out, "out.jpg"), "w").write(
    " ".join(sorted(os.listdir(os.path.join(job_dir, "in")))))
status(state="done", stage="collect", options=job["options"])
""" % (sys.executable, )


def write_scan(scan_dir, processed=None):
    """Scan with 2 x 2 tiles, the images optionally in a processed subdir"""
    os.makedirs(scan_dir)
    with open(os.path.join(scan_dir, "uscan.json"), "w") as f:
        json.dump({"overlap": 0.3}, f)
    image_dir = os.path.join(scan_dir, processed) if processed else scan_dir
    os.makedirs(image_dir, exist_ok=True)
    for c in range(2):
        for r in range(2):
            with open(os.path.join(image_dir, "c%03u_r%03u.jpg" % (c, r)),
                      "wb") as f:
                f.write(b"jpeg %u %u" % (c, r))
    # Not a tile: must not be stitched
    with open(os.path.join(image_dir, "notes.jpg"), "wb") as f:
        f.write(b"x")
    return image_dir


time_sleep = time.sleep


class XystitchTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pyuscope-xystitch-")
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in (xystitch.ENV_XY_JOB, "XYREMOTE_URL", "XYREMOTE_TOKEN"):
            os.environ.pop(k, None)
        os.environ["XYREMOTE_CONFIG"] = os.path.join(self.tmp, "nope.json")
        # No ~/.pyuscope settings
        bc = mock.patch.object(xystitch, "_bc", lambda: None)
        bc.start()
        self.addCleanup(bc.stop)
        self.logs = []

    def log(self, msg):
        self.logs.append(msg)


class TestInputs(XystitchTestCase):

    def test_scan_inputs(self):
        scan = os.path.join(self.tmp, "scan")
        image_dir = write_scan(scan, processed="ff1")
        inputs = xystitch.scan_inputs(image_dir)
        self.assertEqual([n for n, _fn in inputs], [
            "c000_r000.jpg", "c000_r001.jpg", "c001_r000.jpg",
            "c001_r001.jpg", "uscan.json"
        ])
        self.assertEqual(dict(inputs)["uscan.json"],
                         os.path.join(os.path.realpath(scan), "uscan.json"))

    def test_no_tiles(self):
        os.makedirs(os.path.join(self.tmp, "empty"))
        with self.assertRaisesRegex(xystitch.XystitchError, "no tile"):
            xystitch.scan_inputs(os.path.join(self.tmp, "empty"))

    def test_ipp_mode(self):

        def engines(ippj):
            return IPPConfigJ(dict(ippj, cloud_stitch=False)).stitch_engines()

        self.assertEqual(engines({}), [])
        self.assertEqual(engines({"xystitch": "remote"}), ["xystitch-remote"])
        with self.assertRaises(ValueError):
            engines({"xystitch": "elsewhere"})


class TestLocal(XystitchTestCase):

    def setUp(self):
        super().setUp()
        self.xy_job = os.path.join(self.tmp, "bin", "xy-job")
        os.makedirs(os.path.dirname(self.xy_job))
        with open(self.xy_job, "w") as f:
            f.write(FAKE_XY_JOB)
        os.chmod(self.xy_job, os.stat(self.xy_job).st_mode | stat.S_IXUSR)

    def test_find(self):
        if not shutil.which("xy-job"):
            self.assertIsNone(xystitch.find_xy_job())
        os.environ[xystitch.ENV_XY_JOB] = self.xy_job
        self.assertEqual(xystitch.find_xy_job(), self.xy_job)
        self.assertEqual(xystitch.find_xy_job(self.xy_job), self.xy_job)
        with self.assertRaisesRegex(ValueError, "not found"):
            xystitch.find_xy_job(os.path.join(self.tmp, "nope"))

    def test_stitch(self):
        scan = os.path.join(self.tmp, "scan")
        image_dir = write_scan(scan, processed="ff1")
        status = xystitch.stitch_local(image_dir,
                                       scan_dir=scan,
                                       xy_job=self.xy_job,
                                       options={"optimizer": "solver"},
                                       log=self.log,
                                       poll=0.01)
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["options"], {"optimizer": "solver"})
        job_dir = os.path.join(scan, "xystitch")
        with open(os.path.join(job_dir, "out", "out.jpg")) as f:
            self.assertEqual(
                f.read(), "c000_r000.jpg c000_r001.jpg c001_r000.jpg "
                "c001_r001.jpg uscan.json")
        self.assertEqual(
            os.readlink(os.path.join(job_dir, "in", "c000_r000.jpg")),
            os.path.join(os.path.realpath(image_dir), "c000_r000.jpg"))
        with open(os.path.join(job_dir, "job.json")) as f:
            self.assertEqual(json.load(f)["name"], "scan")

        # Already done
        self.logs = []
        xystitch.stitch_local(image_dir,
                              scan_dir=scan,
                              xy_job=self.xy_job,
                              log=self.log)
        self.assertIn("lazy skip", self.logs[0])
        # Again
        xystitch.stitch_local(image_dir,
                              scan_dir=scan,
                              xy_job=self.xy_job,
                              lazy=False,
                              log=self.log,
                              poll=0.01)

    def test_fail(self):
        scan = os.path.join(self.tmp, "fail")
        write_scan(scan)
        with self.assertRaisesRegex(xystitch.XystitchError, "boom"):
            xystitch.stitch_local(scan,
                                  xy_job=self.xy_job,
                                  log=self.log,
                                  poll=0.01)

    def write_xy_job(self, code):
        with open(self.xy_job, "w") as f:
            f.write("#!%s\nimport os, signal, sys, time\njob = sys.argv[2]\n%s"
                    % (sys.executable, code))

    def test_killed(self):
        self.write_xy_job("""
os.makedirs(os.path.join(job, "tmp", "x"))
open(os.path.join(job, "status.json"), "w").write('{"state": "running"}')
os.kill(os.getpid(), signal.SIGKILL)
""")
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        with self.assertRaisesRegex(xystitch.XystitchError,
                                    "failed: .*signal 9.*out of memory"):
            xystitch.stitch_local(scan, xy_job=self.xy_job, log=self.log)
        self.assertFalse(os.path.exists(os.path.join(scan, "xystitch", "tmp")))
        # Again
        with open(self.xy_job, "w") as f:
            f.write(FAKE_XY_JOB)
        status = xystitch.stitch_local(scan,
                                       xy_job=self.xy_job,
                                       log=self.log,
                                       poll=0.01)
        self.assertEqual(status["state"], "done")

    def test_stopped_with_us(self):
        self.write_xy_job("""
open(os.path.join(job, "pid"), "w").write(str(os.getpid()))
time.sleep(60)
""")
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        pid_fn = os.path.join(scan, "xystitch", "pid")

        def wait_pid(alive):
            end = time.monotonic() + 20
            while not (os.path.exists(pid_fn) and open(pid_fn).read()):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)
            pid = int(open(pid_fn).read())
            self.assertTrue(alive or not psutil.pid_exists(pid))

        # Interrupted
        with mock.patch.object(xystitch.time, "sleep",
                               side_effect=KeyboardInterrupt) as sleep:

            def interrupt(_seconds):
                sleep.side_effect = None
                with mock.patch.object(xystitch.time, "sleep", time_sleep):
                    wait_pid(True)
                raise KeyboardInterrupt

            sleep.side_effect = interrupt
            with self.assertRaises(KeyboardInterrupt):
                xystitch.stitch_local(scan, xy_job=self.xy_job, log=self.log)
        wait_pid(False)

        # Terminated
        shutil.rmtree(os.path.join(scan, "xystitch"))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
        proc = subprocess.Popen([
            sys.executable, "-c", "import sys; from uscope import xystitch; "
            "xystitch.stitch_local(sys.argv[1], xy_job=sys.argv[2], options={})",
            scan, self.xy_job
        ],
                                env=env)
        self.addCleanup(proc.kill)
        wait_pid(True)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), -signal.SIGTERM)
        wait_pid(False)

    def test_not_a_job(self):
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        os.makedirs(os.path.join(scan, "xystitch"))
        with self.assertRaisesRegex(xystitch.XystitchError,
                                    "not an xystitch job"):
            xystitch.stitch_local(scan, xy_job=self.xy_job, log=self.log)


class FakeServer:
    """The parts of the xystitch job server API uscope.xystitch uses"""

    def __init__(self):
        self.jobs = {}
        self.files = {}
        self.n = 0

    def handle(self, request):
        path = request.url.path
        assert path.startswith("/api/v1/"), path
        assert request.headers["Authorization"] == "Bearer xy_test"
        parts = path[len("/api/v1/"):].split("/")
        method = request.method
        if parts == ["whoami"]:
            return httpx.Response(200, json={"name": "scope1", "admin": False})
        if parts == ["server"]:
            return httpx.Response(200, json={"running": 0, "queued": 1})
        if parts == ["jobs"] and method == "POST":
            self.n += 1
            j = json.loads(request.content)
            job = {
                "id": "job%u" % self.n,
                "name": j["name"],
                "owner": "scope1",
                "state": "uploading",
                "options": j["options"] or {},
                "created": "2026-12-20T00:00:0%u+00:00" % self.n,
                "finished": None,
            }
            self.jobs[job["id"]] = job
            self.files[job["id"]] = {}
            return httpx.Response(201, json=job)
        if parts == ["jobs"]:
            return httpx.Response(200, json={"jobs": list(self.jobs.values())})
        job = self.jobs.get(parts[1])
        if job is None:
            return httpx.Response(404, json={"detail": "no such job"})
        rest = parts[2:]
        if rest == []:
            return httpx.Response(200, json=job)
        if rest == ["files"]:
            return httpx.Response(
                200,
                json={
                    "files": [{
                        "name": n,
                        "size": len(data)
                    } for n, data in self.files[job["id"]].items()]
                })
        if rest[0] == "files" and method == "PUT":
            data = request.read()
            self.files[job["id"]][rest[1]] = data
            return httpx.Response(200,
                                  json={
                                      "name": rest[1],
                                      "size": len(data),
                                      "sha256": hashlib.sha256(data).hexdigest()
                                  })
        if rest == ["submit"]:
            job["state"] = "queued"
            return httpx.Response(200, json=job)
        if rest == ["log"]:
            offset = int(request.url.params.get("offset", 0))
            text = b"stitch log\n"[offset:]
            return httpx.Response(200,
                                  content=text,
                                  headers={"X-Log-Offset": str(offset + len(text))})
        if rest == ["results"]:
            return httpx.Response(200,
                                  json={
                                      "results": [{
                                          "path": "out.jpg",
                                          "size": 4
                                      }, {
                                          "path": "tiles/y000_x000.jpg",
                                          "size": 4
                                      }]
                                  })
        if rest[0] == "results":
            return httpx.Response(200, content=b"JPEG")
        raise AssertionError((method, path))

    def finish(self, job_id):
        self.jobs[job_id].update(state="done",
                                 finished="2026-12-20T01:00:00+00:00")


@unittest.skipIf(Client is None, "xystitch-client not installed")
class TestRemote(XystitchTestCase):

    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.client = Client("http://stitch.test:8377",
                             token="xy_test",
                             http=httpx.Client(transport=httpx.MockTransport(
                                 self.server.handle)))
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir)

    def submit(self, image_dir, scan, **kwargs):
        return xystitch.submit_remote(image_dir,
                                      scan_dir=scan,
                                      client=self.client,
                                      log=self.log,
                                      data_dir=self.data_dir,
                                      **kwargs)

    def test_config(self):
        self.assertIsNone(xystitch.remote_config())
        self.assertFalse(xystitch.remote_configured())
        with open(os.environ["XYREMOTE_CONFIG"], "w") as f:
            json.dump({"url": "http://stitch.test:8377"}, f)
        self.assertFalse(xystitch.remote_configured())
        self.assertRegex(xystitch.remote_unavailable_reason(), "no token")
        os.environ["XYREMOTE_TOKEN"] = "xy_test"
        self.assertTrue(xystitch.remote_configured())
        self.assertIsNone(xystitch.remote_unavailable_reason())

    def test_submit_download(self):
        scan = os.path.join(self.tmp, "scan")
        image_dir = write_scan(scan, processed="ff1")
        job = self.submit(image_dir, scan, options={"optimizer": "xy2"})
        self.assertEqual(job["state"], "queued")
        self.assertEqual(job["name"], "scan")
        self.assertEqual(job["options"], {"optimizer": "xy2"})
        self.assertEqual(sorted(self.server.files[job["id"]]), [
            "c000_r000.jpg", "c000_r001.jpg", "c001_r000.jpg",
            "c001_r001.jpg", "uscan.json"
        ])
        receipt = xystitch.receipt_read(scan)
        self.assertEqual(receipt["job"], job["id"])
        self.assertEqual(receipt["url"], self.client.url)
        self.assertEqual(
            xystitch.registry_read(self.data_dir)[job["id"]]["dir"], scan)

        # Already sent
        again = self.submit(image_dir, scan)
        self.assertEqual(again["id"], job["id"])
        self.assertEqual(len(self.server.jobs), 1)

        self.assertFalse(xystitch.results_downloaded(scan, job["id"]))
        self.server.finish(job["id"])
        out_dir = xystitch.download_remote(self.client,
                                           self.client.job(job["id"]),
                                           scan,
                                           log=self.log)
        self.assertEqual(out_dir, os.path.join(scan, "xystitch", "out"))
        self.assertEqual(os.listdir(out_dir), ["out.jpg"])
        with open(os.path.join(scan, "xystitch", "log", "stitch.log")) as f:
            self.assertEqual(f.read(), "stitch log\n")
        self.assertEqual(xystitch.local_status(scan)["state"], "done")
        self.assertTrue(xystitch.results_downloaded(scan, job["id"]))

        # Gone from the server: sent again
        del self.server.jobs[job["id"]]
        job2 = self.submit(image_dir, scan)
        self.assertNotEqual(job2["id"], job["id"])
        self.assertFalse(xystitch.results_downloaded(scan, job2["id"]))

    def test_resume_upload(self):
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        job = self.client.create_job("scan", {})
        self.server.files[job["id"]]["c000_r000.jpg"] = b"jpeg 0 0"
        xystitch.write_json(os.path.join(scan, xystitch.RECEIPT_FN), {
            "url": self.client.url,
            "job": job["id"]
        })
        uploaded = []
        orig = self.client.upload
        self.client.upload = lambda job_id, fn, name: uploaded.append(
            name) or orig(job_id, fn, name)
        self.assertEqual(self.submit(scan, scan)["id"], job["id"])
        self.assertNotIn("c000_r000.jpg", uploaded)
        self.assertIn("c001_r001.jpg", uploaded)

    def test_tab_auto_download(self):
        from uscope.gui import xystitch_tab
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        job = self.submit(scan, scan)

        emitted = []
        signals = mock.Mock()
        signals.jobsChanged.emit = emitted.append
        worker = xystitch_tab.XystitchWorker(mock.Mock(), signals)
        worker.client = self.client
        registry_read = xystitch.registry_read
        with mock.patch.object(xystitch, "registry_read",
                               lambda: registry_read(self.data_dir)):
            worker._cmd_refresh()
            self.assertIsNone(emitted[-1]["error"])
            self.assertTrue(worker.active)
            self.assertEqual(emitted[-1]["jobs"][0]["local_dir"], scan)
            self.assertFalse(xystitch.results_downloaded(scan, job["id"]))
            self.server.finish(job["id"])
            worker._cmd_refresh()
            self.assertFalse(worker.active)
            self.assertTrue(xystitch.results_downloaded(scan, job["id"]))

            # Sent again: the old job's results aren't wanted anymore
            job2 = self.submit(scan, scan, lazy=False)
            worker.download_tried.clear()
            worker._cmd_refresh()
            self.assertFalse(xystitch.results_downloaded(scan, job2["id"]))
            self.assertFalse(xystitch.results_downloaded(scan, job["id"]))
            self.server.finish(job2["id"])
            worker._cmd_refresh()
            self.assertTrue(xystitch.results_downloaded(scan, job2["id"]))

    def test_engine_status(self):
        """From the receipt, kept up to date by the xystitch tab"""
        from uscope import stitch
        from uscope.gui import xystitch_tab
        engine = stitch.get_engine("xystitch-remote")
        scan = os.path.join(self.tmp, "scan")
        write_scan(scan)
        self.assertIsNone(engine.status(scan))
        job = self.submit(scan, scan)
        self.assertEqual(engine.status(scan)["state"], "submitted")
        self.assertFalse(stitch.active(scan))
        worker = xystitch_tab.XystitchWorker(mock.Mock(), mock.Mock())
        worker.update_receipt(
            dict(job, local_dir=scan, state="failed", error="no memory"))
        status = engine.status(scan)
        self.assertEqual(status["state"], "failed")
        self.assertIn("no memory", status["error"])
        self.server.finish(job["id"])
        xystitch.download_remote(self.client, self.client.job(job["id"]),
                                 scan, log=self.log)
        status = engine.status(scan)
        self.assertEqual((status["state"], status["output"]),
                         ("done", os.path.join(scan, "xystitch", "out")))
        # Not taken for a local one
        self.assertIsNone(
            stitch.get_engine("xystitch-local").status(scan))


if __name__ == "__main__":
    unittest.main()
