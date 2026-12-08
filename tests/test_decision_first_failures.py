"""Exercise the actual decision guards with controlled detached site state."""
import ast
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'custom_components/power_sync'


def extracted(path, fn, namespace, *, strip_imports=False):
    tree = ast.parse((ROOT / path).read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fn)
    if strip_imports:
        for parent in ast.walk(node):
            if isinstance(getattr(parent, 'body', None), list):
                parent.body = [n for n in parent.body if not isinstance(n, ast.ImportFrom)]
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[fn]


@pytest.mark.parametrize('allocation, result, reason', [(None, None, 'allocation_generation_mismatch'), (0, 0.0, None), (2219, 2.219, None)])
def test_smart_lookup_explains_missing_allocation_without_calling_zero_missing(allocation, result, reason):
    notes = []
    now = datetime.now(timezone.utc)
    action = NS(timestamp=now)
    profile = 'shared_ev_profile_a'
    opt = NS(_enabled=True, _get_current_action=lambda: action, _config=NS(interval_minutes=5),
             _current_schedule=NS(actions=[action], last_updated=now),
             _last_ev_charge_schedule_updated=now if allocation is not None else None,
             _last_ev_charge_by_vehicle_w={profile: [allocation]}, _last_diagnostic_plan_trace_id='a'*32)
    entry = NS(entry_id='entry')
    hass = NS(data={'power_sync': {'entry': {'optimization_coordinator': opt}}})
    import math
    lookup = extracted('automations/actions.py', '_optimizer_ev_slot', dict(
        DOMAIN='power_sync', binding_for_entry=lambda _: None, canonical_shared_loadpoint_id=lambda *_: None,
        _LOGGER=NS(debug=lambda *_: None), getattr=getattr, math=math, dt_util=NS(now=lambda: now),
        _diagnostic_iso=lambda v: v.isoformat() if v else None,
        _trace_ev_check=lambda *_a, **kw: notes.append((_a[-1], kw)),
    ), strip_imports=True)
    slot = lookup(hass, entry, profile, {'owner_mode': 'smart_schedule'})
    assert (slot[3] if slot is not None else None) == result
    if reason:
        assert [n[0] for n in notes] == [reason]
        assert notes[0][1]['trigger_plan_trace_id'] == 'a'*32
    else:
        assert not notes


@pytest.mark.parametrize('same_request, recent, in_slot, reason', [
    (False, True, True, 'request_replaced'), (True, False, True, 'request_stale'),
    (True, True, False, 'not_first_slot'),
])
def test_opportunity_reports_first_missing_authority(same_request, recent, in_slot, reason):
    now = datetime.now(timezone.utc)
    req = {'decided_at': now, 'generation': 'b' * 32}
    opt = NS(_adopted_shared_opportunity={'request': req}, _last_diagnostic_plan_trace_id='a' * 32)
    hass = NS(data={'power_sync': {'entry': {'optimization_coordinator': opt,
                '_shared_opportunity_request': req if same_request else req.copy()}}})
    notes = []
    guard = extracted('automations/actions.py', '_shared_opportunity_handover_adopted', dict(
        DOMAIN='power_sync', dt_util=NS(now=lambda: now), _shared_smart_intent=lambda *_: False,
        opportunity_is_recent=lambda *_, **kw: recent, opportunity_is_in_first_slot=lambda *_, **kw: in_slot,
        _diagnostic_iso=lambda at: at.isoformat() if at else None,
        _trace_ev_check=lambda *args, **evidence: notes.append((args[-1], evidence)),
    ), strip_imports=True)
    assert not guard(hass, NS(entry_id='entry'), 'sigenergy', {'_opportunity_generation': 'b' * 32})
    assert [name for name, _ in notes] == [reason]
    assert notes[0][1]['trigger_plan_trace_id'] == 'a' * 32
