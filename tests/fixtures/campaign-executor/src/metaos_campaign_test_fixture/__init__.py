"""Installed CPU test fixture, never a RoboCasa benchmark executor."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from metaos_harness.campaign import (AttemptObservation, CleanupEvidence,
    ExecutionError, ScoreEvidence)
from metaos_harness.graph import Descriptor, Provider


def identity(config):
    result = {"fixture_only": True, "config": dict(config)}
    if config.get("composer"):
        result["files"] = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (
            Path(config["composer"]), Path(config["bundle"]) / "bundle.json",
            Path(config["bundle"]) / "system.lock.json")}
    return result


def process_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        return {"pid": pid, "start_ticks": fields[19],
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    except FileNotFoundError:
        return None


CHILD = '''import json,sys,time
from pathlib import Path
root,mode,gate=Path(sys.argv[1]),sys.argv[2],sys.argv[3]
end=time.monotonic()+15
while gate and not Path(gate).exists():
 if time.monotonic()>end:sys.exit(4)
 time.sleep(.02)
if mode in ('success','failure','blocked'):
 (root/'score.json').write_text(json.dumps({'fixture_only':True,'success':mode!='failure'}))
(root/'cleanup.json').write_text(json.dumps({'fixture_only':True,'confirmed':mode!='blocked'}))
'''


class Executor:
    def __init__(self, config, bindings, runtime):
        self.config = config
        if config.get("open_sentinel"):
            Path(config["open_sentinel"]).write_text("opened")

    def identity(self):
        return identity(self.config)

    def cases(self):
        return [{"fixture_task": str(i)} for i in range(self.config.get("tasks", 2))]

    def preflight(self, output):
        if self.config.get("composer"):
            subprocess.run([sys.executable, "-I", "-B", self.config["composer"], "verify", self.config["bundle"]],
                check=True, capture_output=True, timeout=60)

    def execute(self, attempt, *, lock_fd, started):
        root = attempt.directory
        root.mkdir(parents=True, exist_ok=False)
        mode = self.config.get("mode", "success")
        command = ([sys.executable, "-I", "-B", self.config["composer"], "run", self.config["bundle"],
                    "--output", str(root / "run"), "--timeout", "30"] if self.config.get("composer") else
                   [sys.executable, "-I", "-B", "-c", CHILD, str(root), mode, self.config.get("gate", "")])
        with (root / "launcher.log").open("w") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, pass_fds=(lock_fd,), start_new_session=True)
            resource = {"kind": "process", "role": "fixture_launcher", "identity": process_identity(process.pid)}
            try:
                (root / "launcher.json").write_text(json.dumps(resource))
                started([resource])
                if self.config.get("crash_scheduler"):
                    os._exit(23)
                process.wait(60)
            except BaseException:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    try:
                        process.wait(240)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(5)
                raise
        return self.reconcile(attempt)

    def reconcile(self, attempt):
        root = attempt.directory
        launcher = root / "launcher.json"
        if not launcher.exists():
            return AttemptObservation()
        resource = json.loads(launcher.read_text())
        if process_identity(resource["identity"]["pid"]) == resource["identity"]:
            return AttemptObservation(resources=(resource,))
        if self.config.get("composer"):
            path = root / "run/run.json"
            if not path.exists():
                return AttemptObservation()
            report = json.loads(path.read_text())
            score_path = root / "run/actions.json"
            score = None
            if score_path.exists():
                score = ScoreEvidence(json.loads(score_path.read_text()).get("status") == "passed", score_path)
            return AttemptObservation(score=score, cleanup=CleanupEvidence(report.get("cleanup_confirmed") is True, path))
        score_path, cleanup_path = root / "score.json", root / "cleanup.json"
        score = (ScoreEvidence(json.loads(score_path.read_text())["success"], score_path)
                 if score_path.exists() else None)
        cleanup = (CleanupEvidence(json.loads(cleanup_path.read_text())["confirmed"], cleanup_path)
                   if cleanup_path.exists() else None)
        error = (ExecutionError("fixture", "transient_failure", retryable=True)
                 if self.config.get("mode") == "infra" else None)
        return AttemptObservation(score=score, cleanup=cleanup, error=error)


class FixtureProvider(Provider):
    def plan(self, config):
        result = super().plan(config)
        result["inputs"] = identity(config)
        return result


def provider():
    return FixtureProvider(Descriptor("executor.campaign_test_fixture", "0.1.0", "metaos.campaign.executor/v1",
        config_schema={"type": "object", "additionalProperties": False, "properties": {
            "mode": {"enum": ["success", "failure", "blocked", "infra"]},
            "tasks": {"type": "integer", "minimum": 1, "maximum": 3},
            "crash_scheduler": {"type": "boolean"},
            **{k: {"type": "string"} for k in ["gate", "open_sentinel", "composer", "bundle"]}}},
        implementation_distributions=("metaos-harness",)), Executor)
