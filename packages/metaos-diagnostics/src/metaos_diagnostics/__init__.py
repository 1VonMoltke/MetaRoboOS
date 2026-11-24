"""Bounded public diagnostics. Never serialize exception messages or payloads.

Identifiers are protocol metadata supplied by trusted providers, not arbitrary
user text. Projection is an allowlist, not a sanitizer for secrets deliberately
placed in an identifier. Raw evidence remains private and is never exported.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import time

CONTEXT_ENV = "METAOS_DIAGNOSTIC_CONTEXT"
_context = ContextVar("metaos_diagnostic_context", default={})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}\Z")
CORRELATION = {"run_id", "revision", "attempt_id", "case_id", "resource_id", "lease_id",
    "command_id", "control_epoch", "episode_id", "container_id", "container_name", "container_owner", "image"}
CATEGORIES = {"infrastructure", "implementation", "agent", "verification", "cancelled"}


def identifier(value, default=None):
    return value if isinstance(value, str) and _ID.fullmatch(value) else default


def correlation(value=None):
    value = value if isinstance(value, dict) else {}
    result = {}
    for key in CORRELATION:
        item = value.get(key)
        if key == "control_epoch":
            if type(item) is int and item > 0:
                result[key] = item
        elif identifier(item) is not None:
            result[key] = item
    return result


def current():
    raw = os.environ.get(CONTEXT_ENV, "")
    try:
        inherited = correlation(json.loads(raw)) if len(raw) <= 8192 else {}
    except (TypeError, ValueError):
        inherited = {}
    return {**inherited, **_context.get()}


@contextmanager
def scope(**values):
    token = _context.set({**current(), **correlation(values)})
    try:
        yield
    finally:
        _context.reset(token)


def project_error(value):
    """Project one error, with no recursive details/causes or free-form text."""
    value = value if isinstance(value, dict) else {}
    category = value.get("category", "infrastructure")
    category = category if isinstance(category, str) and category in CATEGORIES else "infrastructure"
    result = {"api": "metaos.error/v1", "stage": identifier(value.get("stage"), "unknown"),
        "code": identifier(value.get("code"), "unknown_error"), "category": category,
        "retryable": value.get("retryable") is True and category == "infrastructure"}
    if identifier(value.get("exception")):
        result["exception"] = value["exception"]
    if type(value.get("http_status")) is int and 100 <= value["http_status"] <= 599:
        result["http_status"] = value["http_status"]
    if type(value.get("errno")) is int and 0 < value["errno"] <= 4095:
        result["errno"] = value["errno"]
    native = value.get("native")
    if isinstance(native, dict):
        native = {key: identifier(native.get(key)) for key in ("code", "exception", "operation")}
        native = {key: item for key, item in native.items() if item is not None}
        if native:
            result["native"] = native
    result["correlation"] = correlation(value.get("correlation"))
    return result


def error(stage, code, *, exception=None, category="infrastructure", retryable=False,
          http_status=None, errno=None, native=None, context=None):
    return project_error({"stage": stage, "code": code, "exception": exception, "category": category,
        "retryable": retryable, "http_status": http_status, "errno": errno, "native": native,
        "correlation": {**current(), **correlation(context)}})


def from_exception(exc, *, stage, code=None, category="infrastructure", retryable=False, context=None):
    existing = getattr(exc, "diagnostic", None)
    if isinstance(existing, dict):
        result = project_error(existing)
        result["correlation"] = {**current(), **result["correlation"], **correlation(context)}
        return result
    return error(stage, code or getattr(exc, "code", None) or "exception",
        exception=type(exc).__name__, category=category, retryable=retryable,
        http_status=getattr(exc, "status", None), errno=getattr(exc, "errno", None), context=context)


def append_error(path, value, *, cleanup=False):
    """Best-effort durable rare-error journal; failure never replaces the cause.

    Terminal command/ledger writes remain authoritative. Call outside telemetry
    paths; this fsync is intentionally not used for progress or health updates.
    """
    row = {"api": "metaos.diagnostic-event/v1", "event": "cleanup_error" if cleanup else "execution_error",
        "time_ns": time.time_ns(), "error": project_error(value)}
    fd = None
    try:
        fd = os.open(Path(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        payload = (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode()
        if os.write(fd, payload) != len(payload):
            return False
        os.fsync(fd)
        return True
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
