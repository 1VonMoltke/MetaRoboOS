"""Runtime GPU selection and cooperative NVIDIA device leases."""
from contextlib import ExitStack, contextmanager
import csv
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import time


GPU_QUERY = ("--query-gpu=index,uuid,memory.total,memory.free,utilization.gpu",
             "--format=csv,noheader,nounits")
DEFAULT_FREE_MIB = 18432


class GPUUnavailable(RuntimeError):
    pass


def candidates(raw, policy):
    rows = []
    identities = set()
    indexes = set()
    for fields in csv.reader(raw.splitlines()):
        index, uuid, total, free, utilization = (field.strip() for field in fields)
        index, total, free, utilization = map(int, (index, total, free, utilization))
        if (not re.fullmatch(r"GPU-[a-fA-F0-9-]+", uuid) or index < 0
                or uuid in identities or index in indexes or not 0 <= free <= total
                or not 0 <= utilization <= 100):
            raise ValueError("Invalid GPU inventory")
        indexes.add(index)
        identities.add(uuid)
        if free >= policy["min_free_mib"] and (not policy["devices"] or index in policy["devices"]):
            rows.append({"gpu_index": index, "uuid": uuid, "total_mib": total,
                         "free_mib": free, "utilization_percent": utilization})
    return sorted(rows, key=lambda row: (-row["free_mib"], row["utilization_percent"], row["gpu_index"]))


def inventory(config, preflight, timeout):
    raw = subprocess.check_output([preflight["nvidia_smi"], *GPU_QUERY], text=True,
                                  stderr=subprocess.DEVNULL, timeout=timeout)
    return candidates(raw, config)


def probe(config, preflight, timeout):
    try:
        return inventory(config, preflight, timeout)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return []


@contextmanager
def claim(uuid, directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(uuid + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o660, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("GPU lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        # Closing, without LOCK_UN, preserves the lock in a live composer.
        os.close(fd)


def _wait(policy, preflight, select):
    deadline = time.monotonic() + policy["wait_s"]
    while True:
        timeout = preflight["query_timeout_s"]
        result = select(probe(policy, preflight, timeout), timeout)
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GPUUnavailable("No eligible GPU before the allocation deadline")
        time.sleep(min(5., remaining))


def _find(rows, uuid):
    return next((row for row in rows if row["uuid"] == uuid), None)


@contextmanager
def acquire(policy, preflight):
    with ExitStack() as lease:
        def select(rows, timeout):
            for row in rows:
                with ExitStack() as candidate:
                    fd = candidate.enter_context(claim(row["uuid"], Path(policy["lock_dir"])))
                    if fd is None:
                        continue
                    fresh = _find(probe(policy, preflight, timeout), row["uuid"])
                    if fresh is not None:
                        lease.enter_context(candidate.pop_all())
                        return fresh, fd
            return None

        yield _wait(policy, preflight, select)


def wait_for_held(policy, preflight, uuid):
    return _wait(policy, preflight, lambda rows, _: _find(rows, uuid))


def policy_from(config):
    return {
        "mode": "fixed", "devices": [], "min_free_mib": DEFAULT_FREE_MIB, "wait_s": 600.,
        "lock_dir": f"/tmp/metaos-gpu-{os.getuid()}",
        **config.get("gpu", {}),
    }


GPU_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["mode"],
    "properties": {
        "mode": {"enum": ["fixed", "hold", "auto"]},
        "devices": {"type": "array", "uniqueItems": True,
                    "items": {"type": "integer", "minimum": 0}},
        "min_free_mib": {"type": "integer", "minimum": 1, "maximum": 1048576},
        "wait_s": {"type": "number", "minimum": 0, "maximum": 86400},
        "lock_dir": {"type": "string", "pattern": "^/"},
    }}
