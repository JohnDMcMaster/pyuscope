"""
Stitch a scan with xystitch (https://github.com/JohnDMcMaster/xystitch)

Local: run xy-job on this machine (needs xystitch + hugin / enblend)
Remote: send the scan to an xystitch job server (xy-server) on the LAN with
the xystitch-client package (only needs httpx)

Either way <scan>/xystitch/ ends up looking like an xystitch job directory:
  out/          out.jpg (or tiles/), out.pto, xysolve.json, preview.jpg
  log/          stitch.log
  status.json   state (done / rejected / failed), stage, solver summary
A local stitch also has job.json and in/ (links to the images)

xy-job resolution order: explicit argument, PYUSCOPE_XY_JOB environment
variable, bc config xystitch.job_cli, PATH

Remote server: bc config xystitch.remote_url / remote_token, else what
xy-remote uses ($XYREMOTE_URL / $XYREMOTE_TOKEN, ~/.xyremote.json as written
by `xy-remote login`)

A remote job is recorded in <scan>/xystitch_remote.json (same receipt as
xy-remote stitch) and in <data dir>/xystitch_jobs.json so Argus can find the
scan of a job to download its results into
"""

from uscope.util import readj, utcnow
import codecs
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

ENV_XY_JOB = "PYUSCOPE_XY_JOB"
# Relative to the scan directory
OUT_DIR = "xystitch"
RECEIPT_FN = "xystitch_remote.json"
REGISTRY_FN = "xystitch_jobs.json"
STATUS_FN = "status.json"
# In OUT_DIR, while it is stitched
SCRATCH_DIRS = ("work", "tmp")

MODES = ("local", "remote")
FINAL_STATES = ("done", "rejected", "failed", "cancelled")

# What xystitch uses from a scan directory (see xystitch_client.scan_files)
TILE_RE = re.compile(r"[cxry]\d+_[cxry]\d+\.(jpg|jpeg|png|tif|tiff)",
                     re.IGNORECASE)
JSON_NAMES = ("uscan.json", "scan.json", "out.json")


class XystitchError(Exception):
    pass


def _bc():
    try:
        from uscope import config
        return config.get_bc()
    except Exception:
        return None


def write_json(fn, j):
    """Atomic: a reader (ex: Argus) never sees a partial file"""
    tmp = "%s.tmp%u" % (fn, os.getpid())
    with open(tmp, "w") as f:
        json.dump(j, f, indent=4, sort_keys=True)
        f.write("\n")
    os.replace(tmp, fn)


def read_json(fn, default=None):
    try:
        ret = readj(fn)
    except (OSError, ValueError):
        return default
    return ret if isinstance(ret, dict) else default


def describe(job):
    """One line on where a job is at (server job or local status.json)"""
    state = job.get("state") or "unknown"
    ret = state
    if state == "queued" and job.get("queue_position"):
        ret += " (position %u)" % job["queue_position"]
    elif state == "running":
        ret += ": %s" % (job.get("stage") or "starting", )
        progress = job.get("progress")
        if job.get("stage") == "render" and progress:
            ret += " %u / %u supertiles" % (progress["supertiles_done"],
                                            progress["supertiles"])
    elif state == "rejected":
        ret += ": " + "; ".join(job.get("reasons") or ["see log"])
    elif state == "failed":
        ret += ": %s" % (job.get("error") or "see log", )
    elif state == "cancelled" and job.get("error"):
        ret += ": %s" % (job["error"], )
    return ret


def find_uscan_json(directory):
    """
    Processed images (hdr/, stack/, ff1/, ...) are nested below the scan
    Returns None if there is none
    """
    d = os.path.realpath(directory)
    while True:
        fn = os.path.join(d, "uscan.json")
        if os.path.exists(fn):
            return fn
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def scan_inputs(image_dir):
    """
    [(name, file name)] to stitch: the tiles in image_dir and the scan
    metadata, from a parent directory if the images were processed
    """
    ret = []
    for name in sorted(os.listdir(image_dir)):
        fn = os.path.join(image_dir, name)
        if (TILE_RE.fullmatch(name)
                or name in JSON_NAMES) and os.path.isfile(fn):
            ret.append((name, fn))
    if not any(TILE_RE.fullmatch(name) for name, _fn in ret):
        raise XystitchError(
            "no tile images (named like c000_r000.jpg) in %s" % image_dir)
    if not any(name in JSON_NAMES for name, _fn in ret):
        uscan = find_uscan_json(image_dir)
        if uscan:
            ret.append(("uscan.json", uscan))
    return ret


def job_options(options=None):
    """xy-job options: bc config xystitch.options unless given"""
    if options is not None:
        return dict(options)
    bc = _bc()
    return dict(bc.xystitch_options()) if bc else {}


"""
Local
"""


def find_xy_job(path=None, use_config=True):
    """
    Return the xy-job executable or None if not found
    An explicitly configured path that doesn't resolve is an error
    """
    bc = _bc() if use_config else None
    for configured, source in (
        (path, "argument"),
        (os.getenv(ENV_XY_JOB), ENV_XY_JOB),
        (bc and bc.xystitch_job_cli(), "config xystitch.job_cli"),
    ):
        if not configured:
            continue
        ret = shutil.which(os.path.expanduser(configured))
        if not ret:
            raise ValueError(f"xy-job not found at {configured} ({source})")
        return ret
    return shutil.which("xy-job")


def local_status(scan_dir):
    """status.json of <scan>/xystitch/, None if there is none"""
    return read_json(os.path.join(scan_dir, OUT_DIR, STATUS_FN))


def is_local_job(scan_dir):
    """Is <scan>/xystitch/ from stitch_local(), not download_remote()?"""
    return os.path.exists(os.path.join(scan_dir, OUT_DIR, "job.json"))


def init_job(job_dir, inputs, name, options):
    """
    Same as xy-job init, but only with the files xystitch should see
    (xy-job init takes every image in the directory)
    """
    in_dir = os.path.join(job_dir, "in")
    os.makedirs(in_dir)
    for n, fn in inputs:
        os.symlink(os.path.realpath(fn), os.path.join(in_dir, n))
    write_json(
        os.path.join(job_dir, "job.json"), {
            "version": 1,
            "name": name,
            "created": utcnow().isoformat(),
            "options": options,
        })


def clear_out_dir(job_dir):
    """Remove a previous stitch, but nothing that isn't one"""
    if not os.path.exists(job_dir):
        return
    if not any(
            os.path.exists(os.path.join(job_dir, n))
            for n in ("job.json", STATUS_FN)):
        raise XystitchError(f"{job_dir} exists and is not an xystitch job")
    shutil.rmtree(job_dir)


def exit_error(rc, what="xy-job"):
    """Why a process that didn't tell itself exited"""
    if rc < 0:
        ret = f"{what} was killed (signal {-rc})"
        if -rc == signal.SIGKILL:
            # The kernel, earlyoom, systemd-oomd
            ret += ", probably out of memory"
        return ret
    return f"{what} exited with status {rc}"


@contextlib.contextmanager
def stop_with_us(popen):
    """
    Don't leave popen running if we are interrupted or terminated: it would
    keep writing to a scan that a new stitch may be started on
    """

    def stop():
        if popen.poll() is None:
            # xy-job stops its children and cleans up
            popen.terminate()
            try:
                popen.wait(timeout=20)
            except subprocess.TimeoutExpired:
                popen.kill()
                popen.wait()

    def terminated(signum, _frame):
        stop()
        # As if there was no handler: a queued job stays queued
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    old = None
    try:
        # Only allowed in the main thread
        if (threading.current_thread() is threading.main_thread()
                and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL):
            old = signal.signal(signal.SIGTERM, terminated)
        yield
    finally:
        stop()
        if old is not None:
            signal.signal(signal.SIGTERM, old)


class LiveStitchLog:
    """Mirror xy-job's output without disabling its file-based render progress."""

    def __init__(self, job_dir):
        self.path = os.path.join(job_dir, "log", "stitch.log")
        self.offset = 0
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def flush(self, final=False):
        try:
            f = open(self.path, "rb")
        except FileNotFoundError:
            # xy-job hasn't redirected its output yet.
            return
        with f:
            f.seek(self.offset)
            while chunk := f.read(65536):
                print(self.decoder.decode(chunk), end="", flush=True)
            self.offset = f.tell()
        if final:
            print(self.decoder.decode(b"", final=True), end="", flush=True)


def stitch_local(image_dir,
                 scan_dir=None,
                 name=None,
                 xy_job=None,
                 options=None,
                 lazy=True,
                 log=print,
                 poll=2.0,
                 verbose=False):
    """
    Stitch image_dir with xy-job into <scan_dir>/xystitch/
    Returns the final status.json. Raises XystitchError unless done
    """
    scan_dir = scan_dir or image_dir
    job_dir = os.path.join(scan_dir, OUT_DIR)
    status = local_status(scan_dir)
    if lazy and status and status.get("state") == "done":
        log(f"xystitch: lazy skip, already stitched in {job_dir}")
        return status
    xy_job = find_xy_job(xy_job)
    if not xy_job:
        raise XystitchError(
            f"xy-job not found. Install xystitch or set {ENV_XY_JOB} / bc config xystitch.job_cli"
        )
    inputs = scan_inputs(image_dir)
    clear_out_dir(job_dir)
    init_job(job_dir,
             inputs,
             name=name or os.path.basename(os.path.abspath(scan_dir)),
             options=job_options(options))
    if not any(n in JSON_NAMES for n, _fn in inputs):
        log("xystitch: WARNING: no uscan.json, stitching without stage positions"
            )

    log(f"xystitch: stitching {image_dir} (log: {job_dir}/log/stitch.log)")
    output = LiveStitchLog(job_dir) if verbose else None
    popen = subprocess.Popen([xy_job, "run", job_dir])
    last = None
    with stop_with_us(popen):
        while True:
            rc = popen.poll()
            if output:
                output.flush(final=rc is not None)
            status = local_status(scan_dir) or {}
            if status and describe(status) != last:
                last = describe(status)
                log("xystitch: " + last)
            if rc is not None:
                break
            time.sleep(min(poll, 0.25) if output else poll)
    # Left if it was killed, can be many GB
    for name in SCRATCH_DIRS:
        shutil.rmtree(os.path.join(job_dir, name), ignore_errors=True)
    state = status.get("state")
    if state == "done" and rc == 0:
        log(f"xystitch: wrote {job_dir}/out")
        return status
    if state not in FINAL_STATES:
        status = dict(status,
                      state="failed",
                      error=exit_error(rc))
    raise XystitchError("xystitch: %s. See %s/log/stitch.log" %
                        (describe(status), job_dir))


"""
Remote
"""


def have_client():
    try:
        import xystitch_client  # noqa: F401
    except ImportError:
        return False
    return True


def remote_config():
    """{"url", "token", "source"} of the stitch server or None"""
    bc = _bc()
    if bc and bc.xystitch_remote_url():
        return {
            "url": bc.xystitch_remote_url(),
            "token": bc.xystitch_remote_token(),
            "source": "~/.pyuscope xystitch",
        }
    fn = os.path.expanduser(
        os.getenv("XYREMOTE_CONFIG") or "~/.xyremote.json")
    configj = read_json(fn, {})
    url = os.getenv("XYREMOTE_URL") or configj.get("url")
    if not url:
        return None
    return {
        "url": url,
        "token": os.getenv("XYREMOTE_TOKEN") or configj.get("token"),
        "source": "xy-remote (%s)" % fn,
    }


def remote_configured():
    """A server is configured (the client may still be missing)"""
    cfg = remote_config()
    return bool(cfg and cfg["url"] and cfg["token"])


def remote_unavailable_reason():
    """None if remote stitching can be used, else why not"""
    cfg = remote_config()
    if not cfg:
        return "no server configured"
    if not cfg["token"]:
        return f"no token for {cfg['url']} (see {cfg['source']})"
    if not have_client():
        return "xystitch-client not installed (uv pip install xystitch/client)"
    return None


def get_client(timeout=60.0):
    reason = remote_unavailable_reason()
    if reason:
        raise XystitchError("xystitch remote: " + reason)
    from xystitch_client import Client
    cfg = remote_config()
    return Client(cfg["url"], token=cfg["token"], timeout=timeout)


def registry_fn(data_dir=None):
    if data_dir is None:
        data_dir = _bc().get_data_dir()
    return os.path.join(data_dir, REGISTRY_FN)


def registry_read(data_dir=None):
    """{job id: {"url", "dir", "name", "submitted"}}"""
    return read_json(registry_fn(data_dir), {}).get("jobs", {})


def registry_add(job, url, scan_dir, data_dir=None):
    fn = registry_fn(data_dir)
    j = read_json(fn, {})
    j.setdefault("jobs", {})[job["id"]] = {
        "url": url,
        "dir": os.path.abspath(scan_dir),
        "name": job["name"],
        "submitted": utcnow().isoformat(),
    }
    write_json(fn, j)


def receipt_read(scan_dir):
    return read_json(os.path.join(scan_dir, RECEIPT_FN), {})


def receipt_update(scan_dir, **kwargs):
    fn = os.path.join(scan_dir, RECEIPT_FN)
    receipt = read_json(fn, {})
    receipt.update(kwargs)
    write_json(fn, receipt)
    return receipt


def submit_remote(image_dir,
                  scan_dir=None,
                  name=None,
                  options=None,
                  client=None,
                  lazy=True,
                  log=print,
                  data_dir=None):
    """
    Upload image_dir to the stitch server and queue it. Returns the job
    Doesn't wait: Argus (xystitch tab) downloads the results when done
    lazy: a scan already sent is not sent again, an interrupted upload
    continues
    """
    from xystitch_client import RemoteError

    scan_dir = scan_dir or image_dir
    close = client is None
    if client is None:
        client = get_client()
    try:
        inputs = scan_inputs(image_dir)
        name = name or os.path.basename(os.path.abspath(scan_dir))
        job = None
        receipt = receipt_read(scan_dir)
        if lazy and receipt.get("url") == client.url and receipt.get("job"):
            try:
                job = client.job(receipt["job"])
            except RemoteError as e:
                if e.status != 404:
                    raise
                log(f"xystitch remote: previous job {receipt['job']} is gone, sending again"
                    )
            if job and job["state"] != "uploading":
                log(f"xystitch remote: lazy skip, already sent as job {job['id']} ({describe(job)})"
                    )
                return job
        if job is None:
            job = client.create_job(name, job_options(options))
            # Fresh receipt: a previous job's results don't belong to this one
            write_json(
                os.path.join(scan_dir, RECEIPT_FN), {
                    "type": "xystitch_remote",
                    "url": client.url,
                    "job": job["id"],
                    "name": name,
                    "state": job["state"],
                    "time_start": utcnow().isoformat(),
                })
        # Before anything is uploaded: Argus can show it right away
        registry_add(job, client.url, scan_dir, data_dir=data_dir)

        have = {f["name"]: f["size"] for f in client.files(job["id"])}
        todo = [(n, fn) for n, fn in inputs
                if have.get(n) != os.path.getsize(fn)]
        log(f"xystitch remote: job {job['id']}: uploading {len(todo)} files to {client.url}"
            )
        for i, (n, fn) in enumerate(todo):
            if i % 50 == 0 or i == len(todo) - 1:
                log(f"xystitch remote: uploading {i + 1} / {len(todo)}: {n}")
            client.upload(job["id"], fn, n)
        job = client.submit(job["id"])
        receipt_update(scan_dir,
                       state=job["state"],
                       time_uploaded=utcnow().isoformat())
        log(f"xystitch remote: job {job['id']}: {describe(job)}")
        return job
    finally:
        if close:
            client.close()


def results_downloaded(scan_dir, job_id):
    receipt = receipt_read(scan_dir)
    return receipt.get("job") == job_id and bool(receipt.get("results"))


def download_remote(client, job, scan_dir, log=print):
    """
    Fetch a finished job into <scan_dir>/xystitch/: results (not tiles/,
    the stitched image is usually there), the log and status.json
    Returns the out/ directory
    """
    job_dir = os.path.join(scan_dir, OUT_DIR)
    clear_out_dir(job_dir)
    out_dir = os.path.join(job_dir, "out")
    os.makedirs(out_dir)
    log_dir = os.path.join(job_dir, "log")
    os.makedirs(log_dir)
    fns = client.download_results(job["id"], out_dir, which="default")
    with open(os.path.join(log_dir, "stitch.log"), "w") as f:
        offset = 0
        while True:
            text, next_offset = client.log(job["id"], offset)
            f.write(text)
            if next_offset == offset:
                break
            offset = next_offset
    write_json(os.path.join(job_dir, STATUS_FN), job)
    # Ex: an older job of the scan fetched by hand: its results are there now
    receipt_update(scan_dir,
                   url=client.url,
                   job=job["id"],
                   name=job["name"],
                   state=job["state"],
                   time_end=job.get("finished"),
                   results="default",
                   out=out_dir)
    log(f"xystitch remote: job {job['id']}: {len(fns)} results in {out_dir}")
    return out_dir
