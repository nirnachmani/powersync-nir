import importlib
import random
import threading
from functools import wraps

import pytest
import test_optimizer_ev_cooptimization as cases

optimizer_module = cases.optimizer_module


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


@pytest.mark.parametrize("seed", [10, 3])
def test_retain_intermediate_worker_proof_even_if_serial_retry_would_timeout(
    optimizer_module, monkeypatch, seed
):
    m = optimizer_module
    merge = importlib.import_module(
        "power_sync.optimization.ev_load_plan"
    ).merge_deadline_opportunity
    smart = cases._ev_plan(
        m,
        max_power_kw=(0.0, 0.0, 0.0, 2.0, 2.0, 0.0, 0.0, 0.0),
        deadline_requirements=((4, 2.0),),
        energy_needed_kwh=2.0,
        physical_energy_cap_kwh=4.0,
        allow_battery=(False,) * 8,
    )
    price = cases._ev_plan(
        m,
        max_power_kw=(0.0, 2.0, 2.0, 0.0, 0.0, 2.0, 0.0, 0.0),
        energy_needed_kwh=0.0,
        optional_capacity_kwh=4.0,
        allow_battery=(False,) * 8,
        opportunistic_value_bands=((2.0, 0.35), (2.0, 0.005)),
    )
    p = merge(smart, price)
    base = m._solve_lp_highs
    gen = random.Random(seed)
    a = cases._kwargs()
    a.update(
        current_soc=0.55,
        load_forecast=gen.choices([0.2, 1.0, 3.0, 5.0], k=8),
        solar_forecast=gen.choices([0.0, 1.0, 3.0, 6.0], k=8),
        import_prices=[0.60, 0.12, 0.08, 0.30, 0.22, 0.40, 0.60, 0.60],
        export_prices=gen.choices([0.01, 0.07, 0.20], k=8),
        allow_battery_export=True,
        allow_grid_charge=True,
        disable_idle=True,
    )

    def run(win, candidate):
        trace = []
        work = m.OptimizationRun()
        work.overlap_ev_checks = candidate
        monkeypatch.setattr(m, "_ev_worker_limit", lambda: 3)
        with monkeypatch.context() as mp:

            @wraps(base)
            def controlled(*args, **kw):
                if kw.get("solve_role") != "ev_independent_opportunity":
                    return base(*args, **kw)
                key = m._native_mip_key(
                    *args[:6], set(kw["integer_indices"] or ()), kw["solve_role"], None
                ).hex()
                budget = (
                    kw["time_limit"]
                    if key == win
                    and (
                        not candidate
                        or threading.current_thread() is not threading.main_thread()
                    )
                    else 1e-9
                )
                r = base(*args, **dict(kw, time_limit=budget))
                trace.append((key, r.message, threading.get_ident()))
                return r

            mp.setattr(m, "_solve_lp_highs", controlled)
            opt = m.BatteryOptimizer(
                capacity_wh=9000,
                max_charge_w=4500,
                max_discharge_w=4500,
                max_grid_import_w=8000,
                interval_minutes=60,
                horizon_hours=8,
                backup_reserve=0.1,
            )
            r = work.solve(opt.optimize, **a, ev_plan=p)
        return r, trace, work.ev_timing

    ctrl, ct, _ = run(None, False)
    win = ct[1][0]
    assert win not in (ct[0][0], ct[-1][0])
    stock, s, _ = run(win, False)
    test, t, e = run(win, True)
    assert s[1][1] == "Optimal" and s[-1][1] == "Time limit reached"
    if seed == 10:
        assert ctrl.schedule.actions != stock.schedule.actions
    assert any(
        w != threading.get_ident() and key == win and z == "Optimal" for key, z, w in t
    ), "no concurrent intermediate proof"
    assert e.get("proof_replays", 0) > 0
    assert test.feasible and not test.degraded
    assert (
        test.schedule.actions == stock.schedule.actions
        and test.ev_source_by_vehicle_w == stock.ev_source_by_vehicle_w
        and test.grid_import_w == stock.grid_import_w
        and test.grid_export_w == stock.grid_export_w
    )
    assert all(
        test.lp_stats.get(k) == stock.lp_stats.get(k)
        for k in (
            "ev_independent_opportunity",
            "ev_smart_shortfalls_kwh",
            "ev_joint_economic_vehicles",
            "ev_current_economic_mode",
        )
    )


@pytest.mark.parametrize(
    "mode",
    ["cancel", "error", "limit", "positive", "changed", "pressure", "primary_limit"],
)
def test_check_lifecycle(optimizer_module, monkeypatch, mode):
    m = optimizer_module
    work = m.OptimizationRun()
    cycle = {"solves": [], "chain": 0, "pass": 0, "ev_timeout": True}
    batch = m._EVChecks(work, 2, cycle)
    empty = m._LpMatrix((0, 1))
    model = ([-1.0], empty, [], empty, [], [(0, 1)])
    opts = {
        "time_limit": m.LP_SOLVER_TIME_LIMIT_SECONDS / 4,
        "integer_indices": [0],
        "solve_role": "ev_independent_opportunity",
    }
    active = []
    errors = []
    base = m._solve_lp_highs

    def controlled(*args, **kwargs):
        child = m.OPTIMIZATION_RUN.get()
        if child is not work:
            active.append(child)
            try:
                if mode == "cancel":
                    work.superseded.set()
                    if not child.superseded.is_set():
                        errors.append("native interrupt not linked to parent")
                if mode == "error":
                    raise RuntimeError("worker failed")
                if mode in ("limit", "pressure", "primary_limit"):
                    return m._HighsResult(
                        None,
                        False,
                        "Time limit reached",
                        int(m.highspy.HighsModelStatus.kTimeLimit),
                        None,
                        {"message": "Time limit reached"},
                    )
            finally:
                active.remove(child)
        return base(*args, **kwargs)

    monkeypatch.setattr(m, "_solve_lp_highs", controlled)

    def project():
        if mode == "changed" and batch.replay:
            model[0][0] = 1.0
        answer, _ = batch.check(model, opts)
        if mode == "pressure":
            batch.check(model, opts)
            orig = batch.collect
            clock = [0.0]

            def wait_for_slot():
                orig()
                clock[0] += 2.0

            with monkeypatch.context() as patch:
                patch.setattr(batch, "collect", wait_for_slot)
                patch.setattr(
                    m, "time", type("Clock", (), {"monotonic": lambda: clock[0]})
                )
                _, reserved = batch.check(model, opts)
                assert reserved == opts["time_limit"] - 2.0
        if mode == "primary_limit":
            if batch.replay:
                assert not answer.success
            else:
                cycle["solves"].append(
                    {"role": "primary", "message": "Time limit reached"}
                )
        elif batch.replay:
            assert answer.message == "Optimal"
            assert answer.x == ([0.0] if mode == "changed" else [1.0])
        return type("Candidate", (), {"feasible": True, "degraded": False})()

    if mode == "cancel":
        with pytest.raises(m.OptimizerPlanSuperseded):
            work.solve(batch.project, project)
    else:
        work.solve(batch.project, project)
        assert batch.replay == (
            mode in ("error", "positive", "changed", "primary_limit")
        )
    assert not errors and not active
    assert not any(t.name.startswith("ev-check") for t in threading.enumerate())
    assert m._EV_CHECKS.get() is None
