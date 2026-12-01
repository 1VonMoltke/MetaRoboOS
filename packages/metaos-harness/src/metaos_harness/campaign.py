"""Benchmark-independent transactional campaigns.

Executors own execution and observation of their benchmark's resources. This
module owns durable intent, retry policy and the score/cleanup barrier. Neither
opening the component nor planning it launches an episode.
"""
import json
from contextlib import ExitStack
from pathlib import Path
import random
import re

from .attempts import AttemptLedger, probe_aborted
from .campaign_contracts import (AttemptContext, AttemptObservation, CampaignAPI, CleanupEvidence,
    ExecutionError, ExecutorAPI, ScoreEvidence)
from .graph import Descriptor, Provider, canonical, digest
from .experiments import build_manifest


CONFIG_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    "count": {"oneOf": [{"type": "integer", "minimum": 1}, {"const": "all"}]},
    "selection": {"enum": ["first", "random"]},
    "selection_seed": {"type": "integer", "minimum": 0, "maximum": 2**32 - 1},
    "infra_retries": {"type": "integer", "minimum": 0, "maximum": 5}}}


def _copy(value):
    return json.loads(canonical(value))


class Campaign:
    def __init__(self, config, bindings, runtime):
        from jsonschema import Draft202012Validator
        Draft202012Validator(CONFIG_SCHEMA).validate(config)
        self.config = {"count": "all", "selection": "first", "selection_seed": 0,
                       "infra_retries": 0, **_copy(config)}
        self.executor = bindings["executor"]
        if not isinstance(self.executor, ExecutorAPI):
            raise TypeError("Executor does not implement metaos.campaign.executor/v1")
        self.runtime = dict(runtime)
        self.expected = self._inputs()

    def _inputs(self):
        identity, cases = _copy(self.executor.identity()), _copy(self.executor.cases())
        if not isinstance(identity, dict) or not identity:
            raise ValueError("Executor must declare its public implementation and input identity")
        if (not isinstance(cases, list) or not cases or any(not isinstance(c, dict) or not c for c in cases)
                or len({digest(c) for c in cases}) != len(cases)):
            raise ValueError("Executor must supply unique, nonempty ordered task identities")
        return {"identity": identity, "cases": cases}

    def _assert_inputs(self):
        if self._inputs() != self.expected:
            raise ValueError("Executor inputs or task catalog changed; build a new campaign revision")

    def plan(self):
        self._assert_inputs()
        cases = _copy(self.expected["cases"])
        count = self.config["count"]
        count = len(cases) if count == "all" else count
        if count > len(cases):
            raise ValueError("Requested count exceeds the executor's allowed task catalog")
        if self.config["selection"] == "random":
            # Sample positions, preserving the panel's declared execution order.
            positions = set(random.Random(self.config["selection_seed"]).sample(range(len(cases)), count))
            cases = [c for i, c in enumerate(cases) if i in positions]
        else:
            cases = cases[:count]
        return {"api": "metaos.campaign-plan/v1", "executor": _copy(self.expected["identity"]),
            "catalog_sha256": digest(self.expected["cases"]), "cases": cases, "policy": _copy(self.config)}

    def _context(self, ledger, row):
        task = next(c["task"] for c in ledger.cases() if c["case_id"] == row["case_id"])
        return AttemptContext(ledger.run_id, ledger.revision, row["id"], row["case_id"], row["ordinal"],
            _copy(task), Path(row["run_dir"]), row["phase"], tuple(_copy(row["resources"])))

    @staticmethod
    def _error(ledger, identifier, error, *, cleanup=False):
        if not isinstance(error, ExecutionError):
            raise TypeError("Executor errors must be structured ExecutionError values")
        ledger.record_error(identifier, stage=error.stage, code=error.code,
            category=error.category, retryable=error.retryable, exception=error.exception, cleanup=cleanup,
            diagnostic=error.diagnostic, evidence_path=error.evidence_path)

    def _observe(self, ledger, identifier, observation):
        if not isinstance(observation, AttemptObservation):
            raise TypeError("Executor must return an AttemptObservation")
        row = ledger.get(identifier)
        if row["phase"] in {"starting", "scored"}:
            # Recovery may discover a score before a launcher published running.
            # Existing scored attempts already crossed the scoring boundary.
            ledger.transition(identifier, "cleanup_pending")
        if observation.resources:
            ledger.record_resources(identifier, list(observation.resources))
        if observation.score is not None:
            if not isinstance(observation.score, ScoreEvidence):
                raise TypeError("Expected independent native ScoreEvidence")
            ledger.record_score(identifier, success=observation.score.success,
                evidence_path=observation.score.path)
        if ledger.get(identifier)["phase"] != "cleanup_pending":
            ledger.transition(identifier, "cleanup_pending")
        if observation.error is not None:
            self._error(ledger, identifier, observation.error)
        row = ledger.get(identifier)
        if row["score"] is None and row["first_error"] is None:
            self._error(ledger, identifier, ExecutionError("reconcile", "outcome_unknown"))
        for error in observation.cleanup_errors:
            self._error(ledger, identifier, error, cleanup=True)
        cleanup = observation.cleanup
        if cleanup is not None and not isinstance(cleanup, CleanupEvidence):
            raise TypeError("Expected independent CleanupEvidence")
        ledger.record_cleanup(identifier, confirmed=False if cleanup is None else cleanup.confirmed,
            evidence_path=None if cleanup is None else cleanup.path)
        if ledger.get(identifier)["cleanup"] == "confirmed":
            ledger.transition(identifier, "finished")

    def _reconcile(self, ledger, identifier):
        self._assert_inputs()
        try:
            observation = self.executor.reconcile(self._context(ledger, ledger.get(identifier)))
        except Exception as exc:
            # A failed observation is not proof that a process/container stopped.
            observation = AttemptObservation(cleanup_errors=(ExecutionError("reconcile", "observation_failed",
                category="verification", exception=type(exc).__name__),))
        self._observe(ledger, identifier, observation)

    def _execute(self, ledger, identifier):
        self._assert_inputs()
        if ledger.get(identifier)["phase"] == "planned":
            ledger.transition(identifier, "waiting")
        ledger.transition(identifier, "starting")
        ledger.summary(status="running")

        def started(resources):
            if not resources:
                raise ValueError("Launch acknowledgement requires owned resource identities")
            # Both writes precede returning control to the executor. An unknown
            # interval between them remains starting and requires reconciliation.
            ledger.record_resources(identifier, resources)
            ledger.transition(identifier, "running")
            ledger.summary(status="running")

        cancelled = False
        try:
            observation = self.executor.execute(self._context(ledger, ledger.get(identifier)),
                lock_fd=ledger.lock_fd, started=started)
        except (KeyboardInterrupt, SystemExit):
            cancelled = True
            self._error(ledger, identifier, ExecutionError("execute", "interrupted", category="cancelled"))
            self._reconcile(ledger, identifier)
        except Exception as exc:
            # Unexpected implementation exceptions are never automatically retried.
            self._error(ledger, identifier, ExecutionError("execute", "executor_exception",
                category="implementation", exception=type(exc).__name__))
            self._reconcile(ledger, identifier)
        else:
            self._observe(ledger, identifier, observation)
        return cancelled

    def manifest(self):
        plan = self.plan()
        fingerprint = self.runtime.get("fingerprint")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError("Campaign execution requires the verified Harness lock fingerprint")
        return build_manifest(plan, fingerprint, self.runtime.get("harness_lock"))

    def run(self, *, resume=False):
        manifest = self.manifest()
        plan = manifest['plan']
        if not self.runtime.get("run_dir"):
            raise ValueError("Campaign execution requires its own output directory")
        output = Path(self.runtime["run_dir"]).absolute()
        with AttemptLedger(output, manifest, plan["cases"], resume=resume) as ledger, ExitStack() as runtime:
            # Reconcile launched attempts before even testing new-run prerequisites:
            # a missing API key must not erase an already accepted native score.
            for row in ledger.attempts():
                if row["phase"] not in {"finished", "planned", "waiting"}:
                    self._reconcile(ledger, row["id"])
                    if ledger.get(row["id"])["phase"] != "finished":
                        return ledger.summary(status="blocked")
            execution_scope = getattr(self.executor, "execution_scope", None)
            if execution_scope is not None:
                runtime.enter_context(execution_scope())
            completed = {a["case_id"] for a in ledger.attempts()
                         if a["score"] is not None or probe_aborted(a)}
            if all(c["case_id"] in completed for c in ledger.cases()):
                return ledger.summary(status="completed")
            if any(r.get('cleanup_confirmed') is False for r in ledger._preflight_records()):
                return ledger.summary(status='blocked')
            from .preflight import perform
            checked, evidence = perform(self.executor, output, manifest, self._assert_inputs, lock_fd=ledger.lock_fd)
            ledger.record_preflight_result(checked, evidence)
            if checked['status'] != 'preflight_passed':
                return ledger.summary(status=checked['status'])
            for case in ledger.cases():
                while True:
                    attempts = [a for a in ledger.attempts() if a["case_id"] == case["case_id"]]
                    if any(a["score"] is not None or probe_aborted(a) for a in attempts):
                        break
                    previous = attempts[-1] if attempts else None
                    if previous and previous["phase"] == "finished":
                        error = previous["first_error"] or {}
                        if (error.get("category") != "infrastructure" or error.get("retryable") is not True
                                or len(attempts) > self.config["infra_retries"]):
                            return ledger.summary(status="failed")
                    attempt = (previous if previous and previous["phase"] in {"planned", "waiting"}
                               else ledger.new_attempt(case["case_id"]))
                    if self._execute(ledger, attempt["id"]):
                        return ledger.summary(status="cancelled")
                    if ledger.get(attempt["id"])["phase"] != "finished":
                        return ledger.summary(status="blocked")
            runtime.close()
            return ledger.summary(status="completed")

    def preflight(self):
        import fcntl
        from .preflight import perform
        manifest = self.manifest()
        output = Path(self.runtime['run_dir']).absolute()
        if any(p.is_symlink() for p in (output, *output.parents)):
            raise ValueError('Use a new ordinary preflight output directory')
        output.mkdir(parents=True, exist_ok=False, mode=0o700)
        with (output / 'preflight.lock').open('x+b') as lock:
            import os
            os.chmod(output / 'preflight.lock', 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result, evidence = perform(self.executor, output, manifest, self._assert_inputs, lock_fd=lock.fileno())
        return {**result, 'output': str(output), 'evidence': evidence}


def campaign():
    return Provider(Descriptor("campaign.transactional", "0.1.0", "metaos.campaign/v1",
        requires={"executor": "metaos.campaign.executor/v1"}, config_schema=CONFIG_SCHEMA,
        semantics={"attempts": "transactional", "score_cleanup": "independent",
                   "unknown_execution": "observe_only"}, implementation_distributions=("metaos-diagnostics",)), Campaign)
