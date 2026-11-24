"""Frozen public experiment identities and verified, offline revision reports."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3

from .graph import canonical, digest


def build_manifest(plan, fingerprint, harness_lock=None):
    if not isinstance(fingerprint, str) or not re.fullmatch('[a-f0-9]{64}', fingerprint):
        raise ValueError('A verified Harness fingerprint is required')
    if harness_lock is not None and digest(harness_lock) != fingerprint:
        raise ValueError('Harness lock differs from the verified fingerprint')
    plan = json.loads(canonical(plan))
    experiment = {'api': 'metaos.experiment/v1', 'executor': plan['executor'],
        'catalog_sha256': plan['catalog_sha256'], 'cases': plan['cases'], 'policy': plan['policy'],
        'harness': {'fingerprint': fingerprint,
            'coverage': 'installed_distribution_bytes' if harness_lock is not None else 'fingerprint_only'}}
    if harness_lock is not None:
        experiment['harness']['lock'] = json.loads(canonical(harness_lock))
    experiment['fingerprint'] = digest(experiment)
    return {'api': 'metaos.campaign-manifest/v2', 'harness_fingerprint': fingerprint,
        'plan': plan, 'experiment': experiment}


def validate_manifest(manifest):
    if manifest.get('api') != 'metaos.campaign-manifest/v2':
        return  # Historical/custom manifests keep their original qualification.
    experiment = manifest['experiment']
    expected = build_manifest(manifest['plan'], manifest['harness_fingerprint'],
        experiment['harness'].get('lock'))
    if manifest != expected:
        raise ValueError('Frozen experiment differs from its campaign plan or lock')


def experiment_record(ledger):
    return {'api': 'metaos.experiment-record/v1', 'run_id': ledger.run_id,
        'revision': ledger.revision, 'experiment': ledger.manifest['experiment']}


@contextmanager
def read_campaign(root):
    """Read a stopped campaign under its existing lock, never open a provider."""
    from .attempts import AttemptLedger
    root = Path(root).absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError('Linked campaign directory')
    for name in ('campaign.lock', 'campaign.json', 'attempts.sqlite3'):
        if (root / name).is_symlink() or not (root / name).is_file():
            raise ValueError('Missing or linked campaign evidence')
    with (root / 'campaign.lock').open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Campaign or its owned launcher is still active') from None
        ledger = object.__new__(AttemptLedger)
        ledger.root, ledger.lock = root, None
        ledger.db = sqlite3.connect((root / 'attempts.sqlite3').as_uri() + '?mode=ro', uri=True)
        ledger.db.row_factory = sqlite3.Row
        try:
            ledger.db.execute('PRAGMA query_only=ON')
            ledger.db.execute('BEGIN')
            metadata = dict(ledger.db.execute('SELECT key,value FROM metadata'))
            ledger.run_id, ledger.revision = metadata['run_id'], metadata['revision']
            ledger.manifest = json.loads(metadata['manifest'])
            if (metadata['workspace'] != str(root) or ledger.revision != digest(ledger.manifest)
                    or json.loads((root / 'campaign.json').read_text()) != ledger.descriptor()):
                raise ValueError('Campaign identity differs')
            ledger.verify_experiment()
            ledger.verify_events()
            ledger.verify_evidence()
            ledger.preflight_errors()
            yield ledger
        finally:
            ledger.close()


def _publish(output, value, roots):
    output = Path(output).absolute()
    if (any(p.is_symlink() for p in (output, *output.parents))
            or any(output.is_relative_to(Path(p).absolute()) for p in roots)):
        raise ValueError('Use a new external ordinary report path')
    value['fingerprint'] = digest(value)
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(canonical(value) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return {'api': value['api'], 'output': str(output), 'fingerprint': value['fingerprint'],
        'providers_opened': False, 'resource_actions': False}


def export_manifest(root, output):
    with read_campaign(root) as ledger:
        report = {**ledger.descriptor(), 'api': 'metaos.experiment-export/v1',
            'qualification': 'frozen_v2' if ledger.manifest.get('api') == 'metaos.campaign-manifest/v2' else 'legacy_opaque',
            'sanitized_diagnostic_export': False}
    return _publish(output, report, [root])


def revision_report(roots, output):
    """Report all accepted episodes by exact revision; never best-of/deduplicate."""
    runs, seen = [], set()
    for root in roots:
        with read_campaign(root) as ledger:
            if ledger.run_id in seen:
                raise ValueError('A run was supplied more than once')
            seen.add(ledger.run_id)
            attempts, cases = ledger.attempts(), ledger.cases()
            head = ledger.db.execute('SELECT sha256 FROM events ORDER BY sequence DESC LIMIT 1').fetchone()
            scores = [{'case_id': a['case_id'], 'attempt_id': a['id'], 'success': a['score']['success'],
                'evidence_sha256': a['score']['evidence_sha256'], 'cleanup': a['cleanup']}
                for a in attempts if a['score'] is not None]
            runs.append({'run_id': ledger.run_id, 'revision': ledger.revision,
                'manifest_sha256': digest(ledger.manifest), 'event_chain_head': head[0] if head else None,
                'experiment': ledger.manifest.get('experiment'), 'planned': len(cases), 'scores': scores,
                'unscored_attempts': sum(a['score'] is None for a in attempts),
                'cleanup_unconfirmed': [a['id'] for a in attempts if a['cleanup'] != 'confirmed'],
                'complete': len(scores) == len(cases) and all(a['phase'] == 'finished' for a in attempts)})
    if not runs:
        raise ValueError('Select at least one campaign')
    groups, occurrences = {}, {}
    for run in runs:
        group = groups.setdefault(run['revision'], {'revision': run['revision'], 'run_ids': [],
            'scored_episodes': 0, 'success': 0, 'task_failure': 0, 'unscored_attempts': 0,
            'cleanup_unconfirmed': [], 'qualification': 'frozen_v2' if run['experiment'] else 'legacy_opaque'})
        group['run_ids'].append(run['run_id'])
        group['scored_episodes'] += len(run['scores'])
        group['success'] += sum(s['success'] for s in run['scores'])
        group['task_failure'] += sum(not s['success'] for s in run['scores'])
        group['unscored_attempts'] += run['unscored_attempts']
        group['cleanup_unconfirmed'] += run['cleanup_unconfirmed']
        for score in run['scores']:
            occurrences.setdefault(score['case_id'], []).append({'run_id': run['run_id'],
                'revision': run['revision'], 'attempt_id': score['attempt_id']})
    for group in groups.values():
        group['success_rate'] = group['success'] / group['scored_episodes'] if group['scored_episodes'] else None
    report = {'api': 'metaos.experiment-report/v1', 'groups': list(groups.values()), 'runs': runs,
        'heterogeneous_revisions': len(groups) > 1, 'combined_success_rate': None,
        'overlapping_cases': {k: v for k, v in occurrences.items() if len(v) > 1},
        'aggregation': 'all_accepted_episodes_by_exact_revision_no_best_of',
        'strict_equivalence_claim': False, 'observations': 'verified_historical_not_live',
        'sanitized_diagnostic_export': False}
    return _publish(output, report, roots)
