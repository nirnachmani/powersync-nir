"""A permission edit must not wait for the next battery plan."""

import ast
import asyncio
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from test_optimizer_restore_retry import _execute_coordinator, _self_consumption_action
from test_optimization_price_source import opt_module  # noqa: F401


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
