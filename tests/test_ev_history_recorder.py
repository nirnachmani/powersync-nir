"""Recorded trip backfill, local retention and actual-arrival reconciliation."""
from datetime import datetime, timedelta, timezone
import ast
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/optimization'
NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)


@pytest.fixture
def recorder_module(monkeypatch):
    name = 'history_recorder_probe'
    package = types.ModuleType(name)
    package.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, name, package)
    for leaf in ('ev_history', 'ev_history_recorder'):
        spec = importlib.util.spec_from_file_location(f'{name}.{leaf}', ROOT / f'{leaf}.py')
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    return module


def state(value, stamp=NOW):
    return types.SimpleNamespace(state=str(value), last_changed=stamp, last_updated=stamp)


def test_arrival_lookup_bounds_work_and_preserves_nearest_ties(recorder_module):
    source = recorder_module.EVHistorySources('soc', 'home')
    stamp = NOW - timedelta(hours=1)
    reads = 0

    class OldSample:
        state = '95'

        @property
        def last_changed(self):
            nonlocal reads
            reads += 1
            return stamp - timedelta(hours=18)

    raw = {
        'soc': [OldSample() for _ in range(100)] + [
            state(50, stamp + timedelta(minutes=30)), state('unavailable', stamp),
            state(40, stamp - timedelta(minutes=30)), state(45, stamp - timedelta(minutes=30)),
            state(90, NOW),
        ],
        'home': [state('home', stamp + timedelta(seconds=i)) for i in range(80)],
    }
    points = {p.timestamp: p for p in recorder_module.normalize_history(raw, source, NOW)}
    assert points[stamp].soc == 40
    assert points[stamp + timedelta(seconds=1)].soc == 50
    assert reads < 1000, 'unrelated SOC samples were scanned for every home update'


def test_backfill_survives_purge_then_actual_arrival_removes_prediction(recorder_module, monkeypatch):
    module = recorder_module
    raw = {'sensor.car_soc': [], 'device_tracker.car_location': []}
    for week in (1, 2, 3):
        day = NOW - timedelta(weeks=week)
        for hour, soc, place in [(8, 75, 'work'), (16, 65, 'home')]:
            raw['sensor.car_soc'].append(state(soc, day.replace(hour=hour)))
            raw['device_tracker.car_location'].append(state(place, day.replace(hour=hour)))
    async def run(callable, *args):
        return callable(*args)
    fake_recorder = types.ModuleType('homeassistant.components.recorder')
    fake_recorder.get_instance = lambda hass: types.SimpleNamespace(async_add_executor_job=run)
    fake_history = types.ModuleType('homeassistant.components.recorder.history')
    fake_history.get_significant_states = lambda *args: raw
    monkeypatch.setitem(sys.modules, fake_recorder.__name__, fake_recorder)
    monkeypatch.setitem(sys.modules, fake_history.__name__, fake_history)
    states = {'sensor.car_soc': state(75), 'device_tracker.car_location': state('work')}
    saved = []
    def create(existing=None):
        recorder = object.__new__(module.EVHistoryRecorder)
        recorder.hass = types.SimpleNamespace(states=types.SimpleNamespace(get=states.get), async_add_executor_job=run)
        recorder.store = types.SimpleNamespace(async_load=AsyncMock(return_value=existing),
            async_delay_save=lambda callback, delay: saved.append(callback()))
        recorder.loaded, recorder.points, recorder.refreshed = False, {}, {}
        return recorder
    sources = {'car': module.EVHistorySources('sensor.car_soc', 'device_tracker.car_location')}
    recorder = create()
    estimates = asyncio.run(recorder.forecasts(sources, NOW))
    assert estimates['car'].soc == 65
    assert recorder.backfill_metrics['history_rows'] == 6
    assert recorder.backfill_metrics['history_reads'] == 1
    assert recorder.backfill_metrics['history_normalize_ms'] >= 0
    assert estimates['car'].arrival.hour == 16
    assert saved[-1]['sources']
    # Raw history has been purged, but the opt-in local summary still trains
    # the same weekday expectation after restart.
    raw.clear()
    restarted = create(saved[-1])
    estimates = asyncio.run(restarted.forecasts(sources, NOW))
    assert estimates['car'].soc == 65
    states['device_tracker.car_location'] = state('home')
    states['sensor.car_soc'] = state(82)
    assert asyncio.run(restarted.forecasts(sources, NOW)) == {}
    assert restarted.status['car']['source'] == 'live'
    assert restarted.backfill_metrics == {}


def test_unknown_and_stale_actual_soc_cannot_create_a_historical_session(recorder_module):
    assert recorder_module.presence('unavailable') is None
    assert recorder_module.presence('unknown', True) is None
    assert recorder_module.presence('off', True) is False
    assert recorder_module.presence('home') is True


def test_disabled_feature_never_reads_history_and_clears_old_results():
    tree = ast.parse((ROOT / 'coordinator.py').read_text())
    node = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                and node.name == '_refresh_historical_ev_forecasts')
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<history refresh>', 'exec'), namespace)
    coordinator = types.SimpleNamespace(_use_historical_ev_data=False,
        _historical_ev_forecasts={'stale': object()}, _historical_ev_plans={'stale': object()})
    asyncio.run(namespace[node.name](coordinator))
    assert coordinator._historical_ev_forecasts == {}
    assert coordinator._historical_ev_plans == {}
    assert coordinator._historical_ev_status == {'source': 'disabled'}


def test_shared_sources_bind_exact_soc_to_same_device_presence(monkeypatch):
    package = types.ModuleType('triptest')
    package.__path__ = []
    optimization = types.ModuleType('triptest.optimization')
    optimization.__path__ = [str(ROOT)]
    automation = types.ModuleType('triptest.automations')
    automation.__path__ = []
    shared = types.ModuleType('triptest.automations.shared_loadpoint')
    shared.PROFILE_A_ID = 'shared_ev_profile_a'
    shared.PROFILE_B_ID = 'shared_ev_profile_b'
    shared.binding_for_entry = lambda entry: types.SimpleNamespace(
        profile_soc_entity=lambda profile: {'shared_ev_profile_a': 'sensor.a',
                                            'shared_ev_profile_b': 'sensor.b'}[profile])
    planner = types.ModuleType('triptest.automations.ev_charging_planner')
    planner._iter_tesla_vehicle_devices = lambda registry: []
    ble = types.ModuleType('triptest.tesla_ble')
    ble.get_tesla_ble_battery_state = lambda *args: None
    entities = {
        'sensor.a': types.SimpleNamespace(entity_id='sensor.a', device_id='a'),
        'sensor.b': types.SimpleNamespace(entity_id='sensor.b', device_id='b'),
        'device_tracker.a': types.SimpleNamespace(entity_id='device_tracker.a', device_id='a'),
        'device_tracker.b': types.SimpleNamespace(entity_id='device_tracker.b', device_id='b'),
    }
    dr = types.ModuleType('homeassistant.helpers.device_registry')
    dr.async_get = lambda hass: object()
    er = types.ModuleType('homeassistant.helpers.entity_registry')
    er.async_get = lambda hass: types.SimpleNamespace(entities=entities)
    helpers = types.ModuleType('homeassistant.helpers')
    helpers.device_registry, helpers.entity_registry = dr, er
    for module in (package, optimization, automation, shared, planner, ble, helpers, dr, er):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    for leaf in ('ev_history', 'ev_history_recorder'):
        spec = importlib.util.spec_from_file_location(f'triptest.optimization.{leaf}', ROOT / f'{leaf}.py')
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    entry = types.SimpleNamespace(data={}, options={})
    sources = module.discover_sources(object(), entry, {shared.PROFILE_A_ID: 'x', shared.PROFILE_B_ID: 'x', 'generic_ev': 'generic_ev'})
    assert 'generic_ev' not in sources
    assert (sources[shared.PROFILE_A_ID].soc, sources[shared.PROFILE_A_ID].home) == ('sensor.a', 'device_tracker.a')
    assert (sources[shared.PROFILE_B_ID].soc, sources[shared.PROFILE_B_ID].home) == ('sensor.b', 'device_tracker.b')
    entities['device_tracker.a2'] = types.SimpleNamespace(entity_id='device_tracker.a2', device_id='a')
    sources = module.discover_sources(object(), entry, {shared.PROFILE_A_ID: 'x', shared.PROFILE_B_ID: 'x'})
    assert shared.PROFILE_A_ID not in sources and shared.PROFILE_B_ID in sources


def test_shared_history_never_aliases_sibling_or_physical_loadpoint(monkeypatch):
    tree = ast.parse((ROOT / 'coordinator.py').read_text())
    node = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                and node.name == '_historical_ev_forecast_for')
    shared = types.ModuleType('history_test.automations.shared_loadpoint')
    shared.PROFILE_A_ID, shared.PROFILE_B_ID = 'shared_ev_profile_a', 'shared_ev_profile_b'
    monkeypatch.setitem(sys.modules, shared.__name__, shared)
    namespace = {'__package__': 'history_test.optimization'}
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<history identity>', 'exec'), namespace)
    a, b = object(), object()
    coordinator = types.SimpleNamespace(_use_historical_ev_data=True,
        _historical_ev_forecasts={shared.PROFILE_A_ID: a, shared.PROFILE_B_ID: b},
        _canonical_ev_loadpoint_ids=lambda ids: {item: 'generic_ev' for item in ids})
    lookup = namespace[node.name]
    assert lookup(coordinator, shared.PROFILE_A_ID) is a
    assert lookup(coordinator, shared.PROFILE_B_ID) is b
    assert lookup(coordinator, 'generic_ev') is None
    del coordinator._historical_ev_forecasts[shared.PROFILE_A_ID]
    assert lookup(coordinator, shared.PROFILE_A_ID) is None


@pytest.mark.parametrize('changed', [None, 'historical', 'owner_answer'])
def test_return_or_setting_change_during_solve_cannot_publish_old_visit(changed):
    tree = ast.parse((ROOT / 'coordinator.py').read_text())
    run = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
               and node.name == '_run_optimization')
    guards = [next(node for node in ast.walk(run) if isinstance(node, ast.If)
                   and generation in {sub.id for sub in ast.walk(node.test) if isinstance(sub, ast.Name)})
              for generation in ('historical_ev_generation', 'smart_availability_generation')]
    commit = next(node for node in ast.walk(run) if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Attribute) and target.attr == '_current_schedule'
                          for target in node.targets))
    probe = ast.parse('async def probe(self, historical_ev_generation, smart_availability_generation, reserve_inputs, result):\n    pass\n').body[0]
    probe.body = [*guards, commit, ast.Return(value=ast.Constant(True))]
    discarded = []
    namespace = {'_discard_plan': lambda reason: discarded.append(reason) or False}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[probe], type_ignores=[])), '<solve publication>', 'exec'), namespace)
    queued = []
    coordinator = types.SimpleNamespace(_historical_ev_generation=int(changed == 'historical'),
        _smart_availability_generation=int(changed == 'owner_answer'), _auto_reserve_inputs=lambda: (),
        _current_schedule='previous', _schedule_settings_reoptimization=lambda: queued.append(True))
    result = asyncio.run(namespace['probe'](coordinator, 0, 0, (), types.SimpleNamespace(schedule='candidate')))
    assert result is (not changed)
    assert coordinator._current_schedule == ('previous' if changed else 'candidate')
    assert queued == ([True] if changed else [])
    assert discarded == ({None: [], 'historical': ['historical_ev_changed'],
                          'owner_answer': ['smart_availability_changed']}[changed])


@pytest.mark.parametrize('entity, value, retain, policy', [
    ('sensor.ev_soc', '40', True, None),
    ('sensor.ev_soc', '41', True, None),
    ('sensor.ev_soc', '43', True, 'economic'),
    ('sensor.ev_soc', '41', True, 'economic'),
    ('sensor.ev_soc', '45', True, 'surplus'),
    ('sensor.ev_soc', '41', True, 'surplus'),
    ('sensor.ev_soc', '50', True, None),
    ('sensor.ev_soc', '34', True, 'economic'),
    ('sensor.ev_soc', '39', True, 'economic'),  # old callback behind an already updated HA state
    ('sensor.ev_soc', 'unavailable', False, 'surplus'),
    ('sensor.ev_soc', '101', False, None),
    ('sensor.vehicle_selector', '41', False, 'economic'),
    ('device_tracker.ev', 'away', False, None),
    ('device_tracker.shared_ev', 'away', True, None),
    ('device_tracker.shared_ev', 'unavailable', True, None),
    ('sensor.ev_soc', 'nan', False, None),
])
def test_trip_listener_preserves_live_allocation_for_soc_and_advisory_presence(entity, value, retain, policy):
    tree = ast.parse((ROOT / 'coordinator.py').read_text())
    callback = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == '_history_input_changed')
    queued = []
    allocation = {'car': [2218.9]}
    published = object()
    coordinator = types.SimpleNamespace(_use_historical_ev_data=True, _enabled=True,
        _historical_ev_generation=0, _historical_ev_forecasts={'car': 1}, _historical_ev_plans={'car': 1},
        _last_ev_charge_by_vehicle_w=allocation, _last_ev_charge_schedule_updated=published,
        _historical_ev_soc_only_entities=frozenset({'sensor.ev_soc'}),
        _historical_ev_advisory_presence_entities=frozenset({'device_tracker.shared_ev'}),
        _standalone_solar_soc_policy=lambda entity: policy,
        _schedule_settings_reoptimization=lambda: queued.append(True))
    observed = []
    coordinator._record_historical_ev_invalidation = lambda event, old, new, **kw: observed.append(
        (old.state, new.state, kw['keep_live_allocation']))
    from threading import Event
    active = coordinator._active_optimization_run = types.SimpleNamespace(
        tracking_ev_inputs=True, superseded=Event(), ev_timing={})
    namespace = {'self': coordinator}
    numeric_soc = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                       and node.name == '_historical_ev_numeric_soc')
    numeric_soc.decorator_list = []
    exec(compile(ast.Module(body=[numeric_soc], type_ignores=[]), '<trip telemetry>', 'exec'), namespace)
    coordinator._historical_ev_numeric_soc = namespace[numeric_soc.name]
    exec(compile(ast.Module(body=[callback], type_ignores=[]), '<trip listener>', 'exec'), namespace)
    old = 'home' if entity.startswith('device_tracker.') else '40'
    age = timedelta(seconds=5 if value == '41' else 600)
    event = types.SimpleNamespace(data={'entity_id': entity, 'old_state': state(old, NOW-age), 'new_state': state(value)})
    if value == '39':
        coordinator.hass = types.SimpleNamespace(states=types.SimpleNamespace(
            get=lambda _: state('45', NOW + timedelta(seconds=1))))
    asyncio.run(namespace[callback.name](event))
    changed = value != old and value != '39'
    advisory = changed and retain and entity == 'sensor.ev_soc' and policy is not None
    discarded = changed and not advisory
    assert active.superseded.is_set() == discarded
    assert coordinator._historical_ev_generation == int(discarded)
    assert bool(coordinator._historical_ev_plans) is (not discarded)
    assert queued == ([True] if discarded or advisory and policy == 'economic' else [])
    assert observed == ([(old, value, retain)] if changed else [])
    assert coordinator._last_ev_charge_by_vehicle_w is (allocation if retain else None)
    assert coordinator._last_ev_charge_schedule_updated is (published if retain else None)
