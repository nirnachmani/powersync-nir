"""Run-local allowance for optional Cost Neutral preferences."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from inspect import signature
import logging
import os
from threading import Event
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)


FREE_PREFERENCE_DEADLINE: ContextVar[float | None] = ContextVar(
    "power_sync_free_preference_deadline", default=None,
)
COST_NEUTRAL_FREE_PREFERENCE_ATTEMPT_SECONDS = 3.0
COST_NEUTRAL_FREE_PREFERENCE_BUDGET_SECONDS = 12.0


class OptimizerPlanSuperseded(Exception):
    """A different economic mode now owns the next plan."""


class HeldSolveRequiresIsolation(OptimizerPlanSuperseded):
    """The speculative held attempt must be discarded and rerun serially."""


def _required_held_limit(solves):
    return next((s for s in solves
                 if s.get("role") != "ev_solar_economic_tiebreak"
                 and s.get("message") in ("Time limit reached", "Iteration limit reached")), None)


class OptimizerDispatchSuperseded(asyncio.CancelledError):
    """An obsolete action reached a write boundary without dispatching."""


_CURRENT_DISPATCH: ContextVar[tuple[object, int] | None] = ContextVar(
    "power_sync_current_dispatch", default=None,
)


@contextmanager
def optimizer_dispatch_scope(owner):
    revision = getattr(owner, "_economic_mode_revision", 0)
    token = _CURRENT_DISPATCH.set((owner, revision))
    try:
        yield
    finally:
        _CURRENT_DISPATCH.reset(token)


def require_current_dispatch(owner):
    if not optimizer_dispatch_is_current(owner):
        raise OptimizerDispatchSuperseded


def optimizer_dispatch_is_current(owner):
    current = _CURRENT_DISPATCH.get()
    return (current is None or current[0] is not owner
            or current[1] == getattr(current[0], "_economic_mode_revision", 0))


@dataclass
class OptimizationRun:
    """Share an optional solve budget across one coordinator cycle."""

    preference_elapsed_s: float = 0.0
    preference_attempts: int = 0
    preference_skips: int = 0
    superseded: Event = field(default_factory=Event)
    committed: bool = False
    parent: OptimizationRun | None = field(default=None, repr=False)
    # The owning worker's completed, optimal native results. The speculative
    # worker owns a separate OptimizationRun; no solver result crosses runs.
    native_proofs: dict[bytes, Any] = field(default_factory=dict, repr=False)
    overlap_ev_checks: bool = True
    ev_timing: dict[str, int | str] = field(default_factory=dict, repr=False)
    abort_limited_held_pass: bool = False
    interrupt_native_on_supersede: bool = False
    tracking_ev_inputs: bool = False
    ev_discard_reason: str | None = None

    def check_held_pass(self, solves, first_solve):
        if self.abort_limited_held_pass:
            limit = _required_held_limit(solves[first_solve:])
            if limit is not None:
                raise HeldSolveRequiresIsolation(limit.get("role"))

    def check_current(self):
        if self.superseded.is_set():
            raise OptimizerPlanSuperseded
        if self.parent is not None:
            self.parent.check_current()

    def solve(self, optimize, *args, **kwargs):
        token = OPTIMIZATION_RUN.set(self)
        try:
            self.check_current()
            result = optimize(*args, **kwargs)
            self.check_current()
            return result
        finally:
            OPTIMIZATION_RUN.reset(token)

    async def await_worker(self, job):
        """Keep the owning solve lock until the executor stops touching the optimizer."""
        worker = asyncio.ensure_future(job)
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            self.superseded.set()
            # A second cancellation must not release the shared optimizer early.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
            raise
        self.check_current()
        return result

    @contextmanager
    def free_preference(self, pass_remaining_s):
        self.check_current()
        limit = min(
            COST_NEUTRAL_FREE_PREFERENCE_ATTEMPT_SECONDS,
            COST_NEUTRAL_FREE_PREFERENCE_BUDGET_SECONDS - self.preference_elapsed_s,
            pass_remaining_s,
        )
        if limit <= 0:
            self.preference_skips += 1
            yield 0.0
            return
        started = time.monotonic()
        self.preference_attempts += 1
        token = FREE_PREFERENCE_DEADLINE.set(started + limit)
        try:
            yield limit
        finally:
            self.preference_elapsed_s += time.monotonic() - started
            FREE_PREFERENCE_DEADLINE.reset(token)

    def preference_stats(self):
        return {
            "attempts": self.preference_attempts,
            "skips": self.preference_skips,
            "elapsed_s": round(self.preference_elapsed_s, 4),
            "budget_s": COST_NEUTRAL_FREE_PREFERENCE_BUDGET_SECONDS,
        }


OPTIMIZATION_RUN: ContextVar[OptimizationRun | None] = ContextVar(
    "power_sync_optimization_run", default=None,
)


# optimize() overwrites these from explicit input before reading them.
_SOLVE_INPUT_DERIVED = frozenset({"_acquisition_cost_known_zero", "_initial_solar_energy_kwh"})
_SOLVE_OUTPUT_STATE = _SOLVE_INPUT_DERIVED | {
    "_last_grid_export_limits_w", "_below_reserve_recovery_target",
}


def _optimizer_state(optimizer):
    return {k: v for k, v in vars(optimizer).items() if k != "_regression_recorder"}


@dataclass
class SolarComparison:
    """One isolated, optional no-hold calculation owned by the current run."""

    run: OptimizationRun
    worker_run: OptimizationRun
    worker: asyncio.Future
    before: Any
    after: Any
    arguments: tuple
    decision_time: datetime | None

    interrupt_worker = False

    @staticmethod
    def worth_precomputing(plans, prior_inventory, current_inventory, previous_result=None) -> bool:
        """Prefer the normal serial comparison on a moving opportunity-only input.

        The unheld worker requires exact inputs at consumption. When inventory
        is moving, a full speculative EV search often buys no usable proof and
        a contended held timeout forces an additional serial held solve. This
        is admission only: it never skips the ordinary unheld or reserve solve.
        """
        if not plans or prior_inventory is None or current_inventory is None:
            return True
        # Drift alone can precede a stationary interval with a reusable worker.
        # Only change scheduling after a published, feasible native primary hit
        # its limit. Never use the previous plan to authorize or seed this one.
        if (previous_result is None or not previous_result.feasible
                or previous_result.degraded or previous_result.solver_used != "highs"):
            return True
        solves = previous_result.lp_stats.get("cycle", {}).get("solves", ())
        if not any(s.get("role") == "primary" and s.get("message") == "Time limit reached" for s in solves):
            return True
        return not (prior_inventory != current_inventory
                    and all(plan.optional_only for plan in plans)
                    and any(any(p > 0 for p in plan.max_power_kw[1:]) for plan in plans))

    @staticmethod
    def cpu_available() -> bool:
        return (getattr(os, "process_cpu_count", os.cpu_count)() or 1) > 1

    @classmethod
    def start(cls, run, optimizer, arguments, reserve, submit, *, decision_time=None):
        run.check_current()
        before = copy(optimizer)
        before.__dict__ = deepcopy(_optimizer_state(optimizer))
        if reserve is not None:
            before.update_config(backup_reserve=reserve)
        after = copy(before)
        after.__dict__ = deepcopy(vars(before))
        arguments = deepcopy(arguments)
        # The coordinator excludes Cost Neutral: its budget must not be raced.
        worker_run = OptimizationRun(parent=run, interrupt_native_on_supersede=cls.interrupt_worker)
        worker = asyncio.ensure_future(submit(worker_run.solve, after.optimize, *deepcopy(arguments)))
        return cls(run, worker_run, worker, before, after, arguments, decision_time)

    def matches(self, optimizer, arguments):
        return arguments == self.arguments and {
            k: v for k, v in _optimizer_state(optimizer).items() if k not in _SOLVE_INPUT_DERIVED
        } == {k: v for k, v in vars(self.before).items() if k not in _SOLVE_INPUT_DERIVED}

    async def retry_held_if_limited(self, result, retry):
        """Don't let contention turn a serial proof into a timed incumbent."""
        solves = result.lp_stats.get("cycle", {}).get("solves", ())
        # This optional preference returns the already optimal economic point
        # when it cannot prove a better solar tie. It isn't authority for EV
        # dispatch or a required part of the held plan's economic proof.
        # Keep the stricter speculative adoption policy in consume().
        limit = _required_held_limit(solves)
        if limit is not None:
            return await self._retry_held(retry, limit.get("role"), early=False)
        return result

    async def solve_held(self, solve):
        """End an already doomed held attempt before its remaining passes."""
        # Recovery state can be cleared by a completed trajectory. Keep the
        # existing finish-then-retry behavior while that state is active.
        self.run.abort_limited_held_pass = getattr(self.before, "_below_reserve_recovery_target", None) is None
        try:
            try:
                result = await solve()
            finally:
                self.run.abort_limited_held_pass = False
        except HeldSolveRequiresIsolation as error:
            return await self._retry_held(solve, error.args[0], early=True)
        return await self.retry_held_if_limited(result, solve)

    async def _retry_held(self, retry, role, *, early):
        _LOGGER.debug("Retrying held solar plan serially after a required solver limit (role=%s early=%s)",
                      role, early)
        if early and role == "ev_independent_opportunity":
            self.run.ev_timing["early_ev_retry"] = 1
        await self.drain(discard=True)
        self.run.check_current()
        return await retry()

    async def consume(self, optimizer, arguments, submit):
        if not self.matches(optimizer, arguments):
            return None
        try:
            result = await self.run.await_worker(self.worker)
        except OptimizerPlanSuperseded:
            raise
        except Exception:
            _LOGGER.debug("Speculative solar solve failed; using serial comparison", exc_info=True)
            return None
        if not self.matches(optimizer, arguments):
            return None
        solves = result.lp_stats.get("cycle", {}).get("solves", ())
        if (not result.feasible or result.degraded or result.solver_used != "highs"
                or not solves or any(s.get("message") != "Optimal" for s in solves)):
            return None
        self.run.check_current()
        recorder = getattr(optimizer, "_regression_recorder", None)
        if recorder is not None and self.decision_time is not None:
            await self.run.await_worker(submit(self._record, recorder, result))
        self.run.check_current()
        if not self.matches(optimizer, arguments):
            return None
        # Transfer only solve outputs, never a snapshot of live configuration.
        for field in _SOLVE_OUTPUT_STATE:
            if field in vars(self.after):
                vars(optimizer)[field] = vars(self.after)[field]
        return result

    def _record(self, recorder, result):
        # Serialize after the held worker finishes, so capture aliases and
        # byte accounting never race. Keep the original snapshot and time.
        from ..regression.capture import _safe_error_reason

        try:
            bound = signature(self.before.optimize).bind(*self.arguments)
            provided = list(bound.arguments)
            bound.apply_defaults()
            ticket = recorder.begin(self.before, bound.arguments, provided_inputs=provided,
                                    decision_time=self.decision_time)
            recorder.finish(ticket, self.after, result=result)
        except Exception as error:
            recorder._note_error(_safe_error_reason(error))
            recorder._drop()

    async def drain(self, *, discard=False):
        """Join even unused work before the coordinator releases its lock."""
        if discard:
            self.worker_run.superseded.set()
        try:
            await self.run.await_worker(self.worker)
        except OptimizerPlanSuperseded:
            pass
        except Exception:
            _LOGGER.debug("Discarded speculative solar solve failed", exc_info=True)



class ReserveComparison(SolarComparison):
    """One optional second pass. Only the ordinary reference sets the floor."""

    interrupt_worker = True

    @staticmethod
    def cpu_available():
        return (getattr(os, 'process_cpu_count', os.cpu_count)() or 1) >= 4

    @classmethod
    def eligible(cls, optimizer, plans, request, previous, reference_floor, hold):
        # Restrict to the measured standalone Solar Priority shape. No
        # deadline, post-departure Recovery, paired pricing or hold branches.
        if (not cls.cpu_available() or reference_floor is None or any(hold or ())
                or not isinstance(request, dict) or request.get('mode') != 'solar_surplus'
                or not plans or len(plans) != 1 or not previous or not previous.feasible
                or previous.degraded or getattr(optimizer, '_below_reserve_recovery_target', None) is not None):
            return False
        plan = plans[0]
        return (plan.optional_only and plan.opportunity_power_kw > 0 and plan.solar_priority_now
                and not plan.smart_overlap and not plan.deadline_requirements
                and not plan.recovery_threshold_kwh
                and 0 <= reference_floor < optimizer.backup_reserve <= 1
                and getattr(previous, 'modeled_backup_reserve', None) == optimizer.backup_reserve)

    @classmethod
    def start(cls, run, optimizer, arguments, reserve, submit, *, decision_time=None):
        started = time.monotonic()
        worker = super().start(run, optimizer, arguments, reserve, submit, decision_time=decision_time)
        run.ev_timing.update(reserve_prediction_pct=round(100 * reserve), reserve_outcome='unused')

        def finished(_):
            run.ev_timing['reserve_worker_ms'] = round((time.monotonic() - started) * 1000)

        worker.worker.add_done_callback(finished)
        return worker

    def _compatible_arguments(self, optimizer, arguments):
        if self.matches(optimizer, arguments):
            return True
        # Both LP and projection call _initial_solar_export_budget, which
        # ignores opening solar when grid charging is permitted or EVs are
        # modeled. Require both; never generalize to a battery-only solve.
        bind = signature(optimizer.optimize).bind
        original, current = bind(*self.arguments), bind(*arguments)
        values = current.arguments
        if values.get('allow_grid_charge') is not True or not values.get('ev_plan'):
            return False
        inventory = values.get('initial_solar_energy_kwh')
        if type(inventory) not in (int, float) or not 0 <= inventory <= values['current_soc'] * optimizer.capacity_kwh:
            return False
        original.arguments['initial_solar_energy_kwh'] = inventory
        if original.args != arguments:
            return False
        return self.matches(optimizer, self.arguments)

    async def consume(self, optimizer, arguments, submit):
        timing = self.run.ev_timing
        timing['reserve_actual_pct'] = round(optimizer.backup_reserve * 100)
        if self.before.backup_reserve != optimizer.backup_reserve:
            timing['reserve_outcome'] = 'wrong_floor'
            return None
        timing['reserve_outcome'] = 'inputs_changed'
        try:
            if not self._compatible_arguments(optimizer, arguments):
                return None
            result = await self.run.await_worker(self.worker)
            if not self._compatible_arguments(optimizer, arguments):
                return None
            stats = result.lp_stats
            timing['reserve_outcome'] = 'unproven'
            if (not stats.get('mode_converged') or not (stats.get('ev_charge_now_joint') or {}).get('adoptable')
                    or stats.get('ev_independent_opportunity') not in (None, 'verified')
                    or result.modeled_backup_reserve != optimizer.backup_reserve):
                return None
            if self.arguments != arguments:
                # Preserve the effective serial input in the diagnostic capture
                # and the live optimizer, never copy the worker's old ledger.
                self.arguments = deepcopy(arguments)
                self.after._initial_solar_energy_kwh = signature(optimizer.optimize).bind(
                    *arguments).arguments['initial_solar_energy_kwh']
            accepted = await super().consume(optimizer, arguments, submit)
            if accepted is not None:
                timing['reserve_outcome'] = 'accepted'
            return accepted
        except OptimizerPlanSuperseded:
            self.run.check_current()
            timing['reserve_outcome'] = 'interrupted'
        except Exception:
            timing['reserve_outcome'] = 'worker_error'
            _LOGGER.debug('Reserve worker unavailable; falling back to serial', exc_info=True)
        return None
