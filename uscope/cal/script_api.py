"""
Calibration helpers behind the ScriptingPlugin convenience methods
Each takes the running plugin (ScriptJob) and uses its thread safe API
through a CalContext
"""

from uscope.cal.context import CalContext
from uscope.cal import session as cal_session


def calibrate_all_resolutions(plugin,
                              names=("dark_frame", "flat_field"),
                              quality="quick",
                              objectives=None,
                              apply=True):
    """See ScriptingPlugin.calibrate_all_resolutions()"""
    ctx = CalContext(plugin=plugin, quality=quality, prompt_fn=plugin.prompt)
    return cal_session.calibrate_all_resolutions(ctx,
                                                 plugin.session.microscope,
                                                 names=names,
                                                 quality=quality,
                                                 objectives=objectives,
                                                 apply=apply)


def white_balance_calibrate(plugin, quality="quick", apply=True):
    """See ScriptingPlugin.white_balance_calibrate()"""
    name = "white_balance"
    ctx = CalContext(plugin=plugin, quality=quality, prompt_fn=plugin.prompt)
    session = cal_session.CalSession(plugin.session.microscope, [name],
                                     quality=quality)
    result = session.run_collect_analyze(ctx)[name]
    plugin.log("White balance: " + result.message)
    if not result.ok:
        raise Exception("White balance failed: " + result.message)
    if apply:
        if result.extra.get("warning"):
            raise ValueError("Review white balance in Argus. " + result.message)
        session.apply_one(name)
    return result.entries[0].value["gains"]


def fiducial_check(plugin,
                   auto_exposure=False,
                   autofocus=False,
                   quality="quick",
                   track="fiducial",
                   center=False):
    """See ScriptingPlugin.fiducial_check()"""
    name = "fiducial"
    ctx = CalContext(plugin=plugin,
                     quality=quality,
                     prompt_fn=plugin.prompt,
                     options={
                         name: {
                             "auto_exposure": auto_exposure,
                             "autofocus": autofocus,
                             "track": track,
                             "center": center,
                         }
                     })
    session = cal_session.CalSession(plugin.session.microscope, [name],
                                     quality=quality)
    result = session.run_collect_analyze(ctx)[name]
    plugin.log("Fiducial check: " + result.message)
    return result
