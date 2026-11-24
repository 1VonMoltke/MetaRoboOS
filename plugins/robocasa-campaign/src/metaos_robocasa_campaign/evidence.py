"""Confined evidence files and immutable content-addressed audit snapshots."""
import hashlib
import json
import os
from pathlib import Path

from metaos_harness.graph import canonical, digest
from metaos_runtime.process import atomic_json


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def retained(root, name):
    root = Path(root).resolve()
    relative = Path(name)
    path = root / relative
    if (relative.is_absolute() or ".." in relative.parts or not path.is_file()
            or not path.resolve().is_relative_to(root)
            or any(p.is_symlink() for p in (path, *path.parents) if p.is_relative_to(root))):
        raise ValueError("unconfined_or_missing_evidence")
    return path


def durable(path, value):
    path = Path(path)
    atomic_json(path, value)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def snapshot(root, kind, value):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("linked_audit_directory")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / (kind + "-" + digest(value) + ".json")
    if path.exists():
        if path.is_symlink() or canonical(read(path)) != canonical(value):
            raise ValueError("audit_snapshot_changed")
    else:
        durable(path, value)
    return path
