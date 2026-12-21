"""
Die setup started from the web API (see uscope/die_setup.py)
Finds the die corners and sets the XY3P corners: POST /scan then scans them
"""

from uscope.die_setup import DieSetup, DieSetupBusy  # noqa: F401


class DieSetupTracker(DieSetup):
    """
    Nothing to show and nobody to prompt: prompts take the safe choice
    """
    def __init__(self, session, operations=None):
        super().__init__(session, operations=operations)
