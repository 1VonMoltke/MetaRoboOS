"""Connection classification, real OpenSSH ownership and local service closure."""
import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from metaos_model_connection import Connection, ConnectionFailure, fingerprint, probe, validate
from metaos_model_connection.cli import resource
from metaos_runtime.process import alive, process_identity

ROOT = Path(__file__).absolute().parents[1]
spec = importlib.util.spec_from_file_location("connection_local", ROOT / "scripts/metaos_local.py")
local = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local)


def wait(condition, timeout=8.):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = condition()
        if result:
            return result
        time.sleep(.02)
    raise TimeoutError("Connection condition not observed")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ModelServer:
    def __init__(self):
        self.mode, self.calls = "ready", []
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                owner.calls.append("POST")
                self.send_error(500)
            def do_GET(self):
                owner.calls.append(self.path)
                if self.headers.get("Authorization") != "Bearer fixture-secret":
                    status = 401
                else:
                    status = {"auth": 401, "unhealthy": 503, "redirect": 302}.get(owner.mode, 200)
                payload = json.dumps({"data": [{"id": "wrong" if owner.mode == "wrong" else "fixture-model"}]}).encode()
                if owner.mode == "invalid":
                    payload = b'not JSON'
                if owner.mode == "large":
                    payload = b'x' * 65537
                try:
                    self.send_response(status)
                    if status == 302:
                        self.send_header("Location", "http://127.0.0.1:1/credential-trap")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    if owner.mode == "slow":
                        for byte in payload:
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                            time.sleep(.1)
                    else:
                        self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        parent = Path(os.environ.get("METAOS_TEST_ROOT", tempfile.gettempdir()))
        parent.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix=self._testMethodName + "-", dir=parent))
        self.env = patch.dict(os.environ, {"CONNECTION_TEST_KEY": "fixture-secret"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.model = ModelServer()
        self.addCleanup(self.model.close)

    def config(self, **policy):
        return {"api": "metaos.model-connection/v1", "endpoint": f"http://127.0.0.1:{self.model.port}/v1",
            "model": "fixture-model", "api_key_env": "CONNECTION_TEST_KEY", "policy": {
                "startup_timeout_s": 2., "outage_timeout_s": 1., "request_timeout_s": .3,
                "poll_interval_s": .05, "retry_interval_s": .05, "cleanup_timeout_s": 1., **policy}}

    def failure(self, config, code):
        with self.assertRaises(ConnectionFailure) as caught:
            probe(config)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn("fixture-secret", json.dumps(caught.exception.diagnostic))
        return caught.exception.diagnostic

    def start(self, config):
        connection = Connection(config, self.root / "connection")
        result = []
        thread = threading.Thread(target=lambda: result.append(connection.run()))
        thread.start()
        def close():
            connection.stopping.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            for row in connection.snapshot()["tunnels"]:
                self.assertFalse(alive(row["identity"]))
        self.addCleanup(close)
        return connection, thread, result

    def ssh(self, config):
        directory = self.root / "ssh"
        directory.mkdir(mode=0o700)
        for name in ("host", "client"):
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(directory / name)],
                check=True, capture_output=True, timeout=10)
        (directory / "authorized_keys").write_bytes((directory / "client.pub").read_bytes())
        (directory / "authorized_keys").chmod(0o600)
        port = free_port()
        conf = directory / "sshd_config"
        conf.write_text(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {directory / 'host'}\n"
            f"PidFile {directory / 'sshd.pid'}\nAuthorizedKeysFile {directory / 'authorized_keys'}\n"
            f"AllowUsers {getpass.getuser()}\nUsePAM no\nStrictModes no\nPasswordAuthentication no\n"
            "KbdInteractiveAuthentication no\nPubkeyAuthentication yes\nUseDNS no\nLogLevel ERROR\n")
        stream = (directory / "sshd.log").open("w")
        process = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(conf)],
            stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        identity = process_identity(process.pid)
        local.write(directory / "fixture-owner.json", {"identity": identity, "fixture_only": True})
        def close():
            if process.poll() is None:
                process.terminate()
                process.wait(5)
            stream.close()
            self.assertFalse(alive(identity))
        self.addCleanup(close)
        def ready():
            if process.poll() is not None:
                raise RuntimeError((directory / "sshd.log").read_text())
            try:
                with socket.create_connection(("127.0.0.1", port), .1):
                    return True
            except OSError:
                return False
        wait(ready)
        known_hosts = directory / "known_hosts"
        known_hosts.write_text(f"[127.0.0.1]:{port} " + (directory / "host.pub").read_text())
        os.environ["CONNECTION_TEST_IDENTITY"] = str(directory / "client")
        self.addCleanup(os.environ.pop, "CONNECTION_TEST_IDENTITY", None)
        return {**config, "endpoint": f"http://127.0.0.1:{free_port()}/v1", "ssh": {
            "binary": "/usr/bin/ssh", "host": "127.0.0.1", "port": port, "user": getpass.getuser(),
            "remote_port": self.model.port, "known_hosts": str(known_hosts), "identity_file_env": "CONNECTION_TEST_IDENTITY"}}

    def test_declaration_rejects_secrets_and_unsafe_fields_without_network(self):
        for change in ({"endpoint": "http://user:password@host/v1"}, {"api_key": "fixture-secret"},
                {"api_key_env": "bad variable"}, {"policy": {"startup_timeout_s": True}}, {"health_path": "//elsewhere"}):
            with self.subTest(change=tuple(change)):
                with self.assertRaises(ValueError):
                    validate({**self.config(), **change})
        self.assertEqual(self.model.calls, [])

    def test_probe_authenticates_and_checks_model_without_inference(self):
        self.assertEqual(probe(self.config())["status"], "ready")
        self.assertEqual(self.model.calls, ["/health", "/v1/models"])

    def test_probe_classifies_auth_service_identity_and_protocol_errors(self):
        for mode, code in (("auth", "model_authentication_failed"), ("unhealthy", "model_unhealthy"),
                ("wrong", "model_identity_mismatch"), ("invalid", "model_protocol_invalid"),
                ("large", "model_response_too_large"), ("redirect", "model_redirect_rejected")):
            with self.subTest(mode=mode):
                self.model.mode = mode
                diagnostic = self.failure(self.config(), code)
                self.assertEqual(diagnostic["retryable"], mode == "unhealthy")
        self.assertNotIn("POST", self.model.calls)

    def test_missing_listener_and_missing_credential_are_distinct(self):
        config = {**self.config(), "endpoint": f"http://127.0.0.1:{free_port()}/v1"}
        self.failure(config, "model_listener_missing")
        with patch.dict(os.environ, {"CONNECTION_TEST_KEY": ""}):
            self.failure(config, "model_credentials_missing")

    def test_slow_body_respects_request_budget(self):
        self.model.mode = "slow"
        started = time.monotonic()
        self.failure(self.config(request_timeout_s=.15), "model_timeout")
        self.assertLess(time.monotonic() - started, .6)

    def test_shared_outage_recovers_without_owning_or_stopping_upstream(self):
        connection, thread, result = self.start(self.config())
        wait(lambda: connection.snapshot()["state"] == "ready")
        self.model.mode = "unhealthy"
        wait(lambda: connection.snapshot()["state"] == "recovering")
        self.model.mode = "ready"
        wait(lambda: connection.snapshot()["state"] == "ready")
        connection.stopping.set()
        thread.join(3)
        self.assertEqual(result, [0])
        self.assertEqual(connection.snapshot()["tunnels"], [])
        self.assertIsNone(connection.snapshot()["first_error"])
        self.assertEqual(probe(self.config())["status"], "ready")

    def test_persistent_outage_is_bounded_and_terminal_cause_survives_close(self):
        self.model.mode = "unhealthy"
        connection, thread, result = self.start(self.config(startup_timeout_s=.3))
        thread.join(2)
        self.assertEqual(result, [2])
        self.assertEqual(connection.snapshot()["failure"]["code"], "model_unhealthy")
        self.assertTrue(connection.snapshot()["cleanup_confirmed"])
        rows = (self.root / "connection/diagnostics.jsonl").read_text().splitlines()
        self.assertEqual(len(rows), 1)

    def test_real_ssh_forward_and_recovery_only_replace_owned_child(self):
        config = self.ssh(self.config(startup_timeout_s=5., outage_timeout_s=3.))
        connection, thread, result = self.start(config)
        wait(lambda: connection.snapshot()["state"] == "ready")
        first = connection.snapshot()["tunnels"][0]["identity"]
        os.kill(first["pid"], signal.SIGTERM)
        wait(lambda: len(connection.snapshot()["tunnels"]) == 2 and connection.snapshot()["state"] == "ready")
        self.assertFalse(alive(first))
        self.assertNotEqual(connection.snapshot()["tunnels"][1]["identity"], first)
        self.assertEqual(probe(config)["status"], "ready")
        connection.stopping.set()
        thread.join(3)
        self.assertEqual(result, [0])
        self.assertTrue(connection.snapshot()["cleanup_confirmed"])
        self.assertEqual(probe(self.config())["status"], "ready")

    def test_owned_tunnel_refuses_shared_listening_port(self):
        config = self.ssh(self.config())
        config["endpoint"] = self.config()["endpoint"]
        connection, thread, result = self.start(config)
        thread.join(2)
        self.assertEqual(result, [2])
        self.assertEqual(connection.snapshot()["failure"]["code"], "tunnel_port_in_use")
        self.assertTrue(connection.snapshot()["cleanup_confirmed"])
        self.assertEqual(connection.snapshot()["tunnels"], [])
        self.assertEqual(probe(self.config())["status"], "ready")

    def test_real_ssh_rejects_host_key_and_authentication_without_retrying(self):
        config = self.ssh(self.config(startup_timeout_s=4.))
        directory = self.root / "ssh"
        known = Path(config["ssh"]["known_hosts"])
        known.write_text(f"[127.0.0.1]:{config['ssh']['port']} " + (directory / "client.pub").read_text())
        connection, thread, result = self.start(config)
        thread.join(5)
        self.assertEqual(result, [2])
        self.assertEqual(connection.snapshot()["failure"]["code"], "tunnel_host_key_failed")
        self.assertEqual(len(connection.snapshot()["tunnels"]), 1)
        self.assertTrue(connection.snapshot()["cleanup_confirmed"])
        known.write_text(f"[127.0.0.1]:{config['ssh']['port']} " + (directory / "host.pub").read_text())
        (directory / "authorized_keys").write_text("")
        other = Connection(config, self.root / "auth-connection")
        self.assertEqual(other.run(), 2)
        self.assertEqual(other.snapshot()["failure"]["code"], "tunnel_authentication_failed")
        self.assertTrue(other.snapshot()["cleanup_confirmed"])
        for row in other.snapshot()["tunnels"]:
            self.assertFalse(alive(row["identity"]))

    def test_real_ssh_has_a_global_restart_limit(self):
        config = self.ssh(self.config(startup_timeout_s=4., max_tunnel_starts=1))
        connection, thread, result = self.start(config)
        wait(lambda: connection.snapshot()["state"] == "ready")
        os.kill(connection.snapshot()["tunnels"][0]["pid"], signal.SIGTERM)
        thread.join(3)
        self.assertEqual(result, [2])
        self.assertEqual(connection.snapshot()["failure"]["code"], "tunnel_restart_budget_exhausted")
        self.assertEqual(len(connection.snapshot()["tunnels"]), 1)
        self.assertTrue(connection.snapshot()["cleanup_confirmed"])

    def test_cancelling_startup_neither_retries_actions_nor_invents_failure(self):
        self.model.mode = "unhealthy"
        connection, thread, result = self.start(self.config(startup_timeout_s=4.))
        wait(lambda: connection.snapshot()["state"] == "waiting")
        started = time.monotonic()
        connection.stopping.set()
        thread.join(1)
        self.assertEqual(result, [0])
        self.assertLess(time.monotonic() - started, 1.)
        self.assertIsNone(connection.snapshot()["first_error"])
        self.assertFalse((self.root / "connection/diagnostics.jsonl").exists())
        self.assertNotIn("POST", self.model.calls)

    def test_forced_owned_child_cleanup_remains_unconfirmed(self):
        config = self.ssh(self.config(startup_timeout_s=4., cleanup_timeout_s=.1))
        binary = self.root / "ignore-stop"
        binary.write_text("#!" + sys.executable + "\nimport signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
            f"open({str(self.root / 'child-ready')!r},'w').close()\ntime.sleep(30)\n")
        binary.chmod(0o700)
        config["ssh"]["binary"] = str(binary)
        connection, thread, result = self.start(config)
        wait(lambda: (self.root / "child-ready").exists())
        connection.stopping.set()
        thread.join(3)
        self.assertEqual(result, [0])
        self.assertFalse(connection.snapshot()["cleanup_confirmed"])
        self.assertFalse(connection._stop())
        marker = json.loads((self.root / "connection/cleanup.json").read_text())
        self.assertTrue(marker["forced"])
        self.assertFalse(marker["cleanup_confirmed"])
        self.assertFalse(alive(connection.snapshot()["tunnels"][0]["identity"]))

    def test_resource_generation_is_offline_and_locks_public_ssh_inputs(self):
        config = self.ssh(self.config())
        path = self.root / "config.json"
        path.write_text(json.dumps(config))
        output = self.root / "model"
        result = resource(path, Path(sys.executable).absolute(), output)
        self.assertFalse(result["model_contacted"])
        desc = json.loads((output / "resource.json").read_text())
        self.assertEqual(set(desc["env"]), {"CONNECTION_TEST_KEY", "CONNECTION_TEST_IDENTITY"})
        self.assertIn("known-hosts", desc["paths"])
        self.assertNotIn("fixture-secret", (output / "resource.json").read_text())
        self.assertEqual(self.model.calls, [])

    def test_cleanup_report_rejects_missing_forged_owner_and_live_children(self):
        path = self.root / "cleanup.json"
        desc = {"cleanup_report": str(path)}
        identity = process_identity()
        owner = {"pid": identity["pid"], "identity": [identity["start_ticks"], identity["boot_id"]]}
        self.assertFalse(local.service_cleanup(desc, {}, self.root, owner)["confirmed"])
        marker = {"api": "metaos.service-cleanup/v1", "owner": identity, "cleanup_confirmed": True,
            "forced": False, "resources": []}
        path.write_text(json.dumps(marker))
        self.assertTrue(local.service_cleanup(desc, {}, self.root, owner)["confirmed"])
        marker["resources"] = [{"kind": "process", "state": "exited", "pid": identity["pid"], "identity": identity,
            "exit_code": 0, "forced": False, "stop_confirmed": True}]
        path.write_text(json.dumps(marker))
        self.assertFalse(local.service_cleanup(desc, {}, self.root, owner)["confirmed"])

        marker["resources"] = []
        marker["owner"] = {**identity, "pid": 1}
        path.write_text(json.dumps(marker))
        self.assertFalse(local.service_cleanup(desc, {}, self.root, owner)["confirmed"])

    def composition(self, config, app=None):
        pool = self.root / "pool"
        local.init_pool(pool, ROOT / "evidence/p1p2-latest.json")
        for name in ("mock", "mock-check"):
            path = pool / name / "resource.json"
            desc = local.read(path)
            desc["paths"]["python"]["path"] = sys.executable
            desc.setdefault("requires", {})["connection"] = ("metaos.model-connection/v1" if name == "mock" else "model.chat/v1")
            if app is not None and name == "mock-check":
                script = self.root / "app.py"
                script.write_text(app)
                desc["paths"]["script"]["path"] = str(script)
                desc["command"] = ["{self.paths.python}", "-I", "-B", "{self.paths.script}"]
            local.write(path, desc)
        spec_path = pool / "mock.json"
        spec = local.read(spec_path)
        spec["components"]["connection"] = {"resource": "model_connection"}
        for name in ("system", "harness"):
            spec["components"][name].setdefault("bindings", {})["connection"] = "connection"
        local.write(spec_path, spec)
        declaration = self.root / "connection-config.json"
        local.write(declaration, config)
        resource(declaration, Path(sys.executable), pool / "model_connection")
        return pool, spec_path

    def test_real_composition_gates_os_runs_actions_and_audits_ssh_closure(self):
        config = self.ssh(self.config(startup_timeout_s=5.))
        pool, spec = self.composition(config)
        bundle = self.root / "bundle"
        local.build(spec, pool, bundle)
        self.assertEqual(self.model.calls, [])
        self.assertEqual(local.read(bundle / "bundle.json")["order"][0], "connection")
        run = self.root / "run"
        result = local.run(bundle, run, 30)
        self.assertEqual(result["status"], "application_completed")
        self.assertTrue(result["cleanup_confirmed"])
        report = local.read(run / "run.json")
        self.assertTrue(report["services_cleanup"]["connection"]["confirmed"])
        self.assertEqual([row["case"] for row in local.read(run / "actions.json")["cases"]], ["normal", "cancel", "expire"])
        for row in report["processes"]:
            self.assertNotEqual(local.proc_identity(row["pid"]), tuple(row["identity"]))
        marker = local.read(run / "connections/model_connection/cleanup.json")
        for row in marker["resources"]:
            self.assertFalse(alive(row["identity"]))
        self.assertEqual(probe(self.config())["status"], "ready")
        self.assertNotIn("POST", self.model.calls)
        from metaos_robocasa_campaign.resources import observe
        audit = observe(run, image="sha256:" + "a" * 64, docker_host=None,
            bundle_fingerprint=report["bundle_fingerprint"],
            services={"connection": "connections/model_connection/cleanup.json"}, system_alias="system")
        self.assertTrue(audit["confirmed"], audit)

    def test_connection_failure_before_os_has_explicit_nonlaunch_evidence(self):
        self.model.mode = "unhealthy"
        pool, spec = self.composition(self.config(startup_timeout_s=.2), "raise AssertionError('must not run')\n")
        bundle = self.root / "bundle"
        local.build(spec, pool, bundle)
        run = self.root / "run"
        result = local.run(bundle, run, 15)
        report = local.read(run / "run.json")
        self.assertEqual(result["status"], "infrastructure_error")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertTrue(report["system_not_started"])
        self.assertEqual(report["launches"]["system"]["state"], "not_attempted")
        self.assertEqual([row["alias"] for row in report["processes"]], ["connection"])
        self.assertFalse((run / "managed").exists())
        state = local.read(run / "connections/model_connection/connection.json")
        self.assertEqual(state["first_error"]["code"], "model_unhealthy")
        from metaos_robocasa_campaign.resources import observe
        audit = observe(run, image="sha256:" + "a" * 64, docker_host=None,
            bundle_fingerprint=report["bundle_fingerprint"],
            services={"connection": "connections/model_connection/cleanup.json"}, system_alias="system")
        self.assertTrue(audit["confirmed"], audit)

    def test_runtime_connection_failure_stops_owned_application_without_replay(self):
        pool, spec = self.composition(self.config(outage_timeout_s=.25),
            "from pathlib import Path\nimport time\nPath('app-started').write_text('once')\ntime.sleep(20)\n")
        bundle = self.root / "bundle"
        local.build(spec, pool, bundle)
        run = self.root / "run"
        def disrupt():
            wait(lambda: (run / "app-started").is_file())
            self.model.mode = "unhealthy"
        thread = threading.Thread(target=disrupt)
        thread.start()
        try:
            result = local.run(bundle, run, 15)
        finally:
            thread.join(9)
        self.assertFalse(thread.is_alive())
        report = local.read(run / "run.json")
        self.assertEqual(result["status"], "infrastructure_error")
        self.assertEqual(report["execution_error"]["stage"], "service.run")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertEqual((run / "app-started").read_text(), "once")
        self.assertEqual(local.read(run / "connections/model_connection/connection.json")["failure"]["code"], "model_unhealthy")
        self.assertNotIn("POST", self.model.calls)

    def test_missing_declared_child_cleanup_blocks_completed_application(self):
        pool, spec = self.composition(self.config(), "pass\n")
        path = pool / "model_connection/resource.json"
        desc = local.read(path)
        desc["cleanup_report"] = "{run.directory}/missing-cleanup.json"
        local.write(path, desc)
        bundle = self.root / "bundle"
        local.build(spec, pool, bundle)
        result = local.run(bundle, self.root / "run", 15)
        self.assertEqual(result["status"], "cleanup_unconfirmed")
        self.assertFalse(result["cleanup_confirmed"])
        self.assertTrue(local.read(self.root / "run/connections/model_connection/cleanup.json")["cleanup_confirmed"])

    def test_attach_derives_locked_bundle_and_refuses_model_policy_changes(self):
        from metaos_model_connection.assembly import attach
        pool = self.root / "pool"
        local.init_pool(pool, ROOT / "evidence/p1p2-latest.json")
        for name in ("mock", "mock-check"):
            path = pool / name / "resource.json"
            desc = local.read(path)
            desc["paths"]["python"]["path"] = sys.executable
            if name == "mock-check":
                desc["requires"]["context"] = "robocasa.context/v1"
                desc["env"] = ["OPENAI_API_KEY"]
            local.write(path, desc)
        context = pool / "context"
        (context / "source").mkdir(parents=True)
        config = {**self.config(), "api_key_env": "OPENAI_API_KEY"}
        local.write(context / "source/agent.json", {"runtime": {"llm": {"model": config["model"], "base_url": config["endpoint"]}}})
        local.write(context / "resource.json", {"api": local.RESOURCE_API, "kind": "asset", "provides": ["robocasa.context/v1"],
            "paths": {"source": {"path": "source", "mode": "tree"}}, "outputs": {"config": "{self.paths.source}/agent.json"}})
        spec_path = pool / "mock.json"
        spec = local.read(spec_path)
        spec["components"]["context"] = {"resource": "context"}
        spec["components"]["harness"]["bindings"]["context"] = "context"
        local.write(spec_path, spec)
        bundle = self.root / "template"
        local.build(spec_path, pool, bundle)
        before = (bundle / "bundle.json").read_bytes()
        declaration = self.root / "declaration.json"
        local.write(declaration, config)
        derived = attach(declaration, Path(sys.executable), bundle, ROOT / "scripts/metaos_local.py", self.root / "derived")
        self.assertFalse(derived["model_contacted"])
        self.assertEqual((bundle / "bundle.json").read_bytes(), before)
        self.assertEqual(local.verify(Path(derived["bundle"]))["order"][0], "model_connection")
        self.assertEqual(self.model.calls, [])
        local.write(declaration, {**config, "model": "other-model"})
        with self.assertRaisesRegex(ValueError, "must match"):
            attach(declaration, Path(sys.executable), bundle, ROOT / "scripts/metaos_local.py", self.root / "rejected")
        self.assertFalse((self.root / "rejected").exists())
