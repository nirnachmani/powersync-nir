"""Regression tests for the approved dashboard board (power-sync-dashboard.js).

The strategy hands every card to <power-sync-board>; these tests run the real
frontend sources under node with minimal browser stubs.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
import subprocess
import pytest

from test_current_export_reserve_decision import clock, opt_module


FRONTEND = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "frontend"
)
STRATEGY_PATH = FRONTEND / "power-sync-strategy.js"
BOARD_PATH = FRONTEND / "power-sync-dashboard.js"

# Browser globals both files touch at load time.
BROWSER_STUBS = r"""
  const registry = new Map();
  class StubElement {
    constructor() { this.style = { setProperty() {} }; this.dataset = {}; this.classList = { add() {}, remove() {}, toggle() {} }; }
    attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
    addEventListener() {} removeEventListener() {} setAttribute() {} getAttribute() { return null; } appendChild() {} dispatchEvent() {}
    querySelector() { return null; } querySelectorAll() { return []; }
  }
  const context = {
    console, Date, Math, JSON, Promise, Number, String, Array, Object, Set, Map, URL, Intl, setTimeout, clearTimeout, queueMicrotask,
    HTMLElement: StubElement, CustomEvent: class { constructor(type, init = {}) { this.type = type; Object.assign(this, init); } },
    customElements: {
      define: (name, cls) => registry.set(name, cls),
      get: name => (context.__boardMissing && name === 'power-sync-board' ? undefined : registry.get(name)),
    },
    window: {}, document: { getElementById: () => null, createElement: () => new StubElement(), head: { appendChild() {} } },
    requestAnimationFrame: fn => fn(), getComputedStyle: () => ({ getPropertyValue: () => '' }),
    localStorage: (() => { const s = {}; return { getItem: k => (k in s ? s[k] : null), setItem: (k, v) => { s[k] = String(v); }, removeItem: k => { delete s[k]; } }; })(),
  };
  context.window.localStorage = context.localStorage;
  context.globalThis = context;
"""


def _run(script: str) -> dict:
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _strategy_script(board_missing: bool, has_daily_ev: bool = False, has_ev_power: bool = False) -> str:
    return (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + f"context.__boardMissing = {'true' if board_missing else 'false'};"
        + f"const hasDailyEv = {str(has_daily_ev).lower()};"
        + f"const hasEvPower = {str(has_ev_power).lower()};"
        + r"""
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
  // The board module registers <power-sync-board>; stand in for it here.
  context.customElements.define('power-sync-board', class {});
  const s = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: '2026-10-30T03:00:00Z' });
  const states = {
    'sensor.power_sync_battery_level': s(69, { unit_of_measurement: '%' }),
    'sensor.power_sync_battery_power': s(-10.9, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_solar_power': s(0, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_grid_power': s(14.7, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_home_load': s(3.8, { unit_of_measurement: 'kW' }),
    'sensor.power_sync_current_import_price': s(0, { unit_of_measurement: 'AUD/kWh' }),
    'sensor.power_sync_current_export_price': s(0, { unit_of_measurement: 'AUD/kWh' }),
    'sensor.power_sync_optimization_status': s('active'),
    'sensor.power_sync_battery_mode': s('normal'),
    'sensor.power_sync_tariff_schedule': s('PEAK (51.00c)', { plan_name: 'Residential', utility: 'Amber', schedule: [] }),
    'sensor.power_sync_daily_solar_energy': s(0, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_daily_grid_import': s(49.1, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_lifetime_solar_energy': s(16074.7, { unit_of_measurement: 'kWh' }),
    'sensor.power_sync_firmware': s('26.34.2'),
    'number.power_sync_backup_reserve': s(100, { min: 0, max: 100, step: 1 }),
    'select.power_sync_operation_mode': s('autonomous', { options: ['self_consumption', 'autonomous', 'backup'] }),
    'select.power_sync_force_charge_duration': s('30', { options: ['15', '30', '60'] }),
    'switch.power_sync_monitoring_mode': s('on'),
    'switch.power_sync_optimization_enabled': s('on'),
    'switch.power_sync_auto_update': s('off'),
  };
  if (hasDailyEv) states['sensor.power_sync_ev_energy_today'] = s(3.2, {unit_of_measurement: 'kWh'});
  if (hasEvPower) states['sensor.power_sync_ev_power'] = s(1.5, {unit_of_measurement: 'kW'});
  const hass = {
    states,
    callWS: async ({ type }) => {
      if (type === 'lovelace/resources') return [{ url: '/power_sync/frontend/power-sync-strategy.js?v=2.12.1558.1', type: 'module' }];
      if (type === 'config/entity_registry/list') {
        return Object.keys(states).filter(id => !id.startsWith('sensor.')).map(entity_id => ({
          entity_id, platform: 'power_sync', unique_id: `entry_${entity_id.split('.power_sync_')[1]}`,
        }));
      }
      return [];
    },
  };
  const Strategy = vm.runInContext('PowerSyncStrategy', context);
  Strategy.generate({}, hass).then(result => {
    const view = result.views[0];
    const top = view.cards[0];
    const cards = top.cards || [];
    console.log(JSON.stringify({
      type: top.type,
      keys: cards.map(c => c.key),
      wide: cards.filter(c => c.size === 'wide').map(c => c.key),
      natives: [...new Set(cards.map(c => c.native).filter(Boolean))],
      missingRender: cards.filter(c => !c.native && !c.card).map(c => c.key),
      optRows: (cards.find(c => c.key === 'optset')?.config.rows || []).map(r => r.entity),
      optCard: cards.find(c => c.key === 'optset')?.native,
      evCard: cards.find(c => c.key === 'ev')?.card || null,
      controls: cards.find(c => c.key === 'controls')?.config.entities || null,
      today: cards.find(c => c.key === 'today')?.config.entities || null,
      detailEntities: ['now', 'today', 'energy'].map(key => {
        const config = cards.find(c => c.key === key)?.config;
        return key === 'now' ? config?.entities : config?.detail;
      }),
      plan: cards.find(c => c.key === 'plan')?.config.entities || null,
      tariffMeta: cards.find(c => c.key === 'tariff')?.meta || null,
    }));
  }).catch(err => { console.error(err); process.exit(1); });
"""
    )


def test_generate_hands_every_card_to_the_board():
    out = _run_strategy(board_missing=False)
    assert out["type"] == "custom:power-sync-board"
    keys = out["keys"]
    assert len(keys) == len(set(keys)), "card keys must be unique"
    for key in ("now", "plan", "controls", "tariff", "today", "ev", "optset",
                "prices", "energy", "bp48", "sl48", "lifetime"):
        assert key in keys, key
    assert "forecast" not in keys
    assert out["wide"] == ["now", "plan"]
    assert out["missingRender"] == []
    # Native cards used must all be defined by the board module.
    board_source = BOARD_PATH.read_text()
    for tag in out["natives"]:
        assert f"'{tag}':" in board_source, tag
    assert "switch.power_sync_monitoring_mode" in out["optRows"]
    assert "switch.power_sync_optimization_enabled" in out["optRows"]
    assert "switch.power_sync_auto_update" not in out["optRows"]
    assert out["optCard"] == "ps-optimizer-card"
    assert out["evCard"] == {
        "type": "custom:power-sync-ev-panel",
        "exportPriceEntity": "sensor.power_sync_current_export_price",
    }
    assert out["controls"]["mode"] == "sensor.power_sync_battery_mode"
    assert out["controls"]["chargeDuration"] == "select.power_sync_force_charge_duration"
    assert out["tariffMeta"] == "Amber Residential"


def test_generate_falls_back_to_classic_layout_without_board():
    out = _run_strategy(board_missing=True)
    assert out["type"] == "custom:power-sync-layout"


def test_board_mount_keeps_private_selected_ev_command_fence():
    """The new board mounts the existing EV panel, not an anonymous EV control."""
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + r"""
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
  vm.runInContext(fs.readFileSync(process.argv[2], 'utf8').replace(/^export \{[^}]*\};?\s*$/m, ''), context);
  const Board = context.customElements.get('power-sync-board');
  const Panel = context.customElements.get('power-sync-ev-panel');
  const board = new Board();
  const panel = new Panel();
  const calls = [];
  const opened = [];
  panel.dispatchEvent = event => opened.push(event.detail.row.editor);
  panel._runCommand = async (key, path, payload) => calls.push({ key, path, payload });
  board._helpers = async () => ({ createCardElement: config => {
    if (config.type !== 'custom:power-sync-ev-panel') throw Error('wrong EV card');
    return panel;
  } });
  const body = { appendChild(el) { if (el !== panel) throw Error('wrong element'); } };
  (async () => {
    await board._mountLegacy({ key: 'ev', card: { type: 'custom:power-sync-ev-panel' } }, body);
    const run = async selected => {
      panel._data = { status: { shared_loadpoint_active: true, selected_vehicle_id: selected,
        loadpoints: [{ loadpoint_id: 'generic_ev', vehicle_id: selected,
          vehicle_name: selected, shared_loadpoint: true, connected: true }] } };
      panel._syncSelectedLoadpoint();
      await panel._startPolicy();
    };
    await run('shared_ev_profile_a');
    panel._openSolarSettings({});
    await run(null);
    await run('shared_ev_profile_b');
    console.log(JSON.stringify({ mounted: board._bodies.ev === panel, opened, calls }));
  })().catch(err => { console.error(err); process.exit(1); });
"""
    )
    result = subprocess.run(
        ["node", "-e", script, str(STRATEGY_PATH), str(BOARD_PATH)],
        check=True, capture_output=True, text=True,
    )
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["mounted"] is True
    assert out["opened"] == ["solar"]
    assert [call["path"] for call in out["calls"]] == [
        "power_sync/ev/vehicles/shared_ev_profile_a/command",
        "power_sync/ev/vehicles/shared_ev_profile_b/command",
    ]


def _run_strategy(board_missing: bool, has_daily_ev: bool = False, has_ev_power: bool = False) -> dict:
    result = subprocess.run(
        ["node", "-e", _strategy_script(board_missing, has_daily_ev, has_ev_power), str(STRATEGY_PATH)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _board_script(body: str) -> str:
    return (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + r"""
  vm.createContext(context);
  const src = fs.readFileSync(process.argv[1], 'utf8').replace(/^export \{[^}]*\};?\s*$/m, '');
  vm.runInContext(src + '\n;globalThis.__t = { PowerSyncBoard, PsSettingsDialog, PS_SETTING_EDITORS, PsSettingsCard, PsTodayCard, PsNowCard, PsPlanCard, PsControlsCard, psUntilPreview, psSchedule, psWindows, psActionKey, PS_LAYOUT_KEY, PS_DEFAULT_LAYOUT, psChartValue, psChart, psBars, PsPricesCard, PsEnergyCard, PsSolarLoadCard, PsBatteryPlanCard, PsTariffCard, PsInverterControlsCard, psApiCache, psPlannedRunEnd };', context);
  const T = context.__t;
"""
        + body
    )


def _run_board(body: str) -> dict:
    result = subprocess.run(
        ["node", "-e", _board_script(body), str(BOARD_PATH)],
        check=True, capture_output=True, text=True, timeout=20,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_layout_places_every_present_card_exactly_once():
    out = _run_board(r"""
  const board = Object.create(T.PowerSyncBoard.prototype);
  const keys = ['now', 'plan', 'controls', 'scene', 'tariff', 'today', 'ev', 'details-grid', 'status'];
  board._config = { cards: keys.map(key => ({ key, title: key, size: ['now', 'plan'].includes(key) ? 'wide' : undefined })) };
  const result = {};
  for (const n of [1, 2, 3]) {
    const m = board._layoutFor(n);
    const placed = m.lanes.flat().filter(k => keys.includes(k));
    result[n] = { wide: m.wide, lanes: m.lanes.length, placed: placed.sort(), dupes: placed.length !== new Set(placed).size };
  }
  // A saved layout with a stale key and a duplicate must still place each card once.
  context.localStorage.setItem(T.PS_LAYOUT_KEY, JSON.stringify({ 2: { wide: ['plan', 'now'], lanes: [['status', 'gone', 'status'], ['controls']] } }));
  const saved = board._layoutFor(2);
  result.saved = { wide: saved.wide, first: saved.lanes[0][0], flat: saved.lanes.flat().filter(k => keys.includes(k)).sort() };
  console.log(JSON.stringify(result));
""")
    std = sorted(["controls", "scene", "tariff", "today", "ev", "details-grid", "status"])
    for n in ("1", "2", "3"):
        assert out[n]["wide"] == ["now", "plan"]
        assert out[n]["lanes"] == int(n)
        assert out[n]["placed"] == std
        assert out[n]["dupes"] is False
    assert out["saved"]["wide"] == ["plan", "now"]
    assert out["saved"]["first"] == "status"
    assert out["saved"]["flat"] == std


def test_schedule_actions_and_windows():
    out = _run_board(r"""
  const t0 = Date.parse('2026-10-30T03:00:00Z');
  const ts = Array.from({ length: 8 }, (_, i) => new Date(t0 + i * 30 * 60000).toISOString());
  const data = { schedule: {
    timestamps: ts,
    soc: [0.5, 0.55, 0.6, 0.6, 0.6, 0.58, 0.5, 0.5],
    charge_w: [3000, 3000, 0, 0, 0, 0, 0, 0],
    discharge_w: [0, 0, 0, 0, 1000, 2000, 5000, 0],
    battery_consume_w: [0, 0, 0, 0, 1000, 2000, 0, 0],
    battery_export_w: [0, 0, 0, 0, 0, 0, 5000, 0],
    ev_charging_w: [0, 7000, 0, 0, 0, 0, 0, 0],
    import_price: [0, 0, 0.31, 0.31, 0.51, 0.51, 0.51, 0.31],
    export_price: [0, 0, 0, 0, 0.1, 0.1, 0.45, 0],
  } };
  const { rows, interval } = T.psSchedule(data);
  const charge = T.psWindows(rows, interval, 'charge', t0);
  console.log(JSON.stringify({
    interval,
    acts: rows.map(r => r.act),
    soc0: rows[0].soc, imp: rows[4].imp, ev: rows[1].evKw,
    charge: charge.map(w => [w.start === t0, (w.end - w.start) / 60000]),
    keys: ['charge', 'force_discharge', 'idle', 'self_consumption', 'export', ''].map(T.psActionKey),
  }));
""")
    assert out["interval"] == 30
    assert out["acts"] == ["charge", "charge", "hold", "hold", "self", "self", "export", "hold"]
    assert out["soc0"] == 50
    assert abs(out["imp"] - 51) < 1e-9
    assert out["ev"] == 7
    assert out["charge"] == [[True, 60]]
    assert out["keys"] == ["charge", "self", "hold", "self", "export", ""]


def test_cached_api_payload_does_not_re_render_forever():
    """A resolved cache hit must not invalidate the card (render -> _api loop)."""
    out = _run_board(r"""
  let apiCalls = 0, renders = 0;
  const hass = {
    states: {}, locale: {}, config: {},
    callApi: async () => { apiCalls += 1; return { predicted_savings: 3 }; },
  };
  const card = new T.PsTodayCard();
  Object.defineProperty(card, 'isConnected', { value: true });
  const original = card._render.bind(card);
  card._render = () => { renders += 1; original(); };
  card.config = { entities: {} };
  card.hass = hass;
  setTimeout(() => {
    card.hass = { ...hass };
    setTimeout(() => console.log(JSON.stringify({ apiCalls, renders })), 50);
  }, 50);
""")
    assert out["apiCalls"] == 1
    # First render, one more when the payload lands; then nothing new.
    assert out["renders"] <= 3


def test_saved_custom_selection_initializes_shared_charge_discharge_duration():
    """Live installs keep the custom number at its minimum (1 minute); it must
    not replace the chosen duration unless the discharge select is Custom."""
    out = _run_board(r"""
  const calls = [];
  const st = (state, attributes = {}) => ({ state, attributes, last_updated: 'x' });
  const makeHass = (selectState, customValue) => ({
    states: {
      'sensor.power_sync_battery_mode': st('normal'),
      'select.power_sync_force_charge_duration': st('30', { options: ['5', '15', '30', '60'] }),
      'select.power_sync_force_discharge_duration': st(selectState, { options: ['5', '15', '30', 'Custom'] }),
      'number.power_sync_force_discharge_custom_duration': st(String(customValue), { min: 1, max: 1440, step: 1 }),
    },
    locale: {}, config: {},
    callApi: async () => null,
    callService: async (domain, service, data) => { calls.push([service, data]); },
  });
  const press = (card, kind) => {
    const evt = { target: { closest: sel => (sel === 'button[data-kind]' ? { dataset: { kind } } : null) } };
    card._onClick(evt); card._onClick(evt);
  };
  const entities = {
    mode: 'sensor.power_sync_battery_mode',
    chargeDuration: 'select.power_sync_force_charge_duration',
    dischargeDuration: 'select.power_sync_force_discharge_duration',
    customDischarge: 'number.power_sync_force_discharge_custom_duration',
  };
  const card = new T.PsControlsCard();
  card.config = { entities };
  card.hass = makeHass('5', 1);
  card._duration = 30;
  press(card, 'discharge');
  const customCard = new T.PsControlsCard();
  customCard.config = { entities };
  customCard.hass = makeHass('Custom', 90);
  press(customCard, 'discharge');
  press(customCard, 'charge');
  setTimeout(() => console.log(JSON.stringify({ calls })), 20);
""")
    assert out["calls"] == [
        ["force_discharge", {"duration": "30"}],
        ["force_discharge", {"duration": "90"}],
        ["force_charge", {"duration": "90"}],
    ]


def test_run_for_saves_both_selects_and_reopens_with_the_chosen_time():
    out = _run_board(r"""
  const options = ['5', '30', '45', '60', '120', '240'];
  const entities = { chargeDuration: 'select.charge', dischargeDuration: 'select.discharge',
    customDischarge: 'number.custom', holdSelfDuration: 'select.hold' };
  const states = {
    'select.charge': { state: '30', attributes: { options } },
    'select.discharge': { state: 'Custom', attributes: { options: [...options, 'Custom'] } },
    'select.hold': { state: '60', attributes: { options } },
    'number.custom': { state: '77', attributes: {} },
  };
  // Keep the HA state feed deliberately stale until the services have settled.
  const saved = { charge: '30', discharge: 'Custom', hold: '60' };
  const calls = [];
  let inFlight = 0, overlapped = false, onWriteStarted;
  const hass = { states, config: {}, locale: {}, callApi: async () => null,
    callService: async (domain, service, data) => {
      calls.push([domain, service, data]);
      if (domain !== 'select') return;
      overlapped ||= inFlight > 0;
      inFlight++;
      onWriteStarted?.();
      await new Promise(resolve => setTimeout(resolve, 1));
      saved[data.entity_id.split('.')[1]] = data.option;
      inFlight--;
    } };
  const open = () => { const card = new T.PsControlsCard(); card.config = { entities }; card.hass = hass; return card; };
  const click = (card, selector, dataset) => card._onClick({ target: { closest: s => s === selector ? { dataset } : null } });
  (async () => {
    const first = open();
    click(first, 'button[data-min]', { min: '120' });
    const immediate = first._timingRequest().data;
    await first._durationSave;
    const firstSaved = { ...saved };
    for (const key of Object.keys(saved)) states['select.' + key].state = saved[key];
    const reopened = open();
    for (const kind of ['charge', 'discharge', 'hold', 'self']) {
      click(reopened, 'button[data-kind]', { kind }); click(reopened, 'button[data-kind]', { kind });
    }
    onWriteStarted = () => { onWriteStarted = null; click(reopened, 'button[data-min]', { min: '120' }); };
    click(reopened, 'button[data-min]', { min: '60' });
    await reopened._durationSave;
    await reopened._durationSave;
    const lastSaved = { ...saved };
    const n = calls.length;
    click(reopened, 'button[data-min]', { min: '720' });
    const long = reopened._timingRequest().data;
    await reopened._durationSave;
    console.log(JSON.stringify({ immediate, firstSaved, lastSaved, long, longWrites: calls.length - n, calls, overlapped }));
  })();
""")
    assert out["immediate"] == {"duration": "120"}
    assert out["firstSaved"] == out["lastSaved"] == {"charge": "120", "discharge": "120", "hold": "60"}
    assert [call[1:] for call in out["calls"] if call[0] == "power_sync"] == [
        [service, {"duration": "120"}]
        for service in ("force_charge", "force_discharge", "hold_battery_soc", "set_self_consumption")
    ]
    assert out["overlapped"] is False
    assert out["long"] == {"duration": "720"}
    assert out["longWrites"] == 0


@pytest.mark.parametrize("refusal", ["charge", "discharge", "unsupported"])
def test_run_for_reports_incomplete_save_and_allows_a_new_choice(refusal):
    out = _run_board(f"const refusal = {json.dumps(refusal)};" + r"""
  const options = ['30', '60', '120'];
  const states = {
    'select.charge': { state: '30', attributes: { options } },
    'select.discharge': { state: 'Custom', attributes: { options: refusal === 'unsupported'
      ? ['30', '60', 'Custom'] : [...options, 'Custom'] } },
    'select.hold': { state: '60', attributes: { options } },
    'number.custom': { state: '77', attributes: {} },
    'number.power': { state: '1.5', attributes: {} },
  };
  const calls = [];
  const hass = { states, config: {}, locale: {}, callApi: async () => null,
    callService: async (domain, service, data) => {
      calls.push([domain, service, data]);
      if (domain !== 'select') return;
      if (data.entity_id === `select.${refusal}` && data.option === '120') throw Error('preset refused');
      states[data.entity_id].state = data.option;
    } };
  const open = () => {
    const card = new T.PsControlsCard();
    card.config = { entities: { chargeDuration: 'select.charge', dischargeDuration: 'select.discharge',
      holdSelfDuration: 'select.hold', customDischarge: 'number.custom', forcePower: 'number.power' } };
    card.hass = hass;
    return card;
  };
  const click = (card, selector, dataset) => card._onClick({ target: { closest: s => s === selector ? { dataset } : null } });
  const saved = () => ['select.charge', 'select.discharge', 'number.custom', 'select.hold'].map(id => states[id].state);
  (async () => {
    const card = open();
    click(card, 'button[data-min]', { min: '120' });
    await card._durationSave;
    card._render();
    const failureHtml = card.innerHTML, firstSaved = saved(), firstWrites = calls.length;
    click(card, 'button[data-kind]', { kind: 'charge' });
    const afterFirstTap = calls.length;
    click(card, 'button[data-kind]', { kind: 'charge' });
    const partial = open(); partial._render();
    const partialHtml = partial.innerHTML, custom = partial._timingRequest().data;
    click(card, 'button[data-min]', { min: '60' });
    await card._durationSave;
    card._render();
    const reopened = open(); reopened._render();
    console.log(JSON.stringify({ firstSaved, failureHtml, firstWrites, afterFirstTap, partialHtml, custom,
      lastSaved: saved(), recoveredHtml: card.innerHTML, reopenedHtml: reopened.innerHTML,
      reopenedTiming: reopened._timingRequest().data, calls }));
  })();
""")
    charge = "120" if refusal == "discharge" else "30"
    assert out["firstSaved"] == [charge, "Custom", "77", "60"]
    error = "Run for was not saved to both switches."
    assert error in out["failureHtml"]
    charge_label = "2 h" if refusal == "discharge" else "30 min"
    assert f"Switch defaults differ: Charge: {charge_label}; Discharge: Custom." in out["partialHtml"]
    assert out["custom"] == {"duration": "77"}
    assert out["firstWrites"] == out["afterFirstTap"] == {"charge": 1, "discharge": 2, "unsupported": 0}[refusal]
    assert [call for call in out["calls"] if call[0] != "select"] == [
        ["power_sync", "force_charge", {"duration": "120", "power_w": 1500}]
    ]
    assert out["lastSaved"] == ["60", "60", "77", "60"]
    assert out["reopenedTiming"] == {"duration": "60"}
    assert error not in out["recoveredHtml"]
    assert "Switch defaults differ:" not in out["reopenedHtml"]


def test_run_for_uses_late_and_non_chip_saved_times_until_a_preset_is_picked():
    out = _run_board(r"""
  const card = new T.PsControlsCard(), seen = [];
  card.config = { entities: { chargeDuration: 'select.charge' } };
  const options = ['5', '30', '45', '60', '90'];
  const show = state => { card.hass = { states: { 'select.charge': { state, attributes: { options } } },
    locale: {}, config: {}, callApi: async () => null, callService: async () => {} };
    seen.push(card._timingRequest().data.duration); };
  for (const state of ['unavailable', '60', '45']) show(state);
  card._onClick({ target: { closest: s => s === 'button[data-min]' ? { dataset: { min: '720' } } : null } });
  show('90');
  console.log(JSON.stringify({ seen }));
""")
    assert out["seen"] == ["30", "60", "45", "720"]


def test_chart_sampling_respects_steps_gaps_and_negative_values():
    out = _run_board(r"""
  const pts = [[1, -2], [2, 0], [3, 4], [4, NaN]];
  const sample = (step, at) => T.psChartValue({ pts, step }, at);
  console.log(JSON.stringify({
    before: sample(true, 0), after: sample(false, 4),
    step: sample(true, 1.5), line: sample(false, 1.5),
    boundary: sample(true, 2), last: sample(true, 3),
    empty: T.psChartValue({ pts: [] }, 0),
  }));
""")
    assert out == dict(before=None, after=None, step=-2, line=-1,
                       boundary=0, last=4, empty=None)


def test_forecast_cards_show_greedy_inputs_without_claiming_planned_generation():
    out = _run_board(r"""
  const ts = [new Date(Date.now() + 300000).toISOString()];
  T.psApiCache.set('power_sync/optimization', { data: {
    forecast_series: { timestamps: ts, interval_minutes: 5,
      solar_forecast_values_kw: [4], load_forecast_values_kw: [2] },
  }});
  const card = new T.PsSolarLoadCard();
  card._hass = { states: {
    'sensor.rest': { state: '18.6', attributes: { unit_of_measurement: 'kWh' } },
    'switch.away': { state: 'on', attributes: {} },
  } };
  card._config = { entities: { todayRemaining: 'sensor.rest', away: 'switch.away' } };
  card._render();
  const merged = card.innerHTML;
  T.psApiCache.delete('power_sync/optimization');
  card._render();
  console.log(JSON.stringify({ merged, waiting: card.innerHTML }));
""")
    assert 'aria-label="Solar and load forecast for 48 hours"' in out["merged"]
    assert 'Solar, next 24 h' in out["merged"]
    assert '0.3<small>kWh' in out["merged"]
    assert 'Away mode is on' in out["merged"]
    assert '18.6<small>kWh' in out["waiting"]
    assert 'Waiting for the next forecast.' in out["waiting"]
    assert '<svg' not in out["waiting"]


def test_battery_plan_labels_fit_without_overlapping_near_midnight():
    """#213: a valid midnight boundary must not overprint the start time."""
    out = _run_board(r"""
  class El {
    constructor(tag = '') {
      this.tag = tag; this.children = []; this.style = {}; this.attrs = {};
      this.clientHeight = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getComputedTextLength() { return this.textContent.length * 6.3; }
    set textContent(value) { this._text = value; this.children = []; }
    get textContent() { return this._text || ''; }
  }
  context.document.createElement = tag => new El(tag);
  context.document.createElementNS = (_, tag) => new El(tag);
  const results = [];
  for (const width of [180, 320, 480]) {
    for (const format of ['12', '24']) {
      for (const minute of [0, 30, 45]) {
        class ChartDate extends Date {
          constructor(...args) { super(...(args.length ? args : [2026, 10, 2, 23, minute])); }
          static now() { return new ChartDate().getTime(); }
        }
        context.Date = ChartDate;
        const start = ChartDate.now();
        const ts = Array.from({length: 192}, (_, i) => new Date(start + i * 900000).toISOString());
        T.psApiCache.set('power_sync/optimization', { data: {schedule: {
          timestamps: ts, charge_w: ts.map(() => 3000), discharge_w: ts.map(() => 0),
        }}});
        const card = new T.PsBatteryPlanCard();
        card._hass = {locale: {language: 'en-US', time_format: format}};
        const svg = new El('svg'), parent = new El();
        svg.clientWidth = width; parent.appendChild(svg);
        card.querySelector = () => svg;
        card._draw();
        const labels = svg.children.filter(el => el.tag === 'text' && el.attrs.y === 176);
        const boxes = labels.map(el => {
          const w = el.getComputedTextLength(), anchor = el.attrs['text-anchor'];
          const left = Number(el.attrs.x) - (anchor === 'middle' ? w / 2 : anchor === 'end' ? w : 0);
          return {left, right: left + w, text: el.textContent};
        });
        let previous = null;
        const fits = boxes.every(b => {
          const valid = b.left >= 34 && b.right <= width - 10 && (!previous || b.left - previous.right >= 8);
          previous = b; return valid;
        });
        // Sparse axis labels must not remove the exact timestamp from tooltips.
        svg.onkeydown({key: 'ArrowRight', preventDefault() {}});
        const tip = svg.parentElement.querySelector('.graph-tooltip');
        results.push({width, format, minute, fits, count: boxes.length, boxes,
          tooltip: !tip.hidden && tip.innerHTML.includes('3.00 kW')});
        svg.clientWidth = width + 120;
        card._draw();
        results[results.length - 1].bars = svg.children.filter(el => el.tag === 'rect').length;
      }
    }
  }
  console.log(JSON.stringify({results}));
""")
    for sample in out["results"]:
        assert sample["fits"], sample
        assert sample["count"] >= (2 if sample["width"] >= 320 else 1), sample
        assert sample["tooltip"], sample
        assert sample["bars"] == 192, sample


def test_battery_plan_covers_48_hours_of_a_5_minute_plan():
    """A 5-minute LP plan must still chart the full 48 h, not the first 192 rows (16 h)."""
    out = _run_board(r"""
  class El {
    constructor(tag = '') {
      this.tag = tag; this.children = []; this.style = {}; this.attrs = {};
      this.clientWidth = 480; this.clientHeight = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getComputedTextLength() { return this.textContent.length * 6.3; }
    set textContent(value) { this._text = value; this.children = []; }
    get textContent() { return this._text || ''; }
  }
  context.document.createElement = tag => new El(tag);
  context.document.createElementNS = (_, tag) => new El(tag);
  class ChartDate extends Date {
    constructor(...args) { super(...(args.length ? args : [2026, 10, 2, 6, 0])); }
    static now() { return new ChartDate().getTime(); }
  }
  context.Date = ChartDate;
  const start = ChartDate.now();
  // 48 h at 5-minute resolution; only the final 6 h discharge.
  const ts = Array.from({length: 576}, (_, i) => new Date(start + i * 300000).toISOString());
  T.psApiCache.set('power_sync/optimization', { data: {schedule: {
    timestamps: ts,
    charge_w: ts.map((_, i) => (i < 504 ? 3000 : 0)),
    discharge_w: ts.map((_, i) => (i < 504 ? 0 : 2000)),
  }}});
  const card = new T.PsBatteryPlanCard();
  card._hass = {locale: {language: 'en-US', time_format: '24'}};
  const svg = new El('svg'), parent = new El();
  parent.appendChild(svg);
  card.querySelector = () => svg;
  card._draw();
  const rects = svg.children.filter(el => el.tag === 'rect');
  // Discharge bars sit below the zero line, so they start where charge bars end.
  const zero = Number(rects[0].attrs.y) + Number(rects[0].attrs.height);
  const neg = rects.filter(el => Math.abs(Number(el.attrs.y) - zero) < 0.01);
  console.log(JSON.stringify({bars: rects.length, discharging: neg.length}));
""")
    assert out["bars"] == 192, out
    # The last 6 h (24 x 15-minute bars) are discharging and must be visible.
    assert out["discharging"] == 24, out


def test_every_small_chart_has_working_pointer_and_keyboard_tooltips():
    out = _run_board(r"""
  class El {
    constructor() {
      this.children = []; this.style = {}; this.attrs = {};
      this.clientWidth = 320; this.clientHeight = 180; this.offsetWidth = 180;
      this.classList = { contains: name => this.className === name };
    }
    appendChild(el) { this.children.push(el); el.parentElement = this; }
    insertBefore(el) { this.appendChild(el); }
    remove() { this.parentElement.children = this.parentElement.children.filter(el => el !== this); }
    setAttribute(k, v) { this.attrs[k] = v; }
    querySelector(sel) { return this.children.find(e => '.' + e.className === sel); }
    getBoundingClientRect() { return { left: 100, width: 640 }; }
  }
  context.document.createElement = () => new El();
  context.document.createElementNS = () => new El();
  const now = new Date();
  const ts = Array.from({length: 97}, (_, i) => new Date(now.getTime() + i * 1800000).toISOString());
  T.psApiCache.set('power_sync/optimization', { data: {
    last_optimization: 'test', schedule: { timestamps: ts, charge_w: [3000, 0, 0], discharge_w: [0, 2000, 0] },
    forecast_series: { timestamps: ts, load_forecast_values_kw: ts.map(() => 2), planned_forecast_values_kw: ts.map(() => 0) },
  }});
  const results = {};
  for (const name of ['PsPricesCard', 'PsEnergyCard', 'PsSolarLoadCard', 'PsBatteryPlanCard']) {
    const card = new T[name]();
    card._hass = { states: { 'sensor.x': { state: '1', attributes: { unit_of_measurement: 'kW' } } } };
    card._config = { entities: { importPrice: 'sensor.x', exportPrice: 'sensor.x', home: 'sensor.x', battery: 'sensor.x' } };
    card._hist = { 'sensor.x': [[new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime(), 1], [now.getTime(), 2]] };
    const svg = new El(), parent = new El(); parent.appendChild(svg);
    card.querySelector = () => svg;
    card._draw();
    const tip = svg.parentElement.querySelector('.graph-tooltip');
    const move = svg.onpointermove;
    // A scaled viewport must use the same chart coordinate as the plot.
    const px = name === 'PsEnergyCard'
      ? 34 + (now.getHours() + now.getMinutes() / 60) / 24 * (320 - 44)
      : 172;
    move({ clientX: 100 + 2 * px });
    const pointer = !tip.hidden && /kW|kWh/.test(tip.innerHTML) && !/undefined|NaN/.test(tip.innerHTML);
    svg.onpointerleave(); const leave = tip.hidden;
    svg.onkeydown({ key: 'ArrowRight', preventDefault() {} });
    const keyboard = !tip.hidden;
    svg.onkeydown({ key: 'Escape' }); const escape = tip.hidden;
    svg.onpointerdown({ clientX: 100 + 2 * px }); const tap = !tip.hidden;
    svg.onblur(); const blur = tip.hidden;
    // Repeated resize redraws retain one wrapper/tooltip and replace handlers.
    card._draw(); card._draw();
    const oneTip = svg.parentElement.children.filter(e => e.className === 'graph-tooltip').length === 1;
    svg.onpointermove({ clientX: 100 }); const outside = tip.hidden;
    results[name] = { pointer, leave, keyboard, escape, tap, blur, oneTip, outside, focusable: svg.attrs.tabindex === '0' };
  }
  // Negative and zero bars keep direction and real magnitude; empty data hides.
  const svg = new El(), parent = new El(); parent.appendChild(svg);
  T.psBars(svg, { vals: [-2, 0], y0: -3, y1: 3, times: ['first', 'second'] });
  svg.onpointerdown({ clientX: 100 + 2 * 60 });
  const tip = svg.parentElement.querySelector('.graph-tooltip');
  results.negativeBar = /Discharging/.test(tip.innerHTML) && /2.00 kW/.test(tip.innerHTML);
  T.psBars(svg, { vals: [], y0: -3, y1: 3 });
  svg.onpointerdown({ clientX: 100 + 2 * 60 });
  results.empty = tip.hidden;
  console.log(JSON.stringify(results));
""")
    assert out.pop('negativeBar') is True
    assert out.pop('empty') is True
    for card, checks in out.items():
        assert all(checks.values()), (card, checks)


def test_right_now_uses_continuous_planned_run_not_short_optimizer_step():
    out = _run_board(r"""
  const now = Date.now();
  const step = 30 * 60000;
  const t0 = Math.floor(now / step) * step;
  const n = 12;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const self = i => (i < 6 ? 1500 : 0);
  const data = {
    enabled: true, monitoring_mode: false,
    current_action: 'self_consumption',
    current_action_end_time: new Date(now + 5 * 60000).toISOString(),
    next_action: 'self_consumption', next_action_time: new Date(now + 5 * 60000).toISOString(),
    next_actions: [
      { action: 'self_consumption', timestamp: new Date(now + 5 * 60000).toISOString() },
      { action: 'charge', timestamp: new Date(t0 + 8 * step).toISOString() },
    ],
    schedule: {
      timestamps: ts, soc: Array(n).fill(0.6),
      charge_w: ts.map((_, i) => (i >= 8 ? 3000 : 0)),
      discharge_w: ts.map((_, i) => self(i)), battery_consume_w: ts.map((_, i) => self(i)),
      battery_export_w: Array(n).fill(0), ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.3), export_price: Array(n).fill(0.05),
    },
  };
  T.psApiCache.set('power_sync/optimization', { at: Date.now(), data, promise: null });
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const hass = {
    states: { 'sensor.soc': st(72), 'sensor.batt': st(1.9, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
    locale: { time_format: '24' }, config: {}, callApi: async () => data,
  };
  const card = new T.PsNowCard();
  card._hass = hass;
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  card._render();
  const { rows, interval } = T.psSchedule(data);
  const runEnd = T.psPlannedRunEnd(rows, interval, 'self', now);
  console.log(JSON.stringify({ html: card.innerHTML, runEndHours: (runEnd - now) / 3600000 }));
""")
    html = out['html']
    headline = html.split('<h1>')[1].split('</h1>')[0]
    assert headline == 'The battery is powering the home.'
    assert 'The plan keeps self-consumption until' in html
    assert 2.4 < out['runEndHours'] <= 3.0
    assert 'Next it will power the home' not in html
    assert 'Next it will charge at' in html


def test_self_consumption_heading_follows_measured_battery_flow():
    """Report battery direction and measured site export without inferring their source."""
    out = _run_board(r"""
  const samples = [];
  const st = (state, attributes = {}) => ({state: String(state), attributes});
  for (const mode of ['normal', 'self_consumption']) {
    for (const unit of ['W', 'kW']) {
      for (const gridPower of [-1.1, 1.1, 'unavailable']) {
        for (const power of [-10000, -100, 0, 100, 1900, 'unavailable']) {
          const card = new T.PsNowCard();
          card._config = {entities: {battery: 'sensor.battery', mode: 'sensor.mode', solar: 'sensor.solar', home: 'sensor.home', grid: 'sensor.grid'}};
          card._hass = {states: {
            'sensor.battery': st(typeof power === 'number' && unit === 'kW' ? power / 1000 : power, {unit_of_measurement: unit}),
            'sensor.mode': st(mode),
            'sensor.solar': st(11.5, {unit_of_measurement: 'kW'}),
            'sensor.home': st(0.4, {unit_of_measurement: 'kW'}),
            'sensor.grid': st(gridPower, {unit_of_measurement: 'kW'}),
          }, locale: {}, config: {}};
          card._api = () => ({enabled: true, current_action: 'self_consumption'});
          card._render();
          samples.push({mode, power, unit, gridPower, headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0]});
        }
      }
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out["samples"]:
        power = sample["power"]
        expected = (
            "Self-consumption is enabled." if power == "unavailable" else
            "The battery is charging." if power < -100 else
            "The battery is discharging and the site is exporting."
            if power > 100 and sample["gridPower"] == -1.1 else
            "The battery is powering the home." if power > 100 else
            "The battery is idle."
        )
        assert sample["headline"] == expected, sample


def test_available_solar_chart_restores_planned_curtailment():
    out = _run_board(r"""
  const forecast = vm.runInContext('psForecastSeries', context);
  const common = {timestamps: ['2026-11-30T10:00:00Z','2026-11-30T10:30:00Z']};
  const a = forecast({forecast_series: {...common, planned_forecast_values_kw: [2, 3], curtailment_values_kw: [6, 0]}});
  const b = forecast({forecast_series: {...common, solar_forecast_values_kw: [5, 4]}});
  console.log(JSON.stringify({restored:a.solar, fallback:b.solar}));
""")
    assert out == {"restored": [8, 3], "fallback": [5, 4]}


def test_right_now_details_read_local_history_and_preserve_units():
    out = _run_board(r"""
  (async () => {
    const now = new T.PsNowCard();
    now._hass = { states: {} };
    now._config = {weather:false, entities:{solar:'sensor.solar', home:'sensor.home', grid:'sensor.grid', battery:'sensor.batt'}};
    now._api = () => null;
    now._render();
    if (!now.innerHTML.includes('data-detail="grid"')) {
      console.log(JSON.stringify({buttons:false})); return;
    }
    const dialog = new (context.customElements.get('ps-detail-dialog'))();
    const calls = [];
    dialog._config = now._config;
    dialog._metric = 'grid';
    dialog._hass = {config:{time_zone:'Australia/Adelaide'}, states:{'sensor.grid':{state:'1200',attributes:{unit_of_measurement:'W'}}},
      callService: () => { throw Error('history is read only'); },
      callApi: async (method, path) => {
        calls.push([method,path]);
        if (path.startsWith('history/period/')) return [[
          {entity_id:'sensor.grid', state:'1200', last_changed:'2026-10-03T14:30:00Z'},
          {s:'-800', lu: Date.parse('2026-10-03T14:35:00Z') / 1000},
          {s:'unavailable', lu: Date.parse('2026-10-03T14:40:00Z') / 1000},
        ]];
        const d = new URL('https://example.invalid/' + path).searchParams.get('end_date');
        return {success:true, time_series:[{timestamp:d + 'T08:00:00+10:30',grid_import:2400,grid_export:600}]};
      }};
    const day = await dialog._fetch('day', '2026-10-04');
    const week = await dialog._fetch('week', '2026-10-05');
    console.log(JSON.stringify({
      buttons: ['solar','home','grid','battery'].every(m => now.innerHTML.includes(`data-detail="${m}"`)),
      day, week, calls,
    }));
  })().catch(e => {console.error(e); process.exitCode=1;});
""")
    assert out["buttons"]
    assert out["day"]["points"] == [[0, 1.2], [pytest.approx(1 / 12), -0.8]]
    assert out["day"]["hours"] == 23
    assert out["day"]["totals"] == {"up": 2.4, "down": 0.6}
    assert out["week"]["totals"] == {"up": 4.8, "down": 1.2}
    assert all(method == "GET" for method, _ in out["calls"])
    assert out["calls"][0][1] == (
        "history/period/2026-10-03T14:30:00.000Z?end_time=2026-10-04T13:30:00.000Z"
        "&filter_entity_id=sensor.grid&minimal_response&no_attributes"
    )
    assert {path for _, path in out["calls"][2:]} == {
        "power_sync/calendar_history?period=week&end_date=2026-10-04",
        "power_sync/calendar_history?period=week&end_date=2026-10-05",
    }


def test_right_now_ev_tiles_only_show_selected_shared_profile_and_measured_power():
    out = _run_board(r"""
  const now = new T.PsNowCard();
  const home = {state:'3', attributes:{unit_of_measurement:'kW'}};
  now._hass = {states:{'sensor.house':home}};
  now._config = {weather:false, entities:{home:'sensor.house'}};
  const physical = {loadpoint_id:'generic_ev',connected:true, shared_loadpoint:true, vehicle_id:'shared_ev_profile_b',
    vehicle_name:'Owner <B>',current_power_kw:2,confidence:'measured',soc:73};
  const snapshot = {shared_loadpoint_active:true,shared_loadpoint_id:'generic_ev',selected_vehicle_id:'shared_ev_profile_b',
    loadpoints:[{...physical, vehicle_id:'shared_ev_profile_a',vehicle_name:'Other A',current_power_kw:8}, physical]};
  now._api = path => path === 'power_sync/ev/loadpoints/status' ? snapshot : null;
  const render = () => {now._render(); return now.innerHTML;};
  const measured = render();
  home.state = 'unknown'; home.attributes = {normalization_quality:'incomplete',raw_home_load_kw:5};
  const raw = render();
  home.state = '3'; physical.confidence = 'commanded';
  const commanded = render();
  snapshot.selected_vehicle_id = null;
  const unknown = render();
  console.log(JSON.stringify({measured,raw,commanded,unknown}));
""")
    assert 'data-goto="ev"' in out["measured"]
    assert "Owner &lt;B&gt;" in out["measured"] and "Other A" not in out["measured"]
    assert 'var(--ev);flex:2.00' in out["measured"]
    assert 'var(--ev);flex:' not in out["raw"] and "Owner &lt;B&gt;" in out["raw"]
    assert 'var(--ev);flex:' not in out["commanded"] and "power not reported" in out["commanded"]
    assert 'data-goto="ev"' not in out["unknown"]


def test_right_now_replaces_ev_status_only_during_matching_fresh_discovery():
    out = _run_board(r"""
  const card = new T.PsNowCard();
  card._hass = {states:{}};
  card._config = {weather:false};
  const loadpoint = {loadpoint_id:'sigenergy_charger',connected:true,shared_loadpoint:true,
    vehicle_id:'shared_ev_profile_a',vehicle_name:'Tank',current_power_kw:7,confidence:'measured',soc:64};
  const snapshot = {shared_loadpoint_active:true,shared_loadpoint_id:loadpoint.loadpoint_id,
    selected_vehicle_id:loadpoint.vehicle_id,loadpoints:[loadpoint]};
  const path = 'power_sync/ev/solar_discovery';
  const entry = {loadpoint_id:loadpoint.loadpoint_id, vehicle_id:loadpoint.vehicle_id,remaining_seconds:25};
  const render = (trials, age = 0, success = true) => {
    const data = {success, trials};
    T.psApiCache.set(path,{data,receivedAt:Date.now()-age});
    card._api = url => url === path ? data : url === 'power_sync/ev/loadpoints/status' ? snapshot : null;
    card._render();
    return card.innerHTML;
  };
  const active = render([entry]);
  const wrongProfile = render([{...entry,vehicle_id:'shared_ev_profile_b'}]);
  const wrongCharger = render([{...entry,loadpoint_id:'generic_ev'}]);
  const stale = render([entry],17000);
  const expired = render([{...entry,remaining_seconds:1}],2000);
  const failed = render([entry],0,false);
  const normal = render([]);
  loadpoint.current_power_kw = 0;
  const idle = render([]);
  console.log(JSON.stringify({active,wrongProfile,wrongCharger,stale,expired,failed,normal,idle}));
""")
    assert "Discovering Solar · 64%" in out["active"]
    assert "7.0<small>kW</small>" in out["active"]
    for key in ("wrongProfile", "wrongCharger", "stale", "expired", "failed", "normal"):
        assert "Charging · 64%" in out[key], key
        assert "Discovering Solar" not in out[key], key
    assert "Plugged in · 64%" in out["idle"]


def test_right_now_refreshes_discovery_between_ordinary_ev_polls():
    out = _run_board(r"""
  (async () => {
    let now = 20_000, tick, clears = 0, renders = 0, discover = false;
    const calls = [];
    context.Date.now = () => now;
    context.window.setInterval = (fn, ms) => { if (ms !== 5_000) throw Error('wrong cadence'); tick = fn; return 7; };
    context.window.clearInterval = id => { if (id !== 7) throw Error('wrong interval'); clears++; };
    const card = new T.PsNowCard();
    card.isConnected = true;
    card._config = {weather:false};
    card._hass = {states:{}, callApi: async (method, path) => {
      if (method !== 'GET') throw Error('unexpected write');
      calls.push(path);
      if (path.endsWith('/loadpoints/status')) return {loadpoints:[{loadpoint_id:'ev',vehicle_id:'car',connected:true,current_power_kw:2}]};
      if (path.endsWith('/solar_discovery')) return {success:true,trials:discover ? [{loadpoint_id:'ev',vehicle_id:'car',remaining_seconds:25}] : []};
      return null;
    }};
    const render = card._render.bind(card);
    card._render = () => { renders++; render(); };
    const flush = () => new Promise(resolve => setImmediate(resolve));
    card.connectedCallback(); await flush();
    discover = true; now += 5_000; tick(); await flush();
    const active = card.innerHTML.includes('Discovering Solar');
    discover = false; now += 5_000; tick(); await flush();
    const ended = !card.innerHTML.includes('Discovering Solar');
    card.disconnectedCallback();
    console.log(JSON.stringify({active,ended,clears,renders,evReads:calls.filter(x=>x.endsWith('/loadpoints/status')).length,
      discoveryReads:calls.filter(x=>x.endsWith('/solar_discovery')).length}));
  })().catch(err => {console.error(err); process.exitCode = 1;});
""")
    assert out["renders"] > 3
    assert {key: val for key, val in out.items() if key != "renders"} == {
        "active": True, "ended": True, "clears": 1, "evReads": 1, "discoveryReads": 3,
    }


def test_right_now_history_weights_recorder_duration_and_exposes_partial_week():
    out = _run_board(r"""
  (async () => {
    const dialog = new (context.customElements.get('ps-detail-dialog'))();
    dialog._metric = 'grid';
    dialog._config = {entities:{grid:'sensor.grid'}};
    const base = Date.parse('2026-11-30T00:00:00Z');
    const rows = [[0,'2000'], [1,'1000'], [60,'-3000'], [80,'unavailable'], [180,'0']].map(([minute,state]) =>
      ({entity_id:'sensor.grid',s:state,lu:(base + minute * 60_000) / 1000}));
    dialog._hass = {states:{'sensor.grid':{attributes:{unit_of_measurement:'W'}}}, callApi: async (method,path) => {
      if (method !== 'GET') throw Error('history is read only');
      if (path.startsWith('history/')) return [rows];
      if (path.includes('end_date=2026-11-29')) throw Error('one unavailable calendar segment');
      return {success:true, time_series:path.includes('period=day') ? [] : [{timestamp:'2026-11-30T00:00:00Z',grid_import:9000}]};
    }};
    const day = await dialog._fetch('day','2026-11-30');
    const week = await dialog._fetch('week','2026-11-30');
    console.log(JSON.stringify({totals:day.totals, first:day.points?.[0], gap:!day.points?.some(([h]) => h >= 1.5 && h < 3), partial:week.partial, week:week.totals}));
  })().catch(e => {console.error(e);process.exitCode=1;});
""")
    assert out["totals"] == {"up": pytest.approx(61 / 60), "down": 1}
    assert out["first"] == [0, 1.2]
    assert out["gap"] is True
    assert out["partial"] is True and out["week"] == {"up": 9, "down": 0}


def test_right_now_history_marks_limited_totals_and_refreshes_without_live_updates():
    out = _run_board(r"""
  (async () => {
    const dialog = new (context.customElements.get('ps-detail-dialog'))();
    dialog._metric = 'grid'; dialog._period = 'year'; dialog._date = '2026-11-30';
    dialog._config = {entities:{grid:'sensor.grid'}};
    const base = Date.parse('2026-11-30T00:00:00Z');
    context.Date = class extends Date { static now() { return base + 7200_000; } };
    dialog._hass = {states:{'sensor.grid':{attributes:{unit_of_measurement:'kW'}}}, callApi: async (_,path) => {
      if (path.startsWith('history/')) return [[
        {entity_id:'sensor.grid',s:'1',lu:base/1000}, {s:'0',lu:base/1000+3600},
      ]];
      return {success:true, history_limited:true, history_message:'No statistics <yet>',
        time_series:[{timestamp:'2026-11-30T00:00:00Z',grid_import:9000}]};
    }};
    const day = await dialog._fetch('day','2026-11-30');
    let timer, invalidated = 0, cleared = [];
    context.setTimeout = (fn, ms) => {timer = {fn,ms}; return 7;};
    context.clearTimeout = id => {if (id !== undefined) cleared.push(id);};
    dialog._invalidate = () => invalidated++;
    await dialog._load('year|2026-11-30');
    const section = {contains: () => false};
    dialog.querySelector = selector => selector === '[data-history]' ? section : {};
    dialog.getRootNode = () => ({});
    dialog._render();
    const year = dialog._hist, scheduled = timer?.ms || 0;
    timer?.fn();
    await dialog._load('year|2026-11-30', true);
    dialog.disconnectedCallback();
    console.log(JSON.stringify({day:day.totals, year:year.totals, limited:year.limited, scheduled, invalidated, cleared,
      warning:section.innerHTML.includes('Totals (incomplete)') && section.innerHTML.includes('No statistics &lt;yet&gt;')}));
  })().catch(e => {console.error(e);process.exitCode=1;});
""")
    assert out == {
        "day": {"up": 1, "down": 0}, "year": {"up": 9, "down": 0},
        "limited": "No statistics <yet>", "warning": True, "scheduled": 300_000,
        "invalidated": 3, "cleared": [7],
    }


def test_right_now_modal_opens_once_and_restores_focus_or_jumps():
    out = _run_board(r"""
  const board = new T.PowerSyncBoard(), events = {};
  board._config = {cards: [{key:'now'}, {key:'tariff',title:'Tariff today'}, {key:'prices',title:'Hidden prices'}]};
  board._hass = {states:{}};
  board._bindTools = board._buildCards = board._observe = () => {};
  board._isShown = key => key !== 'prices';
  board.shadowRoot.addEventListener = (name, fn) => events[name] = fn;
  let mounted, opened = 0, removed = 0, focused = 0, destination = null;
  board.shadowRoot.querySelector = () => mounted;
  board.shadowRoot.appendChild = modal => mounted = modal;
  board._goto = key => destination = key;
  context.document.createElement = tag => {
    const el = new (context.customElements.get(tag))(), handlers = {};
    el.querySelector = () => ({
      addEventListener: (name, fn) => handlers[name] = fn,
      showModal: () => opened++, close: () => handlers.close(),
    });
    el.dispatchEvent = e => events[e.type](e);
    el.remove = () => {mounted = null; removed++;};
    el.handlers = handlers;
    return el;
  };
  board._build();
  const event = {detail:{metric:'grid',entities:{grid:'sensor.grid'},opener:{
    isConnected:false, closest: () => ({querySelector: () => ({focus: () => focused++})})
  }}};
  let links = '';
  if (events['ps-detail-open']) {
    events['ps-detail-open'](event);
    events['ps-detail-open'](event);
    links = mounted.innerHTML;
    mounted.handlers.close();
    events['ps-detail-open'](event);
    mounted.handlers.click({target:{closest: () => ({hasAttribute: () => false,dataset:{link:'tariff'}})}});
  }
  console.log(JSON.stringify({opened,removed,focused,destination,visible:links.includes('Tariff today'),hidden:links.includes('Hidden prices')}));
""")
    assert out == {"opened": 2, "removed": 2, "focused": 1, "destination": "tariff", "visible": True, "hidden": False}


def test_planned_charge_heading_follows_measured_battery_flow():
    out = _run_board(r"""
  const st = (state, attributes = {unit_of_measurement: 'kW'}) => ({state: String(state), attributes});
  const output = [];
  for (const [mode, battery] of [['normal', 2.5], ['normal', 0], ['normal', 'unavailable'],
                                  ['normal', -3], ['force_charge', 0]]) {
    const card = new T.PsNowCard();
    card._config = {weather: false, entities: {battery: 'b', solar: 's', home: 'h', grid: 'g', mode: 'm'}};
    card._hass = {config: {}, locale: {}, states: {
      b: st(battery), s: st(4.6), h: st(1.9), g: st(-5.2), m: st(mode, {remaining_minutes: 3}),
    }};
    card._api = () => ({enabled: true, current_action: 'charge', effective_current_action: 'charge'});
    card._render();
    output.push({headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0],
      disagreement: card.innerHTML.includes('The plan is to charge now, but the battery is not charging.')});
  }
  console.log(JSON.stringify(output));
""")
    assert out[0] == {"headline": "The battery is discharging and the site is exporting.", "disagreement": True}
    assert out[1] == {"headline": "The battery is idle.", "disagreement": True}
    assert out[2]["headline"].startswith("Charging") and not out[2]["disagreement"]
    assert out[3]["headline"].startswith("Charging") and not out[3]["disagreement"]
    assert out[4] == {"headline": "Charge requested.", "disagreement": False}


def test_planned_export_heading_requires_measured_battery_discharge_and_grid_export():
    out = _run_board(r"""
  const st = state => ({state: String(state), attributes: {unit_of_measurement: 'kW'}});
  const output = [];
  for (const [action, battery, grid] of [['export', -2, -4], ['discharge', 2, 1],
                                         ['export', 2, 'unavailable'], ['discharge', 2, -4],
                                         ['no_discharge', 0, -4]]) {
    const card = new T.PsNowCard();
    card._config = {weather: false, entities: {battery: 'b', solar: 's', home: 'h', grid: 'g', mode: 'm'}};
    card._hass = {config: {}, locale: {}, states: {b: st(battery), s: st(5), h: st(2), g: st(grid), m: st('normal')}};
    card._api = () => ({enabled: true, current_action: action});
    card._render();
    output.push({headline: card.innerHTML.split('<h1>')[1].split('</h1>')[0],
      disagreement: card.innerHTML.includes('The plan is to export now, but the battery is not exporting.')});
  }
  console.log(JSON.stringify(output));
""")
    assert out == [
        {"headline": "The battery is charging.", "disagreement": True},
        {"headline": "The battery is powering the home.", "disagreement": True},
        {"headline": "Export is planned; live battery export is unavailable.", "disagreement": False},
        {"headline": "Exporting to the grid.", "disagreement": False},
        {"headline": "The battery is idle.", "disagreement": False},
    ]


def test_right_now_in_monitoring_describes_battery_and_planned_action():
    """In monitoring mode nothing executes, so effective_current_action is the
    safe default (self_consumption). Observed 2026-11-01: the board said "The
    battery is powering the home." while the battery charged at 7 kW and the
    plan wanted to charge. The headline must follow battery power and the lead
    must state the plan's intent."""
    out = _run_board(r"""
  const now = Date.now();
  const step = 30 * 60000;
  const t0 = Math.floor(now / step) * step;
  const n = 8;
  const ts = Array.from({ length: n }, (_, i) => new Date(t0 + i * step).toISOString());
  const data = {
    enabled: true, monitoring_mode: true,
    current_action: 'self_consumption',
    effective_current_action: 'self_consumption',
    planned_current_action: 'charge',
    next_action: 'charge', next_action_time: new Date(now + 5 * 60000).toISOString(),
    next_actions: [
      { action: 'charge', timestamp: new Date(now + 5 * 60000).toISOString() },
      { action: 'export', timestamp: new Date(t0 + 4 * step).toISOString() },
    ],
    schedule: {
      timestamps: ts, soc: Array(n).fill(0.6),
      charge_w: ts.map((_, i) => (i < 4 ? 7000 : 0)),
      discharge_w: Array(n).fill(0), battery_consume_w: Array(n).fill(0),
      battery_export_w: ts.map((_, i) => (i >= 4 ? 3000 : 0)), ev_charging_w: Array(n).fill(0),
      import_price: Array(n).fill(0.3), export_price: Array(n).fill(0.05),
    },
  };
  T.psApiCache.set('power_sync/optimization', { at: Date.now(), data, promise: null });
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const card = new T.PsNowCard();
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  const html = {};
  for (const [name, kw] of [['charging', -7.0], ['discharging', 2.0], ['idle', 0.0]]) {
    card._hass = {
      states: { 'sensor.soc': st(60), 'sensor.batt': st(kw, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
      locale: { time_format: '24' }, config: {}, callApi: async () => data,
    };
    card._render();
    html[name] = card.innerHTML;
  }
  data.monitoring_mode = false;
  card._hass = {
    states: { 'sensor.soc': st(60), 'sensor.batt': st(-7.0, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
    locale: { time_format: '24' }, config: {}, callApi: async () => data,
  };
  card._render();
  html.controlling = card.innerHTML;
  console.log(JSON.stringify(html));
""")
    headline = lambda h: h.split("<h1>")[1].split("</h1>")[0]
    assert headline(out["charging"]) == "The battery is charging."
    assert headline(out["discharging"]) == "The battery is powering the home."
    assert headline(out["idle"]) == "The battery is idle."
    for name in ("charging", "discharging", "idle"):
        html = out[name]
        assert "The plan would charge now." in html
        # psNextChange compares against the planned action: the repeated
        # charge is skipped and the export is announced conditionally.
        assert "Next it would export at" in html
        assert "Next it would charge" not in html
        assert "Next it will" not in html
        assert "The plan keeps this going until" not in html
    # Outside monitoring the executed action still drives the card; its
    # self-consumption headline follows the measured flow.
    controlling = out["controlling"]
    assert headline(controlling) == "The battery is charging."
    assert "The plan would" not in controlling
    assert "Next it will charge at" in controlling


def test_settings_editor_patch_preserves_other_values_and_encodes_one_percent():
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  dialog._fields = ['charge_by_time_target_soc', 'charge_by_time_target_time'];
  dialog._values = { charge_by_time_target_soc: 80, charge_by_time_target_time: '17:00', enabled: true };
  const inputs = { charge_by_time_target_soc: { value: '1' }, charge_by_time_target_time: { value: '17:00' } };
  dialog.querySelector = sel => inputs[sel.match(/name="(.*?)"/)[1]];
  const charge = dialog._changes();
  dialog._fields = ['max_grid_export_w', 'allow_grid_charge'];
  dialog._values = { max_grid_export_w: 5000, allow_grid_charge: true };
  inputs.max_grid_export_w = { value: '' };
  inputs.allow_grid_charge = { checked: false };
  console.log(JSON.stringify({ charge, grid: dialog._changes() }));
""")
    assert out["charge"] == {
        "patch": {"charge_by_time_target_soc": 0.01},
        "expected": {"charge_by_time_target_soc": 1},
    }
    assert out["grid"]["patch"] == {"max_grid_export_w": None, "allow_grid_charge": False}


def test_cost_neutral_supply_charge_uses_tariff_currency_without_conversion():
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  dialog._hass = {config: {currency: 'GBP'}};
  dialog._values = {daily_supply_charge: 1.23};
  dialog._fields = ['daily_supply_charge'];
  dialog.querySelector = () => ({value: '1.6662'});
  T.psApiCache.set('power_sync/optimization', {data: {success: true, currency: 'AUD'}});
  const tariff = dialog._fieldHtml('daily_supply_charge');
  T.psApiCache.clear();
  const unknown = dialog._fieldHtml('daily_supply_charge');
  console.log(JSON.stringify({tariff, unknown, patch: dialog._changes().patch}));
""")
    assert "Daily supply charge (AUD/day)" in out["tariff"]
    assert "major currency units/day" in out["unknown"]
    assert 'step="any"' in out["tariff"]
    assert out["patch"] == {"daily_supply_charge": 1.6662}
    for path in (FRONTEND.parent / "strings.json", FRONTEND.parent / "translations/en.json"):
        data = json.loads(path.read_text())
        assert data["config"]["step"]["covau_manual_tariff"]["data"]["supply_c_per_day"].endswith("(c/day)")


def test_cost_neutral_daily_target_accepts_four_decimal_places():
    out = _run_board(r"""
  const key = 'cost_neutral_daily_target';
  const dialog = new T.PsSettingsDialog();
  dialog._editor = T.PS_SETTING_EDITORS.cost_neutral;
  dialog._fields = [key];
  dialog._values = { [key]: 0.67 };
  const input = { value: '0.6745' };
  dialog.querySelector = () => input;
  const html = dialog._fieldHtml(key);
  const changed = dialog._changes();
  input.value = '';
  console.log(JSON.stringify({ html, changed, cleared: dialog._changes() }));
""")
    for attr in ('step="0.0001"', 'min="0"', 'max="20"'):
        assert attr in out["html"]
    assert "required" not in out["html"]
    assert out["changed"]["patch"] == {"cost_neutral_daily_target": 0.6745}
    assert out["cleared"]["patch"] == {"cost_neutral_daily_target": None}


def test_optimizer_car_fields_hide_only_when_both_inventories_are_known_empty():
    out = _run_board(r"""
  (async () => {
    const cases = {
      empty: [{success: true, vehicles: []}, {success: true, loadpoints: []}, false],
      saved: [{success: true, vehicles: []}, {success: true, loadpoints: []}, true],
      profile: [{success: true, vehicles: [{vehicle_id: 'shared_ev_profile_a'}]}, {success: true, loadpoints: []}, false],
      charger: [{success: true, vehicles: []}, {success: true, loadpoints: [{loadpoint_id: 'generic_ev'}]}, false],
      missing: [{success: true, vehicles: []}, null, false],
      unavailable: [{success: false, vehicles: []}, {success: true, loadpoints: []}, false],
      stale: [{success: true, vehicles: []}, {success: true, stale: true, loadpoints: []}, false],
    };
    const results = {};
    for (const [name, [vehicles, loadpoints, integration]] of Object.entries(cases)) {
      const dialog = new T.PsSettingsDialog();
      const calls = [];
      dialog._hass = {callApi: async (method, path) => {
        calls.push([method, path]);
        const data = path.endsWith('/vehicles') ? vehicles : loadpoints;
        if (!data) throw new Error('unavailable');
        return data;
      }};
      dialog._values = {allow_grid_charge: false, ev_integration: integration, use_historical_ev_data: false};
      const fields = Object.keys(dialog._values);
      const gated = await dialog._gateFields(fields);
      dialog._fields = gated.fields;
      dialog.querySelector = sel => ({checked: sel.includes('allow_grid_charge')});
      results[name] = { ...gated, patch: dialog._changes().patch, calls };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    calls = [["GET", "power_sync/ev/vehicles"], ["GET", "power_sync/ev/loadpoints/status"]]
    assert out["empty"] == {
        "fields": ["allow_grid_charge"], "hidden": True,
        "patch": {"allow_grid_charge": True}, "calls": calls,
    }
    assert out["saved"] == {
        "fields": ["allow_grid_charge", "ev_integration"], "hidden": True,
        "patch": {"allow_grid_charge": True, "ev_integration": False}, "calls": calls,
    }
    for key in ("profile", "charger", "missing", "unavailable", "stale"):
        assert out[key] == {
            "fields": ["allow_grid_charge", "ev_integration", "use_historical_ev_data"],
            "hidden": False, "patch": {"allow_grid_charge": True}, "calls": calls,
        }


def test_optimizer_card_uses_live_goals_and_serializes_standard_behind_pending_goal():
    out = _run_board(r"""
  (async () => {
    const Card = context.customElements.get('ps-optimizer-card');
    if (!Card) { console.log(JSON.stringify({active: false})); return; }
    const card = new Card(), en = {enabled: 'switch.enable', monitoring: 'switch.monitor',
      profitMax: 'switch.profit', costNeutral: 'switch.neutral', chargeByTime: 'switch.deadline'};
    const states = Object.fromEntries(Object.values(en).map(id => [id, {state: 'off'}]));
    let releaseFirst;
    const first = new Promise(resolve => { releaseFirst = resolve; });
    const calls = [];
    card._hass = {states, callService: async (domain, service, data) => {
      calls.push([domain, service, data.entity_id]);
      if (calls.length === 1) await first;
    }};
    card._config = {entities: en, rows: [
      {group: 'main', kind: 'switch', entity: en.enabled, label: 'Smart Optimization'},
      {group: 'main', kind: 'switch', entity: en.monitoring, label: 'Monitoring only'},
      {group: 'goal', kind: 'link', entity: en.costNeutral, label: 'Daily supply charge', editor: 'cost_neutral'},
      {group: 'goal', kind: 'switch', entity: en.chargeByTime, label: 'Charge by time'},
    ]};
    const data = {enabled: true, monitoring_mode: true, config: {profit_max_enabled: true,
      charge_by_time_target_soc: 80, charge_by_time_target_time: '14:00'},
      profit_max_solar_export: {capability: {reason: 'zero_export_site'}},
      cost_neutral: {reason: 'covered'}};
    card._api = () => data;
    card._render();
    const liveOff = card.innerHTML;
    states[en.enabled].state = 'on';
    states[en.costNeutral].state = 'on';
    card._render();
    const liveNeutral = card.innerHTML;
    data.cost_neutral = {reason: 'paused_for_away_mode', effective_mode: 'standard'};
    card._render();
    const awayNeutral = card.innerHTML;
    states[en.costNeutral].state = 'off';
    states[en.profitMax].state = 'unavailable';
    card._render();
    const cachedProfit = card.innerHTML;
    states[en.profitMax].state = 'off';
    const pick = id => card._onClick({target: {closest: q => q === 'button[data-goal]'
      ? {disabled: false, dataset: {goal: id}} : null}});
    const selecting = pick('profit');
    await Promise.resolve();
    const resetting = pick('standard'); // Both live switches still report off.
    const before = calls.slice();
    releaseFirst();
    await Promise.all([selecting, resetting]);
    console.log(JSON.stringify({active: true, liveOff, liveNeutral, awayNeutral, cachedProfit, before, calls}));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out["active"]
    assert 'aria-pressed="true" data-goal="standard"' in out["liveOff"]
    assert "Smart Optimization is off" in out["liveOff"]
    assert 'aria-pressed="true" data-goal="neutral"' in out["liveNeutral"]
    assert "Planned battery exports cover the rest of today’s costs." in out["liveNeutral"]
    assert "no battery commands" not in out["liveNeutral"].split('</p>', 1)[0]
    assert "Target: 80% by 14:00." in out["liveNeutral"]
    assert 'aria-pressed="true" data-goal="neutral"' in out["awayNeutral"]
    assert "Battery goal: Standard (Cost Neutral saved)." in out["awayNeutral"]
    assert "Cost Neutral is paused during Away Mode." in out["awayNeutral"]
    assert 'aria-pressed="true" data-goal="profit" disabled' in out["cachedProfit"]
    assert "maximum grid export is 0 kW" in out["cachedProfit"]
    assert out["before"] == [["homeassistant", "turn_on", "switch.profit"]]
    assert out["calls"] == [
        ["homeassistant", "turn_on", "switch.profit"],
        ["homeassistant", "turn_off", "switch.profit"],
        ["homeassistant", "turn_off", "switch.neutral"],
    ]


def test_ev_panel_smart_policy_edits_exact_logical_vehicle_and_weekday():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
        const copy = x => JSON.parse(JSON.stringify(x));
        let saved = {vehicle_id: a, display_name: 'A', priority: 'solar_only', max_grid_price_cents: 35,
          departure_times: {'1': '06:00'}, departure_max_grid_price_cents: {'0': 25, '1': 0},
          departure_priorities: {'1': 'time_critical'}, preserve_home_battery: false, consume_battery_level: 0,
          departure_preserve_home_battery: {}, departure_consume_battery_level: {}, settings_precondition_supported: true};
        const sibling = {vehicle_id: b, display_name: 'B', max_grid_price_cents: 25, settings_precondition_supported: true};
        const writes = [];
        panel._data = {status: {shared_loadpoint_active: true, shared_loadpoint_id: 'generic_ev'},
          autoSettings: {[a]: copy(saved), [b]: copy(sibling), generic_ev: {...saved, vehicle_id: 'generic_ev'}}};
        panel._hass = {config: {time_zone: 'Australia/Adelaide'}, callApi: async (method, path, payload) => {
          assert.equal(path, 'power_sync/ev/auto_schedule/settings');
          if (method === 'GET') return {success: true, settings: {[a]: copy(saved), [b]: copy(sibling)}};
          writes.push(copy(payload));
          assert.equal(payload.vehicle_id, a);
          const {expected_settings, ...patch} = copy(payload);
          for (const [key, value] of Object.entries(expected_settings)) assert.deepEqual(saved[key], value);
          saved = {...saved, ...patch};
          return {success: true, settings: copy(saved)};
        }};
        panel._loadData = async () => {};
        panel._scheduleRender = () => {};
        const day = panel._scheduledPolicyDay.bind(panel), now = new Date('2026-11-30T13:10:00Z'); // Monday 23:40 in HA
        panel._scheduledPolicyDay = vehicle => day(vehicle, now);
        function field(id, key, value, day, type = 'number') {
          return {dataset: {smartPolicy: id, ruleField: key, ruleDay: day}, type, value, validity: {},
            addEventListener(name, fn) {this[name] = fn;}, closest: () => null,
            edit(value) {this.value = value; this.input();}};
        }
        const defaultPrice = field(a, 'max_grid_price_cents', '35');
        const monday = field(a, 'max_grid_price_cents', '25', '0');
        const tuesday = field(a, 'max_grid_price_cents', '0', '1');
        const preserve = field(a, 'preserve_home_battery', '', '3', 'select-one');
        const other = field(b, 'max_grid_price_cents', '25');
        panel.shadowRoot.querySelectorAll = () => [defaultPrice, monday, tuesday, preserve, other];
        (async () => {
          const html = panel._smartScheduleCard();
          assert.match(html, /Next scheduled departure: Tuesday 06:00 \(Meet Deadline, 0 .*grid price limit\)/);
          assert.match(html, /Meet Deadline can exceed the price limit/);
          assert.match(html, /data-policy-save="shared_ev_profile_b"/);
          assert.doesNotMatch(html, /data-policy-save="generic_ev"/);
          assert.doesNotMatch(panel._smartPolicyHtml(b, sibling, 'B'), /Weekday overrides/);
          assert.deepEqual(copy(day({departure_times: {}}, new Date('2026-11-30T14:00:00Z'))), {day: 1, time: null});
          panel._bindSettingDrafts();
          defaultPrice.edit('0'); monday.edit(''); tuesday.edit('-2.125'); preserve.edit('false'); other.edit('40');
          saved.departure_max_grid_price_cents['4'] = 12;
          assert.equal(await panel._saveSmartPolicy(a, panel._smartSettings(a), 'A'), true);
          assert.deepEqual(writes[0], {vehicle_id: a, max_grid_price_cents: 0, departure_max_grid_price_cents: {'1': -2.125, '4': 12},
            departure_preserve_home_battery: {'3': false}, expected_settings: {max_grid_price_cents: 35,
              departure_max_grid_price_cents: {'0': 25, '1': 0, '4': 12}, departure_preserve_home_battery: {}}});
          assert.equal([...panel._settingDrafts.values()][0].scope, `policy:${b}`);
          assert.equal(sibling.max_grid_price_cents, 25);
          const success = panel._smartPolicyHtml(a, saved, 'A');
          assert.match(success, /role="status"[^>]*data-policy-feedback>Charging rules saved for A/);
          assert.doesNotMatch(panel._smartPolicyHtml(b, sibling, 'B'), /data-policy-feedback/);
          panel._data.autoSettings[a] = copy(saved);
          defaultPrice.value = '0'; preserve.value = 'false';
          panel._bindSettingDrafts();
          defaultPrice.edit('12'); saved.settings_precondition_supported = false;
          assert.equal(await panel._saveSmartPolicy(a, panel._smartSettings(a), 'A'), false);
          assert.equal(writes.length, 1);
          assert.match(panel._smartPolicyHtml(a, saved, 'A'), /role="alert"[^>]*data-policy-feedback>Update PowerSync/);
          // The conflict can be inherited from the latest default, not the
          // saved values displayed when the operator opened the editor.
          saved.settings_precondition_supported = true;
          saved.consume_battery_level = 30;
          preserve.edit('true');
          assert.equal(await panel._saveSmartPolicy(a, panel._smartSettings(a), 'A'), false);
          assert.equal(writes.length, 1);
          assert.match(panel._notice.message, /Thursday/);
          // Unrelated price changes must not become impossible on a profile
          // with a legacy conflict already stored on another day.
          preserve.edit('false'); saved.departure_preserve_home_battery['0'] = true;
          assert.equal(await panel._saveSmartPolicy(a, panel._smartSettings(a), 'A'), true);
          assert.equal(writes[1].max_grid_price_cents, 12);
          assert.equal(saved.departure_preserve_home_battery['0'], true);
          console.log(JSON.stringify({ok: true}));
        })().catch(err => {console.error(err); process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_vehicle_wide_source_saves_floor_and_departure_together():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
        const copy = x => JSON.parse(JSON.stringify(x));
        let saved = {vehicle_id: a, display_name: 'A', charge_from: 'cheapest', charge_source: 'cheapest',
          home_battery_floor: 0, grid_after_floor: false, max_grid_price_cents: 35, target_soc: 80,
          must_reach_by_departure: false, auto_apply_suggestions: false, departure_times: {'3':'07:00'},
          settings_precondition_supported: true};
        const writes = [];
        panel._data = {status: {shared_loadpoint_active: true, shared_loadpoint_id: 'generic_ev'},
          autoSettings: {[a]: copy(saved), [b]: {...saved, vehicle_id:b}, generic_ev:{...saved, vehicle_id:'generic_ev'}}};
        panel._hass = {callApi: async (method, path, payload) => {
          assert.equal(path, 'power_sync/ev/auto_schedule/settings');
          if (method === 'GET') return {success: true, settings: {[a]: copy(saved)}};
          writes.push(copy(payload));
          const {expected_settings, ...patch} = payload;
          for (const [key, value] of Object.entries(expected_settings)) assert.deepEqual(value, saved[key]);
          saved = {...saved, ...patch};
          return {success:true, settings:copy(saved)};
        }};
        panel._loadData = async () => {};
        panel._scheduleRender = () => {};
        const field = (id, key, value, type, day) => ({dataset:{smartInput:id, smartField:key, departureDay:day},
          type, value, validity:{}, checked:false, closest:()=>null, addEventListener(n, fn){this[n]=fn;},
          edit(v){this.value=v; this.input();}});
        const source=field(a,'charge_from','cheapest','select-one'), floor=field(a,'home_battery_floor','0','number');
        const price=field(a,'max_grid_price_cents','35','number'), departure=field(a,'departure_times','07:00','time','3');
        const sibling=field(b,'target_soc','80','number');
        const inputs=[source,floor,price,departure,sibling];
        panel.shadowRoot.querySelectorAll = selector => selector.includes('="'+a+'"') ? inputs.slice(0,4) : inputs;
        (async () => {
          const html=panel._smartScheduleCard();
          assert.match(html, /data-smart-save="shared_ev_profile_a"/);
          assert.doesNotMatch(html, /Weekday overrides|data-smart-save="generic_ev"/);
          panel._bindSettingDrafts();
          source.edit('solar_battery'); floor.edit('35'); departure.edit('08:30'); price.edit('9'); sibling.edit('70');
          saved.departure_times['6']='10:00';
          assert.equal(await panel._saveCanonicalSmartSchedule(a,'A'),true);
          assert.deepEqual(writes,[{vehicle_id:a,charge_from:'solar_battery',home_battery_floor:35,
            departure_times:{'3':'08:30','6':'10:00'},expected_settings:{charge_from:'cheapest',home_battery_floor:0,
              departure_times:{'3':'07:00','6':'10:00'}}}]);
          assert.equal(panel._settingDrafts.size,1);
          assert.equal([...panel._settingDrafts.values()][0].scope,`canonical:${b}`);
          console.log(JSON.stringify({ok:true}));
        })().catch(err=>{console.error(err);process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_trip_advice_submits_only_the_displayed_profile_and_choice():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
        const expected = {vehicle_id: a, auto_apply: false,
          suggestions: [{kind: 'departure_time', weekday: 0, suggested: '07:15'}],
          conflicts: [{weekday: 0, battery_only_target_soc: 65, target_soc: 80}]};
        panel._data = {autoStatus: {trip_suggestions: {entry_id: 'site-a', vehicles: {[a]: expected}}}};
        assert.match(panel._tripAdviceHtml(a), /Mon: leave at 07:15/);
        assert.match(panel._tripAdviceHtml(a), /Allow grid after the floor on Mon/);
        assert.equal(panel._tripAdviceHtml(b), '');
        const writes = [];
        panel._runCommand = (_key, route, payload) => writes.push([route, JSON.parse(JSON.stringify(payload))]);
        const makeEvent = dataset => ({dataset, addEventListener(name, fn) {this[name] = fn;}});
        const apply = makeEvent({tripCommand: 'apply'}), grid = makeEvent({tripCommand: 'allow_grid_after_floor'});
        grid.closest = () => ({dataset: {tripWeekday: '0'}});
        const toggle = makeEvent({});
        toggle.checked = true;
        panel.shadowRoot.querySelectorAll = () => [{dataset: {tripAdvice: a},
          querySelectorAll: () => [apply, grid], querySelector: () => toggle}];
        panel._bindTripAdvice();
        panel._data.autoStatus.trip_suggestions = {entry_id: 'site-b', vehicles: {[b]: {}}};
        apply.click(); grid.click(); toggle.change();
        assert.deepEqual(writes.map(x => x[0]), Array(3).fill('power_sync/ev/auto_schedule/settings'));
        const id = {entry_id: 'site-a', vehicle_id: a};
        assert.deepEqual(writes[0][1], {...id, expected_trip_suggestions: expected});
        assert.deepEqual(writes[1][1], {...id, expected_trip_suggestions: expected,
          trip_conflict_resolution: {action: 'allow_grid_after_floor', weekday: 0}});
        assert.deepEqual(writes[2][1], {...id, auto_apply_suggestions: true,
          expected_settings: {auto_apply_suggestions: false}});
        console.log(JSON.stringify({ok: true}));
        """
    )
    assert result == {"ok": True}


def test_ev_panel_charge_source_preset_is_one_guarded_policy():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const id = 'shared_ev_profile_a';
        const copy = x => JSON.parse(JSON.stringify(x));
        let saved = {vehicle_id: id, settings_precondition_supported: true, priority: 'cost_optimized',
          consume_battery_level: 0, preserve_home_battery: false, limit_grid_import: false,
          stop_at_battery_floor: true, departure_priorities: {'1': 'time_critical'},
          departure_limit_grid_import: {}, departure_consume_battery_level: {},
          departure_stop_at_battery_floor: {}, departure_preserve_home_battery: {},
          departure_times: {'1': '06:00'}, departure_max_grid_price_cents: {'1': 15}, target_soc: 80};
        const opened = copy(saved), posts = [];
        panel._loadData = async () => {};
        panel._scheduleRender = () => {};
        panel._hass = {callApi: async (method, path, payload) => {
          assert.equal(path, 'power_sync/ev/auto_schedule/settings');
          if (method === 'GET') return {success: true, settings: {[id]: copy(saved)}};
          posts.push(copy(payload));
          const {expected_settings, ...changes} = payload;
          for (const [key, value] of Object.entries(expected_settings)) assert.deepEqual(copy(value), saved[key]);
          saved = {...saved, ...copy(changes)};
          return {success: true, settings: copy(saved)};
        }};
        (async () => {
          assert.match(panel._chargeSourceHtml(id, opened), /Custom/);
          assert.match(panel._chargeSourceHtml(id, opened), /value="cheapest"[^>]*>Any source</);
          assert.equal(await panel._saveChargeSource(id, opened, 'solar_battery', 30.5), false);
          saved.departure_stop_at_battery_floor['4'] = false;
          assert.equal(await panel._saveChargeSource(id, opened, 'solar_battery', 30), false);
          assert.equal(posts.length, 0);
          assert.equal(await panel._saveChargeSource(id, copy(saved), 'solar_battery', 30), true);
          assert.equal(panel._chargeSource(saved), 'solar_battery');
          assert.equal(posts[0].expected_settings.stop_at_battery_floor, true);
          assert.deepEqual(saved.departure_stop_at_battery_floor, {});
          assert.equal(saved.departure_times['1'], '06:00');
          assert.equal(saved.departure_max_grid_price_cents['1'], 15);
          assert.equal(saved.target_soc, 80);
          console.log(JSON.stringify({ok: true}));
        })().catch(err => {console.error(err); process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_mode_controls_distinguish_tariffs_and_protection_choices():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const settings = {enabled: false, recovery_price_cents: 20, preserve_home_battery: true, no_grid_import: false};
        panel._config = {importPriceEntity: 'sensor.import', exportPriceEntity: 'sensor.export'};
        panel._data = {solarConfig: {enabled: false, max_export_price_cents: 12}, priceSettings: settings,
          scheduledSettings: {enabled: false, preserve_home_battery: false}};
        const writes = [];
        panel._hass = {states: {'sensor.import': {attributes: {minor_price_unit: 'import units/kWh'}},
          'sensor.export': {attributes: {minor_price_unit: 'export units/kWh'}}},
          callApi: async (method, _path, payload) => {
            if (method === 'POST') writes.push(payload);
            return {success: true, settings};
          }};
        panel._scheduleRender = () => {};
        const input = {type: 'checkbox', dataset: {setting: 'price:no_grid_import'}, checked: false,
          addEventListener(name, fn) {this[name] = fn;}};
        panel.shadowRoot.querySelectorAll = () => [input];
        (async () => {
          const html = panel._modeSectionsHtml();
          assert.match(html, /Skip when export credit is above \(export units\/kWh\)/);
          assert.match(html, /Recovery grid price at or below \(import units\/kWh\)/);
          assert.match(html, /data-setting="price:no_grid_import"/);
          assert.doesNotMatch(html, /data-setting="scheduled:no_grid_import"/);
          panel._dashboardSettingsAvailable = () => true;
          const board = panel._modeSectionsHtml();
          assert.match(board, /configure-solar/);
          assert.doesNotMatch(board, /data-setting="solar:max_export_price_cents"/);
          const lp = {loadpoint_id: 'shared_ev_profile_a', connected: true};
          assert.match(panel._controlsHtml([lp], lp, true, false), /Boost requests full-rate charging/);
          panel._bindSettingDrafts(); input.checked = true; input.input();
          assert.equal(await panel._saveMode('price'), false);
          assert.deepEqual(writes, []);
          assert.match(panel._notice.message, /not both/);
          console.log(JSON.stringify({ok: true}));
        })().catch(err => {console.error(err); process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_only_reports_acknowledged_commands():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
        const id = 'shared_ev_profile_a';
        const calls = [];
        panel._selectedLoadpoint = () => ({loadpoint_id: 'physical', vehicle_id: id});
        panel._scheduleRender = () => {};
        panel._loadData = async () => {};
        let reply;
        panel._hass = {callApi: async (_verb, path, payload) => {
          calls.push([path, JSON.parse(JSON.stringify(payload))]);
          return reply;
        }};
        (async () => {
          for (const response of [{}, null, {success: false, error: 'Choose the connected vehicle'},
              {success: true, data: {success: false, message: 'Controller refused'}}]) {
            reply = response;
            await panel._startPolicy();
            assert.equal(panel._notice.type, 'error');
            if (response?.error || response?.data?.message) assert.equal(panel._notice.message, response.error || response.data.message);
          }
          assert(calls.every(([path, payload]) => path.endsWith(`/${id}/command`) && payload.command === 'start_policy_charging'));
          calls.length = 0;
          let finish;
          reply = new Promise(done => {finish = done;});
          const stopping = panel._stopLoadpoint();
          const duplicate = panel._boostLoadpoint();
          assert.equal(calls.length, 1);
          finish({success: true, data: {message: 'Charging stopped'}});
          await Promise.all([stopping, duplicate]);
          assert.equal(panel._notice.message, 'Stop request accepted');
          assert(calls[0][0].endsWith(`/${id}/command`));
          assert.equal(calls[0][1].command, 'stop_charging');
          console.log(JSON.stringify({ok: true}));
        })().catch(err => {console.error(err); process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_confirms_partial_settings_for_the_exact_logical_profile():
    result = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
        const assert = require('node:assert/strict');
        context.CSS = {escape: x => x};
        vm.createContext(context);
        vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
        const Panel = vm.runInContext('PowerSyncEVPanel', context);
        const api = vm.runInContext('EV_PANEL_PATHS', context);
        const a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
        const copy = x => JSON.parse(JSON.stringify(x));
        const tick = () => new Promise(resolve => setImmediate(resolve));
        function setup(scenario) {
          const panel = new Panel(), writes = [];
          let price = {recovery_price_cents: 12.5, recovery_soc: 30, opportunity_price_cents: 3};
          let profile = {vehicle_id: a, enabled: false, target_soc: 80, departure_times: {'0': '07:00'}};
          if (scenario === 'guarded-race') profile.settings_precondition_supported = true;
          const sibling = {vehicle_id: b, enabled: false, target_soc: 65, departure_times: {'0': '08:00'}};
          let capacity = {vehicle_id: a, battery_capacity_kwh: 58, effective_battery_capacity_kwh: 58};
          const opened = copy(profile);
          panel._data = {priceSettings: copy(price), autoSettings: {[a]: copy(profile), [b]: copy(sibling)}, vehicleConfigs: [copy(capacity)]};
          panel._scheduleRender = () => {};
          panel._loadData = async () => {};
          function control(dataset, type, value, step) {
            return {dataset, type, value, step, validity: {}, listeners: {}, closest: () => null,
              addEventListener(name, fn) { this.listeners[name] = fn; },
              edit(next) { this.value = next; this.listeners.input(); }};
          }
          const cents = control({setting: 'price:recovery_price_cents'}, 'number', '12.5', 'any');
          const soc = control({setting: 'price:recovery_soc'}, 'number', '30', '1');
          const departure = control({departureTime: a, departureDay: '0'}, 'time', '07:00');
          const cap = control({capacityInput: a}, 'number', '58', 'any');
          panel.shadowRoot.querySelectorAll = selector => selector.startsWith('[data-setting^=') ? [cents, soc] : [cents, soc, departure, cap];
          panel.shadowRoot.querySelector = () => cap;
          panel._bindSettingDrafts();
          let resume;
          const pause = scenario === 'new-edit' ? new Promise(done => {resume = done;}) : null;
          panel._hass = {callApi: async (verb, path, payload) => {
            if (verb === 'GET') {
              if (path === api.price) return {success: true, settings: copy(scenario === 'stale' && writes.length ? panel._data.priceSettings : price)};
              if (path === api.autoSettings) return {success: true, settings: {[a]: copy(scenario === 'wrong-profile' ? sibling : profile), [b]: copy(sibling)}};
              if (path === api.vehicleConfig) return {success: true, configs: [copy(capacity)]};
            }
            assert.equal(verb, 'POST');
            writes.push(copy(payload));
            if (pause) await pause;
            if (path === api.price) {
              price = {...price, ...payload};
              return {success: true, settings: scenario === 'wrong-ack' ? {} : copy(price)};
            }
            assert.equal(payload.vehicle_id, a);
            if (path === api.autoSettings || path === api.autoToggle) {
              if (scenario === 'guarded-race' && writes.length === 1) {
                profile.departure_times['2'] = '11:00';
                if (payload.expected_settings?.departure_times) throw {body: {
                  success: false, code: 'settings_conflict', field: 'departure_times', error: 'Departure times changed',
                }};
              }
              const {expected_settings, ...updates} = payload;
              profile = {...profile, ...updates};
              return path === api.autoToggle ? {success: true, vehicle_id: a, enabled: profile.enabled} : {success: true, settings: copy(profile)};
            }
            assert.equal(path, api.vehicleConfig);
            capacity = {...capacity, ...payload, effective_battery_capacity_kwh: payload.battery_capacity_kwh ?? 60};
            return {success: true, config: {...capacity, vehicle_id: scenario === 'wrong-capacity-ack' ? b : a}};
          }};
          return {panel, cents, soc, departure, cap, writes, opened, sibling, price: () => price,
            profile: () => profile, capacity: () => capacity, resume};
        }
        (async () => {
          for (const scenario of ['ok','blank','fractional-soc','stale','wrong-ack','conflict','new-edit']) {
            const p = setup(scenario);
            if (scenario === 'fractional-soc') p.soc.edit('25.9');
            else p.cents.edit(scenario === 'blank' ? '' : '-2.125');
            p.price().opportunity_price_cents = 8;
            if (scenario === 'conflict') p.price().recovery_price_cents = 11;
            const save = p.panel._saveMode('price');
            if (p.resume) {
              await tick(); p.cents.edit('-3'); p.resume();
            }
            const confirmed = await save;
            assert.deepEqual(p.writes, ['blank', 'fractional-soc', 'conflict'].includes(scenario) ? [] : [{recovery_price_cents: -2.125}]);
            assert.equal(p.price().opportunity_price_cents, 8);
            assert.equal(confirmed, ['ok', 'new-edit'].includes(scenario), scenario);
            assert.equal(p.panel._settingDrafts.size, scenario === 'ok' ? 0 : 1);
            if (scenario === 'new-edit') {
              const [draft] = p.panel._settingDrafts.values();
              assert.equal(draft.value, '-3');
              assert.equal(draft.opened.recovery_price_cents, -2.125);
            }
          }
          const p = setup();
          p.departure.edit('06:30'); p.profile().departure_times['1'] = '10:00';
          assert.equal(await p.panel._saveDepartureTimes(a, false), true);
          assert.deepEqual(p.writes[0], {vehicle_id: a, departure_times: {'0': '06:30', '1': '10:00'}});
          assert.equal(await p.panel._writeSmartSettings(a, p.opened, {target_soc: 92}), true);
          assert.equal(await p.panel._toggleSmartSchedule(a, true, p.opened), true);
          assert.equal(p.sibling.target_soc, 65);
          const wrong = setup('wrong-profile');
          assert.equal(await wrong.panel._writeSmartSettings(a, wrong.opened, {target_soc: 91}), false);
          assert.deepEqual(wrong.writes, []);
          p.cap.edit('60.125');
          assert.equal(await p.panel._saveVehicleCapacity(a, false), true);
          assert.equal(p.capacity().battery_capacity_kwh, 60.125);
          assert.equal(await p.panel._saveVehicleCapacity(a, true, copy(p.capacity())), true);
          assert.equal(p.capacity().battery_capacity_kwh, null);
          const cap = setup('wrong-capacity-ack'); cap.cap.edit('61');
          assert.equal(await cap.panel._saveVehicleCapacity(a, false), false);
          assert.equal(cap.panel._settingDrafts.size, 1);
          const guarded = setup('guarded-race');
          guarded.departure.edit('06:30');
          guarded.profile().departure_times['1'] = '10:00';
          assert.equal(await guarded.panel._saveDepartureTimes(a, false), false);
          assert.deepEqual(guarded.writes[0].expected_settings, {departure_times: {'0': '07:00', '1': '10:00'}});
          assert.equal(guarded.panel._notice.message, 'Departure times changed');
          assert.equal(guarded.panel._settingDrafts.size, 1);
          assert.equal(await guarded.panel._saveDepartureTimes(a, false), true);
          assert.deepEqual(copy(guarded.profile().departure_times), {'0': '06:30', '1': '10:00', '2': '11:00'});
          assert.equal(await guarded.panel._toggleSmartSchedule(a, true, guarded.opened), true);
          assert.deepEqual(guarded.writes[2].expected_settings, {enabled: false});
          console.log(JSON.stringify({ok: true}));
        })().catch(err => {console.error(err); process.exit(1);});
        """
    )
    assert result == {"ok": True}


def test_ev_panel_restores_unsaved_logical_profile_edit_on_rerender():
    out = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');" + BROWSER_STUBS
        + "vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const Panel = vm.runInContext('PowerSyncEVPanel', context), panel = new Panel();
  const a = 'shared_ev_profile_a', b = 'shared_ev_profile_b';
  panel.getBoundingClientRect = () => ({width: 720});
  const input = (id, value) => ({ dataset: { targetInput: id }, value, validity: {},
    addEventListener(name, callback) { this[name] = callback; }, closest() { return null; },
    focus() { this.focused = true; } });
  panel._data = {autoStatus: {settings: {[a]: {target_soc: 80}, [b]: {target_soc: 65}}}};
  const first = input(a, '80');
  panel.shadowRoot.querySelectorAll = () => [first];
  panel._attachEvents = panel._syncDelayTimerTick = () => {};
  panel._render();
  first.value = '91';
  first.input?.();
  panel.shadowRoot.activeElement = first;
  panel._data = {autoStatus: {settings: {[a]: {target_soc: 82}, [b]: {target_soc: 65}}}};
  const nextA = input(a, '82'), nextB = input(b, '65');
  panel.shadowRoot.querySelectorAll = () => [nextA, nextB];
  panel._render();
  const draft = panel._settingDrafts?.get(nextA._evFieldKey);
  console.log(JSON.stringify({a: nextA.value, b: nextB.value, focused: nextA.focused ?? false,
     opened: draft?.opened?.target_soc ?? null}));
"""
    )
    assert out == {"a": "91", "b": "65", "focused": True, "opened": 80}


def test_solar_editor_accepts_fractional_tariffs_and_only_saves_edits():
    out = _run_board(r"""
  const dialog = new T.PsSettingsDialog();
  const keys = ['surplus_calculation', 'max_export_price_cents', 'household_buffer_kw'];
  dialog._fields = T.PS_SETTING_EDITORS.solar.fields.filter(key => keys.includes(key));
  dialog._tariffUnit = 'p/kWh';
  dialog._values = { surplus_calculation: 'grid_based', max_export_price_cents: 15, household_buffer_kw: 0.5 };
  const inputs = { surplus_calculation: 'direct', max_export_price_cents: '14.25', household_buffer_kw: '0.5' };
  dialog.querySelector = sel => ({ value: inputs[sel.match(/name="(.*?)"/)[1]] });
  const fields = Object.fromEntries(dialog._fields.map(key => [key, dialog._fieldHtml(key)]));
  console.log(JSON.stringify({ fields, patch: dialog._changes().patch }));
""")
    assert "p/kWh" in out["fields"]["max_export_price_cents"]
    assert 'step="any"' in out["fields"]["max_export_price_cents"]
    assert '<option value="direct"' in out["fields"]["surplus_calculation"]
    assert out["patch"] == {"surplus_calculation": "direct", "max_export_price_cents": 14.25}


def test_settings_save_requires_successful_write_and_matching_readback():
    out = _run_board(r"""
  (async () => {
    const results = {};
    for (const mode of ['success', 'rejected', 'stale', 'offline']) {
      const dialog = new T.PsSettingsDialog();
      const calls = [], busy = [], errors = [];
      let closed = false;
      dialog._editor = T.PS_SETTING_EDITORS.charge_by_time;
      dialog.isConnected = true;
      dialog._dialog = { close: () => { closed = true; } };
      dialog.querySelector = sel => sel === 'form' ? { reportValidity: () => true } : {};
      dialog._changes = () => ({ patch: { charge_by_time_target_soc: 0.01 }, expected: { charge_by_time_target_soc: 1 } });
      dialog._busy = value => { dialog._saving = value; busy.push(value); };
      dialog._error = message => errors.push(message);
      dialog._hass = { callApi: async (method, path, data) => {
        calls.push({ method, path, data });
        if (mode === 'offline') throw Error('Connection lost');
        if (method === 'POST') return mode === 'rejected' ? { success: false, error: 'Access denied' } : { success: true };
        return { success: true, config: { charge_by_time_target_soc: mode === 'stale' ? 80 : 1 } };
      } };
      await dialog._save();
      results[mode] = { calls, busy, errors, closed };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out["success"]["closed"] is True
    assert out["success"]["errors"] == []
    assert [c["method"] for c in out["success"]["calls"]] == ["POST", "GET"]
    assert out["success"]["calls"][0]["data"] == {"charge_by_time_target_soc": 0.01}
    for mode in ("rejected", "stale", "offline"):
        assert out[mode]["closed"] is False
        assert out[mode]["errors"]
        assert out[mode]["busy"] == [True, False]
    assert len(out["rejected"]["calls"]) == 1


def test_optimizer_price_controls_pass_minor_currency_units_to_existing_endpoint():
    out = _run_board(r"""
      const dialog = new T.PsSettingsDialog();
      dialog._fields = T.PS_SETTING_EDITORS.optimizer.fields.filter(key => key.endsWith('_price'));
      dialog._values = {max_grid_charge_price: 18, min_export_price: 5};
      dialog._tariffUnit = 'p/kWh';
      dialog.querySelector = sel => ({value: sel.includes('max_grid_charge_price') ? '150' : '7.5'});
      console.log(JSON.stringify({path: T.PS_SETTING_EDITORS.optimizer.path, patch: dialog._changes().patch,
        fields: dialog._fields}));
    """)
    assert out == {"path": "power_sync/optimization/settings",
                   "patch": {"max_grid_charge_price": 150, "min_export_price": 7.5},
                   "fields": ["max_grid_charge_price", "min_export_price"]}


def test_dashboard_settings_render_server_groups_and_keep_older_fields():
    out = _run_board(r"""
      const grouped = vm.runInContext('psGroupedSettingFields', context);
      const fields = ['allow_grid_charge', 'backup_reserve', 'unmapped'];
      const render = key => `<input name="${key}">`;
      const schema = {groups: [{key: 'reserve', title: 'Reserve <controls>'}, {key: 'grid', title: 'Grid'}],
        fields: {allow_grid_charge: {group: 'grid'}, backup_reserve: {group: 'reserve'}}};
      console.log(JSON.stringify({html: grouped(fields, schema, render), legacy: grouped(fields, null, render)}));
    """)
    assert 'Reserve &lt;controls&gt;' in out['html']
    assert out['html'].index('backup_reserve') < out['html'].index('allow_grid_charge') < out['html'].index('unmapped')
    assert out['legacy'] == '<input name="allow_grid_charge"><input name="backup_reserve"><input name="unmapped">'


@pytest.mark.parametrize("modern", [False, True])
def test_settings_save_accepts_unset_grid_import_limit(modern):
    key = "max_grid_import_limit_w" if modern else "max_grid_import_w"
    out = _run_board(f"const key = {json.dumps(key)};\n" + r"""
  (async () => {
    const results = {};
    for (const [name, before, typed, after] of [
      ['untouched', null, null, null], ['clear', 7000, '', null],
      ['stale', 7000, '0', 7000], ['set', null, '7000', 7000],
      ['zero', 7000, '0', key === 'max_grid_import_w' ? null : 0],
    ]) {
      const dialog = new T.PsSettingsDialog();
      const posts = [], errors = [], nodes = {};
      let closed = false, importLimit = before, blocked = false;
      dialog.isConnected = true;
      dialog._busy = () => {};
      dialog._error = message => errors.push(message);
      dialog.querySelectorAll = () => [];
      dialog.querySelector = sel => {
        const field = sel.match(/name="(.*?)"/)?.[1];
        if (field === 'block_battery_export') return { checked: true };
        if (field) return { value: typed ?? nodes['[data-body]'].innerHTML.match(new RegExp(`name="${key}"[^>]*value="(.*?)"`))[1] };
        return nodes[sel] ||= {
          addEventListener() {}, removeAttribute() {}, showModal() {},
          close() { closed = true; }, reportValidity: () => true,
        };
      };
      const hass = { callApi: async (method, path, data) => {
        if (method === 'POST') { posts.push(data); blocked = true; importLimit = after; return { success: true }; }
        return { success: true, block_battery_export: blocked,
          config: { max_grid_import_w: importLimit, [key]: importLimit },
          settings_schema: {fields: {max_grid_import_w: {}, [key]: {}, block_battery_export: {}}} };
      } };
      await dialog.open(hass, { editor: 'optimizer', label: 'Smart Optimization' }, { closest: () => ({}) });
      const required = new RegExp(`name="${key}"[^>]*required`).test(nodes['[data-body]'].innerHTML);
      await dialog._save();
      results[name] = { posts, errors, closed, required };
    }
    console.log(JSON.stringify(results));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out["untouched"] == {"posts": [{"block_battery_export": True}], "errors": [],
                               "closed": True, "required": False}
    assert out["clear"]["posts"] == [{key: None if modern else 0, "block_battery_export": True}]
    assert out["clear"]["closed"] is True
    assert out["set"]["posts"][0][key] == 7000
    assert out["set"]["closed"] is True
    assert out["stale"]["closed"] is False
    assert "could not be confirmed" in out["stale"]["errors"][0]
    assert out["zero"]["posts"] == [{key: 0, "block_battery_export": True}]
    assert out["zero"]["closed"] is True


def test_settings_toggle_keeps_entity_index_when_an_earlier_row_is_missing():
    out = _run_board(r"""
  const card = new T.PsSettingsCard();
  card._config = { rows: [
    { kind: 'switch', entity: 'switch.missing', label: 'Missing' },
    { kind: 'switch', entity: 'switch.charge', label: 'Charge by time', editor: 'charge_by_time' },
  ] };
  card._hass = { states: { 'switch.charge': { state: 'on' } } };
  card._render();
  const calls = [];
  card._call = (...args) => calls.push(args);
  const btn = { dataset: { i: '1' }, getAttribute: () => 'true', setAttribute() {} };
  card._onClick({ target: { closest: sel => sel === 'button[data-i]' ? btn : null } });
  console.log(JSON.stringify({ html: card.innerHTML, calls }));
""")
    assert 'data-editor="1"' in out["html"]
    assert 'aria-haspopup="dialog"' in out["html"]
    assert out["calls"] == [["homeassistant", "turn_off", {"entity_id": "switch.charge"}]]


def test_solar_configuration_stays_in_existing_ev_mode_without_changing_session_policy():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + "vm.createContext(context);"
        + f"vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const Panel = vm.runInContext('PowerSyncEVPanel', context);
  const panel = new Panel();
  panel.getRootNode = () => ({ host: { localName: 'power-sync-board' } });
  panel._data = { solarConfig: { enabled: false, household_buffer_kw: 0.5 }, priceSettings: {}, scheduledSettings: {}, autoStatus: { settings: {} } };
  const dashboard = panel._modeSectionsHtml();
  let event;
  panel.dispatchEvent = value => { event = value; };
  const opener = {};
  panel._config = { exportPriceEntity: 'sensor.export_price' };
  panel._hass = { config: { currency: 'AUD' }, states: { 'sensor.export_price': { attributes: { currency: 'GBP', minor_price_unit: 'p/kWh' } } } };
  panel._openSolarSettings(opener);
  const calls = [];
  panel._selectedLoadpoint = () => ({ loadpoint_id: 'car' });
  panel._runCommand = (...args) => calls.push(args);
  panel._startPolicy();
  panel.getRootNode = () => ({ host: { localName: 'classic-layout' } });
  const classic = panel._modeSectionsHtml();
  console.log(JSON.stringify({ dashboard, classic, event, calls }));
"""
    )
    out = _run(script)
    assert 'data-action="configure-solar"' in out["dashboard"]
    assert 'data-setting="solar:enabled"' in out["dashboard"]
    assert 'data-setting="solar:household_buffer_kw"' not in out["dashboard"]
    assert 'data-setting="solar:household_buffer_kw"' in out["classic"]
    assert out["event"]["type"] == "ps-settings-open"
    assert out["event"]["detail"]["row"]["editor"] == "solar"
    assert out["event"]["detail"]["row"]["tariffUnit"] == "p/kWh"
    assert out["event"]["composed"] is True
    assert len(out["calls"]) == 1
    assert out["calls"][0][2]["command"] == "start_policy_charging"
    assert out["calls"][0][2]["policy"] == "solar_only"


def test_plan_separates_solar_charge_from_paid_grid_share_with_private_site_export_price():
    """Ticket 133: natural solar at 8am must not become paid grid charging.

    Keep the private Amber/site tariff and selected-EV panel unchanged.
    """
    out = _run_board(r"""
  const start = Math.ceil(Date.now() / 3600000) * 3600000;
  const ts = Array.from({ length: 6 }, (_, i) => new Date(start + i * 1800000).toISOString());
  const data = {
    enabled: true, current_action: 'self_consumption',
    next_actions: [{ action: 'charge', timestamp: ts[2] }],
    schedule: {
      timestamps: ts, soc: [0.4, 0.45, 0.5, 0.55, 0.6, 0.5],
      charge_w: [4000, 4000, 6000, 6000, 0, 0],
      discharge_w: [0, 0, 0, 0, 10000, 10000],
      battery_consume_w: [0, 0, 0, 0, 0, 0],
      battery_export_w: [0, 0, 0, 0, 10000, 10000],
      grid_import_w: [0, 0, 2000, 2000, 0, 0],
      import_price: Array(6).fill(0.4), export_price: Array(6).fill(0.1),
    },
  };
  const card = new T.PsPlanCard();
  card._hass = { states: {}, locale: { time_format: '24' }, config: { currency: 'AUD' } };
  card._config = { entities: {} };
  card._api = () => data;
  card._loadHistory = () => {};
  card.querySelector = () => ({ addEventListener() {} });
  card._render();
  const { rows, interval } = T.psSchedule(data);
  console.log(JSON.stringify({
    acts: rows.map(r => r.act), html: card.innerHTML,
    firstBand: card._model.act(card._model.plan[0].h + 0.01),
    solar: T.psWindows(rows, interval, 'solar', start).map(w => (w.end - w.start) / 60000),
  }));
""")
    assert out["acts"] == ["solar", "solar", "charge", "charge", "export", "export"]
    assert out["solar"] == [60]
    assert out["firstBand"] == "solar"
    windows = out["html"].split('<div class="win">')[1:]
    assert len(windows) == 3
    assert "Solar charge" in windows[0] and "4.0 kWh" in windows[0]
    assert "A$0.00" in windows[0] and "40.0 c avg" not in windows[0]
    assert "6.0 kWh" in windows[1] and "2.0 kWh from grid" in windows[1]
    assert "A$0.80" in windows[1]
    assert "10.0 kWh" in windows[2] and "A$1.00" in windows[2]
    assert "10.0 c avg" in windows[2]


def test_plan_labels_monitoring_as_planned_on_native_and_classic_cards():
    native = _run_board(r"""
  const state = {state: 'on'};
  const data = {enabled: true, monitoring_mode: false, current_action: 'charge',
    planned_current_action: 'export', next_action: 'charge',
    schedule: {timestamps: [new Date().toISOString()], soc: [0.55], charge_w: [0]}};
  data.next_action_time = new Date(Date.now() + 900000).toISOString();
  const card = new T.PsPlanCard();
  card._hass = {states: {'switch.monitor': state}, locale: {time_format: '24'}, config: {currency: 'AUD'}};
  card._config = {entities: {monitoring: 'switch.monitor'}};
  card._api = () => data;
  card._loadHistory = () => {};
  card.querySelector = () => ({ addEventListener() {} });
  card._render();
  const monitor = card.innerHTML;
  const initialSignature = card._signature();
  state.state = 'off';
  const changedSignature = card._signature();
  data.monitoring_mode = true;
  data.command_failure = {command: 'force_discharge', reason: 'network_envelope', message: 'PRIVATE_DETAIL'};
  card._render();
  console.log(JSON.stringify({monitor, active: card.innerHTML, rerenders: initialSignature !== changedSignature}));
""")
    assert "<span>Optimiser</span><b>Monitoring only</b>" in native["monitor"]
    assert "<span>Planned now</span><b>Export" in native["monitor"]
    assert "<span>Next planned</span>" in native["monitor"]
    assert "<span>Current control</span>" not in native["monitor"]
    assert "<span>Current control</span><b>Charge" in native["active"]
    assert native["rerenders"]
    assert "<span>Export blocked</span><b>Network export limit</b>" in native["active"]
    assert "PRIVATE_DETAIL" not in native["active"]

    classic = _run(
        "const fs = require('node:fs'); const vm = require('node:vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
  const build = vm.runInContext('_optimizerStatus', context);
  const status = build(key => 'sensor.' + key, false, false, 'switch.monitor').cards[0];
  const states = {'switch.monitor': {state: 'on'}, 'sensor.optimization_status': {state: 'charge', attributes: {power_w: 3000}}};
  const label = new Function('states', status.label.slice(3, -3));
  const monitoring = label(states);
  states['switch.monitor'].state = 'off';
  const active = label(states);
  states['switch.monitor'].state = 'on';
  const Card = vm.runInContext('PowerSyncOptimizationPlan', context);
  const card = new Card();
  card._config = {monitoringEntity: 'switch.monitor'};
  card._hass = {states};
  const chips = card._renderChips({raw: {enabled: true, monitoring_mode: false,
    current_action: 'charge', planned_current_action: 'export'}}, {});
  console.log(JSON.stringify({monitoring, active, triggers: status.triggers_update || [], chips}));
"""
    )
    assert classic["monitoring"] == "Monitoring only — plan: Charge @ 3.0 kW"
    assert classic["active"] == "Charge @ 3.0 kW"
    assert "switch.monitor" in classic["triggers"]
    assert "<span>Optimiser:</span><span>Monitoring only</span>" in classic["chips"]
    assert "<span>Planned now:</span><span>Exporting</span>" in classic["chips"]


def test_plan_strip_prefers_effective_command_over_power():
    result = _run_board(r"""
  const timestamps = Array.from({length: 6}, (_, i) => new Date(Date.now() + i * 300000).toISOString());
  const legacy = {
    timestamps, charge_w: [0, 3000, 0, 4500, 0, 4000], discharge_w: [0, 0, 0, 0, 3500, 0],
    battery_consume_w: [0, 0, 0, 0, 0, 0], battery_export_w: [0, 0, 0, 0, 3500, 0],
    grid_import_w: [0, 0, 0, 4500, 0, null],
  };
  const action = ['self_consumption', 'self_consumption', 'idle', 'charge', 'discharge', null];
  const labels = schedule => T.psSchedule({schedule}).rows.map(row => row.act);
  console.log(JSON.stringify({effective: labels({...legacy, action}), legacy: labels(legacy), partial: labels({...legacy, action: action.slice(1)})}));
""")
    assert result["effective"] == ["self", "solar", "hold", "charge", "export", "charge"]
    assert result["legacy"] == result["partial"] == ["hold", "solar", "hold", "charge", "export", "charge"]


def test_plan_missing_source_and_value_arrays_keep_legacy_meaning():
    out = _run_board(r"""
  const t = Date.now();
  const base = { timestamps: [new Date(t).toISOString()], charge_w: [4000], export_price: [0.1] };
  const cases = [undefined, [null], [''], ['bad'], [0], [2000], [25]];
  const rows = cases.map(grid_import_w => T.psSchedule({ schedule: { ...base, grid_import_w } }).rows[0]);
  console.log(JSON.stringify({ acts: rows.map(r => r.act), values: rows.map(r => r.exp) }));
""")
    assert out["acts"] == ["charge", "charge", "charge", "charge", "solar", "charge", "charge"]
    assert out["values"] == [10] * 7


def test_solar_windows_do_not_merge_across_grid_charging():
    out = _run_board(r"""
  const rows = [0, 1, 2].map(i => ({ t: i * 1800000, act: i === 1 ? 'charge' : 'solar' }));
  console.log(JSON.stringify({ windows: T.psWindows(rows, 30, 'solar', 0).map(w => [w.start, w.end]) }));
""")
    assert out["windows"] == [[0, 1800000], [3600000, 5400000]]


def test_battery_cards_identify_command_source_without_inferring_from_optimizer():
    out = _run_board(r"""
  const samples = [];
  for (const mode of ['force_charge', 'force_discharge']) {
    for (const source of ['optimizer', 'user', 'manual', 'automation', 'aemo_spike', 'unknown', null, 'future_controller']) {
      for (const enabled of [true, false]) {
        const attributes = {command_status: 'accepted', remaining_minutes: 129};
        if (source !== null) attributes.control_source = source;
        const hass = {states: {'sensor.mode': {state: mode, attributes}}, locale: {}, config: {}};
        const data = {enabled, monitoring_mode: false, current_action: mode === 'force_charge' ? 'charge' : 'export'};
        const cards = [new T.PsNowCard(), new T.PsControlsCard()];
        for (const card of cards) {
          card._config = {entities: {mode: 'sensor.mode'}};
          card._hass = hass;
          card._api = () => data;
          card._render();
        }
        samples.push({mode, source, enabled, now: cards[0].innerHTML, controls: cards[1].innerHTML});
      }
    }
  }
  console.log(JSON.stringify({samples}));
""")
    origins = {
        "optimizer": ("Optimiser control", "by the optimiser"),
        "user": ("Manual override", "manually"),
        "manual": ("Manual override", "manually"),
        "automation": ("Automation control", "by an automation"),
        "aemo_spike": ("Price spike control", "by the price spike automation"),
    }
    for sample in out["samples"]:
        label, attribution = origins.get(
            sample["source"], ("Battery control active", "")
        )
        request = "Charge" if sample["mode"] == "force_charge" else "Discharge"
        message = f"{request} requested{f' {attribution}' if attribution else ''}."
        for card in ("now", "controls"):
            html = sample[card]
            assert label in html, sample
            assert message in html, sample
            assert "on your command" not in html, sample
            assert ("Manual override" in html) == (
                sample["source"] in ("user", "manual")
            ), sample
        assert "2 h 9 min left." in sample["controls"]
        assert "Returns to normal in" not in sample["now"]


def test_battery_card_source_changes_refresh_without_a_mode_change():
    out = _run_board(r"""
  const samples = [];
  for (const Card of [T.PsNowCard, T.PsControlsCard]) {
    const card = new Card();
    card._config = {entities: {mode: 'sensor.mode'}};
    card._api = () => null;
    const versions = [];
    for (const [index, source] of ['optimizer', 'user', null].entries()) {
      const attributes = {remaining_minutes: 15};
      if (source !== null) attributes.control_source = source;
      card._hass = {states: {'sensor.mode': {state: 'force_discharge', attributes, last_updated: String(index)}}, locale: {}, config: {}};
      card._render();
      versions.push({signature: card._signature(), html: card.innerHTML});
    }
    samples.push(versions);
  }
  console.log(JSON.stringify({samples}));
""")
    for versions in out["samples"]:
        assert len({v["signature"] for v in versions}) == 3
        for version, label in zip(
            versions, ("Optimiser control", "Manual override", "Battery control active")
        ):
            assert label in version["html"]

def test_custom_duration_plus_moves_one_minute():
    out = _run_board(r"""
  const card = new T.PsControlsCard(), calls = [];
  card.config = {entities: {customDischarge: 'number.custom', dischargeDuration: 'select.duration'}};
  card.hass = {states: {
    'number.custom': {state: '1', attributes: {min: 1, max: 1440, step: 1}},
    'select.duration': {state: 'Custom', attributes: {options: ['30', 'Custom']}},
  }, callService: async (domain, service, data) => calls.push(data)};
  card._onClick({target: {closest: sel => sel === 'button[data-step]' ? {dataset: {step: 'custom', d: '1'}} : null}});
  setTimeout(() => console.log(JSON.stringify({calls})), 0);
""")
    assert out["calls"] == [{"entity_id": "number.custom", "value": 2}]


def test_custom_editor_applies_to_charge_discharge_but_not_hold_and_clears_confirmation():
    out = _run_board(r"""
  const calls = [], card = new T.PsControlsCard();
  card.config = {entities: {chargeDuration: 'select.charge', dischargeDuration: 'select.discharge', customDischarge: 'number.custom', forcePower: 'number.power'}};
  card.hass = {states: {'select.charge': {state: '30', attributes: {options: ['30']}},
    'select.discharge': {state: '30', attributes: {options: ['30', 'Custom']}},
    'number.custom': {state: '1'}, 'number.power': {state: '2', attributes: {step: .05}}},
    config: {time_zone: 'Australia/Brisbane'}, callService: async (domain, service, data) => { if (domain === 'power_sync') calls.push([service, data]); }};
  const click = (selector, dataset) => card._onClick({target: {closest: sel => sel === selector ? {dataset} : null}});
  const press = kind => click('button[data-kind]', {kind});
  click('[data-custom-toggle]', {});
  card._onTimingInput({target: {dataset: {timingInput: 'hours'}, value: '1'}});
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: '17'}});
  press('charge');
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: '18'}});
  press('charge');
  const beforeConfirm = calls.length;
  press('charge'); press('discharge'); press('discharge'); press('hold'); press('hold');
  card._onTimingInput({target: {dataset: {timingInput: 'minutes'}, value: ''}});
  press('charge'); press('charge');
  const invalidCalls = calls.length;
  click('button[data-min]', {min: '30'}); press('charge'); press('charge');
  setTimeout(() => console.log(JSON.stringify({calls, beforeConfirm, invalidCalls})), 0);
""")
    assert out["beforeConfirm"] == 0
    assert out["invalidCalls"] == 3
    assert out["calls"] == [
        ["force_charge", {"duration": "78", "power_w": 2000}],
        ["force_discharge", {"duration": "78", "power_w": 2000}],
        ["hold_battery_soc", {"duration": "30"}],
        ["force_charge", {"duration": "30", "power_w": 2000}],
    ]


def test_until_preview_matches_ha_timezone_instead_of_browser_timezone():
    out = _run_board(r"""
  const sample = (zone, now, until) => T.psUntilPreview(until, zone, Date.parse(now));
  console.log(JSON.stringify({
    today: sample('Australia/Brisbane', '2026-10-31T08:00:20Z', '18:30'),
    tomorrow: sample('Australia/Brisbane', '2026-10-31T13:50:00Z', '00:10'),
    equal: sample('Australia/Brisbane', '2026-10-31T08:30:00Z', '18:30'),
    fold: sample('America/New_York', '2026-11-01T05:45:00Z', '01:30'),
    gap: sample('America/New_York', '2026-03-08T07:00:00Z', '02:30'),
    long: sample('America/New_York', '2026-11-01T04:00:00Z', '00:00'),
    invalid: sample('Australia/Brisbane', '2026-10-31T08:00:00Z', '24:00'),
    nozone: sample(null, '2026-10-31T08:00:00Z', '18:30'),
  }));
""")
    assert out["today"]["minutes"] == 30
    assert "today" in out["today"]["label"]
    assert out["tomorrow"]["minutes"] == 20
    assert "tomorrow" in out["tomorrow"]["label"]
    assert out["equal"]["minutes"] == 1440
    assert out["fold"]["minutes"] == 45
    assert out["gap"]["minutes"] == 1410
    assert all("error" in out[key] for key in ("long", "invalid", "nozone"))


def test_until_sends_clock_time_only_and_power_changes_rearm_confirmation():
    out = _run_board(r"""
  const calls = [], card = new T.PsControlsCard();
  card.config = {entities: {forcePower: 'number.power', dischargeDuration: 'select.discharge', customDischarge: 'number.custom'}};
  card.hass = {states: {'number.power': {state: '1'}, 'number.custom': {state: '77'},
    'select.discharge': {state: 'Custom', attributes: {options: ['30', 'Custom']}}}, config: {time_zone: 'Australia/Brisbane'},
    callService: async (domain, service, data) => calls.push([service, data])};
  card._customEnabled = true; card._timingMode = 'until'; card._until = '18:30';
  const press = kind => card._onClick({target: {closest: sel => sel === 'button[data-kind]' ? {dataset: {kind}} : null}});
  press('charge');
  card.hass.states['number.power'].state = '2';
  press('charge');
  const beforeConfirm = calls.length;
  press('charge'); press('discharge'); press('discharge');
  setTimeout(() => console.log(JSON.stringify({calls, beforeConfirm})), 0);
""")
    assert out["beforeConfirm"] == 0
    assert out["calls"] == [
        ["force_charge", {"until": "18:30", "power_w": 2000}],
        ["force_discharge", {"until": "18:30", "power_w": 2000}],
    ]


def test_classic_controls_keep_custom_charge_duration_and_finish_time_entry():
    script = (
        "const fs = require('fs'); const vm = require('vm');" + BROWSER_STUBS
        + f"vm.createContext(context); vm.runInContext(fs.readFileSync({json.dumps(str(STRATEGY_PATH))}, 'utf8'), context);"
        + r"""
  const states = {
    'number.power_sync_force_discharge_custom_duration': {state: '77'},
    'select.power_sync_force_discharge_duration': {state: 'Custom'},
    'select.power_sync_force_charge_duration': {state: '30'},
  };
  context.hass = {states};
  const controls = vm.runInContext('_batteryControls(hass)', context);
  const cards = controls.cards.flatMap(c => c.cards || [c]);
  const charge = cards.find(c => c.tap_action?.service === 'power_sync.force_charge');
  const duration = new Function('states', charge.tap_action.data.duration.slice(3, -3))(states);
  console.log(JSON.stringify({duration, until: cards.some(c => c.type === 'custom:power-sync-until-controls'),
    editable: cards.some(c => c.type === 'entities' && c.entities?.some(e => e.entity === 'number.power_sync_force_discharge_custom_duration'))}));
"""
    )
    out = _run(script)
    assert out == {"duration": "77", "until": True, "editable": True}


def test_generated_plan_uses_measured_solar_history():
    entities = _run_strategy(board_missing=False)["plan"]
    out = _run_board("const entities = " + json.dumps(entities) + r""";
  (async () => {
    const card = new T.PsPlanCard();
    const base = Date.now() - 3600000;
    const step = 300000;
    const solarId = 'sensor.power_sync_solar_power';
    const values = { [entities.battery]: [-2, -2, -2], [entities.grid]: [0, 1.5, 0],
      [solarId]: [3, 3, 'unavailable'] };
    let requested;
    card._config = { entities };
    card._hass = {
      states: Object.fromEntries(Object.keys(values).map(id => [id, {attributes: {unit_of_measurement: 'kW'}}])),
      callApi: async (_, path) => {
        requested = new URLSearchParams(path.split('?')[1]).get('filter_entity_id').split(',');
        return requested.filter(id => values[id]).map(id => values[id].map((state, i) => ({
          entity_id: id, state: String(state), last_changed: new Date(base + step * i).toISOString(),
        })));
      },
    };
    await new Promise(resolve => { card._invalidate = resolve; card._loadHistory(); });
    const model = card._buildModel({schedule: {}});
    const now = new Date();
    const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    const actions = [0, 1, 2].map(i => model.act((base + step * i + 60000 - midnight) / 3600000));
    console.log(JSON.stringify({requestedSolar: requested.includes(solarId), actions}));
  })().catch(err => { console.error(err); process.exit(1); });
""")
    assert out == {"requestedSolar": True, "actions": ["solar", "charge", "charge"]}


def test_plan_history_distinguishes_solar_and_keeps_unknown_sources_generic():
    out = _run_board(r"""
  const now = Date.now(), base = now - 2 * 3600000;
  const id = name => `sensor.${name}`;
  const cases = [
    [-2000, 0, 3000], [-2000, -500, 3000], [-2000, 300, 1800],
    [-2000, 301, 3000], [-2000, 1500, 3000], [-2000, 0, 0],
    [-2000, 0, 1000], [-2000, NaN, 3000], [-2000, 0, NaN],
    [NaN, 0, 3000], [2000, -1000, 3000], [2000, 0, 0], [0, 0, 3000],
  ];
  const results = {};
  for (const unit of ['W', 'kW']) {
    const card = new T.PsPlanCard();
    card._config = { entities: { battery: id('battery'), grid: id('grid'), solar: id('solar') } };
    card._hass = { states: Object.fromEntries(['battery', 'grid', 'solar'].map(name => [id(name), {attributes: {unit_of_measurement: unit}}])) };
    card._hist = Object.fromEntries(['battery', 'grid', 'solar'].map((name, j) => [id(name), cases.map((c, i) => [base + i * 300000, c[j] / (unit === 'kW' ? 1000 : 1)])]));
    const model = card._buildModel({schedule: {}});
    const midnight = new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate()).getTime();
    results[unit] = cases.map((_, i) => model.act((base + i * 300000 - midnight) / 3600000));
  }
  console.log(JSON.stringify(results));
""")
    expected = ["solar", "solar", "solar", "charge", "charge", "charge",
                "charge", "charge", "charge", "", "export", "self", "hold"]
    assert out == {"W": expected, "kW": expected}


def test_plan_requests_solar_history_and_preserves_unavailable_gaps():
    out = _run_board(r"""
  (async () => {
    const card = new T.PsPlanCard();
    card._config = {entities: {solar: 'sensor.solar', battery: 'sensor.battery', grid: 'sensor.grid'}};
    let requested;
    card._hass = {states: {}, callApi: async (_, path) => {
      requested = path;
      return [[
        {entity_id: 'sensor.solar', last_changed: '2026-11-06T00:00:00Z', state: '3000'},
        {last_changed: '2026-11-06T00:05:00Z', state: 'unavailable'},
        {last_changed: '2026-11-06T00:10:00Z', state: null},
      ]];
    }};
    card._invalidate = () => {};
    card._loadHistory();
    await new Promise(resolve => setTimeout(resolve, 0));
    console.log(JSON.stringify({requested, values: card._hist['sensor.solar'].map(p => p[1])}));
  })();
""")
    assert "sensor.solar" in out["requested"]
    assert out["values"] == [3000, None, None]


def test_tariff_names_distinguish_agl_reward_by_export_rate():
    out = _run_board(r"""
  const tou = [
    {period: 'OFF_PEAK', buy: 6.6, sell: 2},
    {period: 'PEAK_2', buy: 45, sell: 2},
    {period: 'PEAK_2_AGL_REWARD', buy: 45, sell: 27},
    {period: 'PEAK', buy: 45.4, sell: 2},
    {period: 'PEAK_AGL_REWARD', buy: 45.4, sell: 27},
    {period: 'SHOULDER', buy: 24, sell: 2},
  ];
  const attrs = {tou_schedule: tou, schedule: [
    {time: '00:00', buy: 0.24, sell: 0.02},
    {time: '11:00', buy: 0.066, sell: 0.02},
    {time: '15:00', buy: 0.45, sell: 0.02},
    {time: '17:00', buy: 0.454, sell: 0.27},
    {time: '21:00', buy: 0.24, sell: 0.02},
  ]};
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'},
    states: {tariff: {state: 'peak', attributes: attrs}}};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  const forward = card.innerHTML;
  attrs.tou_schedule = [...tou].reverse();
  card._render();
  console.log(JSON.stringify({forward, reverse: card.innerHTML}));
""")
    for html in out.values():
        assert 'Peak 2 agl reward' not in html
        assert 'Peak 2' in html
        assert 'Peak agl reward' in html
        assert html.count('agl reward') == 1
        assert '<span class="i">45.0</span><span class="e">2.0</span>' in html
        assert '<span class="i">45.4</span><span class="e">27.0</span>' in html


def test_plan_window_shows_varying_targets_instead_of_only_peak_power():
    """Ticket 155: a 100 W slot inside a 5 kW run must remain visible."""
    out = _run_board(r"""
  const start = Math.ceil(Date.now() / 3600000) * 3600000;
  function render(powers, kind = 'export') {
    const ts = powers.map((_, i) => new Date(start + i * 300000).toISOString());
    const zeros = powers.map(() => 0);
    const data = { enabled: true, schedule: {
      timestamps: ts, soc: powers.map((_, i) => 0.8 - i * 0.01),
      charge_w: kind === 'export' ? zeros : powers,
      discharge_w: kind === 'export' ? powers : zeros,
      battery_export_w: kind === 'export' ? powers : zeros,
      battery_consume_w: zeros,
      grid_import_w: kind === 'charge' ? powers : zeros,
      import_price: powers.map(() => 0.45), export_price: powers.map(() => 0.27),
    } };
    const card = new T.PsPlanCard();
    card._hass = { states: {}, locale: { time_format: '24' }, config: { currency: 'AUD' } };
    card._config = { entities: {} };
    card._api = () => data;
    card._loadHistory = () => {};
    card.querySelector = () => ({ addEventListener() {} });
    card._render();
    return card.innerHTML.match(/<div class="d">([^<]*)<\/div>/g);
  }
  console.log(JSON.stringify({
    variable: render([5000, 100.13731406, 100.12845288, 5000]),
    constant: render([5000, 5000, 5000]),
    rounding: render([5000, 4999.98, 4999.97]),
    charge: render([2000, 5000, 3000], 'charge'),
    solar: render([200, 1000, 500], 'solar'),
  }));
""")
    assert "100 W–5.0 kW" in out["variable"][0]
    assert "0.85 kWh" in out["variable"][0]
    assert "5.0 kW" in out["constant"][0] and "–" not in out["constant"][0]
    assert "5.0 kW" in out["rounding"][0] and "–" not in out["rounding"][0]
    assert "2.0 kW–5.0 kW" in out["charge"][0]
    assert "200 W–1.0 kW" in out["solar"][0]


def test_native_inverter_controls_confirm_and_route_without_button_card():
    out = _run_board(r"""
      (async () => {
        const calls = [], toasts = [];
        const card = new T.PsInverterControlsCard();
        card._config = {entities: {inverter: 'sensor.power_sync_inverter_status'}};
        card._hass = {states: {'sensor.power_sync_inverter_status': {state: 'online'}},
          callService: async (...args) => { calls.push(args); }};
        card._toast = text => toasts.push(text);
        const click = action => card._onClick({target: {closest: () => ({dataset: {inverterAction: action}})}});
        card._render();
        const html = card.innerHTML;
        for (const action of ['load_following', 'shutdown', 'restore']) {
          const before = calls.length;
          await click(action);
          if (calls.length !== before) throw Error('first tap dispatched');
          await click(action);
        }
        for (const state of ['unavailable', 'unknown', 'offline', 'error']) {
          card._hass.states['sensor.power_sync_inverter_status'].state = state;
          await click('shutdown'); await click('shutdown');
        }
        card.disconnectedCallback();
        console.log(JSON.stringify({calls, toasts, html}));
      })();
    """)
    assert out['calls'] == [
        ['power_sync', 'curtail_inverter', {'mode': 'load_following'}],
        ['power_sync', 'curtail_inverter', {'mode': 'shutdown'}],
        ['power_sync', 'restore_inverter', {}],
    ]
    assert 'Load Follow' in out['html'] and '>Stop<' in out['html'] and '>Restore<' in out['html']
    assert all('Request sent' in message for message in out['toasts'])


def test_strategy_uses_native_inverter_controls():
    script = _strategy_script(board_missing=False).replace(
        "'sensor.power_sync_battery_level': s(69,", "'sensor.power_sync_inverter_status': s('online'), 'sensor.power_sync_battery_level': s(69,"
    ).replace("type: top.type,", "inverter: cards.find(c => c.key === 'acinv'), type: top.type,")
    result = subprocess.run(['node', '-e', script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out['inverter']['native'] == 'ps-inverter-controls-card'
    assert out['inverter']['config']['entities']['inverter'] == 'sensor.power_sync_inverter_status'


def test_solar_detail_lists_live_and_recorded_pv_strings():
    out = _run_board(r"""
      const a = 'sensor.power_sync_pv1_power', b = 'sensor.power_sync_pv2_power', c = 'sensor.power_sync_pv3_power';
      const p = (n, unit) => ({state: String(n), attributes: {unit_of_measurement: unit}});
      const dialog = new (context.customElements.get('ps-detail-dialog'))();
      dialog._metric = 'solar';
      dialog._config = {entities: {solar: 'sensor.total', strings: [a, b, c]}};
      dialog._hass = {
        config: {time_zone: 'UTC'}, states: {[a]: p(1250, 'W'), [b]: p(0, 'kW'), [c]: p(0, 'W')},
        callApi: async (_method, path) => {
          if (!path.includes(encodeURIComponent([a, b, c].join(',')))) return null;
          return [[{entity_id: b, state: '2', last_changed: '2026-12-01T08:00:00Z'},
                   {state: 'unavailable', last_changed: '2026-12-01T10:00:00Z'}]];
        },
      };
      (async () => {
        const live = dialog._stringsHtml();
        const hist = await dialog._fetch('day', '2026-12-01');
        const past = dialog._stringsHtml(hist.strings);
        dialog._metric = 'home';
        console.log(JSON.stringify({live, past, kwh: hist.strings[b], home: dialog._stringsHtml()}));
      })();
    """)
    assert 'PV1</dt><dd>1.25 kW' in out['live'] and 'PV2' not in out['live']
    assert 'PV2</dt><dd>0.00 kW' in out['past'] and 'kWh on selected day' in out['past']
    assert 'PV3' not in out['past'] and out['kwh'] == pytest.approx(4)
    assert out['home'] == ''


def test_strategy_uses_curtailment_card_without_button_card():
    script = _strategy_script(board_missing=False).replace(
        "'sensor.power_sync_battery_level': s(69,",
        "'sensor.power_sync_solar_curtailment': s('Active'), 'sensor.power_sync_battery_level': s(69,",
    ).replace("type: top.type,", "curtail: cards.find(c => c.key === 'curtail'), all: JSON.stringify(cards), type: top.type,")
    result = subprocess.run(['node', '-e', script, str(STRATEGY_PATH)], check=True, capture_output=True, text=True)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out['curtail']['native'] == 'ps-curtailment-card'
    assert out['curtail']['config']['entities'] == {'dc': 'sensor.power_sync_solar_curtailment', 'inverter': None}
    assert 'button-card' not in out['all']


def test_curtailment_card_distinguishes_accepted_and_measured_effect():
    out = _run_board(r"""
        const render = (dc, confirmed, ac) => {
          const card = new (context.customElements.get('ps-curtailment-card'))();
          card._config = {entities: {dc: 'sensor.dc', inverter: 'sensor.ac'}};
          card._hass = {states: {
            'sensor.dc': {state: dc, attributes: {effect_confirmed: confirmed}},
            'sensor.ac': {state: ac, attributes: {power_limit_percent: 15}},
          }};
          card._render();
          return card.innerHTML;
        };
        console.log(JSON.stringify({requested: render('Active', false, 'Normal'),
          confirmed: render('Active', true, 'Normal'), offline: render('unavailable', false, 'Offline')}));
    """)
    assert 'Curtailment requested' in out['requested'] and 'Effect not confirmed' in out['requested']
    assert '>Curtailed<' in out['confirmed'] and '>15%<' in out['confirmed']
    assert '>Unavailable<' in out['offline'] and '>Offline<' in out['offline'] and '%' not in out['offline']


def test_native_inverter_controls_serialize_requests_and_report_failure():
    out = _run_board(r"""
      (async () => {
        let release, calls = 0;
        const messages = [];
        const card = new T.PsInverterControlsCard();
        card._config = {entities: {inverter: 'sensor.inverter'}};
        card._hass = {states: {'sensor.inverter': {state: 'online'}},
          callService: () => { calls++; return new Promise((resolve, reject) => { release = () => reject(Error('offline')); }); }};
        card._toast = text => messages.push(text);
        const click = () => card._onClick({target: {closest: () => ({dataset: {inverterAction: 'shutdown'}})}});
        await click(); const pending = click();
        await click(); await click();
        const during = calls;
        release(); await pending;
        console.log(JSON.stringify({calls, during, messages, busy: card._busy, confirm: card._confirm}));
      })();
    """)
    assert out['calls'] == out['during'] == 1
    assert out['busy'] is None and out['confirm'] is None
    assert len(out['messages']) == 1 and 'offline' in out['messages'][0]
    assert 'Request sent' not in out['messages'][0]


def test_right_now_weather_chip_summarizes_today_and_degrades():
    """Right now shows today's weather: high/low, dawn-to-dusk cloud cover and
    daylight hours. Missing forecast fields must say why, and no payload (or a
    failed one) must hide the chip rather than show an empty control."""
    out = _run_board(r"""
  const at = (h, m = 0) => { const d = new Date(); d.setUTCHours(h, m, 0, 0); return d.toISOString(); };
  const full = {
    success: true, date: new Date().toISOString().slice(0,10), source: 'weather.forecast_home', condition: 'partlycloudy',
    temperature: 27.2, temperature_unit: '°C', high: 29.4, low: 19.1, high_low_source: 'daily',
    cloud_cover_avg: 38, cloud_cover_complete: true, cloud_cover_from: at(4),
    cloud_cover_hours: Array.from({ length: 15 }, (_, i) => ({ time: at(4 + i), cloud: i === 7 ? 70 : 30 })),
    dawn: at(4, 28), sunrise: at(4, 52), sunset: at(18, 12), dusk: at(18, 37), daylight_minutes: 849,
    fetched_at: at(11, 20),
  };
  const st = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: 'x' });
  const card = new T.PsNowCard();
  card._config = { entities: { soc: 'sensor.soc', battery: 'sensor.batt', mode: 'sensor.mode' } };
  const render = (wx, open = false) => {
    if (wx === undefined) T.psApiCache.delete('power_sync/weather/today');
    else T.psApiCache.set('power_sync/weather/today', { at: Date.now(), data: wx, promise: null });
    card._wxOpen = open;
    card._hass = {
      states: { 'sensor.soc': st(60), 'sensor.batt': st(-3, { unit_of_measurement: 'kW' }), 'sensor.mode': st('normal') },
      locale: { time_format: '24' }, config: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  const html = {
    full: render(full), open: render(full, true),
    location: render({ ...full, display_location: '  Home & <garden>  ' }, true),
    blankLocation: render({ ...full, display_location: '  ' }, true),
    yesterday: render({...full, date:'2000-01-01'}),
    stale: render({...full, forecast_stale:true}),
    hourly: render({...full, high_low_source:'hourly'}),
    nocloud: render({ ...full, cloud_cover_avg: null, cloud_cover_hours: [], cloud_cover_complete: false }),
    partial: render({ ...full, cloud_cover_complete: false, cloud_cover_from: at(11), cloud_cover_hours: full.cloud_cover_hours.slice(7) }),
    sunOnly: render({ ...full, source: 'sun.sun', condition: null, temperature: null, high: null, low: null,
      cloud_cover_avg: null, cloud_cover_hours: [] }),
    failed: render({ success: false, error: 'boom' }),
    empty: render({ success: true, temperature: null, high: null, low: null, daylight_minutes: null }),
  };
  card._config.weather = false;
  html.optOut = render(full);
  console.log(JSON.stringify(html));
""")
    full = out["full"]
    assert 'class="wx-chip"' in full and 'aria-expanded="false"' in full
    assert 'id="ps-wx-pop" role="dialog" aria-label="Today’s weather" hidden' in full
    assert ">27°<" in full and "H <b>29°</b> L <b>19°</b>" in full
    assert '<span class="hi">29°</span><span class="sep">/</span><span class="lo">19°</span>' in full
    assert "38<small>%</small>" in full and "Dawn to dusk avg" in full
    assert "14<small>h</small> 9<small>m</small>" in full
    assert "Peak <b class=\"num\">70%</b> at <b class=\"num\">11:00</b>" in full
    assert "Partly cloudy" in full and "<code>weather.forecast_home</code>" in full
    assert 'aria-label="Daylight from 04:28 to 18:37"' in full
    assert "sunrise 04:52 · sunset 18:12" in full
    # The mode pill still renders beside the chip.
    assert 'class="now-top"' in full

    assert 'aria-expanded="true"' in out["open"]
    assert 'aria-label="Today’s weather" hidden' not in out["open"]
    assert 'class="wx-location"' not in out["open"]
    assert 'class="wx-location"' not in out["blankLocation"]
    assert '<div class="wx-location">Home &amp; &lt;garden&gt;</div>' in out["location"]
    assert '<code>weather.forecast_home</code>' in out["location"]

    assert "Not in forecast" in out["nocloud"] and "Cloud by hour" not in out["nocloud"]
    assert "Partial avg from 11:00" in out["partial"]
    assert 'class="wx-clouds-x"><span>04:00</span><span>11:30</span><span>19:00</span>' in out["partial"]
    sun_only = out["sunOnly"]
    assert "Needs a weather entity" in sun_only and "No weather forecast" in sun_only
    assert ">14 h 9 m<" in sun_only and ">daylight<" in sun_only

    assert "Retained forecast values" in out["stale"]
    assert "Available hourly forecast" in out["hourly"]
    for name in ("failed", "empty", "optOut", "yesterday"):
        assert "wx-chip" not in out[name], name


@pytest.mark.parametrize("card_name", ["today", "energy"])
def test_dashboard_history_shortcuts_open_same_dialog_and_restore_focus(card_name):
    now, today, energy = _run_strategy(False)["detailEntities"]
    cls = "PsTodayCard" if card_name == "today" else "PsEnergyCard"
    out = _run_board(f"const Card = T.{cls}; const fromToday = {str(card_name == 'today').lower()};" + r"""
  const board = new T.PowerSyncBoard(), events = {};
  const power = {home: 'sensor.home_power', battery: 'sensor.battery_power', solar: 'sensor.solar_power'};
  const totals = {load: 'sensor.load', evCharge: 'sensor.ev', batteryCharge: 'sensor.charge',
    batteryDischarge: 'sensor.discharge', gridImport: 'sensor.import', solar: 'sensor.generation'};
  const graph = {...power, grid: 'sensor.grid_power'};
  const states = Object.fromEntries(Object.values(totals).map(id => [id,
    {state:'2', attributes:{unit_of_measurement:'kWh'}}]));
  const requests = [];
  board._hass = {states, config:{time_zone:'UTC', currency:'AUD'}, callApi: async (method, path) => {
    requests.push([method, path]); return [];
  }};
  board._bindTools = board._buildCards = board._observe = () => {};
  board.shadowRoot.addEventListener = (name, fn) => events[name] = fn;
  let modal = null, opened = 0, focused = null, ownerSelector = null;
  board.shadowRoot.querySelector = () => modal;
  board.shadowRoot.appendChild = el => modal = el;
  context.document.createElement = tag => {
    const el = new (context.customElements.get(tag))(), handlers = {};
    el.querySelector = () => ({addEventListener: (name, fn) => handlers[name] = fn,
      showModal: () => opened++});
    el.handlers = handlers;
    el.remove = () => { modal = null; };
    return el;
  };
  board._build();
  // Capture the real delegated click listener and route its event through the board.
  const listeners = {};
  Card.prototype.addEventListener = (name, fn) => listeners[name] = fn;
  const card = new Card();
  card._hass = board._hass;
  card._config = {entities: fromToday ? totals : graph, detail: power};
  card._histAt = Date.now();
  card._api = () => null;
  card._render();
  const html = card.innerHTML;
  card._config.detail = {...power, grid: graph.grid};
  card._render();
  const withGrid = card.innerHTML;
  card._config.detail = power;
  const actions = [];
  card.dispatchEvent = event => {
    actions.push([event.type, event.detail.metric, event.detail.opener === button]);
    events[event.type](event);
  };
  const key = fromToday ? 'batteryDischarge' : 'battery';
  const button = {dataset:{detail:'battery', detailKey:key}, isConnected:false,
    closest: selector => {
      ownerSelector = selector;
      return {querySelector: sel => ({focus: () => { focused = sel; }})};
    }};
  const value = {dataset:{detail:'battery'}, previousElementSibling:{querySelector: () => button}};
  const click = el => listeners.click?.({target:{closest: () => el}});
  (async () => {
    click(null);
    click({dataset:{detail:'grid'}}); // A stale shortcut has no power sensor now.
    click(fromToday ? value : button);
    const dialog = modal;
    if (dialog) {
      click(button); // Keep the existing singleton dialog when tapped again.
      await dialog._fetch('day', dialog._date);
      dialog.handlers.close();
    }
    console.log(JSON.stringify({html, withGrid, actions, opened, focused, ownerSelector,
      closed: modal === null, sameSensors: dialog?._config.entities === power, requests}));
  })().catch(e => {console.error(e);process.exitCode=1;});
""")
    for metric in ("home", "battery", "solar"):
        assert f'type="button" class="history-link" data-detail="{metric}"' in out["html"]
    assert 'type="button" class="history-link" data-detail="grid"' in out["withGrid"]
    assert 'data-detail="grid"' not in out["html"]
    if card_name == "today":
        assert '<dt>EV charged</dt><dd>2.0 kWh</dd>' in out["html"]
        assert 'data-detail-key="batteryCharge"' in out["html"]
        assert 'data-detail-key="batteryDischarge"' in out["html"]
        assert '<dt>Grid imported</dt><dd>2.0 kWh</dd>' in out["html"]
    else:
        assert 'Grid</span>' in out["html"]
    assert out["actions"] == [["ps-detail-open", "battery", True]] * 2
    assert out["opened"] == 1 and out["closed"] and out["sameSensors"]
    assert "ps-today-card" in out["ownerSelector"] and "ps-energy-card" in out["ownerSelector"]
    key = "batteryDischarge" if card_name == "today" else "battery"
    assert out["focused"] == f'button[data-detail-key="{key}"]'
    assert any(method == "GET" and "filter_entity_id=sensor.battery_power" in path
               for method, path in out["requests"])
    assert now["battery"] == "sensor.power_sync_battery_power" and today == energy == now


def test_today_board_shows_measured_ev_energy_but_not_an_unavailable_total():
    out = _run_board(r"""
  const render = value => {
    const card = new T.PsTodayCard();
    card.config = { entities: { load: 'sensor.load', evCharge: 'sensor.ev' } };
    const state = x => ({state: String(x), attributes: {unit_of_measurement: 'kWh'}});
    const states = {'sensor.load': state(24.1)};
    if (value !== undefined) states['sensor.ev'] = state(value);
    card.hass = { states, config: {currency: 'AUD'}, locale: {}, callApi: async () => null };
    card._render();
    return card.innerHTML;
  };
  console.log(JSON.stringify({ev: render(7.75), zero: render(0), none: render(), unavailable: render('unavailable')}));
""")
    assert "<dt>EV charged</dt><dd>7.8 kWh</dd>" in out["ev"]
    assert out["ev"].index("Home used") < out["ev"].index("EV charged")
    assert "<dt>EV charged</dt><dd>0.0 kWh</dd>" in out["zero"]
    assert "EV charged" not in out["none"] and "EV charged" not in out["unavailable"]
    assert _run_strategy(False, True)["today"]["evCharge"] == "sensor.power_sync_ev_energy_today"
    assert _run_strategy(False)["today"]["evCharge"] is None


def test_today_average_labels_net_home_energy_cost_not_battery_acquisition():
    """Ticket456: free battery charging can coexist with supply-inclusive cost."""
    out = _run_board(r"""
  const card = new T.PsTodayCard();
  const state = (value, attributes = {}) => ({ state: String(value), attributes });
  card.config = { entities: {
    avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd',
    importCost: 'sensor.cost', gridImport: 'sensor.import', netCost: 'sensor.net',
  } };
  card.hass = {
    states: {
      'sensor.avg': state(0.099, { unit_of_measurement: 'AUD/kWh' }),
      'sensor.mtd': state(1.62, { unit_of_measurement: 'AUD/kWh' }),
      'sensor.cost': state(0.01),
      'sensor.import': state(2.5, { unit_of_measurement: 'kWh' }),
      'sensor.net': state(1.35, { supply_charge: 1.34 }),
    }, config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
  };
  card._render();
  console.log(JSON.stringify({ html: card.innerHTML }));
""")
    assert 'Average net energy cost' in out['html']
    assert 'Net cost per kWh used at home' in out['html']
    assert 'Average import cost' not in out['html']
    assert '9.9' in out['html']
    assert 'Month to date 162.0 c' in out['html']


def test_today_average_explains_only_unknown_values_with_partial_home_load():
    out = _run_board(r"""
  const render = (day, month) => {
    const card = new T.PsTodayCard();
    const state = (value, coverage) => ({ state: value, attributes: {
      unit_of_measurement: 'AUD/kWh', home_load_coverage: coverage } });
    card.config = { entities: { avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd' } };
    card.hass = {
      states: { 'sensor.avg': state(...day), 'sensor.mtd': state(...month) },
      config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  console.log(JSON.stringify({
    both: render(['unknown', 'partial'], ['unknown', 'partial']),
    month: render(['-0.2', 'complete'], ['unknown', 'partial']),
    other: render(['unknown', 'complete'], ['unknown', 'complete']),
    legacy: render(['unknown'], ['unknown']),
  }));
""")
    assert 'Home usage data incomplete today' in out['both']
    assert 'Month to date: home usage data incomplete' in out['both']
    assert 'incomplete today' not in out['month']
    assert '-20.0<small>c/kWh</small>' in out['month']
    assert 'Month to date: home usage data incomplete' in out['month']
    assert 'incomplete' not in out['other']
    assert 'incomplete' not in out['legacy']


def test_today_average_uses_sensor_unit_not_value_magnitude():
    out = _run_board(r"""
  const render = (avg, mtd, unit) => {
    const card = new T.PsTodayCard();
    const state = value => ({ state: String(value), attributes: {unit_of_measurement: unit} });
    card.config = { entities: { avgCost: 'sensor.avg', mtdAvgCost: 'sensor.mtd' } };
    card.hass = {
      states: {'sensor.avg': state(avg), 'sensor.mtd': state(mtd)},
      config: { currency: 'AUD' }, locale: {}, callApi: async () => null,
    };
    card._render();
    return card.innerHTML;
  };
  console.log(JSON.stringify({
    major: render(5.3797, 3.543, 'AUD/kWh'),
    minor: render(1.2, 3.5, 'c/kWh'),
    negative: render(-0.12, -0.05, 'AUD/kWh'),
  }));
""")
    assert '538.0<small>c/kWh</small>' in out['major']
    assert 'Month to date 354.3 c' in out['major']
    assert '1.2<small>c/kWh</small>' in out['minor']
    assert 'Month to date 3.5 c' in out['minor']
    assert '-12.0<small>c/kWh</small>' in out['negative']


@pytest.mark.parametrize("start,expected_left,expected_width", [
    ("13:30", "56.2500", "10.4167"),
    ("00:00", "0.0000", "66.6667"),
])
def test_tariff_ribbon_uses_clock_positions_for_partial_cosy_day(start, expected_left, expected_width):
    out = _run_board(r"""
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'GBP', time_zone: 'UTC'}, states: {
    tariff: {state: 'off_peak', attributes: {schedule: [
      {time: 'START', date_label: 'Today', buy: 0.141, sell: 0},
      {time: '16:00', date_label: 'Today', buy: 0.432, sell: 0},
      {time: '19:00', date_label: 'Today', buy: 0.288, sell: 0},
      {time: '22:00', date_label: 'Today', buy: 0.141, sell: 0},
    ]}}
  }};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""".replace("START", start))
    html = out["html"]
    assert f"left:{expected_left}%;width:{expected_width}%;" in html
    assert "left:66.6667%;width:12.5000%;" in html
    assert "left:79.1667%;width:12.5000%;" in html
    assert "left:91.6667%;width:8.3333%;" in html
    assert '<span class="i">14.1</span>' in html
    assert '<span class="i">43.2</span>' in html


def test_plan_renders_battery_efficiency_from_the_coordinator_api(opt_module, clock):
    from test_battery_efficiency_learning import _record_cycle
    from test_current_export_reserve_decision import _controller, _prepare_api

    coordinator, _, _, _ = _controller(opt_module)
    _prepare_api(opt_module, coordinator)
    coordinator._is_in_demand_window_at = lambda timestamp: False
    now = clock.now
    learner = opt_module.BatteryEfficiencyLearner()
    coordinator._battery_efficiency_learner = learner
    coordinator._last_published_optimizer_parameters = learner.resolved_parameters(now=now)
    payloads = {"cold": coordinator.get_api_data()}

    for index in range(10):
        _record_cycle(learner, now - timedelta(days=10 - index))
    next_parameters = learner.resolved_parameters(now=now)
    coordinator._last_resolved_optimizer_parameters = next_parameters
    payloads["pending"] = coordinator.get_api_data()
    coordinator._last_published_optimizer_parameters = next_parameters
    payloads["learned"] = coordinator.get_api_data()

    result = _run_board(f"const payloads = {json.dumps(payloads)};" + r"""
  (async () => {
    const result = {};
    for (const [name, data] of Object.entries(payloads)) {
      T.psApiCache.clear();
      const card = new T.PsPlanCard();
      card._config = {entities: {}};
      card._hass = {states: {}, config: {}, locale: {}, callApi: async (method, path) => {
        if (method !== 'GET' || path !== 'power_sync/optimization') throw new Error(path);
        return data;
      }};
      card._loadHistory = () => {};
      card._invalidate = () => {};
      card.querySelector = () => ({addEventListener() {}});
      card._render();
      await T.psApiCache.get('power_sync/optimization').promise;
      card._render();
      result[name] = card.innerHTML.match(/<p class="hint">([^<]*round-trip[^<]*)<\/p>/)?.[1];
    }
    console.log(JSON.stringify(result));
  })();
""")

    assert "This plan assumes 84.6% battery round-trip efficiency" in result["cold"]
    assert "No measured estimate yet" in result["cold"]
    assert "This plan assumes 84.6% battery round-trip efficiency" in result["pending"]
    measured = f"{next_parameters.battery_efficiency_candidate_rte:.1%}"
    assert f"Measured round-trip estimate is {measured}" in result["pending"]
    assert "10 valid cycles over 10 days" in result["pending"]
    confidence = f"{next_parameters.battery_efficiency_confidence:.0%}"
    assert f"{confidence} learning confidence" in result["pending"]
    expected = f"{next_parameters.physical_round_trip_efficiency:.1%}"
    assert f"This plan uses {expected} battery round-trip efficiency" in result["learned"]


def test_plan_history_selects_charge_level_and_prices_at_the_requested_time():
    out = _run_board(r"""
  const now = Date.now(), base = now - 2 * 3600000;
  const midnight = new Date(new Date().getFullYear(), new Date().getMonth(), new Date().getDate()).getTime();
  const card = new T.PsPlanCard();
  card._config = { entities: { soc: 'sensor.soc', importPrice: 'sensor.price' } };
  card._hass = { states: { 'sensor.soc': {state:'80',attributes:{}}, 'sensor.price': {attributes:{unit_of_measurement:'c/kWh'}} } };
  card._hist = { 'sensor.soc': [[base,65],[base+300000,0],[base+600000,NaN],[base+900000,40]],
    'sensor.price': [[base,25],[base+300000,0],[base+600000,-5],[base+900000,35]] };
  const model = card._buildModel({schedule:{}});
  const at = offset => (base + offset + 60000 - midnight) / 3600000;
  console.log(JSON.stringify({soc:[0,300000,600000,900000].map(t=>model.soc(at(t))),
    prices:[0,300000,600000,900000].map(t=>model.imp(at(t)))}));
""")
    assert out == {"soc": [65, 0, None, 40], "prices": [25, 0, -5, 35]}


def test_plan_current_control_follows_live_command_while_api_is_cached():
    """An accepted force command must not retain the cached self-consumption chip."""
    out = _run_board(r"""
  const now = Date.now(), step = 300000;
  const ts = [0, 1, 2].map(i => new Date(now - step + i * step).toISOString());
  const data = {enabled: true, current_action: 'self_consumption',
    effective_current_action: 'self_consumption', schedule: {
      timestamps: ts, soc: [0.8, 0.79, 0.78], charge_w: [0, 0, 0],
      discharge_w: [5000, 5000, 5000], battery_export_w: [5000, 5000, 5000],
      battery_consume_w: [0, 0, 0], import_price: [0.4, 0.4, 0.4], export_price: [0.1, 0.1, 0.1],
  }};
  const card = new T.PsPlanCard();
  card._config = {entities: {mode: 'sensor.mode'}};
  card._api = () => data;
  card._loadHistory = () => {};
  card.querySelector = () => ({addEventListener() {}});
  const samples = [];
  for (const mode of ['force_discharge', 'force_charge', 'hold_soc', 'self_consumption', 'normal', 'unavailable']) {
    for (const status of ['accepted', 'pending', 'restore_pending']) {
      card._hass = {states: {'sensor.mode': {state: mode, attributes: {
        control_source: 'optimizer', command_status: status, remaining_minutes: 138,
      }}}, config: {}, locale: {}};
      card._render();
      samples.push({mode, status, chip: card.innerHTML.match(/<span>Current control<\/span><b>(.*?)<\/b>/)?.[1]});
    }
  }
  console.log(JSON.stringify({samples}));
""")
    for sample in out["samples"]:
        mode, status, chip = sample["mode"], sample["status"], sample["chip"]
        if mode in ("normal", "unavailable"):
            assert chip == "Self-consumption"
        elif status == "restore_pending":
            assert chip == "Restoring…"
        elif status == "pending":
            assert chip == "Waiting for command acknowledgement"
        else:
            request = {"force_discharge": "Discharge", "force_charge": "Charge",
                       "hold_soc": "Battery hold", "self_consumption": "Self-consumption"}[mode]
            assert chip == f"{request} requested by the optimiser. 2 h 18 min left."


def test_plan_refreshes_effective_action_without_a_new_solve():
    out = _run_board(r"""
  const card = new T.PsPlanCard();
  card._config = {entities: {}};
  card._hass = {states: {}, config: {}, locale: {}};
  const data = {last_optimization: '2026-11-17T07:50:00Z', current_action: 'self_consumption', effective_current_action: 'self_consumption'};
  T.psApiCache.set('power_sync/optimization', {at: Date.now(), data, promise: null});
  const before = card._signature();
  data.effective_current_action = 'discharge';
  const after = card._signature();
  console.log(JSON.stringify({changed: before !== after}));
""")
    assert out["changed"] is True


def test_tariff_spike_keeps_all_schedule_rates_in_minor_units():
    out = _run_board(r"""
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'}, states: {
    tariff: {state: 'peak', attributes: {schedule: [
      {time: '21:00', date_label: 'Today', buy: 2.7, sell: 0.2},
      {time: '21:30', date_label: 'Today', buy: 0.246, sell: 0.132},
      {time: '22:30', date_label: 'Today', buy: -0.035, sell: -0.012},
    ]}}
  }};
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""")
    html = out["html"]
    assert '<span class="i">270.0</span><span class="e">20.0</span>' in html
    assert '<span class="i">24.6</span><span class="e">13.2</span>' in html
    assert '<span class="i">-3.5</span><span class="e">-1.2</span>' in html


def test_tariff_highlights_home_assistant_clock_when_browser_is_elsewhere():
    out = _run_board(r"""
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : ['2026-11-19T01:00:00Z'])); }
    static now() { return new FixedDate().getTime(); }
  }
  context.Date = FixedDate;
  const card = new T.PsTariffCard();
  card._hass = {config: {currency: 'AUD', time_zone: 'Australia/Adelaide'},
    locale: {language: 'en-GB', time_format: '24'}, states: {
      tariff: {state: 'free', attributes: {current_time: '11:30', schedule: [
        {time: '00:00', buy: 0.352, sell: 0.05},
        {time: '11:00', buy: 0, sell: 0.05},
        {time: '14:00', buy: 0.352, sell: 0.05},
      ]}},
    },
  };
  card._config = {entities: {tariff: 'tariff'}};
  card._render();
  console.log(JSON.stringify({html: card.innerHTML}));
""")
    assert "Free, now" in out["html"]
    assert "11:00–14:00, ends in 2 h 30 min" in out["html"]


def test_ev_panel_poll_does_not_skip_a_tick_after_a_slow_response():
    script = (
        "const fs = require('fs'); const vm = require('vm');"
        + BROWSER_STUBS
        + f"const strategy = {json.dumps(str(STRATEGY_PATH))};"
        + r"""
    (async () => {
      let now = 1000;
      let tick;
      context.Date = class extends Date { static now() { return now; } };
      let delay;
      context.window.setInterval = context.window.setTimeout = (callback, ms) => {
        tick = callback;
        delay = ms;
        return 1;
      };
      vm.createContext(context);
      vm.runInContext(fs.readFileSync(strategy, 'utf8'), context);
      const Panel = vm.runInContext('PowerSyncEVPanel', context);
      const panel = new Panel();
      panel._hass = {callApi() {}};
      panel._scheduleRender = () => {};
      panel._syncSelectedLoadpoint = () => {};
      const starts = [];
      let finish;
      panel._fetchBundle = () => {
        starts.push(now);
        return new Promise(resolve => { finish = resolve; });
      };

      panel.connectedCallback();
      now = 1250;
      finish({status: {loadpoints: []}});
      await new Promise(resolve => setImmediate(resolve));
      const firstCompletedAt = panel._lastFetch;
      now = 30999;
      tick();
      const earlyRetryDelay = delay;
      now = 31000;
      tick();
      tick();
      console.log(JSON.stringify({starts, firstCompletedAt, earlyRetryDelay}));
    })().catch(error => { console.error(error); process.exit(1); });
"""
    )

    assert _run(script) == {
        "starts": [1000, 31000],
        "firstCompletedAt": 1250,
        "earlyRetryDelay": 1,
    }


def test_plan_history_battery_cells_stay_fixed_as_now_advances():
    out = _run_board(r"""
  class El {
    constructor(tag = '') { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(el) { this.children.push(el); }
    setAttribute(k, v) { this.attrs[k] = v; }
    set textContent(v) { this.text = v; this.children = []; }
    get textContent() { return this.text || ''; }
  }
  context.document.createElementNS = (_, tag) => new El(tag);
  const RealDate = Date;
  let fake = new RealDate(2026, 10, 30, 8, 24, 0).getTime();
  context.Date = class extends RealDate {
    constructor(...a) { if (a.length) super(...a); else super(fake); }
    static now() { return fake; }
  };
  // Measured battery power on both sides of the 300 W deadband.
  const bat = [];
  let seed = 439;
  for (let t = fake - 13 * 3600000; t <= fake; t += 10000) {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    bat.push([t, seed % 7 < 3 ? 0.45 : 0.2]);
  }
  const ts = Array.from({length: 8}, (_, i) => new RealDate(fake + i * 1800000).toISOString());
  const data = {schedule: {timestamps: ts, action: ts.map(() => 'self_consumption')}};
  const card = new T.PsPlanCard();
  card._hass = {config: {currency: 'AUD'}, states: {}};
  card._config = {entities: {battery: 'sensor.ps_battery_power', grid: 'sensor.ps_grid_power'}};
  context.getComputedStyle = () => ({getPropertyValue: name => name});
  card._api = () => data;
  card._loadHistory = () => {};
  card._hist = {[card.ents.battery]: bat};
  const svg = new El('svg'); svg.clientWidth = 1200; svg.clientHeight = 320;
  card.querySelector = s => s === 'svg.dayline' ? svg : null;
  const pastCells = () => {
    svg.children = [];
    card._model = card._buildModel(data);
    card._draw();
    const {start, nowH} = card._model;
    const {x} = card._geo;
    const map = {};
    for (const e of svg.children) {
      if (e.tag !== 'rect' || e.attrs.opacity !== 0.45) continue;
      const cx = Number(e.attrs.x) + Number(e.attrs.width) / 2;
      if (cx > x(nowH - 0.5) || cx < x(start + 0.25)) continue;
      const h = start + (cx - x(start)) / (x(1) - x(0));
      map[Math.floor(h * 4) / 4] = e.attrs.fill;
    }
    return map;
  };
  const first = pastCells();
  fake += 37000;
  const second = pastCells();
  fake += 83000;
  const third = pastCells();
  const keys = Object.keys(first).filter(k => k in second && k in third);
  console.log(JSON.stringify({n: keys.length,
    changed: keys.filter(k => first[k] !== second[k] || first[k] !== third[k]).length,
    fills: [...new Set(Object.values(first))].sort()}));
""")
    assert out["n"] >= 40
    assert out["fills"] == ["--hold", "--purple"]
    assert out["changed"] == 0


PLAN_CAR_SVG = r"""
  class El {
    constructor(tag = '') { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(el) { this.children.push(el); }
    setAttribute(k, v) { this.attrs[k] = v; }
    addEventListener() {}
    set textContent(v) { this.text = v; this.children = []; }
    get textContent() { return this.text || ''; }
  }
  context.document.createElementNS = (_, tag) => new El(tag);
  context.getComputedStyle = () => ({getPropertyValue: name => name});
  const RealDate = Date;
  const epoch = new Date(2026, 11, 6, 15, 0, 0).getTime();
  const time = min => new RealDate(epoch + min * 60_000);
  let fake = +time(36.5);
  context.Date = class extends RealDate {
    constructor(...a) { if (a.length) super(...a); else super(fake); }
    static now() { return fake; }
  };
  const card = new T.PsPlanCard(), svg = new El('svg'), readout = new El('b');
  svg.clientWidth = 900; svg.clientHeight = 320;
  card.querySelector = s => s === 'svg.dayline' ? svg : s === '[data-sc="c"]' ? readout : null;
  card._config = {entities: {evPower: 'sensor.site_car_power'}};
  card._hass = {config: {currency: 'AUD'}, states: {}};
  const draw = data => { card._model = card._buildModel(data); card._draw(); };
  const band = (kind) => {
    const {x} = card._geo;
    const x0 = x(15), pixelsPerMinute = (x(16) - x0) / 60;
    const at = v => Math.round((v - x0) / pixelsPerMinute * 1000) / 1000;
    return svg.children.filter(e => e.tag === 'rect' && e.attrs[kind] === '--blue')
      .map(e => [at(Number(e.attrs.x)), at(Number(e.attrs.x) + Number(e.attrs.width))]);
  };
"""


def test_optimizer_plan_hour_labels_fit_at_mobile_and_desktop_widths():
    out = _run_board(PLAN_CAR_SVG + r"""
      El.prototype.getComputedTextLength = function () { return this.textContent.length * 6.6; };
      El.prototype.appendChild = function (el) { el.parentElement = this; this.children.push(el); };
      El.prototype.remove = function () {
        this.parentElement.children = this.parentElement.children.filter(el => el !== this);
      };
      const cases = [];
      for (const width of [300, 360, 480, 600, 900, 1200]) {
        for (const format of ['12', '24']) {
          svg.clientWidth = width;
          card._hass.locale = {language: 'en-US', time_format: format};
          draw({schedule: {}});
          const ticks = svg.children.filter(el => el.tag === 'text' && el.attrs.y === svg.clientHeight - 4);
          cases.push({width, format, ticks: ticks.map(el => [Number(el.attrs.x), el.textContent])});
        }
      }
      console.log(JSON.stringify(cases));
    """)
    for case in out:
        ticks = case["ticks"]
        assert len(ticks) >= (10 if case["width"] == 1200 else 2), case
        assert ("PM" in " ".join(t for _, t in ticks)) == (case["format"] == "12"), case
        for (x0, a), (x1, b) in zip(ticks, ticks[1:]):
            assert x1 - x0 >= (len(a) + len(b)) / 2 * 6.6 + 8, case


def test_plan_battery_band_and_scrub_show_dominant_past_activity():
    out = _run_board(PLAN_CAR_SVG + r"""
      const label = new El('b');
      card.querySelector = s => s === 'svg.dayline' ? svg : s === '[data-sc="a"]' ? label : null;
      card._config = {entities: {battery: 'sensor.battery', grid: 'sensor.grid', solar: 'sensor.solar'}};
      const bat = [], grid = [];
      for (const min of [0, 5, 10]) {
        bat.push([min, -1.6], [min + 1.2, 8]);
        grid.push([min, 0.1], [min + 1.2, -9]);
      }
      bat.push([15, -1.6], [30, NaN], [36, 0]);
      grid.push([15, 0], [30, NaN]);
      card._hist = Object.fromEntries(Object.entries({battery: bat, grid, solar: [[0, 2]]})
        .map(([key, rows]) => [`sensor.${key}`, rows.map(([min, val]) => [+time(min), val])]));
      const data = {schedule: {
        timestamps: [30, 35, 40, 45, 50].map(n => time(n).toISOString()),
        action: ['force_discharge', 'force_charge', 'force_charge', 'self_consumption', 'self_consumption'],
      }};
      draw(data);
      const cellFill = minute => {
        const center = card._geo.x(15 + (minute + 7.5) / 60);
        return svg.children.find(el => el.tag === 'rect' && el.attrs.opacity != null
          && Math.abs(Number(el.attrs.x) + Number(el.attrs.width) / 2 - center) < 0.2)?.attrs.fill ?? null;
      };
      const scrub = minute => {
        card._setScrub(minute === null ? null : 15 + minute / 60);
        return label.textContent;
      };
      console.log(JSON.stringify({
        cells: [0, 15, 30].map(cellFill),
        scrub: [1, 14, 18, 34, 50, null].map(scrub),
      }));
    """)
    assert out == {
        "cells": ["--red", "--yellow", None],
        "scrub": ["Export", "Export", "Solar charge", "—", "Power the home", "Charge"],
    }


def test_plan_car_band_draws_exact_five_minute_slots_after_now():
    out = _run_board(PLAN_CAR_SVG + r"""
      const data = {schedule: {
        timestamps: [25, 30, 35, 40, 45, 50, 55].map(n => time(n).toISOString()),
        ev_charging_w: [5000, 4800, 4697.1, 0, 0, 1780, 0],
      }};
      draw(data);
      const planned = band('stroke');
      card._setScrub(15 + 52 / 60);
      const inSlot = readout.textContent;
      card._setScrub(15 + 49 / 60);
      console.log(JSON.stringify({planned, inSlot, outside: readout.textContent}));
    """)
    assert out["planned"] == [[36.5, 40], [50, 55]]
    assert out["inSlot"] == "1.8 kW planned"
    assert out["outside"] == "None"


def test_strategy_wires_site_ev_power_into_optimizer_history_when_available():
    assert _run_strategy(board_missing=False, has_ev_power=True)["plan"]["evPower"] == "sensor.power_sync_ev_power"
    assert _run_strategy(board_missing=False)["plan"]["evPower"] is None


def test_plan_car_band_renders_recorded_charging_without_using_old_plan_as_history():
    out = _run_board(PLAN_CAR_SVG + r"""
      fake = +time(43);
      const id = 'sensor.site_car_power';
      card._hass.states[id] = {state: '0', attributes: {unit_of_measurement: 'W'},
        last_updated: time(42.55).toISOString(), last_changed: time(42.55).toISOString()};
      const raw = [[20, '0'], [27.15, '1540'], [34, '2900'], [35, 'unavailable'], [35.5, '2400']]
        .map(([at, state]) => ({state, last_changed: time(at).toISOString()}));
      raw[0].entity_id = id;
      let request = '';
      card._hass.callApi = async (_method, path) => { request = path; return [raw]; };
      const data = {schedule: {
        timestamps: [25, 30, 35, 40, 45, 50].map(n => time(n).toISOString()),
        ev_charging_w: [5000, 4800, 4697.1, 4700, 0, 2200],
      }};
      card._loadHistory();
      setImmediate(() => {
        draw(data);
        const measured = band('fill'), planned = band('stroke');
        const read = minute => { card._setScrub(15 + minute / 60); return readout.textContent; };
        console.log(JSON.stringify({request, measured, planned, readouts: [read(26), read(34.5), read(35.25), read(35.75), read(42.9), read(43.5)]}));
      });
    """)
    assert "sensor.site_car_power" in out["request"]
    assert out["measured"] == [[27.15, 35], [35.5, 42.55]]
    assert out["planned"] == [[43, 45], [50, 55]]
    assert out["readouts"] == ["None", "2.9 kW measured", "No measurement", "2.4 kW measured", "None", "4.7 kW planned"]


def test_plan_reserve_details_stay_open_across_refreshes():
    out = _run_board(r"""
  const card = new T.PsPlanCard();
  let details = null;
  Object.defineProperty(card, 'innerHTML', {set: value => {
    const tag = value.match(/<details class="res"([^>]*)>/);
    details = tag ? {open: /\bopen\b/.test(tag[1])} : null;
  }});
  const svg = {addEventListener() {}};
  card.querySelector = sel => sel === 'details.res' ? details : sel === 'svg.dayline' ? svg : null;
  card._hass = {config: {currency: 'AUD', time_zone: 'UTC'}, states: {}};
  card._config = {entities: {}};
  card._loadHistory = () => {};
  const t = Date.now();
  const plan = {enabled: true, schedule: {
    timestamps: [0, 1, 2].map(i => new Date(t + i * 300000).toISOString()),
  }, reserve_visibility: {manual_minimum_percent: 20}};
  let data = plan;
  card._api = () => data;
  const step = () => { card._render(); return details?.open ?? null; };
  const seen = [step()];
  details.open = true;
  seen.push(step(), step());
  data = null;
  seen.push(step());
  data = plan;
  seen.push(step());
  details.open = false;
  seen.push(step());
  console.log(JSON.stringify(seen));
""")
    assert out == [False, True, True, None, True, False]


def test_plan_card_keeps_measured_charging_visible_without_an_optimizer_plan():
    out = _run_board(PLAN_CAR_SVG + r"""
      card._hist = {'sensor.site_car_power': [[+time(27), 1.5], [+time(34), 0]]};
      card._api = () => ({status_message: 'Optimizer plan queued'});
      card._loadHistory = () => {};
      card._render();
      if (card._model) card._draw();
      console.log(JSON.stringify({html: card.innerHTML, measured: card._model ? band('fill') : []}));
    """)
    assert "Optimizer plan queued" in out["html"]
    assert 'data-sc="c"' in out["html"]
    assert out["measured"] == [[27, 34]]
