"""Exercise real Git/ledger transitions and the completion runner's stop boundary."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Event
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/private-fork"
SPEC = importlib.util.spec_from_file_location("maintainer_completion", SCRIPTS / "maintainer_completion.py")
assert SPEC is not None and SPEC.loader is not None
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)
ORIGIN = "https://github.com/nirnachmani/powersync-nir.git"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def ledger_command(repo, *args):
    return subprocess.check_output([sys.executable, str(SCRIPTS / "maintainer_ledger.py"),
                                    "--repo", str(repo), *args], text=True)


@pytest.fixture
def cycle(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "feature/shared-logical-evs")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "remote", "add", "origin", ORIGIN)
    git(repo, "commit", "--allow-empty", "-qm", "baseline")
    baseline = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-qm", "upstream")
    head = git(repo, "rev-parse", "HEAD")
    (repo / ".git/info/exclude").write_text("/scripts/\n/.venv/\n", encoding="utf-8")
    (repo / "scripts/private-fork").mkdir(parents=True)
    shutil.copy(SCRIPTS / "maintainer_ledger.py", repo / "scripts/private-fork")
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    ledger, report = tmp_path / "ledger.json", tmp_path / "latest.json"
    ledger_command(repo, "init", "--state", str(ledger), "--baseline", baseline,
                   "--migration-boundary", "fixture", "--migration-reference", "fixture")
    return repo, ledger, report, {"prompt": "Fixture", "target": head, "start_checkpoint": baseline}


def write_report(cycle, status, **extra):
    repo, ledger, report, config = cycle
    current = guard.ledger_next(repo, ledger, config["target"])
    report.write_text(json.dumps({**current, "status": status, "candidate_head": git(repo, "rev-parse", "HEAD"),
                                  **extra}), encoding="utf-8")


def finish_review(cycle, outcome="admin/no-port"):
    repo, ledger, _, config = cycle
    private = ["--private-commit", config["target"]] if outcome == "ported" else []
    if outcome == "ported":
        private += ["--assessment", json.dumps(ADDITION)]
    ledger_command(repo, "record", "--state", str(ledger), "--target", config["target"],
                   "--sha", config["target"], "--upstream-version", "fixture", "--outcome", outcome,
                   "--reason", "Fixture review", *private)


def test_pending_final_and_then_missing_finalize_resume_the_same_session(cycle):
    calls = []

    def turn(prompt, session):
        calls.append((prompt, session))
        if len(calls) == 1:
            write_report(cycle, "incomplete")
        elif len(calls) == 2:
            finish_review(cycle)
        else:
            write_report(cycle, "complete", completion="no_release_required", published=False)
        return "fixture-session", True, True

    status, code, result = guard.run_cycle(*cycle, turn)
    assert (status, code, result["remaining"]) == ("complete", 0, 0)
    assert [s for _, s in calls] == [None, "fixture-session", "fixture-session"]
    assert "continue the oldest pending commit" in calls[1][0]
    assert "finish or reconcile final gates" in calls[2][0]
    assert not cycle[1].with_suffix(".active-cycle.json").exists()


def test_repeated_incomplete_replies_fail_and_keep_pinned_cycle(cycle):
    calls = []

    def turn(prompt, session):
        calls.append(session)
        write_report(cycle, "incomplete")
        return "fixture-session", True, True

    status, code, result = guard.run_cycle(*cycle, turn)
    assert (status, code, result["remaining"]) == ("stalled", 1, 1)
    assert calls == [None, *["fixture-session"] * 3]
    active = guard.read_json(cycle[1].with_suffix(".active-cycle.json"))
    assert active == {"start": cycle[3]["start_checkpoint"], "target": cycle[3]["target"]}


def test_recognizes_only_fresh_specific_blocker(cycle):
    write_report(cycle, "blocked", blocker_kind="user_decision", interruption_reason="stale evidence",
                 next_action="Ask for the missing choice")
    before = time.time_ns() - 5_000_000_000
    os.utime(cycle[2], ns=(before, before))
    calls = []

    def turn(prompt, session):
        calls.append(session)
        if len(calls) == 2:
            write_report(cycle, "blocked", blocker_kind="external_failure", interruption_reason="current receipt",
                         next_action="Restore access")
        return "fixture-session", True, True

    status, code, result = guard.run_cycle(*cycle, turn)
    assert (status, code, result["remaining"]) == ("blocked", 1, 1)
    assert calls == [None, "fixture-session"]


def test_substantive_cycle_requires_verified_publication(cycle):
    calls = []
    tag = "v2.12.1895-nir.1"
    fake_checks = []

    def turn(prompt, session):
        calls.append(session)
        if len(calls) == 1:
            finish_review(cycle, "ported")
            write_report(cycle, "complete", completion="no_release_required", published=False)
        else:
            write_report(cycle, "complete", completion="published", published=True, release_tag=tag,
                         final_gates="passed")
        return "fixture-session", True, True

    def release_check(*args):
        fake_checks.append(args)
        return len(fake_checks) == 2

    status, code, result = guard.run_cycle(*cycle, turn, release_check=release_check)
    assert (status, code, result["remaining"]) == ("complete", 0, 0)
    assert len(calls) == 3
    assert fake_checks == [(tag, cycle[3]["target"])] * 2


def test_failed_or_displaced_transport_never_starts_new_session(cycle):
    calls = []

    def turn(prompt, session):
        calls.append(session)
        return ("unexpected" if session else "original"), True, True

    status, code, snapshot = guard.run_cycle(*cycle, turn)
    assert (status, code, snapshot["remaining"]) == ("unverified_detach", 1, 1)
    assert calls == [None, "original"]


def test_report_snapshot_and_dirty_candidate_validation(cycle):
    repo, ledger, report, cfg = cycle
    finish_review(cycle)
    current = guard.ledger_next(repo, ledger, cfg["target"])
    write_report(cycle, "complete", completion="no_release_required", published=False, remaining=False)
    receipt = guard.read_json(report)
    check = lambda *_: False
    assert guard.verdict(current, cfg["target"], False, receipt, substantive=False, release_check=check) == "continue"
    receipt["remaining"] = 0
    assert guard.verdict(current, cfg["target"], True, receipt, substantive=False, release_check=check) == "continue"
    assert guard.verdict(current, cfg["target"], False, receipt, substantive=False, release_check=check) == "complete"


def test_transport_loss_retains_single_writer_fence(tmp_path):
    marker = tmp_path / "in-flight.json"
    assert guard.guarded_turn(marker, lambda *_: ("first", True, True), "fixture", None) == ("first", True, True)
    assert not marker.exists()
    assert guard.guarded_turn(marker, lambda *_: ("first", False, True), "fixture", "first") == ("first", False, True)
    assert not marker.exists()
    assert guard.guarded_turn(marker, lambda *_: (None, False, False), "fixture", "first") == (None, False, False)
    assert guard.read_json(marker)["session_id"] == "first"


def test_unsettled_result_cannot_complete_or_clear_pinned_cycle(cycle):
    def turn(*_):
        finish_review(cycle)
        write_report(cycle, "complete", completion="no_release_required", published=False)
        return "uncertain-session", True, False

    status, code, snapshot = guard.run_cycle(*cycle, turn)
    assert (status, code, snapshot["remaining"]) == ("unverified_detach", 1, 0)
    assert cycle[1].with_suffix(".active-cycle.json").exists()


def test_resumed_regular_cycle_cannot_lose_original_unreleased_port(cycle):
    repo, ledger, report, config = cycle
    active = ledger.with_suffix(".active-cycle.json")
    guard.cycle_state(repo, ledger, active, config)
    finish_review(cycle, "ported")

    def turn(*_):
        write_report(cycle, "complete", completion="no_release_required", published=False)
        return "session", True, True

    status, code, snapshot = guard.run_cycle(repo, ledger, report, {"prompt": "regular run"}, turn)
    assert (status, code, snapshot["remaining"]) == ("stalled", 1, 0)
    assert guard.read_json(active)["start"] == config["start_checkpoint"]


def test_tool_policy_intersection_and_no_empty_fallback():
    assert guard.configured_list("- terminal\n  - resend") == ["terminal", "resend"]
    assert guard.selected_toolsets({"enabled_toolsets": ["terminal", "cronjob", "resend"],
                                    "disabled_toolsets": ["resend"]}) == "terminal"
    with pytest.raises(ValueError, match="No approved"):
        guard.selected_toolsets({"enabled_toolsets": []})
    assert guard.selected_toolsets({"enabled_toolsets": ["hermes-cron"]}) == "terminal,file,skills,web,todo"
    assert guard.selected_toolsets({"enabled_toolsets": ["terminal", "mcp-resend"]}) == "terminal,resend"
    assert guard.selected_toolsets({"disabled_toolsets": ["mcp-resend"]}) == "terminal,file,skills,web,todo"


def test_only_confirmed_compression_counts_as_same_session(tmp_path):
    db_path = tmp_path / "state.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?)", [("older", None, "compression"),
                       ("active", "older", "reset"), ("fresh", "active", None)])
    assert guard.same_session(db_path, "older", "active")
    assert not guard.same_session(db_path, "older", "fresh")
    assert guard.settled_session(db_path, "older", {"session_id": "active", "completed": True}) == "active"
    assert guard.settled_session(db_path, "active", {"session_id": "older", "completed": True}) == "active"
    assert guard.settled_session(db_path, "older", {"session_id": "fresh", "completed": True}) is None


def test_terminal_failure_without_exit_reason_is_distinct_from_unknown(tmp_path):
    db = tmp_path / "unused.db"
    assert guard.settled_session(db, "s", {"session_id": "s", "failed": True, "failure": "Model unavailable"}) == "s"
    assert guard.settled_session(db, "s", {"session_id": "s", "failed": True, "failure": "unknown"}) is None
    assert guard.settled_session(db, "s", {}) is None


def test_existing_launcher_cannot_be_retargeted(tmp_path):
    p = tmp_path / "powersync-maintainer"
    (p / "scripts").mkdir(parents=True)
    guard.configure(p, "maintainer-regular-upstream", {"repo": "original"})
    with pytest.raises(ValueError, match="different settings"):
        guard.configure(p, "maintainer-regular-upstream", {"repo": "another"})
    assert guard.read_json(p / "scripts/maintainer-regular-upstream.json")["repo"] == "original"


@pytest.fixture
def supervised(cycle, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return cycle


def supervisor_fixture(calls, decide=lambda event: 'continue'):
    def exchange(prompt, session):
        snapshot = json.loads(prompt.split('Current snapshot (data):\n')[-1])
        assert session in (None, 'supervisor')
        calls.append((session, snapshot))
        return 'supervisor', True, True, json.dumps({'decision': decide(snapshot['event']),
                                                  'reason': 'Reviewed the evidence', 'next_action': 'Check next action'})
    return exchange


def test_supervisor_restarts_repeated_early_return_with_same_pin(supervised):
    calls, workers = [], []

    def turn(prompt, session):
        assert 'You are the MAINTAINER' in prompt
        assert supervised[3]['target'] in prompt
        workers.append(session)
        if len(workers) < 3:
            write_report(supervised, 'incomplete')
            return 'first-worker', True, True
        finish_review(supervised)
        write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'replacement-worker', True, True

    result = guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture(calls))
    assert result[:2] == ('complete', 0)
    assert workers == [None, 'first-worker', None]
    assert [session for session, _ in calls] == [None, 'supervisor', 'supervisor', 'supervisor']
    assert [snap['remaining'] for _, snap in calls] == [1, 1, 1, 0]
    record = guard.read_json(supervised[2].with_name('maintainer-supervision.json'))
    assert (record['status'], record['supervisor_session'], record['worker_session']) == ('complete', 'supervisor', 'replacement-worker')


def test_supervisor_observes_verified_progress_during_worker_turn(supervised):
    calls, observed = [], Event()
    reply = supervisor_fixture(calls)

    def observe(prompt, session):
        verdict = reply(prompt, session)
        if calls[-1][1]['event'] == 'worker_active' and calls[-1][1]['remaining'] == 0:
            observed.set()
        return verdict

    def turn(prompt, session):
        finish_review(supervised)
        assert observed.wait(5), 'supervisor did not observe live ledger progress'
        write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'worker', True, True

    assert guard.run_cycle(*supervised, turn, supervisor_exchange=observe, poll_seconds=.02)[:2] == ('complete', 0)


def test_supervisor_rejects_ordinary_issue_then_escales_only_material_proposal(supervised):
    calls, workers = [], []
    exchange = supervisor_fixture(calls, lambda event: 'escalate' if event == 'worker_settled' else 'continue')

    def turn(prompt, session):
        workers.append(session)
        options = ([{'option': 'Keep one allocator', 'consequence': 'One port is deferred'},
                    {'option': 'Choose a user-selectable mode', 'consequence': 'Different dispatch trade-off'}]
                   if len(workers) == 2 else [])
        write_report(supervised, 'blocked', blocker_kind='user_decision', interruption_reason='Representative outcome',
                     next_action='Review compatibility', question='Which behavior is required?', decision_scope='architecture', alternatives=options)
        return 'worker', True, True

    assert guard.run_cycle(*supervised, turn, supervisor_exchange=exchange)[:2] == ('needs_decision', 1)
    assert workers == [None, 'worker']
    path = supervised[2].with_name('maintainer-supervision.json')
    request = guard.read_json(path)['request']
    assert len(request['id']) == 16 and len(request['alternatives']) == 2
    assert guard.run_cycle(*supervised, turn, supervisor_exchange=exchange)[:2] == ('needs_decision', 1)
    assert len(workers) == 2  # repeated cron admission cannot skip the owner's answer


def test_supervisor_never_admits_replacement_when_worker_stop_is_unconfirmed(supervised):
    calls, workers = [], []

    def turn(prompt, session):
        workers.append(session)
        return 'worker', False, False

    assert guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture(calls))[:2] == ('unverified_detach', 1)
    assert workers == [None] and len(calls) == 1


def test_operator_recheck_is_bound_to_exact_request_id(tmp_path):
    p = tmp_path / 'powersync-maintainer'
    (p / 'reports').mkdir(parents=True)
    (p / 'state').mkdir()
    (p / 'scripts').mkdir()
    launcher = 'maintainer-regular-upstream'
    key = '1' * 16
    record = p / 'reports/maintainer-supervision.json'
    record.write_text(json.dumps({'status': 'needs_decision', 'request': {'id': key}}))
    (p / 'scripts' / f'{launcher}.json').write_text(json.dumps({
        'report': str(record.with_name('latest.json')),
    }))
    with pytest.raises(ValueError, match='No matching'):
        guard.recheck(p, launcher, '2' * 16)
    guard.recheck(p, launcher, key)
    assert guard.read_json(record) == {'status': 'recheck', 'request': None}
    with pytest.raises(ValueError, match='No matching'):
        guard.recheck(p, launcher, key)


def test_background_writer_blocks_restart_even_after_settlement(supervised):
    workers, calls = [], []

    def turn(prompt, session):
        workers.append(session)
        return 'worker', True, True

    outcome = guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture(calls),
                              writer_idle=lambda: not workers)
    assert outcome[:2] == ('writer_busy', 1) and workers == [None]


def test_unconfirmed_hermes_background_processes_are_not_idle(tmp_path):
    path = tmp_path / 'processes.json'
    assert guard.no_background_writer(tmp_path)
    path.write_text(json.dumps([{'pid': os.getpid(), 'pid_scope': 'host'}]))
    assert not guard.no_background_writer(tmp_path)
    path.write_text(json.dumps([{'pid': os.getpid(), 'pid_scope': 'sandbox'}]))
    assert not guard.no_background_writer(tmp_path)


def test_invalid_supervisor_json_does_not_leave_a_false_fence(supervised):
    def bad_reply(*_):
        return 'supervisor', True, True, '{"decision": ["continue"], "reason": "wrong type"}'

    result = guard.run_cycle(*supervised, lambda *_: pytest.fail('unexpected writer'), supervisor_exchange=bad_reply)
    assert result[:2] == ('supervisor_unavailable', 1)
    state = guard.read_json(supervised[2].with_name('maintainer-supervision.json'))
    assert state['unconfirmed_supervisor_turn'] is False


def test_stale_decision_does_not_block_after_candidate_changes(supervised):
    repo, ledger, report, config = supervised
    act = ledger.with_suffix('.active-cycle.json')
    active = guard.cycle_state(repo, ledger, act, config)
    active['supervision_id'] = 'a' * 32
    guard.atomic_write(act, json.dumps(active))
    record = report.with_name('maintainer-supervision.json')
    record.write_text(json.dumps({
        'cycle': {'repo': str(repo), 'target': active['target'], 'start': active['start'], 'id': active['supervision_id']},
        'status': 'needs_decision', 'request': {'id': 'stale', 'checkpoint': 'stale', 'head': 'stale'},
        'owner_reply': {'instruction': 'old authorization'}, 'decision_alert': {'status': 'accepted'},
    }))

    def turn(prompt, _):
        assert 'old authorization' not in prompt
        return 'worker', False, False

    guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture([]))
    state = guard.read_json(record)
    assert state['request'] is None and state['decision_alert'] is None


ADDITION = {"kind": "feature", "action": "adopt", "behavior": "Optional tariff view",
            "fork": "Billing view shows totals only", "impact": "Display only; settlement unchanged",
            "benefit": "Breakdown available on request", "evidence": "UI fixture: same bill, extra tariff rows"}


def propose(cycle, row, reason="Tariff change", *, sha=None):
    repo, ledger, _, config = cycle
    port = row["action"] == "adopt"
    private = ["--private-commit", config["target"]] if port else []
    return json.loads(ledger_command(repo, "record", "--state", str(ledger), "--target", config["target"],
                                    "--sha", sha or config["target"], "--upstream-version", "fixture",
                                    "--outcome", "ported" if port else "rejected", "--reason", reason,
                                    "--assessment", json.dumps(row), *private))


@pytest.mark.parametrize("action", ["skip", "adopt"])
def test_supervisor_challenges_both_directions_before_record(supervised, action):
    repo, ledger, report, config = supervised
    first = {**ADDITION, "action": action}
    revised = {**first, "evidence": "Settings test: formerly only totals, now also per tariff"}
    events, turns = [], []

    def decide(event):
        if event != "decision_review":
            return "continue"
        review = events[-1][1]["assessment"]
        assert review["candidate_head"] == config["target"]
        assert guard.read_json(ledger)["entries"] == []
        return "revise" if review["entry"]["assessments"] == [first] else "approve"

    def worker(prompt, session):
        turns.append(prompt)
        if len(turns) <= 2:
            if len(turns) == 2:
                assert "Revise" in prompt and "Check next action" in prompt
            assert propose(supervised, first if len(turns) == 1 else revised)["status"] == "review_required"
            assert guard.ledger_next(repo, ledger, config["target"])["remaining"] == 1
        else:
            assert "Approved" in prompt
            assert propose(supervised, revised)["review"]["session"] == "supervisor"
            write_report(supervised, "complete", completion="published" if action == "adopt" else "no_release_required",
                         published=action == "adopt", release_tag="v2.12.1895-nir.1", final_gates="passed")
        return "worker", True, True

    status = guard.run_cycle(*supervised, worker, supervisor_exchange=supervisor_fixture(events, decide),
                             release_check=lambda *_: True)
    assert status[:2] == ("complete", 0)
    assert [e[1]["event"] for e in events] == ["start", "decision_review", "decision_review", "verified_complete"]
    assert guard.read_json(ledger)["entries"][0]["assessments"] == [revised]


def test_review_requires_explicit_approval_even_after_resume(supervised):
    repo, ledger, _, config = supervised
    calls = []

    def worker(prompt, session):
        assert propose(supervised, ADDITION)["status"] == "review_required"
        return "worker", True, True

    for _ in range(2):
        result = guard.run_cycle(*supervised, worker, supervisor_exchange=supervisor_fixture(calls))
        assert result[:2] == ("supervisor_unavailable", 1)
        assert guard.ledger_next(repo, ledger, config["target"])["remaining"] == 1
    assert calls[-1][1]["event"] == "decision_review"


@pytest.mark.parametrize("change", ["reason", "head", "receipt"])
def test_review_is_bound_to_specific_evidence_and_candidate(supervised, change):
    repo, ledger, _, config = supervised
    calls = []

    def worker(prompt, session):
        if not session:
            assert propose(supervised, ADDITION)["status"] == "review_required"
            return "worker", True, True
        assert "Approved" in prompt
        if change == "head":
            git(repo, "commit", "--allow-empty", "-qm", "another candidate")
        if change == "receipt":
            propose(supervised, ADDITION)
            damaged = guard.read_json(ledger)
            damaged["entries"][0]["reason"] = "altered after independent review"
            ledger.write_text(json.dumps(damaged))
        else:
            reason = "different" if change == "reason" else "Tariff change"
            assert propose(supervised, ADDITION, reason)["status"] == "review_required"
            assert guard.read_json(ledger)["entries"] == []
        return "worker", False, False

    exchange = supervisor_fixture(calls, lambda event: "approve" if event == "decision_review" else "continue")
    if change == "receipt":
        with pytest.raises(subprocess.CalledProcessError):
            guard.run_cycle(*supervised, worker, supervisor_exchange=exchange)
    else:
        assert guard.run_cycle(*supervised, worker, supervisor_exchange=exchange)[0] == "unverified_detach"


def test_functional_path_cannot_escape_review_by_using_admin_label(supervised):
    repo, ledger, _, config = supervised
    (repo / "dispatch.py").write_text("state = 1\n")
    git(repo, "add", "dispatch.py")
    git(repo, "commit", "--amend", "-qm", "dispatch change")
    config["target"] = git(repo, "rev-parse", "HEAD")
    calls = []

    def worker(prompt, session):
        finish_review(supervised)
        assert guard.read_json(ledger)["entries"] == []
        return "worker", True, True

    assert guard.run_cycle(*supervised, worker, supervisor_exchange=supervisor_fixture(calls))[0] == "supervisor_unavailable"
    assert calls[-1][1]["assessment"]["paths"] == ["dispatch.py"]


def test_supervisor_rejects_old_checkout_before_writer(supervised, monkeypatch):
    legacy = guard.ledger_next(*supervised[:2], supervised[3]["target"])
    legacy.pop("review_protocol")
    monkeypatch.setattr(guard, "ledger_next", lambda *_: legacy)
    with pytest.raises(ValueError, match="review-capable ledger"):
        guard.run_cycle(*supervised, lambda *_: pytest.fail("writer ran"), supervisor_exchange=supervisor_fixture([]))


@pytest.mark.parametrize('invalid', [None, '', 42, 'a' * 31, 'X' * 32])
def test_invalid_supervision_id_never_admits_writer(supervised, invalid):
    repo, ledger, _, config = supervised
    path = ledger.with_suffix('.active-cycle.json')
    pin = guard.cycle_state(repo, ledger, path, config)
    path.write_text(json.dumps({**pin, 'supervision_id': invalid}))
    with pytest.raises(ValueError, match='supervision_id'):
        guard.run_cycle(*supervised, lambda *_: pytest.fail('writer ran'), supervisor_exchange=supervisor_fixture([]))


def test_supervisor_rejects_ambiguous_or_oversized_json(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from maintainer_supervisor import parse

    reply = '{"decision":"approve","reason":"checked","next_action":"record"}'
    assert parse(f'```json\n{reply}\n```', review=True)['decision'] == 'approve'
    for raw in ('{"decision":"revise",' + reply[1:], '{"reason":"no",' + reply[1:],
                reply.ljust(4097), reply.ljust(4096) + 'invalid', reply + ' invalid'):
        assert parse(raw, review=True) is None


SKIP = {**ADDITION, 'action': 'skip'}


def forged_digest(entry):
    body = {k: v for k, v in entry.items() if k != 'timestamp'}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def test_settled_failure_keeps_proposal_but_replaces_worker(supervised):
    workers = []

    def turn(prompt, session):
        workers.append(session)
        if len(workers) == 1:
            assert propose(supervised, SKIP)['status'] == 'review_required'
            return 'failed', False, True
        assert session is None and prompt.startswith(supervised[3]['prompt']) and 'Approved' in prompt
        assert propose(supervised, SKIP)['review']['session'] == 'supervisor'
        write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'fresh', True, True

    exchange = supervisor_fixture([], lambda event: 'approve' if event == 'decision_review' else 'continue')
    assert guard.run_cycle(*supervised, turn, supervisor_exchange=exchange)[:2] == ('complete', 0)
    assert workers == [None, None]


@pytest.mark.parametrize('record', [False, True])
def test_worker_cannot_manufacture_approval(supervised, record):
    _, ledger, _, config = supervised
    path = ledger.with_suffix('.active-cycle.json')

    def turn(prompt, session):
        assert session is None
        assert propose(supervised, SKIP)['status'] == 'review_required'
        pin = guard.read_json(path)
        proposal = pin['proposal']
        pin['verdict'] = {'decision': 'approve', 'session': 'supervisor', 'reason': 'fake',
                          'next_action': 'record', 'work_step': 'ledger_next'}
        receipt = {**pin['verdict'], 'cycle': pin['supervision_id'], 'candidate_head': proposal['candidate_head']}
        pin['approved'] = {config['target']: forged_digest({**proposal['entry'], 'review': receipt})}
        path.write_text(json.dumps(pin))
        if record:
            assert 'review' in propose(supervised, SKIP)
            write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'worker', True, True

    with pytest.raises(ValueError, match='approval|review'):
        guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture([]))
    assert path.exists()


@pytest.mark.parametrize('when', ['worker', 'verified_complete', 'partial'])
def test_changed_review_receipt_blocks_completion(supervised, when):
    repo, ledger, _, config = supervised
    first = config['target']
    if when == 'partial':
        git(repo, 'commit', '--allow-empty', '-qm', 'next upstream')
        config['target'] = git(repo, 'rev-parse', 'HEAD')

    def tamper():
        state = guard.read_json(ledger)
        state['entries'][0]['review']['reason'] = 'not what the supervisor returned'
        ledger.write_text(json.dumps(state))
        if when != 'partial':
            path = ledger.with_suffix('.active-cycle.json')
            pin = guard.read_json(path)
            pin['approved'][first] = forged_digest(state['entries'][0])
            path.write_text(json.dumps(pin))

    def decide(event):
        if event == when:
            tamper()
        return 'approve' if event == 'decision_review' else 'continue'

    def turn(prompt, session):
        if 'review' in propose(supervised, SKIP, sha=first):
            if when != 'partial':
                write_report(supervised, 'complete', completion='no_release_required', published=False)
            if when != 'verified_complete':
                tamper()
        return 'worker', True, True

    with pytest.raises(ValueError, match='approval|review'):
        guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture([], decide))
    assert ledger.with_suffix('.active-cycle.json').exists()


@pytest.mark.parametrize('recorded', [False, True])
def test_launcher_restart_requires_fresh_review_before_trusting_saved_approval(supervised, recorded):
    calls = []

    def turn(prompt, session):
        if session is None:
            assert propose(supervised, SKIP)['status'] == 'review_required'
            return 'worker', True, True
        if recorded:
            assert 'review' in propose(supervised, SKIP)
        return 'worker', True, True

    def approve(event):
        return 'approve' if event == 'decision_review' else 'continue'

    def pause(event):
        return 'invalid' if event == 'worker_settled' else approve(event)

    assert guard.run_cycle(*supervised, turn, supervisor_exchange=supervisor_fixture([], pause))[0] == 'supervisor_unavailable'
    before = supervised[1].read_bytes()

    def no_writer(*_):
        pytest.fail('writer ran without re-review')

    assert guard.run_cycle(*supervised, no_writer, supervisor_exchange=supervisor_fixture(calls))[0] == 'supervisor_unavailable'
    assert calls[-1][1]['event'] == 'decision_review'
    assert calls[-1][1]['assessment']['entry']['assessments'] == [SKIP]
    if recorded:
        dispute = supervisor_fixture([], lambda e: 'revise' if e == 'decision_review' else 'continue')
        assert guard.run_cycle(*supervised, no_writer, supervisor_exchange=dispute)[0] == 'review_disputed'
    assert supervised[1].read_bytes() == before

    def finish(prompt, session):
        if not recorded:
            assert 'Approved' in prompt and 'review' in propose(supervised, SKIP)
        write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'worker', True, True

    assert guard.run_cycle(*supervised, finish, supervisor_exchange=supervisor_fixture([], approve))[:2] == ('complete', 0)


@pytest.mark.parametrize('decision', ['revise', 'approve'])
def test_restart_after_candidate_changed_before_resubmission(supervised, decision):
    repo, ledger, _, config = supervised
    active = ledger.with_suffix('.active-cycle.json')
    first = config['target']
    git(repo, 'commit', '--allow-empty', '-qm', 'next upstream')
    config['target'] = git(repo, 'rev-parse', 'HEAD')
    events = []

    def pause(event):
        if event == 'decision_review':
            sha = events[-1][1]['assessment']['entry']['upstream']['sha']
            return 'approve' if sha == first else decision
        return 'invalid' if event == 'worker_settled' else 'continue'

    def interrupted(prompt, session):
        if not session:
            assert propose(supervised, SKIP, sha=first)['status'] == 'review_required'
        elif not guard.read_json(ledger)['entries']:
            assert 'review' in propose(supervised, SKIP, sha=first)
            assert propose(supervised, SKIP)['status'] == 'review_required'
        else:
            git(repo, 'commit', '--allow-empty', '-qm', 'candidate correction')
        return 'worker', True, True

    result = guard.run_cycle(*supervised, interrupted, supervisor_exchange=supervisor_fixture(events, pause))
    assert result[:2] == ('supervisor_unavailable', 1)
    stale = guard.read_json(active)
    assert stale['verdict']['decision'] == decision
    assert (config['target'] in stale['approved']) == (decision == 'approve')
    recorded = guard.read_json(ledger)['entries']
    corrected = git(repo, 'rev-parse', 'HEAD')
    assert corrected != stale['proposal']['candidate_head']
    events.clear()

    def resume(prompt, session):
        pin = guard.read_json(active)
        assert guard.read_json(ledger)['entries'] == recorded
        if pin['proposal']['candidate_head'] != corrected:
            assert 'verdict' not in pin and pin['approved'] == {first: stale['approved'][first]}
            assert propose(supervised, SKIP)['status'] == 'review_required'
        else:
            assert 'Approved' in prompt
            assert propose(supervised, SKIP)['review']['candidate_head'] == corrected
            write_report(supervised, 'complete', completion='no_release_required', published=False)
        return 'worker', True, True

    exchange = supervisor_fixture(events, lambda event: 'approve' if event == 'decision_review' else 'continue')
    assert guard.run_cycle(*supervised, resume, supervisor_exchange=exchange)[:2] == ('complete', 0)
    assert [e['assessment']['candidate_head'] for _, e in events if e['event'] == 'decision_review'] == [
        config['target'], corrected]
