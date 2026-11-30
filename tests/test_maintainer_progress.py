"""Acceptance checkpoints never replace the pinned upstream ledger."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/private-fork/maintainer_progress.py'
TARGET, CHECKPOINT, UPSTREAM = (c * 40 for c in 'abc')
LEDGER = {'target': TARGET, 'checkpoint': CHECKPOINT, 'next': {'sha': UPSTREAM}, 'remaining': 1}


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def setup(tmp_path):
    spec = importlib.util.spec_from_file_location('maintainer_progress', SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    (repo / 'tests').mkdir()
    (repo / 'tests/test_sample.py').write_text('def test_pass():\n    assert True\n\ndef test_fail():\n    assert False\n')
    git(repo, 'add', 'tests')
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
    return module, repo, tmp_path / 'progress'


def test_plan_and_verified_slice_survive_a_new_process(setup):
    m, repo, state = setup
    m.plan(state, LEDGER, ['pricing', 'handoff'], 'Review pricing')
    initial = m.snapshot(state, LEDGER, repo)
    assert initial == {'verified': [], 'next_action': 'Review pricing'}
    m.verify(state, LEDGER, repo, sys.executable, 'pricing', 'Baseline fails current-price assertion', 'Review handoff', ['tests/test_sample.py::test_pass'])
    assert m.snapshot(state, LEDGER, repo) == {'verified': ['pricing'], 'next_action': 'Review handoff'}
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', 'next slice')
    assert m.snapshot(state, LEDGER, repo)['verified'] == ['pricing']
    assert m.snapshot(state, {**LEDGER, 'checkpoint': 'd' * 40}, repo) == {'verified': [], 'next_action': ''}
    assert m.snapshot(state, {**LEDGER, 'target': 'd' * 40}, repo)['verified'] == []
    assert m.snapshot(state, {**LEDGER, 'next': {'sha': 'd' * 40}}, repo)['verified'] == []
    assert m.snapshot(state, {**LEDGER, 'next': None, 'remaining': 0}, repo)['verified'] == []


def test_green_checkpoint_cannot_be_awarded_twice_or_added_to_fixed_plan(setup):
    m, repo, state = setup
    m.plan(state, LEDGER, ['pricing'], 'Review pricing')
    with pytest.raises(ValueError, match='already exists'):
        m.plan(state, LEDGER, ['pricing', 'extra'], 'Rewrite plan')
    args = [state, LEDGER, repo, sys.executable]
    m.verify(*args, 'pricing', 'Baseline passed', 'Review integration', ['tests/test_sample.py::test_pass'])
    for key in ('pricing', 'extra'):
        with pytest.raises(ValueError, match='unverified planned slice'):
            m.verify(*args, key, 'Baseline passed', 'Review integration', ['tests/test_sample.py::test_pass'])


def test_failed_or_missing_tests_and_dirty_tree_do_not_earn_progress(setup):
    m, repo, state = setup
    m.plan(state, LEDGER, ['pricing'], 'Review pricing')
    args = [state, LEDGER, repo, sys.executable, 'pricing', 'Baseline fails', 'Review integration']
    with pytest.raises(ValueError, match='pytest did not pass'):
        m.verify(*args, ['tests/test_sample.py::test_fail'])
    with pytest.raises(ValueError, match='pytest did not pass'):
        m.verify(*args, ['tests/test_sample.py::test_missing'])
    with pytest.raises(ValueError, match='tracked test selector'):
        m.verify(*args, ['--help'])
    (repo / 'tests/test_sample.py').write_text('def test_pass():\n    assert True\n')
    with pytest.raises(ValueError, match='clean tracked candidate'):
        m.verify(*args, ['tests/test_sample.py::test_pass'])
    assert m.snapshot(state, LEDGER, repo)['verified'] == []


def test_missing_evidence_or_rewritten_candidate_does_not_count(setup):
    m, repo, state = setup
    m.plan(state, LEDGER, ['pricing'], 'Review pricing')
    m.verify(state, LEDGER, repo, sys.executable, 'pricing', 'Baseline fails', 'Review integration', ['tests/test_sample.py::test_pass'])
    data = json.loads(next(state.glob('*.json')).read_text())
    evidence = state / data['verified']['pricing']['evidence']
    saved = evidence.read_bytes()
    evidence.write_bytes(b'changed log')
    assert m.snapshot(state, LEDGER, repo)['verified'] == []
    evidence.write_bytes(saved)
    git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--amend', '-qm', 'rewritten')
    assert m.snapshot(state, LEDGER, repo)['verified'] == []
