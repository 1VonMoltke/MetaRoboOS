"""Offline, allowlisted campaign diagnostics; no providers or resource actions."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3

from metaos_diagnostics import identifier, project_error
from .attempts import AttemptLedger
from .graph import canonical, digest


def _resource(value):
    result = {}
    for key in ("kind", "role", "name", "owner", "image", "container_id", "resource_id", "lease_id", "command_id"):
        if identifier(value.get(key)):
            result[key] = value[key]
    for key in ("control_epoch", "generation"):
        if type(value.get(key)) is int and value[key] > 0:
            result[key] = value[key]
    identity = value.get("identity")
    if isinstance(identity, dict):
        result["identity"] = {k: identity[k] for k in ("pid", "start_ticks", "boot_id") if k in identity}
    return result


def _error(value, context):
    if value is None:
        return None
    result = project_error(value.get("diagnostic") or value)
    result["correlation"].update(context)
    evidence = value.get("evidence")
    if evidence:
        result["evidence_sha256"] = evidence["sha256"]
    return result


def export_campaign(root, output):
    """Acquire the existing lock, validate SQLite history/evidence, project JSON.

    Does not resume/open a campaign, import an executor, contact a service or
    inspect/delete a resource. Refuses active launchers and never trusts summary.
    Resource identities are last recorded observations, not a current liveness
    check. No raw files, tasks, manifests, paths, requests or messages are copied.
    """
    root, output = Path(root).absolute(), Path(output).absolute()
    if any(p.is_symlink() for p in (root, *root.parents)) or output.is_relative_to(root):
        raise ValueError("Use an ordinary campaign directory and an external export path")
    for name in ("campaign.lock", "campaign.json", "attempts.sqlite3"):
        if (root / name).is_symlink() or not (root / name).is_file():
            raise ValueError("Campaign evidence is missing or linked")
    with (root / "campaign.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Campaign or its owned launcher is still active") from None
        ledger = object.__new__(AttemptLedger)
        ledger.root, ledger.lock = root, None
        ledger.db = sqlite3.connect((root / "attempts.sqlite3").as_uri() + "?mode=ro", uri=True)
        ledger.db.row_factory = sqlite3.Row
        try:
            ledger.db.execute("PRAGMA query_only=ON")
            ledger.db.execute("BEGIN")
            metadata = dict(ledger.db.execute("SELECT key,value FROM metadata"))
            ledger.run_id, ledger.revision = metadata["run_id"], metadata["revision"]
            ledger.manifest = json.loads(metadata["manifest"])
            if (metadata["workspace"] != str(root) or ledger.revision != digest(ledger.manifest)
                    or json.loads((root / "campaign.json").read_text()) != ledger.descriptor()):
                raise ValueError("Campaign identity differs")
            ledger.verify_experiment()
            ledger.verify_events()
            ledger.verify_evidence()
            rows = ledger.attempts()
            attempts = []
            for row in rows:
                context = {"run_id": ledger.run_id, "revision": ledger.revision,
                    "attempt_id": row["id"], "case_id": row["case_id"]}
                score = row["score"]
                attempts.append({"attempt_id": row["id"], "case_id": row["case_id"], "ordinal": row["ordinal"],
                    "phase": row["phase"], "score": None if score is None else {
                        "success": score["success"], "evidence_sha256": score["evidence_sha256"]},
                    "cleanup": row["cleanup"], "cleanup_evidence_sha256": (row["cleanup_evidence"] or {}).get("sha256"),
                    "first_error": _error(row["first_error"], context),
                    "cleanup_errors": [_error(e, context) for e in row["cleanup_errors"]],
                    "resources": [_resource(r) for r in row["resources"]]})
            head = ledger.db.execute("SELECT sha256 FROM events ORDER BY sequence DESC LIMIT 1").fetchone()
            timeline = []
            for record, checksum in ledger.db.execute("SELECT record,sha256 FROM events ORDER BY sequence"):
                event = json.loads(record)
                item = {key: event[key] for key in ("sequence", "attempt_id", "event", "time_ns")}
                item["sha256"] = checksum
                if "phase" in event:
                    item["phase"] = event["phase"]
                if "error" in event:
                    item["error"] = _error(event["error"], {"run_id": ledger.run_id, "revision": ledger.revision,
                        "attempt_id": event["attempt_id"]})
                timeline.append(item)
            preflights = ledger._preflight_records()
            report = {"api": "metaos.diagnostic-export/v1", "run_id": ledger.run_id, "revision": ledger.revision,
                "source_validation": "event_chain_and_retained_evidence_hashes", "event_chain_head": head[0] if head else None,
                "resource_observations": "historical_not_live", "attempts": attempts,
                "timeline": timeline, "timeline_clock": "ledger_recorded_wall_time_ns",
                "preflight_chain_head": preflights[-1]["sha256"] if preflights else None,
                "preflight_errors": [project_error(row["error"]) for row in preflights if row['error'] is not None],
                'preflight_checks': [{'status': r.get('status', 'preflight_failed'),
                    'cleanup_confirmed': r.get('cleanup_confirmed'),
                    'evidence_sha256': (r.get('evidence') or {}).get('sha256')} for r in preflights]}
        finally:
            ledger.close()
    report["fingerprint"] = digest(report)
    # Exclusive creation: do not overwrite an earlier diagnostic or source file.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(canonical(report) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return {"api": report["api"], "output": str(output), "fingerprint": report["fingerprint"],
        "attempts": len(attempts), "providers_opened": False, "resource_actions": False}
