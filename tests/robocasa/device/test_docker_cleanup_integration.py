"""Opt-in Docker CPU test: remove succeeds but its client reply is lost.

Set METAOS_TEST_DOCKER_HOST (local unix socket) and METAOS_TEST_DOCKER_IMAGE
(an existing sha256 image with python). No image pull, GPU or episode is used.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

from metaos_contracts.lifecycle import Deadline, deadline_scope
from metaos_runtime.native import cleanup_native
from metaos_diagnostics import append_error, error


@unittest.skipUnless(os.environ.get("METAOS_TEST_DOCKER_HOST") and os.environ.get("METAOS_TEST_DOCKER_IMAGE"),
    "Requires an explicitly selected local Docker daemon and existing image")
class DockerCleanupIntegrationTests(unittest.TestCase):
    def test_lost_remove_reply_is_reconciled_against_real_daemon(self):
        host, image = os.environ["METAOS_TEST_DOCKER_HOST"], os.environ["METAOS_TEST_DOCKER_IMAGE"]
        self.assertTrue(host.startswith("unix:///"))
        self.assertRegex(image, r"^sha256:[a-f0-9]{64}$")
        owner = uuid.uuid4().hex
        name = "metaos-cleanup-test-" + owner
        env = {**os.environ, "DOCKER_HOST": host}
        original = subprocess.run
        def docker(*args, **kwargs):
            return original(["docker", *args], env=env, capture_output=True, text=True, timeout=30, **kwargs)
        identifier = None
        try:
            started = docker("run", "--detach", "--name", name, "--label", "metaos.owner=" + owner,
                "--network", "none", "--entrypoint", "python", image, "-c", "import time; time.sleep(300)")
            self.assertEqual(started.returncode, 0, "CPU fixture container did not start")
            identifier = started.stdout.strip()
            self.assertRegex(identifier, r"^[a-f0-9]{64}$")
            with tempfile.TemporaryDirectory() as root:
                journal = Path(root) / "runtime/components/sim/native-cpu/native-runtime.json"
                journal.parent.mkdir(parents=True)
                journal.write_text(json.dumps({"name": name, "owner": owner, "image": image,
                    "docker_host": host, "container_id": identifier}))
                diagnostic = journal.parent / "diagnostics.jsonl"
                self.assertTrue(append_error(diagnostic, error("native.fixture", "fixture_failure", context={
                    "container_id": identifier, "container_name": name, "container_owner": owner, "image": image})))
                removes = []
                def lose_remove_reply(args, **kwargs):
                    result = original(args, **kwargs)
                    if args[:3] == ["docker", "rm", "--force"]:
                        self.assertEqual(result.returncode, 0, "Fixture remove did not succeed")
                        removes.append(args[-1])
                        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                    return result
                with patch("metaos_runtime.native.subprocess.run", side_effect=lose_remove_reply), deadline_scope(Deadline.after(90.)):
                    result = cleanup_native(root)
                self.assertEqual(removes, [identifier])
                self.assertTrue(result[0]["container_absent"])
                self.assertFalse(result[0]["physical_stop_confirmation"])
                self.assertTrue(json.loads(journal.read_text())["cleanup"]["container_absent"])
                retained = json.loads(diagnostic.read_text())["error"]
                self.assertEqual(retained["correlation"]["container_id"], identifier)
                self.assertEqual(retained["code"], "fixture_failure")
                checked = docker("inspect", name)
                self.assertNotEqual(checked.returncode, 0)
                self.assertIn("No such", checked.stderr)
        finally:
            # Also handles a failure after daemon acceptance but before ID receipt.
            checked = docker("inspect", name)
            if checked.returncode == 0:
                detail = json.loads(checked.stdout)[0]
                if (detail["Config"].get("Labels", {}).get("metaos.owner") == owner
                        and detail["Image"] == image and identifier in {None, detail["Id"]}):
                    removed = docker("rm", "--force", detail["Id"])
                    self.assertEqual(removed.returncode, 0, "Owned CPU fixture cleanup failed")
