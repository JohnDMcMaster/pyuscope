"""
[HLP:$$ $# $G $I $N $x=val $Nx=line $J=line $SLP $C $X $H ~ ! ? ctrl-x]
ok

Case insensitive best I can tell
"""

from uscope.motion.hal import MotionHAL, MotionCritical, MotionAlarm, MotionHeld
from uscope import util
from uscope.motion.motion_util import parse_move
from uscope.util import tobytes, tostr
from uscope.config import get_bc, get_microscope_configs_dir, list_microscopes

import fcntl
import psutil
import termios
import serial
import json
import re
import time
import os
import threading
import glob
import struct
import hashlib
from bitarray import bitarray


class GrblException(Exception):
    pass


class Timeout(GrblException):
    pass


class HomingFailed(GrblException):
    pass


class Estop(GrblException, MotionAlarm):
    pass


class LimitSwitchActive(Estop):
    pass


class NoGRBL(GrblException):
    pass


class PortBusy(GrblException):
    """Another program (ex: Argus and a web server) uses the controller"""


class GrblAlarm(GrblException, MotionAlarm):
    """
    Controller is in Alarm (or Door) state and won't move until cleared
    ex: limit switch hit, homing failed, hard reset
    """
    pass


ESTOP_MSG = "Emergency stop is activated. Check estop button and/or power supply and then re-home"
# Multi line responses ($$, $#): the default serial timeout leaves little margin
LONG_TIMEOUT = 1.0
LIMIT_SWITCH_MSG = "Limit switch tripped. Manually move away from limit switches and then re-home"
# Moves without a requested velocity (mm / min, machine units)
GRBL_DEFAULT_FEED = 1000
# Status poll while waiting for a move to finish (sec)
GRBL_IDLE_POLL = 0.1


def alarm_msg_exception(s):
    """
    Exception for a controller message that means it won't move, else None
    s: a [MSG:...] line or raw flushed text
    """
    if "Estop is activated" in s:
        return Estop(ESTOP_MSG)
    if "Check Limits" in s:
        return LimitSwitchActive(LIMIT_SWITCH_MSG)
    if "Reset to continue" in s:
        return GrblAlarm(
            "Controller halted (ex: hard limit) and needs a reset")
    return None


def default_port():
    port = os.getenv("GRBL_PORT", None)
    if port:
        return port
    # https://github.com/Labsmore/pyuscope/issues/62
    # /dev/serial/by-id/usb-1a86_USB_Serial-if00-port0
    # When two are plugged in only one shows up
    ports = glob.glob("/dev/serial/by-id/usb-1a86_USB_Serial-*")
    if len(ports) == 0:
        raise NoGRBL("Failed to auto detect any GRBL serial ports")
    if len(ports) == 1:
        return ports[0]
    raise Exception("Need explicit GRBL serial port (ie GRBL_PORT=/dev/blah)")


def trim_data_line(l):
    # print("test", l)
    assert l[0] == "[" and l[-1] == "]", "bad data line: %r" % (l, )
    return l[1:-1]


def trim_status_line(l):
    if len(l) < 2:
        raise ValueError("bad status line, len=%u" % len(l))
    # print("test", l)
    assert l[0] == "<" and l[-1] == ">", "bad status line: %r" % (l, )
    return l[1:-1]


def format_axis3(v):
    """
    Rounding errors on float can cause fine positioning errors?
    """
    ret = "%0.3f" % v
    # print("axis3", ret)
    return ret


"""
https://www.sainsmart.com/blogs/news/grbl-v1-1-quick-reference
"""

error_i2s = {
    1: "GCode Command letter was not found",
    2: "GCode Command value invalid or missing",
    3: "Grbl '$' not recognized or supported",
    4: "Negative value for an expected positive value",
    5: "Homing fail. Homing not enabled in settings",
    6: "Min step pulse must be greater than 3usec",
    7: "EEPROM read failed. Default values used",
    8: "Grbl '$' command Only valid when Idle",
    9: "GCode commands invalid in alarm or jog state",
    10: "Soft limits require homing to be enabled",
    11: "Max characters per line exceeded. Ignored",
    12: "Grbl '$' setting exceeds the maximum step rate",
    13: "Safety door opened and door state initiated",
    14: "Build info or start-up line > EEPROM line length",
    15: "Jog target exceeds machine travel, ignored",
    16: "Jog Cmd missing '=' or has prohibited GCode",
    17: "Laser mode requires PWM output",
    20: "Unsupported or invalid GCode command",
    21: "> 1 GCode command in a modal group in block",
    22: "Feed rate has not yet been set or is undefined",
    23: "GCode command requires an integer value",
    24: "> 1 GCode command using axis words found",
    25: "Repeated GCode word found in block",
    26: "No axis words found in command block",
    27: "Line number value is invalid",
    28: "GCode Cmd missing a required value word",
    29: "G59.x WCS are not supported",
    30: "G53 only valid with G0 and G1 motion modes",
    31: "Unneeded Axis words found in block",
    32: "G2/G3 arcs need >= 1 in-plane axis word",
    33: "Motion command target is invalid",
    34: "Arc radius value is invalid",
    35: "G2/G3 arcs need >= 1 in-plane offset word",
    36: "Unused value words found in block",
    37: "G43.1 offset not assigned to tool length axis",
    38: "Tool number greater than max value",
}

alarm_i2s = {
    1: "Hard limit triggered. Position Lost",
    2: "Soft limit alarm, position kept. Unlock is Safe",
    3: "Reset while in motion. Position lost",
    4: "Probe fail. Probe not in expected initial state",
    5: "Probe fail. Probe did not contact the work",
    6: "Homing fail. The active homing cycle was reset",
    7: "Homing fail. Door opened during homing cycle",
    8: "Homing fail. Pull off failed to clear limit switch",
    9: "Homing fail. Could not find limit switch",
}

config_i2s = {
    0: "Step pulse, microseconds",
    1: "Step idle delay, milliseconds",
    2: "Step port invert, XYZmask*",
    3: "Direction port invert, XYZmask*",
    4: "Step enable invert, (0=Disable, 1=Invert)",
    5: "Limit pins invert, (0=N-Open. 1=N-Close)",
    6: "Probe pin invert, (0=N-Open. 1=N-Close)",
    10:
    "Status report, ‘?’ status.  0=WCS position, 1=Machine position, 2= plan/buffer and WCS position, 3=plan/buffer and Machine position",
    11: "Junction deviation, mm",
    12: "Arc tolerance, mm",
    13: "Report in inches, (0=mm. 1=Inches)**",
    20: "Soft limits, (0=Disable. 1=Enable, Homing must be enabled)",
    21: "Hard limits, (0=Disable. 1=Enable)",
    22: "Homing cycle, (0=Disable. 1=Enable)",
    23: "Homing direction invert, XYZmask* Sets which corner it homes to",
    24: "Homing feed, mm/min",
    25: "Homing seek, mm/min",
    26: "Homing debounce, milliseconds",
    27: "Homing pull-off, mm",
    30: "Max spindle speed, RPM",
    31: "Min spindle speed, RPM",
    32: "Laser mode, (0=Off, 1=On)",
    100: "Number of X steps to move 1mm",
    101: "Number of Y steps to move 1mm",
    102: "Number of Z steps to move 1mm",
    110: "X Max rate, mm/min",
    111: "Y Max rate, mm/min",
    112: "Z Max rate, mm/min",
    120: "X Acceleration, mm/sec^2",
    121: "Y Acceleration, mm/sec^2",
    122: "Z Acceleration, mm/sec^2",
    130: "X Max travel, mm Only for Homing and Soft Limits",
    131: "Y Max travel, mm Only for Homing and Soft Limits",
    132: "Z Max travel, mm Only for Homing and Soft Limits",
}

# $# parameters
offset_k2s = {
    "G54": "Work coordinate system 1",
    "G55": "Work coordinate system 2",
    "G56": "Work coordinate system 3",
    "G57": "Work coordinate system 4",
    "G58": "Work coordinate system 5",
    "G59": "Work coordinate system 6",
    "G28": "Predefined position (G28)",
    "G30": "Predefined position (G30)",
    "G92": "Coordinate offset (G92)",
    "TLO": "Tool length offset",
    "PRB": "Last probe (position:success)",
}

# ? status report fields
status_k2s = {
    "MPos": "Machine position",
    "WPos": "Work position",
    "WCO": "Work coordinate offset",
    "Bf": "Buffer (planner blocks, RX bytes free)",
    "Ln": "Line number",
    "F": "Feed rate",
    "FS": "Feed rate, spindle speed",
    "Pn": "Input pins active",
    "Ov": "Overrides (feed, rapid, spindle %)",
    "A": "Accessories",
}

# $G parser state words
parser_c2s = {
    "G0": "Rapid motion",
    "G1": "Linear motion",
    "G2": "Arc CW",
    "G3": "Arc CCW",
    "G38.2": "Probe",
    "G38.3": "Probe",
    "G38.4": "Probe",
    "G38.5": "Probe",
    "G80": "Motion cancel",
    "G54": "Work coordinate system 1",
    "G55": "Work coordinate system 2",
    "G56": "Work coordinate system 3",
    "G57": "Work coordinate system 4",
    "G58": "Work coordinate system 5",
    "G59": "Work coordinate system 6",
    "G17": "XY plane",
    "G18": "ZX plane",
    "G19": "YZ plane",
    "G20": "Units: inches",
    "G21": "Units: mm",
    "G90": "Absolute distance",
    "G91": "Incremental distance",
    "G91.1": "Incremental arc distance",
    "G93": "Inverse time feed",
    "G94": "Units per minute feed",
    "G43.1": "Dynamic tool length offset",
    "G49": "Tool length offset cancel",
    "M0": "Program pause",
    "M1": "Program optional pause",
    "M2": "Program end",
    "M30": "Program end",
    "M3": "Spindle CW",
    "M4": "Spindle CCW",
    "M5": "Spindle off",
    "M7": "Mist coolant",
    "M8": "Flood coolant",
    "M9": "Coolant off",
    "T": "Tool (pyuscope may use as homed flag)",
    "F": "Feed rate",
    "S": "Spindle speed",
}
"""
Firmware configuration
Cannot be changed after build w/o reflashing
vm1: V
    VARIABLE_SPINDLE
x1: VZL
    VARIABLE_SPINDLE
    HOMING_FORCE_SET_ORIGIN
    HOMING_INIT_LOCK_N
Settings ending in _N are inverted
"""
info_c2s = {
    'V': "VARIABLE_SPINDLE",
    'N': "USE_LINE_NUMBERS",
    'M': "ENABLE_M7",
    'C': "COREXY",
    'P': "PARKING_ENABLE",
    'Z': "HOMING_FORCE_SET_ORIGIN",
    'H': "HOMING_SINGLE_AXIS_COMMANDS",
    'T': "LIMITS_TWO_SWITCHES_ON_AXES",
    'A': "ALLOW_FEED_OVERRIDE_DURING_PROBE_CYCLES",
    'D': "USE_SPINDLE_DIR_AS_ENABLE_PIN",
    '0': "SPINDLE_ENABLE_OFF_WITH_ZERO_SPEED",
    'S': "ENABLE_SOFTWARE_DEBOUNCE",
    'R': "ENABLE_PARKING_OVERRIDE_CONTROL",
    # Inverted
    'L': "HOMING_INIT_LOCK_N",
    '+': "ENABLE_SAFETY_DOOR_INPUT_PIN",
    '*': "ENABLE_RESTORE_EEPROM_WIPE_ALL_N",
    '$': "ENABLE_RESTORE_EEPROM_DEFAULT_SETTINGS_N",
    '#': "ENABLE_RESTORE_EEPROM_CLEAR_PARAMETERS_N",
    'I': "ENABLE_BUILD_INFO_WRITE_COMMAND_N",
    'E': "FORCE_BUFFER_SYNC_DURING_EEPROM_WRITE_N",
    'W': "FORCE_BUFFER_SYNC_DURING_WCO_CHANGE_N",
    '2': "ENABLE_DUAL_AXIS",
}


def alarm_line_str(l):
    """ALARM:1 => ALARM:1 (Hard limit triggered. Position Lost)"""
    try:
        return f"{l} ({alarm_i2s[int(l.split(':')[1])]})"
    except (ValueError, IndexError, KeyError):
        return l


def status_is_alarm(status):
    """
    Is this a GRBL machine state that blocks motion until cleared?
    Alarm, Door:0 .. Door:3
    """
    return status == "Alarm" or status.startswith("Door")


def status_is_hold(status):
    """
    Feed hold: Hold:1 (decelerating) or Hold:0 (halted)
    Stays halted until an explicit cycle start (~). Not a fault
    """
    return status.startswith("Hold")


def parse_dollar_settings(lines):
    """
    $$ lines => [("$0", "10", "Step pulse, microseconds"), ...]
    Some controllers append a comment: $100=500.000 (x axis pulse:step/mm)
    """
    ret = []
    for l in lines:
        l = l.strip()
        if not l.startswith("$") or "=" not in l:
            continue
        config, _paren, comment = l.partition("(")
        comment = comment.replace(")", "").strip()
        k, v = config.split("=", 1)
        try:
            description = config_i2s.get(int(k[1:]), "")
        except ValueError:
            description = ""
        ret.append((k, v.strip(), description or comment or ""))
    return ret


def parse_hash(lines):
    """
    $# lines (brackets already trimmed) => [("G54", "0.000,0.000,0.000"), ...]
    """
    ret = []
    for l in lines:
        if ":" not in l:
            continue
        k, v = l.split(":", 1)
        ret.append((k, v))
    return ret


def settings_commands(settings):
    """
    Microscope config grbl.settings => GRBL commands
    {"$100": 500.0, "$22": 0} => ["$100=500.0", "$22=0"]
    """
    ret = []
    for k, v in (settings or {}).items():
        if not re.match(r"^\$\d+$", k):
            raise ValueError("Bad GRBL setting %r: expect ex: \"$100\"" %
                             (k, ))
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise ValueError("Bad GRBL setting %s value %r" % (k, v))
        ret.append("%s=%s" % (k, v))
    return ret


def check_rc_commands(commands, name):
    """$N=V belongs in grbl.settings so config layers can override it"""
    for command in commands or []:
        if re.match(r"\s*\$\d+\s*=", command):
            raise ValueError(
                "grbl.%s: %r is a setting. Move it to grbl.settings" %
                (name, command))


def settings_rates(settings):
    """
    Max rate ($110-$112) / acceleration ($120-$122) from grbl.settings
    Returns (velocities, accelerations) dicts with only the axes set
    """
    reg2axis = {
        "$110": ("v", "x"),
        "$111": ("v", "y"),
        "$112": ("v", "z"),
        "$120": ("a", "x"),
        "$121": ("a", "y"),
        "$122": ("a", "z"),
    }
    ret = {"v": {}, "a": {}}
    for k, v in (settings or {}).items():
        if k not in reg2axis:
            continue
        which, axis = reg2axis[k]
        ret[which][axis] = float(v)
    return ret["v"], ret["a"]


class GrblError(Exception):

    def __init__(self, msg):
        # error:9
        self.code = None
        try:
            if "error" in msg:
                code = int(msg.split(":")[1])
                self.code = code
                human = error_i2s[code]
                new_msg = f"error {code} ({human})"
            else:
                new_msg = f"unknown error {msg}"
        except (ValueError, IndexError, KeyError):
            new_msg = f"unknown error {msg}"
        super().__init__(new_msg)


def exc_str(e):
    # Bare asserts have no message
    return f"{type(e).__name__}: {e}"


class GrblStats:
    """
    Communication counters / last events for diagnostics (Argus GRBL tab)
    Updated from the motion thread, read from the GUI => everything under lock
    Observation only: must not change protocol behavior
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.tconnect = time.time()
        # Not cleared by reset(): age of the link, not a counter
        self.tlast_rx = None
        self.reset()

    def reset(self):
        with self.lock:
            self.treset = time.time()
            self.counters = {}
            self.error_codes = {}
            self.alarm_codes = {}
            # name => {"time": t, ...}
            self.last = {}
            # kind => [n, sum, max, last]
            self.latencies = {}

    def inc(self, k, n=1):
        with self.lock:
            self.counters[k] = self.counters.get(k, 0) + n

    def event(self, k, **kwargs):
        with self.lock:
            kwargs["time"] = time.time()
            self.last[k] = kwargs

    def rx(self, kind, dt):
        """Good response after dt seconds"""
        with self.lock:
            self.tlast_rx = time.time()
            l = self.latencies.setdefault(kind, [0, 0.0, 0.0, 0.0])
            l[0] += 1
            l[1] += dt
            l[2] = max(l[2], dt)
            l[3] = dt

    def error_line(self, line, command):
        try:
            code = int(line.split(":")[1])
        except (ValueError, IndexError):
            code = None
        with self.lock:
            self.counters["errors"] = self.counters.get("errors", 0) + 1
            self.error_codes[code] = self.error_codes.get(code, 0) + 1
            self.last["error"] = {
                "time": time.time(),
                "code": code,
                "message": error_i2s.get(code, line),
                "command": command,
            }

    def alarm(self, code, source):
        """code: ALARM:N number, or None for Alarm state with no code seen"""
        with self.lock:
            self.counters["alarms"] = self.counters.get("alarms", 0) + 1
            self.alarm_codes[code] = self.alarm_codes.get(code, 0) + 1
            self.last["alarm"] = {
                "time": time.time(),
                "code": code,
                "message": alarm_i2s.get(code, source),
            }

    def snapshot(self):
        with self.lock:
            return {
                "tconnect": self.tconnect,
                "treset": self.treset,
                "tlast_rx": self.tlast_rx,
                "counters": dict(self.counters),
                "error_codes": dict(self.error_codes),
                "alarm_codes": dict(self.alarm_codes),
                "last": dict((k, dict(v)) for k, v in self.last.items()),
                "latencies": dict(
                    (k, list(v)) for k, v in self.latencies.items()),
            }


def reformat_config(s):
    """
    "$0=10 (step pulse,usec)",
    to
    ("$0=10", "step pulse,usec")
    """
    s = s.strip()
    if "(" in s:
        config, comment = s.split("(")
        comment = comment.replace(")", "").strip()
        config = config.strip()
        return config, comment
    else:
        return s, None


def print_config(s, prefix="", log=print):
    config, comment = reformat_config(s)
    if comment:
        log(f'{prefix}"{config}", //{comment}')
    else:
        log(f'{prefix}"{config}",')


def print_configs(l, log=print):
    for s in l:
        print_config(s, prefix="", log=log)


def port_users(port):
    """
    Other processes that have a device open (those we may look at):
    ["name (pid)"]
    """
    ret = []
    port = os.path.realpath(port)
    for proc in psutil.process_iter():
        if proc.pid == os.getpid():
            continue
        try:
            fds = f"/proc/{proc.pid}/fd"
            if any(
                    os.path.realpath(os.path.join(fds, fd)) == port
                    for fd in os.listdir(fds)):
                ret.append("%s (pid %u)" %
                           (" ".join(proc.cmdline()[:3]) or proc.name(),
                            proc.pid))
        except (OSError, psutil.Error):
            pass
    return ret


def lock_port(f, port, timeout=1.0):
    """
    Two programs talking to one controller garble each other's commands and
    status. Raises PortBusy. The lock ends with f
    timeout: the other one may just be exiting
    """
    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.time() > deadline:
                users = ", ".join(port_users(port)) or "another program"
                raise PortBusy(
                    f"Motion controller {port} is in use by {users}. "
                    "Close it first") from None
            time.sleep(0.1)


class GRBLSer:

    def __init__(
            self,
            port=None,
            # All commands I've seen so far complete responses in < 10 ms
            # so this should be plenty of margin for now
            ser_timeout=0.15,
            flush=True,
            verbose=None):
        self.serial = None
        self.stats = GrblStats()
        if port is None:
            port = default_port()
        self.verbose = verbose if verbose is not None else bool(
            int(os.getenv("GRBLSER_VERBOSE", "0")))
        # For debugging concurrency issue
        self.check_threads = get_bc().dev_mode()
        self.last_thread = None
        self.ser_timeout = ser_timeout
        # Saw [MSG:Reset to continue]: GRBL ignores commands until ^X
        self.critical_alarm = False

        self.verbose and print("opening %s in thread %s" %
                               (port, threading.get_ident()))

        # workaround for pyserial toggling flow control lines on open
        # Other the MCU will reboot on open
        # https://github.com/pyserial/pyserial/issues/124
        # O_NOCTTY: a service (no terminal) would adopt the port as its
        # controlling terminal and be killed by SIGHUP if it's unplugged
        f = open(port,
                 opener=lambda fn, flags: os.open(fn, flags | os.O_NOCTTY))
        try:
            lock_port(f, port)
        except PortBusy:
            f.close()
            raise
        attrs = termios.tcgetattr(f)
        """
       HUPCL  Lower modem control lines after last process closes the
              device (hang up).

       TCSAFLUSH
              the change occurs after all output written to the object
              referred by fd has been transmitted, and all input that
              has been received but not read will be discarded before
        """
        attrs[2] = attrs[2] & ~termios.HUPCL
        termios.tcsetattr(f, termios.TCSAFLUSH, attrs)
        f.close()

        # Now carefuly do an open
        self.serial = serial.Serial(
            port,
            baudrate=115200,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            rtscts=False,
            dsrdtr=False,
            xonxoff=False,
            timeout=ser_timeout,
            # Blocking writes
            writeTimeout=None,
            # Same lock as lock_port(), held until closed
            exclusive=True)

        if flush:
            # Try to abort an in progress command
            # ^X will also work but resets whole controller
            # ^C does not work
            # WARNING: ! will also freeze most commands but not ?
            # they will buffer into unfrozen
            self.flush()

    def close(self):
        if self.serial:
            self.serial.close()
            self.serial = None

    def __del__(self):
        self.close()

    def flush(self):
        """
        Wait to see if there is anything in progress

        NOTE: blue system
        flushing b'[MSG:Estop is activated!]\r\nok\r\n[MSG:Estop is activated!]\r\nok\r\n'
        """
        self.stats.inc("flushes")
        self.serial.flushInput()
        self.serial.flushOutput()
        timeout = self.serial.timeout
        try:
            self.serial.timeout = 0.1
            while True:
                c = self.serial.read(1024)
                if not c:
                    return
                self.stats.inc("flushed_bytes", len(c))
                self.stats.event("flush_discard", data=repr(c[:80]))
                s = c.decode("ascii", errors="replace")
                if "Reset to continue" in s:
                    self.critical_alarm = True
                e = alarm_msg_exception(s)
                if e:
                    raise e
        finally:
            self.serial.timeout = timeout

    def update_check_thread(self):
        self.last_thread = threading.get_ident()
        if self.check_threads:
            print("grbl thread updated: %s" % threading.get_ident())

    def tx(self, out, nl=True):
        self.verbose and print("tx '%s'" % (out, ))

        if self.check_threads:
            if self.last_thread:
                assert self.last_thread == threading.get_ident(), (
                    self.last_thread, threading.get_ident())
            else:
                self.update_check_thread()

        if nl:
            out = out + '\r'
        out = out.encode('ascii')
        # util.hexdump(out)
        self.serial.write(out)
        self.serial.flush()

    def txb(self, out):
        # self.verbose and print("tx '%s'" % (out, ))
        # util.hexdump(out)
        self.serial.write(out)
        self.serial.flush()

    def readline(self):
        tstart = time.time()
        b = self.serial.readline()
        if self.verbose:
            tend = time.time()
            print("rx %u bytes in %0.3f sec" % (len(b), tend - tstart))
            if self.verbose >= 2:
                util.hexdump(b)
        # Reset / line noise can contain high bytes: let callers see garbage
        # (and retry / recover) rather than raise from deep in the protocol
        return b.decode("ascii", errors="replace").strip()

    def async_line(self, l):
        """
        Unsolicited line that can show up in the middle of any response
        ex: ALARM:1, [MSG:Reset to continue], [MSG:Check Limits]
        Returns True if l is one (and has been accounted for)
        """
        if l.startswith("ALARM:"):
            try:
                self.stats.alarm(int(l.split(":")[1]), l)
            except ValueError:
                self.stats.alarm(None, l)
            return True
        if l.startswith("[MSG:") and l.endswith("]"):
            self.stats.inc("messages")
            self.stats.event("message", line=l)
            if "Reset to continue" in l:
                self.critical_alarm = True
            return True
        return False

    def txrxs(self, out, nl=True, trim_data=True, timeout=None):
        """
        Send a command and return array of lines before ok line
        """
        if timeout is None:
            timeout = self.ser_timeout
        self.stats.inc("commands")
        self.tx(out, nl=nl)
        ret = []
        # Raised once the response completes so the next command starts in sync
        alarm = None
        tstart = time.time()
        while True:
            if time.time() - tstart > timeout:
                self.stats.inc("timeouts")
                self.stats.event("timeout", command=out)
                raise Timeout(f"Timed out after {timeout} sec")
            l = self.readline().strip()
            self.verbose and print("rx '%s'" % (l, ))
            if not l:
                continue
            elif l == "ok":
                self.stats.inc("oks")
                self.stats.rx("command", time.time() - tstart)
                if alarm:
                    raise alarm
                return ret
            elif l.find("error") == 0:
                self.stats.error_line(l, out)
                if alarm:
                    raise alarm
                raise GrblError(l)
            elif self.async_line(l):
                alarm = alarm_msg_exception(l) or alarm
                if l.startswith("ALARM:"):
                    # Raw callers want it (ex: h() detects failed homing)
                    if not trim_data:
                        ret.append(l)
                    elif not alarm:
                        alarm = GrblAlarm(alarm_line_str(l))
            # Late reply to an earlier ? (ex: it timed out)
            elif l[0] == "<" and l[-1] == ">":
                self.stats.inc("stale_status_lines")
                self.stats.event("stale_status_line", line=l, command=out)
            else:
                if trim_data and not (l[0] == "[" and l[-1] == "]"):
                    # trim_data asserts on these
                    self.stats.inc("unexpected_lines")
                    self.stats.event("unexpected_line", line=l, command=out)
                if trim_data:
                    ret.append(trim_data_line(l))
                else:
                    ret.append(l)

    def txrx0(self, out, nl=True):
        """
        Send a command and expect nothing back before ok
        """
        ret = self.txrxs(out, nl=nl)
        assert len(ret) == 0, "%s: expected no reply, got %r" % (out, ret)

    def txrx(self, out, nl=True):
        """
        Send a command and expect one line back before ok
        """
        ret = self.txrxs(out, nl=nl)
        assert len(ret) == 1, "%s: expected 1 reply line, got %r" % (out, ret)
        return ret[0]

    def help(self):
        """
        [HLP:$$ $# $G $I $N $x=val $Nx=line $J=line $SLP $C $X $H ~ ! ? ctrl-x]
        """
        return self.txrx("$")

    def reset(self):
        """
        ^X
        Grbl 1.1f ['$' for help]
        """
        self.stats.inc("resets")
        self.stats.event("reset")
        self.tx("\x18", nl=False)
        # Leave recovery to higher level logic
        """
        l = self.readline().strip()
        assert l == ""
        l = self.readline().strip()
        assert "Grbl" in l, l
        """

    def tilda(self):
        """Cycle Start/Resume from Feed Hold, Door or Program pause"""
        self.tx("~", nl=False)

    def exclamation(self):
        """Feed Hold – Stop all motion"""
        self.tx("!", nl=False)

    def dollar(self):
        """
        $$
        $0=10
        $1=25
        $2=0
        $3=2
        $4=0
        $5=0
        $6=0
        $10=1
        $11=0.010
        $12=0.002
        $13=0
        $20=0
        $21=0
        $22=0
        $23=0
        $24=25.000
        $25=500.000
        $26=250
        $27=1.000
        $30=1000
        $31=0
        $32=0
        $100=800.000
        $101=800.000
        $102=800.000
        $110=1000.000
        $111=1000.000
        $112=600.000
        $120=30.000
        $121=30.000
        $122=30.000
        $130=200.000
        $131=200.000
        $132=200.000
        """
        # ~1.1 KB: 0.11 s at 115200 baud alone
        return self.txrxs("$$",
                          trim_data=False,
                          timeout=max(self.ser_timeout, LONG_TIMEOUT))

    def hash(self):
        """
        [G54:0.000,0.000,0.000]
        [G55:0.000,0.000,0.000]
        [G56:0.000,0.000,0.000]
        [G57:0.000,0.000,0.000]
        [G58:0.000,0.000,0.000]
        [G59:0.000,0.000,0.000]
        [G28:0.000,0.000,0.000]
        [G30:0.000,0.000,0.000]
        [G92:0.000,0.000,0.000]
        [TLO:0.000]
        [PRB:0.000,0.000,0.000:0]
        ok
        """
        return self.txrxs("$#", timeout=max(self.ser_timeout, LONG_TIMEOUT))

    def question(self):
        """
        <Idle|MPos:0.000,0.000,0.000|FS:0,0|WCO:0.000,0.000,0.000>
        <Idle|MPos:0.000,0.000,0.000|FS:0,0|Ov:100,100,100>
        <Idle|MPos:0.000,0.000,0.000|FS:0,0>
        """
        self.tx("?", nl=False)
        tstart = time.time()
        while True:
            l = self.readline()
            self.verbose and print("rx '%s'" % (l, ))
            # Skip blank lines (ex: stray newline before the status report)
            # and unsolicited messages (ex: ALARM:1 right after a limit trip)
            # The status report itself still says Alarm
            if l and not self.async_line(l):
                if not (l[0] == "<" and l[-1] == ">"):
                    # trim_status_line rejects it below
                    self.stats.inc("garbled_status_lines")
                    self.stats.event("garbled_status_line", line=l)
                l = trim_status_line(l)
                if l:
                    self.stats.rx("status", time.time() - tstart)
                    return l
            if time.time() - tstart > self.ser_timeout:
                self.stats.inc("timeouts")
                self.stats.event("timeout", command="?")
                raise Timeout(f"No status report after {self.ser_timeout} sec")

    def c(self):
        """
        $C
        """

    def g(self):
        """
        $G
        [GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]
        """
        return self.txrx("$G")

    def h(self, timeout=None):
        """
        2023-09-04
        timeout was 120, but now that it homes in one pass needs to be longer
        Move to 180

        run homing cycle
        Can take a long time, easily 85 seconds
        Doesn't seem to be a way to get status while its running
        
        From homed positioned it took about 85 seconds to re-home
        
        from really far on z
        actually crashed and rebooted...
        10 or 15 sec
        output
            ALARM:9
            ok
            
            Grbl 1.1h ['$' for help]
            [MSG:'$H'|'$X' to unlock]
        """
        if timeout is None:
            timeout = 240

        lines = self.txrxs("$H", trim_data=False, timeout=timeout)
        for line in lines:
            if line.find("ALARM") >= 0:
                raise HomingFailed()

    def i(self):
        """
        [VER:1.1f.20170801:]
        [OPT:V,15,128]
        ok

        "VER:ARM32 V2.2.20220826:",
        "OPT:VZL,35,254",
        """
        return self.txrxs("$I")

    def info(self):
        ver, opt = self.i()
        return ver, opt

    def j(self, command):
        """
        $J=G90 X0.0 Y0.0 F1
        """
        try:
            self.txrx0("$J=" + command)
        except GrblError as e:
            # Jogs are accepted while jogging => only Alarm / Door rejects
            if e.code == 9:
                raise GrblAlarm(
                    "Controller in alarm state: motion refused") from e
            raise

    def n(self):
        """
        $N
        $N0=
        $N1=
        """
        return self.txrxs("$N")

    def x(self):
        """
        Clear alarm
        """
        self.txrx0("$X")

    def jog_cancel(self):
        """
        Immediately cancels the current jog state by a feed hold and
        automatically flushing any remaining jog commands in the buffer.
        """
        self.stats.inc("jog_cancel_bytes")
        self.txb(b"\x85")

    def in_reset(self):
        self.tx("?", nl=False)
        l = self.readline()
        # print("got", len(l), l)
        # Line shoudl be quite long and have markers
        if len(l) > 4 and "<" in l and ">" in l:
            # Connection ok, no need to
            return False
        return True

    def reset_recover(self):
        self.stats.inc("reset_recovers")
        self.stats.event("reset_recover")
        # Prompt should come in about 1.5 seconds from start
        tbegin = time.time()
        while time.time() - tbegin < 2.0:
            l = self.readline()
            if len(l):
                break
        else:
            raise Exception(
                "Timed out reestablishing communications. Limit switch? Force reboot GRBL or re-plug USB cable"
            )

        # Initial response should be newline
        # Wait until grbl reset prompt
        tstart = time.time()
        while time.time() - tstart < 1.0:
            # Grbl 1.1f ['$' for help]
            if "Grbl" in l:
                break
            # Normal timeout here?
            # Should be moving quickly now
            l = self.readline()


"""
Emulate a GRBL serial port for testng on the go
"""

# Scales the emulated serial / reset latency
# Unit tests set PYUSCOPE_MOCK_LATENCY=0 to run fast
MOCK_LATENCY = float(os.getenv("PYUSCOPE_MOCK_LATENCY", "1.0"))


def mock_sleep(t):
    time.sleep(t * MOCK_LATENCY)


class MockGRBLSer(GRBLSer):
    STATE_RESET = None
    STATE_IDLE = "Idle"

    def __init__(
            self,
            port="/dev/ttyUSB0",
            # some boards take more than 1 second to reset
            ser_timeout=3.0,
            flush=True,
            verbose=None):
        print("GRBL mock")
        self.verbose = verbose if verbose is not None else bool(
            int(os.getenv("GRBLSER_VERBOSE", "0")))
        self.verbose and print("MOCK: opening", port)
        self.ser_timeout = -1
        self.serial = None
        self.stats = GrblStats()
        self.check_threads = get_bc().dev_mode()
        self.critical_alarm = False
        # Active Pn: inputs (see trip_limit())
        self.pins = ""
        self.reset()

    def trip_limit(self, pins="Y"):
        """Emulate a hard limit trip with the switch still pressed"""
        self.state = "Alarm"
        self.pins = pins
        self.stats.alarm(1, "ALARM:1")

    def release_limit(self):
        self.pins = ""

    def x(self):
        if self.state == "Alarm":
            self.state = self.STATE_IDLE

    def h(self, timeout=None):
        if self.pins:
            raise HomingFailed("Limit switch still pressed")
        self.mpos = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.state = self.STATE_IDLE

    def in_reset(self):
        return self.state == self.STATE_RESET

    def reset_recover(self):
        if self.state == self.STATE_RESET:
            mock_sleep(1.4)
            self.state = self.STATE_IDLE
        elif self.state != self.STATE_IDLE:
            assert 0

    def tx(self, out, nl=True):
        self.verbose and print("MOCK: tx", out)

    def txb(self, out):
        self.verbose and print("MOCK: txb", out)

    def txrx0(self, out, nl=True):
        self.verbose and print("MOCK: txrx0", out)

    def question(self):
        """
        Idle|MPos:8.000,0.000,0.000|FS:0,0|WCO:0.000,0.000,0.000
        Idle|MPos:8.000,0.000,0.000|FS:0,0|Ov:100,100,100
        Idle|MPos:8.000,0.000,0.000|FS:0,0
        """
        assert self.state
        mock_sleep(0.05)
        ret = "%s|MPos:%0.3f,%0.3f,%0.3f|FS:0,0" % (
            self.state, self.mpos["x"], self.mpos["y"], self.mpos["z"])
        if self.pins:
            ret += "|Pn:" + self.pins
        return ret

    def j(self, command):
        # Parse a jog command and update state
        # Command completes instantly
        if status_is_alarm(self.state):
            raise GrblAlarm("Controller in alarm state: motion refused")
        command = command.upper()
        # remove feedrate
        if "F" in command:
            command = command.split("F")[0]
        parts = command.split(" ")
        g = parts[0]
        if g == "G90":
            pos = parse_move(command.replace("G90 ", ""))
            for k, v in pos.items():
                k = k.lower()
                assert k in self.mpos
                assert type(v) in (int, float)
                self.mpos[k] = v
        elif g == "G91":
            pos = parse_move(command.replace("G91 ", ""))
            for k, v in pos.items():
                k = k.lower()
                assert k in self.mpos
                assert type(v) in (int, float)
                self.mpos[k] += v
        else:
            raise ValueError(command)
        mock_sleep(0.05)

    def reset(self):
        self.mpos = {
            "x": 0.0,
            "y": 0.0,
            "z": 0.0,
        }
        self.state = self.STATE_RESET
        mock_sleep(0.05)

    def jog_cancel(self):
        if not status_is_alarm(self.state):
            self.state = self.STATE_IDLE
        mock_sleep(0.05)

    def tilda(self):
        mock_sleep(0.05)

    def flush(self):
        mock_sleep(0.05)

    def txrxs(self, out, nl=True, trim_data=True, timeout=None):
        self.verbose and print("MOCK: txrxs", out)
        # Command accepted, nothing to report before ok
        return []

    def g(self):
        return "GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0"

    def hash(self):
        return [
            "G54:0.000,0.000,0.000",
            "G55:0.000,0.000,0.000",
            "G56:0.000,0.000,0.000",
            "G57:0.000,0.000,0.000",
            "G58:0.000,0.000,0.000",
            "G59:0.000,0.000,0.000",
            "G28:0.000,0.000,0.000",
            "G30:0.000,0.000,0.000",
            "G92:0.000,0.000,0.000",
            "TLO:0.000",
            "PRB:0.000,0.000,0.000:0",
        ]

    def i(self):
        return [
            "VER:mock:",
            "OPT:V,15,128",
        ]

    def dollar(self):
        return [
            "$$",
            "$0=10",
            "$1=25",
            "$2=0",
            "$3=2",
            "$4=0",
            "$5=0",
            "$6=0",
            "$10=1",
            "$11=0.010",
            "$12=0.002",
            "$13=0",
            "$20=0",
            "$21=0",
            "$22=0",
            "$23=0",
            "$24=25.000",
            "$25=500.000",
            "$26=250",
            "$27=1.000",
            "$30=1000",
            "$31=0",
            "$32=0",
            "$100=800.000",
            "$101=800.000",
            "$102=800.000",
            "$110=1000.000",
            "$111=1000.000",
            "$112=600.000",
            "$120=30.000",
            "$121=30.000",
            "$122=30.000",
            "$130=130.000",
            "$131=231.000",
            "$132=332.000",
        ]


class GRBL:

    def __init__(self,
                 port=None,
                 flush=True,
                 probe=True,
                 reset=False,
                 gs=None,
                 verbose=None):
        """
        port: serial port file name
        gs: supply your own serial port object
        flush: try to clear old serial port communications before initializing
        probe: check communications at init to make sure controlelr is working
        reset: do a full reset at initialization. You will loose position and it will take a while
        verbose: yell stuff to the screen
        """

        self.gs = None
        self.qstatus_updated_cb = None
        # Raises if the motion in progress was cancelled (see check_cancel())
        self.cancel_check = None
        self.pos_cache = None
        self.verbose = verbose if verbose is not None else bool(
            int(os.getenv("GRBL_VERBOSE", "0")))
        self.port = None
        if gs is None:
            if port is None:
                port = default_port()
            if port == "mock":
                gs = MockGRBLSer(verbose=verbose)
            else:
                gs = GRBLSer(port=port, verbose=verbose)
                self.port = port
        assert gs
        self.gs = gs
        # Shared with gs so serial and protocol level events land together
        self.stats = getattr(gs, "stats", None) or GrblStats()
        gs.stats = self.stats
        # To count Alarm state entries
        self.last_status = None
        if flush:
            pass
        if probe:
            self.reset_probe()
        # WARNING: probe issue makes this unsafe to use first
        # CPU must be safely brought out of reset
        if reset:
            self.reset()

        # See move_relative
        self.use_soft_move_relative = int(os.getenv("GRBL_SOFT_RELATIVE", "1"))

    def set_qstatus_updated_cb(self, cb):
        self.qstatus_updated_cb = cb

    def close(self):
        if self.gs:
            self.gs.close()
            self.gs = None

    def __del__(self):
        self.close()

    def stop(self, timeout=3.0):
        """
        Cancel any jog / motion in progress and wait for the machine to settle
        Best effort: on Alarm etc there is nothing more we can do
        """
        # sometimes the stop is ignored
        # seems to happen especially for very low jog amounts
        tstart = time.time()
        while True:
            self.jog_cancel()
            status = self.qstatus()["status"]
            if status == "Idle":
                break
            # Won't move anyway and jog cancel can't fix this
            if status_is_alarm(status):
                self.verbose and print(
                    f"WARNING: stop with controller in {status}")
                break
            # Halted by the operator. Resuming is up to them
            if status == "Hold:0":
                self.stats.event("stop_held", status=status)
                break
            if time.time() - tstart > timeout:
                raise Timeout(
                    f"Failed to stop within {timeout} sec (status: {status})")
            time.sleep(0.01)

    def reset(self):
        self.gs.reset()
        self.gs.reset_recover()

    def reset_probe(self):
        """
        Try to establish communications as a reset may be occurring
        Workaround for poorly understood issue (see below)
        Takes about 1.5 seconds typically to get response

        Weird connection startup issue
        Connecting serial port may reset the device (???)
        Workaround: probe will try to establish connection
        If can't get response, try to get the sync message back

        rx 2 bytes in 1.379 sec
        00000000  0D 0A

        typical resposne is < 0.05 sec
        """
        # tbegin = time.time()

        if not self.gs.in_reset():
            return
        # print("grbl: failed to respond, attempting reset recovery")
        self.gs.reset_recover()

        # Run full status command to be sure
        self.qstatus()
        # grbl: recovered after 1.388 sec
        # print("grbl: recovered after %0.3f sec" % (time.time() - tbegin, ))

    def general_recover(self, retry=True):
        """
        Recover after communication issue when not in reset
        Never sends cycle start (~) in Hold: a feed hold is the operator's to resume
        """
        tries = 3
        for tryi in range(tries):
            try:
                self.verbose and print("Recovering")
                self.stats.inc("recovers")
                self.stats.event("recover", attempt=tryi + 1)
                # Hard limit: GRBL ignores everything until reset
                self.clear_critical_alarm()
                # Clear any commands in progress
                self.gs.flush()
                # Try a simple command
                status = self.qstatus(retry=retry)["status"]
                # Frozen after a jog cancel (see jog_cancel())
                if not status_is_hold(status):
                    self.gs.tilda()
                    self.gs.flush()
                return status
            # Talking fine, but the user needs to fix something (ex: limit switch)
            except MotionAlarm:
                raise
            except Exception as e:
                if not retry:
                    raise
                if tryi == tries - 1:
                    self.stats.inc("recover_failures")
                    self.stats.event("recover_failure", error=exc_str(e))
                    raise MotionCritical(
                        f"Unable to recover GRBL comms: {e}") from e
                continue

    def clear_critical_alarm(self):
        """
        Soft reset if GRBL asked for one ([MSG:Reset to continue])
        Position is already lost. GRBL comes back up in Alarm
        Returns True if a reset was done
        """
        if not self.gs.critical_alarm:
            return False
        self.stats.event("critical_alarm_reset")
        self.gs.critical_alarm = False
        self.reset()
        return True

    def set_pos_cache(self, pos):
        self.pos_cache = dict(pos)

    def update_pos_cache(self):
        self.qstatus()

    def qstatus(self, retry=True):
        """
        Idle|MPos:8.000,0.000,0.000|FS:0,0|WCO:0.000,0.000,0.000
        Idle|MPos:8.000,0.000,0.000|FS:0,0|Ov:100,100,100
        Idle|MPos:8.000,0.000,0.000|FS:0,0

        noisy example:
        rx '<Idle|MPos:-72.425,-25.634,0.000FS:0,0>'

        limit switch triggered line
        Alarm|MPos:0.000,0.000,0.000|Bf:35,254|FS:0,0|Pn:Y
        """
        tries = 3
        for i in range(tries):
            try:
                raw = self.gs.question()
                parts = raw.split("|")
                # FIXME: extra
                ij = parts[0]
                ret = {
                    # Idle, Jog
                    "status": ij,
                }
                for part in parts[1:]:
                    k, v = part.split(":")
                    if k == "MPos":
                        v = (float(x) for x in v.split(","))
                        v = dict([(k, v) for k, v in zip("xyz", v)])
                        self.set_pos_cache(v)
                    elif k == "Pn":
                        # Y and Z are valid values
                        # Z appears to be when unhomed?
                        # assert v == "Y"
                        # v = True
                        pass
                    ret[k] = v
                self.stats.inc("status_polls")
                if status_is_alarm(ij) and not (self.last_status
                                                and status_is_alarm(
                                                    self.last_status)):
                    self.stats.inc("alarm_state_entries")
                    self.stats.event("alarm_state", status=ij)
                self.last_status = ij
                if self.qstatus_updated_cb:
                    self.qstatus_updated_cb(ret)
                return ret
            except Exception as e:
                self.stats.inc("status_failures")
                self.stats.event("status_failure", error=exc_str(e))
                if not retry:
                    raise
                self.verbose and print("WARNING: bad qstatus")
                if i == tries - 1:
                    raise
                self.stats.inc("status_retries")
                # Uses qstatus
                self.general_recover(retry=False)
        assert 0

    def mpos(self):
        """Return current absolute machine position (as opposed to WCS)"""
        return self.qstatus()["MPos"]

    def limit_switch_triggered(self):
        # https://github.com/Labsmore/pyuscope/issues/297
        # Some X1s report Y some report Z but we don't know why
        # TODO: look into GRBL code to see if more info
        # Several pins can be reported at once (ex: Pn:XY)
        pins = self.qstatus().get("Pn", "")
        return "Y" in pins or "Z" in pins

    def check_cancel(self):
        """Raise (ex: MicroscopeStop) if the motion in progress was cancelled"""
        if self.cancel_check:
            self.cancel_check()

    def move_absolute(self, pos, f, blocking=True):
        tries = 3
        for i in range(tries):
            self.check_cancel()
            try:
                # implies G1
                ax_str = ''.join([
                    ' %c%s' % (k.upper(), format_axis3(v))
                    for k, v in pos.items()
                ])
                self.gs.j("G90 %s F%u" % (ax_str, f))
                if blocking:
                    self.wait_idle()
                return
            except MotionAlarm:
                # Retrying won't help and recovery could mask the fault
                raise
            except Exception as e:
                self.verbose and print("WARNING: bad absolute move")
                self.stats.event("move_failure", error=exc_str(e))
                # Also re-raises a cancellation from wait_idle()
                self.check_cancel()
                if i == tries - 1:
                    raise
                status = self.general_recover()
                if status_is_hold(status):
                    raise MotionHeld(
                        f"Controller in feed hold ({status})") from e
                if status_is_alarm(status):
                    raise GrblAlarm(f"Controller in {status}") from e
                self.stats.inc("move_retries")

    def soft_move_relative(self, pos, f, blocking=True):
        # Could use old cache but probably an over optimization
        self.update_pos_cache()
        apos = {}
        for k, v in pos.items():
            apos[k] = self.pos_cache[k] + v
        self.move_absolute(apos, f=f, blocking=blocking)

    def move_relative(self, pos, f, blocking=True, soft=None):
        """
        WARNING: if a command errors its easy to move position
        You will need to deal with raised exceptions (which can be frequent)
        and recover based on whether or not the move happened
        Use soft_move_relative instead
        """
        if soft is None:
            soft = self.use_soft_move_relative
        if soft:
            return self.soft_move_relative(pos, f, blocking=blocking)
        else:
            # implies G1
            ax_str = ''.join([
                ' %c%s' % (k.upper(), format_axis3(v)) for k, v in pos.items()
            ])
            self.gs.j("G91 %s F%u" % (ax_str, f))
            if blocking:
                self.wait_idle()

    def wait_idle(self, timeout=None, stall_timeout=30.0):
        """
        Wait for the current motion to complete

        timeout: overall limit in seconds. None => unbounded (long moves)
        stall_timeout: raise if not Idle and the position hasn't changed
            for this long. Catches lost motion without putting an arbitrary
            cap on legitimate long moves
        A feed hold isn't a stall: wait for the operator to resume. Only
        cancellation (see check_cancel()) or timeout ends the wait early
        Raises GrblAlarm if the controller enters Alarm / Door
        """
        tstart = time.time()
        tlast_change = tstart
        last_mpos = None
        held = False
        while True:
            self.check_cancel()
            qstatus = self.qstatus()
            self.check_cancel()
            status = qstatus["status"]
            if status == "Idle":
                break
            if status_is_alarm(status):
                raise GrblAlarm(
                    f"Controller in {status} while waiting for idle")
            now = time.time()
            mpos = qstatus.get("MPos")
            if status_is_hold(status):
                if not held:
                    self.stats.inc("holds")
                    self.stats.event("hold", status=status)
                held = True
                last_mpos = mpos
                tlast_change = now
            elif mpos != last_mpos:
                last_mpos = mpos
                tlast_change = now
            elif stall_timeout is not None and now - tlast_change > stall_timeout:
                self.stats.inc("motion_stalls")
                self.stats.event("motion_stall", status=status)
                raise Timeout(
                    f"Motion stalled: status {status}, no position change in {stall_timeout} sec"
                )
            if timeout is not None and now - tstart > timeout:
                raise Timeout(
                    f"Motion did not complete within {timeout} sec (status: {status})"
                )
            time.sleep(GRBL_IDLE_POLL)

    def jog_rel(self, pos, rate):
        assert rate >= 0, rate
        try:
            axes_str = " ".join(
                ["%s%0.3f" % (axis, scalar) for axis, scalar in pos.items()])
            cmd = "G91 %s F%u" % (axes_str, rate)
            self.verbose and print("JOG:", cmd)
            # print("JOG:", cmd)
            # print("  ", self.qstatus()["MPos"])
            # Cancel the previous jog and immediately submit the new jog
            # Clears the queue to make the new command take effect
            # Small window => rotor initeria should make this smooth
            # self.gs.jog_cancel()
            self.gs.j(cmd)
            if 0 and self.verbose:
                mpos = self.qstatus()["MPos"]
                print("jog: X%0.3f Y%0.3f Z%0.3F" %
                      (mpos["x"], mpos["y"], mpos["z"]))
        except Timeout:
            # Better to under jog than retry and over jog
            self.verbose and print("WARNING: dropping jog")
            self.stats.inc("dropped_jogs")
            self.general_recover()

    def jog_abs(self, pos, rate):
        assert rate >= 0, rate
        try:
            axes_str = " ".join(
                ["%s%0.3f" % (axis, scalar) for axis, scalar in pos.items()])
            cmd = "G90 %s F%u" % (axes_str, rate)
            self.verbose and print("JOG:", cmd)
            # Cancel the previous jog and immediately submit the new jog
            # Clears the queue to make the new command take effect
            # Small window => rotor initeria should make this smooth
            # self.gs.jog_cancel()
            self.gs.j(cmd)
            if 0 and self.verbose:
                mpos = self.qstatus()["MPos"]
                print("jog: X%0.3f Y%0.3f Z%0.3F" %
                      (mpos["x"], mpos["y"], mpos["z"]))
        except Timeout:
            # Better to under jog than retry and over jog
            self.verbose and print("WARNING: dropping jog")
            self.stats.inc("dropped_jogs")
            self.general_recover()

    def do_jog_cancel(self):
        """
        Retry logic to really try to cancel jog if at all possible
        Ex: a serial transmission error should still reliably cancel

        X1
            z is higher velocity gearbox => takes longer to stop
            This was set to 1.5 timeout (as 3 * 0.5) originally which looks like on rare ocassions can timeout
            Increase to proper 2.0 second timeout to give plenty of margin

            xy
            cancel jog after 83 attempts, 0.7591941356658936 seconds
            cancel jog after 83 attempts, 0.7646291255950928 seconds

            z
            cancel jog after 158 attempts, 1.4465827941894531 seconds
            cancel jog after 155 attempts, 1.441417932510376 seconds
        """
        tries = 3
        timeout = 2.0
        cancels = 0
        main_tstart = time.time()
        for i in range(tries):
            try:
                tstart = time.time()
                while True:
                    if time.time() - tstart > timeout:
                        dt = time.time() - main_tstart
                        raise Timeout(
                            f"Failed to cancel jog after {cancels} attempts, {dt} seconds"
                        )
                    self.gs.jog_cancel()
                    cancels += 1
                    status = self.qstatus()["status"]
                    if status == "Idle":
                        dt = time.time() - main_tstart
                        # print(f"cancel jog after {cancels} attempts, {dt} seconds")
                        return status
                    # Already halted and will never report Idle
                    if status_is_alarm(status) or status == "Hold:0":
                        return status
                    self.verbose and print("cancel: not idle yet")
            except MotionAlarm:
                raise
            except Exception as e:
                self.verbose and print("WARNING: bad cancel jog")
                self.stats.event("jog_cancel_failure", error=exc_str(e))
                if i == tries - 1:
                    raise
                self.stats.inc("jog_cancel_retries")
                self.general_recover()

    def jog_cancel(self):
        # Jog cancel leaves line commands frozen (buffered, no ok) while
        # status still reports Idle. Cycle start releases that. Never send it
        # in Hold: that would release an operator's feed hold
        if self.do_jog_cancel() == "Idle":
            self.gs.tilda()

    def i_parsed(self):
        # xxx: could cache this info. Its fixed
        ret = {}
        lines = self.gs.i()
        assert "VER" in lines[0]
        ret["VER"] = lines[0].split(":")[1]
        assert "OPT" in lines[1]
        l = lines[1].split(":")[1]
        opts_raw, block_buffer_size, rx_buffer_size = l.split(",")
        # Convert letter like L into HOMING_INIT_LOCK_N
        # XXX: should add HOMING_INIT_LOCK when HOMING_INIT_LOCK_N is not present?
        options = set([info_c2s[x] for x in opts_raw])
        if "HOMING_INIT_LOCK_N" not in options:
            options.add("HOMING_INIT_LOCK")
        ret["OPT"] = {
            "options": options,
            "block_buffer_size": int(block_buffer_size),
            "rx_buffer_size": int(rx_buffer_size),
        }
        return ret

    def selected_tool(self):
        for part in self.gs.g().split():
            if part[0] != "T":
                continue
            return int(part[1:])
        else:
            raise Exception("failed to parse")

    def dollar_kvs(self):
        for l in self.gs.dollar():
            if "=" not in l:
                continue
            k, v = l.strip().split("=")
            yield k, v

    def get_dollar_xyz_float(self, k1, k2, k3):
        ret = {}
        for k, v in self.dollar_kvs():
            """
            $100=800.000
            $101=800.000
            $102=800.000
            Sometimes the output is a string similar to:
            500.000 (x axis pulse:step/mm)
            """
            v = v.strip().split()[0]
            if k == k1:
                ret["x"] = float(v)
            elif k == k2:
                ret["y"] = float(v)
            elif k == k3:
                ret["z"] = float(v)
        assert len(ret) == 3
        return ret

    def steps_per_mm(self):
        """
        Number steps to move x, y, and z axis
        Parameters 100, 101, and 102
        """
        """
        $100=800.000
        $101=800.000
        $102=800.000
        Sometimes the output is a string similar to:
        500.000 (x axis pulse:step/mm)
        """
        return self.get_dollar_xyz_float("$100", "$101", "$102")

    def axes_max_travel(self):
        return self.get_dollar_xyz_float("$130", "$131", "$132")

    def axes_max_rate(self):
        return self.get_dollar_xyz_float("$110", "$111", "$112")

    def axes_max_acceleration(self):
        return self.get_dollar_xyz_float("$120", "$121", "$122")

    def axes_set_max_rate(self, axes):
        axis2reg = {
            "x": "110",
            "y": "111",
            "z": "112",
        }
        for axis, value in axes.items():
            self.gs.txrxs("$%s=%0.3f" % (axis2reg[axis], value))

    def axes_set_max_acceleration(self, axes):
        axis2reg = {
            "x": "120",
            "y": "121",
            "z": "122",
        }
        for axis, value in axes.items():
            self.gs.txrxs("$%s=%0.3f" % (axis2reg[axis], value))

    def log_info(self, log=print):
        log("GRBL info")
        try:
            info = grbl_read_meta(self.gs)
            log("  Comment: %s" % (info["comment"], ))
            log("  S/N: %s" % (info["sn"], ))
            log("  Config: %s" % (info["config"].hex(), ))
        except NoGRBLMeta:
            log("  Config magic number not found")

        # Can take up to two times to pop all status info
        # Third print is stable
        for i in range(3):
            log("")
            log("? (%u / %u)" % (i + 1, 3))
            log(self.gs.question())
        log("")
        log("i")
        print_configs(self.gs.i(), log=log)
        log("")
        log("g")
        print_config(self.gs.g(), log=log)
        log("")
        log("$")
        print_configs(self.gs.dollar(), log=log)
        log("")
        log("#")
        print_configs(self.gs.hash(), log=log)


"""
Coordinate system convention
GRBL has WCS offsets to make the coordinate seem more "friendly"
These are used for G90 style commands
However the pos command needs to be scaled to reflect that
"""


class GrblHal(MotionHAL):

    def __init__(self, verbose=None, port=None, grbl=None, **kwargs):
        self.grbl = None
        self.feedrate = None
        self._soft_mins = None
        self._soft_maxs = None
        self._max_acelerations = None
        self._wcs_offsets_cache = None
        self.last_qstatus = None
        # Status report fields only sent periodically / on change (ex: WCO)
        self.last_qstatus_sticky = {}
        # See machine_state()
        self.last_machine_state = None
        self._abs_max_velocities = None
        self._abs_max_accelerations = None
        self._nominal_rates_unsaved = False
        self._configure_options = {}

        MotionHAL.__init__(self, verbose=verbose, **kwargs)
        self._axes = self.microscope.usc.motion.axes()
        if grbl:
            self.grbl = grbl
        else:
            self.grbl = GRBL(port=port, verbose=verbose)
        self.grbl.cancel_check = self.check_cancelled
        """
        # Hack, move out of here to Microscope or similar
        # Run early before any config is overriten though
        microscope_name = default_microscope_name()
        if microscope_name:
            self.validate_microscope_model(microscope_name)
        """

    def update_check_thread(self):
        self.grbl.gs.update_check_thread()
        super().update_check_thread()

    def _wcs_offsets(self):
        """
        https://github.com/Labsmore/pyuscope/issues/135
        Take offsets from WCS1 but operate on WCS2
        Consider making this configurable / explicit
        """
        for l in self.grbl.gs.hash():
            if "G54" not in l:
                continue
            # [G54:0.000,0.000,0.000]
            l = l.split(":")[1].replace("]", "")
            parts = [float(x) for x in l.split(",")]
            return dict(zip("xyz", parts))
        assert 0, "Failed to parse WCS offset"

    def configure(self, options):
        # alarm_recover() redoes part of this
        self._configure_options = options
        # Can't issue rc commands if spamming limit switch messages
        self.assert_not_limit_switch()

        # Workaround for tool number getting cleared in configuration RC
        # https://github.com/Labsmore/pyuscope/issues/310
        homing_cache = self.is_homed()

        check_rc_commands(options.get("rc_pre_home"), "rc_pre_home")
        check_rc_commands(options.get("rc_post_home"), "rc_post_home")
        # RC must be issues before homing and configuration
        # Otherwise system won't be in expected state
        self.rc_commands(settings_commands(options.get("grbl_settings")))
        rc = options.get("rc_pre_home")
        if rc is not None:
            self.rc_commands(rc)

        # Now get the system in a good state so that we can query settings
        self.home(force=False, homing_cache=homing_cache)

        # Some commands cannot be issued (ex: WCS switch) if machine is in wonky state
        rc = options.get("rc_post_home")
        if rc is not None:
            self.rc_commands(rc)

        # Undamped values the damper is computed from
        # Can't just trust GRBL: damped values persist in its EEPROM
        self._load_nominal_rates(options)
        """
        damper = self.microscope.usc.motion.damper()
        if damper is not None:
            self.apply_damper_early(damper)
        """

        # Used to be in ScalarMM but moved here
        # Too much nuance / tied ot GRBL specific things
        self._wcs_offsets_cache = {}
        if bool(options.get("use_wcs_offsets", False)):
            self._wcs_offsets_cache = self._wcs_offsets()

        super().configure(options)

        # Now that coordinat esystem is enabled we can start recording updates
        self.grbl.set_qstatus_updated_cb(self.qstatus_updated)

        if os.getenv("GRBL_PRINT_CONFIGURE_CACHE"):
            print("")
            print("GRBL constants")
            print(
                "  steps_per_mm       ",
                self.microscope.usc.motion.format_positions(
                    self._steps_per_mm))
            print("  epsilon            ",
                  self.microscope.usc.motion.format_positions(self._epsilon))
            print(
                "  max_velocities     ",
                self.microscope.usc.motion.format_positions(
                    self._hal_max_velocities))
            print(
                "  max_accelerations  ",
                self.microscope.usc.motion.format_positions(
                    self._hal_max_accelerations))
            print("  pyuscope limits")
            print(
                "    Min:             ",
                self.microscope.usc.motion.format_positions(
                    self._pyuscope_soft_limits["mins"]))
            print(
                "    Max:             ",
                self.microscope.usc.motion.format_positions(
                    self._pyuscope_soft_limits["maxs"]))
            print("  machine limits")
            print(
                "    Min:             ",
                self.microscope.usc.motion.format_positions(
                    self._hal_machine_limits["mins"]))
            print(
                "    Max:             ",
                self.microscope.usc.motion.format_positions(
                    self._hal_machine_limits["maxs"]))
            print(
                "  Machine WCS        ",
                self.microscope.usc.motion.format_positions(
                    self._wcs_offsets_cache))

    def reconfigure(self):
        """
        Call to re-calculate constants at runtime
        Call if you change some calibration constants
        """
        self.cache_constants()

    def _get_steps_per_mm(self):
        """
        Figure out the smallest possible machine delta
        Find the native machine epsilons and then multiply by config scalars
        """
        steps_per_mm = self.grbl.steps_per_mm()
        if "scalar" in self.modifiers:
            scalars = self.modifiers["scalar"].scalars
            for axis in self.axes():
                steps_per_mm[axis] *= abs(scalars.get(axis, 1.0))
        return steps_per_mm

    def _get_machine_limits(self):
        ranges = self.grbl.axes_max_travel()
        # Machine homes at max axis => coordinate system is generally negative
        # Believe machine is a simple 0 to N range
        # However WCS can adjust these
        self._machine_mins = dict([
            (axis, -ranges[axis] - self._wcs_offsets_cache.get(axis, 0.0))
            for axis in self.axes()
        ])
        self._machine_maxs = dict([(axis,
                                    -self._wcs_offsets_cache.get(axis, 0.0))
                                   for axis in self.axes()])

        # TODO: should check if machine limits are enabled?
        return {
            "mins": self._machine_mins,
            "maxs": self._machine_maxs,
        }

    def _get_max_velocities(self):
        # Current value. May have damper applied from base value
        return self.only_used_axes(self.grbl.axes_max_rate())

    def _get_max_accelerations(self):
        # Current value. May have damper applied from base value
        return self.only_used_axes(self.grbl.axes_max_acceleration())

    def _nominal_rates_fn(self):
        return os.path.join(self.microscope.usc.get_microscope_data_dir(),
                            "grbl_nominal_rates.json")

    def _load_nominal_rates(self, options):
        """
        Per axis nominal (undamped) $110-$112 / $120-$122, in priority order:
        -Microscope config grbl.settings
        -Baseline persisted the first time the damper was used
        -Current GRBL values (persisted on first damper use)
        """
        config_vel, config_acc = settings_rates(options.get("grbl_settings"))
        fn = self._nominal_rates_fn()
        saved = None
        if os.path.exists(fn):
            try:
                with open(fn) as f:
                    saved = json.load(f)
            except ValueError as e:
                raise ValueError(f"Bad GRBL nominal rates file {fn}: {e}")
        cur_vel = self._get_max_velocities()
        cur_acc = self._get_max_accelerations()
        self._nominal_rates_unsaved = False

        def pick(config, saved_vals, current):
            ret = {}
            for axis in self.axes():
                if axis in config:
                    ret[axis] = config[axis]
                elif saved_vals is not None and axis in saved_vals:
                    ret[axis] = float(saved_vals[axis])
                else:
                    ret[axis] = current[axis]
                    self._nominal_rates_unsaved = True
            return ret

        self._abs_max_velocities = pick(config_vel, saved
                                        and saved.get("max_velocities"),
                                        cur_vel)
        self._abs_max_accelerations = pick(
            config_acc, saved and saved.get("max_accelerations"), cur_acc)

    def _save_nominal_rates(self):
        fn = self._nominal_rates_fn()
        j = {
            "comment":
            "Undamped GRBL $110-$112 (max_velocities) / $120-$122 (max_accelerations). "
            "Motion damper is computed from these. Edit if incorrect",
            "max_velocities":
            self._abs_max_velocities,
            "max_accelerations":
            self._abs_max_accelerations,
        }
        tmp = fn + ".tmp"
        with open(tmp, "w") as f:
            json.dump(j, f, indent=4, sort_keys=True)
        os.replace(tmp, fn)
        print(f"Saved GRBL nominal rates to {fn}")
        self._nominal_rates_unsaved = False

    def _get_abs_max_velocities(self):
        # No damper applied
        return self._abs_max_velocities

    def _get_abs_max_accelerations(self):
        # No damper applied
        return self._abs_max_accelerations

    def assert_not_limit_switch(self):
        # X1 doesn't spam limit switch trip estop
        # Need to manually check for it
        if self.grbl.limit_switch_triggered():
            raise LimitSwitchActive(LIMIT_SWITCH_MSG)

    def can_home(self):
        return self.microscope.usc.motion.limit_switches() != False

    def alarm_recover_name(self):
        return "Re-home" if self.can_home() else "Unlock"

    def alarm_recover(self):
        """
        Get back to the state configure() left us in
        """
        self.check_thread_safety()
        # Ex: hard limit => GRBL won't even accept $H / $X until reset
        self.grbl.clear_critical_alarm()
        self.assert_not_limit_switch()
        if self.can_home():
            self.home(force=True)
        else:
            # Can't home => keep the (unreferenced) position
            self.grbl.gs.x()
        # A reset reverts modal state (ex: G55 WCS selection)
        rc = self._configure_options.get("rc_post_home")
        if rc is not None:
            self.rc_commands(rc)
        self.grbl.qstatus()

    def alarm_state(self):
        qstatus = self.last_qstatus
        if qstatus is None or not status_is_alarm(qstatus["status"]):
            return None
        status = qstatus["status"]
        # Some X1s report Y or Z for any switch => don't claim an axis
        limit_pins = "".join(c for c in qstatus.get("Pn", "") if c in "XYZ")
        if status.startswith("Door"):
            message = "Safety door input active"
        else:
            alarm = self.grbl.stats.snapshot()["last"].get("alarm")
            if alarm and alarm.get("code") is not None:
                message = f"ALARM:{alarm['code']} ({alarm['message']})"
            else:
                message = "Controller in alarm state"
        return {
            "status": status,
            "limit_pins": limit_pins,
            "message": message,
        }

    def home(self, force=False, homing_cache=None):
        """
        Depending on machine configuration homing may or may not be required
        """

        # Explicitly skip if the system is known not to have limit switches
        if self.microscope.usc.motion.limit_switches() == False:
            assert not force, "Requested homing on a system that can't home"
            print("Homing: skip on no limit switches")
            return

        if not force:
            # Workaround for tool number getting cleared in configuration RC
            # https://github.com/Labsmore/pyuscope/issues/310
            if homing_cache is not None:
                if homing_cache:
                    return
            elif self.is_homed():
                return
            self.assert_not_limit_switch()

            self.ask_home()

        tstart = time.time()
        # TLDR: gearbox means we need ot home several times
        # 2023-04-19: required 7 cycles in worst case...hmm add more wiggle room for now
        # related to 8/5 adjustment?
        # 2023-09-17: all systems should do proper homing now
        # maybe keep one retry in here
        for homing_try in range(2):
            print("Sending home command %u" % (homing_try + 1, ))
            try:
                max_home_time = self.microscope.usc.motion.j.get(
                    "max_home_time", 180)
                self._home_with_progress(max_home_time)
                break
            except HomingFailed:
                print("Homing timed out, nudging again")
                self.grbl.stats.inc("homing_failures")
                self.grbl.stats.event("homing_failure", attempt=homing_try + 1)
        else:
            raise HomingFailed("Failed to home despite several attempts :(")
        deltat = time.time() - tstart
        print("Homing successful after %0.1f sec. Ready to use!" % (deltat, ))
        self.set_is_homed()

    def _home_with_progress(self, max_home_time):
        """
        $H gives no feedback until it completes
        Run it in the background and report elapsed time vs max_home_time
        so that the caller (ex: GUI) can stay responsive
        """
        result = {}
        gs = self.grbl.gs
        # Serial access is single threaded: hand it to the worker while we block
        owner_thread = gs.last_thread

        def run():
            try:
                gs.last_thread = threading.get_ident()
                gs.h(timeout=max_home_time)
            except BaseException as e:
                result["exception"] = e

        thread = threading.Thread(target=run, name="grbl-home", daemon=True)
        tstart = time.time()
        self.home_progress("start", 0.0, max_home_time)
        thread.start()
        try:
            while thread.is_alive():
                thread.join(0.1)
                dt = time.time() - tstart
                # Max time is an upper bound, not an estimate => never claim done early
                percent = min(99.0, 100.0 * dt / max_home_time)
                self.home_progress("running", percent,
                                   max(0.0, max_home_time - dt))
        finally:
            if not thread.is_alive():
                gs.last_thread = owner_thread
            ok = not thread.is_alive() and "exception" not in result
            self.home_progress("done" if ok else "failed", 100.0, 0.0)
        if "exception" in result:
            raise result["exception"]

    def qstatus_updated(self, status):
        self.last_qstatus = dict(status)
        sticky = dict(self.last_qstatus_sticky)
        for k in ("WCO", "Ov"):
            if k in status:
                sticky[k] = status[k]
        self.last_qstatus_sticky = sticky
        # careful this will get modified up the stack
        pos = dict(status["MPos"])
        self._mpos_adjust_wcs(pos)
        self.update_status({"pos": pos})

    def axes(self):
        return self._axes

    def _machine_wcs_offsets(self):
        return self.grbl.wcs_offsets()

    def command(self, cmd):
        return "\n".join(self.grbl.gs.txrxs(cmd))

    def rc_commands(self, cmds):
        for cmd in cmds:
            try:
                rx = self.grbl.gs.txrxs(cmd)
                if "error" in rx:
                    raise Exception("cmd failed: %s => %s" % (cmd, rx))
            except Exception:
                print("command failed", cmd)
                raise

    def _mpos_adjust_wcs(self, pos):
        for k in pos.keys():
            # WCS are added to G90 commands to reach machine positon
            # so subtract out here to go in reverse
            pos[k] -= self._wcs_offsets_cache.get(k, 0.0)
        return pos

    def _move_absolute_adjust_wcs(self, pos):
        # Apply the effect WCS offset
        for k in pos.keys():
            pos[k] += self._wcs_offsets_cache.get(k, 0.0)
        return pos

    def _pos(self):
        pos = self.grbl.qstatus()["MPos"]
        self._mpos_adjust_wcs(pos)
        return pos

    def move_overhead(self):
        # Half a wait_idle() poll on average + jog command / status round
        # trips (measured on a 115200 baud GRBL)
        return GRBL_IDLE_POLL / 2 + 0.08

    def default_velocities(self):
        # Feed is in machine units
        ret = {axis: GRBL_DEFAULT_FEED / 60.0 for axis in self.axes()}
        return self.munge_axes_machine2user_rel(ret, abs_=True)

    def _move_absolute(self, pos, tries=3):
        # print("grbl mv_abs", pos)
        f = GRBL_DEFAULT_FEED
        if self.move_velocity:
            f = max(1, int(round(self.move_velocity * 60)))
        self.grbl.move_absolute(self._move_absolute_adjust_wcs(pos), f=f)

    def _move_relative(self, pos):
        # print("grbl mv_rel", pos)
        self.grbl.move_relative(pos, f=GRBL_DEFAULT_FEED)

    def _stop(self):
        # May be called during unclean shutdown
        if self.grbl:
            self.grbl.stop()

    def emergency_stop(self):
        """
        Called on unclean GUI exit, possibly while the motion thread is mid
        transaction. Only send the realtime jog cancel byte: it is handled
        out of band by GRBL (so interleaving with other traffic is fine),
        is a no-op when not jogging, and a runaway jog is the realistic
        hazard when the GUI dies
        """
        try:
            if self.grbl and self.grbl.gs:
                self.grbl.gs.jog_cancel()
        except Exception as e:
            print(f"WARNING: GRBL emergency jog cancel failed: {e}")

    def async_stop(self):
        # Moves are issued as jogs ($J=) so the realtime jog cancel stops them
        self.emergency_stop()

    def _jog_rel(self, pos, rate):
        self.grbl.jog_rel(pos, rate)

    def _jog_abs(self, pos, rate):
        self.grbl.jog_abs(pos, rate)

    def _jog_cancel(self):
        self.grbl.jog_cancel()

    def log_info(self):
        self.grbl.log_info(log=self.log)

    def machine_state(self):
        """
        Query settings ($$), offsets ($#), parser state ($G) and build info ($I)
        Motion thread only. Refuses unless Idle / Alarm: GRBL rejects $$ / $#
        during a cycle and we don't want to stall a jog
        Each section is queried independently: errors are reported per section
        """
        self.check_thread_safety()
        ret = {"time": time.time(), "errors": {}}
        status = self.grbl.qstatus()["status"]
        if status != "Idle" and not status_is_alarm(status):
            # Not cached: keep showing the last good values
            msg = f"Controller busy ({status}), try again when idle"
            ret["errors"]["busy"] = msg
            self.grbl.stats.inc("rejected_queries")
            self.grbl.stats.event("rejected_query", status=status)
            return ret

        def query(k, f):
            try:
                ret[k] = f()
            except Exception as e:
                ret["errors"][k] = str(e)
                # Don't leave a partial response for the next command
                try:
                    self.grbl.gs.flush()
                except Exception:
                    pass

        query("settings", lambda: parse_dollar_settings(self.grbl.gs.dollar()))
        query("offsets", lambda: parse_hash(self.grbl.gs.hash()))
        query("parser", lambda: self.grbl.gs.g().replace("GC:", "").split())
        query("build", lambda: list(self.grbl.gs.i()))
        # Fresh status report (also updates last_qstatus)
        query("qstatus", self.grbl.qstatus)
        self.last_machine_state = ret
        return ret

    def machine_state_cache(self):
        """
        Thread safe: last known values, doesn't talk to the controller
        """
        return {
            "machine_state": self.last_machine_state,
            "qstatus": self.last_qstatus,
            "qstatus_sticky": self.last_qstatus_sticky,
            "wcs_offsets": self._wcs_offsets_cache,
        }

    def diagnostics(self):
        """Thread safe: communication counters (see GrblStats)"""
        return self.grbl.stats.snapshot()

    def diagnostics_reset(self):
        self.grbl.stats.reset()

    def _do_apply_damper(self, damper):
        # Lock in the baseline before EEPROM holds damped values
        if self._nominal_rates_unsaved:
            self._save_nominal_rates()
        velocities = dict(self._get_abs_max_velocities())
        accelerations = dict(self._get_abs_max_accelerations())
        for axis in self.axes():
            velocities[axis] = velocities[axis] * damper
            accelerations[axis] = accelerations[axis] * damper

        # Settings are written to EEPROM: skip the ones already correct
        def changed(want, current):
            return dict([(axis, v) for axis, v in want.items()
                         if round(v, 3) != round(current[axis], 3)])

        self.grbl.axes_set_max_rate(
            changed(velocities, self._get_max_velocities()))
        self.grbl.axes_set_max_acceleration(
            changed(accelerations, self._get_max_accelerations()))

    '''
    def apply_damper_early(self, damper):
        """
        NOTE: this function is called very early on
        before configure()
        We can do it after but would need to maybe call configure again
        """
        assert self._hal_max_velocities is None, "must be called before configure()"
        self._apply_damper(damper)
    '''

    def _apply_damper(self, damper):
        # Should we allow overclock?
        assert 0 < damper <= 1.0, f"invalid damper require 0 < {damper} <= 1.0"
        try:
            self._do_apply_damper(damper)
            # Recalculate constants
            self.reconfigure()
        except Exception:
            print("WARNING: apply damper failed. Restoring default value")
            self._do_apply_damper(1.0)
            self.reconfigure()

    def validate_microscope_model(self, name):
        self.check_thread_safety()
        try:
            info = grbl_read_meta(self.grbl.gs)
        except NoGRBLMeta:
            # No metadata => skip sanity check
            # Not all microscopes have this set
            return
        self.microscope.set_serial(info["sn"])
        """
        If the controller supports self-reporting the microscpoe name
        Hack to verify at least until can be auto selected
        """
        expected = microscope_name_hash(name)
        if info["config"] != expected:
            print("Expected name: %s" % name)
            print("Expected config: %s" % (expected.hex(), ))
            print("Comment: %s" % (info["comment"], ))
            print("S/N: %s" % (info["sn"], ))
            print("Config: %s" % (info["config"].hex(), ))
            raise Exception(
                "Selected microscope config doesn't match expected model")

    def is_homed(self):
        """
        If HOMING_INIT_LOCK is set, we can rely on user hitting home button and maybe be homed
        Otherwise we need to emulate it through a hack
        """
        compile_options = self.grbl.i_parsed()["OPT"]["options"]
        # print("compile_options", compile_options)
        status = self.grbl.qstatus()["status"]
        # Still moving (ex: jog)? Decide once settled, not mid move
        tstart = time.time()
        while status in ("Run", "Jog") and time.time() - tstart < 10.0:
            time.sleep(0.1)
            status = self.grbl.qstatus()["status"]
        # Ex: hard limit trip: position is lost regardless of other state
        if status == "Alarm":
            print("GRBL homing: controller in Alarm => not homed")
            return False
        # The clean way: system is locked until homed
        if "HOMING_INIT_LOCK" in compile_options:
            print(f"GRBL homing w/ INIT_LOCK, main status: {status}")
            # Otherwise should be Alarm state
            return status == "Idle"
        # A BadThing TM: no way to natively know if homed
        else:
            # Hack: use current tool to indicate homing
            # its volatile and resets to 0 on power off
            selected_tool = self.grbl.selected_tool()
            print(f"GRBL homing w/ hack, selected tool: {selected_tool}")
            return bool(selected_tool)

    def set_is_homed(self, is_homed=True):
        flags = int(is_homed)
        self.grbl.gs.txrxs("T%u" % flags)

    def system_status_ts(self, root_status, status):
        # status["last_qstatus"] = dict(self.last_qstatus)
        # No status poll yet => can't be moving
        if self.last_qstatus is None:
            status["active"] = False
        else:
            status["active"] = self.last_qstatus["status"] != "Idle"


class NoGRBLMeta(Exception):
    pass


# https://oeis.org/A245461
# USCOPE_MAGIC = (121, 966, 989)
# rounding issue, see below
# USCOPE_MAGIC = (12, 9, 68)
USCOPE_MAGIC1 = struct.pack("<I", 121966989)
USCOPE_MAGIC2 = struct.pack(">I", 121966989)
USCOPE_MAGIC = USCOPE_MAGIC2
"""
32 bit signed value
divided by 1000
Then multiplied by 1000
Loose about 1 bit each time => +/- 4
30 * 3 = 90 bits
88 bits => 11 bytes
28 bits should be safer though => 10 bytes


WCS max value
2147483
1000001100010010011011

In [3]: bin(2147483*1000)
Out[3]: '0b1111111111111111111110101111000'
In [4]: (1<<31)/2147483
Out[4]: 1000.0003017486052


2147483999

Must be some weird artifact from fractional part
999 => 3.5 * 3 = 10 bits
2147483 => 22 bits
sign: 1 bit
so yeah about 32 bits total
hmm

or put real ECC values on this?
whole: 23 bits
fractional: 

fractional bit rounds
loose 2 bits on each and/or 

mcmaster@thudpad:~/doc/ext/pyuscope$ ./test/grbl/write_meta.py --model "lipvm1" --sn "tst123"
out G10 L2 P5 X29556.000 Y12660.000 Z13106.000
out G10 L2 P6 X26988.121 Y30320.966 Z12653.989
mcmaster@thudpad:~/doc/ext/pyuscope$ ./test/grbl/read_meta.py
meta G58:29556.000,12660.000,13106.000
meta G59:26988.120,30320.968,12653.990
Config magic number not found

mcmaster@thudpad:~/doc/ext/pyuscope$ ./test/grbl/write_meta.py --model "lipvm1" --sn "tst123"
out G10 L2 P5 X29556.000 Y12660.000 Z13106.000
out G10 L2 P6 X26988.120 Y30320.968 Z12653.990
mcmaster@thudpad:~/doc/ext/pyuscope$ ./test/grbl/read_meta.py
meta G58:29556.000,12660.000,13106.000
meta G59:26988.120,30320.970,12653.990
Config magic number not found

Is there an advantage to 1024 vs 1000?
"""

WCS_STR_LEN = 8
WCS_COMMENT = 4
WCS_SN = 5
WCS_CONFIG = 6

WCS_STR_LEN_OLD = 9


def write_wcs_packed_old2(gs, wcs, data):
    # 9 bytes, 3 bytes into each coordinate
    # WARNING: ocassional 1 bit errors on LSB
    assert len(data) == WCS_STR_LEN_OLD
    assert 1 <= wcs <= 6
    nums = {}
    data = tobytes(data)
    for i in range(3):
        offset = 3 * i
        # Pad the unused byte and then normalize to the decimal version
        thisi = struct.unpack(">i", b"\x00" + data[offset:offset + 3])[0]
        nums[i] = thisi / 1000
    # Might be loosing a digit here to rounding
    # but we have enough wiggle room just drop it for now
    out = "G10 L2 P%u X%.3f Y%.3f Z%.3f" % (wcs, nums[0], nums[1], nums[2])
    # print("out", out)
    gs.txrxs(out)


def meta_data8_to_data9(data8):
    """
    Convert from 8 byte to 9 byte packing
    Pad the lower 2 bits on each coordinate to increase margin
    (at least 1 bit needed)

    Was getting 24 bits per coordinate
    Move to getting 22 bits
    22 * 3 = 66 bits => 8 bytes + 2 bits

    Need 8 * 8 / 3 = 21.3 bits per entry
    Total bits: 9 * 8 = 72
    But will only use 8 * 8 = 64 bits
    4 more bits need to be padded
    Write as 0 for now
    """
    assert len(data8) == 8, len(data8)

    # Write as small checksum?
    pad_global = bitarray('00')
    # 8 * 8 + 2 => 66 bits, 22 bits per entry
    bits8 = bitarray()
    bits8.frombytes(data8)
    bits8 += pad_global
    ret = bytearray()
    for wordi in range(3):
        # 22 data bits + 2 LSB bits
        bits = bits8[wordi * 22:wordi * 22 + 22] + bitarray('00')
        ret += bits.tobytes()
    assert len(ret) == 9
    return ret


def meta_data9_to_data8(data9):
    assert len(data9) == 9, len(data9)

    bits8 = bitarray()
    for wordi in range(3):
        bits9 = bitarray()
        bits9.frombytes(data9[wordi * 3:wordi * 3 + 3])
        bits8 += bits9[0:22]

    # bits8 should now have 22 * 3 = 66 bits
    # Drop the last two padding bits
    ret = bits8[0:64].tobytes()
    assert len(ret) == 8, len(ret)
    return ret


def write_wcs_packed(gs, wcs, data):
    """
    Move from 9 byte to 8 byte packing
    Solves ocassional rounding errors
    Store  on each coordinate
    """
    assert len(data) == WCS_STR_LEN
    data9 = meta_data8_to_data9(data)
    write_wcs_packed_old2(gs, wcs, data9)


def write_wcs_vals(gs, wcs, vals):
    out = "G10 L2 P%u X%.3f Y%.3f Z%.3f" % (wcs, vals[0], vals[1], vals[2])
    # print("out", out)
    gs.txrxs(out)


def wcs_pad_str(s):
    assert len(s) <= WCS_STR_LEN

    if len(s) < WCS_STR_LEN:
        s = s + (" " * (WCS_STR_LEN - len(s)))
    return tobytes(s)


def wcs_pad_bytes(s):
    assert len(s) <= WCS_STR_LEN

    if len(s) < WCS_STR_LEN:
        s = s + (b" " * (WCS_STR_LEN - len(s)))
    return s


def grbl_delete_meta(gs):
    write_wcs_vals(gs, WCS_COMMENT, (0, 0, 0))
    write_wcs_vals(gs, WCS_SN, (0, 0, 0))
    write_wcs_vals(gs, WCS_CONFIG, (0, 0, 0))


def grbl_write_meta(gs, config=None, sn=None, comment=None):
    """
    Write pyuscope metadata into GRBL controller
    Hack where metadata is stored as unused WCS sets
    """
    if not comment:
        comment = ""
    if not config:
        config = b"\x00\x00\x00\x00"
    if not sn:
        sn = ""

    # 4 / 9 bytes used. Others RFU
    # 4 / 9 for config hash
    # 1 reserved (config rev?)
    assert len(config) == 4
    config = USCOPE_MAGIC + tobytes(config)

    write_wcs_packed(gs, WCS_COMMENT, wcs_pad_str(comment))
    write_wcs_packed(gs, WCS_SN, wcs_pad_str(sn))
    write_wcs_packed(gs, WCS_CONFIG, config)


def parse_gcode_coords(gcode_coords):
    # WARNING: this format loses LSB sometimes
    def parse_format1(gcode_coords):
        items = {}
        for wcsn, coords in gcode_coords.items():
            buf = b""
            for part in coords.split(","):
                buf += struct.pack("<i", int(float(part) * 1000))[0:3]
            items[wcsn] = buf
        if items[WCS_CONFIG][0:len(USCOPE_MAGIC1)] != USCOPE_MAGIC1:
            return None
        ret = {}
        ret["config"] = items[WCS_CONFIG][len(USCOPE_MAGIC1
                                              ):len(USCOPE_MAGIC1) + 4]
        # one unused reserved byte
        ret["config_rev"] = items[WCS_CONFIG][-1]
        ret["comment"] = tostr(items[WCS_COMMENT]).strip()
        ret["sn"] = tostr(items[WCS_SN]).strip()
        ret["meta_ver"] = 1
        return ret

    def parse_format2(gcode_coords):
        items = {}
        for wcsn, coords in gcode_coords.items():
            data9 = b""
            # some machines have 4 axes
            # ex: genmitsu big
            for part in coords.split(",")[0:3]:
                data9 += struct.pack(">i", int(float(part) * 1000))[1:4]
            items[wcsn] = meta_data9_to_data8(data9)
        if items[WCS_CONFIG][0:len(USCOPE_MAGIC)] != USCOPE_MAGIC:
            return None
        ret = {}
        ret["config"] = items[WCS_CONFIG][len(USCOPE_MAGIC):len(USCOPE_MAGIC) +
                                          4]
        ret["comment"] = tostr(items[WCS_COMMENT]).strip()
        ret["sn"] = tostr(items[WCS_SN]).strip()
        ret["meta_ver"] = 2
        return ret

    ret = parse_format2(gcode_coords)
    if ret is not None:
        return ret
    ret = parse_format1(gcode_coords)
    if ret is not None:
        print(
            "WARNING: detected old GRBL metadata format. Rewrite it with test/grbl/write_meta.py"
        )
        return ret
    raise NoGRBLMeta()


def grbl_read_meta(gs):
    """
    Read pyuscope metadata from GRBL controller
    Hack where metadata is stored as unused WCS sets
    return
    {
        4 bytes fixed
        "config": b"",
        9 chars max
        "comment": "",
        9 chars max
        "sn": "",
    }
    """
    gcode_coords = {}
    for l in gs.hash():
        # WCS 4/5/6
        if "G56:" not in l and "G57:" not in l and "G58:" not in l and "G59:" not in l:
            continue
        # print("meta", l)
        # [G56:123.456,234.123,312.789]
        # 123.456,234.123,312.789
        gcode, coords = l.split(":")
        # G54 => 1
        wcsn = int(gcode[1:]) - 53
        gcode_coords[wcsn] = coords
    assert WCS_CONFIG in gcode_coords, "Failed to parse WCS"
    return parse_gcode_coords(gcode_coords)


def microscope_name_hash(microscope):
    return hashlib.sha1(microscope.encode("ascii")).digest()[0:4]


def microscope_hash2name_name2hash():
    hash2name = {}
    name2hash = {}
    for d in list_microscopes():
        h = microscope_name_hash(d)
        hash2name[h] = d
        name2hash[d] = h
    return hash2name, name2hash


def microscope_hash2name():
    hash2name, _name2hash = microscope_hash2name_name2hash()
    return hash2name


def microscope_by_name_hash(h):
    hash2name = microscope_hash2name()

    name = hash2name.get(h)
    if name:
        return name
    print("Config name hashes")
    for this_h, name in hash2name.items():
        print("  %s: %s" % (name, this_h.hex()))
    raise Exception(
        f"GRBL metadata names microscope config hash {h.hex()} but no config in"
        f" {get_microscope_configs_dir()} matches. Select the config explicitly with"
        " --microscope <name> or PYUSCOPE_MICROSCOPE=<name>")


def get_grbl(port=None, gs=None, reset=False, verbose=False):
    return GRBL(port=port, gs=gs, reset=reset, verbose=verbose)


def grbl_mconfig(mconfig=None, overwrite=False):
    """
    Create a minimal GRBL config to see if it has metadata to configure microscope
    Returns None if nothing could be learned
    """
    if mconfig is None:
        mconfig = {}
    grbl = None
    try:
        grbl = get_grbl()
        info = grbl_read_meta(grbl.gs)
    except NoGRBL:
        return
    except NoGRBLMeta:
        # No metadata => skip sanity check
        # Not all microscopes have this set
        print("WARNING: detected GRBL but no metadata")
        return
    except (serial.SerialException, OSError, Timeout, PortBusy) as e:
        # Port exists but something else has it, unplugged mid probe, etc
        # Auto config is best effort: let the caller fall back
        print(f"WARNING: GRBL auto config failed: {type(e).__name__}: {e}")
        return
    finally:
        if grbl:
            grbl.close()
    if overwrite or "name" not in mconfig:
        mconfig["name"] = microscope_by_name_hash(info["config"])
    if overwrite or "serial" not in mconfig:
        mconfig["serial"] = info["sn"]
    return mconfig
