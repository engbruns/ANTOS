"""Opt-in public documentation and offline HTML extraction."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request
from gateway import NoRedirect, configured_key

CONTEXT7='https://context7.com/api/v2/context'
CONTEXT7_SEARCH='https://context7.com/api/v2/libs/search'
SCRAPLING='0.5.3'
BRIDGE="""
from importlib.metadata import version
import json,sys
def offline(event,args):
    if event.startswith('socket.') or event in ('subprocess.Popen','os.system','os.posix_spawn','os.exec'):
        raise PermissionError('local HTML parsing only')
sys.addaudithook(offline)
if version('scrapling') != sys.argv[1]: raise SystemExit('unsupported Scrapling version')
from scrapling import Selector
texts=Selector(sys.stdin.read()).css(sys.argv[2]).getall()
print(json.dumps([s[:1600] for s in texts[:20]],ensure_ascii=True))
"""


class IntegrationBlocked(ValueError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def public_topic(topic):
    if not re.fullmatch(r'[A-Za-z0-9 _.-]{2,100}', topic) or re.search(r'(?i)(sk-proj|sk-or-v1|nvapi|api[_ -]?key|ctx7sk)', topic):
        raise ValueError('Use a short public API topic without source code or credentials')
    return topic


def context7_get(endpoint, params, accept, key):
    headers = {'Accept': accept}
    if key:
        if not re.fullmatch(r'ctx7sk[-_A-Za-z0-9.]{5,300}', key):
            raise IntegrationBlocked('context7_invalid_configured_key')
        headers['Authorization'] = 'Bearer ' + key
    query = Request(endpoint + '?' + urlencode(params), headers=headers)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(query, timeout=15) as response:
            raw = response.read(500_001)
            reported_version = response.headers.get('X-Context7-Version')
    except HTTPError as error:
        retry = error.headers.get('Retry-After', '')
        raise IntegrationBlocked('context7_http_' + str(error.code),
                                 authentication='bearer' if key else 'anonymous',
                                 retry_after_seconds=int(retry) if re.fullmatch(r'\d{1,8}', retry) else None) from None
    if not raw or len(raw) > 500_000:
        raise IntegrationBlocked('context7_empty_or_oversized_response')
    return raw, reported_version


def search(library_name, topic, *, approved=False, key=None):
    if not approved:
        raise ValueError('Approve the explicit public documentation query')
    if not re.fullmatch(r'[A-Za-z0-9@/_.-]{1,100}', library_name):
        raise ValueError('Use a public package name')
    data, _ = context7_get(CONTEXT7_SEARCH, {'query':public_topic(topic), 'libraryName':library_name},
                           'application/json', key)
    results = json.loads(data)['results']
    return [{'id': row['id'], 'title': str(row.get('title', ''))[:150]} for row in results[:12]
            if isinstance(row, dict) and re.fullmatch(r'/[A-Za-z0-9_.-]{1,80}/[A-Za-z0-9_.-]{1,100}', str(row.get('id')))]


def docs(library,version,topic,cache,*,approved=False,key=None,library_name=None):
    if not approved:
        raise ValueError('Approve the explicit public documentation query')
    if not re.fullmatch(r'/[a-zA-Z0-9_.-]{1,80}/[a-zA-Z0-9_.-]{1,100}',library):
        raise ValueError('Specify the public Context7 library ID /owner/project')
    if not re.fullmatch(r'v?\d+\.\d+(?:\.\d+)?(?:[-.][a-zA-Z0-9.-]{1,30})?',version):
        raise ValueError('Pin the library version')
    params={'libraryId':library,'version':version,'query':public_topic(topic)}
    identity = params | {'name': library_name, 'schema': 2, 'auth': bool(key)}
    path=Path(cache)/(hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()+'.json')
    if path.is_file() and path.stat().st_size<=500_000 and 0<=time.time()-path.stat().st_mtime<7*86400:
        return json.loads(path.read_bytes()) | {'cache':'hit'}
    cooldown = Path(cache) / ('cooldown-authenticated.json' if key else 'cooldown-anonymous.json')
    if cooldown.is_file():
        remaining = int(json.loads(cooldown.read_bytes())['retry_at'] - time.time())
        if remaining > 0:
            raise IntegrationBlocked('context7_rate_limit_wait', retry_after_seconds=remaining)
    try:
        if library_name and library not in {row['id'] for row in search(library_name, topic, approved=True, key=key)}:
            raise IntegrationBlocked('context7_requested_library_not_resolved')
        content, reported_version = context7_get(CONTEXT7, params, 'text/plain', key)
    except IntegrationBlocked as error:
        if error.reason == 'context7_http_429':
            cache_write(cooldown, {'retry_at': time.time() + (error.details.get('retry_after_seconds') or 300)})
        raise
    text = content.decode('utf-8')
    literal = re.escape(version.removeprefix('v'))
    version_matches = bool(re.search(r'(?mi)^Source: https://\S*/v?' + literal + r'(?=[/#?\s])', text))
    report={'source':'Context7 public docs','version_requested':version,'library':library,
            'version_confirmed':str(reported_version).removeprefix('v') == version.removeprefix('v') or version_matches,
            'library_resolved': bool(library_name), 'text_untrusted':text[:12_000],'cache':'miss'}
    cache_write(path, report)
    return report


def cache_write(path, report):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as file:
        temp=Path(file.name); file.write(json.dumps(report,ensure_ascii=False).encode('utf-8'))
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def public_html(file,selector,python):
    if not re.fullmatch(r'[A-Za-z0-9 _#.:>+~(),=-]{1,120}',selector):
        raise ValueError('Use a short CSS selector')
    file=Path(file).resolve(strict=True); python=Path(python).resolve(strict=True)
    if file.suffix.lower() not in {'.html','.htm'} or file.stat().st_size>1_000_000:
        raise ValueError('Use a saved public HTML document under 1 MB')
    env={k:v for k,v in os.environ.items() if k.upper() in {'SYSTEMROOT','WINDIR','TEMP','TMP','LANG'}}
    result=subprocess.run([str(python),'-I','-B','-X','utf8','-c',BRIDGE,SCRAPLING,selector],
                          input=file.read_bytes(),env=env,capture_output=True,timeout=30)
    if result.returncode:
        raise RuntimeError('Local Scrapling parser unavailable or extraction failed')
    return {'source':'local Scrapling parser','version':SCRAPLING,'html_untrusted':json.loads(result.stdout)}


def cli():
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='cmd',required=True)
    d=sub.add_parser('context7'); d.add_argument('library'); d.add_argument('version'); d.add_argument('topic'); d.add_argument('--cache',required=True,type=Path); d.add_argument('--public-query',action='store_true'); d.add_argument('--library-name')
    s=sub.add_parser('context7-search'); s.add_argument('library_name'); s.add_argument('topic'); s.add_argument('--public-query',action='store_true')
    h=sub.add_parser('scrapling'); h.add_argument('file',type=Path); h.add_argument('selector'); h.add_argument('--python',required=True,type=Path)
    sub.add_parser('doctor')
    args=p.parse_args()
    if args.cmd=='context7': out=docs(args.library,args.version,args.topic,args.cache,approved=args.public_query,key=configured_key('CONTEXT7_API_KEY'),library_name=args.library_name)
    elif args.cmd=='context7-search': out=search(args.library_name,args.topic,approved=args.public_query,key=configured_key('CONTEXT7_API_KEY'))
    elif args.cmd=='scrapling': out=public_html(args.file,args.selector,args.python)
    else: out={name:bool(shutil.which(name)) for name in ('node','ssh-keygen','git','codex')}
    print(json.dumps(out,ensure_ascii=True,indent=2))


if __name__=='__main__':
    try: cli()
    except IntegrationBlocked as error:
        print(json.dumps({'blocked': error.reason} | error.details, ensure_ascii=True), file=sys.stderr)
        sys.exit(2)
    except (ValueError,OSError,RuntimeError,subprocess.SubprocessError) as error: sys.exit(str(error))
