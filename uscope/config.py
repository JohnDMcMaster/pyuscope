#!/usr/bin/env -S uv run
import copy
import json
import json5
import os
from collections import OrderedDict
from uscope.util import writej, readj
from pathlib import Path
from uscope import config_layers
import shutil
import subprocess
'''
There is a config directory with two primary config files:
-microscope.j5: inherent config that doesn't really change
-imager_calibration.j5: for different modes (ex: w/ and w/o polarizer)



A few general assumptions:
-Camera is changed rarely.  Therefore only one camera per config file
-Objectives are changed reasonably often
    They cannot changed during a scan
    They can be changed in the GUI
'''
"""
defaults = {
    "out_dir": "out",
    "imager": {
        "hal": 'mock',
        "snapshot_dir": "snapshot",
        "width": 3264,
        "height": 2448,
        "scalar": 0.5,
    },
    "motion": {
        # Good for testing and makes usable to systems without CNC
        "hal": "mock",
        "startup_run": False,
        "startup_run_exit": False,
        "overwrite": False,
        "backlash": 0.0,
    }
}
"""

# microscope.j5
usc = None
"""
Calibration broken out into separate file to allow for easier/safer frequent updates
Ideally we'd also match on S/N or something like that
"""


def find_panotools_exe(config, configk, exe_name, flatpak_name):
    exe = config.get(configk)
    if exe is not None:
        return tuple(exe)

    if 1:
        exe = shutil.which(exe_name)
        if exe is not None:
            return (exe, )

    # flatpak run --command=enfuse net.sourceforge.Hugin --help
    # bwrap: execvp align_image_stackD: No such file or directory
    # bad command => returns 1
    # good command => returns 0
    command = [
        "flatpak", "run", f"--command={flatpak_name}", "net.sourceforge.Hugin",
        "--help"
    ]
    try:
        process = subprocess.Popen(command,
                                   stderr=subprocess.PIPE,
                                   stdout=subprocess.PIPE)
        _stdout, _stderr = process.communicate()
        exit_code = process.wait()
        if exit_code == 0:
            return ("flatpak", "run", "--filesystem=host",
                    f"--command={flatpak_name}", "net.sourceforge.Hugin")
    except (OSError, subprocess.SubprocessError):
        pass
    return None


class SystemNotFound(Exception):
    pass


class USCImager:
    """
    Rough pipeline for typical Touptek camera:
    -Set esize + w/h to configure sensor size
    -Optionally set crop to reduce the incoming image size
    -scalar to reduce output width/height
    """

    valid_keys = {"source", "width", "height", "crop"}

    def __init__(self, j=None, microscope=None):
        """
        j: usj["imager"]
        """
        self.j = j
        self.microscope = microscope
        #if not "width" in j or not "height" in j:
        #    raise ValueError("width/height required")
        # Set by the video pipeline (Argus can override imager.format)
        self.active_capture_format = None
        # False: ignore the configured crop (camera ROI), use the full sensor
        # Runtime only, see SessionGeometry.set_crop_enabled()
        self.crop_enabled = True
        self._crop_pixels_hinted = False
        self.cache_constants()

    def cache_constants(self):
        # More of a hard real time constant
        # Something is wrong if this is exceeded
        self._snapshot_timeout = self.microscope.bc.timeout_scalar_scale(3.0)
        # If processing gets expensive or backs up this could get high
        # Maybe this should be set to a high value
        # However planner etc relies on this running relatively quickly
        self._processing_timeout = self.microscope.bc.timeout_scalar_scale(5.0)

    def snapshot_timeout(self):
        return self._snapshot_timeout

    def processing_timeout(self):
        return self._processing_timeout

    def frame_latency(self):
        """
        Seconds from exposure until a frame reaches the capture sink
        Places frames taken while moving (ex: minimap pushbroom explore)
        A pushbroom fits this per row: this is the starting guess / fallback
        """
        return float(self.j.get("frame_latency", 0.2))

    def source(self):
        return self.j.get("source", "auto")

    def model(self):
        """
        Optional expected camera model, ex: toupcamsrc model-name
        Case insensitive substring match. Only used to warn on a mismatch
        """
        return self.j.get("model")

    def v4l2_name(self):
        return self.j.get("v4l2_name")

    def native_wh(self):
        """
        The largest possible sensor resolution
        Camera max if probed (see gst_toupcamsrc resolution), else
        microscope.j5 native_width/height, else width/height
        Following are not applied yet: crop, scaling
        """
        valw = self.j.get("native_width", self.j.get("width"))
        valh = self.j.get("native_height", self.j.get("height"))
        if valw is None or valh is None:
            raise Exception(
                "imager native size unknown: missing native_width/height and width/height"
            )
        return int(valw), int(valh)

    def authored_wh(self):
        """
        Resolution microscope.j5 pixel values (ex: crop_pixels, um_per_pixel_raw_1x)
        and calibrations predating runtime resolution selection were made at:
        width/height as written in microscope.j5, else native
        """
        if "config_wh" in self.j:
            wh = self.j["config_wh"]
        else:
            wh = (self.j.get("width"), self.j.get("height"))
        if not wh or wh[0] is None or wh[1] is None:
            return self.native_wh()
        return int(wh[0]), int(wh[1])

    def raw_wh(self):
        """
        The selected sensor size before any processing
        Following are not applied yet: crop, scaling
        Some sources (ex: gst-toupcamsrc) fill this in from the camera if not configured
        """
        if "width" not in self.j or "height" not in self.j:
            raise ValueError(
                "imager width/height: not configured and not yet detected from camera"
            )
        w = int(self.j['width'])
        h = int(self.j['height'])
        return w, h

    def cropped_wh(self):
        """
        The intended w/h after expected crop (if any) is applied
        Usually we use the full sensor but sometimes its cropped
        Scaling, if any, is not yet applied
        (ex: if too large a sensor is used)
        """
        w, h = self.raw_wh()

        crop = self.crop_tblr()
        if crop:
            w = w - crop["left"] - crop["right"]
            h = h - crop["top"] - crop["bottom"]

        if w <= 0 or h <= 0:
            raise ValueError("Bad cropped w/h")
        return w, h

    def crop_tblr(self, nominal=False):
        """
        Crop properties in pixels at the current raw resolution
        Intended for gstreamer "videocrop"
        top/bottom/left/right
        nominal: ignore the calibration store (microscope.j5 value only)

        Returns either None (no crop or crop_enabled is False) or a dict with 4 keys
        """
        from uscope.imager import crop
        if not self.crop_enabled and not nominal:
            return None
        fractions = self.crop_fractions(nominal=nominal)
        if fractions is None:
            return None
        ret = crop.fractions_to_pixels(fractions,
                                       self.raw_wh(),
                                       even=self.crop_even())
        if crop.is_zero(ret):
            return None
        return ret

    def crop_even(self):
        """
        Raw (bayer) captures are cropped by an even number of pixels per side
        so that the bayer pattern doesn't change with the crop
        """
        from uscope.imager import pixel_format
        return pixel_format.is_raw(self.active_format())

    def crop_fractions(self, nominal=False):
        """
        Crop as fractions of the raw image: {"top", "bottom", "left", "right"} or None
        Precedence:
        -Calibration store imager.crop_fractions scoped to the active objective
         and / or the current resolution, most specific first
        -Calibration store imager.crop_fractions without scope (default)
        -microscope.j5 crop_fractions (or legacy crop_pixels)
        nominal: ignore the calibration store (microscope.j5 value only)
        """
        from uscope.cal.store import _cal_store
        from uscope.imager import crop
        store = _cal_store(self.microscope)
        if store and not nominal:
            scope = {}
            try:
                obj = self.microscope.get_active_objective()
                if obj:
                    scope["objective"] = obj
            except Exception:
                pass
            # Modes of a different aspect may see a different part of the
            # sensor: Usable sensor area can measure each one
            if "width" in self.j and "height" in self.j:
                scope["wh"] = list(self.raw_wh())
            entry = store.get("imager.crop_fractions", scope)
            if entry is not None:
                return crop.validate_fractions(entry.value)
        assert not "crop" in self.j, "Obsolete crop in config. Please update to crop_fractions"
        tmp = self.j.get("crop_fractions")
        if tmp:
            if self.j.get("crop_pixels"):
                raise ValueError(
                    "imager: specify crop_fractions or crop_pixels, not both")
            return crop.validate_fractions(tmp)
        tmp = self.j.get("crop_pixels")
        if tmp:
            wh = self.authored_wh()
            ret = crop.pixels_to_fractions(tmp, wh)
            if not self._crop_pixels_hinted:
                self._crop_pixels_hinted = True
                print(
                    "NOTE: microscope.j5 imager.crop_pixels is deprecated. Use crop_fractions: %s (%ux%u)"
                    % (ret, wh[0], wh[1]))
            return ret
        return None

    def final_wh(self):
        """
        Final expected width and height in pixels
        Should be the same for snapshots and scans
        """
        crop = self.crop_tblr() or {}
        width, height = self.raw_wh()
        width -= crop.get("left", 0) + crop.get("right", 0)
        height -= crop.get("top", 0) + crop.get("bottom", 0)
        width *= self.scalar()
        height *= self.scalar()
        width = int(width)
        height = int(height)
        return width, height

    def source_properties(self):
        """
        A dict of configuration specific parameters to apply to the imager
        Usually these are gstreamer properties
        ex: use this to set hflip
        """
        return self.j.get("source_properties", {})

    def capture_format(self):
        """
        Default pixel format to negotiate with the camera
        gstreamer video/x-raw format string, see uscope.imager.pixel_format
            RGB: 8 bit RGB (default)
            ARGB64: 16 bit RGB
            GRAY16_LE: 16 bit sensor raw (bayer mosaic)
            GRAY8: 8 bit sensor raw
        Only supported by some sources (ex: gst-toupcamsrc)
        Argus can override this at runtime (Video => Capture format)
        """
        from uscope.imager import pixel_format
        return pixel_format.validate(
            self.j.get("format", pixel_format.DEFAULT_FORMAT))

    def active_format(self):
        """
        Pixel format frames are being captured in
        Sources that can't select it (ex: v4l2) are 8 bit RGB once decoded
        """
        return self.active_capture_format or self.capture_format()

    def source_properties_mod(self):
        """
        A way to change ranges based on application specific environments
        ex: can limit exposure range to something you like better

        "source_properties_mod": {
            //In us. Can go up to 15 sec which is impractical for typical usage
            "expotime": {
                "max": 200000
            },
        },
        """
        return self.j.get("source_properties_mod", {})

    def scalar(self):
        """
        Scale image by given factor
        Ex: a 640x480 image (after crop) with scalar 0.5 will be output 320x240
        A return value of None is equivalent to 1.0
        """
        return float(self.j.get("scalar", 1.0))

    def save_extension(self):
        """
        Used by PIL to automagically save files

        Used by:
        -Planner output
        -Argus snapshot
        """
        return self.j.get("save_extension", ".jpg")

    def save_quality(self):
        """
        When .jpg output, determines the saved compression level

        Used by:
        -Planner output
        -Argus snapshot
        """
        return self.j.get("save_quality", 95)

    def ff_cal_fn(self):
        return os.path.join(self.microscope.usc.get_microscope_data_dir(),
                            "imager_calibration_ff.tif")

    def has_ff_cal(self):
        """Flat field and / or dark frame correction will be applied"""
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store:
            ff, ff_off, dark, _dark_off = self._illumination_entries(store)
            if ff is not None or dark is not None:
                return True
            if ff_off:
                return False
        return os.path.exists(self.ff_cal_fn())

    def _illumination_entries(self, store):
        """
        (flat field entry, flat field turned off,
         dark frame entry, dark frame turned off)
        Entries are None if missing or turned off (disabled)
        """
        scope = self._illumination_scope()
        ret = []
        for key in ("imager.illumination", "imager.dark"):
            entry = store.get(key, scope)
            off = entry is None and store.get(
                key, scope, include_disabled=True) is not None
            ret += [entry, off]
        return tuple(ret)

    def _illumination_scope(self):
        scope = {"pixel_format": self.active_format()}
        try:
            obj = self.microscope.get_active_objective()
            if obj:
                scope["objective"] = obj
        except Exception:
            pass
        try:
            scope["wh"] = list(self.raw_wh())
        except Exception:
            pass
        return scope

    def illumination_source(self):
        """Resolve (file, calibration key, omit dark) without loading pixels."""
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store:
            ff, ff_off, dark, dark_off = self._illumination_entries(store)
            for entry in (ff, dark):
                path = store.illumination_abspath(entry)
                if path and os.path.exists(path):
                    return path, entry.key, dark_off
            if ff_off:
                return None
        fn = self.ff_cal_fn()
        if os.path.exists(fn):
            return fn, "Legacy TIFF", False
        return None

    def illumination_tables(self):
        """
        Dark + gain + mask, or None. Store first, then legacy TIFF.
        Flat field and dark frame calibrations can each be turned off. The
        flat field tables include the dark frame they were applied with
        """
        from uscope.cal.analysis.illumination import IlluminationTables
        source = self.illumination_source()
        if source is None:
            return None
        path, _key, dark_off = source
        tables = IlluminationTables.get(path)
        return tables.without_dark() if dark_off else tables

    def response_entry(self):
        """Active imager.response calibration entry or None"""
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if not store:
            return None
        return store.get("imager.response",
                         {"pixel_format": self.active_format()})

    def software_white_balance(self):
        """
        Apply calibrated software white balance (imager.white_balance in the
        calibration store) to processed images (snapshots, scan tiles)
        Intended for cameras that can only do color temperature (ex: UVC)
        Has no effect until a white balance calibration is collected
        """
        return bool(self.j.get("software_white_balance", True))

    def white_balance_gains(self):
        """[r, g, b] software white balance gains or None"""
        if not self.software_white_balance():
            return None
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if not store:
            return None
        scope = {}
        try:
            obj = self.microscope.get_active_objective()
            if obj:
                scope["objective"] = obj
        except Exception:
            pass
        entry = store.get("imager.white_balance", scope)
        if entry is None or not isinstance(entry.value, dict):
            return None
        gains = entry.value.get("gains")
        if not gains or len(gains) != 3:
            return None
        return [float(g) for g in gains]

    def software_gain(self, nominal=False):
        """
        Scalar gain applied to processed images along with white balance
        Useful when the sensor gain range isn't enough (ex: low light IR)
        Calibration store imager.software_gain overrides the config value
        nominal: ignore the calibration store (microscope.j5 value only)
        """
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store and not nominal:
            entry = store.get("imager.software_gain")
            if entry is not None:
                return float(entry.value)
        return float(self.j.get("software_gain", 1.0))

    def videoflip_method(self):
        return self.j.get("videoflip_method", None)

    def frames_flip_method(self):
        """
        Flip already in frames from the imager (and calibrations made from them)
        Some imagers leave it to image processing, see SessionImager.FRAMES_FLIPPED
        """
        imager = getattr(self.microscope, "imager", None)
        if imager is not None and not getattr(imager, "FRAMES_FLIPPED", True):
            return None
        return self.videoflip_method()

    def bayer_pattern(self):
        """
        Optional override of the sensor's raw bayer pattern
        (row-major, as delivered by the gstreamer source, before crop / flip)
        One of RGGB, BGGR, GRBG, GBRG
        Normally detected from the camera; set this if detection is wrong
        """
        ret = self.j.get("bayer_pattern", None)
        if ret is None:
            return None
        ret = str(ret).upper()
        if ret not in ("RGGB", "BGGR", "GRBG", "GBRG"):
            raise ValueError("Invalid imager.bayer_pattern: %s" % (ret, ))
        return ret

    def cal_fn_data(self):
        return os.path.join(self.microscope.usc.get_microscope_data_dir(),
                            "imager_calibration.j5")

    def cal_fn_microscope(self):
        return os.path.join(self.microscope.usc.get_config_dir(),
                            "imager_calibration.j5")

    def cal_load(self, load_data_dir=True):

        def load_config(fn):
            try:
                if not fn:
                    return {}
                if not os.path.exists(fn):
                    return {}
                configj = readj(fn)
                configs = configj["configs"]
                config = configs["default"]
                #if source and config["source"] != source:
                #    raise ValueError("Source mismatches in config file")
                if "disp_properties" not in config:
                    raise ValueError("Old config format")
                return config["disp_properties"]
            except Exception as e:
                print("WARNING: Failed to load cal: %s" % (e, ))
                return {}

        # configs/microscope/ls-hvy-1/imager_calibration.j5
        microscopej = load_config(self.cal_fn_microscope())
        if not load_data_dir:
            return microscopej
        # Take defaults from dataj, the user directory
        # data/microscopes/ls-hvy-1/imager_calibration.j5
        dataj = load_config(self.cal_fn_data())
        for k, v in dataj.items():
            microscopej[k] = v
        return microscopej

    def cal_save_to_data(self, source, disp_properties, mkdir=False):
        if mkdir and not os.path.exists(self.microscope.bc.get_data_dir()):
            os.mkdir(self.microscope.bc.get_data_dir())
        jout = {
            "configs": {
                "default": {
                    "source": source,
                    "disp_properties": disp_properties
                }
            }
        }
        writej(self.cal_fn_data(), jout)

    def cal_update_data(self, source, disp_properties):
        """
        Merge disp_properties into the user (data dir) calibration
        Properties not given keep their saved value, if any
        """
        fn = self.cal_fn_data()
        merged = {}
        if os.path.exists(fn):
            try:
                merged = dict(
                    readj(fn)["configs"]["default"]["disp_properties"])
            except Exception as e:
                print("WARNING: Failed to load cal, overwriting: %s" % (e, ))
        merged.update(disp_properties)
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        self.cal_save_to_data(source=source, disp_properties=merged)

    def cal_remove_data(self):
        """
        Drop the user calibration: back to the microscope calibration
        """
        fn = self.cal_fn_data()
        if os.path.exists(fn):
            os.remove(fn)

    def native_pixel_pitch_um(self):
        """
        "pixel size" at max camera resolution
        The number you find in the datasheet
        Assumes square pixels
        Only used for checking calibration
        """
        return self.j.get("native_pixel_pitch_um")

    def hardware_resolution_scalar(self):
        """
        Scalar going from native pixel resolution to selected resolution
        Ex: native 1000 wide, but selected 500 wide
        Returns 0.5
        """
        native_w_pix, _native_h_pix = self.native_wh()
        this_w_pix, _this_h_pix = self.raw_wh()
        return this_w_pix / native_w_pix

    def authored_to_native_scalar(self):
        """
        Multiply a um / pixel value at authored_wh() to get native um / pixel
        """
        return self.authored_wh()[0] / self.native_wh()[0]


class USCMotion:

    def __init__(self, j=None, microscope=None):
        """
        j: usj["motion"]
        """
        self.j = j
        self.microscope = microscope
        # See set_axes() for more fine grained control
        # Usually this is a reasonable approximation
        # Iterate (list, dict, etc) to reserve for future metadata if needed
        self.axes_meta = OrderedDict([("x", {}), ("y", {}), ("z", {})])
        # hmm pconfig tries to overlay on USCMotion
        # not a good idea?
        # assert "hal" in self.j

    def format_position(self, axis, position, digit_spaces=True):
        """
        This was intended to be a simple way to display high precision numbers
        but is a bit of a mess

        Goals:
        -Allow displaying high precision measurements in an easy to to read way
        -Display rounded values to avoid precision floor() issues making inaccurate display
        """
        if self.j.get("z_format6") and axis == "z" or self.j.get(
                "xyz_format6"):
            if position >= 0:
                sign = "+"
            else:
                sign = "-"
            if digit_spaces:
                digit_space = " "
            else:
                digit_space = ""
            position = abs(position)
            whole = int(position)
            position3f = (position - whole) * 1000
            position3 = int(position3f)
            position6 = int(round((position3f - position3) * 1000))
            # Fixes when rounds up
            if position6 >= 1000:
                position6 -= 1000
                position3 += 1
                if position3 >= 1000:
                    position3 -= 1000
                    whole += 1
            return "%c%u.%03u%s%03u" % (sign, whole, position3, digit_space,
                                        position6)
        else:
            return "%0.3f" % position

    def format_positions(self, position):
        ret = ""
        for axis, this_pos in sorted(position.items()):
            if ret:
                ret += " "
            ret += "%c%s" % (axis.upper(),
                             self.format_position(
                                 axis, this_pos, digit_spaces=False))
        return ret

    def validate_axes_dict(self, axes):
        # FIXME
        pass

    def set_axes_meta(self, axes_meta):
        self.axes_meta = axes_meta

    def hal(self):
        """
        Which movement engine to use
        Sample values:
        grbl: use GRBL controller
        mock: use an emulatd controller

        Note: there is also a family of LinuxCNC (machinekit) HALs
        However they are not currently maintained / supported
        """
        ret = self.j["hal"]
        if ret not in ("mock", "grbl-ser", "lcnc-rpc", "lcnc-arpc", "lcnc-py",
                       "lcnc-rsh"):
            raise ValueError("Invalid hal: %s" % (ret, ))
        return ret

    def raw_scalars(self):
        """
        WARNING: this is without system specific tweaks applied

        Scale each user command by given amount when driven to physical system
        Return a dictionary, one key per axis, of the possible axes
        Or None if should not be scaled

        Ex GRBL controller with:
        "scalars": {
            "x": 4.0,
            "y": 4.0,
            "z": 20.0,
        GUI move x relative 2 => move GRBL x by 8
        GUI move z relative 3 => move GRBL x by 60
        """
        ret = self.j.get("scalars", {})
        self.validate_axes_dict(ret)
        return ret

    def backlash(self, nominal=False):
        """
        Return a dictionary, one key per known axis, of the possible axes
        Backlash ("slop") defines the amount of motion needed in one axis to engage motion
        if previously going the other direction
        nominal: ignore the calibration store (microscope.j5 value only)
        """
        default_backlash = 0.0
        backlash = self.j.get("backlash", {})
        ret = {}
        if backlash is None:
            pass
        elif type(backlash) in (float, int):
            default_backlash = float(backlash)
        elif type(backlash) in (dict, OrderedDict):
            for axis, v in backlash.items():
                ret[axis] = float(v)
        else:
            raise Exception("Invalid backlash: %s" % (backlash, ))

        # If axes are known validate and add defaults
        if self.axes_meta:
            # If axes were registered, set defaults
            for k in self.axes_meta:
                if not k in ret:
                    ret[k] = default_backlash

        self.validate_axes_dict(ret)
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store and not nominal:
            axes = list(ret.keys()) or ["x", "y", "z"]
            for axis in axes:
                entry = store.get("motion.backlash", {"axis": axis})
                if entry is not None:
                    ret[axis] = float(entry.value)
        return ret

    def backlash_compensation(self, nominal=False):
        """
        +1: move negative along axis then positive to final position
        0 => none
        -1: move positive along axis then negative to final position
        nominal: ignore the calibration store (microscope.j5 value only)
        """

        backlashes = self.backlash(nominal=nominal)

        default_comp = None
        backlash = self.j.get("backlash_compensation", {})
        ret = {}
        if backlash is None:
            pass
        elif type(backlash) is int:
            default_comp = backlash
            assert default_comp in (-1, +1), default_comp
        elif type(backlash) in (dict, OrderedDict):
            for axis, v in backlash.items():
                ret[axis] = int(v)
        else:
            raise Exception("Invalid backlash compensation: %s" % (backlash, ))

        # If axes are known validate and add defaults
        if self.axes_meta:
            # If axes were registered, set defaults
            for k in self.axes_meta:
                if not k in ret:
                    # If there is backlash, assign default compensation
                    if backlashes.get(k):
                        ret[k] = default_comp if default_comp is not None else -1
                    else:
                        ret[k] = 0
                assert ret[k] in (-1, 0, +1), ret

        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store and not nominal:
            for axis in list(ret.keys()):
                entry = store.get("motion.backlash", {"axis": axis})
                if entry is not None and entry.extra.get(
                        "compensation") is not None:
                    ret[axis] = int(entry.extra["compensation"])
        return ret

    def backlash_wiggle(self):
        return bool(self.j.get("backlash_wiggle", False))

    def origin(self):
        """
        Where the coordinate system starts from
        Primarily used by planner and related

        CNC industry standard coordinate system is lower left
        However, image typical coordinate system is upper left
        There are also other advantages for some fixturing to have upper left
        As such support a few choices here
        """
        ret = self.j.get("origin", "ll")
        if ret not in ("ll", "ul"):
            raise ValueError("Invalid coordinate origin: %s" % (ret, ))
        return ret

    def soft_limits(self):
        """
        Do not allow travel beyond given values
        Return a dictionary, one key per axis, of the possible axes

        Useful if your system doesn't easily support soft or hard limits
        """
        raw = self.j.get("soft_limits", None)
        if raw is None:
            return None

        ret = {}
        for axis in self.axes_meta:
            axmin = raw.get(axis + "min")
            axmax = raw.get(axis + "max")
            # An unconfigured side is None (unbounded)
            if axmin is not None or axmax is not None:
                ret[axis] = (axmin, axmax)
        self.validate_axes_dict(ret)
        return ret

    def use_wcs_offsets(self):
        return bool(self.j.get("use_wcs_offsets", 0))

    def limit_switches(self):
        """
        Used to be extra careful to avoid homing systems without limit switches
        """

        v = self.j.get("limit_switches")
        if v is None:
            return None
        else:
            return bool(v)

    def axes(self):
        """
        Some systems don't use all axes
        Ex: system might just be XY with Z N/C
        """
        return set(self.j.get("axes", "xyz"))

    def damper(self):
        """
        Turn down acceleration and velocity
        Hack to slow down a system that's too aggressive
        Typically used when samples aren't fixtured down well enough
        Otherwise you can jog slower but scan G0 will be too aggressive

        WARNING: assumes you are configuring velocity / acceleration at startup
        Otherwise will "compound" each time you start up
        """
        ret = self.j.get("damper", None)
        if ret is not None:
            assert 0 < ret <= 1.0
        return ret


class USCPlanner:

    def __init__(self, j={}, microscope=None):
        """
        j: usj["planner"]
        """
        self.j = j
        self.microscope = microscope

    def overlap(self):
        """
        ideal faction of image that overlaps to each adjacent image
        Default: 0.3 => overlap adjacent image by 30% on each side (40% unique)
        """
        return float(self.j.get("overlap", 0.3))

    def border(self):
        """
        Automatically add this many mm to the edges of a panorama
        """
        return float(self.j.get("border", 0.0))


class USCKinematics:

    def __init__(self, j={}, microscope=None):
        """
        j: usj["kinematics"]
        """
        self.j = j
        self.microscope = microscope

    """
    Full motion delay: NA / tsettle_motion_na1() + tsettle_motion()

    Ex:
    tsettle_motion = 0.1
    tsettle_motion_na1 = 0.8
    NA = 0.50
    min delay: 0.50 / 0.8 + 0.1 = 0.725 sec
    """

    def tsettle_autofocus(self):
        return float(self.j.get("tsettle_autofocus", 0.1))

    def tsettle_video_pipeline(self):
        """
        Time to wait after the video pipeline (re)starts before imaging
        Lets auto exposure etc settle
        """
        return float(self.j.get("tsettle_video_pipeline", 3.0))

    def tsettle_motion_base(self):
        """
        How much *minimum* time to wait after moving to take an image
        This is a base constant added to the NA scalar below
        A factor of vibration + time to clear a frame
        """
        # Set a semi-reasonable default
        return float(self.j.get("tsettle_motion_base", 0.25))

    def tsettle_motion_na1(self):
        """
        How much delay added to tsettle_motion for a 1.0 numerical aperture objective
        Ex: a 0.50 NA objective will wait half as long
        """
        # Set a semi-reasonable default
        return float(self.j.get("tsettle_motion_na1", 0.5))

    def tsettle_motion_max(self):
        NA_MAX = 1.4
        return self.tsettle_motion_base() + self.tsettle_motion_na1() * NA_MAX

    def tsettle_hdr(self):
        """
        How much time to wait after moving to take an image
        A factor of vibration + time to clear a frame
        """
        # Set a semi-reasonable default
        return float(self.j.get("tsettle_hdr", 0.2))

    def hdr_closed_loop(self):
        """
        Wait for property to read back before snapping image?
        Otherwise can run open loop / with timing
        """
        return bool(self.j.get("hdr_closed_loop", False))

    def frame_sync(self):
        # Recommended for real imagers
        return bool(self.j.get("frame_sync", True))

    def frame_sync_frames_hdr(self):
        """
        Frames to discard after an imager property (ex: exposure) changes
        The frame being exposed when the property is written is stale and
        sensors typically latch the new value at a later frame boundary
        """
        return int(self.j.get("frame_sync_frames_hdr", 2))


class USCOptics:

    def __init__(self, j=None, microscope=None):
        self.j = j
        self.microscope = microscope

    def image_wh_raw_1x_mm(self):
        """
        1x "objective", not 1x magnification on sensor
        Relay, barlow, etc lens may significantly alter this from actual sensor size
        No cropping applied
        """
        return self.j.get("image_width_1x_mm"), self.j.get(
            "image_height_1x_mm")

    def um_per_pixel_raw_1x(self):
        """
        1x "objective", not 1x magnification on sensor at selected resolution
        raw => non-scaled image at selected resolution
        Relay, barlow, etc lens may significantly alter this from actual pixel size
        """
        return self.um_per_pixel_native_1x(
        ) / self.microscope.usc.imager.hardware_resolution_scalar()

    def um_per_pixel_raw_1x_nominal(self):
        """um_per_pixel_raw_1x from microscope.j5, ignoring the calibration store"""
        return self.um_per_pixel_native_1x_nominal(
        ) / self.microscope.usc.imager.hardware_resolution_scalar()

    def um_per_pixel_native_1x(self):
        """
        um_per_pixel_raw_1x at native (full sensor) resolution
        Calibration store optics.um_per_pixel_raw_1x, else microscope.j5
        """
        from uscope.cal.store import _cal_store
        store = _cal_store(self.microscope)
        if store:
            entry = store.get("optics.um_per_pixel_raw_1x")
            if entry is not None:
                return self.cal_entry_um_per_pixel_native(entry)
        return self.um_per_pixel_native_1x_nominal()

    def um_per_pixel_native_1x_nominal(self):
        imager = self.microscope.usc.imager
        # Directly specified?
        ret = self.j.get("um_per_pixel_raw_1x", None)
        if ret is not None:
            return ret * imager.authored_to_native_scalar()
        # Fallback to calculating based on resolution
        native_w_pix, _native_h_pix = imager.native_wh()
        w_mm, _h_mm = self.image_wh_raw_1x_mm()
        w_um = w_mm * 1000
        return w_um / native_w_pix

    def cal_entry_um_per_pixel_native(self, entry):
        """
        Calibration store optics.um_per_pixel_raw_1x entries record the native
        resolution they were normalized to (native_wh)
        Older entries were measured at authored_wh()
        """
        imager = self.microscope.usc.imager
        native_wh = entry.extra.get("native_wh")
        if native_wh:
            return float(entry.value) * native_wh[0] / imager.native_wh()[0]
        return float(entry.value) * imager.authored_to_native_scalar()

    def um_per_pixel_cal_entry_kwargs(self, um_per_pixel_raw_1x, raw_wh=None):
        """
        CalEntry kwargs to store um_per_pixel_raw_1x measured at raw_wh
        (default: current resolution) normalized to native resolution
        """
        imager = self.microscope.usc.imager
        native_wh = imager.native_wh()
        if raw_wh is None:
            raw_wh = imager.raw_wh()
        return {
            "key": "optics.um_per_pixel_raw_1x",
            "value": float(um_per_pixel_raw_1x) * raw_wh[0] / native_wh[0],
            "unit": "um",
            "extra": {
                "native_wh": list(native_wh)
            },
        }

    def diffusion(self):
        """
        "diffusion": {
            "red": 2.0,
            "green": 2.0,
            "blue": 4.0,
        }
        """
        return self.j.get("diffusion", None)


class USCImageProcessingPipeline:

    def __init__(self, j={}, microscope=None):
        self.j = j
        self.microscope = microscope

    def pipeline_first(self):
        return self.j.get("pipeline_first", [])

    def snapshot_correction(self):
        """
        Get image processing pipeline configuration
        "ipp": [
            {"plugin": "correct-sharp1"},
            {"plugin": "correct-vm1v1", "config": {"kernel_width": 3}},
        ],
        """
        return self.j.get("snapshot_correction", [])

    # plugin specific options
    def get_plugin(self, name):
        return self.j.get("plugins", {}).get(name, {})


OBJECTIVES_USER_SCHEMA_VERSION = 1
# objectives.j5 entry fields in display / export order
OBJECTIVE_FIELDS = ("vendor", "model", "series", "magnification", "na", "wd",
                    "fl", "thread", "infinity_tube_length", "notes")
OBJECTIVE_NA_MAX = 1.6


def objective_key(vendor, model):
    return (vendor.strip().upper(), model.strip().upper())


def objective_db_find(entry):
    """objectives.j5 entry => microscope.j5 objectives_db string"""
    return "vendor: %s, model: %s" % (entry["vendor"], entry["model"])


def parse_db_find(s):
    """
    "vendor: Mitutoyo, model: 46-145, magnification: 20, na: 0.28" => dict
    vendor and model are required
    """
    fields = OrderedDict()
    for part in s.split(","):
        parts = part.split(":")
        if len(parts) != 2:
            raise ValueError(f"db_find fields must be key: value pairs: {s}")
        k, v = parts[0].strip(), parts[1].strip()
        if k in ("magnification", "na"):
            v = float(v)
        fields[k] = v
    if not fields.get("vendor") or not fields.get("model"):
        raise ValueError(f"db_find requires vendor and model: {s}")
    return fields


def _positive_float(entry, k, required=False):
    v = entry.get(k)
    if v is None or v == "":
        if required:
            raise ValueError(f"{k} is required")
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{k} must be a number")
    if v <= 0:
        raise ValueError(f"{k} must be greater than 0")
    if v == int(v) and k != "na":
        return int(v)
    return v


def validate_objective_entry(entry, catalog=True):
    """
    Normalize a user objective, raising ValueError if invalid
    catalog: objectives.j5 style entry (vendor and model required)
    Otherwise an inline microscope.j5 objective (vendor / model optional)
    """
    ret = OrderedDict()
    for k in ("vendor", "model", "series", "thread", "notes", "name"):
        v = entry.get(k)
        if v is None:
            continue
        v = str(v).strip()
        if v:
            ret[k] = v
    if catalog:
        if "name" in ret:
            raise ValueError("Library objectives are named by the lineup")
        if not ret.get("vendor") or not ret.get("model"):
            raise ValueError("Vendor and model are required")
    elif bool(ret.get("vendor")) != bool(ret.get("model")):
        raise ValueError("Give both vendor and model, or neither")
    for k in ("vendor", "model"):
        if "," in ret.get(k, "") or ":" in ret.get(k, ""):
            raise ValueError(f"{k} may not contain ',' or ':'")
    ret["magnification"] = _positive_float(entry, "magnification", True)
    na = _positive_float(entry, "na", True)
    if na > OBJECTIVE_NA_MAX:
        raise ValueError(f"na must be at most {OBJECTIVE_NA_MAX}")
    ret["na"] = na
    for k in ("wd", "fl", "infinity_tube_length"):
        v = _positive_float(entry, k)
        if v is not None:
            ret[k] = v
    # Keep fields we don't know about
    for k, v in entry.items():
        if k not in ret and k not in OBJECTIVE_FIELDS and k != "name":
            ret[k] = v
    return ret


def ordered_objective_entry(entry):
    ret = OrderedDict()
    for k in OBJECTIVE_FIELDS:
        if entry.get(k) is not None:
            ret[k] = entry[k]
    for k, v in entry.items():
        if k not in ret:
            ret[k] = v
    return ret


def objectives_export_json(entries):
    """objectives.j5 formatted text for the given entries"""
    j = {"objectives": [ordered_objective_entry(e) for e in entries]}
    return json.dumps(j, indent=4, separators=(",", ": ")) + "\n"


class ObjectiveDB:
    """
    Objective library

    Shipped entries come from configs/objectives.j5
    User entries come from user_fn (per install) and replace shipped entries
    with the same (vendor, model). user_fn also holds user selected objective
    lineups (by microscope name) that replace the microscope.j5 defaults
    """

    def __init__(self, fn=None, strict=None, user_fn=None):
        if fn is None:
            fn = os.path.join(get_configs_dir(), "objectives.j5")
        with open(fn) as f:
            self.j = json5.load(f, object_pairs_hook=OrderedDict)
        # Index by (vendor, model)
        self.shipped = OrderedDict()
        for entry in self.j["objectives"]:
            assert entry["vendor"]
            assert entry["model"]
            # na, magnification is highly encouraged but not required?
            self.shipped[objective_key(entry["vendor"],
                                       entry["model"])] = entry
        self.user_fn = user_fn
        self.user = OrderedDict()
        self.lineups = OrderedDict()
        # Problems found loading the user file
        self.user_problems = []
        self.load_user()
        # hack in case needed to bypass short term
        if strict is None:
            strict = os.getenv("PYUSCOPE_STRICT_OBJECTIVEDB", "Y") == "Y"
        self.strict = strict

    """
    User layer
    """

    def _rebuild(self):
        self.db = OrderedDict(self.shipped)
        self.db.update(self.user)

    def load_user(self):
        self.user = OrderedDict()
        self.lineups = OrderedDict()
        self.user_problems = []
        if self.user_fn and os.path.exists(self.user_fn):
            try:
                j = readj(self.user_fn)
                if j.get("schema_version", 1) > OBJECTIVES_USER_SCHEMA_VERSION:
                    raise ValueError("written by a newer pyuscope")
                for entry in j.get("objectives") or []:
                    try:
                        entry = validate_objective_entry(entry)
                    except ValueError as e:
                        self._user_problem("skipped objective %s: %s" %
                                           (dict(entry), e))
                        continue
                    self.user[objective_key(entry["vendor"],
                                            entry["model"])] = entry
                for name, items in (j.get("lineups") or {}).items():
                    if items:
                        self.lineups[name] = list(items)
            except Exception as e:
                self._user_problem("failed to load: %s" % (e, ))
        self._rebuild()

    def _user_problem(self, msg):
        msg = "%s: %s" % (self.user_fn, msg)
        print("WARNING: objectives: " + msg)
        self.user_problems.append(msg)

    def save_user(self):
        if not self.user_fn:
            raise ValueError("No user objectives file")
        j = OrderedDict()
        j["schema_version"] = OBJECTIVES_USER_SCHEMA_VERSION
        j["objectives"] = [
            ordered_objective_entry(e) for e in self.user.values()
        ]
        j["lineups"] = self.lineups
        parent = os.path.dirname(self.user_fn)
        if parent and not os.path.exists(parent):
            os.makedirs(parent)
        tmp = self.user_fn + ".tmp"
        with open(tmp, "w") as f:
            f.write(json.dumps(j, indent=4, separators=(",", ": ")) + "\n")
        os.replace(tmp, self.user_fn)

    def is_user(self, vendor, model):
        return objective_key(vendor, model) in self.user

    def is_shipped(self, vendor, model):
        return objective_key(vendor, model) in self.shipped

    def shipped_entry(self, vendor, model):
        return self.shipped.get(objective_key(vendor, model))

    def set_user_entry(self, entry, save=True):
        """Add or replace a user library entry. Returns the normalized entry"""
        entry = validate_objective_entry(entry)
        self.user[objective_key(entry["vendor"], entry["model"])] = entry
        self._rebuild()
        if save:
            self.save_user()
        return entry

    def remove_user_entry(self, vendor, model, save=True):
        k = objective_key(vendor, model)
        if k not in self.user:
            return False
        del self.user[k]
        self._rebuild()
        if save:
            self.save_user()
        return True

    def get_lineup(self, name):
        """User objective lineup for microscope name (list) or None"""
        items = self.lineups.get(name)
        return copy.deepcopy(items) if items else None

    def set_lineup(self, name, items, save=True):
        if not items:
            raise ValueError("Lineup needs at least one objective")
        self.lineups[name] = copy.deepcopy(list(items))
        if save:
            self.save_user()

    def clear_lineup(self, name, save=True):
        if self.lineups.pop(name, None) is None:
            return False
        if save:
            self.save_user()
        return True

    """
    Lookup
    """

    def get(self, vendor, model):
        return self.db[objective_key(vendor, model)]

    def find(self, vendor, model):
        return self.db.get(objective_key(vendor, model))

    def set_defaults_list(self, objectivejs):
        for objectivej in objectivejs:
            self.set_default(objectivej)

    def resolve(self, objectivej):
        """Copy of objectivej with DB defaults filled in. Raises if not found"""
        ret = copy.deepcopy(objectivej)
        self.set_default(ret)
        return ret

    def set_default(self, objectivej):
        """
        if vendor/model is found in db fill in default values from db
        """

        # experimental shorthand
        # vendor, model is required to match
        # other fields can be specified to make readable
        # however they are optional and just checked for consistency
        if "db_find" not in objectivej:
            return
        """
        "db_find": "vendor: Mitutoyo, model: 46-145, magnification: 20, na: 0.28",
        """
        fields = parse_db_find(objectivej["db_find"])
        vendor = fields["vendor"]
        model = fields["model"]
        db_entry = self.find(vendor, model)
        if not db_entry:
            raise ValueError(f"Objective {vendor} {model} not found in db")
        # Validate consistency on optional keys
        for k, v in fields.items():
            db_has = db_entry.get(k)
            if k in ("vendor", "model"):
                continue
            if db_has != v:
                msg = f"db_find {vendor} {model}: config has {v} but db has {db_has}"
                # User library takes precedence over shipped configs
                if self.is_user(vendor, model):
                    print("WARNING: " + msg +
                          " (using your objective library)")
                    continue
                raise ValueError(msg)
        for k, v in db_entry.items():
            # Anything user has already set
            if k not in objectivej:
                objectivej[k] = v


"""
Microscope usj config parser
"""


class USC:
    default_microscope_name = None

    @staticmethod
    def has_default_microscope_name():
        return bool(USC.default_microscope_name)

    def __init__(self, usj=None, microscope=None, config_dir=None):
        # Crude microscope object defining name + serial number
        # No other fields are expected to be initialized
        assert microscope is not None, "Microscope is required"
        # Used for data dir configuration (ex: serial number)
        self.microscope = microscope
        self.bc = get_bc()
        if usj is None:
            usj = self.get_usj(config_dir=config_dir)
        self.usj = usj
        self.init_dirs()

        self.imager = USCImager(self.usj.get("imager"),
                                microscope=self.microscope)
        self.motion = USCMotion(self.usj.get("motion"),
                                microscope=self.microscope)
        self.planner = USCPlanner(self.usj.get("planner", {}),
                                  microscope=self.microscope)
        self.kinematics = USCKinematics(self.usj.get("kinematics", {}),
                                        microscope=self.microscope)
        self.optics = USCOptics(self.usj.get("optics", {}),
                                microscope=self.microscope)
        self.ipp = USCImageProcessingPipeline(self.usj.get("ipp", {}),
                                              microscope=self.microscope)
        self.apps = {}

    def get_usj(self, config_dir=None):
        if config_dir is None:
            config_dir = os.path.join(get_microscope_configs_dir(),
                                      self.microscope.name)
        self._config_dir = config_dir

        # XXX: it would be possible to do an out of tree microscope config now using dconfig
        # might be useful for testing?

        # Check if user has patches
        dconfig = None
        bc_system = self.bc.get_system(self.microscope)
        if bc_system:
            dconfig = bc_system.get("dconfig", None)

        fn = os.path.join(config_dir, "microscope.j5")
        if not os.path.exists(fn):
            fn = os.path.join(config_dir, "microscope.json")
        if not os.path.exists(fn):
            if dconfig is not None:
                print(
                    f"WARNING: failed to find microscope {self.microscope.name} but found dconfig. Out of tree configuration?"
                )
                usj = {}
            else:
                raise Exception("couldn't find microscope.j5 in %s" %
                                config_dir)
        else:
            usj = load_microscope_j5(fn)

        if dconfig is not None:
            config_layers.check_patch(dconfig, "~/.pyuscope dconfig")
            config_layers.merge(usj, dconfig)

        return usj

    def get_microscope_data_dir(self, mkdir=True):
        return self._microscope_data_dir

    """
    def has_microscope_name(self):
        return bool(self.microscope) and bool(self.microscope.name) 

    def set_microscope_name(self, name):
        self.microscope.name = name
    """

    def get_config_dir(self):
        return self._config_dir

    def get_microscope_dataname(self):
        return self._microscope_dataname

    def init_dirs(self, mkdir=True):

        def get_microscope_dataname():
            # Add serial if possible
            # Otherwise calibration files for one unit may conflict with another
            serial = self.microscope.serial()
            if serial is not None:
                return f"{self.microscope.name}_sn-{serial}"
            else:
                return f"{self.microscope.name}"

        self._microscope_dataname = get_microscope_dataname()
        self._microscope_data_dir = os.path.join(self.bc.get_microscopes_dir(),
                                                 self._microscope_dataname)
        if not os.path.exists(self._microscope_data_dir):
            os.mkdir(self._microscope_data_dir)

    def app_register(self, name, cls):
        """
        Register app name with class cls
        """
        j = self.usj.get("apps", {}).get(name, {})
        self.apps[name] = cls(j=j, microscope=self.microscope)

    def app(self, name):
        return self.apps[name]

    def find_system(self, microscope=None):
        """
        Look for system specific configuration by matching camera S/N
        In the future we might use other info
        Expect file to have a default entry with null key or might consie
        """
        if microscope:
            self.microscope = microscope
        if microscope and microscope.imager:
            camera_sn = microscope.imager.get_sn()
        else:
            camera_sn = None
        # Provide at least a very basic baseline
        default_system = {
            "objectives_db": [
                "vendor: Mock, model: 5X",
                "vendor: Mock, model: 10X",
                "vendor: Mock, model: 20X",
            ],
        }
        for system in self.usj.get("systems", []):
            if system["camera_sn"] == camera_sn:
                return system
            if not system["camera_sn"]:
                default_system = system
        return default_system
        """
        raise SystemNotFound(
            f"failed to either match system or find default for camera S/N {camera_sn}"
        )
        """

    def objective_lineup_name(self):
        """Key of this microscope's lineup in the user objectives file"""
        if self.microscope is None:
            return None
        return self.microscope.name

    def objective_lineup(self):
        """User selected objectives (list) for this microscope or None"""
        name = self.objective_lineup_name()
        if not name:
            return None
        return self.bc.objective_db.get_lineup(name)

    def get_uncalibrated_objectives(self, microscope=None, lineup=True):
        """
        Get baseline objective configuration without system specific scaling applied
        lineup: use the user selected objectives (if any) over microscope.j5
        Unusable user objectives are skipped with a warning
        """
        if microscope:
            self.microscope = microscope
        items = self.objective_lineup() if lineup else None
        if items:
            ret = []
            for item in items:
                try:
                    self.bc.objective_db.resolve(item)
                    ret.append(item)
                except Exception as e:
                    print("WARNING: objectives: skipping %s: %s" % (item, e))
            if ret:
                return ret
            print(
                "WARNING: objectives: no usable objectives in your lineup, using microscope defaults"
            )
        return self.default_objectives(microscope)

    def default_objectives(self, microscope=None):
        """microscope.j5 objectives for this system"""
        system = self.find_system(microscope)
        # Shorthand notation?

        ret = []
        # XXX: order between these?
        # Generally if you have both the DB are the normal and objectives is the custom
        # So put the custom at the end
        if "objectives_db" in system:
            for entry in system["objectives_db"]:
                ret.append({"db_find": entry})
        if "objectives" in system:
            for objective in system["objectives"]:
                ret.append(objective)
        if len(ret) == 0:
            raise ValueError(
                "Found system but missing objective configuration")
        return ret

    def get_motion_scalars(self, microscope):
        """
        Get scalars after applying system level tweaks
        Ex: model trim w/ a higher ratio gearbox
        """
        scalars = dict(self.motion.raw_scalars())
        system = self.find_system(microscope)
        scalars_scalar = system.get("motion", {}).get("scalars_scalar", {})
        for k, v in scalars_scalar.items():
            scalars[k] = scalars[k] * v
        return scalars


def get_configs_dir():
    # Assume for now its next to package
    return os.path.realpath(
        os.path.dirname(os.path.realpath(__file__)) + "/../configs")


def get_microscope_configs_dir():
    return os.path.join(get_configs_dir(), "microscope")


def list_microscopes():
    """Names of shipped microscope configs"""
    configs_dir = get_microscope_configs_dir()
    return sorted(
        d for d in os.listdir(configs_dir)
        if os.path.exists(os.path.join(configs_dir, d, "microscope.j5")))


def load_microscope_j5(fn):
    """Load a microscope.j5 with its includes resolved"""
    return config_layers.load(
        fn, {
            "config": get_configs_dir(),
            "microscope": os.path.dirname(os.path.realpath(fn)),
        })


def get_usc(usj=None, config_dir=None, microscope=None):
    """
    Get the microscope configuration

    The most recently created configuration is cached so that code without
    a microscope reference (ex: image processing) can find it.
    A different microscope (by name) gets a fresh configuration
    """
    global usc

    if usc is None or (microscope is not None and usc.microscope is not None
                       and usc.microscope.name != microscope.name):
        usc = USC(usj=usj, config_dir=config_dir, microscope=microscope)
    return usc


"""
Planner configuration
"""


class PCImager:

    def __init__(self, j=None):
        self.j = j

        # self.save_extension = USCImager.save_extension
        # self.save_quality = USCImager.save_quality

    def save_extension(self, *args, **kwargs):
        return USCImager.save_extension(self, *args, **kwargs)

    def save_quality(self, *args, **kwargs):
        return USCImager.save_quality(self, *args, **kwargs)


class PCMotion:

    def __init__(self, j=None):
        self.j = j
        self.axes_meta = OrderedDict([("x", {}), ("y", {}), ("z", {})])

        # self.backlash = USCMotion.backlash
        # self.backlash_compensation = USCMotion.backlash_compensation
        # self.set_axes_meta = USCMotion.set_axes_meta

    def backlash(self, *args, **kwargs):
        return USCMotion.backlash(self, *args, **kwargs)

    def backlash_compensation(self, *args, **kwargs):
        return USCMotion.backlash_compensation(self, *args, **kwargs)

    def set_axes_meta(self, *args, **kwargs):
        return USCMotion.set_axes_meta(self, *args, **kwargs)

    def validate_axes_dict(self, *args, **kwargs):
        return USCMotion.validate_axes_dict(self, *args, **kwargs)


class PCKinematics:

    def __init__(self, j=None):
        self.j = j

    def tsettle_motion(self):
        return self.j.get("tsettle_motion", 0.0)

    def tsettle_hdr(self):
        return self.j.get("tsettle_hdr", 0.0)


"""
Planner configuration
"""


class PC:

    def __init__(self, j=None):
        self.j = j
        self.imager = PCImager(self.j.get("imager"))
        self.motion = PCMotion(self.j.get("motion", {}))
        self.kinematics = PCKinematics(self.j.get("kinematics", {}))
        self.apps = {}

    def exclude(self):
        return self.j.get('exclude', [])

    def end_at(self):
        return self.j.get("end_at", "start")

    def contour(self):
        return self.j["points-xy2p"]["contour"]

    def ideal_overlap(self, axis=None):
        # FIXME: axis option
        return self.j.get("overlap", 0.3)

    def border(self):
        """
        How much to add onto each side of the XY scan
        Convenience parameter to give a systematic fudge factor
        """
        return float(self.j.get("border", 0.0))

    def image_raw_wh_hint(self):
        return self.j.get("imager", {}).get("raw_wh_hint", None)

    def image_final_wh_hint(self):
        return self.j.get("imager", {}).get("final_wh_hint", None)

    def image_crop_tblr_hint(self):
        """
        Only used for loggin
        """
        return self.j.get("imager", {}).get("crop_tblr_hint", {})

    def image_scalar_hint(self):
        """
        Multiplier to go from Imager image size to output image size
        Only used for logging: the Imager itself is responsible for actual scaling
        """
        return float(self.j.get("imager", {}).get("scalar_hint", 1.0))

    def motion_origin(self):
        ret = self.j.get("motion", {}).get("origin", "ll")
        assert ret in ("ll", "ul"), "Invalid coordinate origin"
        return ret

    def xy_pattern(self):
        return self.j.get("xy-pattern", None)

    def xy_serpentine(self):
        return self.j.get("xy-serpentine", None)

    def x_view(self):
        return float(self.j["imager"]["x_view"])


def validate_pconfig(pj, strict=False):
    pass


class GUI:
    # Relative to the package, not CWD: argus may be launched from anywhere
    assets_dir = os.path.join(os.path.dirname(os.path.realpath(__file__)),
                              'gui', 'assets')
    stylesheet_file = os.path.join(assets_dir, 'main.qss')
    icon_files = {}
    icon_files['gamepad'] = os.path.join(
        assets_dir, 'videogame_asset_FILL0_wght700_GRAD0_opsz48.png')
    icon_files['jog'] = os.path.join(
        assets_dir, 'directions_run_FILL1_wght700_GRAD0_opsz48.png')
    icon_files['NE'] = os.path.join(
        assets_dir, 'north_east_FILL1_wght700_GRAD0_opsz48.png')
    icon_files['SW'] = os.path.join(
        assets_dir, 'south_west_FILL1_wght700_GRAD0_opsz48.png')
    icon_files['NW'] = os.path.join(
        assets_dir, 'north_west_FILL0_wght700_GRAD0_opsz48.png')
    icon_files['SE'] = os.path.join(
        assets_dir, 'south_east_FILL0_wght700_GRAD0_opsz48.png')
    icon_files['camera'] = os.path.join(
        assets_dir, 'photo_camera_FILL1_wght400_GRAD0_opsz48.png')
    icon_files['go'] = os.path.join(
        assets_dir, 'smart_display_FILL1_wght400_GRAD0_opsz48.png')
    icon_files['stop'] = os.path.join(
        assets_dir, 'stop_circle_FILL1_wght400_GRAD0_opsz48.png')
    icon_files['logo'] = os.path.join(assets_dir, 'logo.png')


class BaseConfig:

    def __init__(self, j=None):
        self.j = j
        # self.joystick = JoystickConfig(jbc=self.j.get("joystick", {}))

        # self._enblend_cli = None
        self._enfuse_cli = None
        self._align_image_stack_cli = None

        self.init_dirs()
        self.objective_db = ObjectiveDB(user_fn=self.user_objectives_fn())
        self.cache_constants()

    def init_dirs(self):
        self._data_dir = os.getenv("PYUSCOPE_DATA_DIR", "data")
        if not os.path.exists(self._data_dir):
            os.mkdir(self._data_dir)

        self._scan_dir = os.path.join(self.get_data_dir(), "scan")
        if not os.path.exists(self._scan_dir):
            os.mkdir(self._scan_dir)

        self._snapshot_dir = os.path.join(self.get_data_dir(), "snapshot")
        if not os.path.exists(self._snapshot_dir):
            os.mkdir(self._snapshot_dir)

        self._microscopes_dir = os.path.join(self.get_data_dir(),
                                             "microscopes")
        if not os.path.exists(self._microscopes_dir):
            os.mkdir(self._microscopes_dir)

        self._batch_data_dir = os.path.join(self.get_data_dir(), "batch")
        if not os.path.exists(self._batch_data_dir):
            os.mkdir(self._batch_data_dir)

        self._script_data_dir = os.path.join(self.get_data_dir(), "script")
        if not os.path.exists(self._script_data_dir):
            os.mkdir(self._script_data_dir)

    def cache_constants(self):
        raw = self.j.get("timeout_scalar", "1.0")
        if raw is None:
            print("WARNING: timeouts are disabled. Software may lock up")
            self._timeout_scalar = None
        else:
            self._timeout_scalar = float(raw)
            if self._timeout_scalar <= 0:
                raise ValueError(
                    f"Invalid timouet scalar {self._timeout_scalar}")
            if self._timeout_scalar < 1:
                print(
                    "WARNING: timeout scalar is below recommended value. Software may crash without cause"
                )

    def get_data_dir(self):
        return self._data_dir

    def user_objectives_fn(self):
        """User objective library and lineups (per install)"""
        return os.path.join(self._data_dir, "objectives.j5")

    def argus_cache_fn(self):
        """Argus' persistent GUI state (objective, imaging options, ...)"""
        return os.path.join(self._data_dir, "argus.j5")

    def get_scan_dir(self):
        return self._scan_dir

    def get_snapshot_dir(self):
        return self._snapshot_dir

    def get_microscopes_dir(self):
        return self._microscopes_dir

    def batch_data_dir(self):
        """
        Directory holding saved batch scans
        Note: this doesn't include the "working" state saved in the GUI
        """
        return self._batch_data_dir

    def script_data_dir(self):
        """
        Directory holding saved script parameters
        """
        return self._script_data_dir

    def labsmore_stitch_use_xyfstitch(self):
        """
        xyfstitch is the newer higher fidelity stitch engine
        It does more aggressive analysis to eliminate stitch errors
        and uses a very different algorithm to stitch vs stock
        """
        return bool(self.j.get("labsmore_stitch", {}).get("use_xyfstitch"))

    def labsmore_stitch_save_cloudshare(self):
        """
        If this setting is true, then tell the sticher to copy
        the generated zoomable files to the served cloudshare bucket.
        """
        return bool(self.j.get("labsmore_stitch", {}).get("cloudshare"))

    def labsmore_stitch_aws_access_key(self):
        return self.j.get("labsmore_stitch", {}).get("aws_access_key")

    def labsmore_stitch_aws_secret_key(self):
        return self.j.get("labsmore_stitch", {}).get("aws_secret_key")

    def labsmore_stitch_aws_id_key(self):
        return self.j.get("labsmore_stitch", {}).get("aws_id_key")

    def labsmore_stitch_notification_email(self):
        return self.j.get("labsmore_stitch", {}).get("notification_email")

    def labsmore_stitch_plausible(self):
        return self.labsmore_stitch_aws_access_key(
        ) and self.labsmore_stitch_aws_secret_key(
        ) and self.labsmore_stitch_aws_id_key(
        ) and self.labsmore_stitch_notification_email()

    def fiji_path(self):
        """
        Fiji launcher (ex: ~/Fiji.app/ImageJ-linux64) or Fiji.app directory
        for local stitching. Auto-detected if not set
        """
        return self.j.get("fiji_path", None)

    def xystitch_job_cli(self):
        """
        xy-job for local xystitch stitching. Searched on PATH if not set
        """
        return self.j.get("xystitch", {}).get("job_cli", None)

    def xystitch_remote_url(self):
        """
        xystitch job server (xy-server), ex: http://192.168.1.10:8377
        If not set: what xy-remote uses (~/.xyremote.json)
        """
        return self.j.get("xystitch", {}).get("remote_url", None)

    def xystitch_remote_token(self):
        return self.j.get("xystitch", {}).get("remote_token", None)

    def xystitch_options(self):
        """
        xy-job options for local and remote stitches
        ex: {"optimizer": "solver", "out_ext": ".jpg"}
        """
        return self.j.get("xystitch", {}).get("options", {})

    def argus_stitch_cli(self):
        """
        Call given program with the scan output directory as the argument
        """
        return self.j.get("argus_stitch_cli", None)

    def argus_cs_auto_path(self):
        """
        Override with a custom stitching program
        """
        return self.j.get("argus_cs_auto", "./utils/cs_auto.py")

    def dev_mode(self):
        """
        Display unsightly extra information
        """
        return self.j.get("dev_mode", False)

    def script_dirs(self):
        """
        The path to the secondary script dir
        Allows quick access to pyuscope-kitchen or your own plugins
        """
        return self.j.get("script_dirs", {})

    def get_system(self, microscope):
        systems = self.j.get("systems", [])
        for system in systems:
            if system["microscope"] == microscope.name:
                return system
        return None

    def get_joystick(self, guid):
        systems = self.j.get("joysticks", [])
        for system in systems:
            if system["guid"] == guid:
                return system
        return None

    def check_panotools(self):
        """
        Check / configure all panotools paths
        Return True if they are configured correctly
        """
        ret = True
        # ret = ret and bool(self.enblend_cli())
        ret = ret and bool(self.enfuse_cli())
        ret = ret and bool(self.align_image_stack_cli())
        return ret

    '''
    def enblend_cli(self):
        if self._enblend_cli:
            return self._enblend_cli
        self._enblend_cli = find_panotools_exe(self.j.get("panotools",
                                                          {}), "enblend_cli",
                                               "enblend", "enblend")
        return self._enblend_cli
    '''

    def enfuse_cli(self):
        """
        flatpak run --command=enfuse net.sourceforge.Hugin --help
        """
        if self._enfuse_cli:
            return self._enfuse_cli
        self._enfuse_cli = find_panotools_exe(self.j.get("panotools", {}),
                                              "enfuse_cli", "enfuse", "enfuse")
        return self._enfuse_cli

    def align_image_stack_cli(self):
        if self._align_image_stack_cli:
            return self._align_image_stack_cli
        self._align_image_stack_cli = find_panotools_exe(
            self.j.get("panotools", {}), "align_image_stack_cli",
            "align_image_stack", "align_image_stack")
        return self._align_image_stack_cli

    def timeout_scalar(self):
        """
        Sigh
        https://github.com/Labsmore/pyuscope/issues/400
        System is overheating / underpowered and sometimes failing real time requirements
        """
        return self._timeout_scalar

    def timeout_scalar_scale(self, val):
        if self._timeout_scalar:
            return self._timeout_scalar * val
        # Timeout disabled
        else:
            return None

    def check_threads(self):
        return os.getenv("PYUSCOPE_CHECK_THREADS",
                         "N") == "Y" or self.dev_mode()

    def stress_test(self):
        """
        Random sleeps, consume extra CPU, extra RAM
        """
        return bool(self.j.get("stress_test", False))

    def profile(self):
        """
        Record memory / CPU utilization
        """
        return bool(self.j.get("profile", False))

    def qr_regex(self):
        return self.j.get("qr_regex", None)


def get_bcj():
    """
    User config: ~/.pyuscope, or the file PYUSCOPE_CONFIG names (tests: keeps
    the user's credentials and services out)
    """
    fn = os.getenv("PYUSCOPE_CONFIG") or os.path.join(Path.home(), ".pyuscope")
    try:
        with open(fn) as f:
            j = json5.load(f, object_pairs_hook=OrderedDict)
        return j
    except FileNotFoundError:
        return {}


bc = None


def get_bc(j=None):
    global bc

    if bc is None:
        if j is None:
            j = get_bcj()
        bc = BaseConfig(j=j)
    return bc
