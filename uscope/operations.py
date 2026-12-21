"""
Operation admission: who owns the microscope right now (Qt free)

A status check followed by a start races with another start. reserve()
checks and records an operation under one lock instead, so of two competing
starts exactly one wins; the other gets OperationBusy with a readable reason

Operations name the resources they use:
    MOTION: stage moves (jog, move, autofocus)
    IMAGER: imager properties (exposure metering, autofocus)
    XY3P: XY3P corners (scan startup autofocuses them, die setup sets them)
    OBJECTIVE: active objective (scan pixel size)
An exclusive operation (default) conflicts with any other user of one of its
resources. Shared operations (ex: a single property write) only conflict with
exclusive ones, so short commands don't refuse each other

Reservations are not locks: nothing waits. STOP and status never reserve
The registry lock is only held to update the table. Never call into hardware
from a source (see add_source())
"""

import threading
import time

MOTION = "motion"
IMAGER = "imager"
XY3P = "xy3p"
OBJECTIVE = "objective"
ALL = frozenset((MOTION, IMAGER, XY3P, OBJECTIVE))


class OperationBusy(RuntimeError):
    """
    Conflicts with a running operation. str(): why
    """
    pass


class Operation:
    """
    A reservation. Release exactly once: release() is idempotent
    Use as a context manager to release on exit
    """

    def __init__(self, operations, kind, reason, resources, shared, parent):
        self.operations = operations
        self.kind = kind
        self.reason = reason
        self.resources = frozenset(resources)
        self.shared = shared
        self.parent = parent
        self.t = time.time()
        self.released = False

    def ancestors(self):
        op = self.parent
        while op is not None:
            yield op
            op = op.parent

    def release(self):
        self.operations._release(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.release()

    def status(self):
        return {
            "kind": self.kind,
            "reason": self.reason,
            "resources": sorted(self.resources),
            "shared": self.shared,
            "t": self.t,
        }


class Operations:
    """
    Thread safe
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.active = []
        self.sources = []

    def add_source(self, source):
        """
        Work started elsewhere that admission should respect
        (ex: a scan started by a script)
        source() returns (reason, resources) while busy, else None
        Called under the registry lock: must not block or call back in here
        """
        with self.lock:
            self.sources.append(source)

    def remove_source(self, source):
        with self.lock:
            if source in self.sources:
                self.sources.remove(source)

    def _source_busy(self):
        # Registry lock held
        ret = []
        for source in self.sources:
            busy = source()
            if busy:
                reason, resources = busy
                ret.append((reason, frozenset(resources)))
        return ret

    def _conflict(self, resources, shared, parent):
        # Registry lock held. Returns the reason or None
        ancestors = set()
        if parent is not None:
            if parent not in self.active:
                raise OperationBusy("Parent operation is no longer active")
            ancestors = {parent, *parent.ancestors()}
        for op in self.active:
            if op in ancestors:
                continue
            if shared and op.shared:
                continue
            if op.resources & resources:
                return op.reason
        for reason, source_resources in self._source_busy():
            if source_resources & resources:
                return reason
        return None

    def reserve(self,
                kind,
                reason,
                resources=ALL,
                shared=False,
                parent=None):
        """
        kind: short name, ex: "scan"
        reason: why others are refused, ex: "A scan is running"
        parent: an operation that launches this one (ex: a script's own
            scan): doesn't conflict with it
        Returns an Operation. Raises OperationBusy
        """
        resources = frozenset(resources)
        with self.lock:
            busy = self._conflict(resources, shared, parent)
            if busy:
                raise OperationBusy(busy)
            op = Operation(self,
                           kind=kind,
                           reason=reason,
                           resources=resources,
                           shared=shared,
                           parent=parent)
            self.active.append(op)
        return op

    def check(self, resources=ALL, shared=False, parent=None):
        """
        Raise OperationBusy if reserve() would. Advisory: prefer reserve()
        """
        with self.lock:
            busy = self._conflict(frozenset(resources), shared, parent)
        if busy:
            raise OperationBusy(busy)

    def _release(self, op):
        with self.lock:
            if op.released:
                return
            op.released = True
            self.active.remove(op)

    def busy_reason(self):
        """
        First reason anything is running, None if idle
        """
        with self.lock:
            if self.active:
                return self.active[0].reason
            busy = self._source_busy()
        return busy[0][0] if busy else None

    def status(self):
        """
        [{"kind", "reason", "resources", "shared", "t"}] reservations, then
        sources ({"kind": "source", ...})
        """
        with self.lock:
            ret = [op.status() for op in self.active]
            for reason, resources in self._source_busy():
                ret.append({
                    "kind": "source",
                    "reason": reason,
                    "resources": sorted(resources),
                    "shared": False,
                    "t": None,
                })
        return ret


_for_session_lock = threading.Lock()


def for_session(session):
    """
    The session's registry, created on first use
    Everything driving one session (web routes, scripts, Argus) shares it
    """
    with _for_session_lock:
        ret = getattr(session, "operations", None)
        if ret is None:
            ret = Operations()
            session.operations = ret
        return ret
