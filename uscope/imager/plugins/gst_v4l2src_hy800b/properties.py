"""
VM1 candidate camera
Hopefully works better than the original camera choice
"""

from uscope.imager.properties import (CAMERA_AUTO_EXPOSURE, V4L2ImagerProperties,
                                      AutoExposureSoftwareVP,
                                      AutoExposureSoftwareTargetVP)
from collections import OrderedDict
"""
this is a "menu"
auto temp is a "bool"
why?

"""
"""
Re: hidden properties
hardware auto-exposure:
-Can't read back exposure => doesn't synchronize well
White balance:
-Can't read back AWB parameter
-Only AWB can correct fully
-Favor software correcting color curves at known value
"""
groups_gst = OrderedDict([(
    "Controls",
    [
        # Spelled differently on different systems...
        {
            "prop_name": "Auto Exposure",
            "disp_name": "Auto Exposure",
            "default": False,
            "type": "bool",
            "conv": "v4l2_auto_exposure",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Exposure, Auto",
            "disp_name": "Auto Exposure (HW)",
            "default": False,
            "type": "bool",
            "conv": "v4l2_auto_exposure",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "auto_exposure_sw",
            "disp_name": "Auto Exposure (SW)",
            "type": "bool",
            "default": False,
            "virtual": True,
        },
        {
            "prop_name": "auto_exposure_sw_target",
            "disp_name": "Auto Exposure (SW) Target",
            "min": 1,
            "max": 100,
            "default": 40,
            "type": "int",
            "virtual": True,
        },
        {
            "prop_name": "Exposure (Absolute)",
            "disp_name": "Exposure",
            "min": 1,
            "max": 5000,
            "default": 100,
            "type": "int",
            "optional": True,
        },
        {
            "prop_name": "Exposure Time, Absolute",
            "disp_name": "Exposure",
            "min": 1,
            "max": 5000,
            "default": 100,
            "type": "int",
            "optional": True,
        },
        {
            "prop_name": "Gain",
            "disp_name": "Gain",
            "min": 0,
            "max": 100,
            "default": 0,
            "type": "int",
        },
        # Spelled differently on different systems...
        {
            "prop_name": "White Balance, Automatic",
            "disp_name": "Auto White Balance Temperature",
            "default": False,
            "type": "bool",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "White Balance Temperature, Auto",
            "disp_name": "Auto White Balance Temperature",
            "default": False,
            "type": "bool",
            # Not present on all host systems for some reason
            # maybe added in Linux 5.15?
            "optional": True,
            "visible": False,
        },
        # <class 'pyrav4l2.device.WrongIntValue'>: '6509' is not valid for 'White Balance Temperature'. Allowed values: 2800 - 6500 (step: 1)
        {
            "prop_name": "White Balance Temperature",
            "disp_name": "White Balance Temperature",
            "min": 2800,
            "max": 6500,
            "default": 4600,
            "type": "int",
        },
        # Image processing: the exposure response is only valid for one setting
        # of these. Changing them means re-running Exposure linearity
        {
            "prop_name": "Gamma",
            "disp_name": "Gamma",
            "min": 72,
            "max": 500,
            "default": 100,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Contrast",
            "disp_name": "Contrast",
            "min": 0,
            "max": 64,
            "default": 32,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Brightness",
            "disp_name": "Brightness",
            "min": -64,
            "max": 64,
            "default": 0,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Saturation",
            "disp_name": "Saturation",
            "min": 0,
            "max": 128,
            "default": 64,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Hue",
            "disp_name": "Hue",
            "min": -40,
            "max": 40,
            "default": 0,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Power Line Frequency",
            "disp_name": "Power Line Frequency",
            "min": 0,
            "max": 2,
            "default": 2,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Sharpness",
            "disp_name": "Sharpness",
            "min": 0,
            "max": 6,
            "default": 3,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Backlight Compensation",
            "disp_name": "Backlight Compensation",
            "min": 0,
            "max": 2,
            "default": 0,
            "type": "int",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Exposure, Dynamic Framerate",
            "disp_name": "Exposure Dynamic Framerate",
            "default": False,
            "type": "bool",
            "optional": True,
            "visible": False,
        },
        {
            "prop_name": "Exposure, Auto Priority",
            "disp_name": "Exposure Dynamic Framerate",
            "default": False,
            "type": "bool",
            "optional": True,
            "visible": False,
        },
    ],
)])

# UVC controls stay on the device across opens, including values someone else
# left (ex: auto white balance on, a gamma experiment). Written on every
# calibration load, saved calibration values then override
LOCKED_DISP_PROPERTIES = ("Auto White Balance Temperature",
                          "White Balance Temperature", "Gamma", "Contrast",
                          "Brightness", "Saturation", "Hue", "Sharpness",
                          "Backlight Compensation",
                          "Exposure Dynamic Framerate")


class V4L2HY800BProperties(V4L2ImagerProperties):
    def __init__(self, session, plugin=None):
        super().__init__(session, plugin=plugin, groups=groups_gst)
        self.add_virtual_property(
            AutoExposureSoftwareVP(name="auto_exposure_sw",
                                   value=0,
                                   session=session))
        self.add_virtual_property(
            AutoExposureSoftwareTargetVP(name="auto_exposure_sw_target",
                                         value=0,
                                         session=session))

    def get_auto_exposure_disp_property(self):
        return "Auto Exposure (SW)"

    def disp_prop_was_rw(self, name, value):
        names = self.auto_exposure_disp_properties()
        if name in names and "Exposure" in self.disp2prop:
            # The write callback runs before disp_cache receives this value.
            active = value or any(self.disp_cache.get(k, False)
                                  for k in names if k != name)
            self.set_gui_driven(not active, disp_names=["Exposure"])
        else:
            super().disp_prop_was_rw(name, value)

    def cal_load(self, load_data_dir=True):
        saved = self._read_calibration(load_data_dir) or {}
        # The HY-800B powers up in hardware AE, which silently ignores
        # manual writes. Only software AE is offered by the normal UI.
        # Old full calibrations may contain a stale hidden hardware flag.
        values = {k: False for k in CAMERA_AUTO_EXPOSURE if k in self.disp2prop}
        values.update({
            name: self.disp2prop[name]["default"]
            for name in LOCKED_DISP_PROPERTIES if name in self.disp2prop
        })
        if "Exposure" in self.disp2prop:
            # Explicitly write the manual value after switching modes even
            # when there is no saved exposure. Readback alone can be stale.
            values["Exposure"] = self.disp_prop_read("Exposure")
        values.update((k, v) for k, v in saved.items()
                      if k not in CAMERA_AUTO_EXPOSURE)
        self.set_disp_properties(values)
        return bool(saved)
