"""Car settings share the Android profile without borrowing control authority."""
import asyncio
from copy import deepcopy
import importlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_shared_logical_vehicle_api import _Hass, _power_sync_module, _shared_entry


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
