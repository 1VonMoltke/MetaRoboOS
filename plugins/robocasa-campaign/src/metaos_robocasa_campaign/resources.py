"""Observe owned resources without deleting containers or replaying commands."""
import json
import os
from pathlib import Path
import re
import subprocess

from metaos_runtime.process import alive
from metaos_diagnostics import from_exception

from .evidence import read, retained, sha


class ResourceObservationError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def process(identity, *, pid=None):
    if isinstance(identity, list) and len(identity) == 2:
        identity = {"pid": pid, "start_ticks": identity[0], "boot_id": str(identity[1]).strip()}
    if (not isinstance(identity, dict) or set(identity) != {"pid", "start_ticks", "boot_id"}
            or type(identity["pid"]) is not int or identity["pid"] <= 0
            or not re.fullmatch(r"[0-9]+", str(identity["start_ticks"]))
            or not re.fullmatch(r"[a-f0-9-]{36}", str(identity["boot_id"]))):
        raise ResourceObservationError("process_identity_incomplete")
    return identity


def container_absent(row, *, image, docker_host):
    if (not re.fullmatch(r"metaos-robocasa-[a-f0-9]{16}", str(row.get("name", "")))
            or not re.fullmatch(r"[a-f0-9]{32}", str(row.get("owner", "")))
            or row.get("image") != image or row.get("docker_host") != docker_host
            or row.get("container_id") is not None and not re.fullmatch(r"[a-f0-9]{64}", str(row["container_id"]))):
        raise ResourceObservationError("container_identity_changed")
    env = {k: v for k, v in os.environ.items() if k not in {
        "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}
    result = subprocess.run(["docker", "--host", docker_host or "unix:///var/run/docker.sock", "inspect", row["name"]],
        env=env, capture_output=True, text=True, timeout=15)
    if result.returncode:
        if "No such object:" in result.stderr or "No such container:" in result.stderr:
            return True
        raise ResourceObservationError("container_query_failed")
    details = json.loads(result.stdout)[0]
    if (details.get("Name") != "/" + row["name"] or details.get("Image") != image
            or details.get("Config", {}).get("Labels", {}).get("metaos.owner") != row["owner"]
            or row.get("container_id") not in {None, details.get("Id")}):
        raise ResourceObservationError("container_identity_changed")
    return False


def observe(run, *, image, docker_host, bundle_fingerprint, known_resources=()):
    run = Path(run)
    errors, resources, files, diagnostics = [], list(known_resources), {}, []
    stage = "cleanup.outer"
    def load(path):
        path = retained(run, path.relative_to(run))
        files[str(path.relative_to(run))] = sha(path)
        return read(path)
    def owned(identity, role):
        identity = process(identity)
        item = {"kind": "process", "role": role, "identity": identity}
        if item not in resources:
            resources.append(item)
        if alive(identity):
            errors.append("owned_process_active")
    for resource in known_resources:
        if resource["kind"] == "process":
            owned(resource["identity"], resource.get("role", "launcher"))
    try:
        outer = load(run / "run.json")
        if (outer.get("bundle_fingerprint") != bundle_fingerprint
                or Path(outer.get("output", "")).resolve() != run.resolve()):
            errors.append("outer_identity_mismatch")
        if outer.get("cleanup_confirmed") is not True:
            errors.append("outer_cleanup_unconfirmed")
        if (not outer.get("cleanup") or any(row.get("forced") is not False or row.get("exit_code") is None
                                            for row in outer.get("cleanup", []))):
            errors.append("supervisor_cleanup_unconfirmed")
        for row in outer.get("processes", []):
            owned(process(row.get("identity"), pid=row.get("pid")), row["alias"])
        stage = "cleanup.manager"
        shutdown = outer.get("system_shutdown")
        if not shutdown or shutdown.get("handles_closed") is not True or shutdown.get("active_leases") != 0:
            errors.append("manager_shutdown_unconfirmed")
        for row in (shutdown or {}).get("instances", []):
            stage = "cleanup.worker"
            owned(row.get("identity"), "worker")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", str(row.get("id", ""))):
                raise ResourceObservationError("invalid_worker_identity")
            marker = load(run / "managed/instances" / row["id"] / "worker-shutdown.json")
            if (marker.get("identity") != row["identity"] or marker.get("generation") != row.get("generation")
                    or marker.get("handles_closed") is not True
                    or row.get("last_stop", {}).get("cleanup_confirmed") is not True):
                errors.append("worker_shutdown_unconfirmed")
        # A complete manager shutdown is required even if an outer process died.
        if not (shutdown or {}).get("instances"):
            errors.append("missing_worker_shutdown_evidence")
        for path in sorted(run.glob("results/*/single-task/agent-process.json")):
            stage = "cleanup.agent"
            row = load(path)
            owned(row.get("identity"), "agent")
            if row.get("exit_code") is None or row.get("forced") is not False:
                errors.append("agent_shutdown_unconfirmed")
        if list(run.glob("results/*/single-task/result.json")) and not list(run.glob("results/*/single-task/agent-process.json")):
            errors.append("missing_agent_shutdown_evidence")
        observed_containers = set()
        for path in sorted(run.glob("managed/instances/*/runtime/components/*/native-*/native-runtime.json")):
            stage = "cleanup.container.inspect"
            row = load(path)
            item = {"kind": "container", **{k: row.get(k) for k in ("name", "owner", "image", "container_id")}}
            absent = container_absent(row, image=image, docker_host=docker_host)
            observed_containers.add(row["name"])
            if item not in resources:
                resources.append(item)
            if not absent:
                errors.append("owned_container_present")
        if any(r["kind"] == "container" and r["name"] not in observed_containers for r in known_resources):
            errors.append("container_journal_missing")
        for path in sorted(run.glob("results/*/single-task/gateway-commands.jsonl")):
            stage = "cleanup.commands"
            path = retained(run, path.relative_to(run))
            files[str(path.relative_to(run))] = sha(path)
            with path.open() as stream:
                for line in stream:
                    row = json.loads(line)
                    if row.get("event") == "command_submit":
                        request = row["request"]
                        item = {"kind": "command", **{k: request[k] for k in (
                            "resource_id", "lease_id", "control_epoch", "command_id")}}
                        if item not in resources:
                            resources.append(item)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Public evidence contains codes/types, never daemon stderr or credentials.
        errors.append("resource_observation_failed:" + type(exc).__name__)
        diagnostics.append(from_exception(exc, stage=stage, category="verification"))
    return {"api": "metaos.robocasa-cleanup-audit/v1", "confirmed": not errors,
        "errors": sorted(set(errors)), "resources": resources, "files": files, "diagnostics": diagnostics}
