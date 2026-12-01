"""Evaluation is a client of the OS; the OS never imports this package."""

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time
import uuid
import traceback
from contextlib import ExitStack
from urllib.error import URLError
from pathlib import Path

from metaos_contracts import SystemError
from metaos_diagnostics import append_error, from_exception, project_error, scope
from metaos_runtime.client import Client, LeaseKeeper, OutcomeUnknown
from roborsi.evaluation.media import CaseMediaChannel
from roborsi.evaluation.messages import ArtifactInfo, EpisodeStop, NativeResult, StartResult, StepResult, Task
from roborsi.evaluation.result import write_json_atomic


HARNESS_COMPATIBILITY = {'protocol': 'robocasa-harness-vla-v1',
    'diagnostics': 'metaos.error/v1', 'deadline': 'case_deadline_v1'}


class GatewayAdapter:
    """CaseRunner-compatible adapter with no native write endpoint or mount."""

    def __init__(self, client, resource, *, evidence=None, lease_ttl_s=10., probe=None):
        self.client, self.resource = client, resource
        self.evidence = Path(evidence) if evidence else None
        self.lease_ttl_s = lease_ttl_s
        self.keeper = None
        self.episode_id = None
        self.command_ids = []
        self.downloads = {}
        self.downloads_complete = False
        self.ended = False
        self.probe = probe

    def tasks(self, **kwargs):
        row = next(x for x in self.client.resources() if x["resource_id"] == self.resource)
        return [Task.from_dict(x) for x in row["metadata"]["tasks"]]

    def _event(self, event, **details):
        if self.evidence:
            self.evidence.parent.mkdir(parents=True, exist_ok=True)
            with self.evidence.open("a") as stream:
                stream.write(json.dumps({"event": event, "time_ns": time.time_ns(), "episode_id": self.episode_id, **details}) + "\n")

    def _execute(self, capability, arguments, timeout_s):
        with scope(resource_id=self.resource, episode_id=self.episode_id):
            try:
                return self._execute_command(capability, arguments, timeout_s)
            except Exception as exc:
                self._diagnostic(exc, "adapter.execute", cleanup=capability == "simulation.cancel_episode/v1")
                raise

    def _diagnostic(self, exc, stage, *, cleanup=False):
        if self.evidence:
            diagnostic = from_exception(exc, stage=stage, context={"resource_id": self.resource,
                "episode_id": self.episode_id, "command_id": self.command_ids[-1] if self.command_ids else None})
            try:
                self.evidence.parent.mkdir(parents=True, exist_ok=True)
                append_error(self.evidence.parent / "diagnostics.jsonl", diagnostic, cleanup=cleanup)
            except OSError:
                pass

    def _execute_command(self, capability, arguments, timeout_s):
        if self.keeper is None:
            raise ValueError("Harness has no active control lease")
        capabilities = next(x for x in self.client.resources() if x["resource_id"] == self.resource)["capabilities"]
        limit = next(x for x in capabilities if x["id"] == capability)["max_command_validity_s"]
        timeout_s = min(float(timeout_s), limit - 1.)
        request = self.client.build_command(self.keeper.check(), capability, arguments, valid_for_s=timeout_s)
        self.command_ids.append(request["command_id"])
        self._event("command_submit", request=request)
        try:
            self.client.submit(request)
        except OutcomeUnknown:
            self._event("submit_response_lost", command_id=request["command_id"], replayed=False)
            # Query the original identity only. No network failure resubmits a
            # physical command or silently obtains a replacement lease.
        # A lost status response is safe to query again; never replay a command.
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Command deadline reached; query its existing id")
            try:
                result = self.client.wait(request["command_id"], timeout_s=remaining)
                break
            except (TimeoutError, ConnectionError, URLError) as exc:
                self._event("status_query_interrupted", command_id=request["command_id"],
                    error_type=type(exc).__name__, error=str(exc), replayed=False,
                    remaining_s=max(0., deadline-time.monotonic()), traceback=traceback.format_exc())
                # Lease loss and terminal worker failures remain fatal.
                self.keeper.check()
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(.25, max(0., deadline-time.monotonic())))
        detail = result.get("result", {})
        errors = {key: project_error(detail[key]) for key in ("execution_error", "stop_error") if isinstance(detail.get(key), dict)}
        self._event("command_result", command_id=request["command_id"], status=result["status"], reason=result.get("reason"),
            errors=errors, correlation={k: request[k] for k in ("resource_id", "lease_id", "control_epoch", "command_id")})
        if result["status"] != "succeeded":
            diagnostic = errors.get("execution_error") or from_exception(
                SystemError(result.get("reason") or "native_execution_failed", "Command failed", 503),
                stage="gateway.command", context={k: request[k] for k in ("resource_id", "lease_id", "control_epoch", "command_id")})
            raise SystemError("native_execution_failed", "Gateway command did not succeed: " + result["status"], 503,
                diagnostic=diagnostic)
        data = result["result"]["state"]["data"]
        self.ended = data["ended"]
        return data["last_reply"]["payload"]

    def start(self, task, episode_id, *, timeout_s):
        with scope(resource_id=self.resource, episode_id=episode_id):
            try:
                return self._start(task, episode_id, timeout_s=timeout_s)
            except Exception as exc:
                self._diagnostic(exc, "adapter.start")
                raise

    def _start(self, task, episode_id, *, timeout_s):
        if self.keeper is not None or self.episode_id is not None or task not in self.tasks():
            raise ValueError("Harness requires an unused adapter and an unchanged native task")
        keeper = LeaseKeeper(self.client, self.resource, self.lease_ttl_s)
        keeper.__enter__()
        self.keeper = keeper
        self.episode_id = episode_id
        reply = StartResult.from_dict(self._execute("simulation.reset/v1", {"task_id": task.task_id,
            "seed": task.seed, "episode_id": episode_id}, timeout_s))
        if reply.task != task or reply.observation.episode_id != episode_id:
            raise ValueError("Native reset identity differs")
        if self.probe is not None:
            self.probe.reset(reply.observation.data)
        return reply

    def step(self, action, *, timeout_s):
        started = time.monotonic() if self.probe is not None else None
        self._identity(action)
        reply = StepResult.from_dict(self._execute("simulation.robocasa_action/v1", {"episode_id": self.episode_id,
            "action": action.data}, timeout_s))
        if self.probe is None or reply.terminated or reply.truncated or action.data.get("primitive") == "finish":
            return reply
        elapsed = time.monotonic() - started
        step = reply.observation.step_index
        try:
            decision = self.probe.step(action.data, reply.observation.data, step=step, elapsed_s=elapsed)
        except Exception as exc:
            self._event("rollout_probe_disabled", reason=type(exc).__name__, step=step)
            self.probe = None
            return reply
        if decision is None:
            self._event("rollout_probe_unavailable", step=step, reason="missing_initial_state")
            self.probe = None
            return reply
        self._event("rollout_probe_prediction", **decision)
        if decision["mode"] != "early-stop" or not decision["would_stop"]:
            return reply
        stop = EpisodeStop(benchmark=action.benchmark, episode_id=self.episode_id, step_index=step,
            reason="probe_abort")
        terminal = self.stop(stop, timeout_s=max(.001, timeout_s - (time.monotonic() - started)))
        if not terminal.truncated or terminal.termination_reason != "policy_stop":
            raise ValueError("Native simulator did not confirm a probe stop")
        write_json_atomic(self.evidence.parent / "rollout-probe-stop.json", {
            "api": "metaos.robocasa-probe-stop/v1", "episode_id": self.episode_id,
            "command_id": self.command_ids[-1], "reason": "probe_abort", **decision})
        return terminal

    def query(self, request, *, timeout_s):
        self._identity(request)
        raise ValueError("The original RoboCasa Adapter exposes perception as toolkit actions, not BenchmarkQuery")

    def stop(self, request, *, timeout_s):
        self._identity(request)
        return StepResult.from_dict(self._execute("simulation.end_episode/v1", {"episode_id": self.episode_id,
            "reason": request.reason}, timeout_s))

    def finish(self, *, timeout_s):
        return NativeResult.from_dict(self._execute("simulation.finish/v1", {"episode_id": self.episode_id}, timeout_s))

    def _identity(self, request):
        state = self.client.state(self.resource)["data"]
        observation = state["observation"]
        if (request.benchmark != "robocasa365" or request.episode_id != self.episode_id
                or request.episode_id != state["episode_id"] or request.step_index != observation["step_index"]):
            raise ValueError("Agent request differs from current native observation/session")

    def collect_observation(self, observation, channel, *, timeout_s):
        infos = {row["ref"]: row for row in self.client.artifacts(self.resource)}
        for reference in observation.media:
            info = infos.get(reference.ref)
            if (info is None or info["kind"] != "image" or info["episode_id"] != observation.episode_id
                    or info["step_index"] != observation.step_index
                    or (info["sha256"], info["size_bytes"], info["mime_type"]) != (reference.sha256, reference.size_bytes, reference.mime_type)):
                raise ValueError("Observation media identity differs from gateway artifact metadata")
            self._download(info, channel.media_dir.parent)
        channel.verify_observation(observation)

    def _download(self, info, directory):
        if info["episode_id"] != self.episode_id:
            raise ValueError("Artifact belongs to another native session")
        path = Path(directory) / info["ref"]
        if not (self.downloads.get(info["ref"]) == info and path.exists()
                and hashlib.sha256(path.read_bytes()).hexdigest() == info["sha256"]):
            self.client.download(self.resource, info, directory)
        self.downloads[info["ref"]] = info

    def collect_native(self, native, directory, *, timeout_s):
        if native.source is not None:
            matches = [x for x in self.client.artifacts(self.resource) if x["ref"] == native.source
                and x["sha256"] == native.source_sha256 and x["episode_id"] == native.episode_id]
            if len(matches) != 1:
                raise ValueError("Original native score evidence is missing")
            self._download(matches[0], directory)

    def collect_artifacts(self, directory, *, timeout_s):
        for info in self.client.artifacts(self.resource):
            self._download(info, directory)
        self.downloads_complete = True

    @property
    def artifact_records(self):
        return tuple(ArtifactInfo.from_dict(row) for row in self.downloads.values())

    def close(self):
        with scope(resource_id=self.resource, episode_id=self.episode_id):
            try:
                return self._close()
            except Exception as exc:
                self._diagnostic(exc, "adapter.close", cleanup=True)
                raise

    def _close(self):
        if self.keeper is None:
            return
        try:
            if self.episode_id and not self.ended:
                self._execute("simulation.cancel_episode/v1", {"episode_id": self.episode_id}, 5.)
        finally:
            keeper, self.keeper = self.keeper, None
            keeper.__exit__(None, None, None)


def select_task(tasks, task_id, seed):
    matches = [task for task in tasks if task.task_id == task_id and task.seed == seed]
    if len(matches) != 1:
        raise ValueError("Expected exactly one native task for task_id and seed")
    return matches[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Original RoboRSI CaseRunner + external original Agent through the OS")
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--caller", default="operator-a")
    parser.add_argument("--resource", default="environments/robocasa365")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--seed", type=int, required=True, help="Target50 evaluation seed; seed 0 is ICL source only")
    agent_source = parser.add_mutually_exclusive_group(required=True)
    agent_source.add_argument("--agent-url", help="Existing original Agent RPC service, configured with the case media directory")
    agent_source.add_argument("--agent-python", type=Path, help="Launch the original Agent in this independent installed Python")
    parser.add_argument("--agent-config", type=Path, help="Original RoboCasa AgentConfig with pinned local ICL resources and explicit API model")
    parser.add_argument("--agent-version", required=True, help="Verified original Agent/preset content identity")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--run-id", default="metaos-" + uuid.uuid4().hex[:12])
    parser.add_argument("--case-id", default="single-task")
    parser.add_argument("--episode-id", default="episode-" + uuid.uuid4().hex[:12])
    parser.add_argument("--case-timeout", type=float, default=14400.)
    parser.add_argument("--operation-timeout", type=float, default=3590.)
    parser.add_argument("--rollout-probe-spec", type=Path, help="Optional RoboCasa rollout probe HarnessSpec")
    args = parser.parse_args(argv)
    if args.agent_python and not args.agent_config:
        parser.error("--agent-python requires --agent-config")
    if args.agent_url and args.agent_config:
        parser.error("--agent-config requires --agent-python")
    if not all(math.isfinite(value) and value > 0 for value in (args.case_timeout, args.operation_timeout)):
        parser.error("Timeouts must be finite and positive")
    if args.seed < 1:
        parser.error("Target50 evaluation seeds start at 1; seed 0 is reserved for ICL")
    resolved_probe = None
    if args.rollout_probe_spec is not None:
        from .rollout_probe import open_probe, probe_plan
        resolved_probe = probe_plan(args.rollout_probe_spec)
    from roborsi.evaluation.deadline import CaseDeadline
    from roborsi.evaluation.http_agent import HttpAgentLauncher
    from roborsi.evaluation.messages import EvaluationResult, Provenance, ServiceError
    from roborsi.evaluation.runner import CaseRunner
    from roborsi.evaluation.store import ResultStore
    client = Client(args.endpoint, args.credentials, args.caller)
    adapter = GatewayAdapter(client, args.resource)
    task = select_task(adapter.tasks(), args.task_id, args.seed)
    resource = next(x for x in client.resources() if x["resource_id"] == args.resource)
    store = ResultStore(args.store)
    provenance = Provenance(docker_image_digest=resource["metadata"]["native_image"],
        adapter_version="metaos-robocasa-device/0.1.0", agent_version=args.agent_version)
    directory = store.claim(args.run_id, args.case_id, task, provenance, episode_id=args.episode_id)
    adapter.evidence = directory / "gateway-commands.jsonl"
    channel = CaseMediaChannel(directory / "media")
    process, identity = None, None
    deadline = CaseDeadline(args.case_timeout)
    runner_started = False
    components = ExitStack()
    try:
        if resolved_probe is not None:
            adapter.probe = components.enter_context(open_probe(resolved_probe))
        endpoint = args.agent_url
        if args.agent_python:
            from metaos_runtime.process import process_identity
            from roborsi.utils.daemon import pick_free_port
            port = pick_free_port()
            with (directory / "agent-service.log").open("w") as stream:
                # Keep the venv executable path: resolving its symlink selects
                # the base Python and discards the installed Agent environment.
                process = subprocess.Popen([str(args.agent_python.absolute()), "-I", "-B", "-m", "metaos_robocasa_harness.agent_service",
                    "--agent-config", str(args.agent_config.resolve()),
                    "--case-dir", str(directory / "agent"), "--media-dir", str(channel.media_dir), "--port", str(port)],
                    stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT, cwd=directory, start_new_session=True)
            identity = process_identity(process.pid)
            endpoint = f"http://127.0.0.1:{port}"
        with HttpAgentLauncher(endpoint, startup_timeout_s=120.).start(directory, media_dir=channel.media_dir, deadline=deadline) as session:
            runner_started = True
            result = CaseRunner(store).run(args.run_id, args.case_id, args.episode_id, task, provenance,
                session.client, adapter, timeout_s=args.operation_timeout, preclaimed=True, media_channel=channel,
                deadline=deadline)
    except Exception as exc:
        append_error(directory / "diagnostics.jsonl", from_exception(exc,
            stage="agent.run" if runner_started else "agent.start",
            context={"episode_id": args.episode_id, "resource_id": args.resource}))
        if runner_started:
            raise
        failure = ServiceError(code="infrastructure_error", message="Original Agent service failed to start",
            details={"stage": "agent.start", "exception": type(exc).__name__})
        with store.execution(args.run_id, args.case_id, args.episode_id):
            trace = store.start_trace(args.run_id, args.case_id, args.episode_id)
            trace.record(failure, stage="agent.start")
            reference = trace.finish("infrastructure_error", failure)
            result = EvaluationResult(task=task, episode_id=args.episode_id, status="infrastructure_error",
                success=None, score=None, provenance=provenance, error=failure, trace_manifest=reference)
            store.publish(args.run_id, args.case_id, result)
    finally:
        try:
            adapter.close()
        finally:
            try:
                if process is not None:
                    from metaos_runtime.process import terminate
                    outcome = terminate(identity, 5.)
                    process.wait(5)
                    if process.stdin is not None:
                        process.stdin.close()
                    (directory / "agent-process.json").write_text(json.dumps({"identity": identity, "exit_code": process.returncode, **outcome}))
            finally:
                components.close()
    print(json.dumps(result.as_dict(), indent=2))
    return 0 if result.status in {"success", "task_failure"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
