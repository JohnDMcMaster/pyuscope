"""
Focus stacking programs a scan can choose from: ippj["stack_plugin"]
"""

from uscope import config
from uscope.imagep import shinestacker

import shutil


def enfuse_unavailable():
    return None if shutil.which("enfuse") else "enfuse isn't installed"


# Plugin name (see uscope/imagep/plugins.py) => (title, why unavailable or None)
STACKERS = {
    "stack-enfuse": ("enfuse", enfuse_unavailable),
    "stack-shinestacker": ("ShineStacker", shinestacker.unavailable),
}


def title(plugin):
    return STACKERS[plugin][0]


def unavailable(plugin):
    return STACKERS[plugin][1]()


def scan_stacker(ippj, scanj=None):
    """
    Plugin to use: asked for now (ippj), else when the scan was taken (scanj:
    its uscan.json), else the microscope's default
    """
    ret = ippj.get("stack_plugin")
    if not ret and scanj:
        ret = ((scanj.get("pconfig") or {}).get("ipp")
               or {}).get("stack_plugin")
    if not ret:
        return config.get_usc().ipp.stack_plugin()
    if ret not in STACKERS:
        raise ValueError(f"Unknown stacker {ret!r}, have {list(STACKERS)}")
    return ret
