"""EV outage hold consumes the Sigenergy plant poll, not estimated grid power."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_shared_loadpoint_action_guard import _Entry, _Hass
from test_sigenergy_ev_charger import charger_module


def test_sigenergy_outage_requires_a_terminal_plant_reading():
    from power_sync.automations.ev_grid_outage import ev_grid_outage_active

    hass, entry = _Hass(), _Entry()
    site = hass.data['power_sync'][entry.entry_id]
    site['tesla_coordinator'] = SimpleNamespace(data={'grid_status': 'Inactive'})
    assert not ev_grid_outage_active(hass, entry)
    plant = SimpleNamespace(last_update_success=True, data={'grid_power': 0, 'grid_sensor_connected': False})
    site['sigenergy_coordinator'] = plant
    assert not ev_grid_outage_active(hass, entry)
    for value in (True, '1', 6, None):
        plant.data['on_off_grid_status'] = value
        assert not ev_grid_outage_active(hass, entry)
    for code in (1, 2):
        plant.data['on_off_grid_status'] = code
        assert ev_grid_outage_active(hass, entry)
        plant.data['on_off_grid_status'] = None
        assert ev_grid_outage_active(hass, entry)
        plant.data['on_off_grid_status'] = 0
        plant.last_update_success = False
        assert ev_grid_outage_active(hass, entry)
        plant.last_update_success = True
        assert not ev_grid_outage_active(hass, entry)
    plant.data['on_off_grid_status'] = 2
    entry.options = {**entry.options, 'ev_pause_during_grid_outage': False}
    assert not ev_grid_outage_active(hass, entry)
    entry.options['ev_pause_during_grid_outage'] = True
    assert ev_grid_outage_active(hass, entry)
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={})
    assert not ev_grid_outage_active(hass, entry)


@pytest.mark.parametrize('backend', ['generic', 'sigenergy', 'evdc', 'tesla'])
@pytest.mark.parametrize('owner', ['scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus',
                                   'manual', 'manual_solar_surplus', 'solar_surplus', 'boost', 'external'])
def test_outage_only_covers_supported_automatic_modes(backend, owner):
    from power_sync.automations.ev_grid_outage import ev_outage_blocks_automatic_control

    hass, entry = _Hass(), _Entry()
    site = hass.data['power_sync'][entry.entry_id]
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 1})
    params = {'charger_type': 'sigenergy' if backend == 'evdc' else backend, 'owner_mode': owner}
    if backend == 'evdc':
        params['sigenergy_charger_type'] = 'evdc'
    assert ev_outage_blocks_automatic_control(hass, entry, params) == (
        backend in {'generic', 'sigenergy'} and owner in {'scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus'}
    )


@pytest.mark.parametrize('backend', ['generic', 'sigenergy', 'evdc', 'tesla'])
@pytest.mark.parametrize('owner', ['scheduled', 'manual', 'manual_solar_surplus', 'solar_surplus', 'boost', 'external'])
@pytest.mark.parametrize('activation', ['enabled', 'disabled', 'monitoring', 'on-grid'])
def test_outage_stop_all_opt_in_includes_supported_positive_writes(backend, owner, activation):
    from power_sync.automations.ev_grid_outage import ev_outage_blocks_automatic_control
    from test_shared_loadpoint_action_guard import actions

    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': activation != 'disabled',
                     'ev_pause_during_grid_outage': False, 'monitoring_mode': activation == 'monitoring'}
    site = hass.data['power_sync'][entry.entry_id]
    plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True,
        data={'on_off_grid_status': int(activation != 'on-grid')})
    params = {'charger_type': 'sigenergy' if backend == 'evdc' else backend, 'owner_mode': owner}
    if backend == 'evdc':
        params['sigenergy_charger_type'] = 'evdc'
    supported = backend in {'generic', 'sigenergy'}
    positive = actions._shared_positive_write_guard(hass, entry, params, amps=6)
    zero = actions._shared_positive_write_guard(hass, entry, params, amps=0)
    assert ev_outage_blocks_automatic_control(hass, entry, params) == (supported and activation == 'enabled')
    assert positive() != (supported and activation == 'enabled')
    assert zero()
    # The adapter has already prepared the write when the bypassable status changes.
    plant.data['on_off_grid_status'] = 2
    assert positive() != (supported and activation in {'enabled', 'on-grid'})
    plant.data['on_off_grid_status'] = 0
    assert positive()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus',
                                 'solar_surplus', 'manual', 'boost', 'adopted', 'replaced', 'unowned',
                                 'selector_changed', 'on_grid', 'opt_out_after_dispatch'])
def test_outage_stops_only_the_exact_managed_session(monkeypatch, backend, case):
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        owner = 'scheduled' if case in {'adopted', 'replaced', 'unowned', 'selector_changed', 'on_grid',
                                        'opt_out_after_dispatch'} else case
        params['owner_mode'] = owner
        lease['owner_mode'] = owner
        runtime.update(ownership=lease, charging_started=True)
        site = hass.data['power_sync'][entry.entry_id]
        site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True,
            data={'on_off_grid_status': int(case != 'on_grid')})
        if case == 'adopted':
            lease['adoption_provenance'] = 'observed_external_session'
        elif case == 'replaced':
            ownership.claim_ev_ownership(hass, entry, physical, owner_mode='manual',
                session_id='replacement', extra={'active_profile_id': 'shared_ev_profile_a'})
        elif case == 'unowned':
            ownership.release_ev_ownership(hass, entry, physical)
        elif case == 'selector_changed':
            hass.states.get('sensor.connected_vehicle').state = 'tesla'
        expected = case in {'scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus', 'opt_out_after_dispatch'}
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        before = ownership.get_ev_ownership(hass, entry, physical)[1]
        await actions.async_stop_owned_ev_charging_for_outage(hass, entry)
        await actions.async_stop_owned_ev_charging_for_outage(hass, entry)
        assert actions.is_shared_stop_fenced(hass, entry, physical) is expected
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is before
        if backend == 'generic':
            assert [call.args[:2] for call in hass.services.async_call.await_args_list] == (
                [('switch', 'turn_off')] if expected else [])
        else:
            assert controller.stop_charging.await_count == int(expected)
            controller.start_charging.assert_not_awaited()
        if not expected:
            return
        assert store.saved['_shared_pending_stops'][physical]['dispatch_at'] is not None
        # Restoring the grid or opting out does not abandon a dispatched Stop.
        if case == 'opt_out_after_dispatch':
            entry.options = {**entry.options, 'ev_pause_during_grid_outage': False}
        else:
            site['sigenergy_coordinator'].data['on_off_grid_status'] = 0
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        if backend == 'generic':
            get = hass.states.get
            sample = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
                                     last_reported=datetime.now(timezone.utc))
            hass.states.get = lambda entity: sample if entity == 'sensor.shared_ev_power' else get(entity)
        else:
            controller._read_input_registers.return_value = [2] + [0] * 11
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is None

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_outage_stops_a_standalone_scheduled_session_without_inventing_a_shared_lease(monkeypatch, backend):
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, _, physical, params, runtime, lease = setup(backend)
        entry.options = {key: value for key, value in entry.options.items() if not key.startswith('shared_loadpoint_')}
        for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
            params.pop(field, None)
        lease.pop('active_profile_id', None)
        params.update(owner_mode='scheduled', dynamic_mode='battery_target')
        lease['owner_mode'] = 'scheduled'
        runtime.update(ownership=lease, charging_started=True)
        estate = SimpleNamespace(is_charging=True, charging_generation=2)
        reasons = []
        executor = SimpleNamespace(config_entry=entry, _state=estate, _active_shared_profile_id=None,
                                   _clear_preserve_home_battery_intent=reasons.append)
        monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'get_ev_charging_coordinator', lambda: None)
        site = hass.data['power_sync'][entry.entry_id]
        site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 2})
        controller = FakeEvac()
        controller._shared_write_authorized = lambda: True
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        await actions.async_stop_owned_ev_charging_for_outage(hass, entry)
        await actions.async_stop_owned_ev_charging_for_outage(hass, entry)
        assert not estate.is_charging and reasons == ['Off-grid Stop accepted']
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
        if backend == 'generic':
            assert [call.args[:2] for call in hass.services.async_call.await_args_list] == [('switch', 'turn_off')]
        else:
            controller.stop_charging.assert_awaited_once()

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('change', ['none', 'restore', 'opt_out'])
def test_queued_outage_stop_rechecks_at_dispatch(monkeypatch, charger_module, backend, shared, change):
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import setup

    async def run():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        if not shared:
            entry.options = {key: val for key, val in entry.options.items() if not key.startswith('shared_loadpoint_')}
            for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
                params.pop(field, None)
            lease.pop('active_profile_id', None)
        params.update(owner_mode='scheduled', dynamic_mode='battery_target')
        lease['owner_mode'] = 'scheduled'
        cancel = Mock()
        runtime.update(ownership=lease, charging_started=True, cancel_timer=cancel)
        monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: None)
        site = hass.data['power_sync'][entry.entry_id]
        plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 1})
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause():
            entered.set()
            await release.wait()

        if backend == 'sigenergy':
            controller = charger_module.SigenergyEVChargerController(host='charger.invalid', charger_type='evac')
            write = AsyncMock(return_value=SimpleNamespace(isError=lambda: False))
            controller._client = SimpleNamespace(connected=True, write_registers=write)
            controller.connect = AsyncMock(return_value=True)
            controller.disconnect = AsyncMock()
            register_write = controller._write_holding_registers

            async def gated_write(*args, **kwargs):
                await pause()
                return await register_write(*args, **kwargs)

            controller._write_holding_registers = gated_write
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        else:
            resolve = actions._resolve_shared_loadpoint_direct_command

            async def gated_resolve(*args, **kwargs):
                result = await resolve(*args, **kwargs)
                if 'acquire_shared_lease' not in kwargs and kwargs.get('require_live_shared_profile_soc') is False:
                    await pause()
                return result

            monkeypatch.setattr(actions, '_resolve_shared_loadpoint_direct_command', gated_resolve)

        task = asyncio.create_task(actions.async_stop_owned_ev_charging_for_outage(hass, entry))
        await asyncio.wait_for(entered.wait(), 1)
        if change == 'restore':
            plant.data['on_off_grid_status'] = 0
        elif change == 'opt_out':
            entry.options = {**entry.options, 'ev_pause_during_grid_outage': False}
        release.set()
        await asyncio.wait_for(task, 1)
        dispatched = change == 'none'
        if backend == 'sigenergy':
            assert write.await_count == int(dispatched)
            if dispatched:
                assert write.await_args_list[0].kwargs['values'] == [controller.EVAC_COMMAND_STOP]
        else:
            assert [call.args[:2] for call in hass.services.async_call.await_args_list] == (
                [('switch', 'turn_off')] if dispatched else [])
        assert cancel.call_count == int(dispatched)
        assert actions.is_shared_stop_fenced(hass, entry, physical) == (shared and dispatched)
        if not dispatched:
            assert runtime['active'] and actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
            assert physical not in (store.saved or {}).get('_shared_pending_stops', {})

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()
