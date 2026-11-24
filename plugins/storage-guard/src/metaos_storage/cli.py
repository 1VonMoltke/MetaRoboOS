"""Offline declarations and independent, bounded storage admission services."""
import argparse
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import re
import signal
import threading

from metaos_runtime.process import atomic_json
from .config import validate,fingerprint
from .guard import Guard
from .sample import sample,SampleFailure


def resource(config_path,python,output):
    config = validate(json.loads(Path(config_path).read_text()))
    python,output = Path(python).absolute(),Path(output).absolute()
    if not python.is_file() or not re.fullmatch('[a-z][a-z0-9_-]{0,63}',output.name):
        raise ValueError('Use an installed Python and resource directory identifier')
    paths = {'python':{'path':str(python),'mode':'python'},'config':{'path':'storage-policy.json','mode':'file'}}
    if 'docker' in config:
        if not Path(config['docker']['binary']).is_file():
            raise ValueError('Missing Docker binary')
        paths['docker'] = {'path':config['docker']['binary'],'mode':'file'}
    workspace = '{run.directory}/storage/'+output.name
    budget = config['policy']['probe_timeout_s']+config['policy']['cleanup_timeout_s']+5
    desc = {'api':'metaos.local-resource/v1','kind':'service','provides':['metaos.storage/v1'],
        'paths':paths,'endpoint':'http://127.0.0.1:{self.port}',
        'health_url':'http://127.0.0.1:{self.port}/health','startup_timeout_s':budget,'cleanup_timeout_s':budget,
        'cleanup_report':workspace+'/cleanup.json','outputs':{'policy_fingerprint':fingerprint(config)},
        'command':['{self.paths.python}','-I','-B','-m','metaos_storage','serve','--config','{self.paths.config}',
            '--root','{run.directory}','--workspace',workspace,'--health-port','{self.port}']}
    output.mkdir(parents=True,exist_ok=False,mode=0o700)
    atomic_json(output/'storage-policy.json',config)
    atomic_json(output/'resource.json',desc)
    return {'status':'prepared','resource':str(output),'policy_fingerprint':fingerprint(config),'storage_probed':False}


def serve(config,root,workspace,port):
    guard = Guard(config,root,workspace)
    class Health(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_GET(self):
            report = guard.snapshot()
            ready = report['state'] in {'ready','warning'}
            payload = json.dumps(report).encode()
            self.send_response(404 if self.path!='/health' else 200 if ready else 503)
            self.send_header('Content-Length',str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError,ConnectionResetError):
                pass
    server = ThreadingHTTPServer(('127.0.0.1',port),Health)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True)
    thread.start()
    previous = {sig:signal.signal(sig,lambda *_:guard.stopping.set()) for sig in (signal.SIGTERM,signal.SIGINT)}
    try:
        result = guard.run()
        print(json.dumps(guard.snapshot()))
        return result if guard.snapshot()['cleanup_confirmed'] else 3
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)
        for sig,handler in previous.items():
            signal.signal(sig,handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation',required=True)
    for name in ('validate','probe','serve','resource','attach'):
        child = sub.add_parser(name)
        child.add_argument('--config',type=Path,required=True)
        if name in {'probe','serve'}:
            child.add_argument('--root',type=Path,required=True)
            child.add_argument('--workspace',type=Path,required=True)
        if name=='serve':
            child.add_argument('--health-port',type=int,default=0)
        if name in {'resource','attach'}:
            child.add_argument('--python',type=Path,required=True)
            child.add_argument('--output',type=Path,required=True)
        if name=='attach':
            child.add_argument('--template-bundle',type=Path,required=True)
            child.add_argument('--composer',type=Path,required=True)
    child = sub.add_parser('_sample',help=argparse.SUPPRESS)
    child.add_argument('request')
    child = sub.add_parser('archive')
    child.add_argument('--source',type=Path,required=True)
    child.add_argument('--output',type=Path,required=True)
    child.add_argument('--include',action='append',required=True)
    child.add_argument('--max-bytes',type=int,required=True)
    args = parser.parse_args()
    try:
        if args.operation=='_sample':
            try:
                result = sample(json.loads(args.request))
            except (OSError,ValueError) as exc:
                result = {'api':'metaos.storage-sample-error/v1','code':getattr(exc,'code','storage_sample_failed'),
                    'exception':type(exc).__name__,'errno':getattr(exc,'errno',None)}
        elif args.operation=='archive':
            from .archive import archive
            result = archive(args.source,args.output,args.include,max_bytes=args.max_bytes)
        else:
            config = validate(json.loads(args.config.read_text()))
            if args.operation=='serve':
                return serve(config,args.root,args.workspace,args.health_port)
            if args.operation=='probe':
                guard = Guard(config,args.root,args.workspace)
                code = guard.run(once=True)
                print(json.dumps(guard.snapshot()))
                return code if guard.snapshot()['cleanup_confirmed'] else 3
            if args.operation=='resource':
                result = resource(args.config,args.python,args.output)
            elif args.operation=='attach':
                from .assembly import attach
                result = attach(args.config,args.python,args.template_bundle,args.composer,args.output)
            else:
                result = {'status':'valid','policy_fingerprint':fingerprint(config),'storage_probed':False}
        print(json.dumps(result))
        return 0
    except (OSError,ValueError,KeyError,TypeError) as exc:
        print(json.dumps({'status':'rejected','error':{'code':'storage_operation_failed','exception':type(exc).__name__}}))
        return 2
