"""Typed tool selection and verification for controller research tasks."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from antos_integrations import IntegrationBlocked, docs, public_topic
import antos_web
from gateway import configured_key


def validate(value, relative):
    if not isinstance(value, dict):
        raise ValueError('Research input must be an object')
    fields = set(value)
    if fields == {'library', 'library_name', 'version', 'topic'}:
        if not all(isinstance(item, str) and len(item) <= 180 for item in value.values()):
            raise ValueError('Invalid versioned library request')
        public_topic(value['topic'])
        return 'Context7', value
    if 'url' in fields:
        antos_web.schema(value)
        return 'Scrapling', value
    if fields in ({'paths'}, {'paths', 'run_tests'}) and isinstance(value['paths'], list) and 1 <= len(value['paths']) <= 16:
        if type(value.get('run_tests', False)) is not bool:
            raise ValueError('Set run_tests to true or false')
        return 'Graphify', {'paths': list(dict.fromkeys(relative(path) for path in value['paths'])),
                            'run_tests': value.get('run_tests', False)}
    if fields == {'report'} and value['report'] == 'public-research-impact':
        return 'Verified report', value
    if fields in ({'orca_repo'}, {'orca_repo', 'orca_worktree'}):
        from antos_orca import SAFE_NAME
        if (not isinstance(value['orca_repo'], str) or not SAFE_NAME.fullmatch(value['orca_repo'])
                or 'orca_worktree' in value and not isinstance(value['orca_worktree'], str)):
            raise ValueError('Specify explicit local Orca repository and worktree IDs')
        return 'Orca', value
    raise ValueError('Specify versioned library docs, a public page, impact paths, or the report contract')


def interpreter(name, fallback=None):
    executable = os.environ.get(name) or fallback
    if not executable or not Path(executable).is_absolute():
        raise IntegrationBlocked(name.casefold() + '_unconfigured')
    path = Path(executable).resolve(strict=True)
    if not path.is_file():
        raise IntegrationBlocked(name.casefold() + '_invalid')
    return path


def web_process(value, storage):
    executable = interpreter('ANTOS_SCRAPLING_PYTHON', sys.executable)
    script = Path(__file__).resolve().with_name('antos_web.py')
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LANG', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
               'LOCALAPPDATA', 'USERPROFILE', 'ANTOS_BROWSER_EXECUTABLE'}
    env = {key: val for key, val in os.environ.items() if key.upper() in allowed}
    with tempfile.TemporaryDirectory(prefix='antos-public-query-') as temp:
        spec = Path(temp) / 'request.json'
        spec.write_text(json.dumps(value), encoding='utf-8')
        result = subprocess.run([str(executable), '-B', '-X', 'utf8', str(script), str(spec), '--public-url',
                                 '--storage', str(storage)], capture_output=True, timeout=155, env=env)
    if result.returncode:
        last = result.stderr.decode('utf-8', errors='replace').splitlines()[-1:]
        if last:
            try:
                details = json.loads(last[0]); blocked = details.get('blocked', '')
            except (ValueError, AttributeError):
                blocked = ''
            if re.fullmatch(r'[a-z_0-9]{3,80}', blocked):
                raise IntegrationBlocked(blocked)
        raise IntegrationBlocked('scrapling_worker_failed')
    return json.loads(result.stdout)


def create_report(dependencies, required):
    if set(dependencies) != set(required):
        raise IntegrationBlocked('combined_report_missing_verified_inputs')
    records = {}
    tests = set()
    verified_tests = []
    documents = {}
    for key, result in dependencies.items():
        if result['provider'] == 'Scrapling':
            pages = result['pages']
            count = sum(len(page['items']) for page in pages)
            if count != result['item_count'] or not count:
                raise ValueError('Unverified extraction count')
            records[key] = {'pages': len(pages), 'items': count,
                            'rendering': sorted({page['rendering'] for page in pages}),
                            'example': pages[0]['items'][0]}
        elif result['provider'] == 'Graphify':
            tests.update(result['tests'])
            verified_tests.extend(result.get('executed_tests', []))
        elif result['provider'] == 'Context7' and result['version_confirmed']:
            documents[key] = {'library': result['library'], 'version': result['version_requested'],
                              'text_sha256': hashlib.sha256(result['text_untrusted'].encode('utf-8')).hexdigest()}
    if not records or not tests:
        raise IntegrationBlocked('combined_report_missing_verified_inputs')
    return {'provider': 'Verified report', 'source_tasks': sorted(dependencies), 'public_records': records,
            'affected_tests': sorted(tests), 'executed_tests': verified_tests,
            'verified_versioned_docs': len(documents), 'documentation': documents}


def execute(job, task, dependencies, state):
    provider, value = task['research_provider'], task['research']
    cache = Path(state) / 'research'
    metrics = {'integration': provider}
    try:
        if provider in {'Context7', 'Scrapling'} and not job.get('public_research_approved'):
            raise IntegrationBlocked('public_research_approval_required')
        if provider == 'Context7':
            info = docs(value['library'], value['version'], value['topic'], cache / 'context7', approved=True,
                        key=configured_key('CONTEXT7_API_KEY'), library_name=value['library_name'])
            if not info['version_confirmed'] or not info['text_untrusted'].strip():
                raise IntegrationBlocked('context7_version_unverified')
            answer = {'provider': provider} | info
        elif provider == 'Scrapling':
            cache.mkdir(parents=True, exist_ok=True)
            answer = web_process(value, cache / 'scrapling.sqlite3')
            if answer.get('provider') != provider or not answer.get('pages') or answer.get('item_count', 0) < 1:
                raise IntegrationBlocked('scrapling_worker_result_invalid')
        elif provider == 'Graphify':
            import antos_graphify
            graph = antos_graphify.inspect(job['project'], interpreter('ANTOS_GRAPHIFY_PYTHON'), value['paths'],
                                           cache=cache/'graphify')
            if graph['unindexed']:
                raise IntegrationBlocked('graphify_focus_unindexed')
            answer = {'provider': provider, 'tests': graph['tests'], 'direct': graph['direct'],
                      'indirect': graph['indirect'], 'source_sha256': graph['source_sha256'], 'cache': graph['cache']}
            if value['run_tests']:
                if not job.get('related_tests_approved'):
                    raise IntegrationBlocked('related_tests_approval_required')
                checks = antos_graphify.run_related_tests(job['project'], graph['tests'])
                if any(item['exit'] or not item['executed'] for item in checks):
                    return {'fault': 'graphify_related_tests_failed', 'metrics': metrics | {'failed_checks': checks}}
                answer['executed_tests'] = checks
        elif provider == 'Orca':
            import antos_orca
            profile = os.environ.get('ANTOS_ORCA_PROFILE')
            if not profile or not Path(profile).is_absolute():
                raise IntegrationBlocked('orca_dedicated_profile_unconfigured')
            info = antos_orca.inspect(interpreter('ANTOS_ORCA_EXE'), profile,
                                     value['orca_repo'], value.get('orca_worktree'))
            answer = {'provider': provider, 'local_state': info}
        else:
            answer = create_report(dependencies, task['depends_on'])
        return {'answer': answer, 'verified_integration': True, 'metrics': metrics}
    except IntegrationBlocked as error:
        return {'fault': error.reason, 'metrics': metrics | error.details}
