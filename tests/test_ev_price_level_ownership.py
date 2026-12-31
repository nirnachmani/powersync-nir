"""Tests for price-level EV charging ownership guards."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from conftest import pinned_sys_modules


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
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
_ha_er = sys.modules.setdefault(
    "homeassistant.helpers.entity_registry",
    types.ModuleType("homeassistant.helpers.entity_registry"),
)
_ha_dr = sys.modules.setdefault(
    "homeassistant.helpers.device_registry",
    types.ModuleType("homeassistant.helpers.device_registry"),
)
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_aiohttp_client = sys.modules.setdefault(
    "homeassistant.helpers.aiohttp_client",
    types.ModuleType("homeassistant.helpers.aiohttp_client"),
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_er.async_get = lambda hass: getattr(hass, "entity_registry", SimpleNamespace(entities={}))
_ha_dr.async_get = lambda hass: SimpleNamespace(devices={})
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)
_ha_dt.now = getattr(_ha_dt, "now", lambda *args, **kwargs: None)
_ha_dt.utcnow = getattr(_ha_dt, "utcnow", lambda *args, **kwargs: None)
_ha_helpers.entity_registry = _ha_er
_ha_helpers.device_registry = _ha_dr
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_helpers.aiohttp_client = _ha_aiohttp_client
_ha_root.helpers = _ha_helpers
_ha_util.dt = _ha_dt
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

if not hasattr(sys.modules.get("power_sync.const"), "TESLA_INTEGRATIONS"):
    sys.modules.pop("power_sync.const", None)

ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")

# Captured after this module's stub tree is live.  Product code imports some
# helpers lazily inside a function, resolving sys.modules at call time, so a
# later test file replacing an entry would otherwise hand these tests a foreign
# stub -- an aiohttp_client whose session getter this file never patched.
_OWNED_STUB_MODULES = {
    name: module
    for name, module in sys.modules.items()
    if name.startswith("homeassistant")
}


@pytest.fixture(autouse=True)
def _pin_owned_stub_modules():
    with pinned_sys_modules(_OWNED_STUB_MODULES):
        yield
ev_pricing = importlib.import_module("power_sync.automations.ev_pricing")
ev_capacity = importlib.import_module("power_sync.automations.ev_vehicle_capacity")


VIN = "5YJTEST0000000001"


@pytest.mark.parametrize(
    "price,priority,window_source,expected",
    [
        (None, "cost_optimized", None, (False, "waiting")),
        (None, "solar_preferred", None, (False, "waiting")),
        (None, "solar_only", None, (False, "waiting")),
        (None, "cost_optimized", "grid_offpeak", (True, "grid_offpeak")),
        (None, "cost_optimized", "solar_surplus", (True, "solar_surplus")),
        (-5, "cost_optimized", None, (True, "grid_free")),
        (0, "cost_optimized", None, (True, "grid_free")),
    ],
)
def test_missing_import_price_preserves_independent_eligibility(
    monkeypatch, price, priority, window_source, expected,
):
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    windows = []
    if window_source:
        windows.append(SimpleNamespace(
            start_time="2026-09-17T11:00:00", end_time="2026-09-17T13:00:00",
            source=window_source, price_cents_kwh=10,
        ))
    result = asyncio.run(planner.should_charge_now(
        vehicle_id=VIN, plan=SimpleNamespace(windows=windows, target_time=None),
        current_surplus_kw=5, current_price_cents=price,
        current_export_price_cents=0, battery_soc=100, priority=priority,
    ))
    assert (result[0], result[2]) == expected
    if not expected[0]:
        assert result[1] == "Current retail price unavailable"


def test_smart_schedule_effective_policy_is_recorded(monkeypatch, tmp_path):
    import importlib, json
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=54)
    executor._get_current_price = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock()
    executor._restore_curtailment = AsyncMock()
    monkeypatch.setattr(ev_planner, '_stop_coordinated_charging', AsyncMock(return_value=True))
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    state.is_charging = True
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        await executor._evaluate_vehicle(VIN, settings, {'battery_soc': 100, 'solar_power': 0, 'load_power': 1000, 'grid_power': 1000}, None)
        await writer.close()
    asyncio.run(run())
    rows = [json.loads(x) for x in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    decision = next(x for x in rows if x['event'] == 'smart_schedule_policy')
    assert decision['should_charge'] is False and decision['price_cents'] is None
    assert decision['battery_soc'] == 100 and decision['reason'] == 'price_unavailable'


@pytest.mark.parametrize('missing,expected', [('solar_power', 'Solar power unavailable'), ('load_power', 'Home Load unavailable')])
def test_missing_site_input_cannot_authorize_smart_start(monkeypatch, missing, expected):
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass, entry = _FakeHass(), _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._get_vehicle_soc = AsyncMock(return_value=54)
    executor._start_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    live = {'battery_soc': 100, 'solar_power': 0, 'load_power': 1000, 'grid_power': 0}
    del live[missing]
    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, 10))
    executor._start_charging.assert_not_awaited()
    assert state.last_decision_reason == expected


def test_smart_decision_logs_only_safe_selected_changes(monkeypatch, caplog):
    a, b = "shared_ev_profile_a", "shared_ev_profile_b"
    hass = _FakeHass(states={"sensor.connected_vehicle": "a"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "A",
        "shared_loadpoint_profile_a_state": "a",
        "shared_loadpoint_profile_b_name": "B",
        "shared_loadpoint_profile_b_state": "b",
    }
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    for vehicle_id in (a, b, VIN):
        executor._settings[vehicle_id] = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=vehicle_id)
    clock = [0.0]
    monkeypatch.setattr(ev_planner.time, "monotonic", lambda: clock[0])
    requested = ["waiting", "Home Load unavailable"]

    async def evaluate_vehicle(vehicle_id, *_):
        state = executor.get_state(vehicle_id)
        state.last_decision, state.last_decision_reason = requested

    executor._evaluate_vehicle = evaluate_vehicle
    with caplog.at_level(30):  # Home Assistant's default WARNING threshold
        caplog.handler.setLevel(0)  # Observe records admitted by the emitting loggers.
        ev_planner._LOGGER.info("Unrelated EV planner message")
        asyncio.run(executor.evaluate({}))
        asyncio.run(executor.evaluate({}))
        requested[:] = ["away", "Private location and entity ID"]
        asyncio.run(executor.evaluate({}))
        clock[0] += 900
        asyncio.run(executor.evaluate({}))
    messages = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("EV decision: Smart Schedule")]
    assert len(messages) == 3
    assert "Home Load unavailable" in messages[0]
    assert "away" in messages[1] and messages[1] == messages[2]
    assert all(a in message and b not in message and VIN not in message
               and "Private location" not in message for message in messages)
    assert "Unrelated EV planner message" not in caplog.text


@pytest.mark.parametrize("stop_succeeds", [False, True])
def test_missing_import_price_owned_stop_status_and_retry(
    monkeypatch, stop_succeeds,
):
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=54)
    executor._get_current_price = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock()
    executor._restore_curtailment = AsyncMock()
    guarded_stop = AsyncMock(return_value=stop_succeeds)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", guarded_stop)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80)
    state = executor.get_state(VIN)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    state.is_charging = True
    state.started_at = now
    state.curtailment_override_active = True
    live = {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000}

    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, None))

    executor._start_charging.assert_not_awaited()
    guarded_stop.assert_awaited_once()
    assert guarded_stop.await_args.kwargs["vehicle_vin"] == VIN
    assert guarded_stop.await_args.kwargs["expected_owner_mode"] == "smart_schedule"
    assert guarded_stop.await_args.kwargs["stop_untracked"] is False
    assert state.is_charging is not stop_succeeds
    assert state.last_decision == ("stopped" if stop_succeeds else "charging")
    assert "Current retail price unavailable" in state.last_decision_reason
    if stop_succeeds:
        assert state.started_at is None
        executor._restore_curtailment.assert_awaited_once_with(state)
    else:
        assert "stop unconfirmed" in state.last_decision_reason
        assert state.started_at == now
        executor._restore_curtailment.assert_not_awaited()
        asyncio.run(executor._evaluate_vehicle(VIN, settings, live, None))
        assert guarded_stop.await_count == 2


def test_auto_schedule_runtime_uses_plan_departure_policy_across_midnight(
    monkeypatch,
):
    """A Monday deadline keeps its strategy and price policy on Sunday night."""
    now = datetime(2026, 10, 4, 23, 46, tzinfo=timezone.utc)  # Sunday
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    captured = {}

    class _Planner:
        def _is_grid_charging_blocked_at(self, _now):
            return False

        async def should_charge_now(self, **kwargs):
            captured.update(kwargs)
            return True, "planned deadline window", "grid_peak"

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=_Planner(),
    )
    executor._get_vehicle_soc = AsyncMock(return_value=50)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)

    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=80,
        priority=ev_planner.ChargingPriority.SOLAR_PREFERRED,
        departure_priorities={0: ev_planner.ChargingPriority.TIME_CRITICAL.value},
        max_grid_price_cents=25.0,
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=50,
        target_soc=80,
        target_time="2026-10-05T02:30:00",
        energy_needed_kwh=20.0,
        priority=ev_planner.ChargingPriority.TIME_CRITICAL.value,
        max_grid_price_cents=25.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-10-04T23:00:00",
                end_time="2026-10-05T03:00:00",
                source="grid_peak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=20.0,
                price_cents_kwh=31.0,
                reason="target_deadline",
            )
        ],
    )
    state.last_plan_update = now.replace(tzinfo=None)

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000},
            current_price_cents=31.0,
        )
    )

    assert captured["priority"] == ev_planner.ChargingPriority.TIME_CRITICAL
    assert executor._start_charging.await_args.args[3] == "grid_peak"
    assert executor._start_charging.await_args.kwargs["force_max_rate"] is True
    assert "Grid price" not in state.last_decision_reason


@pytest.mark.parametrize("live_price", [24.0, None, float("nan"), "bad"])
def test_smart_schedule_lowered_price_cap_blocks_stale_plan_grid_start(monkeypatch, live_price):
    """An old plan must not override a newly saved, stricter user ceiling."""
    now = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    class Planner:
        def _is_grid_charging_blocked_at(self, when):
            return False
        async def should_charge_now(self, **kwargs):
            return True, "planned grid window", "grid_offpeak"

    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), Planner())
    executor._get_vehicle_soc = AsyncMock(return_value=45)
    executor._start_charging = AsyncMock(return_value=True)
    executor._get_current_price = AsyncMock(return_value=None)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=VIN, target_soc=80, max_grid_price_cents=20.0,
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN, current_soc=45, target_soc=80, target_time=None,
        energy_needed_kwh=10.0, priority="cost_optimized", max_grid_price_cents=25.0,
        windows=[],
    )
    state.last_plan_update = now.replace(tzinfo=None)
    live = {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000}
    asyncio.run(executor._evaluate_vehicle(VIN, settings, live, current_price_cents=live_price))
    executor._start_charging.assert_not_awaited()
    assert ("max 20c" if live_price == 24.0 else "price unavailable") in state.last_decision_reason


@pytest.mark.parametrize("positive_slot", [True, False])
def test_running_paid_smart_rechecks_missing_price_even_without_a_planner_window(monkeypatch, positive_slot):
    now = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    actions = importlib.import_module("power_sync.automations.actions")
    monkeypatch.setattr(actions, "_optimizer_ev_slot",
                        lambda *_: (optimizer, VIN, 0, 7.36 if positive_slot else 0.))
    monkeypatch.setattr(actions, "_running_charger_confirms_availability", lambda *_: True)
    monkeypatch.setattr(ev_planner, "_running_policy_gap_scope", lambda *_: (runtime, ("same lease",)))
    row = SimpleNamespace(timestamp=now)
    optimizer = SimpleNamespace(_enabled=True, _current_schedule=SimpleNamespace(actions=[row]),
                                _config=SimpleNamespace(interval_minutes=5))
    runtime = {"params": {"owner_mode": "smart_schedule", "vehicle_id": VIN, "shared_loadpoint_binding": True}}
    planner = SimpleNamespace(_is_grid_charging_blocked_at=lambda *_: False,
                              should_charge_now=AsyncMock(return_value=(True, "window", "grid_offpeak")))
    executor = ev_planner.AutoScheduleExecutor(_FakeHass(), _FakeConfigEntry(), planner)
    executor._get_vehicle_soc = AsyncMock(return_value=45)
    executor._get_current_price = AsyncMock(return_value=None)
    executor._stop_charging = AsyncMock(return_value=True)
    executor._restore_curtailment = AsyncMock()
    executor._start_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN, target_soc=80,
                                               max_grid_price_cents=35.)
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(VIN, 45, 80, None, 10.)
    state.last_plan_update = now.replace(tzinfo=None)
    live = {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 1000}

    async def run():
        state.is_charging = True
        await executor._evaluate_vehicle(VIN, settings, live, current_price_cents=26.)
        state.current_plan = ev_planner.ChargingPlan(VIN, 45, 80, None, 10.)
        planner.should_charge_now.return_value = (False, "Current retail price unavailable", "waiting")
        await executor._evaluate_vehicle(VIN, settings, live, current_price_cents=None)
    asyncio.run(run())
    if positive_slot:
        executor._stop_charging.assert_not_awaited()
        assert state.last_decision == "charging"
    else:
        executor._stop_charging.assert_awaited_once()
    executor._start_charging.assert_not_awaited()


def test_price_log_value_formats_unknown_without_cents_suffix():
    assert ev_planner._format_price_log_value(None) == "unknown"
    assert ev_planner._format_price_log_value(12) == "12.0c"


def test_free_deadline_window_keeps_battery_target_control():
    free_window = ev_planner.PlannedChargingWindow(
        start_time="2026-07-31T10:00:00",
        end_time="2026-07-31T11:00:00",
        source="grid_super_off_peak",
        estimated_power_kw=7.36,
        estimated_energy_kwh=5.2,
        price_cents_kwh=0.001,
        reason="target_deadline_free_grid",
    )
    paid_window = ev_planner.PlannedChargingWindow(
        start_time="2026-08-01T04:00:00",
        end_time="2026-08-01T05:00:00",
        source="grid_peak",
        estimated_power_kw=7.36,
        estimated_energy_kwh=5.2,
        price_cents_kwh=51.0,
        reason="target_deadline",
    )

    assert not ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source=free_window.source,
        limit_grid_import=False,
        current_window=free_window,
    )
    assert ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source=paid_window.source,
        limit_grid_import=False,
        current_window=paid_window,
    )
    assert not ev_planner._should_force_deadline_max_rate(
        is_time_critical=True,
        source="grid_free",
        limit_grid_import=False,
        current_window=None,
    )


def test_time_critical_uses_partial_free_period_before_paid_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 15, 13, 18, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    paid_window = ev_planner.PlannedChargingWindow(
        start_time="2026-08-16T01:26:00",
        end_time="2026-08-16T05:00:00",
        source="grid_peak",
        estimated_power_kw=2.3,
        estimated_energy_kwh=7.8,
        price_cents_kwh=31.0,
        reason="target_deadline",
    )
    plan = SimpleNamespace(
        windows=[paid_window],
        target_time="2026-08-16T05:00:00",
        can_meet_target=True,
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=0.0,
            battery_soc=82.0,
            is_time_critical=True,
        )
    )

    assert should_charge is True
    assert reason == "Free grid power (0.0c/kWh)"
    assert source == "grid_free"


def test_time_critical_does_not_use_free_period_after_departure(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 16, 5, 1, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[],
        target_time="2026-08-16T05:00:00",
        can_meet_target=True,
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=0.0,
            battery_soc=82.0,
            is_time_critical=True,
        )
    )

    assert should_charge is False
    assert reason == "No current deadline charging window"
    assert source == "waiting"


def test_smart_schedule_yields_nonplanned_cheap_and_solar_opportunities(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 8, 18, 1, 0, tzinfo=brisbane_tz))
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(windows=[])
    for price, solar, priority in (
        (5.0, 0.0, ev_planner.ChargingPriority.COST_OPTIMIZED),
        (25.0, 4.0, ev_planner.ChargingPriority.SOLAR_PREFERRED),
    ):
        should_charge, _, source = asyncio.run(planner.should_charge_now(
            vehicle_id=VIN, plan=plan, current_surplus_kw=solar,
            current_price_cents=price, battery_soc=80.0,
            current_export_price_cents=0.0, priority=priority,
        ))
        assert should_charge is False
        assert source == "waiting"


def test_cost_optimized_waits_for_planned_free_window(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 1, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T14:00:00",
                source="grid_free",
                estimated_power_kw=2.3,
                estimated_energy_kwh=9.2,
                price_cents_kwh=0.0,
                reason="lowest_cost",
            )
        ]
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=15.0,
            battery_soc=72.0,
            is_time_critical=False,
        )
    )

    assert should_charge is False
    assert reason == "Waiting for 10:00 (9.0h, 0c)"
    assert source == "waiting"


@pytest.mark.parametrize(
    ("priority", "expected_should_charge", "expected_source"),
    (
        (ev_planner.ChargingPriority.COST_OPTIMIZED, False, "waiting"),
        (ev_planner.ChargingPriority.SOLAR_PREFERRED, False, "waiting"),
        (ev_planner.ChargingPriority.SOLAR_ONLY, False, "waiting"),
    ),
)
def test_smart_schedule_yields_unplanned_solar_regardless_of_strategy(
    monkeypatch,
    priority,
    expected_should_charge,
    expected_source,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T14:00:00",
                source="grid_free",
                estimated_power_kw=7.36,
                estimated_energy_kwh=29.44,
                price_cents_kwh=0.0,
                reason="lowest_cost",
            )
        ]
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=8.0,
            battery_soc=80.0,
            priority=priority,
        )
    )

    assert should_charge is expected_should_charge
    assert source == expected_source


def test_solar_only_live_decision_blocks_high_value_export(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "solar_surplus_config"
    ] = {"max_export_price_cents": 15.0}
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=SimpleNamespace(windows=[SimpleNamespace(
                start_time="2026-08-18T09:00:00",
                end_time="2026-08-18T10:00:00",
                source="solar_surplus", price_cents_kwh=20.0,
            )]),
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=20.0,
            battery_soc=80.0,
            priority=ev_planner.ChargingPriority.SOLAR_ONLY,
        )
    )

    assert should_charge is False
    assert reason == "Export value 20.0c/kWh exceeds Solar Surplus limit 15.0c/kWh"
    assert source == "waiting"


def test_time_critical_live_decision_can_override_high_export_value(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T09:00:00",
                end_time="2026-08-18T10:00:00",
                source="solar_surplus",
                estimated_power_kw=3.5,
                estimated_energy_kwh=3.5,
                price_cents_kwh=20.0,
                reason="target_deadline",
            )
        ],
        target_time="2026-08-18T10:00:00",
        can_meet_target=True,
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=20.0,
            battery_soc=80.0,
            is_time_critical=True,
            priority=ev_planner.ChargingPriority.TIME_CRITICAL,
        )
    )

    assert should_charge is True
    assert source == "solar_surplus"


def test_cost_optimized_still_executes_a_planned_solar_window(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 10, 30, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = SimpleNamespace(
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-18T10:00:00",
                end_time="2026-08-18T11:00:00",
                source="solar_surplus",
                estimated_power_kw=3.5,
                estimated_energy_kwh=3.5,
                price_cents_kwh=0.0,
                reason="cost_optimized",
            )
        ]
    )

    should_charge, reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=3.5,
            current_price_cents=31.0,
            current_export_price_cents=8.0,
            battery_soc=80.0,
            priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
        )
    )

    assert should_charge is True
    assert reason == "In planned solar_surplus window (0c)"
    assert source == "solar_surplus"


def test_smart_solar_owner_yields_only_after_stop_delay_expired():
    decide = ev_planner._should_block_smart_schedule_solar_start
    assert not decide(0.5, 1.4, 'smart_schedule_solar_surplus', stop_delay_elapsed=False)
    assert decide(0.5, 1.4, 'smart_schedule_solar_surplus', stop_delay_elapsed=True)
    assert not decide(2.0, 1.4, 'smart_schedule_solar_surplus', stop_delay_elapsed=True)
    assert decide(0.5, 1.4, None, stop_delay_elapsed=False)


def test_active_smart_schedule_solar_session_delegates_low_surplus_stop():
    assert not ev_planner._should_block_smart_schedule_solar_start(
        current_surplus_kw=3.0,
        min_surplus_kw=3.5,
        owner_mode="smart_schedule_solar_surplus",
    )


@pytest.mark.parametrize("owner_mode", (None, "solar_surplus", "smart_schedule"))
def test_inactive_smart_schedule_solar_start_keeps_minimum_gate(owner_mode):
    assert ev_planner._should_block_smart_schedule_solar_start(
        current_surplus_kw=3.0,
        min_surplus_kw=3.5,
        owner_mode=owner_mode,
    )


def test_amber_raw_one_second_starts_weight_current_and_future_hours(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 1, 20, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = []
    for channel, prices in (("general", (10, 30, 20, 40)), ("feedIn", (-2, 6, 2, 4))):
        intervals = [("01:00:01", "01:30:00", 30, prices[0])]
        intervals += [(f"01:{minute:02d}:01", f"01:{minute + 5:02d}:00" if minute < 55 else "02:00:00", 5, prices[1]) for minute in range(30, 60, 5)]
        intervals += [("02:00:01", "02:30:00", 30, prices[2]), ("02:30:01", "03:00:00", 30, prices[3])]
        rows.extend(dict(startTime=f"2026-07-03T{start}+09:30", endTime=f"2026-07-03T{end}+09:30",
                         duration=duration, channelType=channel, perKwh=price)
                    for start, end, duration, price in intervals)
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": list(reversed(rows))})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))
    assert [(p.hour, p.import_cents, p.export_cents) for p in result] == [
        ("2026-07-03T01:00:00", 25, -4), ("2026-07-03T02:00:00", 30, -3)]


@pytest.mark.parametrize(
    ("start", "duration", "expected"),
    [("01:30:00", 30, 20), ("01:30:02", 30, 30),
     ("01:29:59", 30, 30), ("01:30:01", None, 30),
     ("01:30:01", 0, 30), ("01:30:01", True, 30)],
)
def test_amber_explicit_bounds_preserve_gaps_overlaps_and_invalid_durations(monkeypatch, start, duration, expected):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [
        dict(startTime="2026-07-03T01:00:01+09:30", endTime="2026-07-03T01:30:00+09:30", duration=30, perKwh=10),
        dict(startTime=f"2026-07-03T{start}+09:30", endTime="2026-07-03T02:00:00+09:30", duration=duration, perKwh=30),
        dict(startTime="2026-07-03T01:00:00+09:30", endTime="2026-07-03T02:00:00+09:30", duration=60, channelType="feedIn", perKwh=-2),
    ]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))
    assert (result[0].import_cents, result[0].export_cents) == (expected, 2)


def test_amber_forecast_weighted_real_intervals(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [
        {"nemTime": "2026-07-03T01:30:00+09:30", "duration": 30, "channelType": "general", "perKwh": 30},
        {"nemTime": "2026-07-03T02:00:00+09:30", "duration": 30, "channelType": "general", "perKwh": 40},
        {"nemTime": "2026-07-03T02:00:00+09:30", "duration": 60, "channelType": "feedIn", "perKwh": -4},
    ]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": list(reversed(rows))})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))
    assert [(p.hour, p.import_cents, p.export_cents) for p in forecast] == [("2026-07-03T01:00:00", 35, 4)]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # The five-minute rate is weighted by time, not record count.
        ([("01:05", 5, 120), ("02:00", 55, 0)], 10),
        ([("01:30", 30, 10), ("02:00", 25, 20)], 30),
        ([("01:40", 40, 10), ("02:00", 30, 20)], 30),
        ([("02:00", 60, 10), ("02:00", 60, 20)], 30),
        ([("01:30", 30, float("nan")), ("02:00", 30, 20)], 30),
        ([("01:30", 30, 10), ("01:30", 30, 10), ("02:00", 30, 20)], 15),
    ],
)
def test_amber_weighted_coverage_and_duplicates(monkeypatch, caplog, rows, expected):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    forecast_rows = [dict(nemTime=f"2026-07-03T{end}:00+09:30", duration=duration,
                          channelType="general", perKwh=price) for end, duration, price in rows]
    forecast_rows.append(dict(startTime="2026-07-03T01:00:00+09:30", endTime="2026-07-03T02:00:00+09:30",
                              channelType="feedIn", perKwh=-2))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": forecast_rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))
    assert (result[0].import_cents, result[0].export_cents) == (expected, 2)
    if expected == 30:
        assert "using 30c default" in caplog.text


def test_amber_weighted_missing_coverage_logs_once_per_channel(monkeypatch, caplog):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [
        dict(nemTime="2026-07-03T01:30:00+09:30", duration=30, channelType="general", perKwh=10),
        dict(nemTime="2026-07-03T02:30:00+09:30", duration=30, channelType="feedIn", perKwh=-2),
        dict(nemTime="2026-07-03T04:00:00+09:30", duration=60, channelType="general", perKwh=20),
    ]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(3))
    assert [(p.import_cents, p.export_cents) for p in result] == [(30, 8), (30, 8), (20, 8)]
    warnings = [record.getMessage() for record in caplog.records if "coverage" in record.getMessage()]
    assert len(warnings) == 2
    assert any("general" in message and "2 hours" in message and "2026-07-03T01:00:00+09:30" in message and "using 30c default" in message for message in warnings)
    assert any("feedIn" in message and "3 hours" in message and "2026-07-03T01:00:00+09:30" in message and "using 8c default" in message for message in warnings)


def test_amber_weighted_current_hour_requires_remaining_coverage(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 1, 20, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [dict(nemTime="2026-07-03T01:30:00+09:30", duration=30, perKwh=10),
            dict(nemTime="2026-07-03T02:00:00+09:30", duration=30, perKwh=30)]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(1))
    assert result[0].import_cents == 25
    assert result[0].export_cents == 8


def test_amber_weighted_adelaide_dst_fold(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 4, 5, 0, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [dict(startTime="2026-04-05T02:00:00+10:30", endTime="2026-04-05T02:00:00+09:30", perKwh=10),
            dict(startTime="2026-04-05T02:00:00+09:30", endTime="2026-04-05T03:00:00+09:30", perKwh=20)]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))
    assert [(p.hour, p.import_cents) for p in result] == [("2026-04-05T02:00:00+10:30", 10), ("2026-04-05T02:00:00+09:30", 20)]


def test_amber_weighted_explicit_bounds_split_and_override_nem(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 10, 4, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [dict(startTime="2026-10-04T01:00:00+09:30", endTime="2026-10-04T04:00:00+10:30",
                 nemTime="2026-10-04T06:00:00+10:30", duration=5, perKwh=-5)]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(3))
    assert [(p.hour, p.import_cents, p.period) for p in result] == [
        ("2026-10-04T01:00:00", -5, "offpeak"), ("2026-10-04T03:00:00", -5, "offpeak")]


def test_flow_power_retains_original_forecast_route(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [dict(nemTime="2026-07-03T01:30:00+09:30", duration=30, perKwh=11),
            dict(nemTime="2026-07-03T02:00:00+09:30", duration=30, perKwh=44)]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token", "electricity_provider": "flow_power"}
    result = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))
    # Preserve the legacy UTC-hour grouping, including its half-hour-offset collision.
    assert [(p.hour, p.import_cents) for p in result] == [("2026-07-03T01:00:00", 11)]


def test_amber_no_usable_intervals_uses_existing_fallback(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": [
        dict(startTime="2026-07-03T01:00:00+09:30", perKwh=1)]})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    forecaster = ev_planner.PriceForecaster(hass, entry)
    sentinel = [ev_planner.PriceForecast(hour="fallback", import_cents=99, export_cents=8, period="peak")]
    async def fallback(hours):
        return sentinel
    monkeypatch.setattr(forecaster, "_get_sigenergy_tariff_forecast", fallback)
    assert asyncio.run(forecaster.get_price_forecast(1)) is sentinel


def test_smart_plan_records_actual_forecast_and_windows(monkeypatch, tmp_path):
    import importlib, json
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    async def forecast(_hours):
        ev_planner._smart_price_forecast_source.set('amber_weighted')
        return [ev_planner.PriceForecast('2026-09-17T13:00:00', 10, 4, 'offpeak'),
                ev_planner.PriceForecast('2026-09-17T14:00:00', 30, 5, 'peak')]
    planner.price_forecaster.get_price_forecast = forecast
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[
        ev_planner.SurplusForecast('2026-09-17T13:00:00', 4, 2, 2, .8)])
    async def run():
        disabled = await planner.plan_charging(
            vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55, target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            charger_power_kw=4, priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
            max_grid_price_cents=20)
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        from power_sync.automations.actions import _decision_trace_id
        token = _decision_trace_id.set((asyncio.current_task(), 'a' * 32))
        result = await planner.plan_charging(
            vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55, target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            charger_power_kw=4, priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
            max_grid_price_cents=20)
        _decision_trace_id.reset(token)
        await writer.close()
        return result, disabled
    result, disabled = asyncio.run(run())
    assert result.to_dict() == disabled.to_dict()
    rows = [json.loads(x) for x in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    event = next(row for row in rows if row['event'] == 'smart_schedule_plan')
    assert event['profile'] == 'shared_ev_profile_a'
    assert event['trace_id'] == 'a' * 32
    assert event['price_forecast_source'] == 'amber_weighted'
    assert event['forecast_candidates'][0]['import_cents'] == 10
    assert event['forecast_candidates'][0]['surplus_kw'] == 2
    assert event['forecast_candidates'][1]['import_cents'] == 30
    assert event['candidate_decisions'][1]['grid_reason'] == 'price_cap'
    assert event['candidate_decisions'][0]['solar_eligible'] is True
    assert event['candidate_decisions'][0]['solar_rank'] == 1
    assert event['candidate_decisions'][0]['solar_selected'] is True
    assert event['candidate_decisions'][0]['grid_rank'] == 2
    assert event['candidate_decisions'][0]['grid_selected'] is True
    assert event['max_price_cents'] == 20
    assert len(event['planned_windows']) == len(result.windows)
    assert all('vehicle_id' not in row for row in rows)


@pytest.mark.parametrize('priority', [ev_planner.ChargingPriority.SOLAR_ONLY,
                                     ev_planner.ChargingPriority.SOLAR_PREFERRED])
def test_solar_only_plan_records_actual_candidate_rejections(monkeypatch, tmp_path, priority):
    import importlib, json
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[
        ev_planner.PriceForecast('2026-09-17T13:00:00', 10, 4, 'offpeak'),
        ev_planner.PriceForecast('2026-09-17T14:00:00', 10, 4, 'offpeak')])
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[
        ev_planner.SurplusForecast('2026-09-17T13:00:00', 1, 1, 0, .8),
        ev_planner.SurplusForecast('2026-09-17T14:00:00', 5, 1, 4, .8)])
    async def run():
        kwargs = dict(vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55,
            target_time=datetime(2026, 9, 17, 16, tzinfo=timezone.utc),
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            charger_power_kw=4, priority=priority)
        without = await planner.plan_charging(**kwargs)
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        with_log = await planner.plan_charging(**kwargs)
        await writer.close()
        return without, with_log
    without, with_log = asyncio.run(run())
    assert without.to_dict() == with_log.to_dict()
    event = next(json.loads(row) for row in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()
                 if json.loads(row)['event'] == 'smart_schedule_plan')
    assert event['candidate_capture'] == 'complete'
    assert event['candidate_decisions'][0]['solar_reason'] == 'insufficient_solar'
    assert event['candidate_decisions'][1]['solar_selected'] is True


def test_solar_preferred_records_grid_price_cap_and_selected_rank(monkeypatch, tmp_path):
    import importlib, json
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[
        ev_planner.PriceForecast('2026-09-17T13:00:00', 30, 4, 'peak'),
        ev_planner.PriceForecast('2026-09-17T14:00:00', 10, 4, 'offpeak')])
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[])
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        await planner.plan_charging(vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=80,
            target_time=datetime(2026, 9, 17, 16, tzinfo=timezone.utc),
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            charger_power_kw=4, priority=ev_planner.ChargingPriority.SOLAR_PREFERRED,
            max_grid_price_cents=20)
        await writer.close()
    asyncio.run(run())
    event = next(json.loads(row) for row in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()
                 if json.loads(row)['event'] == 'smart_schedule_plan')
    assert event['candidate_decisions'][0]['grid_reason'] == 'price_cap'
    assert event['candidate_decisions'][1]['grid_selected'] is True
    assert event['candidate_decisions'][1]['grid_rank'] == 1


@pytest.mark.parametrize('free', [False, True])
def test_time_critical_records_actual_backward_candidate_selection(monkeypatch, tmp_path, free):
    import importlib, json
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[
        ev_planner.PriceForecast('2026-09-17T13:00:00', 0 if free else 10, 4, 'offpeak'),
        ev_planner.PriceForecast('2026-09-17T14:00:00', 30, 4, 'peak')])
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[])
    async def run():
        kwargs = dict(vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55,
            target_time=datetime(2026, 9, 17, 16, tzinfo=timezone.utc),
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            charger_power_kw=4, priority=ev_planner.ChargingPriority.TIME_CRITICAL)
        without = await planner.plan_charging(**kwargs)
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        with_log = await planner.plan_charging(**kwargs)
        await writer.close()
        return without, with_log
    without, with_log = asyncio.run(run())
    assert without.to_dict() == with_log.to_dict()
    event = next(json.loads(row) for row in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()
                 if json.loads(row)['event'] == 'smart_schedule_plan')
    assert event['candidate_capture'] == 'complete'
    if free:
        assert event['candidate_decisions'][0]['grid_selected'] is True
        assert event['candidate_decisions'][0]['grid_rank'] == 1
        assert with_log.windows[0].reason == 'target_deadline_free_grid'
    else:
        assert event['candidate_decisions'][0]['grid_reason'] == 'not_considered'
        assert event['candidate_decisions'][1]['grid_selected'] is True
        assert event['candidate_decisions'][1]['grid_rank'] == 1


def test_smart_plan_target_already_met_records_without_forecasts(tmp_path):
    import importlib, json
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = await planner.plan_charging(
            vehicle_id='shared_ev_profile_a', current_soc=80, target_soc=50, target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
            priority=ev_planner.ChargingPriority.COST_OPTIMIZED)
        await writer.close()
        return result
    assert asyncio.run(run()).energy_needed_kwh == 0
    rows = [json.loads(row) for row in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    assert any(row['event'] == 'smart_schedule_plan' and row['plan_state'] == 'target_met' for row in rows)


def test_smart_plan_forecast_failure_is_recorded_without_masking_exception(monkeypatch, tmp_path):
    import importlib, json
    hass, entry = _FakeHass(), _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.surplus_forecaster.forecast_surplus = AsyncMock(side_effect=RuntimeError('private error detail'))
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        with pytest.raises(RuntimeError, match='private error detail'):
            await planner.plan_charging(
                vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55, target_time=None,
                resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
                priority=ev_planner.ChargingPriority.COST_OPTIMIZED)
        await writer.close()
    asyncio.run(run())
    raw = next(tmp_path.glob('ev-*.jsonl')).read_text()
    event = next(json.loads(row) for row in raw.splitlines() if json.loads(row)['event'] == 'smart_schedule_plan')
    assert event['plan_state'] == 'forecast_error'
    assert 'private error detail' not in raw


def test_price_forecaster_records_actual_selected_source(monkeypatch):
    adelaide = ZoneInfo('Australia/Adelaide')
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(adelaide), raising=False)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.data = {'amber_api_token': 'token'}
    hass.data['power_sync']['entry-1']['amber_coordinator'] = SimpleNamespace(data={'forecast': [
        dict(nemTime='2026-07-03T02:00:00+09:30', duration=60, perKwh=10)]})
    async def run():
        result = await ev_planner.PriceForecaster(hass, entry).get_price_forecast(3)
        return result, ev_planner._smart_price_forecast_source.get()
    result, source = asyncio.run(run())
    assert result
    assert source == 'amber_weighted'


def test_amber_weighted_forecast_drives_cost_optimized_plan(monkeypatch):
    adelaide = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 7, 3, 0, tzinfo=adelaide))
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(adelaide), raising=False)
    rows = [dict(nemTime="2026-07-03T01:30:00+09:30", duration=30, perKwh=0),
            dict(nemTime="2026-07-03T02:00:00+09:30", duration=30, perKwh=60),
            dict(nemTime="2026-07-03T03:00:00+09:30", duration=60, perKwh=10)]
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    entry = _FakeConfigEntry()
    entry.data = {"amber_api_token": "token"}
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[])
    plan = asyncio.run(planner.plan_charging(
        vehicle_id=VIN, current_soc=50, target_soc=55, target_time=None,
        resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=40),
        charger_power_kw=2.3, priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=25.0,
    ))
    assert plan.windows
    assert all(window.start_time.startswith("2026-07-03T02:") for window in plan.windows)
    assert all(window.price_cents_kwh == 10 for window in plan.windows)


@pytest.mark.parametrize('raw_cheap_export, expected_earnings', [(-2.5, 2.5), (2.5, -2.5)])
def test_amber_weighted_earnings_rank_the_actual_smart_solar_preview(monkeypatch, raw_cheap_export, expected_earnings):
    adelaide = ZoneInfo('Australia/Adelaide')
    now = datetime(2026, 11, 25, 13, tzinfo=adelaide)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(adelaide), raising=False)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.data = {'amber_api_token': 'test-token'}
    rows = []
    for start, raw in ((now + timedelta(hours=1), raw_cheap_export), (now + timedelta(hours=2), -9.5)):
        end = (start + timedelta(hours=1)).isoformat()
        rows.extend([
            {'startTime': start.isoformat(), 'endTime': end, 'perKwh': 30},
            {'startTime': start.isoformat(), 'endTime': end, 'channelType': 'feedIn', 'perKwh': raw},
        ])
    data = hass.data['power_sync']['entry-1']
    data['amber_coordinator'] = SimpleNamespace(data={'forecast': rows})
    data['automation_store']._data['solar_surplus_config'] = {'max_export_price_cents': 15}
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[
        ev_planner.SurplusForecast('2026-11-25T14:00:00', 4, 1, 3, .9),
        ev_planner.SurplusForecast('2026-11-25T15:00:00', 4, 1, 3, .9),
    ])
    plan = asyncio.run(planner.plan_charging(
        vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=55,
        target_time=now + timedelta(hours=4),
        resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=20),
        charger_power_kw=2.3, priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
        max_grid_price_cents=25,
    ))
    assert plan.can_meet_target and plan.estimated_solar_kwh == pytest.approx(plan.energy_needed_kwh)
    assert [(w.start_time, w.source, w.price_cents_kwh) for w in plan.windows] == [
        ('2026-11-25T14:00:00', 'solar_surplus', expected_earnings),
    ]


@pytest.mark.parametrize('parallel, expected', [(True, 1.5), (False, 3.5)])
def test_smart_solar_preview_uses_saved_household_and_parallel_reserves(monkeypatch, parallel, expected):
    adelaide = ZoneInfo('Australia/Adelaide')
    now = datetime(2026, 11, 25, 13, tzinfo=adelaide)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    hass.data['power_sync']['entry-1']['automation_store']._data['solar_surplus_config'] = {
        'household_buffer_kw': .5, 'allow_parallel_charging': parallel,
        'max_battery_charge_rate_kw': 2,
    }
    planner = ev_planner.ChargingPlanner(hass, entry)
    forecaster = planner.surplus_forecaster
    forecaster.solar_forecaster.get_solar_forecast = AsyncMock(return_value=[
        {'pv_estimate_kw': 0, 'confidence': .9}, {'pv_estimate_kw': 5, 'confidence': .9},
    ])
    forecaster.load_estimator.update_from_history = AsyncMock()
    forecaster.load_estimator.estimate_load_at_hour = lambda _: (1, .9)
    planner.price_forecaster.get_price_forecast = AsyncMock(return_value=[
        ev_planner.PriceForecast('2026-11-25T14:00:00', 40, 4, 'peak'),
    ])
    plan = asyncio.run(planner.plan_charging(
        vehicle_id='shared_ev_profile_a', current_soc=50, target_soc=70,
        target_time=now + timedelta(hours=2),
        resolved_capacity=ev_capacity.resolve_ev_battery_capacity(manual_capacity_kwh=20),
        charger_power_kw=6, priority=ev_planner.ChargingPriority.SOLAR_ONLY,
    ))
    assert plan.estimated_solar_kwh == pytest.approx(expected)
    assert plan.estimated_grid_kwh == 0 and not plan.can_meet_target


def test_amber_forecast_utc_start_times_normalize_to_ha_local(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 7, 3, 19, 20, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={
            "forecast": [
                {
                    "startTime": "2026-07-03T10:00:00Z",
                    "channelType": "general",
                    "perKwh": 18.0,
                },
                {
                    "startTime": "2026-07-03T10:00:00Z",
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            ]
        }
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecaster = ev_planner.PriceForecaster(hass, config_entry)

    forecast = asyncio.run(forecaster._get_amber_forecast(1))

    assert forecast is not None
    assert forecast[0].hour == "2026-07-03T20:00:00"
    assert forecast[0].import_cents == 18.0
    assert forecast[0].export_cents == 5.0


def test_amber_forecast_drops_past_hours_before_horizon_limit(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(
            2026, 7, 16, 18, 10, tzinfo=brisbane_tz
        ),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    forecast_rows = []
    for hour, price in (
        ("2026-07-15T22:00:00Z", 12.0),
        ("2026-07-15T23:00:00Z", 13.0),
        ("2026-07-16T08:00:00Z", 37.0),
        ("2026-07-16T09:00:00Z", 20.0),
        ("2026-07-16T10:00:00Z", 8.0),
    ):
        forecast_rows.extend(
            (
                {
                    "startTime": hour,
                    "channelType": "general",
                    "perKwh": price,
                },
                {
                    "startTime": hour,
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            )
        )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={"forecast": forecast_rows}
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecast = asyncio.run(
        ev_planner.PriceForecaster(hass, config_entry)._get_amber_forecast(2)
    )

    assert forecast is not None
    assert [row.hour for row in forecast] == [
        "2026-07-16T18:00:00",
        "2026-07-16T19:00:00",
    ]
    assert [row.import_cents for row in forecast] == [37.0, 20.0]


def test_solar_preferred_excludes_past_and_post_deadline_windows(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 16, 18, 10, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=hour,
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
        for hour in (
            "2026-07-16T12:00:00",
            "2026-07-17T11:00:00",
            "2026-07-17T16:00:00",
        )
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour=hour,
            import_cents=price,
            export_cents=5.0,
            period="shoulder",
        )
        for hour, price in (
            ("2026-07-16T12:00:00", 1.0),
            ("2026-07-17T11:00:00", 20.0),
            ("2026-07-17T13:00:00", 10.0),
            ("2026-07-17T15:00:00", -5.0),
        )
    ]

    plan = asyncio.run(
        planner._plan_solar_preferred(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 17, 15, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=8.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        "2026-07-17T11:00:00",
        "2026-07-17T13:00:00",
    ]
    assert plan.estimated_solar_kwh == pytest.approx(3.0)
    assert plan.estimated_grid_kwh == pytest.approx(5.0)
    assert plan.can_meet_target is True


def test_cost_optimized_matches_solar_to_price_by_local_hour(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:10:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        ),
        ev_planner.SurplusForecast(
            hour="2026-07-16T18:10:00",
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        ),
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=3.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].start_time == "2026-07-16T19:00:00"
    assert plan.windows[0].source == "solar_surplus"
    assert plan.estimated_solar_kwh == pytest.approx(3.0)


@pytest.mark.parametrize("tariff,expected", [(0.066, True), (0.0661, False)])
def test_ev_charging_price_cap_includes_equal_retail_tariff(monkeypatch, tariff, expected):
    now = datetime(2026, 7, 16, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(timezone.utc), raising=False)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    scheduled = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(scheduled, "_get_settings", lambda: {
        "enabled": True, "start_time": "17:00", "end_time": "20:00", "max_price_cents": 6.6,
    })
    cents = tariff * 100.0

    async def exercise():
        plan = await planner._plan_cost_optimized(
            vehicle_id=VIN, current_soc=60, target_soc=70,
            target_time=now + timedelta(hours=1), energy_needed_kwh=3, charger_power_kw=7.36,
            surplus_forecast=[], max_grid_price_cents=6.6,
            price_forecast=[ev_planner.PriceForecast(
                hour="2026-07-16T18:00:00", import_cents=cents, export_cents=0, period="offpeak",
            )],
        )
        assert bool(plan.windows) is expected
        if expected:
            assert plan.estimated_grid_kwh == pytest.approx(3.0)
        assert (await scheduled.get_charging_decision(cents))[0] is expected

    asyncio.run(exercise())


def test_cost_optimized_solar_respects_battery_and_ev_reservations(monkeypatch):
    local_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime(2026, 7, 16, 18, tzinfo=local_tz))
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(local_tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    hour = '2026-07-16T18:00:00'
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=60, target_soc=70,
        target_time=datetime(2026, 7, 16, 19, tzinfo=local_tz),
        energy_needed_kwh=5, charger_power_kw=7.36,
        surplus_forecast=[ev_planner.SurplusForecast(hour=hour, solar_kw=5, load_kw=0,
                                                    surplus_kw=5, confidence=.8)],
        price_forecast=[ev_planner.PriceForecast(hour=hour, import_cents=40,
                                                export_cents=0, period='peak')],
        battery_power_schedule={hour: 2}, reserved_ev_power_schedule={hour: 1},
        max_grid_price_cents=10, minimum_charging_power_kw=1.4,
    ))
    assert len(plan.windows) == 1
    assert plan.windows[0].source == 'solar_surplus'
    assert plan.windows[0].estimated_power_kw == pytest.approx(2)
    assert plan.estimated_solar_kwh == pytest.approx(2)


@pytest.mark.parametrize('demand_blocked', [False, True])
def test_time_critical_reserved_solar_uses_only_permitted_grid(monkeypatch, demand_blocked):
    local_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime(2026, 7, 16, 18, tzinfo=local_tz))
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(local_tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(planner, '_is_grid_charging_blocked_at', lambda _: demand_blocked)
    hour = '2026-07-16T18:00:00'
    plan = asyncio.run(planner._plan_time_critical(
        vehicle_id=VIN, current_soc=60, target_soc=70,
        target_time=datetime(2026, 7, 16, 19, tzinfo=local_tz),
        energy_needed_kwh=5, charger_power_kw=7.36,
        surplus_forecast=[ev_planner.SurplusForecast(hour=hour, solar_kw=2, load_kw=0,
                                                    surplus_kw=2, confidence=.8)],
        price_forecast=[ev_planner.PriceForecast(hour=hour, import_cents=40,
                                                export_cents=0, period='peak')],
        reserved_ev_power_schedule={hour: 2}, minimum_charging_power_kw=1.4,
    ))
    if demand_blocked:
        assert plan.windows == []
    else:
        assert len(plan.windows) == 1
        assert plan.windows[0].source == 'grid_peak'
        assert plan.windows[0].estimated_power_kw <= 7.36


@pytest.mark.parametrize('strategy', ['solar_preferred', 'cost_optimized', 'time_critical'])
def test_hourly_amber_plan_respects_mid_hour_demand_boundaries(monkeypatch, strategy):
    local_tz = timezone(timedelta(hours=10))
    start = datetime(2026, 7, 16, 18, tzinfo=local_tz)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: start)
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(local_tz), raising=False)
    hass = _FakeHass()
    demand = SimpleNamespace(enabled=True, start_time='18:15', end_time='18:45',
        _is_in_peak_period=lambda value: value.hour == 18 and 15 <= value.minute < 45)
    hass.data['power_sync']['entry-1']['demand_charge_coordinator'] = demand
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry(), grid_capacity_kw=6)
    plan = asyncio.run(getattr(planner, '_plan_' + strategy)(
        vehicle_id=VIN, current_soc=20, target_soc=90,
        target_time=start + timedelta(hours=1), energy_needed_kwh=6,
        charger_power_kw=6, surplus_forecast=[],
        price_forecast=[ev_planner.PriceForecast(start.replace(tzinfo=None).isoformat(), 10, 0, 'offpeak')],
    ))
    assert [(datetime.fromisoformat(w.start_time).minute, datetime.fromisoformat(w.end_time).minute)
            for w in plan.windows] == [(0, 15), (45, 0)]
    assert plan.estimated_grid_kwh == pytest.approx(3)
    assert not plan.can_meet_target


def test_demand_segments_respect_midnight_day_filter_and_override():
    hass = _FakeHass()
    demand = SimpleNamespace(enabled=True, start_time='23:30', end_time='01:15',
        _is_in_peak_period=lambda value: value.weekday() == 3 and (value.hour >= 23 and value.minute >= 30))
    hass.data['power_sync']['entry-1']['demand_charge_coordinator'] = demand
    entry = _FakeConfigEntry()
    planner = ev_planner.ChargingPlanner(hass, entry)
    start = datetime(2026, 7, 16, 23, 0)
    end = datetime(2026, 7, 17, 1, 30)
    segments = planner._demand_window_segments(start, end)
    assert [(a.strftime('%H:%M'), b.strftime('%H:%M'), blocked) for a, b, blocked in segments] == [
        ('23:00', '23:30', False), ('23:30', '00:00', True),
        ('00:00', '01:15', False), ('01:15', '01:30', False),
    ]
    from power_sync.const import CONF_DEMAND_ALLOW_GRID_CHARGING
    entry.options[CONF_DEMAND_ALLOW_GRID_CHARGING] = True
    assert planner._demand_window_segments(start, end) == [(start, end, False)]


def test_solar_preferred_does_not_label_grid_headroom_as_solar(monkeypatch):
    local_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime(2026, 7, 16, 18, tzinfo=local_tz))
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda value: value.astimezone(local_tz), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=10)
    hour = '2026-07-16T18:00:00'
    plan = asyncio.run(planner._plan_solar_preferred(
        vehicle_id=VIN, current_soc=60, target_soc=70,
        target_time=datetime(2026, 7, 16, 19, tzinfo=local_tz), energy_needed_kwh=5,
        charger_power_kw=7.36,
        surplus_forecast=[ev_planner.SurplusForecast(hour=hour, solar_kw=2, load_kw=0,
                                                    surplus_kw=2, confidence=.8)],
        price_forecast=[ev_planner.PriceForecast(hour=hour, import_cents=40,
                                                export_cents=0, period='peak')],
        max_grid_price_cents=10, minimum_charging_power_kw=1.4,
    ))
    assert plan.estimated_solar_kwh == pytest.approx(2)
    assert plan.estimated_grid_kwh == 0
    assert plan.windows[0].estimated_power_kw == pytest.approx(2)


def test_cost_optimized_values_solar_at_foregone_export_price(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 9, 0, tzinfo=brisbane_tz),
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-08-18T09:00:00",
            import_cents=31.0,
            export_cents=20.0,
            period="peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-08-18T10:00:00",
            import_cents=10.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-08-18T09:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 8, 18, 12, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=3.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_offpeak"
    assert plan.windows[0].price_cents_kwh == 10.0


def test_cost_optimized_prefers_guaranteed_near_zero_grid_over_solar(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 10, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-31T10:00:00",
            import_cents=0.001,
            export_cents=0.0,
            period="super_off_peak",
        )
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-31T10:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=74,
            target_soc=80,
            target_time=datetime(2026, 8, 1, 5, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=5.2,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_super_off_peak"
    assert plan.windows[0].price_cents_kwh == pytest.approx(0.001)
    assert plan.estimated_grid_kwh == pytest.approx(5.2)
    assert plan.estimated_solar_kwh == 0


def test_no_departure_solar_preferred_uses_free_grid_after_battery_allocation(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 13, 7, 0, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    battery_actions = [
        {
            "timestamp": "2026-08-13T10:00:00+10:00",
            "action": "charge",
            "power_w": 6500,
        },
        {
            "timestamp": "2026-08-13T11:00:00+10:00",
            "action": "charge",
            "power_w": 4000,
        },
    ]
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(
            current_schedule=SimpleNamespace(
                to_executor_schedule=lambda: battery_actions,
            ),
            _config=SimpleNamespace(max_grid_import_w=7400),
        )
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())

    class _SurplusForecaster:
        async def forecast_surplus(self, _hours):
            return [
                ev_planner.SurplusForecast(
                    hour="2026-08-13T08:00:00",
                    solar_kw=4.0,
                    load_kw=1.0,
                    surplus_kw=3.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T10:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T11:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
                ev_planner.SurplusForecast(
                    hour="2026-08-13T12:00:00",
                    solar_kw=0.0,
                    load_kw=1.0,
                    surplus_kw=0.0,
                    confidence=0.7,
                ),
            ]

    class _PriceForecaster:
        async def get_price_forecast(self, _hours):
            return [
                ev_planner.PriceForecast(
                    hour="2026-08-13T08:00:00",
                    import_cents=30.0,
                    export_cents=0.0,
                    period="shoulder",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T10:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T11:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
                ev_planner.PriceForecast(
                    hour="2026-08-13T12:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                ),
            ]

    planner.surplus_forecaster = _SurplusForecaster()
    planner.price_forecaster = _PriceForecaster()
    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=76,
            target_soc=80,
            target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(
                manual_capacity_kwh=86,
            ),
            charger_power_kw=2.3,
            priority=ev_planner.ChargingPriority.SOLAR_PREFERRED,
        )
    )

    assert plan.energy_needed_kwh == pytest.approx(3.44 / 0.9)
    assert [window.start_time for window in plan.windows] == [
        "2026-08-13T11:00:00",
        "2026-08-13T12:00:00",
    ]
    assert all(window.source == "grid_super_off_peak" for window in plan.windows)
    assert all(window.reason == "cost_optimized" for window in plan.windows)
    assert plan.estimated_grid_kwh == pytest.approx(plan.energy_needed_kwh)
    assert plan.estimated_solar_kwh == 0


def test_cost_optimized_respects_max_grid_price_and_waits_for_free_window(
    monkeypatch,
):
    """Reported W3 case: an execution-only cap must not leak into the plan."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 20, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "single",
        "max_grid_import_amps": 67,
        "default_voltage": 240,
    }
    battery_actions = [
        {
            "timestamp": f"2026-08-19T{hour:02d}:00:00+10:00",
            "action": "charge",
            "power_w": 14700,
        }
        for hour in range(10, 14)
    ]
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(
            current_schedule=SimpleNamespace(
                to_executor_schedule=lambda: battery_actions,
            ),
            _config=SimpleNamespace(max_grid_import_w=16000),
        )
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    planner.surplus_forecaster.forecast_surplus = AsyncMock(
        return_value=[
            ev_planner.SurplusForecast(
                hour=hour,
                solar_kw=0.0,
                load_kw=1.0,
                surplus_kw=0.0,
                confidence=0.8,
            )
            for hour in (
                "2026-08-18T16:00:00",
                "2026-08-19T10:00:00",
                "2026-08-19T11:00:00",
                "2026-08-19T12:00:00",
                "2026-08-19T13:00:00",
            )
        ]
    )
    planner.price_forecaster.get_price_forecast = AsyncMock(
        return_value=[
            ev_planner.PriceForecast(
                hour="2026-08-18T16:00:00",
                import_cents=31.0,
                export_cents=5.0,
                period="peak",
            ),
            *[
                ev_planner.PriceForecast(
                    hour=f"2026-08-19T{hour:02d}:00:00",
                    import_cents=0.0,
                    export_cents=0.0,
                    period="super_off_peak",
                )
                for hour in range(10, 14)
            ],
        ]
    )

    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=80,
            target_time=None,
            resolved_capacity=ev_capacity.resolve_ev_battery_capacity(
                manual_capacity_kwh=86,
            ),
            charger_power_kw=2.3,
            priority=ev_planner.ChargingPriority.COST_OPTIMIZED,
            max_grid_price_cents=25.0,
            minimum_charging_power_kw=1.15,
            charging_power_step_kw=0.23,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        f"2026-08-19T{hour:02d}:00:00" for hour in range(10, 14)
    ]
    assert all(window.price_cents_kwh == 0 for window in plan.windows)
    assert all(
        window.estimated_power_kw == pytest.approx(1.38)
        for window in plan.windows
    )
    assert plan.estimated_grid_kwh == pytest.approx(5.52)
    assert plan.estimated_cost_cents == 0
    assert plan.can_meet_target is False
    assert "5.5kWh" in plan.warning
    assert "11.5kWh" in plan.warning
    assert plan.priority == "cost_optimized"
    assert plan.max_grid_price_cents == 25.0

    should_charge, _reason, _source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=31.0,
            battery_soc=98.0,
        )
    )
    assert should_charge is False


def test_available_ev_power_uses_vehicle_minimum_and_other_ev_reservations():
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "single",
        "max_grid_import_amps": 67,
        "default_voltage": 240,
    }
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-08-19T11:00:00"

    assert planner._get_available_ev_power(
        hour,
        2.3,
        {hour: 14.7},
        minimum_charging_power_kw=1.15,
        charging_power_step_kw=0.23,
    ) == pytest.approx(1.38)
    assert planner._get_available_ev_power(
        hour,
        2.3,
        {hour: 14.7},
        reserved_ev_power_schedule={hour: 1.15},
        minimum_charging_power_kw=1.15,
        charging_power_step_kw=0.23,
    ) == 0


@pytest.mark.parametrize("departure_minute,bound_minute", [(15, 0), (58, 58)])
def test_cheapest_smart_uses_short_remaining_tariff_or_departure_window(
    monkeypatch, departure_minute, bound_minute,
):
    now = datetime(2026, 1, 15, 7, 55, tzinfo=timezone.utc)
    departure = now.replace(hour=8 if departure_minute == 15 else 7, minute=departure_minute)
    bound = now.replace(hour=8 if bound_minute == 0 else 7, minute=bound_minute)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda dt: dt, raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=45, target_soc=50, target_time=departure,
        energy_needed_kwh=1.0, charger_power_kw=2.3, surplus_forecast=[],
        price_forecast=[ev_planner.PriceForecast("2026-01-15T07:00:00+00:00", 31.0, 0.0, "offpeak")],
        max_grid_price_cents=35.0,
    ))
    [window] = plan.windows
    assert datetime.fromisoformat(window.start_time).replace(tzinfo=timezone.utc) == now
    assert datetime.fromisoformat(window.end_time).replace(tzinfo=timezone.utc) == bound
    assert window.estimated_energy_kwh == pytest.approx(2.3 * (bound - now).total_seconds() / 3600)


def test_cost_optimized_trims_partial_window_to_declared_energy(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=0.7,
            charger_power_kw=2.3,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-08-18T16:00:00",
                    import_cents=10.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
            max_grid_price_cents=25.0,
        )
    )

    assert len(plan.windows) == 1
    window = plan.windows[0]
    duration_hours = (
        datetime.fromisoformat(window.end_time)
        - datetime.fromisoformat(window.start_time)
    ).total_seconds() / 3600
    assert window.estimated_power_kw * duration_hours == pytest.approx(
        window.estimated_energy_kwh
    )
    assert window.estimated_energy_kwh == pytest.approx(0.7)


def test_cheapest_uses_home_site_limit_during_concurrent_free_battery_charge(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 13, 12, 36, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "home_power_settings"
    ] = {
        "phase_type": "three",
        "max_grid_import_amps": 35,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
        SimpleNamespace(_config=SimpleNamespace(max_grid_import_w=7400))
    )
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-08-13T12:00:00"

    default_planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    assert default_planner._get_available_ev_power(
        hour,
        11.04,
        {hour: 15.0},
        solar_surplus_kw=5.5,
    ) == 0

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=56,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=4.0,
            charger_power_kw=11.04,
            surplus_forecast=[
                ev_planner.SurplusForecast(
                    hour=hour,
                    solar_kw=10.9,
                    load_kw=5.4,
                    surplus_kw=5.5,
                    confidence=0.8,
                )
            ],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour=hour,
                    import_cents=0.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
            battery_power_schedule={hour: 15.0},
        )
    )

    assert planner._get_grid_capacity_kw() == pytest.approx(25.2)
    assert planner._get_available_ev_power(
        hour,
        11.04,
        {hour: 15.0},
        solar_surplus_kw=5.5,
    ) == pytest.approx(11.04)
    assert len(plan.windows) == 1
    assert plan.windows[0].source == "grid_offpeak"
    assert plan.estimated_grid_kwh == pytest.approx(4.0)
    assert plan.estimated_solar_kwh == 0


@pytest.mark.parametrize("enabled,margin,expected_kw", [
    (False, 4, 8.8), (True, 4, 6.04), (True, None, 7.42), (True, 20, 0.0),
])
def test_smart_planning_respects_phase_margin_during_battery_overlap(enabled, margin, expected_kw):
    hass = _FakeHass()
    home = {
        "phase_type": "three", "max_grid_import_amps": 20, "default_voltage": 230,
        "phase_load_management_enabled": enabled,
    }
    if margin is not None:
        home["phase_current_safety_margin_amps"] = margin
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["home_power_settings"] = home
    planner = ev_planner.ChargingPlanner(hass, _FakeConfigEntry())
    hour = "2026-11-30T02:00:00"
    assert planner._get_available_ev_power(hour, 11.04, {hour: 5.0}) == pytest.approx(expected_kw)
    assert planner._get_available_ev_power(
        hour, 11.04, {}, solar_surplus_kw=4.0, allow_grid_import=False,
    ) == pytest.approx(4.0)


def test_time_critical_uses_feasible_free_grid_before_paid_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 10, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-31T10:00:00",
            import_cents=0.0,
            export_cents=0.0,
            period="super_off_peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-08-01T04:00:00",
            import_cents=51.0,
            export_cents=10.0,
            period="peak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-31T10:00:00",
            solar_kw=4.0,
            load_kw=1.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=74,
            target_soc=80,
            target_time=datetime(2026, 8, 1, 5, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=5.2,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 1
    assert plan.windows[0].start_time == "2026-07-31T10:00:00"
    assert plan.windows[0].source == "grid_super_off_peak"
    assert plan.windows[0].reason == "target_deadline_free_grid"
    assert plan.estimated_cost_cents == 0


def test_tariff_forecast_reads_nested_tesla_tou_periods(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 31, 12, 20, tzinfo=brisbane_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["tariff_schedule"] = {
        "buy_rates": {
            "ON_PEAK": 0.51,
            "PARTIAL_PEAK": 0.31,
            "SUPER_OFF_PEAK": 0,
        },
        "sell_rates": {"ALL": 0},
        "tou_periods": {
            "ON_PEAK": {
                "periods": [
                    {"fromHour": 18, "toHour": 21, "toDayOfWeek": 6}
                ]
            },
            "PARTIAL_PEAK": {
                "periods": [
                    {"toHour": 10, "toDayOfWeek": 6},
                    {"fromHour": 14, "toHour": 18, "toDayOfWeek": 6},
                    {"fromHour": 21, "toDayOfWeek": 6},
                ]
            },
            "SUPER_OFF_PEAK": {
                "periods": [
                    {"fromHour": 10, "toHour": 14, "toDayOfWeek": 6}
                ]
            },
        },
        "current_season": "Summer",
    }
    forecaster = ev_planner.PriceForecaster(hass, _FakeConfigEntry())

    forecast = asyncio.run(forecaster._get_tariff_forecast(hours=3))

    assert forecast is not None
    assert [item.import_cents for item in forecast] == [0, 0, 31]
    assert [item.period for item in forecast] == [
        "offpeak",
        "offpeak",
        "peak",
    ]
    assert [item.hour for item in forecast] == [
        "2026-07-31T12:00:00",
        "2026-07-31T13:00:00",
        "2026-07-31T14:00:00",
    ]


def test_time_critical_matches_grid_price_to_surplus_hour(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T18:10:00",
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        ),
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:10:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        ),
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    grid_windows = [window for window in plan.windows if window.source.startswith("grid")]
    assert len(grid_windows) == 1
    assert grid_windows[0].start_time == "2026-07-16T18:00:00"
    assert grid_windows[0].price_cents_kwh == pytest.approx(5.0)


def test_time_critical_keeps_priced_grid_hours_when_solar_horizon_is_short(
    monkeypatch,
):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 16, 18, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour="2026-07-16T19:00:00",
            solar_kw=3.0,
            load_kw=0.0,
            surplus_kw=3.0,
            confidence=0.8,
        )
    ]
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-16T18:00:00",
            import_cents=5.0,
            export_cents=0.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-16T19:00:00",
            import_cents=40.0,
            export_cents=0.0,
            period="peak",
        ),
    ]

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=datetime(2026, 7, 16, 21, 0, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in plan.windows] == [
        "2026-07-16T18:02:56.086957",
        "2026-07-16T19:00:00",
    ]
    assert plan.estimated_grid_kwh == pytest.approx(7.0)
    assert plan.estimated_solar_kwh == pytest.approx(3.0)
    assert plan.can_meet_target is True


def _live_time_critical_plan(monkeypatch):
    """Build the reported 75 kWh / 57% -> 80% deadline scenario."""
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 7, 24, 1, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner.surplus_forecaster.forecast_surplus = AsyncMock(return_value=[])
    planner.price_forecaster.get_price_forecast = AsyncMock(
        return_value=[
            ev_planner.PriceForecast(
                hour=f"2026-07-24T{hour:02d}:00:00",
                import_cents=50.0,
                export_cents=0.0,
                period="offpeak",
            )
            for hour in (2, 3, 4)
        ]
    )

    plan = asyncio.run(
        planner.plan_charging(
            vehicle_id=VIN,
            current_soc=57,
            target_soc=80,
            target_time=datetime(2026, 7, 24, 5, 0),
            resolved_capacity=ev_planner.resolve_ev_battery_capacity(
                manual_capacity_kwh=75
            ),
            charger_power_kw=7.36,
            priority=ev_planner.ChargingPriority.TIME_CRITICAL,
        )
    )
    return planner, plan, brisbane_tz


def test_time_critical_trims_partial_first_window_for_live_75kwh_case(
    monkeypatch,
):
    _planner, plan, _brisbane_tz = _live_time_critical_plan(monkeypatch)

    assert plan.energy_needed_kwh == pytest.approx(19.1666666667)
    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-07-24T02:23:45", "2026-07-24T03:00:00"),
        ("2026-07-24T03:00:00", "2026-07-24T04:00:00"),
        ("2026-07-24T04:00:00", "2026-07-24T05:00:00"),
    ]
    assert sum(window.estimated_energy_kwh for window in plan.windows) == (
        pytest.approx(plan.energy_needed_kwh)
    )
    for window in plan.windows:
        start = datetime.fromisoformat(window.start_time)
        end = datetime.fromisoformat(window.end_time)
        duration_hours = (end - start).total_seconds() / 3600
        assert window.estimated_energy_kwh == pytest.approx(
            window.estimated_power_kw * duration_hours
        )
    assert (
        plan.to_dict()["planned_windows"][0]["start_time"]
        == "2026-07-24T02:23:45"
    )


@pytest.mark.parametrize(
    ("current_time", "expected_should_charge"),
    (
        (datetime(2026, 7, 24, 1, 57), False),
        (datetime(2026, 7, 24, 2, 23, 44), False),
        (datetime(2026, 7, 24, 2, 23, 45), True),
        (datetime(2026, 7, 24, 2, 23, 46), True),
    ),
)
def test_time_critical_execution_uses_trimmed_window_boundary(
    monkeypatch,
    current_time,
    expected_should_charge,
):
    planner, plan, brisbane_tz = _live_time_critical_plan(monkeypatch)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: current_time.replace(tzinfo=brisbane_tz),
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
            is_time_critical=True,
        )
    )

    assert should_charge is expected_should_charge
    assert source == ("grid_offpeak" if expected_should_charge else "waiting")


@pytest.mark.parametrize(
    ("demand_blocked", "expected_should_charge"),
    ((False, True), (True, False)),
)
def test_time_critical_impossible_plan_only_charges_in_permitted_current_window(
    monkeypatch,
    demand_blocked,
    expected_should_charge,
):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 24, 4, 0, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(
        planner,
        "_is_grid_charging_blocked_at",
        lambda _when: demand_blocked,
    )
    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=20,
            target_soc=80,
            target_time=datetime(2026, 7, 24, 5, 0),
            energy_needed_kwh=20.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-07-24T04:00:00",
                    import_cents=50.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
        )
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
            is_time_critical=True,
        )
    )

    assert plan.can_meet_target is False
    assert should_charge is expected_should_charge
    assert source == ("grid_offpeak" if expected_should_charge else "waiting")


@pytest.mark.parametrize("as_dict", [False, True])
def test_full_home_battery_frees_grid_hours_for_generic_preview(monkeypatch, as_dict):
    now = datetime(2026, 7, 24, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(timezone.utc), raising=False)
    hass = _FakeHass()
    entry = _PriceLevelGenericEntry()
    rows = [{"timestamp": now + timedelta(hours=i), "action": "charge", "power_w": 12000,
             "battery_charge_w": 12000 if i == 0 else 0} for i in range(3)]
    if as_dict:
        planner = ev_planner.ChargingPlanner(hass, entry, battery_schedule_getter=lambda: rows)
    else:
        planner = ev_planner.ChargingPlanner(hass, entry)
        schedule = SimpleNamespace(actions=[SimpleNamespace(**row) for row in rows], to_executor_schedule=lambda: [
            {k: v for k, v in row.items() if k != "battery_charge_w"} for row in rows
        ])
        hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = SimpleNamespace(current_schedule=schedule)
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 12)
    battery = asyncio.run(planner._get_battery_power_schedule())
    plan = asyncio.run(planner._plan_cost_optimized(
        "generic_ev", 40, 70, now + timedelta(hours=3), 9.6, 4.8, [],
        [ev_planner.PriceForecast(row["timestamp"].isoformat(), 0, 0, "offpeak") for row in rows],
        battery_power_schedule=battery, max_grid_price_cents=0,
    ))
    assert plan.estimated_grid_kwh == pytest.approx(9.6)
    assert battery == {now.replace(tzinfo=None).isoformat(): 12}


@pytest.mark.parametrize("early_deadline", [False, True])
def test_preview_uses_free_grid_only_after_mid_hour_battery_fill(monkeypatch, early_deadline):
    local = timezone(timedelta(hours=9, minutes=30))
    now = datetime(2026, 7, 24, 13, tzinfo=local)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(local), raising=False)
    rows = [{"timestamp": now + timedelta(minutes=5 * i), "action": "charge", "power_w": 12_000,
             "battery_charge_w": 12_000 if i < 3 else 0} for i in range(13)]
    planner = ev_planner.ChargingPlanner(_FakeHass(), _PriceLevelGenericEntry(), battery_schedule_getter=lambda: rows)
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 12)
    battery = asyncio.run(planner._get_battery_power_schedule())
    deadline = now + timedelta(minutes=15 if early_deadline else 60)
    plan = asyncio.run(planner._plan_cost_optimized(
        "shared_ev_profile_a", 40, 70, deadline, 9.6, 4.8, [],
        [ev_planner.PriceForecast(now.isoformat(), 0, 0, "offpeak", (now + timedelta(hours=1)).isoformat())],
        battery_power_schedule=battery, max_grid_price_cents=0,
    ))
    if early_deadline:
        assert not plan.windows and plan.estimated_grid_kwh == 0
    else:
        assert plan.estimated_grid_kwh == pytest.approx(3.6)
        assert len(plan.windows) == 1
        assert ev_planner._forecast_instant(plan.windows[0].start_time) == now + timedelta(minutes=15)


def test_time_critical_deadline_does_not_apply_charging_efficiency_twice(monkeypatch):
    now = datetime(2026, 7, 24, 4, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = asyncio.run(planner._plan_time_critical(
        vehicle_id="generic_ev", current_soc=60, target_soc=70,
        target_time=now + timedelta(hours=1), energy_needed_kwh=7.0,
        charger_power_kw=7.36, surplus_forecast=[], price_forecast=[
            ev_planner.PriceForecast(now.isoformat(), 30, 0, "offpeak"),
        ],
    ))
    assert plan.can_meet_target
    assert plan.estimated_grid_kwh == pytest.approx(7.0)
    assert plan.warning is None


@pytest.mark.parametrize("backend,vehicle", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("enabled,preserve,stop_at_floor,soc,departure,cheap_hours,expected_battery,expected_grid,battery_start", [
    (False, False, True, 50, False, 5, 6.0, 0.0, 0),
    (False, False, True, 50, True, 5, 6.0, 0.0, 225),
    (False, True, True, 50, False, 5, 0.0, 0.0, None),
    (False, False, False, 50, True, 5, 6.0, 6.0, 90),
    (False, False, False, 75, True, 5, 12.0, 0.0, 150),
    (False, False, False, 50, True, 3, 6.0, 6.0, 0),
    (False, False, False, None, False, 5, 0.0, 0.0, None),
    (True, False, True, 50, True, 5, 0.0, 12.0, None),
])
def test_standalone_smart_no_grid_plans_only_permitted_sources(
    monkeypatch, backend, vehicle, enabled, preserve, stop_at_floor, soc, departure,
    cheap_hours, expected_battery, expected_grid, battery_start,
):
    now = datetime(2026, 7, 24, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "utcnow", lambda: now, raising=False)
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f"{backend}_charger_enabled": True, "sigenergy_charger_type": "evac"}
    data = hass.data["power_sync"][entry.entry_id]
    data["optimization_coordinator"] = SimpleNamespace(
        _enabled=enabled, _hardware_reserve_ratio=lambda: 0.35,
        _config=SimpleNamespace(battery_capacity_wh=40000, max_discharge_w=5000),
    )
    data["sigenergy_coordinator"] = SimpleNamespace(last_update_success=True, data={
        "last_update": now, "battery_level": soc, "solar_power": 0, "load_power": 0,
        "grid_power": 0, "battery_power": 0,
    })
    planner = ev_planner.ChargingPlanner(hass, entry)
    prices = [ev_planner.PriceForecast((now + timedelta(hours=i)).isoformat(),
                                     20 if i < cheap_hours else 35, 0, "offpeak")
              for i in range(5)]
    monkeypatch.setattr(planner.price_forecaster, "get_price_forecast", AsyncMock(return_value=prices))
    monkeypatch.setattr(planner.surplus_forecaster, "forecast_surplus", AsyncMock(return_value=[]))
    monkeypatch.setattr(planner, "_get_battery_power_schedule", AsyncMock(return_value={}))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=vehicle, charger_type=backend, target_soc=70, max_charge_amps=20,
        voltage=240, phases=1, min_charge_amps=6, battery_capacity_kwh=54,
        charger_fallback_battery_capacity_kwh=54,
        priority=ev_planner.ChargingPriority.COST_OPTIMIZED, limit_grid_import=True,
        consume_battery_level=30, stop_at_battery_floor=stop_at_floor, preserve_home_battery=preserve,
        departure_times={now.weekday(): "09:00"} if departure else {},
    )
    executor._settings[vehicle] = settings
    state = executor.get_state(vehicle)
    asyncio.run(executor._regenerate_plan(vehicle, settings, state, current_soc=50))
    plan = state.current_plan
    assert plan is not None
    battery = [w for w in plan.windows if w.source == "home_battery"]
    grid = [w for w in plan.windows if w.source.startswith("grid_")]
    assert sum(w.estimated_energy_kwh for w in battery) == pytest.approx(expected_battery)
    assert sum(w.estimated_energy_kwh for w in grid) == pytest.approx(expected_grid)
    assert len(plan.windows) == len(battery) + len(grid)
    assert plan.estimated_grid_kwh == pytest.approx(expected_grid)
    if battery and grid:
        assert ev_planner._forecast_instant(battery[-1].end_time) <= ev_planner._forecast_instant(grid[0].start_time)
    if battery:
        assert ev_planner._forecast_instant(battery[0].start_time) == now + timedelta(minutes=battery_start)
        if departure and not grid:
            assert ev_planner._forecast_instant(battery[-1].end_time) == now + timedelta(hours=5)
    if not enabled:
        data["optimization_coordinator"]._enabled = True
        assert executor.get_execution_plan(vehicle, state) is None
        monkeypatch.setattr(executor, "_get_vehicle_soc", AsyncMock(return_value=50))
        monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
        monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
        asyncio.run(executor.refresh_optimizer_forecast_plans())
        refreshed = executor.get_execution_plan(vehicle, state)
        assert refreshed is not None and refreshed is not plan
        assert {w.source for w in refreshed.windows} == {"grid_offpeak"}


def test_time_critical_keeps_final_minutes_before_deadline(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 5, 55, tzinfo=brisbane_tz)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())

    plan = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=70,
            target_soc=80,
            target_time=datetime(2026, 8, 18, 6, 0),
            energy_needed_kwh=8.67,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=[
                ev_planner.PriceForecast(
                    hour="2026-08-18T05:00:00",
                    import_cents=31.0,
                    export_cents=0.0,
                    period="offpeak",
                )
            ],
        )
    )

    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-08-18T05:55:00", "2026-08-18T06:00:00")
    ]
    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=31.0,
            battery_soc=70.0,
            is_time_critical=True,
        )
    )
    assert should_charge is True
    assert source == "grid_offpeak"


def test_forecast_hour_key_preserves_repeated_dst_hours():
    first = ev_planner._forecast_hour_key("2026-11-01T01:00:00-04:00")
    second = ev_planner._forecast_hour_key("2026-11-01T01:00:00-05:00")

    assert first == "2026-11-01T05:00:00+00:00"
    assert second == "2026-11-01T06:00:00+00:00"
    assert first != second


def test_amber_forecast_preserves_repeated_dst_hours(monkeypatch):
    new_york = ZoneInfo("America/New_York")
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 11, 1, 0, 0, tzinfo=new_york),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(new_york),
        raising=False,
    )
    rows = []
    for hour, price in (
        ("2026-11-01T01:00:00-04:00", 10.0),
        ("2026-11-01T01:00:00-05:00", 20.0),
    ):
        rows.extend(
            (
                {
                    "startTime": hour,
                    "channelType": "general",
                    "perKwh": price,
                },
                {
                    "startTime": hour,
                    "channelType": "feedIn",
                    "perKwh": 5.0,
                },
            )
        )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["amber_coordinator"] = SimpleNamespace(
        data={"forecast": rows}
    )
    config_entry = _FakeConfigEntry()
    config_entry.data = {"amber_api_token": "token"}

    forecast = asyncio.run(
        ev_planner.PriceForecaster(hass, config_entry)._get_amber_forecast(2)
    )

    assert forecast is not None
    assert [row.hour for row in forecast] == [
        "2026-11-01T01:00:00-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert [row.import_cents for row in forecast] == [10.0, 20.0]


def test_ev_planners_keep_repeated_dst_hours_distinct(monkeypatch):
    new_york = ZoneInfo("America/New_York")
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 11, 1, 0, 0, tzinfo=new_york),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(new_york),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=hour,
            import_cents=price,
            export_cents=0.0,
            period="offpeak",
        )
        for hour, price in (
            ("2026-11-01T01:00:00-04:00", 10.0),
            ("2026-11-01T01:00:00-05:00", 20.0),
        )
    ]
    target = datetime(2026, 11, 1, 3, 0, tzinfo=new_york)

    cheapest = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=target,
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=price_forecast,
        )
    )
    deadline = asyncio.run(
        planner._plan_time_critical(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=80,
            target_time=target,
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=[],
            price_forecast=price_forecast,
        )
    )

    assert [window.start_time for window in cheapest.windows] == [
        "2026-11-01T01:00:00-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert [window.start_time for window in deadline.windows] == [
        "2026-11-01T01:38:28.695652-04:00",
        "2026-11-01T01:00:00-05:00",
    ]
    assert cheapest.can_meet_target is True
    assert deadline.can_meet_target is True


@pytest.mark.parametrize(
    ("current_time", "expected_source"),
    (
        (datetime(2026, 11, 1, 1, 30, tzinfo=timezone(timedelta(hours=-4))), "first"),
        (datetime(2026, 11, 1, 1, 30, tzinfo=timezone(timedelta(hours=-5))), "second"),
    ),
)
def test_should_charge_now_activates_each_repeated_dst_window(
    monkeypatch,
    current_time,
    expected_source,
):
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: current_time)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=60,
        target_soc=80,
        target_time="2026-11-01T03:00:00-05:00",
        energy_needed_kwh=10.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-11-01T01:00:00-04:00",
                end_time="2026-11-01T01:00:00-05:00",
                source="first",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=10.0,
                reason="offpeak_rate",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-11-01T01:00:00-05:00",
                end_time="2026-11-01T02:00:00-05:00",
                source="second",
                estimated_power_kw=7.36,
                estimated_energy_kwh=2.64,
                price_cents_kwh=20.0,
                reason="offpeak_rate",
            ),
        ],
    )

    should_charge, _reason, source = asyncio.run(
        planner.should_charge_now(
            vehicle_id=VIN,
            plan=plan,
            current_surplus_kw=0.0,
            current_price_cents=50.0,
            battery_soc=80.0,
        )
    )

    assert should_charge is True
    assert source == expected_source


def test_cost_optimized_uses_ha_local_clock_for_window_filtering(monkeypatch):
    real_datetime = datetime
    brisbane_tz = timezone(timedelta(hours=10))

    class HostClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            wrong_host_now = real_datetime(2026, 7, 4, 8, 20)
            if tz is not None:
                return wrong_host_now.replace(tzinfo=timezone.utc).astimezone(tz)
            return wrong_host_now

        @classmethod
        def fromisoformat(cls, value):
            return real_datetime.fromisoformat(value)

    monkeypatch.setattr(ev_planner, "datetime", HostClockDatetime)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: real_datetime(2026, 7, 3, 19, 20, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-03T20:00:00",
            import_cents=12.0,
            export_cents=5.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-03T21:00:00",
            import_cents=14.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=price.hour,
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        )
        for price in price_forecast
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=50,
            target_soc=60,
            target_time=real_datetime(2026, 7, 4, 7, 30, tzinfo=brisbane_tz),
            energy_needed_kwh=8.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert plan.windows
    assert plan.estimated_grid_kwh > 0


def test_cost_optimized_converts_utc_forecast_rows_before_filtering(monkeypatch):
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda *args, **kwargs: datetime(2026, 7, 3, 21, 19, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )

    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour="2026-07-03T12:00:00+00:00",
            import_cents=16.0,
            export_cents=5.0,
            period="offpeak",
        ),
        ev_planner.PriceForecast(
            hour="2026-07-03T13:00:00+00:00",
            import_cents=12.0,
            export_cents=5.0,
            period="offpeak",
        ),
    ]
    surplus_forecast = [
        ev_planner.SurplusForecast(
            hour=price.hour,
            solar_kw=0.0,
            load_kw=0.0,
            surplus_kw=0.0,
            confidence=0.8,
        )
        for price in price_forecast
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=68,
            target_soc=90,
            target_time=datetime(2026, 7, 4, 7, 30, tzinfo=brisbane_tz),
            energy_needed_kwh=10.0,
            charger_power_kw=7.36,
            surplus_forecast=surplus_forecast,
            price_forecast=price_forecast,
        )
    )

    assert len(plan.windows) == 2
    assert plan.windows[0].start_time == "2026-07-03T22:00:00"
    assert plan.windows[1].start_time == "2026-07-03T23:00:00"
    assert plan.windows[1].price_cents_kwh == 12.0
    assert plan.estimated_grid_kwh > 0


class _FakeConfigEntry:
    entry_id = "entry-1"
    data = {}
    options = {}


class _FakeHass:
    def __init__(
        self,
        enabled: bool = True,
        price_settings: dict | None = None,
        states: dict[str, str] | None = None,
        entries: list | None = None,
    ) -> None:
        settings = {"enabled": enabled}
        if price_settings:
            settings.update(price_settings)

        self.data = {
            "power_sync": {
                "entry-1": {
                    "automation_store": SimpleNamespace(
                        _data={"price_level_charging": settings}
                    )
                }
            }
        }
        self.entity_registry = SimpleNamespace(entities={})
        self.device_registry = SimpleNamespace(devices={})
        self.states = _FakeStates(states)
        self.config_entries = SimpleNamespace(
            async_entries=lambda domain=None: entries or []
        )
        self.services = SimpleNamespace(async_call=AsyncMock())


class _FakeStates:
    def __init__(self, states: dict[str, str] | None = None) -> None:
        self._states = {
            entity_id: SimpleNamespace(entity_id=entity_id, state=state, attributes={})
            for entity_id, state in (states or {}).items()
        }

    def get(self, entity_id: str):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())

    def async_entity_ids(self, domain: str):
        prefix = f"{domain}."
        return [entity_id for entity_id in self._states if entity_id.startswith(prefix)]


def test_price_does_not_take_solar_when_live_arbitration_prefers_solar(monkeypatch):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    hass.data['power_sync']['entry-1']['automation_store']._data['solar_surplus_config'] = {'enabled': True}
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(True, 'recovery', 'price_level_recovery'))
    executor._start_charging = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(ev_planner, '_shared_live_opportunity_decision', AsyncMock(return_value=('solar_surplus', {})))
    asyncio.run(executor.evaluate_all_vehicles(20))
    executor._start_charging.assert_not_awaited()


def test_price_opportunity_waits_for_adoption_without_start_failure(monkeypatch):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a',
        'owner_mode': 'price_level_opportunity'})
    from power_sync.automations import actions
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: False)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, '_start_coordinated_charging', start)
    assert not asyncio.run(executor._start_charging('price_level_opportunity', 'cheap',
        vehicle_vin='shared_ev_profile_a', opportunity_generation='candidate'))
    start.assert_not_awaited()
    state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
    assert state.last_decision == 'waiting'
    assert 'optimizer' in state.last_decision_reason.lower()
    assert state.start_cooldown_until == 0


@pytest.mark.parametrize('backend, configured_min', [('generic', 6), ('sigenergy', 5), ('sigenergy', 8)])
def test_real_price_decision_publishes_fresh_shared_opportunity(monkeypatch, backend, configured_min):
    from unittest.mock import Mock
    now = datetime(2026, 11, 21, 12, tzinfo=timezone.utc)
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'}, price_settings={
        'recovery_soc': 40, 'recovery_price_cents': 30,
        'opportunity_price_cents': 10, 'home_battery_minimum': 20})
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    coordinator = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    hass.data['power_sync']['entry-1']['optimization_coordinator'] = coordinator
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_home_battery_soc = AsyncMock(return_value=60)
    executor._get_ev_soc = AsyncMock(return_value=50)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        'active_logical_vehicle_id': 'shared_ev_profile_a', 'charger_type': backend,
        'min_charge_amps': configured_min, 'max_charge_amps': 32, 'voltage': 230, 'phases': 1})
    should, _, mode = asyncio.run(executor.get_charging_decision(8))
    request = ev_planner._publish_price_only_shared_opportunity(executor, 'shared_ev_profile_a', should, mode, 8)
    assert request['mode'] == 'price_level_opportunity'
    assert request['power_kw'] == pytest.approx(7.36)
    assert request['min_power_kw'] == pytest.approx(max(6, configured_min) * .23)
    assert request['allow_grid'] is True
    assert request['allow_battery'] is False  # Even without the optional whole-house hold.
    coordinator._schedule_settings_reoptimization.assert_called_once()
    same = ev_planner._publish_price_only_shared_opportunity(executor, 'shared_ev_profile_a', should, mode, 8)
    assert same is request
    coordinator._schedule_settings_reoptimization.assert_called_once()
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    executor._start_charging = AsyncMock(return_value=False)
    asyncio.run(executor.evaluate_all_vehicles(8))
    assert executor._start_charging.await_count == 1
    assert executor._start_charging.await_args is not None
    assert executor._start_charging.await_args.kwargs == {
        'vehicle_vin': 'shared_ev_profile_a', 'opportunity_generation': request['generation']}
    executor._start_charging.reset_mock()
    hass.states.get('sensor.connected_vehicle').last_changed = None
    asyncio.run(executor.evaluate_all_vehicles(8))
    executor._start_charging.assert_not_awaited()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    should, _, mode = asyncio.run(executor.get_charging_decision(20))
    assert ev_planner._publish_price_only_shared_opportunity(executor, 'shared_ev_profile_a', should, mode, 20) is None
    assert '_shared_opportunity_request' not in hass.data['power_sync']['entry-1']
    assert coordinator._schedule_settings_reoptimization.call_count == 2


def test_price_level_native_home_battery_minimum_blocks_shared_generic_start(
    monkeypatch,
):
    """Native battery state remains a physical safety input for one loadpoint."""
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    hass = _FakeHass(
        price_settings={
            "recovery_soc": 40,
            "recovery_price_cents": 30,
            "opportunity_price_cents": 10,
            "home_battery_minimum": 20,
        }
    )
    hass.data["power_sync"]["entry-1"]["battery_energy_coordinator"] = (
        SimpleNamespace(data={"battery_level": 10})
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor._get_ev_soc = AsyncMock(return_value=50)

    assert asyncio.run(executor.get_charging_decision(5)) == (
        False,
        "Home battery 10% < 20% minimum",
        "",
    )


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('reading, floor, running, price, expected_start, expected_stop', [
    (None, 20, False, 5, False, False), (None, 0, False, 5, True, False),
    (50, 20, False, 5, True, False), (0, 20, True, 5, False, True),
    (None, 20, True, 5, False, False), (None, 20, True, 40, False, True),
])
def test_price_level_home_battery_floor_gates_starts_without_stopping_for_unknown(
    monkeypatch, backend, physical, reading, floor, running, price, expected_start, expected_stop, shared,
):
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    hass = _FakeHass(price_settings={'home_battery_minimum': floor, 'opportunity_price_cents': 10},
                     states={'sensor.selected': 'a'})
    vehicle_id = physical
    lease_fields = {}
    if shared:
        vehicle_id = 'shared_ev_profile_a'
        lease_fields['active_profile_id'] = vehicle_id
        entry.options.update({
            'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
            'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
            'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
        })
        selector = hass.states.get('sensor.selected')
        assert selector is not None
        selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=10)
    entry_data = hass.data['power_sync'][entry.entry_id]
    entry_data['battery_energy_coordinator'] = SimpleNamespace(data={'battery_level': reading})
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    actions = importlib.import_module('power_sync.automations.actions')
    lease = importlib.import_module('power_sync.automations.ev_ownership')
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_ev_soc = AsyncMock(return_value=50)
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    if running:
        mode = 'price_level_opportunity'
        state = executor._get_or_create_vehicle_state(vehicle_id)
        state.is_charging, state.charging_mode = True, mode
        params = {'charger_type': backend, 'sigenergy_charger_type': 'evac',
                  'owner_mode': mode, 'vehicle_id': physical}
        if shared:
            params.update(shared_loadpoint_binding=True, active_logical_vehicle_id=vehicle_id)
        runtime = {'active': True, 'charging_started': True, 'current_amps': 6,
                   'session_id': 'running-price', 'params': params, **lease_fields}
        monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
        lease.claim_ev_ownership(hass, entry, physical, owner_mode=mode, session_id='running-price', extra=lease_fields)
    else:
        monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {})
    results = asyncio.run(executor.evaluate_all_vehicles(price))
    assert executor._start_charging.await_count == int(expected_start)
    assert executor._stop_charging.await_count == int(expected_stop)
    if reading is None and floor and price == 5:
        assert results[vehicle_id][0] is False
        assert 'Home battery level' in results[vehicle_id][1]


def test_solar_only_plan_reserves_only_forecast_solar_budget(
    monkeypatch,
):
    """Solar-only must not represent spare site import headroom as solar demand."""
    brisbane_tz = timezone(timedelta(hours=10))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 10, 11, 9, 0, tzinfo=brisbane_tz),
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "as_local",
        lambda value: value.astimezone(brisbane_tz),
        raising=False,
    )
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    planner._grid_capacity_kw = 25.2
    planner._get_solar_surplus_config = AsyncMock(return_value={})
    hour = "2026-10-11T09:00:00"

    plan = asyncio.run(
        planner._plan_solar_only(
            vehicle_id="shared_ev_profile_a",
            current_soc=53,
            target_soc=85,
            target_time=datetime(2026, 10, 11, 13, 15, tzinfo=brisbane_tz),
            energy_needed_kwh=4.0,
            charger_power_kw=7.36,
            surplus_forecast=[
                ev_planner.SurplusForecast(
                    hour=hour,
                    solar_kw=2.7,
                    load_kw=0.7,
                    surplus_kw=2.0,
                    confidence=1.0,
                )
            ],
            battery_power_schedule={hour: 0.0},
            minimum_charging_power_kw=1.15,
            charging_power_step_kw=0.23,
        )
    )

    assert plan.windows[0].estimated_power_kw == pytest.approx(1.84)
    assert plan.estimated_solar_kwh == pytest.approx(1.84)
    assert plan.estimated_grid_kwh == 0
    assert plan.can_meet_target is False


def _set_external_policy(hass, *vehicle_ids: str, policy: str = "yield") -> None:
    store = hass.data["power_sync"]["entry-1"]["automation_store"]
    store._data["vehicle_charging_configs"] = [
        {"vehicle_id": vehicle_id, "external_control_policy": policy}
        for vehicle_id in vehicle_ids
    ]


@pytest.mark.parametrize(
    ("selector_state", "selected_profile"),
    (
        ("tank", "shared_ev_profile_a"),
        ("tesla", "shared_ev_profile_b"),
        ("unknown", None),
        ("unavailable", None),
    ),
)
def test_shared_schedule_keeps_only_the_selected_profile_plan(
    monkeypatch, selector_state, selected_profile
):
    """A selector handoff cannot leave a sibling Smart Schedule reservation."""
    hass = _FakeHass(states={"sensor.connected_vehicle": selector_state})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }
    now = datetime(2026, 10, 11, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    class _Planner:
        def _is_grid_charging_blocked_at(self, _when):
            return False

        async def should_charge_now(self, **_kwargs):
            return False, "not this window", "waiting"

    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=_Planner())
    executor._get_vehicle_soc = AsyncMock(return_value=50)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    plan = ev_planner.ChargingPlan(
        vehicle_id="shared",
        current_soc=50,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=8.0,
        windows=[],
    )
    for vehicle_id in ("shared_ev_profile_a", "shared_ev_profile_b"):
        state = executor.get_state(vehicle_id)
        state.current_plan = plan
        state.current_window = SimpleNamespace()
        state.last_plan_update = now.replace(tzinfo=None)
        executor._settings[vehicle_id] = ev_planner.AutoScheduleSettings(
            enabled=True, vehicle_id=vehicle_id, target_soc=80
        )

    asyncio.run(
        executor._evaluate_vehicle(
            "shared_ev_profile_a",
            executor._settings["shared_ev_profile_a"],
            {"battery_soc": 100, "solar_power": 0, "load_power": 1000, "grid_power": 0},
            current_price_cents=20,
        )
    )

    for vehicle_id, state in executor._state.items():
        if vehicle_id in ("shared_ev_profile_a", "shared_ev_profile_b"):
            if vehicle_id == selected_profile:
                assert state.current_plan is not None
            else:
                assert state.current_plan is None
                assert state.current_window is None


@pytest.mark.parametrize("backend,physical_id", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("selected_state,profile_id", [("tank", "shared_ev_profile_a"), ("future", "shared_ev_profile_b")])
@pytest.mark.parametrize("mode", ["scheduled", "price_level_opportunity"])
def test_coordinated_shared_start_and_stop_use_selected_logical_profile(
    monkeypatch, backend, physical_id, selected_state, profile_id, mode,
):
    hass = _FakeHass(states={"sensor.connected_vehicle": selected_state})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac" if backend == "sigenergy" else None,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    hass.data["power_sync"]["entry-1"]["automation_store"]._data = {
        "vehicle_charging_configs": [
            {"vehicle_id": physical_id, "charger_type": backend, "max_amps": 10},
            {"vehicle_id": "shared_ev_profile_a", "charger_type": backend, "max_amps": 16},
            {"vehicle_id": "shared_ev_profile_b", "charger_type": backend, "max_amps": 20},
        ],
    }
    actions = importlib.import_module("power_sync.automations.actions")
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    monkeypatch.setattr(ownership, "can_claim_ev_ownership", lambda *a, **k: (True, physical_id, None, ""))
    monkeypatch.setattr(ev_planner, "_can_stop_loadpoint_for_mode", lambda *a, **k: True)
    start = AsyncMock(return_value=True)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic", start)
    monkeypatch.setattr(actions, "_action_stop_ev_charging_dynamic", stop)
    requested = profile_id

    assert asyncio.run(ev_planner._start_coordinated_charging(
        hass, "power_sync", entry, owner_mode=mode, reason="test",
        vehicle_vin=requested,
    )) is True
    assert asyncio.run(ev_planner._stop_coordinated_charging(
        hass, "power_sync", entry, expected_owner_mode=mode, reason="test",
        vehicle_vin=requested,
    )) is True
    for action in (start, stop):
        assert action.await_args is not None
        params = action.await_args.args[2]
        assert params["vehicle_id"] == physical_id
        assert params["logical_vehicle_id"] == profile_id
        assert params["max_charge_amps"] == (16 if profile_id.endswith("a") else 20)

    start.reset_mock()
    stop.reset_mock()
    # Retired physical identities must stay rejected at the command boundary.
    assert asyncio.run(ev_planner._start_coordinated_charging(
        hass, "power_sync", entry, owner_mode=mode, reason="retired",
        vehicle_vin=physical_id,
    )) is False
    assert asyncio.run(ev_planner._stop_coordinated_charging(
        hass, "power_sync", entry, expected_owner_mode=mode, reason="retired",
        vehicle_vin=physical_id,
    )) is False
    start.assert_not_awaited()
    stop.assert_not_awaited()


@pytest.mark.parametrize("selected,expected", [("tank", "shared_ev_profile_a"), ("future", "shared_ev_profile_b"), ("unknown", None)])
@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_scheduled_executor_routes_commands_by_live_shared_selector(monkeypatch, selected, expected, backend):
    hass = _FakeHass(states={"sensor.connected_vehicle": selected})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    start = AsyncMock(return_value=True)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_start_coordinated_charging", start)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    assert asyncio.run(executor._start_charging("window")) is (expected is not None)
    if expected:
        assert start.await_args.kwargs["vehicle_vin"] == expected
    else:
        start.assert_not_awaited()
    assert asyncio.run(executor._stop_charging("window ended")) is (expected is not None)
    if expected:
        assert stop.await_args.kwargs["vehicle_vin"] == expected
    else:
        stop.assert_not_awaited()


@pytest.mark.parametrize("selected,expected", [("tank", "shared_ev_profile_a"), ("future", "shared_ev_profile_b"), ("unknown", None)])
@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_price_level_evaluation_uses_selected_logical_identity(monkeypatch, selected, expected, backend):
    hass = _FakeHass(states={"sensor.connected_vehicle": selected})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    hass.data["power_sync"]["entry-1"]["automation_store"]._data = {
        "price_level_charging": {"enabled": True},
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    decision = AsyncMock(return_value=(True, "low price", "price_level_opportunity"))
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(executor, "get_charging_decision", decision)
    monkeypatch.setattr(executor, "_start_charging", start)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[]))
    results = asyncio.run(executor.evaluate_all_vehicles(5))
    if expected:
        assert expected in results
        assert start.await_args.kwargs["vehicle_vin"] == expected
    else:
        start.assert_not_awaited()
        assert not results


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_price_level_selector_change_during_decision_issues_no_cross_profile_permission(
    monkeypatch, backend,
):
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    async def changed_selector(_price):
        hass.states._states["sensor.connected_vehicle"].state = "future"
        return True, "cheap for old selection", "price_level_opportunity"
    executor.get_charging_decision = changed_selector
    executor._start_charging = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    results = asyncio.run(executor.evaluate_all_vehicles(5))
    assert results == {}
    executor._start_charging.assert_not_awaited()
    assert not hass.data["power_sync"]["entry-1"].get("_automated_shared_loadpoint_decision_ledger")


@pytest.mark.parametrize("selected,expected", [("tank", 42), ("future", 73), ("unknown", None)])
def test_price_level_soc_uses_only_selected_shared_profile(selected, expected):
    hass = _FakeHass(states={
        "sensor.connected_vehicle": selected,
        "sensor.tank_soc": "42",
        "sensor.future_soc": "73",
        "sensor.generic_soc": "99",
    })
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "generic_charger_soc_entity": "sensor.generic_soc",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
        "shared_loadpoint_profile_b_soc_entity": "sensor.future_soc",
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    assert asyncio.run(executor._get_ev_soc()) == expected


@pytest.mark.parametrize("selected,expected_mode,should_charge", [
    ("tank", "price_level_recovery", True),
    ("future", "", False),
])
def test_price_level_policy_uses_selected_ev_soc_for_recovery(
    monkeypatch, selected, expected_mode, should_charge,
):
    hass = _FakeHass(states={
        "sensor.connected_vehicle": selected,
        "sensor.tank_soc": "42",
        "sensor.future_soc": "73",
        "sensor.generic_soc": "99",
    })
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "generic_charger_soc_entity": "sensor.generic_soc",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
        "shared_loadpoint_profile_b_soc_entity": "sensor.future_soc",
    }
    hass.data["power_sync"]["entry-1"]["automation_store"]._data = {
        "price_level_charging": {
            "enabled": True, "recovery_soc": 50, "recovery_price_cents": 30,
            "opportunity_price_cents": 10, "home_battery_minimum": 0,
        },
    }
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, "_is_grid_charging_blocked_now", lambda: False)
    decision, _reason, mode = asyncio.run(executor.get_charging_decision(20))
    assert (decision, mode) == (should_charge, expected_mode)


@pytest.mark.parametrize("selected,expected", [("tank", "shared_ev_profile_a"), ("future", "shared_ev_profile_b"), ("unknown", None)])
def test_coordinator_shared_commands_and_external_stop_use_live_selector(monkeypatch, selected, expected):
    hass = _FakeHass(states={"sensor.connected_vehicle": selected})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    start = AsyncMock(return_value=True)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "_start_coordinated_charging", start)
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", stop)
    assert asyncio.run(coordinator._start_charging(["Scheduled"], "window")) is (expected is not None)
    assert asyncio.run(coordinator._stop_charging("window ended")) is (expected is not None)
    assert asyncio.run(coordinator._stop_external_scheduled_charging("external")) is (expected is not None)
    if expected:
        assert start.await_args.kwargs["vehicle_vin"] == expected
        assert stop.await_count == 2
        assert all(call.kwargs["vehicle_vin"] == expected for call in stop.await_args_list)
    else:
        start.assert_not_awaited()
        stop.assert_not_awaited()


@pytest.mark.parametrize("selected,expected_start", [("tank", False), ("future", True), ("unknown", False)])
def test_scheduled_coordinator_rechecks_selector_after_active_profile_handoff(
    monkeypatch, selected, expected_start,
):
    hass = _FakeHass(states={"sensor.connected_vehicle": selected})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    scheduled._state.is_charging = True
    scheduled._active_shared_profile_id = "shared_ev_profile_a"
    scheduled.get_charging_decision = AsyncMock(return_value=(True, "in window", "scheduled"))
    scheduled._start_charging = AsyncMock(return_value=True)
    scheduled.apply_preserve_home_battery = AsyncMock()
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: scheduled)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    coordinator._active_modes = ["Scheduled"]
    asyncio.run(coordinator.evaluate({}, 5))
    if expected_start:
        scheduled._start_charging.assert_awaited_once_with("in window")
    else:
        scheduled._start_charging.assert_not_awaited()
    assert ("Scheduled" in coordinator._active_modes) is (selected != "unknown")


def test_scheduled_handoff_retry_preserves_prior_state_until_new_profile_starts(monkeypatch):
    hass = _FakeHass(states={"sensor.connected_vehicle": "future"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    executor._active_shared_profile_id = "shared_ev_profile_a"
    executor._state.is_charging = True
    start = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(ev_planner, "_start_coordinated_charging", start)
    assert asyncio.run(executor._start_charging("window")) is False
    assert executor._state.is_charging is True
    assert executor._active_shared_profile_id == "shared_ev_profile_a"
    assert asyncio.run(executor._start_charging("window")) is True
    assert executor._state.is_charging is True
    assert executor._active_shared_profile_id == "shared_ev_profile_b"
    assert all(call.kwargs["vehicle_vin"] == "shared_ev_profile_b" for call in start.await_args_list)


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("observation", ["idle", "drawing", "stale", "foreign", "stop_fenced"])
def test_scheduled_preserve_does_not_pulse_on_failed_start(monkeypatch, backend, shared, observation):
    now = datetime.now(timezone.utc)
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank", "sensor.garage_power": "0"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "generic_charger_power_entity": "sensor.garage_power",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
    }
    if shared:
        entry.options.update(
            shared_loadpoint_connected_vehicle_entity="sensor.connected_vehicle",
            shared_loadpoint_profile_a_name="Tank", shared_loadpoint_profile_a_state="tank",
            shared_loadpoint_profile_b_name="Future", shared_loadpoint_profile_b_state="future",
        )
    hass.states.get("sensor.connected_vehicle").last_changed = now - timedelta(seconds=2)
    runtime: dict = hass.data["power_sync"][entry.entry_id]
    runtime["automation_store"]._data["scheduled_charging"] = {
        "enabled": True, "preserve_home_battery": True,
    }

    def observe(watts, observed_at):
        power = hass.states.get("sensor.garage_power")
        power.state = str(watts)
        power.attributes = {"unit_of_measurement": "W"}
        power.last_reported = observed_at
        runtime.update(
            observed_sigenergy_charger_state_at=observed_at,
            observed_sigenergy_charger_state=SimpleNamespace(
                charger_type="evac", status="c1" if watts else "b1", is_connected=True,
                is_charging=bool(watts), power_kw=watts / 1000,
            ),
        )

    observed_at = now - timedelta(minutes=10) if observation == "stale" else now
    observe(0 if observation == "idle" else 1380, observed_at)

    published = []
    runtime["optimization_coordinator"] = SimpleNamespace(request_ev_preservation_refresh=lambda:
        published.append(runtime["scheduled_ev_preserve_state"]["active"]))
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: scheduled)
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: None)
    monkeypatch.setattr(scheduled, "_is_in_time_window", lambda *_: True)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    start = AsyncMock(return_value=False)
    monkeypatch.setattr(ev_planner, "_start_coordinated_charging", start)
    physical = "generic_ev" if backend == "generic" else "sigenergy_charger"
    if observation == "foreign":
        runtime["ev_ownership"] = {physical: {"owner": "powersync", "owner_mode": "manual"}}
    if observation == "stop_fenced":
        runtime["_shared_stop_fences"] = {physical: {"waiting": True}}

    for _ in range(4):
        asyncio.run(coordinator.evaluate({}, 10))
    assert start.await_count == 4
    assert {call.kwargs["vehicle_vin"] for call in start.await_args_list} == {
        "shared_ev_profile_a" if shared else None,
    }
    assert published == ([True] if observation == "drawing" else [True, False])
    assert scheduled.get_state()["is_charging"] is False
    assert coordinator.get_state()["active_modes"] == []
    hass.services.async_call.assert_not_awaited()

    expected = [True, False]
    if shared and observation == "drawing":
        # Losing and re-selecting A starts a new episode, even if the physical
        # meter still shows a fresh reading from before that selection.
        selector = hass.states.get("sensor.connected_vehicle")
        selector.state = "unknown"
        asyncio.run(coordinator.evaluate({}, 10))
        assert start.await_count == 4
        assert published == expected
        selector.state = "tank"
        selector.last_changed = now + timedelta(milliseconds=1)
        asyncio.run(coordinator.evaluate({}, 10))
        assert start.await_count == 5
        expected += [True, False]
        assert published == expected

    observe(0, now)
    asyncio.run(coordinator.evaluate({}, 10))
    assert published == expected
    runtime.pop("ev_ownership", None)
    runtime.pop("_shared_stop_fences", None)
    start.return_value = True
    asyncio.run(coordinator.evaluate({}, 10))
    assert published == [*expected, True]
    assert coordinator.get_state()["active_modes"] == ["Scheduled"]


def test_scheduled_shared_decision_is_logged_before_existing_start_behavior(monkeypatch):
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {"enabled": True, "start_time": "11:00", "end_time": "14:00", "max_price_cents": 30}
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner.dt_util, "now", lambda: datetime(2026, 5, 27, 12, tzinfo=timezone.utc)
    )

    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    scheduled.get_charging_decision = AsyncMock(
        return_value=(True, "Scheduled: test window", "scheduled")
    )
    scheduled._start_charging = AsyncMock(return_value=True)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)
    previous_scheduled = ev_planner.get_scheduled_charging_executor()
    previous_price = ev_planner.get_price_level_executor()
    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)
        asyncio.run(coordinator.evaluate({}, 10))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_scheduled)
        ev_planner.set_price_level_executor(previous_price)

    scheduled._start_charging.assert_awaited_once_with("Scheduled: test window")
    assert coordinator.get_state()["active_modes"] == ["Scheduled"]
    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ]["generic_ev"]["shared_ev_profile_a"] == {
        "allowed": True,
        "responsible_mode": "scheduled",
        "reason": "Scheduled: test window",
        "source": "scheduled",
    }


def test_price_level_shared_generic_decision_is_logged_before_existing_start_behavior(monkeypatch):
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": True,
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Price-level: cheap window", "price_level_opportunity")
    )

    async def start_after_ledger(mode, reason, vehicle_vin=None):
        assert hass.data["power_sync"]["entry-1"][
            "_automated_shared_loadpoint_decision_ledger"
        ]["generic_ev"]["shared_ev_profile_a"] == {
            "allowed": True,
            "responsible_mode": "price_level",
            "reason": "Price-level: cheap window",
            "source": "price_level_opportunity",
        }
        return True

    executor._start_charging = AsyncMock(side_effect=start_after_ledger)
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)

    results = asyncio.run(executor.evaluate_all_vehicles(10))

    assert results == {
        "shared_ev_profile_a": (True, "Price-level: cheap window", "price_level_opportunity")
    }
    executor._start_charging.assert_awaited_once_with(
        "price_level_opportunity", "Price-level: cheap window", vehicle_vin="shared_ev_profile_a"
    )


def test_price_level_shared_evac_denial_is_logged(monkeypatch):
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(
        return_value=(False, "Price-level: above threshold", "price_level_opportunity")
    )
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)

    results = asyncio.run(executor.evaluate_all_vehicles(50))

    assert results == {
        "shared_ev_profile_a": (
            False,
            "Price-level: above threshold",
            "price_level_opportunity",
        )
    }
    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ]["sigenergy_charger"]["shared_ev_profile_a"] == {
        "allowed": False,
        "responsible_mode": "price_level",
        "reason": "Price-level: above threshold",
        "source": "price_level_opportunity",
    }


@pytest.mark.parametrize("selection,observation,pending,expected", [
    ("tank", "disconnected", False, False),
    ("tank", "stale", False, True),
    ("tank", "connected", False, True),
    ("tank", "disconnected", True, True),
    ("tesla", "disconnected", False, True),
])
def test_shared_evac_unplug_releases_only_origin_price_hold(
    monkeypatch, selection, observation, pending, expected,
):
    """A/B battery holds require fresh physical EVAC idle proof and origin identity."""
    hass = _FakeHass(
        price_settings={"preserve_home_battery": True},
        states={"sensor.connected_vehicle": selection},
    )
    entry = _FakeConfigEntry()
    entry.options = {
        "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, "Vehicle not plugged in", ""))
    executor._stop_charging = AsyncMock(return_value=False)
    state = executor._get_or_create_vehicle_state(
        "shared_ev_profile_a" if selection == "tank" else "shared_ev_profile_b"
    )
    state.is_charging = True
    state.stop_pending = pending
    runtime = hass.data["power_sync"]["entry-1"]
    runtime["scheduled_ev_preserve_state"] = {
        "active": True, "source": "price_level_charging",
        "active_profile_id": "shared_ev_profile_a",
    }
    runtime["observed_sigenergy_charger_state"] = SimpleNamespace(
        charger_type="evac", status="a1_a2",
        is_connected=observation == "connected", is_charging=False,
        is_discharging=False, power_kw=0.0,
    )
    runtime["observed_sigenergy_charger_state_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=10 if observation == "stale" else 0)
    )
    asyncio.run(executor.evaluate_all_vehicles(45))
    assert runtime["scheduled_ev_preserve_state"]["active"] is expected
    assert state.is_charging is True


def _shared_smart_schedule_executor(monkeypatch, *, options, charger_type, decision):
    """Build one ready Smart Schedule executor for a final-decision assertion."""
    now = datetime(2026, 5, 27, 12, tzinfo=timezone.utc)
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
        **options,
    }
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=decision),
        _is_grid_charging_blocked_at=lambda _now: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id="shared_ev_profile_a",
        charger_type=charger_type,
        target_soc=80,
    )
    state = executor.get_state(settings.vehicle_id)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", AsyncMock(return_value=40)
    )
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor,
        "_resolve_effective_charger_capability",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    return hass, entry, executor, settings, state


def test_smart_schedule_shared_generic_decision_is_logged_before_start(monkeypatch):
    reason = "Smart Schedule: cheap window"
    source = "grid_offpeak"
    hass, entry, executor, settings, state = _shared_smart_schedule_executor(
        monkeypatch,
        options={"generic_charger_enabled": True},
        charger_type="generic",
        decision=(True, reason, source),
    )
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)

    async def start_after_ledger(*args, **kwargs):
        assert hass.data["power_sync"]["entry-1"][
            "_automated_shared_loadpoint_decision_ledger"
        ]["generic_ev"]["shared_ev_profile_a"] == {
            "allowed": True,
            "responsible_mode": "smart_schedule",
            "reason": reason,
            "source": source,
        }
        state.is_charging = True
        return True

    executor._start_charging = AsyncMock(side_effect=start_after_ledger)

    asyncio.run(
        executor._evaluate_vehicle(
            settings.vehicle_id,
            settings,
            {"battery_soc": 75, "solar_power": 0, "load_power": 1000, "grid_power": 0},
            current_price_cents=10,
        )
    )

    executor._start_charging.assert_awaited_once()


def test_smart_schedule_shared_evac_final_denial_is_logged(monkeypatch):
    reason = "Smart Schedule: waiting for lower price"
    source = "grid_opportunistic"
    hass, entry, executor, settings, state = _shared_smart_schedule_executor(
        monkeypatch,
        options={"sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac"},
        charger_type="sigenergy",
        decision=(False, reason, source),
    )
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)
    executor._start_charging = AsyncMock()

    asyncio.run(
        executor._evaluate_vehicle(
            settings.vehicle_id,
            settings,
            {"battery_soc": 75, "solar_power": 0, "load_power": 1000, "grid_power": 0},
            current_price_cents=10,
        )
    )

    executor._start_charging.assert_not_awaited()
    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ]["sigenergy_charger"]["shared_ev_profile_a"] == {
        "allowed": False,
        "responsible_mode": "smart_schedule",
        "reason": reason,
        "source": source,
    }


@pytest.mark.parametrize(
    ("options", "charger_type"),
    [
        ({}, "tesla"),
        ({"sigenergy_charger_enabled": True, "sigenergy_charger_type": "evdc"}, "sigenergy"),
    ],
)
def test_smart_schedule_omits_tesla_and_non_evac_shared_decisions(
    monkeypatch, options, charger_type
):
    hass, entry, executor, settings, _state = _shared_smart_schedule_executor(
        monkeypatch,
        options=options,
        charger_type=charger_type,
        decision=(False, "Smart Schedule: wait", "grid_offpeak"),
    )
    actions = importlib.import_module("power_sync.automations.actions")
    actions._begin_automated_shared_loadpoint_cycle(hass, entry)

    asyncio.run(
        executor._evaluate_vehicle(
            settings.vehicle_id,
            settings,
            {"battery_soc": 75, "solar_power": 0, "load_power": 1000, "grid_power": 0},
            current_price_cents=10,
        )
    )

    assert hass.data["power_sync"]["entry-1"][
        "_automated_shared_loadpoint_decision_ledger"
    ] == {}


def _scheduled_price_hass(schedule: dict | None) -> _FakeHass:
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 20,
    }
    if schedule is not None:
        hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = (
            SimpleNamespace(data={"schedule": schedule})
        )
    return hass


def test_scheduled_none_price_uses_timestamp_aligned_optimizer_retail_price(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_planner,
        "get_ev_location",
        AsyncMock(return_value="home"),
    )
    monkeypatch.setattr(
        ev_planner,
        "is_ev_plugged_in",
        AsyncMock(return_value=True),
    )
    schedule = {
        "timestamps": [
            "2026-08-05T11:30:00+00:00",
            "2026-08-05T12:00:00+00:00",
            "2026-08-05T12:30:00+00:00",
        ],
        "import_price": [0.1111, 0.2432, 0.3555],
    }
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    should_charge, reason, _mode = asyncio.run(
        executor.get_charging_decision(None)
    )

    assert should_charge is False
    assert "24.3c" in reason


def test_scheduled_policy_disabled_recorded(tmp_path):
    import importlib, json
    hass = _FakeHass()
    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    executor._get_settings = lambda: {'enabled': False, 'start_time': '00:00', 'end_time': '06:00', 'max_price_cents': 30}
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = await executor.get_charging_decision(20)
        await writer.close()
        assert result[0] is False
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['event'] == 'scheduled_policy' and row['reason'] == 'scheduled_disabled'
    assert row['start_time'] == '00:00' and row['end_time'] == '06:00' and row['max_price_cents'] == 30


def test_scheduled_none_price_starts_when_aligned_retail_price_is_under_cap(monkeypatch, tmp_path):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    schedule = {
        "timestamps": [
            "2026-08-05T11:30:00+00:00",
            "2026-08-05T12:00:00+00:00",
            "2026-08-05T12:30:00+00:00",
        ],
        "import_price": [0.1111, 0.20, 0.3555],
    }
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    import importlib, json
    async def evaluate_with_diagnostics():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        executor.hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = await executor.get_charging_decision(None)
        await writer.close()
        return result
    should_charge, _reason, mode = asyncio.run(evaluate_with_diagnostics())
    records = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    price = next(r for r in records if r['event'] == 'scheduled_price')
    assert price['price_cents'] == 20 and price['price_fallback'] is True

    assert should_charge is True
    assert mode == "scheduled"


def test_scheduled_none_price_rejects_explicitly_stale_optimizer_plan(monkeypatch):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass = _scheduled_price_hass(
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
                "2026-08-05T12:30:00+00:00",
            ],
            "import_price": [0.1111, 0.10, 0.3555],
        }
    )
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"].data[
        "optimization_status"
    ] = "stale"
    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(None))

    assert should_charge is False
    assert mode == ""
    assert "unavailable" in reason


@pytest.mark.parametrize(
    "schedule",
    (
        None,
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
            ],
            "import_price": [0.1111, "not-a-price"],
        },
        {
            "timestamps": [
                "2026-08-05T11:30:00+00:00",
                "2026-08-05T12:00:00+00:00",
            ],
            "import_price": [0.1111, False],
        },
        {
            "timestamps": [
                "2026-08-04T11:30:00+00:00",
                "2026-08-04T12:00:00+00:00",
            ],
            "import_price": [0.1111, 0.20],
        },
    ),
)
def test_scheduled_none_price_fails_closed_without_current_retail_slot(
    monkeypatch,
    schedule,
):
    now = datetime(2026, 8, 5, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(
        ev_pricing.dt_util,
        "now",
        lambda: now,
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    executor = ev_planner.ScheduledChargingExecutor(
        _scheduled_price_hass(schedule), _FakeConfigEntry()
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(None))

    assert should_charge is False
    assert mode == ""
    assert "price" in reason.lower()


@pytest.mark.parametrize("vehicle_id,missing", [("generic_ev", 50), ("shared_ev_profile_a", None)])
def test_missing_smart_soc_warns_once_and_rearms_after_live_reading(monkeypatch, caplog, vehicle_id, missing):
    from importlib import import_module
    import logging

    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True, "generic_charger_soc_entity": "sensor.car_soc",
    })
    hass = _FakeHass(states={}, entries=[entry])
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    # Model a subsequent cache expiry without a storage write or time delay.
    monkeypatch.setattr(executor, "_cache_vehicle_soc", AsyncMock())
    shared = import_module(f"{ev_planner.__package__}.shared_loadpoint")
    reading = None
    monkeypatch.setattr(shared, "resolve_shared_profile_soc", lambda *_: reading)

    def warnings_count():
        return sum(r.levelno == logging.WARNING and vehicle_id in r.message for r in caplog.records)

    async def cycle():
        nonlocal reading
        assert all([await executor._get_vehicle_soc(vehicle_id) == missing for _ in range(3)])
        assert warnings_count() == 1
        reading = SimpleNamespace(value=61)
        hass.states._states["sensor.car_soc"] = SimpleNamespace(entity_id="sensor.car_soc", state="61", attributes={})
        assert await executor._get_vehicle_soc(vehicle_id) == 61
        reading = None
        hass.states._states.pop("sensor.car_soc")
        assert await executor._get_vehicle_soc(vehicle_id) == missing
        assert warnings_count() == 2

    asyncio.run(cycle())


def test_explicit_fleet_schedule_does_not_borrow_multi_ble_soc():
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        },
    )
    hass = _FakeHass(
        states={
            "sensor.tesla_yf88_charge_level": "77",
            "sensor.tesla_flinn_charge_level": "46",
        },
        entries=[entry],
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        entry,
        planner=SimpleNamespace(),
    )

    soc = asyncio.run(executor._get_vehicle_soc("XP7YHCEL7TB811704"))

    assert soc == 50
    assert executor._cached_soc == {}


def test_ble_discovery_accepts_connection_status_without_optional_node_status():
    """Configured BLE vehicles remain discoverable when ESPHome node status is omitted."""
    hass = _FakeHass(
        states={
            "binary_sensor.tesla_yf88_status": "on",
            "binary_sensor.tesla_yf88_ble_status": "off",
            "binary_sensor.tesla_flinn_ble_status": "off",
            "sensor.tesla_flinn_charging_state": "Unknown",
        }
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88, tesla_flinn",
        },
    )

    vehicles = asyncio.run(ev_planner.discover_all_tesla_vehicles(hass, entry))

    assert [vehicle["vin"] for vehicle in vehicles] == [
        "ble_tesla_yf88",
        "ble_tesla_flinn",
    ]


class _FakeTeslaResponse:
    def __init__(self, status: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status = status
        self._payload = payload or {}
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return self._text


class _FakeTeslaSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return _FakeTeslaResponse(
            payload={
                "response": {
                    "backup_reserve_percent": 42,
                    "components": {"customer_preferred_export_rule": "pv_only"},
                }
            }
        )

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return _FakeTeslaResponse()


@pytest.fixture
def fake_actions(monkeypatch):
    actions = types.ModuleType("power_sync.automations.actions")
    actions.DEFAULT_VEHICLE_ID = "_default"
    actions._canonical_dynamic_tesla_vehicle_id = lambda h, e, vin: vin
    actions._dynamic_ev_state = {}

    def unexpected_shared_solar_pause(*args):
        pytest.fail('This stub has no confirmed shared Smart Solar pause')

    vars(actions)["_shared_smart_pause_without_draw"] = unexpected_shared_solar_pause
    vars(actions)["_shared_smart_solar_current_cap"] = unexpected_shared_solar_pause
    vars(actions)["is_shared_stop_fenced"] = lambda h, e, vid: bool(
        h.data["power_sync"][e.entry_id].get("_shared_stop_fences", {}).get(vid)
        or actions._dynamic_ev_state.get(e.entry_id, {}).get(vid, {}).get("pending_stop")
    )
    actions._is_vehicle_charge_complete = AsyncMock(return_value=False)

    async def resolve_max_grid_import_kw(hass, config_entry, params=None):
        explicit = (params or {}).get("max_grid_import_kw")
        if explicit:
            return explicit

        entry_data = hass.data["power_sync"][config_entry.entry_id]
        coordinator = entry_data.get("tesla_coordinator")
        site_info = getattr(coordinator, "_site_info_cache", None) if coordinator else None
        if isinstance(site_info, dict) and site_info.get("max_site_meter_power_ac"):
            return float(site_info["max_site_meter_power_ac"])

        settings = entry_data.get("automation_store")._data.get("home_power_settings", {})
        amps = int(float(settings.get("max_grid_import_amps") or 0))
        if amps <= 0:
            return None
        phases = 3 if settings.get("phase_type") == "three" else 1
        voltage = int(float(settings.get("default_voltage") or 240))
        return round(amps * voltage * phases / 1000.0, 3)

    actions._resolve_max_grid_import_kw = resolve_max_grid_import_kw
    actions._is_vehicle_charge_complete = AsyncMock(return_value=False)
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setattr(
        sys.modules["power_sync.automations"],
        "actions",
        actions,
        raising=False,
    )
    return actions


async def _one_vehicle(*args, **kwargs):
    return [{"vin": VIN, "name": "Model 3"}]


async def _no_vehicles(*args, **kwargs):
    return []


def test_auto_schedule_tesla_helpers_use_powersync_proxy_base(monkeypatch):
    const = importlib.import_module("power_sync.const")
    fake_session = _FakeTeslaSession()
    hass = _FakeHass()
    hass.session = fake_session

    class PowerSyncEntry(_FakeConfigEntry):
        data = {
            const.CONF_TESLA_ENERGY_SITE_ID: "site-1",
            const.CONF_FLEET_API_BASE_URL: "https://fleet.example.test",
        }

    monkeypatch.setattr(
        sys.modules["power_sync"],
        "get_tesla_api_token",
        lambda hass, entry: ("psync_test", const.TESLA_PROVIDER_POWERSYNC),
        raising=False,
    )
    monkeypatch.setattr(
        _ha_aiohttp_client,
        "async_get_clientsession",
        lambda hass: hass.session,
        raising=False,
    )
    monkeypatch.setattr(
        ev_planner.aiohttp,
        "ClientTimeout",
        lambda **kwargs: SimpleNamespace(**kwargs),
        raising=False,
    )

    async def run_helpers():
        executor = ev_planner.AutoScheduleExecutor(
            hass,
            PowerSyncEntry(),
            planner=SimpleNamespace(),
        )
        reserve = await executor._get_tesla_backup_reserve()
        reserve_set = await executor._set_tesla_backup_reserve(35)
        export_rule = await executor._get_current_export_rule()
        export_set = await executor._set_export_rule("battery_ok")
        return reserve, reserve_set, export_rule, export_set

    assert asyncio.run(run_helpers()) == (42, True, "pv_only", True)
    assert [call[0] for call in fake_session.calls] == ["GET", "POST", "GET", "POST"]
    assert all(
        url.startswith(f"{const.POWERSYNC_API_BASE_URL}/api/1/energy_sites/site-1/")
        for _method, url, _kwargs in fake_session.calls
    )
    assert not any("fleet.example.test" in url for _method, url, _kwargs in fake_session.calls)
    assert all(
        kwargs["headers"]["Authorization"] == "Bearer psync_test"
        for _method, _url, kwargs in fake_session.calls
    )


def test_price_level_leaves_solar_surplus_owned_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {"dynamic_mode": "solar_surplus"},
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop another owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "solar_surplus mode owns" in state.last_decision_reason


def _suspended_solar_surplus_hass(state: dict) -> "_FakeHass":
    """Return a hass whose lease and dynamic state match a live surplus session."""
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": "solar_surplus"}
    }
    return hass


def test_price_level_stops_charge_a_suspended_surplus_owner_no_longer_controls(
    monkeypatch, fake_actions
):
    """Ticket #350: an adopted external start must not mask price-level policy.

    Solar Surplus opens a session that commands nothing, then sets
    external_manual_override for the car's own plug-in auto-start. It governs
    nothing from that point, so price level must still enforce the user's
    high-price policy.
    """
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "EV 94% >= 40%, price 33.3c > 5c", ""

    async def actively_charging(*args, **kwargs):
        return True

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
    )
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(33.3))

    executor._stop_charging.assert_awaited_once()


def test_price_level_still_defers_to_a_surplus_session_awaiting_sustained_surplus(
    monkeypatch, fake_actions
):
    """A surplus session that has not yet allocated amps still owns the loadpoint."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": False,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "EV 94% >= 40%, price 33.3c > 5c", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop another owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
    )
    executor._stop_charging = AsyncMock(return_value=True)

    asyncio.run(executor.evaluate_all_vehicles(33.3))

    executor._stop_charging.assert_not_awaited()
    state = executor._get_or_create_vehicle_state(VIN)
    assert "solar_surplus mode owns" in state.last_decision_reason


def test_stop_gate_allows_the_stop_when_the_surplus_owner_suspended_control(fake_actions):
    """The lease-backed ownership read must not swallow the resulting stop."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 0,
                "charging_started": False,
                "external_manual_override": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    allowed = ev_planner._can_stop_loadpoint_for_mode(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
        VIN,
        expected_owner_mode="price_level",
        command="stop",
        allow_unowned=True,
    )

    assert allowed is True


def test_stop_gate_still_blocks_a_rate_controlling_surplus_owner(fake_actions):
    """A surplus session that is actually rate-controlling keeps the loadpoint."""
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "current_amps": 10,
                "charging_started": True,
                "external_manual_override": False,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }

    allowed = ev_planner._can_stop_loadpoint_for_mode(
        _suspended_solar_surplus_hass(fake_actions._dynamic_ev_state),
        _FakeConfigEntry(),
        VIN,
        expected_owner_mode="price_level",
        command="stop",
        allow_unowned=True,
    )

    assert allowed is False


def test_price_level_leaves_manual_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {"dynamic_mode": "manual"},
            }
        }
    }

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not stop a manual session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "manual mode owns" in state.last_decision_reason


def test_stop_guard_blocks_other_owner_family(tmp_path):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    bus = Mock()
    setattr(hass, "bus", bus)
    entry = _PriceLevelGenericEntry()
    ev_ownership.claim_ev_ownership(hass, entry, "generic_ev", owner_mode="manual")

    import json
    async def observe_guard():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = ev_planner._can_stop_owned_loadpoint(
            hass, entry, 'generic_ev', expected_owner_mode='price_level_recovery')
        await writer.close()
        return result
    allowed = asyncio.run(observe_guard())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    blocked = next(row for row in rows if row['event'] == 'ownership_stop_blocked')
    assert blocked['reason'] == 'owner_conflict' and blocked['owner_mode'] == 'manual'
    assert blocked['requested_mode'] == 'price_level_recovery'

    assert allowed is False
    events = [call.args for call in bus.async_fire.call_args_list]
    assert not any(name == 'power_sync_ev_stop_failed' for name, _ in events)
    assert not hass.data['power_sync']['entry-1'].get('ev_stop_alerts')
    assert 'generic_ev' not in ev_ownership.get_ev_last_commands(hass, entry)
    refusal = [payload for name, payload in events if name == 'power_sync_ev_command'][-1]
    assert refusal['record_type'] == 'ownership_blocked'
    assert refusal['vehicle_id'] == 'generic_ev'
    assert refusal['reason'] == 'manual owns this loadpoint'


def test_stop_guard_allows_same_owner_family():
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="price_level_recovery")

    allowed = ev_planner._can_stop_owned_loadpoint(
        hass,
        entry,
        VIN,
        expected_owner_mode="price_level_opportunity",
    )

    assert allowed is True


def test_price_level_stop_allows_unowned_high_price_stop(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._stop_charging("Price above threshold", vehicle_vin=VIN))

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == VIN
    assert params["vehicle_vin"] == VIN
    assert params["stop_untracked"] is True
    assert params["stop_reason"] == "Price above threshold"


class _PriceLevelGenericEntry(_FakeConfigEntry):
    options = {
        "generic_charger_enabled": True,
        "generic_charger_switch_entity": "switch.garage_ev",
        "generic_charger_amps_entity": "number.garage_ev_current",
        "generic_charger_status_entity": "sensor.garage_ev_status",
    }


def test_price_level_start_uses_entry_binding_and_vehicle_limits(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": "input_boolean.old_ev",
        "charger_amps_entity": "number.old_ev_current",
        "charger_status_entity": "sensor.old_ev_status",
        "min_amps": 6,
        "max_amps": 24,
        "voltage": 240,
        "phases": 3,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, _PriceLevelGenericEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_recovery",
            "Cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["charger_amps_entity"] == "number.garage_ev_current"
    assert params["charger_status_entity"] == "sensor.garage_ev_status"
    assert params["max_charge_amps"] == 24
    assert params["phases"] == 3
    assert params["allow_ownership_takeover"] is True


def test_price_level_does_not_start_a_fleet_vehicle_reporting_complete(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._is_vehicle_charge_complete = AsyncMock(return_value=True)
    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())

    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price is eligible",
            vehicle_vin=VIN,
        )
    ) is False
    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert state.last_decision_reason == "vehicle reports charge complete"
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_price_level_unconfirmed_tesla_start_stays_idle_and_uses_backoff(
    monkeypatch,
    fake_actions,
    caplog,
):
    """A Tesla command acknowledgement is not a physical Price Level start."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    clock = [1_000.0]
    monkeypatch.setattr(ev_planner.time, "time", lambda: clock[0])

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())

    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price 4.1c/kWh is at or below 5.0c/kWh threshold",
            vehicle_vin=VIN,
        )
    ) is False

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    state = executor._get_or_create_vehicle_state(VIN)
    assert params["require_physical_start_confirmation"] is True
    assert state.is_charging is False
    assert state.charging_mode == ""
    assert state.consecutive_start_failures == 1
    assert state.start_cooldown_until == clock[0] + 30
    assert "physical start was not confirmed" in state.last_decision_reason.lower()

    caplog.clear()
    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price remains eligible",
            vehicle_vin=VIN,
        )
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    assert "retrying in 30s" in state.last_decision_reason
    assert not any("Failed to start" in record.message for record in caplog.records)

    clock[0] += 31
    assert asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Price remains eligible after cooldown",
            vehicle_vin=VIN,
        )
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 2
    assert state.consecutive_start_failures == 2
    assert state.start_cooldown_until == clock[0] + 60


def test_price_level_zaptec_cooldown_is_not_labeled_as_tesla_confirmation(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(
        side_effect=RuntimeError("Zaptec API unavailable")
    )
    clock = [1_000.0]
    monkeypatch.setattr(ev_planner.time, "time", lambda: clock[0])

    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), ZaptecEntry())
    for _ in range(3):
        assert asyncio.run(
            executor._start_charging(
                "price_level_opportunity",
                "Cheap price",
                vehicle_vin="zaptec_standalone",
            )
        ) is False

    state = executor._get_or_create_vehicle_state("zaptec_standalone")
    assert state.start_cooldown_until == clock[0] + 300
    assert "charger start cooling down" in state.last_decision_reason
    assert "Tesla" not in state.last_decision_reason


def test_vehicle_charger_params_accept_app_charge_amp_aliases(fake_actions):
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_charge_amps": 6,
        "max_charge_amps": 15,
        "voltage": 240,
        "phases": 1,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        _FakeConfigEntry(),
        VIN,
    )

    assert params["min_charge_amps"] == 6
    assert params["max_charge_amps"] == 15
    assert params["voltage"] == 240
    assert params["phases"] == 1


def test_ble_only_multi_bridge_charger_lookup_ignores_stale_vin_fallback(
    fake_actions,
):
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "ocpp",
        "max_charge_amps": 16,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        BleOnlyEntry(),
        "ble_tesla_yf88",
    )

    assert params == {
        "min_charge_amps": 5,
        "max_charge_amps": 32,
        "voltage": 230,
        "phases": 1,
    }


@pytest.mark.parametrize(
    ("options", "charger_type", "expected_loadpoint"),
    [
        (
            {"generic_charger_enabled": True},
            "generic",
            "generic_ev",
        ),
        (
            {
                "sigenergy_charger_enabled": True,
                "sigenergy_charger_type": "evac",
            },
            "sigenergy",
            "sigenergy_charger",
        ),
    ],
)
def test_shared_logical_profile_uses_physical_runtime_loadpoint(
    options,
    charger_type,
    expected_loadpoint,
):
    entry = SimpleNamespace(
        data={},
        options={
            **options,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        },
    )
    profile_id = "shared_ev_profile_a"

    assert ev_planner._canonical_auto_schedule_vehicle_id(
        _FakeHass(), entry, profile_id
    ) == profile_id
    assert ev_planner._effective_auto_schedule_charger_type(
        ev_planner.AutoScheduleSettings(vehicle_id=profile_id),
        entry.options,
    ) == charger_type
    assert ev_planner._resolve_dynamic_loadpoint_id(
        charger_type,
        profile_id,
        {"charger_type": charger_type},
        profile_id,
        config_entry=entry,
    ) == expected_loadpoint


def test_shared_profile_config_lookup_does_not_borrow_other_profile_settings():
    class SharedEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "shared_ev_profile_a",
        "charger_type": "generic",
        "max_charge_amps": 10,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        SharedEntry(),
        "shared_ev_profile_b",
    )

    assert params == {
        "min_charge_amps": 5,
        "max_charge_amps": 32,
        "voltage": 230,
        "phases": 1,
    }


def test_non_shared_profile_lookup_keeps_legacy_first_config_fallback():
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "other_vehicle",
        "charger_type": "generic",
        "max_charge_amps": 10,
    }]

    params = ev_planner._get_vehicle_charger_params(
        hass,
        "power_sync",
        _FakeConfigEntry(),
        "unknown_vehicle",
    )

    assert params["_configured_vehicle_id"] == "other_vehicle"
    assert params["max_charge_amps"] == 10


def test_price_level_sigenergy_start_uses_zero_battery_target(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=10500, max_discharge_w=9900)
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, SigenergyEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Cheap price",
            vehicle_vin="sigenergy_charger",
        )
    )

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.10"
    assert params["target_battery_charge_kw"] == 0
    assert params["max_inverter_kw"] == 9.9
    assert params["max_battery_charge_rate_kw"] == 10.5


def test_generic_price_level_start_uses_generic_loadpoint_id(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    async def wants_charge(self, current_price_cents):
        return True, "Cheap price", "price_level_opportunity"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision",
        wants_charge,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, GenericEntry())
    results = asyncio.run(executor.evaluate_all_vehicles(5))

    assert results["generic_ev"] == (True, "Cheap price", "price_level_opportunity")
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["allow_ownership_takeover"] is True


def test_price_level_generic_stop_ignores_stale_tesla_vehicle_config(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": VIN,
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, GenericEntry())
    result = asyncio.run(executor._stop_charging("Price above threshold", "generic_ev"))

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"


@pytest.mark.parametrize(
    ("charger_type", "binding_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_price_level_adopted_shared_session_prevents_allowed_restart_and_uses_normal_denied_stop(
    monkeypatch, fake_actions, charger_type, binding_id
):
    """Adoption seeds canonical Price-Level state, not a duplicate start path."""
    class SharedEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": charger_type == "generic",
            "sigenergy_charger_enabled": charger_type == "sigenergy",
            "sigenergy_charger_type": "evac",
        }

    adopt_runtime = AsyncMock(return_value=True)
    fake_actions._adopt_observed_price_level_shared_session = adopt_runtime
    starts = AsyncMock(return_value=True)
    stops = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)

    async def allows_charge(self, _price):
        return True, "Cheap price", "price_level_opportunity"

    monkeypatch.setattr(ev_planner.PriceLevelChargingExecutor, "get_charging_decision", allows_charge)
    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), SharedEntry())
    executor._start_charging = starts
    executor._stop_charging = stops

    assert asyncio.run(executor.adopt_observed_shared_session(
        binding_id, "shared_ev_profile_a", {"charger_type": charger_type},
        datetime(2026, 10, 10, tzinfo=timezone.utc),
    ))
    state = executor._get_or_create_vehicle_state(binding_id)
    assert state.is_charging is True
    assert state.charging_mode == "price_level"
    assert state.last_decision_reason == "Adopted observed external Price-Level session"
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(executor.hass, executor.config_entry, binding_id, owner_mode="price_level")

    asyncio.run(executor.evaluate_all_vehicles(5))
    starts.assert_not_awaited()

    async def denies_charge(self, _price):
        return False, "Price above threshold", ""

    monkeypatch.setattr(ev_planner.PriceLevelChargingExecutor, "get_charging_decision", denies_charge)
    asyncio.run(executor.evaluate_all_vehicles(50))
    stops.assert_awaited_once_with("Price above threshold", vehicle_vin=binding_id)
    adopt_runtime.assert_awaited_once()


@pytest.mark.parametrize(
    "backend,physical_id", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
def test_price_level_adopted_bound_profile_does_not_restart_and_stops_same_profile(
    monkeypatch, fake_actions, backend, physical_id,
):
    hass = _FakeHass(states={"sensor.connected_vehicle": "tank"})
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    fake_actions._adopt_observed_price_level_shared_session = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "low price", "price_level_opportunity"),
    )
    executor._start_charging = AsyncMock(return_value=True)
    executor._stop_charging = AsyncMock(return_value=True)

    assert asyncio.run(executor.adopt_observed_shared_session(
        physical_id, "shared_ev_profile_a", {"charger_type": backend},
        datetime(2026, 10, 10, tzinfo=timezone.utc),
    )) is True
    assert executor._get_or_create_vehicle_state("shared_ev_profile_a").is_charging
    asyncio.run(executor.evaluate_all_vehicles(5))
    executor._start_charging.assert_not_awaited()
    executor.get_charging_decision = AsyncMock(return_value=(False, "too costly", ""))
    asyncio.run(executor.evaluate_all_vehicles(50))
    executor._stop_charging.assert_awaited_once_with(
        "too costly", vehicle_vin="shared_ev_profile_a",
    )


def test_scheduled_generic_start_uses_generic_loadpoint_id(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class GenericEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": True,
            "generic_charger_switch_entity": "switch.garage_ev",
            "generic_charger_amps_entity": "number.garage_ev_current",
        }

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), GenericEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["allow_ownership_takeover"] is True


def test_scheduled_ocpp_start_uses_ocpp_loadpoint_id(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class OcppEntry(_FakeConfigEntry):
        options = {
            "ocpp_enabled": True,
            "ocpp_charger_id": "evse_1",
        }

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), OcppEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "ocpp_evse_1"
    assert params["vehicle_vin"] == "ocpp_evse_1"
    assert params["charger_type"] == "ocpp"
    assert params["ocpp_charger_id"] == "evse_1"
    assert params["allow_ownership_takeover"] is True


def test_scheduled_sigenergy_start_uses_sigenergy_charger_loadpoint(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "5YJTEST0000000001",
        "charger_type": "tesla",
        "min_amps": 5,
        "max_amps": 32,
        "voltage": 230,
        "phases": 1,
    }]

    executor = ev_planner.ScheduledChargingExecutor(hass, SigenergyEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.10"
    assert params["sigenergy_charger_slave_id"] == 1
    assert params["allow_ownership_takeover"] is True


@pytest.mark.parametrize(
    ("charger_type", "loadpoint_id", "options"),
    [
        (
            "generic",
            "generic_ev",
            {
                "generic_charger_enabled": True,
                "generic_charger_switch_entity": "switch.garage_ev",
            },
        ),
        (
            "sigenergy",
            "sigenergy_charger",
            {
                "sigenergy_charger_enabled": True,
                "sigenergy_charger_host": "192.0.2.10",
                "sigenergy_charger_port": 502,
                "sigenergy_charger_slave_id": 1,
                "sigenergy_charger_type": "evac",
            },
        ),
    ],
)
def test_scheduled_adopted_shared_session_uses_normal_stop_when_denied(
    fake_actions, monkeypatch, charger_type, loadpoint_id, options
):
    """An adopted session must use Scheduled's ordinary denied-stop path."""
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    class Entry(_FakeConfigEntry):
        pass

    Entry.options = options
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "12:00",
        "end_time": "14:00",
        "max_price_cents": 10,
    }
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 12, tzinfo=timezone.utc))
    executor = ev_planner.ScheduledChargingExecutor(hass, Entry())
    executor.update_charging_state(True, "Adopted observed external Scheduled Charging session")

    asyncio.run(executor.evaluate(99))

    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == loadpoint_id
    assert params["charger_type"] == charger_type
    assert executor.get_state()["is_charging"] is False
    assert executor.get_state()["last_decision"] == "stopped"


@pytest.mark.parametrize(
    "options",
    [
        {"generic_charger_enabled": True},
        {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        },
    ],
)
def test_scheduled_adopted_shared_session_does_not_duplicate_allowed_start(
    fake_actions, monkeypatch, options
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class Entry(_FakeConfigEntry):
        pass

    Entry.options = options
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "12:00",
        "end_time": "14:00",
        "max_price_cents": 10,
    }
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 12, tzinfo=timezone.utc))
    executor = ev_planner.ScheduledChargingExecutor(hass, Entry())
    executor.update_charging_state(True, "Adopted observed external Scheduled Charging session")

    asyncio.run(executor.evaluate(5))

    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert executor.get_state()["is_charging"] is True
    assert executor.get_state()["last_decision"] == "charging"


def test_smart_schedule_adopted_shared_session_marks_matching_state() -> None:
    executor = ev_planner.AutoScheduleExecutor.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = None
    executor.config_entry = None
    executor._state = {}
    executor._fleet_vins = ()
    executor._resolved_ble_prefixes = ()
    adopted_at = datetime(2026, 10, 10, tzinfo=timezone.utc)

    assert executor.adopt_observed_shared_session("shared_ev_profile_a", adopted_at) is True
    assert executor.adopt_observed_shared_session("shared_ev_profile_a", adopted_at) is False

    state = executor.get_state("shared_ev_profile_a")
    assert state.is_charging is True
    assert state.started_at == adopted_at
    assert state.last_decision == "charging"
    assert state.last_decision_reason == "Adopted observed external Smart Schedule session"


def test_solar_surplus_config_falls_back_to_sigenergy_entry_charger():
    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.10",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        SigenergyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert len(configs) == 1
    config = configs[0]
    assert config["vehicle_id"] == "sigenergy_charger"
    assert config["display_name"] == "Sigenergy charger"
    assert config["charger_type"] == "sigenergy"
    assert config["sigenergy_charger_host"] == "192.0.2.10"
    assert config["sigenergy_charger_port"] == 502
    assert config["sigenergy_charger_slave_id"] == 1
    assert config["sigenergy_charger_type"] == "evac"
    assert config["supports_rate_control"] is True
    assert config["control_strategy"] == "dynamic_rate"


def test_solar_surplus_config_marks_sigenergy_evdc_native_handoff():
    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.11",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        SigenergyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert len(configs) == 1
    config = configs[0]
    assert config["sigenergy_charger_type"] == "evdc"
    assert config["supports_rate_control"] is False
    assert config["supports_restart_while_plugged"] is False
    assert config["control_strategy"] == "one_shot"
    assert config["solar_control_strategy"] == "native_handoff"


def test_scheduled_preserve_home_battery_sets_optimizer_intent(fake_actions, monkeypatch):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {"preserve_home_battery": True}

    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["mode"] == "no_discharge_charge_allowed"

    result = asyncio.run(executor._stop_charging("Outside schedule"))

    assert result is True
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False


def test_scheduled_no_grid_import_passes_dynamic_start_param(fake_actions, monkeypatch):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {"no_grid_import": True}

    monkeypatch.setattr(
        ev_planner,
        "discover_all_tesla_vehicles",
        AsyncMock(return_value=[{"vin": VIN, "source": "fleet_api"}]),
    )
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))

    executor = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["no_grid_import"] is True


def test_scheduled_tesla_start_targets_single_plugged_home_vehicle(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == second_vin
    assert params["vehicle_vin"] == second_vin


def test_scheduled_tesla_start_targets_all_plugged_home_vehicles(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())
    result = asyncio.run(executor._start_charging("Scheduled window"))

    assert result is True
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 2
    started_vins = {
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    }
    assert started_vins == {first_vin, second_vin}


def test_scheduled_coordinator_starts_second_tesla_when_first_already_charging(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 50,
    }

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def active_state(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == first_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_state)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 11, 30, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())
    from power_sync.automations.ev_ownership import claim_ev_ownership
    claim_ev_ownership(hass, _FakeConfigEntry(), first_vin, owner_mode="scheduled")
    coordinator._is_charging = True

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 0))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == second_vin
    assert params["vehicle_vin"] == second_vin


@pytest.mark.parametrize(('force_type', 'source', 'allowed'), [
    ('charge', 'optimizer', True), ('charge', 'user', False), ('discharge', 'optimizer', False),
])
def test_price_level_reaches_its_executor_during_only_optimizer_charge(monkeypatch, force_type, source, allowed):
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {"sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac"}
    monkeypatch.setitem(hass.data["power_sync"][entry.entry_id], f"force_{force_type}_state",
                        {"active": True, "source": source, "scope": "optimizer"})
    evaluate = AsyncMock(return_value={})
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: SimpleNamespace(
        evaluate_all_vehicles=evaluate, _vehicle_states={},
    ))
    scheduled = AsyncMock()
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", scheduled)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    coordinator._active_modes = ["Scheduled"]
    asyncio.run(coordinator.evaluate({}, 5.0))
    if allowed:
        evaluate.assert_awaited_once_with(5.0)
    else:
        evaluate.assert_not_awaited()
    scheduled.assert_not_called()
    assert coordinator._active_modes == ["Scheduled"]


def test_coordinator_does_not_report_price_level_after_smart_schedule_rejects_start(
    monkeypatch,
    fake_actions,
):
    """A rejected Price-Level intent must not become coordinator ownership."""
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass(price_settings={"opportunity_price_cents": 10})
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="smart_schedule")

    async def price_level_decision(self, vehicle_vin, current_price_cents):
        if current_price_cents <= 10:
            return True, "Cheap price", "price_level_opportunity"
        return False, "Price above threshold", ""

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        price_level_decision,
    )

    price_level = ev_planner.PriceLevelChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    stop_spy = AsyncMock(return_value=False)
    monkeypatch.setattr(coordinator, "_stop_charging", stop_spy)

    previous_price_executor = ev_planner.get_price_level_executor()
    previous_scheduled_executor = ev_planner.get_scheduled_charging_executor()
    try:
        ev_planner.set_price_level_executor(price_level)
        ev_planner.set_scheduled_charging_executor(None)

        asyncio.run(coordinator.evaluate({}, 5))
        cheap_state = coordinator.get_state()

        asyncio.run(coordinator.evaluate({}, 50))
        high_state = coordinator.get_state()
    finally:
        ev_planner.set_price_level_executor(previous_price_executor)
        ev_planner.set_scheduled_charging_executor(previous_scheduled_executor)

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 0
    assert cheap_state["is_charging"] is False
    assert cheap_state["active_modes"] == []
    assert high_state["is_charging"] is False
    assert high_state["active_modes"] == []
    stop_spy.assert_not_awaited()
    assert ev_ownership.get_active_ev_owner_mode(hass, entry, VIN) == "smart_schedule"


def test_coordinator_does_not_stop_price_level_session_twice_after_release(
    monkeypatch,
    fake_actions,
):
    """Price-Level owns its per-VIN stop; the coordinator must not stop again."""
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    hass = _FakeHass(price_settings={"opportunity_price_cents": 10})
    entry = _FakeConfigEntry()

    async def price_level_decision(self, vehicle_vin, current_price_cents):
        if current_price_cents <= 10:
            return True, "Cheap price", "price_level_opportunity"
        return False, "Price above threshold", ""

    async def stop_and_release(*args, **kwargs):
        ev_ownership.release_ev_ownership(
            hass,
            entry,
            VIN,
            reason=kwargs.get("stop_reason"),
            command="stop",
        )
        return True

    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(
        side_effect=stop_and_release
    )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        price_level_decision,
    )

    price_level = ev_planner.PriceLevelChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    coordinator_stop = AsyncMock(return_value=True)
    monkeypatch.setattr(coordinator, "_stop_charging", coordinator_stop)

    previous_price_executor = ev_planner.get_price_level_executor()
    previous_scheduled_executor = ev_planner.get_scheduled_charging_executor()
    try:
        ev_planner.set_price_level_executor(price_level)
        ev_planner.set_scheduled_charging_executor(None)

        asyncio.run(coordinator.evaluate({}, 5))
        cheap_state = coordinator.get_state()
        assert cheap_state["is_charging"] is True
        assert cheap_state["active_modes"] == ["Price-Level"]

        asyncio.run(coordinator.evaluate({}, 50))
        high_state = coordinator.get_state()
    finally:
        ev_planner.set_price_level_executor(previous_price_executor)
        ev_planner.set_scheduled_charging_executor(previous_scheduled_executor)

    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 1
    coordinator_stop.assert_not_awaited()
    assert ev_ownership.get_active_ev_owner_mode(hass, entry, VIN) is None
    assert high_state["is_charging"] is False
    assert high_state["active_modes"] == []


def test_price_level_preserve_home_battery_waits_without_optimizer(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass(price_settings={"enabled": True, "preserve_home_battery": True})

    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "Cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is False
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert not hass.data["power_sync"]["entry-1"].get("scheduled_ev_preserve_state", {}).get("active")
    state = executor._get_or_create_vehicle_state("generic_ev")
    assert state.last_decision == "waiting"
    assert state.start_cooldown_until == 0


def test_scheduled_does_not_yield_an_ambiguous_default_loadpoint(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def actively_charging(*args, **kwargs):
        return True

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        ev_ownership.DEFAULT_VEHICLE_ID,
    )[1]
    assert lease is None


def test_scheduled_yields_to_active_second_tesla_outside_window(monkeypatch, fake_actions):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    _set_external_policy(hass, first_vin, second_vin)
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (None, first_vin, second_vin)
        return "home"

    async def actively_charging(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", actively_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    assert ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        first_vin,
    ) == (None, None)
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        second_vin,
    )[1]
    assert lease["owner"] == "external"


def test_unspecified_ev_location_prefers_home_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _FakeHass(
        states={
            "device_tracker.tesla_flinn_location": "not_home",
            "binary_sensor.tesla_yf88_located_at_home": "on",
        }
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "device_tracker.tesla_flinn_location": SimpleNamespace(
                entity_id="device_tracker.tesla_flinn_location",
                device_id="device-1",
            ),
            "binary_sensor.tesla_yf88_located_at_home": SimpleNamespace(
                entity_id="binary_sensor.tesla_yf88_located_at_home",
                device_id="device-2",
            ),
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert asyncio.run(ev_planner.get_ev_location(hass, _FakeConfigEntry())) == "home"
    assert (
        asyncio.run(
            ev_planner.get_ev_location(hass, _FakeConfigEntry(), vehicle_vin=first_vin)
        )
        == "not_home"
    )


def test_specific_tesla_unavailable_location_is_not_permissive_unknown(monkeypatch):
    """A known tracker outage after reload must not authorize Tesla commands."""
    vehicle_vin = "LRWYTEST000000001"
    hass = _FakeHass(
        states={"device_tracker.w3rt1e_location": "unavailable"}
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", vehicle_vin)},
            )
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "device_tracker.w3rt1e_location": SimpleNamespace(
                entity_id="device_tracker.w3rt1e_location",
                device_id="device-1",
            )
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.get_ev_location(
                hass,
                _FakeConfigEntry(),
                vehicle_vin=vehicle_vin,
            )
        )
        == "unavailable"
    )


def test_unspecified_ev_plug_state_checks_later_home_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _FakeHass(
        states={
            "binary_sensor.tesla_flinn_charge_cable": "off",
            "binary_sensor.tesla_yf88_charge_cable": "on",
        }
    )
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            "binary_sensor.tesla_flinn_charge_cable": SimpleNamespace(
                entity_id="binary_sensor.tesla_flinn_charge_cable",
                device_id="device-1",
            ),
            "binary_sensor.tesla_yf88_charge_cable": SimpleNamespace(
                entity_id="binary_sensor.tesla_yf88_charge_cable",
                device_id="device-2",
            ),
        }
    )
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry())) is True
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry(), vehicle_vin=first_vin)
        )
        is False
    )
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, _FakeConfigEntry(), vehicle_vin=second_vin)
        )
        is True
    )


def _paired_ble_plug_hass(
    states: dict[str, str],
    first_vin: str,
    second_vin: str,
) -> _FakeHass:
    hass = _FakeHass(states=states)
    hass.device_registry = SimpleNamespace(
        devices={
            "device-1": SimpleNamespace(
                id="device-1",
                identifiers={("tesla_fleet", first_vin)},
            ),
            "device-2": SimpleNamespace(
                id="device-2",
                identifiers={("tesla_fleet", second_vin)},
            ),
        }
    )
    hass.entity_registry = SimpleNamespace(
        entities={
            entity_id: SimpleNamespace(
                entity_id=entity_id,
                device_id=("device-1" if "flinn" in entity_id else "device-2"),
            )
            for entity_id in states
            if entity_id.endswith("_charge_cable")
        }
    )
    return hass


def _paired_ble_plug_entry(first_vin: str, second_vin: str):
    return SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "tesla_flinn,tesla_yf88",
            "tesla_ble_vehicle_mapping": (
                f"{first_vin}=tesla_flinn,{second_vin}=tesla_yf88"
            ),
        },
    )


def test_mapped_ble_plug_state_wins_over_stale_fleet_row(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_yf88_charge_flap": "on",
            "binary_sensor.tesla_yf88_charge_cable": "off",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


def test_unavailable_mapped_ble_falls_back_to_fleet_plug_state(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_yf88_charge_flap": "unavailable",
            "sensor.tesla_yf88_charging_state": "unavailable",
            "switch.tesla_yf88_charger": "unavailable",
            "binary_sensor.tesla_yf88_charge_cable": "on",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


def test_mapped_ble_plug_state_does_not_borrow_another_vehicle(monkeypatch):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    hass = _paired_ble_plug_hass(
        {
            "binary_sensor.tesla_flinn_charge_flap": "off",
            "binary_sensor.tesla_yf88_charge_flap": "on",
            "binary_sensor.tesla_flinn_charge_cable": "off",
            "binary_sensor.tesla_yf88_charge_cable": "off",
        },
        first_vin,
        second_vin,
    )
    entry = _paired_ble_plug_entry(first_vin, second_vin)
    monkeypatch.setattr(_ha_dr, "async_get", lambda _hass: _hass.device_registry)

    assert (
        asyncio.run(ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=first_vin))
        is False
    )
    assert (
        asyncio.run(
            ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin=second_vin)
        )
        is True
    )


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('settling', [True, False])
def test_scheduled_guard_distinguishes_own_unconfirmed_stop(monkeypatch, backend, physical, settling):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    _set_external_policy(hass, physical)
    lease = {'owner': 'external', 'owner_mode': 'external', 'observed': True}
    if settling:
        lease['stop_settling'] = True
    leases = {physical: lease}
    monkeypatch.setitem(hass.data['power_sync'][entry.entry_id], 'ev_ownership', leases)
    active = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, 'is_ev_actively_charging', active)
    monkeypatch.setattr(ev_planner, '_get_active_dynamic_ev_mode', lambda *_: None)
    result = asyncio.run(ev_planner._find_external_scheduled_charging_vehicle(hass, entry))
    assert result == (None, False, "awaiting vehicle confirmation of PowerSync's Stop"
                      if settling else 'external owns the active loadpoint')
    assert leases[physical] is lease
    active.assert_not_awaited()


def test_external_scheduled_guard_does_not_report_away_vehicle_when_home_vehicle_seen(
    monkeypatch,
    fake_actions,
):
    first_vin = "XP7YHCEL7TB811704"
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    hass = _FakeHass()

    async def two_vehicles(*args, **kwargs):
        return [
            {"vin": first_vin, "name": "Tesla_Flinn"},
            {"vin": second_vin, "name": "Tesla_YF88"},
        ]

    async def location(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (first_vin, second_vin)
        return "home" if vehicle_vin == second_vin else "not_home"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", two_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", location)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))

    vehicle_vin, can_stop, reason = asyncio.run(
        ev_planner._find_external_scheduled_charging_vehicle(hass, _FakeConfigEntry())
    )

    assert vehicle_vin is None
    assert can_stop is False
    assert reason == "no active external scheduled session"


def test_scheduled_external_owner_is_retained_while_tesla_state_is_stale(
    monkeypatch,
    fake_actions,
):
    second_vin = "5YJTEST0000000301"
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    _set_external_policy(hass, second_vin)
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def one_vehicle(*args, **kwargs):
        return [{"vin": second_vin, "name": "Tesla_YF88"}]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (None, second_vin)
        return "home"

    async def still_reports_charging(_hass, _entry, vehicle_vin=None):
        return vehicle_vin == second_vin

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", still_reports_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(
        hass,
        _FakeConfigEntry(),
        second_vin,
    )[1]
    assert lease["owner"] == "external"


def test_scheduled_leaves_solar_surplus_owned_session_alone(
    monkeypatch,
    fake_actions,
):
    fake_actions._dynamic_ev_state = {
        "entry-1": {
            VIN: {
                "active": True,
                "params": {
                    "dynamic_mode": "solar_surplus",
                    "owner_mode": "solar_surplus",
                },
            }
        }
    }
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    active_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_probe)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    active_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert scheduled.get_state()["last_decision"] == "waiting"


def test_scheduled_does_not_stop_external_charging_when_vehicle_away(
    monkeypatch,
    fake_actions,
):
    fake_actions._dynamic_ev_state = {}
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "scheduled_charging"
    ] = {
        "enabled": True,
        "start_time": "11:00",
        "end_time": "14:00",
        "max_price_cents": 35,
    }

    async def away(*args, **kwargs):
        return "not_home"

    async def actively_charging(*args, **kwargs):
        return True

    active_probe = AsyncMock(side_effect=actively_charging)
    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", active_probe)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 27, 15, 8, tzinfo=timezone.utc),
    )

    previous_executor = ev_planner.get_scheduled_charging_executor()
    previous_price_executor = ev_planner.get_price_level_executor()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, _FakeConfigEntry())
    coordinator = ev_planner.EVChargingModeCoordinator(hass, _FakeConfigEntry())

    try:
        ev_planner.set_scheduled_charging_executor(scheduled)
        ev_planner.set_price_level_executor(None)

        asyncio.run(coordinator.evaluate({}, 33))
    finally:
        ev_planner.set_scheduled_charging_executor(previous_executor)
        ev_planner.set_price_level_executor(previous_price_executor)

    active_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert scheduled.get_state()["last_decision"] == "away"


def test_scheduled_time_window_excludes_end_boundary(monkeypatch):
    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())

    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 21, 15, 0, tzinfo=timezone.utc),
    )

    assert executor._is_in_time_window("11:00", "15:00") is False


def test_scheduled_overnight_time_window_excludes_end_boundary(monkeypatch):
    executor = ev_planner.ScheduledChargingExecutor(_FakeHass(), _FakeConfigEntry())

    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 5, 21, 6, 0, tzinfo=timezone.utc),
    )

    assert executor._is_in_time_window("22:00", "06:00") is False


def test_auto_schedule_sigenergy_start_uses_modbus_backend(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.20",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="tesla",
        max_charge_amps=30,
    )
    state = ev_planner.AutoScheduleState(vehicle_id="sigenergy_charger")

    asyncio.run(executor._start_charging("sigenergy_charger", settings, state, "grid_opportunistic"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.20"
    assert params["sigenergy_charger_slave_id"] == 1
    assert params["target_battery_charge_kw"] == 0


@pytest.mark.parametrize("backend,physical_id", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("selected,profile_id", [("tank", "shared_ev_profile_a"), ("tesla", "shared_ev_profile_b")])
def test_auto_schedule_shared_profile_keeps_logical_attribution(
    monkeypatch, fake_actions, backend, physical_id, selected, profile_id,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SharedEntry(_FakeConfigEntry):
        options = {
            "generic_charger_enabled": backend == "generic",
            "sigenergy_charger_enabled": backend == "sigenergy",
            "sigenergy_charger_type": "evac",
            "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
            "shared_loadpoint_profile_a_name": "Tank",
            "shared_loadpoint_profile_a_state": "tank",
            "shared_loadpoint_profile_b_name": "Tesla",
            "shared_loadpoint_profile_b_state": "tesla",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(states={"sensor.connected_vehicle": selected}),
        SharedEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=profile_id,
        charger_type=backend,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=profile_id)

    assert asyncio.run(
        executor._start_charging(profile_id, settings, state, "grid_opportunistic")
    ) is True

    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == physical_id
    assert params["vehicle_vin"] == physical_id
    assert params["logical_vehicle_id"] == profile_id
    assert params["active_logical_vehicle_id"] == profile_id
    assert params["shared_loadpoint_binding"] is True


def test_auto_schedule_blank_charger_type_uses_configured_sigenergy(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.21",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="",
        max_charge_amps=30,
    )
    state = ev_planner.AutoScheduleState(vehicle_id="sigenergy_charger")

    asyncio.run(executor._start_charging("sigenergy_charger", settings, state, "grid_opportunistic"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "sigenergy_charger"
    assert params["vehicle_vin"] == "sigenergy_charger"
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.21"


def test_auto_schedule_rate_update_blank_charger_type_uses_configured_sigenergy(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.22",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 1,
            "sigenergy_charger_type": "evac",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVAC",
        charger_type="",
        min_charge_amps=5,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )

    assert len(set_amps_calls) == 1
    vehicle_id, amps, params = set_amps_calls[0]
    assert vehicle_id == "sigenergy_charger"
    assert amps == 16
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_host"] == "192.0.2.22"


def test_auto_schedule_rate_update_skips_sigenergy_evdc(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.23",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVDC",
        charger_type="",
        min_charge_amps=6,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )
    assert set_amps_calls == []


def test_auto_schedule_rate_update_uses_configured_sigenergy_evdc_rate_entity(
    monkeypatch,
    fake_actions,
):
    set_amps_calls = []

    async def set_vehicle_amps(hass, entry, vehicle_id, amps, params):
        set_amps_calls.append((vehicle_id, amps, params))
        return True

    fake_actions._set_vehicle_amps = set_vehicle_amps
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    class SigenergyEntry(_FakeConfigEntry):
        options = {
            "sigenergy_charger_enabled": True,
            "sigenergy_charger_host": "192.0.2.24",
            "sigenergy_charger_port": 502,
            "sigenergy_charger_slave_id": 2,
            "sigenergy_charger_type": "evdc",
            "sigenergy_charger_charge_power_limit_entity": "number.evdc_charge_limit",
        }

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        SigenergyEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id="sigenergy_charger",
        display_name="Sigenergy EVDC",
        charger_type="",
        min_charge_amps=6,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )

    assert asyncio.run(
        executor._set_vehicle_charge_rate("sigenergy_charger", 3680, settings)
    )

    assert len(set_amps_calls) == 1
    vehicle_id, amps, params = set_amps_calls[0]
    assert vehicle_id == "sigenergy_charger"
    assert amps == 16
    assert params["charger_type"] == "sigenergy"
    assert params["sigenergy_charger_type"] == "evdc"
    assert params["supports_rate_control"] is True
    assert params["solar_control_strategy"] == "dynamic_rate"
    assert params["sigenergy_charger_charge_power_limit_entity"] == "number.evdc_charge_limit"


def test_price_level_ocpp_start_uses_detected_hacs_prefix(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def wants_charge(self, current_price_cents):
        return True, "Opportunity", "price_level_opportunity"

    class OcppEntry(_FakeConfigEntry):
        options = {"ocpp_enabled": True}

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision",
        wants_charge,
    )

    hass = _FakeHass(
        states={
            "switch.charger_charge_control": "off",
            "sensor.charger_status_connector": "Finishing",
        }
    )
    executor = ev_planner.PriceLevelChargingExecutor(hass, OcppEntry())
    results = asyncio.run(executor.evaluate_all_vehicles(10))

    assert "ocpp_charger" in results
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "ocpp_charger"
    assert params["vehicle_vin"] == "ocpp_charger"
    assert params["charger_type"] == "ocpp"
    assert params["ocpp_charger_id"] == "charger"


def test_auto_schedule_start_allows_solar_surplus_takeover(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        charger_type="generic",
        charger_switch_entity="switch.garage_ev",
        charger_amps_entity="number.garage_ev_current",
        charger_status_entity="sensor.garage_ev_status",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["owner_mode"] == "smart_schedule"
    assert params["dynamic_mode"] == "battery_target"
    assert params["allow_ownership_takeover"] is True


@pytest.mark.parametrize(
    "preserve_home_battery",
    [False, True],
)
def test_auto_schedule_keeps_future_plan_without_preserving_for_away_vehicle(
    monkeypatch,
    fake_actions,
    preserve_home_battery,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    start = now.replace(hour=23)
    end = start.replace(hour=23, minute=30)
    plan_calls = []

    class FuturePlanner:
        async def plan_charging(self, **kwargs):
            plan_calls.append(kwargs)
            return ev_planner.ChargingPlan(
                vehicle_id=kwargs["vehicle_id"],
                current_soc=kwargs["current_soc"],
                target_soc=kwargs["target_soc"],
                target_time=(
                    kwargs["target_time"].isoformat()
                    if kwargs["target_time"]
                    else None
                ),
                energy_needed_kwh=12.0,
                windows=[
                    ev_planner.PlannedChargingWindow(
                        start_time=start.isoformat(),
                        end_time=end.isoformat(),
                        source="grid_offpeak",
                        estimated_power_kw=7.0,
                        estimated_energy_kwh=3.5,
                        price_cents_kwh=10.0,
                        reason="target_deadline",
                    )
                ],
                estimated_grid_kwh=3.5,
            )

        async def should_charge_now(self, *args, **kwargs):
            raise AssertionError("away vehicle must not reach charge decision")

    async def away(*args, **kwargs):
        return "not_home"

    async def plugged_in(*args, **kwargs):
        raise AssertionError("away vehicle should return before plug check")

    async def vehicle_soc(self, vehicle_id):
        return 40

    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", AsyncMock())
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=FuturePlanner(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_time="07:00",
        preserve_home_battery=preserve_home_battery,
    )

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 75,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 0,
            },
            current_price_cents=20,
        )
    )

    state = executor.get_state(VIN)
    assert state.last_decision == "away"
    assert state.current_plan is not None
    assert state.current_plan.energy_needed_kwh == 12.0
    assert plan_calls[0]["current_soc"] == 40
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state.get("active", False) is False
    assert preserve_state.get("source") in (None, "smart_schedule")


def test_auto_schedule_clears_legacy_future_preserve_while_vehicle_away(
    monkeypatch,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "smart_schedule",
        "reason": "future EV demand while unavailable: Model 3",
    }
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        preserve_home_battery=True,
    )
    executor._settings[VIN] = settings
    state = executor.get_state(VIN)
    state.last_decision = "away"
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    executor._sync_inactive_smart_schedule_preserve_intent()

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["reason"] == "no active Smart Schedule charging"


def test_auto_schedule_yields_to_untracked_tesla_while_waiting(monkeypatch, fake_actions):
    now = datetime.now()
    ha_now = now.replace(tzinfo=timezone.utc)
    stop_reason = "Cheapest charging window starts later"
    physical_probe = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def vehicle_soc(self, vehicle_id):
        return 55

    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: ha_now)

    hass = _FakeHass()
    _set_external_policy(hass, VIN)
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(
            return_value=(False, stop_reason, "grid_offpeak")
        )
    )
    executor = ev_planner.AutoScheduleExecutor(hass, _FakeConfigEntry(), planner)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=80,
    )
    executor._settings[VIN] = settings
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=55,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=10.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=(now + timedelta(hours=1)).isoformat(),
                end_time=(now + timedelta(hours=2)).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=7.0,
                price_cents_kwh=0.0,
                reason="cheapest_window",
            )
        ],
    )
    state.last_plan_update = now

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 100,
                "solar_power": 0,
                "load_power": 10000,
                "grid_power": 10000,
            },
            current_price_cents=47.3,
        )
    )

    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert state.last_decision == "waiting"
    physical_probe.assert_awaited_once_with(
        hass,
        executor.config_entry,
        vehicle_vin=VIN,
    )
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    lease = ev_ownership.get_ev_ownership(hass, executor.config_entry, VIN)[1]
    assert lease["owner"] == "external"


def test_auto_schedule_stop_uses_targeted_smart_schedule_owner_guard(monkeypatch):
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        charger_type="tesla",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)
    state.curtailment_override_active = True
    guarded_stop = AsyncMock(return_value=True)
    restore = AsyncMock()
    monkeypatch.setattr(ev_planner, "_stop_coordinated_charging", guarded_stop)
    monkeypatch.setattr(executor, "_restore_curtailment", restore)

    assert asyncio.run(
        executor._stop_charging(
            VIN,
            settings,
            state,
            reason="Surplus 1.9kW < min 3.5kW",
        )
    ) is True
    guarded_stop.assert_awaited_once()
    assert guarded_stop.await_args.kwargs["expected_owner_mode"] == "smart_schedule"
    assert guarded_stop.await_args.kwargs["vehicle_vin"] == VIN
    assert guarded_stop.await_args.kwargs["stop_untracked"] is False
    assert (
        guarded_stop.await_args.kwargs["reason"]
        == "Surplus 1.9kW < min 3.5kW"
    )
    assert state.is_charging is False
    restore.assert_awaited_once_with(state)


def test_auto_schedule_failed_stop_preserves_local_state(monkeypatch):
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, charger_type="tesla")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)
    state.curtailment_override_active = True
    monkeypatch.setattr(
        ev_planner,
        "_stop_coordinated_charging",
        AsyncMock(return_value=False),
    )
    restore = AsyncMock()
    monkeypatch.setattr(executor, "_restore_curtailment", restore)

    assert asyncio.run(executor._stop_charging(VIN, settings, state)) is False
    assert state.is_charging is True
    restore.assert_not_awaited()


@pytest.mark.parametrize(
    ("owner_mode", "physical_charging", "expect_stop", "expect_probe"),
    [
        ("smart_schedule_grid_offpeak", True, True, True),
        ("manual", True, False, False),
        ("solar_surplus", True, False, False),
        ("external", True, False, False),
        (None, True, True, True),
        (None, False, False, True),
    ],
)
def test_auto_schedule_external_stop_respects_owner_and_physical_state(
    monkeypatch,
    fake_actions,
    owner_mode,
    physical_charging,
    expect_stop,
    expect_probe,
):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    if owner_mode == "external":
        _set_external_policy(hass, VIN)
    if owner_mode is not None:
        ev_ownership.claim_ev_ownership(
            hass,
            entry,
            VIN,
            owner="external" if owner_mode == "external" else "powersync",
            owner_mode=owner_mode,
        )
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=physical_charging)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    stopped = asyncio.run(
        executor._stop_external_charging_if_needed(
            VIN,
            ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN),
            executor.get_state(VIN),
            "Waiting for planned window",
        )
    )

    assert stopped is expect_stop
    assert physical_probe.await_count == int(expect_probe)
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == int(expect_stop)
    if not expect_stop:
        assert executor._last_external_smart_schedule_stops == {}


def test_auto_schedule_external_stop_requires_specific_tesla_loadpoint(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id="_default",
        charger_type="generic",
    )

    stopped = asyncio.run(
        executor._stop_external_charging_if_needed(
            "_default",
            settings,
            executor.get_state("_default"),
            "Waiting for planned window",
        )
    )

    assert stopped is False
    physical_probe.assert_not_awaited()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


@pytest.mark.parametrize("managed,stop_result,decision", [
    (False, False, "waiting"), (True, False, "charging"), (True, True, "stopped"),
])
def test_auto_schedule_battery_floor_reconciles_external_charging(monkeypatch, managed, stop_result, decision):
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone(timedelta(hours=10)))

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 60

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._stop_charging = AsyncMock(return_value=stop_result)
    executor._stop_external_charging_if_needed = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        target_soc=80,
        consume_battery_level=25,
        stop_at_battery_floor=True,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.is_charging = managed
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    executor._settings[VIN] = settings
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 24,
                "solar_power": 4000,
                "load_power": 3000,
                "grid_power": 16000,
            },
            current_price_cents=0,
        )
    )

    reason = "Battery 24% at consume floor 25% (stop at floor enabled)"
    if managed:
        executor._stop_charging.assert_awaited_once()
        executor._stop_external_charging_if_needed.assert_not_awaited()
    else:
        executor._stop_charging.assert_not_awaited()
        executor._stop_external_charging_if_needed.assert_awaited_once()
    assert state.last_decision == decision
    if managed and not stop_result:
        assert state.is_charging
        assert state.last_decision_reason == reason + "; stop unconfirmed, retry scheduled"
    else:
        assert state.last_decision_reason == reason


@pytest.mark.parametrize("backend,vehicle", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("home_soc,price,blocked,expected", [
    (36, 20, False, True), (35, 20, False, False), (30, 20, False, False),
    (35, 50, False, None), (35, 20, True, None), (35, 20, False, "replan"),
])
def test_smart_grid_after_floor_uses_normal_grid_permission(
    monkeypatch, fake_actions, backend, vehicle, home_soc, price, blocked, expected,
):
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f"{backend}_charger_enabled": True, "sigenergy_charger_type": "evac"}
    hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = SimpleNamespace(
        _enabled=False, _hardware_reserve_ratio=lambda: 0.35,
    )
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _: blocked)
    if expected == "replan":
        monkeypatch.setattr(planner, "_standalone_battery_budget", lambda _floor: (0., 5., True))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, "_get_vehicle_soc", AsyncMock(return_value=60))
    monkeypatch.setattr(executor, "_get_current_price", AsyncMock(return_value=price))
    monkeypatch.setattr(fake_actions, "_record_automated_shared_loadpoint_decision", Mock(), raising=False)
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=vehicle, enabled=True, charger_type=backend, target_soc=80,
        priority=ev_planner.ChargingPriority.COST_OPTIMIZED, max_grid_price_cents=35,
        limit_grid_import=True, consume_battery_level=25, stop_at_battery_floor=False,
    )
    executor._settings[vehicle] = settings
    state = executor.get_state(vehicle)
    state.last_plan_update = now.replace(tzinfo=None)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=vehicle, current_soc=60, target_soc=80, energy_needed_kwh=12,
        target_time=(now + timedelta(hours=2)).isoformat(),
        windows=[ev_planner.PlannedChargingWindow(
            start_time=(now - timedelta(minutes=5)).isoformat(),
            end_time=(now + timedelta(minutes=10)).isoformat(),
            source="home_battery" if expected == "replan" else "grid_cheap",
            estimated_power_kw=4.8, estimated_energy_kwh=1.2,
            price_cents_kwh=20, reason="planned grid window",
        )],
    )
    state.current_plan.standalone_no_grid = True
    asyncio.run(executor._evaluate_vehicle(vehicle, settings, {
        "battery_soc": home_soc, "solar_power": 0, "load_power": 500, "grid_power": 500,
    }, current_price_cents=price))
    if expected == "replan":
        fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
        assert state.last_plan_update is None
        assert state.last_decision == "waiting"
    elif expected is None:
        fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    else:
        fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
        start = fake_actions._action_start_ev_charging_dynamic.await_args
        assert start is not None and start.args[2]["no_grid_import"] is expected


@pytest.mark.parametrize("backend,vehicle", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("day,deadline", [(3, True), (5, True), (6, False)])
@pytest.mark.parametrize("source,starts", [("cheapest", True), ("solar_battery", False)])
def test_canonical_smart_floor_and_grid_rule_reach_dispatch(
    monkeypatch, fake_actions, backend, vehicle, day, deadline, source, starts,
):
    now = datetime(2026, 7, 20 + day, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f"{backend}_charger_enabled": True, "sigenergy_charger_type": "evac"}
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _: False)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, "_get_vehicle_soc", AsyncMock(return_value=60))
    monkeypatch.setattr(fake_actions, "_record_automated_shared_loadpoint_decision", Mock(), raising=False)
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "vehicle_id": vehicle, "enabled": True, "target_soc": 80, "charger_type": backend,
        "priority": "cost_optimized", "departure_priorities": {"3": "solar_only", "5": "solar_only"},
        "consume_battery_level": 35, "max_grid_price_cents": 35,
        "charge_from": source, "home_battery_floor": 35 if source == "solar_battery" else 0,
    })
    state = executor.get_state(vehicle)
    state.last_plan_update = now.replace(tzinfo=None)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=vehicle, current_soc=60, target_soc=80, energy_needed_kwh=12,
        target_time=(now + timedelta(hours=2)).isoformat() if deadline else None,
        windows=[ev_planner.PlannedChargingWindow(
            start_time=(now - timedelta(minutes=5)).isoformat(),
            end_time=(now + timedelta(minutes=10)).isoformat(), source="grid_cheap",
            estimated_power_kw=4.8, estimated_energy_kwh=1.2,
            price_cents_kwh=20, reason="planned grid window",
        )],
    )
    state.current_plan.standalone_no_grid = source == "solar_battery"
    asyncio.run(executor._evaluate_vehicle(vehicle, settings, {
        "battery_soc": 30, "solar_power": 0, "load_power": 500, "grid_power": 500,
    }, current_price_cents=20))
    if starts:
        fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
        call = fake_actions._action_start_ev_charging_dynamic.await_args
        assert call is not None and not call.args[2]["no_grid_import"]
    else:
        fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
        assert "consume floor 35%" in state.last_decision_reason


def test_auto_schedule_owned_stop_suppression_is_per_vehicle(
    monkeypatch,
    fake_actions,
):
    second_vin = "5YJTEST0000000301"
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    for vehicle_id in (VIN, second_vin):
        ev_ownership.claim_ev_ownership(
            hass,
            entry,
            vehicle_id,
            owner_mode="smart_schedule",
        )
    reason = "Waiting for planned window"

    async def run_stops():
        for vehicle_id in (VIN, VIN, second_vin):
            await executor._stop_external_charging_if_needed(
                vehicle_id,
                ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=vehicle_id),
                executor.get_state(vehicle_id),
                reason,
            )

    asyncio.run(run_stops())

    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 2
    assert physical_probe.await_count == 2
    stopped_ids = [
        call.args[2]["vehicle_id"]
        for call in fake_actions._action_stop_ev_charging_dynamic.await_args_list
    ]
    assert stopped_ids == [VIN, second_vin]


def test_auto_schedule_failed_owned_stop_is_not_suppressed(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=False)
    physical_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", physical_probe)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, SimpleNamespace())
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ev_ownership.claim_ev_ownership(
        hass,
        entry,
        VIN,
        owner_mode="smart_schedule",
    )
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=VIN)
    state = executor.get_state(VIN)

    async def run_stops():
        return [
            await executor._stop_external_charging_if_needed(
                VIN,
                settings,
                state,
                "Waiting for planned window",
            )
            for _ in range(2)
        ]

    assert asyncio.run(run_stops()) == [False, False]
    assert fake_actions._action_stop_ev_charging_dynamic.await_count == 2
    assert physical_probe.await_count == 2
    assert executor._last_external_smart_schedule_stops == {}


def test_auto_schedule_clears_stale_plan_when_away_vehicle_reaches_target(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)

    async def away(*args, **kwargs):
        return "not_home"

    async def vehicle_soc(self, vehicle_id):
        return 82

    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "smart_schedule",
        "reason": "future EV demand while unavailable: Model 3",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_time="07:00",
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    asyncio.run(
        executor.evaluate(
            {
                "battery_soc": 75,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 0,
            },
            current_price_cents=20,
        )
    )

    assert state.last_decision == "away"
    assert state.current_plan is None
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"


def test_auto_schedule_forecast_refresh_updates_plan_without_charger_commands(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)
    plan_calls = []

    class ForecastPlanner:
        async def plan_charging(self, **kwargs):
            plan_calls.append(kwargs)
            return ev_planner.ChargingPlan(
                vehicle_id=kwargs["vehicle_id"],
                current_soc=kwargs["current_soc"],
                target_soc=kwargs["target_soc"],
                target_time=None,
                energy_needed_kwh=10.0,
                windows=[
                    ev_planner.PlannedChargingWindow(
                        start_time=now.replace(hour=23).isoformat(),
                        end_time=now.replace(hour=23, minute=30).isoformat(),
                        source="grid_offpeak",
                        estimated_power_kw=7.0,
                        estimated_energy_kwh=3.5,
                        price_cents_kwh=10.0,
                        reason="target_deadline",
                    )
                ],
                estimated_grid_kwh=3.5,
            )

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 45

    start_charging = AsyncMock()
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=ForecastPlanner(),
    )
    executor._settings[VIN] = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        departure_time="07:00",
    )

    asyncio.run(executor.refresh_optimizer_forecast_plans(current_price_cents=20))

    state = executor.get_state(VIN)
    assert state.current_plan is not None
    assert state.last_decision == "forecast_ready"
    assert plan_calls[0]["current_soc"] == 45
    start_charging.assert_not_awaited()


def test_auto_schedule_preserve_does_not_overwrite_price_level_intent(
    monkeypatch,
    fake_actions,
):
    now = datetime(2026, 5, 27, 15, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(ev_planner.dt_util, "now", lambda *args, **kwargs: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "price_level_charging",
        "reason": "cheap price",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    state = executor.get_state(VIN)
    state.last_decision = "away"
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=12.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.replace(hour=23).isoformat(),
                end_time=now.replace(hour=23, minute=30).isoformat(),
                source="grid_offpeak",
                estimated_power_kw=7.0,
                estimated_energy_kwh=3.5,
                price_cents_kwh=10.0,
                reason="target_deadline",
            )
        ],
    )

    executor._sync_inactive_smart_schedule_preserve_intent()
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"
    assert preserve_state["reason"] == "cheap price"

    state.current_plan = None
    executor._sync_inactive_smart_schedule_preserve_intent()
    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"


def test_auto_schedule_active_preserve_sets_optimizer_intent():
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        preserve_home_battery=True,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)

    executor._sync_active_charging_preserve_intent(
        VIN,
        True,
        state,
        "Smart Schedule charging",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["mode"] == "no_discharge_charge_allowed"
    assert preserve_state["reason"] == "Smart Schedule charging"


def test_auto_schedule_active_preserve_waits_for_all_vehicles_before_clear():
    hass = _FakeHass()
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(preserve_home_battery=True)
    first = ev_planner.AutoScheduleState(vehicle_id="ev-1", is_charging=True)
    second = ev_planner.AutoScheduleState(vehicle_id="ev-2", is_charging=True)

    executor._sync_active_charging_preserve_intent(
        "ev-1",
        True,
        first,
        "first vehicle charging",
    )
    executor._sync_active_charging_preserve_intent(
        "ev-2",
        True,
        second,
        "second vehicle charging",
    )

    first.is_charging = False
    executor._sync_active_charging_preserve_intent(
        "ev-1",
        True,
        first,
        "first vehicle stopped",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "smart_schedule"
    assert preserve_state["reason"] == "second vehicle charging"

    second.is_charging = False
    executor._sync_active_charging_preserve_intent(
        "ev-2",
        True,
        second,
        "all smart schedule charging stopped",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is False
    assert preserve_state["source"] == "smart_schedule"


def test_auto_schedule_active_preserve_does_not_overwrite_other_ev_mode():
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"] = {
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "price_level_charging",
        "reason": "cheap price",
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(preserve_home_battery=True)
    state = ev_planner.AutoScheduleState(vehicle_id=VIN, is_charging=True)

    executor._sync_active_charging_preserve_intent(
        VIN,
        True,
        state,
        "Smart Schedule charging",
    )

    preserve_state = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve_state["active"] is True
    assert preserve_state["source"] == "price_level_charging"
    assert preserve_state["reason"] == "cheap price"


def test_auto_schedule_grid_start_uses_optimizer_battery_target(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["home_power_settings"] = {
        "phase_type": "single",
        "max_grid_import_amps": 80,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=14700, max_discharge_w=10000)
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["dynamic_mode"] == "battery_target"
    assert params["target_battery_charge_kw"] == 14.7
    assert params["max_battery_charge_rate_kw"] == 14.7
    assert params["max_inverter_kw"] == 10.0
    assert "max_grid_import_kw" not in params  # Resolved against live settings at execution.


def test_auto_schedule_grid_start_prefers_tesla_site_meter_limit(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._resolve_max_grid_import_kw = AsyncMock(return_value=16.1)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["home_power_settings"] = {
        "phase_type": "single",
        "max_grid_import_amps": 80,
        "default_voltage": 240,
    }
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=14700, max_discharge_w=10000)
    )
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(executor._start_charging(VIN, settings, state, "grid_offpeak"))

    fake_actions._resolve_max_grid_import_kw.assert_not_awaited()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert "max_grid_import_kw" not in params  # Hardware and site caps resolve at execution.


def test_auto_schedule_solar_start_ignores_legacy_home_battery_minimum(monkeypatch, fake_actions):
    start_calls: list[str] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    async def start_charging(self, vehicle_id, settings, state, source, force_max_rate=False):
        start_calls.append(source)
        state.is_charging = True

    class SolarPlanner:
        async def should_charge_now(self, **kwargs):
            assert kwargs["min_battery_soc"] == 45
            return True, "solar surplus available", "solar_surplus"

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {}
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SolarPlanner(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        min_battery_to_start=45,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 39,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=0,
        )
    )

    assert start_calls == ["solar_surplus"]
    assert state.last_decision == "started"


@pytest.mark.parametrize(
    ("limit_grid_import", "demand_blocked", "expected_start"),
    ((False, False, True), (True, False, False), (False, True, False)),
)
def test_time_critical_solar_window_falls_back_to_grid_only_when_permitted(
    monkeypatch,
    limit_grid_import,
    demand_blocked,
    expected_start,
):
    """A forecast-solar deadline must not become solar-only after the forecast fails."""
    start_calls: list[tuple[str, bool]] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    async def start_charging(
        self, vehicle_id, settings, state, source, force_max_rate=False
    ):
        start_calls.append((source, force_max_rate))
        state.is_charging = True
        return True

    class DeadlineSolarPlanner:
        async def should_charge_now(self, **kwargs):
            return True, "In planned solar_surplus window (0c)", "solar_surplus"

        def _is_grid_charging_blocked_at(self, when):
            return demand_blocked

    now = datetime(2026, 9, 16, 14, 30, tzinfo=timezone.utc)
    local_now = now.replace(tzinfo=None)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {}
    executor = ev_planner.AutoScheduleExecutor(
        hass, _FakeConfigEntry(), planner=DeadlineSolarPlanner()
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        priority=ev_planner.ChargingPriority.TIME_CRITICAL,
        limit_grid_import=limit_grid_import,
    )
    state = executor.get_state(VIN)
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=VIN,
        current_soc=40,
        target_soc=80,
        target_time=(local_now + timedelta(minutes=30)).isoformat(),
        energy_needed_kwh=5.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=(local_now - timedelta(minutes=13)).isoformat(),
                end_time=(local_now + timedelta(minutes=30)).isoformat(),
                source="solar_surplus",
                estimated_power_kw=7.0,
                estimated_energy_kwh=5.0,
                price_cents_kwh=0.0,
                reason="target_deadline",
            )
        ],
    )
    state.last_plan_update = local_now

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 90,
                "solar_power": 0,
                "load_power": 1000,
                "grid_power": 1000,
            },
            current_price_cents=31,
        )
    )

    if expected_start:
        assert start_calls == [("grid_deadline_fallback", True)]
        assert state.last_decision == "started"
        assert "permitted grid fallback" in state.last_decision_reason
    else:
        assert start_calls == []
        assert state.last_decision == "waiting"


@pytest.mark.parametrize(
    ("priority", "demand_blocked", "expected_start"),
    (
        (ev_planner.ChargingPriority.TIME_CRITICAL, False, True),
        (ev_planner.ChargingPriority.SOLAR_ONLY, False, True),
        (ev_planner.ChargingPriority.TIME_CRITICAL, True, False),
    ),
)
def test_auto_schedule_free_grid_overrides_priority_without_forcing_max_rate(
    monkeypatch,
    priority,
    demand_blocked,
    expected_start,
):
    actions_module = importlib.import_module("power_sync.automations.actions")
    actions_module._smart_schedule_effective_authorizations.clear()
    start_calls: list[tuple[str, bool]] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 71

    async def start_charging(
        self,
        vehicle_id,
        settings,
        state,
        source,
        force_max_rate=False,
    ):
        start_calls.append((source, force_max_rate))
        state.is_charging = True
        return True

    class FreeGridPlanner:
        async def should_charge_now(self, **kwargs):
            return True, "Free grid power (0.0c/kWh)", "grid_free"

        def _is_grid_charging_blocked_at(self, when):
            return demand_blocked

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor,
        "_get_vehicle_soc",
        vehicle_soc,
    )
    monkeypatch.setattr(
        ev_planner.AutoScheduleExecutor,
        "_start_charging",
        start_charging,
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=FreeGridPlanner(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="TESSY",
        target_soc=80,
        priority=priority,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 82,
                "solar_power": 1100,
                "load_power": 1800,
                "grid_power": 13000,
            },
            current_price_cents=0,
        )
    )

    assert start_calls == ([("grid_free", False)] if expected_start else [])
    assert state.last_decision == ("started" if expected_start else "waiting")
    authorization = actions_module._smart_schedule_effective_authorizations[
        "entry-1"
    ][VIN]
    assert authorization["allowed"] is expected_start
    assert authorization["source"] == "grid_free"


@pytest.mark.parametrize(
    ("active_owner_mode", "selected_source", "restore_curtailment"),
    (
        ("smart_schedule", "solar_surplus", False),
        ("smart_schedule_solar_surplus", "grid_offpeak", True),
    ),
)
def test_auto_schedule_switches_active_controller_when_source_family_changes(
    monkeypatch,
    active_owner_mode,
    selected_source,
    restore_curtailment,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    class TransitionPlanner:
        async def should_charge_now(self, **kwargs):
            return True, f"{selected_source} selected", selected_source

        def _is_grid_charging_blocked_at(self, when):
            return False

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {
            "owner": "powersync",
            "owner_mode": active_owner_mode,
        }
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=TransitionPlanner(),
    )
    executor._start_charging = AsyncMock(return_value=True)
    executor._restore_curtailment = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 80,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=0,
        )
    )

    executor._start_charging.assert_awaited_once()
    assert (
        executor._start_charging.await_args.args[3]
        == selected_source
    )
    assert executor._restore_curtailment.await_count == int(restore_curtailment)
    assert state.last_decision == "switched"


@pytest.mark.parametrize(
    (
        "active_owner_mode",
        "selected_source",
        "release_previous_owner",
        "expected_is_charging",
        "expected_decision",
        "expected_restore_count",
    ),
    (
        (
            "smart_schedule",
            "solar_surplus",
            False,
            True,
            "charging",
            1,
        ),
        (
            "smart_schedule",
            "solar_surplus",
            True,
            False,
            "waiting",
            1,
        ),
        (
            "smart_schedule_solar_surplus",
            "grid_offpeak",
            False,
            True,
            "charging",
            0,
        ),
        (
            "smart_schedule_solar_surplus",
            "grid_offpeak",
            True,
            False,
            "waiting",
            1,
        ),
    ),
)
def test_auto_schedule_reconciles_failed_source_family_switch(
    monkeypatch,
    active_owner_mode,
    selected_source,
    release_previous_owner,
    expected_is_charging,
    expected_decision,
    expected_restore_count,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    class TransitionPlanner:
        async def should_charge_now(self, **kwargs):
            return True, f"{selected_source} selected", selected_source

        def _is_grid_charging_blocked_at(self, when):
            return False

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    ownership = {
        VIN: {
            "owner": "powersync",
            "owner_mode": active_owner_mode,
        }
    }
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = ownership

    async def fail_switch(*args, **kwargs):
        if release_previous_owner:
            ownership.clear()
        return False

    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=TransitionPlanner(),
    )
    executor._start_charging = AsyncMock(side_effect=fail_switch)
    executor._restore_curtailment = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 80,
                "solar_power": 7000,
                "load_power": 1000,
                "grid_power": -1000,
            },
            current_price_cents=0,
        )
    )

    assert state.is_charging is expected_is_charging
    assert state.last_decision == expected_decision
    assert executor._restore_curtailment.await_count == expected_restore_count


@pytest.mark.parametrize(
    (
        "schedule_vehicle_id",
        "resolved_vehicle_id",
        "owner_mode",
        "expected_stop_count",
    ),
    (
        (VIN, VIN, "smart_schedule_solar_surplus", 0),
        ("1", "ble_tesla_flinn", "smart_schedule_solar_surplus", 0),
        (VIN, VIN, None, 1),
    ),
)
def test_auto_schedule_active_solar_session_delegates_low_surplus_stop(
    monkeypatch,
    schedule_vehicle_id,
    resolved_vehicle_id,
    owner_mode,
    expected_stop_count,
):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 73

    class SolarPlanner:
        async def should_charge_now(self, **kwargs):
            assert kwargs["current_surplus_kw"] == pytest.approx(3.0)
            return True, "planned solar window", "solar_surplus"

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    if owner_mode is not None:
        hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
            resolved_vehicle_id: {
                "owner": "powersync",
                "owner_mode": owner_mode,
            }
        }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SolarPlanner(),
    )
    executor._resolve_vehicle_vin = lambda vehicle_id: resolved_vehicle_id
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=schedule_vehicle_id,
        display_name="Model 3",
        phases=3,
        voltage=230,
        min_charge_amps=5,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=schedule_vehicle_id)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    state.is_charging = True
    executor._state[schedule_vehicle_id] = state

    asyncio.run(
        executor._evaluate_vehicle(
            schedule_vehicle_id,
            settings,
            {
                "battery_soc": 100,
                "solar_power": 7700,
                "load_power": 4700,
                "grid_power": -2970,
            },
            current_price_cents=0,
        )
    )

    assert executor._stop_charging.await_count == expected_stop_count
    assert state.last_decision == (
        "charging"
        if owner_mode == "smart_schedule_solar_surplus"
        else "stopped"
    )


def test_auto_schedule_solar_with_parallel_enabled_ignores_legacy_start_floor(monkeypatch, fake_actions):
    start_calls: list[str] = []

    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def vehicle_soc(self, vehicle_id):
        return 40

    async def start_charging(self, vehicle_id, settings, state, source, force_max_rate=False):
        start_calls.append(source)
        state.is_charging = True

    class SolarPlanner:
        async def should_charge_now(self, **kwargs):
            return True, "solar surplus available", "solar_surplus"

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_get_vehicle_soc", vehicle_soc)
    monkeypatch.setattr(ev_planner.AutoScheduleExecutor, "_start_charging", start_charging)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {
        "allow_parallel_charging": True,
        "max_battery_charge_rate_kw": 3.0,
    }
    executor = ev_planner.AutoScheduleExecutor(
        hass,
        _FakeConfigEntry(),
        planner=SolarPlanner(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        target_soc=80,
        min_battery_to_start=45,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner.datetime.now()
    executor._state[VIN] = state

    asyncio.run(
        executor._evaluate_vehicle(
            VIN,
            settings,
            {
                "battery_soc": 40,
                "solar_power": 10000,
                "load_power": 1000,
                "grid_power": -4000,
            },
            current_price_cents=0,
        )
    )

    assert start_calls == ["solar_surplus"]
    assert state.last_decision == "started"
    assert state.last_decision_reason == "solar surplus available"


def test_auto_schedule_deadline_uses_vehicle_max_amps(monkeypatch, fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=24,
        min_charge_amps=5,
        limit_grid_import=False,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    asyncio.run(
        executor._start_charging(
            VIN,
            settings,
            state,
            "grid_deadline",
            force_max_rate=True,
        )
    )

    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["max_charge_amps"] == 24
    assert params["start_amps"] == 24
    assert "fixed_charge_amps" not in params
    assert params["allow_stale_entity_max_override"] is False


def test_auto_schedule_deadline_preserves_lower_active_tesla_limit(
    monkeypatch,
    fake_actions,
    caplog,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._resolve_effective_charger_capability = AsyncMock(
        return_value={
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 15,
            "max_charge_amps_source": "active_charger",
            "voltage": 230,
            "phases": 1,
        }
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=32,
        limit_grid_import=False,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    with caplog.at_level("WARNING"):
        assert asyncio.run(
            executor._start_charging(
                VIN,
                settings,
                state,
                "grid_deadline",
                force_max_rate=True,
            )
        ) is True

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["max_charge_amps"] == 15
    assert params["start_amps"] == 15
    assert "fixed_charge_amps" not in params
    assert "configured for 32A" in caplog.text
    assert "reports a 15A limit" in caplog.text


def test_auto_schedule_deadline_preserves_exact_wall_connector_override(
    monkeypatch,
    fake_actions,
):
    """Deadline mode must retain the guarded stale BLE max override."""
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    executor._resolve_effective_charger_capability = AsyncMock(
        return_value={
            "association_known": True,
            "capability_known": True,
            "max_charge_amps": 32,
            "max_charge_amps_source": "active_wall_connector_vehicle",
            "voltage": 230,
            "phases": 1,
            "allow_stale_entity_max_override": True,
            "prefer_vin_scoped_current_control": True,
        }
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=32,
        limit_grid_import=False,
    )
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)

    assert asyncio.run(
        executor._start_charging(
            VIN,
            settings,
            state,
            "grid_deadline",
            force_max_rate=True,
        )
    ) is True

    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["configured_max_charge_amps"] == 32
    assert params["max_charge_amps"] == 32
    assert params["start_amps"] == 32
    assert "fixed_charge_amps" not in params
    assert params["allow_stale_entity_max_override"] is True
    assert params["prefer_vin_scoped_current_control"] is True


def test_auto_schedule_unconfirmed_tesla_start_replans_and_uses_backoff(
    monkeypatch,
    fake_actions,
):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=False)
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )

    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(vehicle_id=VIN, display_name="Model 3")
    state = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state.current_plan = object()
    state.current_window = object()

    assert asyncio.run(
        executor._start_charging(VIN, settings, state, "grid_deadline")
    ) is False
    params = fake_actions._action_start_ev_charging_dynamic.await_args.args[2]
    assert params["require_physical_start_confirmation"] is True
    assert state.is_charging is False
    assert state.current_plan is None
    assert state.current_window is None
    assert executor._start_failure_state[VIN][0] == 1

    assert asyncio.run(
        executor._start_charging(VIN, settings, state, "grid_deadline")
    ) is False
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1


def test_auto_schedule_coalesces_same_vehicle_start_but_not_other_vehicle(
    monkeypatch,
    fake_actions,
):
    vin_b = "5YJTEST00000000B2"
    entered = {VIN: asyncio.Event(), vin_b: asyncio.Event()}
    release = asyncio.Event()

    async def pending_start(_hass, _entry, params, context=None):
        entered[params["vehicle_vin"]].set()
        await release.wait()
        return False

    fake_actions._action_start_ev_charging_dynamic = AsyncMock(
        side_effect=pending_start
    )
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: SimpleNamespace(weekday=lambda: 0),
    )
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings_a = ev_planner.AutoScheduleSettings(vehicle_id=VIN)
    settings_b = ev_planner.AutoScheduleSettings(vehicle_id=vin_b)
    state_a = ev_planner.AutoScheduleState(vehicle_id=VIN)
    state_b = ev_planner.AutoScheduleState(vehicle_id=vin_b)

    async def run_scenario():
        first_a = asyncio.create_task(
            executor._start_charging(
                VIN,
                settings_a,
                state_a,
                "grid_deadline",
            )
        )
        await entered[VIN].wait()

        duplicate_a = await executor._start_charging(
            VIN,
            settings_a,
            state_a,
            "grid_deadline",
        )
        first_b = asyncio.create_task(
            executor._start_charging(
                vin_b,
                settings_b,
                state_b,
                "grid_deadline",
            )
        )
        await entered[vin_b].wait()
        release.set()
        return duplicate_a, await first_a, await first_b

    duplicate_a, first_a, first_b = asyncio.run(run_scenario())

    assert duplicate_a is False
    assert first_a is False
    assert first_b is False
    assert [
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    ] == [VIN, vin_b]


def test_auto_schedule_rate_update_is_blocked_when_vehicle_moved_away(
    monkeypatch,
    fake_actions,
):
    fake_actions._set_vehicle_amps = AsyncMock(return_value=True)

    async def away_location(*args, **kwargs):
        return "remote_charger"

    monkeypatch.setattr(ev_planner, "get_ev_location", away_location)
    executor = ev_planner.AutoScheduleExecutor(
        _FakeHass(),
        _FakeConfigEntry(),
        planner=SimpleNamespace(),
    )
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=VIN,
        display_name="Model 3",
        max_charge_amps=24,
        min_charge_amps=5,
    )

    result = asyncio.run(
        executor._set_vehicle_charge_rate(
            VIN,
            4600,
            settings,
        )
    )

    assert result is False
    fake_actions._set_vehicle_amps.assert_not_awaited()


def test_price_level_stop_uses_entry_binding_not_stale_vehicle_entities(fake_actions):
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["automation_store"]._data[
        "vehicle_charging_configs"
    ] = [{
        "vehicle_id": "generic_ev",
        "charger_type": "generic",
        "charger_switch_entity": "input_boolean.old_ev",
        "charger_amps_entity": "number.old_ev_current",
        "charger_status_entity": "sensor.old_ev_status",
    }]

    executor = ev_planner.PriceLevelChargingExecutor(hass, _PriceLevelGenericEntry())
    result = asyncio.run(executor._stop_charging("Price above threshold", vehicle_vin="generic_ev"))

    assert result is True
    fake_actions._action_stop_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_stop_ev_charging_dynamic.await_args.args
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] == "generic_ev"
    assert params["charger_type"] == "generic"
    assert params["charger_switch_entity"] == "switch.garage_ev"
    assert params["charger_amps_entity"] == "number.garage_ev_current"
    assert params["charger_status_entity"] == "sensor.garage_ev_status"
    assert params["stop_untracked"] is True


def test_price_level_stop_blocks_manual_owned_dynamic_stop(fake_actions):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.claim_ev_ownership(hass, entry, VIN, owner_mode="manual")

    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    result = asyncio.run(executor._stop_charging("Price above threshold", vehicle_vin=VIN))

    assert result is False
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()


def test_price_level_leaves_ownership_lease_session_alone(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not stop an owned session")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["ev_ownership"] = {
        VIN: {"owner": "powersync", "owner_mode": "manual"}
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "waiting"
    assert "manual mode owns" in state.last_decision_reason


def test_price_level_zaptec_start_is_blocked_by_manual_owner(fake_actions):
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    class ZaptecEntry(_FakeConfigEntry):
        options = {
            "zaptec_standalone_enabled": True,
            "zaptec_username": "user@example.com",
            "zaptec_charger_id": "charger-1",
        }

    client = SimpleNamespace(resume_charging=AsyncMock(return_value=True))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"].update(
        {
            "zaptec_client": client,
            "ev_ownership": {
                "zaptec_standalone": {
                    "owner": "powersync",
                    "owner_mode": "manual",
                }
            },
        }
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, ZaptecEntry())

    result = asyncio.run(
        executor._start_charging(
            "price_level_recovery",
            "cheap price",
            vehicle_vin="zaptec_standalone",
        )
    )

    assert result is False
    client.resume_charging.assert_not_awaited()
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["zaptec_standalone"]
    assert last_command["command"] == "start_price_level_recovery"
    assert last_command["success"] is False
    assert "manual already owns" in last_command["reason"]


def test_price_level_start_respects_manual_stop_hold(fake_actions):
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    hass = _FakeHass()
    entry = _FakeConfigEntry()
    ev_ownership.record_manual_stop_hold(
        hass,
        entry,
        "generic_ev",
        reason="Manual stop from mobile",
    )

    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    result = asyncio.run(
        executor._start_charging(
            "price_level_opportunity",
            "cheap price",
            vehicle_vin="generic_ev",
        )
    )

    assert result is False
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
    state = executor._get_or_create_vehicle_state("generic_ev")
    assert state.last_decision == "waiting"
    assert "Manual stop hold active" in state.last_decision_reason


def test_price_level_disabled_does_not_stop_unowned_charging(monkeypatch, fake_actions):
    fake_actions._dynamic_ev_state = {}

    async def disabled_decision(self, vehicle_vin, current_price_cents):
        return False, "Price-level charging is disabled", ""

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("disabled price-level charging must be passive")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        disabled_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(enabled=False), _FakeConfigEntry()
    )
    asyncio.run(executor.evaluate_all_vehicles(50))

    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "disabled"
    assert state.last_decision_reason == "Price-level charging is disabled"


def test_generic_plug_detection_allows_missing_status_entity():
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_generic_plug_detection_uses_connector_fallback():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "sensor.garage_ev_status": "Available",
        "sensor.evse_status_connector": "Preparing",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_generic_plug_detection_blocks_available_without_connector():
    hass = _FakeHass()
    hass.states = _FakeStates({"sensor.garage_ev_status": "Available"})
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is False


@pytest.mark.parametrize("status", ["not_plugged_in", "unplugged"])
def test_generic_plug_detection_blocks_explicit_disconnected_status(status):
    hass = _FakeHass()
    hass.states = _FakeStates({"sensor.garage_ev_status": status})
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is False


def test_sigenergy_plug_detection_wins_before_ocpp_false(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_enabled": True,
            "ocpp_enabled": True,
        },
    )

    async def sigenergy_plugged(config_entry, hass=None):
        assert config_entry is entry
        return True

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_plugged,
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="sigenergy_charger")
    ) is True


def test_sigenergy_plug_detection_can_report_unplugged(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates()
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={"sigenergy_charger_enabled": True},
    )

    async def sigenergy_unplugged(config_entry, hass=None):
        return False

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_unplugged,
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="sigenergy_charger")
    ) is False


def test_disconnected_sigenergy_does_not_block_any_vehicle_fallback(monkeypatch):
    hass = _FakeHass()
    hass.states = _FakeStates({
        "sensor.garage_ev_status": "Available",
        "sensor.evse_status_connector": "Preparing",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "sigenergy_charger_enabled": True,
            "generic_charger_enabled": True,
            "generic_charger_status_entity": "sensor.garage_ev_status",
        },
    )

    async def sigenergy_unplugged(config_entry, hass=None):
        return False

    monkeypatch.setattr(
        ev_planner,
        "_read_sigenergy_charger_plugged_state",
        sigenergy_unplugged,
    )

    assert asyncio.run(ev_planner.is_ev_plugged_in(hass, entry)) is True


def test_tesla_ble_plug_detection_ignores_off_charger_switch():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_slater_status": "off",
        "switch.ble_slater_charger": "off",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_slater",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="ble_ble_slater")
    ) is False
    assert asyncio.run(
        ev_planner.get_ev_location(hass, entry, vehicle_vin="ble_ble_slater")
    ) == "unknown"


def test_tesla_ble_plug_detection_uses_charge_flap():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_phoenix_status": "off",
        "switch.ble_phoenix_charger": "off",
        "binary_sensor.ble_phoenix_charge_flap": "on",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_phoenix",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(hass, entry, vehicle_vin="ble_ble_phoenix")
    ) is True
    assert asyncio.run(
        ev_planner.get_ev_location(hass, entry, vehicle_vin="ble_ble_phoenix")
    ) == "home"


def test_tesla_ble_disconnected_state_overrides_open_charge_flap():
    hass = _FakeHass()
    hass.states = _FakeStates({
        "binary_sensor.ble_phoenix_status": "on",
        "switch.ble_phoenix_charger": "off",
        "binary_sensor.ble_phoenix_charge_flap": "on",
        "sensor.ble_phoenix_charging_state": "Disconnected",
        "sensor.ble_phoenix_charge_power": "0",
    })
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "ble_phoenix",
        },
    )

    assert asyncio.run(
        ev_planner.is_ev_plugged_in(
            hass,
            entry,
            vehicle_vin="ble_ble_phoenix",
        )
    ) is False


def test_enabled_price_level_yields_to_external_high_price_charging(
    monkeypatch, fake_actions
):
    fake_actions._dynamic_ev_state = {}

    async def high_price_decision(self, vehicle_vin, current_price_cents):
        return False, "Price above threshold", ""

    async def is_charging(*args, **kwargs):
        return True

    stop_charging = AsyncMock(return_value=True)

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", is_charging)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        high_price_decision,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        stop_charging,
    )

    hass = _FakeHass()
    _set_external_policy(hass, VIN)
    entry = _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    asyncio.run(executor.evaluate_all_vehicles(50))

    stop_charging.assert_not_awaited()
    state = executor._get_or_create_vehicle_state(VIN)
    assert state.last_decision == "external"
    ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")
    assert ev_ownership.get_ev_ownership(hass, entry, VIN)[1]["owner"] == "external"


@pytest.mark.parametrize("tracked_session", (False, True))
def test_enabled_price_level_leaves_away_vehicle_charging_alone(
    monkeypatch, fake_actions, tracked_session
):
    fake_actions._dynamic_ev_state = {}

    async def away(*args, **kwargs):
        return "work"

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("price-level must not probe or stop an away vehicle")

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _one_vehicle)
    monkeypatch.setattr(ev_planner, "get_ev_location", away)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", fail_if_called)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_stop_charging",
        fail_if_called,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), _FakeConfigEntry())
    state = executor._get_or_create_vehicle_state(VIN)
    state.is_charging = tracked_session
    state.charging_mode = "price_level_opportunity" if tracked_session else ""
    executor.apply_preserve_home_battery = AsyncMock()
    asyncio.run(executor.evaluate_all_vehicles(50))

    assert state.last_decision == "away"
    assert state.last_decision_reason == "Vehicle not at home (location: work)"


@pytest.mark.parametrize('profile', [None, 'generic_ev'])
def test_optimize_timing_waits_and_notifies_once_for_missing_soc(monkeypatch, profile):
    entry = _FakeConfigEntry()
    entry.options = {'price_level_timing': 'optimize_timing'}
    hass = _FakeHass(price_settings={'home_battery_minimum': 0})
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    read_soc = AsyncMock(return_value=None)
    monkeypatch.setattr(executor, '_get_ev_soc', read_soc)

    async def scenario():
        async def decide(price):
            if profile:
                return await executor.get_charging_decision_for_vehicle(profile, price)
            return await executor.get_charging_decision(price)

        assert not (await decide(40))[0]  # Ineligible even with legacy fallback.
        assert not hass.services.async_call.await_count
        for _ in range(2):
            should_charge, reason, _mode = await decide(25)
            assert not should_charge and 'EV SoC is unavailable' in reason
        assert hass.services.async_call.await_count == 1
        assert hass.services.async_call.await_args.args[:2] == ('persistent_notification', 'create')
        assert (await decide(0))[0]  # Existing free-grid decision stays intact.
        assert hass.services.async_call.await_count == 1
        read_soc.return_value = 20
        assert (await decide(25))[0]
        assert hass.services.async_call.await_args.args[:2] == ('persistent_notification', 'dismiss')

    asyncio.run(scenario())


def test_optimize_timing_missing_soc_does_not_stop_running_shared_price_session(monkeypatch):
    entry = _FakeConfigEntry()
    entry.options = {'price_level_timing': 'optimize_timing'}
    hass = _FakeHass(price_settings={'home_battery_minimum': 0})
    monkeypatch.setattr(ev_planner, '_selected_shared_coordinated_vehicle',
                        lambda *_: (True, 'shared_ev_profile_a'))
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, '_get_ev_soc', AsyncMock(return_value=None))
    active = executor._get_or_create_vehicle_state('shared_ev_profile_a')
    active.is_charging = True
    assert asyncio.run(executor.get_charging_decision(25))[0]
    hass.services.async_call.assert_not_awaited()


def test_unknown_soc_uses_recovery_price_fallback(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def unknown_soc(self, vehicle_vin=None):
        return None

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        unknown_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(25))

    assert should_charge is True
    assert mode == "price_level_recovery"
    assert "EV SOC unknown" in reason
    assert executor._state.last_decision == "wants_charge"


def test_full_soc_blocks_price_level_opportunity(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def full_soc(self, vehicle_vin=None):
        return 100

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        full_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(executor.get_charging_decision(1))

    assert should_charge is False
    assert mode == ""
    assert "already full" in reason
    assert executor._state.last_decision == "waiting"


def test_unknown_vehicle_soc_uses_recovery_price_fallback(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def unknown_soc(self, vehicle_vin=None):
        return None

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        unknown_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(
        executor.get_charging_decision_for_vehicle(VIN, 25)
    )

    state = executor._get_or_create_vehicle_state(VIN)
    assert should_charge is True
    assert mode == "price_level_recovery"
    assert "EV SOC unknown" in reason
    assert state.last_decision == "wants_charge"


def test_generic_price_level_disabled_decision_is_recorded(tmp_path):
    import importlib, json
    hass = _FakeHass(price_settings={'enabled': False})
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = await executor.get_charging_decision(25)
        await writer.close()
        assert result[0] is False
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['event'] == 'price_level_result' and row['reason'] == 'price_level_disabled'
    assert row['price_cents'] == 25 and row['should_charge'] is False


def test_generic_price_level_persists_actual_operands(monkeypatch, tmp_path):
    import importlib, json
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass = _FakeHass(price_settings={'recovery_soc': 40, 'recovery_price_cents': 30,
                                    'opportunity_price_cents': 10, 'home_battery_minimum': 0})
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor._get_ev_soc = AsyncMock(return_value=None)
    async def run():
        writer = importlib.import_module('power_sync.decision_diagnostics').AsyncDecisionWriter(tmp_path)
        writer.start()
        hass.data['power_sync']['entry-1']['decision_diagnostics'] = writer
        result = await executor.get_charging_decision(25)
        await writer.close()
        assert result[0] is True
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    row = next(row for row in rows if row['event'] == 'price_level_decision')
    assert row['ev_soc'] is None
    assert row['price_cents'] == 25 and row['should_charge'] is True


def test_price_policy_records_operands_and_outcome(monkeypatch):
    events = []
    class Observer:
        def emit(self, stream, event):
            events.append(event)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass = _FakeHass(price_settings={'recovery_soc': 40, 'recovery_price_cents': 30,
                                    'opportunity_price_cents': 10, 'home_battery_minimum': 0})
    hass.data['power_sync']['entry-1']['decision_diagnostics'] = Observer()
    executor = ev_planner.PriceLevelChargingExecutor(hass, _FakeConfigEntry())
    executor._get_ev_soc = AsyncMock(return_value=None)
    result = asyncio.run(executor.get_charging_decision_for_vehicle(VIN, 25))
    assert result[0] is True
    event = next(e for e in events if e['event'] == 'price_level_decision')
    assert event['price_cents'] == 25 and event['ev_soc'] is None
    assert event['recovery_price_cents'] == 30 and event['opportunity_price_cents'] == 10
    assert event['should_charge'] is True and event['owner_mode'] == 'price_level_recovery'


def _mixed_ble_config_entry():
    return SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )


def test_price_level_pairs_all_fleet_ble_aliases_and_preserves_partial_mapping(
    fake_actions,
):
    fleet_a = "5YJTEST0000000001"
    fleet_b = "5YJTEST0000000002"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_gateway,driveway_gateway",
            "tesla_ble_vehicle_mapping": (
                f"{fleet_a}=driveway_gateway,{fleet_b}=garage_gateway"
            ),
        },
    )
    vehicles = [
        {"vin": fleet_a, "source": "fleet_api"},
        {"vin": fleet_b, "source": "fleet_api"},
        {"vin": "ble_garage_gateway", "source": "tesla_ble"},
        {"vin": "ble_driveway_gateway", "source": "tesla_ble"},
    ]

    assert ev_planner._paired_ble_aliases_for_fleet_vins(
        _FakeHass(), entry, vehicles
    ) == {"ble_garage_gateway", "ble_driveway_gateway"}
    assert ev_planner._paired_ble_aliases_for_fleet_vins(
        _FakeHass(),
        entry,
        vehicles[:2] + [vehicles[2]],
    ) == {"ble_garage_gateway", "ble_driveway_gateway"}


def test_mixed_tesla_ble_unknown_soc_does_not_recovery_start_duplicate(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 59
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(7.8))

    assert results[VIN] == (False, "EV 59% >= 30%, price 7.8c > 5c", "")
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_mixed_tesla_ble_unknown_soc_uses_duplicate_guard_above_recovery_price(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 49
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(34.3))

    assert results[VIN] == (False, "EV 49% >= 30%, price 34.3c > 5c", "")
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()


def test_mixed_tesla_ble_unknown_soc_does_not_opportunity_start_duplicate(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 59
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 5,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(4.0))

    assert results[VIN] == (
        True,
        "Opportunity: EV 59%, price 4.0c <= 5c",
        "price_level_opportunity",
    )
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    assert fake_actions._action_start_ev_charging_dynamic.await_count == 1
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN


def test_mixed_tesla_ble_unknown_soc_does_not_stop_real_vehicle_after_start(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
            },
        ]

    async def at_home(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return "home"

    async def plugged_in(_hass, _entry, vehicle_vin=None):
        assert vehicle_vin in (VIN, ble_vin)
        return True

    async def mixed_soc(self, vehicle_vin=None):
        if vehicle_vin == VIN:
            return 20
        if vehicle_vin == ble_vin:
            return None
        raise AssertionError(f"Unexpected vehicle_vin {vehicle_vin!r}")

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner,
        "is_ev_actively_charging",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        mixed_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 30,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _mixed_ble_config_entry(),
    )

    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN] == (
        True,
        "Recovery: EV 20% < 30%, price 10.7c <= 30c",
        "price_level_recovery",
    )
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_planner.is_ev_actively_charging.assert_not_awaited()


def test_full_vehicle_soc_blocks_price_level_opportunity(monkeypatch):
    async def at_home(*args, **kwargs):
        return "home"

    async def plugged_in(*args, **kwargs):
        return True

    async def full_soc(self, vehicle_vin=None):
        return 100

    async def no_home_battery_limit(self):
        return None

    monkeypatch.setattr(ev_planner, "get_ev_location", at_home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_ev_soc",
        full_soc,
    )
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "_get_home_battery_soc",
        no_home_battery_limit,
    )

    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            price_settings={
                "recovery_soc": 40,
                "recovery_price_cents": 30,
                "opportunity_price_cents": 10,
                "home_battery_minimum": 0,
            }
        ),
        _FakeConfigEntry(),
    )

    should_charge, reason, mode = asyncio.run(
        executor.get_charging_decision_for_vehicle(VIN, 1)
    )

    state = executor._get_or_create_vehicle_state(VIN)
    assert should_charge is False
    assert mode == ""
    assert "already full" in reason
    assert state.last_decision == "waiting"


def test_price_level_generic_soc_uses_fallback_sensor():
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "generic_charger_enabled": True,
            "generic_charger_soc_entity": "sensor.primary_ev_soc",
            "generic_charger_soc_entity_2": "sensor.fallback_ev_soc",
        },
    )
    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            states={
                "sensor.primary_ev_soc": "unknown",
                "sensor.fallback_ev_soc": "68",
            },
            entries=[entry],
        ),
        entry,
    )

    assert asyncio.run(executor._get_ev_soc()) == 68


def test_standalone_evac_soc_in_policy_and_price_dispatch(monkeypatch, fake_actions):
    entry = _FakeConfigEntry()
    entry.options = {
        "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac",
        "sigenergy_charger_host": "192.0.2.10",
        "generic_charger_soc_entity": "sensor.evac_soc",
        "generic_charger_soc_entity_2": "sensor.evac_backup_soc",
    }
    hass = _FakeHass(
        price_settings={"home_battery_minimum": 0, "opportunity_price_cents": 10},
        states={"sensor.evac_soc": "100", "sensor.evac_backup_soc": "55"}, entries=[entry],
    )
    vehicle = "sigenergy_charger"
    smart = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(smart, "_resolve_effective_charger_capability", AsyncMock(return_value=None))
    monkeypatch.setattr(smart, "_regenerate_plan", AsyncMock())
    monkeypatch.setattr(price, "apply_preserve_home_battery", AsyncMock())
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[]))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def run():
        full = (await price.evaluate_all_vehicles(1))[vehicle]
        assert not full[0] and "already full" in full[1]
        fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
        assert await ev_planner.get_ev_battery_level(hass, entry, vehicle) == 100
        assert await smart._get_vehicle_soc(vehicle) == 100
        settings = ev_planner.AutoScheduleSettings(vehicle_id=vehicle, charger_type="sigenergy", target_soc=80)
        await smart._evaluate_vehicle(vehicle, settings, {}, 1)
        assert smart.get_state(vehicle).last_decision == "complete"
        smart._regenerate_plan.assert_not_awaited()
        fake_actions._action_start_ev_charging_dynamic.assert_not_awaited()
        for other, prior_fallback in ((VIN, 50), ("generic_ev", 50), ("shared_ev_profile_a", None)):
            assert await ev_planner.get_ev_battery_level(hass, entry, other) is None
            assert await smart._get_vehicle_soc(other) == prior_fallback
            assert await price._get_ev_soc(other) is None

        hass.states._states["sensor.evac_soc"].state = "unavailable"
        assert await smart._get_vehicle_soc(vehicle) == 55
        assert (await price.evaluate_all_vehicles(1))[vehicle][0]
        fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
        assert fake_actions._action_start_ev_charging_dynamic.await_args.args[2]["vehicle_id"] == vehicle

        hass.states._states["sensor.evac_backup_soc"].state = "unavailable"
        assert await ev_planner.get_ev_battery_level(hass, entry, vehicle) is None
        assert await smart._get_vehicle_soc(vehicle) is None  # Do not use cached 55 or guess 50.
        assert await price._get_ev_soc(vehicle) is None

    asyncio.run(run())


@pytest.mark.parametrize("transition", [
    "full", "replacement_owner", "retired_binding", "fallback", "both_unavailable", "full_during_evaluation",
    "full_after_policy",
])
def test_standalone_evac_smart_schedule_rechecks_adopted_window(monkeypatch, fake_actions, transition):
    from dataclasses import replace

    ownership = importlib.import_module("power_sync.automations.ev_ownership")

    now = datetime(2026, 11, 21, 12, 46, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now.replace(tzinfo=None))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_pricing, "get_current_export_price", lambda *_: 0)
    entry = _FakeConfigEntry()
    entry.options = {
        "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac",
        "sigenergy_charger_host": "charger.invalid",
        "generic_charger_soc_entity": "sensor.evac_soc",
        "generic_charger_soc_entity_2": "sensor.evac_backup_soc",
    }
    hass = _FakeHass(states={"sensor.evac_soc": "60", "sensor.evac_backup_soc": "60"}, entries=[entry])
    primary = hass.states._states["sensor.evac_soc"]

    async def plugged_in(*_args):
        if transition == "full_during_evaluation":
            primary.state = "85"
        return True

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    vehicle = "sigenergy_charger"
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _: False)
    if transition == "full_after_policy":
        decide = planner.should_charge_now

        async def after_policy(**kwargs):
            decision = await decide(**kwargs)
            assert decision[0]
            primary.state = "85"
            return decision

        monkeypatch.setattr(planner, "should_charge_now", after_policy)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, "_resolve_effective_charger_capability", AsyncMock(return_value=None))
    monkeypatch.setattr(fake_actions, "_record_automated_shared_loadpoint_decision", Mock(), raising=False)
    start = fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    stop = fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "vehicle_id": vehicle, "enabled": True, "target_soc": 80, "charger_type": "sigenergy",
        "priority": "cost_optimized", "charge_from": "cheapest", "max_grid_price_cents": 35,
    })
    state = executor.get_state(vehicle)
    window = ev_planner.PlannedChargingWindow(
        start_time=now.isoformat(), end_time=(now + timedelta(minutes=5)).isoformat(),
        source="grid_cheap", estimated_power_kw=3.68, estimated_energy_kwh=0.3,
        price_cents_kwh=20, reason="planned grid window",
    )

    async def run():
        # Inject an accepted optimizer slot, not a second solver. SoC lookup,
        # Smart policy, adopted-plan lookup, stop ownership and routing are real.
        adopted_at = now - timedelta(minutes=1)
        original_soc = await executor._get_vehicle_soc(vehicle)
        assert original_soc is not None and original_soc < settings.target_soc
        draft = state.current_plan = ev_planner.ChargingPlan(
            vehicle_id=vehicle, current_soc=original_soc, target_soc=80, energy_needed_kwh=12,
            target_time=(now + timedelta(hours=2)).isoformat(), windows=[],
        )
        state.last_plan_update = adopted_at.replace(tzinfo=None)
        adopted = replace(draft, windows=[window])
        hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = SimpleNamespace(
            _enabled=True, _current_schedule=SimpleNamespace(last_updated=adopted_at),
            _adopted_smart_handover={vehicle: {
                "schedule_updated": adopted_at, "input_plan": draft, "plan": adopted,
            }},
        )
        assert executor.get_execution_plan(vehicle, state) is adopted
        replacement = None
        if transition in {"full", "replacement_owner"}:
            primary.state = "85"
        if transition == "replacement_owner":
            state.is_charging = True  # Stale Smart bookkeeping from its prior session.
            ownership.claim_ev_ownership(hass, entry, vehicle, owner_mode="smart_schedule", session_id="old-smart")
            replacement = ownership.claim_ev_ownership(
                hass, entry, vehicle, owner_mode="manual_full_grid", session_id="new-manual",
            )
        if transition == "retired_binding":
            entry.options.update(sigenergy_charger_enabled=False, generic_charger_enabled=True)
        if transition in {"fallback", "both_unavailable"}:
            primary.state = "unavailable"
        if transition == "both_unavailable":
            hass.states._states["sensor.evac_backup_soc"].state = "unavailable"

        await executor._evaluate_vehicle(vehicle, settings, {
            "battery_soc": 80, "solar_power": 0, "load_power": 500, "grid_power": 500,
        }, current_price_cents=20)
        if transition == "fallback":
            start.assert_awaited_once()
            sent = start.await_args
            assert sent is not None
            params = sent.args[2]
            assert params["vehicle_id"] == vehicle
            assert params["owner_mode"] == "smart_schedule"
            assert params["_standalone_evac_soc_scope"] == (("sensor.evac_soc", "sensor.evac_backup_soc"), 80)
            assert state.current_window is window
            assert state.last_decision == "started"
        else:
            start.assert_not_awaited()
            assert executor.get_execution_plan(vehicle, state) is None
        stop.assert_not_awaited()
        if replacement is not None:
            assert ownership.get_ev_ownership(hass, entry, vehicle)[1] is replacement

    asyncio.run(run())


@pytest.mark.parametrize("unit,expected", [(None, 71), ("%", 71), ("percent", 71), ("kWh", 68)])
def test_generic_soc_rejects_non_percentage_units_and_uses_fallback(unit, expected):
    from power_sync.automations.generic_charger_soc import resolve_generic_charger_soc

    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_soc_entity": "sensor.primary_ev_soc",
        "generic_charger_soc_entity_2": "sensor.fallback_ev_soc",
    })
    hass = _FakeHass(states={"sensor.primary_ev_soc": "71", "sensor.fallback_ev_soc": "68"}, entries=[entry])
    if unit is not None:
        hass.states._states["sensor.primary_ev_soc"].attributes["unit_of_measurement"] = unit
    assert resolve_generic_charger_soc(hass, entry.options) == expected


def test_price_level_ble_soc_uses_vehicle_specific_charge_level_sensor():
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )
    executor = ev_planner.PriceLevelChargingExecutor(
        _FakeHass(
            states={"sensor.garage_garage_ble_gateway_charge_level": "20"},
            entries=[entry],
        ),
        entry,
    )

    assert asyncio.run(executor._get_ev_soc(ble_vin)) == 20


def test_mixed_tesla_ble_known_soc_does_not_start_shared_alias(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_garage_ble_gateway",
        },
    )
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {
                "vin": ble_vin,
                "name": "Tesla BLE (garage_garage_ble_gateway)",
                "source": "tesla_ble",
                "ble_prefix": "garage_garage_ble_gateway",
            },
        ]

    async def known_low_soc_decision(self, vehicle_vin, current_price_cents):
        return (
            True,
            "Recovery: EV 20% < 30%, price 10.7c <= 30c",
            "price_level_recovery",
        )

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        known_low_soc_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN][0] is True
    assert results[ble_vin] == (
        False,
        "Tesla BLE control path shares the configured charger with another "
        "Tesla vehicle; using the vehicle-specific decision",
        "",
    )
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    _hass, _entry, params = fake_actions._action_start_ev_charging_dynamic.await_args.args
    assert params["vehicle_vin"] == VIN


def test_mixed_tesla_ble_known_high_soc_does_not_stop_shared_session(
    monkeypatch,
    fake_actions,
):
    ble_vin = "ble_garage_garage_ble_gateway"
    entry = _mixed_ble_config_entry()
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {"vin": ble_vin, "name": "Shared BLE", "source": "tesla_ble"},
        ]

    async def divergent_known_soc_decision(self, vehicle_vin, current_price_cents):
        if vehicle_vin == VIN:
            return (
                True,
                "Recovery: EV 20% < 30%, price 10.7c <= 30c",
                "price_level_recovery",
            )
        return False, "EV 80% >= 30%, price 10.7c > 5c", ""

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        divergent_known_soc_decision,
    )
    monkeypatch.setattr(
        ev_planner,
        "is_ev_actively_charging",
        AsyncMock(return_value=True),
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(10.7))

    assert results[VIN][0] is True
    assert results[ble_vin][0] is False
    fake_actions._action_start_ev_charging_dynamic.assert_awaited_once()
    fake_actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    ev_planner.is_ev_actively_charging.assert_not_awaited()


def test_mixed_tesla_ble_keeps_second_configured_vehicle_actionable(
    monkeypatch,
    fake_actions,
):
    shared_ble_vin = "ble_garage_gateway"
    second_ble_vin = "ble_driveway_gateway"
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        options={
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "garage_gateway,driveway_gateway",
            "tesla_ble_vehicle_mapping": f"{VIN}=garage_gateway",
        },
    )
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(return_value=True)

    async def discovered_vehicles(*args, **kwargs):
        return [
            {"vin": VIN, "name": "TSL43", "source": "fleet_api"},
            {"vin": shared_ble_vin, "name": "Shared BLE", "source": "tesla_ble"},
            {"vin": second_ble_vin, "name": "Second BLE", "source": "tesla_ble"},
        ]

    async def charge_decision(self, vehicle_vin, current_price_cents):
        return True, "Opportunity: EV 20%, price 4.0c <= 5c", "price_level_opportunity"

    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", discovered_vehicles)
    monkeypatch.setattr(
        ev_planner.PriceLevelChargingExecutor,
        "get_charging_decision_for_vehicle",
        charge_decision,
    )

    executor = ev_planner.PriceLevelChargingExecutor(_FakeHass(), entry)
    results = asyncio.run(executor.evaluate_all_vehicles(4.0))

    assert results[shared_ble_vin][0] is False
    assert results[VIN][0] is True
    assert results[second_ble_vin][0] is True
    started_vins = {
        call.args[2]["vehicle_vin"]
        for call in fake_actions._action_start_ev_charging_dynamic.await_args_list
    }
    assert started_vins == {VIN, second_ble_vin}


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('running, battery_soc, permitted, owner_mode, expect_stop', [
    (False, None, True, None, False), (True, None, True, 'smart_schedule', False),
    (True, 0, True, 'smart_schedule', True), (True, None, False, 'smart_schedule', True),
    (True, None, True, 'smart_schedule_solar_surplus', True),
])
def test_smart_schedule_unknown_home_battery_preserves_only_allowed_charge(
    monkeypatch, backend, physical, running, battery_soc, permitted, owner_mode, expect_stop,
):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    if owner_mode:
        ownership = importlib.import_module('power_sync.automations.ev_ownership')
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner_mode)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(permitted, 'price decision', 'grid_offpeak')),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    start = AsyncMock(return_value=False)
    stop = AsyncMock(return_value=True)
    executor._start_charging = start
    executor._stop_charging = stop
    settings = executor.get_settings(physical)
    settings.enabled = True
    settings.consume_battery_level = 20
    settings.stop_at_battery_floor = True
    state = executor.get_state(physical)
    state.is_charging = running
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    live = {'battery_soc': battery_soc, 'solar_power': 1200, 'load_power': 1700, 'grid_power': 500}
    asyncio.run(executor._evaluate_vehicle(physical, settings, live, 18))
    start.assert_not_awaited()
    assert stop.await_count == int(expect_stop)
    if not running:
        assert state.last_decision_reason == 'Waiting for the home battery level (currently unknown)'
        planner.should_charge_now.assert_not_awaited()
    elif battery_soc is None:
        planner.should_charge_now.assert_awaited_once()
        assert planner.should_charge_now.await_args.kwargs['battery_soc'] is None


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('soc, running, expect_start', [(19, False, True), (20, False, True), (19, True, False)])
def test_smart_grid_ignores_battery_source_start_floor(
    monkeypatch, backend, physical, soc, running, expect_start,
):
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(True, 'grid decision', 'grid_offpeak')),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=True)
    settings = executor.get_settings(physical)
    settings.enabled = True
    settings.min_battery_to_start = 20
    state = executor.get_state(physical)
    state.is_charging = running
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    if running:
        lease = importlib.import_module('power_sync.automations.ev_ownership')
        lease.claim_ev_ownership(hass, entry, physical, owner_mode='smart_schedule')
    live = {'battery_soc': soc, 'solar_power': 1000, 'load_power': 2000, 'grid_power': 1000}
    asyncio.run(executor._evaluate_vehicle(physical, settings, live, 8))
    assert executor._start_charging.await_count == int(expect_start)
    executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('phase,counted', [
    ('boost', False), ('settling', False), ('refused', True),
    ('evac_handover_rate', False), ('smart_paid_source_shortfall', False),
])
def test_smart_start_cooldown_distinguishes_waiting_from_failure(monkeypatch, backend, physical, phase, counted):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime.now(timezone.utc))
    monkeypatch.setattr(actions, '_start_dynamic_lock', asyncio.Lock())
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {})
    if phase == 'boost':
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode='boost')
    elif phase == 'settling':
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode='external', owner='external', extra={
            'stop_settling': True,
            'stop_settling_expires_at': (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        })
    else:
        async def refuse(*_args):
            if phase != 'refused':
                actions._explain_start_refusal(phase)
            return False
        monkeypatch.setattr(actions, '_action_start_ev_charging_dynamic_locked', refuse)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=physical, charger_type=backend)
    state = executor.get_state(physical)

    async def scenario():
        assert not await executor._start_charging(physical, settings, state, 'grid_offpeak')
        assert (physical in executor._start_failure_state) == counted
        assert not state.is_charging
        hass.services.async_call.assert_not_awaited()
        if phase in ('evac_handover_rate', 'smart_paid_source_shortfall'):
            next_plan = AsyncMock(return_value=True)
            monkeypatch.setattr(actions, '_action_start_ev_charging_dynamic_locked', next_plan)
            assert await executor._start_charging(physical, settings, state, 'grid_offpeak')
            next_plan.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('shared,phase,expect_start', [
    (False, 'ended', True), (True, 'ended', True), (True, 'boost', False),
    (True, 'pending_stop', False), (True, 'missing_home_soc', False),
])
def test_smart_grid_rearms_only_after_boost_and_stop_settlement(monkeypatch, backend, physical, shared, phase, expect_start):
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    actions = importlib.import_module('power_sync.automations.actions')
    profile = 'shared_ev_profile_a' if shared else physical
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    hass = _FakeHass(states={'sensor.selected': 'a'})
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    selector_changed = now - timedelta(days=1)
    if shared:
        entry.options.update(
            shared_loadpoint_connected_vehicle_entity='sensor.selected',
            shared_loadpoint_profile_a_name='A', shared_loadpoint_profile_a_state='a',
            shared_loadpoint_profile_b_name='B', shared_loadpoint_profile_b_state='b',
        )
        selector = hass.states.get('sensor.selected')
        assert selector is not None
        selector.last_changed = selector_changed
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {})
    data: dict = hass.data['power_sync'][entry.entry_id]
    if phase in ('ended', 'boost'):
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode='boost', extra={'active_profile_id': profile})
        if phase == 'ended':
            ownership.release_ev_ownership(hass, entry, physical)
    if phase == 'pending_stop':
        data['_shared_stop_fences'] = {physical: {'status': 'unconfirmed'}}
    planner = SimpleNamespace(
        should_charge_now=AsyncMock(return_value=(True, 'eligible grid window', 'grid_offpeak')),
        _is_grid_charging_blocked_at=lambda *_: False,
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, target_soc=80)
    state = executor.get_state(profile)
    state.current_plan = draft = SimpleNamespace(windows=[], target_time=None)
    state.is_charging = True
    state.started_at = now - timedelta(hours=1)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    if shared:
        accepted = SimpleNamespace(windows=[SimpleNamespace(
            start_time=now.isoformat(), end_time=(now + timedelta(minutes=30)).isoformat(),
            source='grid_offpeak', estimated_power_kw=2.0, price_cents_kwh=8,
        )], target_time=None)
        data['optimization_coordinator'] = SimpleNamespace(
            _enabled=True, _current_schedule=SimpleNamespace(last_updated=now),
            _adopted_smart_handover={profile: dict(schedule_updated=now, input_plan=draft,
                plan=accepted, selector_changed=selector_changed)},
        )
    else:
        accepted = draft
    live = {'battery_soc': None if phase == 'missing_home_soc' else 53,
            'solar_power': 0, 'load_power': 2000, 'grid_power': 2000}
    asyncio.run(executor._evaluate_vehicle(profile, settings, live, 8.0))
    assert planner.should_charge_now.await_args.kwargs['plan'] is accepted
    assert executor._start_charging.await_count == int(expect_start)
    assert state.current_plan is draft
    if expect_start:
        assert not state.is_charging and state.started_at is None


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('evidence', ['fresh', 'stale', 'disconnected', 'new-selector'])
def test_dynamic_unreadable_plug_keeps_only_current_power_proven_owner(monkeypatch, backend, physical, evidence):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    now = datetime.now(timezone.utc)
    observed_at = now - timedelta(minutes=10) if evidence in ('stale', 'new-selector') else now
    hass = _FakeHass(states={'sensor.selected': 'a', 'binary_sensor.plug': 'unavailable', 'sensor.ev_kw': '1.4'})
    entry = _FakeConfigEntry()
    entry.options = {
        f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac',
        'generic_charger_status_entity': 'binary_sensor.plug', 'generic_charger_power_entity': 'sensor.ev_kw',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
        'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
        'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
    }
    selector, plug, power = (hass.states.get(entity) for entity in ('sensor.selected', 'binary_sensor.plug', 'sensor.ev_kw'))
    assert selector is not None and plug is not None and power is not None
    selector.last_changed = now if evidence == 'new-selector' else now - timedelta(minutes=20)
    if evidence == 'new-selector':
        observed_at = now - timedelta(seconds=1)
    plug.state = 'off' if evidence == 'disconnected' else 'unavailable'
    power.last_reported = observed_at
    power.attributes = {'unit_of_measurement': 'kW'}
    if backend == 'sigenergy':
        disconnected = evidence == 'disconnected'
        data: dict = hass.data['power_sync'][entry.entry_id]
        data['observed_sigenergy_charger_state_at'] = observed_at
        data['observed_sigenergy_charger_state'] = SimpleNamespace(
            charger_type='evac', status='a1_a2' if disconnected else 'c2',
            is_connected=not disconnected, is_charging=not disconnected, power_kw=0 if disconnected else 1.4,
        )
    profile = 'shared_ev_profile_a'
    params = {'charger_type': backend, 'sigenergy_charger_type': 'evac', 'owner_mode': 'solar_surplus',
              'vehicle_id': physical, 'active_logical_vehicle_id': profile, 'shared_loadpoint_binding': True}
    state = {'params': params, 'active': True, 'charging_started': True, 'current_amps': 6,
             'active_profile_id': profile, 'session_id': 'test-session'}
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode='solar_surplus',
                                 extra={'active_profile_id': profile}, session_id='test-session')
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: state})
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=False))
    clear = AsyncMock()
    monkeypatch.setattr(actions, '_action_stop_ev_charging_dynamic', clear)

    async def scenario():
        assert not await actions._clear_ble_dynamic_session_if_unplugged(hass, entry, physical, params, state)
        released = await actions._clear_ble_dynamic_session_if_unplugged(hass, entry, physical, params, state)
        assert released is (evidence != 'fresh')
        if evidence == 'fresh':
            clear.assert_not_awaited()
            assert state.get('consecutive_unplugged', 0) == 0
        else:
            clear.assert_awaited_once()
            call = clear.await_args
            assert call is not None and call.args[2]['stop_charging'] is False

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('mode', ['smart_schedule', 'scheduled', 'price_level_opportunity'])
@pytest.mark.parametrize('missing', ['plug', 'location'])
def test_owned_policy_availability_gap_is_not_charging_eligibility(monkeypatch, backend, physical, mode, missing):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    sample_at = datetime.now(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    location = AsyncMock(return_value='unavailable' if missing == 'location' else 'home')
    plugged = AsyncMock(return_value=missing != 'plug')
    monkeypatch.setattr(ev_planner, 'get_ev_location', location)
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', plugged)
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    hass = _FakeHass(states={'sensor.selected': 'a', 'sensor.soc_a': '55', 'sensor.ev_kw': '1.4',
                            'binary_sensor.plug': 'unavailable' if missing == 'plug' else 'on'})
    entry = _FakeConfigEntry()
    entry.options = {
        f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac',
        'generic_charger_status_entity': 'binary_sensor.plug', 'generic_charger_power_entity': 'sensor.ev_kw',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
        'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
        'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
        'shared_loadpoint_profile_a_soc_entity': 'sensor.soc_a',
    }
    selector, power = hass.states.get('sensor.selected'), hass.states.get('sensor.ev_kw')
    assert selector is not None and power is not None
    selector.last_changed = sample_at - timedelta(minutes=1)
    power.last_reported = sample_at
    power.attributes = {'unit_of_measurement': 'kW'}
    data: dict = hass.data['power_sync'][entry.entry_id]
    data['observed_sigenergy_charger_state_at'] = sample_at
    data['observed_sigenergy_charger_state'] = SimpleNamespace(
        charger_type='evac', status='c2', is_connected=True, is_charging=True, power_kw=1.4,
    )
    data['automation_store']._data.update(
        scheduled_charging={'enabled': True, 'start_time': '11:00', 'end_time': '13:00', 'max_price_cents': 15},
        price_level_charging={'enabled': True, 'opportunity_price_cents': 10},
    )
    profile = 'shared_ev_profile_a'
    params = {'charger_type': backend, 'sigenergy_charger_type': 'evac', 'owner_mode': mode,
              'vehicle_id': physical, 'active_logical_vehicle_id': profile}
    runtime = {'params': params, 'active': True, 'charging_started': True, 'current_amps': 6,
               'active_profile_id': profile, 'session_id': 'running'}
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode=mode, extra={'active_profile_id': profile})
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    publish = Mock()
    monkeypatch.setattr(actions, 'record_smart_schedule_effective_authorization', publish)
    if mode == 'smart_schedule':
        planner = ev_planner.ChargingPlanner(hass, entry)
        planner._get_solar_surplus_config = AsyncMock(return_value={})
        executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
        executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
        executor._get_vehicle_soc = AsyncMock(return_value=55)
        state = executor.get_state(profile)
        state.current_plan = SimpleNamespace(windows=[SimpleNamespace(
            start_time='2026-09-17T11:00:00', end_time='2026-09-17T13:00:00',
            source='grid_offpeak', price_cents_kwh=5,
        )], target_time=None)
        state.last_plan_update = now.replace(tzinfo=None)
        settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, target_soc=80)
        async def evaluate():
            await executor._evaluate_vehicle(profile, settings, {'battery_soc': 80, 'solar_power': 0,
                                             'load_power': 1000, 'grid_power': 1000}, 5)
    elif mode == 'scheduled':
        executor = ev_planner.ScheduledChargingExecutor(hass, entry)
        state = executor._state
        executor._active_shared_profile_id = profile
        monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: None)
        coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
        async def evaluate():
            await coordinator.evaluate({}, 5)
    else:
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=80)
        executor._get_ev_soc = AsyncMock(return_value=55)
        state = executor._get_or_create_vehicle_state(profile)
        state.charging_mode = mode
        async def evaluate():
            results = await executor.evaluate_all_vehicles(5)
            assert results[profile][0] is False
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    state.is_charging = True

    async def scenario():
        if mode != 'smart_schedule':
            assert not (await executor.get_charging_decision(5))[0]
        await evaluate()
        assert state.is_charging and 'continuing the verified running charge' in state.last_decision_reason
        executor._stop_charging.assert_not_awaited()
        executor._start_charging.assert_not_awaited()
        publish.assert_not_called()
        location.return_value = 'not_home'
        await evaluate()
        if mode == 'smart_schedule':
            assert not state.is_charging and state.last_decision == 'away'
        else:
            executor._stop_charging.assert_awaited_once()
        executor._start_charging.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('gap, demand_cutoff', [
    ('soc', False), ('price', False), ('price', True),
    ('export', False), ('free', False), ('free', True), ('paid-ended', False),
    ('amber-paid-rollover', False), ('amber-free-rollover', False), ('amber-free-rollover', True),
])
@pytest.mark.parametrize('shared', [False, True])
def test_smart_running_data_gap_does_not_refresh_dispatch(monkeypatch, backend, physical, gap, demand_cutoff, shared):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    stale_data = importlib.import_module('power_sync.automations.stale_data')
    clock = SimpleNamespace(now=1000.0)
    now = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    amber_rollover = gap.startswith('amber-')
    if amber_rollover and not shared:
        pytest.skip('the exact shared-loadpoint tariff bridge does not broaden standalone policy')
    starting_free = gap in ('free', 'amber-free-rollover')
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(stale_data, 'monotonic', lambda: clock.now)
    hass = _FakeHass(states={'sensor.selected': 'a', 'sensor.soc_a': '40', 'sensor.soc_b': '60'})
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    vehicle = physical
    lease_fields = {}
    owner_mode = 'smart_schedule_solar_surplus' if gap == 'export' else 'smart_schedule'
    params = {'charger_type': backend, 'vehicle_id': physical, 'sigenergy_charger_type': 'evac', 'owner_mode': owner_mode}
    if shared:
        entry.options.update({
            'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
            'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
            'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
            'shared_loadpoint_profile_a_soc_entity': 'sensor.soc_a',
            'shared_loadpoint_profile_b_soc_entity': 'sensor.soc_b',
        })
        selector = hass.states.get('sensor.selected')
        assert selector is not None
        selector.last_changed = now - timedelta(minutes=1)
        vehicle = 'shared_ev_profile_a'
        lease_fields['active_profile_id'] = vehicle
        params.update(shared_loadpoint_binding=True, active_logical_vehicle_id=vehicle)
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner_mode, session_id='running', extra=lease_fields)
    runtime = {'active': True, 'charging_started': True, 'current_amps': 6, 'params': params,
               'session_id': 'running', **lease_fields}
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    planner = ev_planner.ChargingPlanner(hass, entry)
    tariff = SimpleNamespace(export=2)
    monkeypatch.setattr(ev_pricing, 'get_current_export_price', lambda *_: tariff.export)
    planner._get_solar_surplus_config = AsyncMock(return_value={'max_export_price_cents': 10})
    monkeypatch.setattr(planner, '_is_grid_charging_blocked_at', Mock(return_value=False))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    soc = AsyncMock(return_value=40)
    executor._get_vehicle_soc = soc
    executor._get_current_price = AsyncMock(return_value=None)
    stop = AsyncMock(return_value=True)
    start = AsyncMock(return_value=False)
    executor._stop_charging, executor._start_charging = stop, start
    publish = Mock()
    monkeypatch.setattr(actions, 'record_smart_schedule_effective_authorization', publish)
    set_amps_io = AsyncMock()
    monkeypatch.setattr(actions, '_set_vehicle_amps_io', set_amps_io)
    state = executor.get_state(vehicle)
    state.is_charging = True
    state.current_plan = SimpleNamespace(windows=[] if starting_free else [SimpleNamespace(
        start_time='2026-09-17T11:00:00', end_time='2026-09-17T13:00:00',
        source='solar_surplus' if gap == 'export' else 'grid_offpeak', price_cents_kwh=10,
    )], target_time=None)
    state.last_plan_update = now.replace(tzinfo=None)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=vehicle, target_soc=80, max_grid_price_cents=20)
    live = {'battery_soc': 80, 'solar_power': 1200, 'load_power': 1700, 'grid_power': 500}
    if gap == 'export':
        live.update(solar_power=6000, grid_power=-4300)
    if shared:
        accepted = SimpleNamespace(windows=state.current_plan.windows, target_time=None)
        hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = SimpleNamespace(
            _enabled=True, _current_schedule=SimpleNamespace(last_updated=now),
            _adopted_smart_handover={vehicle: {'schedule_updated': now, 'input_plan': state.current_plan, 'plan': accepted}},
        )
        assert executor.get_execution_plan(vehicle, state) is accepted

    async def scenario():
        nonlocal now
        price = -1.3 if gap == 'amber-free-rollover' else 0 if starting_free else 10
        if amber_rollover:
            monkeypatch.setattr(actions, '_running_charger_confirms_availability', lambda *_: True)
            executor._get_current_price = ev_planner.AutoScheduleExecutor._get_current_price.__get__(executor)
            starts = now - timedelta(minutes=5)
            end = now + timedelta(minutes=25)
            coordinator = hass.data['power_sync'][entry.entry_id]['optimization_coordinator']
            hass.data['power_sync'][entry.entry_id]['amber_coordinator'] = SimpleNamespace(data={'current': [dict(
                channelType='general', type='CurrentInterval', startTime=starts.isoformat(), endTime=end.isoformat(),
                duration=30, perKwh=price, estimate=False)]})
        await executor._evaluate_vehicle(vehicle, settings, live, price)
        publish.assert_called_once()
        if amber_rollover:
            # Replacing the adopted plan with a forecast decision is not a tariff update.
            replacement = SimpleNamespace(windows=[SimpleNamespace(start_time='2026-09-17T12:25:00',
                end_time='2026-09-17T13:00:00', source='grid_offpeak', price_cents_kwh=30)], target_time=None)
            coordinator._adopted_smart_handover[vehicle]['plan'] = replacement
            state.last_plan_update = (end + timedelta(seconds=15)).replace(tzinfo=None)
            now = end + timedelta(seconds=15)
            await executor._evaluate_vehicle(vehicle, settings, live, None)
            stop.assert_not_awaited()
            start.assert_not_awaited()
            publish.assert_called_once()
            assert '90 s' in state.last_decision_reason
            if demand_cutoff:
                planner._is_grid_charging_blocked_at.return_value = True
            else:
                now = end + timedelta(seconds=90)
            await executor._evaluate_vehicle(vehicle, settings, live, None)
            stop.assert_awaited_once()
            start.assert_not_awaited()
            return
        if gap == 'soc':
            if shared:
                # The sibling and A's forecast cache are not live SoC proof.
                sample = hass.states.get('sensor.soc_a')
                assert sample is not None
                sample.state = 'unavailable'
            else:
                soc.return_value = None
        if gap == 'export':
            tariff.export = None
        if gap == 'paid-ended':
            # The applicable paid window actually ended; a missing live rate
            # does not extend it or invent a free-grid period.
            state.current_plan.windows[0].end_time = '2026-09-17T12:00:00'
            await executor._evaluate_vehicle(vehicle, settings, live, None)
            start.assert_not_awaited()
            stop.assert_awaited_once()
            return
        missing_price = None if gap in ('price', 'free') else 10
        await executor._evaluate_vehicle(vehicle, settings, live, missing_price)
        stop.assert_not_awaited()
        publish.assert_called_once()
        assert '15 min' in state.last_decision_reason
        assert not actions._shared_positive_write_guard(hass, entry, params)()
        assert await actions._set_vehicle_amps(hass, entry, physical, 7, params) is False
        set_amps_io.assert_not_awaited()
        if demand_cutoff:
            planner._is_grid_charging_blocked_at.return_value = True
        else:
            clock.now += stale_data.STALE_DATA_GRACE_SECONDS
        await executor._evaluate_vehicle(vehicle, settings, live, missing_price)
        start.assert_not_awaited()
        stop.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('cutoff', ['expired', 'demand', 'replacement'])
def test_price_level_retail_gap_holds_owned_session_without_eligibility(monkeypatch, backend, physical, cutoff):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    stale_data = importlib.import_module('power_sync.automations.stale_data')
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    hass.data['power_sync'][entry.entry_id]['automation_store']._data['price_level_charging'] = {
        'enabled': True, 'recovery_soc': 40, 'opportunity_price_cents': 10,
    }
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(stale_data, 'monotonic', lambda: clock.now)
    owner_mode = 'price_level_opportunity'
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner_mode)
    params = {'charger_type': backend, 'vehicle_id': physical, 'sigenergy_charger_type': 'evac', 'owner_mode': owner_mode}
    runtime = {'active': True, 'charging_started': True, 'current_amps': 6, 'params': params, 'session_id': 'first'}
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_home_battery_soc = AsyncMock(return_value=80)
    executor._get_ev_soc = AsyncMock(return_value=55)
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    monkeypatch.setattr(executor, '_is_grid_charging_blocked_now', Mock(return_value=False))
    state = executor._get_or_create_vehicle_state(physical)
    state.is_charging = True
    state.charging_mode = owner_mode

    async def scenario():
        assert (await executor.evaluate_all_vehicles(5))[physical][0] is True
        result = (await executor.evaluate_all_vehicles(None))[physical]
        assert result[0] is False and '15 min' in result[1]
        assert (await executor.get_charging_decision(None)) == (False, 'No price data available', '')
        executor._stop_charging.assert_not_awaited()
        assert not actions._shared_positive_write_guard(hass, entry, params)()
        if cutoff == 'expired':
            clock.now += stale_data.STALE_DATA_GRACE_SECONDS
        elif cutoff == 'demand':
            executor._is_grid_charging_blocked_now.return_value = True
        else:
            runtime['session_id'] = 'replacement'
        await executor.evaluate_all_vehicles(None)
        executor._start_charging.assert_not_awaited()
        executor._stop_charging.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_running_shared_price_level_updates_grid_rule_without_restart(monkeypatch, backend, physical):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    profile = 'shared_ev_profile_a'
    mode = 'price_level_opportunity'
    hass = _FakeHass(states={'sensor.selected': 'a', 'sensor.soc_a': '55', 'sensor.soc_b': '60'})
    selector = hass.states.get('sensor.selected')
    assert selector is not None
    selector.last_changed = datetime(2026, 9, 17, 12, tzinfo=timezone.utc)
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                     'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
                     'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
                     'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
                     'shared_loadpoint_profile_a_soc_entity': 'sensor.soc_a',
                     'shared_loadpoint_profile_b_soc_entity': 'sensor.soc_b'}
    settings = {'enabled': True, 'no_grid_import': False, 'opportunity_price_cents': 5}
    hass.data['power_sync'][entry.entry_id]['automation_store']._data['price_level_charging'] = settings
    params = {'charger_type': backend, 'sigenergy_charger_type': 'evac', 'vehicle_id': physical,
              'owner_mode': mode, 'active_logical_vehicle_id': profile, '_opportunity_generation': 7,
              'dynamic_mode': 'battery_target', 'target_battery_charge_kw': 0, 'shared_loadpoint_binding': True,
              'min_charge_amps': 6, 'max_charge_amps': 10, 'voltage': 240, 'phases': 1}
    runtime = {'active': True, 'charging_started': True, 'current_amps': 10, 'session_id': 'running',
               'active_profile_id': profile, 'params': params}
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode=mode, session_id='running',
                                  extra={'active_profile_id': profile})
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, 'get_charging_decision', AsyncMock(return_value=(True, 'Cheap', mode)))
    monkeypatch.setattr(executor, '_retire_ended_generic_session', Mock())
    monkeypatch.setattr(executor, 'apply_preserve_home_battery', AsyncMock())
    start, stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(executor, '_start_charging', start)
    monkeypatch.setattr(executor, '_stop_charging', stop)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'solar_power': 0, 'battery_power': 0, 'grid_power': 2900, 'load_power': 500,
        'ev_power': 2400, 'battery_soc': 60, 'home_load_basis': 'excludes_ev',
    }))
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', set_amps)
    state = executor._get_or_create_vehicle_state(profile)
    state.is_charging, state.charging_mode = True, mode

    async def scenario():
        await executor.evaluate_all_vehicles(5)
        assert not runtime['params'].get('no_grid_import', False)
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert runtime['current_amps'] == 10
        set_amps.assert_not_awaited()
        settings['no_grid_import'] = True
        await executor.evaluate_all_vehicles(5)
        assert runtime['params']['no_grid_import'] is True
        assert runtime['params']['_opportunity_generation'] == 7
        assert runtime['session_id'] == 'running'
        selector.state = 'b'
        settings['no_grid_import'] = False
        await ev_planner._coordinated_live_decision(executor, 5, profile, 'price_level')
        assert runtime['params']['no_grid_import'] is True
        selector.state = 'a'
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert runtime['current_amps'] == 0
        assert [call.args[3] for call in set_amps.await_args_list] == [0]
        # Updating an exact retained zero-rate session does not authorize it
        # to resume or to take the running-session telemetry exception.
        await executor.evaluate_all_vehicles(5)
        assert not runtime['params'].get('no_grid_import', False)
        assert runtime['current_amps'] == 0
        assert executor.get_charging_decision.await_args.kwargs == {}
        start.assert_not_awaited()
        stop.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('cutoff', ['expired', 'window-ended', 'expensive'])
def test_scheduled_retail_gap_holds_only_inside_the_owned_window(monkeypatch, backend, physical, cutoff):
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    stale_data = importlib.import_module('power_sync.automations.stale_data')
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    hass.data['power_sync'][entry.entry_id]['automation_store']._data['scheduled_charging'] = {
        'enabled': True, 'start_time': '11:00', 'end_time': '13:00', 'max_price_cents': 20,
    }
    clock = SimpleNamespace(now=1000.0, wall=datetime(2026, 9, 17, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(stale_data, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: clock.wall)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_pricing, 'get_current_retail_price', lambda *_: None)
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled')
    params = {'charger_type': backend, 'vehicle_id': physical, 'sigenergy_charger_type': 'evac', 'owner_mode': 'scheduled'}
    runtime = {'active': True, 'charging_started': True, 'current_amps': 6, 'params': params, 'session_id': 'scheduled'}
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    executor.update_charging_state(True)
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=True)
    executor.apply_preserve_home_battery = AsyncMock()
    monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: None)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)

    async def scenario():
        await coordinator.evaluate({}, 10)
        assert coordinator.get_state()['is_charging']
        await coordinator.evaluate({}, None)
        assert '15 min' in coordinator.get_state()['last_reason']
        assert not (await executor.get_charging_decision(None))[0]
        executor._stop_charging.assert_not_awaited()
        assert not actions._shared_positive_write_guard(hass, entry, params)()
        if cutoff == 'expired':
            clock.now += stale_data.STALE_DATA_GRACE_SECONDS
        elif cutoff == 'window-ended':
            clock.wall = clock.wall.replace(hour=13)
        await coordinator.evaluate({}, 21 if cutoff == 'expensive' else None)
        executor._start_charging.assert_not_awaited()
        executor._stop_charging.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_standalone_solar_waits_for_fresh_unshared_smart_claim(monkeypatch, backend, physical):
    actions = importlib.import_module('power_sync.automations.actions')
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(ev_planner, 'time', SimpleNamespace(monotonic=lambda: clock.value, time=ev_planner.time.time))
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_solar_surplus_target_reason', AsyncMock(return_value=None))
    planner = SimpleNamespace(should_charge_now=AsyncMock(return_value=(True, 'Free grid power', 'grid_free')),
                              _is_grid_charging_blocked_at=lambda *_: False)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)
    hass.data['power_sync'][entry.entry_id]['auto_schedule_executor'] = executor
    settings = executor.get_settings(physical)
    settings.enabled = True
    settings.charger_type = backend
    state = executor.get_state(physical)
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    live = {'battery_soc': 82, 'solar_power': 1100, 'load_power': 1800, 'grid_power': 700}
    config = {'vehicle_id': physical, 'charger_type': backend}

    async def candidates():
        return await ev_planner.get_solar_surplus_start_configs(hass, entry, [config], set(), allow_parallel=False)

    async def scenario():
        assert await candidates() == [config]
        await executor._evaluate_vehicle(physical, settings, live, 0)
        executor._start_charging.assert_awaited_once()
        assert not state.is_charging  # An attempted start is not delivery or a lease.
        assert await candidates() == []
        if backend == 'sigenergy':
            entry.options['sigenergy_charger_type'] = 'evdc'
            assert await candidates() == [config]
            entry.options['sigenergy_charger_type'] = 'evac'
        settings.enabled = False
        assert await candidates() == [config]
        settings.enabled = True
        clock.value += 121
        assert await candidates() == [config]
        await executor._evaluate_vehicle(physical, settings, live, 0)
        assert await candidates() == []
        executor._get_vehicle_soc.return_value = None
        await executor._evaluate_vehicle(physical, settings, live, 0)
        assert await candidates() == [config]

    asyncio.run(scenario())


def test_solar_surplus_skips_unplugged_priority_vehicle(monkeypatch):
    plugged_vin = "XP7YGCEL7NB001704"
    unplugged_vin = "5YJTEST0000000301"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin == plugged_vin

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {
                    "vehicle_id": unplugged_vin,
                    "display_name": "Tesla 2",
                    "priority": 1,
                },
                {
                    "vehicle_id": plugged_vin,
                    "display_name": "Tesla 1",
                    "priority": 2,
                },
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [plugged_vin]


def test_solar_surplus_skips_complete_tesla_before_opening_a_session(
    monkeypatch, fake_actions
):
    complete_vin = "5YJTEST0000000301"
    eligible_vin = "XP7YGCEL7NB001704"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin in {complete_vin, eligible_vin}

    fake_actions._is_vehicle_charge_complete = AsyncMock(
        side_effect=lambda _hass, vin: vin == complete_vin
    )
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {"vehicle_id": complete_vin, "display_name": "Complete", "priority": 1},
                {"vehicle_id": eligible_vin, "display_name": "Ready", "priority": 2},
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [eligible_vin]


def test_solar_surplus_skips_away_vehicle_even_when_remote_charge_looks_plugged(
    monkeypatch,
):
    away_vin = "5YJTEST0000000301"
    home_vin = "XP7YGCEL7NB001704"
    plugged_checks = []

    async def vehicle_location(_hass, _entry, vehicle_vin=None):
        return "work" if vehicle_vin == away_vin else "home"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        plugged_checks.append(vehicle_vin)
        return True

    monkeypatch.setattr(ev_planner, "get_ev_location", vehicle_location)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {
                    "vehicle_id": away_vin,
                    "display_name": "Remote Tesla",
                    "priority": 1,
                },
                {
                    "vehicle_id": home_vin,
                    "display_name": "Home Tesla",
                    "priority": 2,
                },
            ],
            set(),
            allow_parallel=False,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [home_vin]
    assert plugged_checks == [home_vin]


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('provider_row', [
    {'vehicle_id': 'byd_example'}, {'vehicle_id': 'example_telemetry', 'provider_only': True},
])
def test_solar_surplus_fallback_ignores_telemetry_profiles(backend, physical, provider_row):
    entry = _FakeConfigEntry()
    entry.options = {f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    stored = {'vehicle_charging_configs': [provider_row]}
    hass = _FakeHass(states={'sensor.selected': 'a'})
    configs = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, stored)
    assert [c['vehicle_id'] for c in configs] == [physical]
    entry.options.update(
        shared_loadpoint_connected_vehicle_entity='sensor.selected',
        shared_loadpoint_profile_a_name='A', shared_loadpoint_profile_a_state='a',
        shared_loadpoint_profile_b_name='B', shared_loadpoint_profile_b_state='b',
    )
    assert ev_planner.get_solar_surplus_vehicle_configs(hass, entry, stored) == []
    stored['vehicle_charging_configs'] += [
        {'vehicle_id': 'shared_ev_profile_a', 'charger_type': backend},
        {'vehicle_id': 'shared_ev_profile_b', 'charger_type': backend},
    ]
    configs = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, stored)
    assert [c['vehicle_id'] for c in configs] == ['shared_ev_profile_a']


def test_solar_surplus_configs_honor_enabled_toggle_and_coalesce_paired_ble():
    second_vin = "5YJTEST0000000002"

    class PairedEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "both",
            "tesla_ble_entity_prefix": "bridge_alpha,bridge_beta",
            "tesla_ble_vehicle_mapping": (
                f"{VIN}=bridge_alpha,{second_vin}=bridge_beta"
            ),
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        PairedEntry(),
        {
            "vehicle_charging_configs": [
                {
                    "vehicle_id": VIN,
                    "display_name": "Primary EV",
                    "solar_charging_enabled": False,
                    "priority": 1,
                },
                {
                    "vehicle_id": second_vin,
                    "display_name": "Secondary EV",
                    "solar_charging_enabled": True,
                    "priority": 2,
                },
                {
                    "vehicle_id": "ble_bridge_alpha",
                    "display_name": "Primary bridge",
                    "solar_charging_enabled": True,
                    "priority": 3,
                },
                {
                    "vehicle_id": "ble_bridge_beta",
                    "display_name": "Secondary bridge",
                    "solar_charging_enabled": True,
                    "priority": 4,
                },
            ],
        },
    )

    assert configs == [
        {
            "vehicle_id": second_vin,
            "display_name": "Secondary EV",
            "solar_charging_enabled": True,
            "priority": 2,
        }
    ]


def test_ble_only_multi_bridge_solar_configs_drop_stale_vin_profiles():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {
            "vehicle_charging_configs": [
                {
                    "vehicle_id": VIN,
                    "charger_type": "ocpp",
                    "solar_charging_enabled": True,
                },
                {
                    "vehicle_id": "ble_tesla_flinn",
                    "charger_type": "tesla",
                    "solar_charging_enabled": True,
                },
            ],
        },
    )

    assert [config["vehicle_id"] for config in configs] == ["ble_tesla_flinn"]


def test_solar_surplus_config_falls_back_to_unique_tesla_ble_loadpoint():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert configs == [
        {
            "vehicle_id": "ble_tesla_yf88",
            "display_name": "Tesla BLE charger",
            "charger_type": "tesla",
        }
    ]


def test_solar_surplus_config_does_not_guess_between_tesla_ble_loadpoints():
    class BleOnlyEntry(_FakeConfigEntry):
        options = {
            "ev_provider": "tesla_ble",
            "tesla_ble_entity_prefix": "tesla_yf88,tesla_flinn",
        }

    configs = ev_planner.get_solar_surplus_vehicle_configs(
        _FakeHass(),
        BleOnlyEntry(),
        {"solar_surplus_config": {"enabled": True}},
    )

    assert configs == []


@pytest.mark.parametrize(
    ("backend", "physical_id"),
    [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")],
)
@pytest.mark.parametrize(
    ("selected_state", "expected_profile"),
    [("tank_500", "shared_ev_profile_a"), ("future_ev", "shared_ev_profile_b")],
)
def test_solar_surplus_selects_logical_ev_before_retired_physical_record(
    monkeypatch, backend, physical_id, selected_state, expected_profile,
):
    options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank_500",
        "shared_loadpoint_profile_b_name": "Future EV",
        "shared_loadpoint_profile_b_state": "future_ev",
    }
    entry = SimpleNamespace(data={}, options=options)
    stored = {"vehicle_charging_configs": [
        {"vehicle_id": physical_id, "charger_type": backend,
         "solar_charging_enabled": True, "priority": 1},
        {"vehicle_id": "shared_ev_profile_a", "charger_type": backend,
         "solar_charging_enabled": True, "priority": 1},
        {"vehicle_id": "shared_ev_profile_b", "charger_type": backend,
         "solar_charging_enabled": True, "priority": 2},
    ]}

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return True

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)
    monkeypatch.setattr(ev_planner, "_read_sigenergy_charger_plugged_state", AsyncMock(return_value=True))
    hass = _FakeHass(states={"sensor.connected_vehicle": selected_state})
    configs = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, stored)
    selected = asyncio.run(ev_planner.get_solar_surplus_start_configs(
        hass, entry, configs, set(), allow_parallel=False,
    ))
    assert [config["vehicle_id"] for config in selected] == [expected_profile]
    assert stored["vehicle_charging_configs"][0]["vehicle_id"] == physical_id


def test_solar_surplus_parallel_selects_only_available_inactive_vehicles(
    monkeypatch,
):
    active_vin = "5YJTEST0000000002"
    unplugged_vin = "5YJ3E1EA7KF000002"
    plugged_vin = "5YJ3E1EA7KF000003"

    async def plugged_in(_hass, _entry, *, vehicle_vin):
        return vehicle_vin != unplugged_vin

    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged_in)

    selected = asyncio.run(
        ev_planner.get_solar_surplus_start_configs(
            _FakeHass(),
            _FakeConfigEntry(),
            [
                {"vehicle_id": active_vin, "priority": 1},
                {"vehicle_id": unplugged_vin, "priority": 2},
                {"vehicle_id": plugged_vin, "priority": 3},
            ],
            {active_vin},
            allow_parallel=True,
        )
    )

    assert [config["vehicle_id"] for config in selected] == [plugged_vin]


def test_price_forecast_uses_the_configured_tariff_for_custom_tou(monkeypatch):
    """#371: a fixed-TOU site planned its EV against a generic curve.

    ``get_price_forecast()`` only reached the site's own tariff schedule for
    five provider values. Every other site -- including every WA one, which
    can only be configured as ``other`` -- fell through to a hard-coded
    generic Australian curve, so a 09:00-15:00 super off-peak read as more
    expensive than 06:00, and the car was scheduled before the cheap window.
    """
    perth_tz = timezone(timedelta(hours=8))
    monkeypatch.setattr(
        ev_planner.dt_util,
        "now",
        lambda: datetime(2026, 8, 20, 6, 25, tzinfo=perth_tz),
    )
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["tariff_schedule"] = {
        # Synergy EV Add On shape: cheap 09:00-15:00, peak 15:00-21:00.
        "buy_rates": {
            "SUPER_OFF_PEAK": 0.085,
            "ON_PEAK": 0.467,
            "PARTIAL_PEAK": 0.239,
        },
        "sell_rates": {"ALL": 0},
        "tou_periods": {
            "SUPER_OFF_PEAK": {
                "periods": [{"fromHour": 9, "toHour": 15, "toDayOfWeek": 6}]
            },
            "ON_PEAK": {
                "periods": [{"fromHour": 15, "toHour": 21, "toDayOfWeek": 6}]
            },
            "PARTIAL_PEAK": {
                "periods": [
                    {"toHour": 9, "toDayOfWeek": 6},
                    {"fromHour": 21, "toDayOfWeek": 6},
                ]
            },
        },
        "current_season": "Summer",
    }
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "other"}
    forecaster = ev_planner.PriceForecaster(hass, entry)

    forecast = asyncio.run(forecaster.get_price_forecast(hours=10))

    by_hour = {
        datetime.fromisoformat(item.hour).hour: item.import_cents
        for item in forecast
    }
    # The site's own rates, not the generic 15/25/45 c/kWh estimate.
    assert by_hour[6] == 23.9
    assert by_hour[9] == 8.5
    assert by_hour[14] == 8.5
    # And the ordering the planner sorts on is the real one: the super
    # off-peak window is cheaper than now, so the car belongs in it.
    assert min(by_hour.values()) == 8.5
    assert by_hour[9] < by_hour[6]


def test_epex_price_forecast_uses_real_optimizer_slots_not_generic_tou(monkeypatch):
    """A high current EPEX price must not become a synthetic 15c off-peak."""
    now = datetime(2026, 9, 16, 21, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now.replace(tzinfo=None))
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        data={
            "schedule": {
                "timestamps": [
                    "2026-09-16T21:00:00+00:00",
                    "2026-09-16T21:30:00+00:00",
                    "2026-09-16T22:00:00+00:00",
                ],
                "import_price": [1.9728, 0.15, 0.12],
                "export_price": [0.0, 0.0, 0.0],
            }
        }
    )
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}

    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))

    assert [item.import_cents for item in forecast] == [197.28, 15.0, 12.0]
    assert all(item.period == "epex" for item in forecast)


def test_epex_disabled_optimizer_does_not_supply_forecast(monkeypatch):
    now = datetime(2026, 9, 16, 21, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now.replace(tzinfo=None))
    hass = _FakeHass()
    coordinator = SimpleNamespace(enabled=False, data={"schedule": {
        "timestamps": ["2026-09-16T21:00:00+00:00", "2026-09-16T21:30:00+00:00"],
        "import_price": [0.1, 0.2]}})
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = coordinator
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    forecaster = ev_planner.PriceForecaster(hass, entry)
    assert asyncio.run(forecaster.get_price_forecast(2)) == []
    coordinator.enabled = True
    assert len(asyncio.run(forecaster.get_price_forecast(2))) == 2


def test_epex_without_real_optimizer_coverage_does_not_use_generic_tou():
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}

    forecast = asyncio.run(ev_planner.PriceForecaster(hass, entry).get_price_forecast(2))

    assert forecast == []


def test_smart_schedule_flow_power_uses_the_shared_price_reader():
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "flow_power"}
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry
    data = hass.data["power_sync"]["entry-1"]
    assert asyncio.run(executor._get_current_price()) is None
    data["amber_prices"] = {"import_cents": 42.5}
    assert asyncio.run(executor._get_current_price()) == ev_pricing.get_automation_import_price(data) == 42.5


def test_paid_smart_amber_quote_must_cover_the_current_interval(monkeypatch):
    now = datetime(2026, 1, 15, 7, 50, 31, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "amber"}
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    site = hass.data["power_sync"]["entry-1"]
    expired = dict(type="CurrentInterval", channelType="general", duration=5,
                   estimate=False, endTime="2026-01-15T07:50:00Z", perKwh=31.46)
    future = dict(expired, endTime="2026-01-15T08:00:00Z", perKwh=25.0)
    site["amber_prices"] = {"import_cents": 31.46}
    site["amber_coordinator"] = SimpleNamespace(data={"current": [expired, future]})
    assert asyncio.run(executor._get_current_price()) is None
    site["amber_coordinator"].data["current"].append(dict(
        expired, endTime="2026-01-15T07:55:00Z", perKwh=30.82,
        startTime="2026-01-15T07:50:01Z",
    ))
    assert asyncio.run(executor._get_current_price()) == 30.82


def test_epex_current_price_uses_the_active_optimizer_slot(monkeypatch):
    now = datetime(2026, 9, 16, 21, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_pricing.dt_util, "now", lambda: now)
    hass = _FakeHass()
    hass.data["power_sync"]["entry-1"]["optimization_coordinator"] = SimpleNamespace(
        data={
            "schedule": {
                "timestamps": [
                    "2026-09-16T21:00:00+00:00",
                    "2026-09-16T21:30:00+00:00",
                ],
                "import_price": [1.9728, 0.15],
            }
        }
    )
    entry = _FakeConfigEntry()
    entry.options = {"electricity_provider": "epex"}
    executor = object.__new__(ev_planner.AutoScheduleExecutor)
    executor.hass = hass
    executor.config_entry = entry

    assert asyncio.run(executor._get_current_price()) == 197.28


def test_epex_cost_optimized_bounds_each_slot_to_real_duration(monkeypatch):
    """A five-minute cheap slot must not be advertised as a one-hour window."""
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=f"2026-09-17T18:{minute:02d}:00",
            import_cents=price,
            export_cents=0.0,
            period="epex",
        )
        for minute, price in ((0, 5.0), (5, 100.0), (10, 100.0))
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 9, 17, 20, 0),
            energy_needed_kwh=5.0,
            charger_power_kw=6.0,
            surplus_forecast=[],
            price_forecast=price_forecast,
            max_grid_price_cents=25.0,
        )
    )

    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-09-17T18:00:00", "2026-09-17T18:05:00")
    ]
    assert plan.estimated_grid_kwh == pytest.approx(0.5)
    assert plan.can_meet_target is False
    assert "0.5kWh" in plan.warning


@pytest.mark.parametrize('price,no_grid,demand,grid_kwh', [
    (35., False, False, 4.6), (35.01, False, False, 0.), (None, False, False, 0.),
    (35., True, False, 0.), (35., False, True, 0.),
])
def test_cheapest_solar_top_up_keeps_tariff_and_demand_fences(monkeypatch, price, no_grid, demand, grid_kwh):
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(planner, '_get_grid_capacity_kw', lambda: 4.6)
    monkeypatch.setattr(planner, '_is_grid_charging_blocked_at', lambda _: False)
    stamp = '2026-09-17T18:00:00'
    plan = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=45, target_soc=75,
        target_time=datetime(2026, 9, 17, 19), energy_needed_kwh=7., charger_power_kw=7.4,
        surplus_forecast=[ev_planner.SurplusForecast(hour=stamp, solar_kw=2., load_kw=0., surplus_kw=2., confidence=.9)],
        price_forecast=[ev_planner.PriceForecast(hour=stamp, import_cents=35., export_cents=2., period='offpeak')],
        max_grid_price_cents=35.,
    ))
    assert plan.estimated_solar_kwh == pytest.approx(2.)
    assert plan.estimated_grid_kwh == pytest.approx(4.6)
    assert all('solar_top_up' not in window for window in plan.to_dict()['planned_windows'])
    plan.max_grid_price_cents = 35.
    monkeypatch.setattr(planner, '_is_grid_charging_blocked_at', lambda _: demand)
    should_charge, _, source = asyncio.run(planner.should_charge_now(
        VIN, plan, 2., price, 80., current_export_price_cents=0., no_grid=no_grid,
    ))
    assert should_charge
    assert source == ('grid_offpeak' if grid_kwh else 'solar_surplus')


def test_epex_cost_optimized_accumulates_distinct_final_slots(monkeypatch):
    """Distinct five-minute slots may meet a small target without overlap."""
    now = datetime(2026, 9, 17, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    price_forecast = [
        ev_planner.PriceForecast(
            hour=f"2026-09-17T18:{minute:02d}:00",
            import_cents=5.0,
            export_cents=0.0,
            period="epex",
        )
        for minute in (0, 5)
    ]

    plan = asyncio.run(
        planner._plan_cost_optimized(
            vehicle_id=VIN,
            current_soc=60,
            target_soc=70,
            target_time=datetime(2026, 9, 17, 20, 0),
            energy_needed_kwh=0.8,
            charger_power_kw=6.0,
            surplus_forecast=[],
            price_forecast=price_forecast,
            max_grid_price_cents=25.0,
        )
    )

    assert [(window.start_time, window.end_time) for window in plan.windows] == [
        ("2026-09-17T18:00:00", "2026-09-17T18:03:00"),
        ("2026-09-17T18:05:00", "2026-09-17T18:10:00"),
    ]
    assert plan.estimated_grid_kwh == pytest.approx(0.8)
    assert plan.can_meet_target is True


@pytest.fixture
def scheduled_reconciliation(monkeypatch, fake_actions):
    from power_sync.automations import ev_ownership as ownership
    hass, entry = _FakeHass(), _FakeConfigEntry()
    vins = ["XP7YHCEL7TB811704", "5YJTEST0000000301"]
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["scheduled_charging"] = {
        "enabled": True, "start_time": "12:00", "end_time": "14:00",
        "max_price_cents": 80, "preserve_home_battery": True,
    }
    fake_actions._dynamic_ev_state = {"entry-1": {}}
    for vin in vins:
        ownership.claim_ev_ownership(hass, entry, vin, owner_mode="solar_surplus")
        fake_actions._dynamic_ev_state["entry-1"][vin] = {
            "active": True, "params": {"owner_mode": "solar_surplus", "dynamic_mode": "solar_surplus"},
        }
    failed = set()
    async def start(_hass, _entry, params, context=None):
        vin = params["vehicle_id"]
        if vin in failed:
            return False
        ownership.claim_ev_ownership(hass, entry, vin, owner_mode=params["owner_mode"])
        fake_actions._dynamic_ev_state["entry-1"][vin] = {
            "active": True, "params": dict(params),
        }
        return True
    async def stop(_hass, _entry, params):
        vin = params["vehicle_id"]
        assert ownership.get_active_ev_owner_mode(hass, entry, vin) == "scheduled"
        ownership.release_ev_ownership(hass, entry, vin)
        fake_actions._dynamic_ev_state["entry-1"].pop(vin, None)
        return True
    fake_actions._action_start_ev_charging_dynamic = AsyncMock(side_effect=start)
    fake_actions._action_stop_ev_charging_dynamic = AsyncMock(side_effect=stop)
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": v} for v in vins]))
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 12, tzinfo=timezone.utc))
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    monkeypatch.setattr(ev_planner, "_scheduled_charging_executor", scheduled)
    monkeypatch.setattr(ev_planner, "_price_level_executor", None)
    return SimpleNamespace(hass=hass, entry=entry, vins=vins, failed=failed, scheduled=scheduled,
                           coordinator=coordinator, actions=fake_actions, ownership=ownership)


@pytest.mark.parametrize("already_charging", [True, False])
def test_scheduled_reconciliation_acquires_each_surplus_vehicle(monkeypatch, scheduled_reconciliation, already_charging):
    f = scheduled_reconciliation
    monkeypatch.setattr(ev_planner, "is_ev_actively_charging", AsyncMock(side_effect=lambda *a, **kw: already_charging or kw.get("vehicle_vin") == f.vins[0]))
    for _ in range(3):
        asyncio.run(f.coordinator.evaluate({}, 0))
    assert [f.ownership.get_active_ev_owner_mode(f.hass, f.entry, v) for v in f.vins] == ["scheduled", "scheduled"]
    assert f.actions._action_start_ev_charging_dynamic.await_count == 2
    assert f.coordinator.get_state()["active_modes"] == ["Scheduled"]


def test_scheduled_reconciliation_partial_failure_retries_only_failed_vehicle(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.add(f.vins[1])
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["is_charging"] is True
    assert f.scheduled.get_state()["last_decision"] == "partial"
    assert f.scheduled.get_state()["vehicle_results"][f.vins[1]]["active"] is False
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.actions._action_start_ev_charging_dynamic.await_count == 3
    assert all(v["active"] for v in f.scheduled.get_state()["vehicle_results"].values())


def test_scheduled_reconciliation_rejected_start_is_not_active_and_can_recover(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.update(f.vins)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["is_charging"] is False
    assert f.coordinator.get_state()["active_modes"] == []
    assert f.scheduled.get_state()["is_charging"] is False
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == ["Scheduled"]


@pytest.mark.parametrize("foreign", ["manual", "external", "smart_schedule", "price_level"])
def test_scheduled_reconciliation_preserves_foreign_owner_and_exact_cleanup(monkeypatch, scheduled_reconciliation, foreign):
    f = scheduled_reconciliation
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[1], owner_mode=foreign,
                                  owner="external" if foreign == "external" else "powersync")
    f.actions._dynamic_ev_state["entry-1"][f.vins[1]]["params"]["owner_mode"] = foreign
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.actions._action_start_ev_charging_dynamic.await_count == 1
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[1])[1]["owner_mode"] == foreign
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list] == [f.vins[0]]
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[1])[1]["owner_mode"] == foreign
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False


def test_scheduled_reconciliation_mixed_price_level_does_not_mask_failed_start(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.failed.update(f.vins)
    price = SimpleNamespace(
        evaluate_all_vehicles=AsyncMock(return_value={"other": (True, "cheap", "opportunity")}),
        _vehicle_states={"other": SimpleNamespace(is_charging=True)},
    )
    monkeypatch.setattr(ev_planner, "_price_level_executor", price)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == ["Price-Level"]
    assert f.scheduled.get_state()["is_charging"] is False
    f.failed.clear()
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert set(f.coordinator.get_state()["active_modes"]) == {"Price-Level", "Scheduled"}
    # Price-Level on another vehicle must not leave Scheduled cars running after disable.
    f.hass.data["power_sync"]["entry-1"]["automation_store"]._data["scheduled_charging"]["enabled"] = False
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert {c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list} == set(f.vins)
    assert f.coordinator.get_state()["active_modes"] == ["Price-Level"]


def test_scheduled_reconciliation_paired_alias_only_one_command(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": f.vins[0] + "=car"}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": "ble_car"}, {"vin": f.vins[0]}]))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_start_ev_charging_dynamic.await_args_list] == [f.vins[0]]


@pytest.mark.parametrize("loss", ["unplugged", "discovery_error", "empty_discovery"])
def test_scheduled_reconciliation_retains_cleanup_after_observation_loss(monkeypatch, scheduled_reconciliation, loss):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    if loss == "unplugged":
        monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(side_effect=lambda *a, **kw: kw.get("vehicle_vin") is None))
    else:
        monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(
            side_effect=RuntimeError("offline") if loss == "discovery_error" else None, return_value=[],
        ))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["is_charging"] is True
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert {c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list} == set(f.vins)
    assert f.coordinator.get_state()["active_modes"] == []


def test_scheduled_reconciliation_implicitly_paired_alias_only_one_command(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car"}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", AsyncMock(return_value=[{"vin": "ble_car"}, {"vin": f.vins[0]}]))
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_start_ev_charging_dynamic.await_args_list] == [f.vins[0]]


def test_scheduled_reconciliation_cleanup_blocks_foreign_canonical_alias(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": f.vins[0] + "=car"}
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="scheduled")
    f.actions._dynamic_ev_state["entry-1"]["ble_car"] = {"active": True, "params": {"owner_mode": "scheduled"}}
    f.actions._dynamic_ev_state["entry-1"][f.vins[0]]["params"]["owner_mode"] = "manual"
    f.scheduled._state.is_charging = True
    assert asyncio.run(f.scheduled._stop_charging("window ended")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.ownership.get_ev_ownership(f.hass, f.entry, f.vins[0])[1]["owner_mode"] == "manual"


def test_scheduled_reconciliation_failed_teardown_remains_unconfirmed(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    original_stop = f.actions._action_stop_ev_charging_dynamic.side_effect
    async def teardown_then_fail(*args):
        await original_stop(*args)
        return False
    f.actions._action_stop_ev_charging_dynamic.side_effect = teardown_then_fail
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, 14, tzinfo=timezone.utc))
    # Probe at the observation boundary, not a fabricated successful command.
    observed = AsyncMock(return_value=False)
    monkeypatch.setattr(f.scheduled, "_pending_stop_observed", observed)
    for _ in range(3):
        asyncio.run(f.coordinator.evaluate({}, 0))
        assert f.scheduled.get_state()["last_decision"] == "stop_failed"
        assert set(f.scheduled.get_state()["pending_stop_vehicle_ids"]) == set(f.vins)
        assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is True
        assert f.coordinator.get_state()["is_charging"] is False
        assert not any(r["active"] for r in f.scheduled.get_state()["vehicle_results"].values())
    assert f.actions._action_stop_ev_charging_dynamic.await_count == 2
    observed.return_value = True
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.scheduled.get_state()["pending_stop_vehicle_ids"] == []
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    assert f.actions._action_stop_ev_charging_dynamic.await_count == 2


def test_scheduled_reconciliation_default_owner_remains_ambiguous(scheduled_reconciliation):
    f = scheduled_reconciliation
    f.ownership.claim_ev_ownership(f.hass, f.entry, "_default", owner_mode="scheduled")
    asyncio.run(f.coordinator.evaluate({}, 0))
    f.actions._action_start_ev_charging_dynamic.assert_not_awaited()
    assert asyncio.run(f.scheduled._stop_charging("window ended")) is False
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()


def test_scheduled_reconciliation_pending_stop_foreign_takeover_is_not_stopped(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.scheduled._pending_stops[f.vins[0]] = {"at": datetime.now(timezone.utc), "params": {}}
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.scheduled._preserve_home_battery_active = True
    assert asyncio.run(f.scheduled._stop_charging("disabled")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.scheduled.get_state()["pending_stop_vehicle_ids"] == []


@pytest.mark.parametrize("state,fresh,power,available,expected", [
    ("stopped", True, 0, True, True), ("stopped", False, 0, True, False),
    ("charging", True, 0, True, False), ("stopped", True, 1.2, True, False),
    ("stopped", True, 0, False, False),
])
def test_scheduled_pending_stop_observation_contract(monkeypatch, scheduled_reconciliation, state, fresh, power, available, expected):
    f = scheduled_reconciliation
    at = datetime.now(timezone.utc) - timedelta(minutes=1)
    f.actions._get_tesla_charging_state = lambda h, vin, entity: state if vin == f.vins[0] else "charging"
    f.actions._get_tesla_charging_state_changed_at = lambda *a: at + timedelta(seconds=1 if fresh else -1)
    f.actions._datetime_is_after = lambda a, b: a > b
    f.actions._TESLA_NON_CHARGING_STATES = {"stopped", "complete"}
    f.actions._ACTIVE_EV_POWER_EPSILON_KW = 0.05
    f.actions._get_observed_ev_power_reading_kw = AsyncMock(return_value=(power, available))
    assert asyncio.run(f.scheduled._pending_stop_observed(f.vins[0], {"at": at, "params": {}})) is expected
    if state == "stopped" and fresh:
        assert f.actions._get_observed_ev_power_reading_kw.await_args.args[1] == f.vins[0]
        assert f.actions._get_observed_ev_power_reading_kw.await_args.kwargs["allow_wall_connector_fallback"] is False


def test_scheduled_reconciliation_cleanup_uses_actuator_identity_before_discovery(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car"}
    # Downstream action resolves the single Fleet registry VIN despite no
    # Scheduled discovery having run yet. Cleanup must use that same identity.
    f.actions._canonical_dynamic_tesla_vehicle_id = lambda h, e, vin: f.vins[0] if vin == "ble_car" else vin
    f.ownership.claim_ev_ownership(f.hass, f.entry, f.vins[0], owner_mode="manual")
    f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="scheduled")
    f.actions._dynamic_ev_state["entry-1"]["ble_car"] = {"active": True, "params": {"owner_mode": "scheduled"}}
    f.actions._dynamic_ev_state["entry-1"][f.vins[0]]["params"]["owner_mode"] = "manual"
    assert f.scheduled._fleet_vins == []
    assert asyncio.run(f.scheduled._stop_charging("disabled")) is True
    f.actions._action_stop_ev_charging_dynamic.assert_not_awaited()
    assert f.scheduled.get_state()["last_decision"] == "released"


def test_scheduled_reconciliation_takeover_during_eligibility_is_not_active(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    async def takeover(*args, **kwargs):
        for vin in f.vins:
            f.ownership.claim_ev_ownership(f.hass, f.entry, vin, owner_mode="manual")
            f.actions._dynamic_ev_state["entry-1"][vin]["params"]["owner_mode"] = "manual"
        return "home"
    monkeypatch.setattr(ev_planner, "get_ev_location", takeover)
    asyncio.run(f.coordinator.evaluate({}, 0))
    assert f.coordinator.get_state()["active_modes"] == []
    assert not any(r["active"] for r in f.scheduled.get_state()["vehicle_results"].values())
    assert f.hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["active"] is False
    assert f.actions._action_start_ev_charging_dynamic.await_count == 2


def test_scheduled_cleanup_rechecks_alias_owner_after_await(monkeypatch, scheduled_reconciliation):
    f = scheduled_reconciliation
    asyncio.run(f.coordinator.evaluate({}, 0))
    first, second = sorted(f.vins)
    f.entry.options = {"ev_provider": "both", "tesla_ble_entity_prefix": "car", "tesla_ble_vehicle_mapping": second + "=car"}
    original = f.actions._action_stop_ev_charging_dynamic.side_effect
    async def stop_then_takeover(*args):
        result = await original(*args)
        f.ownership.claim_ev_ownership(f.hass, f.entry, "ble_car", owner_mode="manual")
        return result
    f.actions._action_stop_ev_charging_dynamic.side_effect = stop_then_takeover
    assert asyncio.run(f.scheduled._stop_charging("ended")) is True
    assert [c.args[2]["vehicle_id"] for c in f.actions._action_stop_ev_charging_dynamic.await_args_list] == [first]
    assert f.scheduled.get_state()["last_decision"] == "released"
    assert f.ownership.get_ev_ownership(f.hass, f.entry, "ble_car")[1]["owner_mode"] == "manual"


@pytest.mark.parametrize("observation,expected_preserve", [
    ("manual_stop", False), ("vehicle_full", False), ("zero_power", False),
    ("charging", True), ("positive_power", True), ("stale", True),
    ("missing", True), ("unknown", True), ("pending_start", True),
    ("pending_stop", True),
])
def test_generic_price_level_preserve_follows_current_charge_readback(
    monkeypatch, fake_actions, observation, expected_preserve,
):
    """Ticket #441: a retained price-level session must not strand the battery hold."""
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
        "generic_charger_power_entity": "sensor.garage_power",
    })
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    observed_at = datetime.now(timezone.utc) - timedelta(
        minutes=10 if observation == "stale" else 0
    )
    if observation != "missing":
        for entity_id, value in [
            ("sensor.garage_status", "Charging" if observation == "charging" else
             "Complete" if observation == "vehicle_full" else
             "unknown" if observation in ("unknown", "zero_power") else "Connected"),
            ("sensor.garage_power", "3.5" if observation == "positive_power" else
             "unknown" if observation == "unknown" else "0"),
        ]:
            hass.states._states[entity_id] = SimpleNamespace(
                entity_id=entity_id, state=value,
                attributes={"unit_of_measurement": "kW"}, last_reported=observed_at,
            )
    if observation == "manual_stop":
        from power_sync.automations.ev_ownership import record_manual_stop_hold
        record_manual_stop_hold(hass, entry, "generic_ev")

    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(hass, entry, "generic_ev", owner_mode="price_level_opportunity")
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("generic_ev")
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    state.start_pending = observation == "pending_start"
    state.stop_pending = observation == "pending_stop"
    executor._set_preserve_home_battery_intent("charging")
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(5))

    preserve = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve["active"] is expected_preserve
    assert state.is_charging is True  # Retain logical session/paused-controller ownership.
    assert state.charging_mode == "price_level_opportunity"
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()

    # Cheap prices must not relatch the hold on the next periodic evaluation.
    asyncio.run(executor.evaluate_all_vehicles(5))
    assert preserve["active"] is expected_preserve
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize("source", ["price_level_charging", "scheduled_charging"])
def test_generic_stopped_price_level_preserve_retains_scheduled_intent(
    monkeypatch, fake_actions, source,
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
    })
    hass.states._states["sensor.garage_status"] = SimpleNamespace(
        entity_id="sensor.garage_status", state="Complete", attributes={},
        last_reported=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda:
                        SimpleNamespace(_preserve_home_battery_active=True))
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    ownership.claim_ev_ownership(hass, entry, "generic_ev", owner_mode="price_level_opportunity")
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_or_create_vehicle_state("generic_ev").is_charging = True
    executor._set_preserve_home_battery_intent("charging")
    hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]["source"] = source
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )

    asyncio.run(executor.evaluate_all_vehicles(5))

    preserve = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert preserve["active"] is True
    assert preserve["source"] == "scheduled_charging"


@pytest.mark.parametrize("backend,physical_id,evidence", [
    ("generic", "generic_ev", "fresh_power"),
    ("sigenergy", "sigenergy_charger", "fresh_evac_state"),
])
def test_price_level_handoff_releases_origin_hold_only_after_fresh_idle(
    monkeypatch, backend, physical_id, evidence,
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True}, states={
        "sensor.connected_vehicle": "future",
    })
    entry = _FakeConfigEntry()
    entry.options = {
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Future",
        "shared_loadpoint_profile_b_state": "future",
    }
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    data = hass.data["power_sync"]["entry-1"]
    hold = data["scheduled_ev_preserve_state"] = {
        "active": True, "source": "price_level_charging",
        "active_profile_id": "shared_ev_profile_a",
    }
    notifications = []
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: notifications.append(hold["active"])
    )
    executor._preserve_home_battery_active = True
    # A sibling cannot reattribute an existing hold or wake the optimizer.
    executor._set_preserve_home_battery_intent("B charging")
    assert hold["active_profile_id"] == "shared_ev_profile_a"
    assert notifications == []
    data["_shared_loadpoint_cycle_context"] = {
        "binding_id": physical_id, "active_profile_id": "shared_ev_profile_b",
        "physical_active": True, "observed_at": datetime.now(timezone.utc),
        "evidence": evidence,
    }
    asyncio.run(executor.apply_preserve_home_battery(False, "B ended"))
    assert hold["active"] is True
    data["_shared_loadpoint_cycle_context"]["physical_active"] = False
    data["_shared_loadpoint_cycle_context"]["observed_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=5)
    )
    asyncio.run(executor.apply_preserve_home_battery(False, "B ended"))
    assert hold["active"] is True
    data["_shared_loadpoint_cycle_context"]["observed_at"] = datetime.now(timezone.utc)
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    leases = ownership.get_ev_ownerships(hass, entry)
    leases[physical_id] = {
        "owner": "powersync", "active_profile_id": "shared_ev_profile_a",
    }
    asyncio.run(executor.apply_preserve_home_battery(False, "B ended"))
    assert hold["active"] is True
    assert notifications == []
    leases.pop(physical_id)
    from power_sync.automations.actions import _dynamic_ev_state
    runtime = _dynamic_ev_state.setdefault(entry.entry_id, {})
    runtime[physical_id] = {"active": True, "active_profile_id": "shared_ev_profile_a"}
    try:
        asyncio.run(executor.apply_preserve_home_battery(False, "B ended"))
        assert hold["active"] is True
        assert notifications == []
    finally:
        runtime.pop(physical_id, None)
    asyncio.run(executor.apply_preserve_home_battery(False, "B ended"))
    assert hold["active"] is False
    assert notifications == [False]


@pytest.mark.parametrize("status,power,age,expected", [
    ("Connected", "3.5", 0, True),
    ("Charging", "0", 0, True),
    ("Complete", "unknown", 0, False),
    ("Connected", "0", -60, None),
    ("mystery", "NaN", 0, None),
    ("unknown", "-1", 0, None),
])
def test_generic_price_level_readback_is_conservative(status, power, age, expected):
    hass = _FakeHass()
    for entity_id, value in [("sensor.status", status), ("sensor.power", power)]:
        hass.states._states[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=value, attributes={"unit_of_measurement": "kW"},
            last_reported=datetime.now(timezone.utc) - timedelta(seconds=age),
        )
    assert ev_planner._generic_charger_charge_state(hass, {
        "charger_status_entity": "sensor.status", "charger_power_entity": "sensor.power",
    }) is expected


@pytest.mark.parametrize("owner,pending,retained", [
    (None, False, False), ("solar_surplus", False, False),
    ("price_level_opportunity", False, True), (None, True, True),
])
def test_generic_price_level_retires_stale_hold_only_after_ownership_ends(
    monkeypatch, fake_actions, owner, pending, retained,
):
    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = _FakeConfigEntry()
    entry.options = {"generic_charger_enabled": True, "generic_charger_status_entity": "sensor.status"}
    hass.states._states["sensor.status"] = SimpleNamespace(
        state="Stopped", attributes={}, last_reported=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    if owner:
        ownership = importlib.import_module("power_sync.automations.ev_ownership")
        ownership.claim_ev_ownership(hass, entry, "generic_ev", owner_mode=owner)
    runtime = dict(hass.data["power_sync"][entry.entry_id])
    hass.data["power_sync"][entry.entry_id] = runtime
    if pending:
        runtime["_pending_generic_ev_starts"] = {"generic_ev": {}}
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("generic_ev")
    state.is_charging = True
    state.charging_mode = "price_level_opportunity"
    executor._set_preserve_home_battery_intent("Charging")
    executor.get_charging_decision = AsyncMock(return_value=(False, "Above price cap", ""))
    executor._stop_charging = AsyncMock(return_value=False)
    executor._start_charging = AsyncMock()

    asyncio.run(executor.evaluate_all_vehicles(40))

    hold = runtime["scheduled_ev_preserve_state"]
    assert state.is_charging is retained
    assert hold["active"] is retained
    assert executor._stop_charging.await_count == int(retained)
    executor._start_charging.assert_not_awaited()


def test_shared_generic_stopped_readback_releases_only_origin_profile_hold(
    monkeypatch, fake_actions,
):
    """A selector handoff must not release another logical car's battery hold."""
    from power_sync.automations.ev_ownership import get_ev_ownerships

    hass = _FakeHass(price_settings={"preserve_home_battery": True})
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": True,
        "generic_charger_status_entity": "sensor.garage_status",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    })
    hass.states._states["sensor.garage_status"] = SimpleNamespace(
        state="Complete", attributes={}, last_reported=datetime.now(timezone.utc),
    )
    selector = SimpleNamespace(state="tank", attributes={})
    hass.states._states["sensor.connected_vehicle"] = selector
    leases = get_ev_ownerships(hass, entry)
    leases["generic_ev"] = {
        "owner": "powersync", "owner_mode": "price_level_opportunity",
        "active_profile_id": "shared_ev_profile_a",
    }
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", _no_vehicles)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    state = executor._get_or_create_vehicle_state("shared_ev_profile_a")
    state.is_charging = True
    executor._set_preserve_home_battery_intent("charging")
    hold = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert hold["active_profile_id"] == "shared_ev_profile_a"
    executor.get_charging_decision = AsyncMock(
        return_value=(True, "Cheap price", "price_level_opportunity")
    )
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()

    selector.state = "unknown"
    asyncio.run(executor.evaluate_all_vehicles(5))
    assert hold["active"] is True
    selector.state = "tesla"
    leases["generic_ev"]["active_profile_id"] = "shared_ev_profile_b"
    asyncio.run(executor.evaluate_all_vehicles(5))
    assert hold["active"] is True
    assert hold["active_profile_id"] == "shared_ev_profile_a"

    selector.state = "tank"
    leases["generic_ev"]["active_profile_id"] = "shared_ev_profile_a"
    asyncio.run(executor.evaluate_all_vehicles(5))
    assert hold["active"] is False
    assert state.is_charging is True
    executor._start_charging.assert_awaited_once_with(
        "price_level_opportunity", "Cheap price", vehicle_vin="shared_ev_profile_b",
    )
    executor._stop_charging.assert_not_awaited()


# Adapted from upstream fbdd9f7: EV preserve transition coverage.

@pytest.mark.parametrize("backend,physical_id", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
def test_shared_price_preserve_uses_physical_lease_on_handoff(backend, physical_id):
    from power_sync.automations.ev_ownership import get_ev_ownerships

    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    })
    selector = SimpleNamespace(state="tank", attributes={})
    hass.states._states["sensor.connected_vehicle"] = selector
    get_ev_ownerships(hass, entry)[physical_id] = {
        "owner": "powersync", "owner_mode": "price_level_opportunity",
        "active_profile_id": "shared_ev_profile_a",
    }
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._set_preserve_home_battery_intent("charging")
    hold = hass.data["power_sync"]["entry-1"]["scheduled_ev_preserve_state"]
    assert hold["active_profile_id"] == "shared_ev_profile_a"
    selector.state = "tesla"
    executor._clear_preserve_home_battery_intent("sibling stopped")
    assert hold["active"] is True

@pytest.mark.parametrize("mode", ["price_level", "scheduled", "smart_schedule"])
def test_preserve_transitions_wake_optimizer_once_per_effective_change(mode):
    """Each EV mode wakes execution; repeated evaluations do not issue more work."""
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    calls = []
    data = hass.data["power_sync"]["entry-1"]
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: calls.append(
            data["scheduled_ev_preserve_state"]["active"]
        )
    )
    if mode == "smart_schedule":
        executor = ev_planner.AutoScheduleExecutor(hass, entry, None)
        start = lambda: executor._set_active_charging_preserve_intent(VIN, "charging")
        stop = lambda: executor._clear_active_charging_preserve_intent(VIN, "stopped")
    else:
        cls = (ev_planner.PriceLevelChargingExecutor if mode == "price_level"
               else ev_planner.ScheduledChargingExecutor)
        executor = cls(hass, entry)
        start = lambda: executor._set_preserve_home_battery_intent("charging")
        stop = lambda: executor._clear_preserve_home_battery_intent("stopped")
    start()
    start()
    stop()
    stop()
    start()
    assert calls == [True, False, True]


def test_preserve_mode_handoff_does_not_release_battery():
    """Ending Price-Level must retain a simultaneous Scheduled preserve request."""
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    calls = []
    data = hass.data["power_sync"]["entry-1"]
    data["optimization_coordinator"] = SimpleNamespace(
        request_ev_preservation_refresh=lambda: calls.append(
            data["scheduled_ev_preserve_state"]["active"]
        )
    )
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    previous_price = ev_planner.get_price_level_executor()
    previous_scheduled = ev_planner.get_scheduled_charging_executor()
    ev_planner.set_price_level_executor(price)
    ev_planner.set_scheduled_charging_executor(scheduled)
    try:
        scheduled._set_preserve_home_battery_intent("scheduled")
        price._set_preserve_home_battery_intent("price accepted")
        price._clear_preserve_home_battery_intent("price rejected")
        assert calls == [True]
        assert data["scheduled_ev_preserve_state"]["source"] == "scheduled_charging"
        scheduled._clear_preserve_home_battery_intent("window ended")
        assert calls == [True, False]
    finally:
        ev_planner.set_price_level_executor(previous_price)
        ev_planner.set_scheduled_charging_executor(previous_scheduled)


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("priority", list(ev_planner.ChargingPriority))
@pytest.mark.parametrize(
    ("route", "price", "grid_import_limited", "demand_blocked", "source"),
    (
        ("standalone", 0, False, False, "grid_free"),
        ("standalone", 15, False, False, "solar_surplus"),
        ("standalone", None, False, False, "solar_surplus"),
        ("standalone", 0, True, False, "solar_surplus"),
        ("standalone", 0, False, True, "solar_surplus"),
        ("adopted", 0, False, False, "solar_surplus"),
        ("no-adoption", 0, False, False, "solar_surplus"),
        ("low-surplus", 0, False, False, "grid_free"),
        ("low-surplus", 15, False, False, "solar_surplus"),
        ("low-surplus", 0, True, False, "solar_surplus"),
        ("low-surplus", 0, False, True, "solar_surplus"),
        ("outside", 0, True, False, None),
        ("outside", -5, True, False, None),
        ("outside", 0, False, False, "grid_free"),
        ("outside-canonical", 20, False, False, "solar_surplus"),
        ("outside-unified", 20, False, False, None),
        ("outside-expensive-export", 20, False, False, None),
    ),
)
def test_smart_schedule_free_grid_preserves_adopted_solar(
    monkeypatch, backend, priority, route, price, grid_import_limited, demand_blocked, source,
):
    now = datetime(2026, 11, 21, 12, 46, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner, "_ha_local_now_naive", lambda: now.replace(tzinfo=None))
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner, "get_ev_location", AsyncMock(return_value="home"))
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(ev_pricing, "get_current_export_price", lambda *_: 45 if route == "outside-expensive-export" else 0)

    hass = _FakeHass(states={"sensor.selected": "a"})
    hass.data["power_sync"]["entry-1"]["automation_store"]._data["solar_surplus_config"] = {
        "enabled": True,
        "household_buffer_kw": 2.0,
        "allow_parallel_charging": True,
        "max_battery_charge_rate_kw": 15.0,
    }
    entry = _FakeConfigEntry()
    entry.options = {f"{backend}_charger_enabled": True, "sigenergy_charger_type": "evac"}
    vehicle = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}[backend]
    entry_data = hass.data["power_sync"][entry.entry_id]
    if route in {"adopted", "no-adoption", "outside-unified"}:
        entry_data["optimization_coordinator"] = SimpleNamespace(
            _enabled=True, _current_schedule=SimpleNamespace(last_updated=now),
            _adopted_smart_handover={},
        )
    if route == "adopted":
        vehicle = "shared_ev_profile_a"
        entry.options.update({
            "shared_loadpoint_connected_vehicle_entity": "sensor.selected",
            "shared_loadpoint_profile_a_name": "A", "shared_loadpoint_profile_a_state": "a",
            "shared_loadpoint_profile_b_name": "B", "shared_loadpoint_profile_b_state": "b",
        })
        selector = hass.states.get("sensor.selected")
        assert selector is not None
        selector.last_changed = now - timedelta(minutes=5)
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, "_is_grid_charging_blocked_at", lambda _: demand_blocked)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=planner)
    executor._get_vehicle_soc = AsyncMock(return_value=65)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._get_current_price = AsyncMock(return_value=None)

    async def mark_started(vehicle_id, settings, state, source, force_max_rate=False):
        state.is_charging = True
        return True

    executor._start_charging = AsyncMock(side_effect=mark_started)
    settings = ev_planner.AutoScheduleSettings(
        enabled=True,
        vehicle_id=vehicle,
        display_name="Test EV",
        target_soc=70,
        priority=priority,
        limit_grid_import=grid_import_limited,
        min_charge_amps=1,
    )
    if route.startswith('outside-'):
        settings.apply_canonical_source({
            'charge_from': 'cheapest', 'home_battery_floor': 0, 'grid_after_floor': False,
            'must_reach_by_departure': priority is ev_planner.ChargingPriority.TIME_CRITICAL,
        })
    state = executor.get_state(vehicle)
    state.last_plan_update = now.replace(tzinfo=None)
    draft = state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=vehicle,
        current_soc=65,
        target_soc=70,
        target_time=(now + timedelta(hours=17)).isoformat(),
        energy_needed_kwh=4.8,
        windows=[ev_planner.PlannedChargingWindow(
            start_time=(now + timedelta(minutes=13 if route.startswith("outside") else -13)).isoformat(),
            end_time=(now + timedelta(minutes=30)).isoformat(),
            source="solar_surplus",
            estimated_power_kw=7.0,
            estimated_energy_kwh=4.8,
            price_cents_kwh=0.0,
            reason="solar_forecast",
        )],
    )
    draft.standalone_no_grid = grid_import_limited

    if route == "adopted":
        from dataclasses import replace

        plan = replace(draft, windows=[replace(draft.windows[0], reason="optimizer", estimated_power_kw=2.4)])
        entry_data["optimization_coordinator"]._adopted_smart_handover[vehicle] = {
            "schedule_updated": now, "input_plan": draft, "plan": plan,
        }
        assert executor.get_execution_plan(vehicle, state) is plan
    else:
        assert executor.get_execution_plan(vehicle, state) is draft

    low_surplus = route == "low-surplus"
    asyncio.run(executor._evaluate_vehicle(vehicle, settings, {
        "battery_soc": 87 if low_surplus else 100,
        "solar_power": 11600,
        "load_power": 3100,
        "battery_power": -16000 if low_surplus else -2000,
        "grid_power": 7500 if low_surplus else -6500,
        "ev_power": 0,
    }, current_price_cents=price))

    if source is None:
        executor._start_charging.assert_not_awaited()
        assert state.last_decision == "waiting"
        return
    executor._start_charging.assert_awaited_once()
    call = executor._start_charging.await_args
    assert call is not None
    assert (call.args[0], call.args[3], call.kwargs["force_max_rate"]) == (vehicle, source, False)
    assert draft.windows[0].source == "solar_surplus"
    assert state.last_decision == "started"


def test_forecast_hour_key_uses_site_hour_in_half_hour_timezone(monkeypatch):
    zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: datetime(2026, 9, 17, tzinfo=zone))
    assert ev_planner._forecast_hour_key("2026-09-17T10:00:00+09:30") == (
        ev_planner._forecast_hour_key("2026-09-17T10:45:00+09:30")
    )
    assert ev_planner._forecast_hour_key("2026-09-17T10:00:00") == (
        ev_planner._forecast_hour_key("2026-09-17T10:45:00+09:30")
    )


def test_price_interval_clips_by_instant_across_dst_fold(monkeypatch):
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 40, tzinfo=zone, fold=0)
    instant = start.astimezone(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start)
    prices = [ev_planner.PriceForecast(start.isoformat(), 20, 0, "forecast",
              (instant + timedelta(minutes=60)).astimezone(zone).isoformat())]
    now = (instant + timedelta(minutes=10)).astimezone(zone)
    departure = (instant + timedelta(minutes=40)).astimezone(zone)
    assert ev_planner._bounded_price_interval(prices, 0, now, departure) == (
        instant + timedelta(minutes=10), instant + timedelta(minutes=40))


@pytest.mark.parametrize("month, day, minute", [(9, 17, 0), (11, 1, 40)])
def test_price_intervals_split_at_reservations_and_dst(monkeypatch, month, day, minute):
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, month, day, 1, minute, tzinfo=zone, fold=0).astimezone(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start.astimezone(zone))
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=6)
    reservations = ev_planner._EVPowerReservations(
        (start + timedelta(minutes=10), start + timedelta(minutes=30)), (3.0, 0.0)
    )
    end = start + timedelta(minutes=60)
    prices = [ev_planner.PriceForecast(start.isoformat(), 20, 0, "forecast", end.isoformat())]
    result = planner._planning_price_intervals(prices, reservations)
    boundaries = {start, end, *reservations.times}
    if month == 11:
        boundaries.add(start + timedelta(minutes=20))  # local fall-back
    ordered = sorted(boundaries)
    assert [(datetime.fromisoformat(p.hour), datetime.fromisoformat(p.end_time)) for p in result] == list(zip(ordered, ordered[1:]))


@pytest.mark.parametrize("strategy", ["cost_optimized", "solar_preferred", "time_critical", "solar_only"])
@pytest.mark.parametrize("other_simultaneous_kw", [0.0, 2.0])
@pytest.mark.parametrize("month, day, minute", [(9, 17, 0), (11, 1, 40)])
def test_planning_shares_only_concurrent_ev_window_power(
    monkeypatch, strategy, other_simultaneous_kw, month, day, minute,
):
    eastern = ZoneInfo("America/New_York")
    start = datetime(2026, month, day, 1, minute, tzinfo=eastern, fold=0)
    utc_start = start.astimezone(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: start)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(eastern), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry(), grid_capacity_kw=6.0)
    executor = ev_planner.AutoScheduleExecutor(planner.hass, planner.config_entry, planner)
    def stamp(minutes):
        return (utc_start + timedelta(minutes=minutes)).astimezone(eastern).isoformat()
    def reserve(vehicle, windows):
        executor._settings[vehicle] = SimpleNamespace(enabled=True)
        selected = [SimpleNamespace(start_time=stamp(a), end_time=stamp(b), estimated_power_kw=power)
                    for a, b, power in windows]
        executor._state[vehicle] = SimpleNamespace(last_decision="charging", current_plan=SimpleNamespace(windows=selected))

    # Equal adjacent 3 kW windows from one car, then a disjoint later window.
    # A duplicate overlapping record for the same physical car also cannot add a second draw.
    reserve("car-a", [(0, 15, 3), (15, 30, 3), (25, 31, 2), (45, 55, 3)])
    if other_simultaneous_kw:
        reserve("car-c", [(10, 20, other_simultaneous_kw)])
    reservations = executor._other_planned_ev_power_schedule("car-b")
    expected = [6.0 - (3 if minute < 30 or 45 <= minute < 55 else 2 if minute == 30 else 0)
                - (other_simultaneous_kw if 10 <= minute < 20 else 0) for minute in range(60)]
    # Reservation boundaries fall inside one tariff interval, including across DST.
    prices = [ev_planner.PriceForecast(stamp(0), 20.0, 0.0, "forecast", stamp(60))]
    surplus = [ev_planner.SurplusForecast(stamp(minute), 6, 0, 6, 1) for minute in (0, 20)]
    plan = asyncio.run(getattr(planner, "_plan_" + strategy)(
        vehicle_id="car-b", current_soc=20, target_soc=80,
        target_time=datetime.fromisoformat(stamp(60)), energy_needed_kwh=10.0,
        charger_power_kw=6.0, price_forecast=prices, minimum_charging_power_kw=1.0,
        surplus_forecast=surplus if strategy == "solar_only" else [],
        reserved_ev_power_schedule=reservations,
    ))

    def instant(value):
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=eastern)).astimezone(timezone.utc)

    draws = []
    for minute in range(60):
        at = utc_start + timedelta(minutes=minute, seconds=30)
        draws.append(sum(w.estimated_power_kw for w in plan.windows
                         if instant(w.start_time) <= at < instant(w.end_time)))
    assert draws == pytest.approx(expected)
    assert plan.estimated_grid_kwh + plan.estimated_solar_kwh == pytest.approx(sum(expected) / 60)


def _adelaide_executor_plan(monkeypatch, now, departure, priority, *, amber_rates=(), pv_kw=(), price_cap=20, tariff_schedule=None):
    """Run real plan regeneration, replacing only external time/forecast inputs."""
    zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(zone), raising=False)
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.data = {"amber_api_token": "fixture"}
    entry_data = hass.data["power_sync"][entry.entry_id]
    entry_data["automation_store"].get_custom_tariff = lambda: None
    if tariff_schedule is not None:
        entry_data["tariff_schedule"] = tariff_schedule
    if amber_rates:
        rows = [
            dict(nemTime=(start.astimezone(timezone.utc) + timedelta(minutes=minute)).isoformat(),
                 duration=30, channelType=channel, perKwh=price)
            for start, buy, sell in amber_rates
            for minute in (30, 60)
            for channel, price in (("general", buy), ("feedIn", -sell))
        ]
        entry_data["amber_coordinator"] = SimpleNamespace(data={"forecast": rows})
    planner = ev_planner.ChargingPlanner(hass, entry, grid_capacity_kw=6)
    surplus = planner.surplus_forecaster
    surplus.load_estimator.update_from_history = AsyncMock()
    surplus.load_estimator.estimate_load_at_hour = lambda _hour: (0.0, 1.0)
    surplus.solar_forecaster.get_solar_forecast = AsyncMock(
        return_value=[{"pv_estimate_kw": power} for power in pv_kw],
    )
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    vehicle_id = "generic_ev"
    settings = ev_planner.AutoScheduleSettings(
        vehicle_id=vehicle_id, charger_type="generic", max_charge_amps=26,
        voltage=230, enabled=True, target_soc=80, departure_time=departure,
        departure_days=[now.weekday()], priority=ev_planner.ChargingPriority(priority),
        max_grid_price_cents=price_cap,
    )
    state = ev_planner.AutoScheduleState(vehicle_id)
    executor._settings[vehicle_id] = settings
    executor._state[vehicle_id] = state
    asyncio.run(executor._regenerate_plan(
        vehicle_id, settings, state, current_soc=50,
        charger_capability={"capability_known": False},
    ))
    assert state.current_plan is not None
    return state.current_plan


def _adelaide_window_bounds(window):
    def utc(stamp):
        value = datetime.fromisoformat(stamp)
        return (value if value.tzinfo else value.replace(tzinfo=ZoneInfo("Australia/Adelaide"))).astimezone(timezone.utc)

    return utc(window.start_time), utc(window.end_time)


@pytest.mark.parametrize("priority", ["cost_optimized", "solar_preferred", "time_critical"])
def test_adelaide_amber_second_fold_plans_only_remaining_time(monkeypatch, priority):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 4, 5, 2, 20, tzinfo=zone, fold=1)
    plan = _adelaide_executor_plan(
        monkeypatch, now, "03:00", priority,
        amber_rates=[(now.replace(minute=0), 10, 0)],
    )
    assert [_adelaide_window_bounds(w) for w in plan.windows] == [
        (now.astimezone(timezone.utc), now.replace(hour=3, minute=0).astimezone(timezone.utc)),
    ]
    assert plan.estimated_grid_kwh == pytest.approx(5.98 * 40 / 60)


def test_adelaide_amber_forecast_reaches_departure_after_fall_back(monkeypatch):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 4, 5, 1, 50, tzinfo=zone)
    plan = _adelaide_executor_plan(
        monkeypatch, now, "03:20", "cost_optimized",
        amber_rates=[(now.replace(hour=hour, minute=0, fold=fold), buy, 0)
                     for hour, fold, buy in ((1, 0, 50), (2, 0, 50), (2, 1, 50), (3, 0, 10))],
    )
    assert [_adelaide_window_bounds(w) for w in plan.windows] == [
        tuple(now.replace(hour=3, minute=minute).astimezone(timezone.utc) for minute in (0, 20)),
    ]


@pytest.mark.parametrize("site_tou", [False, True])
def test_adelaide_amber_tou_fallback_does_not_repeat_spring_forward_window(monkeypatch, site_tou):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 10, 4, 1, tzinfo=zone)
    plan = _adelaide_executor_plan(
        monkeypatch, now, "04:00", "time_critical",
        tariff_schedule={"buy_rates": {"ALL": 25}, "sell_rates": {"ALL": 8}} if site_tou else None,
    )
    start = now.astimezone(timezone.utc)
    assert [_adelaide_window_bounds(w) for w in plan.windows] == [
        (start + timedelta(hours=h), start + timedelta(hours=h + 1)) for h in range(2)
    ]
    assert plan.estimated_grid_kwh == pytest.approx(5.98 * 2)


@pytest.mark.parametrize("priority", ["solar_only", "solar_preferred"])
@pytest.mark.parametrize("opens_at_boundary", [False, True])
def test_adelaide_solar_forecast_observes_amber_export_boundary(monkeypatch, priority, opens_at_boundary):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 7, 3, 10, 20, tzinfo=zone)
    hourly_export = (100, 1) if opens_at_boundary else (1, 100)
    plan = _adelaide_executor_plan(
        monkeypatch, now, "12:00", priority, pv_kw=(4, 0),
        amber_rates=[(now.replace(hour=hour, minute=0), 50, sell)
                     for hour, sell in zip((10, 11), hourly_export)],
    )
    boundary = now.replace(hour=11, minute=0).astimezone(timezone.utc)
    expected = ((boundary, boundary + timedelta(minutes=20)) if opens_at_boundary
                else (now.astimezone(timezone.utc), boundary))
    assert [(_adelaide_window_bounds(w), w.source, w.price_cents_kwh) for w in plan.windows] == [
        (expected, "solar_surplus", 1),
    ]


def test_adelaide_solar_preferred_uses_unoccupied_remainder_of_cheap_amber_hour(monkeypatch):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 7, 3, 10, 20, tzinfo=zone)
    plan = _adelaide_executor_plan(
        monkeypatch, now, "12:00", "solar_preferred", pv_kw=(4, 0),
        amber_rates=[(now.replace(hour=hour, minute=0), buy, 1)
                     for hour, buy in ((10, 50), (11, 10))],
    )
    end_solar = now.replace(hour=11).astimezone(timezone.utc)
    end_grid = now.replace(hour=12, minute=0).astimezone(timezone.utc)
    assert [_adelaide_window_bounds(w) for w in plan.windows if w.source.startswith("grid")] == [
        (end_solar, end_grid),
    ]
    assert plan.estimated_grid_kwh == pytest.approx(5.98 * 40 / 60)
    assert plan.estimated_solar_kwh == pytest.approx(3.45)


@pytest.mark.parametrize("mode", ["price_level", "scheduled"])
@pytest.mark.parametrize("shared,selected,smart_vehicle", [(False, None, VIN), (True, VIN, VIN), (True, None, VIN), (True, "other", VIN)])
def test_smart_preserve_restored_when_other_mode_clears(monkeypatch, mode, shared, selected, smart_vehicle):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    data = hass.data["power_sync"]["entry-1"]
    calls = []
    data["optimization_coordinator"] = SimpleNamespace(request_ev_preservation_refresh=lambda: calls.append(data["scheduled_ev_preserve_state"]["active"]))
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    cls = ev_planner.PriceLevelChargingExecutor if mode == "price_level" else ev_planner.ScheduledChargingExecutor
    other = cls(hass, entry)
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: smart)
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "_selected_shared_coordinated_vehicle", lambda *_: (shared, selected))
    source = "price_level_charging" if mode == "price_level" else "scheduled_charging"
    data["scheduled_ev_preserve_state"] = {"active": True, "source": source}
    other._preserve_home_battery_active = True
    smart._set_active_charging_preserve_intent(smart_vehicle, "smart charging")
    other._clear_preserve_home_battery_intent("other ended")
    state = data["scheduled_ev_preserve_state"]
    if not shared or selected == smart_vehicle:
        assert state["active"] is True
        assert state["source"] == "smart_schedule"
        assert calls == []
    else:
        assert state["active"] is False


@pytest.mark.parametrize("mode", ["price_level", "scheduled"])
def test_smart_preserve_reactivation_notifies_optimizer(monkeypatch, mode):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    data = hass.data["power_sync"]["entry-1"]
    calls = []
    data["optimization_coordinator"] = SimpleNamespace(request_ev_preservation_refresh=lambda: calls.append(data["scheduled_ev_preserve_state"]["active"]))
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    smart._active_charging_preserve_vehicles.add(VIN)
    other = (ev_planner.PriceLevelChargingExecutor if mode == "price_level" else ev_planner.ScheduledChargingExecutor)(hass, entry)
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: smart)
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "_selected_shared_coordinated_vehicle", lambda *_: (False, None))
    data["scheduled_ev_preserve_state"] = {"active": False, "source": None}
    other._clear_preserve_home_battery_intent("other ended")
    assert calls == [True]
    assert data["scheduled_ev_preserve_state"]["source"] == "smart_schedule"


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("mode", ["price_level", "scheduled"])
@pytest.mark.parametrize("selector,expected", [("tank", True), ("tesla", False), ("unknown", False)])
def test_smart_preserve_handoff_uses_real_shared_selector(monkeypatch, backend, mode, selector, expected):
    hass = _FakeHass()
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac",
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_vehicle",
        "shared_loadpoint_profile_a_name": "Tank",
        "shared_loadpoint_profile_a_state": "tank",
        "shared_loadpoint_profile_b_name": "Tesla",
        "shared_loadpoint_profile_b_state": "tesla",
    })
    hass.states._states["sensor.connected_vehicle"] = SimpleNamespace(state=selector, attributes={})
    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
    smart._active_charging_preserve_vehicles.add("shared_ev_profile_a")
    other = (ev_planner.PriceLevelChargingExecutor if mode == "price_level" else ev_planner.ScheduledChargingExecutor)(hass, entry)
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: smart)
    monkeypatch.setattr(ev_planner, "get_price_level_executor", lambda: None)
    monkeypatch.setattr(ev_planner, "get_scheduled_charging_executor", lambda: None)
    data = hass.data["power_sync"]["entry-1"]
    data["scheduled_ev_preserve_state"] = {"active": True, "source": "price_level_charging" if mode == "price_level" else "scheduled_charging"}
    other._clear_preserve_home_battery_intent("other ended")
    state = data["scheduled_ev_preserve_state"]
    assert state["active"] is expected
    if expected:
        assert state["source"] == "smart_schedule"
        assert state["active_profile_id"] == "shared_ev_profile_a"
