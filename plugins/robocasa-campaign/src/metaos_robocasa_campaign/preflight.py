"""Explicit prelaunch resource checks; no episode, image pull or SSH startup."""
import csv
import io
import json
import os
from pathlib import Path
import socket
import sys
import time
from urllib.parse import urlsplit

from metaos_diagnostics import error, from_exception
from metaos_harness.campaign_contracts import PreflightEvidence, PreflightFailure
from metaos_harness.preflight import inherited_lock
from metaos_runtime.process import atomic_json
from metaos_storage.config import validate as storage_config
from metaos_storage.guard import Guard
from metaos_model_connection.config import validate as connection_config

from .evidence import read
from .gpu import GPU_QUERY, candidates
from .policy import IDENTIFY_AGENT, validate_agent
from .queries import Queries, QueryFailure


DEFAULTS = {'query_timeout_s': 5., 'min_gpu_free_mib': 4096, 'nvidia_smi': '/usr/bin/nvidia-smi'}
REQUIRED_HARNESS = {'protocol': 'robocasa-harness-vla-v1',
    'diagnostics': 'metaos.error/v1', 'deadline': 'case_deadline_v1'}


def _depends(bundle, owner, target):
    todo, seen = [owner], set()
    while todo:
        alias = todo.pop()
        if alias == target:
            return True
        if alias not in seen:
            seen.add(alias)
            todo.extend(bundle['components'][alias]['bindings'].values())
    return False


def check_resources(executor, local, bundle, output):
    output = Path(output)
    report = {'api': 'metaos.robocasa-preflight/v1', 'status': 'checking',
        'bundle_fingerprint': bundle['fingerprint'], 'checks': [], 'cleanup_confirmed': True,
        'episode_started': False, 'image_pulled': False, 'ssh_started': False, 'inference_sent': False}
    queries = Queries(output)
    policy = {**DEFAULTS, **executor.config.get('preflight', {})}
    env = local['environment']()
    deferred = []

    def save():
        atomic_json(output / 'resources.json', report)

    def check(stage, function):
        started = time.monotonic()
        row = {'stage': stage, 'status': 'checking'}
        report['checks'].append(row)
        save()
        try:
            row.update(function() or {})
            row.setdefault('status', 'passed')
            if row['status'] == 'checking':
                row['status'] = 'passed'
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, QueryFailure) else 'prerequisite_failed'
            row.update(status='failed', error=from_exception(exc, stage=stage, code=code))
        finally:
            row['elapsed_s'] = time.monotonic() - started
            report['cleanup_confirmed'] = report['cleanup_confirmed'] and queries.clean
            save()

    def require(condition, code):
        if not condition:
            raise QueryFailure(code)

    def query(operation, argv, *, environment=None, allow_failure=False):
        return queries.run(operation, argv, env if environment is None else environment,
            policy['query_timeout_s'], allow_failure=allow_failure)

    system = bundle['components'][bundle['system']]
    app = bundle['components'][bundle['application']]
    device = executor.expected['device']
    host = device.get('docker_host') or 'unix:///var/run/docker.sock'
    storages = [(a, n) for a, n in bundle['components'].items()
        if 'metaos.storage/v1' in n['descriptor'].get('provides', [])]
    connections = [(a, n) for a, n in bundle['components'].items()
        if 'metaos.model-connection/v1' in n['descriptor'].get('provides', [])]

    def native():
        raw = query('native.lifecycle', [system['paths']['python']['path'], '-I', '-B', '-m',
            'metaos_runtime', 'manage', '--help'])
        require(all(v in raw for v in (b'--worker-cleanup-timeout', b'--native-cleanup-timeout')),
            'lifecycle_interface_missing')
        compatibility = json.loads(query('native.harness', [app['paths']['python']['path'], '-I', '-B', '-c',
            'import json,metaos_robocasa_harness as h;print(json.dumps(getattr(h,"HARNESS_COMPATIBILITY",{})))']))
        require(compatibility == REQUIRED_HARNESS, 'native_harness_compatibility_missing')
        source = bundle['components'][executor.expected['context_alias']]['paths']['source']['path']
        loaded = validate_agent(json.loads(queries.run('native.policy', [app['paths']['python']['path'],
            '-I', '-B', '-c', IDENTIFY_AGENT, str(Path(source) / 'agent.json')], env, 120.)))
        require(loaded == executor.expected['experiment']['agent'], 'native_policy_mismatch')
        verified = {'agent_policy_verified': True, 'harness_compatibility_verified': True}
        probe = app['paths'].get('rollout_probe_spec')
        if probe is not None:
            verified['rollout_probe'] = json.loads(query('native.rollout_probe',
                [app['paths']['python']['path'], '-I', '-B', '-m',
                 'metaos_robocasa_harness.rollout_probe', probe['path']]))
        return verified

    def storage():
        require(bool(storages), 'storage_declaration_missing')
        docker_checked = False
        metrics = []
        for alias, node in storages:
            declaration = storage_config(read(node['paths']['config']['path']))
            require(_depends(bundle, bundle['system'], alias), 'storage_dependency_missing')
            if declaration.get('docker'):
                require(declaration['docker']['host'] == host, 'storage_daemon_mismatch')
                docker_checked = True
            guard = Guard(declaration, output, output / ('storage-' + alias), pass_fds=inherited_lock())
            code = guard.run(once=True)
            state = guard.snapshot()
            report['cleanup_confirmed'] = report['cleanup_confirmed'] and state['cleanup_confirmed']
            if code or not state['cleanup_confirmed']:
                raise PreflightFailure(state['first_error'] or error('preflight.storage', 'storage_cleanup_unconfirmed'))
            metrics.extend([{k: v for k, v in row.items() if k in {'role', 'free_bytes', 'free_inodes', 'io_latency_s'}}
                for row in state['sample']['volumes']])
        require(docker_checked, 'docker_storage_declaration_missing')
        return {'volumes': metrics}

    def image():
        docker = next((read(n['paths']['config']['path'])['docker']['binary'] for _, n in storages
            if read(n['paths']['config']['path']).get('docker')), '/usr/bin/docker')
        identity = json.loads(query('docker.image', [docker, '--host', host, 'image', 'inspect', device['image'],
            '--format', '{{json .Id}}']))
        require(identity == device['image'], 'docker_image_identity_mismatch')
        runtimes = json.loads(query('docker.runtimes', [docker, '--host', host, 'info', '--format', '{{json .Runtimes}}']))
        require(isinstance(runtimes, dict) and 'nvidia' in runtimes, 'docker_nvidia_runtime_missing')
        return {'image_verified': True, 'nvidia_runtime_registered': True}

    def gpu():
        allocation = executor.expected.get("gpu_policy", {"mode": "fixed"})
        if allocation["mode"] != "fixed":
            raw = query("gpu.capacity", [policy["nvidia_smi"], *GPU_QUERY])
            eligible = candidates(raw.decode(), allocation)
            row = {"mode": allocation["mode"], "eligible": eligible,
                   "min_free_mib": allocation["min_free_mib"], "reserved": False}
            report["gpu_observation"] = row
            deferred.append("gpu.allocation")
            return {**row, "status": "deferred", "deferred": ["gpu.allocation"]}
        raw = query('gpu.capacity', [policy['nvidia_smi'], '--id=' + str(device['gpu_device']),
            '--query-gpu=index,uuid,memory.total,memory.free,utilization.gpu', '--format=csv,noheader,nounits'])
        rows = list(csv.reader(io.StringIO(raw.decode())))
        require(len(rows) == 1 and len(rows[0]) == 5, 'gpu_response_invalid')
        index, uuid, total, free, utilization = [v.strip() for v in rows[0]]
        require(int(index) == device['gpu_device'], 'gpu_identity_mismatch')
        require(uuid.startswith('GPU-'), 'gpu_uuid_invalid')
        total, free, utilization = int(total), int(free), int(utilization)
        require(0 <= free <= total and 0 <= utilization <= 100, 'gpu_metrics_invalid')
        row = {'gpu_index': int(index), 'uuid': uuid, 'total_mib': total,
            'free_mib': free, 'utilization_percent': utilization, 'reserved': False}
        # Retain the actual metric even when the admission threshold fails.
        report['gpu_observation'] = row
        require(free >= policy['min_gpu_free_mib'], 'gpu_memory_below_watermark')
        return row

    def model():
        require(bool(connections), 'model_connection_declaration_missing')
        for alias, node in connections:
            declaration = connection_config(read(node['paths']['config']['path']))
            require(_depends(bundle, bundle['system'], alias), 'model_startup_dependency_missing')
            require(os.environ.get(declaration['api_key_env']), 'model_credentials_missing')
            if 'ssh' in declaration:
                ssh = declaration['ssh']
                key = Path(os.environ.get(ssh['identity_file_env'], ''))
                require(key.is_absolute() and key.is_file() and not key.is_symlink(), 'tunnel_identity_file_missing')
                require(key.stat().st_uid == os.getuid() and not key.stat().st_mode & 0o077,
                    'tunnel_identity_file_insecure')
                with socket.socket() as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        sock.bind(('127.0.0.1', urlsplit(declaration['endpoint']).port))
                    except OSError:
                        raise QueryFailure('tunnel_local_port_unavailable') from None
                deferred.append('model.remote_readiness')
            else:
                raw = query('model.health_models', [sys.executable, '-I', '-B', '-m', 'metaos_model_connection',
                    'probe', '--config', node['paths']['config']['path']],
                    environment=local['environment']([declaration['api_key_env']]), allow_failure=True)
                result = json.loads(raw)
                if result.get('status') != 'ready':
                    raise PreflightFailure(result.get('error') or error('model.connection', 'model_probe_failed'))
        model_deferred = [item for item in deferred if item.startswith("model.")]
        return {'status': 'deferred' if model_deferred else 'passed', 'deferred': model_deferred, 'inference_sent': False}

    try:
        check('preflight.native', native)
        check('preflight.credentials', lambda: require(bool(os.environ.get('OPENAI_API_KEY')), 'model_credentials_missing'))
        for stage, function in (('preflight.storage', storage), ('preflight.image', image),
                ('preflight.gpu', gpu), ('preflight.model', model)):
            if not report['cleanup_confirmed']:
                break
            check(stage, function)
        failed = next((r['error'] for r in report['checks'] if r['status'] == 'failed'), None)
        report['status'] = 'preflight_failed' if failed else 'preflight_passed'
        if not report['cleanup_confirmed'] and failed is None:
            failed = error('preflight.cleanup', 'probe_cleanup_unconfirmed')
            report['status'] = 'preflight_failed'
        save()
        evidence = PreflightEvidence(output / 'resources.json', tuple(deferred), report['cleanup_confirmed'])
        if failed:
            raise PreflightFailure(failed, evidence)
        return evidence
    except (KeyboardInterrupt, SystemExit):
        report.update(status='cancelled', cleanup_confirmed=report['cleanup_confirmed'] and queries.clean)
        save()
        raise PreflightFailure(error('preflight', 'interrupted', category='cancelled'),
            PreflightEvidence(output / 'resources.json', tuple(deferred), report['cleanup_confirmed'])) from None
