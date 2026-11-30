"""Exercise real Git/ledger transitions and the completion runner's stop boundary."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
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
