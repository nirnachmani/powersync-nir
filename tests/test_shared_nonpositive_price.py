"""Shared Price-Level at nonpositive tariffs, from live policy to charger I/O."""
import asyncio
import ast
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from test_ev_load_profile_bucketing import _extract_coordinator_method
from test_ev_price_level_ownership import ev_planner
from test_shared_loadpoint_action_guard import _Entry, _Hass, actions
from test_shared_pause_evac_behavior import FakeEvac
from test_shared_stop_storage import Store
from test_sigenergy_ev_charger import charger_module


class _PowerReportBus:
    """Mirror HA's changed and unchanged StateMachine report deliveries."""

    def __init__(self, telemetry):
        self.telemetry = telemetry
        self.listeners = []

    def async_listen(self, event_type, listener, event_filter=None):
        assert event_filter is not None
        item = event_type, listener, event_filter
        self.listeners.append(item)
        return lambda: self.listeners.remove(item)

    def report(self, entity, value):
        old = self.telemetry.get(entity)
        reported = datetime.now(timezone.utc)
        if old is not None and old.state == value:
            event_type = 'state_reported'
            new = old
            new.last_reported = reported
        else:
            event_type = 'state_changed'
            new = SimpleNamespace(state=value, attributes=old.attributes if old else {}, last_reported=reported)
            self.telemetry[entity] = new
        data = {'entity_id': entity, 'new_state': new}
        for topic, callback, match in self.listeners[:]:
            if topic == event_type and match(data):
                callback(SimpleNamespace(data=data))
        return new


async def _price_status(hass, entry):
    """Call the real authenticated view without booting the HTTP transport."""
    api_file = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/__init__.py'
    handler, = (node for node in ast.parse(api_file.read_text()).body
                if isinstance(node, ast.ClassDef) and node.name == 'PriceLevelChargingStatusView')
    env = {'__name__': 'power_sync', '__package__': 'power_sync',
           'HomeAssistantView': object, 'HomeAssistant': object, 'ConfigEntry': object,
           'web': SimpleNamespace(json_response=lambda result, status=200: (status, result))}
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(api_file), 'exec'), env)
    view = env['PriceLevelChargingStatusView'](hass, entry)
    assert view.url == '/api/power_sync/ev/price_level_charging/status' and view.requires_auth
    code, response = await view.get(None)
    assert code == 200 and response['success']
    return response['status']


async def _solar_status(hass, entry):
    api = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/__init__.py'
    handler, = (node for node in ast.parse(api.read_text()).body
                if isinstance(node, ast.ClassDef) and node.name == 'SolarSurplusStatusView')
    env = {'__name__': 'power_sync', '__package__': 'power_sync', 'DOMAIN': 'power_sync',
           '_LOGGER': logging.getLogger(__name__), 'HomeAssistantView': object, 'HomeAssistant': object,
           'dt_util': SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
           'web': SimpleNamespace(Request=object, Response=object,
                                  json_response=lambda result, status=200: (status, result)),
           '_get_ev_vehicle_status': lambda *_args: {'ev_power_kw': 1.25, 'ev_soc': 60}}
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(api), 'exec'), env)
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry] if domain == 'power_sync' else [])
    view = env['SolarSurplusStatusView'](hass)
    assert view.url == '/api/power_sync/ev/solar_surplus_status' and view.requires_auth
    code, response = await view.get(None)
    assert code == 200 and response['success'] and response['ev_power_kw'] == 1.25, response
    row, = response['vehicles']
    assert row['vehicle_id'] == 'generic_ev' and row['vehicle_name'] == 'Tank'
    return row


async def _shared_charging_display(hass, entry, profile, *, charging, native_reader=None, power_kw=None):
    """Exercise the authenticated vehicle/loadpoint views and downstream projections."""
    api = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/__init__.py'
    names = {
        'EVVehiclesView', 'EVLoadpointStatusView', '_project_shared_logical_vehicles',
        '_generic_charger_observation_from_config', '_generic_charger_charging_state',
        '_kw_from_power_state', '_kw_from_ev_power', '_configured_sigenergy_charger_state',
        '_sigenergy_state_for_ev_display',
        '_configured_sigenergy_charger_capabilities', '_get_ev_display_coordinator', '_ev_display_site_surplus_kw',
    }
    nodes: list[ast.stmt] = [node for node in ast.parse(api.read_text()).body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names]
    assert {getattr(node, 'name', None) for node in nodes} == names
    const = import_module('power_sync.const')

    async def read_native(_entry, _hass):
        assert native_reader is not None
        return await native_reader()

    async def site_observations(*_args):
        return []  # Site accounting isn't the loadpoint charging observer.

    env = dict(vars(const), __name__='power_sync', __package__='power_sync', Any=Any,
               HomeAssistantView=object, HomeAssistant=object, ConfigEntry=object, re=re, json=json,
               dt_util=SimpleNamespace(now=lambda: datetime.now(timezone.utc), utcnow=lambda: datetime.now(timezone.utc)),
               DOMAIN='power_sync', _LOGGER=logging.getLogger(__name__),
               _read_sigenergy_charger_state_for_entry=read_native,
               _get_ev_vehicles_status=lambda *_args: [], _get_ev_load_observations=site_observations,
               normalize_home_power_settings=import_module('power_sync.automations.ev_phase_allocator').normalize_home_power_settings,
               web=SimpleNamespace(Request=object, Response=object, json_response=lambda result, status=200:
                                   SimpleNamespace(status=status, body=json.dumps(result))))
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry] if domain == 'power_sync' else [])
    entry.options[const.CONF_EV_PROVIDER] = 'offline_probe_no_tesla'
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(api), 'exec'), env)
    vehicle_view = env['EVVehiclesView'](hass)
    vehicle_view._get_byd_vehicles = lambda **kwargs: []
    assert vehicle_view.url == '/api/power_sync/ev/vehicles' and vehicle_view.requires_auth
    response = await vehicle_view.get(None)
    payload = json.loads(response.body)
    assert response.status == 200 and payload['success'], payload
    selected, sibling = payload['vehicles']
    assert selected['vehicle_id'] == profile and selected['display_name'] == 'Tank'
    assert sibling['vehicle_id'] == 'shared_ev_profile_b' and sibling['charging_state'] == 'Disconnected'
    assert sibling['charger_power'] is None

    loadpoint_view = env['EVLoadpointStatusView'](hass, entry)
    assert loadpoint_view.url == '/api/power_sync/ev/loadpoints/status' and loadpoint_view.requires_auth
    hass.data['power_sync'][entry.entry_id].pop('ev_display_coordinator', None)
    response = await loadpoint_view.get(None)
    snapshot = json.loads(response.body)
    assert response.status == 200 and snapshot['success'], snapshot
    row, = snapshot['loadpoints']
    assert row['vehicle_id'] == profile and row['vehicle_name'] == 'Tank'
    display = import_module('power_sync.ev_display')
    widget, = display.display_snapshot_to_widgets(snapshot)
    sensor = display.display_snapshot_to_sensor_data(snapshot)
    assert selected['is_plugged_in'] == row['connected'] == widget['is_connected'] == sensor['is_connected']
    assert (selected['charging_state'] == 'Charging') is charging, selected
    assert row['actual_charging'] is widget['is_charging'] is sensor['is_charging'] is charging, row
    assert (row['status'] == 'charging') is charging, row
    if power_kw is not None:
        assert row['current_power_kw'] == selected['charger_power'] == pytest.approx(power_kw)
    return selected, row, snapshot['site']


@pytest.mark.parametrize('backend,tariff,timing,limit_kw,no_grid,expire_start,feedback', [
    *((backend, tariff, timing, limit_kw, no_grid, False, None)
      for backend in ('generic', 'sigenergy') for tariff, timing in ((0, 'charge_now'), (-5, 'optimize_timing'))
      for limit_kw, no_grid in ((1.0, False), (4.0, True), (4.0, False))),
    pytest.param('sigenergy', -5, 'optimize_timing', 4.0, False, True, None, id='evac-expired-start'),
    pytest.param('sigenergy', -5, 'optimize_timing', 4.0, False, False, 'evac-conflict', id='evac-conflict'),
    pytest.param('sigenergy', -5, 'optimize_timing', 4.0, False, False, 'evac-idle', id='evac-idle'),
    *(pytest.param('generic', -5, 'charge_now', 4.0, False, False, feedback, id=f'generic-{feedback}')
      for feedback in ('conflict', 'poll_conflict', 'late_conflict', 'status_only', 'unavailable_meter', 'cached_zero', 'positive_meter',
                       'physical_meter_idle', 'retained_meter', 'retained_meter_own_idle', 'retained_meter_status_only',
                       'retained_meter_outage', 'retained_meter_reconfigured', 'retained_meter_replaced_lease',
                       'retained_meter_selector_bounce', 'lost_meter', 'lost_feedback',
                       'new_status', 'expired_conflict', 'expired_replacement', 'established_outage',
                       'lost_without_conflict', 'between_cycles_no_read', 'between_cycles_with_read',
                       'between_cycles_replacement', 'between_cycles_expired', 'between_cycles_established',
                       'retained_meter_between_cycles_established', 'retained_meter_between_cycles_no_read')),
])
def test_nonpositive_price_requires_usable_site_grant(request, monkeypatch, tmp_path, backend, tariff, timing, limit_kw, no_grid, expire_start, feedback):
    native_module = request.getfixturevalue('charger_module') if feedback else None

    async def scenario():
        retained_meter = bool(feedback and feedback.startswith('retained_meter'))
        between_cycles_pending = bool(feedback and 'between_cycles' in feedback and not feedback.endswith('established'))
        hass, entry = _Hass(profile_a_soc='60'), _Entry()
        physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
        profile = 'shared_ev_profile_a'
        entry.options = {**entry.options, 'price_level_timing': timing,
                         'shared_loadpoint_profile_a_soc_entity': 'sensor.tank_soc'}
        if backend == 'sigenergy':
            entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                                 sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
        start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        now = start + timedelta(minutes=1)
        monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
        hass.states.async_all = lambda: []
        hass.states.get('sensor.connected_vehicle').last_changed = start - timedelta(minutes=1)
        power = SimpleNamespace(state='0', attributes={'unit_of_measurement': 'W'},
                                last_reported=datetime.now(timezone.utc) - timedelta(seconds=10))
        original_get = hass.states.get
        switch = original_get('switch.shared_ev')
        switch.state = 'off'
        power_entity = 'sensor.shared_ev_power'
        telemetry: dict[str, SimpleNamespace | None] = {power_entity: power}
        bus = _PowerReportBus(telemetry)
        unload = []
        if feedback and 'between_cycles' in feedback:
            monkeypatch.setattr(hass, 'bus', bus, raising=False)
            monkeypatch.setattr(entry, 'async_on_unload', unload.append, raising=False)
            monkeypatch.setattr(import_module('homeassistant.core'), 'callback', lambda fn: fn, raising=False)
            ha_const = ModuleType('homeassistant.const')
            vars(ha_const).update(EVENT_STATE_CHANGED='state_changed', EVENT_STATE_REPORTED='state_reported')
            monkeypatch.setitem(sys.modules, 'homeassistant.const', ha_const)
        status = SimpleNamespace(state='connected', attributes={}, last_reported=power.last_reported)
        if feedback and backend == 'generic':
            entry.options['generic_charger_status_entity'] = 'sensor.charger_status'
            telemetry['sensor.charger_status'] = status
            if feedback in ('status_only', 'retained_meter_status_only'):
                entry.options.pop('generic_charger_power_entity')
                telemetry['sensor.shared_ev_power'] = None
            elif feedback == 'unavailable_meter':
                power.state = 'unavailable'
            monkeypatch.setattr(actions, '_GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS', .03 if feedback == 'poll_conflict' else 0)
        meter_drop_queued = False

        def feedback_state(entity_id):
            nonlocal meter_drop_queued
            if (feedback == 'poll_conflict' and not meter_drop_queued and entity_id == 'sensor.shared_ev_power'
                    and switch.state == 'on'):
                meter_drop_queued = True
                asyncio.get_running_loop().call_soon(setattr, power, 'state', 'unavailable')
            return telemetry[entity_id] if entity_id in telemetry else original_get(entity_id)

        hass.states.get = feedback_state
        if feedback == 'poll_conflict':
            monkeypatch.setattr(actions, '_GENERIC_START_CONFIRMATION_POLL_SECONDS', .001)
        live = {'battery_soc': 85, 'battery_power': 0, 'solar_power': 0, 'grid_power': 500,
                'load_power': 500, 'ev_power': 0}
        monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
        monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
        monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
        monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
        monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
        monkeypatch.setattr(actions, '_send_expo_push', AsyncMock())
        controller = FakeEvac()
        observe = SimpleNamespace(fresh=True, charging=False, power_kw=0.)
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda *_: controller)
        monkeypatch.setattr(actions, '_observe_shared_loadpoint_for_direct_lease', AsyncMock(return_value=observe))
        amperage = 0
        async def ha_call(domain, service, data, **kwargs):
            nonlocal amperage
            if domain == 'number':
                amperage = data['value']
            elif (domain, service) == ('switch', 'turn_on'):
                switch.state = 'on'
                if feedback:
                    status.state, status.last_reported = 'charging', datetime.now(timezone.utc)
                if feedback in (None, 'positive_meter', 'physical_meter_idle', 'conflict', 'poll_conflict',
                                'between_cycles_established') or (
                        retained_meter and not between_cycles_pending and feedback != 'retained_meter_status_only'):
                    power.state = '0' if feedback in ('conflict', 'poll_conflict') else str(amperage * 230)
                    power.last_reported = datetime.now(timezone.utc)
            elif (domain, service) == ('switch', 'turn_off'):
                switch.state = 'off'
        hass.services.async_call.side_effect = ha_call

        store = Store()
        store._data.update(solar_surplus_config={'enabled': True}, price_level_charging={
            'enabled': True, 'recovery_soc': 50, 'recovery_price_cents': 10, 'opportunity_price_cents': 5,
            'no_grid_import': no_grid,
        }, vehicle_charging_configs=[{'vehicle_id': profile, 'charger_type': backend,
                                        'max_amps': 32, 'min_amps': 6, 'voltage': 230, 'phases': 1}])
        if retained_meter:
            telemetry['sensor.retained_profile_meter'] = SimpleNamespace(
                state='0', attributes={'unit_of_measurement': 'W'}, last_reported=datetime.now(timezone.utc),
            )
            store._data['vehicle_charging_configs'][0]['charger_power_entity'] = 'sensor.retained_profile_meter'
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _schedule_settings_reoptimization=Mock(), _config=SimpleNamespace(interval_minutes=60),
            _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None,
            _current_schedule=None, _get_current_action=lambda: None)
        data = hass.data['power_sync'][entry.entry_id]
        data.update(automation_store=store, amber_prices={'import_cents': tariff}, optimization_coordinator=coordinator)
        from test_pending_charging_sessions import _manager
        _, manager = _manager(tmp_path)
        data['session_manager'] = manager
        monkeypatch.setattr(import_module('power_sync.automations.ev_charging_session'), 'get_session_manager', lambda: manager)
        executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
        executor._get_home_battery_soc = AsyncMock(return_value=85)
        executor._get_ev_soc = AsyncMock(return_value=60)
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)

        def begin(active):
            actions._begin_automated_shared_loadpoint_cycle(hass, entry)
            data['_shared_loadpoint_cycle_context'] = {'binding_id': physical,
                'active_profile_id': profile, 'physical_active': active}

        begin(False)
        # Trap any attempted pre-grant start without waiting on a transport
        # confirmation. The post-adoption evaluation uses the real start.
        with monkeypatch.context() as pre_grant:
            start_attempt = AsyncMock(return_value=False)
            pre_grant.setattr(ev_planner, '_start_coordinated_charging', start_attempt)
            assert (await executor.evaluate_all_vehicles(tariff))[profile][0]
            assert data.get('_shared_opportunity_request'), 'eligible nonpositive Price-Level was not queued for the site solve'
            start_attempt.assert_not_awaited()
        request = data['_shared_opportunity_request']
        assert request['mode'] == 'price_level_opportunity'
        coordinator._schedule_settings_reoptimization.assert_called_once()
        hass.services.async_call.assert_not_awaited()
        controller.start_charging.assert_not_awaited()
        timestamps = [start + timedelta(hours=i) for i in range(8)]
        optimizer = import_module('power_sync.optimization.battery_optimizer').BatteryOptimizer(
            capacity_wh=40000, max_charge_w=0, max_discharge_w=0,
            max_grid_import_w=limit_kw * 1000, backup_reserve=.05, interval_minutes=60, horizon_hours=8)

        def publish(first_price, *, constrained=False):
            plans = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, None, timestamps)
            assert len(plans) == 1 and plans[0].vehicle_id == profile
            assert plans[0].allow_grid[0] is not no_grid
            coordinator._pending_ev_charge_plan = plans
            result = optimizer.optimize(import_prices=[first_price / 100] + [.30] * 7, export_prices=[0.] * 8,
                solar_forecast=[0.] * 8, load_forecast=[3.5 if constrained else .5] + [.5] * 7, current_soc=.85,
                schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
            assert result.feasible and not result.degraded
            allocated = result.ev_charge_by_vehicle_w[profile][0]
            assert allocated == pytest.approx(3500 if limit_kw == 4.0 and not no_grid and not constrained else 0, abs=1)
            coordinator._current_schedule = result.schedule
            coordinator._get_current_action = lambda: result.schedule.actions[0]
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            return coordinator._adopted_shared_opportunity

        assert publish(tariff)['request'] is request
        begin(False)
        await executor.evaluate_all_vehicles(tariff)
        if limit_kw == 1.0 or no_grid:
            hass.services.async_call.assert_not_awaited()
            controller.start_charging.assert_not_awaited()
            assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
            return
        if feedback and backend == 'generic':
            reconcile = import_module('power_sync.automations.external_session_reconciler').reconcile_selected_shared_loadpoint_cycle
            calls = lambda: [item.args[:2] for item in hass.services.async_call.await_args_list]
            assert calls().count(('switch', 'turn_on')) == 1
            if between_cycles_pending:
                session = manager.active_sessions[physical]
                receipt = data['_shared_start_receipts'][physical]
                assert session.pending and 'contradicted_at' not in receipt
                if feedback == 'between_cycles_replacement':
                    ownership = import_module('power_sync.automations.ev_ownership')
                    replacement = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled',
                        session_id='replacement', extra={'active_profile_id': profile})
                    assert replacement is not receipt['lease']
                    bus.report(power_entity, '0')
                    assert len(bus.listeners) == 2
                    assert 'contradicted_at' not in receipt
                    assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
                    actions._send_expo_push.assert_not_awaited()
                    assert ('switch', 'turn_off') not in calls()
                    return
                if feedback == 'between_cycles_with_read':
                    power.state = '3500'  # Exercise state_changed rather than an unchanged 0 W report.
                low = bus.report(power_entity, '0')
                assert status.last_reported < low.last_reported
                if feedback == 'between_cycles_with_read':
                    assert not (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                    await _shared_charging_display(hass, entry, profile, charging=False, power_kw=0)
                bus.report(power_entity, 'unavailable')
                if retained_meter:
                    bus.report('sensor.retained_profile_meter', '0')  # Not the configured physical feedback.
                price = await _price_status(hass, entry)
                assert not price['vehicle_states'][profile]['is_charging'], price
                await _shared_charging_display(hass, entry, profile, charging=False)
                cycle = await reconcile(hass, entry)
                assert cycle['physical_active'] is None and session.pending
                assert manager.active_sessions[physical] is session
                assert receipt['contradicted_at'] == low.last_reported
                actions._send_expo_push.assert_not_awaited()
                assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
                if feedback == 'between_cycles_expired':
                    receipt['at'] -= timedelta(seconds=91)
                    await reconcile(hass, entry)
                    assert actions.is_shared_stop_fenced(hass, entry, physical)
                    await actions.async_reconcile_pending_shared_stops(hass, entry)
                    assert actions.is_shared_stop_fenced(hass, entry, physical)
                    assert calls().count(('switch', 'turn_off')) == 1
                    bus.report(power_entity, '0')
                    await actions.async_reconcile_pending_shared_stops(hass, entry)
                    assert not actions.is_shared_stop_fenced(hass, entry, physical)
                    assert physical not in manager.active_sessions
                    actions._send_expo_push.assert_not_awaited()
                    return
                if feedback.endswith('no_read'):
                    bus.report('sensor.charger_status', 'charging')  # New status during the outage.
                else:
                    bus.report(power_entity, '3450')
                assert (await reconcile(hass, entry))['physical_active'] is True
                await reconcile(hass, entry)
                assert manager.active_sessions[physical] is session and not session.pending
                assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
                actions._send_expo_push.assert_awaited_once()
                cleanup, = unload
                cleanup()
                assert not bus.listeners
                return
            late_conflicts = ('late_conflict', 'lost_meter', 'lost_feedback', 'new_status',
                              'expired_conflict', 'expired_replacement')
            if feedback in late_conflicts:
                # Status was valid when observed; a meter reports low draw before
                # the pending history session has been reconciled.
                power.last_reported = datetime.now(timezone.utc)
                if feedback == 'late_conflict':
                    runtime = actions._dynamic_ev_state[entry.entry_id][physical]
                    before = calls()
                    assert not await actions._set_vehicle_amps(hass, entry, physical, 13, runtime['params'])
                    assert calls() == before, 'new contradictory evidence must block positive writes before reconciliation'
            if feedback == 'lost_without_conflict':
                status.state = power.state = 'unavailable'
            context = await reconcile(hass, entry)
            state = executor.get_state()['vehicle_states'][profile]
            if feedback in ('late_conflict', 'status_only', 'cached_zero', 'positive_meter'):
                await _shared_charging_display(hass, entry, profile, charging=feedback != 'late_conflict',
                    power_kw={'late_conflict': 0, 'positive_meter': 3.45}.get(feedback))
            if feedback in ('conflict', 'poll_conflict', 'lost_without_conflict', *late_conflicts):
                assert state['is_charging'] is False and state['last_decision'] == 'waiting', state
                assert context['physical_active'] is not True
                actions._send_expo_push.assert_not_awaited()
                runtime = actions._dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
                assert '_shared_charging_observation' not in runtime
                if feedback in ('conflict', 'poll_conflict'):
                    if feedback == 'poll_conflict':
                        assert meter_drop_queued and power.state == 'unavailable'
                    assert calls().count(('switch', 'turn_off')) == 1
                    assert actions.is_shared_stop_fenced(hass, entry, physical)
                    await actions.async_reconcile_pending_shared_stops(hass, entry)
                    assert actions.is_shared_stop_fenced(hass, entry, physical), 'pre-Stop 0 W cannot settle the fence'
                    await executor.evaluate_all_vehicles(tariff)
                    assert calls().count(('switch', 'turn_on')) == 1
                    power.state, power.last_reported = '0', datetime.now(timezone.utc)
                    await actions.async_reconcile_pending_shared_stops(hass, entry)
                    assert not actions.is_shared_stop_fenced(hass, entry, physical)
                    actions._send_expo_push.assert_not_awaited()
                    return
                assert manager.active_sessions[physical].pending
                assert ('switch', 'turn_off') not in calls()
                session = manager.active_sessions[physical]
                if feedback in ('lost_meter', 'lost_feedback', 'new_status', 'lost_without_conflict'):
                    power.state, power.last_reported = 'unavailable', datetime.now(timezone.utc)
                    if feedback == 'lost_feedback':
                        status.state = 'unavailable'
                    assert executor.get_state()['vehicle_states'][profile]['is_charging'] is False
                    await reconcile(hass, entry)
                    assert manager.active_sessions[physical] is session and session.pending
                    actions._send_expo_push.assert_not_awaited()
                    assert executor.get_state()['vehicle_states'][profile]['last_decision'] == 'waiting'
                    before = calls()
                    assert not await actions._set_vehicle_amps(hass, entry, physical, 13, runtime['params'])
                    assert calls() == before
                if feedback in ('expired_conflict', 'expired_replacement'):
                    ownership = import_module('power_sync.automations.ev_ownership')
                    receipt = data['_shared_start_receipts'][physical]
                    lease = ownership.get_ev_ownership(hass, entry, physical)[1]
                    receipt['at'] -= timedelta(seconds=91)
                    power.last_reported = datetime.now(timezone.utc)
                    if feedback == 'expired_replacement':
                        lock = data['_shared_physical_io_locks'][physical]
                        async with lock:
                            stop = asyncio.create_task(reconcile(hass, entry))
                            for _ in range(20):
                                if lock._waiters:
                                    break
                                await asyncio.sleep(0)
                            assert lock._waiters, 'expired Start should reach physical serialization'
                            replacement = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled',
                                session_id='replacement', extra={'active_profile_id': profile})
                            assert replacement is not lease
                        await asyncio.wait_for(stop, 2)
                        assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement
                        assert ('switch', 'turn_off') not in calls()
                        assert not actions.is_shared_stop_fenced(hass, entry, physical)
                    else:
                        await reconcile(hass, entry)
                        assert actions.is_shared_stop_fenced(hass, entry, physical)
                        await actions.async_reconcile_pending_shared_stops(hass, entry)
                        assert actions.is_shared_stop_fenced(hass, entry, physical), 'pre-Stop 0 W cannot settle'
                        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
                        await reconcile(hass, entry)
                        await executor.evaluate_all_vehicles(tariff)
                        assert calls().count(('switch', 'turn_on')) == calls().count(('switch', 'turn_off')) == 1
                        power.last_reported = datetime.now(timezone.utc)
                        await actions.async_reconcile_pending_shared_stops(hass, entry)
                        assert not actions.is_shared_stop_fenced(hass, entry, physical)
                        assert physical not in manager.active_sessions
                        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
                        assert ownership.get_ev_ownership(hass, entry, physical)[1] is None
                    actions._send_expo_push.assert_not_awaited()
                    return
                # A later matching report can still confirm the original Start.
                if feedback == 'new_status':
                    status.last_reported = datetime.now(timezone.utc)
                else:
                    power.state, power.last_reported = '3450', datetime.now(timezone.utc)
                context = await reconcile(hass, entry)
                state = executor.get_state()['vehicle_states'][profile]
                assert manager.active_sessions[physical] is session
            assert state['is_charging'] and state['last_decision'] == 'started', state
            assert context['origin'] == 'powersync' and context['physical_active'] is True
            if feedback == 'retained_meter':
                assert context['evidence'] == 'fresh_power' and context['observed_at'] == power.last_reported
            assert not manager.active_sessions[physical].pending
            assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
            actions._send_expo_push.assert_awaited_once()
            if feedback.endswith('between_cycles_established'):
                session = manager.active_sessions[physical]
                mode_coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
                monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: None)
                await mode_coordinator.evaluate(live, tariff)
                assert mode_coordinator.get_state()['is_charging'] and (await _solar_status(hass, entry))['charging_started']
                # No new status report: the previous 'charging' persists in HA.
                bus.report(power_entity, '0')
                assert not (await _solar_status(hass, entry))['charging_started']
                bus.report(power_entity, 'unavailable')
                assert not (await _solar_status(hass, entry))['charging_started']
                assert not (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                assert not mode_coordinator.get_state()['is_charging']
                _, row, _ = await _shared_charging_display(hass, entry, profile, charging=False)
                assert row['confidence'] == 'unknown'
                assert (await reconcile(hass, entry))['physical_active'] is None
                assert manager.active_sessions[physical] is session and not session.pending
                assert executor._vehicle_states[profile].is_charging
                bus.report(power_entity, '3450')
                assert (await reconcile(hass, entry))['physical_active'] is True
                assert mode_coordinator.get_state()['is_charging'] and (await _solar_status(hass, entry))['charging_started']
                assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
                actions._send_expo_push.assert_awaited_once()
                return
            if retained_meter or feedback in ('positive_meter', 'physical_meter_idle', 'status_only', 'unavailable_meter'):
                ownership = import_module('power_sync.automations.ev_ownership')
                session = manager.active_sessions[physical]
                receipt = data['_shared_start_receipts'][physical]
                runtime = actions._dynamic_ev_state[entry.entry_id][physical]
                lease = ownership.get_ev_ownership(hass, entry, physical)[1]
                # A running session must not depend on recent command-ledger
                # success or the initial Start confirmation deadline.
                receipt['at'] -= timedelta(seconds=91)
                command = ownership.get_ev_last_commands(hass, entry).get(physical)
                if command:
                    command['at'] = receipt['at'].isoformat()
                saved_meter = telemetry.get('sensor.retained_profile_meter')
                has_power = feedback not in ('status_only', 'unavailable_meter', 'retained_meter_status_only')
                if has_power:
                    assert float(power.state) > 50
                if saved_meter is not None and feedback != 'retained_meter':
                    saved_meter.state = '3450'
                test_idle = feedback in ('retained_meter_own_idle', 'physical_meter_idle')
                mode_coordinator = None
                if test_idle:
                    assert (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                    mode_coordinator = ev_planner.EVChargingModeCoordinator(hass, entry)
                    monkeypatch.setattr(ev_planner, 'get_scheduled_charging_executor', lambda: None)
                    await mode_coordinator.evaluate(live, tariff)
                    assert mode_coordinator.get_state()['is_charging']
                    power.state, status.state = '0', 'connected'
                elif feedback == 'retained_meter_outage':
                    power.state = status.state = 'unavailable'
                elif feedback == 'retained_meter_reconfigured':
                    entry.options['generic_charger_switch_entity'] = 'switch.other_charger'
                elif feedback == 'retained_meter_replaced_lease':
                    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='scheduled',
                        session_id='replacement-session', extra={'active_profile_id': profile})
                elif feedback == 'retained_meter_selector_bounce':
                    selector = hass.states.get('sensor.connected_vehicle')
                    assert selector is not None
                    selector.state, selector.last_changed = 'unknown', datetime.now(timezone.utc)
                    assert await reconcile(hass, entry) is None
                    selector.state, selector.last_changed = 'tank', datetime.now(timezone.utc)
                # Repeat after idle to make sure a retained profile meter cannot
                # regain authority while the original runtime/lease survives.
                for _ in range(2):
                    reported = datetime.now(timezone.utc)
                    power.last_reported = status.last_reported = reported
                    if saved_meter is not None:
                        saved_meter.last_reported = reported
                    context = await reconcile(hass, entry)
                    assert manager.active_sessions[physical] is session and not session.pending
                    assert data['_shared_start_receipts'][physical] is receipt
                    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
                    assert not actions.is_shared_stop_fenced(hass, entry, physical)
                    assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
                    actions._send_expo_push.assert_awaited_once()
                    if test_idle:
                        assert context['physical_active'] is False, context
                        assert context['observed_at'] == reported
                        assert '_shared_charging_observation' not in runtime
                        projection = await _price_status(hass, entry)
                        row = projection['vehicle_states'][profile]
                        assert not projection['is_charging'] and not row['is_charging'], projection
                        assert row['last_decision'] == 'waiting'
                        assert executor._vehicle_states[profile].is_charging
                        assert mode_coordinator is not None
                        assert mode_coordinator.get_state()['is_charging'] is False
                        assert mode_coordinator._active_modes == ['Price-Level']
                    elif feedback == 'retained_meter_outage':
                        assert context['physical_active'] is None, context
                        assert '_shared_charging_observation' not in runtime
                    elif feedback in ('retained_meter_reconfigured', 'retained_meter_replaced_lease',
                                      'retained_meter_selector_bounce'):
                        # Old evidence cannot re-attribute the ended identity to
                        # the original managed runtime or emit a second Start.
                        assert '_shared_charging_observation' not in runtime
                    else:
                        assert (context['origin'], context['physical_active']) == ('powersync', True), context
                        assert context['evidence'] == ('fresh_power' if has_power else 'managed_charging_status')
                        assert context['observed_at'] == reported
                        assert runtime['_shared_charging_observation'][:2] == (session.id, reported)
                if test_idle:
                    await _shared_charging_display(hass, entry, profile, charging=False, power_kw=0)
                    # Cached charging status older than idle is not a
                    # resumption when the physical meter disappears.
                    power.state, status.state = 'unavailable', 'charging'
                    status.last_reported = power.last_reported - timedelta(seconds=1)
                    assert (await reconcile(hass, entry))['physical_active'] is None
                    view = await _price_status(hass, entry)
                    assert not view['vehicle_states'][profile]['is_charging']
                    assert mode_coordinator is not None
                    assert not mode_coordinator.get_state()['is_charging']
                    _, row, _ = await _shared_charging_display(hass, entry, profile, charging=False)
                    assert row['confidence'] == 'unknown'
                    # The same session can regain an observation, not a second
                    # Start notification, from new matching physical power.
                    power.state, power.last_reported = '3450', datetime.now(timezone.utc)
                    if saved_meter is not None:
                        saved_meter.state, saved_meter.last_reported = '0', power.last_reported
                    assert (await reconcile(hass, entry))['origin'] == 'powersync'
                    assert runtime['_shared_charging_observation'][:2] == (session.id, power.last_reported)
                    assert (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                    assert mode_coordinator is not None
                    assert mode_coordinator.get_state()['is_charging']
                    await _shared_charging_display(hass, entry, profile, charging=True, power_kw=3.45)
                    actions._send_expo_push.assert_awaited_once()
                    assert calls().count(('switch', 'turn_on')) == 1 and ('switch', 'turn_off') not in calls()
            if feedback == 'established_outage':
                session = manager.active_sessions[physical]
                data['_shared_start_receipts'][physical]['at'] -= timedelta(seconds=91)
                status.state = power.state = 'unavailable'
                await reconcile(hass, entry)
                assert not actions.is_shared_stop_fenced(hass, entry, physical)
                assert executor.get_state()['vehicle_states'][profile]['is_charging'] is True
                assert manager.active_sessions[physical] is session and not session.pending
                assert ('switch', 'turn_off') not in calls()
                actions._send_expo_push.assert_awaited_once()
                # The legacy display reports the numeric meter value even
                # if it predates the usable evidence window. It cannot use
                # that stale reading to classify this session as charging.
                power.state = '3450'
                power.last_reported = data['_shared_start_receipts'][physical]['at'] + timedelta(seconds=1)
                assert datetime.now(timezone.utc) - power.last_reported > timedelta(seconds=60)
                _, row, site = await _shared_charging_display(hass, entry, profile, charging=False)
                assert row['confidence'] == 'unknown' and site['ev_power_kw'] == pytest.approx(3.45)
            return
        runtime = actions._dynamic_ev_state[entry.entry_id][physical]
        assert runtime['current_amps'] == 15
        assert runtime['params']['_opportunity_generation'] == request['generation']
        if backend == 'sigenergy':
            native = SimpleNamespace(charger_type='evac', raw_state=2, is_connected=True, is_charging=False, power_kw=0.)
            reconcile = import_module('power_sync.automations.external_session_reconciler').reconcile_selected_shared_loadpoint_cycle
            read_native = AsyncMock(return_value=native)
            if native_module is not None:
                # Exercise the real register decoder, not a synthesized charging boolean.
                reader = native_module.SigenergyEVChargerController(host='charger.invalid', charger_type='evac')
                reader._read_input_registers = controller._read_input_registers

                def set_registers(state, watts):
                    controller._read_input_registers.return_value = [state, 0, 0, 0, watts] + [0] * 7

                session = manager.active_sessions[physical]
                set_registers(5 if feedback == 'evac-conflict' else 2, 0)
                context = await reconcile(hass, entry, read_evac_state=reader.read_state)
                assert context['physical_active'] is (None if feedback == 'evac-conflict' else False), context
                assert context['origin'] == 'unknown'
                assert session.pending and '_shared_charging_observation' not in runtime
                view = await _price_status(hass, entry)
                assert not view['vehicle_states'][profile]['is_charging']
                assert view['vehicle_states'][profile]['last_decision'] == 'waiting'
                actions._send_expo_push.assert_not_awaited()
                _, row, site = await _shared_charging_display(hass, entry, profile, charging=False,
                                                              native_reader=reader.read_state, power_kw=0)
                if feedback == 'evac-conflict':
                    assert row['confidence'] == 'unknown' and site['ev_power_kw'] == 0
                set_registers(4, 3450)
                if feedback == 'evac-conflict':
                    # Supersede even positive feedback while history promotion is waiting.
                    lock = manager._session_lock
                    async with lock:
                        queued = asyncio.create_task(reconcile(hass, entry, read_evac_state=reader.read_state))
                        for _ in range(20):
                            if lock._waiters:
                                break
                            await asyncio.sleep(0)
                        assert lock._waiters, 'valid native sample must reach the history lock'
                        entry.options['sigenergy_charger_host'] = 'replacement.invalid'
                    context = await asyncio.wait_for(queued, 2)
                    assert (context['origin'], context['physical_active']) == ('unknown', None)
                    assert session.pending and '_shared_charging_observation' not in runtime
                    actions._send_expo_push.assert_not_awaited()
                    entry.options['sigenergy_charger_host'] = 'charger.invalid'
                    # A valid reading from the retained reader's other unit
                    # is not the dispatched charger's Start confirmation.
                    legacy = {'vehicle_id': 'sigenergy_charger', 'sigenergy_charger_slave_id': 29}
                    store._data['vehicle_charging_configs'].insert(0, legacy)
                    context = await reconcile(hass, entry, read_evac_state=reader.read_state)
                    assert (context['origin'], context['physical_active']) == ('unknown', None)
                    assert session.pending and '_shared_charging_observation' not in runtime
                    actions._send_expo_push.assert_not_awaited()
                    store._data['vehicle_charging_configs'].remove(legacy)
                context = await reconcile(hass, entry, read_evac_state=reader.read_state)
                assert (context['origin'], context['physical_active']) == ('powersync', True)
                assert not session.pending and (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                await _shared_charging_display(hass, entry, profile, charging=True,
                                               native_reader=reader.read_state, power_kw=3.45)
                set_registers(2, 0)
                for _ in range(2):
                    context = await reconcile(hass, entry, read_evac_state=reader.read_state)
                    assert context['physical_active'] is False
                    state = (await _price_status(hass, entry))['vehicle_states'][profile]
                    assert not state['is_charging'] and state['last_decision'] == 'waiting', state
                    assert manager.active_sessions[physical] is session and not session.pending
                    assert executor._vehicle_states[profile].is_charging
                set_registers(5, 0)
                assert (await reconcile(hass, entry, read_evac_state=reader.read_state))['physical_active'] is None
                assert not (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                await _shared_charging_display(hass, entry, profile, charging=False,
                                               native_reader=reader.read_state, power_kw=0)
                set_registers(4, 3450)
                context = await reconcile(hass, entry, read_evac_state=reader.read_state)
                assert (context['origin'], context['physical_active']) == ('powersync', True)
                assert (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                if feedback == 'evac-conflict':
                    # The display reader can resolve a retained slave ID that
                    # differs from the endpoint to which Start was dispatched.
                    legacy = {'vehicle_id': 'sigenergy_charger', 'sigenergy_charger_slave_id': 29}
                    store._data['vehicle_charging_configs'].insert(0, legacy)
                    _, row, site = await _shared_charging_display(hass, entry, profile, charging=False,
                                                                   native_reader=reader.read_state)
                    assert row['confidence'] == 'unknown' and site['ev_power_kw'] == pytest.approx(3.45)
                    assert not (await _price_status(hass, entry))['vehicle_states'][profile]['is_charging']
                    store._data['vehicle_charging_configs'].remove(legacy)

                    async def read_then_replace_endpoint():
                        sample = await reader.read_state()
                        entry.options['sigenergy_charger_host'] = 'replacement.invalid'
                        return sample

                    await _shared_charging_display(hass, entry, profile, charging=False,
                                                   native_reader=read_then_replace_endpoint)
                    entry.options['sigenergy_charger_host'] = 'charger.invalid'
                    await _shared_charging_display(hass, entry, profile, charging=True,
                                                   native_reader=reader.read_state, power_kw=3.45)
                controller.start_charging.assert_awaited_once()
                controller.stop_charging.assert_not_awaited()
                actions._send_expo_push.assert_awaited_once()
                return
            assert (await reconcile(hass, entry, read_evac_state=read_native))['physical_active'] is False
            status = executor.get_state()
            assert not status['is_charging'] and not status['vehicle_states'][profile]['is_charging']
            assert status['vehicle_states'][profile]['last_decision'] == 'waiting'
            assert manager.active_sessions[physical].pending
            await executor.evaluate_all_vehicles(tariff)
            controller.start_charging.assert_awaited_once()
            assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
            if expire_start:
                data['_shared_start_receipts'][physical]['at'] -= timedelta(seconds=91)
                await reconcile(hass, entry, read_evac_state=read_native)
                assert runtime['pending_stop']
                controller.stop_charging.assert_awaited_once()
                controller._read_input_registers.return_value = [2] + [0] * 11
                await actions.async_reconcile_pending_shared_stops(hass, entry)
                assert not executor.get_state()['vehicle_states'][profile]['is_charging']
                assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
                assert physical not in manager.active_sessions
                controller.start_charging.assert_awaited_once()
                return
            native.raw_state, native.is_charging, native.power_kw = 4, True, 3.45
            await reconcile(hass, entry, read_evac_state=read_native)
            assert executor.get_state()['vehicle_states'][profile]['is_charging']
        begin(True)
        live.update(ev_power=3450, grid_power=3950, load_power=3950)
        if backend == 'sigenergy':
            controller.start_charging.assert_awaited_once()
            live.update(evac_power_at_site_sample=3450, evac_site_observed_at=datetime.now(timezone.utc))
            live['evac_plant_observed_at'] = live['evac_site_observed_at']
        else:
            assert any(item.args[:2] == ('switch', 'turn_on') for item in hass.services.async_call.await_args_list)
        async def trim(*, grid_limit_kw, authorized):
            assert authorized()
            assert grid_limit_kw > 3.95

        coordinator.async_trim_joint_charge_boost = AsyncMock(side_effect=trim)
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        coordinator.async_trim_joint_charge_boost.assert_awaited_once()
        assert runtime['current_amps'] == 15 and not runtime.get('pending_stop')
        before = (hass.services.async_call.await_count, controller.set_charging_amps.await_count)
        assert not await actions._set_vehicle_amps(hass, entry, physical, 16, runtime['params'])
        assert (hass.services.async_call.await_count, controller.set_charging_amps.await_count) == before

        # A new tariff requires a new exact grant; an advisory zero from a
        # different result must not be interpreted as the new decision.
        transport_calls = (hass.services.async_call.await_count, controller.set_charging_amps.await_count)
        data['amber_prices']['import_cents'] = -2
        begin(True)
        await executor.evaluate_all_vehicles(-2)
        next_request = data['_shared_opportunity_request']
        assert next_request is not request
        old_series = coordinator._last_ev_charge_by_vehicle_w
        coordinator._last_ev_charge_by_vehicle_w = {profile: (0.,) * 8}
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert runtime['current_amps'] == 15 and not runtime.get('pending_stop')
        assert (hass.services.async_call.await_count, controller.set_charging_amps.await_count) == transport_calls
        coordinator._last_ev_charge_by_vehicle_w = old_series
        assert publish(-2)['request'] is next_request
        begin(True)
        await executor.evaluate_all_vehicles(-2)
        assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
        assert runtime['params']['_opportunity_generation'] == next_request['generation']
        data['amber_prices']['import_cents'] = -3
        await executor.evaluate_all_vehicles(-3)
        constrained_request = data['_shared_opportunity_request']
        assert publish(-3, constrained=True)['request'] is constrained_request
        begin(True)
        await executor.evaluate_all_vehicles(-3)
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert runtime.get('pending_stop'), 'an adopted, constrained zero must still pause an active EV'
        data['amber_prices']['import_cents'] = 26
        begin(True)
        assert not (await executor.evaluate_all_vehicles(26))[profile][0]
        assert data.get('_shared_opportunity_request') is None
        assert runtime.get('pending_stop')
        assert not actions._shared_opportunity_handover_adopted(hass, entry, physical, runtime['params'])

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(scenario())
    finally:
        actions._dynamic_ev_state.clear()
