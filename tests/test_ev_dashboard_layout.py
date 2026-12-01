"""Real-browser sizing regression for the EV settings card in a dashboard column."""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "custom_components/power_sync/frontend/power-sync-strategy.js"


def _chromium() -> str | None:
    override = os.getenv("CHROMIUM_BIN")
    if override:
        return override
    candidates = sorted((Path.home() / ".cache/ms-playwright").glob(
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
    ))
    return next((cmd for name in ("chromium", "google-chrome") if (cmd := shutil.which(name))),
                str(candidates[-1]) if candidates else None)


@pytest.mark.parametrize("viewport,widths", [(1100, (300, 440, 720)), (390, (280, 340))])
def test_ev_setting_sections_and_controls_fit_dashboard_column(tmp_path, viewport, widths):
    chromium = _chromium()
    if not chromium:
        pytest.skip("set CHROMIUM_BIN to run the dashboard sizing regression")
        return
    page = tmp_path / "ev-settings.html"
    harness = r"""
customElements.define('ha-card', class extends HTMLElement {
  constructor() { super(); this.style.display = 'block'; }
});
const report = [];
for (const width of WIDTHS) {
  const column = document.createElement('div');
  column.style.width = `${width}px`;
  document.body.append(column);
  const panel = document.createElement('power-sync-ev-panel');
  panel.style.display = 'block';
  panel._hass = {config: {time_zone: 'Australia/Adelaide'}, callApi() { throw Error('unexpected API call'); }};
  panel._maybeLoadData = () => {};
  panel._data = {
    status: {shared_loadpoint_active: true},
    vehicleConfigs: [
      {vehicle_id: 'shared_ev_profile_a', display_name: 'GWM Tank 500', opportunistic_value: {shape: 'logarithmic'}},
      {vehicle_id: 'shared_ev_profile_b', display_name: 'Future EV'},
    ],
    scheduledSettings: {enabled: false, start_time: '12:00', end_time: '06:00', max_price_cents: 30},
    autoSettings: {
      shared_ev_profile_a: {display_name: 'GWM Tank 500', enabled: true, target_soc: 52,
        departure_times: {0: '08:15'}, priority: 'cost_optimized', limit_grid_import: true,
        consume_battery_level: 30, stop_at_battery_floor: true},
      shared_ev_profile_b: {display_name: 'Future EV', enabled: false, priority: 'cost_optimized'},
    },
    autoStatus: {trip_suggestions: {entry_id: 'demo', vehicles: {
      shared_ev_profile_a: {auto_apply: true}, shared_ev_profile_b: {},
    }}},
  };
  column.append(panel);
  panel._render();
  const root = panel.shadowRoot;
  const grid = root.querySelector('#ev-mode-grid');
  const value = root.querySelector('[data-ev-value-profile]').closest('section');
  const smart = root.querySelector('.smart-card');
  const row = smart.querySelector('[data-smart-toggle]').closest('.smart-row');
  const name = row.querySelector('.smart-name');
  row.querySelector('details').open = true;
  function fits(parent, child) {
    const p = parent.getBoundingClientRect(), c = child.getBoundingClientRect();
    return c.x >= p.x - 1 && c.right <= p.right + 1;
  }
  const visible = node => node.getBoundingClientRect().width > 0;
  const outside = [...grid.querySelectorAll('input, select, button, .smart-details, svg')]
    .filter(node => visible(node) && !fits(node.closest('[data-ev-value-profile], .smart-row, .mode-card') || grid, node))
    .map(node => node.outerHTML.slice(0, 160));
  report.push({width, valueWidth: value.getBoundingClientRect().width,
    gridWidth: grid.getBoundingClientRect().width,
    nameLines: Math.round(name.getBoundingClientRect().height / parseFloat(getComputedStyle(name).lineHeight)),
    smartRows: smart.querySelectorAll('[data-smart-toggle]').length,
    valueRows: value.querySelectorAll('[data-ev-value-profile]').length,
    smartHeaderFits: fits(row, name) && fits(row, row.querySelector('[data-smart-toggle]')),
    outside});
  column.remove();
}
const result = document.createElement('pre');
result.id = 'layout-result';
result.textContent = JSON.stringify(report);
document.body.append(result);
""".replace("WIDTHS", json.dumps(widths))
    page.write_text(f'<!doctype html><meta charset="utf-8"><style>body{{font:14px Arial}}</style>'
                    f'<script src="{SOURCE.as_uri()}"></script><body><script>{harness}</script>')
    result = subprocess.run([
        chromium, "--headless", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
        f"--window-size={viewport},900", "--dump-dom", page.as_uri(),
    ], text=True, capture_output=True, timeout=20, check=True)
    match = re.search(r'<pre id="layout-result">(.*?)</pre>', result.stdout, re.S)
    assert match, result.stderr
    measurements = json.loads(html.unescape(match[1]))
    assert len(measurements) == len(widths)
    for row in measurements:
        assert abs(row["valueWidth"] - row["gridWidth"]) <= 1, measurements
        assert row["nameLines"] <= 2 and row["smartHeaderFits"], measurements
        assert row["valueRows"] == row["smartRows"] == 2, measurements
        assert not row["outside"], measurements
