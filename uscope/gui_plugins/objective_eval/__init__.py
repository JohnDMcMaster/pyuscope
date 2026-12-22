"""
Objective eval tab: standardized captures of a calibration slide through
one objective for later comparison (docs/objective_eval.md)
The tab itself is in tab.py; this file only describes it
"""

from uscope.gui.plugins import GROUP_ADVANCED, GuiPlugin

GUI_PLUGINS = [
    GuiPlugin("ObjectiveEval",
              tab=".tab:ObjectiveEvalTab",
              title="Objective eval",
              expert_only=True,
              group=GROUP_ADVANCED,
              order=GuiPlugin.ORDER_OBJECTIVE_EVAL),
]
