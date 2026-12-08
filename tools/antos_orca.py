"""Call Orca's documented local CLI without handing it routing or model selection."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}')


def request(executable, profile, args, *, timeout=35):
    executable = Path(executable).resolve(strict=True)
    profile = Path(profile).resolve(strict=True)
    if not executable.is_file() or not profile.is_dir():
        raise ValueError('Configure the upstream executable and its dedicated local profile')
    # A remote environment, pairing code, provider credential or Codex home is not inherited.
    allowed = {'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'COMSPEC', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'LANG'}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update({key: str(profile) for key in ('ORCA_USER_DATA_PATH', 'HOME', 'USERPROFILE', 'APPDATA',
                                              'LOCALAPPDATA', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME')})
    completed = subprocess.run([str(executable), *args, '--json'], env=env, cwd=profile, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=timeout)
    if len(completed.stdout) > 500_000:
        raise ValueError('Orca returned an oversized response')
    data = json.loads(completed.stdout)
    if completed.returncode or not isinstance(data, dict) or not data.get('ok', True) or 'error' in data:
        error = data.get('error') if isinstance(data, dict) else None
        code = error.get('code') if isinstance(error, dict) else None
        suffix = f' ({code})' if isinstance(code, str) and SAFE_NAME.fullmatch(code) else ''
        raise ValueError('Orca did not confirm the command in the selected local profile' + suffix)
    return data.get('result', data)


def inspect(executable, profile, repo_id=None, worktree_id=None):
    status = request(executable, profile, ['status'])
    if not is_live(status):
        raise ValueError('The selected local Orca runtime is offline')
    answer = {'source': 'Orca official CLI', 'status': status}
    if repo_id is not None:
        if not SAFE_NAME.fullmatch(repo_id):
            raise ValueError('Choose the exact registered Orca repository ID')
        answer['worktrees'] = request(executable, profile, ['worktree', 'list', '--repo', 'id:' + repo_id, '--limit', '40'])
    if worktree_id is not None:
        if '::' not in worktree_id or len(worktree_id) > 700 or any(ord(c) < 32 for c in worktree_id):
            raise ValueError('Choose the full Orca worktree instance ID')
        answer['sessions'] = request(executable, profile, ['agent', 'list', '--worktree', 'id:' + worktree_id])
    return answer


def is_live(status):
    if not isinstance(status, dict):
        return False
    runtime = status.get('runtime', {})
    return isinstance(runtime, dict) and runtime.get('reachable') is True


def create_worktree(executable, profile, repo_id, name, *, approved=False):
    if not approved or not SAFE_NAME.fullmatch(repo_id) or not SAFE_NAME.fullmatch(name):
        raise ValueError('Approve one named Orca worktree in an explicitly registered local repository')
    request(executable, profile, ['repo', 'show', '--repo', 'id:' + repo_id])
    # No repo setup, hook execution, agent launch, or remote environment flags.
    return request(executable, profile, ['worktree', 'create', '--repo', 'id:' + repo_id, '--name', name,
                                         '--no-parent', '--setup', 'skip'], timeout=70)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca', required=True, type=Path)
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--repo-id')
    parser.add_argument('--worktree-id')
    parser.add_argument('--create')
    parser.add_argument('--approve-worktree', action='store_true')
    args = parser.parse_args()
    if args.create:
        if not args.repo_id:
            parser.error('--create requires an explicit repository ID')
        result = create_worktree(args.orca, args.profile, args.repo_id, args.create, approved=args.approve_worktree)
    else:
        result = inspect(args.orca, args.profile, args.repo_id, args.worktree_id)
    print(json.dumps(result, indent=2, ensure_ascii=True))


if __name__ == '__main__':
    try:
        cli()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
