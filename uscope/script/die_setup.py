"""
Automatic die (chip) panorama setup

Start with the die lower left corner in view: loosely in focus with the die
in the upper right part of the image and substrate in the lower left
The script then:
-Finds the lower left corner
-Finds the lower right and upper left corners. Either:
    -Mosaic: images the die at low resolution with fast pushbroom sweeps
        (uscope/pushbroom.py) for rough corners, then measures each corner
        from still views there. Corners the mosaic missed are predicted from
        what it did find (edges, how far the die was seen) and searched for
        locally. Walks the edge only without any estimate
    -Walk: steps along the die bottom and left edges
-Adds a border around the die (default 20% of the view)
-Meters the die corners and center (auto exposure off) and locks an exposure
 that keeps the brightest unclipped, also for the scan
-Autofocuses each XY3P corner
-Fills in the XY3P corners and optionally starts the scan

The die may be slightly rotated / skewed: XY3P scans a parallelogram

"Save debug images": every view and its die mask are saved to a temp dir, moved
to <scan>/die_setup once a scan of the found corners starts

All moves are absolute: the motion layer applies the same backlash
compensation the planner does, so the corners are measured the way they will
be approached during the scan
"""

from uscope.scripting import ScriptingPlugin
from uscope.imagep.die_finder import (
    DieFindError,
    Observation,
    die_summary,
    find_die,
    find_ll,
    fit_line,
    image_to_array,
    predict_corners,
    predict_ur,
    scan_corners,
    search_corner,
    ur_outside,
    walk_edge,
    xy3p_corners,
)
from uscope.imager.autofocus import AutoStacker
from uscope.imager.camera_hold import camera_hold
from uscope.microscope import MicroscopeStop, StopEvent
from uscope.minimap import Minimap
from uscope.planner.planner_util import microscope_to_planner_config
from uscope.scan_runner import ScanRunnerListener
from uscope import pushbroom

from PIL import Image
import json
import math
import numpy as np
import os
import shutil
import statistics
import tempfile
import threading
import time

# label => (distance multiplier, step multiplier) as the Imager tab Stacking modes
STACK_MODES = {
    "None": None,
    "Die normal": (1, 1),
    "Die double distance": (2, 2),
    "Die double steps": (1, 2),
}

# Exposure sampling reuses edge search views this close (views) to a point
SAMPLE_NEAR = 0.25
# Exposure sampling puts the highlights (see highlight_level()) here
METER_TARGET = 0.8
# Correct the exposure once and meter again outside of this
METER_DARK = 0.25
METER_CLIP = 0.93

SEARCH_MOSAIC = "Mosaic, then measure corners"
SEARCH_WALK = "Walk edges"
# Mosaic map pixels per field of view and die_finder analysis block size:
# 64 blocks per view as a full resolution view
MOSAIC_FOV_PIX = 256
MOSAIC_BLOCK = 4
# Sweep speed (fields of view / sec): faster blurs the die texture
MOSAIC_FOVS = 4.0
# Sweeps along the bottom / left edges stop about this far (views) past the
# die, allowing for the stopping distance
MOSAIC_PAST = 1.0
# ... but see at least this far (views) past the die before stopping
MOSAIC_PAST_MIN = 0.25
# Live classification: a frame every this many views of travel
MOSAIC_LIVE_STEP = 0.125
# Live frames with less die than this (fraction of blocks) don't count:
# substrate past the die may have debris / other parts that classify as die
# A frame on an edge is about half die
MOSAIC_LIVE_DIE_MIN = 0.05
# Edge sample window (blocks): less than the substrate imaged past an edge
MOSAIC_EDGE_WINDOW = 8
# Edge line fit inlier distance (blocks)
MOSAIC_FIT_TOL = 1.5
# Bottom / top rows run this far (views) inside the die edge: more die in
# frame and the edge stays in view on a slightly rotated die
MOSAIC_INSET = 0.25
# ... but keep the edge this far (views) inside the frame across the die
MOSAIC_EDGE_MARGIN = 0.15
# Bridge die mask gaps along a row shorter than this (blocks, odd): a die
# texture / color change can cut a narrow die band and the rest of the row
# would be lost as substrate
MOSAIC_BRIDGE = 5
# Still views to find a corner from its rough position
SEARCH_MAX_VIEWS = 8
# Lighting varies more across a die than within the training view:
# see SubstrateClassifier
MOSAIC_MIN_REL_SCALE = 0.2
# SubstrateClassifier.separation below this: mosaic too blurred / dark
MOSAIC_MIN_SEPARATION = 1.0

AFTER_SET = "Set corners only"
AFTER_ASK = "Set corners, ask to start scan"
# Inputs for the script starting the scan itself
# Front ends with their own scan controls (Argus Panorama tab, web API) leave
# these out: the script then only sets the XY3P corners
SCAN_KEYS = ("after", "stacking", "drift", "name")
# Debug images: directory name in the scan
DEBUG_DIR = "die_setup"


class DebugMover(ScanRunnerListener):
    """
    Moves plugin's debug images into the scan it starts
    """
    def __init__(self, plugin):
        self.plugin = plugin

    def scan_started(self, hconfig):
        if not hconfig.get("dry"):
            self.plugin.move_debug(hconfig["out_dir"])


class Plugin(ScriptingPlugin):
    def input_config(self):
        return {
            "Border (fraction of view)": {
                "widget": "QLineEdit",
                "key": "border",
                "type": float,
                "default": "0.2",
            },
            "Max die size (mm)": {
                "widget": "QLineEdit",
                "key": "max_size",
                "type": float,
                "default": "30.0",
            },
            "Edge search": {
                "widget": "QComboBox",
                "key": "search",
                "values": [SEARCH_MOSAIC, SEARCH_WALK],
                "default": SEARCH_MOSAIC,
            },
            "Edge step (fraction of view)": {
                "widget": "QLineEdit",
                "key": "step",
                "type": float,
                "default": "0.6",
            },
            "Autofocus at start": {
                "widget": "QComboBox",
                "key": "autofocus_start",
                "values": ["Yes", "No"],
                "default": "Yes",
            },
            # Follow die tilt during long edge walks. 0 to disable
            # Mosaic: refocus at each rough corner unless 0
            "Refocus every N views": {
                "widget": "QLineEdit",
                "key": "refocus_views",
                "type": int,
                "default": "4",
            },
            "Autofocus corners": {
                "widget": "QComboBox",
                "key": "autofocus_corners",
                "values": ["Yes", "No"],
                "default": "Yes",
            },
            "Exposure": {
                "widget": "QComboBox",
                "key": "exposure",
                "values": ["Sample", "Keep current"],
                "default": "Sample",
            },
            "Check upper right corner": {
                "widget": "QComboBox",
                "key": "check_ur",
                "values": ["Yes", "No"],
                "default": "Yes",
            },
            "After setup": {
                "widget": "QComboBox",
                "key": "after",
                "values": [AFTER_ASK, AFTER_SET],
                "default": AFTER_ASK,
            },
            "Scan focus stacking": {
                "widget": "QComboBox",
                "key": "stacking",
                "values": list(STACK_MODES.keys()),
                "default": "Die normal",
            },
            "Scan stack drift correction": {
                "widget": "QComboBox",
                "key": "drift",
                "values": ["Yes", "No"],
                "default": "Yes",
            },
            "Scan name": {
                "widget": "QLineEdit",
                "key": "name",
                "type": str,
                "default": "die",
            },
            "Save debug images": {
                "widget": "QComboBox",
                "key": "save_debug",
                "values": ["Yes", "No"],
                "default": "No",
            },
        }

    def reset(self):
        super().reset()
        # Results for the front end
        self.error = None
        self.summary = None
        # XY3P corners set (view centers) and the objective they're for
        self.corners = None
        self.objective = None
        # Debug images, None if not saved. debug_tmp: temp dir they're in until
        # moved into a scan. Lock: the scan thread moves them
        self.debug_dir = None
        self.debug_tmp = None
        self.debug_lock = threading.Lock()
        self.views = 0
        # Imaging state to put back on failure / STOP, see restore_exposure()
        self.exposure_restore = None
        # Fixed exposure for scanning the corners
        self.exposure_lock = None
        # [((x, y), exposure)] usable views, see add_meter()
        self.metered = []

    def fail(self, message):
        self.error = message
        super().fail(message)

    def planner_set_xy3p_corners(self, corners):
        super().planner_set_xy3p_corners(corners)
        self.corners = {name: dict(pos) for name, pos in corners.items()}
        self.objective = self.get_active_objective()

    def log(self, s):
        super().log(s)
        with self.debug_lock:
            if self.debug_dir:
                with open(os.path.join(self.debug_dir, "log.txt"), "a") as f:
                    f.write(str(s) + "\n")

    def start_debug(self):
        # Not removed at exit: may be wanted to look into a failure
        self.debug_tmp = tempfile.mkdtemp(prefix="pyuscope-die_setup-")
        debug_dir = os.path.join(self.debug_tmp, DEBUG_DIR)
        os.mkdir(debug_dir)
        self.debug_dir = debug_dir
        self.log("Die setup: saving debug images to %s"
                 " (moved into the scan once these corners are scanned)" %
                 self.debug_dir)

    def move_debug(self, scan_dir):
        """
        Move the debug images from the temp dir to <scan_dir>/die_setup
        Only once: nop if there are none (left). Failing isn't fatal
        """
        dst = os.path.join(scan_dir, DEBUG_DIR)
        with self.debug_lock:
            if self.debug_tmp is None:
                return
            try:
                # Would move into it
                if os.path.exists(dst):
                    raise FileExistsError(f"{dst} already exists")
                shutil.move(self.debug_dir, dst)
            except OSError as e:
                msg = "WARNING: debug images left in %s: %s" % (self.debug_dir,
                                                                e)
            else:
                self.debug_dir = dst
                shutil.rmtree(self.debug_tmp, ignore_errors=True)
                self.debug_tmp = None
                msg = "Die setup: debug images moved to %s" % dst
        self.log(msg)

    def run_test(self):
        vals = self.get_input()
        self.has_z = self.session.microscope.has_z()
        self.refocus_views = vals["refocus_views"] if self.has_z else 0
        if vals.get("save_debug") == "Yes":
            self.start_debug()
        objective = self.get_objective_config()
        x_view = objective["x_view"]
        self.log("Die setup: objective %s, view %0.3f mm" %
                 (objective["name"], x_view))
        if vals["border"] < 0 or vals["step"] <= 0 or vals["step"] > 0.75:
            self.log("ERROR: border must be >= 0 and step 0 to 0.75")
            self.fail("Bad input")

        # (x, y, z) after each autofocus: corner autofocus starts at the nearest
        self.focus_points = []
        if self.has_z and vals["autofocus_start"] == "Yes":
            self.log("Autofocusing start position")
            self.autofocus_here()

        # Edges are classified with the model trained on the first view
        # so exposure must not change during the search
        # Restored if the run doesn't get as far as locking an exposure
        properties = self.session.imager_properties
        self.exposure_restore = {
            "auto": properties.auto_exposure_state(),
            "exposure": self.imager_get_exposure(),
        }
        self.set_exposure(None)
        if properties.auto_color_enabled():
            self.log("WARNING: auto white balance is on: colors may vary")
        if vals["exposure"] != "Keep current":
            self.meter_here()

        start = self.position()
        im = self.image()
        self.mm_per_px = x_view / im.width
        view_wh = (x_view, x_view * im.height / im.width)
        obs = Observation(im, (start["x"], start["y"]), self.mm_per_px)
        self.save_view(im, obs, "start")
        self.classifier = obs.classifier
        rows, cols = obs.mask.shape
        upper_right = obs.mask[:int(0.2 * rows), int(0.8 * cols):].mean()
        self.log(
            "Start view: die fraction %0.2f, upper right %0.2f, separation %0.1f"
            % (obs.die_fraction(), upper_right, self.classifier.separation))
        if not 0.05 <= obs.die_fraction() <= 0.95 or upper_right < 0.5:
            self.fail(
                "Start view doesn't look like a die lower left corner."
                " Center the corner with bare substrate in the lower left of the view"
            )

        try:
            if vals.get("search", SEARCH_MOSAIC) == SEARCH_MOSAIC:
                corners = self.find_die_mosaic((start["x"], start["y"]),
                                               view_wh, vals)
            else:
                corners = find_die(self.observe, (start["x"], start["y"]),
                                   view_wh,
                                   step_frac=vals["step"],
                                   max_size=vals["max_size"],
                                   log=self.log)
        except DieFindError as e:
            self.log(f"Die search failed: {e}")
            self.log("Returning to start position")
            self.move_absolute(start)
            self.fail(str(e))

        summary = die_summary(corners)
        self.summary = summary
        self.log(
            "Die: %0.3f x %0.3f mm, rotation %0.2f deg, skew %0.2f deg" %
            (summary["width"], summary["height"], summary["rotation"],
             summary["skew"]))
        border = (vals["border"] * view_wh[0], vals["border"] * view_wh[1])
        if vals["check_ur"] == "Yes":
            self.check_ur(corners, view_wh, border)

        xy3p = xy3p_corners(corners, view_wh, border)
        scan = scan_corners(corners, border)
        positions = {k: {"x": float(v[0]), "y": float(v[1])}
                     for k, v in xy3p.items()}
        # Can't fail later on a corner out of range
        for pos in positions.values():
            self.session.motion.check_valid_position(pos)

        if vals["exposure"] != "Keep current":
            self.sample_exposure(corners, SAMPLE_NEAR * x_view)
        self.exposure_lock = self.imager_get_exposure()
        # Intentional from here on: don't turn auto exposure back on
        self.exposure_restore = None

        if self.has_z:
            z = start["z"]
            # One autofocus camera resolution switch for all corners
            with camera_hold(self.session):
                for name in ("ul", "ll", "lr"):
                    pos = dict(positions[name])
                    seed = self.nearest_focus(pos)
                    if seed is not None:
                        pos["z"] = seed
                    self.move_absolute(pos)
                    if vals["autofocus_corners"] == "Yes":
                        self.log(f"Autofocusing {name}")
                        self.autofocus_here()
                        z = self.position()["z"]
                    elif seed is not None:
                        z = seed
                    positions[name]["z"] = z

        # Autofocus may have restarted the camera
        self.set_exposure(self.exposure_lock)
        for name in ("ll", "ul", "lr"):
            self.log("XY3P %s: %s" %
                     (name, self.position_format(positions[name])))
        self.planner_set_xy3p_corners(positions)
        if self.debug_dir:
            with open(os.path.join(self.debug_dir, "corners.json"), "w") as f:
                json.dump(
                    {
                        "die": {k: list(map(float, v))
                                for k, v in corners.items()},
                        "summary": summary,
                        "xy3p": positions,
                    },
                    f,
                    indent=4)
        self.move_absolute(positions["ll"])

        # Panorama tab Die mode leaves "after" out: it scans with its own Scan button
        if vals.get("after") == AFTER_ASK:
            self.ask_scan(vals, objective, positions, scan)
        self.log("Done")

    def cleanup(self):
        self.restore_exposure()

    def stop_cleanup(self):
        # Imaging only: no moves after a STOP
        self.restore_exposure()

    def restore_exposure(self):
        restore = getattr(self, "exposure_restore", None)
        self.exposure_restore = None
        if not restore:
            return
        # First: doesn't stick while the camera's auto exposure is on
        if restore["exposure"] is not None:
            self.imager_set_exposure(restore["exposure"])
        self.imager_set_disp_properties(restore["auto"])

    def observe(self, center):
        self.move_absolute({"x": float(center[0]), "y": float(center[1])})
        self.views += 1
        if self.refocus_views > 0 and self.views % self.refocus_views == 0:
            self.autofocus_here()
        im = self.image()
        self.add_meter(im, center)
        obs = Observation(im,
                          center,
                          self.mm_per_px,
                          classifier=self.classifier)
        self.log("  view %u at %0.4f, %0.4f: die fraction %0.2f" %
                 (self.views, center[0], center[1], obs.die_fraction()))
        self.save_view(im, obs, "view_%02u" % self.views)
        return obs

    def find_die_mosaic(self, start, view_wh, vals):
        """
        ll as find_die(), lr / ul from a rough mosaic then measured
        Returns dict of corner name => stage (x, y) numpy array
        """
        ll, xdir, ydir = find_ll(self.observe, start, log=self.log)
        rough = self.mosaic(ll, xdir, ydir, view_wh, vals["max_size"])
        corners = {"ll": ll}
        for corner, direction in (("lr", xdir), ("ul", ydir)):
            if corner not in rough:
                self.log(
                    "WARNING: no %s corner estimate from the mosaic, walking the edge"
                    % (corner, ))
                corners[corner] = walk_edge(self.observe, ll, direction,
                                            corner, view_wh, vals["step"],
                                            vals["max_size"], self.log)
                continue
            pos, direction, source = rough[corner]
            self.log("Measuring the %s corner" % corner)
            if self.refocus_views > 0:
                p = {"x": float(pos[0]), "y": float(pos[1])}
                seed = self.nearest_focus(p)
                if seed is not None:
                    p["z"] = seed
                self.move_absolute(p)
                self.autofocus_here()
            c = search_corner(self.observe,
                              pos,
                              corner,
                              direction,
                              view_wh,
                              step_frac=vals["step"],
                              max_views=SEARCH_MAX_VIEWS,
                              log=self.log)
            self.log("  %s corner at %0.4f, %0.4f" % (corner, c[0], c[1]))
            corners[corner] = c
        return corners

    def mosaic(self, ll, xdir, ydir, view_wh, max_size):
        """
        Pushbroom around the die at map resolution, then fit its edges
        Assumes a rectangular die (parallelogram ok)
        -bottom: +X from ll inside the bottom edge until past the die
            Its still start frame trains the classifier
        -left: +Y inside the predicted left edge until past the die
        -top: -X inside the predicted top edge, die width plus margin
        Bottom / left frames are classified as they arrive to stop the sweep
        MOSAIC_PAST views past the die
        xdir, ydir: bottom / left edge directions (find_ll()) until the
            mosaic has them
        Returns predict_corners() from what the mosaic got before any failure
        """
        fov_w, fov_h = view_wh
        mm_per_pix = fov_w / MOSAIC_FOV_PIX
        motion = self.session.motion_thread.motion
        velocity = pushbroom.sweep_velocity(motion, fov_w, MOSAIC_FOVS,
                                            ("x", "y"))
        limits = motion.get_soft_limits() or {}
        rows = [bottom_row(ll, view_wh, max_size, limits)]
        layer = Minimap(mm_per_pix, max_bytes=None)
        points = {"bottom": [], "top": [], "left": [], "right": []}
        window = MOSAIC_EDGE_WINDOW
        tol = MOSAIC_FIT_TOL * MOSAIC_BLOCK * mm_per_pix
        state = {
            "classifier": None,
            # Row index => Runout
            "runouts": {},
            # Live frames classified
            "live": 0,
            "ydir": ydir,
            # Corner => how far the die was seen toward it
            "ends": {},
        }

        def add_points(obs, sides):
            for side in sides:
                points[side].append(obs.edge_points(side, window=window))

        def on_frame(i, row, small, along):
            if state["classifier"] is None:
                # Classifier trained on mosaic pixels: same scale as the
                # rows. Still frame with ll at the bottom middle
                train = Observation(small, (0.0, 0.0),
                                    mm_per_pix,
                                    block=MOSAIC_BLOCK,
                                    min_rel_scale=MOSAIC_MIN_REL_SCALE)
                state["classifier"] = train.classifier
                self.log("  mosaic classifier separation %0.1f" %
                         (train.classifier.separation, ))
                if train.classifier.separation < MOSAIC_MIN_SEPARATION:
                    raise DieFindError(
                        "mosaic doesn't separate die from substrate")
            runout = state["runouts"].get(i)
            if runout is None or along is None:
                return False
            if not runout.due(along):
                return False
            # Along the row only
            obs = Observation(small, (along, along),
                              mm_per_pix,
                              classifier=state["classifier"],
                              block=MOSAIC_BLOCK,
                              bridge=bridge(row["axis"]))
            state["live"] += 1
            extent = None
            if obs.die_fraction() >= MOSAIC_LIVE_DIE_MIN:
                extent = (obs.die_x_range()
                          if row["axis"] == "x" else obs.die_y_range())
            return runout.update(along, extent)

        def plan_runout(i):
            row = rows[i]
            fov = fov_w if row["axis"] == "x" else fov_h
            past = max(
                MOSAIC_PAST * fov -
                pushbroom.stopping_distance(motion, velocity, row["axis"]),
                MOSAIC_PAST_MIN * fov)
            state["runouts"][i] = Runout(1 if row["end"] > row["start"] else
                                         -1, past, MOSAIC_LIVE_STEP * fov)

        def check_halted(row, what):
            if not row.get("halted"):
                raise DieFindError("No die %s within %0.1f mm" %
                                   (what, max_size))

        def die_end(i, what, extent, fov):
            """
            Far end of the die along row i: the mosaic's or further if the
            live frames (each classified on its own, placed roughly) saw die
            further (ex: the mosaic misclassified the die's end)
            """
            live = state["runouts"][i].end
            if extent is None and live is None:
                raise DieFindError("No die in the %s mosaic row" % (what, ))
            if extent is None:
                self.log("  WARNING: die only in live frames, to %0.3f" %
                         (live, ))
                return live
            if live is not None and live - extent[1] > fov / 2:
                self.log(
                    "  WARNING: frames showed die to %0.3f, the mosaic to %0.3f"
                    % (live, extent[1]))
                return live
            return extent[1]

        def on_row(result):
            self.check_running()
            self.log("  " + result["log"])
            for small, x, y in result["pastes"]:
                layer.paste(small, x, y)
            row = result["row"]
            kind = row["kind"]
            if kind == "bottom":
                check_halted(row, "right end")
                obs = self.mosaic_observation(layer, row["start"] - fov_w / 2,
                                              row["y"] - fov_h / 2,
                                              row["end"] + fov_w / 2,
                                              row["y"] + fov_h / 2,
                                              state["classifier"], "x")
                self.save_mosaic_mask(obs, "mosaic_bottom")
                xr = obs.die_x_range()
                self.log("  bottom row y %0.3f: die fraction %0.3f, x %s" %
                         (row["y"], obs.die_fraction(), "none" if xr is None
                          else "%0.3f to %0.3f" % xr))
                end = die_end(0, "bottom", xr, fov_w)
                state["ends"]["lr"] = end
                if xr is not None:
                    add_points(obs, ("bottom", "left", "right"))
                state["lr"] = np.array((end, ll[1]))
                bottom = None
                if points["bottom"]:
                    bottom = fit_line(np.concatenate(points["bottom"]),
                                      tol=tol,
                                      min_points=8)
                if bottom is not None and abs(bottom[1][0]) > 0.9:
                    # Rectangular: left edge perpendicular to the bottom
                    u = bottom[1] if bottom[1][0] > 0 else -bottom[1]
                    state["ydir"] = np.array((-u[1], u[0]))
                    state["lr"][1] += u[1] / u[0] * (end - ll[0])
                rows.append(
                    left_row(ll, state["ydir"], end - ll[0], view_wh,
                             max_size, limits))
                plan_runout(len(rows) - 1)
            elif kind == "left":
                check_halted(row, "top")
                obs = self.mosaic_observation(layer, row["x"] - fov_w / 2,
                                              row["start"] - fov_h / 2,
                                              row["x"] + fov_w / 2,
                                              row["end"] + fov_h / 2,
                                              state["classifier"], "y")
                self.save_mosaic_mask(obs, "mosaic_left")
                yr = obs.die_y_range()
                self.log("  left row x %0.3f: die fraction %0.3f, y %s" %
                         (row["x"], obs.die_fraction(), "none" if yr is None
                          else "%0.3f to %0.3f" % yr))
                end = die_end(len(rows) - 1, "left", yr, fov_h)
                state["ends"]["ul"] = end
                if yr is not None:
                    add_points(obs, ("left", "top"))
                left = None
                if points["left"]:
                    left = fit_line(np.concatenate(points["left"]),
                                    tol=tol,
                                    min_points=8)
                v = state["ydir"]
                if left is not None and abs(left[1][1]) > 0.9:
                    v = left[1] if left[1][1] > 0 else -left[1]
                ul = np.array((ll[0] + v[0] / v[1] * (end - ll[1]), end))
                rows.append(top_row(ll, state["lr"], ul, view_wh, limits))
            else:
                obs = self.mosaic_observation(layer, row["end"] - fov_w / 2,
                                              row["y"] - fov_h / 2,
                                              row["start"] + fov_w / 2,
                                              row["y"] + fov_h / 2,
                                              state["classifier"], "x")
                self.save_mosaic_mask(obs, "mosaic_top")
                self.log("  top row y %0.3f: die fraction %0.3f" %
                         (row["y"], obs.die_fraction()))
                add_points(obs, ("top", "left", "right"))
            return True

        args = {
            "rows": rows,
            "direction": pushbroom.sweep_direction(motion),
            "velocity": velocity,
            "mm_per_pix": mm_per_pix,
            "downscaler": layer,
            "x_view": fov_w,
            "latency": self.session.usc.imager.frame_latency(),
        }
        plan_runout(0)
        tstart = time.time()
        self.log("Mosaic: %0.3f mm/s, %0.4f mm/pix" % (velocity, mm_per_pix))
        se = StopEvent(self.session.microscope)
        try:
            pushbroom.Sweeper(self.session, args,
                              log=self.log).run(se, on_row, on_frame)
        except MicroscopeStop:
            self.check_running()
            raise
        except DieFindError as e:
            # Use what it found so far
            self.log("WARNING: mosaic stopped: %s" % (e, ))
        finally:
            self.save_mosaic(layer, rows)
        self.log("Mosaic: %u rows in %0.1f s, %u frames classified live" %
                 (len(rows), time.time() - tstart, state["live"]))
        found = {
            side: np.concatenate(pts)
            for side, pts in points.items() if pts
        }
        rough = predict_corners(ll,
                                xdir,
                                state["ydir"],
                                found,
                                state["ends"],
                                tol=tol,
                                slack=(fov_w / 2, fov_h / 2))
        for corner, (pos, _d, source) in rough.items():
            self.log("  rough %s: %0.4f, %0.4f (%s)" %
                     (corner, pos[0], pos[1], source))
        return rough

    def mosaic_observation(self, layer, x0, y0, x1, y1, classifier, axis):
        """
        Observation of the mosaic stage area (x0, y0) to (x1, y1)
        axis: of the row(s) imaging it
        """
        u0, v0 = layer.stage_to_map(x0, y1)
        u1, v1 = layer.stage_to_map(x1, y0)
        u0, v0 = int(math.floor(u0)), int(math.floor(v0))
        w = max(1, int(math.ceil(u1)) - u0)
        h = max(1, int(math.ceil(v1)) - v0)
        rgba = layer.render(u0, v0, w, h)
        center = layer.map_to_stage(u0 + w / 2, v0 + h / 2)
        return Observation(rgba[:, :, :3],
                           center,
                           layer.mm_per_pix,
                           classifier=classifier,
                           block=MOSAIC_BLOCK,
                           valid=rgba[:, :, 3] > 0,
                           min_rel_scale=MOSAIC_MIN_REL_SCALE,
                           bridge=bridge(axis))

    def save_mosaic(self, layer, rows):
        if not self.debug_dir:
            return
        b = layer.bounds()
        if b is None:
            return
        Image.fromarray(layer.render(b[0], b[1], b[2] - b[0],
                                     b[3] - b[1])).save(
                                         os.path.join(self.debug_dir,
                                                      "mosaic.png"))
        # Stage position of the image's upper left corner
        x0, y0 = layer.map_to_stage(b[0], b[1])
        with open(os.path.join(self.debug_dir, "mosaic.json"), "w") as f:
            json.dump(
                {
                    "x0": x0,
                    "y0": y0,
                    "mm_per_pix": layer.mm_per_pix,
                    "rows": rows,
                },
                f,
                indent=4)

    def save_mosaic_mask(self, obs, name):
        if self.debug_dir:
            Image.fromarray(obs.mask_image()).save(
                os.path.join(self.debug_dir, name + "_mask.png"))

    def autofocus_here(self):
        self.autofocus()
        pos = self.position()
        self.focus_points.append((pos["x"], pos["y"], pos["z"]))

    def nearest_focus(self, pos):
        """
        Z of the autofocus closest to pos or None
        """
        if not self.focus_points:
            return None
        return min(self.focus_points,
                   key=lambda p: (p[0] - pos["x"])**2 +
                   (p[1] - pos["y"])**2)[2]

    def save_view(self, im, obs, name):
        """
        Image | die mask side by side, half size
        """
        if not self.debug_dir:
            return
        im = im.convert("RGB")
        mask = Image.fromarray(obs.mask_image()).resize(im.size,
                                                        Image.NEAREST)
        pair = Image.new("RGB", (2 * im.width, im.height))
        pair.paste(im, (0, 0))
        pair.paste(mask.convert("RGB"), (im.width, 0))
        pair = pair.resize((pair.width // 2, pair.height // 2))
        pair.save(os.path.join(self.debug_dir, name + ".jpg"), quality=85)

    def check_ur(self, corners, view_wh, border):
        """
        XY3P assumes a parallelogram. Verify the fourth corner
        is inside the scan: past the predicted corner by less than the border
        """
        ur = predict_ur(corners)
        self.log("Checking upper right corner near %0.4f, %0.4f" %
                 (ur[0], ur[1]))
        found = self.observe(ur).corner("ur")
        if found is None:
            self.log("WARNING: upper right corner not found")
            return
        err = ((found[0] - ur[0])**2 + (found[1] - ur[1])**2)**0.5
        self.log("  off by %0.4f mm (%0.1f%% of view)" %
                 (err, 100.0 * err / view_wh[0]))
        outside = ur_outside(corners, found)
        if outside[0] > border[0] or outside[1] > border[1]:
            self.log(
                "WARNING: upper right corner %0.4f, %0.4f mm past the predicted corner"
                " (border %0.4f, %0.4f). Scan may cut off the upper right" %
                (outside[0], outside[1], border[0], border[1]))

    def set_exposure(self, exposure):
        """
        Every auto exposure off, fixed exposure (None: current)
        """
        exposure = self.session.imager_properties.lock_exposure(exposure)
        self.log("Auto exposure off, exposure %s" % (exposure, ))
        # Frames in flight have the old exposure
        self.sleep(2 * self.session.usc.imager.frame_latency())

    def add_meter(self, im, pos):
        """
        Note the exposure that puts im's highlights at METER_TARGET
        Returns the highlight level
        """
        level = highlight_level(im)
        exposure = self.imager_get_exposure()
        if exposure is not None and METER_DARK <= level <= METER_CLIP:
            self.metered.append((pos, exposure * METER_TARGET / level))
        return level

    def meter_here(self):
        """
        One view, a second one if it was clipped / dark
        """
        pos = self.position()
        pos = (pos["x"], pos["y"])
        level = self.add_meter(self.image(), pos)
        exposure = self.imager_get_exposure()
        if exposure is None or METER_DARK <= level <= METER_CLIP:
            return
        # Clipped: no telling by how much
        scale = 0.4 if level > METER_CLIP else METER_TARGET / max(level, 0.1)
        self.set_exposure(max(1, exposure * scale))
        self.add_meter(self.image(), pos)

    def sample_exposure(self, corners, near):
        """
        Die corners (normally edge search views) and center
        near: reuse views this close (mm)
        """
        if self.imager_get_exposure() is None:
            self.log("Camera has no exposure control")
            return
        points = dict(corners,
                      ur=predict_ur(corners),
                      center=(corners["lr"] + corners["ul"]) / 2)
        exposures = []
        for name, p in points.items():

            def metered():
                return [e for q, e in self.metered if math.dist(p, q) < near]

            if not metered():
                self.move_absolute({"x": float(p[0]), "y": float(p[1])})
                self.meter_here()
            if not metered():
                self.log("  WARNING: %s: too bright / dark to meter" % name)
                continue
            exposures.append(metered()[-1])
            self.log("  %s: exposure %0.1f" % (name, exposures[-1]))
        if not exposures:
            self.fail("Couldn't find a scan exposure")
        self.set_exposure(choose_exposure(exposures))

    def ask_scan(self, vals, objective, positions, scan):
        stack = STACK_MODES[vals["stacking"]]
        drift = bool(stack) and vals["drift"] == "Yes" and self.has_z
        text = "XY3P corners are set. Start the scan now?"
        text += "\n\nFocus stacking: %s" % vals["stacking"]
        if stack:
            text += "\nStack drift correction: %s" % ("Yes"
                                                      if drift else "No")
        text += "\nExposure: %s, auto exposure off" % (self.exposure_lock, )
        text += "\n\nStitching / other Argus scan settings are not applied."
        text += " Answer No and press Go to scan with them"
        if self.prompt("Start scan?", text, ("Yes", "No")) != "Yes":
            return

        corners = {}
        for name in ("ll", "ul", "lr"):
            corner = {"x": float(scan[name][0]), "y": float(scan[name][1])}
            if "z" in positions[name]:
                corner["z"] = positions[name]["z"]
            corners[name] = corner
        pconfig = microscope_to_planner_config(self.session.microscope,
                                               objective=objective,
                                               corners=corners)
        if self.exposure_lock is not None:
            pconfig["imager"]["lock_exposure"] = self.exposure_lock
        # Post processing (ex: quick pano) reads the objective from here
        pconfig["app"] = {
            "app": "die_setup",
            "objective": objective,
            "microscope": self.session.microscope.name,
        }
        if stack and self.has_z:
            params = AutoStacker(self.session.microscope).calc_die_parameters(
                objective, stack[0], stack[1])
            # +/- but always add the center plane
            pconfig["points-stacker"] = {
                "number": 1 + 2 * params["pm_steps"],
                "distance": 2 * params["pm_distance"],
            }
            if drift:
                pconfig["stacker-drift"] = {}
        self.log("Starting scan")
        mover = DebugMover(self)
        self.session.scan_runner.add_listener(mover)
        try:
            ret = self.run_planner_hconfig({
                "pconfig": pconfig,
                "out_dir_config": {
                    "dt_prefix": True,
                    "user_basename": vals["name"] or "die",
                },
            })
        finally:
            self.session.scan_runner.remove_listener(mover)
        self.log("Scan result: %s" % (ret.get("result"), ))
        if ret.get("result") != "ok":
            self.fail("Scan failed")


class Runout:
    """
    When a sweep along a die edge is past the die's far end, from frames
    classified as they arrive (rough positions)
    """
    def __init__(self, direction, past, step):
        """
        direction: +1 / -1 the sweep goes
        past: stop this far (mm) past the die
        step: classify a frame every this many mm
        """
        self.direction = direction
        self.past = past
        self.step = step
        # Last frame classified, furthest die seen (along the sweep)
        self.last = None
        self.end = None

    def due(self, along):
        """Should the frame at along be classified?"""
        return self.last is None or abs(along - self.last) >= self.step

    def update(self, along, extent):
        """
        along: frame center position along the sweep
        extent: (min, max) of the die in the frame along the sweep, or None
        Return True once past the die
        """
        d = self.direction
        self.last = along
        if extent is not None:
            far = extent[1] if d > 0 else extent[0]
            if self.end is None or d * (far - self.end) > 0:
                self.end = far
        return self.end is not None and d * (along - self.end) > self.past


def sweep_row(kind, axis, across, start, end, limits):
    """
    Pushbroom row (see pushbroom.Sweeper) sweeping axis from frame center
    start toward end, across on the other axis. Clamped to the soft limits
    limits: motion soft limits {"mins", "maxs"}
    """
    lo = limits.get("mins", {}).get(axis, -float("inf"))
    hi = limits.get("maxs", {}).get(axis, float("inf"))
    return {
        "kind": kind,
        "axis": axis,
        "x" if axis == "y" else "y": float(across),
        "start": float(min(max(start, lo), hi)),
        "end": float(min(max(end, lo), hi)),
    }


def bridge(axis):
    """Observation bridge for a mosaic row sweeping axis"""
    return (1, MOSAIC_BRIDGE) if axis == "x" else (MOSAIC_BRIDGE, 1)


def edge_inset(fov, drift):
    """
    How far (mm) inside a die edge to run a row along it
    fov: view size across the row
    drift: how far (mm) the edge moves across the row between the die's
        middle and either end (rotation)
    """
    return min(MOSAIC_INSET * fov,
               max(0.0, (0.5 - MOSAIC_EDGE_MARGIN) * fov - drift))


def bottom_row(ll, view_wh, max_size, limits):
    """
    +X from the ll corner far enough to get past a max_size die
    Inside the bottom edge (rotation unknown yet)
    """
    return sweep_row("bottom", "x", ll[1] + edge_inset(view_wh[1], 0.0),
                     ll[0], ll[0] + max_size + view_wh[0], limits)


def left_row(ll, ydir, width, view_wh, max_size, limits):
    """
    +Y from the ll corner far enough to get past a max_size die
    A quarter view inside the predicted left edge (ydir from ll) halfway up
    a die as tall as it is wide: the edge stays in view on a slightly rotated
    die and the strip is mostly die (glue / debris along the edge can cut
    off a narrow strip of die)
    """
    x = ll[0] + ydir[0] / ydir[1] * min(width, max_size) / 2 + view_wh[0] / 4
    return sweep_row("left", "y", x, ll[1], ll[1] + max_size + view_wh[1],
                     limits)


def top_row(ll, lr, ul, view_wh, limits):
    """
    -X along the top edge of the parallelogram ll, lr, ul: from half a view
    past ur to half a view past ul, inside the edge (see edge_inset())
    from halfway across
    """
    ll, lr, ul = (np.asarray(p, dtype=np.float64) for p in (ll, lr, ul))
    ur = ul + lr - ll
    u = lr - ll
    drift = abs(u[1] / u[0]) * (ur[0] - ul[0]) / 2
    y = ul[1] + u[1] / u[0] * (ur[0] - ul[0]) / 2 - edge_inset(
        view_wh[1], drift)
    return sweep_row("top", "x", y, ur[0] + view_wh[0] / 2,
                     ul[0] - view_wh[0] / 2, limits)


def highlight_level(im, percentile=99.0):
    """
    Brightness (0 to 1) of the brightest pixels, ignoring specular glints
    """
    a = image_to_array(im)[::4, ::4].mean(axis=2)
    return float(np.percentile(a, percentile))


def choose_exposure(exposures):
    """
    The brightest point's, but a glint can't darken the rest by more than half
    exposures: per point, highlights at METER_TARGET
    """
    return max(min(exposures), statistics.median(exposures) / 2)
