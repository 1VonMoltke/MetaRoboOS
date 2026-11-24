"""Durable intent, independent scores/cleanup and no execution during recovery."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from metaos_harness.attempts import AttemptLedger


class AttemptLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "campaign"
        self.manifest = {"executor": "fixture", "policy": {"tool_retries": 1, "timeout_s": 30}}
        self.cases = [{"task_id": "A", "seed": 1}, {"task_id": "B", "seed": 2}]
        self.ledger = AttemptLedger(self.root, self.manifest, self.cases)
        self.addCleanup(lambda: self.ledger.close())

    def resume(self):
        self.ledger.close()
        self.ledger = AttemptLedger(self.root, self.manifest, self.cases, resume=True)
        return self.ledger

    def running(self, index=0):
        attempt = self.ledger.new_attempt(self.ledger.cases()[index]["case_id"])
        for phase in ("waiting", "starting", "running"):
            attempt = self.ledger.transition(attempt["id"], phase)
        return attempt

    def evidence(self, attempt, name="score.json", **values):
        root = Path(attempt["run_dir"])
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        path.write_text(json.dumps({"fixture": True, **values}))
        return path

    def clean(self, attempt):
        path = self.evidence(attempt, "cleanup.json", owned_resources_absent=True)
        return self.ledger.record_cleanup(attempt["id"], confirmed=True, evidence_path=path)

    def test_native_score_survives_cleanup_failure_and_blocks_the_next_case(self):
        attempt = self.running()
        path = self.evidence(attempt, success=False)
        self.ledger.record_score(attempt["id"], success=False, evidence_path=path)
        summary = self.ledger.summary()
        self.assertEqual((summary["scored"], summary["task_failure"]), (1, 1))
        self.assertEqual(summary["cleanup_unconfirmed"], [attempt["id"]])
        self.ledger.transition(attempt["id"], "cleanup_pending")
        self.ledger.record_cleanup(attempt["id"], confirmed=False)
        with self.assertRaises(RuntimeError):
            self.ledger.new_attempt(self.ledger.cases()[1]["case_id"])
        with self.assertRaises(ValueError):
            self.ledger.transition(attempt["id"], "finished")
        self.resume()
        self.assertIs(self.ledger.get(attempt["id"])["score"]["success"], False)
        self.clean(attempt)
        self.ledger.transition(attempt["id"], "finished")
        next_attempt = self.ledger.new_attempt(self.ledger.cases()[1]["case_id"])
        self.assertEqual(next_attempt["phase"], "planned")
        self.assertEqual(self.ledger.summary()["scored"], 1)

    def test_clean_infrastructure_failure_can_retry_without_changing_policy(self):
        attempt = self.running()
        self.ledger.record_error(attempt["id"], stage="reset", code="connection_lost", exception="TimeoutError")
        self.ledger.record_error(attempt["id"], stage="teardown", code="stop_unconfirmed", cleanup=True)
        self.ledger.record_error(attempt["id"], stage="later", code="secondary_error")
        self.ledger.transition(attempt["id"], "cleanup_pending")
        self.clean(attempt)
        self.ledger.transition(attempt["id"], "finished")
        retry = self.ledger.new_attempt(attempt["case_id"])
        self.assertEqual(retry["ordinal"], 2)
        self.assertEqual(retry["revision"], attempt["revision"])
        previous = self.ledger.get(attempt["id"])
        self.assertEqual(previous["first_error"]["code"], "connection_lost")
        self.assertEqual(previous["cleanup_errors"][0]["code"], "stop_unconfirmed")
        self.ledger.verify_events()

    def test_scored_case_cannot_be_retried_for_a_better_result(self):
        attempt = self.running()
        path = self.evidence(attempt, success=False)
        self.ledger.record_score(attempt["id"], success=False, evidence_path=path)
        self.ledger.transition(attempt["id"], "cleanup_pending")
        self.clean(attempt)
        self.ledger.transition(attempt["id"], "finished")
        with self.assertRaisesRegex(ValueError, "accepted score"):
            self.ledger.new_attempt(attempt["case_id"])

    def test_transaction_rollback_keeps_phase_and_event_together(self):
        attempt = self.ledger.new_attempt(self.ledger.cases()[0]["case_id"])
        with patch.object(self.ledger, "_event", side_effect=OSError("fixture disk failure")):
            with self.assertRaises(OSError):
                self.ledger.transition(attempt["id"], "waiting")
        self.resume()
        self.assertEqual(self.ledger.get(attempt["id"])["phase"], "planned")
        self.ledger.verify_events()

    def test_process_crash_mid_transition_recovers_the_last_committed_state(self):
        attempt = self.ledger.new_attempt(self.ledger.cases()[0]["case_id"])
        self.ledger.close()
        code = '''import json,os,sys
from metaos_harness.attempts import AttemptLedger
ledger=AttemptLedger(sys.argv[1],json.loads(sys.argv[2]),json.loads(sys.argv[3]),resume=True)
ledger._event=lambda *args,**kwargs:os._exit(17)
ledger.transition(sys.argv[4],"waiting")
'''
        child = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(self.root),
            json.dumps(self.manifest), json.dumps(self.cases), attempt["id"]], capture_output=True, text=True, timeout=10.)
        self.assertEqual(child.returncode, 17, child.stderr)
        self.resume()
        self.assertEqual(self.ledger.get(attempt["id"])["phase"], "planned")
        self.ledger.verify_events()

    def test_recovery_observes_existing_attempt_identity_without_allocating_another(self):
        attempt = self.running()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        fields = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()
        resource = {"kind": "process", "role": "fixture", "identity": {
            "pid": os.getpid(), "start_ticks": fields[19], "boot_id": boot}}
        self.ledger.record_resources(attempt["id"], [resource])
        self.resume()
        recovered = self.ledger.attempts()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["id"], attempt["id"])
        self.assertEqual(recovered[0]["phase"], "running")
        self.assertEqual(recovered[0]["resources"], [resource])
        self.assertFalse(Path(attempt["run_dir"]).exists())

    def test_changed_policy_and_selection_are_rejected_on_resume(self):
        self.ledger.close()
        for manifest, cases in [({**self.manifest, "changed": True}, self.cases), (self.manifest, self.cases[::-1])]:
            with self.subTest(manifest=manifest, cases=cases), self.assertRaises(ValueError):
                AttemptLedger(self.root, manifest, cases, resume=True)
        self.resume()

    def test_input_mutation_cannot_change_frozen_manifest(self):
        self.manifest["policy"]["tool_retries"] = 999
        self.assertEqual(self.ledger.descriptor()["manifest"]["policy"]["tool_retries"], 1)

    def test_second_owner_is_excluded(self):
        with self.assertRaisesRegex(RuntimeError, "active"):
            AttemptLedger(self.root, self.manifest, self.cases, resume=True)

    def test_launcher_inherits_lock_after_scheduler_close(self):
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import sys;sys.stdin.read()"],
            stdin=subprocess.PIPE, pass_fds=(self.ledger.lock_fd,))
        try:
            self.ledger.close()
            with self.assertRaisesRegex(RuntimeError, "active"):
                AttemptLedger(self.root, self.manifest, self.cases, resume=True)
        finally:
            child.stdin.close()
            child.wait(5.)
        self.resume()

    def test_copied_workspace_cannot_write_as_the_original_run(self):
        original = (self.root / "campaign.json").read_bytes()
        self.ledger.close()
        copied = Path(self.temporary.name) / "copied"
        shutil.copytree(self.root, copied)
        with self.assertRaisesRegex(ValueError, "workspace"):
            AttemptLedger(copied, self.manifest, self.cases, resume=True)
        self.assertEqual((self.root / "campaign.json").read_bytes(), original)
        self.assertFalse((self.root / "summary.json").exists())

    def test_score_cannot_be_rewritten_or_borrowed_from_another_attempt(self):
        attempt = self.running()
        path = self.evidence(attempt, success=False)
        self.ledger.record_score(attempt["id"], success=False, evidence_path=path)
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.ledger.record_score(attempt["id"], success=True, evidence_path=path)
        outside = self.root / "unrelated.json"
        outside.write_text('{}')
        with self.assertRaisesRegex(ValueError, "own attempt"):
            self.ledger.record_score(attempt["id"], success=False, evidence_path=outside)

    def test_retained_evidence_change_is_detected_on_resume(self):
        attempt = self.running()
        path = self.evidence(attempt, success=False)
        self.ledger.record_score(attempt["id"], success=False, evidence_path=path)
        path.write_text('{"changed":true}')
        self.ledger.close()
        with self.assertRaisesRegex(ValueError, "score evidence changed"):
            AttemptLedger(self.root, self.manifest, self.cases, resume=True)

    def test_database_projection_tampering_is_detected(self):
        attempt = self.running()
        self.ledger.db.execute("UPDATE attempts SET phase='finished' WHERE id=?", (attempt["id"],))
        self.ledger.close()
        with self.assertRaisesRegex(ValueError, "transactional events"):
            AttemptLedger(self.root, self.manifest, self.cases, resume=True)

    def test_event_tampering_is_detected(self):
        self.running()
        self.ledger.db.execute("UPDATE events SET sha256='changed' WHERE sequence=0")
        with self.assertRaisesRegex(ValueError, "chain"):
            self.resume()

    def test_cleanup_confirmation_requires_retained_evidence(self):
        attempt = self.running()
        self.ledger.record_error(attempt["id"], stage="reset", code="timeout")
        self.ledger.transition(attempt["id"], "cleanup_pending")
        with self.assertRaisesRegex(ValueError, "retained evidence"):
            self.ledger.record_cleanup(attempt["id"], confirmed=True)
        self.assertEqual(self.ledger.get(attempt["id"])["cleanup"], "unknown")

    def test_credentials_and_raw_error_messages_cannot_enter_resource_evidence(self):
        attempt = self.running()
        with self.assertRaises(ValueError):
            self.ledger.record_resources(attempt["id"], [{"kind": "container", "token": "private-secret"}])
        with self.assertRaises(ValueError):
            self.ledger.record_error(attempt["id"], stage="reset", code="Bearer private-secret")
        self.assertNotIn("private-secret", json.dumps(self.ledger.get(attempt["id"])))

    def test_retry_eligibility_must_be_explicitly_classified_as_execution_infra(self):
        attempt = self.running()
        for extra in ({"category": "agent", "retryable": True}, {"cleanup": True, "retryable": True},
                      {"category": "unknown"}, {"retryable": 1}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.ledger.record_error(attempt["id"], stage="reset", code="failure", **extra)
        self.ledger.record_error(attempt["id"], stage="reset", code="failure", retryable=True)
        self.resume()
        self.assertIs(self.ledger.get(attempt["id"])["first_error"]["retryable"], True)

    def test_new_campaign_never_overwrites_existing_state(self):
        original = (self.root / "campaign.json").read_bytes()
        with self.assertRaises(FileExistsError):
            AttemptLedger(self.root, self.manifest, self.cases)
        self.assertEqual((self.root / "campaign.json").read_bytes(), original)
