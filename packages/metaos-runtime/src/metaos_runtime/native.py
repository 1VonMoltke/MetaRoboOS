"""Clean owned native runtimes after a worker exits, without guessing ownership."""

import json
import os
import re
import subprocess
from pathlib import Path

from metaos_contracts import SystemError
from metaos_contracts.lifecycle import timeout_for

from .process import atomic_json


def cleanup_native(directory):
    root, outcomes = Path(directory).resolve(), []
    for path in sorted(root.glob("runtime/components/*/native-*/native-runtime.json")):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise SystemError("native_identity_changed", "Native ownership journal is linked", 503)
        row = json.loads(path.read_text())
        name, owner, image = row.get("name", ""), row.get("owner", ""), row.get("image", "")
        if not (re.fullmatch(r"metaos-[a-z0-9-]+", name) and re.fullmatch(r"[a-f0-9]{32}", owner)
                and re.fullmatch(r"sha256:[a-f0-9]{64}", image)):
            raise SystemError("native_identity_changed", "Native ownership journal is invalid", 503)
        env = dict(os.environ)
        host = row.get("docker_host")
        if host:
            if not host.startswith("unix:///"):
                raise SystemError("native_identity_changed", "Native Docker transport is invalid", 503)
            env["DOCKER_HOST"] = host
        def docker(*args, allow_missing=False):
            try:
                result = subprocess.run(["docker", *args], env=env, capture_output=True, text=True,
                    timeout=timeout_for(60 if args[0] == "rm" else 15))
            except subprocess.TimeoutExpired:
                raise SystemError("native_cleanup_timeout", "Owned native cleanup timed out; reconcile the same container", 503) from None
            if result.returncode:
                if allow_missing and ("No such object:" in result.stderr or "No such container:" in result.stderr):
                    return None
                raise SystemError("native_cleanup_failed", "Owned native cleanup failed; keep resource quarantined", 503)
            return result.stdout
        raw = docker("inspect", name, allow_missing=True)
        present = raw is not None
        if present:
            details = json.loads(raw)[0]
            if (details.get("Name") != "/" + name or details["Config"].get("Labels", {}).get("metaos.owner") != owner
                    or details["Image"] != image or row.get("container_id") not in {None, details["Id"]}):
                raise SystemError("native_identity_changed", "Refusing to remove a native container with different ownership", 503)
            try:
                docker("rm", "--force", details["Id"])
            except SystemError as exc:
                if exc.code != "native_cleanup_timeout":
                    raise
                # A lost remove reply is resolved by observation, never another rm.
            if docker("inspect", name, allow_missing=True) is not None:
                raise SystemError("native_cleanup_unconfirmed", "Owned native container absence was not confirmed", 503)
        row["cleanup"] = {"container_absent": True, "removed_after_worker_exit": present,
            "physical_stop_confirmation": False}
        atomic_json(path, row)
        (path.parent / "native.env").unlink(missing_ok=True)
        outcomes.append({"journal": str(path.relative_to(root)), **row["cleanup"]})
    return outcomes
