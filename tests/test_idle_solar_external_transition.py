import asyncio
import importlib
import sys
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
from types import SimpleNamespace as S
from unittest.mock import AsyncMock

import pytest
from test_external_override_cycle_lifecycle import PROFILE, cycle_callback, reconciler, actions, ownership, _Hass, _Entry, Store

BINDING = 'sigenergy_charger'

@pytest.mark.parametrize('case', ['override', 'idle', 'yield', 'allowed', 'overwritten_allow',
                                  'solar_eligible', 'status_only', 'dispatched_start',
                                  'selector_changed', 'start_during_policy'])
def test_idle_solar_monitor_does_not_own_later_external_draw(monkeypatch, tmp_path, case):
    from test_ev_price_level_ownership import ev_planner as planner
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    mod = importlib.import_module('power_sync.automations.ev_charging_session')
    async def run():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda *args: []
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(seconds=10)
        entry.options = {**entry.options, 'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid', 'shared_loadpoint_profile_a_soc_entity': 'sensor.car_soc',
                         'generic_charger_enabled': False}
        data = hass.data['power_sync'][entry.entry_id]
        params = {'charger_type': 'sigenergy', 'vehicle_id': PROFILE, 'solar_charging_enabled': True,
                  'min_amps': 6, 'external_control_policy': 'yield' if case == 'yield' else 'override'}
        data['automation_store'] = Store({'automations': [], 'vehicle_charging_configs': [params],
            'solar_surplus_config': {'enabled': True, 'min_battery_soc': 80, 'allow_parallel_charging': True,
                                     'max_battery_charge_rate_kw': 10, 'max_export_price_cents': 35}})
        assert ownership.get_external_control_policy(hass, entry, PROFILE) == params['external_control_policy']
        async def run_job(fn, *args): return fn(*args)
        mgr = mod.ChargingSessionManager(S(config=S(config_dir=str(tmp_path)), async_add_executor_job=run_job), storage_path=tmp_path/'history.json')
        mgr._cache_loaded = True
        monkeypatch.setattr(mod, 'get_session_manager', lambda: mgr)
        data['session_manager'] = mgr
        old_get = hass.states.get
        car = S(state='65', attributes={})
        hass.states.get = lambda key: car if key == 'sensor.car_soc' else old_get(key)
        live = {'battery_soc': 48.8, 'solar_power': 0.0, 'grid_power': 50.0, 'battery_power': 2230.0, 'load_power': 2280.0}
        physical = S(charger_type='evac', is_connected=True, is_charging=False, raw_state=2, power_kw=0.0)
        read = AsyncMock(return_value=physical)
        writes = []
        class Controller:
            _shared_write_authorized: Callable[[], bool]

            async def connect(self): return True
            async def read_state(self): return await read()
            async def stop_charging(self):
                assert self._shared_write_authorized()
                writes.append('stop')
                return True
            async def start_charging(self, *args, **kwargs):
                assert self._shared_write_authorized()
                writes.append('start')
                return False  # Indeterminate reply after submission is not no dispatch.
            async def set_charge_current(self, *args, **kwargs):
                writes.append('current')
                raise AssertionError('unexpected current write')
            async def disconnect(self): pass
            _read_input_registers = AsyncMock(return_value=None)
        ctrl = Controller()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: ctrl)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(side_effect=lambda *args: physical.power_kw))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *args: 0.0)
        monkeypatch.setattr(planner, 'get_auto_schedule_executor', lambda: None)
        monkeypatch.setattr(planner, 'get_ev_charging_coordinator', lambda: None)
        monkeypatch.setattr(planner, '_read_shared_solar_evac_connection', AsyncMock(return_value=True))
        monkeypatch.setattr(planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        from power_sync.automations import live_status as live_status_module, ev_pricing
        monkeypatch.setattr(live_status_module, 'site_live_status', lambda *_: (live, None, None))
        monkeypatch.setattr(ev_pricing, 'get_automation_import_price', lambda *args, **kwargs: 37.31975)
        async def evaluate_modes():
            if physical.is_charging and case in ('allowed', 'overwritten_allow'):
                actions._record_automated_shared_loadpoint_decision(
                    hass, entry, allowed=True, responsible_mode='scheduled', reason='current window', source='grid',
                )
                if case == 'overwritten_allow':
                    actions._record_automated_shared_loadpoint_decision(
                        hass, entry, allowed=False, responsible_mode='price_level', reason='over cap', source='grid',
                    )
            return 0

        cycle = cycle_callback(hass, entry, dt_util=S(utcnow=lambda: datetime.now(timezone.utc)),
            automation_engine=S(async_evaluate_all=evaluate_modes),
            get_current_price_from_tariff_schedule=None, _read_sigenergy_charger_state_for_entry=lambda *args: read())
        async def tick(): await cycle(datetime.now(timezone.utc))
        def rec(): return reconciler.load_reconciliation_state(hass, entry, BINDING)
        def lease(): return ownership.get_ev_ownership(hass, entry, BINDING)[1]
        await tick()
        runtime = actions._dynamic_ev_state[entry.entry_id][BINDING]
        saved = mgr.active_sessions[BINDING]
        first_lease = lease()
        assert first_lease['owner_mode'] == 'solar_surplus' and first_lease['last_commanded_amps'] == 0
        assert saved.pending and not runtime['charging_started'] and writes == []
        assert rec().physical_active is False
        assert BINDING not in ownership.get_ev_last_commands(hass, entry)
        if case in ('dispatched_start', 'start_during_policy'):
            async def dispatch_start():
                async with actions._start_dynamic_lock, data['_shared_physical_io_locks'][BINDING]:
                    assert not await actions._start_sigenergy_charger(
                        hass, entry, {**runtime['params'], 'vehicle_id': BINDING},
                    )
                assert writes == ['start'] and runtime.get('_shared_start_waiting')

            if case == 'dispatched_start':
                await dispatch_start()
            else:
                candidate = actions._evaluate_shared_solar_candidate
                async def just_before_stop(*args):
                    # The external sample predates the protected Start.
                    await dispatch_start()
                    return await candidate(*args)
                monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', just_before_stop)
        if case == 'solar_eligible':
            live.update(battery_soc=95, solar_power=6000, grid_power=-3400, battery_power=0)
        if case == 'selector_changed':
            hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        if case != 'idle':
            physical.is_charging, physical.raw_state, physical.power_kw = True, 5, 1.291
            if case == 'status_only':
                physical.power_kw = 0
            await tick()
        if case == 'override':
            assert writes == ['stop'], 'External Override must dispatch Stop despite the idle Solar monitor'
            assert actions.is_shared_stop_fenced(hass, entry, BINDING)
            assert lease()['owner'] == 'external'
            assert rec().stop_outcome == {'status': 'pending'}
            assert BINDING not in mgr.active_sessions
            assert not saved.completed  # The idle monitor never became a managed charge.
            physical.is_charging, physical.raw_state, physical.power_kw = False, 2, 0.0
            ctrl._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert not actions.is_shared_stop_fenced(hass, entry, BINDING)
            assert lease() is None and writes == ['stop']
        elif case in ('dispatched_start', 'start_during_policy'):
            assert writes == ['start'] and not actions.is_shared_stop_fenced(hass, entry, BINDING)
            assert lease() is first_lease
        elif case in ('yield', 'allowed'):
            assert writes == [] and lease()['owner'] == ('external' if case == 'yield' else 'powersync')
            assert lease()['owner_mode'] == ('external' if case == 'yield' else 'scheduled')
        else:
            assert lease() is first_lease and mgr.active_sessions[BINDING] is saved and saved.pending
            assert writes == []
        hass.services.async_call.assert_not_awaited()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()