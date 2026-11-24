"""Error survival, resource correlation and offline export security boundaries."""
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from metaos_diagnostics import (CONTEXT_ENV, append_error, current, error, from_exception,
    project_error, scope)
from metaos_harness.attempts import AttemptLedger
from metaos_harness.diagnostics import export_campaign

ROOT = Path(__file__).absolute().parents[1]


class ProjectionTests(unittest.TestCase):
    def test_allowlist_discards_payload_messages_and_malformed_metadata(self):
        value = {"stage": "native.http", "code": "rejected", "message": "Bearer secret", "traceback": "secret",
            "details": {"prompt": "private-prompt"}, "category": [], "retryable": "yes", "http_status": True,
            "native": {"code": "timeout", "exception": "TimeoutError", "operation": "reset", "body": "secret"},
            "correlation": {"command_id": "command", "lease_id": "Bearer secret", "authorization": "secret"}}
        result = project_error(value)
        self.assertEqual(result["native"]["operation"], "reset")
        self.assertEqual(result["correlation"], {"command_id": "command"})
        self.assertFalse(result["retryable"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("http_status", result)

    def test_exception_message_never_enters_diagnostic(self):
        value = from_exception(ValueError("Bearer secret"), stage="preflight")
        self.assertEqual(value["exception"], "ValueError")
        self.assertNotIn("secret", json.dumps(value))
        disk = from_exception(OSError(28, "private-path-and-message"), stage="storage.write")
        self.assertEqual(disk["errno"], 28)
        self.assertNotIn("private", json.dumps(disk))

    def test_context_crosses_explicit_thread_copy_and_scope_restores(self):
        from contextvars import copy_context
        with patch.dict(os.environ, {CONTEXT_ENV: json.dumps({"run_id": "run", "attempt_id": "attempt", "token": "secret"})}):
            with scope(command_id="command", lease_id="lease", control_epoch=2):
                result = []
                thread = threading.Thread(target=copy_context().run, args=(lambda: result.append(current()),))
                thread.start()
                thread.join(2)
                self.assertEqual(result[0]["command_id"], "command")
                self.assertEqual(result[0]["run_id"], "run")
                self.assertNotIn("token", result[0])
            self.assertNotIn("command_id", current())

    def test_journal_failure_and_symlink_never_replace_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            target.write_text("unchanged")
            (root / "linked").symlink_to(target)
            self.assertFalse(append_error(root / "linked", error("open", "failure")))
            self.assertEqual(target.read_text(), "unchanged")
            with patch("metaos_diagnostics.os.fsync", side_effect=OSError("secret")):
                self.assertFalse(append_error(root / "journal", error("open", "failure")))

    def test_composer_propagates_only_four_campaign_identifiers(self):
        local = runpy.run_path(str(ROOT / "scripts/metaos_local.py"))
        context = dict(run_id="run", revision="revision", attempt_id="attempt", case_id="case")
        with patch.dict(os.environ, {CONTEXT_ENV: json.dumps(context), "OPENAI_API_KEY": "secret"}):
            env = local["environment"]()
            self.assertEqual(json.loads(env[CONTEXT_ENV]), context)
            self.assertNotIn("OPENAI_API_KEY", env)
            os.environ[CONTEXT_ENV] = json.dumps({**context, "token": "secret"})
            with self.assertRaisesRegex(ValueError, "context"):
                local["environment"]()


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "campaign"
        self.output = Path(self.tmp.name) / "diagnostic.json"
        self.ledger = AttemptLedger(self.root, {"private_input": "do-not-export"}, [{"instruction": "private-prompt"}])
        self.addCleanup(self.ledger.close)

    def running(self):
        attempt = self.ledger.new_attempt(self.ledger.cases()[0]["case_id"])
        for phase in ("waiting", "starting", "running"):
            self.ledger.transition(attempt["id"], phase)
        directory = Path(attempt["run_dir"])
        directory.mkdir(parents=True)
        return attempt, directory

    def export(self):
        self.ledger.close()
        return export_campaign(self.root, self.output)

    def test_export_validates_ledger_and_omits_private_inputs_raw_files_and_paths(self):
        attempt, directory = self.running()
        evidence = directory / "error.json"
        evidence.write_text(json.dumps({"private_raw_log": "Bearer secret"}))
        diag = error("native.http", "rejected", native={"operation": "reset", "exception": "TimeoutError"},
            context={"command_id": "command", "lease_id": "lease", "resource_id": "environments/fixture", "control_epoch": 2})
        self.ledger.record_error(attempt["id"], stage="native.http", code="rejected", diagnostic=diag, evidence_path=evidence)
        self.ledger.record_error(attempt["id"], stage="stop", code="stop_unconfirmed", cleanup=True)
        self.ledger.record_resources(attempt["id"], [{"kind": "command", "command_id": "command", "lease_id": "lease",
            "resource_id": "environments/fixture", "control_epoch": 2}])
        self.ledger.summary(status="blocked")
        (self.root / "summary.json").write_text('{"forged":true}')
        self.ledger.close()  # checkpoint WAL before testing read-only export
        before = (self.root / "attempts.sqlite3").read_bytes()
        result = self.export()
        report = json.loads(self.output.read_text())
        self.assertFalse(result["providers_opened"])
        self.assertFalse(result["resource_actions"])
        self.assertEqual(report["attempts"][0]["first_error"]["correlation"]["attempt_id"], attempt["id"])
        self.assertEqual(report["attempts"][0]["first_error"]["native"]["operation"], "reset")
        self.assertEqual(report["attempts"][0]["cleanup_errors"][0]["code"], "stop_unconfirmed")
        self.assertEqual((self.root / "attempts.sqlite3").read_bytes(), before)
        text = self.output.read_text()
        for forbidden in ("secret", "private-prompt", "do-not-export", str(self.root), "forged"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_live_campaign_lock_is_refused_without_creating_output(self):
        with self.assertRaisesRegex(RuntimeError, "active"):
            export_campaign(self.root, self.output)
        self.assertFalse(self.output.exists())

    def test_first_error_stays_immutable_and_later_evidence_is_still_verified(self):
        attempt, directory = self.running()
        first, second = directory / "first.json", directory / "second.json"
        first.write_text('{}')
        second.write_text('{}')
        self.ledger.record_error(attempt["id"], stage="reset", code="timeout", evidence_path=first)
        self.ledger.record_error(attempt["id"], stage="stop", code="other", evidence_path=second)
        self.assertEqual(self.ledger.get(attempt["id"])["first_error"]["code"], "timeout")
        second.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, "Error evidence changed"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_other_attempt_diagnostic_and_classification_mismatch_are_rejected(self):
        attempt, _ = self.running()
        for diagnostic in (error("reset", "timeout", context={"attempt_id": "other"}),
                           error("reset", "timeout", retryable=True)):
            with self.assertRaises(ValueError):
                self.ledger.record_error(attempt["id"], stage="reset", code="timeout", diagnostic=diagnostic)

    def test_preflight_history_is_retained_without_allocating_an_attempt(self):
        self.ledger.record_preflight_error(from_exception(ValueError("secret"), stage="preflight", code="missing"))
        self.ledger.record_preflight_error(error("preflight", "unreachable"))
        self.assertEqual(self.ledger.attempts(), [])
        self.export()
        report = json.loads(self.output.read_text())
        self.assertEqual([e["code"] for e in report["preflight_errors"]], ["missing", "unreachable"])
        self.assertNotIn("secret", self.output.read_text())

    def test_tampered_preflight_history_is_rejected(self):
        self.ledger.record_preflight_error(error("preflight", "missing"))
        self.ledger.db.execute("UPDATE metadata SET value=replace(value,'missing','changed') WHERE key LIKE 'preflight_error:%'")
        with self.assertRaisesRegex(ValueError, "Preflight"):
            self.export()
        with self.assertRaisesRegex(ValueError, "Preflight"):
            AttemptLedger(self.root, {"private_input": "do-not-export"}, [{"instruction": "private-prompt"}], resume=True)

    def test_export_rejects_tampering_linked_inputs_and_overwrite(self):
        attempt, directory = self.running()
        self.ledger.record_error(attempt["id"], stage="reset", code="timeout")
        self.ledger.db.execute("UPDATE attempts SET phase='finished'")
        with self.assertRaisesRegex(ValueError, "transactional"):
            self.export()
        self.assertFalse(self.output.exists())

    def test_export_cli_requires_no_bundle_or_executor_import(self):
        self.ledger.record_preflight_error(error("preflight", "missing"))
        self.ledger.close()
        command = [sys.executable, "-I", "-B", "-m", "metaos_harness.campaign_cli", "diagnose",
            "--campaign", str(self.root), "--output", str(self.output)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["providers_opened"])
        again = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(again.returncode, 0)

    def test_linked_database_and_output_inside_campaign_are_rejected(self):
        self.ledger.close()
        database = self.root / "attempts.sqlite3"
        outside = self.root.parent / "outside.sqlite3"
        database.rename(outside)
        database.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "linked"):
            export_campaign(self.root, self.output)
        with self.assertRaisesRegex(ValueError, "external"):
            export_campaign(self.root, self.root / "diagnostic.json")
        self.assertFalse(self.output.exists())


class RuntimeEvidenceTests(unittest.TestCase):
    def test_failed_first_error_write_still_attempts_physical_stop(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from metaos_contracts import SystemError
        from metaos_runtime.gateway import Active, Gateway
        with tempfile.TemporaryDirectory() as tmp:
            gateway = Gateway({}, Path(tmp))
            try:
                device = Mock()
                device.stop.return_value = {"stopped": False}
                slot = SimpleNamespace(device=device, descriptor=SimpleNamespace(resource_id="fixture"), fault=False)
                active = Active(None, "owner", {"command_id": "command", "owner": "owner", "status": "executing",
                    "resource_id": "fixture"}, "digest")
                publish = gateway._publish
                def failed_write(active, status=None, *args, **kwargs):
                    if status == "executing":
                        raise OSError("private-disk-message")
                    return publish(active, status, *args, **kwargs)
                with patch.object(gateway, "_publish", side_effect=failed_write):
                    gateway._stop(slot, active, "device_execution_failed", execution_error=SystemError("native_failed", "private", 503))
                device.stop.assert_called_once()
                detail = active.record["result"]
                self.assertEqual(detail["execution_error"]["code"], "native_failed")
                self.assertEqual(detail["persistence_error"]["stage"], "diagnostic.persist")
                self.assertEqual(active.record["status"], "outcome_unknown")
                self.assertNotIn("private", json.dumps(active.record))
            finally:
                gateway.close()

    def test_native_http_cause_survives_gateway_stop_failure_and_restart(self):
        from metaos_contracts import CommandRequest, LeaseRequest, SystemError
        from metaos_runtime.gateway import Gateway
        from metaos_mock_arm import MockArm
        from metaos_robocasa_device import RoboCasaDevice
        from metaos_runtime.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device = object.__new__(RoboCasaDevice)
            device.workspace, device.config, device.episode_id = root, {}, "episode"
            device.endpoint, device.native_token = "http://127.0.0.1:1", "private-token"
            arm = MockArm({"stop_unconfirmed": True})
            payload = {"error": {"code": "initialization_timeout", "message": "private-message",
                "details": {"operation": "reset", "exception": "TimeoutError", "token": "private-token"}}}
            http = HTTPError(device.endpoint, 500, "private-message", {}, io.BytesIO(json.dumps(payload).encode()))
            arm.start = lambda *_: device.request("POST", "/v1/episodes")
            with patch.dict(os.environ, {CONTEXT_ENV: json.dumps({"run_id": "run", "attempt_id": "attempt"})}):
                gateway = Gateway({"robots/mock-arm": arm}, root)
                try:
                    grant = gateway.acquire("operator", LeaseRequest(resource_id="robots/mock-arm", ttl_s=5.))
                    request = CommandRequest(resource_id="robots/mock-arm", lease_id=grant["lease_id"],
                        control_epoch=grant["control_epoch"], command_id="command", capability="manipulation.move_joint/v1",
                        clock_id=gateway.clock_id, not_after_ns=time.monotonic_ns()+int(4e9), state_sequence=0,
                        units=("rad", "rad"), frame_id="mock_joint", arguments={"positions": [0., 0.], "duration_s": .1})
                    with patch("metaos_robocasa_device.build_opener") as opener:
                        opener.return_value.open.side_effect = http
                        gateway.submit("operator", request)
                        gateway.workers[-1].join(3)
                    result = gateway.get("operator", "command")
                    cause = result["result"]["execution_error"]
                    self.assertEqual(cause["native"]["code"], "initialization_timeout")
                    self.assertEqual(cause["correlation"]["command_id"], "command")
                    self.assertEqual(cause["correlation"]["attempt_id"], "attempt")
                    self.assertEqual(result["status"], "outcome_unknown")
                    self.assertEqual(result["result"]["stop_error"]["stage"], "device.stop")
                    self.assertNotIn("private-token", json.dumps(result))
                    self.assertNotIn("private-message", json.dumps(result))
                finally:
                    gateway.close()
            store = Store(root)
            try:
                self.assertEqual(store.lookup("command")[2]["result"]["execution_error"], cause)
            finally:
                store.close()

    def test_process_death_during_stop_keeps_durable_first_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = r'''
import os,sys,time
from pathlib import Path
from metaos_contracts import CommandRequest,LeaseRequest,SystemError
from metaos_diagnostics import error
from metaos_mock_arm import MockArm
from metaos_runtime.gateway import Gateway
arm=MockArm({})
def fail(*_):raise SystemError('native_failed','private-message',503,diagnostic=error('native.reset','startup_timeout'))
arm.start=fail
arm.stop=lambda *_:os._exit(77)
g=Gateway({'robots/mock-arm':arm},Path(sys.argv[1]))
lease=g.acquire('owner',LeaseRequest(resource_id='robots/mock-arm',ttl_s=5.))
g.submit('owner',CommandRequest(resource_id='robots/mock-arm',lease_id=lease['lease_id'],control_epoch=lease['control_epoch'],
 command_id='command',capability='manipulation.move_joint/v1',clock_id=g.clock_id,not_after_ns=time.monotonic_ns()+int(4e9),
 state_sequence=0,units=('rad','rad'),frame_id='mock_joint',arguments={'positions':[0.,0.],'duration_s':.1}))
time.sleep(5)
'''
            child = subprocess.run([sys.executable, "-I", "-B", "-c", script, tmp], capture_output=True, text=True, timeout=10)
            self.assertEqual(child.returncode, 77, child.stderr)
            db = sqlite3.connect(str(Path(tmp) / "state.sqlite3"))
            try:
                row = json.loads(db.execute("SELECT record FROM commands").fetchone()[0])
                self.assertEqual(row["result"]["execution_error"]["code"], "startup_timeout")
                self.assertEqual(row["result"]["execution_error"]["correlation"]["command_id"], "command")
                self.assertNotIn("private-message", json.dumps(row))
            finally:
                db.close()

    def test_os_cleanup_failure_does_not_replace_original_execution_error(self):
        from metaos_contracts import SystemSpec
        from metaos_mock_arm import MockArm
        from metaos_runtime.composition import open_system, resolve
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = SystemSpec.model_validate({"schema_version": 1, "components": {"arm": {
                "component": "embodiment.mock_arm", "config": {}}}, "exports": ("arm",)})
            resolved = resolve(spec, root)
            with patch.object(MockArm, "close", side_effect=RuntimeError("cleanup-secret")):
                with self.assertRaisesRegex(ValueError, "original"):
                    with open_system(resolved, root / "runtime"):
                        raise ValueError("original")
            rows = [json.loads(line) for line in (root / "runtime/diagnostics.jsonl").read_text().splitlines()]
            self.assertEqual([r["event"] for r in rows], ["execution_error", "cleanup_error"])
            self.assertEqual(rows[0]["error"]["exception"], "ValueError")
            self.assertNotIn("cleanup-secret", json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
