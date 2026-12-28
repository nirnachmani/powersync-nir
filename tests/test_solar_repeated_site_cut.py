"""A running Solar charger cannot spend the same measured shortfall twice."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import AsyncMock, Mock

import pytest

from test_ev_load_profile_bucketing import ev_planner
from test_shared_loadpoint_action_guard import actions, ownership
from test_shared_pause_battery_callbacks import rig  # noqa: F401 (fixture)
from test_sigenergy_ev_charger import charger_module  # noqa: F401 (fixture)


class _Inputs(TypedDict):
    draw: float
    grant: float
    phase_limit: int | None


@pytest.mark.parametrize('site_ev_w, prior_ev_w, expected_kw', [
    (4560, 7680, 4.56),  # Both meters already describe the same fall.
    (5560, 4560, 3.56),  # A separate positive drift must stay discounted.
])
def test_shed_credit_never_adds_a_second_copy_of_site_ev_drift(site_ev_w, prior_ev_w, expected_kw):
    live = dict(grid_power=3120, battery_power=0, solar_power=5560, load_power=8680,
                ev_power=site_ev_w, ev_power_at_site_sample=prior_ev_w)
    assert actions._calculate_solar_surplus(
        live, 4.56, {'surplus_calculation': 'grid_based', 'household_buffer_kw': 0},
        confirmed_shed_kw=3.12,
    ) == pytest.approx(expected_kw)


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('owner', ['solar_surplus', 'smart_schedule_solar_surplus'])
@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('method, basis, native_zero', [
    ('grid_based', 'includes_ev', False), ('direct', 'includes_ev', False),
    ('direct', 'excludes_ev', False), ('grid_based', 'includes_ev', True),
])
def test_same_site_deficit_cuts_only_once(rig, monkeypatch, charger_module, backend, shared, method, basis, native_zero, owner):
    tick, publish, writes, runtime, _, clock = _scenario(
        rig, monkeypatch, charger_module, backend, shared, method, basis, native_zero, owner,
    )
    publish(32, 3.12)
    tick()
    assert [value for value in writes if isinstance(value, int)] == [19]
    after_cut = writes.copy()
    tick()
    tick()
    assert writes == after_cut
    assert runtime['current_amps'] == 19

    # A new measurement captures the new EV rate and a further genuine dip.
    publish(19, 1.2)
    tick()
    assert [value for value in writes if isinstance(value, int)] == [19, 14]
    after_cut = writes.copy()
    tick()
    assert writes == after_cut
    clock[0] += timedelta(seconds=16)
    publish(14, -4.32)
    tick()
    assert [value for value in writes if isinstance(value, int)] == [19, 14, 32]


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_coordinator_drift_cannot_hide_a_new_battery_reserve_at_dispatch(rig, monkeypatch, charger_module, backend):
    tick, publish, _, runtime, _, _ = _scenario(
        rig, monkeypatch, charger_module, backend, True, 'grid_based', 'includes_ev', False,
    )
    reserve = [0.0]
    # Supply the current adopted ESS budget at its existing boundary. The EV
    # allocation still permits 19 A; it is the independent reserve that binds.
    monkeypatch.setattr(actions, '_adopted_shared_solar_battery_reservation_kw', lambda *_: (reserve[0], ('slot',)))
    calculate = Mock(wraps=actions._calculate_solar_surplus)
    monkeypatch.setattr(actions, '_calculate_solar_surplus', calculate)
    publish(32, 3.12)
    rig.live.update(ev_power=7680, ev_power_at_site_sample=7680)
    first_sample = rig.live['site_measured_at']
    assert tick() == [19]
    assert runtime['_solar_confirmed_cut']['draw_kw'] == pytest.approx(7.68)

    rig.live['ev_power'] = 4560  # The coordinator already credits the same measured 3.12 kW drop.
    reserve[0] = .72
    calculate.reset_mock()
    assert tick() == [19, 16]
    assert runtime['current_amps'] == 16
    assert rig.live['site_measured_at'] == first_sample
    assert calculate.call_args.kwargs['confirmed_shed_kw'] == pytest.approx(3.12)
    assert calculate.call_args.kwargs['planned_battery_charge_kw'] == pytest.approx(.72)


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('method', ['grid_based', 'direct'])
@pytest.mark.parametrize('session_id', ['running', 'replacement'])
def test_replacement_lease_cannot_reuse_an_inherited_cut_proof(rig, monkeypatch, charger_module, backend, method, session_id):
    tick, publish, _, runtime, _, _ = _scenario(
        rig, monkeypatch, charger_module, backend, True, method, 'includes_ev', False,
    )
    publish(32, 3.12)
    assert tick() == [19]
    proof = runtime['_solar_confirmed_cut']
    physical = runtime['params']['vehicle_id']
    old_lease = ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]
    replacement = ownership.claim_ev_ownership(
        rig.hass, rig.entry, physical, owner_mode='solar_surplus', session_id=session_id,
        extra={'active_profile_id': runtime['active_profile_id']},
    )
    assert replacement is not old_lease
    # Keep runtime, params, profile, last pilot and site snapshot unchanged to
    # exercise the proof boundary, not an unrelated Start/selector refusal.
    runtime.update(ownership=replacement, session_id=session_id)
    assert runtime['_solar_confirmed_cut'] is proof
    assert rig.live['site_measured_at'] == proof['observation'][2]
    assert tick() == [19, 6]
    assert runtime['current_amps'] == 6
    assert '_solar_confirmed_cut' not in runtime


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['partial_shed', 'old_site', 'updated_sample', 'same_time_changed',
                                  'lower_grant', 'adopted_zero', 'phase_limit', 'battery_discharge'])
def test_unproven_or_competing_reduction_is_not_forgiven(rig, monkeypatch, charger_module, backend, case):
    tick, publish, writes, runtime, inputs, clock = _scenario(
        rig, monkeypatch, charger_module, backend, True, 'grid_based', 'includes_ev', False,
    )
    publish(32, 3.12)
    tick()
    assert writes == [19]
    if case == 'partial_shed':
        # A real fall between polls, but smaller than the fall required to clear the deficit.
        inputs['draw'] = 5.3
        assert tick() == [19, 9]
        return
    if case == 'updated_sample':
        publish(19, 1.92)
    elif case == 'same_time_changed':
        rig.live.update(grid_power=3400, solar_power=5280)
    elif case == 'old_site':
        clock[0] += timedelta(seconds=31)
    elif case == 'adopted_zero':
        inputs['grant'] = 0.
    elif case == 'lower_grant':
        inputs['grant'] = 7 * .24
    elif case == 'phase_limit':
        inputs['phase_limit'] = 7
    elif case == 'battery_discharge':
        rig.entry.options['ev_solar_pause_on_battery_discharge'] = True
        rig.live.update(battery_power=1500, solar_power=1000, grid_power=4060)
        rig.hass.data['power_sync'][rig.entry.entry_id]['sigenergy_coordinator'].data.update(
            battery_power=1.5, solar_power=1.0, grid_power=4.06,
        )
        rig.live['site_measured_at'] = rig.live['site_observed_at'] = clock[0]
    tick()
    if case == 'adopted_zero':
        assert writes == [19, 'stop']
        assert runtime['pending_stop']['dispatch_at'] is not None
    elif case == 'battery_discharge':
        assert len(writes) == 2 and (writes[-1] == 'stop' or writes[-1] < 19)
    else:
        assert len(writes) == 2 and 0 < writes[-1] <= 11


def _scenario(rig, monkeypatch, charger_module, backend, shared, method, basis, native_zero, owner='solar_surplus'):
    hass, entry, runtime = rig.hass, rig.entry, rig.runtime
    now = [datetime.now(timezone.utc).replace(microsecond=0)]
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now[0], raising=False)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now[0], raising=False)
    monkeypatch.setattr(actions, 'is_current_ev_power_observation', _at_clock(actions.is_current_ev_power_observation, now))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = now[0] if tz else now[0].replace(tzinfo=None)
            return cls.fromisoformat(value.isoformat())

    now[0] = Clock.fromisoformat(now[0].isoformat())
    monkeypatch.setattr(actions, 'datetime', Clock)
    hass.states.get('sensor.connected_vehicle').last_changed = now[0] - timedelta(minutes=10)
    entry.options = {**entry.options, 'battery_system': 'sigenergy'}
    if not shared:
        entry.options = {k: v for k, v in entry.options.items() if not k.startswith('shared_loadpoint_')}
    if backend == 'sigenergy':
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                             sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
    params = runtime['params']
    if not shared:
        for key in ('shared_loadpoint_binding', 'active_logical_vehicle_id', 'logical_vehicle_id'):
            params.pop(key)
        runtime.pop('active_profile_id')
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    params.update(charger_type=backend, vehicle_id=physical, surplus_calculation=method,
                  voltage=240, phases=1, max_charge_amps=32, min_charge_amps=6,
                  household_buffer_kw=0, grid_import_tolerance_kw=0., owner_mode=owner,
                  notify_on_start=False, notify_on_error=False)
    if backend == 'sigenergy':
        params['sigenergy_charger_type'] = 'evac'
    actions._dynamic_ev_state[entry.entry_id] = {physical: runtime}
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode=owner,
        session_id='running', extra={'active_profile_id': 'shared_ev_profile_a'} if shared else None)
    runtime.update(current_amps=32, target_amps=32, session_id='running', ownership=lease)
    inputs = _Inputs(draw=7.68, grant=8., phase_limit=None)
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: inputs['grant'])
    monkeypatch.setattr(actions, '_phase_load_management_applies', lambda *_: inputs['phase_limit'] is not None)
    monkeypatch.setattr(actions, '_phase_load_managed_target_amps', AsyncMock(side_effect=lambda *a: min(a[3], inputs['phase_limit'] or 32)))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    site = hass.data['power_sync'][entry.entry_id]
    plant = site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={})
    writes = []
    charger = charger_module.SigenergyEVChargerController(host='charger.invalid', charger_type='evac')

    def rate(amps):
        writes.append(amps)
        inputs['draw'] = amps * .24

    async def registers(*, address, values, **_):
        if address == charger.REG_EVAC_START_STOP:
            writes.append('stop' if values == [charger.EVAC_COMMAND_STOP] else 'start')
        else:
            assert address == charger.REG_EVAC_OUTPUT_CURRENT
            rate(charger._to_unsigned32(*values) // 100)
        return SimpleNamespace(isError=lambda: False)

    async def service(domain, command, data, **_):
        if (domain, command) == ('switch', 'turn_off'):
            writes.append('stop')
        elif (domain, command) == ('switch', 'turn_on'):
            writes.append('start')
        elif (domain, command) == ('number', 'set_value'):
            rate(data['value'])

    if backend == 'generic':
        hass.services.async_call.side_effect = service
    else:
        charger._client = SimpleNamespace(connected=True, write_registers=registers)
        charger.connect = AsyncMock(return_value=True)
        charger.disconnect = AsyncMock()
        charger.read_evac_charging_amps = AsyncMock(side_effect=lambda: inputs['draw'] / .24)
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: charger)
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(side_effect=lambda *_: inputs['draw']))

    def publish(ev_amps, shortfall):
        ev_kw, at = ev_amps * .24, now[0] - timedelta(seconds=1)
        solar_kw, load_kw = 1 + ev_kw - shortfall, 1 + ev_kw
        rig.live.update(battery_soc=90, battery_power=0, grid_power=shortfall * 1000,
                        solar_power=solar_kw * 1000, load_power=(load_kw if basis == 'includes_ev' else 1) * 1000,
                        site_load_power=load_kw * 1000, home_load_basis=basis, site_observed_at=at,
                        site_measured_at=at, native_zero_export=native_zero, ev_power=0, ev_power_at_site_sample=0,
                        evac_power_at_site_sample=ev_kw * 1000, evac_site_observed_at=at, evac_plant_observed_at=at)
        plant.data = dict(grid_power=shortfall, solar_power=solar_kw, battery_power=0, battery_level=90,
                          load_power=load_kw, last_update=at, evac_plant_observed_at=at)

    def tick():
        rig.power.state = str(inputs['draw'] * 1000)
        rig.power.last_reported = now[0]
        asyncio.run(actions._dynamic_ev_update_surplus(hass, entry, entry.entry_id, physical))
        now[0] += timedelta(seconds=5)
        return writes

    return tick, publish, writes, runtime, inputs, now


def _at_clock(original, now):
    def check(observed_at, **kwargs):
        if kwargs.get('at') is None:
            kwargs['at'] = now[0]
        return original(observed_at, **kwargs)

    return check
