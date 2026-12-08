"""Optional Graphify AST extraction for a bounded snapshot of tracked source."""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from antos_native import git

VERSION = "0.9.126"
MAX_FILES = 1200
MAX_BYTES = 32 * 1024 * 1024
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".cs",
                   ".c", ".cpp", ".h", ".hpp", ".kt", ".swift", ".rb", ".php", ".lua"}

# In addition to Graphify's AST-only flag, block Python networking and subprocesses.
_RUN = '''
import importlib.metadata as metadata, runpy, sys
def offline(event, _):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.sendto',
                 'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.exec'}:
        raise PermissionError('ANTOS Graphify runs without network or child processes')
sys.addaudithook(offline)
if metadata.version('graphifyy') != sys.argv[1]:
    raise SystemExit('Unsupported Graphify version')
sys.argv[:] = ['graphify', 'extract', sys.argv[2], '--code-only', '--no-viz', '--max-workers', '1']
runpy.run_module('graphify', run_name='__main__')
'''


def source_snapshot(root):
    top = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").stdout.strip())).resolve()
    if root != top:
        raise ValueError("Graphify requires a Git repository or worktree root")
    entries = git(root, "ls-files", "--cached", "-z").stdout.split(b"\0")
    files = {}
    used = 0
    for raw in sorted(set(entries) - {b""}):
        relative = Path(os.fsdecode(raw))
        if relative.suffix.lower() not in SOURCE_SUFFIXES or any(part.startswith(".") for part in relative.parts):
            continue
        original = root / relative
        if original == original.resolve() and original.is_relative_to(root) and original.is_file():
            with original.open("rb") as stream:
                data = stream.read(MAX_BYTES - used + 1)
            used += len(data)
            if len(files) >= MAX_FILES or used > MAX_BYTES:
                raise ValueError("Tracked source exceeds the Graphify snapshot limit")
            files[relative.as_posix()] = data
    if not files:
        raise ValueError("No eligible tracked source files")
    return files


def summarize(raw, staged, files, focus=(), *, limit=20):
    focus = tuple(dict.fromkeys(focus))
    if any(path not in files for path in focus):
        raise ValueError("Graphify focus files must be included in the tracked source snapshot")
    nodes, links = raw.get("nodes"), raw.get("links", raw.get("edges"))
    if not isinstance(nodes, list) or not isinstance(links, list):
        raise ValueError("Unsupported Graphify graph JSON")
    sources = {}
    for node in nodes:
        filename = node.get("source_file")
        if not isinstance(filename, str):
            continue
        name = Path(filename)
        if name.is_absolute():
            if not name.is_relative_to(staged):
                continue
            name = name.relative_to(staged)
        if name.as_posix() in files:
            sources[node["id"]] = name.as_posix()
    neighbors = defaultdict(set)
    cross_file = set()
    for edge in links:
        first, second = sources.get(edge["source"]), sources.get(edge["target"])
        if first and second and first != second:
            cross_file.add(tuple(sorted((first, second))))
            neighbors[first].add(second)
            neighbors[second].add(first)
    return {"source": "Graphify AST (code-only)", "version": VERSION, "files_indexed": len(files),
            "files_in_graph": len(set(sources.values())), "nodes": len(nodes), "edges": len(links),
            "cross_file_relationships": len(cross_file),
            "focus": {name: {"neighbor_count": len(neighbors[name]), "neighbors": sorted(neighbors[name])[:limit]} for name in focus}}


def extract(python, files):
    with tempfile.TemporaryDirectory(prefix="antos-graphify-") as folder:
        work = Path(folder).resolve()
        staged = work / "source"
        staged.mkdir()
        for name, data in files.items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE") if name in os.environ}
        env.update({name: str(work) for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "XDG_CACHE_HOME")})
        run = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c", _RUN, VERSION, str(staged)],
                             cwd=staged, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=180, check=False)
        graph = staged / "graphify-out/graph.json"
        if run.returncode != 0 or not graph.is_file() or graph.stat().st_size > MAX_BYTES:
            raise RuntimeError("Graphify AST extraction failed. Verify the supported package version and local setup")
        return summarize(json.loads(graph.read_bytes()), staged, files, sorted(files), limit=MAX_FILES)


def source_digest(files):
    digest = hashlib.sha256()
    for name, contents in files.items():
        digest.update(hashlib.sha256(name.encode('utf-8')).digest())
        digest.update(hashlib.sha256(contents).digest())
    return digest.hexdigest()


def impact(graph, focus):
    adjacency = graph['focus']
    direct = set(focus) & adjacency.keys()
    first = {path for name in direct for path in adjacency[name]['neighbors']} - direct
    second = {path for name in first for path in adjacency[name]['neighbors']} - direct - first
    affected = sorted(first) + sorted(second)
    tests = [name for name in affected if Path(name).stem.startswith(('test_', 'test.'))
             or Path(name).stem.endswith(('_test', '.test', '.spec')) or 'tests' in Path(name).parts]
    return {'focus': {name: {'neighbor_count': adjacency[name]['neighbor_count'],
                             'neighbors': adjacency[name]['neighbors'][:20]} for name in sorted(direct)},
            'direct': sorted(first)[:30], 'indirect': sorted(second)[:30], 'tests': tests[:15],
            'unindexed': sorted(set(focus) - direct), 'advisory': True}


def inspect(root, python, focus=(), *, cache=None, scopes=None):
    root, python = Path(root).resolve(strict=True), Path(python).resolve(strict=True)
    if not root.is_dir() or not python.is_file():
        raise ValueError('Specify a Git root and the interpreter containing Graphify')
    files = source_snapshot(root)
    key = source_digest(files)
    graph = None
    slot = None
    if cache is not None:
        cache = Path(cache).resolve()
        version_key = hashlib.sha256(f'2|{root}|{python}|{python.stat().st_mtime_ns}|{VERSION}'.encode()).hexdigest()
        slot = cache / (version_key + '.json')
        try:
            if slot.stat().st_size <= MAX_BYTES:
                saved = json.loads(slot.read_bytes())
                if saved['key'] == key and set(saved['graph']['focus']) == files.keys():
                    graph = saved['graph']
        except (OSError, ValueError, KeyError, TypeError):
            pass
    reused = graph is not None
    if not reused:
        graph = extract(python, files)
        if slot is not None:
            slot.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=slot.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps({'key': key, 'graph': graph}, ensure_ascii=False).encode())
            try:
                temporary.replace(slot)
            finally:
                temporary.unlink(missing_ok=True)
    result = {k: v for k, v in graph.items() if k != 'focus'}
    result = result | {'cache': 'hit' if reused else 'rebuilt', 'source_sha256': key} | impact(graph, focus)
    if scopes:
        result['task_impact'] = {name: impact(graph, paths) for name, paths in scopes.items()}
    return result


def scope_for_tasks(job, python, cache):
    scopes = {task['id']: {path for path in [*task['writes'], task.get('file'),
                                             *task.get('research', {}).get('paths', [])] if path}
              for task in job['tasks']}
    requested = set().union(*scopes.values())
    if not requested:
        return {'source': 'Graphify AST (code-only)', 'status': 'irrelevant'}
    graph = inspect(job['project'], python, sorted(requested), cache=cache, scopes=scopes)
    for task in job['tasks']:
        if not scopes[task['id']]:
            continue
        scoped = graph['task_impact'][task['id']]
        task['graph_context'] = {'neighbor_paths': (scoped['direct'] + scoped['indirect'])[:24],
                                 'test_paths': scoped['tests'][:12],
                                 'source_sha256': graph['source_sha256']}
    return graph


def run_related_tests(root, affected):
    root = Path(root).resolve(strict=True)
    selected = []
    for name in affected:
        file = root / name
        if (file.resolve() == file and file.is_relative_to(root) and file.is_file()
                and re.fullmatch(r'test_[A-Za-z0-9_]+\.py', file.name)):
            selected.append(file)
    if not selected:
        raise ValueError('Graphify did not select any supported Python unittest files')
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP', 'LANG', 'COMSPEC', 'PATHEXT',
               'USERPROFILE', 'USERNAME', 'USERDOMAIN', 'APPDATA', 'LOCALAPPDATA', 'SYSTEMDRIVE', 'PROGRAMDATA'}
    env = {name: value for name, value in os.environ.items() if name.upper() in allowed}
    checks = []
    for file in selected[:12]:
        report = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', str(file.parent),
                                 '-p', file.name], cwd=root, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30)
        match = re.search(rb'Ran (\d+) tests?', report.stderr)
        count = int(match[1]) if match else 0
        skipped = re.search(rb'skipped=(\d+)', report.stderr)
        check = {'file': file.relative_to(root).as_posix(), 'exit': report.returncode,
                 'executed': max(0, count - (int(skipped[1]) if skipped else 0)),
                 'output_sha256': hashlib.sha256(report.stdout + b'\n' + report.stderr).hexdigest()}
        checks.append(check)
    return checks
