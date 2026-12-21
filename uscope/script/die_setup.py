"""
Automatic die (chip) panorama setup

Start with the die lower left corner in view: loosely in focus with the die
in the upper right part of the image and substrate in the lower left
The script then:
-Finds the lower left corner
-Finds the lower right and upper left corners. Either:
    -Mosaic: images the die at low resolution with fast pushbroom sweeps
        (uscope/pushbroom.py) for rough corners, then measures each corner
        from a still view. Falls back to walking the edge
    -Walk: steps along the die bottom and left edges
-Adds a border around the die (default 20% of the view)
-Samples exposure around the die and locks the median: camera auto exposure
 then metered so the die highlights are at METER_TARGET
-Autofocuses each XY3P corner
-Fills in the XY3P corners and optionally starts the scan

The die may be slightly rotated / skewed: XY3P scans a parallelogram

Every view and its die mask are saved to <data dir>/die_setup/<date> by default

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
    image_to_array,
    predict_ur,
    refine_corner,
    rough_corners,
    scan_corners,
    ur_outside,
    walk_edge,
    xy3p_corners,
)
from uscope.imager.autofocus import AutoStacker
from uscope.microscope import MicroscopeStop, StopEvent
from uscope.minimap import Minimap
from uscope.planner.planner_util import microscope_to_planner_config
from uscope import pushbroom

from PIL import Image
import datetime
import json
import math
import numpy as np
import os
import statistics
import time

# label => (distance multiplier, step multiplier) as the Imager tab Stacking modes
STACK_MODES = {
    "None": None,
    "Die normal": (1, 1),
    "Die double distance": (2, 2),
    "Die double steps": (1, 2),
}

# Exposure sampling puts the highlights (see highlight_level()) here
METER_TARGET = 0.8

SEARCH_MOSAIC = "Mosaic, then measure corners"
SEARCH_WALK = "Walk edges"
# Mosaic map pixels per field of view and die_finder analysis block size:
# 64 blocks per view as a full resolution view
MOSAIC_FOV_PIX = 256
MOSAIC_BLOCK = 4
# Sweep speed (fields of view / sec): faster blurs the die texture
MOSAIC_FOVS = 4.0
# Row overlap (fraction of view)
MOSAIC_OVERLAP = 0.05
# A row with less die than this (fraction of blocks) is past the top edge
# Rows inside the die are mostly die: climb rows about 2/3, fill rows more
# Substrate past the die may have debris / other parts that classify as die
MOSAIC_DIE_MIN = 0.25
# Climb rows: die left edge further than this (views) from the row below's
# isn't the die's
MOSAIC_LEFT_JUMP = 0.5
# Climb rows this many views apart
MOSAIC_CLIMB = 3
# Edge sample window (blocks): less than the substrate imaged past an edge
MOSAIC_EDGE_WINDOW = 8
# Edge line fit inlier distance (blocks)
MOSAIC_FIT_TOL = 1.5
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
                "values": ["Sample median", "Sample minimum", "Keep current"],
                "default": "Sample median",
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
                "default": "Yes",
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
        self.debug_dir = None
        self.views = 0
        # Imaging state to put back on failure / STOP, see restore_exposure()
        self.exposure_restore = None

    def fail(self, message):
        self.error = message
        super().fail(message)

    def planner_set_xy3p_corners(self, corners):
        super().planner_set_xy3p_corners(corners)
        self.corners = {name: dict(pos) for name, pos in corners.items()}
        self.objective = self.get_active_objective()

    def log(self, s):
        super().log(s)
        if self.debug_dir:
            with open(os.path.join(self.debug_dir, "log.txt"), "a") as f:
                f.write(str(s) + "\n")

    def run_test(self):
        vals = self.get_input()
        self.has_z = self.session.microscope.has_z()
        self.refocus_views = vals["refocus_views"] if self.has_z else 0
        if vals.get("save_debug", "Yes") == "Yes":
            self.debug_dir = os.path.join(
                self.session.microscope.usc.bc.get_data_dir(), "die_setup",
                datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S"))
            os.makedirs(self.debug_dir, exist_ok=True)
            self.log("Die setup: saving debug images to %s" % self.debug_dir)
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
        auto_exposure = self.imager_get_auto_exposure()
        self.exposure_restore = {
            "auto": auto_exposure,
            "exposure": self.imager_get_exposure(),
        }
        if auto_exposure:
            self.log("Locking exposure for the edge search")
            self.imager_set_auto_exposure(False)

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
            self.sample_exposure(positions, corners,
                                 vals["exposure"] == "Sample minimum")
        elif self.exposure_restore["auto"]:
            self.log(
                "WARNING: auto exposure left off; panoramas need a fixed exposure"
            )
        # Intentional from here on: don't turn auto exposure back on
        self.exposure_restore = None

        if self.has_z:
            z = start["z"]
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
        if restore["auto"]:
            self.imager_set_auto_exposure(True)
        elif restore["exposure"] is not None:
            # Exposure sampling may have been interrupted
            self.imager_set_exposure(restore["exposure"])

    def observe(self, center):
        self.move_absolute({"x": float(center[0]), "y": float(center[1])})
        self.views += 1
        if self.refocus_views > 0 and self.views % self.refocus_views == 0:
            self.autofocus_here()
        im = self.image()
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
        rough = None
        try:
            rough = self.mosaic(ll, view_wh, vals["max_size"])
        except DieFindError as e:
            self.log("WARNING: mosaic failed, walking the edges: %s" % (e, ))
        corners = {"ll": ll}
        for corner, direction in (("lr", xdir), ("ul", ydir)):
            c = None
            if rough is not None:
                self.log("Measuring the %s corner" % corner)
                if self.refocus_views > 0:
                    pos = {
                        "x": float(rough[corner][0]),
                        "y": float(rough[corner][1])
                    }
                    seed = self.nearest_focus(pos)
                    if seed is not None:
                        pos["z"] = seed
                    self.move_absolute(pos)
                    self.autofocus_here()
                try:
                    c = refine_corner(self.observe,
                                      rough[corner],
                                      corner,
                                      view_wh,
                                      log=self.log)
                    self.log("  %s corner at %0.4f, %0.4f" %
                             (corner, c[0], c[1]))
                except DieFindError as e:
                    self.log("WARNING: %s, walking the edge" % (e, ))
            if c is None:
                c = walk_edge(self.observe, ll, direction, corner, view_wh,
                              vals["step"], vals["max_size"], self.log)
            corners[corner] = c
        return corners

    def mosaic(self, ll, view_wh, max_size):
        """
        Pushbroom the die edges at map resolution, then fit them
        -bottom: one row centered on ll, max_size wide. Trains the classifier
            and finds the die's x extent
        -climb: narrow rows up the left edge, MOSAIC_CLIMB views apart,
            until one has no die
        -fill: full width rows from the last climb row with die up past
            the top edge
        Returns rough_corners()
        """
        fov_w, fov_h = view_wh
        mm_per_pix = fov_w / MOSAIC_FOV_PIX
        motion = self.session.motion_thread.motion
        direction = pushbroom.sweep_direction(motion)
        velocity = pushbroom.sweep_velocity(motion, fov_w, MOSAIC_FOVS)
        limits = motion.get_soft_limits() or {}
        mins = limits.get("mins", {})
        maxs = limits.get("maxs", {})

        def make_row(kind, y, xa, xb):
            # Frame centers covering [xa, xb], within the soft limits
            ca = max(xa + fov_w / 2, mins.get("x", -float("inf")))
            cb = min(xb - fov_w / 2, maxs.get("x", float("inf")))
            if ca > cb:
                ca = cb = (ca + cb) / 2
            start, end = (ca, cb) if direction > 0 else (cb, ca)
            return {
                "kind": kind,
                "y": y,
                "start": start,
                "end": end,
                "xa": ca - fov_w / 2,
                "xb": cb + fov_w / 2,
            }

        step = fov_h * (1 - MOSAIC_OVERLAP)
        climb = MOSAIC_CLIMB * fov_h
        y_max = ll[1] + max_size + fov_h
        rows = [
            make_row("bottom", ll[1], ll[0] - fov_w, ll[0] + max_size + fov_w)
        ]
        layer = Minimap(mm_per_pix, max_bytes=None)
        points = {"bottom": [], "top": [], "left": [], "right": []}
        state = {
            "classifier": None,
            # Die x extent in the bottom row
            "x": None,
            # Last climb row with die and its die left edge
            "die_y": None,
            "left": None,
            # A fill row had die / the die_y row was filled
            "fill_die": False,
            "refilled": False,
        }
        window = MOSAIC_EDGE_WINDOW

        def add_points(obs, sides):
            for side in sides:
                points[side].append(obs.edge_points(side, window=window))

        def next_row(kind, y, xa, xb):
            if y > y_max:
                raise DieFindError("Die taller than %0.1f mm" % max_size)
            rows.append(make_row(kind, y, xa, xb))

        def fill_row(y):
            next_row("fill", y, state["x"][0] - fov_w, state["x"][1] + fov_w)

        def on_row(result):
            self.check_running()
            self.log("  " + result["log"])
            for small, x, y in result["pastes"]:
                layer.paste(small, x, y)
            row = result["row"]
            kind = row["kind"]
            if state["classifier"] is None:
                # Classifier trained on mosaic pixels: same blur / scale as the rows
                train = self.mosaic_observation(layer, ll[0] - fov_w / 2,
                                                ll[1] - fov_h / 2,
                                                ll[0] + fov_w / 2,
                                                ll[1] + fov_h / 2, None)
                state["classifier"] = train.classifier
                self.log("  mosaic classifier separation %0.1f" %
                         (train.classifier.separation, ))
                if train.classifier.separation < MOSAIC_MIN_SEPARATION:
                    raise DieFindError(
                        "mosaic doesn't separate die from substrate")
            obs = self.mosaic_observation(layer, row["xa"],
                                          row["y"] - fov_h / 2, row["xb"],
                                          row["y"] + fov_h / 2,
                                          state["classifier"])
            xr = obs.die_x_range()
            # Bottom row: the die is half the row at most and may be narrow
            empty = xr is None or (kind != "bottom" and
                                   obs.die_fraction() < MOSAIC_DIE_MIN)
            if kind == "climb" and not empty and abs(
                    xr[0] - state["left"]) > MOSAIC_LEFT_JUMP * fov_w:
                empty = True
            self.log("  %s row y %0.3f: die fraction %0.3f, x %s%s" %
                     (kind, row["y"], obs.die_fraction(), "none" if xr is None
                      else "%0.3f to %0.3f" % xr, ", no die" if empty else ""))
            if kind == "bottom":
                if empty:
                    raise DieFindError("No die in the bottom mosaic row")
                self.save_mosaic_mask(obs, "mosaic_bottom")
                add_points(obs, ("bottom", "left", "right"))
                state["x"] = xr
            elif kind == "climb" and not empty:
                add_points(obs, ("left", ))
            elif kind == "fill" and not empty:
                state["fill_die"] = True
            if kind in ("bottom", "climb") and not empty:
                state["die_y"] = row["y"]
                state["left"] = xr[0]
                next_row("climb", row["y"] + climb, xr[0] - fov_w,
                         xr[0] + 2 * fov_w)
            elif kind == "climb":
                # Top edge is between the last climb row with die and this one
                fill_row(state["die_y"] + step)
            elif not empty:
                fill_row(row["y"] + step)
            elif not state["fill_die"] and not state["refilled"]:
                # Top edge is in the last climb row with die: image it full width
                state["refilled"] = True
                fill_row(state["die_y"])
            else:
                return False
            return True

        args = {
            "rows": rows,
            "direction": direction,
            "velocity": velocity,
            "mm_per_pix": mm_per_pix,
            "downscaler": layer,
            "x_view": fov_w,
            "latency": self.session.usc.imager.frame_latency(),
        }
        tstart = time.time()
        self.log("Mosaic: %0.3f mm/s, %0.4f mm/pix" % (velocity, mm_per_pix))
        se = StopEvent(self.session.microscope)
        try:
            pushbroom.Sweeper(self.session, args,
                              log=self.log).run(se, on_row)
        except MicroscopeStop:
            self.check_running()
            raise
        finally:
            self.save_mosaic(layer)
        fills = [row for row in rows if row["kind"] == "fill"]
        top = self.mosaic_observation(
            layer, min(row["xa"] for row in fills),
            min(row["y"] for row in fills) - fov_h / 2,
            max(row["xb"] for row in fills),
            max(row["y"] for row in fills) + fov_h / 2, state["classifier"])
        self.save_mosaic_mask(top, "mosaic_top")
        add_points(top, ("top", "left", "right"))
        self.log("Mosaic: %u rows in %0.1f s" % (len(rows),
                                                time.time() - tstart))
        rough = rough_corners(
            {side: np.concatenate(pts)
             for side, pts in points.items()},
            tol=MOSAIC_FIT_TOL * MOSAIC_BLOCK * mm_per_pix)
        for corner in ("ll", "lr", "ul", "ur"):
            self.log("  rough %s: %0.4f, %0.4f" %
                     (corner, rough[corner][0], rough[corner][1]))
        return rough

    def mosaic_observation(self, layer, x0, y0, x1, y1, classifier):
        """
        Observation of the mosaic stage area (x0, y0) to (x1, y1)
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
                           min_rel_scale=MOSAIC_MIN_REL_SCALE)

    def save_mosaic(self, layer):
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
            json.dump({
                "x0": x0,
                "y0": y0,
                "mm_per_pix": layer.mm_per_pix
            }, f)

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

    def wait_auto_exposure(self, timeout=15.0, tolerance=0.03, samples=3):
        """
        Return the exposure once auto exposure stops changing
        """
        history = []
        tstart = time.time()
        while time.time() - tstart < timeout:
            self.sleep(0.5)
            history.append(self.imager_get_exposure())
            recent = history[-samples:]
            if len(recent) == samples and max(recent) <= min(recent) * (
                    1 + tolerance):
                break
        else:
            self.log("  WARNING: auto exposure didn't settle")
        return history[-1]

    def sample_exposure(self, positions, corners, use_min):
        if self.imager_get_auto_exposure() is None or self.imager_get_exposure(
        ) is None:
            self.log("Camera has no auto exposure: keeping current exposure")
            return
        ur = predict_ur(positions_xy(positions))
        center = (corners["lr"] + corners["ul"]) / 2
        points = [positions[k] for k in ("ll", "lr", "ul")]
        points += [{
            "x": float(ur[0]),
            "y": float(ur[1])
        }, {
            "x": float(center[0]),
            "y": float(center[1])
        }]
        self.log("Sampling exposure at %u points" % len(points))
        exposures = []
        self.imager_set_auto_exposure(True)
        try:
            for pos in points:
                self.move_absolute(pos)
                ae = self.wait_auto_exposure()
                # Camera auto exposure targets vary (ex: HY-800B UVC: highlights
                # at half scale). Use it as a starting point and meter the
                # highlights to METER_TARGET assuming a linear response
                bright = highlight_level(self.image())
                exposure = ae * METER_TARGET / max(bright, 0.01)
                self.log("  %s: auto exposure %s, highlights %0.2f => %0.1f" %
                         (self.position_format(pos), ae, bright, exposure))
                exposures.append(exposure)
        finally:
            self.imager_set_auto_exposure(False)
        if use_min:
            exposure = min(exposures)
        else:
            exposure = statistics.median(exposures)
        exposure = max(1, int(round(exposure)))
        self.log("Locking exposure at %s (range %0.1f to %0.1f)" %
                 (exposure, min(exposures), max(exposures)))
        self.imager_set_exposure(exposure)

    def ask_scan(self, vals, objective, positions, scan):
        stack = STACK_MODES[vals["stacking"]]
        drift = bool(stack) and vals["drift"] == "Yes" and self.has_z
        text = "XY3P corners are set. Start the scan now?"
        text += "\n\nFocus stacking: %s" % vals["stacking"]
        if stack:
            text += "\nStack drift correction: %s" % ("Yes"
                                                      if drift else "No")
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
        ret = self.run_planner_hconfig({
            "pconfig": pconfig,
            "out_dir_config": {
                "dt_prefix": True,
                "user_basename": vals["name"] or "die",
            },
        })
        self.log("Scan result: %s" % (ret.get("result"), ))
        if ret.get("result") != "ok":
            self.fail("Scan failed")


def highlight_level(im, percentile=99.0):
    """
    Brightness (0 to 1) of the brightest pixels, ignoring specular glints
    """
    a = image_to_array(im)[::4, ::4].mean(axis=2)
    return float(np.percentile(a, percentile))


def positions_xy(positions):
    return {
        k: np.array((v["x"], v["y"]))
        for k, v in positions.items()
    }
