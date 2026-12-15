"""Force discharge automations respect the export block without touching manual force."""

import ast
import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_price_level_ownership import _FakeConfigEntry, _FakeHass


@pytest.mark.parametrize("stored_in_options", [True, False])
def test_blocked_automation_skips_dispatch_and_failure_push(monkeypatch, stored_in_options):
    actions = importlib.import_module("power_sync.automations.actions")
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.data = {"battery_system": "sigenergy"}
    entry.options = {}
    (entry.options if stored_in_options else entry.data)["optimization_block_battery_export"] = True
    hass.services = SimpleNamespace(async_call=AsyncMock(return_value={"success": True}))
    push = AsyncMock()
    monkeypatch.setattr(actions, "_send_expo_push", push)
    action = {"action_type": "force_discharge", "parameters": {"duration": 30}}
    assert not asyncio.run(actions.execute_actions(hass, entry, [action]))
    hass.services.async_call.assert_not_awaited()
    push.assert_not_awaited()
    entry.options["optimization_block_battery_export"] = False
    assert asyncio.run(actions.execute_actions(hass, entry, [action]))
    assert hass.services.async_call.call_args.args[1] == "force_discharge"


@pytest.mark.parametrize("owner,blocked,reply,expected", [
    ("automation", True, True, True), ("automation", True, False, False),
    ("automation", False, True, False), ("manual", True, True, False),
    ("user", True, True, False), ("optimizer", True, True, False),
])
def test_turning_export_block_on_resumes_only_automation_force(owner, blocked, reply, expected):
    actions = importlib.import_module("power_sync.automations.actions")
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"optimization_block_battery_export": blocked}
    site: dict = hass.data['power_sync'][entry.entry_id]
    site['force_discharge_state'] = {"active": True, "source": owner}
    hass.services = SimpleNamespace(async_call=AsyncMock(return_value={"success": reply}))
    assert asyncio.run(actions.stand_down_automation_discharge_if_export_blocked(hass, entry)) is expected
    if owner == "automation" and blocked:
        hass.services.async_call.assert_awaited_once_with(
            "power_sync", "restore_normal",
            {"entry_id": entry.entry_id, "source": "block_battery_export", "_allow_monitoring_restore": True},
            blocking=True, return_response=True,
        )
    else:
        hass.services.async_call.assert_not_awaited()


def test_options_listener_restores_even_if_settings_write_skips_reload():
    component = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/__init__.py'
    listener = next(node for node in ast.parse(component.read_text()).body
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == '_async_options_update_listener')
    module = ast.Module(body=[listener], type_ignores=[])
    namespace: dict = {'__package__': 'power_sync', 'ConfigEntry': object, 'HomeAssistant': object,
                       'DOMAIN': 'power_sync', '_LOGGER': SimpleNamespace(info=lambda *_: None)}
    exec(compile(module, str(component), 'exec'), namespace)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {'optimization_block_battery_export': True}
    site: dict = hass.data['power_sync'][entry.entry_id]
    site.update(_skip_reload=True, force_discharge_state={'active': True, 'source': 'automation'})
    hass.services = SimpleNamespace(async_call=AsyncMock(return_value={'success': True}))
    asyncio.run(namespace['_async_options_update_listener'](hass, entry))
    hass.services.async_call.assert_awaited_once()
    assert '_skip_reload' not in site


@pytest.mark.parametrize("owner,entry_matches", [("user", True), ("automation", False)])
def test_restore_preflight_rechecks_manual_takeover_and_target_entry(owner, entry_matches):
    component = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/__init__.py'
    restore = next(node for node in ast.walk(ast.parse(component.read_text()))
                   if isinstance(node, ast.AsyncFunctionDef) and node.name == 'handle_restore_normal')
    end = next(i for i, node in enumerate(restore.body) if isinstance(node, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == 'solaredge_restore_coordinator' for t in node.targets))
    restore.body = restore.body[:end]
    module = ast.fix_missing_locations(ast.Module(body=[restore], type_ignores=[]))
    entry = _FakeConfigEntry()
    entry.options = {'optimization_block_battery_export': True}
    namespace: dict = {
        '__package__': 'power_sync', 'ServiceCall': object, 'Any': object,
        '_control_call_source': lambda call: call.data['source'], 'entry': entry,
        'hold_soc_state': {}, 'force_charge_state': {}, 'self_consumption_state': {},
        'force_discharge_state': {'active': True, 'source': owner},
    }
    exec(compile(module, str(component), 'exec'), namespace)
    call = SimpleNamespace(context=None, return_response=True, data={
        'source': 'block_battery_export', 'entry_id': entry.entry_id if entry_matches else 'other',
    })
    assert asyncio.run(namespace['handle_restore_normal'](call)) == {
        'success': False, 'error': 'No matching automation force discharge remains',
    }
