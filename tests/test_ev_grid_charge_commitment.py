"""A car must respect the active battery charge target, not its nameplate."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_battery_export_allowed_slots import _FakeBattery, _execution_coordinator, _isolated_optimizer_module
from test_shared_loadpoint_action_guard import _Entry, _Hass, actions, ownership
from test_shared_pause_evac_behavior import FakeEvac, setup


def _sigenergy_force(hass, entry, now, *, action="charge", force="active", watts=6400.):
    planned_w = 0. if force == "zero_plan" else 4000.
    row = SimpleNamespace(
        action=action, battery_charge_w=planned_w, power_w=planned_w, timestamp=now - timedelta(minutes=1),
    )
    snapshot = {
        "type": "charge", "active": True, "source": "manual" if force == "manual" else "optimizer",
        "scope": "external" if force == "manual" else "optimizer", "power_w": watts,
        "expires_at": now + timedelta(seconds=-1 if force == "expired" else 120),
        "charge_target_changed_at": now - timedelta(minutes=2 if force == "slot_old" else .5),
    }
    coordinator = SimpleNamespace(
        _enabled=True, battery_system="sigenergy", _adopted_smart_handover={},
        _config=SimpleNamespace(interval_minutes=5, allow_grid_charge=True),
        _get_current_action=lambda: None if force == "missing_plan" else row,
        _get_active_force_state=lambda: snapshot,
    )
    hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = coordinator
    return snapshot


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize(("action", "reserve", "force", "expected"), [
    ("charge", True, "active", 10),
    ("charge", False, "active", 14),
    ("charge", True, "expired", 14),
    ("charge", True, "manual", 14),
    ("charge", True, "slot_old", 14),
    ("charge", True, "superseded", 10),
    ("charge", True, "split", 14),
    ("charge", True, "zero_plan", 14),
    ("charge", True, "missing_plan", 14),
    ("self_consumption", True, "active", 14),
])
def test_grid_charge_commitment_sets_running_ev_rate(monkeypatch, backend, action, reserve, force, expected):
    hass, entry = _Hass(), _Entry()
    entry.options = {k: v for k, v in entry.options.items() if not k.startswith("shared_loadpoint_")}
    if backend == "sigenergy":
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
            sigenergy_charger_type="evac", sigenergy_charger_host="charger.invalid")
    vehicle = "generic_ev" if backend == "generic" else "sigenergy_charger"
    now = datetime.now(timezone.utc)
    snapshot = _sigenergy_force(hass, entry, now, action=action, force=force,
                                watts=4000. if force in ("split", "superseded") else 6400.)
    params = {"charger_type": backend, "sigenergy_charger_type": "evac" if backend == "sigenergy" else None,
        "charger_switch_entity": "switch.shared_ev", "charger_amps_entity": "number.shared_ev_amps",
        "dynamic_mode": "battery_target", "owner_mode": "scheduled", "reserve_battery_charge": reserve,
        "min_charge_amps": 6, "max_charge_amps": 32, "voltage": 230, "phases": 1}
    state = {"active": True, "charging_started": True, "current_amps": 10, "target_amps": 10, "params": params}
    monkeypatch.setattr(actions, "_dynamic_ev_state", {entry.entry_id: {vehicle: state}})
    site = {"site_measured_at": now, "solar_power": 0., "battery_power": -5400., "grid_power": 8500.,
        "load_power": 3100., "ev_power": 2300., "battery_soc": 50.}
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=site))
    async def read_import_limit(*_):
        if force == "superseded":
            snapshot["power_w"] = 6400.
        return 9.5
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", read_import_limit)
    command = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "_set_vehicle_amps", command)

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, vehicle))

    assert state["current_amps"] == expected
    assert [call.args[3] for call in command.await_args_list] == ([] if expected == 10 else [expected])


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("case", ["ramping", "ordinary_split", "priority", "unselected", "superseded"])
def test_shared_first_start_respects_current_grid_charge_without_granting_authority(monkeypatch, backend, case):
    hass, entry, _, physical, params, runtime, _ = setup(backend)
    profile = "shared_ev_profile_a"
    entry.options = {**entry.options, "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc"}
    original_state = hass.states.get
    hass.states.get = lambda key: SimpleNamespace(state="14") if key == "sensor.tank_soc" else original_state(key)
    hass.states.get("switch.shared_ev").state = "off"
    now = datetime.now(timezone.utc)
    selector = hass.states.get("sensor.connected_vehicle")
    selector.last_changed = now - timedelta(minutes=1)
    snapshot = _sigenergy_force(hass, entry, now, watts=4000. if case in ("ordinary_split", "superseded") else 6400.)
    hass.data["power_sync"][entry.entry_id]["amber_prices"] = {"import_cents": -5}
    runtime.update(current_amps=0, charging_started=False)
    incoming = {**params, "owner_mode": "smart_schedule", "_smart_handover_source": "grid_free",
                "dynamic_mode": "battery_target", "_optimizer_smart_start": False,
                "sigenergy_charger_type": "evac" if backend == "sigenergy" else None,
                "charger_power_entity": "sensor.shared_ev_power", "voltage": 230,
                "allow_ownership_takeover": True, "no_grid_import": False,
                "reserve_battery_charge": case != "priority", "notify_on_start": False}
    monkeypatch.setattr(actions, "_smart_schedule_effective_authorizations", {})
    monkeypatch.setattr(actions, "_dynamic_ev_state", {entry.entry_id: {physical: runtime}})
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source="grid_free", hass=hass)
    if case == "unselected":
        selector.state = "tesla"
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=12.5))
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value={
        "battery_soc": 50., "grid_power": 10700., "battery_power": -5400., "solar_power": 0.,
        "load_power": 5300., "site_measured_at": now,
    }))
    monkeypatch.setattr(actions, "_observe_shared_loadpoint_for_direct_lease", AsyncMock(
        return_value=SimpleNamespace(binding_id=physical, fresh=True, charging=False)))
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    controller = FakeEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: controller)
    if case == "superseded":
        async def wake(*_, **__):
            await asyncio.sleep(0)
            snapshot["power_w"] = 6400.
            return True

        async def pending_limit(_amps):
            await wake()
            return controller._shared_write_authorized()

        if backend == "generic":
            monkeypatch.setattr(actions, "_run_pre_charge_wake_sequence", wake)
        else:
            controller.set_charging_amps.side_effect = pending_limit

    if case != "superseded":
        assert asyncio.run(actions._evac_battery_only_handover_ready(
            hass, entry, physical, dict(incoming),
        )) is (case in ("ordinary_split", "priority"))

    permitted = case in ("ordinary_split", "priority")
    assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming)) is permitted
    if backend == "generic":
        writes = [req.args[:2] for req in hass.services.async_call.await_args_list]
        assert writes.count(("switch", "turn_on")) == int(permitted)
        assert ("switch", "turn_off") not in writes
        if case == "superseded":
            assert ("number", "set_value") not in writes
    else:
        assert controller.start_charging.await_count == int(permitted)
        controller.stop_charging.assert_not_awaited()
    if case != "superseded":
        assert (actions._dynamic_ev_state[entry.entry_id][physical] is not runtime) is permitted


def _charger_writes(hass, controller, backend):
    if backend == "sigenergy":
        return controller.writes
    return [(service, data.get("value")) for _, service, data in
            (call.args for call in hass.services.async_call.await_args_list)
            if service in {"set_value", "turn_on", "turn_off"}]


class _RecordingEvac(FakeEvac):
    def __init__(self, before_limit=None):
        super().__init__()
        self.writes = []
        self.before_limit = before_limit

    async def set_amps(self, amps):
        if self.before_limit:
            await self.before_limit()
        if not self._shared_write_authorized():
            return False
        self.writes.append(("set_value", amps))
        return True

    async def start(self, amps=None):
        if not self._shared_write_authorized():
            return False
        self.writes.append(("turn_on", None))
        return True

    async def stop(self):
        if not self._shared_write_authorized():
            return False
        self.writes.append(("turn_off", None))
        return True


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_running_shared_charger_sheds_actual_current_to_protect_battery(monkeypatch, backend):
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    now = datetime.now(timezone.utc)
    hass.states.get("sensor.connected_vehicle").last_changed = now - timedelta(minutes=1)
    hass.states.get("number.shared_ev_amps").state = "14"
    params.update(owner_mode="scheduled", dynamic_mode="battery_target", reserve_battery_charge=True,
                  sigenergy_charger_type="evac" if backend == "sigenergy" else None,
                  min_charge_amps=6, max_charge_amps=32, voltage=230, phases=1)
    lease.update(owner_mode="scheduled", last_commanded_amps=14)
    runtime.update(charging_started=True, current_amps=14, target_amps=14)
    force = _sigenergy_force(hass, entry, now, watts=4000.)
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value={
        "site_measured_at": now, "solar_power": 0., "battery_power": -5400., "grid_power": 9420.,
        "load_power": 4020., "ev_power": 3220., "battery_soc": 50.,
    }))
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=9.5))
    device = _RecordingEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)

    async def update_twice():
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert (_charger_writes(hass, device, backend), runtime["current_amps"]) == ([], 14)
        force["power_w"] = 6400.
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)

    asyncio.run(update_twice())

    writes_and_rate = (_charger_writes(hass, device, backend), runtime["current_amps"])
    assert writes_and_rate == ([("set_value", 10)], 10), f"actual writes and rate: {writes_and_rate}"
    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("case, expected", [
    ("noise", 14), ("smart_noise", 14), ("real_overshoot", 11), ("near_reserve", 13), ("shortfall", 10),
    ("stale_site", 13), ("skewed_charger_meter", 13), ("no_charger_readback", 13), ("adopted_ceiling", 10),
    ("no_grid", 0),
    ("boundary_100w", 14), ("above_101w", 13), ("stale_charger_meter", 13),
    ("binding_phase_limit", 10), ("idle", 0),
])
def test_running_shared_ev_holds_beside_battery_only_for_meter_noise(monkeypatch, backend, case, expected):
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    monkeypatch.setattr(actions, "_phase_load_management_targets", {})
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now)
    hass.states.get("sensor.connected_vehicle").last_changed = now - timedelta(minutes=2)
    initial_amps = 0 if case == "idle" else 14
    hass.states.get("switch.shared_ev").state = "on" if initial_amps else "off"
    hass.states.get("number.shared_ev_amps").state = str(initial_amps)
    mode = "smart_schedule" if case == "smart_noise" else "scheduled"
    params.update(owner_mode=mode, dynamic_mode="battery_target", reserve_battery_charge=True,
                  no_grid_import=case == "no_grid",
                  sigenergy_charger_type="evac" if backend == "sigenergy" else None,
                  min_charge_amps=6, max_charge_amps=32, voltage=230, phases=1)
    lease.update(owner_mode=mode, last_commanded_amps=initial_amps)
    runtime.update(charging_started=bool(initial_amps), current_amps=initial_amps, target_amps=initial_amps)
    _sigenergy_force(hass, entry, now, watts=4000.)
    site_data = hass.data["power_sync"][entry.entry_id]
    coordinator = site_data["optimization_coordinator"]
    slot = coordinator._get_current_action()
    # Leave planned room up to 32 A in the hold cases so the EV ceiling cannot
    # explain the lack of a rate increase (or an idle Start).
    allocation = 2300. if case == "adopted_ceiling" else 7360.
    coordinator._current_schedule = SimpleNamespace(actions=[slot], last_updated=now)
    coordinator._last_ev_charge_schedule_updated = now
    coordinator._last_ev_charge_by_vehicle_w = {"shared_ev_profile_a": [allocation]}

    import_limit_kw = 14.2 if case in {"boundary_100w", "above_101w"} else 9.5
    grid_w = {"boundary_100w": 14300., "above_101w": 14301., "real_overshoot": 10120.}.get(case, 9520.)
    battery_w = {"near_reserve": 4100., "shortfall": 3000.}.get(case, 5400.)
    site = {
        "site_measured_at": now - timedelta(minutes=2) if case == "stale_site" else now,
        "solar_power": 0., "battery_power": -battery_w, "grid_power": grid_w,
        "load_power": grid_w - battery_w, "ev_power": 3220., "battery_soc": 50.,
    }
    original = hass.states.get
    entry.options = {**entry.options, "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc"}
    readings = {"sensor.tank_soc": SimpleNamespace(state="50", last_updated=now)}
    hass.states.get = lambda entity: readings.get(entity) or original(entity)
    if case == "binding_phase_limit":
        params.update(phase_assignment="l1", observed_charge_current_entity="sensor.ev_current")
        site_data["automation_store"]._data["home_power_settings"] = {
            "phase_type": "three", "max_grid_import_amps": 32,
            "phase_load_management_enabled": True, "phase_current_safety_margin_amps": 2,
            **{f"phase_current_entity_l{i}": f"sensor.l{i}_current" for i in range(1, 4)},
        }
        for entity, amps in {"sensor.l1_current": 34, "sensor.l2_current": 4,
                             "sensor.l3_current": 3, "sensor.ev_current": 14}.items():
            readings[entity] = SimpleNamespace(
                state=str(amps), attributes={"unit_of_measurement": "A"}, last_reported=now,
            )
    if case != "no_charger_readback":
        meter_at = now - timedelta(seconds={"skewed_charger_meter": 6, "stale_charger_meter": 31}.get(case, 0))
        if backend == "generic":
            readings["sensor.shared_ev_power"] = SimpleNamespace(
                state="3220", attributes={"unit_of_measurement": "W"}, last_reported=meter_at,
            )
        else:
            site_data.update(observed_sigenergy_charger_state_at=meter_at,
                             observed_sigenergy_charger_state=SimpleNamespace(
                                 charger_type="evac", status="c2", is_charging=True, power_kw=3.22))
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=site))
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=import_limit_kw))
    device = _RecordingEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical))

    actual = _charger_writes(hass, device, backend), runtime["current_amps"]
    if case == "binding_phase_limit":
        phase = site_data.get("phase_load_management_status", {})
        assert (phase.get("limiting_phase"), phase.get("allocated_amps")) == ("l1", 10), repr(phase)
        assert actual[0] == [("set_value", 10)]
    elif case == "no_grid":
        # A dispatched Stop is not physical settlement; the last applied rate stays visible.
        assert actual == ([("turn_off", None)], 14)
    elif case == "idle":
        # Even positive charger feedback from the last interval cannot Start an idle EV.
        assert actual == ([], 0)
        assert runtime["charging_started"] is False
    else:
        assert actual == ([] if expected == 14 else [("set_value", expected)], expected)
    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("stage", ["first_start", "idle_handover"])
@pytest.mark.parametrize("change", ["replace_plan", "lose_force_owner", "acknowledge_clamp"])
def test_changed_battery_commitment_requires_a_fresh_start_budget(monkeypatch, backend, stage, change):
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    profile = "shared_ev_profile_a"
    entry.options = {**entry.options, "shared_loadpoint_profile_a_soc_entity": "sensor.tank_soc"}
    original_state = hass.states.get
    hass.states.get = lambda key: SimpleNamespace(state="14") if key == "sensor.tank_soc" else original_state(key)
    hass.states.get("switch.shared_ev").state = "off"
    now = datetime.now(timezone.utc)
    hass.states.get("sensor.connected_vehicle").last_changed = now - timedelta(minutes=1)
    site = hass.data["power_sync"][entry.entry_id]
    snapshot = _sigenergy_force(hass, entry, now, watts=4000. if change == "replace_plan" else 6400.)
    coordinator = site["optimization_coordinator"]
    if change == "acknowledge_clamp":
        row = coordinator._get_current_action()
        row.power_w = row.battery_charge_w = snapshot["power_w"] = 8400.
    site["amber_prices"] = {"import_cents": -5}
    runtime.update(current_amps=0, charging_started=False)
    if stage == "first_start":
        actions._dynamic_ev_state[entry.entry_id].clear()
        assert ownership.release_ev_ownership(hass, entry, physical, command=None) is lease
    incoming = {**params, "owner_mode": "smart_schedule", "_smart_handover_source": "grid_free",
                "dynamic_mode": "battery_target", "_optimizer_smart_start": False,
                "sigenergy_charger_type": "evac" if backend == "sigenergy" else None,
                "charger_power_entity": "sensor.shared_ev_power", "voltage": 230,
                "allow_ownership_takeover": True, "no_grid_import": False,
                "reserve_battery_charge": True, "notify_on_start": False}
    monkeypatch.setattr(actions, "_smart_schedule_effective_authorizations", {})
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source="grid_free", hass=hass)
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=12.5))
    readings = {"battery_soc": 50., "grid_power": 10100., "battery_power": -5400., "solar_power": 0.,
                "load_power": 4700., "site_measured_at": now}
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value=readings))
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    changed = False

    async def change_commitment(*_, **__):
        nonlocal changed
        if not changed:
            await asyncio.sleep(0)
            if change == "replace_plan":
                row = coordinator._get_current_action()
                new_row = SimpleNamespace(action="charge", battery_charge_w=4000., power_w=4000.,
                                          timestamp=row.timestamp + timedelta(seconds=30))
                coordinator._get_current_action = lambda: new_row
                coordinator._get_active_force_state = lambda: {**snapshot, "power_w": 7700.,
                                                                 "charge_target_changed_at": now}
            elif change == "acknowledge_clamp":
                row = coordinator._get_current_action()
                snapshot.update(power_w=5400., charge_command_plan=(row.timestamp, row.power_w))
            else:
                coordinator._get_active_force_state = lambda: {**snapshot, "scope": "external", "source": "manual",
                                                                 "power_w": 5400.}
            changed = True
        return True

    async def observe_idle(*_):
        if stage == "idle_handover":
            await change_commitment()
        return SimpleNamespace(binding_id=physical, fresh=True, charging=False)

    monkeypatch.setattr(actions, "_observe_shared_loadpoint_for_direct_lease", observe_idle)
    if stage == "first_start" and backend == "generic":
        monkeypatch.setattr(actions, "_run_pre_charge_wake_sequence", change_commitment)
    device = _RecordingEvac(change_commitment if stage == "first_start" and backend == "sigenergy" else None)
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)

    admitted = asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming))
    assert changed
    admission_and_writes = (admitted, _charger_writes(hass, device, backend))
    assert admission_and_writes == (False, []), f"actual admission and writes: {admission_and_writes}"
    if stage == "idle_handover":
        assert actions._dynamic_ev_state[entry.entry_id][physical] is runtime
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease
    else:
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
    if change != "lose_force_owner":
        # Neither a larger commitment nor a newly clamped battery grants
        # enough headroom for a fresh Start at the charger's minimum.
        assert not asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming))
        assert not _charger_writes(hass, device, backend)
    else:
        # Once the extra optimizer reservation has gone, budget from the current
        # ordinary plan and measured site load, not the previous 6.4 kW command.
        assert asyncio.run(actions._action_start_ev_charging_dynamic(hass, entry, incoming))
        assert _charger_writes(hass, device, backend) == [("set_value", 10), ("turn_on", None)]
        assert actions._dynamic_ev_state[entry.entry_id][physical]["current_amps"] == 10


@pytest.mark.parametrize('change,expected_kw', [('native', 10.), ('raised', 16.0378),
                                               ('site_only', 16.0378), ('other_slot', 16.0378)])
def test_acknowledged_native_input_command_bounds_ev_reserve(monkeypatch, change, expected_kw):
    hass, entry, _, _, params, _, _ = setup('sigenergy')
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=1)
    action = SimpleNamespace(action='charge', timestamp=start, power_w=16037.8)
    force = dict(active=True, type='charge', source='optimizer', scope='optimizer', power_w=10000.,
                 charge_target_changed_at=now, expires_at=now + timedelta(minutes=3),
                 charge_command_plan=(start, action.power_w))
    optimizer = SimpleNamespace(_enabled=True, battery_system='sigenergy',
        _config=SimpleNamespace(allow_grid_charge=True, interval_minutes=5),
        _get_current_action=lambda: action, _get_active_force_state=lambda: force)
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = optimizer
    if change != 'site_only':
        entry.options.update(battery_system='sigenergy', optimization_native_ac_input_limit_w=10000,
                             optimization_native_ac_output_single_hybrid_attested=True)
    if change == 'raised':
        force['power_w'] = action.power_w
    if change == 'other_slot':
        force['charge_command_plan'] = (start - timedelta(minutes=5), action.power_w)
    assert actions._ev_battery_charge_reservation_plan_kw(hass, entry, params, 16.0378) == expected_kw


@pytest.mark.parametrize('case', ['safe', 'site_overload', 'expired', 'new_confirmed_price'])
def test_smart_price_gap_rate_does_not_follow_forecast_zero(monkeypatch, case):
    from test_ev_price_level_ownership import ev_planner as ev_charging_planner

    monkeypatch.setattr(actions, '_dynamic_ev_state', {})
    hass, entry, _, physical, params, runtime, lease = setup('generic')
    now = datetime.now(timezone.utc)
    end = now - timedelta(seconds=90 if case == 'expired' else 20)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
    monkeypatch.setattr(actions.dt_util, 'utcnow', lambda: now)
    params.update(owner_mode='smart_schedule', dynamic_mode='battery_target', voltage=230, phases=1,
                  no_grid_import=False, min_charge_amps=6, max_charge_amps=32)
    lease.update(owner_mode='smart_schedule', last_commanded_amps=16)
    runtime.update(current_amps=16, target_amps=16, charging_started=True)
    hass.states.get('number.shared_ev_amps').state = '16'
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(hours=1)
    monkeypatch.setattr(actions, '_running_charger_confirms_availability', lambda *_: True)
    scope = actions._running_ev_gap_scope(hass, entry, physical, params, runtime)
    assert scope is not None
    runtime['_smart_amber_price_grant'] = (scope, (1,), end, 'grid_free')
    monkeypatch.setattr(ev_charging_planner, 'get_auto_schedule_executor', lambda: SimpleNamespace(
        config_entry=entry, get_state=lambda _: SimpleNamespace(settings_revision=1),
        planner=SimpleNamespace(_is_grid_charging_blocked_at=lambda _: False)))
    rows = [] if case != 'new_confirmed_price' else [dict(channelType='general', type='CurrentInterval',
        startTime=end.isoformat(), endTime=(end+timedelta(minutes=5)).isoformat(), duration=5,
        perKwh=22., estimate=False)]
    hass.data['power_sync'][entry.entry_id]['amber_coordinator'] = SimpleNamespace(data={'current': rows})
    monkeypatch.setattr(actions, '_optimizer_planned_ev_charge_kw', lambda *_: 0.)
    monkeypatch.setattr(actions, '_resolve_max_grid_import_kw', AsyncMock(return_value=14.2))
    live = dict(site_measured_at=now, solar_power=4000., battery_power=0., battery_soc=100.,
                grid_power=14800. if case == 'site_overload' else 200., load_power=4200., ev_power=3680.)
    monkeypatch.setattr(actions, '_get_tesla_live_status', AsyncMock(return_value=live))
    rate = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, '_set_vehicle_amps', rate)
    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical))
    if case == 'safe':
        rate.assert_not_awaited()
    else:
        rate.assert_awaited_once()
        assert rate.await_args is not None
        amps = rate.await_args.args[3]
        assert 6 <= amps < 16 if case == 'site_overload' else amps == 0


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("case", ["limited", "taper", "failed", "manual", "replanned", "expired", "priority", "near_full"])
def test_acknowledged_site_clamp_does_not_look_like_taper(monkeypatch, backend, case):
    """Replay one adopted battery row and the actual shared charger write path."""
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    hass, entry, _, physical, params, runtime, lease = setup(backend)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is not None else instant.replace(tzinfo=None)

    now = instant = Clock.fromtimestamp(datetime.now(timezone.utc).timestamp(), timezone.utc)
    monkeypatch.setattr(actions, "datetime", Clock)
    monkeypatch.setattr(actions.dt_util, "utcnow", lambda: instant)
    hass.states.get("sensor.connected_vehicle").last_changed = now - timedelta(minutes=1)
    hass.states.get("number.shared_ev_amps").state = "32"
    params.update(owner_mode="scheduled", dynamic_mode="battery_target", reserve_battery_charge=case != "priority",
                  sigenergy_charger_type="evac" if backend == "sigenergy" else None,
                  min_charge_amps=6, max_charge_amps=32, voltage=230, phases=1)
    lease.update(owner_mode="scheduled", last_commanded_amps=32)
    runtime.update(charging_started=True, current_amps=32, target_amps=32)
    runtime["_battery_acceptance_learner"] = {"target_kw": 8., "last_soc": 50., "learned_kw": 2.4}

    battery = _FakeBattery(force_charge_result=case != "failed")

    # Site load includes the car. In the taper counterexample the battery was
    # commanded with room for 8 kW, but only drew 2.4 kW when the car was sampled.
    battery_command_load = 6.2 if case == "taper" else 11.8
    action = SimpleNamespace(action="charge", timestamp=now - timedelta(minutes=1),
                             power_w=8000., battery_charge_w=8000.)
    command = 8000. if case == "taper" else 2400.
    # Scope the optimizer fixture's module stubs to battery dispatch; the EV
    # dispatch below needs the real shared-loadpoint and integration constants.
    with _isolated_optimizer_module() as optimizer_module, monkeypatch.context() as battery_fixture:
        battery_fixture.setattr(optimizer_module.dt_util, "utcnow", lambda: now)
        battery_fixture.setattr(optimizer_module.dt_util, "now", lambda: now)
        coordinator = _execution_coordinator(optimizer_module, battery, soc=.5)
        coordinator.battery_system = "sigenergy"
        coordinator._enabled = True
        coordinator._config.max_grid_import_w = 14200
        coordinator._config.max_charge_w = 15000
        coordinator._last_import_prices = [0.]
        coordinator.energy_coordinator = SimpleNamespace(data={
            "solar_power": 0., "load_power": battery_command_load,
            "grid_power": battery_command_load, "battery_power": 0.,
        })
        coordinator._current_schedule = SimpleNamespace(actions=[action])
        coordinator._get_current_action = lambda: coordinator._current_schedule.actions[0]
        asyncio.run(coordinator._execute_optimizer_action(action))
    assert [watts for _, watts, _ in battery.force_charge_calls] == [pytest.approx(command)]
    if case == "manual":
        coordinator._force_state_getter = lambda: {"active": True, "source": "manual", "type": "charge"}
    elif case == "replanned":
        coordinator._current_schedule.actions[0] = SimpleNamespace(
            **{**vars(action), "timestamp": now - timedelta(seconds=20)},
        )
    elif case == "expired":
        coordinator._optimizer_force_state["expires_at"] = now - timedelta(seconds=1)
    hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = coordinator
    live = {
        "site_measured_at": now, "solar_power": 0., "battery_power": -2400.,
        "grid_power": 14000., "load_power": 11600., "ev_power": 7360.,
        "battery_soc": 96. if case == "near_full" else 50.,
    }
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=live))
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=14.2))
    device = _RecordingEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)

    asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical))

    actual = _charger_writes(hass, device, backend), runtime["current_amps"]
    expected = ([("set_value", 9)], 9) if case == "limited" else ([], 32)
    assert actual == expected, f"charge command {command:.0f} W; actual charger writes and A: {actual}"
    assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease

    if case == "limited":
        # Replay the next optimizer refresh with house load unchanged and the
        # site meter settled after the observed EV command. No live devices.
        ev_w = runtime["current_amps"] * params["voltage"]
        next_load_kw = (11600. - 7360. + ev_w) / 1000.
        coordinator.energy_coordinator.data.update(load_power=next_load_kw, grid_power=next_load_kw + 2.4,
                                                   battery_power=-2.4)
        instant += timedelta(seconds=20)
        with _isolated_optimizer_module(), monkeypatch.context() as battery_fixture:
            battery_fixture.setattr(optimizer_module.dt_util, "utcnow", lambda: instant)
            battery_fixture.setattr(optimizer_module.dt_util, "now", lambda: instant)
            asyncio.run(coordinator._execute_optimizer_action(action))
        assert [watts for _, watts, _ in battery.force_charge_calls] == [2400., pytest.approx(7890.)]
        deadline = instant + timedelta(seconds=60)
        assert coordinator._optimizer_force_state["charge_recovery_until"] == deadline

        # The car's reduction has settled but the battery is still reporting
        # its old draw. The next EV update must not take the released room back.
        hass.states.get("number.shared_ev_amps").state = "9"
        live.update(site_measured_at=instant, grid_power=(next_load_kw + 2.4) * 1000,
                    load_power=next_load_kw * 1000, ev_power=ev_w)
        for delay in (0, 35, 30):
            instant += timedelta(seconds=delay)
            if delay == 35:
                # An acknowledgment of the same battery target cannot extend
                # the original hold, even if it renews the force expiry.
                with monkeypatch.context() as clock:
                    clock.setattr(optimizer_module.dt_util, "utcnow", lambda: instant)
                    coordinator._set_optimizer_force_state("charge", 10, 7890., charge_action=action)
                assert coordinator._optimizer_force_state["charge_recovery_until"] == deadline
            live["site_measured_at"] = instant
            asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical))
            actual = _charger_writes(hass, device, backend)
            assert actual == [("set_value", 9)], f"premature EV writes: {actual}"

        # Stable low intake with spare grid headroom after the ramp window is
        # genuine taper for allocator purposes. It can earn room again.
        instant += timedelta(seconds=30)
        live["site_measured_at"] = instant
        asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, physical))
        actual = _charger_writes(hass, device, backend)
        assert actual == [("set_value", 9), ("set_value", 32)], actual
