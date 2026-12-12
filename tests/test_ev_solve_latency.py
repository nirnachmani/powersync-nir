import importlib, pytest
import test_optimizer_ev_cooptimization as cases
from test_optimizer_ev_cooptimization import optimizer_module
from functools import wraps


def test_isolate_held_timeout_before_the_doomed_primary(optimizer_module, monkeypatch):
    m = optimizer_module
    a = cases._kwargs()
    a.update(
        current_soc=1.0,
        load_forecast=[0.0] * 8,
        solar_forecast=[0.0] * 8,
        import_prices=[0.60, 0.12, 0.01, 0.40] + [0.6] * 4,
        export_prices=[0.0] * 8,
        allow_battery_export=False,
        allow_grid_charge=False,
        disable_idle=True,
    )
    smart = cases._ev_plan(
        m,
        max_power_kw=(0.0, 0.0, 2.0) + (0.0,) * 5,
        deadline_requirements=((2, 2.0),),
        energy_needed_kwh=2.0,
        physical_energy_cap_kwh=4.0,
        allow_battery=(False,) * 8,
    )
    price = cases._ev_plan(
        m,
        max_power_kw=(0.0, 2.0, 0.0, 2.0) + (0.0,) * 4,
        energy_needed_kwh=0.0,
        optional_capacity_kwh=4.0,
        allow_battery=(False,) * 8,
        opportunistic_value_bands=((2.0, 0.35), (2.0, 0.005)),
    )
    p = importlib.import_module(
        "power_sync.optimization.ev_load_plan"
    ).merge_deadline_opportunity(smart, price)
    base = m._solve_lp_highs

    pr = importlib.import_module("power_sync.optimization.planning_run")
    roles = []

    @wraps(base)
    def observe(*args, **kw):
        role = kw.get("solve_role", "primary")
        if role == "ev_independent_opportunity" and not roles:
            kw["time_limit"] = 1e-9
        r = base(*args, **kw)
        roles.append((role, r.message))
        return r

    monkeypatch.setattr(m, "_solve_lp_highs", observe)
    o = m.BatteryOptimizer(
        capacity_wh=40000,
        max_charge_w=0,
        max_discharge_w=0,
        max_grid_import_w=16100,
        interval_minutes=60,
        horizon_hours=8,
    )
    work = pr.OptimizationRun(abort_limited_held_pass=True)
    with pytest.raises(pr.HeldSolveRequiresIsolation):
        work.solve(o.optimize, **a, ev_plan=p)
    assert roles == [("ev_independent_opportunity", "Time limit reached")], roles
    work.abort_limited_held_pass = False
    r = work.solve(o.optimize, **a, ev_plan=p)
    assert r.lp_stats[
        "ev_independent_opportunity"
    ] == "verified" and r.ev_charge_by_vehicle_w["car"][1] == pytest.approx(2000)
