"""Behavioral guards for direct shared Generic and EVAC commands."""

from __future__ import annotations

import asyncio
import ast
import importlib
import inspect
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _install_ha_stubs() -> None:
    ha = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    config_entries = sys.modules.setdefault(
        "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
    )
    helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    event = sys.modules.setdefault("homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event"))
    entity_registry = sys.modules.setdefault(
        "homeassistant.helpers.entity_registry",
        types.ModuleType("homeassistant.helpers.entity_registry"),
    )
    device_registry = sys.modules.setdefault(
        "homeassistant.helpers.device_registry",
        types.ModuleType("homeassistant.helpers.device_registry"),
    )
    util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
    util_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))

    core.HomeAssistant = type("HomeAssistant", (), {})
    config_entries.ConfigEntry = type("ConfigEntry", (), {})
    event.async_track_time_interval = lambda *args, **kwargs: lambda: None
    event.async_track_point_in_time = lambda *args, **kwargs: lambda: None
    entity_registry.async_get = lambda hass: SimpleNamespace(entities={})
    device_registry.async_get = lambda hass: SimpleNamespace(devices={})
    helpers.event = event
    helpers.entity_registry = entity_registry
    helpers.device_registry = device_registry
    vars(util_dt).setdefault("now", lambda: datetime.now(timezone.utc))
    vars(util_dt).setdefault("utcnow", lambda: datetime.now(timezone.utc))
    util.dt = util_dt
    ha.helpers = helpers
    ha.util = util


_install_ha_stubs()
sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

package = types.ModuleType("power_sync")
package.__path__ = [str(COMPONENT_ROOT)]
sys.modules["power_sync"] = package
automations = types.ModuleType("power_sync.automations")
automations.__path__ = [str(COMPONENT_ROOT / "automations")]
sys.modules["power_sync.automations"] = automations
for module_name in (
    "power_sync.const",
    "power_sync.automations.actions",
    "power_sync.automations.shared_loadpoint",
):
    sys.modules.pop(module_name, None)
actions = importlib.import_module("power_sync.automations.actions")
_ACTION_CONST = importlib.import_module("power_sync.const")
ownership = importlib.import_module("power_sync.automations.ev_ownership")


@pytest.fixture(autouse=True)
def _isolate_dynamic_runtime():
    actions._dynamic_ev_state.clear()
    yield
    actions._dynamic_ev_state.clear()


def _attach_stop_store(hass):
    store = SimpleNamespace(_data={}, async_save=AsyncMock())
    hass.data["power_sync"]["entry-1"]["automation_store"] = store
    return store


class _State:
    def __init__(self, state: str) -> None:
        self.state = state
        self.attributes = {}
        self.last_updated = datetime.now(timezone.utc)


def test_discovery_status_view_tracks_the_selected_ev_without_io(monkeypatch):
    path = COMPONENT_ROOT / "__init__.py"
    node, = (node for node in ast.parse(path.read_text()).body
             if isinstance(node, ast.ClassDef) and node.name == "EVSolarDiscoveryView")
    env = {"__name__": "power_sync", "__package__": "power_sync", "DOMAIN": "power_sync",
           "HomeAssistantView": object, "HomeAssistant": object, "ConfigEntry": object,
           "web": SimpleNamespace(json_response=lambda body, headers: (body, headers))}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), env)
    hass, entry = _Hass(), _Entry()
    data = hass.data["power_sync"][entry.entry_id]
    profile = "shared_ev_profile_a"
    state = {"active": True, "params": {"owner_mode": "solar_surplus", "charger_type": "generic",
                                       "active_logical_vehicle_id": profile}}
    data["ev_ownership"] = {"generic_ev": {"owner": "powersync", "owner_mode": "solar_surplus",
                                          "active_profile_id": profile}}
    data["solar_ev_load_probe"] = {"phase": "trial", "vehicle_id": "generic_ev", "state": state,
                                  "deadline": time.monotonic() + 30}
    runtime = importlib.import_module("power_sync.automations.actions")._dynamic_ev_state
    monkeypatch.setitem(runtime, entry.entry_id, {"generic_ev": state})
    view = env["EVSolarDiscoveryView"](hass, entry)
    assert view.requires_auth and view.url == "/api/power_sync/ev/solar_discovery"
    payload, headers = asyncio.run(view.get(None))
    trial, = payload["trials"]
    assert payload["success"] and headers == {"Cache-Control": "no-store"}
    assert (trial["loadpoint_id"], trial["vehicle_id"]) == ("generic_ev", profile)
    hass.states.get("sensor.connected_vehicle").state = "tesla"
    assert asyncio.run(view.get(None))[0] == {"success": True, "trials": []}
    hass.services.async_call.assert_not_called()


class _Hass:
    def __init__(
        self, selector_state: str = "tank", profile_a_soc: str | None = None
    ) -> None:
        states = {
            "sensor.connected_vehicle": _State(selector_state),
            "switch.shared_ev": _State("on"),
        }
        if profile_a_soc is not None:
            states["sensor.tank_soc"] = _State(profile_a_soc)
        states["number.shared_ev_amps"] = _State("6")
        states["number.shared_ev_amps"].attributes = {"min": 6, "max": 32}
        self.states = SimpleNamespace(get=states.get)
        self.services = SimpleNamespace(async_call=AsyncMock())
        self.data = {"power_sync": {"entry-1": {}}}


class _Entry:
    entry_id = "entry-1"
    data = {}
    options = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.shared_ev",
        "generic_charger_amps_entity": "number.shared_ev_amps",
        "generic_charger_power_entity": "sensor.shared_ev_power",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }


def _generic_params() -> dict:
    return {
        "charger_type": "generic",
        "charger_switch_entity": "switch.shared_ev",
        "charger_amps_entity": "number.shared_ev_amps",
    }


@pytest.mark.parametrize("charger_type,loadpoint", [
    ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
])
def test_dynamic_start_refusal_is_local_and_profile_specific(monkeypatch, caplog, charger_type, loadpoint):
    shared_loadpoint = importlib.import_module("power_sync.automations.shared_loadpoint")
    ev_start_refusals = importlib.import_module("power_sync.automations.ev_start_refusals")

    hass, entry = _Hass(selector_state="tesla"), _Entry()
    if charger_type == "sigenergy":
        entry.options = {**entry.options, "generic_charger_enabled": False,
                         "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac"}
    params = {"charger_type": charger_type, "vehicle_id": "shared_ev_profile_a",
              "owner_mode": "smart_schedule"}
    with caplog.at_level("INFO", logger=ev_start_refusals.__name__):
        for _ in range(2):
            assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, params)) is False
    last = ev_start_refusals.latest_start_refusal(hass, entry, params)
    assert last and last["code"] == "profile_not_selected" and last["count"] == 2
    assert sum("EV start not completed" in line for line in caplog.messages) == 1
    assert not ownership.get_ev_last_commands(hass, entry)
    assert ownership.get_ev_ownership(hass, entry, loadpoint)[1] is None
    hass.services.async_call.assert_not_awaited()

    def status():
        result = shared_loadpoint.project_shared_loadpoint_status(
            hass, entry, {"loadpoints": [{"loadpoint_id": loadpoint, "charging": False}]},
        )
        ev_start_refusals.add_start_refusals_to_status(hass, entry, result)
        return result["loadpoints"][0]

    assert "last_refusal" not in status()  # The sibling owns the projected row.
    hass.states.get("sensor.connected_vehicle").state = "tank"
    assert status()["last_refusal"] == last
    assert status()["charging"] is False

    monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic_locked", AsyncMock(return_value=True))
    assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, params)) is True
    assert status()["last_refusal"] == last  # A newer success cannot erase the reason.
    hass.states.get("sensor.connected_vehicle").state = "unavailable"
    assert "last_refusal" not in status()


@pytest.mark.parametrize("charger_type,loadpoint", [
    ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
])
def test_dynamic_start_reports_phase_headroom_refusal(monkeypatch, charger_type, loadpoint):
    refusal_store = importlib.import_module("power_sync.automations.ev_start_refusals")
    hass, entry = _Hass(), _Entry()
    if charger_type == "sigenergy":
        entry.options = {**entry.options, "generic_charger_enabled": False,
                         "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac"}
    monkeypatch.setattr(actions, "_phase_load_management_applies", lambda *_: True)
    monkeypatch.setattr(actions, "_phase_load_managed_target_amps", AsyncMock(return_value=0))
    params = {**_generic_params(), "charger_type": charger_type, "vehicle_id": "shared_ev_profile_a",
              "owner_mode": "scheduled", "dynamic_mode": "battery_target"}

    assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, params)) is False
    hass.services.async_call.assert_not_awaited()
    assert actions._phase_load_managed_target_amps.await_args.args[2] == loadpoint
    assert refusal_store.latest_start_refusal(hass, entry, params)["code"] == "phase_headroom"


@pytest.mark.parametrize("charger_type,loadpoint", [
    ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
])
@pytest.mark.parametrize("grid_w,expected", [(30, 26), (-30, 26), (0, 26), (1000, 21)])
def test_shared_battery_supply_grid_tolerance(monkeypatch, charger_type, loadpoint, grid_w, expected):
    hass, entry = _Hass(), _Entry()
    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value={
        "battery_power": 6500, "grid_power": grid_w, "solar_power": 0,
        "load_power": 300, "ev_power": 6240, "battery_soc": 60,
    }))
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_vehicle_amps", write)
    state = {"active": True, "current_amps": 26, "target_amps": 26,
             "params": {"dynamic_mode": "battery_target", "owner_mode": "scheduled",
                        "charger_type": charger_type, "active_logical_vehicle_id": "shared_ev_profile_a",
                        "target_battery_charge_kw": 0, "max_grid_import_kw": 14.9,
                        "max_inverter_kw": 14.9, "no_grid_import": True,
                        "min_charge_amps": 5, "max_charge_amps": 32,
                        "voltage": 240, "phases": 1}}
    actions._dynamic_ev_state[entry.entry_id] = {loadpoint: state}
    for _ in range(4 if abs(grid_w) <= 100 else 1):
        asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, loadpoint))
    assert state["current_amps"] == expected
    if abs(grid_w) <= 100:
        write.assert_not_awaited()


@pytest.mark.parametrize("charger_type,loadpoint", [
    ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
])
@pytest.mark.parametrize("stopped,physical_stop", [(False, False), (True, False), (True, True)])
def test_shared_dynamic_window_only_announces_reported_stop(
    monkeypatch, charger_type, loadpoint, stopped, physical_stop,
):
    hass = _Hass()
    entry = _Entry()
    params = {
        "charger_type": charger_type,
        "dynamic_mode": "battery_target",
        "owner_mode": "scheduled",
        "active_logical_vehicle_id": "shared_ev_profile_a",
        "stop_outside_window": True,
        "time_window_start": "00:00",
        "time_window_end": "01:00",
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {
        loadpoint: {"active": True, "params": params},
    }
    async def stop_with_report(_hass, _entry, stop_params):
        if physical_stop:
            stop_params["_physical_stop_report"]["physical_stop_vehicle_ids"] = [loadpoint]
        return stopped

    stop = AsyncMock(side_effect=stop_with_report)
    push = AsyncMock()
    monkeypatch.setattr(actions, "_release_dynamic_tesla_if_away", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_is_inside_time_window", lambda *_args: False)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    monkeypatch.setattr(actions, "_send_expo_push", push)

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, loadpoint))

    assert stop.await_args.args[:2] == (hass, entry)
    assert stop.await_args.args[2]["vehicle_id"] == loadpoint
    assert stop.await_args.args[2]["stop_reason"] == "time window ended"
    if physical_stop:
        push.assert_awaited_once_with(hass, "EV Charging", "Stopped - time window ended",
                                      notification_type="ev_charge_stopped")
    else:
        push.assert_not_awaited()
    hass.services.async_call.assert_not_awaited()


def test_obsolete_shared_window_stop_cannot_authorize_a_failure_record():
    hass = _Hass(selector_state="tesla")  # A's timer fires after B was selected.
    entry = _Entry()
    prior = ownership.record_ev_command(
        hass, entry, "generic_ev", command="start", success=True,
    )
    report = {}
    stopped = asyncio.run(actions._action_stop_ev_charging(
        hass, entry, {
            **_generic_params(), "vehicle_id": "shared_ev_profile_a",
            "_window_stop_report": report,
        },
    ))
    assert stopped is False
    assert report == {}
    assert ownership.get_ev_last_commands(hass, entry)["generic_ev"] is prior
    hass.services.async_call.assert_not_awaited()


def test_solar_disable_does_not_release_unverified_orphan_shared_lease():
    hass = _Hass()
    entry = _Entry()
    actions._dynamic_ev_state.clear()
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a", owner_mode="solar_surplus")
    lease = ownership.get_ev_ownership(hass, entry, "generic_ev")[1]

    assert asyncio.run(actions.stop_solar_surplus_ev_charging(hass, entry)) is False

    assert ownership.get_ev_ownership(hass, entry, "generic_ev")[1] is lease
    hass.services.async_call.assert_not_awaited()


def test_solar_switch_writer_stops_only_selected_shared_profile(monkeypatch):
    """The new config writer must retain the private physical/logical stop seam."""
    dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
    sent = []
    dispatcher.async_dispatcher_send = lambda *args: sent.append(args)
    monkeypatch.setitem(sys.modules, dispatcher.__name__, dispatcher)
    sys.modules.pop("power_sync.solar_surplus_control", None)
    control = importlib.import_module("power_sync.solar_surplus_control")

    hass = _Hass(selector_state="tesla")
    entry = _Entry()
    store = SimpleNamespace(
        _data={"solar_surplus_config": {"enabled": True}},
        async_save=AsyncMock(),
    )
    hass.data["power_sync"][entry.entry_id]["automation_store"] = store
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {
        "shared_ev_profile_a": {
            "active": False, "params": {"owner_mode": "solar_surplus"},
        },
        "shared_ev_profile_b": {
            "active": True, "params": {"owner_mode": "solar_surplus"},
        },
    }
    ownership.claim_ev_ownership(
        hass, entry, "generic_ev", owner_mode="solar_surplus",
        extra={"active_profile_id": "shared_ev_profile_b"},
    )
    stopped = []

    async def stop_selected(hass_, entry_, params):
        stopped.append(params["vehicle_id"])
        ownership.release_ev_ownership(hass_, entry_, "generic_ev")
        actions._dynamic_ev_state[entry_.entry_id].pop(params["vehicle_id"])
        return True

    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop_selected)
    try:
        result = asyncio.run(control.async_update_solar_surplus_config(
            hass, entry, store, {"enabled": False}
        ))
    finally:
        sys.modules.pop("power_sync.solar_surplus_control", None)

    assert result["enabled"] is False
    store.async_save.assert_awaited_once()
    assert stopped == ["shared_ev_profile_b"]
    assert "shared_ev_profile_a" in actions._dynamic_ev_state[entry.entry_id]
    assert ownership.get_ev_ownerships(hass, entry) == {}
    assert sent and sent[0][2] == entry.entry_id


def test_shared_smart_schedule_cached_soc_cannot_authorize_current_write():
    """A fresh forecast cache is not live telemetry for a physical command."""
    hass = _Hass(profile_a_soc="unavailable")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    # This deliberately fresh cache may support the profile forecast, but not I/O.
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_a": {
            "source": "cache",
            "cache_age_seconds": 1,
            "stale": True,
        }
    }

    assert asyncio.run(actions._action_set_ev_charging_amps(
        hass,
        entry,
        {
            **_generic_params(),
            "vehicle_id": "shared_ev_profile_a",
            "logical_vehicle_id": "shared_ev_profile_a",
            "owner_mode": "smart_schedule",
            "amps": 16,
        },
    )) is False

    assert hass.services.async_call.await_count == 0
    command = ownership.get_ev_last_commands(hass, entry)["shared_ev_profile_a"]
    assert command["success"] is False
    assert command["reason"] == "current valid live selected profile SoC is unavailable"


def test_shared_smart_schedule_live_soc_authorizes_current_write():
    hass = _Hass(profile_a_soc="42")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }

    assert asyncio.run(actions._action_set_ev_charging_amps(
        hass,
        entry,
        {
            **_generic_params(),
            "vehicle_id": "shared_ev_profile_a",
            "logical_vehicle_id": "shared_ev_profile_a",
            "owner_mode": "smart_schedule",
            "amps": 16,
        },
    )) is True

    assert hass.services.async_call.await_count == 1


def test_shared_session_soc_provenance_reads_only_selected_profiles_live_entity():
    hass = _Hass(profile_a_soc="42")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_soc_entity": "sensor.tesla_soc",
    }
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_b": {"value": 88, "source": "cache"}
    }

    assert actions._logical_session_soc_provenance(
        hass, entry, "shared_ev_profile_a"
    ) == {
        "start_soc": 42,
        "start_soc_entity": "sensor.tank_soc",
        "start_soc_time": hass.states.get("sensor.tank_soc").last_updated.isoformat(),
        "start_soc_source": "state",
    }
    assert actions._logical_session_soc_provenance(
        hass, entry, "shared_ev_profile_b"
    ) == {}


@pytest.mark.parametrize(
    "controller_path",
    ("dynamic_group_stop", "solar_surplus_stop", "battery_target_stop"),
)
@pytest.mark.parametrize(
    ("profile_soc", "expected_soc"),
    (("42", 42), ("unavailable", None)),
)
def test_shared_controller_stop_uses_selected_logical_soc_provenance(
    controller_path, profile_soc, expected_soc
):
    """Every active controller finalizes shared history from its profile only."""
    hass = _Hass(profile_a_soc=profile_soc)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    # This is deliberately plausible fallback data that must never leak into
    # a shared logical session when its selected profile is unavailable.
    hass.data["power_sync"]["entry-1"]["live_status"] = {"battery_soc": 91}
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_b": {"value": 88, "source": "cache"}
    }

    controller = {
        "dynamic_group_stop": actions._update_smart_schedule_battery_target_group,
        "solar_surplus_stop": actions._dynamic_ev_update_surplus,
        "battery_target_stop": actions._dynamic_ev_update,
    }[controller_path]
    controller = inspect.unwrap(controller)
    if controller_path == "solar_surplus_stop":
        assert "_dynamic_ev_update_surplus_impl" in controller.__code__.co_names
        controller = actions._dynamic_ev_update_surplus_impl
    assert "_shared_session_end_soc_provenance" in controller.__code__.co_names

    result = actions._shared_session_end_soc_provenance(
        hass,
        entry,
        {
            "shared_loadpoint_binding": True,
            "active_logical_vehicle_id": "shared_ev_profile_a",
            "controller_path": controller_path,
        },
    )

    assert result["end_soc"] == expected_soc
    if expected_soc is None:
        assert result == {
            "end_soc": None,
            "end_soc_entity": None,
            "end_soc_time": None,
            "end_soc_source": None,
        }
    else:
        assert result == {
            "end_soc": 42,
            "end_soc_entity": "sensor.tank_soc",
            "end_soc_time": hass.states.get("sensor.tank_soc").last_updated.isoformat(),
            "end_soc_source": "state",
        }


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_manual_shared_session_records_selected_logical_soc_provenance(
    monkeypatch, charger_type, binding_id
):
    hass = _Hass(profile_a_soc="42")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    if charger_type == "sigenergy":
        entry.options.update(
            generic_charger_enabled=False,
            sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac",
        )
    actions._dynamic_ev_state.clear()
    monkeypatch.setattr(actions, "_manual_session_target_amps", AsyncMock(return_value=8))
    monkeypatch.setattr(actions, "_phase_load_management_applies", lambda *_args: False)
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *_args: lambda: None)

    manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id="manual")))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    asyncio.run(actions.record_manual_ev_charging_session(
        hass,
        entry,
        binding_id,
        {
            "charger_type": charger_type,
            "shared_loadpoint_binding": True,
            "active_logical_vehicle_id": "shared_ev_profile_a",
        },
    ))

    assert manager.start_session.await_args.kwargs == {
        "vehicle_id": "shared_ev_profile_a",
        "logical_vehicle_id": "shared_ev_profile_a",
        "loadpoint_id": binding_id,
        "mode": "manual",
        "start_soc": 42,
        "start_soc_entity": "sensor.tank_soc",
        "start_soc_time": hass.states.get("sensor.tank_soc").last_updated.isoformat(),
        "start_soc_source": "state",
    }


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_manual_shared_session_does_not_fallback_when_selected_soc_is_unavailable(
    monkeypatch, charger_type, binding_id
):
    hass = _Hass(profile_a_soc="unavailable")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_b": {"value": 88, "source": "cache"}
    }
    if charger_type == "sigenergy":
        entry.options.update(
            generic_charger_enabled=False,
            sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac",
        )
    actions._dynamic_ev_state.clear()
    monkeypatch.setattr(actions, "_manual_session_target_amps", AsyncMock(return_value=8))
    monkeypatch.setattr(actions, "_phase_load_management_applies", lambda *_args: False)
    monkeypatch.setattr(actions, "async_track_time_interval", lambda *_args: lambda: None)

    manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id="manual")))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    asyncio.run(actions.record_manual_ev_charging_session(
        hass,
        entry,
        binding_id,
        {
            "charger_type": charger_type,
            "shared_loadpoint_binding": True,
            "active_logical_vehicle_id": "shared_ev_profile_a",
        },
    ))

    assert manager.start_session.await_args.kwargs == {
        "vehicle_id": "shared_ev_profile_a",
        "logical_vehicle_id": "shared_ev_profile_a",
        "loadpoint_id": binding_id,
        "mode": "manual",
    }


def _shared_solar_preflight_setup(*, charger_type="generic", physical_id="generic_ev"):
    hass = _Hass()
    entry = _Entry()
    if charger_type == "sigenergy":
        entry.options = {
            **entry.options,
            "generic_charger_enabled": False,
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_type": "evac",
        }
    hass.data["power_sync"]["entry-1"].update(
        {
            "automation_store": SimpleNamespace(
                _data={
                    "solar_surplus_config": {"enabled": True},
                    "vehicle_charging_configs": [
                        {
                            "vehicle_id": "shared_ev_profile_a",
                            "charger_type": charger_type,
                            "solar_charging_enabled": True,
                        }
                    ],
                }
            ),
            "_shared_loadpoint_cycle_context": {
                "binding_id": physical_id,
                "active_profile_id": "shared_ev_profile_a",
                "physical_active": True,
            },
        }
    )
    return hass, entry


def _install_preflight_plug_probe(monkeypatch, result=True):
    plugged = AsyncMock(return_value=result)
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.is_ev_plugged_in = plugged
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    return plugged


def test_shared_solar_preflight_allows_selected_generic_with_fresh_matched_context(monkeypatch):
    hass, entry = _shared_solar_preflight_setup()
    plugged = _install_preflight_plug_probe(monkeypatch)

    timer_spy = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer_spy)
    monkeypatch.setattr(actions, "async_track_point_in_time", timer_spy)
    dynamic_state_before = dict(actions._dynamic_ev_state)
    preflight = getattr(actions, "_preflight_shared_solar_surplus_decision", None)
    assert preflight is not None
    result = asyncio.run(preflight(hass, entry))

    assert result == {"allowed": True, "reason": "", "source": "solar_surplus"}
    plugged.assert_awaited_once_with(hass, entry, vehicle_vin="shared_ev_profile_a")
    hass.services.async_call.assert_not_awaited()
    timer_spy.assert_not_called()
    assert actions._dynamic_ev_state == dynamic_state_before
    assert "_dynamic_ev_state" not in hass.data["power_sync"]["entry-1"]
    assert "ev_ownership" not in hass.data["power_sync"]["entry-1"]
    assert "ev_manual_stop_holds" not in hass.data["power_sync"]["entry-1"]


@pytest.mark.parametrize('joint', [True, False])
def test_solar_high_export_price_is_only_a_gate_without_a_usable_joint_plan(monkeypatch, joint):
    hass, entry = _shared_solar_preflight_setup()
    _install_preflight_plug_probe(monkeypatch)
    selector = hass.states.get('sensor.connected_vehicle')
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now, raising=False)
    selector.last_changed = now
    profile = 'shared_ev_profile_a'
    action = object()
    coordinator = SimpleNamespace(_enabled=True,
        _joint_opportunistic_profiles={profile} if joint else set(),
        _current_schedule=SimpleNamespace(last_updated=now, actions=[action]),
        _last_ev_charge_schedule_updated=now, _last_ev_charge_by_vehicle_w={profile: [0]},
        _get_current_action=lambda: action)
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'battery_soc': 100, 'solar_power': 5000, 'grid_power': -4800, 'battery_power': 0,
    }))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 50)
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0, True)))
    candidate = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry,
        {**_generic_params(), 'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': profile}))
    assert candidate['eligible'] is joint
    if not joint:
        assert candidate['reason'] == 'export_price'
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("connected,selector_change,allowed", [
    (True, None, True),
    (False, None, False),
    (None, None, False),
    (True, "other_profile", False),
    (True, "new_episode", False),
])
def test_shared_solar_preflight_checks_bound_native_evac(monkeypatch, connected, selector_change, allowed):
    hass, entry = _shared_solar_preflight_setup(
        charger_type="sigenergy", physical_id="sigenergy_charger"
    )
    context = hass.data["power_sync"][entry.entry_id]["_shared_loadpoint_cycle_context"]
    context.update(physical_active=False, evidence="fresh_evac_state")
    selector = hass.states.get("sensor.connected_vehicle")
    selector.last_changed = datetime(2026, 12, 6, tzinfo=timezone.utc)
    hass.states.async_all = lambda: []
    from test_ev_price_level_ownership import ev_planner as planner

    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    monkeypatch.setattr(planner, "_configured_ble_prefixes", lambda *args, **kwargs: [])
    monkeypatch.setattr(planner, "_iter_tesla_vehicle_devices", lambda *args, **kwargs: [])

    async def native_read(*args):
        if selector_change == "other_profile":
            selector.state = "tesla"
        if selector_change:
            selector.last_changed = datetime(2026, 12, 7, tzinfo=timezone.utc)
        return connected

    read = AsyncMock(side_effect=native_read)
    monkeypatch.setattr(planner, "_read_sigenergy_charger_plugged_state", read)

    result = asyncio.run(actions._preflight_shared_solar_surplus_decision(hass, entry))

    assert (result is not None and result["allowed"]) is allowed
    read.assert_awaited_once_with(entry, hass)
    if result and not allowed:
        assert result["reason"] == ("Sigenergy charger connection is unavailable" if connected is None or selector_change
                                    else "vehicle is not plugged in")
    hass.services.async_call.assert_not_awaited()


def test_shared_solar_bootstrap_includes_connected_evac_with_no_session(monkeypatch):
    from test_ev_price_level_ownership import ev_planner as planner

    hass, entry = _shared_solar_preflight_setup(charger_type="sigenergy", physical_id="sigenergy_charger")
    hass.states.async_all = lambda: []
    monkeypatch.setattr(planner, "_configured_ble_prefixes", lambda *args, **kwargs: [])
    monkeypatch.setattr(planner, "_iter_tesla_vehicle_devices", lambda *args, **kwargs: [])
    read = AsyncMock(side_effect=[True, False, None])
    monkeypatch.setattr(planner, "_read_sigenergy_charger_plugged_state", read)
    selected = {"vehicle_id": "shared_ev_profile_a", "charger_type": "sigenergy"}
    sibling = {"vehicle_id": "shared_ev_profile_b", "charger_type": "sigenergy", "priority": 1}

    async def candidates(active_ids):
        return await planner.get_solar_surplus_start_configs(
            hass, entry, [sibling, selected], active_ids, allow_parallel=True,
        )

    async def check():
        assert await candidates({"sigenergy_charger"}) == []
        read.assert_not_awaited()
        assert await candidates(set()) == [selected]
        assert await candidates(set()) == []
        assert await candidates(set()) == []
        assert read.await_count == 3

    asyncio.run(check())
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_observed_solar_adoption_creates_one_seeded_runtime_without_hardware_or_timer(
    monkeypatch, charger_type, binding_id
):
    hass, entry = _shared_solar_preflight_setup(
        charger_type=charger_type, physical_id=binding_id
    )
    actions._dynamic_ev_state.clear()
    timer_spy = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer_spy)
    monkeypatch.setattr(actions, "async_track_point_in_time", timer_spy)

    class Session:
        id = "adopted-session"

    manager = SimpleNamespace(start_session=AsyncMock(return_value=Session()))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    adopt = getattr(actions, "_adopt_observed_solar_surplus_shared_session", None)
    assert adopt is not None
    for _ in range(2):
        assert asyncio.run(
            adopt(
                hass,
                entry,
                binding_id=binding_id,
                active_profile_id="shared_ev_profile_a",
                selected_params={"charger_type": charger_type},
                observed_at=datetime(2026, 10, 10, tzinfo=timezone.utc),
            )
        )

    state = actions._dynamic_ev_state["entry-1"][binding_id]
    assert state["active"] is True
    assert state["active_profile_id"] == "shared_ev_profile_a"
    assert state["charging_started"] is True
    assert state["session_id"] == "adopted-session"
    assert state["params"]["dynamic_mode"] == "solar_surplus"
    assert state["params"]["adoption_provenance"] == "observed_external_session"
    assert manager.start_session.await_count == 1
    assert hass.services.async_call.await_count == 0
    timer_spy.assert_not_called()
    lease = ownership.get_ev_ownership(hass, entry, binding_id)[1]
    assert lease["owner"] == "powersync"
    assert lease["active_profile_id"] == "shared_ev_profile_a"


@pytest.mark.parametrize("case", ["same_session", "zero_export", "idle", "wrong_limit", "stale_site", "grid_support",
                                  "battery_support", "restart_at_minimum", "other_profile", "selector_changed", "another_owner"])
def test_reload_recovers_only_a_verified_running_evac_solar_session(monkeypatch, case):
    hass, entry = _shared_solar_preflight_setup(charger_type="sigenergy", physical_id="sigenergy_charger")
    binding, profile = "sigenergy_charger", "shared_ev_profile_a"
    data = hass.data["power_sync"][entry.entry_id]
    stored = data["automation_store"]._data
    now = datetime.now(timezone.utc)
    hass.states.get('sensor.connected_vehicle').last_changed = now
    if case == 'zero_export':
        stored['vehicle_charging_configs'][0].update(voltage=240, phases=1)
    else:
        for key in ('voltage', 'phases'):
            stored['vehicle_charging_configs'][0].pop(key, None)
    stored["ev_runtime_state"] = {"saved_at": now.isoformat(), "active_ownership": {binding: {
        "owner": "powersync", "owner_mode": "solar_surplus", "charger_type": "sigenergy",
        "active_profile_id": profile, "session_id": "before-reload", "last_commanded_amps": 25,
    }}}
    expected_amps = 6 if case == "restart_at_minimum" else 25
    stored["ev_runtime_state"]["active_ownership"][binding]["last_commanded_amps"] = expected_amps
    ownership.restore_ev_runtime_state(hass, entry)
    restart_marker = ownership.get_ev_last_commands(hass, entry).get(binding)
    actions._dynamic_ev_state.clear()
    data["_shared_loadpoint_cycle_context"].update(evidence="fresh_evac_state", observed_at=now, origin="external")
    site = {"evac_site_observed_at": now, "evac_plant_observed_at": now, "evac_power_at_site_sample": 5750,
            "battery_soc": 100, "grid_power": -650, "battery_power": 0, "solar_power": 10000,
            "site_load_power": 9350}
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now, raising=False)
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=site))
    from test_ev_price_level_ownership import ev_planner
    monkeypatch.setattr(ev_planner, "_read_shared_solar_evac_connection", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_get_current_ev_export_price", lambda *_: 1.)
    monkeypatch.setattr(actions, "_dynamic_ev_full_soc_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "_sigenergy_charger_config", lambda *_: {"host": "test"})
    controller = SimpleNamespace(read_state=AsyncMock(return_value=SimpleNamespace(
        charger_type="evac", raw_state=5, is_connected=True, is_charging=True, power_kw=5.75,
    )), read_evac_charging_amps=AsyncMock(return_value=25), disconnect=AsyncMock())
    if case == "idle":
        data["_shared_loadpoint_cycle_context"]["physical_active"] = False
    elif case == "zero_export":
        site.update(grid_power=0, site_load_power=10000, native_zero_export=True)
    elif case == "wrong_limit":
        controller.read_evac_charging_amps.return_value = 26
    elif case == "stale_site":
        site["evac_site_observed_at"] = site["evac_plant_observed_at"] = now - timedelta(minutes=1)
    elif case == "grid_support":
        site.update(grid_power=500, site_load_power=10500)
    elif case == "battery_support":
        site.update(battery_power=500, site_load_power=9850)
    elif case == "restart_at_minimum":
        controller.read_evac_charging_amps.return_value = 6
        controller.read_state.return_value.power_kw = 1.31
        site.update(evac_power_at_site_sample=1310, grid_power=10, battery_power=400,
                    solar_power=2200, site_load_power=2610)
    elif case == "other_profile":
        data["_shared_loadpoint_cycle_context"]["active_profile_id"] = "shared_ev_profile_b"
    elif case == "selector_changed":
        async def moved_selector():
            hass.states.get('sensor.connected_vehicle').last_changed = now + timedelta(seconds=1)
            return 25
        controller.read_evac_charging_amps.side_effect = moved_selector
    elif case == "another_owner":
        ownership.claim_ev_ownership(hass, entry, binding, owner_mode="manual")
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda *_: controller)
    timer = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer)
    manager = SimpleNamespace(active_sessions={})

    async def create_session(**kwargs):
        session = SimpleNamespace(id="after-reload", pending=False, **{
            key: kwargs[key] for key in ("loadpoint_id", "logical_vehicle_id")
        })
        manager.active_sessions[binding] = session
        return session

    start_session = AsyncMock(side_effect=create_session)
    manager.start_session = start_session
    data["session_manager"] = manager
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    setattr(sessions, "get_session_manager", lambda: manager)
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    recover = getattr(actions, "_try_recover_shared_evac_solar", None)
    assert recover is not None, "running shared EVAC Solar has no reload recovery path"
    async def recover_and_resolve_cycle():
        result = await recover(hass, entry, params=stored["vehicle_charging_configs"][0])
        if case in {"same_session", "restart_at_minimum"}:
            assert ownership.get_ev_last_commands(hass, entry).get(binding) is restart_marker
            # The exact incident path saw fresh external-looking power after
            # the restart marker aged out. Do not let override send Stop.
            reconciler = importlib.import_module("power_sync.automations.external_session_reconciler")
            stop = AsyncMock()
            await reconciler.resolve_end_of_cycle_external_shared_session(
                binding_id=binding, active_profile_id=profile,
                selected_params=stored["vehicle_charging_configs"][0],
                state=reconciler.ReconciliationState(origin="external", physical_active=True, observed_at=now),
                cycle_context=data["_shared_loadpoint_cycle_context"], now=now,
                external_control_policy="override", cycle_ledger={},
                get_lease=lambda: ownership.get_ev_ownership(hass, entry, binding)[1],
                ensure_external_ownership=AsyncMock(), stop_and_confirm=stop,
            )
            stop.assert_not_awaited()

            # A later native poll must still see ownership after all command
            # evidence expires; physical idle ends that exception.
            ownership.get_ev_last_commands(hass, entry).clear()
            context = await reconciler.reconcile_selected_shared_loadpoint_cycle(
                hass, entry, now=now, read_evac_state=controller.read_state,
            )
            assert context["origin"] == "powersync" and context["physical_active"] is True
            idle_read = AsyncMock(return_value=SimpleNamespace(
                charger_type="evac", raw_state=3, is_charging=False, is_connected=True, power_kw=0,
            ))
            await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=idle_read)
            context = await reconciler.reconcile_selected_shared_loadpoint_cycle(
                hass, entry, read_evac_state=controller.read_state,
            )
            assert context["origin"] == "external" and context["physical_active"] is True
        return result

    expected = case in {"same_session", "zero_export", "grid_support", "battery_support", "restart_at_minimum"}
    assert asyncio.run(recover_and_resolve_cycle()) is expected
    hass.services.async_call.assert_not_awaited()
    if not expected:
        assert not actions._dynamic_ev_state.get(entry.entry_id, {}).get(binding)
        start_session.assert_not_awaited()
        timer.assert_not_called()
        return
    runtime = actions._dynamic_ev_state[entry.entry_id][binding]
    price_params = ev_planner._get_vehicle_charger_params(hass, 'power_sync', entry, profile)
    assert (runtime['params']['voltage'], runtime['params']['phases']) == (
        price_params['voltage'], price_params['phases']) == ((240, 1) if case == 'zero_export' else (230, 1))
    assert runtime["charging_started"] and runtime["current_amps"] == expected_amps
    assert runtime["active_profile_id"] == profile and runtime["session_id"] == "after-reload"
    assert ownership.get_ev_ownership(hass, entry, binding)[1]["owner"] == "powersync"
    assert not data.get("ev_recovered_ownership")
    timer.assert_called_once()
    start_session.assert_awaited_once()
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_observed_scheduled_adoption_creates_one_runtime_without_hardware_or_timer(
    monkeypatch, charger_type, binding_id
):
    hass, entry = _shared_solar_preflight_setup(
        charger_type=charger_type, physical_id=binding_id
    )
    actions._dynamic_ev_state.clear()
    timer_spy = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer_spy)
    monkeypatch.setattr(actions, "async_track_point_in_time", timer_spy)

    class Session:
        id = "adopted-scheduled-session"

    manager = SimpleNamespace(start_session=AsyncMock(return_value=Session()))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    adopt = getattr(actions, "_adopt_observed_scheduled_shared_session", None)
    assert adopt is not None
    for _ in range(2):
        assert asyncio.run(
            adopt(
                hass,
                entry,
                binding_id=binding_id,
                active_profile_id="shared_ev_profile_a",
                selected_params={"charger_type": charger_type},
                observed_at=datetime(2026, 10, 10, tzinfo=timezone.utc),
            )
        )

    state = actions._dynamic_ev_state["entry-1"][binding_id]
    assert state["active"] is True
    assert state["active_profile_id"] == "shared_ev_profile_a"
    assert state["charging_started"] is True
    assert state["session_id"] == "adopted-scheduled-session"
    assert state["params"]["dynamic_mode"] == "scheduled"
    assert state["params"]["owner_mode"] == "scheduled"
    assert state["params"]["adoption_provenance"] == "observed_external_session"
    assert manager.start_session.await_count == 1
    hass.services.async_call.assert_not_awaited()
    timer_spy.assert_not_called()
    lease = ownership.get_ev_ownership(hass, entry, binding_id)[1]
    assert lease["owner"] == "powersync"
    assert lease["owner_mode"] == "scheduled"
    assert lease["active_profile_id"] == "shared_ev_profile_a"


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_observed_smart_schedule_adoption_creates_one_runtime_without_hardware_or_timer(
    monkeypatch, charger_type, binding_id
):
    hass, entry = _shared_solar_preflight_setup(charger_type=charger_type, physical_id=binding_id)
    actions._dynamic_ev_state.clear()
    timer_spy = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer_spy)
    monkeypatch.setattr(actions, "async_track_point_in_time", timer_spy)

    class Session:
        id = "adopted-smart-schedule-session"

    manager = SimpleNamespace(start_session=AsyncMock(return_value=Session()))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    adopt = getattr(actions, "_adopt_observed_smart_schedule_shared_session", None)
    assert adopt is not None
    for _ in range(2):
        assert asyncio.run(adopt(
            hass, entry, binding_id=binding_id, active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            observed_at=datetime(2026, 10, 10, tzinfo=timezone.utc),
        ))

    state = actions._dynamic_ev_state["entry-1"][binding_id]
    assert state["active"] is True
    assert state["active_profile_id"] == "shared_ev_profile_a"
    assert state["charging_started"] is True
    assert state["session_id"] == "adopted-smart-schedule-session"
    assert state["params"]["dynamic_mode"] == "smart_schedule"
    assert state["params"]["owner_mode"] == "smart_schedule"
    assert state["params"]["adoption_provenance"] == "observed_external_session"
    assert manager.start_session.await_count == 1
    hass.services.async_call.assert_not_awaited()
    timer_spy.assert_not_called()
    lease = ownership.get_ev_ownership(hass, entry, binding_id)[1]
    assert lease["owner"] == "powersync"
    assert lease["owner_mode"] == "smart_schedule"
    assert lease["active_profile_id"] == "shared_ev_profile_a"


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_observed_price_level_adoption_creates_one_runtime_without_hardware_or_timer(
    monkeypatch, charger_type, binding_id
):
    hass, entry = _shared_solar_preflight_setup(
        charger_type=charger_type, physical_id=binding_id
    )
    actions._dynamic_ev_state.clear()
    timer_spy = MagicMock()
    monkeypatch.setattr(actions, "async_track_time_interval", timer_spy)
    monkeypatch.setattr(actions, "async_track_point_in_time", timer_spy)

    class Session:
        id = "adopted-price-level-session"

    manager = SimpleNamespace(start_session=AsyncMock(return_value=Session()))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    adopt = getattr(actions, "_adopt_observed_price_level_shared_session", None)
    assert adopt is not None
    for _ in range(2):
        assert asyncio.run(adopt(
            hass, entry, binding_id=binding_id, active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            observed_at=datetime(2026, 10, 10, tzinfo=timezone.utc),
        ))

    state = actions._dynamic_ev_state["entry-1"][binding_id]
    assert state["active"] is True
    assert state["active_profile_id"] == "shared_ev_profile_a"
    assert state["charging_started"] is True
    assert state["session_id"] == "adopted-price-level-session"
    assert state["params"]["dynamic_mode"] == "price_level"
    assert state["params"]["owner_mode"] == "price_level"
    assert state["params"]["adoption_provenance"] == "observed_external_session"
    assert manager.start_session.await_count == 1
    assert hass.services.async_call.await_count == 0
    timer_spy.assert_not_called()
    lease = ownership.get_ev_ownership(hass, entry, binding_id)[1]
    assert lease["owner"] == "powersync"
    assert lease["owner_mode"] == "price_level"
    assert lease["active_profile_id"] == "shared_ev_profile_a"


def test_shared_solar_preflight_excludes_tesla_and_sigenergy_evdc(monkeypatch):
    hass, entry = _shared_solar_preflight_setup()
    entry.options = {**entry.options, "generic_charger_enabled": False}
    _install_preflight_plug_probe(monkeypatch)

    assert asyncio.run(actions._preflight_shared_solar_surplus_decision(hass, entry)) is None

    hass, entry = _shared_solar_preflight_setup()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evdc",
    }
    _install_preflight_plug_probe(monkeypatch)

    assert asyncio.run(actions._preflight_shared_solar_surplus_decision(hass, entry)) is None


@pytest.mark.parametrize(
    ("context", "solar_enabled", "plugged_in", "reason"),
    [
        (None, True, True, "cycle context is unavailable"),
        (
            {"binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_b", "physical_active": True},
            True,
            True,
            "does not match",
        ),
        (
            {"binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a", "physical_active": None},
            True,
            True,
            "unknown or stale",
        ),
        (None, False, True, "Solar Surplus is disabled"),
        (None, True, False, "vehicle is not plugged in"),
    ],
)
def test_shared_solar_preflight_fails_closed_without_admission(
    monkeypatch, context, solar_enabled, plugged_in, reason
):
    hass, entry = _shared_solar_preflight_setup()
    entry_data = hass.data["power_sync"]["entry-1"]
    if context is not None:
        entry_data["_shared_loadpoint_cycle_context"] = context
    elif solar_enabled is False:
        entry_data["automation_store"]._data["solar_surplus_config"] = {"enabled": False}
    elif plugged_in is False:
        pass
    else:
        entry_data.pop("_shared_loadpoint_cycle_context")
    plugged = _install_preflight_plug_probe(monkeypatch, plugged_in)

    result = asyncio.run(actions._preflight_shared_solar_surplus_decision(hass, entry))

    assert result["allowed"] is False
    assert result["source"] == "solar_surplus"
    assert reason in result["reason"]
    hass.services.async_call.assert_not_awaited()
    assert "_dynamic_ev_state" not in entry_data
    assert "ev_ownership" not in entry_data
    if reason != "vehicle is not plugged in":
        plugged.assert_not_awaited()


def test_cycle_decision_ledger_records_selected_shared_generic_schedule_decision():
    hass = _Hass()

    actions._begin_automated_shared_loadpoint_cycle(hass, _Entry())
    actions._record_automated_shared_loadpoint_decision(
        hass,
        _Entry(),
        allowed=True,
        responsible_mode="scheduled",
        reason="Scheduled window",
        source="scheduled",
    )

    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ] == {
        "generic_ev": {
            "shared_ev_profile_a": {
                "allowed": True,
                "responsible_mode": "scheduled",
                "reason": "Scheduled window",
                "source": "scheduled",
            }
        }
    }


def test_cycle_decision_ledger_records_selected_shared_evac_schedule_decision():
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }

    actions._begin_automated_shared_loadpoint_cycle(hass, entry)
    actions._record_automated_shared_loadpoint_decision(
        hass,
        entry,
        allowed=False,
        responsible_mode="scheduled",
        reason="Outside schedule",
        source="",
    )

    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ]["sigenergy_charger"]["shared_ev_profile_a"] == {
        "allowed": False,
        "responsible_mode": "scheduled",
        "reason": "Outside schedule",
        "source": "",
    }


def test_cycle_decision_ledger_omits_unselected_and_non_shared_backends():
    hass = _Hass(selector_state="unmapped")

    actions._begin_automated_shared_loadpoint_cycle(hass, _Entry())
    actions._record_automated_shared_loadpoint_decision(
        hass, _Entry(), allowed=False, responsible_mode="scheduled", reason="No", source=""
    )

    entry = _Entry()
    entry.options = {"shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle"}
    actions._record_automated_shared_loadpoint_decision(
        hass, entry, allowed=True, responsible_mode="scheduled", reason="No", source="scheduled"
    )

    tesla_hass = _Hass()
    actions._begin_automated_shared_loadpoint_cycle(tesla_hass, _Entry())
    tesla_entry = _Entry()
    tesla_entry.options = {**tesla_entry.options, "generic_charger_enabled": False}
    actions._record_automated_shared_loadpoint_decision(
        tesla_hass,
        tesla_entry,
        allowed=True,
        responsible_mode="scheduled",
        reason="No",
        source="scheduled",
    )

    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ] == {}
    assert tesla_hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ] == {}


def test_cycle_decision_ledger_is_cleared_with_sequence_cycle():
    hass = _Hass()
    actions._begin_automated_shared_loadpoint_cycle(hass, _Entry())
    actions._record_automated_shared_loadpoint_decision(
        hass, _Entry(), allowed=True, responsible_mode="scheduled", reason="Yes", source="scheduled"
    )

    actions._clear_automated_shared_loadpoint_cycle(hass, _Entry())

    assert "_automated_shared_loadpoint_decision_ledger" not in hass.data["power_sync"]["entry-1"]


def _claim_shared_loadpoint(
    hass, *, profile_id: str, owner_mode: str = "scheduled", owner: str = "powersync"
) -> None:
    ownership.claim_ev_ownership(
        hass,
        _Entry(),
        "generic_ev",
        owner=owner,
        owner_mode=owner_mode,
        extra={"active_profile_id": profile_id},
    )


def test_physical_generic_id_cannot_bypass_selected_profile_for_direct_stop():
    hass = _Hass()

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "generic_ev"}
        )
    )

    assert result is False
    hass.services.async_call.assert_not_awaited()


def test_physical_generic_id_cannot_bypass_selected_profile_for_direct_start():
    hass = _Hass()

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "generic_ev"}
        )
    )

    assert result is False
    hass.services.async_call.assert_not_awaited()


def test_selected_logical_generic_id_reaches_canonical_direct_start_command(monkeypatch):
    hass = _Hass()
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    seen = []

    def ready(_hass, params):
        seen.append(params)
        return True, None

    monkeypatch.setattr(actions, "_generic_charger_ready_for_start", ready)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", AsyncMock(return_value=True))

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "shared_ev_profile_a", "owner_mode": "scheduled"}
        )
    )

    assert result is True
    assert seen[0]["vehicle_id"] == "generic_ev"
    assert seen[0]["logical_vehicle_id"] == "shared_ev_profile_a"


def test_direct_shared_start_claims_physical_lease_before_competing_profile_can_start(monkeypatch):
    """Sequential selector changes cannot let lease-free profiles race the shared switch."""
    hass = _Hass()
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", start)

    assert asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {**_generic_params(), "vehicle_id": "shared_ev_profile_a", "owner_mode": "scheduled"},
        )
    ) is True

    hass.states = SimpleNamespace(
        get=lambda entity_id: {
            "sensor.connected_vehicle": _State("tesla"),
            "switch.shared_ev": _State("on"),
        }.get(entity_id)
    )
    assert asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {**_generic_params(), "vehicle_id": "shared_ev_profile_b"},
        )
    ) is False

    _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
    assert lease is not None
    assert lease["active_profile_id"] == "shared_ev_profile_a"
    start.assert_awaited_once()


def test_direct_shared_start_is_blocked_when_physical_lease_belongs_to_other_profile(monkeypatch):
    hass = _Hass(selector_state="tesla")
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", start)

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_b",
                "owner_mode": "scheduled",
            },
        )
    )

    assert result is False
    start.assert_not_awaited()


def test_fresh_idle_direct_lease_transfers_to_newly_selected_profile_without_dynamic_runtime(monkeypatch):
    """A failed direct A command cannot strand an idle physical lease from B."""
    hass = _Hass()
    start = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(actions, "_start_generic_charger_switch", start)
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    idle_power = _State("0")
    idle_power.attributes = {"unit_of_measurement": "W"}
    idle_power.last_updated = datetime.now(timezone.utc)

    assert asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_a",
                "charger_power_entity": "sensor.shared_ev_power",
                "owner_mode": "scheduled",
            },
        )
    ) is False
    hass.states = SimpleNamespace(
        get=lambda entity_id: {
            "sensor.connected_vehicle": _State("tesla"),
            "switch.shared_ev": _State("on"),
            "sensor.shared_ev_power": idle_power,
        }.get(entity_id)
    )

    assert asyncio.run(
        actions._action_start_ev_charging(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_b",
                "charger_power_entity": "sensor.shared_ev_power",
                "owner_mode": "scheduled",
            },
        )
    ) is True

    _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
    assert lease is not None
    assert lease["active_profile_id"] == "shared_ev_profile_b"
    assert start.await_count == 2


def test_non_idle_direct_observation_cannot_transfer_lease_without_dynamic_runtime(monkeypatch):
    hass = _Hass(selector_state="tesla")
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", start)

    for observation in (
        SimpleNamespace(fresh=True, charging=True),
        SimpleNamespace(fresh=True, charging=None),
        SimpleNamespace(fresh=False, charging=False),
    ):
        monkeypatch.setattr(
            actions,
            "_observe_shared_loadpoint_for_direct_lease",
            AsyncMock(return_value=observation),
        )

        assert asyncio.run(
            actions._action_start_ev_charging(
                hass, _Entry(), {**_generic_params(), "vehicle_id": "shared_ev_profile_b"}
            )
        ) is False
        _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
        assert lease is not None
        assert lease["active_profile_id"] == "shared_ev_profile_a"

    start.assert_not_awaited()


def test_fresh_idle_direct_evac_lease_transfers_to_newly_selected_profile(monkeypatch):
    hass = _Hass(selector_state="tesla")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    ownership.claim_ev_ownership(
        hass,
        entry,
        "sigenergy_charger",
        owner="powersync",
        owner_mode="scheduled",
        extra={"active_profile_id": "shared_ev_profile_a"},
    )
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_sigenergy_charger", start)
    monkeypatch.setattr(
        actions,
        "_observe_shared_loadpoint_for_direct_lease",
        AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)),
    )

    assert asyncio.run(
        actions._action_start_ev_charging(
            hass, entry, {"charger_type": "sigenergy", "vehicle_id": "shared_ev_profile_b"}
        )
    ) is True
    _lease_id, lease = ownership.get_ev_ownership(hass, entry, "sigenergy_charger")
    assert lease is not None
    assert lease["active_profile_id"] == "shared_ev_profile_b"
    start.assert_awaited_once()


def test_inactive_logical_generic_id_cannot_issue_direct_start():
    hass = _Hass(selector_state="tank")

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "shared_ev_profile_b"}
        )
    )

    assert result is False
    hass.services.async_call.assert_not_awaited()


def test_selected_logical_generic_id_claims_physical_lease_before_direct_stop_write():
    hass = _Hass()
    _attach_stop_store(hass)
    leases_at_write = []

    async def capture_lease_at_write(*_args, **_kwargs):
        _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
        leases_at_write.append(lease)

    hass.services.async_call.side_effect = capture_lease_at_write
    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "shared_ev_profile_a"}
        )
    )

    assert result is False  # An acknowledgement is not stop evidence.
    assert actions.is_shared_stop_fenced(hass, _Entry(), "generic_ev")
    hass.services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.shared_ev"}, blocking=True
    )
    assert len(leases_at_write) == 1
    assert leases_at_write[0] is not None
    assert leases_at_write[0]["owner"] == "powersync"
    assert leases_at_write[0]["active_profile_id"] == "shared_ev_profile_a"


def test_shared_runtime_metadata_canonicalizes_action_loadpoint_identity():
    assert actions._ev_action_loadpoint_id({
        "charger_type": "generic",
        "vehicle_id": "shared_ev_profile_a",
        "logical_vehicle_id": "shared_ev_profile_a",
        "shared_loadpoint_binding": True,
    }) == "generic_ev"
    assert actions._ev_action_loadpoint_id({
        "charger_type": "sigenergy",
        "vehicle_id": "shared_ev_profile_b",
        "active_logical_vehicle_id": "shared_ev_profile_b",
        "shared_loadpoint_binding": True,
    }) == "sigenergy_charger"


def test_physical_generic_id_cannot_bypass_selected_profile_for_current_write():
    hass = _Hass()

    result = asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "generic_ev", 0, _generic_params())
    )

    assert result is False
    hass.services.async_call.assert_not_awaited()


def test_physical_generic_id_cannot_bypass_selected_profile_for_direct_current_write(monkeypatch):
    hass = _Hass()
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", set_amps)

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "generic_ev",
                "charger_amps_entity": "number.shared_ev_amps",
                "amps": 8,
            },
        )
    )

    assert result is False
    set_amps.assert_not_awaited()


def test_selected_logical_generic_id_reaches_canonical_current_command(monkeypatch):
    hass = _Hass()
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    seen = []

    def ready(_hass, params):
        seen.append(params)
        return True, None

    monkeypatch.setattr(actions, "_generic_charger_ready_for_start", ready)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", AsyncMock(return_value=True))

    result = asyncio.run(
        actions._set_vehicle_amps(hass, _Entry(), "shared_ev_profile_a", 8,
                                  {**_generic_params(), "owner_mode": "scheduled"})
    )

    assert result is True
    assert seen[0]["vehicle_id"] == "generic_ev"
    assert seen[0]["logical_vehicle_id"] == "shared_ev_profile_a"


def test_direct_shared_current_write_claims_lease_for_selected_profile(monkeypatch):
    hass = _Hass()
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", set_amps)

    assert asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_a",
                "charger_amps_entity": "number.shared_ev_amps",
                "amps": 8,
            },
        )
    ) is True

    _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
    assert lease is not None
    assert lease["active_profile_id"] == "shared_ev_profile_a"
    set_amps.assert_awaited_once()


def test_set_vehicle_amps_claims_shared_lease_before_competing_profile_can_write(monkeypatch):
    hass = _Hass()
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", set_amps)

    params = {**_generic_params(), "charger_amps_entity": "number.shared_ev_amps", "owner_mode": "manual"}

    assert asyncio.run(
        actions._set_vehicle_amps(
            hass, _Entry(), "shared_ev_profile_a", 8, params
        )
    ) is True

    hass.states = SimpleNamespace(
        get=lambda entity_id: {
            "sensor.connected_vehicle": _State("tesla"),
            "switch.shared_ev": _State("on"),
        }.get(entity_id)
    )
    assert asyncio.run(
        actions._set_vehicle_amps(
            hass, _Entry(), "shared_ev_profile_b", 8, _generic_params()
        )
    ) is False

    _lease_id, lease = ownership.get_ev_ownership(hass, _Entry(), "generic_ev")
    assert lease is not None
    assert lease["active_profile_id"] == "shared_ev_profile_a"
    set_amps.assert_awaited_once()


@pytest.mark.parametrize("charger_type", ["generic", "sigenergy"])
def test_battery_floor_retry_boundary_fails_closed_after_selector_change(
    monkeypatch, charger_type
):
    """The 50ef9cc0 retry must retain the private selector/lease command fence."""
    hass = _Hass(selector_state="tesla")
    entry = _Entry()
    params = {"charger_type": charger_type}
    if charger_type == "generic":
        params.update(_generic_params())
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", write)
    else:
        entry.options = {
            **entry.options,
            "generic_charger_enabled": False,
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_type": "evac",
        }
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", write)

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass,
            entry,
            "shared_ev_profile_a",
            0,
            params,
        )
    )

    assert result is False
    write.assert_not_awaited()
    assert ownership.get_ev_ownership(
        hass,
        entry,
        "generic_ev" if charger_type == "generic" else "sigenergy_charger",
    )[1] is None


def test_direct_shared_current_write_reaches_current_physical_lease_owner(monkeypatch):
    hass = _Hass()
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", set_amps)

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            _Entry(),
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_a",
                "owner_mode": "scheduled",
                "charger_amps_entity": "number.shared_ev_amps",
                "amps": 8,
            },
        )
    )

    assert result is True
    set_amps.assert_awaited_once()


def test_direct_shared_stop_is_blocked_when_foreign_owner_controls_physical_loadpoint():
    hass = _Hass()
    _claim_shared_loadpoint(
        hass,
        profile_id="shared_ev_profile_a",
        owner_mode="external",
        owner="external",
    )

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass, _Entry(), {**_generic_params(), "vehicle_id": "shared_ev_profile_a"}
        )
    )

    assert result is False
    hass.services.async_call.assert_not_awaited()


def test_physical_evac_id_cannot_bypass_selected_profile_for_direct_start(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_sigenergy_charger", start)

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass, entry, {"charger_type": "sigenergy", "vehicle_id": "sigenergy_charger"}
        )
    )

    assert result is False
    start.assert_not_awaited()


def test_selected_logical_evac_id_reaches_canonical_direct_start_command(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_start_sigenergy_charger", start)

    result = asyncio.run(
        actions._action_start_ev_charging(
            hass, entry, {"charger_type": "sigenergy", "vehicle_id": "shared_ev_profile_a"}
        )
    )

    assert result is True
    assert start.await_args is not None
    assert start.await_args.args[2]["vehicle_id"] == "sigenergy_charger"
    assert start.await_args.args[2]["logical_vehicle_id"] == "shared_ev_profile_a"


def test_physical_evac_id_cannot_bypass_selected_profile_for_direct_stop(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_stop_sigenergy_charger", stop)

    result = asyncio.run(
        actions._action_stop_ev_charging(
            hass, entry, {"charger_type": "sigenergy", "vehicle_id": "sigenergy_charger"}
        )
    )

    assert result is False
    stop.assert_not_awaited()


def test_selected_logical_evac_stop_claims_physical_lease_before_write(monkeypatch):
    hass = _Hass()
    _attach_stop_store(hass)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    leases_at_write = []

    async def capture_lease_at_write(*_args, **_kwargs):
        _lease_id, lease = ownership.get_ev_ownership(hass, entry, "sigenergy_charger")
        leases_at_write.append(lease)
        return True

    stop = AsyncMock(side_effect=capture_lease_at_write)
    monkeypatch.setattr(actions, "_stop_sigenergy_charger", stop)

    assert asyncio.run(
        actions._action_stop_ev_charging(
            hass, entry, {"charger_type": "sigenergy", "vehicle_id": "shared_ev_profile_a"}
        )
    ) is False  # EVAC acknowledgement is not stop evidence.

    assert actions.is_shared_stop_fenced(hass, entry, "sigenergy_charger")
    assert len(leases_at_write) == 1
    assert leases_at_write[0] is not None
    assert leases_at_write[0]["owner"] == "powersync"
    assert leases_at_write[0]["active_profile_id"] == "shared_ev_profile_a"
    assert stop.await_args is not None
    assert stop.await_args.args[2]["vehicle_id"] == "sigenergy_charger"


def test_physical_evac_id_cannot_bypass_selected_profile_for_direct_current_write(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", set_amps)

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"charger_type": "sigenergy", "vehicle_id": "sigenergy_charger", "amps": 8},
        )
    )

    assert result is False
    set_amps.assert_not_awaited()


def test_selected_logical_evac_id_reaches_canonical_direct_current_command(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", set_amps)

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"charger_type": "sigenergy", "vehicle_id": "shared_ev_profile_a", "amps": 8},
        )
    )

    assert result is True
    assert set_amps.await_args is not None
    assert set_amps.await_args.args[2]["vehicle_id"] == "sigenergy_charger"
    assert set_amps.await_args.args[2]["logical_vehicle_id"] == "shared_ev_profile_a"


def test_unknown_selection_cannot_issue_direct_evac_current_write(monkeypatch):
    hass = _Hass(selector_state="unknown")
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", set_amps)

    result = asyncio.run(
        actions._action_set_ev_charging_amps(
            hass,
            entry,
            {"charger_type": "sigenergy", "vehicle_id": "shared_ev_profile_a", "amps": 8},
        )
    )

    assert result is False
    set_amps.assert_not_awaited()


def test_selected_logical_evac_id_reaches_canonical_current_command(monkeypatch):
    hass = _Hass()
    entry = _Entry()
    entry.options = {
        **entry.options,
        "generic_charger_enabled": False,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }
    set_amps = AsyncMock(return_value=True)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", set_amps)
    monkeypatch.setattr(actions, "_start_sigenergy_charger", start)

    result = asyncio.run(
        actions._set_vehicle_amps(
            hass, entry, "shared_ev_profile_a", 8, {"charger_type": "sigenergy"}
        )
    )

    assert result is True
    assert set_amps.await_args.args[2]["vehicle_id"] == "sigenergy_charger"
    assert set_amps.await_args.args[2]["logical_vehicle_id"] == "shared_ev_profile_a"


@pytest.mark.parametrize(
    ("outgoing_soc", "expected_end_soc"),
    (("46", 46), ("unavailable", None)),
)
def test_fresh_idle_handoff_finalizes_outgoing_profile_with_only_its_live_soc(
    monkeypatch, outgoing_soc, expected_end_soc
):
    hass = _Hass(selector_state="tesla", profile_a_soc=outgoing_soc)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_soc_entity": "sensor.tesla_soc",
    }
    states = {
        "sensor.connected_vehicle": _State("tesla"),
        "sensor.tank_soc": _State(outgoing_soc),
        # Incoming B's valid sample must not be written into A's final history.
        "sensor.tesla_soc": _State("88"),
        "switch.shared_ev": _State("on"),
        "number.shared_ev_amps": _State("6"),
    }
    states["number.shared_ev_amps"].attributes = {"min": 6, "max": 32}
    hass.states = SimpleNamespace(get=states.get)
    old_params = {
        **_generic_params(),
        "vehicle_id": "generic_ev",
        "vehicle_vin": "generic_ev",
        "logical_vehicle_id": "shared_ev_profile_a",
        "active_logical_vehicle_id": "shared_ev_profile_a",
        "shared_loadpoint_binding": True,
        "dynamic_mode": "battery_target",
        "owner_mode": "scheduled",
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {
        "generic_ev": {
            "active": True,
            "active_profile_id": "shared_ev_profile_a",
            "params": old_params,
            "current_amps": 8,
            "session_id": "outgoing-session",
        }
    }
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")
    reconciler = importlib.import_module("power_sync.automations.external_session_reconciler")
    monkeypatch.setattr(
        reconciler,
        "generic_observation_from_hass",
        lambda *_args, **_kwargs: SimpleNamespace(fresh=True, charging=False),
    )
    monkeypatch.setattr(
        reconciler,
        "reconcile_shared_external_session",
        lambda *_args, **_kwargs: SimpleNamespace(active_profile_id="shared_ev_profile_a"),
    )
    monkeypatch.setattr(reconciler, "persist_reconciliation_state", AsyncMock())
    manager = SimpleNamespace(transfer_idle_session_attribution=AsyncMock(return_value=True))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    assert asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            entry,
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_b",
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
            },
        )
    ) is False  # Outgoing cleanup is not an incoming start.
    hass.services.async_call.assert_not_awaited()

    handoff = manager.transfer_idle_session_attribution.await_args.kwargs
    assert handoff["from_vehicle_id"] == "shared_ev_profile_a"
    assert handoff["to_vehicle_id"] == "shared_ev_profile_b"
    assert handoff["end_soc"] == expected_end_soc
    if expected_end_soc is None:
        assert handoff["end_soc_entity"] is None
        assert handoff["end_soc_time"] is None
        assert handoff["end_soc_source"] is None
    else:
        assert handoff["end_soc_entity"] == "sensor.tank_soc"
        assert handoff["end_soc_source"] == "state"


def test_active_shared_handoff_fences_interleaved_old_periodic_write(monkeypatch):
    """The old callback cannot write after handoff begins but before its stop returns."""
    hass = _Hass()
    entry = _Entry()
    old_params = {
        **_generic_params(),
        "dynamic_mode": "battery_target",
        "fixed_charge_amps": 16,
    }
    timer_cancelled = []
    old_state = {
        "active": True,
        "active_profile_id": "shared_ev_profile_a",
        "params": old_params,
        "current_amps": 8,
        "cancel_timer": lambda: timer_cancelled.append("periodic"),
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {"generic_ev": old_state}
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)

    actions._fence_shared_handoff_runtime(
        hass, entry.entry_id, "generic_ev", old_state
    )
    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, "generic_ev"))

    assert timer_cancelled == ["periodic"]
    assert old_state["handoff_settling"] is True
    assert old_state["active"] is False
    assert old_state["params"] is old_params
    assert hass.data["power_sync"][entry.entry_id]["dynamic_ev_state"]["generic_ev"] is old_state
    set_amps.assert_not_awaited()


def test_active_shared_handoff_stops_outgoing_profile_before_incoming_profile_can_run(monkeypatch):
    """A selector change authorizes A's physical stop, not B's policy."""
    hass = _Hass(selector_state="tesla")
    _attach_stop_store(hass)
    entry = _Entry()
    old_params = {
        **_generic_params(),
        "vehicle_id": "generic_ev",
        "vehicle_vin": "generic_ev",
        "logical_vehicle_id": "shared_ev_profile_a",
        "active_logical_vehicle_id": "shared_ev_profile_a",
        "shared_loadpoint_binding": True,
        "dynamic_mode": "battery_target",
        "owner_mode": "scheduled",
    }
    old_state = {
        "active": True,
        "active_profile_id": "shared_ev_profile_a",
        "params": old_params,
        "current_amps": 8,
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {"generic_ev": old_state}
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")

    reconciler = importlib.import_module(
        "power_sync.automations.external_session_reconciler"
    )
    monkeypatch.setattr(
        reconciler,
        "generic_observation_from_hass",
        lambda *_args, **_kwargs: SimpleNamespace(fresh=True, charging=True),
    )
    monkeypatch.setattr(
        reconciler,
        "reconcile_shared_external_session",
        lambda *_args, **_kwargs: SimpleNamespace(active_profile_id="shared_ev_profile_a"),
    )


    result = asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            entry,
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_b",
                "dynamic_mode": "battery_target",
                "owner_mode": "scheduled",
            },
        )
    )

    assert result is False
    assert actions.is_shared_stop_fenced(hass, entry, "generic_ev")
    assert ownership.get_ev_ownership(hass, entry, "generic_ev")[1]["active_profile_id"] == "shared_ev_profile_a"
    hass.services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.shared_ev"}, blocking=True
    )


@pytest.mark.parametrize(
    ("outgoing_soc", "expected_end_soc"),
    (("46", 46), ("unavailable", None)),
)
def test_live_physical_handoff_ends_only_outgoing_profile_with_its_soc(
    monkeypatch, outgoing_soc, expected_end_soc
):
    """Confirmed physical handoff writes A's final live SoC, never B's sample."""
    hass = _Hass(selector_state="tesla", profile_a_soc=outgoing_soc)
    _attach_stop_store(hass)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_soc_entity": "sensor.tesla_soc",
    }
    states = {
        "sensor.connected_vehicle": _State("tesla"),
        "sensor.tank_soc": _State(outgoing_soc),
        "sensor.tesla_soc": _State("88"),
        "switch.shared_ev": _State("on"),
        "number.shared_ev_amps": _State("6"),
    }
    states["number.shared_ev_amps"].attributes = {"min": 6, "max": 32}
    hass.states = SimpleNamespace(get=states.get)
    old_params = {
        **_generic_params(),
        "vehicle_id": "generic_ev",
        "vehicle_vin": "generic_ev",
        "logical_vehicle_id": "shared_ev_profile_a",
        "active_logical_vehicle_id": "shared_ev_profile_a",
        "shared_loadpoint_binding": True,
        "dynamic_mode": "battery_target",
        "owner_mode": "scheduled",
    }
    actions._dynamic_ev_state.clear()
    actions._dynamic_ev_state[entry.entry_id] = {
        "generic_ev": {
            "active": True,
            "active_profile_id": "shared_ev_profile_a",
            "params": old_params,
            "current_amps": 8,
            "session_id": "outgoing-session",
        }
    }
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")
    reconciler = importlib.import_module("power_sync.automations.external_session_reconciler")
    monkeypatch.setattr(
        reconciler,
        "generic_observation_from_hass",
        lambda *_args, **_kwargs: SimpleNamespace(fresh=True, charging=True),
    )
    monkeypatch.setattr(
        reconciler,
        "reconcile_shared_external_session",
        lambda *_args, **_kwargs: SimpleNamespace(active_profile_id="shared_ev_profile_a"),
    )

    manager = SimpleNamespace(
        _session_lock=asyncio.Lock(),
        active_sessions={"generic_ev": SimpleNamespace(id="outgoing-session")},
        _end_session_unlocked=AsyncMock(),
    )
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass,
        entry,
        {
            **_generic_params(),
            "vehicle_id": "shared_ev_profile_b",
            "dynamic_mode": "battery_target",
            "owner_mode": "scheduled",
        },
    )) is False

    manager._end_session_unlocked.assert_not_awaited()
    assert actions.is_shared_stop_fenced(hass, entry, "generic_ev")
    hass.services.async_call.assert_awaited_once_with(
        "switch", "turn_off", {"entity_id": "switch.shared_ev"}, blocking=True
    )
    power = _State("0")
    power.attributes = {"unit_of_measurement": "W"}
    setattr(power, "last_reported", datetime.now(timezone.utc))
    states["sensor.shared_ev_power"] = power
    asyncio.run(actions.async_reconcile_pending_shared_stops(hass, entry))
    assert not actions.is_shared_stop_fenced(hass, entry, "generic_ev")
    manager._end_session_unlocked.assert_awaited_once_with(
        "generic_ev", "profile handoff", expected_end_soc,
        "sensor.tank_soc" if expected_end_soc is not None else None,
        states["sensor.tank_soc"].last_updated.isoformat() if expected_end_soc is not None else None,
        "state" if expected_end_soc is not None else None,
        fresh_idle=True,
    )


@pytest.mark.parametrize("charger_type,physical", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
def test_shared_free_grid_starts_with_optimizer_zero(monkeypatch, charger_type, physical):
    hass, entry = _Hass(), _Entry()
    entry.options = dict(entry.options)
    if charger_type == "sigenergy":
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True, sigenergy_charger_type="evac")
    hass.states.get("sensor.connected_vehicle").last_changed = datetime.now(timezone.utc)
    actions.record_smart_schedule_effective_authorization(
        entry, "shared_ev_profile_a", allowed=True, source="grid_free", hass=hass
    )
    monkeypatch.setattr(actions, "_optimizer_planned_ev_charge_kw", lambda *args: 0.0)
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_vehicle_amps", set_amps)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix", lambda _hass: None)
    result = asyncio.run(actions._action_start_ev_charging_dynamic(
        hass, entry, {**_generic_params(), "charger_type": charger_type, "vehicle_id": "shared_ev_profile_a",
                      "owner_mode": "smart_schedule", "dynamic_mode": "battery_target",
                      "fixed_charge_amps": 8, "min_charge_amps": 6,
                      "max_charge_amps": 8, "voltage": 230, "phases": 1}))
    assert result is True
    assert set_amps.await_count == 1
    assert set_amps.await_args is not None
    assert set_amps.await_args.args[2:4] == (physical, 8)


def test_shared_dynamic_session_keeps_logical_identity_for_periodic_rate_and_stop(monkeypatch):
    """A shared runtime carries its selected profile through later physical writes."""
    hass = _Hass()
    entry = _Entry()
    actions._dynamic_ev_state.clear()

    start_set_amps = AsyncMock(return_value=True)
    original_set_amps = actions._set_vehicle_amps
    monkeypatch.setattr(actions, "_set_vehicle_amps", start_set_amps)
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix", lambda _hass: None)

    assert asyncio.run(
        actions._action_start_ev_charging_dynamic(
            hass,
            entry,
            {
                **_generic_params(),
                "vehicle_id": "shared_ev_profile_a",
                "dynamic_mode": "battery_target",
                "fixed_charge_amps": 8,
                "max_charge_amps": 8,
            },
        )
    ) is True

    state = actions._dynamic_ev_state[entry.entry_id]["generic_ev"]
    runtime_params = state["params"]
    assert runtime_params["logical_vehicle_id"] == "shared_ev_profile_a"
    assert runtime_params["active_logical_vehicle_id"] == "shared_ev_profile_a"
    assert runtime_params["shared_loadpoint_binding"] is True

    # Simulate the later controller tick using the persisted runtime params.
    monkeypatch.setattr(actions, "_set_vehicle_amps", original_set_amps)
    state["current_amps"] = 0
    monkeypatch.setattr(
        actions, "_generic_charger_ready_for_start", lambda _hass, _params: (True, None)
    )
    monkeypatch.setattr(
        actions, "_clear_ble_dynamic_session_if_unplugged", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        actions, "_release_dynamic_tesla_if_away", AsyncMock(return_value=False)
    )
    periodic_set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_vehicle_amps", periodic_set_amps)
    assert asyncio.run(
        actions._dynamic_ev_update(hass, entry, entry.entry_id, "generic_ev")
    ) is None
    periodic_set_amps.assert_awaited_once_with(
        hass, entry, "generic_ev", 8, runtime_params
    )

    # Its dynamic stop uses the same persisted identity to reach the physical key.
    monkeypatch.setattr(actions, "_set_vehicle_amps", original_set_amps)
    # Acknowledgement alone leaves the shared physical session pending.
    assert asyncio.run(
        actions._action_stop_ev_charging_dynamic(
            hass,
            entry,
            {"vehicle_id": "generic_ev", "stop_charging": True},
        )
    ) is False
    assert hass.services.async_call.await_args_list[-1].args == (
        "switch", "turn_off", {"entity_id": "switch.shared_ev"}
    )

    # The physical pseudo-ID is still not a substitute for a logical profile.
    assert asyncio.run(
        actions._set_vehicle_amps(hass, entry, "generic_ev", 8, _generic_params())
    ) is False


@pytest.mark.parametrize(
    ("charger_type", "binding_id", "profile_soc", "expected_soc"),
    [
        ("generic", "generic_ev", "42", 42),
        ("sigenergy", "sigenergy_charger", "42", 42),
        ("generic", "generic_ev", "unavailable", None),
        ("sigenergy", "sigenergy_charger", "unavailable", None),
    ],
)
def test_managed_shared_start_records_only_selected_profiles_live_soc(
    monkeypatch, charger_type, binding_id, profile_soc, expected_soc
):
    hass = _Hass(profile_a_soc=profile_soc)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    if charger_type == "sigenergy":
        entry.options.update(
            generic_charger_enabled=False,
            sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac",
        )
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_b": {"value": 88, "source": "cache"}
    }
    actions._dynamic_ev_state.clear()
    monkeypatch.setattr(actions, "_set_vehicle_amps", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_resolve_teslemetry_bt_prefix", lambda _hass: None)
    manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id="managed")))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    assert asyncio.run(actions._action_start_ev_charging_dynamic(
        hass,
        entry,
        {
            **(_generic_params() if charger_type == "generic" else {"charger_type": "sigenergy"}),
            "vehicle_id": "shared_ev_profile_a",
            "dynamic_mode": "battery_target",
            "fixed_charge_amps": 8,
            "max_charge_amps": 8,
        },
    )) is True

    call = manager.start_session.await_args.kwargs
    assert call["vehicle_id"] == "shared_ev_profile_a"
    assert call["logical_vehicle_id"] == "shared_ev_profile_a"
    assert call["loadpoint_id"] == binding_id
    assert call["start_soc"] == expected_soc
    if expected_soc is None:
        assert "start_soc_entity" not in call
        assert "start_soc_time" not in call
        assert "start_soc_source" not in call
    else:
        assert call["start_soc_entity"] == "sensor.tank_soc"
        assert call["start_soc_time"] == hass.states.get("sensor.tank_soc").last_updated.isoformat()
        assert call["start_soc_source"] == "state"


@pytest.mark.parametrize(
    ("charger_type", "binding_id", "profile_soc", "expected_soc"),
    [
        ("generic", "generic_ev", "42", 42),
        ("sigenergy", "sigenergy_charger", "42", 42),
        ("generic", "generic_ev", "unavailable", None),
        ("sigenergy", "sigenergy_charger", "unavailable", None),
    ],
)
@pytest.mark.parametrize(
    ("adopt_name", "mode"),
    [
        ("_adopt_observed_solar_surplus_shared_session", "solar_surplus"),
        ("_adopt_observed_scheduled_shared_session", "scheduled"),
        ("_adopt_observed_smart_schedule_shared_session", "smart_schedule"),
        ("_adopt_observed_price_level_shared_session", "price_level"),
    ],
)
def test_adopted_shared_starts_record_only_selected_profiles_live_soc(
    monkeypatch, charger_type, binding_id, profile_soc, expected_soc, adopt_name, mode
):
    hass = _Hass(profile_a_soc=None if profile_soc == "unavailable" else profile_soc)
    entry = _Entry()
    entry.options = {
        **entry.options,
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
    }
    if charger_type == "sigenergy":
        entry.options.update(
            generic_charger_enabled=False,
            sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac",
        )
    selected_state = hass.states.get("sensor.tank_soc")
    hass.data["power_sync"]["entry-1"]["shared_profile_soc_metadata"] = {
        "shared_ev_profile_b": {"value": 88, "source": "cache"}
    }
    actions._dynamic_ev_state.clear()
    manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id="adopted")))
    sessions = types.ModuleType("power_sync.automations.ev_charging_session")
    sessions.get_session_manager = lambda: manager
    monkeypatch.setitem(sys.modules, sessions.__name__, sessions)

    assert asyncio.run(getattr(actions, adopt_name)(
        hass,
        entry,
        binding_id=binding_id,
        active_profile_id="shared_ev_profile_a",
        selected_params={"charger_type": charger_type},
        observed_at=datetime(2026, 10, 10, tzinfo=timezone.utc),
    )) is True

    call = manager.start_session.await_args.kwargs
    assert call["vehicle_id"] == "shared_ev_profile_a"
    assert call["logical_vehicle_id"] == "shared_ev_profile_a"
    assert call["loadpoint_id"] == binding_id
    assert call["mode"] == mode
    assert call.get("start_soc") == expected_soc
    if expected_soc is None:
        assert "start_soc_entity" not in call
    else:
        assert call["start_soc_entity"] == "sensor.tank_soc"
        assert call["start_soc_time"] == selected_state.last_updated.isoformat()
        assert call["start_soc_source"] == "state"


@pytest.mark.parametrize(
    ("charger_type", "boundary"),
    (
        ("generic", "start"),
        ("generic", "stop"),
        ("generic", "current"),
        ("sigenergy", "start"),
        ("sigenergy", "stop"),
        ("sigenergy", "current"),
    ),
)
def test_active_cycle_budget_blocks_competing_direct_shared_command_before_io(
    monkeypatch, charger_type, boundary
):
    """Every direct Generic/EVAC boundary consumes the active cycle token."""
    hass = _Hass()
    entry = _Entry()
    if charger_type == "sigenergy":
        entry.options = {
            **entry.options,
            "generic_charger_enabled": False,
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_type": "evac",
        }

    physical_id = "generic_ev" if charger_type == "generic" else "sigenergy_charger"
    first = {
        "charger_type": charger_type,
        "shared_loadpoint_binding": True,
        "logical_vehicle_id": "shared_ev_profile_a",
    }
    competitor = {
        "charger_type": charger_type,
        "shared_loadpoint_binding": True,
        "logical_vehicle_id": "shared_ev_profile_b",
        "active_logical_vehicle_id": "shared_ev_profile_b",
        "vehicle_id": physical_id,
    }
    if charger_type == "generic":
        competitor.update(
            charger_switch_entity="switch.shared_ev",
            charger_amps_entity="number.shared_ev_amps",
        )

    async def resolve(*_args, **_kwargs):
        return physical_id, competitor

    monkeypatch.setattr(actions, "_resolve_shared_loadpoint_direct_command", resolve)
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)
    assert actions._reserve_automated_shared_loadpoint_sequence(hass, entry, first) is True

    if charger_type == "generic":
        monkeypatch.setattr(actions, "_generic_charger_ready_for_start", lambda *_args: (True, None))
        monkeypatch.setattr(actions, "_normalize_generic_charger_amps", lambda *_args: 8)
        write = AsyncMock(return_value=True)
        if boundary == "start":
            monkeypatch.setattr(actions, "_start_generic_charger_switch", write)
        elif boundary == "current":
            monkeypatch.setattr(actions, "_set_generic_charger_amps_entity", write)
    else:
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(actions, "_with_sigenergy_charger_capabilities", lambda *_args: competitor)
        if boundary == "start":
            monkeypatch.setattr(actions, "_start_sigenergy_charger", write)
        elif boundary == "stop":
            monkeypatch.setattr(actions, "_stop_sigenergy_charger", write)
        else:
            monkeypatch.setattr(actions, "_set_sigenergy_charger_amps", write)

    if boundary == "start":
        result = asyncio.run(actions._action_start_ev_charging(hass, entry, competitor))
    elif boundary == "stop":
        result = asyncio.run(actions._action_stop_ev_charging(hass, entry, competitor))
    else:
        result = asyncio.run(
            actions._action_set_ev_charging_amps(
                hass, entry, {**competitor, "amps": 8}
            )
        )

    assert result is False
    if boundary == "stop" and charger_type == "generic":
        hass.services.async_call.assert_not_awaited()
    else:
        write.assert_not_awaited()


@pytest.mark.parametrize(
    "transition",
    ("selector_change", "idle_handoff", "live_handoff", "external_owner", "stale_cycle"),
)
def test_delayed_shared_generic_start_readback_cannot_revive_superseded_authority(
    transition,
):
    """A late Generic acknowledgement needs the original selected lease and cycle."""
    hass = _Hass()
    entry = _Entry()
    params = {
        **_generic_params(),
        "vehicle_id": "generic_ev",
        "logical_vehicle_id": "shared_ev_profile_a",
        "active_logical_vehicle_id": "shared_ev_profile_a",
        "shared_loadpoint_binding": True,
        "owner_mode": "scheduled",
    }
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)
    assert actions._reserve_automated_shared_loadpoint_sequence(hass, entry, params) is True
    marker = {"cancelled": False}
    params["_generic_pending_start"] = marker
    hass.data["power_sync"][entry.entry_id]["_pending_generic_ev_starts"] = {
        "generic_ev": marker
    }
    _claim_shared_loadpoint(hass, profile_id="shared_ev_profile_a")

    if transition in ("selector_change", "idle_handoff", "live_handoff"):
        hass.states.get("sensor.connected_vehicle").state = "tesla"
    if transition == "idle_handoff":
        ownership.claim_ev_ownership(
            hass,
            entry,
            "generic_ev",
            owner_mode="scheduled",
            extra={"active_profile_id": "shared_ev_profile_b"},
        )
    elif transition == "live_handoff":
        existing = {
            "active": False,
            "handoff_settling": True,
            "active_profile_id": "shared_ev_profile_a",
        }
        actions._dynamic_ev_state[entry.entry_id] = {"generic_ev": existing}
    elif transition == "external_owner":
        ownership.claim_ev_ownership(
            hass,
            entry,
            "generic_ev",
            owner="external",
            owner_mode="external",
            extra={"active_profile_id": "shared_ev_profile_a"},
        )
    elif transition == "stale_cycle":
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)

    still_authorized = getattr(actions, "_generic_shared_start_still_authorized", None)
    assert still_authorized is not None
    assert still_authorized(hass, entry, "generic_ev", params) is False


def test_delayed_shared_generic_readback_is_rechecked_before_start_succeeds(monkeypatch):
    """Selector movement while awaiting readback must fail the accepted start."""
    hass = _Hass()
    entry = _Entry()
    params = {
        **_generic_params(),
        "vehicle_id": "shared_ev_profile_a",
        "owner_mode": "scheduled",
        "require_physical_start_confirmation": True,
    }

    async def delayed_fresh_readback(*_args, **_kwargs):
        hass.states.get("sensor.connected_vehicle").state = "tesla"
        return True, "sensor.shared_ev_status=charging"

    monkeypatch.setattr(actions, "_generic_charger_ready_for_start", lambda *_args: (True, None))
    monkeypatch.setattr(actions, "_normalize_generic_charger_amps", lambda *_args: 8)
    monkeypatch.setattr(actions, "_start_generic_charger_switch", AsyncMock(return_value=True))
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", delayed_fresh_readback)

    assert asyncio.run(
        actions._set_vehicle_amps(hass, entry, "shared_ev_profile_a", 8, params)
    ) is False


@pytest.mark.parametrize(("charger_type", "physical_id"), (("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")))
def test_external_session_guarded_stop_uses_selected_profile_route(monkeypatch, charger_type, physical_id):
    hass = _Hass()
    _attach_stop_store(hass)
    entry = _Entry()
    params = {"charger_type": charger_type, "vehicle_id": "shared_ev_profile_a"}
    if charger_type == "generic":
        params["charger_switch_entity"] = "switch.shared_ev"
    else:
        entry.options = {**entry.options, "generic_charger_enabled": False, "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac"}
        write = AsyncMock(return_value=True)
        monkeypatch.setattr(actions, "_stop_sigenergy_charger", write)
    ownership.claim_ev_ownership(
        hass,
        entry,
        physical_id,
        owner="external",
        owner_mode="external",
        extra={"active_profile_id": "shared_ev_profile_a"},
    )

    assert asyncio.run(actions._stop_external_shared_session_guarded(hass, entry, params)) is False
    assert actions.is_shared_stop_fenced(hass, entry, physical_id)
    if charger_type == "generic":
        hass.services.async_call.assert_awaited_once_with("switch", "turn_off", {"entity_id": "switch.shared_ev"}, blocking=True)
    else:
        assert write.await_args.args[2]["vehicle_id"] == physical_id
        assert write.await_args.args[2]["active_logical_vehicle_id"] == "shared_ev_profile_a"
