"""Active Solar retest at the boundary of its first-slot authorization."""
import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_shared_pause_battery_callbacks import actions, ownership, rig  # noqa: F401
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('backend', ['sigenergy', 'generic'])
@pytest.mark.parametrize('remaining, scenario', [
    (26, 'rollover'), (26, 'deadline'), (26, 'deficit'), (26, 'no_trial'), (70, 'early'),
    (26, 'adopt_positive'), (26, 'adopt_zero'), (26, 'severe_deficit'), (26, 'no_pair'),
    (26, 'ess_pending'), (26, 'ess_fresh_stop'),
])
def test_active_solar_respects_remaining_grant_window(rig, monkeypatch, backend, remaining, scenario):
    session = 'test-session'
    profile = 'shared_ev_profile_a'
    params = rig.runtime['params']
    physical = 'generic_ev'
    controller = FakeEvac()
    if backend == 'sigenergy':
        ev_charging_planner = importlib.import_module('power_sync.automations.ev_charging_planner')
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': profile})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        monkeypatch.setattr(ev_charging_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
        async def read_kw(*_):
            return float(rig.power.state) / 1000
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', read_kw)
    else:
        from homeassistant.helpers import entity_registry
        limit = rig.hass.states.get('number.shared_ev_amps')
        registration = SimpleNamespace(platform='sigen', unique_id='offline_ac_charger_output_current')
        entities = {'number.shared_ev_amps': registration}
        monkeypatch.setattr(entity_registry, 'async_get', lambda _: SimpleNamespace(async_get=entities.get))
        rig.hass.states.get('switch.shared_ev').state = 'on'
        async def report_current(domain, service, payload, **_):
            if (domain, service) == ('number', 'set_value'):
                limit.state, limit.last_reported = str(payload['value']), datetime.now(timezone.utc)
        rig.hass.services.async_call.side_effect = report_current

    params.update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical,
                  voltage=240, max_charge_amps=32, notify_on_start=False)
    rig.runtime.update(current_amps=7, target_amps=7, session_id=session)
    lease = ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]
    lease['session_id'] = session
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    ess_case = scenario in ('ess_pending', 'ess_fresh_stop')
    stored_solar: dict[str, bool | float] = {'enabled': True}
    if ess_case:
        stored_solar.update(allow_parallel_charging=True, max_battery_charge_rate_kw=15)
    data['automation_store']._data['solar_surplus_config'] = stored_solar
    data.update(amber_prices={'import_cents': 30}, solar_ev_headroom=SimpleNamespace(lease=None, saved={}, candidate=None))
    start = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    at = end - timedelta(seconds=remaining)
    rig.hass.states.get('sensor.connected_vehicle').last_changed = start - timedelta(minutes=1)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: at, raising=False)
    rows = [SimpleNamespace(timestamp=start), SimpleNamespace(timestamp=end)]
    replan = Mock()
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=5),
                                  _schedule_settings_reoptimization=replan)
    data['optimization_coordinator'] = coordinator
    rate = AsyncMock(wraps=actions._set_vehicle_amps)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    events = []
    data['decision_diagnostics'] = SimpleNamespace(emit=lambda _, event: events.append(event))

    def sample(ev_w, pv_w, grid_w, load_w):
        seen = datetime.now(timezone.utc)
        rig.power.state, rig.power.last_reported = str(ev_w), seen
        rig.live.update(battery_soc=100, battery_power=0, grid_power=grid_w, solar_power=pv_w,
                        load_power=load_w, native_zero_export=True, is_curtailed=True,
                        site_observed_at=seen, evac_plant_observed_at=seen, evac_site_observed_at=seen,
                        evac_power_at_site_sample=ev_w)
        data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            **{key: rig.live[key] / 1000 for key in ('solar_power', 'grid_power', 'battery_power', 'load_power')},
            'last_update': seen, 'evac_plant_observed_at': seen, 'battery_level': 100,
        })

    async def tick():
        await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def cycle():
        nonlocal at
        sample(1509, 6572, 0, 6593)
        await tick()  # Publish real request, with no adopted grant yet.
        rate.assert_not_awaited()
        request = data['_shared_opportunity_request']
        coordinator._current_schedule = SimpleNamespace(actions=rows, last_updated=at)
        coordinator._get_current_action = lambda: rows[int(at >= end)]
        coordinator._last_ev_charge_schedule_updated = at
        coordinator._last_ev_charge_by_vehicle_w = {profile: [3619.6, 0]}
        coordinator._adopted_shared_opportunity = {'request': request, 'schedule_updated': at}
        bound = {**rig.runtime['params'], '_opportunity_generation': request['generation']}
        assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, bound)
        if scenario == 'no_trial':
            data['_active_solar_retest_after'] = float('inf')
        if ess_case:
            rows[0].battery_charge_w = 300
            data['_active_solar_retest_after'] = float('inf')

            def ess_sample():
                sample(1509, 5800, 0, 2400)
                rig.live.update(battery_soc=97.8, battery_power=-3400)
                data['sigenergy_coordinator'].data.update(battery_power=-3.4, battery_level=97.8)

            ess_sample()
            await tick()
            assert rig.runtime['current_amps'] == 7
            rate.assert_not_awaited()
            assert not rig.runtime.get('low_surplus_start')
            at = end + timedelta(seconds=4)
            ess_sample()
            await tick()
            assert rig.runtime['current_amps'] == 7
            rate.assert_not_awaited()
            assert not rig.runtime.get('low_surplus_start')
            if scenario == 'ess_fresh_stop':
                new_request = data['_shared_opportunity_request']
                coordinator._current_schedule = SimpleNamespace(actions=[rows[1], SimpleNamespace(timestamp=end + timedelta(minutes=5))], last_updated=at)
                coordinator._last_ev_charge_schedule_updated = at
                coordinator._last_ev_charge_by_vehicle_w = {profile: [0, 0]}
                coordinator._adopted_shared_opportunity = {
                    'request': new_request, 'schedule_updated': at, 'economic_zero': True,
                }
                assert actions._shared_opportunity_handover_adopted(
                    rig.hass, rig.entry, physical, {**params, '_opportunity_generation': new_request['generation']},
                    allow_zero=True,
                )
                ess_sample()
                await tick()
                assert rig.runtime.get('pending_stop') or not rig.runtime['current_amps'], events[-3:]
            return
        await tick()  # Valid current-slot grant before rollover.
        assert data['_shared_opportunity_request'] is request
        if scenario == 'early':
            assert [x.args[3] for x in rate.await_args_list] == [8]
            assert rig.runtime['_zero_export_active_retest']['amps'] == 7
            assert rig.runtime['current_amps'] == 8
            return
        before_roll = [x.args[3] for x in rate.await_args_list]
        at = end + timedelta(seconds=4)
        grid_w = {'deficit': 180, 'severe_deficit': 1300}.get(scenario, -36)
        sample(1756 if before_roll else 1509, 6880, grid_w, 6843)
        if scenario == 'no_pair':
            rig.live['evac_site_observed_at'] -= timedelta(minutes=2)
            data['sigenergy_coordinator'].data['evac_plant_observed_at'] -= timedelta(minutes=2)
        if scenario == 'deadline':
            rig.runtime['_zero_export_active_retest']['deadline'] = actions.time.monotonic() - 1
        assert actions._optimizer_planned_ev_charge_kw(rig.hass, rig.entry, physical, params) == 0.0
        assert not actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, bound)
        await tick()
        assert data['_shared_opportunity_request'] is not request
        assert replan.call_count == 2
        if scenario in ('rollover', 'adopt_positive', 'adopt_zero'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list] == [8]
            assert rig.runtime['current_amps'] == 8
            assert rig.runtime.get('_zero_export_active_retest')
            assert not rig.runtime.get('pending_stop')
            if scenario != 'rollover':
                accepted = scenario == 'adopt_positive'
                new_request = data['_shared_opportunity_request']
                assert new_request.get('solar_session') == session
                coordinator._current_schedule = SimpleNamespace(actions=[rows[1], SimpleNamespace(timestamp=end + timedelta(minutes=5))], last_updated=at)
                coordinator._get_current_action = lambda: rows[1]
                coordinator._last_ev_charge_schedule_updated = at
                coordinator._last_ev_charge_by_vehicle_w = {profile: [2000 if accepted else 0, 0]}
                coordinator._adopted_shared_opportunity = {
                    'request': new_request, 'schedule_updated': at, 'economic_zero': not accepted,
                }
                adopted = {**params, '_opportunity_generation': new_request['generation']}
                assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, adopted, allow_zero=True)
                retest = rig.runtime['_zero_export_active_retest']
                retest['settled_after'] = datetime.now(timezone.utc) - timedelta(seconds=1)
                sample(1756, 6880, -36, 6843)
                await tick()
                assert bool(rig.runtime.get('pending_stop')) is not accepted
                if accepted:
                    assert rig.runtime['current_amps'] == 8
                    assert not rig.runtime.get('_zero_export_active_retest')
        elif scenario in ('deadline', 'deficit'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list] == [8, 7]
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('_zero_export_active_retest')
            assert not rig.runtime.get('pending_stop')
        elif scenario in ('severe_deficit', 'no_pair'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list][1:] == [0, 0]
            assert rig.runtime['pending_stop']['lease'] is lease
        else:
            assert [x.args[3] for x in rate.await_args_list] == []
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('pending_stop')
            assert not rig.runtime.get('_zero_export_active_retest')
        controller.start_charging.assert_not_awaited()

    asyncio.run(cycle())
