"""Solar callback regressions using the shared physical charger fake."""
import asyncio
import importlib
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_shared_loadpoint_action_guard import _Entry, _Hass, _generic_params, actions, ownership
from test_shared_stop_storage import Store


class _SolarHass(_Hass):
    entity_registry = SimpleNamespace(entities={})
    device_registry = SimpleNamespace(devices={})


def test_solar_reserve_change_does_not_charge_a_pre_transition_sample(rig):
    published = datetime.now(timezone.utc)
    state = {'session_id': 'running'}
    coordinator = SimpleNamespace(_current_schedule=SimpleNamespace(last_updated=published))
    settled = actions._solar_reserve_sample_settled
    assert not settled(coordinator, state, 3.28, published - timedelta(seconds=6), at=published)
    assert not settled(coordinator, state, 3.28, published + timedelta(seconds=10),
                       at=published + timedelta(seconds=12))
    # A same-target republication must not renew the transition.
    coordinator._current_schedule.last_updated += timedelta(seconds=20)
    assert settled(coordinator, state, 3.28, published + timedelta(seconds=20),
                   at=published + timedelta(seconds=21))
    # The transition expires even if all the readings are still old.
    assert settled(coordinator, state, 3.28, published - timedelta(seconds=5),
                   at=published + timedelta(seconds=31))
    assert not settled(coordinator, state, 3.456, published + timedelta(seconds=12),
                       at=published + timedelta(seconds=22))
    coordinator._optimizer_force_state = dict(active=True, type='charge', power_w=3456,
                                               charge_target_changed_at=published + timedelta(seconds=30))
    assert not settled(coordinator, state, 3.456, published + timedelta(seconds=36),
                       at=published + timedelta(seconds=38))
    assert settled(coordinator, state, 3.456, published + timedelta(seconds=46),
                   at=published + timedelta(seconds=48))


@pytest.fixture
def rig(monkeypatch):
    actions._dynamic_ev_state.clear()
    # Canonical EVAC plug checks otherwise hit the invalid fixture host when
    # the real planner and optional Modbus transport have both been imported.
    planner = importlib.import_module('power_sync.automations.ev_charging_planner')
    monkeypatch.setattr(planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
    hass, entry = _SolarHass(), _Entry()
    hass.states.async_all = lambda: []
    hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
    original_get = hass.states.get
    power = SimpleNamespace(state='1400', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
    hass.states.get = lambda key: power if key == 'sensor.shared_ev_power' else original_get(key)
    params = {**_generic_params(), 'charger_power_entity': 'sensor.shared_ev_power',
              'vehicle_id': 'generic_ev', 'vehicle_name': 'Tank',
              'logical_vehicle_id': 'shared_ev_profile_a',
              'active_logical_vehicle_id': 'shared_ev_profile_a',
              'shared_loadpoint_binding': True, 'owner_mode': 'solar_surplus',
              'dynamic_mode': 'solar_surplus', 'min_battery_soc': 50,
              'pause_below_soc': 40, 'sustained_surplus_minutes': 0,
              'notify_on_error': True, 'notify_on_start': True}
    runtime = {'active': True, 'params': params, 'active_profile_id': 'shared_ev_profile_a',
               'session_id': None, 'current_amps': 6, 'target_amps': 6,
               'charging_started': True, 'cancel_timer': lambda: None}
    actions._dynamic_ev_state[entry.entry_id] = {'generic_ev': runtime}
    ownership.claim_ev_ownership(hass, entry, 'generic_ev', owner_mode='solar_surplus',
                                 extra={'active_profile_id': 'shared_ev_profile_a'})
    live = {'battery_soc': 20, 'battery_power': 0, 'grid_power': 0, 'solar_power': 5000}
    site_reader = actions._get_tesla_live_status
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 0)
    push = AsyncMock()
    monkeypatch.setattr(actions, '_send_expo_push', push)
    async def tick():
        await asyncio.wait_for(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, 'generic_ev'), 2)
    yield SimpleNamespace(hass=hass, entry=entry, power=power, runtime=runtime, live=live,
                          push=push, tick=tick, site_reader=site_reader)
    actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('amps,power_w', [(31, 6940), (6, 1210)])
@pytest.mark.parametrize('cause', ['balanced', 'taper', 'import', 'battery_discharge', 'stale_import', 'lower_grant'])
@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_active_shared_zero_export_uses_net_error_not_nominal_ev_power(rig, monkeypatch, amps, power_w, cause, backend):
    rig.runtime.update(current_amps=amps, target_amps=amps,
                       low_surplus_start=datetime.now() - timedelta(minutes=10))
    if cause == 'taper':
        power_w //= 2
    rig.power.state = str(power_w)
    rig.runtime['params'].update(voltage=240, stop_delay_minutes=0)
    physical = 'generic_ev'
    if backend == 'sigenergy':
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                    extra={'active_profile_id': 'shared_ev_profile_a'})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        rig.runtime['params'].update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical)
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=power_w / 1000))
    rig.live.update(battery_soc=100, battery_power=0, grid_power=0, solar_power=power_w + 500,
                    load_power=power_w + 500, native_zero_export=True, is_curtailed=True,
                    site_observed_at=datetime.now(timezone.utc))
    if cause == 'import':
        rig.live['grid_power'] = 700
    if cause == 'battery_discharge':
        rig.live['battery_power'] = 700
    if cause == 'stale_import':
        rig.live['grid_power'] = 700
        rig.runtime['_ev_rate_changed_at'] = rig.live['site_observed_at'] + timedelta(seconds=1)
    if cause == 'lower_grant':
        monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 1.44 if amps == 31 else 0.)
    rate = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    asyncio.run(actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical))
    if cause in ('balanced', 'taper', 'stale_import'):
        rate.assert_not_awaited()
        assert rig.runtime['current_amps'] == amps
    else:
        call = rate.await_args
        assert call is not None and 0 <= call.args[3] < amps


@pytest.mark.parametrize('backend,recovered', [('generic', False), ('sigenergy', False), ('sigenergy', True)])
@pytest.mark.parametrize('policy', ['surplus', 'economic'])
@pytest.mark.parametrize('deficit,adopted_session,expected', [
    (0, None, None), (2210, None, 11), (0, 'previous', None), (0, 'running', 0), (4424, None, 0),
])
def test_established_solar_uses_live_rate_until_considered(rig, monkeypatch, backend, recovered, policy, deficit, adopted_session, expected):
    from test_shared_pause_evac_behavior import FakeEvac
    controller = FakeEvac()
    physical = 'generic_ev'
    if backend == 'sigenergy':
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
                            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                            'sigenergy_charger_host': 'charger.invalid'}
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        rig.runtime['params'].update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                    extra={'active_profile_id': 'shared_ev_profile_a'})
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=4.424))
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    now = datetime.now(timezone.utc)
    rig.hass.states.get('sensor.connected_vehicle').last_changed = now
    rig.runtime.update(current_amps=20, target_amps=20, session_id='running')
    if recovered:
        rig.runtime['_evac_solar_recovery_waiting_for_plan'] = True
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now, raising=False)
    rig.entry.options = {**rig.entry.options, 'solar_opportunistic_policy': policy}
    if deficit == 4424:
        rig.runtime['low_surplus_start'] = datetime.now() - timedelta(minutes=10)
    ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]['session_id'] = 'running'
    rig.runtime['params'].update(voltage=240)
    rig.power.state, rig.power.last_reported = '4424', now
    rig.live.update(battery_soc=100, battery_power=deficit, grid_power=0,
                    solar_power=4924-deficit, load_power=4924, native_zero_export=True,
                    site_observed_at=now, evac_site_observed_at=now, evac_plant_observed_at=now,
                    evac_power_at_site_sample=4424)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True}
    request = {'mode': 'solar_surplus', 'profile': 'shared_ev_profile_a', 'generation': 'decision',
               'decided_at': now, 'selection_changed': now, 'solar_session': adopted_session or 'running'}
    data['_shared_opportunity_request'] = request
    action = SimpleNamespace(timestamp=now-timedelta(seconds=20))
    schedule = SimpleNamespace(last_updated=now, actions=[action, SimpleNamespace(timestamp=now+timedelta(minutes=4))])
    data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _current_schedule=schedule,
        _last_ev_charge_schedule_updated=now, _get_current_action=lambda: action,
        _last_ev_charge_by_vehicle_w={'shared_ev_profile_a': [0, 0]},
        _adopted_shared_opportunity={'request': request, 'schedule_updated': now} if adopted_session else None,
        _schedule_settings_reoptimization=Mock())
    # The runtime request publisher is exercised elsewhere; keep one exact
    # generation here to distinguish a considered zero from an omitted one.
    from power_sync.automations import shared_opportunity
    monkeypatch.setattr(shared_opportunity, 'update_opportunity_request', lambda *_: (request, False))
    rate = AsyncMock(wraps=actions._set_vehicle_amps) if expected else AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    asyncio.run(actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical))
    assert [call.args[3] for call in rate.await_args_list] == ([] if expected is None else [expected])
    if expected:
        assert rig.runtime['current_amps'] == expected
        controller.start_charging.assert_not_awaited()
        assert all(c.args[:2] != ('switch', 'turn_on') for c in rig.hass.services.async_call.await_args_list)


def test_economic_solar_arbiter_and_rate_keep_same_request(rig, monkeypatch):
    from test_ev_load_profile_bucketing import ev_planner, _extract_coordinator_method
    from power_sync.optimization.battery_optimizer import BatteryOptimizer, EVChargePlan

    _request_solar_takeover = ev_planner._request_solar_takeover

    now = datetime.now(timezone.utc)
    rig.entry.options = {**rig.entry.options, 'solar_opportunistic_policy': 'economic'}
    rig.hass.states.get('sensor.connected_vehicle').last_changed = now
    rig.runtime.update(current_amps=0, target_amps=0, session_id='waiting', charging_started=False)
    rig.power.state = '0'
    rig.power.last_reported = now
    rig.live.update(battery_soc=100, battery_power=0, grid_power=-2600, solar_power=3100,
                    load_power=500, site_observed_at=now)
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    entry['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'household_buffer_kw': .3}
    entry['amber_prices'] = {'import_cents': 18.15}
    opt = entry['optimization_coordinator'] = SimpleNamespace(
        hass=rig.hass, config_entry=rig.entry, _enabled=True, _schedule_settings_reoptimization=Mock(),
        _config=SimpleNamespace(interval_minutes=5),
    )
    executor = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, _domain='power_sync')
    candidate = {'params': rig.runtime['params'], 'selection_changed': now, 'max_kw': 7.36,
                 'min_kw': 1.38, 'floor_soc': .5, 'parallel': False}
    rate = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))

    async def cycle():
        await _request_solar_takeover(executor, 'shared_ev_profile_a', candidate, 18.15)
        request = entry['_shared_opportunity_request']
        # The rate loop had previously published for this same physical runtime.
        entry['_solar_opportunity_state'] = rig.runtime
        for _ in range(2):
            await rig.tick()
            assert entry['_shared_opportunity_request'] is request
            await _request_solar_takeover(executor, 'shared_ev_profile_a', candidate, 18.15)
            assert entry['_shared_opportunity_request'] is request
        assert request['solar_session'] == 'waiting'
        opt._schedule_settings_reoptimization.assert_called_once()
        rate.assert_not_awaited()
        assert rig.runtime['high_surplus_start'] is not None

        # Controlled equivalent to the incident: expensive grid, 5.5c feed-in,
        # full house battery, enough PV for the EV now and none after this slot.
        stamps = [now - timedelta(seconds=1) + timedelta(minutes=5 * i) for i in range(4)]
        optional = EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(0.,)*4,
            energy_needed_kwh=0., optional_capacity_kwh=4., optional_value_per_ac_kwh=.20,
            charge_efficiency=1., min_power_kw=1.38,
            allow_grid=(False,)*4, allow_battery=(False,)*4, allow_solar=(True,)*4)
        merge = _extract_coordinator_method('_merge_shared_opportunity')
        opt._pending_ev_charge_plan = merge(opt, [optional], stamps)
        assert opt._pending_shared_opportunity is request
        result = BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_charge_w=0,
            max_discharge_w=0).optimize(import_prices=[.1815]*4, export_prices=[.0553]*4,
            solar_forecast=[3.1, 0., 0., 0.], load_forecast=[.5]*4, current_soc=1.,
            allow_grid_charge=False, allow_battery_export=False, ev_plan=opt._pending_ev_charge_plan,
            schedule_timestamps=stamps)
        assert result.feasible and not result.degraded
        assert result.ev_source_by_vehicle_w['shared_ev_profile_a']['solar'][0] == pytest.approx(2300, abs=1)
        result.schedule.last_updated = now
        opt._current_schedule = result.schedule
        opt._get_current_action = lambda: result.schedule.actions[0]
        _extract_coordinator_method('_adopt_solved_ev_series')(opt, result)
        assert opt._adopted_shared_opportunity['request'] is request
        assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, 'generic_ev',
            {**rig.runtime['params'], '_opportunity_generation': request['generation']})
        rig.runtime['high_surplus_start'] = datetime.now() - timedelta(minutes=2, seconds=1)
        await rig.tick()
        assert rate.await_count == 1, rig.runtime.get('reason')
        call = rate.await_args
        assert call is not None and call.args[3] >= 6
        assert call.args[4]['_opportunity_generation'] == request['generation']

    asyncio.run(cycle())


@pytest.mark.parametrize('method', ['grid_based', 'direct'])
@pytest.mark.parametrize('backend,outcome', [
    *((backend, outcome) for backend in ('generic', 'sigenergy')
      for outcome in ('solar', 'grid_deficit', 'battery_diverted', 'battery_plan_unmet', 'no_uptake', 'stale_sample',
                      'grant_expired', 'rollback_unconfirmed', 'site_outage_no_grant',
                      'site_outage_with_grant', 'site_outage_replaced_lease',
                      'site_outage_replaced_while_stop_waits',
                      'above_plan_solar', 'above_plan_second_miss', 'above_plan_grid_deficit', 'above_plan_zero',
                      'above_plan_no_grant', 'above_plan_protected_battery', 'above_plan_full_battery',
                      'above_plan_house_rise', 'above_plan_small_export', 'above_plan_export_baseline')),
    ('generic', 'unverified_actuator'),
])
def test_active_solar_retests_one_amp_despite_closed_idle_probe(rig, monkeypatch, backend, outcome, method):
    from test_shared_pause_evac_behavior import FakeEvac
    controller = FakeEvac()
    physical = 'generic_ev'
    if backend == 'sigenergy':
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        rig.runtime['params'].update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical)
        async def read_kw(*_):
            return float(rig.power.state) / 1000
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', read_kw)
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    rig.runtime.update(current_amps=6, target_amps=6, session_id='observed-session')
    ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]['session_id'] = 'observed-session'
    rig.runtime['params'].update(voltage=240, max_charge_amps=32, notify_on_start=False, surplus_calculation=method)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data.update(amber_prices={'import_cents': 12},
                _shared_opportunity_request={'profile': 'shared_ev_profile_a', 'mode': 'solar_surplus',
                                             'generation': 'current-slot-1', 'solar_session': 'observed-session'})
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'surplus_calculation': method}
    data['solar_ev_headroom'] = SimpleNamespace(lease=None, request=AsyncMock(return_value=False),
        saved={'not_before': 9999, 'pending': False})
    clock = datetime.now(timezone.utc)
    monotonic = 1000.
    monkeypatch.setattr(actions.time, 'monotonic', lambda: monotonic)
    above_plan = outcome.startswith('above_plan_')
    ev_plan = [1440., 1440.]
    request = data['_shared_opportunity_request']
    if above_plan:
        from power_sync.automations import shared_opportunity

        monkeypatch.setattr(actions.dt_util, 'now', lambda: clock)
        rig.hass.states.get('sensor.connected_vehicle').last_changed = clock
        request.update(decided_at=clock, selection_changed=clock,
                       allow_grid=False, allow_battery=False)
        action = SimpleNamespace(timestamp=clock - timedelta(seconds=15),
                                 battery_charge_w=1500. if outcome in {'above_plan_protected_battery',
                                                                       'above_plan_full_battery'} else 0.)
        schedule = SimpleNamespace(last_updated=clock, actions=[action,
                                   SimpleNamespace(timestamp=action.timestamp + timedelta(minutes=5))])

        data['optimization_coordinator'] = SimpleNamespace(
            _enabled=True, _current_schedule=schedule, _get_current_action=lambda: action,
            _last_ev_charge_schedule_updated=clock, _last_ev_charge_by_vehicle_w={'shared_ev_profile_a': ev_plan},
            _adopted_shared_opportunity=None if outcome == 'above_plan_no_grant'
            else {'request': request, 'schedule_updated': clock},
        )
        # Keep the exact published request stable; exercise the real adoption
        # and current-slot readers, including the following zero publication.
        monkeypatch.setattr(shared_opportunity, 'update_opportunity_request', lambda *_: (request, False))
    else:
        monkeypatch.setattr(actions, '_shared_opportunity_ceiling_amps', lambda *a: 32)
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a, **k: True)
        monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a: 7.68)
    if outcome == 'battery_plan_unmet':
        monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *a: 1.5)
    # Keep the applied-limit adapters and ownership/write seams in the path.
    # Only Modbus/HA responses, measured inputs and the grant reader are controlled.
    rig.hass.states.get('switch.shared_ev').state = 'on'
    if backend == 'generic':
        limit = rig.hass.states.get('number.shared_ev_amps')
        from homeassistant.helpers import entity_registry
        registration = SimpleNamespace(platform='sigen', unique_id='offline_ac_charger_output_current')
        entities = {} if outcome == 'unverified_actuator' else {'number.shared_ev_amps': registration}
        monkeypatch.setattr(entity_registry, 'async_get', lambda _hass: SimpleNamespace(async_get=entities.get))
        async def report_current(domain, service, payload, **_):
            if (domain, service) == ('number', 'set_value'):
                limit.state, limit.last_reported = str(payload['value']), datetime.now(timezone.utc)
        rig.hass.services.async_call.side_effect = report_current
    rate = AsyncMock(wraps=actions._set_vehicle_amps)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    rig.power.state = '1440'
    rig.live.update(battery_soc=85, battery_power=-1000, grid_power=0, solar_power=2940,
                    load_power=1940, native_zero_export=True, is_curtailed=True,
                    site_observed_at=clock, evac_plant_observed_at=clock)
    if outcome == 'above_plan_export_baseline':
        rig.live.update(grid_power=-110, solar_power=3050)
    if outcome == 'above_plan_full_battery':
        action.timestamp = clock - timedelta(seconds=60)
        schedule.actions[1].timestamp = action.timestamp + timedelta(minutes=5)
        schedule.last_updated = clock - timedelta(seconds=45)
        data['optimization_coordinator']._last_ev_charge_schedule_updated = schedule.last_updated
        data['optimization_coordinator']._adopted_shared_opportunity['schedule_updated'] = schedule.last_updated
        request['decided_at'] = schedule.last_updated
        rig.live.update(battery_soc=100, battery_power=0, solar_power=1940)
    if outcome == 'grid_deficit':
        monkeypatch.setattr(actions, '_dynamic_ev_rate_meter', lambda *_: (
            float(rig.power.state) / 1000, rig.live['site_observed_at']))
    def refresh_site():
        rig.live['evac_site_observed_at'] = rig.live['evac_plant_observed_at']
        rig.live['evac_power_at_site_sample'] = float(rig.power.state)
        data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            **{key: rig.live[key] / 1000 for key in ('solar_power', 'grid_power', 'battery_power', 'load_power')},
            'last_update': rig.live['site_observed_at'], 'evac_plant_observed_at': rig.live['evac_plant_observed_at'],
            'battery_level': 85, 'export_limit_kw': 0.,
        })
    refresh_site()

    async def tick():
        await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def scenario():
        nonlocal monotonic
        if above_plan and outcome != 'above_plan_no_grant':
            grant_params = actions._active_solar_retest_grant_params(rig.runtime['params'], request)
            assert actions._shared_opportunity_ceiling_amps(rig.hass, rig.entry, physical, grant_params) == 6
            assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, grant_params)
        await tick()
        if outcome in {'unverified_actuator', 'battery_plan_unmet', 'above_plan_no_grant',
                       'above_plan_protected_battery'}:
            rate.assert_not_awaited()
            assert rig.runtime['current_amps'] == 6
            return
        assert [call.args[3] for call in rate.await_args_list] == [7]
        assert rig.runtime['current_amps'] == 7
        assert rig.runtime['_zero_export_active_retest']['amps'] == 6
        if backend == 'generic':
            assert rig.hass.services.async_call.await_args.args[:2] == ('number', 'set_value')
        else:
            controller.set_charging_amps.assert_awaited_once_with(7)
            controller.start_charging.assert_not_awaited()
        data['solar_ev_headroom'].request.assert_not_awaited()
        await tick()  # Cached pre-command evidence cannot settle or stack a test.
        assert rate.await_count == 1
        if outcome.startswith('site_outage_'):
            data['sigenergy_coordinator'].last_update_success = False
            monkeypatch.setattr(actions, '_get_tesla_live_status', rig.site_reader)
            assert await rig.site_reader(rig.hass, rig.entry) is None
            # Unknown telemetry is neither evidence to keep the step nor an
            # excuse to repeat it. Exercise the existing deadline, not a new timer.
            await tick()
            assert rate.await_count == 1
            if outcome.startswith('site_outage_replaced_'):
                trial_lease = rig.runtime['_zero_export_active_retest']['lease']
                def replace_lease():
                    lease = ownership.claim_ev_ownership(
                        rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                        session_id='observed-session', extra={'active_profile_id': 'shared_ev_profile_a'},
                    )
                    assert lease is not trial_lease
                    return lease

                monkeypatch.setattr(actions, '_shared_opportunity_ceiling_amps', lambda *a: None)
                monotonic += 70
                if outcome == 'site_outage_replaced_while_stop_waits':
                    lock = data['_shared_physical_io_locks'][physical]
                    async with lock:
                        queued = asyncio.create_task(tick())
                        for _ in range(20):
                            if lock._waiters:
                                break
                            await asyncio.sleep(0)
                        assert lock._waiters, 'trial Stop must be waiting for physical I/O'
                        replacement = replace_lease()
                    await asyncio.wait_for(queued, 2)
                else:
                    replacement = replace_lease()
                    await tick()
                    assert rate.await_count == 1
                if backend == 'sigenergy':
                    controller.stop_charging.assert_not_awaited()
                else:
                    assert all(call.args[:2] == ('number', 'set_value')
                               for call in rig.hass.services.async_call.await_args_list)
                assert not rig.runtime.get('pending_stop')
                assert ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1] is replacement
                return
        if outcome in {'grant_expired', 'rollback_unconfirmed', 'site_outage_no_grant'}:
            rig.runtime['params']['_opportunity_generation'] = 'current-slot-1'
            monotonic += 70
            if outcome in {'grant_expired', 'site_outage_no_grant'}:
                monkeypatch.setattr(actions, '_shared_opportunity_ceiling_amps', lambda *a: None)
                monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a, **k: False)
            elif backend == 'generic':
                async def fail_rate(domain, service, *_args, **_kwargs):
                    if (domain, service) == ('number', 'set_value'):
                        raise TimeoutError('no acknowledgement of the lower current')
                rig.hass.services.async_call.side_effect = fail_rate
            else:
                controller.set_verified_evac_charging_amps.return_value = None
                controller.set_verified_evac_charging_amps.side_effect = None
            await tick()
            pending = rig.runtime['pending_stop']
            assert pending['session_id'] == 'observed-session'
            assert rig.runtime['current_amps'] == 7  # Stop has not been observed yet.
            if outcome == 'site_outage_no_grant':
                monotonic += 30
                await tick()
                assert rig.runtime['pending_stop'] is pending  # No second stop during the fence.
            if backend == 'generic':
                assert rig.hass.services.async_call.await_args.args[:2] == ('switch', 'turn_off')
                rig.power.state, rig.power.last_reported = '0', datetime.now(timezone.utc)
            else:
                controller.stop_charging.assert_awaited_once()
                controller._read_input_registers.return_value = [2] + [0] * 11
            await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
            assert not rig.runtime.get('pending_stop') and rig.runtime['current_amps'] == 0
            assert not rig.runtime.get('_zero_export_active_retest')
            return
        if outcome in {'stale_sample', 'site_outage_with_grant'}:
            monotonic += 70
            await tick()
            assert [call.args[3] for call in rate.await_args_list] == [7, 6]
            assert rig.runtime['current_amps'] == 6
            return
        monotonic += 35
        measured = datetime.now(timezone.utc)
        # Move the trial's settling boundary without changing process clocks.
        rig.runtime['_zero_export_active_retest']['settled_after'] = measured
        if outcome == 'grid_deficit':
            rig.runtime['_zero_export_active_retest']['price_sent_at'] = measured - timedelta(seconds=16)
        rig.power.last_reported = measured
        rig.live.update(site_observed_at=measured, evac_plant_observed_at=measured)
        if outcome != 'no_uptake':
            rig.power.state = '1680'
            rig.live.update(load_power=2180)
        if outcome in {'solar', 'above_plan_solar', 'above_plan_second_miss', 'above_plan_zero',
                       'above_plan_export_baseline'}:
            rig.live.update(solar_power=3180, grid_power=0)
        if outcome in {'grid_deficit', 'above_plan_grid_deficit'}:
            rig.live['grid_power'] = 240
        if outcome == 'battery_diverted':
            rig.live.update(battery_power=-930, solar_power=3110)
        if outcome == 'above_plan_full_battery':
            rig.live.update(solar_power=2180)
        if outcome == 'above_plan_house_rise':
            rig.live.update(load_power=2780, solar_power=3780)
        if outcome == 'above_plan_small_export':
            rig.live.update(grid_power=-110, solar_power=3290)
        refresh_site()
        if outcome == 'above_plan_zero':
            ev_plan[0] = 0.
        await tick()
        if outcome == 'above_plan_zero':
            assert [call.args[3] for call in rate.await_args_list] == [7, 0, 0]  # Fenced dispatcher and adapter.
            assert actions.is_shared_stop_fenced(rig.hass, rig.entry, physical)
            if backend == 'sigenergy':
                controller.stop_charging.assert_awaited_once()
            else:
                assert [c.args[:2] for c in rig.hass.services.async_call.await_args_list].count(('switch', 'turn_off')) == 1
            return
        supported = outcome in {'solar', 'above_plan_solar', 'above_plan_second_miss',
                                'above_plan_full_battery', 'above_plan_house_rise', 'above_plan_small_export',
                                'above_plan_export_baseline'}
        assert [call.args[3] for call in rate.await_args_list] == ([7] if supported else [7, 6])
        assert rig.runtime['current_amps'] == (7 if supported else 6)
        if outcome == 'grid_deficit':
            evidence = rig.runtime['_running_solar_paid_shortfall']
            assert evidence[1] == 'observed-session' and evidence[3] == pytest.approx(1.44)
            assert evidence[2][4] == pytest.approx(.24)
        await tick()
        assert rate.await_count == (1 if supported else 2)
        if supported:
            monotonic += 30
            rig.live['evac_plant_observed_at'] = rig.live['site_observed_at'] = datetime.now(timezone.utc)
            rig.power.last_reported = rig.live['site_observed_at']
            refresh_site()
            await tick()
            assert [call.args[3] for call in rate.await_args_list] == [7, 8]
            if outcome == 'above_plan_second_miss':
                monotonic += 30
                measured = datetime.now(timezone.utc)
                rig.runtime['_zero_export_active_retest']['settled_after'] = measured
                rig.power.state, rig.power.last_reported = '1920', measured
                # All extra draw came from the grid; 7 A was already proven.
                rig.live.update(grid_power=240, load_power=2420,
                                site_observed_at=measured, evac_plant_observed_at=measured)
                refresh_site()
                await tick()
                assert [call.args[3] for call in rate.await_args_list] == [7, 8, 7]

    asyncio.run(scenario())


@pytest.mark.parametrize('outcome', ['settled_solar', 'no_uptake', 'production_block',
                                     'positive_price_refresh', 'free_price_refresh', 'negative_price_refresh',
                                     'unknown_price_refresh', 'unapproved_price_refresh',
                                     'production_curtails_during_trial', 'production_curtails_at_write',
                                     'eligible_at_floor', 'below_floor', 'battery_charge_diverted', 'battery_plan_reduced',
                                     'verified_without_plan', 'verified_then_import', 'verified_then_zero',
                                     'fresh_zero_during_trial', 'stale_draw_after_reduction',
                                     'idle_no_speculative_award', 'idle_redirects_natural_charge'])
@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_idle_zero_export_discovery_applies_full_allowed_test_load_not_export_opening(rig, monkeypatch, outcome, backend, tmp_path):
    from test_solar_ev_headroom import Site
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import FakeEvac
    from test_sigenergy_controller import _sigenergy_grid_coordinator
    from power_sync.automations.live_status import coordinator_data_to_ev_live_status
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    controller = FakeEvac()
    physical = 'generic_ev'
    if backend == 'sigenergy':
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        rig.runtime['params'].update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        async def read_kw(*_):
            return float(rig.power.state) / 1000
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', read_kw)
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    data['dynamic_ev_state'] = actions._dynamic_ev_state[rig.entry.entry_id]
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False, session_id='idle-session')
    lease = ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]
    lease['session_id'] = 'idle-session'
    rig.runtime['params'].update(voltage=240, max_charge_amps=32, sustained_surplus_minutes=0)
    rig.hass.states.get('switch.shared_ev').state = 'off'
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    rig.power.state, rig.power.last_reported = '0', now
    rig.live.update(battery_soc=100, solar_power=500, load_power=500, grid_power=0, battery_power=0,
                    native_zero_export=True, is_curtailed=True, site_observed_at=now, evac_plant_observed_at=now,
                    evac_site_observed_at=now, evac_power_at_site_sample=0)
    data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
        'solar_power': .5, 'load_power': .5, 'grid_power': 0, 'battery_power': 0,
        'last_update': now, 'evac_plant_observed_at': now, 'battery_level': 100, 'export_limit_kw': 0.,
    })
    data['amber_prices'] = {'import_cents': 16}
    if outcome == 'production_block':
        data['solar_production_stop'] = {'restore_required': True}
    partly_full = outcome in {'eligible_at_floor', 'below_floor', 'battery_charge_diverted', 'battery_plan_reduced'}
    soc = 79 if outcome == 'below_floor' else 80
    if partly_full:
        rig.live.update(battery_soc=soc, battery_power=-1000, solar_power=1500)
        data['sigenergy_coordinator'].data.update(battery_level=soc, battery_power=-1, solar_power=1.5)
        rig.runtime['params'].update(home_battery_minimum=80, min_battery_soc=80, surplus_calculation='direct')
    data['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'home_battery_minimum': 80,
        'surplus_calculation': 'direct' if partly_full else 'grid_based',
    }
    verification_cases = {'verified_without_plan', 'verified_then_import', 'verified_then_zero',
                          'fresh_zero_during_trial', 'stale_draw_after_reduction',
                          'idle_no_speculative_award', 'idle_redirects_natural_charge'}
    if outcome in verification_cases:
        monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: datetime.now(timezone.utc))
        rig.live.update(battery_soc=85, solar_power=1500, battery_power=-1000)
        data['sigenergy_coordinator'].data.update(battery_level=85, solar_power=1.5, battery_power=-1.)
        rig.runtime['params'].update(home_battery_minimum=80, min_battery_soc=80,
                                     allow_parallel_charging=True, max_battery_charge_rate_kw=15)
        data['automation_store']._data['solar_surplus_config'].update(
            allow_parallel_charging=True, max_battery_charge_rate_kw=15)
        data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock(),
            _config=SimpleNamespace(interval_minutes=5), _solar_discovery_forecast=(
                now, [now + timedelta(minutes=5*i) for i in range(5)], [10.] * 4))
    if outcome == 'idle_no_speculative_award':
        rig.live.update(solar_power=4500, battery_power=-4000)
        data['sigenergy_coordinator'].data.update(solar_power=4.5, battery_power=-4.)
        data['automation_store']._data['solar_surplus_config']['allow_parallel_charging'] = False
    if outcome == 'idle_redirects_natural_charge':
        rig.live.update(solar_power=14040, load_power=710, battery_power=-13330)
        data['sigenergy_coordinator'].data.update(solar_power=14.04, load_power=.71, battery_power=-13.33)
        opt = data['optimization_coordinator']
        opt._get_current_action = lambda: SimpleNamespace(action='self_consumption')
        opt._solar_discovery_forecast = (now, [now + timedelta(minutes=5*i) for i in range(5)], [13.586] * 4)
        opt._last_executed_action = 'self_consumption'
    # No current Solar allocation: the EV is not consuming the hidden PV yet.
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 0.)
    if outcome == 'battery_plan_reduced':
        monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *_: 1.5)
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=10))
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    site = Site()
    site.base = now
    monkeypatch.setattr(site, 'eligible', AsyncMock(return_value=True))
    data['solar_ev_headroom'] = headroom = site.make_runtime()
    # Exercise the production command router and adapter on the successful
    # path. No-uptake cases inject a transport acknowledgement without flow.
    real_writes = partly_full or outcome.endswith('_price_refresh') or outcome in verification_cases or outcome in {
        'settled_solar', 'production_curtails_during_trial', 'production_curtails_at_write'}
    writes = AsyncMock(wraps=actions._set_vehicle_amps) if real_writes else AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', writes)
    async def service(domain, service, *_, **__):
        if (domain, service) == ('switch', 'turn_on'):
            rig.hass.states.get('switch.shared_ev').state = 'on'
            rig.power.state, rig.power.last_reported = '7680', datetime.now(timezone.utc)
    rig.hass.services.async_call.side_effect = service
    if outcome == 'production_curtails_at_write':
        # Invalidate the trial between the current and Start writes.
        async def curtail(*_, **__):
            data['inverter_last_state'] = 'curtailed'
            return True
        if backend == 'sigenergy':
            controller.set_charging_amps.side_effect = curtail
        else:
            rig.hass.services.async_call.side_effect = curtail

    async def refresh_native_pairing():
        # Exercise the real poll and W/kW conversion, not an injected idle 0 W.
        site_at = rig.live['evac_plant_observed_at']
        meter_w = float(rig.power.state)
        native, update = _sigenergy_grid_coordinator({
            'battery_soc': rig.live['battery_soc'], 'pv_power_kw': rig.live['solar_power'] / 1000,
            'grid_power_kw': rig.live['grid_power'] / 1000, 'battery_power_kw': -rig.live['battery_power'] / 1000,
        }, timestamps=lambda: site_at, hass=rig.hass)
        native._entry_id = rig.entry.entry_id
        monkeypatch.setattr(sys.modules['power_sync'], '_read_sigenergy_charger_state_for_entry',
                            AsyncMock(return_value=SimpleNamespace(charger_type='evac',
                                raw_state=0x05 if meter_w > 50 else 0x02, power_kw=meter_w / 1000)), raising=False)
        polled = coordinator_data_to_ev_live_status(await update(native))
        rig.live.update({k: polled[k] for k in ('evac_site_observed_at', 'evac_power_at_site_sample')})

    async def tick():
        if backend == 'sigenergy':
            await refresh_native_pairing()
        await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)

    def observe(*, power_w, pv_w, settled_key, battery_w=0, settled_age=20.):
        measured = datetime.now(timezone.utc)
        headroom.lease[settled_key] = measured - timedelta(seconds=settled_age)
        rig.live.update(site_observed_at=measured, evac_plant_observed_at=measured,
                        evac_site_observed_at=measured, evac_power_at_site_sample=power_w,
                        load_power=power_w + 500, solar_power=pv_w, battery_power=battery_w,
                        grid_power=power_w + 500 - pv_w - battery_w)
        rig.power.state, rig.power.last_reported = str(power_w), measured
        data['sigenergy_coordinator'].data.update(
            evac_plant_observed_at=measured, last_update=measured,
            load_power=rig.live['load_power'] / 1000, grid_power=rig.live['grid_power'] / 1000,
            solar_power=pv_w / 1000, battery_power=battery_w / 1000)

    async def scenario():
        check_reporting = outcome in {'verified_without_plan', 'fresh_zero_during_trial'}
        if check_reporting:
            from test_pending_charging_sessions import _manager
            from power_sync.automations import ev_charging_session, external_session_reconciler
            _, manager = _manager(tmp_path)
            data['session_manager'] = manager
            monkeypatch.setattr(ev_charging_session, 'get_session_manager', lambda: manager)
            push = AsyncMock()
            monkeypatch.setattr(actions, '_send_expo_push', push)
            monkeypatch.setattr(rig.hass, 'async_create_task', asyncio.create_task, raising=False)
            session = await manager.start_session('shared_ev_profile_a', 'solar_surplus',
                loadpoint_id=physical, logical_vehicle_id='shared_ev_profile_a', pending=True)
            rig.runtime['session_id'] = lease['session_id'] = session.id

            async def reconcile_probe():
                kw = float(rig.power.state) / 1000
                await external_session_reconciler.reconcile_selected_shared_loadpoint_cycle(
                    rig.hass, rig.entry, read_evac_state=AsyncMock(return_value=SimpleNamespace(
                        charger_type='evac', raw_state=5 if kw else 2, power_kw=kw,
                        is_connected=True, is_charging=bool(kw))))

        if backend == 'sigenergy':
            rig.hass.config_entries = SimpleNamespace(async_get_entry=lambda _: rig.entry)
        await tick()
        assert not headroom.permits()
        assert 'release' not in site.calls
        if outcome in {'idle_no_speculative_award', 'idle_redirects_natural_charge'}:
            assert '_shared_opportunity_request' not in data
            assert [call.args[3] for call in writes.await_args_list if call.args[3] > 0] == [32]
            return
        if outcome in {'production_block', 'below_floor'}:
            writes.assert_not_awaited()
            assert headroom.lease is None
            return
        assert [call.args[3] for call in writes.await_args_list if call.args[3] > 0] == [32]
        assert not rig.runtime['charging_started']  # A transport return is not uptake.
        if outcome in verification_cases:
            from power_sync.automations import shared_opportunity

            def publish_matching_zero():
                opt = data['optimization_coordinator']
                stamped = datetime.now(timezone.utc)
                request = data['_shared_opportunity_request']
                assert request['solar_session'] == rig.runtime['session_id']
                action = SimpleNamespace(timestamp=stamped - timedelta(seconds=20))
                opt._current_schedule = SimpleNamespace(last_updated=stamped, actions=[
                    action, SimpleNamespace(timestamp=stamped+timedelta(minutes=4))])
                opt._get_current_action = lambda: action
                opt._last_ev_charge_schedule_updated = stamped
                opt._last_ev_charge_by_vehicle_w = {'shared_ev_profile_a': [0, 0]}
                opt._adopted_shared_opportunity = {'request': request, 'schedule_updated': stamped}
                monkeypatch.setattr(shared_opportunity, 'update_opportunity_request', lambda *_: (request, False))

            observe(power_w=7680, pv_w=6320, battery_w=-1000, settled_key='commanded_at')
            if check_reporting:
                await reconcile_probe()
                push.assert_not_awaited()
                assert session.pending
                assert await manager.update_session(physical, 7.68, 32, False) is None
            site.seconds = 80
            await tick()
            assert [call.args[3] for call in writes.await_args_list] == [32, 18]
            site.seconds = 110
            observe(power_w=4100, pv_w=5200, battery_w=-600, settled_key='reduced_at', settled_age=14.922)
            await tick()
            assert headroom.lease is not None  # Too early to verify the downrate.
            site.seconds = 141
            assert headroom.trial_is_current()  # A delayed poll still fits the reduced-rate window.
            if outcome == 'stale_draw_after_reduction':
                # No newer measurement: never turn the bounded trial into a
                # verified charge, even with the last known draw still high.
                site.seconds = 170
                await site.timers[-1]['callback']()
                assert headroom.lease is None and 'trial-cleanup' in site.calls
                return
            observe(power_w=4100, pv_w=5200, battery_w=-600, settled_key='reduced_at')
            if outcome == 'fresh_zero_during_trial':
                publish_matching_zero()
                await tick()
                assert headroom.lease is None and 'trial-cleanup' in site.calls
                await manager.end_session(physical, 'diagnostic closed without a charge')
                assert not await manager.get_session_history()
                push.assert_not_awaited()
                return
            await tick()
            assert headroom.lease is None and rig.runtime['charging_started']
            if check_reporting:
                await asyncio.sleep(0)
                push.assert_awaited_once()  # Accepted charging need not survive another reconciliation tick.
                await reconcile_probe()
                await reconcile_probe()
                assert not session.pending
                assert session.total_energy_kwh == 0
                assert push.await_count == 1
                assert push.await_args.kwargs['notification_type'] == 'ev_charge_started'
            assert site.saved and site.saved['load_retry']['last'] == {}
            for timer in site.timers:
                site.seconds += 600
                await timer['callback']()
            # Optimiser still has no applicable plan. Live draw (not a cached
            # amps command) supports the verified rate at 85% under zero export.
            await tick()
            assert [call.args[3] for call in writes.await_args_list] == [32, 18]
            assert rig.runtime['current_amps'] == 18 and 'trial-cleanup' not in site.calls
            if outcome == 'verified_then_zero':
                publish_matching_zero()
                await tick()
            elif outcome == 'verified_then_import':
                # Full loss of available solar, with the EV now supplied by
                # the grid. Existing stop hysteresis already elapsed.
                rig.live.update(grid_power=4100, solar_power=1100)
                rig.runtime['low_surplus_start'] = datetime.now() - timedelta(minutes=10)
                rig.runtime['params']['stop_delay_minutes'] = 0
                await tick()
            if outcome in {'verified_then_zero', 'verified_then_import'}:
                assert [call.args[3] for call in writes.await_args_list][2:] == [0, 0]  # Fenced dispatcher then adapter.
                if backend == 'sigenergy':
                    controller.stop_charging.assert_awaited_once()
                else:
                    assert [call.args[:2] for call in rig.hass.services.async_call.await_args_list].count(
                        ('switch', 'turn_off')) == 1
            return
        if outcome == 'production_curtails_at_write':
            if backend == 'sigenergy':
                controller.start_charging.assert_not_awaited()
            else:
                assert ('switch', 'turn_on') not in [call.args[:2] for call in rig.hass.services.async_call.await_args_list]
            assert 'trial-cleanup' in site.calls
        elif outcome == 'production_curtails_during_trial':
            data['inverter_last_state'] = 'curtailed'
            rig.live['ac_production_curtailed'] = True
            observe(power_w=7680, pv_w=7680, settled_key='commanded_at')
            await tick()
            assert [call.args[3] for call in writes.await_args_list] == [32]
            assert 'trial-cleanup' in site.calls
        elif outcome == 'no_uptake':
            site.seconds = 90
            await site.timers[0]['callback']()
            assert 'trial-cleanup' in site.calls
        elif partly_full:
            observe(power_w=7680, pv_w=6820 if outcome == 'battery_plan_reduced' else 6320,
                    battery_w=-1000, settled_key='commanded_at')
            await tick()
            assert [call.args[3] for call in writes.await_args_list] == [32, 20 if outcome == 'battery_plan_reduced' else 18]
            data['_shared_opportunity_request'] = {'mode': 'solar_surplus', 'generation': 'settled-trial'}
            monkeypatch.setattr(actions, '_shared_opportunity_ceiling_amps', lambda *a: 18)
            monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a, **k: True)
            if outcome == 'battery_plan_reduced':
                monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *_: 1.)
            stored_w = 0 if outcome == 'battery_charge_diverted' else -1000
            observe(power_w=4100, pv_w=4600 - stored_w, battery_w=stored_w, settled_key='reduced_at')
            await tick()
            assert 'trial-cleanup' not in site.calls
            assert writes.await_count == 2
        else:
            from power_sync.optimization.battery_optimizer import BatteryOptimizer
            coordinator = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, _enabled=True,
                _config=SimpleNamespace(interval_minutes=60), _schedule_settings_reoptimization=Mock(),
                _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
            data['optimization_coordinator'] = coordinator
            observe(power_w=7680, pv_w=5320, settled_key='commanded_at')
            if outcome == 'settled_solar':
                site.seconds = 80  # Reduced load can't settle before the 90s pulse timeout.
            await tick()
            assert [call.args[3] for call in writes.await_args_list] == [32, 18]
            assert headroom.lease is not None
            if outcome == 'settled_solar':
                site.seconds = 90
                await site.timers[0]['callback']()
                assert headroom.lease is not None and 'trial-cleanup' not in site.calls
            request = data['_shared_opportunity_request']
            assert request['mode'] == 'solar_surplus' and not request['allow_grid'] and not request['allow_battery']
            stamped = request['decided_at']
            timestamps = [stamped - timedelta(seconds=1) + timedelta(hours=i) for i in range(8)]
            plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
            coordinator._pending_ev_charge_plan = plans
            solver = BatteryOptimizer(capacity_wh=40000, max_charge_w=10000, max_discharge_w=10000,
                max_grid_import_w=10000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
            result = solver.optimize(import_prices=[.16]*8, export_prices=[.03]*8,
                solar_forecast=[6.]+[0.]*7, load_forecast=[.5]*8, current_soc=1.,
                schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
            coordinator._current_schedule = result.schedule
            coordinator._get_current_action = lambda: result.schedule.actions[0]
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            assert coordinator._adopted_shared_opportunity['request'] is request
            if outcome.endswith('_price_refresh'):
                data['amber_prices']['import_cents'] = {
                    'positive_price_refresh': 9.99, 'free_price_refresh': 0,
                    'negative_price_refresh': -5, 'unknown_price_refresh': None,
                    'unapproved_price_refresh': 9.99,
                }[outcome]
                # A tariff refresh and missing adoption cannot invalidate
                # the measured, already drawing standalone Solar rate.
                coordinator._adopted_shared_opportunity = None
                observe(power_w=4100, pv_w=4600, settled_key='reduced_at')
                await tick()
                assert headroom.lease is None
                assert 'trial-cleanup' not in site.calls
                assert writes.await_count == 2
                assert '_opportunity_generation' not in rig.runtime['params']
                site.seconds = 600
                for timer in site.timers:
                    await timer['callback']()
                assert 'trial-cleanup' not in site.calls
                return
            observe(power_w=4100, pv_w=5100, settled_key='reduced_at')
            await tick()
            assert rig.runtime['_solar_discovery_verified_session'] == rig.runtime['session_id']
            assert rig.runtime['charging_started']
            assert writes.await_count == 2
            if backend == 'sigenergy':
                assert [call.args[0] for call in controller.set_charging_amps.await_args_list] == [32, 18]
                controller.start_charging.assert_awaited_once()
                controller.stop_charging.assert_not_awaited()
            else:
                assert [call.args[:2] for call in rig.hass.services.async_call.await_args_list] == [
                    ('number', 'set_value'), ('switch', 'turn_on'), ('number', 'set_value')]
            assert 'trial-cleanup' not in site.calls
        assert headroom.lease is None
        assert 'release' not in site.calls
        assert 'reapply-and-readback' not in site.calls
    asyncio.run(scenario())


@pytest.mark.parametrize('next_target, reported', [(6, '6'), (6, '32'), (8, '6'), (32, '6'), (None, '6')])
@pytest.mark.parametrize('service_timeout', [False, True])
def test_sigenergy_ess_active_rate_only_advances_on_device_report(rig, monkeypatch, next_target, reported, service_timeout):
    current_id = 'number.shared_ev_amps'
    current = SimpleNamespace(state='unavailable', attributes={'min': 6, 'max': 32, 'step': 1},
                              last_reported=datetime.now(timezone.utc) - timedelta(seconds=30))
    get = rig.hass.states.get
    rig.hass.states.get = lambda key: current if key == current_id else get(key)
    import homeassistant.helpers as helpers
    register = SimpleNamespace(platform='sigen', unique_id='fixture_ac_charger_output_current')
    monkeypatch.setattr(helpers, 'entity_registry', SimpleNamespace(async_get=lambda hass:
        SimpleNamespace(async_get=lambda entity_id: register if entity_id == current_id else None)), raising=False)
    rig.runtime.update(current_amps=32, target_amps=32)
    rig.power.state = '6800'
    rig.live.update(battery_soc=85, battery_power=0, grid_power=-2000, solar_power=8800, load_power=6800)
    ceiling = SimpleNamespace(amps=6)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: ceiling.amps * 0.240)
    if service_timeout:
        rig.hass.services.async_call.side_effect = TimeoutError('no acknowledgement')

    async def scenario():
        await rig.tick()
        assert rig.hass.services.async_call.await_count == 0
        assert rig.runtime['current_amps'] == 32
        current.state = '32'
        current.last_reported = datetime.now(timezone.utc)
        await rig.tick()
        assert rig.runtime['current_amps'] == 32
        # A cached value or attribute refresh is not current-limit confirmation.
        current.state = '6'
        current.last_updated = datetime.now(timezone.utc)
        await rig.tick()
        assert rig.runtime['current_amps'] == 32
        assert rig.runtime['target_amps'] == 32
        assert rig.hass.services.async_call.await_count == 1
        current.state = reported
        current.last_reported = datetime.now(timezone.utc)
        if next_target is None:
            rig.hass.states.get('sensor.connected_vehicle').state = 'tesla'
        else:
            ceiling.amps = next_target
        await rig.tick()
        confirmed = next_target == 6 and reported == '6'
        assert rig.runtime['current_amps'] == (6 if confirmed else 32)
        calls = [call.args for call in rig.hass.services.async_call.await_args_list]
        assert calls == [('number', 'set_value', {'entity_id': current_id, 'value': 6})] + (
            [('number', 'set_value', {'entity_id': current_id, 'value': next_target})]
            if next_target is not None and not confirmed else []
        )

    asyncio.run(scenario())


@pytest.mark.parametrize('source', ['paired_native', 'physical_snapshot', 'unavailable', 'stale'])
def test_native_evac_rate_ceiling_does_not_charge_it_for_other_ev_power(rig, monkeypatch, source):
    physical = 'sigenergy_charger'
    rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='price_level_opportunity',
                                 extra={'active_profile_id': 'shared_ev_profile_a'})
    actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
    rig.runtime['params'].update(charger_type='sigenergy', sigenergy_charger_type='evac', vehicle_id=physical,
                                 owner_mode='price_level_opportunity', dynamic_mode='battery_target',
                                 voltage=230, phases=1, reserve_battery_charge=False)
    rig.runtime.update(current_amps=32, target_amps=32)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=1000, solar_power=16500,
                    load_power=17500, ev_power=13940)
    now = datetime.now(timezone.utc)
    if source == 'paired_native':
        rig.live.update(evac_site_observed_at=now, evac_plant_observed_at=now, evac_power_at_site_sample=6970)
    elif source in {'physical_snapshot', 'stale'}:
        from power_sync.ev_load import EvLoadObservation, ObservedEvLoadSnapshot, EvLoadQuality

        own_at = now if source == 'physical_snapshot' else now - timedelta(minutes=3)
        # Exaggerate the owned meter for the positive control: it must drive
        # a reduction when current, but not when stale. The other load never does.
        own = EvLoadObservation('sigenergy:evac', 'meter', 7.82, own_at)
        other = EvLoadObservation('generic:sensor.second_ev', 'other', 6.12, now)
        rig.hass.data['power_sync'][rig.entry.entry_id]['observed_ev_load_snapshot'] = (
            ObservedEvLoadSnapshot(13.94, (own, other), now, EvLoadQuality.COMPLETE)
        )
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 7.36)
    limit = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, '_set_vehicle_amps', limit)
    for _ in range(3):
        asyncio.run(actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, physical))
    if source == 'physical_snapshot':
        assert [call.args[3] for call in limit.await_args_list] == [30, 30, 30]
    else:
        limit.assert_not_awaited()
    assert rig.runtime['current_amps'] == 32


@pytest.mark.parametrize('confirmed_amps', [None, 6])
@pytest.mark.parametrize('mode', ['solar_surplus', 'smart_schedule'])
def test_native_evac_active_reduction_uses_readback_without_start_or_stop(rig, monkeypatch, confirmed_amps, mode):
    physical = 'sigenergy_charger'
    rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
        'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
        'sigenergy_charger_host': 'charger.invalid', 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode=mode,
                                 extra={'active_profile_id': 'shared_ev_profile_a'})
    actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
    rig.runtime['params'].update(charger_type='sigenergy', sigenergy_charger_type='evac', vehicle_id=physical,
                                 owner_mode=mode)
    rig.runtime.update(current_amps=32, target_amps=32)
    rig.live.update(battery_soc=85, battery_power=0, grid_power=-2000, solar_power=8800, load_power=6800)
    monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=6.8))
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 1.44)
    controller = SimpleNamespace(set_verified_evac_charging_amps=AsyncMock(return_value=confirmed_amps),
                                 read_evac_charging_amps=AsyncMock(return_value=6),
                                 set_charging_amps=AsyncMock(return_value=True),
                                 start_charging=AsyncMock(return_value=True),
                                 stop_charging=AsyncMock(return_value=True), disconnect=AsyncMock())
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
    tick = actions._dynamic_ev_update_surplus
    if mode == 'smart_schedule':
        get = rig.hass.states.get
        rig.hass.states.get = lambda key: SimpleNamespace(state='50') if key == 'sensor.tank_soc' else get(key)
        rig.runtime['params'].update(dynamic_mode='battery_target', target_battery_charge_kw=0)
        monkeypatch.setattr(actions, '_smart_paid_grid_share', lambda *_: (1.44, 0, 0))
        tick = actions._dynamic_ev_update
    asyncio.run(tick(rig.hass, rig.entry, rig.entry.entry_id, physical))
    controller.set_verified_evac_charging_amps.assert_awaited_once_with(6)
    controller.set_charging_amps.assert_not_awaited()
    controller.start_charging.assert_not_awaited()
    controller.stop_charging.assert_not_awaited()
    assert rig.runtime['current_amps'] == (confirmed_amps or 32)
    if confirmed_amps is None:
        asyncio.run(tick(rig.hass, rig.entry, rig.entry.entry_id, physical))
        controller.read_evac_charging_amps.assert_awaited_once()
        controller.set_verified_evac_charging_amps.assert_awaited_once()
        assert rig.runtime['current_amps'] == 6


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('running, soc, export_price', [
    (True, None, 0), (False, None, 0), (True, 0, 0), (True, None, 50),
])
def test_unknown_home_battery_only_defers_new_solar_charge(rig, monkeypatch, backend, running, soc, export_price):
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    if backend == 'sigenergy':
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=1.4 if running else 0))
    rig.runtime['params'].update(charger_type=backend, vehicle_id=physical, max_export_price_cents=10)
    rig.runtime.update(charging_started=running, current_amps=6 if running else 0, target_amps=6 if running else 0)
    rig.power.state = '1400' if running else '0'
    rig.live.update(battery_soc=soc, solar_power=5200, grid_power=-3500, load_power=1700)
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: export_price)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 2.4)
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', write)
    asyncio.run(actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical))
    rates = [call.args[3] for call in write.await_args_list]
    if soc == 0 or export_price == 50:
        assert rates == [0]
    elif running:
        assert rates == [10]  # The live surplus permits more, but the adopted limit does not.
        assert not rig.runtime.get('paused')
        assert 'Battery: unknown' in rig.runtime['reason']
    else:
        assert rates == []
        assert rig.runtime['paused_reason'] == 'Waiting for the home battery level (currently unknown)'


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('gap', ['export_price', 'ev_soc'])
@pytest.mark.parametrize('adopted_zero', [False, True])
def test_solar_continuation_gap_never_dispatches_positive_and_expires(rig, monkeypatch, backend, gap, adopted_zero):
    from importlib import import_module

    stale_data = import_module('power_sync.automations.stale_data')
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(stale_data, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    if backend == 'sigenergy':
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=1.4))
    rig.hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    rig.runtime['params'].update(charger_type=backend, vehicle_id=physical, max_export_price_cents=10)
    rig.live.update(battery_soc=85, solar_power=5200, grid_power=-3500, load_power=1700)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['auto_schedule_executor'] = SimpleNamespace(enabled_target_soc=lambda _: 80)
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', read)
    price = SimpleNamespace(value=3)
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: price.value)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 1.44)
    write = AsyncMock(return_value=True)
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', write)
    monkeypatch.setattr(actions, '_action_stop_ev_charging_dynamic', stop)

    async def tick():
        await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def scenario():
        await tick()
        if gap == 'export_price':
            price.value = None
        else:
            read.return_value = 'EV battery level unavailable for Solar Surplus ceiling 80%'
        monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 3.6)
        await tick()
        stop.assert_not_awaited()
        write.assert_not_awaited()
        assert '15 min' in rig.runtime['reason']
        if adopted_zero:
            monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 0)
            await tick()
            assert [call.args[3] for call in write.await_args_list] == [0]
            return
        clock.now += stale_data.STALE_DATA_GRACE_SECONDS
        await tick()
        if gap == 'export_price':
            assert [call.args[3] for call in write.await_args_list] == [0]
            assert rig.runtime['paused_by_export_price']
        else:
            stop.assert_awaited_once()
            assert stop.await_args is not None
            assert stop.await_args.args[2]['_expected_solar_stop_lease'] is ownership.get_ev_ownership(
                rig.hass, rig.entry, physical,
            )[1]

    asyncio.run(scenario())


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('teardown', [False, True])
@pytest.mark.parametrize('load_only', [False, True])
def test_headroom_shared_stop_records_receipt_and_releases_after_observation(rig, monkeypatch, backend, restart, teardown, load_only):
    from power_sync.solar_ev_headroom import SolarEVHeadroom, candidate_token
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    if backend == 'sigenergy':
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        rig.runtime['params']['charger_type'] = 'sigenergy'
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        class Controller:
            async def connect(self): return True
            async def stop_charging(self): return self._shared_write_authorized()
            async def disconnect(self): pass
            _read_input_registers = AsyncMock(return_value=None)
        controller = Controller()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
    async def scenario():
        store = rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store']
        clock = datetime.now(timezone.utc)
        state = rig.runtime
        candidate = (physical, state, candidate_token(state))
        async def persist(record):
            from power_sync.automations.shared_stop_storage import save_headroom
            await save_headroom(store, rig.entry.entry_id, record)
        import ast
        source = (__import__('pathlib').Path(__file__).parents[1] /
                  'custom_components/power_sync/__init__.py').read_text()
        callback = next(n for n in ast.walk(ast.parse(source))
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == '_abort_headroom_trial')
        scope = {'__package__': 'power_sync', 'hass': rig.hass, 'entry': rig.entry,
                 '_headroom_current': lambda: True, '_is_monitoring_mode': lambda: False,
                 'candidate_token': candidate_token, 'dt_util': SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc))}
        exec(compile(ast.Module(body=[callback], type_ignores=[]), '<headroom-callback>', 'exec'), scope)
        async def abort(lease):
            return await scope['_abort_headroom_trial'](lease)
        reconcile = AsyncMock(return_value=True)
        async def eligible(c): return c is candidate
        runtime = SolarEVHeadroom(identity=['site'], saved=None, persist=persist,
            eligible=eligible, reconcile=reconcile, abort=abort,
            schedule=lambda *args: lambda: None, current=lambda: True, utcnow=lambda: clock)
        scope['headroom_runtime'] = runtime
        runtime.receipt = lambda saved: (store._data['solar_ev_headroom_recovery'][rig.entry.entry_id]
            .get('ev_abort_verified') == saved.get('ev_abort_id'))
        status = {'battery_soc':100, 'solar_power':1000, 'grid_power':0,
                  'battery_power':0, 'native_zero_export':True, 'site_observed_at':clock}
        rig.hass.data['power_sync'][rig.entry.entry_id]['solar_ev_headroom'] = runtime
        assert await runtime.request(candidate, status, load_only=load_only)
        assert runtime.permits() != load_only
        assert await runtime.command_started(candidate)
        if teardown:
            assert await actions._action_stop_ev_charging_dynamic(rig.hass, rig.entry, {
                'vehicle_id': physical, 'stop_charging': True, '_expected_state': state,
                'active_logical_vehicle_id': 'shared_ev_profile_a', 'owner_mode': 'solar_surplus',
            }) is False  # Request alone cannot retire the original owner's trial.
        await runtime.close()
        assert runtime.saved['pending']
        pending = state['pending_stop']
        assert pending['record']['headroom_abort_id'] == runtime.saved['ev_abort_id']
        original_commands = rig.hass.services.async_call.await_count
        await runtime.recover()
        assert rig.hass.services.async_call.await_count == original_commands
        if restart:
            import copy
            rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store'] = store = Store(copy.deepcopy(store.saved))
            actions._dynamic_ev_state.clear()
            ownership.release_ev_ownership(rig.hass, rig.entry, physical, command='stop', success=True)
            await actions.async_load_pending_shared_stops(rig.hass, rig.entry)
            state = actions._dynamic_ev_state[rig.entry.entry_id][physical]
            pending = state['pending_stop']
            runtime = SolarEVHeadroom(identity=['site'],
                saved=store._data['solar_ev_headroom_recovery'][rig.entry.entry_id],
                persist=persist, eligible=eligible, reconcile=reconcile, abort=abort,
                schedule=lambda *args: lambda: None, current=lambda: True, utcnow=lambda: clock)
            scope['headroom_runtime'] = runtime
            runtime.receipt = lambda saved: (store._data['solar_ev_headroom_recovery'][rig.entry.entry_id]
                .get('ev_abort_verified') == saved.get('ev_abort_id'))
            await runtime.recover()
            assert runtime.saved['pending']
            assert rig.hass.services.async_call.await_count == original_commands
        rig.power.state = '0'
        rig.power.last_reported = (datetime.fromisoformat(pending['record']['dispatch_at']) if restart
                                   else pending['dispatch_at'])
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        assert state.get('pending_stop') is pending
        rig.power.last_reported = datetime.now(timezone.utc)
        if backend == 'sigenergy':
            controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        if restart or teardown:
            assert physical not in actions._dynamic_ev_state.get(rig.entry.entry_id, {})
        else:
            assert not state.get('pending_stop')
        assert store.saved['solar_ev_headroom_recovery'][rig.entry.entry_id]['ev_abort_verified'] == runtime.saved['ev_abort_id']
        await runtime.recover()
        assert not runtime.saved['pending']
        if load_only:
            reconcile.assert_not_awaited()
    asyncio.run(scenario())


def test_live_solar_surplus_enters_optimizer_even_when_old_window_was_zero(rig, monkeypatch):
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    store = rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store']
    store._data['solar_surplus_config'] = {'enabled': True, 'min_battery_soc': 50,
        'household_buffer_kw': 0.5, 'sustained_surplus_minutes': 2}
    coordinator = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    rig.hass.data['power_sync'][rig.entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 0.0)
    asyncio.run(rig.tick())
    request = rig.hass.data['power_sync'][rig.entry.entry_id]['_shared_opportunity_request']
    assert request['profile'] == 'shared_ev_profile_a'
    assert request['mode'] == 'solar_surplus'
    assert request['allow_grid'] is False
    assert request['allow_battery'] is False
    assert request['power_kw'] >= request['min_power_kw']
    coordinator._schedule_settings_reoptimization.assert_called_once()
    rig.live['battery_soc'] = 10
    asyncio.run(rig.tick())
    assert '_shared_opportunity_request' not in rig.hass.data['power_sync'][rig.entry.entry_id]
    assert coordinator._schedule_settings_reoptimization.call_count == 2


@pytest.mark.parametrize('backend, physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('mode, export_w, expected_amps', [
    ('manual_solar_surplus', 3840, 16),
    ('manual_solar_surplus', 0, 0),
    ('smart_schedule_solar_surplus', 3840, 0),
])
def test_timed_solar_uses_live_surplus_with_a_future_smart_allocation(
    rig, monkeypatch, backend, physical, mode, export_w, expected_amps,
):
    now = datetime.now(timezone.utc)
    profile = 'shared_ev_profile_a'
    params = rig.runtime['params']
    params.update(charger_type=backend, vehicle_id=physical, owner_mode=mode,
                  duration_minutes=30, voltage=240, phases=1, household_buffer_kw=0,
                  notify_on_start=False)
    ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
    if backend == 'sigenergy':
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=0))
    actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode=mode,
                                 extra={'active_profile_id': profile})
    rig.power.state = '0'
    rig.live.update(battery_soc=90, solar_power=export_w + 660, grid_power=-export_w, load_power=660)
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False,
                       high_surplus_start=datetime.now() - timedelta(minutes=4))
    current = SimpleNamespace(timestamp=now)
    future = SimpleNamespace(timestamp=now + timedelta(minutes=5))
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data.update(
        auto_schedule_executor=SimpleNamespace(_settings={profile: SimpleNamespace(enabled=True)}),
        optimization_coordinator=SimpleNamespace(_enabled=True, _get_current_action=lambda: current,
            _current_schedule=SimpleNamespace(last_updated=now, actions=[current, future]),
            _last_ev_charge_schedule_updated=now, _last_ev_charge_by_vehicle_w={profile: [0, 3840]}),
    )
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now, raising=False)
    assert actions._optimizer_planned_ev_charge_kw(rig.hass, rig.entry, physical, params) == 0.0
    start = AsyncMock(return_value=True)
    set_amps = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_action_start_ev_charging', start)
    monkeypatch.setattr(actions, '_set_vehicle_amps', set_amps)

    asyncio.run(actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical))

    if expected_amps:
        start.assert_awaited_once()
        assert set_amps.await_args.args[2:4] == (physical, expected_amps)
    else:
        start.assert_not_awaited()
        set_amps.assert_not_awaited()
    assert data['optimization_coordinator']._last_ev_charge_by_vehicle_w == {profile: [0, 3840]}
    assert '_shared_opportunity_request' not in data


@pytest.fixture
def joint_solar_solver_method():
    # Import the optimizer harness before the charger rig loads its planner.
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    return _extract_coordinator_method


@pytest.mark.parametrize('loss_kw', [0.0, 0.12])
def test_solar_without_smart_adopts_real_solver_before_charger_start(joint_solar_solver_method, rig, monkeypatch, loss_kw):
    from test_battery_export_allowed_slots import _isolated_optimizer_module
    switch = rig.hass.states.get('switch.shared_ev')
    switch.state = 'off'

    async def hardware(domain, service, _payload, **_):
        if (domain, service) == ('switch', 'turn_on'):
            switch.state = 'on'
            rig.power.state, rig.power.last_reported = '1400', datetime.now(timezone.utc)

    rig.hass.services.async_call.side_effect = hardware
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.power.state = '0'
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 0,
        'max_export_price_cents': 10}
    rig.runtime['params']['max_export_price_cents'] = 10
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
    now = datetime.now(timezone.utc)
    coordinator = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, _enabled=True,
        _schedule_settings_reoptimization=Mock(),
        _config=SimpleNamespace(interval_minutes=60, battery_capacity_wh=14500, backup_reserve=.10),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    with _isolated_optimizer_module() as opt_module:
        owner = opt_module.OptimizationCoordinator
        parameters = opt_module.ResolvedOptimizerParameters.legacy(.92)
    coordinator._hardware_reserve_ratio = owner._hardware_reserve_ratio.__get__(coordinator)
    coordinator._merge_export_protection_floors = owner._merge_export_protection_floors
    data['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    start = AsyncMock(wraps=actions._set_vehicle_amps)
    monkeypatch.setattr(actions, '_set_vehicle_amps', start)
    async def scenario():
        await rig.tick()
        request = data['_shared_opportunity_request']
        assert request['mode'] == 'solar_surplus'
        start.assert_not_awaited()
        timestamps = [now + timedelta(hours=i) for i in range(14)]
        plans = joint_solar_solver_method('_merge_shared_opportunity')(coordinator, None, timestamps)
        coordinator._pending_ev_charge_plan = plans
        optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=14500, max_charge_w=14700, max_discharge_w=5000,
            max_grid_import_w=5000, backup_reserve=.10, hardware_reserve=.10,
            efficiency=.92, interval_minutes=60, horizon_hours=14, terminal_weight=0.)
        coordinator._optimizer = optimizer
        solar = [6.] + [0.] * 11 + [4.] * 2
        load = [.5] + [.25] * 13
        imports = [.08] + [.45] * 11 + [.08] * 2
        exports = [.05, .35, .35] + [.02] * 11
        allowed = [False, True, True] + [False] * 11
        async def solve(_, *, export_reserve_floor=None):
            result = optimizer.optimize(import_prices=imports, export_prices=exports,
                solar_forecast=solar, load_forecast=load, current_soc=1.,
                schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans,
                allow_battery_export=allowed, export_reserve_floor=export_reserve_floor)
            assert result.feasible and result.solver_used == 'highs', result.lp_stats
            return result
        def render(result, reserve):
            return optimizer.reconcile_result_with_schedule(
                result, result.schedule, load=load, solar=solar, import_prices=imports,
                export_prices=exports, optimizer_reserve=reserve, initial_soc=1.,
            ), []
        reference = await solve(.10)
        result = reference
        profile = 'shared_ev_profile_a'
        if loss_kw:
            def changed_source(candidate, reserve):
                candidate, windows = render(candidate, reserve)
                source = candidate.ev_source_by_vehicle_w[profile]
                source['solar'][0] -= 1000.0
                source['grid'][0] += 1000.0
                return candidate, windows
            inputs = dict(home_w=[500.] + [250.] * 13, solar_kw=solar, export_allowed=allowed)
            rejected, guard = await owner._plan_idle_loss_export_reserve(
                coordinator, reference, solve, changed_source, parameters, loss_kw, **inputs,
            )
            assert rejected is reference and not guard
            result, floors = await owner._plan_idle_loss_export_reserve(
                coordinator, reference, solve, render, parameters, loss_kw, **inputs,
            )
            assert floors and 0 < sum(result.battery_to_grid_w) < sum(reference.battery_to_grid_w)
        joint_solar_solver_method('_adopt_solved_ev_series')(coordinator, result)
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[0]
        slot = actions._optimizer_ev_slot(rig.hass, rig.entry, 'generic_ev', rig.runtime['params'])
        assert slot is not None and slot[1:3] == (profile, 0)
        sources = coordinator._last_ev_source_by_vehicle_w[profile]
        assert tuple(sources[key][0] for key in ('grid', 'solar', 'battery')) == pytest.approx(
            (0., reference.ev_charge_by_vehicle_w[profile][0], 0.), abs=.2,
        )
        assert slot[3] == pytest.approx(5.0) and sources['solar'][0] == pytest.approx(5000.0)
        # A new schedule stamp cannot borrow an older positive EV allocation.
        coordinator._current_schedule = replace(result.schedule, last_updated=result.schedule.last_updated + timedelta(seconds=1))
        assert actions._optimizer_ev_slot(rig.hass, rig.entry, 'generic_ev', rig.runtime['params']) is None
        await rig.tick()
        start.assert_not_awaited()
        assert not rig.hass.services.async_call.await_args_list
        coordinator._current_schedule = result.schedule
        await rig.tick()
        await rig.tick()  # First eligible tick initializes the Solar sustain timer.
        start.assert_awaited_once()
        command = start.await_args
        assert command is not None and command.args[2:4] == ('generic_ev', 19)
        calls = [call.args for call in rig.hass.services.async_call.await_args_list]
        assert [call[:2] for call in calls[:2]] == [('number', 'set_value'), ('switch', 'turn_on')]
        assert calls[0][2]['value'] == 19
    asyncio.run(scenario())


def test_solar_export_limit_blocks_opportunity_before_real_optimizer(rig, monkeypatch):
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'min_battery_soc': 50, 'max_export_price_cents': 10}
    rig.runtime['params']['max_export_price_cents'] = 10
    coordinator = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, _enabled=True,
        _schedule_settings_reoptimization=Mock())
    data['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 20)
    asyncio.run(rig.tick())
    assert '_shared_opportunity_request' not in data
    timestamps = [datetime.now(timezone.utc) + timedelta(hours=i) for i in range(8)]
    assert _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps) is None


def test_solar_opportunity_survives_transient_low_surplus_stop_delay(rig, monkeypatch):
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'min_battery_soc': 50, 'stop_delay_minutes': 3}
    coordinator = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    rig.hass.data['power_sync'][rig.entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 4.0)
    monkeypatch.setattr(actions, '_set_vehicle_amps', AsyncMock(return_value=True))
    asyncio.run(rig.tick())
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    request = entry['_shared_opportunity_request']
    rig.live['grid_power'] = 5000
    asyncio.run(rig.tick())
    assert entry['_shared_opportunity_request'] is request
    coordinator._schedule_settings_reoptimization.assert_called_once()


def test_solar_new_request_does_not_consume_unrelated_old_positive_directive(rig, monkeypatch):
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.power.state = '0'
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False)
    rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 0}
    coordinator = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    rig.hass.data['power_sync'][rig.entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 4.0)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_action_start_ev_charging', start)
    asyncio.run(rig.tick())
    asyncio.run(rig.tick())
    start.assert_not_awaited()
    assert rig.runtime['target_amps'] == 0


def test_solar_tick_does_not_overwrite_fresh_price_handover_candidate(rig, monkeypatch):
    from power_sync.automations.shared_opportunity import update_opportunity_request
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    entry['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'min_battery_soc': 50}
    entry['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 4.0)
    monkeypatch.setattr(actions, '_set_vehicle_amps', AsyncMock(return_value=True))
    entry['amber_prices'] = {'import_cents': 8}
    request, _ = update_opportunity_request(entry, {'mode': 'price_level_recovery',
        'profile': 'shared_ev_profile_a', 'solar_arbitrated': True,
        'price_cents': 8, 'selection_changed': selector.last_changed,
        'price_config': {}, 'solar_config': dict(entry['automation_store']._data['solar_surplus_config'])}, datetime.now(timezone.utc))
    asyncio.run(rig.tick())
    assert entry['_shared_opportunity_request'] is request
    entry['optimization_coordinator']._schedule_settings_reoptimization.assert_not_called()


def test_idle_solar_does_not_use_a_price_successor_directive(rig, monkeypatch):
    from power_sync.automations.shared_opportunity import update_opportunity_request
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.power.state = '0'
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False)
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    entry['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'min_battery_soc': 50,
        'sustained_surplus_minutes': 0}
    entry['amber_prices'] = {'import_cents': 8}
    entry['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 4.0)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_action_start_ev_charging', start)
    update_opportunity_request(entry, {'mode': 'price_level_recovery', 'profile': 'shared_ev_profile_a',
        'solar_arbitrated': True, 'price_cents': 8, 'selection_changed': selector.last_changed,
        'price_config': {}, 'solar_config': dict(entry['automation_store']._data['solar_surplus_config'])}, datetime.now(timezone.utc))
    asyncio.run(rig.tick())
    asyncio.run(rig.tick())
    start.assert_not_awaited()


@pytest.mark.parametrize('fresh_sample', [True, False])
@pytest.mark.parametrize('idle_seconds', [None, 30, 240])
def test_solar_successor_reuses_only_fresh_sustained_surplus_evidence(rig, monkeypatch, fresh_sample, idle_seconds):
    _report_generic_on_positive_service(rig)
    from power_sync.automations.shared_opportunity import update_opportunity_request
    import time
    selector = rig.hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=10)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.power.state = '0'
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False)
    if idle_seconds is not None:
        _, lease = ownership.get_ev_ownership(rig.hass, rig.entry, 'generic_ev')
        rig.runtime['_shared_confirmed_pause'] = (
            datetime.now(timezone.utc) - timedelta(seconds=idle_seconds), lease, rig.runtime['session_id'],
        )
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    entry['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'min_battery_soc': 50,
        'sustained_surplus_minutes': 3}
    entry['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc), raising=False)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 4.0)
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', start)
    request, _ = update_opportunity_request(entry, {'mode': 'solar_surplus', 'profile': 'shared_ev_profile_a'}, datetime.now(timezone.utc))
    rig.runtime['params']['_opportunity_generation'] = request['generation']
    entry['_shared_solar_boundary'] = {'profile': 'shared_ev_profile_a', 'selection_changed': selector.last_changed,
        'eligible': True, 'above': time.monotonic() - 181,
        'observed_at': time.monotonic() - (30 if fresh_sample else 120)}
    asyncio.run(rig.tick())
    assert start.await_count == int(fresh_sample and idle_seconds != 30)


def test_real_solar_policy_to_solver_and_guarded_rate(rig, monkeypatch):
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    now = datetime.now(timezone.utc)
    rig.hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    rig.live.update(battery_soc=90, battery_power=0, grid_power=-5000, load_power=1000)
    rig.power.state = '0'
    rig.runtime.update(current_amps=0, target_amps=0, charging_started=False)
    entry = rig.hass.data['power_sync'][rig.entry.entry_id]
    entry['automation_store']._data['solar_surplus_config'] = {
        'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 0}
    coordinator = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, _enabled=True,
        _schedule_settings_reoptimization=Mock(), _config=SimpleNamespace(interval_minutes=60),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    entry['optimization_coordinator'] = coordinator
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now, raising=False)
    start = AsyncMock(wraps=actions._set_vehicle_amps)
    monkeypatch.setattr(actions, '_set_vehicle_amps', start)
    asyncio.run(rig.tick())
    start.assert_not_awaited()
    request = entry['_shared_opportunity_request']
    timestamps = [now + timedelta(hours=i) for i in range(8)]
    plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
    coordinator._pending_ev_charge_plan = plans
    optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
        capacity_wh=40000, max_charge_w=14700, max_discharge_w=10000,
        max_grid_import_w=5000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(import_prices=[.2]*8, export_prices=[.05]*8,
        solar_forecast=[6.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
        schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
    _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request
    coordinator._current_schedule = result.schedule
    coordinator._get_current_action = lambda: result.schedule.actions[0]

    _report_generic_on_positive_service(rig)
    asyncio.run(rig.tick())
    asyncio.run(rig.tick())
    start.assert_awaited_once()
    assert rig.runtime['target_amps'] >= 6


def test_floor_pause_records_intent_before_dispatch(rig):
    events = []
    class Recorder:
        def emit(self, stream, event):
            events.append((stream, event))
            return True
    rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = Recorder()
    asyncio.run(rig.tick())
    pauses = [e for stream, e in events if stream == 'ev' and e.get('event') == 'shared_pause_requested']
    assert pauses and pauses[0]['requested_amps'] == 0
    assert pauses[0]['owner_mode'] == 'solar_surplus'
    decisions = [e for stream, e in events if stream == 'ev' and e.get('event') == 'solar_battery_floor']
    assert decisions[0]['battery_soc'] == 20
    assert decisions[0]['min_battery_soc'] == 50
    assert decisions[0]['pause_battery_soc'] == 40
    assert decisions[0]['reason'] == 'battery_below_pause_floor'
    outcomes = [e for stream, e in events if stream == 'ev' and e.get('event') == 'dynamic_stop_result']
    assert outcomes and outcomes[0]['outcome'] in {'returned_true', 'not_confirmed'}
    assert rig.hass.services.async_call.await_count == 1


def test_floor_pause_persists_thresholds_and_cause(rig, tmp_path):
    import importlib.util, json
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('floor_writer_test', Path(__file__).resolve().parents[1] / 'custom_components/power_sync/decision_diagnostics.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = writer
        await rig.tick()
        await writer.close()
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    decision = next(e for e in rows if e['event'] == 'solar_battery_floor')
    assert (decision['battery_soc'], decision['min_battery_soc'], decision['pause_battery_soc']) == (20, 50, 40)
    assert decision['reason'] == 'battery_below_pause_floor'
    stop_result = next(e for e in rows if e['event'] == 'dynamic_stop_result')
    assert stop_result['outcome'] in {'returned_true', 'not_confirmed'}
    assert stop_result['runtime_pause'] is True
    assert decision['trace_id'] == stop_result['trace_id']


def test_battery_target_decision_records_inputs_and_rate(rig, monkeypatch):
    events = []
    class Recorder:
        def emit(self, stream, event):
            events.append((stream, event))
            return True
    rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = Recorder()
    rig.runtime['params']['dynamic_mode'] = 'battery_target'
    rig.runtime['params']['owner_mode'] = 'smart_schedule'
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=12.5))
    monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *a: 10.0)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a: None)
    monkeypatch.setattr(actions, '_set_vehicle_amps', AsyncMock(return_value=True))
    asyncio.run(actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, 'generic_ev'))
    decisions = [e for stream, e in events if stream == 'ev' and e.get('event') == 'battery_target_decision']
    assert decisions and decisions[0]['grid_limit_kw'] == 12.5
    assert decisions[0]['battery_target_kw'] == 10.0
    assert 'requested_amps' in decisions[0]


def test_battery_target_tick_persists_actual_operands(rig, monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/decision_diagnostics.py'
    spec = importlib.util.spec_from_file_location('diagnostic_writer_integration', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rig.runtime['params']['dynamic_mode'] = 'battery_target'
    rig.runtime['params']['owner_mode'] = 'smart_schedule'
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=12.5))
    monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *a: 10.0)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a: None)
    monkeypatch.setattr(actions, '_set_vehicle_amps', AsyncMock(return_value=True))
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = writer
        await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, 'generic_ev')
        await writer.close()
    asyncio.run(run())
    import json
    records = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    decision = next(e for e in records if e['event'] == 'battery_target_decision')
    assert decision['grid_limit_kw'] == 12.5
    assert decision['battery_target_kw'] == 10.0
    assert decision['planned_ev_kw'] is None


def test_solar_zero_rate_records_optimizer_ceiling(rig, monkeypatch):
    events = []
    class Observer:
        def emit(self, stream, event):
            events.append(event)
    rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = Observer()
    rig.live['battery_soc'] = 80
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a: 0.0)
    asyncio.run(rig.tick())
    decision = next(event for event in events if event.get('event') == 'solar_rate_decision')
    assert decision['reason'] == 'optimizer_zero'
    assert decision['planned_ev_kw'] == 0
    assert decision['current_amps'] == 6 and decision['requested_amps'] == 0


def test_solar_zero_rate_persisted(rig, monkeypatch, tmp_path):
    import importlib.util, json
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('solar_writer_test', Path(__file__).resolve().parents[1] / 'custom_components/power_sync/decision_diagnostics.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rig.live['battery_soc'] = 80
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a: 0.0)
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = writer
        await rig.tick()
        await writer.close()
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    event = next(e for e in rows if e['event'] == 'solar_rate_decision')
    assert event['reason'] == 'optimizer_zero'
    assert event['planned_ev_kw'] == 0 and event['requested_amps'] == 0
    assert event['optimizer_ceiling_amps'] == 0


def _report_generic_on_positive_service(rig):
    async def report(domain, service, data, **kwargs):
        if service == "turn_on" or (service == "set_value" and data["value"] > 0):
            rig.power.state = "1400"
            rig.power.last_reported = datetime.now(timezone.utc)

    rig.hass.services.async_call.side_effect = report


def test_floor_pause_pending_repeated_ticks_stale_and_fresh_idle(rig):
    events = []
    class Observer:
        def emit(self, stream, event):
            events.append(event)
    rig.hass.data['power_sync'][rig.entry.entry_id]['decision_diagnostics'] = Observer()

    async def charger_service(domain, service, data, **kwargs):
        if domain == "switch":
            rig.hass.states.get(data["entity_id"]).state = "on" if service == "turn_on" else "off"
        if service == "turn_on" or (service == "set_value" and data["value"] > 0):
            rig.power.state = "1400"
            rig.power.last_reported = datetime.now(timezone.utc)

    rig.hass.services.async_call.side_effect = charger_service
    async def scenario():
        await rig.tick()
        assert rig.hass.services.async_call.await_count == 1
        assert actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        pending = rig.runtime['pending_stop']
        assert rig.runtime['current_amps'] == 6
        assert rig.push.await_count == 0
        for value in ('1400', 'unknown', '0'):
            rig.power.state = value  # zero retains its pre-command timestamp
            await rig.tick()
            await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
            assert actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
            assert rig.runtime['pending_stop'] is pending
            assert rig.runtime['current_amps'] == 6
            assert rig.hass.services.async_call.await_count == 1
            assert rig.push.await_count == 0
        rig.power.last_reported = datetime.now(timezone.utc)
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        observed = [event for event in events if event.get('event') == 'stop_observation']
        assert observed and observed[-1]['charging'] is False
        assert observed[-1]['power_kw'] == 0
        assert observed[-1]['trace_id'] == next(e for e in events if e.get('event') == 'solar_battery_floor')['trace_id']
        assert rig.runtime['active']
        rig.live['battery_soc'] = 80
        rig.live['grid_power'] = -5000
        await rig.tick()
        assert not rig.runtime.get('stop_outcome')
        assert rig.runtime['paused'] is False, rig.runtime.get('paused_reason')
        await rig.tick()
        assert rig.hass.services.async_call.await_count > 1
    asyncio.run(scenario())


@pytest.mark.parametrize('solar_w, price, reason', [
    (0, 50, 'No solar generation right now'),
    (None, None, 'Export price unavailable; automatic solar charging paused'),
    (800, 50, 'Export value 50.0c/kWh exceeds Solar Surplus limit 10.0c/kWh'),
])
def test_export_price_pause_reports_confirmed_night_without_changing_stop(rig, monkeypatch, solar_w, price, reason):
    rig.live.update(battery_soc=90, solar_power=solar_w)
    rig.runtime['params']['max_export_price_cents'] = 10
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: price)
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', write)
    asyncio.run(rig.tick())
    assert rig.runtime['paused_by_export_price'] is True
    assert rig.runtime['paused_reason'] == reason
    write.assert_awaited_once()
    assert write.await_args is not None
    assert write.await_args.args[2:4] == ('generic_ev', 0)


def test_external_generic_export_price_pending_does_not_reissue_each_tick(rig, monkeypatch):
    rig.runtime['external_generic_session'] = True
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 50)
    monkeypatch.setattr(actions, 'solar_surplus_price_allows_charging', lambda *a, **k: False)
    monkeypatch.setattr(actions, 'get_solar_surplus_max_export_price_cents', lambda *_: 10)
    async def scenario():
        await rig.tick()
        assert rig.hass.services.async_call.await_count == 1
        assert rig.runtime.get('stop_outcome')
        assert rig.runtime['current_amps'] == 6
        for value in ('1400', 'unknown', '0'):
            rig.power.state = value
            await rig.tick()
            await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
            assert actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
            assert rig.runtime.get('stop_outcome')
            assert rig.runtime['current_amps'] == 6
            assert rig.hass.services.async_call.await_count == 1
            assert rig.push.await_count == 0
        rig.power.last_reported = datetime.now(timezone.utc)
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        assert rig.runtime['current_amps'] == 0
        assert not rig.runtime.get('stop_outcome')
        assert not rig.runtime.get('external_generic_session')
    asyncio.run(scenario())


def test_floor_pending_does_not_claim_paused_before_power_readback(rig):
    async def scenario():
        await rig.tick()
        assert rig.hass.services.async_call.await_count == 1
        assert actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        assert rig.runtime['current_amps'] == 6
        # A pending fenced stop must not be announced as physically paused.
        assert rig.push.await_count == 0
    asyncio.run(scenario())


def test_external_floor_warning_identity_and_timer(rig, monkeypatch):
    from power_sync import action_events
    notice = Mock(return_value=True)
    monkeypatch.setattr(action_events, '_notification', notice)
    rig.runtime['external_generic_session'] = True
    async def scenario():
        await rig.tick()
        assert rig.hass.services.async_call.await_count == 1
        pending = rig.runtime['pending_stop']
        generation = pending['record']['generation']
        first = pending['requested_at']
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        notice.assert_not_called()
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(seconds=121)
        monkeypatch.setattr(actions, 'datetime', Later)
        for power in ('unknown', '0', '1400'):
            rig.power.state = power
            await rig.tick()
            await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
            assert rig.runtime['pending_stop'] is pending
            assert pending['record']['generation'] == generation
            assert pending['requested_at'] == first
            assert rig.runtime['current_amps'] == 6
            assert rig.hass.services.async_call.await_count == 1
            assert notice.call_count == 1
        alert_id = notice.call_args.kwargs['notification_id']
        assert not notice.call_args.kwargs.get('clear', False)
        rig.power.state = '0'
        rig.power.last_reported = datetime.now(timezone.utc)
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        assert notice.call_count == 2
        assert notice.call_args.kwargs['notification_id'] == alert_id
        assert notice.call_args.kwargs['clear'] is True
        assert rig.runtime['current_amps'] == 0
        rig.live['battery_soc'] = 80
        await rig.tick()
        assert rig.runtime['active']
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['solar_surplus', 'battery_target'])
def test_callback_started_before_settled_pause_cannot_resume(rig, monkeypatch, mode):
    async def scenario():
        rig.runtime['params']['dynamic_mode'] = mode
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed_status(*args):
            entered.set()
            await release.wait()
            return rig.live
        monkeypatch.setattr(actions, '_get_tesla_live_status', delayed_status)
        tick = asyncio.create_task(actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, 'generic_ev'))
        await asyncio.wait_for(entered.wait(), 2)
        await actions._set_vehicle_amps(rig.hass, rig.entry, 'generic_ev', 0, rig.runtime['params'])
        rig.power.state = '0'
        rig.power.last_reported = datetime.now(timezone.utc)
        await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
        assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
        calls = rig.hass.services.async_call.await_count
        rig.runtime['reason'] = 'settled sentinel'
        release.set()
        await asyncio.wait_for(tick, 2)
        assert rig.runtime['reason'] == 'settled sentinel'
        assert rig.hass.services.async_call.await_count == calls
    asyncio.run(scenario())


@pytest.mark.parametrize('physical_amps, stale_amps, expected', [('', 'number.old', True), ('number.shared_ev_amps', '', False)])
def test_price_switch_priority_uses_physical_configuration(rig, monkeypatch, physical_amps, stale_amps, expected):
    async def scenario():
        rig.entry.options = {**rig.entry.options, 'generic_charger_amps_entity': physical_amps,
            'generic_charger_prioritise_price_level_ev': True}
        rig.runtime['params'].update(dynamic_mode='battery_target', owner_mode='price_level_opportunity',
            charger_amps_entity=stale_amps, target_battery_charge_kw=10, max_grid_import_kw=14.4,
            min_charge_amps=5, max_charge_amps=32, voltage=240, phases=1)
        rig.live.update(battery_power=-4400, grid_power=11300, solar_power=1700,
                        load_power=1200, ev_power=7680, battery_soc=64)
        monkeypatch.setattr(actions, '_clear_ble_dynamic_session_if_unplugged', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_phase_load_management_enabled', lambda *_: False)
        monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: None)
        captured = []
        original = actions._resolve_battery_reservation_kw
        def observe(**kwargs):
            captured.append(kwargs['reserve_battery_charge'])
            return original(**kwargs)
        monkeypatch.setattr(actions, '_resolve_battery_reservation_kw', observe)
        await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, 'generic_ev')
        assert captured and captured[0] is (not expected)
    asyncio.run(scenario())


@pytest.mark.parametrize('confirmed, switch_profile', [(True, False), (False, False), (True, True)])
def test_price_evac_unplug_requires_direct_idle_before_reconciling(rig, monkeypatch, confirmed, switch_profile):
    async def scenario():
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        params = rig.runtime['params']
        params.update(charger_type='sigenergy', vehicle_id='sigenergy_charger', owner_mode='price_level_opportunity')
        actions._dynamic_ev_state[rig.entry.entry_id] = {'sigenergy_charger': rig.runtime}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, 'sigenergy_charger', owner_mode='price_level_opportunity',
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        observed = SimpleNamespace(charger_type='evac', status='a1_a2', is_connected=False,
            is_charging=False, is_discharging=False, power_kw=0 if confirmed else None)
        async def read_state():
            if switch_profile:
                rig.hass.states.get('sensor.connected_vehicle').state = 'tesla'
            return observed
        controller = SimpleNamespace(read_state=AsyncMock(side_effect=read_state), disconnect=AsyncMock())
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        import ast, sys, types
        from pathlib import Path
        source = (Path(__file__).parents[1] / 'custom_components/power_sync/automations/ev_charging_planner.py').read_text()
        fn = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == '_is_disconnected_sigenergy_evac')
        namespace = {'Any': object, 'math': __import__('math')}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<evac-proof>', 'exec'), namespace)
        planner = types.ModuleType('power_sync.automations.ev_charging_planner')
        planner._is_disconnected_sigenergy_evac = namespace['_is_disconnected_sigenergy_evac']
        reconcile = Mock()
        executor = SimpleNamespace(hass=rig.hass, config_entry=rig.entry, reconcile_evac_unplug=reconcile)
        planner.get_price_level_executor = lambda: executor
        monkeypatch.setitem(sys.modules, planner.__name__, planner)
        result = await actions._action_stop_ev_charging_dynamic(rig.hass, rig.entry, {
            **params, 'vehicle_id': 'sigenergy_charger', 'stop_charging': False,
            '_expected_state': rig.runtime, '_confirm_price_evac_unplug': True})
        assert bool(result) is (confirmed and not switch_profile)
        if confirmed and not switch_profile:
            reconcile.assert_called_once_with('shared_ev_profile_a')
        else:
            reconcile.assert_not_called()
            assert actions._dynamic_ev_state[rig.entry.entry_id]['sigenergy_charger'] is rig.runtime
        rig.hass.services.async_call.assert_not_awaited()
    asyncio.run(scenario())


def test_grid_import_limit_refreshes_without_overriding_site_cap(rig, monkeypatch):
    async def scenario():
        config = SimpleNamespace(max_grid_import_w=13000)
        rig.hass.data['power_sync'][rig.entry.entry_id]['optimization_coordinator'] = SimpleNamespace(_config=config)
        monkeypatch.setattr(actions, '_get_tesla_max_site_meter_power_kw', AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_get_home_power_max_grid_import_kw', lambda *args: 19.2)
        params = {'max_grid_import_kw': None}
        assert await actions._resolve_max_grid_import_kw(rig.hass, rig.entry, params) == 13
        config.max_grid_import_w = 0
        assert await actions._resolve_max_grid_import_kw(rig.hass, rig.entry, params) == 0
        config.max_grid_import_w = None
        assert await actions._resolve_max_grid_import_kw(rig.hass, rig.entry, params) == 19.2
        config.max_grid_import_w = 10000
        assert await actions._resolve_max_grid_import_kw(rig.hass, rig.entry, params) == 10
        params['max_grid_import_kw'] = 8
        assert await actions._resolve_max_grid_import_kw(rig.hass, rig.entry, params) == 8
    asyncio.run(scenario())


def test_new_rate_request_discards_old_phase_cap(rig, monkeypatch):
    async def scenario():
        params = rig.runtime['params']
        params['_phase_load_management_applied_amps'] = 6
        monkeypatch.setattr(actions, '_phase_load_management_applies', lambda *args: False)
        await actions._set_vehicle_amps(rig.hass, rig.entry, 'generic_ev', 12, params)
        assert '_phase_load_management_applied_amps' not in params
        assert actions._phase_applied_amps(params, 12) == 12
    asyncio.run(scenario())


def test_solar_opt_out_uses_selected_profile_and_fenced_stop(rig):
    async def scenario():
        store = rig.hass.data['power_sync'][rig.entry.entry_id]['automation_store']
        store._data['vehicle_charging_configs'] = [
            {'vehicle_id': 'shared_ev_profile_a', 'solar_charging_enabled': True},
            {'vehicle_id': 'shared_ev_profile_b', 'solar_charging_enabled': False},
        ]
        assert not actions._solar_surplus_vehicle_opted_out(rig.hass, rig.entry, 'shared_ev_profile_a')
        assert actions._solar_surplus_vehicle_opted_out(rig.hass, rig.entry, 'shared_ev_profile_b')
        store._data['vehicle_charging_configs'][0]['solar_charging_enabled'] = False
        await rig.tick()
        assert rig.runtime.get('pending_stop') is not None
        assert ownership.get_ev_ownership(rig.hass, rig.entry, 'generic_ev') is not None
    asyncio.run(scenario())


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('soc,blocked', [('69', False), ('70', False), ('71', False),
                                        ('100', True), ('unavailable', True)])
def test_shared_solar_uses_physical_ceiling_not_smart_departure_target(rig, monkeypatch, backend, soc, blocked):
    from test_ev_price_level_ownership import ev_planner as planner

    profile = 'shared_ev_profile_a'
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    if backend == 'sigenergy':
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        rig.runtime['params'].update(charger_type='sigenergy', sigenergy_charger_type='evac', vehicle_id=physical)
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': profile})
        controller = SimpleNamespace(connect=AsyncMock(return_value=True), read_state=AsyncMock(return_value=None),
            stop_charging=AsyncMock(return_value=False), disconnect=AsyncMock(), _read_input_registers=AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
    selected = SimpleNamespace(state=soc)
    sibling = SimpleNamespace(state='100')
    original_get = rig.hass.states.get
    rig.entry.options = {**rig.entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.current_ev_soc',
        'shared_loadpoint_profile_b_soc_entity': 'sensor.other_ev_soc'}
    rig.hass.states.get = lambda key: {'sensor.current_ev_soc': selected, 'sensor.other_ev_soc': sibling}.get(key) or original_get(key)
    executor = planner.AutoScheduleExecutor(rig.hass, rig.entry, planner=None)
    executor._settings[profile] = planner.AutoScheduleSettings(vehicle_id=profile, enabled=True, target_soc=70)
    executor._settings['shared_ev_profile_b'] = planner.AutoScheduleSettings(vehicle_id='shared_ev_profile_b', enabled=True, target_soc=40)
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['auto_schedule_executor'] = executor
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True}
    data['automation_store']._data['vehicle_charging_configs'] = [{'vehicle_id': profile, 'charger_type': backend}]
    data['_shared_loadpoint_cycle_context'] = {'active_profile_id': profile, 'binding_id': physical, 'physical_active': True}
    rig.hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    rig.live.update(battery_soc=80, solar_power=5000, grid_power=-3000, load_power=2000)
    monkeypatch.setattr(planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(1.4, True)))
    if backend == 'sigenergy':
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=1.4))

    async def scenario():
        configs = data['automation_store']._data['vehicle_charging_configs']
        candidates = await planner.get_solar_surplus_start_configs(
            rig.hass, rig.entry, configs, set(), allow_parallel=False,
        )
        candidate = await actions._evaluate_shared_solar_candidate(rig.hass, rig.entry, rig.runtime['params'])
        assert candidate is not None
        assert bool(candidates) == (not blocked)
        assert candidate['eligible'] is (not blocked)
        guard = actions._shared_positive_write_guard(rig.hass, rig.entry, rig.runtime['params'])
        assert guard() is (not blocked)
        if not blocked:
            selected.state = '71'
            assert guard()  # Crossing Smart's target does not revoke Solar.
            selected.state = '100'
            assert not guard()  # Recheck immediately before an already-prepared write.
            assert await actions._solar_surplus_target_reason(
                rig.hass, rig.entry, physical, {**rig.runtime['params'], 'owner_mode': 'smart_schedule_solar_surplus'},
            ) is None
            executor._settings[profile].enabled = False
            assert not guard()  # Disabling Smart does not raise the physical ceiling.
        if blocked:
            _, lease = ownership.get_ev_ownership(rig.hass, rig.entry, physical)
            await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)
            pending = rig.runtime['pending_stop']
            assert pending['selected_profile'] == profile
            assert pending['lease'] is lease
            assert '100%' in pending['params']['stop_reason']
            assert not rig.push.await_count

    asyncio.run(scenario())


def test_solar_dip_resets_start_delay_for_shared_vehicle(rig):
    async def scenario():
        rig.runtime['params']['sustained_surplus_minutes'] = 3
        rig.runtime.update(current_amps=0, target_amps=0, charging_started=False,
                           high_surplus_start=datetime.now() - timedelta(minutes=4))
        rig.power.state = '0'
        rig.live.update(battery_soc=80, grid_power=0, solar_power=0, load_power=0, battery_power=0)
        await rig.tick()
        assert rig.runtime['high_surplus_start'] is None
        calls = rig.hass.services.async_call.await_count
        rig.live['grid_power'] = -5000
        await rig.tick()
        assert rig.runtime['high_surplus_start'] is not None
        await rig.tick()
        assert rig.hass.services.async_call.await_count == calls
    asyncio.run(scenario())


def test_solar_start_queued_before_pause_settles_is_rejected(rig, monkeypatch):
    _report_generic_on_positive_service(rig)
    async def scenario():
        rig.live.update(battery_soc=80, grid_power=-5000)
        rig.runtime.update(current_amps=0, target_amps=0, charging_started=False,
                           high_surplus_start=datetime.now() - timedelta(minutes=1))
        rig.power.state = '0'
        lock = asyncio.Lock()
        rig.hass.data['power_sync'][rig.entry.entry_id].setdefault('_shared_physical_io_locks', {})['generic_ev'] = lock
        entered = asyncio.Event()
        original = actions._action_start_ev_charging
        async def queued(*args, **kwargs):
            entered.set()
            return await original(*args, **kwargs)
        monkeypatch.setattr(actions, '_action_start_ev_charging', queued)
        async with lock:
            token = actions._shared_io_owner.set((asyncio.current_task(), lock))
            try:
                tick = asyncio.create_task(rig.tick())
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(20):
                    if lock._waiters:
                        break
                    await asyncio.sleep(0)
                assert lock._waiters, 'start must be waiting at physical I/O'
                await actions._stop_dynamic_under_transition_lock(rig.hass, rig.entry, {
                    **rig.runtime['params'], 'vehicle_id': 'generic_ev',
                    '_expected_state': rig.runtime, '_shared_runtime_pause': True,
                })
                rig.power.last_reported = datetime.now(timezone.utc)
                await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
                assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
                assert rig.runtime['_shared_pause_generation'] == 1
                rig.hass.states.get('switch.shared_ev').state = 'off'
                calls = rig.hass.services.async_call.await_count
                assert calls == 1
            finally:
                actions._shared_io_owner.reset(token)
        await asyncio.wait_for(tick, 2)
        assert rig.hass.services.async_call.await_count == calls
        rig.runtime['high_surplus_start'] = datetime.now() - timedelta(minutes=1)
        await rig.tick()
        assert rig.hass.services.async_call.await_count > calls
    asyncio.run(scenario())


def test_solar_rate_queued_before_pause_settles_is_rejected(rig, monkeypatch):
    async def scenario():
        rig.live.update(battery_soc=80, grid_power=-5000)
        lock = asyncio.Lock()
        rig.hass.data['power_sync'][rig.entry.entry_id].setdefault('_shared_physical_io_locks', {})['generic_ev'] = lock
        entered = asyncio.Event()
        original = actions._set_vehicle_amps
        async def queued(hass, entry, vehicle, amps, params):
            if amps > 0:
                entered.set()
            return await original(hass, entry, vehicle, amps, params)
        monkeypatch.setattr(actions, '_set_vehicle_amps', queued)
        async with lock:
            token = actions._shared_io_owner.set((asyncio.current_task(), lock))
            try:
                tick = asyncio.create_task(rig.tick())
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(20):
                    if lock._waiters:
                        break
                    await asyncio.sleep(0)
                assert lock._waiters
                await actions._stop_dynamic_under_transition_lock(rig.hass, rig.entry, {
                    **rig.runtime['params'], 'vehicle_id': 'generic_ev',
                    '_expected_state': rig.runtime, '_shared_runtime_pause': True,
                })
                rig.power.state = '0'
                rig.power.last_reported = datetime.now(timezone.utc)
                await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
                assert rig.runtime['_shared_pause_generation'] == 1
                assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
                calls = rig.hass.services.async_call.await_count
                assert calls == 1
            finally:
                actions._shared_io_owner.reset(token)
        await asyncio.wait_for(tick, 2)
        assert rig.hass.services.async_call.await_count == calls
    asyncio.run(scenario())


def test_solar_rate_rechecks_generation_after_awaited_resolution(rig, monkeypatch):
    async def scenario():
        rig.live.update(battery_soc=80, grid_power=-5000)
        original = actions._resolve_shared_loadpoint_direct_command
        triggered = False
        calls_after_pause = None
        async def resolve(*args, **kwargs):
            nonlocal triggered, calls_after_pause
            if not triggered and kwargs.get('require_live_shared_profile_soc'):
                triggered = True
                await actions._stop_dynamic_under_transition_lock(rig.hass, rig.entry, {
                    **rig.runtime['params'], 'vehicle_id': 'generic_ev',
                    '_expected_state': rig.runtime, '_shared_runtime_pause': True,
                })
                rig.power.state = '0'
                rig.power.last_reported = datetime.now(timezone.utc)
                await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
                assert not actions.is_shared_stop_fenced(rig.hass, rig.entry, 'generic_ev')
                assert rig.runtime['_shared_pause_generation'] == 1
                calls_after_pause = rig.hass.services.async_call.await_count
                assert calls_after_pause == 1
            return await original(*args, **kwargs)
        monkeypatch.setattr(actions, '_resolve_shared_loadpoint_direct_command', resolve)
        await rig.tick()
        assert triggered
        assert rig.hass.services.async_call.await_count == calls_after_pause
    asyncio.run(scenario())


def test_solar_rate_rechecks_generation_after_phase_clamp(rig, monkeypatch):
    async def scenario():
        rig.live.update(battery_soc=80, grid_power=-5000)
        monkeypatch.setattr(actions, '_phase_load_management_applies', lambda *args: True)
        clamp_params = []
        async def clamp(*args):
            clamp_params.append(args[-1])
            monkeypatch.setattr(actions, '_phase_load_management_applies', lambda *args: False)
            await actions._stop_dynamic_under_transition_lock(rig.hass, rig.entry, {
                **rig.runtime['params'], 'vehicle_id': 'generic_ev',
                '_expected_state': rig.runtime, '_shared_runtime_pause': True,
            })
            rig.power.state = '0'
            rig.power.last_reported = datetime.now(timezone.utc)
            await actions.async_reconcile_pending_shared_stops(rig.hass, rig.entry)
            assert rig.runtime['_shared_pause_generation'] == 1
            return 0
        monkeypatch.setattr(actions, '_phase_load_managed_target_amps', clamp)
        await rig.tick()
        assert rig.runtime['_shared_pause_generation'] == 1
        assert '_phase_load_management_applied_amps' not in clamp_params[0]
        assert rig.hass.services.async_call.await_count == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("caller", ["start", "rate"])
@pytest.mark.parametrize("invalidate", ["selector", "generation", "lease", "none"])
def test_generic_reset_rechecks_shared_guard_after_turn_off(rig, monkeypatch, invalidate, caller):
    async def scenario():
        params = {**rig.runtime["params"], "charger_switch_entity": "switch.test_charge_control",
                  "charger_amps_entity": None}
        rig.entry.options = {**rig.entry.options, "generic_charger_switch_entity": "switch.test_charge_control",
                             "generic_charger_amps_entity": ""}
        original_get = rig.hass.states.get
        switch = SimpleNamespace(state="on")
        connector = SimpleNamespace(state="finishing")
        rig.hass.states.get = lambda key: (switch if key == "switch.test_charge_control" else
                                           connector if key == "sensor.test_status_connector" else original_get(key))
        async def service(domain, service, data, **kwargs):
            if service == "turn_off":
                if invalidate == "selector":
                    rig.hass.states.get("sensor.connected_vehicle").state = "tesla"
                elif invalidate == "generation":
                    rig.runtime["_shared_pause_generation"] = 1
                elif invalidate == "lease":
                    leases = ownership.get_ev_ownerships(rig.hass, rig.entry)
                    leases["generic_ev"] = dict(leases["generic_ev"])
            elif service == "turn_on":
                rig.power.state = "1400"
                rig.power.last_reported = datetime.now(timezone.utc)
        rig.hass.services.async_call.side_effect = service
        monkeypatch.setattr(actions.asyncio, "sleep", AsyncMock())
        token = actions._shared_callback_capability.set(
            (asyncio.current_task(), rig.entry.entry_id, "generic_ev", rig.runtime, 0)
        )
        try:
            if caller == "start":
                result = await actions._action_start_ev_charging(rig.hass, rig.entry, params)
            else:
                result = await actions._set_vehicle_amps_unchecked(rig.hass, rig.entry, "generic_ev", 6, params)
        finally:
            actions._shared_callback_capability.reset(token)
        calls = [call.args[1] for call in rig.hass.services.async_call.await_args_list]
        assert calls == (["turn_off", "turn_on"] if invalidate == "none" else ["turn_off"])
        assert result is (invalidate == "none")
    asyncio.run(scenario())
