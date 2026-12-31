"""Acquisition pricing and discharge provenance regressions for upstream #384."""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_battery_export_allowed_slots import (
    _FakeBattery,
    _execution_coordinator,
    _provenance_coordinator,
    opt_module,
)

CAPACITY_WH = 20_000


def _site(opt_module, *, solar=8.0, grid=1.0, grid_cost=0.02, unknown=5.0):
    c = _provenance_coordinator(opt_module)
    c.battery_system = "sigenergy"
    c._config.backup_reserve = 0.35
    c._battery_provenance_available = True
    c._battery_provenance_solar_kwh = solar
    c._battery_provenance_grid_kwh = grid
    c._battery_provenance_grid_cost = grid_cost
    c._battery_provenance_unknown_kwh = unknown
    c._reconcile_battery_provenance((solar + grid + unknown) / 20, CAPACITY_WH, reason="startup")
    return c


def _discharge(c, energy, export, soc, *, gap=False):
    c._record_battery_provenance_interval(
        solar_charge_kwh=0.0, grid_charge_kwh=0.0, grid_charge_cost=0.0,
        discharge_kwh=energy, battery_export_kwh=export,
        current_soc=soc, capacity_wh=CAPACITY_WH, telemetry_gap=gap,
    )


def _mix(c):
    return (c._battery_provenance_solar_kwh, c._battery_provenance_grid_kwh,
            c._battery_provenance_unknown_kwh, c._battery_provenance_grid_cost)


def test_partial_soc_catchup_does_not_restore_spent_solar_or_invent_unknown(opt_module):
    c = _site(opt_module, solar=8.0, grid=7.0, grid_cost=2.1, unknown=1.0)
    _discharge(c, 4.0, 0.0, 0.80)  # Home use, unchanged SOC.
    assert _mix(c) == pytest.approx((6.0, 5.25, 0.75, 1.575))
    _discharge(c, 3.0, 3.0, 0.72)  # Export, SOC moves but still lags 9 kWh.
    assert _mix(c) == pytest.approx((3.0, 5.25, 0.75, 1.575))
    c._reconcile_battery_provenance(0.60, CAPACITY_WH, reason="optimizer_run")
    assert _mix(c) == pytest.approx((3.0, 5.25, 0.75, 1.575))
    _discharge(c, 0, 0, 0.40)  # SOC falls farther than the measured discharge.
    assert _mix(c) == pytest.approx((8 / 3, 14 / 3, 2 / 3, 1.4))
    _discharge(c, 3.0, 3.0, 0.25)
    assert _mix(c) == pytest.approx((0.0, 4.375, 0.625, 1.3125))


@pytest.mark.parametrize("gap", [False, True], ids=["rising-soc", "telemetry-gap"])
def test_discharge_does_not_hide_unmeasured_energy_after_a_boundary(opt_module, gap):
    c = _site(opt_module, solar=8.0, grid=7.0, grid_cost=2.1, unknown=1.0)
    _discharge(c, 4.0, 4.0, 0.65)
    _discharge(c, 1.0, 1.0, 0.70 if not gap else 0.60, gap=gap)
    # No restoration of measured solar, but a true increase/gap remains unknown.
    assert _mix(c) == pytest.approx((3.0, 7.0, 4.0 if not gap else 2.0, 2.1))


def test_unknown_inside_sell_floor_does_not_cancel_amber_export(opt_module, monkeypatch):
    c = _site(opt_module)
    cost = c._acquisition_cost_for_run(import_prices=[0.31], current_soc=0.70, capacity_wh=CAPACITY_WH)
    for name in ("battery_optimizer", "schedule_reader"):
        monkeypatch.delitem(sys.modules, f"power_sync.optimization.{name}", raising=False)
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    assert module.HIGHS_AVAILABLE
    optimizer = module.BatteryOptimizer(
        capacity_wh=CAPACITY_WH, max_charge_w=5000, max_discharge_w=5000, max_grid_export_w=2000,
        backup_reserve=0.35, hardware_reserve=0.10, efficiency=1.0, terminal_weight=0.0,
        interval_minutes=5, horizon_hours=1, allow_greedy_fallback=False,
    )
    slot = datetime(2026, 12, 8, 10, 5, tzinfo=timezone.utc)
    stamps = [slot + timedelta(minutes=5 * i) for i in range(12)]
    result = optimizer.optimize(
        import_prices=[0.31] * 12, export_prices=[0.08] * 12, solar_forecast=[0] * 12,
        load_forecast=[0] * 12, current_soc=0.70, allow_battery_export=True, allow_grid_charge=False,
        acquisition_cost_kwh=cost, schedule_timestamps=stamps,
    )
    assert result.feasible and result.solver_used == "highs"

    class Battery(_FakeBattery):
        async def force_discharge(self, duration_minutes=60, power_w=5000,
                                  _extend_hardware=False, _tariff_duration=None,
                                  *, battery_discharge_w=None):
            return await super().force_discharge(duration_minutes, power_w, _extend_hardware, _tariff_duration)

    monkeypatch.setattr(opt_module.dt_util, "now", lambda: slot)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: slot)
    for live_soc, calibrating, expected in [(0.70, False, 1), (0.34, False, 0), (0.70, True, 0)]:
        battery = Battery()
        dispatch = _execution_coordinator(opt_module, battery, soc=live_soc)
        dispatch.battery_system = "sigenergy"
        dispatch._enabled = dispatch._is_dynamic_pricing = True
        dispatch._entry.options["electricity_provider"] = "amber"
        dispatch._config.backup_reserve = 0.35
        dispatch._config.battery_capacity_wh = CAPACITY_WH
        if calibrating:
            dispatch.hass.data.setdefault("power_sync", {}).setdefault(dispatch.entry_id, {})[
                "calibration_suspected"
            ] = True
        dispatch._current_schedule = result.schedule
        dispatch._last_optimizer_result = result
        dispatch._last_settlement_price_timestamps = stamps
        dispatch._last_settlement_export_prices = [0.08] * 12
        dispatch.price_coordinator = SimpleNamespace(data={"current": [{
            "type": "CurrentInterval", "channelType": "feedIn",
            "nemTime": stamps[1].isoformat(), "perKwh": -8.0,
        }]})

        async def run_current_slot():
            dispatch._execute_lock = asyncio.Lock()
            dispatch._optimization_lock = asyncio.Lock()
            await dispatch._execute_cached_current_action_if_changed()

        asyncio.run(run_current_slot())
        assert len(battery.force_discharge_calls) == expected
        if expected:
            assert battery.force_discharge_calls[0][1] == 2000
    assert sum(result.battery_to_grid_w) / 12_000 == pytest.approx(2.0)
    assert cost == pytest.approx(0.02 / 9)
    assert min(action.soc for action in result.schedule.actions if action.soc is not None) >= 0.35 - 1e-6


def test_unknown_above_eased_floor_is_priced_and_never_grants_zero_cost_authority(opt_module):
    c = _site(opt_module, grid_cost=0.0)
    c._auto_apply_reserve_enabled = True
    c._manual_backup_reserve = 0.20
    cost = c._acquisition_cost_for_run(import_prices=[0.31], current_soc=0.70, capacity_wh=CAPACITY_WH)
    assert cost == pytest.approx(0.31 / 10)
    assert not c._last_acquisition_cost_known_zero
    c._auto_apply_reserve_enabled = False
    cost = c._acquisition_cost_for_run(import_prices=[0.31], current_soc=0.70, capacity_wh=CAPACITY_WH)
    assert cost == 0.0 and not c._last_acquisition_cost_known_zero
    assert c._last_acquisition_cost_diagnostics["unknown_carry_over_kwh"] == 0.0


def test_only_unknown_energy_still_uses_median(opt_module):
    c = _site(opt_module, solar=0, grid=0, grid_cost=0)
    assert c._acquisition_cost_for_run(
        import_prices=[0.31], current_soc=0.25, capacity_wh=CAPACITY_WH,
    ) == pytest.approx(0.31)
    assert not c._last_acquisition_cost_known_zero
