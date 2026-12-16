"""Behavioral contracts for the enforced sequential upstream ledger."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "scripts/private-fork/maintainer_ledger.py"


FIX = {"kind": "fix", "action": "adopt", "behavior": "Recheck at dispatch", "cause": "Stale plan",
       "fork": "Existing guard only runs at entry", "impact": "Block an invalidated start",
       "evidence": "Delayed-write test: one stale start before, none after"}
EXCLUDED = {"kind": "excluded", "action": "skip", "scope": "service", "behavior": "Unused provider",
            "evidence": "Provider-specific adapter has no common caller"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()


def _commit(repo: Path, number: int, subject: str) -> str:
    path = repo / "commits.txt"
    path.write_text(path.read_text(encoding="utf-8") + f"{number}\n" if path.exists() else f"{number}\n", encoding="utf-8")
    _git(repo, "add", "commits.txt")
    _git(repo, "commit", "-m", subject)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    baseline = _commit(repo, 0, "baseline")
    first = _commit(repo, 1, "first upstream change")
    second = _commit(repo, 2, "second upstream change")
    _git(repo, "branch", "feature/shared-logical-evs", baseline)
    return repo, baseline, first, second


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LEDGER), "--repo", str(repo), *args],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )


def _initialize(repo: Path, state: Path, baseline: str) -> None:
    completed = _run(
        repo, "init", "--state", str(state), "--baseline", baseline,
        "--migration-boundary", "v2.12.1418",
        "--migration-reference", "docs/private-fork/upstream-1363-1408-port-manifest.md",
    )
    assert completed.returncode == 0, completed.stderr


def test_init_records_explicit_baseline_and_honest_preledger_boundary(tmp_path):
    repo, baseline, _first, _second = _repo(tmp_path)
    state = tmp_path / "state/upstream.json"

    _initialize(repo, state, baseline)

    ledger = json.loads(state.read_text(encoding="utf-8"))
    assert ledger["schema_version"] == 1
    assert ledger["checkpoint"] == baseline
    assert ledger["entries"] == []
    assert ledger["migration"] == {
        "boundary": "v2.12.1418",
        "references": ["docs/private-fork/upstream-1363-1408-port-manifest.md"],
    }


def test_next_reports_exact_oldest_unresolved_commit(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    completed = _run(repo, "next", "--state", str(state), "--target", second)

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["next"] == {"sha": first, "subject": "first upstream change"}
    assert payload["remaining"] == 2


@pytest.mark.parametrize('invalid', [None, '', 'not-a-cycle', 1])
def test_invalid_supervision_id_is_not_offline(tmp_path, invalid):
    repo, baseline, first, _ = _repo(tmp_path)
    state = tmp_path / 'ledger.json'
    _initialize(repo, state, baseline)
    pin = state.with_suffix('.active-cycle.json')
    pin.write_text(json.dumps({'start': baseline, 'target': first, 'supervision_id': invalid}))
    result = _run(repo, 'record', '--state', str(state), '--target', first, '--sha', first,
                  '--outcome', 'rejected', '--reason', 'excluded', '--assessment', json.dumps(EXCLUDED),
                  '--upstream-version', 'fixture')
    assert result.returncode != 0 and 'supervision_id' in result.stderr
    assert json.loads(state.read_text())['checkpoint'] == baseline
    pin.write_text(json.dumps({'start': baseline, 'target': baseline, 'supervision_id': invalid}))
    result = _run(repo, 'next', '--state', str(state), '--target', baseline)
    assert result.returncode != 0 and 'supervision_id' in result.stderr


def test_record_only_accepts_next_terminal_outcome_and_advances_atomically(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    rejected = _run(repo, "record", "--state", str(state), "--target", second,
                    "--sha", second, "--outcome", "rejected", "--reason", "excluded backend")
    assert rejected.returncode != 0
    assert json.loads(state.read_text(encoding="utf-8"))["checkpoint"] == baseline

    accepted = _run(repo, "record", "--state", str(state), "--target", second,
                    "--sha", first, "--outcome", "ported", "--reason", "compatible fix", "--assessment", json.dumps(FIX),
                    "--private-commit", baseline, "--upstream-version", "v2.12.1419")
    assert accepted.returncode == 0, accepted.stderr
    ledger = json.loads(state.read_text(encoding="utf-8"))
    assert ledger["checkpoint"] == first
    assert ledger["entries"][0]["upstream"] == {"version": "v2.12.1419", "sha": first, "subject": "first upstream change"}
    assert ledger["entries"][0]["private_commits"] == [baseline]
    assert ledger["entries"][0]["outcome"] == "ported"
    assert ledger["entries"][0]["timestamp"].endswith("Z")


def test_record_rejects_deferred_unknown_sha_and_missing_required_details(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    cases = (
        ("--sha", first, "--outcome", "deferred", "--reason", "wait"),
        ("--sha", "b" * 40, "--outcome", "rejected", "--reason", "unknown"),
        ("--sha", first, "--outcome", "rejected"),
        ("--sha", first, "--outcome", "amended", "--reason", "private overlap"),
    )
    for case in cases:
        completed = _run(repo, "record", "--state", str(state), "--target", second, *case)
        assert completed.returncode != 0
        assert json.loads(state.read_text(encoding="utf-8"))["checkpoint"] == baseline


def test_record_rejects_a_private_commit_sha_missing_from_the_private_repo(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    completed = _run(
        repo, "record", "--state", str(state), "--target", second,
        "--sha", first, "--outcome", "ported", "--reason", "compatible fix", "--assessment", json.dumps(FIX),
        "--private-commit", "a" * 40, "--upstream-version", "v2.12.1419",
    )

    assert completed.returncode != 0
    assert "private commit" in completed.stderr.lower()
    assert json.loads(state.read_text(encoding="utf-8"))["checkpoint"] == baseline


def test_record_requires_private_commits_from_the_intended_private_ref(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    _git(repo, "switch", "-q", "feature/shared-logical-evs")
    private_commit = _commit(repo, 3, "private port")
    _git(repo, "switch", "-q", "-c", "unrelated", baseline)
    unrelated_commit = _commit(repo, 4, "unrelated local change")

    for invalid_commit in (first, unrelated_commit):
        completed = _run(
            repo, "record", "--state", str(state), "--target", second,
            "--sha", first, "--outcome", "ported", "--reason", "compatible fix", "--assessment", json.dumps(FIX),
            "--private-commit", invalid_commit, "--upstream-version", "v2.12.1419",
        )
        assert completed.returncode != 0
        assert "private ref" in completed.stderr.lower()
        assert json.loads(state.read_text(encoding="utf-8"))["checkpoint"] == baseline

    accepted = _run(
        repo, "record", "--state", str(state), "--target", second,
        "--sha", first, "--outcome", "ported", "--reason", "compatible fix", "--assessment", json.dumps(FIX),
        "--private-commit", private_commit, "--private-ref", "feature/shared-logical-evs",
        "--upstream-version", "v2.12.1419",
    )

    assert accepted.returncode == 0, accepted.stderr
    assert json.loads(state.read_text(encoding="utf-8"))["entries"][0]["private_commits"] == [private_commit]


def test_record_rejects_private_ref_object_expressions_even_when_they_reach_the_private_commit(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)

    _git(repo, "switch", "-q", "feature/shared-logical-evs")
    private_commit = _commit(repo, 3, "private port")

    for private_ref in (private_commit, "HEAD"):
        completed = _run(
            repo, "record", "--state", str(state), "--target", second,
            "--sha", first, "--outcome", "ported", "--reason", "compatible fix", "--assessment", json.dumps(FIX),
            "--private-commit", private_commit, "--private-ref", private_ref,
            "--upstream-version", "v2.12.1419",
        )
        assert completed.returncode != 0
        assert "named private ref" in completed.stderr.lower()
        assert json.loads(state.read_text(encoding="utf-8"))["checkpoint"] == baseline


def test_record_without_private_commits_does_not_require_a_private_ref(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    _initialize(repo, state, baseline)
    _git(repo, "branch", "-D", "feature/shared-logical-evs")

    completed = _run(
        repo, "record", "--state", str(state), "--target", second,
        "--sha", first, "--outcome", "rejected", "--reason", "excluded backend", "--assessment", json.dumps(EXCLUDED),
        "--upstream-version", "v2.12.1419",
    )

    assert completed.returncode == 0, completed.stderr


def test_summary_is_cron_usable_and_migration_requires_matching_legacy_checkpoint(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "state.json"
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"last_reviewed_upstream": baseline}), encoding="utf-8")

    migrated = _run(repo, "migrate", "--state", str(state), "--legacy-state", str(legacy),
                    "--baseline", baseline, "--migration-boundary", "v2.12.1418",
                    "--migration-reference", "pre-ledger history only")
    assert migrated.returncode == 0, migrated.stderr
    assert json.loads(legacy.read_text(encoding="utf-8")) == {"last_reviewed_upstream": baseline}

    summary = _run(repo, "summary", "--state", str(state), "--target", second)
    assert summary.returncode == 0, summary.stderr
    payload = json.loads(summary.stdout)
    assert payload["checkpoint"] == baseline
    assert payload["next"] == {"sha": first, "subject": "first upstream change"}
    assert payload["pending_count"] == 2
    assert payload["outcomes"] == {"ported": 0, "amended": 0, "rejected": 0, "admin/no-port": 0}


def test_migration_uses_a_distinct_ledger_output_and_preserves_legacy_upstream_state(tmp_path):
    repo, baseline, _first, _second = _repo(tmp_path)
    legacy = tmp_path / "state/upstream.json"
    ledger_state = tmp_path / "state/maintainer_ledger.json"
    legacy_payload = {"last_reviewed_upstream": baseline}
    legacy.parent.mkdir()
    legacy.write_text(json.dumps(legacy_payload), encoding="utf-8")

    migrated = _run(
        repo, "migrate", "--state", str(ledger_state), "--legacy-state", str(legacy),
        "--baseline", baseline, "--migration-boundary", "v2.12.1418",
        "--migration-reference", "pre-ledger history only",
    )

    assert migrated.returncode == 0, migrated.stderr
    assert ledger_state != legacy
    assert json.loads(legacy.read_text(encoding="utf-8")) == legacy_payload
    assert json.loads(ledger_state.read_text(encoding="utf-8"))["checkpoint"] == baseline


def test_migration_accepts_server_legacy_upstream_metadata_and_uses_its_sha(tmp_path):
    repo, baseline, _first, _second = _repo(tmp_path)
    legacy = tmp_path / "state/upstream.json"
    ledger_state = tmp_path / "state/maintainer_ledger.json"
    legacy_payload = {
        "last_reviewed_upstream": {
            "sha": baseline,
            "tag": "v2.12.1418",
            "tag_sha": "a" * 40,
        }
    }
    legacy.parent.mkdir()
    legacy.write_text(json.dumps(legacy_payload), encoding="utf-8")

    migrated = _run(
        repo, "migrate", "--state", str(ledger_state), "--legacy-state", str(legacy),
        "--baseline", baseline, "--migration-boundary", "v2.12.1418",
        "--migration-reference", "pre-ledger history only",
    )

    assert migrated.returncode == 0, migrated.stderr
    assert json.loads(legacy.read_text(encoding="utf-8")) == legacy_payload
    assert json.loads(ledger_state.read_text(encoding="utf-8"))["checkpoint"] == baseline


def test_migration_rejects_malformed_server_legacy_upstream_metadata(tmp_path):
    repo, baseline, _first, _second = _repo(tmp_path)

    for malformed_metadata in ({}, {"sha": None}, {"sha": 1}, {"sha": ""}):
        legacy = tmp_path / "legacy.json"
        ledger_state = tmp_path / "ledger.json"
        legacy.write_text(
            json.dumps({"last_reviewed_upstream": malformed_metadata}), encoding="utf-8"
        )

        migrated = _run(
            repo, "migrate", "--state", str(ledger_state), "--legacy-state", str(legacy),
            "--baseline", baseline, "--migration-boundary", "v2.12.1418",
            "--migration-reference", "pre-ledger history only",
        )

        assert migrated.returncode != 0
        assert "legacy state must contain last_reviewed_upstream" in migrated.stderr
        assert not ledger_state.exists()


def test_merge_siblings_are_recorded_once_without_replaying_a_checkpoint(tmp_path):
    repo, baseline, first, second = _repo(tmp_path)
    trunk = _git(repo, "branch", "--show-current")
    _git(repo, "switch", "-q", "-c", "side", second)
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-m", "side change")
    side = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", trunk)
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-m", "main change")
    main = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "--no-ff", "side", "-m", "merge side")
    target = _git(repo, "rev-parse", "HEAD")
    state = tmp_path / "ledger.json"
    _initialize(repo, state, baseline)

    recorded = []
    for _ in range(5):
        payload = json.loads(_run(repo, "next", "--state", str(state), "--target", target).stdout)
        sha = payload["next"]["sha"]
        assert sha not in recorded
        result = _run(repo, "record", "--state", str(state), "--target", target,
                      "--sha", sha, "--outcome", "rejected", "--reason", "fixture",
                      "--assessment", json.dumps(EXCLUDED), "--upstream-version", "v-test")
        assert result.returncode == 0, result.stderr
        recorded.append(sha)
    assert set(recorded) == {first, second, side, main, target}
    # A previously migrated schema-v1 ledger omitted the explicit baseline.
    legacy = json.loads(state.read_text(encoding="utf-8"))
    legacy.pop("baseline")
    state.write_text(json.dumps(legacy), encoding="utf-8")
    complete = _run(repo, "summary", "--state", str(state), "--target", target)
    assert complete.returncode == 0, complete.stderr
    assert json.loads(complete.stdout)["pending_count"] == 0


@pytest.mark.parametrize("kind", ["feature", "enhancement", "refactor", "security", "compatibility"])
def test_mixed_improvement_needs_benefit_not_a_bug(tmp_path, kind):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "ledger.json"
    _initialize(repo, state, baseline)
    item = {**FIX, "kind": kind, "benefit": "Separate reusable dispatch validation"}
    del item["cause"]
    cmd = _run(repo, "record", "--state", str(state), "--target", second, "--sha", first,
               "--outcome", "amended", "--private-commit", baseline, "--reason", "Only common logic",
               "--upstream-version", "fixture", "--assessment", json.dumps(item),
               "--assessment", json.dumps(EXCLUDED))
    assert cmd.returncode == 0, cmd.stderr
    assert json.loads(state.read_text())["entries"][0]["assessments"] == [item, EXCLUDED]


@pytest.mark.parametrize("row", [None, "bad JSON", "[]", {**FIX, "cause": ""}, {**FIX, "evidence": "TBD"},
                                 {**FIX, "fork": None}, {**FIX, "kind": "enhancement"},
                                 {**EXCLUDED, "action": "adopt"}, {**EXCLUDED, "scope": "inactive"},
                                 EXCLUDED, {**FIX, "action": "adapt"}])
def test_unjustified_or_inconsistent_port_cannot_advance(tmp_path, row):
    repo, baseline, first, second = _repo(tmp_path)
    state = tmp_path / "ledger.json"
    _initialize(repo, state, baseline)
    before = state.read_bytes()
    extra = [] if row is None else ["--assessment", row if isinstance(row, str) else json.dumps(row)]
    cmd = _run(repo, "record", "--state", str(state), "--target", second, "--sha", first,
               "--outcome", "ported", "--private-commit", baseline, "--reason", "Reason alone",
               "--upstream-version", "fixture", *extra)
    assert cmd.returncode != 0 and "Traceback" not in cmd.stderr
    assert state.read_bytes() == before
