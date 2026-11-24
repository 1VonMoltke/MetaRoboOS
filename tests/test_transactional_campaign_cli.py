"""Installed-provider CLI, inherited lock and actual composer/Manager/Worker."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).absolute().parents[1]


@unittest.skipUnless(importlib.util.find_spec("metaos_campaign_test_fixture"),
                     "Install the noneditable tests/fixtures/campaign-executor wheel")
class CampaignCLITests(unittest.TestCase):
    def setUp(self):
        test_root = Path(os.environ.get("METAOS_TEST_ROOT", ROOT / "work"))
        test_root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="campaign-cli-", dir=test_root)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.spec = self.root / "campaign.json"
        self.bundle = self.root / "bundle"
        self.output = self.root / "output"
        self.sentinel = self.root / "opened"

    def specification(self, **config):
        spec = {"api": "metaos.harness-spec/v1", "entrypoint": "campaign", "components": {
            "executor": {"component": "executor.campaign_test_fixture", "config": {
                "open_sentinel": str(self.sentinel), **config}},
            "campaign": {"component": "campaign.transactional", "bindings": {"executor": "executor"},
                "config": {"count": "all", "infra_retries": 1}}}}
        self.spec.write_text(json.dumps(spec))

    def cli(self, *args, expected=0):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        for name in list(env):
            if name.lower().endswith("proxy"):
                env.pop(name)
        result = subprocess.run([sys.executable, "-I", "-B", "-m", "metaos_harness.campaign_cli", *map(str, args)],
                                capture_output=True, text=True, env=env, timeout=90)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return json.loads(result.stdout) if result.stdout else result

    def build(self, **config):
        self.specification(**config)
        self.cli("build", "--spec", self.spec, "--output", self.bundle)

    def test_discovery_plan_build_verify_never_open_providers(self):
        from metaos_harness.graph import Registry
        self.assertIn("campaign.transactional", Registry().entries)
        self.specification()
        plan = self.cli("plan", "--spec", self.spec)
        self.assertIs(plan["providers_opened"], False)
        self.cli("build", "--spec", self.spec, "--output", self.bundle)
        self.cli("verify", "--bundle", self.bundle)
        self.assertFalse(self.sentinel.exists())
        self.assertFalse(self.output.exists())

    def test_cli_run_and_resume_do_not_execute_a_scored_task_twice(self):
        self.build(mode="failure")
        report = self.cli("run", "--bundle", self.bundle, "--output", self.output)
        self.assertEqual((report["scored"], report["task_failure"]), (2, 2))
        before = [(self.output / a["score"]["evidence_path"]).stat().st_mtime_ns for a in report["attempts"]]
        resumed = self.cli("run", "--bundle", self.bundle, "--output", self.output, "--resume")
        self.assertEqual([a["id"] for a in report["attempts"]], [a["id"] for a in resumed["attempts"]])
        self.assertEqual(before, [(self.output / a["score"]["evidence_path"]).stat().st_mtime_ns for a in resumed["attempts"]])

    def test_cli_cleanup_failure_is_scored_but_blocks_next_case(self):
        self.build(mode="blocked")
        report = self.cli("run", "--bundle", self.bundle, "--output", self.output, expected=2)
        self.assertEqual((report["status"], report["scored"], len(report["attempts"])), ("blocked", 1, 1))

    def test_cli_preflight_and_safe_export_never_allocate_an_episode(self):
        self.build(tasks=1)
        result = self.cli('preflight', '--bundle', self.bundle, '--output', self.output)
        self.assertEqual(result['status'], 'preflight_passed')
        self.assertFalse((self.output / 'attempts.sqlite3').exists())
        self.assertFalse((self.output / 'attempts').exists())
        self.sentinel.unlink()
        target = self.root / 'safe-preflight.json'
        self.cli('diagnose', '--preflight', self.output, '--output', target)
        self.assertFalse(self.sentinel.exists())
        self.assertEqual(json.loads(target.read_text())['reports'][0]['status'], 'preflight_passed')

    def test_cli_offline_manifest_and_revision_report_do_not_reopen_provider(self):
        self.build(mode='failure', tasks=1)
        self.cli('run', '--bundle', self.bundle, '--output', self.output)
        self.sentinel.unlink()
        exported, report = self.root / 'experiment-export.json', self.root / 'revision-report.json'
        self.cli('manifest', '--campaign', self.output, '--output', exported)
        self.cli('report', '--campaign', self.output, '--output', report)
        self.assertFalse(self.sentinel.exists())
        frozen = json.loads(exported.read_text())['manifest']['experiment']
        self.assertEqual(frozen['harness']['coverage'], 'installed_distribution_bytes')
        self.assertIn('lock', frozen['harness'])
        result = json.loads(report.read_text())
        self.assertEqual(result['groups'][0]['task_failure'], 1)
        self.assertIsNone(result['combined_success_rate'])

    def test_killed_scheduler_cannot_race_its_live_owned_launcher(self):
        gate = self.root / "release-child"
        self.build(crash_scheduler=True, gate=str(gate), tasks=1)
        self.cli("run", "--bundle", self.bundle, "--output", self.output, expected=23)
        try:
            rejected = self.cli("run", "--bundle", self.bundle, "--output", self.output, "--resume", expected=1)
            self.assertIn("still active", rejected.stderr)
        finally:
            gate.touch()
        cleanup = next((self.output / "attempts").iterdir()) / "cleanup.json"
        end = time.monotonic() + 10
        while time.monotonic() < end and not cleanup.exists():
            time.sleep(.02)
        self.assertTrue(cleanup.exists())
        # The child's final write can precede release of its inherited flock.
        from metaos_campaign_test_fixture import process_identity
        launcher = json.loads((cleanup.parent / "launcher.json").read_text())
        while time.monotonic() < end and process_identity(launcher["identity"]["pid"]) == launcher["identity"]:
            time.sleep(.02)
        report = self.cli("run", "--bundle", self.bundle, "--output", self.output, "--resume")
        self.assertEqual((report["status"], len(report["attempts"]), report["scored"]), ("completed", 1, 1))

    def test_cli_rejects_lock_drift_before_open(self):
        self.build()
        spec = json.loads((self.bundle / "harness.json").read_text())
        spec["components"]["campaign"]["config"]["infra_retries"] = 2
        (self.bundle / "harness.json").write_text(json.dumps(spec))
        self.cli("run", "--bundle", self.bundle, "--output", self.output, expected=1)
        self.assertFalse(self.sentinel.exists())
        self.assertFalse(self.output.exists())

    def test_actual_cpu_composition_scores_and_closes_manager_worker(self):
        import runpy
        local = runpy.run_path(str(ROOT / "scripts/metaos_local.py"))
        pool, episode_bundle = self.root / "pool", self.root / "episode-bundle"
        local["init_pool"](pool, ROOT / "evidence/p1p2-latest.json")
        os_python = os.environ.get("METAOS_LOCAL_TEST_PYTHON", sys.executable)
        for resource in ("mock", "mock-check"):
            path = pool / resource / "resource.json"
            doc = local["read"](path)
            doc["paths"]["python"]["path"] = os_python
            local["write"](path, doc)
        local["build"](pool / "mock.json", pool, episode_bundle)
        self.build(composer=str(ROOT / "scripts/metaos_local.py"), bundle=str(episode_bundle), tasks=1)
        result = self.cli("run", "--bundle", self.bundle, "--output", self.output)
        self.assertEqual((result["status"], result["scored"], result["success"]), ("completed", 1, 1))
        attempt = result["attempts"][0]
        report = local["read"](Path(attempt["run_dir"]) / "run/run.json")
        self.assertTrue(report["cleanup_confirmed"])
        self.assertTrue(report["system_shutdown"]["handles_closed"])
        self.assertEqual(report["system_shutdown"]["active_leases"], 0)
        for process in report["processes"]:
            self.assertIsNone(local["proc_identity"](process["pid"]))
        from metaos_runtime.process import alive
        for instance in report["system_shutdown"]["instances"]:
            self.assertFalse(alive(instance["identity"]))
            marker = local["read"](Path(attempt["run_dir"]) / "run/managed/instances" / instance["id"] / "worker-shutdown.json")
            self.assertEqual(marker["identity"], instance["identity"])
            self.assertEqual(marker["generation"], instance["generation"])
            self.assertTrue(marker["handles_closed"])
        actions = local["read"](self.output / attempt["score"]["evidence_path"])
        self.assertEqual([c["case"] for c in actions["cases"]], ["normal", "cancel", "expire"])


if __name__ == "__main__":
    unittest.main()
