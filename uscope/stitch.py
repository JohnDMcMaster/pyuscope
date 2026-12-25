"""
Stitch engines and the stitches of a scan

The scan directory is the source of truth:
-Output: <scan>/fiji/, <scan>/xystitch/
-What was asked for when the scan was taken: uscan.json pconfig.ipp
-State of each engine: <scan>/stitch.json, else (older scans, stitched by
hand) the engine's own receipt: fiji/fiji_stitch.json, xystitch/status.json,
xystitch_remote.json

Local engines stitch on this machine, one at a time (see
uscope/stitch_queue.py). Remote ones only submit: start() returns once the
scan was sent

More engines: a .py file in <script dir>/stitch_engines/ (bc script_dirs, same
as scripts and GUI plugins) with ENGINES = [MyEngine()], Engine subclasses.
They show up in Argus and utils/stitch.py like the built in
ones. See examples/stitch_engines/
"""

from uscope import config
from uscope import fiji_stitch
from uscope import xystitch
from uscope.util import utcnow
from collections import OrderedDict
import contextlib
import datetime
import glob
import importlib.util
import json
import os
import psutil
import re
import socket

# Relative to the scan directory
STITCH_FN = "stitch.json"
# Output of the background stitches
LOG_FN = "stitch.log"
"""
Engine states
requested: marked for stitching, but not stitched (or no longer queued)
pending: waiting for the scan's post-processing (or another stitch)
submitted: sent to a remote engine
skipped: can't be stitched, see "error"
removed: taken out of the queue
"""
ACTIVE_STATES = ("pending", "queued", "running")
STATES = ("requested", ) + ACTIVE_STATES + ("submitted", "done", "failed",
                                            "skipped", "removed")


def now():
    return utcnow().isoformat()


def parse_time(s):
    """isoformat(), UTC unless it says otherwise => time.time() or None"""
    try:
        t = datetime.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    return t.timestamp()


def make_status(state, started=None, ended=None, output=None, error=None):
    """
    started, ended: isoformat() or None
    Returned times are time.time(), "time" is the latest known one
    """
    started = parse_time(started)
    ended = parse_time(ended)
    elapsed = None
    if started is not None and ended is not None:
        elapsed = max(0, ended - started)
    return {
        "state": state,
        "started": started,
        "elapsed": elapsed,
        "time": ended if ended is not None else started,
        "output": output,
        "error": error,
    }


def process_owner():
    """Identifies this process, see owner_alive()"""
    return {
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "pid_started": psutil.Process().create_time(),
    }


def owner_alive(j):
    """Is the process that wrote process_owner() still running?"""
    if j.get("host") != socket.gethostname():
        # Can't tell: another machine sharing the scan directory
        return True
    try:
        started = psutil.Process(j["pid"]).create_time()
    except (KeyError, TypeError, ValueError, psutil.Error):
        return False
    # The pid may have been reused. Not given by xy-job
    want = j.get("pid_started")
    return want is None or abs(started - want) < 2


"""
stitch.json
"""


def read_record(scan_dir):
    """{engine name: {"state", ...}}"""
    j = xystitch.read_json(os.path.join(scan_dir, STITCH_FN), {})
    engines = j.get("engines")
    return engines if isinstance(engines, dict) else {}


@contextlib.contextmanager
def scan_lock(scan_dir):
    """Argus, process_scan and a stitch may record something at the same time"""
    fd = None
    try:
        try:
            import fcntl
            fd = os.open(scan_dir, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except (ImportError, OSError):
            # Windows, some network file systems
            pass
        yield
    finally:
        if fd is not None:
            os.close(fd)


def record(scan_dir, name, state, only=None, **kwargs):
    """
    Replace what is known on engine name
    only: function(current entry), do nothing if it returns False
    Never raises: a scan that can't be written to is stitched anyway
    """
    assert state in STATES, state
    fn = os.path.join(scan_dir, STITCH_FN)
    entry = {k: v for k, v in kwargs.items() if v is not None}
    entry.update(state=state, updated=now())
    output = entry.get("output")
    if output:
        # The scan directory may be moved
        entry["output"] = os.path.relpath(output, scan_dir)
    if state in ("pending", "running"):
        entry.update(process_owner())
    try:
        with scan_lock(scan_dir):
            engines = read_record(scan_dir)
            if only and not only(engines.get(name, {})):
                return
            engines[name] = entry
            xystitch.write_json(fn, {"type": "stitch", "engines": engines})
    except OSError as e:
        print(f"WARNING: failed to write {fn}: {e}")


def recorded_status(scan_dir, entry):
    state = entry.get("state")
    if state not in STATES:
        return None
    error = entry.get("error")
    if state == "queued" and not os.path.exists(entry.get("job", "")):
        # The queue was deleted
        state = "requested"
    elif state in ("pending", "running") and not owner_alive(entry):
        if os.path.exists(entry.get("job", "")):
            state = "queued"
        elif state == "pending":
            state = "requested"
        else:
            state = "failed"
            error = "interrupted"
    output = entry.get("output")
    if output:
        output = os.path.join(scan_dir, output)
    ret = make_status(state,
                      started=entry.get("started"),
                      ended=entry.get("ended"),
                      output=output,
                      error=error)
    if ret["time"] is None:
        ret["time"] = parse_time(entry.get("updated"))
    if state in ACTIVE_STATES:
        ret["job"] = entry.get("job")
    return ret


"""
Engines
"""


class Engine:
    # Command line, stitch.json
    name = None
    # GUI, log messages
    title = None
    # Stitches on this machine: start() returns when it is done
    # Otherwise start() submits the scan
    local = True

    # Sends the images to an outside service: front ends ask first
    uploads = False

    def requested(self, ippj):
        """Do these post-processing options (pconfig["ipp"]) ask for it?"""
        return self.name in (ippj.get("stitch_engines") or [])

    def unavailable(self):
        """Why the engine can't be used here, None if it can"""
        return None

    def can_stitch(self, scan_dir):
        """Why this scan can't be stitched, None if it can"""
        if not os.path.isdir(scan_dir):
            return f"{scan_dir} is gone"
        return None

    def output_dir(self, scan_dir):
        """Replaced by a new stitch. None if there is no local output"""
        return None

    def output(self, scan_dir):
        """Existing output, None if there is none"""
        return None

    def log_fn(self, scan_dir):
        """The engine's own log"""
        return None

    def receipt_status(self, scan_dir):
        """status() only from the engine's own files"""
        return None

    def status(self, scan_dir, recorded=None):
        """
        make_status() dict from the scan directory, None if this engine was
        never used on it
        recorded: read_record() if already read
        """
        if recorded is None:
            recorded = read_record(scan_dir)
        entry = recorded.get(self.name)
        ret = recorded_status(scan_dir, entry) if entry else None
        if ret and ret["state"] in ACTIVE_STATES:
            return ret
        receipt = self.receipt_status(scan_dir)
        if receipt and (ret is None
                        or ret["state"] in ("requested", "submitted") or
                        (receipt["time"] or 0) > (ret["time"] or 0)):
            return receipt
        if ret and ret["state"] == "done":
            ret["output"] = self.output(scan_dir)
            if not ret["output"]:
                ret["error"] = "output was removed or replaced"
        return ret

    def start(self, image_dir, scan_dir, name, lazy=True, log=print, **kwargs):
        """
        Stitch or submit now. Returns the output (None if remote)
        Raises on failure
        lazy: not if already done
        """
        raise NotImplementedError


class FijiEngine(Engine):
    name = "fiji"
    title = "Fiji"

    def requested(self, ippj):
        return bool(ippj.get("fiji_stitch"))

    def unavailable(self):
        try:
            if not fiji_stitch.find_fiji():
                return "Fiji not found"
        except ValueError as e:
            return str(e)
        return None

    def can_stitch(self, scan_dir):
        why = super().can_stitch(scan_dir)
        if why is None and not xystitch.find_uscan_json(scan_dir):
            why = "no uscan.json"
        return why

    def output_dir(self, scan_dir):
        return os.path.join(scan_dir, fiji_stitch.OUT_DIR)

    def output(self, scan_dir):
        fn = os.path.join(self.output_dir(scan_dir), fiji_stitch.OUT_IMAGE)
        return fn if os.path.exists(fn) else None

    def log_fn(self, scan_dir):
        return os.path.join(self.output_dir(scan_dir), "fiji.log")

    def receipt_status(self, scan_dir):
        out_dir = self.output_dir(scan_dir)
        j = xystitch.read_json(os.path.join(out_dir, fiji_stitch.RECEIPT_FN))
        output = self.output(scan_dir)
        if j and output:
            return make_status("done", j.get("time_start"), j.get("time_end"),
                               output)
        if os.path.exists(self.log_fn(scan_dir)):
            return make_status("failed", error="incomplete, see fiji.log")
        return None

    def start(self, image_dir, scan_dir, name, lazy=True, log=print, **kwargs):
        return fiji_stitch.stitch_dir(image_dir,
                                      out_dir=self.output_dir(scan_dir),
                                      lazy=lazy,
                                      log=log)


class XystitchEngine(Engine):
    """Both leave an xystitch job in <scan>/xystitch/"""

    # pconfig["ipp"]["xystitch"]
    mode = None

    def requested(self, ippj):
        return ippj.get("xystitch") == self.mode

    def output_dir(self, scan_dir):
        return os.path.join(scan_dir, xystitch.OUT_DIR)

    def output(self, scan_dir):
        d = os.path.join(self.output_dir(scan_dir), "out")
        if (xystitch.is_local_job(scan_dir) == self.local
                and os.path.isdir(d)):
            return d
        return None

    def log_fn(self, scan_dir):
        if xystitch.is_local_job(scan_dir) != self.local:
            return None
        return os.path.join(self.output_dir(scan_dir), "log", "stitch.log")


class XystitchLocalEngine(XystitchEngine):
    name = "xystitch-local"
    title = "xystitch"
    mode = "local"

    def unavailable(self):
        try:
            if not xystitch.find_xy_job():
                return "xy-job not found"
        except ValueError as e:
            return str(e)
        return None

    def receipt_status(self, scan_dir):
        j = xystitch.local_status(scan_dir)
        if not j or not xystitch.is_local_job(scan_dir):
            return None
        state = j.get("state")
        if state == "done":
            error = None
        elif state in xystitch.FINAL_STATES or not owner_alive(j):
            error = (xystitch.describe(j)
                     if state in xystitch.FINAL_STATES else "interrupted")
            state = "failed"
        else:
            return make_status("running", j.get("started"))
        return make_status(state, j.get("started"), j.get("updated"),
                           self.output(scan_dir), error)

    def start(self, image_dir, scan_dir, name, lazy=True, log=print, **kwargs):
        xystitch.stitch_local(image_dir,
                              scan_dir=scan_dir,
                              name=name,
                              lazy=lazy,
                              log=log)
        return os.path.join(self.output_dir(scan_dir), "out")


class XystitchRemoteEngine(XystitchEngine):
    """Argus' xystitch tab downloads the results when they are done"""
    name = "xystitch-remote"
    title = "xystitch remote"
    mode = "remote"
    local = False

    def unavailable(self):
        return xystitch.remote_unavailable_reason()

    def receipt_status(self, scan_dir):
        j = xystitch.receipt_read(scan_dir)
        if not j.get("job"):
            return None
        started = j.get("time_start")
        state = j.get("state")
        if state == "done" and j.get("results"):
            output = self.output(scan_dir)
            return make_status(
                "done", started, j.get("time_end"), output,
                None if output else "output was removed or replaced")
        if state in xystitch.FINAL_STATES and state != "done":
            return make_status("failed",
                               started,
                               j.get("time_end"),
                               error=xystitch.describe(j))
        if not j.get("time_uploaded"):
            return make_status("failed", started, error="upload interrupted")
        return make_status("submitted", started)

    def start(self, image_dir, scan_dir, name, lazy=True, log=print, **kwargs):
        xystitch.submit_remote(image_dir,
                               scan_dir=scan_dir,
                               name=name,
                               lazy=lazy,
                               log=log)


# name => Engine, in display order
ENGINES = OrderedDict()


def register_engine(engine):
    if not isinstance(engine, Engine):
        raise TypeError(f"{engine!r} isn't an Engine")
    if not re.match(r"^[a-z0-9][a-z0-9_-]*$", engine.name or ""):
        raise ValueError(f"Bad stitch engine name {engine.name!r}")
    if engine.name in ENGINES:
        raise ValueError(f"There already is a stitch engine {engine.name}")
    engine.title = engine.title or engine.name
    ENGINES[engine.name] = engine


for _engine in (
        FijiEngine(),
        XystitchLocalEngine(),
        XystitchRemoteEngine(),
):
    register_engine(_engine)
BUILTIN_ENGINES = tuple(ENGINES)


def load_plugin_engines(script_dirs, log=print):
    """
    Register the engines in <script dir>/stitch_engines/*.py
    A broken one is skipped with a warning
    """
    for source, directory in script_dirs.items():
        for fn in sorted(
                glob.glob(os.path.join(directory, "stitch_engines", "*.py"))):
            base = os.path.splitext(os.path.basename(fn))[0]
            if base.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    f"uscope_stitch_engines_{source}_{base}", fn)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                for engine in module.ENGINES:
                    register_engine(engine)
            except Exception as e:
                log(f"WARNING: stitch engine {fn} skipped: "
                    f"{type(e).__name__}: {e}")


def engine_info():
    """
    [{"name", "title", "local", "uploads", "unavailable": why or None}]
    """
    return [{
        "name": engine.name,
        "title": engine.title,
        "local": engine.local,
        "uploads": engine.uploads,
        "unavailable": engine.unavailable(),
    } for engine in ENGINES.values()]


def get_engine(name):
    try:
        return ENGINES[name]
    except KeyError:
        raise ValueError(f"Unknown stitch engine {name!r}, have " +
                         ", ".join(ENGINES)) from None


def requested_engines(ippj):
    """Engine names that post-processing options (pconfig["ipp"]) ask for"""
    if ippj.get("xystitch") not in (None, ) + xystitch.MODES:
        raise ValueError(f"Bad xystitch mode {ippj['xystitch']!r}")
    return [
        engine.name for engine in ENGINES.values() if engine.requested(ippj)
    ]


"""
Scans
"""


def scan_name(scan_dir):
    return os.path.basename(os.path.abspath(scan_dir))


def describe(scan_dir, name):
    return f"{scan_name(scan_dir)} ({ENGINES[name].title})"


def scan_image_dirs(scan_dir):
    """scan_dir and the processed images nested in it (hdr/, stack/, ...)"""
    ret = []
    for root, dirs, _files in os.walk(scan_dir):
        dirs[:] = sorted(d for d in dirs
                         if d not in fiji_stitch.NOT_IMAGE_DIRS)
        ret.append(root)
    return ret


def read_uscan(scan_dir):
    """uscan.json, {} if there is none"""
    try:
        # Large: json5 would take seconds
        with open(os.path.join(scan_dir, "uscan.json")) as f:
            j = json.load(f)
    except (OSError, ValueError):
        return {}
    return j if isinstance(j, dict) else {}


def scan_ippj(uscan):
    """Post-processing options the scan was taken with"""
    ippj = (uscan.get("pconfig") or {}).get("ipp")
    return ippj if isinstance(ippj, dict) else {}


def marked_engines(scan_dir, uscan=None, recorded=None):
    """
    Engine names the scan was marked for when it was taken, or that were
    started on it later
    """
    if uscan is None:
        uscan = read_uscan(scan_dir)
    if recorded is None:
        recorded = read_record(scan_dir)
    marked = set(recorded)
    ippj = scan_ippj(uscan)
    # Not in older scans: can't tell if post-processing was turned off
    if ippj.get("post_process", True):
        with contextlib.suppress(ValueError):
            marked.update(requested_engines(ippj))
    return [name for name in ENGINES if name in marked]


def scan_status(scan_dir, marked=None):
    """
    OrderedDict engine name => make_status() dict, of the engines the scan
    was marked for or stitched with
    """
    recorded = read_record(scan_dir)
    if marked is None:
        marked = marked_engines(scan_dir, recorded=recorded)
    ret = OrderedDict()
    for name, engine in ENGINES.items():
        status = engine.status(scan_dir, recorded)
        if status is None and name in marked:
            status = make_status("requested")
        if status:
            ret[name] = status
    return ret


def active(scan_dir):
    """Is a stitch of the scan pending, queued or running?"""
    statuses = [
        recorded_status(scan_dir, entry)
        for entry in read_record(scan_dir).values()
    ]
    # Started by hand
    statuses += [
        engine.receipt_status(scan_dir) for engine in ENGINES.values()
        if engine.local
    ]
    return any(status and status["state"] in ACTIVE_STATES
               for status in statuses)


def find_log(scan_dir, name):
    """Prefer the engine's verbose output to the local launcher's summary."""
    engine = ENGINES[name]
    detail = engine.log_fn(scan_dir)
    summary = os.path.join(scan_dir, LOG_FN)
    if detail and os.path.isfile(detail):
        try:
            if os.path.getsize(detail) or not engine.local:
                return detail
        except OSError:
            # Jobs can replace their output directory during a retry.
            pass
    if engine.local and os.path.isfile(summary):
        return summary
    return detail if detail and os.path.isfile(detail) else None


class ScanLister:
    """
    Recent scans marked for stitching (or stitched). Reads a lot of files
    the first time: not for the GUI thread
    """
    # Directories looked at, latest first
    LOOK_MAX = 300

    def __init__(self, scan_root):
        self.scan_root = scan_root
        # uscan.json file name => (mtime, size), marked by it, aborted
        self.cache = {}

    def scan_dirs(self):
        """[(uscan.json mtime, directory)], latest first"""
        ret = []

        def look(directory, nested):
            try:
                entries = [e for e in os.scandir(directory) if e.is_dir()]
            except OSError:
                return
            for entry in entries:
                try:
                    st = os.stat(os.path.join(entry.path, "uscan.json"))
                    ret.append((st.st_mtime, entry.path))
                except OSError:
                    # Scans can be grouped in a directory
                    if nested:
                        look(entry.path, False)

        look(self.scan_root, True)
        ret.sort(reverse=True)
        return ret[:self.LOOK_MAX]

    def uscan_info(self, scan_dir):
        """(engines marked when the scan was taken, was it aborted)"""
        fn = os.path.join(scan_dir, "uscan.json")
        try:
            st = os.stat(fn)
        except OSError:
            return [], False
        key = (st.st_mtime, st.st_size)
        cached = self.cache.get(fn)
        if not cached or cached[0] != key:
            uscan = read_uscan(scan_dir)
            cached = (key, marked_engines(scan_dir, uscan=uscan, recorded={}),
                      uscan.get("status") == "aborted")
            self.cache[fn] = cached
        return cached[1:]

    def scan(self, scan_dir):
        marked, aborted = self.uscan_info(scan_dir)
        return {
            "scan_dir": scan_dir,
            "name": scan_name(scan_dir),
            "aborted": aborted,
            "engines": scan_status(scan_dir, marked=marked),
        }

    def scans(self, limit=50, extra=(), unmarked=False):
        """
        [{"scan_dir", "name", "aborted", "engines": scan_status()}],
        latest first
        extra: more scan directories, first if not in scan_root
        unmarked: also those without any stitch
        """
        dirs = [d for _mtime, d in self.scan_dirs()]
        known = {os.path.realpath(d) for d in dirs}
        dirs = [
            d for d in extra
            if os.path.realpath(d) not in known and os.path.isdir(d)
        ] + dirs
        ret = []
        for d in dirs:
            scan = self.scan(d)
            if scan["engines"] or unmarked:
                ret.append(scan)
                if len(ret) >= limit:
                    break
        return ret


"""
Launching
"""


def needs_processing(scan_dir):
    """HDR, stacking etc wasn't done (ex: post-processing was off)"""
    return (os.path.exists(os.path.join(scan_dir, "uscan.json"))
            and not os.path.exists(os.path.join(scan_dir, "processing.json")))


def process_scan(scan_dir, log=print, nthreads=None):
    """
    Post-process a scan with the options it was taken with, without
    stitching it. Returns the scan directory: may have been renamed (QR code)
    """
    from uscope.imagep.pipeline import process_dir
    ippj = {"write_html_viewer": False}
    ippj.update(scan_ippj(read_uscan(scan_dir)))
    ippj.update(fiji_stitch=False, xystitch=None)
    log(f"Stitch: processing {scan_dir}")
    return process_dir(scan_dir, nthreads=nthreads, configj=ippj)


def check(scan_dir, names, busy=None):
    """
    Which of these engines can be launched on a scan?
    busy: active() if already known
    Returns ([engine name], [(engine name, why not)])
    """
    ok = []
    refused = []
    out_dirs = set()
    if busy is None:
        busy = active(scan_dir)
    # Not twice
    for name in OrderedDict.fromkeys(names):
        engine = get_engine(name)
        out_dir = engine.output_dir(scan_dir)
        if busy:
            why = "a stitch of this scan is running or queued"
        elif out_dir and out_dir in out_dirs:
            why = "another one of these also writes " + out_dir
        else:
            why = engine.can_stitch(scan_dir) or engine.unavailable()
        if why:
            refused.append((name, why))
        else:
            ok.append(name)
            out_dirs.add(out_dir)
    return ok, refused


def outputs(scan_dir, names):
    """Existing results that launching these engines replaces"""
    ret = []
    for name in names:
        out_dir = ENGINES[name].output_dir(scan_dir)
        if out_dir and os.path.isdir(out_dir) and out_dir not in ret:
            ret.append(out_dir)
    return ret


def run(engine,
        image_dir,
        scan_dir,
        name=None,
        lazy=True,
        log=print,
        job=None,
        **kwargs):
    """
    Stitch or submit now in this process and record the result in the scan
    directory. Returns the output (None if remote). Raises on failure
    image_dir: None to find the final images of the scan
    job: queue file it came from
    """
    scan_dir = os.path.abspath(scan_dir)
    if engine.local and lazy:
        receipt = engine.receipt_status(scan_dir)
        if receipt and receipt["state"] == "done" and receipt["output"]:
            log(f"{engine.title}: lazy skip, already have {receipt['output']}")
            # Unless it is known already: status() then uses the receipt
            record(scan_dir,
                   engine.name,
                   "requested",
                   only=lambda entry: entry.get("state") in ACTIVE_STATES)
            return receipt["output"]
    started = now()
    record(scan_dir, engine.name, "running", started=started, job=job)
    try:
        if image_dir is None:
            image_dir = fiji_stitch.find_image_dir(scan_dir)
        output = engine.start(image_dir,
                              scan_dir,
                              name or scan_name(scan_dir),
                              lazy=lazy,
                              log=log,
                              **kwargs)
    except BaseException as e:
        record(scan_dir,
               engine.name,
               "failed",
               started=started,
               ended=now(),
               error=str(e) or type(e).__name__)
        raise
    record(scan_dir,
           engine.name,
           "done" if engine.local else "submitted",
           started=started,
           ended=now(),
           output=output)
    return output


def mark_pending(scan_dir, names):
    """This process is going to launch them"""
    for name in names:
        record(scan_dir, name, "pending")


def clear_pending(scan_dir, error=None):
    """
    Nothing is going to launch what is still pending in this process
    error: why, else it wasn't necessary
    """
    pid = os.getpid()

    def ours(entry):
        return entry.get("state") == "pending" and entry.get("pid") == pid

    for name, entry in read_record(scan_dir).items():
        if name in ENGINES and ours(entry):
            record(scan_dir,
                   name,
                   "failed" if error else "requested",
                   only=ours,
                   ended=now() if error else None,
                   error=error)


# In every process that uses engines (Argus, queue, process_scan.py), so after
# everything plugins need is defined
load_plugin_engines(config.get_bc().script_dirs())
