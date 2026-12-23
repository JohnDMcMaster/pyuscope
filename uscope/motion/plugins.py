from uscope.motion import hal as cnc_hal
from uscope.motion.grbl import GrblHal

plugins = {}


def register_plugin(name, ctor):
    plugins[name] = ctor


def register_plugins():

    def mock_hal(usc_motion, kwargs):
        return cnc_hal.MockHal(**kwargs)

    register_plugin("mock", mock_hal)

    def grbl_ser(usc_motion, kwargs):
        grblc = usc_motion.j.get("grbl", {})
        port = grblc.get("port")
        ret = GrblHal(port=port, **kwargs)
        return ret

    register_plugin("grbl-ser", grbl_ser)
    # XXX: look into the network protocols
    # used by fluid nc


register_plugins()


def get_motion_hal(usc=None, usc_motion=None, log=None, microscope=None):
    assert microscope
    if usc is None:
        usc = microscope.usc
    if usc_motion is None:
        usc_motion = usc.motion
    if log is None:
        log = print
    name = usc_motion.hal()
    # log("get_motion_hal: %s" % name)
    ctor = plugins.get(name)
    if ctor is None:
        raise Exception("Unknown motion HAL %s" % name)

    return ctor(usc_motion, {"log": log, "microscope": microscope})


def configure_motion_hal(microscope):
    usc = microscope.usc
    usc_motion = usc.motion

    options = {
        "scalars": usc.get_motion_scalars(microscope),
        "backlash": usc_motion.backlash(),
        "backlash_compensation": usc_motion.backlash_compensation(),
        "soft_limits": usc_motion.soft_limits(),
        "use_wcs_offsets": usc_motion.use_wcs_offsets(),
    }

    # Escape hatch for system initialization
    grblj = usc_motion.j.get("grbl", {})
    if grblj.get("settings"):
        options["grbl_settings"] = grblj["settings"]
    commands = grblj.get("rc_pre_home")
    if commands:
        options["rc_pre_home"] = commands
    commands = grblj.get("rc_post_home")
    if commands:
        options["rc_post_home"] = commands

    microscope.motion.configure(options=options)
