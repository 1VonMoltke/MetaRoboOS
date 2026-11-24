"""Read failure evidence after an episode; no resource startup or action replay."""
import json
import sqlite3

from metaos_diagnostics import error, project_error
from metaos_harness.campaign_contracts import ExecutionError
from .evidence import read, retained, sha, snapshot

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024


def failure(attempt, fallback=None, result_path=None):
    root = attempt.directory
    context = {"run_id": attempt.run_id, "revision": attempt.revision,
        "attempt_id": attempt.attempt_id, "case_id": attempt.case_id}
    sources, execution, cleanup = {}, [], []

    def confined(path):
        path = retained(root, path.relative_to(root))
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("diagnostic_scan_limit")
        sources[str(path.relative_to(root))] = sha(path)
        return path

    def observe(value, *, stopping=False):
        value = project_error(value)
        if any(k in value["correlation"] and value["correlation"][k] != v for k, v in context.items()):
            raise ValueError("diagnostic_attempt_identity_changed")
        value["correlation"].update(context)
        target = cleanup if stopping else execution
        if value not in target:
            target.append(value)

    # Worker commit precedes native stop. Read the existing DB without opening
    # Gateway/Store (constructing Store would rewrite unfinished commands).
    for path in sorted(root.glob("run/managed/instances/*/runtime/state.sqlite3")):
        path = confined(path)
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            db.execute("PRAGMA query_only=ON")
            for length, raw in db.execute("SELECT length(record),record FROM commands ORDER BY rowid"):
                if length > MAX_LINE_BYTES:
                    raise ValueError("diagnostic_scan_limit")
                command = json.loads(raw)
                detail = command.get("result", {})
                for name in ("execution_error", "stop_error", "persistence_error"):
                    if isinstance(detail.get(name), dict):
                        value = project_error(detail[name])
                        for key in ("command_id", "resource_id"):
                            value["correlation"][key] = command[key]
                        observe(value, stopping=name != "execution_error" or command.get("capability") == "simulation.cancel_episode/v1")
        finally:
            db.close()
        for suffix in ("-wal",):
            member = path.with_name(path.name + suffix)
            if member.is_file():
                confined(member)

    paths = sorted({*root.glob("run/results/*/single-task/diagnostics.jsonl"),
        *root.glob("run/connections/*/diagnostics.jsonl"),
        *root.glob("run/storage/*/diagnostics.jsonl"),
        *root.glob("run/managed/instances/*/runtime/diagnostics.jsonl"),
        *root.glob("run/managed/instances/*/runtime/components/*/native-*/diagnostics.jsonl")})
    events = []
    for path in paths:
        with confined(path).open("rb") as stream:
            while True:
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    raise ValueError("diagnostic_scan_limit")
                event = json.loads(line)
                if (event.get("api") != "metaos.diagnostic-event/v1" or type(event.get("time_ns")) is not int
                        or event.get("event") not in {"execution_error", "cleanup_error"}):
                    raise ValueError("invalid_diagnostic_event")
                events.append(event)
    for event in sorted(events, key=lambda row: row["time_ns"]):
        observe(event["error"], stopping=event["event"] == "cleanup_error")

    for path in sorted(root.glob("run/results/*/single-task/gateway-commands.jsonl")):
        with confined(path).open("rb") as stream:
            while True:
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    raise ValueError("diagnostic_scan_limit")
                row = json.loads(line)
                if row.get("event") == "command_result":
                    for name, value in row.get("errors", {}).items():
                        if name in {"execution_error", "stop_error"}:
                            observe(value, stopping=name == "stop_error")

    if result_path is not None:
        result = read(confined(result_path))
        native = result.get("error") or {}
        details = native.get("details") or {}
        task = result.get("task", {})
        if (task.get("task_id") != attempt.task["task_id"] or task.get("seed") != attempt.task["seed"]
                or task.get("native", {}).get("split") != attempt.task["split"]):
            raise ValueError("diagnostic_task_identity_changed")
        if (fallback is not None and fallback.category == "agent" and execution
                and execution[0]["stage"] in {"model.connection","storage.guard"}):
            outer = root / "run/run.json"
            launch = read(confined(outer)) if outer.is_file() else {}
            if launch.get("execution_error", {}).get("stage") not in {"service.readiness", "service.run"}:
                # A connection can fail later while an unrelated Agent error is
                # being cleaned up. Retain it as evidence, not proof of cause.
                execution.insert(0, error(details.get("stage", fallback.stage), native.get("code", fallback.code),
                    exception=details.get("exception"), category=fallback.category, retryable=False))
        if not execution and fallback is not None:
            observe(error(details.get("stage", fallback.stage), native.get("code", fallback.code),
                exception=details.get("exception"), category=fallback.category, retryable=fallback.retryable))
    if not execution and fallback is not None:
        # Local composer failures may occur before any Harness/Worker journal.
        outer = root / "run/run.json"
        value = read(confined(outer)) if outer.is_file() else {}
        if isinstance(value.get("execution_error"), dict):
            observe(value["execution_error"])
        else:
            observe(error(fallback.stage, fallback.code, exception=value.get("error_type", fallback.exception),
                category=fallback.category, retryable=fallback.retryable))
    if not execution and not cleanup:
        return None, ()
    primary = execution[0] if execution else None
    # The executor decides retry eligibility, never a remote error payload.
    if primary is not None:
        # A dedicated terminal resource event is independent infrastructure
        # evidence. Transient probe observations never enter this journal.
        resource_error = primary["stage"] in {"model.connection","storage.guard"}
        primary.update(category=primary["category"] if resource_error or fallback is None else fallback.category,
            retryable=primary["retryable"] if resource_error else fallback.retryable if fallback is not None else False)
    report = {"api": "metaos.failure-audit/v1", **context, "first_error": primary,
        "execution_observations": execution, "cleanup_errors": cleanup, "sources": sources}
    path = snapshot(root / "audits", "error", report)

    def contract(value):
        return ExecutionError(value["stage"], value["code"], category=value["category"],
            retryable=value["retryable"], exception=value.get("exception"), diagnostic=value, evidence_path=path)
    return contract(primary) if primary is not None else None, tuple(contract({**value, "retryable": False}) for value in cleanup)
