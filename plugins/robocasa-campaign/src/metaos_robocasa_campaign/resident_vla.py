"""Own one RLDX-1 server across a sequential RoboCasa campaign."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.request import ProxyHandler, Request, build_opener
import uuid

from metaos_runtime.process import process_identity

from .evidence import durable, read, retained
from .gpu import GPUUnavailable
from .resources import container_absent


def _docker(device):
    return ["docker", "--host", device.get("docker_host") or "unix:///var/run/docker.sock"]


def _environment():
    ignored = {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "OPENAI_API_KEY"}
    return {key: value for key, value in os.environ.items() if key not in ignored}


def _absent(device, identity):
    return container_absent(identity, image=device["image"], docker_host=device.get("docker_host"))


def verify_previous(output, device):
    """Check before resuming, without issuing commands to previous containers."""
    output = Path(output)
    for path in output.glob("resident-vla/*/owner.json"):
        owner = read(retained(output, path.relative_to(output)))
        if not _absent(device, owner):
            raise GPUUnavailable("A previous campaign RLDX container still exists")


def _ready(command, child, timeout):
    deadline = time.monotonic() + timeout
    opener = build_opener(ProxyHandler({}))
    endpoint = None
    while child.poll() is None and time.monotonic() < deadline:
        try:
            if endpoint is None:
                address = subprocess.check_output(command, stderr=subprocess.DEVNULL,
                                                  text=True, timeout=5, env=_environment()).strip()
                if not re.fullmatch(r"127\.0\.0\.1:[0-9]+", address):
                    raise ValueError("Expected a loopback-only resident RLDX port")
                endpoint = "http://" + address
            request = Request(endpoint + "/call", data=b'{"method":"healthz"}',
                              headers={"Content-Type": "application/json"})
            with opener.open(request, timeout=1) as response:
                if json.load(response) == {"ok": True, "result": {"status": "ok"}}:
                    return endpoint
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(min(1., max(0., deadline - time.monotonic())))
    raise GPUUnavailable("Resident RLDX did not become ready")


@contextmanager
def run_vla(output, device, gpu, *, pass_fds):
    owner = uuid.uuid4().hex
    name = "metaos-robocasa-" + owner[:16]
    directory = Path(output) / "resident-vla" / owner
    directory.mkdir(parents=True, mode=0o700)
    identity = {"name": name, "owner": owner, "image": device["image"],
                "docker_host": device.get("docker_host"), "container_id": None}
    durable(directory / "owner.json", identity)
    docker, env = _docker(device), _environment()
    child = None
    with (directory / "vla-server.log").open("wb") as log:
        try:
            created = subprocess.run([*docker, "create", "--pull=never", "--interactive", "--rm",
                "--name", name, "--label", "metaos.owner=" + owner, "--gpus", "device=" + gpu["uuid"],
                "--publish", "127.0.0.1::8000/tcp", "--shm-size", "2g", "--log-driver", "local",
                "--entrypoint", "python", device["image"], "-m", "robots.robocasa.vla_server",
                "--model-path", "/opt/rldx/RLDX-1-FT-RC365", "--transport", "http",
                "--host", "0.0.0.0", "--port", "8000", "--cuda-device", "0", "--parent-watch"],
                stdout=subprocess.PIPE, stderr=log, check=True, text=True, timeout=45, env=env)
            identifier = created.stdout.strip()
            if not re.fullmatch(r"[a-f0-9]{64}", identifier):
                raise ValueError("Invalid resident RLDX container identity")
            identity["container_id"] = identifier
            durable(directory / "owner.json", identity)
            child = subprocess.Popen([*docker, "start", "--attach", "--interactive", identifier],
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, env=env,
                pass_fds=pass_fds, start_new_session=True)
            endpoint = _ready([*docker, "port", identifier, "8000/tcp"], child,
                              device.get("native_startup_timeout_s", 600.))
            durable(directory / "ready.json", {**identity, "gpu": gpu, "endpoint": endpoint,
                                                "launcher": process_identity(child.pid)})
            yield endpoint, child
        except subprocess.SubprocessError as exc:
            raise GPUUnavailable("Resident RLDX Docker command failed") from exc
        finally:
            try:
                if child is not None:
                    child.stdin.close()
                    try:
                        child.wait(10)
                    except subprocess.TimeoutExpired:
                        pass
                # Revalidate the exact owner and image before removing it.
                if not _absent(device, identity):
                    token = identity["container_id"]
                    if token is None:
                        # A timed-out create may be reconciled by name after the ownership check.
                        token = name
                    subprocess.run([*docker, "rm", "--force", token], stdout=log, stderr=log,
                                   timeout=30, env=env)
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(5)
                confirmed = _absent(device, identity)
                durable(directory / "cleanup.json", {**identity, "confirmed": confirmed})
                if not confirmed:
                    raise RuntimeError("Resident RLDX cleanup unconfirmed")
