"""Explicit Target50 task/seed panels, including the historical 68-cell format."""
import re

from .evidence import read


def validate(document, catalog):
    if not isinstance(document, dict) or not isinstance(document.get("cases"), list) or not document["cases"]:
        raise ValueError("Expected a nonempty explicit RoboCasa cases panel")
    if document.get("api", "metaos.robocasa-panel/v1") != "metaos.robocasa-panel/v1":
        raise ValueError("Unknown RoboCasa panel API")
    allowed = {}
    for split, group in catalog["splits"].items():
        for task in group["tasks"]:
            for seed in group["seeds"]:
                if (task, seed) in allowed:
                    raise ValueError("Ambiguous native task catalog")
                allowed[task, seed] = split
    cases = []
    for cell in document["cases"]:
        if (not isinstance(cell, dict) or set(cell) - {"task_id", "seed", "split", "baseline_success"}
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", str(cell.get("task_id", "")))
                or type(cell.get("seed")) is not int or cell["seed"] < 1):
            raise ValueError("Invalid RoboCasa evaluation cell")
        key = cell["task_id"], cell["seed"]
        split = allowed.get(key)
        if split is None or cell.get("split", split) != split:
            raise ValueError("Task, seed or split is outside the native Target50 catalog")
        if "baseline_success" in cell and type(cell["baseline_success"]) is not bool:
            raise ValueError("Baseline outcome must be boolean")
        cases.append({"task_id": key[0], "seed": key[1], "split": split})
    if len({(c["task_id"], c["seed"]) for c in cases}) != len(cases):
        raise ValueError("Duplicate task/seed cells in panel")
    return cases


def load(path, catalog):
    return validate(read(path), catalog)
