"""
Automatic die (chip) panorama setup

Start with the die lower left corner in view: loosely in focus with the die
in the upper right part of the image and substrate in the lower left
The script then:
-Walks the die bottom and left edges to find the lower right and upper left corners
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
    image_to_array,
    predict_ur,
    scan_corners,
    ur_outside,
    xy3p_corners,
)
from uscope.imager.autofocus import AutoStacker
from uscope.planner.planner_util import microscope_to_planner_config

from PIL import Image
import datetime
import json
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
            corners = find_die(self.observe,
                               (start["x"], start["y"]),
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
