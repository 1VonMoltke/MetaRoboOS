"""Observe shared APIs; own/recover only foreground SSH children opened here."""
import errno
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

from metaos_diagnostics import append_error, error
from metaos_runtime.process import alive, atomic_json, process_identity
from .config import fingerprint, validate


class ConnectionFailure(Exception):
    def __init__(self, code, *, retryable=True, category="infrastructure", exception=None, http_status=None):
        super().__init__(code)
        self.code = code
        self.diagnostic = error("model.connection", code, retryable=retryable, category=category,
            exception=exception, http_status=http_status)


def _request(url, token, timeout):
    parsed, end = urlsplit(url), time.monotonic() + timeout
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = cls(parsed.hostname, parsed.port, timeout=timeout)
    timer = None
    try:
        connection.connect()
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock = connection.sock
        sock.settimeout(remaining)
        def abort():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(remaining, abort)
        timer.daemon = True
        timer.start()
        connection.request("GET", parsed.path or "/", headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        reply = connection.getresponse()
        status = reply.status
        if status != 200:
            code = ("model_authentication_failed" if status in {401, 403} else
                "model_redirect_rejected" if 300 <= status < 400 else
                "model_endpoint_missing" if status == 404 else "model_unhealthy")
            retryable = status == 429 or status >= 500
            raise ConnectionFailure(code, http_status=status, retryable=retryable,
                category="infrastructure" if retryable or status in {401, 403} else "verification")
        data = bytearray()
        while True:
            if time.monotonic() >= end:
                raise TimeoutError
            chunk = reply.read1(min(8192, 65537 - len(data)))
            if not chunk:
                if time.monotonic() >= end:
                    raise TimeoutError
                return bytes(data)
            data.extend(chunk)
            if len(data) > 65536:
                raise ConnectionFailure("model_response_too_large", retryable=False, category="verification")
    finally:
        if timer:
            timer.cancel()
        connection.close()


def probe(config, *, deadline=None):
    """Authenticated GET health/models only. Never starts SSH or sends inference."""
    config = validate(config)
    key = os.environ.get(config["api_key_env"])
    if not key or any(c in key for c in "\r\n"):
        raise ConnectionFailure("model_credentials_missing", retryable=False)
    url = urlsplit(config["endpoint"])
    health = urlunsplit((url.scheme, url.netloc, config["health_path"], "", ""))
    deadline = min(deadline or float("inf"), time.monotonic() + config["policy"]["request_timeout_s"])
    try:
        for target in (health, config["endpoint"] + "/models"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            body = _request(target, key, remaining)
        document = json.loads(body)
        if (not isinstance(document, dict) or not isinstance(document.get("data"), list)
                or not all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in document["data"])):
            raise ValueError
        if config["model"] not in {row["id"] for row in document["data"]}:
            raise ConnectionFailure("model_identity_mismatch", retryable=False, category="verification")
        return {"status": "ready", "model": config["model"], "inference_sent": False,
            "config_fingerprint": fingerprint(config)}
    except ConnectionFailure:
        raise
    except (ValueError, TypeError, RecursionError):
        raise ConnectionFailure("model_protocol_invalid", retryable=False, category="verification") from None
    except (OSError, http.client.HTTPException) as exc:
        cause = getattr(exc, "reason", exc)
        code = ("model_tls_verification_failed" if isinstance(cause, ssl.SSLCertVerificationError) else
            "model_listener_missing" if getattr(cause, "errno", None) == errno.ECONNREFUSED else
            "model_timeout" if isinstance(cause, (TimeoutError, socket.timeout)) or time.monotonic() >= deadline else "model_transport_failed")
        if "ssh" in config and code in {"model_listener_missing", "model_transport_failed"}:
            code = "tunnel_listener_missing" if code == "model_listener_missing" else "tunnel_forward_failed"
        raise ConnectionFailure(code, retryable=code != "model_tls_verification_failed",
            exception=type(cause).__name__) from None


class Connection:
    def __init__(self, config, workspace, *, stopping=None):
        self.config, self.root = validate(config), Path(workspace).absolute()
        self.stopping = stopping or threading.Event()
        self.lock = threading.RLock()
        self.child, self.reader = None, None
        self.stderr = bytearray()
        self.rows = []
        self.report = {"api": "metaos.model-connection-state/v1", "owner": uuid.uuid4().hex,
            "service": process_identity(), "config_fingerprint": fingerprint(self.config), "state": "starting",
            "first_error": None, "last_error": None, "failure": None, "tunnels": self.rows,
            "shared_service_managed": False, "inference_sent": False, "cleanup_confirmed": False}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.report))

    def save(self, state=None, diagnostic=None):
        with self.lock:
            if state is not None:
                self.report["state"] = state
            if diagnostic is not None:
                self.report["last_error"] = diagnostic
            self.report["updated_at_ns"] = time.monotonic_ns()
            atomic_json(self.root / "connection.json", self.report)

    def _drain(self, stream):
        try:
            while True:
                block = stream.read(4096)
                if not block:
                    break
                with self.lock:
                    self.stderr.extend(block)
                    del self.stderr[:-8192]
        finally:
            stream.close()

    def _ssh_failure(self):
        if self.reader:
            self.reader.join(.1)
        with self.lock:
            text = bytes(self.stderr)
        code = ("tunnel_authentication_failed" if b"Permission denied" in text else
            "tunnel_host_key_failed" if b"Host key verification failed" in text or b"REMOTE HOST IDENTIFICATION" in text else
            "tunnel_start_failed")
        return ConnectionFailure(code, retryable=code == "tunnel_start_failed")

    def _start(self):
        ssh = self.config["ssh"]
        if len(self.rows) >= self.config["policy"]["max_tunnel_starts"]:
            raise ConnectionFailure("tunnel_restart_budget_exhausted", retryable=False)
        key = os.environ.get(ssh["identity_file_env"], "")
        keyfile = Path(key)
        if not key or not keyfile.is_absolute() or not keyfile.is_file() or keyfile.is_symlink():
            raise ConnectionFailure("tunnel_identity_file_missing", retryable=False)
        if keyfile.stat().st_mode & 0o077 or keyfile.stat().st_uid != os.getuid():
            raise ConnectionFailure("tunnel_identity_file_insecure", retryable=False)
        if not Path(ssh["binary"]).is_file() or not Path(ssh["known_hosts"]).is_file():
            raise ConnectionFailure("tunnel_public_input_missing", retryable=False)
        local_port = urlsplit(self.config["endpoint"]).port
        try:
            with socket.socket() as test:
                # Like OpenSSH, permit a previous connection's TIME_WAIT. An
                # active listener still fails this bind; it is never stopped.
                test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                test.bind(("127.0.0.1", local_port))
        except OSError as exc:
            code = "tunnel_port_in_use" if exc.errno == errno.EADDRINUSE else "tunnel_local_bind_failed"
            raise ConnectionFailure(code, retryable=False, exception=type(exc).__name__) from None
        remote_host = ssh["remote_host"]
        if ":" in remote_host:
            remote_host = "[" + remote_host + "]"
        command = [ssh["binary"], "-F", os.devnull, "-N", "-T", "-p", str(ssh["port"]), "-i", str(keyfile),
            "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + ssh["known_hosts"],
            "-o", "GlobalKnownHostsFile=" + os.devnull, "-o", "ServerAliveInterval=2", "-o", "ServerAliveCountMax=2",
            "-o", "ConnectTimeout=5", "-L", f"127.0.0.1:{local_port}:{remote_host}:{ssh['remote_port']}",
            ssh["user"] + "@" + ssh["host"]]
        row = {"generation": len(self.rows) + 1, "state": "spawning", "identity": None,
            "pid": None, "exit_code": None, "forced": False, "stop_confirmed": False}
        self.rows.append(row)
        self.save()
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        env["LC_ALL"] = "C"
        try:
            # Inherit the service's process group; outer escalation includes SSH.
            self.child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, env=env)
        except OSError as exc:
            row.update(state="not_launched", stop_confirmed=True)
            self.save()
            raise ConnectionFailure("tunnel_spawn_failed", exception=type(exc).__name__) from None
        row.update(pid=self.child.pid, identity=process_identity(self.child.pid), state="launched")
        self.stderr = bytearray()
        self.reader = threading.Thread(target=self._drain, args=(self.child.stderr,), daemon=True)
        self.reader.start()
        self.save()

    def _stop(self):
        if self.child is None:
            return all(row["stop_confirmed"] for row in self.rows)
        child, row = self.child, self.rows[-1]
        if child.poll() is None:
            if not alive(row["identity"]):
                return False
            child.terminate()
            try:
                child.wait(self.config["policy"]["cleanup_timeout_s"])
            except subprocess.TimeoutExpired:
                row["forced"] = True
                if alive(row["identity"]):
                    child.kill()
                try:
                    child.wait(1.)
                except subprocess.TimeoutExpired:
                    return False
        else:
            child.wait()
        if self.reader:
            self.reader.join(1.)
        row.update(state="exited", exit_code=child.returncode,
            stop_confirmed=child.returncode is not None and not row["forced"])
        self.child = None
        self.save()
        return row["stop_confirmed"]

    def run(self):
        if any(p.is_symlink() for p in (self.root, *self.root.parents)):
            raise ValueError("Use an ordinary new connection workspace")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=False)
        self.save()
        policy = self.config["policy"]
        deadline, ready_once = time.monotonic() + policy["startup_timeout_s"], False
        outage_error = None
        try:
            while not self.stopping.is_set():
                try:
                    if "ssh" in self.config and (self.child is None or self.child.poll() is not None):
                        if self.child is not None:
                            cause = self._ssh_failure()
                            if not self._stop():
                                raise ConnectionFailure("tunnel_cleanup_unconfirmed", retryable=False)
                            if not cause.diagnostic["retryable"]:
                                raise cause
                            self.save("recovering", cause.diagnostic)
                        if time.monotonic() >= deadline:
                            raise ConnectionFailure("connection_deadline_exceeded", retryable=False)
                        self._start()
                    probe(self.config, deadline=deadline if self.report["state"] != "ready" else None)
                    if self.report["state"] != "ready":
                        self.save("ready")
                    ready_once = True
                    outage_error = None
                    self.stopping.wait(policy["poll_interval_s"])
                    # A new outage gets one fixed budget, never a budget per poll.
                    deadline = time.monotonic() + policy["outage_timeout_s"]
                except ConnectionFailure as exc:
                    if outage_error is None:
                        outage_error = exc.diagnostic
                    state = "recovering" if ready_once else "waiting"
                    if self.report["state"] != state or (self.report["last_error"] or {}).get("code") != exc.code:
                        self.save(state, exc.diagnostic)
                    if not exc.diagnostic["retryable"] or time.monotonic() >= deadline:
                        # A final probe with virtually no remaining budget is
                        # an observation of expiry, not a replacement cause.
                        primary = exc.diagnostic if not exc.diagnostic["retryable"] else outage_error
                        self.report["failure"] = primary
                        self.report["first_error"] = primary
                        self.report["failure_reason"] = ("non_retryable" if not exc.diagnostic["retryable"] else
                            "outage_timeout" if ready_once else "startup_timeout")
                        append_error(self.root / "diagnostics.jsonl", primary)
                        self.save("failed", exc.diagnostic)
                        return 2
                    self.stopping.wait(min(policy["retry_interval_s"], max(0., deadline - time.monotonic())))
            return 0
        finally:
            self.save("stopping")
            clean = self._stop()
            self.report["cleanup_confirmed"] = clean
            self.save("closed")
            if not clean:
                append_error(self.root / "diagnostics.jsonl", error("model.connection.cleanup",
                    "tunnel_cleanup_unconfirmed"), cleanup=True)
            atomic_json(self.root / "cleanup.json", {"api": "metaos.service-cleanup/v1", "owner": self.report["service"],
                "cleanup_confirmed": clean, "forced": any(r["forced"] for r in self.rows),
                "resources": [{"kind": "process", **row} for row in self.rows]})
