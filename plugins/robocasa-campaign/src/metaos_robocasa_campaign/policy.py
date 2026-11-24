"""Identify composed native configuration without creating an Agent/model."""
import json
import re
import subprocess
from urllib.parse import urlsplit

from metaos_harness.graph import digest


IDENTIFY_AGENT = r'''
import hashlib,json,sys
from metaos_robocasa_harness.agent_service import load_config
def sha(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
c=load_config(sys.argv[1]);d=c.document;r=d.get('runtime',{});m=r.get('llm',{});a=d.get('agent',{})
print(json.dumps({'fingerprint':c.fingerprint,'document_sha256':sha(d),'factory':c.factory,
    'model':{'id':m.get('model'),'endpoint':m.get('base_url','').rstrip('/'),
        'configuration_sha256':sha(m),'weights_verified':False},
    'tool_retries':r.get('tool_retries','implementation_default'),
    'agent_limits':{k:a[k] for k in ('max_turns','max_tokens','planner_timeout_s','action_timeout_s','invalid_action_retries') if k in a},
    'runtime_sha256':sha(r)}))
'''


def validate_agent(value):
    if (not isinstance(value, dict) or set(value) != {'fingerprint', 'document_sha256', 'factory',
            'model', 'tool_retries', 'agent_limits', 'runtime_sha256'}
            or value['factory'] != 'robots.robocasa.model_eval_agent:make_agent'):
        raise ValueError('Invalid composed Agent policy')
    for key in ('fingerprint', 'document_sha256', 'runtime_sha256'):
        if not isinstance(value[key], str) or not re.fullmatch('[a-f0-9]{64}', value[key]):
            raise ValueError('Invalid composed Agent identity')
    model = value['model']
    if (not isinstance(model, dict) or set(model) != {'id', 'endpoint', 'configuration_sha256', 'weights_verified'}
            or not isinstance(model['id'], str) or not re.fullmatch('[A-Za-z0-9_./:-]{1,256}', model['id'])
            or not isinstance(model['configuration_sha256'], str)
            or not re.fullmatch('[a-f0-9]{64}', model['configuration_sha256'])
            or model['weights_verified'] is not False or not isinstance(model['endpoint'], str)):
        raise ValueError('Invalid public model identity')
    endpoint = urlsplit(model['endpoint'])
    if (endpoint.scheme not in {'http', 'https'} or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.query or endpoint.fragment or any(c in model['endpoint'] for c in '\r\n\x00')):
        raise ValueError('Use a public model endpoint without embedded credentials')
    retries = value['tool_retries']
    if retries != 'implementation_default' and (type(retries) is not int or not 0 <= retries <= 10000):
        raise ValueError('Invalid declared tool retry policy')
    limits = value['agent_limits']
    if (not isinstance(limits, dict) or set(limits) - {'max_turns', 'max_tokens', 'planner_timeout_s',
            'action_timeout_s', 'invalid_action_retries'} or any(v is not None and
            (type(v) not in (int, float) or not 0 <= v <= 1e12) for v in limits.values())):
        raise ValueError('Invalid declared Agent limits')
    return json.loads(json.dumps(value, allow_nan=False))


def identify_agent(python, path, environment):
    loaded = subprocess.run([str(python), '-I', '-B', '-c', IDENTIFY_AGENT, str(path)],
        env=environment, capture_output=True, text=True, timeout=120)
    if loaded.returncode:
        raise ValueError('Cannot identify composed native Agent policy in the prepared environment')
    return validate_agent(json.loads(loaded.stdout))


def collect(config, bundle, context_alias, icl_revision, icl_checksums):
    agent = validate_agent(config['agent_policy'])
    if agent['fingerprint'] != config['agent_config_sha256']:
        raise ValueError('Agent policy fingerprint differs from the selected configuration')
    environments, assets, resources = {}, {}, {}
    for alias, node in bundle['components'].items():
        desc = node['descriptor']
        paths = bundle.get('inputs', {}).get(alias, {})
        for name, value in paths.items():
            if 'packages' in value:
                environments[alias + '.' + name] = {'fingerprint': digest(value),
                    'interpreter_sha256': value['interpreter_sha256'],
                    'packages': [{'name': p['name'], 'version': p['version'],
                        'files_sha256': digest(p['files'])} for p in value['packages']]}
            else:
                assets[alias + '.' + name] = digest(value)
        if desc.get('kind') != 'asset':
            resources[alias] = {'kind': desc.get('kind'), 'descriptor_sha256': digest(desc),
                'declared_budgets': {k: v for k, v in desc.items() if k.endswith('_timeout_s')
                    or k == 'log_limit_bytes'}}
    coverage = 'bundle_byte_locks' if bundle.get('inputs') and environments else 'incomplete_template'
    return {'api': 'metaos.robocasa-experiment/v1', 'coverage': coverage, 'agent': agent,
        'icl': {'revision': icl_revision, 'checksums_sha256': icl_checksums},
        'environments': environments, 'assets': assets, 'resources': resources,
        'os_lock_sha256': digest(bundle['system_plan']['lock']),
        'context_alias': context_alias, 'defaults': 'Unspecified limits are bound by locked implementation bytes',
        'model_identity_scope': 'Declared API model/configuration; remote weight identity is not attested'}
