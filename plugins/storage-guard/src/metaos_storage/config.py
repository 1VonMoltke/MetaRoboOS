"""Public policy validation, without filesystem probes or process startup."""
import hashlib
import json
import math
from pathlib import Path

DEFAULTS = {"min_free_bytes": 8 * 1024 ** 3, "stop_free_bytes": 1024 ** 3,
    "min_free_inodes": 10000, "stop_free_inodes": 1000,
    "min_free_fraction": 0., "stop_free_fraction": 0., "max_io_latency_s": 2.,
    "probe_timeout_s": 5., "poll_interval_s": 10., "cleanup_timeout_s": 2.,
    "max_run_bytes": 20 * 1024 ** 3, "max_log_file_bytes": 64 * 1024 ** 2,
    "max_scan_entries": 100000}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def validate(value):
    if not isinstance(value,dict) or set(value) - {"api","policy","docker"} or value.get("api") != "metaos.storage/v1":
        raise ValueError("Invalid storage declaration")
    policy = value.get("policy",{})
    if not isinstance(policy,dict) or set(policy) - set(DEFAULTS):
        raise ValueError("Invalid storage policy")
    policy = {**DEFAULTS,**policy}
    for key,item in policy.items():
        if key.endswith("_s") or key.endswith("_fraction"):
            lower,upper = (0.,.9) if key.endswith("_fraction") else (.05,300.)
            if type(item) not in (int,float) or not math.isfinite(item) or not lower <= item <= upper:
                raise ValueError("Invalid storage timing/fraction")
        elif type(item) is not int or not 0 <= item <= 2 ** 60:
            raise ValueError("Invalid storage capacity")
    if (any(policy["stop_"+suffix] > policy["min_"+suffix] for suffix in ("free_bytes","free_inodes","free_fraction"))
            or not 1 <= policy["max_scan_entries"] <= 1000000 or policy["max_run_bytes"] < 1024
            or policy["max_log_file_bytes"] < 1024):
        raise ValueError("Invalid storage watermark ordering or quota")
    result = {"api":"metaos.storage/v1","policy":policy}
    if "docker" in value:
        docker = value["docker"]
        if (not isinstance(docker,dict) or set(docker) != {"binary","host","probe_directory"}
                or not isinstance(docker["host"],str) or not docker["host"].startswith("unix:///")
                or any(not isinstance(docker[k],str) or not Path(docker[k]).is_absolute() for k in ("binary","probe_directory"))
                or any(c in docker["host"] for c in "\r\n\x00")):
            raise ValueError("Declare a local Docker binary, Unix transport and writable probe directory")
        result["docker"] = dict(docker)
    return result
