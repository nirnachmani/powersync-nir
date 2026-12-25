"""Check coordinated Price Level/Scheduled at the actual charger write boundary."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_grid_charge_commitment import _RecordingEvac, _charger_writes
from test_ev_price_level_ownership import ev_planner as planner
from test_external_override_cycle_lifecycle import PROFILE, actions, cycle_callback, ownership
from test_shared_loadpoint_action_guard import _Entry, _Hass, _generic_params
from test_shared_stop_storage import Store


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', [
    'override', 'both-deny', 'yield', 'yield-both-deny', 'yield-idle', 'pending-stop',
    'price-level-demand-blocked', 'readback-unknown', 'standalone',
    'yield-price-level-external', 'yield-price-level-idle',
])
def test_scheduled_external_arbitration(monkeypatch, backend, case):
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    monkeypatch.setattr(actions, '_dynamic_ev_state', {})
    price_level_only = case.startswith('yield-price-level-')
    idle = case.endswith('-idle')
    now = datetime.now(timezone.utc).replace(hour=7 if price_level_only else 5, minute=30)
    shared = case != 'standalone'
    yields = case.startswith('yield')
    price = 20. if case.endswith('both-deny') else 5.
    hass, entry = _Hass(), _Entry()
    hass.states.async_all = lambda *args: []
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(seconds=10)
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    if backend == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid'}
    if not shared:
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
    params = {**_generic_params(), 'charger_type': backend, 'vehicle_id': PROFILE if shared else physical,
              'external_control_policy': 'yield' if yields else 'override', 'solar_charging_enabled': False}
    site = hass.data['power_sync'][entry.entry_id]
    site['automation_store'] = Store({
        'automations': [], 'vehicle_charging_configs': [params],
        'scheduled_charging': {'enabled': True, 'start_time': '00:00', 'end_time': '06:00', 'max_price_cents': 8},
        'price_level_charging': {'enabled': True, 'home_battery_minimum': 50 if price_level_only else 90,
                                 'opportunity_price_cents': 10},
        'solar_surplus_config': {'enabled': False},
    })
    site['battery_energy_coordinator'] = SimpleNamespace(data={'battery_level': 71})
    if case == 'price-level-demand-blocked':
        site['demand_charge_coordinator'] = SimpleNamespace(enabled=True, _is_in_peak_period=lambda _: True)

    # Keep the observation timestamp tied to the test run, independently of
    # the local wall-clock tariff window used by the two executors.
    observed_at = datetime.now(timezone.utc)
    ev_watts = 0 if idle else 6600
    measured = SimpleNamespace(state=str(ev_watts), attributes={'unit_of_measurement': 'W'}, last_reported=observed_at)
    get = hass.states.get
    states = {'sensor.shared_ev_power': measured}
    if not ev_watts:
        states[entry.options['generic_charger_switch_entity']] = SimpleNamespace(state='off', attributes={})
    hass.states.get = lambda key: states.get(key) or get(key)
    observation = SimpleNamespace(charger_type='evac', is_connected=True, is_charging=bool(ev_watts),
                                  raw_state=5 if ev_watts else 2, power_kw=ev_watts / 1000)
    meter = AsyncMock(return_value=observation)
    controller = _RecordingEvac()
    if not shared:
        controller._shared_write_authorized = lambda: True  # Standalone has no shared write guard.
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=ev_watts / 1000))
    monkeypatch.setattr(planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(planner, 'get_auto_schedule_executor', lambda: None)
    monkeypatch.setattr(planner.dt_util, 'now', lambda: now, raising=False)
    live = {'battery_soc': 71., 'solar_power': 0., 'grid_power': 7500., 'battery_power': 0.,
            'load_power': 7500., 'ev_power': ev_watts, 'site_measured_at': observed_at}
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
    monkeypatch.setattr(actions, '_get_initial_smart_schedule_live_status', AsyncMock(return_value=live))
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', AsyncMock(return_value=(True, 'meter')))
    from power_sync.automations import ev_pricing, live_status
    monkeypatch.setattr(live_status, 'site_live_status', lambda *_: (live, None, None))
    monkeypatch.setattr(ev_pricing, 'get_automation_import_price', lambda *args, **kwargs: price)
    price_executor = planner.PriceLevelChargingExecutor(hass, entry)
    scheduled_executor = planner.ScheduledChargingExecutor(hass, entry)
    if price_level_only:
        # Observe the real preclaim, not just the price policy's allowed vote.
        preclaim = AsyncMock(wraps=planner._start_coordinated_charging)
        monkeypatch.setattr(planner, '_start_coordinated_charging', preclaim)
    monkeypatch.setattr(planner, '_price_level_executor', price_executor)
    monkeypatch.setattr(planner, '_scheduled_charging_executor', scheduled_executor)
    coordinator = planner.EVChargingModeCoordinator(hass, entry)
    monkeypatch.setattr(planner, 'get_ev_charging_coordinator', lambda: coordinator)
    cycle = cycle_callback(hass, entry, dt_util=SimpleNamespace(utcnow=lambda: observed_at),
                           automation_engine=SimpleNamespace(async_evaluate_all=AsyncMock(return_value=0)),
                           get_current_price_from_tariff_schedule=None,
                           _read_sigenergy_charger_state_for_entry=lambda *args: meter())

    def writes():
        return _charger_writes(hass, controller, backend)

    def lease():
        return ownership.get_ev_ownership(hass, entry, physical)[1]

    async def run():
        nonlocal price
        prior_lease = None
        if case == 'pending-stop':
            price = 20.
            await cycle(observed_at)
            assert writes() == [('turn_off', None)] and actions.is_shared_stop_fenced(hass, entry, physical)
            prior_lease = lease()
            price = 5.
        if case == 'readback-unknown':
            measured.last_reported = observed_at - timedelta(hours=1)
            meter.return_value = None
        await cycle(observed_at)
        reason = price_executor._state.last_decision_reason
        if price_level_only:
            assert price_executor._state.last_decision == 'wants_charge'
            assert scheduled_executor._state.last_decision_reason.startswith('Outside schedule')
            (call,) = preclaim.await_args_list
            assert call.kwargs['owner_mode'] == 'price_level_opportunity'
            assert call.kwargs['vehicle_vin'] == PROFILE
        else:
            assert ('demand peak' if case == 'price-level-demand-blocked' else 'minimum') in reason

        if case == 'pending-stop':
            assert writes() == [('turn_off', None)] and actions.is_shared_stop_fenced(hass, entry, physical)
            assert lease() is prior_lease and prior_lease['owner'] == 'external'
            assert not scheduled_executor._state.is_charging
        elif yields and not idle:
            external = lease()
            assert writes() == [], f"owner_mode={(external or {}).get('owner_mode')}"
            assert external and external['owner'] == 'external' and external['active_profile_id'] == PROFILE
            if case == 'yield':
                assert not scheduled_executor._state.is_charging
                measured.last_reported = observed_at - timedelta(hours=1)
                meter.return_value = None
                await cycle(observed_at)
                assert writes() == [] and lease() is external
        elif case == 'both-deny':
            assert writes() == [('turn_off', None)] and actions.is_shared_stop_fenced(hass, entry, physical)
        else:
            if case == 'readback-unknown':
                context = site['_shared_loadpoint_cycle_context']
                assert context['physical_active'] is None and context['origin'] == 'unknown'
            assert [kind for kind, _ in writes()] == (
                ['set_value'] if backend == 'generic' and not idle else ['set_value', 'turn_on']
            )
            assert lease() and lease()['owner_mode'] == ('price_level_opportunity' if price_level_only else 'scheduled')

    asyncio.run(run())
