"""RoboCasa executor boundaries using small, explicit native-protocol fixtures."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from metaos_harness.campaign_contracts import AttemptContext
from metaos_harness.graph import digest
from metaos_robocasa_campaign.audit import audit_probe_stop, audit_score
from metaos_robocasa_campaign.evidence import read, sha, snapshot
from metaos_robocasa_campaign.executor import LocalExecutor, inputs, provider
from metaos_robocasa_campaign.panel import validate
from metaos_robocasa_campaign.resources import container_absent, observe


IMAGE = "sha256:" + "a" * 64
AGENT = "b" * 64
ICL = {"package_revision": "c" * 40, "checksums_sha256": "d" * 64, "status": "loaded"}
TASK = {"task_id": "OpenDrawer", "seed": 1, "split": "atomic"}
DEAD = {"pid": 2147483647, "start_ticks": "1", "boot_id": "00000000-0000-0000-0000-000000000000"}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def case_fixture(directory, success=False):
    """Synthetic protocol data only; never a real model or benchmark result."""
    task = {"benchmark": "robocasa365", "task_id": TASK["task_id"], "seed": TASK["seed"],
        "native": {"protocol": "robocasa-harness-vla-v1", "environment_split": "target", "split": TASK["split"]}}
    score = {"task": TASK["task_id"], "seed": TASK["seed"], **task["native"], "success_source": "state.success"}
    write(directory / "native/score.json", score)
    write(directory / "native/records/states.json", {"steps": [{"extras": {"success": success}}]})
    write(directory / "agent/llm_requests.jsonl", {"fixture_only": True})
    write(directory / "agent/agent-config.json", {"config_sha256": AGENT, "factory": "robots.robocasa.model_eval_agent:make_agent"})
    write(directory / "agent/icl-evidence.json", {**ICL, "task_id": TASK["task_id"], "case_key": "atomic/OpenDrawer_s1", "source_seed": 0})
    write(directory / "agent/trace/content/test.png", {"fixture_only": True})
    media = directory / "agent/trace/content/test.png"
    write(directory / "agent/trace/manifest.json", {"complete": True, "media": [
        {"artifact_ref": "trace/content/test.png", "sha256": sha(media), "size_bytes": media.stat().st_size, "status": "ready"}]})
    write(directory / "runner_trace/events.jsonl", {"fixture_only": True})
    events = directory / "runner_trace/events.jsonl"
    status = "success" if success else "task_failure"
    write(directory / "runner_trace/manifest.json", {"format": "roborsi_case_trace", "complete": True,
        "status": status, "task": task, "episode_id": "fixture-episode", "events": {
            "ref": "runner_trace/events.jsonl", "sha256": sha(events), "size_bytes": events.stat().st_size}})
    write(directory / "agent-process.json", {"identity": DEAD, "exit_code": 0, "forced": False})
    write(directory / "result.json", {"task": task, "episode_id": "fixture-episode", "status": status,
        "success": success, "score": float(success), "native_score_source": "native/score.json",
        "native_score_sha256": sha(directory / "native/score.json"), "trace_manifest": "runner_trace/manifest.json",
        "provenance": {"docker_image_digest": IMAGE, "agent_version": "robocasa-config-sha256:" + AGENT},
        "benchmark_artifacts": [{"ref": "agent/trace/content/test.png", "sha256": sha(media),
            "size_bytes": media.stat().st_size, "episode_id": "fixture-episode"}]})


def run_fixture(run, fingerprint="f" * 64, clean=True):
    row = {"id": "main", "generation": 1, "identity": DEAD, "last_stop": {"cleanup_confirmed": True}}
    marker = {"generation": 1, "identity": DEAD, "handles_closed": True}
    write(run / "managed/instances/main/worker-shutdown.json", marker)
    write(run / "run.json", {"status": "application_completed", "bundle_fingerprint": fingerprint,
        "output": str(run), "cleanup_confirmed": clean, "processes": [{"alias": "system", "pid": DEAD["pid"], "identity": DEAD}],
        "cleanup": [{"alias": "system", "exit_code": 0, "forced": False}],
        "system_shutdown": {"handles_closed": True, "active_leases": 0, "instances": [row]}})


class ScoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "case"
        case_fixture(self.directory)

    def audit(self):
        return audit_score(self.directory, TASK, image=IMAGE, agent_sha256=AGENT, icl=ICL)

    def mutate(self, name, change):
        path = self.directory / name
        value = read(path)
        change(value)
        write(path, value)

    def test_native_failure_is_a_valid_score_and_all_evidence_is_hashed(self):
        report = self.audit()
        self.assertIs(report["success"], False)
        self.assertIn("native/records/states.json", report["files"])
        self.assertIn("agent/trace/content/test.png", report["files"])

    def test_state_success_disagreement_is_rejected(self):
        self.mutate("native/records/states.json", lambda d: d["steps"][0]["extras"].update(success=True))
        with self.assertRaisesRegex(ValueError, "native_success"):
            self.audit()

    def test_result_score_or_task_identity_mismatch_is_rejected(self):
        for key, value in (("success", True), ("task", {"benchmark": "other"}), ("score", True)):
            with self.subTest(key=key):
                case_fixture(self.directory)
                self.mutate("result.json", lambda d: d.update({key: value}))
                with self.assertRaises(ValueError):
                    self.audit()

    def test_native_hash_and_agent_identity_are_checked(self):
        for file in ("native/score.json", "agent/agent-config.json"):
            with self.subTest(file=file):
                case_fixture(self.directory)
                self.mutate(file, lambda d: d.update(changed=True, config_sha256="wrong"))
                with self.assertRaises(ValueError):
                    self.audit()

    def test_media_and_event_bytes_are_checked(self):
        for name in ("agent/trace/content/test.png", "runner_trace/events.jsonl"):
            with self.subTest(name=name):
                case_fixture(self.directory)
                (self.directory / name).write_text("changed")
                with self.assertRaisesRegex(ValueError, "artifact_hash"):
                    self.audit()

    def test_missing_llm_or_incomplete_trace_cannot_be_counted(self):
        (self.directory / "agent/llm_requests.jsonl").write_text("")
        with self.assertRaisesRegex(ValueError, "model_requests"):
            self.audit()
        case_fixture(self.directory)
        self.mutate("agent/trace/manifest.json", lambda d: d.update(complete=False))
        with self.assertRaisesRegex(ValueError, "trace_incomplete"):
            self.audit()

    def test_icl_case_and_revision_must_match(self):
        self.mutate("agent/icl-evidence.json", lambda d: d.update(case_key="atomic/Other_s1"))
        with self.assertRaisesRegex(ValueError, "icl_identity"):
            self.audit()

    def test_linked_and_escaping_evidence_is_rejected(self):
        path = self.directory / "agent/llm_requests.jsonl"
        outside = self.directory.parent / "outside"
        path.replace(outside)
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.audit()


class ResourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name) / "run"
        run_fixture(self.run)

    def observe(self):
        return observe(self.run, image=IMAGE, docker_host=None, bundle_fingerprint="f" * 64)

    def test_complete_shutdown_requires_matching_worker_identity_and_generation(self):
        self.assertIs(self.observe()["confirmed"], True)
        path = self.run / "managed/instances/main/worker-shutdown.json"
        marker = read(path)
        marker["generation"] += 1
        write(path, marker)
        self.assertIs(self.observe()["confirmed"], False)

    def test_live_process_blocks_cleanup(self):
        from metaos_runtime.process import process_identity
        path = self.run / "run.json"
        report = read(path)
        report["processes"][0] = {"alias": "fixture", "identity": process_identity(), "pid": os.getpid()}
        write(path, report)
        self.assertIn("owned_process_active", self.observe()["errors"])

    def test_current_absence_does_not_rewrite_historical_cleanup_failure(self):
        run_fixture(self.run, clean=False)
        report = self.observe()
        self.assertIs(report["confirmed"], False)
        self.assertIn("outer_cleanup_unconfirmed", report["errors"])

    def test_missing_journal_or_query_error_is_not_absence(self):
        (self.run / "run.json").unlink()
        self.assertIs(self.observe()["confirmed"], False)

    def test_declared_service_requires_owned_marker_and_independent_child_absence(self):
        outer = read(self.run / "run.json")
        outer["processes"].append({"alias": "connection", "pid": DEAD["pid"], "identity": DEAD})
        write(self.run / "run.json", outer)
        reports = {"connection": "connections/model/cleanup.json"}
        def audit():
            return observe(self.run, image=IMAGE, docker_host=None, bundle_fingerprint="f" * 64, services=reports)
        self.assertFalse(audit()["confirmed"])
        marker = {"api": "metaos.service-cleanup/v1", "owner": DEAD, "cleanup_confirmed": True,
            "forced": False, "resources": [{"kind": "process", "identity": DEAD, "pid": DEAD["pid"],
                "state": "exited", "exit_code": 0, "forced": False, "stop_confirmed": True}]}
        path = self.run / reports["connection"]
        write(path, marker)
        self.assertTrue(audit()["confirmed"])
        from metaos_runtime.process import process_identity
        marker["resources"][0].update(identity=process_identity(), pid=os.getpid())
        write(path, marker)
        self.assertIn("owned_process_active", audit()["errors"])
        marker["resources"] = []
        marker["owner"] = {**DEAD, "start_ticks": "2"}
        write(path, marker)
        self.assertFalse(audit()["confirmed"])

    def test_pre_os_failure_requires_durable_nonlaunch_boundary(self):
        import shutil
        shutil.rmtree(self.run / "managed")
        outer = read(self.run / "run.json")
        outer.update(system_shutdown=None, system_not_started=True,
            launches={"system": {"state": "not_attempted"}},
            processes=[{"alias": "connection", "pid": DEAD["pid"], "identity": DEAD}],
            cleanup=[{"alias": "connection", "exit_code": 2, "forced": False}])
        write(self.run / "run.json", outer)
        def audit():
            return observe(self.run, image=IMAGE, docker_host=None, bundle_fingerprint="f" * 64, system_alias="system")
        self.assertTrue(audit()["confirmed"])
        for state in ("spawning", "started", None):
            outer["launches"]["system"]["state"] = state
            write(self.run / "run.json", outer)
            self.assertFalse(audit()["confirmed"])
        outer["launches"]["system"]["state"] = "not_attempted"
        write(self.run / "run.json", outer)
        (self.run / "managed").mkdir()
        self.assertFalse(audit()["confirmed"])

    def test_container_observation_never_removes_or_restarts(self):
        row = {"name": "metaos-robocasa-" + "a" * 16, "owner": "b" * 32, "image": IMAGE, "docker_host": None,
               "container_id": "c" * 64}
        missing = subprocess.CompletedProcess([], 1, "", "Error: No such object: " + row["name"])
        with patch("metaos_robocasa_campaign.resources.subprocess.run", return_value=missing) as called:
            self.assertTrue(container_absent(row, image=IMAGE, docker_host=None))
            self.assertEqual(called.call_args.args[0][-2:], ["inspect", row["name"]])
            self.assertNotIn("rm", called.call_args.args[0])
        with patch("metaos_robocasa_campaign.resources.subprocess.run", side_effect=subprocess.TimeoutExpired("docker", 15)):
            with self.assertRaises(subprocess.TimeoutExpired):
                container_absent(row, image=IMAGE, docker_host=None)

    def test_container_query_failure_retains_stage_without_claiming_absence(self):
        row = {"name": "metaos-robocasa-" + "a" * 16, "owner": "b" * 32, "image": IMAGE,
            "docker_host": None, "container_id": "c" * 64}
        write(self.run / "managed/instances/main/runtime/components/simulation/native-fixture/native-runtime.json", row)
        with patch("metaos_robocasa_campaign.resources.subprocess.run", side_effect=subprocess.TimeoutExpired("private", 15)):
            report = self.observe()
        self.assertFalse(report["confirmed"])
        self.assertEqual(report["diagnostics"][0]["stage"], "cleanup.container.inspect")
        self.assertEqual(report["diagnostics"][0]["exception"], "TimeoutExpired")
        self.assertNotIn("private", json.dumps(report))


class ExecutorRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "attempt"
        self.context = AttemptContext("run", "revision", "attempt", "case", 1, TASK, self.root, "running", ())
        self.executor = object.__new__(LocalExecutor)
        self.executor.expected = {"device": {"image": IMAGE}, "agent_config_sha256": AGENT,
            "icl_revision": ICL["package_revision"], "icl_checksums_sha256": ICL["checksums_sha256"],
            "icl_case_map": {"atomic/OpenDrawer_s1": "OpenDrawer"}}
        self.executor.identity = lambda: None

    def setup_episode(self, state="launched", clean=True):
        owner = self.executor._owner(self.context)
        bundle = {"api": "fixture", "fixture_only": True}
        fingerprint = digest(bundle)
        write(self.root / "bundle/bundle.json", {**bundle, "fingerprint": fingerprint})
        write(self.root / "episode.json", {**owner, "fingerprint": fingerprint})
        write(self.root / "launch.json", {**owner, "state": state, "identity": DEAD})
        run_fixture(self.root / "run", fingerprint, clean)
        case_fixture(self.root / "run/results/fixture/single-task")

    def test_score_is_retained_with_unconfirmed_cleanup(self):
        self.setup_episode(clean=False)
        result = self.executor.reconcile(self.context)
        self.assertIs(result.score.success, False)
        self.assertIs(result.cleanup.confirmed, False)
        self.assertTrue(result.score.path.is_file())
        before = result.score.path.read_bytes()
        self.executor.reconcile(self.context)
        self.assertEqual(result.score.path.read_bytes(), before)

    def test_confirmed_probe_stop_is_audited_without_entering_native_score(self):
        self.setup_episode()
        case = self.root / "run/results/fixture/single-task"
        score_path = case / "native/score.json"
        write(score_path, {**read(score_path), "termination_reason": "policy_stop", "actions": 2})
        result_path = case / "result.json"
        result = read(result_path)
        result["native_score_sha256"] = sha(score_path)
        for artifact in result["benchmark_artifacts"]:
            if artifact["ref"] == "native/score.json":
                artifact.update(sha256=sha(score_path), size_bytes=score_path.stat().st_size)
        write(result_path, result)
        probe = {"api": "metaos.robocasa-probe-stop/v1", "episode_id": "fixture-episode",
            "command_id": "probe-command", "reason": "probe_abort", "mode": "early-stop",
            "would_stop": True, "step": 2, "failure_logit": 3., "threshold_logit": 2.}
        write(case / "rollout-probe-stop.json", probe)
        submit = {"event": "command_submit", "episode_id": probe["episode_id"], "request": {
            "command_id": probe["command_id"], "capability": "simulation.end_episode/v1",
            "arguments": {"reason": "probe_abort"}, "resource_id": "fixture/simulation",
            "lease_id": "fixture-lease", "control_epoch": 1}}
        ack = {"event": "command_result", "episode_id": probe["episode_id"],
            "command_id": probe["command_id"], "status": "succeeded"}
        gateway = case / "gateway-commands.jsonl"
        gateway.write_text(json.dumps(submit) + "\n" + json.dumps(ack) + "\n")
        self.executor.expected["rollout_probe_spec"] = str(self.root / "probe.yaml")
        observation = self.executor.reconcile(self.context)
        self.assertIsNone(observation.score)
        self.assertTrue(observation.cleanup.confirmed)
        self.assertEqual(observation.error.code, "probe_abort")
        self.assertEqual(read(observation.error.evidence_path)["probe_stop"], probe)
        gateway.write_text(json.dumps(submit) + "\n")
        with self.assertRaisesRegex(ValueError, "probe_stop_command_unconfirmed"):
            audit_probe_stop(case, {}, self.executor.expected["rollout_probe_spec"])

    def test_native_first_error_and_independent_cleanup_error_survive_reconciliation(self):
        from metaos_diagnostics import append_error, error
        self.setup_episode()
        result_path = self.root / "run/results/fixture/single-task/result.json"
        result = read(result_path)
        result.update(status="infrastructure_error", success=False, error={"code": "adapter_error",
            "message": "private-message", "details": {"stage": "adapter.start", "exception": "SystemError"}})
        write(result_path, result)
        path = self.root / "run/managed/instances/main/runtime/components/simulation/native-fixture/diagnostics.jsonl"
        path.parent.mkdir(parents=True)
        context = {"run_id": "run", "attempt_id": "attempt", "command_id": "command", "lease_id": "lease",
            "resource_id": "environments/fixture", "control_epoch": 1}
        append_error(path, error("native.http", "native_request_rejected", native={"code": "reset_timeout",
            "exception": "TimeoutError", "operation": "reset"}, context=context))
        append_error(path, error("native.stop", "stop_unconfirmed", context=context), cleanup=True)
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.stage, "native.http")
        self.assertEqual(observation.error.diagnostic["native"]["code"], "reset_timeout")
        self.assertEqual(observation.cleanup_errors[0].code, "stop_unconfirmed")
        self.assertTrue(observation.cleanup.confirmed)
        self.assertTrue(observation.error.evidence_path.is_file())
        self.assertNotIn("private-message", observation.error.evidence_path.read_text())

    def test_scored_attempt_keeps_adapter_cleanup_cause_without_inventing_execution_error(self):
        from metaos_diagnostics import append_error, error
        self.setup_episode()
        path = self.root / "run/results/fixture/single-task/diagnostics.jsonl"
        append_error(path, error("adapter.close", "lease_release_failed", context={"attempt_id": "attempt"}), cleanup=True)
        observation = self.executor.reconcile(self.context)
        self.assertIs(observation.score.success, False)
        self.assertIsNone(observation.error)
        self.assertEqual(observation.cleanup_errors[0].code, "lease_release_failed")
        self.assertTrue(observation.cleanup_errors[0].evidence_path.is_file())
        self.assertTrue(observation.cleanup.confirmed)

    def test_other_attempt_diagnostics_refuse_retry_without_losing_cleanup_audit(self):
        from metaos_diagnostics import append_error, error
        self.setup_episode()
        result_path = self.root / "run/results/fixture/single-task/result.json"
        result = read(result_path)
        result.update(status="infrastructure_error", success=False)
        write(result_path, result)
        append_error(result_path.parent / "diagnostics.jsonl", error("reset", "failed", context={"attempt_id": "other"}))
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.code, "diagnostic_evidence_invalid")
        self.assertFalse(observation.error.retryable)
        self.assertTrue(observation.cleanup.confirmed)

    def test_legacy_unscored_result_preserves_stage_and_exception(self):
        self.setup_episode()
        result_path = self.root / "run/results/fixture/single-task/result.json"
        result = read(result_path)
        result.update(status="agent_error", success=False, error={"code": "agent_error", "message": "private",
            "details": {"stage": "agent.act", "exception": "RpcError", "secret": "do-not-copy"}})
        write(result_path, result)
        observation = self.executor.reconcile(self.context)
        self.assertEqual((observation.error.stage, observation.error.code, observation.error.exception),
            ("agent.act", "agent_error", "RpcError"))
        self.assertEqual(observation.error.category, "agent")
        self.assertFalse(observation.error.retryable)
        self.assertNotIn("do-not-copy", observation.error.evidence_path.read_text())

    def test_terminal_connection_evidence_is_infra_without_reclassifying_other_agent_errors(self):
        from metaos_diagnostics import append_error, error
        self.setup_episode()
        path = self.root / "run/results/fixture/single-task/result.json"
        result = read(path)
        result.update(status="agent_error", success=False, error={"code": "agent_error", "details": {"stage": "agent.act"}})
        write(path, result)
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.category, "agent")
        connection_path = self.root / "run/connections/model/diagnostics.jsonl"
        connection_path.parent.mkdir(parents=True)
        append_error(connection_path, error("model.connection", "tunnel_forward_failed", retryable=True))
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.category, "agent")
        self.assertIn("run/connections/model/diagnostics.jsonl", read(observation.error.evidence_path)["sources"])
        outer = read(self.root / "run/run.json")
        outer["execution_error"] = error("service.run", "composition_failed")
        write(self.root / "run/run.json", outer)
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.code, "tunnel_forward_failed")
        self.assertEqual(observation.error.category, "infrastructure")
        self.assertTrue(observation.error.retryable)
        self.assertIn("run/connections/model/diagnostics.jsonl", read(observation.error.evidence_path)["sources"])

    def test_storage_guard_terminal_cause_survives_missing_native_result(self):
        from metaos_diagnostics import append_error, error
        self.setup_episode()
        import shutil
        shutil.rmtree(self.root / "run/results")
        path = self.root / "run/storage/guard/diagnostics.jsonl"
        path.parent.mkdir(parents=True)
        append_error(path,error("storage.guard","storage_runtime_watermark"))
        observation = self.executor.reconcile(self.context)
        self.assertEqual(observation.error.code,"storage_runtime_watermark")
        self.assertEqual(observation.error.category,"infrastructure")
        self.assertFalse(observation.error.retryable)
        self.assertTrue(observation.cleanup.confirmed)

    def test_starting_gap_and_missing_launch_journal_do_not_allow_retry(self):
        self.setup_episode(state="spawning")
        result = self.executor.reconcile(self.context)
        self.assertIs(result.cleanup.confirmed, False)
        (self.root / "launch.json").unlink()
        result = self.executor.reconcile(self.context)
        self.assertIsNone(result.cleanup)
        self.assertIs(result.error.retryable, False)

    def test_prelaunch_crash_has_no_resources_and_can_be_classified_for_retry(self):
        owner = self.executor._owner(self.context)
        write(self.root / "launch.json", {**owner, "state": "preparing"})
        result = self.executor.reconcile(self.context)
        self.assertIs(result.cleanup.confirmed, True)
        self.assertIs(result.error.retryable, True)

    def test_native_audit_failure_preserves_confirmed_cleanup(self):
        self.setup_episode()
        (self.root / "run/results/fixture/single-task/native/score.json").write_text("changed")
        result = self.executor.reconcile(self.context)
        self.assertIsNone(result.score)
        self.assertIs(result.cleanup.confirmed, True)
        self.assertEqual(result.error.category, "verification")
        self.assertIs(result.error.retryable, False)

    def test_supervisor_escalation_never_claims_cleanup(self):
        self.setup_episode()
        write(self.root / "supervisor.json", {"forced": True})
        result = self.executor.reconcile(self.context)
        self.assertIsNotNone(result.score)
        self.assertIs(result.cleanup.confirmed, False)

    def test_recovery_refuses_borrowed_attempt_identity(self):
        self.setup_episode()
        marker = read(self.root / "launch.json")
        marker["attempt_id"] = "unrelated"
        write(self.root / "launch.json", marker)
        result = self.executor.reconcile(self.context)
        self.assertIsNone(result.score)
        self.assertIsNone(result.cleanup)

    def test_saved_native_evidence_is_reverified_without_relaunch(self):
        self.setup_episode()
        self.executor.reconcile(self.context)
        self.executor.output = self.root.parent
        self.executor.hash_cache = {}
        # Put the complete fixture under the canonical campaign path.
        target = self.root.parent / "attempts/fixture"
        target.parent.mkdir()
        self.root.rename(target)
        # Existing absolute source references intentionally reject copied runs.
        with self.assertRaises(ValueError):
            self.executor._verify_scores()

    def test_native_bytes_are_rechecked_even_when_the_previous_hash_was_cached(self):
        from dataclasses import replace
        self.root = self.root.parent / "attempts/fixture"
        self.context = replace(self.context, directory=self.root)
        self.setup_episode()
        self.executor.reconcile(self.context)
        self.executor.output = self.root.parent.parent
        self.executor.hash_cache = {}
        self.executor._verify_scores()
        (self.root / "run/results/fixture/single-task/agent/trace/content/test.png").write_text("changed")
        with self.assertRaisesRegex(ValueError, "evidence changed"):
            self.executor._verify_scores()

    def test_real_launcher_identity_is_published_and_reconciled_after_exit(self):
        import fcntl
        self.setup_episode()
        composer = self.root.parent / "composer.py"
        composer.write_text("import time;time.sleep(.2)\n")
        self.executor.config = {"composer": str(composer)}
        self.executor.expected["policy"] = {"timeout_s": 5}
        self.executor._prepare = lambda attempt: ({"cleanup_budget": lambda _: 1}, {"components": {}})
        launched = []
        def started(resources):
            from metaos_runtime.process import alive
            self.assertTrue(alive(resources[0]["identity"]))
            self.assertEqual(read(self.root / "launch.json")["identity"], resources[0]["identity"])
            launched.extend(resources)
        with (self.root.parent / "campaign.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.executor.execute(self.context, lock_fd=lock.fileno(), started=started)
        self.assertEqual(len(launched), 1)
        self.assertIs(result.cleanup.confirmed, True)
        self.assertIs(result.score.success, False)

    def test_executor_composes_with_transactional_runner_and_never_rescores(self):
        from metaos_harness.campaign import Campaign
        output = self.root.parent / "campaign"
        composer = self.root.parent / "composer.py"
        composer.write_text("import time;time.sleep(.2)\n")
        self.executor.config = {"composer": str(composer)}
        self.executor.expected.update(cases=[TASK], policy={"timeout_s": 5})
        self.executor.identity = lambda: self.executor.expected
        self.executor.preflight = lambda _: None
        launches = []
        def prepare(context):
            launches.append(context.attempt_id)
            owner = self.executor._owner(context)
            bundle = {"api": "fixture", "fixture_only": True}
            fingerprint = digest(bundle)
            write(context.directory / "bundle/bundle.json", {**bundle, "fingerprint": fingerprint})
            write(context.directory / "episode.json", {**owner, "fingerprint": fingerprint})
            write(context.directory / "launch.json", {**owner, "state": "preparing"})
            run_fixture(context.directory / "run", fingerprint)
            case_fixture(context.directory / "run/results/fixture/single-task")
            return {"cleanup_budget": lambda _: 1}, {"components": {}}
        self.executor._prepare = prepare
        runner = Campaign({"count": 1}, {"executor": self.executor}, {
            "run_dir": str(output), "fingerprint": "f" * 64})
        report = runner.run()
        self.assertEqual((report["status"], report["scored"], report["task_failure"]), ("completed", 1, 1))
        self.assertEqual(report["attempts"][0]["phase"], "finished")
        self.assertEqual(runner.run(resume=True)["scored"], 1)
        self.assertEqual(launches, [report["attempts"][0]["id"]])


class ProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        source = self.root / "source"
        write(source / "robots/robocasa/eval/target50.json", {
            "splits": {"atomic": {"tasks": ["OpenDrawer"], "seeds": [1]}}})
        manifest = source / "icl/MANIFEST.sha256"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("fixture-only manifest\n")
        (source / "robots/robocasa/model_eval_agent.py").write_text(
            "PACKAGE_REVISION = '" + "c" * 40 + "'\nCHECKSUMS_SHA256 = '" + sha(manifest) + "'\n")
        write(source / "icl/knowledge_packages.json", {"case_map": {"atomic/OpenDrawer_s1": "OpenDrawer"}})
        self.panel = self.root / "panel.json"
        write(self.panel, {"cases": [TASK]})
        self.composer = self.root / "composer.py"
        self.composer.write_text("raise AssertionError('plan must not run composer')\n")
        bundle = {"api": "metaos.local-bundle/v1", "application": "app", "system": "system",
            "components": {"app": {"bindings": {"context": "context"}, "descriptor": {"env": ["OPENAI_API_KEY"]}},
                "context": {"descriptor": {"provides": ["robocasa.context/v1"],
                    "outputs": {"config": "{self.paths.source}/agent.json"}},
                    "paths": {"source": {"path": str(source), "mode": "tree"}}}},
            "system_plan": {"lock": {"spec": {"components": {"simulation": {
                "component": "environment.robocasa_device", "config": {"image": IMAGE}}}}}}}
        bundle["fingerprint"] = digest(bundle)
        self.bundle = self.root / "bundle"
        write(self.bundle / "bundle.json", bundle)
        write(self.bundle / "system.lock.json", bundle["system_plan"]["lock"])
        self.config = {"template_bundle": str(self.bundle), "composer": str(self.composer),
            "panel": str(self.panel), "agent_config_sha256": AGENT,
            "agent_policy": {"fingerprint": AGENT, "document_sha256": 'e' * 64,
                "factory": 'robots.robocasa.model_eval_agent:make_agent', 'runtime_sha256': 'f' * 64,
                'model': {'id': 'fixture', 'endpoint': 'http://127.0.0.1:1/v1',
                    'configuration_sha256': 'a' * 64, 'weights_verified': False},
                'tool_retries': 3, 'agent_limits': {'max_tokens': 32768}}}

    def spec(self):
        return {"api": "metaos.harness-spec/v1", "entrypoint": "campaign", "components": {
            "executor": {"component": "executor.robocasa_local", "config": self.config},
            "campaign": {"component": "campaign.transactional", "bindings": {"executor": "executor"}}}}

    def test_installed_provider_is_discovered_and_plans_without_native_imports_or_startup(self):
        from metaos_harness.graph import Registry, resolve, Host
        registry = Registry()
        self.assertIn("executor.robocasa_local", registry.entries)
        resolved = resolve(self.spec())
        with Host(resolved) as campaign:
            self.assertEqual(campaign.plan()["cases"], [TASK])
        self.assertFalse((self.root / "run").exists())
        import sys
        self.assertNotIn("roborsi.agents.config", sys.modules)

    def test_installed_graph_build_verify_detects_panel_and_composer_drift(self):
        from metaos_harness.cli import build, verify
        spec_path = self.root / "campaign.json"
        write(spec_path, self.spec())
        output = self.root / "harness-bundle"
        build(spec_path, output)
        verify(output)
        self.composer.write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "lock differs"):
            verify(output)

    def test_panel_outside_catalog_is_rejected_during_provider_plan(self):
        write(self.panel, {"cases": [{**TASK, "seed": 0}]})
        with self.assertRaises(ValueError):
            provider().plan(self.config)

    def test_template_and_release_hash_must_match_before_open(self):
        bundle = read(self.bundle / "bundle.json")
        bundle["application"] = "unrelated"
        write(self.bundle / "bundle.json", bundle)
        with self.assertRaisesRegex(ValueError, "identity"):
            inputs(self.config)


class PanelTests(unittest.TestCase):
    def test_historical_panel_is_normalized_without_baseline_outcome_in_task_identity(self):
        catalog = {"splits": {"atomic": {"tasks": ["OpenDrawer"], "seeds": [1, 2]}}}
        cell = {**TASK, "baseline_success": True}
        self.assertEqual(validate({"cases": [cell]}, catalog), [TASK])
        for cells in ([cell, cell], [{**cell, "seed": 0}], [{**cell, "split": "other"}], [{**cell, "seed": True}]):
            with self.subTest(cells=cells), self.assertRaises(ValueError):
                validate({"cases": cells}, catalog)


if __name__ == "__main__":
    unittest.main()
