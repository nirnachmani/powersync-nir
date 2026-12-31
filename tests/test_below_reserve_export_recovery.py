"""Solar recovery must not depend on an export bid the battery cannot execute."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from test_battery_optimizer_export_guard import battery_optimizer_module  # noqa: F401

N = 24  # One-hour slots from 09:00.
EVENING = range(8, 12)
START = datetime(2026, 12, 29, 9, tzinfo=timezone.utc)


def recovery_plan(module, *, cost=.0006, soc=.10, solar_kw=10., midday_export=.01,
                  block_solar=False, export_floor=None, grid_charge=False):
    optimizer = module.BatteryOptimizer(
        capacity_wh=50_000, max_charge_w=16_000, max_discharge_w=16_000,
        max_grid_export_w=5_000, backup_reserve=.15, hardware_reserve=.05,
        interval_minutes=60, horizon_hours=N,
    )
    result = optimizer.optimize(
        import_prices=[.60 if i in EVENING else .10 for i in range(N)],
        export_prices=[.40 if i in EVENING else midday_export for i in range(N)],
        solar_forecast=[solar_kw if i < EVENING.start else 0. for i in range(N)],
        load_forecast=[1.] * N, current_soc=soc, acquisition_cost_kwh=cost,
        schedule_timestamps=[START + timedelta(hours=i) for i in range(N)],
        allow_battery_export=True, allow_grid_charge=grid_charge,
        priority_export_slots=[i in EVENING for i in range(N)], priority_export_enabled=True,
        block_battery_charge=[block_solar and i < EVENING.start for i in range(N)],
        export_reserve_floor=export_floor,
    )
    assert result.feasible and not result.degraded and result.solver_used == 'highs', result.lp_stats
    return result


def evening_export_kwh(result):
    return sum(result.battery_to_grid_w[i] for i in EVENING) / 1000


@pytest.mark.parametrize('cost', [.0006, .009, .011, .05])
def test_solar_recharge_restores_evening_export(battery_optimizer_module, cost):
    result = recovery_plan(battery_optimizer_module, cost=cost)
    kwh = evening_export_kwh(result)
    assert kwh > 15., kwh
    assert result.schedule.actions[0].action != 'export'
    assert max(result.grid_export_w) <= 5_000.2


def test_evening_export_matches_a_start_just_above_reserve(battery_optimizer_module):
    below = recovery_plan(battery_optimizer_module, soc=.149)
    above = recovery_plan(battery_optimizer_module, soc=.151)
    assert evening_export_kwh(below) == pytest.approx(evening_export_kwh(above), abs=.2)


@pytest.mark.parametrize('options', [{'solar_kw': 0.}, {'block_solar': True}])
def test_evening_export_needs_eligible_refill(battery_optimizer_module, options):
    result = recovery_plan(battery_optimizer_module, **options)
    assert evening_export_kwh(result) == pytest.approx(0., abs=.01)
    assert not any(action.action == 'export' for action in result.schedule.actions)


def test_profitable_export_bids_do_not_double_as_assumed_grid_refills(battery_optimizer_module):
    result = recovery_plan(battery_optimizer_module, solar_kw=0., midday_export=.30, grid_charge=True)
    assert evening_export_kwh(result) == pytest.approx(0., abs=.01)
    assert not any(action.action == 'export' for action in result.schedule.actions)


def test_recovery_keeps_the_exact_floor_of_the_export_slot(battery_optimizer_module):
    floors = [.15] * N
    floors[EVENING.start] = .80
    result = recovery_plan(battery_optimizer_module, midday_export=.30, export_floor=floors)
    for i, action in enumerate(result.schedule.actions):
        if action.action == 'export':
            assert action.soc is not None and action.soc >= floors[i] - 1e-4
    assert result.battery_to_grid_w[EVENING.start] == pytest.approx(0., abs=.01)
    assert evening_export_kwh(result) > 0.
