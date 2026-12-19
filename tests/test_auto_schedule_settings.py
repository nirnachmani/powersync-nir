"""Tests for auto-schedule settings serialization and clearing."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
_ha_exceptions = sys.modules.setdefault(
    "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
)
_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
)
_ha_update = sys.modules.setdefault(
    "homeassistant.helpers.update_coordinator",
    types.ModuleType("homeassistant.helpers.update_coordinator"),
)
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_dt.now = getattr(_ha_dt, "now", lambda *args, **kwargs: None)
_ha_util.dt = _ha_dt
_ha_root.helpers = _ha_helpers
_ha_root.util = _ha_util

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_optimization = types.ModuleType("power_sync.optimization")
_optimization.__path__ = [str(ROOT / "optimization")]
sys.modules["power_sync.optimization"] = _optimization

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

sys.modules.pop("power_sync.const", None)
ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")


def test_weekday_grid_caps_round_trip_without_broadening_other_days_or_profiles():
    a = ev_planner.AutoScheduleSettings.from_dict({
        "vehicle_id": "shared_ev_profile_a", "max_grid_price_cents": 35,
        "departure_max_grid_price_cents": {"1": -2.5, "4": "bad"},
    })
    b = ev_planner.AutoScheduleSettings.from_dict({"vehicle_id": "shared_ev_profile_b"})
    restored = ev_planner.AutoScheduleSettings.from_dict(a.to_dict())
    assert restored.get_effective_max_grid_price(1) == -2.5
    assert restored.get_effective_max_grid_price(4) == 0.0
    assert restored.get_effective_max_grid_price(0) == 35.0
    assert b.get_effective_max_grid_price(1) == 25.0


def test_optimizer_battery_params_do_not_snapshot_grid_import_limit():
    config = types.SimpleNamespace(
        max_charge_w=7160,
        max_discharge_w=10000,
        max_grid_import_w=14900,
    )
    hass = types.SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "optimization_coordinator": types.SimpleNamespace(_config=config),
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")

    assert ev_planner._get_optimizer_battery_params(hass, entry) == {
        "max_inverter_kw": 10.0,
        "max_battery_charge_rate_kw": 7.16,
    }


def test_optimizer_battery_params_keep_legacy_battery_limits_without_grid_limit():
    config = types.SimpleNamespace(max_charge_w=7160, max_discharge_w=10000)
    hass = types.SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "optimization_coordinator": types.SimpleNamespace(_config=config),
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")

    assert ev_planner._get_optimizer_battery_params(hass, entry) == {
        "max_inverter_kw": 10.0,
        "max_battery_charge_rate_kw": 7.16,
    }


def test_empty_departure_times_does_not_rehydrate_legacy_schedule():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "departure_time": "07:30",
        "departure_days": [0, 1, 2, 3, 4],
        "departure_times": {},
    })

    assert settings.departure_times == {}
    assert settings.to_dict()["departure_time"] is None
    assert settings.to_dict()["departure_days"] == []


def test_empty_per_day_overrides_clear_legacy_aliases():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "departure_priorities": {},
        "departure_min_battery_to_start": {},
        "departure_home_battery_min": {"0": 80},
        "departure_limit_grid_import": {},
        "departure_no_grid_import": {"0": True},
        "departure_consume_battery_level": {},
        "departure_stop_at_battery_floor": {},
    })

    assert settings.departure_priorities == {}
    assert settings.departure_min_battery_to_start == {}
    assert settings.departure_limit_grid_import == {}
    assert settings.departure_consume_battery_level == {}
    assert settings.departure_stop_at_battery_floor == {}


def test_generic_status_entity_round_trips_with_auto_schedule_settings():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "charger_type": "generic",
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
    })

    assert settings.charger_status_entity == "sensor.garage_ev_status"
    assert settings.to_dict()["charger_status_entity"] == "sensor.garage_ev_status"


def test_preserve_home_battery_round_trips_with_auto_schedule_settings():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "preserve_home_battery": True,
    })

    assert settings.preserve_home_battery is True
    assert settings.to_dict()["preserve_home_battery"] is True


def test_preserve_home_battery_disables_consume_battery_level_on_load():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "preserve_home_battery": True,
        "consume_battery_level": 50,
    })

    assert settings.preserve_home_battery is True
    assert settings.consume_battery_level == 0


def test_departure_preserve_home_battery_round_trips_and_overrides_default():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "preserve_home_battery": True,
        "departure_preserve_home_battery": {"0": False, "1": True},
    })

    assert settings.departure_preserve_home_battery == {0: False, 1: True}
    assert settings.get_effective_preserve_home_battery(0) is False
    assert settings.get_effective_preserve_home_battery(1) is True
    assert settings.get_effective_preserve_home_battery(2) is True
    assert settings.to_dict()["departure_preserve_home_battery"] == {
        "0": False,
        "1": True,
    }


def test_departure_preserve_home_battery_disables_day_consume_on_load():
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "departure_consume_battery_level": {"0": 45, "1": 35},
        "departure_preserve_home_battery": {"0": True, "1": False},
    })

    assert settings.departure_consume_battery_level == {0: 0, 1: 35}
    assert settings.departure_preserve_home_battery == {0: True, 1: False}


def test_auto_schedule_preserve_and_consume_settings_are_mutually_exclusive():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ev-1",
        {
            "consume_battery_level": 40,
            "preserve_home_battery": True,
        },
    )

    assert settings.preserve_home_battery is True
    assert settings.consume_battery_level == 0

    settings = executor.update_settings(
        "ev-1",
        {"consume_battery_level": 30},
    )

    assert settings.consume_battery_level == 30
    assert settings.preserve_home_battery is False


def test_auto_schedule_departure_preserve_and_consume_settings_are_mutually_exclusive():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ev-1",
        {
            "departure_consume_battery_level": {0: 40},
            "departure_preserve_home_battery": {0: True},
        },
    )

    assert settings.departure_preserve_home_battery == {0: True}
    assert settings.departure_consume_battery_level == {0: 0}

    settings = executor.update_settings(
        "ev-1",
        {"departure_consume_battery_level": {0: 30}},
    )

    assert settings.departure_consume_battery_level == {0: 30}
    assert settings.departure_preserve_home_battery == {0: False}


def test_vehicle_charger_config_syncs_generic_status_entity():
    settings = ev_planner.AutoScheduleSettings()

    settings.apply_charger_config({
        "charger_type": "generic",
        "min_amps": 6,
        "max_amps": 24,
        "voltage": 240,
        "phases": 3,
        "charger_switch_entity": "switch.garage_ev",
        "charger_amps_entity": "number.garage_ev_current",
        "charger_status_entity": "sensor.garage_ev_status",
    })

    assert settings.charger_type == "generic"
    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 24
    assert settings.voltage == 240
    assert settings.phases == 3
    assert settings.charger_status_entity == "sensor.garage_ev_status"


def test_vehicle_charger_config_syncs_app_charge_amp_aliases():
    settings = ev_planner.AutoScheduleSettings(
        min_charge_amps=5,
        max_charge_amps=32,
    )

    settings.apply_charger_config({
        "min_charge_amps": 6,
        "max_charge_amps": 15,
        "voltage": 240,
        "phases": 1,
    })

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_vehicle_charger_config_syncs_nonempty_display_name():
    settings = ev_planner.AutoScheduleSettings(display_name="EV")

    settings.apply_charger_config({"display_name": "W3RT1E"})

    assert settings.display_name == "W3RT1E"

    settings.apply_charger_config({"display_name": ""})

    assert settings.display_name == "W3RT1E"


def test_auto_schedule_states_hide_disabled_cached_plan():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {
        "tessy": ev_planner.AutoScheduleSettings(
            enabled=False,
            vehicle_id="tessy",
            display_name="TESSY",
        ),
    }
    executor._state = {
        "tessy": ev_planner.AutoScheduleState(
            vehicle_id="tessy",
            is_charging=True,
            last_decision="waiting",
            last_decision_reason="Waiting for planned deadline window",
            current_plan=types.SimpleNamespace(
                windows=[object()],
                estimated_solar_kwh=0,
                estimated_grid_kwh=13,
                estimated_cost_cents=403,
                battery_capacity_kwh=60,
                effective_battery_capacity_kwh=60,
                battery_capacity_source="manual",
            ),
        ),
    }

    states = executor.get_all_states()

    assert states["tessy"]["enabled"] is False
    assert states["tessy"]["display_name"] == "TESSY"
    assert states["tessy"]["is_charging"] is False
    assert states["tessy"]["last_decision"] == "disabled"
    assert states["tessy"]["plan_summary"] is None
    assert executor.get_all_states(enabled_only=True) == {}


def test_auto_schedule_states_keep_enabled_vehicle_identity_and_plan():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {
        "w3rt1e": ev_planner.AutoScheduleSettings(
            enabled=True,
            vehicle_id="w3rt1e",
            display_name="W3RT1E",
        ),
    }
    executor._state = {
        "w3rt1e": ev_planner.AutoScheduleState(
            vehicle_id="w3rt1e",
            is_charging=True,
            last_decision="charging",
        ),
    }

    states = executor.get_all_states(enabled_only=True)

    assert states["w3rt1e"]["enabled"] is True
    assert states["w3rt1e"]["display_name"] == "W3RT1E"
    assert states["w3rt1e"]["is_charging"] is True
    assert states["w3rt1e"]["last_decision"] == "charging"


def test_auto_schedule_sync_reads_app_vehicle_config_store():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "ble_teslablefbd",
                    "charger_type": "tesla",
                    "min_amps": 5,
                    "max_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        max_charge_amps=32,
        voltage=230,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_auto_schedule_sync_reads_app_charge_amp_aliases():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "ble_teslablefbd",
                    "charger_type": "tesla",
                    "min_charge_amps": 6,
                    "max_charge_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 15
    assert settings.voltage == 240
    assert settings.phases == 1


def test_action_save_settings_propagates_persistence_failure():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._settings = {"car": ev_planner.AutoScheduleSettings(vehicle_id="car", enabled=True)}
    executor._cached_soc = {}
    store = types.SimpleNamespace(async_load=AsyncMock(return_value={}),
                                  async_save=AsyncMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(executor.save_settings(store, raise_errors=True))
    store.async_save.assert_awaited_once()


def test_auto_schedule_sync_normalizes_stale_synthetic_backend():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "generic_ev",
                    "charger_type": "ocpp",
                    "charger_switch_entity": "switch.charger_charge_control",
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"generic_charger_enabled": True},
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )

    executor._sync_charger_params_from_vehicle_configs(
        "generic_ev",
        settings,
    )

    assert settings.charger_type == "generic"
    assert (
        settings.charger_switch_entity
        == "switch.charger_charge_control"
    )


def test_shared_logical_entity_hydration_uses_physical_options_before_planning():
    opts = {"generic_charger_switch_entity": "switch.current",
            "generic_charger_amps_entity": "number.current"}
    result = ev_planner._with_configured_charger_entities(
        types.SimpleNamespace(),
        {"vehicle_id": "shared_ev_profile_a", "charger_switch_entity": "switch.old",
         "charger_amps_entity": "number.old"},
        opts, "generic",
    )
    assert result["charger_switch_entity"] == "switch.current"
    assert result["charger_amps_entity"] == "number.current"
    empty = ev_planner._with_configured_charger_entities(
        types.SimpleNamespace(), result, {}, "generic",
    )
    assert empty["charger_switch_entity"] == ""


def test_shared_evac_entity_hydration_uses_current_entry_transport():
    opts = {"sigenergy_charger_host": "new-host", "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2, "sigenergy_charger_type": "evac"}
    result = ev_planner._with_configured_charger_entities(
        types.SimpleNamespace(states=types.SimpleNamespace(get=lambda *_: None)),
        {"vehicle_id": "shared_ev_profile_a", "sigenergy_charger_host": "old-host",
         "sigenergy_charger_port": 9999},
        opts, "sigenergy",
    )
    assert result["sigenergy_charger_host"] == "new-host"
    assert result["sigenergy_charger_port"] == 502
    assert result["sigenergy_charger_slave_id"] == 2


def test_generic_options_override_stale_app_profile_entities():
    """A saved Generic Charger replacement wins over legacy generic_ev data."""
    opts = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.replacement",
        "generic_charger_amps_entity": "number.replacement_amps",
        "generic_charger_status_entity": "sensor.replacement_status",
        "generic_charger_power_entity": "sensor.replacement_power",
    }
    params = ev_planner._with_configured_charger_entities(
        types.SimpleNamespace(),
        {
            "vehicle_id": "generic_ev",
            "charger_switch_entity": "input_boolean.deleted",
            "charger_amps_entity": "number.old_amps",
            "charger_status_entity": "sensor.old_status",
            "charger_power_entity": "sensor.old_power",
        },
        opts,
        "generic",
    )

    assert params == {
        "vehicle_id": "generic_ev",
        "charger_switch_entity": "switch.replacement",
        "charger_amps_entity": "number.replacement_amps",
        "charger_status_entity": "sensor.replacement_status",
        "charger_power_entity": "sensor.replacement_power",
    }


def test_auto_schedule_sync_matches_ble_prefix_alias():
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": "teslablefbd",
                    "max_amps": 15,
                    "voltage": 240,
                    "phases": 1,
                }
            ]
        }
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {
                    "automation_store": automation_store,
                }
            }
        }
    )
    entry = types.SimpleNamespace(entry_id="entry-1")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})

    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="ble_teslablefbd",
        max_charge_amps=32,
    )

    executor._sync_charger_params_from_vehicle_configs(
        "ble_teslablefbd",
        settings,
    )

    assert settings.max_charge_amps == 15


def test_configured_generic_entities_preserve_vehicle_overrides():
    params = {
        "charger_switch_entity": "switch.vehicle_ev",
        "charger_amps_entity": "number.vehicle_ev_current",
        "charger_status_entity": "sensor.vehicle_ev_status",
    }

    result = ev_planner._with_configured_charger_entities(
        None,
        params,
        {
            "generic_charger_switch_entity": "switch.global_ev",
            "generic_charger_amps_entity": "number.global_ev_current",
            "generic_charger_status_entity": "sensor.global_ev_status",
        },
        "generic",
    )

    assert result["charger_switch_entity"] == "switch.vehicle_ev"
    assert result["charger_amps_entity"] == "number.vehicle_ev_current"
    assert result["charger_status_entity"] == "sensor.vehicle_ev_status"


def test_power_to_amps_uses_vehicle_charger_phase_settings():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)

    single_phase = ev_planner.AutoScheduleSettings(
        voltage=230,
        phases=1,
        max_charge_amps=32,
    )
    three_phase = ev_planner.AutoScheduleSettings(
        voltage=230,
        phases=3,
        max_charge_amps=32,
    )

    assert executor._power_to_amps_for_settings(6900, single_phase) == 30
    assert executor._power_to_amps_for_settings(6900, three_phase) == 10


def test_power_to_amps_uses_configured_vehicle_minimum():
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    settings = ev_planner.AutoScheduleSettings(
        min_charge_amps=8,
        max_charge_amps=10,
        voltage=240,
        phases=1,
    )

    assert executor._power_to_amps_for_settings(1000, settings) == 8
    assert executor._power_to_amps_for_settings(10000, settings) == 10

    malformed_legacy = ev_planner.AutoScheduleSettings(
        min_charge_amps=16,
        max_charge_amps=10,
        voltage=240,
        phases=1,
    )
    assert executor._power_to_amps_for_settings(1000, malformed_legacy) == 10


def test_legacy_numeric_schedule_uses_resolved_vehicle_current_and_capacity():
    secondary_vin = "5YJTEST0000000002"
    automation_store = types.SimpleNamespace(
        _data={
            "vehicle_charging_configs": [
                {
                    "vehicle_id": secondary_vin,
                    "display_name": "Secondary EV",
                    "charger_type": "tesla",
                    "min_amps": 6,
                    "max_amps": 10,
                    "voltage": 240,
                    "phases": 1,
                    "battery_capacity_kwh": 86,
                },
            ],
        },
    )
    hass = types.SimpleNamespace(
        data={
            ev_planner.DOMAIN: {
                "entry-1": {"automation_store": automation_store},
            },
        },
    )
    entry = types.SimpleNamespace(entry_id="entry-1", data={}, options={})
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._store = types.SimpleNamespace(_data={})
    executor._resolve_vehicle_vin = lambda vehicle_id: (
        secondary_vin if vehicle_id == "2" else None
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="2",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    resolved = executor.resolve_vehicle_capacity("2", settings)

    assert settings.min_charge_amps == 6
    assert settings.max_charge_amps == 10
    assert settings.voltage == 240
    assert settings.phases == 1
    assert settings.get_max_charge_power_kw() == 2.4
    assert resolved.effective_battery_capacity_kwh == 86
    assert resolved.battery_capacity_source == "manual"


def test_stored_default_migrates_to_configured_generic_id():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "_default": {
                "enabled": True,
                "vehicle_id": "_default",
                "charger_type": "tesla",
            }
        },
        "cached_vehicle_soc": {
            "_default": {"soc": 61},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert set(stored_data["auto_schedule_settings"]) == {"generic_ev"}
    assert (
        stored_data["auto_schedule_settings"]["generic_ev"]["vehicle_id"]
        == "generic_ev"
    )
    assert stored_data["cached_vehicle_soc"] == {
        "generic_ev": {"soc": 61},
    }


def test_existing_canonical_generic_settings_win_over_default():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": True, "charger_type": "tesla"},
            "generic_ev": {"enabled": False, "charger_type": "ocpp"},
        },
    }

    ev_planner._normalize_stored_auto_schedule_ids(None, entry, stored_data)

    assert stored_data["auto_schedule_settings"] == {
        "generic_ev": {
            "enabled": False,
            "vehicle_id": "generic_ev",
            "charger_type": "generic",
        },
    }


def test_existing_synthetic_backend_is_normalized_without_default_row():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    stored_data = {
        "auto_schedule_settings": {
            "generic_ev": {
                "enabled": True,
                "vehicle_id": "generic_ev",
                "charger_type": "ocpp",
            },
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert (
        stored_data["auto_schedule_settings"]["generic_ev"]["charger_type"]
        == "generic"
    )


def test_tesla_default_settings_remain_backward_compatible():
    entry = types.SimpleNamespace(data={}, options={})
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": True, "charger_type": "tesla"},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is False
    assert "_default" in stored_data["auto_schedule_settings"]


def test_stable_vehicle_settings_remove_legacy_phantom_rows():
    entry = types.SimpleNamespace(data={}, options={})
    stored_data = {
        "auto_schedule_settings": {
            "_default": {"enabled": False, "charger_type": "tesla"},
            "1": {"enabled": False, "charger_type": "tesla"},
            "5YJTEST0000000001": {
                "enabled": True,
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            "_default": {"soc": 40},
            "1": {"soc": 45},
            "5YJTEST0000000001": {"soc": 50},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
    )

    assert changed is True
    assert set(stored_data["auto_schedule_settings"]) == {"5YJTEST0000000001"}
    assert set(stored_data["cached_vehicle_soc"]) == {"5YJTEST0000000001"}


def test_paired_ble_auto_schedule_profile_is_coalesced_into_existing_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            vin: {
                "enabled": True,
                "display_name": "Canonical Tesla",
                "charger_type": "tesla",
            },
            "ble_bridge_alpha": {
                "enabled": False,
                "display_name": "Stale BLE alias",
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            vin: {"soc": 61},
            "ble_bridge_alpha": {"soc": 42},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin],
        resolved_prefixes=["bridge_alpha"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        vin: {
            "enabled": True,
            "display_name": "Canonical Tesla",
            "charger_type": "tesla",
            "vehicle_id": vin,
        }
    }
    assert stored_data["cached_vehicle_soc"] == {vin: {"soc": 61}}


def test_paired_ble_only_auto_schedule_profile_migrates_to_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            "ble_bridge_alpha": {
                "enabled": True,
                "display_name": "Tesla BLE",
                "charger_type": "tesla",
            },
        },
        "cached_vehicle_soc": {
            "ble_bridge_alpha": {"soc": 57},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin],
        resolved_prefixes=["bridge_alpha"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        vin: {
            "enabled": True,
            "display_name": "Tesla BLE",
            "charger_type": "tesla",
            "vehicle_id": vin,
        }
    }
    assert stored_data["cached_vehicle_soc"] == {vin: {"soc": 57}}


def test_paired_ble_runtime_updates_use_canonical_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha",
            "tesla_ble_vehicle_mapping": f"{vin}=bridge_alpha",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin,)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ble_bridge_alpha",
        {"enabled": True},
    )

    assert settings.vehicle_id == vin
    assert set(executor._settings) == {vin}


def test_ble_only_storage_drops_ambiguous_fleet_profiles_and_keeps_aliases():
    vin_a = "5YJTEST0000000001"
    vin_b = "5YJTEST0000000002"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        },
    )
    stored_data = {
        "auto_schedule_settings": {
            vin_a: {"enabled": True, "charger_type": "ocpp"},
            vin_b: {"enabled": True, "charger_type": "ocpp"},
            "ble_tesla_flinn": {"enabled": True, "charger_type": "tesla"},
        },
        "cached_vehicle_soc": {
            vin_a: {"soc": 60},
            vin_b: {"soc": 61},
            "ble_tesla_flinn": {"soc": 67},
        },
    }

    changed = ev_planner._normalize_stored_auto_schedule_ids(
        None,
        entry,
        stored_data,
        fleet_vins=[vin_a, vin_b],
        resolved_prefixes=["tesla_yf88", "tesla_flinn"],
    )

    assert changed is True
    assert stored_data["auto_schedule_settings"] == {
        "ble_tesla_flinn": {
            "enabled": True,
            "charger_type": "tesla",
            "vehicle_id": "ble_tesla_flinn",
        }
    }
    assert stored_data["cached_vehicle_soc"] == {
        "ble_tesla_flinn": {"soc": 67},
    }

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin_a, vin_b)
    executor._resolved_ble_prefixes = ("tesla_yf88", "tesla_flinn")
    executor._settings = {}
    executor._state = {}
    settings = executor.update_settings("ble_tesla_yf88", {"enabled": True})

    assert settings.vehicle_id == "ble_tesla_yf88"
    assert set(executor._settings) == {"ble_tesla_yf88"}


def test_autodiscovered_ble_runtime_updates_use_canonical_vin():
    vin = "5YJTEST0000000001"
    entry = types.SimpleNamespace(
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_ble",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._fleet_vins = (vin,)
    executor._resolved_ble_prefixes = ("garage_ble",)
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings(
        "ble_garage_ble",
        {"enabled": True},
    )

    assert settings.vehicle_id == vin
    assert set(executor._settings) == {vin}


def test_missing_vehicle_id_updates_canonical_generic_settings():
    entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._settings = {}
    executor._state = {}

    settings = executor.update_settings("_default", {"enabled": True})

    assert settings.vehicle_id == "generic_ev"
    assert set(executor._settings) == {"generic_ev"}


def test_shared_logical_profiles_keep_schedule_identity():
    """Shared profiles own their Smart Schedule settings, not the loadpoint."""
    entry = types.SimpleNamespace(
        data={},
        options={
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )

    assert ev_planner._canonical_auto_schedule_vehicle_id(
        None, entry, "shared_ev_profile_a"
    ) == "shared_ev_profile_a"
    assert ev_planner._canonical_auto_schedule_vehicle_id(
        None, entry, "shared_ev_profile_b"
    ) == "shared_ev_profile_b"


def test_shared_logical_profile_reads_only_its_own_live_soc(monkeypatch):
    """Logical profiles bypass anonymous Generic/Tesla SoC discovery."""
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_soc_entity": "sensor.legacy_soc",
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
            "shared_loadpoint_profile_b_soc_entity": "sensor.tesla_soc",
        },
    )
    states = {
        "sensor.tank_soc": types.SimpleNamespace(state="31", last_updated=None),
        "sensor.tesla_soc": types.SimpleNamespace(state="66", last_updated=None),
        "sensor.legacy_soc": types.SimpleNamespace(state="99", last_updated=None),
    }
    hass = types.SimpleNamespace(
        data={ev_planner.DOMAIN: {"entry-1": {}}},
        states=types.SimpleNamespace(get=states.get),
        config_entries=types.SimpleNamespace(async_entries=lambda _domain: [entry]),
    )
    entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
    setattr(entity_registry, "async_get", lambda _hass: types.SimpleNamespace(entities={}))
    device_registry = types.ModuleType("homeassistant.helpers.device_registry")
    setattr(device_registry, "async_get", lambda _hass: types.SimpleNamespace(devices={}))
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.entity_registry", entity_registry)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.device_registry", device_registry)

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    executor._cached_soc = {}
    executor._state = {}
    executor._store = None

    assert asyncio.run(executor._get_vehicle_soc("shared_ev_profile_a")) == 31
    assert asyncio.run(executor._get_vehicle_soc("shared_ev_profile_b")) == 66


def test_shared_logical_profile_cache_is_same_profile_and_fresh_only():
    entry = types.SimpleNamespace(
        data={},
        options={
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = entry
    executor._state = {}
    executor._cached_soc = {
        "shared_ev_profile_a": {
            "soc": 31,
            "updated": (
                datetime.now() - ev_planner.SHARED_PROFILE_SOC_CACHE_MAX_AGE
                - timedelta(seconds=1)
            ).isoformat(),
        },
        "_default": {"soc": 99, "updated": datetime.now().isoformat()},
    }

    assert executor._get_cached_soc("shared_ev_profile_a") is None
    assert executor._get_cached_soc("shared_ev_profile_b") is None


def test_shared_logical_profile_uses_fresh_cache_for_forecast_only():
    """A same-profile cache remains available to the planner after live loss."""
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(
        states=types.SimpleNamespace(get=lambda _entity_id: None)
    )
    executor.config_entry = entry
    executor._state = {}
    executor._store = None
    executor._cached_soc = {
        "shared_ev_profile_a": {
            "soc": 31,
            "updated": datetime.now().isoformat(),
        }
    }

    assert asyncio.run(executor._get_vehicle_soc("shared_ev_profile_a")) == 31
    assert executor._shared_profile_soc_metadata["shared_ev_profile_a"]["source"] == "cache"


@pytest.mark.parametrize(
    ("invalid_id", "invalid_entry"),
    [
        ("_default", lambda now: {"soc": 99, "updated": now.isoformat()}),
        ("generic_ev", lambda now: {"soc": 88, "updated": now.isoformat()}),
        ("shared_ev_profile_b", lambda now: {"soc": "not-a-number", "updated": now.isoformat()}),
        (
            "shared_ev_profile_b",
            lambda now: {
                "soc": 66,
                "updated": (now + timedelta(seconds=1)).isoformat(),
            },
        ),
        (
            "shared_ev_profile_b",
            lambda now: {
                "soc": 66,
                "updated": (
                    now - ev_planner.SHARED_PROFILE_SOC_CACHE_MAX_AGE - timedelta(seconds=1)
                ).isoformat(),
            },
        ),
        ("shared_ev_profile_b", lambda now: {"soc": -0.1, "updated": now.isoformat()}),
        ("shared_ev_profile_b", lambda now: {"soc": 100.1, "updated": now.isoformat()}),
    ],
    ids=(
        "anonymous-default",
        "anonymous-generic",
        "malformed",
        "future",
        "valid-but-expired",
        "finite-below-range",
        "finite-above-range",
    ),
)
def test_shared_restart_discards_each_invalid_soc_cache(
    invalid_id, invalid_entry
):
    """Every invalid cache class is independently unable to control recovery."""
    entry = types.SimpleNamespace(
        data={},
        options={
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    now = datetime.now()
    stored_data = {
        "cached_vehicle_soc": {
            "shared_ev_profile_a": {"soc": 31, "updated": now.isoformat()},
            invalid_id: invalid_entry(now),
        }
    }

    assert ev_planner._normalize_stored_auto_schedule_ids(None, entry, stored_data) is True
    assert stored_data["cached_vehicle_soc"] == {
        "shared_ev_profile_a": stored_data["cached_vehicle_soc"]["shared_ev_profile_a"]
    }


def test_shared_profile_without_soc_clears_existing_forecast_plan():
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    profile_id = "shared_ev_profile_a"
    state = ev_planner.AutoScheduleState(
        vehicle_id=profile_id,
        current_plan=object(),
        current_window=object(),
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={})
    executor.config_entry = entry
    executor._settings = {
        profile_id: ev_planner.AutoScheduleSettings(
            vehicle_id=profile_id, enabled=True, target_soc=80
        )
    }
    executor._state = {profile_id: state}
    executor._sync_charger_params_from_vehicle_configs = lambda *_args: None
    executor._resolve_vehicle_vin = lambda _vehicle_id: None
    executor._get_vehicle_soc = AsyncMock(return_value=None)
    executor._sync_inactive_smart_schedule_preserve_intent = lambda: None

    asyncio.run(executor.refresh_optimizer_forecast_plans())

    assert state.current_plan is None
    assert state.current_window is None
    assert state.last_decision == "no_soc"


def test_shared_profile_capacity_is_its_own_manual_capacity():
    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_battery_capacity_kwh": 55,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={})
    executor.config_entry = entry
    executor._sync_charger_params_from_vehicle_configs = lambda *_args: None
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="shared_ev_profile_a",
        charger_type="generic",
        battery_capacity_kwh=86,
    )

    resolved = executor.resolve_vehicle_capacity("shared_ev_profile_a", settings)

    assert resolved.effective_battery_capacity_kwh == 86
    assert resolved.battery_capacity_source == "manual"


@pytest.fixture
def trip_advice_executor(monkeypatch):
    recorder_module = importlib.import_module("power_sync.optimization.ev_history_recorder")
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
    entry = executor.config_entry = types.SimpleNamespace(
        data={}, options={"generic_charger_enabled": True}, entry_id="entry-1",
    )
    key = "generic_ev"
    executor._settings = {key: ev_planner.AutoScheduleSettings(
        vehicle_id=key, enabled=True, charger_type="generic", target_soc=90,
        auto_apply_suggestions=False,
        departure_times={0: "08:00"}, limit_grid_import=True, consume_battery_level=30,
    )}
    executor._state = {}
    store = types.SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
    pair = recorder_module.EVHistorySources("sensor.car_soc", "device_tracker.car")
    points = []
    for week in (1, 2, 3):
        first = (now - timedelta(weeks=week)).replace(hour=7)
        points.extend([[(first + timedelta(minutes=minute)).timestamp(), soc, home]
                       for minute, soc, home in ((0, 80, True), (25, 77, False), (75, 70, True))])
    recorder = object.__new__(recorder_module.EVHistoryRecorder)
    recorder.points = {pair.identity: points}
    optimizer = types.SimpleNamespace(
        _entry=entry, _use_historical_ev_data=True, _historical_ev_status={"vehicles": {key: {}}},
        _ev_history_recorder=recorder, _config=types.SimpleNamespace(battery_capacity_wh=10000),
    )
    runtime = {"store": store, "auto_schedule_executor": executor, "optimization_coordinator": optimizer}
    executor.hass = types.SimpleNamespace(data={"power_sync": {entry.entry_id: runtime}})
    executor._resolve_vehicle_vin = lambda _key: None
    executor.resolve_vehicle_capacity = lambda *_: None
    executor.request_shared_smart_replan = lambda *_: None
    sources = {key: pair}
    monkeypatch.setattr(recorder_module, "discover_sources", lambda *_: sources)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    return executor, store, runtime, sources


def test_trip_advice_cannot_use_another_entry_or_ambiguous_profile(trip_advice_executor):
    executor, store, runtime, sources = trip_advice_executor
    key = "generic_ev"
    advice = executor.setting_suggestions(key)
    assert advice["suggestions"][0]["suggested"] == "07:15"
    sources["sigenergy_charger"] = sources[key]
    assert executor.setting_suggestions(key)["suggestions"] == []
    del sources["sigenergy_charger"]
    runtime["optimization_coordinator"]._entry = types.SimpleNamespace(entry_id="entry-1")
    assert executor.setting_suggestions(key)["suggestions"] == []
    assert executor.setting_suggestions("sigenergy_charger")["suggestions"] == []
    store.async_save.assert_not_awaited()


def test_trip_advice_apply_is_guarded_and_policy_is_never_auto_applied(trip_advice_executor):
    executor, store, runtime, sources = trip_advice_executor
    key = "generic_ev"
    settings = executor._settings[key]
    expected = executor.setting_suggestions(key)
    policy = {"weekday": 0, "action": "allow_grid_after_floor"}
    conflict_type = importlib.import_module("power_sync.ev_mode_settings").SmartScheduleSettingsConflict
    assert expected["conflicts"][0]["weekday"] == 0
    asyncio.run(executor._auto_apply_setting_suggestions())
    store.async_save.assert_not_awaited()
    with pytest.raises(conflict_type):
        asyncio.run(executor.async_apply_setting_suggestions(store, key, expected={"stale": True}))
    store.async_save.assert_not_awaited()
    settings.auto_apply_suggestions = True
    asyncio.run(executor._auto_apply_setting_suggestions())
    asyncio.run(executor._auto_apply_setting_suggestions())
    store.async_save.assert_awaited_once()
    assert settings.departure_times == {0: "07:15"}
    assert settings.get_effective_stop_at_battery_floor(0) is True
    with pytest.raises(conflict_type):
        asyncio.run(executor.async_apply_setting_suggestions(store, key, expected=expected, resolution=policy))
    expected = executor.setting_suggestions(key)
    asyncio.run(executor.async_apply_setting_suggestions(store, key, expected=expected, resolution=policy))
    assert store.async_save.await_count == 2
    persisted = store.async_save.await_args.args[0]["auto_schedule_settings"][key]
    assert persisted["departure_stop_at_battery_floor"] == {"0": False}
    assert persisted["stop_at_battery_floor"] is True
    assert ev_planner.AutoScheduleSettings.from_dict(persisted).auto_apply_suggestions is True


@pytest.mark.parametrize("saved_target,daily_use,effective_target", [(80, 16, 80), (60, 50, 60), (55, 50, 65)])
def test_trip_learning_keeps_saved_target_floor_when_auto_applying(
    trip_advice_executor, saved_target, daily_use, effective_target,
):
    executor, store, runtime, sources = trip_advice_executor
    key = "generic_ev"
    settings = executor._settings[key]
    settings.target_soc = saved_target
    settings.auto_apply_suggestions = True
    recorder = runtime["optimization_coordinator"]._ev_history_recorder
    now = ev_planner.dt_util.now()
    recorder.points[sources[key].identity] = [
        [(first + timedelta(minutes=minute)).timestamp(), soc, home]
        for days_ago in (6, 7, 13, 14, 20, 21)
        for first in [(now - timedelta(days=days_ago)).replace(hour=7)]
        for minute, soc, home in ((0, 90, True), (25, 90, False), (75, 90 - daily_use, True))
    ]

    advice = executor.setting_suggestions(key)
    targets = [row["suggested"] for row in advice["suggestions"] if row["kind"] == "target_soc"]
    asyncio.run(executor._auto_apply_setting_suggestions())
    store.async_save.assert_awaited_once()
    persisted = store.async_save.await_args.args[0]["auto_schedule_settings"][key]
    assert persisted["target_soc"] == executor.get_settings(key).target_soc == effective_target
    assert targets == ([effective_target] if effective_target > saved_target else [])
    assert persisted["departure_times"]["0"] == "07:15"


def test_trip_learning_defaults_on_only_for_a_new_schedule():
    model = ev_planner.AutoScheduleSettings
    assert model(vehicle_id="generic_ev").auto_apply_suggestions is True
    assert model.from_dict({"vehicle_id": "generic_ev", "enabled": True}).auto_apply_suggestions is False
    assert model.from_dict({"vehicle_id": "generic_ev", "auto_apply_suggestions": False}).auto_apply_suggestions is False


def test_generic_charger_load_provisions_disabled_runtime_schedule_candidate(monkeypatch):
    """A first Generic Charger schedule can be configured without a saved row."""
    class Store:
        saved = []

        async def async_load(self):
            return {}

        async def async_save(self, data):
            self.saved.append(data)

    async def no_fleet_vehicles(*args, **kwargs):
        return []

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", no_fleet_vehicles)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={})
    executor.config_entry = types.SimpleNamespace(
        data={},
        options={"generic_charger_enabled": True},
        entry_id="entry-1",
    )
    executor._settings = {}
    executor._state = {}

    store = Store()
    asyncio.run(executor.load_settings(store))

    assert set(executor._settings) == {"generic_ev"}
    assert executor._settings["generic_ev"].enabled is False
    assert executor._settings["generic_ev"].charger_type == "generic"
    assert set(executor._state) == {"generic_ev"}
    assert store.saved == []


def test_shared_price_caps_persist_independently_and_reload(monkeypatch):
    """Options must edit the API's store without changing other EV settings."""
    from copy import deepcopy

    class Store:
        def __init__(self):
            self._data = {"auto_schedule_settings": {
                "shared_ev_profile_a": {"vehicle_id": "shared_ev_profile_a", "enabled": True,
                                        "target_soc": 52, "max_grid_price_cents": 25.0},
                "shared_ev_profile_b": {"vehicle_id": "shared_ev_profile_b", "enabled": False,
                                        "target_soc": 80, "max_grid_price_cents": 40.0},
                "generic_ev": {"vehicle_id": "generic_ev", "max_grid_price_cents": 7.0},
            }, "cached_vehicle_soc": {"shared_ev_profile_a": {"soc": 30}}}
            self.saves = 0

        async def async_load(self):
            return deepcopy(self._data)

        async def async_save(self, data):
            self._data = deepcopy(data)
            self.saves += 1

    store = Store()
    asyncio.run(ev_planner.save_shared_auto_schedule_price_caps(
        store, {"shared_ev_profile_a": 30.0}))
    assert store.saves == 1
    saved = store._data["auto_schedule_settings"]
    assert saved["shared_ev_profile_a"]["max_grid_price_cents"] == 30.0
    assert saved["shared_ev_profile_a"]["target_soc"] == 52
    assert saved["shared_ev_profile_b"]["max_grid_price_cents"] == 40.0
    assert saved["generic_ev"]["max_grid_price_cents"] == 7.0
    assert store._data["cached_vehicle_soc"] == {"shared_ev_profile_a": {"soc": 30}}

    async def no_fleet_vehicles(*args, **kwargs):
        return []
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", no_fleet_vehicles)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={})
    executor.config_entry = types.SimpleNamespace(data={}, options={}, entry_id="entry-1")
    executor._settings = {}
    executor._state = {}
    asyncio.run(executor.load_settings(store))
    assert executor._settings["shared_ev_profile_a"].max_grid_price_cents == 30.0
    assert executor._settings["shared_ev_profile_b"].max_grid_price_cents == 40.0


@pytest.mark.parametrize("vehicle_id", ["generic_ev", "another_ev"])
@pytest.mark.parametrize("entry_switch", ["switch.current_charger", ""])
def test_coordinated_and_solar_generic_use_correct_charger_entities(monkeypatch, vehicle_id, entry_switch):
    stale_switch = "input_boolean.app_charger"
    opts = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": entry_switch,
        "generic_charger_amps_entity": "number.charger_amps",
    }
    row = {
        "vehicle_id": vehicle_id, "charger_type": "generic",
        "charger_switch_entity": stale_switch, "max_amps": 16,
    }
    store = types.SimpleNamespace(_data={"vehicle_charging_configs": [row]})
    hass = types.SimpleNamespace(data={ev_planner.DOMAIN: {"entry-1": {"automation_store": store}}})
    entry = types.SimpleNamespace(entry_id="entry-1", options=opts, data={})
    monkeypatch.setattr(ev_planner, "_get_optimizer_battery_params", lambda *_: {})
    expected = entry_switch if vehicle_id == "generic_ev" else stale_switch

    for build, extra in (
        (ev_planner._build_dynamic_charging_params, {"owner_mode": "scheduled"}),
        (ev_planner._build_dynamic_stop_params, {}),
    ):
        params = build(hass, ev_planner.DOMAIN, entry, opts, **extra)
        assert params["charger_switch_entity"] == expected
        assert params["max_charge_amps"] == 16

    solar = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, store._data)
    assert solar[0]["charger_switch_entity"] == expected
    assert row["charger_switch_entity"] == stale_switch


def test_configured_generic_backend_overrides_stale_ocpp_synthetic_type():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )

    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"generic_charger_enabled": True},
    ) == "generic"


def test_real_vin_preserves_explicit_ocpp_backend():
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="5YJTEST0000000002",
        charger_type="ocpp",
    )

    assert ev_planner._effective_auto_schedule_charger_type(
        settings,
        {"generic_charger_enabled": True},
    ) == "ocpp"


@pytest.mark.parametrize("vehicle_id", ["LRWYTEST000000001", "sigenergy_charger", "shared_ev_profile_a"])
@pytest.mark.parametrize("generic", [False, True])
def test_disabled_sigenergy_schedule_does_not_dispatch_to_an_unbound_charger(monkeypatch, vehicle_id, generic):
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace(data={}, states=types.SimpleNamespace(get=lambda _: None))
    executor.config_entry = types.SimpleNamespace(
        entry_id="entry-1", data={"sigenergy_charger_enabled": True},
        options={"sigenergy_charger_enabled": False, "generic_charger_enabled": generic},
    )
    executor._state = {}
    executor._last_external_smart_schedule_stops = {}
    executor._current_charge_amps = {}
    executor._charge_rate_change_threshold = 1
    executor._resolve_vehicle_vin = lambda _: vehicle_id
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor.get_execution_plan = lambda _, state: state.current_plan
    settings = ev_planner.AutoScheduleSettings(vehicle_id=vehicle_id, charger_type="sigenergy", enabled=True)
    state = ev_planner.AutoScheduleState(vehicle_id=vehicle_id)
    start = AsyncMock(return_value=True)
    rate = AsyncMock(return_value=True)
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", types.SimpleNamespace(
        _action_start_ev_charging_dynamic=start, _set_vehicle_amps=rate,
    ))
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    monkeypatch.setattr(ev_planner, "_get_optimizer_battery_params", lambda *args, **kw: {})
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: types.SimpleNamespace(weekday=lambda: 0))

    started = asyncio.run(executor._start_charging(vehicle_id, settings, state, "price_level_charging"))
    updated = asyncio.run(executor._set_vehicle_charge_rate(vehicle_id, 3000, settings))
    stopped = asyncio.run(executor._stop_charging(vehicle_id, settings, state))
    start.assert_not_awaited()
    rate.assert_not_awaited()
    stop.assert_not_awaited()
    assert not (started or updated or stopped)
    assert settings.charger_type == "sigenergy"


def test_legacy_sigenergy_profile_requires_effective_enable_flag():
    settings = ev_planner.AutoScheduleSettings(vehicle_id="sigenergy_charger", charger_type="sigenergy")
    data = {"sigenergy_charger_enabled": True}
    options = {}
    assert ev_planner._effective_auto_schedule_charger_type(settings, {**data, **options}) == "sigenergy"
    assert ev_planner._effective_auto_schedule_charger_type(settings, {**data, "sigenergy_charger_enabled": False}) is None
    assert ev_planner._effective_auto_schedule_charger_type(settings, {}) is None


def test_stale_synthetic_ocpp_start_uses_configured_generic_backend(monkeypatch):
    captured = {}
    fake_actions = types.ModuleType("power_sync.automations.actions")

    async def fake_start(hass, entry, params, context=None):
        captured.update(params)
        return True

    fake_actions._action_start_ev_charging_dynamic = fake_start
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.actions",
        fake_actions,
    )
    monkeypatch.setattr(
        ev_planner,
        "_get_optimizer_battery_params",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: types.SimpleNamespace(weekday=lambda: 0),
    )

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace()
    executor.config_entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.charger_charge_control",
        },
    )
    executor._last_external_smart_schedule_stops = {}
    executor._resolve_vehicle_vin = lambda vehicle_id: None
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id="generic_ev",
        charger_type="ocpp",
    )
    state = ev_planner.AutoScheduleState(vehicle_id="generic_ev")

    asyncio.run(
        executor._start_charging(
            "generic_ev",
            settings,
            state,
            "price_level_charging",
        )
    )

    assert state.is_charging is True
    assert captured["charger_type"] == "generic"
    assert captured["vehicle_id"] == "generic_ev"
    assert captured["vehicle_vin"] == "generic_ev"
    assert (
        captured["charger_switch_entity"]
        == "switch.charger_charge_control"
    )


def test_failed_start_backoff_suppresses_immediate_retry(monkeypatch):
    calls = []
    fake_actions = types.ModuleType("power_sync.automations.actions")

    async def fake_start(*args, **kwargs):
        calls.append(True)
        return True

    fake_actions._action_start_ev_charging_dynamic = fake_start
    monkeypatch.setitem(
        sys.modules,
        "power_sync.automations.actions",
        fake_actions,
    )
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 100.0)

    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._start_failure_state = {
        "generic_ev": (1, 130.0),
    }

    started = asyncio.run(
        executor._start_charging(
            "generic_ev",
            ev_planner.AutoScheduleSettings(vehicle_id="generic_ev"),
            ev_planner.AutoScheduleState(vehicle_id="generic_ev"),
            "price_level_charging",
        )
    )

    assert started is False
    assert calls == []


def test_failed_start_backoff_is_exponential_and_bounded(monkeypatch):
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: 100.0)
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor._start_failure_state = {}

    delays = [
        executor._record_start_failure("generic_ev")[1]
        for _ in range(10)
    ]

    assert delays[:4] == [30, 60, 120, 240]
    assert delays[-1] == ev_planner.AUTO_SCHEDULE_START_RETRY_MAX_SECONDS


def test_pending_shared_handover_is_not_a_failed_start(monkeypatch):
    fake_actions = types.ModuleType("power_sync.automations.actions")
    async def pending_start(*args, **kwargs):
        args[2]["shared_loadpoint_binding"] = True
        args[2]["active_logical_vehicle_id"] = "shared_ev_profile_a"
        return False
    async def grid_limit(*args, **kwargs):
        return None
    fake_actions._action_start_ev_charging_dynamic = pending_start
    fake_actions._resolve_max_grid_import_kw = grid_limit
    fake_actions._shared_handover_waiting = lambda *args: True
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", fake_actions)
    monkeypatch.setattr(ev_planner, "_get_optimizer_battery_params", lambda *args, **kwargs: {})
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: types.SimpleNamespace(weekday=lambda: 0))
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = types.SimpleNamespace()
    executor.config_entry = types.SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True, "generic_charger_switch_entity": "switch.charger"})
    executor._resolve_vehicle_vin = lambda vehicle_id: None
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id="generic_ev", charger_type="generic")
    state = ev_planner.AutoScheduleState(vehicle_id="generic_ev")
    assert not asyncio.run(executor._start_charging("generic_ev", settings, state, "grid"))
    assert not getattr(executor, "_start_failure_state", {})
