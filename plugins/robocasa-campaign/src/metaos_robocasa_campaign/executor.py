"""Compose one isolated RoboCasa episode per transactional attempt."""
import ast
import errno
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sqlite3
import sys

from metaos_harness.campaign_contracts import (AttemptObservation, CleanupEvidence,
    ExecutionError, ScoreEvidence)
from metaos_harness.graph import Descriptor, Provider, canonical, digest
from metaos_runtime.process import process_identity
from metaos_diagnostics import CONTEXT_ENV, error as diagnostic_error, from_exception, project_error
from metaos_contracts import SystemError

from .audit import audit_score
from .evidence import durable, read, retained, sha, snapshot
from .panel import load as load_panel
from .resources import observe, process
from .diagnostics import failure


CONFIG_SCHEMA = {"type": "object", "additionalProperties": False,
    "required": ["template_bundle", "composer", "panel", "agent_config_sha256"], "properties": {
        **{k: {"type": "string", "minLength": 1} for k in ("template_bundle", "composer", "panel")},
        "agent_config_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
        "timeout_s": {"type": "integer", "minimum": 1, "maximum": 86400}}}


def _copy(value):
    return json.loads(canonical(value))


def inputs(config):
    bundle_dir = Path(config["template_bundle"])
    bundle = read(bundle_dir / "bundle.json")
    if (bundle.get("api") != "metaos.local-bundle/v1" or
            digest({k: v for k, v in bundle.items() if k != "fingerprint"}) != bundle.get("fingerprint")):
        raise ValueError("Template bundle identity differs")
    app = bundle["components"][bundle["application"]]
    context_alias = app["bindings"]["context"]
    context = bundle["components"][context_alias]
    if ("robocasa.context/v1" not in context["descriptor"].get("provides", [])
            or context["descriptor"]["outputs"].get("config") != "{self.paths.source}/agent.json"
            or "OPENAI_API_KEY" not in app["descriptor"].get("env", [])):
        raise ValueError("Use a prepared RoboCasa context and credential-bound application")
    source = Path(context["paths"]["source"]["path"])
    system = bundle["system_plan"]["lock"]["spec"]
    devices = [n["config"] for n in system["components"].values()
               if n["component"] == "environment.robocasa_device"]
    if len(devices) != 1 or len(system["components"]) != 1:
        raise ValueError("Template must contain one native RoboCasa device")
    device = devices[0]
    if read(bundle_dir / "system.lock.json") != bundle["system_plan"]["lock"]:
        raise ValueError("Template OS lock differs")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", device["image"]):
        raise ValueError("Native image must be immutable")
    host = device.get("docker_host")
    if host is not None and not host.startswith("unix:///"):
        raise ValueError("Only local Docker transports are supported")
    catalog_path = retained(source, "robots/robocasa/eval/target50.json")
    cases = load_panel(config["panel"], read(catalog_path))
    if device.get("cells", "all") == "seed1" and any(c["seed"] != 1 for c in cases):
        raise ValueError("Panel exceeds the template's native seed allowlist")
    model_source = retained(source, "robots/robocasa/model_eval_agent.py")
    constants = {}
    for node in ast.parse(model_source.read_text()).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"PACKAGE_REVISION", "CHECKSUMS_SHA256"}:
                    constants[target.id] = ast.literal_eval(node.value)
    revision, checksums = constants.get("PACKAGE_REVISION"), constants.get("CHECKSUMS_SHA256")
    if not (re.fullmatch(r"[a-f0-9]{40}", str(revision)) and re.fullmatch(r"[a-f0-9]{64}", str(checksums))):
        raise ValueError("Missing native ICL release identity")
    index = read(retained(source, "icl/knowledge_packages.json"))
    if sha(retained(source, "icl/MANIFEST.sha256")) != checksums:
        raise ValueError("ICL release checksum manifest changed")
    paths = [bundle_dir / "bundle.json", bundle_dir / "system.lock.json", Path(config["composer"]),
             Path(config["panel"]), catalog_path, model_source]
    connections = {}
    for alias, node in bundle["components"].items():
        desc = node["descriptor"]
        if "metaos.model-connection/v1" not in desc.get("provides", []):
            continue
        declaration = read(Path(node["paths"]["config"]["path"]))
        llm = read(retained(source, "agent.json")).get("runtime", {}).get("llm", {})
        system_node = bundle["components"][bundle["system"]]
        if (desc.get("kind") != "service" or declaration.get("api") != "metaos.model-connection/v1"
                or declaration.get("api_key_env") != "OPENAI_API_KEY"
                or declaration.get("endpoint") != llm.get("base_url", "").rstrip("/")
                or declaration.get("model") != llm.get("model")
                or desc.get("outputs", {}).get("connection_fingerprint") != digest(declaration)
                or not any(target == alias and system_node["descriptor"]["requires"][port] == "metaos.model-connection/v1"
                    for port, target in system_node["bindings"].items())
                or not any(target == alias and app["descriptor"]["requires"][port] == "model.chat/v1"
                    for port, target in app["bindings"].items())):
            raise ValueError("Connection differs from the native model or startup dependency")
        connections[alias] = {"config_fingerprint": digest(declaration),
            "model": declaration["model"], "endpoint": declaration["endpoint"]}
    return {"bundle_fingerprint": bundle["fingerprint"], "inputs": {str(p): sha(p) for p in paths},
        "agent_config_sha256": config["agent_config_sha256"], "cases": cases,
        "device": device, "context_alias": context_alias, "icl_revision": revision, "connections": connections,
        "icl_checksums_sha256": checksums, "icl_case_map": index["case_map"], "policy": {
            "timeout_s": config.get("timeout_s", 14400), "recovery": "observe_only", "score": "native_state_success"}}


class LocalExecutor:
    def __init__(self, config, bindings, runtime):
        self.config = config
        self.expected = inputs(config)
        self.output = Path(runtime["run_dir"]).resolve() if runtime.get("run_dir") else None
        self.hash_cache = {}

    @staticmethod
    def _directory(attempt):
        root = attempt.directory
        if not root.is_absolute() or any(p.is_symlink() for p in (root, *root.parents)):
            raise ValueError("Linked or nonabsolute attempt directory")
        return root

    def _verify_scores(self):
        if self.output is None or not self.output.is_dir():
            return
        for path in self.output.glob("attempts/*/audits/score-*.json"):
            report = read(retained(self.output, path.relative_to(self.output)))
            if path.name != "score-" + digest(report) + ".json":
                raise ValueError("Score audit snapshot changed")
            source = Path(report["source_directory"])
            if not source.resolve().is_relative_to(path.parent.parent.resolve()):
                raise ValueError("Score audit source escapes its attempt")
            for name, expected in report["files"].items():
                artifact = retained(source, name)
                stat = artifact.stat()
                signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                previous = self.hash_cache.get(str(artifact))
                checksum = previous[1] if previous and previous[0] == signature else sha(artifact)
                if checksum != expected:
                    raise ValueError("Retained native scoring evidence changed")
                self.hash_cache[str(artifact)] = signature, checksum

    def identity(self):
        current = inputs(self.config)
        if current != self.expected:
            raise ValueError("RoboCasa campaign inputs changed")
        self._verify_scores()
        return current

    def cases(self):
        return _copy(self.expected["cases"])

    def _local(self):
        self.identity()
        return runpy.run_path(self.config["composer"])

    def preflight(self, output):
        local = self._local()
        bundle = local["verify"](Path(self.config["template_bundle"]))
        if not os.environ.get("OPENAI_API_KEY"):
            raise SystemError("model_credentials_missing", "Required model credential is absent", 503,
                diagnostic=diagnostic_error("preflight.credentials", "model_credentials_missing"))
        node = bundle["components"][bundle["system"]]
        checked = subprocess.run([node["paths"]["python"]["path"], "-I", "-B", "-m", "metaos_runtime", "manage", "--help"],
            env=local["environment"](), capture_output=True, text=True, timeout=30)
        if checked.returncode or any(flag not in checked.stdout for flag in (
                "--worker-cleanup-timeout", "--native-cleanup-timeout")):
            raise ValueError("Prepare a new OS environment with lifecycle budgets")
        app = bundle["components"][bundle["application"]]
        source = bundle["components"][self.expected["context_alias"]]["paths"]["source"]["path"]
        checked = subprocess.run([app["paths"]["python"]["path"], "-I", "-B", "-c",
            "from metaos_robocasa_harness.agent_service import load_config;import sys,json;"
            "c=load_config(sys.argv[1]);m=c.document.get('runtime',{}).get('llm',{});"
            "print(json.dumps({'fingerprint':c.fingerprint,'model':m.get('model'),'endpoint':m.get('base_url','').rstrip('/')}))",
            str(Path(source) / "agent.json")], env=local["environment"](), capture_output=True, text=True, timeout=120)
        loaded = json.loads(checked.stdout) if checked.returncode == 0 else {}
        if (loaded.get("fingerprint") != self.expected["agent_config_sha256"] or any(
                loaded.get("model") != c["model"] or loaded.get("endpoint") != c["endpoint"]
                for c in self.expected["connections"].values())):
            raise ValueError("Native Agent configuration identity differs")

    @staticmethod
    def _owner(attempt):
        return {"run_id": attempt.run_id, "revision": attempt.revision, "attempt_id": attempt.attempt_id,
                "task": attempt.task}

    def _prepare(self, attempt):
        local = self._local()
        root = self._directory(attempt)
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        durable(root / "launch.json", {**self._owner(attempt), "state": "preparing"})
        template = read(Path(self.config["template_bundle"]) / "bundle.json")
        pool = root / "resources"
        pool.mkdir()
        components = {}
        for alias, node in template["components"].items():
            directory = pool / alias
            directory.mkdir()
            desc = _copy(node["descriptor"])
            desc["paths"] = _copy(node["paths"])
            if alias == self.expected["context_alias"]:
                durable(directory / "task.json", {k: attempt.task[k] for k in ("task_id", "seed")})
                desc["paths"]["task"] = {"path": str(directory / "task.json"), "mode": "file"}
                desc["outputs"]["task"] = "{self.paths.task}"
            durable(directory / "resource.json", desc)
            components[alias] = {"resource": alias, "bindings": node["bindings"]}
        spec = root / "local.json"
        durable(spec, {"api": "metaos.local-harness/v1", "components": components})
        local["build"](spec, pool, root / "bundle")
        episode = read(root / "bundle/bundle.json")
        if episode["system_plan"] != template["system_plan"]:
            raise ValueError("Derived OS plan differs from the frozen template")
        for alias in template["components"]:
            expected, actual = _copy(template["inputs"][alias]), _copy(episode["inputs"][alias])
            if alias == self.expected["context_alias"]:
                expected.pop("task", None)
                actual.pop("task", None)
            if expected != actual:
                raise ValueError("Episode inputs changed while deriving the task workspace")
        durable(root / "episode.json", {**self._owner(attempt), "fingerprint": episode["fingerprint"]})
        return local, episode

    def execute(self, attempt, *, lock_fd, started):
        diagnostic_context = {"run_id": attempt.run_id, "revision": attempt.revision,
            "attempt_id": attempt.attempt_id, "case_id": attempt.case_id}
        try:
            local, episode = self._prepare(attempt)
        except Exception as exc:
            # No launcher may be started before the durable spawning boundary.
            if attempt.directory.is_dir() and (attempt.directory / "launch.json").is_file():
                marker = read(attempt.directory / "launch.json")
                if marker == {**self._owner(attempt), "state": "preparing"}:
                    durable(attempt.directory / "launch.json", {**marker, "state": "not_launched",
                        "error_type": type(exc).__name__, "diagnostic": from_exception(exc,
                            stage="prepare", category="implementation", context=diagnostic_context)})
            return self.reconcile(attempt)
        root = self._directory(attempt)
        shutdown_budget = 5 + sum(local["cleanup_budget"](n["descriptor"])
            for n in episode["components"].values() if n["descriptor"]["kind"] != "asset")
        durable(root / "launch.json", {**self._owner(attempt), "state": "spawning"})
        with (root / "launcher.log").open("w") as log:
            try:
                env = dict(os.environ)
                env[CONTEXT_ENV] = canonical(diagnostic_context)
                child = subprocess.Popen([sys.executable, "-I", "-B", self.config["composer"], "run", str(root / "bundle"),
                    "--output", str(root / "run"), "--timeout", str(self.expected["policy"]["timeout_s"])],
                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    start_new_session=True, pass_fds=(lock_fd,), env=env)
            except OSError as exc:
                durable(root / "launch.json", {**self._owner(attempt), "state": "not_launched",
                    "error_type": type(exc).__name__, "retryable": exc.errno in {errno.EAGAIN, errno.ENOMEM},
                    "diagnostic": from_exception(exc, stage="launcher.spawn", context=diagnostic_context)})
                return self.reconcile(attempt)
            try:
                identity = process_identity(child.pid)
                durable(root / "launch.json", {**self._owner(attempt), "state": "launched", "identity": identity})
                started([{"kind": "process", "role": "composer", "identity": identity}])
                child.wait(self.expected["policy"]["timeout_s"] + 3600 + shutdown_budget)
            except BaseException:
                if child.poll() is None:
                    child.send_signal(signal.SIGTERM)
                    try:
                        child.wait(shutdown_budget)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(5)
                        durable(root / "supervisor.json", {"forced": True, "identity": identity})
                raise
        return self.reconcile(attempt)

    def reconcile(self, attempt):
        self.identity()
        root = attempt.directory
        owner = self._owner(attempt)
        try:
            self._directory(attempt)
            launch_path = retained(root, "launch.json")
            launch = read(launch_path)
            if any(launch.get(k) != v for k, v in owner.items()):
                raise ValueError("Attempt launch identity differs")
            if launch["state"] in {"preparing", "not_launched"}:
                # All preparation is plan/build only; spawning is durable before Popen.
                clean = snapshot(root / "audits", "cleanup", {**owner, "confirmed": True,
                    "reason": "launcher_not_called", "launch_sha256": sha(launch_path)})
                retryable = launch.get("retryable", launch["state"] == "preparing")
                diagnostic = project_error(launch["diagnostic"]) if launch.get("diagnostic") else diagnostic_error(
                    "prepare", "launcher_not_called", exception=launch.get("error_type"))
                diagnostic.update(category="infrastructure" if retryable else "implementation", retryable=retryable)
                return AttemptObservation(cleanup=CleanupEvidence(True, clean), error=ExecutionError(diagnostic["stage"],
                    diagnostic["code"], category=diagnostic["category"], retryable=retryable,
                    exception=diagnostic.get("exception"), diagnostic=diagnostic, evidence_path=clean))
            episode = read(retained(root, "episode.json"))
            if any(episode.get(k) != v for k, v in owner.items()):
                raise ValueError("Episode identity differs")
            bundle = read(retained(root, "bundle/bundle.json"))
            if digest({k: v for k, v in bundle.items() if k != "fingerprint"}) != episode["fingerprint"]:
                raise ValueError("Episode bundle fingerprint differs")
            known = list(attempt.resources)
            if launch.get("identity"):
                item = {"kind": "process", "role": "composer", "identity": process(launch["identity"])}
                if item not in known:
                    known.append(item)
            run = root / "run"
            service_reports = {}
            for alias, node in bundle.get("components", {}).items():
                if "cleanup_report" in node["descriptor"]:
                    local = self._local()
                    context = local["context_for"](bundle, alias, {"run.directory": str(run)})
                    report = Path(local["render"](node["descriptor"]["cleanup_report"], context))
                    service_reports[alias] = str(report.relative_to(run))
            resources = observe(run, image=self.expected["device"]["image"],
                docker_host=self.expected["device"].get("docker_host"), bundle_fingerprint=episode["fingerprint"],
                known_resources=known, services=service_reports, system_alias=bundle.get("system"))
            if launch["state"] != "launched" or launch.get("identity") is None or (root / "supervisor.json").exists():
                resources["confirmed"] = False
                resources["errors"].append("launch_or_supervisor_unconfirmed")
            cleanup_path = snapshot(root / "audits", "cleanup", {**owner, **resources})
            score, error, diagnostic_cleanup = None, None, ()
            def diagnose(fallback=None, result_path=None):
                try:
                    return failure(attempt, fallback, result_path)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                    # A malformed diagnostic is not proof that cleanup failed;
                    # retain the independent resource audit and refuse retry.
                    return ExecutionError("audit", "diagnostic_evidence_invalid", category="verification",
                        exception=type(exc).__name__), ()
            matches = list(run.glob("results/*/single-task/result.json"))
            if len(matches) == 1:
                result_path = retained(run, matches[0].relative_to(run))
                result = read(result_path)
                if result.get("status") in {"success", "task_failure"}:
                    task = attempt.task
                    key = f"{task['split']}/{task['task_id']}_s{task['seed']}"
                    icl = {"package_revision": self.expected["icl_revision"],
                        "checksums_sha256": self.expected["icl_checksums_sha256"],
                        "status": "loaded" if self.expected["icl_case_map"].get(key) == task["task_id"] else "unavailable_declared"}
                    try:
                        report = audit_score(result_path.parent, task, image=self.expected["device"]["image"],
                            agent_sha256=self.expected["agent_config_sha256"], icl=icl)
                        score = ScoreEvidence(report["success"], snapshot(root / "audits", "score", {**owner, **report}))
                        error, diagnostic_cleanup = diagnose(result_path=result_path)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        error = ExecutionError("audit", "native_score_audit_failed", category="verification",
                            exception=type(exc).__name__)
                else:
                    category = "infrastructure" if result.get("status") == "infrastructure_error" else "agent"
                    error = ExecutionError("episode", "native_unscored", category=category,
                        retryable=category == "infrastructure")
                    error, diagnostic_cleanup = diagnose(error, result_path)
            elif len(matches) > 1:
                error = ExecutionError("audit", "multiple_native_results", category="verification")
            else:
                error = ExecutionError("episode", "missing_native_result", retryable=True)
                error, diagnostic_cleanup = diagnose(error)
            return AttemptObservation(score=score, cleanup=CleanupEvidence(resources["confirmed"], cleanup_path),
                error=error, resources=tuple(resources["resources"]), cleanup_errors=diagnostic_cleanup + tuple(
                    ExecutionError("cleanup", code, category="verification", evidence_path=cleanup_path) for code in resources["errors"]) + tuple(
                    ExecutionError(row["stage"], row["code"], category=row["category"], exception=row.get("exception"),
                        diagnostic=row, evidence_path=cleanup_path) for row in resources.get("diagnostics", [])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Incomplete evidence never becomes proof of cleanup or a retry.
            return AttemptObservation(error=ExecutionError("audit", "evidence_incomplete", category="verification",
                exception=type(exc).__name__), cleanup_errors=(ExecutionError("cleanup", "cleanup_unconfirmed"),))


class ExecutorProvider(Provider):
    def plan(self, config):
        config = {**config, **{k: str(Path(config[k]).absolute()) for k in ("template_bundle", "composer", "panel") if k in config}}
        result = super().plan(config)
        result["inputs"] = inputs(config)
        return result


def provider():
    return ExecutorProvider(Descriptor("executor.robocasa_local", "0.1.0", "metaos.campaign.executor/v1",
        config_schema=CONFIG_SCHEMA, semantics={"benchmark": "robocasa365", "protocol": "robocasa-harness-vla-v1"},
        implementation_distributions=("metaos-harness", "metaos-runtime", "metaos-contracts", "metaos-diagnostics")), LocalExecutor)
