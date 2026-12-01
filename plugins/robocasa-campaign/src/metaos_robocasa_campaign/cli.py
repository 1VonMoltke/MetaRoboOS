"""Build a RoboCasa executor + transactional campaign, without episode startup."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from metaos_harness.cli import build

from .executor import inputs
from .policy import identify_agent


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
    parser.add_argument('--preflight-policy', type=Path, help='Public resource-probe policy JSON, frozen into executor config')
    parser.add_argument("--gpu-mode", choices=("fixed", "hold", "auto"), default="fixed")
    parser.add_argument("--gpu-device", type=int, action="append", help="Eligible index, repeat to allow multiple")
    parser.add_argument("--gpu-min-free-mib", type=int, help="Minimum free VRAM in hold/auto (default 18432)")
    parser.add_argument("--gpu-wait-s", type=float, help="GPU allocation wait budget (default 600)")
    parser.add_argument("--gpu-lock-dir", type=Path, help="Shared host directory for cooperative GPU locks")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    gpu_options = {k: v for k, v in {
        "devices": args.gpu_device, "min_free_mib": args.gpu_min_free_mib,
        "wait_s": args.gpu_wait_s, "lock_dir": str(args.gpu_lock_dir.absolute()) if args.gpu_lock_dir else None,
    }.items() if v is not None}
    if args.gpu_mode == "fixed" and gpu_options:
        parser.error("GPU allocation options require hold or auto")
    # Configuration loading is read-only: it validates and hashes the sealed
    # Agent inputs, without importing/creating the model Agent or a device.
    local = runpy.run_path(str(args.composer.absolute()))
    bundle = local["verify"](args.template_bundle.absolute())
    app = bundle["components"][bundle["application"]]
    source = bundle["components"][app["bindings"]["context"]]["paths"]["source"]["path"]
    loaded = identify_agent(app['paths']['python']['path'], Path(source) / 'agent.json', local['environment']())
    spec = {"api": "metaos.harness-spec/v1", "entrypoint": "campaign", "components": {
        "executor": {"component": "executor.robocasa_local", "config": {
            "template_bundle": str(args.template_bundle.absolute()), "composer": str(args.composer.absolute()),
            "panel": str(args.panel.absolute()), "agent_config_sha256": loaded['fingerprint'],
            "agent_policy": loaded, "timeout_s": args.timeout}},
        "campaign": {"component": "campaign.transactional", "bindings": {"executor": "executor"},
            "config": {"count": args.count, "infra_retries": args.infra_retries}}}}
    if args.preflight_policy is not None:
        spec['components']['executor']['config']['preflight'] = json.loads(args.preflight_policy.read_text())
    if args.gpu_mode != "fixed":
        spec["components"]["executor"]["config"]["gpu"] = {"mode": args.gpu_mode, **gpu_options}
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
