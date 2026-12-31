"""Regression tests for manual force-mode duration options."""

from pathlib import Path
import ast
import asyncio
import logging
import math
import runpy
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _const_duration_values() -> list[int]:
    tree = ast.parse((ROOT / "custom_components/power_sync/const.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "DISCHARGE_DURATIONS":
                    return ast.literal_eval(node.value)
    raise AssertionError("DISCHARGE_DURATIONS not found")


def test_force_mode_durations_accept_mobile_quarter_hour_values():
    durations = _const_duration_values()
    assert durations == [5, 10, *range(15, 241, 15)]
    assert 195 in durations

def _helpers():
    return runpy.run_path(str(ROOT / "custom_components/power_sync/force_discharge_duration.py"))


@pytest.mark.parametrize("value", [1, "7", 240, 255, 360, "421", 720, 1440, 30.0])
def test_custom_whole_minutes_are_not_replaced_with_default(value):
    assert _helpers()["validate_discharge_duration"](value) == int(value)


@pytest.mark.parametrize("value", [None, True, False, "", "invalid", "NaN", float("inf"),
                                  float("-inf"), 0, -1, 1.5, "1.5", 1441, 10**1000])
def test_invalid_duration_is_rejected(value):
    with pytest.raises(ValueError):
        _helpers()["validate_discharge_duration"](value)


def test_custom_value_is_persisted_separately_from_presets():
    resolve = _helpers()["selected_discharge_duration"]
    assert resolve("Custom", {"force_discharge_custom_duration": 421}) == 421
    assert resolve("195", {"force_discharge_custom_duration": 421}) == 195
    with pytest.raises(ValueError):
        resolve("Custom", {"force_discharge_custom_duration": "NaN"})


def _service_runtime(mode="discharge"):
    path = ROOT / "custom_components/power_sync/__init__.py"
    tree = ast.parse(path.read_text())
    handler = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == f"handle_force_{mode}")
    response = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_force_command_response")

    class RemoveImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return ast.copy_location(ast.Pass(), node)

    handler = RemoveImports().visit(handler)
    now = datetime(2026, 10, 24, 23, 55, tzinfo=timezone.utc)
    events, timers, snapshots = [], [], []
    state = {"active": False}
    generation = [0]
    entry = SimpleNamespace(entry_id="battery", options={"force_discharge_custom_duration": 421},
                            data={"CONF_SIGENERGY_STATION_ID": "site", "CONF_SIGENERGY_MODBUS_HOST": "fake"})

    class Controller:
        def __init__(self, **kwargs):
            pass

        async def force_discharge(self, **kwargs):
            events.append(("command", kwargs))
            return True

        async def force_charge(self, **kwargs):
            events.append(("command", kwargs))
            return True

        async def disconnect(self):
            pass

    async def local_force(*args):
        return None

    async def persist():
        snapshots.append(dict(state))

    async def service_call(*args, **kwargs):
        events.append(("restore", args))

    def timer(hass, callback, expiry):
        timers.append((callback, expiry))
        return lambda: events.append(("cancel", expiry))

    def cancel_all(*args):
        if state.get("cancel_expiry_timer"):
            state.pop("cancel_expiry_timer")()

    namespace: dict[str, Any] = {n.id: n.id for n in ast.walk(handler) if isinstance(n, ast.Name) and n.id.startswith(("CONF_", "BATTERY_SYSTEM_"))}
    hass = SimpleNamespace(data={"power_sync": {"battery": {}}}, services=SimpleNamespace(async_call=service_call))
    namespace.update({
        "Any": Any, "ServiceCall": object, "HomeAssistantError": ValueError,
        "DOMAIN": "power_sync", "DEFAULT_DISCHARGE_DURATION": 30,
        "DISCHARGE_DURATIONS": _const_duration_values(),
        "resolve_manual_force_duration": _helpers()["resolve_manual_force_duration"],
        "SigenergyController": Controller, "hass": hass, "entry": entry,
        "_control_call_source": lambda call: call.data.get("source", "user"),
        "_resolve_force_command_power_w": lambda *args: 1000,
        "_coerce_force_power_w": int, "_monitoring_mode_should_block_control": lambda call: False,
        "_demand_grid_charging_protection_active": lambda: False,
        "active_battery_system": "sigenergy", "local_battery_dispatch_configured": lambda _: False,
        "hold_soc_state": {}, "self_consumption_state": {}, "force_charge_state": {"active": False},
        "force_discharge_state": state, "_try_local_powerwall_force": local_force,
        "_get_tesla_site_configs": lambda *args: [], "_cancel_all_force_timers": cancel_all,
        "_command_generation": generation, "_tesla_reserve_generation": [0],
        "dt_util": SimpleNamespace(utcnow=lambda: now, now=lambda: now), "timedelta": timedelta,
        "_LOGGER": logging.getLogger(__name__), "persist_force_mode_state": persist,
        "async_dispatcher_send": lambda *args: events.append(("status", args[-1])),
        "async_track_point_in_utc_time": timer, "SERVICE_RESTORE_NORMAL": "restore_normal",
    })
    if mode == "charge":
        namespace.update(force_charge_state=state, force_discharge_state={"active": False},
                         _local_powerwall_runtime={}, time=SimpleNamespace(time=lambda: now.timestamp()),
                         _try_native_max_charge=local_force)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[response, handler], type_ignores=[])), str(path), "exec"), namespace)
    return namespace, now, events, timers, snapshots


@pytest.mark.parametrize("duration", ["255", "360", "Custom", 1440])
def test_custom_window_crosses_midnight_and_old_timer_cannot_restore_replacement(duration):
    ns, now, events, timers, snapshots = _service_runtime()
    call = SimpleNamespace(data={"duration": duration}, context=SimpleNamespace(user_id="user", parent_id=None))
    asyncio.run(ns["handle_force_discharge"](call))
    minutes = 421 if duration == "Custom" else int(duration)
    assert snapshots[-1]["duration"] == minutes
    assert snapshots[-1]["expires_at"] == now + timedelta(minutes=minutes)
    assert timers[-1][1] == now + timedelta(minutes=minutes)
    assert [e for e in events if e[0] == "command"]
    assert [e for e in events if e[0] == "status"][-1][1]["duration"] == minutes
    old_callback = timers[-1][0]
    asyncio.run(ns["handle_force_discharge"](call))
    assert [e for e in events if e[0] == "cancel"]
    asyncio.run(old_callback(now))
    assert not [e for e in events if e[0] == "restore"]
    asyncio.run(timers[-1][0](timers[-1][1]))
    assert [e for e in events if e[0] == "restore"][-1][1][1] == "restore_normal"


def test_invalid_or_monitoring_duration_has_no_command_or_timer_effect():
    ns, now, events, timers, snapshots = _service_runtime()
    call = SimpleNamespace(data={"duration": 0}, context=SimpleNamespace(user_id="user", parent_id=None))
    with pytest.raises(ValueError):
        asyncio.run(ns["handle_force_discharge"](call))
    assert not events and not timers and not snapshots
    ns["_monitoring_mode_should_block_control"] = lambda _: True
    call.data["duration"] = 421
    asyncio.run(ns["handle_force_discharge"](call))
    assert not events and not timers and not snapshots


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_private_sigenergy_scope_rejects_extended_duration_before_side_effects(mode):
    """Private restriction: extended manual control must not reach other vendors."""
    ns, _, events, timers, snapshots = _service_runtime(mode)
    ns["entry"].data.clear()
    call = SimpleNamespace(data={"duration": "Custom"}, context=SimpleNamespace(user_id="user", parent_id=None))
    with pytest.raises(ValueError, match="Sigenergy station"):
        asyncio.run(ns[f"handle_force_{mode}"](call))
    assert not events and not timers and not snapshots

def test_duration_entities_preserve_saved_choices_and_custom_number_after_reload(monkeypatch):
    select_path = ROOT / "custom_components/power_sync/select.py"
    tree = ast.parse(select_path.read_text())
    duration_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PowerSyncDurationSelect")
    setup = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup_entry")
    setup.body = [n for n in setup.body if not isinstance(n, ast.ImportFrom)]
    entry = SimpleNamespace(entry_id="battery", domain="power_sync", options={"force_discharge_duration": "195"}, data={"sigenergy_station_id": "configured"})
    registry = SimpleNamespace(async_get_entity_id=lambda *args: None)
    def update(current, *, options):
        current.options = options
    hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_get_entry=lambda _: entry, async_update_entry=update))

    class Select:
        @property
        def options(self):
            return self._attr_options
        def async_write_ha_state(self):
            pass

    ns: dict[str, Any] = {"Any": Any, "SelectEntity": Select, "ConfigEntry": object, "HomeAssistant": object,
          "AddEntitiesCallback": object, "DEFAULT_DISCHARGE_DURATION": 30,
          "DISCHARGE_DURATIONS": _const_duration_values(), "FORCE_DISCHARGE_DURATIONS": [*_const_duration_values(), *range(255, 361, 15)],
          "CUSTOM_DISCHARGE_DURATION": "Custom", "DOMAIN": "power_sync", "er": SimpleNamespace(async_get=lambda _: registry),
          "CONF_FORCE_CHARGE_DURATION": "force_charge_duration", "CONF_FORCE_DISCHARGE_DURATION": "force_discharge_duration",
          "CONF_HOLD_SELF_DURATION": "hold_self_duration", "CONF_SIGENERGY_STATION_ID": "sigenergy_station_id", "CONF_TESLA_ENERGY_SITE_ID": "tesla_site"}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[duration_class, setup], type_ignores=[])), str(select_path), "exec"), ns)
    entities = []
    asyncio.run(ns["async_setup_entry"](hass, entry, entities.extend))
    charge, discharge, hold = entities
    for entity in entities:
        entity.hass = hass
    assert charge.options == hold.options == [str(x) for x in _const_duration_values()]
    assert discharge.options[-2:] == ["360", "Custom"]
    assert hold.current_option == discharge.current_option == "195"
    asyncio.run(discharge.async_select_option("Custom"))
    assert hold.current_option == "195" and charge.current_option == "30"
    assert hass.data["power_sync"]["battery"]["_skip_reload"]

    number_path = ROOT / "custom_components/power_sync/number.py"
    number_class = next(n for n in ast.parse(number_path.read_text()).body if isinstance(n, ast.ClassDef) and n.name == "ForceDischargeCustomDurationNumber")
    ns.update(_helpers())
    ns.update({"NumberEntity": Select, "NumberMode": SimpleNamespace(BOX="box")})
    exec(compile(ast.fix_missing_locations(ast.Module(body=[number_class], type_ignores=[])), str(number_path), "exec"), ns)
    number = ns["ForceDischargeCustomDurationNumber"](hass, entry)
    asyncio.run(number.async_set_native_value(421))
    reloaded = ns["ForceDischargeCustomDurationNumber"](hass, entry)
    assert reloaded.native_value == 421
    hass.data["power_sync"]["battery"].pop("_skip_reload")
    asyncio.run(reloaded.async_set_native_value(421))
    assert "_skip_reload" not in hass.data["power_sync"]["battery"]
    with pytest.raises(ValueError):
        asyncio.run(number.async_set_native_value(float("nan")))
    assert reloaded.native_value == 421

    # Replay the dashboard's writes through the actual select entities and
    # check that both manual HA switches use the new defaults at dispatch.
    switch_path = ROOT / "custom_components/power_sync/switch.py"
    switch_tree = ast.parse(switch_path.read_text())
    switch_helpers = [n for n in switch_tree.body if isinstance(n, ast.FunctionDef)
                      and n.name in {"_coerce_duration", "_selected_duration", "_selected_force_power_w", "_state_float"}]
    turn_on_methods = []
    for mode in ("Charge", "Discharge"):
        cls = next(n for n in switch_tree.body if isinstance(n, ast.ClassDef) and n.name == f"Force{mode}Switch")
        method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_turn_on")
        method.name = f"turn_on_{mode.lower()}"
        turn_on_methods.append(method)
    package = ModuleType("_power_sync_duration_test")
    package.__path__ = [str(switch_path.parent)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    ns.update(__package__=package.__name__, _LOGGER=logging.getLogger(__name__))
    exec(compile(ast.Module(body=[*switch_helpers, *turn_on_methods], type_ignores=[]), str(switch_path), "exec"), ns)
    writes = []

    async def call_service(domain, service, data, *, blocking):
        writes.append((domain, service, data, blocking))

    hass.states = {}
    hass.services = SimpleNamespace(async_call=call_service)
    asyncio.run(discharge.async_select_option("120"))
    asyncio.run(charge.async_select_option("120"))
    switch = SimpleNamespace(hass=hass, _entry=entry, _duration_minutes=30)
    asyncio.run(ns["turn_on_charge"](switch))
    asyncio.run(ns["turn_on_discharge"](switch))
    assert writes == [
        ("power_sync", service, {"source": "user", "duration": 120}, True)
        for service in ("force_charge", "force_discharge")
    ]
    assert hold.current_option == "195" and reloaded.native_value == 421


@pytest.mark.parametrize("value", ["7", 1, 421, 1440])
def test_manual_charge_accepts_exact_custom_minutes(value):
    resolve = _helpers()["resolve_manual_force_duration"]
    assert resolve({"duration": value}, {}, "Australia/Brisbane") == int(value)


@pytest.mark.parametrize("data", [{"duration": 7, "until": "18:30"}, {"until": "24:00"},
                                  {"until": "9:00"}, {"until": ""}, {"until": None}])
def test_manual_until_rejects_ambiguous_or_invalid_input(data):
    with pytest.raises(ValueError):
        _helpers()["resolve_manual_force_duration"](data, {}, "Australia/Brisbane")


@pytest.mark.parametrize("zone,now,until,expected", [
    ("Australia/Brisbane", "2026-10-31T08:00:20+00:00", "18:30", 30),
    ("Australia/Brisbane", "2026-10-31T13:50:00+00:00", "00:10", 20),
    ("Australia/Brisbane", "2026-10-31T08:30:00+00:00", "18:30", 1440),
    ("America/New_York", "2026-11-01T05:45:00+00:00", "01:30", 45),
    ("America/New_York", "2026-03-08T06:00:00+00:00", "03:30", 90),
    ("America/New_York", "2026-03-08T07:00:00+00:00", "02:30", 1410),
])
def test_until_uses_ha_timezone_next_valid_occurrence_and_elapsed_minutes(zone, now, until, expected):
    assert _helpers()["resolve_manual_force_duration"](
        {"until": until}, {}, zone, now=datetime.fromisoformat(now),
    ) == expected


def test_until_rejects_next_occurrence_beyond_24_elapsed_hours():
    with pytest.raises(ValueError, match="1440"):
        _helpers()["resolve_manual_force_duration"](
            {"until": "00:00"}, {}, "America/New_York",
            now=datetime.fromisoformat("2026-11-01T04:00:00+00:00"),
        )


def test_manual_charge_service_does_not_substitute_30_minutes():
    ns, now, events, timers, snapshots = _service_runtime("charge")
    call = SimpleNamespace(data={"duration": "7"}, context=SimpleNamespace(user_id="user", parent_id=None))
    asyncio.run(ns["handle_force_charge"](call))
    assert snapshots[-1]["expires_at"] == now + timedelta(minutes=7)
    assert timers[-1][1] == now + timedelta(minutes=7)


@pytest.mark.parametrize("mode", ["charge", "discharge"])
@pytest.mark.parametrize("data", [{"duration": 0}, {"duration": 1.5}, {"duration": True},
                                  {"duration": "NaN"}, {"duration": 1441},
                                  {"duration": 7, "until": "18:30"}, {"until": "25:00"}])
def test_invalid_manual_timing_has_no_state_timer_or_command_effect(mode, data):
    ns, _, events, timers, snapshots = _service_runtime(mode)
    ns["hass"].config = SimpleNamespace(time_zone="Australia/Brisbane")
    call = SimpleNamespace(data=data, context=SimpleNamespace(user_id="user", parent_id=None))
    with pytest.raises(ValueError):
        asyncio.run(ns[f"handle_force_{mode}"](call))
    assert not events and not timers and not snapshots
    assert ns[f"force_{mode}_state"] == {"active": False}


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_until_is_resolved_in_service_before_scheduling_restore(mode):
    ns, now, events, timers, snapshots = _service_runtime(mode)
    ns["hass"].config = SimpleNamespace(time_zone="Australia/Brisbane")
    call = SimpleNamespace(data={"until": "10:02"}, context=SimpleNamespace(user_id="user", parent_id=None))
    asyncio.run(ns[f"handle_force_{mode}"](call))
    assert timers[-1][1] == now + timedelta(minutes=7)
    assert snapshots[-1]["expires_at"] == timers[-1][1]


def test_invalid_sigenergy_discharge_timing_keeps_export_owner_and_existing_timer():
    """No new command may steal 40038 ownership or cancel a live force timer."""
    ns, _, events, timers, snapshots = _service_runtime()
    owner = ns["hass"].data["power_sync"]["battery"]
    owner["sigenergy_export_limit_owner"] = "dc_zero"
    state = ns["force_discharge_state"]
    cancel = lambda: events.append(("cancel", None))
    state.update(active=True, cancel_expiry_timer=cancel, duration=30)
    ns["hass"].config = SimpleNamespace(time_zone="Australia/Brisbane")
    call = SimpleNamespace(data={"duration": 7, "until": "18:30"},
                           context=SimpleNamespace(user_id="user", parent_id=None))
    with pytest.raises(ValueError, match="Choose duration or until"):
        asyncio.run(ns["handle_force_discharge"](call))
    assert owner["sigenergy_export_limit_owner"] == "dc_zero"
    assert state["cancel_expiry_timer"] is cancel and state["duration"] == 30
    assert not events and not timers and not snapshots
