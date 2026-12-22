"""Regression tests for OB-10 and OB-11 optimizer concurrency bugs.

OB-10: ``_on_price_update`` spawned an UNTRACKED background task running
``_run_optimization``. ``disable()`` cancelled ``_polling_task``,
``_initial_opt_task``, ``_deferred_restore_task`` and
``_settings_reoptimize_task``, but not the price-triggered solve. A
price-solve already in flight when ``disable()`` ran would complete
afterwards and call ``_execute_optimizer_action``, re-commanding the battery
after ``disable()`` had already restored normal operation.

OB-11: two independent ~5-minute cadences (the polling loop and the
``DataUpdateCoordinator`` refresh) both call
``_execute_cached_current_action_if_changed``, whose dedup reads
``_last_executed_action`` — written only at the END of
``_execute_optimizer_action`` after awaited hardware I/O. With no
reentrancy guard, both cadences can pass the dedup check before either has
written the marker, so at an action-transition boundary both issue the same
hardware command (double force-timer extension, double Tesla TOU upload).

Both fixes live in ``custom_components/power_sync/optimization/coordinator.py``.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

# Reuse the HA/power_sync stub scaffolding from the sibling regression file
# (pytest prepends this directory to sys.path, so the import is stable).
from test_battery_export_allowed_slots import (
    _SENTINEL,
    _STUB_MODULE_NAMES,
    _install_ha_stubs,
    _install_power_sync_stubs,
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


async def _noop_async(*args, **kwargs) -> None:
    return None


@pytest.mark.parametrize("monitoring_only", [True, False])
def test_sigenergy_profile_enforces_optimizer_monitoring_without_user_option(
    opt_module, monitoring_only,
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.battery_system = "sigenergy"
    coordinator.entry_id = "entry"
    coordinator._entry = SimpleNamespace(data={}, options={"monitoring_mode": False})
    coordinator.hass = SimpleNamespace(data={"power_sync": {"entry": {
        "battery_connection_profile": SimpleNamespace(monitoring_only=monitoring_only),
    }}})

    assert coordinator._monitoring_mode_active() is monitoring_only



class _FakeTask:
    """Minimal stand-in for an asyncio.Task's cancellation surface."""

    def __init__(self) -> None:
        self.cancelled = False
        self._done = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> None:
        self.cancelled = True


def _price_update_coordinator(opt_module, *, current_interval_end, last_generation):
    """Build the narrow price-callback surface without optimizer I/O."""
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._is_dynamic_pricing = True
    coordinator._seconds_until_initial_optimization_allowed = lambda: 0
    coordinator.price_coordinator = SimpleNamespace(
        data={
            "current": [
                {
                    "type": "CurrentInterval",
                    "channelType": "general",
                    "nemTime": current_interval_end,
                },
                {
                    "type": "CurrentInterval",
                    "channelType": "feedIn",
                    "nemTime": current_interval_end,
                },
            ]
        }
    )
    coordinator._last_aemo_dispatch_file = None
    coordinator._get_active_force_state = lambda: {"active": False}
    coordinator._config = SimpleNamespace(interval_minutes=5)
    coordinator._last_price_triggered_optimization = datetime(
        2026, 9, 4, 9, 41, 22, tzinfo=timezone.utc
    )
    coordinator._last_price_triggered_generation = last_generation
    scheduled = []

    def schedule(coro, name):
        coro.close()
        task = _FakeTask()
        scheduled.append((name, task))
        return task

    coordinator.hass = SimpleNamespace(async_create_background_task=schedule)
    return coordinator, scheduled


def test_price_update_reoptimizes_for_new_settled_interval_inside_cooldown(opt_module, monkeypatch):
    """Ticket-24: do not retain a previous price generation after a boundary."""
    now = datetime(2026, 9, 4, 9, 45, 47, tzinfo=timezone.utc)
    previous_generation = ("2026-09-04T09:45:00+00:00",)
    current_generation = "2026-09-04T09:50:00+00:00"
    coordinator, scheduled = _price_update_coordinator(
        opt_module,
        current_interval_end=current_generation,
        last_generation=previous_generation,
    )
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)

    coordinator._on_price_update()

    assert [name for name, _task in scheduled] == ["powersync_price_reoptimize"]
    assert coordinator._last_price_triggered_generation == (current_generation,)

    # The companion usage/spot callback for the same settled interval must
    # still be coalesced, so the repair cannot double-command force modes.
    coordinator._on_price_update()
    assert len(scheduled) == 1


@pytest.mark.parametrize("force_started", [False, True])
def test_settled_prices_during_busy_solve_reach_the_optimizer_once(opt_module, monkeypatch, force_started):
    async def scenario():
        coordinator, _ = _price_update_coordinator(
            opt_module, current_interval_end="2026-09-04T09:45:00+00:00", last_generation=None,
        )
        now = datetime(2026, 9, 4, 9, 43, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)
        coordinator._optimization_lock = asyncio.Lock()
        coordinator._optimizer = SimpleNamespace()
        coordinator._energy_telemetry_ready = lambda: True
        coordinator._wait_for_deferred_enable_restore = lambda: asyncio.sleep(0, result=True)
        coordinator._wait_for_restart_force_restore = _noop_async
        tasks, started = [], []

        def spawn(coro, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        coordinator.hass = SimpleNamespace(async_create_background_task=spawn, data={})
        superseded = importlib.import_module("power_sync.optimization.planning_run").OptimizerPlanSuperseded

        def read_inputs():
            started.append(coordinator._price_update_generation_key())
            # Stop at the real serialized solve boundary, before any hardware I/O.
            raise superseded()

        coordinator._profit_max_terminal_weight = read_inputs
        async with coordinator._optimization_lock:
            coordinator._on_price_update()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            for row in coordinator.price_coordinator.data["current"]:
                row["nemTime"] = "2026-09-04T09:50:00+00:00"
            coordinator._on_price_update()
            coordinator._on_price_update()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert started == []
            if force_started:
                coordinator._get_active_force_state = lambda: {"active": True, "source": "optimizer"}

        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert started == ([] if force_started else [("2026-09-04T09:50:00+00:00",)])
        assert len(tasks) == 1

    asyncio.run(scenario())


def test_amber_corrects_prices_inside_one_interval_without_duplicate_solves(opt_module, monkeypatch):
    async def scenario():
        end = '2026-09-04T09:50:00+00:00'
        coordinator, _ = _price_update_coordinator(opt_module, current_interval_end=end, last_generation=None)
        coord_data = coordinator.price_coordinator.data
        amber_type = type('AmberPriceCoordinator', (SimpleNamespace,), {})
        coordinator.price_coordinator = amber_type(data=coord_data)
        monkeypatch.setattr(opt_module.dt_util, 'utcnow', lambda: datetime(2026, 9, 4, 9, 46, tzinfo=timezone.utc))
        tasks, solved = [], []
        entered, release = asyncio.Event(), asyncio.Event()

        def spawn(coro, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        async def solve(**_):
            solved.append(tuple(row['perKwh'] for row in coord_data['current']))
            entered.set()
            await release.wait()

        coordinator.hass = SimpleNamespace(async_create_background_task=spawn)
        coordinator._run_optimization = solve
        general, feedin = coord_data['current']
        general['perKwh'], feedin['perKwh'] = -4., 12.
        coordinator._on_price_update()
        await entered.wait()
        general['perKwh'], feedin['perKwh'] = 43.39, -28.47
        coordinator._on_price_update()
        general['perKwh'], feedin['perKwh'] = -2., 1.39
        coordinator._on_price_update()
        coordinator._on_price_update()  # Identical companion callback.
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        coordinator._on_price_update()
        assert len(tasks) == 1
        assert solved == [(-4., 12.), (-2., 1.39)]

    asyncio.run(scenario())


@pytest.mark.parametrize('force_type, channel, expected', [
    ('discharge', 'feedIn', True), ('discharge', 'general', False),
    ('charge', 'general', True), ('charge', 'feedIn', False),
])
def test_exact_amber_tariff_queues_only_a_price_check(
    opt_module, monkeypatch, force_type, channel, expected,
):
    now = datetime(2026, 9, 4, 9, 48, tzinfo=timezone.utc)
    monkeypatch.setattr(opt_module.dt_util, 'utcnow', lambda: now)
    c, scheduled = _price_update_coordinator(opt_module,
        current_interval_end='2026-09-04T09:50:00+00:00', last_generation=None)
    c.battery_system = 'sigenergy'
    c._electricity_provider = lambda: 'amber'
    slot = datetime(2026, 9, 4, 9, 45, tzinfo=timezone.utc)
    c._get_current_action = lambda: SimpleNamespace(
        action='export' if force_type == 'discharge' else 'charge', timestamp=slot
    )
    c._get_active_force_state = lambda: {
        'active': True, 'source': 'optimizer', 'scope': 'optimizer', 'type': force_type,
    }
    c.price_coordinator.data['current'] = [
        {'type': 'CurrentInterval', 'channelType': channel,
         'nemTime': '2026-09-04T09:50:00+00:00', 'perKwh': -4.5},
        {'type': 'CurrentInterval', 'channelType': 'feedIn',
         'nemTime': '2026-09-04T09:45:00+00:00', 'perKwh': -30},
    ]
    c._on_price_update()
    c._on_price_update()
    assert bool(scheduled) is expected
    assert getattr(c, '_price_reoptimize_task', None) is None
    if expected:
        assert len(scheduled) == 1


@pytest.mark.parametrize('manual_timing', ['before_callback', 'while_waiting_for_lock'])
def test_amber_tariff_reaches_main_planner_under_manual_force(opt_module, monkeypatch, manual_timing):
    async def scenario():
        now = datetime(2026, 9, 4, 9, 48, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, 'utcnow', lambda: now)
        c, _ = _price_update_coordinator(opt_module,
            current_interval_end='2026-09-04T09:50:00+00:00', last_generation=None)
        c.battery_system = 'sigenergy'
        c._electricity_provider = lambda: 'amber'
        c._optimization_lock = asyncio.Lock()
        c._optimizer = SimpleNamespace()
        c._energy_telemetry_ready = lambda: True
        c._wait_for_deferred_enable_restore = lambda: asyncio.sleep(0, result=True)
        c._wait_for_restart_force_restore = _noop_async
        c.price_coordinator.data['current'][1]['perKwh'] = -4.5
        plan_action = SimpleNamespace(action='export', timestamp=now.replace(minute=45))
        manual = {'active': True, 'source': 'manual', 'scope': 'manual', 'type': 'discharge'}
        tasks, started = [], []

        def spawn(coro, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        c.hass = SimpleNamespace(async_create_background_task=spawn, data={})
        superseded = importlib.import_module('power_sync.optimization.planning_run').OptimizerPlanSuperseded

        def read_inputs():
            started.append(c._get_active_force_state())
            raise superseded()  # Do not proceed to hardware I/O.

        c._profit_max_terminal_weight = read_inputs
        c._get_current_action = lambda: plan_action if manual_timing == 'before_callback' else None
        if manual_timing == 'before_callback':
            c._get_active_force_state = lambda: manual
        async with c._optimization_lock:
            c._on_price_update()
            await asyncio.sleep(0)
            c._get_active_force_state = lambda: manual
            c._get_current_action = lambda: plan_action
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert [task.get_name() for task in tasks] == ['powersync_price_reoptimize']
        assert started == [manual]

    asyncio.run(scenario())


def test_shadow_is_single_flight_and_uses_latest_tariff_or_discards_cancelled_result(opt_module, monkeypatch):
    async def scenario():
        now = datetime(2026, 9, 4, 9, 48, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, 'utcnow', lambda: now)
        c, _ = _price_update_coordinator(opt_module,
            current_interval_end='2026-09-04T09:50:00+00:00', last_generation=None)
        c.battery_system = 'sigenergy'
        c._electricity_provider = lambda: 'amber'
        c._get_active_force_state = lambda: {
            'active': True, 'source': 'optimizer', 'scope': 'optimizer', 'type': 'discharge',
        }
        action = SimpleNamespace(action='export', timestamp=now.replace(minute=45),
                                 battery_charge_w=0, battery_discharge_w=3000)
        c._get_current_action = lambda: action
        c._optimization_lock = asyncio.Lock()
        c._current_schedule = SimpleNamespace(actions=[action])
        result = SimpleNamespace(schedule=c._current_schedule, feasible=True, degraded=False)
        c._last_optimizer_result = result
        candidate = (object(), {}, ('export', action.timestamp, 0, 3000))
        c._amber_export_tariff_allows = lambda price: price > 0
        tasks, prices_seen, jobs = [], [], []
        allow_finish = asyncio.Event()

        def spawn(coro, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        def submit(fn, *args):
            jobs.append(args)
            async def execute():
                await allow_finish.wait()
                return fn(*args)
            return asyncio.create_task(execute())

        witness_module = importlib.import_module('power_sync.optimization.amber_trade_witness')
        def solve(_optimizer, _inputs, chosen, _kind, stopped):
            assert chosen.schedule is not c._current_schedule
            assert not stopped()
            def rejects(price):
                prices_seen.append(price)
                return False
            return SimpleNamespace(rejects=rejects)
        monkeypatch.setattr(witness_module, 'build_trade_witness', solve)
        c.hass = SimpleNamespace(async_create_background_task=spawn, async_add_executor_job=submit, data={})
        c.price_coordinator.data['current'] = [
            {'type': 'CurrentInterval', 'channelType': 'feedIn',
             'nemTime': now.replace(minute=50).isoformat(), 'perKwh': -11.0},
        ]
        feed_in = c.price_coordinator.data['current'][0]
        c._queue_amber_trade_shadow(candidate, result)
        await asyncio.sleep(0)
        c._queue_amber_trade_shadow(candidate, result)
        for price in (-11., -4.5):
            feed_in['perKwh'] = price
            c._on_price_update()
            await asyncio.sleep(0)
        assert not prices_seen
        assert len(jobs) == 1
        allow_finish.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert prices_seen == [4.5]
        assert c._last_optimizer_result is result and c._current_schedule is result.schedule

        # Cancel a replacement's job before its detached executor returns.
        allow_finish.clear()
        c._current_schedule = SimpleNamespace(actions=[action])
        replacement = SimpleNamespace(schedule=c._current_schedule, feasible=True, degraded=False)
        c._last_optimizer_result = replacement
        c._cancel_amber_trade_shadow(clear_witness=True)
        c._queue_amber_trade_shadow(candidate, replacement)
        await asyncio.sleep(0)
        c._cancel_amber_trade_shadow()
        # Publish another plan while the cancelled executor still owns the
        # single-flight slot. Only the newly adopted candidate can run next.
        c._current_schedule = SimpleNamespace(actions=[action])
        newest = SimpleNamespace(schedule=c._current_schedule, feasible=True, degraded=False)
        c._last_optimizer_result = newest
        c._queue_amber_trade_shadow(candidate, newest)
        assert len(jobs) == 2
        allow_finish.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert prices_seen == [4.5, 4.5] and len(jobs) == 3
        feed_in['perKwh'] = -3.
        c._on_price_update()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert prices_seen == [4.5, 4.5, 3.] and len(jobs) == 3
        assert c._amber_trade_witness[0] is newest.schedule

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# OB-10: price-triggered solve survives disable()
# ---------------------------------------------------------------------------


def _disable_coordinator(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._monitoring_mode_active = lambda: False
    # Not "idle" — skips the pre-idle backup-reserve restore branch, which
    # would otherwise need a real battery_controller/energy_coordinator stub.
    coordinator._last_executed_action = "self_consumption"
    # No reserve pending (RSV-4/OB-3) — skips the reserve-restore branch,
    # which would otherwise need a real battery_controller stub.
    coordinator._pre_idle_backup_reserve = None
    coordinator._scheduled_ev_no_discharge_active = False
    coordinator._polling_task = None
    coordinator._initial_opt_task = None
    coordinator._deferred_restore_task = None
    coordinator._settings_reoptimize_task = None
    coordinator._price_listener_unsub = None
    coordinator._octopus_gate_listener_unsub = None
    coordinator._executor = None
    coordinator._ev_coordinator = None
    coordinator._cost_store = SimpleNamespace(async_save=_noop_async)
    coordinator._cost_data_to_save = lambda: {}
    return coordinator


@pytest.mark.parametrize("case,restores", [
    ("enabled", True), ("shutdown_pending", True), ("hold_pending", True), ("uncertain_hold", True),
    ("monitoring", False), ("manual_force", False), ("disabled", False), ("absent", False),
    ("failure", True), ("switch_reenable", True), ("api_reenable", True),
    ("api_off_during_reenable", True),
])
def test_switch_off_cleans_up_sigenergy_before_options_reload(opt_module, case, restores, monkeypatch):
    root = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
    transitions = importlib.import_module("power_sync.optimization.enabled_transition")
    fenced = case.endswith("reenable")
    if fenced:
        actions = ModuleType("power_sync.automations.actions")
        actions.__dict__.update(DOMAIN="power_sync", _dynamic_ev_state={})
        actions_path = root / "automations" / "actions.py"
        gate_names = {"_sigenergy_ev_charger_enabled", "_retired_evac_unresolved",
                      "evac_reload_requires_handback", "is_shared_stop_fenced"}
        gate_nodes: list[ast.stmt] = [node for node in ast.parse(actions_path.read_text()).body
                                    if isinstance(node, ast.FunctionDef) and node.name in gate_names]
        exec(compile(ast.Module(body=gate_nodes, type_ignores=[]), str(actions_path), "exec"), actions.__dict__)
        monkeypatch.setitem(sys.modules, actions.__name__, actions)
        monkeypatch.setattr(sys.modules["power_sync.const"], "CONF_SIGENERGY_CHARGER_ENABLED",
                            "sigenergy_charger_enabled", raising=False)

    def load_method(filename, class_name, method_name, **globals_):
        path = root / filename
        cls = next(node for node in ast.parse(path.read_text()).body
                   if isinstance(node, ast.ClassDef) and node.name == class_name)
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), globals_)
        return globals_[method_name]

    switch_path = root / "switch.py"
    switch_node = next(node for node in ast.parse(switch_path.read_text()).body
                       if isinstance(node, ast.ClassDef) and node.name == "OptimizationEnabledSwitch")
    namespace: dict[str, Any] = dict(
        __package__="power_sync", asyncio=asyncio, Any=object, SwitchEntity=object,
        EntityCategory=SimpleNamespace(CONFIG="config"), DOMAIN="power_sync", HomeAssistant=object,
        ConfigEntry=object, SwitchEntityDescription=object, HomeAssistantError=RuntimeError,
        CONF_OPTIMIZATION_ENABLED="optimization_enabled", CONF_OPTIMIZATION_PROVIDER="optimization_provider",
        OPT_PROVIDER_POWERSYNC="powersync", _LOGGER=logging.getLogger(__name__),
        queue_enabled_transition=transitions.queue_enabled_transition,
    )
    exec(compile(ast.Module(body=[switch_node], type_ignores=[]), str(switch_path), "exec"), namespace)
    if fenced:
        init_path = root / "__init__.py"
        listener = next(node for node in ast.parse(init_path.read_text()).body
                        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_async_options_update_listener")
        listener_namespace: dict[str, Any] = {
            **namespace, "wait_for_enabled_transitions": transitions.wait_for_enabled_transitions,
        }
        exec(compile(ast.Module(body=[listener], type_ignores=[]), str(init_path), "exec"), listener_namespace)
        post = load_method("__init__.py", "OptimizationSettingsView", "post", **{
            **namespace, "web": SimpleNamespace(Request=object, Response=object,
                                                 json_response=lambda body, **_: body),
        })
    restore_no_discharge = load_method("coordinator.py", "SigenergyEnergyCoordinator",
                                      "restore_no_discharge_mode", DOMAIN="power_sync")

    async def run():
        events = []
        listeners = []
        restoring, allow_restore = asyncio.Event(), asyncio.Event()
        starting, allow_start = asyncio.Event(), asyncio.Event()
        entry = SimpleNamespace(entry_id="entry", data={}, options={"optimization_enabled": True, "keep": 42})
        coordinator = _disable_coordinator(opt_module)
        coordinator.battery_system = "sigenergy"
        coordinator._entry = entry
        coordinator.entry_id = entry.entry_id
        del coordinator._monitoring_mode_active  # Use the real monitoring and force-ownership checks.
        coordinator._enabled = case not in {"shutdown_pending", "hold_pending", "uncertain_hold", "disabled"}
        coordinator._optimizer_shutdown_pending = case == "shutdown_pending"
        coordinator._scheduled_ev_no_discharge_active = case not in {"disabled", "uncertain_hold"}
        coordinator._scheduled_ev_no_discharge_uncertain = case == "uncertain_hold"
        coordinator._force_state_getter = lambda: {"active": case == "manual_force", "source": "user"}
        if case == "monitoring":
            entry.options["monitoring_mode"] = True

        class Controller:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def restore_normal(self, *, preserve_export_limit):
                assert preserve_export_limit is True
                assert entry.options["optimization_enabled"]  # The reload has not been requested yet.
                events.append("restore")
                if fenced:
                    restoring.set()
                    await allow_restore.wait()
                return case != "failure"

        def update(_entry, *, options, data=None):
            if options == _entry.options and (data is None or data == _entry.data):
                return
            events.append(("options/reload", options["optimization_enabled"]))
            assert options["keep"] == 42
            _entry.options = options
            if data is not None:
                _entry.data = data
            if fenced:
                listeners.append(asyncio.create_task(listener_namespace["_async_options_update_listener"](hass, entry)))

        runtime = {"sigenergy_export_limit_owner": "dc_zero"}
        fence = {"pending_stop": True}
        if fenced:
            runtime["_shared_stop_fences"] = {"sigenergy_charger": fence}

            async def unconfirmed_handback(hass, entry):
                assert actions.is_shared_stop_fenced(hass, entry, "sigenergy_charger")

            actions.__dict__["async_retire_owned_shared_evac"] = unconfirmed_handback
        if case != "absent":
            runtime["optimization_coordinator"] = coordinator
        async def unexpected_reload(_entry_id):
            raise AssertionError("options listener must not reload with EVAC Stop fenced")
        hass = SimpleNamespace(data={"power_sync": {entry.entry_id: runtime}},
                               async_create_task=asyncio.create_task,
                               config_entries=SimpleNamespace(async_entries=lambda domain: [entry],
                                                              async_update_entry=update, async_reload=unexpected_reload))
        coordinator.hass = hass
        energy = SimpleNamespace(hass=hass, _entry_id=entry.entry_id, _controller=Controller())
        energy.restore_no_discharge_mode = lambda: restore_no_discharge(energy)
        coordinator.energy_coordinator = energy
        if case == "failure":
            # Surface an unconfirmed executor restore through the real disable exception path.
            async def fail_stop(*, restore_normal):
                assert restore_normal
                return False
            coordinator._executor = SimpleNamespace(battery_controller=None, stop=fail_stop)
        switch = namespace["OptimizationEnabledSwitch"](hass, entry, SimpleNamespace(key="optimization_enabled"))
        switch.async_write_ha_state = lambda: events.append("state")
        if fenced:
            async def request(enabled):
                async def payload():
                    return {"enabled": enabled}

                response = await post(SimpleNamespace(_hass=hass), SimpleNamespace(json=payload))
                assert response["changes"] == ["queued optimizer enabled-state transition"]
                return runtime["_optimization_settings_transition_task"]

            async def executor_start(*, use_periodic_timer):
                assert not use_periodic_timer
                assert actions.is_shared_stop_fenced(hass, entry, "sigenergy_charger")
                if case == "api_off_during_reenable":
                    starting.set()
                    await allow_start.wait()
                events.append("executor owns battery")
                return True

            async def executor_stop(*, restore_normal):
                assert restore_normal
                events.append("executor stopped")
                return True

            def no_background_io(coro, name):
                coro.close()

            coordinator._executor = SimpleNamespace(battery_controller=None, set_config=lambda _: None,
                                                    start=executor_start, stop=executor_stop)
            coordinator._optimizer = object()
            coordinator._config = object()
            coordinator._sync_cost_tracking_listeners = lambda: None
            coordinator._request_solar_site_model_preload = lambda: None
            coordinator._setup_price_listener = _noop_async
            hass.async_create_background_task = no_background_io
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(switch.async_turn_off())
                await asyncio.wait_for(restoring.wait(), timeout=2)
                if case != "api_reenable":
                    yes = tasks.create_task(switch.async_turn_on())
                    await asyncio.sleep(0)
                    assert not yes.done()
                else:
                    yes = await request(True)
                assert not coordinator.enabled
                assert events == ["restore"]
                allow_restore.set()
                if case == "api_off_during_reenable":
                    await asyncio.wait_for(starting.wait(), timeout=2)
                    assert not coordinator.enabled
                    latest = await request(False)
                    allow_start.set()
                    await latest
                await yes
            await asyncio.gather(*listeners)
        else:
            await switch.async_turn_off()

        expected = (["restore"] if restores else []) + [("options/reload", False), "state"]
        if fenced:
            expected.insert(1, "executor stopped")
            expected += (["executor owns battery", ("options/reload", True), "state"]
                         if case != "api_reenable" else [("options/reload", True), "executor owns battery"])
            if case == "api_off_during_reenable":
                expected += [("options/reload", False), "executor stopped"]
            assert runtime["_evac_reload_deferred"]
            assert runtime["_shared_stop_fences"]["sigenergy_charger"] is fence
            assert "_optimization_settings_transition_task" not in runtime
        assert events == expected
        final_enabled = fenced and case != "api_off_during_reenable"
        assert entry.options["optimization_enabled"] is final_enabled
        if case != "api_off_during_reenable":
            assert switch._attr_is_on is (case == "switch_reenable")
        assert runtime["sigenergy_export_limit_owner"] == "dc_zero"
        if case != "absent":
            assert coordinator.enabled is final_enabled
            assert coordinator._scheduled_ev_no_discharge_active is (case in {"manual_force", "monitoring", "failure"})
            assert not coordinator._scheduled_ev_no_discharge_uncertain
        if case == "failure":
            assert coordinator._optimizer_shutdown_pending and coordinator._executor_restore_pending

    asyncio.run(run())


def test_disable_cancels_untracked_price_reoptimize_task(opt_module):
    """disable() must cancel a price-triggered solve stored on the instance.

    Pre-fix, ``_on_price_update`` never stored the task handle at all, so
    there was nothing for ``disable()`` to find/cancel — the task ran to
    completion regardless of disable(). This asserts the handle now exists
    and disable() cancels + clears it.
    """

    async def _run():
        coordinator = _disable_coordinator(opt_module)
        fake_task = _FakeTask()
        coordinator._price_reoptimize_task = fake_task

        await coordinator.disable()

        assert fake_task.cancelled is True
        assert coordinator._price_reoptimize_task is None

    asyncio.run(_run())


def test_disable_tolerates_missing_price_reoptimize_task_attr(opt_module):
    """Coordinators that never fired a price update (attribute unset) must
    still disable cleanly."""

    async def _run():
        coordinator = _disable_coordinator(opt_module)
        assert not hasattr(coordinator, "_price_reoptimize_task")

        await coordinator.disable()  # must not raise AttributeError

    asyncio.run(_run())


def _execute_coordinator(opt_module, battery, enabled: bool = True):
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
    coordinator._enabled = enabled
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


def test_optimizer_disabled_action_records_blocked_attempt(opt_module, tmp_path):
    import importlib, json
    from unittest.mock import AsyncMock
    diagnostics = importlib.import_module('power_sync.decision_diagnostics')
    async def run():
        battery = SimpleNamespace(set_self_consumption_mode=AsyncMock())
        coordinator = _execute_coordinator(opt_module, battery, enabled=False)
        writer = diagnostics.AsyncDecisionWriter(tmp_path)
        writer.start()
        coordinator.hass.data = {'power_sync': {'test-entry': {'decision_diagnostics': writer}}}
        await coordinator._execute_optimizer_action(_self_consumption_action())
        await writer.close()
        battery.set_self_consumption_mode.assert_not_awaited()
    asyncio.run(run())
    event = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text().splitlines()[0])
    assert event['event'] == 'optimizer_action' and event['reason'] == 'optimizer_disabled'
    assert event['planned_action'] == 'self_consumption' and event['power_w'] == 0


def test_optimizer_action_reports_handler_return_not_physical_effect(opt_module, tmp_path):
    import importlib, json
    from unittest.mock import AsyncMock
    diagnostics = importlib.import_module('power_sync.decision_diagnostics')
    async def run():
        battery = SimpleNamespace(set_self_consumption_mode=AsyncMock(return_value=True))
        coordinator = _execute_coordinator(opt_module, battery)
        writer = diagnostics.AsyncDecisionWriter(tmp_path)
        writer.start()
        coordinator.hass.data = {'power_sync': {'test-entry': {'decision_diagnostics': writer}}}
        await coordinator._execute_optimizer_action(_self_consumption_action())
        await writer.close()
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('optimizer-*.jsonl')).read_text().splitlines()]
    result = next(e for e in rows if e['event'] == 'optimizer_action_result')
    assert result['outcome'] == 'returned' and result['reported_action'] == 'self_consumption'


def test_execute_optimizer_action_noop_when_disabled(opt_module):
    """A solve in flight when disable() ran must not command the battery.

    Pre-fix, ``_execute_optimizer_action`` had no ``_enabled`` guard at all,
    so this call would reach ``set_self_consumption_mode()`` and advance the
    marker even with the optimizer disabled — exactly the OB-10 failure
    mode (a stale in-flight solve re-commanding hardware after disable()).
    """

    async def _run():
        calls = []

        async def set_self_consumption_mode():
            calls.append(True)
            return True

        battery = SimpleNamespace(set_self_consumption_mode=set_self_consumption_mode)
        coordinator = _execute_coordinator(opt_module, battery, enabled=False)

        await coordinator._execute_optimizer_action(_self_consumption_action())

        assert calls == []
        assert coordinator._last_executed_action == "charge"  # unchanged

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# OB-11: double hardware command at slot boundaries
# ---------------------------------------------------------------------------


def _cached_action_coordinator(opt_module, action_name="charge", last_executed="self_consumption"):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._executor = SimpleNamespace(battery_controller=object())
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._last_executed_action = last_executed
    # A real ScheduleAction always carries a datetime timestamp -- it is the
    # slot identity _record_boundary_execution/_boundary_execution_matches_action
    # dedup forced actions on, and _get_current_action dereferences it
    # unconditionally.  Without it the forced-action dedup can never match and
    # the reentrancy guard reads as broken.
    coordinator._config = SimpleNamespace(interval_minutes=5)
    action = SimpleNamespace(
        action=action_name,
        timestamp=datetime(2026, 8, 19, 6, 0, tzinfo=timezone.utc),
    )
    coordinator._get_current_action = lambda: action
    return coordinator


def test_concurrent_cached_self_consumption_calls_issue_command_once(opt_module):
    """Two concurrent cadences hitting an action transition must not both
    issue the hardware command.

    Simulates the polling loop and the DataUpdateCoordinator refresh both
    crossing the same wall-clock boundary right as the schedule transitions
    from "charge" to "self_consumption". ``_execute_optimizer_action`` is
    stubbed with a fake that mimics its real shape: it records the call,
    then awaits (like the real awaited hardware I/O), and only advances
    ``_last_executed_action`` once that await completes — reproducing the
    exact race window OB-11 fixes (the marker used for dedup is written only
    at the END of the awaited hardware call).
    """

    async def _run():
        coordinator = _cached_action_coordinator(
            opt_module,
            action_name="self_consumption",
            last_executed="charge",
        )
        execute_calls = []
        release_event = asyncio.Event()
        started_event = asyncio.Event()

        async def fake_execute_optimizer_action(action):
            execute_calls.append(action.action)
            started_event.set()
            # Yield control here, exactly like the real awaited battery I/O
            # inside _execute_optimizer_action — this is the window where a
            # second concurrent caller can currently interleave and issue a
            # second command before the marker below is written.
            await release_event.wait()
            coordinator._last_executed_action = action.action

        coordinator._execute_optimizer_action = fake_execute_optimizer_action

        task_a = asyncio.create_task(
            coordinator._execute_cached_current_action_if_changed()
        )
        # Let task_a run until it is inside the "hardware call" and blocked
        # on release_event (holding the execution lock, post-fix).
        await started_event.wait()

        task_b = asyncio.create_task(
            coordinator._execute_cached_current_action_if_changed()
        )
        # Give task_b a chance to run its synchronous prefix (dedup check,
        # which pre-fix still passes because the marker hasn't been written
        # yet) and reach its own call into _execute_optimizer_action / the
        # lock acquisition.
        await asyncio.sleep(0)

        release_event.set()
        await asyncio.gather(task_a, task_b)

        # Pre-fix this is ["charge", "charge"] — both cadences pass the
        # dedup check before either writes the marker, so both issue the
        # command. Post-fix, task_b waits on the execution lock, then
        # re-checks the marker (now "charge") and dedups without a second
        # hardware call.
        assert execute_calls == ["self_consumption"]
        assert coordinator._last_executed_action == "self_consumption"

    asyncio.run(_run())


@pytest.mark.parametrize("action_name", ["charge", "discharge", "export"])
def test_concurrent_cached_forced_action_calls_issue_command_once(opt_module, action_name):
    """Cached force actions should start at the boundary without duplicates.

    The polling loop applies the already-computed slot before running the fresh
    LP solve so slow forecast/history work cannot delay a planned charge/export
    transition. The execution lock still has to protect force actions from the
    same OB-11 double-command race as self-consumption restores.
    """

    async def _run():
        coordinator = _cached_action_coordinator(
            opt_module,
            action_name=action_name,
            last_executed="self_consumption",
        )
        execute_calls = []
        release_event = asyncio.Event()
        started_event = asyncio.Event()

        async def fake_execute_optimizer_action(action):
            execute_calls.append(action.action)
            started_event.set()
            await release_event.wait()
            coordinator._last_executed_action = action.action

        coordinator._execute_optimizer_action = fake_execute_optimizer_action

        task_a = asyncio.create_task(
            coordinator._execute_cached_current_action_if_changed()
        )
        await started_event.wait()

        task_b = asyncio.create_task(
            coordinator._execute_cached_current_action_if_changed()
        )
        await asyncio.sleep(0)

        release_event.set()
        await asyncio.gather(task_a, task_b)

        assert execute_calls == [action_name]
        assert coordinator._last_executed_action == action_name

    asyncio.run(_run())


# Adapted from upstream fbdd9f7: EV preserve transition coverage.

def test_disable_drains_ev_preservation_before_restoration(opt_module):
    """Queued EV work must be cancelled before shutdown can restore hardware."""
    async def run():
        coordinator = _disable_coordinator(opt_module)
        events = []
        started = asyncio.Event()

        async def pending_refresh():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                events.append("refresh drained")

        async def save(_):
            events.append("shutdown save")

        task = asyncio.create_task(pending_refresh())
        coordinator._ev_preserve_refresh_task = task
        coordinator._cost_store.async_save = save
        await started.wait()
        await coordinator.disable()
        assert task.cancelled()
        assert coordinator._ev_preserve_refresh_task is None
        assert events == ["refresh drained", "shutdown save"]
        coordinator.request_ev_preservation_refresh()
        assert coordinator._ev_preserve_refresh_task is None

    asyncio.run(run())


def test_disable_waits_for_inflight_ev_hold_acknowledgement(opt_module):
    """An accepted hold must become known before shutdown decides to restore it."""
    async def run():
        coordinator = _disable_coordinator(opt_module)
        events = []
        started = asyncio.Event()
        acknowledge = asyncio.Event()

        async def hold_command():
            coordinator._ev_preserve_refresh_executing = True
            try:
                started.set()
                await acknowledge.wait()
                coordinator._scheduled_ev_no_discharge_active = True
                events.append("hold acknowledged")
            finally:
                coordinator._ev_preserve_refresh_executing = False

        async def restore():
            events.append("restored")
            return True

        coordinator.energy_coordinator = SimpleNamespace(restore_no_discharge_mode=restore)
        task = asyncio.create_task(hold_command())
        coordinator._ev_preserve_refresh_task = task
        await started.wait()
        shutdown = asyncio.create_task(coordinator.disable())
        await asyncio.sleep(0)
        assert not shutdown.done()
        assert not task.cancelled()
        acknowledge.set()
        await shutdown
        assert events == ["hold acknowledged", "restored"]
        assert coordinator._scheduled_ev_no_discharge_active is False

    asyncio.run(run())


def test_disable_restores_uncertain_sigenergy_ev_hold(opt_module):
    async def run():
        coordinator = _disable_coordinator(opt_module)
        coordinator._scheduled_ev_no_discharge_uncertain = True
        calls = []

        async def restore():
            calls.append("restore")
            return True

        coordinator.energy_coordinator = SimpleNamespace(restore_no_discharge_mode=restore)
        await coordinator.disable()
        assert calls == ["restore"]
        assert coordinator._scheduled_ev_no_discharge_uncertain is False

    asyncio.run(run())


@pytest.mark.parametrize("marker", ["active", "uncertain"])
def test_disable_retries_failed_sigenergy_ev_hold_restore(opt_module, marker):
    async def run():
        coordinator = _disable_coordinator(opt_module)
        setattr(coordinator, "_scheduled_ev_no_discharge_" + marker, True)
        results = iter([False, True])
        calls = []

        async def restore():
            calls.append("restore")
            return next(results)

        coordinator.energy_coordinator = SimpleNamespace(restore_no_discharge_mode=restore)
        await coordinator.disable()
        assert not coordinator._enabled
        assert getattr(coordinator, "_scheduled_ev_no_discharge_" + marker)
        coordinator._monitoring_mode_active = lambda: True
        await coordinator.disable()
        assert calls == ["restore"]
        coordinator._monitoring_mode_active = lambda: False
        await coordinator.disable()
        assert calls == ["restore", "restore"]
        assert not coordinator._scheduled_ev_no_discharge_active
        assert not getattr(coordinator, "_scheduled_ev_no_discharge_uncertain", False)
        await coordinator.disable()
        assert calls == ["restore", "restore"]

    asyncio.run(run())


# Adapted from upstream PowerSync commit f8632fac.
def test_disable_drains_a_cached_charge_transition_before_restoring(
    opt_module, monkeypatch,
):
    """The HA refresh is independent of the tasks cancelled by disable()."""
    from test_battery_export_allowed_slots import _FakeBattery, _execution_coordinator

    async def run():
        reconnecting = asyncio.Event()
        contactor_settled = asyncio.Event()
        original_sleep = asyncio.sleep

        async def wait_for_contactor(delay):
            if delay == 3:
                reconnecting.set()
                await contactor_settled.wait()
            else:
                await original_sleep(delay)

        async def reconnect(**kwargs):
            return True

        battery = _FakeBattery()
        coordinator = _execution_coordinator(opt_module, battery, soc=0.5)
        shutdown_defaults = _disable_coordinator(opt_module)
        for name, value in vars(shutdown_defaults).items():
            if name not in vars(coordinator):
                setattr(coordinator, name, value)
        coordinator._enabled = True
        coordinator._last_executed_action = "off_grid"
        coordinator._execute_lock = asyncio.Lock()
        coordinator._optimization_lock = asyncio.Lock()
        action = SimpleNamespace(action="charge", power_w=5000, timestamp=opt_module.dt_util.now())
        coordinator._get_current_action = lambda: action
        coordinator._current_schedule = SimpleNamespace(actions=[action])

        async def stop(restore_normal=True):
            if restore_normal:
                await battery.restore_normal()

        coordinator._executor.stop = stop
        monkeypatch.setitem(sys.modules, "power_sync.powerwall_local.curtailment_fallback",
                            SimpleNamespace(get_fallback=lambda *_: SimpleNamespace(release=reconnect)))
        monkeypatch.setattr(opt_module.asyncio, "sleep", wait_for_contactor)

        refresh = asyncio.create_task(coordinator._execute_cached_current_action_if_changed())
        await asyncio.wait_for(reconnecting.wait(), 1)
        shutdown = asyncio.create_task(coordinator.disable())
        await original_sleep(0)
        try:
            assert not coordinator.enabled
            assert not shutdown.done()
            assert battery.restore_normal_calls == 0
        finally:
            contactor_settled.set()
            await asyncio.wait_for(asyncio.gather(refresh, shutdown), 1)
        assert battery.force_charge_calls == []
        assert battery.restore_normal_calls == 1
        assert coordinator._last_executed_action is None
        assert coordinator._current_schedule is None

    asyncio.run(run())


def test_enable_waits_for_shutdown_and_rejects_the_previous_sessions_queued_solve(opt_module):
    async def run():
        coordinator = _disable_coordinator(opt_module)
        coordinator._optimizer = object()
        coordinator._optimization_lock = asyncio.Lock()
        coordinator._energy_telemetry_ready = lambda: True
        waiting = asyncio.Event()
        release_solve = asyncio.Event()
        shutdown_saving = asyncio.Event()
        release_save = asyncio.Event()
        touched_planner = []

        async def wait_for_startup():
            waiting.set()
            await release_solve.wait()
            return True

        async def finish_save(_):
            shutdown_saving.set()
            await release_save.wait()

        async def enable():
            assert coordinator._current_schedule is None
            assert coordinator._last_optimizer_result is None
            coordinator._enabled = True
            return True

        async def detect_specs():
            touched_planner.append(True)

        coordinator._current_schedule = object()
        coordinator._last_optimizer_result = object()
        coordinator._wait_for_deferred_enable_restore = wait_for_startup
        coordinator._wait_for_restart_force_restore = _noop_async
        coordinator._cost_store.async_save = finish_save
        coordinator._enable_optimizer = enable
        coordinator._battery_specs_source = "default"
        coordinator._auto_detect_battery_specs = detect_specs
        old_solve = asyncio.create_task(coordinator._run_optimization(force=True))
        await asyncio.wait_for(waiting.wait(), 1)
        stop = asyncio.create_task(coordinator.disable())
        await asyncio.wait_for(shutdown_saving.wait(), 1)
        start = asyncio.create_task(coordinator.enable())
        await asyncio.sleep(0)
        assert not start.done()
        release_save.set()
        await asyncio.wait_for(stop, 1)
        assert await asyncio.wait_for(start, 1) is True
        release_solve.set()
        assert await asyncio.wait_for(old_solve, 1) is False
        assert touched_planner == []

    asyncio.run(run())


def test_interrupted_shutdown_yields_battery_to_new_manual_owner_before_restore(opt_module):
    async def run():
        coordinator = _disable_coordinator(opt_module)
        coordinator._optimization_lock = asyncio.Lock()
        restores = []

        async def stop_executor(*, restore_normal):
            restores.append(restore_normal)
            return True

        coordinator._executor = SimpleNamespace(stop=stop_executor)
        async with coordinator._optimization_lock:
            shutdown = asyncio.create_task(coordinator.disable())
            await asyncio.sleep(0)
            assert coordinator._enabled is False
            shutdown.cancel()
            with pytest.raises(asyncio.CancelledError):
                await shutdown
        coordinator._get_active_force_state = lambda: {"active": True, "source": "user"}
        coordinator._enable_optimizer = _noop_async
        await coordinator.enable()
        assert restores == [False]

    asyncio.run(run())


@pytest.mark.parametrize("interruption", ["cancelled", "refused", "new_manual_owner"])
def test_shutdown_retries_interrupted_executor_restore(opt_module, interruption):
    async def run():
        coordinator = _disable_coordinator(opt_module)
        entered = asyncio.Event()
        attempts = []
        first = True

        async def stop(*, restore_normal, retry_restore=False):
            nonlocal first
            attempts.append((restore_normal, retry_restore))
            if first:
                first = False
                entered.set()
                if interruption == "refused":
                    return False
                await asyncio.Event().wait()
            return True

        coordinator._executor = SimpleNamespace(stop=stop)
        task = asyncio.create_task(coordinator.disable())
        await asyncio.wait_for(entered.wait(), 1)
        if interruption == "refused":
            with pytest.raises(RuntimeError, match="optimizer_restore_pending"):
                await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if interruption == "new_manual_owner":
            coordinator._get_active_force_state = lambda: {"active": True, "source": "user"}
        coordinator._enable_optimizer = _noop_async
        await coordinator.enable()
        assert attempts == [(True, False), (interruption != "new_manual_owner", True)]

    asyncio.run(run())


def test_amber_confirmation_is_a_generation_but_equivalent_end_times_are_not(opt_module):
    price, _ = _price_update_coordinator(opt_module, current_interval_end="2026-09-04T09:50:00Z", last_generation=None)
    price.price_coordinator = type("AmberPriceCoordinator", (), {"data": price.price_coordinator.data})()
    row = price.price_coordinator.data["current"][0]
    row.update(perKwh=30, estimate=True)
    provisional = price._price_update_generation_key()
    row.update(estimate=False)
    live = price._price_update_generation_key()
    assert live != provisional
    row.update(nemTime="2026-09-04T19:50:00+10:00")
    assert price._price_update_generation_key() == live
