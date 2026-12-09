"""Installer-only compatibility for pre-6.3.3 profiles."""

from contextlib import ExitStack, closing
from pathlib import Path
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET


PREVIOUS = 'gigachad-codex'
PREVIOUS_MARKERS = ('<!-- gigachad-codex:begin -->', '<!-- gigachad-codex:end -->')
PREVIOUS_ROLES = {f'gigachad_{role}': f'antos_{role}' for role in ('worker', 'engineer', 'engineer_high', 'advisor')}
PREVIOUS_ENV = 'GIGACHAD_HEADROOM_PYTHON'
PREVIOUS_MEMORY = '.gigachad'
RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
STARTUP_TASK = 'ANTOS Codex Supervisor'
ARCHIVE = 'previous-runtime'


def old_root(codex_home):
    return codex_home / PREVIOUS


def metadata(package):
    if not package.exists():
        return {}, {}
    if package.resolve() != package:
        raise ValueError('Cannot migrate a linked installation')
    deployment = package / 'deployment.json'
    manifest = package / 'manifest.json'
    if any(path.resolve()!=path for path in (deployment,manifest)):
        raise ValueError('Previous ownership records cannot be linked')
    prior = json.loads(deployment.read_bytes()) if deployment.is_file() else {}
    older = json.loads(manifest.read_bytes()).get('files', []) if manifest.is_file() else []
    known = {str(Path(row['path'])):row['sha256'] for row in older
             if isinstance(row, dict) and isinstance(row.get('path'), str) and isinstance(row.get('sha256'), str)}
    return prior, known | prior.get('owned', {})


def owned_candidates(user_home, codex_home):
    skills = user_home / '.agents/skills' / PREVIOUS
    yield skills / 'SKILL.md'
    for name in PREVIOUS_ROLES:
        yield codex_home / 'agents' / f'{name}.toml'


def external_target(path, user_home, codex_home):
    return path in set(owned_candidates(user_home, codex_home)) and path.resolve() == path


def old_guidance(content, canonical):
    if content and any(mark.encode() in content for mark in PREVIOUS_MARKERS):
        if any(mark.encode() in content for mark in canonical):
            raise ValueError('Two managed guidance blocks require review')
        return PREVIOUS_MARKERS
    return canonical


def rebind_config(content, previous, destination):
    if not content:
        return content
    text = content.decode('utf-8-sig')
    parsed = tomllib.loads(text)
    configured = parsed.get('agents', {})
    expected = {}
    for name, spec in configured.items():
        canonical = PREVIOUS_ROLES.get(name,name)
        if canonical in expected:
            raise ValueError('Canonical and previous agent keys conflict in user configuration')
        if isinstance(spec,dict) and isinstance(spec.get('config_file'),str):
            value = spec['config_file']
            rebound = replace_path(value,previous,destination)
            if value.startswith((PREVIOUS + '/', PREVIOUS + '\\')):
                rebound = 'antos' + value[len(PREVIOUS):]
            spec = spec | {'config_file':rebound}
        expected[canonical] = spec
    if expected == configured:
        return content
    section = re.compile(r'^\s*\[\s*agents\.([\'\"]?)([\w-]+)\1\s*\]')
    path_line = re.compile(r'^(\s*config_file\s*=\s*)([\'"]).*')
    current = None
    output = []
    for line in text.splitlines(keepends=True):
        entry = section.match(line)
        if line.lstrip().startswith('['):
            current = entry.group(2) if entry else None
            if current in PREVIOUS_ROLES:
                line = line[:entry.start(2)] + PREVIOUS_ROLES[current] + line[entry.end(2):]
        elif current and path_line.match(line):
            match = path_line.match(line)
            canonical = PREVIOUS_ROLES.get(current,current)
            original = configured[current]
            after = expected[canonical]['config_file']
            if original.get('config_file') != after:
                comment_at = re.match(r'''^(['"])(?:\\.|(?!\1).)*\1''', line[match.end(1):])
                if comment_at is None:
                    raise ValueError('Multiline agent config path requires manual migration')
                line = match[1] + json.dumps(after,ensure_ascii=False) + line[match.end(1)+comment_at.end():]
        output.append(line)
    result = ''.join(output)
    if tomllib.loads(result) != parsed | {'agents':expected}:
        raise ValueError('Configuration contains references that require manual migration')
    return result.encode('utf-8-sig' if content.startswith(b'\xef\xbb\xbf') else 'utf-8')


def databases(package):
    state = package / 'state'
    if state.is_dir():
        return [p for p in state.rglob('*') if p.suffix.lower() in {'.sqlite', '.sqlite3', '.db'} and p.is_file()]
    return []


def copy_state(source, destination):
    if not source.is_dir():
        return
    for candidate in [source, *source.rglob('*')]:
        flags = getattr(candidate.lstat(), 'st_file_attributes', 0)
        if candidate.is_symlink() or flags & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            raise ValueError('Migration requires regular state directories and files')

    def copy_file(name, target):
        source_path, target_path = Path(name), Path(target)
        with source_path.open('rb') as f:
            signature = f.read(16)
        if signature != b'SQLite format 3\0':
            return shutil.copy2(name, target)
        uri = source_path.as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as old, closing(sqlite3.connect(target_path)) as new:
            deadline = time.monotonic() + 60

            def progress(status, remaining, total):
                if time.monotonic() > deadline:
                    raise RuntimeError('State backup timed out; stop other writers before migrating')

            old.backup(new,pages=512,progress=progress)
            if new.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('Migrated database did not pass SQLite integrity verification')
        return target

    shutil.copytree(source, destination, copy_function=copy_file,
                    ignore=lambda folder, names: [n for n in names if n.endswith(('.lock', '-wal', '-shm', '-journal'))])


def registry_values(key_path):
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path)
    except FileNotFoundError:
        return {}
    with key:
        return {name: (value, kind) for name, value, kind in
                (winreg.EnumValue(key, index) for index in range(winreg.QueryInfoKey(key)[1]))}


def legacy_target(value, previous):
    pattern = str(previous).replace('\\', '/').casefold() + '/'
    normalized = value.replace('\\', '/').casefold()
    return pattern in normalized


def windows_changes(user_home, codex_home, previous, destination):
    if os.name != 'nt' or user_home != Path.home().resolve():
        return []
    import winreg
    changes = []
    launchers = 0
    run = registry_values(RUN_KEY)
    for name, (value, kind) in run.items():
        if not isinstance(value, str):
            continue
        old_action = legacy_target(value,previous)
        if old_action or legacy_target(value,destination):
            if name != STARTUP_TASK or kind != winreg.REG_SZ or 'antos.py' not in value:
                raise ValueError('Unrecognized startup entry points at an ANTOS runtime')
            launchers += 1
        if old_action:
            changes.append({'kind':'registry','key':RUN_KEY,'name':name,'value_type':kind,
                            'before':value,'after':replace_path(value, previous, destination)})
    env = registry_values('Environment')
    if PREVIOUS_ENV in env:
        before, kind = env[PREVIOUS_ENV]
        canonical = env.get('ANTOS_HEADROOM_PYTHON')
        if canonical is not None and canonical != (before, kind):
            raise ValueError('Conflicting Headroom interpreter settings')
        if canonical is None:
            changes.append({'kind':'registry','key':'Environment','name':'ANTOS_HEADROOM_PYTHON','value_type':kind,
                            'before':None,'after':replace_path(before, previous, destination) if isinstance(before,str) else before})
        changes.append({'kind':'registry','key':'Environment','name':PREVIOUS_ENV,'value_type':kind,'before':before,'after':None})

    task = subprocess.run(['schtasks.exe','/query','/tn',STARTUP_TASK,'/xml'], capture_output=True, timeout=15)
    if not task.returncode:
        root = ET.fromstring(task.stdout)
        actions = root.findall('.//{*}Exec')
        for action in actions:
            executable = action.findtext('{*}Command', '')
            args = action.findtext('{*}Arguments', '')
            command = subprocess.list2cmdline([executable]) + ' ' + args
            old_action = legacy_target(command,previous)
            if old_action or legacy_target(command,destination):
                if len(actions) != 1 or 'antos.py' not in command or ' watch ' not in command:
                    raise ValueError('Unexpected scheduled supervisor command')
                launchers += 1
            if old_action:
                changes.append({'kind':'task','name':STARTUP_TASK,'before':command,
                                'after':replace_path(command, previous, destination)})
    if launchers > 1:
        raise ValueError('Multiple restart registrations require review before migration')
    return changes


def replace_path(value, previous, destination):
    for old, new in ((str(previous),str(destination)), (previous.as_posix(),destination.as_posix())):
        value = re.sub(re.escape(old) + r'(?=[/\\])', lambda _: new, value, flags=re.IGNORECASE)
    return value


def switch_windows(changes, reverse=False):
    if not changes:
        return
    import winreg
    applied = []
    old, new = ('after','before') if reverse else ('before','after')

    def apply(change, expected, desired):
        if change['kind'] == 'task':
            task = subprocess.run(['schtasks.exe','/query','/tn',change['name'],'/xml'], capture_output=True, check=True, timeout=15)
            action = ET.fromstring(task.stdout).find('.//{*}Exec')
            actual = subprocess.list2cmdline([action.findtext('{*}Command','')]) + ' ' + action.findtext('{*}Arguments','')
            if actual != change[expected]:
                raise ValueError('Scheduled supervisor changed during migration')
            subprocess.run(['schtasks.exe','/change','/tn',change['name'],'/tr',change[desired]],
                           capture_output=True, check=True, timeout=15)
            return
        values = registry_values(change['key'])
        value, kind = change[expected], change['value_type']
        if values.get(change['name']) != (None if value is None else (value,kind)):
            raise ValueError('Startup or integration setting changed during migration')
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, change['key'], 0, winreg.KEY_SET_VALUE) as key:
            if change[desired] is None:
                winreg.DeleteValue(key, change['name'])
            else:
                winreg.SetValueEx(key, change['name'], 0, kind, change[desired])

    try:
        for change in reversed(changes) if reverse else changes:
            apply(change, old, new)
            applied.append(change)
    except BaseException:
        for change in reversed(applied):
            apply(change, new, old)
        raise


def stage(backup, windows):
    (backup / 'migration.json').write_text(json.dumps({'windows':windows})+'\n',encoding='utf-8')


def activate(previous, destination, backup, windows):
    from antos import controller_lock
    archive, staged = backup / ARCHIVE, backup / 'staged-state'
    state = destination / 'state'
    tools, suspended = Path('tools'), Path('tools.suspended')
    if state.exists():
        raise FileExistsError('Canonical state already exists; automatic merging would risk duplicate jobs')
    if (previous/suspended).exists() or (previous/tools).resolve() != previous/tools:
        raise ValueError('Previous runtime launcher is linked or already suspended')
    root = previous
    try:
        with ExitStack() as locks:
            for db in databases(previous):
                for suffix in ('.watch.lock', '.alarm-worker.lock', '.lock'):
                    locks.enter_context(controller_lock(db, suffix))
            if (previous/tools).exists():
                (previous/tools).rename(previous/suspended)
            copy_state(previous/'state', staged)
            change_profiles(staged, profile_plan(staged, previous/'state', destination/'state'))
        previous.rename(archive)
        root = archive
        if staged.exists():
            staged.rename(state)
        switch_windows(windows)
    except BaseException:
        if state.exists():
            state.rename(staged)
        if (root/suspended).exists():
            (root/suspended).rename(root/tools)
        if root == archive:
            archive.rename(previous)
        raise


def reverse(previous, destination, backup):
    archive, state = backup / ARCHIVE, destination / 'state'
    original = backup / 'archived-state'
    if previous.exists() or original.exists() or not archive.is_dir() or archive.resolve()!=archive:
        raise ValueError('Previous runtime is not in its expected archived location')
    profiles = profile_plan(state,destination/'state',previous/'state')
    windows = json.loads((backup / 'migration.json').read_bytes())['windows']
    switch_windows(windows, reverse=True)
    moved = False
    restored_launcher = False
    profiles_changed = False
    try:
        if state.exists():
            if (archive/'state').exists():
                (archive/'state').rename(original)
            state.rename(archive/'state')
            moved = True
            change_profiles(archive/'state',profiles)
            profiles_changed = True
        if (archive/'tools.suspended').exists():
            (archive/'tools.suspended').rename(archive/'tools')
            restored_launcher = True
        archive.rename(previous)
    except BaseException:
        if restored_launcher:
            (archive/'tools').rename(archive/'tools.suspended')
        if moved:
            if profiles_changed:
                change_profiles(archive/'state',profiles,reverse=True)
            (archive/'state').rename(state)
        if original.exists():
            original.rename(archive/'state')
        switch_windows(windows)
        raise


def profile_plan(state, source, destination):
    plan = {}
    if state.resolve()!=state:
        raise ValueError('Integration profile state cannot be linked')
    for name, fields in {'headroom.json':('python',), 'llama-cpp.json':('binary','model_file')}.items():
        path = state / name
        if path.resolve()!=path:
            raise ValueError('Integration profiles cannot be linked')
        if not path.is_file():
            continue
        before = path.read_bytes()
        profile = json.loads(before)
        updated = {key:replace_path(profile[key],source,destination) for key in fields if isinstance(profile.get(key),str)}
        if any(profile[key] != value for key,value in updated.items()):
            plan[name] = before, (json.dumps(profile | updated,ensure_ascii=False,indent=2)+'\n').encode()
    return plan


def change_profiles(state, plan, *, reverse=False):
    def replace(file, contents):
        with tempfile.NamedTemporaryFile(dir=file.parent,delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(contents)
        try:
            temp_path.replace(file)
        finally:
            temp_path.unlink(missing_ok=True)

    written = {}
    try:
        for name, (before, after) in plan.items():
            expected, desired = (after,before) if reverse else (before,after)
            path = state/name
            if path.read_bytes()!=expected:
                raise RuntimeError('Integration profile changed during migration')
            replace(path,desired)
            written[path] = expected
    except BaseException:
        for path, original in written.items():
            replace(path,original)
        raise


def project_memory(project, *, reverse, dry_run):
    root = project.resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Choose a project directory')
    previous, canonical = root / PREVIOUS_MEMORY, root / '.antos'
    source, target = (canonical, previous) if reverse else (previous,canonical)
    if source.resolve() != source or target.resolve() != target:
        raise ValueError('Linked project memory needs manual review')
    if not source.exists():
        return False
    if target.exists() or not source.is_dir():
        raise FileExistsError('Project memory needs a reviewed merge; both directories are preserved')
    if not dry_run:
        source.rename(target)
    return True


def check_windows_processes(user_home, *roots):
    if os.name != 'nt' or user_home != Path.home().resolve():
        return
    process = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
                              "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%.exe'\" | "
                              'Select-Object -ExpandProperty CommandLine | ConvertTo-Json -Compress'],
                             capture_output=True, check=True, timeout=20)
    commands = json.loads(process.stdout) if process.stdout.strip() else []
    if isinstance(commands, str):
        commands = [commands]
    if any(legacy_target(command, root) and ('antos.py' in command or 'antos_alarm.py' in command)
           for command in commands if command for root in roots):
        raise RuntimeError('Stop the active ANTOS supervisor or controller before changing the installation')
