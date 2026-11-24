"""Cooperative local deadlines shared by runtime and device providers.

Monotonic timestamps are valid only on the same host/boot. A deadline bounds
waiting; expiry never proves that a command was rejected or a resource stopped.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import math
import time
from threading import Event, RLock

from . import SystemError


@dataclass(frozen=True)
class Deadline:
    expires_at_ns: int
    cancelled: object = field(default=None, compare=False, repr=False)

    def __post_init__(self):
        if type(self.expires_at_ns) is not int or self.expires_at_ns <= 0:
            raise ValueError("Expected a positive local monotonic deadline")

    @classmethod
    def after(cls, seconds):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Expected a finite positive time budget")
        return cls(time.monotonic_ns() + int(seconds * 1e9))

    def remaining(self):
        return max(0., (self.expires_at_ns - time.monotonic_ns()) / 1e9)

    def timeout(self, maximum):
        if self.cancelled is not None and self.cancelled.is_set():
            raise SystemError("lifecycle_cancelled", "Lifecycle cancellation requested; do not start another operation", 503)
        remaining = min(float(maximum), self.remaining())
        if remaining <= 0:
            raise SystemError("deadline_exceeded", "Lifecycle deadline reached; reconcile the existing resource identity", 503)
        return remaining


_current = ContextVar("metaos_lifecycle_deadline", default=())
_lifecycle = ContextVar("metaos_lifecycle", default=None)


def timeout_for(maximum):
    for deadline in _current.get():
        maximum = deadline.timeout(maximum)
    return float(maximum)


@contextmanager
def deadline_scope(deadline, *, replace=False):
    parents = () if replace else _current.get()
    token = _current.set(parents if deadline is None else (*parents, deadline))
    try:
        yield deadline
    finally:
        _current.reset(token)


@contextmanager
def lifecycle_scope(lifecycle):
    token = _lifecycle.set(lifecycle)
    try:
        yield lifecycle
    finally:
        _lifecycle.reset(token)


@contextmanager
def cleanup_scope(default_timeout_s=90.):
    lifecycle = _lifecycle.get()
    deadline = Deadline.after(default_timeout_s) if lifecycle is None else lifecycle.begin_cleanup()
    with deadline_scope(deadline, replace=True):
        yield deadline


class Lifecycle:
    """One cleanup deadline, shared by all reverse-order handle closures."""
    def __init__(self, cleanup_timeout_s=90., startup_deadline=None):
        Deadline.after(cleanup_timeout_s)  # Validate before opening resources.
        self.cleanup_timeout_s = cleanup_timeout_s
        self.cancelled = Event()
        # An unspecified timer still carries cancellation during provider open.
        self.startup_deadline = replace(startup_deadline or Deadline(2**63 - 1), cancelled=self.cancelled)
        self.cleanup_deadline = None
        self._lock = RLock()

    def begin_cleanup(self, expires_at_ns=None):
        candidate = Deadline.after(self.cleanup_timeout_s) if expires_at_ns is None else Deadline(expires_at_ns)
        with self._lock:
            if self.cleanup_deadline is None or candidate.expires_at_ns < self.cleanup_deadline.expires_at_ns:
                self.cleanup_deadline = candidate
            return self.cleanup_deadline
