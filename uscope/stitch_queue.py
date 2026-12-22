"""
Local (Fiji, xystitch) stitches run in the background so that they don't hold
up the post-processing of later scans

The queue is a scratch directory (<data dir>/stitch/) with one .json file per
stitch, oldest first. What became of a stitch is in the scan directory, see
uscope/stitch.py
-Scan processing (cs_auto) adds a job once the scan's final images are in place
-LocalStitchThread (Argus) runs the jobs one at a time, each in its own low
priority process
-That process records the result in the scan directory and removes the job

A running stitch isn't tied to Argus: it completes if Argus is closed
Queued ones stay on disk until Argus is started again (or
utils/stitch.py queue --run)
"""

from uscope import stitch
from uscope import xystitch
from uscope.threads import ShutdownPhase, SimpleThread
from uscope.util import utcnow
import contextlib
import datetime
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback

QUEUE_DIR = "stitch"
# Until 2026-12, next to QUEUE_DIR. Finished jobs were kept in its done/
OLD_QUEUE_DIR = "local_stitch"
OLD_KINDS = {"fiji": "fiji", "xystitch": "xystitch-local"}
# Below scan processing (10), which is below capture and the GUI (0)
NICE = 15
RERUN_CLI = "utils/stitch.py queue --run"

EXIT_FAILED = 1
# Another process (ex: started before Argus was restarted) had the job
EXIT_GONE = 3


def make_job(engine, scan_dir, image_dir=None, name=None, lazy=True):
    """
    Paths are absolute: may be run later from somewhere else
    image_dir: None to find the scan's final images when it is run
    """
    assert stitch.get_engine(engine).local, engine
    scan_dir = os.path.abspath(scan_dir)
    return {
        "type": "stitch",
        "engine": engine,
        "image_dir": image_dir and os.path.abspath(image_dir),
        "scan_dir": scan_dir,
        "name": name or stitch.scan_name(scan_dir),
        "lazy": bool(lazy),
        "queued": utcnow().isoformat(),
    }


def describe(job):
    return f"{job['name']} ({stitch.ENGINES[job['engine']].title})"


def format_elapsed(seconds):
    seconds = int(seconds)
    ret = "%u:%02u" % (seconds // 60 % 60, seconds % 60)
    if seconds >= 3600:
        ret = "%u:%s" % (seconds // 3600, ret.zfill(5))
    return ret


def default_queue_dir():
    from uscope import config
    return os.path.abspath(
        os.path.join(config.get_bc().get_data_dir(), QUEUE_DIR))


def queue_add(queue_dir, job, fn=None):
    os.makedirs(queue_dir, exist_ok=True)
    fn = fn or os.path.join(queue_dir, "%020u-%u.json" %
                            (time.time_ns(), os.getpid()))
    # First: may be started as soon as the job is there
    stitch.record(job["scan_dir"], job["engine"], "queued", job=fn)
    xystitch.write_json(fn, job)
    return fn


def queue_jobs(queue_dir):
    """[(file name, job)] oldest first, including a running one"""
    try:
        names = sorted(os.listdir(queue_dir))
    except FileNotFoundError:
        return []
    ret = []
    for name in names:
        if name.endswith(".json"):
            fn = os.path.join(queue_dir, name)
            job = xystitch.read_json(fn)
            # None: finished since listdir()
            if job and job.get("engine") in stitch.ENGINES:
                ret.append((fn, job))
    return ret


def queue_remove(fn):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(fn)


@contextlib.contextmanager
def queue_lock(queue_dir, log=print):
    """One stitch at a time, also across processes"""
    try:
        import fcntl
    except ImportError:
        # Windows: only LocalStitchThread's own ordering
        yield
        return
    with open(os.path.join(queue_dir, "lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Local stitch: waiting for another one to finish")
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def module_env():
    """Environment for python -m uscope..., whatever the working directory"""
    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = os.pathsep.join(
        [root] + [p for p in (env.get("PYTHONPATH"), ) if p])
    env["PYTHONUNBUFFERED"] = "1"
    return env


def low_priority():
    if hasattr(os, "nice"):
        os.nice(max(0, NICE - os.nice(0)))


def run_queued(fn, log=print):
    """
    Run a queued job in this process and remove it from the queue
    If interrupted (ex: host shut down) it stays queued
    Returns an exit code
    """
    with queue_lock(os.path.dirname(fn), log=log):
        job = xystitch.read_json(fn)
        if job is None:
            log(f"Local stitch: {fn} is no longer queued")
            return EXIT_GONE
        ret = 0
        tstart = time.time()
        log(f"Local stitch: {utcnow().isoformat()}: starting {describe(job)}")
        try:
            stitch.run(stitch.get_engine(job["engine"]),
                       job["image_dir"],
                       job["scan_dir"],
                       name=job["name"],
                       lazy=job["lazy"],
                       log=log,
                       job=fn)
            log(f"Local stitch: finished {describe(job)} in {format_elapsed(time.time() - tstart)}"
                )
        except Exception as e:
            traceback.print_exc()
            # Last line: shown by LocalStitchThread
            log(f"ERROR: {e}")
            ret = EXIT_FAILED
        queue_remove(fn)
        return ret


def migrate_queue(queue_dir, log=print):
    """
    Take over the queue and results of OLD_QUEUE_DIR, then remove it
    Returns False if it has to wait: a stitch started from there is running
    """
    old_dir = os.path.join(os.path.dirname(os.path.abspath(queue_dir)),
                           OLD_QUEUE_DIR)
    if not os.path.isdir(old_dir):
        return True
    try:
        import fcntl
    except ImportError:
        fcntl = None
    with open(os.path.join(old_dir, "lock"), "w") as f:
        if fcntl:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        for directory in (os.path.join(old_dir, "done"), old_dir):
            if not os.path.isdir(directory):
                continue
            for name in sorted(os.listdir(directory)):
                old = xystitch.read_json(os.path.join(directory, name))
                if not old or old.get("kind") not in OLD_KINDS:
                    continue
                if directory == old_dir:
                    job = make_job(OLD_KINDS[old["kind"]],
                                   old["scan_dir"],
                                   image_dir=old["image_dir"],
                                   name=old["name"],
                                   lazy=old["lazy"])
                    queue_add(queue_dir, job, os.path.join(queue_dir, name))
                    log(f"Local stitch: {describe(job)} moved to {queue_dir}")
                elif old.get("state") in ("done", "failed"):
                    migrate_result(old)
        shutil.rmtree(old_dir)
    return True


def migrate_result(old):

    def isoformat(t):
        return datetime.datetime.fromtimestamp(
            t, datetime.timezone.utc).isoformat()

    stitch.record(old["scan_dir"],
                  OLD_KINDS[old["kind"]],
                  old["state"],
                  started=isoformat(old["started"]),
                  ended=isoformat(old["started"] + old["elapsed"]),
                  output=old.get("output"),
                  error=old.get("error"))


def last_line(fn):
    try:
        with open(fn, "rb") as f:
            f.seek(max(0, os.path.getsize(fn) - 4096))
            lines = f.read().decode("utf-8", errors="replace").split("\n")
    except OSError:
        return None
    lines = [line.strip() for line in lines if line.strip()]
    return lines[-1] if lines else None


class LocalStitchThread(SimpleThread):
    """
    Runs the queue
    log(), status_changed(text) are called from this thread
    status_changed: one line for the GUI, "" when idle
    """
    POLL = 0.5

    def __init__(self, queue_dir, log=print, status_changed=None):
        super().__init__()
        self.queue_dir = os.path.abspath(queue_dir)
        self.log = log
        self.status_changed = status_changed
        self.status = ""
        self.stopping = False
        # (file name, job, start time)
        self.current = None
        # current vs cancel()
        self.lock = threading.Lock()
        self.seen = set()

    def shutdown_request(self, phase):
        if phase == ShutdownPhase.FINAL:
            self.stopping = True

    def unfinished(self):
        """(running job or None, [queued jobs])"""
        current = self.current
        running = None
        queued = []
        for fn, job in queue_jobs(self.queue_dir):
            if current and fn == current[0]:
                running = job
            else:
                queued.append(job)
        return running, queued

    def cancel(self, fn):
        """Remove a queued job. Returns False if it is running or gone"""
        with self.lock:
            if self.current and self.current[0] == fn:
                return False
            job = xystitch.read_json(fn)
            if job is None:
                return False
            entry = stitch.read_record(job["scan_dir"]).get(job["engine"], {})
            if entry.get("state") == "running" and stitch.owner_alive(entry):
                # By another process (ex: left from last time)
                return False
            queue_remove(fn)
            stitch.record(job["scan_dir"], job["engine"], "removed")
        self.log(f"Local stitch: removed {describe(job)} from the queue")
        return True

    def shutdown_summary(self):
        """Lines on what happens to the unfinished stitches"""
        running, queued = self.unfinished()
        ret = []
        if running:
            ret.append(
                f"Local stitch: {describe(running)} continues in the background, log: {self.log_fn(running)}"
            )
        for job in queued:
            ret.append(f"Local stitch: still queued: {describe(job)}")
        if queued:
            ret.append(
                f"Local stitch: {len(queued)} queued will run when Argus is started again. To run now: {RERUN_CLI}"
            )
        return ret

    def log_fn(self, job):
        return os.path.join(job["scan_dir"], stitch.LOG_FN)

    def command(self, fn):
        return [sys.executable, "-m", "uscope.stitch_queue", fn]

    def run(self):
        first = True
        while not self.stopping:
            jobs = []
            try:
                if first and not migrate_queue(self.queue_dir, log=self.log):
                    time.sleep(self.POLL)
                    continue
                jobs = self.poll_queue(resumed=first)
                first = False
                if jobs:
                    self.run_one(*jobs[0])
            except Exception as e:
                self.log(f"WARNING: local stitch queue: {e}")
                traceback.print_exc()
            if not jobs:
                time.sleep(self.POLL)

    def poll_queue(self, resumed=False):
        jobs = queue_jobs(self.queue_dir)
        for i, (fn, job) in enumerate(jobs):
            if fn in self.seen:
                continue
            self.seen.add(fn)
            if resumed:
                self.log(f"Local stitch: {describe(job)} left from last time")
            elif i:
                self.log(f"Local stitch: queued {describe(job)}, {i} ahead")
        self.update_status(jobs)
        return jobs

    def update_status(self, jobs):
        text = ""
        if self.current:
            fn, job, tstart = self.current
            minutes = int((time.time() - tstart) / 60)
            text = f"Stitching {describe(job)}, {minutes} min"
            queued = sum(1 for fn2, _job in jobs if fn2 != fn)
            if queued:
                text += f", {queued} queued"
        elif jobs:
            text = f"{len(jobs)} local stitch{'' if len(jobs) == 1 else 'es'} queued"
        if text != self.status:
            self.status = text
            if self.status_changed:
                self.status_changed(text)

    def run_one(self, fn, job):
        tstart = time.time()
        detached = False
        try:
            with self.lock:
                if not os.path.exists(fn):
                    # cancel()
                    return
                self.current = (fn, job, tstart)
            self.log(f"Local stitch: starting {describe(job)}")
            popen = self.popen(fn, job)
            while popen.poll() is None:
                if self.stopping:
                    detached = True
                    return
                self.poll_queue()
                time.sleep(self.POLL)
            rc = popen.returncode
            if rc not in (0, EXIT_FAILED, EXIT_GONE):
                # Didn't get to record it itself
                self.record_failed(job, f"exit code {rc}")
            self.log_result(job, rc, time.time() - tstart)
        except Exception as e:
            self.log(f"WARNING: local stitch of {describe(job)} failed: {e}")
            traceback.print_exc()
            self.record_failed(job, str(e))
        finally:
            if not detached:
                self.current = None
                # Normally gone. If the process was killed (ex: out of
                # memory) don't try forever
                queue_remove(fn)
                self.update_status(queue_jobs(self.queue_dir))

    def record_failed(self, job, error):
        started = stitch.read_record(job["scan_dir"]).get(job["engine"],
                                                          {}).get("started")
        stitch.record(job["scan_dir"],
                      job["engine"],
                      "failed",
                      started=started,
                      ended=stitch.now(),
                      error=error)

    def popen(self, fn, job):
        # Not our stdout, session: must survive Argus and its terminal
        try:
            logf = open(self.log_fn(job), "a")
        except OSError:
            logf = open(os.devnull, "w")
        with logf:
            return subprocess.Popen(self.command(fn),
                                    stdin=subprocess.DEVNULL,
                                    stdout=logf,
                                    stderr=subprocess.STDOUT,
                                    env=module_env(),
                                    start_new_session=True)

    def log_result(self, job, rc, elapsed):
        elapsed = format_elapsed(elapsed)
        if rc == 0:
            self.log(f"Local stitch: finished {describe(job)} in {elapsed}")
        elif rc == EXIT_GONE:
            self.log(
                f"Local stitch: {describe(job)} was handled by another process, see {self.log_fn(job)}"
            )
        else:
            why = (last_line(self.log_fn(job))
                   if rc == EXIT_FAILED else None) or f"exit code {rc}"
            self.log(
                f"WARNING: local stitch of {describe(job)} failed after {elapsed}: {why}. See {self.log_fn(job)}"
            )


def main():
    """One queued job, for LocalStitchThread"""
    low_priority()
    return run_queued(os.path.abspath(sys.argv[1]))


if __name__ == "__main__":
    sys.exit(main())
