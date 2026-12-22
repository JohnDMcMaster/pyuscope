"""
Calibrate tab: collect / analyze / apply calibrations
The tab itself is in tab.py; this file only describes it
"""

from uscope.gui.plugins import GROUP_ADVANCED, GuiPlugin

GUI_PLUGINS = [
    GuiPlugin("Calibrate",
              tab=".tab:CalibrateTab",
              expert_only=True,
              group=GROUP_ADVANCED,
              order=GuiPlugin.ORDER_CALIBRATE),
]
