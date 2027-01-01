"""Tests for the portable maintainer skill bootstrap script and source skill."""

from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts/private-fork/install_maintainer_skill.sh"
SOURCE_SKILL = ROOT / "docs/private-fork/hermes-skill/powersync-private-updates/SKILL.md"


def _run_installer(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(INSTALLER), *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_installer_refuses_a_missing_destination_argument():
    completed = _run_installer()

    assert completed.returncode != 0
    assert "Usage:" in completed.stderr


def test_installer_refuses_a_destination_that_is_not_maintainer_profile(tmp_path):
    wrong_profile = tmp_path / "other-profile"
    wrong_profile.mkdir()

    completed = _run_installer(str(wrong_profile))

    assert completed.returncode != 0
    assert "powersync-maintainer" in completed.stderr
    assert not (wrong_profile / "skills").exists()


def test_installer_refuses_the_default_profile_home(tmp_path):
    default_profile = tmp_path / ".hermes"
    default_profile.mkdir()

    completed = _run_installer(str(default_profile))

    assert completed.returncode != 0
    assert "powersync-maintainer" in completed.stderr
    assert not (default_profile / "skills").exists()


def test_installer_copies_skill_only_to_explicit_maintainer_profile(tmp_path):
    maintainer_profile = tmp_path / "powersync-maintainer"
    maintainer_profile.mkdir()

    completed = _run_installer(str(maintainer_profile))

    installed_skill = maintainer_profile / "skills/powersync-private-updates/SKILL.md"
    assert completed.returncode == 0, completed.stderr
    assert installed_skill.read_text(encoding="utf-8") == SOURCE_SKILL.read_text(encoding="utf-8")
    for helper in ("maintainer_progress.py", "maintainer_catchup_monitor.py", "maintainer_completion.py", "maintainer_supervisor.py"):
        assert (maintainer_profile / "scripts" / helper).read_bytes() == (INSTALLER.parent / helper).read_bytes()
    assert not (maintainer_profile / "cron").exists()


def test_installer_copies_the_linked_cycle_evidence_reference(tmp_path):
    maintainer_profile = tmp_path / "powersync-maintainer"
    maintainer_profile.mkdir()
    completed = _run_installer(str(maintainer_profile))
    reference = Path("references/cycle-evidence.md")
    installed = maintainer_profile / "skills/powersync-private-updates" / reference

    assert completed.returncode == 0, completed.stderr
    assert installed.is_file()
    assert installed.read_bytes() == (SOURCE_SKILL.parent / reference).read_bytes()


def test_completion_email_is_separate_from_the_local_audit():
    skill = SOURCE_SKILL.read_text(encoding="utf-8")
    report = skill.split("## Report\n")[1].split("## Skill synchronisation")[0]
    assert "server maintainer itself sends one plain-text email" in report
    assert "Never paste or attach the audit" in report
    assert "Never schedule a separate sender" in report
    assert "unrelated hardware or unused services" in report
    assert "attach the verified per-commit table" not in report
    reference = (SOURCE_SKILL.parent / "references/cycle-evidence.md").read_text(encoding="utf-8")
    example = reference.split("```text\n")[1].split("```")[0]
    headings = ("What changed", "What we did not implement")
    assert all(h in report and example.count(h) == 1 for h in headings)
    assert example.index(headings[0]) < example.index(headings[1])
    assert not any(label in example for label in ("admin/no-port", "rejected", "amended", "|"))


def test_completion_email_models_each_specific_fork_delta():
    skill = SOURCE_SKILL.read_text(encoding="utf-8")
    report = skill.split("## Report\n")[1].split("## Skill synchronisation")[0]
    assert "exact prior published fork release" in report
    assert "each distinct user-visible implemented behavior" in report
    assert "**Before:**" in report and "**Now:**" in report
    assert "what already worked and what remains unchanged" in report

    reference = (SOURCE_SKILL.parent / "references/cycle-evidence.md").read_text(encoding="utf-8")
    example = reference.split("```text\n")[1].split("```")[0]
    changes = example.split("What changed\n", 1)[1].split("What we did not implement", 1)[0]
    entries = changes.strip().split("\n\n")
    assert len(entries) >= 2
    for entry in entries:
        title, before, now = entry.splitlines()
        assert title.strip()
        assert before.startswith("Before: ") and now.startswith("Now: ")


def test_completion_email_requires_context_for_a_reader_without_release_notes():
    skill = SOURCE_SKILL.read_text(encoding="utf-8")
    report = skill.split("## Report\n")[1].split("## Skill synchronisation")[0]
    assert "have not read the release notes or previous emails" in report
    assert "name the screen, mode or automatic trigger" in report
    assert "Separate what is shown on screen, what is saved, and what actually controls a device" in report
    assert "read each entry on its own" in report

    reference = (SOURCE_SKILL.parent / "references/cycle-evidence.md").read_text(encoding="utf-8")
    preview = reference.split("### Reader check: an EV charging preview\n", 1)[1].split("\n## ", 1)[0]
    assert "preview charging to 90%" in preview and "without saving 90%" in preview
    assert "Two car profiles sharing one physical charger do not count as two chargers" in preview
    assert "does not change your active schedule or start charging" in preview
    assert "covers the whole hour" in preview and "keeps the usual allowance" in preview


def test_skill_requires_separate_authorisation_before_deployment():
    skill = SOURCE_SKILL.read_text(encoding="utf-8").lower()

    assert "deployment" in skill
    assert "separate authorisation" in skill
    assert "never deploy" in skill


def test_skill_distinguishes_failed_release_gate_from_blocked_investigation():
    skill = SOURCE_SKILL.read_text(encoding="utf-8").lower()
    assert "failed gate blocks publication, not investigation" in skill
    assert "never blindly refresh a fingerprint" in skill
    assert "significant user-facing functionality" in skill
    assert "explain a blocker in plain language" in skill
    assert "whether a user decision is actually needed" in skill
    assert "do not delegate" in skill
    assert "pre-existing" in skill
    assert "new regressions caused by the update" in skill
    assert "existing ai explanation providers" in skill
    assert "integrate_candidate.py" not in skill
    assert "before and after every candidate integration" not in skill
    assert "for incompatible changes or failed gates, retain the candidate untouched" not in skill
    assert "specific unresolved fork conflict, failed safety" not in skill


def test_private_fork_runner_includes_maintainer_bootstrap_and_cycle_tests():
    runner = (ROOT / "scripts/private-fork/run_private_tests.sh").read_text(encoding="utf-8")

    assert "tests/test_maintainer_skill_bootstrap.py" in runner
    assert "tests/test_maintainer_cycle.py" in runner
    assert "tests/test_maintainer_cron_installer.py" in runner


def test_fork_review_skill_and_supervisor_keep_scope_and_both_directions():
    skill = SOURCE_SKILL.read_text(encoding="utf-8").lower()
    reference = (SOURCE_SKILL.parent / "references/cycle-evidence.md").read_text(encoding="utf-8")
    rules = (INSTALLER.parent / "maintainer_supervisor.py").read_text(encoding="utf-8").lower()
    for term in ("unnecessary adoption", "unjustified rejection", "paywall", "remote support",
                 "approved", "inactive", "sigenergy", "evac", "security", "refactor"):
        assert term in skill and term in rules
    assert "failure to reproduce is not proof of absence" in skill
    assert "--assessment" in skill and "review_required" in skill
    assert "## Decision evidence and review" in reference
    assert "already covered by fork" in skill and "local history" in skill
