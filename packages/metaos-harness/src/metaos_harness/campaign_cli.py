"""Run transactional campaigns through a separately installed executor provider."""
import argparse
import json
from pathlib import Path
import signal

from .cli import build, read, verify
from .graph import Host, digest, resolve


def _campaign_graph(resolved):
    alias = resolved.spec["entrypoint"]
    if resolved.plans[alias]["descriptor"]["provides"] != "metaos.campaign/v1":
        raise ValueError("Entrypoint must provide metaos.campaign/v1")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    diagnostic = sub.add_parser("diagnose", help="Export safe, verified offline campaign evidence; no providers opened")
    source = diagnostic.add_mutually_exclusive_group(required=True)
    source.add_argument('--campaign', type=Path)
    source.add_argument('--preflight', type=Path)
    diagnostic.add_argument("--output", type=Path, required=True)
    manifest = sub.add_parser('manifest', help='Export a verified local experiment manifest; no providers opened')
    manifest.add_argument('--campaign', type=Path, required=True)
    manifest.add_argument('--output', type=Path, required=True)
    report = sub.add_parser('report', help='Report accepted scores separately by frozen revision')
    report.add_argument('--campaign', type=Path, required=True, action='append')
    report.add_argument('--output', type=Path, required=True)
    for command in ("plan", "build"):
        child = sub.add_parser(command, help="Resolve declarations without opening providers")
        child.add_argument("--spec", type=Path, required=True)
        if command == "build":
            child.add_argument("--output", type=Path, required=True)
    for command in ("verify", "preflight", "run"):
        child = sub.add_parser(command)
        child.add_argument("--bundle", type=Path, required=True)
        if command in {'run', 'preflight'}:
            child.add_argument("--output", type=Path, required=True)
        if command == 'run':
            child.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if args.command in {'manifest', 'report'}:
        from .experiments import export_manifest, revision_report
        result = (export_manifest(args.campaign, args.output) if args.command == 'manifest'
            else revision_report(args.campaign, args.output))
    elif args.command == "diagnose":
        if args.preflight is not None:
            from .preflight import export_preflight
            result = export_preflight(args.preflight, args.output)
        else:
            from .diagnostics import export_campaign
            result = export_campaign(args.campaign, args.output)
    elif args.command in {"plan", "build"}:
        resolved = resolve(read(args.spec))
        _campaign_graph(resolved)
        result = ({"api": "metaos.harness-plan/v1", "fingerprint": digest(resolved.lock),
                   "order": resolved.order, "plans": resolved.plans, "providers_opened": False}
                  if args.command == "plan" else build(args.spec, args.output))
    else:
        resolved, expected = verify(args.bundle)
        _campaign_graph(resolved)
        if args.command == "verify":
            result = {"verified": True, "fingerprint": digest(expected)}
        else:
            def interrupted(*_):
                raise KeyboardInterrupt()
            previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
            try:
                with Host(resolved, {"fingerprint": digest(expected), "harness_lock": expected,
                          "run_dir": str(args.output.absolute())},
                          expected_lock=expected) as campaign:
                    from .campaign import CampaignAPI
                    if not isinstance(campaign, CampaignAPI):
                        raise TypeError("Entrypoint does not implement metaos.campaign/v1")
                    result = campaign.preflight() if args.command == 'preflight' else campaign.run(resume=args.resume)
            finally:
                for sig, callback in previous.items():
                    signal.signal(sig, callback)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return (0 if args.command not in {'run', 'preflight'} or result['status'] in {'completed', 'preflight_passed'}
        else 130 if result['status'] == 'cancelled' else 2)


if __name__ == "__main__":
    raise SystemExit(main())
