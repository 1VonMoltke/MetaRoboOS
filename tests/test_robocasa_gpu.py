"""GPU admission and lifetime regressions without requiring CUDA."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from metaos_robocasa_campaign.executor import LocalExecutor
from metaos_robocasa_campaign.gpu import GPUUnavailable, acquire, claim, policy_from


class GPUModesTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.policy = policy_from({"gpu": {"mode": "auto", "lock_dir": root, "wait_s": 0}})
        self.first = {"gpu_index": 1, "uuid": "GPU-111", "free_mib": 24000}
        self.second = {"gpu_index": 2, "uuid": "GPU-222", "free_mib": 21000}
        self.preflight = {"query_timeout_s": 1}

    def test_skips_locked_cards_and_releases_at_attempt_end(self):
        with patch("metaos_robocasa_campaign.gpu.probe", return_value=[self.first, self.second]):
            with claim(self.first["uuid"], Path(self.policy["lock_dir"])):
                with acquire(self.policy, self.preflight) as (gpu, _):
                    self.assertEqual(gpu, self.second)
                    with claim(self.second["uuid"], Path(self.policy["lock_dir"])) as competing:
                        self.assertIsNone(competing)
                with acquire(self.policy, self.preflight) as (gpu, _):
                    self.assertEqual(gpu, self.second)
            with acquire(self.policy, self.preflight) as (gpu, _):
                self.assertEqual(gpu, self.first)

    def test_rechecks_capacity_after_locking(self):
        with patch("metaos_robocasa_campaign.gpu.probe", side_effect=([self.first], [])):
            with self.assertRaises(GPUUnavailable):
                with acquire(self.policy, self.preflight):
                    self.fail("GPU lost capacity")
        with claim(self.first["uuid"], Path(self.policy["lock_dir"])) as fd:
            self.assertIsNotNone(fd)

    def test_hold_uses_one_service_and_one_lease_across_attempts(self):
        executor = object.__new__(LocalExecutor)
        executor.expected = {
            "gpu_policy": {**self.policy, "mode": "hold"},
            "preflight_policy": self.preflight, "device": {"image": "fixture"},
        }
        executor.output = Path(self.policy["lock_dir"])
        executor.gpu_leases, executor.vla_service = ExitStack(), ExitStack()
        executor.held_gpu = executor.resident = None
        transitions = []
        child = type("Running", (), {"poll": lambda self: None})()

        @contextmanager
        def resident(*args, **kwargs):
            transitions.append("started")
            os.fstat(kwargs["pass_fds"][1])
            try:
                yield "http://127.0.0.1:8000", child
            finally:
                transitions.append("stopped")
                os.fstat(kwargs["pass_fds"][1])

        with patch("metaos_robocasa_campaign.gpu.probe", return_value=[self.first]), \
                patch("metaos_robocasa_campaign.executor.run_vla", resident):
            with executor.execution_scope():
                with executor._gpu(0) as (gpu, first_fd):
                    self.assertEqual(gpu["vla_endpoint"], "http://127.0.0.1:8000")
                with claim(self.first["uuid"], Path(self.policy["lock_dir"])) as competing:
                    self.assertIsNone(competing)
                with executor._gpu(0) as (gpu, fd):
                    self.assertEqual(fd, first_fd)
                self.assertEqual(transitions, ["started"])
        self.assertEqual(transitions, ["started", "stopped"])
        with claim(self.first["uuid"], Path(self.policy["lock_dir"])) as competing:
            self.assertIsNotNone(competing)
