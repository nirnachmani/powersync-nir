"""Dashboard commands use the selected EV, never the shared charger's old EV ID."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def _exercise(data):
    script = r"""
const fs = require('fs');
const vm = require('vm');
const registry = {};
const context = {
  HTMLElement: class { attachShadow() { this.shadowRoot = {}; } },
  customElements: { get(name) { return registry[name]; }, define(name, klass) { registry[name] = klass; } },
  window: {}, ResizeObserver: class {}, requestAnimationFrame() {},
};
vm.runInNewContext(fs.readFileSync('custom_components/power_sync/frontend/power-sync-strategy.js', 'utf8'), context);
const panel = new registry['power-sync-ev-panel']();
panel._data = JSON.parse(fs.readFileSync(0, 'utf8'));
const calls = [];
panel._runCommand = async (key, path, payload) => { calls.push({key, path, payload}); };
(async () => {
  panel._syncSelectedLoadpoint();
  const options = panel._loadpoints().map(lp => ({id: lp.vehicle_id, name: panel._loadpointLabel(lp)}));
  const canStart = panel._canStart(panel._selectedLoadpoint());
  await panel._startPolicy();
  await panel._stopLoadpoint();
  await panel._boostLoadpoint();
  const valueSettings = panel._data.vehicleConfigs ? panel._evValueSettings() : undefined;
  console.log(JSON.stringify({options, calls, valueSettings, canStart}));
})().catch(error => { console.error(error); process.exit(1); });
"""
    result = subprocess.run(
        ["node", "-e", script], input=json.dumps(data), text=True,
        capture_output=True, cwd=ROOT, check=True,
    )
    return json.loads(result.stdout)


def test_selected_tank_dashboard_commands_address_logical_ev():
    result = _exercise({"status": {
        "shared_loadpoint_active": True, "selected_vehicle_id": "shared_ev_profile_a",
        "loadpoints": [{"loadpoint_id": "generic_ev", "vehicle_id": "shared_ev_profile_a",
                        "vehicle_name": "GWM Tank 500", "connected": True}],
    }})
    assert result["options"] == [{"id": "shared_ev_profile_a", "name": "GWM Tank 500"}]
    assert [call["path"] for call in result["calls"][:2]] == [
        "power_sync/ev/vehicles/shared_ev_profile_a/command",
        "power_sync/ev/vehicles/shared_ev_profile_a/command",
    ]
    assert result["calls"][2]["payload"]["vehicle_id"] == "shared_ev_profile_a"


def test_unknown_selector_has_no_dashboard_vehicle_commands():
    result = _exercise({"status": {
        "shared_loadpoint_active": True, "selected_vehicle_id": None,
        "loadpoints": [{"loadpoint_id": "generic_ev", "vehicle_id": None,
                        "vehicle_name": None, "shared_loadpoint": True,
                        "connected": True, "current_power_kw": 3.2}],
    }})
    assert result == {"options": [], "calls": [], "canStart": False}


def test_statusless_generic_start_uses_selected_profile_without_claiming_connection():
    row = {"loadpoint_id": "generic_ev", "vehicle_id": "shared_ev_profile_a",
           "vehicle_name": "Car A", "shared_loadpoint": True, "connected": False}
    payload = {"status": {"shared_loadpoint_active": True, "selected_vehicle_id": "shared_ev_profile_a",
                          "loadpoints": [row]}}
    assert _exercise(payload)["canStart"] is False
    row["plug_state_known"] = False
    result = _exercise(payload)
    assert result["canStart"] is True
    assert result["calls"][0]["path"] == "power_sync/ev/vehicles/shared_ev_profile_a/command"
    row["loadpoint_id"] = "sigenergy_charger"
    assert _exercise(payload)["canStart"] is False


def test_unbound_dashboard_keeps_existing_physical_command_id():
    result = _exercise({"status": {
        "loadpoints": [{"loadpoint_id": "generic_ev", "vehicle_id": "generic_ev",
                        "vehicle_name": "EV", "connected": True}],
    }})
    assert result["options"] == [{"id": "generic_ev", "name": "EV"}]
    assert result["calls"][0]["path"] == "power_sync/ev/vehicles/generic_ev/command"


def test_opportunistic_value_preview_and_profile_exist_without_smart_schedule():
    result = _exercise({"vehicleConfigs": [
        {"vehicle_id": "shared_ev_profile_a", "display_name": "Car A", "opportunistic_value": {
            "shape": "logarithmic", "cutoff_soc_percent": 50, "below_cutoff_cents": 100,
            "decline_start_cents": 35, "full_soc_cents": 20,
        }},
        {"vehicle_id": "shared_ev_profile_b", "display_name": "Car B"},
    ]})
    html = result["valueSettings"]
    assert 'data-ev-value-profile="shared_ev_profile_a"' in html
    assert 'data-ev-value-profile="shared_ev_profile_b"' in html
    assert '100 c/kWh below 50%, 35 c/kWh at 50%, 20 c/kWh at 100%' in html
    assert 'points="4,4 104,4 104,36.5 ' in html
    assert '35 c/kWh at any battery level' in html
