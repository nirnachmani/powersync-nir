"""Standalone Solar Surplus through the native EVAC rate adapter, without hardware I/O."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_active_solar_slot_boundary import _isolated_planner_import  # noqa: F401
from test_shared_pause_battery_callbacks import actions, ownership, rig  # noqa: F401
from test_shared_pause_evac_behavior import FakeEvac


@pytest.mark.parametrize('export_write_allowed', [False, True])
@pytest.mark.parametrize('outcome', [
    'solar', 'shortfall', 'stale', 'ownership', 'write_race', 'optimizer', 'pilot_mismatch',
    'legacy_release', 'severe_shortfall', 'rollback_readback_fails', 'battery_support', 'changed_site_sample',
])
def test_unshared_evac_zero_export_running_rate(rig, monkeypatch, export_write_allowed, outcome):
    from power_sync.solar_ev_headroom import SolarEVHeadroom

    physical = 'sigenergy_charger'
    rig.entry.options = {'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid'}
    params = {'vehicle_id': physical, 'charger_type': 'sigenergy', 'sigenergy_charger_type': 'evac',
              'owner_mode': 'solar_surplus', 'dynamic_mode': 'solar_surplus', 'min_charge_amps': 6,
              'max_charge_amps': 16, 'voltage': 240, 'phases': 1, 'max_grid_import_kw': 10}
    rig.runtime.update(params=params, session_id='running-evac', current_amps=6, target_amps=6)
    rig.runtime.pop('active_profile_id', None)
    actions._dynamic_ev_state[rig.entry.entry_id] = {physical: rig.runtime}
    ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='solar_surplus',
                                 session_id='running-evac')
    data = rig.hass.data['power_sync'][rig.entry.entry_id]
    data['automation_store']._data['solar_surplus_config'] = {'enabled': True, 'household_buffer_kw': 0}
    export_open = False

    async def set_export(*, opening):
        nonlocal export_open
        export_open = opening
        return True

    reconcile = AsyncMock(side_effect=set_export)
    eligible = AsyncMock(return_value=export_write_allowed)
    headroom = data['solar_ev_headroom'] = SolarEVHeadroom(
        identity=['sigenergy', 'offline'], saved=None, persist=AsyncMock(), eligible=eligible,
        reconcile=reconcile, abort=AsyncMock(return_value=True), schedule=lambda *_: lambda: None,
        current=lambda: True,
    )
    controller = FakeEvac()
    # Simulate only the charger transport; record writes after the final authorization check.
    writes = []
    ev_w = 1440
    pilot_amps = 9 if outcome == 'pilot_mismatch' else 6

    def replace_owner():
        ownership.claim_ev_ownership(rig.hass, rig.entry, physical, owner_mode='manual',
                                     session_id='replacement')

    async def set_limit(amps):
        nonlocal ev_w, pilot_amps
        if outcome == 'write_race' and amps == 7:
            replace_owner()
        if outcome == 'changed_site_sample' and amps == 7:
            observe(grid_w=240)  # A newer poll supersedes admission before the transport write.
        if not controller._shared_write_authorized():
            return False
        writes.append(amps)
        pilot_amps = amps
        ev_w = 240 * amps
        return True

    async def set_verified_limit(amps):
        if outcome == 'rollback_readback_fails' and amps == 6:
            return None
        return amps if await set_limit(amps) else None

    async def stop():
        if not controller._shared_write_authorized():
            return False
        writes.append(0)
        return True

    controller._shared_write_authorized = lambda: True  # An ordinary unshared call need not set a guard.
    controller.set_charging_amps.side_effect = set_limit
    controller.set_verified_evac_charging_amps.side_effect = set_verified_limit
    monkeypatch.setattr(controller, 'read_evac_charging_amps', AsyncMock(side_effect=lambda: pilot_amps), raising=False)
    controller.stop_charging.side_effect = stop
    monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
    monkeypatch.setattr(actions, '_read_sigenergy_charger_power_kw', AsyncMock(side_effect=lambda *_: ev_w / 1000))

    def observe(*, grid_w=0, battery_w=0, age=0):
        at = datetime.now(timezone.utc) - timedelta(seconds=age)
        if export_open:
            grid_w = -4000
        pv_w = 500 + ev_w - grid_w - battery_w
        rig.live.update(battery_soc=100, battery_power=battery_w, grid_power=grid_w, solar_power=pv_w,
                        load_power=500 + ev_w, native_zero_export=not export_open, is_curtailed=not export_open,
                        site_observed_at=at, evac_plant_observed_at=at,
                        evac_site_observed_at=None if outcome == 'legacy_release' else at,
                        evac_power_at_site_sample=ev_w)
        data['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={
            'last_update': at, 'evac_plant_observed_at': at, 'export_limit_kw': 5. if export_open else 0.,
            'solar_power': pv_w / 1000, 'grid_power': grid_w / 1000, 'battery_power': battery_w / 1000,
            'load_power': (500 + ev_w) / 1000, 'battery_level': 100,
        })

    async def tick():
        await actions._dynamic_ev_update(rig.hass, rig.entry, rig.entry.entry_id, physical)

    async def scenario():
        if outcome == 'optimizer':
            data['optimization_coordinator'] = SimpleNamespace(_enabled=True)
        observe()
        await tick()
        if outcome == 'legacy_release':
            assert not writes
            assert export_open == export_write_allowed
            observe()
            await tick()
            assert writes == ([16] if export_write_allowed else [])
            if export_write_allowed:
                observe()
                await tick()
                assert not export_open
                assert [c.kwargs['opening'] for c in reconcile.await_args_list] == [True, False]
                controller.start_charging.assert_awaited_once()
            else:
                reconcile.assert_not_awaited()
                controller.start_charging.assert_not_awaited()
            return
        if outcome in {'optimizer', 'write_race', 'pilot_mismatch', 'changed_site_sample'}:
            assert 7 not in writes
            if outcome != 'optimizer':
                assert writes == []
                assert not rig.runtime.get('_zero_export_active_retest')
            return
        assert writes == [7]
        assert rig.runtime['current_amps'] == 7
        await tick()  # The same paired sample cannot prove or stack the increment.
        assert writes == [7]
        trial = rig.runtime['_zero_export_active_retest']
        trial['settled_after'] = datetime.now(timezone.utc)
        if outcome == 'ownership':
            replace_owner()
        if outcome == 'stale':
            trial['deadline'] = actions.time.monotonic() - 1
        grid_w = {'shortfall': 240, 'severe_shortfall': 700, 'rollback_readback_fails': 240}.get(outcome, 0)
        observe(grid_w=grid_w, battery_w=240 if outcome == 'battery_support' else 0,
                age=60 if outcome == 'stale' else 0)
        await tick()
        stop_fallback = outcome in {'severe_shortfall', 'rollback_readback_fails'}
        rollback = outcome in {'shortfall', 'stale', 'battery_support'}
        assert writes == ([7, 0] if stop_fallback else [7, 6] if rollback else [7])
        if outcome == 'solar':
            assert rig.runtime['current_amps'] == 7
            assert not rig.runtime.get('_zero_export_active_retest')
            await tick()  # Neither another current step nor an export release on accepted evidence.
            assert writes == [7]
        if rollback or stop_fallback:
            assert rig.runtime['current_amps'] == (0 if stop_fallback else 6)
            assert not rig.runtime.get('_zero_export_active_retest')

    asyncio.run(scenario())
    if outcome != 'legacy_release':
        controller.start_charging.assert_not_awaited()
    if outcome not in {'optimizer', 'legacy_release'}:
        reconcile.assert_not_awaited()
        assert headroom.lease is None
