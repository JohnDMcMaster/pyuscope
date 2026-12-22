#!/usr/bin/env -S uv run
"""
uscope.stitch, stitch_queue, stitch_cli: stitch engines, state of a scan's
stitches and local ones in the background, with a stand in xy-job that runs
until the test lets it finish
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="pyuscope-local-stitch-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PyQt5.QtCore import QCoreApplication, Qt

from uscope import config
from uscope import stitch
from uscope import stitch_cli
from uscope import stitch_queue
from uscope import xystitch
from uscope.app.argus.threads import StitcherThread
from uscope.imagep.streams import DirCSIP
from uscope.threads import ShutdownPhase

app = QCoreApplication.instance() or QCoreApplication([])

ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))

# Events: "start NAME NICE" / "end NAME". Ends once NAME.go exists
FAKE_XY_JOB = """#!%s
import json, os, sys, time
job_dir = sys.argv[2]
name = json.load(open(os.path.join(job_dir, "job.json")))["name"]
tmp = os.environ["FAKE_XY_JOB_DIR"]
def event(s):
    with open(os.path.join(tmp, "events"), "a") as f:
        f.write(s + "\\n")
event("start %%s %%u" %% (name, os.nice(0)))
while not os.path.exists(os.path.join(tmp, name + ".go")):
    time.sleep(0.02)
fail = name.startswith("bad")
json.dump({"state": "failed", "error": "boom"} if fail else {"state": "done"},
          open(os.path.join(job_dir, "status.json"), "w"))
if not fail:
    os.makedirs(os.path.join(job_dir, "out"), exist_ok=True)
event("end " + name)
sys.exit(1 if fail else 0)
""" % (sys.executable, )

CS_AUTO = """#!/bin/sh
exec "%s" "%s/utils/cs_auto.py" --threads 1 "$@"
""" % (sys.executable, ROOT)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


class LocalStitchTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pyuscope-local-stitch-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = mock.patch.dict(
            os.environ, {
                "FAKE_XY_JOB_DIR": self.tmp,
                xystitch.ENV_XY_JOB: self.script("xy-job", FAKE_XY_JOB),
            })
        env.start()
        self.addCleanup(env.stop)
        self.queue_dir = os.path.join(self.tmp, "queue")
        self.logs = []
        self.statuses = []

    def script(self, name, text):
        fn = os.path.join(self.tmp, name)
        with open(fn, "w") as f:
            f.write(text)
        os.chmod(fn, 0o755)
        return fn

    def make_scan(self, name, ippj=None, processed=False):
        d = os.path.join(self.tmp, name)
        os.mkdir(d)
        uscan = {"microscope": {"name": "mock-grbl"}, "status": "complete"}
        if ippj is not None:
            uscan["pconfig"] = {"ipp": ippj}
        with open(os.path.join(d, "uscan.json"), "w") as f:
            json.dump(uscan, f)
        for col in range(2):
            Image.new("RGB", (64, 48),
                      "gray").save(os.path.join(d, "c%03u_r000.jpg" % col))
        if processed:
            self.write(d, "processing.json", {"type": "processing"})
        return d

    def write(self, *path_j):
        fn = os.path.join(*path_j[:-1])
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        with open(fn, "w") as f:
            json.dump(path_j[-1], f)
        return fn

    def state(self, name, engine="xystitch-local"):
        status = stitch.get_engine(engine).status(os.path.join(self.tmp, name))
        return status and status["state"]

    def add(self, name):
        d = self.make_scan(name)
        return stitch_queue.queue_add(
            self.queue_dir, stitch_queue.make_job("xystitch-local", d, d))

    def go(self, *names):
        for name in names:
            open(os.path.join(self.tmp, name + ".go"), "w").close()

    def events(self):
        """Without the nice level"""
        try:
            with open(os.path.join(self.tmp, "events")) as f:
                return [" ".join(line.split()[:2]) for line in f]
        except FileNotFoundError:
            return []

    def wait(self, check, what, timeout=60):
        tend = time.time() + timeout
        while not check():
            if time.time() > tend:
                self.fail(f"timeout: {what}: {self.events()} {self.logs}")
            time.sleep(0.02)

    def wait_event(self, event):
        self.wait(lambda: event in self.events(), event)

    def wait_empty(self):
        self.wait(lambda: not stitch_queue.queue_jobs(self.queue_dir),
                  "queue empty")

    def start(self):
        thread = stitch_queue.LocalStitchThread(
            self.queue_dir,
            log=self.logs.append,
            status_changed=self.statuses.append)
        thread.POLL = 0.02
        thread.start()
        self.addCleanup(self.stop, thread)
        return thread

    def stop(self, thread):
        thread.shutdown_request(ShutdownPhase.FINAL)
        thread.shutdown_join()
        self.assertFalse(thread.is_alive())

    def assertLogged(self, text):
        self.assertTrue(any(text in line for line in self.logs),
                        (text, self.logs))


class TestQueue(LocalStitchTestCase):

    def test_one_at_a_time_in_order(self):
        thread = self.start()
        for name in ("a", "b", "c"):
            self.add(name)
        self.wait_event("start a")
        self.wait(lambda: "2 queued" in thread.status, "status")
        self.assertIn("a (xystitch local)", thread.status)
        # Would have started by now
        time.sleep(0.5)
        self.assertEqual(self.events(), ["start a"])
        running, queued = thread.unfinished()
        self.assertEqual(running["name"], "a")
        self.assertEqual([job["name"] for job in queued], ["b", "c"])
        # Allowed to finish, but not its turn
        self.go("c")
        self.go("a")
        self.wait_event("start b")
        self.go("b")
        self.wait_empty()
        self.wait(lambda: thread.status == "", "idle")
        self.assertEqual(
            self.events(),
            ["start a", "end a", "start b", "end b", "start c", "end c"])
        self.assertLogged("starting a (xystitch local)")
        self.assertLogged("finished c (xystitch local) in 0:")
        self.assertEqual(self.statuses[-1], "")
        with open(os.path.join(self.tmp, "events")) as f:
            self.assertGreaterEqual(int(f.readline().split()[2]),
                                    stitch_queue.NICE)

    def test_errors(self):
        self.go("bad", "gone", "good")
        self.add("bad")
        self.add("gone")
        shutil.rmtree(os.path.join(self.tmp, "gone"))
        self.add("good")
        thread = self.start()
        self.wait(lambda: any("finished good" in s for s in self.logs), "good")
        self.assertTrue(thread.is_alive())
        self.assertLogged(
            "WARNING: local stitch of bad (xystitch local) failed")
        self.assertLogged("boom")
        self.assertLogged(
            "WARNING: local stitch of gone (xystitch local) failed")
        self.assertEqual(stitch_queue.queue_jobs(self.queue_dir), [])

    def test_killed_process(self):
        self.go("good")
        thread = stitch_queue.LocalStitchThread(self.queue_dir,
                                                log=self.logs.append)
        thread.command = lambda fn: ["sh", "-c", "kill -9 $$"]
        fn = self.add("bad")
        thread.run_one(fn, stitch_queue.queue_jobs(self.queue_dir)[0][1])
        self.assertLogged("exit code -9")
        # Not tried forever
        self.assertFalse(os.path.exists(fn))
        status = stitch.get_engine("xystitch-local").status(
            os.path.join(self.tmp, "bad"))
        self.assertEqual((status["state"], status["error"]),
                         ("failed", "exit code -9"))

    def test_shutdown(self):
        """The running one completes on its own, the queued one is kept"""
        thread = self.start()
        self.add("a")
        self.add("b")
        self.wait_event("start a")
        tstart = time.time()
        self.stop(thread)
        self.assertLess(time.time() - tstart, 2.0)
        summary = "\n".join(thread.shutdown_summary())
        self.assertIn("a (xystitch local) continues in the background",
                      summary)
        self.assertIn("still queued: b (xystitch local)", summary)
        self.assertIn(stitch_queue.RERUN_CLI, summary)

        # Argus started again while the first is still running
        thread = self.start()
        self.wait(lambda: any("left from last time" in s for s in self.logs),
                  "resume")
        self.go("b")
        time.sleep(0.5)
        self.assertEqual(self.events(), ["start a"])
        self.go("a")
        self.wait_empty()
        self.assertEqual(self.events(),
                         ["start a", "end a", "start b", "end b"])
        self.assertEqual(
            xystitch.local_status(os.path.join(self.tmp, "a"))["state"],
            "done")

    def test_shutdown_nothing_restarted(self):
        thread = self.start()
        self.add("a")
        self.wait_event("start a")
        self.stop(thread)
        self.go("a")
        # Finished and removed without any LocalStitchThread
        self.wait_empty()
        self.assertEqual(self.events(), ["start a", "end a"])

    def test_states(self):
        thread = self.start()
        self.add("a")
        self.wait_event("start a")
        self.add("bad")
        c = self.add("c")
        self.assertEqual([self.state(n) for n in ("a", "bad", "c")],
                         ["running", "queued", "queued"])
        self.assertTrue(stitch.active(os.path.join(self.tmp, "a")))
        fn, _job = stitch_queue.queue_jobs(self.queue_dir)[0]
        self.assertFalse(thread.cancel(fn))
        # Also if another process runs it
        self.assertFalse(
            stitch_queue.LocalStitchThread(self.queue_dir).cancel(fn))
        self.assertTrue(thread.cancel(c))
        self.assertFalse(thread.cancel(c))
        self.go("a", "bad")
        self.wait_empty()
        self.wait(lambda: thread.status == "", "idle")
        self.assertNotIn("start c", self.events())
        # The queue isn't needed to tell
        shutil.rmtree(self.queue_dir)
        self.assertEqual([self.state(n) for n in ("a", "bad", "c")],
                         ["done", "failed", "removed"])
        engine = stitch.get_engine("xystitch-local")
        a = engine.status(os.path.join(self.tmp, "a"))
        self.assertGreater(a["elapsed"], 0)
        self.assertEqual(a["output"],
                         os.path.join(self.tmp, "a", "xystitch", "out"))
        self.assertIn("boom",
                      engine.status(os.path.join(self.tmp, "bad"))["error"])

    def test_queue_deleted(self):
        self.add("a")
        self.assertEqual(self.state("a"), "queued")
        shutil.rmtree(self.queue_dir)
        self.assertEqual(self.state("a"), "requested")
        self.assertFalse(stitch.active(os.path.join(self.tmp, "a")))

    def test_status_queued_only(self):
        thread = stitch_queue.LocalStitchThread(self.queue_dir)
        self.add("a")
        thread.poll_queue()
        self.assertEqual(thread.status, "1 local stitch queued")
        self.add("b")
        thread.poll_queue()
        self.assertEqual(thread.status, "2 local stitches queued")

    def test_format_elapsed(self):
        self.assertEqual(stitch_queue.format_elapsed(5.9), "0:05")
        self.assertEqual(stitch_queue.format_elapsed(754), "12:34")
        self.assertEqual(stitch_queue.format_elapsed(3661), "1:01:01")


class TestProcessing(LocalStitchTestCase):
    """Scans through Argus' post-processing thread and the real cs_auto"""

    IPP = {
        "cloud_stitch": False,
        "xystitch": "local",
        "write_html_viewer": False,
    }

    def make_stitcher(self, stitch_cli=None):
        bc = types.SimpleNamespace(
            stress_test=lambda: False,
            argus_cs_auto_path=lambda: self.script("cs_auto", CS_AUTO),
            argus_stitch_cli=lambda: stitch_cli)
        stitcher = StitcherThread(types.SimpleNamespace(bc=bc),
                                  stitch_queue_dir=self.queue_dir)
        stitcher.log_msg.connect(self.logs.append, Qt.DirectConnection)
        return stitcher

    def processed(self, name):
        return os.path.exists(os.path.join(self.tmp, name, "processing.json"))

    def test_next_scan_not_held_up(self):
        self.start()
        stitcher = self.make_stitcher()
        stitcher.start()
        self.addCleanup(stitcher.shutdown)
        a = self.make_scan("a")
        b = self.make_scan("b")
        stitcher.imagep_add(a, ippj=self.IPP)
        self.wait_event("start a")
        # Returns once processed
        stitcher.imagep_add(b, ippj=self.IPP, block=True)
        self.assertTrue(self.processed("b"))
        self.assertLogged(f"Process scan: completed {b}")
        self.assertEqual(self.events(), ["start a"])
        self.go("a", "b")
        self.wait_empty()
        self.assertEqual(self.events(),
                         ["start a", "end a", "start b", "end b"])
        # The caller's options are the scan's
        self.assertNotIn("stitch_queue", self.IPP)

    def test_custom_cli_after_stitch(self):
        cli = self.script(
            "cli", """#!/bin/sh
test -f "$1/xystitch/status.json" && touch "$1/stitched_before_cli"
""")
        self.go("a")
        a = self.make_scan("a")
        self.make_stitcher(stitch_cli=cli)._imagep({
            "directory": a,
            "ipp": self.IPP
        })
        self.assertTrue(os.path.exists(os.path.join(a, "stitched_before_cli")))
        self.assertEqual(stitch_queue.queue_jobs(self.queue_dir), [])

    def make_dir_csip(self, configj, name="a", **kwargs):
        csip = types.SimpleNamespace(log=self.logs.append)
        return DirCSIP(csip, self.make_scan(name), configj=configj, **kwargs)

    def test_inline_without_queue(self):
        self.go("a")
        ip = self.make_dir_csip({})
        ip.stitch("xystitch-local", ip.directory)
        self.assertEqual(self.events(), ["start a", "end a"])

    def test_inline_error(self):
        self.go("bad")
        ip = self.make_dir_csip({}, name="bad")
        ip.stitch("xystitch-local", ip.directory)
        self.assertLogged("boom")
        ip.best_effort = False
        with self.assertRaisesRegex(xystitch.XystitchError, "boom"):
            ip.stitch("xystitch-local", ip.directory)

    def test_queued_job(self):
        """Fiji too, on the final image directory"""
        ip = self.make_dir_csip({"stitch_queue": self.queue_dir})
        ip.stitch("fiji", os.path.join(ip.directory, "ff1"))
        (fn, job), = stitch_queue.queue_jobs(self.queue_dir)
        self.assertEqual(job["image_dir"], os.path.join(ip.directory, "ff1"))
        self.assertEqual(job["scan_dir"], ip.directory)
        with mock.patch.object(stitch.fiji_stitch,
                               "stitch_dir",
                               return_value=ip.directory) as stitch_dir:
            stitch_queue.run_queued(fn, log=self.logs.append)
        stitch_dir.assert_called_once_with(job["image_dir"],
                                           out_dir=os.path.join(
                                               ip.directory, "fiji"),
                                           lazy=True,
                                           log=mock.ANY)

    def test_launch_unprocessed(self):
        """What Argus runs for a scan whose post-processing was off"""
        self.go("a", "b")
        stitcher = self.make_stitcher()
        with mock.patch.dict(os.environ, {"PYUSCOPE_DATA_DIR": self.tmp}):
            a = self.make_scan("a")
            stitch.mark_pending(a, ["xystitch-local"])
            self.assertEqual(self.state("a"), "pending")
            stitcher._stitch({
                "directory": a,
                "engines": ["xystitch-local"],
                "cs_info": None
            })
        self.assertTrue(self.processed("a"))
        self.assertEqual(self.state("a"), "queued")
        queue_dir = os.path.join(self.tmp, "stitch")
        (fn, _job), = stitch_queue.queue_jobs(queue_dir)
        self.assertEqual(stitch_queue.run_queued(fn), 0)
        self.assertEqual(self.state("a"), "done")
        # Doesn't stay pending
        b = self.make_scan("b", processed=True)
        shutil.rmtree(os.path.join(b))
        os.mkdir(b)
        stitch.mark_pending(b, ["fiji"])
        stitcher._stitch({
            "directory": b,
            "engines": ["fiji"],
            "cs_info": None
        })
        self.assertEqual(self.state("b", "fiji"), "failed")


class TestEngines(LocalStitchTestCase):

    def test_registry(self):
        self.assertEqual(
            list(stitch.ENGINES),
            ["fiji", "xystitch-local", "xystitch-remote", "cloudstitch"])
        self.assertEqual([e.local for e in stitch.ENGINES.values()],
                         [True, True, False, False])
        with self.assertRaisesRegex(ValueError, "Unknown stitch engine"):
            stitch.get_engine("hugin")
        with self.assertRaises(AssertionError):
            stitch_queue.make_job("xystitch-remote", self.tmp)
        self.assertEqual(
            stitch.requested_engines({
                "fiji_stitch": True,
                "xystitch": "remote",
                "cloud_stitch": True
            }), ["fiji", "xystitch-remote", "cloudstitch"])

    def test_receipts(self):
        """Scans from before stitch.json"""
        d = self.make_scan("a", {"fiji_stitch": True, "xystitch": "local"})
        status = stitch.scan_status(d)
        self.assertEqual({
            k: v["state"]
            for k, v in status.items()
        }, {
            "fiji": "requested",
            "xystitch-local": "requested"
        })
        times = {
            "time_start": "2026-10-27T17:32:56.9",
            "time_end": "2026-10-27T17:33:06.9"
        }
        self.write(d, "fiji", "fiji_stitch.json", times)
        output = self.write(d, "fiji", "stitched.tif", {})
        self.write(d, "xystitch", "job.json", {})
        self.write(
            d, "xystitch", "status.json", {
                "state": "failed",
                "error": "boom",
                "started": "2026-12-22T04:01:30+00:00",
                "updated": "2026-12-22T04:02:30+00:00"
            })
        self.write(d, "stack", "cloud_stitch.json", times)
        status = stitch.scan_status(d)
        self.assertEqual({
            k: v["state"]
            for k, v in status.items()
        }, {
            "fiji": "done",
            "xystitch-local": "failed",
            "cloudstitch": "submitted"
        })
        self.assertEqual(status["fiji"]["output"], output)
        self.assertAlmostEqual(status["fiji"]["elapsed"], 10, 3)
        self.assertEqual(status["xystitch-local"]["elapsed"], 60)
        self.assertIn("boom", status["xystitch-local"]["error"])
        self.assertFalse(os.path.exists(os.path.join(d, "stitch.json")))
        # Killed
        self.write(
            d, "xystitch", "status.json", {
                "state": "running",
                "host": stitch.socket.gethostname(),
                "pid": 2**22 + 1
            })
        self.assertEqual(self.state("a"), "failed")
        self.assertFalse(stitch.active(d))

    def test_moved_scan(self):
        self.go("a")
        d = self.make_scan("a")
        stitch.run(stitch.get_engine("xystitch-local"), None, d)
        d2 = os.path.join(self.tmp, "b")
        os.rename(d, d2)
        status = stitch.scan_status(d2)["xystitch-local"]
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["output"], os.path.join(d2, "xystitch", "out"))
        # Its images, not the links to them
        self.assertEqual(stitch.fiji_stitch.find_image_dir(d2), d2)
        shutil.rmtree(os.path.join(d2, "xystitch"))
        status = stitch.scan_status(d2)["xystitch-local"]
        self.assertIsNone(status["output"])
        self.assertIn("removed", status["error"])

    def test_lazy(self):
        self.go("a")
        d = self.make_scan("a")
        engine = stitch.get_engine("xystitch-local")
        for _i in range(2):
            stitch.run(engine, d, d)
        self.assertEqual(self.events(), ["start a", "end a"])
        stitch.run(engine, d, d, lazy=False)
        self.assertEqual(self.events().count("start a"), 2)

    def test_pending_owner(self):
        d = self.make_scan("a")
        stitch.mark_pending(d, ["fiji"])
        self.assertTrue(stitch.active(d))
        fn = os.path.join(d, "stitch.json")
        with open(fn) as f:
            j = json.load(f)
        j["engines"]["fiji"]["pid_started"] -= 100
        self.write(fn, j)
        self.assertEqual(self.state("a", "fiji"), "requested")

    def test_marked(self):
        a = self.make_scan("a", {"fiji_stitch": True, "xystitch": "remote"})
        self.assertEqual(stitch.marked_engines(a), ["fiji", "xystitch-remote"])
        b = self.make_scan("b", {"fiji_stitch": True, "post_process": False})
        self.assertEqual(stitch.marked_engines(b), [])
        stitch.record(b, "xystitch-local", "failed", error="x")
        self.assertEqual(stitch.marked_engines(b), ["xystitch-local"])
        self.assertEqual(stitch.marked_engines(self.make_scan("c")), [])

    def test_lister(self):
        root = os.path.join(self.tmp, "scans")
        os.makedirs(os.path.join(root, "group"))
        for i, (name, ippj) in enumerate((
            ("old", {
                "fiji_stitch": True
            }),
            ("group/nested", {
                "xystitch": "local"
            }),
            ("plain", {
                "cloud_stitch": False
            }),
            ("new", {
                "fiji_stitch": True
            }),
        )):
            d = self.make_scan("scans/" + name, ippj)
            os.utime(os.path.join(d, "uscan.json"), (1000 + i, 1000 + i))
        # Aborted before there was any metadata
        os.mkdir(os.path.join(root, "empty"))
        lister = stitch.ScanLister(root)

        def names(**kwargs):
            return [scan["name"] for scan in lister.scans(**kwargs)]

        self.assertEqual(names(), ["new", "nested", "old"])
        self.assertEqual(names(limit=1), ["new"])
        self.assertEqual(names(unmarked=True),
                         ["new", "plain", "nested", "old"])
        elsewhere = self.make_scan("elsewhere", {"fiji_stitch": True})
        self.assertEqual(
            names(extra=[elsewhere, os.path.join(root, "old")]),
            ["elsewhere", "new", "nested", "old"])
        # Not read again
        with mock.patch.object(stitch, "read_uscan") as read_uscan:
            self.assertEqual(names(), ["new", "nested", "old"])
        read_uscan.assert_not_called()

    def test_check(self):
        d = self.make_scan("a")
        ok, refused = stitch.check(d, ["xystitch-local", "xystitch-local"])
        self.assertEqual((ok, refused), (["xystitch-local"], []))
        with mock.patch.object(stitch.xystitch,
                               "remote_unavailable_reason",
                               return_value=None):
            ok, refused = stitch.check(d,
                                       ["xystitch-local", "xystitch-remote"])
        self.assertEqual(ok, ["xystitch-local"])
        self.assertIn("also writes", refused[0][1])
        fn = stitch_queue.queue_add(self.queue_dir,
                                    stitch_queue.make_job("fiji", d))
        ok, refused = stitch.check(d, ["xystitch-local"])
        self.assertEqual(ok, [])
        self.assertIn("running or queued", refused[0][1])
        os.unlink(fn)
        shutil.rmtree(d)
        self.assertIn("is gone", stitch.check(d, ["fiji"])[1][0][1])


class TestMigrate(LocalStitchTestCase):

    def old_job(self, name, kind="xystitch", **kwargs):
        d = self.make_scan(name)
        return dict(
            {
                "type": "local_stitch",
                "kind": kind,
                "image_dir": d,
                "scan_dir": d,
                "name": name,
                "lazy": True,
                "queued": "2026-12-21T06:00:00",
            }, **kwargs)

    def test_migrate(self):
        old_dir = os.path.join(self.tmp, "local_stitch")
        self.write(old_dir, "2.json", self.old_job("a"))
        self.write(old_dir, "3.json", self.old_job("b"))
        self.write(
            old_dir, "done", "1.json",
            self.old_job("c",
                         kind="fiji",
                         state="failed",
                         started=1000.0,
                         elapsed=5.0,
                         output=None,
                         error="boom"))
        self.write(
            old_dir, "done", "0.json",
            self.old_job("d",
                         state="removed",
                         started=None,
                         elapsed=None,
                         output=None,
                         error=None))
        self.go("a", "b")

        # One started from there is still running
        with stitch_queue.queue_lock(old_dir):
            self.assertFalse(stitch_queue.migrate_queue(self.queue_dir))
            self.start()
            time.sleep(0.2)
            self.assertEqual(self.events(), [])
        self.wait(lambda: self.events().count("end b") == 1, "b")
        self.wait_empty()
        self.assertEqual(self.events(),
                         ["start a", "end a", "start b", "end b"])
        self.assertFalse(os.path.exists(old_dir))
        c = stitch.get_engine("fiji").status(os.path.join(self.tmp, "c"))
        self.assertEqual((c["state"], c["started"], c["elapsed"], c["error"]),
                         ("failed", 1000.0, 5.0, "boom"))
        self.assertIsNone(self.state("d"))
        self.assertTrue(stitch_queue.migrate_queue(self.queue_dir))


class TestCli(LocalStitchTestCase):

    def main(self, *args):
        bc = config.get_bc()
        out = io.StringIO()
        with mock.patch.object(stitch_queue, "NICE", 0), \
             mock.patch.object(bc, "get_data_dir", return_value=self.tmp), \
             mock.patch.object(bc, "get_scan_dir", return_value=self.tmp), \
             contextlib.redirect_stdout(out):
            rc = stitch_cli.main(list(args))
        return rc, out.getvalue()

    def test_run(self):
        self.go("a")
        a = self.make_scan("a", {"xystitch": "local"}, processed=True)
        b = self.make_scan("b", processed=True)
        rc, out = self.main("list")
        self.assertEqual(rc, 0)
        self.assertIn(a + "\n  xystitch-local: requested", out)
        self.assertNotIn(b, out)
        self.assertIn(b, self.main("list", "--all")[1])

        # What it was marked for
        self.assertEqual(self.main("run", a + "/")[0], 0)
        self.assertEqual(self.events(), ["start a", "end a"])
        self.assertIn("xystitch-local: done in 0:", self.main("list", a)[1])
        rc, out = self.main("run", a)
        self.assertEqual(rc, 0)
        self.assertIn("use --again", out)
        self.assertEqual(self.events().count("start a"), 1)
        self.assertEqual(self.main("run", "--again", a)[0], 0)
        self.assertEqual(self.events().count("start a"), 2)

        rc, out = self.main("run", b)
        self.assertEqual(rc, 1)
        self.assertIn("use --engine", out)

    def test_queue(self):
        self.go("a", "bad")
        a = self.make_scan("a", processed=True)
        bad = self.make_scan("bad", processed=True)
        self.assertIn("Nothing queued", self.main("queue")[1])
        self.assertEqual(
            self.main("run", "--queue", "--engine", "xystitch-local", a,
                      bad)[0], 0)
        self.assertEqual(self.events(), [])
        rc, out = self.main("run", "--engine", "xystitch-local", a)
        self.assertEqual(rc, 1)
        self.assertIn("running or queued", out)
        self.assertIn("queued: a (xystitch local)", self.main("queue")[1])
        self.assertEqual(self.main("queue", "--run")[0], 1)
        self.assertEqual((self.state("a"), self.state("bad")),
                         ("done", "failed"))
        self.assertIn("Nothing queued", self.main("queue")[1])

    def test_remote(self):
        """Submits and returns"""
        a = self.make_scan("a", {"xystitch": "remote"}, processed=True)
        with mock.patch.object(stitch.xystitch, "remote_unavailable_reason",
                               return_value=None), \
             mock.patch.object(stitch.xystitch, "submit_remote") as submit:
            rc, out = self.main("run", a)
        self.assertEqual(rc, 0, out)
        self.assertEqual(submit.call_args[1]["scan_dir"], a)
        self.assertEqual(self.state("a", "xystitch-remote"), "submitted")

    def test_script(self):
        ret = subprocess.run([
            sys.executable,
            os.path.join(ROOT, "utils", "stitch.py"), "run", "--help"
        ],
                             env=stitch_queue.module_env(),
                             capture_output=True,
                             text=True,
                             check=True)
        for name in stitch.ENGINES:
            self.assertIn(name, ret.stdout)


if __name__ == "__main__":
    unittest.main()
