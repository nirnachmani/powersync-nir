"""Logical shared-loadpoint records preserve the Android vehicle shape."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_ev_vehicle_status import _Hass, _State, _power_sync_module


_REQUIRED_ANDROID_FIELDS = {
    "id",
    "vehicle_id",
    "vin",
    "display_name",
    "model",
    "battery_level",
    "charging_state",
    "charge_limit_soc",
    "charger_power",
    "is_online",
    "is_plugged_in",
    "data_updated_at",
}


def _shared_entry(*, backend: str = "generic"):
    options = {
        "ev_provider": "tesla_ble",
        "shared_loadpoint_connected_vehicle_entity": "select.connected_ev",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
        "shared_loadpoint_profile_b_soc_entity": "sensor.tesla_soc",
    }
    if backend == "generic":
        options.update({"generic_charger_enabled": True})
    else:
        options.update(
            {
                "sigenergy_charger_enabled": True,
                "sigenergy_charger_type": "evac",
            }
        )
    return SimpleNamespace(entry_id="entry-1", data={}, options=options)


def test_shared_generic_projection_replaces_physical_record_with_selected_profile():
    power_sync = _power_sync_module()
    entry = _shared_entry()
    hass = _Hass(
        [
            _State("select.connected_ev", "tank"),
            _State("sensor.tank_soc", "64"),
            _State("sensor.tesla_soc", "31"),
        ],
        config_entries=[entry],
    )
    physical = {
        "id": "generic_ev",
        "vehicle_id": "generic_ev",
        "vin": None,
        "display_name": "EV",
        "model": None,
        "battery_level": 99,
        "charging_state": "Charging",
        "charge_limit_soc": None,
        "charger_power": 7.2,
        "is_online": True,
        "is_plugged_in": True,
        "data_updated_at": "2026-10-11T00:00:00+00:00",
        "source": "generic_charger",
        "brand": "generic",
    }

    records = power_sync._project_shared_logical_vehicles(hass, entry, physical)

    assert [record["id"] for record in records] == [
        "shared_ev_profile_a",
        "shared_ev_profile_b",
    ]
    assert [record["vehicle_id"] for record in records] == [
        "shared_ev_profile_a",
        "shared_ev_profile_b",
    ]
    assert [record["display_name"] for record in records] == ["Tank", "Tesla"]
    assert all(_REQUIRED_ANDROID_FIELDS <= record.keys() for record in records)
    assert records[0]["battery_level"] == 64
    assert records[1]["battery_level"] == 31
    assert records[0]["is_plugged_in"] is True
    assert records[0]["charging_state"] == "Charging"
    assert records[0]["charger_power"] == 7.2
    assert records[1]["is_plugged_in"] is False
    assert records[1]["charging_state"] == "Disconnected"
    assert records[1]["charger_power"] is None


def test_shared_evac_projection_keeps_both_soc_when_selection_is_unknown():
    power_sync = _power_sync_module()
    entry = _shared_entry(backend="evac")
    hass = _Hass(
        [
            _State("select.connected_ev", "unknown"),
            _State("sensor.tank_soc", "unavailable"),
            _State("sensor.tesla_soc", "47.5"),
        ],
        config_entries=[entry],
    )
    physical = {
        "id": "sigenergy_charger",
        "vehicle_id": "sigenergy_charger",
        "vin": None,
        "display_name": "Sigenergy EVAC",
        "model": "EVAC",
        "battery_level": 80,
        "charging_state": "Charging",
        "charge_limit_soc": None,
        "charger_power": 11.0,
        "is_online": True,
        "is_plugged_in": True,
        "data_updated_at": "2026-10-11T00:00:00+00:00",
        "source": "sigenergy_charger",
    }

    records = power_sync._project_shared_logical_vehicles(hass, entry, physical)

    assert [record["battery_level"] for record in records] == [None, 47.5]
    assert all(record["is_plugged_in"] is False for record in records)
    assert all(record["charging_state"] == "Disconnected" for record in records)
    assert all(record["charger_power"] is None for record in records)


def test_shared_profile_projection_does_not_claim_unselected_physical_status_when_idle():
    power_sync = _power_sync_module()
    entry = _shared_entry()
    hass = _Hass(
        [
            _State("select.connected_ev", "tesla"),
            _State("sensor.tank_soc", "55"),
            _State("sensor.tesla_soc", "bad"),
        ],
        config_entries=[entry],
    )
    physical = {
        "id": "generic_ev",
        "vehicle_id": "generic_ev",
        "charging_state": "Disconnected",
        "charger_power": 0.0,
        "is_online": True,
        "is_plugged_in": False,
        "data_updated_at": "2026-10-11T00:00:00+00:00",
    }

    records = power_sync._project_shared_logical_vehicles(hass, entry, physical)

    assert records[0]["battery_level"] == 55
    assert records[1]["battery_level"] is None
    assert records[0]["is_plugged_in"] is False
    assert records[1]["is_plugged_in"] is False
    assert records[1]["charging_state"] == "Disconnected"


def test_vehicle_list_route_replaces_shared_generic_row_without_a_third_record():
    power_sync = _power_sync_module()
    entry = _shared_entry()
    hass = _Hass(
        [
            _State("select.connected_ev", "tank"),
            _State("sensor.tank_soc", "64"),
            _State("sensor.tesla_soc", "31"),
        ],
        entry_data={
            "automation_store": SimpleNamespace(
                _data={
                    "vehicle_charging_configs": [
                        {"vehicle_id": "shared_ev_profile_a", "battery_capacity_kwh": 82},
                        {"vehicle_id": "shared_ev_profile_b", "battery_capacity_kwh": 57},
                    ]
                }
            )
        },
        config_entries=[entry],
    )
    power_sync._generic_charger_observation_from_config = lambda *_args, **_kwargs: {
        "ev_power_kw": 7.2,
        "ev_soc": 99,
        "is_connected": True,
        "is_charging": True,
    }
    power_sync._configured_sigenergy_charger_state = lambda _entry: None
    power_sync.web.json_response = lambda data, **_kwargs: data

    response = asyncio.run(power_sync.EVVehiclesView(hass).get(None))

    vehicles = response["vehicles"]
    assert [vehicle["vehicle_id"] for vehicle in vehicles] == [
        "shared_ev_profile_a",
        "shared_ev_profile_b",
    ]
    assert all(vehicle["vehicle_id"] != "generic_ev" for vehicle in vehicles)
    assert vehicles[0]["battery_level"] == 64
    assert vehicles[1]["battery_level"] == 31
    assert vehicles[0]["charger_power"] == 7.2
    assert vehicles[1]["charger_power"] is None
    assert [vehicle["effective_battery_capacity_kwh"] for vehicle in vehicles] == [82, 57]
    assert [vehicle["battery_capacity_source"] for vehicle in vehicles] == ["manual", "manual"]


def test_stale_generic_manual_ev_id_is_rejected_before_config_lookup():
    power_sync = _power_sync_module()
    entry = _shared_entry()
    hass = _Hass([_State("select.connected_ev", "tank")], config_entries=[entry])
    view = power_sync.EVVehicleCommandView(hass)
    view._get_vehicle_charging_config = lambda *_ids: None
    assert view._manual_action_params("generic_ev") == {"_shared_loadpoint_rejected": True}
    assert view._manual_action_params(None) == {"_shared_loadpoint_rejected": True}
    assert view._manual_action_params("shared_ev_profile_a") == {"_shared_loadpoint_rejected": True}


def test_command_route_resolves_selected_logical_path_and_rejects_stale_url(monkeypatch):
    power_sync = _power_sync_module()
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    entry = _shared_entry()
    calls = []
    async def stop(_self, identity):
        calls.append(identity)
        return True, "stopped"
    monkeypatch.setattr(power_sync.EVVehicleCommandView, "_stop_charging", stop)
    class Request:
        def __init__(self, vin=None):
            self.vin = vin
        async def json(self):
            return {"command": "stop_charging", "vin": self.vin}

    hass = _Hass([_State("select.connected_ev", "tank")], config_entries=[entry])
    view = power_sync.EVVehicleCommandView(hass)
    assert asyncio.run(view.post(Request(), "shared_ev_profile_a"))["success"] is True
    assert calls == ["shared_ev_profile_a"]
    for path, body in (("generic_ev", None), ("generic_ev", "shared_ev_profile_a"),
                       ("shared_ev_profile_b", None), ("_default", None),
                       ("1", "generic_ev"),
                       ("shared_ev_profile_a", "generic_ev")):
        assert asyncio.run(view.post(Request(body), path))["success"] is False
    assert calls == ["shared_ev_profile_a"]
    unknown = _Hass([_State("select.connected_ev", "unknown")], config_entries=[entry])
    assert asyncio.run(power_sync.EVVehicleCommandView(unknown).post(
        Request(), "shared_ev_profile_a"))["success"] is False
    assert calls == ["shared_ev_profile_a"]


def test_vehicle_settings_view_parks_old_ev_record_but_keeps_stored_data(monkeypatch):
    power_sync = _power_sync_module()
    stored = [
        {"vehicle_id": "generic_ev", "charger_type": "generic", "active_charging_mode": "solar"},
        {"vehicle_id": "shared_ev_profile_a", "charger_type": "generic", "display_name": "GWM Tank 500"},
        {"vehicle_id": "shared_ev_profile_b", "charger_type": "generic", "display_name": "Future EV"},
    ]
    store = SimpleNamespace(_data={"vehicle_charging_configs": stored})
    hass = _Hass([], entry_data={"automation_store": store}, config_entries=[_shared_entry()])
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    result = asyncio.run(power_sync.VehicleChargingConfigView(hass).get(None))
    assert result["success"] is True
    assert [item["vehicle_id"] for item in result["configs"]] == [
        "shared_ev_profile_a", "shared_ev_profile_b",
    ]
    assert stored[0]["active_charging_mode"] == "solar"

    class OldVehicleRequest:
        async def json(self):
            return {"vehicle_id": "generic_ev", "active_charging_mode": "boost"}
    rejected = asyncio.run(power_sync.VehicleChargingConfigView(hass).post(OldVehicleRequest()))
    assert rejected["success"] is False
    assert stored[0]["active_charging_mode"] == "solar"


def test_logical_profile_capacity_does_not_inherit_shared_charger_fallback(monkeypatch):
    power_sync = _power_sync_module()
    entry = _shared_entry()
    entry.options["generic_charger_battery_capacity_kwh"] = 37.1
    store = SimpleNamespace(_data={"vehicle_charging_configs": [
        {"vehicle_id": "generic_ev", "charger_type": "generic",
         "charger_fallback_battery_capacity_kwh": 37.1},
        {"vehicle_id": "shared_ev_profile_a", "charger_type": "generic",
         "battery_capacity_kwh": 37.1},
        {"vehicle_id": "shared_ev_profile_b", "charger_type": "generic",
         "battery_capacity_kwh": None,
         "charger_fallback_battery_capacity_kwh": 37.1},
    ]})
    hass = _Hass([_State("select.connected_ev", "tesla")],
                 entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    configs = asyncio.run(power_sync.VehicleChargingConfigView(hass).get(None))["configs"]
    by_id = {item["vehicle_id"]: item for item in configs}
    assert by_id["shared_ev_profile_a"]["effective_battery_capacity_kwh"] == 37.1
    assert by_id["shared_ev_profile_a"]["battery_capacity_source"] == "manual"
    assert by_id["shared_ev_profile_b"]["effective_battery_capacity_kwh"] != 37.1
    assert by_id["shared_ev_profile_b"]["battery_capacity_source"] == "default_estimate"
    assert by_id["shared_ev_profile_b"]["charger_fallback_battery_capacity_kwh"] is None
    assert store._data["vehicle_charging_configs"][0]["charger_fallback_battery_capacity_kwh"] == 37.1
    shared = importlib.import_module("power_sync.automations.shared_loadpoint")
    status = shared.project_shared_loadpoint_status(
        hass, entry, {"loadpoints": [{"loadpoint_id": "generic_ev"}]},
        vehicle_configs=store._data["vehicle_charging_configs"],
    )["loadpoints"][0]
    assert status["vehicle_id"] == "shared_ev_profile_b"
    assert status["effective_battery_capacity_kwh"] != 37.1
    assert status["battery_capacity_source"] == "default_estimate"


def test_vehicle_opportunistic_value_edit_is_independent_of_smart_and_sibling(monkeypatch):
    power_sync = _power_sync_module()
    a, b = 'shared_ev_profile_a', 'shared_ev_profile_b'
    first = {'vehicle_id': a, 'charger_type': 'generic', 'external_control_policy': 'override'}
    second = {'vehicle_id': b, 'charger_type': 'generic', 'opportunistic_value': {'fixed_cents': 55}}
    class Store:
        _data = {'vehicle_charging_configs': [first, second]}
        async def async_save(self):
            pass
    store = Store()
    hass = _Hass([], entry_data={'automation_store': store}, config_entries=[_shared_entry()])
    monkeypatch.setattr(power_sync.web, 'json_response', lambda body, **kwargs: (kwargs.get('status', 200), body))
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    def unexpected_ownership(*args):
        raise AssertionError('a value-only edit must not inspect or change EV ownership')
    monkeypatch.setattr(ownership, 'get_ev_ownerships', unexpected_ownership)
    view = power_sync.VehicleChargingConfigView(hass)
    curve = {'shape': 'logarithmic', 'below_cutoff_cents': 100,
             'cutoff_soc_percent': 50, 'decline_start_cents': 35, 'full_soc_cents': 20}
    async def post(fields):
        async def json():
            return {'vehicle_id': a, 'opportunistic_value': fields}
        return await view.post(SimpleNamespace(json=json))
    status, body = asyncio.run(post(curve))
    assert status == 200 and body['success'] is True
    _, body = asyncio.run(view.get(None))
    by_id = {item['vehicle_id']: item for item in body['configs']}
    assert all(by_id[a]['opportunistic_value'][key] == val for key, val in curve.items())
    assert by_id[b]['opportunistic_value'] == second['opportunistic_value']
    assert asyncio.run(post({**curve, 'full_soc_cents': 36}))[0] == 400
    assert store._data['vehicle_charging_configs'][0]['opportunistic_value']['full_soc_cents'] == 20


@pytest.mark.parametrize("backend", ["generic", "evac"])
def test_return_threshold_only_edits_exact_vehicle_and_rolls_back_on_save_failure(monkeypatch, backend):
    power_sync = _power_sync_module()
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    first = {"vehicle_id": a, "external_control_policy": "override", "max_amps": 16}
    second = {"vehicle_id": b, "return_prompt_threshold": 5}
    saved = []
    reopt = []

    class Store:
        _data = {"vehicle_charging_configs": [first, second]}
        fail = False

        async def async_save(self):
            if self.fail:
                raise OSError("save failed")
            saved.append(self._data["vehicle_charging_configs"])

    store = Store()
    coordinator = SimpleNamespace(_schedule_settings_reoptimization=lambda: reopt.append(True))
    hass = _Hass([], config_entries=[entry], entry_data={
        "automation_store": store, "store": SimpleNamespace(), "optimization_coordinator": coordinator,
    })
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **kw: (kw.get("status", 200), body))
    ev_return = importlib.import_module("power_sync.optimization.ev_return")
    monkeypatch.setattr(ev_return, "supported_vehicle_sources", lambda _hass, candidate, ids: {
        key: object() for key in ids if candidate is entry and key in (a, b)
    })
    view = power_sync.VehicleChargingConfigView(hass)
    payload = {"entry_id": entry.entry_id, "vehicle_id": a, "return_prompt_threshold": 18.7}

    def post(**edits):
        async def body():
            return {**payload, **edits}
        return asyncio.run(view.post(SimpleNamespace(json=body)))

    assert post(entry_id="other")[0] == 409
    assert post(vehicle_id="generic_ev")[0] == 409
    assert post(vehicle_id=a.upper())[0] == 409
    assert post(max_amps=32)[0] == 400
    assert not saved and not reopt
    status, body = post()
    assert status == 200 and body["config"] == {**first, "return_prompt_threshold": 18.5}
    assert saved == [[body["config"], second]]
    assert coordinator._smart_availability_generation == 1
    status, body = asyncio.run(view.get(None))
    assert status == 200
    configs = {item["vehicle_id"]: item for item in body["configs"]}
    assert configs[a]["return_prompt_threshold"] == 18.5 and configs[b]["return_prompt_threshold"] == 5
    store.fail = True
    assert post(return_prompt_threshold=0)[0] == 500
    assert store._data["vehicle_charging_configs"] is saved[0]
    assert reopt == [True]


def test_logical_capacity_post_round_trip_and_selected_status_are_per_profile(monkeypatch):
    power_sync = _power_sync_module()
    shared = importlib.import_module("power_sync.automations.shared_loadpoint")
    entry = _shared_entry()
    entry.options["generic_charger_battery_capacity_kwh"] = 37.1
    class Store:
        _data = {"vehicle_charging_configs": [
            {"vehicle_id": "generic_ev", "charger_type": "generic",
             "charger_fallback_battery_capacity_kwh": 37.1},
            {"vehicle_id": "shared_ev_profile_a", "charger_type": "generic"},
            {"vehicle_id": "shared_ev_profile_b", "charger_type": "generic",
             "charger_fallback_battery_capacity_kwh": 37.1},
        ]}
        async def async_save(self):
            pass
    store = Store()
    hass = _Hass([_State("select.connected_ev", "tesla")],
                 entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    view = power_sync.VehicleChargingConfigView(hass)
    class Request:
        async def json(self):
            return {"vehicle_id": "shared_ev_profile_b", "battery_capacity_kwh": 71}

    assert asyncio.run(view.post(Request()))["success"] is True
    configs = {c["vehicle_id"]: c for c in store._data["vehicle_charging_configs"]}
    assert configs["shared_ev_profile_b"]["battery_capacity_kwh"] == 71
    assert configs["shared_ev_profile_b"].get("charger_fallback_battery_capacity_kwh") is None
    assert configs["generic_ev"]["charger_fallback_battery_capacity_kwh"] == 37.1
    response = {c["vehicle_id"]: c for c in asyncio.run(view.get(None))["configs"]}
    assert response["shared_ev_profile_b"]["effective_battery_capacity_kwh"] == 71
    assert response["shared_ev_profile_b"]["battery_capacity_source"] == "manual"
    assert response["shared_ev_profile_a"]["battery_capacity_source"] == "default_estimate"
    status = shared.project_shared_loadpoint_status(
        hass, entry, {"loadpoints": [{"loadpoint_id": "generic_ev", "vehicle_id": "generic_ev"}]},
        vehicle_configs=store._data["vehicle_charging_configs"],
    )["loadpoints"][0]
    assert status["vehicle_id"] == "shared_ev_profile_b"
    assert status["effective_battery_capacity_kwh"] == 71
    assert status["battery_capacity_source"] == "manual"


def test_app_projects_current_physical_entities_without_storing_per_ev_copies(monkeypatch):
    power_sync = _power_sync_module()
    entry = _shared_entry()
    entry.options.update({
        "generic_charger_switch_entity": "switch.current",
        "generic_charger_amps_entity": "number.current",
        "generic_charger_status_entity": "sensor.current",
        "generic_charger_power_entity": "sensor.power",
    })
    class Store:
        _data = {"vehicle_charging_configs": [
            {"vehicle_id": "shared_ev_profile_a", "charger_type": "generic",
             "charger_switch_entity": "switch.old", "battery_capacity_kwh": 37.1},
            {"vehicle_id": "shared_ev_profile_b", "charger_type": "generic"},
        ]}
        async def async_save(self):
            pass
    store = Store()
    hass = _Hass([], entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    view = power_sync.VehicleChargingConfigView(hass)
    configs = {row["vehicle_id"]: row for row in asyncio.run(view.get(None))["configs"]}
    for config in configs.values():
        assert config["charger_switch_entity"] == "switch.current"
        assert config["charger_amps_entity"] == "number.current"
        assert config["charger_status_entity"] == "sensor.current"
        assert config["charger_power_entity"] == "sensor.power"
    assert store._data["vehicle_charging_configs"][0]["charger_switch_entity"] == "switch.old"

    class Request:
        async def json(self):
            return {"vehicle_id": "shared_ev_profile_b", "battery_capacity_kwh": 72,
                    "charger_switch_entity": "switch.current"}
    assert asyncio.run(view.post(Request()))["success"] is True
    by_id = {row["vehicle_id"]: row for row in store._data["vehicle_charging_configs"]}
    assert by_id["shared_ev_profile_b"]["battery_capacity_kwh"] == 72
    assert by_id["shared_ev_profile_b"].get("charger_switch_entity") is None

    class WrongRequest:
        async def json(self):
            return {"vehicle_id": "shared_ev_profile_b", "charger_switch_entity": "switch.wrong"}
    assert asyncio.run(view.post(WrongRequest()))["success"] is False
    assert by_id["shared_ev_profile_b"]["battery_capacity_kwh"] == 72

    class WrongBackend:
        async def json(self):
            return {"vehicle_id": "shared_ev_profile_b", "charger_type": "ocpp"}
    assert asyncio.run(view.post(WrongBackend()))["success"] is False
    assert store._data["vehicle_charging_configs"][1]["charger_type"] == "generic"


def test_price_level_projection_keeps_logical_ev_capacity_manual():
    import ast
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "custom_components/power_sync/automations/ev_charging_planner.py"
    source = path.read_text()
    tree = ast.parse(source)
    method = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "collect_projection_snapshots")
    body = ast.get_source_segment(source, method)
    assert body is not None
    assert "PROFILE_A_ID, PROFILE_B_ID" in body
    assert "charger_fallback_capacity_kwh=(None if logical_profile" in body
    assert "or logical_profile" in body


def test_charging_schedule_preview_uses_each_logical_evs_capacity(monkeypatch):
    power_sync = _power_sync_module()
    entry = _shared_entry()
    entry.options["generic_charger_battery_capacity_kwh"] = 37.1
    store = SimpleNamespace(_data={"vehicle_charging_configs": [
        {"vehicle_id": "shared_ev_profile_a", "charger_type": "generic",
         "battery_capacity_kwh": 82},
        {"vehicle_id": "shared_ev_profile_b", "charger_type": "generic"},
    ]})
    hass = _Hass([], entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    captured = []
    class Planner:
        async def plan_charging(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(to_dict=lambda: kwargs["resolved_capacity"].to_dict())
    view = power_sync.ChargingScheduleView(hass)
    view._get_planner = lambda: Planner()
    view._get_effective_max_grid_price = lambda *_args: None
    async def charger_power(*_args):
        return 7.0
    view._get_vehicle_planning_charger_power_kw = charger_power
    for profile, expected in (("shared_ev_profile_a", 82), ("shared_ev_profile_b", 60)):
        response = asyncio.run(view.get(SimpleNamespace(query={
            "vehicle_id": profile, "current_soc": "40", "target_soc": "80",
        })))
        assert response["success"] is True
        assert captured[-1]["resolved_capacity"].effective_battery_capacity_kwh == expected
        assert captured[-1]["resolved_capacity"].battery_capacity_source == (
            "manual" if profile.endswith("a") else "default_estimate"
        )


@pytest.mark.parametrize("backend", ["generic", "evac"])
def test_android_schedule_preview_reuses_exact_adopted_plan_without_mutating_drafts(monkeypatch, backend):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    hass = _Hass([_State("select.connected_ev", "tank")], config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    now = datetime(2026, 7, 24, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(smart.dt_util, "now", lambda: now)
    opts = {"enabled": True, "target_soc": 80, "priority": smart.ChargingPriority.COST_OPTIMIZED}
    executor._settings = {key: smart.AutoScheduleSettings(vehicle_id=key, **opts) for key in (a, b)}
    state = executor.get_state(a)
    sibling_state = executor.get_state(b)
    target = (now + timedelta(hours=2)).isoformat()
    draft = state.current_plan = smart.ChargingPlan(a, 40, 80, target, 2.4, estimated_grid_kwh=2.4)
    adopted = smart.ChargingPlan(a, 40, 80, target, 2.4, estimated_solar_kwh=2.4)
    runtime = hass.data.setdefault("power_sync", {}).setdefault(entry.entry_id, {})
    runtime["optimization_coordinator"] = SimpleNamespace(
        _enabled=True, _current_schedule=SimpleNamespace(last_updated=now),
        _adopted_smart_handover={a: {"input_plan": draft, "plan": adopted, "schedule_updated": now}},
    )

    async def regenerate(vehicle, settings, detached, **kwargs):
        assert vehicle == b and detached is not sibling_state
        assert settings is not executor._settings[b]
        assert kwargs["preview"] is True
        detached.current_plan = smart.ChargingPlan(b, kwargs["current_soc"], 80, target, 4.8)

    monkeypatch.setattr(executor, "_regenerate_plan", regenerate)
    monkeypatch.setattr(smart, "get_auto_schedule_executor", lambda: executor)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    view = power_sync.ChargingScheduleView(hass)
    fallback = AsyncMock(return_value=smart.ChargingPlan(a, 40, 90, None, 9.0))
    view._get_planner = lambda: SimpleNamespace(plan_charging=fallback)
    view._get_vehicle_planning_charger_power_kw = AsyncMock(return_value=7.0)

    def query(vehicle, target_soc):
        return asyncio.run(view.get(SimpleNamespace(query={
            "vehicle_id": vehicle, "current_soc": "40", "target_soc": str(target_soc),
        })))

    assert query(a, 80) == {"success": True, "schedule": adopted.to_dict()}
    assert query(b, 80)["schedule"]["energy_needed_kwh"] == 4.8
    fallback.assert_not_awaited()
    assert executor.get_state(a).current_plan is draft
    assert executor.get_state(b).current_plan is None
    assert query(a, 90)["schedule"]["target_soc"] == 90
    fallback.assert_awaited_once()
    assert fallback.call_args.kwargs["preview"] is True


def test_smart_solar_preview_routes_use_planned_battery_without_changing_saved_draft(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc)
    deadline = now + timedelta(hours=1)
    entry = _shared_entry()
    profile = "shared_ev_profile_a"
    schedule = SimpleNamespace(last_updated=now, actions=[SimpleNamespace(
        timestamp=now, action="charge", battery_charge_w=100, soc=.95,
    )])
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=60),
                                  current_schedule=schedule)
    hass = _Hass([_State("select.connected_ev", "tank")], entry_data={
        "optimization_coordinator": coordinator,
        "solar_surplus_config": {"allow_parallel_charging": True, "max_battery_charge_rate_kw": 15,
                                 "household_buffer_kw": 1},
    }, config_entries=[entry])
    monkeypatch.setattr(smart.dt_util, "now", lambda: now)
    monkeypatch.setattr(smart.dt_util, "DEFAULT_TIME_ZONE", timezone.utc, raising=False)
    monkeypatch.setattr(smart.SolarForecaster, "get_solar_forecast", AsyncMock(return_value=[{"pv_estimate_kw": 14}]))
    monkeypatch.setattr(smart.LoadProfileEstimator, "update_from_history", AsyncMock())
    monkeypatch.setattr(smart.LoadProfileEstimator, "estimate_load_at_hour", lambda *_: (1., 1.))
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    planner = smart.ChargingPlanner(hass, entry)
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[smart.PriceForecast(
        now.isoformat(), 31., 0., "peak",
    )])
    forecast = AsyncMock(wraps=planner.surplus_forecaster.forecast_surplus)
    monkeypatch.setattr(planner.surplus_forecaster, "forecast_surplus", forecast)
    executor = smart.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, "_resolve_effective_charger_capability", AsyncMock(return_value=None))
    monkeypatch.setattr(smart, "get_auto_schedule_executor", lambda: executor)
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 80
    settings.priority = smart.ChargingPriority.SOLAR_ONLY
    settings.departure_times[now.weekday()] = "12:00"
    state = executor.get_state(profile)
    view = power_sync.ChargingScheduleView(hass)

    async def check():
        surplus = await power_sync.SurplusForecastView(hass).get(SimpleNamespace(query={"hours": "1"}))
        assert surplus["forecast"][0]["surplus_kw"] == 11.9
        for count, target in enumerate((80, 90), start=1):
            preview = await view.get(SimpleNamespace(query={
                "vehicle_id": profile, "current_soc": "40", "target_soc": str(target),
                "target_time": deadline.isoformat(), "priority": "solar_only",
            }))
            assert preview["success"] and preview["schedule"]["estimated_solar_kwh"] > 0
            assert preview["schedule"]["target_soc"] == target and forecast.await_count == count
            assert forecast.call_args.kwargs == {"use_battery_plan": True}
            assert state.current_plan is None and settings.target_soc == 80
        await executor._regenerate_plan(profile, settings, state, current_soc=40)
        assert state.current_plan.estimated_solar_kwh == 0
        assert forecast.call_args.kwargs == {}
        assert coordinator.current_schedule is schedule

    asyncio.run(check())


def _alternate_target_preview(monkeypatch, backend, *, shared, available_kw):
    """Use the real GET, executor reservations and planner slot budget."""
    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend) if shared else SimpleNamespace(
        entry_id="entry-1", data={}, options={
            "generic_charger_enabled": True, "sigenergy_charger_enabled": True,
            "sigenergy_charger_type": "evac",
        },
    )
    own, other = (("shared_ev_profile_a", "shared_ev_profile_b") if shared else
                  (("generic_ev", "sigenergy_charger") if backend == "generic" else
                   ("sigenergy_charger", "generic_ev")))
    charger_type = "sigenergy" if backend == "evac" else "generic"
    other_type = charger_type if shared else ("generic" if backend == "evac" else "sigenergy")
    store = SimpleNamespace(_data={"vehicle_charging_configs": [
        {"vehicle_id": own, "charger_type": charger_type, "voltage": 230, "phases": 3,
         "min_amps": 6, "max_amps": 32},
        {"vehicle_id": other, "charger_type": other_type},
    ]})
    hass = _Hass([_State("select.connected_ev", "tank")], entry_data={"automation_store": store},
                 config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    for vehicle, kind in ((own, charger_type), (other, other_type)):
        executor._settings[vehicle] = smart.AutoScheduleSettings(
            vehicle_id=vehicle, enabled=True, target_soc=80, charger_type=kind,
        )
    other_state = executor.get_state(other)
    other_plan = other_state.current_plan = SimpleNamespace(windows=[SimpleNamespace(
        start_time="2026-12-29T14:00:00+00:00", end_time="2026-12-29T15:00:00+00:00",
        estimated_power_kw=2.3,
    )])
    tested_hour = "2026-12-29T14:00:00+00:00"
    captured = {}

    async def evaluate_slot(**kwargs):
        captured.update(kwargs)
        inputs = {key: kwargs[key] for key in (
            "reserved_ev_power_schedule", "charging_power_step_kw", "minimum_charging_power_kw",
        ) if key in kwargs}
        kw = smart.ChargingPlanner._get_available_ev_power(
            SimpleNamespace(_get_grid_capacity_kw=lambda: available_kw), tested_hour,
            kwargs["charger_power_kw"], {}, **inputs,
        )
        return SimpleNamespace(to_dict=lambda: {"preview_kw": kw})

    executor.planner.plan_charging = evaluate_slot
    monkeypatch.setattr(smart, "get_auto_schedule_executor", lambda: executor)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    response = asyncio.run(power_sync.ChargingScheduleView(hass).get(SimpleNamespace(query={
        "vehicle_id": own, "current_soc": "40", "target_soc": "90", "priority": "cost_optimized",
    })))
    assert response["success"] and captured["preview"] is True
    assert captured["vehicle_id"] == own and captured["target_soc"] == 90
    assert executor._settings[own].target_soc == 80
    assert executor.get_state(own).current_plan is None and other_state.current_plan is other_plan
    return captured, response["schedule"]["preview_kw"], smart.datetime.fromisoformat(tested_hour)


@pytest.mark.parametrize("backend", ["generic", "evac"])
@pytest.mark.parametrize("shared", [False, True])
def test_custom_preview_reserves_only_distinct_loadpoints(monkeypatch, backend, shared):
    captured, power, when = _alternate_target_preview(monkeypatch, backend, shared=shared, available_kw=8.0)
    assert power == pytest.approx(7.59 if shared else 5.52)
    reserved = captured["reserved_ev_power_schedule"]
    assert reserved.power_at(when) == pytest.approx(0.0 if shared else 2.3)


@pytest.mark.parametrize("backend", ["generic", "evac"])
@pytest.mark.parametrize("available_kw,expected_kw", [(3.95, 0.0), (5.70, 5.52)])
def test_custom_preview_uses_charger_current_step_and_floor(monkeypatch, backend, available_kw, expected_kw):
    captured, power, _ = _alternate_target_preview(monkeypatch, backend, shared=True, available_kw=available_kw)
    assert power == pytest.approx(expected_kw)
    assert captured["charging_power_step_kw"] == pytest.approx(0.69)
    assert captured["minimum_charging_power_kw"] == pytest.approx(4.14)


@pytest.mark.parametrize("mode,view_name,executor_name,corrupt,price_field", [
    ("scheduled_charging", "ScheduledChargingSettingsView", "ScheduledChargingExecutor",
     {"start_time": "24:00"}, "max_price_cents"),
    ("price_level_charging", "PriceLevelChargingSettingsView", "PriceLevelChargingExecutor",
     {"home_battery_minimum": -1}, "opportunity_price_cents"),
])
def test_corrupt_ev_mode_settings_read_the_same_in_http_and_executor(
    monkeypatch, mode, view_name, executor_name, corrupt, price_field,
):
    power_sync = _power_sync_module()
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend="evac")
    raw = {"enabled": True, price_field: "invalid", **corrupt}
    hass = _Hass([], entry_data={"automation_store": SimpleNamespace(_data={mode: raw})},
                 config_entries=[entry])
    runtime = getattr(planner, executor_name)(hass, entry)._get_settings()
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kw: body)
    response = asyncio.run(getattr(power_sync, view_name)(hass, entry).get(None))
    assert response["success"] and response["settings"]["enabled"] is False
    assert {key: runtime[key] for key in response["settings"]} == response["settings"]
    assert runtime[price_field] == 0.0
    assert raw["enabled"] is True and raw[price_field] == "invalid"


@pytest.mark.parametrize("backend", ["generic", "evac"])
@pytest.mark.parametrize("suppressed", [False, True])
def test_failed_smart_settings_save_does_not_publish_candidate(monkeypatch, backend, suppressed):
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    rows = {a: {"vehicle_id": a, "target_soc": 80}, b: {"vehicle_id": b, "target_soc": 67}}
    class Store:
        def __init__(self, hass=None, version=1, key="schedule", *, minor_version=1):
            self.hass, self.version, self.key, self.minor_version = hass, version, key, minor_version
            self.async_load = AsyncMock(return_value={"auto_schedule_settings": rows})
            self.async_save = AsyncMock(side_effect=None if suppressed else OSError("save failed"))

    storage = importlib.import_module("homeassistant.helpers.storage")
    monkeypatch.setattr(storage, "Store", Store)
    store = Store()
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    executor._regenerate_plan = AsyncMock()
    executor.get_settings(b).target_soc = 67
    hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
    monkeypatch.setattr(smart, "get_auto_schedule_executor", lambda: executor)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **kw: (kw.get("status", 200), body))

    view = power_sync.AutoScheduleSettingsView(hass, entry)
    request = SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": a, "target_soc": 51}))
    status, body = asyncio.run(view.post(request))
    assert status == 500 and not body["success"]
    store.async_save.assert_awaited_once()
    executor._regenerate_plan.assert_not_awaited()
    assert executor.get_settings(a).target_soc == rows[a]["target_soc"] == 80
    assert executor.get_settings(b).target_soc == rows[b]["target_soc"] == 67


@pytest.mark.parametrize("backend", ["generic", "evac"])
@pytest.mark.parametrize("resolve_conflict,expected_target", [(False, 90), (True, 45)])
def test_trip_advice_is_opt_in_to_read_and_guarded_to_exact_entry_and_profile(
    monkeypatch, backend, resolve_conflict, expected_target,
):
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    store = SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
    executor.get_settings(a).enabled = True
    executor.get_settings(b).enabled = True
    advice = {"suggestions": [{"kind": "target_soc", "suggested": 90, "auto_applicable": True}],
              "conflicts": [{"kind": "target_unreachable_without_grid", "weekday": 0,
                             "battery_only_target_soc": 45, "auto_applicable": False}],
              "auto_apply": False}
    monkeypatch.setattr(executor, "setting_suggestions", lambda _key: advice)
    executor._regenerate_plan = AsyncMock()
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **kw: (kw.get("status", 200), body))
    status = power_sync.AutoScheduleStatusView(hass, entry)
    settings = power_sync.AutoScheduleSettingsView(hass, entry)
    assert "trip_suggestions" not in asyncio.run(status.get(None))[1]
    # The Android settings editor reads the preference, not trip-derived advice.
    assert "auto_apply_suggestions" in asyncio.run(settings.get(None))[1]["settings"][a]
    result = asyncio.run(status.get(SimpleNamespace(query={"trip_suggestions": "1"})))[1]
    envelope = result["trip_suggestions"]
    assert envelope == {"entry_id": entry.entry_id, "vehicles": {
        a: {**advice, "vehicle_id": a}, b: {**advice, "vehicle_id": b},
    }}
    payload = {"entry_id": entry.entry_id, "vehicle_id": a, "expected_trip_suggestions": envelope["vehicles"][a]}
    if resolve_conflict:
        payload["trip_conflict_resolution"] = {"weekday": 0, "action": "set_target_soc"}
    def post(data):
        return asyncio.run(settings.post(SimpleNamespace(json=AsyncMock(return_value=data))))
    assert post({**payload, "entry_id": "another"})[0] == 409
    assert post({**payload, "vehicle_id": b})[0] == 409
    store.async_save.assert_not_awaited()
    assert post(payload)[0] == 200
    saved = store.async_save.await_args.args[0]["auto_schedule_settings"]
    assert saved[a]["target_soc"] == expected_target
    assert saved[b]["target_soc"] == 80
    executor._regenerate_plan.assert_awaited_once()


@pytest.mark.parametrize("backend", ["generic", "evac"])
def test_approved_vehicle_wide_policy_migrates_on_load_and_round_trips(monkeypatch, backend):
    from copy import deepcopy
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    stored = {"auto_schedule_settings": {
        a: {"enabled": True, "priority": "cost_optimized", "target_soc": 80,
            "consume_battery_level": 35, "min_battery_to_start": 40,
            "departure_priorities": {"3": "solar_only", "5": "solar_only"},
            "departure_times": {"3": "07:30", "5": "08:00"}, "max_grid_price_cents": 35},
        b: {"enabled": False, "target_soc": 67, "priority": "solar_only",
            "limit_grid_import": True, "consume_battery_level": 35},
    }, "cached_vehicle_soc": {
        key: {"soc": soc, "updated": datetime.now(timezone.utc).isoformat()}
        for key, soc in ((a, 43), (b, 58))
    }}

    async def save(data):
        stored.update(deepcopy(data))

    store = SimpleNamespace(async_load=AsyncMock(side_effect=lambda: deepcopy(stored)),
                            async_save=AsyncMock(side_effect=save))
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    monkeypatch.setattr(smart, "discover_all_tesla_vehicles", AsyncMock(return_value=[]))
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, status=200: (status, body))

    async def run():
        executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
        hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
        executor._regenerate_plan = AsyncMock()
        await executor.load_settings(store)
        settings = executor.get_settings(a)
        assert all(settings.get_effective_priority(day).value == "cost_optimized" for day in (3, 5, 6))
        assert all(settings.get_effective_consume_battery_level(day) == 0 for day in (3, 5, 6))
        assert settings.departure_times == {3: "07:30", 5: "08:00"}
        assert executor.get_state(a).last_known_soc == 43 and executor.get_state(b).last_known_soc == 58
        assert stored["auto_schedule_settings"][a]["charge_from"] == "cheapest"
        assert "departure_priorities" not in stored["auto_schedule_settings"][a]
        sibling = deepcopy(stored["auto_schedule_settings"][b])
        assert sibling["target_soc"] == 67 and not sibling["enabled"]
        assert sibling["charge_from"] == "solar_only"
        assert executor.get_settings(b).get_effective_preserve_home_battery(5)
        assert executor.get_settings(b).get_effective_consume_battery_level(5) == 0
        assert store.async_save.await_count == 1

        editor = power_sync.AutoScheduleSettingsView(hass, entry)
        async def post(**updates):
            return await editor.post(SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": a, **updates})))

        status, result = await post(charge_from="solar_battery", home_battery_floor=35,
                                    expected_settings={"charge_from": "cheapest"})
        assert status == 200 and result["settings"]["home_battery_floor"] == 35
        assert all(settings.get_effective_limit_grid_import(day) for day in (3, 5, 6))
        assert all(settings.get_effective_consume_battery_level(day) == 35 for day in (3, 5, 6))
        assert (await post(charge_from="solar_only", expected_settings={"charge_from": "cheapest"}))[0] == 409
        assert (await post(departure_priorities={"3": "solar_only"}))[0] == 400
        assert stored["auto_schedule_settings"][b] == sibling

        fresh = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
        await fresh.load_settings(store)
        assert fresh.get_settings(a).to_dict()["charge_from"] == "solar_battery"
        assert fresh.get_settings(a).get_effective_consume_battery_level(6) == 35
        assert store.async_save.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["generic", "evac"])
def test_canonical_smart_schedule_mobile_contract(monkeypatch, backend):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    other = {"vehicle_id": b, "target_soc": 67, "unrelated": "leave as stored"}
    stored = {"auto_schedule_settings": {a: {"future_setting": 12}, b: deepcopy(other)}}

    async def save(data):
        stored.update(deepcopy(data))

    store = SimpleNamespace(async_load=AsyncMock(side_effect=lambda: deepcopy(stored)),
                            async_save=AsyncMock(side_effect=save))
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    executor._regenerate_plan = AsyncMock()
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["auto_schedule_executor"] = executor
    executor.get_settings(a).departure_priorities = {3: "solar_only"}
    executor.get_settings(a).min_battery_to_start = 40
    executor.get_settings(a).consume_battery_level = 35
    executor.get_settings(a).auto_apply_suggestions = False
    executor.get_settings(b).target_soc = 67
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, status=200: (status, body))
    editor = power_sync.AutoScheduleSettingsView(hass, entry)
    status = power_sync.AutoScheduleStatusView(hass, entry)
    contract = json.loads((Path(__file__).parent / "contracts/android_app/fixtures"
                           / "upstream-2.12.1903-smart-schedule.json").read_text())
    assert editor.url == contract["settings_route"] and status.url == contract["status_route"]

    async def post(**body):
        return await editor.post(SimpleNamespace(json=AsyncMock(return_value=body)))

    async def run():
        source = contract["source_fields"]
        for view in (editor, status):
            code, data = await view.get(None)
            assert code == 200
            row = data["settings"][a]
            assert {k: row[k] for k in source} == source
            assert row["auto_apply_suggestions"] is False
            assert data["settings"][b]["target_soc"] == 67
        assert (await post(**source, target_soc=61))[0] == 400  # needs explicit profile
        assert (await post(vehicle_id="unknown", **source))[0] == 400
        assert (await post(vehicle_id=a, entry_id="elsewhere", **source))[0] == 409
        assert (await post(vehicle_id=a, **{**source, "charge_from": "solar_only"}, target_soc=61))[0] == 400
        assert (await post(vehicle_id=a, **{**source, "charge_from": "solar_battery"}))[0] == 400
        assert (await post(vehicle_id=a, **{**source, "grid_after_floor": True}))[0] == 400
        assert (await post(vehicle_id=a, **{**source, "home_battery_floor": True}))[0] == 400
        assert (await post(vehicle_id=a, **{**source, "must_reach_by_departure": True}))[0] == 400
        assert (await post(vehicle_id=a, **source, target_soc=61, consume_battery_level=0))[0] == 400
        store.async_save.assert_not_awaited()

        body = {**source, **contract["editable_common_fields"]}
        code, result = await post(vehicle_id=a, **body, expected_settings={"charge_from": "cheapest", "target_soc": 80})
        assert code == 200 and {k: result["settings"][k] for k in body} == body
        saved = stored["auto_schedule_settings"][a]
        assert saved["min_battery_to_start"] == 40 and saved["consume_battery_level"] == 35
        assert saved["departure_priorities"] == {"3": "solar_only"}
        assert saved["future_setting"] == 12
        assert not source.keys() & saved.keys()
        assert stored["auto_schedule_settings"][b] == other
        assert (await post(vehicle_id=a, **body, expected_settings={"target_soc":80}))[0] == 200
        assert (await post(vehicle_id=a, **{**body, "target_soc":70}, expected_settings={"target_soc":80}))[0] == 409
        assert store.async_save.await_count == 1
        fresh = smart.AutoScheduleSettings.from_dict(saved)
        assert fresh.get_effective_priority(3) is smart.ChargingPriority.SOLAR_ONLY
        assert fresh.get_effective_consume_battery_level(4) == 35
        executor._settings[a] = fresh
        for view in (editor, status):
            row = (await view.get(None))[1]["settings"][a]
            assert {k: row[k] for k in body} == body

        code, result = await post(vehicle_id=b, must_reach_by_departure=True,
                                  auto_apply_suggestions=False,
                                  expected_settings={"must_reach_by_departure": False})
        assert code == 200 and result["settings"]["must_reach_by_departure"] is True
        assert result["settings"]["auto_apply_suggestions"] is False
        assert executor.get_settings(b).get_effective_priority(0) is smart.ChargingPriority.TIME_CRITICAL
        assert stored["auto_schedule_settings"][a] == saved

    asyncio.run(run())


def test_concurrent_smart_settings_post_and_toggle_preserve_both_profile_rows(monkeypatch):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend="evac")
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    stored = {"auto_schedule_settings": {b: {"vehicle_id": b, "target_soc": 67}}, "unrelated": {"keep": 1}}
    store = SimpleNamespace(async_load=AsyncMock(side_effect=lambda: deepcopy(stored)))
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    executor._regenerate_plan = AsyncMock()
    hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kw: body)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def save(data):
            started.set()
            await release.wait()
            stored.update(deepcopy(data))

        store.async_save = AsyncMock(side_effect=save)
        edit = SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": a, "target_soc": 52,
                                    "departure_time": "08:01", "departure_days": [1, 4]}))
        toggle = SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": a, "enabled": True}))
        first = asyncio.create_task(power_sync.AutoScheduleSettingsView(hass, entry).post(edit))
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(power_sync.AutoScheduleToggleView(hass, entry).post(toggle))
        await asyncio.sleep(0)
        assert store.async_save.await_count == 1
        release.set()
        posted, toggled = await asyncio.gather(first, second)
        assert posted["success"] and toggled == {"success": True, "vehicle_id": a, "enabled": True}

    asyncio.run(run())
    assert stored["auto_schedule_settings"][a]["target_soc"] == 52
    assert stored["auto_schedule_settings"][a]["departure_times"] == {"1": "08:01", "4": "08:01"}
    assert stored["auto_schedule_settings"][a]["enabled"] is True
    assert stored["auto_schedule_settings"][b] == {"vehicle_id": b, "target_soc": 67}
    assert stored["unrelated"] == {"keep": 1}


@pytest.mark.parametrize("backend", ["generic", "evac"])
def test_guarded_smart_edits_check_latest_settings_inside_store_transaction(monkeypatch, backend):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    key = "departure_max_grid_price_cents"
    stored = {"auto_schedule_settings": {b: {"vehicle_id": b, "target_soc": 67}}}
    store = SimpleNamespace(async_load=AsyncMock(side_effect=lambda: deepcopy(stored)))
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    executor._regenerate_plan = AsyncMock()
    hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, status=200: (status, body))
    editor = power_sync.AutoScheduleSettingsView(hass, entry)
    toggle = power_sync.AutoScheduleToggleView(hass, entry)

    def request(**fields):
        return SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": a, **fields}))

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def save(data):
            started.set()
            await release.wait()
            stored.update(deepcopy(data))

        store.async_save = AsyncMock(side_effect=save)
        first = {key: {"0": -2.125}, "expected_settings": {key: {}}}
        second = {key: {"1": 0}, "expected_settings": {key: {}}}
        writer_a = asyncio.create_task(editor.post(request(**first)))
        await asyncio.wait_for(started.wait(), 2)
        writer_b = asyncio.create_task(editor.post(request(**second)))
        await asyncio.sleep(0)
        assert not writer_b.done()
        release.set()
        ok, stale = await asyncio.gather(writer_a, writer_b)
        assert ok[0] == 200
        assert stale[0] == 409 and stale[1]["code"] == "settings_conflict" and stale[1]["field"] == key
        assert store.async_save.await_count == executor._regenerate_plan.await_count == 1
        assert executor.get_settings(a).to_dict()[key] == {"0": -2.125}
        saved = stored["auto_schedule_settings"]
        assert saved[a][key] == {"0": -2.125} and saved[b]["target_soc"] == 67
        assert "expected_settings" not in saved[a] and "settings_precondition_supported" not in saved[a]
        assert (await editor.get(None))[1]["settings"][a]["settings_precondition_supported"] is True
        assert (await editor.post(request(**first)))[0] == 200
        assert store.async_save.await_count == executor._regenerate_plan.await_count == 1
        for expected in ({}, [], {key: {"7": 0}}, {key: {"0": False}}, {key: {"0": float("nan")}}, {"vehicle_id": a}):
            assert (await editor.post(request(**{key: {}, "expected_settings": expected})))[0] == 400
        assert (await toggle.post(request(expected_settings={"enabled": False})))[0] == 400
        assert (await toggle.post(request(enabled=True, expected_settings={"enabled": False})))[0] == 200
        assert (await toggle.post(request(enabled=True, expected_settings={"enabled": False})))[0] == 200
        assert store.async_save.await_count == 2
        store.async_save.side_effect = OSError("simulated save failure")
        failed, _ = await editor.post(request(**{key: {"0": 0}, "expected_settings": {key: {"0": -2.125}}}))
        assert failed == 500
        assert executor.get_settings(a).to_dict()[key] == stored["auto_schedule_settings"][a][key] == {"0": -2.125}
        store.async_save.side_effect = save
        preserve, consume = "departure_preserve_home_battery", "departure_consume_battery_level"
        assert (await editor.post(request(**{preserve: {"0": True}, "expected_settings": {preserve: {}}})))[0] == 200
        assert stored["auto_schedule_settings"][a][consume] == {}  # still inherited
        assert (await editor.post(request(consume_battery_level=40, expected_settings={"consume_battery_level": 0})))[0] == 400
        assert stored["auto_schedule_settings"][a]["consume_battery_level"] == 0
        code, body = await editor.post(request(**{
            preserve: {"0": False}, consume: {"0": 40},
            "expected_settings": {preserve: {"0": True}, consume: {}},
        }))
        assert code == 200 and body["settings"][preserve] == {"0": False} and body["settings"][consume] == {"0": 40}
        assert stored["auto_schedule_settings"][b]["target_soc"] == 67

    asyncio.run(run())


def test_legacy_smart_battery_rule_writes_preserve_inheritance_and_rollback(monkeypatch):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry()
    profile = "shared_ev_profile_a"
    store = SimpleNamespace(async_save=AsyncMock())
    hass = _Hass([], entry_data={"store": store}, config_entries=[entry])
    executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
    executor._regenerate_plan = AsyncMock()
    hass.data["power_sync"][entry.entry_id]["auto_schedule_executor"] = executor
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, status=200: (status, body))
    editor = power_sync.AutoScheduleSettingsView(hass, entry)

    async def post(**patch):
        return await editor.post(SimpleNamespace(json=AsyncMock(return_value={"vehicle_id": profile, **patch})))

    async def run():
        assert (await post(preserve_home_battery=True))[0] == 200
        code, reply = await post(departure_consume_battery_level={"0": 30})
        assert code == 200 and reply["settings"]["departure_preserve_home_battery"] == {"0": False}
        before = deepcopy(executor.get_settings(profile).to_dict())
        patch = {"departure_preserve_home_battery": {}, "max_grid_price_cents": -2}
        code, reply = await post(**patch)
        assert code == 400 and "Monday" in reply["error"]
        assert executor.get_settings(profile).to_dict() == before
        assert store.async_save.await_count == 2
        with pytest.raises(ValueError, match="Monday"):
            executor.update_settings(profile, patch)
        assert executor.get_settings(profile).to_dict() == before
        assert (await post(**patch, departure_consume_battery_level={}))[0] == 200

        assert (await post(preserve_home_battery=False))[0] == 200
        assert (await post(departure_consume_battery_level={"0": 30}))[0] == 200
        assert (await post(departure_preserve_home_battery={}))[0] == 200
        code, reply = await post(departure_consume_battery_level={"0": 30, "1": 25})
        assert code == 200 and reply["settings"]["departure_preserve_home_battery"] == {"1": False}
        assert (await post(preserve_home_battery=True))[0] == 400

        legacy = smart.AutoScheduleSettings.from_dict({
            "vehicle_id": profile, "preserve_home_battery": True,
            "departure_consume_battery_level": {"0": 30, "1": 40},
            "departure_preserve_home_battery": {"1": False},
        })
        executor._settings[profile] = legacy
        assert legacy.get_effective_consume_battery_level(0) == 0
        assert legacy.get_effective_consume_battery_level(1) == 40
        assert (await post(max_grid_price_cents=-1))[0] == 200
        assert legacy.to_dict()["departure_consume_battery_level"] == {"0": 30, "1": 40}

    asyncio.run(run())


def test_smart_settings_post_distinguishes_pending_draft_and_adopted_plan(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from math import isclose
    from unittest.mock import AsyncMock

    from test_ev_load_profile_bucketing import _extract_coordinator_method

    power_sync = _power_sync_module()
    smart = importlib.import_module('power_sync.automations.ev_charging_planner')
    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    profile = 'shared_ev_profile_a'
    sibling = 'shared_ev_profile_b'
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    slots = [now + timedelta(minutes=5 * i) for i in range(12)]
    selector = SimpleNamespace(entity_id='select.connected_ev', state='tank',
                               last_changed=now - timedelta(minutes=1))
    entry = _shared_entry()
    monkeypatch.setattr(smart.dt_util, 'now', lambda: now)
    monkeypatch.setattr(smart.dt_util, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(smart.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(power_sync.web, 'json_response', lambda body, **_kwargs: body)

    async def scenario():
        saving, saved = asyncio.Event(), asyncio.Event()
        old_planning, finish_old_plan = asyncio.Event(), asyncio.Event()
        persisted = {}

        async def save(data):
            saving.set()
            await saved.wait()
            persisted.update(data)

        store = SimpleNamespace(async_save=save)
        hass = _Hass([selector], entry_data={'store': store}, config_entries=[entry])
        entry_data = hass.data['power_sync'][entry.entry_id]
        planner = smart.ChargingPlanner(hass, entry)
        executor = smart.AutoScheduleExecutor(hass, entry, planner)
        entry_data['auto_schedule_executor'] = executor
        executor._get_vehicle_soc = AsyncMock(return_value=50)
        executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
        monkeypatch.setattr(smart, 'get_auto_schedule_executor', lambda: executor)
        # Distinct draft and adopted kWh make a stale-plan leak observable.
        executor.get_settings(profile).enabled = True
        executor.get_settings(sibling).target_soc = 71
        state = executor.get_state(profile)
        old_draft = smart.ChargingPlan(profile, 50, 80, slots[-1].isoformat(), 1.)
        old_adopted = smart.ChargingPlan(profile, 50, 80, slots[-1].isoformat(), 1., estimated_grid_kwh=.5)
        state.current_plan = old_draft
        requests = []
        coordinator = SimpleNamespace(_enabled=True, hass=hass, config_entry=entry,
            _config=SimpleNamespace(interval_minutes=5),
            _current_schedule=SimpleNamespace(last_updated=now),
            _adopted_smart_handover={profile: {'input_plan': old_draft, 'plan': old_adopted,
                                             'schedule_updated': now}},
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None,
            _schedule_settings_reoptimization=lambda: requests.append('solve'))
        entry_data['optimization_coordinator'] = coordinator
        draft = smart.ChargingPlan(profile, 50, 60, slots[-1].isoformat(), .25, estimated_grid_kwh=.4)

        async def plan(**kwargs):
            if kwargs['target_soc'] == 80:
                old_planning.set()
                await finish_old_plan.wait()
                return old_draft
            return draft

        planner.plan_charging = AsyncMock(side_effect=plan)
        status = power_sync.AutoScheduleStatusView(hass, entry)
        settings = power_sync.AutoScheduleSettingsView(hass, entry)

        class Update:
            async def json(self):
                return {'vehicle_id': profile, 'target_soc': 60,
                        'departure_times': {str(now.weekday()): '00:55'}}

        assert (await status.get(None))['states'][profile]['plan_summary']['estimated_grid_kwh'] == .5
        old_generation = asyncio.create_task(executor._regenerate_plan(
            profile, executor.get_settings(profile), state,
        ))
        await asyncio.wait_for(old_planning.wait(), 2)
        pending = asyncio.create_task(settings.post(Update()))
        try:
            await asyncio.wait_for(saving.wait(), 2)
            finish_old_plan.set()
            await old_generation
            during = await status.get(None)
            # The old policy is still displayed, but no stale draft is authorized.
            assert during['settings'][profile]['target_soc'] == 80
            assert during['states'][profile]['plan_summary'] is None
            assert during['states'][profile]['plan_source'] == 'unavailable'
            assert profile not in coordinator._adopted_smart_handover
        finally:
            finish_old_plan.set()
            await old_generation
            saved.set()
            posted = await pending

        assert posted['success'] and posted['plan_source'] == 'draft'
        assert posted['plan']['target_soc'] == 60
        assert planner.plan_charging.call_args.kwargs['target_soc'] == 60
        assert persisted['auto_schedule_settings'][profile]['target_soc'] == 60
        assert persisted['auto_schedule_settings'][sibling]['target_soc'] == 71
        assert requests == ['solve']
        assert coordinator._smart_availability_generation > 0
        assert (await status.get(None))['states'][profile]['plan_source'] == 'draft'

        intent = battery.EVChargePlan(profile, (0., 3., *(0.,) * 10), .25,
            charge_efficiency=1., min_power_kw=1.4, deadline_requirements=((10, .25),),
            allow_battery=(False,) * 12)
        solver = battery.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_discharge_w=0)
        prices = [.2] * 12
        result = solver.optimize(import_prices=prices, export_prices=[0.] * 12,
            solar_forecast=[0.] * 12, load_forecast=[0.] * 12, current_soc=1.,
            allow_battery_export=False, allow_grid_charge=False, ev_plan=intent,
            schedule_timestamps=slots)
        assert result.feasible and not result.degraded and result.solver_used == 'highs'
        result.schedule.last_updated = now
        coordinator._current_schedule = result.schedule
        coordinator._pending_ev_charge_plan = (intent,)
        coordinator._pending_smart_plan_refs = {profile: draft}
        coordinator._last_display_import_prices = prices
        adopt = _extract_coordinator_method('_adopt_solved_ev_series')
        result.degraded = True
        adopt(coordinator, result)
        failed = (await status.get(None))['states'][profile]
        assert failed['plan_source'] == 'draft'
        assert failed['plan_summary']['estimated_grid_kwh'] == .4
        result.degraded = False
        adopt(coordinator, result)
        accepted = (await status.get(None))['states'][profile]
        assert accepted['plan_source'] == 'adopted'
        assert isclose(accepted['plan_summary']['estimated_grid_kwh'], .25, abs_tol=1e-6)
        assert state.current_plan is draft

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["generic", "evac"])
@pytest.mark.parametrize("independent_ev_kw", [0, 2.30], ids=["one-loadpoint", "different-loadpoint"])
def test_smart_settings_post_does_not_reserve_the_same_loadpoint_twice(
    monkeypatch, backend, independent_ev_kw,
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, Mock

    power_sync = _power_sync_module()
    smart = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    next_hour = now + timedelta(hours=1)
    selector = _State("select.connected_ev", "tesla")
    store = SimpleNamespace(async_save=AsyncMock())
    coordinator = SimpleNamespace(
        _enabled=True, _config=SimpleNamespace(max_grid_import_w=5980),
        _schedule_settings_reoptimization=Mock(),
    )
    hass = _Hass(
        [selector, _State("sensor.tank_soc", "40"), _State("sensor.tesla_soc", "45")],
        entry_data={"store": store, "optimization_coordinator": coordinator},
        config_entries=[entry],
    )
    planner = smart.ChargingPlanner(hass, entry)
    monkeypatch.setattr(smart.dt_util, "now", lambda: now)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    monkeypatch.setattr(planner.surplus_forecaster, "forecast_surplus", AsyncMock(return_value=[]))
    monkeypatch.setattr(planner.price_forecaster, "get_price_forecast", AsyncMock(return_value=[
        smart.PriceForecast(now.isoformat(), 10, 0, "offpeak", next_hour.isoformat()),
    ]))
    executor = smart.AutoScheduleExecutor(hass, entry, planner)
    hass.data['power_sync'][entry.entry_id]['auto_schedule_executor'] = executor
    monkeypatch.setattr(smart, "get_auto_schedule_executor", lambda: executor)
    view = power_sync.AutoScheduleSettingsView(hass, entry)
    profile_a, profile_b = "shared_ev_profile_a", "shared_ev_profile_b"

    async def update(profile):
        async def json():
            return {
                "vehicle_id": profile, "enabled": True, "target_soc": 80,
                "departure_times": {str(now.weekday()): "01:00"},
                "priority": "cost_optimized", "min_charge_amps": 6,
                "max_charge_amps": 26, "voltage": 230, "phases": 1,
                "charger_type": "generic" if backend == "generic" else "sigenergy",
            }
        response = await view.post(SimpleNamespace(json=json))
        assert response["success"] and response["plan_source"] == "draft", response
        return response["plan"]

    async def scenario():
        plan_b = await update(profile_b)
        assert [window["estimated_power_kw"] for window in plan_b["planned_windows"]] == pytest.approx([5.98])
        state_b = executor.get_state(profile_b)
        draft_b = state_b.current_plan
        selector.state = "tank"  # Neither the executor nor the queued solve has reconciled B yet.
        if independent_ev_kw:
            other = "independent_ev"
            executor.get_settings(other).enabled = True
            executor.get_state(other).current_plan = smart.ChargingPlan(
                other, 40, 80, next_hour.isoformat(), 10, windows=[
                    smart.PlannedChargingWindow(
                        now.isoformat(), next_hour.isoformat(), "grid_offpeak",
                        independent_ev_kw, independent_ev_kw, 10, "offpeak_rate",
                    ),
                ],
            )

        plan_a = await update(profile_a)
        assert [window["estimated_power_kw"] for window in plan_a["planned_windows"]] == pytest.approx([
            5.98 - independent_ev_kw,
        ])
        assert state_b.current_plan is draft_b
        assert executor.get_settings(profile_b).enabled
        assert coordinator._schedule_settings_reoptimization.call_count == 2

    asyncio.run(scenario())


def test_shared_smart_toggle_invalidates_adopted_plan_before_save(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, Mock

    power_sync = _power_sync_module()
    smart = importlib.import_module('power_sync.automations.ev_charging_planner')
    profile, sibling = 'shared_ev_profile_a', 'shared_ev_profile_b'
    entry = _shared_entry()
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(smart.dt_util, 'now', lambda: now)
    monkeypatch.setattr(smart.dt_util, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(power_sync.web, 'json_response', lambda body, **_kwargs: body)

    async def scenario():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def save(_data):
            entered.set()
            await finish.wait()

        selector = _State('select.connected_ev', 'tank')
        setattr(selector, 'last_changed', now)
        hass = _Hass([selector], entry_data={'store': SimpleNamespace(async_save=save)}, config_entries=[entry])
        executor = smart.AutoScheduleExecutor(hass, entry, smart.ChargingPlanner(hass, entry))
        hass.data['power_sync'][entry.entry_id]['auto_schedule_executor'] = executor
        monkeypatch.setattr(smart, 'get_auto_schedule_executor', lambda: executor)
        executor.get_settings(profile).enabled = True
        state = executor.get_state(profile)
        draft = smart.ChargingPlan(profile, 50, 80, now.isoformat(), 1.)
        adopted = smart.ChargingPlan(profile, 50, 80, now.isoformat(), 1., estimated_grid_kwh=.5)
        other = executor.get_state(sibling)
        other.current_plan = smart.ChargingPlan(sibling, 50, 70, now.isoformat(), 1.)
        state.current_plan = draft
        state.is_charging = True
        active_window = object()
        state.current_window = active_window
        coordinator = SimpleNamespace(_enabled=True, _smart_availability_generation=4,
            _config=SimpleNamespace(interval_minutes=5), _current_schedule=SimpleNamespace(last_updated=now),
            _adopted_smart_handover={profile: {'input_plan': draft, 'plan': adopted,
                                             'schedule_updated': now, 'selector_changed': now}},
            _schedule_settings_reoptimization=Mock())
        hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
        toggle = power_sync.AutoScheduleToggleView(hass, entry)

        class Request:
            async def json(self):
                return {'vehicle_id': profile, 'enabled': False}

        assert executor.get_execution_plan(profile, state) is adopted
        task = asyncio.create_task(toggle.post(Request()))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert executor.get_settings(profile).enabled
            assert state.current_plan is None
            assert executor.get_execution_plan(profile, state) is None
            assert coordinator._smart_availability_generation > 4
            assert profile not in coordinator._adopted_smart_handover
            assert state.is_charging and state.current_window is active_window
            assert other.current_plan is not None
        finally:
            finish.set()
            response = await task
        assert response == {'success': True, 'vehicle_id': profile, 'enabled': False}
        coordinator._schedule_settings_reoptimization.assert_called_once()

        replacement = smart.ChargingPlan(profile, 50, 60, now.isoformat(), .25)

        async def regenerate(vehicle_id, settings, target_state):
            assert vehicle_id == profile and settings.enabled and target_state is state
            assert not coordinator._adopted_smart_handover
            state.current_plan = replacement

        executor._regenerate_plan = AsyncMock(side_effect=regenerate)
        posted_plans = []
        coordinator._schedule_settings_reoptimization.side_effect = (
            lambda: posted_plans.append(executor.get_execution_plan(profile, state))
        )

        class Reenable:
            async def json(self):
                return {'vehicle_id': profile}

        response = await toggle.post(Reenable())
        assert response == {'success': True, 'vehicle_id': profile, 'enabled': True}
        assert posted_plans == [replacement]

    asyncio.run(scenario())


def test_auto_schedule_keeps_stored_legacy_record_but_refuses_edits(monkeypatch):
    power_sync = _power_sync_module()
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    old_settings = SimpleNamespace(to_dict=lambda: {"enabled": False})
    executor = SimpleNamespace(
        _settings={"generic_ev": old_settings},
        resolve_vehicle_capacity=lambda *_args: None,
        update_settings=lambda *_args: (_ for _ in ()).throw(AssertionError("old EV changed")),
    )
    monkeypatch.setattr(planner, "get_auto_schedule_executor", lambda: executor)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    entry = _shared_entry()
    hass = _Hass([], entry_data={"auto_schedule_executor": executor}, config_entries=[entry])
    settings = asyncio.run(power_sync.AutoScheduleSettingsView(hass, entry).get(None))
    assert settings["settings"] == {"generic_ev": {"enabled": False}}
    class OldVehicleRequest:
        async def json(self):
            return {"vehicle_id": "generic_ev", "enabled": True}
    result = asyncio.run(power_sync.AutoScheduleSettingsView(hass, entry).post(OldVehicleRequest()))
    assert result["success"] is False
    toggled = asyncio.run(power_sync.AutoScheduleToggleView(hass, entry).post(OldVehicleRequest()))
    assert toggled["success"] is False
    assert executor._settings["generic_ev"] is old_settings


def test_enabled_legacy_plan_does_not_execute_when_shared_binding_is_active():
    _power_sync_module()
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    calls = []
    async def evaluate_vehicle(vehicle_id, *_args):
        calls.append(vehicle_id)
    async def save_soc():
        return None
    fake = SimpleNamespace(
        config_entry=_shared_entry(),
        _settings={"generic_ev": SimpleNamespace(enabled=True),
                   "shared_ev_profile_a": SimpleNamespace(enabled=True)},
        _evaluate_vehicle=evaluate_vehicle,
        _sync_inactive_smart_schedule_preserve_intent=lambda: None,
        _save_cached_soc_if_needed=save_soc,
    )
    asyncio.run(planner.AutoScheduleExecutor.evaluate(fake, {}, None))
    assert calls == ["shared_ev_profile_a"]
    assert fake._settings["generic_ev"].enabled is True  # Preserved for rollback.


def test_parked_plan_cannot_reserve_capacity_for_selected_profile():
    _power_sync_module()
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    state = SimpleNamespace(
        last_decision="charging",
        current_plan=SimpleNamespace(windows=[SimpleNamespace(
            start_time="2026-10-25T02:00:00", end_time="2026-10-25T03:00:00",
            estimated_power_kw=7.2,
        )]),
    )
    fake = SimpleNamespace(
        config_entry=_shared_entry(),
        _state={"generic_ev": state},
        _settings={"generic_ev": SimpleNamespace(enabled=True)},
    )
    reserved = planner.AutoScheduleExecutor._other_planned_ev_power_schedule(
        fake, "shared_ev_profile_a",
    )
    assert not reserved
    fake.config_entry = SimpleNamespace(data={}, options={})
    legacy = planner.AutoScheduleExecutor._other_planned_ev_power_schedule(fake, "other_ev")
    assert legacy.power_at(planner.datetime(2026, 10, 25, 2, 30)) == pytest.approx(7.2)
    assert legacy.power_at(planner.datetime(2026, 10, 25, 3)) == 0


def test_boost_request_requires_selected_logical_ev_before_any_actions(monkeypatch):
    power_sync = _power_sync_module()
    actions = importlib.import_module("power_sync.automations.actions")
    entry = _shared_entry()
    calls = []
    async def fake_execute(_hass, _entry, instructions):
        calls.extend(instructions)
        return False
    monkeypatch.setattr(actions, "execute_actions", fake_execute)
    monkeypatch.setattr(power_sync.web, "json_response", lambda body, **_kwargs: body)
    monkeypatch.setattr(
        power_sync.EVVehicleCommandView,
        "_get_vehicle_charging_config",
        lambda _self, *_ids: {
            "vehicle_id": "shared_ev_profile_a", "charger_type": "generic",
            "display_name": "GWM Tank 500",
        },
    )
    class Request:
        def __init__(self, vehicle_id):
            self.vehicle_id = vehicle_id
        async def json(self):
            return {"vehicle_id": self.vehicle_id, "duration_minutes": 60}
    for vehicle_id, selector in (("generic_ev", "tank"),
                                 ("shared_ev_profile_b", "tank"),
                                 ("shared_ev_profile_a", "unknown"),
                                 (None, "tank")):
        hass = _Hass([_State("select.connected_ev", selector)], config_entries=[entry])
        response = asyncio.run(power_sync.ChargingBoostView(hass, entry).post(Request(vehicle_id)))
        assert response["success"] is False
        assert not calls, (vehicle_id, selector, calls)

    hass = _Hass([_State("select.connected_ev", "tank")], config_entries=[entry])
    response = asyncio.run(power_sync.ChargingBoostView(hass, entry).post(Request("shared_ev_profile_a")))
    assert response["success"] is False  # Fake executor does not touch the charger.
    assert len(calls) == 1
    params = calls[0]["parameters"]
    assert params["charger_type"] == "generic"
    assert params["vehicle_id"] == "generic_ev"
    assert params["logical_vehicle_id"] == "shared_ev_profile_a"
