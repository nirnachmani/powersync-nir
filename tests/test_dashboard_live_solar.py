"""Live solar wording follows the same measured-power contract as mobile."""
from test_dashboard_board import _run_board


def test_plan_ev_band_excludes_discovery_load_without_hiding_other_charging():
    out = _run_board(r"""
    (async () => {
      const card = new T.PsPlanCard();
      const ev = 'sensor.test_ev_power';
      const now = Date.now(), base = now - 300000;
      const row = (i, state, probe) => ({entity_id: ev, state: String(state),
        last_updated: new Date(base + i * 60000).toISOString(),
        attributes: {unit_of_measurement: 'W', ...(probe === undefined ? {} : {solar_discovery_power_kw: probe})}});
      const rows = [row(0, 6500, 6.5), row(1, 6500, 0), row(2, 8000, 6.5), row(3, 0)];
      // Same raw power but different attributes: real charging starts only at row 1.
      rows[1].last_changed = rows[0].last_updated;
      const calls = [];
      card._config = {entities: {evPower: ev}};
      card._hass = { states: {[ev]: row(4, 6500, 6.5)}, callApi: async (_, path) => {
        calls.push(path);
        return [rows];
      }};
      await new Promise(resolve => { card._invalidate = resolve; card._loadHistory(); });
      const model = card._buildModel({schedule: {}});
      const today = new Date(now); today.setHours(0,0,0,0);
      const h = i => (base + i*60000 + 500 - today.getTime()) / 3600000;
      console.log(JSON.stringify({rates: [0,1,2,3,4].map(i => model.measuredCarKw(h(i))),
        raw: card._hass.states[ev].state, includesAttrs: calls.some(p => !p.includes('no_attributes'))}));
    })().catch(err => {console.error(err); process.exit(1);});
    """)
    assert out == {"rates": [0, 6.5, 1.5, 0, 0], "raw": "6500", "includesAttrs": True}


def test_solar_home_headline_in_optimizer_override_and_monitoring():
    out = _run_board(r"""
    const st = (state) => ({state:String(state), attributes:{unit_of_measurement:'kW'}});
    const result = [];
    for (const mode of ['normal', 'self_consumption']) {
      for (const monitoring of [false,true]) {
        for (const [battery, grid] of [[-1.8,0],[0,0],[-1.8,0.5],[-1.8,'unavailable']]) {
          const card = new T.PsNowCard();
          card._config = {weather:false, entities:{battery:'b',solar:'s',home:'h',grid:'g',mode:'m'}};
          card._hass = {config:{},states:{b:st(battery),s:st(5.7),h:st(2),g:st(grid),m:st(mode)}};
          card._api = () => ({enabled:true, monitoring_mode:monitoring, current_action:'self_consumption'});
          card._render();
          result.push({battery,grid,headline:card.innerHTML.split('<h1>')[1].split('</h1>')[0]});
        }
      }
    }
    console.log(JSON.stringify(result));
    """)
    for sample in out:
        expected = ("The battery is charging." if sample["grid"] != 0 else
                    "Solar is powering the home." if sample["battery"] == 0 else
                    "Solar is powering the home and charging the battery.")
        assert sample["headline"] == expected
