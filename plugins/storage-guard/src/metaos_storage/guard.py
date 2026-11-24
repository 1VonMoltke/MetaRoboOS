"""Own bounded probe children; never probe from a control RPC or lease thread."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from metaos_diagnostics import append_error, error
from metaos_runtime.process import alive, atomic_json, process_identity
from .config import fingerprint,validate
from .sample import evaluate,ordinary


class ProbeFailure(Exception):
    def __init__(self,code):
        super().__init__(code)
        self.code = code


class ProbeCancelled(Exception):
    pass


class Guard:
    def __init__(self,config,root,workspace,*,stopping=None,pass_fds=()):
        self.config,self.root,self.workspace = validate(config),Path(root).absolute(),Path(workspace).absolute()
        self.stopping = stopping or threading.Event()
        self.pass_fds = tuple(pass_fds)
        self.lock = threading.RLock()
        self.child,self.active = None,None
        self.rows,self.generations,self.reaped = [],0,0
        self.forced = False
        self.report = {"api":"metaos.storage-state/v1","owner":uuid.uuid4().hex,"service":process_identity(),
            "config_fingerprint":fingerprint(self.config),"state":"starting","sample":None,"decision":None,
            "first_error":None,"cleanup_confirmed":False,"metrics":{"samples":0,"max_probe_s":0.,"max_io_latency_s":{}}}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.report))

    def save(self,**values):
        with self.lock:
            self.report.update(values)
            self.report.update(generations=self.generations,reaped=self.reaped,children=self.rows,
                active_child=self.active,forced=self.forced)
            atomic_json(self.workspace/'storage.json',self.report)

    def stop_child(self):
        if self.child is None:
            return not self.forced
        child,row = self.child,self.active
        if child.poll() is None:
            if not alive(row['identity']):
                return False
            try:
                child.terminate()
            except ProcessLookupError:
                pass
            try:
                child.wait(self.config['policy']['cleanup_timeout_s'])
            except subprocess.TimeoutExpired:
                row['forced'] = self.forced = True
                if alive(row['identity']):
                    child.kill()
                try:
                    child.wait(.5)
                except subprocess.TimeoutExpired:
                    return False
        row.update(state='exited',exit_code=child.poll(),stop_confirmed=child.poll() is not None and not row['forced'])
        if child.stdout:
            child.stdout.close()
        self.reaped += 1
        self.rows.append(row)
        # Reaped successful probes need no continuing process authority. Bound
        # the diagnostic tail; forced/unknown closure remains a permanent flag.
        self.rows = self.rows[-32:]
        self.child,self.active = None,None
        self.save()
        return not self.forced

    def command(self,argv,timeout):
        self.generations += 1
        row = {'kind':'process','generation':self.generations,'state':'spawning','pid':None,'identity':None,
            'exit_code':None,'forced':False,'stop_confirmed':False}
        self.active = row
        self.save()
        env = {k:os.environ[k] for k in ('PATH','HOME','LANG','LC_ALL','LD_LIBRARY_PATH') if k in os.environ}
        try:
            self.child = subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                env=env,pass_fds=self.pass_fds)
        except OSError:
            row.update(state='not_launched',stop_confirmed=True)
            self.rows.append(row)
            self.rows = self.rows[-32:]
            self.active = None
            self.save()
            raise ProbeFailure('storage_probe_spawn_failed') from None
        row.update(state='launched',pid=self.child.pid,identity=process_identity(self.child.pid))
        self.save()
        end = time.monotonic()+timeout
        primary = None
        try:
            while True:
                if self.stopping.is_set():
                    raise ProbeCancelled
                remaining = end-time.monotonic()
                if remaining <= 0:
                    raise ProbeFailure('storage_probe_timeout')
                try:
                    stdout,_ = self.child.communicate(timeout=min(.1,remaining))
                    break
                except subprocess.TimeoutExpired:
                    pass
            if self.stopping.is_set():
                raise ProbeCancelled
            if self.child.returncode or len(stdout)>65536:
                raise ProbeFailure('storage_probe_failed')
            return stdout
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if not self.stop_child() and primary is None:
                raise ProbeFailure('storage_probe_cleanup_unconfirmed')

    def probe(self):
        request = {'root':str(self.root),'max_scan_entries':self.config['policy']['max_scan_entries']}
        deadline = time.monotonic()+self.config['policy']['probe_timeout_s']
        if 'docker' in self.config:
            docker = self.config['docker']
            raw = self.command([docker['binary'],'--host',docker['host'],'info','--format','{{json .DockerRootDir}}'],
                max(.001,deadline-time.monotonic()))
            try:
                path = json.loads(raw)
                if not isinstance(path,str) or not Path(path).is_absolute():
                    raise ValueError
            except (ValueError,TypeError):
                raise ProbeFailure('storage_docker_root_invalid') from None
            request.update(docker_root=path,docker_probe_directory=docker['probe_directory'])
        raw = self.command([sys.executable,'-I','-B','-m','metaos_storage','_sample',json.dumps(request)],
            max(.001,deadline-time.monotonic()))
        try:
            result = json.loads(raw)
            if result.get('api')=='metaos.storage-sample-error/v1':
                self.save(probe_error={k:result.get(k) for k in ('code','exception','errno')})
                raise ProbeFailure(result['code'])
            if result.get('api') != 'metaos.storage-sample/v1':
                raise ValueError
            return result
        except (ValueError,TypeError,AttributeError):
            raise ProbeFailure('storage_probe_invalid') from None

    def run(self,*,once=False):
        ordinary(self.root)
        if any(p.is_symlink() for p in (self.workspace,*self.workspace.parents)):
            raise ValueError('Use an ordinary new guard workspace')
        self.workspace.mkdir(parents=True,mode=0o700,exist_ok=False)
        self.save()
        admitted = False
        try:
            while not self.stopping.is_set():
                started = time.monotonic()
                sample = self.probe()
                metrics = self.report['metrics']
                metrics['samples'] += 1
                metrics['max_probe_s'] = max(metrics['max_probe_s'],time.monotonic()-started)
                for row in sample['volumes']:
                    role = row['role']
                    metrics['max_io_latency_s'][role] = max(metrics['max_io_latency_s'].get(role,0.),row['io_latency_s'])
                decision = evaluate(sample,self.config['policy'],admitted=admitted)
                self.save(sample=sample,decision=decision,state=decision['state'])
                if decision['state'] == 'failed':
                    raise ProbeFailure('storage_runtime_watermark' if admitted else 'storage_admission_rejected')
                admitted = True
                if once:
                    return 0
                self.stopping.wait(self.config['policy']['poll_interval_s'])
            return 0
        except ProbeCancelled:
            return 0
        except ProbeFailure as exc:
            diagnostic = error('storage.guard',exc.code)
            append_error(self.workspace/'diagnostics.jsonl',diagnostic)
            self.save(state='failed',first_error=diagnostic)
            return 2
        finally:
            clean = self.stop_child()
            self.save(state='closed',cleanup_confirmed=clean)
            if not clean:
                append_error(self.workspace/'diagnostics.jsonl',error('storage.cleanup','storage_probe_cleanup_unconfirmed'),cleanup=True)
            atomic_json(self.workspace/'cleanup.json',{'api':'metaos.service-cleanup/v1','owner':self.report['service'],
                'cleanup_confirmed':clean,'forced':self.forced,'resources':self.rows+([self.active] if self.active else []),
                'probe_generations':self.generations,'reaped':self.reaped})
