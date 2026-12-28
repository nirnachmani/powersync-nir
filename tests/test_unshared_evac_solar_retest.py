"""Standalone Solar Surplus through the native EVAC rate adapter, without hardware I/O."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_active_solar_slot_boundary import _isolated_planner_import  # noqa: F401
from test_shared_pause_battery_callbacks import actions, ownership, rig  # noqa: F401
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('export_write_allowed', [False, True])
@pytest.mark.parametrize('outcome', [
    'solar', 'shortfall', 'stale', 'ownership', 'write_race', 'optimizer', 'pilot_mismatch',
    'legacy_release', 'severe_shortfall', 'rollback_readback_fails', 'battery_support', 'changed_site_sample',
    'takeover_adopted', 'takeover_wait', 'takeover_during_restore', 'takeover_during_stop',
    'takeover_before_rate_write', 'takeover_after_rate_write',
    'takeover_unconfirmed_rate_write', 'takeover_unconfirmed_replan',
])
def test_unshared_evac_zero_export_running_rate(rig, monkeypatch, export_write_allowed, outcome):
    from power_sync.solar_ev_headroom import SolarEVHeadroom

    physical = 'sigenergy_charger'
    rig.entry.options = {'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid'}
    params = {'vehicle_id': physical, 'charger_type': 'sigenergy', 'sigenergy_charger_type': 'evac',
              'owner_mode': 'solar_surplus', 'dynamic_mode': 'solar_surplus', 'min_charge_amps': 6,
              'max_charge_amps': 16, 'voltage': 240, 'phases': 1, 'max_grid_import_kw': 10}
    rig.runtime.update(params=params, session_id='running-evac', current_amps=6, target_amps=6)
    rig.runtime.pop('active_profile_id', None)
    actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                 session_id='running-evac')
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'household_buffer_kw': 0}
    export_open = False

    async def set_export(*, opening):
        nonlocal export_open
        export_open = opening
        return True

    reconcile = AsyncMock(side_effect=set_export)
    eligible = AsyncMock(return_value=export_write_allowed)
    headroom = data['solar_ev_headroom'] = SolarEVHeadroom(
        identity=['sigenergy', 'offline'], saved=None, persist=AsyncMock(), eligible=eligible,
        reconcile=reconcile, abort=AsyncMock(return_value=True), schedule=lambda *_: lambda: None,
        current=lambda: True,
    )
    controller = FakeEvac()
    # Simulate only the charger transport; record writes after the final authorization check.
    writes = []
    ev_w = 1440
    pilot_amps = 9 if outcome == 'pilot_mismatch' else 6
    unknown_readback = outcome in {'takeover_unconfirmed_rate_write', 'takeover_unconfirmed_replan'}

    def set_optimizer(power_w=None, *, planned_vehicle=physical):
        now = datetime.now(timezone.utc)
        action = SimpleNamespace(timestamp=now - timedelta(seconds=10))
        data['optimization_coordinator'] = SimpleNamespace(
            _enabled=True, _get_current_action=lambda: action,
            _current_schedule=SimpleNamespace(last_updated=now, actions=[action]),
            _last_ev_charge_schedule_updated=now,
            _last_ev_charge_by_vehicle_w={} if power_w is None else {planned_vehicle: [power_w]},
        )
        monkeypatch.setattr(actions.dt_util, 'now', lambda: now)

    def replace_owner():
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='manual',
                                     session_id='replacement')

    async def set_limit(amps):
        nonlocal ev_w, pilot_amps
        if outcome == 'takeover_during_restore' and amps == 6:
            set_optimizer(1680)
        if outcome == 'takeover_unconfirmed_replan' and amps == 6:
            set_optimizer(0)  # The already-calculated +6 A decision no longer owns this write.
        if outcome == 'takeover_before_rate_write' and amps == 7:
            set_optimizer(1440)
        if outcome == 'write_race' and amps == 7:
            replace_owner()
        if outcome == 'changed_site_sample' and amps == 7:
            observe(grid_w=240)  # A newer poll supersedes admission before the transport write.
        if not controller._shared_write_authorized():
            return False
        writes.append(amps)
        pilot_amps = amps
        ev_w = 240 * amps
        if (outcome == 'takeover_after_rate_write' or unknown_readback) and amps == 7:
            set_optimizer(1440)  # The physical command was submitted, but the plan wins before readback returns.
        return True

    async def set_verified_limit(amps):
        if outcome == 'rollback_readback_fails' and amps == 6:
            return None
        success = await set_limit(amps)
        if unknown_readback and amps == 7:
            return None
        return amps if success else None

    async def stop():
        nonlocal ev_w
        if outcome == 'takeover_during_stop' and not writes.count(0):
            set_optimizer(1680)
        if not controller._shared_write_authorized():
            return False
        writes.append(0)
        ev_w = 0
        return True

    def new_charger(_config):
        # The real adapter is created per command; don't leak a prior command's guard.
        controller._shared_write_authorized = lambda: True
        return controller

    controller.set_charging_amps.side_effect = set_limit
    controller.set_verified_evac_charging_amps.side_effect = set_verified_limit
    monkeypatch.setattr(controller, 'read_evac_charging_amps', AsyncMock(side_effect=lambda: pilot_amps), raising=False)
    controller.stop_charging.side_effect = stop
    monkeypatch.setattr(actions, '_new_sigenergy_charger', new_charger)
    monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(side_effect=lambda *_: ev_w / 1000))

    def observe(*, grid_w=0, battery_w=0, age=0):
        at = datetime.now(timezone.utc) - timedelta(seconds=age)
        if export_open:
            grid_w = -4000
        pv_w = 500 + ev_w - grid_w - battery_w
        rig.live.update(battery_soc=100, battery_power=battery_w, grid_power=grid_w, solar_power=pv_w,
                        load_power=500 + ev_w, native_zero_export=not export_open, is_curtailed=not export_open,
                        site_observed_at=at, evac_plant_observed_at=at,
                        evac_site_observed_at=None if outcome == 'legacy_release' else at,
                        evac_power_at_site_sample=ev_w)
        data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            'last_update': at, 'evac_plant_observed_at': at, 'export_limit_kw': 5. if export_open else 0.,
            'solar_power': pv_w / 1000, 'grid_power': grid_w / 1000, 'battery_power': battery_w / 1000,
            'load_power': (500 + ev_w) / 1000, 'battery_level': 100,
        })

    async def tick():
        await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def scenario():
        if outcome == 'optimizer':
            set_optimizer()
        observe()
        await tick()
        if outcome == 'legacy_release':
            assert not writes
            assert export_open == export_write_allowed
            observe()
            await tick()
            assert writes == ([16] if export_write_allowed else [])
            if export_write_allowed:
                observe()
                await tick()
                assert not export_open
                assert [c.kwargs['opening'] for c in reconcile.await_args_list] == [True, False]
                controller.start_charging.assert_awaited_once()
            else:
                reconcile.assert_not_awaited()
                controller.start_charging.assert_not_awaited()
            return
        if outcome in {'takeover_before_rate_write', 'takeover_after_rate_write'} or unknown_readback:
            after = outcome != 'takeover_before_rate_write'
            assert writes == ([7] if after else [])
            assert rig.runtime['current_amps'] == (7 if after and not unknown_readback else 6)
            assert not rig.runtime.get('_zero_export_active_retest')
            assert bool(rig.runtime.get('_pending_native_limit_check')) == unknown_readback
            controller.start_charging.assert_not_awaited()
            observe()
            await tick()
            if outcome == 'takeover_unconfirmed_replan':
                assert writes == [7]
                assert rig.runtime.get('_pending_native_limit_check')
                observe()
                await tick()
                assert writes == [7, 0]
            else:
                assert writes == ([7, 6] if after else [])  # Only the new adopted ceiling can adjust the rate.
            assert not rig.runtime.get('_pending_native_limit_check')
            return
        if outcome in {'optimizer', 'write_race', 'pilot_mismatch', 'changed_site_sample'}:
            assert 7 not in writes
            if outcome != 'optimizer':
                assert writes == []
                assert not rig.runtime.get('_zero_export_active_retest')
            return
        assert writes == [7]
        assert rig.runtime['current_amps'] == 7
        await tick()  # The same paired sample cannot prove or stack the increment.
        assert writes == [7]
        trial = rig.runtime['_zero_export_active_retest']
        trial['settled_after'] = datetime.now(timezone.utc)
        if outcome.startswith('takeover_'):
            if outcome == 'takeover_adopted':
                set_optimizer(1680)
            elif outcome in {'takeover_wait', 'takeover_during_stop'}:
                set_optimizer(1680, planned_vehicle='generic_ev')  # An adopted row for another charger is not authority.
                observe()
                await tick()
                assert writes == [7]  # No pending-slot rate write or Stop before expiry.
                trial['deadline'] = actions.time.monotonic() - 1
            observe(grid_w=240 if outcome == 'takeover_during_restore' else 0)
            await tick()
            assert writes == ([7, 0] if outcome == 'takeover_wait' else [7])
            assert not rig.runtime.get('_zero_export_active_retest')
            if outcome == 'takeover_adopted':
                set_optimizer(0)
                observe()
                await tick()
                assert writes == [7, 0]  # The ordinary adopted-zero decision can still Stop.
            observe()
            await tick()  # No legacy reopening, including after an authorised Stop at 0 A.
            assert writes == ([7, 0] if outcome in {'takeover_wait', 'takeover_adopted'} else [7])
            return
        if outcome == 'ownership':
            replace_owner()
        if outcome == 'stale':
            trial['deadline'] = actions.time.monotonic() - 1
        grid_w = {'shortfall': 240, 'severe_shortfall': 700, 'rollback_readback_fails': 240}.get(outcome, 0)
        observe(grid_w=grid_w, battery_w=240 if outcome == 'battery_support' else 0,
                age=60 if outcome == 'stale' else 0)
        await tick()
        stop_fallback = outcome in {'severe_shortfall', 'rollback_readback_fails'}
        rollback = outcome in {'shortfall', 'stale', 'battery_support'}
        assert writes == ([7, 0] if stop_fallback else [7, 6] if rollback else [7])
        if outcome == 'solar':
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('_zero_export_active_retest')
            await tick()  # Neither another current step nor an export release on accepted evidence.
            assert writes == [7]
        if rollback or stop_fallback:
            assert rig.runtime['current_amps'] == (0 if stop_fallback else 6)
            assert not rig.runtime.get('_zero_export_active_retest')
        if outcome == 'ownership':
            observe(grid_w=-480)
            await tick()
            assert writes == [7]  # The outgoing loop cannot borrow subsequent measured export.

    asyncio.run(scenario())
    if outcome not in {'legacy_release', 'takeover_after_rate_write'}:
        controller.start_charging.assert_not_awaited()
    if outcome not in {'optimizer', 'legacy_release'}:
        reconcile.assert_not_awaited()
        assert headroom.lease is None


@pytest.mark.parametrize('actuator', ['switch_only', 'input_number', 'sigen_number'])
def test_unshared_generic_keeps_ordinary_solar_dispatch_not_verified_rate_trial(rig, monkeypatch, actuator):
    from homeassistant.helpers import entity_registry

    options = {key: value for key, value in rig.entry.options.items() if not key.startswith('shared_loadpoint_')}
    amps_entity = {
        'switch_only': '', 'input_number': 'input_number.offline_limit', 'sigen_number': 'number.shared_ev_amps',
    }[actuator]
    options['generic_charger_amps_entity'] = amps_entity
    rig.entry.options = options
    params = rig.runtime['params']
    params.pop('active_logical_vehicle_id', None)
    params.pop('logical_vehicle_id', None)
    rig.runtime.pop('active_profile_id', None)
    params.update(shared_loadpoint_binding=False, charger_amps_entity=amps_entity,
                  voltage=240, phases=1, min_charge_amps=6, max_charge_amps=16, max_grid_import_kw=10)
    physical = 'generic_ev'
    rig.runtime.update(session_id='unshared-generic', current_amps=6, target_amps=6)
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                 session_id='unshared-generic')
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'household_buffer_kw': 0}
    restore_export = AsyncMock(return_value=False)
    data['solar_ev_headroom'] = SimpleNamespace(lease=None, saved={}, request=restore_export)
    lookup = rig.hass.states.get
    rig.hass.states.get = lambda key: lookup('number.shared_ev_amps' if key == 'input_number.offline_limit' else key)
    registry = {'number.shared_ev_amps': SimpleNamespace(
        platform='sigen', device_id='offline-evac', unique_id='offline_evac_ac_charger_output_current'),
        'sensor.shared_ev_power': SimpleNamespace(
            platform='sigen', device_id='offline-evac', unique_id='offline_evac_ac_charger_charging_power')}
    monkeypatch.setattr(entity_registry, 'async_get', lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now)
    rig.power.state = '1440'
    rig.power.last_reported = now
    rig.live.update(battery_soc=100, battery_power=0, grid_power=0, solar_power=1940, load_power=1940,
                    site_observed_at=now, evac_plant_observed_at=now, native_zero_export=True, is_curtailed=True)
    data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
        'last_update': now, 'evac_plant_observed_at': now, 'export_limit_kw': 0.,
        'solar_power': 1.94, 'grid_power': 0., 'battery_power': 0., 'load_power': 1.94, 'battery_level': 100,
    })

    async def scenario():
        if actuator == 'sigen_number':
            assert actions._is_sigen_evac_current_entity(rig.hass, amps_entity)
        assert actions._generic_evac_boost_observation(rig.hass, rig.entry, params) is None
        await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, physical)
        rig.hass.services.async_call.assert_not_awaited()
        restore_export.assert_awaited_once()  # Existing fallback still consults inverter policy.
        assert rig.runtime['current_amps'] == 6

        guarded = {**params, '_solar_rate_only': True, '_unmodeled_solar_write_ready': lambda: True}
        assert not await actions._set_vehicle_amps(rig.hass, rig.entry, physical, 7, guarded)
        rig.hass.services.async_call.assert_not_awaited()  # Even a Sigen number cannot borrow the shared guard.

        if actuator != 'switch_only':
            rig.live.update(grid_power=-480, solar_power=2420, native_zero_export=False, is_curtailed=False)
            await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, physical)
            current = [call.args[2]['value'] for call in rig.hass.services.async_call.await_args_list
                       if call.args[1] == 'set_value']
            assert current == [8]  # Normal dispatch uses real visible export, not the hidden-solar trial.
            assert rig.runtime['current_amps'] == 8
            assert rig.hass.states.get(amps_entity).state == '6'  # HA service success alone is not pilot readback.

    asyncio.run(scenario())
