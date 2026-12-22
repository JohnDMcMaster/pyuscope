"""Hardware/GUI facade used by Calibration.collect()."""

import contextlib
import time

from uscope.imager.properties import CAMERA_AUTO_EXPOSURE


class CalContext:
    def __init__(self,
                 plugin=None,
                 microscope=None,
                 log=None,
                 quality="quick",
                 prompt_fn=None,
                 progress_fn=None,
                 options=None,
                 xy_sleep=0.0):
        self.plugin = plugin
        # {calibration name: {option key: value}}
        self.options = options or {}
        # Seconds wait_xy_sleep() sleeps after a critical XY move. CalSession
        # turns it off for calibrations without Calibration.xy_sleep
        self.xy_sleep = float(xy_sleep or 0.0)
        self.xy_sleep_enabled = True
        if microscope is None and plugin is not None:
            microscope = plugin.session.microscope
        self.microscope = microscope
        self.log = log or (plugin.log if plugin is not None else print)
        self.quality = quality
        self.prompt_fn = prompt_fn
        self.progress_fn = progress_fn
        self.origin = None

    def option(self, cal_name, key, default=None):
        return self.options.get(cal_name, {}).get(key, default)

    def can_image(self):
        return self.plugin is not None

    def check_running(self):
        if self.plugin is not None:
            self.plugin.check_running()

    def sleep(self, t):
        if self.plugin is not None:
            self.plugin.sleep(t)
        else:
            time.sleep(t)

    def progress(self, frac, text):
        self.log(text)
        if self.progress_fn:
            self.progress_fn(frac, text)

    def prompt(self, title, text, buttons=("OK", "Skip")):
        """Block until the user answers. Returns the chosen button label."""
        if self.prompt_fn:
            return self.prompt_fn(title, text, buttons)
        self.log("%s: %s" % (title, text))
        self.sleep(3)
        return buttons[0]

    def confirm_clear(self, seconds=5):
        ans = self.prompt("Clear the area",
                          "Make sure the stage path is clear, then continue.",
                          buttons=("Continue", "Cancel"))
        if ans == "Cancel":
            raise RuntimeError("User cancelled")
        if seconds:
            self.sleep(seconds)

    def pos(self):
        return self.plugin.pos()

    def move_absolute(self, pos, block=True):
        self.plugin.move_absolute(pos, block=block)

    def move_relative(self, pos, block=True):
        self.plugin.move_relative(pos, block=block)

    def image(self, **kwargs):
        return self.plugin.image(**kwargs)

    def image_captured(self, **kwargs):
        return self.plugin.image_captured(**kwargs)

    def xy_sleep_active(self):
        """XY sleep seconds applied to the running calibration"""
        return self.xy_sleep if self.xy_sleep_enabled else 0.0

    def wait_xy_sleep(self):
        """
        Calibration suite delay: sleep xy_sleep seconds
        Independent of the motion / imaging delays (kinematics), which still
        apply. Call after the XY move a measurement depends on, before
        wait_imaging_ok() / image() so their frame flush comes after
        """
        t = self.xy_sleep_active()
        if t > 0:
            self.sleep(t)

    def autofocus(self, block=True):
        self.plugin.autofocus(block=block)

    def backlash_disable(self):
        self.plugin.backlash_disable()

    def backlash_enable(self):
        self.plugin.backlash_enable()

    def backlash_compensation(self):
        """Per axis compensation direction (-1, 0, +1), {} if not configured"""
        try:
            if self.plugin is not None:
                return self.plugin.motion().backlash_compensation()
            return self.microscope.motion.backlash_compensation()
        except Exception:
            return {}

    def backlash(self):
        """Per axis backlash (mm) compensation moves by, {} if unknown"""
        try:
            return self.microscope.usc.motion.backlash()
        except Exception:
            return {}

    def approach(self):
        """
        Per axis direction moves finish in with backlash compensation
        (-1 / +1), 0 if the axis isn't compensated
        """
        comp = self.backlash_compensation()
        backlash = self.backlash()
        return {
            axis: (comp.get(axis) or 0) if backlash.get(axis) else 0
            for axis in "xyz"
        }

    def stage_origin(self):
        """Image orientation vs the stage, as the planner: "ll" or "ul" """
        try:
            return self.microscope.usc.motion.origin()
        except Exception:
            return "ll"

    def objective_config(self):
        if self.plugin is not None:
            return self.plugin.get_objective_config()
        name = None
        try:
            name = self.microscope.get_active_objective()
        except Exception:
            name = None
        if not name:
            return None
        return self.microscope.get_objectives().get_config(name)

    def active_objective(self):
        if self.plugin is not None:
            return self.plugin.get_active_objective()
        return self.microscope.get_active_objective()

    def select_objective(self, name):
        if self.plugin is not None:
            self.plugin.set_active_objective(name)
        else:
            self.microscope.set_active_objective(name)

    def objectives(self):
        if self.plugin is not None:
            return self.plugin.get_objectives_config()
        return self.microscope.get_objectives().get_full_config()

    def capture_format(self):
        if self.plugin is None:
            return None
        try:
            return self.plugin.imager_get_capture_format()
        except Exception:
            return None

    def set_capture_format(self, fmt):
        if fmt:
            self.plugin.imager_set_capture_format(fmt)

    def crop_enabled(self):
        return self.plugin.imager_get_crop_enabled()

    def set_crop_enabled(self, enabled):
        self.plugin.imager_set_crop_enabled(enabled)

    def imager_wh(self):
        try:
            return self.microscope.usc.imager.raw_wh()
        except Exception:
            return None

    def resolutions(self):
        """Selectable camera resolutions [(w, h)], empty if it can't be changed"""
        return self.plugin.imager_get_resolutions()

    def resolution_selection(self):
        """Argument for set_resolution() that goes back to the current state"""
        return self.plugin.imager_get_resolution_selection()

    def set_resolution(self, wh):
        self.plugin.imager_set_resolution(wh)

    def has_z(self):
        try:
            return self.microscope.has_z()
        except Exception:
            return False

    def motion_epsilon(self):
        try:
            return self.microscope.motion.epsilon()
        except Exception:
            return {"x": 0.001, "y": 0.001, "z": 0.001}

    def save_origin(self):
        self.origin = self.pos()
        return self.origin

    def restore_origin(self):
        if self.origin is None:
            return
        try:
            # A move to where the stage already is can still do a backlash
            # take up move: don't move calibrations that never moved
            pos = self.pos()
            epsilon = self.motion_epsilon()
            moved = {
                axis: val
                for axis, val in self.origin.items()
                if axis not in pos
                or abs(pos[axis] - val) > epsilon.get(axis, 0.001)
            }
            if moved:
                self.move_absolute(moved)
        except Exception:
            self.log("WARNING: failed to restore origin")

    def wait_imaging_ok(self):
        if self.plugin is not None:
            self.plugin.wait_imaging_ok()

    def set_exposure(self, value):
        self.plugin.imager().set_exposure(value)

    def get_exposure(self):
        try:
            cap = self.plugin.image_captured(mode="raw")
            return cap.exposure()
        except Exception:
            try:
                return self.plugin.imager().get_exposure_cache()
            except Exception:
                return None

    def exposure(self):
        """Current exposure setting (camera units, typically us) or None"""
        try:
            return self.plugin.imager_get_exposure()
        except Exception:
            return None

    def exposure_range(self):
        """(min, max) exposure setting or None if unknown"""
        try:
            props = self.plugin.session.imager_properties
            pconfig = props.get_property_config(
                props.get_exposure_disp_property())
            return pconfig["min"], pconfig["max"]
        except Exception:
            return None

    def get_auto_exposure(self):
        """True / False or None if not supported"""
        try:
            return self.plugin.imager_get_auto_exposure()
        except Exception:
            return None

    def set_auto_exposure(self, enabled):
        self.plugin.imager_set_auto_exposure(enabled)

    @contextlib.contextmanager
    def camera_auto_exposure_off(self):
        """The camera's own auto exposure off within the block, then back"""
        props = self.get_disp_properties() or {}
        names = [n for n in CAMERA_AUTO_EXPOSURE if props.get(n)]
        for name in names:
            self.log("Holding %s off" % (name, ))
            self.set_disp_property(name, False)
        try:
            yield
        finally:
            for name in names:
                self.set_disp_property(name, True)

    def set_disp_property(self, name, value):
        self.plugin.imager_set_disp_property(name, value)

    def get_disp_properties(self):
        try:
            return self.plugin.imager_get_disp_properties()
        except Exception:
            return {}

    def show_image(self, im, title="Image"):
        if self.plugin is not None:
            self.plugin.show_image(im, title=title)
