"""
REST API (/api/v1) and the event websocket (/api/v1/events)

Errors are JSON {"detail": "..."} with an HTTP error code:
400 bad request, 404 not found, 409 conflicts with what the microscope is
doing (ex: moving during a scan), 500 internal error
Blocking hardware calls are plain def routes: FastAPI runs them in a thread pool

Commands that change the microscope are admitted by uscope.operations and
shared with the legacy routes (legacy.py): see "Commands" below
STOP and status never wait for or check admission
"""

from uscope.microscope import MicroscopeStop
from uscope.operations import ALL, IMAGER, MOTION, OBJECTIVE, XY3P, OperationBusy
from uscope.planner.xy3p import CORNER_NAMES, check_corners
from uscope.snapshot import SNAPSHOT_EXTENSIONS
from uscope.web import scan as web_scan
from uscope.web.events import json_safe
from uscope import version

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from typing import Any, Dict, Optional
from collections import OrderedDict
from io import BytesIO
import asyncio
import anyio
import json
import math
import os
import threading

from PIL import Image

router = APIRouter()

THUMBNAIL_MAX = 1024


class WebContext:
    """
    What the routes share, at app.state.web
    """

    def __init__(self,
                 session,
                 hub,
                 jogger,
                 scans,
                 video,
                 die_setup,
                 operations=None):
        self.session = session
        self.hub = hub
        self.jogger = jogger
        self.scans = scans
        self.video = video
        self.die_setup = die_setup
        # uscope.operations.Operations
        self.operations = operations
        # (path, mtime, size) => JPEG bytes
        self.thumbnails = OrderedDict()
        self.thumbnails_lock = threading.Lock()


def get_ctx(request):
    return request.app.state.web


def bad_request(e):
    return HTTPException(status_code=400, detail=str(e))


def not_found(e):
    return HTTPException(status_code=404, detail=str(e))


def conflict(e):
    return HTTPException(status_code=409, detail=str(e))


"""
Commands: shared by the API and legacy routes
Raise ValueError (bad input), OperationBusy (conflict) or MicroscopeStop

What each holds (uscope.operations resources):
    scan starting (corner autofocus): everything
    scan running: everything (imager property writes affect live captures)
    die setup: everything, until its cleanup is done
    jog, autofocus: motion (+ imager for autofocus)
Short commands hold a shared reservation while they run (incl. a blocking
move): they refuse each other only through the long operations above
"""

# Scan state => resources, see scan_source()
SCAN_STARTING = ALL
SCAN_RUNNING = ALL


def scan_source(scans):
    """
    Admission source for scans: web scans after start_xy3p() returns and
    scans started elsewhere on the session (ex: a script's)
    Cheap and non blocking (see Operations.add_source())
    """

    def source():
        # Plain attribute reads: no ScanTracker lock under the registry lock
        dead = scans.session.motion_thread.dead
        if dead is not None:
            return (str(dead), ALL)
        if scans.starting:
            return ("A scan is starting", SCAN_STARTING)
        if scans.session.is_planner_running():
            return ("A scan is running", SCAN_RUNNING)
        return None

    return source


def reserve_shared(ctx, kind, reason, resources):
    """
    Short command: refused only by conflicting long operations
    """
    return ctx.operations.reserve(kind, reason, resources, shared=True)


def check_axes(session, pos):
    axes = session.motion.axes()
    for axis, val in pos.items():
        if axis not in axes:
            raise ValueError(f"No axis {axis}")
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"axis {axis}: bad value")


def cmd_move(ctx, pos, relative=False, block=False):
    """
    pos: {axis: float}. Absolute or relative, checked against the soft limits
    Returns the target position
    """
    session = ctx.session
    if not pos:
        raise ValueError("No axes given")
    check_axes(session, pos)
    op = reserve_shared(ctx, "move", "Moving", [MOTION])
    try:
        mt = session.motion_thread
        if mt.dead is not None:
            raise OperationBusy(str(mt.dead))
        if relative:
            cur = mt.get_pos_cache()
            target = {axis: cur[axis] + delta for axis, delta in pos.items()}
        else:
            target = dict(pos)
        session.motion.check_valid_position(target)
        move = mt.move_relative if relative else mt.move_absolute
        # Nonblocking moves own motion through completion or queue discard.
        move(pos, block=block, callback=lambda *_: op.release())
    except BaseException:
        op.release()
        raise
    if block:
        op.release()
    return target


def cmd_set_objective(ctx, name):
    session = ctx.session
    if name not in session.microscope.get_objectives().names():
        raise ValueError(f"Unknown objective {name}")
    with reserve_shared(ctx, "objective", "Changing objective", [OBJECTIVE]):
        session.set_active_objective(name)


def check_imager_properties(ip, values):
    """
    All or nothing: raises ValueError before anything is written
    Returns {name: value coerced to the property type}
    """
    ret = {}
    for name, val in values.items():
        if name not in ip.disp2prop:
            raise ValueError(f"Unknown imager property {name}")
        prop = ip.get_property_config(name)
        if prop["ro"]:
            raise ValueError(f"Imager property {name} is read only")
        val = ip.coerce_disp_value(prop, val)
        if prop["type"] == "int" and not prop["min"] <= val <= prop["max"]:
            raise ValueError(
                f"Imager property {name}: {val} not in range {prop['min']} to {prop['max']}"
            )
        ret[name] = val
    return ret


def cmd_set_imager_properties(ctx, values):
    """
    By display name, ex: {"exposure": 1000}
    """
    ip = ctx.session.imager_properties
    values = check_imager_properties(ip, values)
    with reserve_shared(ctx, "imager_properties",
                        "Setting imager properties", [IMAGER]):
        ip.set_disp_properties(values)


def cmd_set_imager_raw_properties(ctx, values):
    """
    By imager (camera) property name: the legacy API's names
    """
    with reserve_shared(ctx, "imager_properties",
                        "Setting imager properties", [IMAGER]):
        ctx.session.microscope.imager_ts().set_properties(values)


def cmd_snapshot(ctx, name, extension=None, scalebar=False):
    """
    Returns the CapturedImage once saved
    """
    # Metadata uses the objective
    with reserve_shared(ctx, "snapshot", "Taking a snapshot",
                        [IMAGER, OBJECTIVE]):
        return ctx.session.take_snapshot(user=name,
                                         extension=extension,
                                         add_scalebar=scalebar)


def cmd_get_image(ctx, mode="processed", wait_imaging_ok=True):
    """
    Capture without saving: the legacy API's image
    Returns the CapturedImage
    """
    session = ctx.session
    with reserve_shared(ctx, "image", "Capturing an image", [IMAGER]):
        if wait_imaging_ok:
            session.microscope.kinematics.wait_imaging_ok()
        return session.microscope.imager_ts().get_by_mode(mode=mode)


def cmd_subsystem_function(ctx, subsystem, function, kwargs):
    """
    Subsystem / instrument function (ex: an illuminator)
    kwargs: strings, converted to the declared types
    """
    subsystem_ = ctx.session.microscope.subsystems.get(subsystem)
    if subsystem_ is None:
        raise ValueError(f"No subsystem {subsystem}")
    params = subsystem_.functions().get(function)
    if params is None:
        raise ValueError(f"No function {subsystem}.{function}")
    for k in kwargs:
        if k not in params:
            raise ValueError(f"{subsystem}.{function}: no parameter {k}")
    kwargs = subsystem_.function_parse_serialized(function, dict(kwargs))
    # Instruments are typically lighting: affects captures
    with reserve_shared(ctx, "subsystem", f"Running {subsystem}.{function}",
                        [IMAGER]):
        subsystem_.function_ts(function, kwargs)


def cmd_autofocus(ctx, block=True):
    """
    Exclusive: no jog, scan etc meanwhile
    Not blocking: runs in a thread that keeps the reservation until done
    """
    session = ctx.session
    op = ctx.operations.reserve("autofocus", "Autofocusing",
                                [MOTION, IMAGER, OBJECTIVE])

    def run():
        try:
            session.image_processing_thread.auto_focus(
                objective_config=session.objective_config(), block=True)
        finally:
            op.release()

    if block:
        run()
        return

    def run_background():
        try:
            run()
        except MicroscopeStop:
            pass
        except Exception as e:
            session.log(f"WARNING: autofocus failed: {e}")

    try:
        threading.Thread(target=run_background,
                         name="web-autofocus",
                         daemon=True).start()
    except Exception:
        op.release()
        raise


def cmd_xy3p_edit(ctx):
    """
    Reservation to hold while changing the XY3P corners
    """
    return reserve_shared(ctx, "xy3p", "Setting XY3P corners", [XY3P])


def cmd_start_scan(ctx, name, autofocus=False, quick_pano=False):
    """
    Start an XY3P scan in the background
    Raises ValueError, OperationBusy (incl. web_scan.ScanBusy)
    """
    # Held until start_xy3p() returns, then scan_source() covers it
    with ctx.operations.reserve("scan", "A scan is starting", SCAN_STARTING):
        try:
            ctx.scans.start_xy3p(name=name,
                                 autofocus=autofocus,
                                 quick_pano=quick_pano)
        except web_scan.ScanBusy as e:
            raise OperationBusy(str(e))


"""
State
"""


def motion_limits(session):
    soft_limits = session.motion.get_soft_limits()
    return {
        "axes": sorted(session.motion.axes()),
        "mins": dict(soft_limits["mins"]),
        "maxs": dict(soft_limits["maxs"]),
        # Where stage coordinates start. "ll": image up = +y, right = +x
        "origin": session.microscope.usc.motion.origin(),
    }


def imager_properties(session):
    """
    Schema + current values
    """
    ip = session.imager_properties
    schema = []
    for group_name, prop in ip.properties():
        entry = {
            "name": prop["disp_name"],
            "group": group_name,
            "type": prop["type"],
            "default": prop["default"],
            "ro": prop["ro"],
        }
        if prop["type"] == "int":
            entry["min"] = prop["min"]
            entry["max"] = prop["max"]
        schema.append(entry)
    return {
        "schema": schema,
        "values": ip.get_disp_properties_ts(),
        "exposure": ip.get_exposure_disp_property(),
        "auto_exposure": ip.get_auto_exposure_disp_property(),
    }


def objective_state(session):
    return {
        "name": session.get_active_objective(),
        "config": dict(session.objective_config()),
        "names": list(session.microscope.get_objectives().names()),
    }


@router.get("/state")
def get_state(request: Request):
    """
    Everything a client needs to draw its UI. Changes then come over /events
    """
    ctx = get_ctx(request)
    session = ctx.session
    return json_safe({
        "version": version.get_meta(),
        "microscope": {
            "model": session.microscope.model(),
            "serial": session.microscope.serial(),
        },
        "position": ctx.hub.position(),
        "limits": motion_limits(session),
        "objective": objective_state(session),
        "imager": imager_properties(session),
        "status": ctx.hub.status(),
        "scan": ctx.scans.status(),
        "xy3p": xy3p_state(session),
        "die_setup": die_setup_state(ctx),
        "snapshot": {
            "formats": [ext[1:] for ext in SNAPSHOT_EXTENSIONS],
            "default_format": session.image_save_extension()[1:],
        },
        "jog": {
            "period": ctx.jogger.PERIOD,
            "deadman_timeout": ctx.jogger.DEADMAN_TIMEOUT,
        },
        "video": ctx.video.settings(),
    })


@router.get("/status")
def get_status(request: Request):
    return json_safe(get_ctx(request).hub.status())


@router.get("/log")
def get_log(request: Request):
    """
    Recent log lines (the events websocket sends new ones)
    """
    return {"lines": get_ctx(request).hub.get_log_history()}


"""
Motion
"""


class MoveRequest(BaseModel):
    x: Optional[float] = None
    y: Optional[float] = None
    z: Optional[float] = None
    relative: bool = False
    # Return once the move is done
    wait: bool = False


@router.get("/motion/position")
def get_position(request: Request):
    return get_ctx(request).hub.position()


@router.get("/motion/limits")
def get_limits(request: Request):
    return json_safe(motion_limits(get_ctx(request).session))


@router.post("/motion/move")
def post_move(request: Request, move: MoveRequest):
    """
    Absolute or relative move. Targets outside the soft limits are rejected
    Returns the target position
    """
    ctx = get_ctx(request)
    pos = {}
    for axis in "xyz":
        val = getattr(move, axis)
        if val is not None:
            pos[axis] = val
    if not pos:
        raise bad_request("No axes given")
    try:
        target = cmd_move(ctx, pos, relative=move.relative, block=move.wait)
    except OperationBusy as e:
        raise conflict(e)
    except MicroscopeStop as e:
        raise conflict(f"Move stopped: {e}")
    except ValueError as e:
        # Incl. AxisExceeded
        raise bad_request(e)
    return {"target": target}


@router.post("/motion/stop")
def post_stop(request: Request):
    """
    Stop everything: motion, jog, scan, autofocus
    """
    ctx = get_ctx(request)
    ctx.session.log("Web: stop requested")
    ctx.session.microscope.stop()
    return {}


"""
Imager
"""


@router.get("/imager/properties")
def get_imager_properties(request: Request):
    return json_safe(imager_properties(get_ctx(request).session))


@router.patch("/imager/properties")
def patch_imager_properties(request: Request,
                            values: Dict[str, Any] = Body(...)):
    """
    Set properties by name, ex: {"exposure": 1000, "auto_exposure": false}
    Returns the new values
    """
    ctx = get_ctx(request)
    try:
        cmd_set_imager_properties(ctx, values)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    current = ctx.session.imager_properties.get_disp_properties_ts()
    return json_safe({name: current.get(name) for name in values.keys()})


"""
Objective
"""


class ObjectiveRequest(BaseModel):
    name: str


@router.get("/objective")
def get_objective(request: Request):
    return json_safe(objective_state(get_ctx(request).session))


@router.post("/objective")
def post_objective(request: Request, objective: ObjectiveRequest):
    ctx = get_ctx(request)
    try:
        cmd_set_objective(ctx, objective.name)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    return json_safe(objective_state(ctx.session))


"""
Snapshots
"""


class SnapshotRequest(BaseModel):
    name: str = "snapshot"
    # jpg or tif. Default: microscope config
    format: Optional[str] = None
    scalebar: bool = False


def snapshot_info(path, st=None):
    if st is None:
        st = os.stat(path)
    fn = os.path.basename(path)
    return {
        "id": fn,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "url": f"api/v1/snapshots/{fn}",
        "thumbnail_url": f"api/v1/snapshots/{fn}/thumbnail",
    }


def snapshot_path(session, snapshot_id):
    try:
        web_scan.check_entry_name(snapshot_id)
    except ValueError as e:
        raise bad_request(e)
    path = os.path.join(session.snapshot_dir(), snapshot_id)
    if not os.path.isfile(path):
        raise not_found(f"No snapshot {snapshot_id}")
    return path


@router.post("/snapshots", status_code=201)
def post_snapshot(request: Request, req: SnapshotRequest):
    """
    Capture a snapshot. Returns once it is saved
    """
    ctx = get_ctx(request)
    extension = None
    if req.format is not None:
        extension = "." + req.format.lower().lstrip(".")
        if extension not in SNAPSHOT_EXTENSIONS:
            raise bad_request(f"Unsupported format {req.format}")
    try:
        capim = cmd_snapshot(ctx,
                             req.name,
                             extension=extension,
                             scalebar=req.scalebar)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    except MicroscopeStop as e:
        raise conflict(f"Snapshot stopped: {e}")
    return snapshot_info(capim.meta["save_filename"])


@router.get("/snapshots")
def get_snapshots(request: Request, limit: int = Query(100, ge=1)):
    """
    Newest first
    """
    snapshot_dir = get_ctx(request).session.snapshot_dir()
    ret = []
    if os.path.isdir(snapshot_dir):
        for entry in os.scandir(snapshot_dir):
            if not entry.is_file() or os.path.splitext(
                    entry.name)[1].lower() not in web_scan.IMAGE_EXTENSIONS:
                continue
            ret.append(snapshot_info(entry.path, st=entry.stat()))
    ret.sort(key=lambda x: x["mtime"], reverse=True)
    return {"snapshots": ret[:limit]}


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(request: Request, snapshot_id: str):
    path = snapshot_path(get_ctx(request).session, snapshot_id)
    return FileResponse(path, filename=snapshot_id)


def make_thumbnail(path, size):
    with Image.open(path) as im:
        im.draft("RGB", (size, size))
        if im.mode in ("I;16", "I;16B", "I;16L", "I"):
            # 16 bit gray: keep the top 8 bits
            im = im.point(lambda v: v / 256.0, mode="F").convert("L")
        im = im.convert("RGB")
        im.thumbnail((size, size))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def cached_thumbnail(ctx, path, size, max_entries=256):
    key = (path, os.stat(path).st_mtime, size)
    with ctx.thumbnails_lock:
        ret = ctx.thumbnails.get(key)
        if ret is not None:
            ctx.thumbnails.move_to_end(key)
            return ret
    ret = make_thumbnail(path, size)
    with ctx.thumbnails_lock:
        ctx.thumbnails[key] = ret
        while len(ctx.thumbnails) > max_entries:
            ctx.thumbnails.popitem(last=False)
    return ret


@router.get("/snapshots/{snapshot_id}/thumbnail")
def get_snapshot_thumbnail(request: Request,
                           snapshot_id: str,
                           size: int = Query(256, ge=16, le=THUMBNAIL_MAX)):
    ctx = get_ctx(request)
    path = snapshot_path(ctx.session, snapshot_id)
    try:
        data = cached_thumbnail(ctx, path, size)
    except OSError as e:
        raise HTTPException(status_code=415,
                            detail=f"Can't make a thumbnail: {e}")
    return Response(content=data, media_type="image/jpeg")


"""
XY3P panorama
"""


class Position(BaseModel):
    x: float
    y: float
    z: Optional[float] = None

    def as_dict(self):
        return {k: v for k, v in self.model_dump().items() if v is not None}


def xy3p_state(session):
    """
    plan: scan size ({"cols", "rows", "images"}) once the corners are set
    plan_error: why it can't be planned
    """
    corners = session.xy3p.get_corners()
    complete = False
    plan = None
    plan_error = None
    try:
        check_corners(corners)
        complete = True
        plan = session.xy3p.plan()
    except ValueError as e:
        plan_error = str(e)
    return {
        "corners": corners,
        "complete": complete,
        "plan": plan,
        "plan_error": plan_error,
    }


def check_corner_name(corner):
    if corner not in CORNER_NAMES:
        raise not_found(f"No corner {corner}. Have: {', '.join(CORNER_NAMES)}")


@router.get("/scan/xy3p")
def get_xy3p(request: Request):
    return json_safe(xy3p_state(get_ctx(request).session))


@router.put("/scan/xy3p/corners")
def put_xy3p_corners(request: Request,
                     corners: Dict[str, Optional[Position]] = Body(...)):
    """
    Replace all corners, ex: {"ll": {"x": 1, "y": 2, "z": 0}, "ul": ..., "lr": ...}
    Corners left out or null are unset
    """
    ctx = get_ctx(request)
    session = ctx.session
    for corner in corners.keys():
        if corner not in CORNER_NAMES:
            raise bad_request(f"Bad corner {corner}")
    try:
        with cmd_xy3p_edit(ctx):
            session.xy3p.clear()
            for corner, pos in corners.items():
                if pos is not None:
                    session.xy3p.set_corner(corner, pos.as_dict())
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    return json_safe(xy3p_state(session))


@router.delete("/scan/xy3p/corners")
def delete_xy3p_corners(request: Request):
    ctx = get_ctx(request)
    try:
        with cmd_xy3p_edit(ctx):
            ctx.session.xy3p.clear()
    except OperationBusy as e:
        raise conflict(e)
    return json_safe(xy3p_state(ctx.session))


@router.put("/scan/xy3p/corners/{corner}")
def put_xy3p_corner(request: Request,
                    corner: str,
                    pos: Optional[Position] = Body(None)):
    """
    Set one corner. No body: the current stage position
    """
    check_corner_name(corner)
    ctx = get_ctx(request)
    session = ctx.session
    try:
        with cmd_xy3p_edit(ctx):
            session.xy3p.set_corner(corner,
                                    pos.as_dict() if pos is not None else None)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    return json_safe(xy3p_state(session))


@router.delete("/scan/xy3p/corners/{corner}")
def delete_xy3p_corner(request: Request, corner: str):
    check_corner_name(corner)
    ctx = get_ctx(request)
    try:
        with cmd_xy3p_edit(ctx):
            ctx.session.xy3p.clear_corner(corner)
    except OperationBusy as e:
        raise conflict(e)
    return json_safe(xy3p_state(ctx.session))


@router.post("/scan/xy3p/corners/{corner}/goto")
def post_xy3p_goto(request: Request, corner: str, wait: bool = False):
    check_corner_name(corner)
    ctx = get_ctx(request)
    target = ctx.session.xy3p.get_corners().get(corner)
    if target is None:
        raise conflict(f"XY3P corner {corner} not set")
    try:
        target = cmd_move(ctx, target, block=wait)
    except OperationBusy as e:
        raise conflict(e)
    except MicroscopeStop as e:
        raise conflict(f"Move stopped: {e}")
    except ValueError as e:
        raise bad_request(e)
    return {"target": target}


class ScanRequest(BaseModel):
    # Output directory: <date>_<name>
    name: str = "scan"
    # Autofocus each corner before scanning (updates the corners' z)
    autofocus: bool = False
    # Write summary/quick_pano.jpg when done
    quick_pano: bool = False


@router.post("/scan", status_code=202)
def post_scan(request: Request, req: ScanRequest):
    """
    Start an XY3P scan using the corners set with /scan/xy3p/corners
    Progress: GET /scan or "scan" events
    """
    ctx = get_ctx(request)
    try:
        cmd_start_scan(ctx,
                       req.name,
                       autofocus=req.autofocus,
                       quick_pano=req.quick_pano)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    return json_safe(ctx.scans.status())


@router.get("/scan")
def get_scan(request: Request):
    return json_safe(get_ctx(request).scans.status())


def check_scanning(ctx):
    if not ctx.scans.is_busy():
        raise conflict("No scan running")


@router.post("/scan/pause")
def post_scan_pause(request: Request):
    ctx = get_ctx(request)
    check_scanning(ctx)
    if ctx.scans.status()["state"] == "autofocusing":
        raise conflict("Can't pause corner autofocus, stop instead")
    ctx.scans.pause()
    return json_safe(ctx.scans.status())


@router.post("/scan/resume")
def post_scan_resume(request: Request):
    ctx = get_ctx(request)
    check_scanning(ctx)
    ctx.scans.resume()
    return json_safe(ctx.scans.status())


@router.post("/scan/stop")
def post_scan_stop(request: Request):
    ctx = get_ctx(request)
    check_scanning(ctx)
    ctx.session.log("Web: scan stop requested")
    ctx.scans.stop()
    return json_safe(ctx.scans.status())


def get_scan_path(ctx, scan_id):
    try:
        return web_scan.scan_path(ctx.session.scan_dir(), scan_id)
    except ValueError as e:
        raise bad_request(e)
    except FileNotFoundError as e:
        raise not_found(e)


@router.get("/scans")
def get_scans(request: Request, limit: int = Query(100, ge=1)):
    """
    Scan results on disk, newest first
    """
    ctx = get_ctx(request)
    return json_safe(
        {"scans": web_scan.list_scans(ctx.session.scan_dir(), limit=limit)})


# Before /scans/{scan_id}: would match "x.zip"
@router.get("/scans/{scan_id}.zip")
def get_scan_zip(request: Request, scan_id: str):
    ctx = get_ctx(request)
    path = get_scan_path(ctx, scan_id)
    return StreamingResponse(web_scan.iter_zip(path, scan_id),
                             media_type="application/zip",
                             headers={
                                 "Content-Disposition":
                                 f'attachment; filename="{scan_id}.zip"'
                             })


@router.get("/scans/{scan_id}")
def get_scan_result(request: Request, scan_id: str):
    ctx = get_ctx(request)
    get_scan_path(ctx, scan_id)
    return json_safe(web_scan.scan_info(ctx.session.scan_dir(), scan_id))


@router.get("/scans/{scan_id}/quick_pano")
def get_scan_quick_pano(request: Request, scan_id: str):
    ctx = get_ctx(request)
    path = os.path.join(get_scan_path(ctx, scan_id), web_scan.QUICK_PANO)
    if not os.path.exists(path):
        raise not_found(f"Scan {scan_id} has no quick pano")
    return FileResponse(path)


@router.post("/scans/{scan_id}/quick_pano")
def post_scan_quick_pano(request: Request, scan_id: str):
    """
    (Re)make the quick pano of a finished scan. Returns once written
    """
    ctx = get_ctx(request)
    path = get_scan_path(ctx, scan_id)
    try:
        ctx.scans.make_quick_pano(path)
    except web_scan.ScanBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return json_safe(web_scan.scan_info(ctx.session.scan_dir(), scan_id))


"""
Die setup: find a die's corners and set the XY3P corners
"""


def die_setup_state(ctx):
    return {
        **ctx.die_setup.status(),
        "inputs": ctx.die_setup.inputs(),
    }


class DieSetupRequest(BaseModel):
    # key => value, see GET /die_setup "inputs". Others: script defaults
    inputs: Dict[str, Any] = {}


@router.get("/die_setup")
def get_die_setup(request: Request):
    return json_safe(die_setup_state(get_ctx(request)))


@router.post("/die_setup", status_code=202)
def post_die_setup(request: Request, req: DieSetupRequest):
    """
    Start from a view of the die lower left corner: substrate in the lower
    left, die toward the upper right, roughly in focus
    Walks the die edges then sets the XY3P corners (last.corners) and exposure
    Then POST /scan. Progress: GET /die_setup or "die_setup" events
    """
    ctx = get_ctx(request)
    try:
        ctx.die_setup.start(req.inputs)
    except OperationBusy as e:
        raise conflict(e)
    except ValueError as e:
        raise bad_request(e)
    return json_safe(die_setup_state(ctx))


@router.post("/die_setup/stop")
def post_die_setup_stop(request: Request):
    ctx = get_ctx(request)
    if not ctx.die_setup.is_running():
        raise conflict("Die setup isn't running")
    ctx.session.log("Web: die setup stop requested")
    ctx.die_setup.stop()
    return json_safe(die_setup_state(ctx))


"""
Event websocket
"""


async def events_rx(ws, ctx, owner):
    """
    Client => server messages:
    {"type": "jog", "axes": {"x": 0.5, "y": -1}}: jog at a fraction of max
        velocity. Resend at least every jog.deadman_timeout sec (see /state)
        while jogging. Zero / missing axes stop
    {"type": "jog_stop"}
    {"type": "stop"}: stop everything (as POST /motion/stop)
    {"type": "ping"}: answered with {"type": "pong"}
    Errors (incl. malformed JSON) are answered with
    {"type": "error", "detail": "..."} and the connection stays open
    """
    loop = asyncio.get_running_loop()
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000))
        try:
            data = message.get("text")
            if data is None:
                data = (message.get("bytes") or b"").decode("utf-8")
            msg = json.loads(data)
        except ValueError as e:
            # Incl. UnicodeDecodeError
            await ws.send_json({
                "type": "error",
                "detail": f"malformed JSON: {e}"
            })
            continue
        if not isinstance(msg, dict):
            await ws.send_json({"type": "error", "detail": "expected object"})
            continue
        mtype = msg.get("type")
        try:
            if mtype == "jog":
                await loop.run_in_executor(None, ctx.jogger.jog, owner,
                                           msg.get("axes", {}))
            elif mtype == "jog_stop":
                ctx.jogger.release(owner)
            elif mtype == "stop":
                ctx.jogger.release(owner)
                ctx.session.log("Web: stop requested")
                # Own thread: never queued behind executor work (ex: a jog)
                threading.Thread(target=ctx.session.microscope.stop,
                                 name="web-stop",
                                 daemon=True).start()
            elif mtype == "ping":
                await ws.send_json({"type": "pong"})
            else:
                raise ValueError(f"Unknown message type {mtype!r}")
        except (ValueError, RuntimeError) as e:
            await ws.send_json({"type": "error", "detail": str(e)})


async def events_tx(ws, client):
    while True:
        msg = await client.get()
        if client.lagged:
            # Reconnecting gets a consistent state again
            await ws.close(code=1013, reason="client too slow")
            return
        await ws.send_json(msg)


@router.websocket("/events")
async def events(ws: WebSocket):
    """
    Server => client messages (JSON, "type" key):
    hello: {"state": GET /state, "log": recent log lines} on connect
    position: {"pos": {"x", "y", "z"}}
    status: {"status": system status, "busy": bool}
    properties: {"values": {name: value}} changed imager properties
    objective: {"name", "config"}
    xy3p: {"corners"}
    scan: {"scan": GET /scan}
    die_setup: {"die_setup": GET /die_setup without "inputs"}
    log: {"t", "msg"}
    jog: {"state": "stopped", "reason"} jog stopped by the server
    """
    ctx = ws.app.state.web
    await ws.accept()
    loop = asyncio.get_running_loop()
    client = ctx.hub.subscribe(loop)
    owner = client
    try:
        # Subscribed first: nothing is missed between the snapshot and the stream
        state = await loop.run_in_executor(None, get_state, ws)
        await ws.send_json({
            "type": "hello",
            "state": state,
            "log": ctx.hub.get_log_history(),
        })
        tasks = [
            asyncio.ensure_future(events_rx(ws, ctx, owner)),
            asyncio.ensure_future(events_tx(ws, client)),
        ]
        try:
            done, _pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            # Let them finish unwinding before the client is released
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        ctx.jogger.release(owner)
        ctx.hub.unsubscribe(client)
