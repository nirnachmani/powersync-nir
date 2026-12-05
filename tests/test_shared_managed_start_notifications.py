"""A managed shared Start may be announced only after physical evidence."""
import asyncio
import json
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
    *((backend, outcome) for backend in ('generic', 'sigenergy')
      for outcome in ('smart_idle_status', 'scheduled_idle_status')),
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
                  'owner_mode': 'smart_schedule' if outcome in ('smart_status', 'smart_idle_status') else 'scheduled',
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
        if outcome in ('smart_status', 'smart_idle_status'):
            from test_ev_price_level_ownership import ev_planner
            smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
            smart._settings[profile] = ev_planner.AutoScheduleSettings(vehicle_id=profile, enabled=True)
            smart_state = smart.get_state(profile)
            smart_state.is_charging, smart_state.last_decision = True, 'started'
            if backend == 'sigenergy':
                assert not smart.get_all_states()[profile]['is_charging']
                assert smart.get_all_states()[profile]['last_decision'] == 'waiting'
        elif backend == 'sigenergy' or outcome == 'scheduled_idle_status':
            from test_ev_price_level_ownership import ev_planner
            scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
            scheduled.update_charging_state(True)  # The controller was armed by Scheduled Charging.
            if backend == 'sigenergy':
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
        if outcome.endswith('_idle_status'):
            if smart is not None:
                projection = lambda: smart.get_all_states()[profile]
                internal_state = smart.get_state(profile)
            else:
                assert scheduled is not None
                projection = scheduled.get_state
                internal_state = scheduled._state

            lease = ownership.get_ev_ownership(hass, entry, physical)[1]
            async def observe():
                return await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native)

            native.raw_state, native.is_charging, native.power_kw = 2, False, 0.0
            for _ in range(2):
                meter.state, meter.last_reported = '0', datetime.now(timezone.utc)
                context = await observe()
                assert context['physical_active'] is False
                status = projection()
                assert not status['is_charging'] and status['last_decision'] == 'waiting', status
                assert internal_state.is_charging
                assert manager.active_sessions[physical] is session and not session.pending
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
            meter.state, meter.last_reported = 'unavailable', datetime.now(timezone.utc)
            native.raw_state, native.is_charging = 4, True  # Contradicted by 0 W.
            assert (await observe())['physical_active'] is None
            status = projection()
            assert not status['is_charging'] and status['last_decision'] == 'waiting', status
            assert 'unconfirmed' in status['last_decision_reason'].lower(), status
            assert internal_state.is_charging  # An outage does not release policy ownership.
            meter.state, meter.last_reported = '1380', datetime.now(timezone.utc)
            native.power_kw = 1.38
            assert (await observe())['physical_active'] is True
            assert projection()['is_charging']
            if backend == 'sigenergy':
                controller.start_charging.assert_awaited_once()
                controller.stop_charging.assert_not_awaited()
            else:
                writes = [call.args[:2] for call in hass.services.async_call.await_args_list]
                assert writes.count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in writes
            push.assert_awaited_once()
            return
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


@pytest.mark.parametrize('feedback,outcome', [
    ('status_only', 'confirmed'), ('unavailable_meter', 'confirmed'), ('power_meter', 'confirmed'),
    ('stale_meter', 'confirmed'), ('zero_meter', 'meter_conflict'), ('zero_meter', 'smart_meter_conflict'),
    ('status_only', 'stale'),
    ('status_only', 'before_dispatch'), ('status_only', 'attribute_only'), ('status_only', 'preparing'),
    ('status_only', 'selector_bounce'), ('status_only', 'lease_replaced'),
    ('status_only', 'status_reconfigured'), ('status_only', 'switch_reconfigured'),
    ('status_only', 'fenced_stop'), ('status_only', 'switch_changed_during_promotion'),
    ('power_meter', 'power_changed_during_promotion'), ('zero_meter', 'below_active_threshold'),
    ('status_only', 'unmanaged'),
])
def test_generic_managed_start_respects_physical_status_feedback(monkeypatch, tmp_path, feedback, outcome):
    async def scenario():
        hass, entry = _Hass(profile_a_soc='45'), _Entry()
        hass.states.async_all = lambda: []
        profile, physical = 'shared_ev_profile_a', 'generic_ev'
        power_id, status_id = 'sensor.shared_ev_power', 'sensor.charger_status'
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_name': 'Road Trip EV',
                         'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        if feedback != 'power_meter':
            entry.options['generic_charger_status_entity'] = status_id
        if feedback == 'status_only':
            entry.options.pop('generic_charger_power_entity')

        now = datetime.now(timezone.utc)
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = now - timedelta(minutes=1)
        switch = hass.states.get('switch.shared_ev')
        switch.state = 'off'
        status = SimpleNamespace(state='connected', last_reported=now, attributes={})
        power = SimpleNamespace(state='unavailable' if feedback == 'unavailable_meter' else '0',
                                last_reported=now, attributes={'unit_of_measurement': 'W'})
        get_state = hass.states.get
        telemetry = {status_id: status, 'sensor.replacement_status': status}
        if feedback != 'status_only':
            telemetry[power_id] = power
        hass.states.get = lambda entity: telemetry[entity] if entity in telemetry else get_state(entity)

        async def ha_command(domain, service, *_args, **_kwargs):
            if (domain, service) == ('switch', 'turn_on'):
                switch.state = 'on'
                status.state, status.last_reported = ' CHARGING ', datetime.now(timezone.utc)
                if feedback == 'power_meter':
                    power.state = '1380'
                    power.last_reported = datetime.now(timezone.utc)
                if feedback == 'stale_meter':
                    power.last_reported = now - timedelta(minutes=2)
            if (domain, service) == ('switch', 'turn_off'):
                switch.state = 'off'
                status.state, status.last_reported = 'connected', datetime.now(timezone.utc)

        hass.services.async_call.side_effect = ha_command
        data = hass.data['power_sync'][entry.entry_id]
        _, manager = _manager(tmp_path)
        data.update(session_manager=manager, automation_store=Store())
        sessions = import_module('power_sync.automations.ev_charging_session')
        monkeypatch.setattr(sessions, 'get_session_manager', lambda: manager)
        push = AsyncMock()
        monkeypatch.setattr(actions, '_send_expo_push', push)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
            'battery_soc': 80, 'solar_power': 0, 'grid_power': 500, 'battery_power': 0}))
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease',
                            AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)))
        params = {'vehicle_id': profile, 'charger_type': 'generic',
                  'owner_mode': 'smart_schedule' if outcome == 'smart_meter_conflict' else 'scheduled',
                  'dynamic_mode': 'battery_target', 'vehicle_name': 'wrong name',
                  'notify_on_start': True, 'max_charge_amps': 6, 'min_charge_amps': 6, 'voltage': 230, 'phases': 1}
        reconciler = import_module('power_sync.automations.external_session_reconciler')

        async def reconcile():
            return await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry)

        async def verify_no_external_policy_write(context):
            on_external = AsyncMock()
            await reconciler.resolve_end_of_cycle_external_shared_session(
                binding_id=physical, active_profile_id=profile, selected_params=params,
                state=reconciler.load_reconciliation_state(hass, entry, physical),
                cycle_context=context, now=None, external_control_policy='override', cycle_ledger={},
                get_lease=lambda: ownership.get_ev_ownership(hass, entry, physical)[1],
                ensure_external_ownership=on_external, stop_and_confirm=on_external,
            )
            on_external.assert_not_awaited()

        if outcome == 'unmanaged':
            status.state, status.last_reported = 'charging', datetime.now(timezone.utc)
            context = await reconcile()
            assert context['origin'] == 'unknown' and context['physical_active'] is None
            await verify_no_external_policy_write(context)
            push.assert_not_awaited()
            hass.services.async_call.assert_not_awaited()
            return

        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        session = manager.active_sessions[physical]
        runtime = actions._dynamic_ev_state[entry.entry_id][physical]
        receipt = data['_shared_start_receipts'][physical]
        assert runtime['charging_started'] and session.pending and status.last_reported > receipt['at']
        original_calls = hass.services.async_call.await_args_list.copy()
        push.assert_not_awaited()
        ownership.record_ev_command(hass, entry, physical, command='set_amps', success=False)

        if outcome in ('meter_conflict', 'smart_meter_conflict', 'below_active_threshold'):
            # Status confirmed Start, but the configured meter reported low draw
            # before this cycle could promote the pending session.
            power.state = '25' if outcome == 'below_active_threshold' else '0'
            power.last_reported = datetime.now(timezone.utc)
            assert power.last_reported > datetime.fromisoformat(session.start_time)
        elif outcome == 'stale':
            # The old report really was after dispatch, but is no longer current.
            status.last_reported = now - timedelta(seconds=91)
            receipt['at'] = now - timedelta(seconds=110)
        elif outcome == 'before_dispatch':
            status.last_reported = receipt['at']
        elif outcome == 'attribute_only':
            status.last_updated, status.last_reported = status.last_reported, None
        elif outcome == 'preparing':
            status.state = 'preparing'
        elif outcome == 'selector_bounce':
            selector.state, selector.last_changed = 'unknown', datetime.now(timezone.utc)
            assert await reconcile() is None
            selector.state, selector.last_changed = 'tank', datetime.now(timezone.utc)
        elif outcome == 'lease_replaced':
            ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled',
                                         session_id='replacement', extra={'active_profile_id': profile})
        elif outcome == 'status_reconfigured':
            entry.options['generic_charger_status_entity'] = 'sensor.replacement_status'
        elif outcome == 'switch_reconfigured':
            entry.options['generic_charger_switch_entity'] = 'switch.replacement'
        elif outcome == 'fenced_stop':
            assert not await actions._action_stop_ev_charging_dynamic(hass, entry, {'vehicle_id': physical})
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            # Even a newly reported 'charging' cannot promote a pending Stop.
            status.state, status.last_reported = 'charging', datetime.now(timezone.utc)
            original_calls = hass.services.async_call.await_args_list.copy()
            assert [call.args[:2] for call in original_calls].count(('switch', 'turn_off')) == 1

        writer = None
        if (feedback, outcome) == ('status_only', 'confirmed'):
            diagnostics = import_module('power_sync.decision_diagnostics')
            writer = diagnostics.AsyncDecisionWriter(tmp_path)
            writer.start()
            data['decision_diagnostics'] = writer

        if outcome in ('switch_changed_during_promotion', 'power_changed_during_promotion'):
            lock = manager._session_lock
            async with lock:
                queued = asyncio.create_task(reconcile())
                for _ in range(20):
                    if lock._waiters:
                        break
                    await asyncio.sleep(0)
                assert lock._waiters, 'valid feedback should reach exact-session promotion'
                if outcome == 'switch_changed_during_promotion':
                    entry.options['generic_charger_switch_entity'] = 'switch.replacement'
                else:
                    power.state, power.last_reported = '0', datetime.now(timezone.utc)
            context = await asyncio.wait_for(queued, 2)
        else:
            context = await reconcile()
        if writer is not None:
            await writer.close()
            data.pop('decision_diagnostics')
            rows = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
            assert len(rows) == 1 and rows[0]['event'] == 'shared_observation'
            assert rows[0]['evidence'] == 'managed_charging_status' and rows[0]['charging'] is True
            assert 'power_kw' not in rows[0]

        assert hass.services.async_call.await_args_list == original_calls  # No Start, rate or Stop from reporting.
        if outcome != 'confirmed':
            assert context['origin'] != 'powersync'
            assert session.pending and '_shared_charging_observation' not in runtime
            push.assert_not_awaited()
            if outcome in ('meter_conflict', 'smart_meter_conflict'):
                from test_ev_price_level_ownership import ev_planner
                if outcome == 'meter_conflict':
                    mode = ev_planner.ScheduledChargingExecutor(hass, entry)
                    mode.update_charging_state(True)
                    projected = mode.get_state()
                else:
                    smart = ev_planner.AutoScheduleExecutor(hass, entry, None)
                    smart._settings[profile] = ev_planner.AutoScheduleSettings(vehicle_id=profile, enabled=True)
                    state = smart.get_state(profile)
                    state.is_charging, state.last_decision = True, 'started'
                    projected = smart.get_all_states()[profile]
                assert not projected['is_charging'] and projected['last_decision'] == 'waiting'
            if outcome == 'power_changed_during_promotion':
                power.state, power.last_reported = '1380', datetime.now(timezone.utc)
                assert (await reconcile())['origin'] == 'powersync'
                assert not session.pending
                push.assert_awaited_once_with(hass, 'EV Charging', 'Road Trip EV started', notification_type='ev_charge_started')
                assert hass.services.async_call.await_args_list == original_calls
            if outcome == 'fenced_stop':
                status.state, status.last_reported = 'connected', datetime.now(timezone.utc)
                await actions.async_reconcile_pending_shared_stops(hass, entry)
                assert actions.is_shared_stop_fenced(hass, entry, physical)
            return

        assert context['origin'] == 'powersync' and context['physical_active'] is True
        assert context['evidence'] == ('fresh_power' if feedback == 'power_meter' else 'managed_charging_status')
        expected_report = power.last_reported if feedback == 'power_meter' else status.last_reported
        assert context['observed_at'] == expected_report
        assert not session.pending
        assert runtime['_shared_charging_observation'] == (session.id, expected_report, selector.last_changed)
        push.assert_awaited_once_with(hass, 'EV Charging', 'Road Trip EV started', notification_type='ev_charge_started')
        # The same physical session may renew its lease without a new Start.
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled', session_id=session.id)
        assert (await reconcile())['origin'] == 'powersync'
        push.assert_awaited_once()
        if feedback != 'power_meter':
            await verify_no_external_policy_write(context)
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            result = await actions._preflight_shared_solar_surplus_decision(hass, entry)
            assert not result['allowed'] and 'unknown or stale' in result['reason']
            status.state, status.last_reported = 'connected', datetime.now(timezone.utc)
            assert (await reconcile())['physical_active'] is None  # Not proof of idle.
            assert '_shared_charging_observation' not in runtime
            push.assert_awaited_once()

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
