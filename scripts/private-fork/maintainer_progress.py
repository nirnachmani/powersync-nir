#!/usr/bin/env python3
"""Save test-backed progress for the current mixed commit, separately from the ledger."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

SHA = re.compile(r'[0-9a-f]{40}')
SLICE = re.compile(r'[a-z][a-z0-9-]{0,63}')
TEST = re.compile(r'tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py(?:::[^\r\n]+)?')
EMPTY = {'verified': [], 'next_action': ''}


def git(repo, *args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=repo, text=True, timeout=10).strip()


def identity(ledger):
    values = {'target': ledger['target'], 'checkpoint': ledger['checkpoint'], 'upstream': (ledger['next'] or {}).get('sha')}
    if not ledger['remaining'] or not all(isinstance(v, str) and SHA.fullmatch(v) for v in values.values()):
        raise ValueError('No exact pending ledger item')
    return values


def state_path(state, key):
    return state / ('-'.join(key.values()) + '.json')


def atomic_write(path, payload):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def save(path, data):
    atomic_write(path, (json.dumps(data, indent=2) + '\n').encode())


@contextmanager
def locked(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / '.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def note(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise ValueError('Expected a concise, nonempty evidence note or next action')
    return value.strip()


def read(path, key):
    data = json.loads(path.read_text())
    if data.get('schema') != 1 or data.get('key') != key:
        raise ValueError('Checkpoint identity mismatch')
    return data


def plan(state, ledger, slices, next_action):
    key = identity(ledger)
    if not 1 <= len(slices) <= 24 or len(set(slices)) != len(slices) or not all(SLICE.fullmatch(s) for s in slices):
        raise ValueError('Expected a short list of distinct stable behavior IDs')
    path = state_path(state, key)
    with locked(state):
        if path.exists():
            raise ValueError('A plan already exists for this ledger item; resume it')
        save(path, {'schema': 1, 'key': key, 'slices': slices, 'verified': {}, 'next_action': note(next_action)})


def handoff(state, ledger, next_action):
    key = identity(ledger)
    path = state_path(state, key)
    with locked(state):
        data = read(path, key)
        data['next_action'] = note(next_action)
        save(path, data)


def evidence_name(path, slice_id):
    return f'{path.stem}.{slice_id}.pytest.log'


def snapshot(state, ledger, repo):
    if not ledger['remaining']:
        return EMPTY.copy()
    key = identity(ledger)
    path = state_path(state, key)
    try:
        data = read(path, key)
    except FileNotFoundError:
        return EMPTY.copy()
    verified = []
    for slice_id in data['slices']:
        item = data['verified'].get(slice_id)
        if not item or not SLICE.fullmatch(slice_id):
            continue
        name = evidence_name(path, slice_id)
        try:
            evidence = (state / name).read_bytes()
        except FileNotFoundError:
            continue
        head = item.get('candidate_head', '')
        if (item.get('evidence') == name and hashlib.sha256(evidence).hexdigest() == item.get('sha256')
                and SHA.fullmatch(head) and subprocess.run(
                    ['git', '--no-optional-locks', 'merge-base', '--is-ancestor', head, 'HEAD'],
                    cwd=repo, capture_output=True, timeout=10).returncode == 0):
            verified.append(slice_id)
    # A stale or damaged checkpoint must not steer the next writer past unverified work.
    return {'verified': sorted(verified), 'next_action': note(data['next_action']) if len(verified) == len(data['verified']) else ''}


def verify(state, ledger, repo, python, slice_id, baseline, next_action, selectors, check_ledger=None):
    key = identity(ledger)
    path = state_path(state, key)
    baseline, next_action = note(baseline), note(next_action)
    with locked(state):
        data = read(path, key)
        if slice_id not in data['slices'] or slice_id in data['verified']:
            raise ValueError('Expected an unverified planned slice')
        head = git(repo, 'rev-parse', 'HEAD')
        if git(repo, 'status', '--porcelain', '-uno'):
            raise ValueError('Verify on a clean tracked candidate (use a registered worktree for a committed slice)')
        if not selectors or not all(TEST.fullmatch(s) and subprocess.run(
            ['git', 'ls-files', '--error-unmatch', '--', s.split('::', 1)[0]], cwd=repo,
            capture_output=True, timeout=10).returncode == 0 for s in selectors):
            raise ValueError('Expected a tracked test selector under tests/')
        with tempfile.TemporaryDirectory(dir=state) as scratch:
            xml = Path(scratch) / 'pytest.xml'
            env = {k: v for k, v in os.environ.items() if k not in {'PYTEST_ADDOPTS', 'PYTEST_CURRENT_TEST'}}
            result = subprocess.run([python, '-m', 'pytest', '-q', '--junitxml', str(xml), '--', *selectors],
                                    cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=240)
            print(result.stdout.decode(errors='replace'), end='')
            if result.returncode or not xml.is_file():
                raise ValueError('pytest did not pass; no progress recorded')
            cases = list(ET.parse(xml).iter('testcase'))
            if not cases or any(case.find(kind) is not None for case in cases for kind in ('failure', 'error', 'skipped')):
                raise ValueError('pytest did not pass every selected test; no progress recorded')
        if head != git(repo, 'rev-parse', 'HEAD') or git(repo, 'status', '--porcelain', '-uno'):
            raise ValueError('Candidate changed during verification; no progress recorded')
        if check_ledger is not None and identity(check_ledger()) != key:
            raise ValueError('Ledger moved during verification; no progress recorded')
        name = evidence_name(path, slice_id)
        atomic_write(state / name, result.stdout)
        data['verified'][slice_id] = {'candidate_head': head, 'baseline_evidence': baseline,
                                     'selectors': selectors, 'passed': len(cases), 'evidence': name,
                                     'sha256': hashlib.sha256(result.stdout).hexdigest()}
        data['next_action'] = next_action
        save(path, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path, help='Maintainer checkout with the authoritative ledger tool')
    parser.add_argument('--ledger', required=True, type=Path)
    parser.add_argument('--target', required=True)
    sub = parser.add_subparsers(dest='action', required=True)
    init = sub.add_parser('plan')
    init.add_argument('--slice', action='append', required=True)
    init.add_argument('--next', required=True)
    sub.add_parser('show')
    update = sub.add_parser('handoff')
    update.add_argument('--next', required=True)
    test = sub.add_parser('verify')
    test.add_argument('--slice', required=True)
    test.add_argument('--candidate', type=Path, help='Registered clean worktree of a commit on the candidate history')
    test.add_argument('--baseline', required=True, help='Baseline revision and observed result or equivalence evidence')
    test.add_argument('--next', required=True)
    test.add_argument('selectors', nargs='+')
    args = parser.parse_args()
    repo, state = args.repo.resolve(), args.ledger.resolve().parent / 'maintainer-progress'
    python = str(repo / '.venv/bin/python')

    def next_item():
        ledger = json.loads(subprocess.check_output([python, str(repo / 'scripts/private-fork/maintainer_ledger.py'),
                            '--repo', str(repo), 'next', '--state', str(args.ledger), '--target', args.target], timeout=12))
        if ledger['target'] != args.target:
            raise ValueError('Use the exact pinned target SHA')
        return ledger

    try:
        ledger = next_item()
        if args.action == 'plan':
            plan(state, ledger, args.slice, args.next)
        elif args.action == 'handoff':
            handoff(state, ledger, args.next)
        elif args.action == 'verify':
            candidate = (args.candidate or repo).resolve()
            if f'worktree {candidate}' not in git(repo, 'worktree', 'list', '--porcelain').splitlines():
                raise ValueError('Candidate must be a registered worktree')
            revision = git(candidate, 'rev-parse', 'HEAD')
            subprocess.run(['git', 'merge-base', '--is-ancestor', revision, 'HEAD'], cwd=repo, check=True, timeout=10)
            verify(state, ledger, candidate, python, args.slice, args.baseline, args.next, args.selectors, next_item)
        status = snapshot(state, ledger, repo)
        if args.action == 'show' and ledger['remaining']:
            key = identity(ledger)
            path = state_path(state, key)
            if path.is_file():
                saved = read(path, key)
                status['slices'] = saved['slices']
                status['evidence'] = {name: saved['verified'][name] for name in status['verified']}
        print(json.dumps(status))
    except (ValueError, OSError, subprocess.SubprocessError, ET.ParseError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
