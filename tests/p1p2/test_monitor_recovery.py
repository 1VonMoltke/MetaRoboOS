"""Bounded transient RPC recovery must preserve manager-generation fencing."""

import threading
import time
import unittest

from metaos_contracts import SystemError
from metaos_runtime.manager import Manager


class FakeClient:
    timeout = 3.

    def __init__(self, failures):
        self.shared = {"calls": [], "failures": dict(failures)}

    def call(self, method, **kwargs):
        self.shared["calls"].append((method, self.timeout))
        failures = self.shared["failures"]
        if failures.get(method):
            failures[method] -= 1
            raise SystemError("worker_unavailable", "simulated lost response", 503)
        return {"ok": True}


class FakeCatalog:
    def save(self, row):
        pass

    def update_health(self, instance_id, snapshot, generation=None):
        return True


class MonitorRecoveryTests(unittest.TestCase):
    def start(self, failures):
        manager = Manager.__new__(Manager)
        manager.closing, manager.id = threading.Event(), "same-manager"
        manager.catalog, manager.monitors, manager.monitor_states = FakeCatalog(), {}, {}
        row = {"actual": "running"}
        manager.record = lambda instance: row
        client = FakeClient(failures)
        activated = manager._monitor("fixture", client)
        activated.set()
        stop, *threads = manager.monitors["fixture"]

        def cleanup():
            stop.set()
            for thread in threads:
                thread.join(2)

        self.addCleanup(cleanup)
        return manager, client, row, stop

    def test_first_lost_heartbeat_is_retried_on_short_timeout(self):
        _, client, row, stop = self.start({"heartbeat": 1})
        time.sleep(.65)
        calls = [timeout for method, timeout in client.shared["calls"] if method == "heartbeat"]
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(timeout == .25 for timeout in calls))
        self.assertFalse(stop.is_set())
        self.assertEqual(row["actual"], "running")

    def test_one_lost_health_response_does_not_stop_heartbeats(self):
        _, client, row, stop = self.start({"health": 1})
        time.sleep(2.3)
        self.assertGreaterEqual(sum(m == "health" for m, _ in client.shared["calls"]), 2)
        self.assertFalse(stop.is_set())
        self.assertEqual(row["actual"], "running")

    def test_persistent_lost_heartbeats_remain_bounded(self):
        _, _, row, stop = self.start({"heartbeat": 100})
        self.assertTrue(stop.wait(2))
        self.assertEqual(row["actual"], "fault")

    def test_repeated_health_failure_still_quarantines_worker(self):
        _, _, row, stop = self.start({"health": 100})
        self.assertTrue(stop.wait(3))
        self.assertEqual(row["actual"], "fault")


if __name__ == "__main__":
    unittest.main()
