"""Run-local allowance for optional Cost Neutral preferences."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event
import time


FREE_PREFERENCE_DEADLINE: ContextVar[float | None] = ContextVar(
    "power_sync_free_preference_deadline", default=None,
)
COST_NEUTRAL_FREE_PREFERENCE_ATTEMPT_SECONDS = 3.0
COST_NEUTRAL_FREE_PREFERENCE_BUDGET_SECONDS = 12.0


class OptimizerPlanSuperseded(Exception):
    """A different economic mode now owns the next plan."""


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

    def check_current(self):
        if self.superseded.is_set():
            raise OptimizerPlanSuperseded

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
