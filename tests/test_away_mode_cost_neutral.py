"""Cost Neutral's saved goal, Away solve policy and in-flight dispatch fence."""

import asyncio
import importlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_battery_export_allowed_slots import _cost_neutral_accounting_coordinator, opt_module
from test_battery_optimizer_export_guard import battery_optimizer_module


START = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def _inputs(coordinator, solar=None):
    return coordinator._cost_neutral_solve_inputs(
        now=START, timestamps=[START + timedelta(hours=i) for i in range(4)],
        import_prices=[0.25] * 4, export_prices=[0.60] * 4,
        export_bonus_prices=None, export_bonus_cap_kwh=None,
        import_bonus_prices=None, import_bonus_cap_kwh=None,
        solar=solar if solar is not None else [0.0] * 4, load=[0.0] * 4, current_soc=0.80,
    )


@pytest.mark.parametrize("joint_ev", [False, True], ids=["battery-only", "joint-ev"])
def test_away_temporarily_removes_budget_not_reserve_or_export_permission(
    opt_module, battery_optimizer_module, joint_ev,
):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "amber")
    coordinator._actual_export_earnings_today = 5.0  # Already covered today's supply charge.
    coordinator._load_estimator = SimpleNamespace(away_mode=False)
    assert battery_optimizer_module.HIGHS_AVAILABLE
    coordinator._optimizer = battery_optimizer_module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=5_000, max_discharge_w=5_000,
        max_grid_export_w=2_000, max_grid_import_w=3_000, hardware_reserve=0.10, backup_reserve=0.30,
        efficiency=1.0, interval_minutes=60, horizon_hours=4,
        terminal_weight=0.0, allow_greedy_fallback=False,
    )
    solar = [0.0, 0.0, 0.0, 2.0 if joint_ev else 0.0]
    car = battery_optimizer_module.EVChargePlan(
        vehicle_id="shared_ev_profile_a", energy_needed_kwh=2.0, max_power_kw=(0.0, 0.0, 0.0, 2.0),
        charge_efficiency=1.0, allow_grid=(False,) * 4, allow_battery=(False,) * 4, allow_solar=(True,) * 4,
    ) if joint_ev else None

    def solve(plan, *, allow_export=True):
        result = coordinator._optimizer.optimize(
            import_prices=[0.25] * 4, export_prices=[0.60] * 4,
            solar_forecast=solar, load_forecast=[0.0] * 4, current_soc=0.80,
            allow_grid_charge=False, allow_battery_export=allow_export,
            schedule_timestamps=[START + timedelta(hours=i) for i in range(4)],
            cost_neutral_plan=plan, ev_plan=car, prevent_simultaneous_grid_flow=True,
        )
        assert result.feasible and result.solver_used == "highs"
        if joint_ev:
            assert result.ev_charge_by_vehicle_w["shared_ev_profile_a"] == pytest.approx([0, 0, 0, 2000])
            sources = result.ev_source_by_vehicle_w["shared_ev_profile_a"]
            assert sources["solar"] == pytest.approx([0, 0, 0, 2000])
            assert sources["grid"] == sources["battery"] == pytest.approx([0] * 4)
            assert result.grid_export_w[3] == pytest.approx(0)
        return result

    home, _ = _inputs(coordinator, solar)
    assert home is not None
    assert sum(solve(home).grid_export_w) == pytest.approx(0)

    coordinator._load_estimator.away_mode = True
    away, status = _inputs(coordinator, solar)
    assert away is None, f"Away stayed budgeted at {sum(solve(away).grid_export_w) / 1000} kWh export"
    assert status == {"enabled": True, "effective_mode": "standard",
                      "reason": "paused_for_away_mode", "paused_for_away_mode": True}
    assert coordinator.cost_neutral_enabled
    away_result = solve(away)
    assert sum(away_result.grid_export_w) / 1000 == pytest.approx(5.0)  # One-hour slots.
    assert max(away_result.grid_export_w) <= 2000.1
    assert min(action.soc for action in away_result.schedule.actions) == pytest.approx(0.30)
    assert sum(solve(away, allow_export=False).grid_export_w) == pytest.approx(0)

    coordinator._load_estimator.away_mode = False
    returned, _ = _inputs(coordinator, solar)
    assert returned is not None
    assert sum(solve(returned).grid_export_w) == pytest.approx(0)


@pytest.mark.parametrize("profit_max", [False, True])
def test_away_does_not_override_another_saved_goal(opt_module, profit_max):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "amber")
    coordinator._config.cost_neutral_enabled = False
    coordinator._config.profit_max_enabled = profit_max
    coordinator._load_estimator = SimpleNamespace(away_mode=True)
    plan, status = _inputs(coordinator)
    assert plan is None
    assert status == {"enabled": False, "effective_mode": "profit_max" if profit_max else "standard",
                      "reason": "disabled"}


def test_away_transition_revokes_unissued_old_plan_without_clearing_live_owners(opt_module, monkeypatch):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "amber")
    planning = importlib.import_module("power_sync.optimization.planning_run")
    const = sys.modules["power_sync.const"]
    monkeypatch.setattr(const, "CONF_AWAY_ENABLED_AT", "away_enabled_at", raising=False)
    monkeypatch.setattr(const, "CONF_AWAY_DISABLED_AT", "away_disabled_at", raising=False)
    now = START
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: now)

    class LoadHistory:
        away_enabled_at = None
        away_disabled_at = None
        invalidate_cache = Mock()

        @property
        def away_mode(self):
            return bool(self.away_enabled_at and not self.away_disabled_at)

    entry_state = {"force_discharge_state": {"active": True, "source": "user"}}
    coordinator.hass.data["power_sync"] = {coordinator.entry_id: entry_state}
    coordinator._entry.options["cost_neutral_enabled"] = True
    updates = []

    def update_entry(entry, *, options):
        updates.append(entry_state.pop("_skip_reload", False))
        entry.options = options

    coordinator.hass.config_entries = SimpleNamespace(async_update_entry=update_entry)
    coordinator._load_estimator = LoadHistory()
    coordinator._enabled = True
    coordinator._executor = object()
    coordinator._execute_optimizer_action = AsyncMock()
    coordinator.async_set_updated_data = Mock()
    coordinator.get_api_data = lambda: {}
    requests = coordinator._schedule_settings_reoptimization = Mock()
    live_force = coordinator._optimizer_force_state = object()
    live_manual = entry_state["force_discharge_state"]

    async def scenario():
        nonlocal now
        coordinator._execute_lock = asyncio.Lock()
        for new_away_mode in (True, False):
            old_run = coordinator._active_optimization_run = planning.OptimizationRun()
            coordinator._current_schedule = object()
            coordinator._last_optimizer_result = object()
            coordinator._adopted_smart_handover = {"shared_ev_profile_a": object()}
            coordinator._cost_neutral_status = {"reason": "covered" if new_away_mode else "paused_for_away_mode"}
            old_export = SimpleNamespace(action="export")
            async with coordinator._execute_lock:
                pending = asyncio.create_task(coordinator._execute_current_action_and_publish(old_export))
                await asyncio.sleep(0)
                assert not pending.done()
                with planning.optimizer_dispatch_scope(coordinator):
                    coordinator.set_away_mode(new_away_mode)
                    with pytest.raises(planning.OptimizerDispatchSuperseded):
                        planning.require_current_dispatch(coordinator)
            await pending
            with pytest.raises(planning.OptimizerPlanSuperseded):
                old_run.check_current()
            coordinator._execute_optimizer_action.assert_not_awaited()
            assert coordinator._current_schedule is coordinator._last_optimizer_result is None
            assert coordinator._adopted_smart_handover == {}
            assert coordinator._optimizer_force_state is live_force
            assert entry_state["force_discharge_state"] is live_manual
            assert coordinator._entry.options["cost_neutral_enabled"] is True
            assert coordinator.away_mode is new_away_mode
            now += timedelta(hours=2)

        assert coordinator._entry.options["away_disabled_at"] is not None
        assert updates == [True, True]
        assert requests.call_count == 2

    asyncio.run(scenario())
