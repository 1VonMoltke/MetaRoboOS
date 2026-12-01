"""Read-only native RoboCasa score validation, independent of cleanup success."""
import json
import math
from pathlib import Path
from .evidence import read, retained, sha


class ScoreAuditError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise ScoreAuditError(code)


def audit_probe_stop(directory, score_report, probe_spec):
    path = retained(directory, "rollout-probe-stop.json")
    stop = read(path)
    score = read(retained(directory, "native/score.json"))
    result = read(retained(directory, "result.json"))
    logit, threshold = stop["failure_logit"], stop["threshold_logit"]
    require(probe_spec is not None and stop["api"] == "metaos.robocasa-probe-stop/v1"
            and stop["episode_id"] == result["episode_id"] and stop["reason"] == "probe_abort"
            and stop["mode"] == "early-stop" and stop["would_stop"] is True
            and type(stop["step"]) is int and 2 <= stop["step"] == score["actions"]
            and score["termination_reason"] == "policy_stop"
            and all(type(x) in (int, float) and math.isfinite(x) for x in (logit, threshold))
            and logit > threshold, "probe_stop_evidence_invalid")
    events_path = retained(directory, "gateway-commands.jsonl")
    submitted = confirmed = False
    with events_path.open() as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("episode_id") != stop["episode_id"]:
                continue
            if event["event"] == "command_submit":
                command = event["request"]
                if command["command_id"] == stop["command_id"]:
                    submitted = (command["capability"] == "simulation.end_episode/v1"
                                 and command["arguments"].get("reason") == "probe_abort")
            elif event["event"] == "command_result" and event["command_id"] == stop["command_id"]:
                confirmed = submitted and event["status"] == "succeeded"
    require(confirmed, "probe_stop_command_unconfirmed")
    return {**score_report, "probe_stop": stop, "files": {**score_report["files"],
        "rollout-probe-stop.json": sha(path), "gateway-commands.jsonl": sha(events_path)}}


def audit_score(directory, task, *, image, agent_sha256, icl):
    """Return a safe hash index; never change source files or inspect credentials.

    score.json names the native protocol and task; state.success is the native
    success source. A valid task failure is scored exactly like a valid success.
    This is a protocol/evidence audit, not a fresh model execution.
    """
    directory = Path(directory).resolve()
    files = {}
    def file(name, *, expected_sha=None, expected_size=None):
        path = retained(directory, name)
        checksum = sha(path)
        require(expected_sha is None or checksum == expected_sha, "artifact_hash_mismatch")
        require(expected_size is None or path.stat().st_size == expected_size, "artifact_size_mismatch")
        files[str(path.relative_to(directory))] = checksum
        return path
    result = read(file("result.json"))
    success = result.get("success")
    require(type(success) is bool and result.get("status") == ("success" if success else "task_failure")
            and type(result.get("score")) in (float, int) and result["score"] == float(success), "unscored_result")
    native = {"protocol": "robocasa-harness-vla-v1", "environment_split": "target", "split": task["split"]}
    actual = result.get("task", {})
    require(actual.get("benchmark") == "robocasa365" and actual.get("task_id") == task["task_id"]
            and type(actual.get("seed")) is int and actual["seed"] == task["seed"]
            and all(actual.get("native", {}).get(k) == v for k, v in native.items()), "task_identity_mismatch")
    provenance = result.get("provenance", {})
    require(provenance.get("docker_image_digest") == image and provenance.get("agent_version") ==
            "robocasa-config-sha256:" + agent_sha256, "implementation_identity_mismatch")
    require(result.get("native_score_source") == "native/score.json", "native_score_reference_mismatch")
    score = read(file("native/score.json", expected_sha=result.get("native_score_sha256")))
    require(isinstance(result.get("native_score_sha256"), str), "missing_native_score_hash")
    require(type(score.get("seed")) is int and (score.get("task"), score.get("seed"), score.get("split")) ==
            (task["task_id"], task["seed"], task["split"])
            and all(score.get(k) == v for k, v in native.items() if k != "split")
            and score.get("success_source") == "state.success", "native_protocol_mismatch")
    states = read(file("native/records/states.json"))
    steps = states.get("steps")
    require(isinstance(steps, list) and bool(steps), "missing_native_states")
    require(any(s.get("extras", {}).get("success") is True for s in steps) == success,
            "native_success_disagrees")
    require(result.get("trace_manifest") == "runner_trace/manifest.json", "runner_trace_reference_mismatch")
    trace = read(file("runner_trace/manifest.json"))
    require(trace.get("format") == "roborsi_case_trace" and trace.get("complete") is True
            and trace.get("status") == result["status"] and trace.get("task") == actual
            and trace.get("episode_id") == result.get("episode_id"), "runner_trace_identity_mismatch")
    events = trace.get("events", {})
    require(bool(events.get("sha256")) and type(events.get("size_bytes")) is int, "runner_events_missing_hash")
    file(events.get("ref", ""), expected_sha=events["sha256"], expected_size=events["size_bytes"])
    llm = file("agent/llm_requests.jsonl")
    require(llm.stat().st_size > 0, "missing_model_requests")
    config = read(file("agent/agent-config.json"))
    require(config.get("config_sha256") == agent_sha256
            and config.get("factory") == "robots.robocasa.model_eval_agent:make_agent", "agent_config_mismatch")
    context = read(file("agent/icl-evidence.json"))
    require(all(context.get(k) == v for k, v in icl.items()) and context.get("task_id") == task["task_id"]
            and context.get("case_key") == f"{task['split']}/{task['task_id']}_s{task['seed']}"
            and context.get("source_seed") == 0, "icl_identity_mismatch")
    agent_trace = read(file("agent/trace/manifest.json"))
    media = agent_trace.get("media")
    require(agent_trace.get("complete") is True and isinstance(media, list) and bool(media), "agent_trace_incomplete")
    for item in media:
        require(item.get("status") == "ready" and bool(item.get("sha256"))
                and type(item.get("size_bytes")) is int, "agent_media_incomplete")
        file("agent/" + item["artifact_ref"], expected_sha=item["sha256"], expected_size=item["size_bytes"])
    artifacts = result.get("benchmark_artifacts")
    require(isinstance(artifacts, list) and bool(artifacts), "missing_benchmark_artifacts")
    for item in artifacts:
        require(item.get("episode_id") == result["episode_id"] and bool(item.get("sha256"))
                and type(item.get("size_bytes")) is int, "artifact_identity_mismatch")
        file(item["ref"], expected_sha=item["sha256"], expected_size=item["size_bytes"])
    return {"api": "metaos.robocasa-score-audit/v1", "task": task, "success": success,
        "source_directory": str(directory.resolve()),
        "image": image, "agent_config_sha256": agent_sha256, "icl": context,
        "files": files, "model_request_bytes": llm.stat().st_size}
