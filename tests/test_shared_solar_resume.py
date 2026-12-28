"""Periodic Solar and Smart Solar resume through the shared physical adapters."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from test_ev_load_profile_bucketing import ev_planner
from test_shared_loadpoint_action_guard import _Hass, actions, ownership
from test_shared_pause_battery_callbacks import rig  # noqa: F401 (fixture)
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('owner', ['solar_surplus', 'smart_schedule_solar_surplus'])
@pytest.mark.parametrize('blocking', ['boost', 'pending_stop'])
def test_periodic_shared_solar_requires_new_eligibility(rig, monkeypatch, backend, owner, blocking):
    hass, entry, previous = rig.hass, rig.entry, rig.runtime
    profile = previous['active_profile_id']
    smart = owner == 'smart_schedule_solar_surplus'
    physical = 'sigenergy_charger' if backend == 'sigenergy' else 'generic_ev'
    site = hass.data['power_sync'][entry.entry_id]
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    if backend == 'sigenergy':
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                             sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
    previous_get = hass.states.get
    soc = _Hass(profile_a_soc='42').states.get('sensor.tank_soc')
    hass.states.get = lambda key: soc if key == 'sensor.tank_soc' else previous_get(key)
    site['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'sustained_surplus_minutes': 3}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=15)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = settings = ev_planner.AutoScheduleSettings(
        enabled=smart, vehicle_id=profile, charger_type=backend, target_soc=80)
    site['auto_schedule_executor'] = executor
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    vehicles = actions._dynamic_ev_state[entry.entry_id] = {physical: previous}
    params = previous['params'] = {**previous['params'], 'vehicle_id': physical, 'charger_type': backend,
                                  'owner_mode': owner, 'sustained_surplus_minutes': 3,
                                  '_generic_start_confirmation_timeout_seconds': 0,
                                  'notify_on_start': False, 'notify_on_error': False}
    if backend == 'sigenergy':
        params['sigenergy_charger_type'] = 'evac'
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner,
                                         extra={'active_profile_id': profile})
    previous.update(ownership=lease, charging_started=True, current_amps=6, target_amps=6)
    switch = hass.states.get('switch.shared_ev')
    writes = []

    def report(watts):
        rig.power.state = str(watts)
        rig.power.last_reported = datetime.now(timezone.utc)

    controller = FakeEvac()

    async def rate(amps):
        assert controller._shared_write_authorized()
        writes.append('rate')
        return True

    async def start(amps=None):
        assert controller._shared_write_authorized()
        writes.append('start')
        report(1400)
        return True

    async def generic_service(domain, action, data, **kwargs):
        if (domain, action) == ('switch', 'turn_off'):
            switch.state = 'off'
        elif (domain, action) == ('switch', 'turn_on'):
            writes.append('start')
            switch.state = 'on'
            report(1400)
        elif (domain, action) == ('number', 'set_value') and data['value'] > 0:
            writes.append('rate')
            report(1400)

    if backend == 'sigenergy':
        controller.set_charging_amps.side_effect = rate
        controller.start_charging.side_effect = start
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw',
                            AsyncMock(side_effect=lambda *_: float(rig.power.state) / 1000))
    else:
        hass.services.async_call.side_effect = generic_service

    async def tick():
        await asyncio.wait_for(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical), 3)

    def old_surplus():
        return datetime.now() - timedelta(minutes=10)

    async def check_deferred():
        if smart:
            assert not await executor._start_charging(profile, settings, executor.get_state(profile), 'solar_surplus')
        assert writes == [] and not executor._start_failure_state

    async def replay():
        rig.live.update(battery_soc=90, grid_power=-5000, solar_power=5500, load_power=500, battery_power=0)
        previous['high_surplus_start'] = old_surplus()
        if blocking == 'pending_stop':
            await actions._set_vehicle_amps(hass, entry, physical, 0, params)
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert previous['current_amps'] == 6 and previous['high_surplus_start'] is not None
            await tick()
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            await check_deferred()
            report(0)
            controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert not actions.is_shared_stop_fenced(hass, entry, physical)
            runtime = previous
            await tick()  # Fresh surplus cannot inherit the pre-Stop timer.
            assert writes == [] and runtime['high_surplus_start'] is not None
        else:
            previous.update(paused=True, charging_started=False, current_amps=0)
            report(0)
            switch.state = 'off'
            entered, release = asyncio.Event(), asyncio.Event()

            async def read_while_boost_claims(*_):
                entered.set()
                await release.wait()
                return rig.live

            with monkeypatch.context() as patch:
                patch.setattr(actions, '_get_tesla_live_status', read_while_boost_claims)
                pending_tick = asyncio.create_task(tick())
                await asyncio.wait_for(entered.wait(), 1)
                boost_lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='boost',
                    session_id='boost', extra={'active_profile_id': profile})
                vehicles[physical] = dict(previous, params={**params, 'dynamic_mode': 'battery_target',
                                          'owner_mode': 'boost'}, session_id='boost', ownership=boost_lease)
                release.set()
                await asyncio.wait_for(pending_tick, 1)
            await check_deferred()
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is boost_lease
            ownership.release_ev_ownership(hass, entry, physical)
            vehicles.pop(physical)
            await tick()  # Releasing Boost does not resurrect the old Solar runtime.
            assert writes == []
            new_lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner,
                session_id='fresh', extra={'active_profile_id': profile})
            runtime = vehicles[physical] = dict(previous, params=dict(params), session_id='fresh', paused=False,
                ownership=new_lease, current_amps=0, target_amps=0, high_surplus_start=None)

        rig.live.update(grid_power=0, solar_power=500)
        await tick()
        assert writes == [] and runtime['high_surplus_start'] is None
        rig.live.update(grid_power=-5000, solar_power=5500)
        await tick()
        assert writes == [] and runtime['high_surplus_start'] is not None
        runtime['high_surplus_start'] = old_surplus()
        await tick()
        assert writes.count('start') == 1 and 'rate' in writes
        assert not executor._start_failure_state

    asyncio.run(replay())
