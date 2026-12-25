"""Shared mode stops must not depend solely on executor flags."""
import asyncio
import importlib
from unittest.mock import AsyncMock

import pytest
from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry, ev_planner


def test_optimizer_wait_does_not_invalidate_an_inflight_smart_solve(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import Mock

    actions = importlib.import_module('power_sync.automations.actions')
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = datetime.now(timezone.utc)
    coordinator = SimpleNamespace(_enabled=True, _schedule_settings_reoptimization=Mock())
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setitem(actions._smart_schedule_effective_authorizations, entry.entry_id, {})
    profile = 'shared_ev_profile_a'

    def publish(allowed, *, waiting=False):
        actions.record_smart_schedule_effective_authorization(entry, profile, allowed=allowed,
            source='grid_offpeak', optimizer_wait=waiting, hass=hass)

    publish(True)
    generation = coordinator._smart_availability_generation
    publish(False, waiting=True)
    params = {'active_logical_vehicle_id': profile}
    assert actions._shared_smart_intent(hass, entry, 'generic_ev', params) is False
    assert actions._shared_smart_intent(hass, entry, 'generic_ev', params, for_planning=True) is None
    publish(True)
    assert coordinator._smart_availability_generation == generation
    publish(False)
    assert coordinator._smart_availability_generation == generation + 1
    publish(False, waiting=True)
    assert coordinator._smart_availability_generation == generation + 2
    selector.last_changed += timedelta(seconds=1)
    publish(False, waiting=True)
    assert coordinator._smart_availability_generation == generation + 3


def test_no_soc_invalidates_prior_shared_smart_decision(monkeypatch):
    from datetime import datetime, timezone
    actions = importlib.import_module('power_sync.automations.actions')
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a', allowed=False,
        source='solar_surplus', hass=hass)
    assert actions._shared_smart_intent(hass, entry, 'generic_ev', {'active_logical_vehicle_id': 'shared_ev_profile_a'}) is False
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._get_vehicle_soc = AsyncMock(return_value=None)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a', target_soc=80)
    asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings, {}, None))
    assert actions._shared_smart_intent(hass, entry, 'generic_ev', {'active_logical_vehicle_id': 'shared_ev_profile_a'}) is None


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('elapsed,flag,started,optimizer_pause,settled,should_stop', [
    (False, True, True, False, False, False), (True, True, True, False, False, True),
    (False, False, True, False, False, False), (True, False, True, False, False, True),
    (False, True, False, False, False, True), (False, True, False, True, False, False),
    (False, True, False, True, True, True),
])
def test_smart_solar_live_policy_honours_real_controller_stop_grace(monkeypatch, elapsed, flag, started, optimizer_pause, settled, should_stop, backend, physical):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
        active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule_solar_surplus')
    assert lease
    runtime = {'active': True, 'active_profile_id': 'shared_ev_profile_a', 'charging_started': started,
        'current_amps': 6 if started else 0, 'smart_solar_stop_delay_elapsed': elapsed,
        'smart_solar_optimizer_pause': optimizer_pause,
        'params': {'owner_mode': 'smart_schedule_solar_surplus', 'active_logical_vehicle_id': 'shared_ev_profile_a'}}
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    if settled:
        hass.states.get('sensor.connected_vehicle').last_changed = now
        lease['session_id'] = runtime['session_id'] = 'settled'
        runtime['_shared_confirmed_pause'] = (now, lease, 'settled')
        hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = SimpleNamespace(_enabled=True)
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.should_charge_now = AsyncMock(return_value=(True, 'planned', 'solar_surplus'))
    planner._is_grid_charging_blocked_at = lambda *args: False
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._get_solar_surplus_config = AsyncMock(return_value={})
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._stop_charging = AsyncMock(return_value=False)
    executor._start_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a', target_soc=80)
    state = executor.get_state('shared_ev_profile_a')
    state.is_charging = flag
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings,
        {'battery_soc': 80, 'solar_power': 0, 'load_power': 1000, 'grid_power': 1000}, 10))
    assert executor._stop_charging.await_count == int(should_stop), state.last_decision_reason
    if settled:
        assert actions._shared_smart_intent(hass, entry, physical, runtime['params']) is False
        assert actions._shared_smart_intent(hass, entry, physical, runtime['params'], for_planning=True) is None
        assert 'current Smart Solar allocation' in state.last_decision_reason
        executor._start_charging.assert_not_awaited()
    elif optimizer_pause:
        assert state.last_decision == 'waiting'
        assert 'Solar controller paused' in state.last_decision_reason
        assert state.is_charging is flag  # Keep ownership bookkeeping unchanged.
        runtime['target_amps'] = 6
        asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings,
            {'battery_soc': 80, 'solar_power': 0, 'load_power': 1000, 'grid_power': 1000}, 10))
        assert state.last_decision == 'charging'  # Positive target is not a 0 A hold.
        executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_running_paid_smart_reads_the_canonical_physical_charger(monkeypatch, backend):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import Mock
    from test_shared_pause_evac_behavior import setup
    from test_shared_loadpoint_action_guard import _Entry

    actions = importlib.import_module('power_sync.automations.actions')
    monkeypatch.setitem(actions._dynamic_ev_state, _Entry().entry_id, {})
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    params.update(owner_mode='smart_schedule', sigenergy_charger_type='evac', shared_loadpoint_binding=True)
    params.pop('vehicle_id', None)
    runtime.update(session_id='test-paid', current_amps=6, charging_started=True, ownership=lease)
    lease.update(owner_mode='smart_schedule', session_id='test-paid')
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})
    shared = importlib.import_module('power_sync.automations.shared_loadpoint')
    monkeypatch.setattr(shared, 'resolve_shared_profile_soc', lambda *args: SimpleNamespace(value=40))
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(actions, '_running_charger_confirms_availability', lambda *args: True)
    slot = Mock(return_value=(None, profile, 0, 1.38))
    monkeypatch.setattr(actions, '_optimizer_ev_slot', slot)
    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.should_charge_now = AsyncMock(return_value=(True, 'planned', 'grid_offpeak'))
    planner._is_grid_charging_blocked_at = lambda _: False
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, target_soc=80)
    state = executor.get_state(profile)
    state.is_charging = True
    state.current_plan = SimpleNamespace(windows=[], target_time=None)
    state.last_plan_update = ev_planner._ha_local_now_naive()
    asyncio.run(executor._evaluate_vehicle(profile, settings,
        {'battery_soc': 80, 'solar_power': 0, 'load_power': 1000, 'grid_power': 1000}, 10))
    assert any(call.args[2:] == (physical, params) for call in slot.call_args_list), state.last_decision_reason
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_price_level_false_flag_stops_matching_owner_on_price_denial(monkeypatch, backend, physical):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy',
        'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
        active_profile_id='shared_ev_profile_a', owner_mode='price_level_opportunity')
    assert lease
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, 'Price too high', ''))
    executor._stop_charging = AsyncMock(return_value=False)
    executor.apply_preserve_home_battery = AsyncMock()
    asyncio.run(executor.evaluate_all_vehicles(40))
    executor._stop_charging.assert_awaited_once_with('Price too high', vehicle_vin='shared_ev_profile_a')


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_smart_schedule_target_false_flag_retains_pending_stop(monkeypatch, backend, physical):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    assert ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
        active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule')
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._get_vehicle_soc = AsyncMock(return_value=80)
    executor._stop_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a', target_soc=80)
    state = executor.get_state('shared_ev_profile_a')
    asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings, {}, None))
    executor._stop_charging.assert_awaited_once()
    assert state.last_decision == 'complete'
    assert 'stop unconfirmed' in state.last_decision_reason
    assert state.is_charging is False
    # Simulate the existing pending-stop finalizer removing the exact lease.
    ownership.get_ev_ownerships(hass, entry).pop(physical)
    executor._stop_charging.reset_mock()
    asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings, {}, None))
    executor._stop_charging.assert_not_awaited()
    assert state.last_decision == 'complete'
    assert 'stop unconfirmed' not in state.last_decision_reason


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('case,waiting', [
    ('standalone_hold', True), ('shared_hold', True), ('shared_unconfirmed', False),
    ('standalone_draw', False), ('shared_draw', False),
    ('starting', False), ('stopping', False), ('replacement', False),
])
def test_smart_grid_zero_hold_status_preserves_controller_ownership(monkeypatch, backend, physical, case, waiting):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from typing import Any, cast

    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    shared = case.startswith('shared_')
    profile = 'shared_ev_profile_a' if shared else physical
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank', 'sensor.charger_power': '1500'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
        'sigenergy_charger_host': 'charger.invalid'}
    if shared:
        entry.options.update(shared_loadpoint_connected_vehicle_entity='sensor.connected_vehicle',
            shared_loadpoint_profile_a_name='Tank', shared_loadpoint_profile_a_state='tank',
            shared_loadpoint_profile_b_name='Future', shared_loadpoint_profile_b_state='future')
        hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=2)
        lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
            active_profile_id=profile, owner_mode='smart_schedule')
        assert lease
        lease['session_id'] = 'grid-session'
    else:
        lease = ownership.claim_ev_ownership(hass, entry, physical, owner='powersync',
            owner_mode='smart_schedule', session_id='grid-session')
    assert lease
    runtime = {'active': True, 'active_profile_id': profile if shared else None,
        'session_id': 'old-session' if case == 'replacement' else 'grid-session',
        'current_amps': 0, 'target_amps': 6 if case == 'starting' else 0,
        'params': {'owner_mode': 'smart_schedule', 'dynamic_mode': 'battery_target', 'charger_type': backend,
                   'sigenergy_charger_type': 'evac', 'active_logical_vehicle_id': profile if shared else None}}
    if case in {'shared_hold', 'shared_draw'}:
        runtime['_shared_confirmed_pause'] = (now - timedelta(minutes=1), lease, 'grid-session')
    if case.endswith('_draw'):
        if backend == 'generic':
            entry.options['generic_charger_power_entity'] = 'sensor.charger_power'
            sample = hass.states.get('sensor.charger_power')
            sample.attributes = {'unit_of_measurement': 'W'}
            sample.last_reported = now
        else:
            entry_data = cast(dict[str, Any], hass.data['power_sync'][entry.entry_id])
            entry_data['observed_sigenergy_charger_state'] = SimpleNamespace(
                charger_type='evac', status='c2', is_connected=True, is_charging=True, power_kw=1.5,
            )
            entry_data['observed_sigenergy_charger_state_at'] = now
    if case == 'stopping':
        runtime['pending_stop'] = {'reason': 'unconfirmed stop'}
    monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, {physical: runtime})

    planner = ev_planner.ChargingPlanner(hass, entry)
    planner.should_charge_now = AsyncMock(return_value=(True, 'planned grid slot', 'grid_offpeak'))
    planner._is_grid_charging_blocked_at = lambda *args: False
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._get_vehicle_soc = AsyncMock(return_value=40)
    executor._get_solar_surplus_config = AsyncMock(return_value={})
    executor._resolve_effective_charger_capability = AsyncMock(return_value=None)
    executor._start_charging = AsyncMock(return_value=False)
    executor._stop_charging = AsyncMock(return_value=False)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, charger_type=backend, target_soc=80)
    executor._settings[profile] = settings
    state = executor.get_state(profile)
    state.is_charging = True
    state.current_plan = ev_planner.ChargingPlan(
        vehicle_id=profile, current_soc=40, target_soc=80, energy_needed_kwh=16, target_time=None, windows=[],
    )
    state.last_plan_update = ev_planner._ha_local_now_naive()
    asyncio.run(executor._evaluate_vehicle(profile, settings,
        {'battery_soc': 70, 'solar_power': 0, 'load_power': 1200, 'grid_power': 1200}, 10))

    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
    assert state.is_charging  # Controller retained independently of the displayed result.
    assert state.last_decision == ('waiting' if waiting else 'charging')
    projected = executor.get_all_states()[profile]
    assert projected['is_charging'] is not waiting
    assert projected['last_decision'] == state.last_decision
    if case == 'shared_draw':
        assert actions._shared_smart_pause_without_draw(hass, entry, profile)  # Control is unchanged.
    if waiting:
        assert projected['last_decision_reason'] == 'Held at 0 A: waiting to resume grid charging'


def test_smart_schedule_records_reached_target_decision(monkeypatch):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
                     'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
                     'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
                     'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    events = []
    class Observer:
        def emit(self, stream, event):
            events.append(event)
    hass.data['power_sync']['entry-1']['decision_diagnostics'] = Observer()
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._get_vehicle_soc = AsyncMock(return_value=80)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a', target_soc=80)
    asyncio.run(executor._evaluate_vehicle('shared_ev_profile_a', settings, {}, 25))
    event = next(e for e in events if e['event'] == 'smart_schedule_decision')
    assert event['reported_state'] == 'complete' and event['target_soc'] == 80
    assert event['price_cents'] == 25


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_scheduled_false_flag_stops_matching_owner_outside_window(monkeypatch, backend, physical):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    assert ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
        active_profile_id='shared_ev_profile_a', owner_mode='scheduled')
    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, 'Outside schedule', ''))
    executor._stop_charging = AsyncMock(return_value=False)
    executor.apply_preserve_home_battery = AsyncMock()
    asyncio.run(executor.evaluate(40))
    executor._stop_charging.assert_awaited_once_with('Outside schedule')


@pytest.mark.parametrize('selection', ['unknown', 'future'])
def test_scheduled_does_not_stop_unselected_owner(monkeypatch, selection):
    hass = _FakeHass(states={'sensor.connected_vehicle': selection})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    assert ownership.acquire_shared_loadpoint_ownership(hass, entry, 'generic_ev',
        active_profile_id='shared_ev_profile_a', owner_mode='scheduled')
    executor = ev_planner.ScheduledChargingExecutor(hass, entry)
    executor.get_charging_decision = AsyncMock(return_value=(False, 'Outside schedule', ''))
    executor._stop_charging = AsyncMock(return_value=False)
    executor.apply_preserve_home_battery = AsyncMock()
    asyncio.run(executor.evaluate(40))
    executor._stop_charging.assert_not_awaited()


def test_smart_stop_only_stops_disabled_but_never_evaluates_enabled(monkeypatch):
    hass = _FakeHass()
    entry = _FakeConfigEntry()
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings['disabled'] = ev_planner.AutoScheduleSettings(enabled=False, vehicle_id='disabled')
    executor._settings['enabled'] = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='enabled')
    executor.get_state('disabled').is_charging = True
    executor._stop_charging = AsyncMock(return_value=True)
    executor._evaluate_vehicle = AsyncMock()
    executor._save_cached_soc_if_needed = AsyncMock()
    asyncio.run(executor.evaluate({}, stop_only=True))
    executor._stop_charging.assert_awaited_once()
    executor._evaluate_vehicle.assert_not_awaited()


def test_disabled_smart_schedule_false_flag_stops_matching_owner(monkeypatch):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    assert ownership.acquire_shared_loadpoint_ownership(hass, entry, 'generic_ev',
        active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule')
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings['shared_ev_profile_a'] = ev_planner.AutoScheduleSettings(enabled=False, vehicle_id='shared_ev_profile_a')
    executor._stop_charging = AsyncMock(return_value=False)
    executor._save_cached_soc_if_needed = AsyncMock()
    asyncio.run(executor.evaluate({}))
    executor._stop_charging.assert_awaited_once()


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('owner,profile,selected,expected', [
    ('price_level_opportunity', 'shared_ev_profile_a', 'tank', True),
    ('scheduled', 'shared_ev_profile_a', 'tank', False),
    ('price_level_opportunity', 'shared_ev_profile_b', 'tank', False),
    ('price_level_opportunity', 'shared_ev_profile_a', 'unknown', False),
    (None, None, 'tank', False),
    ('external', 'shared_ev_profile_a', 'tank', False),
])
def test_matching_mode_uses_exact_selected_owner(backend, physical, owner, profile, selected, expected):
    hass = _FakeHass(states={'sensor.connected_vehicle': selected})
    entry = _FakeConfigEntry()
    entry.options = {
        'generic_charger_enabled': backend == 'generic',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future',
    }
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    if owner == 'external':
        ownership.claim_ev_ownership(hass, entry, physical, owner='external', owner_mode='price_level', extra={'active_profile_id': profile})
    elif owner:
        assert ownership.acquire_shared_loadpoint_ownership(hass, entry, physical, active_profile_id=profile, owner_mode=owner)
    assert ev_planner._matching_shared_mode_owner(hass, entry, 'shared_ev_profile_a', 'price_level') is expected


@pytest.mark.parametrize('location,plugged', [('away', True), ('home', False)])
def test_disabled_smart_true_flag_preserves_original_stop_and_restore(monkeypatch, location, plugged):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    assert ownership.acquire_shared_loadpoint_ownership(hass, entry, 'generic_ev',
        active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule')
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value=location))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=plugged))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings['shared_ev_profile_a'] = ev_planner.AutoScheduleSettings(enabled=False, vehicle_id='shared_ev_profile_a')
    state = executor.get_state('shared_ev_profile_a')
    state.is_charging = True
    state.curtailment_override_active = True
    executor._stop_charging = AsyncMock(return_value=False)
    executor._restore_curtailment = AsyncMock()
    executor._save_cached_soc_if_needed = AsyncMock()
    asyncio.run(executor.evaluate({}))
    executor._stop_charging.assert_awaited_once()
    executor._restore_curtailment.assert_awaited_once()


@pytest.mark.parametrize('location,plugged', [('away', True), ('home', False)])
def test_disabled_smart_false_flag_does_not_stop_away_or_unplugged(monkeypatch, location, plugged):
    hass = _FakeHass(states={'sensor.connected_vehicle': 'tank'})
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True,
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Tank', 'shared_loadpoint_profile_a_state': 'tank',
        'shared_loadpoint_profile_b_name': 'Future', 'shared_loadpoint_profile_b_state': 'future'}
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, 'generic_ev',
        active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule')
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value=location))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=plugged))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings['shared_ev_profile_a'] = ev_planner.AutoScheduleSettings(enabled=False, vehicle_id='shared_ev_profile_a')
    executor._save_cached_soc_if_needed = AsyncMock()
    asyncio.run(executor.evaluate({}))
    assert ownership.get_ev_ownership(hass, entry, 'generic_ev')[1] is lease


@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('mode', ['scheduled', 'price_level', 'smart_schedule'])
def test_lease_only_mode_stop_fences_until_observed(monkeypatch, caplog, backend, physical, mode):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from test_shared_stop_storage import Store
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')

    async def scenario():
        actions._dynamic_ev_state.clear()
        hass, entry = _Hass(), _Entry()
        hass.states.async_all = lambda: []
        entry.options = dict(entry.options)
        if backend == 'sigenergy':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
        hass.data['power_sync'][entry.entry_id]['automation_store'] = Store()
        states, original = {}, hass.states.get
        hass.states.get = lambda key: states.get(key) or original(key)
        calls = []
        if backend == 'sigenergy':
            class Controller:
                async def connect(self): return True
                async def stop_charging(self):
                    assert self._shared_write_authorized()
                    calls.append('stop')
                    return True
                async def disconnect(self): pass
                _read_input_registers = AsyncMock(return_value=None)
            controller = Controller()
            monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda config: controller)
        lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
            active_profile_id='shared_ev_profile_a', owner_mode=mode)
        assert lease
        if mode == 'scheduled':
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            executor.get_charging_decision = AsyncMock(return_value=(False, 'Outside schedule', ''))
            executor.apply_preserve_home_battery = AsyncMock()
            await executor.evaluate(40)
        elif mode == 'price_level':
            executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
            executor.get_charging_decision = AsyncMock(return_value=(False, 'Price too high', ''))
            executor.apply_preserve_home_battery = AsyncMock()
            await executor.evaluate_all_vehicles(40)
        else:
            monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
            monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
            executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
            executor._get_vehicle_soc = AsyncMock(return_value=80)
            settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id='shared_ev_profile_a', target_soc=80)
            await executor._evaluate_vehicle('shared_ev_profile_a', settings, {}, None)
        assert (hass.services.async_call.await_count if backend == 'generic' else len(calls)) == 1
        if backend == 'generic':
            hass.services.async_call.assert_awaited_once_with(
                'switch', 'turn_off', {'entity_id': 'switch.shared_ev'}, blocking=True)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
        stop_logs = [r.getMessage() for r in caplog.records if r.name.endswith('ev_decisions')
                     and 'stop requested:' in r.getMessage()]
        assert len(stop_logs) == 1
        assert any(reason in stop_logs[0].lower()
                   for reason in ('outside schedule', 'price too high', 'target'))
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        if backend == 'generic':
            states['sensor.shared_ev_power'] = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc))
        else:
            controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
        actions._dynamic_ev_state.clear()
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['scheduled', 'price_level'])
@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_false_flag_denial_does_not_touch_other_mode_lease(mode, backend, physical):
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    async def scenario():
        actions._dynamic_ev_state.clear()
        hass, entry = _Hass(), _Entry()
        entry.options = dict(entry.options)
        if backend == 'sigenergy':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac')
        lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, physical,
            active_profile_id='shared_ev_profile_a', owner_mode='smart_schedule')
        assert lease
        if mode == 'scheduled':
            executor = ev_planner.ScheduledChargingExecutor(hass, entry)
            executor.get_charging_decision = AsyncMock(return_value=(False, 'Outside schedule', ''))
            executor.apply_preserve_home_battery = AsyncMock()
            await executor.evaluate(40)
        else:
            executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
            executor.get_charging_decision = AsyncMock(return_value=(False, 'Price too high', ''))
            executor.apply_preserve_home_battery = AsyncMock()
            await executor.evaluate_all_vehicles(40)
        assert hass.services.async_call.await_count == 0
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['replace', 'mutate', 'session'])
def test_lease_only_stop_rechecks_owner_after_wait(monkeypatch, change):
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    actions = importlib.import_module('power_sync.automations.actions')
    ownership = importlib.import_module('power_sync.automations.ev_ownership')
    async def scenario():
        actions._dynamic_ev_state.clear()
        hass, entry = _Hass(), _Entry()
        lease = ownership.acquire_shared_loadpoint_ownership(hass, entry, 'generic_ev',
            active_profile_id='shared_ev_profile_a', owner_mode='scheduled')
        original = actions._action_stop_ev_charging
        async def changed_owner(*args):
            if change == 'replace':
                ownership.claim_ev_ownership(hass, entry, 'generic_ev', owner='powersync',
                    owner_mode='smart_schedule', extra={'active_profile_id': 'shared_ev_profile_a'})
            elif change == 'mutate':
                lease['owner_mode'] = 'smart_schedule'
            else:
                lease['session_id'] = 'new-session'
            return await original(*args)
        monkeypatch.setattr(actions, '_action_stop_ev_charging', changed_owner)
        executor = ev_planner.ScheduledChargingExecutor(hass, entry)
        executor.get_charging_decision = AsyncMock(return_value=(False, 'Outside schedule', ''))
        executor.apply_preserve_home_battery = AsyncMock()
        await executor.evaluate(40)
        assert hass.services.async_call.await_count == 0
        assert not actions.is_shared_stop_fenced(hass, entry, 'generic_ev')
        current = ownership.get_ev_ownership(hass, entry, 'generic_ev')[1]
        assert current['session_id'] == 'new-session' if change == 'session' else current['owner_mode'] == 'smart_schedule'
    asyncio.run(scenario())
