from uscope.imager.properties import V4L2ImagerProperties

from collections import OrderedDict
"""
WARNING:
hack to control green directly
as such "Gain" is actualy just "Green gain"
Similarly others aren't balance but directly control invididual gains
"""

groups_gst = OrderedDict([
    ("HSV+", [
        {
            "prop_name": "Red Balance",
            "disp_name": "Red",
            "min": 0,
            "max": 1023
        },
        {
            "prop_name": "Gain",
            "disp_name": "Green",
            "min": 0,
            "max": 511
        },
        {
            "prop_name": "Blue Balance",
            "disp_name": "Blue",
            "min": 0,
            "max": 1023
        },
        {
            "prop_name": "Exposure",
            "disp_name": "Exp",
            "min": 0,
            "max": 799
        },
    ]),
])


class V4L2MU800Properties(V4L2ImagerProperties):
    def __init__(self, session, plugin=None):
        super().__init__(session, plugin=plugin, groups=groups_gst)

    def template_property(self, prop_entry):
        ret = {"default": None, "type": "int"}
        ret.update(prop_entry)
        return ret
