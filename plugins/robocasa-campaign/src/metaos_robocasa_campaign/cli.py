"""Build a RoboCasa executor + transactional campaign, without episode startup."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from metaos_harness.cli import build

from .executor import inputs


def selected_count(value):
    if value == "all":
        return value
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Choose a positive count or all") from None
    if count < 1:
        raise argparse.ArgumentTypeError("Choose a positive count or all")
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template-bundle", type=Path, required=True)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--composer", type=Path, default=Path("scripts/metaos_local.py"))
    parser.add_argument("--count", type=selected_count, default="all", help="Positive count or all, in explicit panel order")
    parser.add_argument("--infra-retries", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=14400)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    # Configuration loading is read-only: it validates and hashes the sealed
    # Agent inputs, without importing/creating the model Agent or a device.
    local = runpy.run_path(str(args.composer.absolute()))
    bundle = local["verify"](args.template_bundle.absolute())
    app = bundle["components"][bundle["application"]]
    source = bundle["components"][app["bindings"]["context"]]["paths"]["source"]["path"]
    loaded = subprocess.run([app["paths"]["python"]["path"], "-I", "-B", "-c",
        "from metaos_robocasa_harness.agent_service import load_config;import sys;print(load_config(sys.argv[1]).fingerprint)",
        str(Path(source) / "agent.json")], env=local["environment"](), capture_output=True, text=True, timeout=120)
    if loaded.returncode:
        raise ValueError("Cannot identify native Agent configuration; inspect the prepared environment")
    spec = {"api": "metaos.harness-spec/v1", "entrypoint": "campaign", "components": {
        "executor": {"component": "executor.robocasa_local", "config": {
            "template_bundle": str(args.template_bundle.absolute()), "composer": str(args.composer.absolute()),
            "panel": str(args.panel.absolute()), "agent_config_sha256": loaded.stdout.strip(), "timeout_s": args.timeout}},
        "campaign": {"component": "campaign.transactional", "bindings": {"executor": "executor"},
            "config": {"count": args.count, "infra_retries": args.infra_retries}}}}
    if args.count != "all" and args.count > len(inputs(spec["components"]["executor"]["config"])["cases"]):
        raise ValueError("Requested count exceeds the explicit task panel")
    with tempfile.TemporaryDirectory(prefix="robocasa-campaign-") as temporary:
        path = Path(temporary) / "campaign.json"
        path.write_text(json.dumps(spec))
        result = build(path, args.output)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
