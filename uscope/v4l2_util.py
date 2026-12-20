'''
https://github.com/antmicro/python3-v4l2/
'''
#
# Legacy engine, not a declared dependency
try:
    import v4l2
except ImportError:
    v4l2 = None

import pyrav4l2

import fcntl
import errno
import glob
from uscope.util import tostr


class V4L2ControlRWBase:
    def __init__(self, fd):
        assert fd is not None
        self.fd = fd

    def ctrls(self):
        assert 0, "required"

    def ctrl_set(self, name, val):
        assert 0, "required"

    def ctrl_get(self, name):
        assert 0, "required"

    @staticmethod
    def find_device(name):
        assert 0, "required"


"""
import v4l2
"""


class V4L2ControlRWOriginal(V4L2ControlRWBase):
    def __init__(self, fd):
        assert v4l2, "Need v4l2 module to use this engine"
        super().__init__(fd)

    @staticmethod
    def fd_get_device_controls_ex(fd, verbose=False):
        assert fd >= 0, fd
        # original enumeration method
        queryctrl = v4l2.v4l2_queryctrl(v4l2.V4L2_CID_BASE)

        verbose and print("Querying controls...")
        while queryctrl.id < v4l2.V4L2_CID_LASTP1:
            verbose and print(
                "check main %d (%d)" %
                (queryctrl.id, queryctrl.id - v4l2.V4L2_CID_BASE))
            try:
                fcntl.ioctl(fd, v4l2.VIDIOC_QUERYCTRL, queryctrl)
            except IOError as e:
                verbose and print(" res: no")
                # this predefined control is not supported by this device
                assert e.errno == errno.EINVAL
                queryctrl.id += 1
                continue
            verbose and print(" res: yes")
            yield (queryctrl, "user", queryctrl.id - v4l2.V4L2_CID_BASE)
            queryctrl = v4l2.v4l2_queryctrl(queryctrl.id + 1)

        queryctrl.id = v4l2.V4L2_CID_CAMERA_CLASS_BASE
        while queryctrl.id <= v4l2.V4L2_CID_PRIVACY:
            verbose and print(
                "check cam %d (%d)" %
                (queryctrl.id, queryctrl.id - v4l2.V4L2_CID_CAMERA_CLASS_BASE))
            try:
                fcntl.ioctl(fd, v4l2.VIDIOC_QUERYCTRL, queryctrl)
            except IOError as e:
                verbose and print(" res: no")
                # no more custom controls available on this device
                assert e.errno == errno.EINVAL
                queryctrl.id += 1
                continue
            verbose and print(" res: yes")
            yield (queryctrl, "cam",
                   queryctrl.id - v4l2.V4L2_CID_CAMERA_CLASS_BASE)
            queryctrl = v4l2.v4l2_queryctrl(queryctrl.id + 1)

        queryctrl.id = v4l2.V4L2_CID_PRIVATE_BASE
        while True:
            verbose and print(
                "check private %d (%d)" %
                (queryctrl.id, queryctrl.id - v4l2.V4L2_CID_PRIVATE_BASE))
            try:
                fcntl.ioctl(fd, v4l2.VIDIOC_QUERYCTRL, queryctrl)
            except IOError as e:
                verbose and print(" res: no")
                # no more custom controls available on this device
                assert e.errno == errno.EINVAL
                break
            verbose and print(" res: yes")
            yield (queryctrl, "private",
                   queryctrl.id - v4l2.V4L2_CID_PRIVATE_BASE)
            queryctrl = v4l2.v4l2_queryctrl(queryctrl.id + 1)

    @staticmethod
    def fd_get_device_controls(fd):
        for queryctrl, group, index in V4L2ControlRWOriginal.fd_get_device_controls_ex(
                fd):
            yield queryctrl

    '''
    Control: Red Balance
      Range: 0 - 1023
    Control: Blue Balance
      Range: 0 - 1023
    Control: Gain
      Range: 0 - 511
    Control: Exposure
      Range: 0 - 800
    '''

    # Return name of all controls
    @staticmethod
    def fd_ctrls(fd):
        ret = []
        for queryctrl in V4L2ControlRWOriginal.fd_get_device_controls(fd):
            if queryctrl.flags & v4l2.V4L2_CTRL_FLAG_DISABLED:
                continue

            ret.append(queryctrl.name.decode("ascii"))

        return ret

    @staticmethod
    def fd_dump_control_names(fd):
        print("valid control names")
        for queryctrl, group, index in V4L2ControlRWOriginal.fd_get_device_controls_ex(
                fd):
            print("  %s (%s: %d)" %
                  (queryctrl.name.decode("ascii"), group, index))
            if queryctrl.flags & v4l2.V4L2_CTRL_FLAG_DISABLED:
                print("    disabled")
            else:
                print("    range: %d to %d" %
                      (queryctrl.minimum, queryctrl.maximum))
                print("    default: %d" % (queryctrl.default, ))
                print("    step: %d" % (queryctrl.step, ))

    @staticmethod
    def fd_ctrl_get(fd, name):
        for queryctrl in V4L2ControlRWOriginal.fd_get_device_controls(fd):
            if queryctrl.flags & v4l2.V4L2_CTRL_FLAG_DISABLED:
                continue
            if queryctrl.name.decode("ascii") != name:
                continue

            control = v4l2.v4l2_control(queryctrl.id)
            fcntl.ioctl(fd, v4l2.VIDIOC_G_CTRL, control)
            return control.value

        V4L2ControlRWOriginal.fd_dump_control_names(fd)
        raise ValueError("Failed to find control %s" % name)

    @staticmethod
    def fd_ctrl_set(fd, name, value):
        for queryctrl in V4L2ControlRWOriginal.fd_get_device_controls(fd):
            if queryctrl.flags & v4l2.V4L2_CTRL_FLAG_DISABLED:
                continue
            if queryctrl.name.decode("ascii") != name:
                continue
            # print("Check %s: %d <= %d <= %d" % (name, queryctrl.minimum, value, queryctrl.maximum))
            if value < queryctrl.minimum or value > queryctrl.maximum:
                raise ValueError("Require %d <= %d <= %d" %
                                 (queryctrl.minimum, value, queryctrl.maximum))

            control = v4l2.v4l2_control(queryctrl.id, value)
            try:
                fcntl.ioctl(fd, v4l2.VIDIOC_S_CTRL, control)
            except:
                print("failed on", name, value)
                raise
            return

        V4L2ControlRWOriginal.fd_dump_control_names(fd)
        raise ValueError("Failed to find control %s" % name)

    @staticmethod
    def fd_ctrl_minmax(fd, name):
        for queryctrl in V4L2ControlRWOriginal.fd_get_device_controls(fd):
            if queryctrl.flags & v4l2.V4L2_CTRL_FLAG_DISABLED:
                continue
            if queryctrl.name.decode("ascii") != name:
                continue
            return queryctrl.minimum, queryctrl.maximum

        V4L2ControlRWOriginal.fd_dump_control_names(fd)
        raise ValueError("Failed to find control %s" % name)

    @staticmethod
    def dump_devices():
        print("Available devices:")
        cp = v4l2.v4l2_capability()
        for dev_name in sorted(glob.glob("/dev/video*")):
            vd = open(dev_name, "r")
            assert fcntl.ioctl(vd, v4l2.VIDIOC_QUERYCAP, cp) == 0
            vd.close()
            found_name = tostr(cp.card)
            print(f"  {found_name}")

    """
    Public API
    """

    @staticmethod
    def find_device(name):
        assert v4l2, "Need v4l2 module to use this engine"

        cp = v4l2.v4l2_capability()
        for dev_name in sorted(glob.glob("/dev/video*")):
            vd = open(dev_name, "r")
            assert fcntl.ioctl(vd, v4l2.VIDIOC_QUERYCAP, cp) == 0
            vd.close()
            found_name = tostr(cp.card)
            # print("card", dev_name, found_name, name)
            if found_name == name:
                return dev_name
        else:
            V4L2ControlRWOriginal.dump_devices()
            raise Exception(f"Failed to find video device {name}")

    def ctrls(self):
        return V4L2ControlRWOriginal.fd_ctrls(self.fd)

    def ctrl_set(self, name, val):
        V4L2ControlRWOriginal.fd_ctrl_set(self.fd, name, val)

    def ctrl_get(self, name):
        return V4L2ControlRWOriginal.fd_ctrl_get(self.fd, name)


# sudo pip3 install git+https://github.com/antmicro/pyrav4l2.git

# FIXME: needs path, not fd
# hack around to run some initial tests
dev_name_cache_hack = None


class V4L2ControlRWNew:
    def __init__(self, fd, dev_name=None):
        assert fd is not None
        self.fd = fd
        self.dev_name = dev_name or dev_name_cache_hack
        print("Opening", self.dev_name)
        self.dev = pyrav4l2.Device(self.dev_name)

        # Doesn't appear to have a name index?
        self.controls = {}
        for control in self.dev.controls:
            self.controls[control.name] = control

    def ctrls(self):
        ret = []
        for control in self.dev.controls:
            ret.append(control.name)
        return ret

    def ctrl_set(self, name, val):
        control = self.controls[name]
        # FIXME: hack
        if control.type == pyrav4l2.v4l2.V4L2_CTRL_TYPE_BOOLEAN:
            val = bool(val)
        # print("set", name, "val", val, "type", control.type, type(val))
        if isinstance(control, pyrav4l2.controls.Menu):
            item = pyrav4l2.controls.Item(ctrl_id=control.id, index=val)
            self.dev.set_control_value(control, item)
        else:
            self.dev.set_control_value(control, val)

    def ctrl_get(self, name):
        control = self.controls[name]
        ret = self.dev.get_control_value(control)
        if isinstance(control, pyrav4l2.controls.Menu):
            return ret.index
        else:
            return ret

    @staticmethod
    def dump_devices():
        print("Available devices:")
        for dev_name in sorted(glob.glob("/dev/video*")):
            dev = pyrav4l2.Device(dev_name)
            found_name = str(dev.device_name)
            print(f"  {found_name}")

    @staticmethod
    def find_device(name):
        global dev_name_cache_hack
        for dev_name in sorted(glob.glob("/dev/video*")):
            dev = pyrav4l2.Device(dev_name)
            found_name = str(dev.device_name)
            if found_name == name:
                dev_name_cache_hack = dev_name
                return dev_name
        else:
            V4L2ControlRWNew.dump_devices()
            raise Exception(f"Failed to find video device {name}")

    def dump_control_names(self):
        print("valid control names")
        for name, control in self.controls.items():
            print(f"  {name}: {control}")


"""
Alternate engine?
"""


def get_control_rw_class():
    # V4L2ControlRWOriginal (v4l2 module) is deprecated
    return V4L2ControlRWNew


def get_control_rw(fd, dev_name=None):
    """
    dev_name: /dev/video* the fd belongs to
    """
    return get_control_rw_class()(fd, dev_name=dev_name)


def find_device(name):
    return get_control_rw_class().find_device(name)


def list_devices():
    """
    Return [(device, card name)] for each /dev/video* that can be queried
    """
    ret = []
    for dev_name in sorted(glob.glob("/dev/video*")):
        try:
            ret.append((dev_name, str(pyrav4l2.Device(dev_name).device_name)))
        except Exception:
            pass
    return ret
