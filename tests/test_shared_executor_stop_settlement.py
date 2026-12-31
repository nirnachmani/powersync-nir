"""A confirmed shared stop reconciles only the executor that owned it."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from unittest.mock import AsyncMock, Mock, call

from test_ev_price_level_ownership import ev_planner
from test_shared_loadpoint_action_guard import _ACTION_CONST, _Hass, _Entry, actions, ownership
from test_shared_stop_storage import Store
from test_battery_export_allowed_slots import opt_module
from test_sigenergy_controller import sigenergy_module


@pytest.mark.parametrize('previous_price', [-1.39433, 0, 0.25])
@pytest.mark.parametrize('seeded', [False, True])
def test_price_opportunity_holds_repriced_verified_grant_until_new_adoption(monkeypatch, previous_price, seeded):
    from power_sync.automations import ev_pricing

    hass, entry = _Hass(), _Entry()
    profile = 'shared_ev_profile_a'
    mode = 'price_level_opportunity'
    start = datetime(2026, 12, 31, 3, 5, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    now = start + timedelta(seconds=30)
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = start - timedelta(hours=1)
    entry.options = {**entry.options, 'price_level_timing': 'optimize_timing'}
    data = hass.data['power_sync'][entry.entry_id]
    price = previous_price
    monkeypatch.setattr(ev_pricing, 'get_automation_import_price', lambda _: price)
    monkeypatch.setattr(actions, 'dt_util', SimpleNamespace(now=lambda: now))
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *_: False)
    scope = ('exact running lease',)
    monkeypatch.setattr(actions, '_running_ev_gap_scope', lambda *_: scope)
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *_: True)
    params = dict(owner_mode=mode, shared_loadpoint_binding=True, active_logical_vehicle_id=profile,
                  _opportunity_generation='old', voltage=230, phases=1)
    request = dict(profile=profile, selection_changed=selector.last_changed, mode=mode,
                   price_level_timing='optimize_timing', price_config={}, solar_config={},
                   allow_grid=True, power_kw=7.36, price_cents=price, decided_at=start, generation='old')
    grant = dict(request=request, first_slot=(start, end), winning_mode=mode,
                 first_slot_kw=7.36, schedule_updated=start)
    opt = SimpleNamespace(_enabled=True, _current_schedule=SimpleNamespace(last_updated=start),
                          _adopted_shared_opportunity=grant)
    data.update(_shared_opportunity_request=request, optimization_coordinator=opt)
    runtime = {'current_amps': 32, 'params': params}

    def check():
        return actions._optimized_recovery_rate_scope(hass, entry, 'sigenergy_charger', runtime, params)

    if seeded:
        check()
    now = end + timedelta(seconds=1)
    price = .37729
    replacement = {**request, 'price_cents': price, 'decided_at': now, 'generation': 'new'}
    data['_shared_opportunity_request'] = replacement
    if not seeded:
        params['_opportunity_generation'] = 'different-session-grant'
        assert check() == ('pause', None)
        params['_opportunity_generation'] = 'old'
    assert check() == ('hold', (grant, price))
    replacement['allow_grid'] = False
    assert check() == ('pause', None)
    replacement['allow_grid'] = True
    now = end + timedelta(minutes=5)
    assert check() == ('pause', None)
    now = end + timedelta(seconds=35)
    opt._adopted_shared_opportunity = dict(grant, request=replacement, winning_mode=None,
        first_slot_kw=0, first_slot=(end, end + timedelta(minutes=5)))
    assert check() == ('pause', None)
    assert '_optimized_recovery_hold' not in runtime


@pytest.mark.parametrize('backend', ['generic_amps', 'generic_switch', 'evac'])
@pytest.mark.parametrize('retry', [False, True])
def test_scheduled_preserve_request_precedes_charger_write(monkeypatch, opt_module, backend, retry):
    from test_optimizer_restore_retry import _ev_preserve_refresh_coordinator

    monkeypatch.setitem(sys.modules, 'power_sync.const', _ACTION_CONST)
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.setattr(actions, '_dynamic_ev_state', {})
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: None)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: None)

    async def scenario():
        hass, entry = _Hass(profile_a_soc='35'), _Entry()
        hass.states.async_all = lambda: []
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        hass.states.get('switch.shared_ev').state = 'off'
        entry.options = dict(entry.options)
        if backend == 'generic_switch':
            entry.options.pop('generic_charger_amps_entity')
        elif backend == 'evac':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')

        optimizer, _, battery_commands = _ev_preserve_refresh_coordinator(opt_module)
        del optimizer._scheduled_ev_preserve_active
        del optimizer._get_active_force_state
        optimizer.battery_system = 'sigenergy'
        optimizer.hass, optimizer._entry, optimizer.entry_id = hass, entry, entry.entry_id
        monkeypatch.setattr(hass, 'async_create_background_task',
                            lambda coro, name: asyncio.create_task(coro, name=name), raising=False)
        data = hass.data['power_sync'][entry.entry_id]
        data.update(optimization_coordinator=optimizer, automation_store=SimpleNamespace(_data={
            'scheduled_charging': {'enabled': True, 'preserve_home_battery': True},
        }))
        scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
        coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
        monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: scheduled)
        monkeypatch.setattr(scheduled, '_is_in_time_window', lambda *_: True)
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'test report')))
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
            'grid_power': 0., 'battery_power': 800., 'solar_power': 0., 'load_power': 800., 'battery_soc': 75.,
        }))

        writes = []
        force = {'active': False, 'type': 'discharge', 'source': 'optimizer'}
        optimizer._optimizer_force_state = force
        # Keep refresh queued until the transport observes the dispatched write.
        # The inverter can still be in self-consumption at that point.
        def write(kind):
            writes.append((kind, data['scheduled_ev_preserve_state']['active'], optimizer._scheduled_ev_no_discharge_active))

        async def settle():
            if task := optimizer._ev_preserve_refresh_task:
                await task

        preflight_ok = True
        appear_after_policy = False

        async def generic_wake(*_args, **_kwargs):
            if appear_after_policy:
                force['active'] = True
            return preflight_ok

        monkeypatch.setattr(actions, '_run_pre_charge_wake_sequence', generic_wake)

        async def service(domain, name, payload, **_kwargs):
            if (domain, name) in {('number', 'set_value'), ('switch', 'turn_on')}:
                write(name)
            await settle()

        hass.services.async_call.side_effect = service

        class Charger:
            _shared_write_authorized = staticmethod(lambda: False)

            async def set_charging_amps(self, amps, **_kwargs):
                if appear_after_policy:
                    force['active'] = True
                if not preflight_ok or not self._shared_write_authorized():
                    return False
                write('evac-current')
                await settle()
                return True

            async def start_charging(self, **_kwargs):
                if not self._shared_write_authorized():
                    return False
                write('evac-start')
                await settle()
                return True

            async def disconnect(self):
                pass

        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _config: Charger())

        # Public force is rejected by the outer coordinator on either path.
        data['force_discharge_state'] = {'active': True, 'source': 'user'}
        await coordinator.evaluate({}, 10)
        assert writes == battery_commands == []
        data.pop('force_discharge_state')

        if retry:
            preflight_ok = False
            for _ in range(3):
                await coordinator.evaluate({}, 10)
                await settle()
            assert writes == []
            assert coordinator.get_state()['active_modes'] == []
            preflight_ok = True

        # A private force that becomes active during charger preparation is
        # invisible to the outer check but must still veto the physical write.
        appear_after_policy = True
        await coordinator.evaluate({}, 10)
        await settle()
        assert writes == [] and force['active']
        assert coordinator.get_state()['active_modes'] == []
        force['active'] = False
        appear_after_policy = False
        if not retry:
            scheduled._failed_start_scope = None  # Compare a separate first attempt without a force.

        await coordinator.evaluate({}, 10)
        await settle()
        expected = {
            'generic_amps': ['set_value', 'turn_on'],
            'generic_switch': ['turn_on'],
            'evac': ['evac-current', 'evac-start'],
        }
        assert [event[0] for event in writes] == expected[backend]
        assert all(intent for _, intent, _ in writes)
        assert writes[0][2] is False  # Request ordered; hardware hold remains asynchronous.
        assert battery_commands[-1] == 'hold'
        assert optimizer._last_executed_action == 'no_discharge'
        assert coordinator.get_state()['active_modes'] == ['Scheduled']

    asyncio.run(scenario())


@pytest.mark.parametrize('backend', ['generic', 'evac'])
@pytest.mark.parametrize('invalidate,paid_topup', [
    (None, False), ('selector', False), ('price', False), ('monitoring', False), ('manual_force', False),
    (None, True), ('selector', True),
])
def test_price_preserve_waits_for_inverter_readback_then_retries(monkeypatch, opt_module, backend, invalidate, paid_topup):
    # The optimizer fixture installs a deliberately skeletal const module.
    monkeypatch.setitem(sys.modules, 'power_sync.const', _ACTION_CONST)
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)

    async def scenario():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = SimpleNamespace(_data={'price_level_charging': {
            'enabled': True, 'preserve_home_battery': not paid_topup,
        }})
        data['amber_prices'] = {'import_cents': 8}
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'test report')))
        writes = []
        hass.services.async_call.side_effect = lambda domain, service, *_a, **_k: writes.append((domain, service))
        if backend == 'evac':
            entry.options = {**entry.options, 'generic_charger_enabled': False,
                'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                'sigenergy_charger_host': 'charger.invalid'}

            class Charger:
                _shared_write_authorized = staticmethod(lambda: False)

                async def set_charging_amps(self, amps, **kwargs):
                    assert self._shared_write_authorized()
                    writes.append('evac-current')
                    return True

                async def start_charging(self, **kwargs):
                    assert self._shared_write_authorized()
                    writes.append('evac-start')
                    return True

                async def disconnect(self):
                    pass

            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: Charger())
        # A successful command acknowledgement on the first attempt does not
        # establish the setting: the simulated readback still disagrees.
        held = False
        apply_on_write = False

        async def read_no_discharge(**_kwargs):
            writes.append('read')
            if not held and invalidate == 'selector':
                selector = hass.states.get('sensor.connected_vehicle')
                selector.last_changed += timedelta(seconds=1)  # A -> B -> A
            elif not held and invalidate == 'price':
                data['amber_prices']['import_cents'] = 50
            elif not held and invalidate == 'monitoring':
                data['_monitoring_handoff_active'] = True
            elif not held and invalidate == 'manual_force':
                data['force_discharge_state'] = {'active': True}
            return held

        async def set_no_discharge(*, authorized):
            nonlocal held
            assert authorized()
            writes.append('protect')
            held = apply_on_write
            return True

        opt = object.__new__(opt_module.OptimizationCoordinator)
        opt.hass, opt._entry, opt.entry_id = hass, entry, entry.entry_id
        opt.battery_system, opt._enabled = 'sigenergy', True
        opt._executor = SimpleNamespace(battery_controller=object())
        opt._execute_lock = asyncio.Lock()
        opt._last_executed_action = 'self_consumption'
        opt._scheduled_ev_no_discharge_active = False
        opt.energy_coordinator = SimpleNamespace(
            set_no_discharge_mode=set_no_discharge,
            read_ev_no_discharge_mode=read_no_discharge,
        )
        refresh = []
        opt.request_ev_preservation_refresh = lambda: refresh.append('refresh')
        data['optimization_coordinator'] = opt
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        profile = 'shared_ev_profile_a'
        mode = 'price_level_opportunity'
        slot = datetime.now(timezone.utc)
        monkeypatch.setattr(actions.dt_util, 'now', lambda: datetime.now(timezone.utc))
        opt._config = SimpleNamespace(interval_minutes=5)
        opt._current_schedule = SimpleNamespace(last_updated=slot, actions=[
            SimpleNamespace(timestamp=slot + timedelta(minutes=5*i)) for i in range(2)])
        opt._get_current_action = lambda: opt._current_schedule.actions[0]
        opt._last_ev_charge_schedule_updated = slot
        opt._last_ev_charge_by_vehicle_w = {profile: [7360., 0.]}
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
            'solar_power': 0., 'grid_power': 500., 'battery_power': 0., 'load_power': 500., 'battery_soc': 90.,
        }))
        if paid_topup:
            monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
            monkeypatch.setattr(executor, 'get_charging_decision', AsyncMock(return_value=(True, 'eligible', mode)))
        trace = Mock()
        monkeypatch.setattr(actions, '_trace_ev_check', trace)

        async def start():
            generation = None
            if paid_topup:
                request = ev_planner._publish_price_only_shared_opportunity(
                    executor, profile, True, mode, 8, prepare_only=True,
                )
                request.update(generation='test-paid-hold', decided_at=datetime.now(timezone.utc))
                data['_shared_opportunity_request'] = request
                opt._adopted_shared_opportunity = {
                    'request': request, 'winning_mode': mode, 'schedule_updated': slot,
                    'price_source_budget_kw': (7.36, 0.), 'price_site_hold': True,
                }
                generation = request['generation']
            return await executor._start_charging(mode, 'eligible', profile, opportunity_generation=generation)

        assert not await start()
        assert writes == (['read'] if invalidate else ['read', 'protect', 'read']), trace.mock_calls
        state = executor._get_or_create_vehicle_state(profile)
        assert not state.is_charging and not state.start_cooldown_until
        assert not data.get('scheduled_ev_preserve_state', {}).get('active')
        assert refresh == ([] if invalidate else ['refresh'])

        held = invalidate is not None
        apply_on_write = not held
        data.pop('_monitoring_handoff_active', None)
        data.pop('force_discharge_state', None)
        data['amber_prices']['import_cents'] = 8
        writes.clear()
        assert await start()
        battery_calls = ['read', 'protect', 'read'] if apply_on_write else ['read']
        assert writes[:len(battery_calls)] == battery_calls
        ev_calls = writes[len(battery_calls):]
        assert ('number', 'set_value') in ev_calls if backend == 'generic' else ev_calls == ['evac-current', 'evac-start']
        assert data['scheduled_ev_preserve_state']['active_profile_id'] == profile

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('mode', ['smart_schedule', 'scheduled'])
@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_background_stop_clears_outgoing_state(monkeypatch, mode, backend, physical):
    async def scenario():
        actions._dynamic_ev_state.clear()
        hass, entry = _Hass(), _Entry()
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        if backend == 'sigenergy':
            entry.options = {**entry.options, 'generic_charger_enabled': False,
                'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                'sigenergy_charger_host': 'charger.invalid'}
            class Controller:
                async def connect(self): return True
                async def stop_charging(self):
                    return self._shared_write_authorized()
                async def disconnect(self): pass
                _read_input_registers = AsyncMock(return_value=None)
            controller = Controller()
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        lease = ownership.acquire_shared_loadpoint_ownership(
            hass, entry, physical, active_profile_id='shared_ev_profile_a',
            owner_mode=mode)
        assert lease
        if mode == 'smart_schedule':
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            state = executor.get_state('shared_ev_profile_a')
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
            settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a')
            state.is_charging = True
            stopped = await executor._stop_charging('shared_ev_profile_a', settings, state, reason='window ended')
        else:
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            state = executor._state
            state.is_charging = True
            executor._active_shared_profile_id = 'shared_ev_profile_a'
            monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
            stopped = await executor._stop_charging('window ended')
        assert not stopped
        assert state.is_charging
        pending = actions._dynamic_ev_state[entry.entry_id][physical]['pending_stop']
        if backend == 'generic':
            states['sensor.shared_ev_power'] = SimpleNamespace(
                state='0', attributes={'unit_of_measurement': 'W'}, last_reported=pending['dispatch_at'])
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert state.is_charging
        if backend == 'generic':
            states['sensor.shared_ev_power'].last_reported = datetime.now(timezone.utc)
        else:
            controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is None, (pending['status'], pending.get('dispatch_at'), pending.get('latest_observation'), pending.get('record'))
        assert not state.is_charging

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_scheduled_settlement_preserves_price_level_coordinator_and_battery_hold(monkeypatch):
    hass, entry = _Hass(), _Entry()
    scheduled = ev_planner.ScheduledChargingExecutor(hass, entry)
    scheduled._state.is_charging = True
    scheduled._active_shared_profile_id = 'shared_ev_profile_a'
    scheduled._preserve_home_battery_active = True
    price = ev_planner.PriceLevelChargingExecutor(hass, entry)
    price._preserve_home_battery_active = True
    coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
    coordinator._active_modes = ['Scheduled', 'Price-Level']
    coordinator._is_charging = True
    hass.data['power_sync'][entry.entry_id]['scheduled_ev_preserve_state'] = {
        'active': True, 'source': 'scheduled_charging'}
    monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: scheduled)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: price)
    monkeypatch.setattr(ev_planner, 'get_ev_charging_coordinator', lambda: coordinator)
    snap = {'executor': scheduled, 'state': scheduled._state, 'profile': 'shared_ev_profile_a',
            'family': 'scheduled', 'generation': scheduled._state.charging_generation}
    ev_planner._complete_shared_executor_stop(entry, snap)
    assert not scheduled._state.is_charging
    assert coordinator._active_modes == ['Price-Level']
    assert coordinator._is_charging
    hold = hass.data['power_sync'][entry.entry_id]['scheduled_ev_preserve_state']
    assert hold['active'] and hold['source'] == 'price_level_charging'
    assert price._preserve_home_battery_active


def test_foreign_owner_rejection_is_not_a_physical_stop_failure(monkeypatch):
    from unittest.mock import Mock
    from power_sync import action_events

    hass, entry = _Hass(), _Entry()
    hass.bus = SimpleNamespace(async_fire=Mock())
    notice = Mock()
    monkeypatch.setattr(action_events, '_notification', notice)
    assert ownership.acquire_shared_loadpoint_ownership(
        hass, entry, 'generic_ev', active_profile_id='shared_ev_profile_a',
        owner_mode='solar_surplus')
    physical_stop = ownership.record_ev_command(hass, entry, 'generic_ev',
        command='stop', success=False, reason='physical stop failed')
    existing_alert = hass.data['power_sync'][entry.entry_id]['ev_stop_alerts']['generic_ev']
    notice.reset_mock()
    hass.bus.async_fire.reset_mock()
    assert not ev_planner._can_stop_loadpoint_for_mode(
        hass, entry, 'generic_ev', expected_owner_mode='smart_schedule',
        command='stop_smart_schedule')
    notice.assert_not_called()
    assert hass.data['power_sync'][entry.entry_id]['ev_stop_alerts']['generic_ev'] is existing_alert
    assert ownership.get_ev_last_commands(hass, entry)['generic_ev'] is physical_stop
    assert all(call.args[0] != 'power_sync_ev_stop_failed'
               for call in hass.bus.async_fire.call_args_list)
    assert any(call.args[0] == 'power_sync_ev_command'
               for call in hass.bus.async_fire.call_args_list)


@pytest.mark.parametrize('mode', ['smart_schedule', 'scheduled'])
def test_late_stop_return_does_not_clear_new_generation(monkeypatch, mode):
    async def scenario():
        hass, entry = _Hass(), _Entry()
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return True
        monkeypatch.setattr(ev_planner, '_stop_coordinated_charging', delayed)
        if mode == 'smart_schedule':
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            state = executor.get_state('shared_ev_profile_a')
            settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a')
            coro = executor._stop_charging('shared_ev_profile_a', settings, state, reason='old')
        else:
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            state = executor._state
            executor._active_shared_profile_id = 'shared_ev_profile_a'
            coro = executor._stop_charging('old')
        state.is_charging = True
        task = asyncio.create_task(coro)
        await entered.wait()
        state.charging_generation += 1
        state.is_charging = True
        release.set()
        await task
        assert state.is_charging
    asyncio.run(scenario())


def test_opportunity_start_waits_for_its_adopted_directive(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                  'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        data['optimization_coordinator'] = SimpleNamespace(_enabled=True)
        incoming = {**params, '_opportunity_generation': object()}
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert runtime['active'] and not runtime.get('pending_stop')
        assert ownership.get_ev_ownership(hass, entry, 'generic_ev')[1]['owner_mode'] == 'price_level_opportunity'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('outcome', ['all_solar', 'timeout'])
def test_price_solar_pulse_restores_the_pilot_without_start_or_stop(monkeypatch, backend, outcome):
    from test_shared_pause_evac_behavior import setup

    async def scenario():
        hass, entry, store, physical, params, state, lease = setup(backend)
        now = datetime.now(timezone.utc)
        store._data['solar_surplus_config'] = {'enabled': True}
        request = {'allow_grid': True, 'price_cents': 8., 'selection_changed': now - timedelta(seconds=30)}
        grant = {'request': request, 'winning_mode': 'price_level_opportunity', 'price_source_budget_kw': (2., 0.)}
        site = hass.data['power_sync'][entry.entry_id]
        core = SimpleNamespace(_adopted_shared_opportunity=grant,
            _current_schedule=SimpleNamespace(actions=[SimpleNamespace(timestamp=now - timedelta(seconds=20)),
                SimpleNamespace(timestamp=now + timedelta(minutes=3))]))
        site['optimization_coordinator'] = core
        params = {**params, 'owner_mode': 'price_level_opportunity', '_opportunity_generation': 'paid',
                  'vehicle_id': physical}
        state.update(params=params, session_id='running', charging_started=True, current_amps=22, target_amps=22)
        lease.update(session_id='running', owner_mode='price_level_opportunity')
        monkeypatch.setattr(actions, '_optimizer_ev_slot', lambda *_: (core, state['active_profile_id'], 0, 5.1))
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *_: True)
        monkeypatch.setattr(actions, '_shared_opportunity_ceiling_amps', lambda *_: 22)
        monkeypatch.setattr(actions, '_active_solar_retest_rate_verifiable', lambda *_: True)
        monkeypatch.setattr(actions, '_dynamic_ev_rate_meter', lambda *_: (5.06, now))
        scheduled = []
        monkeypatch.setattr(actions, 'async_track_point_in_time', lambda hass, cb, when: (
            scheduled.append((cb, when)) or Mock()))
        writes = []
        async def rate(hass, entry, id, amps, command, **_):
            assert id == physical and amps > 0 and command['_solar_rate_only']
            assert command.get('_price_solar_probe_ready', command.get('_price_source_ready'))()
            writes.append(amps)
            return True
        monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
        live = dict(native_zero_export=True, site_measured_at=now, site_load_power=5560.,
                    solar_power=3560., battery_power=0., grid_power=2000.)
        run = actions._try_running_price_solar_test
        call = dict(amps=22, minimum=6, maximum=32, kw_per_amp=.23, grid_limit=10., inverter_limit=10.)
        assert await run(hass, entry, physical, state, params, live, grant, **call)
        probe = state['_price_solar_probe']
        assert writes == [23]
        assert len(scheduled) == 2
        assert not await run(hass, entry, physical, state, params, live, grant, **call)
        if outcome == 'all_solar':
            # Advance the post-dispatch evidence without sleeping on a live controller.
            probe['sent_at'] = now - timedelta(seconds=17)
            before = list(probe['sample'])
            before[:2] = [now - timedelta(seconds=18)] * 2
            probe['sample'] = tuple(before)
            live.update(site_load_power=5790., solar_power=5790., grid_power=0.)
            monkeypatch.setattr(actions, '_dynamic_ev_rate_meter', lambda *_: (5.29, now))
            await actions._finish_running_price_solar_test(hass, entry, physical, state, probe, live)
            assert state['_price_solar_discovery_result'][2] == pytest.approx(5.29)
        else:
            probe['deadline'] = now
            await scheduled[0][0](now)
            assert '_price_solar_discovery_result' not in state
        assert writes == [23, 22]
        assert state['current_amps'] == 22 and '_price_solar_probe' not in state
        assert not await run(hass, entry, physical, state, params, live, grant, **call)

    asyncio.run(scenario())


def test_passive_solar_candidate_uses_existing_policy_and_counts_ev_power(monkeypatch):
    from test_shared_loadpoint_action_guard import _shared_solar_preflight_setup, _generic_params
    hass, entry = _shared_solar_preflight_setup()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc)
    store = hass.data['power_sync'][entry.entry_id]['automation_store']
    store._data['solar_surplus_config'].update({'min_battery_soc': 50,
        'household_buffer_kw': 0.5, 'max_export_price_cents': 10})
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'battery_soc': 80, 'solar_power': 7000, 'grid_power': -1000,
        'battery_power': 0, 'load_power': 6000}))
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(5.0, True)))
    params = {**_generic_params(), 'charger_power_entity': 'sensor.shared_ev_power',
        'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a', 'shared_loadpoint_binding': True,
        'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32}
    candidate = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry, params))
    assert candidate['eligible']
    assert candidate['capacity_kw'] == pytest.approx(5.5)
    assert candidate['max_kw'] == pytest.approx(7.36)
    hass.services.async_call.assert_not_awaited()
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 20)
    candidate = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry, params))
    assert not candidate['eligible']
    hass.services.async_call.assert_not_awaited()


def test_passive_solar_candidate_preserves_active_battery_floor_hysteresis(monkeypatch):
    from test_shared_loadpoint_action_guard import _shared_solar_preflight_setup, _generic_params
    hass, entry = _shared_solar_preflight_setup()
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    store = hass.data['power_sync'][entry.entry_id]['automation_store']
    store._data['solar_surplus_config'].update({'min_battery_soc': 50})
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 0)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'battery_soc': 45, 'solar_power': 7000, 'grid_power': -3000, 'battery_power': 0, 'load_power': 3000}))
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(2.0, True)))
    params = {**_generic_params(), 'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a',
              'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32}
    runtime = {'active': True, 'active_profile_id': 'shared_ev_profile_a', 'charging_started': True,
        'current_amps': 6, 'params': {'owner_mode': 'solar_surplus'}}
    actions._dynamic_ev_state['entry-1'] = {'generic_ev': runtime}
    try:
        result = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry, params))
        assert result['eligible']
        runtime['params']['owner_mode'] = 'price_level_recovery'
        result = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry, params))
        assert not result['eligible']
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('soc,parallel,expected', [(40, False, False), (80, False, True),
                                                   (40, True, True), (80, True, True)])
def test_solar_candidate_battery_floor_and_parallel_reserve(monkeypatch, soc, parallel, expected):
    from test_shared_loadpoint_action_guard import _shared_solar_preflight_setup, _generic_params
    hass, entry = _shared_solar_preflight_setup()
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    store = hass.data['power_sync'][entry.entry_id]['automation_store']
    store._data['solar_surplus_config'].update({'min_battery_soc': 50,
        'allow_parallel_charging': parallel, 'max_battery_charge_rate_kw': 2,
        'household_buffer_kw': 0.5, 'max_export_price_cents': 10})
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'battery_soc': soc, 'solar_power': 9000, 'grid_power': -5000,
        'battery_power': -2000, 'load_power': 2000}))
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0.0, True)))
    params = {**_generic_params(), 'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a',
              'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32}
    result = asyncio.run(actions._evaluate_shared_solar_candidate(hass, entry, params))
    assert result['eligible'] is expected
    if expected:
        assert result['capacity_kw'] == pytest.approx(4.5 if parallel else 6.5)
        assert result['parallel'] is (soc < 50 and parallel)


def test_live_shared_arbitration_uses_capacity_not_recovery_label(monkeypatch):
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(), _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    hass.states._states['sensor.connected_vehicle'] = SimpleNamespace(state='tank', last_changed=datetime.now(timezone.utc))
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 10}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a'})
    candidate = {'eligible': True, 'capacity_kw': 3, 'max_kw': 7, 'min_kw': 1.4,
        'params': {'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0},
        'selection_changed': hass.states.get('sensor.connected_vehicle').last_changed}
    monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', AsyncMock(return_value=candidate))
    choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
        executor, 'shared_ev_profile_a', (True, 'recovery', 'price_level_recovery'), 8))
    assert choice == 'price_level'
    candidate['capacity_kw'] = 7
    choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
        executor, 'shared_ev_profile_a', (True, 'recovery', 'price_level_recovery'), 8))
    assert choice == 'solar_surplus'
    candidate['capacity_kw'] = 3
    choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
        executor, 'shared_ev_profile_a', (True, 'recovery', 'price_level_recovery'), 20))
    assert choice == 'solar_surplus'


def test_solar_max_boundary_resets_when_configured_max_changes(monkeypatch):
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(states={'sensor.connected_vehicle': 'tank'}), _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 10}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {'vehicle_id': 'generic_ev'})
    candidate = {'eligible': True, 'capacity_kw': 6, 'max_kw': 5, 'min_kw': 1.4,
                 'params': {'sustained_surplus_minutes': 0, 'stop_delay_minutes': 3},
                 'selection_changed': datetime.now(timezone.utc)}
    monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', AsyncMock(return_value=candidate))
    decision = (True, 'cheap', 'price_level_recovery')
    assert asyncio.run(ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a', decision, 8))[0] == 'solar_surplus'
    candidate['max_kw'] = 7
    assert asyncio.run(ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a', decision, 8))[0] == 'price_level'


def test_unknown_solar_evidence_resets_pending_sustained_boundary(monkeypatch):
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(states={'sensor.connected_vehicle': 'tank'}), _FakeConfigEntry()
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 10}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {'vehicle_id': 'generic_ev'})
    candidate = {'eligible': True, 'capacity_kw': 8, 'max_kw': 7, 'min_kw': 1.4,
                 'params': {'sustained_surplus_minutes': 3, 'stop_delay_minutes': 3},
                 'selection_changed': datetime.now(timezone.utc)}
    probe = AsyncMock(side_effect=[candidate, None, candidate])
    monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', probe)
    clock = [0.0]
    monkeypatch.setattr(ev_planner.time, 'monotonic', lambda: clock[0])
    decision = (True, 'cheap', 'price_level_recovery')
    assert asyncio.run(ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a', decision, 8))[0] == 'price_level'
    clock[0] = 100
    assert asyncio.run(ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a', decision, 8))[0] is None
    clock[0] = 200
    assert asyncio.run(ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a', decision, 8))[0] == 'price_level'


def test_active_full_rate_solar_is_not_evicted_during_boundary_initialization(monkeypatch):
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(states={'sensor.connected_vehicle': 'tank'}), _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 10}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a'})
    candidate = {'eligible': True, 'capacity_kw': 8, 'max_kw': 7, 'min_kw': 1.4,
        'params': {'sustained_surplus_minutes': 3, 'stop_delay_minutes': 3},
        'selection_changed': hass.states.get('sensor.connected_vehicle').last_changed}
    monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', AsyncMock(return_value=candidate))
    actions._dynamic_ev_state['entry-1'] = {'generic_ev': {'active': True, 'current_amps': 32,
        'charging_started': True, 'active_profile_id': 'shared_ev_profile_a', 'params': {'owner_mode': 'solar_surplus'}}}
    try:
        choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
            executor, 'shared_ev_profile_a', (True, 'cheap', 'price_level_recovery'), 8))
        assert choice == 'solar_surplus'
        candidate['capacity_kw'] = 6.9
        choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
            executor, 'shared_ev_profile_a', (True, 'cheap', 'price_level_recovery'), 8))
        assert choice == 'solar_surplus'
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('draw_kw,same_profile,export_allowed,expected', [
    (6.988, True, True, 'solar_surplus'),
    (0., True, True, 'price_level'),
    (6.988, False, True, 'price_level'),
    (6.988, True, False, 'price_level'),
])
def test_recovery_does_not_preempt_measured_solar_after_arbitration_gap(
    monkeypatch, draw_kw, same_profile, export_allowed, expected,
):
    from test_shared_loadpoint_action_guard import _shared_solar_preflight_setup, _generic_params
    from power_sync.automations.shared_opportunity import SolarBoundary

    hass, entry = _shared_solar_preflight_setup()
    changed = hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    profile = 'shared_ev_profile_a'
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store']._data['solar_surplus_config'].update({
        'min_battery_soc': 80, 'sustained_surplus_minutes': 2, 'stop_delay_minutes': 3,
        'max_export_price_cents': 2, 'household_buffer_kw': 0,
    })
    params = {**_generic_params(), 'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': profile,
              'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32}
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 5.}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: params)
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 0 if export_allowed else 10.)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
        'battery_soc': 100, 'solar_power': 8000, 'grid_power': 0, 'battery_power': 0,
        'load_power': 8000}))
    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(draw_kw, True)))
    monkeypatch.setattr(ev_planner.time, 'monotonic', lambda: 200.)
    data['_shared_solar_boundary'] = {
        'profile': profile, 'selection_changed': changed, 'boundary_config': (7.36, 1.38, 2, 3),
        'observed_at': 20., 'boundary': SolarBoundary(), 'above': 5., 'below': None, 'eligible': True,
    }
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {'generic_ev': {
        'active': True, 'current_amps': 30, 'charging_started': True,
        'active_profile_id': profile if same_profile else 'shared_ev_profile_b',
        'params': {'owner_mode': 'solar_surplus'},
    }})
    choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
        executor, profile, (True, 'recovery', 'price_level_recovery'), 9.85028))
    assert choice == expected


def test_unowned_solar_dip_does_not_trigger_graceful_takeover(monkeypatch):
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(states={'sensor.connected_vehicle': 'tank'}), _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_settings = lambda: {'opportunity_price_cents': 10}
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a'})
    candidate = {'eligible': True, 'capacity_kw': 8, 'max_kw': 7, 'min_kw': 1.4,
        'params': {'sustained_surplus_minutes': 0, 'stop_delay_minutes': 3},
        'selection_changed': hass.states.get('sensor.connected_vehicle').last_changed}
    monkeypatch.setattr(actions, '_evaluate_shared_solar_candidate', AsyncMock(return_value=candidate))
    actions._dynamic_ev_state['entry-1'] = {'generic_ev': {'active': True,
        'active_profile_id': 'shared_ev_profile_a', 'params': {'owner_mode': 'price_level_recovery'}}}
    try:
        choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
            executor, 'shared_ev_profile_a', (True, 'recovery', 'price_level_recovery'), 20))
        assert choice == 'solar_surplus'
        candidate.update(eligible=False, capacity_kw=0)
        choice, _ = asyncio.run(ev_planner._shared_live_opportunity_decision(
            executor, 'shared_ev_profile_a', (True, 'recovery', 'price_level_recovery'), 20))
        assert choice == 'price_level'
    finally:
        actions._dynamic_ev_state.clear()


def test_solar_winner_publishes_before_attempting_price_handover(monkeypatch):
    from unittest.mock import Mock
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry
    hass, entry = _FakeHass(states={'sensor.connected_vehicle': 'tank'}), _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Other', 'shared_loadpoint_profile_b_state': 'other'}
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime.now(timezone.utc))
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(seconds=5)
    data = hass.data['power_sync']['entry-1']
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True}
    data['amber_prices'] = {'import_cents': 8}
    data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(True, 'recovery', 'price_level_recovery'))
    executor._start_charging = AsyncMock()
    params = {'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a',
              'owner_mode': 'solar_surplus', 'dynamic_mode': 'solar_surplus',
              'shared_loadpoint_binding': True, 'charger_type': 'generic',
              'min_charge_amps': 6, 'max_charge_amps': 32, 'voltage': 230, 'phases': 1}
    candidate = {'eligible': True, 'capacity_kw': 8, 'max_kw': 7.36, 'min_kw': 1.38,
                 'floor_soc': .5, 'parallel': False, 'selection_changed': selector.last_changed,
                 'params': params}
    monkeypatch.setattr(ev_planner, '_shared_live_opportunity_decision', AsyncMock(return_value=('solar_surplus', candidate)))
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: False)
    start = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, '_action_start_ev_charging_dynamic', start)
    actions._dynamic_ev_state['entry-1'] = {'generic_ev': {'active': True, 'active_profile_id': 'shared_ev_profile_a',
        'params': {'owner_mode': 'price_level_recovery'}}}
    try:
        asyncio.run(executor.evaluate_all_vehicles(8))
        request = data['_shared_opportunity_request']
        assert request['mode'] == 'solar_surplus'
        assert request['profile'] == 'shared_ev_profile_a'
        data['optimization_coordinator']._schedule_settings_reoptimization.assert_called_once()
        start.assert_not_awaited()
        executor._start_charging.assert_not_awaited()
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
        asyncio.run(executor.evaluate_all_vehicles(8))
        assert start.await_count == 1
        assert start.await_args.args[2]['_opportunity_generation'] == request['generation'], {k:(request.get(k), data['_shared_opportunity_request'].get(k)) for k in request if request.get(k) != data['_shared_opportunity_request'].get(k)}
        data['_shared_loadpoint_handover'] = {'profile': 'shared_ev_profile_a', 'loadpoint': 'generic_ev',
            'owner_mode': 'solar_surplus', 'pending': {'settled_observation': {'power': 0}}, 'reaffirmed': True}
        actions._dynamic_ev_state['entry-1'].pop('generic_ev')
        asyncio.run(executor.evaluate_all_vehicles(8))
        assert start.await_count == 2
        assert start.await_args.args[2]['_opportunity_generation'] == request['generation'], {k:(request.get(k), data['_shared_opportunity_request'].get(k)) for k in request if request.get(k) != data['_shared_opportunity_request'].get(k)}
    finally:
        actions._dynamic_ev_state.clear()


def test_opportunity_revalidates_price_policy_before_controller_start(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
        executor = SimpleNamespace(config_entry=entry,
            get_charging_decision=AsyncMock(return_value=(False, 'unplugged', '')))
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                  '_opportunity_generation': 'generation', 'notify_on_start': False}
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
        assert not actions._dynamic_ev_state.get(entry.entry_id, {}).get('generic_ev')
        hass.services.async_call.assert_not_awaited()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_opportunity_rechecks_after_solar_soc_await(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        valid = [True]
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: valid[0])
        async def check_soc(*args):
            valid[0] = False
            return None
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', check_soc)
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'solar_surplus', 'owner_mode': 'solar_surplus',
                  '_opportunity_generation': object(), 'notify_on_start': False}
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
        assert not actions._dynamic_ev_state.get(entry.entry_id, {}).get('generic_ev')
        hass.services.async_call.assert_not_awaited()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('outgoing', ['price_level_recovery', 'solar_surplus'])
@pytest.mark.parametrize('proof', ['verified', 'missing_allocation', 'battery_discharge', 'downrate', 'lost_authority'])
@pytest.mark.parametrize('backend', ['generic', 'evac'])
def test_verified_grid_smart_handover_keeps_the_same_physical_session(monkeypatch, outgoing, proof, backend):
    from test_shared_loadpoint_action_guard import _generic_params
    from power_sync.automations import external_session_reconciler

    hass, entry = _Hass(), _Entry()
    profile, physical = 'shared_ev_profile_a', 'generic_ev'
    hardware = _generic_params()
    if backend == 'evac':
        physical = 'sigenergy_charger'
        entry.options = {**entry.options, 'generic_charger_enabled': False, 'sigenergy_charger_enabled': True,
                         'sigenergy_charger_type': 'evac', 'sigenergy_charger_host': 'charger.invalid'}
        hardware = dict(charger_type='sigenergy', sigenergy_charger_type='evac')
    now = datetime.now(timezone.utc)
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=2)
    hass.states.get('switch.shared_ev').state = 'on'
    pilot = hass.states.get('number.shared_ev_amps')
    pilot.state, pilot.last_reported = '8', now
    observed = {'amps': 8, 'at': now}
    authorized = {'value': proof != 'missing_allocation'}
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=outgoing, session_id='shared-session',
                                         extra={'active_profile_id': profile, 'last_commanded_amps': 8})
    runtime = dict(active=True, charging_started=True, current_amps=8, active_profile_id=profile,
                   session_id='shared-session', params={**hardware, 'owner_mode': outgoing,
                   'voltage': 230, 'phases': 1}, ownership=lease)
    session = SimpleNamespace(id='shared-session', logical_vehicle_id=profile, pending=False)
    data = hass.data['power_sync'][entry.entry_id]
    allocation = 1.38 if proof == 'downrate' else 1.84
    data.update(session_manager=SimpleNamespace(active_sessions={physical: session}),
                optimization_coordinator=SimpleNamespace(_enabled=True,
                    _last_ev_source_by_vehicle_w={profile: {'grid': [allocation * 1000], 'solar': [0.], 'battery': [0.]}}))
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *_: True)
    monkeypatch.setattr(actions, '_shared_smart_handover_adopted', lambda *_: authorized['value'])
    monkeypatch.setattr(actions, '_optimizer_ev_slot', lambda *_: (data['optimization_coordinator'], None, 0, allocation))
    async def site(*_):
        if proof == 'lost_authority':
            authorized['value'] = False
        load_w = 500 + observed['amps'] * 230
        return dict(site_measured_at=observed['at'], battery_power=1000. if proof == 'battery_discharge' else 0.,
                    grid_power=load_w, solar_power=0., site_load_power=load_w)

    native = SimpleNamespace(read_state=AsyncMock(side_effect=lambda: SimpleNamespace(
        raw_state=5, is_charging=True, power_kw=observed['amps'] * .23)),
        read_evac_charging_amps=AsyncMock(side_effect=lambda: observed['amps']), disconnect=AsyncMock())
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda cfg: native)
    monkeypatch.setattr(actions, '_get_tesla_live_status', site)
    monkeypatch.setattr(external_session_reconciler, 'generic_stop_observation_from_hass',
                        lambda *_a, **_k: SimpleNamespace(charging=True, power_kw=observed['amps'] * .23,
                                                        observed_at=observed['at']))

    async def downrate(_hass, _entry, _physical, amps, params):
        assert amps == 6 and params['_unmodeled_solar_write_ready']()
        observed.update(amps=amps, at=datetime.now(timezone.utc))
        pilot.state, pilot.last_reported = str(amps), observed['at']
        return True

    write = AsyncMock(side_effect=downrate)
    monkeypatch.setattr(actions, '_set_vehicle_amps', write)
    incoming = {**hardware, 'owner_mode': 'smart_schedule', 'dynamic_mode': 'battery_target',
                'active_logical_vehicle_id': profile, '_smart_handover_source': 'grid_free',
                'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 16}

    result = asyncio.run(actions._try_active_shared_opportunity_handover(
        hass, entry, physical, runtime, incoming, live_import_limit_kw=14.2, start_amps=16))
    transferred = proof in ('verified', 'downrate')
    assert result is (True if transferred else None)
    assert ownership.get_ev_ownership(hass, entry, physical)[1]['owner_mode'] == (
        'smart_schedule' if transferred else outgoing)
    assert data['session_manager'].active_sessions[physical] is session
    assert runtime['session_id'] == 'shared-session'
    assert runtime['current_amps'] == (6 if proof == 'downrate' else 8)
    assert write.await_count == (1 if proof == 'downrate' else 0)
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize('successor', ['pending', 'zero', 'adopted', 'other_profile'])
def test_only_unallocated_exact_recovery_retires_outgoing_opportunity(monkeypatch, successor):
    from test_shared_loadpoint_action_guard import _generic_params
    from power_sync.automations import ev_pricing

    hass, entry = _Hass(), _Entry()
    profile, physical = 'shared_ev_profile_a', 'generic_ev'
    now = datetime.now(timezone.utc)
    hass.states.get('sensor.connected_vehicle').last_changed = now
    config = dict(_generic_params(), owner_mode='price_level_opportunity', shared_loadpoint_binding=True,
                  active_logical_vehicle_id=profile)
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=config['owner_mode'],
                                         session_id='same', extra={'active_profile_id': profile})
    runtime = dict(active=True, session_id='same', current_amps=8, params=config, ownership=lease)
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    request = dict(mode='price_level_recovery', profile=('shared_ev_profile_b' if successor == 'other_profile' else profile),
                   selection_changed=now, decided_at=now, price_cents=2., generation='new')
    data = hass.data['power_sync'][entry.entry_id]
    data.update(_shared_opportunity_request=request, optimization_coordinator=SimpleNamespace(_enabled=True))
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_pricing, 'get_automation_import_price', lambda _: 2.)
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *_: successor == 'adopted')
    stop = AsyncMock(return_value=False)
    monkeypatch.setattr(actions, '_stop_dynamic_under_transition_lock', stop)

    asyncio.run(actions._set_vehicle_amps(hass, entry, physical, 0, config))
    stop.assert_awaited_once()
    assert stop.await_args is not None
    assert stop.await_args.args[-1]['_shared_runtime_pause'] is (successor not in ('pending', 'zero'))
    # Failed/unconfirmed teardown still owns the exact same lease.
    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease


def test_smart_taking_price_session_settles_outgoing_executor(monkeypatch):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                  'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
        state.charging_mode = 'price_level_opportunity'
        state.is_charging = True
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        ev_planner._bind_shared_executor_runtime(executor, state, 'shared_ev_profile_a', 'price_level')
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        incoming = {**params, 'owner_mode': 'smart_schedule', 'allow_ownership_takeover': True}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert runtime.get('pending_stop')
        states['sensor.shared_ev_power'] = SimpleNamespace(
            state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not state.is_charging
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert ownership.get_ev_ownership(hass, entry, 'generic_ev')[1]['owner_mode'] == 'smart_schedule'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('incoming_mode,incoming_owner', [
    ('battery_target', 'smart_schedule'),
    ('solar_surplus', 'smart_schedule_solar_surplus'),
])
def test_smart_takeover_waits_when_enabled_optimizer_has_no_matching_adoption(monkeypatch, incoming_mode, incoming_owner):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                  'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        data['optimization_coordinator'] = SimpleNamespace(_enabled=True)
        incoming = {**params, 'dynamic_mode': incoming_mode,
                    'owner_mode': incoming_owner, 'allow_ownership_takeover': True}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert not runtime.get('pending_stop')
        assert ownership.get_ev_ownership(hass, entry, 'generic_ev')[1]['owner_mode'] == 'price_level_opportunity'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_real_solar_policy_optimizer_and_fenced_price_handover(monkeypatch, tmp_path):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    import json
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_loadpoint_action_guard import _generic_params
    writer_module = importlib.import_module('power_sync.decision_diagnostics')
    capture_module = importlib.import_module('power_sync.regression.capture')
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        data = hass.data['power_sync'][entry.entry_id]
        store = Store()
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': True, 'opportunity_price_cents': 10},
            'vehicle_charging_configs': [{'vehicle_id': 'shared_ev_profile_a', 'charger_type': 'generic',
                'solar_charging_enabled': True, 'max_amps': 8, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        data.update(automation_store=store, amber_prices={'import_cents': 8})
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
            'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_recovery',
            'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=90)
        executor._get_ev_soc = AsyncMock(return_value=14)
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        executor.apply_preserve_home_battery = AsyncMock()
        price_state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
        price_state.is_charging = True
        ev_planner._bind_shared_executor_runtime(executor, price_state, 'shared_ev_profile_a', 'price_level')
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
        now = datetime.now(timezone.utc)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        live = {'battery_soc': 90, 'solar_power': 7000, 'grid_power': -5000,
                'battery_power': 0, 'load_power': 2000}
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        ev_power = {'value': 2.0}
        async def observed(*a, **k): return ev_power['value'], True
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', observed)
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=lambda: None, _config=SimpleNamespace(interval_minutes=60),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
        data['optimization_coordinator'] = coordinator
        def begin(active):
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            data['_shared_loadpoint_cycle_context'] = {'binding_id': 'generic_ev',
                'active_profile_id': 'shared_ev_profile_a', 'physical_active': active}
        writer = writer_module.AsyncDecisionWriter(tmp_path)
        writer.start()
        data['decision_diagnostics'] = writer
        begin(True)
        await executor.evaluate_all_vehicles(8)
        request = data['_shared_opportunity_request']
        assert request['mode'] == 'solar_surplus' and not runtime.get('pending_stop')
        await writer.queue.join()
        events = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
        decision_event = next(event for event in events if event['event'] == 'shared_opportunity_decision')
        assert decision_event['source'] == 'solar_surplus'
        assert decision_event['opportunity_generation'] == request['generation']
        assert decision_event['solar_surplus_kw'] == pytest.approx(6.5)
        timestamps = [now + timedelta(hours=i) for i in range(8)]
        plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
        coordinator._pending_ev_charge_plan = plans
        optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=40000, max_charge_w=14700, max_discharge_w=10000,
            max_grid_import_w=5000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
        recorder = writer.new_solver_recorder('AUD')
        with capture_module.record_cycle(optimizer, recorder):
            result = optimizer.optimize(import_prices=[.08]*8, export_prices=[.05]*8,
                solar_forecast=[6.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
                schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
            coordinator._decision_diagnostic_trace_id = 'b' * 32
            coordinator._last_diagnostic_plan_trace_id = 'b' * 32
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            recorder.record_stage('committed', result.schedule, result=result)
            recorder.finish_cycle('committed')
        assert writer.emit_solver_capture(recorder, trace_id=coordinator._decision_diagnostic_trace_id)
        await writer.queue.join()
        events = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
        adopted_event = next(event for event in events if event['event'] == 'shared_opportunity_adoption')
        assert adopted_event['opportunity_generation'] == request['generation']
        assert adopted_event['success'] is True and adopted_event['planned_ev_kw'] > 0
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[0]
        begin(True)
        await executor.evaluate_all_vehicles(8)
        assert runtime.get('pending_stop')
        # A newer adoption before readback must not relabel the old stop.
        replacement = optimizer.optimize(import_prices=[.08]*8, export_prices=[.05]*8,
            solar_forecast=[5.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
            schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
        coordinator._decision_diagnostic_trace_id = 'c' * 32
        coordinator._last_diagnostic_plan_trace_id = 'c' * 32
        coordinator._current_schedule = replacement.schedule
        coordinator._get_current_action = lambda: replacement.schedule.actions[0]
        _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, replacement)
        states['sensor.shared_ev_power'] = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
            last_reported=datetime.now(timezone.utc))
        await asyncio.create_task(actions.async_reconcile_pending_shared_stops(hass, entry))
        ev_power['value'] = 0
        live['grid_power'] = -7000
        begin(False)
        await executor.evaluate_all_vehicles(8)
        solar = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert solar['params']['owner_mode'] == 'solar_surplus'
        await writer.close()
        events = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
        capture = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text())
        assert capture['trace_id'] == adopted_event['trace_id']
        assert capture['capture']['errors'] == 0
        outcome = capture['capture']['cycles'][0]['stages'][0]['ev_outcome']
        assert [ev['first_slot_w'] for ev in outcome['by_vehicle'].values()] == pytest.approx(
            [adopted_event['planned_ev_kw'] * 1000])
        linked = [event for event in events if event.get('trigger_plan_trace_id') == adopted_event['trace_id']]
        attempt = next((event for event in linked if event['event'] == 'shared_opportunity_execution'), None)
        assert attempt is not None, 'the execution attempt must identify the adopted site plan'
        assert attempt['trigger_opportunity_generation'] == request['generation']
        assert attempt['owner_mode'] == 'solar_surplus'
        stop_request = next(event for event in linked if event['event'] == 'dynamic_stop_requested')
        amps_result = next(event for event in linked if event['event'] == 'command_handler_result'
                           and event['command'] == 'set_amps')
        dispatch = next((event for event in linked if event['event'] == 'shared_stop_dispatched'), None)
        stop_observation = next(event for event in linked if event['event'] == 'stop_observation' and event['charging'] is False)
        assert dispatch is not None, 'the physical stop boundary must be recorded separately from the handler result'
        assert dispatch['trace_id'] == stop_observation['trace_id']
        assert datetime.fromisoformat(dispatch['stop_dispatched_at']) <= datetime.fromisoformat(stop_observation['timestamp_utc'])
        assert stop_request['sequence'] < dispatch['sequence'] < stop_observation['sequence']
        assert attempt['trace_id'] == stop_request['trace_id'] == amps_result['trace_id'] == stop_observation['trace_id']
        assert amps_result['requested_amps'] == 0 and amps_result['outcome'] == 'returned_true'
        assert stop_request['sequence'] < amps_result['sequence'] < stop_observation['sequence']
        assert any(event['event'] == 'shared_opportunity_execution' and event.get('trigger_plan_trace_id') == 'c' * 32
                   for event in events)
        assert all(event['trigger_opportunity_generation'] == request['generation'] for event in linked)
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_real_price_policy_optimizer_and_fenced_solar_handover(monkeypatch):
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        data = hass.data['power_sync'][entry.entry_id]
        store = Store()
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': True, 'opportunity_price_cents': 10},
            'vehicle_charging_configs': [{'vehicle_id': 'shared_ev_profile_a', 'charger_type': 'generic',
                'solar_charging_enabled': True, 'max_amps': 32, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        data.update(automation_store=store, amber_prices={'import_cents': 8})
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
            'dynamic_mode': 'solar_surplus', 'owner_mode': 'solar_surplus', 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        runtime.update(current_amps=6, target_amps=6, charging_started=True)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=90)
        executor._get_ev_soc = AsyncMock(return_value=14)
        executor.apply_preserve_home_battery = AsyncMock()
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'controlled readback')))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
        now = datetime.now(timezone.utc)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        live = {'battery_soc': 90, 'solar_power': 4000, 'grid_power': -1000,
                'battery_power': 0, 'load_power': 2000}
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        ev_power = {'value': 2.0}
        async def observed(*a, **k): return ev_power['value'], True
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', observed)
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=lambda: None, _config=SimpleNamespace(interval_minutes=60),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
        data['optimization_coordinator'] = coordinator
        def begin(active):
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            data['_shared_loadpoint_cycle_context'] = {'binding_id': 'generic_ev',
                'active_profile_id': 'shared_ev_profile_a', 'physical_active': active}
        begin(True)
        await executor.evaluate_all_vehicles(8)
        request = data['_shared_opportunity_request']
        assert request['mode'] == 'price_level_recovery' and not runtime.get('pending_stop')
        timestamps = [now + timedelta(hours=i) for i in range(8)]
        plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
        coordinator._pending_ev_charge_plan = plans
        optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=40000, max_charge_w=14700, max_discharge_w=10000,
            max_grid_import_w=10000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
        result = optimizer.optimize(import_prices=[.08]*8, export_prices=[.05]*8,
            solar_forecast=[3.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
            schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
        _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[0]
        begin(True)
        await executor.evaluate_all_vehicles(8)
        assert runtime.get('pending_stop')
        states['sensor.shared_ev_power'] = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
            last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        ev_power['value'] = 0
        live['grid_power'] = -3000
        begin(False)
        await executor.evaluate_all_vehicles(8)
        price = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert price['params']['owner_mode'] == 'price_level_recovery'
        price['params']['_opportunity_generation'] = request['generation']
        prior_params = price['params']
        # A tariff transition keeps the active session, but writes must wait
        # for the new nonpositive site allocation, not reuse the paid grant.
        data['amber_prices']['import_cents'] = -5
        begin(True)
        await executor.evaluate_all_vehicles(-5)
        assert actions._dynamic_ev_state[entry.entry_id]['generic_ev'] is price
        assert price['active'] and not price.get('pending_stop')
        assert data['_shared_opportunity_request']['price_cents'] == -5
        assert data['_shared_opportunity_request']['generation'] != request['generation']
        assert prior_params['_opportunity_generation'] == request['generation']
        assert price['params'] is prior_params
        assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', prior_params)
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def _idle_shared_smart_site(monkeypatch, backend):
    from test_shared_pause_evac_behavior import FakeEvac, setup
    from power_sync.automations.ev_ownership import release_ev_ownership

    hass, entry, _, physical, params, _, _ = setup(backend)
    actions._dynamic_ev_state.clear()
    release_ev_ownership(hass, entry, physical)
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    original_get = hass.states.get
    soc = _Hass(profile_a_soc='45').states.get('sensor.tank_soc')
    hass.states.get = lambda entity: soc if entity == 'sensor.tank_soc' else original_get(entity)
    hass.states.get('switch.shared_ev').state = 'off'
    controller = FakeEvac()
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease', AsyncMock(
        return_value=SimpleNamespace(binding_id=physical, fresh=True, charging=False)))
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
        'battery_soc': 90, 'grid_power': -1000, 'battery_power': 0, 'solar_power': 3600, 'load_power': 2000,
    }))
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    incoming = {**params, 'vehicle_id': 'shared_ev_profile_a', 'owner_mode': 'smart_schedule',
                'dynamic_mode': 'battery_target', '_smart_handover_source': 'grid_offpeak',
                '_smart_handover_plan_id': id(params), '_optimizer_smart_start': False,
                '_smart_max_grid_price_cents': 35., 'max_grid_import_kw': 12.5, 'voltage': 230, 'notify_on_start': False}
    return hass, entry, controller, incoming


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case,expected_starts', [
    ('old_paid', 0), ('late_paid', 1), ('price_above_cap', 0), ('missing_price', 0),
    ('no_headroom', 0), ('selector_changed', 0), ('selector_during_rate', 0),
    ('solar_old_paid', 0), ('solar_shortfall', 0), ('draft_only', 0), ('adopted', 1),
    ('adopted_withdrawn', 0), ('adopted_withdrawn_during_rate', 0),
])
def test_cheapest_departure_reaches_only_authorized_charger_start(monkeypatch, backend, case, expected_starts):
    from importlib import import_module

    ev_pricing = import_module('power_sync.automations.ev_pricing')
    hass, entry, controller, _ = _idle_shared_smart_site(monkeypatch, backend)
    site = hass.data['power_sync'][entry.entry_id]
    entry.options['electricity_provider'] = 'amber'
    profile = 'shared_ev_profile_a'
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, '_get_grid_capacity_kw', lambda: 12.5)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    monkeypatch.setattr(actions.dt_util, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(actions.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    monkeypatch.setattr(actions.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(ev_planner.dt_util, 'as_local', lambda stamp: stamp.astimezone(timezone.utc), raising=False)

    def set_clock(stamp):
        monkeypatch.setattr(actions.dt_util, 'now', lambda: stamp, raising=False)
        monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: stamp, raising=False)
        monkeypatch.setattr(ev_pricing.dt_util, 'now', lambda: stamp, raising=False)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: stamp, raising=False)

    def make_draft(slot, *, solver_case=False):
        # Both paid slots have the same price. At the 5-minute scale a free
        # slot supplies 0.61 kWh, leaving a 0.40 kWh paid remainder.
        is_solar = case.startswith('solar_')
        step = timedelta(hours=1) if is_solar else timedelta(minutes=5)
        costs = [16., 16.] if solver_case else [31., 0., 31.]
        if is_solar:
            costs = [10., 10.]
        prices = [ev_planner.PriceForecast(hour=(slot + i * step).isoformat(),
                    end_time=(slot + (i + 1) * step).isoformat(),
                    import_cents=cost, export_cents=10. if is_solar else 0., period='offpeak')
                  for i, cost in enumerate(costs)]
        solar = [ev_planner.SurplusForecast(hour=prices[1].hour, solar_kw=3.,
                    load_kw=0., surplus_kw=3., confidence=.9)] if is_solar else []
        energy = 7.36 / 12 if solver_case else .20 if is_solar else 7.36 / 12 + .40
        set_clock(slot)
        return asyncio.run(planner._plan_cost_optimized(
            profile, 45, 80, slot + len(costs) * step, energy, 7.36,
            solar, prices, max_grid_price_cents=35.,
        ))

    if case.startswith('adopted'):
        def draft_factory(_profile, current):
            return make_draft(current - timedelta(minutes=5), solver_case=True)

        coordinator, adopted, now = _adopt_solved_smart_overlap(
            monkeypatch, hass, entry, slot_kw=7.36, draft_factory=draft_factory,
        )
        set_clock(now)
        executor = ev_planner.get_auto_schedule_executor()
        executor.planner = planner
        draft = executor.get_state(profile).current_plan
        settings = executor.get_settings(profile)
        state = executor.get_state(profile)
        state.current_plan = draft
        assert executor.get_execution_plan(profile, state) is adopted['plan']
        if case != 'adopted':
            assert asyncio.run(planner.should_charge_now(profile, draft, 0., 16., 90.))[0]
        if case == 'adopted_withdrawn':
            # Keep the same clock, price, headroom and draft, lose only the
            # current site allocation. The later draft is not Start authority.
            coordinator._adopted_smart_handover = {}
            assert executor.get_execution_plan(profile, state) is state.current_plan
    else:
        first = datetime(2026, 12, 19, 8, tzinfo=timezone.utc)
        executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
        monkeypatch.setattr(ev_planner, '_auto_schedule_executor', executor)
        settings = executor.get_settings(profile)
        state = executor.get_state(profile)
        state.current_plan = make_draft(first)
        now = first + timedelta(minutes={'old_paid': 0, 'solar_old_paid': 0, 'solar_shortfall': 60}.get(case, 10))
        hass.states.get('sensor.connected_vehicle').last_changed = first - timedelta(minutes=1)
        if case == 'draft_only':
            site['optimization_coordinator'] = SimpleNamespace(_enabled=True, _adopted_smart_handover={})

    set_clock(now)
    if case == 'selector_changed':
        hass.states.get('sensor.connected_vehicle').state = 'tesla'
    executor._get_vehicle_soc = AsyncMock(return_value=45)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    settings.charger_type = backend
    settings.enabled, settings.target_soc = True, 80
    settings.priority = ev_planner.ChargingPriority.COST_OPTIMIZED
    settings.limit_grid_import = False
    settings.max_grid_price_cents = 35.
    settings.min_charge_amps, settings.max_charge_amps = 6, 32
    settings.voltage, settings.phases = 230, 1
    state.last_plan_update = now.replace(tzinfo=None)
    live_cents = 16. if case.startswith('adopted') else {
        'solar_old_paid': 10., 'solar_shortfall': 10., 'price_above_cap': 35.01, 'missing_price': None,
    }.get(case, 31.)
    site['amber_coordinator'] = SimpleNamespace(data={'current': [dict(
        channelType='general', type='CurrentInterval', estimate=False, duration=5,
        endTime=(now + timedelta(minutes=5)).isoformat(), perKwh=live_cents,
    ), dict(channelType='feedIn', perKwh=-10.)]})
    grid_w = 12500. if case == 'no_headroom' else 0.
    live = dict(battery_soc=90., grid_power=grid_w, load_power=grid_w,
                battery_power=0., solar_power=0.)
    sample_live = AsyncMock(return_value=live)
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', sample_live)
    if case == 'solar_shortfall':
        assert state.current_plan.estimated_solar_kwh == pytest.approx(.20)
        assert state.current_plan.estimated_grid_kwh == 0.
        site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            'grid_power': 0., 'solar_power': 0., 'battery_power': 0., 'last_update': now,
        })

    if case.endswith('_during_rate'):
        def revoke():
            if case == 'selector_during_rate':
                hass.states.get('sensor.connected_vehicle').state = 'tesla'
            else:
                site['optimization_coordinator']._adopted_smart_handover = {}

        async def set_rate(amps):
            assert await controller.set_amps(amps)
            revoke()
            return True

        async def generic_service(domain, service, *_args, **_kwargs):
            if (domain, service) == ('number', 'set_value'):
                revoke()

        controller.set_charging_amps.side_effect = set_rate
        hass.services.async_call.side_effect = generic_service

    try:
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        asyncio.run(executor._evaluate_vehicle(profile, settings, live, live_cents))
        generic_starts = [call for call in hass.services.async_call.await_args_list
                          if call.args[:2] == ('switch', 'turn_on')]
        assert len(generic_starts) == (expected_starts if backend == 'generic' else 0), state.last_decision_reason
        assert controller.start_charging.await_count == (expected_starts if backend == 'sigenergy' else 0), state.last_decision_reason
        if case == 'solar_shortfall':
            assert state.last_decision_reason.startswith('Surplus 0.0kW < min')
        if case == 'no_headroom':
            sample_live.assert_awaited()
        if not expected_starts:
            generic_rate = any(call.args[:2] == ('number', 'set_value')
                               for call in hass.services.async_call.await_args_list)
            assert generic_rate is (backend == 'generic' and case.endswith('_during_rate'))
            assert bool(controller.set_charging_amps.await_count) is (
                backend == 'sigenergy' and case.endswith('_during_rate')
            )
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_paid_smart_draft_cannot_start_an_idle_shared_charger(monkeypatch, backend):
    hass, entry, controller, incoming = _idle_shared_smart_site(monkeypatch, backend)
    site = hass.data['power_sync'][entry.entry_id]
    site['optimization_coordinator'] = SimpleNamespace(_enabled=True, _adopted_smart_handover={})
    site['amber_prices'] = {'import_cents': 31.0}
    try:
        assert not asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming))
        hass.services.async_call.assert_not_awaited()
        controller.set_charging_amps.assert_not_awaited()
        controller.start_charging.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('enabled,selected,starts,handoff', [
    (True, 'tank', True, False), (False, 'tank', True, False), (False, 'tesla', False, False),
    (None, 'tank', True, False), (False, 'tank', True, 'active'), (False, 'tank', True, 'pending'),
    (False, 'tank', True, 'recovered'), (False, 'tank', True, 'retry'),
])
def test_stored_sigenergy_smart_uses_only_the_current_selected_binding(monkeypatch, enabled, selected, starts, handoff):
    from importlib import import_module

    ev_pricing = import_module('power_sync.automations.ev_pricing')

    backend = 'sigenergy' if enabled else 'generic'
    hass, entry, controller, _ = _idle_shared_smart_site(monkeypatch, backend)
    entry.options = {**entry.options, 'sigenergy_charger_enabled': enabled}
    if enabled is None:
        entry.options.pop('sigenergy_charger_enabled')
    profile = 'shared_ev_profile_a'
    _, _, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=7.36)
    site = hass.data['power_sync'][entry.entry_id]
    entry.options['electricity_provider'] = 'amber'
    site['amber_coordinator'] = SimpleNamespace(data={'current': [dict(
        channelType='general', type='CurrentInterval', estimate=False, duration=5,
        endTime=(now + timedelta(minutes=5)).isoformat(), perKwh=16.,
    )]})
    hass.states.get('sensor.connected_vehicle').state = selected
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now)
    monkeypatch.setattr(ev_pricing.dt_util, 'now', lambda: now + timedelta(seconds=1), raising=False)
    executor = ev_planner.get_auto_schedule_executor()
    executor.planner = ev_planner.ChargingPlanner(hass, entry)
    settings = ev_planner.AutoScheduleSettings(vehicle_id=profile, charger_type='sigenergy', enabled=True,
                                               max_grid_price_cents=35.)
    state = executor.get_state(profile)

    async def scenario():
        if handoff:
            import ast
            import logging
            from typing import Any

            from test_config_flow_weather_options import CONFIG_FLOW_PATH, INIT_PATH, _options_flow_method

            generic_options = {**entry.options, 'sigenergy_charger_type': 'evac',
                               'sigenergy_charger_host': 'charger.invalid'}
            physical = 'sigenergy_charger'
            evac_options = {**generic_options, 'sigenergy_charger_enabled': True, 'generic_charger_enabled': False,
                            'sigenergy_charger_type': 'evac', 'sigenergy_charger_host': 'charger.invalid'}
            params = dict(vehicle_id=physical, active_logical_vehicle_id=profile, logical_vehicle_id=profile,
                          charger_type='sigenergy', sigenergy_charger_type='evac',
                          shared_loadpoint_binding=True, owner_mode='smart_schedule')
            runtime = dict(active=True, charging_started=True, current_amps=16, params=params,
                           active_profile_id=profile, session_id='old-evac-session')
            actions._dynamic_ev_state[entry.entry_id] = {physical: runtime}
            ownership.claim_ev_ownership(hass, entry, physical, owner_mode='smart_schedule',
                                         extra={'active_profile_id': profile, 'session_id': 'old-evac-session'})
            _, lease = ownership.get_ev_ownership(hass, entry, physical)
            assert lease is not None
            save = Mock(return_value='saved')
            form = _options_flow_method('_save_ev_options_and_capacities')
            fields = [node for node in ast.parse(CONFIG_FLOW_PATH.read_text()).body
                      if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                      and target.id.startswith('CONF_SHARED_PROFILE_') and target.id.endswith('_FORM')
                      for target in node.targets)]
            namespace: dict[str, Any] = dict(__package__='power_sync', Any=object, FlowResult=object)
            exec(compile(ast.Module(body=[*fields, form], type_ignores=[]), str(CONFIG_FLOW_PATH), 'exec'), namespace)
            flow = SimpleNamespace(hass=hass, config_entry=entry, _get_shared_schedule_store=lambda: None,
                                   _get_shared_capacity_store=lambda: None, _save_ev_options=save,
                                   _get_option=lambda key, default=None: entry.options.get(key, default))
            save_options = namespace[form.name]
            listener = next(node for node in ast.parse(INIT_PATH.read_text()).body
                            if isinstance(node, ast.AsyncFunctionDef) and node.name == '_async_options_update_listener')
            namespace.update(HomeAssistant=object, ConfigEntry=object, DOMAIN='power_sync', _LOGGER=logging.getLogger(__name__))
            reload_nodes = [node for node in ast.parse(INIT_PATH.read_text()).body
                            if isinstance(node, ast.AsyncFunctionDef)
                            and node.name in {'async_reload_entry', 'async_unload_entry'}]
            exec(compile(ast.Module(body=[listener, *reload_nodes], type_ignores=[]), str(INIT_PATH), 'exec'), namespace)
            reload_entry = AsyncMock()
            setup_entry = AsyncMock()
            namespace['async_setup_entry'] = setup_entry
            hass.config_entries = SimpleNamespace(async_reload=reload_entry)
            entry.options = evac_options
            site['_evac_stop_binding_at_setup'] = actions._shared_stop_binding_snapshot(entry)
            controller._read_input_registers.return_value = None
            controller.read_state = AsyncMock(return_value=None)
            controller.connect.return_value = handoff == 'pending'
            if handoff == 'pending':
                # This stop was dispatched while EVAC was still enabled.
                await actions._action_stop_ev_charging_dynamic(hass, entry, params)
                controller.stop_charging.assert_awaited_once()
                assert actions.is_shared_stop_fenced(hass, entry, physical)

            submitted = {**generic_options, 'generic_charger_enabled': False}
            assert await save_options(flow, submitted) == 'saved'
            save.assert_called_once_with(submitted)
            controller._read_input_registers.assert_not_awaited()
            controller.read_state.assert_not_awaited()
            # Apply the saved disable (also valid without any enabled backend),
            # then supply a Generic binding via an out-of-band options update.
            entry.options = submitted
            if handoff == 'retry':
                class Earlier(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return datetime.now(tz) - timedelta(seconds=31)

                with monkeypatch.context() as mp:
                    mp.setattr(actions, 'datetime', Earlier)
                    await namespace[listener.name](hass, entry)
            else:
                await namespace[listener.name](hass, entry)
            entry.options = generic_options
            assert not await executor._start_charging(profile, settings, state, 'grid_offpeak')
            hass.services.async_call.assert_not_awaited()
            await namespace[listener.name](hass, entry)
            reload_entry.assert_not_awaited()
            await namespace['async_reload_entry'](hass, entry)
            setup_entry.assert_not_awaited()
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert not actions._shared_positive_write_guard(hass, entry, params)()
            if handoff == 'recovered':
                # Model loss of the process: reuse only the durable fence,
                # not the old lease or command authority.
                actions._dynamic_ev_state.pop(entry.entry_id)
                ownership.release_ev_ownership(hass, entry, physical)
                site.pop('_shared_stop_fences')
                await actions.async_load_pending_shared_stops(hass, entry)
                assert actions._dynamic_ev_state[entry.entry_id][physical]['pending_stop']['recovered']
            if handoff == 'retry':
                controller.connect.return_value = True
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert not await executor._start_charging(profile, settings, state, 'grid_offpeak')
            hass.services.async_call.assert_not_awaited()
            if handoff == 'retry':
                controller.stop_charging.assert_awaited_once()
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease

            # Plugged in (B1) but physically idle: no unplug requirement.
            controller._read_input_registers.return_value = [2] + [0] * 11
            from test_automated_shared_sequence_cycle import _auto_evaluator

            poll = _auto_evaluator()
            queued = []
            namespace.update(hass=hass, entry=entry, auto_evaluation_lock=asyncio.Lock())
            exec(compile(ast.Module(body=[poll], type_ignores=[]), str(INIT_PATH), 'exec'), namespace)
            with monkeypatch.context() as mp:
                mp.setattr(hass, 'async_create_task', queued.append, raising=False)
                try:
                    await namespace[poll.name](now)
                finally:
                    await asyncio.gather(*queued)
            assert not actions.is_shared_stop_fenced(hass, entry, physical)
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
            assert controller.stop_charging.await_count == (1 if handoff in ('pending', 'retry') else 0)
            reload_entry.assert_awaited_once_with(entry.entry_id)

        assert await executor._start_charging(profile, settings, state, 'grid_offpeak') is starts
        generic_start = any(call.args[:2] == ('switch', 'turn_on') for call in hass.services.async_call.await_args_list)
        assert generic_start is (starts and not enabled)
        assert bool(controller.start_charging.await_count) is (starts and bool(enabled))
        assert settings.charger_type == 'sigenergy'

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_queued_trip_learning_respects_explicit_target_at_next_shared_stop(monkeypatch, backend):
    from importlib import import_module

    from test_shared_pause_evac_behavior import FakeEvac, setup

    recorder_module = import_module('power_sync.optimization.ev_history_recorder')
    conflict = import_module('power_sync.ev_mode_settings').SmartScheduleSettingsConflict

    async def scenario():
        hass, entry, stop_store, physical, params, runtime, lease = setup(backend)
        profile, sibling = 'shared_ev_profile_a', 'shared_ev_profile_b'
        now = datetime.now(timezone.utc)
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        get_state = hass.states.get
        charge = _Hass(profile_a_soc='62').states.get('sensor.tank_soc')
        hass.states.get = lambda entity: charge if entity == 'sensor.tank_soc' else get_state(entity)
        params.update(owner_mode='smart_schedule', dynamic_mode='battery_target')
        runtime.update(charging_started=True, session_id='learned-target-stop')
        lease.update(owner_mode='smart_schedule', session_id=runtime['session_id'])
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
        settings = executor.get_settings(profile)
        settings.enabled, settings.auto_apply_suggestions, settings.target_soc = True, True, 50
        executor.get_settings(sibling).target_soc = 80
        executor.get_state(profile).is_charging = True
        pair = recorder_module.EVHistorySources('sensor.tank_soc', 'device_tracker.tank')
        recorder = object.__new__(recorder_module.EVHistoryRecorder)
        recorder.points = {pair.identity: [
            [(first + timedelta(minutes=minute)).timestamp(), soc, home]
            for days in range(1, 7)
            for first in [(now - timedelta(days=days)).replace(hour=7, minute=0)]
            for minute, soc, home in ((0, 90, True), (25, 90, False), (75, 40, True))
        ]}
        store = SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
        site = hass.data['power_sync'][entry.entry_id]
        site.update(store=store, auto_schedule_executor=executor, optimization_coordinator=SimpleNamespace(
            _entry=entry, _use_historical_ev_data=True, _historical_ev_status={'vehicles': {profile: {}}},
            _ev_history_recorder=recorder,
        ))
        monkeypatch.setattr(recorder_module, 'discover_sources', lambda *_: {profile: pair})
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(executor, '_resolve_effective_charger_capability', AsyncMock(return_value=None))

        old_advice = executor.setting_suggestions(profile)
        assert [(row['kind'], row['suggested']) for row in old_advice['suggestions']] == [('target_soc', 65)]
        saving, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    queued.set()
                return await super().acquire()

        store._power_sync_ev_lock = ObservedLock()

        async def hold_owner_edit(data):
            assert data['auto_schedule_settings'][profile]['target_soc'] == 60
            saving.set()
            await release.wait()

        store.async_save.side_effect = hold_owner_edit
        owner_edit = asyncio.create_task(executor.async_save_settings_update(store, profile, {'target_soc': 60}))
        await asyncio.wait_for(saving.wait(), 2)
        reads = Mock(wraps=executor.setting_suggestions)
        monkeypatch.setattr(executor, 'setting_suggestions', reads)
        learn = asyncio.create_task(executor._auto_apply_setting_suggestions())
        try:
            await asyncio.wait_for(queued.wait(), 2)
            assert not learn.done()
            reads.assert_not_called()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(owner_edit, learn), 2)
        reads.assert_called_once_with(profile)
        with pytest.raises(conflict):
            await executor.async_apply_setting_suggestions(store, profile, expected=old_advice)
        store.async_save.assert_awaited_once()
        assert store.async_save.await_args.args[0]['auto_schedule_settings'][sibling]['target_soc'] == 80
        assert executor.get_settings(profile).target_soc == 60
        assert executor.get_settings(sibling).target_soc == 80

        # 62% would not stop a running session at the obsolete 65% target.
        await executor._evaluate_vehicle(profile, executor.get_settings(profile), {}, 20.)
        assert executor.get_state(profile).last_decision_reason.startswith('EV reached target 60%')
        pending = stop_store.saved['_shared_pending_stops'][physical]
        assert pending['profile_id'] == profile and pending['dispatch_at']
        if backend == 'sigenergy':
            controller.stop_charging.assert_awaited_once()
            controller.start_charging.assert_not_awaited()
        else:
            assert [c.args[:2] for c in hass.services.async_call.await_args_list] == [('switch', 'turn_off')]

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('command', ['start', 'rate', 'stop'])
def test_disabling_sigenergy_during_connection_revokes_cached_smart_write(monkeypatch, command):
    hass, entry, controller, _ = _idle_shared_smart_site(monkeypatch, 'sigenergy')
    params = {'charger_type': 'sigenergy', 'owner_mode': 'smart_schedule', 'vehicle_id': 'sigenergy_charger'}
    writes = []
    controller._shared_write_authorized = lambda: True  # An unguarded old path would write.

    async def after_connect(amps=None):
        entry.options['sigenergy_charger_enabled'] = False
        if not getattr(controller, '_shared_write_authorized', lambda: True)():
            return False
        writes.append(amps)
        return True

    controller.start_charging.side_effect = after_connect
    controller.set_charging_amps.side_effect = after_connect
    controller.stop_charging.side_effect = after_connect
    try:
        if command == 'start':
            result = asyncio.run(actions._start_sigenergy_charger(hass, entry, params, 8))
            controller.start_charging.assert_awaited_once()
        elif command == 'rate':
            result = asyncio.run(actions._set_sigenergy_charger_amps(hass, entry, params, 8))
            controller.set_charging_amps.assert_awaited_once_with(8)
        else:
            result = asyncio.run(actions._stop_sigenergy_charger(hass, entry, params))
            controller.stop_charging.assert_awaited_once()
        assert not result and not writes
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('change,starts', [
    ('full', False), ('unavailable', False), ('sensor_binding', False),
    ('modbus_binding', False), ('fallback', True),
])
def test_standalone_evac_smart_start_rechecks_owner_soc_at_write(monkeypatch, change, starts):
    hass, entry, controller, _ = _idle_shared_smart_site(monkeypatch, 'sigenergy')
    entry.options = {key: value for key, value in entry.options.items() if not key.startswith('shared_loadpoint_')}
    entry.options.update(generic_charger_enabled=False,
                         generic_charger_soc_entity='sensor.evac_soc',
                         generic_charger_soc_entity_2='sensor.evac_backup_soc')
    states = {key: SimpleNamespace(state='60', attributes={'unit_of_measurement': '%'})
              for key in ('sensor.evac_soc', 'sensor.evac_backup_soc', 'sensor.other_car')}
    original_get = hass.states.get
    monkeypatch.setattr(hass.states, 'get', lambda key: states.get(key) or original_get(key))
    params = {'charger_type': 'sigenergy', 'owner_mode': 'smart_schedule', 'vehicle_id': 'sigenergy_charger',
              '_standalone_evac_soc_scope': (('sensor.evac_soc', 'sensor.evac_backup_soc'), 80)}
    writes = []

    async def after_connect(amps=None):
        await asyncio.sleep(0)
        if change == 'full':
            states['sensor.evac_soc'].state = '85'
        elif change in ('unavailable', 'fallback'):
            states['sensor.evac_soc'].state = 'unavailable'
            if change == 'unavailable':
                states['sensor.evac_backup_soc'].state = 'unavailable'
        elif change == 'sensor_binding':
            entry.options['generic_charger_soc_entity'] = 'sensor.other_car'
        else:
            entry.options['sigenergy_charger_slave_id'] = 2
        if not controller._shared_write_authorized():
            return False
        writes.append('start')
        return True

    controller.start_charging.side_effect = after_connect
    result = asyncio.run(actions._start_sigenergy_charger(hass, entry, params))
    controller.start_charging.assert_awaited_once()
    assert result is starts
    assert writes == (['start'] if starts else [])


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('grid_kw,age,late,starts', [
    (1.5, 1, False, False), (-8., 120, False, False), (-8., 1, False, True), (-8., 1, True, False),
])
def test_strict_site_import_rechecks_live_headroom_for_shared_start(monkeypatch, backend, grid_kw, age, late, starts):
    hass, entry, controller, incoming = _idle_shared_smart_site(monkeypatch, backend)
    optimizer, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=7.36, solar_only=True)
    optimizer._config.max_grid_import_w = 0
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now + timedelta(seconds=1))
    site = hass.data['power_sync'][entry.entry_id]
    site['amber_prices'] = {'import_cents': 16.}
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
        'grid_power': grid_kw, 'solar_power': 10., 'battery_power': 0.,
        'last_update': now - timedelta(seconds=age),
    })
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
        'grid_power': grid_kw * 1000, 'solar_power': 10000., 'battery_power': 0., 'battery_soc': 75.,
    }))
    if late:
        async def lose_solar(*_args, **_kwargs):
            site['sigenergy_coordinator'].data['grid_power'] = 1.5
            return True

        async def lose_solar_after_generic_pilot(domain, service, *_args, **_kwargs):
            if (domain, service) == ('number', 'set_value'):
                await lose_solar()

        controller.set_charging_amps.side_effect = lose_solar
        hass.services.async_call.side_effect = lose_solar_after_generic_pilot
    incoming.update(_smart_handover_plan_id=id(adopted['plan']), _optimizer_smart_start=True,
                    _smart_handover_source=adopted['sources_by_slot'][1])
    try:
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is starts
        assert bool(controller.start_charging.await_count or any(
            call.args[:2] == ('switch', 'turn_on') for call in hass.services.async_call.await_args_list
        )) is starts
        if late:
            assert site['sigenergy_coordinator'].data['grid_power'] == 1.5
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('change', [
    'none', 'plan', 'selector', 'owner', 'no_surplus', 'plan_during_rate', 'selector_during_rate',
])
def test_recovered_ev_floor_solar_slot_reaches_only_current_charger(monkeypatch, backend, change):
    from dataclasses import replace
    from importlib import import_module
    from test_ev_load_profile_bucketing import _extract_coordinator_method

    hass, entry, controller, incoming = _idle_shared_smart_site(monkeypatch, backend)
    profile = 'shared_ev_profile_a'
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    slot = datetime(2026, 12, 19, 12, 5, tzinfo=timezone.utc)
    interval = timedelta(minutes=5)
    begin = slot - interval
    stamps = [begin, slot, slot + interval]
    now = slot + timedelta(seconds=1)
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = begin - interval
    for name in ('now', 'utcnow'):
        monkeypatch.setattr(actions.dt_util, name, lambda: now, raising=False)
    monkeypatch.setattr(actions.dt_util, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(actions.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    monkeypatch.setattr(actions.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
    battery = import_module('power_sync.optimization.battery_optimizer')
    intent = battery.EVChargePlan(
        profile, (6., 6., 0.), .25, charge_efficiency=1., min_power_kw=1.38,
        allow_grid=(False,) * 3, allow_battery=(True,) * 3,
        limit_grid_import=(True,) * 3, stop_at_battery_floor=(True,) * 3,
        battery_floor_soc=(.35,) * 3, window_source=('solar_surplus', 'solar_surplus', ''),
    )
    optimizer = battery.BatteryOptimizer(
        capacity_wh=40_000, max_charge_w=10_000, max_discharge_w=10_000,
        backup_reserve=.20, hardware_reserve=.05, interval_minutes=5, horizon_hours=1,
        efficiency=1., terminal_weight=0., max_grid_import_w=0,
    )
    imports = [.30] * 3
    solved = optimizer.optimize(import_prices=imports, export_prices=[.02] * 3,
        solar_forecast=[3., 3., 0.], load_forecast=[0.] * 3,
        current_soc=.35 + 5 / 40_000, schedule_timestamps=stamps,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=intent)
    assert solved.feasible and not solved.degraded and solved.solver_used == 'highs'
    assert solved.ev_charge_by_vehicle_w[profile] == pytest.approx([0., 3000., 0.])
    sources = solved.ev_source_by_vehicle_w[profile]
    assert sources['solar'] == pytest.approx([0., 3000., 0.])
    assert sources['battery'] == sources['grid'] == solved.grid_import_w == [0.] * 3

    draft = ev_planner.ChargingPlan(profile, 45, 80, stamps[2].isoformat(), .25)
    solved.schedule.last_updated = begin
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
        _config=SimpleNamespace(interval_minutes=5, max_grid_import_w=0),
        _current_schedule=solved.schedule, _get_current_action=lambda: solved.schedule.actions[1],
        _pending_ev_charge_plan=[intent], _pending_smart_plan_refs={profile: draft},
        _pending_smart_selector=(profile, 'sensor.connected_vehicle', selector.last_changed),
        _last_display_import_prices=imports, _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    _extract_coordinator_method('_adopt_solved_ev_series')(
        coordinator, solved, inputs_at=begin, settlement_import_prices=imports,
    )
    adopted = coordinator._adopted_smart_handover[profile]
    assert adopted['sources_by_slot'] == (None, 'solar_surplus', None)
    site = hass.data['power_sync'][entry.entry_id]
    site['optimization_coordinator'] = coordinator
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    settings = executor.get_settings(profile)
    settings.enabled = True
    settings.consume_battery_level = 35
    settings.limit_grid_import = settings.stop_at_battery_floor = True
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, '_auto_schedule_executor', executor)
    assert executor.get_execution_plan(profile, executor.get_state(profile)) is adopted['plan']
    site['amber_prices'] = {'import_cents': 30.}
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
        'grid_power': -3., 'solar_power': 3., 'battery_power': 0., 'last_update': now,
    })
    live = {
        'grid_power': -3000., 'solar_power': 3000., 'load_power': 0.,
        'battery_power': 0., 'battery_soc': 35.6,
    }
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=live))
    incoming.update(_smart_handover_plan_id=id(adopted['plan']), _optimizer_smart_start=True,
                    _smart_handover_source='solar_surplus', no_grid_import=True)

    def supersede():
        if change.startswith('plan'):
            coordinator._adopted_smart_handover[profile] = {**adopted, 'plan': replace(adopted['plan'])}
        elif change.startswith('selector'):
            selector.state = 'tesla'
            selector.last_changed = now
        elif change == 'owner':
            lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='manual_solar_surplus',
                session_id='replacement', extra={'active_profile_id': profile})
            assert lease and lease['session_id'] == 'replacement'
        elif change == 'no_surplus':
            site['sigenergy_coordinator'].data.update(grid_power=0., solar_power=0.)
            live.update(grid_power=0., solar_power=0.)

    if change.endswith('_during_rate'):
        async def set_rate(amps):
            assert await controller.set_amps(amps)
            supersede()
            return True

        async def write_service(domain, service, *_args, **_kwargs):
            if (domain, service) == ('number', 'set_value'):
                supersede()

        controller.set_charging_amps.side_effect = set_rate
        hass.services.async_call.side_effect = write_service
    else:
        supersede()

    try:
        starts = change == 'none'
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is starts
        services = hass.services.async_call.await_args_list
        pilots = [c.args[2]['value'] for c in services if c.args[:2] == ('number', 'set_value')]
        switches = [c.args[2]['entity_id'] for c in services if c.args[:2] == ('switch', 'turn_on')]
        rates = [c.args[0] for c in controller.set_charging_amps.await_args_list]
        writes_pilot = starts or change.endswith('_during_rate')
        assert pilots == ([13] if backend == 'generic' and writes_pilot else [])
        assert switches == (['switch.shared_ev'] if backend == 'generic' and starts else [])
        assert rates == ([13] if backend == 'sigenergy' and writes_pilot else [])
        assert controller.start_charging.await_count == int(backend == 'sigenergy' and starts)
        if backend == 'sigenergy' and starts:
            controller.start_charging.assert_awaited_once_with(amps=None)
        if starts:
            _, lease = ownership.get_ev_ownership(hass, entry, physical)
            assert lease['active_profile_id'] == profile
            assert lease['owner_mode'] == 'smart_schedule'
        if change == 'owner':
            _, lease = ownership.get_ev_ownership(hass, entry, physical)
            assert lease['session_id'] == 'replacement'
        permitted = {('number', 'set_value'), ('switch', 'turn_on')}
        if change.endswith('_during_rate'):
            permitted.add(('switch', 'turn_off'))  # An aborted Generic start can request idle cleanup.
        assert all(c.args[:2] in permitted for c in services), services
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('live_cents,estimate,late,starts', [
    (16., False, False, True), (34.41, False, False, False),
    (16., False, True, False), (16.5, True, False, True),
    (35.01, True, False, False), (None, False, False, False),
])
def test_paid_smart_start_only_uses_the_adopted_buy_price(monkeypatch, backend, live_cents, estimate, late, starts):
    from power_sync.automations import ev_pricing

    hass, entry, controller, incoming = _idle_shared_smart_site(monkeypatch, backend)
    entry.options['electricity_provider'] = 'amber'
    _, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=7.36)
    monkeypatch.setattr(ev_pricing.dt_util, 'now', lambda: now + timedelta(seconds=1), raising=False)
    site = hass.data['power_sync'][entry.entry_id]
    row = dict(
        channelType='general', type='CurrentInterval', estimate=estimate, duration=5,
        endTime=(now + timedelta(minutes=5)).isoformat(), perKwh=live_cents,
    )
    site['amber_coordinator'] = SimpleNamespace(data={'current': [row]})
    if late:
        async def set_rate(amps):
            assert await controller.set_amps(amps)
            row['perKwh'] = 34.41
            return True

        async def service(domain, method, *args, **kwargs):
            if (domain, method) == ('number', 'set_value'):
                row['perKwh'] = 34.41
        controller.set_charging_amps.side_effect = set_rate
        hass.services.async_call.side_effect = service
    incoming.update(_smart_handover_plan_id=id(adopted['plan']), _optimizer_smart_start=True,
                    _smart_handover_source=adopted['sources_by_slot'][1])
    try:
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is starts
        if late:
            controller.start_charging.assert_not_awaited()
            assert not any(call.args[:2] == ('switch', 'turn_on') for call in hass.services.async_call.await_args_list)
            assert row['perKwh'] == 34.41  # The first rate write was reached.
        elif not starts:
            hass.services.async_call.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
            controller.set_charging_amps.assert_not_awaited()
        elif backend == 'sigenergy':
            controller.set_charging_amps.assert_awaited_once_with(32)
            controller.start_charging.assert_awaited_once()
        else:
            assert any(call.args[:2] == ('switch', 'turn_on') for call in hass.services.async_call.await_args_list)
    finally:
        actions._dynamic_ev_state.clear()


def test_shared_trip_refresh_does_not_hide_a_committed_ev_rate(monkeypatch):
    hass, entry = _Hass(profile_a_soc='45'), _Entry()
    coordinator, adopted, _ = _adopt_solved_smart_overlap(monkeypatch, hass, entry)
    profile = 'shared_ev_profile_a'
    params = dict(owner_mode='smart_schedule', active_logical_vehicle_id=profile,
                  _smart_handover_plan_id=id(adopted['plan']))
    rate = actions._optimizer_planned_ev_charge_kw(hass, entry, 'generic_ev', params)
    assert rate == pytest.approx(2.)
    coordinator._historical_ev_plans = {profile: object()}
    assert actions._optimizer_planned_ev_charge_kw(hass, entry, 'generic_ev', params) == rate


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_paused_paid_smart_resume_requires_the_current_grant_but_rate_control_does_not(monkeypatch, backend):
    from test_shared_pause_evac_behavior import setup

    hass, entry, _, physical, params, runtime, lease = setup(backend)
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    orig = hass.states.get
    soc = _Hass(profile_a_soc='14').states.get('sensor.tank_soc')
    hass.states.get = lambda entity: soc if entity == 'sensor.tank_soc' else orig(entity)
    params.update(owner_mode='smart_schedule', _smart_paid_runtime=True)
    lease['owner_mode'] = 'smart_schedule'
    coordinator, _, _ = _adopt_solved_smart_overlap(monkeypatch, hass, entry)
    try:
        resume = actions._shared_positive_write_guard(hass, entry, params, amps=6, starting=True)
        assert resume()
        coordinator._adopted_smart_handover = {}
        assert not resume()
        rate_update = actions._shared_positive_write_guard(hass, entry, params, amps=6)
        assert rate_update()  # The new Start policy is not a running-session tariff check.
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['forecast', 'missing', 'current', 'zero', 'running', 'trial'])
def test_smart_solar_resume_requires_current_smart_allocation(monkeypatch, backend, case):
    from test_shared_pause_evac_behavior import FakeEvac, setup

    hass, entry, _, physical, params, runtime, lease = setup(backend)
    profile = 'shared_ev_profile_a'
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    original_get = hass.states.get
    soc = _Hass(profile_a_soc='14').states.get('sensor.tank_soc')
    hass.states.get = lambda entity: soc if entity == 'sensor.tank_soc' else original_get(entity)
    params.update(owner_mode='smart_schedule_solar_surplus')
    lease['owner_mode'] = params['owner_mode']
    runtime.update(current_amps=6 if case == 'running' else 0, charging_started=case == 'running',
                   smart_solar_optimizer_pause=case != 'running')
    try:
        core, adopted, _ = _adopt_solved_smart_overlap(monkeypatch, hass, entry, solar_only=True)
        if case in ('current', 'zero'):
            core._current_schedule.actions[:] = core._current_schedule.actions[1:]
            core._get_current_action = lambda: core._current_schedule.actions[0]
            core._last_ev_charge_by_vehicle_w[profile] = [2000. if case == 'current' else 0., 0.]
            adopted['sources_by_slot'] = {0: 'solar_surplus'}
        if case in ('missing', 'running', 'trial'):
            core._adopted_smart_handover = {}
        if case == 'trial':
            params = {**params, '_shared_solar_load_trial': True, '_unmodeled_solar_write_ready': lambda: True}
        checks = []
        monkeypatch.setattr(actions, '_trace_ev_check', lambda *args, **kw: checks.append((args[3:], kw)))
        check = actions._shared_positive_write_guard(hass, entry, params, amps=6, starting=case != 'running')
        assert check() is (case in ('current', 'running', 'trial')), checks
        if backend == 'sigenergy' and case == 'forecast':
            controller = FakeEvac()
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
            assert not asyncio.run(actions._set_vehicle_amps(hass, entry, physical, 6, params))
            controller.set_charging_amps.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
        if case == 'current':
            assert not actions._shared_positive_write_guard(hass, entry, params, amps=12, starting=True)()
            # An old Smart Start transaction cannot tie a later resume to the
            # expired projection that created the controller.
            params.update(_optimizer_smart_start=True, _smart_handover_plan_id=-1,
                          _smart_handover_source='solar_surplus')
            runtime['_shared_confirmed_pause'] = (actions.dt_util.now(), lease, runtime.get('session_id'))
            assert check()
            core._adopted_smart_handover = {}
            assert not check()
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('policy', ['surplus', 'economic'])
def test_solar_soc_refresh_uses_only_the_selected_standalone_input(backend, policy):
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import setup
    from power_sync.automations.ev_ownership import get_ev_ownerships

    hass, entry, _, physical, _, _, lease = setup(backend)
    entry.options = {**entry.options, 'solar_opportunistic_policy': policy,
                     'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc',
                     'shared_loadpoint_profile_b_soc_entity': 'sensor.skoda_soc'}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc)
    lease['owner_mode'] = 'solar_surplus'
    classify = _extract_coordinator_method('_standalone_solar_soc_policy')
    core = SimpleNamespace(hass=hass, _entry=entry)
    try:
        assert classify(core, 'sensor.tank_soc') == policy
        assert classify(core, 'sensor.skoda_soc') is None
        lease['owner_mode'] = 'smart_schedule_solar_surplus'
        assert classify(core, 'sensor.tank_soc') is None
        owners = get_ev_ownerships(hass, entry)
        owners.pop(physical)
        site = hass.data['power_sync'][entry.entry_id]
        site['_shared_opportunity_request'] = dict(profile='shared_ev_profile_a', mode='solar_surplus',
                                                  selection_changed=selector.last_changed)
        assert classify(core, 'sensor.tank_soc') == policy
        selector.last_changed += timedelta(seconds=1)
        assert classify(core, 'sensor.tank_soc') is None
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_shared_zero_import_rate_credits_only_paired_draw(monkeypatch, backend):
    from test_shared_pause_evac_behavior import setup

    hass, entry, _, physical, params, runtime, _ = setup(backend)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now)
    params.update(voltage=230, phases=1)
    entry.version = 11
    entry.options = {**entry.options, 'optimization_max_grid_import_w': 0}
    site = dict(grid_power=0.46, solar_power=4., battery_power=0., last_update=now,
                evac_plant_observed_at=now, evac_site_observed_at=now, evac_power_at_site_sample=2.3)
    meter = SimpleNamespace(state='2300', attributes={'unit_of_measurement': 'W'}, last_reported=now)
    if backend == 'generic':
        entry.options['generic_charger_power_entity'] = 'sensor.shared_power'
        original_get = hass.states.get
        hass.states.get = lambda entity: meter if entity == 'sensor.shared_power' else original_get(entity)
    hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = SimpleNamespace(data=site, last_update_success=True)
    try:
        assert asyncio.run(actions._resolve_max_grid_import_kw(hass, entry, params)) == 0.0
        assert actions._shared_zero_import_cap_amps(hass, entry, physical, params) == 8
        meter.last_reported = site['evac_site_observed_at'] = now - timedelta(seconds=20)
        assert actions._shared_zero_import_cap_amps(hass, entry, physical, params) == 0
        entry.version = 10
        assert actions._shared_zero_import_cap_amps(hass, entry, physical, params) is None
    finally:
        actions._dynamic_ev_state.clear()


def test_evac_positive_write_guard_rechecks_opportunity(monkeypatch):
    from test_shared_pause_evac_behavior import setup
    hass, entry, store, physical, params, runtime, _lease = setup('sigenergy')
    params['_opportunity_generation'] = 'adopted-generation'
    valid = [True]
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *args: valid[0])
    guard = actions._shared_positive_write_guard(hass, entry, params)
    assert guard()
    valid[0] = False
    assert not guard()
    actions._dynamic_ev_state.clear()


@pytest.mark.parametrize(('backend', 'import_price', 'economic', 'rollover_winner'), [
    ('sigenergy', 8, False, None), ('sigenergy', 10, False, None), ('sigenergy', 12, False, None),
    ('generic', 12, False, 'priority_solar_drops'), ('sigenergy', 12, False, 'priority_solar_drops'),
    ('sigenergy', 12, True, 'price'), ('sigenergy', 12, True, 'solar'),
    ('sigenergy', 12, True, 'charge_now_conflicting_final_sources'),
    ('generic', 8, False, 'active_compatible'), ('sigenergy', 8, False, 'active_compatible'),
    ('generic', -5.72441, False, 'negative_solar_handover'),
    ('sigenergy', -5.72441, False, 'negative_solar_handover'),
    ('generic', 8, False, 'active_compatible_hold'), ('sigenergy', 8, False, 'active_compatible_hold'),
    ('generic', 8, False, 'active_hold_unverified'), ('sigenergy', 8, False, 'active_hold_unverified'),
    ('generic', 8, False, 'running_solar_topup'), ('sigenergy', 8, False, 'running_solar_topup'),
    ('generic', 8, False, 'running_solar_topup_readback'), ('sigenergy', 8, False, 'running_solar_topup_readback'),
    ('generic', 8, False, 'running_solar_topup_charge_now'), ('sigenergy', 8, False, 'running_solar_topup_charge_now'),
    ('sigenergy', 12, True, 'price_continuation'), ('generic', 12, True, 'price_continuation'),
    pytest.param('generic', 12, True, 'price_continuation_fold', id='adelaide-fold-continuation-generic'),
    pytest.param('sigenergy', 12, True, 'price_continuation_fold', id='adelaide-fold-continuation-evac'),
    ('sigenergy', 12, True, 'both_economic_price'), ('generic', 12, True, 'both_economic_price'),
    ('sigenergy', 8, True, 'both_economic_price_opportunity'),
    ('generic', 8, True, 'both_economic_price_opportunity'),
    ('sigenergy', 8, True, 'price_only_opportunity_rollover'),
    ('generic', 8, True, 'price_solar_discovery_compare'),
    ('sigenergy', 8, True, 'price_solar_discovery_compare'),
    ('generic', 8, True, 'price_solar_discovery_charge_now'),
    ('sigenergy', 8, True, 'price_solar_discovery_charge_now'),
    ('generic', 8, True, 'audit_cold_all_pv_charge_now'),
    ('sigenergy', 8, True, 'audit_cold_all_pv_charge_now'),
    ('generic', 8, True, 'audit_running_all_pv_charge_now'),
    ('sigenergy', 8, True, 'audit_running_all_pv_charge_now'),
    ('generic', 8, True, 'audit_verified_running_all_pv_charge_now'),
    ('sigenergy', 8, True, 'audit_verified_running_all_pv_charge_now'),
    ('sigenergy', 8, True, 'price_only_opportunity_zero_release'),
    ('generic', 8, True, 'price_only_opportunity_zero_release'),
    ('sigenergy', 8, True, 'price_zero_solar_transfer'),
    ('generic', 8, True, 'price_zero_solar_transfer'),
    ('sigenergy', 8, True, 'price_zero_solar_downrate'),
    ('generic', 8, True, 'price_zero_solar_downrate'),
    ('sigenergy', 8, True, 'price_zero_solar_expiry'),
    ('generic', 12, True, 'both_economic_solar'), ('generic', 12, True, 'both_economic_zero'),
    ('generic', 12, True, 'both_economic_roll_solar_only'),
    ('sigenergy', 12, True, 'both_economic_roll_price_only'),
    ('generic', 12, True, 'both_economic_roll_tariff_changes'),
    ('generic', 12, True, 'both_economic_roll_solar_not_sustained'),
    ('generic', 12, True, 'both_economic_roll_solar_continuous'),
    ('generic', 12, True, 'both_economic_roll_solar_sampling_gap'),
])
def test_shared_solar_to_price_uses_adopted_solve_and_confirmed_stop(
    monkeypatch, tmp_path, backend, import_price, economic, rollover_winner,
):
    zero_downrate = rollover_winner == 'price_zero_solar_downrate'
    zero_expiry = rollover_winner == 'price_zero_solar_expiry'
    zero_to_solar = rollover_winner == 'price_zero_solar_transfer' or zero_downrate or zero_expiry
    zero_release = rollover_winner == 'price_only_opportunity_zero_release' or zero_to_solar
    cold_all_pv = rollover_winner == 'audit_cold_all_pv_charge_now'
    verified_all_pv = rollover_winner == 'audit_verified_running_all_pv_charge_now'
    running_all_pv = rollover_winner == 'audit_running_all_pv_charge_now' or verified_all_pv
    discovery_charge_now = rollover_winner == 'price_solar_discovery_charge_now' or cold_all_pv
    discovery_compare = rollover_winner == 'price_solar_discovery_compare' or discovery_charge_now
    conflicting_sources = rollover_winner == 'charge_now_conflicting_final_sources'
    private_topup = (rollover_winner or '').startswith('running_solar_topup')
    private_charge_now = rollover_winner == 'running_solar_topup_charge_now'
    unverified_hold = rollover_winner in ('active_hold_unverified', 'running_solar_topup_readback')
    active_hold = rollover_winner == 'active_compatible_hold' or unverified_hold or private_topup
    negative_handover = rollover_winner == 'negative_solar_handover'
    active_compatible = rollover_winner == 'active_compatible' or active_hold or verified_all_pv or negative_handover
    price_only = rollover_winner == 'price_only_opportunity_rollover' or zero_release or discovery_compare
    is_opportunity = price_only or rollover_winner == 'both_economic_price_opportunity' or negative_handover
    price_mode = 'price_level_opportunity' if is_opportunity else 'price_level_recovery'
    if is_opportunity and not negative_handover:
        rollover_winner = 'both_economic_price'
    import importlib
    import json
    from test_decision_diagnostics_writer import load_writer
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import setup, FakeEvac
    waiting = _extract_coordinator_method('_shared_price_continuation_waiting')
    async def scenario():
        hass, entry, store, physical, params, runtime, _lease = setup(backend)
        observed_states, original_get = {}, hass.states.get
        hass.states.get = lambda key: observed_states.get(key) or original_get(key)
        both_economic = (rollover_winner or '').startswith('both_economic_')
        if backend == 'generic' and rollover_winner == 'both_economic_price':
            generic_confirmation = AsyncMock(wraps=actions._wait_for_generic_physical_start)

            async def readback_after_service(domain, service, *args, **kwargs):
                if (domain, service) == ('switch', 'turn_on'):
                    hass.states.get('switch.shared_ev').state = 'on'
                    observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                        state='6400', attributes={'unit_of_measurement': 'W'},
                        last_reported=datetime.now(timezone.utc),
                    )

            hass.services.async_call.side_effect = readback_after_service
        else:
            generic_confirmation = AsyncMock(return_value=(True, 'controlled readback'))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', generic_confirmation)
        dst_fold = rollover_winner == 'price_continuation_fold'
        if economic:
            entry.options = {**entry.options, 'solar_opportunistic_policy': 'economic'}
        if both_economic:
            entry.options['price_level_timing'] = 'optimize_timing'
        if negative_handover:
            entry.options.update(price_level_timing='optimize_timing', solar_opportunistic_policy='surplus')
        if running_all_pv:
            entry.options.update(price_level_timing='charge_now', solar_opportunistic_policy='surplus')
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': True, 'opportunity_price_cents': 10},
            'vehicle_charging_configs': [{'vehicle_id': 'shared_ev_profile_a', 'charger_type': backend,
                'solar_charging_enabled': True, 'max_amps': 32, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        if both_economic:
            store._data['solar_surplus_config'] = {
                'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 0,
                'stop_delay_minutes': 0, 'max_export_price_cents': 20, 'household_buffer_kw': 0.0,
            }
        runtime.update(charging_started=True, current_amps=6, target_amps=6)
        data = hass.data['power_sync'][entry.entry_id]
        data['amber_prices'] = {'import_cents': import_price}
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        def command_count(command):
            if backend == 'sigenergy':
                return getattr(controller, command + '_charging').await_count
            return sum(call.args[:2] == ('switch', 'turn_on' if command == 'start' else 'turn_off')
                       for call in hass.services.async_call.await_args_list)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=90)
        executor._get_ev_soc = AsyncMock(return_value=50 if is_opportunity else 14)
        executor.apply_preserve_home_battery = AsyncMock()
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=2.0))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 50 if economic else 5)
        monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(2.0, True)))
        now = datetime.now(timezone.utc)
        if dst_fold:
            now = datetime(2026, 4, 5, 2, 55 if backend == 'generic' else 0, tzinfo=ZoneInfo('Australia/Adelaide'))
            hass.states.get('sensor.connected_vehicle').last_changed = now.astimezone(timezone.utc) - timedelta(minutes=1)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        def at_offset(delta):
            return (now.astimezone(timezone.utc) + delta).astimezone(now.tzinfo)
        live = {'battery_soc': 90, 'solar_power': 4000, 'grid_power': -1000,
                'battery_power': 0, 'load_power': 2000}
        session = None
        if active_compatible:
            from test_pending_charging_sessions import _manager
            _, manager = _manager(tmp_path)
            session = await manager.start_session('shared_ev_profile_a', 'solar_surplus',
                logical_vehicle_id='shared_ev_profile_a', loadpoint_id=physical)
            data['session_manager'] = manager
            runtime['session_id'] = _lease['session_id'] = session.id
            runtime['ownership'] = _lease
            params.update(voltage=230, phases=1)
            live.update(solar_power=3380, grid_power=0, load_power=3380,
                        site_observed_at=now, native_zero_export=True)
            if backend == 'generic':
                hass.states.get('switch.shared_ev').state = 'on'
                observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                    state='1380', attributes={'unit_of_measurement': 'W'}, last_reported=now)
                observed_states['number.shared_ev_amps'] = SimpleNamespace(
                    state='6', attributes={'min': 6, 'max': 32}, last_reported=now)
            else:
                setattr(controller, 'read_state', AsyncMock(return_value=SimpleNamespace(raw_state=4,
                    is_connected=True, is_charging=True, power_kw=1.38)))
                setattr(controller, 'read_evac_charging_amps', AsyncMock(return_value=6))
                data['observed_sigenergy_charger_state'] = SimpleNamespace(
                    charger_type='evac', status='c1', is_charging=True, power_kw=1.38)
                data['observed_sigenergy_charger_state_at'] = now
        if running_all_pv:
            live.update(solar_power=4100., load_power=3380., grid_power=-720., native_zero_export=False,
                        site_measured_at=now)
            monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(1.38, True)))
        if negative_handover:
            params.update(min_charge_amps=6, max_charge_amps=32,
                          sigenergy_charger_type='evac' if backend == 'sigenergy' else None)
            live.update(battery_soc=100., solar_power=2880., load_power=2880.,
                        site_load_power=2880., site_measured_at=now)
            monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(1.38, True)))
            monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=10.))
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        refreshes = []
        interval_minutes = 5 if backend == 'generic' else 60
        interval = timedelta(minutes=interval_minutes)
        horizon_hours = 48 if backend == 'generic' else 8
        slots = horizon_hours * 60 // interval_minutes
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=lambda: refreshes.append(now),
            _config=SimpleNamespace(interval_minutes=interval_minutes),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
        if active_hold or conflicting_sources:
            coordinator.battery_system = 'sigenergy'
        if active_hold:
            coordinator._price_ev_preserve_control_available = lambda: True

            async def prepare(request, authorized):
                assert authorized() and command_count('stop') == command_count('start') == 0
                if unverified_hold:
                    return False
                request['ready'] = authorized
                return True

            coordinator.prepare_price_ev_preserve = AsyncMock(side_effect=prepare)
            coordinator.finish_price_ev_preserve = Mock()
            executor.apply_preserve_home_battery = ev_planner.PriceLevelChargingExecutor.apply_preserve_home_battery.__get__(executor)
            transfer = AsyncMock(wraps=actions._try_active_shared_opportunity_handover)
            monkeypatch.setattr(actions, '_try_active_shared_opportunity_handover', transfer)
        data['optimization_coordinator'] = coordinator
        def begin(active):
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            data['_shared_loadpoint_cycle_context'] = {'binding_id': physical,
                'active_profile_id': 'shared_ev_profile_a', 'physical_active': active}
        def audit_enable_sessions():
            from test_pending_charging_sessions import _manager
            ev_charging_session = importlib.import_module(f'{actions.__package__}.ev_charging_session')
            _, manager = _manager(tmp_path)
            data['session_manager'] = manager
            monkeypatch.setattr(ev_charging_session, 'get_session_manager', lambda: manager)

        async def audit_solar_probe(solar_runtime, profile):
            from test_solar_ev_headroom import Site
            sampled = datetime.now(timezone.utc)
            site = Site()
            site.base = sampled
            monkeypatch.setattr(site, 'eligible', AsyncMock(return_value=True))
            async def close_trial(lease):
                # Use the real exact-session pause and verified idle receipt.
                if backend == 'generic':
                    async def stop_readback(domain, service, *_args, **_kwargs):
                        if (domain, service) == ('switch', 'turn_off'):
                            hass.states.get('switch.shared_ev').state = 'off'
                            observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                                state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
                        elif (domain, service) == ('switch', 'turn_on'):
                            hass.states.get('switch.shared_ev').state = 'on'
                            observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                                state='3910', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
                    hass.services.async_call.side_effect = stop_readback
                else:
                    controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
                    monkeypatch.setattr(controller, 'read_state', AsyncMock(return_value=SimpleNamespace(
                        charger_type='evac', raw_state=2, status='B1', is_connected=True, is_charging=False, power_kw=0.)),
                        raising=False)
                await actions._set_vehicle_amps(hass, entry, physical, 0, solar_runtime['params'],
                    headroom_abort_id=headroom.saved['ev_abort_id'])
                await actions.async_reconcile_pending_shared_stops(hass, entry)
                return bool(solar_runtime.get('_shared_confirmed_pause') and not solar_runtime.get('pending_stop'))
            if cold_all_pv:
                monkeypatch.setattr(site, 'abort', close_trial)
                save = site.persist
                async def persist_headroom(record):
                    await save(record)
                    store._data.setdefault('solar_ev_headroom_recovery', {})[entry.entry_id] = dict(record)
                monkeypatch.setattr(site, 'persist', persist_headroom)
            headroom = data['solar_ev_headroom'] = site.make_runtime()
            data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
                'solar_power': .5, 'load_power': .5, 'grid_power': 0., 'battery_power': 0.,
                'battery_level': 90, 'last_update': sampled, 'evac_plant_observed_at': sampled,
                'export_limit_kw': 0.,
            })
            live.update(solar_power=500., load_power=500., grid_power=0., battery_power=0.,
                        native_zero_export=True, is_curtailed=True, site_observed_at=sampled,
                        evac_plant_observed_at=sampled, evac_site_observed_at=sampled,
                        evac_power_at_site_sample=0.)
            observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                state='0', attributes={'unit_of_measurement': 'W'}, last_reported=sampled)
            monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=0.))
            monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0., True)))
            monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=10.))
            monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: datetime.now(timezone.utc))
            assert solar_runtime.get('session_id'), solar_runtime
            assert ownership.get_ev_ownership(hass, entry, physical)[1]['active_profile_id'] == profile
            prior_starts = command_count('start')
            await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical)
            assert headroom.lease and headroom.lease.get('load_only'), (site.calls, solar_runtime)
            assert headroom.lease['candidate'][1] is solar_runtime
            assert command_count('start') == prior_starts + 1
            assert 'release' not in site.calls
            if cold_all_pv:
                # Keep the optimizer's 7.36 kW PV forecast and cheap tariff;
                # the real rate loop measures 0.60 kW of actual EV-side PV.
                trial = headroom.lease
                reported = datetime.now(timezone.utc)
                trial['commanded_at'] = reported - timedelta(seconds=20)
                site.seconds += 20
                draw_w = solar_runtime['current_amps'] * 230.
                live.update(solar_power=1100., load_power=500. + draw_w, site_load_power=500. + draw_w, grid_power=draw_w - 600.,
                            site_observed_at=reported, evac_plant_observed_at=reported,
                            evac_site_observed_at=reported, evac_power_at_site_sample=draw_w)
                data['sigenergy_coordinator'].data.update(solar_power=1.1, load_power=live['load_power']/1000,
                    grid_power=live['grid_power']/1000, evac_plant_observed_at=reported, last_update=reported)
                observed_states['sensor.shared_ev_power'].state = str(draw_w)
                observed_states['sensor.shared_ev_power'].last_reported = reported
                actions._read_sigenergy_charger_power_kw.return_value = draw_w / 1000
                actions._get_observed_ev_power_reading_kw.return_value = draw_w / 1000, True
                checks = Mock(wraps=actions._trace_ev_check)
                monkeypatch.setattr(actions, '_trace_ev_check', checks)
                await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical)
                assert headroom.lease is None, (site.calls, draw_w, [(c.args[3:], c.kwargs) for c in checks.call_args_list])
                assert headroom.saved['load_retry']['last']['shortfall'][1] < 1380.
                assert not solar_runtime.get('_running_solar_paid_shortfall')
                assert not solar_runtime.get('_running_solar_paid_fallback')
                assert solar_runtime.get('_shared_confirmed_pause')
                idle_at = datetime.now(timezone.utc)
                live.update(solar_power=500., load_power=500., site_load_power=500., grid_power=0.,
                    site_observed_at=idle_at, site_measured_at=idle_at, evac_plant_observed_at=idle_at,
                    evac_site_observed_at=idle_at, evac_power_at_site_sample=0.)
                data['sigenergy_coordinator'].data.update(solar_power=.5, load_power=.5, grid_power=0.,
                    evac_plant_observed_at=idle_at, last_update=idle_at)
                data['sigenergy_coordinator'].last_update_success_time = idle_at
                actions._read_sigenergy_charger_power_kw.return_value = 0.
                actions._get_observed_ev_power_reading_kw.return_value = 0., True
        timestamps = [at_offset(interval * i) for i in range(slots)]
        battery = importlib.import_module('power_sync.optimization.battery_optimizer')
        optimizer = battery.BatteryOptimizer(
            # Give handover cases executable grid supply. A separate case
            # retains the native discharge that contradicts the raw EV award.
            capacity_wh=40000, max_charge_w=14700,
            max_discharge_w=10000 if conflicting_sources or active_hold else 0,
            max_grid_import_w=4000 if both_economic else 10000, backup_reserve=.05,
            interval_minutes=interval_minutes, horizon_hours=horizon_hours)
        import_forecast = [import_price / 100] * slots
        coordinator._last_display_import_prices = import_forecast
        current_pv_kw = 3.0
        next_pv_kw = 0.0
        def run_candidate(plans, export_price):
            return optimizer.optimize(import_prices=import_forecast, export_prices=[export_price]*slots,
                solar_forecast=[current_pv_kw, next_pv_kw] + [0.]*(slots - 2),
                load_forecast=[.5] + [0.]*(slots - 1) if both_economic else [.5]*slots, current_soc=1.,
                schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans,
                prevent_simultaneous_grid_flow=export_price > .35)
        def solve(projection, export_price):
            plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, projection, timestamps)
            coordinator._pending_ev_charge_plan = plans
            result = run_candidate(plans, export_price)
            assert result.feasible and not result.degraded
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            coordinator._current_schedule = result.schedule
            return result
        get_current_action = _extract_coordinator_method('_get_current_action')
        coordinator._get_current_action = lambda: get_current_action(coordinator)
        projection = None
        if economic or active_hold:
            projection = [battery.EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(0., 7.36)+(0.,)*(slots - 2),
                energy_needed_kwh=0., optional_capacity_kwh=50.,
                optional_value_per_ac_kwh=.10 if rollover_winner == 'both_economic_zero' else .35,
                allow_grid=(False,)*slots, allow_battery=(False,)*slots)]
            solve(projection, .50)  # Bootstrap forecast; no present authority.
            if private_topup:
                from power_sync.solar_ev_headroom import price_solar_load_sample
                from power_sync.automations.shared_opportunity import update_opportunity_request

                entry.options.update(solar_opportunistic_policy='economic',
                                     price_level_timing='charge_now' if private_charge_now else 'optimize_timing')
                monkeypatch.setattr(ev_planner.dt_util, 'utcnow', lambda: now)
                current_pv_kw = 3.0  # Incumbent had forecast margin above the minimum.
                store._data['solar_surplus_config']['household_buffer_kw'] = 0.
                monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(1.38, True)))
                live.update(solar_power=1880., grid_power=0., load_power=1880., site_load_power=1880.,
                            site_observed_at=now, site_measured_at=now, native_zero_export=True)
                monkeypatch.setattr(actions, '_dynamic_ev_rate_meter', lambda *_: (1.38, now))
                monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=10.))
                solar_params = ev_planner._build_dynamic_charging_params(hass, 'power_sync', entry, entry.options,
                    owner_mode='solar_surplus', vehicle_vin='shared_ev_profile_a', allow_ownership_takeover=True)
                begin(True)
                _, candidate = await ev_planner._shared_live_opportunity_decision(executor, 'shared_ev_profile_a',
                    (True, '', 'price_level_recovery'), import_price)
                assert candidate and candidate['eligible']
                assert solar_params['vehicle_id'] == physical
                facts = await ev_planner._request_solar_takeover(executor, 'shared_ev_profile_a', candidate, import_price,
                                                               prepare_only=True)
                old, _ = update_opportunity_request(data, {**facts, 'solar_session': session.id}, now)
                runtime['params']['_opportunity_generation'] = old['generation']
                old_result = solve(projection, .05)
                assert old_result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] >= 1379.9
                incumbent = coordinator._adopted_shared_opportunity
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert data['_shared_opportunity_request'] is old
                assert data.get('_shared_solar_rollover') is None
                for method in ('_shared_solar_rollover_is_current', '_merge_shared_opportunity',
                               '_prepare_shared_solar_rollover', '_solve_shared_solar_rollover',
                               '_running_solar_topup_live', '_commit_shared_solar_rollover'):
                    setattr(coordinator, method, _extract_coordinator_method(method).__get__(coordinator))
                test_sample = price_solar_load_sample({**live, 'site_load_power': 2110., 'grid_power': 230.},
                                                     (1.61, now), now, reserve_kw=0.)
                assert test_sample is not None
                runtime['_running_solar_paid_fallback' if private_charge_now else '_running_solar_paid_shortfall'] = (
                    old, session.id, test_sample, 1.38)
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert data['_shared_opportunity_request'] is old
                assert coordinator._adopted_shared_opportunity is incumbent
                prepared = coordinator._prepare_shared_solar_rollover(projection, timestamps)
                assert prepared is not None
                async def compare(plans):
                    assert data['_shared_opportunity_request'] is old
                    assert coordinator._adopted_shared_opportunity is incumbent
                    return run_candidate(plans, .05)
                paid, winner = await coordinator._solve_shared_solar_rollover(compare, prepared[1])
                assert winner == 'price'
                assert paid.ev_source_by_vehicle_w['shared_ev_profile_a']['grid'][0] > 0
                assert await coordinator._running_solar_topup_live(prepared, paid) is not unverified_hold
                assert coordinator._adopted_shared_opportunity is incumbent
                assert data['_shared_opportunity_request'] is old
                assert command_count('start') == command_count('stop') == 0
                if unverified_hold:
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    assert runtime['params']['owner_mode'] == 'solar_surplus'
                    assert command_count('start') == command_count('stop') == 0
                    return
                assert coordinator._commit_shared_solar_rollover(prepared, winner, paid)
                _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, paid)
                coordinator._current_schedule = paid.schedule
                assert coordinator._adopted_shared_opportunity['price_site_hold'] is True
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert runtime['params']['owner_mode'] == 'price_level_recovery'
                assert data['session_manager'].active_sessions[physical] is session
                assert command_count('start') == command_count('stop') == 0
                return
        elif rollover_winner == 'priority_solar_drops':
            # Create the prior slot's plan through the same projection,
            # solve and adoption path used for this charging backend.
            # The simulated metering below then contradicts the forecast.
            projection_api = importlib.import_module('power_sync.optimization.price_level_projection')
            build = _extract_coordinator_method('_build_price_level_projection')
            monkeypatch.setitem(build.__globals__, 'build_price_level_projection',
                                projection_api.build_price_level_projection)
            coordinator._price_timestamps = lambda _: timestamps
            snapshot = projection_api.PriceLevelVehicleSnapshot(
                'shared_ev_profile_a', physical, 'Car A', 39, 'home', True, 100, 7360, True, 90,
                options=(('min_power_w', 1380),),
            )
            monkeypatch.setattr(executor, 'collect_projection_snapshots', AsyncMock(return_value=[snapshot]))
            import_forecast[2:] = [.60] * (slots - 2)
            next_pv_kw = 4.0
            forecast = await build(coordinator, slots)
            coordinator._canonical_ev_loadpoint_ids = lambda ids: {key: physical for key in ids}
            candidates = (*forecast.joint_price_plans, *forecast.joint_solar_plans)
            forecast_plans = _extract_coordinator_method('_admit_joint_price_plans')(
                coordinator, None, candidates)
            assert len(forecast_plans) == 1
            previous = solve(forecast_plans, .05)
            previous_sources = previous.ev_source_by_vehicle_w['shared_ev_profile_a']
            assert previous_sources['grid'][1] == pytest.approx(0)
            assert previous_sources['solar'][1] > 1380
            assert previous_sources['solar'][0] == 0
            assert coordinator._adopted_shared_opportunity is None
            # Keep the published result, but roll the timebase for the next
            # solve. Only a live decision may create a new current request.
            now = timestamps[1]
            timestamps[:] = [now + interval * i for i in range(slots)]
            next_pv_kw = 0.0
        begin(True)
        if (rollover_winner or '').startswith('both_economic_roll_'):
            # Roll the advisory plan, then supply fresh policy and telemetry at
            # the same price. Neither contender depends on the other's inputs.
            if rollover_winner.endswith(('solar_continuous', 'solar_sampling_gap')):
                elapsed = 0
                monkeypatch.setattr(ev_planner, 'time', SimpleNamespace(monotonic=lambda: elapsed))
                store._data.update(solar_surplus_config={
                    'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 3,
                    'stop_delay_minutes': 0, 'household_buffer_kw': 0.0,
                })
                runtime.update(current_amps=0, charging_started=False)
                executor._get_ev_soc.return_value = 50
                boundary = timestamps[1]
                samples = (0, 60, 120) if rollover_winner.endswith('solar_continuous') else (0,)
                for elapsed in samples:
                    now = boundary - timedelta(seconds=180 - elapsed)
                    begin(False)
                    await executor.evaluate_all_vehicles(import_price)
                    assert not data.get('_shared_opportunity_request')
                elapsed = 180
                now = boundary
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                request = data.get('_shared_opportunity_request')
                if rollover_winner.endswith('solar_continuous'):
                    assert request and request['mode'] == 'solar_surplus' and request['decided_at'] == now
                else:
                    assert not request  # No phantom sustained minutes across missing samples.
                assert command_count('start') == command_count('stop') == 0
                return
            now = timestamps[1]
            timestamps[:] = [now + interval * i for i in range(slots)]
            begin(True)
            if rollover_winner == 'both_economic_roll_tariff_changes':
                async def read_after_tariff_change(*args):
                    data['amber_prices']['import_cents'] = 31
                    return live
                actions._get_tesla_live_status.side_effect = read_after_tariff_change
                expected_mode = None
            elif rollover_winner == 'both_economic_roll_solar_not_sustained':
                executor._get_ev_soc.return_value = 50
                store._data.update(solar_surplus_config={
                    'enabled': True, 'min_battery_soc': 50, 'sustained_surplus_minutes': 3,
                })
                runtime.update(current_amps=0, charging_started=False)
                expected_mode = None
            elif rollover_winner == 'both_economic_roll_solar_only':
                executor._get_ev_soc.return_value = 50  # 12c no longer qualifies for Price.
                expected_mode = 'solar_surplus'
            else:
                actions._get_tesla_live_status.return_value = None
                expected_mode = 'price_level_recovery'
            await executor.evaluate_all_vehicles(import_price)
            assert command_count('stop') == command_count('start') == 0
            request = data.get('_shared_opportunity_request')
            if expected_mode is None:
                assert not request
                return
            assert request and request['mode'] == expected_mode
            assert request['decided_at'] == now and not request.get('economic_solar')
            result = solve(projection, .05)
            assert result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] >= 1380
            adopted = coordinator._adopted_shared_opportunity
            assert isinstance(adopted, dict) and adopted['request'] is request
            assert adopted['winning_mode'] == expected_mode
            if expected_mode == 'solar_surplus':
                assert result.ev_source_by_vehicle_w['shared_ev_profile_a']['grid'][0] == 0
            else:
                assert result.ev_source_by_vehicle_w['shared_ev_profile_a']['grid'][0] > 0
            return
        await executor.evaluate_all_vehicles(import_price)
        if negative_handover:
            # Price publishes, then the incumbent Solar rate tick runs
            # before the optimizer can commit.
            requested = data['_shared_opportunity_request']
            assert requested['mode'] == price_mode and requested['allow_grid']
            def rate_writes():
                return (controller.set_charging_amps.await_count if backend == 'sigenergy' else
                        sum(call.args[:2] == ('number', 'set_value') for call in hass.services.async_call.await_args_list))
            for _ in range(2):
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert data['_shared_opportunity_request'] is requested, 'Solar replaced eligible Price before adoption'
                assert runtime['params']['owner_mode'] == 'solar_surplus' and runtime['current_amps'] == 6
                assert command_count('start') == command_count('stop') == 0
                assert rate_writes() == 0
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert data['_shared_opportunity_request'] is requested
            # Losing tariff coverage must let Solar bid again. Reacquiring the
            # same price after that loss must go through a new Price decision.
            data['amber_prices']['import_cents'] = None
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert data['_shared_opportunity_request']['mode'] == 'solar_surplus'
            data['amber_prices']['import_cents'] = import_price
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            successor = data['_shared_opportunity_request']
            assert successor['mode'] == price_mode and successor is not requested
            requested = successor
            result = solve(None, 0.)
            assert coordinator._adopted_shared_opportunity['request'] is requested
            assert result.ev_source_by_vehicle_w['shared_ev_profile_a']['grid'][0] > 1380
            writer = load_writer().AsyncDecisionWriter(tmp_path)
            writer.start()
            data['decision_diagnostics'] = writer
            missing_site = AsyncMock(return_value=None)
            monkeypatch.setattr(actions, '_get_tesla_live_status', missing_site)
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            missing_site.assert_awaited()
            assert command_count('stop') == command_count('start') == rate_writes() == 0
            assert runtime['params']['owner_mode'] == 'solar_surplus' and not runtime.get('pending_stop')
            monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert runtime['params']['owner_mode'] == price_mode
            assert data['session_manager'].active_sessions[physical] is session
            assert command_count('start') == command_count('stop') == 0
            assert rate_writes() == 0
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert runtime['current_amps'] > 6, runtime.get('reason')
            assert rate_writes() == 1
            assert data['session_manager'].active_sessions[physical] is session
            assert command_count('start') == command_count('stop') == 0
            await writer.close()
            rows = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
            handoffs = [row for row in rows if row.get('check') == 'solar_price_handover']
            assert [row['reason'] for row in handoffs] == ['awaiting_readback', 'transferred']
            assert handoffs[-1]['incoming_voltage'] == handoffs[-1]['outgoing_voltage'] == 230
            return
        if both_economic:
            paired = data['_shared_opportunity_request']
            assert paired['mode'] == price_mode and paired['economic_solar']
            assert command_count('stop') == command_count('start') == 0
            expected = {'both_economic_price': 'price', 'both_economic_solar': 'solar',
                        'both_economic_zero': None}[rollover_winner]
            if expected == 'solar':
                # Both can use the same PV but neither can use grid or battery.
                optimizer.max_grid_import_w = 0.
                optimizer.max_grid_import_kw = 0.
                optimizer.max_discharge_kw = 0.
            writer = load_writer().AsyncDecisionWriter(tmp_path)
            writer.start()
            data['decision_diagnostics'] = writer
            coordinator._decision_diagnostic_trace_id = 'b' * 32
            try:
                # Keep the real feasible HiGHS point, but simulate an expired
                # protected Price solve without relying on machine timing.
                high_solver = battery._solve_lp_highs
                timed_out_status = int(battery.highspy.HighsModelStatus.kTimeLimit)
                optimal_status = int(battery.highspy.HighsModelStatus.kOptimal)
                limited_solves = []

                def limited_price(*args, **kwargs):
                    solution = high_solver(*args, **kwargs)
                    if kwargs.get('solve_role') == 'price_battery_priority':
                        assert solution.success and solution.status == optimal_status
                        solution.status = timed_out_status
                        limited_solves.append(solution)
                    return solution

                export_price = .01 if expected == 'solar' else .50
                with monkeypatch.context() as limited:
                    limited.setattr(battery, '_solve_lp_highs', limited_price)
                    unfinished = solve(projection, export_price)
                assert limited_solves
                # The battery reference, not the unproved paid candidate, is published.
                assert unfinished.lp_stats['status'] == optimal_status
                unfinished_w = unfinished.ev_charge_by_vehicle_w['shared_ev_profile_a'][0]
                assert unfinished_w == 0
                assert not unfinished.lp_stats['ev_current_economic_mode']
                assert not unfinished.lp_stats['ev_joint_economic_zero_vehicles']
                assert coordinator._adopted_shared_opportunity is None
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert command_count('stop') == command_count('start') == 0
                assert data['_shared_opportunity_request'] is paired
                result = solve(projection, export_price)
                if expected is None:
                    from dataclasses import replace

                    # A zero without a proven economic decision must not be
                    # logged as the same result as a verified economic zero.
                    unverified = replace(result, lp_stats={})
                    adopt_result = _extract_coordinator_method('_adopt_solved_ev_series')
                    adopt_result(coordinator, unverified)
                    assert getattr(coordinator, '_adopted_shared_opportunity', None) is None
                    no_ev_series = replace(result, feasible=False, degraded=True, lp_stats={},
                                           ev_charge_by_vehicle_w={}, ev_source_by_vehicle_w={})
                    adopt_result(coordinator, no_ev_series)
                    assert coordinator._adopted_shared_opportunity is None
                    assert coordinator._last_ev_charge_by_vehicle_w is None
                    adopt_result(coordinator, result)
            finally:
                await writer.close()
                data.pop('decision_diagnostics')
            events = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl')
                      for line in path.read_text().splitlines()]
            adoption_events = [item for item in events if item['event'] == 'shared_opportunity_adoption']
            assert adoption_events[0]['economic_outcome'] == 'unverified'
            assert adoption_events[0]['success'] is False
            assert adoption_events[0]['reason'] == 'optimizer_unavailable'
            assert adoption_events[0]['planned_ev_kw'] == pytest.approx(
                unfinished.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] / 1000,
            )
            assert 'planned_ev_grid_kw' not in adoption_events[0]
            event = adoption_events[1]
            assert event['trace_id'] == 'b' * 32
            assert event['opportunity_generation'] == paired['generation']
            assert event['economic_outcome'] == (expected or 'verified_zero')
            sources = result.ev_source_by_vehicle_w['shared_ev_profile_a']
            for source in ('grid', 'solar', 'battery'):
                assert event[f'planned_ev_{source}_kw'] == pytest.approx(sources[source][0] / 1000)
            assert event['success'] is (expected is not None)
            if expected is None:
                unverified_events = [item for item in events if item.get('economic_outcome') == 'unverified']
                assert len(unverified_events) == 3
                for unverified_event in unverified_events:
                    assert unverified_event['success'] is False
                    assert unverified_event['reason'] == 'optimizer_unavailable'
                    assert 'planned_ev_grid_kw' not in unverified_event
                assert unverified_events[-1].get('planned_ev_kw') is None
            assert result.lp_stats['ev_current_economic_mode'] == {'shared_ev_profile_a': expected}
            adopted = coordinator._adopted_shared_opportunity
            # Losing or unverified outcomes must not begin a handover.
            coordinator._adopted_shared_opportunity = None
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert command_count('stop') == command_count('start') == 0
            assert data['_shared_opportunity_request'] is paired
            coordinator._adopted_shared_opportunity = adopted
            if expected != 'price':
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert command_count('stop') == command_count('start') == 0
                return
        elif economic and not running_all_pv:
            solar_request = data['_shared_opportunity_request']
            assert solar_request['mode'] == 'solar_surplus'
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert data['_shared_opportunity_request'] is solar_request
            assert not runtime.get('pending_stop')
            solar_result = solve(projection, .50)
            assert solar_result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == 0
            adopted = coordinator._adopted_shared_opportunity
            assert isinstance(adopted, dict)
            assert adopted['economic_zero'] is True
            for unavailable in (None, {**adopted, 'economic_zero': False},
                                {**adopted, 'schedule_updated': now - timedelta(seconds=1)}):
                coordinator._adopted_shared_opportunity = unavailable
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert data['_shared_opportunity_request'] is solar_request
                assert not runtime.get('pending_stop')
            coordinator._adopted_shared_opportunity = adopted
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            if dst_fold:
                assert timestamps[1].fold == 1
                assert data['_shared_opportunity_request']['solar_deferred_until'].timestamp() == timestamps[1].timestamp()
        elif import_price > 10:
            # The EV is still below recovery SoC, but a recovery-only tariff
            # must not displace an already usable, partial Solar session.
            assert runtime['params']['owner_mode'] == 'solar_surplus'
            request = data.get('_shared_opportunity_request')
            assert request is None or request['mode'] == 'solar_surplus'
            assert not runtime.get('pending_stop')
            assert command_count('stop') == 0
            if rollover_winner != 'priority_solar_drops':
                return
            # Recheck the same tariff after actual PV disappears. The ordinary
            # price is still too high at/above recovery SoC, so loss of Solar
            # alone cannot grant Price authority.
            live.update(solar_power=0, grid_power=4000, load_power=4000)
            current_pv_kw = 0.0
            executor._get_ev_soc.return_value = 40
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            request = data.get('_shared_opportunity_request')
            assert request is None or request['mode'] == 'solar_surplus'
            assert command_count('stop') == command_count('start') == 0
            # The same physical conditions now independently qualify for
            # recovery when the reported EV SoC is below the threshold.
            executor._get_ev_soc.return_value = 39
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
        assert data['_shared_opportunity_request']['mode'] == price_mode
        assert not runtime.get('pending_stop')
        trace_writer = None
        trace_id = 'd' * 32
        if both_economic:
            trace_writer = load_writer().AsyncDecisionWriter(tmp_path)
            trace_writer.start()
            data['decision_diagnostics'] = trace_writer
            coordinator._decision_diagnostic_trace_id = trace_id
            coordinator._last_diagnostic_plan_trace_id = trace_id
        if running_all_pv:
            current_pv_kw = 7.86
        if projection is None:
            # A real paid handover uses the selected EV's joint Price envelope.
            # The synthetic no-SoC fallback can schedule watts, but supplies no
            # source receipt and must not displace a running Solar controller.
            projection = [battery.EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(0.,)*slots,
                energy_needed_kwh=0., optional_capacity_kwh=50., optional_value_per_ac_kwh=.35,
                opportunistic_slots=(True,)*slots, allow_grid=(False,)*slots, allow_battery=(False,)*slots)]
        result = solve(projection, .50 if economic and not running_all_pv else .05)
        sources = result.ev_source_by_vehicle_w['shared_ev_profile_a']
        if running_all_pv:
            assert sources['solar'][0] == pytest.approx(7360.) and sources['grid'][0] == 0.
            assert coordinator._adopted_shared_opportunity['price_source_budget_kw'][0] == 0.
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert command_count('stop') == command_count('start') == 0
            assert runtime['params']['owner_mode'] == 'solar_surplus'
            if verified_all_pv:
                await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical)
                assert command_count('stop') == command_count('start') == 0
                assert runtime['params']['owner_mode'] == 'solar_surplus'
            return
        if not economic:
            solar_w = 0 if rollover_winner == 'priority_solar_drops' else 2500
            assert sources['solar'][0] == pytest.approx(solar_w)
            assert sources['grid'][0] == pytest.approx(7360 - solar_w)
            receipt = coordinator._adopted_shared_opportunity
            assert receipt and receipt['request'] is data['_shared_opportunity_request']
            assert receipt['price_source_budget_kw'][0] == pytest.approx((7360 - solar_w) / 1000.)
        assert result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == pytest.approx(6500 if both_economic else 7360)
        if active_hold:
            receipt = coordinator._adopted_shared_opportunity
            assert receipt.get('price_site_hold') is True, (receipt, coordinator._pending_ev_charge_plan[0].price_battery_priority_now)
        if conflicting_sources:
            from dataclasses import replace

            assert sources['grid'][0] == pytest.approx(4860.)
            assert result.grid_import_w[0] == pytest.approx(4860.)
            action = result.schedule.actions[0]
            assert action.action == 'no_discharge' and action.battery_discharge_w == 0.
            assert coordinator._adopted_shared_opportunity is not None
            # Resurrect the previously reproduced renderer mismatch without
            # changing the solver's published EV source split.
            previous_action = replace(action, action='self_consumption', power_w=4860., battery_discharge_w=4860.)
            unsafe_schedule = replace(result.schedule, actions=[previous_action, *result.schedule.actions[1:]])
            unsafe = replace(result, schedule=unsafe_schedule, grid_import_w=[0., *result.grid_import_w[1:]])
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, unsafe)
            coordinator._current_schedule = unsafe_schedule
            assert coordinator._adopted_shared_opportunity is None
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert command_count('stop') == command_count('start') == 0
            return
        begin(True)
        await executor.evaluate_all_vehicles(import_price)
        if active_compatible:
            assert command_count('stop') == command_count('start') == 0
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert data['session_manager'].active_sessions[physical] is session
            if active_hold:
                assert transfer.await_count == 1, coordinator.finish_price_ev_preserve.call_args
                assert transfer.await_args.args[-1].get('_price_paid_hold') is True
                coordinator.prepare_price_ev_preserve.assert_awaited_once()
            if unverified_hold:
                assert runtime['params']['owner_mode'] == 'solar_surplus'
                assert not (data.get('scheduled_ev_preserve_state') or {}).get('active')
                return
            assert runtime['params']['owner_mode'] == 'price_level_recovery'
            assert runtime['current_amps'] == 6
            assert executor._vehicle_states['shared_ev_profile_a'].is_charging
            if active_hold:
                assert data['scheduled_ev_preserve_state']['paid_topup'] is True
                verify = AsyncMock(return_value=False)
                coordinator.verify_paid_price_hold = verify
                rate = AsyncMock(wraps=actions._set_vehicle_amps)
                monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                verify.assert_awaited_once()
                rate.assert_not_awaited()
                assert command_count('stop') == command_count('start') == 0
            return
        assert runtime.get('pending_stop')
        assert command_count('stop') == 1
        assert command_count('start') == 0
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert runtime.get('pending_stop')
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        if backend == 'generic':
            hass.states.get('switch.shared_ev').state = 'off'
            observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        refreshes.clear()
        if price_only:
            # The incumbent Solar owner has stopped. Price can now qualify
            # independently, without a joint economic Solar alternative.
            entry.options['solar_opportunistic_policy'] = 'surplus'
            if discovery_charge_now:
                entry.options['price_level_timing'] = 'charge_now'
            live.update(solar_power=0, grid_power=500, load_power=500)
            current_pv_kw = 0.
            begin(False)
            await executor.evaluate_all_vehicles(import_price)
            assert data['_shared_opportunity_request'].get('economic_solar') is None
            if cold_all_pv:
                current_pv_kw = 7.86
                result = solve(projection, .05)
                profile = 'shared_ev_profile_a'
                assert result.ev_charge_by_vehicle_w[profile][0] == pytest.approx(7360.)
                assert result.ev_source_by_vehicle_w[profile]['grid'][0] == 0.
                assert result.ev_source_by_vehicle_w[profile]['solar'][0] == pytest.approx(7360.)
                assert coordinator._adopted_shared_opportunity['price_source_budget_kw'][0] == 0.
                monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0., True)))
                live.update(native_zero_export=True, solar_power=500., grid_power=0., load_power=500.,
                            site_load_power=500., site_measured_at=datetime.now(timezone.utc))
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                assert command_count('start') == 0  # No grid budget under a forecast-only all-PV award.
                audit_enable_sessions()
                solar_configs = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, store._data)
                solar_configs = await ev_planner.get_solar_surplus_start_configs(
                    hass, entry, solar_configs, set(), allow_parallel=False)
                assert [item['vehicle_id'] for item in solar_configs] == [profile]
                solar_params = ev_planner._build_dynamic_charging_params(hass, 'power_sync', entry, entry.options,
                    owner_mode='solar_surplus', vehicle_vin=profile, dynamic_mode='solar_surplus')
                assert await actions._action_start_ev_charging_dynamic(hass, entry, solar_params)
                solar_runtime = actions._dynamic_ev_state[entry.entry_id][physical]
                assert solar_runtime['params']['owner_mode'] == 'solar_surplus'
                await audit_solar_probe(solar_runtime, profile)
                original_request = data['_shared_opportunity_request']
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                measured_request = data['_shared_opportunity_request']
                assert measured_request is not original_request, 'no measured shortfall reached Charge Now'
                assert measured_request['mode'] == price_mode and measured_request.get('idle_solar_shortfall')
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                assert data['_shared_opportunity_request'] is measured_request  # No replan storm.
                assert command_count('start') == 1  # No paid Start before a matching solve.
                assert _extract_coordinator_method('_charge_now_measured_pv_kw')(
                    coordinator, measured_request, timestamps) == pytest.approx(1.1)
                current_pv_kw = _extract_coordinator_method('_charge_now_measured_pv_kw')(
                    coordinator, measured_request, timestamps)
                repeated = solve(projection, .05)
                assert repeated.ev_source_by_vehicle_w[profile]['grid'][0] == pytest.approx(4000.)
                assert repeated.ev_source_by_vehicle_w[profile]['solar'][0] == pytest.approx(600.)
                assert repeated.ev_source_by_vehicle_w[profile]['battery'][0] == 0.
                assert coordinator._adopted_shared_opportunity['price_source_budget_kw'][0] == 4.
                sample = await actions._get_initial_smart_schedule_live_status(hass, entry)
                proof = actions._idle_charge_now_solar_proof(hass, entry, physical, measured_request, timestamps[0])
                assert proof and actions._idle_charge_now_site_matches(sample or {}, proof[1]), (sample, proof)
                assert not actions._idle_charge_now_site_matches({**sample, 'native_zero_export': False}, proof[1])
                assert not actions._idle_charge_now_solar_proof(hass, entry, physical, measured_request, timestamps[1])
                begin(False)
                await asyncio.wait_for(executor.evaluate_all_vehicles(import_price), timeout=10)
                assert command_count('start') == 2, [c.args[3:] for c in actions._trace_ev_check.call_args_list[-10:]]
                assert command_count('stop') == 2  # No redundant Stop after the measured idle.
                assert actions._dynamic_ev_state[entry.entry_id][physical]['current_amps'] <= 17
                assert trace_writer is not None
                await trace_writer.close()
                return
            solve(projection, .50)
            # A feasible forecast cannot start the EV if the live household
            # already needs all the import capacity.
            live.update(grid_power=12000, load_power=12000)
            begin(False)
            await executor.evaluate_all_vehicles(import_price)
            assert command_count('start') == 0
            live.update(grid_power=500, load_power=500)
        else:
            # The outgoing EV is physically idle now. Do not include its
            # previous draw in the measured starting budget.
            idle_pv_w = current_pv_kw * 1000
            live.update(solar_power=idle_pv_w, grid_power=500 - idle_pv_w, load_power=500)
        if discovery_compare:
            live.update(native_zero_export=True, site_measured_at=datetime.now(timezone.utc), site_load_power=500.)
        begin(False)
        await executor.evaluate_all_vehicles(import_price)
        price_runtime = actions._dynamic_ev_state[entry.entry_id][physical]
        assert price_runtime['params']['owner_mode'] == price_mode
        assert command_count('start') == 1
        if backend == 'sigenergy':
            # A Modbus acknowledgement does not make this a running session
            # for the subsequent rate/rollover assertions.
            from power_sync.automations.external_session_reconciler import reconcile_selected_shared_loadpoint_cycle
            await reconcile_selected_shared_loadpoint_cycle(hass, entry, read_evac_state=AsyncMock(
                return_value=SimpleNamespace(charger_type='evac', raw_state=4, is_connected=True,
                                             is_charging=True, power_kw=6.4)))
            assert price_runtime['charging_started']
        if price_only:
            assert '_opportunity_generation' in price_runtime['params']
            if not discovery_charge_now:
                assert price_runtime.get('_optimized_recovery_hold')
                grant = coordinator._adopted_shared_opportunity
                assert price_runtime['current_amps'] * .23 <= grant['first_slot_kw'] + 1e-6
        if discovery_compare:
            from power_sync.solar_ev_headroom import price_solar_load_sample
            from dataclasses import replace
            from test_pending_charging_sessions import _manager

            _, manager = _manager(tmp_path)
            active = await manager.start_session('shared_ev_profile_a', price_mode,
                logical_vehicle_id='shared_ev_profile_a', loadpoint_id=physical)
            data['session_manager'] = manager
            price_runtime['session_id'] = active.id
            ownership.get_ev_ownership(hass, entry, physical)[1]['session_id'] = active.id

            measured_at = datetime.now(timezone.utc)
            now = measured_at
            monkeypatch.setattr(ev_planner.dt_util, 'utcnow', lambda: measured_at)
            pack = coordinator._adopted_shared_opportunity
            old = data['_shared_opportunity_request']
            assert pack['request'] is old
            ev_kw = price_runtime['current_amps'] * .23
            reserve = pack['price_source_budget_kw'][1]
            live.update(native_zero_export=True, site_measured_at=measured_at, battery_power=-reserve * 1000,
                        solar_power=(.5 + ev_kw + reserve) * 1000, grid_power=0.,
                        load_power=(.5 + ev_kw) * 1000, site_load_power=(.5 + ev_kw) * 1000)
            monkeypatch.setattr(actions, '_dynamic_ev_rate_meter', lambda *_: (ev_kw, measured_at))
            monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(ev_kw, True)))
            measured = price_solar_load_sample(live, (ev_kw, measured_at), measured_at, reserve_kw=reserve)
            scope = (price_runtime['session_id'], old['selection_changed'], timestamps[0], import_price)
            startup = price_runtime['_price_solar_start_sample']
            assert startup['sample'][2] == 0.
            startup['sent_at'] = measured_at - timedelta(seconds=17)
            baseline = list(startup['sample'])
            baseline[:2] = [measured_at - timedelta(seconds=18)] * 2
            startup['sample'] = tuple(baseline)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert price_runtime['_price_solar_discovery_result'] == (scope, measured, ev_kw)
            for method in ('_shared_solar_rollover_is_current', '_merge_shared_opportunity',
                           '_prepare_shared_solar_rollover', '_solve_shared_solar_rollover',
                           '_price_solar_comparison_live', '_commit_shared_solar_rollover'):
                setattr(coordinator, method, _extract_coordinator_method(method).__get__(coordinator))
            refreshes.clear()
            solar_profile = ev_planner._build_dynamic_charging_params(hass, 'power_sync', entry, entry.options,
                owner_mode='solar_surplus', vehicle_vin='shared_ev_profile_a', allow_ownership_takeover=True)
            candidate = dict(params=solar_profile,
                eligible=True, max_kw=7.36, min_kw=1.38, floor_soc=.5, parallel=False,
                selection_changed=old['selection_changed'])
            assert await ev_planner._compare_discovered_price_solar(executor, data, 'shared_ev_profile_a',
                (True, '', price_mode), import_price, candidate) is old
            assert await ev_planner._compare_discovered_price_solar(executor, data, 'shared_ev_profile_a',
                (True, '', price_mode), import_price, candidate) is old
            assert data['_shared_opportunity_request'] is old and len(refreshes) == 1
            current_pv_kw = measured[3]
            if discovery_charge_now:
                prepared = coordinator._prepare_shared_solar_rollover(projection, timestamps)
                assert prepared is not None
                async def compare_charge_now(plans):
                    return run_candidate(plans, .05)
                result, chosen = await coordinator._solve_shared_solar_rollover(compare_charge_now, prepared[1])
                assert chosen == 'price'
                assert await coordinator._price_solar_comparison_live(prepared[0], result)
                sources = result.ev_source_by_vehicle_w['shared_ev_profile_a']
                assert sources['solar'][0] >= ev_kw * 1000 - 1.
                assert result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] > ev_kw * 1000
                assert sources['grid'][0] == pytest.approx(7360. - sources['solar'][0])
                assert sources['grid'][0] > 0. and sources['battery'][0] == 0.
                assert command_count('start') == command_count('stop') == 1
                await trace_writer.close()
                return
            for value, expected_winner in ((.06, 'solar'), (.35, 'price')):
                inputs = [replace(projection[0], optional_value_per_ac_kwh=value)]
                prepared = coordinator._prepare_shared_solar_rollover(inputs, timestamps)
                assert prepared is not None
                async def compare(plans):
                    return run_candidate(plans, .05)
                result, chosen = await coordinator._solve_shared_solar_rollover(compare, prepared[1])
                assert chosen == 'price'
                assert result.lp_stats['ev_current_economic_mode']['shared_ev_profile_a'] == expected_winner
                assert await coordinator._price_solar_comparison_live(prepared[0], result)
                live.update(solar_power=(.5 + reserve) * 1000, grid_power=ev_kw * 1000)
                assert not await coordinator._price_solar_comparison_live(prepared[0], result)
                live.update(solar_power=measured[3] * 1000, grid_power=0.)
                if expected_winner == 'solar':
                    solar_result = result, prepared, chosen
            result, prepared, chosen = solar_result
            assert coordinator._commit_shared_solar_rollover(prepared, chosen, result)
            coordinator._current_schedule = result.schedule
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            assert coordinator._adopted_shared_opportunity['winning_mode'] == 'solar_surplus'
            if backend == 'generic':
                observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                    state=str(ev_kw * 1000), attributes={'unit_of_measurement': 'W'}, last_reported=measured_at)
                observed_states[solar_profile['charger_amps_entity']] = SimpleNamespace(
                    state=str(price_runtime['current_amps']), last_reported=measured_at,
                    attributes={'min': 6, 'max': 32, 'step': 1})
            else:
                controller.read_state = AsyncMock(return_value=SimpleNamespace(
                    raw_state=4, is_connected=True, is_charging=True, power_kw=ev_kw))
                controller.read_evac_charging_amps = AsyncMock(return_value=price_runtime['current_amps'])

            transfer = AsyncMock(wraps=actions._try_active_shared_opportunity_handover)
            monkeypatch.setattr(actions, '_try_active_shared_opportunity_handover', transfer)
            begin(True)
            monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5.)
            solar_params = {**candidate['params'], 'dynamic_mode': 'solar_surplus', 'allow_ownership_takeover': True,
                            '_opportunity_generation': data['_shared_opportunity_request']['generation']}
            assert await actions._shared_opportunity_revalidate(hass, entry, physical, solar_params), (
                await actions._evaluate_shared_solar_candidate(hass, entry, solar_params),
                actions._optimizer_planned_battery_charge_kw(hass, entry),
            )
            assert await ev_planner._compare_discovered_price_solar(executor, data, 'shared_ev_profile_a',
                (True, '', price_mode), import_price, candidate) is False
            assert transfer.await_count == 1
            assert price_runtime['params']['owner_mode'] == 'solar_surplus'
            assert command_count('start') == command_count('stop') == 1
            await trace_writer.close()
            return
        if price_only:
            from dataclasses import replace

            # A valid solver receipt cannot grant watts missing from the final
            # inverter schedule, even if the raw per-vehicle source totals agree.
            final = coordinator._current_schedule
            forged_schedule = replace(final, actions=[replace(final.actions[0], ev_charge_w=0.), *final.actions[1:]])
            published = run_candidate(coordinator._pending_ev_charge_plan, .50)
            published = replace(published, schedule=forged_schedule)
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, published)
            rejected = coordinator._adopted_shared_opportunity
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, replace(published, schedule=final))
            assert coordinator._adopted_shared_opportunity is not None
            assert rejected is None
            if zero_release:
                # Keep the live eligibility and label while a real replacement
                # solve decides there is no viable current Price purchase.
                current_pv_kw = .5
                assert projection is not None
                result = solve([replace(projection[0], optional_value_per_ac_kwh=.01)], .50)
                assert result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == 0.
                grant = coordinator._adopted_shared_opportunity
                assert grant and grant['first_slot_kw'] == 0.
                if zero_to_solar:
                    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5.)
                    audit_enable_sessions()
                    manager = data['session_manager']
                    managed = await manager.start_session('shared_ev_profile_a', price_mode,
                        logical_vehicle_id='shared_ev_profile_a', loadpoint_id=physical)
                    lease = ownership.get_ev_ownership(hass, entry, physical)[1]
                    price_runtime['session_id'] = lease['session_id'] = managed.id
                    actual = price_runtime['current_amps'] * 230.
                    at = datetime.now(timezone.utc)
                    live.update(solar_power=actual + 500., grid_power=0., battery_power=0.,
                                load_power=actual + 500., site_load_power=actual + 500., site_measured_at=at,
                                evac_plant_observed_at=at, evac_site_observed_at=at, evac_power_at_site_sample=actual)
                    monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(actual / 1000., True)))
                    observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                        state=str(actual), attributes={'unit_of_measurement': 'W'}, last_reported=at)
                    observed_states['number.shared_ev_amps'] = SimpleNamespace(
                        state=str(price_runtime['current_amps']), attributes={'min': 6, 'max': 32}, last_reported=at)
                    controller.read_state = AsyncMock(return_value=SimpleNamespace(
                        raw_state=4, is_connected=True, is_charging=True, power_kw=actual / 1000.))
                    controller.read_evac_charging_amps = AsyncMock(return_value=price_runtime['current_amps'])
                    before = command_count('start'), command_count('stop')
                    begin(True)
                    assert ev_planner._shared_price_declined_current_purchase(executor, 'shared_ev_profile_a', price_mode)
                    _, candidate = await ev_planner._shared_live_opportunity_decision(
                        executor, 'shared_ev_profile_a', (False, '', price_mode), import_price)
                    assert candidate and candidate['eligible'], candidate
                    await executor.evaluate_all_vehicles(import_price)
                    assert (command_count('start'), command_count('stop')) == before
                    assert not price_runtime.get('pending_stop')
                    assert data['_shared_opportunity_request']['mode'] == 'solar_surplus'
                    hold = price_runtime['_price_yield_solar_hold']
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    assert (command_count('start'), command_count('stop')) == before
                    if zero_expiry:
                        hold['deadline'] = actions.time.monotonic() - 1
                        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                        assert command_count('stop') == before[1] + 1
                        assert command_count('start') == before[0]
                        assert trace_writer is not None
                        await trace_writer.close()
                        return
                    current_pv_kw = 2.8 if zero_downrate else (actual + 850.) / 1000.
                    solar_result = solve(None, .05)
                    assert coordinator._adopted_shared_opportunity and solar_result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] > 0, (
                        actual, solar_result.ev_charge_by_vehicle_w, coordinator._adopted_shared_opportunity)
                    begin(True)
                    reserve = actions._optimizer_planned_battery_charge_kw(hass, entry) or 0.
                    live.update(solar_power=actual + 500. + 1000. * reserve, battery_power=-1000. * reserve)
                    assert hold['params'] is price_runtime['params'] and hold['request'] is data['_shared_opportunity_request']
                    assert hold['lease'] is ownership.get_ev_ownership(hass, entry, physical)[1]
                    assert actions._hold_smart_while_solar_pending(hass, entry, physical, live, candidate, price_yield=True), (
                        actual, reserve, solar_result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0],
                        actions._shared_opportunity_ceiling_amps(hass, entry, physical, {
                            **candidate['params'], 'owner_mode': 'solar_surplus',
                            '_opportunity_generation': data['_shared_opportunity_request']['generation']}))
                    reduced = []
                    def observe_reduction(amps):
                        reduced.append(amps)
                        after = datetime.now(timezone.utc)
                        draw = amps * 230.
                        live.update(solar_power=draw + 500. + 1000. * reserve, load_power=draw+500.,
                                    site_load_power=draw+500., site_measured_at=after, evac_plant_observed_at=after,
                                    evac_site_observed_at=after, evac_power_at_site_sample=draw)
                        observed_states['sensor.shared_ev_power'].state = str(draw)
                        observed_states['sensor.shared_ev_power'].last_reported = after
                        observed_states['number.shared_ev_amps'].state = str(amps)
                        observed_states['number.shared_ev_amps'].last_reported = after
                        controller.read_state.return_value.power_kw = draw / 1000.
                        controller.read_evac_charging_amps.return_value = amps
                        actions._get_observed_ev_power_reading_kw.return_value = (draw / 1000., True)
                        return amps
                    if zero_downrate:
                        if backend == 'sigenergy':
                            controller.set_verified_evac_charging_amps.side_effect = observe_reduction
                        else:
                            async def write_rate(domain, service, payload, **kwargs):
                                assert (domain, service) == ('number', 'set_value')
                                observe_reduction(payload['value'])
                            hass.services.async_call.side_effect = write_rate
                    await executor.evaluate_all_vehicles(import_price)
                    assert (command_count('start'), command_count('stop')) == before
                    assert actions._dynamic_ev_state[entry.entry_id][physical] is price_runtime
                    assert price_runtime['params']['owner_mode'] == 'solar_surplus'
                    assert manager.active_sessions[physical] is managed
                    assert reduced == ([10] if zero_downrate else [])
                    assert trace_writer is not None
                    await trace_writer.close()
                    return
                live.update(solar_power=500., grid_power=0., battery_power=0., load_power=500.)
                monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0., True)))
                controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
                # Price cannot reclaim while the Stop is still awaiting meter proof.
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                if backend == 'generic':
                    hass.states.get('switch.shared_ev').state = 'off'
                    observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                        state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
                await actions.async_reconcile_pending_shared_stops(hass, entry)
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
                begin(False)
                await executor.evaluate_all_vehicles(import_price)
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
                assert command_count('start') == 1
                # Continue via the real standalone admission, not a Price
                # restart powered by forecast-only hidden solar.
                audit_enable_sessions()
                solar_configs = ev_planner.get_solar_surplus_vehicle_configs(hass, entry, store._data)
                solar_configs = await ev_planner.get_solar_surplus_start_configs(
                    hass, entry, solar_configs, set(), allow_parallel=False)
                assert [item['vehicle_id'] for item in solar_configs] == ['shared_ev_profile_a']
                solar_params = ev_planner._build_dynamic_charging_params(hass, 'power_sync', entry, entry.options,
                    owner_mode='solar_surplus', vehicle_vin='shared_ev_profile_a', dynamic_mode='solar_surplus')
                assert await actions._action_start_ev_charging_dynamic(hass, entry, solar_params)
                assert actions._dynamic_ev_state[entry.entry_id][physical]['params']['owner_mode'] == 'solar_surplus'
                assert command_count('start') == 1  # the verified idle Solar controller can now measure
                await audit_solar_probe(actions._dynamic_ev_state[entry.entry_id][physical], 'shared_ev_profile_a')
                assert trace_writer is not None
                await trace_writer.close()
                return
            apply_rate = actions._set_vehicle_amps
            rate = AsyncMock(return_value=False)
            monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
            measured_at = datetime.now(timezone.utc)
            price_runtime['_ev_rate_changed_at'] = measured_at - timedelta(seconds=20)
            ev_kw = price_runtime['current_amps'] * .23
            live.update(solar_power=0, battery_power=0, grid_power=(.5 + ev_kw) * 1000,
                        load_power=(.5 + ev_kw) * 1000, site_measured_at=measured_at)
            data.update(observed_sigenergy_charger_state=SimpleNamespace(
                charger_type='evac', status='c2', is_connected=True, is_charging=True,
                power_kw=ev_kw), observed_sigenergy_charger_state_at=measured_at)
            # Even with a fresh nonzero grant, actual battery-funded EV
            # draw cannot be treated as usable grid import capacity.
            live.update(battery_power=(.5 + ev_kw) * 1000, grid_power=0)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert rate.await_args is not None and rate.await_args.args[3] == 0
            rate.reset_mock()
            live.update(battery_power=0, grid_power=(.5 + ev_kw) * 1000)
            now = timestamps[1]
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            rate.assert_not_awaited()
            # A battery can still serve the house. But if it supplies EV
            # demand while the replacement is pending, no old grant permits it.
            live.update(battery_power=500, grid_power=ev_kw * 1000)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            rate.assert_not_awaited()
            # A smaller shortfall can be handled by lowering the verified
            # pilot; the pending decision cannot authorize a new Start.
            live.update(battery_power=1000, grid_power=(ev_kw - .5) * 1000)
            async def verify_reduction_guard(hass, entry, physical, amps, command):
                guard = actions._shared_positive_write_guard
                resolved = {**command, 'vehicle_id': physical}
                with monkeypatch.context() as checks:
                    trace = Mock()
                    checks.setattr(actions, '_trace_ev_check', trace)
                    assert guard(hass, entry, resolved, amps=amps)(), trace.call_args
                assert not guard(hass, entry, resolved, amps=amps, starting=True)()
                assert not guard(hass, entry, resolved, amps=price_runtime['current_amps'])()
                return await apply_rate(hass, entry, physical, amps, command)
            rate.side_effect = verify_reduction_guard
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert rate.await_count == 1
            assert rate.await_args and 6 <= rate.await_args.args[3] < round(ev_kw / .23)
            assert rate.await_args.args[4]['_solar_rate_only']
            controller.set_verified_evac_charging_amps.assert_awaited_once_with(rate.await_args.args[3])
            assert command_count('start') == 1
            rate.reset_mock(side_effect=True)
            live.update(battery_power=(.5 + ev_kw) * 1000, grid_power=0)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert rate.await_args is not None and rate.await_args.args[3] == 0
            # Switching a Charge Now session with no live-generation record
            # cannot reuse a held or forecast rate as fresh paid authority.
            rate.reset_mock()
            price_runtime['params'].pop('_opportunity_generation')
            live.update(battery_power=0, grid_power=(.5 + ev_kw) * 1000)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert rate.await_args is not None and rate.await_args.args[3] == 0
            assert trace_writer is not None
            await trace_writer.close()
            return
        if both_economic:
            assert price_runtime['current_amps'] == 28  # 6.44 kW within the adopted 6.5 kW.
            if backend == 'generic':
                generic_confirmation.assert_awaited_once()
                confirmation_call = generic_confirmation.await_args
                assert confirmation_call is not None
                assert price_runtime['charging_started']
                assert actions._generic_start_confirmation_evidence(
                    *confirmation_call.args,
                ) == ['sensor.shared_ev_power=6.40kW']
            assert trace_writer is not None
            await trace_writer.close()
            data.pop('decision_diagnostics')
            events = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl')
                      for line in path.read_text().splitlines()]
            linked = [event for event in events if event.get('trigger_plan_trace_id') == trace_id]
            adoption = next(event for event in events if event['event'] == 'shared_opportunity_adoption'
                            and event.get('trace_id') == trace_id)
            stop = next(event for event in linked if event['event'] == 'shared_stop_dispatched')
            idle = next(event for event in linked if event['event'] == 'stop_observation' and event['charging'] is False)
            starts = [event for event in linked if event['event'] == 'shared_opportunity_execution']
            assert adoption['sequence'] < starts[0]['sequence'] < stop['sequence'] < idle['sequence'] < starts[-1]['sequence']
            assert starts[0]['trace_id'] == stop['trace_id'] == idle['trace_id']
            assert starts[-1]['trace_id'] != starts[0]['trace_id']
            assert {event['trigger_opportunity_generation'] for event in linked} == {adoption['opportunity_generation']}
            assert stop['charger_type'] == idle['charger_type'] == backend
            dispatched = next(event for event in linked if event['event'] == 'shared_start_dispatched')
            observed = next(event for event in linked if event['event'] == 'shared_start_observation')
            assert starts[-1]['sequence'] < dispatched['sequence'] < observed['sequence']
            assert starts[-1]['trace_id'] == dispatched['trace_id'] == observed['trace_id']
            assert dispatched['charger_type'] == observed['charger_type'] == backend
            assert observed['charging'] is (True if backend == 'generic' else None)
            assert observed['delivered_kwh'] is None  # Start readback is not session energy.
            assert observed['actual_source'] == 'unknown'  # Solver attribution is not measurement.
            assert trace_writer.dropped == trace_writer.errors == 0
            # A settled transfer with unchanged live eligibility holds one
            # owner instead of restarting or stopping on each policy cycle.
            for _ in range(2):
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert actions._dynamic_ev_state[entry.entry_id][physical] is price_runtime
                assert not price_runtime.get('pending_stop')
            assert command_count('start') == command_count('stop') == 1
            # A late callback cannot treat the old slot-zero winner as the
            # authorization for a later, positive forecast interval.
            gate = actions._shared_opportunity_handover_adopted
            assert gate(hass, entry, physical, price_runtime['params'])
            if backend == 'sigenergy':
                # The final Modbus start boundary must independently reject a
                # rate above the latest adopted allocation, even when Price won.
                command_params = {**price_runtime['params'], 'vehicle_id': physical}
                assert actions._shared_positive_write_guard(hass, entry, command_params, amps=28)()
                assert not await actions._start_sigenergy_charger(hass, entry, command_params, amps=29)
                assert command_count('start') == 1
            now = timestamps[1]
            assert not gate(hass, entry, physical, price_runtime['params'])
            if is_opportunity:
                held = actions._optimized_recovery_rate_scope(hass, entry, physical, price_runtime, price_runtime['params'])
                assert held is not None and held[0] == 'hold', (
                    now, held, price_runtime.get('_optimized_recovery_hold'),
                    data['_shared_opportunity_request']['price_cents'],
                )
            # A future forecast row with zero EV power is not a live decision
            # to pause a still-eligible, already-running recovery session.
            series = coordinator._last_ev_charge_by_vehicle_w
            assert series is not None
            old_series = series['shared_ev_profile_a']
            previous_live = live.copy()
            with monkeypatch.context() as capture:
                rate = AsyncMock(return_value=False)
                capture.setattr(actions, '_set_vehicle_amps', rate)
                if is_opportunity:
                    # A retained lease is not fresh physical proof. An idle or
                    # unobserved charger cannot continue on an expired grant.
                    if backend == 'generic':
                        observed_states['sensor.shared_ev_power'].last_reported = None
                    else:
                        data.pop('observed_sigenergy_charger_state_at', None)
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    assert rate.await_args is not None and rate.await_args.args[3] == 0
                    rate.reset_mock()
                observed_at = datetime.now(timezone.utc)
                grid_kw, reserve_kw = coordinator._adopted_shared_opportunity['price_source_budget_kw']
                live.update(site_measured_at=observed_at, solar_power=(6.4 - grid_kw + .5 + reserve_kw) * 1000,
                            grid_power=grid_kw * 1000, battery_power=-reserve_kw * 1000, load_power=6900)
                if backend == 'generic':
                    observed_states['sensor.shared_ev_power'].last_reported = observed_at
                else:
                    data.update(observed_sigenergy_charger_state=SimpleNamespace(
                        charger_type='evac', status='c2', is_connected=True, is_charging=True, power_kw=6.4),
                        observed_sigenergy_charger_state_at=observed_at)
                for forecast_w in (0, 7360):
                    series['shared_ev_profile_a'] = [old_series[0], forecast_w, *old_series[2:]]
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    rate.assert_not_awaited()  # Neither pause nor increase on a forecast.
                assert 'awaiting the next' in price_runtime['reason']
                assert command_count('start') == command_count('stop') == 1
                # A fresh request may already be staged while the optimizer is busy.
                old_request = data['_shared_opportunity_request']
                from power_sync.automations.shared_opportunity import update_opportunity_request
                _, changed = update_opportunity_request(data, {
                    key: val for key, val in old_request.items() if key not in ('generation', 'decided_at')
                }, now)
                assert changed
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                rate.assert_not_awaited()
                assert price_runtime['params']['_opportunity_generation'] == old_request['generation']
                data['amber_prices']['import_cents'] = 31
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert rate.await_args is not None
                assert rate.await_args.args[3] == 0
                rate.reset_mock()
                data['amber_prices']['import_cents'] = import_price
                # At the end of that one slot, even positive forecast power
                # cannot extend the grace without a newly adopted live grant.
                now = timestamps[1] + timedelta(minutes=coordinator._config.interval_minutes)
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert rate.await_args is not None
                assert rate.await_args.args[3] == 0
                # Commit real fresh solves at the boundary. The next positive
                # grant rebinds this session; a subsequent live zero overrides
                # the hold without waiting for its deadline.
                from dataclasses import replace
                previous_timestamps = timestamps[:]
                previous_coordinator = vars(coordinator).copy()
                previous_runtime = price_runtime.copy()
                now = timestamps[1]
                timestamps[:] = [now + interval * i for i in range(slots)]
                positive = solve(projection, .50)
                assert positive.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] > 0
                assert actions._optimized_recovery_rate_scope(
                    hass, entry, physical, price_runtime, price_runtime['params']
                )[0] == 'live'
                assert price_runtime['params']['_opportunity_generation'] == data['_shared_opportunity_request']['generation']
                assert command_count('start') == command_count('stop') == 1
                current_pv_kw = .0
                assert projection is not None
                zero = solve([replace(projection[0], optional_value_per_ac_kwh=.01)], .50)
                assert zero.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == 0
                rate.reset_mock()
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert rate.await_args is not None and rate.await_args.args[3] == 0
                current_pv_kw = 3.0
                timestamps[:] = previous_timestamps
                vars(coordinator).clear()
                vars(coordinator).update(previous_coordinator)
                price_runtime.clear()
                price_runtime.update(previous_runtime)
                data['_shared_opportunity_request'] = old_request
            live.clear()
            live.update(previous_live)
            series['shared_ev_profile_a'] = old_series
            now = timestamps[0]
            selector = hass.states.get('sensor.connected_vehicle')
            old_generation = selector.last_changed
            selector.last_changed = now  # Same profile, new selector episode.
            assert not gate(hass, entry, physical, price_runtime['params'])
            selector.last_changed = old_generation

            # Re-solve the same pair when there's just enough site capacity
            # for either controller to take the same PV. Solar wins the tie
            # but may not take physical ownership until Price settles.
            optimizer.max_grid_import_w = 0.
            optimizer.max_grid_import_kw = 0.
            optimizer.max_discharge_kw = 0.
            controller._read_input_registers.return_value = [3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            if backend == 'generic':
                hass.states.get('switch.shared_ev').state = 'on'
                observed_states.pop('sensor.shared_ev_power', None)
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert not price_runtime.get('pending_stop')
            result = solve(projection, .01)
            assert result.lp_stats['ev_current_economic_mode'] == {'shared_ev_profile_a': 'solar'}
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert price_runtime.get('pending_stop')
            assert command_count('stop') == 2 and command_count('start') == 1
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert price_runtime.get('pending_stop')
            controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            if backend == 'generic':
                hass.states.get('switch.shared_ev').state = 'off'
                observed_states['sensor.shared_ev_power'] = SimpleNamespace(
                    state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0., True)))
            monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
                'battery_soc': 90, 'solar_power': 3000, 'grid_power': -2500, 'battery_power': 0, 'load_power': 500}))
            begin(False)
            await executor.evaluate_all_vehicles(import_price)
            solar_runtime = actions._dynamic_ev_state[entry.entry_id][physical]
            assert solar_runtime['params']['owner_mode'] == 'solar_surplus'
            assert solar_runtime is not price_runtime
            assert gate(hass, entry, physical, solar_runtime['params'])
            if not solar_runtime.get('current_amps'):
                begin(False)
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert command_count('start') == 2
            assert command_count('stop') == 2
            assert 0 < solar_runtime['current_amps'] * 230 <= result.ev_charge_by_vehicle_w['shared_ev_profile_a'][0]
            return
        if economic and not both_economic:
            bounded_continuation = rollover_winner in ('price_continuation', 'price_continuation_fold')
            preview = None
            if bounded_continuation:
                assert refreshes == [now]
                from dataclasses import replace

                assert projection is not None
                assert actions._running_price_continuation(hass, entry, physical,
                    data['_shared_opportunity_request']) is price_runtime
                preview = [replace(projection[0], allow_grid=(True,) * slots, optional_value_per_ac_kwh=.10)]
                import_forecast[1] += .01
                unbudgeted = solve(preview, .50)
                assert not unbudgeted.lp_stats['ev_price_continuations']
                assert coordinator._adopted_shared_price_continuation is None
                import_forecast[1] = import_price / 100
                planned = solve(preview, .50)
                assert coordinator._pending_ev_charge_plan[0].price_continuation_kw > 0
                assert planned.lp_stats['ev_price_continuations'] == ['shared_ev_profile_a']
                assert planned.ev_charge_by_vehicle_w['shared_ev_profile_a'][1] == pytest.approx(
                    price_runtime['current_amps'] * 230)
                assert not waiting(coordinator)
            original_request = data['_shared_opportunity_request']
            original_schedule = coordinator._current_schedule
            assert price_runtime['active'] and price_runtime['charging_started']
            if dst_fold:
                assert not waiting(coordinator)  # Hourly EVAC's next slot has the same wall-clock label.
            now = timestamps[1]
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            assert data['_shared_opportunity_request'] is original_request
            assert coordinator._current_schedule is original_schedule
            # The old forecast can legitimately predict no charging in the
            # next slot. It is distinct from the unpublishable Solar preview.
            assert coordinator._get_current_action() is original_schedule.actions[1]
            if bounded_continuation:
                assert waiting(coordinator)
                pause_generation = price_runtime.get('_shared_pause_generation', 0)
                price_runtime['_shared_pause_generation'] = pause_generation + 1
                assert not waiting(coordinator)
                price_runtime['_shared_pause_generation'] = pause_generation
            assert actions._optimizer_planned_ev_charge_kw(hass, entry, physical, price_runtime['params']) == pytest.approx(
                price_runtime['current_amps'] * .230 if bounded_continuation else 0.)
            assert data['_shared_solar_rollover']['solar']['mode'] == 'solar_surplus'
            assert data['_shared_solar_rollover']['price']['mode'] == 'price_level_recovery'
            assert not price_runtime.get('pending_stop')
            # The periodic rate evaluator can run before the private solve
            # finishes. Capture its decision without dispatching a stop.
            with monkeypatch.context() as capture:
                set_amps = AsyncMock(return_value=False)
                capture.setattr(actions, '_set_vehicle_amps', set_amps)
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                if bounded_continuation:
                    set_amps.assert_not_awaited()
                    # Changed eligibility under the same tariff must not use
                    # the provisional budget as a live Price permission.
                    executor._get_ev_soc.return_value = 90
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    executor._get_ev_soc.return_value = 14
                    assert set_amps.await_count == 1
                    set_amps.reset_mock()
                    bridge_start = now
                    now = at_offset(timedelta(seconds=90))
                    assert not waiting(coordinator)
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    now = bridge_start
                set_amps.assert_awaited_once()
                call = set_amps.await_args
                assert call is not None and call.args[3] == 0
            from functools import partial
            for method in ('_merge_shared_opportunity', '_shared_solar_rollover_is_current',
                           '_prepare_shared_solar_rollover', '_solve_shared_solar_rollover',
                           '_commit_shared_solar_rollover'):
                setattr(coordinator, method, partial(_extract_coordinator_method(method), coordinator))
            timestamps[:] = [at_offset(interval * i) for i in range(slots)]
            prepared = coordinator._prepare_shared_solar_rollover(projection, timestamps)
            assert prepared is not None
            async def private_solve(plans, export_price=.50):
                assert data['_shared_opportunity_request'] is original_request
                assert coordinator._current_schedule is original_schedule
                assert coordinator._get_current_action() is original_schedule.actions[1]
                return run_candidate(plans, export_price)
            solar_plan, winner = await coordinator._solve_shared_solar_rollover(
                partial(private_solve, export_price=.05), prepared[1])
            assert winner == 'solar'
            assert solar_plan.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] > 0
            price_plan, winner = await coordinator._solve_shared_solar_rollover(private_solve, prepared[1])
            assert winner == 'price'
            assert price_plan.ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == pytest.approx(7360)
            data['amber_prices']['import_cents'] = 13
            assert not coordinator._commit_shared_solar_rollover(prepared, winner, price_plan)
            assert data['_shared_opportunity_request'] is original_request
            data['amber_prices']['import_cents'] = import_price
            if rollover_winner == 'solar':
                monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
                assert coordinator._commit_shared_solar_rollover(prepared, 'solar', solar_plan)
                coordinator._current_schedule = solar_plan.schedule
                _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, solar_plan)
                begin(True)
                await executor.evaluate_all_vehicles(import_price)
                assert price_runtime.get('pending_stop')
                assert command_count('start') == 1
                assert command_count('stop') == 2
                return
            refreshes.clear()
            assert coordinator._commit_shared_solar_rollover(prepared, winner, price_plan)
            coordinator._current_schedule = price_plan.schedule
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, price_plan)
            begin(True)
            await executor.evaluate_all_vehicles(import_price)
            next_adopted = coordinator._adopted_shared_opportunity
            assert next_adopted is not None
            assert next_adopted['request'] is data['_shared_opportunity_request']
            assert actions._dynamic_ev_state[entry.entry_id][physical] is price_runtime
            assert actions._optimizer_planned_ev_charge_kw(hass, entry, physical, price_runtime['params']) == pytest.approx(7.36)
            assert not price_runtime.get('pending_stop')
            assert command_count('start') == 1
            assert command_count('stop') == 1
            if bounded_continuation:
                assert refreshes == [now]
                # Run the requested refresh, then cross a second boundary.
                # Adopting a new Price winner must not drop continuity one
                # slot later just because there has been no new EV start.
                solve(preview, .50)
                bridge = getattr(coordinator, '_adopted_shared_price_continuation', None)
                assert bridge is not None and bridge['timestamp'] == timestamps[1]
                now = timestamps[1]
                assert waiting(coordinator)
                with monkeypatch.context() as capture:
                    set_amps = AsyncMock(return_value=False)
                    capture.setattr(actions, '_set_vehicle_amps', set_amps)
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    set_amps.assert_not_awaited()
        if backend == 'generic':
            return
        data['amber_prices']['import_cents'] = -5
        begin(True)
        await executor.evaluate_all_vehicles(-5)
        assert price_runtime['active'] and not price_runtime.get('pending_stop')
        monkeypatch.setattr(actions, '_shared_callback_authorized', lambda *args: True)
        assert data['_shared_opportunity_request']['price_cents'] == -5
        assert not actions._shared_positive_write_guard(hass, entry, {**price_runtime['params'], 'vehicle_id': physical})()
        rate_writes = controller.set_charging_amps.await_count
        assert not await actions._set_vehicle_amps(hass, entry, physical, 8, price_runtime['params'])
        assert controller.set_charging_amps.await_count == rate_writes
        controller.stop_charging.assert_awaited_once()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['late', 'fresh_zero', 'expired', 'insufficient_pv', 'changed_selector'])
def test_running_smart_solar_holds_only_a_live_safe_late_rollover(monkeypatch, backend, case):
    from test_shared_pause_evac_behavior import setup

    now = datetime.now(timezone.utc)
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    profile = 'shared_ev_profile_a'
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    params.update(owner_mode='smart_schedule_solar_surplus', sigenergy_charger_type='evac', voltage=230,
                  phases=1, household_buffer_kw=0, min_charge_amps=6, max_charge_amps=32)
    runtime.update(session_id='running', charging_started=True)
    lease.update(session_id='running', owner_mode=params['owner_mode'])
    selector = hass.states.get('sensor.connected_vehicle')
    initial_selector = now - timedelta(minutes=15)
    selector.last_changed = now - timedelta(seconds=1) if case == 'changed_selector' else initial_selector
    original_get = hass.states.get
    readings = {'sensor.tank_soc': SimpleNamespace(state='40'), 'sensor.shared_ev_power': SimpleNamespace(
        state='1380', last_reported=now, attributes={'unit_of_measurement': 'W'})}
    hass.states.get = lambda entity: readings.get(entity) or original_get(entity)
    data = hass.data['power_sync'][entry.entry_id]
    data['observed_sigenergy_charger_state'] = SimpleNamespace(charger_type='evac', status='c1',
        is_connected=True, is_charging=True, power_kw=1.38)
    data['observed_sigenergy_charger_state_at'] = now
    boundary = now - timedelta(seconds=301 if case == 'expired' else 10)
    start = boundary - timedelta(minutes=5)
    previous = ev_planner.PlannedChargingWindow(start.isoformat(), boundary.isoformat(),
                                                'solar_surplus', 1.38, .115, 0., 'optimizer')
    draft = ev_planner.ChargingPlan(profile, 40, 50, (now + timedelta(hours=1)).isoformat(), 1., windows=[
        ev_planner.PlannedChargingWindow(start.isoformat(), (now + timedelta(hours=1)).isoformat(),
                                         'solar_surplus', 2., 1., 0., 'legacy'),
    ])
    adopted = ev_planner.ChargingPlan(profile, 40, 50, draft.target_time, 1., windows=[previous])
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 50
    state = executor.get_state(profile)
    state.is_charging, state.current_plan = True, draft
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
    monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 0.)
    schedule = SimpleNamespace(last_updated=now if case == 'fresh_zero' else start + timedelta(seconds=3),
        actions=[SimpleNamespace(timestamp=ts) for ts in (start, boundary, boundary + timedelta(minutes=5))])
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=5),
        _current_schedule=schedule, _last_ev_charge_schedule_updated=schedule.last_updated,
        _last_ev_charge_by_vehicle_w={profile: [1380., 0., 0.]},
        _last_ev_source_by_vehicle_w={profile: {'solar': [1380., 0., 0.], 'grid': [0.] * 3, 'battery': [0.] * 3}},
        _adopted_smart_handover={profile: {'plan': adopted, 'input_plan': draft, 'selector_changed': initial_selector,
            'schedule_updated': schedule.last_updated, 'sources_by_slot': ('solar_surplus', None, None)}})
    data['optimization_coordinator'] = coordinator
    grid = 400. if case == 'insufficient_pv' else 0.
    live = {'grid_power': grid, 'battery_power': 0., 'solar_power': 2380. - grid, 'load_power': 2380.,
            'battery_soc': 100, 'site_observed_at': now, 'evac_plant_observed_at': now,
            'evac_site_observed_at': now, 'evac_power_at_site_sample': 1380.}
    try:
        assert actions._shared_smart_solar_rollover_hold(hass, entry, physical, runtime, live) is (case == 'late')
        if case in ('late', 'fresh_zero'):
            state.last_plan_update = now.replace(tzinfo=None)
            monkeypatch.setattr(ev_planner, '_ha_local_now_naive', lambda: now.replace(tzinfo=None))
            monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
            monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
            executor._get_vehicle_soc = AsyncMock(return_value=40)
            executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
            stop = AsyncMock(return_value=False)
            executor._stop_charging = stop
            asyncio.run(executor._evaluate_vehicle(profile, settings, live, 30.))
            if case == 'late':
                assert state.last_decision_reason.startswith('Holding verified Smart Solar rate')
                stop.assert_not_awaited()
            else:
                stop.assert_awaited_once()
        assert runtime['current_amps'] == 6
        hass.services.async_call.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.pop(entry.entry_id, None)


@pytest.mark.parametrize(('backend', 'scenario_kind'), [
    ('sigenergy', 'incompatible'), ('sigenergy', 'compatible'),
    ('sigenergy', 'tariff_changes_during_failed_read'), ('generic', 'compatible'),
    ('sigenergy', 'smart_yields'), ('generic', 'smart_yields'),
    ('sigenergy', 'smart_grid_yields_already_on_solar'), ('generic', 'smart_grid_yields_already_on_solar'),
    ('sigenergy', 'smart_grid_yields_after_downrate'), ('generic', 'smart_grid_yields_after_downrate'),
    ('sigenergy', 'smart_grid_yields_after_second_downrate'), ('generic', 'smart_grid_yields_after_second_downrate'),
    ('sigenergy', 'smart_grid_yields_stale_after_downrate'), ('generic', 'smart_grid_yields_stale_after_downrate'),
    ('sigenergy', 'smart_grid_requalified_during_downrate'), ('generic', 'smart_grid_requalified_during_downrate'),
    ('sigenergy', 'smart_yields_with_grid'), ('sigenergy', 'smart_becomes_eligible_during_read'),
    ('sigenergy', 'smart_reaches_target'), ('generic', 'smart_reaches_target'),
    ('sigenergy', 'smart_plan_waits'), ('generic', 'smart_plan_waits'),
    ('sigenergy', 'smart_solar_adoption_pending'), ('generic', 'smart_solar_adoption_pending'),
    ('sigenergy', 'smart_solar_adoption_zero'), ('generic', 'smart_solar_adoption_zero'),
    ('sigenergy', 'smart_solar_adoption_timeout'), ('generic', 'smart_solar_adoption_timeout'),
    ('sigenergy', 'smart_grid_yields_solar_adoption_pending'), ('generic', 'smart_grid_yields_solar_adoption_pending'),
    ('sigenergy', 'smart_solar_adoption_loses_pv'), ('generic', 'smart_solar_adoption_loses_pv'),
])
def test_shared_price_or_smart_to_solar_uses_adopted_solve(monkeypatch, tmp_path, backend, scenario_kind):
    compatible = scenario_kind != 'incompatible'
    smart_yields = scenario_kind.startswith('smart_')
    grid_label = scenario_kind.startswith('smart_grid_')
    downrate = grid_label and 'downrate' in scenario_kind
    second_step = 'second_downrate' in scenario_kind
    stale = 'stale_after_downrate' in scenario_kind
    requalified = 'requalified_during_downrate' in scenario_kind
    initial_amps = 12 if downrate else 6
    outgoing_mode = ('smart_schedule' if grid_label else
                     'smart_schedule_solar_surplus' if smart_yields else 'price_level_recovery')
    import importlib
    from test_pending_charging_sessions import _manager
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import setup, FakeEvac
    async def scenario():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': True, 'opportunity_price_cents': 10},
            'vehicle_charging_configs': [{'vehicle_id': 'shared_ev_profile_a', 'charger_type': backend,
                'solar_charging_enabled': True, 'max_amps': 8, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        params.update(owner_mode=outgoing_mode,
                      dynamic_mode='solar_surplus' if smart_yields and not grid_label else 'battery_target')
        lease['owner_mode'] = outgoing_mode
        runtime.update(charging_started=True, current_amps=initial_amps, target_amps=initial_amps)
        data = hass.data['power_sync'][entry.entry_id]
        data['amber_prices'] = {'import_cents': 8}
        controller = FakeEvac()
        samples = {}
        if downrate:
            entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
            original_get = hass.states.get
            def get_state(entity):
                return SimpleNamespace(state='35') if entity == 'sensor.tank_soc' else original_get(entity)
            hass.states.get = get_state
        if compatible:
            store._data['solar_surplus_config']['household_buffer_kw'] = 0
            store._data['price_level_charging']['opportunity_price_cents'] = 5
            _, manager = _manager(tmp_path)
            session = await manager.start_session('shared_ev_profile_a', outgoing_mode,
                logical_vehicle_id='shared_ev_profile_a', loadpoint_id=physical)
            data['session_manager'] = manager
            runtime['session_id'] = lease['session_id'] = session.id
            runtime['ownership'] = lease
            data['dynamic_ev_state'] = actions._dynamic_ev_state[entry.entry_id]
            params.update(voltage=230, phases=1)
            if backend == 'generic':
                sampled_at = datetime.now(timezone.utc)
                original_generic_get = hass.states.get
                hass.states.get('switch.shared_ev').state = 'on'
                samples = {'sensor.shared_ev_power': SimpleNamespace(state=str(230 * initial_amps),
                    attributes={'unit_of_measurement': 'W'}, last_reported=sampled_at),
                    'number.shared_ev_amps': SimpleNamespace(state=str(initial_amps),
                    attributes={'min': 6, 'max': 32}, last_reported=sampled_at)}
                hass.states.get = lambda key: samples.get(key) or original_generic_get(key)
            else:
                setattr(controller, 'read_state', AsyncMock(return_value=SimpleNamespace(charger_type='evac', raw_state=4,
                    is_connected=True, is_charging=True, power_kw=.23 * initial_amps)))
                setattr(controller, 'read_evac_charging_amps', AsyncMock(return_value=initial_amps))
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=90)
        executor._get_ev_soc = AsyncMock(return_value=14)
        executor.apply_preserve_home_battery = AsyncMock()
        price_state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
        if smart_yields:
            smart = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: smart)
            smart.get_settings('shared_ev_profile_a')
            outgoing_state = smart.get_state('shared_ev_profile_a')
            outgoing_state.is_charging = True
            ev_planner._bind_shared_executor_runtime(smart, outgoing_state, 'shared_ev_profile_a', 'smart_schedule')
            actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
                allowed=False, source='waiting', hass=hass)
        else:
            outgoing_state = price_state
            outgoing_state.is_charging = True
            ev_planner._bind_shared_executor_runtime(executor, price_state, 'shared_ev_profile_a', 'price_level')
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=2.0))
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(2.0, True)))
        now = datetime.now(timezone.utc)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        live = {'battery_soc': 90, 'solar_power': 7000, 'grid_power': -5000, 'battery_power': 0,
                'load_power': 2000, 'site_observed_at': datetime.now(timezone.utc), 'native_zero_export': compatible}
        if compatible:
            live.update(grid_power=0, solar_power=3380, load_power=3380)
        if scenario_kind == 'smart_yields_with_grid':
            live.update(grid_power=300, solar_power=3080)
        if downrate:
            live.update(grid_power=460, solar_power=4300, load_power=4760)
            if stale:
                monkeypatch.setattr(actions, '_SMART_SOLAR_HANDOVER_VERIFY_SECONDS', 0)

            def observe_reduction(amps):
                observed_at = datetime.now(timezone.utc)
                if requalified:
                    actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
                        allowed=True, source='solar_surplus', hass=hass)
                if not stale:
                    # The first reduction can expose a new PV shortfall.
                    grid_w = 350 if second_step and amps == 8 else 0
                    live.update(grid_power=grid_w, solar_power=2000 + 230 * amps - grid_w,
                                load_power=2000 + 230 * amps, site_observed_at=observed_at)
                if backend == 'generic':
                    samples['number.shared_ev_amps'].state = str(amps)
                    samples['number.shared_ev_amps'].last_reported = observed_at
                    samples['sensor.shared_ev_power'].state = str(230 * amps)
                    samples['sensor.shared_ev_power'].last_reported = observed_at
                else:
                    getattr(controller, 'read_evac_charging_amps').return_value = amps
                    getattr(controller, 'read_state').return_value.power_kw = .23 * amps
                return amps

            if backend == 'generic':
                async def generic_write(domain, service, payload, **kwargs):
                    if (domain, service) == ('number', 'set_value'):
                        observe_reduction(payload['value'])
                hass.services.async_call.side_effect = generic_write
            else:
                controller.set_verified_evac_charging_amps.side_effect = observe_reduction
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=lambda: None, _config=SimpleNamespace(interval_minutes=60),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
        data['optimization_coordinator'] = coordinator
        def begin(active):
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            data['_shared_loadpoint_cycle_context'] = {'binding_id': physical,
                'active_profile_id': 'shared_ev_profile_a', 'physical_active': active}
        begin(True)
        awaiting_solar = 'solar_adoption_' in scenario_kind

        async def smart_reaches_target():
            auto = ev_planner.get_auto_schedule_executor()
            assert auto is not None
            settings = auto.get_settings('shared_ev_profile_a')
            settings.enabled, settings.target_soc = True, 50
            auto._get_vehicle_soc = AsyncMock(return_value=50)
            loadpoint = importlib.import_module('power_sync.automations.shared_loadpoint')
            monkeypatch.setattr(loadpoint, 'resolve_shared_profile_soc', lambda *_: SimpleNamespace(value=50))
            await auto._evaluate_vehicle('shared_ev_profile_a', settings, live, 8)

        if awaiting_solar:
            live.update(evac_power_at_site_sample=1380, evac_site_observed_at=live['site_observed_at'],
                        evac_plant_observed_at=live['site_observed_at'])
            await smart_reaches_target()
            assert not runtime.get('pending_stop')
            assert outgoing_state.is_charging
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert not runtime.get('pending_stop')
            controller.stop_charging.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
            hass.services.async_call.assert_not_awaited()
            if scenario_kind in ('smart_solar_adoption_timeout', 'smart_solar_adoption_loses_pv'):
                if scenario_kind.endswith('timeout'):
                    runtime['_smart_yield_solar_hold']['deadline'] = actions.time.monotonic() - 1
                else:
                    live.update(solar_power=3000, grid_power=380)
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert actions.is_shared_stop_fenced(hass, entry, physical)
                return
        else:
            await executor.evaluate_all_vehicles(8)
        assert data['_shared_opportunity_request']['mode'] == 'solar_surplus'
        assert not runtime.get('pending_stop')
        timestamps = [now + timedelta(hours=i) for i in range(8)]
        plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
        coordinator._pending_ev_charge_plan = plans
        optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=40000, max_charge_w=14700, max_discharge_w=10000,
            max_grid_import_w=5000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
        zero = scenario_kind == 'smart_solar_adoption_zero'
        result = optimizer.optimize(import_prices=[.08]*8, export_prices=[.05]*8,
            solar_forecast=[0. if zero else 6.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
            schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
        _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[0]
        if scenario_kind == 'tariff_changes_during_failed_read':
            async def lose_authority():
                data['amber_prices']['import_cents'] = 0
                raise TimeoutError('injected EVAC read interruption')
            setattr(controller, 'read_state', AsyncMock(side_effect=lose_authority))
        if scenario_kind == 'smart_becomes_eligible_during_read':
            observed = await getattr(controller, 'read_state')()

            async def live_smart():
                actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
                    allowed=True, source='solar_surplus', hass=hass)
                return observed

            monkeypatch.setattr(controller, 'read_state', AsyncMock(side_effect=live_smart))
        begin(True)
        if awaiting_solar:
            await smart_reaches_target()
            if zero:
                assert runtime.get('pending_stop') or not outgoing_state.is_charging
                assert ownership.get_ev_ownership(hass, entry, physical)[1]['owner_mode'] == outgoing_mode
                return
            assert '_smart_yield_solar_hold' not in runtime
        elif scenario_kind in ('smart_reaches_target', 'smart_plan_waits'):
            auto = ev_planner.get_auto_schedule_executor()
            assert auto is not None
            settings = auto.get_settings('shared_ev_profile_a')
            settings.enabled, settings.target_soc = True, 50
            soc = 50 if scenario_kind == 'smart_reaches_target' else 35
            auto._get_vehicle_soc = AsyncMock(return_value=soc)
            auto._resolve_effective_charger_capability = AsyncMock(return_value=None)
            loadpoint = importlib.import_module('power_sync.automations.shared_loadpoint')
            monkeypatch.setattr(loadpoint, 'resolve_shared_profile_soc', lambda *_: SimpleNamespace(value=soc))
            if scenario_kind == 'smart_plan_waits':
                outgoing_state.current_plan = ev_planner.ChargingPlan(
                    'shared_ev_profile_a', soc, 50, (now + timedelta(hours=1)).isoformat(), 2.)
                outgoing_state.last_plan_update = now.replace(tzinfo=None)
            await auto._evaluate_vehicle('shared_ev_profile_a', settings, live, 8)
        else:
            await executor.evaluate_all_vehicles(8)
        if scenario_kind == 'tariff_changes_during_failed_read':
            assert data['amber_prices']['import_cents'] == 0
            controller.stop_charging.assert_not_awaited()
            assert not runtime.get('pending_stop')
            assert price_state.is_charging
            return
        if scenario_kind == 'smart_becomes_eligible_during_read':
            controller.stop_charging.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
            controller.set_charging_amps.assert_not_awaited()
            assert not runtime.get('pending_stop') and outgoing_state.is_charging
            assert runtime['params']['owner_mode'] == outgoing_mode
            return
        if stale or requalified:
            assert runtime['params']['owner_mode'] == outgoing_mode
            assert runtime['current_amps'] == initial_amps  # Unsettled is not confirmed.
            assert bool(runtime.get('pending_stop')) is stale
            controller.start_charging.assert_not_awaited()
            if backend == 'sigenergy':
                controller.set_verified_evac_charging_amps.assert_awaited_once_with(8)
                assert controller.stop_charging.await_count == int(stale)
            else:
                actual = [(c.args[:2], c.args[2].get('value')) for c in hass.services.async_call.await_args_list]
                assert actual == [(('number', 'set_value'), 8)] + ([(('switch', 'turn_off'), None)] if stale else [])
            return
        if compatible and scenario_kind != 'smart_yields_with_grid':
            controller.stop_charging.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
            controller.set_charging_amps.assert_not_awaited()
            expected_rates = ([8, 6] if second_step else [8])
            if downrate and backend == 'sigenergy':
                assert [c.args[0] for c in controller.set_verified_evac_charging_amps.await_args_list] == expected_rates
            elif downrate:
                assert [(c.args[:2], c.args[2].get('value')) for c in hass.services.async_call.await_args_list] == [
                    (('number', 'set_value'), amps) for amps in expected_rates
                ]
            else:
                hass.services.async_call.assert_not_awaited()
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert data['session_manager'].active_sessions[physical] is session
            assert runtime['current_amps'] == (expected_rates[-1] if downrate else 6)
            assert runtime['params']['owner_mode'] == 'solar_surplus'
            assert not outgoing_state.is_charging, (outgoing_state.last_decision, outgoing_state.last_decision_reason,
                                                     runtime.get('executor_stop_snapshot'))
            if scenario_kind == 'smart_yields':
                await _assert_observer_keeps_handed_over_session(hass, entry, physical, session, controller, backend)
            return
        assert runtime.get('pending_stop')
        controller.stop_charging.assert_awaited_once()
        if scenario_kind == 'smart_yields_with_grid':
            controller.start_charging.assert_not_awaited()
            assert runtime['params']['owner_mode'] == outgoing_mode
            return
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        begin(False)
        await executor.evaluate_all_vehicles(8)
        assert actions._dynamic_ev_state[entry.entry_id][physical]['params']['owner_mode'] == 'solar_surplus'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_solar_takeover_revalidates_arbitration_after_await(monkeypatch):
    hass, entry = _Hass(), _Entry()
    data = hass.data['power_sync'][entry.entry_id]
    data['amber_prices'] = {'import_cents': 8}
    data['_shared_opportunity_request'] = {'mode': 'solar_surplus', 'solar_arbitrated': True}
    executor = SimpleNamespace(config_entry=entry,
        get_charging_decision=AsyncMock(return_value=(True, 'cheap', 'price_level_opportunity')))
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    monkeypatch.setattr(ev_planner, '_shared_live_opportunity_decision',
                        AsyncMock(return_value=('price_level', {})))
    monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
    params = {'owner_mode': 'solar_surplus', 'active_logical_vehicle_id': 'shared_ev_profile_a',
              '_opportunity_generation': 'candidate'}
    assert not asyncio.run(actions._shared_opportunity_revalidate(hass, entry, 'generic_ev', params))


def test_idle_smart_yields_to_solar_even_when_price_mode_disabled(monkeypatch):
    from unittest.mock import Mock
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime.now(timezone.utc))
        hass.states.async_all = lambda: []
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        data = hass.data['power_sync'][entry.entry_id]
        store = Store()
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': False},
            'vehicle_charging_configs': [{'vehicle_id': 'shared_ev_profile_a', 'charger_type': 'generic',
                'solar_charging_enabled': True, 'max_amps': 8, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        data.update(automation_store=store, amber_prices={'import_cents': 8})
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                    'dynamic_mode': 'solar_surplus', 'owner_mode': 'smart_schedule_solar_surplus', 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
            allowed=False, source='waiting', hass=hass)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
            'battery_soc': 90, 'solar_power': 7000, 'grid_power': -5000,
            'battery_power': 0, 'load_power': 2000}))
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0.0, True)))
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=Mock(), _config=SimpleNamespace(interval_minutes=60),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
        data['optimization_coordinator'] = coordinator
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        data['_shared_loadpoint_cycle_context'] = {'binding_id': 'generic_ev',
            'active_profile_id': 'shared_ev_profile_a', 'physical_active': False}
        await ev_planner._evaluate_solar_for_idle_smart(executor)
        assert data['_shared_opportunity_request']['mode'] == 'solar_surplus'
        assert not runtime.get('pending_stop')
        data['optimization_coordinator']._schedule_settings_reoptimization.assert_called_once()
        request = data['_shared_opportunity_request']
        now = request['decided_at'].replace(minute=0, second=0, microsecond=0)
        timestamps = [now + timedelta(hours=i) for i in range(8)]
        plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
        coordinator._pending_ev_charge_plan = plans
        optimizer = importlib.import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=40000, max_charge_w=14700, max_discharge_w=10000,
            max_grid_import_w=5000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)
        result = optimizer.optimize(import_prices=[.08]*8, export_prices=[.05]*8,
            solar_forecast=[6.] + [0.]*7, load_forecast=[.5]*8, current_soc=1.,
            schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
        _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[0]
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease',
                            AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)))
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        data['_shared_loadpoint_cycle_context'] = {'binding_id': 'generic_ev',
            'active_profile_id': 'shared_ev_profile_a', 'physical_active': False}
        await ev_planner._evaluate_solar_for_idle_smart(executor)
        assert actions._dynamic_ev_state[entry.entry_id]['generic_ev']['params']['owner_mode'] == 'solar_surplus'
        assert data['_shared_opportunity_request']['generation'] == request['generation']
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_evac_idle_smart_exposes_solar_when_price_disabled(monkeypatch):
    from unittest.mock import Mock
    from test_shared_pause_evac_behavior import setup
    async def scenario():
        hass, entry, store, physical, params, runtime, lease = setup('sigenergy')
        params.update(owner_mode='smart_schedule_solar_surplus')
        lease['owner_mode'] = 'smart_schedule_solar_surplus'
        runtime['current_amps'] = 0
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
        store._data.update({'solar_surplus_config': {'enabled': True, 'min_battery_soc': 50,
            'sustained_surplus_minutes': 0, 'stop_delay_minutes': 0, 'max_export_price_cents': 20},
            'price_level_charging': {'enabled': False}, 'vehicle_charging_configs': [
                {'vehicle_id': 'shared_ev_profile_a', 'charger_type': 'sigenergy',
                 'solar_charging_enabled': True, 'max_amps': 8, 'min_amps': 6, 'voltage': 230, 'phases': 1}]})
        data = hass.data['power_sync'][entry.entry_id]
        data['amber_prices'] = {'import_cents': 8}
        data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: datetime.now(timezone.utc))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        monkeypatch.setattr(actions, '_get_current_ev_export_price', lambda *_: 5)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value={
            'battery_soc': 90, 'solar_power': 7000, 'grid_power': -5000,
            'battery_power': 0, 'load_power': 2000}))
        monkeypatch.setattr(actions, '_get_observed_ev_power_reading_kw', AsyncMock(return_value=(0.0, True)))
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=0.0))
        monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
        actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
            allowed=False, source='waiting', hass=hass)
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        data['_shared_loadpoint_cycle_context'] = {'binding_id': physical,
            'active_profile_id': 'shared_ev_profile_a', 'physical_active': False}
        await ev_planner._evaluate_solar_for_idle_smart(executor)
        assert data['_shared_opportunity_request']['mode'] == 'solar_surplus'
        assert not runtime.get('pending_stop')
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('free_price', [-5, 0])
def test_negative_grid_smart_handover_preserves_fresh_free_grid_authorization(monkeypatch, backend, free_price):
    hass, entry = _Hass(profile_a_soc='14'), _Entry()
    physical = 'generic_ev'
    if backend == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
        physical = 'sigenergy_charger'
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    data = hass.data['power_sync'][entry.entry_id]
    data['amber_prices'] = {'import_cents': free_price}
    data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _adopted_smart_handover={})
    params = {'vehicle_id': physical, 'active_logical_vehicle_id': 'shared_ev_profile_a',
              'owner_mode': 'smart_schedule', '_smart_handover_source': 'grid_free',
              'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32}
    actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
        allowed=True, source='grid_free', hass=hass)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: 0.0)
    try:
        assert actions._shared_smart_handover_adopted(hass, entry, physical, params)
        data['amber_prices']['import_cents'] = 5
        assert not actions._shared_smart_handover_adopted(hass, entry, physical, params)
    finally:
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('forecast_kw', [None, 0., 7.36])
@pytest.mark.parametrize('physical_idle,grid_w,tariff_changes', [
    (True, 1000, False), (True, 12500, False), (False, 1000, False), (True, 1000, True),
])
@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_free_grid_can_take_confirmed_idle_owner_without_forecast_authority(
    monkeypatch, forecast_kw, physical_idle, grid_w, tariff_changes, backend,
):
    from test_shared_pause_evac_behavior import setup, FakeEvac
    hass, entry, _, physical, params, runtime, _ = setup(backend)
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    get_state = hass.states.get
    hass.states.get = lambda key: SimpleNamespace(state='14') if key == 'sensor.tank_soc' else get_state(key)
    hass.states.get('switch.shared_ev').state = 'off'
    data = hass.data['power_sync'][entry.entry_id]
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc) - timedelta(minutes=1)
    data['amber_prices'] = {'import_cents': -5}
    data['optimization_coordinator'] = SimpleNamespace(_enabled=True, _adopted_smart_handover={})
    runtime.update(current_amps=0, charging_started=False)
    incoming = {**params, 'owner_mode': 'smart_schedule', '_smart_handover_source': 'grid_free',
                'dynamic_mode': 'battery_target', '_optimizer_smart_start': False,
                'sigenergy_charger_type': 'evac' if backend == 'sigenergy' else None,
                'charger_power_entity': 'sensor.shared_ev_power',
                'allow_ownership_takeover': True, 'no_grid_import': False,
                'reserve_battery_charge': False, 'notify_on_start': False}
    actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
        allowed=True, source='grid_free', hass=hass)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *a, **k: forecast_kw)
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=12.5))
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
        'battery_soc': 90, 'grid_power': grid_w, 'battery_power': 0, 'solar_power': 0, 'load_power': grid_w,
    }))
    monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease', AsyncMock(
        return_value=SimpleNamespace(binding_id=physical, fresh=True, charging=not physical_idle)))
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    controller = FakeEvac()
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
    try:
        executable = physical_idle and grid_w < 12500
        assert asyncio.run(actions._evac_battery_only_handover_ready(hass, entry, physical, dict(incoming))) is executable
        if tariff_changes:
            async def site_read(*args):
                if actions._get_initial_smart_schedule_live_status.await_count == 3:
                    # Handover preflight has passed; the first-Start sample is
                    # read after the idle owner has been retired.
                    data['amber_prices']['import_cents'] = 5
                return actions._get_initial_smart_schedule_live_status.return_value
            actions._get_initial_smart_schedule_live_status.side_effect = site_read
        should_start = executable and not tariff_changes
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is should_start
        if should_start:
            successor = actions._dynamic_ev_state[entry.entry_id][physical]
            assert successor is not runtime and successor['params']['owner_mode'] == 'smart_schedule'
        elif not tariff_changes:
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            assert actions._shared_smart_intent(hass, entry, physical, incoming) is False
            assert actions._shared_smart_intent(hass, entry, physical, incoming, for_planning=True) is None
        controller.stop_charging.assert_not_awaited()
        calls = [call.args[:2] for call in hass.services.async_call.await_args_list]
        assert ('switch', 'turn_off') not in calls
        assert (('switch', 'turn_on') in calls if backend == 'generic' else bool(controller.start_charging.await_count)) is should_start
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('observed', ['idle', 'charging', 'unknown', 'missing_power', 'tariff_changed'])
def test_paid_smart_only_skips_stop_for_verified_idle_outgoing_owner(monkeypatch, observed):
    from test_shared_pause_evac_behavior import FakeEvac, setup

    hass, entry, _, physical, params, outgoing, lease = setup('sigenergy')
    profile = 'shared_ev_profile_a'
    entry.options = {**entry.options, 'electricity_provider': 'amber',
                     'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    original_get = hass.states.get
    hass.states.get = lambda key: SimpleNamespace(state='23') if key == 'sensor.tank_soc' else original_get(key)
    site = hass.data['power_sync'][entry.entry_id]
    _, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=7.36)
    outgoing.update(current_amps=0, charging_started=False)
    lease.update(last_commanded_amps=0)
    quote = dict(channelType='general', type='CurrentInterval', duration=5,
                 endTime=(now + timedelta(minutes=5)).isoformat(), estimate=False, perKwh=16.)
    site['amber_coordinator'] = SimpleNamespace(data={'current': [quote]})

    class Evac(FakeEvac):
        async def read_state(self):
            if observed == 'tariff_changed':
                quote['perKwh'] = 36.
            if observed == 'unknown':
                return None
            return SimpleNamespace(charger_type='evac', is_connected=True,
                                   raw_state=5 if observed == 'charging' else 2,
                                   is_charging=observed == 'charging',
                                   power_kw={'charging': 3., 'missing_power': None}.get(observed, 0.))

    device = Evac()
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: device)
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
        'battery_soc': 18, 'grid_power': 0, 'battery_power': 1500, 'solar_power': 0, 'load_power': 1500,
    }))
    source = adopted['sources_by_slot'][1]
    incoming = {**params, 'vehicle_id': profile, 'owner_mode': 'smart_schedule', 'dynamic_mode': 'battery_target',
                '_optimizer_smart_start': True, '_smart_handover_plan_id': id(adopted['plan']),
                '_smart_handover_source': source, '_smart_max_grid_price_cents': 35.,
                'allow_ownership_takeover': True, 'sigenergy_charger_type': 'evac', 'notify_on_start': False}
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source=source, hass=hass)
    try:
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is (observed == 'idle')
        assert device.start_charging.await_count == int(observed == 'idle')
        assert device.stop_charging.await_count == int(observed in {'charging', 'unknown', 'missing_power'})
        if observed == 'idle':
            successor = actions._dynamic_ev_state[entry.entry_id][physical]
            assert successor is not outgoing and successor['params']['owner_mode'] == 'smart_schedule'
        elif observed == 'tariff_changed':
            assert actions._dynamic_ev_state[entry.entry_id][physical] is outgoing
        else:
            assert actions.is_shared_stop_fenced(hass, entry, physical)
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_new_smart_intent_blocks_price_after_outgoing_settlement(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
            allowed=True, source='grid_offpeak', hass=hass)
        incoming = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a', 'dynamic_mode': 'battery_target',
                    'owner_mode': 'price_level_opportunity', 'allow_ownership_takeover': True}
        hass.services.async_call.reset_mock()
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        hass.services.async_call.assert_not_awaited()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_live_smart_solar_intent_cannot_be_evicted_by_price(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a', 'dynamic_mode': 'solar_surplus',
                    'owner_mode': 'smart_schedule_solar_surplus', 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
        actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
            allowed=True, source='solar_surplus', hass=hass)
        incoming = {**outgoing, 'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                    'allow_ownership_takeover': True}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='price_level', reason='', source='price_level_opportunity')
        hass.services.async_call.reset_mock()
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert not runtime.get('pending_stop')
        hass.services.async_call.assert_not_awaited()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('outgoing_owner', ['solar_surplus', 'smart_schedule_solar_surplus'])
def test_idle_solar_monitor_yields_without_gratuitous_stop(monkeypatch, outgoing_owner):
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                    'dynamic_mode': 'solar_surplus', 'owner_mode': outgoing_owner, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        smart_state = None
        if outgoing_owner.startswith('smart_schedule'):
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            smart_state = executor.get_state('shared_ev_profile_a')
            smart_state.is_charging = True
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
            ev_planner._bind_shared_executor_runtime(executor, smart_state, 'shared_ev_profile_a', 'smart_schedule')
            hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
            actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
                allowed=False, source='waiting', hass=hass)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert runtime['current_amps'] == 0
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease',
                            AsyncMock(return_value=SimpleNamespace(fresh=True, charging=False)))
        monkeypatch.setattr(actions, '_shared_opportunity_revalidate', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'controlled')))
        incoming = {**outgoing, 'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                    'allow_ownership_takeover': True, '_opportunity_generation': 'candidate'}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='price_level', reason='', source='price_level_opportunity')
        hass.services.async_call.reset_mock()
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        if smart_state is not None:
            assert not smart_state.is_charging
        assert not any(c.args[:2] == ('switch', 'turn_off') for c in hass.services.async_call.await_args_list)
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_adopted_solar_can_fence_price_runtime(monkeypatch):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params
    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        outgoing = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                    'dynamic_mode': 'battery_target', 'owner_mode': 'price_level_opportunity',
                    'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, outgoing)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        data['optimization_coordinator'] = SimpleNamespace(_enabled=True)
        monkeypatch.setattr(actions, '_shared_opportunity_revalidate', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_shared_opportunity_handover_adopted', lambda *a: True)
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        incoming = {**outgoing, 'dynamic_mode': 'solar_surplus', 'owner_mode': 'solar_surplus',
                    'allow_ownership_takeover': True, '_opportunity_generation': 'adopted'}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='solar_surplus', reason='', source='solar_surplus')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert runtime.get('pending_stop')
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'evac'])
@pytest.mark.parametrize('live_gate,expected_amps', [
    ('clear', 16), ('limited_headroom', 8), ('demand', 0), ('site_full', 0),
    ('selector_changed', 0),
    ('slot_before_selection', 16), ('new_selection_episode', 0),
])
def test_time_critical_adopted_above_cap_still_obeys_live_limits(
    monkeypatch, backend, live_gate, expected_amps,
):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import FakeEvac

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        hass.states.async_all = lambda: []
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        controller = FakeEvac()
        if backend == 'evac':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)

        profile = 'shared_ev_profile_a'
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        stamps = [now + timedelta(minutes=5 * i) for i in range(8)]
        shifted_clock = live_gate in ('slot_before_selection', 'new_selection_episode')
        changed = now + timedelta(minutes=3) if shifted_clock else now - timedelta(minutes=1)
        inputs_at = now + timedelta(minutes=4) if shifted_clock else now
        hass.states.get('sensor.connected_vehicle').last_changed = changed
        monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
        monkeypatch.setattr(actions.dt_util, 'UTC', timezone.utc, raising=False)
        monkeypatch.setattr(actions.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
        monkeypatch.setattr(actions.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
        monkeypatch.setattr(ev_planner, '_ha_local_now_naive', lambda: now.replace(tzinfo=None))
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        data['amber_coordinator'] = SimpleNamespace(data={'current': [{'channelType': 'general', 'perKwh': 60}]})
        hass.states.get('switch.shared_ev').state = 'off'
        grid_w = {'limited_headroom': 10500, 'site_full': 12500}.get(live_gate, 0)
        live = dict(load_power=grid_w, grid_power=grid_w, solar_power=0, battery_power=0, battery_soc=100)
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=live))

        executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
        settings = executor.get_settings(profile)
        settings.enabled, settings.target_soc = True, 15
        settings.priority = ev_planner.ChargingPriority.TIME_CRITICAL
        settings.max_grid_price_cents = 15
        settings.min_charge_amps, settings.max_charge_amps = 6, 16
        settings.voltage, settings.phases = 230, 1
        executor._get_vehicle_soc = AsyncMock(return_value=14)
        executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
        state = executor.get_state(profile)
        stored_kwh = 3.68 / 12
        draft = ev_planner.ChargingPlan(profile, 14, 15, stamps[2].isoformat(), stored_kwh,
                                       priority='time_critical')
        state.current_plan, state.last_plan_update = draft, now.replace(tzinfo=None)

        battery = importlib.import_module('power_sync.optimization.battery_optimizer')
        prices = [.60] * 8
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _ev_integration_enabled=True,
            _config=SimpleNamespace(interval_minutes=5, max_grid_import_w=12500),
            _last_display_import_prices=prices, _last_planned_ev_load_forecast_w=None,
            _last_effective_ev_load_forecast_w=None)
        monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
        [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, stamps, retail_import_prices=prices, priced_slots=[True] * 8,
        )
        assert intent.smart_optimizer_only_slots[1] and intent.allow_grid[1]
        solver = battery.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_discharge_w=0)
        result = solver.optimize(import_prices=prices, export_prices=[0.] * 8,
            solar_forecast=[0.] * 8, load_forecast=[0.] * 8, current_soc=1.,
            allow_battery_export=False, allow_grid_charge=False, ev_plan=intent, schedule_timestamps=stamps)
        assert result.feasible and not result.degraded and result.solver_used == 'highs'
        assert result.ev_source_by_vehicle_w[profile]['grid'][1] == pytest.approx(3680.)
        result.schedule.last_updated = now
        coordinator._current_schedule = result.schedule
        coordinator._get_current_action = lambda: result.schedule.actions[1]
        coordinator._pending_ev_charge_plan = (intent,)
        _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result, inputs_at=inputs_at)
        assert coordinator._adopted_smart_handover[profile]['inputs_at'] == inputs_at
        data['optimization_coordinator'] = coordinator
        now = stamps[1]
        adopted = executor.get_execution_plan(profile, state)
        assert adopted is not draft and adopted.windows[0].price_cents_kwh == 60
        if live_gate == 'demand':
            data['demand_charge_coordinator'] = SimpleNamespace(enabled=True, _is_in_peak_period=lambda _: True)
        if live_gate in ('selector_changed', 'new_selection_episode'):
            # Even the same selected name cannot revive an earlier episode.
            hass.states.get('sensor.connected_vehicle').last_changed = (
                inputs_at - timedelta(seconds=1) if shifted_clock else now
            )
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        await executor._evaluate_vehicle(profile, settings, live, 60)

        calls = hass.services.async_call.await_args_list
        amps = [request.args[2]['value'] for request in calls if request.args[:2] == ('number', 'set_value')]
        starts = [request for request in calls if request.args[:2] == ('switch', 'turn_on')]
        if backend == 'evac':
            assert not amps and not starts
            amps = [request.args[0] for request in controller.set_charging_amps.await_args_list]
            starts = controller.start_charging.await_args_list
        assert amps == ([expected_amps] if expected_amps else [])
        assert len(starts) == bool(expected_amps)
        assert state.is_charging is bool(expected_amps)

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def _adopt_solved_smart_overlap(monkeypatch, hass, entry, *, battery_only=False, solar_only=False,
                               slot_kw=2., draft_factory=None, input_offset=None, trial_pv_kw=0.,
                               grid_only=False):
    import importlib
    from test_ev_load_profile_bucketing import _extract_coordinator_method

    profile = 'shared_ev_profile_a'
    now = datetime.now(timezone.utc).replace(microsecond=0)
    begin = now - timedelta(minutes=5)
    stamps = [begin, now, now + timedelta(minutes=5)]
    inputs_at = begin + input_offset if input_offset is not None else begin
    changed = inputs_at - timedelta(seconds=1)
    hass.states.get('sensor.connected_vehicle').last_changed = changed
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now, raising=False)
    monkeypatch.setattr(actions.dt_util, 'UTC', timezone.utc, raising=False)
    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
    draft = (draft_factory(profile, now) if draft_factory else
             ev_planner.ChargingPlan(profile, 14, 15, stamps[2].isoformat(), slot_kw / 12))
    smart = battery.EVChargePlan(profile, (0., slot_kw, 0.), slot_kw / 12, charge_efficiency=1.,
        min_power_kw=min(1.38, slot_kw), deadline_requirements=((1, slot_kw / 12),),
        allow_grid=(False,) * 3 if solar_only else (), allow_battery=(False, battery_only, False),
        window_source=('', 'solar_surplus', '') if solar_only else ('', 'grid_cheapest', '') if grid_only else (),
        allow_solar=(False,) * 3 if grid_only else (),
        smart_optimizer_only_slots=(False, True, False))
    opportunity = battery.EVChargePlan(profile, (0., 2., 0.), 0., charge_efficiency=1.,
        min_power_kw=1.38, optional_capacity_kwh=1., optional_value_per_ac_kwh=.05,
        allow_battery=(False,) * 3)
    plan = smart if battery_only or solar_only or grid_only else ev_load.merge_deadline_opportunity(smart, opportunity)
    optimizer = battery.BatteryOptimizer(interval_minutes=5, horizon_hours=1,
        max_charge_w=0, max_discharge_w=4000 if battery_only else 620 if grid_only else 0)
    imports = [.16] * 3 if grid_only else [.05, .25, .05] if battery_only else [.25, .16, .25]
    result = optimizer.optimize(import_prices=imports, export_prices=[0.] * 3,
        solar_forecast=[0., slot_kw if solar_only else trial_pv_kw if battery_only or grid_only else .5, 0.],
        load_forecast=[.62] * 3 if grid_only else [0.] * 3,
        current_soc=.7, ev_plan=plan,
        schedule_timestamps=stamps, allow_grid_charge=False, allow_battery_export=False,
        disable_idle=battery_only, cost_neutral_earnings_cap=1. if grid_only else None,
        cost_neutral_slots=[True] * 3 if grid_only else None)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    if not (battery_only or solar_only or grid_only):
        assert result.ev_smart_overlap_slots == {profile: [False, True, False]}
    result.schedule.last_updated = begin
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
        _config=SimpleNamespace(interval_minutes=5, max_discharge_w=4000, backup_reserve=.2),
        _current_schedule=result.schedule,
        _get_current_action=lambda: result.schedule.actions[1], _pending_ev_charge_plan=[plan],
        _pending_smart_plan_refs={profile: draft}, _last_display_import_prices=imports,
        _pending_smart_selector=(profile, 'sensor.connected_vehicle', changed),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    _extract_coordinator_method('_adopt_solved_ev_series')(
        coordinator, result, inputs_at=inputs_at, settlement_import_prices=imports,
    )
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner=SimpleNamespace())
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, '_auto_schedule_executor', executor)
    adopted = coordinator._adopted_smart_handover[profile]
    assert adopted['optimizer_only_starts'] == frozenset({now})
    return coordinator, adopted, now


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_accepted_smart_forecast_zero_holds_only_the_same_running_session(monkeypatch, backend):
    from dataclasses import replace
    from test_ev_load_profile_bucketing import _extract_coordinator_method
    from test_shared_pause_evac_behavior import setup

    hass, entry, _, physical, params, runtime, lease = setup(backend)
    profile = 'shared_ev_profile_a'
    params.update(owner_mode='smart_schedule', sigenergy_charger_type='evac')
    runtime.update(session_id='current', current_amps=8, charging_started=True, ownership=lease)
    lease.update(owner_mode='smart_schedule', session_id='current')
    entry.options = {**entry.options, 'electricity_provider': 'amber',
                     'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    supplied = hass.states.get
    hass.states.get = lambda key: supplied(key) if key != 'sensor.tank_soc' else SimpleNamespace(state='14')
    data = hass.data['power_sync'][entry.entry_id]
    monkeypatch.setattr(actions, '_price_source_meter', lambda *args: 1.8)
    monkeypatch.setattr(actions, '_running_charger_confirms_availability', lambda *args: True)
    monkeypatch.setattr(actions, '_optimizer_planned_battery_charge_kw', lambda *args: 0.)
    try:
        opt, positive, slot = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=2., grid_only=True)
        executor = ev_planner._auto_schedule_executor
        executor._settings[profile] = ev_planner.AutoScheduleSettings(
            enabled=True, vehicle_id=profile, target_soc=50, max_grid_price_cents=35.,
        )
        executor.planner._is_grid_charging_blocked_at = lambda now: False
        include_slot = dt = slot + timedelta(seconds=60)
        monkeypatch.setattr(actions.dt_util, 'now', lambda: dt)
        monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: dt)
        data['amber_coordinator'] = SimpleNamespace(data={'current': [dict(
            type='CurrentInterval', channelType='general', estimate=False,
            startTime=slot.isoformat(), endTime=(slot + timedelta(minutes=5)).isoformat(), duration=5, perKwh=27.91,
        )]})
        end = slot + timedelta(minutes=5)
        scope = actions._running_paid_smart_continuity_scope(hass, entry, physical, slot, end, 27.91)
        assert scope
        proof = (scope, physical, slot, end, 27.91)
        positive['paid_minimum_continuation'] = proof
        candidate = {**params, 'reserve_battery_charge': True, 'no_grid_import': False,
                     '_smart_handover_source': 'grid_cheapest', '_smart_handover_plan_id': id(positive['plan'])}
        assert actions._smart_paid_grid_share(hass, entry, physical, candidate) == pytest.approx((2., 0., 0.)), (
            actions._optimizer_ev_slot(hass, entry, physical, candidate), positive['sources_by_slot'])
        assert actions._smart_paid_grid_share(hass, entry, physical, candidate, starting=True) == (0., 0., 0.)
        assert not actions._paid_smart_start_tariff_current(hass, entry, physical, data, candidate)
        lease['session_id'] = 'replacement'
        assert actions._smart_paid_grid_share(hass, entry, physical, candidate) == (0., 0., 0.)
        lease['session_id'] = runtime['session_id']
        del positive['paid_minimum_continuation']
        intent = opt._pending_ev_charge_plan[0]
        draft = executor.get_state(profile).current_plan
        draft.target_time = (slot + timedelta(minutes=10)).isoformat()
        executor.get_state(profile).is_charging = True
        opt._ev_integration_enabled = True
        data['dynamic_ev_state'] = {physical: runtime}
        dt = slot + timedelta(seconds=210)
        build = _extract_coordinator_method('_build_ev_charge_plan')
        monkeypatch.setattr(build.__globals__['dt_util'], 'parse_datetime', datetime.fromisoformat, raising=False)
        monkeypatch.setattr(build.__globals__['dt_util'], 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
        stamps = [slot + i * timedelta(minutes=5) for i in range(3)]
        [eligible] = build(opt, stamps, retail_import_prices=[.2791, .25, .29], priced_slots=[True] * 3)
        assert eligible.smart_paid_continuity
        assert opt._pending_smart_paid_continuity[profile] == proof
        [over_cap] = build(opt, stamps, retail_import_prices=[.60, .25, .29], priced_slots=[True] * 3)
        assert not over_cap.smart_paid_continuity
        dt = include_slot
        opt._pending_ev_charge_plan = [replace(intent, allow_grid=(False, True, False))]
        adopt = _extract_coordinator_method('_adopt_solved_ev_series')
        zero = SimpleNamespace(feasible=True, solver_used='highs', degraded=False,
            schedule=opt._current_schedule, ev_charge_by_vehicle_w={profile: [0.] * 3},
            ev_source_by_vehicle_w={profile: {source: [0.] * 3 for source in ('grid', 'solar', 'battery')}})
        adopt(opt, zero, inputs_at=slot, settlement_import_prices=[.2968] * 3)
        live = dict(solar_power=0., grid_power=1800., battery_power=0., load_power=1800., battery_soc=50.)
        hold = actions._shared_smart_reprice_hold
        assert positive['running_paid_budgets'] and opt._adopted_smart_handover[profile]['running_paid_budgets']
        assert hold(hass, entry, physical, runtime, live, 5.)
        assert not hold(hass, entry, physical, runtime, live, 1.)
        dt = slot + timedelta(seconds=91)
        assert not hold(hass, entry, physical, runtime, live, 5.)
        dt = include_slot
        adopt(opt, zero, inputs_at=slot, settlement_import_prices=[.2791] * 3)
        assert not hold(hass, entry, physical, runtime, live, 5.)
        runtime['session_id'] = lease['session_id'] = 'replacement'
        adopt(opt, zero, inputs_at=slot, settlement_import_prices=[.2968] * 3)
        assert not hold(hass, entry, physical, runtime, live, 5.)
        hass.services.async_call.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('after_start', [
    'supply', 'mains_full', 'battery_masks_grid', 'cap_lost', 'plan_lost',
    'adoption_replaced_during_read', 'lease_replaced_during_read', 'slot_exit',
    'manual_battery_during_release', 'disable_idle', 'disable_idle_running',
])
def test_cost_neutral_grid_only_shared_slot_does_not_use_battery(opt_module, sigenergy_module, monkeypatch, backend, after_start):
    import ast
    from importlib import import_module
    from pathlib import Path

    from test_battery_export_allowed_slots import _FakeBattery, _FakeEnergyCoordinator, _execution_coordinator

    monkeypatch.setitem(sys.modules, 'power_sync.const', _ACTION_CONST)
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.delitem(sys.modules, 'power_sync.optimization.battery_optimizer')
    monkeypatch.delitem(sys.modules, 'power_sync.optimization.schedule_reader')
    hass, entry, charger, incoming = _idle_shared_smart_site(monkeypatch, backend)
    profile = incoming['vehicle_id']
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    adopted_site, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, slot_kw=3.68, grid_only=True)
    inverter = _FakeBattery(backup_reserve=20)
    energy = _FakeEnergyCoordinator()
    sigen = sigenergy_module.SigenergyController(host='inverter.invalid')
    discharge_cap, ems_mode = sigen.REG_ESS_MAX_DISCHARGE_LIMIT, sigen.REG_REMOTE_EMS_CONTROL_MODE
    regs = {sigen.REG_REMOTE_EMS_ENABLE: [1], ems_mode: [sigen.REMOTE_EMS_MODE_STANDBY],
            discharge_cap: sigen._from_unsigned32(5000)}
    inverter_writes = []

    async def register_write(address, values, *, authorized=None):
        assert authorized is not None
        if not authorized():
            return False
        inverter_writes.append((address, values))
        regs[address] = values
        return True

    async def register_read(address, count):
        return regs.get(address)

    sigen.connect = AsyncMock(return_value=True)
    sigen._write_holding_registers = register_write
    sigen._read_holding_registers = register_read
    path = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/coordinator.py'
    tree = ast.parse(path.read_text())
    adapter = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'SigenergyEnergyCoordinator')
    methods = {'set_no_discharge_mode', 'read_ev_no_discharge_mode',
               'apply_grid_only_ev_hold', 'release_grid_only_ev_hold'}
    for node in adapter.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in methods:
            namespace = {}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec',
                         flags=__import__('__future__').annotations.compiler_flag), namespace)
            setattr(energy, node.name, namespace[node.name].__get__(energy))
    setattr(energy, '_controller', sigen)
    coordinator = _execution_coordinator(opt_module, inverter, soc=.7)
    coordinator.__dict__.update({key: val for key, val in vars(adopted_site).items() if key != '_config'})
    coordinator._config.interval_minutes = 5
    coordinator._config.disable_idle_enabled = False
    coordinator.battery_system = 'sigenergy'
    coordinator.energy_coordinator = energy
    coordinator._entry, coordinator.entry_id = entry, entry.entry_id
    coordinator._last_executed_action = None
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    row = coordinator._get_current_action()
    assert coordinator._last_ev_source_by_vehicle_w[profile]['grid'][1] == pytest.approx(3680.)
    assert coordinator._last_ev_source_by_vehicle_w[profile]['battery'][1] == 0.
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now + timedelta(seconds=1))
    initial = dict(grid_power=620., battery_power=0., solar_power=0., load_power=620., battery_soc=70.)
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=initial))
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    incoming.update(_smart_handover_plan_id=id(adopted['plan']), _optimizer_smart_start=True,
                    _smart_handover_source=adopted['sources_by_slot'][1], max_grid_import_kw=5.)
    if backend == 'sigenergy':
        charger._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]

    async def run():
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert not hass.services.async_call.await_count and not charger.start_charging.await_count
        if after_start == 'disable_idle':
            coordinator._config.disable_idle_enabled = True
            await coordinator._execute_optimizer_action(row)
            assert not inverter_writes and coordinator._last_executed_action != 'idle'
            assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
            assert not hass.services.async_call.await_count and not charger.start_charging.await_count
            return
        await coordinator._execute_optimizer_action(row)
        assert coordinator._last_executed_action == 'idle', row
        assert (ems_mode, [sigen.REMOTE_EMS_MODE_SELF_CONSUMPTION]) in inverter_writes
        assert inverter_writes[-1] == (discharge_cap, [0, 0])
        regs[discharge_cap] = sigen._from_unsigned32(1000)
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert not hass.services.async_call.await_count and not charger.start_charging.await_count
        regs[discharge_cap] = [0, 0]
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        state = actions._dynamic_ev_state[entry.entry_id][physical]
        original_lease = ownership.get_ev_ownership(hass, entry, physical)[1]
        assert state['current_amps'] == 16
        assert coordinator._last_executed_action == 'idle'
        if backend == 'generic':
            assert [(request.args[1], request.args[2]) for request in hass.services.async_call.await_args_list
                    if request.args[:2] in (('switch', 'turn_on'), ('number', 'set_value'))] == [
                ('set_value', {'entity_id': 'number.shared_ev_amps', 'value': 16}),
                ('turn_on', {'entity_id': 'switch.shared_ev'}),
            ]
            hass.states.get('switch.shared_ev').state = 'on'
        else:
            charger.set_charging_amps.assert_awaited_once_with(16)
            charger.start_charging.assert_awaited_once()
            # Test the established-session current controller separately from
            # receipt promotion, which has its own matched meter tests.
            state.pop('_shared_start_waiting', None)
            state['charging_started'] = True

        # Same EV draw, but unexpected battery output can mask the lack of grid
        # capacity. The plan's zero battery allocation proves nothing here.
        grid, battery = {'mains_full': (6200., 0.), 'battery_masks_grid': (500., 3800.)}.get(after_start, (4300., 0.))
        if after_start == 'cap_lost':
            regs[discharge_cap] = sigen._from_unsigned32(1000)
        if after_start == 'disable_idle_running':
            # Eligibility is lost even before the hardware cap disappears.
            coordinator._config.disable_idle_enabled = True
            assert regs[discharge_cap] == [0, 0]
        if after_start == 'plan_lost':
            coordinator._adopted_smart_handover = {}
            coordinator._last_ev_charge_by_vehicle_w = None
        replacement = None
        if after_start in ('adoption_replaced_during_read', 'lease_replaced_during_read'):
            async def replan_read(address, count):
                nonlocal replacement
                if address == discharge_cap:
                    if after_start == 'adoption_replaced_during_read':
                        coordinator._adopted_smart_handover = {profile: dict(adopted)}
                    else:
                        replacement = ownership.claim_ev_ownership(
                            hass, entry, physical, owner_mode='smart_schedule',
                            session_id='new-session', extra={'active_profile_id': profile},
                        )
                return await register_read(address, count)
            sigen._read_holding_registers = replan_read
        if after_start in ('slot_exit', 'manual_battery_during_release'):
            following = coordinator._current_schedule.actions[2]
            coordinator._get_current_action = lambda: following
            monkeypatch.setattr(actions.dt_util, 'now', lambda: following.timestamp)
            inverter_writes.clear()
            # Cap release must wait for the old physical session to go idle.
            await coordinator._execute_optimizer_action(following)
            assert not inverter_writes and regs[discharge_cap] == [0, 0]
        live = dict(grid_power=grid, battery_power=battery, solar_power=0.,
                    load_power=grid + battery, battery_soc=70., ev_power=3680.)
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        if after_start == 'mains_full':
            assert state['current_amps'] == 10
            if backend == 'generic':
                assert hass.services.async_call.await_args.args[:3] == (
                    'number', 'set_value', {'entity_id': 'number.shared_ev_amps', 'value': 10},
                )
            else:
                assert charger.set_charging_amps.await_args_list == [call(16), call(10)]
        elif after_start == 'supply':
            assert state['current_amps'] == 16 and not state.get('pending_stop')
        elif after_start == 'lease_replaced_during_read':
            assert replacement is not None and replacement is not original_lease
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
            assert state['current_amps'] == 16 and not state.get('pending_stop')
            assert not any(req.args[:2] == ('switch', 'turn_off') for req in hass.services.async_call.await_args_list)
            charger.stop_charging.assert_not_awaited()
            sigen._read_holding_registers = register_read
            following = coordinator._current_schedule.actions[2]
            coordinator._get_current_action = lambda: following
            inverter_writes.clear()
            await coordinator._execute_optimizer_action(following)
            assert inverter_writes == [(discharge_cap, sigen._from_unsigned32(5000))]
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
        elif backend == 'generic':
            assert any(req.args[:2] == ('switch', 'turn_off') for req in hass.services.async_call.await_args_list)
        else:
            charger.stop_charging.assert_awaited_once()

        if after_start in ('cap_lost', 'battery_masks_grid', 'plan_lost', 'adoption_replaced_during_read',
                           'slot_exit', 'manual_battery_during_release', 'disable_idle_running'):
            assert state['pending_stop']['lease'] is original_lease
        if after_start == 'disable_idle_running':
            assert coordinator._current_schedule is adopted_site._current_schedule
            assert regs[discharge_cap] == [0, 0]
        if after_start in ('slot_exit', 'manual_battery_during_release'):
            await coordinator._execute_optimizer_action(following)
            assert not inverter_writes  # A Stop request is not proof of physical idle.
            reconciler = import_module('power_sync.automations.external_session_reconciler')

            idle_at = state['pending_stop']['dispatch_at'] + timedelta(seconds=1)

            class ObservedClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return idle_at if tz else idle_at.replace(tzinfo=None)

            monkeypatch.setattr(reconciler, 'datetime', ObservedClock)
            # Keep the timestamp's type consistent with the clock shim used by
            # the shared stop readback's isinstance checks.
            pending = state['pending_stop']
            pending['dispatch_at'] = ObservedClock.fromtimestamp(pending['dispatch_at'].timestamp(), timezone.utc)
            idle_at = ObservedClock.fromtimestamp(idle_at.timestamp(), timezone.utc)
            charger._read_input_registers.return_value = [2] + [0] * 11
            if backend == 'generic':
                hass.states.get('switch.shared_ev').state = 'off'
                original_get = hass.states.get
                observed = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
                                           last_reported=idle_at)
                hass.states.get = lambda entity: observed if entity == 'sensor.shared_ev_power' else original_get(entity)
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert not state.get('pending_stop') and state['current_amps'] == 0
            if after_start == 'manual_battery_during_release':
                manual = {}
                coordinator._force_state_getter = lambda: manual

                async def manual_read(address, count):
                    value = await register_read(address, count)
                    if address == discharge_cap:
                        manual.update(active=True, type='charge', source='user')
                        regs[ems_mode] = [sigen.REMOTE_EMS_MODE_CHARGE_GRID]
                        regs[discharge_cap] = sigen._from_unsigned32(2300)
                    return value
                sigen._read_holding_registers = manual_read
                await coordinator._execute_optimizer_action(following)
                assert not inverter_writes and regs[discharge_cap] == sigen._from_unsigned32(2300)
                assert regs[ems_mode] == [sigen.REMOTE_EMS_MODE_CHARGE_GRID]
            else:
                await coordinator._execute_optimizer_action(following)
                assert inverter_writes == [(discharge_cap, sigen._from_unsigned32(5000))]
                assert not coordinator._idle_no_discharge_active and not coordinator._grid_only_ev_cap_active

    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


def test_smart_input_clock_preserves_tariffs_and_does_not_extend_expired_rows(monkeypatch):
    from test_ev_load_profile_bucketing import _extract_coordinator_method

    hass, entry = _Hass(profile_a_soc='14'), _Entry()
    profile = 'shared_ev_profile_a'
    coordinator, adopted, now = _adopt_solved_smart_overlap(
        monkeypatch, hass, entry, input_offset=timedelta(minutes=4),
    )
    executor = ev_planner.get_auto_schedule_executor()
    state = executor.get_state(profile)
    solver_clock = adopted['inputs_at']
    schedule = coordinator._current_schedule
    assert schedule.last_updated == schedule.actions[0].timestamp == now - timedelta(minutes=5)
    assert schedule.last_updated < adopted['selector_changed'] < solver_clock < now
    actual_current_action = _extract_coordinator_method('_get_current_action')
    coordinator._get_current_action = lambda: actual_current_action(coordinator)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
    params = dict(owner_mode='smart_schedule', active_logical_vehicle_id=profile,
                  shared_loadpoint_binding=True, _smart_handover_plan_id=id(adopted['plan']),
                  _smart_handover_source=adopted['sources_by_slot'][1])

    # Paid grid receives only the accepted mixed-source allocation for row 1.
    assert actions._smart_paid_grid_share(hass, entry, profile, params, starting=True) == pytest.approx((1.5, .5, 0.))
    hass.states.get('sensor.connected_vehicle').last_changed = solver_clock
    params.pop('_smart_paid_grid_share')
    assert actions._smart_paid_grid_share(hass, entry, profile, params, starting=True) is None
    hass.states.get('sensor.connected_vehicle').last_changed = adopted['selector_changed']

    # The old cutoff is past, but the snapshot is still fresh. Use the
    # current (zero-power) row, never the preceding positive row.
    now = schedule.actions[2].timestamp + timedelta(seconds=1)
    assert executor.get_execution_plan(profile, state) is adopted['plan']
    assert actions._optimizer_ev_slot(hass, entry, profile, params)[2:] == (2, 0.)
    assert actions._optimizer_ev_slot(hass, entry, profile, {'owner_mode': 'solar_surplus'}) is None

    now = solver_clock + timedelta(minutes=10, seconds=1)
    assert coordinator._get_current_action() is schedule.actions[2]
    assert executor.get_execution_plan(profile, state) is state.current_plan
    assert actions._optimizer_ev_slot(hass, entry, profile, params) is None

    now = schedule.actions[0].timestamp - timedelta(seconds=30)
    adopted['inputs_at'] = now
    assert coordinator._get_current_action() is schedule.actions[0]
    assert actions._optimizer_ev_slot(hass, entry, profile, params) is None


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('outcome', ['settle', 'withdrawn', 'zero_at_start', 'active_step', 'active_expired_no_site',
                                    'active_above_plan', 'active_above_plan_no_pv', 'active_above_plan_zero',
                                    'active_above_plan_visible', 'active_above_plan_expired',
                                    'battery_bound_pv', 'grid_fed_battery', 'reserved_battery', 'parallel_grid_method',
                                    'partial_battery_direct', 'partial_battery_grid_based', 'partial_battery_grid_fed',
                                    'redirect_rollover', 'redirect_reserved', 'redirect_smaller', 'redirect_before_limit',
                                    'redirect_battery_share_changed'])
def test_smart_solar_load_trial_uses_same_session_without_opening_export(monkeypatch, backend, outcome):
    from homeassistant.helpers import entity_registry
    from power_sync import ev_load
    from power_sync.automations.live_status import coordinator_data_to_ev_live_status
    from power_sync.solar_ev_headroom import SolarEVHeadroom
    from test_shared_pause_evac_behavior import FakeEvac, setup


    hass, entry, _, physical, params, runtime, lease = setup(backend)
    profile = 'shared_ev_profile_a'
    meter_name = 'sensor.shared_ev_power'
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc',
                     'generic_charger_power_entity': meter_name}
    above_plan = outcome.startswith('active_above_plan')
    coordinator, adopted, _ = _adopt_solved_smart_overlap(
        monkeypatch, hass, entry, solar_only=True, slot_kw=1.61 if above_plan else 2.,
    )
    executor = ev_planner.get_auto_schedule_executor()
    executor.planner = ev_planner.ChargingPlanner(hass, entry)
    executor.get_settings(profile).enabled = True
    executor.get_state(profile).current_plan = adopted['input_plan']
    runtime.update(current_amps=0, charging_started=False, session_id='same-session')
    lease.update(owner_mode='smart_schedule_solar_surplus', session_id='same-session')
    params.update(owner_mode='smart_schedule_solar_surplus', sigenergy_charger_type='evac',
                  voltage=230, phases=1, min_charge_amps=6, max_charge_amps=16,
                  household_buffer_kw=0., notify_on_start=False, charger_power_entity=meter_name,
                  _generic_start_confirmation_timeout_seconds=0,
                  _smart_handover_source='solar_surplus', _smart_handover_plan_id=id(adopted['plan']))
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source='solar_surplus', hass=hass)
    site = SimpleNamespace(last_update_success=True, data={})
    data = hass.data['power_sync'][entry.entry_id]
    data['sigenergy_coordinator'] = site
    data['amber_coordinator'] = SimpleNamespace(data={'current': [
        {'channelType': 'general', 'perKwh': 25}, {'channelType': 'feedIn', 'perKwh': 0},
    ]})
    params['max_export_price_cents'] = 15
    clock = [datetime.now(timezone.utc)]
    class SimDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz is not None else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(actions, 'datetime', SimDatetime)
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: clock[0], raising=False)
    monkeypatch.setattr(ev_load, 'utc_now', lambda: clock[0])
    clock[0] = SimDatetime.fromtimestamp(clock[0].timestamp(), timezone.utc)
    controller = FakeEvac()
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=8.))
    meter = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'}, last_reported=clock[0])
    original_get = hass.states.get
    monkeypatch.setattr(hass.states, 'get', lambda key: meter if key == meter_name else original_get(key))
    switch, limit = hass.states.get('switch.shared_ev'), hass.states.get('number.shared_ev_amps')
    switch.state = 'off'
    registry = {'number.shared_ev_amps': SimpleNamespace(platform='sigen', unique_id='test_ac_charger_output_current')}
    monkeypatch.setattr(entity_registry, 'async_get', lambda _: SimpleNamespace(async_get=registry.get))
    writes = []

    async def generic_write(domain, service, payload, **_):
        if (domain, service) == ('number', 'set_value'):
            if payload['value'] == 8 and outcome == 'settle':
                assert not headroom.lease.get('load_settling')  # No extended full-power lease before readback.
            writes.append(payload['value'])
            limit.state, limit.last_reported = str(payload['value']), clock[0] + timedelta(microseconds=1)
        elif (domain, service) == ('switch', 'turn_on'):
            switch.state = 'on'
            meter.state, meter.last_reported = '3680', datetime.now(timezone.utc)
            clock[0] = SimDatetime.fromtimestamp(meter.last_reported.timestamp(), timezone.utc)

    hass.services.async_call.side_effect = generic_write

    def sample(ev_w, pv_w, grid_w):
        meter.state, meter.last_reported = str(ev_w), clock[0]
        site.data.update(last_update=clock[0], evac_plant_observed_at=clock[0], evac_site_observed_at=clock[0],
                         evac_power_at_site_sample=ev_w / 1000, battery_level=100.,
                         export_limit_kw=0., solar_power=pv_w / 1000, grid_power=grid_w / 1000,
                         battery_power=0., load_power=(1100 + ev_w) / 1000)

    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(
        side_effect=lambda *_: coordinator_data_to_ev_live_status(site.data) if site.data else None))
    monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(side_effect=lambda *_: float(meter.state) / 1000))

    async def abort(probe):
        assert probe['candidate'][1] is runtime
        await actions._set_vehicle_amps(hass, entry, physical, 0, params, expected_pause_lease=lease)
        return False  # Neither transport gives a fresh idle sample in this test.

    reconcile = AsyncMock(return_value=True)
    headroom = SolarEVHeadroom(identity=['site'], saved=None, persist=AsyncMock(),
        eligible=AsyncMock(return_value=False), load_eligible=AsyncMock(return_value=True),
        reconcile=reconcile, abort=abort, schedule=lambda *_: lambda: None,
        current=lambda: True, utcnow=lambda: clock[0], clock=lambda: clock[0].timestamp())
    data['solar_ev_headroom'] = headroom
    notes = []
    monkeypatch.setattr(actions, '_trace_ev_check', lambda *args, **kwargs: notes.append((args[-2:], kwargs)))

    async def tick():
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)

    async def run():
        if outcome == 'parallel_grid_method':
            data['automation_store'] = SimpleNamespace(_data={'solar_surplus_config': {
                'surplus_calculation': 'grid_based', 'household_buffer_kw': .3,
                'allow_parallel_charging': True, 'max_battery_charge_rate_kw': 10.,
                'sustained_surplus_minutes': 2,
            }})
            params.update(min_battery_soc=0, home_battery_minimum=0, min_surplus_kw=1.38)
            monkeypatch.setattr(actions.dt_util, 'now', lambda: clock[0])
            for step in range(5):
                if step:
                    clock[0] += timedelta(seconds=30)
                sample(0, 3100, 0)
                site.data.update(export_limit_kw=10., battery_level=85., battery_power=-2.)
                await tick()
                if step < 4:
                    assert not writes
                    controller.start_charging.assert_not_awaited()
            # 2 kW of assigned PV less the 0.3 kW household buffer, not a
            # second 10 kW battery reserve. The two-minute delay still applies.
            if backend == 'sigenergy':
                controller.set_charging_amps.assert_awaited_once_with(7)
                controller.start_charging.assert_awaited_once()
            else:
                assert writes == [7] and switch.state == 'on'
            return
        partial_battery = outcome.startswith('partial_battery_') or outcome == 'redirect_battery_share_changed'
        if partial_battery or outcome.startswith('redirect_') or outcome in ('battery_bound_pv', 'grid_fed_battery', 'reserved_battery'):
            params.update(surplus_calculation='direct', max_battery_charge_kw=4.,
                          sustained_surplus_minutes=0, min_surplus_kw=1.38)
            sample(0, 3100, 1200 if outcome == 'grid_fed_battery' else 0)
            site.data.update(export_limit_kw=10., battery_level=80.,
                             battery_power=-3.2 if outcome == 'grid_fed_battery' else -2.)
            row = coordinator._get_current_action()
            if partial_battery:
                grid_fed = outcome == 'partial_battery_grid_fed'
                sample(0, 3100 if grid_fed else 5100, 1000 if grid_fed else 0)
                site.data.update(export_limit_kw=10., battery_level=80., battery_power=-3. if grid_fed else -4.)
                row.battery_charge_w = 693.4
                params.update(household_buffer_kw=.3, allow_parallel_charging=True, max_battery_charge_rate_kw=10.)
                if outcome == 'partial_battery_grid_based':
                    params['surplus_calculation'] = 'grid_based'
            if outcome == 'reserved_battery':
                row.battery_charge_w = 2000.
            live = coordinator_data_to_ev_live_status(site.data)
            assert actions._calculate_solar_surplus(live, 0., params) == 0.
            if outcome.startswith('redirect_'):
                # Dynamic sessions do not retain the original Start-only fields.
                params.pop('_smart_handover_source')
                params.pop('_smart_handover_plan_id')
                await tick()  # Arm the sustained-surplus timer.
                changed = []

                def change_grant():
                    changed.append(True)
                    if outcome == 'redirect_rollover':
                        next_row = coordinator._current_schedule.actions[2]
                        monkeypatch.setattr(actions.dt_util, 'now', lambda: next_row.timestamp)
                        coordinator._get_current_action = lambda: next_row
                        assert actions._optimizer_planned_ev_charge_kw(hass, entry, physical, params) == 0.
                    elif outcome == 'redirect_smaller':
                        coordinator._last_ev_charge_by_vehicle_w[profile][1] = 1500.
                        coordinator._last_ev_source_by_vehicle_w[profile]['solar'][1] = 1500.
                    elif outcome == 'redirect_battery_share_changed':
                        row.battery_charge_w = 800.
                    else:
                        row.battery_charge_w = 2000.

                async def check_complete(*_):
                    change_grant()
                    return False

                async def native_limit(amps):
                    assert await controller.set_amps(amps)
                    change_grant()
                    return True

                async def generic_limit(domain, service, payload, **kw):
                    await generic_write(domain, service, payload, **kw)
                    if (domain, service) == ('number', 'set_value'):
                        change_grant()

                if outcome == 'redirect_before_limit':
                    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', check_complete)
                else:
                    controller.set_charging_amps.side_effect = native_limit
                    hass.services.async_call.side_effect = generic_limit
                await tick()
                assert changed == [True]
                controller.start_charging.assert_not_awaited()
                assert switch.state == 'off'
                if outcome == 'redirect_before_limit':
                    controller.set_charging_amps.assert_not_awaited()
                    assert not writes
                return
            if outcome == 'battery_bound_pv':
                # Same controller and accepted solve with the pre-port calculation.
                with monkeypatch.context() as baseline:
                    baseline.setattr(actions, '_smart_solar_redirect_scope', lambda *_: None)
                    await tick()
                    await tick()
                    assert runtime['current_amps'] == 0 and not writes
                    controller.start_charging.assert_not_awaited()
            await tick()
            await tick()
            if outcome in ('battery_bound_pv', 'partial_battery_direct', 'partial_battery_grid_based'):
                assert runtime['current_amps'] == 8, (runtime.get('reason'), runtime.get('high_surplus_start'), notes)
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
                if partial_battery and backend == 'sigenergy':
                    controller.set_charging_amps.assert_awaited_once_with(8)
                    controller.start_charging.assert_awaited_once()
                elif partial_battery:
                    assert writes == [8] and switch.state == 'on'
            else:
                assert runtime['current_amps'] == 0
                assert not writes
                controller.start_charging.assert_not_awaited()
            return
        if outcome.startswith('active_'):
            runtime.update(current_amps=7, target_amps=7, charging_started=True)
            switch.state, limit.state, limit.last_reported = 'on', '7', clock[0]
            sample(1610, 2710, 0)
            if outcome == 'active_above_plan_visible':
                sample(1610, 4090, -1380)
                site.data['export_limit_kw'] = 10.
                await tick()
                assert runtime['current_amps'] == 13
                assert '_zero_export_active_retest' not in runtime
                assert runtime['session_id'] == 'same-session'
                return
            await tick()
            assert runtime['current_amps'] == 8
            assert runtime['_zero_export_active_retest']['amps'] == 7
            assert headroom.lease is None
            if outcome in ('active_expired_no_site', 'active_above_plan_expired'):
                site.data.clear()
                runtime['_zero_export_active_retest']['deadline'] = actions.time.monotonic() - 1
                await tick()
                assert actions.is_shared_stop_fenced(hass, entry, physical)
                if backend == 'sigenergy':
                    controller.stop_charging.assert_awaited_once()
                    controller.start_charging.assert_not_awaited()
                else:
                    assert writes == [8]
                    assert ('switch', 'turn_off') in [c.args[:2] for c in hass.services.async_call.await_args_list]
                return
            clock[0] += timedelta(seconds=16)
            if outcome == 'active_above_plan_zero':
                coordinator._last_ev_charge_by_vehicle_w[profile][1] = 0.
            sample(1840, 2710 if outcome == 'active_above_plan_no_pv' else 2940,
                   230 if outcome == 'active_above_plan_no_pv' else 0)
            await tick()
            if outcome == 'active_above_plan_zero':
                assert actions.is_shared_stop_fenced(hass, entry, physical)
                return
            if outcome == 'active_above_plan_no_pv':
                assert runtime['current_amps'] == 7
                assert '_zero_export_active_retest' not in runtime
                return
            if outcome == 'active_above_plan':
                assert runtime['current_amps'] == 8
                assert '_zero_export_active_retest' not in runtime
                clock[0] += timedelta(seconds=5)
                sample(1840, 2940, 0)
                await tick()
                assert runtime['current_amps'] == 9  # Only the next independently bounded step.
                assert runtime['_zero_export_active_retest']['amps'] == 8
                assert runtime['session_id'] == 'same-session'
                return
            assert '_zero_export_active_retest' not in runtime
            assert runtime['current_amps'] == 8
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
            if backend == 'sigenergy':
                controller.set_charging_amps.assert_awaited_once_with(8)
                controller.start_charging.assert_not_awaited()
                controller.stop_charging.assert_not_awaited()
            else:
                assert writes == [8]
                assert not [c for c in hass.services.async_call.await_args_list if c.args[0] == 'switch']
            return
        if outcome == 'zero_at_start':
            coordinator._last_ev_charge_by_vehicle_w[profile][1] = 0.
        sample(0, 1100, 0)
        await tick()
        if outcome == 'zero_at_start':
            assert headroom.lease is None and not writes
            controller.start_charging.assert_not_awaited()
            hass.services.async_call.assert_not_awaited()
            return
        assert headroom.lease and headroom.lease['load_only'] and not headroom.permits()
        assert runtime['current_amps'] == 16
        clock[0] += timedelta(seconds=16)
        sample(3680, 3020, 1760)
        if outcome == 'withdrawn':
            coordinator._last_ev_charge_by_vehicle_w[profile][1] = 0.
            await tick()
            assert [ev for ev, _ in notes if ev[0] == 'solar_trial'][-1] == ('solar_trial', 'smart_grant_lost')
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert not headroom.permits()
            if backend == 'sigenergy':
                controller.stop_charging.assert_awaited_once()
            else:
                assert ('switch', 'turn_off') in [c.args[:2] for c in hass.services.async_call.await_args_list]
            return
        await tick()
        assert runtime['current_amps'] == 8
        assert headroom.lease and headroom.lease['reduced_at']
        clock[0] += timedelta(seconds=16)
        sample(1840, 2940, 0)
        await tick()
        assert headroom.lease is None and not headroom.saved['pending']
        assert runtime['charging_started'] and runtime['current_amps'] == 8
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
        assert lease['session_id'] == 'same-session'
        if backend == 'sigenergy':
            assert [c.args[0] for c in controller.set_charging_amps.await_args_list] == [16, 8]
            controller.start_charging.assert_awaited_once()
            controller.stop_charging.assert_not_awaited()
        else:
            assert writes == [16, 8]
            switch_writes = [c.args[:2] for c in hass.services.async_call.await_args_list if c.args[0] == 'switch']
            assert switch_writes == [('switch', 'turn_on')]

    try:
        asyncio.run(run())
        reconcile.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.pop(entry.entry_id, None)
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('available', [True, False])
def test_smart_planner_allows_only_adopted_hidden_solar_to_reach_controller(monkeypatch, backend, available):
    from test_shared_pause_evac_behavior import setup

    hass, entry, _, physical, _, _, _ = setup(backend)
    ownership.release_ev_ownership(hass, entry, physical, command='stop', success=True)
    actions._dynamic_ev_state.pop(entry.entry_id, None)
    entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
    coordinator, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, solar_only=True)
    executor = ev_planner.get_auto_schedule_executor()
    executor.planner = ev_planner.ChargingPlanner(hass, entry)
    profile = 'shared_ev_profile_a'
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 15
    settings.voltage, settings.phases, settings.min_charge_amps = 230, 1, 6
    state = executor.get_state(profile)
    state.current_plan, state.last_plan_update = adopted['input_plan'], now.replace(tzinfo=None)
    executor._get_vehicle_soc = AsyncMock(return_value=14)
    data = hass.data['power_sync'][entry.entry_id]
    data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True)
    data['solar_ev_headroom'] = SimpleNamespace(lease=None, saved={})
    data['amber_coordinator'] = SimpleNamespace(data={'current': [{'channelType': 'general', 'perKwh': 25}]})
    live = dict(load_power=1100, grid_power=0, solar_power=1100, battery_power=0, battery_soc=100,
                native_zero_export=True, is_curtailed=True, evac_plant_observed_at=now)
    monkeypatch.setattr(actions.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(actions.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    monkeypatch.setattr(ev_planner, '_ha_local_now_naive', lambda: now.replace(tzinfo=None))
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
    start = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_action_start_ev_charging_dynamic', start)
    set_export = AsyncMock()
    monkeypatch.setattr(executor, '_set_export_rule', set_export)
    monkeypatch.setattr(executor, '_get_current_export_rule', AsyncMock(return_value='never'))
    if not available:
        coordinator._last_ev_charge_by_vehicle_w[profile][1] = 0.
    try:
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        asyncio.run(executor._evaluate_vehicle(profile, settings, live, 25))
        if available:
            start.assert_awaited_once()
            assert start.call_args.args[2]['owner_mode'] == 'smart_schedule_solar_surplus'
        else:
            start.assert_not_awaited()
        set_export.assert_not_awaited()
    finally:
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('case', ['valid', 'zero', 'stale', 'other_owner', 'grid_protected'])
def test_smart_hidden_solar_probe_needs_exact_positive_adoption(monkeypatch, case):
    from test_shared_pause_evac_behavior import setup

    hass, entry, _, physical, params, runtime, lease = setup('sigenergy')
    profile = 'shared_ev_profile_a'
    coordinator, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, solar_only=True)
    executor = ev_planner.get_auto_schedule_executor()
    assert executor is not None
    # Read live demand-window policy through the real planner.
    executor.planner = ev_planner.ChargingPlanner(hass, entry)
    settings = executor.get_settings(profile)
    settings.enabled = True
    executor.get_state(profile).current_plan = adopted['input_plan']
    runtime.update(current_amps=0, charging_started=False, session_id='exact-session')
    lease.update(owner_mode='solar_surplus' if case == 'other_owner' else 'smart_schedule_solar_surplus',
                 session_id='exact-session')
    params.update(owner_mode='smart_schedule_solar_surplus', sigenergy_charger_type='evac',
        no_grid_import=case == 'grid_protected', voltage=230, phases=1, min_charge_amps=6, max_charge_amps=32,
        _smart_handover_source='solar_surplus', _smart_handover_plan_id=id(adopted['plan']))
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source='solar_surplus', hass=hass)
    data = hass.data['power_sync'][entry.entry_id]
    data['solar_ev_headroom'] = SimpleNamespace(lease=None, saved={})
    live = {'native_zero_export': True, 'battery_soc': 100, 'solar_power': 1100.,
            'grid_power': 0., 'battery_power': 0., 'load_power': 1100., 'evac_plant_observed_at': now}
    if case == 'zero':
        coordinator._last_ev_charge_by_vehicle_w[profile][1] = 0.
    if case == 'stale':
        hass.states.get('sensor.connected_vehicle').last_changed = now
    try:
        grant = actions._smart_solar_discovery_grant(hass, entry, physical, params, live, require_intent=True)
        assert grant == (8 if case == 'valid' else None)
        hass.services.async_call.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.pop(entry.entry_id, None)
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('backend', ['sigenergy', 'generic'])
@pytest.mark.parametrize('grant', ['valid', 'stale', 'revoked_during_read'])
def test_solar_to_smart_solar_requires_current_grant_for_no_stop_transfer(monkeypatch, tmp_path, backend, grant):
    from test_pending_charging_sessions import _manager
    from test_shared_pause_evac_behavior import setup, FakeEvac

    async def scenario():
        hass, entry, store, physical, prior, runtime, lease = setup(backend)
        profile = 'shared_ev_profile_a'
        data = hass.data['power_sync'][entry.entry_id]
        setattr(store, '_data', {**store._data,
                'solar_surplus_config': {'enabled': True, 'household_buffer_kw': 0}})
        _, manager = _manager(tmp_path)
        session = await manager.start_session(profile, 'solar_surplus', logical_vehicle_id=profile, loadpoint_id=physical)
        data['session_manager'] = manager
        data['dynamic_ev_state'] = actions._dynamic_ev_state[entry.entry_id]
        lease['session_id'] = session.id
        runtime.update(session_id=session.id, ownership=lease, charging_started=True, target_amps=6)
        prior.update(voltage=230, phases=1)
        coordinator, adopted, _ = _adopt_solved_smart_overlap(monkeypatch, hass, entry, solar_only=True)
        assert coordinator._last_ev_source_by_vehicle_w[profile]['solar'][1] == pytest.approx(2000)
        assert actions._adopted_smart_slot_source(adopted, 1) == 'solar_surplus'
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source='solar_surplus', hass=hass)
        assert actions._shared_smart_intent(hass, entry, physical, prior) is None
        assert actions._shared_smart_intent(hass, entry, physical, prior, for_planning=True) is True
        sampled = datetime.now(timezone.utc)
        controller = FakeEvac()
        if backend == 'generic':
            old_get = hass.states.get
            hass.states.get('switch.shared_ev').state = 'on'
            samples = {'sensor.shared_ev_power': SimpleNamespace(state='1380',
                attributes={'unit_of_measurement': 'W'}, last_reported=sampled),
                'number.shared_ev_amps': SimpleNamespace(state='6',
                attributes={'min': 6, 'max': 32}, last_reported=sampled)}
            hass.states.get = lambda key: samples.get(key) or old_get(key)
        else:
            monkeypatch.setattr(controller, 'read_state', AsyncMock(return_value=SimpleNamespace(
                charger_type='evac', raw_state=4, is_connected=True, is_charging=True, power_kw=1.38)), raising=False)
            monkeypatch.setattr(controller, 'read_evac_charging_amps', AsyncMock(return_value=6), raising=False)
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        async def get_live(*_):
            if grant == 'revoked_during_read':
                actions.record_smart_schedule_effective_authorization(entry, profile,
                    allowed=False, source='waiting', hass=hass)
            return {
                'battery_soc': 90, 'solar_power': 3380, 'grid_power': 0, 'battery_power': 0,
                'load_power': 3380, 'site_observed_at': sampled, 'native_zero_export': True,
            }

        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(side_effect=get_live))
        monkeypatch.setattr(actions, '_dynamic_ev_full_soc_reason', AsyncMock(return_value=None))
        incoming = {**prior, 'vehicle_id': profile, 'owner_mode': 'smart_schedule_solar_surplus',
                    'allow_ownership_takeover': True, '_optimizer_smart_start': True,
                    '_smart_handover_plan_id': -1 if grant == 'stale' else id(adopted['plan']),
                    '_smart_handover_source': 'solar_surplus', 'min_charge_amps': 6, 'max_charge_amps': 8}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming) is (grant == 'valid')
        controller.stop_charging.assert_not_awaited()
        controller.start_charging.assert_not_awaited()
        controller.set_charging_amps.assert_not_awaited()
        hass.services.async_call.assert_not_awaited()
        if backend == 'sigenergy' and grant != 'stale':
            getattr(controller, 'read_evac_charging_amps').assert_awaited_once()
        expected_owner = incoming['owner_mode'] if grant == 'valid' else 'solar_surplus'
        assert runtime['params']['owner_mode'] == expected_owner
        assert ownership.get_ev_ownership(hass, entry, physical)[1]['owner_mode'] == expected_owner
        assert manager.active_sessions[physical] is session and runtime['current_amps'] == 6

        if grant == 'valid':
            store._data['vehicle_charging_configs'] = [{'vehicle_id': profile, **{
                'charger_type': 'sigenergy' if backend == 'sigenergy' else 'generic',
                'charger_power_entity': 'sensor.shared_ev_power',
            }}]
            await _assert_observer_keeps_handed_over_session(hass, entry, physical, session, controller, backend)

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


async def _assert_observer_keeps_handed_over_session(hass, entry, physical, session, controller, backend):
    from test_external_override_cycle_lifecycle import cycle_callback
    from power_sync.automations import external_session_reconciler as reconciler

    # The successor never sent Start. Forget the transient command marker
    # while retaining the exact physically verified session.
    ownership.get_ev_last_commands(hass, entry).pop(physical, None)

    async def observe(now):
        await reconciler.reconcile_selected_shared_loadpoint_cycle(
            hass, entry, now=now,
            read_evac_state=getattr(controller, 'read_state') if backend == 'sigenergy' else None,
        )

    await cycle_callback(hass, entry, observe)(datetime.now(timezone.utc))
    state = reconciler.load_reconciliation_state(hass, entry, physical)
    assert state.physical_active is True and state.origin == 'powersync'
    assert state.stop_outcome is None
    manager = hass.data['power_sync'][entry.entry_id]['session_manager']
    assert manager.active_sessions[physical] is session
    controller.stop_charging.assert_not_awaited()
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize('backend,cutoff,soc,preserve,grid_w,price,post_start', [
    ('generic', 40, 70, False, 0, 25, None),
    ('evac', -1, 70, False, 0, 25, None),
    ('evac', 40, 70, False, 0, 25, 'stale'),
    ('evac', 40, 70, False, 0, 25, 'unpaired'),
    ('evac', 40, 70, False, 0, 25, 'no_native'),
    ('evac', 40, 70, False, 0, 25, 'imbalanced'),
    ('evac', 40, 70, False, 0, 25, 'expired'),
    ('evac', 40, 70, False, 0, 25, 'grid'),
    ('evac', 40, 70, False, 0, 30, 'battery'),
    ('evac', 40, 70, False, 0, 25, 'below_nominal'),
    ('evac', 40, 70, False, 0, 25, 'below_nominal_131'),
    ('evac', 40, 70, False, 0, 25, 'below_nominal_grid'),
    ('evac', 40, 70, False, 0, 25, 'meter_margin'),
    ('evac', 40, 70, False, 0, 25, 'over_meter_margin'),
    ('evac', 40, 70, False, 0, 25, 'at_cutoff'),
    ('evac', 40, 70, False, 0, 25, 'tariff_changed'),
    ('evac', 40, 40, False, 0, 25, None),
    ('evac', 40, 70, True, 0, 25, None),
    ('evac', 40, 70, False, 12000, 25, None),
    ('evac', 40, 70, False, 0, 31, None),
    ('evac', 40, 70, False, 0, None, None),
])
def test_adopted_battery_only_smart_start(monkeypatch, backend, cutoff, soc, preserve, grid_w, price, post_start):
    from test_shared_loadpoint_action_guard import _generic_params
    from test_shared_pause_evac_behavior import FakeEvac
    from test_sigenergy_controller import _sigenergy_grid_coordinator

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        entry.options['sigenergy_evac_battery_boost_cutoff_soc'] = cutoff
        controller = None
        writes = Mock()
        physical = 'generic_ev'
        backend_params = _generic_params()
        if backend == 'evac':
            physical = 'sigenergy_charger'
            backend_params = {'charger_type': 'sigenergy'}
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
            controller = FakeEvac()
            writes.attach_mock(controller.set_charging_amps, 'rate')
            writes.attach_mock(controller.start_charging, 'start')
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        profile = 'shared_ev_profile_a'
        coordinator, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, battery_only=True)
        from importlib import import_module
        if price is not None:
            hass.data['power_sync'][entry.entry_id]['amber_coordinator'] = SimpleNamespace(
                data={'current': [{'channelType': 'general', 'perKwh': price}]},
            )
        if backend == 'evac' and post_start != 'no_native':
            # This is a native Sigenergy energy coordinator with mocked I/O.
            monkeypatch.setattr(hass, 'config_entries', SimpleNamespace(async_get_entry=lambda _: entry), raising=False)
            native, _ = _sigenergy_grid_coordinator({}, hass=hass)
            hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = native
        if post_start == 'tariff_changed':
            async def change_tariff(amps):
                hass.data['power_sync'][entry.entry_id]['amber_coordinator'].data['current'][0]['perKwh'] = 31
                return True
            assert controller is not None
            controller.set_charging_amps.side_effect = change_tariff
        source = coordinator._last_ev_source_by_vehicle_w[profile]
        assert [source[key][1] for key in ('grid', 'solar', 'battery')] == pytest.approx([0, 0, 2000])
        params = {**backend_params, 'vehicle_id': profile, 'dynamic_mode': 'battery_target',
                  'owner_mode': 'smart_schedule', 'max_charge_amps': 8, 'notify_on_start': False,
                  'preserve_home_battery': preserve, 'max_grid_import_kw': 12.5,
                  '_smart_max_grid_price_cents': 30,
                  '_optimizer_smart_start': True, '_smart_handover_plan_id': id(adopted['plan']),
                  '_smart_handover_source': 'grid_offpeak'}
        binding = import_module('power_sync.automations.shared_loadpoint')
        resolved = binding.resolve_shared_loadpoint_command(hass, entry, profile, params)
        assert actions._shared_smart_handover_adopted(hass, entry, physical, resolved)
        assert actions._smart_paid_grid_share(
            hass, entry, physical, dict(resolved), starting=True,
        ) == pytest.approx((0, 0, 2))

        # A healthy idle home battery has no observed discharge to credit
        # before the EV draws power. A high SoC alone isn't live supply.
        snapshot = AsyncMock(return_value={
            'solar_power': 0, 'grid_power': grid_w, 'battery_power': 0, 'battery_soc': soc,
            'site_observed_at': now, 'evac_plant_observed_at': now,
        })
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', snapshot)
        record = Mock(wraps=ownership.record_ev_command)
        monkeypatch.setattr(ownership, 'record_ev_command', record)
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid',
        )
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params) is (
            post_start is not None and post_start not in ('tariff_changed', 'no_native')
        )
        snapshot.assert_awaited_once()
        if post_start == 'tariff_changed':
            assert controller is not None
            assert writes.mock_calls == [call.rate(6)]
            controller.start_charging.assert_not_awaited()
            return
        if post_start and post_start != 'no_native':
            assert controller is not None
            assert writes.mock_calls == [call.rate(6), call.start(amps=None)]
            runtime = actions._dynamic_ev_state[entry.entry_id][physical]
            assert runtime['current_amps'] == 6
            started_at = runtime['_evac_smart_boost_start']['started_at']
            sample_time = now if post_start == 'stale' else started_at + timedelta(seconds=17)
            measured_at = iter([sample_time, sample_time + timedelta(seconds=1)])
            checked_at = sample_time + timedelta(seconds=45 if post_start == 'expired' else 2)
            monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: checked_at, raising=False)
            draw_kw = {'below_nominal': 1.33, 'below_nominal_131': 1.31,
                       'below_nominal_grid': 1.33, 'meter_margin': 1.345,
                       'over_meter_margin': 1.345}.get(post_start, 1.44)
            grid_draw = {'grid': draw_kw, 'below_nominal_grid': draw_kw,
                         'meter_margin': .09, 'over_meter_margin': .11}.get(post_start, 0.)
            meter = AsyncMock(return_value=None if post_start == 'unpaired' else
                              SimpleNamespace(charger_type='evac', raw_state=5,
                                              power_kw=3.0 if post_start == 'imbalanced' else draw_kw))
            monkeypatch.setattr(sys.modules['power_sync'], '_read_sigenergy_charger_state_for_entry', meter, raising=False)
            native, update = _sigenergy_grid_coordinator({
                'pv_power_kw': 0, 'grid_power_kw': grid_draw,
                'battery_power_kw': grid_draw - draw_kw,
                'battery_soc': cutoff if post_start == 'at_cutoff' else soc,
            }, timestamps=lambda: next(measured_at, checked_at), hass=hass)
            # Use native site/charger polling and live-status normalization,
            # not synthetic fields that no coordinator actually publishes.
            native.data, native.last_update_success = await update(native), True
            hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = native
            meter.assert_awaited_once_with(entry, hass)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            assert writes.mock_calls == [call.rate(6), call.start(amps=None)]
            if post_start in ('battery', 'below_nominal', 'below_nominal_131', 'meter_margin'):
                assert not runtime.get('pending_stop')
                assert '_evac_smart_boost_start' not in runtime
                controller.stop_charging.assert_not_awaited()
                if post_start == 'meter_margin':
                    native.data = await update(native)
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                    assert runtime['current_amps'] == 6
                    assert writes.mock_calls == [call.rate(6), call.start(amps=None)]
                    controller.stop_charging.assert_not_awaited()
            else:
                assert runtime.get('pending_stop')
                assert '_evac_smart_boost_start' in runtime
                controller.stop_charging.assert_awaited_once()
                controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
                await actions.async_reconcile_pending_shared_stops(hass, entry)
                assert not runtime.get('pending_stop')
                assert runtime['current_amps'] == 0
                assert '_evac_smart_boost_start' not in runtime
                assert writes.mock_calls == [call.rate(6), call.start(amps=None)]
            return
        assert any(call.kwargs.get('command') == 'start_smart_schedule'
                   and call.kwargs.get('success') is False
                   for call in record.call_args_list)
        if backend == 'evac' and soc == 40 and cutoff == 40 and post_start is None:
            refusals = import_module('power_sync.automations.ev_start_refusals')
            assert refusals.latest_start_refusal(hass, entry, resolved)['code'] == 'smart_paid_source_shortfall'
        if controller is not None:
            controller.set_charging_amps.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
        assert not any(call.args[:2] in (('switch', 'turn_on'), ('number', 'set_value'))
                       for call in hass.services.async_call.await_args_list)
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('reserve, expected', [(0., 2.947), (.8, 2.147), (1.76, 1.187)])
def test_smart_can_use_measured_pv_absorbed_by_ess_without_spending_its_reserve(reserve, expected):
    sample = {'solar_power': 3650, 'grid_power': 60, 'battery_power': -1760}
    available = actions._smart_grid_share_live_sources_kw(
        sample, reserve, ev_kw_at_sample=1.247, redirect_incidental_charge=True,
    )
    assert available == pytest.approx((expected, 0.))
    assert actions._smart_grid_share_live_sources_kw(sample, reserve, ev_kw_at_sample=1.247) == pytest.approx((1.187, 0.))
    sample.update(solar_power=0, grid_power=2500, battery_power=-1760)
    assert actions._smart_grid_share_live_sources_kw(
        sample, reserve, ev_kw_at_sample=0, redirect_incidental_charge=True,
    ) == (0., 0.)  # Grid-funded ESS charging cannot become solar credit.


@pytest.mark.parametrize('solar, battery, expected', [(3., .5, 4.5), (3., 0., 4.), (.8, 4., 2.3)])
def test_smart_above_forecast_only_credits_measured_additional_solar(solar, battery, expected):
    # The published budgets are 1 kW grid, 1 kW solar, and .5 kW battery.
    total, used_solar, used_battery = actions._smart_grid_share_rate_kw(
        None, None, (1., 1., .5), (solar, battery), replan=False, allow_extra_solar=True,
    )
    assert (total, used_solar, used_battery) == pytest.approx((expected, solar, min(.5, battery)))


@pytest.mark.parametrize('live_cents, input_cents, secs, cap, expected', [
    (27.91, 29.68, 60, 35., True),  # Covering quote corrected a forecast zero.
    (27.91, 27.91, 60, 35., False),  # Refreshed solve still says zero.
    (36., 40., 60, 35., False),  # Confirmed quote breaches cap.
    (27.91, 29.68, 120, 35., False),  # Never renew the bounded pause deferral.
    (30., 29.68, 60, 35., False),  # Does not hold through a price rise.
])
def test_smart_forecast_zero_requires_a_lower_covering_price_before_deferral(live_cents, input_cents, secs, cap, expected):
    slot_at = datetime(2026, 12, 23, 0, tzinfo=timezone.utc)
    assert actions._paid_smart_reprice_pending(
        slot_at + timedelta(seconds=secs), slot_at, slot_at + timedelta(minutes=5),
        (slot_at, slot_at + timedelta(minutes=5), live_cents), input_cents / 100., cap,
    ) is expected


@pytest.mark.parametrize('settlement', ['solar_fallback', 'battery_follows', 'cutoff', 'withdrawn', 'stale',
                                        'site_limit', 'reserve', 'phase_limit', 'same_sample', 'subminimum', 'incidental_charge',
                                        'verified_excess', 'hidden_solar', 'hidden_import', 'idle_incidental', 'idle_reserved',
                                        'price_gap_reduction'])
@pytest.mark.parametrize('backend', ['sigenergy', 'generic'])
def test_mixed_smart_tries_recommended_rate_before_solar_fallback(monkeypatch, settlement, backend):
    from test_shared_loadpoint_action_guard import _generic_params
    from test_shared_pause_evac_behavior import FakeEvac
    from test_sigenergy_controller import _sigenergy_grid_coordinator

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = dict(entry.options, generic_charger_enabled=backend == 'generic', sigenergy_charger_enabled=backend == 'sigenergy',
            sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid',
            shared_loadpoint_profile_a_soc_entity='sensor.tank_soc', sigenergy_evac_battery_boost_cutoff_soc=40, generic_charger_evac_boost_cutoff_soc=40)
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        monkeypatch.setattr(hass, 'config_entries', SimpleNamespace(async_get_entry=lambda _: entry), raising=False)
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        data['amber_coordinator'] = SimpleNamespace(data={'current': [{'channelType': 'general', 'perKwh': 25}]})
        profile, physical = 'shared_ev_profile_a', 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
        optimizer, adopted, slot_at = _adopt_solved_smart_overlap(
            monkeypatch, hass, entry, battery_only=True, slot_kw=5.52, trial_pv_kw=2.)
        assert [optimizer._last_ev_source_by_vehicle_w[profile][key][1] for key in ('grid','solar','battery')] == pytest.approx([0,2000,3520])
        hidden = settlement in ('hidden_solar', 'hidden_import')
        idle_case = settlement in ('idle_incidental', 'idle_reserved')
        solar_only = hidden or idle_case or settlement in ('incidental_charge', 'verified_excess', 'price_gap_reduction')
        if solar_only:
            kw = 4.0155 if settlement == 'incidental_charge' else 1.61
            optimizer._last_ev_charge_by_vehicle_w[profile][1] = kw * 1000
            for key in ('solar', 'grid', 'battery'):
                optimizer._last_ev_source_by_vehicle_w[profile][key][1] = kw * 1000 if key == 'solar' else 0.
        now = slot_at + timedelta(seconds=8)
        monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
        monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now, raising=False)
        physical_sample = {'pv_power_kw': 3.4, 'grid_power_kw': -2.5 if solar_only else 0., 'battery_power_kw': 0. if solar_only else 2.5, 'battery_soc': 98.}
        if idle_case:
            physical_sample.update(grid_power_kw=0., battery_power_kw=2.5)
        if settlement == 'idle_reserved':
            optimizer._current_schedule.actions[1].battery_charge_w = 1250.
        draw = 0.
        native, update = _sigenergy_grid_coordinator(physical_sample, timestamps=lambda: now, hass=hass)
        async def sample(*_):
            return SimpleNamespace(charger_type='evac', raw_state=5 if draw else 2, power_kw=draw)
        monkeypatch.setattr(sys.modules['power_sync'], '_read_sigenergy_charger_state_for_entry', sample, raising=False)
        native.data, native.last_update_success = await update(native), True
        data['sigenergy_coordinator'] = native
        writes, switches = [], []
        meter = None
        if backend == 'generic':
            get = hass.states.get
            switch = get('switch.shared_ev')
            switch.state = 'off'
            meter = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'}, last_reported=now)
            hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else get(entity)

            async def service(domain, method, payload, **kwargs):
                if (domain, method) == ('number', 'set_value'):
                    writes.append(payload['value'])
                if domain == 'switch':
                    switches.append(method)
                    switch.state = 'on' if method == 'turn_on' else 'off'
                    meter.state = '5450' if method == 'turn_on' else '0'
                    meter.last_reported = datetime.now(timezone.utc)

            hass.services.async_call.side_effect = service
        from power_sync.automations.live_status import coordinator_data_to_ev_live_status
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=coordinator_data_to_ev_live_status(native.data) if idle_case else {
            'solar_power': 3400, 'load_power': 900, 'grid_power': -2500 if solar_only else 0,
            'battery_power': 0 if solar_only else -2500,
            'battery_soc': 98, 'site_observed_at': now, 'evac_plant_observed_at': now,
        }))
        params = dict(_generic_params() if backend == 'generic' else {}, charger_type=backend, vehicle_id=profile, dynamic_mode='battery_target',
            owner_mode='smart_schedule', voltage=230, min_charge_amps=6, max_charge_amps=32,
            notify_on_start=False, preserve_home_battery=False, max_grid_import_kw=12.5,
            _smart_max_grid_price_cents=30, _optimizer_smart_start=True,
            _smart_handover_plan_id=id(adopted['plan']), _smart_handover_source='grid_offpeak')
        if solar_only:
            params['max_charge_amps'] = 6 if settlement == 'incidental_charge' else 7
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params) is (settlement != 'idle_reserved')
        if settlement == 'idle_reserved':
            assert not writes and not switches
            controller.start_charging.assert_not_awaited()
            return
        runtime = actions._dynamic_ev_state[entry.entry_id][physical]
        if settlement == 'idle_incidental':
            assert runtime['current_amps'] == 7
            if backend == 'generic':
                assert writes == [7]
            else:
                controller.set_charging_amps.assert_awaited_once_with(7)
            return
        if solar_only:
            minimum_case = settlement == 'incidental_charge'
            assert runtime['current_amps'] == (6 if minimum_case else 7)
            runtime['params']['max_charge_amps'] = 32
            now = slot_at + timedelta(seconds=35)
            draw = 1.247 if minimum_case else 1.61
            physical_sample.update(pv_power_kw=2.71 if hidden else 3.65, grid_power_kw=0 if hidden else .06,
                                   battery_power_kw=0 if hidden else 1.76)
            if meter is not None:
                meter.state, meter.last_reported = str(draw * 1000), now
            native.data = await update(native)
            if hidden:
                native.data['export_limit_kw'] = 0.
            # Exercise the established-session rate controller, not receipt promotion.
            runtime.pop('_shared_start_waiting', None)
            runtime['charging_started'] = True
            actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source='grid', hass=hass)
            if settlement == 'price_gap_reduction':
                physical_sample.update(pv_power_kw=2.38, grid_power_kw=.13, battery_power_kw=0.)
                native.data = await update(native)
                runtime['_policy_input_gaps'] = {'smart_price': 'Current retail price unavailable'}
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert runtime['current_amps'] == 6
                assert 'turn_off' not in switches
                controller.stop_charging.assert_not_awaited()
                return
            if not minimum_case:
                monkeypatch.setattr(actions, '_active_solar_retest_rate_verifiable', lambda *_: True)
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
            if hidden:
                assert runtime['current_amps'] == 8
                trial = runtime['_zero_export_active_retest']
                trial['settled_after'] = now + timedelta(seconds=15)
                now += timedelta(seconds=20)
                draw = 1.84
                physical_sample.update(pv_power_kw=2.94 if settlement == 'hidden_solar' else 2.71,
                                       grid_power_kw=0 if settlement == 'hidden_solar' else .23)
                if meter is not None:
                    meter.state, meter.last_reported = str(draw * 1000), now
                native.data = await update(native)
                native.data['export_limit_kw'] = 0.
                await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
                assert runtime['current_amps'] == (8 if settlement == 'hidden_solar' else 7)
                assert '_zero_export_active_retest' not in runtime
                assert 'turn_off' not in switches
                return
            assert runtime['current_amps'] == (12 if minimum_case else 14)
            assert 'turn_off' not in switches
            controller.stop_charging.assert_not_awaited()
            return
        if backend == 'generic':
            assert writes == [24] and switches == ['turn_on']
        else:
            controller.set_charging_amps.assert_awaited_once_with(24)
            controller.start_charging.assert_awaited_once()
        async def tick(seconds, ev, *, good=False, soc=98., fresh=True, grid=None, surplus=2.5):
            nonlocal now, draw
            now = slot_at + timedelta(seconds=8 + seconds)
            draw = ev
            physical_sample.update(grid_power_kw=grid if grid is not None else (0. if good else max(0., ev-surplus)),
                                   battery_power_kw=surplus-ev if good else max(0.,surplus-ev), battery_soc=soc)
            if fresh:
                native.data = await update(native)
                if meter is not None:
                    meter.state = str(ev * 1000)
                    meter.last_reported = now
            await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        await tick(18, 5.45)
        assert runtime['current_amps'] == 24
        if settlement == 'battery_follows':
            for second in (23, 28, 33):
                await tick(second, 5.45, good=True)
            await tick(80, 5.45, good=True)
            assert runtime['current_amps'] == 24
            if backend == 'generic':
                assert writes == [24]
            else:
                controller.set_charging_amps.assert_awaited_once_with(24)
        elif settlement == 'solar_fallback':
            await tick(77, 5.45)
            assert runtime['current_amps'] == 24
            await tick(78, 5.45)
            assert runtime['current_amps'] == 10
            await tick(83, 2.28)
            assert runtime['current_amps'] == 10
            assert (writes if backend == 'generic' else [c.args[0] for c in controller.set_charging_amps.await_args_list]) == [24, 10]
        elif settlement == 'cutoff':
            await tick(23, 5.45, soc=40.)
            assert runtime['current_amps'] == 10
        elif settlement == 'reserve':
            optimizer._current_schedule.actions[1].battery_charge_w = 800.
            await tick(23, 5.45)
            assert runtime['current_amps'] == 7
        elif settlement == 'phase_limit':
            monkeypatch.setattr(actions, '_phase_load_managed_target_amps', AsyncMock(return_value=7))
            await tick(23, 5.45)
            assert runtime['current_amps'] == 7
        elif settlement == 'same_sample':
            await tick(23, 5.45, good=True)
            for second in (24, 25, 26):
                await tick(second, 5.45, good=True, fresh=False)
            await tick(30, 5.45)
            assert runtime['current_amps'] == 24  # Still settling, not verified then failed.
        else:
            if settlement == 'withdrawn':
                optimizer._adopted_smart_handover.clear()
            if settlement == 'subminimum':
                await tick(78, 5.45, surplus=1.2)
            else:
                await tick(50 if settlement == 'stale' else 23, 5.45, fresh=settlement != 'stale',
                           grid=13. if settlement == 'site_limit' else None)
            if backend == 'generic':
                assert switches == ['turn_on', 'turn_off']
            else:
                controller.stop_charging.assert_awaited_once()
            return
        controller.stop_charging.assert_not_awaited()
        if backend == 'generic':
            assert switches == ['turn_on']

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
        actions._smart_schedule_effective_authorizations.clear()


@pytest.mark.parametrize('result', ['battery', 'steady_131', 'steady_131_grid', 'handover', 'refresh_site', 'grid', 'unpaired', 'tariff_changed', 'selector_after_start',
                                    'off', 'switch_only', 'cutoff', 'replan_cutoff', 'planner_cutoff',
                                    'stale_idle', 'start_timeout', 'headroom_changed'])
def test_generic_evac_boost_only_starts_and_keeps_a_verified_minimum_rate(monkeypatch, result):
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc',
                         'generic_charger_evac_boost_cutoff_soc': -1 if result == 'off' else 40}
        if result == 'switch_only':
            entry.options['generic_charger_amps_entity'] = ''
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        data['amber_coordinator'] = SimpleNamespace(data={'current': [{'channelType': 'general', 'perKwh': 25}]})
        profile = 'shared_ev_profile_a'
        if result == 'handover':
            assert await actions._action_start_ev_charging_dynamic(hass, entry, {
                **_generic_params(), 'vehicle_id': profile, 'dynamic_mode': 'solar_surplus',
                'owner_mode': 'solar_surplus', 'notify_on_start': False,
            })
        def draft_for_retry(profile, slot_at):
            limit = slot_at + timedelta(minutes=15)
            draft = ev_planner.ChargingPlan(profile, 44, 52, limit.isoformat(), 2. / 12, windows=[
                ev_planner.PlannedChargingWindow(slot_at.isoformat(), limit.isoformat(),
                                                'grid_offpeak', 7.36, 2. / 12, 25., 'test'),
            ])
            draft.charger_power_kw = 7.36
            return draft

        optimizer_coordinator, adopted, slot_at = _adopt_solved_smart_overlap(
            monkeypatch, hass, entry, battery_only=True,
            draft_factory=draft_for_retry if result in ('replan_cutoff', 'planner_cutoff') else None,
        )
        now = datetime.now(timezone.utc)
        snapshot = {'solar_power': 0, 'grid_power': 0, 'battery_power': 0, 'battery_soc': 70,
                    'site_observed_at': now, 'evac_plant_observed_at': now}
        native = SimpleNamespace(last_update_success=True, data={
            'last_update': now, 'evac_plant_observed_at': now, 'solar_power': 0,
            'grid_power': 0, 'battery_power': 0,
            'battery_level': 40 if result in ('cutoff', 'replan_cutoff', 'planner_cutoff') else 70})
        async def refresh_site():
            reported = datetime.now(timezone.utc)
            native.data.update(last_update=reported, evac_plant_observed_at=reported, battery_power=1.44)
        native.async_refresh = AsyncMock(side_effect=refresh_site) if result == 'refresh_site' else None
        data['sigenergy_coordinator'] = native
        get = hass.states.get
        switch = get('switch.shared_ev')
        switch.state = 'off'
        meter = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'}, last_reported=now)
        if result == 'stale_idle':
            meter.last_reported -= timedelta(seconds=20)
        hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else get(entity)
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=snapshot))
        monkeypatch.setattr(actions.asyncio, 'sleep', AsyncMock())
        if result == 'start_timeout':
            monkeypatch.setattr(actions, '_GENERIC_EVAC_BOOST_VERIFY_SECONDS', 1)
        writes = []

        async def service(domain, method, payload, **kwargs):
            writes.append((domain, method, payload))
            if (domain, method) == ('number', 'set_value') and result == 'tariff_changed':
                data['amber_coordinator'].data['current'][0]['perKwh'] = 31
            if (domain, method) == ('number', 'set_value') and result == 'headroom_changed':
                native.data.update(grid_power=12, battery_power=-10)
            if (domain, method) == ('switch', 'turn_on'):
                switch.state = 'on'
                if result == 'start_timeout':
                    await asyncio.Event().wait()
                if result == 'selector_after_start':
                    get('sensor.connected_vehicle').state = 'tesla'
                reported = datetime.now(timezone.utc)
                meter.state = '1440'
                meter.last_reported = now if result == 'unpaired' else reported
                if result != 'refresh_site':
                    native.data.update(last_update=reported, evac_plant_observed_at=reported,
                                       battery_power=0 if result == 'grid' else 1.44,
                                       grid_power=1.44 if result == 'grid' else 0)
            if (domain, method) == ('switch', 'turn_off'):
                switch.state = 'off'
        hass.services.async_call.side_effect = service
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        params = {**_generic_params(), 'vehicle_id': profile, 'dynamic_mode': 'battery_target',
                  'owner_mode': 'smart_schedule', 'max_charge_amps': 8, 'notify_on_start': False,
                  'preserve_home_battery': False, 'max_grid_import_kw': 12.5,
                  '_smart_max_grid_price_cents': 30,
                  '_optimizer_smart_start': True, '_smart_handover_plan_id': id(adopted['plan']),
                  '_smart_handover_source': 'grid_offpeak', 'allow_ownership_takeover': True}
        if result in ('replan_cutoff', 'planner_cutoff'):
            from importlib import import_module
            from test_ev_load_profile_bucketing import _extract_coordinator_method

            monkeypatch.setattr(actions.dt_util, 'parse_datetime', datetime.fromisoformat, raising=False)
            monkeypatch.setattr(actions.dt_util, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
            refresh = Mock()
            optimizer_coordinator._schedule_settings_reoptimization = refresh
            optimizer_coordinator._ev_integration_enabled = True
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            settings = ev_planner.AutoScheduleSettings.from_dict({
                'vehicle_id': profile, 'enabled': True, 'charger_type': 'generic', 'voltage': 230,
                'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32, 'max_grid_price_cents': 30,
            })
            executor._settings[profile] = settings
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
            executor.get_state(profile).current_plan = adopted['input_plan']
            build = _extract_coordinator_method('_build_ev_charge_plan')
            stamps = [slot_at + timedelta(minutes=5 * i) for i in range(3)]
            prices = [.25, .29, .29]
            [before] = build(optimizer_coordinator, stamps, retail_import_prices=prices)
            assert before.allow_battery[:2] == (True, True)
            if result == 'replan_cutoff':
                assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
                assert not writes
                refresh.assert_called_once()
                assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
                assert not writes
                refresh.assert_called_once()
                [retry] = build(optimizer_coordinator, stamps, retail_import_prices=prices)
                assert retry.allow_battery[:2] == (False, True)
                assert retry.allow_grid[:2] == (True, True)
                [above_cap] = build(optimizer_coordinator, stamps, retail_import_prices=[.31, .29, .29])
                assert not above_cap.allow_grid[0]
                [rolled] = build(optimizer_coordinator, stamps[1:], retail_import_prices=prices[1:])
                assert rolled.allow_battery[0]
                retry = build(optimizer_coordinator, stamps, retail_import_prices=prices)[0]
            else:
                assert before.smart_boost_cutoff_soc == pytest.approx(.40)
                retry = before  # control has not refused a start or requested a replan
            battery = import_module('power_sync.optimization.battery_optimizer')
            solved = battery.BatteryOptimizer(max_charge_w=0, max_discharge_w=4000, interval_minutes=5).optimize(
                import_prices=prices, export_prices=[0.] * 3, solar_forecast=[0.] * 3, load_forecast=[0.] * 3,
                current_soc=.40, ev_plan=retry, schedule_timestamps=stamps,
                allow_grid_charge=False, allow_battery_export=False, disable_idle=True)
            assert solved.feasible and solved.solver_used == 'highs'
            assert solved.ev_source_by_vehicle_w[profile]['grid'][0] >= 1380
            assert solved.ev_source_by_vehicle_w[profile]['battery'][0] == 0
            solved.schedule.last_updated = slot_at
            optimizer_coordinator._pending_ev_charge_plan = [retry]
            optimizer_coordinator._current_schedule = solved.schedule
            optimizer_coordinator._get_current_action = lambda: solved.schedule.actions[0]
            data['amber_coordinator'].data['current'][0].update(
                duration=5, type='CurrentInterval', estimate=False,
                endTime=stamps[1].isoformat(),
            )
            _extract_coordinator_method('_adopt_solved_ev_series')(
                optimizer_coordinator, solved, settlement_import_prices=prices,
            )
            retry_adopted = optimizer_coordinator._adopted_smart_handover[profile]
            retry_source = actions._adopted_smart_slot_source(retry_adopted, 0)
            assert retry_source and retry_source.startswith('grid')
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            actions._record_automated_shared_loadpoint_decision(
                hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
            assert await actions._action_start_ev_charging_dynamic(hass, entry, {
                **params, '_smart_handover_plan_id': id(retry_adopted['plan']), '_smart_handover_source': retry_source,
            }), (retry_source, writes)
            assert [(domain, method) for domain, method, _ in writes] == [('number', 'set_value'), ('switch', 'turn_on')]
            if result == 'planner_cutoff':
                refresh.assert_not_called()
            return
        if result == 'handover':
            assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
            assert [(domain, method) for domain, method, _ in writes] == [('switch', 'turn_off')]
            assert actions.is_shared_stop_fenced(hass, entry, 'generic_ev')
            reported = datetime.now(timezone.utc)
            meter.last_reported = reported
            native.data.update(last_update=reported, evac_plant_observed_at=reported)
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert not actions.is_shared_stop_fenced(hass, entry, 'generic_ev')
            writes.clear()
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            actions._record_automated_shared_loadpoint_decision(
                hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        started = await asyncio.wait_for(actions._action_start_ev_charging_dynamic(hass, entry, params), 5)
        accepted = ('battery', 'handover', 'refresh_site', 'steady_131', 'steady_131_grid')
        assert started is (result in accepted)
        actuators = [(domain, method) for domain, method, _ in writes]
        if result in ('off', 'switch_only', 'cutoff', 'stale_idle'):
            assert actuators == []
        else:
            assert writes[0] == ('number', 'set_value', {'entity_id': 'number.shared_ev_amps', 'value': 6})
            if result in ('tariff_changed', 'headroom_changed'):
                assert ('switch', 'turn_on') not in actuators
            elif result in accepted:
                assert actuators == [('number', 'set_value'), ('switch', 'turn_on')]
                assert actions._dynamic_ev_state[entry.entry_id]['generic_ev']['current_amps'] == 6
                if result == 'refresh_site':
                    native.async_refresh.assert_awaited_once()
                if result.startswith('steady_131'):
                    runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
                    reported = runtime['_ev_rate_changed_at'] + timedelta(seconds=20)
                    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: reported + timedelta(seconds=1), raising=False)
                    meter.state, meter.last_reported = '1310', reported
                    from_grid = result.endswith('_grid')
                    native.data.update(last_update=reported, evac_plant_observed_at=reported,
                                       battery_power=0 if from_grid else 1.31,
                                       grid_power=1.31 if from_grid else 0)
                    await actions._dynamic_ev_update(hass, entry, entry.entry_id, 'generic_ev')
                    assert bool(runtime.get('pending_stop')) is from_grid
                    assert [pair[:2] for pair in writes[2:]] == ([('switch', 'turn_off')] if from_grid else [])
            else:
                assert actuators == [('number', 'set_value'), ('switch', 'turn_on'), ('switch', 'turn_off')]
                assert actions.is_shared_stop_fenced(hass, entry, 'generic_ev')

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_shared_generic_smart_does_not_report_start_on_subminimum_adopted_slot(monkeypatch):
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        hass.states.get('number.shared_ev_amps').attributes.update(min=6)
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        _, adopted, _ = _adopt_solved_smart_overlap(monkeypatch, hass, entry, battery_only=True, slot_kw=1.15)
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a', 'dynamic_mode': 'battery_target',
                  'owner_mode': 'smart_schedule', 'voltage': 230, 'phases': 1, 'min_charge_amps': 5,
                  'notify_on_start': False, '_optimizer_smart_start': True,
                  '_smart_handover_plan_id': id(adopted['plan']), '_smart_handover_source': 'grid_offpeak'}
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, params)
        hass.services.async_call.assert_not_awaited()
        assert 'generic_ev' not in actions._dynamic_ev_state.get(entry.entry_id, {})

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('outgoing_mode,unverified_boost', [
    ('price_level_opportunity', False), ('solar_surplus', False), ('solar_surplus', True),
])
def test_smart_takeover_uses_matching_adopted_plan(monkeypatch, outgoing_mode, unverified_boost):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        hass.states.async_all = lambda: []
        data = hass.data['power_sync'][entry.entry_id]
        data['automation_store'] = Store()
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'solar_surplus' if outgoing_mode == 'solar_surplus' else 'battery_target',
                  'owner_mode': outgoing_mode,
                  'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        if outgoing_mode == 'solar_surplus':
            runtime.update(current_amps=8, target_amps=8, charging_started=True)
            original_get = hass.states.get
            power_state = SimpleNamespace(state='1800', attributes={'unit_of_measurement': 'W'},
                                          last_reported=datetime.now(timezone.utc))
            hass.states.get = lambda key: power_state if key == 'sensor.shared_ev_power' else original_get(key)
        if unverified_boost:
            entry.options['generic_charger_evac_boost_cutoff_soc'] = 40
        optimizer, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, battery_only=unverified_boost)
        plan = adopted['plan']
        incoming = {**params, 'dynamic_mode': 'battery_target', 'owner_mode': 'smart_schedule', 'allow_ownership_takeover': True,
                    '_smart_handover_plan_id': id(plan), '_smart_handover_source': 'grid_offpeak',
                    '_optimizer_smart_start': True, 'preserve_home_battery': False}
        if unverified_boost:
            hass.services.async_call.reset_mock()
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            actions._record_automated_shared_loadpoint_decision(
                hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
            assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
            assert actions._dynamic_ev_state[entry.entry_id]['generic_ev'] is runtime
            assert not runtime.get('pending_stop')
            hass.services.async_call.assert_not_awaited()
            return
        from power_sync.automations.shared_loadpoint import resolve_shared_loadpoint_command
        resolved = resolve_shared_loadpoint_command(hass, entry, 'shared_ev_profile_a', incoming)
        assert actions._shared_smart_handover_adopted(hass, entry, 'generic_ev', resolved)
        executor = ev_planner.get_auto_schedule_executor()
        smart_state = executor.get_state('shared_ev_profile_a')
        smart_state.settings_revision += 1
        assert not actions._shared_smart_handover_adopted(hass, entry, 'generic_ev', resolved)
        smart_state.settings_revision -= 1
        selector = hass.states.get('sensor.connected_vehicle')
        previous_change = selector.last_changed
        selector.last_changed = now + timedelta(milliseconds=1)
        assert not actions._shared_smart_handover_adopted(hass, entry, 'generic_ev', resolved)
        selector.last_changed = previous_change
        optimizer = data['optimization_coordinator']
        optimizer._enabled = False
        assert not actions._shared_smart_handover_adopted(
            hass, entry, 'generic_ev', {**resolved, '_optimizer_smart_start': True})
        optimizer._enabled = True
        assert actions._smart_paid_grid_share(hass, entry, 'generic_ev', dict(resolved), starting=True) == pytest.approx((1.5, 0.5, 0))
        assert actions._smart_paid_grid_share(
            hass, entry, 'generic_ev', {**resolved, 'active_logical_vehicle_id': 'shared_ev_profile_b'}, starting=True
        ) is None
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
            'solar_power': 1500, 'grid_power': -500, 'battery_power': 0, 'battery_soc': 50,
        }))
        assert not actions._shared_smart_handover_adopted(
            hass, entry, 'generic_ev', {**resolved, '_smart_handover_source': 'solar_surplus'})
        assert not actions._shared_smart_handover_adopted(
            hass, entry, 'generic_ev', {**resolved, '_smart_handover_plan_id': id(object())})
        series = optimizer._last_ev_charge_by_vehicle_w['shared_ev_profile_a']
        power = series[1]
        series[1] = 0
        assert not actions._shared_smart_handover_adopted(hass, entry, 'generic_ev', resolved)
        series[1] = power
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert runtime.get('pending_stop')
        states = {}
        original = hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        states['sensor.shared_ev_power'] = SimpleNamespace(
            state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        data['optimization_coordinator']._adopted_smart_handover = {}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert 'generic_ev' not in actions._dynamic_ev_state.get(entry.entry_id, {})
        data['optimization_coordinator']._adopted_smart_handover = {'shared_ev_profile_a': adopted}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert actions._dynamic_ev_state[entry.entry_id]['generic_ev']['params']['owner_mode'] == 'smart_schedule'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('outgoing_mode,blocked', [
    ('price_level_opportunity', None),
    ('price_level_opportunity', 'disabled'),
    ('price_level_opportunity', 'cutoff'),
    ('solar_surplus', 'headroom'),
])
def test_smart_taking_evac_fences_stop(monkeypatch, outgoing_mode, blocked):
    from test_shared_pause_evac_behavior import FakeEvac, setup

    async def scenario():
        hass, entry, _, physical, params, runtime, lease = setup('sigenergy')
        params.update(owner_mode=outgoing_mode, dynamic_mode=(
            'solar_surplus' if outgoing_mode == 'solar_surplus' else 'battery_target'
        ))
        lease['owner_mode'] = outgoing_mode
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
        state.is_charging = True
        state.charging_mode = 'price_level_opportunity'
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        ev_planner._bind_shared_executor_runtime(executor, state, 'shared_ev_profile_a', 'price_level')
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        entry.options = {**entry.options, 'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        original_get = hass.states.get
        soc = _Hass(profile_a_soc='14').states.get('sensor.tank_soc')
        hass.states.get = lambda entity: soc if entity == 'sensor.tank_soc' else original_get(entity)
        _, adopted, now = _adopt_solved_smart_overlap(monkeypatch, hass, entry, battery_only=blocked is not None)
        incoming = {**params, 'vehicle_id': 'shared_ev_profile_a',
                    'owner_mode': 'smart_schedule', 'dynamic_mode': 'battery_target',
                    'allow_ownership_takeover': True, 'preserve_home_battery': False,
                    'max_grid_import_kw': 12.5, '_smart_max_grid_price_cents': 30,
                    '_smart_handover_plan_id': id(adopted['plan']),
                    '_smart_handover_source': 'grid_offpeak', '_optimizer_smart_start': True}
        if blocked:
            cutoff_key = 'sigenergy_evac_battery_boost_cutoff_soc'
            entry.options[cutoff_key] = -1 if blocked == 'disabled' else 40
            hass.data['power_sync'][entry.entry_id]['amber_coordinator'] = SimpleNamespace(
                data={'current': [{'channelType': 'general', 'perKwh': 25, 'duration': 5,
                                   'type': 'CurrentInterval', 'estimate': False,
                                   'endTime': (now + timedelta(minutes=5)).isoformat()}]},
            )
            hass.data['power_sync'][entry.entry_id]['sigenergy_coordinator'] = SimpleNamespace(
                _async_read_boost_evac_state=AsyncMock(),
            )
            site = dict(solar_power=2000, grid_power=12000 if blocked == 'headroom' else 0,
                        battery_power=0, battery_soc=40 if blocked == 'cutoff' else 70,
                        evac_power_at_site_sample=2000, evac_site_observed_at=now,
                        evac_plant_observed_at=now, site_observed_at=now)
            monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status',
                                AsyncMock(side_effect=lambda *_: dict(site)))
            for _ in range(2):
                actions._begin_automated_shared_loadpoint_cycle(hass, entry)
                actions._record_automated_shared_loadpoint_decision(
                    hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid',
                )
                assert not await asyncio.wait_for(actions._action_start_ev_charging_dynamic(hass, entry, incoming), 2)
                controller.stop_charging.assert_not_awaited()
                controller.set_charging_amps.assert_not_awaited()
                controller.start_charging.assert_not_awaited()
                assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
                assert not runtime.get('pending_stop')
            entry.options[cutoff_key] = 40
            site.update(grid_power=0, battery_soc=70)
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert not await asyncio.wait_for(actions._action_start_ev_charging_dynamic(hass, entry, incoming), 2)
        assert runtime.get('pending_stop')
        controller.stop_charging.assert_awaited_once_with()
        controller.start_charging.assert_not_awaited()
        assert state.is_charging
        controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        if outgoing_mode == 'price_level_opportunity':
            assert not state.is_charging
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
        monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value={
            'solar_power': 0 if blocked else 1500, 'grid_power': 0 if blocked else -500,
            'battery_power': 0, 'battery_soc': 70 if blocked else 50,
            'evac_plant_observed_at': now,
        }))
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='smart_schedule', reason='', source='grid')
        assert await asyncio.wait_for(actions._action_start_ev_charging_dynamic(hass, entry, incoming), 2)
        controller.start_charging.assert_awaited_once()
        assert actions._dynamic_ev_state[entry.entry_id][physical]['params']['owner_mode'] == 'smart_schedule'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


def test_incoming_scheduled_handover_cleans_smart_solar_executor(monkeypatch):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(profile_a_soc='14'), _Entry()
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        solar = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                 'active_logical_vehicle_id': 'shared_ev_profile_a',
                 'logical_vehicle_id': 'shared_ev_profile_a', 'shared_loadpoint_binding': True,
                 'dynamic_mode': 'solar_surplus', 'owner_mode': 'smart_schedule_solar_surplus',
                 'notify_on_start': False}
        runtime = {'active': True, 'params': solar, 'active_profile_id': 'shared_ev_profile_a',
                   'session_id': None, 'current_amps': 0, 'cancel_timer': lambda: None}
        actions._dynamic_ev_state[entry.entry_id] = {'generic_ev': runtime}
        ownership.claim_ev_ownership(hass, entry, 'generic_ev',
            owner_mode='smart_schedule_solar_surplus', extra={'active_profile_id': 'shared_ev_profile_a'})
        executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
        state = executor.get_state('shared_ev_profile_a')
        state.is_charging = True
        monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
        ev_planner._bind_shared_executor_runtime(executor, state, 'shared_ev_profile_a', 'smart_schedule')
        incoming = {**solar, 'dynamic_mode': 'battery_target', 'owner_mode': 'scheduled',
                    'allow_ownership_takeover': True, 'fixed_charge_amps': 8, 'max_charge_amps': 8}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='scheduled', reason='', source='test')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert runtime.get('pending_stop')
        assert state.is_charging
        states['sensor.shared_ev_power'] = SimpleNamespace(
            state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not state.is_charging
        assert 'generic_ev' not in actions._dynamic_ev_state.get(entry.entry_id, {})
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='scheduled', reason='', source='test')
        assert await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert ownership.get_ev_ownership(hass, entry, 'generic_ev')[1]['owner_mode'] == 'scheduled'
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('mode', ['smart_schedule', 'scheduled'])
def test_fresh_idle_profile_handoff_cleans_old_executor(monkeypatch, mode):
    from test_shared_pause_evac_behavior import setup

    async def scenario():
        hass, entry, _, physical, params, runtime, _ = setup('generic')
        params['owner_mode'] = mode
        params['charger_power_entity'] = 'sensor.shared_ev_power'
        runtime['params']['owner_mode'] = mode
        runtime['params']['charger_power_entity'] = 'sensor.shared_ev_power'
        ownership.claim_ev_ownership(hass, entry, physical, owner_mode=mode,
                                     extra={'active_profile_id': 'shared_ev_profile_a'})
        if mode == 'smart_schedule':
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            state = executor.get_state('shared_ev_profile_a')
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
        else:
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            state = executor._state
            executor._active_shared_profile_id = 'shared_ev_profile_a'
            monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
        state.is_charging = True
        ev_planner._bind_shared_executor_runtime(executor, state, 'shared_ev_profile_a', mode)
        assert runtime.get('executor_stop_snapshot')
        states, original = {}, hass.states.get
        states['sensor.shared_ev_power'] = SimpleNamespace(
            state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        hass.states.get = lambda key: states.get(key) or original(key)
        hass.states.get('sensor.connected_vehicle').state = 'tesla'
        incoming = {**params, 'vehicle_id': 'shared_ev_profile_b',
                    'active_logical_vehicle_id': 'shared_ev_profile_b',
                    'logical_vehicle_id': 'shared_ev_profile_b',
                    'dynamic_mode': 'battery_target', 'owner_mode': 'scheduled',
                    'allow_ownership_takeover': True, 'fixed_charge_amps': 8,
                    'max_charge_amps': 8, 'notify_on_start': False}
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        actions._record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='scheduled', reason='', source='test')
        assert not await actions._action_start_ev_charging_dynamic(hass, entry, incoming)
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
        assert not state.is_charging
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('mode', ['smart_schedule', 'scheduled', 'price_level'])
@pytest.mark.parametrize('newer_generation', [False, True])
def test_incoming_teardown_uses_outgoing_runtime_identity(monkeypatch, mode, newer_generation):
    # This test exercises policy/ownership, not the actuator's Start readback.
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from test_shared_loadpoint_action_guard import _generic_params

    async def scenario():
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        params = {**_generic_params(), 'vehicle_id': 'shared_ev_profile_a',
                  'dynamic_mode': 'smart_schedule' if mode == 'smart_schedule' else 'battery_target', 'owner_mode': mode,
                  'fixed_charge_amps': 8, 'max_charge_amps': 8, 'notify_on_start': False}
        assert await actions._action_start_ev_charging_dynamic(hass, entry, params)
        if mode == 'smart_schedule':
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            state = executor.get_state('shared_ev_profile_a')
            monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
        elif mode == 'scheduled':
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            state = executor._state
            executor._active_shared_profile_id = 'shared_ev_profile_a'
            monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: executor)
        else:
            executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
            state = executor._get_or_create_vehicle_state('shared_ev_profile_a')
            state.charging_mode = 'price_level'
            monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        state.is_charging = True
        ev_planner._bind_shared_executor_runtime(executor, state, 'shared_ev_profile_a', mode)
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert runtime.get('executor_stop_snapshot')
        # This stop is initiated at the dynamic transition seam, without calling
        # the outgoing executor's _stop_charging method.
        assert not await actions._action_stop_ev_charging_dynamic(
            hass, entry, {'vehicle_id': 'generic_ev', 'stop_charging': True})
        if newer_generation:
            state.charging_generation += 1
        states['sensor.shared_ev_power'] = SimpleNamespace(
            state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert state.is_charging is newer_generation

    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
