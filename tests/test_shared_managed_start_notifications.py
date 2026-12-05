"""A managed shared Start may be announced only after physical evidence."""
import asyncio
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_pending_charging_sessions import _manager
from test_shared_loadpoint_action_guard import _Entry, _Hass, actions, ownership
from test_shared_pause_evac_behavior import FakeEvac
from test_shared_stop_storage import Store


@pytest.mark.parametrize('backend,outcome', [
    *((backend, outcome) for backend in ('generic', 'sigenergy')
      for outcome in ('charging', 'idle', 'different_profile', 'notifications_disabled')),
    ('sigenergy', 'delayed'), ('sigenergy', 'idle_expired'), ('sigenergy', 'ack_lost'),
    ('sigenergy', 'rejected_before_start'), ('sigenergy', 'smart_status'),
    ('sigenergy', 'idle_expired_bounce'), ('sigenergy', 'late_power_expired_bounce'),
    ('sigenergy', 'idle_expired_replaced_lease'), ('sigenergy', 'idle_expired_selector_unresolved'),
    ('sigenergy', 'idle_expired_reconfigured_charger'), ('sigenergy', 'idle_expired_endpoint_changed_during_start'),
])
def test_confirmed_managed_start_notifies_exact_profile_once(monkeypatch, tmp_path, backend, outcome):
    async def scenario():
        hass, entry = _Hass(profile_a_soc='45'), _Entry()
        hass.states.async_all = lambda: []
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_name': 'Road Trip EV',
                         'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
        if backend == 'sigenergy':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        switch = hass.states.get('switch.shared_ev')
        switch.state = 'off'
        meter = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
                                last_reported=datetime.now(timezone.utc))
        states = hass.states.get
        hass.states.get = lambda entity_id: meter if entity_id == 'sensor.shared_ev_power' else states(entity_id)
        async def ha_command(domain, service, *_args, **_kwargs):
            if (domain, service) == ('switch', 'turn_on'):
                switch.state = 'on'
                meter.state = '1380'
                meter.last_reported = datetime.now(timezone.utc)
        hass.services.async_call.side_effect = ha_command
        data = hass.data['power_sync'][entry.entry_id]
        _, manager = _manager(tmp_path)
        data.update(session_manager=manager, automation_store=Store())
        session_module = import_module('power_sync.automations.ev_charging_session')
        monkeypatch.setattr(session_module, 'get_session_manager', lambda: manager)
        push = AsyncMock()
        monkeypatch.setattr(actions, '_send_expo_push', push)
        controller = FakeEvac()
        if outcome == 'ack_lost':
            async def unacknowledged_start(amps=None):
                await controller.start(amps)  # The actual write seam was reached.
                return False
            controller.start_charging.side_effect = unacknowledged_start
        elif outcome == 'rejected_before_start':
            controller.start_charging.side_effect = None  # Connection failed before invoking the write guard.
            controller.start_charging.return_value = False
        elif outcome == 'idle_expired_endpoint_changed_during_start':
            async def start_with_changed_entry(amps=None):
                entry.options['sigenergy_charger_host'] = 'replacement.invalid'
                return await controller.start(amps)
            controller.start_charging.side_effect = start_with_changed_entry
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda *_: controller)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
            'battery_soc': 80, 'solar_power': 0, 'grid_power': 500, 'battery_power': 0}))
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease',
                            AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)))
        profile = 'shared_ev_profile_a'
        params = {'vehicle_id': profile, 'charger_type': backend,
                  'owner_mode': 'smart_schedule' if outcome == 'smart_status' else 'scheduled',
                  'dynamic_mode': 'battery_target', 'vehicle_name': 'wrong name',
                  'notify_on_start': outcome != 'notifications_disabled',
                  'max_charge_amps': 6, 'min_charge_amps': 6, 'voltage': 230, 'phases': 1}
        result = await actions._action_start_ev_charging_dynamic(hass, entry, params)
        if outcome == 'rejected_before_start':
            assert not result and physical not in manager.active_sessions
            assert physical not in data.get('_shared_start_receipts', {})
            controller.stop_charging.assert_not_awaited()
            return
        assert result
        session = manager.active_sessions[physical]
        runtime = actions._dynamic_ev_state[entry.entry_id][physical]
        assert session.pending
        scheduled = None
        smart = None
        if outcome == 'smart_status':
            from test_ev_price_level_ownership import ev_planner
            smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
            smart._settings[profile] = ev_planner.AutoScheduleSettings(vehicle_id=profile, enabled=True)
            smart_state = smart.get_state(profile)
            smart_state.is_charging, smart_state.last_decision = True, 'started'
            assert not smart.get_all_states()[profile]['is_charging']
            assert smart.get_all_states()[profile]['last_decision'] == 'waiting'
        elif backend == 'sigenergy':
            from test_ev_price_level_ownership import ev_planner
            scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
            scheduled.update_charging_state(True)  # The controller was armed by Scheduled Charging.
            assert not scheduled.get_state()['is_charging']
            assert scheduled.get_state()['last_decision'] == 'waiting'
        push.assert_not_awaited()  # A managed session record or transport ACK is not a start alert.
        # A later command failure can replace the command journal. It does not
        # turn the exact uninterrupted PowerSync session into an external one.
        ownership.record_ev_command(hass, entry, physical, command='set_amps', success=False)
        reconciler = import_module('power_sync.automations.external_session_reconciler')
        receipts = import_module('power_sync.automations.shared_start_receipt')
        assert data.get('_shared_start_receipts', {}).get(physical)
        assert receipts.current_receipt(hass, entry, data, physical, 'shared_ev_profile_a')
        native = SimpleNamespace(charger_type='evac', raw_state=4, is_connected=True,
                                 is_charging=True, power_kw=1.38)
        read_native = AsyncMock(return_value=native)
        if outcome == 'idle' or outcome.startswith('idle_expired'):
            native.raw_state, native.is_charging, native.power_kw = 2, False, 0.0
            meter.state, meter.last_reported = '0', datetime.now(timezone.utc)
        if outcome == 'different_profile':
            selector.state, selector.last_changed = 'tesla', datetime.now(timezone.utc)
        # Generic's existing report can be newer than dispatch but just
        # before history session creation; it belongs to this exact attempt.
        if '_expired' in outcome:
            start_receipt = data['_shared_start_receipts'][physical]
            original_lease = ownership.get_ev_ownership(hass, entry, physical)[1]
            async def reconcile():
                return await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native)

            if outcome in {'idle_expired_bounce', 'late_power_expired_bounce',
                           'idle_expired_selector_unresolved', 'idle_expired_replaced_lease'}:
                selector.state, selector.last_changed = 'unknown', datetime.now(timezone.utc)
                assert await reconcile() is None
                controller.stop_charging.assert_not_awaited()
                if outcome != 'idle_expired_selector_unresolved':
                    selector.state, selector.last_changed = 'tank', datetime.now(timezone.utc)
                    assert receipts.current_receipt(hass, entry, data, physical, profile) is None
                    await reconcile()
                    assert session.pending and runtime['_shared_start_waiting'] == id(start_receipt)
                    controller.stop_charging.assert_not_awaited()
                    push.assert_not_awaited()

            start_receipt['at'] -= timedelta(seconds=91)
            if outcome == 'idle_expired_reconfigured_charger':
                entry.options['sigenergy_charger_host'] = 'replacement.invalid'
            if outcome == 'idle_expired_replaced_lease':
                lock = data['_shared_physical_io_locks'][physical]
                async with lock:
                    queued = asyncio.create_task(reconcile())
                    for _ in range(20):
                        if lock._waiters:
                            break
                        await asyncio.sleep(0)
                    assert lock._waiters, 'expired Start cleanup must recheck its lease at physical I/O'
                    replacement = ownership.claim_ev_ownership(
                        hass, entry, physical, owner_mode='scheduled', session_id=session.id,
                        extra={'active_profile_id': profile},
                    )
                    assert replacement is not original_lease
                await asyncio.wait_for(queued, 2)
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
            else:
                await reconcile()
            if outcome in {'idle_expired_selector_unresolved', 'idle_expired_replaced_lease',
                           'idle_expired_reconfigured_charger', 'idle_expired_endpoint_changed_during_start'}:
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                controller.stop_charging.assert_not_awaited()
                controller.start_charging.assert_awaited_once()
                controller.set_charging_amps.assert_awaited_once()
                assert session.pending and not runtime.get('pending_stop')
                push.assert_not_awaited()
                return

            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert runtime.get('pending_stop'), 'expired Start needs exact post-Stop verification'
            assert runtime['pending_stop']['lease'] is original_lease
            controller.stop_charging.assert_awaited_once_with()
            assert manager.active_sessions[physical] is session and session.pending
            if outcome == 'late_power_expired_bounce':
                controller._read_input_registers.return_value = [4, 0, 0, 0, 1380] + [0] * 7
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert runtime.get('pending_stop')  # Unknown/active evidence does not release a Stop fence.
            controller._read_input_registers.return_value = [2] + [0] * 11
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
            assert physical not in manager.active_sessions
            controller.start_charging.assert_awaited_once()
            controller.set_charging_amps.assert_awaited_once()
            push.assert_not_awaited()
            return
        if outcome in {'delayed', 'ack_lost'}:
            read_native.return_value = None
            result = await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native)
            assert result['physical_active'] is None and session.pending
            assert not runtime['charging_started']
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            controller.start_charging.assert_awaited_once()
            controller.set_charging_amps.assert_awaited_once()
            controller.stop_charging.assert_not_awaited()
            push.assert_not_awaited()
            read_native.return_value = native
        result = await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native)
        if outcome in {'idle', 'different_profile'}:
            assert result['origin'] != 'powersync'
            assert session.pending
            if backend == 'sigenergy':
                assert not runtime['charging_started']
            push.assert_not_awaited()
            return
        assert result['origin'] == 'powersync'
        assert not session.pending
        assert runtime['charging_started']
        if scheduled is not None:
            assert scheduled.get_state()['is_charging']
        if smart is not None:
            assert smart.get_all_states()[profile]['is_charging']
        if outcome == 'notifications_disabled':
            push.assert_not_awaited()
            return
        push.assert_awaited_once_with(hass, 'EV Charging', 'Road Trip EV started', notification_type='ev_charge_started')
        # Change the lease's owner mode while retaining the same exact session.
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode='solar_surplus', session_id=session.id)
        meter.last_reported = datetime.now(timezone.utc)
        assert (await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native))['origin'] == 'powersync'
        push.assert_awaited_once()

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
