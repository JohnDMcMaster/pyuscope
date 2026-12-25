"""
Local (Fiji, xystitch) stitches run in the background so that they don't hold
up the post-processing of later scans

The queue is a scratch directory (<data dir>/stitch/) with one .json file per
stitch, oldest first. What became of a stitch is in the scan directory, see
uscope/stitch.py
-Scan processing (pprocess) adds a job once the scan's final images are in place
-LocalStitchThread (Argus) runs the jobs one at a time, each in its own low
priority process
-That process records the result in the scan directory and removes the job

Local workers stop on exit or crash unless explicitly released at quit.
Interrupted and queued jobs stay on disk until Argus is started again (or
utils/stitch_queue.py drain)
"""

from uscope import stitch
from uscope import xystitch
from uscope.threads import ShutdownPhase, SimpleThread
from uscope.util import utcnow
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
import traceback

QUEUE_DIR = "stitch"
# Below scan processing (10), which is below capture and the GUI (0)
NICE = 15
RERUN_CLI = "utils/stitch_queue.py drain"

KEEP_RUNNING = b"K"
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
    title = ("Processing" if job["type"] == "process" else
             stitch.ENGINES[job["engine"]].title)
    return f"{job['name']} ({title})"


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
            if job and (job.get("engine") in stitch.ENGINES or
                        job.get("type") == "process"):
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


def running(directory, pending_owner=None):
    """Live work only. An interrupted worker with a queue file is retryable."""
    entries = stitch.read_record(directory)
    for name in sorted(entries, key=lambda name: name == "processing"):
        entry = entries[name]
        if entry.get("state") not in ("pending", "running"):
            continue
        if (pending_owner and entry["state"] == "pending" and
                str(entry.get("pid")) == pending_owner):
            continue
        if stitch.owner_alive(entry):
            return name
    for engine in stitch.ENGINES.values():
        if engine.local:
            status = engine.receipt_status(directory)
            if status and status["state"] == "running":
                return engine.name


def show_progress(directory, offsets):
    name = running(directory)
    fn = stitch.find_log(directory, name) if name in stitch.ENGINES else os.path.join(
        directory, stitch.LOG_FN)
    if not fn:
        return
    try:
        with open(fn, "rb") as f:
            st = os.fstat(f.fileno())
            key = (fn, st.st_ino)
            offset = offsets.get(key, max(0, st.st_size - 4096))
            f.seek(offset if offset <= st.st_size else 0)
            text = f.read(65536).decode(errors="replace")
            offsets[key] = f.tell()
    except OSError:
        return
    if text:
        print(text, end="", flush=True)


def follow_result(directory):
    statuses = stitch.scan_status(directory)
    for name, status in statuses.items():
        print(f"{name}: {status['state']} {status['error'] or status['output'] or ''}")
    return not any(s["state"] == "failed" for s in statuses.values())


def follow(directory, verbose=True):
    print("Already running. Following progress...", flush=True)
    offsets = {}
    while running(directory):
        if verbose:
            show_progress(directory, offsets)
        time.sleep(0.5)
    return follow_result(directory)


@contextlib.contextmanager
def processing_lock(directory, wait=True, verbose=True):
    """Serialize changes to a scan, independently of the short stitch.json lock."""
    try:
        import fcntl
    except ImportError:
        yield False
        return
    with open(os.path.join(directory, ".processing.lock"), "a") as f:
        offsets = {}
        followed = False
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait:
                    raise
                if not followed:
                    print("Already processing. Following progress...", flush=True)
                followed = True
                if verbose:
                    show_progress(directory, offsets)
                time.sleep(0.5)
        yield followed


def run_queued(fn, log=print, verbose=False):
    """Argus and the administrative drain serialize background jobs."""
    with queue_lock(os.path.dirname(fn), log=log):
        job = xystitch.read_json(fn)
        if not job:
            return EXIT_GONE
        directory = job["scan_dir"]
        if not os.path.isdir(directory):
            log(f"ERROR: missing scan: {directory}")
            queue_remove(fn)
            return EXIT_FAILED
        with processing_lock(directory):
            return run_job(fn, job, log, verbose=verbose)


def run_job(fn, job, log=print, verbose=False):
    """Caller holds the scan lock. Recheck after a competing claim/cancel."""
    if not os.path.exists(fn):
        return EXIT_GONE
    directory = job["scan_dir"]
    tstart = time.time()
    log(f"Starting {describe(job)}")
    try:
        if job["type"] == "process":
            from uscope.pprocess import execute
            execute(directory, job["plan"], log=log, job=fn)
        else:
            stitch.run(stitch.get_engine(job["engine"]), job["image_dir"],
                       directory, name=job["name"], lazy=job["lazy"],
                       log=log, job=fn, verbose=verbose)
        log(f"Finished {describe(job)} in {format_elapsed(time.time() - tstart)}")
        ret = 0
    except Exception as e:
        if not isinstance(e, (ValueError, RuntimeError)):
            traceback.print_exc()
        log(f"ERROR: {e}")
        ret = EXIT_FAILED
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
        self.keep_job = None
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
                # Preserve identity across the quit dialog, even if a new
                # job starts for the same scan while the dialog is open.
                running = current[1]
            else:
                queued.append(job)
        return running, queued

    def keep_on_exit(self, job):
        """Approval is for this particular invocation, never the next job."""
        self.keep_job = job

    def cancel(self, fn):
        """Remove a queued job. Returns False if it is running or gone"""
        with self.lock:
            if self.current and self.current[0] == fn:
                return False
            job = xystitch.read_json(fn)
            if job is None:
                return False
            directory = job["scan_dir"]
            try:
                with processing_lock(directory, wait=False):
                    if not os.path.exists(fn) or running(directory):
                        return False
                    queue_remove(fn)
                    stitch.record(directory, job["engine"], "removed")
            except BlockingIOError:
                return False
            except FileNotFoundError:
                queue_remove(fn)
        self.log(f"Local stitch: removed {describe(job)} from the queue")
        return True

    def shutdown_summary(self):
        """Lines on what happens to the unfinished stitches"""
        running, queued = self.unfinished()
        ret = []
        if running and running is self.keep_job:
            ret.append(f"Local stitch: {describe(running)} continuing, "
                       f"log: {self.log_fn(running)}")
        elif running:
            ret.append(
                f"Local stitch: {describe(running)} stopping, will retry when Argus restarts"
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
        return [sys.executable, "-m", "uscope.stitch_queue", fn,
                str(os.getpid())]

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
        interrupted = False
        popen = None
        released = False
        try:
            with self.lock:
                if self.stopping or not os.path.exists(fn):
                    interrupted = True
                    # Shutdown or cancel()
                    return
                self.current = (fn, job, tstart)
            self.log(f"Local stitch: starting {describe(job)}")
            popen = self.popen(fn, job)
            while popen.poll() is None:
                if self.stopping:
                    interrupted = True
                    if job is self.keep_job:
                        # A private pipe per worker. Only an explicit byte
                        # lets it survive Argus going away.
                        with contextlib.suppress(BrokenPipeError):
                            popen.stdin.write(KEEP_RUNNING)
                            released = True
                    return
                self.poll_queue()
                time.sleep(self.POLL)
            rc = popen.returncode
            if rc not in (0, EXIT_FAILED, EXIT_GONE):
                # Didn't get to record it itself
                self.record_failed(job, self.exit_error(rc))
            self.log_result(job, rc, time.time() - tstart)
        except Exception as e:
            self.log(f"WARNING: local stitch of {describe(job)} failed: {e}")
            traceback.print_exc()
            self.record_failed(job, str(e))
        finally:
            if popen is not None:
                if not released and popen.poll() is None:
                    stop_worker(popen)
                popen.stdin.close()
            self.current = None
            if not interrupted:
                # Normally gone. If the process was killed (ex: out of
                # memory) don't try forever
                queue_remove(fn)
                self.update_status(queue_jobs(self.queue_dir))

    @staticmethod
    def exit_error(rc):
        return xystitch.exit_error(rc, "stitch process")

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
        # Isolate the group so stopping it cannot signal Argus itself.
        try:
            logf = open(self.log_fn(job), "a")
        except OSError:
            logf = open(os.devnull, "w")
        with logf:
            return subprocess.Popen(self.command(fn),
                                    stdin=subprocess.PIPE,
                                    bufsize=0,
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
                   if rc == EXIT_FAILED else None) or self.exit_error(rc)
            self.log(
                f"WARNING: local stitch of {describe(job)} failed after {elapsed}: {why}. See {self.log_fn(job)}"
            )


def stop_worker(proc):
    """Give the engine time to clean up, then stop any remaining helpers."""
    if os.name != "posix":
        proc.kill()
        proc.wait()
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def watch_parent(parent_pid, control):
    # Check the launcher's PID even if Argus died during worker startup.
    # A forked sibling could still hold the pipe open, so never wait for EOF.
    with control:
        while os.getppid() == parent_pid:
            time.sleep(0.2)
        if control.read(1) != KEEP_RUNNING:
            os.killpg(os.getpid(), signal.SIGKILL)


def main():
    """One queued job, for LocalStitchThread"""
    if len(sys.argv) > 2 and os.name == "posix":
        if os.getpgrp() != os.getpid():
            raise RuntimeError("Expected a private stitch process group")
        parent_pid = int(sys.argv[2])
        # Keep the approval channel private. Engines still get /dev/null.
        control = os.fdopen(os.dup(0), "rb", buffering=0)
        os.set_blocking(control.fileno(), False)
        with open(os.devnull, "rb") as null:
            os.dup2(null.fileno(), 0)
        if os.getppid() != parent_pid:
            with control:
                if control.read(1) != KEEP_RUNNING:
                    return EXIT_GONE
        else:
            threading.Thread(target=watch_parent, args=(parent_pid, control),
                             daemon=True).start()
    low_priority()
    return run_queued(os.path.abspath(sys.argv[1]))


if __name__ == "__main__":
    sys.exit(main())
