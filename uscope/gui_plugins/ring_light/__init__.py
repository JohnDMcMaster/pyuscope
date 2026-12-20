"""
Ring light tab: Labsmore VLR-USB RGB ring (lmled library) preview and
lighting angle rotation captures (frames, GIF, MP4 in the snapshot dir)
Only shown if a VLR-USB is attached at startup and lmled is importable
(ex: uv pip install -e <labsmore-led-ring-fw>/python)
The tab itself is in tab.py; this file only describes it
"""

from uscope.gui.plugins import GuiPlugin


def vlr_present():
    try:
        from lmled import VLR, find_ports
    except ImportError:
        return False
    return bool(find_ports(VLR.PRODUCT))


GUI_PLUGINS = [
    GuiPlugin("RingLight",
              tab=".tab:RingLightTab",
              title="Ring light",
              order=GuiPlugin.ORDER_IMAGER + 2,
              present=vlr_present),
]
