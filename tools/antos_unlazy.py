"""Run pinned upstream Unlazy against the frozen ANTOS acceptance tree."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import antos_gate as gate

COMMIT = '16671491f6679ad9378f52604d3bc2415b4120c7'
PARSER_SHA = '12758e27c415e619a93148fb71cd217d0c1b81de39fe932b2dda344fac778809'
PARSER = Path(__file__).resolve().with_name('unlazy') / 'gates.mjs'
UPSTREAM = PARSER.parent
UPSTREAM_MANIFEST = '0122ea87fb6a3f7413b1b8cfc950adb80315428b2b509a6cce3d2c1ac77a6e48'
BRIDGE = '''
import {readFileSync} from 'node:fs';
const parser=await import(process.argv[1]);
const d=parser.parseGates(readFileSync(0,'utf8'));
console.log(JSON.stringify({ids:d.gates.map(g=>g.id), errors:d.errors}));
'''


def runtime_env():
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LANG', 'COMSPEC', 'PATHEXT'}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def verified_runtime():
    node = shutil.which('node')
    data = (UPSTREAM / 'sha256.json').read_bytes()
    if not node or gate.digest(data) != UPSTREAM_MANIFEST:
        raise RuntimeError('node_or_upstream_unlazy_unavailable')
    if any(gate.digest((UPSTREAM / name).read_bytes()) != sha for name, sha in json.loads(data).items()):
        raise RuntimeError('upstream_unlazy_integrity_failure')
    return node


def render_depth(folder, scope, requirements, task_graph):
    """Keep section and leaf IDs tied to the independently mapped original clauses."""
    groups = {}
    for item in requirements:
        if item['required']:
            anchor = scope['mapping'][item['id']][0]
            groups.setdefault(anchor, []).append(item)
    ledgers = []
    plan = ['# ANTOS acceptance tree', '', '## Depth Tree', '- root']
    branch_nodes = []
    for index, (anchor, children) in enumerate(groups.items(), 1):
        branch = f'branch-{index}'
        branch_nodes.append(branch)
        plan.append(f'  - {branch} ({anchor})')
        leaf_ids = []
        for item in children:
            key = item['id']
            path = folder / f'leaf-{key}.md'
            leaf_ids.append(key)
            clause = ', '.join(scope['mapping'][key])
            plan.append(f'    - {key} ({clause})')
            title = ' '.join(item['criterion'].split())
            path.write_text(ledger(key, title, [key]), encoding='utf-8')
            ledgers.append(path)
        path = folder / f'{branch}.md'
        path.write_text(ledger(branch, 'Every child outcome has current evidence', leaf_ids), encoding='utf-8')
        ledgers.append(path)
    # The root checks every obligation independently of any single leaf or branch.
    root = folder / 'root.md'
    keys = [item['id'] for item in requirements if item['required']]
    root.write_text(ledger('root', 'Every mandatory outcome was independently accepted', keys), encoding='utf-8')
    ledgers.append(root)
    tasks = {name: {item['id'] for item in requirements if item['required'] and item.get('task') == name}
             for name in task_graph}

    def dependency_outcomes(name, seen):
        if name in seen:
            return set()
        seen.add(name)
        result = set(tasks[name])
        for parent in task_graph[name]:
            result.update(dependency_outcomes(parent, seen))
        return result

    if task_graph:
        plan.extend(['', '## Transitive execution obligations'])
    for index, name in enumerate(task_graph, 1):
        if task_graph[name]:
            prerequisites = sorted(dependency_outcomes(name, set()))
            if prerequisites:
                path = folder / f'execution-{index}.md'
                path.write_text(ledger(f'execution-{index}', 'All transitive prerequisite outcomes are current',
                                       prerequisites), encoding='utf-8')
                ledgers.append(path)
                plan.append(f'- {name}: {", ".join(prerequisites)}')
    (folder / 'PLAN.md').write_text('\n'.join(plan) + '\n', encoding='utf-8')
    return ledgers, branch_nodes


def ledger(name, title, keys):
    # Only argument tokens validated by the frozen registry reach CHECK. Never execute project-ledger text.
    if not all(key.isascii() and key.replace('-', '').replace('_', '').replace('.', '').isalnum() for key in keys):
        raise ValueError('Unsupported identifier in the Unlazy tree')
    return (f'- [ ] {name}: {title}\n  CHECK: node check-result.mjs {" ".join(keys)}\n'
            '  EXPECT: ANTOS_OUTCOMES_VERIFIED\n  EVIDENCE: pending\n')


def check_depth(db, job, result=None, *, lint=False):
    """Run the original linter or checker with an immutable ANTOS-generated contract."""
    record = gate.load(db, job)
    state = db.execute('SELECT body FROM gate_scope WHERE job=?', (job,)).fetchone()
    if record is None or state is None:
        return {'available': False, 'reason': 'frozen_depth_tree_required'}
    try:
        node = verified_runtime()
        result = result or gate.inspect(db, job)
        statuses = {item['requirement']['id']: item['status'] for item in result['items']}
        registered = db.execute('SELECT spec FROM jobs WHERE id=?', (job,)).fetchone()
        task_graph = {task['id']: task['depends_on'] for task in json.loads(registered[0])['tasks']} if registered else {}
        with tempfile.TemporaryDirectory(prefix='antos-unlazy-') as tmp:
            scratch = Path(tmp)
            folder = scratch / 'tree'
            folder.mkdir()
            ledgers, branches = render_depth(folder, json.loads(state[0]), record['body']['requirements'], task_graph)
            if lint:
                command = [node, str(UPSTREAM / 'gate-lint.mjs'), '--json', *map(str, ledgers)]
                env = runtime_env()
            else:
                (folder / 'status.json').write_text(json.dumps(statuses), encoding='utf-8')
                (folder / 'check-result.mjs').write_text(
                    'import {readFileSync} from "node:fs";\n'
                    'const states=JSON.parse(readFileSync("status.json","utf8"));\n'
                    'if (process.argv.slice(2).some(key=>states[key]!=="PASS")) process.exit(1);\n'
                    'console.log("ANTOS_OUTCOMES_VERIFIED");\n', encoding='utf-8')
                env = runtime_env() | {'UNLAZY_APPROVAL_DIR': str(scratch / 'approvals')}
                command = [node, str(UPSTREAM / 'gate-check.mjs'), '--approve', '--reverify', '--jobs', '2',
                           '--root', str(folder), '--cwd', str(folder), *map(str, ledgers)]
            outcome = subprocess.run(command, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=55)
            recorded = (folder / 'PLAN.md').read_text(encoding='utf-8')
            return {'available': outcome.returncode == 0, 'exit': outcome.returncode,
                    'source': 'upstream gate-lint' if lint else 'upstream gate-check --reverify',
                    'commit': COMMIT, 'branches': branches, 'ledgers': len(ledgers),
                    'tree': recorded, 'stdout_sha256': gate.digest(outcome.stdout),
                    'diagnostic': outcome.stderr.decode('utf-8', errors='replace')[-700:] if outcome.returncode else ''}
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return {'available': False, 'reason': type(error).__name__, 'diagnostic': str(error)[:250]}


def verify(registry):
    expected = [r['id'] for r in registry['requirements']]
    markdown = '\n'.join(f'- [ ] {r["id"]}: ' + ' '.join(r['criterion'].split()) for r in registry['requirements']) + '\n'
    path = shutil.which('node')
    base = {'provider':'Leonxlnx/unlazy','commit':COMMIT,'coverage':expected}
    try:
        if not path or gate.digest(PARSER.read_bytes()) != PARSER_SHA:
            raise RuntimeError('node_or_pinned_parser_missing')
        env = runtime_env()
        outcome = subprocess.run([path,'--input-type=module','-e',BRIDGE,PARSER.as_uri()],
                                 input=markdown.encode(),env=env,capture_output=True,timeout=20)
        if outcome.returncode:
            raise RuntimeError('upstream_parser_failed')
        parsed = json.loads(outcome.stdout)
        if parsed['errors'] or parsed['ids'] != expected:
            return base | {'available':False,'reason':'upstream_coverage_mismatch','errors':parsed['errors']}
        return base | {'available':True,'validated_count':len(expected),'adapter':'pure AST ledger parser; no command execution'}
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        return base | {'available':False,'reason':str(error) if isinstance(error,RuntimeError) else type(error).__name__}


def activate(db, job):
    record = gate.load(db,job)
    if not record:
        return {'available':False,'reason':'registry_required'}
    scope=db.execute('SELECT * FROM gate_scope WHERE job=?',(job,)).fetchone()
    node=shutil.which('node')
    try:
        actual=gate.digest(PARSER.read_bytes())
        stat=Path(node).stat() if node else None
        runtime=[node,stat.st_size,stat.st_mtime_ns] if stat else None
    except OSError:
        actual,runtime=None,None
    basis=gate.digest([record['digest'],scope['body'] if scope else None,actual,runtime,UPSTREAM_MANIFEST])
    previous = db.execute('SELECT * FROM gate_unlazy WHERE job=?',(job,)).fetchone()
    if previous and previous['basis']==basis and json.loads(previous['body']).get('available'):
        return json.loads(previous['body'])
    result = (verify(record['body']) | {'source_coverage_count':len(json.loads(scope['body'])['targets'])}
              if scope and scope['registry']==record['digest'] else {'available':False,'reason':'independent_source_mapping_required'})
    if result['available']:
        depth = check_depth(db, job, lint=True)
        result.update(depth=depth, available=depth['available'])
    with db:
        db.execute('INSERT OR REPLACE INTO gate_unlazy VALUES(?,?,?)',(job,basis,gate.encode(result)))
        gate.journal(db,job,'unlazy_active' if result['available'] else 'unlazy_degraded',result)
    return result
