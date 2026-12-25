"""Deferred Die / Wafer setup for the scan queue. No GUI access here."""

import math

from uscope.microscope import MicroscopeStop
from uscope.planner.xy3p import planner_corners
from uscope.scripting import HeadlessScriptHost, input_defaults
from uscope.script.die_setup import Plugin as DiePlugin, SCAN_KEYS
from uscope.script.wafer_setup import Plugin as WaferPlugin


class FindFailed(ValueError):
    """The sample could not be located."""


def prepare(session, hconfig, stopped, log):
    """The queue already owns the microscope. Run the finder on its thread."""
    request = hconfig["auto_setup"]
    kind = request["kind"]
    start = request["start"]
    pc = hconfig["pconfig"]
    imager = pc["imager"]
    if request["objective"] != session.get_active_objective():
        raise ValueError("Batch needs objective " + request["objective"])
    if (session.objective_config()["x_view"] != imager["x_view"]
            or list(session.usc.imager.final_wh()) != list(imager["final_wh_hint"])):
        raise ValueError("Image geometry changed since this job was queued")
    axes = set("xyz" if session.microscope.has_z() else "xy")
    if set(start) != axes or not all(map(math.isfinite, start.values())):
        raise ValueError("Invalid automatic scan start")
    finder = {"die": DiePlugin, "wafer": WaferPlugin}[kind]

    class BatchFinder(finder):
        def check_running(self):
            if stopped():
                raise MicroscopeStop()
            super().check_running()

        def run_test(self):
            self.check_running()
            self.log("Auto %s: returning to %s" % (kind, start))
            self.move_absolute(start)
            if imager.get("properties"):
                session.imager.set_properties(imager["properties"])
                self.wait_imaging_ok()
            super().run_test()

        def planner_set_xy3p_corners(self, corners):
            # Keep this job independent of the live planner and its corners.
            self.corners = corners

    plugin = BatchFinder(session, host=HeadlessScriptHost(log_fn=log,
                                                         interactive=False))
    values = input_defaults(plugin.input_config())
    values.update(request["values"])
    for key in SCAN_KEYS:
        values.pop(key, None)
    plugin.run(input_=values, top_level=False)
    if stopped() or plugin.result_message == "Aborted":
        raise MicroscopeStop()
    if not plugin.succeeded():
        if plugin.error:
            raise FindFailed(plugin.error)
        raise RuntimeError(plugin.result_message)
    # The saved camera settings have already been applied. Replaying them
    # during planner startup would overwrite the finder's exposure lock.
    imager.pop("properties", None)
    if plugin.exposure_lock is not None:
        imager["lock_exposure"] = plugin.exposure_lock
    pc["points-xy3p"] = {
        "corners": planner_corners(session.usc, plugin.corners, imager["x_view"])
    }
    if kind == "wafer":
        pc["points-xy3p"]["wafer"] = plugin.summary["wafer"]
    pc["auto_setup"] = request
    return plugin
