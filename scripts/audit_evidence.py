#!/usr/bin/env python3
"""Verify local evidence indexes, including legacy flat SHA256 references.

Read-only. Does not import a provider, query resources, migrate indexes or treat
source_verified flags as proof. Reports contain local paths, not a safe export.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re


SHA256 = re.compile(r'[a-f0-9]{64}\Z')


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def audit(index_path, *, wheelhouses=(), legacy_wheel=None):
    index_path = Path(index_path).absolute()
    report = {'index': str(index_path), 'checks': [], 'unresolved': [], 'unhashed_references': [],
        'resources_queried': False, 'source_modified': False}

    def verify(label, path, expected):
        row = {'label': label, 'path': str(path), 'expected_sha256': expected}
        report['checks'].append(row)
        if not isinstance(expected, str) or not SHA256.fullmatch(expected):
            row.update(status='invalid', error='invalid_sha256')
            return False
        try:
            row['actual_sha256'] = checksum(path)
            row['status'] = 'passed' if row['actual_sha256'] == expected else 'mismatch'
        except OSError as exc:
            row.update(status='missing_or_unreadable', error_type=type(exc).__name__)
        return row['status'] == 'passed'

    try:
        raw = index_path.read_bytes()
        if len(raw) > 4 * 1024 ** 2:
            raise ValueError('Index too large')
        index = json.loads(raw)
        if not isinstance(index, dict):
            raise ValueError
    except (OSError, ValueError) as exc:
        report.update(status='failed', index_error=type(exc).__name__)
        return report
    report['index_sha256'] = hashlib.sha256(raw).hexdigest()
    artifacts, hashes = index.get('artifacts', {}), index.get('sha256', {})
    if not isinstance(artifacts, dict) or not isinstance(hashes, dict):
        report.update(status='failed', index_error='invalid_artifact_map')
        return report
    verified_summaries = {}
    for label, expected in hashes.items():
        path = artifacts.get(label)
        if not isinstance(path, str):
            report['unresolved'].append({'label': label, 'reason': 'artifact_path_missing'})
        elif verify(label, path, expected) and label == 'summary':
            verified_summaries[path] = expected
    for label, path in artifacts.items():
        if label not in hashes:
            report['unhashed_references'].append({'label': label, 'path': path})
    if 'summary_sha256' in index:
        path = index.get('summary') or artifacts.get('summary')
        if not isinstance(path, str):
            report['unresolved'].append({'label': 'summary_sha256', 'reason': 'summary_path_missing'})
        elif verify('summary_sha256', path, index['summary_sha256']):
            verified_summaries[path] = index['summary_sha256']
    if 'wheel_sha256' in index:
        if legacy_wheel is not None:
            verify('wheel_sha256', legacy_wheel, index['wheel_sha256'])
        else:
            report['unresolved'].append({'label': 'wheel_sha256', 'reason': 'explicit_legacy_wheel_path_required',
                'expected_sha256': index['wheel_sha256']})
    for path in sorted(verified_summaries):
        try:
            raw = Path(path).read_bytes()
            if len(raw) > 64 * 1024 ** 2 or hashlib.sha256(raw).hexdigest() != verified_summaries[path]:
                raise ValueError('Summary changed after verification')
            summary = json.loads(raw)
            if not isinstance(summary, dict):
                raise ValueError
        except (OSError, ValueError) as exc:
            report['checks'].append({'label': 'summary_contents', 'path': path,
                'status': 'invalid', 'error_type': type(exc).__name__})
            continue
        groups = summary.get('test_groups', summary.get('groups', {}))
        if isinstance(groups, dict):
            for name, row in groups.items():
                if isinstance(row, dict) and isinstance(row.get('log'), str) and 'sha256' in row:
                    verify('test_log:' + name, row['log'], row['sha256'])
        wheels = summary.get('wheels', {})
        if isinstance(wheels, dict):
            for name, expected in wheels.items():
                if not isinstance(name, str) or Path(name).name != name or not name.endswith('.whl'):
                    report['unresolved'].append({'label': 'wheel', 'reason': 'invalid_wheel_name'})
                    continue
                candidates = [Path(directory) / name for directory in wheelhouses
                    if (Path(directory) / name).is_file()]
                matching = []
                for candidate in candidates:
                    try:
                        if checksum(candidate) == expected:
                            matching.append(candidate)
                    except OSError:
                        pass
                if matching:
                    verify('historical_wheel:' + name, matching[0], expected)
                elif candidates:
                    verify('historical_wheel:' + name, candidates[0], expected)
                else:
                    report['unresolved'].append({'label': 'historical_wheel:' + name,
                        'reason': 'wheel_not_found_in_explicit_directories', 'expected_sha256': expected})
    try:
        if checksum(index_path) != report['index_sha256']:
            report['checks'].append({'label': 'index_stability', 'status': 'mismatch'})
    except OSError as exc:
        report['checks'].append({'label': 'index_stability', 'status': 'missing_or_unreadable', 'error_type': type(exc).__name__})
    failed = any(c['status'] != 'passed' for c in report['checks'])
    report['status'] = ('failed' if failed else 'incomplete' if report['unresolved'] or not report['checks'] else 'passed')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--index', action='append', type=Path, required=True)
    parser.add_argument('--wheelhouse', action='append', type=Path, default=[])
    parser.add_argument('--legacy-wheel', type=Path, help='Explicit wheel for a single legacy index with flat wheel_sha256')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.legacy_wheel and len(args.index) != 1:
        parser.error('--legacy-wheel requires exactly one --index')
    reports = [audit(p, wheelhouses=args.wheelhouse, legacy_wheel=args.legacy_wheel) for p in args.index]
    result = {'api': 'metaos.evidence-index-audit/v1', 'reports': reports,
        'status': 'passed' if all(r['status'] == 'passed' for r in reports) else 'needs_attention',
        'sanitized_diagnostic_export': False}
    if args.output:
        output = args.output.absolute()
        # Never create an audit within a source evidence tree: doing so can
        # invalidate a frozen archive, even without overwriting existing files.
        protected = [p.absolute().parent for p in args.index]
        protected += [Path(c['path']).absolute().parent for r in reports for c in r['checks'] if c.get('path')]
        if (any(p.is_symlink() for p in (output, *output.parents))
                or any(output.is_relative_to(p) for p in protected)):
            parser.error('Use a new external ordinary output path')
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(result, stream, indent=2, ensure_ascii=False)
            stream.write('\n');stream.flush();os.fsync(stream.fileno())
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result['status'] == 'passed' else 2


if __name__ == '__main__':
    raise SystemExit(main())
