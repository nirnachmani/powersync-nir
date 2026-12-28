"""Production-path shared pauses: physical dispatch, readback, and ownership."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_shared_loadpoint_action_guard import _Entry, _Hass, _generic_params, actions, ownership
from test_shared_stop_storage import Store


@pytest.fixture(autouse=True)
def clean_runtime():
    actions._dynamic_ev_state.clear()
    yield
    actions._dynamic_ev_state.clear()


def setup(charger):
    hass, entry = _Hass(), _Entry()
    hass.states.async_all = lambda: []
    store = Store()
    hass.data['power_sync'][entry.entry_id]['automation_store'] = store
    physical = 'sigenergy_charger' if charger == 'sigenergy' else 'generic_ev'
    params = {**(_generic_params() if charger == 'generic' else {'charger_type': 'sigenergy'}),
              'vehicle_id': physical, 'logical_vehicle_id': 'shared_ev_profile_a',
              'active_logical_vehicle_id': 'shared_ev_profile_a', 'shared_loadpoint_binding': True,
              'owner_mode': 'solar_surplus', 'dynamic_mode': 'solar_surplus'}
    if charger == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid'}
    runtime = {'active': True, 'params': params, 'active_profile_id': 'shared_ev_profile_a',
               'session_id': None, 'current_amps': 6, 'cancel_timer': lambda: None}
    actions._dynamic_ev_state[entry.entry_id] = {physical: runtime}
    ownership.claim_ev_ownership(hass, entry, physical, owner_mode='solar_surplus',
                                 extra={'active_profile_id': 'shared_ev_profile_a'})
    lease = ownership.get_ev_ownership(hass, entry, physical)[1]
    return hass, entry, store, physical, params, runtime, lease


class FakeEvac:
    def __init__(self):
        self._shared_write_authorized = lambda: False
        self.connect = AsyncMock(return_value=True)
        self.disconnect = AsyncMock()
        self._read_input_registers = AsyncMock(return_value=None)
        self.stop_charging = AsyncMock(side_effect=self.stop)
        self.set_charging_amps = AsyncMock(side_effect=self.set_amps)
        self.start_charging = AsyncMock(side_effect=self.start)
        self.set_verified_evac_charging_amps = AsyncMock(side_effect=self.set_verified_amps)

    async def stop(self):
        assert self._shared_write_authorized()
        return True

    async def set_amps(self, amps):
        assert self._shared_write_authorized()
        return True

    async def set_verified_amps(self, amps):
        return amps if await self.set_charging_amps(amps) else None

    async def start(self, amps=None):
        assert self._shared_write_authorized()
        return True


def test_evac_dynamic_pause_invalid_then_idle_retains_exact_runtime_and_lease(monkeypatch):
    async def scenario():
        hass, entry, store, physical, params, runtime, lease = setup('sigenergy')
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        await asyncio.wait_for(actions._set_vehicle_amps(hass, entry, physical, 0, params), 2)
        controller.stop_charging.assert_awaited_once_with()
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert store.saved['_shared_pending_stops'][physical]['dispatch_at'] is not None
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert controller._read_input_registers.await_count >= 1
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert not await actions._set_vehicle_amps(hass, entry, physical, 6, params)
        controller.set_charging_amps.assert_not_awaited()
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
        assert runtime['active']
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
        assert await actions._set_vehicle_amps(hass, entry, physical, 6, params)
        controller.set_charging_amps.assert_awaited_once_with(6)
        controller.start_charging.assert_awaited_once_with(amps=None)
        controller.stop_charging.assert_awaited_once_with()
    asyncio.run(scenario())


def test_confirmed_native_smart_pause_reports_idle_without_losing_controller(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from importlib import import_module
    from types import SimpleNamespace
    from test_ev_load_profile_bucketing import _extract_coordinator_method

    planner = import_module('power_sync.automations.ev_charging_planner')

    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup('sigenergy')
        profile = params['active_logical_vehicle_id']
        params.update(owner_mode='smart_schedule', dynamic_mode='battery_target', sigenergy_charger_type='evac')
        entry.options['shared_loadpoint_profile_a_soc_entity'] = 'sensor.tank_soc'
        original_get = hass.states.get
        soc = _Hass(profile_a_soc='35').states.get('sensor.tank_soc')
        hass.states.get = lambda entity: soc if entity == 'sensor.tank_soc' else original_get(entity)
        lease.update(owner_mode='smart_schedule', session_id='session')
        runtime.update(charging_started=True, session_id='session')
        observed_at = datetime.now(timezone.utc)
        hass.states.get('sensor.connected_vehicle').last_changed = observed_at - timedelta(minutes=5)
        monkeypatch.setattr(planner.dt_util, 'now', lambda: datetime.now(timezone.utc))
        monkeypatch.setattr(planner.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
        monkeypatch.setattr(planner.dt_util, 'UTC', timezone.utc, raising=False)
        monkeypatch.setattr(planner.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
        data = hass.data['power_sync'][entry.entry_id]
        data['dynamic_ev_state'] = actions._dynamic_ev_state[entry.entry_id]
        data['observed_sigenergy_charger_state'] = SimpleNamespace(
            charger_type='evac', status='c1', is_connected=True, is_charging=True, power_kw=1.38,
        )
        data['observed_sigenergy_charger_state_at'] = observed_at
        executor = planner.AutoScheduleExecutor(hass, entry, planner.ChargingPlanner(hass, entry))
        executor._settings[profile] = planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, charger_type='sigenergy')
        state = executor.get_state(profile)
        state.is_charging = True
        state.last_decision = 'charging'
        slots = [observed_at + timedelta(minutes=5*i) for i in range(3)]
        state.current_plan = planner.ChargingPlan(profile, 35, 50, slots[1].isoformat(), .60, windows=[
            planner.PlannedChargingWindow(slots[0].isoformat(), slots[1].isoformat(),
                                          'grid_offpeak', 7.36, .6, 25., 'legacy'),
        ])
        state.current_plan.charger_power_kw = 7.36
        monkeypatch.setattr(planner, 'get_auto_schedule_executor', lambda: executor)
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
                                      _config=SimpleNamespace(interval_minutes=5))
        build = _extract_coordinator_method('_build_ev_charge_plan')
        assert executor.get_all_states()[profile]['is_charging']
        assert build(coordinator, slots, retail_import_prices=[.25]*3)[0].initially_charging
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        await actions._set_vehicle_amps(hass, entry, physical, 0, params)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert executor.get_all_states()[profile]['is_charging']  # No idle proof yet.
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
        assert runtime['current_amps'] == 0
        assert not executor.get_all_states()[profile]['is_charging']
        assert executor.get_all_states()[profile]['last_decision'] == 'waiting'
        assert not build(coordinator, slots, retail_import_prices=[.25]*3)[0].initially_charging
        assert await actions._set_vehicle_amps(hass, entry, physical, 6, params)
        controller.start_charging.assert_awaited_once_with(amps=None)
        runtime.update(current_amps=6, target_amps=6)
        assert not executor.get_all_states()[profile]['is_charging']  # Command ACK is not draw.
        data['session_manager'] = SimpleNamespace(active_sessions={physical: SimpleNamespace(
            id='session', pending=False, logical_vehicle_id=profile, loadpoint_id=physical,
        )})
        reconcile = import_module('power_sync.automations.external_session_reconciler')
        data['observed_sigenergy_charger_state'].raw_state = 4
        params['notify_on_start'] = False
        data['_shared_start_receipts'][physical]['notify'] = False
        await reconcile.reconcile_selected_shared_loadpoint_cycle(hass, entry,
            read_evac_state=AsyncMock(return_value=data['observed_sigenergy_charger_state']))
        assert not runtime.get('_shared_start_waiting')
        data['observed_sigenergy_charger_state_at'] = datetime.now(timezone.utc)
        assert executor.get_all_states()[profile]['is_charging']
        assert build(coordinator, slots, retail_import_prices=[.25]*3)[0].initially_charging
        controller.stop_charging.assert_awaited_once()

    asyncio.run(scenario())


def test_evac_pause_blocks_concurrent_resume_until_dispatch_and_idle(monkeypatch):
    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup('sigenergy')
        controller = FakeEvac()
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed_stop():
            assert controller._shared_write_authorized()
            entered.set()
            await release.wait()
            return True
        controller.stop_charging.side_effect = delayed_stop
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        pause = asyncio.create_task(actions._set_vehicle_amps(hass, entry, physical, 0, params))
        await asyncio.wait_for(entered.wait(), 2)
        resume = asyncio.create_task(actions._set_vehicle_amps(hass, entry, physical, 6, params))
        await asyncio.sleep(0)
        controller.set_charging_amps.assert_not_awaited()
        release.set()
        await asyncio.wait_for(pause, 2)
        assert not await asyncio.wait_for(resume, 2)
        controller.stop_charging.assert_awaited_once_with()
        controller.set_charging_amps.assert_not_awaited()
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
    asyncio.run(scenario())


def test_evac_pause_restart_recovers_fence_without_redispatch(monkeypatch):
    async def scenario():
        hass, entry, store, physical, params, _, _ = setup('sigenergy')
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        await actions._set_vehicle_amps(hass, entry, physical, 0, params)
        controller.stop_charging.assert_awaited_once_with()
        generation = store.saved['_shared_pending_stops'][physical]['generation']
        restored = _Hass()
        restored.states.async_all = lambda: []
        restored.data['power_sync'][entry.entry_id]['automation_store'] = Store(deepcopy(store.saved))
        actions._dynamic_ev_state.clear()
        await actions.async_load_pending_shared_stops(restored, entry)
        assert actions.is_shared_stop_fenced(restored, entry, physical)
        assert actions._dynamic_ev_state[entry.entry_id][physical]['pending_stop']['record']['generation'] == generation
        await actions.async_reconcile_pending_shared_stops(restored, entry)
        assert actions.is_shared_stop_fenced(restored, entry, physical)
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(restored, entry)
        assert not actions.is_shared_stop_fenced(restored, entry, physical)
        controller.stop_charging.assert_awaited_once_with()
        assert ownership.get_ev_ownership(restored, entry, physical)[1] is None
    asyncio.run(scenario())


@pytest.mark.parametrize('charger', ['generic', 'sigenergy'])
def test_positive_phase_clamp_to_zero_fences_before_physical_stop(monkeypatch, charger):
    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup(charger)
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        monkeypatch.setattr(actions, '_phase_load_management_applies', lambda *a: True)
        clamp = AsyncMock(return_value=0)
        monkeypatch.setattr(actions, '_phase_load_managed_target_amps', clamp)
        await asyncio.wait_for(actions._set_vehicle_amps(hass, entry, physical, 6, params), 2)
        assert clamp.await_count >= 1
        if charger == 'generic':
            hass.services.async_call.assert_awaited_once_with('switch', 'turn_off', {'entity_id': 'switch.shared_ev'}, blocking=True)
        else:
            controller.stop_charging.assert_awaited_once_with()
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
    asyncio.run(scenario())


@pytest.mark.parametrize(('charger', 'loss'), [
    (charger, loss) for charger in ('generic', 'sigenergy')
    for loss in ('reduce', 'stop', 'replacement', 'replacement_before_rate')
] + [('generic', 'switch_only')])
def test_running_shared_zero_import_writes_only_to_the_original_session(monkeypatch, charger, loss):
    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup(charger)
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        now = datetime.now(timezone.utc)
        monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now)
        runtime.update(charging_started=True, current_amps=10, session_id='running')
        lease['session_id'] = 'running'
        params.update(voltage=230, phases=1)
        entry.version = 11
        entry.options = {**entry.options, 'optimization_max_grid_import_w': 0}
        enough_for_8a = loss in ('reduce', 'switch_only', 'replacement_before_rate')
        site = dict(grid_power=0.46 if enough_for_8a else 1.38, solar_power=4., battery_power=0.,
                    last_update=now, evac_plant_observed_at=now, evac_site_observed_at=now,
                    evac_power_at_site_sample=2.3)
        if charger == 'generic':
            entry.options['generic_charger_power_entity'] = 'sensor.shared_power'
            meter = SimpleNamespace(state='2300', attributes={'unit_of_measurement': 'W'}, last_reported=now)
            original_get = hass.states.get
            hass.states.get = lambda entity: meter if entity == 'sensor.shared_power' else original_get(entity)
        if loss == 'switch_only':
            entry.options.pop('generic_charger_amps_entity')
            params.pop('charger_amps_entity')
        hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = SimpleNamespace(
            data=site, last_update_success=True,
        )

        replacement = dict(lease)

        def replace_lease():
            ownership.get_ev_ownerships(hass, entry)[physical] = replacement

        if loss == 'replacement':
            original_io = actions._set_vehicle_amps_io

            async def replace_at_lock_handoff(*args, **kwargs):
                decision = await original_io(*args, **kwargs)
                # The I/O decision is already made. A replacement lease for
                # the same profile and owner family must not inherit the stop.
                replace_lease()
                return decision

            monkeypatch.setattr(actions, '_set_vehicle_amps_io', replace_at_lock_handoff)
        elif loss == 'replacement_before_rate':
            if charger == 'generic':
                async def replace_during_wake(*_args, **_kwargs):
                    replace_lease()
                    return True

                monkeypatch.setattr(actions, '_run_pre_charge_wake_sequence', replace_during_wake)
            else:
                async def replace_before_modbus_write(amps):
                    replace_lease()
                    return await controller.set_verified_amps(amps) if controller._shared_write_authorized() else None

                controller.set_verified_evac_charging_amps.side_effect = replace_before_modbus_write

        result = await actions._set_vehicle_amps(hass, entry, physical, 6 if loss == 'switch_only' else 10, params)
        if loss == 'reduce':
            assert result is True
            assert actions._phase_applied_amps(params, 10) == 8
            if charger == 'generic':
                hass.services.async_call.assert_awaited_once_with(
                    'number', 'set_value', {'entity_id': 'number.shared_ev_amps', 'value': 8}, blocking=True,
                )
            else:
                controller.set_charging_amps.assert_awaited_once_with(8)
            assert not actions.is_shared_stop_fenced(hass, entry, physical)
        elif loss in ('stop', 'switch_only'):
            if charger == 'generic':
                hass.services.async_call.assert_awaited_once_with(
                    'switch', 'turn_off', {'entity_id': 'switch.shared_ev'}, blocking=True,
                )
            else:
                controller.stop_charging.assert_awaited_once_with()
            controller.set_charging_amps.assert_not_awaited()
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
        else:
            hass.services.async_call.assert_not_awaited()
            controller.set_charging_amps.assert_not_awaited()
            controller.stop_charging.assert_not_awaited()
            assert result is False
            assert not actions.is_shared_stop_fenced(hass, entry, physical)
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
        controller.start_charging.assert_not_awaited()

    asyncio.run(scenario())


def test_evac_shared_stop_refuses_missing_dispatch_context(monkeypatch):
    async def scenario():
        hass, entry, _, _, params, _, _ = setup('sigenergy')
        controller = FakeEvac()
        controller.stop_charging.side_effect = None
        controller.stop_charging.return_value = True
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        assert not await actions._stop_sigenergy_charger(hass, entry, params)
        controller.stop_charging.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize('charger', ['generic', 'sigenergy'])
@pytest.mark.parametrize('owner,source', [('manual', 'grid_allowed'), ('manual_limited_grid_solar', 'limited_grid_solar')])
def test_repeated_dashboard_grid_start_changes_hold_without_restarting(monkeypatch, charger, owner, source):
    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup(charger)
        profile = 'shared_ev_profile_a'
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        params.update(owner_mode=owner, dynamic_mode='battery_target', source_mode=source, quick_control=True)
        runtime.update(charging_started=True, ownership=lease, session_id='exact-running-session')
        lease.update(owner_mode=owner, session_id=runtime['session_id'])
        data = hass.data['power_sync'][entry.entry_id]
        refresh = Mock()
        data['optimization_coordinator'] = SimpleNamespace(request_ev_preservation_refresh=refresh)
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)

        for preserve in (True, False):
            assert await actions._action_start_ev_charging_dynamic(hass, entry, {
                **params, 'vehicle_id': profile, 'manual_preserve_home_battery': preserve,
            })
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert runtime['session_id'] == 'exact-running-session'
            assert runtime['params']['manual_preserve_home_battery'] is preserve
        assert refresh.call_count == 2
        hass.services.async_call.assert_not_awaited()
        controller.start_charging.assert_not_awaited()
        controller.stop_charging.assert_not_awaited()
        controller.set_charging_amps.assert_not_awaited()

    asyncio.run(scenario())


def test_undispatched_stop_never_reports_physical_command(monkeypatch):
    async def scenario():
        hass, entry, store, physical, params, runtime, _ = setup('generic')
        monkeypatch.setattr(actions, '_shared_generic_stop_authorized', lambda *args: False)
        report = {}
        async with actions._start_dynamic_lock:
            result = await actions._stop_dynamic_under_transition_lock(hass, entry, {
                **params, 'vehicle_id': physical, '_expected_state': runtime,
                '_physical_stop_report': report,
            })
        assert result is False
        assert not report.get('physical_stop_vehicle_ids')
        assert runtime['pending_stop'].get('dispatch_at') is None
        hass.services.async_call.assert_not_awaited()
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        restored = _Hass()
        restored.states.async_all = lambda: []
        restored.data['power_sync'][entry.entry_id]['automation_store'] = Store(deepcopy(store.saved))
        actions._dynamic_ev_state.clear()
        await actions.async_load_pending_shared_stops(restored, entry)
        await actions.async_reconcile_pending_shared_stops(restored, entry)
        assert actions.is_shared_stop_fenced(restored, entry, physical)
        restored.services.async_call.assert_not_awaited()
    asyncio.run(scenario())


def test_nested_generic_set_amps_action_dispatches_fenced_zero():
    async def scenario():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a', 'owner_mode': 'manual', 'amps': 0}
        assert not await asyncio.wait_for(actions._execute_single_action(hass, entry, 'set_ev_charging_amps', params), 2)
        hass.services.async_call.assert_awaited_once_with('switch', 'turn_off', {'entity_id': 'switch.shared_ev'}, blocking=True)
        assert actions.is_shared_stop_fenced(hass, entry, 'generic_ev')
    asyncio.run(scenario())
