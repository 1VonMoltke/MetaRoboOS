"""Sustained real Worker faults and exact authority expiration boundaries."""
import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from metaos_contracts import LeaseReference, SystemError, SystemSpec
from metaos_runtime.manager import Manager
from metaos_runtime.metrics import Timings
from metaos_runtime.process import alive
from metaos_runtime.worker import Authority, WorkerClient

from helpers import RESOURCE, spec, wait


class ControlFaultTests(unittest.TestCase):
    def system(self):
        parent = Path(os.environ.get("METAOS_TEST_ROOT", tempfile.gettempdir()))
        parent.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix=self._testMethodName + "-", dir=parent))
        manager = Manager(root, root, worker_cleanup_timeout_s=5., native_cleanup_timeout_s=5.)
        original = subprocess.Popen

        def spawn(argv, **kwargs):
            if "metaos_runtime.worker" in argv:
                argv = [argv[0], "-I", "-B", str(Path(__file__).with_name("slow_journal_worker.py")), *argv[5:]]
            return original(argv, **kwargs)

        with patch("metaos_runtime.manager.subprocess.Popen", side_effect=spawn):
            manager.register("main", SystemSpec.model_validate_json(json.dumps(spec())))
        directory = manager.directory("main")
        identity = manager.record("main")["identity"]

        def cleanup():
            (directory / "release-journal").touch()
            manager.close()
            self.assertFalse(alive(identity))
            (root / "resource-audit.json").write_text(json.dumps({"owned_worker": identity,
                "worker_absent": True, "test_only_process": True}, indent=2) + "\n")
        self.addCleanup(cleanup)
        worker = WorkerClient(directory, manager_id=manager.id)
        return root, manager, worker

    def run_action(self, worker, ttl, duration):
        lease = worker.call("acquire", owner="operator-a", request={"resource_id": RESOURCE, "ttl_s": ttl})
        now = time.monotonic_ns()
        state = worker.call("state", resource=RESOURCE)
        request = {"command_id": "fault-probe", "resource_id": RESOURCE, "lease_id": lease["lease_id"],
            "control_epoch": lease["control_epoch"], "capability": "manipulation.move_joint/v1",
            "arguments": {"positions": [1., -1.], "duration_s": duration}, "units": ["rad", "rad"],
            "frame_id": "mock_joint", "state_sequence": state["sequence"],
            "clock_id": state["clock_id"], "not_after_ns": now + 30_000_000_000}
        worker.call("submit", owner="operator-a", request=request)
        wait(lambda: worker.call("get", owner="operator-a", command_id=request["command_id"])["status"] == "executing")
        directory = worker.directory
        (directory / "block-journal").touch()
        wait(lambda: (directory / "journal-blocked").exists())
        return lease, request

    def retain(self, root, report):
        (root / "fault-audit.json").write_text(json.dumps(report, indent=2) + "\n")

    def test_independent_worker_survives_journal_stall_and_recurring_heartbeat_reply_loss(self):
        root, manager, worker = self.system()
        # The real heartbeat arrives; the caller loses every fourth reply.
        real_call = WorkerClient.call
        calls, lost = 0, 0

        def lossy(client, method, **arguments):
            nonlocal calls, lost
            result = real_call(client, method, **arguments)
            if method == "heartbeat":
                calls += 1
                if calls % 4 == 0:
                    lost += 1
                    raise SystemError("worker_unavailable", "Injected lost heartbeat reply", 503)
            return result

        lease, request = self.run_action(worker, 10., 4.)
        initial = lease["expires_at_ns"]
        until = time.monotonic() + 11.5
        durations = []
        with patch.object(WorkerClient, "call", lossy):
            # Simultaneous Catalog transaction-lock contention and read traffic.
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                def query():
                    for _ in range(30):
                        manager.health()
                        worker.call("get", owner="operator-a", command_id=request["command_id"])
                        time.sleep(.04)
                with manager.catalog.lock:
                    row = manager.record("main")
                    row["descriptors"][0]["metadata"]["fixture_padding"] = "x" * 4_660_000
                    transaction = pool.submit(manager.catalog.save, row)
                    jobs = [pool.submit(query) for _ in range(3)]
                    while time.monotonic() < until:
                        started = time.monotonic()
                        lease = manager.renew("operator-a", LeaseReference.model_validate({k: lease[k] for k in ("resource_id", "lease_id", "control_epoch")}), 10.)
                        durations.append(time.monotonic() - started)
                        self.assertEqual(lease["lease_id"], request["lease_id"])
                        self.assertEqual(lease["control_epoch"], request["control_epoch"])
                        time.sleep(.15)
                transaction.result(5)
                for job in jobs:
                    job.result(5)
            self.assertGreaterEqual(lost, 5)
            self.assertLess(max(durations), .5)
            self.assertGreater(lease["expires_at_ns"], initial + 10_000_000_000)
            result = worker.call("get", owner="operator-a", command_id=request["command_id"])
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["result"]["state"]["data"]["execution_count"], 1)
            self.assertEqual(result["result"]["state"]["data"]["stop_count"], 0)
            # Terminal persistence completed while the journal remained stalled.
            with sqlite3.connect((worker.directory / "runtime/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
                durable = json.loads(db.execute("SELECT record FROM commands WHERE id=?", (request["command_id"],)).fetchone()[0])
            self.assertEqual(durable["status"], "succeeded")
            health = worker.call("health")
            self.assertFalse(health["suspended"])
            self.assertLessEqual(health["telemetry"]["pending_events"], 256)
            monitor = manager.health()["monitors"]["main"]
            self.assertIsNone(monitor["fault_code"])
            self.assertGreaterEqual(monitor["timings"]["operations"]["heartbeat.rpc"]["failures"], 5)
            self.assertGreater(manager.health()["catalog_metrics"]["operations"]["lock_wait"]["max_s"], 10.)
            self.retain(root, {"journal_stall_s": 11.5, "lease_ttl_s": 10., "lost_heartbeat_replies": lost,
                "renew_max_s": max(durations), "renew_count": len(durations), "execution_count": 1,
                "terminal_committed_during_stall": True, "manager_health": manager.health(), "worker_health": health})
        (worker.directory / "release-journal").touch()
        worker.call("release", owner="operator-a", reference={k: lease[k] for k in ("resource_id", "lease_id", "control_epoch")})

    def test_expired_lease_stops_during_stalled_journal_and_cannot_be_renewed(self):
        root, manager, worker = self.system()
        lease, request = self.run_action(worker, 1.2, 10.)
        result = wait(lambda: (row if row["status"] == "cancelled" else None)
            if (row := worker.call("get", owner="operator-a", command_id=request["command_id"])) else None, 4)
        self.assertEqual(result["reason"], "lease_expired")
        self.assertTrue(result["result"]["stop"]["stopped"])
        with self.assertRaises(SystemError) as caught:
            worker.call("renew", owner="operator-a", reference={k: lease[k] for k in ("resource_id", "lease_id", "control_epoch")}, ttl_s=10.)
        self.assertEqual(caught.exception.code, "stale_lease")
        self.assertEqual(result["result"]["state"]["data"]["execution_count"], 1)
        self.retain(root, {"result": result, "late_renewal": caught.exception.code, "journal_still_blocked": True})

    def test_actual_heartbeat_outage_stops_during_stalled_journal(self):
        root, manager, worker = self.system()
        lease, request = self.run_action(worker, 10., 10.)
        manager.monitors["main"][0].set()
        self.assertEqual(manager.record("main")["actual"], "running")
        self.assertEqual(manager.health()["status"], "degraded")
        result = wait(lambda: (row if row["status"] == "cancelled" else None)
            if (row := worker.call("get", owner="operator-a", command_id=request["command_id"])) else None, 4)
        self.assertEqual(result["reason"], "manager_lost")
        self.assertTrue(result["result"]["stop"]["stopped"])
        with self.assertRaises(SystemError) as caught:
            worker.call("heartbeat")
        self.assertEqual(caught.exception.code, "stale_manager")
        self.retain(root, {"result": result, "late_heartbeat": caught.exception.code, "journal_still_blocked": True})

    def test_telemetry_queue_overflow_is_bounded_and_visible(self):
        from metaos_runtime.store import Store
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            try:
                # Stop the consumer deterministically; no timing-dependent size.
                store._progress_stop.set()
                store._progress_writer.join(2)
                for index in range(1000):
                    store.telemetry("fixture", ordinal=index)
                self.assertEqual(store.telemetry_status()["pending_events"], 256)
                self.assertEqual(store.telemetry_status()["dropped_events"], 744)
            finally:
                store.close()


class AuthorityBoundaryTests(unittest.TestCase):
    def test_late_heartbeat_and_control_rpc_cannot_revive_expired_authority(self):
        class Gateway:
            def __init__(self):
                self.suspended = threading.Event()
                self.store = self
            def telemetry(self, *args, **kwargs):
                pass
            def suspend(self, reason):
                self.suspended.set()
            def resume(self):
                self.suspended.clear()
            def snapshot(self):
                return {}
        for method in ("heartbeat", "renew"):
            with self.subTest(method=method):
                stopping, gateway = threading.Event(), Gateway()
                authority = Authority(gateway, stopping)
                stopping.set()
                authority.watchdog.join(2)
                authority._now = lambda: 100.
                authority.invoke("claim", {"manager_id": "same-manager", "clock_id": "clock"})
                authority._now = lambda: 101.5
                with self.assertRaises(SystemError) as caught:
                    authority.invoke(method, {"manager_id": "same-manager"})
                self.assertEqual(caught.exception.code, "stale_manager")
                self.assertIsNone(authority.manager)
                self.assertTrue(gateway.suspended.is_set())
                self.assertEqual(authority.pending_loss, ("same-manager", 1.5))

    def test_timing_histograms_are_bounded_and_have_no_dynamic_identifiers(self):
        timings = Timings(("heartbeat",))
        for value in (.001, .1, .2, 12.):
            timings.observe("heartbeat", value, failed=value == .2)
        row = timings.snapshot()["operations"]["heartbeat"]
        self.assertEqual(sum(row["buckets"]), 4)
        self.assertEqual((row["count"], row["failures"], row["max_s"]), (4, 1, 12.))
        with self.assertRaises(KeyError):
            timings.observe("arbitrary-command-id", .1)
