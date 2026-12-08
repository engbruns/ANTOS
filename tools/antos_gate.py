"""Completion Gate: frozen requirements, current evidence and a separate signer."""
import argparse
import base64
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import antos_alarm

NAMESPACE = 'antos-completion-v63'
LIMIT = 16 * 1024 * 1024
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}')
SHA = re.compile(r'[a-f0-9]{64}')
METHODS = {'review', 'visual', 'metric', 'oracle', 'task'}
VERDICTS = {'PASS', 'FAIL', 'BLOCKED', 'NOT_TESTED', 'NOT_APPLICABLE'}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS gate_registry(job TEXT PRIMARY KEY, project TEXT NOT NULL,
 evidence_root TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, opened REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate_proof(job TEXT NOT NULL, criterion TEXT NOT NULL, revision TEXT NOT NULL,
 body TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(job,criterion));
CREATE TABLE IF NOT EXISTS gate_review(job TEXT PRIMARY KEY, basis TEXT NOT NULL,
 body TEXT NOT NULL, signature TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate_journal(seq INTEGER PRIMARY KEY, job TEXT NOT NULL, kind TEXT NOT NULL,
 evidence TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate_terminal(job TEXT PRIMARY KEY, basis TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate_unlazy(job TEXT PRIMARY KEY, basis TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gate_repair(job TEXT NOT NULL, task TEXT NOT NULL, after_attempt INTEGER NOT NULL,
 PRIMARY KEY(job,task));
CREATE TABLE IF NOT EXISTS gate_trust(reviewer TEXT PRIMARY KEY, public_key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gate_scope(job TEXT PRIMARY KEY, registry TEXT NOT NULL, body TEXT NOT NULL);
'''


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(data):
    return hashlib.sha256(data if isinstance(data, bytes) else encode(data).encode('utf-8')).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError('Invalid acceptance identifier')
    return value


def route_path(root, name):
    if not isinstance(name, str) or ':' in name or '\\' in name or any(c in name for c in '\r\n\0'):
        raise ValueError('Use a relative acceptance path')
    rel = PurePosixPath(name)
    if rel.is_absolute() or not rel.parts or '..' in rel.parts or rel.as_posix() != name:
        raise ValueError('Acceptance path must remain in its root')
    path = root.joinpath(*rel.parts)
    if path.resolve() != path:
        raise ValueError('Acceptance paths cannot use links')
    return path


def bounded(path, maximum=LIMIT):
    with path.open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError('Acceptance file exceeds its size limit')
    return data


def read_json(path):
    return json.loads(bounded(path, 1_000_000).decode('utf-8-sig'))


def finite(v):
    return type(v) in (int, float) and math.isfinite(v)


def validate(registry, project, task_ids=None):
    reviewer, executor = identifier(registry.get('reviewer')), identifier(registry.get('executor'))
    if reviewer.casefold() == executor.casefold():
        raise ValueError('The reviewer must be separate from the executor')
    key = registry.get('public_key', '').split()
    if len(key) != 2 or key[0] != 'ssh-ed25519' or len(base64.b64decode(key[1], validate=True)) != 51:
        raise ValueError('Pin one independent Ed25519 OpenSSH public key before execution')
    requirements = registry.get('requirements')
    if not isinstance(requirements, list) or not 1 <= len(requirements) <= 100:
        raise ValueError('Register between 1 and 100 explicit requirements')
    seen = set()
    result = []
    for raw in requirements:
        item = dict(raw)
        name = identifier(item.get('id'))
        if name.casefold() in seen:
            raise ValueError('Duplicate requirement ID')
        seen.add(name.casefold())
        for field in ('source', 'criterion'):
            val = item.get(field)
            if not isinstance(val, str) or not val.strip() or len(val) > 2000:
                raise ValueError('Source wording and a criterion are required')
        method, required = item.get('method'), item.get('required')
        if method not in METHODS or type(required) is not bool:
            raise ValueError('Choose a verification method and explicit mandatory status')
        paths = item.get('paths')
        if not isinstance(paths, list) or not 1 <= len(paths) <= 80 or len(set(paths)) != len(paths):
            raise ValueError('Pin the files in scope for every acceptance criterion')
        for path in paths:
            route_path(project, path)
        if item.get('task') is not None:
            identifier(item['task'])
            if task_ids is not None and item['task'] not in task_ids:
                raise ValueError('Requirement points to an unknown task')
        if method == 'task' and not item.get('task'):
            raise ValueError('A task criterion must link to its verified graph task')
        if method == 'visual':
            screens = item.get('screens')
            if not isinstance(screens, list) or len(screens) < 1 or len(screens) > 10 or len(set(screens)) != len(screens):
                raise ValueError('Declare all required screenshot states')
            for screen in screens:
                identifier(screen)
        if method == 'metric' and (not finite(item.get('expected')) or not finite(item.get('tolerance', 0)) or item.get('tolerance', 0) < 0):
            raise ValueError('Specify a numerical reference and tolerance')
        if method == 'oracle':
            route_path(project, item.get('oracle'))
            if not SHA.fullmatch(str(item.get('oracle_sha256'))) or 'expected' not in item or type(item.get('expected')) not in (int, float, str, bool, list, dict):
                raise ValueError('Pin oracle source SHA-256 and its expected JSON result')
            if item['oracle'] not in paths:
                item['paths']=[*paths,item['oracle']]
        result.append(item)
    if not any(r['required'] for r in result):
        raise ValueError('At least one requirement must be mandatory')
    if task_ids is not None and task_ids - {item.get('task') for item in result if item['required']}:
        raise ValueError('Every original graph task must have a mandatory criterion')
    return {'reviewer': reviewer, 'executor': executor, 'public_key': ' '.join(key), 'requirements': result}


def journal(db, job, kind, data, now=None):
    value = encode(data)
    last = db.execute('SELECT kind,evidence FROM gate_journal WHERE job=? ORDER BY seq DESC LIMIT 1', (job,)).fetchone()
    if not last or tuple(last) != (kind, value):
        db.execute('INSERT INTO gate_journal(job,kind,evidence,at) VALUES(?,?,?,?)',
                   (job, kind, value, time.time() if now is None else now))


def trusted(db, reviewer, public_key):
    row=db.execute('SELECT public_key FROM gate_trust WHERE reviewer=?',(reviewer,)).fetchone()
    return bool(row and row[0]==public_key)


def trust(db, reviewer, public_key):
    reviewer=identifier(reviewer)
    pieces=public_key.split()
    if len(pieces)!=2 or pieces[0]!='ssh-ed25519' or len(base64.b64decode(pieces[1],validate=True))!=51:
        raise ValueError('Only one independently obtained Ed25519 public key is allowed')
    prior=db.execute('SELECT public_key FROM gate_trust WHERE reviewer=?',(reviewer,)).fetchone()
    if prior and prior[0]!=' '.join(pieces):
        raise ValueError('Existing trust pin cannot be silently replaced')
    db.execute('INSERT OR IGNORE INTO gate_trust VALUES(?,?)',(reviewer,' '.join(pieces)))
    return {'reviewer':reviewer,'fingerprint':digest(' '.join(pieces))}


def source_inventory(data):
    lines=data.decode('utf-8-sig').splitlines()
    targets={}
    for line in lines:
        numbered=re.match(r'^#{1,6}\s+(\d+)\.\s+',line)
        test=re.match(r'^\|\s*(T\d+)\s*\|',line)
        if numbered:
            targets['S'+numbered[1]]=line
        elif test:
            targets[test[1]]=line
    if targets:
        return targets
    for i,line in enumerate(lines,1):
        clauses=[s for s in re.split(r'(?<=[.!?;])\s+|\s+(?:и отдельно|and separately)\s+',line.strip()) if s]
        for n,clause in enumerate(clauses,1):
            targets[f'L{i}' if n==1 else f'L{i}.{n}']=clause
    return targets


def approve_scope(db,job,source,mapping):
    row=load(db,job)
    if not row:
        raise ValueError('Freeze an acceptance registry before approving scope')
    targets=source_inventory(source)
    criteria={r['id'] for r in row['body']['requirements']}
    if not targets or not isinstance(mapping,dict) or set(mapping)!=criteria or any(
        not isinstance(ids,list) or not ids or any(not isinstance(key,str) or key not in targets for key in ids)
        for ids in mapping.values()):
        raise ValueError('Map each criterion to at least one clause in the reviewed source inventory')
    missing=sorted(set(targets)-{t for ids in mapping.values() for t in ids})
    if missing:
        raise ValueError('Uncovered source clauses: '+', '.join(missing))
    body={'source_sha256':digest(source),'targets':sorted(targets),'mapping':mapping}
    before=db.execute('SELECT body FROM gate_scope WHERE job=?',(job,)).fetchone()
    if before and before[0]!=encode(body):
        raise ValueError('Source scope is frozen; changes need a new approved registry')
    db.execute('INSERT OR IGNORE INTO gate_scope VALUES(?,?,?)',(job,row['digest'],encode(body)))
    journal(db,job,'source_scope_approved',{'source_sha256':body['source_sha256'],'targets':len(targets)})
    return body


def register(db, job, registry, project, evidence_root, task_ids=None):
    identifier(job)
    project, evidence_root = Path(project).resolve(strict=True), Path(evidence_root).resolve(strict=True)
    if not project.is_dir() or not evidence_root.is_dir():
        raise ValueError('Project and evidence roots must be existing directories')
    canonical = validate(registry, project, task_ids)
    if not trusted(db,canonical['reviewer'],canonical['public_key']):
        raise ValueError('Reviewer is not independently trusted in this controller database')
    stamp = digest([job, str(project), str(evidence_root), canonical])
    current = db.execute('SELECT digest FROM gate_registry WHERE job=?', (job,)).fetchone()
    if current:
        if current[0] != stamp:
            raise ValueError('Criteria are frozen; register a revised job after owner approval')
        return stamp
    db.execute('INSERT INTO gate_registry VALUES(?,?,?,?,?,?)',
               (job, str(project), str(evidence_root), encode(canonical), stamp, time.time()))
    journal(db, job, 'registry_frozen', {'digest': stamp, 'requirements': len(canonical['requirements'])})
    return stamp


def load(db, job):
    row = db.execute('SELECT * FROM gate_registry WHERE job=?', (job,)).fetchone()
    if not row:
        return None
    row = dict(row)
    row['body'] = json.loads(row['body'])
    return row


def revision(root, paths):
    files = {}
    for name in sorted(paths):
        path = route_path(root, name)
        files[name] = digest(bounded(path)) if path.is_file() else None
    return digest(files), files


def task_observation(db, job, requirement):
    from antos_core import dump
    row = db.execute('SELECT status,verified,answer FROM tasks WHERE job=? AND id=?', (job, requirement['task'])).fetchone()
    if not row or not row['verified'] or row['status'] != 'done':
        return None
    if 'expected' in requirement and dump(json.loads(row['answer'])) != dump(requirement['expected']):
        return None
    return digest(dict(row))


def collect(db, job, name, files, *, run_approved=False):
    row = load(db, job)
    if not row or db.execute('SELECT 1 FROM gate_terminal WHERE job=?',(job,)).fetchone():
        raise ValueError('Acceptance job is missing or already closed')
    req = next((r for r in row['body']['requirements'] if r['id'] == name), None)
    if not req:
        raise ValueError('Unknown acceptance criterion')
    root, evidence = Path(row['project']), Path(row['evidence_root'])
    rev, scope = revision(root, req['paths'])
    method = req['method']
    artifacts = {}
    for label, name_in_root in files.items():
        label = identifier(label)
        data = bounded(route_path(evidence, name_in_root))
        if not data:
            raise ValueError('An empty file does not prove a result')
        if method == 'visual' and (not data.startswith(b'\x89PNG\r\n\x1a\n') or data[12:16] != b'IHDR'
                                   or data[-8:-4] != b'IEND' or min(int.from_bytes(data[i:i+4], 'big') for i in (16,20)) < 64):
            raise ValueError('Visual evidence requires actual PNG screenshots')
        artifacts[label] = {'path': name_in_root, 'sha256': digest(data), 'size': len(data)}
    if method == 'visual' and set(artifacts) != set(req['screens']):
        raise ValueError('All declared screenshot states must be attached')
    if method == 'review' and not artifacts:
        raise ValueError('Review cannot rely on a bare statement')
    proof = {'artifacts': artifacts, 'method': method, 'status': 'PENDING', 'scope': scope}
    if method == 'task':
        proof['task_digest'] = task_observation(db, job, req)
        proof['status'] = 'PASS' if proof['task_digest'] else 'NOT_TESTED'
    if method == 'metric':
        reading = read_json(route_path(evidence, files.get('actual')))
        actual = reading.get('value') if isinstance(reading, dict) else None
        proof.update(actual=actual, expected=req['expected'], tolerance=req.get('tolerance', 0),
                     status='PASS' if finite(actual) and abs(actual-req['expected']) <= req.get('tolerance', 0) else 'FAIL')
    if method == 'oracle':
        if not run_approved:
            raise ValueError('Run only a reviewed pinned oracle with explicit --run-approved')
        script = route_path(root, req['oracle'])
        if digest(bounded(script)) != req['oracle_sha256']:
            raise ValueError('Pinned oracle changed')
        env = {k: v for k, v in os.environ.items() if k.upper() in {'SYSTEMROOT','WINDIR','TEMP','TMP','PATH','LANG'}}
        result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(script)], cwd=root, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        try:
            actual = json.loads(result.stdout) if len(result.stdout) <= 64_000 else None
            match = actual is not None and encode(actual) == encode(req['expected'])
        except (ValueError, UnicodeError):
            actual, match = None, False
        proof.update(command=['python','-I','-B',req['oracle']], stdout_sha256=digest(result.stdout),
                     stderr_sha256=digest(result.stderr), exit=result.returncode, actual=actual,
                     status='PASS' if match and result.returncode == 0 else 'FAIL')
    if revision(root, req['paths'])[0] != rev:
        raise ValueError('Scoped result changed during evidence collection; retry')
    with db:
        previous = db.execute('SELECT revision,body FROM gate_proof WHERE job=? AND criterion=?', (job, name)).fetchone()
        if previous is None or tuple(previous) != (rev, encode(proof)):
            db.execute('INSERT OR REPLACE INTO gate_proof VALUES(?,?,?,?,?)', (job, name, rev, encode(proof), time.time()))
            journal(db, job, 'proof_recorded', {'criterion': name, 'status': proof['status'], 'revision': rev})
    return proof


def snapshot(db, job):
    row = load(db, job)
    if row is None:
        raise ValueError('No frozen acceptance registry')
    root, evidence = Path(row['project']), Path(row['evidence_root'])
    items = []
    for req in row['body']['requirements']:
        name = req['id']
        rev, files = revision(root, req['paths'])
        stored = db.execute('SELECT * FROM gate_proof WHERE job=? AND criterion=?', (job, name)).fetchone()
        proof = json.loads(stored['body']) if stored else None
        all_files_exist = all(value is not None for value in files.values())
        current = bool(proof and all_files_exist and rev == stored['revision'])
        if current and req['method']=='oracle':
            current = files.get(req['oracle']) == req['oracle_sha256']
        if current:
            for artifact in proof['artifacts'].values():
                try:
                    current &= digest(bounded(route_path(evidence, artifact['path']))) == artifact['sha256']
                except (OSError, ValueError):
                    current = False
        if current and req['method']=='task':
            current = proof['task_digest'] == task_observation(db, job, req)
        items.append({'requirement':req, 'version':rev, 'files':files, 'proof':proof if current else None,
                      'tested_at':stored['at'] if current else None,
                      'check':'current' if current else 'stale' if proof else 'absent'})
    scope=db.execute('SELECT body FROM gate_scope WHERE job=?',(job,)).fetchone()
    basis = digest([row['digest'], scope[0] if scope else None, items])
    return {'job':job, 'registry':row['digest'], 'basis':basis, 'reviewer':row['body']['reviewer'], 'items':items}


def review_template(db, job):
    snap = snapshot(db, job)
    return {k: snap[k] for k in ('job','registry','basis','reviewer')} | {'verdicts':{}}


def verify_signature(key, reviewer, raw, signature):
    exe = shutil.which('ssh-keygen')
    if not exe:
        raise RuntimeError('OpenSSH ssh-keygen is required for independent acceptance')
    if not signature.startswith(b'-----BEGIN SSH SIGNATURE-----'):
        raise ValueError('Use an OpenSSH detached signature')
    with tempfile.TemporaryDirectory(prefix='antos-review-') as tmp:
        allowed, sig = Path(tmp)/'allowed', Path(tmp)/'review.sig'
        allowed.write_text(f'{reviewer} {key}\n', encoding='ascii')
        sig.write_bytes(signature)
        ret = subprocess.run([exe,'-Y','verify','-f',str(allowed),'-I',reviewer,'-n',NAMESPACE,'-s',str(sig)],
                             input=raw,capture_output=True,timeout=15)
    if ret.returncode:
        raise ValueError('Untrusted or invalid independent signature')


def import_review(db, job, raw, signature):
    body = json.loads(raw.decode('utf-8-sig'))
    registry = load(db, job)
    snap = snapshot(db, job)
    if any(body.get(k) != snap[k] for k in ('job','registry','basis','reviewer')):
        raise ValueError('Review refers to a different job, registry, reviewer or result evidence')
    if not trusted(db,snap['reviewer'],registry['body']['public_key']):
        raise ValueError('Reviewer authorization is absent')
    verify_signature(registry['body']['public_key'], snap['reviewer'], raw, signature)
    options = body.get('verdicts')
    if not isinstance(options, dict) or set(options) != {x['requirement']['id'] for x in snap['items']}:
        raise ValueError('Independent review must address the entire registry')
    for item in snap['items']:
        req, proof = item['requirement'], item['proof']
        decision = options[req['id']]
        if not isinstance(decision, dict) or decision.get('status') not in VERDICTS or not isinstance(decision.get('finding'), str) or not decision['finding'].strip():
            raise ValueError('Provide an independent finding for every verdict')
        if req['required'] and decision['status']=='NOT_APPLICABLE':
            raise ValueError('Mandatory criteria cannot be excluded')
        if decision['status']=='PASS':
            if not proof or proof['status'] not in {'PASS','PENDING'}:
                raise ValueError('PASS without admissible current evidence is forbidden')
            references = decision.get('artifacts', [])
            if set(references) != {a['sha256'] for a in proof['artifacts'].values()}:
                raise ValueError('Cite the current evidence hashes in the signed PASS')
            if req['method']=='visual' and (not isinstance(decision.get('visual_analysis'),str) or len(decision['visual_analysis'].strip())<24):
                raise ValueError('Visual PASS needs actual image analysis')
    with db:
        if snapshot(db, job)['basis'] != snap['basis']:
            raise ValueError('Evidence changed while verifying the signature')
        previous = db.execute('SELECT signature FROM gate_review WHERE job=?',(job,)).fetchone()
        presentation = base64.b64encode(signature).decode('ascii')
        if not previous or previous[0] != presentation:
            db.execute('INSERT OR REPLACE INTO gate_review VALUES(?,?,?,?,?)',
                       (job,snap['basis'],base64.b64encode(raw).decode('ascii'),presentation,time.time()))
            journal(db,job,'review_imported',{'basis':snap['basis'],'reviewer':snap['reviewer'],
                'verdicts':{k:v['status'] for k,v in options.items()}})
    return inspect(db,job)


def inspect(db, job):
    if not load(db, job):
        return None
    snap = snapshot(db, job)
    signed = db.execute('SELECT * FROM gate_review WHERE job=?', (job,)).fetchone()
    payload = json.loads(base64.b64decode(signed['body']).decode('utf-8-sig')) if signed else {}
    fresh = bool(signed and signed['basis']==snap['basis'] and all(payload.get(k)==snap[k] for k in ('job','registry','basis','reviewer')))
    verdicts = payload['verdicts'] if fresh else {}
    for item in snap['items']:
        req, proof = item['requirement'], item['proof']
        reviewed = verdicts.get(req['id'], {})
        if reviewed:
            status = reviewed['status']
        elif item['check']=='stale' or req['method']=='visual' and proof is None:
            status = 'NOT_TESTED'
        else:
            status = 'FAIL' if proof and proof['status']=='FAIL' else 'PENDING'
        item.update(status=status, finding=reviewed.get('finding'), verified_by=snap['reviewer'] if reviewed else None,
                    reviewed_at=signed['at'] if reviewed else None)
    mandatory = [x['status'] for x in snap['items'] if x['requirement']['required']]
    verdict = ('PASS' if fresh and all(s=='PASS' for s in mandatory) else 'BLOCKED' if 'BLOCKED' in mandatory
               else 'FAIL' if 'FAIL' in mandatory else 'NOT_TESTED' if 'NOT_TESTED' in mandatory else 'PENDING')
    return snap | {'result':verdict,'review':'current' if fresh else 'stale' if signed else 'missing'}


def complete_in_transaction(db, job, now, *, require_unlazy=True):
    result = inspect(db, job)
    unlazy = db.execute('SELECT body FROM gate_unlazy WHERE job=?', (job,)).fetchone()
    if require_unlazy and (not unlazy or not json.loads(unlazy[0]).get('available')):
        journal(db,job,'completion_refused',{'result':'unlazy_degraded'},now)
        return 'BLOCKED'
    verdict = result['result'] if result else 'PENDING'
    if verdict != 'PASS':
        journal(db,job,'completion_refused',{'result':verdict},now)
        return verdict
    if require_unlazy:
        import antos_unlazy
        depth = antos_unlazy.check_depth(db, job, result)
        journal(db, job, 'unlazy_depth_checked', depth, now)
        if not depth['available']:
            return 'FAIL' if depth.get('exit') == 1 else 'BLOCKED'
    signed = db.execute('SELECT body,signature FROM gate_review WHERE job=?',(job,)).fetchone()
    pinned = load(db,job)['body']
    if not trusted(db,pinned['reviewer'],pinned['public_key']):
        raise ValueError('Reviewer authorization is absent at completion')
    verify_signature(pinned['public_key'],pinned['reviewer'],base64.b64decode(signed['body']),base64.b64decode(signed['signature']))
    db.execute('INSERT OR IGNORE INTO gate_terminal VALUES(?,?,?)', (job,result['basis'],now))
    journal(db,job,'completed',{'basis':result['basis']},now)
    antos_alarm.close_in_transaction(db,job,now,'completion_gate_passed')
    return verdict


def retry_failed_task(db, job, name):
    row=load(db,job)
    signed=db.execute('SELECT body FROM gate_review WHERE job=?',(job,)).fetchone()
    state=db.execute('SELECT status FROM jobs WHERE id=?',(job,)).fetchone()
    if not row or not signed or not state or state['status']!='needs_repair':
        raise ValueError('Retry applies only to controller work returned by independent review')
    req=next((r for r in row['body']['requirements'] if r['id']==name),None)
    previous=db.execute('SELECT revision FROM gate_proof WHERE job=? AND criterion=?',(job,name)).fetchone()
    verdicts=json.loads(base64.b64decode(signed['body']).decode('utf-8-sig'))['verdicts']
    if not req or not req.get('task') or verdicts.get(name,{}).get('status')!='FAIL' or not previous:
        raise ValueError('Retry requires evidence and a specific failed requirement linked to a task')
    current=revision(Path(row['project']),req['paths'])[0]
    if current==previous[0]:
        raise ValueError('Diagnose or change the affected component before replaying work')
    ordered=json.loads(db.execute('SELECT spec FROM jobs WHERE id=?',(job,)).fetchone()[0])['tasks']
    affected={req['task']}
    while True:
        added={t['id'] for t in ordered if affected.intersection(t['depends_on'])}-affected
        if not added:
            break
        affected |= added
    with db:
        for task in sorted(affected):
            after=db.execute('SELECT COALESCE(MAX(id),0) FROM attempts WHERE job=? AND task=?',(job,task)).fetchone()[0]
            db.execute('INSERT OR REPLACE INTO gate_repair VALUES(?,?,?)',(job,task,after))
            db.execute("UPDATE tasks SET status='pending',answer=NULL,verified=NULL WHERE job=? AND id=?",(job,task))
        db.execute("UPDATE jobs SET status='queued',reason=NULL,next_check=NULL WHERE id=?",(job,))
        journal(db,job,'repair_queued',{'requirement':name,'tasks':sorted(affected),'revision':current})
    return {'job':job,'queued':sorted(affected)}


def cli():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    parser.add_argument('command',choices=('register','show','proof','request','template','review','finish','export','unlazy','depth','retry','trust','scope'))
    parser.add_argument('job')
    parser.add_argument('--file',type=Path)
    parser.add_argument('--signature',type=Path)
    parser.add_argument('--project',type=Path)
    parser.add_argument('--evidence-root',type=Path)
    parser.add_argument('--requirement')
    parser.add_argument('--artifact',action='append',nargs=2,default=[])
    parser.add_argument('--run-approved',action='store_true')
    parser.add_argument('--owner-approved',action='store_true')
    parser.add_argument('--source',type=Path)
    args=parser.parse_args()
    import antos_core as core
    with core.database(args.db) as db:
        if args.command=='trust':
            if not args.owner_approved:
                raise ValueError('Pin the key only in the trusted controller, with explicit owner authorization')
            with db:
                out=trust(db,args.job,' '.join(bounded(args.file,2000).decode('ascii').split()[:2]))
        elif args.command=='scope':
            if not args.owner_approved:
                raise ValueError('Source scope must be checked and explicitly approved')
            with db:
                out=approve_scope(db,args.job,bounded(args.source,1_000_000),read_json(args.file))
        elif args.command=='register':
            if db.execute('SELECT 1 FROM jobs WHERE id=?',(args.job,)).fetchone():
                raise ValueError('Controller criteria must be supplied at submit, not retrofitted to a running job')
            with db:
                out={'registry':register(db,args.job,read_json(args.file),args.project,args.evidence_root)}
        elif args.command=='proof':
            out=collect(db,args.job,args.requirement,dict(args.artifact),run_approved=args.run_approved)
        elif args.command=='review':
            out=import_review(db,args.job,bounded(args.file,1_000_000),bounded(args.signature,10_000))
        elif args.command=='request':
            out=snapshot(db,args.job)
        elif args.command=='unlazy':
            from antos_unlazy import activate
            out=activate(db,args.job)
        elif args.command=='depth':
            from antos_unlazy import check_depth
            out=check_depth(db,args.job)
        elif args.command=='retry':
            from antos import controller_lock
            with controller_lock(args.db):
                out=retry_failed_task(db,args.job,args.requirement)
        elif args.command=='template':
            out=review_template(db,args.job)
        elif args.command=='finish':
            row=db.execute('SELECT 1 FROM jobs WHERE id=?',(args.job,)).fetchone()
            if row:
                from antos import controller_lock, status
                with controller_lock(args.db):
                    status(db,args.job,'completed')
                out=core.describe(db,args.job)
            else:
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    out={'result':complete_in_transaction(db,args.job,time.time())}
        else:
            out=inspect(db,args.job)
            if args.command=='export':
                out={'gate':out,'events':[dict(r) for r in db.execute('SELECT kind,evidence,at FROM gate_journal WHERE job=? ORDER BY seq',(args.job,))]}
    print(json.dumps(out,indent=2,ensure_ascii=True))


if __name__=='__main__':
    try:
        cli()
    except (ValueError, OSError, RuntimeError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
