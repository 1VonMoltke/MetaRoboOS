"""Frozen revisions must survive restart and prevent misleading aggregation."""
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from metaos_harness.attempts import AttemptLedger
from metaos_harness.experiments import (build_manifest, export_manifest, read_campaign,
    revision_report)
from metaos_harness.graph import digest
from metaos_robocasa_campaign.policy import validate_agent


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cases = [{'task_id': 'fixture', 'seed': 1}]
        self.plan = {'executor': {'fixture_only': True, 'model': 'cpu-fixture'},
            'catalog_sha256': digest(self.cases), 'cases': self.cases,
            'policy': {'infra_retries': 0, 'selection': 'first'}}
        self.lock = {'fixture_distribution': {'files': {'module.py': 'a' * 64}}}
        self.manifest = build_manifest(self.plan, digest(self.lock), self.lock)

    def ledger(self, name='run', *, success=True, clean=True, manifest=None):
        ledger = AttemptLedger(self.root / name, manifest or self.manifest, self.cases)
        row = ledger.new_attempt(ledger.cases()[0]['case_id'])
        for phase in ('waiting', 'starting', 'running'):
            ledger.transition(row['id'], phase)
        directory = Path(row['run_dir'])
        directory.mkdir(parents=True)
        (directory / 'score.json').write_text(json.dumps({'fixture': True, 'success': success}))
        ledger.record_score(row['id'], success=success, evidence_path=directory / 'score.json')
        ledger.transition(row['id'], 'cleanup_pending')
        (directory / 'cleanup.json').write_text(json.dumps({'confirmed': clean}))
        ledger.record_cleanup(row['id'], confirmed=clean, evidence_path=directory / 'cleanup.json')
        if clean:
            ledger.transition(row['id'], 'finished')
        return ledger

    def test_frozen_snapshot_contains_lock_and_resists_caller_mutation(self):
        with self.ledger() as ledger:
            original = json.loads((ledger.root / 'experiment.json').read_text())
            self.plan['policy']['infra_retries'] = 5
            self.lock['fixture_distribution']['files']['module.py'] = 'b' * 64
            ledger.verify_experiment()
            self.assertEqual(original['experiment']['policy']['infra_retries'], 0)
            self.assertEqual(original['revision'], ledger.revision)

    def test_partial_direct_api_identity_is_explicit(self):
        manifest = build_manifest(self.plan, 'f' * 64)
        self.assertEqual(manifest['experiment']['harness']['coverage'], 'fingerprint_only')
        with self.assertRaises(ValueError):
            build_manifest(self.plan, 'f' * 64, self.lock)

    def test_every_policy_or_implementation_change_changes_revision(self):
        revision = digest(self.manifest)
        for domain in ('model', 'icl', 'image', 'packages', 'code', 'tool_retries', 'timeout_s'):
            with self.subTest(domain=domain):
                changed = json.loads(json.dumps(self.plan))
                changed['executor'][domain] = 'new-value'
                self.assertNotEqual(digest(build_manifest(changed, digest(self.lock), self.lock)), revision)
        changed = json.loads(json.dumps(self.plan))
        changed['policy']['infra_retries'] = 1
        self.assertNotEqual(digest(build_manifest(changed, digest(self.lock), self.lock)), revision)

    def test_manifest_internal_mismatch_is_rejected_before_workspace_creation(self):
        changed = json.loads(json.dumps(self.manifest))
        changed['experiment']['policy']['infra_retries'] = 1
        with self.assertRaises(ValueError):
            AttemptLedger(self.root / 'bad', changed, self.cases)
        self.assertFalse((self.root / 'bad').exists())

    def test_snapshot_tampering_or_missing_prevents_resume_report_and_diagnosis(self):
        from metaos_harness.diagnostics import export_campaign
        with self.ledger() as ledger:
            path = ledger.root / 'experiment.json'
        path.write_text('{}')
        for operation in (lambda: AttemptLedger(self.root / 'run', self.manifest, self.cases, resume=True),
                lambda: export_manifest(self.root / 'run', self.root / 'manifest.json'),
                lambda: revision_report([self.root / 'run'], self.root / 'report.json'),
                lambda: export_campaign(self.root / 'run', self.root / 'diagnostic.json')):
            with self.assertRaises(ValueError):
                operation()
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            with read_campaign(self.root / 'run'):
                pass

    def test_changed_policy_cannot_resume_an_old_run(self):
        with self.ledger():
            pass
        changed = json.loads(json.dumps(self.plan))
        changed['policy']['infra_retries'] = 1
        with self.assertRaises(ValueError):
            AttemptLedger(self.root / 'run', build_manifest(changed, digest(self.lock), self.lock), self.cases, resume=True)
        with AttemptLedger(self.root / 'run', self.manifest, self.cases, resume=True) as ledger:
            self.assertEqual(len(ledger.attempts()), 1)

    def test_transaction_task_table_cannot_drift_from_frozen_selection(self):
        with self.ledger() as ledger:
            root = ledger.root
        with sqlite3.connect(root / 'attempts.sqlite3') as database:
            database.execute('UPDATE cases SET task=?', (json.dumps({'task_id': 'different', 'seed': 2}),))
        with self.assertRaises(ValueError):
            export_manifest(root, self.root / 'changed-tasks.json')

    def test_report_has_separate_revisions_no_combined_rate_or_best_of(self):
        with self.ledger('first', success=False):
            pass
        changed = json.loads(json.dumps(self.plan))
        changed['policy']['infra_retries'] = 1
        with self.ledger('second', manifest=build_manifest(changed, digest(self.lock), self.lock)):
            pass
        output = self.root / 'report.json'
        revision_report([self.root / 'first', self.root / 'second'], output)
        report = json.loads(output.read_text())
        self.assertTrue(report['heterogeneous_revisions'])
        self.assertEqual(len(report['groups']), 2)
        self.assertIsNone(report['combined_success_rate'])
        self.assertEqual([g['success_rate'] for g in report['groups']], [0, 1])
        self.assertEqual(len(report['overlapping_cases']), 1)
        self.assertFalse(report['strict_equivalence_claim'])

    def test_same_revision_repeated_episodes_are_all_reported(self):
        for name, success in (('one', False), ('two', True)):
            with self.ledger(name, success=success):
                pass
        output = self.root / 'report.json'
        revision_report([self.root / 'one', self.root / 'two'], output)
        group = json.loads(output.read_text())['groups'][0]
        self.assertEqual((group['scored_episodes'], group['success'], group['task_failure']), (2, 1, 1))
        self.assertEqual(group['success_rate'], .5)

    def test_score_and_cleanup_are_independent_in_report(self):
        with self.ledger(clean=False):
            pass
        output = self.root / 'report.json'
        revision_report([self.root / 'run'], output)
        report = json.loads(output.read_text())
        self.assertEqual(report['groups'][0]['scored_episodes'], 1)
        self.assertEqual(len(report['groups'][0]['cleanup_unconfirmed']), 1)
        self.assertFalse(report['runs'][0]['complete'])

    def test_read_only_export_does_not_open_provider_or_change_source_bytes(self):
        with self.ledger() as ledger:
            source = ledger.root
        before = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob('*') if p.is_file()}
        with patch('metaos_harness.graph.Host', side_effect=AssertionError('must stay offline')):
            export_manifest(source, self.root / 'manifest.json')
        after = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob('*') if p.is_file()}
        # SQLite may create empty WAL/SHM bookkeeping on a read-only connection;
        # authoritative files and original artifacts must remain byte-identical.
        self.assertTrue(all(after[name] == content for name, content in before.items()))
        exported = json.loads((self.root / 'manifest.json').read_text())
        self.assertEqual(exported['qualification'], 'frozen_v2')
        self.assertEqual((self.root / 'manifest.json').stat().st_mode & 0o777, 0o600)

    def test_active_campaign_and_duplicate_run_are_refused(self):
        with self.ledger() as ledger:
            with self.assertRaises(RuntimeError):
                export_manifest(ledger.root, self.root / 'active.json')
        with self.assertRaises(ValueError):
            revision_report([self.root / 'run', self.root / 'run'], self.root / 'duplicate.json')

    def test_changed_score_is_rejected_and_reports_never_overwrite_source(self):
        with self.ledger() as ledger:
            source = ledger.root
        for output in (source / 'new.json', self.root / 'existing.json'):
            if output.parent != source:
                output.write_text('preserve')
            with self.assertRaises((ValueError, FileExistsError)):
                export_manifest(source, output)
        next(source.glob('attempts/*/score.json')).write_text('changed')
        with self.assertRaises(ValueError):
            revision_report([source], self.root / 'bad-score.json')

    def test_legacy_ledger_is_explicitly_unqualified(self):
        with self.ledger(manifest={'legacy': True}):
            pass
        export_manifest(self.root / 'run', self.root / 'legacy.json')
        self.assertEqual(json.loads((self.root / 'legacy.json').read_text())['qualification'], 'legacy_opaque')

    def test_composed_agent_projection_rejects_secrets_or_unknown_fields(self):
        value = {'fingerprint': 'a' * 64, 'document_sha256': 'b' * 64, 'runtime_sha256': 'c' * 64,
            'factory': 'robots.robocasa.model_eval_agent:make_agent',
            'model': {'id': 'fixture-model', 'endpoint': 'http://127.0.0.1:8000/v1',
                'configuration_sha256': 'd' * 64, 'weights_verified': False},
            'tool_retries': 3, 'agent_limits': {'max_tokens': 32768}}
        self.assertEqual(validate_agent(value), value)
        for endpoint in ('http://user:secret@localhost/v1', 'http://localhost/v1?key=secret'):
            bad = json.loads(json.dumps(value))
            bad['model']['endpoint'] = endpoint
            with self.assertRaises(ValueError):
                validate_agent(bad)
        with self.assertRaises(ValueError):
            validate_agent({**value, 'api_key': 'secret'})


if __name__ == '__main__':
    unittest.main()
