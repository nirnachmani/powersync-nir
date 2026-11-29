"""Tests for two named profiles bound to one physical loadpoint."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _load_shared_loadpoint():
    """Load the pure binding module without importing HA's integration package."""
    for name, path in (
        ("custom_components", ROOT / "custom_components"),
        ("custom_components.power_sync", COMPONENT_ROOT),
        ("custom_components.power_sync.automations", COMPONENT_ROOT / "automations"),
    ):
        package = types.ModuleType(name)
        package.__path__ = [str(path)]
        sys.modules.setdefault(name, package)
    for name, path in (
        ("custom_components.power_sync.const", COMPONENT_ROOT / "const.py"),
        (
            "custom_components.power_sync.automations.shared_loadpoint",
            COMPONENT_ROOT / "automations" / "shared_loadpoint.py",
        ),
    ):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules["custom_components.power_sync.automations.shared_loadpoint"]


def _load_session_manager():
    """Load session tracking with the small HA clock surface it uses."""
    homeassistant = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
    dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
    dt.now = lambda: datetime.now(timezone.utc)
    dt.DEFAULT_TIME_ZONE = timezone.utc
    homeassistant.util = util
    util.dt = dt

    name = "custom_components.power_sync.automations.ev_charging_session"
    spec = importlib.util.spec_from_file_location(
        name, COMPONENT_ROOT / "automations" / "ev_charging_session.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


shared_loadpoint = _load_shared_loadpoint()
PROFILE_A_ID = shared_loadpoint.PROFILE_A_ID
PROFILE_B_ID = shared_loadpoint.PROFILE_B_ID
SharedLoadpointBinding = shared_loadpoint.SharedLoadpointBinding
ensure_shared_logical_vehicle_configs = shared_loadpoint.ensure_shared_logical_vehicle_configs
shared_profile_configs = shared_loadpoint.shared_profile_configs


class FakeStore:
    def __init__(self):
        self._data = {"vehicle_charging_configs": []}
        self.saves = 0

    async def async_save(self):
        self.saves += 1


class FakeHass:
    def __init__(self, state):
        self.states = SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(state=state)
            if entity_id == "sensor.connected_vehicle"
            else None
        )


def _entry(**options):
    return SimpleNamespace(data={}, options=options)


def _options(**overrides):
    options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "GWM Tank 500",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla Model Y",
        "shared_loadpoint_profile_b_state": "model_y",
    }
    options.update(overrides)
    return options


def test_options_capacity_saves_in_vehicle_records_and_clear_does_not_touch_sibling():
    store = FakeStore()
    store._data["vehicle_charging_configs"] = [
        {"vehicle_id": PROFILE_A_ID, "battery_capacity_kwh": 37.1, "priority": 2},
        {"vehicle_id": PROFILE_B_ID, "battery_capacity_kwh": 72},
    ]
    persist = shared_loadpoint.save_shared_profile_capacities
    asyncio.run(persist(store, {PROFILE_A_ID: 81, PROFILE_B_ID: None}))
    by_id = {row["vehicle_id"]: row for row in store._data["vehicle_charging_configs"]}
    assert by_id[PROFILE_A_ID] == {
        "vehicle_id": PROFILE_A_ID, "battery_capacity_kwh": 81, "priority": 2,
    }
    assert by_id[PROFILE_B_ID] == {"vehicle_id": PROFILE_B_ID}
    assert store.saves == 1
    asyncio.run(persist(store, {PROFILE_A_ID: 81, PROFILE_B_ID: None}))
    assert store.saves == 1


def test_options_capacity_rejects_invalid_without_partial_save():
    store = FakeStore()
    store._data["vehicle_charging_configs"] = [
        {"vehicle_id": PROFILE_A_ID, "battery_capacity_kwh": 37.1},
    ]
    try:
        asyncio.run(shared_loadpoint.save_shared_profile_capacities(
            store, {PROFILE_A_ID: 81, PROFILE_B_ID: -3},
        ))
    except ValueError:
        pass
    else:
        assert False, "Invalid capacity must be rejected"
    assert store._data["vehicle_charging_configs"] == [
        {"vehicle_id": PROFILE_A_ID, "battery_capacity_kwh": 37.1},
    ]
    assert store.saves == 0


def test_binding_resolves_two_profiles_and_fails_closed():
    binding = SharedLoadpointBinding.from_options(_options())

    assert binding is not None
    assert binding.resolve_state(" TANK ") == PROFILE_A_ID
    assert binding.resolve_state("MODEL_Y") == PROFILE_B_ID
    assert binding.resolve_state("unknown") is None
    assert binding.resolve_state("unavailable") is None


def test_duplicate_mapping_state_disables_the_binding():
    assert SharedLoadpointBinding.from_options(
        _options(shared_loadpoint_profile_b_state="Tank")
    ) is None


def test_duplicate_profile_names_disable_the_binding():
    assert SharedLoadpointBinding.from_options(
        _options(shared_loadpoint_profile_b_name="  gwm TANK 500 ")
    ) is None


def test_profile_configs_are_named_and_share_one_physical_backend():
    configs = shared_profile_configs(_entry(**_options()))

    assert [(item["vehicle_id"], item["display_name"]) for item in configs] == [
        (PROFILE_A_ID, "GWM Tank 500"),
        (PROFILE_B_ID, "Tesla Model Y"),
    ]
    assert {item["charger_type"] for item in configs} == {"generic"}
    assert all(item["shared_loadpoint"] for item in configs)


def test_two_physical_backends_do_not_create_a_shared_binding():
    configs = shared_profile_configs(
        _entry(**_options(
            sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac",
        ))
    )
    assert configs == []


def test_selected_profile_resolves_to_one_physical_generic_command_target():
    resolver = getattr(shared_loadpoint, "resolve_shared_loadpoint_command", None)
    assert resolver is not None

    resolved = resolver(
        FakeHass("tank"),
        _entry(**_options()),
        PROFILE_A_ID,
        {"charger_type": "generic", "max_charge_amps": 20},
    )

    assert resolved["vehicle_id"] == "generic_ev"
    assert resolved["vehicle_vin"] == "generic_ev"
    assert resolved["active_logical_vehicle_id"] == PROFILE_A_ID
    assert resolved["max_charge_amps"] == 20


def test_shared_command_uses_current_physical_options_not_stale_per_ev_entities():
    entry = _entry(**_options(
        generic_charger_switch_entity="switch.current",
        generic_charger_amps_entity="number.current",
        generic_charger_status_entity="sensor.current",
        generic_charger_power_entity="sensor.power",
    ))
    params = {"charger_type": "generic", "charger_switch_entity": "switch.old",
              "charger_amps_entity": "number.old", "max_charge_amps": 16}
    resolved = shared_loadpoint.resolve_shared_loadpoint_command(
        FakeHass("tank"), entry, PROFILE_A_ID, params,
    )
    assert resolved["charger_switch_entity"] == "switch.current"
    assert resolved["charger_amps_entity"] == "number.current"
    assert resolved["charger_status_entity"] == "sensor.current"
    assert resolved["charger_power_entity"] == "sensor.power"
    assert resolved["max_charge_amps"] == 16
    assert params["charger_switch_entity"] == "switch.old"
    empty = shared_loadpoint.resolve_shared_loadpoint_command(
        FakeHass("tank"), _entry(**_options()), PROFILE_A_ID, params,
    )
    assert empty["charger_switch_entity"] == ""


def test_shared_command_uses_current_evac_transport_not_stale_profile_transport():
    entry = _entry(**_options(
        generic_charger_enabled=False, sigenergy_charger_enabled=True,
        sigenergy_charger_type="evac", sigenergy_charger_host="current-host",
        sigenergy_charger_port=502, sigenergy_charger_slave_id=2,
    ))
    resolved = shared_loadpoint.resolve_shared_loadpoint_command(
        FakeHass("tank"), entry, PROFILE_A_ID,
        {"charger_type": "sigenergy", "sigenergy_charger_host": "old-host"},
    )
    assert resolved["sigenergy_charger_host"] == "current-host"
    assert resolved["sigenergy_charger_port"] == 502
    assert resolved["sigenergy_charger_slave_id"] == 2


def test_inactive_or_unknown_profile_cannot_resolve_a_shared_command():
    resolver = getattr(shared_loadpoint, "resolve_shared_loadpoint_command", None)
    assert resolver is not None

    entry = _entry(**_options())
    assert resolver(FakeHass("tank"), entry, PROFILE_B_ID, {"charger_type": "generic"}) is None
    assert resolver(FakeHass("unknown"), entry, PROFILE_A_ID, {"charger_type": "generic"}) is None


def test_shared_status_attributes_physical_charger_only_to_selected_profile():
    project = shared_loadpoint.project_shared_loadpoint_status
    entry = _entry(**_options(shared_loadpoint_profile_a_soc_entity="sensor.tank_soc"))
    hass = FakeHass("tank")
    hass.states = SimpleNamespace(get=lambda entity_id: {
        "sensor.connected_vehicle": SimpleNamespace(state="tank"),
        "sensor.tank_soc": SimpleNamespace(state="92"),
    }.get(entity_id))
    original = {"site": {"ev_power_kw": 4.2}, "loadpoints": [{
        "loadpoint_id": "generic_ev", "vehicle_id": "generic_ev",
        "vehicle_name": "EV", "charger_type": "generic", "soc": 14,
        "connected": True, "actual_charging": True, "current_power_kw": 4.2,
    }]}

    projected = project(hass, entry, original)

    assert original["loadpoints"][0]["vehicle_id"] == "generic_ev"
    assert projected["site"]["ev_power_kw"] == 4.2
    assert len(projected["loadpoints"]) == 1
    assert projected["loadpoints"][0]["loadpoint_id"] == "generic_ev"
    assert projected["loadpoints"][0]["vehicle_id"] == PROFILE_A_ID
    assert projected["loadpoints"][0]["vehicle_name"] == "GWM Tank 500"
    assert projected["loadpoints"][0]["soc"] == 92


def test_existing_shared_soc_lookup_accepts_old_numeric_sensor_state():
    entry = _entry(**_options(shared_loadpoint_profile_a_soc_entity="sensor.tank_soc"))
    old = datetime.now(timezone.utc) - timedelta(hours=12)
    hass = FakeHass("tank")
    hass.states = SimpleNamespace(get=lambda entity_id: {
        "sensor.connected_vehicle": SimpleNamespace(state="tank"),
        "sensor.tank_soc": SimpleNamespace(state="38", last_updated=old, last_reported=old),
    }.get(entity_id))

    sample = shared_loadpoint.resolve_shared_profile_soc(hass, entry, PROFILE_A_ID)

    assert sample is not None and sample.value == 38 and sample.timestamp == old


def test_shared_status_capacity_belongs_to_selected_profile_not_old_charger_ev():
    project = shared_loadpoint.project_shared_loadpoint_status
    entry = _entry(**_options())
    payload = {"loadpoints": [{
        "loadpoint_id": "generic_ev", "vehicle_id": "generic_ev",
        "battery_capacity_kwh": 90, "effective_battery_capacity_kwh": 90,
        "battery_capacity_source": "charger_fallback",
    }]}
    configs = [
        {"vehicle_id": PROFILE_A_ID, "battery_capacity_kwh": 82},
        {"vehicle_id": PROFILE_B_ID, "battery_capacity_kwh": 57},
        {"vehicle_id": "generic_ev", "battery_capacity_kwh": 90},
    ]
    for selector, expected in (("tank", 82), ("model_y", 57)):
        row = project(FakeHass(selector), entry, payload, vehicle_configs=configs)["loadpoints"][0]
        assert row["effective_battery_capacity_kwh"] == expected
        assert row["battery_capacity_kwh"] == expected
        assert row["battery_capacity_source"] == "manual"
    unknown = project(FakeHass("unknown"), entry, payload,
                      vehicle_configs=configs)["loadpoints"][0]
    assert unknown["battery_capacity_kwh"] is None
    assert unknown["effective_battery_capacity_kwh"] is None


def test_shared_status_unknown_selector_keeps_power_but_no_vehicle_identity():
    project = shared_loadpoint.project_shared_loadpoint_status
    physical = {"loadpoint_id": "sigenergy_charger", "vehicle_id": "sigenergy_charger",
                "vehicle_name": "EV", "charger_type": "sigenergy", "soc": 91,
                "connected": True, "current_power_kw": 6.0}
    entry = _entry(**_options(generic_charger_enabled=False,
                             sigenergy_charger_enabled=True, sigenergy_charger_type="evac"))
    for selector in ("none", "unknown"):
        projected = project(FakeHass(selector), entry, {"site": {"ev_power_kw": 6.0},
                                                         "loadpoints": [physical]})
        item = projected["loadpoints"][0]
        assert item["loadpoint_id"] == "sigenergy_charger"
        assert item["vehicle_id"] is None
        assert item["soc"] is None
        assert item["current_power_kw"] == 6.0
        assert projected["site"]["ev_power_kw"] == 6.0


def test_unbound_status_retains_legacy_vehicle_record():
    project = shared_loadpoint.project_shared_loadpoint_status
    payload = {"loadpoints": [{"loadpoint_id": "generic_ev", "vehicle_id": "generic_ev",
                               "vehicle_name": "EV", "soc": 92}]}
    assert project(FakeHass("tank"), _entry(generic_charger_enabled=True), payload) == payload


def test_retired_charger_ev_id_only_when_shared_binding_is_active():
    retired = shared_loadpoint.is_retired_shared_vehicle_id
    assert retired(_entry(**_options()), "generic_ev") is True
    assert retired(_entry(**_options()), "shared_ev_profile_a") is False
    assert retired(_entry(generic_charger_enabled=True), "generic_ev") is False
    evac = _entry(**_options(generic_charger_enabled=False,
                             sigenergy_charger_enabled=True, sigenergy_charger_type="evac"))
    assert retired(evac, "sigenergy_charger") is True
    assert retired(evac, "generic_ev") is False


def test_fresh_idle_observation_hands_shared_runtime_to_selected_profile_in_place():
    handoff = getattr(shared_loadpoint, "handoff_idle_shared_profile", None)
    assert handoff is not None

    timer = object()
    session_id = "session-1"
    runtime_state = {
        "active_profile_id": PROFILE_A_ID,
        "params": {
            "active_logical_vehicle_id": PROFILE_A_ID,
            "logical_vehicle_id": PROFILE_A_ID,
            "charger_type": "generic",
        },
        "cancel_timer": timer,
        "session_id": session_id,
        "current_amps": 0,
    }
    lease = {"active_profile_id": PROFILE_A_ID, "session_id": session_id}
    idle_observation = SimpleNamespace(fresh=True, charging=False)

    assert handoff(runtime_state, lease, PROFILE_B_ID, idle_observation) is True
    assert runtime_state["active_profile_id"] == PROFILE_B_ID
    assert runtime_state["params"]["active_logical_vehicle_id"] == PROFILE_B_ID
    assert runtime_state["params"]["logical_vehicle_id"] == PROFILE_B_ID
    assert lease["active_profile_id"] == PROFILE_B_ID
    assert runtime_state["cancel_timer"] is timer
    assert runtime_state["session_id"] == session_id


def test_charging_or_unknown_observation_never_hands_shared_runtime_to_other_profile():
    handoff = getattr(shared_loadpoint, "handoff_idle_shared_profile", None)
    assert handoff is not None

    for observation in (
        SimpleNamespace(fresh=True, charging=True),
        SimpleNamespace(fresh=True, charging=None),
        SimpleNamespace(fresh=False, charging=None),
    ):
        runtime_state = {
            "active_profile_id": PROFILE_A_ID,
            "params": {"active_logical_vehicle_id": PROFILE_A_ID},
            "cancel_timer": object(),
            "session_id": "session-1",
        }
        lease = {"active_profile_id": PROFILE_A_ID, "session_id": "session-1"}

        assert handoff(runtime_state, lease, PROFILE_B_ID, observation) is False
        assert runtime_state["active_profile_id"] == PROFILE_A_ID
        assert runtime_state["params"]["active_logical_vehicle_id"] == PROFILE_A_ID
        assert lease["active_profile_id"] == PROFILE_A_ID


def test_idle_handoff_closes_outgoing_logical_session_without_rewriting_history():
    sessions = _load_session_manager()
    manager = sessions.ChargingSessionManager(SimpleNamespace())
    manager._cache_loaded = True
    session = sessions.ChargingSession(
        id="session-1",
        vehicle_id=PROFILE_A_ID,
        logical_vehicle_id=PROFILE_A_ID,
        loadpoint_id="generic_ev",
        start_time="2026-01-01T00:00:00+00:00",
        total_energy_kwh=4.2,
    )
    manager.active_sessions["generic_ev"] = session

    transferred = asyncio.run(
        manager.transfer_idle_session_attribution(
            loadpoint_id="generic_ev",
            from_vehicle_id=PROFILE_A_ID,
            to_vehicle_id=PROFILE_B_ID,
            fresh_idle=True,
        )
    )

    assert transferred is True
    assert manager.active_sessions == {}
    assert session.vehicle_id == PROFILE_A_ID
    assert session.logical_vehicle_id == PROFILE_A_ID
    assert session.completed is True
    assert session.end_soc is None
    assert session.total_energy_kwh == 4.2


def test_ensure_profiles_preserves_app_owned_config_and_updates_name():
    async def exercise():
        store = FakeStore()
        entry = _entry(**_options())

        assert await ensure_shared_logical_vehicle_configs(entry, store)
        store._data["vehicle_charging_configs"][0]["max_amps"] = 20
        entry.options["shared_loadpoint_profile_a_name"] = "Tank 500"

        assert await ensure_shared_logical_vehicle_configs(entry, store)
        first = store._data["vehicle_charging_configs"][0]
        assert first["display_name"] == "Tank 500"
        assert first["max_amps"] == 20
        assert store.saves == 2

    asyncio.run(exercise())
