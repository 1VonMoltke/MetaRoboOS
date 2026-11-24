"""Real bounded probe processes and CPU composition; no disk filling or GPU."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from metaos_storage import validate,sample,evaluate
from metaos_storage.guard import Guard,ProbeFailure
from metaos_storage.cli import resource
from metaos_storage.archive import archive
from metaos_storage.assembly import attach
from metaos_runtime.process import alive,process_identity

ROOT=Path(__file__).absolute().parents[1]
spec=importlib.util.spec_from_file_location('storage_local',ROOT/'scripts/metaos_local.py')
local=importlib.util.module_from_spec(spec)
spec.loader.exec_module(local)


def wait(condition,timeout=8.):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if condition():return
        time.sleep(.02)
    raise TimeoutError('Storage condition not observed')


class StorageTests(unittest.TestCase):
    def setUp(self):
        parent=Path(os.environ.get('METAOS_TEST_ROOT',tempfile.gettempdir()))
        parent.mkdir(parents=True,exist_ok=True)
        self.directory=Path(tempfile.mkdtemp(prefix=self._testMethodName+'-',dir=parent))
        self.root=self.directory/'run'
        self.root.mkdir()

    def config(self,**policy):
        return {'api':'metaos.storage/v1','policy':{'min_free_bytes':0,'stop_free_bytes':0,
            'min_free_inodes':0,'stop_free_inodes':0,'probe_timeout_s':3.,'poll_interval_s':.1,
            'cleanup_timeout_s':.2,**policy}}

    def start(self,config):
        guard=Guard(config,self.root,self.root/'storage/guard')
        results=[]
        thread=threading.Thread(target=lambda:results.append(guard.run()))
        thread.start()
        def close():
            guard.stopping.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            for row in guard.rows:
                self.assertFalse(alive(row.get('identity')))
        self.addCleanup(close)
        return guard,thread,results

    def test_validation_is_offline_and_rejects_invalid_watermark_order(self):
        for policy in ({'stop_free_bytes':10,'min_free_bytes':1},{'probe_timeout_s':True},
                {'max_run_bytes':1},{'min_free_fraction':float('nan')},{'max_scan_entries':0}):
            with self.subTest(policy=policy),self.assertRaises(ValueError):
                validate(self.config(**policy))
        for extra in ({'api_key':'secret'},{'docker':{'host':'tcp://remote:2375'}}):
            with self.assertRaises(ValueError):validate({**self.config(),**extra})
        self.assertEqual(list(self.root.iterdir()),[])

    def test_real_fsync_and_statvfs_leave_no_probe_file(self):
        result=sample({'root':str(self.root),'max_scan_entries':100})
        self.assertGreater(result['volumes'][0]['total_bytes'],0)
        self.assertGreater(result['volumes'][0]['total_inodes'],0)
        self.assertGreaterEqual(result['volumes'][0]['io_latency_s'],0)
        self.assertEqual(list(self.root.iterdir()),[])

    def test_bytes_inodes_fraction_and_latency_each_reject_admission(self):
        result={'volumes':[{'role':'output','total_bytes':100,'free_bytes':80,'free_inodes':80,'io_latency_s':.1}],
            'usage':{'bytes':0,'largest_log_bytes':0}}
        for policy,reason in (({'min_free_bytes':90},'output.free_bytes'),({'min_free_inodes':90},'output.free_inodes'),
                ({'min_free_fraction':.9},'output.free_fraction'),({'max_io_latency_s':.05},'output.io_latency')):
            decision=evaluate(result,validate(self.config(**policy))['policy'])
            self.assertIn(reason,decision['reasons'])
        result['volumes'][0]['free_inodes']=None
        decision=evaluate(result,validate(self.config(min_free_inodes=1))['policy'])
        self.assertIn('output.inode_capacity_unavailable',decision['reasons'])

    def test_warning_does_not_erase_strict_new_run_admission(self):
        result={'volumes':[{'role':'docker','total_bytes':100,'free_bytes':50,'free_inodes':20,'io_latency_s':.1}],
            'usage':{'bytes':0,'largest_log_bytes':0}}
        policy=validate(self.config(min_free_bytes=80,stop_free_bytes=20))['policy']
        self.assertEqual(evaluate(result,policy)['state'],'failed')
        self.assertEqual(evaluate(result,policy,admitted=True)['state'],'warning')
        result['volumes'][0]['free_bytes']=10
        self.assertEqual(evaluate(result,policy,admitted=True)['state'],'failed')

    def test_run_and_log_quotas_are_independent(self):
        result={'volumes':[],'usage':{'bytes':3000,'largest_log_bytes':2000}}
        policy=validate(self.config(max_run_bytes=2048,max_log_file_bytes=1024))['policy']
        self.assertEqual(evaluate(result,policy)['reasons'],['output.run_quota','output.log_quota'])

    def test_linked_inputs_and_scan_overflow_are_not_partial_success(self):
        (self.root/'link').symlink_to(self.directory)
        with self.assertRaises(ValueError):sample({'root':str(self.root),'max_scan_entries':10})
        (self.root/'link').unlink()
        for name in ('a','b'):(self.root/name).write_text('x')
        with self.assertRaises(ValueError):sample({'root':str(self.root),'max_scan_entries':1})

    def test_real_probe_admits_and_closes_owned_processes(self):
        guard=Guard(self.config(),self.root,self.root/'storage/guard')
        self.assertEqual(guard.run(once=True),0)
        self.assertTrue(guard.snapshot()['cleanup_confirmed'])
        self.assertIsNone(guard.snapshot()['first_error'])
        self.assertEqual(guard.reaped,1)
        self.assertEqual(guard.snapshot()['metrics']['samples'],1)
        self.assertIn('output',guard.snapshot()['metrics']['max_io_latency_s'])
        self.assertFalse(alive(guard.rows[0]['identity']))

    def test_actual_local_docker_root_and_output_are_both_probed(self):
        config={**self.config(),'docker':{'binary':'/usr/bin/docker','host':'unix:///var/run/docker.sock','probe_directory':'/tmp'}}
        guard=Guard(config,self.root,self.root/'storage/guard')
        self.assertEqual(guard.run(once=True),0,guard.snapshot())
        rows=guard.snapshot()['sample']['volumes']
        self.assertEqual([r['role'] for r in rows],['output','docker'])
        expected=json.loads(subprocess.check_output(['/usr/bin/docker','--host','unix:///var/run/docker.sock','info','--format','{{json .DockerRootDir}}']))
        self.assertEqual(rows[1]['path'],expected)
        self.assertEqual(rows[1]['device'],Path('/tmp').stat().st_dev)
        self.assertTrue(all(not alive(row['identity']) for row in guard.rows))

    def test_wrong_docker_probe_filesystem_is_rejected(self):
        self.assertNotEqual(self.root.stat().st_dev,Path('/tmp').stat().st_dev)
        config={**self.config(),'docker':{'binary':'/usr/bin/docker','host':'unix:///var/run/docker.sock','probe_directory':str(self.root)}}
        guard=Guard(config,self.root,self.root/'storage/guard')
        self.assertEqual(guard.run(once=True),2)
        self.assertEqual(guard.snapshot()['first_error']['code'],'storage_probe_filesystem_mismatch')
        self.assertTrue(guard.snapshot()['cleanup_confirmed'])

    def test_runtime_quota_stops_without_deleting_the_artifact(self):
        guard,thread,results=self.start(self.config(max_run_bytes=2*1024**2))
        wait(lambda:guard.snapshot()['state']=='ready')
        (self.root/'episode.bin').write_bytes(b'x'*(3*1024**2))
        thread.join(5)
        self.assertEqual(results,[2])
        self.assertEqual(guard.snapshot()['first_error']['code'],'storage_runtime_watermark')
        self.assertIn('output.run_quota',guard.snapshot()['decision']['reasons'])
        self.assertTrue((self.root/'episode.bin').exists())

    def test_probe_timeout_retains_primary_and_forced_cleanup_is_not_confirmed(self):
        class Slow(Guard):
            def probe(inner):
                return inner.command([sys.executable,'-c',
                    'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(10)'],.2)
        guard=Slow(self.config(cleanup_timeout_s=.05),self.root,self.root/'storage/guard')
        started=time.monotonic()
        self.assertEqual(guard.run(once=True),2)
        self.assertLess(time.monotonic()-started,2.)
        self.assertEqual(guard.snapshot()['first_error']['code'],'storage_probe_timeout')
        self.assertFalse(guard.snapshot()['cleanup_confirmed'])
        self.assertFalse(guard.stop_child())
        self.assertFalse(alive(guard.rows[0]['identity']))
        marker=json.loads((guard.workspace/'cleanup.json').read_text())
        self.assertTrue(marker['forced'])
        self.assertFalse(marker['cleanup_confirmed'])

    def test_cancelled_probe_is_bounded_and_does_not_invent_execution_failure(self):
        class Slow(Guard):
            def probe(inner):
                return inner.command([sys.executable,'-c','import time;time.sleep(10)'],3.)
        guard=Slow(self.config(),self.root,self.root/'storage/guard')
        results=[]
        thread=threading.Thread(target=lambda:results.append(guard.run()))
        thread.start()
        wait(lambda:guard.active is not None and guard.active.get('identity') is not None)
        guard.stopping.set()
        thread.join(2)
        self.assertEqual(results,[0])
        self.assertTrue(guard.snapshot()['cleanup_confirmed'])
        self.assertIsNone(guard.snapshot()['first_error'])
        self.assertFalse(alive(guard.rows[0]['identity']))

    def test_many_reaped_probes_have_bounded_history_without_losing_cleanup(self):
        guard=Guard(self.config(),self.root,self.root/'storage/guard')
        guard.workspace.mkdir(parents=True)
        for _ in range(35):
            self.assertEqual(guard.command([sys.executable,'-c','print("ok")'],2.),b'ok\n')
        self.assertEqual(len(guard.rows),32)
        self.assertEqual((guard.generations,guard.reaped),(35,35))
        self.assertTrue(guard.stop_child())

    def test_bounded_stdout_drains_large_output_and_marks_discarded_bytes(self):
        capture=local.BoundedLog(self.root/'child.log',4096)
        child=subprocess.Popen([sys.executable,'-c','import os;os.write(1,b"x"*(4*1024**2))'],stdout=subprocess.PIPE)
        capture.attach(child.stdout)
        child.wait(5)
        stats=capture.close()
        self.assertTrue(stats['complete'])
        self.assertEqual(stats['received_bytes'],4*1024**2)
        self.assertLessEqual((self.root/'child.log').stat().st_size,4096)
        self.assertGreater(stats['dropped_bytes'],0)

    def test_stalled_log_writer_does_not_stop_child_output_or_wait_indefinitely(self):
        gate=threading.Event()
        original=os.write
        capture=local.BoundedLog(self.root/'slow.log',4096)
        def slow(fd,data):
            if fd==capture.fd:gate.wait(3)
            return original(fd,data)
        with patch.object(local.os,'write',side_effect=slow):
            child=subprocess.Popen([sys.executable,'-c','import os;os.write(1,b"x"*(4*1024**2))'],stdout=subprocess.PIPE)
            capture.attach(child.stdout)
            try:
                child.wait(2)
                stats=capture.close()
                self.assertFalse(stats['complete'])
                self.assertGreater(stats['dropped_bytes'],0)
                self.assertTrue(capture.reader_done.is_set())
            finally:
                gate.set()
                capture.writer.join(3)
        self.assertTrue(capture.writer_done.is_set())

    def composition(self,policy,app=None):
        pool=self.directory/'pool'
        local.init_pool(pool,ROOT/'evidence/p1p2-latest.json')
        for name in ('mock','mock-check'):
            path=pool/name/'resource.json'
            desc=local.read(path)
            desc['paths']['python']['path']=sys.executable
            if app is not None and name=='mock-check':
                script=self.directory/'app.py';script.write_text(app)
                desc['paths']['script']['path']=str(script)
                desc['command']=['{self.paths.python}','-I','-B','{self.paths.script}']
            local.write(path,desc)
        template=self.directory/'template'
        local.build(pool/'mock.json',pool,template)
        declaration=self.directory/'policy.json';local.write(declaration,policy)
        report=attach(declaration,Path(sys.executable),template,ROOT/'scripts/metaos_local.py',self.directory/'assembly')
        self.assertFalse(report['storage_probed'])
        return Path(report['bundle'])

    def test_real_composition_storage_gate_actions_and_independent_cleanup_audit(self):
        bundle=self.composition(self.config())
        result=local.run(bundle,self.root/'episode',30)
        self.assertEqual(result['status'],'application_completed')
        self.assertTrue(result['cleanup_confirmed'])
        report=local.read(self.root/'episode/run.json')
        self.assertEqual(report['processes'][0]['alias'],'storage_guard')
        self.assertTrue(report['services_cleanup']['storage_guard']['confirmed'])
        self.assertEqual([r['case'] for r in local.read(self.root/'episode/actions.json')['cases']],['normal','cancel','expire'])
        from metaos_robocasa_campaign.resources import observe
        audited=observe(self.root/'episode',image='sha256:'+'a'*64,docker_host=None,
            bundle_fingerprint=report['bundle_fingerprint'],services={'storage_guard':'storage/storage_guard/cleanup.json'},system_alias='system')
        self.assertTrue(audited['confirmed'],audited)

    def test_admission_failure_proves_no_os_launch_and_preserves_reason(self):
        bundle=self.composition(self.config(min_free_bytes=2**59),'raise AssertionError("must not run")\n')
        result=local.run(bundle,self.root/'episode',15)
        self.assertEqual(result['status'],'infrastructure_error')
        self.assertTrue(result['cleanup_confirmed'])
        report=local.read(self.root/'episode/run.json')
        self.assertTrue(report['system_not_started'])
        self.assertEqual([p['alias'] for p in report['processes']],['storage_guard'])
        state=local.read(self.root/'episode/storage/storage_guard/storage.json')
        self.assertEqual(state['first_error']['code'],'storage_admission_rejected')

    def test_runtime_guard_failure_stops_application_without_resource_replay(self):
        bundle=self.composition(self.config(max_run_bytes=2*1024**2),
            'from pathlib import Path\nimport time\nPath("episode.bin").write_bytes(b"x"*(3*1024**2))\ntime.sleep(15)\n')
        result=local.run(bundle,self.root/'episode',15)
        report=local.read(self.root/'episode/run.json')
        self.assertEqual(result['status'],'infrastructure_error')
        self.assertTrue(result['cleanup_confirmed'])
        self.assertEqual(report['execution_error']['stage'],'service.run')
        self.assertEqual(len([r for r in report['processes'] if r['alias']=='harness']),1)

    def closed_run(self):
        identity={'pid':2147483647,'start_ticks':'1','boot_id':'00000000-0000-0000-0000-000000000000'}
        local.write(self.root/'run.json',{'status':'application_completed','cleanup_confirmed':True,
            'processes':[{'alias':'fixture','pid':identity['pid'],'identity':identity}]})
        (self.root/'results').mkdir()
        (self.root/'results/score.json').write_text('{"fixture_only":true}')

    def test_local_archive_keeps_source_bytes_and_checks_archived_hashes(self):
        self.closed_run()
        path=self.root/'results/score.json';before=path.read_bytes()
        output=self.directory/'artifacts.tar'
        manifest=archive(self.root,output,['results'],max_bytes=2*1024**2)
        self.assertFalse(manifest['source_modified'])
        self.assertFalse(manifest['sanitized_diagnostic_export'])
        self.assertEqual(path.read_bytes(),before)
        with tarfile.open(output) as tar:self.assertEqual(tar.extractfile('results/score.json').read(),before)
        self.assertTrue(output.with_name(output.name+'.manifest.json').is_file())
        with self.assertRaises(ValueError):archive(self.root,output,['results'],max_bytes=2*1024**2)

    def test_archive_refuses_active_unconfirmed_secrets_links_and_small_budgets(self):
        self.closed_run()
        output=self.directory/'artifacts.tar'
        for include in ('../escape','/absolute'):
            with self.assertRaises(ValueError):archive(self.root,output,[include],max_bytes=2*1024**2)
        (self.root/'credentials.json').write_text('fixture-secret')
        with self.assertRaises(ValueError):archive(self.root,output,['credentials.json'],max_bytes=2*1024**2)
        with self.assertRaises(ValueError):archive(self.root,output,['results'],max_bytes=1024)
        (self.root/'results/link').symlink_to(self.root/'credentials.json')
        with self.assertRaises(ValueError):archive(self.root,output,['results'],max_bytes=2*1024**2)
        (self.root/'results/link').unlink()
        report=local.read(self.root/'run.json')
        report['processes'][0]['identity']=process_identity()
        local.write(self.root/'run.json',report)
        with self.assertRaises(ValueError):archive(self.root,output,['results'],max_bytes=2*1024**2)
        self.assertFalse(output.exists())
