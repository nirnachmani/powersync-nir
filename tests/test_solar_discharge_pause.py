"""Ordinary Solar Surplus discharge pause at the physical command boundary."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_ev_load_profile_bucketing import ev_planner
from test_shared_loadpoint_action_guard import actions, ownership
from test_shared_pause_battery_callbacks import rig  # noqa: F401 (fixture)
from test_sigenergy_ev_charger import charger_module  # noqa: F401 (fixture)


OPTION = 'ev_solar_pause_on_battery_discharge'


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('case', ['on', 'off', 'smart', 'stale', 'calibration', 'viable', 'grid_only',
                                  'unknown_power', 'stale_ev', 'replaced_sample', 'opt_out', 'adopted_zero',
                                  'planned_positive', 'recent_rate', 'monitoring', 'in_grace'])
def test_solar_discharge_pause_dispatch(rig, monkeypatch, charger_module, backend, shared, case):
    hass, entry, runtime = rig.hass, rig.entry, rig.runtime
    entry.options = {**entry.options, 'battery_system': 'sigenergy'}
    if backend == 'sigenergy':
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                             sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
    if not shared:
        entry.options = {key: value for key, value in entry.options.items() if not key.startswith('shared_loadpoint_')}
    if case != 'off':
        entry.options[OPTION] = True
    if case == 'monitoring':
        entry.options['monitoring_mode'] = True
    owner = 'smart_schedule_solar_surplus' if case == 'smart' else 'solar_surplus'
    physical = 'sigenergy_charger' if backend == 'sigenergy' else 'generic_ev'
    params = runtime['params']
    profile = params.get('active_logical_vehicle_id')
    if not shared:
        for field in ('logical_vehicle_id', 'active_logical_vehicle_id', 'shared_loadpoint_binding'):
            params.pop(field)
        runtime.pop('active_profile_id')
    params.update(owner_mode=owner, charger_type=backend, vehicle_id=physical,
                  notify_on_start=False, notify_on_error=False, stop_delay_minutes=5)
    if backend == 'sigenergy':
        params['sigenergy_charger_type'] = 'evac'
    actions._dynamic_ev_state[entry.entry_id] = {physical: runtime}
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner, session_id='solar',
                                         extra={'active_profile_id': profile} if shared else None)
    runtime.update(ownership=lease, session_id='solar', current_amps=8, target_amps=8)
    at = datetime.now(timezone.utc)
    if case == 'recent_rate':
        runtime['_solar_rate_changed_at'] = at - timedelta(seconds=5)
    if case == 'in_grace':
        runtime['low_surplus_start'] = datetime.now() - timedelta(minutes=1)
    hass.states.get('sensor.connected_vehicle').last_changed = at - timedelta(minutes=10)
    rig.power.state, rig.power.last_reported = '1920', at
    battery_at = at - timedelta(seconds=45) if case == 'stale' else at
    if case == 'stale_ev' and backend == 'sigenergy':
        battery_at = at - timedelta(seconds=20)  # Two fresh meters from different samples.
    watt_draw = 0 if case == 'grid_only' else 1.5
    site = hass.data['power_sync'][entry.entry_id]
    plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
        'grid_power': -2.5 if case == 'viable' else 1.0,
        'battery_power': watt_draw, 'battery_level': 90, 'solar_power': 5.5 if case == 'viable' else 0.5,
        'load_power': 4.92 if case == 'viable' else 3.0,
        'last_update': at, 'telemetry_observed_at': {'battery_power': battery_at, 'battery_level': battery_at},
        'on_off_grid_status': 0,
    })
    if case == 'calibration':
        site['calibration_suspected'] = True
    if case == 'unknown_power':
        plant.data['telemetry_observed_at']['battery_power'] = None
    ev_at = at - timedelta(seconds=40) if case == 'stale_ev' else at
    rig.power.last_reported = ev_at
    observed = site['observed_sigenergy_charger_state'] = SimpleNamespace(
        charger_type='evac', status='c2', is_connected=True, is_charging=True, power_kw=1.92)
    site['observed_sigenergy_charger_state_at'] = ev_at
    monkeypatch.setattr(actions, '_get_tesla_live_status', rig.site_reader)
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    if case in ('adopted_zero', 'planned_positive'):
        monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 0.0 if case == 'adopted_zero' else 2.0)

    writes = []
    controller = charger_module.SigenergyEVChargerController(host='charger.invalid', charger_type='evac')

    async def write_registers(*, address, values, **_):
        if address == controller.REG_EVAC_START_STOP:
            writes.append('stop' if values == [controller.EVAC_COMMAND_STOP] else 'start')
        else:
            assert address == controller.REG_EVAC_OUTPUT_CURRENT
            writes.append(controller._to_unsigned32(*values) / 100)
        return SimpleNamespace(isError=lambda: False)

    async def service(domain, command, data, **_):
        if (domain, command) == ('switch', 'turn_off'):
            writes.append('stop')
            hass.states.get('switch.shared_ev').state = 'off'
        elif (domain, command) == ('number', 'set_value'):
            writes.append(data['value'])
        elif (domain, command) == ('switch', 'turn_on'):
            writes.append('start')

    if backend == 'sigenergy':
        controller._client = SimpleNamespace(connected=True, write_registers=write_registers)
        controller.connect = AsyncMock(return_value=True)
        controller.disconnect = AsyncMock()
        controller._read_input_registers = AsyncMock(return_value=None)
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(return_value=1.92))
    else:
        hass.services.async_call.side_effect = service

    revoked = False

    def revoke():
        nonlocal revoked
        revoked = True
        if shared:
            assert runtime['pending_stop']['dispatch_at'] is None
        if case == 'opt_out':
            entry.options[OPTION] = False
        else:
            plant.data = {**plant.data, 'battery_power': 0}

    if case in ('replaced_sample', 'opt_out'):
        # Compete after a decision and, for shared control, after the fence was saved.
        if backend == 'sigenergy':
            original = controller._write_holding_registers

            async def gated_write(address, values):
                if address == controller.REG_EVAC_START_STOP and values == [controller.EVAC_COMMAND_STOP]:
                    revoke()
                return await original(address, values)

            controller._write_holding_registers = gated_write
        else:
            resolve = actions._resolve_shared_loadpoint_direct_command

            async def resolve_before_write(*args, **kwargs):
                result = await resolve(*args, **kwargs)
                if kwargs.get('require_live_shared_profile_soc') is False:
                    revoke()
                return result

            monkeypatch.setattr(actions, '_resolve_shared_loadpoint_direct_command', resolve_before_write)

    async def run():
        await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical)
        expected_stop = case in ('on', 'adopted_zero', 'planned_positive', 'in_grace')
        assert ('stop' in writes) is expected_stop, (writes, runtime.get('reason'))
        if case in ('on', 'planned_positive', 'in_grace'):
            assert 'Home battery is discharging' in runtime['reason']
        if expected_stop or case in ('replaced_sample', 'opt_out'):
            assert 'start' not in writes
        if case in ('off', 'smart', 'stale', 'calibration', 'grid_only', 'unknown_power', 'stale_ev',
                    'recent_rate', 'monitoring'):
            assert runtime['low_surplus_start'] is not None and 0 not in writes
        if case == 'viable':
            assert runtime.get('low_surplus_start') is None
        if case in ('replaced_sample', 'opt_out'):
            assert revoked and writes == [] and not runtime.get('stop_outcome')
        if expected_stop and shared:
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            assert runtime['current_amps'] == 8 and runtime['pending_stop']['dispatch_at'] is not None
            assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
            entry.options[OPTION] = False
            await actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical)
            assert writes == ['stop']
            rig.power.state, rig.power.last_reported = '0', datetime.now(timezone.utc)
            observed.is_charging, observed.power_kw = False, 0
            if backend == 'sigenergy':
                controller._read_input_registers.return_value = [2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
            await actions.async_reconcile_pending_shared_stops(hass, entry)
            assert not actions.is_shared_stop_fenced(hass, entry, physical)
            assert runtime['current_amps'] == 0 and runtime['active']
        elif expected_stop:
            assert runtime['current_amps'] == 0
        else:
            assert not actions.is_shared_stop_fenced(hass, entry, physical)

    asyncio.run(asyncio.wait_for(run(), 4))
