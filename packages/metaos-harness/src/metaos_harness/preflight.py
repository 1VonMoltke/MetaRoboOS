"""Collect prerequisite evidence before allocating an episode attempt."""
import hashlib
import json
import fcntl
from contextvars import ContextVar
from pathlib import Path
import uuid

from metaos_diagnostics import from_exception, identifier, project_error
from .campaign_contracts import PreflightEvidence, PreflightFailure
from .graph import digest

_lock = ContextVar('metaos_preflight_lock', default=None)


def inherited_lock():
    fd = _lock.get()
    return (fd,) if fd is not None else ()


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ordinary(root, relative):
    relative = Path(relative)
    path = root / relative
    if (relative.is_absolute() or '..' in relative.parts or not path.is_file()
            or any(p.is_symlink() for p in (path, *path.parents))):
        raise ValueError('Missing or linked preflight evidence')
    return path


def verify_evidence(root, value):
    """Check the retained envelope and all provider files without any probes."""
    root = Path(root).absolute()
    path = _ordinary(root, value['path'])
    if not path.is_relative_to(root / 'preflight') or path.stat().st_size > 4 * 1024 ** 2 or _sha(path) != value['sha256']:
        raise ValueError('Preflight evidence differs')
    report = json.loads(path.read_text())
    if (report.get('api') != 'metaos.preflight/v1'
            or report.get('workspace') != str(root)
            or digest({k: v for k, v in report.items() if k != 'fingerprint'}) != report.get('fingerprint')
            or not isinstance(report.get('files'), dict) or len(report['files']) > 1000):
        raise ValueError('Invalid preflight envelope')
    for name, checksum in report['files'].items():
        member = _ordinary(path.parent, name)
        if member.stat().st_size > 4 * 1024 ** 2 or _sha(member) != checksum:
            raise ValueError('Preflight provider evidence differs')
    return report


def perform(executor, output, manifest, assert_inputs, *, lock_fd=None):
    from .attempts import _atomic
    output = Path(output).absolute()
    if any(p.is_symlink() for p in (output, *output.parents)):
        raise ValueError('Use an ordinary preflight output')
    root = output / 'preflight' / uuid.uuid4().hex
    if any(p.is_symlink() for p in root.parents):
        raise ValueError('Linked preflight workspace')
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    provider = root / 'provider'
    provider.mkdir(mode=0o700)
    result = {'api': 'metaos.preflight/v1', 'workspace': str(output), 'revision': digest(manifest), 'status': 'checking',
        'harness_fingerprint': manifest['harness_fingerprint'], 'episode_started': False,
        'error': None, 'deferred': [], 'cleanup_confirmed': True, 'files': {}}
    _atomic(root / 'preflight.json', {**result, 'fingerprint': digest(result)})
    evidence = None
    token = _lock.set(lock_fd)
    try:
        assert_inputs()
        evidence = executor.preflight(provider)
        assert_inputs()
        result['status'] = 'preflight_passed'
    except (KeyboardInterrupt, SystemExit) as exc:
        result.update(status='cancelled', error=from_exception(exc,
            stage='preflight', code='interrupted', category='cancelled'))
    except Exception as exc:
        if isinstance(exc, PreflightFailure):
            evidence = exc.evidence
        result.update(status='preflight_failed', error=from_exception(exc, stage='preflight', code='preflight_failed'))
        if result['error']['category'] == 'cancelled':
            result['status'] = 'cancelled'
    finally:
        _lock.reset(token)
    try:
        if evidence is not None:
            if (not isinstance(evidence, PreflightEvidence) or type(evidence.cleanup_confirmed) is not bool
                    or any(not identifier(v) for v in evidence.deferred)):
                raise ValueError('Invalid typed preflight result')
            report_path = Path(evidence.path).absolute()
            if not report_path.is_relative_to(provider):
                raise ValueError('Provider report escapes preflight workspace')
            _ordinary(root, report_path.relative_to(root))
            result.update(deferred=list(evidence.deferred), cleanup_confirmed=evidence.cleanup_confirmed,
                provider_report=str(report_path.relative_to(root)))
        total = 0
        for path in sorted(provider.rglob('*')):
            if path.is_symlink():
                raise ValueError('Linked provider evidence')
            if path.is_dir():
                continue
            _ordinary(root, path.relative_to(root))
            size = path.stat().st_size
            total += size
            if size > 4 * 1024 ** 2 or total > 64 * 1024 ** 2 or len(result['files']) >= 1000:
                raise ValueError('Preflight evidence exceeds limits')
            result['files'][str(path.relative_to(root))] = _sha(path)
        if evidence is None and result['status'] != 'preflight_passed' and result['files']:
            result['cleanup_confirmed'] = False
        if not result['cleanup_confirmed'] and result['status'] == 'preflight_passed':
            raise ValueError('Probe cleanup is unconfirmed')
    except Exception as exc:
        diagnostic = from_exception(exc, stage='preflight.evidence', code='preflight_evidence_invalid', category='verification')
        result.update(status='preflight_failed', cleanup_confirmed=False, files={}, evidence_error=diagnostic)
        result['error'] = result['error'] or diagnostic
    result['fingerprint'] = digest(result)
    _atomic(root / 'preflight.json', result)
    retained = {'path': str((root / 'preflight.json').relative_to(output)), 'sha256': _sha(root / 'preflight.json')}
    verify_evidence(output, retained)
    return result, retained


def export_preflight(root, output):
    """Safe standalone check export; verify retained files, never probe again."""
    from .experiments import _publish
    root = Path(root).absolute()
    if any(p.is_symlink() for p in (root, *root.parents, root / 'preflight.lock')):
        raise ValueError('Linked preflight workspace')
    with (root / 'preflight.lock').open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Preflight or its owned probe is still active') from None
        paths = sorted(root.glob('preflight/*/preflight.json'))
        if not paths or len(paths) > 100:
            raise ValueError('Missing or excessive preflight envelopes')
        reports = []
        for path in paths:
            source = verify_evidence(root, {'path': str(path.relative_to(root)), 'sha256': _sha(path)})
            if source['status'] == 'checking':
                raise ValueError('Preflight outcome is incomplete')
            item = {key: source[key] for key in ('revision', 'harness_fingerprint', 'status',
                'cleanup_confirmed', 'deferred', 'episode_started')}
            item['error'] = project_error(source['error']) if source['error'] else None
            item['evidence_error'] = project_error(source['evidence_error']) if source.get('evidence_error') else None
            item['evidence_sha256'] = _sha(path)
            item['file_hashes'] = sorted(source['files'].values())
            if source.get('provider_report') in source['files']:
                provider = json.loads((path.parent / source['provider_report']).read_text())
                if provider.get('api') == 'metaos.robocasa-preflight/v1':
                    item['checks'] = [{'stage': identifier(c.get('stage'), 'unknown'),
                        'status': c['status'] if c.get('status') in {'passed', 'failed', 'deferred'} else 'unknown',
                        'error': project_error(c['error']) if c.get('error') else None}
                        for c in provider.get('checks', [])[:100]]
            reports.append(item)
    return _publish(output, {'api': 'metaos.preflight-diagnostic/v1', 'reports': reports,
        'resource_observations': 'historical_not_live', 'sanitized_diagnostic_export': True}, [root])
