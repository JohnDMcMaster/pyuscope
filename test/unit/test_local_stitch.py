#!/usr/bin/env -S uv run
"""
uscope.local_stitch: local stitches in the background, with a stand in xy-job
that runs until the test lets it finish
"""

import json
import os
import shutil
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

from uscope import local_stitch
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

    def make_scan(self, name):
        d = os.path.join(self.tmp, name)
        os.mkdir(d)
        with open(os.path.join(d, "uscan.json"), "w") as f:
            json.dump({"microscope": {"name": "mock-grbl"}}, f)
        for col in range(2):
            Image.new("RGB", (64, 48),
                      "gray").save(os.path.join(d, "c%03u_r000.jpg" % col))
        return d

    def add(self, name):
        d = self.make_scan(name)
        return local_stitch.queue_add(
            self.queue_dir, local_stitch.make_job("xystitch", d, scan_dir=d))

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
        self.wait(lambda: not local_stitch.queue_jobs(self.queue_dir),
                  "queue empty")

    def start(self):
        thread = local_stitch.LocalStitchThread(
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
        self.assertIn("a (xystitch)", thread.status)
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
        self.assertLogged("starting a (xystitch)")
        self.assertLogged("finished c (xystitch) in 0:")
        self.assertEqual(self.statuses[-1], "")
        with open(os.path.join(self.tmp, "events")) as f:
            self.assertGreaterEqual(int(f.readline().split()[2]),
                                    local_stitch.NICE)

    def test_errors(self):
        self.go("bad", "gone", "good")
        self.add("bad")
        self.add("gone")
        shutil.rmtree(os.path.join(self.tmp, "gone"))
        self.add("good")
        thread = self.start()
        self.wait(lambda: any("finished good" in s for s in self.logs), "good")
        self.assertTrue(thread.is_alive())
        self.assertLogged("WARNING: local stitch of bad (xystitch) failed")
        self.assertLogged("boom")
        self.assertLogged("WARNING: local stitch of gone (xystitch) failed")
        self.assertEqual(local_stitch.queue_jobs(self.queue_dir), [])

    def test_killed_process(self):
        self.go("good")
        thread = local_stitch.LocalStitchThread(self.queue_dir,
                                                log=self.logs.append)
        thread.command = lambda fn: ["sh", "-c", "kill -9 $$"]
        fn = self.add("bad")
        thread.run_one(fn, local_stitch.queue_jobs(self.queue_dir)[0][1])
        self.assertLogged("exit code -9")
        # Not tried forever
        self.assertFalse(os.path.exists(fn))
        job, = thread.jobs()
        self.assertEqual((job["state"], job["error"]),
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
        self.assertIn("a (xystitch) continues in the background", summary)
        self.assertIn("still queued: b (xystitch)", summary)
        self.assertIn(local_stitch.RERUN_CLI, summary)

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

    def test_outstanding(self):
        thread = local_stitch.LocalStitchThread(self.queue_dir)
        self.assertEqual(thread.shutdown_summary(), [])
        self.assertEqual(thread.unfinished(), (None, []))
        self.add("a")
        self.assertTrue(thread.outstanding(os.path.join(self.tmp, "a") + "/"))
        self.assertFalse(thread.outstanding(os.path.join(self.tmp, "b")))

    def states(self, thread):
        return [(job["name"], job["state"]) for job in thread.jobs()]

    def test_jobs(self):
        idle = local_stitch.LocalStitchThread(self.queue_dir)
        self.assertEqual(idle.jobs(), [])
        self.add("a")
        self.add("bad")
        self.assertEqual(self.states(idle), [("a", "queued"),
                                             ("bad", "queued")])
        self.assertIsNone(idle.jobs()[0]["started"])

        thread = self.start()
        self.wait_event("start a")
        self.add("c")
        self.assertEqual(self.states(thread), [("a", "running"),
                                               ("bad", "queued"),
                                               ("c", "queued")])
        a, _bad, c = thread.jobs()
        self.assertGreater(a["elapsed"], 0)
        self.assertFalse(thread.cancel(a["fn"]))
        self.assertTrue(thread.cancel(c["fn"]))
        self.assertFalse(thread.cancel(c["fn"]))
        self.go("a", "bad")
        self.wait(lambda: thread.status == "" and len(thread.jobs()) == 3,
                  "idle")
        self.assertNotIn("start c", self.events())
        # Latest first, also after a restart
        for t in (thread, local_stitch.LocalStitchThread(self.queue_dir)):
            self.assertEqual(self.states(t), [("c", "removed"),
                                              ("bad", "failed"),
                                              ("a", "done")])
        bad, a = [job for job in thread.jobs() if job["state"] != "removed"]
        self.assertIn("boom", bad["error"])
        self.assertEqual(a["output"],
                         os.path.join(self.tmp, "a", "xystitch", "out"))

    def test_run_again(self):
        thread = self.start()
        self.go("a", "bad")
        self.add("a")
        self.add("bad")
        self.wait(lambda: len(local_stitch.done_jobs(self.queue_dir)) == 2,
                  "done")
        self.wait_empty()
        bad, a = thread.jobs()
        marker = os.path.join(self.tmp, "a", "xystitch", "old")
        open(marker, "w").close()
        os.unlink(os.path.join(self.tmp, "a.go"))
        # The same scan selected twice: once
        self.assertEqual(thread.run_again([a, a, bad]), [])
        self.wait(lambda: self.events().count("start a") == 2, "again")
        # Not skipped as already stitched
        self.assertFalse(os.path.exists(marker))
        refused = thread.run_again([a, bad])
        self.assertEqual([job["name"] for job, _why in refused], ["a", "bad"])
        self.assertLogged("not running a (xystitch) again: a stitch of this")
        self.go("a")
        self.wait(lambda: len(local_stitch.done_jobs(self.queue_dir)) == 4,
                  "done")
        self.wait_empty()
        self.assertEqual(self.events().count("start a"), 2)
        self.assertEqual(self.states(thread)[:2], [("bad", "failed"),
                                                   ("a", "done")])
        shutil.rmtree(os.path.join(self.tmp, "a"))
        (_job, why), = thread.run_again([a])
        self.assertIn("is gone", why)

    def test_run_again_kinds(self):
        """Fiji and xystitch of one scan together, also removed ones"""
        thread = local_stitch.LocalStitchThread(self.queue_dir)
        d = self.make_scan("a")
        for kind in ("fiji", "xystitch"):
            fn = local_stitch.queue_add(self.queue_dir,
                                        local_stitch.make_job(kind, d, d))
            self.assertTrue(thread.cancel(fn))
        jobs = thread.jobs()
        self.assertEqual([job["state"] for job in jobs], ["removed"] * 2)
        self.assertEqual(thread.run_again(jobs), [])
        queued = [job for _fn, job in local_stitch.queue_jobs(self.queue_dir)]
        self.assertEqual(sorted(job["kind"] for job in queued),
                         ["fiji", "xystitch"])
        self.assertFalse(any(job["lazy"] for job in queued))

    def test_cli_again(self):
        self.go("a")
        d = self.make_scan("a")
        job = local_stitch.make_job("xystitch", d, d)
        local_stitch.done_add(os.path.join(self.queue_dir, "1.json"), job,
                              time.time())

        def main(*args):
            with mock.patch.object(local_stitch, "default_queue_dir",
                                   return_value=self.queue_dir), \
                 mock.patch.object(local_stitch, "NICE", 0), \
                 mock.patch.object(sys, "argv", ["local_stitch", *args]):
                return local_stitch.main()

        self.assertEqual(main("--again", d + "/"), 0)
        self.assertEqual(self.events(), ["start a", "end a"])
        self.assertEqual(len(local_stitch.done_jobs(self.queue_dir)), 2)
        self.assertEqual(main("--again", self.tmp), local_stitch.EXIT_FAILED)
        self.assertEqual(self.events(), ["start a", "end a"])

    def test_done_limit(self):
        job = local_stitch.make_job("fiji", self.tmp, self.tmp)
        with mock.patch.object(local_stitch, "DONE_MAX", 2):
            for i in range(4):
                fn = os.path.join(self.queue_dir, "%u.json" % i)
                local_stitch.done_add(fn, dict(job, name=str(i)), time.time())
        thread = local_stitch.LocalStitchThread(self.queue_dir)
        self.assertEqual(self.states(thread), [("3", "done"), ("2", "done")])

    def test_status_queued_only(self):
        thread = local_stitch.LocalStitchThread(self.queue_dir)
        self.add("a")
        thread.poll_queue()
        self.assertEqual(thread.status, "1 local stitch queued")
        self.add("b")
        thread.poll_queue()
        self.assertEqual(thread.status, "2 local stitches queued")

    def test_format_elapsed(self):
        self.assertEqual(local_stitch.format_elapsed(5.9), "0:05")
        self.assertEqual(local_stitch.format_elapsed(754), "12:34")
        self.assertEqual(local_stitch.format_elapsed(3661), "1:01:01")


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
                                  local_stitch_queue=self.queue_dir)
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
        self.assertNotIn("local_stitch_queue", self.IPP)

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
        self.assertEqual(local_stitch.queue_jobs(self.queue_dir), [])

    def make_dir_csip(self, configj, **kwargs):
        csip = types.SimpleNamespace(log=self.logs.append)
        return DirCSIP(csip, self.make_scan("a"), configj=configj, **kwargs)

    def test_inline_without_queue(self):
        self.go("a")
        ip = self.make_dir_csip({})
        ip.local_stitch("xystitch", ip.directory, "a")
        self.assertEqual(self.events(), ["start a", "end a"])

    def test_inline_error(self):
        self.go("bad")
        ip = self.make_dir_csip({})
        ip.local_stitch("xystitch", ip.directory, "bad")
        self.assertLogged("boom")
        ip.best_effort = False
        with self.assertRaisesRegex(xystitch.XystitchError, "boom"):
            ip.local_stitch("xystitch", ip.directory, "bad")

    def test_queued_job(self):
        """Fiji too, on the final image directory"""
        ip = self.make_dir_csip({"local_stitch_queue": self.queue_dir})
        ip.local_stitch("fiji", os.path.join(ip.directory, "ff1"), "a")
        (_fn, job), = local_stitch.queue_jobs(self.queue_dir)
        self.assertEqual(job["image_dir"], os.path.join(ip.directory, "ff1"))
        self.assertEqual(job["scan_dir"], ip.directory)
        with mock.patch.object(local_stitch.fiji_stitch,
                               "stitch_dir") as stitch_dir:
            local_stitch.run_job(job, log=self.logs.append)
        stitch_dir.assert_called_once_with(job["image_dir"],
                                           out_dir=os.path.join(
                                               ip.directory, "fiji"),
                                           lazy=True,
                                           log=mock.ANY)


if __name__ == "__main__":
    unittest.main()
