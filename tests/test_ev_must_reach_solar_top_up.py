"""Must-reach residual grid power through the draft and adopted site allocation."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_load_profile_bucketing import _extract_coordinator_method, _ha_dt, ev_planner
from test_shared_loadpoint_action_guard import _Entry, _Hass, actions
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('backend', ['generic', 'evac'])
@pytest.mark.parametrize('scenario', ['shortfall', 'enough', 'demand', 'live_demand', 'no_grid', 'limited_headroom'])
def test_deadline_solar_grid_residual_uses_one_adopted_allocation(monkeypatch, backend, scenario):
    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    profile = 'shared_ev_profile_a'
    now = datetime(2026, 12, 27, 4, tzinfo=timezone.utc)
    clock = now
    monkeypatch.setattr(_ha_dt, 'now', lambda: clock)
    monkeypatch.setattr(_ha_dt, 'utcnow', lambda: clock)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(_ha_dt, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(ev_planner, '_ha_local_now_naive', lambda: clock.replace(tzinfo=None))
    stamps = [now + timedelta(hours=i) for i in range(5)]
    hass, entry = _Hass(profile_a_soc='50'), _Entry()
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    hass.states.async_all = lambda *_: []
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    hass.states.get('switch.shared_ev').state = 'off'
    controller = FakeEvac()
    if backend == 'evac':
        entry.options = {**entry.options, 'generic_charger_enabled': False, 'sigenergy_charger_enabled': True,
                         'sigenergy_charger_type': 'evac', 'sigenergy_charger_host': 'charger.invalid'}
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    data = hass.data['power_sync'][entry.entry_id]
    data['amber_coordinator'] = SimpleNamespace(data={'current': [{'channelType': 'general', 'perKwh': 31}]})
    if scenario == 'demand':
        data['demand_charge_coordinator'] = SimpleNamespace(enabled=True, _is_in_peak_period=lambda at: at.hour == 5)
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, '_get_grid_capacity_kw', lambda: 7.36)
    needed = 19.32 if scenario == 'enough' else 29.44
    surplus = [ev_planner.SurplusForecast(at.isoformat(), 2.8, .5, solar, .8)
               for at, solar in zip(stamps, (0., 2.3, 2.3, 0., 0.))]
    draft = asyncio.run(planner._plan_time_critical(
        profile, 50, 80, stamps[4], needed, 7.36, surplus,
        [ev_planner.PriceForecast(at.isoformat(), 31., 0., 'peak') for at in stamps],
        minimum_charging_power_kw=1.38, charging_power_step_kw=.23,
    ))
    draft.priority = 'time_critical'
    draft.charger_power_kw = 7.36
    draft.max_grid_price_cents = 10.
    data['optimization_coordinator'] = SimpleNamespace(_enabled=False)
    clock = stamps[1]
    args = dict(vehicle_id=profile, plan=draft, current_surplus_kw=2.3, current_price_cents=31.,
                battery_soc=100., current_export_price_cents=0.)
    paid_here = scenario in {'shortfall', 'live_demand', 'no_grid', 'limited_headroom'}
    assert asyncio.run(planner.should_charge_now(
        **args, is_time_critical=True, priority=ev_planner.ChargingPriority.TIME_CRITICAL,
    ))[2] == ('grid_peak' if paid_here else 'solar_surplus')
    assert asyncio.run(planner.should_charge_now(
        **args, is_time_critical=True, priority=ev_planner.ChargingPriority.TIME_CRITICAL, no_grid=True,
    ))[2] == 'solar_surplus'
    assert asyncio.run(planner.should_charge_now(**args))[2] == 'solar_surplus'
    assert draft.estimated_solar_kwh == pytest.approx(4.60)
    assert draft.estimated_grid_kwh == pytest.approx({'enough': 14.72, 'demand': 19.78}.get(scenario, 24.84))

    # Solve the same draft, not a hand-built grid allocation. No physical I/O.
    clock = now
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 80
    settings.priority = ev_planner.ChargingPriority.COST_OPTIMIZED
    settings.departure_priorities[stamps[-1].weekday()] = 'time_critical'
    settings.max_grid_price_cents = 10.
    if scenario == 'no_grid':
        settings.limit_grid_import = True
    settings.min_charge_amps, settings.max_charge_amps = 6, 32
    settings.voltage, settings.phases = 230, 1
    state = executor.get_state(profile)
    state.current_plan, state.last_plan_update = draft, now.replace(tzinfo=None)
    prices = [.31] * len(stamps)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=60, max_grid_import_w=8000),
        _last_display_import_prices=prices, _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    data['optimization_coordinator'] = coordinator
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, stamps, retail_import_prices=prices, priced_slots=[True] * len(stamps),
    )
    permit_residual = paid_here and scenario != 'no_grid'
    assert intent.allow_grid[1] == permit_residual
    assert intent.max_power_kw[1] == pytest.approx(7.36 if permit_residual else 2.30)
    if scenario == 'no_grid':
        assert not intent.allow_grid[2]
        return
    solver = BatteryOptimizer(interval_minutes=60, horizon_hours=5, max_discharge_w=0, max_grid_import_w=8000)
    result = solver.optimize(import_prices=prices, export_prices=[0.] * 5,
        solar_forecast=[0., 2.8, 2.8, 0., 0.], load_forecast=[.5] * 5, current_soc=1.,
        allow_battery_export=False, allow_grid_charge=False, ev_plan=intent, schedule_timestamps=stamps)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    sources = result.ev_source_by_vehicle_w[profile]
    assert sources['grid'][1] == pytest.approx(5060. if paid_here else 0., abs=1.)
    assert sources['solar'][1] == pytest.approx(2300., abs=1.)
    assert sum(sum(v) for v in sources.values()) / 1000 == pytest.approx(
        {'enough': 19.32, 'demand': 24.38}.get(scenario, 29.44), abs=.01,
    )
    result.schedule.last_updated = now
    coordinator._current_schedule = result.schedule
    coordinator._get_current_action = lambda: result.schedule.actions[1]
    coordinator._pending_ev_charge_plan = (intent,)
    _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result, inputs_at=now)
    assert executor.get_execution_plan(profile, state) is not draft

    if paid_here:
        clock = stamps[1]
        state.last_plan_update = clock.replace(tzinfo=None)
        if scenario == 'live_demand':
            data['demand_charge_coordinator'] = SimpleNamespace(enabled=True, _is_in_peak_period=lambda _: True)
        live = dict(load_power=500, grid_power=0, solar_power=2800, battery_power=0, battery_soc=100)
        if scenario == 'limited_headroom':
            live.update(load_power=9000, grid_power=6200)
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=live))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        executor._get_vehicle_soc = AsyncMock(return_value=50)
        executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
        async def dispatch():
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            await executor._evaluate_vehicle(profile, settings, live, 31.)
        try:
            asyncio.run(dispatch())
        finally:
            actions._dynamic_ev_state.clear()
        if backend == 'evac':
            sent = [c.args[0] for c in controller.set_charging_amps.await_args_list]
        else:
            sent = [c.args[2]['value'] for c in hass.services.async_call.await_args_list
                    if c.args[:2] == ('number', 'set_value')]
        assert sent == {'live_demand': [], 'limited_headroom': [7]}.get(scenario, [32]), state.last_decision_reason
