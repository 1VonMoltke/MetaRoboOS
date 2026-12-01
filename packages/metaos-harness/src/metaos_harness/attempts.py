"""Transactional evaluation attempts, independent of any benchmark/runtime.

The ledger records intent before execution. Recovery observes existing resource
identities; opening a ledger never launches, retries or cleans an episode.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import uuid
from metaos_diagnostics import error as diagnostic_error, project_error

from .graph import canonical, digest


TRANSITIONS = {
    "planned": {"waiting", "cleanup_pending"},
    "waiting": {"starting", "cleanup_pending"},
    "starting": {"running", "cleanup_pending"},
    "running": {"scored", "cleanup_pending"},
    "scored": {"cleanup_pending"},
    "cleanup_pending": {"finished"},
    "finished": set(),
}


def probe_aborted(attempt):
    error = attempt["first_error"] or {}
    return (attempt["phase"] == "finished" and attempt["cleanup"] == "confirmed"
            and attempt["score"] is None and error.get("category") == "cancelled"
            and error.get("stage") == "rollout_probe" and error.get("code") == "probe_abort"
            and error.get("evidence") is not None)


def _atomic(path, value):
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class AttemptLedger:
    def __init__(self, root, manifest, cases, *, resume=False):
        self.root = Path(root).resolve()
        self.db = self.lock = None
        manifest, cases = json.loads(canonical(manifest)), json.loads(canonical(cases))
        from .experiments import validate_manifest
        validate_manifest(manifest)
        if not cases or not isinstance(cases, list) or any(not isinstance(c, dict) for c in cases):
            raise ValueError("Campaign cases must be a nonempty list of task identities")
        if len({digest(case) for case in cases}) != len(cases):
            raise ValueError("Campaign has duplicate task identities")
        if manifest.get('api') == 'metaos.campaign-manifest/v2' and manifest['plan']['cases'] != cases:
            raise ValueError('Campaign cases differ from the frozen experiment')
        if resume:
            if not self.root.is_dir():
                raise FileNotFoundError("No campaign to resume")
        else:
            self.root.mkdir(parents=True, exist_ok=False, mode=0o700)
        try:
            for name in ("campaign.lock", "attempts.sqlite3", "campaign.json"):
                if (self.root / name).is_symlink():
                    raise ValueError("Linked campaign state is not allowed")
            self.lock = (self.root / "campaign.lock").open("a+")
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Campaign or its owned launcher is still active") from None
            path = self.root / "attempts.sqlite3"
            if resume and not path.is_file():
                raise ValueError("Campaign transaction database is missing")
            self.db = sqlite3.connect(str(path), timeout=5., isolation_level=None)
            os.chmod(path, 0o600)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            if resume:
                metadata = dict(self.db.execute("SELECT key,value FROM metadata"))
                self.run_id = metadata["run_id"]
                self.manifest = json.loads(metadata["manifest"])
                self.revision = metadata["revision"]
                if (metadata["workspace"] != str(self.root) or self.manifest != manifest
                        or self.revision != digest(manifest)):
                    raise ValueError("Campaign workspace, policy or implementation identity changed")
                if [json.loads(r[0]) for r in self.db.execute("SELECT task FROM cases ORDER BY position")] != cases:
                    raise ValueError("Campaign cases changed")
                self.verify_events()
                self.verify_evidence()
                self.preflight_errors()
                descriptor = json.loads((self.root / "campaign.json").read_text())
                if descriptor != self.descriptor():
                    raise ValueError("Campaign descriptor differs from the transaction database")
            else:
                self.run_id, self.manifest, self.revision = uuid.uuid4().hex, manifest, digest(manifest)
                self._initialize(cases)
                _atomic(self.root / "campaign.json", self.descriptor())
                if self.manifest.get('api') == 'metaos.campaign-manifest/v2':
                    from .experiments import experiment_record
                    _atomic(self.root / 'experiment.json', experiment_record(self))
            self.verify_experiment()
        except BaseException:
            self.close()
            raise

    def descriptor(self):
        return {"api": "metaos.attempt-ledger/v1", "run_id": self.run_id,
            "workspace": str(self.root), "revision": self.revision, "manifest": json.loads(canonical(self.manifest))}

    def verify_experiment(self):
        from .experiments import validate_manifest, experiment_record
        validate_manifest(self.manifest)
        if self.manifest.get('api') == 'metaos.campaign-manifest/v2':
            cases = self.cases()
            if ([c['task'] for c in cases] != self.manifest['plan']['cases']
                    or any(c['case_id'] != digest(c['task']) or c['position'] != i for i, c in enumerate(cases))):
                raise ValueError('Campaign task table differs from the frozen experiment')
            path = self.root / 'experiment.json'
            if path.is_symlink() or json.loads(path.read_text()) != experiment_record(self):
                raise ValueError('Frozen experiment snapshot differs from the ledger')

    def _initialize(self, cases):
        self.db.executescript("""
            CREATE TABLE metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE cases (id TEXT PRIMARY KEY,position INTEGER UNIQUE NOT NULL,task TEXT NOT NULL);
            CREATE TABLE attempts (id TEXT PRIMARY KEY,case_id TEXT NOT NULL REFERENCES cases(id),
                ordinal INTEGER NOT NULL,phase TEXT NOT NULL,revision TEXT NOT NULL,
                score TEXT,cleanup TEXT NOT NULL,cleanup_evidence TEXT,resources TEXT NOT NULL,
                first_error TEXT,cleanup_errors TEXT NOT NULL,UNIQUE(case_id,ordinal));
            CREATE TABLE events (sequence INTEGER PRIMARY KEY,attempt_id TEXT NOT NULL REFERENCES attempts(id),
                record TEXT NOT NULL,sha256 TEXT NOT NULL);
        """)
        with self.transaction():
            self.db.executemany("INSERT INTO metadata VALUES (?,?)", [
                ("run_id", self.run_id), ("workspace", str(self.root)),
                ("revision", self.revision), ("manifest", canonical(self.manifest))])
            self.db.executemany("INSERT INTO cases VALUES (?,?,?)",
                [(digest(task), i, canonical(task)) for i, task in enumerate(cases)])

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @property
    def lock_fd(self):
        return self.lock.fileno()

    def _event(self, attempt_id, kind, **values):
        previous = self.db.execute("SELECT sequence,sha256 FROM events ORDER BY sequence DESC LIMIT 1").fetchone()
        sequence = previous[0] + 1 if previous else 0
        row = {"sequence": sequence, "previous": previous[1] if previous else None,
            "run_id": self.run_id, "attempt_id": attempt_id, "event": kind, "time_ns": time.time_ns(), **values}
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (sequence, attempt_id, canonical(row), digest(row)))

    def verify_events(self):
        previous, sequence = None, 0
        projected = {}
        for raw in self.db.execute("SELECT * FROM events ORDER BY sequence"):
            row = json.loads(raw["record"])
            if (row["sequence"] != sequence or row["previous"] != previous or row["run_id"] != self.run_id
                    or row["attempt_id"] != raw["attempt_id"] or digest(row) != raw["sha256"]):
                raise ValueError("Attempt event chain is inconsistent")
            identifier, kind = row["attempt_id"], row["event"]
            if kind == "planned":
                if identifier in projected or row['revision'] != self.revision:
                    raise ValueError("Attempt has duplicate allocation events")
                projected[identifier] = {"id": identifier, "case_id": row["case_id"], "ordinal": row["ordinal"],
                    "phase": "planned", "revision": row["revision"], "score": None, "cleanup": "unknown", "cleanup_evidence": None,
                    "resources": [], "first_error": None, "cleanup_errors": []}
            elif identifier not in projected:
                raise ValueError("Attempt event has no allocation")
            else:
                state = projected[identifier]
                if kind == "phase":
                    if row["previous_phase"] != state["phase"] or row["phase"] not in TRANSITIONS[state["phase"]]:
                        raise ValueError("Attempt phase history is inconsistent")
                    state["phase"] = row["phase"]
                elif kind == "scored":
                    if state["score"] is not None or state["phase"] not in {"running", "cleanup_pending"}:
                        raise ValueError("Attempt score history is inconsistent")
                    state.update(score=row["score"], phase=row["phase"])
                elif kind == "resources":
                    state["resources"] += [r for r in row["resources"] if r not in state["resources"]]
                elif kind == "execution_error":
                    state["first_error"] = state["first_error"] or row["error"]
                elif kind == "cleanup_error":
                    state["cleanup_errors"].append(row["error"])
                elif kind == "cleanup":
                    state["cleanup"] = row["state"]
                    state["cleanup_evidence"] = row["evidence"]
                else:
                    raise ValueError("Unknown attempt event")
            previous, sequence = raw["sha256"], sequence + 1
        actual = [{k: v for k, v in a.items() if k != "run_dir"} for a in self.attempts()]
        if {a["id"]: a for a in actual} != projected:
            raise ValueError("Attempt state does not match its transactional events")

    def _score_path(self, attempt, value):
        path = Path(value)
        path = path if path.is_absolute() else self.root / path
        run = Path(attempt["run_dir"])
        if (not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(run)
                or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(self.root))):
            raise ValueError("Score evidence must be retained in its own attempt workspace")
        return path.resolve()

    def verify_evidence(self):
        for attempt in self.attempts():
            if attempt["score"] is not None:
                score = attempt["score"]
                path = self._score_path(attempt, score["evidence_path"])
                if hashlib.sha256(path.read_bytes()).hexdigest() != score["evidence_sha256"]:
                    raise ValueError("Accepted score evidence changed")
            if attempt["cleanup_evidence"] is not None:
                evidence = attempt["cleanup_evidence"]
                path = self._score_path(attempt, evidence["path"])
                if hashlib.sha256(path.read_bytes()).hexdigest() != evidence["sha256"]:
                    raise ValueError("Cleanup evidence changed")
        # Include later observations whose error did not replace the first cause.
        for row in self.db.execute("SELECT attempt_id,record FROM events"):
            event = json.loads(row["record"])
            evidence = event.get("error", {}).get("evidence")
            if evidence is not None:
                path = self._score_path(self.get(row["attempt_id"]), evidence["path"])
                if hashlib.sha256(path.read_bytes()).hexdigest() != evidence["sha256"]:
                    raise ValueError("Error evidence changed")

    def cases(self):
        return [{"case_id": r["id"], "position": r["position"], "task": json.loads(r["task"])}
            for r in self.db.execute("SELECT * FROM cases ORDER BY position")]

    def get(self, attempt_id):
        row = self.db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown attempt identity")
        row = dict(row)
        for key in ("score", "resources", "first_error", "cleanup_errors", "cleanup_evidence"):
            row[key] = json.loads(row[key]) if row[key] is not None else None
        row["run_dir"] = str(self.root / "attempts" / attempt_id)
        return row

    def attempts(self):
        return [self.get(row[0]) for row in self.db.execute("SELECT id FROM attempts ORDER BY rowid")]

    def new_attempt(self, case_id):
        self.verify_experiment()
        with self.transaction():
            if not self.db.execute("SELECT 1 FROM cases WHERE id=?", (case_id,)).fetchone():
                raise ValueError("Task does not belong to this campaign")
            if self.db.execute("SELECT 1 FROM attempts WHERE phase!='finished'").fetchone():
                raise RuntimeError("An attempt needs recovery or cleanup before another may start")
            if self.db.execute("SELECT 1 FROM attempts WHERE case_id=? AND score IS NOT NULL", (case_id,)).fetchone():
                raise ValueError("An accepted score already exists; no best-of-retry selection")
            ordinal = self.db.execute("SELECT COUNT(*) FROM attempts WHERE case_id=?", (case_id,)).fetchone()[0] + 1
            identifier = uuid.uuid4().hex
            self.db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,NULL,'unknown',NULL,'[]',NULL,'[]')",
                (identifier, case_id, ordinal, "planned", self.revision))
            self._event(identifier, "planned", case_id=case_id, ordinal=ordinal, revision=self.revision)
        # Intent is durable before the runner may create a workspace or resource.
        return self.get(identifier)

    def transition(self, attempt_id, phase):
        with self.transaction():
            row = self.get(attempt_id)
            if phase not in TRANSITIONS.get(row["phase"], set()):
                raise ValueError("Invalid attempt phase transition")
            if phase == "scored":
                raise ValueError("Use record_score with native evidence")
            if phase == "finished" and (row["cleanup"] != "confirmed" or row["score"] is None and row["first_error"] is None):
                raise ValueError("Finishing requires confirmed cleanup and a score or classified failure")
            self.db.execute("UPDATE attempts SET phase=? WHERE id=?", (phase, attempt_id))
            self._event(attempt_id, "phase", previous_phase=row["phase"], phase=phase)
        return self.get(attempt_id)

    def record_resources(self, attempt_id, resources):
        if not isinstance(resources, list) or any(not isinstance(r, dict) for r in resources):
            raise ValueError("Expected a list of owned resource identities")
        fields = {"kind", "role", "identity", "name", "owner", "image", "container_id",
            "resource_id", "lease_id", "control_epoch", "command_id", "generation"}
        for resource in resources:
            if set(resource) - fields or resource.get("kind") not in {"process", "container", "lease", "command"}:
                raise ValueError("Resource evidence contains unsupported fields")
            required = {"process": {"identity"}, "container": {"name", "owner", "image"},
                "lease": {"resource_id", "lease_id", "control_epoch"},
                "command": {"resource_id", "lease_id", "control_epoch", "command_id"}}[resource["kind"]]
            if not required.issubset(resource) or any(resource[k] is None for k in required):
                raise ValueError("Resource ownership identity is incomplete")
            for key, value in resource.items():
                if key == "identity":
                    if (not isinstance(value, dict) or set(value) != {"pid", "start_ticks", "boot_id"}
                            or type(value["pid"]) is not int or value["pid"] <= 0
                            or not re.fullmatch(r"[0-9]+", str(value["start_ticks"]))
                            or not re.fullmatch(r"[a-f0-9-]{36}", str(value["boot_id"]))):
                        raise ValueError("Expected a complete local process identity")
                elif key in {"control_epoch", "generation"}:
                    if type(value) is not int or value <= 0:
                        raise ValueError("Expected a positive resource generation")
                elif value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", value)):
                    raise ValueError("Expected a bounded resource identifier")
        with self.transaction():
            row = self.get(attempt_id)
            if row["phase"] not in {"starting", "running", "cleanup_pending"}:
                raise ValueError("Resources may only be observed during execution or recovery")
            # Observations accumulate; do not erase the identity needed to find
            # a resource after a launcher or transport failure.
            merged = row["resources"] + [r for r in resources if r not in row["resources"]]
            self.db.execute("UPDATE attempts SET resources=? WHERE id=?", (canonical(merged), attempt_id))
            self._event(attempt_id, "resources", resources=resources)
        return self.get(attempt_id)

    def record_score(self, attempt_id, *, success, evidence_path):
        if type(success) is not bool:
            raise ValueError("Native score success must be boolean")
        path = self._score_path(self.get(attempt_id), evidence_path)
        score = {"success": success, "evidence_path": str(path.relative_to(self.root)),
            "evidence_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        with self.transaction():
            row = self.get(attempt_id)
            if row["score"] is not None:
                if row["score"] != score:
                    raise ValueError("An accepted score is immutable")
                return row
            if row["phase"] not in {"running", "cleanup_pending"}:
                raise ValueError("Score has no running or recovering attempt")
            phase = "scored" if row["phase"] == "running" else "cleanup_pending"
            self.db.execute("UPDATE attempts SET score=?,phase=? WHERE id=?", (canonical(score), phase, attempt_id))
            self._event(attempt_id, "scored", score=score, previous_phase=row["phase"], phase=phase)
        return self.get(attempt_id)

    def record_error(self, attempt_id, *, stage, code, exception=None, cleanup=False,
                     category="infrastructure", retryable=False, diagnostic=None, evidence_path=None):
        # Raw exception messages/tracebacks may contain credentials. Adapters
        # keep those in their own protected diagnostics; the ledger stores codes.
        identifiers = {"stage": stage, "code": code, "exception": exception}
        if (not stage or not code or any(v is not None and
                (not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", v)) for v in identifiers.values())):
            raise ValueError("Expected bounded structured error identifiers")
        if category not in {"infrastructure", "implementation", "agent", "verification", "cancelled"} or type(retryable) is not bool:
            raise ValueError("Expected an explicit failure category and retry decision")
        if retryable and (category != "infrastructure" or cleanup):
            raise ValueError("Only classified execution infrastructure failures may be retried")
        error = {**identifiers, "category": category, "retryable": retryable}
        row = self.get(attempt_id)
        context = {"run_id": self.run_id, "revision": self.revision, "attempt_id": attempt_id, "case_id": row["case_id"]}
        if diagnostic is not None:
            projected = project_error(diagnostic)
            if any(k in projected["correlation"] and projected["correlation"][k] != v for k, v in context.items()):
                raise ValueError("Error belongs to another campaign or attempt")
            if any(projected[k] != error[k] for k in ("stage", "code", "category", "retryable")):
                raise ValueError("Error classification differs from its diagnostic")
            if projected.get("exception") != exception:
                raise ValueError("Error exception differs from its diagnostic")
            projected["correlation"].update(context)
        else:
            projected = diagnostic_error(stage, code, exception=exception, category=category,
                retryable=retryable, context=context)
        error["diagnostic"] = projected
        if evidence_path is not None:
            path = self._score_path(row, evidence_path)
            error["evidence"] = {"path": str(path.relative_to(self.root)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        with self.transaction():
            row = self.get(attempt_id)
            if row["phase"] == "finished":
                raise ValueError("A finished attempt is immutable")
            if cleanup:
                self.db.execute("UPDATE attempts SET cleanup_errors=? WHERE id=?",
                    (canonical([*row["cleanup_errors"], error]), attempt_id))
            elif row["first_error"] is None:
                self.db.execute("UPDATE attempts SET first_error=? WHERE id=?", (canonical(error), attempt_id))
            self._event(attempt_id, "cleanup_error" if cleanup else "execution_error", error=error)
        return self.get(attempt_id)

    def record_preflight_error(self, diagnostic):
        return self._record_preflight(diagnostic)

    def record_preflight_result(self, report, evidence):
        from .preflight import verify_evidence
        retained = verify_evidence(self.root, evidence)
        if retained != report or report['revision'] != self.revision:
            raise ValueError('Preflight report differs from this run')
        return self._record_preflight(report['error'], evidence=evidence,
            status=report['status'], cleanup_confirmed=report['cleanup_confirmed'])

    def _record_preflight(self, diagnostic, **fields):
        value = project_error(diagnostic) if diagnostic is not None else None
        if value is not None:
            value['correlation'].update(run_id=self.run_id, revision=self.revision)
        with self.transaction():
            previous = self._preflight_records()
            record = {"sequence": len(previous), "previous": previous[-1]["sha256"] if previous else None,
                "time_ns": time.time_ns(), "error": value,
                'correlation': {'run_id': self.run_id, 'revision': self.revision}, **fields}
            record["sha256"] = digest(record)
            self.db.execute("INSERT INTO metadata VALUES (?,?)",
                ("preflight_error:" + str(len(previous)), canonical(record)))

    def _preflight_records(self):
        records = [json.loads(row[0]) for row in self.db.execute(
            "SELECT value FROM metadata WHERE key LIKE 'preflight_error:%' ORDER BY rowid")]
        previous = None
        for sequence, record in enumerate(records):
            correlation = (record.get('error') or {}).get('correlation', record.get('correlation', {}))
            if (record["sequence"] != sequence or record["previous"] != previous
                    or digest({k: v for k, v in record.items() if k != "sha256"}) != record["sha256"]
                    or correlation.get("run_id") != self.run_id
                    or correlation.get("revision") != self.revision):
                raise ValueError("Preflight error history is inconsistent")
            if record.get('evidence'):
                from .preflight import verify_evidence
                report = verify_evidence(self.root, record['evidence'])
                if (report['revision'] != self.revision or report['status'] != record.get('status')
                        or report['cleanup_confirmed'] != record.get('cleanup_confirmed')):
                    raise ValueError('Preflight result evidence is inconsistent')
            previous = record["sha256"]
        return records

    def preflight_errors(self):
        return [record["error"] for record in self._preflight_records() if record['error'] is not None]

    def record_cleanup(self, attempt_id, *, confirmed, evidence_path=None):
        if type(confirmed) is not bool:
            raise ValueError("Cleanup confirmation must be boolean")
        with self.transaction():
            row = self.get(attempt_id)
            if row["phase"] != "cleanup_pending":
                raise ValueError("Cleanup must be recorded separately after scoring/execution")
            evidence = None
            if evidence_path is not None:
                path = self._score_path(row, evidence_path)
                evidence = {"path": str(path.relative_to(self.root)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            if confirmed and evidence is None:
                raise ValueError("Confirmed cleanup requires retained evidence")
            state = "confirmed" if confirmed else "failed"
            self.db.execute("UPDATE attempts SET cleanup=?,cleanup_evidence=? WHERE id=?",
                (state, canonical(evidence) if evidence is not None else None, attempt_id))
            self._event(attempt_id, "cleanup", state=state, evidence=evidence)
        return self.get(attempt_id)

    def summary(self, *, status=None):
        self.verify_experiment()
        if status is not None and status not in {"running", "blocked", "completed", "failed", "cancelled", "preflight_failed"}:
            raise ValueError("Unknown campaign status")
        self.verify_evidence()
        attempts = self.attempts()
        scores = [a for a in attempts if a["score"] is not None]
        unresolved = [a for a in attempts if a["phase"] != "finished"]
        report = {"api": "metaos.attempt-summary/v1", "run_id": self.run_id, "revision": self.revision,
            "planned": len(self.cases()), "scored": len(scores), "success": sum(a["score"]["success"] for a in scores),
            "task_failure": sum(not a["score"]["success"] for a in scores),
            "unscored_attempts": sum(a["score"] is None for a in attempts),
            "cleanup_unconfirmed": [a["id"] for a in attempts if a["cleanup"] != "confirmed"],
            "unfinished": [a["id"] for a in unresolved], "attempts": attempts,
            "preflight_errors": self.preflight_errors()}
        report["probe_aborted"] = sum(probe_aborted(attempt) for attempt in attempts)
        report['preflight_checks'] = [{'status': r.get('status', 'preflight_failed'),
            'cleanup_confirmed': r.get('cleanup_confirmed'),
            'evidence_sha256': (r.get('evidence') or {}).get('sha256')} for r in self._preflight_records()]
        if status is not None:
            report["status"] = status
        _atomic(self.root / "summary.json", report)
        return report

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.lock is not None:
            # Do not LOCK_UN: a child launched with pass_fds still owns the same
            # open file description and must retain the exclusion after a crash.
            self.lock.close()
            self.lock = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
