"""
Front end independent XY3P (three corner) panorama setup
Used by Argus (XYPlanner3PWidget) and headless front ends (ex: web server)

Corners are stage positions with that corner of the scan area in the image
corner (ie field of view centers). The planner wants the scan area itself:
planner_corners() extends each by half a view
"""

from uscope.imager.camera_hold import camera_hold
from uscope.microscope import StopEvent, MicroscopeStop
from uscope.planner.planner import Planner
from uscope.planner.planner_util import microscope_to_planner_config

from collections import OrderedDict
import contextlib
import threading

CORNER_NAMES = ("ll", "ul", "lr")
# Order corners are autofocused in
AF_CORNER_NAMES = ("ul", "ll", "lr")


def view_wh(usc, x_view):
    """
    Field of view (x_view, y_view) in mm for the current crop
    """
    im_w_pix, im_h_pix = usc.imager.cropped_wh()
    y_view = 1.0 * x_view * im_h_pix / im_w_pix
    return x_view, y_view


def planner_corner(corner_name, pos, x_view, y_view, origin="ll"):
    """
    Field of view center pos => scan area corner
    Returns a new dict
    """
    assert origin == "ll", "fixme: support other origin"
    pos = dict(pos)
    if corner_name == "ll":
        pos["x"] -= x_view / 2
        pos["y"] -= y_view / 2
    elif corner_name == "ul":
        pos["x"] -= x_view / 2
        pos["y"] += y_view / 2
    elif corner_name == "lr":
        pos["x"] += x_view / 2
        pos["y"] -= y_view / 2
    else:
        raise ValueError(f"Bad corner {corner_name}")
    return pos


def planner_corners(usc, corners, x_view):
    """
    corners: corner name => field of view center {"x", "y"[, "z"]}
    Returns the points-xy3p corners
    """
    x_view, y_view = view_wh(usc, x_view)
    ret = OrderedDict()
    for corner_name in CORNER_NAMES:
        ret[corner_name] = planner_corner(corner_name,
                                          corners[corner_name],
                                          x_view,
                                          y_view,
                                          origin=usc.motion.origin())
    return ret


def check_corners(corners):
    """
    Raise ValueError unless all corners are set
    z is optional but the planner wants all or none
    """
    if not corners:
        raise ValueError("XY3P corners not set")
    for corner_name in CORNER_NAMES:
        pos = corners.get(corner_name)
        if not pos:
            raise ValueError(f"XY3P corner {corner_name} not set")
        for axis in "xy":
            if pos.get(axis) is None:
                raise ValueError(f"XY3P corner {corner_name} missing {axis}")
    if len(set("z" in corners[name] for name in CORNER_NAMES)) != 1:
        raise ValueError("XY3P corners: z must be set on all or none")


def make_pconfig(microscope,
                 objective,
                 corners,
                 update_pconfig=None,
                 app=None):
    """
    Planner config for an XY3P scan
    corners: field of view centers (see planner_corners())
    update_pconfig(pconfig): front end additions (ex: imager settings)
    app: ignored app specific metadata name
    """
    pconfig = microscope_to_planner_config(microscope=microscope,
                                           objective=objective,
                                           corners=planner_corners(
                                               microscope.usc, corners,
                                               objective["x_view"]))
    if update_pconfig:
        update_pconfig(pconfig)
    if app:
        pconfig["app"] = {
            "app": app,
            "objective": objective,
            "microscope": microscope.name,
        }
    return pconfig


def autofocus_corners_then(microscope,
                           go_corner,
                           autofocus,
                           set_corner,
                           then=None,
                           corner_names=AF_CORNER_NAMES,
                           hold=None):
    """
    Autofocus each corner then call then()
    go_corner(name): blocks until the stage is at the corner
    autofocus(): blocks until done
    set_corner(name): record the focused position as the corner
    hold: context held around the corners, released before then(), ex:
        camera_hold(session): the camera switches resolution once for all
        corners
    Returns False if cancelled by a microscope stop
    Blocking, call from a worker thread
    """
    try:
        with StopEvent(microscope) as se:
            with hold or contextlib.nullcontext():
                for corner_name in corner_names:
                    se.poll()
                    go_corner(corner_name)

                    se.poll()
                    autofocus()

                    se.poll()
                    set_corner(corner_name)

            se.poll()
            if then:
                then()
    except MicroscopeStop:
        microscope.log("Autofocus + Go cancelled")
        return False
    return True


class XY3PPlanner:
    """
    XY3P corner state and scan start for a session (see uscope/session.py)
    Argus keeps its corners in XYPlanner3PWidget instead
    Thread safe
    """
    def __init__(self, session):
        self.session = session
        self.microscope = session.microscope
        self.usc = session.usc
        self.lock = threading.Lock()
        self.corners = OrderedDict()

    def track_z(self):
        return self.microscope.has_z()

    def current_pos(self):
        motion_thread = self.session.motion_thread
        motion_thread.command("update_pos_cache", block=True)
        return dict(motion_thread.get_pos_cache())

    def get_corners(self):
        """
        corner name => position (copy). Unset corners are omitted
        """
        with self.lock:
            return OrderedDict(
                (name, dict(pos)) for name, pos in self.corners.items())

    def set_corner(self, corner_name, pos=None):
        """
        pos: {"x", "y"[, "z"]}. None: current stage position
        Returns the position set
        """
        if corner_name not in CORNER_NAMES:
            raise ValueError(f"Bad corner {corner_name}")
        if pos is None:
            pos = self.current_pos()
        axes = "xyz" if self.track_z() else "xy"
        pos = {axis: float(pos[axis]) for axis in axes if axis in pos}
        if "x" not in pos or "y" not in pos:
            raise ValueError(f"XY3P corner {corner_name} needs x and y")
        with self.lock:
            self.corners[corner_name] = pos
        return dict(pos)

    def set_corners(self, corners):
        for corner_name, pos in corners.items():
            self.set_corner(corner_name, pos)

    def clear(self):
        with self.lock:
            self.corners.clear()

    def clear_corner(self, corner_name):
        if corner_name not in CORNER_NAMES:
            raise ValueError(f"Bad corner {corner_name}")
        with self.lock:
            self.corners.pop(corner_name, None)

    def move_to_corner(self, corner_name, block=True):
        corners = self.get_corners()
        if corner_name not in corners:
            raise ValueError(f"XY3P corner {corner_name} not set")
        self.session.motion_thread.move_absolute(corners[corner_name],
                                                 block=block)

    def make_hconfig(self, user_basename="scan", update_pconfig=None):
        """
        Raises ValueError if the corners aren't set
        """
        corners = self.get_corners()
        check_corners(corners)
        objective = self.session.objective_config()
        pconfig = make_pconfig(self.microscope,
                               objective,
                               corners,
                               update_pconfig=update_pconfig,
                               app="headless")
        out_dir_config = {
            "dt_prefix": True,
            "user_basename": user_basename,
        }
        return {
            "pconfig": pconfig,
            "out_dir_config": out_dir_config,
        }

    def plan(self):
        """
        Scan size for the current corners and objective, without moving:
        {"cols", "rows", "images", "width", "height" (scan area, mm)}
        Raises ValueError if the corners aren't set or can't be planned
        """
        hconfig = self.make_hconfig()
        try:
            planner = Planner(pconfig=hconfig["pconfig"],
                              motion=self.microscope.motion_ts(),
                              imager=self.microscope.imager_ts(),
                              dry=True,
                              pipeline_names=["points-xy3p"],
                              microscope=self.microscope,
                              log=lambda msg="", verbosity=None: None)
        except Exception as e:
            raise ValueError(f"Can't plan scan: {e}")
        points = planner.pipeline["points-xy3p"]
        return {
            "cols": points.cols,
            "rows": points.rows,
            "images": planner.images_expected(),
            "width": points.x.actual_end - points.x.start,
            "height": points.y.actual_end - points.y.start,
        }

    def autofocus(self):
        self.session.image_processing_thread.auto_focus(
            objective_config=self.session.objective_config(), block=True)

    def go(self,
           user_basename="scan",
           autofocus=False,
           update_pconfig=None,
           callback_done=None):
        """
        Start a scan, optionally autofocusing the corners first
        Returns once the scan is started (or False if autofocus was cancelled)
        Autofocus blocks: call from a worker thread
        callback_done(result=...): when the scan finishes
        """
        if self.session.is_planner_running():
            raise RuntimeError("Planner is already running")
        # Fail before moving anything
        self.make_hconfig(user_basename=user_basename,
                          update_pconfig=update_pconfig)

        def run():
            hconfig = self.make_hconfig(user_basename=user_basename,
                                        update_pconfig=update_pconfig)
            if callback_done:
                hconfig["callback_done"] = callback_done
            self.session.run_planner_hconfigs([hconfig])

        if not autofocus:
            run()
            return True
        return autofocus_corners_then(
            self.microscope,
            go_corner=self.move_to_corner,
            autofocus=self.autofocus,
            set_corner=lambda corner_name: self.set_corner(corner_name),
            then=run,
            hold=camera_hold(self.session))
