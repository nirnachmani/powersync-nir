"""Scope Auto-Apply export reserve easing to a verifiable grid refill."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
import math


@dataclass(frozen=True)
class RefillWindow:
    start: int
    end: int
    eased_slots: tuple[int, ...]


@dataclass(frozen=True)
class PreRefillFloorPlan:
    floors: list[float]
    windows: list[RefillWindow]
    target: float

    def used_slots(self, actions: Sequence, normal_floors: Sequence[float]) -> set[int]:
        """Return the slots that actually use the lower reserve to discharge."""
        return {
            i for window in self.windows for i in window.eased_slots
            if i < len(actions) and actions[i].action in ("export", "discharge")
            and actions[i].soc is not None and actions[i].soc < normal_floors[i] - 0.0001
        }

    def refills(self, actions: Sequence, used: set[int]) -> bool:
        """Check the final projected SoC for every refill the plan relies on."""
        return bool(used) and all(
            window.end <= len(actions)
            and actions[window.end - 1].soc is not None
            and actions[window.end - 1].soc >= self.target - 0.02
            for window in self.windows if used.intersection(window.eased_slots)
        )


def build_pre_refill_floor_plan(
    actions: Sequence,
    prices: Sequence[float],
    chargeable: Sequence[bool],
    floors: Sequence[float],
    *,
    minimum: float,
    target: float,
    capacity_kwh: float,
    charge_kw: float,
    import_limit_kw: float | None,
    interval_hours: float,
    efficiency: float,
    solar_kw: Sequence[float],
    load_kw: Sequence[float],
    local_day: Callable[[datetime], date],
) -> PreRefillFloorPlan | None:
    """Find same-day windows that could replace energy sold before them."""
    n = len(actions)
    if (not n or min(len(prices), len(chargeable), len(floors), len(solar_kw), len(load_kw)) < n
            or min(capacity_kwh, charge_kw, interval_hours, efficiency) <= 0):
        return None
    days = [local_day(action.timestamp) for action in actions]
    eligible = [chargeable[i] and math.isfinite(prices[i]) for i in range(n)]
    intervals: list[tuple[int, int]] = []
    for i, action in enumerate(actions):
        if not eligible[i] or (prices[i] > 0.001 and not (
            action.action == "charge" and action.battery_charge_w > 100
        )):
            continue
        ceiling = max(prices[i], 0.001) + 0.005
        start, end = i, i + 1
        while start and eligible[start - 1] and days[start - 1] == days[i] and prices[start - 1] <= ceiling:
            start -= 1
        while end < n and eligible[end] and days[end] == days[i] and prices[end] <= ceiling:
            end += 1
        intervals.append((start, end))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] and days[start] == days[merged[-1][0]]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    windows: list[RefillWindow] = []
    lower = list(floors)
    previous_end = 0
    for start, end in merged:
        refill_kwh = sum(
            min(charge_kw, max(0.0, import_limit_kw - load_kw[i]))
            if import_limit_kw is not None else charge_kw
            for i in range(start, end)
        ) * interval_hours * efficiency
        refill_floor = max(minimum, target - refill_kwh / capacity_kwh + 0.05)
        eased = []
        load_to_refill = 0.0
        for i in range(start - 1, previous_end - 1, -1):
            if days[i] != days[start] or getattr(actions[i], "control_action", None):
                break
            floor = refill_floor + load_to_refill / (capacity_kwh * efficiency)
            if floor < floors[i] - 0.0001:
                lower[i] = floor
                eased.append(i)
            load_to_refill += max(0.0, load_kw[i] - solar_kw[i]) * interval_hours
        previous_end = end
        if eased:
            windows.append(RefillWindow(start, end, tuple(reversed(eased))))
    return PreRefillFloorPlan(lower, windows, target) if windows else None
