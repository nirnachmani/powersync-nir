"""Exercise speculative comparison workers, including real HiGHS and stale inputs."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from test_optimizer_ev_cooptimization import optimizer_module  # noqa: F401


@pytest.mark.parametrize('live_ev,expired_at_start', [(True, True), (True, False), (False, False),
                                                       ('history', False), ('smart', False), ('request', False)])
def test_expired_shared_first_slot_does_not_launch_another_solve(optimizer_module, tmp_path, live_ev, expired_at_start):
    import ast
    import importlib
    import logging
    import json
    from test_decision_diagnostics_writer import load_writer
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    planning_run = importlib.import_module('power_sync.optimization.planning_run')

    source = Path(__file__).parents[1] / 'custom_components/power_sync/optimization/coordinator.py'
    node = next(node for node in ast.walk(ast.parse(source.read_text()))
                if isinstance(node, ast.AsyncFunctionDef) and node.name == '_run_optimizer_once')
    namespace = {}
    module = ast.parse('''
from __future__ import annotations
def bind(self, planning_run, solve_arguments, schedule_timestamps, dt_util, request_started, diagnostic_observer, lock_wait_seconds):
    parallel_solar = None
    parallel_solar_used = False
    rollover_prepared = None
    ev_charge_plan = ()
    detach_amber_inputs = lambda arguments: None
    remember_amber_inputs = lambda result, snapshot: result
    return _run_optimizer_once
''')
    bind = module.body[1]
    assert isinstance(bind, ast.FunctionDef)
    bind.body.insert(-1, node)
    exec(compile(module, str(source), 'exec'), namespace)
    start = datetime(2026, 12, 5, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    now = end if expired_at_start else start
    calls = []

    def optimize():
        nonlocal now
        calls.append(now)
        if live_ev == 'history':
            subject._historical_ev_generation = 1
        elif live_ev == 'smart':
            subject._smart_availability_generation = 1
        elif live_ev == 'request':
            subject.hass.data['power_sync']['site']['_shared_opportunity_request'] = None
        else:
            now = end
        return object()

    async def job(fn, *args):
        return fn(*args)

    replan = []
    subject = SimpleNamespace(_pending_shared_opportunity={
                                  'mode': 'price_level_recovery', 'generation': 'c' * 32,
                                  'profile': 'shared_ev_profile_a', 'decided_at': start,
                              } if live_ev else None, _decision_diagnostic_trace_id='d' * 32,
                              _optimizer=SimpleNamespace(optimize=optimize),
                              _schedule_settings_reoptimization=lambda: replan.append(now),
                              hass=SimpleNamespace(async_add_executor_job=job))
    subject.config_entry = SimpleNamespace(entry_id='site')
    subject.hass.data = {'power_sync': {'site': {'_shared_opportunity_request': subject._pending_shared_opportunity}}}
    namespace.update(historical_ev_generation=0, smart_availability_generation=0, DOMAIN='power_sync')
    namespace['OptimizerPlanSuperseded'] = planning_run.OptimizerPlanSuperseded
    namespace['monotonic'] = lambda: 302.
    namespace['_LOGGER'] = logging.getLogger(__name__)

    async def run():
        writer = load_writer().AsyncDecisionWriter(tmp_path)
        writer.start()
        work = planning_run.OptimizationRun(tracking_ev_inputs=True)
        solve = namespace['bind'](subject, work, lambda *a: (), [start, end],
                                  SimpleNamespace(now=lambda: now), 0., writer, 25.)
        try:
            if isinstance(live_ev, str):
                with pytest.raises(planning_run.OptimizerPlanSuperseded):
                    await solve()
                assert work.superseded.is_set()
                return
            if not live_ev:
                await solve()
                await solve()
                return
            with pytest.raises(planning_run.OptimizerPlanSuperseded, match='first slot expired'):
                await solve()
                await solve()  # Simulate a normally required second comparison.
        finally:
            await writer.close()

    asyncio.run(run())
    assert calls == ([] if expired_at_start else [start] if live_ev else [start, end])
    if isinstance(live_ev, str):
        return  # The enclosing coordinator schedules the replacement.
    assert replan == ([end] if live_ev else [])
    records = [json.loads(line) for path in tmp_path.glob('ev-*.jsonl') for line in path.read_text().splitlines()]
    assert len(records) == int(live_ev)
    if live_ev:
        item = records[0]
        assert item['opportunity_generation'] == 'c' * 32
        assert item['trace_id'] == 'd' * 32
        assert item['phase'] == 'first_slot_expired'
        assert item['slot_end'] == end.isoformat()
        assert item['lock_wait_seconds'] == 25
        assert item['run_elapsed_seconds'] == 302


@pytest.mark.parametrize('change', [None, 'inputs', 'configuration', 'recovery', 'unproven'])
def test_counterfactual_overlaps_main_but_only_reuses_current_proven_work(optimizer_module, change):
    from power_sync.optimization.planning_run import OptimizationRun, SolarComparison
    run = OptimizationRun()
    gate = Barrier(2, timeout=5)

    class Optimizer:
        config = 5

        def __init__(self):
            self.config = 5
            self._below_reserve_recovery_target: float | None = None

        def optimize(self, tariff):
            gate.wait()
            self._initial_solar_energy_kwh = 3.0
            return SimpleNamespace(feasible=True, degraded=False, solver_used='highs',
                lp_stats={'cycle': {'solves': [{'message': 'Time limit reached' if change == 'unproven' else 'Optimal'}]}},
                tariff=tariff)

    async def scenario():
        optimizer = Optimizer()
        loop = asyncio.get_running_loop()
        job = lambda fn, *args: loop.run_in_executor(pool, fn, *args)
        comparison = SolarComparison.start(run, optimizer, (1,), None, job)
        await job(gate.wait)
        assert not hasattr(optimizer, '_initial_solar_energy_kwh')
        if change == 'configuration':
            optimizer.config = 6
        if change == 'recovery':
            optimizer._below_reserve_recovery_target = .4
        value = await comparison.consume(optimizer, (2 if change == 'inputs' else 1,), job)
        await comparison.drain()
        if change is None:
            assert value.tariff == 1 and optimizer._initial_solar_energy_kwh == 3.0
        else:
            assert value is None and not hasattr(optimizer, '_initial_solar_energy_kwh')

    with ThreadPoolExecutor(max_workers=2) as pool:
        asyncio.run(scenario())


@pytest.mark.parametrize('optional,future,prior,current,expected', [
    (True, 7., 8., 7.9, False), (True, 7., 8., 8., True),
    (False, 7., 8., 7.9, True), (True, 0., 8., 7.9, True),
    (True, 7., None, 7.9, True), (True, 7., 8., None, True),
])
def test_speculation_admission_for_changing_provenance(optimizer_module, optional, future, prior, current, expected):
    from power_sync.optimization.planning_run import SolarComparison
    plan = SimpleNamespace(optional_only=optional, max_power_kw=(0., future))
    result = SimpleNamespace(feasible=True, degraded=False, solver_used='highs',
        lp_stats={'cycle': {'solves': [{'role': 'primary', 'message': 'Time limit reached'}]}})
    assert SolarComparison.worth_precomputing([plan], prior, current, result) is expected


def test_inventory_drift_without_a_previous_primary_limit_keeps_worker(optimizer_module):
    from power_sync.optimization.planning_run import SolarComparison
    plan = SimpleNamespace(optional_only=True, max_power_kw=(0., 7.))
    assert SolarComparison.worth_precomputing([plan], 8., 7.9)


@pytest.mark.parametrize('role,status,feasible,degraded,solver', [
    ('primary', 'Optimal', True, False, 'highs'),
    ('ev_solar_economic_tiebreak', 'Time limit reached', True, False, 'highs'),
    ('primary', 'Time limit reached', False, False, 'highs'),
    ('primary', 'Time limit reached', True, True, 'highs'),
    ('primary', 'Time limit reached', True, False, 'greedy'),
])
def test_nonqualifying_previous_result_keeps_worker(optimizer_module, role, status, feasible, degraded, solver):
    from power_sync.optimization.planning_run import SolarComparison
    plan = SimpleNamespace(optional_only=True, max_power_kw=(0., 7.))
    result = SimpleNamespace(feasible=feasible, degraded=degraded, solver_used=solver,
        lp_stats={'cycle': {'solves': [{'role': role, 'message': status}]}})
    assert SolarComparison.worth_precomputing([plan], 8., 7.9, result)


def test_comparison_cancellation_drains_worker_without_publishing(optimizer_module):
    from power_sync.optimization.planning_run import OptimizationRun, SolarComparison
    loop_ready = Barrier(2, timeout=5)
    finish = Barrier(2, timeout=5)

    class Optimizer:
        def optimize(self):
            loop_ready.wait()
            finish.wait()
            return None

    async def scenario():
        loop = asyncio.get_running_loop()
        job = lambda fn, *args: loop.run_in_executor(pool, fn, *args)
        run = OptimizationRun()
        opt = Optimizer()
        comparison = SolarComparison.start(run, opt, (), None, job)
        await job(loop_ready.wait)
        task = asyncio.create_task(comparison.consume(opt, (), job))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        await job(finish.wait)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert comparison.worker.done() and run.superseded.is_set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        asyncio.run(scenario())


def test_held_solve_timeout_retires_speculation_and_retries_in_isolation(optimizer_module):
    from power_sync.optimization.planning_run import OptimizationRun, SolarComparison
    gate = Barrier(2, timeout=5)

    class Optimizer:
        def optimize(self):
            gate.wait()
            return SimpleNamespace()

    async def scenario():
        loop = asyncio.get_running_loop()
        job = lambda fn, *args: loop.run_in_executor(pool, fn, *args)
        opt, run = Optimizer(), OptimizationRun()
        comparator = SolarComparison.start(run, opt, (), None, job)
        await job(gate.wait)
        partial = SimpleNamespace(lp_stats={"cycle": {"solves": [{"message": "Time limit reached"}]}})
        async def retry():
            assert comparator.worker.done()
            assert not run.superseded.is_set()
            return 'serial proof'
        assert await comparator.retry_held_if_limited(partial, retry) == 'serial proof'

    with ThreadPoolExecutor(max_workers=2) as pool:
        asyncio.run(scenario())


@pytest.mark.parametrize('limit_role,should_retry', [
    ('ev_solar_economic_tiebreak', False),
    ('primary', True),
    ('ev_independent_opportunity', True),
    ('smart_deadline', True),
    (None, True),
])
def test_held_retry_preserves_required_proof_but_ignores_optional_solar_limit(
    optimizer_module, limit_role, should_retry,
):
    from power_sync.optimization.planning_run import OptimizationRun, SolarComparison

    async def scenario():
        run = OptimizationRun()
        worker_run = OptimizationRun(parent=run)
        worker = asyncio.get_running_loop().create_future()
        worker.set_result(None)
        comparison = SolarComparison(run, worker_run, worker, None, None, (), None)
        result = SimpleNamespace(feasible=True, degraded=False, solver_used='highs', lp_stats={
            'message': 'Optimal', 'cycle': {'solves': [
                {'role': 'primary', 'message': 'Optimal'},
                {'role': limit_role, 'message': 'Time limit reached'},
            ]},
        })
        isolated = object()

        async def retry():
            assert worker_run.superseded.is_set()
            return isolated

        assert await comparison.retry_held_if_limited(result, retry) is (isolated if should_retry else result)
        assert worker_run.superseded.is_set() == should_retry

    asyncio.run(scenario())


def test_equivalent_native_proof_reuse_is_exact_and_local(optimizer_module, monkeypatch):
    m = optimizer_module
    highs_cls = m.highspy.Highs
    calls = 0

    class CountedHighs(highs_cls):
        def run(self):
            nonlocal calls
            calls += 1
            return super().run()

    monkeypatch.setattr(m.highspy, 'Highs', CountedHighs)

    def solve(rhs=1.0, initial=(0.0, 1.0), swap=False):
        aeq, aub = m._LpMatrix((1, 2)), m._LpMatrix((0, 2))
        for i in (1, 0) if swap else (0, 1):
            aeq[0, i] = 1.0
        return m._solve_lp_highs([-2.0, -1.0], aub, [], aeq, [rhs], [(0, 1)] * 2,
                                 5.0, integer_indices=[0, 1],
                                 solve_role='primary', initial_solution=initial)

    def within_request():
        first = solve()
        assert first.success and first.x == [1.0, 0.0]
        first.x[0] = 0.0  # The caller cannot mutate the stored proof.
        second = solve()
        assert second.success and second.x == [1.0, 0.0]
        assert calls == 1 and second.stats['proof_reused'] is True
        assert not second.stats.get('native_time_s', 0)
        assert solve(rhs=2.0).x == [1.0, 1.0]
        assert solve(initial=(1.0, 0.0)).x == [1.0, 0.0]
        assert solve(swap=True).x == [1.0, 0.0]
        assert calls == 4  # Never reuse on changed rows or start.

    m.OptimizationRun().solve(within_request)
    assert m.OptimizationRun().solve(solve).success
    assert calls == 5


def test_a_limited_incumbent_is_not_a_reusable_proof(optimizer_module, monkeypatch):
    m = optimizer_module
    highs_cls = m.highspy.Highs
    calls = 0

    class LimitedOnceHighs(highs_cls):
        def run(self):
            nonlocal calls
            calls += 1
            return super().run()

        def getModelStatus(self):
            if calls == 1:
                return m.highspy.HighsModelStatus.kTimeLimit
            return super().getModelStatus()

    monkeypatch.setattr(m.highspy, 'Highs', LimitedOnceHighs)

    def scenario():
        matrix = m._LpMatrix((0, 1))
        def solve():
            return m._solve_lp_highs([-1.0], matrix, [], matrix, [], [(0, 1)], 5.0,
                                     integer_indices=[0])
        limited = solve()
        assert limited.success and limited.x == [1.0] and limited.message == 'Time limit reached'
        assert not limited.stats.get('proof_reused')
        assert solve().message == 'Optimal' and calls == 2
        assert solve().stats['proof_reused'] and calls == 2

    m.OptimizationRun().solve(scenario)


@pytest.mark.parametrize('role', ['primary', 'ev_independent_opportunity', 'ev_solar_economic_tiebreak'])
def test_speculative_held_stops_at_first_limited_required_pass(optimizer_module, monkeypatch, role):
    m = optimizer_module
    from power_sync.optimization.planning_run import SolarComparison

    original_highs = m.highspy.Highs
    calls = []

    class FirstStatusLimited(original_highs):
        def getModelStatus(self):
            if len(calls) == 1:
                return m.highspy.HighsModelStatus.kTimeLimit
            return super().getModelStatus()

    monkeypatch.setattr(m.highspy, 'Highs', FirstStatusLimited)
    matrix = m._LpMatrix((0, 1))

    @m._record_lp_pass
    def solve_pass(self, solve_role):
        calls.append(solve_role)
        result = m._solve_lp_highs([-1.0], matrix, [], matrix, [], [(0, 1)], 5.0,
                                  integer_indices=[0], solve_role=solve_role)
        return SimpleNamespace(lp_stats=result.stats, solver_used='highs')

    @m._record_optimizer_cycle
    def held(self):
        solve_pass(self, role)
        return solve_pass(self, 'primary')

    async def scenario():
        run = m.OptimizationRun()
        worker = asyncio.get_running_loop().create_future()
        worker.set_result(None)
        worker_run = m.OptimizationRun(parent=run)
        comparison = SolarComparison(run, worker_run, worker, None, None, (), None)
        launched = []

        async def attempt():
            launched.append(worker_run.superseded.is_set())
            return run.solve(held, None)

        result = await comparison.solve_held(attempt)
        assert result.lp_stats['message'] == 'Optimal'
        if role == 'ev_solar_economic_tiebreak':
            assert launched == [False]
            assert calls == [role, 'primary']
            assert not worker_run.superseded.is_set()
        else:
            assert launched == [False, True]
            # Exactly one pass in the discarded attempt, then both serial passes.
            assert calls == [role, role, 'primary']
            assert worker_run.superseded.is_set()

    asyncio.run(scenario())



@pytest.mark.parametrize('change', ['match', 'miss', 'config', 'price', 'deadline', 'recovery', 'hold',
                                    'inventory_matters', 'timeout', 'denied', 'failed', 'no_floor', 'one_cpu'])
def test_reserve_overlap_is_only_an_exact_optional_second_pass(optimizer_module, change, monkeypatch):
    from power_sync.optimization.planning_run import OptimizationRun, ReserveComparison
    from datetime import datetime, timezone
    from types import SimpleNamespace as NS

    class Solver:
        def __init__(self):
            self.backup_reserve = .65
            self.capacity_kwh = 50
            self._initial_solar_energy_kwh = 2.

        def update_config(self, backup_reserve):
            self.backup_reserve = backup_reserve

        def optimize(self, import_prices, current_soc, allow_grid_charge, ev_plan, initial_solar_energy_kwh):
            self._initial_solar_energy_kwh = initial_solar_energy_kwh
            if change == 'failed':
                raise RuntimeError('worker failed')
            return NS(feasible=True, degraded=False, solver_used='highs', modeled_backup_reserve=self.backup_reserve,
                      lp_stats={'mode_converged': True, 'ev_charge_now_joint': {'adoptable': change != 'denied'},
                                'cycle': {'solves': [{'message': 'Time limit reached' if change == 'timeout' else 'Optimal'}]}})

    async def check():
        run = OptimizationRun()
        opt = Solver()
        plan = NS(optional_only=change != 'deadline', opportunity_power_kw=7, smart_overlap=None,
                  solar_priority_now=True, recovery_threshold_kwh=0., deadline_requirements=())
        request = {'mode': 'price_level_recovery' if change == 'recovery' else 'solar_surplus'}
        monkeypatch.setattr(ReserveComparison, 'cpu_available', staticmethod(lambda: change != 'one_cpu'))
        previous = NS(feasible=True, degraded=False, modeled_backup_reserve=.65)
        eligible = ReserveComparison.eligible(opt, [plan], request, previous, None if change == 'no_floor' else .2,
                                              [change == 'hold'])
        if change in ('hold', 'no_floor', 'deadline', 'recovery', 'one_cpu'):
            assert not eligible
            return
        assert eligible
        submit = lambda fn,*args: asyncio.get_running_loop().run_in_executor(None, fn, *args)
        args = ([.11], .90, change != 'inventory_matters', [plan], 3.)
        worker = ReserveComparison.start(run, opt, args, .65, submit, decision_time=datetime.now(timezone.utc))
        if change == 'price':
            args[0][0] = .12
        if change == 'config':
            opt.capacity_kwh = 51
        if change == 'miss':
            opt.update_config(.59)
        value = await worker.consume(opt, (*args[:-1], 3.01), submit)
        await worker.drain(discard=value is None)
        assert worker.worker.done()
        assert (value is not None) == (change == 'match')
        assert opt._initial_solar_energy_kwh == (3.01 if value else 2.)
        assert run.ev_timing['reserve_outcome'] == ('accepted' if value else {
            'miss': 'wrong_floor', 'failed': 'worker_error', 'denied': 'unproven', 'timeout': 'unproven',
        }.get(change, 'inputs_changed'))
    asyncio.run(check())
