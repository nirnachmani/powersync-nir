"""Replay daily import quota through a real solve and offline Sigenergy dispatch."""
from __future__ import annotations

import ast
import asyncio
import importlib
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from test_battery_export_allowed_slots import (
    COMPONENT_ROOT, _execution_coordinator, _FakeBattery, opt_module,
)
from test_battery_optimizer_export_guard import battery_optimizer_module
from test_sigenergy_controller import sigenergy_module
from test_tariff_quota import _ergon_tariff


def _force_charge_service(hass, entry):
    # Exercise the shipped service code, without starting Home Assistant or
    # registering unrelated services. The case uses its Sigenergy coordinator.
    tree = ast.parse((COMPONENT_ROOT / "__init__.py").read_text())
    handler = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_force_charge")
    namespace = dict(
        __package__="power_sync", ServiceCall=object, Any=object,
        hass=hass, entry=entry, DOMAIN="power_sync", DEFAULT_DISCHARGE_DURATION=30,
        HomeAssistantError=RuntimeError, _LOGGER=logging.getLogger(__name__),
        _control_call_source=lambda call: call.data["source"],
        _resolve_force_command_power_w=lambda _kind, watts: watts,
        _monitoring_mode_should_block_control=lambda _call: False,
    )
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "<charge-service>", "exec"), namespace)
    return namespace["handle_force_charge"]


def _adopt_result(coordinator, result, dependencies):
    # Execute the actual synchronous publication assignments with a real
    # solver result. Separate atomicity tests exercise the surrounding awaits.
    tree = ast.parse((COMPONENT_ROOT / "optimization/coordinator.py").read_text())
    names = {"_current_schedule", "_committed_custom_import_quota", "_committed_dispatch_revision", "_last_optimizer_result"}
    for method in ast.walk(tree):
        if not isinstance(method, ast.AsyncFunctionDef):
            continue
        assignments = {
            target.attr: node for node in ast.walk(method) if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Attribute) and target.attr in names
        }
        if "_committed_custom_import_quota" in assignments:
            assert assignments.keys() == names
            nodes = assignments.values()
            exec(compile(ast.Module(body=sorted(nodes, key=lambda node: node.lineno), type_ignores=[]),
                         "<publish-custom-quota>", "exec"),
                 dict(self=coordinator, result=result, custom_import_dependencies=dependencies))
            return
    raise AssertionError("Could not locate the schedule's quota publication")


@pytest.mark.parametrize("case", [
    "baseline", "valid", "superseded", "invalidated", "expired", "manual",
    "insufficient", "invalidated_at_service", "invalidated_before_mode",
    "replaced_before_dispatch",
])
def test_daily_reset_quota_survives_only_to_current_native_charge(
    opt_module, sigenergy_module, battery_optimizer_module, monkeypatch, case,
):
    battery = _FakeBattery()
    c = _execution_coordinator(opt_module, battery, soc=.2)
    c.battery_system = "sigenergy"
    c._enabled = True
    c._config.allow_grid_charge = True
    c._config.max_charge_w = 5000
    c._config.grid_charge_soc_cap = .95
    c._entry.entry_id = c.entry_id
    c._custom_tariff = _ergon_tariff
    c._schedule_cost_save = lambda: None
    totals: dict[str, float] = {}
    c._get_energy_data = lambda: {"energy_summary": totals, "battery_level": 20.}
    midnight = datetime.fromisoformat("2026-07-15T00:00:00+10:00")
    now = midnight
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: now)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(opt_module.dt_util, "as_local", lambda value: value)

    if case == "baseline":
        # Replay the unchanged fork's settlement path; only this call site is
        # different in the baseline. The same downstream solve sees no credit.
        monkeypatch.setattr(opt_module.QuotaLedger, "observe_daily_total",
                            lambda ledger, direction, total, at, **_: ledger.observe_cumulative(direction, total, at))
    for hour, minute, total in ((0, 1, 12), (1, 2, 0), (11, 0, 1), (12, 0, 7)):
        now = midnight + timedelta(hours=hour, minutes=minute)
        totals["grid_import_today_kwh"] = total
        c._settle_custom_tariff_quota_measurements(now, 0.)
    slot = now
    timestamps = [slot + timedelta(minutes=5*i) for i in range(12)]
    c._price_timestamps = lambda n: timestamps[:n]
    prices = [.08101] * 12
    load, solar, sell = [1.] * 12, [0.] * 12, [0.] * 12
    c._last_display_import_prices = prices.copy()
    c._apply_custom_tariff_quota_optimizer_inputs(prices, sell)
    allowed = c._apply_custom_tariff_quota_grid_charge_limit([True] * 12, solar, load)
    dependencies = c._custom_import_dependencies(timestamps)
    solver = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=13_500, max_charge_w=5_000, max_discharge_w=5_000,
        efficiency=1., backup_reserve=.1, hardware_reserve=.1,
        interval_minutes=5, horizon_hours=1, terminal_weight=1.,
        target_charge_power_supported=True,
    )
    solver.set_quota_bonus_groups(
        import_group_ids=c._last_import_bonus_group_ids,
        import_caps_by_group=c._last_import_bonus_caps_by_group,
        export_group_ids=None, export_caps_by_group=None,
    )
    result = solver.optimize(
        import_prices=prices, export_prices=sell, solar_forecast=solar,
        load_forecast=load, current_soc=.2, allow_grid_charge=True,
        grid_charge_allowed=allowed, allow_battery_export=[False] * 12,
        import_bonus_prices=c._last_zerocharge_bonus_prices,
        import_bonus_cap_kwh=c._last_zerocharge_bonus_cap_kwh, schedule_timestamps=timestamps,
    )
    assert result.feasible and not result.degraded
    _adopt_result(c, result, dependencies)
    first = result.schedule.actions[0]
    assert first.action == ("self_consumption" if case == "baseline" else "charge")
    assert c._last_zerocharge_bonus_cap_kwh == (0. if case == "baseline" else 18.)

    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    writes, service_calls = [], []

    def invalidate():
        nonlocal now
        now += timedelta(seconds=30)
        totals["grid_import_today_kwh"] = 0.
        c._settle_custom_tariff_quota_measurements(now, 0.)
        assert c._custom_tariff_quota_ledger.state.confidence == "unknown"

    async def connect():
        nonlocal now
        await asyncio.sleep(0)
        if case == "superseded":
            c._current_schedule = SimpleNamespace(actions=[SimpleNamespace(timestamp=slot, action="self_consumption")])
        elif case == "invalidated":
            invalidate()
        elif case == "insufficient":
            now += timedelta(seconds=30)
            totals["grid_import_today_kwh"] = 24.9
            c._settle_custom_tariff_quota_measurements(now, 0.)
            assert c._custom_tariff_quota_ledger.state.confidence == "authoritative"
            assert c._custom_tariff_quota_ledger.remaining_kwh("custom_tariff_import_quota") == pytest.approx(.1)
        elif case == "expired":
            now += timedelta(minutes=5)
        elif case == "manual":
            c._force_state_getter = lambda: {"active": True, "source": "user", "type": "charge"}
        return True

    async def write_registers(*, address, values, **_):
        writes.append((address, values))
        if case == "invalidated_before_mode" and address == controller.REG_REMOTE_EMS_ENABLE:
            invalidate()
        return SimpleNamespace(isError=lambda: False)

    controller.connect = connect
    controller._client = SimpleNamespace(connected=True, write_registers=write_registers)
    c.hass.data["power_sync"] = {c.entry_id: {"sigenergy_coordinator": SimpleNamespace(_controller=controller)}}
    service = _force_charge_service(c.hass, c._entry)

    async def async_call(domain, name, data, *, blocking):
        assert (domain, name, blocking) == ("power_sync", "force_charge", True)
        service_calls.append(data)
        if case == "invalidated_at_service":
            await asyncio.sleep(0)
            invalidate()
        return await asyncio.create_task(service(SimpleNamespace(data=data, context=SimpleNamespace(user_id=None, parent_id=None))))

    c.hass.services = SimpleNamespace(async_call=async_call)
    wrapper = importlib.import_module("power_sync.optimization.battery_controller")
    c._executor.battery_controller = wrapper.BatteryControllerWrapper(c.hass, "sigenergy")
    c.get_api_data = lambda: {}
    c.async_set_updated_data = lambda _data: None

    async def dispatch():
        c._execute_lock = asyncio.Lock()
        if case == "replaced_before_dispatch":
            c.battery_system = "sungrow"  # No Sigenergy-specific lock check.
            async with c._execute_lock:
                task = asyncio.create_task(c._execute_current_action_and_publish(first, execution_trigger="price_update"))
                await asyncio.sleep(0)
                successor = SimpleNamespace(schedule=SimpleNamespace(actions=[
                    SimpleNamespace(timestamp=slot, action="self_consumption"),
                ]))
                _adopt_result(c, successor, None)
            await task
        else:
            await c._execute_current_action_and_publish(first, execution_trigger="price_update")

    asyncio.run(dispatch())
    assert len(service_calls) == (0 if case in {"baseline", "replaced_before_dispatch"} else 1)
    if case == "valid":
        assert service_calls[0]["power_w"] == pytest.approx(5000.)
        assert writes == [
            (controller.REG_ESS_MAX_CHARGE_LIMIT, controller._from_unsigned32(5000)),
            (controller.REG_REMOTE_EMS_ENABLE, [1]),
            (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_CHARGE_PV]),
        ]
    else:
        assert [address for address, _ in writes] == (
            [controller.REG_ESS_MAX_CHARGE_LIMIT, controller.REG_REMOTE_EMS_ENABLE]
            if case == "invalidated_before_mode" else []
        )
        assert not c._optimizer_force_state["active"]
