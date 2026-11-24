"""A failed stop preserves the execution cause and keeps the resource fenced."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from metaos_contracts import SystemError
from metaos_runtime.gateway import Gateway, Active


class ErrorEvidenceTests(unittest.TestCase):
    def test_unknown_stop_keeps_execution_error_and_stop_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = Gateway({}, Path(directory))
            try:
                device = Mock()
                device.stop.return_value = {"stopped": False, "native_error_code": "startup_timeout"}
                slot = SimpleNamespace(device=device, descriptor=SimpleNamespace(resource_id="sim"), fault=False)
                record = {"command_id": "command", "owner": "owner", "status": "executing", "resource_id": "sim"}
                active = Active(None, "owner", record, "digest")
                gateway._stop(slot, active, "device_execution_failed", status="failed",
                    execution_error=SystemError("native_request_rejected", "private-message", 500))
                self.assertTrue(slot.fault)
                self.assertEqual(active.record["status"], "outcome_unknown")
                self.assertEqual(active.record["reason"], "stop_unconfirmed")
                self.assertEqual(active.record["result"]["execution_error"]["code"], "native_request_rejected")
                self.assertEqual(active.record["result"]["stop"]["native_error_code"], "startup_timeout")
                self.assertIn("sim", gateway.store.faults())
                self.assertNotIn("private-message", str(active.record))
                self.assertEqual(gateway.store.lookup("command")[2]["result"], active.record["result"])
            finally:
                gateway.close()
