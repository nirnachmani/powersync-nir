"""End-to-end LP tests for EV charging co-optimized with the home battery.

Scenario throughout: a tight site import limit that the battery alone would
happily saturate. Before the EV was modeled, the LP planned battery charge
against the whole limit and the car silently ate into it at runtime.
"""

from __future__ import annotations

import importlib
import math
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
_SENTINEL = object()
_STUBS = (
    "homeassistant",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.ev_load_plan",
    "power_sync.optimization.schedule_reader",
)


@pytest.fixture()
def optimizer_module():
    saved = {name: sys.modules.get(name, _SENTINEL) for name in _STUBS}
    for name in _STUBS:
        sys.modules.pop(name, None)
    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: datetime(2026, 8, 19, tzinfo=timezone.utc)
    dt.utcnow = dt.now
    dt.UTC = timezone.utc
    util.dt = dt
    ha.util = util
    sys.modules.update(
        {"homeassistant": ha, "homeassistant.util": util, "homeassistant.util.dt": dt}
    )
    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules["power_sync"] = package
    sys.modules["power_sync.optimization"] = optimization
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    try:
        yield module
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


@pytest.mark.parametrize('departure_minute, expected_shortfall', [(10, .49), (15, 1.0 - .51)])
def test_smart_deadline_never_credits_elapsed_first_slot(optimizer_module, departure_minute, expected_shortfall):
    mod = optimizer_module
    planner = importlib.import_module('power_sync.optimization.ev_load_plan')
    start = datetime(2026, 12, 9, 8, 5, tzinfo=timezone.utc)
    now = start + timedelta(minutes=4, seconds=54)
    stamps = [start + timedelta(minutes=5 * i) for i in range(12)]
    target = .5 if departure_minute == 10 else 1.
    plan = planner.ev_plan_from_demand(vehicle_id='ev', energy_needed_kwh=target,
        charger_power_kw=6., schedule_timestamps=stamps, deadline=start.replace(minute=departure_minute),
        horizon_end=start+timedelta(hours=1), decision_time=now, charge_efficiency=1.,
        window_source=('grid_cheapest',)*12, allow_battery=(False,)*12)
    optimizer = mod.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_grid_import_w=7000)
    result = optimizer.optimize(import_prices=[.2]*12, export_prices=[0.]*12,
        solar_forecast=[0.]*12, load_forecast=[0.]*12, current_soc=.5,
        schedule_timestamps=stamps, ev_plan=plan)
    assert result.feasible
    assert result.ev_solver_deadlines['ev'][0][2] == pytest.approx(expected_shortfall)


@pytest.mark.parametrize('prices, expected_slot', [((.32, .35), 0), ((.35, .32), 1)])
def test_smart_grid_cost_uses_remaining_energy_in_current_slot(optimizer_module, prices, expected_slot):
    planner = importlib.import_module('power_sync.optimization.ev_load_plan')
    start = datetime(2026, 12, 9, 8, 5, tzinfo=timezone.utc)
    stamps = [start + timedelta(minutes=5 * i) for i in range(12)]
    plan = planner.ev_plan_from_demand(
        vehicle_id='ev', energy_needed_kwh=.4, charger_power_kw=6.,
        schedule_timestamps=stamps, deadline=stamps[2], horizon_end=start + timedelta(hours=1),
        decision_time=start + timedelta(minutes=1), charge_efficiency=1.,
        window_source=('grid_shoulder',) * 12, allow_battery=(False,) * 12,
    )
    optimizer = optimizer_module.BatteryOptimizer(
        interval_minutes=5, horizon_hours=1, max_grid_import_w=7000,
    )
    result = optimizer.optimize(
        import_prices=[*prices, *([.50] * 10)], export_prices=[0.] * 12,
        solar_forecast=[0.] * 12, load_forecast=[0.] * 12, current_soc=.5,
        schedule_timestamps=stamps, ev_plan=plan, allow_grid_charge=False,
    )
    assert result.feasible and not result.degraded
    grid = result.ev_source_by_vehicle_w['ev']['grid']
    assert grid[expected_slot] > 4700
    assert grid[1 - expected_slot] == pytest.approx(0.)
    assert result.ev_solver_deadlines['ev'][0][2] == pytest.approx(0.)


@pytest.mark.parametrize('case', ['running', 'idle', 'blocked', 'gap', 'at_minimum', 'long_slot'])
def test_paid_smart_only_moves_adjacent_paid_energy_to_protect_a_running_minimum(optimizer_module, case):
    from dataclasses import replace

    planner = importlib.import_module('power_sync.optimization.ev_load_plan')
    profile = 'shared_ev_profile_a'
    start = datetime(2026, 12, 9, 8, 5, tzinfo=timezone.utc)
    stamps = [start + timedelta(minutes=5 * i) for i in range(12)]
    now = start + timedelta(seconds=270 if case != 'long_slot' else 100)
    target = .115 if case == 'at_minimum' else .4
    plan = planner.ev_plan_from_demand(vehicle_id=profile,
        energy_needed_kwh=target, charger_power_kw=6., min_power_kw=1.38,
        schedule_timestamps=stamps, deadline=stamps[3], decision_time=now,
        horizon_end=start + timedelta(hours=1), charge_efficiency=1.,
        max_power_by_slot_kw=[0. if case == 'blocked' else 6., 0. if case == 'gap' else 6., 6.],
        allow_grid=(case != 'blocked', True, True), allow_battery=(False,) * 12,
        initially_charging=case != 'idle', window_source=('grid_offpeak',) * 12)
    plan = replace(plan, smart_paid_continuity=case != 'idle')
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=1,
        max_grid_import_w=7000, max_charge_w=0, max_discharge_w=0)
    result = optimizer.optimize(import_prices=[.225, .21, .20 if case == 'gap' else .30] + [.5] * 9,
        export_prices=[0.] * 12,
        solar_forecast=[0.] * 12, load_forecast=[0.] * 12, current_soc=.5,
        allow_grid_charge=False, schedule_timestamps=stamps, ev_plan=plan)
    assert result.feasible and not result.degraded
    grid = result.ev_source_by_vehicle_w[profile]['grid']
    assert grid[0] == pytest.approx(1380. if case == 'running' else 0.)
    if case == 'running':
        assert grid[1] == pytest.approx(4662.)
        assert profile in result.lp_stats['ev_smart_paid_continuations']
    else:
        assert profile not in result.lp_stats['ev_smart_paid_continuations']
    assert result.ev_solver_deadlines[profile][0][2] == pytest.approx(0.)


# 16.1 kW site import limit, 14.7 kW battery charge capability: the battery
# alone can nearly saturate the connection.
def _optimizer(module, *, max_grid_import_w=16_100):
    return module.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=14_700,
        max_discharge_w=10_000,
        max_grid_import_w=max_grid_import_w,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=8,
    )


@pytest.mark.parametrize('peak,disable_idle', [(True, False), (False, False), (True, True)])
def test_boost_permission_respects_joint_dispatch_near_export_reserve(
    optimizer_module, peak, disable_idle,
):
    module = optimizer_module
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    window = (True,) * 24 + (False,) * 48
    car = module.EVChargePlan(
        vehicle_id='car', max_power_kw=(7.,) * 24 + (0.,) * 48,
        energy_needed_kwh=13., min_power_kw=1.38, charge_efficiency=1.,
        allow_grid=window, allow_battery=window, allow_solar=window,
        smart_boost_cutoff_soc=.40, window_source=('grid_cheapest',) * 24 + ('',) * 48,
    )
    optimizer = module.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=20_000, max_discharge_w=10_000,
        max_grid_import_w=14_200, backup_reserve=.81, hardware_reserve=.05,
        interval_minutes=5, horizon_hours=6,
    )
    result = optimizer.optimize(
        import_prices=([.12] * 24 + [.45] * 48) if peak else ([.45] * 24 + [.12] * 48),
        export_prices=[0.] * 72, solar_forecast=[0.] * 72,
        load_forecast=[1.] * 24 + [8. if peak else 1.] * 48,
        current_soc=.80 if peak else .95, allow_grid_charge=True, disable_idle=disable_idle,
        schedule_timestamps=[start + timedelta(minutes=i * 5) for i in range(72)],
        ev_plan=car, native_ac_output_limit_w=10_000,
    )
    assert result.feasible and not result.degraded
    actions = [a for a in result.schedule.actions[:24] if a.ev_charge_w > 0]
    assert sum(a.ev_charge_w for a in actions) / 12000 == pytest.approx(13., abs=.001)
    sources = result.ev_source_by_vehicle_w['car']
    if disable_idle:
        assert not any(a.action == 'idle' for a in actions)
    elif peak:
        assert sum(sources['grid']) / 12000 == pytest.approx(13., abs=.001)
        holds = [a for a in actions if a.action != 'charge']
        assert holds and all(a.action == 'idle' and a.reason == 'ev_grid_battery_hold'
                             and a.battery_discharge_w == 0 for a in holds)
    else:
        assert sum(sources['battery']) > 1000
        assert all(a.action == 'self_consumption' for a, w in zip(
            result.schedule.actions, sources['battery']) if w > 100)


def test_ev_grid_refill_hold_preserves_solar_not_manual_standby(optimizer_module):
    optimizer = _optimizer(optimizer_module)
    schedule = optimizer._build_schedule(
        n=4, grid_import=[5., 5., 1., 4.], grid_export=[0.] * 4,
        battery_charge=[0., 0., 0., 3.], battery_discharge=[0.] * 4,
        solar=[0.] * 4, load=[1.] * 4, soc_0=.60, import_prices=[.20] * 4,
        export_prices=[0.] * 4, ev_charge_kw=[4., 4., 0., 0.],
        grid_ev_hold_slots=[True, True, False, False],
        manual_control_slots=[None, 'idle', None, None],
    )
    ev, manual, home, refill = schedule.actions
    assert ev.action == 'idle' and ev.reason == 'ev_grid_battery_hold'
    assert manual.action == 'idle' and manual.reason is None
    assert home.action == 'idle' and home.reason == optimizer_module.RTE_ECONOMIC_HOLD_REASON
    assert refill.action == 'charge'


@pytest.mark.parametrize('peak,disable_idle,expect_hold', [
    (True, False, True), (False, False, False), (True, True, False),
])
def test_grid_ev_window_only_holds_battery_for_higher_later_value(
    optimizer_module, peak, disable_idle, expect_hold,
):
    module = optimizer_module
    times = [datetime(2026, 12, 5, i, tzinfo=timezone.utc) for i in range(24)]
    window = (True,) * 4 + (False,) * 20
    car = module.EVChargePlan(
        vehicle_id='shared_ev_profile_a', max_power_kw=(7.0,) * 4 + (0.0,) * 20,
        energy_needed_kwh=20.0, charge_efficiency=1.0, allow_grid=window,
        allow_solar=window, allow_battery=window,
        window_source=('grid_cheapest',) * 4 + ('',) * 20,
    )
    optimizer = module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5_000, max_discharge_w=5_000,
        max_grid_import_w=7500, backup_reserve=.10, interval_minutes=60,
        horizon_hours=24,
    )
    result = optimizer.optimize(
        import_prices=[.05] * 4 + [.20] * 2 + [.40] * 6 + [.20] * 12 if peak else [.30] * 24,
        export_prices=[0.] * 24, solar_forecast=[0.] * 24, load_forecast=[1.] * 24,
        current_soc=.80, schedule_timestamps=times, ev_plan=car, disable_idle=disable_idle,
    )
    assert result.feasible
    assert sum(result.ev_charge_by_vehicle_w[car.vehicle_id][:4]) == pytest.approx(20_000, abs=1)
    assert max(result.grid_import_w) <= 7500 + 1
    holds = [a for a in result.schedule.actions[:4] if a.reason == 'ev_grid_battery_hold']
    assert bool(holds) is expect_hold
    if expect_hold:
        assert all(a.action == 'idle' and a.battery_discharge_w == 0 for a in holds)
        assert sum(a.battery_discharge_w for a in result.schedule.actions[6:12]) > 4000
    elif not peak:
        assert sum(result.ev_source_by_vehicle_w[car.vehicle_id]['battery'][:4]) > 3000


@pytest.mark.parametrize(('export_price', 'solar_w', 'grid_w'), [(.12, 4000, 0), (.1201, 0, 4000)])
def test_economic_evs_prefer_solar_only_at_equal_cost(optimizer_module, export_price, solar_w, grid_w):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0, max_discharge_w=0,
        backup_reserve=.05, interval_minutes=60, horizon_hours=8)
    plan = module.EVChargePlan(vehicle_id='car', max_power_kw=(0., 4., 4.)+(0.,)*5,
        energy_needed_kwh=0., optional_capacity_kwh=4., optional_value_per_ac_kwh=.35,
        charge_efficiency=1., min_power_kw=1.4, solar_economic_alternative=True,
        allow_solar=(False, True)+(False,)*6, allow_battery=(False,)*8,
        allow_grid=(False, False, True)+(False,)*5)
    result = optimizer.optimize(import_prices=[.60, .20, .12]+[.60]*5,
        export_prices=[0., export_price]+[0.]*6, solar_forecast=[0., 4.]+[0.]*6,
        load_forecast=[0.]*8, current_soc=.50, allow_grid_charge=False,
        allow_battery_export=False, prevent_simultaneous_grid_flow=True, ev_plan=plan)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'] == pytest.approx([0., solar_w, grid_w]+[0.]*5, abs=1)
    assert result.ev_source_by_vehicle_w['car']['solar'][1] == pytest.approx(solar_w, abs=1)


@pytest.mark.parametrize(('buy', 'sell', 'pv', 'price_min', 'solar_min', 'selected', 'watts'), [
    (.12, .50, 2., 4., 1.4, 'price', 4000),  # recovery beats exporting all PV
    (.12, .01, 4., 1.4, 1.4, 'solar', 4000),  # identical energy via either mode
    (.34, .01, 2., 1.4, 1.4, 'price', 4000),  # strictly better by $0.02
    (.36, .01, 2., 1.4, 1.4, 'solar', 2000),  # no economic grid top-up
    (.60, .50, 2., 1.4, 1.4, None, 0),
    (.36, .01, 2., 1.4, 3.0, 'price', 2000),  # Price cannot borrow Solar policy or vice versa
])
def test_current_economic_modes_compete_on_one_loadpoint(
    optimizer_module, buy, sell, pv, price_min, solar_min, selected, watts,
):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0, max_discharge_w=0,
        max_grid_import_w=2000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
    plan = module.EVChargePlan(vehicle_id='car', max_power_kw=(0.,)*8,
        energy_needed_kwh=0., optional_capacity_kwh=4., optional_value_per_ac_kwh=.35,
        charge_efficiency=1., min_power_kw=price_min, opportunity_power_kw=4.,
        opportunity_min_power_kw=price_min, current_economic_solar=(4., solar_min, 0., 0., 0., False, 0.),
        allow_solar=(True,)*8, allow_battery=(False,)*8, allow_grid=(True,)*8)
    result = optimizer.optimize(import_prices=[buy]+[.60]*7, export_prices=[sell]+[0.]*7,
        solar_forecast=[pv]+[0.]*7, load_forecast=[0.]*8, current_soc=.50,
        allow_grid_charge=False, allow_battery_export=False, prevent_simultaneous_grid_flow=True,
        ev_plan=plan)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    assert result.ev_charge_by_vehicle_w == {'car': pytest.approx([watts]+[0.]*7, abs=1)}
    assert result.lp_stats['ev_current_economic_mode'] == {'car': selected}
    if selected == 'solar':
        assert result.ev_source_by_vehicle_w['car']['grid'][0] == pytest.approx(0, abs=1)


def test_eligible_solar_opportunity_uses_surplus_after_battery_plan(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(solar_forecast=[6.0] + [0.0] * 7, current_soc=1.0,
                allow_grid_charge=False)
    baseline = optimizer.optimize(**args)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=4.0, allow_grid=(False,) * 8,
                  allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used'] is True
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(
        baseline.schedule.actions[0].battery_charge_w, abs=1)
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(4000, abs=1)


def test_solar_opportunity_preserves_battery_demand_and_site_limit(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(solar_forecast=[6.0] + [0.0] * 7, current_soc=0.1,
                load_forecast=[0.5] + [4.0] * 7, allow_grid_charge=False)
    baseline = optimizer.optimize(**args)
    battery = baseline.schedule.actions[0].battery_charge_w
    assert battery > 4000
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=4.0, allow_grid=(False,) * 8,
                  allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(battery, abs=2)
    assert result.schedule.actions[0].ev_charge_w <= max(0, 5500 - battery) + 2


@pytest.mark.parametrize('soc,parallel', [(0.4, False), (0.4, True), (0.8, False), (0.8, True)])
def test_solar_opportunity_real_solver_battery_floor_and_reserve(optimizer_module, soc, parallel):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(solar_forecast=[6.0] + [0.0] * 7, current_soc=soc,
                load_forecast=[0.5] + [4.0] * 7, allow_grid_charge=False)
    baseline = optimizer.optimize(**args)
    add_current_opportunity = importlib.import_module('power_sync.optimization.ev_load_plan').add_current_opportunity
    plan = add_current_opportunity([], vehicle_id='car', n_slots=8, power_kw=4, min_power_kw=1.4,
        allow_grid=False, allow_battery=False, battery_floor_soc=.5, min_start_soc=.5,
        allow_min_start_solar_exception=parallel and soc < .5,
        solar_battery_reserve_kw=2 if parallel and soc < .5 else 0)
    result = optimizer.optimize(**args, ev_plan=plan)
    assert result.feasible
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(
        baseline.schedule.actions[0].battery_charge_w, abs=2)
    if soc < .5 and not parallel:
        assert result.schedule.actions[0].ev_charge_w == pytest.approx(0, abs=1)


def test_parallel_solar_leaves_battery_reserve_in_consecutive_below_floor_slots(optimizer_module):
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=400_000, max_charge_w=10_000, max_discharge_w=10_000,
        backup_reserve=.05, interval_minutes=60, horizon_hours=8,
    )
    plan = optimizer_module.EVChargePlan(
        vehicle_id='shared_ev_profile_a', max_power_kw=(0.,) + (7.2,) * 7,
        energy_needed_kwh=0., optional_capacity_kwh=50., optional_value_per_ac_kwh=.35,
        min_power_kw=1.4, allow_grid=(False,) * 8, allow_battery=(False,) * 8,
        min_start_soc=(.9,) * 8, allow_min_start_solar_exception=(True,) * 8,
        solar_battery_reserve_kw=(3.,) * 8,
    )
    args = _kwargs()
    args.update(solar_forecast=[6.] * 8, load_forecast=[0.] * 8, current_soc=.2,
                allow_grid_charge=False, allow_battery_export=False)
    result = optimizer.optimize(**args, ev_plan=plan)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[plan.vehicle_id] == pytest.approx([0.] + [3000.] * 7, abs=1)
    assert result.ev_source_by_vehicle_w[plan.vehicle_id]['grid'] == pytest.approx([0.] * 8)
    assert result.ev_source_by_vehicle_w[plan.vehicle_id]['battery'] == pytest.approx([0.] * 8)


def test_solar_opportunity_keeps_future_deadline_allocation(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(solar_forecast=[6.0] + [0.0] * 7, current_soc=1.0,
                allow_grid_charge=False)
    required = _ev_plan(module, max_power_kw=(0.0, 4.0) + (0.0,) * 6,
                        energy_needed_kwh=3.0)
    baseline = optimizer.optimize(**args, ev_plan=required)
    from dataclasses import replace
    result = optimizer.optimize(**args, ev_plan=replace(required, opportunity_power_kw=4.0))
    assert result.feasible
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(4000, abs=1)
    assert result.schedule.actions[1].ev_charge_w == pytest.approx(
        baseline.schedule.actions[1].ev_charge_w, abs=1)


def test_grid_opportunity_uses_only_remaining_site_capacity(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(current_soc=1.0, allow_grid_charge=False)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=7.0, allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used']
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(5000, abs=1)
    assert result.grid_import_w[0] <= 5001


def test_opportunity_respects_no_grid_source_policy(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(current_soc=1.0, allow_grid_charge=False)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=7.0, allow_grid=(False,) * 8,
                  allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used']
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(0, abs=1)


def test_failed_opportunity_solve_keeps_primary_and_does_not_mark_adoptable(optimizer_module, monkeypatch):
    module = optimizer_module
    original = module._solve_lp_highs
    def solve(*args, **kwargs):
        if kwargs.get('solve_role') == 'tiebreak':
            raise RuntimeError('simulated failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(module, '_solve_lp_highs', solve)
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(current_soc=1.0, allow_grid_charge=False)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=7.0, allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used'] is False
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(0, abs=1)


@pytest.mark.parametrize('soc,solar,prices', [
    (.1, [6.0] + [0.0] * 7, [0.1] * 4 + [0.5] * 4),
    (.8, [6.0] * 4 + [0.0] * 4, [0.1] * 4 + [0.5] * 4),
    (.5, [0.0] * 8, [0.5] * 4 + [0.1] * 4),
])
def test_opportunity_primary_has_same_battery_plan_as_no_ev(optimizer_module, monkeypatch, soc, solar, prices):
    module = optimizer_module
    original = module._solve_lp_highs
    def solve(*args, **kwargs):
        if kwargs.get('solve_role') == 'tiebreak':
            raise RuntimeError('simulated failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(module, '_solve_lp_highs', solve)
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(current_soc=soc, solar_forecast=solar, import_prices=prices)
    baseline = optimizer.optimize(**args)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=7.0, allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert [a.battery_charge_w for a in result.schedule.actions] == pytest.approx(
        [a.battery_charge_w for a in baseline.schedule.actions], abs=2)
    assert [a.battery_discharge_w for a in result.schedule.actions] == pytest.approx(
        [a.battery_discharge_w for a in baseline.schedule.actions], abs=2)


def test_authorized_opportunity_merged_into_future_plan_reaches_real_solver(optimizer_module):
    module = optimizer_module
    load_plan = importlib.import_module('power_sync.optimization.ev_load_plan')
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(solar_forecast=[6.0] + [0.0] * 7, current_soc=1.0,
                allow_grid_charge=False)
    future = _ev_plan(module, max_power_kw=(0.0, 4.0) + (0.0,) * 6,
                      energy_needed_kwh=3.0)
    plans = load_plan.add_current_opportunity(
        [future], vehicle_id='car', n_slots=8, power_kw=4, min_power_kw=1.4,
        allow_grid=False, allow_battery=False)
    result = optimizer.optimize(**args, ev_plan=plans)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used']
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(4000, abs=1)
    assert result.ev_charge_by_vehicle_w['car'][1] >= 2999


def test_opportunity_does_not_schedule_below_its_own_minimum(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=2000)
    args = _kwargs()
    args.update(current_soc=1.0, allow_grid_charge=False)
    ev = _ev_plan(module, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
                  opportunity_power_kw=4.0, opportunity_min_power_kw=3.0,
                  allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible
    assert result.lp_stats['ev_opportunity_solve_used']
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(0, abs=1)


@pytest.mark.parametrize(('solar', 'ev_kw', 'battery_w', 'import_w'), [
    (0, 0, 10000, 12000), (10, 0, 20000, 12000),
    (0, 2.2, 10000, 14200), (14, 6, 20000, 14200), (12, 6, 18200, 14200),
])
def test_hybrid_grid_charge_input_is_separate_from_site_import(optimizer_module, solar, ev_kw, battery_w, import_w):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(capacity_wh=100000, max_charge_w=20000,
        max_discharge_w=10000, max_grid_import_w=14200, max_grid_export_w=0,
        interval_minutes=5, horizon_hours=1, backup_reserve=.05)
    ev = module.EVChargePlan(vehicle_id='car', max_power_kw=(ev_kw,) * 4,
                             energy_needed_kwh=ev_kw / 3, charge_efficiency=1,
                             min_power_kw=1.38) if ev_kw else None
    result = optimizer.optimize(import_prices=[-.05] * 4, export_prices=[-.02] * 4,
        load_forecast=[2] * 4, solar_forecast=[solar] * 4, current_soc=.2,
        negative_import_pv_slots=[True] * 4, prevent_simultaneous_grid_flow=True,
        native_ac_input_limit_w=10000, ev_plan=ev)
    assert result.feasible
    row = result.schedule.actions[0]
    assert row.battery_charge_w == pytest.approx(battery_w, abs=2)
    assert result.grid_import_w[0] == pytest.approx(import_w, abs=2)
    assert row.ev_charge_w == pytest.approx(ev_kw * 1000, abs=2)


def test_negative_import_plan_uses_useful_pv_above_grid_capacity(optimizer_module):
    module = optimizer_module
    start = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
    optimizer = module.BatteryOptimizer(
        capacity_wh=100000, max_charge_w=20000, max_discharge_w=10000,
        max_grid_import_w=14200, max_grid_export_w=0, backup_reserve=.05,
        interval_minutes=60, horizon_hours=4,
    )
    result = optimizer.optimize(
        import_prices=[-.10] * 4, export_prices=[-.05] * 4,
        load_forecast=[2] * 4, solar_forecast=[7.8] * 4, current_soc=.1,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(4)],
        allow_grid_charge=True, prevent_simultaneous_grid_flow=True,
        negative_import_pv_slots=[True] * 4,
    )
    assert result.feasible
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(20000)
    assert result.solar_curtailment_w[0] == pytest.approx(0, abs=1)


@pytest.mark.parametrize(('target', 'available_pv_kw'), [(4., 11.8), (28., 14.8)])
def test_negative_import_plan_uses_pv_for_battery_and_ev(optimizer_module, target, available_pv_kw):
    module = optimizer_module
    start = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
    optimizer = module.BatteryOptimizer(
        capacity_wh=100000, max_charge_w=20000, max_discharge_w=10000,
        max_grid_import_w=14200, max_grid_export_w=0, backup_reserve=.05,
        interval_minutes=60, horizon_hours=4,
    )
    ev = module.EVChargePlan(
        vehicle_id="car", max_power_kw=(7.0,) * 4,
        energy_needed_kwh=target, charge_efficiency=1, min_power_kw=1.4,
    )
    result = optimizer.optimize(
        import_prices=[-.10] * 4, export_prices=[-.05] * 4,
        load_forecast=[2] * 4, solar_forecast=[available_pv_kw] * 4, current_soc=.1,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(4)],
        allow_grid_charge=True, prevent_simultaneous_grid_flow=True, ev_plan=ev,
    )
    assert result.feasible and not result.degraded
    assert sum(result.ev_charge_by_vehicle_w['car']) / 1000 == pytest.approx(target)
    charging_slot = max(range(4), key=result.ev_charge_by_vehicle_w['car'].__getitem__)
    assert result.grid_import_w[charging_slot] == pytest.approx(14200)
    assert result.solar_curtailment_w[charging_slot] == pytest.approx(0)
    assert result.schedule.actions[charging_slot].battery_charge_w == pytest.approx(20000)


def test_negative_import_pv_is_curtailed_when_battery_charge_is_blocked(optimizer_module):
    module = optimizer_module
    start = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
    optimizer = module.BatteryOptimizer(
        capacity_wh=100000, max_charge_w=20000, max_discharge_w=10000,
        max_grid_import_w=14200, max_grid_export_w=0, backup_reserve=.05,
        interval_minutes=60, horizon_hours=4,
    )
    result = optimizer.optimize(
        import_prices=[-.10] * 4, export_prices=[-.05] * 4,
        load_forecast=[2] * 4, solar_forecast=[7.8] * 4, current_soc=.5,
        schedule_timestamps=[start + timedelta(hours=i) for i in range(4)],
        allow_grid_charge=True, prevent_simultaneous_grid_flow=True,
        block_battery_charge=True, negative_import_pv_slots=[True] * 4,
    )
    assert result.feasible
    assert all(action.battery_charge_w == 0 for action in result.schedule.actions)
    assert result.solar_curtailment_w == pytest.approx([7800] * 4)
    assert result.grid_import_w == pytest.approx([2000] * 4)


def _ev_plan(module, **overrides):
    kwargs = {
        "vehicle_id": "car",
        # Plugged in for the whole horizon, 7 kW charger.
        "max_power_kw": (7.0,) * 8,
        "energy_needed_kwh": 14.0,
        "charge_efficiency": 1.0,
        "min_power_kw": 1.4,
    }
    kwargs.update(overrides)
    return module.EVChargePlan(**kwargs)


def _kwargs(n=8, *, cheap_slots=(0, 1, 2, 3)):
    start = datetime(2026, 8, 19, 22, 0, tzinfo=timezone.utc)
    # Cheap overnight window then expensive daytime.
    import_prices = [0.10 if idx in cheap_slots else 0.45 for idx in range(n)]
    return {
        "import_prices": import_prices,
        "export_prices": [0.05] * n,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.5] * n,
        "current_soc": 0.10,
        "schedule_timestamps": [start + timedelta(hours=i) for i in range(n)],
        "allow_grid_charge": True,
    }


def _flows(result, dt_hours=1.0):
    """Return per-slot (battery_charge_kw, ev_charge_kw) from a solved plan."""
    return [
        (action.battery_charge_w / 1000.0, action.ev_charge_w / 1000.0)
        for action in result.schedule.actions
    ]


@pytest.mark.parametrize('target, delivered', [(4.0, 4.0), (0.06, 0.105)])
def test_smart_deadline_minimizes_excess_even_at_negative_import_prices(optimizer_module, target, delivered):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(interval_minutes=5, horizon_hours=8)
    args = _kwargs()
    start = args['schedule_timestamps'][0]
    args.update(schedule_timestamps=[start + timedelta(minutes=5*i) for i in range(8)],
                import_prices=[-.10] * 8, export_prices=[0.] * 8, load_forecast=[0.] * 8,
                allow_grid_charge=False, current_soc=1.)
    ev = _ev_plan(module, energy_needed_kwh=target, charge_efficiency=.9,
                  allow_battery=(False,) * 8)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible and not result.degraded
    power = result.ev_charge_by_vehicle_w['car']
    assert .9 * sum(power) / (1000 * 12) == pytest.approx(delivered, abs=1e-5)
    assert min(value for value in power if value > 1) >= 1399


def test_smart_completion_only_uses_one_base_interval_in_a_late_window(optimizer_module):
    n = 48 * 12
    start = _kwargs()['schedule_timestamps'][0]
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=48)
    result = optimizer.optimize(
        import_prices=[.25] * n, export_prices=[0.] * n,
        load_forecast=[0.] * n, solar_forecast=[0.] * n, current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False,
        schedule_timestamps=[start + timedelta(minutes=5*i) for i in range(n)],
        ev_plan=_ev_plan(optimizer_module, energy_needed_kwh=.06, charge_efficiency=.9,
                         max_power_kw=(0.,) * (n - 12) + (4.,) * 12, allow_battery=(False,) * n),
    )
    assert result.feasible and not result.degraded
    assert [w for w in result.ev_charge_by_vehicle_w['car'] if w > 1] == pytest.approx([1400], abs=1)


def test_exact_smart_target_keeps_coarse_forecast_periods(optimizer_module):
    n = 48 * 12
    start = _kwargs()['schedule_timestamps'][0]
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=48)
    result = optimizer.optimize(
        import_prices=[-.10] * n, export_prices=[0.] * n,
        load_forecast=[0.] * n, solar_forecast=[0.] * n, current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False,
        schedule_timestamps=[start + timedelta(minutes=5*i) for i in range(n)],
        ev_plan=_ev_plan(optimizer_module, energy_needed_kwh=4., charge_efficiency=.9,
                         max_power_kw=(4.,) * n, allow_battery=(False,) * n),
    )
    assert result.feasible and not result.degraded
    assert .9 * sum(result.ev_charge_by_vehicle_w['car']) / 12000 == pytest.approx(4.)
    assert result.lp_stats['period_count'] < n


def test_smart_completion_does_not_use_unproven_excess_after_timeout(optimizer_module, monkeypatch):
    module = optimizer_module
    solve = module._solve_lp_highs

    def limit_only_excess(*args, **kwargs):
        result = solve(*args, **kwargs)
        if kwargs.get('solve_role') == 'smart_minimum_excess':
            assert result.success and result.fun > 0
            result.status = int(module.highspy.HighsModelStatus.kTimeLimit)
        return result

    monkeypatch.setattr(module, '_solve_lp_highs', limit_only_excess)
    optimizer = _optimizer(module)
    ev = _ev_plan(module, energy_needed_kwh=.5)
    result = optimizer.optimize(**_kwargs(), ev_plan=ev)
    assert result.feasible and not result.degraded
    assert result.lp_stats['ev_smart_completion'] == 'minimum_excess_unproven'
    assert not any(w > 1 for w in result.ev_charge_by_vehicle_w['car'])


@pytest.mark.parametrize("export_price, expected_ev_kw", [(0.10, 4.0), (0.40, 0.0)])
def test_optional_solar_has_value_without_a_smart_departure(
    optimizer_module, export_price, expected_ev_kw
):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(current_soc=1.0, load_forecast=[0.0] * 8,
                solar_forecast=[0.0, 6.0] + [0.0] * 6,
                export_prices=[export_price] * 8, allow_battery_export=False,
                allow_grid_charge=False)
    ev = _ev_plan(module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=4.0, optional_value_per_ac_kwh=0.35,
                  allow_grid=(False,) * 8, allow_battery=(False,) * 8,
                  max_power_kw=(0.0, 7.0) + (0.0,) * 6)

    result = optimizer.optimize(**args, ev_plan=ev)

    assert ev.staged_requirements == ()
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'] == pytest.approx(
        [0.0, 1000 * expected_ev_kw] + [0.0] * 6, abs=1
    )


def test_opportunistic_marginal_value_changes_at_soc_cutoff(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(current_soc=1.0, load_forecast=[0.0] * 8,
                import_prices=[0.40] * 8, export_prices=[0.0] * 8,
                allow_battery_export=False, allow_grid_charge=False)
    ev = _ev_plan(
        module, energy_needed_kwh=0.0, optional_capacity_kwh=8.0,
        charge_efficiency=0.8, allow_battery=(False,) * 8,
        # 3.2 stored kWh below the cutoff takes 4 metered AC kWh.
        opportunistic_value_bands=((3.2, 1.0), (4.8, 0.35)),
    )
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible and not result.degraded
    assert sum(result.ev_charge_by_vehicle_w['car']) == pytest.approx(4000, abs=1)


def test_ev_cannot_collect_above_cutoff_value_without_charging_to_cutoff(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(current_soc=1.0, load_forecast=[0.0] * 8,
                import_prices=[0.40] * 8, export_prices=[0.0] * 8,
                allow_battery_export=False, allow_grid_charge=False)
    ev = _ev_plan(
        module, energy_needed_kwh=0.0, optional_capacity_kwh=4.0,
        allow_battery=(False,) * 8,
        opportunistic_value_bands=((2.0, 0.10), (1.0, 1.0), (1.0, 0.90)),
    )
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible and not result.degraded
    assert sum(result.ev_charge_by_vehicle_w['car']) == pytest.approx(4000, abs=1)


@pytest.mark.parametrize(('bonus', 'solar_kw', 'grid_kw'), [(0., 0., 4.), (.04, 0., 4.), (.10, 4., 0.)])
def test_smart_solar_preference_has_finite_value_not_a_tariff_discount(
    optimizer_module, bonus, solar_kw, grid_kw,
):
    module = optimizer_module
    args = _kwargs()
    args.update(current_soc=1., load_forecast=[0.] * 8,
                solar_forecast=[4.] + [0.] * 7,
                import_prices=[.30, .12] + [.6] * 6,
                export_prices=[.18] + [0.] * 7,
                allow_battery_export=False, allow_grid_charge=False)
    plan = _ev_plan(module, energy_needed_kwh=4., physical_energy_cap_kwh=4.,
                    max_power_kw=(4., 4.) + (0.,) * 6,
                    allow_battery=(False,) * 8,
                    smart_solar_preference_per_kwh=(bonus, bonus))
    optimizer = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0, max_discharge_w=0,
        backup_reserve=.05, interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(**args, ev_plan=[plan])
    assert result.feasible and not result.degraded
    sources = result.ev_source_by_vehicle_w['car']
    assert sources['solar'][0] == pytest.approx(solar_kw * 1000, abs=1)
    assert sources['grid'][1] == pytest.approx(grid_kw * 1000, abs=1)
    assert result.schedule.predicted_cost == pytest.approx(grid_kw * .12 - (4. - solar_kw) * .18)
    assert result.lp_stats['ev_smart_solar_preference_credit'] == pytest.approx(solar_kw * bonus)


def test_future_recovery_eligibility_uses_projected_ev_soc(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(current_soc=1.0, load_forecast=[0.0] * 8,
                import_prices=[0.05, 0.25, 0.10] + [0.60] * 5,
                export_prices=[0.0] * 8, allow_battery_export=False,
                allow_grid_charge=False)
    ev = _ev_plan(
        module, energy_needed_kwh=0.0, optional_capacity_kwh=8.0,
        optional_value_per_ac_kwh=.35, allow_battery=(False,) * 8,
        max_power_kw=(0.0, 4.0, 2.0) + (0.0,) * 5,
        charge_now=True, opportunity_power_kw=4.0,
        recovery_threshold_kwh=4.0,
        price_soc_gate=(0, -1, 0) + (0,) * 5,
    )
    result = optimizer.optimize(**args, ev_plan=ev)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][:3] == pytest.approx([4000, 0, 2000], abs=1)


@pytest.mark.parametrize('reason', ['recovery_cutoff', 'declining_value'])
def test_post_departure_opportunity_uses_soc_after_smart_delivery(optimizer_module, reason):
    from power_sync.optimization.ev_load_plan import merge_deadline_opportunity

    module = optimizer_module
    args = _kwargs()
    args.update(current_soc=1., load_forecast=[0.] * 8,
                import_prices=[.05, .25, .05 if reason == 'recovery_cutoff' else .60] + [.60] * 5,
                export_prices=[0.] * 8, allow_battery_export=False, allow_grid_charge=False)
    smart = _ev_plan(module, energy_needed_kwh=2., max_power_kw=(4.,) + (0.,) * 7,
                     physical_energy_cap_kwh=4., allow_battery=(False,) * 8)
    price = _ev_plan(module, energy_needed_kwh=0., optional_capacity_kwh=3.6,
                     charge_efficiency=.9, allow_battery=(False,) * 8,
                     max_power_kw=(0., 4., 4.) + (0.,) * 5, optional_value_per_ac_kwh=.35,
                     **({'recovery_threshold_kwh': 1.8, 'price_soc_gate': (0, -1, 0)}
                        if reason == 'recovery_cutoff'
                        else {'opportunistic_value_bands': ((1.8, 1.), (1.8, .1))}))
    plan = merge_deadline_opportunity(smart, price)
    result = _optimizer(module).optimize(**args, ev_plan=[plan])
    assert result.feasible and not result.degraded
    expected_later = 2000 if reason == 'recovery_cutoff' else 0
    assert result.ev_charge_by_vehicle_w['car'] == pytest.approx([2000, 0, expected_later] + [0.] * 5, abs=1)


@pytest.mark.parametrize(('later_power_kw', 'later_price', 'defer_early'), [
    pytest.param(0., .02, False, id='no-later-opportunity'),
    pytest.param(2., .02, True, id='later-preferred-independently'),
    pytest.param(2., .40, False, id='later-unprofitable-independently'),
])
def test_price_timing_compares_opportunities_across_smart_departure(
    optimizer_module, later_power_kw, later_price, defer_early,
):
    merge_deadline_opportunity = importlib.import_module(
        'power_sync.optimization.ev_load_plan'
    ).merge_deadline_opportunity

    module = optimizer_module
    args = _kwargs()
    args.update(current_soc=1., load_forecast=[0.] * 8, solar_forecast=[0.] * 8,
                import_prices=[.60, .12, .01, later_price] + [.60] * 4, export_prices=[0.] * 8,
                allow_battery_export=False, allow_grid_charge=False)
    smart = _ev_plan(module, max_power_kw=(0., 0., 2.) + (0.,) * 5,
        deadline_requirements=((2, 2.),), energy_needed_kwh=2.,
        physical_energy_cap_kwh=4., allow_battery=(False,) * 8)
    price = _ev_plan(module, max_power_kw=(0., 2., 0., later_power_kw) + (0.,) * 4,
        energy_needed_kwh=0., optional_capacity_kwh=4., allow_battery=(False,) * 8,
        opportunistic_value_bands=((2., .35), (2., .005)))
    optimizer = module.BatteryOptimizer(capacity_wh=40000, max_charge_w=0, max_discharge_w=0,
        max_grid_import_w=16100, interval_minutes=60, horizon_hours=8)
    independent = optimizer.optimize(**args, ev_plan=price)
    assert independent.feasible and not independent.degraded
    assert independent.ev_charge_by_vehicle_w['car'][1:4] == pytest.approx(
        [0., 0., 2000.] if defer_early else [2000., 0., 0.]
    )
    result = optimizer.optimize(**args, ev_plan=merge_deadline_opportunity(smart, price))
    assert result.feasible and not result.degraded
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([0.])
    # A genuinely rejected later slot cannot displace a profitable early
    # charge. If Price independently prefers the later slot, Smart delivery
    # consumes the valuable SoC band and avoids a redundant grid purchase.
    expected = [0., 2000., 0.] if defer_early else [2000., 0., 0.]
    assert result.ev_charge_by_vehicle_w['car'][1:4] == pytest.approx(expected)
    assert result.ev_source_by_vehicle_w['car']['grid'][1:4] == pytest.approx(expected)


def test_predeparture_recovery_forecast_cannot_displace_earlier_smart_charge(optimizer_module):
    merge = importlib.import_module('power_sync.optimization.ev_load_plan').merge_deadline_opportunity
    module = optimizer_module
    args = _kwargs()
    args.update(import_prices=[.04, .04, .12] + [.60] * 5, export_prices=[0.] * 8,
                load_forecast=[0.] * 8, current_soc=1., allow_grid_charge=False,
                allow_battery_export=False)
    # Only the first two slots are fit for Smart's 10¢ grid cap. A later
    # 12¢ recovery forecast is valid only if the EV has gained less than 1 kWh.
    smart = _ev_plan(module, max_power_kw=(4., 4., 0.) + (0.,) * 5,
        deadline_requirements=((3, 7.),), energy_needed_kwh=7., allow_battery=(False,) * 8)
    price = _ev_plan(module, max_power_kw=(0., 0., 4.) + (0.,) * 5,
        energy_needed_kwh=0., optional_capacity_kwh=60., optional_value_per_ac_kwh=.35,
        price_soc_gate=(0, 0, -1), recovery_threshold_kwh=1., allow_battery=(False,) * 8)
    result = _optimizer(module).optimize(**args, ev_plan=[merge(smart, price)])
    assert result.feasible and not result.degraded
    series = result.ev_charge_by_vehicle_w['car']
    assert sum(series[:2]) == pytest.approx(7000, abs=1)
    assert series[2] == pytest.approx(0, abs=1)
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([0.])


@pytest.mark.parametrize(('retail', 'ev_value', 'price_kw', 'solar_w', 'smart_wins'), [
    pytest.param(.12, .05, 6., 3000., True, id='smart-uses-slot-price-declines'),
    pytest.param(.04, .35, 6., 6000., False, id='price-keeps-slot-smart-does-not-need'),
    pytest.param(.04, .35, 1.44, 3000., True, id='smart-displaces-positive-price-allocation'),
    pytest.param(.04, .35, 6., 0., False, id='unproven-opportunity-does-not-open-new-smart-window'),
])
def test_omitted_smart_window_and_price_keep_separate_policies(
    optimizer_module, build_ev_charge_plan, monkeypatch, retail, ev_value, price_kw, solar_w, smart_wins,
):
    module = optimizer_module
    build, holder, warnings = build_ev_charge_plan
    ev_plan_module = importlib.import_module('power_sync.optimization.ev_load_plan')

    profile = 'shared_ev_profile_a'
    holder['selected_profile'] = profile
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(8)]
    namespace = types.SimpleNamespace
    draft = namespace(target_time=stamps[7].isoformat(), energy_needed_kwh=.25, windows=[
        namespace(start_time=stamps[0].isoformat(), end_time=stamps[1].isoformat(),
                  source='solar_surplus', price_cents_kwh=0., estimated_power_kw=1.6),
    ])
    settings = namespace(enabled=True, max_charge_amps=25, voltage=240, phases=1,
                         min_charge_amps=6, priority='solar_only', max_grid_price_cents=10.)
    holder['executor'] = namespace(config_entry=_ENTRY,
        planner=namespace(_is_grid_charging_blocked_at=lambda _: False),
        _settings={profile: settings}, _state={profile: namespace(current_plan=draft)})
    subject = namespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    # For positive displacement, neither the old window nor the independent
    # lower-rate opportunity can supply the departure minimum.
    solar = [0. if price_kw < 6. else 1600., 0., 0., 0., 0., 6000., 0., 0.]
    rates = [.50] * 8
    rates[5] = retail
    price = module.EVChargePlan(vehicle_id=profile, max_power_kw=(0.,) * 5 + (price_kw, 6., 0.),
        energy_needed_kwh=0., charge_efficiency=1., min_power_kw=1.44, optional_capacity_kwh=1.,
        optional_value_per_ac_kwh=ev_value, allow_grid=(True,) * 8,
        allow_solar=(True,) * 8, allow_battery=(False,) * 8)
    [smart] = build(subject, stamps, retail_import_prices=rates, solar_forecast_w=solar,
        native_home_load_w=[0.] * 8)
    assert warnings == []
    plan = ev_plan_module.merge_deadline_opportunity(smart, price)
    assert ev_plan_module.expected_ev_load_kw(plan, 8, 1 / 12)[5] == 0
    optimizer = module.BatteryOptimizer(capacity_wh=40000, max_charge_w=0, max_discharge_w=0,
        max_grid_import_w=11000, interval_minutes=5, horizon_hours=1)
    inputs = dict(import_prices=rates, export_prices=[.25] * 8,
        solar_forecast=[v / 1000 for v in solar], load_forecast=[0.] * 8,
        schedule_timestamps=stamps, current_soc=1., allow_grid_charge=False,
        allow_battery_export=False, prevent_simultaneous_grid_flow=True)
    if price_kw < 6.:
        independent = optimizer.optimize(**inputs, ev_plan=price)
        assert independent.solver_used == 'highs'
        assert independent.ev_charge_by_vehicle_w[profile][5] == pytest.approx(1440.)
    unproven = solar_w == 0.
    if unproven:
        solve = module._solve_lp_highs

        def unavailable_reference(*args, **kwargs):
            if kwargs.get('solve_role') == 'ev_independent_opportunity':
                return namespace(success=False)
            return solve(*args, **kwargs)

        monkeypatch.setattr(module, '_solve_lp_highs', unavailable_reference)
    result = optimizer.optimize(**inputs, ev_plan=plan)

    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    expected_shortfall = .25 - 1.6 / 12 if unproven else 0.
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([expected_shortfall])
    assert set(result.ev_charge_by_vehicle_w) == {profile}
    sources = result.ev_source_by_vehicle_w[profile]
    assert sources['grid'][5] == pytest.approx(0, abs=1)
    assert sources['solar'][5] == pytest.approx(solar_w, abs=1)
    assert result.ev_charge_by_vehicle_w[profile][5] == pytest.approx(solar_w, abs=1)
    assert result.ev_smart_overlap_slots[profile][5] is smart_wins


@pytest.mark.parametrize('price_slot', [1, 2], ids=['overlap', 'price-only-slot'])
def test_future_price_cannot_borrow_smarts_lower_start_power(optimizer_module, price_slot):
    module = optimizer_module
    ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
    smart = _ev_plan(module, max_power_kw=(0., 4.) + (0.,) * 6, min_power_kw=1.4,
                     energy_needed_kwh=1.5, allow_battery=(False,) * 8)
    price = _ev_plan(module, max_power_kw=tuple(4. if i == price_slot else 0. for i in range(8)),
                     min_power_kw=3., energy_needed_kwh=0., optional_capacity_kwh=4.,
                     optional_value_per_ac_kwh=.35, allow_battery=(False,) * 8)
    args = _kwargs()
    args.update(current_soc=1., load_forecast=[0.] * 8, import_prices=[.60, .10, .08] + [.60] * 5,
                allow_battery_export=False, allow_grid_charge=False)
    result = _optimizer(module, max_grid_import_w=2000).optimize(
        **args, ev_plan=ev_load.merge_deadline_opportunity(smart, price),
    )
    assert result.feasible and result.solver_used == 'highs'
    assert result.ev_charge_by_vehicle_w['car'][1:3] == pytest.approx([1500, 0], abs=1)
    if price_slot == 1:
        assert result.ev_smart_overlap_slots['car'][1]


def test_smart_charge_continues_across_unchanged_policy_at_overlap_boundary(optimizer_module):
    module = optimizer_module
    ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
    smart = _ev_plan(module, max_power_kw=(1.5, 1.5) + (0.,) * 6, min_power_kw=1.38,
                     energy_needed_kwh=3., min_start_soc=(.60, .60),
                     allow_battery=(False,) * 8)
    price = _ev_plan(module, max_power_kw=(0., 4.) + (0.,) * 6, min_power_kw=1.38,
                     energy_needed_kwh=0., optional_capacity_kwh=4., optional_value_per_ac_kwh=.05,
                     allow_battery=(False,) * 8)
    args = _kwargs()
    args.update(current_soc=.60, load_forecast=[1.] + [0.] * 7,
                import_prices=[.10, .10] + [.60] * 6,
                allow_battery_export=False, allow_grid_charge=False)
    result = _optimizer(module, max_grid_import_w=1500).optimize(
        **args, ev_plan=ev_load.merge_deadline_opportunity(smart, price),
    )
    assert result.feasible and result.solver_used == 'highs'
    assert result.ev_charge_by_vehicle_w['car'][:2] == pytest.approx([1500, 1500], abs=1)
    assert result.ev_smart_overlap_slots['car'][1]


@pytest.mark.parametrize('case', ['running', 'idle', 'unverified', 'economic_zero', 'minimum_too_high', 'target_too_low'])
def test_running_shared_smart_keeps_compatible_solar_in_next_slot(optimizer_module, case):
    ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
    profile = 'shared_ev_profile_a'
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(8)]
    needed = .25 if case in ('economic_zero', 'target_too_low') else .5
    smart = _ev_plan(optimizer_module, vehicle_id=profile, max_power_kw=(2., 4., 0.) + (0.,) * 5,
                     energy_needed_kwh=needed, deadline_requirements=((4, needed),),
                     allow_grid=(False,) * 8, allow_battery=(False,) * 8,
                     min_power_kw=4.1 if case == 'minimum_too_high' else 1.38,
                     initially_charging=case != 'idle', smart_solar_continuity=case not in ('idle', 'unverified'),
                     window_source=('solar_surplus',) * 2 + ('',) * 6)
    opportunity = _ev_plan(optimizer_module, vehicle_id=profile,
                           max_power_kw=(0., 4., 4.) + (0.,) * 5,
                           allow_grid=(False,) * 8, allow_battery=(False,) * 8,
                           allow_solar=(False, True, True) + (False,) * 5,
                           min_power_kw=1.38, energy_needed_kwh=0.,
                           optional_capacity_kwh=1., optional_value_per_ac_kwh=.35)
    args = _kwargs()
    args.update(schedule_timestamps=stamps, current_soc=1., load_forecast=[0.] * 8,
                import_prices=[.3] * 8, export_prices=[0., .6 if case == 'economic_zero' else 0.] + [0.] * 6,
                solar_forecast=[2., 4., 4.] + [0.] * 5,
                allow_grid_charge=False, allow_battery_export=False)

    plan = ev_load.merge_deadline_opportunity(smart, opportunity)
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=1,
                                                   max_charge_w=0, max_discharge_w=0)
    result = optimizer.optimize(**args, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs'
    watts = result.ev_source_by_vehicle_w[profile]
    assert watts['solar'][1:3] == pytest.approx([0 if case == 'economic_zero' else 4000, 4000], abs=1)
    assert watts['grid'][1:3] == [0., 0.]
    assert watts['battery'][1:3] == [0., 0.]
    chosen = result.ev_smart_overlap_slots.get(profile, [False] * 8)
    assert chosen[1:3] == [case == 'running', False]


def test_recovery_crossing_keeps_current_charge_now_then_rechecks_cutoff(optimizer_module):
    from power_sync.optimization.price_level_projection import classify_price_level_policy

    def decide(soc):
        return classify_price_level_policy(ev_soc_percent=soc, price_cents=25,
            recovery_soc=40, recovery_price_cents=30, opportunity_price_cents=10)

    assert decide(39.9).mode == 'price_level_recovery'
    assert not decide(40.4).should_charge
    args = _kwargs()
    start = args['schedule_timestamps'][0]
    args.update(schedule_timestamps=[start + timedelta(minutes=5*i) for i in range(8)],
                import_prices=[.25, .25, .08] + [.6] * 5, export_prices=[0.]*8,
                load_forecast=[0.]*8, current_soc=1., allow_grid_charge=False,
                allow_battery_export=False)
    plan = _ev_plan(optimizer_module, max_power_kw=(0., 4., 4.) + (0.,) * 5,
                   energy_needed_kwh=0., charge_efficiency=.9, optional_capacity_kwh=36.06,
                   optional_value_per_ac_kwh=.35, charge_now=True, opportunity_power_kw=4.,
                   opportunity_min_power_kw=1.4, allow_battery=(False,)*8,
                   recovery_threshold_kwh=.06, price_soc_gate=(0, -1, 0) + (0,) * 5)
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=8)
    result = optimizer.optimize(**args, ev_plan=plan)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][:3] == pytest.approx([4000, 0, 4000], abs=1)


def test_future_optional_grid_can_change_the_current_battery_plan(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=5000)
    args = _kwargs()
    args.update(current_soc=0.05, load_forecast=[0.0, 0.0, 4.0] + [0.0] * 5,
                import_prices=[0.19, 0.10, 0.55] + [0.10] * 5,
                export_prices=[0.0] * 8, allow_battery_export=False)
    ev = _ev_plan(module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=5.0, optional_value_per_ac_kwh=0.35,
                  allow_battery=(False,) * 8,
                  max_power_kw=(0.0, 5.0) + (0.0,) * 6)

    before = optimizer.optimize(**args)
    after = optimizer.optimize(**args, ev_plan=ev)

    # The battery alone can wait for the cheapest hour; admitting the EV at
    # that hour makes storing energy a slot earlier worthwhile for the house.
    assert before.feasible and after.feasible and not after.degraded
    assert before.schedule.actions[0].battery_charge_w == pytest.approx(0, abs=1)
    assert after.schedule.actions[0].battery_charge_w > 4000
    assert after.ev_charge_by_vehicle_w['car'][1] == pytest.approx(5000, abs=1)


@pytest.mark.parametrize("initially_charging", [False, True])
def test_charge_now_does_not_move_battery_earlier_to_make_ev_wait(
    optimizer_module, initially_charging
):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=7000)
    optimizer.terminal_weight = 0.0
    args = _kwargs()
    args.update(current_soc=0.05, load_forecast=[0.0, 0.0, 4.0] + [0.0] * 5,
                import_prices=[0.25, 0.02, 0.65] + [0.10] * 5,
                export_prices=[0.0] * 8, allow_battery_export=False)
    ev = _ev_plan(module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=7.0, optional_value_per_ac_kwh=0.35,
                  allow_battery=(False,) * 8, min_power_kw=4.0,
                  initially_charging=initially_charging,
                  max_power_kw=(0.0, 7.0) + (0.0,) * 6,
                  opportunity_power_kw=7.0, opportunity_min_power_kw=4.0,
                  charge_now=True)

    result = optimizer.optimize(**args, ev_plan=ev)

    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'] == pytest.approx([7000.0] + [0.0] * 7, abs=1)
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(0, abs=1)
    assert result.schedule.actions[1].battery_charge_w > 4000
    assert result.grid_import_w[2] == pytest.approx(0, abs=1)


def test_charge_now_counts_future_demand_when_it_can_share_current_headroom(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=7000)
    optimizer.terminal_weight = 0.0
    args = _kwargs()
    args.update(current_soc=0.05, load_forecast=[0.0, 0.0, 4.0] + [0.0] * 5,
                import_prices=[0.19, 0.10, 0.55] + [0.10] * 5,
                export_prices=[0.0] * 8, allow_battery_export=False)
    ev = _ev_plan(module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=10.0, optional_value_per_ac_kwh=0.35,
                  allow_battery=(False,) * 8,
                  max_power_kw=(0.0, 7.0) + (0.0,) * 6,
                  opportunity_power_kw=3.0, opportunity_min_power_kw=1.4,
                  charge_now=True)

    result = optimizer.optimize(**args, ev_plan=ev)

    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(3000, abs=1)
    assert result.ev_charge_by_vehicle_w['car'][1] > 6000
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(4000, abs=1)
    assert result.grid_import_w[0] == pytest.approx(7000, abs=1)


@pytest.mark.parametrize('next_house_kw, expected_w', [(0.5, 4000), (5.0, 0)])
def test_price_continuation_uses_only_capacity_left_by_accepted_battery_plan(
    optimizer_module, next_house_kw, expected_w,
):
    from dataclasses import replace

    optimizer = _optimizer(optimizer_module, max_grid_import_w=7000)
    optimizer.terminal_weight = 0.0
    args = _kwargs()
    args.update(current_soc=.05, load_forecast=[.5, next_house_kw] + [.5] * 6,
                import_prices=[.25] * 8, export_prices=[0.] * 8,
                allow_grid_charge=False, allow_battery_export=False)
    ev = _ev_plan(optimizer_module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=30., optional_value_per_ac_kwh=.01,
                  allow_battery=(False,) * 8, min_power_kw=1.4,
                  max_power_kw=(0., 7.) + (0.,) * 6,
                  opportunity_power_kw=7., opportunity_min_power_kw=1.4, charge_now=True)
    baseline = optimizer.optimize(**args, ev_plan=ev)
    planned = optimizer.optimize(**args, ev_plan=replace(ev, price_continuation_kw=4.))
    assert planned.feasible and not planned.degraded
    assert baseline.ev_charge_by_vehicle_w['car'][1] == pytest.approx(0)
    assert planned.ev_charge_by_vehicle_w['car'][1] == pytest.approx(expected_w)
    assert planned.ev_charge_by_vehicle_w['car'][0] == pytest.approx(baseline.ev_charge_by_vehicle_w['car'][0])
    assert [action.battery_charge_w for action in planned.schedule.actions] == pytest.approx(
        [action.battery_charge_w for action in baseline.schedule.actions])
    assert [action.battery_discharge_w for action in planned.schedule.actions] == pytest.approx(
        [action.battery_discharge_w for action in baseline.schedule.actions])
    assert ('car' in planned.lp_stats['ev_price_continuations']) is bool(expected_w)


def test_charge_now_uses_only_leftover_capacity_when_house_needs_battery_charge(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=7000)
    optimizer.terminal_weight = 0.0
    args = _kwargs(cheap_slots=(0, 2, 3, 4, 5, 6, 7))
    args.update(current_soc=0.05, load_forecast=[0.0, 4.0] + [0.0] * 6,
                export_prices=[0.0] * 8, allow_battery_export=False)
    ev = _ev_plan(module, energy_needed_kwh=0.0,
                  optional_capacity_kwh=7.0, optional_value_per_ac_kwh=0.01,
                  allow_battery=(False,) * 8,
                  max_power_kw=(0.0,) * 8,
                  opportunity_power_kw=7.0, opportunity_min_power_kw=1.4,
                  charge_now=True)

    baseline = optimizer.optimize(**args)
    result = optimizer.optimize(**args, ev_plan=ev)

    expected_battery_w = baseline.schedule.actions[0].battery_charge_w
    assert expected_battery_w > 4000
    assert result.feasible and not result.degraded
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(expected_battery_w, abs=1)
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(7000 - expected_battery_w, abs=1)
    assert result.grid_import_w[0] == pytest.approx(7000, abs=1)


@pytest.mark.parametrize('charge_now,later_solar,disable_idle', [
    pytest.param(True, False, False, id='charge-now'),
    pytest.param(False, False, False, id='optimize-timing'),
    pytest.param(False, False, True, id='native-self-use'),
    pytest.param(False, True, False, id='wait-for-later-solar'),
])
def test_price_live_purchase_does_not_replace_independent_battery_pv(
    optimizer_module, charge_now, later_solar, disable_idle,
):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=12000)
    optimizer.terminal_weight = 0.0
    args = _kwargs()
    args.update(current_soc=0.05, solar_forecast=[6.0] + [0.0] * 7,
                load_forecast=[0.0, 0.0, 6.0] + [0.0] * 5,
                import_prices=[.12, .025, .60] + [.60] * 5,
                export_prices=[0.0] * 8, allow_battery_export=False,
                allow_grid_charge=True, disable_idle=disable_idle)
    if later_solar:
        args.update(solar_forecast=[6.0, 0.0, 8.0] + [0.0] * 5,
                    load_forecast=[0.0, 6.0] + [0.0] * 6,
                    import_prices=[.12, .60, .60] + [.60] * 5)
    ev = _ev_plan(module, energy_needed_kwh=0.0, optional_capacity_kwh=4.0,
                  optional_value_per_ac_kwh=.35, allow_battery=(False,) * 8,
                  max_power_kw=(0.0, 0.0, 4.0 if later_solar else 0.0) + (0.,) * 5,
                  allow_grid=(True,) + (False,) * 7, opportunity_power_kw=4.0,
                  opportunity_min_power_kw=1.4, charge_now=charge_now,
                  price_battery_priority_now=True)

    reference = optimizer.optimize(**args)
    result = optimizer.optimize(**args, ev_plan=ev)

    assert reference.feasible and result.feasible and not result.degraded
    battery_pv = reference.schedule.actions[0].battery_charge_w
    assert battery_pv >= 5500  # Independent use for this PV, not spare capacity.
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(battery_pv, abs=1)
    sources = result.ev_source_by_vehicle_w['car']
    assert sources['battery'][0] == 0.
    assert sources['solar'][0] <= max(0.0, 6000. - battery_pv) + 1.
    if later_solar:
        assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(0.0, abs=1)
        assert sources['solar'][2] == pytest.approx(4000.0, abs=1)
    else:
        assert sources['grid'][0] > 3000.


@pytest.mark.parametrize('charge_now', [False, True], ids=['optimize-timing', 'charge-now'])
def test_paid_price_models_house_import_and_selects_ev_discharge_hold(optimizer_module, charge_now):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=6000)
    args = _kwargs()
    args.update(current_soc=.8, solar_forecast=[0.] * 8, load_forecast=[2.] * 8,
                import_prices=[.08] + [.35] * 7, export_prices=[0.] * 8,
                allow_battery_export=False, allow_grid_charge=False, disable_idle=True)
    price = _ev_plan(module, energy_needed_kwh=0., optional_capacity_kwh=4.,
                     optional_value_per_ac_kwh=.35, allow_battery=(False,) * 8,
                     max_power_kw=(0.,) * 8, opportunity_power_kw=5.,
                     opportunity_min_power_kw=1.4, price_battery_priority_now=True,
                     price_site_hold_now=True, charge_now=charge_now)

    reference = optimizer.optimize(**args)
    result = optimizer.optimize(**args, ev_plan=price)

    assert result.feasible and not result.degraded
    assert reference.schedule.actions[0].battery_discharge_w > 0
    assert result.schedule.actions[0].action == 'no_discharge'
    assert result.schedule.actions[0].battery_discharge_w == 0.
    assert result.ev_source_by_vehicle_w['car']['grid'][0] == pytest.approx(4000.)
    assert result.grid_import_w[0] == pytest.approx(6000.)
    assert result.schedule.actions[1].action != 'no_discharge'


def test_paid_price_optimize_does_not_claim_an_all_solar_award(optimizer_module):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(current_soc=1.0, solar_forecast=[6.0] + [0.0] * 7,
                load_forecast=[1.0] + [0.0] * 7, import_prices=[.12] * 8,
                export_prices=[0.0] * 8, allow_battery_export=False,
                allow_grid_charge=False)
    price = _ev_plan(module, energy_needed_kwh=0.0, optional_capacity_kwh=4.0,
                     optional_value_per_ac_kwh=.35, allow_battery=(False,) * 8,
                     max_power_kw=(0.0,) * 8, opportunity_power_kw=4.0,
                     opportunity_min_power_kw=1.4, price_battery_priority_now=True)

    result = optimizer.optimize(**args, ev_plan=price)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w.get('car', [0.0])[0] == 0.0
    assert 'car' in result.lp_stats['ev_joint_economic_zero_vehicles']


def test_charge_now_timeout_does_not_adopt_a_feasible_but_unproven_zero(
    optimizer_module, monkeypatch,
):
    module = optimizer_module
    original = module._solve_lp_highs
    timed_out = []

    def limited(objective, *args, **kwargs):
        if list(value for value in objective if value) == [-1.0]:
            timed_out.append(True)
            # The incumbent is the feasible battery reference with zero EV.
            return module._HighsResult(
                x=list(kwargs["initial_solution"]), success=True,
                message="Time limit reached", fun=0.0,
                status=int(module.highspy.HighsModelStatus.kTimeLimit), stats={},
            )
        return original(objective, *args, **kwargs)

    monkeypatch.setattr(module, "_solve_lp_highs", limited)
    optimizer = _optimizer(module, max_grid_import_w=7000)
    ev = _ev_plan(
        module, energy_needed_kwh=0.0, optional_capacity_kwh=4.0,
        max_power_kw=(0.0,) * 8, charge_now=True, opportunity_power_kw=4.0,
    )

    result = optimizer.optimize(**_kwargs(), ev_plan=ev)

    assert timed_out
    assert result.feasible
    assert result.lp_stats["ev_charge_now_joint"]["adoptable"] is False
    assert result.lp_stats["ev_charge_now_joint"]["reason"] == "immediate_power_unproven"
    assert result.ev_charge_by_vehicle_w["car"][0] == pytest.approx(0.0, abs=1)


@pytest.mark.parametrize('limited_stage', ['primary', 'joint_schedule'])
def test_charge_now_does_not_replace_reference_when_an_essential_stage_times_out(
    optimizer_module, monkeypatch, limited_stage,
):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=7000)
    optimizer.terminal_weight = 0.0
    args = _kwargs(cheap_slots=(0, 2, 3, 4, 5, 6, 7))
    args.update(current_soc=.05, load_forecast=[0., 4.] + [0.] * 6,
                export_prices=[0.] * 8, allow_battery_export=False)
    ev = _ev_plan(module, energy_needed_kwh=0., optional_capacity_kwh=7.,
                  optional_value_per_ac_kwh=.01, allow_battery=(False,) * 8,
                  max_power_kw=(0.,) * 8, opportunity_power_kw=7.,
                  opportunity_min_power_kw=1.4, charge_now=True)
    baseline = optimizer.optimize(**args, ev_plan=ev)
    assert baseline.lp_stats['ev_charge_now_joint']['adoptable']
    assert baseline.ev_charge_by_vehicle_w['car'][0] > 1400
    solved = module._solve_lp_highs
    affected = []

    def limited(objective, *args, **kwargs):
        point = solved(objective, *args, **kwargs)
        role = kwargs.get('solve_role', 'primary')
        if (limited_stage == 'primary' and role == 'primary') or (
            limited_stage == 'joint_schedule' and role == 'tiebreak'
            and [cost for cost in objective if cost] != [-1.0]
        ):
            assert point.success and point.status == int(module.highspy.HighsModelStatus.kOptimal)
            point.status = int(module.highspy.HighsModelStatus.kTimeLimit)
            affected.append(role)
        return point

    monkeypatch.setattr(module, '_solve_lp_highs', limited)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert affected
    assert result.feasible and not result.degraded
    assert not result.lp_stats['ev_charge_now_joint']['adoptable']
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(0)
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(
        baseline.schedule.actions[0].battery_charge_w, abs=1)


def test_standalone_economic_solar_feasible_timeout_is_not_a_proven_directive(
    optimizer_module, monkeypatch,
):
    module = optimizer_module
    optimizer = _optimizer(module)
    args = _kwargs()
    args.update(solar_forecast=[4.] + [0.] * 7, load_forecast=[.5] * 8,
                current_soc=1., export_prices=[.05] * 8, allow_grid_charge=False)
    ev = _ev_plan(module, energy_needed_kwh=0., optional_capacity_kwh=7.,
                  optional_value_per_ac_kwh=.35, max_power_kw=(0.,) * 8,
                  allow_grid=(False,) * 8, allow_battery=(False,) * 8,
                  opportunity_power_kw=4., opportunity_min_power_kw=1.4)
    optimal = optimizer.optimize(**args, ev_plan=ev)
    assert optimal.lp_stats['ev_joint_economic_vehicles'] == ['car']
    assert optimal.ev_charge_by_vehicle_w['car'][0] == pytest.approx(3500, abs=1)
    solved = module._solve_lp_highs
    affected = []

    def limited(*args, **kwargs):
        point = solved(*args, **kwargs)
        if kwargs.get('solve_role', 'primary') == 'primary':
            assert point.success and point.status == int(module.highspy.HighsModelStatus.kOptimal)
            point.status = int(module.highspy.HighsModelStatus.kTimeLimit)
            affected.append(True)
        return point

    monkeypatch.setattr(module, '_solve_lp_highs', limited)
    result = optimizer.optimize(**args, ev_plan=ev)
    assert affected
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(3500, abs=1)
    assert result.lp_stats['ev_joint_economic_vehicles'] == []
    assert result.lp_stats['ev_joint_economic_zero_vehicles'] == []


@pytest.mark.parametrize("disable_idle", [False, True])
def test_charge_now_preserve_battery_can_start_while_battery_would_serve_house(
    optimizer_module, disable_idle,
):
    module = optimizer_module
    optimizer = _optimizer(module, max_grid_import_w=7000)
    args = _kwargs(cheap_slots=tuple(range(1, 8)))
    args.update(load_forecast=[2.0] + [0.0] * 7, allow_battery_export=False,
                disable_idle=disable_idle)
    plan = _ev_plan(
        module, energy_needed_kwh=0.0, optional_capacity_kwh=4.0,
        max_power_kw=(0.0,) * 8, charge_now=True,
        opportunity_power_kw=4.0, opportunity_min_power_kw=1.4,
        preserve_home_battery=(True,) + (False,) * 7,
        allow_battery=(False,) * 8,
    )

    baseline = optimizer.optimize(**args)
    result = optimizer.optimize(**args, ev_plan=plan)

    assert baseline.schedule.actions[0].battery_discharge_w > 1000
    assert result.feasible and not result.degraded
    assert result.schedule.actions[0].action == "no_discharge"
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(0, abs=1)
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(4000, abs=1)
    assert result.grid_import_w[0] == pytest.approx(6000, abs=1)


@pytest.mark.parametrize("initially_charging", [False, True])
def test_ev_start_remains_exact_without_redundant_integer_columns(
    optimizer_module, monkeypatch, initially_charging,
):
    import inspect

    module = optimizer_module
    real_solve = module._solve_lp_highs
    checked = []

    def inspect_solution(*args, **kwargs):
        scope = inspect.currentframe().f_back.f_locals
        result = real_solve(*args, **kwargs)
        if not result.success:
            return result
        n = scope["p_n"]
        on = scope["ev_on_binary_offset"]
        start = scope["ev_start_binary_offset"]
        integers = set(kwargs.get("integer_indices", ()))
        assert all(on+t in integers for t in range(n))
        assert all(start+t not in integers for t in range(n))
        for t in range(n):
            previous = result.x[on+t-1] if t else float(initially_charging)
            expected = max(0.0, result.x[on+t]-previous)
            assert result.x[start+t] == pytest.approx(expected, abs=1e-6)
        checked.append(n)
        return result

    monkeypatch.setattr(module, "_solve_lp_highs", inspect_solution)
    result = _optimizer(module).optimize(
        **_kwargs(), ev_plan=_ev_plan(module, initially_charging=initially_charging),
    )
    assert result.solver_used == "highs"
    assert result.feasible
    assert checked


def test_battery_and_ev_together_respect_the_site_import_limit(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module),
    )

    assert result.feasible
    for battery_kw, ev_kw in _flows(result):
        # 0.5 kW house load shares the same 16.1 kW connection.
        assert battery_kw + ev_kw + 0.5 <= 16.1 + 1e-6


def test_ev_energy_is_delivered_within_its_window(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module),
    )

    delivered_kwh = sum(ev_kw for _battery_kw, ev_kw in _flows(result))
    assert delivered_kwh == pytest.approx(14.0, abs=0.05)


def test_ev_charging_lands_in_the_cheapest_slots(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(cheap_slots=(4, 5, 6, 7)),
        ev_plan=_ev_plan(optimizer_module),
    )

    flows = _flows(result)
    cheap_ev_kwh = sum(ev_kw for _b, ev_kw in flows[4:])
    expensive_ev_kwh = sum(ev_kw for _b, ev_kw in flows[:4])
    assert cheap_ev_kwh > expensive_ev_kwh


def test_equal_price_window_starts_in_its_earliest_executable_slots(
    optimizer_module,
):
    """A 10:00 free window must not drift to its equally free 13:00 tail."""
    optimizer = _optimizer(optimizer_module)
    scenario = _kwargs(cheap_slots=tuple(range(8)))
    scenario["import_prices"] = [0.0] * 8
    scenario["export_prices"] = [0.0] * 8

    result = optimizer.optimize(
        **scenario,
        ev_plan=_ev_plan(optimizer_module),
    )

    ev_kw = [ev_kw for _battery_kw, ev_kw in _flows(result)]
    assert ev_kw[:2] == pytest.approx([7.0, 7.0], abs=0.05)
    assert max(ev_kw[2:]) < 0.05


def test_solar_only_ev_cannot_be_moved_to_a_cheaper_grid_slot(optimizer_module):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs(cheap_slots=(0, 1, 3, 4, 5, 6, 7))
    kwargs["solar_forecast"] = [0.0, 0.0, 7.5, 0.0, 0.0, 0.0, 0.0, 0.0]
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(False,) * 8,
        allow_solar=(True,) * 8,
        allow_battery=(False,) * 8,
        window_source=("solar_surplus",) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    assert sum(ev_kw) == pytest.approx(7.0, abs=0.05)
    assert ev_kw[2] == pytest.approx(7.0, abs=0.05)
    assert max(result.ev_source_by_vehicle_w["car"]["grid"]) < 1.0
    assert sum(result.ev_source_by_vehicle_w["car"]["solar"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )


def test_consume_battery_stop_at_floor_blocks_grid_fallback_at_floor(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.30
    kwargs["allow_grid_charge"] = False
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(True,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    assert sum(action.ev_charge_w for action in result.schedule.actions) < 1.0


def test_no_grid_fallback_car_cannot_use_planned_grid_refill(optimizer_module):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.50
    plan = _ev_plan(
        optimizer_module, energy_needed_kwh=14.0,
        allow_grid=(True,) * 8, allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8, stop_at_battery_floor=(True,) * 8,
        limit_grid_import=(True,) * 8,
    )
    result = _optimizer(optimizer_module).optimize(**kwargs, ev_plan=plan)
    assert result.feasible and not result.degraded and result.solver_used == "highs"
    sources = result.ev_source_by_vehicle_w["car"]
    assert sum(sources["grid"]) == pytest.approx(0.0, abs=0.001)
    delivered_kwh = sum(sources["battery"]) / 1000
    assert 7.0 <= delivered_kwh <= (0.50 - 0.30) * 40.0
    assert sum(result.ev_charge_by_vehicle_w["car"]) / 1000 == pytest.approx(delivered_kwh)
    assert any(action.battery_charge_w > 1 for action in result.schedule.actions)
    assert all(action.soc >= 0.30 for action in result.schedule.actions if action.ev_charge_w > 1)


def test_self_use_projection_retains_only_non_ev_battery_obligation(optimizer_module):
    module = optimizer_module
    schedule = module.OptimizationSchedule(
        actions=[module.ScheduleAction(
            timestamp=_kwargs()["schedule_timestamps"][0], action="self_consumption",
            power_w=4000.0, battery_discharge_w=4000.0, ev_charge_w=3000.0, soc=0.4,
        )], predicted_cost=0.0, predicted_savings=0.0,
    )
    modes, required = module.BatteryOptimizer._schedule_mode_constraints(
        schedule, 1, {"car": {"battery": [2000.0], "solar": [1000.0]}},
    )
    assert modes == ["self_use"]
    assert required == [2.0]
    assert module.BatteryOptimizer._schedule_mode_constraints(schedule, 1)[1] == [4.0]


@pytest.mark.parametrize(('soc', 'pv', 'house', 'grid_w', 'lane'), [
    (.402, 2.446, 1.082, 8000, 'ordinary'),  # 07:26: PV just below 6 A
    (.405, 0., 1.5, 8000, 'ordinary'),       # home load consumes boost headroom
    (.4028, 1., 0., 300, 'off'),            # no partial-battery startup pilot
    (.416, 1., 0., 300, 'off'),             # battery energy, but not enough live-pilot import headroom
    (.416, 0., 0., 8000, 'boost'),           # enough stored energy for a true pilot
])
def test_paid_smart_cold_start_respects_boost_headroom(
    optimizer_module, soc, pv, house, grid_w, lane,
):
    module = optimizer_module
    opt = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
        max_discharge_w=8000, max_grid_import_w=grid_w, backup_reserve=.05,
        efficiency=1., interval_minutes=5, horizon_hours=1, terminal_weight=0.)
    plan = module.EVChargePlan(vehicle_id='car', max_power_kw=(7.36, 0., 0.),
        energy_needed_kwh=.63, charge_efficiency=1., min_power_kw=1.38,
        smart_boost_cutoff_soc=.40)
    result = opt.optimize(import_prices=[.278, .35, .35], export_prices=[0.] * 3,
        solar_forecast=[pv, 0., 0.], load_forecast=[house, 0., 0.], current_soc=soc,
        allow_grid_charge=False, allow_battery_export=False, disable_idle=True, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs'
    src = {source: series[0] for source, series in result.ev_source_by_vehicle_w['car'].items()}
    first = result.schedule.actions[0]
    assert sum(src.values()) == pytest.approx(first.ev_charge_w, abs=0.2)
    if lane == 'off':
        assert first.ev_charge_w == pytest.approx(0., abs=0.2)
        return
    if lane == 'ordinary':
        assert src['grid'] + src['solar'] >= 1379.8
    else:
        assert src['battery'] >= 1379.8
        assert src['grid'] == pytest.approx(0., abs=0.2)
    if src['battery'] > .2:
        assert first.soc >= .40
        assert first.battery_discharge_w + .2 >= src['battery']


@pytest.mark.parametrize('case, soc, buy, sell, load, pv, can_refill, expected_prior_import, expected_sale, boost', [
    ('paid precharge', .39, .10, 0., 0., 0., True, 0., 0., False),
    ('earlier household import', .445, .16, 0., 2.5, 0., False, 0., 0., False),
    ('earlier export', .50, .65, .10, 0., 0., False, 0., 8000., False),
    ('already eligible', .50, .10, 0., 0., 0., False, 0., 0., True),
    ('prior solar refill', .39, .10, 0., 0., 2., False, 0., 0., True),
])
def test_smart_boost_uses_only_independent_headroom(
    optimizer_module, case, soc, buy, sell, load, pv, can_refill,
    expected_prior_import, expected_sale, boost,
):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=8000,
        max_discharge_w=8000, max_grid_import_w=12000, backup_reserve=.05,
        efficiency=1., interval_minutes=60, horizon_hours=3)
    opt.terminal_weight = 0.
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(0., 1.38, 0.),
        energy_needed_kwh=1.38, charge_efficiency=1., min_power_kw=1.38,
        smart_boost_cutoff_soc=.40, allow_grid=(True,) * 3, allow_battery=(True,) * 3,
        window_source=('grid_cheap',) * 3)
    result = opt.optimize(import_prices=[buy, .60, .40], export_prices=[sell, 0., 0.],
        solar_forecast=[pv, 0., 0.], load_forecast=[load, 0., 0.], current_soc=soc,
        allow_grid_charge=can_refill, grid_charge_allowed=[can_refill, False, False],
        allow_battery_export=[sell > 0, False, False], disable_idle=True, ev_plan=plan)
    assert result.feasible and not result.degraded and result.solver_used == 'highs', case
    source = result.ev_source_by_vehicle_w['car']
    assert result.grid_import_w[0] == pytest.approx(expected_prior_import, abs=.2), case
    assert result.grid_export_w[0] == pytest.approx(expected_sale, abs=.2), case
    assert source['battery'][1] == pytest.approx(1380. if boost else 0., abs=.2), case
    assert source['grid'][1] == pytest.approx(0. if boost else 1380., abs=.2), case
    assert result.grid_import_w[1] == pytest.approx(source['grid'][1], abs=.2), case


def test_smart_boost_can_use_grid_refill_already_needed_for_the_house(optimizer_module):
    m = optimizer_module
    kwargs = dict(import_prices=[.10, .65, .30, .30, .30], export_prices=[0.] * 5,
        solar_forecast=[0.] * 5, load_forecast=[0., 0., 8., 8., 8.], current_soc=.39,
        allow_grid_charge=True, grid_charge_allowed=[True, False, False, False, False],
        allow_battery_export=False, disable_idle=True)
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(0., 1.38, 0., 0., 0.),
        energy_needed_kwh=1.38, charge_efficiency=1., min_power_kw=1.38,
        smart_boost_cutoff_soc=.40)

    def solve(ev_plan):
        opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=8000,
            max_discharge_w=8000, max_grid_import_w=12000, backup_reserve=.05,
            efficiency=1., interval_minutes=60, horizon_hours=5, terminal_weight=0.)
        return opt.optimize(**kwargs, ev_plan=ev_plan)

    house, joint = solve(None), solve(plan)
    assert house.feasible and joint.feasible
    assert house.schedule.actions[0].battery_charge_w == pytest.approx(8000., abs=.2)
    assert joint.schedule.actions[0].battery_charge_w == pytest.approx(
        house.schedule.actions[0].battery_charge_w, abs=.2)
    assert joint.ev_source_by_vehicle_w['car']['battery'][1] == pytest.approx(1380., abs=.2)


def test_self_use_projection_does_not_require_rounded_excess_discharge(optimizer_module, monkeypatch):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
        max_discharge_w=8000, backup_reserve=.05, efficiency=1.,
        interval_minutes=5, horizon_hours=1, terminal_weight=0.)
    actual_bounds = []
    get_constraints = opt._schedule_mode_constraints
    def observe(*args, **kwargs):
        modes, required = get_constraints(*args, **kwargs)
        actual_bounds.append(required[:2])
        return modes, required
    monkeypatch.setattr(opt, '_schedule_mode_constraints', observe)
    load = [1.3045616565, .9594615206, .8, .7]
    result = opt.optimize(import_prices=[.33]*4, export_prices=[0.]*4,
        solar_forecast=[0.]*4, load_forecast=load,
        current_soc=.50, allow_grid_charge=False, allow_battery_export=False,
        disable_idle=True, prevent_simultaneous_grid_flow=True)
    assert result.feasible and result.lp_stats['mode_converged']
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(1304.6)
    assert actual_bounds and all(bound == pytest.approx(load[:2], abs=1e-8) for bound in actual_bounds)


@pytest.mark.parametrize('running', [False, True])
def test_smart_boost_guard_preserves_house_power_and_existing_session(optimizer_module, running):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
        max_discharge_w=8000, backup_reserve=.05, efficiency=1.,
        interval_minutes=5, horizon_hours=1)
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(1.38, 0., 0.),
        energy_needed_kwh=.115, charge_efficiency=1., min_power_kw=1.38,
        initially_charging=running, smart_boost_cutoff_soc=.40,
        allow_grid=(not running,) * 3)
    house_kw = 0. if running else 2.5
    result = opt.optimize(import_prices=[.30] * 3, export_prices=[0.] * 3,
        solar_forecast=[0.] * 3, load_forecast=[house_kw, 0., 0.], current_soc=.407,
        allow_grid_charge=False, allow_battery_export=False, disable_idle=True, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs'
    src = result.ev_source_by_vehicle_w['car']
    assert src['battery'][0] == pytest.approx(1380. if running else 0., abs=.2)
    assert src['grid'][0] == pytest.approx(0. if running else 1380., abs=.2)
    assert result.grid_import_w[0] == pytest.approx(src['grid'][0], abs=.2)
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(house_kw * 1000. + src['battery'][0], abs=.2)


@pytest.mark.parametrize(('soc', 'house', 'pv', 'allow_grid', 'cutoff', 'ev_source'), [
    (.45, .8, 0., False, .40, 'battery'),
    (.38, .8, 0., True, .40, 'grid'),
    (.38, .8, 0., False, .40, None),
    (.38, .8, 2.18, False, .40, 'solar'),
    (.40, .8, 0., True, .40, 'grid'),
    (.400125, .8, 0., True, .40, 'grid'),
    (.4029, 1.4, 0., True, .40, 'grid'),
    (.38, .8, 0., False, None, 'battery'),
])
def test_running_smart_boost_only_uses_independent_battery_headroom(
    optimizer_module, soc, house, pv, allow_grid, cutoff, ev_source,
):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
        max_discharge_w=8000, backup_reserve=.05, efficiency=1.,
        interval_minutes=5, horizon_hours=1, terminal_weight=0.)
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(1.38, 0., 0.),
        energy_needed_kwh=.115, charge_efficiency=1., min_power_kw=1.38,
        min_start_soc=(.40,)*3, battery_floor_soc=(.35,)*3,
        stop_at_battery_floor=(False,)*3, smart_boost_cutoff_soc=cutoff,
        initially_charging=True, allow_grid=(allow_grid, False, False),
        allow_solar=(bool(pv), False, False), allow_battery=(True, False, False))
    result = opt.optimize(import_prices=[.30]*3, export_prices=[0.]*3,
        solar_forecast=[pv, 0., 0.], load_forecast=[house, 0., 0.],
        current_soc=soc, allow_grid_charge=False, allow_battery_export=False,
        disable_idle=True, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs' and result.lp_stats['mode_converged']
    sources = result.ev_source_by_vehicle_w['car']
    for source in ('solar', 'grid', 'battery'):
        assert sources[source][0] == pytest.approx(1380. if source == ev_source else 0., abs=.2)
    assert result.grid_import_w[0] == pytest.approx(sources['grid'][0], abs=.2)
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(
        max(0., house - pv) * 1000 + sources['battery'][0], abs=.2,
    )
    if cutoff and ev_source == 'battery':
        from dataclasses import replace

        # Replacing the source with grid in a later schedule overlay must
        # not preserve the old battery-based EV directive on top of it.
        original = result.schedule
        unsafe_action = replace(original.actions[0], action='idle', battery_discharge_w=0.)
        overlay = replace(original, actions=[unsafe_action, *original.actions[1:]])
        rebuilt = opt.reconcile_result_with_schedule(result, overlay,
            import_prices=[.30]*3, export_prices=[0.]*3, solar=[pv, 0., 0.],
            load=[house, 0., 0.], initial_soc=soc)
        assert rebuilt.lp_stats['smart_boost_rejected_overlay']
        assert rebuilt.schedule is original


@pytest.mark.parametrize('opening, ready', [(1.0, True), (.35, False)])
def test_smart_solar_floor_counts_energy_accepted_not_free_charge_command(optimizer_module, opening, ready):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40000, max_charge_w=20000,
        efficiency=1., interval_minutes=60, horizon_hours=4)
    actions = [m.ScheduleAction(timestamp=m.dt_util.now(), action='charge',
        power_w=20000, battery_charge_w=20000, soc=min(1., opening + (i+1)*.5)) for i in range(3)]
    schedule = m.OptimizationSchedule(actions=actions, predicted_cost=0.,
        predicted_savings=0., last_updated=m.dt_util.now())
    # Both slots request full-rate charging, but a full battery cannot store
    # it. If it started at 35%, however, an uncredited refill cannot clear 40%.
    stats = {'smart_solar_start_floors': {2: .40}, 'smart_solar_grid_credit_kw': (0., 0.),
             'smart_solar_opening_soc': opening}
    assert opt._smart_solar_starts_remain_eligible(stats, schedule, [0., 0.], [0., 0.]) is ready


@pytest.mark.parametrize('projection_passes', [8, 1], ids=['repair', 'bounded-reference'])
def test_smart_solar_projection_replans_after_native_household_discharge(
    optimizer_module, monkeypatch, projection_passes,
):
    m = optimizer_module
    monkeypatch.setattr(m, 'MODE_PROJECTION_MAX_ITERATIONS', projection_passes)
    opt = m.BatteryOptimizer(capacity_wh=40000, max_charge_w=4000, max_discharge_w=6000,
        backup_reserve=.05, efficiency=1., interval_minutes=60, horizon_hours=5,
        terminal_weight=0., allow_greedy_fallback=False)
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(0., 0., 2.5, 0., 0.),
        energy_needed_kwh=2.5, min_power_kw=1.38, charge_efficiency=1.,
        min_start_soc=(.4,) * 5, allow_grid=(False,) * 5, allow_battery=(False,) * 5,
        window_source=('solar_surplus',) * 5)
    result = opt.optimize(import_prices=[.12, .12, .25, .25, .25], export_prices=[.01] * 5,
        solar_forecast=[0., 0., 2.7, 0., 0.], load_forecast=[.8, .8, .5, .8, .8],
        current_soc=.4, allow_battery_export=[False, False, True, False, False],
        disable_idle=True, ev_plan=plan)
    assert result.feasible and not result.degraded and result.solver_used == 'highs', result.lp_stats.get('message')
    assert result.schedule.actions[1].soc < .4
    assert result.schedule.actions[2].ev_charge_w == pytest.approx(0., abs=.1)
    assert max(result.grid_import_w[:2]) == pytest.approx(0., abs=.1)


def test_smart_solar_floor_does_not_buy_a_grid_topup(optimizer_module):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=8000,
        max_discharge_w=10_000, backup_reserve=.05, efficiency=1.,
        interval_minutes=60, horizon_hours=5)
    opt.terminal_weight = 0.
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(0., 0., 3., 0., 0.),
        energy_needed_kwh=2.5, charge_efficiency=1., min_power_kw=1.38,
        min_start_soc=(.40,) * 5, window_source=('solar_surplus',) * 5,
        allow_grid=(False,) * 5, allow_battery=(False,) * 5)
    result = opt.optimize(import_prices=[.29, .24, .33, .35, .35], export_prices=[.02] * 5,
        solar_forecast=[0., 0., 3., 0., 0.], load_forecast=[0.] * 5,
        current_soc=.35, allow_battery_export=False, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs'
    assert max(result.grid_import_w[:2]) < 1  # Not in either preceding slot.
    assert result.schedule.actions[2].ev_charge_w < 1
    assert result.schedule.actions[2].battery_charge_w == pytest.approx(3000., abs=1.)


@pytest.mark.parametrize('case, opening, tariff, pv, load, grid_before, ev_solar, grid_later', [
    ('independent refill', .35, [.04,.55,.68,.61,.60], [0.,3.,0.,0.,0.], [0.,0.,8.,8.,8.], 8000, 2500, 0),
    ('partial independent refill', .35, [.04,.55,.68,.61,.60], [0.,3.,0.,0.,0.], [0.,0.,0.,8.,8.], 1000, 0, 0),
    ('already eligible', .405, [.55,.60,.04,.80,.80], [0.,3.,0.,0.,0.], [0.,0.,0.,10.,10.], 0, 2500, 5300),
    ('direct grid still permitted', .38, [.27,.31,.33,.26,.30], [0.,3.,0.,0.,0.], [0.]*5, 0, 0, 0),
    ('grid cannot substitute for household PV', .35, [.25,.33,.35,.35,.35], [2.,3.,0.,0.,0.], [2.,0.,0.,0.,0.], 0, 0, 0),
])
def test_smart_solar_guard_changes_eligibility_not_battery_dispatch(
    optimizer_module, case, opening, tariff, pv, load, grid_before, ev_solar, grid_later,
):
    m = optimizer_module
    opt = m.BatteryOptimizer(capacity_wh=40_000, max_charge_w=8000,
        max_discharge_w=10_000, backup_reserve=.05, efficiency=1.,
        interval_minutes=60, horizon_hours=5)
    opt.terminal_weight = 0.
    direct = case == 'direct grid still permitted'
    plan = m.EVChargePlan(vehicle_id='car', max_power_kw=(0., 3., 0., 2. if direct else 0., 0.),
        energy_needed_kwh=2.5, charge_efficiency=1., min_power_kw=1.38,
        min_start_soc=(.40, .40, .40, 0., 0.),
        window_source=('solar_surplus',) * 3 + ('grid_offpeak',) * 2,
        allow_grid=(False, False, False, direct, False), allow_battery=(False,) * 5)
    result = opt.optimize(import_prices=tariff, export_prices=[.02] * 5,
        solar_forecast=pv, load_forecast=load, current_soc=opening,
        allow_battery_export=False, ev_plan=plan)
    assert result.feasible and result.solver_used == 'highs'
    assert result.grid_import_w[0] == pytest.approx(grid_before, abs=1.)
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(grid_before, abs=1.)
    assert result.schedule.actions[1].ev_charge_w == pytest.approx(ev_solar, abs=1.)
    assert result.schedule.actions[2].battery_charge_w == pytest.approx(grid_later, abs=1.)
    assert result.ev_source_by_vehicle_w['car']['grid'][3] == pytest.approx(2000. if direct else 0., abs=1.)


def test_consume_battery_floor_with_grid_fallback_preserves_the_floor(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.30
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(False,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    assert sum(action.ev_charge_w for action in result.schedule.actions) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0
    assert min(
        action.soc
        for action in result.schedule.actions
        if action.ev_charge_w > 1.0
    ) >= 0.30 - 1e-6


def test_consume_battery_grid_fallback_remains_feasible_below_the_floor(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    result = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            allow_grid=(True,) * 8,
            allow_battery=(True,) * 8,
            battery_floor_soc=(0.30,) * 8,
            stop_at_battery_floor=(False,) * 8,
        ),
    )

    assert result.feasible
    assert sum(result.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0


@pytest.mark.parametrize("above_floor_wh, allow_grid, later_solar", [
    (0., False, False), (5., False, False), (20., False, False),
    (0., True, False), (5., True, False), (20., True, False),
    (5., False, True),
])
def test_joint_ev_plan_has_no_soc_gap_above_the_battery_floor(
    optimizer_module, above_floor_wh, allow_grid, later_solar,
):
    floor = 0.35
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        backup_reserve=0.20, hardware_reserve=0.05, interval_minutes=5,
        horizon_hours=1, efficiency=1.0, terminal_weight=0.0,
        max_grid_import_w=3000,
    )
    power_by_slot = (0., 0., 6., 0., 6. if later_solar else 0.) + (0.,) * 7
    car = _ev_plan(
        optimizer_module, vehicle_id="shared_ev_profile_a",
        max_power_kw=power_by_slot,
        energy_needed_kwh=0.25, battery_floor_soc=(floor,) * 12,
        allow_battery=(True,) * 12, allow_grid=(allow_grid,) * 12,
        stop_at_battery_floor=(not allow_grid,) * 12,
        limit_grid_import=(True,) * 12,
    )
    start = datetime(2026, 8, 19, 22, tzinfo=timezone.utc)
    solar = [0., 0., 0., 3., 3.] + [0.] * 7 if later_solar else [0.] * 12
    result = optimizer.optimize(
        import_prices=[0.3] * 12, export_prices=[0.02] * 12,
        solar_forecast=solar, load_forecast=[0.] * 12,
        current_soc=floor + above_floor_wh / 40_000,
        allow_grid_charge=False, allow_battery_export=False,
        schedule_timestamps=[start + timedelta(minutes=5 * i) for i in range(12)],
        ev_plan=car,
    )

    assert result.solver_used == "highs" and result.feasible and not result.degraded
    expected_ev_w = [0.] * 12
    if later_solar:
        expected_ev_w[4] = 3000.
    elif allow_grid and above_floor_wh == 0:
        expected_ev_w[2] = 3000.
    assert [a.ev_charge_w for a in result.schedule.actions] == pytest.approx(expected_ev_w)
    assert max(result.grid_import_w) <= 3000. + 1e-6
    sources = result.ev_source_by_vehicle_w.get("shared_ev_profile_a", {})
    assert sum(sources.get("battery", ())) / 12 <= above_floor_wh + 1e-6
    if later_solar:
        assert sources["solar"] == pytest.approx(expected_ev_w)
        assert max(result.grid_import_w) == pytest.approx(0.)
    if not allow_grid or above_floor_wh > 0:
        assert min(a.soc for a in result.schedule.actions) >= floor - 1e-6


def test_limit_grid_import_uses_battery_then_grid_after_its_floor(
    optimizer_module,
):
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(True,) * 8,
        battery_floor_soc=(0.30,) * 8,
        stop_at_battery_floor=(False,) * 8,
        limit_grid_import=(True,) * 8,
    )
    above_kwargs = _kwargs()
    above_kwargs["current_soc"] = 0.50
    above = _optimizer(optimizer_module).optimize(**above_kwargs, ev_plan=plan)
    below_kwargs = _kwargs()
    below_kwargs["current_soc"] = 0.20
    below = _optimizer(optimizer_module).optimize(**below_kwargs, ev_plan=plan)

    assert sum(above.ev_source_by_vehicle_w["car"]["grid"]) < 1.0
    assert sum(above.ev_source_by_vehicle_w["car"]["battery"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )
    assert sum(below.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        7.0, abs=0.05
    )


@pytest.mark.parametrize("preserve", [False, True])
def test_deadline_paid_window_respects_home_battery_reserve(optimizer_module, preserve):
    """In a paid window the solver can use the battery, but not below reserve."""
    times = _solve_timestamps(48)
    hours = [(7 + i * .5) % 24 for i in range(len(times))]
    window = tuple(i < 8 for i in range(len(times)))
    car = optimizer_module.EVChargePlan(
        vehicle_id="car",
        max_power_kw=tuple(7.4 if available else 0. for available in window),
        energy_needed_kwh=29.5,
        charge_efficiency=1.,
        allow_grid=window,
        allow_solar=window,
        allow_battery=window if not preserve else (False,) * len(times),
        window_source=tuple("grid_peak" if available else "" for available in window),
    )
    result = optimizer_module.BatteryOptimizer(
        capacity_wh=54_000, max_charge_w=15_000, max_discharge_w=8_100,
        backup_reserve=.20, interval_minutes=30, horizon_hours=24, max_grid_import_w=14_500,
    ).optimize(
        import_prices=[0. if 10 <= hour < 14 else .51 if 18 <= hour < 21 else .31 for hour in hours],
        export_prices=[0.] * len(times),
        solar_forecast=[1. if 7 <= hour < 17 else 0. for hour in hours],
        load_forecast=[.8] * len(times), current_soc=.38, schedule_timestamps=times, ev_plan=car,
    )
    assert result.feasible and not result.degraded and result.solver_used == "highs"
    sources = result.ev_source_by_vehicle_w["car"]
    assert sum(result.ev_charge_by_vehicle_w["car"]) * .5 / 1000 == pytest.approx(29.5, abs=.01)
    assert min(action.soc for action in result.schedule.actions[:6]) >= .199
    assert sum(sources["solar"][:6]) > 0
    assert sum(sources["grid"][:6]) > 0
    if preserve:
        assert max(sources["battery"]) < 1.
    else:
        assert sum(sources["battery"][:6]) * .5 / 1000 > 7.
        # Equal-priced intervals may spread paid energy; the ordinary paid
        # policy does not impose battery-first ordering on each slot.
        assert min(action.soc for action in result.schedule.actions[:6]) == pytest.approx(.20, abs=.001)


def test_strict_solar_can_start_below_minimum_only_after_battery_reserve(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["solar_forecast"] = [8.0] + [0.0] * 7
    policy = dict(
        energy_needed_kwh=2.0,
        max_power_kw=(2.0,) + (0.0,) * 7,
        allow_grid=(False,) * 8,
        allow_solar=(True,) * 8,
        allow_battery=(False,) * 8,
        min_start_soc=(0.30,) * 8,
        solar_battery_reserve_kw=(5.0,) * 8,
    )
    blocked = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(optimizer_module, **policy),
    )
    allowed = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            **policy,
            allow_min_start_solar_exception=(True,) * 8,
        ),
    )

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    assert sum(action.ev_charge_w for action in allowed.schedule.actions) / 1000.0 == pytest.approx(
        2.0, abs=0.05
    )


def test_low_level_solar_start_exception_cannot_be_supplied_by_grid(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    result = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            allow_grid=(True,) * 8,
            allow_solar=(True,) * 8,
            min_start_soc=(0.30,) * 8,
            allow_min_start_solar_exception=(True,) * 8,
        ),
    )

    assert sum(action.ev_charge_w for action in result.schedule.actions) < 1.0


def test_preserve_home_battery_prevents_discharge_while_ev_is_on(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.90
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        allow_grid=(True,) * 8,
        allow_battery=(False,) * 8,
        preserve_home_battery=(True,) * 8,
    )

    result = optimizer.optimize(**kwargs, ev_plan=plan)

    for action in result.schedule.actions:
        if action.ev_charge_w > 1.0:
            assert action.battery_discharge_w < 1.0


def test_minimum_home_battery_soc_blocks_only_a_new_ev_session(
    optimizer_module,
):
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20
    kwargs["allow_grid_charge"] = False
    plan = _ev_plan(
        optimizer_module,
        energy_needed_kwh=7.0,
        min_start_soc=(0.30,) * 8,
    )

    blocked = _optimizer(optimizer_module).optimize(**kwargs, ev_plan=plan)
    continuing = _optimizer(optimizer_module).optimize(
        **kwargs,
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=7.0,
            min_start_soc=(0.30,) * 8,
            initially_charging=True,
        ),
    )

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    continuing_kwh = (
        sum(action.ev_charge_w for action in continuing.schedule.actions)
        / 1000.0
    )
    assert continuing_kwh == pytest.approx(7.0, abs=0.05)


def test_ev_charger_minimum_power_is_not_relaxed_by_the_lp(optimizer_module):
    result = _optimizer(optimizer_module).optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            energy_needed_kwh=0.5,
            min_power_kw=1.4,
        ),
    )

    active_power_kw = [
        action.ev_charge_w / 1000.0
        for action in result.schedule.actions
        if action.ev_charge_w > 1.0
    ]
    assert active_power_kw
    assert min(active_power_kw) >= 1.4 - 0.01


def test_subminimum_solar_envelope_leaves_smart_deadline_shortfall(optimizer_module):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(interval_minutes=5, horizon_hours=1)
    args = _kwargs()
    start = args['schedule_timestamps'][0]
    args.update(schedule_timestamps=[start + timedelta(minutes=5 * i) for i in range(8)],
                solar_forecast=[1.] + [0.] * 7, load_forecast=[0.] * 8,
                current_soc=1., allow_grid_charge=False)
    plan = _ev_plan(module, energy_needed_kwh=.06, max_power_kw=(1.,) + (0.,) * 7,
                    allow_grid=(False,) * 8, allow_battery=(False,) * 8,
                    deadline_requirements=((0, .06),))

    result = optimizer.optimize(**args, ev_plan=plan)

    assert result.feasible and result.solver_used == 'highs' and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(0)
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([.06])


def test_battery_plan_shrinks_when_the_car_needs_the_same_headroom(
    optimizer_module,
):
    # The regression this whole change exists for. The car is plugged in only
    # across the two cheap slots and needs every one of its 7 kW there, so the
    # battery genuinely cannot have the whole connection any more.
    scenario = _kwargs(cheap_slots=(0, 1))
    without_ev = _optimizer(optimizer_module).optimize(**scenario)
    with_ev = _optimizer(optimizer_module).optimize(
        **scenario,
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            energy_needed_kwh=14.0,
        ),
    )

    peak_without = max(battery_kw for battery_kw, _ev in _flows(without_ev))
    peak_with = max(battery_kw for battery_kw, _ev in _flows(with_ev))
    # 16.1 kW limit less 0.5 kW house less the car's 7 kW leaves 8.6 kW.
    assert peak_without == pytest.approx(14.7, abs=0.1)
    assert peak_with == pytest.approx(8.6, abs=0.1)


def test_no_ev_plan_leaves_the_model_unchanged(optimizer_module):
    baseline = _optimizer(optimizer_module).optimize(**_kwargs())
    with_empty_plan = _optimizer(optimizer_module).optimize(
        **_kwargs(),
        ev_plan=_ev_plan(optimizer_module, energy_needed_kwh=0.0),
    )

    assert _flows(baseline) == _flows(with_empty_plan)
    assert all(action.ev_charge_w == 0 for action in baseline.schedule.actions)


def test_impossible_ev_demand_stays_feasible_and_charges_what_it_can(
    optimizer_module,
):
    # A hard delivery constraint would make the whole solve infeasible and drop
    # every user to the greedy fallback over one unreachable car target.
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            energy_needed_kwh=90.0,
        ),
    )

    assert result.feasible
    delivered_kwh = sum(ev_kw for _b, ev_kw in _flows(result))
    # Fills the two available slots at full rate rather than giving up.
    assert delivered_kwh == pytest.approx(14.0, abs=0.05)


def test_ev_only_charges_inside_its_plugged_in_window(optimizer_module):
    optimizer = _optimizer(optimizer_module)

    result = optimizer.optimize(
        **_kwargs(),
        ev_plan=_ev_plan(
            optimizer_module,
            max_power_kw=(0.0, 0.0, 0.0, 0.0, 7.0, 7.0, 7.0, 7.0),
            energy_needed_kwh=14.0,
        ),
    )

    flows = _flows(result)
    assert all(ev_kw == pytest.approx(0.0) for _b, ev_kw in flows[:4])
    assert sum(ev_kw for _b, ev_kw in flows[4:]) == pytest.approx(14.0, abs=0.05)


def test_greedy_fallback_accounts_for_the_car_as_known_load(optimizer_module):
    # The greedy heuristic cannot co-optimize, but it must not plan battery
    # charge against import headroom the car is going to occupy. It takes the
    # car as known load, which is visible in the charge ceiling it works to.
    optimizer = _optimizer(optimizer_module)

    without_ev_kw = optimizer._charge_limit_kw(0.5, 0.0, True)
    with_ev_kw = optimizer._charge_limit_kw(0.5 + 7.0, 0.0, True)

    assert without_ev_kw == pytest.approx(14.7)
    assert with_ev_kw == pytest.approx(8.6, abs=0.01)


def test_greedy_fallback_reports_the_ev_draw_it_assumed(optimizer_module):
    optimizer = _optimizer(optimizer_module)
    scenario = _kwargs()

    greedy = optimizer._solve_greedy(
        8,
        scenario["import_prices"],
        scenario["export_prices"],
        [0.0] * 8,
        [0.5] * 8,
        0.10,
        "cost",
        ev_plan=_ev_plan(optimizer_module),
    )

    ev_kwh = sum(
        action.ev_charge_w / 1000.0 for action in greedy.schedule.actions
    )
    assert ev_kwh == pytest.approx(14.0, abs=0.05)


def test_overlay_and_decision_variable_are_mutually_exclusive():
    # Regression: the coordinator has always folded planned EV load into the
    # load forecast. Adding the ev_charge decision variable without disabling
    # that overlay counts the car twice and understates import headroom.
    source = (
        Path(__file__).resolve().parents[1]
        / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
    ).read_text()

    assert "deadline_plan = self._build_ev_charge_plan(" in source
    assert "self._pending_ev_charge_plan = self._merge_shared_opportunity(" in source
    assert "self._price_timestamps(n_ev)" in source
    assert "suppressed_loadpoint_ids" in source
    # The solve must consume the plan decided at overlay time, not rebuild it
    # after the overlay has already been applied to load.
    assert 'ev_charge_plan = getattr(self, "_pending_ev_charge_plan", None)' in source


def test_double_counting_would_halve_the_battery_plan(optimizer_module):
    # Guards the arithmetic the exclusivity protects: if the car were counted
    # in load *and* as a decision variable, the battery would be squeezed by
    # twice the car's draw.
    scenario = _kwargs(cheap_slots=(0, 1))
    plan = _ev_plan(
        optimizer_module,
        max_power_kw=(7.0, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        energy_needed_kwh=14.0,
    )
    correct = _optimizer(optimizer_module).optimize(**scenario, ev_plan=plan)

    doubled = dict(scenario)
    doubled["load_forecast"] = [0.5 + 7.0, 0.5 + 7.0] + [0.5] * 6
    wrong = _optimizer(optimizer_module).optimize(**doubled, ev_plan=plan)

    peak_correct = max(b for b, _ev in _flows(correct))
    peak_wrong = max(b for b, _ev in _flows(wrong))
    assert peak_correct == pytest.approx(8.6, abs=0.1)
    assert peak_wrong < peak_correct - 5.0


# --------------------------------------------------------------------------
# #371: the coordinator's hand-off of EV demand into the LP.
#
# _regenerate_plan() stamps ChargingPlan.target_time from an HA-local *naive*
# clock. _build_ev_charge_plan() parsed it back naive and compared it against
# an aware dt_util.now(), raising TypeError into its own broad guard -- so
# every Smart Schedule vehicle with a departure time silently got no LP
# co-optimization at all, and its planner-chosen windows were handed to the
# solve as fixed load instead.
#
# Source-extracted (AGENTS.md pattern) so the published method body runs.
# --------------------------------------------------------------------------

_PERTH = timezone(timedelta(hours=8))
_NOW = datetime(2026, 8, 20, 6, 25, tzinfo=_PERTH)


def _extract_build_ev_charge_plan():
    import ast

    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "_build_ev_charge_plan"
        ):
            return ast.get_source_segment(source, node)
    raise AssertionError("_build_ev_charge_plan not found in coordinator.py")


@pytest.fixture(scope='module')
def native_evse_planning_floor_code():
    """Load the production current-floor rule without importing charger I/O."""
    import ast

    path = COMPONENT_ROOT / 'automations/actions.py'
    names = {'_coerce_positive_int', '_effective_min_charge_amps'}
    nodes: list[ast.stmt] = [node for node in ast.parse(path.read_text()).body if (
        isinstance(node, ast.FunctionDef) and node.name in names
        or isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == 'OCPP_MIN_CHARGE_AMPS'
            for target in node.targets
        )
    )]
    assert len(nodes) == 3
    return compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec')


@pytest.fixture(scope='module')
def smart_backend_code():
    """Use the same charger-enable and fallback decision as the shipped planner."""
    import ast

    path = COMPONENT_ROOT / 'automations/ev_charging_planner.py'
    names = {'_configured_charger_type', '_effective_auto_schedule_charger_type'}
    functions = {node.name: node for node in ast.parse(path.read_text()).body
                 if isinstance(node, ast.FunctionDef) and node.name in names}
    assert functions.keys() == names
    nodes: list[ast.stmt] = list(functions.values())
    return compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec',
                   flags=__import__('__future__').annotations.compiler_flag)


@pytest.fixture()
def build_ev_charge_plan(native_evse_planning_floor_code, smart_backend_code):
    """The real _build_ev_charge_plan, plus the log lines it swallows."""
    names = _STUBS + (
        "power_sync.automations",
        "power_sync.automations.actions",
        "power_sync.automations.ev_charging_planner",
        "power_sync.automations.shared_loadpoint",
        "power_sync.const",
        "power_sync.solar_surplus_config",
        "power_sync.optimization._ev_plan_probe",
    )
    saved = {name: sys.modules.get(name, _SENTINEL) for name in names}
    for name in names:
        sys.modules.pop(name, None)

    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: _NOW
    dt.utcnow = lambda: _NOW.astimezone(timezone.utc)
    dt.UTC = timezone.utc
    dt.DEFAULT_TIME_ZONE = _PERTH
    dt.parse_datetime = lambda value: datetime.fromisoformat(value)
    util.dt = dt
    ha.util = util
    sys.modules.update(
        {"homeassistant": ha, "homeassistant.util": util, "homeassistant.util.dt": dt}
    )

    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    automations = types.ModuleType("power_sync.automations")
    # This planner fixture has no settled EVSE pause and no configured EVAC
    # boost cutoff. Keep live charger state out of these economic-policy tests.
    actions = types.ModuleType("power_sync.automations.actions")
    from typing import Any, Optional
    vars(actions).update(Any=Any, Optional=Optional, HomeAssistant=object)
    exec(native_evse_planning_floor_code, actions.__dict__)
    setattr(actions, "_shared_smart_pause_without_draw", lambda _hass, _entry, _profile: False)
    setattr(actions, "_evac_battery_boost_cutoff", lambda _entry: None)
    planner = types.ModuleType("power_sync.automations.ev_charging_planner")
    planner.__package__ = "power_sync.automations"
    exec(smart_backend_code, vars(planner))
    shared_loadpoint = types.ModuleType("power_sync.automations.shared_loadpoint")
    holder: dict = {
        "executor": None,
        "solar_config": {
            "allow_parallel_charging": False,
            "max_battery_charge_rate_kw": 5.0,
            "household_buffer_kw": 0.0,
        },
    }
    planner.get_auto_schedule_executor = lambda: holder["executor"]
    planner._plan_policy_weekday = lambda plan, fallback: (
        datetime.fromisoformat(plan.target_time).astimezone(dt.DEFAULT_TIME_ZONE).weekday()
        if getattr(plan, "target_time", None) else fallback
    )
    planner.FREE_GRID_PRICE_EPSILON_CENTS = .001
    planner.is_smart_schedule_grid_price_allowed = (
        lambda *, source, price_cents, max_grid_price_cents, priority: (
            not str(source).startswith("grid")
            or str(getattr(priority, "value", priority) or "").lower()
            == "time_critical"
            or max_grid_price_cents is None
            or price_cents is None
            or float(price_cents) <= float(max_grid_price_cents)
        )
    )
    setattr(shared_loadpoint, "PROFILE_A_ID", "shared_ev_profile_a")
    setattr(shared_loadpoint, "PROFILE_B_ID", "shared_ev_profile_b")
    setattr(shared_loadpoint, "binding_for_entry", lambda _entry: None if holder.get("unshared") else object())
    setattr(
        shared_loadpoint,
        "canonical_shared_loadpoint_id",
        lambda _entry, vehicle_id, _charger_type=None: (
            holder.get("physical", "generic_ev")
            if vehicle_id in ("shared_ev_profile_a", "shared_ev_profile_b")
            else None
        ),
    )
    setattr(
        shared_loadpoint,
        "resolve_active_shared_profile",
        lambda _hass, _entry: holder.get("selected_profile"),
    )
    # This fixture controls the confirmed selection only; pending selection is
    # exercised with the actual shared binding and Smart executor separately.
    setattr(
        shared_loadpoint,
        "shared_planning_profile",
        lambda _hass, _entry, _now: (holder.get("selected_profile") if not holder.get("unshared") else None, None),
    )
    sys.modules.update(
        {
            "power_sync": package,
            "power_sync.optimization": optimization,
            "power_sync.automations": automations,
            "power_sync.automations.actions": actions,
            "power_sync.automations.ev_charging_planner": planner,
            "power_sync.automations.shared_loadpoint": shared_loadpoint,
        }
    )
    solar_config = importlib.import_module("power_sync.solar_surplus_config")
    setattr(solar_config, "get_stored_solar_surplus_config", lambda _entry: holder["solar_config"])

    warnings: list[str] = []
    probe = types.ModuleType("power_sync.optimization._ev_plan_probe")
    probe.__package__ = "power_sync.optimization"
    probe.dt_util = dt
    probe.timedelta = timedelta
    probe.__dict__["math"] = math
    probe.Any = object
    probe._LOGGER = types.SimpleNamespace(
        debug=lambda *args, **kwargs: None,
        info=lambda *args, **kwargs: None,
        warning=lambda message, *args: warnings.append(str(message) % args),
        error=lambda *args, **kwargs: None,
    )
    sys.modules["power_sync.optimization._ev_plan_probe"] = probe
    body = _extract_build_ev_charge_plan().splitlines()
    wrapped = "def _outer():\n" + "\n".join(f"    {line}" for line in body)
    wrapped += "\n    return _build_ev_charge_plan\n"
    exec(compile(wrapped, "<extracted>", "exec"), probe.__dict__)
    method = probe.__dict__["_outer"]()

    try:
        yield method, holder, warnings
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


_ENTRY = types.SimpleNamespace(entry_id="entry-1", data={}, options={})


def _ev_executor(target_time):
    plan = types.SimpleNamespace(
        target_time=target_time,
        energy_needed_kwh=13.75,
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    return types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={"veh-1": types.SimpleNamespace(current_plan=plan)},
        _settings={"veh-1": settings},
    )


def _solve_timestamps(count=48):
    return [_NOW + timedelta(minutes=30 * index) for index in range(count)]


@pytest.mark.parametrize("backend,physical", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
@pytest.mark.parametrize("preserve", [False, True])
def test_unshared_grid_window_models_battery_supply_unless_preserved(
    build_ev_charge_plan, optimizer_module, backend, physical, preserve,
):
    method, holder, warnings = build_ev_charge_plan
    holder["unshared"] = True
    times = _solve_timestamps(12)
    executor = _ev_executor(times[8].isoformat())
    holder["executor"] = executor
    entry = executor.config_entry = types.SimpleNamespace(entry_id="entry-1", data={}, options={
        f"{backend}_charger_enabled": True, "sigenergy_charger_type": "evac",
    })
    state = executor._state[physical] = executor._state.pop("veh-1")
    settings = executor._settings[physical] = executor._settings.pop("veh-1")
    settings.priority = "cost_optimized"
    settings.preserve_home_battery = preserve
    settings.max_charge_amps = 16
    state.current_plan.energy_needed_kwh = 4.0
    state.current_plan.windows = [types.SimpleNamespace(
        start_time=times[4].isoformat(), end_time=times[8].isoformat(),
        source="grid_cheap", estimated_power_kw=4.0, price_cents_kwh=31.0,
    )]
    coordinator = types.SimpleNamespace(config_entry=entry, _ev_integration_enabled=True,
                                        _config=types.SimpleNamespace(interval_minutes=30))
    plans = method(coordinator, times)
    assert warnings == []
    assert len(plans) == 1 and plans[0].allow_grid == (False,) * 4 + (True,) * 4 + (False,) * 4
    optimum = optimizer_module.BatteryOptimizer(capacity_wh=15000, max_charge_w=5000,
        max_discharge_w=5000, backup_reserve=0.05, interval_minutes=30, horizon_hours=6)
    result = optimum.optimize(import_prices=[0.31]*8 + [0.0]*4, export_prices=[0.08]*4 + [0.0]*8,
        solar_forecast=[0.0]*8 + [5.0]*4, load_forecast=[0.3]*12, current_soc=0.70,
        allow_battery_export=[True]*4 + [False]*8, allow_grid_charge=False,
        schedule_timestamps=times, ev_plan=plans)
    assert result.feasible
    assert sum(result.ev_charge_by_vehicle_w[physical]) * .5 / 1000 == pytest.approx(4, abs=.01)
    import_kwh = sum(result.grid_import_w[4:8]) * .5 / 1000
    # Preserve also imports the household load while the EV is on.
    if preserve:
        assert import_kwh >= 4.0
    else:
        assert import_kwh < 0.05, (import_kwh, result.battery_to_grid_w, result.grid_import_w)
    assert plans[0].allow_battery == (False,) * 4 + (not preserve,) * 4 + (False,) * 4


@pytest.mark.parametrize(
    "target_time",
    [
        None,
        "2026-08-20T15:00:00",           # HA-local naive: what is really stored
        "2026-08-20T15:00:00+08:00",     # aware control
    ],
    ids=["no-deadline", "naive-deadline", "aware-deadline"],
)
def test_a_stored_departure_time_still_reaches_the_solver(
    build_ev_charge_plan, target_time
):
    method, holder, warnings = build_ev_charge_plan
    holder["executor"] = _ev_executor(target_time)

    plans = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps()
    )

    assert plans is not None, warnings
    # One managed vehicle -> a one-entry per-vehicle list.
    assert len(plans) == 1
    plan = plans[0]
    assert plan.energy_needed_kwh == pytest.approx(13.75)
    assert max(plan.max_power_kw) == pytest.approx(11.04, abs=0.01)
    assert warnings == []


@pytest.mark.parametrize('physical', ['generic_ev', 'sigenergy_charger'])
@pytest.mark.parametrize('retail,blocked,grid_ok', [(.35, False, True), (.351, False, False), (None, False, False), (.35, True, False)])
def test_shared_cheapest_top_up_is_one_site_allocation(
    build_ev_charge_plan, optimizer_module, physical, retail, blocked, grid_ok,
):
    method, holder, warnings = build_ev_charge_plan
    profile = 'shared_ev_profile_a'
    times = _solve_timestamps(4)
    executor = _ev_executor((times[-1] + timedelta(minutes=30)).isoformat())
    holder.update(executor=executor, selected_profile=profile, physical=physical)
    executor.planner = types.SimpleNamespace(_is_grid_charging_blocked_at=lambda _: blocked)
    state = executor._state[profile] = executor._state.pop('veh-1')
    config = executor._settings[profile] = executor._settings.pop('veh-1')
    config.max_charge_amps = 31
    config.priority = 'cost_optimized'
    config.max_grid_price_cents = 35.
    state.current_plan.energy_needed_kwh = 6.6
    state.current_plan.windows = [types.SimpleNamespace(
        start_time=times[0].isoformat(), end_time=times[2].isoformat(), source=source,
        estimated_power_kw=power, price_cents_kwh=price, solar_top_up=top_up,
    ) for source, power, price, top_up in [
        ('solar_surplus', 2., 2., False),
        ('grid_cheap', 4.6, 35., True),
    ]]
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True,
                                        _config=types.SimpleNamespace(interval_minutes=30))
    plans = method(coordinator, times, retail_import_prices=[retail, retail, None, None])
    assert not warnings
    assert [p.vehicle_id for p in plans] == [profile]
    assert plans[0].allow_grid[:2] == (grid_ok, grid_ok)
    opt = optimizer_module.BatteryOptimizer(capacity_wh=40_300, max_charge_w=0, max_discharge_w=0,
        backup_reserve=.20, interval_minutes=30, horizon_hours=2, max_grid_import_w=4600)
    result = opt.optimize(import_prices=[.35]*4, export_prices=[.02]*4,
        solar_forecast=[2., 2., 0., 0.], load_forecast=[0.]*4, current_soc=.5,
        schedule_timestamps=times, ev_plan=plans)
    assert result.feasible
    assert sum(result.ev_charge_by_vehicle_w[profile][:2]) / 2000 == pytest.approx(6.6 if grid_ok else 2., abs=.01)
    assert max(result.grid_import_w) <= 4600 + 1


@pytest.mark.parametrize('physical', ['generic_ev', 'sigenergy_charger'])
def test_shared_resolved_evse_limits_reach_optimizer_and_overlay(
    build_ev_charge_plan, physical,
):
    import ast

    method, holder, warnings = build_ev_charge_plan
    holder['physical'] = physical
    holder['selected_profile'] = 'shared_ev_profile_a'
    executor = _ev_executor(None)
    holder['executor'] = executor
    settings = executor._settings.pop('veh-1')
    settings.max_charge_amps = 32
    settings.phases = 3  # stale configured phases: physical EVSE resolved one
    settings.voltage = 230
    executor._settings['shared_ev_profile_a'] = settings
    state = executor._state.pop('veh-1')
    executor._state['shared_ev_profile_a'] = state
    executor._sync_charger_params_from_vehicle_configs = lambda *_: None
    plan = state.current_plan
    plan.charging_power_step_kw = .23
    plan.charger_power_kw = 3.68  # physical cap below configured 32 A
    plan.windows = [types.SimpleNamespace(
        start_time=_NOW.isoformat(), end_time=(_NOW + timedelta(hours=2)).isoformat(),
        source='grid_cheap', estimated_power_kw=20., price_cents_kwh=10.,
    )]
    timestamps = _solve_timestamps()
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, hass=types.SimpleNamespace(),
        _ev_integration_enabled=True, _config=types.SimpleNamespace(interval_minutes=30),
        _price_timestamps=lambda n: timestamps[:n])
    plans = method(coordinator, timestamps)
    assert warnings == []
    assert len(plans) == 1
    assert max(plans[0].max_power_kw) == pytest.approx(3.68)
    assert plans[0].min_power_kw == pytest.approx(1.38)

    source = (COMPONENT_ROOT / 'optimization' / 'coordinator.py').read_text()
    node = next(n for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.FunctionDef) and n.name == '_get_ev_planned_load_components')
    wrapped = 'def _outer():\n' + '\n'.join('    ' + line for line in
        ast.get_source_segment(source, node).splitlines()) + '\n    return _get_ev_planned_load_components\n'
    namespace = method.__globals__
    namespace['datetime'] = datetime
    exec(compile(wrapped, '<overlay-probe>', 'exec'), namespace)
    overlay = namespace['_outer']()(coordinator, 4)
    assert overlay['shared_ev_profile_a'] == pytest.approx([3680.] * 4)


def test_a_naive_deadline_bounds_the_window_like_an_aware_one(
    build_ev_charge_plan,
):
    method, holder, _ = build_ev_charge_plan
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    timestamps = _solve_timestamps()

    holder["executor"] = _ev_executor("2026-08-20T15:00:00")
    naive = method(coordinator, timestamps)[0]
    holder["executor"] = _ev_executor("2026-08-20T15:00:00+08:00")
    aware = method(coordinator, timestamps)[0]

    assert naive.max_power_kw == aware.max_power_kw
    # 06:25 -> 15:00 on 30-minute slots: the car is unavailable after that.
    assert naive.max_power_kw[-1] == 0.0


def test_a_deadline_already_past_is_still_skipped(build_ev_charge_plan):
    method, holder, _ = build_ev_charge_plan
    holder["executor"] = _ev_executor("2026-08-20T05:00:00")

    assert (
        method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps())
        == []
    )


@pytest.mark.parametrize(('minutes_after_horizon', 'expected'), [(30, 8.23), (120, 0)])
def test_out_of_horizon_departure_requires_only_unavoidable_progress(
    build_ev_charge_plan, minutes_after_horizon, expected,
):
    method, holder, warnings = build_ev_charge_plan
    timestamps = _solve_timestamps()
    horizon_end = timestamps[-1] + timedelta(minutes=30)
    departure = horizon_end + timedelta(minutes=minutes_after_horizon)
    holder['executor'] = _ev_executor(departure.isoformat())
    plans = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True,
                         _config=types.SimpleNamespace(interval_minutes=30)), timestamps)
    assert warnings == []
    if expected:
        plan, = plans
        assert plan.staged_requirements == ((len(timestamps) - 1, pytest.approx(expected)),)
        assert plan.energy_needed_kwh == pytest.approx(13.75)
    else:
        assert plans == []


@pytest.mark.parametrize(("starting_soc", "expected_power"), [(49.9, [1440.]), (99.9, [])])
def test_smart_completion_uses_real_window_but_never_crosses_full(
    optimizer_module, build_ev_charge_plan, starting_soc, expected_power,
):
    method, holder, warnings = build_ev_charge_plan
    args = _kwargs()
    start = _NOW
    timestamps = [start + timedelta(minutes=5*i) for i in range(8)]
    departure = (start + timedelta(minutes=40)).isoformat()
    holder['executor'] = executor = _ev_executor(departure)
    current = executor._state['veh-1'].current_plan
    current.current_soc = starting_soc
    current.effective_battery_capacity_kwh = 54.
    current.energy_needed_kwh = .06  # AC-side energy to the configured target.
    current.windows = [types.SimpleNamespace(
        start_time=start.isoformat(), end_time=departure, source="grid_cheap",
        price_cents_kwh=-10., estimated_power_kw=4.,
    )]
    plans = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), timestamps)
    assert warnings == [] and len(plans) == 1

    args.update(schedule_timestamps=timestamps, import_prices=[-.1] * 8,
                export_prices=[0.] * 8, load_forecast=[0.] * 8, current_soc=1.,
                allow_grid_charge=False)
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=8)
    result = optimizer.optimize(**args, ev_plan=plans)
    assert result.feasible and not result.degraded
    assert [w for w in result.ev_charge_by_vehicle_w['veh-1'] if w > 1] == pytest.approx(expected_power)
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([0. if expected_power else .06])


@pytest.mark.parametrize('slot,target_kwh,watts,near_full,elapsed_s', [
    (0, .20, 4000., False, 0), (0, .20, 4000., False, 30),
    (3, .20, 4000., False, 0), (3, .04, 2400., True, 0),
])
def test_smart_departure_credits_only_usable_time(
    optimizer_module, build_ev_charge_plan, slot, target_kwh, watts, near_full, elapsed_s,
):
    method, holder, warnings = build_ev_charge_plan
    timestamps = [_NOW + timedelta(minutes=5 * i, seconds=-elapsed_s) for i in range(8)]
    departure = (timestamps[slot] + timedelta(minutes=1)).isoformat()
    holder['executor'] = executor = _ev_executor(departure)
    executor._settings['veh-1'].max_charge_amps = 16
    executor._settings['veh-1'].voltage = 250
    current = executor._state['veh-1'].current_plan
    current.energy_needed_kwh = target_kwh
    if near_full:
        current.current_soc = 99.9
        current.effective_battery_capacity_kwh = 45.
    current.windows = [types.SimpleNamespace(
        start_time=timestamps[slot].isoformat(), end_time=departure,
        source='grid_cheap', price_cents_kwh=10., estimated_power_kw=4.,
    )]
    plans = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), timestamps)
    assert warnings == [] and len(plans) == 1
    assert plans[0].max_power_kw[slot] == pytest.approx(4.)

    args = _kwargs()
    args.update(schedule_timestamps=timestamps, import_prices=[.1] * 8,
                export_prices=[0.] * 8, load_forecast=[0.] * 8,
                solar_forecast=[0.] * 8, current_soc=1., allow_grid_charge=False)
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=1)
    result = optimizer.optimize(**args, ev_plan=plans)
    assert result.feasible and not result.degraded
    assert [w for w in result.ev_charge_by_vehicle_w['veh-1'] if w > 1] == pytest.approx([watts])
    (_, required, shortfall), = result.ev_solver_deadlines['veh-1']
    assert required == pytest.approx(target_kwh)
    assert shortfall == pytest.approx(target_kwh - watts * (60 - elapsed_s) / 3600000.)


@pytest.mark.parametrize("selected_profile", ("shared_ev_profile_a", "shared_ev_profile_b"))
def test_shared_loadpoint_optimizer_accepts_only_the_selected_logical_plan(
    build_ev_charge_plan, selected_profile
):
    """A stale sibling plan cannot become a second demand envelope after restart."""
    method, holder, warnings = build_ev_charge_plan
    shared_plan = types.SimpleNamespace(target_time=None, energy_needed_kwh=13.75)
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    holder["selected_profile"] = selected_profile
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "shared_ev_profile_a": types.SimpleNamespace(current_plan=shared_plan),
            "shared_ev_profile_b": types.SimpleNamespace(current_plan=shared_plan),
            "generic_ev": types.SimpleNamespace(current_plan=shared_plan),
        },
        _settings={
            "shared_ev_profile_a": settings,
            "shared_ev_profile_b": settings,
            "generic_ev": settings,
        },
    )

    plans = method(
        types.SimpleNamespace(config_entry=_ENTRY, hass=types.SimpleNamespace(), _ev_integration_enabled=True),
        _solve_timestamps(),
    )
    assert len(plans) == 1
    assert plans[0].vehicle_id == selected_profile
    assert plans[0].energy_needed_kwh == pytest.approx(13.75)

    coordinator = types.SimpleNamespace(
        config_entry=_ENTRY, hass=types.SimpleNamespace(), _ev_integration_enabled=True,
        _use_historical_ev_data=True,
        _historical_ev_plans={
            "shared_ev_profile_a": types.SimpleNamespace(target_time=None, energy_needed_kwh=8.0),
            "shared_ev_profile_b": types.SimpleNamespace(target_time=None, energy_needed_kwh=10.0),
        },
    )
    plans = method(coordinator, _solve_timestamps())

    assert warnings == []
    assert len(plans) == 1
    assert plans[0].vehicle_id == selected_profile
    assert plans[0].forecast_only
    assert plans[0].energy_needed_kwh == pytest.approx(
        8.0 if selected_profile == "shared_ev_profile_a" else 10.0
    )


def test_disabling_ev_integration_preserves_selected_private_plan(build_ev_charge_plan):
    """The LP toggle excludes B's demand without erasing either logical plan."""
    method, holder, warnings = build_ev_charge_plan
    plan_a = types.SimpleNamespace(target_time=None, energy_needed_kwh=9.0)
    plan_b = types.SimpleNamespace(target_time=None, energy_needed_kwh=13.75)
    settings = types.SimpleNamespace(
        enabled=True, max_charge_amps=46, voltage=240, phases=1, min_charge_amps=6,
    )
    holder["selected_profile"] = "shared_ev_profile_b"
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "shared_ev_profile_a": types.SimpleNamespace(current_plan=plan_a),
            "shared_ev_profile_b": types.SimpleNamespace(current_plan=plan_b),
        },
        _settings={"shared_ev_profile_a": settings, "shared_ev_profile_b": settings},
    )
    coordinator = types.SimpleNamespace(
        config_entry=_ENTRY, hass=types.SimpleNamespace(), _ev_integration_enabled=True,
    )
    timestamps = _solve_timestamps()
    assert [p.vehicle_id for p in method(coordinator, timestamps)] == ["shared_ev_profile_b"]
    coordinator._ev_integration_enabled = False
    assert method(coordinator, timestamps) is None
    assert holder["executor"]._state["shared_ev_profile_a"].current_plan is plan_a
    assert holder["executor"]._state["shared_ev_profile_b"].current_plan is plan_b
    coordinator._ev_integration_enabled = True
    assert [p.vehicle_id for p in method(coordinator, timestamps)] == ["shared_ev_profile_b"]
    assert warnings == []


@pytest.mark.parametrize("unresolved_selector", (None, "unmapped"))
def test_shared_loadpoint_optimizer_has_no_demand_without_a_resolved_selector(
    build_ev_charge_plan, unresolved_selector
):
    """A selector failure cannot emit either logical or physical shared demand."""
    method, holder, warnings = build_ev_charge_plan
    shared_plan = types.SimpleNamespace(target_time=None, energy_needed_kwh=13.75)
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    holder["selected_profile"] = unresolved_selector
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "shared_ev_profile_a": types.SimpleNamespace(current_plan=shared_plan),
            "shared_ev_profile_b": types.SimpleNamespace(current_plan=shared_plan),
            "generic_ev": types.SimpleNamespace(current_plan=shared_plan),
        },
        _settings={
            "shared_ev_profile_a": settings,
            "shared_ev_profile_b": settings,
            "generic_ev": settings,
        },
    )

    plans = method(
        types.SimpleNamespace(config_entry=_ENTRY, hass=types.SimpleNamespace(), _ev_integration_enabled=True),
        _solve_timestamps(),
    )

    assert warnings == []
    assert plans == []


@pytest.mark.parametrize(
    ("window_start", "first_slot_kw"),
    [
        (_NOW - timedelta(seconds=9), 3.45),
        (_NOW + timedelta(seconds=9), 0.0),
    ],
    ids=["already-open", "still-future"],
)
def test_rolling_solve_uses_live_time_for_in_progress_ev_slot(
    build_ev_charge_plan, window_start, first_slot_kw,
):
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor(None)
    state = executor._state["veh-1"]
    state.is_charging = True
    state.current_plan.windows = [
        types.SimpleNamespace(
            start_time=window_start.isoformat(),
            end_time=(_NOW + timedelta(minutes=9)).isoformat(),
            source="grid_offpeak",
            price_cents_kwh=0.0,
            estimated_power_kw=3.45,
        ),
    ]
    executor._settings["veh-1"].max_charge_amps = 15
    executor._settings["veh-1"].voltage = 230
    holder["executor"] = executor
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    slot_start = _NOW - timedelta(seconds=12)
    timestamps = [slot_start + timedelta(minutes=5 * index) for index in range(3)]

    plan = method(coordinator, timestamps)[0]

    assert warnings == []
    assert plan.max_power_kw == (first_slot_kw, 3.45, 0.0)
    assert plan.allow_grid == (bool(first_slot_kw), True, False)


@pytest.mark.parametrize(('days', 'needed', 'allow'), [(4, 14., True), (1, 0., True), (1, 14., False)])
def test_smart_policy_without_required_progress_admits_one_independent_ev(
    build_ev_charge_plan, days, needed, allow,
):
    """Keep an actual blocked deadline distinct from a loadpoint with no obligation."""
    import ast
    from power_sync.optimization.ev_load_plan import EVChargePlan

    build, holder, warnings = build_ev_charge_plan
    vehicle = 'shared_ev_profile_a'
    holder['selected_profile'] = vehicle
    executor = holder['executor'] = _ev_executor((_NOW + timedelta(days=days)).isoformat())
    state = executor._state[vehicle] = executor._state.pop('veh-1')
    executor._settings[vehicle] = executor._settings.pop('veh-1')
    state.current_plan.energy_needed_kwh = needed
    state.current_plan.windows = []
    times = _solve_timestamps(96)
    canonical = lambda ids: {key: 'generic_ev' for key in ids}
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True,
                                        _canonical_ev_loadpoint_ids=canonical)
    policy = {}
    smart = build(coordinator, times, policy_diagnostics_out=policy)
    assert not warnings and not smart and vehicle in policy
    source = (COMPONENT_ROOT / 'optimization' / 'coordinator.py').read_text()
    node = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)
                and n.name == '_admit_joint_price_plans')
    ns = dict(build.__globals__)
    exec(compile(ast.Module([node], []), '<joint admission>', 'exec'), ns)
    candidate = EVChargePlan(vehicle_id=vehicle, max_power_kw=(0., 4.), energy_needed_kwh=0.,
                             optional_capacity_kwh=5.)
    admit = ns['_admit_joint_price_plans']
    assert admit(coordinator, smart, [candidate, candidate], policy_loadpoints=policy) == (
        [candidate] if allow else []
    )
    # An evaluated profile must never free up its charger for a sibling alias.
    from dataclasses import replace
    assert not admit(coordinator, smart, [replace(candidate, vehicle_id='shared_ev_profile_b')],
                     policy_loadpoints=policy)


def test_optimizer_plan_uses_smart_schedule_windows_and_policy(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    windows = [
        types.SimpleNamespace(
            start_time="2026-08-20T08:00:00+08:00",
            end_time="2026-08-20T09:00:00+08:00",
            source="grid_offpeak",
            estimated_power_kw=7.0,
        ),
        types.SimpleNamespace(
            start_time="2026-08-20T12:00:00+08:00",
            end_time="2026-08-20T13:00:00+08:00",
            source="solar_surplus",
            estimated_power_kw=5.0,
        ),
    ]
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=13.75,
        windows=windows,
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=46,
        voltage=240,
        phases=1,
        min_charge_amps=6,
        get_effective_consume_battery_level=lambda _weekday: 30,
        get_effective_stop_at_battery_floor=lambda _weekday: True,
        get_effective_preserve_home_battery=lambda _weekday: False,
        get_effective_min_battery_to_start=lambda _weekday: 20,
        get_effective_limit_grid_import=lambda _weekday: True,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    policy_diagnostics = {}
    plan = method(coordinator, _solve_timestamps(), policy_diagnostics_out=policy_diagnostics)[0]

    assert warnings == []
    assert plan.charge_efficiency == 1.0
    assert plan.energy_needed_kwh == pytest.approx(13.75)
    grid_slots = [
        index
        for index, source in enumerate(plan.window_source)
        if source == "grid_offpeak"
    ]
    solar_slots = [
        index
        for index, source in enumerate(plan.window_source)
        if source == "solar_surplus"
    ]
    assert grid_slots and solar_slots
    assert all(
        plan.max_power_kw[index] == pytest.approx(11.04)
        for index in grid_slots
    )
    assert all(
        plan.max_power_kw[index] == pytest.approx(5.0)
        for index in solar_slots
    )
    assert all(plan.allow_grid[index] for index in grid_slots)
    assert all(plan.allow_battery[index] for index in grid_slots)
    assert all(plan.battery_floor_soc[index] == pytest.approx(0.30) for index in grid_slots)
    assert all(plan.min_start_soc[index] == 0.0 for index in grid_slots)
    assert all(not plan.allow_grid[index] for index in solar_slots)
    assert all(not plan.allow_battery[index] for index in solar_slots)
    assert all(plan.min_start_soc[index] == 0.0 for index in solar_slots)
    assert all(
        not plan.allow_min_start_solar_exception[index]
        for index in solar_slots
    )
    assert all(plan.limit_grid_import[index] for index in grid_slots + solar_slots)
    policy_segments = policy_diagnostics["veh-1"]["segments"]
    assert all(segment["min_start_soc_pct"] == 0.0 for segment in policy_segments)
    assert {segment["window_source"] for segment in policy_segments} >= {
        "grid_offpeak",
        "solar_surplus",
    }
    assert all(
        plan.max_power_kw[index] == 0.0
        for index, source in enumerate(plan.window_source)
        if not source
    )


def test_optimizer_rejects_a_stale_grid_window_above_current_price_cap(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        priority="cost_optimized",
        max_grid_price_cents=40.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="grid_offpeak",
                estimated_power_kw=7.0,
                price_cents_kwh=30.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=240,
        phases=1,
        min_charge_amps=6,
        get_effective_max_grid_price=lambda _weekday: 25.0,
        get_effective_priority=lambda _weekday: "cost_optimized",
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
            )
        },
        _settings={"veh-1": settings},
    )

    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True)
    policy_diagnostics = {}
    plans = method(coordinator, _solve_timestamps(), policy_diagnostics_out=policy_diagnostics)

    assert plans == []
    assert warnings == []
    assert any(
        segment["constraint_reason"] == "price_blocked"
        for segment in policy_diagnostics["veh-1"]["segments"]
    )


@pytest.mark.parametrize(
    ('departure_strategy', 'price_cents', 'expected_grid', 'expected_credit'),
    [('solar_preferred', 10., True, .10), ('solar_preferred', 12., False, 0.),
     ('time_critical', 32., True, 0.), ('solar_only', 8., False, 0.),
     ('solar_only', None, False, 0.), ('solar_only', 0., True, 0.)],
)
def test_smart_grid_cap_and_solar_bonus_follow_departure_day_across_midnight(
    build_ev_charge_plan, departure_strategy, price_cents, expected_grid, expected_credit,
):
    method, holder, warnings = build_ev_charge_plan
    start = _NOW.replace(hour=23, minute=30)
    midnight = start + timedelta(minutes=30)
    departure = midnight + timedelta(hours=1)
    settings = types.SimpleNamespace(enabled=True, max_charge_amps=32, voltage=240,
        phases=1, min_charge_amps=6,
        get_effective_priority=lambda day: departure_strategy if day == departure.weekday() else 'cost_optimized',
        get_effective_max_grid_price=lambda day: 10. if day == departure.weekday() else 30.)
    plan = types.SimpleNamespace(target_time=departure.isoformat(), energy_needed_kwh=2.,
        windows=[types.SimpleNamespace(start_time=start.isoformat(), end_time=midnight.isoformat(),
                    source='grid_offpeak', estimated_power_kw=4., price_cents_kwh=price_cents),
                 types.SimpleNamespace(start_time=midnight.isoformat(), end_time=departure.isoformat(),
                    source='solar_surplus', estimated_power_kw=4.)])
    holder['executor'] = types.SimpleNamespace(config_entry=_ENTRY,
        _state={'car': types.SimpleNamespace(current_plan=plan)}, _settings={'car': settings})
    [intent] = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
                      [start, midnight, midnight + timedelta(minutes=30), departure])
    assert warnings == []
    assert intent.allow_grid[:2] == (expected_grid, False)
    assert intent.smart_solar_preference_per_kwh[0] == expected_credit
    assert intent.max_power_kw[1] == 4.


def test_shared_solar_only_free_grid_exception_does_not_add_battery_permission(
    build_ev_charge_plan,
):
    method, holder, warnings = build_ev_charge_plan
    profile = 'shared_ev_profile_a'
    holder['selected_profile'] = profile
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(3)]
    plan = types.SimpleNamespace(target_time=stamps[2].isoformat(), energy_needed_kwh=.3, windows=[])
    settings = types.SimpleNamespace(enabled=True, max_charge_amps=25, voltage=240,
        phases=1, min_charge_amps=6, priority='solar_only', max_grid_price_cents=10.)
    holder['executor'] = types.SimpleNamespace(config_entry=_ENTRY,
        planner=types.SimpleNamespace(_is_grid_charging_blocked_at=lambda _: False),
        _settings={profile: settings}, _state={profile: types.SimpleNamespace(current_plan=plan)})
    [intent] = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
        stamps, retail_import_prices=[.10, .0, .10])
    assert warnings == []
    assert intent.allow_grid == (False, True, False)
    assert intent.allow_battery == (False, False, False)


@pytest.mark.parametrize('priority', ['cost_optimized', 'solar_only'])
def test_smart_solve_can_select_future_slot_the_legacy_draft_omitted(
    build_ev_charge_plan, optimizer_module, monkeypatch, priority,
):
    method, holder, warnings = build_ev_charge_plan
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(8)]
    profile = 'shared_ev_profile_a'
    holder['selected_profile'] = profile
    solar_only = priority == 'solar_only'
    plan = types.SimpleNamespace(target_time=stamps[7].isoformat(), energy_needed_kwh=.5,
        windows=[] if solar_only else [types.SimpleNamespace(start_time=stamps[0].isoformat(),
            end_time=stamps[1].isoformat(), source='grid_offpeak', price_cents_kwh=10.)])
    settings = types.SimpleNamespace(enabled=True, max_charge_amps=25, voltage=240,
        phases=1, min_charge_amps=6, priority=priority, max_grid_price_cents=10.)
    holder['executor'] = types.SimpleNamespace(config_entry=_ENTRY,
        planner=types.SimpleNamespace(_is_grid_charging_blocked_at=lambda ts: ts == stamps[3]),
        _settings={profile: settings}, _state={profile: types.SimpleNamespace(current_plan=plan)})
    retail = [.10, .12, .00, .00, .08, .06, .09, -.20]
    solar = [0., 0., 0., 0., 0., 6000., 0., 6000.]
    module = optimizer_module
    optional = _ev_plan(module, vehicle_id=profile, energy_needed_kwh=0.,
                        optional_capacity_kwh=1., max_power_kw=(0.,) * 4 + (6.,) + (0.,) * 3)
    [intent] = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
        stamps, retail_import_prices=retail, priced_slots=[True, True, False, True, True, True, True, True],
        solar_forecast_w=solar, native_home_load_w=[0.] * len(stamps))
    assert warnings == []
    assert intent.max_power_kw == ((0., 0., 0., 0., 0., 6., 0., 0.) if solar_only else
                                   (6., 0., 0., 0., 6., 6., 6., 0.))
    assert intent.allow_grid[5] is not solar_only
    if not solar_only:
        ev_load = sys.modules['power_sync.optimization.ev_load_plan']
        merged = ev_load.merge_deadline_opportunity(intent, optional)
        assert merged.opportunistic_slots[4] and not merged.opportunistic_slots[5]
        assert merged.smart_overlap.max_power_kw[4] == 6.

    def solve(**kwargs):
        # Test future tariff/PV eligibility without a third, battery source.
        optimizer = module.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_discharge_w=0)
        return optimizer.optimize(import_prices=retail, export_prices=[.14] * len(stamps),
            load_forecast=[0.] * len(stamps), solar_forecast=[w / 1000 for w in solar], current_soc=1.,
            allow_grid_charge=False, allow_battery_export=False,
            schedule_timestamps=stamps, **kwargs)

    result = solve(ev_plan=intent)
    assert result.feasible and not result.degraded
    # Cost mode buys at 8c and sells the following PV at 14c. Buying
    # at 6c while exporting the same site's PV is not a feasible option.
    if not solar_only:
        assert result.ev_charge_by_vehicle_w[profile] == pytest.approx([0] * 4 + [6000, 0, 0, 0], abs=1)
        assert result.grid_import_w[4:6] == pytest.approx([6000, 0], abs=1)
        assert result.grid_export_w[4:6] == pytest.approx([0, 6000], abs=1)
    else:
        assert result.ev_charge_by_vehicle_w[profile] == pytest.approx([0] * 5 + [6000, 0, 0], abs=1)
        assert result.ev_source_by_vehicle_w[profile]['solar'][5] == pytest.approx(6000)
        assert not any(result.ev_source_by_vehicle_w[profile]['grid'])
    # An unavailable solver must not turn the added forecast slots into an
    # ASAP charging profile or change the legacy fallback load.
    monkeypatch.setattr(module, 'HIGHS_AVAILABLE', False)
    legacy = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), stamps) or None
    failed = solve(ev_plan=intent)
    reference = solve(ev_plan=legacy)
    assert failed.solver_used == reference.solver_used != 'highs'
    assert failed.ev_charge_by_vehicle_w == reference.ev_charge_by_vehicle_w


@pytest.mark.parametrize('parallel', [True, False])
@pytest.mark.parametrize('draft_kind', ['empty', 'above_cap', 'away'])
def test_smart_departure_exposes_pv_without_opportunistic_reserves(
    build_ev_charge_plan, optimizer_module, parallel, draft_kind,
):
    build, holder, warnings = build_ev_charge_plan
    profile = holder['selected_profile'] = 'shared_ev_profile_a'
    holder['solar_config'] = {'enabled': parallel, 'household_buffer_kw': .5,
        'allow_parallel_charging': parallel, 'max_battery_charge_rate_kw': 10., 'home_battery_minimum': 80.}
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(4)]
    ns = types.SimpleNamespace
    settings = ns(enabled=True, max_charge_amps=25, voltage=240, phases=1,
                  min_charge_amps=6, priority='cost_optimized', max_grid_price_cents=35.)
    draft = ns(windows=[], energy_needed_kwh=.4, target_time=stamps[-1].isoformat())
    if draft_kind == 'above_cap':
        draft.windows = [ns(start_time=stamps[0].isoformat(), end_time=stamps[2].isoformat(),
                            source='grid_offpeak', price_cents_kwh=20.)]
    holder['executor'] = ns(config_entry=_ENTRY, _settings={profile: settings},
        _state={profile: ns(current_plan=draft, last_decision=draft_kind)},
        planner=ns(_is_grid_charging_blocked_at=lambda _: False))
    prices, pv, home = [.50] * 4, [5000., 5000., 0., 6000.], [1000.] * 4
    [intent] = build(ns(config_entry=_ENTRY, _ev_integration_enabled=True), stamps,
                     retail_import_prices=prices, solar_forecast_w=pv, native_home_load_w=home)
    assert not warnings
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=1,
                                                   max_discharge_w=0, max_charge_w=0)
    result = optimizer.optimize(import_prices=prices, export_prices=[.04] * 4,
        load_forecast=[w / 1000 for w in home], solar_forecast=[w / 1000 for w in pv],
        current_soc=.8, allow_grid_charge=False, allow_battery_export=False,
        schedule_timestamps=stamps, ev_plan=intent)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    sources = result.ev_source_by_vehicle_w[profile]
    assert not any(sources['grid']) and not any(sources['battery'])
    assert sum(sources['solar']) == pytest.approx(4000. if draft_kind == 'away' else 4800.)
    assert intent.max_power_kw == (0. if draft_kind == 'away' else 4., 4., 0., 0.)
    assert intent.allow_grid == intent.allow_battery == (False,) * 4
    assert intent.window_source[0] == ('unavailable_now' if draft_kind == 'away' else 'solar_surplus')


@pytest.mark.parametrize('strategy,draft,retail,covered,expected', [
    ('cost_optimized', 5., .60, True, 0.),
    ('cost_optimized', 5., .05, False, 0.),
    ('solar_only', 0., .60, True, 0.),
    ('solar_only', 0., 0., False, 0.),
    ('solar_only', 0., 0., True, 3600.),
    ('time_critical', 5., .60, True, 3600.),
])
def test_shared_smart_rechecks_cached_grid_window_against_solve_tariff(
    build_ev_charge_plan, optimizer_module, strategy, draft, retail, covered, expected,
):
    method, holder, warnings = build_ev_charge_plan
    profile = 'shared_ev_profile_a'
    holder['selected_profile'] = profile
    stamps = [_NOW + timedelta(minutes=5 * i) for i in range(8)]
    plan = types.SimpleNamespace(target_time=stamps[1].isoformat(), energy_needed_kwh=.3,
        windows=[types.SimpleNamespace(start_time=stamps[0].isoformat(),
            end_time=stamps[1].isoformat(), source='grid_cheap', price_cents_kwh=draft)])
    settings = types.SimpleNamespace(enabled=True, max_charge_amps=16, voltage=230,
        phases=1, min_charge_amps=6, priority=strategy, max_grid_price_cents=15.)
    holder['executor'] = types.SimpleNamespace(config_entry=_ENTRY,
        planner=types.SimpleNamespace(_is_grid_charging_blocked_at=lambda _: False),
        _settings={profile: settings}, _state={profile: types.SimpleNamespace(current_plan=plan)})
    import_prices = [retail] + [.60] * 7
    intents = method(types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True),
        stamps, retail_import_prices=import_prices, priced_slots=[covered]+[True]*7)
    assert warnings == []
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_discharge_w=0)
    result = optimizer.optimize(import_prices=import_prices, export_prices=[0.] * len(stamps),
        load_forecast=[0.] * len(stamps), solar_forecast=[0.] * len(stamps), current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False, schedule_timestamps=stamps, ev_plan=intents)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    grid = result.ev_source_by_vehicle_w.get(profile, {}).get('grid', [0.])
    assert grid[0] == pytest.approx(expected, abs=1)


@pytest.mark.parametrize('price_option', [None, 0, 7.5])
def test_smart_solar_preference_uses_slot_strategy_and_saved_value(build_ev_charge_plan, price_option):
    method, holder, warnings = build_ev_charge_plan
    stamps = _solve_timestamps()
    entry = types.SimpleNamespace(entry_id=_ENTRY.entry_id, data={}, options={
        'smart_solar_preference_cents': price_option,
    } if price_option is not None else {})
    plan = types.SimpleNamespace(target_time=(stamps[2] + timedelta(hours=1)).isoformat(),
        energy_needed_kwh=2., windows=[types.SimpleNamespace(start_time=stamps[0].isoformat(),
            end_time=stamps[2].isoformat(), source='grid_offpeak', price_cents_kwh=12.)])
    settings = types.SimpleNamespace(enabled=True, max_charge_amps=32, voltage=240, phases=1,
        get_effective_priority=lambda _: 'solar_preferred', max_grid_price_cents=25.)
    holder['executor'] = types.SimpleNamespace(config_entry=entry,
        _state={'veh-1': types.SimpleNamespace(current_plan=plan)}, _settings={'veh-1': settings})
    subject = types.SimpleNamespace(config_entry=entry, _ev_integration_enabled=True)
    expected = (10.0 if price_option is None else price_option) / 100.0
    [solar] = method(subject, stamps)
    assert solar.smart_solar_preference_per_kwh == (expected, expected) + (0.,) * (len(stamps) - 2)
    settings.get_effective_priority = lambda _: 'cost_optimized'
    [cheapest] = method(subject, stamps)
    assert not any(cheapest.smart_solar_preference_per_kwh)
    assert warnings == []


@pytest.mark.parametrize("decision", ["away", "unplugged"])
def test_unavailable_vehicle_keeps_future_demand_but_zeros_current_slot(
    build_ev_charge_plan,
    decision,
):
    method, holder, warnings = build_ev_charge_plan
    charging_plan = types.SimpleNamespace(
        target_time="2026-08-20T15:00:00+08:00",
        energy_needed_kwh=7.0,
        windows=[
            types.SimpleNamespace(
                start_time="2026-08-20T06:00:00+08:00",
                end_time="2026-08-20T10:00:00+08:00",
                source="grid_offpeak",
                estimated_power_kw=7.0,
            )
        ],
    )
    settings = types.SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=240,
        phases=1,
        min_charge_amps=6,
    )
    holder["executor"] = types.SimpleNamespace(
        config_entry=_ENTRY,
        _state={
            "veh-1": types.SimpleNamespace(
                current_plan=charging_plan,
                is_charging=False,
                last_decision=decision,
            )
        },
        _settings={"veh-1": settings},
    )

    plan = method(
        types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True), _solve_timestamps()
    )[0]

    assert warnings == []
    assert plan.max_power_kw[0] == 0.0
    assert plan.max_power_kw[1] > 0.0
    assert plan.window_source[0] == "unavailable_now"


def test_reconciliation_keeps_the_planned_ev_draw(optimizer_module):
    """The published schedule is the reconciled one, so it must keep the car.

    ``reconcile_result_with_schedule`` restamps every action so the emitted
    plan matches physical dispatch, and the coordinator publishes *that*
    schedule. Rebuilding ``ScheduleAction`` there without ``ev_charge_w``
    zeroed the draw the LP had just solved. Since the load overlay is
    deliberately blanked whenever the LP co-optimizes the car, the plan was
    then left with no EV load from either source.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer.optimize(**kwargs, ev_plan=_ev_plan(optimizer_module))
    solved_ev_kwh = sum(ev_kw for _battery_kw, ev_kw in _flows(result))
    assert solved_ev_kwh > 1.0, "LP did not plan any EV charging to begin with"

    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    reconciled_ev_kwh = sum(
        (action.ev_charge_w or 0.0) / 1000.0
        for action in reconciled.schedule.actions
    )
    assert reconciled_ev_kwh == pytest.approx(solved_ev_kwh, abs=0.05)
    reconciled_source_kwh = sum(
        sum(series)
        for series in reconciled.ev_source_by_vehicle_w["car"].values()
    ) / 1000.0
    assert reconciled_source_kwh == pytest.approx(reconciled_ev_kwh, abs=0.05)


def test_the_infeasible_hold_still_plans_for_the_car(optimizer_module):
    """The self-consumption fallback must not lose the EV the way the LP path did.

    The coordinator blanks its EV load overlay whenever it passes an
    ``ev_plan``, so a fallback that ignores the plan emits a schedule with no
    EV demand at all — the same blind spot, reached by a different route. The
    hold has no ``ev_charge`` variable, so it takes the greedy path's
    conservative assumption instead: the car's as-soon-as-possible draw.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    plan = _ev_plan(optimizer_module)

    hold = optimizer._solve_self_consumption_hold(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=plan,
    )

    planned_ev_kwh = sum(
        (action.ev_charge_w or 0.0) / 1000.0
        for action in hold.schedule.actions
    )
    assert planned_ev_kwh == pytest.approx(plan.energy_needed_kwh, abs=0.05)
    assert sum(hold.ev_charge_by_vehicle_w["car"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh, abs=0.05
    )
    source_kwh = sum(
        sum(series)
        for series in hold.ev_source_by_vehicle_w["car"].values()
    ) / 1000.0
    assert source_kwh == pytest.approx(plan.energy_needed_kwh, abs=0.05)


@pytest.mark.parametrize("fallback", ["hold", "greedy"])
def test_paid_smart_boost_fallback_only_budgets_ordinary_start(optimizer_module, fallback):
    opt = _optimizer(optimizer_module)
    args = _kwargs()
    plan = _ev_plan(optimizer_module, max_power_kw=(4.,) + (0.,) * 7,
                    energy_needed_kwh=4., smart_boost_cutoff_soc=.40)
    method = opt._solve_self_consumption_hold if fallback == "hold" else opt._solve_greedy
    result = method(8, args["import_prices"], args["export_prices"], [1.] * 8, [0.] * 8,
                    .85, "cost", schedule_timestamps=args["schedule_timestamps"], ev_plan=plan)
    sources = result.ev_source_by_vehicle_w["car"]
    assert sources["battery"][0] == 0
    assert sources["solar"][0] + sources["grid"][0] == pytest.approx(4000.)


@pytest.mark.parametrize("fallback", ["hold", "greedy"])
def test_fallback_source_reporting_never_uses_a_policy_blocked_source(
    optimizer_module,
    fallback,
):
    """Fallback diagnostics retain the policy allocation, even with surplus."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["solar_forecast"] = [8.0] * 8
    plan = _ev_plan(
        optimizer_module,
        allow_grid=(True,) * 8,
        allow_solar=(False,) * 8,
        allow_battery=(False,) * 8,
    )
    method = (
        optimizer._solve_self_consumption_hold
        if fallback == "hold"
        else optimizer._solve_greedy
    )

    result = method(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=plan,
    )

    result = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    assert sum(result.ev_charge_by_vehicle_w["car"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh,
        abs=0.05,
    )
    assert max(result.ev_source_by_vehicle_w["car"]["solar"]) < 1.0
    assert max(result.ev_source_by_vehicle_w["car"]["battery"]) < 1.0
    assert sum(result.ev_source_by_vehicle_w["car"]["grid"]) / 1000.0 == pytest.approx(
        plan.energy_needed_kwh,
        abs=0.05,
    )


@pytest.mark.parametrize('fallback', ['hold', 'greedy'])
@pytest.mark.parametrize('pv_kw,physical_kwh,expected_w', [
    (4., .06, 0.), (1., .3, 0.), (1.4, .3, 1400.),
])
def test_fallback_serves_ev_only_at_executable_power(
    optimizer_module, fallback, pv_kw, physical_kwh, expected_w,
):
    module = optimizer_module
    optimizer = module.BatteryOptimizer(interval_minutes=5, horizon_hours=1)
    kwargs = _kwargs()
    plan = _ev_plan(module, energy_needed_kwh=.3, max_power_kw=(4.,) + (0.,) * 7,
                    physical_energy_cap_kwh=physical_kwh,
                    allow_grid=(False,) * 8, allow_battery=(False,) * 8)
    method = optimizer._solve_self_consumption_hold if fallback == 'hold' else optimizer._solve_greedy
    result = method(8, kwargs['import_prices'], kwargs['export_prices'],
                    [pv_kw] + [0.] * 7, [0.] * 8, 1., 'cost', ev_plan=plan)

    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(expected_w)
    assert result.ev_source_by_vehicle_w['car']['solar'][0] == pytest.approx(expected_w)


def test_fallback_honours_minimum_start_soc_for_new_but_not_active_session(
    optimizer_module,
):
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()
    kwargs["current_soc"] = 0.20

    def _hold(initially_charging):
        return optimizer._solve_self_consumption_hold(
            len(kwargs["import_prices"]),
            kwargs["import_prices"],
            kwargs["export_prices"],
            kwargs["solar_forecast"],
            kwargs["load_forecast"],
            kwargs["current_soc"],
            "cost",
            schedule_timestamps=kwargs["schedule_timestamps"],
            ev_plan=_ev_plan(
                optimizer_module,
                min_start_soc=(0.30,) * 8,
                initially_charging=initially_charging,
            ),
        )

    blocked = _hold(False)
    continuing = _hold(True)

    assert sum(action.ev_charge_w for action in blocked.schedule.actions) < 1.0
    assert sum(action.ev_charge_w for action in continuing.schedule.actions) / 1000.0 == pytest.approx(
        14.0, abs=0.05
    )


def test_the_infeasible_hold_is_unchanged_without_a_car(optimizer_module):
    """No EV plan must leave the fallback's dispatch exactly as it was."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    hold = optimizer._solve_self_consumption_hold(
        len(kwargs["import_prices"]),
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
    )

    assert all(
        (action.ev_charge_w or 0.0) == 0.0 for action in hold.schedule.actions
    )


def _staged_plans(module, n):
    """Two cars: one leaving early, one with no deadline at all.

    Modeled on a real two-Tesla site — a car due at 06:00 and a second car
    with no departure time, on a tariff whose free window opens at 10:00.
    """
    from power_sync.optimization.ev_load_plan import combine_ev_charge_plans

    leaves_early = module.EVChargePlan(
        vehicle_id="leaves_at_slot_10",
        max_power_kw=tuple(7.36 if i <= 10 else 0.0 for i in range(n)),
        energy_needed_kwh=32.9,
        charge_efficiency=0.9,
    )
    stays_all_day = module.EVChargePlan(
        vehicle_id="no_deadline",
        max_power_kw=(7.36,) * n,
        energy_needed_kwh=7.6,
        charge_efficiency=0.9,
    )
    return combine_ev_charge_plans([leaves_early, stays_all_day], n)


def _staged_kwargs(n=24):
    """Overnight at 31c to slot 10, a free window at slots 15-18, 51c otherwise."""
    start = datetime(2026, 8, 20, 19, 0, tzinfo=timezone.utc)
    prices = [
        0.31 if i <= 10 else (0.0 if 15 <= i <= 18 else 0.51)
        for i in range(n)
    ]
    return {
        "import_prices": prices,
        "export_prices": [0.05] * n,
        "solar_forecast": [0.0] * n,
        "load_forecast": [0.5] * n,
        "current_soc": 0.50,
        "schedule_timestamps": [start + timedelta(hours=i) for i in range(n)],
        "allow_grid_charge": True,
    }


def _staged_optimizer(module, n):
    return module.BatteryOptimizer(
        capacity_wh=40_000,
        max_charge_w=14_700,
        max_discharge_w=10_000,
        max_grid_import_w=16_100,
        backup_reserve=0.05,
        interval_minutes=60,
        horizon_hours=n,
    )


def test_combining_vehicles_keeps_each_ones_deadline(optimizer_module):
    """Summing two cars into one energy figure must not erase the earlier one.

    The aggregate is one block against one import limit, but the earlier car's
    deadline is a real constraint on *when* part of that block has to land.
    Without staging, the solver satisfied the whole 40.5 kWh total by parking
    most of it in the free window — which the 06:00 car cannot reach — and the
    plan showed it charging in a window it would already have left.
    """
    n = 24
    optimizer = _staged_optimizer(optimizer_module, n)

    result = optimizer.optimize(
        **_staged_kwargs(n),
        ev_plan=_staged_plans(optimizer_module, n),
    )

    assert result.feasible
    ev_kw = [action.ev_charge_w / 1000.0 for action in result.schedule.actions]
    # Grid-side kWh, so compare against the early car's need grossed up for
    # charge efficiency: 32.9 / 0.9.
    before_deadline_kwh = sum(ev_kw[:11])
    assert before_deadline_kwh >= 32.9 / 0.9 - 0.05

    # The car with no deadline should still take the free window rather than
    # buying its energy at 31c overnight alongside the other one.
    free_window_kwh = sum(ev_kw[15:19])
    assert free_window_kwh >= 7.6 / 0.9 - 0.05


def test_a_single_vehicle_still_gets_exactly_one_stage(optimizer_module):
    """One car must produce the pre-staging model unchanged."""
    plan = _ev_plan(optimizer_module)

    assert plan.staged_requirements == ((7, 14.0),)


def test_combined_stages_are_cumulative(optimizer_module):
    """Each stage carries everything owed by then, not just that car's share."""
    combined = _staged_plans(optimizer_module, 24)

    assert combined.staged_requirements == ((10, 32.9), (23, 40.5))


def _conservation_errors(result, kwargs, n):
    """Per-slot power-balance error of the published plan, in kW.

    grid_import - grid_export must equal (house load + EV draw) - solar
    + battery_charge - battery_discharge. The LP enforces exactly this
    balance, so any residual is introduced by post-solve rewriting.
    """
    errors = []
    actions = result.schedule.actions
    grid_import = [w / 1000.0 for w in (result.grid_import_w or [0] * n)]
    grid_export = [w / 1000.0 for w in (result.grid_export_w or [0] * n)]
    for t in range(n):
        action = actions[t]
        lhs = grid_import[t] - grid_export[t]
        rhs = (
            kwargs["load_forecast"][t]
            + action.ev_charge_w / 1000.0
            - kwargs["solar_forecast"][t]
            + action.battery_charge_w / 1000.0
            - action.battery_discharge_w / 1000.0
        )
        errors.append(lhs - rhs)
    return errors


def test_published_flows_conserve_energy_with_the_car(optimizer_module):
    """The reconciled plan must balance with the EV it says it planned.

    Post-solve passes recomputed grid flows, SOC and costs from
    (solar, load) alone while the car's draw sat on the very actions they
    were rewriting — so the published plan described a house with no car:
    grid import missing the EV, and a battery serving the car clipped back
    to house-only discharge with a flat SOC.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer.optimize(**kwargs, ev_plan=_ev_plan(optimizer_module))
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    ev_kwh = sum(
        a.ev_charge_w / 1000.0 for a in reconciled.schedule.actions
    )
    assert ev_kwh > 1.0, "no EV draw survived reconciliation"
    errors = _conservation_errors(reconciled, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"power balance broken by {worst:.2f} kW: {errors}"


def test_battery_serving_the_car_keeps_its_discharge_and_soc(optimizer_module):
    """A battery discharging into the car must not be clipped to house load.

    Expensive grid all horizon and a nearly full battery: the LP serves the
    car from the pack. In self-consumption the inverter physically does
    exactly that — the car is home load. Reconciliation capped natural
    discharge at (house - solar), erasing the car's share and restamping a
    flat SOC over a battery that will really be draining hard.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs(cheap_slots=())          # every slot expensive
    plan = _ev_plan(optimizer_module, energy_needed_kwh=10.0)

    result = optimizer.optimize(**kwargs, ev_plan=plan)
    # Re-solve context: battery starts high so discharge is the cheap source.
    kwargs["current_soc"] = 0.90
    result = optimizer.optimize(**kwargs, ev_plan=plan)
    reconciled = optimizer.reconcile_result_with_schedule(
        result,
        result.schedule,
        import_prices=kwargs["import_prices"],
        export_prices=kwargs["export_prices"],
        solar=kwargs["solar_forecast"],
        load=kwargs["load_forecast"],
        initial_soc=kwargs["current_soc"],
    )

    actions = reconciled.schedule.actions
    ev_kwh = sum(a.ev_charge_w / 1000.0 for a in actions)
    assert ev_kwh > 1.0
    supplied_kwh = sum(
        a.battery_discharge_w / 1000.0 for a in actions
    ) + sum((w or 0.0) / 1000.0 for w in (reconciled.grid_import_w or []))
    house_kwh = sum(kwargs["load_forecast"])
    # Whoever supplies it, the car's energy has to come from somewhere.
    assert supplied_kwh >= house_kwh + ev_kwh - 0.1
    # And the SOC trajectory must reflect the drain, not a house-only hold.
    socs = [a.soc for a in actions if a.soc is not None]
    discharged_kwh = sum(a.battery_discharge_w / 1000.0 for a in actions)
    if discharged_kwh > 1.0:
        expected_drop = discharged_kwh / 0.95 / 40.0
        assert socs[0] - socs[-1] >= expected_drop * 0.8


def _fallback_conservation(result, kwargs, n):
    """Conservation check for fallback paths, from the result's own flows."""
    errors = []
    actions = result.schedule.actions
    for t in range(n):
        action = actions[t]
        lhs = (result.grid_import_w[t] - result.grid_export_w[t]) / 1000.0
        rhs = (
            kwargs["load_forecast"][t]
            + action.ev_charge_w / 1000.0
            - kwargs["solar_forecast"][t]
            + action.battery_charge_w / 1000.0
            - action.battery_discharge_w / 1000.0
        )
        errors.append(lhs - rhs)
    return errors


def test_the_greedy_fallback_balances_and_does_not_double_count(
    optimizer_module,
):
    """Greedy folds the car into its placement load AND stamps ev_charge_w.

    Once downstream physics re-adds the stamped draw, greedy must hand those
    passes house-only load — otherwise the car is counted twice and the
    fallback's grid flows inflate by the whole EV draw.
    """
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    result = optimizer._solve_greedy(
        8,
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        allow_grid_charge=True,
        ev_plan=_ev_plan(optimizer_module),
    )

    assert sum(a.ev_charge_w for a in result.schedule.actions) > 0
    errors = _fallback_conservation(result, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"greedy balance broken by {worst:.2f} kW: {errors}"


def test_the_hold_fallback_balances_with_the_car(optimizer_module):
    """Same invariant for the infeasible-solve hold."""
    optimizer = _optimizer(optimizer_module)
    kwargs = _kwargs()

    hold = optimizer._solve_self_consumption_hold(
        8,
        kwargs["import_prices"],
        kwargs["export_prices"],
        kwargs["solar_forecast"],
        kwargs["load_forecast"],
        kwargs["current_soc"],
        "cost",
        schedule_timestamps=kwargs["schedule_timestamps"],
        ev_plan=_ev_plan(optimizer_module),
    )

    assert sum(a.ev_charge_w for a in hold.schedule.actions) > 0
    errors = _fallback_conservation(hold, kwargs, 8)
    worst = max(abs(e) for e in errors)
    assert worst < 0.05, f"hold balance broken by {worst:.2f} kW: {errors}"


def test_per_vehicle_plans_cannot_stack_one_cars_slot_to_double_rate(
    optimizer_module,
):
    """The dashboard showed 14.7 kW EV charging — two chargers' capability
    stacked into slots where only one car would really draw.

    An aggregate block summed both cars' 7.36 kW envelopes, so the solver
    could place 14.72 kW overnight: TESSY charging toward its deadline plus
    W3's energy pushed through a second charger the runtime would never
    start (its own plan holds it for the free window). Per-vehicle variables
    cap each car at its own charger and pin each car's energy to its own
    series.
    """
    n = 24
    optimizer = _staged_optimizer(optimizer_module, n)
    kwargs = _staged_kwargs(n)

    tessy = optimizer_module.EVChargePlan(
        vehicle_id="TESSY",
        max_power_kw=tuple(7.36 if i <= 10 else 0.0 for i in range(n)),
        energy_needed_kwh=32.9,
        charge_efficiency=0.9,
    )
    w3 = optimizer_module.EVChargePlan(
        vehicle_id="W3RT1E",
        max_power_kw=(7.36,) * n,
        energy_needed_kwh=7.6,
        charge_efficiency=0.9,
    )

    result = optimizer.optimize(**kwargs, ev_plan=[tessy, w3])
    assert result.feasible

    by_vehicle = result.ev_charge_by_vehicle_w
    assert set(by_vehicle) == {"TESSY", "W3RT1E"}

    # Each car is capped at its own charger, every slot.
    for vehicle_id, series in by_vehicle.items():
        assert max(series) <= 7.36 * 1000 + 1, f"{vehicle_id} over its charger"

    # TESSY's own charger delivers TESSY's own energy before its deadline.
    tessy_kwh = sum(by_vehicle["TESSY"][:11]) / 1000.0 * 0.9
    assert tessy_kwh == pytest.approx(32.9, abs=0.1)
    assert max(by_vehicle["TESSY"][11:], default=0.0) == 0.0

    # W3 takes the free window instead of riding TESSY's overnight slots at
    # 31c — so overnight never exceeds one charger. This is the 14 kW fix.
    total = [
        (by_vehicle["TESSY"][i] + by_vehicle["W3RT1E"][i]) / 1000.0
        for i in range(n)
    ]
    assert max(total[:11]) <= 7.36 + 0.01, f"overnight stacked: {total[:11]}"
    w3_free_kwh = sum(by_vehicle["W3RT1E"][15:19]) / 1000.0 * 0.9
    assert w3_free_kwh == pytest.approx(7.6, abs=0.1)

    # The stamped total still matches the per-vehicle sum.
    stamped = [a.ev_charge_w for a in result.schedule.actions]
    for i in range(n):
        assert stamped[i] == pytest.approx(
            by_vehicle["TESSY"][i] + by_vehicle["W3RT1E"][i], abs=1.0
        )


def test_schedule_api_serializes_ev_load_before_flow_derivations(
    optimizer_module,
):
    schedule = optimizer_module.OptimizationSchedule(
        actions=[
            optimizer_module.ScheduleAction(
                timestamp=datetime(2026, 8, 21, 1, 30, tzinfo=timezone.utc),
                action="self_consumption",
                power_w=375.0,
                battery_discharge_w=375.0,
                ev_charge_w=7360.0,
            )
        ],
        predicted_cost=0.0,
        predicted_savings=0.0,
    )

    assert schedule.to_api_response()["ev_charging_w"] == [7360.0]


@pytest.mark.parametrize('later_cheap,preserve', [(False, False), (True, False), (False, True)])
def test_historical_commute_reaches_real_handoff_and_economic_solver(
    optimizer_module, build_ev_charge_plan, later_cheap, preserve,
):
    import importlib.util
    path = COMPONENT_ROOT / 'optimization/ev_history.py'
    spec = importlib.util.spec_from_file_location('commute_history_probe', path)
    history = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = history
    spec.loader.exec_module(history)
    now = _NOW.replace(hour=10, minute=0)
    observations = []
    for week in (1, 2, 3):
        day = now - timedelta(weeks=week)
        observations.extend([
            history.EVHistoryPoint(day.replace(hour=8), 75, False),
            history.EVHistoryPoint(day.replace(hour=16), 60, True),
        ])
    forecast = history.forecast_arrival(observations, now=now, current_soc=75, home=False)
    assert forecast.soc == 60
    method, holder, warnings = build_ev_charge_plan
    executor = _ev_executor(now.replace(hour=23, minute=59).isoformat())
    holder['executor'] = executor
    executor._state['veh-1'].last_decision = 'away'
    executor._settings['veh-1'].preserve_home_battery = preserve
    start = forecast.arrival
    deadline = now.replace(hour=23, minute=59)
    ac_kwh = (80 - forecast.soc) / 100 * 45 / .9
    projected = types.SimpleNamespace(
        target_time=deadline.isoformat(), energy_needed_kwh=ac_kwh,
        windows=[types.SimpleNamespace(start_time=start.isoformat(), end_time=deadline.isoformat(),
            source='grid_offpeak', estimated_power_kw=7.2, price_cents_kwh=45)],
    )
    coordinator = types.SimpleNamespace(config_entry=_ENTRY, _ev_integration_enabled=True,
        _use_historical_ev_data=True, _historical_ev_plans={'veh-1': projected})
    times = [now + timedelta(minutes=30*i) for i in range(28)]
    plans = method(coordinator, times)
    assert warnings == []
    assert len(plans) == 1 and plans[0].forecast_only
    assert plans[0].energy_needed_kwh == pytest.approx(10)
    assert plans[0].max_power_kw[:12] == (0,) * 12
    assert executor._state['veh-1'].current_plan.energy_needed_kwh == 13.75
    optimizer = optimizer_module.BatteryOptimizer(capacity_wh=15000,
        max_charge_w=5000, max_discharge_w=5000, max_grid_import_w=12000,
        backup_reserve=.05, interval_minutes=30, horizon_hours=14)
    prices = [.08 if stamp.hour < 14 else .05 if later_cheap and stamp.hour >= 22 else .45
              for stamp in times]
    result = optimizer.optimize(import_prices=prices, export_prices=[0]*28,
        solar_forecast=[0]*28, load_forecast=[0]*28, current_soc=.05,
        schedule_timestamps=times, ev_plan=plans)
    assert result.feasible
    ev = result.ev_charge_by_vehicle_w['veh-1']
    assert sum(ev[:12]) == pytest.approx(0, abs=.001)
    assert sum(ev) * .5 / 1000 == pytest.approx(10, abs=.01)
    early_charge = sum(a.battery_charge_w for a in result.schedule.actions[:8]) * .5 / 1000
    if not later_cheap and not preserve:
        assert early_charge > 9
    elif later_cheap:
        assert early_charge < .01
    else:
        # Terminal inventory valuation may still buy energy for later house
        # use; Preserve Home Battery must prevent its use by the EV.
        assert sum(result.ev_source_by_vehicle_w["veh-1"]["battery"]) < .01
    # A return retires the estimate. Rebuilding from the unchanged live state
    # must immediately recover the actual demand and executable provenance.
    coordinator._historical_ev_plans = {}
    live = method(coordinator, times)
    assert not live[0].forecast_only
    assert live[0].energy_needed_kwh == 13.75


def _native_ac_output_optimizer(module, *, grid_export_w=None):
    return module.BatteryOptimizer(
        capacity_wh=20_000,
        max_charge_w=4_000,
        max_discharge_w=12_000,
        max_grid_import_w=16_000,
        max_grid_export_w=grid_export_w,
        backup_reserve=0.0,
        interval_minutes=60,
        horizon_hours=1,
        allow_greedy_fallback=False,
    )


def _native_ac_output_w(result, house_load_kw, slot=0):
    return (
        house_load_kw[slot] * 1000
        + result.schedule.actions[slot].ev_charge_w
        + result.grid_export_w[slot]
        - result.grid_import_w[slot]
    )


def _native_ac_pv_inputs(*, limit_w=None, grid_export_w=None):
    return dict(
        import_prices=[.30], export_prices=[.10], solar_forecast=[14.0],
        load_forecast=[2.0], current_soc=.20, allow_grid_charge=False,
        manual_control={
            "mode_slots": ["charge"], "required_charge_kw": [4.0],
            "required_discharge_kw": [0.0],
        },
        native_ac_output_limit_w=limit_w,
    )


@pytest.mark.parametrize("with_ev", [False, True])
@pytest.mark.parametrize("disable_idle", [False, True])
@pytest.mark.parametrize("pv", [0., .17])
def test_premium_export_is_net_of_site_load_on_every_pass(
    optimizer_module, monkeypatch, with_ev, disable_idle, pv,
):
    mod = optimizer_module
    optimizer = _native_ac_output_optimizer(mod, grid_export_w=10000)
    plan = mod.EVChargePlan(
        vehicle_id="ac_ev", max_power_kw=(2.,), energy_needed_kwh=2.,
        charge_efficiency=1., allow_grid=(True,), allow_solar=(True,), allow_battery=(True,),
    ) if with_ev else None
    flows = []
    original = optimizer._build_schedule

    def observe(n, grid_import, grid_export, *args, **kwargs):
        flows.append((grid_import[0], grid_export[0]))
        return original(n, grid_import, grid_export, *args, **kwargs)

    monkeypatch.setattr(optimizer, "_build_schedule", observe)
    result = optimizer.optimize(
        import_prices=[.34], export_prices=[.47], solar_forecast=[pv],
        load_forecast=[3.3], current_soc=1., allow_battery_export=True,
        disable_idle=disable_idle, acquisition_cost_known_zero=True,
        native_ac_output_limit_w=10000, ev_plan=plan,
    )
    assert result.feasible and flows
    assert all(min(buy, sell) < 1e-6 for buy, sell in flows), flows
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(2000 if with_ev else 0, abs=1)
    assert result.grid_export_w[0] == pytest.approx(4700 if with_ev else 6700, abs=1)


@pytest.mark.parametrize("export_kw", [10., 7.])
def test_native_ac_limit_in_expanded_five_minute_slots(optimizer_module, export_kw):
    # Equal net surplus means a coarse period can hide the PV peak.
    o = optimizer_module.BatteryOptimizer(
        capacity_wh=20000, max_charge_w=4000, max_discharge_w=12000,
        max_grid_export_w=export_kw * 1000, backup_reserve=0, interval_minutes=5,
        horizon_hours=7, allow_greedy_fallback=False,
    )
    pv = [0.] * 72 + [10.25, 9.75] * 6
    home = [0.] * 72 + ([2.25, 1.75] if export_kw == 10. else [2., 2.]) * 6
    r = o.optimize(import_prices=[.30]*84, export_prices=[.10]*84,
                   solar_forecast=pv, load_forecast=home, current_soc=1.,
                   allow_battery_export=False, native_ac_output_limit_w=10000)
    assert r.feasible and not r.degraded
    for _ in range(2):
        r = o.reconcile_result_with_schedule(
            r, r.schedule, solar=pv, load=home, initial_soc=1.,
            import_prices=[.30]*84, export_prices=[.10]*84,
        )
        assert max(_native_ac_output_w(r, home, j) for j in range(72, 84)) <= 10000.1
    for j in range(72, 84):
        assert _native_ac_output_w(r, home, j) <= 10000.1
        usable = min(pv[j], 10., home[j] + export_kw)
        assert r.solar_curtailment_w[j] == pytest.approx((pv[j] - usable)*1000, abs=.1)
        assert r.grid_export_w[j] == pytest.approx((usable - home[j])*1000, abs=.1)


def test_native_ac_settlement_cannot_round_up_headroom(optimizer_module):
    opt = _native_ac_output_optimizer(optimizer_module)
    from dataclasses import replace
    pv, home = [1.00004], [2.]
    r = opt.optimize(import_prices=[.30], export_prices=[.10], solar_forecast=pv,
                     load_forecast=home, current_soc=1., native_ac_output_limit_w=10000,
                     allow_battery_export=False)
    assert _native_ac_output_w(r, home) <= 10000.000001
    overlay = replace(r.schedule, actions=[replace(
        r.schedule.actions[0], action="export", power_w=9000., battery_discharge_w=10000.,
    )])
    r = opt.reconcile_result_with_schedule(
        r, overlay, solar=pv, load=home, initial_soc=1.,
        import_prices=[.30], export_prices=[.10],
    )
    assert _native_ac_output_w(r, home) <= 10000.000001


def test_native_ac_limit_during_natural_draw(optimizer_module):
    o = _native_ac_output_optimizer(optimizer_module)
    r = o.optimize(import_prices=[.30], export_prices=[.10], solar_forecast=[0.],
                   load_forecast=[12.], current_soc=1., native_ac_output_limit_w=10000,
                   disable_idle=True)
    assert r.feasible and not r.degraded
    assert r.grid_import_w[0] == pytest.approx(2000, abs=.1)
    assert r.schedule.actions[0].battery_discharge_w == pytest.approx(10000, abs=.1)


def test_native_ac_output_ceiling_keeps_dc_battery_charge_out_of_ac_limit(optimizer_module):
    """14 kW PV = 4 kW native DC battery + 2 kW house + 8 kW PCC at 10 kW AC."""
    result = _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=10_000)
    )

    assert result.feasible
    assert result.schedule.actions[0].battery_charge_w == pytest.approx(4_000, abs=1)
    assert result.grid_export_w[0] == pytest.approx(8_000, abs=1)
    assert _native_ac_output_w(result, [2.0]) <= 10_000.1


def test_native_ac_output_ceiling_adds_only_one_linear_row_per_slot(
    optimizer_module, monkeypatch,
):
    observed = []
    original = optimizer_module._solve_lp_highs

    def observe(c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit,
                integer_indices=None, **kwargs):
        observed.append((len(c), A_ub.shape[0], len(integer_indices or ())))
        return original(
            c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit,
            integer_indices=integer_indices, **kwargs,
        )

    monkeypatch.setattr(optimizer_module, "_solve_lp_highs", observe)
    _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=None)
    )
    _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=10_000)
    )

    assert len(observed) == 2
    assert observed[1][0] == observed[0][0]
    assert observed[1][1] == observed[0][1] + 1
    assert observed[1][2] == observed[0][2]


def test_native_ac_output_ceiling_counts_house_and_ac_ev_together(optimizer_module):
    plan = optimizer_module.EVChargePlan(
        vehicle_id="ac_ev", max_power_kw=(4.0,), energy_needed_kwh=4.0,
        charge_efficiency=1.0, allow_grid=(True,), allow_solar=(True,),
        allow_battery=(True,),
    )
    result = _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=10_000), ev_plan=plan
    )

    assert result.feasible
    assert result.schedule.actions[0].ev_charge_w == pytest.approx(4_000, abs=1)
    assert result.grid_export_w[0] == pytest.approx(4_000, abs=1)
    assert _native_ac_output_w(result, [2.0]) <= 10_000.1


@pytest.mark.parametrize('house_kw,expected_ev_kw', [(3.82, 6.18), (9.0, 0.0)])
def test_priority_solar_does_not_divert_house_to_grid_at_native_ac_limit(
    optimizer_module, house_kw, expected_ev_kw,
):
    plan = optimizer_module.EVChargePlan(
        vehicle_id='ev', max_power_kw=(0.,) * 8, energy_needed_kwh=0.,
        optional_capacity_kwh=12., opportunity_power_kw=7.68,
        opportunity_min_power_kw=1.44, solar_priority_now=True,
        allow_solar=(True,) * 8, allow_grid=(False,) * 8, allow_battery=(False,) * 8,
    )
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=100_000, max_charge_w=20_000, max_discharge_w=10_000,
        max_grid_import_w=20_000, backup_reserve=.05, interval_minutes=5, horizon_hours=8,
    )
    result = optimizer.optimize(
        import_prices=[.103] + [.28] * 7, export_prices=[0.] * 8,
        solar_forecast=[13.67] + [0.] * 7, load_forecast=[house_kw] + [4.] * 7,
        current_soc=.83, native_ac_output_limit_w=10_000,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=plan,
    )
    assert result.feasible and not result.degraded
    first = result.schedule.actions[0]
    assert first.ev_charge_w == pytest.approx(expected_ev_kw * 1000, abs=1)
    assert result.grid_import_w[0] == pytest.approx(0., abs=1)
    assert first.battery_charge_w > 3_000


def test_native_ac_output_ceiling_caps_battery_only_night_export(optimizer_module):
    result = _native_ac_output_optimizer(optimizer_module).optimize(
        import_prices=[.30], export_prices=[.50], solar_forecast=[0.0],
        load_forecast=[0.0], current_soc=1.0, allow_battery_export=True,
        acquisition_cost_kwh=0.0, acquisition_cost_known_zero=True,
        manual_control={
            "mode_slots": ["export"], "required_charge_kw": [0.0],
            "required_discharge_kw": [8.0],
        },
        native_ac_output_limit_w=8_000,
    )

    assert result.feasible
    assert result.grid_export_w[0] == pytest.approx(8_000, abs=1)
    assert _native_ac_output_w(result, [0.0]) <= 8_000.1


def test_native_ac_output_ceiling_keeps_lower_pcc_export_cap_independent(optimizer_module):
    result = _native_ac_output_optimizer(optimizer_module, grid_export_w=5_000).optimize(
        **_native_ac_pv_inputs(limit_w=10_000)
    )

    assert result.feasible
    assert result.grid_export_w[0] <= 5_000.1
    assert _native_ac_output_w(result, [2.0]) <= 10_000.1


@pytest.mark.parametrize("disabled_limit", [None, 0.0, -1.0])
def test_native_ac_output_ceiling_disabled_or_unsupported_input_changes_nothing(
    optimizer_module, disabled_limit,
):
    baseline = _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=None)
    )
    result = _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=disabled_limit)
    )

    assert result.feasible
    assert result.grid_import_w == pytest.approx(baseline.grid_import_w)
    assert result.grid_export_w == pytest.approx(baseline.grid_export_w)
    assert [a.battery_charge_w for a in result.schedule.actions] == pytest.approx(
        [a.battery_charge_w for a in baseline.schedule.actions]
    )


def test_native_ac_output_ceiling_refuses_unmodeled_greedy_fallback(optimizer_module, monkeypatch):
    monkeypatch.setattr(optimizer_module, "HIGHS_AVAILABLE", False)
    result = _native_ac_output_optimizer(optimizer_module).optimize(
        **_native_ac_pv_inputs(limit_w=10_000)
    )

    assert not result.feasible
    assert result.degraded
    assert result.schedule.actions == []
    assert result.lp_stats["fallback_reason"] == "native_ac_output_limit_requires_highs"


@pytest.mark.parametrize('soc,cutoff,expected', [(.25, .40, 'self_consumption'),
                                                 (.40, .40, 'self_consumption'),
                                                 (.41, .40, 'idle'), (.25, None, 'idle')])
def test_evac_cutoff_only_blocks_ev_hold_not_home_consumption(optimizer_module, soc, cutoff, expected):
    optimizer = _optimizer(optimizer_module)
    optimizer.backup_reserve = .57
    optimizer.hardware_reserve = .05
    optimizer.hardware_reserve_known = True
    candidates = {}
    schedule = optimizer._build_schedule(
        n=3, grid_import=[2.38, 0., 0.], grid_export=[0., 0., 1.],
        battery_charge=[0., 2., 0.], battery_discharge=[0., 0., 1.],
        solar=[0., 2., 0.], load=[1., 0., 0.], soc_0=soc, import_prices=[.33] * 3,
        export_prices=[.04, .04, .70], ev_charge_kw=[1.38, 0., 0.],
        boost_slot_grid_kw=[1.38, 0., 0.], grid_ev_hold_slots=[True, False, False],
        ev_hold_cutoffs={0: cutoff}, ev_hold_candidates=candidates,
    )
    first = schedule.actions[0]
    assert first.action == expected
    assert first.battery_discharge_w == (1000 if expected == 'self_consumption' else 0)
    assert first.ev_charge_w == 1380
    assert candidates == ({} if cutoff is None else {first.timestamp.timestamp(): cutoff})


@pytest.mark.parametrize('reason', ['refill', 'scarcity', 'manual', 'preserve'])
def test_evac_cutoff_retains_independent_holds(optimizer_module, reason):
    o = _optimizer(optimizer_module)
    candidates = {}
    actions = o._build_schedule(
        n=3, grid_import=[2.38, 0., 3.], grid_export=[0., 2. if reason == 'refill' else 0., 0.],
        battery_charge=[0., 0., 3.], battery_discharge=[0., 2., 0.],
        solar=[0.] * 3, load=[1., 0. if reason == 'refill' else 2., 0.], soc_0=.25,
        import_prices=[.20, .60, .20],
        export_prices=[0. if reason == 'refill' else .1, .6, .1], ev_charge_kw=[1.38, 0., 0.],
        boost_slot_grid_kw=[1.38, 0., 0.], grid_ev_hold_slots=[True, False, False],
        manual_control_slots=['idle' if reason == 'manual' else None, None, None],
        preserve_ev_slots=[reason == 'preserve', False, False],
        ev_hold_cutoffs={0:.4}, ev_hold_candidates=candidates,
    ).actions
    assert actions[0].action == ('no_discharge' if reason == 'preserve' else 'idle')
    assert not candidates
