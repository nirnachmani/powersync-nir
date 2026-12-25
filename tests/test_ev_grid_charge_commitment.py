"""A car must respect the active battery charge target, not its nameplate."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_shared_loadpoint_action_guard import _Entry, _Hass, actions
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
        async def wake(*_):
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
