"""Native-image entrypoint: bounded startup waits and persistent diagnostics.

Layer this file onto the reviewed native image as /opt/metaos/native_startup.py.
It changes initialization waits only; no actions, scoring or task seeds change.
"""

import hashlib
import json
import os
from pathlib import Path
import runpy
import threading
import time
import traceback


EXPECTED = {
    "robots/robocasa/benchmark_service.py": "bb04ac71bb2b71805d3a913a95ace33a7f1416d1a58294335cfe25c973f8cd30",
    "robots/robocasa/runtime.py": "95aacce6ec57b5b3b0071153e62c2213d332a63a4f3da182592bb4abd472cc19",
    "robots/robocasa/env_client.py": "70c9388de023d4d35dfecb9b3c4173129e086742e7e6841b236bf354adb7f092",
    "roborsi/utils/daemon.py": "e2f43f62691be09233388cb2685dbcf15017eda037863937ba8dadcb810c573e",
    "roborsi/evaluation/benchmark_http.py": "fef47f2d7fe5e5af7adec33105d0c1e361a01f253339c0cdd301f04bb0dd690c",
}


def install(timeout_s, directory, *, source_root=Path("/opt/roborsi")):
    if type(timeout_s) not in (int, float) or not 600 <= timeout_s <= 1800:
        raise ValueError("Native initialization wait must be between 600 and 1800 seconds")
    for name, digest in EXPECTED.items():
        if hashlib.sha256((source_root / name).read_bytes()).hexdigest() != digest:
            raise ValueError("Unsupported native source identity: " + name)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()

    def event(kind, **values):
        row = {"event": kind, "time_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(), **values}
        with lock, (directory / "startup-events.jsonl").open("a") as stream:
            stream.write(json.dumps(row, allow_nan=False) + "\n")
        print(json.dumps(row), flush=True)

    from roborsi.utils.daemon import ProcessDaemon
    from roborsi.utils.rpc import client_utils
    import roborsi.utils.rpc as rpc

    original_start = ProcessDaemon.start

    def start(daemon):
        if daemon.log_path is None:
            daemon.log_path = str(directory / (daemon.name + ".log"))
        event("native_process_start", component=daemon.name)
        return original_start(daemon)

    ProcessDaemon.start = start
    original_wait = client_utils.wait_for_ready

    def wait(client, *, timeout_s=300., daemon=None, **kwargs):
        component = getattr(daemon, "name", "attached_service")
        budget = float(timeout_s)
        if component in {"env_server", "vla_server"} and budget == 600.:
            budget = configured_timeout
        started = time.monotonic()
        event("native_ready_wait", component=component, timeout_s=budget)
        try:
            result = original_wait(client, timeout_s=budget, daemon=daemon, **kwargs)
        except BaseException as exc:
            event("native_ready_failed", component=component, elapsed_s=time.monotonic() - started,
                  error_type=type(exc).__name__, child_exit_code=daemon.poll() if daemon else None)
            traceback.print_exc()
            raise
        event("native_ready", component=component, elapsed_s=time.monotonic() - started)
        return result

    configured_timeout = float(timeout_s)
    client_utils.wait_for_ready = rpc.wait_for_ready = wait

    from robots.robocasa.env_client import RoboCasaEnvClient
    original_reset = RoboCasaEnvClient.reset
    RoboCasaEnvClient._TIMEOUT_S = {**RoboCasaEnvClient._TIMEOUT_S, "env.reset": configured_timeout}

    def reset(client):
        started = time.monotonic()
        event("native_env_reset_start", timeout_s=configured_timeout)
        try:
            result = original_reset(client)
        except BaseException as exc:
            event("native_env_reset_failed", elapsed_s=time.monotonic() - started, error_type=type(exc).__name__)
            traceback.print_exc()
            raise
        event("native_env_reset_done", elapsed_s=time.monotonic() - started)
        return result

    RoboCasaEnvClient.reset = reset
    # The native CLI deliberately forbids --case-dir for benchmarks. Keep its
    # temporary service root, but place the owned episode records on the mount.
    from roborsi.evaluation.benchmark_http import BenchmarkApplication
    original_init = BenchmarkApplication.__init__

    def application_init(app, provider, root):
        return original_init(app, provider, directory / "cases")

    BenchmarkApplication.__init__ = application_init
    event("native_startup_configured", timeout_s=configured_timeout, source_verified=True)


if __name__ == "__main__":
    # This file is outside the native repo; add the reviewed repo before imports.
    import sys
    sys.path.insert(0, "/opt/roborsi")
    install(float(os.environ["METAOS_ROBOCASA_STARTUP_TIMEOUT_S"]), "/tmp/metaos-native-logs")
    runpy.run_module("roborsi.evaluation.service_host", run_name="__main__")
