"""Installed Harness contract tests. Fixtures are not native/model qualification."""

import base64
import hashlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from contextlib import redirect_stdout
from unittest.mock import patch

from metaos_contracts import SystemError
from metaos_diagnostics import error as diagnostic_error
from metaos_robocasa_harness import GatewayAdapter, main, select_task
from metaos_runtime.client import Client, OutcomeUnknown
from roborsi.evaluation.deadline import CaseDeadline
from roborsi.evaluation.media import CaseMediaChannel
from roborsi.evaluation.messages import Action, BenchmarkQuery, EpisodeStop, NativeResult, Observation, Provenance, Task
from roborsi.evaluation.runner import CaseRunner
from roborsi.evaluation.store import ResultStore

RESOURCE = "environments/robocasa365"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")
TASK = Task(benchmark="robocasa365", task_id="fixture-only", seed=1, instruction="Contract fixture", max_steps=1)
CAPABILITIES = ("end_episode", "reset", "robocasa_action", "finish", "cancel_episode")


class FixtureClient:
    """In-memory transport fixture; downloads use the real checksum client."""
    timeout_s = .1
    reference = staticmethod(Client.reference)
    build_command = Client.build_command
    download = Client.download

    def __init__(self, directory):
        self.channel = CaseMediaChannel(directory / "remote/media")
        self.submissions, self.results, self.payloads, self.infos = [], {}, {}, []
        self.observation, self.episode, self.ended = None, None, False
        self.renews, self.releases, self.acquires, self.download_count = 0, 0, 0, 0
        self.lost_response, self.corrupt_bytes = False, False

    def resources(self):
        return [{"resource_id": RESOURCE, "metadata": {"tasks": [TASK.as_dict(), {**TASK.as_dict(), "seed": 2}], "native_image": "sha256:" + "0" * 64}, "capabilities": [
            {"id": "simulation." + name + "/v1", "frame_id": "robocasa_native", "units": [], "max_command_validity_s": 300.}
            for name in CAPABILITIES]}]

    def info(self):
        return {"clock_id": "fixture-clock", "now_ns": time.monotonic_ns()}

    def state(self, resource):
        return {"sequence": len(self.submissions), "data": {"episode_id": self.episode,
            "observation": self.observation.as_dict() if self.observation else None}}

    def acquire(self, resource, ttl):
        self.acquires += 1
        return {"resource_id": resource, "lease_id": "fixture-lease", "control_epoch": 1,
            "expires_at_ns": time.monotonic_ns() + int(ttl * 1e9)}

    def renew(self, lease, ttl):
        self.renews += 1
        return {**lease, "expires_at_ns": time.monotonic_ns() + int(ttl * 1e9)}

    def release(self, lease):
        self.releases += 1

    def _artifact(self, ref, payload, kind, mime, step=None):
        info = {"schema_version": 1, "artifact_id": hashlib.sha256(ref.encode()).hexdigest(), "episode_id": self.episode,
            "ref": ref, "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload), "kind": kind,
            "mime_type": mime, "step_index": step}
        self.infos.append(info)
        self.payloads[info["artifact_id"]] = payload
        return info

    def _observation(self, step):
        reference = self.channel.write(self.episode, step, PNG, "image/png")
        self._artifact(reference.ref, PNG, "image", "image/png", step)
        self.observation = Observation(benchmark="robocasa365", episode_id=self.episode, step_index=step, media=(reference,))
        return self.observation.as_dict()

    def submit(self, request):
        self.submissions.append(request)
        name, arguments = request["capability"], request["arguments"]
        if name == "simulation.reset/v1":
            self.episode = arguments["episode_id"]
            reply = {"task": TASK.as_dict(), "observation": self._observation(0)}
        elif name == "simulation.robocasa_action/v1":
            self.ended = True
            reply = {"observation": self._observation(1), "terminated": False, "truncated": True,
                "termination_reason": "fixture_budget"}
        elif name == "simulation.robocasa_query/v1":
            reply = {"benchmark": "robocasa365", "episode_id": self.episode, "step_index": self.observation.step_index,
                "query_id": arguments["query_id"], "data": {"fixture": True}}
        elif name == "simulation.end_episode/v1":
            self.ended = True
            reply = {"observation": self.observation.as_dict(), "terminated": False, "truncated": True, "termination_reason": "policy_stop"}
        elif name == "simulation.finish/v1":
            payload = b'{"fixture_only":true,"score":0.0}'
            info = self._artifact("native/score.json", payload, "native_result", "application/json")
            reply = NativeResult(task=TASK, episode_id=self.episode, success=False, score=0.,
                source=info["ref"], source_sha256=info["sha256"]).as_dict()
        elif name == "simulation.cancel_episode/v1":
            self.ended, reply = True, {"stopped": True, "scored": False}
        else:
            raise AssertionError(name)
        self.results[request["command_id"]] = {"status": "succeeded", "result": {"state": {"data": {
            "ended": self.ended, "last_reply": {"payload": reply}}}}}
        if self.lost_response:
            self.lost_response = False
            raise OutcomeUnknown(request["command_id"])
        return {"status": "accepted"}

    def wait(self, command_id, timeout_s):
        return self.results[command_id]

    def artifacts(self, resource):
        return self.infos

    def request(self, method, path):
        query = parse_qs(urlsplit(path).query)
        info = next(row for row in self.infos if row["artifact_id"] == query["artifact_id"][0])
        self.download_count += 1
        offset, length = int(query["offset"][0]), int(query["length"][0])
        payload = self.payloads[info["artifact_id"]][offset:offset + length]
        if self.corrupt_bytes:
            payload = bytes([payload[0] ^ 1]) + payload[1:]
        return {"artifact": info, "offset": offset, "data_base64": base64.b64encode(payload).decode()}


class FixtureAgent:
    def __init__(self, *, fail=False, delay=0.):
        self.fail, self.delay, self.closed = fail, delay, False

    def reset(self, task, episode_id, *, timeout_s):
        self.episode = episode_id

    def act(self, observation, *, timeout_s):
        time.sleep(self.delay)
        if self.fail:
            raise TimeoutError("fixture model wait exceeded its deadline")
        return Action(benchmark=observation.benchmark, episode_id=observation.episode_id,
            step_index=observation.step_index, data={"primitive": "finish", "status": "stuck"})

    def close(self):
        self.closed = True


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.client = FixtureClient(self.root)
        self.adapter = GatewayAdapter(self.client, RESOURCE, evidence=self.root / "gateway.jsonl", lease_ttl_s=.8)
        self.addCleanup(self.adapter.close)

    def test_failed_command_retains_native_cause_and_cleanup_error_in_evidence(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        cause = diagnostic_error("native.reset", "startup_timeout", native={"operation": "reset"})
        stop = diagnostic_error("device.stop", "stop_failed")
        with patch.object(self.client, "wait", return_value={"status": "outcome_unknown", "reason": "stop_unconfirmed",
                "result": {"execution_error": {**cause, "message": "private-secret"}, "stop_error": stop}}):
            with self.assertRaises(SystemError) as raised:
                self.adapter._execute("simulation.finish/v1", {"episode_id": "episode"}, 5.)
        self.assertEqual(raised.exception.diagnostic["code"], "startup_timeout")
        rows = [json.loads(line) for line in (self.root / "gateway.jsonl").read_text().splitlines()]
        terminal = next(row for row in reversed(rows) if row["event"] == "command_result")
        self.assertEqual(terminal["errors"]["stop_error"]["code"], "stop_failed")
        journal = (self.root / "diagnostics.jsonl").read_text()
        self.assertIn("startup_timeout", journal)
        self.assertNotIn("private-secret", journal)

    def test_lease_acquisition_failure_is_saved_before_any_command(self):
        with patch.object(self.client, "acquire", side_effect=SystemError("lease_transport_failed", "private-secret", 503)):
            with self.assertRaises(SystemError):
                self.adapter.start(TASK, "episode", timeout_s=5.)
        record = json.loads((self.root / "diagnostics.jsonl").read_text())["error"]
        self.assertEqual((record["stage"], record["code"]), ("adapter.start", "lease_transport_failed"))
        self.assertEqual(self.client.submissions, [])
        self.assertNotIn("private-secret", json.dumps(record))

    def run_case(self, agent):
        store = ResultStore(self.root / "store")
        provenance = Provenance(agent_version="contract-fixture")
        directory = store.claim("run", "case", TASK, provenance, episode_id="episode")
        result = CaseRunner(store).run("run", "case", "episode", TASK, provenance, agent, self.adapter,
            timeout_s=5., deadline=CaseDeadline(10.), preclaimed=True, media_channel=CaseMediaChannel(directory / "media"))
        return result, directory

    def test_original_runner_publishes_verified_media_score_query_and_trace(self):
        agent = FixtureAgent()
        result, directory = self.run_case(agent)
        self.assertEqual(result.status, "task_failure")
        self.assertEqual(result.score, 0.)
        self.assertEqual(len(result.benchmark_artifacts), 3)
        self.assertTrue(agent.closed)
        self.assertEqual(self.client.releases, 1)
        self.assertTrue((directory / result.trace_manifest).is_file())
        self.assertTrue((directory / result.native_score_source).is_file())
        self.assertEqual(json.loads((directory / "result.json").read_text())["status"], "task_failure")

    def test_model_wait_keeps_the_same_lease_alive(self):
        result, _ = self.run_case(FixtureAgent(delay=1.4))
        self.assertEqual(result.status, "task_failure")
        self.assertGreaterEqual(self.client.renews, 3)
        self.assertEqual(self.client.acquires, 1)

    def test_model_timeout_is_unscored_and_cancels_before_release(self):
        result, _ = self.run_case(FixtureAgent(fail=True))
        self.assertEqual((result.status, result.error.code), ("agent_error", "timeout"))
        self.assertIsNone(result.score)
        self.assertIsNone(result.native_score_source)
        self.assertEqual(self.client.submissions[-1]["capability"], "simulation.cancel_episode/v1")
        self.assertEqual(self.client.releases, 1)
        self.assertFalse(any(row["capability"] == "simulation.finish/v1" for row in self.client.submissions))

    def test_lost_submit_response_queries_original_id_without_replay(self):
        self.client.lost_response = True
        self.adapter.start(TASK, "episode", timeout_s=5.)
        self.assertEqual(len(self.client.submissions), 1)
        self.assertEqual(self.adapter.command_ids, [self.client.submissions[0]["command_id"]])
        records = [json.loads(row) for row in (self.root / "gateway.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["event"] == "submit_response_lost" and not row["replayed"] for row in records))

    def test_old_session_and_step_rejected_before_command_submission(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        for episode, step in (("old", 0), ("episode", 1)):
            with self.subTest(episode=episode, step=step), self.assertRaises(ValueError):
                self.adapter.step(Action(benchmark="robocasa365", episode_id=episode, step_index=step, data={}), timeout_s=5.)
        self.assertEqual(len(self.client.submissions), 1)

    def test_status_timeout_queries_existing_command_without_replay(self):
        original = self.client.wait
        seen = []
        def interrupted(command_id, timeout_s):
            seen.append(command_id)
            if len(seen) == 1:
                raise TimeoutError("transient HTTP read timeout")
            return original(command_id, timeout_s)
        with patch.object(self.client, "wait", side_effect=interrupted):
            self.adapter.start(TASK, "episode", timeout_s=5.)
        self.assertEqual(len(self.client.submissions), 1)
        self.assertEqual(seen, [self.client.submissions[0]["command_id"]] * 2)
        records = [json.loads(row) for row in (self.root / "gateway.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["event"] == "status_query_interrupted" and not row["replayed"] for row in records))

    def test_media_identity_mismatch_rejected_before_download(self):
        start = self.adapter.start(TASK, "episode", timeout_s=5.)
        original = dict(self.client.infos[0])
        channel = CaseMediaChannel(self.root / "case/media")
        for key, value in (("episode_id", "old"), ("step_index", 8), ("sha256", "0" * 64),
                ("size_bytes", 0), ("mime_type", "image/jpeg"), ("kind", "file")):
            self.client.infos[0] = {**original, key: value}
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.adapter.collect_observation(start.observation, channel, timeout_s=5.)
        self.client.infos[0] = original
        self.assertEqual(self.client.download_count, 0)

    def test_corrupt_artifact_bytes_leave_no_partial_published_file(self):
        start = self.adapter.start(TASK, "episode", timeout_s=5.)
        self.client.corrupt_bytes = True
        channel = CaseMediaChannel(self.root / "case/media")
        with self.assertRaises(SystemError) as caught:
            self.adapter.collect_observation(start.observation, channel, timeout_s=5.)
        self.assertEqual(caught.exception.code, "artifact_changed")
        self.assertFalse((self.root / "case" / start.observation.media[0].ref).exists())

    def test_local_media_cache_is_revalidated(self):
        start = self.adapter.start(TASK, "episode", timeout_s=5.)
        channel = CaseMediaChannel(self.root / "case/media")
        self.adapter.collect_observation(start.observation, channel, timeout_s=5.)
        path = self.root / "case" / start.observation.media[0].ref
        path.write_bytes(b"changed")
        self.adapter.collect_observation(start.observation, channel, timeout_s=5.)
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(self.client.download_count, 2)

    def test_cli_requires_explicit_owned_model_configuration(self):
        with self.assertRaises(SystemExit) as caught:
            main(["--endpoint", "http://127.0.0.1:1", "--credentials", "missing", "--task-id", "fixture-only", "--seed", "1",
                "--agent-python", "/missing/python", 
                "--agent-version", "fixture", "--store", "missing"])
        self.assertEqual(caught.exception.code, 2)

    def cli_arguments(self):
        return ["--endpoint", "http://127.0.0.1:1", "--credentials", "fixture-unused", "--task-id", TASK.task_id, "--seed", "1",
            "--agent-version", "contract-fixture", "--store", str(self.root / "startup-store")]

    def assert_startup_failure(self, arguments):
        with patch("metaos_robocasa_harness.Client", return_value=self.client), redirect_stdout(io.StringIO()) as output:
            code = main(arguments)
        self.assertEqual(code, 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "infrastructure_error")
        self.assertIsNone(result["score"])
        self.assertEqual(result["error"]["details"]["stage"], "agent.start")
        paths = list((self.root / "startup-store").rglob("result.json"))
        self.assertEqual(len(paths), 1)
        self.assertEqual(json.loads(paths[0].read_text()), result)
        self.assertTrue((paths[0].parent / result["trace_manifest"]).is_file())
        self.assertEqual(self.client.acquires, 0)

    def test_missing_owned_interpreter_publishes_startup_failure(self):
        self.assert_startup_failure([*self.cli_arguments(), "--agent-python", str(self.root / "missing-python"),
            "--agent-config", str(self.root / "agent.json")])

    def test_external_service_startup_failure_is_published(self):
        with patch("roborsi.evaluation.http_agent.HttpAgentLauncher") as launcher:
            launcher.return_value.start.side_effect = RuntimeError("fixture service never became ready")
            self.assert_startup_failure([*self.cli_arguments(), "--agent-url", "http://127.0.0.1:9"])

    def test_closed_adapter_cannot_start_another_session(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        self.adapter.close()
        with self.assertRaises(ValueError):
            self.adapter.start(TASK, "second-session", timeout_s=5.)
        self.assertEqual(self.client.acquires, 1)

    def test_seed_selection_is_explicit_and_rejects_unknown_pair(self):
        tasks = self.adapter.tasks()
        self.assertEqual(select_task(tasks, TASK.task_id, 2).seed, 2)
        for seed in (0, 3):
            with self.assertRaises(ValueError):
                select_task(tasks, TASK.task_id, seed)
        with self.assertRaises(ValueError):
            select_task(tasks + tasks, TASK.task_id, 1)

    def test_reset_transmits_seed(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        self.assertEqual(self.client.submissions[0]["arguments"]["seed"], 1)

    def test_policy_stop_allows_native_score(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        result = self.adapter.stop(EpisodeStop(benchmark="robocasa365", episode_id="episode", step_index=0, reason="give_up"), timeout_s=5.)
        self.assertEqual(result.termination_reason, "policy_stop")
        self.assertTrue(result.truncated)
        score = self.adapter.finish(timeout_s=5.)
        self.assertEqual(score.score, 0.)
        self.adapter.close()
        self.assertFalse(any(row["capability"] == "simulation.cancel_episode/v1" for row in self.client.submissions))

    def test_optional_probe_stops_through_native_runner_only_in_early_stop_mode(self):
        from metaos_robocasa_rollout_probe import provider

        class ToolAgent(FixtureAgent):
            def act(self, observation, *, timeout_s):
                primitive = "finish" if observation.step_index == 2 else "move_delta"
                return Action(benchmark=observation.benchmark, episode_id=observation.episode_id,
                    step_index=observation.step_index, data={"primitive": primitive, "dxyz": [0., 0., .01]})

        class LiveClient(FixtureClient):
            def _observation(self, step):
                payload = super()._observation(step)
                data = {"state": {"robot0_eef_pos": [0., 0., .01 * step],
                    "robot0_gripper_qpos": [0., 0.], "robot0_eef_quat": [1., 0., 0., 0.]}}
                self.observation = self.observation.model_copy(update={"data": data})
                return {**payload, "data": data}

            def submit(self, request):
                capability = request["capability"]
                if capability != "simulation.robocasa_action/v1":
                    return super().submit(request)
                self.submissions.append(request)
                primitive = request["arguments"]["action"]["primitive"]
                self.ended = primitive == "finish"
                reply = {"observation": self._observation(self.observation.step_index + 1),
                    "terminated": self.ended, "truncated": False,
                    "termination_reason": "agent_finish" if self.ended else None}
                self.results[request["command_id"]] = {"status": "succeeded", "result": {"state": {
                    "data": {"ended": self.ended, "last_reply": {"payload": reply}}}}}

        task = TASK.model_copy(update={"max_steps": 3})
        for mode in ("observe", "early-stop"):
            with self.subTest(mode=mode), patch(__name__ + ".TASK", task):
                root = self.root / mode
                store = ResultStore(root)
                provenance = Provenance(agent_version="contract-fixture")
                directory = store.claim("run", "case", task, provenance, episode_id="episode")
                component = provider()
                probe = component.open(component.prepare(component.plan(
                    {"mode": mode, "threshold_logit": -100.})), {}, {})
                client = LiveClient(root)
                adapter = GatewayAdapter(client, RESOURCE, evidence=directory / "gateway-commands.jsonl", probe=probe)
                result = CaseRunner(store).run("run", "case", "episode", task, provenance, ToolAgent(), adapter,
                    timeout_s=5., preclaimed=True, media_channel=CaseMediaChannel(directory / "media"))
                self.assertEqual(result.status, "task_failure")
                capabilities = [row["capability"] for row in client.submissions]
                last_tool = "simulation.end_episode/v1" if mode == "early-stop" else "simulation.robocasa_action/v1"
                self.assertEqual(capabilities, ["simulation.reset/v1", "simulation.robocasa_action/v1",
                    "simulation.robocasa_action/v1", last_tool, "simulation.finish/v1"])
                self.assertEqual(client.releases, 1)
                self.assertEqual((directory / "rollout-probe-stop.json").exists(), mode == "early-stop")

    def test_native_query_is_explicitly_unsupported(self):
        self.adapter.start(TASK, "episode", timeout_s=5.)
        with self.assertRaises(ValueError):
            self.adapter.query(BenchmarkQuery(benchmark="robocasa365", episode_id="episode", step_index=0, query_id="q", method="state"), timeout_s=5.)
