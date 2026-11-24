"""A historical flag or unresolvable digest must never become a green audit."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).absolute().parents[1]
spec = importlib.util.spec_from_file_location('audit_evidence', ROOT / 'scripts/audit_evidence.py')
module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


class EvidenceIndexAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source';self.source.mkdir()
        self.index = self.source / 'index.json'
        self.artifact = self.source / 'artifact.json';self.artifact.write_text('{"public":true}')

    def write(self, value):self.index.write_text(json.dumps(value))

    def test_nested_index_checks_actual_bytes(self):
        self.write({'artifacts': {'proof': str(self.artifact)}, 'sha256': {'proof': module.checksum(self.artifact)}})
        self.assertEqual(module.audit(self.index)['status'], 'passed')
        self.artifact.write_text('changed')
        self.assertEqual(module.audit(self.index)['status'], 'failed')

    def test_legacy_summary_and_its_logs_are_verified(self):
        summary = self.source / 'summary.json'
        summary.write_text(json.dumps({'test_groups': {'fixture': {'log': str(self.artifact), 'sha256': module.checksum(self.artifact)}}}))
        self.write({'summary': str(summary), 'summary_sha256': module.checksum(summary), 'source_verified': True})
        result = module.audit(self.index)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(len(result['checks']), 2)
        self.artifact.unlink()
        self.assertEqual(module.audit(self.index)['status'], 'failed')

    def test_bare_verified_flags_do_not_prove_anything(self):
        self.write({'status': 'passed', 'source_verified': True})
        self.assertEqual(module.audit(self.index)['status'], 'incomplete')

    def test_legacy_wheel_requires_a_path_and_never_replaces_its_pin(self):
        expected = module.checksum(self.artifact)
        self.write({'wheel_sha256': expected})
        self.assertEqual(module.audit(self.index)['status'], 'incomplete')
        self.assertEqual(module.audit(self.index, legacy_wheel=self.artifact)['status'], 'passed')
        self.artifact.write_text('different wheel')
        self.assertEqual(module.audit(self.index, legacy_wheel=self.artifact)['status'], 'failed')
        self.assertEqual(json.loads(self.index.read_text())['wheel_sha256'], expected)

    def test_missing_digest_target_is_incomplete(self):
        self.write({'artifacts': {}, 'sha256': {'missing': 'a' * 64}})
        self.assertEqual(module.audit(self.index)['status'], 'incomplete')

    def test_summary_wheels_need_explicit_directories(self):
        wheel = self.root / 'fixture.whl';wheel.write_bytes(b'wheel fixture')
        summary = self.source / 'summary.json'
        summary.write_text(json.dumps({'wheels': {wheel.name: module.checksum(wheel)}}))
        self.write({'summary': str(summary), 'summary_sha256': module.checksum(summary)})
        self.assertEqual(module.audit(self.index)['status'], 'incomplete')
        self.assertEqual(module.audit(self.index, wheelhouses=[self.root])['status'], 'passed')

    def test_mutable_unhashed_references_are_disclosed(self):
        self.write({'artifacts': {'proof': str(self.artifact), 'progress': 'mutable.md'},
            'sha256': {'proof': module.checksum(self.artifact)}})
        report = module.audit(self.index)
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(report['unhashed_references'], [{'label': 'progress', 'path': 'mutable.md'}])

    def test_invalid_hashes_and_malformed_json_fail(self):
        self.write({'artifacts': {'proof': str(self.artifact)}, 'sha256': {'proof': True}})
        self.assertEqual(module.audit(self.index)['status'], 'failed')
        self.index.write_text('{')
        self.assertEqual(module.audit(self.index)['status'], 'failed')

    def test_cli_refuses_to_overwrite_or_write_into_evidence_tree(self):
        self.write({'artifacts': {'proof': str(self.artifact)}, 'sha256': {'proof': module.checksum(self.artifact)}})
        existing = self.root / 'existing.json';existing.write_text('preserve')
        for output in (existing, self.source / 'new.json'):
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/audit_evidence.py'),
                '--index', str(self.index), '--output', str(output)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.read_text(), 'preserve')
        self.assertFalse((self.source / 'new.json').exists())


if __name__ == '__main__':unittest.main()
