"""Must-reach residual grid power through the draft and adopted site allocation."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_load_profile_bucketing import _extract_coordinator_method, _ha_dt, ev_planner
from test_shared_loadpoint_action_guard import _Entry, _Hass, actions
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('backend', ['generic', 'evac'])
@pytest.mark.parametrize('scenario', [
    'shortfall', 'enough', 'demand', 'live_demand', 'no_grid', 'limited_headroom', 'adopted_zero',
    'standalone', 'standalone_no_grid_at_write', 'standalone_strategy_at_write',
    'standalone_demand_at_write', 'standalone_owner_at_write', 'standalone_selector_at_write',
    'adopted_no_grid_at_write', 'adopted_strategy_at_write', 'adopted_demand_at_write',
    'adopted_slot_at_write', 'adopted_replaced_at_write', 'adopted_rolled_slot_at_write',
    'adopted_selector_at_write', 'adopted_owner_at_write',
    'adopted_no_grid_at_start',
    'unshared', 'unshared_owner_at_write', 'unshared_no_grid_at_write',
    'adopted_zero_unshared', 'adopted_current_unshared',
    'adopted_manual_hold', 'adopted_manual_hold_unshared',
    'adopted_manual_hold_at_write', 'unshared_manual_hold_at_write', 'adopted_manual_hold_at_start',
    'adopted_expired_hold',
    'adopted_outage', 'adopted_outage_at_start', 'unshared_outage_at_write',
    'adopted_wake_control', 'unshared_wake_control', 'unshared_outage',
])
def test_deadline_solar_grid_residual_uses_one_adopted_allocation(monkeypatch, backend, scenario):
    from power_sync.automations.ev_ownership import claim_ev_ownership, get_ev_ownership, record_manual_stop_hold
    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    unshared = scenario.startswith('unshared') or scenario.endswith('_unshared')
    standalone = scenario.startswith(('unshared', 'standalone'))
    adopted_zero = scenario.startswith('adopted_zero')
    unshared_partial = scenario == 'adopted_current_unshared'
    physical = 'sigenergy_charger' if backend == 'evac' else 'generic_ev'
    profile = physical if unshared else 'shared_ev_profile_a'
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
    if unshared:
        entry.options = {key: value for key, value in entry.options.items() if not key.startswith('shared_loadpoint_')}
        entry.options['generic_charger_soc_entity'] = 'sensor.tank_soc'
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
    paid_here = scenario not in {'enough', 'demand'}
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
    wake_probe = scenario in {'adopted_wake_control', 'unshared_wake_control', 'adopted_outage', 'unshared_outage'}
    off_grid_at_admission = scenario in {'adopted_outage', 'unshared_outage'}
    if wake_probe:
        settings.pre_charge_wake_entity = 'button.wake_ev'
        settings.pre_charge_wake_duration_seconds = 0
        get = hass.states.get
        hass.states.get = lambda entity: SimpleNamespace(state='unknown') if entity == 'button.wake_ev' else get(entity)
    state = executor.get_state(profile)
    state.current_plan, state.last_plan_update = draft, now.replace(tzinfo=None)
    prices = [.31] * len(stamps)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=not standalone, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=60, max_grid_import_w=8000),
        _last_display_import_prices=prices, _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    data['optimization_coordinator'] = coordinator
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    if not standalone:
        [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, stamps, retail_import_prices=prices, priced_slots=[True] * len(stamps),
        )
        permit_residual = paid_here and scenario != 'no_grid'
        assert intent.allow_grid[1] == permit_residual
        assert intent.max_power_kw[1] == pytest.approx(7.36 if permit_residual else 2.30)
        if scenario == 'no_grid':
            assert not intent.allow_grid[2]
            return
        solar, house = [0., 2.8, 2.8, 0., 0.], [.5] * 5
        if adopted_zero:
            # A fresh paid draft still covers the slot, but the adopted solve
            # has no EV power there when the site's household load fills it.
            solar[1], house[1] = 0., 8.
        elif unshared_partial:
            solar[1], house[1] = 0., 4.32  # 3.68 kW (16 A) left, despite ample live headroom.
        solver = BatteryOptimizer(interval_minutes=60, horizon_hours=5, max_discharge_w=0, max_grid_import_w=8000)
        result = solver.optimize(import_prices=prices, export_prices=[0.] * 5,
            solar_forecast=solar, load_forecast=house, current_soc=1.,
            allow_battery_export=False, allow_grid_charge=False, ev_plan=intent, schedule_timestamps=stamps)
        assert result.feasible and not result.degraded and result.solver_used == 'highs'
        sources = result.ev_source_by_vehicle_w[profile]
        expected_grid_w = 3680. if unshared_partial else 5060. if paid_here and not adopted_zero else 0.
        assert sources['grid'][1] == pytest.approx(expected_grid_w, abs=1.)
        assert sources['solar'][1] == pytest.approx(0. if adopted_zero or unshared_partial else 2300., abs=1.)
        assert sum(sum(v) for v in sources.values()) / 1000 == pytest.approx(
            {'enough': 19.32, 'demand': 24.38, 'adopted_zero': 22.08,
             'adopted_zero_unshared': 22.08, 'adopted_current_unshared': 25.76}.get(scenario, 29.44), abs=.01,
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
        if standalone:
            assert executor.get_execution_plan(profile, state) is draft
        elif adopted_zero or unshared_partial:
            slot_params = {'owner_mode': 'smart_schedule'}
            if not unshared:
                slot_params['active_logical_vehicle_id'] = profile
            slot = actions._optimizer_ev_slot(hass, entry, physical, slot_params)
            assert slot is not None and slot[1:3] == (profile, 1)
            assert slot[3] == pytest.approx(0. if adopted_zero else 3.68)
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
        rate_writes, start_writes = [], []
        mutation_applied = False

        def change_policy(seam):
            nonlocal clock, mutation_applied
            if not scenario.endswith(f'_at_{seam}'):
                return
            policy = scenario.split('_', 1)[1].rsplit('_at_', 1)[0]
            if policy == 'no_grid':
                settings.departure_limit_grid_import[clock.weekday()] = True
            elif policy == 'strategy':
                settings.departure_priorities[stamps[-1].weekday()] = 'cost_optimized'
            elif policy == 'demand':
                data['demand_charge_coordinator'] = SimpleNamespace(enabled=True, _is_in_peak_period=lambda _: True)
            elif policy == 'slot':
                result.schedule.last_updated = clock
            elif policy == 'replaced':
                adopted = coordinator._adopted_smart_handover[profile]
                adopted['plan'] = replace(adopted['plan'])
            elif policy == 'rolled_slot':
                adopted = coordinator._adopted_smart_handover[profile]
                assert adopted['sources_by_slot'][1:3] == ('grid_peak', 'grid_peak')
                clock = stamps[2]
                coordinator._get_current_action = lambda: result.schedule.actions[2]
            elif policy == 'selector':
                selector = hass.states.get('sensor.connected_vehicle')
                selector.state, selector.last_changed = 'tesla', clock
            elif policy == 'owner':
                claim_ev_ownership(hass, entry, physical, owner_mode='manual', session_id='replacement',
                                   extra={'active_profile_id': profile})
            elif policy == 'manual_hold':
                record_manual_stop_hold(hass, entry, physical)
            elif policy == 'outage':
                data['sigenergy_coordinator'].data['on_off_grid_status'] = 1
            else:
                raise AssertionError(f'unhandled dispatch mutation: {policy}')
            mutation_applied = True

        if backend == 'evac':
            async def set_limit(amps):
                change_policy('write')
                if not controller._shared_write_authorized():
                    return False
                rate_writes.append(amps)
                return True

            async def start(amps=None):
                change_policy('start')
                if not controller._shared_write_authorized():
                    return False
                start_writes.append(amps)
                return True

            controller.set_charging_amps.side_effect = set_limit
            controller.start_charging.side_effect = start
        else:
            set_entity = actions._set_generic_charger_amps_entity
            start_switch = actions._start_generic_charger_switch

            async def set_limit(*args, **kwargs):
                change_policy('write')
                return await set_entity(*args, **kwargs)

            async def start(*args, **kwargs):
                change_policy('start')
                return await start_switch(*args, **kwargs)

            monkeypatch.setattr(actions, '_set_generic_charger_amps_entity', set_limit)
            monkeypatch.setattr(actions, '_start_generic_charger_switch', start)

        async def dispatch():
            if 'outage' in scenario or wake_probe:
                data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True,
                    data={'on_off_grid_status': int(off_grid_at_admission)})
            if scenario in {'adopted_manual_hold', 'adopted_manual_hold_unshared'}:
                record_manual_stop_hold(hass, entry, physical)
            elif scenario == 'adopted_expired_hold':
                record_manual_stop_hold(hass, entry, physical)['expires_at'] = now.isoformat()
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            await executor._evaluate_vehicle(profile, settings, live, 31.)
        try:
            asyncio.run(dispatch())
        finally:
            actions._dynamic_ev_state.clear()
        if backend == 'generic':
            rate_writes = [c.args[2]['value'] for c in hass.services.async_call.await_args_list
                           if c.args[:2] == ('number', 'set_value')]
            start_writes = [c for c in hass.services.async_call.await_args_list
                            if c.args[:2] == ('switch', 'turn_on')]
        if wake_probe:
            wakes = [c.args[2]['entity_id'] for c in hass.services.async_call.await_args_list
                     if c.args[:2] == ('button', 'press')]
            assert wakes == (['button.wake_ev'] if backend == 'generic' and not off_grid_at_admission else [])
        rejected_at_write = scenario.endswith('_at_write')
        rejected_at_start = scenario.endswith('_at_start')
        assert mutation_applied == (rejected_at_write or rejected_at_start), state.last_decision_reason
        expected = ([] if rejected_at_write or adopted_zero or scenario in {
                        'live_demand', 'adopted_manual_hold', 'adopted_manual_hold_unshared',
                        'adopted_outage', 'unshared_outage',
                    }
                    else [{'limited_headroom': 7, 'adopted_current_unshared': 16}.get(scenario, 32)])
        assert rate_writes == expected, state.last_decision_reason
        assert len(start_writes) == bool(expected and not rejected_at_start), state.last_decision_reason
        if scenario.endswith('_owner_at_write'):
            assert get_ev_ownership(hass, entry, physical)[1]['session_id'] == 'replacement'
        if 'manual_hold' in scenario or 'outage' in scenario:
            assert profile not in executor._start_failure_state
