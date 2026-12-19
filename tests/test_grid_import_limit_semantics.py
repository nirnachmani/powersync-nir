"""Explicit site zero is opt-in; a v10 zero and legacy Android zero still clear."""
from __future__ import annotations

import ast
import asyncio
import logging
import math
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from test_battery_export_allowed_slots import _coordinator, opt_module
from test_battery_optimizer_export_guard import battery_optimizer_module


INIT = Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"
KEY = "optimization_max_grid_import_w"
LEGACY = "max_grid_import_w"
LIMIT = "max_grid_import_limit_w"


def _functions(*nodes, **namespace):
    exec(compile(ast.Module(body=list(nodes), type_ignores=[]), str(INIT), "exec"), namespace)
    return namespace


@pytest.mark.parametrize(("data_value", "option_value", "expected_data", "expected_option"), [
    (0, "0.0", None, None),
    (7000, 0, None, None),  # A cleared option shadowed a stale data value.
    (7000, None, None, None),
    (0, 9000, None, 9000),
    (7000, 9000, 7000, 9000),
])
def test_v11_migration_keeps_the_effective_legacy_import_setting(
    data_value, option_value, expected_data, expected_option,
):
    tree = ast.parse(INIT.read_text())
    wanted = {"async_migrate_entry", "_migrate_grid_import_limit_zero_v10"}
    nodes = [node for node in tree.body if getattr(node, "name", None) in wanted]
    entry = SimpleNamespace(version=10, data={KEY: data_value, "keep_data": 1},
                            options={KEY: option_value, "keep_options": 2})
    updates = []

    def update(target, **values):
        updates.append(values)
        for key, value in values.items():
            setattr(target, key, value)

    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    namespace = _functions(
        *nodes, HomeAssistant=Any, ConfigEntry=Any, _LOGGER=logging.getLogger(__name__),
        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W=KEY,
    )
    migrate = namespace["async_migrate_entry"]
    assert asyncio.run(migrate(hass, entry))
    assert entry.version == 11 and len(updates) == 1
    assert entry.data == {"keep_data": 1, **({KEY: expected_data} if expected_data else {})}
    assert entry.options == {"keep_options": 2, **({KEY: expected_option} if expected_option else {})}
    entry.options[KEY] = 0  # A new, intentional zero must survive reload.
    assert asyncio.run(migrate(hass, entry))
    assert len(updates) == 1 and entry.options[KEY] == 0


@pytest.mark.parametrize("loaded", [False, True])
def test_optimizer_http_import_limit_preserves_legacy_and_new_contracts(
    opt_module, battery_optimizer_module, monkeypatch, loaded,
):
    const = sys.modules["power_sync.const"]
    monkeypatch.setattr(const, "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W", KEY)
    monkeypatch.setitem(sys.modules, "power_sync.optimization.ai_summary",
                        SimpleNamespace(ai_summary_settings=lambda *_: {}))
    coordinator = _coordinator(opt_module, "amber")
    coordinator.battery_system = "sigenergy"
    coordinator._enabled = False
    coordinator._optimizer = battery_optimizer_module.BatteryOptimizer()
    coordinator._entry.data.update({
        KEY: 7000, "keep_data": 1, "battery_system": "sigenergy",
        "optimization_native_ac_output_single_hybrid_attested": True,
        "optimization_native_ac_input_limit_w": 4200,
    })
    coordinator._entry.options["keep_options"] = 2
    coordinator.update_config(max_grid_import_w=7000)
    coordinator._config.max_charge_w = 7000
    coordinator._last_import_prices = [0.0]
    coordinator.energy_coordinator = SimpleNamespace(data={
        "solar_power": 0.0, "load_power": 1.0, "grid_power": 1.0, "battery_power": 0.0,
    })
    def battery_command_w():
        # Exercise the Sigenergy command calculation, not just HTTP readback.
        return coordinator._charge_command_power_w(SimpleNamespace(power_w=7000))

    entry = coordinator._entry
    entry.entry_id = coordinator.entry_id
    updates = []

    def update(target, **values):
        updates.append(values)
        for name, value in values.items():
            setattr(target, name, value)

    runtime = {"optimization_coordinator": coordinator} if loaded else {}
    hass = SimpleNamespace(
        data={"power_sync": {entry.entry_id: runtime}},
        config_entries=SimpleNamespace(async_entries=lambda _domain: [entry], async_update_entry=update),
    )
    coordinator.hass = hass
    tree = ast.parse(INIT.read_text())
    view = next(node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == "OptimizationSettingsView")
    post = next(node for node in view.body if getattr(node, "name", None) == "post")
    get = next(node for node in view.body if getattr(node, "name", None) == "get")
    api_constants = runpy.run_path(str(INIT.with_name("const.py")), run_name="power_sync.test_const")
    namespace = _functions(
        post, get, **{key: value for key, value in (vars(opt_module) | api_constants).items()
                     if key.startswith(("CONF_", "DEFAULT_", "BATTERY_"))},
        __package__="power_sync", DOMAIN="power_sync", asyncio=asyncio,
        _LOGGER=logging.getLogger(__name__), math=math,
        _optimization_ai_settings=lambda *_: {}, _optimizer_settings_groups=lambda *_: [],
        battery_specs_source_by_field=lambda *_: {}, optimizer_settings_schema=lambda *_: {},
        normalize_grid_charge_blackout_windows=opt_module.normalize_grid_charge_blackout_windows,
        parse_cost_neutral_daily_target=opt_module.parse_cost_neutral_daily_target,
        split_optimizer_reserve_values=lambda **kw: (kw["configured_reserve"], None),
        web=SimpleNamespace(Request=Any, Response=Any, json_response=lambda body, status=200: (body, status)),
    )
    view = SimpleNamespace(_hass=hass)

    def send(payload):
        async def request_json():
            return payload

        return asyncio.run(namespace["post"](view, SimpleNamespace(json=request_json)))

    def read_saved_limit():
        # Read the persisted settings path even when the POST used the coordinator.
        running = runtime.pop("optimization_coordinator", None)
        try:
            body, status = asyncio.run(namespace["get"](view, None))
        finally:
            if running is not None:
                runtime["optimization_coordinator"] = running
        assert body["success"] and status == 200
        return body["config"][LEGACY], body["config"][LIMIT]

    for value in (-1, True, "NaN", "Infinity", 0.5):
        body, status = send({LIMIT: value, "enabled": True})
        assert status == 400 and not body["success"] and not updates
    assert send({LEGACY: 9000, LIMIT: 0})[0]["success"]
    assert entry.options[KEY] == 0
    assert read_saved_limit() == (0, 0)
    if loaded:
        assert coordinator._config.max_grid_import_w == coordinator._optimizer.max_grid_import_w == 0
        assert battery_command_w() == 0
    assert send({"max_grid_export_w": 0})[0]["success"]
    assert entry.options[KEY] == 0
    assert send({LIMIT: None})[0]["success"]
    assert KEY not in entry.options and KEY not in entry.data
    assert read_saved_limit() == (0, None)
    assert send({LEGACY: 8000})[0]["success"]
    assert entry.options[KEY] == 8000
    assert read_saved_limit() == (8000, 8000)
    assert send({LEGACY: 0})[0]["success"]
    assert KEY not in entry.options and KEY not in entry.data
    assert entry.data["keep_data"] == 1 and entry.options["keep_options"] == 2
    if loaded:
        assert coordinator._config.max_grid_import_w is coordinator._optimizer.max_grid_import_w is None
        assert battery_command_w() == 4200

    for clear in ({LIMIT: None}, {LEGACY: 0}):
        assert send({LEGACY: 2000})[0]["success"]
        if loaded:
            assert battery_command_w() == 1000
        assert send(clear)[0]["success"]
        assert read_saved_limit() == (0, None)
        if loaded:
            assert coordinator._config.max_grid_import_w is None
            assert battery_command_w() == 4200


def test_zero_setting_retires_cached_plan_and_blocks_queued_force_charge(opt_module):
    coordinator = _coordinator(opt_module, "amber")
    coordinator._enabled = True
    pending_replans = []
    coordinator._schedule_settings_reoptimization = lambda: pending_replans.append(True)
    coordinator._current_schedule = object()
    coordinator._adopted_smart_handover = {"ev": object()}
    entry = coordinator._entry
    entry.entry_id = coordinator.entry_id
    hass = coordinator.hass
    hass.data["power_sync"] = {entry.entry_id: {"optimization_coordinator": coordinator}}
    coordinator.update_config(max_grid_import_limit_w=0)
    assert coordinator._current_schedule is None and coordinator._adopted_smart_handover == {}
    assert pending_replans == [True]

    handler = next(node for node in ast.walk(ast.parse(INIT.read_text()))
                   if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_force_charge")
    namespace = _functions(
        handler, __package__="power_sync", ServiceCall=Any, hass=hass, entry=entry,
        DOMAIN="power_sync", HomeAssistantError=RuntimeError,
        _control_call_source=lambda call: call.source,
    )
    # No force state, timer or hardware dependencies are injected: this must
    # reject before reaching any of them, not record a successful zero command.
    with pytest.raises(RuntimeError, match="zero grid import limit"):
        asyncio.run(namespace["handle_force_charge"](SimpleNamespace(source="optimizer")))
