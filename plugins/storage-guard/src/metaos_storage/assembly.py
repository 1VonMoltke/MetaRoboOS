"""Attach storage admission to every owned service before OS/application start."""
import json
from pathlib import Path
import runpy

from metaos_runtime.process import atomic_json
from .config import validate,fingerprint
from .cli import resource


def attach(config_path,python,template,composer,output):
    config = validate(json.loads(Path(config_path).read_text()))
    template,output = Path(template).absolute(),Path(output).absolute()
    if output.exists() or any(p.is_symlink() for p in (output,*output.parents)) or output.is_relative_to(template):
        raise ValueError('Use a new external ordinary assembly directory')
    local = runpy.run_path(str(Path(composer).absolute()))
    original = local['verify'](template)
    alias = 'storage_guard'
    for name,node in original['components'].items():
        if name==alias or alias in node['descriptor'].get('requires',{}):
            raise ValueError('Storage guard already attached')
        for item in node['paths'].values():
            if item['mode'] in {'tree','python'} and output.is_relative_to(Path(item['path'])):
                raise ValueError('Output overlaps frozen input')
    hosts = {n['config'].get('docker_host','unix:///var/run/docker.sock') for n in
        original['system_plan']['lock']['spec']['components'].values() if str(n.get('config',{}).get('image','')).startswith('sha256:')}
    if hosts and (len(hosts)!=1 or config.get('docker',{}).get('host') not in hosts):
        raise ValueError('Storage guard must inspect the same local Docker daemon as the OS')
    output.mkdir(parents=True,mode=0o700)
    pool = output/'resources'
    pool.mkdir()
    resource(config_path,python,pool/alias)
    components = {alias:{'resource':alias}}
    for name,node in original['components'].items():
        desc = json.loads(json.dumps(node['descriptor']))
        desc['paths'] = node['paths']
        bindings = dict(node['bindings'])
        if desc['kind']!='asset':
            desc.setdefault('requires',{})[alias] = 'metaos.storage/v1'
            bindings[alias] = alias
        directory = pool/name
        directory.mkdir()
        atomic_json(directory/'resource.json',desc)
        components[name] = {'resource':name,'bindings':bindings}
    spec = output/'local.json'
    atomic_json(spec,{'api':'metaos.local-harness/v1','components':components})
    local['build'](spec,pool,output/'bundle')
    derived = local['verify'](output/'bundle')
    if derived['system_plan']!=original['system_plan'] or any(derived['inputs'][n]!=original['inputs'][n] for n in original['components']):
        raise ValueError('Derived assembly changed original inputs')
    local['verify'](template)
    report = {'status':'prepared','bundle':str(output/'bundle'),'bundle_fingerprint':derived['fingerprint'],
        'template_fingerprint':original['fingerprint'],'policy_fingerprint':fingerprint(config),
        'storage_probed':False,'devices_started':False}
    atomic_json(output/'assembly.json',report)
    return report
