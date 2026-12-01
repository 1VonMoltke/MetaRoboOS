"""Resolve an optional rollout probe Harness graph under the native launcher."""
import argparse
import json
from contextlib import contextmanager
from pathlib import Path

CONTRACT = "metaos.robocasa.rollout-probe/v1"


def probe_plan(path):
    from metaos_harness.cli import read
    from metaos_harness.graph import resolve

    resolved = resolve(read(path))
    descriptor = resolved.plans[resolved.spec["entrypoint"]]["descriptor"]
    if (descriptor["provides"] != CONTRACT
            or descriptor["semantics"].get("benchmark") != "robocasa365"):
        raise ValueError("Expected a RoboCasa rollout probe entrypoint")
    return resolved


@contextmanager
def open_probe(resolved):
    from metaos_harness.graph import Host

    with Host(resolved) as probe:
        if not callable(getattr(probe, "reset", None)) or not callable(getattr(probe, "step", None)):
            raise TypeError("Invalid rollout probe interface")
        yield probe


def main():
    parser = argparse.ArgumentParser(description="Check a RoboCasa rollout probe locally")
    parser.add_argument("spec", type=Path)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    resolved = probe_plan(args.spec)
    if args.plan_only:
        plan = resolved.plans[resolved.spec["entrypoint"]]
        print(json.dumps(plan))
        return
    with open_probe(resolved) as probe:
        print(json.dumps({"mode": probe.mode, "model": probe.name, "weights_sha256": probe.model_sha256}))


if __name__ == "__main__":
    main()
