"""Campaign behavior at crash, retry, score and resource ownership boundaries."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from metaos_harness.attempts import AttemptLedger
from metaos_harness.campaign import (AttemptObservation, Campaign, CleanupEvidence,
    ExecutionError, ScoreEvidence, campaign)
from metaos_harness.graph import Host, Provider, Descriptor, Registry, resolve


class Executor:
    """CPU evidence fixture; does not claim a simulator or real model score."""
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or ["success"])
        self.executed = []
        self.reconciled = []
        self.preflights = 0
        self.fail_preflight = False
        self.recovered_cleanup = False
        self.changed = False
        self.tasks = [{"task_id": name, "seed": 1} for name in ("A", "B", "C")]

    def identity(self):
        return {"fixture": True, "implementation": "1", "changed": self.changed}

    def cases(self):
        return self.tasks

    def preflight(self, output):
        self.preflights += 1
        if self.fail_preflight:
            raise ValueError("Bearer fixture-secret")

    def observe(self, context, outcome):
        root = context.directory
        root.mkdir(parents=True, exist_ok=True)
        cleanup = root / "cleanup.json"
        cleanup.write_text(json.dumps({"fixture": True, "attempt_id": context.attempt_id, "closed": True}))
        if outcome in {"probe_abort", "probe_abort_blocked"}:
            evidence = root / "probe.json"
            evidence.write_text(json.dumps({"reason": "probe_abort"}))
            return AttemptObservation(cleanup=CleanupEvidence(outcome == "probe_abort", cleanup),
                error=ExecutionError("rollout_probe", "probe_abort", category="cancelled", evidence_path=evidence))
        if outcome in {"infra", "agent", "implementation", "verification"}:
            category = "infrastructure" if outcome == "infra" else outcome
            return AttemptObservation(cleanup=CleanupEvidence(True, cleanup), error=ExecutionError(
                "reset", "fixture_failure", category=category, retryable=outcome == "infra"))
        score = root / "score.json"
        if not score.exists():
            score.write_text(json.dumps({"fixture": True, "task": context.task, "success": outcome != "failure"}))
        return AttemptObservation(score=ScoreEvidence(json.loads(score.read_text())["success"], score),
            cleanup=CleanupEvidence(outcome != "blocked" or self.recovered_cleanup, cleanup))

    def execute(self, context, *, lock_fd, started):
        os.fstat(lock_fd)
        self.executed.append(context)
        fields = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()
        started([{"kind": "process", "role": "fixture", "identity": {"pid": os.getpid(),
            "start_ticks": fields[19], "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}}])
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome == "exception":
            raise RuntimeError("Bearer fixture-secret")
        if outcome == "cancel":
            raise KeyboardInterrupt
        return self.observe(context, outcome)

    def reconcile(self, context):
        self.reconciled.append(context)
        if context.directory.is_dir() and (context.directory / "score.json").exists():
            return self.observe(context, "blocked")
        return AttemptObservation(cleanup=CleanupEvidence(False), cleanup_errors=(
            ExecutionError("inspect", "identity_unknown", category="verification"),))


class CampaignTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name) / "run"
        self.executor = Executor()
        self.config = {"count": 2}

    def runner(self, **runtime):
        return Campaign(self.config, {"executor": self.executor}, {
            "fingerprint": "f" * 64, "run_dir": str(self.output), **runtime})

    def open_ledger(self):
        runner = self.runner()
        manifest = runner.manifest()
        return AttemptLedger(self.output, manifest, runner.plan()["cases"])

    def seed(self, phase):
        with self.open_ledger() as ledger:
            row = ledger.new_attempt(ledger.cases()[0]["case_id"])
            for next_phase in ("waiting", "starting", "running"):
                if row["phase"] == phase:
                    break
                row = ledger.transition(row["id"], next_phase)
            return row

    def test_probe_abort_is_unscored_and_advances_only_after_cleanup(self):
        self.executor.outcomes = ["probe_abort", "success"]
        result = self.runner().run()
        self.assertEqual((result["status"], result["scored"], result["probe_aborted"]), ("completed", 1, 1))
        self.assertEqual(result["task_failure"], 0)
        self.assertEqual(len(self.executor.executed), 2)
        self.assertEqual(self.runner().run(resume=True)["probe_aborted"], 1)
        self.assertEqual(len(self.executor.executed), 2)

    def test_unconfirmed_probe_stop_blocks_campaign(self):
        self.executor.outcomes = ["probe_abort_blocked", "success"]
        result = self.runner().run()
        self.assertEqual((result["status"], result["scored"], result["probe_aborted"]), ("blocked", 0, 0))
        self.assertEqual(len(self.executor.executed), 1)

    def test_native_failures_are_scored_and_never_retried(self):
        self.config["infra_retries"] = 3
        self.executor.outcomes = ["failure", "success"]
        report = self.runner().run()
        self.assertEqual((report["status"], report["scored"], report["success"], report["task_failure"]),
                         ("completed", 2, 1, 1))
        self.assertEqual(len(report["attempts"]), 2)
        self.assertTrue(all(a["phase"] == "finished" for a in report["attempts"]))
        # The real phase sequence includes scored before the cleanup barrier.
        import sqlite3
        with sqlite3.connect(self.output / "attempts.sqlite3") as db:
            events = [json.loads(r[0]) for r in db.execute("SELECT record FROM events")]
        self.assertTrue(any(e["event"] == "scored" and e["phase"] == "scored" for e in events))

    def test_cleanup_blocks_new_execution_without_discarding_score(self):
        self.executor.outcomes = ["blocked", "success"]
        report = self.runner().run()
        self.assertEqual((report["status"], report["scored"]), ("blocked", 1))
        self.assertEqual(len(self.executor.executed), 1)
        score = report["attempts"][0]["score"]
        repeated = self.runner().run(resume=True)
        self.assertEqual(repeated["status"], "blocked")
        self.assertEqual(len(self.executor.executed), 1)
        self.executor.recovered_cleanup = True
        recovered = self.runner().run(resume=True)
        self.assertEqual((recovered["status"], len(self.executor.executed)), ("completed", 2))
        self.assertEqual(recovered["attempts"][0]["score"], score)

    def test_clean_classified_infra_retries_have_distinct_identity(self):
        self.config["infra_retries"] = 1
        self.executor.outcomes = ["infra", "success"]
        report = self.runner().run()
        self.assertEqual((report["status"], report["scored"], report["unscored_attempts"]), ("completed", 2, 1))
        first, second = report["attempts"][:2]
        self.assertEqual((first["case_id"], second["ordinal"]), (second["case_id"], 2))
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["revision"], second["revision"])

    def test_retry_budget_is_not_reset_by_resume(self):
        self.config["infra_retries"] = 1
        self.executor.outcomes = ["infra"]
        report = self.runner().run()
        self.assertEqual((report["status"], len(report["attempts"])), ("failed", 2))
        self.executor.outcomes = ["success"]
        resumed = self.runner().run(resume=True)
        self.assertEqual((resumed["status"], len(self.executor.executed)), ("failed", 2))

    def test_non_infra_errors_are_not_retried(self):
        self.config["infra_retries"] = 5
        for category in ("agent", "implementation", "verification"):
            with self.subTest(category=category):
                self.output = self.output.parent / category
                self.executor = Executor([category])
                report = self.runner().run()
                self.assertEqual((report["status"], len(report["attempts"])), ("failed", 1))

    def test_exception_reconciliation_preserves_first_error_and_blocks(self):
        self.executor.outcomes = ["exception"]
        report = self.runner().run()
        self.assertEqual(report["status"], "blocked")
        attempt = report["attempts"][0]
        self.assertEqual(attempt["first_error"]["category"], "implementation")
        self.assertEqual(attempt["first_error"]["exception"], "RuntimeError")
        self.assertEqual(attempt["cleanup_errors"][0]["code"], "identity_unknown")
        self.assertNotIn("fixture-secret", json.dumps(report))

    def test_cancellation_reconciles_without_automatic_restart(self):
        self.executor.outcomes = ["cancel"]
        report = self.runner().run()
        self.assertEqual(report["status"], "cancelled")
        self.assertEqual(len(self.executor.reconciled), 1)
        self.assertEqual(report["attempts"][0]["first_error"]["category"], "cancelled")
        self.assertEqual(self.runner().run(resume=True)["status"], "blocked")
        self.assertEqual(len(self.executor.executed), 1)

    def test_starting_with_unknown_launch_is_observed_never_reexecuted(self):
        attempt = self.seed("starting")
        report = self.runner().run(resume=True)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(self.executor.executed), 0)
        self.assertEqual(self.executor.reconciled[0].attempt_id, attempt["id"])

    def test_unlaunched_durable_intent_can_continue_with_same_identity(self):
        for phase in ("planned", "waiting"):
            with self.subTest(phase=phase):
                self.output = self.output.parent / phase
                self.executor = Executor()
                attempt = self.seed(phase)
                report = self.runner().run(resume=True)
                self.assertEqual(report["status"], "completed")
                self.assertEqual(report["attempts"][0]["id"], attempt["id"])
                self.assertEqual(len(self.executor.reconciled), 0)

    def test_recover_score_before_model_preflight(self):
        self.config["count"] = 1
        attempt = self.seed("running")
        context = type("Context", (), {"directory": Path(attempt["run_dir"]), "attempt_id": attempt["id"],
            "task": self.executor.tasks[0]})()
        self.executor.observe(context, "success")
        self.executor.recovered_cleanup = True
        self.executor.fail_preflight = True
        report = self.runner().run(resume=True)
        self.assertEqual((report["status"], report["scored"]), ("completed", 1))
        self.assertEqual(self.executor.preflights, 0)

    def test_preflight_failure_does_not_allocate_or_launch(self):
        self.executor.fail_preflight = True
        report = self.runner().run()
        self.assertEqual((report["status"], report["attempts"]), ("preflight_failed", []))
        self.assertNotIn("fixture-secret", (self.output / "summary.json").read_text())
        self.executor.fail_preflight = False
        self.assertEqual(self.runner().run(resume=True)["status"], "completed")

    def test_plan_is_deterministic_and_does_not_create_output(self):
        self.config.update(count=2, selection="random", selection_seed=123)
        runner = self.runner()
        self.assertEqual(runner.plan(), self.runner().plan())
        self.assertEqual(len(runner.plan()["cases"]), 2)
        self.assertFalse(self.output.exists())
        self.assertEqual((self.executor.preflights, self.executor.executed), (0, []))

    def test_invalid_catalog_or_count_is_rejected(self):
        self.config["count"] = 4
        with self.assertRaisesRegex(ValueError, "exceeds"):
            self.runner().plan()
        self.executor.tasks *= 2
        with self.assertRaisesRegex(ValueError, "unique"):
            self.runner()

    def test_changed_policy_and_lock_cannot_resume_old_work(self):
        self.executor.fail_preflight = True
        self.runner().run()
        for change in ({"fingerprint": "a" * 64}, {}):
            with self.subTest(change=change):
                if not change:
                    self.config["infra_retries"] = 1
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    self.runner(**change).run(resume=True)
        self.assertEqual(self.executor.executed, [])

    def test_input_changes_after_open_are_rejected_before_launch(self):
        runner = self.runner()
        self.executor.changed = True
        with self.assertRaisesRegex(ValueError, "inputs"):
            runner.run()
        self.assertFalse(self.output.exists())

    def test_existing_campaign_is_never_overwritten(self):
        self.runner().run()
        original = (self.output / "campaign.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.runner().run()
        self.assertEqual((self.output / "campaign.json").read_bytes(), original)

    def test_runtime_requires_verified_fingerprint_and_output(self):
        for runtime in ({"fingerprint": "unverified"}, {"run_dir": None}):
            with self.subTest(runtime=runtime), self.assertRaises(ValueError):
                self.runner(**runtime).run()

    def test_new_contract_is_bound_through_harness_host(self):
        provider = Provider(Descriptor("executor.fixture", "0.1.0", "metaos.campaign.executor/v1"),
                            lambda *_: self.executor)
        registry = Registry({"campaign.transactional": campaign(), "executor.fixture": provider})
        spec = {"api": "metaos.harness-spec/v1", "entrypoint": "campaign", "components": {
            "executor": {"component": "executor.fixture"}, "campaign": {"component": "campaign.transactional",
                "bindings": {"executor": "executor"}, "config": {"count": 1}}}}
        resolved = resolve(spec, registry)
        self.assertFalse(self.output.exists())
        with Host(resolved, {"run_dir": str(self.output), "fingerprint": "f" * 64}) as runner:
            self.assertEqual(runner.run()["status"], "completed")
        provider.factory = lambda *_: object()
        with self.assertRaisesRegex(TypeError, "Protocol"):
            with Host(resolved):
                pass

    def test_launch_intent_is_durable_before_executor_or_resource_creation(self):
        import sqlite3
        execute = self.executor.execute
        def checked(context, *, lock_fd, started):
            self.assertFalse(context.directory.exists())
            with sqlite3.connect(self.output / "attempts.sqlite3") as db:
                phase = db.execute("SELECT phase FROM attempts WHERE id=?", (context.attempt_id,)).fetchone()[0]
            self.assertEqual(phase, "starting")
            def checked_started(resources):
                started(resources)
                with sqlite3.connect(self.output / "attempts.sqlite3") as db:
                    phase, saved = db.execute("SELECT phase,resources FROM attempts WHERE id=?", (context.attempt_id,)).fetchone()
                self.assertEqual(phase, "running")
                self.assertEqual(json.loads(saved), resources)
            return execute(context, lock_fd=lock_fd, started=checked_started)
        self.executor.execute = checked
        self.assertEqual(self.runner().run()["status"], "completed")

    def test_failed_observation_cannot_become_cleanup_confirmation(self):
        self.seed("starting")
        def failed(_):
            raise TimeoutError("Bearer fixture-secret")
        self.executor.reconcile = failed
        report = self.runner().run(resume=True)
        self.assertEqual((report["status"], self.executor.executed), ("blocked", []))
        self.assertEqual(report["attempts"][0]["cleanup"], "failed")
        self.assertEqual(report["attempts"][0]["cleanup_errors"][0]["code"], "observation_failed")
        self.assertNotIn("fixture-secret", json.dumps(report))

    def test_cleanup_evidence_error_cannot_discard_a_valid_native_score(self):
        self.config["count"] = 1
        execute = self.executor.execute
        def missing_evidence(*args, **kwargs):
            observation = execute(*args, **kwargs)
            return AttemptObservation(score=observation.score,
                cleanup=CleanupEvidence(True, self.output / "missing.json"))
        self.executor.execute = missing_evidence
        with self.assertRaises(ValueError):
            self.runner().run()
        self.executor.recovered_cleanup = True
        self.executor.fail_preflight = True
        report = self.runner().run(resume=True)
        self.assertEqual((report["status"], report["scored"], len(report["attempts"])), ("completed", 1, 1))


if __name__ == "__main__":
    unittest.main()
