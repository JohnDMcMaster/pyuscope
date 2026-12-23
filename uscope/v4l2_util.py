"""
v4l2 device lookup and camera controls (pyrav4l2)
"""

import pyrav4l2

import glob


class V4L2Controls:
    """
    Camera controls by name
    """

    def __init__(self, dev_name):
        self.dev_name = dev_name
        self.dev = pyrav4l2.Device(dev_name)
        self.controls = {control.name: control for control in self.dev.controls}

    def ctrls(self):
        return list(self.controls)

    def ctrl_set(self, name, val):
        control = self.controls[name]
        if control.type == pyrav4l2.v4l2.V4L2_CTRL_TYPE_BOOLEAN:
            val = bool(val)
        if isinstance(control, pyrav4l2.controls.Menu):
            val = pyrav4l2.controls.Item(ctrl_id=control.id, index=val)
        self.dev.set_control_value(control, val)

    def ctrl_get(self, name):
        control = self.controls[name]
        ret = self.dev.get_control_value(control)
        if isinstance(control, pyrav4l2.controls.Menu):
            return ret.index
        return ret

    def dump_control_names(self):
        print("valid control names")
        for name, control in self.controls.items():
            print(f"  {name}: {control}")


def list_devices():
    """
    Return [(device, card name)] for each /dev/video* that can be queried
    """
    ret = []
    for dev_name in sorted(glob.glob("/dev/video*")):
        try:
            ret.append((dev_name, str(pyrav4l2.Device(dev_name).device_name)))
        except Exception:
            # Ex: metadata node, no permission
            pass
    return ret


def find_device(name):
    """
    First /dev/video* with this card name. Raises LookupError
    """
    devices = list_devices()
    for dev_name, card in devices:
        if card == name:
            return dev_name
    raise LookupError(f"Failed to find video device {name}. Have: " +
                      (", ".join(card for _dev, card in devices) or "none"))
