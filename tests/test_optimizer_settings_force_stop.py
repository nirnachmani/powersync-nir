"""A permission edit must not wait for the next battery plan."""

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from test_optimizer_restore_retry import _execute_coordinator, _self_consumption_action
from test_optimization_price_source import COMPONENT_ROOT, _live_constants, opt_module  # noqa: F401


def _settings_coordinator(opt_module, force_type):
    battery = SimpleNamespace(
        restore_normal=AsyncMock(return_value=True),
        set_self_consumption_mode=AsyncMock(return_value=True),
        force_charge=AsyncMock(return_value=True),
        force_discharge=AsyncMock(return_value=True),
    )
    coord = _execute_coordinator(opt_module, battery)
    coord._entry = None  # Hardware and HA option persistence are outside this harness.
    coord.battery_system = "sigenergy"
    coord._enabled = True
    coord._optimizer = None
    coord._execute_lock = asyncio.Lock()
    coord._optimization_lock = asyncio.Lock()
    # Exercise real ownership resolution and execution, not an injected force getter.
    del coord._get_active_force_state
    coord._optimizer_force_state = {
        "active": True, "source": "optimizer", "scope": "optimizer",
        "type": force_type, "power_w": 5000,
        "started_at": datetime.now(timezone.utc),
    }
    coord._current_schedule = None
    coord._get_current_action = lambda: None
    coord._last_executed_action = "charge" if force_type == "charge" else "export"
    coord._last_executed_planned_action = coord._last_executed_action
    coord._schedule_has_future_action = lambda *_: True
    coord._get_battery_state = AsyncMock(return_value=(0.5, 13500))
    coord._grid_charge_soc_cap_reached = AsyncMock(return_value=(False, 0.5, 1.0))
    coord._should_block_export_for_demand = lambda: False
    coord._is_in_demand_window = lambda: False
    coord._minutes_to_demand_start = lambda: None
    coord.hass.config_entries = SimpleNamespace(async_update_entry=lambda *_, **__: None)
    tasks = {}

    def spawn(coro, name):
        task = asyncio.create_task(coro, name=name)
        tasks[name] = task
        return task

    coord.hass.async_create_background_task = spawn
    coord.async_set_updated_data = lambda _: None
    coord.get_api_data = lambda: {}
    coord._schedule_settings_reoptimization = lambda: None
    return coord, battery, tasks


async def _join_tasks(tasks):
    await asyncio.gather(*tasks.values())


@pytest.mark.parametrize(("force_type", "settings"), [
    ("discharge", {"block_battery_export": True}),
    ("charge", {"allow_grid_charge": False}),
])
def test_permission_edit_stops_latched_sigenergy_force_without_plan_or_solve_lock(opt_module, force_type, settings):
    async def run():
        coord, battery, tasks = _settings_coordinator(opt_module, force_type)
        async with coord._optimization_lock:
            assert (await coord.set_settings(settings))["success"]
            await asyncio.wait_for(_join_tasks(tasks), timeout=1)
            battery.restore_normal.assert_awaited_once_with(confirm=True)
        assert not coord._get_active_force_state()["active"]

    asyncio.run(run())


def test_disabling_grid_charge_fences_a_stale_charge_at_dispatch(opt_module):
    async def run():
        coord, battery, tasks = _settings_coordinator(opt_module, "charge")
        coord._optimizer_force_state.clear()
        stale = _self_consumption_action()
        stale.action = "charge"
        stale.power_w = 5000
        await coord.set_settings({"allow_grid_charge": False})
        await _join_tasks(tasks)
        await coord._execute_optimizer_action(stale)
        battery.force_charge.assert_not_awaited()
        assert coord._last_executed_action == "self_consumption"

    asyncio.run(run())


@pytest.mark.parametrize("final_owner", ["optimizer", "user", "allowed", "monitoring"])
def test_queued_stop_rechecks_live_ownership_and_setting_after_command(opt_module, final_owner):
    async def run():
        coord, battery, tasks = _settings_coordinator(opt_module, "discharge")
        coord._optimizer_force_state["active"] = False
        async with coord._execute_lock:
            await coord.set_settings({"block_battery_export": True})
            assert len(tasks) == 1
            coord._optimizer_force_state["active"] = True  # Write ACK arrived.
            if final_owner == "user":
                coord._force_state_getter = lambda: {"active": True, "source": "user", "type": "charge"}
            elif final_owner == "allowed":
                await coord.set_settings({"block_battery_export": False})
            elif final_owner == "monitoring":
                coord._monitoring_mode_active = lambda: True
        await _join_tasks(tasks)
        assert battery.restore_normal.await_count == (final_owner == "optimizer")
        battery.set_self_consumption_mode.assert_not_awaited()

    asyncio.run(run())


def test_unconfirmed_restore_preserves_force_for_a_later_dispatch(opt_module):
    async def run():
        coord, battery, tasks = _settings_coordinator(opt_module, "charge")
        battery.restore_normal.side_effect = [False, True]
        await coord.set_settings({"allow_grid_charge": False})
        await _join_tasks(tasks)
        assert coord._get_active_force_state()["active"]
        assert coord._last_executed_action == "charge"
        await coord._execute_optimizer_action(_self_consumption_action())
        assert not coord._get_active_force_state()["active"]
        assert battery.restore_normal.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize(("settings", "committed", "dropped"), [
    ({"block_battery_export": True}, False, True),
    ({"min_export_price": 12}, False, True),
    ({"allow_grid_charge": False}, False, True),
    ({"block_battery_export": False}, False, False),
    ({"block_battery_export": True}, True, False),
])
def test_settings_supersede_only_unfinished_solve_with_old_config(opt_module, settings, committed, dropped):
    async def run():
        coord, _battery, tasks = _settings_coordinator(opt_module, "discharge")
        coord._optimizer_force_state.clear()
        planning = import_module("power_sync.optimization.planning_run").OptimizationRun()
        planning.committed = committed
        coord._active_optimization_run = planning
        assert (await coord.set_settings(settings))["success"]
        await _join_tasks(tasks)
        assert planning.superseded.is_set() is dropped
        assert tasks == {}

    asyncio.run(run())


@pytest.mark.parametrize(("changed", "enabled"), [(True, True), (False, True), (True, False)])
def test_settings_switch_supersedes_before_replanning(changed, enabled):
    path = Path(__file__).resolve().parents[1] / "custom_components/power_sync/switch.py"
    function = next(node for node in ast.parse(path.read_text()).body
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "_reoptimize_if_enabled")
    namespace: dict[str, Any] = {"Any": Any}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    order = []

    async def replan():
        order.append("replan")

    coord = SimpleNamespace(enabled=enabled, force_reoptimize=replan,
                            supersede_unfinished_solve=lambda: order.append("supersede"))
    asyncio.run(namespace[function.name](coord, changed))
    assert order == (["supersede", "replan"] if changed and enabled else [])


@pytest.mark.parametrize("disable_grid_charge", [False, True])
def test_sigenergy_charge_refresh_rechecks_permission_after_soc_read(opt_module, monkeypatch, disable_grid_charge):
    async def run():
        coord, battery, tasks = _settings_coordinator(opt_module, "charge")
        now = datetime(2026, 5, 3, 8, 30, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
        monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)
        action = opt_module.ScheduleAction(now, "charge", 5000, battery_charge_w=5000)
        coord._current_schedule = SimpleNamespace(actions=[action])
        coord._get_current_action = lambda: action
        coord._set_optimizer_force_state("charge", 30, 5000)
        coord._optimizer_force_state["hardware_expires_at"] = now + timedelta(minutes=1)
        coord._config.grid_charge_soc_cap = .90
        coord.energy_coordinator = SimpleNamespace(data={"battery_level": 50})
        reading_soc, resume = asyncio.Event(), asyncio.Event()
        del coord._grid_charge_soc_cap_reached
        read_cap = coord._grid_charge_soc_cap_reached

        async def pause_after_soc_read():
            result = await read_cap()
            assert result == (False, .50, .90)
            reading_soc.set()
            await resume.wait()
            return result

        coord._grid_charge_soc_cap_reached = pause_after_soc_read

        task = asyncio.create_task(coord._execute_current_action_and_publish(action))
        try:
            await asyncio.wait_for(reading_soc.wait(), 1)
            assert coord._execute_lock.locked()
            assert coord._get_active_force_state()["active"]
            battery.force_charge.assert_not_awaited()
            assert (await coord.set_settings({"allow_grid_charge": not disable_grid_charge}))["success"]
            battery.restore_normal.assert_not_awaited()  # Hardware lock still belongs to refresh.
        finally:
            resume.set()
            await asyncio.wait_for(task, 1)
            await asyncio.wait_for(_join_tasks(tasks), 1)

        if disable_grid_charge:
            battery.force_charge.assert_not_awaited()
            battery.restore_normal.assert_awaited_once_with(confirm=True)
            assert not coord._get_active_force_state()["active"]
        else:
            battery.force_charge.assert_awaited_once()
            assert battery.force_charge.call_args.kwargs["_extend_hardware"] is True
            assert battery.force_charge.call_args.kwargs["power_w"] == 5000
            battery.restore_normal.assert_not_awaited()
            assert coord._get_active_force_state()["scope"] == "optimizer"

    asyncio.run(run())


def _planning_race_coordinator(opt_module, monkeypatch):
    monkeypatch.setitem(sys.modules, "power_sync.const", _live_constants())
    automations = ModuleType("power_sync.automations")
    automations.__path__ = [str(COMPONENT_ROOT / "automations")]
    monkeypatch.setitem(sys.modules, automations.__name__, automations)
    actions = ModuleType("power_sync.automations.actions")
    vars(actions).update(_dynamic_ev_state={}, _running_price_continuation=lambda *_: None,
                         _shared_smart_intent=lambda *_: None, manual_ev_preserve_active=lambda *_: False)
    monkeypatch.setitem(sys.modules, actions.__name__, actions)
    planner = ModuleType("power_sync.automations.ev_charging_planner")
    vars(planner).update(get_price_level_executor=lambda: None, get_auto_schedule_executor=lambda: None)
    monkeypatch.setitem(sys.modules, planner.__name__, planner)
    now = datetime(2026, 5, 3, 8, 30, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(opt_module.dt_util, "as_local", lambda value: value.astimezone(timezone.utc), raising=False)
    entry = SimpleNamespace(entry_id="site", data={}, options={"electricity_provider": "amber"})
    runtime = {"sigenergy_export_limit_owner": "normal", "sigenergy_curtailment_state": "normal"}
    battery = SimpleNamespace(force_charge=AsyncMock(return_value=True), restore_normal=AsyncMock(return_value=True))

    async def executor_job(func, *args):
        return func(*args)

    hass = SimpleNamespace(
        data={"power_sync": {entry.entry_id: runtime}},
        config=SimpleNamespace(time_zone="UTC", currency="AUD"),
        states=SimpleNamespace(get=lambda _: None), async_add_executor_job=executor_job,
        config_entries=SimpleNamespace(async_update_entry=lambda *_, **__: None),
    )
    coord = opt_module.OptimizationCoordinator(hass, entry.entry_id, "sigenergy", battery, entry=entry)
    coord.config_entry = entry
    coord._enabled = True
    coord._battery_specs_source = "configured"
    coord._config.horizon_hours = 3
    coord._config.battery_capacity_wh = 10000
    coord._config.max_charge_w = coord._config.max_discharge_w = 5000
    coord._optimizer = opt_module.BatteryOptimizer(
        capacity_wh=10000, max_charge_w=5000, max_discharge_w=5000,
        efficiency=1.0, backup_reserve=.2, hardware_reserve=.2, interval_minutes=5, horizon_hours=3,
    )
    coord._executor = SimpleNamespace(battery_controller=battery)
    coord._get_battery_state = AsyncMock(return_value=(.30, 10000))
    coord._energy_telemetry_ready = lambda: True
    coord._get_solar_forecast = AsyncMock(return_value=[0.0] * 36)
    coord._get_load_forecast = AsyncMock(return_value=[1000.0] * 36)
    coord._get_price_forecast = AsyncMock(return_value=([-.10] * 6 + [.80] * 30, [0.0] * 36))
    coord._record_solar_forecast_monitor = lambda *_: None
    # Observe the requested replacement separately; this test owns one solve.
    replans = []
    coord._schedule_settings_reoptimization = lambda: replans.append(True)
    published = []
    coord.async_set_updated_data = published.append
    return coord, battery, runtime, published, replans


@pytest.mark.parametrize("stage", ["before_adoption", "committed", "committed_manual_owner"])
def test_settings_race_at_real_plan_adoption_and_dispatch(opt_module, monkeypatch, stage):
    async def run():
        coord, battery, runtime, published, replans = _planning_race_coordinator(opt_module, monkeypatch)
        candidate_ready, resume = asyncio.Event(), asyncio.Event()
        prepared, commands = [], []
        previous = SimpleNamespace(actions=[])
        coord._current_schedule = previous
        original_prepare = coord._prepare_external_energy_plan
        original_commit = coord._commit_external_energy_plan
        execute = coord._execute_optimizer_action

        async def prepare(result, **kwargs):
            prepared.append(result)
            if stage == "before_adoption":
                candidate_ready.set()
                await resume.wait()
            return await original_prepare(result, **kwargs)

        async def commit(*args):
            if stage != "before_adoption":
                candidate_ready.set()
                await resume.wait()
            await original_commit(*args)

        async def dispatch(action, **kwargs):
            commands.append(action)
            await execute(action, **kwargs)

        coord._prepare_external_energy_plan = prepare
        coord._commit_external_energy_plan = commit
        coord._execute_optimizer_action = dispatch
        task = asyncio.create_task(coord._run_optimization(force=True))
        owner = {"active": True, "source": "user", "type": "charge", "power_w": 2100}
        try:
            await asyncio.wait_for(candidate_ready.wait(), 2)
            result, = prepared
            assert result.feasible and not result.degraded and result.solver_used == "highs"
            assert result.schedule.actions[0].action == "charge"
            assert coord._current_schedule is (previous if stage == "before_adoption" else result.schedule)
            assert not published and not commands
            if stage == "committed_manual_owner":
                coord._force_state_getter = lambda: owner
                runtime["sigenergy_export_limit_owner"] = "manual_force"
            settings = {"allow_grid_charge": False} if stage == "before_adoption" else {"min_export_price": 12}
            assert (await coord.set_settings(settings))["success"]
        finally:
            resume.set()
            adopted = await asyncio.wait_for(task, 2)

        assert replans == [True]
        battery.restore_normal.assert_not_awaited()
        if stage == "before_adoption":
            assert (
                adopted, coord._current_schedule is previous, len(published), len(commands),
                battery.force_charge.await_count,
            ) == (False, True, 0, 0, 0)
            assert coord._last_optimizer_result is None
        else:
            assert adopted is True
            assert coord._current_schedule is result.schedule and coord._last_optimizer_result is result
            assert len(published) == 1 and commands == [result.schedule.actions[0]]
            if stage == "committed_manual_owner":
                battery.force_charge.assert_not_awaited()
                assert coord._get_active_force_state()["source"] == "user" and owner["power_w"] == 2100
                assert runtime["sigenergy_export_limit_owner"] == "manual_force"
            else:
                battery.force_charge.assert_awaited_once()
                assert battery.force_charge.call_args.kwargs["power_w"] > 0
                assert coord._get_active_force_state()["scope"] == "optimizer"

    asyncio.run(run())
