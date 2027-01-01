"""Publish only the final reconciled plan, including reserve and resource reruns.

Structural checks protect both overlay chains. Behavioral checks suspend the
actual orchestration at its await points and verify concurrent readers retain
the preceding committed plan, including when the rerun fails or is cancelled.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import logging
import importlib
import math
import re
import runpy
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from types import MethodType, ModuleType, SimpleNamespace
from pathlib import Path
from typing import Any, Callable, Coroutine, cast

import pytest


ROOT = Path(__file__).resolve().parent.parent
COORDINATOR_PATH = (
    ROOT / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
)


def _export_buyback_observer(estimator):
    module = ast.parse(COORDINATOR_PATH.read_text())
    [recorder] = [node for node in ast.walk(module) if isinstance(node, ast.FunctionDef)
                  and node.name == "_record_export_buyback"]
    # Mirror the shipped clock imports; injecting a time module hid a live NameError.
    clocks = [node for node in module.body if
              (isinstance(node, ast.ImportFrom) and node.module == 'time') or
              (isinstance(node, ast.Import) and any(alias.name == 'time' for alias in node.names))]
    namespace = {"estimate_export_buyback": estimator, "_LOGGER": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[*clocks, recorder], type_ignores=[]), str(COORDINATOR_PATH), "exec"), namespace)
    return namespace["_record_export_buyback"]


def test_export_buyback_estimate_counts_only_later_import_before_refill(caplog):
    estimator = runpy.run_path(str(COORDINATOR_PATH.with_name("export_buyback.py")))["estimate_export_buyback"]
    purchases = [1000, 1000, 3000, 1000, 4000, 0, 1200]
    sales = [4000, 0, 0, 0, 0, 500, 0]
    buy_prices = [.31, .05, .31, .51, .31, .31, .31]
    sell_prices = [.08] * len(purchases)
    charge = [0, 0, 0, 0, 4000, 0, 0]
    valid = [True] * 5 + [False, True]
    assert estimator(sales, purchases, charge, buy_prices, sell_prices, .5, valid) == (2.0, .56)
    assert estimator(sales, purchases, charge, buy_prices, sell_prices[:-1], .5, valid) is None

    observe = _export_buyback_observer(estimator)
    timestamps = [datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=30*i)
                  for i in range(len(purchases))]
    actions = [SimpleNamespace(timestamp=ts, battery_charge_w=w) for ts, w in zip(timestamps, charge)]
    result = SimpleNamespace(feasible=True, degraded=False, lp_stats={}, battery_to_grid_w=sales,
                             grid_import_w=purchases, schedule=SimpleNamespace(actions=actions))
    site = SimpleNamespace(_config=SimpleNamespace(interval_minutes=30), _last_optimizer_price_valid_slots=valid)
    observe(site, result, timestamps[::-1], buy_prices, sell_prices)
    assert not result.lp_stats
    observe(site, result, timestamps, buy_prices, sell_prices)
    observe(site, result, timestamps, buy_prices, sell_prices)
    assert result.lp_stats == {"export_bought_back_kwh": 2.0, "export_bought_back_cost": .56}
    assert sum("adopted plan exports battery energy" in rec.message for rec in caplog.records) == 1


# Disable Idle is solver-native. These are the remaining physical overlays,
# in the order _run_optimization applies them before one reconciliation.
_OVERLAY_CALL_MARKERS = (
    "self._spread_import_schedule(",
    "self._spread_export_schedule(",
    "self._bridge_short_export_gaps(",
    "self._apply_offgrid_overlay(",
)


def _run_optimization_source() -> str:
    source = COORDINATOR_PATH.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == "OptimizationCoordinator":
            for child in node.body:
                if (
                    isinstance(child, ast.AsyncFunctionDef)
                    and child.name == "_run_optimization"
                ):
                    segment = ast.get_source_segment(source, child)
                    assert segment is not None
                    return segment
    raise AssertionError("_run_optimization not found")


def _schedule_preparation_source(method_source: str) -> str:
    """Find the local overlay helper shared by the initial solve and rerun."""
    source = textwrap.dedent(method_source)
    tree = ast.parse(source)
    [helper] = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_prepare_schedule"
    ]
    segment = ast.get_source_segment(source, helper)
    assert segment is not None
    return segment


def _bind_reserve_policy(subject):
    tree = ast.parse(COORDINATOR_PATH.read_text())
    coordinator = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                       and node.name == 'OptimizationCoordinator')
    names = {
        '_prepare_auto_reserve_recommendation', '_apply_auto_reserve_recommendation',
        '_auto_reserve_inputs', '_recommended_auto_reserve_ratio', '_force_discharge_reserve_floor',
        '_committed_export_bridge_floor',
    }
    methods = [node for node in coordinator.body if isinstance(node, ast.FunctionDef)
               and node.name in names]
    namespace: dict[str, Any] = {'OptimizerResult': object, 'math': math, 'Any': Any, 'datetime': datetime,
                                 '_LOGGER': SimpleNamespace(info=lambda *args: None)}
    exec(compile(ast.Module(body=list(methods), type_ignores=[]), str(COORDINATOR_PATH), 'exec'), namespace)
    for method in methods:
        setattr(subject, method.name, MethodType(namespace[method.name], subject))


def test_override_chain_blocks_are_present_and_ordered():
    """Both solves must use the shared overlays before external planning."""
    method_source = _run_optimization_source()
    helper = _schedule_preparation_source(method_source)
    solution = ast.parse(textwrap.dedent(method_source))
    calls = [
        node for node in ast.walk(solution)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_prepare_schedule"
    ]
    assert [ast.unparse(call) for call in sorted(calls, key=lambda call: call.lineno)] == [
        "_prepare_schedule(result, reference_reserve_floor)",
        "_prepare_schedule(rerun_result, applied_reserve_floor)",
    ]
    assert method_source.index(
        "result, _ = _prepare_schedule(rerun_result, applied_reserve_floor)"
    ) < method_source.index("await self._prepare_external_energy_plan(")
    positions = [helper.index(marker) for marker in _OVERLAY_CALL_MARKERS]
    assert positions == sorted(positions)


def test_current_schedule_committed_once_after_every_planning_stage():
    method_source = _run_optimization_source()
    helper = _schedule_preparation_source(method_source)
    assert re.search(r"self\._current_schedule\s*=", helper) is None
    assert re.search(r"self\._last_optimizer_result\s*=", helper) is None

    for field in ("_current_schedule", "_last_optimizer_result", "_last_update_time",
                  "_last_diagnostic_plan_trace_id", "_last_published_optimizer_parameters"):
        assignments = list(re.finditer(rf"self\.{field}\s*=", method_source))
        assert len(assignments) == 1
        assert assignments[0].start() > method_source.index(
            "await self._prepare_external_energy_plan("
        )


def test_result_schedule_reconciled_exactly_once_per_chain():
    """The canonical finalizer is the only result/schedule mutation surface."""
    helper = _schedule_preparation_source(_run_optimization_source())
    assert helper.count("self._optimizer.reconcile_result_with_schedule(") == 1
    assert re.search(r"result\.schedule\s*=", helper) is None
    last_overlay_call = max(helper.index(marker) for marker in _OVERLAY_CALL_MARKERS)
    reconcile = helper.index("self._optimizer.reconcile_result_with_schedule(")
    assert reconcile > last_overlay_call


def test_overlay_calls_thread_a_local_variable_not_self_current_schedule():
    """Each overlay call in the chain must read/write a local ``schedule``
    variable, not self._current_schedule directly — otherwise
    self._current_schedule is visible (and mutated) mid-chain to any
    concurrent reader even though the final assignment is deduplicated.
    """
    helper = _schedule_preparation_source(_run_optimization_source())
    for marker in _OVERLAY_CALL_MARKERS:
        call_start = helper.index(marker)
        line_start = helper.rfind("\n", 0, call_start) + 1
        lhs = helper[line_start:call_start]
        assert lhs.strip() == "schedule =", f"{marker} assignment target: {lhs!r}"


def test_auto_apply_bridge_uses_one_frozen_reference_across_both_solves():
    """Ticket #286: the applied solve must not redefine the manual bridge."""
    method_source = _run_optimization_source()
    helper = _schedule_preparation_source(method_source)
    capture = helper.index("self._reference_export_bridge_windows(")
    spread = helper.index("self._spread_export_schedule(")
    assert capture < spread
    assert re.search(r"self\._merge_export_protection_floors\(\s*modeled_floors or reserve_floor,", helper)
    assert 'modeled_floors = getattr(result, "modeled_export_reserve_floor_slots", None)' in helper
    assert "export_reserve_floor=post_solve_export_floor" in helper
    assert "authoritative_reserve_floor=post_solve_export_floor" in helper
    first_solve = method_source.index("result, reference_export_windows = _prepare_schedule(")
    capture_recommendation = method_source.index("self._set_forecast_bridge_reserve_recommendation(")
    applied_solve = method_source.index("result, _ = _prepare_schedule(")
    restore_recommendation = method_source.index("final_recommendation.update(reference_reserve_semantics)")
    assert first_solve < capture_recommendation < applied_solve < restore_recommendation
    assert method_source.count("self._set_forecast_bridge_reserve_recommendation(") == 1


def test_spread_export_uses_effective_bonus_prices_in_both_solve_chains():
    """Ticket #319: post-solve spreading must retain provider bonus boundaries."""
    method_source = _run_optimization_source()
    helper = _schedule_preparation_source(method_source)

    derivation = method_source.index(
        "spread_export_prices = self._spread_export_prices_for_run("
    )
    assert derivation < method_source.index("schedule = result.schedule")
    assert helper.count("export_prices=spread_export_prices") == 1


def _publication_pipeline(*, rerun=True, rollover_prepared=None, rollover_results=None,
                          package="power_sync.optimization", joint_selector=None,
                          solve_inputs=None):
    """Execute the real post-solve orchestration, with only its inputs faked."""
    method = ast.parse(textwrap.dedent(_run_optimization_source())).body[0]
    body = next(node.body for node in method.body if isinstance(node, ast.Try))
    start = next(i for i, node in enumerate(body)
                 if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "used_reference_override"
                         for target in node.targets))
    end = next(i for i, node in enumerate(body[start:], start)
               if isinstance(node, ast.If)
               and isinstance(node.test, ast.Call)
               and isinstance(node.test.func, ast.Attribute)
               and node.test.func.attr == "isEnabledFor")
    function = ast.parse(
        "async def pipeline(self, result, _run_optimizer_once, resolved_parameters):\n"
        "    parallel_reserve = None\n"
        "    reserve_inputs = self._auto_reserve_inputs()\n"
    ).body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    function.body.append(copy.deepcopy(next(n for n in body if isinstance(n, ast.FunctionDef)
                                            and n.name == '_discard_plan')))
    function.body.extend(copy.deepcopy(body[start:end]))
    namespace: dict[str, object] = dict.fromkeys((
        "import_prices", "export_prices", "spread_import_blocked", "solar_forecast",
        "load_forecast", "battery_export_allowed", "spread_export_prices",
        "cost_neutral_export_prices", "schedule_timestamps", "native_home_load_w",
        "cost_neutral_import_prices", "battery_charge_blocked", "cost_neutral_slots",
        "priority_export_slots", "profit_max_solar_export_slots",
    ), [])
    namespace.update(solve_reserve_override=0.0 if rerun else None, soc=0.8, reference_reserve_floor=0.0,
                     idle_import=None, overnight_loss_kw=0.0, custom_import_dependencies=None,
                     __package__=package, DOMAIN="power_sync",
                     manual_control_projection=None, octopus_revision=None,
                     cost_neutral_cap=None, cost_neutral_forecast_import_cost=None,
                     cost_neutral_fixed_cost_allowance=None, cost_neutral_plan=None,
                     cost_neutral_import_prices=[], cost_neutral_export_prices=[],
                     solve_timestamp=None, historical_ev_generation=0, smart_availability_generation=0,
                     lifecycle_generation=0, cost_neutral_status={},
                     planning_run=SimpleNamespace(check_current=lambda: None),
                     OptimizerPlanSuperseded=type('OptimizerPlanSuperseded', (Exception,), {}),
                     _LOGGER=logging.getLogger(__name__),
                     rollover_prepared=rollover_prepared, rollover_results=rollover_results or {},
                     joint_selector=joint_selector, joint_forecast_settings=None,
                     manual_control_payload=None, external_ev_load_w=None,
                     fixed_ev_load_w=None, ev_policy_diagnostics=None,
                     smart_schedule_ev_load_w=None, price_level_expected_ev_load_w=None,
                     price_level_projection_payload=None, regression_recorder=None,
                     diagnostic_observer=None,
                     published_grid_export_limits_w=None,
                     amber_trade_rates={}, amber_shadow_inputs={}, timedelta=timedelta,
                     dt_util=SimpleNamespace(now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc)))
    namespace.update(solve_inputs or {})
    namespace['derive_solar_forecast_provenance'] = runpy.run_path(
        str(COORDINATOR_PATH.with_name('solar_provenance.py')),
    )['derive_solar_forecast_provenance']
    full_source = ast.parse(COORDINATOR_PATH.read_text(encoding='utf-8'))
    coordinator = next(node for node in full_source.body if isinstance(node, ast.ClassDef)
                       and node.name == 'OptimizationCoordinator')
    amber_methods = [node for node in coordinator.body if isinstance(node, ast.FunctionDef)
                     and node.name in {'_uses_amber_battery_export_repricing', '_amber_current_trade_rates'}]
    assert len(amber_methods) == 2
    exec(compile(ast.fix_missing_locations(ast.Module(body=[*amber_methods, function], type_ignores=[])),
                 str(COORDINATOR_PATH), "exec"), namespace)
    pipeline = namespace["pipeline"]
    assert callable(pipeline)
    invoke = cast(Callable[..., Coroutine[Any, Any, bool | None]], pipeline)

    async def call(owner, *args):
        for method in amber_methods:
            fn = namespace[method.name]
            assert callable(fn)
            from types import MethodType

            setattr(owner, method.name, MethodType(fn, owner))
        return await invoke(owner, *args)

    return call


@pytest.mark.parametrize(("rerun", "failure_stage"), [
    (True, None), (True, "reserve"), (True, "external"), (True, "cancel"),
    (True, "scoped_reserve"),
    (False, None), (False, "external"), (False, "smart_change"), (True, "smart_selector_changed"),
    (True, "rollover_stale"), (True, "rollover_unproven"), (True, "rollover_price"),
    (True, "rollover_discovery_cloud"), (True, "rollover_paid_hold_unverified"),
    (True, "continuation_waiting"), (True, "economic_pair_replaced"),
    (True, "economic_pair_repriced"), (True, "economic_pair_selector_changed"),
    (True, "economic_pair_fresh"),
    (True, "single_price_repriced"), (True, "single_price_withdrawn"),
    (False, "single_price_settings_changed"), (False, "single_price_unknown"), (False, "single_price_fresh"),
    (True, "single_price_idle_shortfall_superseded"),
    (True, "single_solar_new_episode"), (False, "single_solar_policy_changed"),
    (False, "single_solar_fresh"), (True, "single_solar_settings_changed"),
    (True, "single_price_slot_expired"), (False, "single_solar_slot_expired"),
    (True, "manual_reserve_changed"), (True, "degraded_reserve_rerun"),
    (True, "joint_forecast_other_profile"), (True, "joint_forecast_same_profile_new_episode"),
    (False, "joint_forecast_unknown"), (False, "joint_forecast_fresh"),
    (False, "joint_forecast_price_disabled"), (True, "joint_forecast_solar_changed"),
    (True, "joint_forecast_vehicle_value_changed"),
    (False, "joint_forecast_timing_changed"), (False, "joint_forecast_unrelated_setting"),
    (True, "economic_mode_superseded"), (True, "failed_optional_reserve_replan"),
    (True, "failed_optional_reserve_unproven"),
    (True, "amber_charge_repriced"), (False, "amber_discharge_repriced"),
])
def test_slow_reserve_rerun_never_exposes_an_uncommitted_export(rerun, failure_stage, monkeypatch):
    """A refresh during either await must keep the previously committed plan."""
    async def run():
        old_schedule = SimpleNamespace(actions=["self_consumption"])
        old_result = SimpleNamespace(schedule=old_schedule)
        old_parameters = object()
        resolved_parameters = object()
        rollover_case = (failure_stage or '').startswith('rollover_')
        learned_loss = 0.12 if rollover_case or failure_stage in (None, "smart_change") else 0.0
        old_idle_loss = (old_schedule, {0.0: 0.25}, 0.10)
        reference = SimpleNamespace(schedule=SimpleNamespace(actions=["export"]),
                                    future_export_protection_floor_slots=[], lp_stats={},
                                    modeled_backup_reserve=0.18 if failure_stage == 'failed_optional_reserve_unproven' else 0.2,
                                    feasible=True, degraded=False,
                                    solar_curtailment_w=[1000., 0.],
                                    reserve_recommendation={'suggested_optimizer_reserve_percent': 45})
        final = SimpleNamespace(schedule=SimpleNamespace(actions=["self_consumption", "export"]),
                                future_export_protection_floor_slots=[], lp_stats={},
                                solar_curtailment_w=[1000., 0.],
                                reserve_recommendation={}, feasible=True, degraded=False)
        old_time = datetime(2025, 12, 31, tzinfo=timezone.utc)
        old_quota_commit = (old_schedule, None)
        adopted = []
        observed_buyback = []
        committed_prices = []
        subject = SimpleNamespace(
            _enabled=True, _lifecycle_generation=0,
            _current_schedule=old_schedule, _last_optimizer_result=old_result,
            _committed_custom_import_quota=old_quota_commit,
            _committed_export_bridge=(old_schedule, {0.: .25}),
            _committed_idle_import=(old_schedule, (old_time, 31.0)),
            _committed_idle_loss=old_idle_loss,
            _last_published_optimizer_parameters=old_parameters,
            _last_battery_export_allowed_slots=[False, True],
            _last_priority_export_slots=[False, True],
            _last_profit_max_solar_export_slots=[True, False],
            _last_grid_export_limits_w=[5000., 4000.],
            _last_solar_forecast=[4., 5.], _last_load_forecast=[0.5, 1.],
            _last_planned_solar_forecast=[3., 5.],
            _record_solar_forecast_availability=lambda _: None,
            _last_update_time=old_time, _last_diagnostic_plan_trace_id="old",
            _decision_diagnostic_trace_id="new",
            _config=SimpleNamespace(backup_reserve=0.2), auto_apply_reserve_enabled=rerun,
            _auto_apply_reserve_enabled=rerun, _manual_backup_reserve=0.2,
            _optimizer=SimpleNamespace(reconcile_result_with_schedule=lambda result, schedule, **kw: result),
            _should_spread_import_schedule=lambda: False,
            _should_spread_export_schedule=lambda: False,
            _reference_export_bridge_windows=lambda *args: [],
            _merge_export_protection_floors=lambda *args: [],
            _bridge_short_export_gaps=lambda schedule, *args, **kw: schedule,
            _should_apply_offgrid_overlay=lambda: False,
            _annotate_manual_control_schedule=lambda schedule, *args: schedule,
            _restore_bridged_export_gap_provenance=lambda *args: None,
            _set_forecast_bridge_reserve_recommendation=lambda *args: (
                [.45, .65] if failure_stage == "scoped_reserve" else None),
            _check_committed_export_bridge=lambda *_: {1.: .35},
            _adopt_solved_ev_series=lambda result, **_: adopted.append(result),
            _record_export_buyback=lambda result, *_: observed_buyback.append(result),
            _commit_price_forecast_cache=lambda *args: committed_prices.append(args),
            _reserve_ratio=lambda value, default: default if value is None else value,
            _last_zerohero_bonus_prices=[], _last_zerohero_bonus_cap_kwh=None,
            _last_zerocharge_bonus_prices=[], _last_zerocharge_bonus_cap_kwh=None,
        )
        reserve_writes = []

        def update_config(*, backup_reserve):
            reserve_writes.append(backup_reserve)
            subject._config.backup_reserve = backup_reserve

        subject.update_config = update_config
        _bind_reserve_policy(subject)
        selector = None
        slot_start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        slot_end = slot_start + timedelta(minutes=5)
        now = slot_end - timedelta(seconds=10)
        amber_side = (failure_stage.split('_')[1] if failure_stage in
                      ('amber_charge_repriced', 'amber_discharge_repriced') else None)
        if amber_side:
            subject.battery_system = 'sigenergy'
            subject._is_dynamic_pricing = True
            subject._electricity_provider = lambda: 'amber'
            subject._config.interval_minutes = 5
            subject._get_active_force_state = lambda: {'active': True, 'scope': 'optimizer', 'type': amber_side}
            subject._get_current_action = lambda: old_schedule.actions[0]
            subject._amber_trade_kind = lambda _: None
            rates = {'general': 9., 'feedIn': None} if amber_side == 'charge' else {'general': None, 'feedIn': -9.}
            subject._settled_slot_price_cents = lambda at, channel: rates[channel] if at == slot_start else None
        live: dict[str, Any] = {}
        pair = {}
        package = "power_sync.optimization"
        economic_pair = (failure_stage or '').startswith('economic_pair_')
        single_price = (failure_stage or '').startswith('single_price_')
        single_solar = (failure_stage or '').startswith('single_solar_')
        single_opportunity = single_price or single_solar
        joint_forecast = (failure_stage or '').startswith('joint_forecast_')
        joint_selector = None
        joint_forecast_settings = None
        if failure_stage == "smart_selector_changed" or economic_pair or single_opportunity or joint_forecast:
            # Import the real pure selector resolver without loading another
            # test module's process-wide Home Assistant stubs.
            root = "_atomicity_power_sync"
            component = COORDINATOR_PATH.parents[1]
            for name, path in ((root, component),
                               (f"{root}.automations", component / "automations"),
                               (f"{root}.optimization", component / "optimization")):
                stub = ModuleType(name)
                stub.__path__ = [str(path)]
                monkeypatch.setitem(sys.modules, name, stub)
            package = f"{root}.optimization"
            binding = importlib.import_module(f"{root}.automations.shared_loadpoint")
            entity = "sensor.connected_vehicle"
            selector = SimpleNamespace(state="tank", last_changed=old_time)
            subject.hass = SimpleNamespace(states=SimpleNamespace(get={entity: selector}.get))
            subject.config_entry = SimpleNamespace(data={}, options={
                "generic_charger_enabled": True,
                "shared_loadpoint_connected_vehicle_entity": entity,
                "shared_loadpoint_profile_a_name": "Tank",
                "shared_loadpoint_profile_a_state": "tank",
                "shared_loadpoint_profile_b_name": "Other",
                "shared_loadpoint_profile_b_state": "other",
            })
            assert binding.resolve_active_shared_profile(subject.hass, subject.config_entry) == "shared_ev_profile_a"
            if economic_pair or single_opportunity:
                const = ModuleType(f"{root}.const")
                const.__dict__["DOMAIN"] = "power_sync"
                monkeypatch.setitem(sys.modules, const.__name__, const)
                subject.config_entry.entry_id = 'entry'
                subject.config_entry.options.update(
                    solar_opportunistic_policy='economic', price_level_timing='optimize_timing')
                live = {'amber_prices': {'import_cents': 12}}
                subject.hass.data = {'power_sync': {'entry': live}}
                pair = {'mode': 'price_level_recovery', 'profile': 'shared_ev_profile_a',
                        'decided_at': now,
                        'selection_changed': old_time, 'price_cents': 12,
                        'solar_arbitrated': True, 'solar_config': {}, 'price_config': {},
                        'economic_solar': (4., 1.4, .5, .45, .2, False, 0.)}
                if single_opportunity:
                    pair.pop('economic_solar')
                    pair['solar_arbitrated'] = False
                    if single_price:
                        pair['price_config'] = {'enabled': True}
                        live['automation_store'] = SimpleNamespace(_data={
                            'price_level_charging': dict(pair['price_config']),
                        })
                        subject.config_entry.options['price_level_timing'] = 'charge_now'
                    else:
                        pair.update(mode='solar_surplus', solar_opportunistic_policy='economic')
                        for key in ('price_cents', 'price_config'):
                            pair.pop(key)
                        pair['solar_config'] = {'enabled': True, 'household_buffer_kw': 0.3}
                        live['automation_store'] = SimpleNamespace(_data={
                            'solar_surplus_config': dict(pair['solar_config']),
                        })
                live['_shared_opportunity_request'] = subject._pending_shared_opportunity = pair
                if failure_stage == 'single_price_idle_shortfall_superseded':
                    pair.update(price_level_timing='charge_now', idle_solar_shortfall='trial')
                    actions = ModuleType(f'{root}.automations.actions')
                    async def read_plant(*_):
                        assert_previous_plan()
                        return {'solar_power': 4200.}
                    actions.__dict__['_get_tesla_live_status'] = read_plant
                    actions.__dict__['_idle_charge_now_site_matches'] = lambda *_: False
                    monkeypatch.setitem(sys.modules, actions.__name__, actions)
                    subject._charge_now_measured_pv_kw = lambda *args, **kwargs: object()
            elif joint_forecast:
                # No live request or Smart plan: only the future Price/Solar
                # envelope binds the candidate site schedule to this episode.
                joint_selector = ("shared_ev_profile_a", entity, old_time)
                subject.config_entry.entry_id = 'entry'
                subject.config_entry.options['price_level_timing'] = 'optimize_timing'
                live['automation_store'] = SimpleNamespace(_data={
                    'price_level_charging': {'enabled': True},
                    'solar_surplus_config': {'enabled': True, 'household_buffer_kw': 0.3},
                    'vehicle_charging_configs': [{
                        'vehicle_id': 'shared_ev_profile_a', 'opportunistic_value': {'fixed_cents': 25},
                    }],
                })
                subject.hass.data = {'power_sync': {'entry': live}}
                projection = importlib.import_module(f'{package}.price_level_projection')
                joint_forecast_settings = projection.shared_forecast_settings_snapshot(subject.config_entry, live)
            else:
                subject._pending_smart_selector = ("shared_ev_profile_a", entity, old_time)

        def assert_previous_plan():
            assert subject._committed_export_bridge == (old_schedule, {0.: .25})
            assert subject._committed_custom_import_quota is old_quota_commit
            assert subject._committed_idle_import == (old_schedule, (old_time, 31.0))
            assert subject._current_schedule is old_schedule
            assert subject._last_optimizer_result is old_result
            assert subject._last_published_optimizer_parameters is old_parameters
            assert subject._last_battery_export_allowed_slots == [False, True]
            assert subject._last_priority_export_slots == [False, True]
            assert subject._last_profit_max_solar_export_slots == [True, False]
            assert subject._last_grid_export_limits_w == [5000., 4000.]
            assert subject._last_solar_forecast == [4., 5.]
            assert subject._last_load_forecast == [0.5, 1.]
            assert subject._last_planned_solar_forecast == [3., 5.]
            assert subject._last_update_time is old_time
            assert subject._last_diagnostic_plan_trace_id == "old"
            assert adopted == []
            assert committed_prices == []
            assert subject._force_discharge_reserve_floor() == 0.2
            assert reserve_writes == []

        async def solve_again(reserve_floor=None, *, export_reserve_floor=None, reserve_worker=None):
            assert export_reserve_floor == ([.45, .65] if failure_stage == "scoped_reserve" else None)
            assert reserve_worker is None
            assert rerun
            await asyncio.sleep(0)
            assert_previous_plan()
            assert reserve_floor == 0.45
            if failure_stage == "reserve":
                raise RuntimeError("reserve solve failed")
            if failure_stage == "cancel":
                raise asyncio.CancelledError()
            if failure_stage in ("degraded_reserve_rerun", "failed_optional_reserve_replan", "failed_optional_reserve_unproven"):
                final.feasible = False
                final.degraded = True
            return final

        superseded = False

        def check_current():
            if superseded:
                raise RuntimeError("economic mode superseded")

        async def external(result, **_):
            nonlocal now, superseded
            await asyncio.sleep(0)
            assert_previous_plan()
            assert subject._committed_idle_loss is old_idle_loss
            if failure_stage == 'economic_mode_superseded':
                superseded = True
            if failure_stage == "external":
                raise RuntimeError("external plan failed")
            if failure_stage == "smart_change":
                subject._smart_availability_generation = 1
            if failure_stage == "manual_reserve_changed":
                subject._manual_backup_reserve = 0.35
            if failure_stage == "smart_selector_changed":
                # Same selected profile after an intervening selector change.
                assert selector is not None
                selector.last_changed = datetime(2026, 1, 1, tzinfo=timezone.utc)
            if failure_stage == 'economic_pair_replaced':
                live['_shared_opportunity_request'] = dict(pair)
            if failure_stage in ('economic_pair_repriced', 'single_price_repriced'):
                live['amber_prices']['import_cents'] = 13
            if failure_stage == 'single_price_unknown':
                live['amber_prices']['import_cents'] = 'unavailable'
            if failure_stage == 'single_price_withdrawn':
                live.pop('_shared_opportunity_request')
            if failure_stage == 'single_price_settings_changed':
                live['automation_store']._data['price_level_charging']['recovery_soc'] = 45
            if failure_stage == 'single_solar_policy_changed':
                subject.config_entry.options['solar_opportunistic_policy'] = 'surplus'
            if failure_stage == 'single_solar_settings_changed':
                live['automation_store']._data['solar_surplus_config']['household_buffer_kw'] = 0.5
            if failure_stage in ('single_price_slot_expired', 'single_solar_slot_expired'):
                now = slot_end
            if failure_stage in ('economic_pair_selector_changed', 'single_solar_new_episode'):
                assert selector is not None
                selector.last_changed = datetime(2026, 1, 1, tzinfo=timezone.utc)
            if failure_stage in ('joint_forecast_other_profile', 'joint_forecast_same_profile_new_episode',
                                  'joint_forecast_unknown'):
                assert selector is not None
                selector.last_changed = datetime(2026, 1, 1, tzinfo=timezone.utc)
                if failure_stage == 'joint_forecast_other_profile':
                    selector.state = 'other'
                if failure_stage == 'joint_forecast_unknown':
                    selector.state = 'unavailable'
            if failure_stage == 'joint_forecast_price_disabled':
                live['automation_store']._data['price_level_charging']['enabled'] = False
            if failure_stage == 'joint_forecast_solar_changed':
                live['automation_store']._data['solar_surplus_config']['household_buffer_kw'] = 0.5
            if failure_stage == 'joint_forecast_vehicle_value_changed':
                live['automation_store']._data['vehicle_charging_configs'][0]['opportunistic_value']['fixed_cents'] = 10
            if failure_stage == 'joint_forecast_timing_changed':
                subject.config_entry.options['price_level_timing'] = 'charge_now'
            if failure_stage == 'joint_forecast_unrelated_setting':
                live['automation_store']._data['unrelated'] = True
            return result, resource_allocation, resource_ledger

        resource_allocation, resource_ledger = object(), object()
        resource_commits = []
        capture_calls = []
        publication_events = []
        recorder = SimpleNamespace(
            record_stage=lambda stage, schedule, **data: capture_calls.append((stage, schedule, data['result'])),
            finish_cycle=lambda outcome: capture_calls.append(outcome),
        )
        async def commit_external(allocation, ledger):
            retain_reference = failure_stage == 'failed_optional_reserve_replan'
            published = final if rerun and not retain_reference else reference
            assert subject._current_schedule is published.schedule
            assert adopted == [published]
            assert subject._force_discharge_reserve_floor() == (0.45 if rerun and final.feasible else 0.2)
            if retain_reference:
                assert published.reserve_recommendation["applied_optimizer_reserve_percent"] == 20
            elif rerun and final.feasible:
                assert published.reserve_recommendation["applied_optimizer_reserve_percent"] == 45
            assert subject._last_battery_export_allowed_slots == [True, False]
            assert subject._last_priority_export_slots == [True, False]
            assert subject._last_profit_max_solar_export_slots == [False, True]
            assert subject._last_grid_export_limits_w == [1000., 2000.]
            assert subject._last_solar_forecast == [2., 3.]
            assert subject._last_load_forecast == [1., 1.5]
            assert subject._last_planned_solar_forecast == [1., 3.]
            assert subject._last_raw_solar_forecast == [2., 3.]
            assert subject._last_solar_curtailment_forecast == [1., 0.]
            assert capture_calls == [('committed', published.schedule, published), 'committed']
            resource_commits.append((allocation, ledger))
        subject._prepare_external_energy_plan = external
        subject._commit_external_energy_plan = commit_external
        async def plan_idle_loss(result, solve, prepare, parameters, loss_kw, **_):
            assert not rollover_case, 'the rollover owns the candidate solve'
            assert parameters is resolved_parameters and loss_kw == learned_loss
            assert_previous_plan()
            assert subject._committed_idle_loss is old_idle_loss
            return result, {1.0: 0.39}
        subject._plan_idle_loss_export_reserve = plan_idle_loss
        subject._schedule_settings_reoptimization = lambda: committed_prices.append('retry')
        rollover = ({}, {}) if rollover_case else None
        private_comparison_rejected = failure_stage in ('rollover_discovery_cloud', 'rollover_paid_hold_unverified')
        if private_comparison_rejected:
            evidence_key = 'price_solar_discovery' if failure_stage == 'rollover_discovery_cloud' else 'running_solar_topup'
            snapshot = {evidence_key: object()}
            rollover = (snapshot, {})
            subject.config_entry = SimpleNamespace(entry_id='entry')
            site = {'_shared_solar_rollover': snapshot}
            subject.hass = SimpleNamespace(data={'power_sync': {'entry': site}})
            async def frozen_measurement_no_longer_valid(*_):
                assert_previous_plan()
                return False
            subject._price_solar_comparison_live = frozen_measurement_no_longer_valid
            subject._running_solar_topup_live = frozen_measurement_no_longer_valid
        commit_calls = []
        def commit_rollover(prepared, winner, result):
            assert_previous_plan()
            commit_calls.append((prepared, winner, result))
            return failure_stage == 'rollover_price' and winner == 'price'
        subject._commit_shared_solar_rollover = commit_rollover
        subject._adopted_shared_price_continuation = {'schedule': old_schedule} if failure_stage == 'continuation_waiting' else None
        subject._shared_price_continuation_waiting = lambda: True
        publish = _publication_pipeline(rerun=rerun, rollover_prepared=rollover, package=package,
            joint_selector=joint_selector,
            solve_inputs={'schedule_timestamps': [slot_start, slot_end],
                          'idle_import': (slot_end, 32.0),
                          'overnight_loss_kw': learned_loss,
                          'amber_trade_rates': {amber_side: (slot_start, 12.)} if amber_side else {},
                          'planning_run': SimpleNamespace(check_current=check_current),
                          **({'solve_reserve_override': None, 'reference_reserve_floor': 0.2}
                             if (failure_stage or '').startswith('failed_optional_reserve_') else {}),
                          'battery_export_allowed': [True, False],
                          'priority_export_slots': [True, False],
                          'profit_max_solar_export_slots': [False, True],
                          'published_grid_export_limits_w': [1000., 2000.],
                          'solar_forecast': [2., 3.], 'load_forecast': [1., 1.5],
                          'raw_solar_forecast': [2., 3.],
                          'adjusted_solar_forecast': [2., 3.],
                          'solver_solar_forecast': [2., 3.],
                          'measured_pv': 1.1 if failure_stage == 'single_price_idle_shortfall_superseded' else None,
                          'idle_shortfall': pair,
                          'regression_recorder': recorder, 'joint_forecast_settings': joint_forecast_settings,
                          'diagnostic_observer': SimpleNamespace(
                              emit=lambda stream, event: publication_events.append((stream, event)),
                          ),
                          'dt_util': SimpleNamespace(now=lambda: now, utcnow=lambda: now)},
            rollover_results={id(final): (final, None if failure_stage == 'rollover_unproven' else 'price')})
        if failure_stage == 'single_price_idle_shortfall_superseded':
            assert await publish(subject, reference, solve_again, resolved_parameters) is False
            assert_previous_plan()
        elif private_comparison_rejected:
            assert await publish(subject, reference, solve_again, resolved_parameters) is False
            assert commit_calls == []
            assert_previous_plan()
            assert '_shared_solar_rollover' not in site
        elif failure_stage in ('rollover_stale', 'rollover_unproven'):
            assert await publish(subject, reference, solve_again, resolved_parameters) is False
            assert commit_calls == [(rollover, None if failure_stage == 'rollover_unproven' else 'price', final)]
            assert_previous_plan()
        elif failure_stage == 'continuation_waiting' or amber_side:
            assert await publish(subject, reference, solve_again, resolved_parameters) is False
            assert_previous_plan()
            if amber_side:
                assert not committed_prices
        elif failure_stage in ('smart_change', 'smart_selector_changed', 'economic_pair_replaced',
                               'economic_pair_repriced', 'economic_pair_selector_changed',
                               'single_price_repriced', 'single_price_withdrawn',
                               'single_price_settings_changed', 'single_price_unknown', 'single_solar_new_episode',
                               'single_solar_policy_changed', 'single_solar_settings_changed',
                               'single_price_slot_expired', 'single_solar_slot_expired',
                               'manual_reserve_changed',
                               'joint_forecast_other_profile', 'joint_forecast_same_profile_new_episode',
                               'joint_forecast_unknown', 'joint_forecast_price_disabled',
                               'joint_forecast_solar_changed', 'joint_forecast_vehicle_value_changed',
                               'joint_forecast_timing_changed'):
            assert await publish(subject, reference, solve_again, resolved_parameters) is False
            if failure_stage in ('single_price_repriced', 'single_price_unknown'):
                assert not committed_prices  # Retrying before EV policy refresh repeats the same veto.
                live = subject.hass.data['power_sync'][subject.config_entry.entry_id]
                assert live['_shared_opportunity_price_recheck'] is subject._pending_shared_opportunity
            else:
                assert committed_prices.pop() == 'retry'
            assert_previous_plan()
            assert subject._committed_idle_loss is old_idle_loss
        elif failure_stage and failure_stage not in ('scoped_reserve', 'rollover_price', 'economic_pair_fresh', 'joint_forecast_fresh',
                                                       'single_price_fresh', 'single_solar_fresh',
                                                       'degraded_reserve_rerun', 'joint_forecast_unrelated_setting',
                                                       'failed_optional_reserve_replan', 'failed_optional_reserve_unproven'):
            error = asyncio.CancelledError if failure_stage == "cancel" else RuntimeError
            with pytest.raises(error):
                await publish(subject, reference, solve_again, resolved_parameters)
            assert_previous_plan()
        else:
            await publish(subject, reference, solve_again, resolved_parameters)
            expected = final if rerun and failure_stage != 'failed_optional_reserve_replan' else reference
            assert subject._current_schedule is expected.schedule
            assert subject._committed_custom_import_quota == (expected.schedule, None)
            assert subject._committed_export_bridge == (expected.schedule, {1.: .35})
            assert subject._committed_idle_import == (expected.schedule, (slot_end, 32.0))
            assert subject._committed_idle_loss == (
                (expected.schedule, {1.0: 0.39}, learned_loss) if learned_loss and not rollover_case else None
            )
            assert subject._last_optimizer_result is expected
            assert subject._last_published_optimizer_parameters is resolved_parameters
            assert subject._last_update_time != old_time
            assert subject._last_diagnostic_plan_trace_id == "new"
            assert adopted == [expected]
            if rollover is not None:
                assert commit_calls == [(rollover, 'price', final)]
            assert len(committed_prices) == 1
        assert resource_commits == ([(resource_allocation, resource_ledger)] if adopted else [])
        assert observed_buyback == adopted
        assert reserve_writes == ([0.45] if adopted and rerun and final.feasible else [])
        expected_reason = {
            'rollover_stale': 'solar_rollover_commit_rejected',
            'continuation_waiting': 'price_continuation_waiting',
            'smart_change': 'smart_availability_changed',
            'smart_selector_changed': 'selector_episode_changed',
            'single_price_slot_expired': 'opportunity_slot_expired',
            'single_price_repriced': 'opportunity_price_changed',
            'single_price_unknown': 'opportunity_price_changed',
            'joint_forecast_price_disabled': 'joint_forecast_settings_changed',
            'amber_charge_repriced': 'amber_trade_price_changed_during_solve',
            'amber_discharge_repriced': 'amber_trade_price_changed_during_solve',
        }.get(failure_stage)
        if expected_reason or adopted:
            assert [event['reason'] for stream, event in publication_events
                    if stream == 'optimizer' and event['event'] == 'optimizer_plan_discarded'] == (
                        [expected_reason] if expected_reason else [])

    asyncio.run(run())
