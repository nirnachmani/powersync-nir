"""EV outage hold consumes the Sigenergy plant poll, not estimated grid power."""
import asyncio
from datetime import datetime, timedelta, timezone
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
@pytest.mark.parametrize('enabled', [False, True])
def test_manual_start_is_fenced_if_the_grid_fails_before_the_write(monkeypatch, backend, enabled):
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, _, physical, params, _, _ = setup(backend)
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
        entry.options['ev_stop_all_during_grid_outage'] = enabled
        for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
            params.pop(field, None)
        params.update(owner_mode='manual')
        if backend == 'generic':
            hass.states.get('switch.shared_ev').state = 'off'
        ownership.release_ev_ownership(hass, entry, physical)
        actions._dynamic_ev_state.pop(entry.entry_id)
        plant = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 0})
        hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = plant
        controller = FakeEvac()
        controller._shared_write_authorized = lambda: True
        writes = []

        async def native_start(**_):
            plant.data['on_off_grid_status'] = 1
            if not controller._shared_write_authorized():
                return False
            writes.append('evac')
            return True

        async def wake(*_, **__):
            if backend == 'generic':
                plant.data['on_off_grid_status'] = 1
            return True

        controller.start_charging.side_effect = native_start
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        monkeypatch.setattr(actions, '_run_pre_charge_wake_sequence', wake)
        assert await actions._action_start_ev_charging(hass, entry, params) is (not enabled)
        assert writes == (['evac'] if backend == 'sigenergy' and not enabled else [])
        assert [call.args[:2] for call in hass.services.async_call.await_args_list] == (
            [('switch', 'turn_on')] if backend == 'generic' and not enabled else [])

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('owner', ['manual', 'boost', 'solar_surplus'])
@pytest.mark.parametrize('backend,boundary', [
    ('generic', 'wake'), ('generic', 'rate'), ('generic', 'start'),
    ('sigenergy', 'rate'), ('sigenergy', 'start'),
])
def test_late_outage_at_actuator_boundary(monkeypatch, charger_module, backend, enabled, owner, boundary):
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import setup

    async def run():
        hass, entry, _, physical, params, _, _ = setup(backend)
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
        entry.options['ev_stop_all_during_grid_outage'] = enabled
        for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
            params.pop(field, None)
        params.update(owner_mode=owner, dynamic_mode='solar_surplus' if owner == 'solar_surplus' else 'battery_target')
        ownership.release_ev_ownership(hass, entry, physical)
        actions._dynamic_ev_state.pop(entry.entry_id)
        plant = hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = SimpleNamespace(
            last_update_success=True, data={'on_off_grid_status': 0})
        visited = []
        writes = []

        def island(stage):
            if stage == boundary:
                visited.append(stage)
                plant.data['on_off_grid_status'] = 1

        if backend == 'sigenergy':
            controller = charger_module.SigenergyEVChargerController(host='charger.invalid', charger_type='evac')

            async def write_registers(*, address, values, **_):
                writes.append('rate' if address == controller.REG_EVAC_OUTPUT_CURRENT else 'start')
                return SimpleNamespace(isError=lambda: False)

            controller._client = SimpleNamespace(connected=True, write_registers=write_registers)
            controller.connect = AsyncMock(return_value=True)
            controller.disconnect = AsyncMock()
            original_write = controller._write_holding_registers

            async def write(address, values):
                island('rate' if address == controller.REG_EVAC_OUTPUT_CURRENT else 'start')
                return await original_write(address, values)

            controller._write_holding_registers = write
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        else:
            params.update(charger_power_entity='sensor.shared_ev_power', pre_charge_wake_entity='button.ev_wake',
                          pre_charge_wake_duration_seconds=0)
            hass.states.get('switch.shared_ev').state = 'off'
            get = hass.states.get
            hass.states.get = lambda entity: SimpleNamespace(state='unknown') if entity == 'button.ev_wake' else get(entity)
            wake_duration = actions._pre_charge_wake_duration
            set_rate = actions._set_generic_charger_amps_entity
            start = actions._start_generic_charger_switch

            def duration(config):
                island('wake')
                return wake_duration(config)

            async def rate(*args, **kwargs):
                island('rate')
                return await set_rate(*args, **kwargs)

            async def start_switch(*args, **kwargs):
                island('start')
                return await start(*args, **kwargs)

            async def service(domain, action, *_args, **_kwargs):
                event = {('button', 'press'): 'wake', ('number', 'set_value'): 'rate',
                         ('switch', 'turn_on'): 'start'}.get((domain, action))
                if event:
                    writes.append(event)

            monkeypatch.setattr(actions, '_pre_charge_wake_duration', duration)
            monkeypatch.setattr(actions, '_set_generic_charger_amps_entity', rate)
            monkeypatch.setattr(actions, '_start_generic_charger_switch', start_switch)
            hass.services.async_call.side_effect = service

        # Manual, Boost and Solar Surplus meet at this physical rate/Start
        # command; keep the real adapter and vary the actual owner mode.
        await actions._set_vehicle_amps(hass, entry, physical, 6, params)
        sequence = ['wake', 'rate', 'start'] if backend == 'generic' else ['rate', 'start']
        assert visited == [boundary]
        assert writes == (sequence[:sequence.index(boundary)] if enabled else sequence)

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus',
                                 'solar_surplus', 'manual', 'boost', 'adopted', 'replaced', 'unowned',
                                 'selector_changed', 'on_grid', 'opt_out_after_dispatch', 'stop_all_restored',
                                 'stop_all_revoked'])
def test_outage_stops_only_the_exact_managed_session(monkeypatch, backend, case):
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        if case.startswith('stop_all'):
            entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': True}
        owner = 'scheduled' if case in {'adopted', 'replaced', 'unowned', 'selector_changed', 'on_grid',
                                        'opt_out_after_dispatch'} else case
        if case.startswith('stop_all'):
            owner = 'boost'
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
        expected = case in {'scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus', 'opt_out_after_dispatch',
                            'stop_all_restored', 'stop_all_revoked'}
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
        elif case == 'stop_all_revoked':
            entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': False}
        else:
            site['sigenergy_coordinator'].data['on_off_grid_status'] = 0
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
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
        if backend == 'generic':
            assert [call.args[:2] for call in hass.services.async_call.await_args_list] == [('switch', 'turn_off')]
        else:
            controller.stop_charging.assert_awaited_once()
            controller.start_charging.assert_not_awaited()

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
@pytest.mark.parametrize('case', ['charging', 'tracked_at_zero', 'off', 'monitoring', 'unknown', 'stale_or_failed',
                                 'grid_returns', 'replacement', 'selector_changes'])
def test_observed_outage_stop_tracks_the_exact_home_loadpoint(monkeypatch, backend, shared, case):
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        if not shared:
            entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
            for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
                params.pop(field, None)
        entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': case != 'off',
                         'monitoring_mode': case == 'monitoring'}
        if case == 'tracked_at_zero':
            runtime.update(ownership=lease, charging_started=False, current_amps=0)
        else:
            ownership.release_ev_ownership(hass, entry, physical)
            actions._dynamic_ev_state.pop(entry.entry_id)
        site = hass.data['power_sync'][entry.entry_id]
        plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True,
            data={'on_off_grid_status': 1 if case != 'unknown' else None})
        controller = FakeEvac()
        meter = SimpleNamespace(state='1500', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        if case == 'stale_or_failed':
            meter.last_reported -= timedelta(minutes=10)
        get = hass.states.get
        hass.states.get = lambda key: meter if key == 'sensor.shared_ev_power' else get(key)
        writes = []
        replaced = None

        def change():
            nonlocal replaced
            if case == 'grid_returns':
                plant.data['on_off_grid_status'] = 0
            if case == 'replacement':
                replaced = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='manual',
                    session_id='replacement', extra={'active_profile_id': 'shared_ev_profile_a'} if shared else None)
            if case == 'selector_changes' and shared:
                get('sensor.connected_vehicle').state = 'tesla'

        async def read_state():
            change()
            if case == 'stale_or_failed':
                return None
            return SimpleNamespace(charger_type='evac', raw_state=5, is_charging=True, power_kw=1.5)

        async def stop():
            if not controller._shared_write_authorized():
                return False
            writes.append('evac')
            return True

        async def service(domain, command, *args, **kwargs):
            writes.append((domain, command))

        if backend == 'generic':
            old = ev_planner._generic_charger_charge_state
            changed = False

            def observe(*args):
                nonlocal changed
                evidence = old(*args)
                if not changed and evidence:
                    changed = True
                    change()
                return evidence

            monkeypatch.setattr(ev_planner, '_generic_charger_charge_state', observe)
        monkeypatch.setattr(controller, 'read_state', AsyncMock(side_effect=read_state), raising=False)
        controller.stop_charging.side_effect = stop
        hass.services.async_call.side_effect = service
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        expected = case in {'charging', 'tracked_at_zero'} or (case == 'selector_changes' and not shared)
        if expected:
            await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == (['evac' if backend == 'sigenergy' else ('switch', 'turn_off')] if expected else [])
        assert actions.is_shared_stop_fenced(hass, entry, physical) == (expected and shared)
        if expected and shared:
            assert store.saved['_shared_pending_stops'][physical]['dispatch_at'] is not None
        if case == 'replacement':
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is replaced
        controller.start_charging.assert_not_awaited()

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('accepted', [False, True])
@pytest.mark.parametrize('revocation', [None, 'restore', 'opt_out'])
def test_standalone_observed_outage_retry_requires_fresh_draw(monkeypatch, backend, accepted, revocation):
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def run():
        hass, entry, _, physical, _, _, _ = setup(backend)
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
        entry.options['ev_stop_all_during_grid_outage'] = True
        ownership.release_ev_ownership(hass, entry, physical)
        actions._dynamic_ev_state.pop(entry.entry_id)
        site = hass.data['power_sync'][entry.entry_id]
        plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 1})
        monotonic = 1000
        monkeypatch.setattr(actions, 'time', SimpleNamespace(monotonic=lambda: monotonic))
        evidence = True
        writes = []
        controller = FakeEvac()
        queued, release = asyncio.Event(), asyncio.Event()
        gate_retry = False

        async def read_state():
            if evidence is None:
                return None
            return SimpleNamespace(charger_type='evac', raw_state=5 if evidence else 2,
                                   is_charging=evidence, power_kw=1.5 if evidence else 0.)

        async def stop():
            if gate_retry:
                queued.set()
                await release.wait()
            if not controller._shared_write_authorized():
                return False
            writes.append(monotonic)
            return accepted

        async def service(domain, command, *args, **kwargs):
            assert (domain, command) == ('switch', 'turn_off')
            writes.append(monotonic)
            if not accepted:
                raise RuntimeError('no Stop acknowledgement')

        monkeypatch.setattr(ev_planner, '_generic_charger_charge_state', lambda *_: evidence)
        resolve = actions._resolve_shared_loadpoint_direct_command

        async def resolve_before_write(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            if gate_retry and kwargs.get('require_live_shared_profile_soc') is False:
                queued.set()
                await release.wait()
            return result

        monkeypatch.setattr(actions, '_resolve_shared_loadpoint_direct_command', resolve_before_write)
        monkeypatch.setattr(controller, 'read_state', AsyncMock(side_effect=read_state), raising=False)
        controller.stop_charging.side_effect = stop
        hass.services.async_call.side_effect = service
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: controller)
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == [1000]
        due = 1300 if accepted else 1060
        monotonic = due - 1
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == [1000]
        evidence = None
        monotonic = due
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == [1000]
        evidence = True
        if revocation:
            gate_retry = True
            task = asyncio.create_task(actions.async_stop_observed_ev_charging_for_outage(hass, entry))
            await asyncio.wait_for(queued.wait(), 1)
            if revocation == 'restore':
                plant.data['on_off_grid_status'] = 0
            else:
                entry.options['ev_stop_all_during_grid_outage'] = False
            release.set()
            await asyncio.wait_for(task, 1)
            gate_retry = False
            await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
            assert writes == [1000] and not site.get('_ev_outage_observed_stops')
            controller.start_charging.assert_not_awaited()
            assert not actions._dynamic_ev_state.get(entry.entry_id)
            return
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == [1000, due]
        evidence = False
        monotonic += 1
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        evidence = True
        monotonic += 1
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert writes == [1000, due, due + 2]  # A newly observed charge resets the interval.

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('eligible', [False, True])
def test_restored_grid_allows_a_new_scheduled_decision_not_an_external_restart(monkeypatch, eligible):
    from power_sync.automations.ev_grid_outage import configured_ev_outage_hold
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import setup

    async def run():
        hass, entry, store, physical, params, _, _ = setup('generic')
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
        entry.options.update(ev_stop_all_during_grid_outage=True, ev_pause_during_grid_outage=False)
        for field in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
            params.pop(field, None)
        ownership.release_ev_ownership(hass, entry, physical)
        actions._dynamic_ev_state.pop(entry.entry_id)
        now = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        store._data['scheduled_charging'] = {'enabled': True, 'start_time': '11:00', 'end_time': '14:00',
                                            'max_price_cents': 20}
        site = hass.data['power_sync'][entry.entry_id]
        plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 1})
        switch = hass.states.get('switch.shared_ev')
        meter = SimpleNamespace(state='1500', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        get = hass.states.get
        hass.states.get = lambda key: meter if key == 'sensor.shared_ev_power' else get(key)
        commands = []

        async def service(domain, command, *_args, **_kwargs):
            if domain == 'switch':
                commands.append(command)
                switch.state = 'on' if command == 'turn_on' else 'off'
                meter.state = '1500' if command == 'turn_on' else '0'

        hass.services.async_call.side_effect = service
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert commands == ['turn_off'] and configured_ev_outage_hold(hass, entry)
        plant.data['on_off_grid_status'] = None
        assert configured_ev_outage_hold(hass, entry)
        plant.data['on_off_grid_status'] = 0
        await actions.async_stop_observed_ev_charging_for_outage(hass, entry)
        assert commands == ['turn_off'] and not configured_ev_outage_hold(hass, entry)
        assert not actions._dynamic_ev_state.get(entry.entry_id)

        schedule = ev_planner.ScheduledChargingExecutor(hass, entry)
        allowed, _, mode = await schedule.get_charging_decision(18 if eligible else 25)
        assert allowed is eligible
        if allowed:
            assert mode == 'scheduled'
            assert await actions._action_start_ev_charging(hass, entry, {**params, 'owner_mode': mode})
        assert commands == (['turn_off', 'turn_on'] if eligible else ['turn_off'])

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('change', ['none', 'restore', 'opt_out', 'stop_all_on', 'stop_all_revoked'])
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
        owner = 'manual' if change.startswith('stop_all') else 'scheduled'
        if owner == 'manual':
            entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': True}
        params.update(owner_mode=owner, dynamic_mode='battery_target')
        lease['owner_mode'] = owner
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
        elif change == 'stop_all_revoked':
            entry.options = {**entry.options, 'ev_stop_all_during_grid_outage': False}
        release.set()
        await asyncio.wait_for(task, 1)
        dispatched = change in {'none', 'stop_all_on'}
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
