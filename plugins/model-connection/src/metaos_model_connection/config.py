"""Public connection declaration; validation performs no network/process actions."""
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

API = "metaos.model-connection/v1"
ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
DEFAULTS = {"startup_timeout_s": 30., "outage_timeout_s": 15., "request_timeout_s": 3.,
    "retry_interval_s": .5, "poll_interval_s": 2., "cleanup_timeout_s": 5., "max_tunnel_starts": 3}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False).encode()).hexdigest()


def fields(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or set(required) - set(value):
        raise ValueError("Invalid model connection fields")


def host(value):
    if not isinstance(value, str) or len(value) > 253:
        raise ValueError("Invalid SSH host")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", value):
            raise ValueError("Invalid SSH host") from None
    return value


def port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Invalid SSH port")
    return value


def validate(value):
    fields(value, {"api", "endpoint", "model", "api_key_env", "health_path", "policy", "ssh"},
        {"api", "endpoint", "model", "api_key_env"})
    if value["api"] != API:
        raise ValueError("Expected model connection declaration")
    endpoint, model, env = value["endpoint"], value["model"], value["api_key_env"]
    if (not isinstance(endpoint, str) or any(c.isspace() for c in endpoint) or len(endpoint) > 2048
            or not isinstance(model, str) or not 1 <= len(model) <= 256 or any(c.isspace() for c in model)
            or not isinstance(env, str) or not ENV.fullmatch(env)):
        raise ValueError("Invalid public endpoint/model or credential variable name")
    url = urlsplit(endpoint)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.port == 0 or "\\" in endpoint):
        raise ValueError("Use a credential-free HTTP(S) model endpoint")
    health = value.get("health_path", "/health")
    if (not isinstance(health, str) or not health.startswith("/") or health.startswith("//")
            or any(c in health for c in "?#\\") or any(c.isspace() for c in health)):
        raise ValueError("Invalid health path")
    policy = value.get("policy", {})
    fields(policy, DEFAULTS)
    policy = {**DEFAULTS, **policy}
    for key, item in policy.items():
        if key == "max_tunnel_starts":
            if type(item) is not int or not 1 <= item <= 10:
                raise ValueError("Invalid tunnel start limit")
        elif type(item) not in (float, int) or not math.isfinite(item) or not .05 <= item <= 600:
            raise ValueError("Invalid connection time budget")
    result = {"api": API, "endpoint": endpoint.rstrip("/"), "model": model, "api_key_env": env,
        "health_path": health, "policy": policy}
    if "ssh" in value:
        ssh = value["ssh"]
        fields(ssh, {"host", "user", "port", "remote_host", "remote_port", "binary", "known_hosts", "identity_file_env"},
            {"host", "user", "port", "remote_port", "binary", "known_hosts", "identity_file_env"})
        if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
                or not isinstance(ssh["user"], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", ssh["user"])
                or not isinstance(ssh["identity_file_env"], str) or not ENV.fullmatch(ssh["identity_file_env"])):
            raise ValueError("Owned SSH requires an explicit loopback HTTP port, user and key-path variable")
        for key in ("binary", "known_hosts"):
            if not isinstance(ssh[key], str) or not Path(ssh[key]).is_absolute():
                raise ValueError("SSH public inputs must have absolute paths")
        result["ssh"] = {**ssh, "host": host(ssh["host"]), "port": port(ssh["port"]),
            "remote_host": host(ssh.get("remote_host", "127.0.0.1")), "remote_port": port(ssh["remote_port"])}
    return result


def load(path):
    return validate(json.loads(Path(path).read_text()))
