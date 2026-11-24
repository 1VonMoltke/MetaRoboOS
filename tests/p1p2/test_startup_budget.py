"""Startup budgets are explicit; authority watchdog and lease budgets stay separate."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from metaos_contracts import SystemError, SystemSpec
from metaos_runtime.manager import Manager
from helpers import spec


class StartupBudgetTests(unittest.TestCase):
    def test_explicit_budget_reaches_worker_readiness(self):
        with tempfile.TemporaryDirectory() as root:
            manager = Manager(Path(root), Path(root), worker_start_timeout_s=180.)
            try:
                with patch.object(manager, "_await_ready", wraps=manager._await_ready) as wait:
                    row = manager.register("main", SystemSpec.model_validate_json(json.dumps(spec())))
                    self.assertEqual(row["actual"], "running")
                    wait.assert_called_once()
                    self.assertEqual(wait.call_args.args[0], "main")
                    self.assertGreater(wait.call_args.args[1], 170.)
                    self.assertLessEqual(wait.call_args.args[1], 180.)
            finally:
                manager.close()

    def test_invalid_startup_budget_rejected_before_resources_open(self):
        for value in (True, 0, -1, float("nan"), float("inf"), 3601):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(SystemError):
                    Manager(Path(root), Path(root), worker_start_timeout_s=value)
                self.assertFalse((Path(root) / "catalog.sqlite3").exists())
