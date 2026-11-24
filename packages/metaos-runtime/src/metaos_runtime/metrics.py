"""Fixed-cardinality, process-local timing evidence; no disk or network I/O."""
from contextlib import contextmanager
import copy
import math
from threading import Lock
import time


class Timings:
    """Cumulative timings in seconds, with fixed histogram boundaries.

    Call sites declare all names up front. Never use task/resource/command IDs
    as metric names. Snapshots are observations, never control authority.
    """
    bounds = (.001, .005, .025, .1, .25, .5, 1., 1.5, 3., 10.)

    def __init__(self, names):
        self.lock = Lock()
        self.rows = {name: {"count": 0, "failures": 0, "sum_s": 0., "max_s": 0.,
            "last_s": 0., "last_at_ns": None, "buckets": [0] * (len(self.bounds) + 1)} for name in names}

    def observe(self, name, elapsed_s, *, failed=False):
        if not math.isfinite(elapsed_s) or elapsed_s < 0:
            raise ValueError("Timing must be finite and nonnegative")
        with self.lock:
            row = self.rows[name]
            row["count"] += 1
            row["failures"] += bool(failed)
            row["sum_s"] += elapsed_s
            row["max_s"] = max(row["max_s"], elapsed_s)
            row["last_s"], row["last_at_ns"] = elapsed_s, time.monotonic_ns()
            bucket = next((i for i, bound in enumerate(self.bounds) if elapsed_s <= bound), len(self.bounds))
            row["buckets"][bucket] += 1

    @contextmanager
    def measure(self, name):
        start, failed = time.monotonic(), False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            self.observe(name, time.monotonic() - start, failed=failed)

    @contextmanager
    def wait_lock(self, name, lock):
        start = time.monotonic()
        lock.acquire()
        try:
            self.observe(name, time.monotonic() - start)
            yield
        finally:
            lock.release()

    def snapshot(self):
        with self.lock:
            return {"clock": "process_monotonic", "histogram_upper_bounds_s": [*self.bounds, None],
                "histogram_counts": "noncumulative", "operations": copy.deepcopy(self.rows)}


class MonitorState:
    """Transport observations, separate from durable lifecycle and leases."""
    def __init__(self):
        self.lock = Lock()
        self.timings = Timings(("heartbeat.rpc", "heartbeat.confirmation_gap", "health.rpc"))
        self.fault = None
        self.rows = {method: {"state": "starting", "last_confirmation_ns": None,
            "last_error_code": None, "consecutive_failures": 0} for method in ("heartbeat", "health")}

    def record(self, method, code=None):
        now = time.monotonic_ns()
        with self.lock:
            row = self.rows[method]
            if code is None:
                if method == "heartbeat" and row["last_confirmation_ns"] is not None:
                    self.timings.observe("heartbeat.confirmation_gap", (now - row["last_confirmation_ns"]) / 1e9)
                row.update(state="ready", last_confirmation_ns=now, consecutive_failures=0)
            else:
                row.update(state="retrying", last_error_code=code,
                    consecutive_failures=row["consecutive_failures"] + 1)

    def fail(self, code):
        with self.lock:
            self.fault = code

    def snapshot(self, stopped=False):
        now = time.monotonic_ns()
        with self.lock:
            rows, fault = copy.deepcopy(self.rows), self.fault
        for row in rows.values():
            confirmed = row["last_confirmation_ns"]
            row["confirmation_age_s"] = None if confirmed is None else max(0., (now - confirmed) / 1e9)
        return {"observation_only": True, "clock": "process_monotonic", "stopped": stopped,
            "fault_code": fault, **rows, "timings": self.timings.snapshot()}
