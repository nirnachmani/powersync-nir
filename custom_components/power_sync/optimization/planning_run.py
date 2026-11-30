"""Run-local allowance for optional Cost Neutral preferences."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import time


FREE_PREFERENCE_DEADLINE: ContextVar[float | None] = ContextVar(
    "power_sync_free_preference_deadline", default=None,
)
COST_NEUTRAL_FREE_PREFERENCE_ATTEMPT_SECONDS = 3.0
COST_NEUTRAL_FREE_PREFERENCE_BUDGET_SECONDS = 12.0


@dataclass
class OptimizationRun:
    """Share an optional solve budget across one coordinator cycle."""

    preference_elapsed_s: float = 0.0
    preference_attempts: int = 0
    preference_skips: int = 0

    def solve(self, optimize, *args, **kwargs):
        token = OPTIMIZATION_RUN.set(self)
        try:
            return optimize(*args, **kwargs)
        finally:
            OPTIMIZATION_RUN.reset(token)

    @contextmanager
    def free_preference(self, pass_remaining_s):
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
