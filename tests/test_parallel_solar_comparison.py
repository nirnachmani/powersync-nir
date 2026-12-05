"""Exercise speculative comparison workers, including real HiGHS and stale inputs."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from test_optimizer_ev_cooptimization import optimizer_module  # noqa: F401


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
