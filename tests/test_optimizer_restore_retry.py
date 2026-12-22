"""Regression tests for optimizer restore-path retry contracts.

Two stuck-state bugs shared the same shape — a restore that failed once was
recorded as done and never re-attempted:

* ``_release_scheduled_ev_no_discharge_mode`` cleared its active flag BEFORE
  the hardware await, so an exception/False left the flag cleared and the
  early-return made every later call a no-op (stuck 0 W discharge cap).
* The self-consumption branch of ``_execute_optimizer_action`` ignored the
  return of ``set_self_consumption_mode()`` and advanced
  ``_last_executed_action`` unconditionally, so the change-detection skipped
  the command forever after a single failure (inverter left in prior forced
  mode on brands without drift checks).

Both must keep their pending state on failure so the next cycle retries.
"""

from __future__ import annotations

import asyncio
import ast
import copy
import importlib
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

# Reuse the HA/power_sync stub scaffolding from the sibling regression file
# (pytest prepends this directory to sys.path, so the import is stable).
from test_battery_export_allowed_slots import (
    _SENTINEL,
    _STUB_MODULE_NAMES,
    _install_ha_stubs,
    _install_power_sync_stubs,
)


_ROOT = Path(__file__).resolve().parent.parent
_INIT_PATH = _ROOT / "custom_components" / "power_sync" / "__init__.py"
_BATTERY_CONTROLLER_PATH = (
    _ROOT / "custom_components" / "power_sync" / "optimization" / "battery_controller.py"
)


def _load_ast_node(node, namespace, filename):
    node = copy.deepcopy(node)
    node.returns = None
    for arg in node.args.args:
        arg.annotation = None
    exec(  # noqa: S102 - Execute the repository function under test.
        compile(
            ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
            str(filename),
            "exec",
        ),
        namespace,
    )
    return namespace[node.name]


def _foxess_service_handler_node():
    module = ast.parse(_INIT_PATH.read_text())
    setup = next(
        node
        for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    handler = next(
        node
        for node in setup.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_set_self_consumption"
    )
    foxess_branch = next(
        node
        for node in ast.walk(handler)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "is_foxess"
    )
    handler.body = copy.deepcopy(foxess_branch.body)
    return handler


def _foxess_wrapper_method_node():
    module = ast.parse(_BATTERY_CONTROLLER_PATH.read_text())
    wrapper = next(
        node
        for node in ast.walk(module)
        if isinstance(node, ast.ClassDef)
        and node.name == "BatteryControllerWrapper"
    )
    return next(
        node
        for node in wrapper.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "set_self_consumption_mode"
    )


def _foxess_runtime(*, outcome="true", coordinator=True, curtailment=False):
    """Load the real service branch and wrapper with a fake transport boundary."""
    restore_calls = []
    state = {"outcome": outcome}

    async def restore_normal():
        restore_calls.append(True)
        if state["outcome"] == "exception":
            raise TimeoutError("simulated Modbus timeout")
        return state["outcome"] == "true"

    entry_data = {}
    if coordinator:
        entry_data["foxess_coordinator"] = SimpleNamespace(
            restore_normal=restore_normal
        )
    if curtailment:
        entry_data["foxess_curtailment_state"] = "curtailed"
    service_hass = SimpleNamespace(data={"power_sync": {"entry": entry_data}})
    handler = _load_ast_node(
        _foxess_service_handler_node(),
        {
            "hass": service_hass,
            "entry": SimpleNamespace(entry_id="entry"),
            "source": "optimizer",
            "DOMAIN": "power_sync",
            "_guarded_self_consumption_write": lambda writer: writer(),
            "_LOGGER": logging.getLogger(__name__),
            "HomeAssistantError": RuntimeError,
        },
        _INIT_PATH,
    )

    service_calls = []

    async def async_call(domain, service, data, blocking):
        service_calls.append((domain, service, data, blocking))
        return await handler(None)

    wrapper_self = SimpleNamespace(
        hass=SimpleNamespace(services=SimpleNamespace(async_call=async_call))
    )
    wrapper = _load_ast_node(
        _foxess_wrapper_method_node(),
        {"_LOGGER": logging.getLogger(__name__)},
        _BATTERY_CONTROLLER_PATH,
    )

    async def set_self_consumption_mode():
        return await wrapper(wrapper_self)

    return (
        SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode),
        entry_data,
        restore_calls,
        service_calls,
        state,
    )


@pytest.fixture()
def opt_module():
    saved_modules = {
        name: sys.modules.get(name, _SENTINEL)
        for name in _STUB_MODULE_NAMES
    }
    for name in _STUB_MODULE_NAMES:
        sys.modules.pop(name, None)

    _install_ha_stubs()
    _install_power_sync_stubs()
    module = importlib.import_module("power_sync.optimization.coordinator")
    try:
        yield module
    finally:
        for name in _STUB_MODULE_NAMES:
            if saved_modules[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]


# ---------------------------------------------------------------------------
# _release_scheduled_ev_no_discharge_mode
# ---------------------------------------------------------------------------


def _release_coordinator(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._scheduled_ev_no_discharge_active = True
    coordinator._monitoring_mode_active = lambda: False
    coordinator.energy_coordinator = None
    coordinator._executor = None
    return coordinator


def test_ev_release_exception_keeps_flag_and_retries(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)
        calls = []

        async def restore_no_discharge_mode():
            calls.append(True)
            if len(calls) == 1:
                raise TimeoutError("modbus timeout")
            return True

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is False
        # Failure must keep the mode active so the next cycle re-attempts.
        assert coordinator._scheduled_ev_no_discharge_active is True

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is True
        assert coordinator._scheduled_ev_no_discharge_active is False
        # The second call must actually reach the hardware again.
        assert len(calls) == 2

    asyncio.run(_run())


def test_ev_release_false_result_keeps_flag(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)

        async def restore_no_discharge_mode():
            return False

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is False
        assert coordinator._scheduled_ev_no_discharge_active is True

    asyncio.run(_run())


def test_ev_release_noop_when_inactive(opt_module):
    async def _run():
        coordinator = _release_coordinator(opt_module)
        coordinator._scheduled_ev_no_discharge_active = False

        async def restore_no_discharge_mode():  # pragma: no cover - must not run
            raise AssertionError("hardware call issued while mode inactive")

        coordinator.energy_coordinator = SimpleNamespace(
            restore_no_discharge_mode=restore_no_discharge_mode,
        )

        assert await coordinator._release_scheduled_ev_no_discharge_mode("t") is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# _execute_optimizer_action self-consumption marker
# ---------------------------------------------------------------------------


def _execute_coordinator(opt_module, battery):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._executor = SimpleNamespace(battery_controller=battery)
    coordinator.hass = SimpleNamespace(data={})
    coordinator.entry_id = "test-entry"
    coordinator.battery_system = "solax"
    coordinator.energy_coordinator = None
    coordinator._config = opt_module.OptimizationConfig(
        interval_minutes=5,
        horizon_hours=24,
    )
    coordinator._entry = SimpleNamespace(options={}, data={})
    coordinator._monitoring_mode_active = lambda: False
    coordinator._get_active_force_state = lambda: None
    coordinator._scheduled_ev_preserve_active = lambda: False
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._last_executed_action = "charge"
    coordinator._last_executed_planned_action = "charge"
    coordinator._pre_idle_backup_reserve = None
    coordinator._idle_hold_reserve = None
    return coordinator


def _self_consumption_action():
    return SimpleNamespace(
        timestamp=datetime(2026, 7, 6, 18, 0, tzinfo=timezone.utc),
        action="self_consumption",
        power_w=0.0,
        soc=0.8,
        battery_charge_w=0.0,
        battery_discharge_w=0.0,
    )


def test_failed_self_consumption_restore_keeps_marker_and_retries(opt_module):
    async def _run():
        calls = []

        async def set_self_consumption_mode():
            calls.append(True)
            # First attempt fails (base BatteryController returns False
            # instead of raising), second succeeds.
            return len(calls) > 1

        battery = SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode)
        coordinator = _execute_coordinator(opt_module, battery)

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]
        # Failure must not advance the marker — that masked the failure and
        # the change-detection then skipped the command forever.
        assert coordinator._last_executed_action == "charge"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(calls) == 2
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


def test_successful_self_consumption_restore_advances_marker(opt_module):
    async def _run():
        calls = []

        async def set_self_consumption_mode():
            calls.append(True)
            return True

        battery = SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode)
        coordinator = _execute_coordinator(opt_module, battery)

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]
        assert coordinator._last_executed_action == "self_consumption"

        # Marker recorded — the redundant-call dedup must now hold.
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == [True]

    asyncio.run(_run())


@pytest.mark.parametrize("failure", ["false", "exception"])
def test_foxess_service_failure_reaches_optimizer_retry(opt_module, failure):
    """A FoxESS restore failure must cross service and wrapper boundaries."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, state = _foxess_runtime(
            outcome=failure
        )
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.battery_system = "foxess"

        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 1
        assert len(restore_calls) == 1
        assert coordinator._last_executed_action == "charge"

        state["outcome"] = "true"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(service_calls) == 2
        assert len(restore_calls) == 2
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


@pytest.mark.parametrize("outcome", ["false", "exception"])
def test_foxess_service_failure_returns_false_from_wrapper(outcome):
    """The wrapper must not acknowledge an unconfirmed FoxESS restore."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            outcome=outcome
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert len(restore_calls) == 1

    asyncio.run(_run())


def test_foxess_missing_coordinator_is_not_acknowledged():
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            coordinator=False
        )
        assert await battery.set_self_consumption_mode() is False
        assert len(service_calls) == 1
        assert restore_calls == []

    asyncio.run(_run())


def test_foxess_optimizer_curtailment_ownership_blocks_restore():
    """Optimizer-owned curtailment remains an explicit no-write boundary."""
    async def _run():
        battery, _entry_data, restore_calls, service_calls, _state = _foxess_runtime(
            curtailment=True
        )
        assert await battery.set_self_consumption_mode() is True
        assert len(service_calls) == 1
        assert restore_calls == []

    asyncio.run(_run())


def test_calibration_holds_active_optimizer_force_without_hardware_refresh(opt_module):
    """An expiring optimizer force must not refresh while calibration is active."""
    async def _run():
        calls = []

        async def force_charge(**kwargs):
            calls.append(kwargs)
            return True

        battery = SimpleNamespace(force_charge=force_charge)
        coordinator = _execute_coordinator(opt_module, battery)
        coordinator.hass.data = {
            "power_sync": {"test-entry": {"calibration_suspected": True}}
        }
        coordinator._get_active_force_state = lambda: {
            "active": True, "source": "optimizer", "type": "charge"
        }

        await coordinator._execute_optimizer_action(
            SimpleNamespace(
                timestamp=datetime(2026, 7, 6, 18, 0, tzinfo=timezone.utc),
                action="charge", power_w=20_000.0, soc=0.8,
                battery_charge_w=20_000.0, battery_discharge_w=0.0,
            )
        )

        assert calls == []

    asyncio.run(_run())


# Adapted from upstream fbdd9f7: EV preserve transition coverage.

def test_planned_no_discharge_cannot_establish_ev_hold_without_live_intent(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        action = _self_consumption_action()
        action.action = "no_discharge"
        await coordinator._execute_optimizer_action(action)
        assert calls == []
        assert coordinator._last_executed_action == "self_consumption"

        intent["active"] = True
        await coordinator._execute_optimizer_action(action)
        assert calls == ["hold"]
        assert coordinator._last_executed_action == "no_discharge"

        intent["active"] = False
        await coordinator._execute_optimizer_action(action)
        assert calls == ["hold", "restore"]
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(run())

def _ev_preserve_refresh_coordinator(opt_module, *, failure=False):
    """Exercise the real command routing with a fake FoxESS adapter."""
    calls = []

    async def hold():
        calls.append("hold")
        return not failure

    async def restore():
        calls.append("restore")
        return True

    async def self_consumption():
        return True

    coordinator = _execute_coordinator(
        opt_module, SimpleNamespace(set_self_consumption_mode=self_consumption)
    )
    coordinator.battery_system = "foxess"
    coordinator.energy_coordinator = SimpleNamespace(
        set_no_discharge_mode=hold, restore_no_discharge_mode=restore
    )
    coordinator._enabled = True
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._execute_lock = asyncio.Lock()
    coordinator._last_executed_action = "self_consumption"
    coordinator._last_executed_planned_action = "self_consumption"
    intent = {"active": False}
    coordinator._scheduled_ev_preserve_active = lambda: intent["active"]
    coordinator._get_current_action = _self_consumption_action
    coordinator._seconds_until_initial_optimization_allowed = lambda: 0
    coordinator.hass.async_create_background_task = (
        lambda coro, name: asyncio.create_task(coro, name=name)
    )
    coordinator.get_api_data = lambda: {}
    coordinator.async_set_updated_data = lambda data: None
    return coordinator, intent, calls


@pytest.mark.parametrize("failed_reapply", [False, True])
def test_sigenergy_ev_preserve_reapplies_after_charge_mode(opt_module, failed_reapply):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        coordinator.battery_system = "sigenergy"
        async def hold():
            calls.append("hold")
            return not (failed_reapply and len(calls) == 2)
        coordinator.energy_coordinator.set_no_discharge_mode = hold
        intent["active"] = True
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == ["hold"]
        assert coordinator._last_executed_action == "no_discharge"
        coordinator._last_executed_action = "charge"
        coordinator._last_executed_planned_action = "charge"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        if failed_reapply:
            assert coordinator._last_executed_action == "charge"
            await coordinator._execute_optimizer_action(_self_consumption_action())
        assert coordinator._last_executed_action == "no_discharge"
        assert len(calls) == (3 if failed_reapply else 2)
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert len(calls) == (3 if failed_reapply else 2)
    asyncio.run(run())


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_manual_battery_hold_dispatch_follows_exact_running_session(opt_module, monkeypatch, backend):
    from datetime import datetime, timedelta, timezone
    import sys
    from unittest.mock import AsyncMock

    from test_shared_executor_stop_settlement import _ACTION_CONST
    from test_shared_loadpoint_action_guard import actions
    from test_shared_pause_evac_behavior import setup

    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.setitem(sys.modules, 'power_sync.const', _ACTION_CONST)

    async def run():
        coordinator, _, calls = _ev_preserve_refresh_coordinator(opt_module)
        del coordinator._scheduled_ev_preserve_active  # Exercise the production intent reader.
        del coordinator._get_active_force_state
        coordinator.battery_system = 'sigenergy'
        hass, entry, _, physical, params, runtime, lease = setup(backend)
        coordinator.config_entry, coordinator.entry_id = entry, entry.entry_id
        coordinator.hass.data = hass.data
        data = hass.data['power_sync'][entry.entry_id]
        data['optimization_coordinator'] = coordinator
        now = datetime.now(timezone.utc)
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = now - timedelta(seconds=1)
        if backend == 'sigenergy':
            params['sigenergy_charger_type'] = 'evac'
            data.update(observed_sigenergy_charger_state_at=now, observed_sigenergy_charger_state=SimpleNamespace(
                charger_type='evac', status='c1', is_connected=True, is_charging=True, power_kw=1.38))
        else:
            read = hass.states.get
            meter = SimpleNamespace(state='1380', attributes={'unit_of_measurement': 'W'}, last_reported=now)
            hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else read(entity)
        coordinator.hass.states = hass.states
        params.update(owner_mode='manual', manual_preserve_home_battery=True)
        runtime.update(ownership=lease, charging_started=True, session_id='manual')
        lease.update(owner_mode='manual', session_id='manual')

        async def refresh():
            coordinator.request_ev_preservation_refresh()
            await coordinator._ev_preserve_refresh_task

        await refresh()
        assert calls == ['hold']
        runtime['paused'] = True
        await refresh()
        assert calls == ['hold', 'restore']
        runtime['paused'] = False
        await refresh()
        assert calls == ['hold', 'restore', 'hold']
        params['manual_preserve_home_battery'] = False
        await refresh()
        assert calls == ['hold', 'restore', 'hold', 'restore']
        params['manual_preserve_home_battery'] = True
        for invalid in ({'pending_stop': True}, {'ownership': dict(lease)}, {'session_id': 'replacement'}):
            saved = {key: runtime.get(key) for key in invalid}
            runtime.update(invalid)
            await refresh()
            assert calls == ['hold', 'restore', 'hold', 'restore']
            runtime.update(saved)
        selector.state = 'tesla'
        await refresh()
        assert calls == ['hold', 'restore', 'hold', 'restore']
        selector.state = 'tank'
        await refresh()
        assert calls == ['hold', 'restore', 'hold', 'restore', 'hold']
        manual_force = {'active': True, 'source': 'user', 'type': 'discharge'}
        coordinator._force_state_getter = lambda: manual_force
        battery = coordinator._executor.battery_controller
        battery.set_self_consumption_mode = AsyncMock(return_value=True)
        battery.restore_normal = AsyncMock(return_value=True)
        runtime['params']['manual_preserve_home_battery'] = False
        await refresh()
        assert calls == ['hold', 'restore', 'hold', 'restore', 'hold']
        battery.set_self_consumption_mode.assert_not_awaited()
        battery.restore_normal.assert_not_awaited()
        assert coordinator._get_active_force_state()['source'] == 'user'
        assert manual_force == {'active': True, 'source': 'user', 'type': 'discharge'}
        hass.services.async_call.assert_not_awaited()

    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


def test_ev_preserve_refresh_handles_repeated_price_stop_restart(opt_module):
    """Each new accepted session holds the battery without a five-minute tick."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        for active in (True, False, True, False, True):
            intent["active"] = active
            coordinator.request_ev_preservation_refresh()
            await coordinator._ev_preserve_refresh_task
            assert coordinator._scheduled_ev_no_discharge_active is active
        assert calls == ["hold", "restore", "hold", "restore", "hold"]
        assert coordinator._last_executed_action == "no_discharge"

    asyncio.run(run())


@pytest.mark.parametrize("drawing", [False, True])
def test_scheduled_retry_reaches_sigenergy_hold_without_repeated_restore(opt_module, monkeypatch, drawing):
    """Let inverter refresh finish during each refused Start, as a slow charger can."""
    from test_shared_executor_stop_settlement import _ACTION_CONST, ev_planner as planner
    from test_shared_loadpoint_action_guard import actions

    monkeypatch.setitem(sys.modules, "power_sync.const", _ACTION_CONST)
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setattr(planner, "get_auto_schedule_executor", lambda: None)
    monkeypatch.setattr(planner, "get_price_level_executor", lambda: None)

    async def run():
        optimizer, _, commands = _ev_preserve_refresh_coordinator(opt_module)
        optimizer.battery_system = "sigenergy"
        del optimizer._scheduled_ev_preserve_active
        entry = SimpleNamespace(entry_id=optimizer.entry_id, data={}, options={
            "generic_charger_enabled": True, "generic_charger_power_entity": "sensor.charger_power",
        })
        hass = optimizer.hass
        data = hass.data.setdefault("power_sync", {}).setdefault(entry.entry_id, {})
        data.update(optimization_coordinator=optimizer, automation_store=SimpleNamespace(_data={
            "scheduled_charging": {"enabled": True, "preserve_home_battery": True},
        }))
        power = SimpleNamespace(state="1380" if drawing else "0", attributes={"unit_of_measurement": "W"},
                                last_reported=datetime.now(timezone.utc))
        hass.states = SimpleNamespace(get=lambda entity: power if entity == "sensor.charger_power" else None)
        scheduled = planner.ScheduledChargingExecutor(hass, entry)

        async def settle_refresh():
            if task := optimizer._ev_preserve_refresh_task:
                await task

        starts = []

        async def start(*_args, **_kwargs):
            await settle_refresh()
            starts.append(optimizer._scheduled_ev_no_discharge_active)
            return len(starts) == 5

        monkeypatch.setattr(planner, "_start_coordinated_charging", start)
        for _ in range(3):
            assert not await scheduled._start_charging("Scheduled window")
            await settle_refresh()
        assert starts == [True, drawing, drawing]
        assert commands == (["hold"] if drawing else ["hold", "restore"])

        power.state = "0"
        assert not await scheduled._start_charging("Scheduled window")
        await settle_refresh()
        assert starts[-1] is drawing
        assert commands == ["hold", "restore"]

        assert await scheduled._start_charging("Scheduled window")
        await settle_refresh()
        assert starts[-1] is False
        assert commands == ["hold", "restore", "hold"]
        assert optimizer._last_executed_action == "no_discharge"

    asyncio.run(run())


def test_ev_preserve_refresh_coalesces_and_rechecks_after_solve(opt_module):
    """Waiting work uses the latest intent and shares the hardware lock."""
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        await coordinator._optimization_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        intent["active"] = False
        coordinator.request_ev_preservation_refresh()
        assert coordinator._ev_preserve_refresh_task is task
        coordinator._optimization_lock.release()
        await task
        assert calls == []

        await coordinator._execute_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        coordinator.request_ev_preservation_refresh()
        coordinator._execute_lock.release()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["disabled", "monitoring", "manual_force"])
def test_ev_preserve_refresh_respects_control_blockers(opt_module, blocker):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        intent["active"] = True
        if blocker == "disabled":
            coordinator._enabled = False
        elif blocker == "monitoring":
            coordinator._monitoring_mode_active = lambda: True
        else:
            coordinator._get_active_force_state = lambda: {
                "active": True, "source": "manual", "mode": "charge",
            }
        coordinator.request_ev_preservation_refresh()
        task = getattr(coordinator, "_ev_preserve_refresh_task", None)
        if task:
            await task
        assert calls == []
        assert coordinator._scheduled_ev_no_discharge_active is False

    asyncio.run(run())


def test_ev_preserve_refresh_failure_remains_retryable(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(
            opt_module, failure=True
        )
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert calls == ["hold"]
        assert coordinator._scheduled_ev_no_discharge_active is False
        assert coordinator._last_executed_action == "self_consumption"
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == ["hold", "hold"]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["false", "exception"])
def test_sigenergy_partial_hold_is_restored_after_intent_clears(opt_module, failure):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        coordinator.battery_system = "sigenergy"
        async def partial_hold():
            calls.append("discharge_zero")
            if failure == "exception":
                raise RuntimeError("partial write")
            return False
        coordinator.energy_coordinator.set_no_discharge_mode = partial_hold
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert coordinator._scheduled_ev_no_discharge_active is False
        intent["active"] = False
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert calls == ["discharge_zero", "restore"]

    asyncio.run(run())


def test_sigenergy_partial_hold_failed_restore_retries_before_new_action(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        coordinator.battery_system = "sigenergy"
        async def hold():
            calls.append("partial")
            return False
        async def restore():
            calls.append("restore")
            return calls.count("restore") > 1
        coordinator.energy_coordinator.set_no_discharge_mode = hold
        coordinator.energy_coordinator.restore_no_discharge_mode = restore
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        intent["active"] = False
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert coordinator._scheduled_ev_no_discharge_uncertain is True
        assert calls == ["partial", "restore"]
        await coordinator._execute_optimizer_action(_self_consumption_action())
        assert calls == ["partial", "restore", "restore"]
        assert coordinator._scheduled_ev_no_discharge_uncertain is False

    asyncio.run(run())


def test_ev_preserve_refresh_waits_for_startup_restore(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        restoring = asyncio.Event()

        async def restore_startup():
            await restoring.wait()

        coordinator._deferred_restore_task = asyncio.create_task(restore_startup())
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        assert calls == []
        restoring.set()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


def test_ev_preserve_refresh_skips_hold_already_applied_by_solve(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        await coordinator._optimization_lock.acquire()
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        task = coordinator._ev_preserve_refresh_task
        await asyncio.sleep(0)
        await coordinator._execute_optimizer_action(_self_consumption_action())
        coordinator._optimization_lock.release()
        await task
        assert calls == ["hold"]

    asyncio.run(run())


def test_ev_preserve_refresh_does_not_reissue_battery_charge(opt_module):
    async def run():
        coordinator, intent, calls = _ev_preserve_refresh_coordinator(opt_module)
        action = _self_consumption_action()
        action.action = "charge"
        coordinator._get_current_action = lambda: action
        intent["active"] = True
        coordinator.request_ev_preservation_refresh()
        await coordinator._ev_preserve_refresh_task
        assert calls == []

    asyncio.run(run())


@pytest.mark.parametrize("source", ["optimizer", "user"])
@pytest.mark.parametrize("planned_action", ["charge", "export"])
def test_degraded_plan_restores_optimizer_force_and_respects_manual_force(
    opt_module, source, planned_action,
):
    from unittest.mock import AsyncMock

    battery = SimpleNamespace(
        restore_normal=AsyncMock(return_value=True),
        set_self_consumption_mode=AsyncMock(return_value=True),
        force_charge=AsyncMock(return_value=True),
        force_discharge=AsyncMock(return_value=True),
    )
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator._last_optimizer_result = SimpleNamespace(degraded=True)
    coordinator.price_coordinator = type("OctopusPriceCoordinator", (), {
        "last_update_success": False,
        "data": {"revision": "new"},
    })()
    coordinator._octopus_schedule_revision = "old"
    state = {
        "active": True, "source": source, "type": "discharge",
        "scope": source, "power_w": 12000,
    }
    coordinator._optimizer_force_state = dict(state) if source == "optimizer" else None
    coordinator._get_active_force_state = lambda: state
    coordinator._optimizer_force_discharge_commitment_remaining = lambda *_: None
    action = _self_consumption_action()
    action.action = planned_action
    action.power_w = 12600.0

    asyncio.run(coordinator._execute_optimizer_action(action))

    battery.force_charge.assert_not_awaited()
    battery.force_discharge.assert_not_awaited()
    if source == "optimizer":
        battery.restore_normal.assert_awaited_once()
        assert coordinator._last_executed_action == "self_consumption"
    else:
        battery.restore_normal.assert_not_awaited()
        battery.set_self_consumption_mode.assert_not_awaited()
