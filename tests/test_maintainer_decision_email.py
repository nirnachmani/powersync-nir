import importlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from test_maintainer_completion import guard

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/private-fork'))
request_id = importlib.import_module('maintainer_supervisor').request_id


def current():
    return True


def decision(tmp_path):
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'maintainer-decision-email.json').write_text(json.dumps({
        'from': 'alerts@example.com', 'to': 'owner@example.com',
    }))
    return {'status': 'needs_decision', 'request': {
        'cycle_id': 'c' * 32, 'id': 'd' * 16, 'question': 'Keep the limit?',
        'reason': 'There is a material trade-off.',
        'alternatives': [{'option': 'Keep', 'consequence': 'Keeps the limit.'},
                         {'option': 'Replace', 'consequence': 'Changes the limit.'}],
    }}


def test_one_email_per_current_decision(tmp_path):
    calls = []
    record = decision(tmp_path)
    def send(*args, current):
        assert current()
        calls.append(args)
        return '9a69ca0b-8f91-4927-bdc3-caa1dce3a78d'
    assert guard.decision_alert(tmp_path, {'status': 'operational_blocker'}, current=current, send=send)['status'] == 'not_a_decision'
    accepted = guard.decision_alert(tmp_path, record, current=current, send=send)
    assert guard.decision_alert(tmp_path, record, current=current, send=send) == accepted
    assert accepted == {'status': 'accepted', 'provider_id': '9a69ca0b-8f91-4927-bdc3-caa1dce3a78d'}
    assert len(calls) == 1
    assert calls[0][1]['to'] == ['owner@example.com']
    assert record['request']['id'] in calls[0][1]['text'] and 'Keep the limit?' not in calls[0][1]['text']
    record['request']['id'] = 'e' * 16
    assert guard.decision_alert(tmp_path, record, current=current, send=send)['status'] == 'accepted'
    assert len(calls) == 2 and calls[0][2] != calls[1][2]


def test_unconfirmed_email_is_not_resent(tmp_path):
    record = decision(tmp_path)
    def failed(*args, **kwargs):
        raise TimeoutError('private transport detail')
    expected = {'status': 'delivery_unconfirmed', 'error_type': 'TimeoutError'}
    assert guard.decision_alert(tmp_path, record, current=current, send=failed) == expected
    def unexpected(*args, **kwargs):
        raise AssertionError('attempt must not be repeated')
    assert guard.decision_alert(tmp_path, record, current=current, send=unexpected) == expected
    for receipt in (tmp_path / 'state').glob('maintainer-decision-email-*.json'):
        assert 'private transport detail' not in receipt.read_text()


def test_stale_head_during_request_preparation_does_not_consume_alert(tmp_path, monkeypatch):
    record = decision(tmp_path)
    repo = tmp_path / 'repo'
    ledger = tmp_path / 'ledger.json'
    cycle_id = record['request']['cycle_id']
    record['cycle'] = {'id': cycle_id, 'target': 'target', 'repo': str(repo)}
    record['request'].update(checkpoint='at-review', head='candidate-at-review')
    ledger.with_suffix('.active-cycle.json').write_text(json.dumps({'supervision_id': cycle_id, 'target': 'target'}))
    monkeypatch.setattr(guard, 'ledger_next', lambda *args: {'checkpoint': 'at-review'})
    head = ['candidate-at-review']
    monkeypatch.setattr(guard, 'git', lambda *args: head[0])
    def resend_key(profile):
        head[0] = 'changed'
        return 'fixture'
    monkeypatch.setattr(guard, 'resend_key', resend_key)
    calls = []
    def submit(req, timeout):
        calls.append(req)
        return io.BytesIO(b'{"id":"9a69ca0b-8f91-4927-bdc3-caa1dce3a78d"}')
    monkeypatch.setattr(guard, 'build_opener', lambda handler: SimpleNamespace(open=submit))
    def revalidate():
        return guard.decision_is_current(repo, ledger, record)
    status = guard.decision_alert(tmp_path, record, current=revalidate)
    assert status == {'status': 'stale_request'} and calls == []
    record['request']['head'] = 'changed'
    assert guard.decision_alert(tmp_path, record, current=revalidate)['status'] == 'accepted'
    assert len(calls) == 1


def test_route_stat_error_does_not_hide_decision(tmp_path, monkeypatch):
    record = decision(tmp_path)
    def route_denied(path):
        raise PermissionError('fixture')
    monkeypatch.setattr(Path, 'is_file', route_denied)
    result = guard.decision_alert(tmp_path, record, current=current)
    assert result == {'status': 'delivery_unconfirmed', 'error_type': 'PermissionError'}


def test_receipt_write_failures_do_not_retry_or_hide_success(tmp_path, monkeypatch):
    record = decision(tmp_path)
    write = guard.atomic_write
    calls = []
    def send(*args, **kwargs):
        calls.append(args)
        return '9a69ca0b-8f91-4927-bdc3-caa1dce3a78d'
    def flaky(path, text, **kw):
        assert kw['durable']
        if 'accepted' in text:
            raise OSError('fixture')
        return write(path, text, **kw)
    monkeypatch.setattr(guard, 'atomic_write', flaky)
    result = guard.decision_alert(tmp_path, record, current=current, send=send)
    assert result['status'] == 'accepted' and result['receipt_write_failed']
    assert guard.decision_alert(tmp_path, record, current=current, send=send)['status'] == 'attempt_started'
    assert len(calls) == 1


def test_rewording_internal_handoff_does_not_change_request_identity(tmp_path):
    proposal = decision(tmp_path)['request']
    snapshot = {'target': 'target', 'checkpoint': 'checkpoint', 'candidate_head': 'head', 'proposal': proposal}
    initial = request_id(snapshot)
    proposal['next_action'] = 'changed'
    proposal['question'] = '  KEEP    THE Limit?  '
    proposal['alternatives'].reverse()
    assert request_id(snapshot) == initial
    proposal['question'] = 'Choose a new limit?'
    assert request_id(snapshot) != initial


def test_resend_request_uses_pinned_target_and_idempotency_key(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, 'resend_key', lambda profile: 'fixture')
    def submit(req, timeout):
        assert req.full_url == 'https://api.resend.com/emails' and req.get_method() == 'POST'
        assert req.get_header('Idempotency-key') == 'powersync-decision-c-d'
        assert timeout == 20 and json.loads(req.data) == {'sample': 'text'}
        return io.BytesIO(b'{"id":"9a69ca0b-8f91-4927-bdc3-caa1dce3a78d"}')
    monkeypatch.setattr(guard, 'build_opener', lambda handler: SimpleNamespace(open=submit))
    assert guard.send_decision_email(tmp_path, {'sample': 'text'}, 'c-d', current=current) == '9a69ca0b-8f91-4927-bdc3-caa1dce3a78d'
