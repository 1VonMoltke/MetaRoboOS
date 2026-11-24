"""Prelaunch checks never allocate episodes, replay work, or hide probe state."""
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metaos_diagnostics import error
from metaos_harness.campaign import Campaign
from metaos_harness.campaign_contracts import PreflightEvidence, PreflightFailure
from metaos_harness.preflight import export_preflight
from metaos_harness.diagnostics import export_campaign
from metaos_robocasa_campaign.preflight import check_resources
from metaos_robocasa_campaign.preflight import REQUIRED_HARNESS
from metaos_robocasa_campaign.queries import Queries, QueryFailure
from metaos_runtime.process import alive
from test_transactional_campaign import Executor

ROOT = Path(__file__).absolute().parents[1]


def workspace(prefix):
    parent = Path(os.environ.get('METAOS_TEST_ROOT', tempfile.gettempdir()))
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))


class GenericPreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace('preflight-generic-')
        self.executor = Executor()
        self.output = self.root / 'output'

    def campaign(self):
        return Campaign({'count': 1}, {'executor': self.executor},
            {'fingerprint': 'f' * 64, 'run_dir': str(self.output)})

    def test_standalone_preflight_has_no_ledger_or_attempts_and_exports_safely(self):
        result = self.campaign().preflight()
        self.assertEqual(result['status'], 'preflight_passed')
        self.assertEqual(self.executor.executed, [])
        self.assertFalse((self.output / 'attempts.sqlite3').exists())
        export_preflight(self.output, self.root / 'safe.json')
        report = json.loads((self.root / 'safe.json').read_text())
        self.assertTrue(report['sanitized_diagnostic_export'])
        self.assertNotIn(str(self.output), (self.root / 'safe.json').read_text())
        with self.assertRaises(FileExistsError):
            self.campaign().preflight()

    def test_failed_checks_retain_chain_and_never_copy_exception_text(self):
        self.executor.fail_preflight = True
        result = self.campaign().run()
        self.assertEqual((result['status'], result['attempts']), ('preflight_failed', []))
        self.executor.fail_preflight = False
        result = self.campaign().run(resume=True)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([r['status'] for r in result['preflight_checks']], ['preflight_failed', 'preflight_passed'])
        export_campaign(self.output, self.root / 'safe.json')
        self.assertNotIn('fixture-secret', (self.root / 'safe.json').read_text())

    def test_unconfirmed_preflight_cleanup_blocks_resume_without_new_probes(self):
        calls = []
        def preflight(output):
            calls.append(output)
            path = output / 'probe.json';path.write_text('{}')
            raise PreflightFailure(error('preflight.cleanup', 'probe_unconfirmed'),
                PreflightEvidence(path, cleanup_confirmed=False))
        self.executor.preflight = preflight
        self.assertEqual(self.campaign().run()['status'], 'preflight_failed')
        self.assertEqual(self.campaign().run(resume=True)['status'], 'blocked')
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.executor.executed, [])

    def test_provider_evidence_mutation_prevents_resume_and_safe_export(self):
        def preflight(output):
            path = output / 'provider.json';path.write_text('{"private":"payload"}')
            return PreflightEvidence(path)
        self.executor.preflight = preflight
        self.campaign().run()
        path = next(self.output.glob('preflight/*/provider/provider.json'))
        path.write_text('changed')
        with self.assertRaises(ValueError):
            self.campaign().run(resume=True)
        with self.assertRaises(ValueError):
            export_campaign(self.output, self.root / 'changed.json')

    def test_cancelled_preflight_never_executes_and_external_evidence_is_refused(self):
        self.executor.preflight = lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
        self.assertEqual(self.campaign().preflight()['status'], 'cancelled')
        self.output = self.root / 'external-output'
        outside = self.root / 'outside.json';outside.write_text('{}')
        self.executor.preflight = lambda _: PreflightEvidence(outside)
        result = self.campaign().preflight()
        self.assertEqual(result['status'], 'preflight_failed')
        self.assertFalse(result['cleanup_confirmed'])

    def test_safe_export_rejects_active_lock(self):
        self.campaign().preflight()
        with (self.output / 'preflight.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(RuntimeError):
                export_preflight(self.output, self.root / 'busy.json')

    def test_query_inherits_preflight_lock_across_scheduler_crash(self):
        script = '''
import os,sys
from pathlib import Path
from metaos_harness.campaign import Campaign
from metaos_robocasa_campaign.queries import Queries
class E:
 def identity(self):return {'fixture':True}
 def cases(self):return [{'task':'cpu'}]
 def execute(self,*a,**k):raise AssertionError()
 def reconcile(self,*a):raise AssertionError()
 def preflight(self,output):
  Queries(output).run('fixture',[sys.executable,'-c','import os,signal,time;time.sleep(.1);os.kill(os.getppid(),signal.SIGKILL);time.sleep(.8)'],{},5)
Campaign({}, {'executor':E()}, {'fingerprint':'f'*64,'run_dir':sys.argv[1]}).preflight()
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(self.output)], timeout=5)
        self.assertEqual(result.returncode, -9)
        with self.assertRaises(RuntimeError):
            export_preflight(self.output, self.root / 'alive.json')
        path = next(self.output.glob('preflight/*/provider/queries.json'))
        identity = json.loads(path.read_text())['queries'][0]['identity']
        end = time.monotonic() + 5
        while alive(identity) and time.monotonic() < end:
            time.sleep(.02)
        self.assertFalse(alive(identity))
        with self.assertRaises(ValueError):
            export_preflight(self.output, self.root / 'incomplete.json')


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace('preflight-query-')
        self.queries = Queries(self.root)

    def run_query(self, source, timeout=.25):
        return self.queries.run('fixture', [sys.executable, '-I', '-B', '-c', source], {}, timeout)

    def test_timeout_is_bounded_and_cleanup_preserves_primary_cause(self):
        with self.assertRaisesRegex(QueryFailure, 'query_timeout'):
            self.run_query('import time;time.sleep(10)')
        self.assertTrue(self.queries.clean)
        self.assertFalse(alive(self.queries.rows[0]['identity']))

    def test_forced_probe_exit_is_not_reported_as_confirmed_cleanup(self):
        with self.assertRaisesRegex(QueryFailure, 'query_timeout'):
            self.run_query('import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(10)')
        self.assertTrue(self.queries.rows[0]['forced'])
        self.assertFalse(self.queries.clean)
        self.assertFalse(alive(self.queries.rows[0]['identity']))

    def test_output_is_bounded_and_raw_payload_is_not_retained(self):
        with self.assertRaisesRegex(QueryFailure, 'query_output_limit'):
            self.run_query('import os;os.write(1,b"private-payload"*10000)')
        self.assertNotIn('private-payload', (self.root / 'queries.json').read_text())

    def test_owned_session_children_are_stopped_on_timeout(self):
        with self.assertRaisesRegex(QueryFailure, 'query_timeout'):
            self.run_query('import subprocess,sys,time;subprocess.Popen([sys.executable,"-c","import time;time.sleep(10)"]);time.sleep(10)', .4)
        self.assertTrue(self.queries.rows[0]['children'])
        self.assertTrue(self.queries.clean)
        self.assertTrue(all(not alive(i) for i in self.queries.rows[0]['children']))

    def test_postspawn_journal_failure_still_cleans_owned_child(self):
        original, count = self.queries.save, [0]
        def save():
            count[0] += 1
            if count[0] == 2:
                raise OSError('private-disk-error')
            original()
        with patch.object(self.queries, 'save', side_effect=save), self.assertRaises(OSError):
            self.run_query('import time;time.sleep(10)')
        self.assertFalse(alive(self.queries.rows[0]['identity']))

    def test_storage_probe_inherits_owner_lock(self):
        from metaos_storage.guard import Guard
        workspace = self.root / 'guard';workspace.mkdir()
        with (self.root / 'owner.lock').open('w+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            guard = Guard({'api': 'metaos.storage/v1'}, self.root, workspace, pass_fds=(lock.fileno(),))
            raw = guard.command([sys.executable, '-I', '-c',
                'import os,sys;os.fstat(int(sys.argv[1]));print("inherited")', str(lock.fileno())], 2)
            self.assertEqual(raw.strip(), b'inherited')
            self.assertTrue(guard.rows[-1]['stop_confirmed'])


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace('preflight-resources-')
        self.token = 'local-fixture-token'
        self.hits = []
        owner = self
        class API(BaseHTTPRequestHandler):
            def log_message(self, *_):pass
            def do_POST(self):raise AssertionError('inference must not be sent')
            def do_GET(self):
                owner.hits.append(self.path)
                body = json.dumps({'data': [{'id': 'fixture-model'}]}).encode()
                self.send_response(200 if self.headers.get('Authorization') == 'Bearer ' + owner.token else 401)
                self.send_header('Content-Length', str(len(body)));self.end_headers();self.wfile.write(body)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), API)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True);self.thread.start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        self.docker = self.root / 'docker'
        self.docker.write_text('#!' + sys.executable + '\nimport json,sys\na=sys.argv\n'
            'print(json.dumps("sha256:"+"a"*64) if "image" in a else json.dumps({"nvidia":{}}) if "{{json .Runtimes}}" in a else json.dumps(' + repr(str(self.root)) + '))\n')
        self.docker.chmod(0o700)
        self.gpu = self.root / 'nvidia-smi';self.gpu.write_text('#!' + sys.executable + '\nprint("0, GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee, 24000, 12000, 0")\n');self.gpu.chmod(0o700)
        endpoint = 'http://127.0.0.1:' + str(self.server.server_port) + '/v1'
        self.storage = self.root / 'storage.json'
        self.storage.write_text(json.dumps({'api': 'metaos.storage/v1', 'policy': {'min_free_bytes': 0,
            'stop_free_bytes': 0, 'min_free_inodes': 0, 'stop_free_inodes': 0},
            'docker': {'binary': str(self.docker), 'host': 'unix:///fixture.sock', 'probe_directory': str(self.root)}}))
        self.connection = self.root / 'connection.json'
        self.connection.write_text(json.dumps({'api': 'metaos.model-connection/v1', 'endpoint': endpoint,
            'model': 'fixture-model', 'api_key_env': 'OPENAI_API_KEY'}))
        self.bundle = {'fingerprint': 'a' * 64, 'system': 'system', 'application': 'app', 'components': {
            'system': {'bindings': {'storage': 'storage', 'model': 'model'}, 'paths': {'python': {'path': sys.executable}}, 'descriptor': {}},
            'app': {'bindings': {}, 'paths': {'python': {'path': sys.executable}}, 'descriptor': {}},
            'context': {'bindings': {}, 'paths': {'source': {'path': str(self.root)}}, 'descriptor': {}},
            'storage': {'bindings': {}, 'paths': {'config': {'path': str(self.storage)}}, 'descriptor': {'provides': ['metaos.storage/v1']}},
            'model': {'bindings': {}, 'paths': {'config': {'path': str(self.connection)}}, 'descriptor': {'provides': ['metaos.model-connection/v1']}}}}
        self.agent = {'fixture': True}
        self.compatibility = REQUIRED_HARNESS
        self.executor = SimpleNamespace(config={'preflight': {'nvidia_smi': str(self.gpu)}},
            expected={'device': {'image': 'sha256:' + 'a' * 64, 'gpu_device': 0, 'docker_host': 'unix:///fixture.sock'},
                'context_alias': 'context', 'experiment': {'agent': self.agent}})
        import runpy
        self.local = runpy.run_path(str(ROOT / 'scripts/metaos_local.py'))
        self.original = Queries.run

    def check(self, *, credentials=True):
        output = self.root / ('output-' + str(len(list(self.root.glob('output-*')))))
        output.mkdir()
        def run(queries, operation, *args, **kwargs):
            if operation == 'native.lifecycle':return b'--worker-cleanup-timeout --native-cleanup-timeout'
            if operation == 'native.harness':return json.dumps(self.compatibility).encode()
            if operation == 'native.policy':return b'{}'
            return self.original(queries, operation, *args, **kwargs)
        with patch.dict(os.environ, {'OPENAI_API_KEY': self.token if credentials else ''}), \
                patch.object(Queries, 'run', run), patch('metaos_robocasa_campaign.preflight.validate_agent', return_value=self.agent):
            try:
                evidence = check_resources(self.executor, self.local, self.bundle, output)
            except PreflightFailure as exc:
                return json.loads((output / 'resources.json').read_text()), exc.evidence
        return json.loads((output / 'resources.json').read_text()), evidence

    def test_read_only_resource_chain_reuses_real_storage_and_http_probes(self):
        report, evidence = self.check()
        self.assertEqual(report['status'], 'preflight_passed')
        self.assertTrue(evidence.cleanup_confirmed)
        self.assertEqual(self.hits, ['/health', '/v1/models'])
        self.assertFalse(any(report[k] for k in ('episode_started', 'image_pulled', 'ssh_started', 'inference_sent')))

    def test_missing_credentials_still_collects_local_metrics_without_model_requests(self):
        report, _ = self.check(credentials=False)
        self.assertEqual(report['status'], 'preflight_failed')
        self.assertIn('gpu_observation', report)
        self.assertEqual(self.hits, [])

    def test_old_native_harness_is_rejected_even_if_agent_configuration_loads(self):
        self.compatibility = {}
        report, _ = self.check()
        native = next(r for r in report['checks'] if r['stage'] == 'preflight.native')
        self.assertEqual(native['status'], 'failed')
        self.assertEqual(native['error']['code'], 'native_harness_compatibility_missing')

    def test_gpu_memory_and_storage_watermarks_are_separate_failures(self):
        self.executor.config['preflight']['min_gpu_free_mib'] = 20000
        value = json.loads(self.storage.read_text());value['policy']['min_free_bytes'] = 2**60
        self.storage.write_text(json.dumps(value))
        report, _ = self.check()
        codes = [r['error']['code'] for r in report['checks'] if r['status'] == 'failed']
        self.assertIn('storage_admission_rejected', codes)
        self.assertIn('gpu_memory_below_watermark', codes)

    def test_storage_declaration_and_dependency_are_required(self):
        self.bundle['components']['system']['bindings'].pop('storage')
        report, _ = self.check()
        self.assertIn('storage_dependency_missing', [r.get('error', {}).get('code') for r in report['checks']])

    def test_owned_ssh_is_static_only_and_remote_readiness_is_deferred(self):
        key = self.root / 'fixture-key';key.write_text('not-a-real-key');key.chmod(0o600)
        hosts = self.root / 'known-hosts';hosts.write_text('fixture')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0));port = sock.getsockname()[1]
        value = json.loads(self.connection.read_text());value['endpoint'] = f'http://127.0.0.1:{port}/v1'
        value['ssh'] = {'host': '127.0.0.1', 'port': 22, 'user': 'fixture', 'remote_port': 8000,
            'binary': '/usr/bin/ssh', 'known_hosts': str(hosts), 'identity_file_env': 'FIXTURE_KEY'}
        self.connection.write_text(json.dumps(value))
        with patch.dict(os.environ, {'FIXTURE_KEY': str(key)}):
            report, evidence = self.check()
        self.assertEqual(report['status'], 'preflight_passed')
        self.assertEqual(evidence.deferred, ('model.remote_readiness',))
        self.assertEqual(self.hits, [])


if __name__ == '__main__':unittest.main()
