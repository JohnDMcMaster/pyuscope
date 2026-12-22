"""
Local (Fiji, xystitch) stitches of processed scans, run in the background so
that they don't hold up the post-processing of later scans

The queue is a directory with one .json file per stitch, oldest first:
-Scan processing (cs_auto) adds a job once the scan's final images are in place
-LocalStitchThread (Argus) runs the jobs one at a time, each in its own low
priority process
-That process moves the job to done/ (with the result) when the stitch
finished or failed

A running stitch isn't tied to Argus: it completes if Argus is closed
Queued ones stay on disk until Argus is started again (or
utils/local_stitch.py is run)
"""

from uscope import fiji_stitch
from uscope import xystitch
from uscope.threads import ShutdownPhase, SimpleThread
from uscope.util import utcnow
import contextlib
import os
import subprocess
import sys
import threading
import time
import traceback

QUEUE_DIR = "local_stitch"
# Relative to the queue: finished and failed jobs, same file names
DONE_DIR = "done"
DONE_MAX = 50
# Relative to the scan directory
LOG_FN = "local_stitch.log"
KINDS = {"fiji": "Fiji", "xystitch": "xystitch"}
# Below scan processing (10), which is below capture and the GUI (0)
NICE = 15
RERUN_CLI = "utils/local_stitch.py"

EXIT_FAILED = 1
# Another process (ex: started before Argus was restarted) had the job
EXIT_GONE = 3


def make_job(kind, image_dir, scan_dir, name=None, lazy=True):
    """Paths are absolute: may be run later from somewhere else"""
    assert kind in KINDS, kind
    scan_dir = os.path.abspath(scan_dir)
    return {
        "type": "local_stitch",
        "kind": kind,
        "image_dir": os.path.abspath(image_dir),
        "scan_dir": scan_dir,
        "name": name or os.path.basename(scan_dir),
        "lazy": bool(lazy),
        "queued": utcnow().isoformat(),
    }


def describe(job):
    return f"{job['name']} ({KINDS[job['kind']]})"


def output_path(job):
    """Where the stitch goes, a previous one is replaced"""
    if job["kind"] == "fiji":
        return os.path.join(job["scan_dir"], fiji_stitch.OUT_DIR,
                            fiji_stitch.OUT_IMAGE)
    return os.path.join(job["scan_dir"], xystitch.OUT_DIR, "out")


def format_elapsed(seconds):
    seconds = int(seconds)
    ret = "%u:%02u" % (seconds // 60 % 60, seconds % 60)
    if seconds >= 3600:
        ret = "%u:%s" % (seconds // 3600, ret.zfill(5))
    return ret


def run_job(job, log=print):
    """Stitch now. Returns the output file / directory. Raises on failure"""
    if job["kind"] == "fiji":
        return fiji_stitch.stitch_dir(job["image_dir"],
                                      out_dir=os.path.join(
                                          job["scan_dir"],
                                          fiji_stitch.OUT_DIR),
                                      lazy=job["lazy"],
                                      log=log)
    elif job["kind"] == "xystitch":
        xystitch.stitch_local(job["image_dir"],
                              scan_dir=job["scan_dir"],
                              name=job["name"],
                              lazy=job["lazy"],
                              log=log)
        return output_path(job)
    else:
        raise ValueError(f"Bad local stitch {job['kind']!r}")


def default_queue_dir():
    from uscope import config
    return os.path.abspath(
        os.path.join(config.get_bc().get_data_dir(), QUEUE_DIR))


def queue_add(queue_dir, job):
    os.makedirs(queue_dir, exist_ok=True)
    fn = os.path.join(queue_dir,
                      "%020u-%u.json" % (time.time_ns(), os.getpid()))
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
            if job and job.get("kind") in KINDS:
                ret.append((fn, job))
    return ret


def queue_remove(fn):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(fn)


def outstanding(queue_dir, scan_dir):
    """Is a stitch of this scan running or queued?"""
    scan_dir = os.path.realpath(scan_dir)
    return any(
        os.path.realpath(job["scan_dir"]) == scan_dir
        for _fn, job in queue_jobs(queue_dir))


def run_again(queue_dir, jobs):
    """
    Queue finished (or removed) jobs again, as new ones that replace the
    previous output
    Both stitches (Fiji, xystitch) of a scan can be queued in one call
    Returns ([queued file name], [(job, why it wasn't queued)])
    """
    fns = []
    refused = []
    added = set()
    busy = {
        job["scan_dir"]
        for job in jobs if outstanding(queue_dir, job["scan_dir"])
    }
    for job in jobs:
        key = (job["kind"], job["scan_dir"])
        if job["scan_dir"] in busy:
            refused.append(
                (job, "a stitch of this scan is running or queued"))
        elif not os.path.isdir(job["image_dir"]):
            refused.append((job, f"no images: {job['image_dir']} is gone"))
        elif key not in added:
            # Not twice if several runs of it are selected
            added.add(key)
            fns.append(
                queue_add(
                    queue_dir,
                    make_job(job["kind"],
                             job["image_dir"],
                             job["scan_dir"],
                             name=job["name"],
                             lazy=False)))
    return fns, refused


def done_jobs(queue_dir, cache={}):
    """
    {queue file name: job}, latest first
    cache: a previous return value, they don't change
    """
    done_dir = os.path.join(queue_dir, DONE_DIR)
    ret = {}
    for name in reversed(done_names(done_dir)):
        fn = os.path.join(queue_dir, name)
        job = cache.get(fn) or xystitch.read_json(os.path.join(done_dir, name))
        if job and job.get("kind") in KINDS:
            ret[fn] = dict(job, fn=fn)
    return ret


def done_add(fn, job, started, output=None, error=None):
    """
    Record the result of a queued job. Doesn't remove it from the queue
    started: None if it was removed instead of run
    """
    if started is None:
        state = "removed"
    else:
        state = "failed" if error else "done"
    done_dir = os.path.join(os.path.dirname(fn), DONE_DIR)
    os.makedirs(done_dir, exist_ok=True)
    xystitch.write_json(
        os.path.join(done_dir, os.path.basename(fn)),
        dict(job,
             state=state,
             started=started,
             elapsed=None if started is None else time.time() - started,
             output=output,
             error=error))
    for name in done_names(done_dir)[:-DONE_MAX]:
        queue_remove(os.path.join(done_dir, name))


def done_names(done_dir):
    """Oldest first"""
    try:
        return sorted(n for n in os.listdir(done_dir) if n.endswith(".json"))
    except FileNotFoundError:
        return []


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
        output = None
        error = None
        tstart = time.time()
        log(f"Local stitch: {utcnow().isoformat()}: starting {describe(job)}")
        try:
            output = run_job(job, log=log)
            log(f"Local stitch: finished {describe(job)} in {format_elapsed(time.time() - tstart)}"
                )
        except Exception as e:
            traceback.print_exc()
            # Last line: shown by LocalStitchThread
            log(f"ERROR: {e}")
            error = str(e) or type(e).__name__
            ret = EXIT_FAILED
        try:
            done_add(fn, job, tstart, output=output, error=error)
        except OSError:
            # Only for display: the job must still leave the queue
            traceback.print_exc()
        queue_remove(fn)
        return ret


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
        # File name => job, they don't change
        self.done_cache = {}

    def shutdown_request(self, phase):
        if phase == ShutdownPhase.FINAL:
            self.stopping = True

    def outstanding(self, scan_dir):
        return outstanding(self.queue_dir, scan_dir)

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

    def jobs(self):
        """
        Every job for display: running, queued (next first), then finished
        ones (latest first), as dicts with
        "fn", "state": "running", "queued", "done", "failed" or "removed",
        "started" (time.time()) and "elapsed" (s): None if it wasn't
        "output", "error" if finished
        """
        current = self.current
        # Before done: a job is recorded there first, then leaves the queue
        queue = queue_jobs(self.queue_dir)
        cache = done_jobs(self.queue_dir, self.done_cache)
        self.done_cache = cache

        running = []
        queued = []
        for fn, job in queue:
            if current and fn == current[0]:
                running.append(
                    dict(job,
                         fn=fn,
                         state="running",
                         started=current[2],
                         elapsed=time.time() - current[2]))
            elif fn not in cache:
                queued.append(
                    dict(job, fn=fn, state="queued", started=None,
                         elapsed=None))
        active = {job["fn"] for job in running}
        return running + queued + [
            job for fn, job in cache.items() if fn not in active
        ]

    def cancel(self, fn):
        """Remove a queued job. Returns False if it is running or gone"""
        with self.lock:
            if self.current and self.current[0] == fn:
                return False
            job = xystitch.read_json(fn)
            if job is None:
                return False
            with contextlib.suppress(OSError):
                done_add(fn, job, None)
            queue_remove(fn)
        self.log(f"Local stitch: removed {describe(job)} from the queue")
        return True

    def run_again(self, jobs):
        """See run_again(). Returns the refused ones"""
        fns, refused = run_again(self.queue_dir, jobs)
        for fn in fns:
            job = xystitch.read_json(fn)
            if job:
                self.log(f"Local stitch: running {describe(job)} again")
        for job, why in refused:
            self.log(f"Local stitch: not running {describe(job)} again: {why}")
        return refused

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
        return os.path.join(job["scan_dir"], LOG_FN)

    def command(self, fn):
        return [sys.executable, "-m", "uscope.local_stitch", fn]

    def run(self):
        first = True
        while not self.stopping:
            jobs = []
            try:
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
                done_add(fn, job, tstart, error=f"exit code {rc}")
            self.log_result(job, rc, time.time() - tstart)
        except Exception as e:
            self.log(f"WARNING: local stitch of {describe(job)} failed: {e}")
            traceback.print_exc()
            with contextlib.suppress(OSError):
                done_add(fn, job, tstart, error=str(e))
        finally:
            if not detached:
                self.current = None
                # Normally gone. If the process was killed (ex: out of
                # memory) don't try forever
                queue_remove(fn)
                self.update_status(queue_jobs(self.queue_dir))

    def popen(self, fn, job):
        env = dict(os.environ)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = os.pathsep.join(
            [root] + [p for p in (env.get("PYTHONPATH"), ) if p])
        env["PYTHONUNBUFFERED"] = "1"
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
                                    env=env,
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
    import argparse

    parser = argparse.ArgumentParser(
        description="Run queued local (Fiji, xystitch) stitches")
    parser.add_argument("--list",
                        action="store_true",
                        help="Only show what is queued and finished")
    parser.add_argument(
        "--again",
        metavar="SCAN_DIR",
        action="append",
        help=
        "Run the finished stitches of this scan again (replaces their output)")
    parser.add_argument("jobs",
                        nargs="*",
                        help="Queued job files (default: all of them)")
    args = parser.parse_args()

    if args.list:
        for fn, job in queue_jobs(default_queue_dir()):
            print(f"{fn}: {describe(job)}: {job['scan_dir']}")
        for job in done_jobs(default_queue_dir()).values():
            print(f"{job['state']}: {describe(job)}: {job['scan_dir']}")
        return 0

    again = []
    if args.again:
        scan_dirs = [os.path.realpath(d) for d in args.again]
        jobs = [
            job for job in done_jobs(default_queue_dir()).values()
            if os.path.realpath(job["scan_dir"]) in scan_dirs
        ]
        again, refused = run_again(default_queue_dir(), jobs)
        for job, why in refused:
            print(f"Local stitch: not running {describe(job)} again: {why}")
        if not again:
            if not jobs:
                print("Local stitch: no finished stitch of " +
                      ", ".join(args.again))
            return EXIT_FAILED

    if hasattr(os, "nice"):
        os.nice(max(0, NICE - os.nice(0)))
    fns = again + args.jobs or [fn for fn, _job in queue_jobs(default_queue_dir())]
    if not fns:
        print("Local stitch: nothing queued")
    ret = 0
    for fn in fns:
        rc = run_queued(os.path.abspath(fn))
        # A single job's exit code is for LocalStitchThread
        if rc and (len(fns) == 1 or rc != EXIT_GONE):
            ret = rc
    return ret


if __name__ == "__main__":
    sys.exit(main())
