"""Test resume admission separately from scheduler success and release completion."""
import runpy
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/private-fork/maintainer_catchup_monitor.py'
SHA = 'a' * 40
TARGET = 'b' * 40


def policy(name):
    return runpy.run_path(str(SCRIPT))[name]


def test_verified_progress_opens_a_new_retry_bucket():
    budget = policy('retry_budget')
    stem = 'cycle-' + SHA + '-'
    jobs = [stem + s for s in ('1', '2', 'v2-restart', 'v2-0-1', 'v2-0-2')]
    assert budget(jobs[:2], stem, 0) == (0, 2, False)
    assert budget(jobs[:3], stem, 0) == (0, 2, True)
    assert budget(jobs, stem, 0) == (0, 2, True)
    assert budget(jobs, stem, 1) == (1, 0, True)
    jobs += [stem + s for s in ('v2-1-1', 'v2-1-2')]
    assert budget(jobs, stem, 1) == (1, 2, True)
    assert budget(jobs, stem, 0) == (1, 2, True)
    assert budget(jobs, 'other-cycle-', 0) == (0, 0, False)


def test_admission_rechecks_same_decision_and_never_overlaps():
    admission = policy('admission_name')
    stem = 'cycle-' + SHA + '-'
    data = {'busy': False, 'restart_used': False, 'attempts': 2, 'progress_bucket': 0, 'run': {'finished_at': 'now'}}
    assert admission(data, stem, 'queue') is None
    assert admission(data, stem, 'restart') == stem + 'v2-restart'
    assert admission({**data, 'restart_used': True}, stem, 'restart') is None
    for mode in ('queue', 'restart'):
        assert admission({**data, 'busy': True, 'attempts': 0}, stem, mode) is None
    assert admission({**data, 'attempts': 0, 'progress_bucket': 1}, stem, 'queue') == stem + 'v2-1-1'


def test_changed_diff_or_handoff_does_not_create_retry_credit():
    decide = policy('decide')
    data = {'busy': False, 'attempts': 2, 'head': SHA, 'report': {},
            'ledger': {'remaining': 1, 'target': TARGET, 'checkpoint': SHA}}
    assert decide({**data, 'dirty': True, 'progress': {'next_action': 'another note'}}, 'v2.12.1895') == 'stalled'
    assert decide({**data, 'attempts': 0, 'progress': {'verified': ['pricing']}}, 'v2.12.1895') == 'retry'


def test_scheduler_success_is_not_release_completion():
    decide = policy('decide')
    data = {'busy': False, 'attempts': 0, 'head': SHA, 'report': {}, 'substantive': True,
            'ledger': {'remaining': 0, 'target': TARGET, 'checkpoint': SHA}, 'run': {'status': 'completed'}}
    assert decide(data, 'v2.12.1895') == 'retry'
    r = {'target': TARGET, 'checkpoint': SHA, 'candidate_head': SHA, 'remaining': 0, 'status': 'complete',
         'completion': 'published', 'published': True, 'final_gates': 'passed', 'release_tag': 'v2.12.1895-nir.1'}
    assert decide({**data, 'report': r}, 'v2.12.1895') == 'verify_release'
    assert decide({**data, 'report': {**r, 'final_gates': 'not run'}}, 'v2.12.1895') == 'retry'
    r = {**r, 'completion': 'no_release_required', 'published': False}
    assert decide({**data, 'report': r, 'substantive': False}, 'v2.12.1895') == 'complete'


def test_only_live_evidenced_blocker_stops_retry():
    decide = policy('decide')
    r = {'target': TARGET, 'checkpoint': SHA, 'candidate_head': SHA, 'remaining': 1,
         'status': 'blocked', 'blocker_kind': 'user_decision', 'interruption_reason': True}
    data = {'busy': False, 'attempts': 0, 'head': SHA, 'report': r,
            'ledger': {'remaining': 1, 'target': TARGET, 'checkpoint': SHA}}
    assert decide(data, 'v2.12.1895') == 'blocked'
    assert decide({**data, 'report': {**r, 'candidate_head': TARGET}}, 'v2.12.1895') == 'retry'
    assert decide({**data, 'busy': True}, 'v2.12.1895') == 'wait'
    assert decide({**data, 'supervision': {'status': 'stalled'}}, 'v2.12.1895') == 'retry'
    review = {'status': 'needs_decision', 'active_cycle_id': 'current',
              'request': {'cycle_id': 'current', 'checkpoint': SHA, 'head': SHA}}
    assert decide({**data, 'report': {}, 'supervision': review}, 'v2.12.1895') == 'blocked'
    assert decide({**data, 'head': TARGET, 'supervision': review}, 'v2.12.1895') == 'retry'
    assert decide({**data, 'supervision': {**review, 'active_cycle_id': 'other'}}, 'v2.12.1895') == 'retry'


def test_locked_admission_rejects_snapshot_drift_without_creating_job(tmp_path, monkeypatch):
    p = tmp_path / 'profile'
    (p / 'state').mkdir(parents=True)
    for path in (p / 'scripts/maintainer_progress.py', p / 'scripts/maintainer_completion.py', p / 'scripts/maintainer_supervisor.py', p / 'skills/powersync-private-updates/SKILL.md'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'installed')
    remote_main = policy('remote_main')
    g = remote_main.__globals__
    digest = g['digest']
    cfg = {'progress_sha256': digest(b'installed'), 'completion_sha256': digest(b'installed'), 'supervisor_sha256': digest(b'installed'), 'skill_sha256': digest(b'installed'),
           'monitor_sha256': digest(SCRIPT.read_bytes()), 'name': 'test', 'version': 'v2.12.1895'}
    d = {'busy': False, 'restart_used': False, 'attempts': 0, 'progress_bucket': 1,
         'run': {'finished_at': 'now'}, 'head': SHA, 'report': {},
         'ledger': {'remaining': 1, 'target': TARGET, 'checkpoint': SHA}}
    monkeypatch.setitem(g, 'PROFILE_HOME', p)
    monkeypatch.setitem(g, 'snapshot', lambda *_: ({**d, 'progress_bucket': 2}, {}, 'cycle-'))
    monkeypatch.setitem(g, 'git', lambda *_: (_ for _ in ()).throw(AssertionError('admission must stop before Git or cron')))
    assert remote_main(cfg, 'queue', g['signature'](d))['queued'] is False


def test_partial_branch_push_is_not_a_completed_release(monkeypatch):
    check = policy('latest_matches')
    tag = 'v2.12.1895-nir.1'

    def read(args, **_):
        if args[:2] == ['gh', 'api']:
            return json.dumps({'tag_name': tag, 'draft': False, 'prerelease': False})
        if args[:2] == ['git', 'ls-remote']:
            return (f'{SHA}\trefs/tags/{tag}\n{SHA}\trefs/heads/main\n'
                    f'{TARGET}\trefs/heads/feature/shared-logical-evs\n')
        raise AssertionError(args)

    monkeypatch.setattr(check.__globals__['subprocess'], 'check_output', read)
    assert not check(tag, SHA)


def test_failed_release_readback_only_notifies_on_first_stall(tmp_path, monkeypatch, capsys):
    main = policy('main')
    g = main.__globals__
    (tmp_path / '.hermes/cron').mkdir(parents=True)
    config = tmp_path / 'probe.json'
    config.write_text(json.dumps({'name': 'probe', 'version': 'v2.12.1895'}))
    data = {'attempts': 2, 'head': SHA, 'ledger': {'remaining': 0},
            'report': {'release_tag': 'v2.12.1895-nir.1'}}
    monkeypatch.setitem(g, 'HOME', tmp_path)
    monkeypatch.setitem(g, 'decide', lambda *_: 'verify_release')
    monkeypatch.setitem(g, 'remote', lambda *_: data)
    monkeypatch.setitem(g, 'latest_matches', lambda *_: False)
    monkeypatch.setattr(sys, 'argv', ['probe', '--config', str(config)])
    main()
    assert 'stalled' in capsys.readouterr().out
    main()
    assert capsys.readouterr().out == ''
    log = tmp_path / '.hermes/cron/probe.jsonl'
    assert [json.loads(line)['action'] for line in log.read_text().splitlines()] == ['stalled', 'stalled']
