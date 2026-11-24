"""Real worker exit, shared deadlines and conservative cleanup outcomes."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from metaos_contracts import SystemError, SystemSpec
from metaos_contracts.lifecycle import Deadline, Lifecycle, deadline_scope, timeout_for
from metaos_runtime.manager import Manager
from metaos_runtime.client import Client
from metaos_runtime.native import cleanup_native
from metaos_runtime.process import alive
from metaos_runtime.server import create_credentials
from helpers import spec


class LifecycleTests(unittest.TestCase):
    def test_query_wait_caps_individual_http_request_to_remaining_budget(self):
        class SlowStatus(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                time.sleep(1.)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"executing"}')
                except (BrokenPipeError, ConnectionResetError):
                    pass
        with tempfile.TemporaryDirectory() as root:
            credentials = Path(root) / "credentials.json"
            create_credentials(credentials)
            server = ThreadingHTTPServer(("127.0.0.1", 0), SlowStatus)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
            thread.start()
            try:
                client = Client(f"http://127.0.0.1:{server.server_port}", credentials, timeout_s=3.)
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    client.wait("existing-command", timeout_s=.1)
                self.assertLess(time.monotonic() - started, .5)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2.)

    def test_nested_deadlines_never_extend_parent_but_cleanup_has_own_budget(self):
        with deadline_scope(Deadline(time.monotonic_ns() - 1)):
            with deadline_scope(Deadline.after(10)):
                with self.assertRaises(SystemError) as caught:
                    timeout_for(1)
                self.assertEqual(caught.exception.code, "deadline_exceeded")
            with deadline_scope(Deadline.after(5), replace=True):
                self.assertGreater(timeout_for(5), 4)
        self.assertEqual(timeout_for(5), 5)

    def test_all_handle_closures_share_cleanup_deadline(self):
        lifecycle = Lifecycle(10.)
        first = lifecycle.begin_cleanup()
        self.assertEqual(lifecycle.begin_cleanup(), first)
        earlier = Deadline.after(1.)
        self.assertEqual(lifecycle.begin_cleanup(earlier.expires_at_ns), earlier)
        self.assertEqual(lifecycle.begin_cleanup(first.expires_at_ns), earlier)

    def test_cancellation_blocks_startup_but_allows_cleanup(self):
        lifecycle = Lifecycle(5., Deadline.after(10.))
        with deadline_scope(lifecycle.startup_deadline):
            with deadline_scope(Deadline.after(20.)):
                lifecycle.cancelled.set()
                with self.assertRaises(SystemError) as caught:
                    timeout_for(10.)
                self.assertEqual(caught.exception.code, "lifecycle_cancelled")
                with deadline_scope(lifecycle.begin_cleanup(), replace=True):
                    self.assertGreater(timeout_for(5.), 4.)

    def test_manager_signal_during_startup_cleans_without_publishing_ready(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "system.json").write_text(json.dumps(spec(config={"open_delay_s": 3.})))
            create_credentials(root / "credentials.json")
            with (root / "manager.log").open("w") as log:
                process = subprocess.Popen([sys.executable, "-I", "-B", "-m", "metaos_runtime", "manage",
                    "--spec", str(root / "system.json"), "--root", str(root), "--workspace", str(root / "managed"),
                    "--credentials", str(root / "credentials.json"), "--ready-file", str(root / "ready.json"),
                    "--worker-cleanup-timeout", "8"], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    marker = root / "managed/instances/main/worker-process.json"
                    end = time.monotonic() + 10.
                    while not marker.exists() and time.monotonic() < end and process.poll() is None:
                        time.sleep(.02)
                    self.assertTrue(marker.exists(), (root / "manager.log").read_text())
                    process.terminate()
                    process.wait(12.)
                    self.assertFalse((root / "ready.json").exists())
                    self.assertFalse(alive(json.loads(marker.read_text())["identity"]))
                    self.assertIn("lifecycle_cancelled", (root / "manager.log").read_text())
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(5.)

    def test_slow_worker_cleanup_outlives_old_four_second_limit(self):
        with tempfile.TemporaryDirectory() as root:
            manager = Manager(Path(root), Path(root), worker_cleanup_timeout_s=8.)
            try:
                row = manager.register("main", SystemSpec.model_validate_json(json.dumps(spec(config={"close_delay_s": 5.}))))
                identity = row["identity"]
                started = time.monotonic()
                stopped = manager.stop("main")
                self.assertGreaterEqual(time.monotonic() - started, 5.)
                self.assertEqual(stopped["actual"], "stopped")
                self.assertTrue(stopped["last_stop"]["cleanup_confirmed"])
                self.assertFalse(stopped["last_stop"]["forced"])
                self.assertFalse(alive(identity))
            finally:
                manager.close()

    def test_over_budget_close_stays_faulted_and_worker_is_not_reused(self):
        with tempfile.TemporaryDirectory() as root:
            manager = Manager(Path(root), Path(root), worker_cleanup_timeout_s=1.)
            try:
                row = manager.register("main", SystemSpec.model_validate_json(json.dumps(spec(config={"close_delay_s": 5.}))))
                started = time.monotonic()
                stopped = manager.stop("main")
                self.assertLess(time.monotonic() - started, 4.)
                self.assertEqual(stopped["actual"], "fault")
                self.assertTrue(stopped["last_stop"]["forced"])
                self.assertFalse(stopped["last_stop"]["cleanup_confirmed"])
                self.assertFalse(alive(row["identity"]))
                with self.assertRaises(SystemError):
                    manager.start("main")
            finally:
                manager.close()

    def test_invalid_cleanup_budgets_rejected_before_open(self):
        for value in (True, 0, -1, float("nan"), float("inf"), 3601):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(SystemError):
                    Manager(Path(root), Path(root), worker_cleanup_timeout_s=value)
                self.assertFalse((Path(root) / "catalog.sqlite3").exists())


class NativeCleanupTests(unittest.TestCase):
    def fixture(self, root):
        path = Path(root) / "runtime/components/sim/native-fixture/native-runtime.json"
        path.parent.mkdir(parents=True)
        row = {"name": "metaos-fixture", "owner": "a" * 32, "image": "sha256:" + "b" * 64, "container_id": "c" * 64}
        path.write_text(json.dumps(row))
        details = {"Name": "/metaos-fixture", "Config": {"Labels": {"metaos.owner": row["owner"]}},
            "Image": row["image"], "Id": row["container_id"]}
        return path, details

    def test_remove_reply_loss_queries_absence_without_repeating_removal(self):
        with tempfile.TemporaryDirectory() as root:
            path, details = self.fixture(root)
            calls = []
            def docker(args, **kwargs):
                calls.append(args[1])
                if args[1] == "rm":
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                if len(calls) == 1:
                    return subprocess.CompletedProcess(args, 0, json.dumps([details]), "")
                return subprocess.CompletedProcess(args, 1, "", "No such object: metaos-fixture")
            with patch("metaos_runtime.native.subprocess.run", side_effect=docker):
                results = cleanup_native(root)
            self.assertEqual(calls, ["inspect", "rm", "inspect"])
            self.assertTrue(results[0]["container_absent"])
            self.assertFalse(results[0]["physical_stop_confirmation"])
            self.assertTrue(json.loads(path.read_text())["cleanup"]["container_absent"])

    def test_timeout_without_confirmed_absence_does_not_save_cleanup_success(self):
        with tempfile.TemporaryDirectory() as root:
            path, details = self.fixture(root)
            def docker(args, **kwargs):
                if args[1] == "rm":
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                return subprocess.CompletedProcess(args, 0, json.dumps([details]), "")
            with patch("metaos_runtime.native.subprocess.run", side_effect=docker):
                with self.assertRaises(SystemError) as caught:
                    cleanup_native(root)
            self.assertEqual(caught.exception.code, "native_cleanup_unconfirmed")
            self.assertNotIn("cleanup", json.loads(path.read_text()))

    def test_foreign_container_is_not_removed(self):
        with tempfile.TemporaryDirectory() as root:
            path, details = self.fixture(root)
            details["Config"]["Labels"]["metaos.owner"] = "foreign"
            with patch("metaos_runtime.native.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps([details]), "")) as docker:
                with self.assertRaises(SystemError) as caught:
                    cleanup_native(root)
            self.assertEqual(caught.exception.code, "native_identity_changed")
            self.assertEqual(docker.call_count, 1)
            self.assertNotIn("cleanup", json.loads(path.read_text()))

    def test_expired_budget_does_not_start_cleanup_command(self):
        with tempfile.TemporaryDirectory() as root:
            self.fixture(root)
            with deadline_scope(Deadline(time.monotonic_ns() - 1)), patch("metaos_runtime.native.subprocess.run") as docker:
                with self.assertRaises(SystemError):
                    cleanup_native(root)
                docker.assert_not_called()
