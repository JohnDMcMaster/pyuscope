"""Find a wafer from a view centered on its curved rim."""

import math

from uscope.imagep.wafer import DIAMETERS, SIDES, WaferError, bounds, find_wafer
from uscope.motion.hal import AxisExceeded
from uscope.planner.xy3p import view_wh
from uscope.script.die_setup import Plugin as DiePlugin


class Plugin(DiePlugin):
    def input_config(self):
        def choice(key, values):
            return dict(widget="QComboBox", key=key, values=list(values),
                        default=next(iter(values)))

        return {
            "Diameter": choice("diameter", DIAMETERS),
            "Starting edge": choice("side", SIDES),
            "Flat": choice("flat", ["None", "Top", "Bottom"]),
            "Border (fraction of view)": dict(widget="QLineEdit", key="border",
                                               type=float, default="0.2"),
            "Autofocus at start": choice("autofocus_start", ["No", "Yes"]),
        }

    def run_test(self):
        vals = self.get_input()
        if not 0 <= vals["border"] <= 1:
            self.fail("Border must be between 0 and 1 field of view")
        if vals["side"] == vals["flat"]:
            self.fail("Start on a curved edge, away from the flat")
        objective = self.get_objective_config()
        view = view_wh(self.session.usc, objective["x_view"])
        if self.session.microscope.has_z() and vals["autofocus_start"] == "Yes":
            self.autofocus()
        start = self.position()
        self.exposure_restore = {
            "auto": self.session.imager_properties.auto_exposure_state(),
            "exposure": self.imager_get_exposure(),
        }
        self.set_exposure(None)

        def capture(xy):
            self.check_running()
            if not all(map(math.isfinite, xy)):
                raise WaferError("Invalid edge prediction")
            pos = dict(x=float(xy[0]), y=float(xy[1]))
            self.move_absolute(pos)
            self.views += 1
            self.log("Rim view %d at X %.3f Y %.3f" % (self.views, *xy))
            return self.image()

        try:
            wafer = find_wafer(capture, (start["x"], start["y"]), view[0],
                               side=vals["side"], flat=vals["flat"],
                               diameter=DIAMETERS[vals["diameter"]], log=self.log)
            wafer["margin"] = min(view) * vals["border"]
            corners = bounds(wafer, view, start.get("z"))
            for pos in corners.values():
                self.session.motion.check_valid_position(pos)
        except (WaferError, AxisExceeded) as exc:
            self.move_absolute(start)
            self.fail(str(exc))
        self.move_absolute(start)
        self.summary = {"wafer": wafer}
        self.log("Wafer center X %.3f Y %.3f, diameter %.3f mm" %
                 (wafer["x"], wafer["y"], 2 * wafer["radius"]))
        self.exposure_lock = self.imager_get_exposure()
        self.planner_set_xy3p_corners(corners)
        self.exposure_restore = None
