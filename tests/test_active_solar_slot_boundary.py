"""Active Solar retest at the boundary of its first-slot authorization."""
import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_shared_pause_battery_callbacks import actions, ownership, rig  # noqa: F401
from test_shared_pause_evac_behavior import FakeEvac


@pytest.fixture(autouse=True)
def _isolated_planner_import(monkeypatch):
    # Load the real planner and load estimator without booting HA's executor.
    # Do not depend on the price-level suite having imported them first.
    import sys
    from pathlib import Path
    from types import ModuleType

    if 'power_sync.optimization' not in sys.modules:
        package = ModuleType('power_sync.optimization')
        package.__path__ = [str(Path(actions.__file__).parents[1] / 'optimization')]
        monkeypatch.setitem(sys.modules, package.__name__, package)


@pytest.mark.parametrize('backend, remaining, scenario', [
    (backend, remaining, scenario)
    for backend in ('sigenergy', 'generic')
    for remaining, scenario in [
        (26, 'rollover'), (26, 'deadline'), (26, 'deficit'), (26, 'no_trial'), (70, 'early'),
        (26, 'adopt_positive'), (26, 'adopt_zero'), (26, 'severe_deficit'), (26, 'no_pair'),
        (26, 'ess_pending'), (26, 'ess_fresh_stop'),
        (70, 'ac_curtail'), (70, 'ac_recover'), (70, 'ac_grace'), (70, 'ac_lower'), (70, 'ac_lag'),
        (70, 'ac_reduce'), (70, 'ac_ramp'), (70, 'ac_stale'), (70, 'ac_low_load'),
    ]
] + [('sigenergy', 22, f'meters_disagree{suffix}')
     for suffix in ('', '_lower', '_shortfall', '_adopted_zero', '_stale', '_changed_during_write')]
  + [(backend, 120, f'external_adoption_{case}') for backend in ('sigenergy', 'generic')
     for case in ('hold', 'hold_then_adopt', 'reduce', 'taper_reduce', 'unknown_limit', 'matching_zero', 'expired', 'bad_balance')]
  + [('sigenergy', 120, f'open_export_{case}') for case in
     ('hold_then_cloud', 'stale', 'unpaired', 'import', 'battery', 'protect_charge', 'planned_export', 'zero', 'ac_cap')]
  + [('sigenergy', 120, 'external_adoption_reselected')])
def test_active_solar_respects_remaining_grant_window(rig, monkeypatch, backend, remaining, scenario):
    disagreement = scenario.startswith('meters_disagree')
    session = 'test-session'
    profile = 'shared_ev_profile_a'
    params = rig.runtime['params']
    physical = 'generic_ev'
    controller = FakeEvac()
    if backend == 'sigenergy':
        ev_charging_planner = importlib.import_module('power_sync.automations.ev_charging_planner')
        physical = 'sigenergy_charger'
        rig.entry.options = {**rig.entry.options, 'generic_charger_enabled': False,
            'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
            'sigenergy_charger_host': 'charger.invalid'}
        ownership.release_ev_ownership(rig.hass, rig.entry, 'generic_ev', command='stop', success=True)
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                     extra={'active_profile_id': profile})
        actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        monkeypatch.setattr(ev_charging_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
        async def read_kw(*_):
            return float(rig.power.state) / 1000
        monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', read_kw)
    else:
        from homeassistant.helpers import entity_registry
        limit = rig.hass.states.get('number.shared_ev_amps')
        registration = SimpleNamespace(platform='sigen', unique_id='offline_ac_charger_output_current')
        entities = {'number.shared_ev_amps': registration}
        monkeypatch.setattr(entity_registry, 'async_get', lambda _: SimpleNamespace(async_get=entities.get))
        rig.hass.states.get('switch.shared_ev').state = 'on'
        async def report_current(domain, service, payload, **_):
            if (domain, service) == ('number', 'set_value'):
                limit.state, limit.last_reported = str(payload['value']), datetime.now(timezone.utc)
        rig.hass.services.async_call.side_effect = report_current

    params.update(charger_type=backend, sigenergy_charger_type='evac', vehicle_id=physical,
                  voltage=240, max_charge_amps=32, notify_on_start=False)
    rig.runtime.update(current_amps=7, target_amps=7, session_id=session)
    lease = ownership.get_ev_ownership(rig.hass, rig.entry, physical)[1]
    lease['session_id'] = session
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    ess_case = scenario in ('ess_pending', 'ess_fresh_stop')
    stored_solar: dict[str, bool | float] = {'enabled': True}
    if ess_case:
        stored_solar.update(allow_parallel_charging=True, max_battery_charge_rate_kw=15)
    data['automation_store']._data['solar_surplus_config'] = stored_solar
    data.update(amber_prices={'import_cents': 30}, solar_ev_headroom=SimpleNamespace(lease=None, saved={}, candidate=None))
    start = datetime(2026, 1, 1, 8, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    at = end - timedelta(seconds=remaining)
    rig.hass.states.get('sensor.connected_vehicle').last_changed = start - timedelta(minutes=1)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: at, raising=False)
    rows = [SimpleNamespace(timestamp=start), SimpleNamespace(timestamp=end)]
    replan = Mock()
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=5),
                                  _schedule_settings_reoptimization=replan)
    data['optimization_coordinator'] = coordinator
    rate = AsyncMock(wraps=actions._set_vehicle_amps)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    events = []
    data['decision_diagnostics'] = SimpleNamespace(emit=lambda _, event: events.append(event))

    def sample(ev_w, pv_w, grid_w, load_w, *, seen=None):
        seen = seen or datetime.now(timezone.utc)
        rig.power.state, rig.power.last_reported = str(ev_w), seen
        rig.live.update(battery_soc=100, battery_power=0, grid_power=grid_w, solar_power=pv_w,
                        load_power=load_w, native_zero_export=True, is_curtailed=True,
                        site_observed_at=seen, evac_plant_observed_at=seen, evac_site_observed_at=seen,
                        evac_power_at_site_sample=ev_w)
        data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            **{key: rig.live[key] / 1000 for key in ('solar_power', 'grid_power', 'battery_power', 'load_power')},
            'last_update': seen, 'evac_plant_observed_at': seen, 'battery_level': 100,
        })

    async def tick():
        await actions._dynamic_ev_update_surplus(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def cycle():
        nonlocal at
        if scenario.startswith('external_adoption_'):
            ownership.release_ev_ownership(rig.hass, rig.entry, physical, command='stop', success=True)
            actions._dynamic_ev_state[rig.entry.entry_id] = {}
            manager = SimpleNamespace(start_session=AsyncMock(return_value=SimpleNamespace(id=session)))
            from power_sync.automations import ev_charging_session
            monkeypatch.setattr(ev_charging_session, 'get_session_manager', lambda: manager)
            monotonic = actions.time.monotonic()
            # The resolver passes a stored logical profile, not pre-bound commands.
            selected_params = {'vehicle_id': profile, 'charger_type': backend, 'voltage': 240}
            assert await actions._adopt_observed_solar_surplus_shared_session(
                rig.hass, rig.entry, binding_id=physical, active_profile_id=profile,
                selected_params=selected_params, observed_at=at,
            )
            rate.assert_not_awaited()
            adopted = actions._dynamic_ev_state[rig.entry.entry_id][physical]
            pilot = None if scenario.endswith('unknown_limit') else 29
            async def read_pilot():
                if scenario.endswith('reselected'):
                    rig.hass.states.get('sensor.connected_vehicle').last_changed = at
                return pilot

            monkeypatch.setattr(controller, 'read_evac_charging_amps', read_pilot, raising=False)
            limit_state = rig.hass.states.get('number.shared_ev_amps')
            limit_state.state = str(pilot) if pilot else 'unavailable'
            limit_state.last_reported = datetime.now(timezone.utc)
            native_draw = 3000 if scenario.endswith('taper_reduce') else 6980
            grid_w = 450 if scenario.endswith('reduce') else 10
            sample(native_draw, native_draw + 880 - grid_w, grid_w, native_draw + 880)
            rig.live.update(site_load_power=native_draw + (1200 if scenario.endswith('bad_balance') else 880))
            data['sigenergy_coordinator'].data['export_limit_kw'] = 0
            coordinator._current_schedule = SimpleNamespace(actions=rows, last_updated=at)
            coordinator._get_current_action = lambda: rows[0]
            coordinator._last_ev_charge_schedule_updated = at
            coordinator._last_ev_charge_by_vehicle_w = {profile: [0, 0]}
            if scenario.endswith('matching_zero'):
                from power_sync.automations.shared_opportunity import update_opportunity_request
                facts = {'profile': profile, 'mode': 'solar_surplus',
                         'selection_changed': rig.hass.states.get('sensor.connected_vehicle').last_changed,
                         'solar_config': {'enabled': True}, 'solar_opportunistic_policy': 'surplus',
                         'power_kw': 7.68, 'min_power_kw': 1.44, 'allow_grid': False, 'allow_battery': False,
                         'battery_floor_soc': 0.8, 'min_start_soc': 0.8, 'allow_min_start_solar_exception': False,
                         'solar_battery_reserve_kw': 0.0, 'solar_session': session}
                request, _ = update_opportunity_request(data, facts, at)
                coordinator._adopted_shared_opportunity = {'request': request, 'schedule_updated': at, 'economic_zero': True}
            if scenario.endswith('expired'):
                monkeypatch.setattr(actions.time, 'monotonic', lambda: monotonic + 301)
            await tick()
            writes = [r.args[3] for r in rate.await_args_list]
            if scenario.endswith('reselected'):
                assert writes == [] and not replan.called
                assert adopted['current_amps'] == 0
                return
            if scenario.endswith(('hold', 'hold_then_adopt')):
                assert writes == []
                assert adopted['current_amps'] == 29
                assert replan.call_count == 1
                if scenario.endswith('hold_then_adopt'):
                    request = data['_shared_opportunity_request']
                    coordinator._last_ev_charge_by_vehicle_w = {profile: [6960, 0]}
                    coordinator._adopted_shared_opportunity = {'request': request, 'schedule_updated': at}
                    # Ordinary post-adoption Solar may issue its independently
                    # authorized one-amp retest; keep this case about takeover.
                    monkeypatch.setattr(actions, '_active_solar_retest_rate_verifiable', lambda *_: False)
                    await tick()
                    assert '_external_solar_plan_deadline' not in adopted
                    assert all(0 < x.args[3] <= 29 for x in rate.await_args_list), events[-8:]
            elif scenario.endswith('reduce'):
                assert len(writes) == 1 and 6 <= writes[0] <= (11 if scenario.endswith('taper_reduce') else 28)
                assert replan.call_count == 1
            else:
                assert writes and not any(writes)
            assert data['_shared_opportunity_request']['solar_session'] == session
            controller.start_charging.assert_not_awaited()
            return
        sample(1509, 6572, 0, 6593)
        await tick()  # Publish real request, with no adopted grant yet.
        rate.assert_not_awaited()
        request = data['_shared_opportunity_request']
        coordinator._current_schedule = SimpleNamespace(actions=rows, last_updated=at)
        coordinator._get_current_action = lambda: rows[int(at >= end)]
        coordinator._last_ev_charge_schedule_updated = at
        coordinator._last_ev_charge_by_vehicle_w = {profile: [3619.6, 0]}
        coordinator._adopted_shared_opportunity = {'request': request, 'schedule_updated': at}
        bound = {**rig.runtime['params'], '_opportunity_generation': request['generation']}
        assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, bound)
        if scenario.startswith('open_export_'):
            case = scenario.removeprefix('open_export_')
            rig.entry.options.update(battery_system='sigenergy',
                optimization_native_ac_output_single_hybrid_attested=True,
                optimization_native_ac_output_limit_w=9000 if case == 'ac_cap' else 10000)
            rig.runtime.update(current_amps=24, target_amps=24)
            coordinator._last_ev_charge_by_vehicle_w = {profile: [0 if case == 'zero' else 1679.4, 0]}
            rows[0].action = 'export' if case == 'planned_export' else 'self_consumption'
            rows[0].battery_charge_w = 1200 if case == 'protect_charge' else 0
            rows[0].battery_discharge_w = 2000 if case == 'planned_export' else 0
            data['solar_ev_headroom'].observe_open_export = Mock()
            data['solar_ev_headroom'].request = AsyncMock(return_value=False)

            def live_open(*, grid=-300, battery=0):
                ev, home = 5529, 4169
                sample(ev, ev + home - grid - battery, grid, ev + home)
                rig.live.update(native_zero_export=False, is_curtailed=False, battery_power=battery,
                                site_load_power=ev + home, load_power=home, home_load_basis='excludes_ev')
                data['sigenergy_coordinator'].data['export_limit_kw'] = 10.0

            live_open(grid=250 if case == 'import' else -300, battery=250 if case == 'battery' else 0)
            if case == 'stale':
                for sensor in ('site_observed_at', 'evac_plant_observed_at', 'evac_site_observed_at'):
                    rig.live[sensor] -= timedelta(minutes=2)
            if case == 'unpaired':
                rig.live['evac_site_observed_at'] -= timedelta(seconds=1)
            await tick()
            decision = next(e for e in reversed(events) if e['event']=='solar_rate_decision')
            if case == 'hold_then_cloud':
                assert decision['reason'] == 'solar_live_rate_retained'
                assert decision['optimizer_ceiling_amps'] == 6
                assert decision['requested_amps'] == 24
                rate.assert_not_awaited()
                assert replan.call_count == 1  # unchanged request; the live hold never demands a solve
                live_open(grid=800)
                await tick()
                assert rate.await_args is not None and rate.await_args.args[3] < 24
            else:
                assert decision['reason'] != 'solar_live_rate_retained'
                assert decision['requested_amps'] <= (0 if case == 'zero' else 6)
            controller.start_charging.assert_not_awaited()
            return
        if scenario.startswith('ac_'):
            # The site meter includes the physical EV once. A large DC surplus
            # does not give the hybrid another AC output path.
            rig.entry.options.update(battery_system='sigenergy',
                optimization_native_ac_output_single_hybrid_attested=True,
                optimization_native_ac_output_limit_w=9000 if scenario == 'ac_lower' else 10000)
            coordinator._last_ev_charge_by_vehicle_w = {profile: [7442.6, 0]}
            ramp = scenario in ('ac_ramp', 'ac_stale', 'ac_curtail', 'ac_recover')
            ev = 1509 if ramp else 7030
            home = 2250 if scenario == 'ac_low_load' else 6780
            if scenario == 'ac_grace':
                home = 10100
                params.update(min_charge_amps=6, stop_delay_minutes=2)
            load = ev + home
            grid = max(0, load - 10000)
            sample(ev, 16500, grid, load)
            rig.live.update(battery_power=load-grid-16500, site_load_power=load,
                            load_power=home, home_load_basis='excludes_ev',
                            native_zero_export=False, is_curtailed=False)
            if scenario == 'ac_curtail':
                rig.live.update(native_zero_export=True, is_curtailed=True)
            if scenario == 'ac_lag':
                rig.live['evac_power_at_site_sample'] = 1500
            if scenario == 'ac_stale':
                rig.live['evac_site_observed_at'] -= timedelta(minutes=2)
            if not ramp:
                rig.runtime.update(current_amps=31, target_amps=31)
            data['solar_ev_headroom'].request = AsyncMock(return_value=False)
            if scenario == 'ac_recover':
                rate_write_at = datetime.now(timezone.utc)
                monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: rate_write_at, raising=False)
            await tick()
            decision = next(e for e in reversed(events) if e['event']=='solar_rate_decision')
            if scenario == 'ac_curtail':
                assert decision['requested_amps'] == 8 and decision['solar_trial_active']
                assert rig.runtime['_zero_export_active_retest']['amps'] == 7
            elif backend == 'generic' and scenario == 'ac_grace':
                assert decision['requested_amps'] == 25  # existing grid-based budget
            elif backend == 'sigenergy' and scenario == 'ac_grace':
                assert decision['requested_amps'] == 6 and rate.await_args.args[3] == 6
                assert rig.runtime['low_surplus_start']
            elif backend == 'sigenergy' and scenario == 'ac_lower':
                assert decision['requested_amps'] == 9 and rate.await_args.args[3] == 9
            elif backend == 'generic' or scenario in ('ac_low_load', 'ac_lag'):
                assert decision['requested_amps'] == 31
            elif scenario == 'ac_stale':
                assert decision['requested_amps'] == 7
                rate.assert_not_awaited()
            else:
                assert decision['requested_amps'] == 13
                assert decision['ac_headroom_kw'] == pytest.approx(3.22)
                assert rate.await_args.args[3] == 13
                assert not decision['solar_trial_active']
                if scenario == 'ac_recover':
                    def recovered_sample():
                        sample(3000, 16500, 0, 5250)
                        rig.live.update(load_power=2250, site_load_power=5250, battery_power=-11250,
                                        native_zero_export=False, is_curtailed=False)

                    # First sample is inside the new raise fence; then model
                    # the same recovered load after the site meter settles.
                    assert rig.runtime['_solar_rate_changed_at'] == rate_write_at
                    recovered_sample()
                    await tick()
                    assert [c.args[3] for c in rate.await_args_list] == [13]
                    rig.runtime['_solar_rate_changed_at'] -= timedelta(seconds=30)
                    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: datetime.now(timezone.utc), raising=False)
                    recovered_sample()
                    await tick()
                    assert [c.args[3] for c in rate.await_args_list] == [13, 31], events[-3:]
            return
        if scenario == 'no_trial':
            data['_active_solar_retest_after'] = float('inf')
        if ess_case:
            rows[0].battery_charge_w = 300
            data['_active_solar_retest_after'] = float('inf')

            def ess_sample():
                sample(1509, 5800, 0, 2400)
                rig.live.update(battery_soc=97.8, battery_power=-3400)
                data['sigenergy_coordinator'].data.update(battery_power=-3.4, battery_level=97.8)

            ess_sample()
            await tick()
            assert rig.runtime['current_amps'] == 7
            rate.assert_not_awaited()
            assert not rig.runtime.get('low_surplus_start')
            at = end + timedelta(seconds=4)
            ess_sample()
            await tick()
            assert rig.runtime['current_amps'] == 7
            rate.assert_not_awaited()
            assert not rig.runtime.get('low_surplus_start')
            if scenario == 'ess_fresh_stop':
                new_request = data['_shared_opportunity_request']
                coordinator._current_schedule = SimpleNamespace(actions=[rows[1], SimpleNamespace(timestamp=end + timedelta(minutes=5))], last_updated=at)
                coordinator._last_ev_charge_schedule_updated = at
                coordinator._last_ev_charge_by_vehicle_w = {profile: [0, 0]}
                coordinator._adopted_shared_opportunity = {
                    'request': new_request, 'schedule_updated': at, 'economic_zero': True,
                }
                assert actions._shared_opportunity_handover_adopted(
                    rig.hass, rig.entry, physical, {**params, '_opportunity_generation': new_request['generation']},
                    allow_zero=True,
                )
                ess_sample()
                await tick()
                assert rig.runtime.get('pending_stop') or not rig.runtime['current_amps'], events[-3:]
            return
        if disagreement:
            sample(6045, 6966, 50, 7016)
            rig.runtime.update(current_amps=26, target_amps=26)
            coordinator._last_ev_charge_by_vehicle_w = {profile: [7680, 0]}
        if scenario == 'severe_deficit':
            trial_write_at = datetime.now(timezone.utc)
            monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: trial_write_at, raising=False)
        await tick()  # Valid current-slot grant before rollover.
        assert data['_shared_opportunity_request'] is request
        if scenario == 'early':
            assert [x.args[3] for x in rate.await_args_list] == [8]
            assert rig.runtime['_zero_export_active_retest']['amps'] == 7
            assert rig.runtime['current_amps'] == 8
            return
        before_roll = [x.args[3] for x in rate.await_args_list]
        at = end + timedelta(seconds=18.66 if disagreement else 4)
        grid_w = {'deficit': 180, 'severe_deficit': 1300}.get(scenario, -36)
        seen = datetime.now(timezone.utc)
        if scenario == 'severe_deficit':
            # The trial's site sample is fresh, but within the 15-second
            # fence for raises. It must still be allowed to force a Stop.
            assert rig.runtime['_solar_rate_changed_at'] == trial_write_at
            assert trial_write_at <= seen < trial_write_at + timedelta(seconds=15)
        sample(1756 if before_roll else 1509, 6880, grid_w, 6843, seen=seen)
        if disagreement:
            # The plant poll includes a fresh, balanced EV sample. The later
            # direct EVAC read sees different watts, so it cannot prove a gain.
            grid_w = {'meters_disagree_lower': 680, 'meters_disagree_shortfall': 5600}.get(scenario, 10)
            sample(6272, 6272 + 1357 - grid_w, grid_w, 6272 + 1357)
            rig.power.state = '6072'
            data['sigenergy_coordinator'].data['export_limit_kw'] = 0
            # A post-write poll at the observed 40-second rollover review.
            rig.runtime['_ev_rate_changed_at'] = datetime.now(timezone.utc) - timedelta(seconds=40)
            if scenario == 'meters_disagree_stale':
                stale = datetime.now(timezone.utc) - timedelta(seconds=31)
                rig.live.update(evac_site_observed_at=stale, evac_plant_observed_at=stale)
                data['sigenergy_coordinator'].data['evac_plant_observed_at'] = stale
            if scenario == 'meters_disagree_changed_during_write':
                async def changed(amps):
                    assert amps == 26
                    data['sigenergy_coordinator'].data['evac_plant_observed_at'] = datetime.now(timezone.utc)
                    assert not getattr(controller, '_shared_write_authorized')()
                    return None  # The hardware adapter rejects the write at its seam.

                controller.set_verified_evac_charging_amps.side_effect = changed
            if scenario == 'meters_disagree_adopted_zero':
                # Model the optimizer adopting an explicit zero before the tick.
                from power_sync.automations.shared_opportunity import update_opportunity_request
                facts = {k: v for k, v in request.items() if k not in ('generation', 'decided_at')}
                new_request, _ = update_opportunity_request(data, facts, at)
                coordinator._current_schedule = SimpleNamespace(
                    actions=[rows[1], SimpleNamespace(timestamp=end + timedelta(minutes=5))], last_updated=at)
                coordinator._get_current_action = lambda: rows[1]
                coordinator._last_ev_charge_schedule_updated = at
                coordinator._last_ev_charge_by_vehicle_w = {profile: [0, 0]}
                coordinator._adopted_shared_opportunity = {
                    'request': new_request, 'schedule_updated': at, 'economic_zero': True,
                }
        if scenario == 'no_pair':
            rig.live['evac_site_observed_at'] -= timedelta(minutes=2)
            data['sigenergy_coordinator'].data['evac_plant_observed_at'] -= timedelta(minutes=2)
        if scenario == 'deadline':
            rig.runtime['_zero_export_active_retest']['deadline'] = actions.time.monotonic() - 1
        assert actions._optimizer_planned_ev_charge_kw(rig.hass, rig.entry, physical, params) == 0.0
        assert not actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, bound)
        await tick()
        if disagreement:
            assert before_roll == [27]
            writes = [x.args[3] for x in rate.await_args_list]
            if scenario in ('meters_disagree_shortfall', 'meters_disagree_adopted_zero',
                            'meters_disagree_stale', 'meters_disagree_changed_during_write'):
                assert writes == ([27, 26, 0, 0] if scenario.endswith('during_write') else [27, 0, 0])
                assert rig.runtime['pending_stop']['lease'] is lease
            else:
                assert writes == [27, 24 if scenario == 'meters_disagree_lower' else 26]
                assert not rig.runtime.get('pending_stop')
                assert not rig.runtime.get('_zero_export_active_retest')
            controller.start_charging.assert_not_awaited()
            return
        assert data['_shared_opportunity_request'] is not request
        assert replan.call_count == 2
        if scenario in ('rollover', 'adopt_positive', 'adopt_zero'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list] == [8]
            assert rig.runtime['current_amps'] == 8
            assert rig.runtime.get('_zero_export_active_retest')
            assert not rig.runtime.get('pending_stop')
            if scenario != 'rollover':
                accepted = scenario == 'adopt_positive'
                new_request = data['_shared_opportunity_request']
                assert new_request.get('solar_session') == session
                coordinator._current_schedule = SimpleNamespace(actions=[rows[1], SimpleNamespace(timestamp=end + timedelta(minutes=5))], last_updated=at)
                coordinator._get_current_action = lambda: rows[1]
                coordinator._last_ev_charge_schedule_updated = at
                coordinator._last_ev_charge_by_vehicle_w = {profile: [2000 if accepted else 0, 0]}
                coordinator._adopted_shared_opportunity = {
                    'request': new_request, 'schedule_updated': at, 'economic_zero': not accepted,
                }
                adopted = {**params, '_opportunity_generation': new_request['generation']}
                assert actions._shared_opportunity_handover_adopted(rig.hass, rig.entry, physical, adopted, allow_zero=True)
                retest = rig.runtime['_zero_export_active_retest']
                retest['settled_after'] = datetime.now(timezone.utc) - timedelta(seconds=1)
                sample(1756, 6880, -36, 6843)
                await tick()
                assert bool(rig.runtime.get('pending_stop')) is not accepted
                if accepted:
                    assert rig.runtime['current_amps'] == 8
                    assert not rig.runtime.get('_zero_export_active_retest')
        elif scenario in ('deadline', 'deficit'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list] == [8, 7]
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('_zero_export_active_retest')
            assert not rig.runtime.get('pending_stop')
        elif scenario in ('severe_deficit', 'no_pair'):
            assert before_roll == [8]
            assert [x.args[3] for x in rate.await_args_list][1:] == [0, 0]
            assert rig.runtime['pending_stop']['lease'] is lease
        else:
            assert [x.args[3] for x in rate.await_args_list] == []
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('pending_stop')
            assert not rig.runtime.get('_zero_export_active_retest')
        controller.start_charging.assert_not_awaited()

    asyncio.run(cycle())
