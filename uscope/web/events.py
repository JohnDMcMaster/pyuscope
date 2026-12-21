"""
Push state changes to web clients (/api/v1/events)

The hub thread polls the session (cheap, cached values only) and publishes
what changed. Log lines and scan events are published as they happen
Messages are JSON objects with a "type" key, see api.py events() for the list
"""

from uscope import operations as uoperations

from collections import deque
import asyncio
import math
import threading
import time
import traceback


def json_safe(val):
    """
    Plain JSON value: tuples => lists, numpy scalars => python, NaN => None
    """
    if isinstance(val, dict):
        return {str(k): json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple, set)):
        return [json_safe(v) for v in val]
    if isinstance(val, bool) or val is None or isinstance(val, (int, str)):
        return val
    if isinstance(val, float):
        return None if math.isnan(val) or math.isinf(val) else val
    # numpy scalars
    item = getattr(val, "item", None)
    if item is not None:
        return json_safe(item())
    return str(val)


class EventClient:
    # Queued messages before a client is considered stuck
    MAX_QUEUE = 1000

    def __init__(self, loop):
        self.loop = loop
        self.queue = asyncio.Queue(maxsize=self.MAX_QUEUE)
        # Messages were dropped: client must reconnect to get a consistent state
        self.lagged = False

    def _put(self, msg):
        # Event loop thread
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            self.lagged = True

    def put(self, msg):
        """Thread safe"""
        try:
            self.loop.call_soon_threadsafe(self._put, msg)
        except RuntimeError:
            # Loop closed
            pass

    async def get(self):
        return await self.queue.get()


class EventHub:
    POLL_PERIOD = 0.1
    # Ask the motion thread for a fresh position this often
    POS_REFRESH_PERIOD = 0.2
    LOG_HISTORY = 200

    def __init__(self, session, scans=None, die_setup=None, operations=None):
        self.session = session
        self.scans = scans
        self.die_setup = die_setup
        self.operations = operations
        self.clients = set()
        self.lock = threading.Lock()
        self.log_history = deque(maxlen=self.LOG_HISTORY)
        # type => last published value
        self.last = {}
        self.thread = None
        self.stop_event = threading.Event()
        self.tpos_refresh = 0.0
        self.listening_log = False

    def start(self):
        if hasattr(self.session, "add_log_listener"):
            self.session.add_log_listener(self.log_line)
            self.listening_log = True
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run,
                                       name="web-events",
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=2.0)
            self.thread = None
        if self.listening_log:
            self.session.remove_log_listener(self.log_line)
            self.listening_log = False

    """
    Clients
    """

    def subscribe(self, loop):
        client = EventClient(loop)
        with self.lock:
            self.clients.add(client)
        return client

    def unsubscribe(self, client):
        with self.lock:
            self.clients.discard(client)

    def publish(self, msg):
        """Thread safe"""
        msg = json_safe(msg)
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            client.put(msg)

    def log_line(self, msg):
        line = {"t": time.time(), "msg": msg}
        with self.lock:
            self.log_history.append(line)
        self.publish({"type": "log", **line})

    def get_log_history(self):
        with self.lock:
            return list(self.log_history)

    """
    State polling
    """

    def position(self):
        return dict(self.session.motion_thread.get_pos_cache() or {})

    def status(self):
        """
        operations: why the microscope is reserved (see uscope.operations)
        Short shared commands (ex: a property write) aren't listed
        """
        status = self.session.microscope.system_status_ts()
        reasons = []
        dead = self.session.motion_thread.dead
        if dead is not None:
            status["motion_fault"] = str(dead)
            reasons.append(str(dead))
        if self.operations is not None:
            for op in self.operations.status():
                if not op["shared"] and op["reason"] not in reasons:
                    reasons.append(op["reason"])
        status["operations"] = reasons
        status["busy"] = not is_idle(status) or bool(reasons)
        return status

    def imager_values(self):
        return self.session.imager_properties.get_disp_properties_ts()

    def objective(self):
        return {
            "name": self.session.get_active_objective(),
            "config": dict(self.session.objective_config()),
        }

    def xy3p(self):
        xy3p = getattr(self.session, "xy3p", None)
        return {} if xy3p is None else dict(xy3p.get_corners())

    def _changed(self, key, val):
        val = json_safe(val)
        if self.last.get(key, None) == val and key in self.last:
            return False
        self.last[key] = val
        return True

    def poll(self):
        now = time.time()
        motion_thread = self.session.motion_thread
        if now - self.tpos_refresh >= self.POS_REFRESH_PERIOD:
            self.tpos_refresh = now
            # Don't pile up behind a long move: the cache updates on its own then
            if motion_thread.qsize() == 0:
                motion_thread.update_pos_cache()

        pos = self.position()
        if self._changed("position", pos):
            self.publish({"type": "position", "pos": pos})
        status = self.status()
        if self._changed("status", status):
            self.publish({"type": "status", "status": status})
        values = json_safe(self.imager_values())
        last_values = self.last.get("properties", {})
        diff = {k: v for k, v in values.items() if last_values.get(k) != v}
        if "properties" not in self.last or diff:
            self.last["properties"] = values
            self.publish({"type": "properties", "values": diff})
        objective = self.objective()
        if self._changed("objective", objective):
            self.publish({"type": "objective", **objective})
        corners = self.xy3p()
        if self._changed("xy3p", corners):
            self.publish({"type": "xy3p", "corners": corners})
        if self.scans is not None:
            scan = self.scans.status()
            if self._changed("scan", scan):
                self.publish({"type": "scan", "scan": scan})
        if self.die_setup is not None:
            die_setup = self.die_setup.status()
            if self._changed("die_setup", die_setup):
                self.publish({"type": "die_setup", "die_setup": die_setup})

    def _run(self):
        while not self.stop_event.wait(self.POLL_PERIOD):
            try:
                self.poll()
            except Exception:
                traceback.print_exc()
                # Don't spam the console 10x / sec
                self.stop_event.wait(1.0)


def is_idle(status):
    """
    Same rules as ScriptingPlugin.is_idle()
    """
    imager_idle = not status.get("imager", {}).get("active", False)
    motion_idle = not status.get("motion", {}).get("active", False)
    planner_idle = status.get("planner") is None
    autofocus_idle = not status.get("autofocusing", False)
    snapshot_idle = not status.get("taking_snapshot", False)
    return (imager_idle and motion_idle and planner_idle and autofocus_idle
            and snapshot_idle)


class Jogger:
    """
    Jog driven by web clients with a dead man switch
    The client resends its jog command (keepalive) at least every
    DEADMAN_TIMEOUT seconds, ex: every 0.2 sec while a button is held
    Jogging stops if it doesn't, if it disconnects or sends a zero jog
    One client jogs at a time: the last one to send a jog
    """
    PERIOD = 0.2
    DEADMAN_TIMEOUT = 0.6

    def __init__(self, session, on_stop=None, operations=None):
        """
        on_stop(owner, reason): jogging stopped other than by owner request
        operations: admission (default: the session's)
        Jogging reserves motion from the first nonzero jog until the jog is
        cancelled: no scan / die setup start meanwhile and the reverse
        """
        self.session = session
        self.on_stop = on_stop
        if operations is None:
            operations = uoperations.for_session(session)
        self.operations = operations
        self.lock = threading.Lock()
        self.owner = None
        self.axes = {}
        # Reservation while jogging, released once the jog is cancelled
        self.op = None
        self.tkeepalive = None
        self.controller = None
        self.thread = None
        self.stop_event = threading.Event()
        # Start / stop now instead of on the next period
        self.wake = threading.Event()

    def start(self):
        self.controller = self.session.motion_thread.get_jog_controller(
            self.PERIOD)
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run,
                                       name="web-jog",
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=2.0)
            self.thread = None
        with self.lock:
            self.owner = None
            self.axes = {}
            self._release_op()

    def _release_op(self):
        # self.lock held
        if self.op is not None:
            self.op.release()
            self.op = None

    def validate_axes(self, axes):
        """
        Returns {axis: float in [-1, +1]}. Raises ValueError
        """
        motion_axes = self.session.motion.axes()
        ret = {}
        if not isinstance(axes, dict):
            raise ValueError("jog axes: expected an object")
        for axis, val in axes.items():
            if axis not in motion_axes:
                raise ValueError(f"jog: unknown axis {axis}")
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"jog: axis {axis}: expected a number")
            val = float(val)
            if math.isnan(val):
                raise ValueError(f"jog: axis {axis}: expected a number")
            ret[axis] = max(-1.0, min(1.0, val))
        return ret

    def jog(self, owner, axes):
        """
        Start / update / keep alive a jog. All zero axes stop
        Raises ValueError on bad axes, OperationBusy (RuntimeError) if jogging
        isn't allowed now
        """
        axes = self.validate_axes(axes)
        axes = {axis: val for axis, val in axes.items() if val}
        with self.lock:
            if axes and self.op is None:
                try:
                    self.op = self.operations.reserve("jog", "Jogging",
                                                      [uoperations.MOTION])
                except uoperations.OperationBusy as e:
                    raise uoperations.OperationBusy(f"Can't jog: {e}")
            if bool(axes) != bool(self.axes):
                self.wake.set()
            self.owner = owner if axes else None
            self.axes = axes
            self.tkeepalive = time.time()

    def release(self, owner, reason=None):
        """
        Stop jogging if owner is jogging (ex: owner disconnected)
        """
        with self.lock:
            if self.owner is not owner:
                return
            self.owner = None
            self.axes = {}
            self.wake.set()
        if reason and self.on_stop:
            self.on_stop(owner, reason)

    def is_jogging(self):
        with self.lock:
            return bool(self.axes)

    def cancel(self):
        # Global STOP also cancels a jog owned by a different client.
        with self.lock:
            self.owner = None
            self.axes = {}
            self.wake.set()

    def _tick(self):
        stopped = None
        with self.lock:
            if self.owner is not None and time.time(
            ) - self.tkeepalive > self.DEADMAN_TIMEOUT:
                stopped = self.owner
                self.owner = None
                self.axes = {}
            # update() only enqueues motion. Serialize that enqueue with
            # cancel so a stale tick can't restart jogging after STOP.
            self.controller.update(dict(self.axes))
            if not self.axes:
                self._release_op()
        if stopped is not None:
            self.session.log("Web jog: keepalive timeout, stopping")
            if self.on_stop:
                self.on_stop(stopped, "keepalive timeout")

    def _run(self):
        while True:
            self.wake.wait(self.PERIOD)
            self.wake.clear()
            if self.stop_event.is_set():
                break
            try:
                self._tick()
            except Exception:
                traceback.print_exc()
        try:
            if self.controller.jogging:
                self.session.motion_thread.jog_cancel()
        except Exception:
            traceback.print_exc()
