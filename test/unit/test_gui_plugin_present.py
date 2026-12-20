#!/usr/bin/env -S uv run
"""
GuiPlugin present= hardware check (uscope/gui/plugins.py): tabs whose
hardware isn't detected are skipped before their module is imported
"""

import os
import tempfile
import textwrap
import unittest

from uscope.gui import plugins as gui_plugins

INIT = textwrap.dedent("""
    from uscope.gui.plugins import GuiPlugin

    def absent():
        return False

    def broken():
        raise RuntimeError("no bus")

    GUI_PLUGINS = [
        GuiPlugin("HwPresent", tab=".tab:Tab", present=lambda: True),
        GuiPlugin("HwAbsent", tab=".missing:Tab", present=absent),
        GuiPlugin("HwBroken", tab=".missing:Tab", present=broken),
        GuiPlugin("HwImport", tab=".tab:Tab", present=".tab:present"),
    ]
""")
TAB = textwrap.dedent("""
    class Tab:
        pass

    def present():
        return True
""")


class TestPresent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        pkg = os.path.join(self.tmp.name, gui_plugins.EXTERNAL_DIR, "hw")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "__init__.py"), "w") as f:
            f.write(INIT)
        with open(os.path.join(pkg, "tab.py"), "w") as f:
            f.write(TAB)
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_present(self):
        loaded = gui_plugins.load_plugins({"test": self.tmp.name},
                                          log=self.logs.append)
        names = {p.name for p in loaded}
        self.assertIn("HwPresent", names)
        self.assertIn("HwImport", names)
        self.assertNotIn("HwAbsent", names)
        self.assertNotIn("HwBroken", names)
        log = "\n".join(self.logs)
        self.assertIn("HwAbsent", log)
        self.assertIn("hardware check failed: no bus", log)
        # Skipped before import: .missing doesn't exist
        self.assertNotIn("failed to load", log)


if __name__ == "__main__":
    unittest.main()
