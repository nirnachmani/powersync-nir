"""Car settings share the Android profile without borrowing control authority."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_shared_logical_vehicle_api import _Hass, _State, _power_sync_module, _shared_entry


A, B = "shared_ev_profile_a", "shared_ev_profile_b"
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_dashboard_car_edit_updates_only_saved_profile_and_never_takes_lease(monkeypatch, backend):
    ps = _power_sync_module()
    entry = _shared_entry(backend=backend)
    actions = importlib.import_module(f"{ps.__name__}.automations.actions")
    ownership = importlib.import_module(f"{ps.__name__}.automations.ev_ownership")
    planner = importlib.import_module(f"{ps.__name__}.automations.ev_charging_planner")
    physical = "generic_ev" if backend == "generic" else "sigenergy_charger"
    # The only physical owner is external. Saving profile B while no car is
    # selected must not claim that charger or write device-level options.
    records = [
        {"vehicle_id": A, "display_name": "Tank", "min_amps": 6, "max_amps": 12, "battery_capacity_kwh": 37},
        {"vehicle_id": B, "display_name": "Other", "min_amps": 6, "max_amps": 16,
         "max_charge_amps": 16, "battery_capacity_kwh": 75, "solar_charging_enabled": True},
        {"vehicle_id": physical, "charger_type": backend},
        {"vehicle_id": "ble_test", "charger_type": "tesla"},
        {"vehicle_id": "byd_telemetry", "provider_only": True},
    ]
    save = AsyncMock()
    store = SimpleNamespace(_data={"vehicle_charging_configs": records}, async_save=save)
    hass = _Hass([], entry_data={"automation_store": store, "store": SimpleNamespace()}, config_entries=[entry])
    service_call = AsyncMock()
    monkeypatch.setattr(hass, "services", SimpleNamespace(async_call=service_call), raising=False)
    ownerships = ownership.get_ev_ownerships(hass, entry)
    lease = ownerships[physical] = {"owner": "external", "active_profile_id": B}
    settings = {vid: planner.AutoScheduleSettings(vehicle_id=vid) for vid in (A, B)}
    settings[B].departure_times = {0: "07:00"}
    regenerate = AsyncMock()
    executor = SimpleNamespace(_settings=settings, get_state=lambda _: SimpleNamespace(), _regenerate_plan=regenerate)
    monkeypatch.setattr(planner, "get_auto_schedule_executor", lambda: executor)
    monkeypatch.setattr(ps.web, "json_response", lambda body, **kwargs: (kwargs.get("status", 200), body))
    view = ps.VehicleChargingConfigView(hass)
    expected = dict(min_amps=6, max_amps=16, min_charge_amps=None, max_charge_amps=16, solar_charging_enabled=True)
    payload = dict(vehicle_id=B, max_amps=10, max_charge_amps=10, solar_charging_enabled=False,
                   expected_car_settings=expected)

    async def request(data):
        async def body():
            return deepcopy(data)
        return await view.post(SimpleNamespace(json=body))

    async def scenario():
        status, page = await view.get(SimpleNamespace(query={"car_settings": "1"}))
        assert status == 200 and page["car_settings_precondition_supported"] is True
        assert {row["vehicle_id"] for row in page["configs"] if row["car_settings_editable"]} == {A, B}
        assert physical not in {row["vehicle_id"] for row in page["configs"]}
        original = deepcopy(records)
        status, response = await request(payload)
        assert status == 200 and response["config"]["vehicle_id"] == B
        assert response["config"]["max_amps"] == response["config"]["max_charge_amps"] == 10
        status, mobile = await view.get(None)
        assert status == 200 and set(mobile) == {"success", "configs"}
        by_id = {row["vehicle_id"]: row for row in mobile["configs"]}
        assert by_id[B]["max_amps"] == 10 and by_id[B]["solar_charging_enabled"] is False
        assert by_id[B]["battery_capacity_kwh"] == 75 and by_id[A]["max_amps"] == 12
        assert actions._solar_surplus_vehicle_opted_out(hass, entry, B)
        assert not actions._solar_surplus_vehicle_opted_out(hass, entry, A)
        assert not any("car_settings_editable" in row for row in mobile["configs"])
        updated = store._data["vehicle_charging_configs"]
        assert updated[0] == original[0] and updated[2:] == original[2:]
        assert "expected_car_settings" not in updated[1]
        assert settings[B].departure_times == {0: "07:00"} and settings[B].max_charge_amps == 10
        assert regenerate.await_count == 1 and regenerate.await_args is not None
        assert regenerate.await_args.args[0] == B
        assert ownership.get_ev_ownerships(hass, entry)[physical] is lease
        service_call.assert_not_awaited()
        assert (await request(payload))[0] == 409  # stale app/dashboard edit
        assert (await request(dict(vehicle_id=B, charger_type="tesla", expected_car_settings={})))[0] == 400
        for parked in (physical, "missing", "ble_test", "byd_telemetry"):
            assert (await request(dict(vehicle_id=parked, priority=2, expected_car_settings={"priority": None})))[0] == 409
        save.assert_awaited_once()
        save.side_effect = OSError("disk unavailable")
        assert (await request(dict(vehicle_id=B, priority=2, expected_car_settings={"priority": None})))[0] == 500
        assert store._data["vehicle_charging_configs"] is updated and "priority" not in updated[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("edit", [None, "dashboard", "android"], ids=["unchanged", "dashboard-edit", "android-edit"])
def test_dashboard_car_limit_reaches_transport_only_after_selected_profile_handoff(monkeypatch, backend, edit):
    from test_ev_grid_charge_commitment import _RecordingEvac, _charger_writes
    from test_shared_pause_evac_behavior import setup

    ps = _power_sync_module()
    actions = importlib.import_module("power_sync.automations.actions")
    ownership = importlib.import_module("power_sync.automations.ev_ownership")
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    monkeypatch.setattr(actions, "_smart_schedule_effective_authorizations", {})
    hass, entry, store, physical, outgoing, runtime, lease = setup(backend)
    monkeypatch.setattr(hass, "config_entries", SimpleNamespace(async_entries=lambda _: [entry]), raising=False)
    monkeypatch.setattr(hass, "device_registry", SimpleNamespace(devices={}), raising=False)
    monkeypatch.setattr(hass, "entity_registry", SimpleNamespace(entities={}), raising=False)
    monkeypatch.setattr(ps.web, "json_response", lambda body, **kwargs: (kwargs.get("status", 200), body))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(planner.dt_util, "now", lambda: now, raising=False)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now, raising=False)
    selector = hass.states.get("sensor.connected_vehicle")
    selector.last_changed = now - timedelta(minutes=1)
    entry.options = {**entry.options, "shared_loadpoint_profile_a_soc_entity": "sensor.a_soc",
                     "shared_loadpoint_profile_b_soc_entity": "sensor.b_soc"}
    observed = {"sensor.a_soc": SimpleNamespace(state="40"), "sensor.b_soc": SimpleNamespace(state="55")}
    get_state = hass.states.get
    hass.states.get = lambda key: observed.get(key) or get_state(key)
    entry_data = hass.data["power_sync"][entry.entry_id]
    entry_data["amber_prices"] = {"import_cents": -5.}
    store._data["vehicle_charging_configs"] = [
        dict(vehicle_id=A, charger_type=backend, min_amps=6, max_amps=12, voltage=230, phases=1),
        dict(vehicle_id=B, charger_type=backend, min_charge_amps=6, max_charge_amps=16,
             voltage=230, phases=1, solar_charging_enabled=False),
    ]
    executor = planner.AutoScheduleExecutor(hass, entry, planner.ChargingPlanner(hass, entry))
    monkeypatch.setattr(planner, "get_auto_schedule_executor", lambda: executor)
    for profile in (A, B):
        settings = executor.get_settings(profile)
        settings.enabled, settings.target_soc = True, 80
        settings.priority = planner.ChargingPriority.COST_OPTIMIZED
        executor._sync_charger_params_from_vehicle_configs(profile, settings)
    a_settings, b_settings = executor.get_settings(A), executor.get_settings(B)
    state_b = executor.get_state(B)
    ends = (now + timedelta(hours=1)).isoformat()
    outstanding = planner.ChargingPlan(B, 55, 80, ends, 2., windows=[
        planner.PlannedChargingWindow(now.isoformat(), ends, "grid_free", 3.68, 2., -5., "pending request"),
    ])
    state_b.current_plan = outstanding

    async def refresh_forecast_only(vehicle, settings, state, **_):
        assert vehicle == B and settings is b_settings and state is state_b
        # Keep a valid pending request present even when B is not executable.
        state.current_plan = outstanding
    monkeypatch.setattr(executor, "_regenerate_plan", refresh_forecast_only)
    outgoing.update(owner_mode="scheduled", dynamic_mode="battery_target", min_charge_amps=6,
                    max_charge_amps=a_settings.max_charge_amps, voltage=230, phases=1,
                    sigenergy_charger_type="evac", charger_power_entity="sensor.shared_ev_power")
    runtime.update(charging_started=True, current_amps=14, target_amps=14)
    assert lease is not None
    lease.update(owner_mode="scheduled", last_commanded_amps=14)
    hass.states.get("number.shared_ev_amps").state = "14"
    device = _RecordingEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)
    live = dict(site_measured_at=now, battery_soc=60., grid_power=4000., battery_power=0., solar_power=0.,
                load_power=4000., ev_power=3220.)
    monkeypatch.setattr(actions, "_get_tesla_live_status", AsyncMock(return_value=live))
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=12.5))
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value=live))
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    monotonic = time.monotonic()
    planner_clock = SimpleNamespace(monotonic=lambda: monotonic)
    monkeypatch.setattr(planner, "time", planner_clock)

    def writes():
        return _charger_writes(hass, device, backend)

    async def start_b():
        return await executor._start_charging(B, b_settings, state_b, "grid_free", force_max_rate=True)

    async def run():
        nonlocal monotonic
        target = 10 if edit else 16
        if edit:
            view = ps.VehicleChargingConfigView(hass)

            async def payload():
                request = {"vehicle_id": B, "max_amps": target}
                if edit == "dashboard":
                    return {**request, "max_charge_amps": target, "expected_car_settings": {
                        "min_amps": None, "max_amps": None, "min_charge_amps": 6, "max_charge_amps": 16,
                    }}
                return request

            status, response = await view.post(SimpleNamespace(json=payload))
            assert status == 200
            assert set(response) == {"success", "config"}
            assert response["config"]["max_amps"] == target
            status, readback = await view.get(None)
            assert status == 200 and set(readback) == {"success", "configs"}
            saved = next(config for config in readback["configs"] if config["vehicle_id"] == B)
            assert saved["max_amps"] == target and saved["min_charge_amps"] == 6
            assert saved["solar_charging_enabled"] is False
        assert not writes()
        assert a_settings.max_charge_amps == 12
        assert state_b.current_plan is outstanding and executor.get_execution_plan(B, state_b) is None
        assert not await start_b()
        await executor._evaluate_vehicle(B, b_settings, live, -5.)
        assert state_b.current_plan is None and state_b.last_decision == "unselected_shared_profile"
        assert not writes()
        await actions._dynamic_ev_update(hass, entry, entry.entry_id, physical)
        assert (writes(), runtime["current_amps"]) == ([("set_value", 12)], 12)
        assert ownership.get_ev_ownership(hass, entry, physical)[1] is lease

        # The outgoing A stops first. Selecting B cannot bypass pending Stop
        # settlement, even with a ready Smart Schedule request for B.
        await actions._action_stop_ev_charging_dynamic(hass, entry, outgoing)
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert writes() == [("set_value", 12), ("turn_off", None)]
        selector.state, selector.last_changed = "tesla", now
        hass.states.get("switch.shared_ev").state = "off"
        assert not await start_b()
        assert writes() == [("set_value", 12), ("turn_off", None)]
        observed["sensor.shared_ev_power"] = SimpleNamespace(
            state="0", attributes={"unit_of_measurement": "W"}, last_reported=datetime.now(timezone.utc),
        )
        device._read_input_registers.return_value = [2] + [0] * 11
        live.update(grid_power=800., load_power=800., ev_power=0.)
        await actions.async_reconcile_pending_shared_stops(hass, entry)
        assert not actions.is_shared_stop_fenced(hass, entry, physical)
        assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})

        monotonic += 31  # Let the refused Start's normal retry backoff elapse.
        actions._begin_automated_shared_loadpoint_cycle(hass, entry)
        state_b.current_plan = deepcopy(outstanding)
        assert executor.get_execution_plan(B, state_b) is state_b.current_plan
        actions.record_smart_schedule_effective_authorization(entry, B, allowed=True, source="grid_free", hass=hass)
        assert await start_b()
        successor = actions._dynamic_ev_state[entry.entry_id][physical]
        assert writes() == [("set_value", 12), ("turn_off", None), ("set_value", target), ("turn_on", None)]
        assert successor["active_profile_id"] == B and successor["current_amps"] == target
        assert b_settings.max_charge_amps == target
        params = planner._get_vehicle_charger_params(hass, "power_sync", entry, B)
        assert (params["min_charge_amps"], params["max_charge_amps"]) == (6, target)
        if edit:
            assert saved.get("max_charge_amps") == (target if edit == "dashboard" else None)
        assert ownership.get_ev_ownership(hass, entry, physical)[1]["active_profile_id"] == B

    asyncio.run(run())


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("headroom_w,expected_amps", [
    (1250, None), (1500, 6), (5000, 20),
], ids=["six-amps-does-not-fit", "six-amps-fits", "legacy-max-binds"])
def test_android_minimum_edit_on_old_standalone_profile_keeps_legacy_maximum(
    monkeypatch, backend, headroom_w, expected_amps,
):
    from test_ev_grid_charge_commitment import _RecordingEvac, _charger_writes

    ps = _power_sync_module()
    actions = importlib.import_module("power_sync.automations.actions")
    planner = importlib.import_module("power_sync.automations.ev_charging_planner")
    entry = _shared_entry(backend=backend)
    entry.options = {
        "generic_charger_enabled": backend == "generic", "generic_charger_switch_entity": "switch.ev",
        "generic_charger_amps_entity": "number.ev_amps", "sigenergy_charger_enabled": backend == "sigenergy",
        "sigenergy_charger_type": "evac", "sigenergy_charger_host": "charger.invalid",
    }
    vehicle_id = "generic_ev" if backend == "generic" else "sigenergy_charger"
    store = SimpleNamespace(_data={"vehicle_charging_configs": [dict(
        vehicle_id=vehicle_id, charger_type=backend, min_charge_amps=8, max_charge_amps=20,
        voltage=230, phases=1, solar_charging_enabled=False,
    )]}, async_save=AsyncMock())
    hass = _Hass([
        _State("switch.ev", "off"), _State("number.ev_amps", "32", {"min": 6, "max": 32}),
    ], entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(hass, "services", SimpleNamespace(async_call=AsyncMock()), raising=False)
    monkeypatch.setattr(actions, "_dynamic_ev_state", {})
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(planner.dt_util, "now", lambda: now, raising=False)
    monkeypatch.setattr(actions.dt_util, "now", lambda: now, raising=False)
    import_cap_kw = 12.5
    grid_w = import_cap_kw * 1000 - headroom_w
    live = dict(site_measured_at=now, battery_soc=60., grid_power=grid_w,
                battery_power=0., solar_power=0., load_power=grid_w, ev_power=0.)
    monkeypatch.setattr(actions, "_get_initial_smart_schedule_live_status", AsyncMock(return_value=live))
    monkeypatch.setattr(actions, "_resolve_max_grid_import_kw", AsyncMock(return_value=import_cap_kw))
    monkeypatch.setattr(actions, "_is_vehicle_charge_complete", AsyncMock(return_value=False))
    monkeypatch.setattr(actions, "_wait_for_generic_physical_start", AsyncMock(return_value=(True, "meter")))
    device = _RecordingEvac()
    monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _: device)
    monkeypatch.setattr(ps.web, "json_response", lambda body, **kwargs: (kwargs.get("status", 200), body))
    executor = planner.AutoScheduleExecutor(hass, entry, planner.ChargingPlanner(hass, entry))
    monkeypatch.setattr(planner, "get_auto_schedule_executor", lambda: executor)

    async def payload():
        return {"vehicle_id": vehicle_id, "min_amps": 6}

    async def scenario():
        status, response = await ps.VehicleChargingConfigView(hass).post(SimpleNamespace(json=payload))
        assert status == 200 and response["success"]
        assert response["config"]["min_amps"] == 6 and response["config"]["max_charge_amps"] == 20
        assert not _charger_writes(hass, device, backend)

        # Start with settings loaded as on a new Smart Schedule evaluation.
        # Neither the stored alias field nor a planned rate is hardware proof.
        settings = executor.get_settings(vehicle_id)
        executor._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
        state = executor.get_state(vehicle_id)
        started = await executor._start_charging(vehicle_id, settings, state, "grid_free", force_max_rate=True)
        writes = _charger_writes(hass, device, backend)
        runtime = actions._dynamic_ev_state.get(entry.entry_id, {}).get(vehicle_id)
        if expected_amps is None:
            assert (started, writes, runtime) == (False, [], None)
        else:
            assert (started, writes) == (True, [("set_value", expected_amps), ("turn_on", None)])
            assert runtime is not None and runtime["current_amps"] == expected_amps
        assert "min_charge_amps" not in response["config"]
        params = planner._get_vehicle_charger_params(hass, "power_sync", entry, vehicle_id)
        assert (params["min_charge_amps"], params["max_charge_amps"]) == (6, 20)

    asyncio.run(scenario())


@pytest.mark.parametrize("backend,enabled", [("generic", True), ("sigenergy", True), ("evdc", False), ("disabled", False)])
def test_car_panel_only_lists_standalone_supported_enabled_profiles(monkeypatch, backend, enabled):
    ps = _power_sync_module()
    entry = _shared_entry(backend="sigenergy")
    entry.options = {"generic_charger_enabled": backend == "generic",
                     "sigenergy_charger_enabled": backend not in {"generic", "disabled"},
                     "sigenergy_charger_type": "evdc" if backend == "evdc" else "evac"}
    vehicle_id = "generic_ev" if backend == "generic" else "sigenergy_charger"
    store = SimpleNamespace(_data={"vehicle_charging_configs": [{"vehicle_id": vehicle_id}]}, async_save=AsyncMock())
    hass = _Hass([], entry_data={"automation_store": store}, config_entries=[entry])
    monkeypatch.setattr(ps.web, "json_response", lambda body, **kwargs: (kwargs.get("status", 200), body))
    view = ps.VehicleChargingConfigView(hass)

    async def scenario():
        status, response = await view.get(SimpleNamespace(query={"car_settings": "1"}))
        assert status == 200 and response["configs"][0]["car_settings_editable"] is enabled
        async def body():
            return dict(vehicle_id=vehicle_id, priority=2, phases=3, voltage=230,
                        expected_car_settings={"priority": None, "phases": None, "voltage": None})

        status, response = await view.post(SimpleNamespace(json=body))
        if enabled:
            assert status == 200
            assert {k: response["config"][k] for k in ("priority", "phases", "voltage")} == {
                "priority": 2, "phases": 3, "voltage": 230,
            }
        else:
            assert status == 409
            store.async_save.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["saved", "conflict", "invalid-range", "lost", "no-readback"])
def test_car_panel_renders_saved_configs_and_verifies_exact_write(case):
    script = r"""
const fs = require('fs'), vm = require('vm');
const registry = {};
const context = {HTMLElement: class { attachShadow() { this.shadowRoot = {}; } },
  customElements: {get: name => registry[name], define: (name, cls) => registry[name] = cls},
  window: {}, ResizeObserver: class {}, requestAnimationFrame() {}, CSS: {escape: id => id}};
vm.runInNewContext(fs.readFileSync('custom_components/power_sync/frontend/power-sync-strategy.js', 'utf8'), context);
const panel = new registry['power-sync-ev-panel']();
const test = process.argv[1], a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
const rows = [{vehicle_id: a, display_name: 'Tank <EV>', car_settings_editable: true, min_amps: 6},
  {vehicle_id: b, display_name: 'Other', car_settings_editable: true, min_amps: 6, max_amps: 16, max_charge_amps: 16},
  {vehicle_id: 'byd_hidden'}, {vehicle_id: 'ble_hidden'}];
panel._data = {vehicleConfigs: structuredClone(rows), autoSettings: {[a]: {max_charge_amps: 12}}, status: {selected_vehicle_id: a}};
const input = {dataset: {carInput: b, carField: 'max_amps'}, type: 'number', value: '16',
  addEventListener(event, fn) {this[event] = fn;}, closest() {return null;}};
const button = {dataset: {carSave: b}, addEventListener(event, fn) {this[event] = fn;}};
panel.shadowRoot.querySelector = () => null;
panel.shadowRoot.querySelectorAll = selector => selector === '[data-car-save]' ? [button] :
  selector.includes('[data-car-input]') ? [input] : [];
panel._bindSettingDrafts();
panel._attachEvents();
const html = panel._carSettingsHtml(), calls = [];
input.value = test === 'invalid-range' ? '5' : '10'; input.input();
if (test === 'conflict') rows[1].max_amps = 15;
if (test === 'lost') rows.splice(1, 1);
panel._loadData = async () => {};
panel._hass = {callApi: async (method, path, payload) => {
  calls.push({method, path, payload});
  if (method === 'GET') return {success: true, configs: structuredClone(rows), car_settings_precondition_supported: true};
  const {expected_car_settings, ...changes} = payload;
  if (test !== 'no-readback') Object.assign(rows[1], changes);
  return {success: true, config: {...rows[1], ...changes}};
}};
(async () => {const ok = await button.click(); console.log(JSON.stringify({ok, html, calls, rows,
    notice: panel._notice.message, draft: panel._settingDrafts.size}));})()
  .catch(error => {console.error(error); process.exit(1);});
"""
    result = subprocess.run(["node", "-e", script, case], capture_output=True, text=True, cwd=ROOT, timeout=15)
    assert result.returncode == 0, result.stderr
    result = json.loads(result.stdout)
    assert "Tank &lt;EV&gt;" in result["html"] and "Other" in result["html"]
    assert 'value="12"' in result["html"]  # use the existing Smart Schedule rate before defaulting
    assert "ble_hidden" not in result["html"] and "byd_hidden" not in result["html"]
    writes = [call["payload"] for call in result["calls"] if call["method"] == "POST"]
    assert result["ok"] is (case == "saved")
    assert result["draft"] == (0 if case == "saved" else 1)
    if case in ("saved", "no-readback"):
        assert writes == [dict(vehicle_id=B, max_amps=10, max_charge_amps=10, expected_car_settings={
            "min_amps": 6, "max_amps": 16, "min_charge_amps": None, "max_charge_amps": 16,
        })]
        assert [call["method"] for call in result["calls"]] == ["GET", "POST", "GET"]
        assert "max_amps" not in result["rows"][0]
        assert result["rows"][1]["max_amps"] == (10 if case == "saved" else 16)
    else:
        assert not writes
