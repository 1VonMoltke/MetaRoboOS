"""CLI/service resource adapter; no inference proxy or action retry."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import threading

from metaos_runtime.process import atomic_json
from .config import fingerprint, load
from .connection import Connection, ConnectionFailure, probe


def resource(config_path, python, output):
    config = load(config_path)
    if not python.is_absolute() or not python.is_file() or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", output.name):
        raise ValueError("Use an installed absolute Python and an identifier for the resource directory")
    paths = {"python": {"path": str(python), "mode": "python"}, "config": {"path": "connection.json", "mode": "file"}}
    env = [config["api_key_env"]]
    if "ssh" in config:
        for key in ("binary", "known_hosts"):
            if not Path(config["ssh"][key]).is_file():
                raise ValueError("Missing public SSH input")
            paths[key.replace("_", "-")] = {"path": config["ssh"][key], "mode": "file"}
        env.append(config["ssh"]["identity_file_env"])
    workspace = "{run.directory}/connections/" + output.name
    desc = {"api": "metaos.local-resource/v1", "kind": "service", "provides": ["model.chat/v1", "metaos.model-connection/v1"],
        "paths": paths, "env": sorted(set(env)), "endpoint": config["endpoint"],
        "health_url": "http://127.0.0.1:{self.port}/health",
        "command": ["{self.paths.python}", "-I", "-B", "-m", "metaos_model_connection", "serve",
            "--config", "{self.paths.config}", "--workspace", workspace, "--health-port", "{self.port}"],
        "startup_timeout_s": config["policy"]["startup_timeout_s"] + 5,
        "cleanup_timeout_s": config["policy"]["cleanup_timeout_s"] + config["policy"]["request_timeout_s"] + 5,
        "cleanup_report": workspace + "/cleanup.json",
        "outputs": {"endpoint": config["endpoint"], "model_name": config["model"], "connection_fingerprint": fingerprint(config)}}
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    atomic_json(output / "connection.json", config)
    atomic_json(output / "resource.json", desc)
    return {"status": "prepared", "resource": str(output), "config_fingerprint": fingerprint(config),
        "model_contacted": False, "tunnel_started": False}


def serve(config, workspace, health_port):
    stopping = threading.Event()
    connection = Connection(config, workspace, stopping=stopping)
    class Health(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            report = connection.snapshot()
            status = 404 if self.path != "/health" else 200 if report["state"] == "ready" else 503
            payload = json.dumps(report).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = ThreadingHTTPServer(("127.0.0.1", health_port), Health)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    previous = {sig: signal.signal(sig, lambda *_: stopping.set()) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        result = connection.run()
        print(json.dumps({"status": "closed", "failure": connection.snapshot()["failure"],
            "cleanup_confirmed": connection.snapshot()["cleanup_confirmed"]}))
        return result if connection.snapshot()["cleanup_confirmed"] else 3
    finally:
        stopping.set()
        server.shutdown()
        server.server_close()
        thread.join(2)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for name in ("validate", "probe", "serve", "resource", "attach-robocasa"):
        child = sub.add_parser(name)
        child.add_argument("--config", type=Path, required=True)
        if name == "serve":
            child.add_argument("--workspace", type=Path, required=True)
            child.add_argument("--health-port", type=int, default=0)
        if name in {"resource", "attach-robocasa"}:
            child.add_argument("--python", type=Path, required=True)
            child.add_argument("--output", type=Path, required=True)
        if name == "attach-robocasa":
            child.add_argument("--template-bundle", type=Path, required=True)
            child.add_argument("--composer", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = load(args.config)
        if args.operation == "serve":
            return serve(config, args.workspace, args.health_port)
        if args.operation == "probe":
            result = probe(config)
        elif args.operation == "resource":
            result = resource(args.config, args.python, args.output)
        elif args.operation == "attach-robocasa":
            from .assembly import attach
            result = attach(args.config, args.python, args.template_bundle, args.composer, args.output)
        else:
            result = {"status": "valid", "config_fingerprint": fingerprint(config), "model_contacted": False,
                "tunnel_started": False}
        print(json.dumps(result))
        return 0
    except ConnectionFailure as exc:
        print(json.dumps({"status": "rejected", "error": exc.diagnostic}))
        return 2
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # Never echo config values, HTTP bodies or exception messages.
        print(json.dumps({"status": "rejected", "error": {"code": "connection_configuration_invalid",
            "exception": type(exc).__name__}}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
