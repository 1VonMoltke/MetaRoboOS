"""Retained native diagnostics must not weaken stopping or expose error messages."""
import io
import json
import os
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from metaos_contracts import SystemError
from metaos_robocasa_device import RoboCasaDevice, Operation
from metaos_contracts.lifecycle import Deadline, deadline_scope, timeout_for


class RecoveryTests(unittest.TestCase):
    def test_operation_thread_inherits_command_deadline(self):
        seen = []
        with patch.object(RoboCasaDevice, "execute", lambda *args: seen.append(timeout_for(3600.))):
            with deadline_scope(Deadline.after(2.)):
                operation = Operation(RoboCasaDevice.__new__(RoboCasaDevice), "fixture", {})
            self.assertTrue(operation.done.wait(1.))
            self.assertIsNone(operation.error)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], 0.)
        self.assertLessEqual(seen[0], 2.)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.device = RoboCasaDevice.__new__(RoboCasaDevice)
        self.device.config = {}
        self.device.workspace = Path(self.temp.name)
        self.device.episode_id = "episode"
        self.device.endpoint = "http://127.0.0.1:1"
        self.device.native_token = "private-token"

    def test_http_error_keeps_selected_cause_without_message_or_token(self):
        error = HTTPError(self.device.endpoint, 500, "private-message", {}, io.BytesIO(json.dumps({
            "error": {"code": "native_error", "message": "private-message", "details": {
                "exception": "TimeoutError", "operation": "reset", "secret": "private-token"}}}).encode()))
        with patch("metaos_robocasa_device.build_opener") as opener:
            opener.return_value.open.side_effect = error
            with self.assertRaises(SystemError) as raised:
                self.device.request("POST", "/v1/episodes")
        self.assertEqual(raised.exception.code, "native_request_rejected")
        text = (self.device.workspace / "native-errors.jsonl").read_text()
        self.assertEqual(json.loads(text)["native_exception"], "TimeoutError")
        self.assertNotIn("private-message", text)
        self.assertNotIn("private-token", text)

    def test_launch_uses_persistent_mount_only_when_configured(self):
        for timeout in (None, 1200):
            with self.subTest(timeout=timeout), tempfile.TemporaryDirectory() as root:
                device = self.device
                device.workspace = Path(root)
                device.config = {"image": "sha256:" + "a" * 64, "gpu_device": 0}
                if timeout is not None:
                    device.config["native_startup_timeout_s"] = timeout
                calls = []
                def docker(*args, **kwargs):
                    calls.append(args)
                    return device.config["image"] if args[0] == "image" else "container-id"
                with patch.object(device, "docker", side_effect=docker), patch.object(device, "request", return_value={}):
                    device.launch()
                args = calls[-1]
                self.assertEqual("/opt/metaos/native_startup.py" in args, timeout is not None)
                self.assertEqual("--mount" in args, timeout is not None)
                self.assertNotIn("--case-dir", args)  # Native benchmark forbids the agent-only flag.
                self.assertIn("--log-driver", args)
                self.assertIn("--pull=never", args)
                self.assertIn("local", args)
                self.assertIn("max-size=10m", args)
                self.assertIn("max-file=2", args)
                if timeout is not None:
                    self.assertIn("METAOS_ROBOCASA_STARTUP_TIMEOUT_S=1200", args)
                    self.assertEqual((device.workspace / "native-diagnostics").stat().st_mode & 0o777, 0o700)

    def test_declared_daemon_overrides_ambient_docker_context_and_tls(self):
        device = self.device
        device.config["docker_host"] = "unix:///fixture/selected.sock"
        with patch.dict(os.environ,{"DOCKER_CONTEXT":"unrelated","DOCKER_HOST":"tcp://unrelated:2375",
                "DOCKER_TLS_VERIFY":"1","DOCKER_CERT_PATH":"/unrelated"}), patch(
                "metaos_robocasa_device.subprocess.run",return_value=subprocess.CompletedProcess([],0,"fixture-id", "")) as run:
            self.assertEqual(device.docker("inspect","fixture"),"fixture-id")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3],["docker","--host","unix:///fixture/selected.sock"])
        self.assertEqual(argv[3:],["inspect","fixture"])
        self.assertFalse(any(k.startswith("DOCKER_") for k in run.call_args.kwargs["env"]))

    def identity(self, **changes):
        device = self.device
        device.container = {"name": "metaos-fixture", "owner": "a" * 32,
            "image": "sha256:" + "b" * 64, "container_id": None}
        return {"Id": "c" * 64, "Name": "/metaos-fixture", "Image": device.container["image"],
            "Config": {"Labels": {"metaos.owner": device.container["owner"]}},
            "State": {"Running": True, "Status": "running"}, **changes}

    def test_timed_out_run_reconciles_same_container_without_replay(self):
        device = self.device
        device.config = {"image": "sha256:" + "b" * 64, "gpu_device": 0}
        calls = []
        def docker(*args, **kwargs):
            calls.append(args)
            if args[0] == "image":return device.config["image"]
            if args[0] == "run":raise SystemError("native_runtime_timeout", "fixture", 503)
            return json.dumps([{"Id": "c" * 64, "Name": "/" + device.container["name"],
                "Image": device.container["image"], "Config": {"Labels": {"metaos.owner": device.container["owner"]}},
                "State": {"Running": True}}])
        with patch.object(device, "docker", side_effect=docker), patch.object(device, "request", return_value={}):
            device.launch()
        self.assertEqual(sum(row[0] == "run" for row in calls), 1)
        self.assertFalse(any(row[0] == "start" for row in calls))
        self.assertEqual(json.loads((device.workspace / "native-runtime.json").read_text())["container_id"], "c" * 64)

    def test_reconcile_waits_for_created_or_late_visible_container(self):
        details = self.identity()
        with patch.object(self.device, "docker", side_effect=["", json.dumps([{**details,
                "State": {"Running": False, "Status": "created"}}]), json.dumps([details])]):
            self.assertEqual(self.device.reconcile_launch(2), details["Id"])

    def test_reconcile_rejects_wrong_owner_name_image_and_recorded_id(self):
        for field in ("owner", "name", "image", "id"):
            with self.subTest(field=field):
                details = self.identity()
                if field == "owner":details["Config"]["Labels"]["metaos.owner"] = "different"
                elif field == "name":details["Name"] = "/unrelated"
                elif field == "image":details["Image"] = "other-image"
                else:self.device.container["container_id"] = "different-id"
                with patch.object(self.device, "docker", return_value=json.dumps([details])):
                    with self.assertRaises(SystemError) as raised:self.device.reconcile_launch(.1)
                self.assertEqual(raised.exception.code, "native_identity_changed")

    def test_reconcile_exited_container_fails_and_missing_is_bounded(self):
        details = self.identity(State={"Running": False, "Status": "exited"})
        with patch.object(self.device, "docker", return_value=json.dumps([details])):
            with self.assertRaises(SystemError) as raised:self.device.reconcile_launch(.1)
            self.assertEqual(raised.exception.code, "native_exited")
        with patch.object(self.device, "docker", return_value=""):
            with self.assertRaises(SystemError) as raised:self.device.reconcile_launch(.01)
            self.assertEqual(raised.exception.code, "native_launch_unconfirmed")

    def test_docker_budgets_and_timeout_error_are_sanitized(self):
        self.device.config = {}
        calls = []
        def run(args, **kw):
            calls.append(kw["timeout"])
            if args[3] == "run":raise subprocess.TimeoutExpired(args + ["private-token"], kw["timeout"])
            return subprocess.CompletedProcess(args, 0, "ok", "")
        with patch("metaos_robocasa_device.subprocess.run", side_effect=run):
            with self.assertRaises(SystemError) as raised:self.device.docker("run", "fixture")
            self.assertEqual(raised.exception.code, "native_runtime_timeout")
            self.device.docker("inspect", "fixture")
            self.device.docker("rm", "fixture")
        self.assertEqual(calls, [90, 15, 60])
        self.assertNotIn("private-token", (self.device.workspace / "native-errors.jsonl").read_text())

    def test_log_timeout_does_not_prevent_owned_removal(self):
        self.identity()
        self.device.config = {}
        with patch.object(self.device, "owned_container", return_value={"Id": "c" * 64}), \
                patch.object(self.device, "docker", return_value="") as docker, \
                patch("metaos_robocasa_device.subprocess.run", side_effect=subprocess.TimeoutExpired("docker logs", 5)):
            self.device.remove_container()
        docker.assert_called_once_with("rm", "--force", "c" * 64)

    def test_remove_timeout_requires_proven_absence(self):
        for absent in (True, False):
            self.identity()
            self.device.config = {}
            with patch.object(self.device, "owned_container", side_effect=[{"Id": "c" * 64}, None if absent else {"Id": "c" * 64}]), \
                    patch.object(self.device, "docker", side_effect=SystemError("native_runtime_timeout", "fixture", 503)), \
                    patch("metaos_robocasa_device.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "log", "")):
                if absent:self.device.remove_container()
                else:
                    with self.assertRaises(SystemError):self.device.remove_container()
