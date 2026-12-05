#!/usr/bin/env python3
"""Supervise one explicitly configured PowerSync catch-up without running an agent locally."""
import argparse
import base64
from collections import deque
from datetime import datetime
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import time
from zoneinfo import ZoneInfo

HOME = Path.home()
PROFILE = 'powersync-maintainer'
PROFILE_HOME = HOME / '.hermes/profiles' / PROFILE
APPROVED = 'nirnachmani/powersync-nir'
RETRY_LIMIT = 2


def retry_budget(names, stem, verified_count):
    """Historical admission is a high-water mark; disappearing evidence is not progress."""
    runs = [re.fullmatch(re.escape(stem) + r'v2-([0-9]+)-([12])', n) for n in names]
    admitted = [(int(match[1]), int(match[2])) for match in runs if match]
    admitted += [(0, seq) for seq in (1, 2) if f'{stem}{seq}' in names]
    bucket = max([verified_count, *(level for level, _ in admitted)])
    return bucket, max([0, *(seq for level, seq in admitted if level == bucket)]), stem + 'v2-restart' in names


def decide(data, version):
    if data['busy']:
        return 'wait'
    if data.get('unverified_detach'):
        return 'unverified_detach'
    r, ledger = data['report'], data['ledger']
    n = ledger['remaining']
    current = (r.get('target') == ledger['target'] and r.get('checkpoint') == ledger['checkpoint']
               and r.get('candidate_head') == data['head'] and r.get('remaining') == n)
    supervision = data.get('supervision')
    if current_supervised_blocker(supervision, ledger, data['head']):
        return 'blocked'
    if supervision and supervision.get('fenced'):
        return 'supervisor_unavailable'
    if supervision is None and current and r.get('status') == 'blocked' and r.get('blocker_kind') in {'user_decision', 'external_failure'} and r.get('interruption_reason'):
        return 'blocked'  # reports from historical single-session executions
    if current and not data.get('dirty') and n == 0 and r.get('status') == 'complete':
        if r.get('completion') == 'no_release_required' and r.get('published') is False and not data['substantive']:
            return 'complete'
        if (r.get('completion') == 'published' and r.get('published') is True and r.get('final_gates') == 'passed'
                and re.fullmatch(re.escape(version) + r'-nir\.[0-9]+', r.get('release_tag') or '')):
            return 'verify_release'
    return 'stalled' if data['attempts'] >= RETRY_LIMIT else 'retry'


def current_supervised_blocker(supervision, ledger, head):
    if not supervision or not supervision.get('active_cycle_id'):
        return False
    status = supervision.get('status')
    if status == 'needs_decision':
        request = supervision.get('request') or {}
        return (request.get('cycle_id'), request.get('checkpoint'), request.get('head')) == (
            supervision['active_cycle_id'], ledger['checkpoint'], head)
    if status == 'operational_blocker':
        evidence = supervision.get('evidence') or {}
        return (evidence.get('target'), evidence.get('checkpoint'), evidence.get('candidate_head')) == (
            ledger['target'], ledger['checkpoint'], head)
    return False


def admission_name(data, stem, mode):
    if data['busy'] or not data['run']['finished_at']:
        return None
    if mode == 'restart':
        return None if data['restart_used'] else stem + 'v2-restart'
    if data['attempts'] < RETRY_LIMIT:
        return f"{stem}v2-{data['progress_bucket']}-{data['attempts'] + 1}"
    return None


def git(repo, *args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=repo, timeout=10).decode().strip()


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def jobs(profile):
    return {j['id']: j for j in json.loads((profile / 'cron/jobs.json').read_text())['jobs']}


def snapshot(cfg, repo, profile):
    from maintainer_progress import snapshot as progress_snapshot

    js = jobs(profile)
    initial, recurring, prefix = (cfg[k] for k in ('initial_job', 'recurring_job', 'job_prefix'))
    if js[recurring]['enabled'] or js[recurring]['state'] != 'paused':
        raise RuntimeError('Permanent schedule is not paused')
    catchup = {i for i, j in js.items() if i == initial or j['name'].startswith(prefix)}
    with sqlite3.connect((profile / 'cron/executions.db').as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        active = db.execute('SELECT 1 FROM executions WHERE finished_at IS NULL OR handoff_pending=1 LIMIT 1').fetchone()
        placeholders = ','.join('?' for _ in catchup)
        row = db.execute(f'SELECT id, job_id, status, started_at, finished_at, progress_at FROM executions WHERE job_id IN ({placeholders}) ORDER BY claimed_at DESC LIMIT 1', tuple(catchup)).fetchone()
    if row is None:
        raise RuntimeError('No verified catch-up execution history')
    run = dict(row)
    busy = bool(active or any(j['enabled'] or j.get('fire_claim') or j.get('run_state') or j.get('extra_prompt') for j in js.values()))
    state = profile / 'state/maintainer_ledger.json'
    ledger = json.loads(subprocess.check_output([str(repo / '.venv/bin/python'), 'scripts/private-fork/maintainer_ledger.py',
                       '--repo', str(repo), 'next', '--state', str(state), '--target', cfg['target']], cwd=repo, timeout=12))
    if ledger['target'] != cfg['target'] or not re.fullmatch(r'[0-9a-f]{40}', ledger['checkpoint']):
        raise RuntimeError('Unexpected ledger target or checkpoint')
    head = git(repo, 'rev-parse', 'HEAD')
    progress = progress_snapshot(profile / 'state/maintainer-progress', ledger, repo)
    stem = prefix + ledger['checkpoint'] + '-'
    names = [j['name'] for j in js.values()]
    bucket, attempts, _ = retry_budget(names, stem, len(progress['verified']))
    restart_used = any(n.startswith(prefix) and n.endswith('-v2-restart') for n in names)
    report_path = profile / 'reports/latest.json'
    report = {}
    if run['started_at'] and report_path.is_file() and report_path.stat().st_mtime >= datetime.fromisoformat(run['started_at']).timestamp():
        try:
            report = json.loads(report_path.read_text())
        except json.JSONDecodeError:
            pass
    fields = ('status', 'target', 'checkpoint', 'candidate_head', 'remaining', 'completion', 'published', 'final_gates', 'release_tag', 'blocker_kind')
    brief = {k: report[k] for k in fields if k in report}
    brief['interruption_reason'] = bool(str(report.get('interruption_reason') or '').strip())
    supervision = None
    supervisor_path = report_path.with_name('maintainer-supervision.json')
    if supervisor_path.is_file():
        record = json.loads(supervisor_path.read_text())
        cycle = record.get('cycle', {})
        if (cycle.get('repo'), cycle.get('target'), cycle.get('start')) == (str(repo), cfg['target'], cfg['start_checkpoint']):
            pin_path = state.with_suffix('.active-cycle.json')
            pin = json.loads(pin_path.read_text()) if pin_path.is_file() else {}
            cycle_id = cycle.get('id') if cycle.get('id') == pin.get('supervision_id') else None
            evidence = record.get('evidence') or {}
            supervision = {'status': record.get('status'), 'active_cycle_id': cycle_id,
                           'evidence': {k: evidence.get(k) for k in ('target', 'checkpoint', 'candidate_head')},
                           'fenced': bool(cycle_id and record.get('unconfirmed_supervisor_turn')),
                           'request': record.get('request'), 'operational': record.get('operational')}
    substantive = True
    if ledger['remaining'] == 0:
        entries = json.loads(state.read_text())['entries']
        start_index = next(i for i, e in enumerate(entries) if e['upstream']['sha'] == cfg['start_checkpoint'])
        substantive = any(e['outcome'] in {'amended', 'ported'} for e in entries[start_index + 1:])
    branch = git(repo, 'branch', '--show-current')
    status = git(repo, 'status', '--porcelain')
    dirty = bool(status)
    diff = digest(subprocess.check_output(['git', '--no-optional-locks', 'diff', '--binary', 'HEAD'], cwd=repo, timeout=10)) if dirty and not busy else ''
    return dict(run=run, busy=busy, ledger=ledger, head=head, branch=branch, dirty=dirty, diff=diff, attempts=attempts,
                progress_bucket=bucket, restart_used=restart_used, progress=progress, substantive=substantive, report=brief,
                supervision=supervision, unverified_detach=(profile / 'state/maintainer-completion.in-flight.json').exists()), js, stem


def signature(data):
    return digest(json.dumps(data, sort_keys=True).encode())


def remote_main(cfg, mode, expected):
    profile, repo = PROFILE_HOME, HOME / 'PowerSync'
    for key, path in [('progress_sha256', profile / 'scripts/maintainer_progress.py'),
                      ('completion_sha256', profile / 'scripts/maintainer_completion.py'),
                      ('supervisor_sha256', profile / 'scripts/maintainer_supervisor.py'),
                      ('skill_sha256', profile / 'skills/powersync-private-updates/SKILL.md'),
                      ('monitor_sha256', Path(__file__))]:
        if digest(path.read_bytes()) != cfg[key]:
            raise RuntimeError(f'Installed policy mismatch: {key}')
    if mode == 'inspect':
        return snapshot(cfg, repo, profile)[0]
    with (profile / 'state' / (cfg['name'] + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data, js, stem = snapshot(cfg, repo, profile)
        action = decide(data, cfg['version'])
        allowed = {'restart': {'retry', 'stalled'}, 'queue': {'retry'}, 'reconcile-release': {'verify_release'}}
        name = admission_name(data, stem, mode) if action in allowed[mode] else None
        if signature(data) != expected or not name:
            return {'queued': False, 'reason': 'state changed or admission no longer allowed'}
        if data['branch'] not in cfg['branches'] or git(repo, 'merge-base', cfg['candidate_anchor'], data['head']) != cfg['candidate_anchor']:
            raise RuntimeError('Unrecognized candidate; refusing successor admission')
        if git(repo, 'remote', 'get-url', '--push', 'origin') not in {f'https://github.com/{APPROVED}.git', f'https://github.com/{APPROVED}', f'git@github.com:{APPROVED}.git'}:
            raise RuntimeError('Unapproved push destination')
        if time.time() - (profile / 'cron/ticker_heartbeat').stat().st_mtime > 180:
            raise RuntimeError('Maintainer scheduler heartbeat is stale')
        template = js[cfg['initial_job']]
        if (cfg['target'] not in template['prompt'] or 'Mixed-commit progress:' not in template['prompt']
                or template['skills'] != ['powersync-private-updates'] or template['workdir'] != str(repo)):
            raise RuntimeError('Unexpected catch-up template')
        if any(j['name'] == name for j in js.values()):
            raise RuntimeError('Duplicate successor')
        prompt = template['prompt'] + (
            '\n\nRESUME THE SAVED CANDIDATE. Preserve the branch, commits and dirty work; do not reset or rebuild. '
            f'The approved maintainer-policy commit is {cfg["policy_commit"]}; retain it when reconciling published heads, '
            'without overwriting the candidate. Read pinned ledger next and the installed maintainer_progress.py show '
            'output first. Execute its exact next action for the current item, validating it against the reviewed source '
            'and reuse the verified slices. If the ledger is exhausted, resume finalization, not slice review. '
            'If publication already happened, verify it and finish reporting without duplicate publication or accepted email.'
        )
        from maintainer_completion import configure
        launcher = configure(profile, f'maintainer-catchup-{name.removeprefix(cfg["job_prefix"])}', {
            'repo': str(repo), 'ledger': str(profile / 'state/maintainer_ledger.json'),
            'report': str(profile / 'reports/latest.json'), 'prompt': prompt, 'target': cfg['target'],
            'version': cfg['version'], 'start_checkpoint': cfg['start_checkpoint'],
            'model_provider': template.get('provider'),

            **{field: template.get(field) for field in ('model', 'reasoning_effort', 'enabled_toolsets')},
        })
        cmd = [str(HOME / '.local/bin/hermes'), '--profile', PROFILE, 'cron', 'create', 'every 1m', prompt,
               '--name', name, '--repeat', '1', '--catch-up', 'on', '--workdir', str(repo), '--skill',
               'powersync-private-updates', '--no-agent', '--script', launcher,
               '--deliver', 'local', '--failure-deliver', 'local']
        for field, flag in [('model', '--model'), ('provider', '--provider'), ('reasoning_effort', '--reasoning-effort')]:
            if template.get(field):
                cmd.extend([flag, template[field]])
        result = subprocess.run(cmd, capture_output=True, timeout=12)
        created = [j for j in jobs(profile).values() if j['name'] == name]
        if (len(created) != 1 or created[0]['prompt'] != prompt or created[0]['repeat']['times'] != 1
                or not created[0]['no_agent'] or created[0]['script'] != launcher
                or created[0]['workdir'] != str(repo) or created[0]['deliver'] != 'local'
                or created[0]['failure_deliver'] != 'local' or not (created[0]['enabled'] or created[0].get('last_run_at'))):
            raise RuntimeError(f'Successor queue write not verified (CLI exit {result.returncode}); inspect before retrying')
        return {'queued': True, 'job_id': created[0]['id'], 'next_run_at': created[0]['next_run_at']}


def remote(cfg, mode, expected=''):
    payload = {k: v for k, v in cfg.items() if k not in {'ssh_host', 'monitor_job'}}
    cmd = shlex.join(['--remote', mode, json.dumps(payload), expected])
    return json.loads(subprocess.check_output(
        ['/usr/bin/ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'ServerAliveInterval=5',
         '-o', 'ServerAliveCountMax=2', '--', cfg['ssh_host'],
         'python3 "$HOME/.hermes/profiles/powersync-maintainer/scripts/maintainer_catchup_monitor.py" ' + cmd], timeout=45))


def latest_matches(tag, head):
    release = json.loads(subprocess.check_output(['gh', 'api', f'repos/{APPROVED}/releases/latest'], timeout=10))
    if release['tag_name'] != tag or release['draft'] or release['prerelease']:
        return False
    ref = f'refs/tags/{tag}'
    branches = ('refs/heads/main', 'refs/heads/feature/shared-logical-evs')
    lines = subprocess.check_output(['git', 'ls-remote', f'https://github.com/{APPROVED}.git', ref, ref + '^{}', *branches], text=True, timeout=10)
    refs = {name: sha for sha, name in (line.split() for line in lines.splitlines())}
    if refs.get(ref + '^{}', refs.get(ref)) != head or any(refs.get(branch) != head for branch in branches):
        return False
    path = f'repos/{APPROVED}/contents/custom_components/power_sync/manifest.json?ref={head}'
    blob = json.loads(subprocess.check_output(['gh', 'api', path], timeout=10))
    return json.loads(base64.b64decode(blob['content']))['version'] == tag.removeprefix('v')


def journal(cfg, **values):
    path = HOME / '.hermes/cron' / f"{cfg['name']}.jsonl"
    with path.open('a', encoding='utf-8') as log:
        log.write(json.dumps({'checked_at': datetime.now(ZoneInfo('Australia/Adelaide')).isoformat(), **values}) + '\n')


def last_observation(cfg):
    path = HOME / '.hermes/cron' / f"{cfg['name']}.jsonl"
    if not path.is_file():
        return None
    with path.open(encoding='utf-8') as log:
        for line in reversed(deque(log, maxlen=8)):
            try:
                action = json.loads(line).get('action')
            except (ValueError, AttributeError):
                continue
            if action:
                return action
    return None


def finish(cfg, message):
    cmd = [str(HOME / '.local/bin/hermes'), '--profile', 'default', 'cron', 'pause', cfg['monitor_job']]
    subprocess.run(cmd, capture_output=True, timeout=12)
    job = jobs(HOME / '.hermes')[cfg['monitor_job']]
    paused = not job['enabled'] and job['state'] == 'paused'
    print(message + ('' if paused else ' The monitor could not verify its pause.'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--inspect', action='store_true')
    options.add_argument('--restart-from-saved', action='store_true', help='One explicit operator restart for a migrated cycle')
    options.add_argument('--remote', nargs=3, metavar=('MODE', 'CONFIG', 'SIGNATURE'), help=argparse.SUPPRESS)
    parser.add_argument('--config', type=Path, default=Path(__file__).with_suffix('.json'))
    args = parser.parse_args()
    if args.remote:
        mode, raw, expected = args.remote
        if mode not in {'inspect', 'queue', 'restart', 'reconcile-release'}:
            parser.error('Invalid remote mode')
        print(json.dumps(remote_main(json.loads(raw), mode, expected)))
        return
    cfg = json.loads(args.config.read_text())
    data = remote(cfg, 'inspect')
    version = cfg['version']
    action = decide(data, version)
    if args.inspect:
        print(json.dumps({**data, 'action': action}))
        return
    if args.restart_from_saved:
        if action not in ('retry', 'stalled') or data['restart_used'] or not data['ledger']['remaining']:
            parser.exit(1, 'No eligible pending catch-up to restart\n')
        admission = remote(cfg, 'restart', signature(data))
        journal(cfg, admission=admission, **data, action='operator_restart')
        print(json.dumps(admission))
        if not admission['queued']:
            raise SystemExit(1)
        return
    previous_action = last_observation(cfg)
    n = data['ledger']['remaining']
    mode = 'queue'
    if action == 'verify_release':
        tag = data['report']['release_tag']
        if latest_matches(tag, data['head']):
            journal(cfg, **data, action='complete')
            finish(cfg, f'PowerSync finished {version}. Verified GitHub Latest: [{tag}](https://github.com/{APPROVED}/releases/tag/{tag}). No Home Assistant deployment.')
            return
        action = 'stalled' if data['attempts'] >= RETRY_LIMIT else 'retry'
        mode = 'reconcile-release'
    journal(cfg, **data, action=action)
    if action == 'complete':
        finish(cfg, f'PowerSync finished reviewing {version}. No release was required.')
    elif action == 'blocked' and previous_action != action:
        review = data.get('supervision') or {}
        if review.get('request') and review.get('status') == 'needs_decision':
            print('PowerSync supervisor needs a decision: ' + json.dumps(review['request'], ensure_ascii=False))
        elif review.get('operational') and review.get('status') == 'operational_blocker':
            print('PowerSync supervisor identified an operational blocker: ' + json.dumps(review['operational'], ensure_ascii=False))
        else:
            print(f'PowerSync paused with **{n} commits pending**; see the maintainer report.')
    elif action == 'supervisor_unavailable' and previous_action != action:
        print('PowerSync supervision needs attention before another writer can start; see the supervision record.')
    elif action == 'stalled' and previous_action != action:
        # Keep observing until the operator pauses supervision; notify only on transition.
        print(f'PowerSync stalled after two retries with no new verified progress (**{n} commits pending**). The saved next action is available for review.')
    elif action == 'unverified_detach' and previous_action != action:
        print('The previous PowerSync Gateway turn has no confirmed stop. Check that session before starting another writer.')
    elif action == 'retry':
        admission = remote(cfg, mode, signature(data))
        journal(cfg, admission=admission, remaining=n, checkpoint=data['ledger']['checkpoint'])


if __name__ == '__main__':
    main()
