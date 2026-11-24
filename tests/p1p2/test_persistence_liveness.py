"""Slow telemetry persistence must not starve existing authority or status reads."""

import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from metaos_contracts import SystemError, SystemSpec
from metaos_runtime.client import Client, LeaseKeeper
from metaos_runtime.gateway import Gateway
from metaos_runtime.manager import Catalog, Manager
from metaos_runtime.server import create_credentials, handler_for, load_credentials
from metaos_runtime.store import Store
from metaos_mock_arm import MockArm

from helpers import RESOURCE, command, spec, wait


class PersistenceLivenessTests(unittest.TestCase):
    def directory(self):
        temporary = tempfile.TemporaryDirectory(prefix="metaos-persistence-")
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name)

    def server(self, backend, root):
        credential_file = root / "credentials.json"
        create_credentials(credential_file)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(backend, load_credentials(credential_file)))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(3)

        self.addCleanup(close)
        return Client(f"http://127.0.0.1:{server.server_port}", credential_file)

    def hold_persistence(self, lock):
        entered, release = threading.Event(), threading.Event()

        def blocked():
            with lock:
                entered.set()
                release.wait(20)

        thread = threading.Thread(target=blocked, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))

        def close():
            release.set()
            thread.join(3)

        self.addCleanup(close)
        return close

    def test_real_worker_lease_survives_catalog_write_block_longer_than_ttl(self):
        root = self.directory()
        manager = Manager(root, root)
        self.addCleanup(manager.close)
        manager.register("main", SystemSpec.model_validate_json(json.dumps(spec())))
        # Match the problematic scale without duplicating shared GPU/native assets.
        row = manager.record("main")
        row["descriptors"][0]["metadata"]["fixture_padding"] = "x" * 4_660_000
        manager.catalog.save(row)
        client = self.server(manager, root)
        with LeaseKeeper(client, RESOURCE, ttl_s=10.) as keeper:
            initial = keeper.check()
            request = command(client, initial, 13.)
            client.submit(request)
            wait(lambda: client.result(request["command_id"])["status"] == "executing")
            unlock = self.hold_persistence(manager.catalog.lock)
            try:
                until = time.monotonic() + 11.5
                while time.monotonic() < until:
                    self.assertEqual(client.result(request["command_id"])["status"], "executing")
                    self.assertEqual(keeper.check()["lease_id"], initial["lease_id"])
                    time.sleep(.2)
                self.assertGreater(keeper.check()["expires_at_ns"], initial["expires_at_ns"] + 9 * 10**9)
            finally:
                unlock()
            result = client.wait(request["command_id"], timeout_s=5)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["result"]["state"]["data"]["execution_count"], 1)
            self.assertEqual(result["result"]["state"]["data"]["stop_count"], 0)

    def test_live_progress_and_lease_survive_blocked_journal_longer_than_ttl(self):
        root = self.directory()
        gateway = Gateway({RESOURCE: MockArm({})}, root)
        self.addCleanup(gateway.close)
        client = self.server(gateway, root)
        with LeaseKeeper(client, RESOURCE, ttl_s=10.) as keeper:
            initial = keeper.check()
            request = command(client, initial, 13.)
            client.submit(request)
            wait(lambda: client.result(request["command_id"])["status"] == "executing")
            unlock = self.hold_persistence(gateway.store.journal_lock)
            try:
                until = time.monotonic() + 11.5
                progress = []
                while time.monotonic() < until:
                    result = client.result(request["command_id"])
                    self.assertEqual(result["status"], "executing")
                    progress.append(result["feedback"].get("progress", 0.))
                    self.assertEqual(keeper.check()["control_epoch"], initial["control_epoch"])
                    time.sleep(.2)
                self.assertGreater(progress[-1], progress[0] + .5)
                self.assertGreater(keeper.check()["expires_at_ns"], initial["expires_at_ns"] + 9 * 10**9)
                self.assertLessEqual(len(gateway.store._pending_progress), 1)
            finally:
                unlock()
            self.assertEqual(client.wait(request["command_id"], timeout_s=5)["status"], "succeeded")

    def test_health_is_volatile_and_generation_fenced(self):
        root = self.directory()
        catalog = Catalog(root)
        self.addCleanup(catalog.db.close)
        catalog.save({"id": "main", "actual": "running", "desired": "running", "generation": 2,
                      "resource_ids": [RESOURCE], "descriptors": [{"large": "x" * 100_000}]})
        queries = []
        catalog.db.set_trace_callback(queries.append)
        self.assertFalse(catalog.update_health("main", {"stale": True}, 1))
        self.assertTrue(catalog.update_health("main", {"current": True}, 2))
        self.assertEqual(catalog.records()["main"]["last_health"], {"current": True})
        self.assertNotIn("descriptors", catalog.records(descriptors=False)["main"])
        self.assertEqual(queries, [])
        persisted = json.loads(catalog.db.execute("SELECT record FROM instances").fetchone()[0])
        self.assertNotIn("last_health", persisted)

    def test_volatile_progress_restarts_unknown_and_terminal_stays_durable(self):
        root = self.directory()
        store = Store(root)
        base = {"command_id": "one", "owner": "operator-a", "resource_id": RESOURCE,
                "status": "accepted", "updated_at_ns": 1, "feedback": {}}
        store.save(base, "digest")
        store.progress({**base, "status": "executing", "updated_at_ns": 2, "feedback": {"progress": .5}}, "digest")
        self.assertEqual(store.lookup("one")[2]["feedback"], {"progress": .5})
        # Inspect only durable bytes, as a new process would after a crash.
        persisted = json.loads(store.db.execute("SELECT record FROM commands WHERE id='one'").fetchone()[0])
        self.assertEqual(persisted["status"], "accepted")
        second = {**base, "command_id": "two", "status": "succeeded"}
        store.save(second, "digest2")
        store.close()
        restarted = Store(root)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.lookup("one")[2]["status"], "outcome_unknown")
        self.assertIn(RESOURCE, restarted.faults())
        self.assertEqual(restarted.lookup("two")[2]["status"], "succeeded")
        with self.assertRaises(RuntimeError):
            restarted.progress({**second, "status": "executing"}, "digest2")

    def test_failed_route_conflict_never_overwrites_committed_cache(self):
        root = self.directory()
        catalog = Catalog(root)
        self.addCleanup(catalog.db.close)
        catalog.bind("command", "main", "operator-a", "digest")
        with self.assertRaises(SystemError):
            catalog.bind("command", "other", "operator-a", "digest")
        self.assertEqual(catalog.route("command"), ("main", "operator-a", "digest"))
        reopened = Catalog(root)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.route("command"), catalog.route("command"))


if __name__ == "__main__":
    unittest.main()
