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


@pytest.mark.parametrize('outcome', ['charging', 'idle', 'different_profile', 'notifications_disabled'])
@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_confirmed_managed_start_notifies_exact_profile_once(monkeypatch, tmp_path, backend, outcome):
    async def scenario():
        hass, entry = _Hass(profile_a_soc='45'), _Entry()
        hass.states.async_all = lambda: []
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_name': 'Road Trip EV'}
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
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda *_: FakeEvac())
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
            'battery_soc': 80, 'solar_power': 0, 'grid_power': 500, 'battery_power': 0}))
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease',
                            AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)))
        params = {'vehicle_id': 'shared_ev_profile_a', 'charger_type': backend,
                  'owner_mode': 'scheduled', 'dynamic_mode': 'battery_target', 'vehicle_name': 'wrong name',
                  'notify_on_start': outcome != 'notifications_disabled',
                  'max_charge_amps': 6, 'min_charge_amps': 6, 'voltage': 230, 'phases': 1}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        session = manager.active_sessions[physical]
        assert session.pending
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
        if outcome == 'idle':
            native.raw_state, native.is_charging, native.power_kw = 2, False, 0.0
            meter.state, meter.last_reported = '0', datetime.now(timezone.utc)
        if outcome == 'different_profile':
            selector.state, selector.last_changed = 'tesla', datetime.now(timezone.utc)
        # Generic's existing report can be newer than dispatch but just
        # before history session creation; it belongs to this exact attempt.
        result = await reconciler.reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=read_native)
        if outcome in {'idle', 'different_profile'}:
            assert result['origin'] != 'powersync'
            assert session.pending
            push.assert_not_awaited()
            return
        assert result['origin'] == 'powersync'
        assert not session.pending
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
