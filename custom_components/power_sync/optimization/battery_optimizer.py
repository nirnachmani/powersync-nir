"""
Built-in LP Battery Optimizer for PowerSync.

Uses the HiGHS Linear Programming solver directly (via highspy). Falls back to a
greedy heuristic if highspy is unavailable.

Action model:
- CHARGE: Force grid → battery (LP detects grid_import > load)
- EXPORT: Force battery → grid for profit (LP detects grid_export > 0 AND battery_discharge > 0)
- IDLE: Hold battery at current SOC (set backup reserve = current SOC to prevent discharge)
- SELF_CONSUMPTION: Everything else — battery operates naturally (solar charging, home loads)

We only FORCE the battery when it needs to do something it wouldn't do naturally.
Grid charging and grid exporting require force commands. Everything else is natural
self-consumption behavior.
"""
from __future__ import annotations

import heapq
import json
import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import time
from array import array
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial, wraps
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal

from homeassistant.util import dt as dt_util

from ..regression.capture import capture_attempt
from .battery_efficiency import (
    DEFAULT_ONE_WAY_EFFICIENCY,
    ResolvedOptimizerParameters,
)
from .cost_neutral import CostNeutralPlan
from .ev_load_plan import (
    EV_SHORTFALL_PENALTY_PER_KWH,
    EVChargePlan,
    ev_charge_bounds_kw,
    ev_slot_usable_hours,
    expected_ev_load_kw,
    expected_ev_policy_profile,
    normalize_ev_charge_plan,
)
from .planning_run import (
    FREE_PREFERENCE_DEADLINE, OPTIMIZATION_RUN, OptimizationRun, OptimizerPlanSuperseded,
)
from .schedule_reader import ScheduleAction, OptimizationSchedule

_LOGGER = logging.getLogger(__name__)

BELOW_RESERVE_RECOVERY_HOLD_MARGIN_SOC = 0.02

# Marks an IDLE slot the optimizer chose because discharging now and buying the
# same energy back later fails its own round-trip test. Execution must not
# remap these holds to self-consumption; doing so reinstates the exact cycle
# the hold was emitted to avoid.
RTE_ECONOMIC_HOLD_REASON = "rte_economic_hold"
# Preserve usable energy for a later, higher-priced household import slot.
# This hold also remains valuable within five SOC points of the reserve.
FUTURE_HOME_USE_HOLD_REASON = "future_home_use_hold"
EV_GRID_BATTERY_HOLD_REASON = "ev_grid_battery_hold"
PRE_WINDOW_REACHABLE_TARGET_MARGIN_SOC = 0.005
PRE_WINDOW_REACHABILITY_MARGIN_SOC = 1e-6
# Most horizons stabilize in two passes. A realistic two-day provider window
# can need six as the natural self-use boundary advances across adjacent base
# slots, so keep a small bounded allowance before using the projected plan.
MODE_PROJECTION_MAX_ITERATIONS = 8
NO_IDLE_CHARGE_EXPANSION_PASSES = 3
NO_IDLE_EV_CHARGE_PREFERENCE_PER_KWH = 1e-3
MODE_PROJECTION_DEADLINE_TOLERANCE_SOC = 0.0001
MODE_PROJECTION_SELF_USE_REL_TOL = 1e-4
# Coarse-period floor projection can move less than 20 Wh per contiguous
# self-use run between otherwise identical command-mode passes. Keep the bound
# fixed rather than allowing it to grow with battery capacity or run length.
MODE_PROJECTION_SELF_USE_ABS_TOL_KWH = 0.02

# Within an executable free-import EV window, prefer the earlier slot so the LP
# schedule matches Smart Schedule's start-of-window behavior. This is
# deliberately tiny and is not applied to paid or non-grid source decisions.
EV_EARLY_CHARGE_TIE_BREAK_PER_KWH_HOUR = 1e-6
# Bound the total unattributed power per slot to 0.1 W after settlement.
EV_SOURCE_ROUNDING_TOLERANCE_KW = 1e-4


def _fallback_ev_slot_policy(
    vehicles: list[dict],
    running: list[bool],
    slot: int,
    *,
    soc: float,
    solar_kw: float,
    house_load_kw: float,
    capacity_kwh: float,
    efficiency: float,
    dt_hours: float,
    max_discharge_kw: float,
    natural_floor_soc: float = 0.0,
    paid_import: bool = False,
) -> dict[str, Any]:
    """Apply per-vehicle EV policy to one non-LP fallback slot.

    The fallback cannot move demand optimally, but it must preserve the same
    start, source and floor safety rules as the MILP. Solar is allocated first,
    then permitted battery energy, then grid. ``limit_grid_import`` blocks the
    last source only while usable battery energy remains; at the floor it
    deliberately matches the executor's grid-fallback behaviour.
    """
    solar_left = max(0.0, solar_kw - house_load_kw)
    house_deficit_kw = max(0.0, house_load_kw - solar_kw)
    house_battery_kw = min(
        max_discharge_kw,
        house_deficit_kw,
        max(0.0, soc) * capacity_kwh * efficiency / max(dt_hours, 1e-9),
    )
    battery_left = max(0.0, max_discharge_kw - house_battery_kw)
    total = 0.0
    battery_allowed = 0.0
    active_floor = 0.0
    preserve = False
    allocations: dict[str, dict[str, float]] = {}

    for index, vehicle in enumerate(vehicles):
        requested = max(0.0, float(vehicle["load_kw"][slot] or 0.0))
        if requested <= 1e-9:
            running[index] = False
            continue

        floor = max(0.0, float(vehicle["battery_floor_soc"][slot] or 0.0))
        source_floor = max(floor, natural_floor_soc)
        stop = bool(vehicle["stop_at_battery_floor"][slot])
        if stop and floor > 0.0 and soc <= floor + 0.001:
            running[index] = False
            continue

        strict_solar_exception = bool(
            vehicle["allow_min_start_solar_exception"][slot]
        ) and solar_left + 1e-9 >= requested + max(
            0.0, float(vehicle["solar_battery_reserve_kw"][slot] or 0.0)
        )
        min_start = max(0.0, float(vehicle["min_start_soc"][slot] or 0.0))
        if (
            not running[index]
            and soc + 1e-9 < min_start
            and not strict_solar_exception
        ):
            continue

        allow_solar = bool(vehicle["allow_solar"][slot])
        allow_battery = bool(vehicle["allow_battery"][slot]) and not bool(
            vehicle["preserve_home_battery"][slot]
        )
        allow_grid = bool(vehicle["allow_grid"][slot])
        limit_grid = bool(vehicle["limit_grid_import"][slot]) and allow_battery
        # The fallback cannot certify the joint dispatch behind a paid
        # Battery Boost pilot. Keep the ordinary solar/grid route open.
        if (paid_import and not running[index] and not limit_grid
                and vehicle.get("smart_boost_cutoff_soc") is not None):
            allow_battery = False

        solar_part = min(requested, solar_left) if allow_solar else 0.0
        remaining = requested - solar_part
        battery_room = min(
            battery_left,
            max(0.0, soc - source_floor)
            * capacity_kwh
            * efficiency
            / max(dt_hours, 1e-9)
            - house_battery_kw,
        )
        battery_part = min(remaining, battery_room) if allow_battery else 0.0
        remaining -= battery_part
        # The executor re-enables grid once the home battery can no longer
        # discharge. Above the configured floor, limit-grid sessions therefore
        # consume their permitted battery budget before using grid.
        battery_depleted = soc <= source_floor + 0.001
        grid_part = (
            remaining
            if allow_grid and (not limit_grid or battery_depleted)
            else 0.0
        )
        supplied = solar_part + battery_part + grid_part
        if supplied <= 1e-9 or supplied + 1e-9 < vehicle["min_power_kw"]:
            running[index] = False
            continue

        running[index] = True
        solar_left -= solar_part
        battery_left -= battery_part
        total += supplied
        battery_allowed += battery_part
        active_floor = max(active_floor, floor)
        preserve = preserve or bool(vehicle["preserve_home_battery"][slot])
        vehicle_id = str(vehicle["vehicle_id"])
        allocation = allocations.setdefault(
            vehicle_id,
            {"load": 0.0, "grid": 0.0, "solar": 0.0, "battery": 0.0},
        )
        allocation["load"] += supplied
        allocation["grid"] += grid_part
        allocation["solar"] += solar_part
        allocation["battery"] += battery_part

    return {
        "load_kw": total,
        "battery_allowed_kw": battery_allowed,
        "battery_floor_soc": active_floor,
        "preserve_home_battery": preserve,
        "vehicles": allocations,
    }


def _fallback_ev_source_series(
    ev_charge_by_vehicle_kw: dict[str, list[float]],
    solar_kw: list[float],
    house_load_kw: list[float],
    battery_charge_kw: list[float],
    battery_discharge_kw: list[float],
) -> dict[str, dict[str, list[float]]]:
    """Attribute final fallback EV load from the final physical dispatch."""
    n = max(
        (len(series) for series in ev_charge_by_vehicle_kw.values()),
        default=len(solar_kw),
    )
    sources = {
        vehicle_id: {
            source: [0.0] * n for source in ("grid", "solar", "battery")
        }
        for vehicle_id in ev_charge_by_vehicle_kw
    }
    for slot in range(n):
        slot_solar = solar_kw[slot] if slot < len(solar_kw) else 0.0
        slot_house = house_load_kw[slot] if slot < len(house_load_kw) else 0.0
        slot_charge = (
            battery_charge_kw[slot] if slot < len(battery_charge_kw) else 0.0
        )
        slot_discharge = (
            battery_discharge_kw[slot]
            if slot < len(battery_discharge_kw)
            else 0.0
        )
        solar_after_house = max(0.0, slot_solar - slot_house)
        solar_left = max(
            0.0,
            solar_after_house
            - min(solar_after_house, slot_charge),
        )
        house_deficit = max(0.0, slot_house - slot_solar)
        battery_left = max(
            0.0,
            slot_discharge - min(slot_discharge, house_deficit),
        )
        for vehicle_id, series in ev_charge_by_vehicle_kw.items():
            remaining = max(0.0, series[slot])
            solar_part = min(remaining, solar_left)
            solar_left -= solar_part
            remaining -= solar_part
            battery_part = min(remaining, battery_left)
            battery_left -= battery_part
            remaining -= battery_part
            sources[vehicle_id]["solar"][slot] = solar_part
            sources[vehicle_id]["battery"][slot] = battery_part
            sources[vehicle_id]["grid"][slot] = remaining
    return sources


def _allocate_ev_sources_for_slot(
    targets: dict[str, float],
    prior: dict[str, dict[str, float]],
    limits: dict[str, dict[str, float]],
    budgets: dict[str, float],
) -> dict[str, dict[str, float]] | None:
    """Keep incumbent allocations where possible, sharing only permitted power."""
    vehicles = sorted(targets)
    source_order = {
        car: sorted(("solar", "battery", "grid"), key=prior[car].__getitem__, reverse=True)
        for car in vehicles
    }
    assigned = {car: dict.fromkeys(budgets, 0.0) for car in vehicles}
    remaining = dict(targets)
    available = dict(budgets)
    for car in vehicles:
        for source in source_order[car]:
            amount = min(remaining[car], available[source], prior[car][source], limits[car][source])
            assigned[car][source] = amount
            remaining[car] -= amount
            available[source] -= amount

    for car in vehicles:
        while remaining[car] > 1e-9:
            # Find spare capacity through the shortest residual path. A car
            # can move off a scarce source only if another lane fits it.
            search = deque([car])
            previous_source: dict[str, str] = {}
            previous_car: dict[str, str] = {}
            free_source = None
            while search and free_source is None:
                current = search.popleft()
                for source in source_order[current]:
                    if source in previous_car or limits[current][source] - assigned[current][source] <= 1e-9:
                        continue
                    previous_car[source] = current
                    if available[source] > 1e-9:
                        free_source = source
                        break
                    for other in vehicles:
                        if other != car and other not in previous_source and assigned[other][source] > 1e-9:
                            previous_source[other] = source
                            search.append(other)

            if free_source is None:
                break
            path = []
            amount = min(remaining[car], available[free_source])
            source = free_source
            while True:
                current = previous_car[source]
                amount = min(amount, limits[current][source] - assigned[current][source])
                path.append((current, source))
                if current == car:
                    break
                source = previous_source[current]
                amount = min(amount, assigned[current][source])
            for current, source in path:
                assigned[current][source] += amount
                if current != car:
                    assigned[current][previous_source[current]] -= amount
            available[free_source] -= amount
            remaining[car] -= amount

    if math.fsum(remaining.values()) > EV_SOURCE_ROUNDING_TOLERANCE_KW:
        return None
    return assigned


def _reconcile_ev_sources_to_schedule(
    ev_charge_by_vehicle_kw: dict[str, list[float]],
    prior_sources_by_vehicle_kw: dict[str, dict[str, list[float]]],
    schedule: OptimizationSchedule,
    solar_kw: list[float],
    house_load_kw: list[float],
    grid_import_kw: list[float],
    *,
    grid_reallocation_allowed: dict[str, list[bool]] | None = None,
    solar_reallocation_allowed: dict[str, list[bool]] | None = None,
    max_grid_import_kw: float | None = None,
    battery_grid_charge_allowed: list[bool] | None = None,
    ev_battery_reallocation_floor: dict[str, list[float | None]] | None = None,
    guarded_battery_slots: dict[str, dict[int, tuple[float, float, float]]] | None = None,
) -> dict[str, dict[str, list[float]]] | None:
    """Reattribute EV draw to sources available in the emitted schedule.

    The LP source columns describe its incumbent before command projection and
    Cost Neutral settlement can clip battery discharge.  They are therefore not
    allowed to survive as a source ledger when the emitted action no longer
    has that physical battery output.  Keep each vehicle's planned draw and
    prefer the sources the LP selected, but cap every source by the final
    schedule's house/solar/battery/grid balance.  Battery export is deliberately
    removed before battery-to-EV capacity is computed.

    An eligible window can also use spare solar or import already in the schedule,
    or available self-consumption discharge above its battery floor.
    Leave sub-watt settlement rounding unattributed. Return ``None`` when
    the remaining deficit exceeds that tolerance.
    """
    vehicle_ids = list(ev_charge_by_vehicle_kw)
    n = max(
        len(schedule.actions or []),
        len(solar_kw),
        len(house_load_kw),
        len(grid_import_kw),
        *(
            len(series)
            for series in ev_charge_by_vehicle_kw.values()
        ),
        0,
    )
    sources = {
        vehicle_id: {
            source: [0.0] * n for source in ("grid", "solar", "battery")
        }
        for vehicle_id in vehicle_ids
    }
    actions = schedule.actions or []

    for slot in range(n):
        target_by_vehicle = {
            vehicle_id: max(
                0.0,
                float(
                    (ev_charge_by_vehicle_kw.get(vehicle_id) or [0.0] * n)[slot]
                    if slot < len(ev_charge_by_vehicle_kw.get(vehicle_id) or [])
                    else 0.0
                ),
            )
            for vehicle_id in vehicle_ids
        }
        total_ev_kw = sum(target_by_vehicle.values())
        if total_ev_kw <= 1e-9:
            continue

        action = actions[slot] if slot < len(actions) else None
        if action is None:
            return None
        solar = max(0.0, float(solar_kw[slot] if slot < len(solar_kw) else 0.0))
        house = max(
            0.0,
            float(house_load_kw[slot] if slot < len(house_load_kw) else 0.0),
        )
        charge = max(0.0, float(action.battery_charge_w or 0.0)) / 1000.0
        discharge = max(0.0, float(action.battery_discharge_w or 0.0)) / 1000.0
        grid_import = max(
            0.0,
            float(grid_import_kw[slot] if slot < len(grid_import_kw) else 0.0),
        )

        solar_after_house = max(0.0, solar - house)
        solar_to_battery = min(solar_after_house, charge)
        solar_for_ev = max(0.0, solar_after_house - solar_to_battery)
        house_deficit = max(0.0, house - solar)
        battery_to_house = min(discharge, house_deficit)
        # The final battery discharge can serve the EV or export.  Do not
        # count the settled export tail as EV source capacity.
        battery_export = max(
            0.0,
            discharge - max(0.0, house + total_ev_kw - solar),
        )
        battery_for_ev = max(
            0.0,
            discharge - battery_to_house - battery_export,
        )
        grid_to_house = max(0.0, house - min(solar, house) - battery_to_house)
        grid_to_battery = max(0.0, charge - solar_to_battery)
        grid_for_ev = max(0.0, grid_import - grid_to_house - grid_to_battery)
        budgets = {
            "grid": grid_for_ev,
            "solar": solar_for_ev,
            "battery": battery_for_ev,
        }

        within_import_limit = (
            max_grid_import_kw is None
            or grid_import <= max_grid_import_kw + EV_SOURCE_ROUNDING_TOLERANCE_KW
        )
        if max_grid_import_kw is not None:
            budgets["grid"] = min(grid_for_ev, max(0.0, max_grid_import_kw - grid_to_house - grid_to_battery))

        prior = {}
        limits = {}
        for car, target in target_by_vehicle.items():
            incumbent = prior[car] = dict.fromkeys(budgets, 0.0)
            for source, series in (prior_sources_by_vehicle_kw.get(car) or {}).items():
                if source in budgets and series and slot < len(series):
                    incumbent[source] = max(0.0, float(series[slot]))
            grid_allowed = (grid_reallocation_allowed or {}).get(car, [])
            solar_allowed = (solar_reallocation_allowed or {}).get(car, [])
            can_add_grid = within_import_limit and slot < len(grid_allowed) and grid_allowed[slot]
            can_use_solar = incumbent["solar"] > 1e-9 or (slot < len(solar_allowed) and solar_allowed[slot])
            battery_floors = (ev_battery_reallocation_floor or {}).get(car, ())
            floor = battery_floors[slot] if slot < len(battery_floors) else None
            can_add_battery = (
                action.action == "self_consumption" and floor is not None
                and isinstance(action.soc, (int, float)) and math.isfinite(action.soc)
                and action.soc > floor + 1e-6
            )
            limits[car] = {
                "grid": target if can_add_grid else incumbent["grid"],
                "solar": target if can_use_solar else 0.0,
                "battery": target if can_add_battery or incumbent["battery"] > 1e-9 else 0.0,
            }
            if slot in (guarded_battery_slots or {}).get(car, {}):
                limits[car]["battery"] = min(target, incumbent["battery"])
        allocated = _allocate_ev_sources_for_slot(target_by_vehicle, prior, limits, budgets)
        if (
            allocated is None
            and action.action == "charge"
            and battery_grid_charge_allowed
            and slot < len(battery_grid_charge_allowed)
            and battery_grid_charge_allowed[slot]
            and within_import_limit
            and solar_to_battery > 0
            and budgets["grid"] > 0
            and discharge == 0
            and total_ev_kw <= solar_for_ev + budgets["grid"] + EV_SOURCE_ROUNDING_TOLERANCE_KW
        ):
            # Switch only the sources of unchanged draws. Each extra kW of
            # EV solar consumes a kW of import otherwise available to the EV.
            # The joint bound prevents assigning that same import twice.
            budgets["solar"] += min(solar_to_battery, budgets["grid"])
            allocated = _allocate_ev_sources_for_slot(target_by_vehicle, prior, limits, budgets)
        if allocated is None and discharge > 0 and grid_import > 0 and within_import_limit:
            # A different attribution of the same meter flows: existing grid
            # import can serve the house and free the same battery output for
            # the EV. Do not move battery-charge or settled export energy.
            house_grid_kw = min(house_deficit, max(0.0, grid_import - grid_to_battery))
            remaining_import_kw = max(0.0, grid_import - house_grid_kw - grid_to_battery)
            if max_grid_import_kw is not None:
                remaining_import_kw = min(
                    remaining_import_kw, max(0.0, max_grid_import_kw - house_grid_kw - grid_to_battery),
                )
            budgets = {
                "grid": remaining_import_kw,
                "solar": solar_for_ev,
                "battery": max(0.0, discharge - (house_deficit - house_grid_kw) - battery_export),
            }
            allocated = _allocate_ev_sources_for_slot(target_by_vehicle, prior, limits, budgets)
        if allocated is None:
            _LOGGER.debug(
                "EV source mismatch at slot %d (%s): %.3f kW required; "
                "grid %.3f, solar %.3f, battery %.3f kW available",
                slot, action.action, total_ev_kw,
                budgets["grid"], budgets["solar"], budgets["battery"],
            )
            return None
        for car, by_source in allocated.items():
            for source, amount in by_source.items():
                sources[car][source][slot] = amount

    return sources

# HiGHS is required for an executable economic plan in Home Assistant.
try:
    import highspy

    HIGHS_AVAILABLE = True
except ImportError:
    HIGHS_AVAILABLE = False
    highspy = None
    _LOGGER.warning(
        "highspy not available — LP-based scheduling is unavailable."
    )


class _LpMatrix:
    """Minimal row-oriented sparse matrix for building LP constraints.

    Implements just the subset of ``scipy.sparse.lil_matrix`` the optimizer
    relies on — ``shape``, ``m[i, j] = v`` assignment, ``m[i, j]`` lookup,
    ``.nnz``, ``.tocsr()`` (a no-op) and per-row iteration — so we can build the
    constraint matrices and feed HiGHS directly without depending on scipy.
    """

    __slots__ = ("shape", "_rows")

    def __init__(self, shape, dtype=float):
        rows, cols = int(shape[0]), int(shape[1])
        self.shape = (rows, cols)
        self._rows: list[dict[int, float]] = [dict() for _ in range(rows)]

    def __setitem__(self, key, value) -> None:
        i, j = key
        value = float(value)
        if value == 0.0:
            self._rows[i].pop(j, None)
        else:
            self._rows[i][j] = value

    def __getitem__(self, key) -> float:
        i, j = key
        return self._rows[i].get(j, 0.0)

    @property
    def nnz(self) -> int:
        return sum(len(r) for r in self._rows)

    def tocsr(self) -> "_LpMatrix":
        return self

    def with_row(self, coefficients):
        """Copy the sparse rows once and append an independent dense-vector row."""
        copied = _LpMatrix((self.shape[0] + 1, self.shape[1]))
        copied._rows = [row.copy() for row in self._rows]
        copied._rows.append({i: float(value) for i, value in enumerate(coefficients)
                             if value != 0.0})
        return copied

    def iter_rows(self):
        """Yield (row_index, [col indices], [values]) for non-trivial use."""
        for i, row in enumerate(self._rows):
            yield i, list(row.keys()), list(row.values())


# A cycle can run several reconciliation chains and projection passes. Keep
# diagnostic state local to the calling thread/context, never on the optimizer
# instance or in a previous result that a later pass may replace.
_SOLVER_CYCLE = ContextVar("power_sync_solver_cycle", default=None)
_SOLVER_BENCHMARK = ContextVar("power_sync_solver_benchmark", default=None)
# None: ordinary solve; empty: record the reference; otherwise: base-slot
# reference grid-to-battery kW. Never carry forecast credit to another run.
_SMART_SOLAR_GRID_REFERENCE: ContextVar[tuple[float, ...] | None] = ContextVar(
    "power_sync_smart_solar_grid_reference", default=None,
)
# None: no active reference; False: withhold guarded Smart battery supply;
# result: only admit it against a separately solved, no-Boost site plan.
_SMART_BOOST_REFERENCE: ContextVar[OptimizerResult | Literal[False] | None] = ContextVar(
    "power_sync_smart_boost_reference", default=None,
)
_PRICE_BATTERY_PV_FLOOR_KW: ContextVar[float | None] = ContextVar(
    "power_sync_price_battery_pv_floor", default=None,
)


def _smart_solar_start_floor(plan: EVChargePlan, slot: int) -> bool:
    """The Smart Solar start floor, not the EVAC boost or discharge floor."""
    return (
        not plan.optional_only and plan.max_power_kw[slot] > 1e-6
        and not (plan.opportunistic_slots and plan.opportunistic_slots[slot])
        and plan.window_source[slot] == "solar_surplus"
        and plan.min_start_soc[slot] > 0 and plan.allow_solar[slot]
        and not plan.allow_grid[slot] and not plan.allow_battery[slot]
        and not plan.allow_min_start_solar_exception[slot]
    )


def _without_floor_gated_smart_solar(plan: EVChargePlan) -> EVChargePlan:
    """Withhold that start route, not the EV's other deadline routes."""
    overlap = plan.smart_overlap
    return replace(
        plan,
        max_power_kw=tuple(
            # Slot zero starts from observed SoC, not a forecast top-up.
            0.0 if t > 0 and _smart_solar_start_floor(plan, t) else power
            for t, power in enumerate(plan.max_power_kw)
        ),
        smart_overlap=_without_floor_gated_smart_solar(overlap) if overlap else None,
    )


def _without_unproven_smart_boost(plans: EVChargePlan | list[EVChargePlan] | None) -> list[EVChargePlan] | None:
    """Legacy/fallback routes have no independently proven Boost allowance."""
    def strip(plan: EVChargePlan) -> EVChargePlan:
        overlap = strip(plan.smart_overlap) if plan.smart_overlap is not None else None
        if plan.smart_boost_cutoff_soc is None or plan.optional_only:
            return plan if overlap is plan.smart_overlap else replace(plan, smart_overlap=overlap)
        allow = tuple(
            allowed and bool(plan.opportunistic_slots and plan.opportunistic_slots[t])
            for t, allowed in enumerate(plan.allow_battery)
        )
        return replace(plan, allow_battery=allow, smart_overlap=overlap)

    return [strip(plan) for plan in (plans if isinstance(plans, list) else [plans])] if plans else None


def _finite_stat(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


@contextmanager
def solver_benchmark_diagnostics(*, seed=0, incumbents=False):
    """Opt-in observational diagnostics; production solver options stay intact."""
    token = _SOLVER_BENCHMARK.set({"seed": int(seed), "incumbents": incumbents})
    try:
        yield
    finally:
        _SOLVER_BENCHMARK.reset(token)


def _record_optimizer_cycle(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        trace = {"chains": [], "passes": [], "solves": []}
        token = _SOLVER_CYCLE.set(trace)
        work = OPTIMIZATION_RUN.get() or OptimizationRun()
        work_token = OPTIMIZATION_RUN.set(work)
        started = time.monotonic()
        try:
            work.check_current()
            result = method(self, *args, **kwargs)
            work.check_current()
            cycle = {key: trace[key] for key in ("chains", "passes", "solves")}
            cycle["stages"] = trace.get("stages", {})
            cycle.update({
                "total_time_s": time.monotonic() - started,
                "selected_pass": result.lp_stats.get("solve_attempt_id"),
                "chain_count": len(trace["chains"]),
                "pass_count": len(trace["passes"]),
                "subsolve_count": len(trace["solves"]),
                "formulation_time_s": sum(p.get("formulation_time_s", 0.0)
                                          for p in trace["passes"]),
                "packing_time_s": sum(s.get("packing_time_s", 0.0)
                                      for s in trace["solves"]),
                "load_time_s": sum(s.get("load_time_s", 0.0)
                                   for s in trace["solves"]),
                "native_time_s": sum(s.get("native_time_s", 0.0)
                                     for s in trace["solves"]),
                "selected_solver": result.solver_used,
                "fallback_reason": result.lp_stats.get("fallback_reason"),
                "cost_neutral_free_preference": work.preference_stats(),
            })
            result.lp_stats["cycle"] = cycle
            return result
        finally:
            OPTIMIZATION_RUN.reset(work_token)
            _SOLVER_CYCLE.reset(token)
    return run


def _ev_worker_limit():
    # A dual-core HA must not contend with a pool. Allow one site solver
    # alongside at most three independent checks on larger hosts.
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    return min(3, count - 1) if count >= 3 else 0


_EV_CHECKS: ContextVar[_EVChecks | None] = ContextVar("power_sync_ev_checks", default=None)


class _EVChecks:
    """Chain-local future opportunity checks. Nothing provisional escapes project()."""

    def __init__(self, work, workers, trace):
        self.work = work
        self.workers = workers
        self.trace = trace
        self.pending = deque()
        self.answers = {}
        self.replay = False
        self.index = 0
        self.retry = False
        self.pool: ThreadPoolExecutor
        self.started = False

    def count(self, key):
        stats = self.work.ev_timing
        stats[key] = stats.get(key, 0) + 1

    def collect(self):
        index, key, future, record = self.pending.popleft()
        try:
            answer = future.result()
        except OptimizerPlanSuperseded:
            raise
        except Exception:
            self.count("worker_errors")
            self.retry = True
            record["error"] = "worker_failed"
            return
        self.work.check_current()
        record.update(answer.stats)
        self.count("checks_completed")
        self.answers[index] = key, answer
        if answer.message == "Time limit reached":
            self.count("check_limits")
        else:
            # Even a proven zero may change a later projection or tie-break.
            self.retry = True

    def check(self, model, options):
        self.work.check_current()
        index = self.index
        self.index += 1
        budget = options["time_limit"]
        fingerprint = _native_mip_key(*model, set(options["integer_indices"]),
                                      options["solve_role"], None)
        key = fingerprint, budget
        if self.replay:
            # Consume the same check once at its original position. Never use
            # a limited point as authority, or transfer to a changed model.
            if index in self.answers and self.answers[index][0] == key:
                answer = self.answers[index][1]
                if answer.message == "Optimal":
                    self.count("proof_replays")
                return answer, 0.0
            return _solve_lp_highs(*model, **options), 0.0
        # Waiting for a previous pass is not part of this pass's solver budget.
        waited = 0.0
        if len(self.pending) >= self.workers:
            started = time.monotonic()
            self.collect()
            waited = time.monotonic() - started
        if (not self.trace.get("ev_timeout") or self.retry or fingerprint in self.work.native_proofs
                or budget != LP_SOLVER_TIME_LIMIT_SECONDS * 0.25):
            answer = _solve_lp_highs(*model, **options)
            self.answers[index] = key, answer
            self.trace["ev_timeout"] = answer.message == "Time limit reached"
            return answer, -waited
        # The site solve changes bounds and rows immediately after this call.
        # Workers must never read from those mutable objects or share a cache.
        child = OptimizationRun(parent=self.work, superseded=self.work.superseded,
                                interrupt_native_on_supersede=True)
        args, kwargs = deepcopy((model, options))
        try:
            future = self.pool.submit(child.solve, _solve_lp_highs, *args, **kwargs)
        except RuntimeError:
            self.count("worker_errors")
            self.retry = True
            return _solve_lp_highs(*model, **options), -waited
        record = {"id": len(self.trace["solves"]), "chain": self.trace["chain"],
                  "pass": self.trace["pass"], "role": options["solve_role"]}
        self.trace["solves"].append(record)
        self.pending.append((index, key, future, record))
        self.started = True
        self.work.ev_timing["workers"] = self.workers
        self.count("checks_started")
        return _HighsResult(None, False, "pending", None, None), budget - waited

    def project(self, solve):
        token = _EV_CHECKS.set(self)
        first = len(self.trace["solves"])
        try:
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="ev-check") as self.pool:
                result = solve()
                while self.pending:
                    self.collect()
            self.work.check_current()
            if not self.started:
                return result
            if (self.retry or not result.feasible or result.degraded or
                    any(s.get("role") != "ev_independent_opportunity" and
                        s.get("message") != "Optimal" for s in self.trace["solves"][first:])):
                self.count("chain_retries")
                self.replay = True
                self.index = 0
                self.trace["ev_timeout"] = False
                return solve()
            return result
        finally:
            _EV_CHECKS.reset(token)


def _record_lp_chain(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        trace = _SOLVER_CYCLE.get()
        if trace is None:
            return method(self, *args, **kwargs)
        entry = {"id": len(trace["chains"])}
        trace["chains"].append(entry)
        previous = trace.get("chain")
        trace["chain"] = entry["id"]
        started = time.monotonic()
        try:
            solve = partial(method, self, *args, **kwargs)
            work = OPTIMIZATION_RUN.get()
            plan = kwargs.get("ev_plan")
            if isinstance(plan, (list, tuple)):
                plan = plan[0] if len(plan) == 1 else None
            if (work and work.overlap_ev_checks and not work.parent
                    and not work.abort_limited_held_pass and not work.interrupt_native_on_supersede
                    and plan and plan.deadline_requirements and not plan.initially_charging
                    and plan.max_power_kw and not plan.max_power_kw[0] and not plan.opportunity_power_kw
                    and not (plan.smart_overlap and (plan.smart_overlap.initially_charging
                             or plan.smart_overlap.max_power_kw[:1] and plan.smart_overlap.max_power_kw[0]))
                    and getattr(self, "_below_reserve_recovery_target", None) is None
                    and _SOLVER_BENCHMARK.get() is None and (workers := _ev_worker_limit())):
                return _EVChecks(work, workers, trace).project(solve)
            return solve()
        finally:
            entry["total_time_s"] = time.monotonic() - started
            trace["chain"] = previous
    return run


def _record_lp_pass(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        if work := OPTIMIZATION_RUN.get():
            work.check_current()
        trace = _SOLVER_CYCLE.get()
        if trace is None:
            return method(self, *args, **kwargs)
        entry = {"id": len(trace["passes"]), "chain": trace.get("chain")}
        trace["passes"].append(entry)
        previous = trace.get("pass")
        trace["pass"] = entry["id"]
        started = time.monotonic()
        first_solve = len(trace["solves"])
        try:
            result = method(self, *args, **kwargs)
            if work is not None:
                work.check_held_pass(trace["solves"], first_solve)
            entry.update({key: result.lp_stats[key] for key in (
                "formulation_time_s", "solver_time_s", "base_steps", "period_count",
                "variables", "constraints", "nonzeros", "status", "message",
                "fallback_reason",
            ) if key in result.lp_stats})
            entry["solver_used"] = result.solver_used
            result.lp_stats["solve_attempt_id"] = entry["id"]
            return result
        except Exception as error:
            entry["error"] = type(error).__name__
            raise
        finally:
            entry["total_time_s"] = time.monotonic() - started
            trace["pass"] = previous
    return run


def _record_schedule_stage(name):
    def decorate(method):
        @wraps(method)
        def run(self, *args, **kwargs):
            started = time.monotonic()
            try:
                return method(self, *args, **kwargs)
            finally:
                trace = _SOLVER_CYCLE.get()
                if trace is not None:
                    stages = trace.setdefault("stages", {})
                    stages[name] = stages.get(name, 0.0) + time.monotonic() - started
        return run
    return decorate


class _HighsResult:
    """linprog-compatible result wrapper so the solve call site is unchanged."""

    __slots__ = ("x", "success", "message", "status", "fun", "stats")

    def __init__(self, x, success, message, status, fun, stats=None):
        self.x = x
        self.success = success
        self.message = message
        self.status = status
        self.fun = fun
        self.stats = stats or {}


def _check_highs_status(status):
    """Warnings can carry valid limited incumbents; API errors cannot."""
    error = getattr(getattr(highspy, "HighsStatus", None), "kError", None)
    if error is not None and status == error:
        raise RuntimeError("HiGHS rejected the model or solver operation")


def _load_highs_model(h, c, A_ub, b_ub, A_eq, b_eq, bounds, integer_indices):
    """Preserve column/row order and empty constraints when loading in bulk."""
    inf = highspy.kHighsInf
    if len(bounds) != len(c):
        raise ValueError("LP column bounds do not match the objective")
    for matrix, rhs in ((A_eq, b_eq), (A_ub, b_ub)):
        if matrix.shape != (len(rhs), len(c)):
            raise ValueError("LP constraint dimensions do not match their bounds")
    if hasattr(highspy, "HighsLp") and hasattr(h, "passModel"):
        started = time.monotonic()
        model = highspy.HighsLp()
        model.num_col_ = len(c)
        model.num_row_ = len(b_eq) + len(b_ub)
        model.col_cost_ = c
        model.col_lower_ = [-inf if lo is None else lo for lo, _ in bounds]
        model.col_upper_ = [inf if hi is None else hi for _, hi in bounds]
        model.row_lower_ = [*b_eq, *([-inf] * len(b_ub))]
        model.row_upper_ = [*b_eq, *b_ub]
        starts, indices, values = [0], [], []
        for matrix in (A_eq, A_ub):
            for _, columns, coefficients in matrix.iter_rows():
                indices.extend(columns)
                values.extend(coefficients)
                starts.append(len(indices))
        model.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
        model.a_matrix_.start_ = starts
        model.a_matrix_.index_ = indices
        model.a_matrix_.value_ = values
        if integer_indices:
            integers = set(integer_indices)
            model.integrality_ = [
                highspy.HighsVarType.kInteger if i in integers
                else highspy.HighsVarType.kContinuous for i in range(len(c))
            ]
        packing_time = time.monotonic() - started
        _check_highs_status(h.passModel(model))
        return packing_time

    # Capability fallback for older bindings and lightweight test doubles.
    for j, coefficient in enumerate(c):
        lo, hi = bounds[j]
        _check_highs_status(h.addCol(float(coefficient),
            -inf if lo is None else float(lo), inf if hi is None else float(hi),
            0, [], []))
    for index in integer_indices or ():
        _check_highs_status(h.setInteger(int(index)))
    for matrix, rhs, equality in ((A_eq, b_eq, True), (A_ub, b_ub, False)):
        for i, columns, coefficients in matrix.iter_rows():
            value = float(rhs[i])
            _check_highs_status(h.addRow(value if equality else -inf, value,
                                        len(columns), columns, coefficients))
    return 0.0


def _solver_point_is_feasible(point, A_ub, b_ub, A_eq, b_eq, bounds,
                              integer_indices, tolerance):
    """Validate a complete start/result against the original, unscaled model."""
    if point is None or len(point) != len(bounds) or tolerance is None:
        return False
    if not all(math.isfinite(value) for value in point):
        return False
    for value, (lower, upper) in zip(point, bounds):
        if lower is not None and value < lower - tolerance:
            return False
        if upper is not None and value > upper + tolerance:
            return False
    if any(abs(point[i] - round(point[i])) > tolerance for i in integer_indices or ()):
        return False
    for matrix, rhs, equality in ((A_eq, b_eq, True), (A_ub, b_ub, False)):
        for row, columns, coefficients in matrix.iter_rows():
            terms = [coefficient * point[column]
                     for column, coefficient in zip(columns, coefficients)]
            if not all(math.isfinite(term) for term in terms):
                return False
            try:
                value = math.fsum(terms)
                magnitude = math.fsum(abs(t) for t in terms)
            except OverflowError:
                return False
            # Only account for floating-point summation error beyond the
            # solver's effective feasibility tolerance, not a policy allowance.
            rounding = 8 * math.ulp(max(1.0, magnitude))
            difference = value - rhs[row]
            if (abs(difference) if equality else difference) > tolerance + rounding:
                return False
    return True


def _effective_feasibility_tolerance(h, integer_indices):
    if not hasattr(h, "getOptionValue"):
        return None
    values = []
    names = ["primal_feasibility_tolerance"]
    if integer_indices:
        names.append("mip_feasibility_tolerance")
    for name in names:
        try:
            status, value = h.getOptionValue(name)
            _check_highs_status(status)
            if not math.isfinite(value) or value <= 0:
                return None
            values.append(value)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return None
    return max(values)


def _native_mip_key(c, a_ub, b_ub, a_eq, b_eq, bounds, integers, role, start):
    """Fingerprint ordered coefficients, bounds, integrality and submitted start."""
    digest = sha256(role.encode())

    def add(values, code="d"):
        data = array(code, values)
        digest.update(len(data).to_bytes(8, "little"))
        digest.update(data.tobytes())

    for values in (c, b_eq, b_ub):
        add(values)
    add((lo if lo is not None else -highspy.kHighsInf for lo, _ in bounds))
    add((hi if hi is not None else highspy.kHighsInf for _, hi in bounds))
    add(sorted(integers), "Q")
    digest.update(b"\x00" if start is None else b"\x01")
    if start is not None:
        add(start)
    for matrix in (a_eq, a_ub):
        offsets, indices, coefficients = [0], [], []
        for _, columns, values in matrix.iter_rows():
            indices.extend(columns)
            coefficients.extend(values)
            offsets.append(len(indices))
        add(matrix.shape, "Q")
        add(offsets, "Q")
        add(indices, "Q")
        add(coefficients)
    return digest.digest()


_REUSABLE_MIP_ROLES = frozenset(("primary", "ev_independent_opportunity", "ev_solar_economic_tiebreak"))
_NATIVE_PROOF_CACHE_SIZE = 48


def _arm_shadow_highs_interrupt(highs, run):
    """Interrupt opted-in background solves when their owner is obsolete."""
    if not getattr(run, "interrupt_native_on_supersede", False):
        return

    def on_interrupt(event):
        if run.superseded.is_set():
            event.interrupt()

    for name in ("cbMipInterrupt", "cbSimplexInterrupt", "cbIpmInterrupt"):
        callback = getattr(highs, name, None)
        if callback is not None:
            try:
                callback.subscribe(on_interrupt)
            except (AttributeError, RuntimeError):
                # Older HiGHS builds still check supersession between passes.
                pass


def _solve_lp_highs(
    c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit, integer_indices=None,
    *, solve_role="primary", initial_solution=None, allow_cost_neutral_gap=False,
):
    """Solve the complete model, accepting feasible limited incumbents too."""
    work = OPTIMIZATION_RUN.get()
    if work is not None:
        work.check_current()
    deadline = FREE_PREFERENCE_DEADLINE.get()
    integers = set(integer_indices or ())
    stats = {"role": solve_role, "integer_columns": len(integers),
             "fixed_integer_columns": sum(bounds[i][0] == bounds[i][1] for i in integers)}
    trace = _SOLVER_CYCLE.get()
    if trace is not None:
        stats.update({"id": len(trace["solves"]), "chain": trace.get("chain"),
                      "pass": trace.get("pass")})
        trace["solves"].append(stats)
    started = time.monotonic()
    try:
        if deadline is not None and started >= deadline:
            return _HighsResult(None, False, "Preference time expired", None, None, stats)
        proof_key = None
        benchmark = _SOLVER_BENCHMARK.get()
        if (work is not None and integers and deadline is None and benchmark is None
                and (trace is None or trace.get("reuse_ev_mip_proofs"))
                and not allow_cost_neutral_gap and solve_role in _REUSABLE_MIP_ROLES
                and isinstance(A_eq, _LpMatrix) and isinstance(A_ub, _LpMatrix)
                and math.isfinite(time_limit) and time_limit > 0):
            proof_key = _native_mip_key(c, A_ub, b_ub, A_eq, b_eq, bounds,
                                        integers, solve_role, initial_solution)
            proof = work.native_proofs.get(proof_key)
            if proof is not None and proof[3] <= time_limit:
                work.check_current()
                point, status, objective, _, native_stats = proof
                stats.update(native_stats, time_limit_s=float(time_limit), proof_reused=True)
                return _HighsResult(list(point), True, stats["message"], status, objective, stats)
        h = highspy.Highs()
        for name, value in (("output_flag", False), ("log_to_console", False),
                            ("time_limit", float(time_limit))):
            _check_highs_status(h.setOptionValue(name, value))
        if integers and solve_role in ("smart_deadline", "smart_minimum_excess"):
            # These objectives are kWh, not dollars. A feasible incumbent
            # inside the default relative gap need not be the smallest charge.
            _check_highs_status(h.setOptionValue("mip_abs_gap", 1e-7))
            _check_highs_status(h.setOptionValue("mip_rel_gap", 0.0))
        elif integers and solve_role == "primary" and allow_cost_neutral_gap:
            # Bound the early stop in major currency units, rather than a
            # relative percentage of the whole horizon's objective.
            _check_highs_status(h.setOptionValue("mip_abs_gap", COST_NEUTRAL_MIP_ABS_GAP))
            _check_highs_status(h.setOptionValue("mip_rel_gap", 0.0))
        if benchmark is not None:
            _check_highs_status(h.setOptionValue("random_seed", benchmark["seed"]))
            stats["seed"] = benchmark["seed"]
            if benchmark["incumbents"]:
                events = stats["incumbents"] = []
                callback = getattr(h, "cbMipImprovingSolution", None)
                if callback is not None:
                    def on_incumbent(event):
                        data = event.data_out
                        events.append({"time_s": _finite_stat(data.running_time),
                            "objective": _finite_stat(data.mip_primal_bound),
                            "bound": _finite_stat(data.mip_dual_bound),
                            "gap": _finite_stat(data.mip_gap)})
                    callback.subscribe(on_incumbent)
                else:
                    stats["incumbents_unavailable"] = True
        packing_time = _load_highs_model(h, c, A_ub, b_ub, A_eq, b_eq, bounds,
                                        integer_indices)
        stats["packing_time_s"] = packing_time
        stats["load_time_s"] = time.monotonic() - started - packing_time
        tolerance = _effective_feasibility_tolerance(h, integer_indices)
        stats["feasibility_tolerance"] = tolerance
        stats["start"] = "not_requested"
        if initial_solution is not None:
            if not hasattr(highspy, "HighsSolution") or not hasattr(h, "setSolution"):
                stats["start"] = "unsupported"
            elif not _solver_point_is_feasible(initial_solution, A_ub, b_ub,
                    A_eq, b_eq, bounds, integer_indices, tolerance):
                stats["start"] = "invalid"
            else:
                try:
                    solution = highspy.HighsSolution()
                    solution.col_value = list(initial_solution)
                    if hasattr(solution, "value_valid"):
                        solution.value_valid = True
                    _check_highs_status(h.setSolution(solution))
                    # API submission is not proof that search used this point.
                    stats["start"] = "submitted"
                except (AttributeError, TypeError, ValueError, RuntimeError) as error:
                    stats["start"] = "rejected"
                    stats["start_error"] = type(error).__name__
                    # Discard this instance: a failed mutation must never expose
                    # a partial or stale solution as the current model's result.
                    return _solve_lp_highs(c, A_ub, b_ub, A_eq, b_eq, bounds,
                        time_limit, integer_indices=integer_indices,
                        solve_role=solve_role, allow_cost_neutral_gap=allow_cost_neutral_gap)
        native_started = time.monotonic()
        if deadline is not None:
            remaining = deadline - native_started
            if remaining <= 0:
                return _HighsResult(None, False, "Preference time expired", None, None, stats)
            time_limit = min(time_limit, remaining)
            _check_highs_status(h.setOptionValue("time_limit", float(time_limit)))
        if work is not None:
            work.check_current()
        _arm_shadow_highs_interrupt(h, work)
        try:
            _check_highs_status(h.run())
        finally:
            stats["native_time_s"] = time.monotonic() - native_started
        if work is not None:
            work.check_current()
        model_status = h.getModelStatus()
        message = h.modelStatusToString(model_status)
        info = h.getInfo()
        stats.update({"status": int(model_status), "message": message,
                      "time_limit_s": float(time_limit)})
        for name in ("mip_gap", "mip_dual_bound", "mip_node_count",
                     "simplex_iteration_count", "max_primal_infeasibility",
                     "max_integrality_violation"):
            value = _finite_stat(getattr(info, name, None))
            if name.startswith("mip_") and (not integers or (
                name != "mip_dual_bound" and value is not None and value < 0
            )):
                value = None
            stats[name] = value
        optimal = model_status == highspy.HighsModelStatus.kOptimal
        limited = model_status in (highspy.HighsModelStatus.kTimeLimit,
                                   highspy.HighsModelStatus.kIterationLimit)
        feasible = (getattr(info, "primal_solution_status", None)
                    == highspy.kSolutionStatusFeasible)
        success = optimal or limited and feasible
        x = list(h.getSolution().col_value) if success else None
        fun = float(h.getObjectiveValue()) if success else None
        stats["objective"] = _finite_stat(fun)
        if (proof_key is not None and optimal and x is not None and fun is not None
                and math.isfinite(fun) and all(math.isfinite(v) for v in x)
                and stats["start"] in ("submitted", "not_requested")):
            retained = {k: v for k, v in stats.items() if k not in (
                "id", "chain", "pass", "packing_time_s", "load_time_s", "native_time_s",
            )}
            if len(work.native_proofs) >= _NATIVE_PROOF_CACHE_SIZE and proof_key not in work.native_proofs:
                work.native_proofs.pop(next(iter(work.native_proofs)))
            work.native_proofs[proof_key] = (array("d", x), int(model_status), fun, stats["native_time_s"], retained)
        return _HighsResult(x=x, success=success, message=message,
                            status=int(model_status), fun=fun, stats=stats)
    except Exception as error:
        stats["error"] = type(error).__name__
        raise
    finally:
        stats["total_time_s"] = time.monotonic() - started

# Action detection threshold (W) — below this, treat as idle to avoid rapid switching
ACTION_THRESHOLD_W = 100.0
EV_SCHEDULE_W_DECIMALS = 1
# Automatic Cost Neutral exports below half a kilowatt are not worth a forced
# mode change. Keep this separate from flow detection and user-owned controls.
COST_NEUTRAL_MIN_BATTERY_EXPORT_W = 500.0
COST_NEUTRAL_EXPORT_REMOVED_REASON = "cost_neutral_export_removed"

# Default fallback prices when no price data is available ($/kWh)
DEFAULT_IMPORT_PRICE = 0.30
DEFAULT_EXPORT_PRICE = 0.08

# Battery ONE-WAY (per-direction) efficiency. The LP and every downstream
# consumer apply this once on charge (charge*eff) and once on discharge
# (discharge/eff), so the modelled round-trip efficiency is eff**2 (~0.85 at
# 0.92). This is deliberately conservative — it declines arbitrage below a
# ~18% spread, which broadly offsets unmodelled LFP cycle-degradation cost.
# NOTE: this is NOT the round-trip figure; to target a specific round trip R,
# set this to sqrt(R). Changing it shifts arbitrage aggressiveness for every
# user, so treat it as an economic tuning decision, not a units fix.
DEFAULT_EFFICIENCY = DEFAULT_ONE_WAY_EFFICIENCY

# HiGHS can legitimately need more than 10s for 48h/5min plans on HA hardware.
LP_SOLVER_TIME_LIMIT_SECONDS = 30.0
COST_NEUTRAL_MIP_ABS_GAP = 0.005

# Internal tiered period aggregation. The public schedule remains fixed at
# `interval_minutes`; only the LP model coarsens the far horizon.
LP_NEAR_HORIZON_HOURS = 6
LP_MID_HORIZON_HOURS = 24
LP_MID_PERIOD_MINUTES = 30
LP_FAR_PERIOD_MINUTES = 60
LP_PRICE_SPLIT_THRESHOLD = 0.02
LP_POWER_SPLIT_THRESHOLD_KW = ACTION_THRESHOLD_W / 1000.0

# Profit Max prefill guard: count most, but not all, forecast net solar before
# the export window and keep a small SOC buffer for forecast error.
PRE_WINDOW_SOLAR_CREDIT_FACTOR = 0.80
PRE_WINDOW_SOLAR_BUFFER_SOC = 0.03
# Deadline import bias: the earliest-first grid-import tie-break only starts
# once the credited forecast solar still ahead of the deadline can no longer
# move SOC by more than this. Below it, finishing early is worth more than the
# option to let solar fill the battery for free.
DEADLINE_IMPORT_BIAS_SOLAR_MIN_SOC = 0.03

_UNSET = object()


@dataclass(frozen=True)
class _LpPeriod:
    """Internal LP period mapped to a range of base schedule slots."""

    start: int
    end: int
    import_price: float
    export_price: float
    export_bonus_price: float
    import_bonus_price: float
    solar_kw: float
    load_kw: float
    allow_battery_export: bool
    block_battery_charge: bool
    grid_charge_allowed: bool
    priority_export: bool
    cost_neutral: bool = False
    cost_neutral_day: str | None = None
    mode: str | None = None
    required_self_use_kw: float = 0.0
    manual_control: bool = False
    required_charge_kw: float = 0.0
    required_discharge_kw: float = 0.0

    @property
    def slot_count(self) -> int:
        return self.end - self.start


@dataclass
class OptimizerResult:
    """Result from the LP optimizer."""

    schedule: OptimizationSchedule
    solve_time_s: float = 0.0
    objective_value: float = 0.0
    solver_used: str = "greedy"
    feasible: bool = True
    grid_import_w: list[float] = field(default_factory=list)
    grid_export_w: list[float] = field(default_factory=list)
    battery_to_grid_w: list[float] = field(default_factory=list)
    # Per-vehicle EV draw the LP planned, W per slot, keyed by vehicle id.
    # The schedule's ev_charge_w carries the total; this keeps the identity.
    ev_charge_by_vehicle_w: dict[str, list[float]] = field(default_factory=dict)
    ev_source_by_vehicle_w: dict[str, dict[str, list[float]]] = field(
        default_factory=dict
    )
    lp_stats: dict[str, Any] = field(default_factory=dict)
    reserve_recommendation: dict[str, Any] = field(default_factory=dict)
    modeled_backup_reserve: float | None = None
    modeled_export_reserve_floor: float | None = None
    modeled_export_reserve_floor_slots: list[float] | None = None
    future_export_protection_floor_slots: list[float] | None = None
    free_import_command_slots: list[bool] = field(default_factory=list)
    solar_curtailment_w: list[float] | None = None
    degraded: bool = False
    # Keep solver-resolved eligibility for the final schedule reconciliation.
    ev_grid_reallocation_allowed: dict[str, list[bool]] = field(default_factory=dict)
    ev_solar_reallocation_allowed: dict[str, list[bool]] = field(default_factory=dict)
    ev_battery_reallocation_floor: dict[str, list[float | None]] = field(default_factory=dict)
    _grid_only_ev_slots: list[bool] = field(default_factory=list, repr=False)
    battery_grid_charge_allowed: list[bool] = field(default_factory=list)
    ev_smart_overlap_slots: dict[str, list[bool]] = field(default_factory=dict)
    # Solver evidence for the local recorder; not an actuator directive or API stat.
    ev_solver_deadlines: dict[str, list[tuple[int, float, float]]] = field(default_factory=dict)
    # Internal command-projection witness. Published schedule watts stay rounded.
    _projection_discharge_w: list[float] = field(default_factory=list, repr=False)
    _native_ac_limit_kw: float | None = field(default=None, repr=False)
    _boost_source_limits: dict[str, dict[int, tuple[float, float, float]]] = field(default_factory=dict, repr=False)
    # Only slots where the sole reason for a site hold is EV battery access.
    _ev_hold_candidates: dict[float, float] = field(default_factory=dict, repr=False)


class BatteryOptimizer:
    """
    LP-based battery optimizer using the HiGHS solver (highspy).

    Solves a cost-minimization (or self-consumption) LP over a forecast horizon
    and maps the result to battery actions.
    """

    def __init__(
        self,
        capacity_wh: float = 13500,
        max_charge_w: float = 5000,
        max_discharge_w: float = 5000,
        max_grid_import_w: float | None = None,
        max_grid_export_w: float | None = None,
        max_battery_export_w: float | None = None,
        efficiency: float = DEFAULT_EFFICIENCY,
        backup_reserve: float = 0.20,
        hardware_reserve: float | None = None,
        grid_charge_soc_cap: float = 1.0,
        interval_minutes: int = 5,
        horizon_hours: int = 48,
        terminal_weight: float = 1.0,
        target_charge_power_supported: bool = True,
        allow_greedy_fallback: bool = True,
        strict_grid_import_limit: bool = False,
    ):
        self.allow_greedy_fallback = allow_greedy_fallback
        self.capacity_wh = capacity_wh
        self.max_charge_w = max_charge_w
        self.max_discharge_w = max_discharge_w
        self.max_grid_import_w = self._normalize_import_limit_w(
            max_grid_import_w, strict=strict_grid_import_limit,
        )
        self.max_grid_export_w = self._normalize_optional_export_power_w(max_grid_export_w)
        self.max_battery_export_w = self._normalize_optional_export_power_w(
            max_battery_export_w
        )
        self.apply_resolved_parameters(ResolvedOptimizerParameters.legacy(efficiency))
        self.backup_reserve = backup_reserve
        self.hardware_reserve = max(0.0, min(1.0, float(hardware_reserve or 0.0)))
        self.hardware_reserve_known = hardware_reserve is not None
        self.grid_charge_soc_cap = max(
            0.0,
            min(1.0, float(grid_charge_soc_cap if grid_charge_soc_cap is not None else 1.0)),
        )
        self.interval_minutes = interval_minutes
        self.horizon_hours = horizon_hours
        self.terminal_weight = terminal_weight
        self.target_charge_power_supported = bool(target_charge_power_supported)
        # Set by coordinator when a user-triggered force discharge is active so
        # that the below-reserve adjustment fires at INFO instead of WARNING.
        # (SOC below reserve is expected during intentional force discharge.)
        self.suppress_reserve_warning: bool = False
        self._below_reserve_recovery_target: float | None = None
        self.export_reserve_floor: float = 0.0
        self.export_reserve_floor_slots: list[float] | None = None
        self._active_grid_export_limits_w: list[float | None] | None = None
        # Reconciliation runs after ``optimize`` has restored solve-local state.
        # Retain only the most recent normalized slot caps so post-solve schedule
        # spreading cannot escape the network envelope.
        self._last_grid_export_limits_w: list[float | None] | None = None
        self._prevent_simultaneous_grid_flow = False
        self._quota_import_group_ids: list[str | None] | None = None
        self._quota_export_group_ids: list[str | None] | None = None
        self._quota_import_caps_by_group: dict[str, float] = {}
        self._quota_export_caps_by_group: dict[str, float] = {}

        # Pre-window SOC floor: enforce soc[pre_window_slot - 1] >= target.
        # Used by the coordinator to guarantee the battery is filled before
        # high-value export windows (e.g. Flow Power Happy Hour) when
        # profit_max mode is on. The LP rolling horizon otherwise tends to
        # defer grid-charging to the globally cheapest slots, missing the
        # window for today's HH.
        self.pre_window_soc_target: float = 0.0
        self.pre_window_slot: int | None = None
        self.pre_window_solar_credit_factor: float = PRE_WINDOW_SOLAR_CREDIT_FACTOR
        self.pre_window_solar_buffer_soc: float = PRE_WINDOW_SOLAR_BUFFER_SOC
        # Provider-neutral learned forecast shortfall. ``None`` preserves the
        # exact legacy 80% credit plus 3% SOC buffer during cold start.
        self.pre_window_solar_error_margin_kwh: float | None = None
        self.pre_window_solar_learning_confidence: float = 0.0

        # Terminal valuation units. The original LP wrote terminal coefficients
        # as `terminal_price * eff * dt / cap`, which is dimensionally wrong:
        # `terminal_price` is $/kWh, so the correct per-kW objective coefficient
        # is `terminal_price * eff * dt` (no `/cap`). The `/cap` was an
        # artefact of treating terminal_price as "$ per SoC unit" while it's
        # actually "$ per kWh of stored energy"; the cap belongs in the SoC
        # bound *constraints* (which already have it correctly), not the
        # objective. Default True now that the unit error is fixed; kept as
        # a flag so tests can compare behavior. Solar-equipped users see no
        # regression because terminal_price is set from solar export prices
        # (typically ~5c) when solar is in horizon, which keeps the
        # discharge penalty well below avoided-import savings.
        self.use_per_kwh_terminal: bool = True

        # Derived
        self.capacity_kwh = capacity_wh / 1000.0
        self.max_charge_kw = max_charge_w / 1000.0
        self.max_discharge_kw = max_discharge_w / 1000.0
        self.max_grid_import_kw = (
            self.max_grid_import_w / 1000.0
            if self.max_grid_import_w is not None
            else None
        )
        self.max_battery_export_kw = (
            self.max_battery_export_w / 1000.0
            if self.max_battery_export_w is not None
            else None
        )
        self.dt_hours = interval_minutes / 60.0  # time step in hours

    def apply_resolved_parameters(
        self,
        parameters: ResolvedOptimizerParameters,
    ) -> None:
        """Apply one immutable parameter bundle before an optimiser solve.

        ``efficiency`` remains the compatibility alias used by the physical
        charge/SOC equations. Economic export checks use the separately
        resolved round-trip guard so learning can never make arbitrage more
        permissive than the legacy 0.92-per-direction policy.
        """
        self.resolved_parameters = parameters
        self.charge_efficiency = parameters.charge_efficiency
        self.discharge_efficiency = parameters.discharge_efficiency
        self.physical_round_trip_efficiency = (
            parameters.physical_round_trip_efficiency
        )
        self.economic_round_trip_efficiency = (
            parameters.economic_round_trip_efficiency
        )
        self.efficiency = parameters.charge_efficiency

    def update_config(
        self,
        capacity_wh: float | None = None,
        max_charge_w: float | None = None,
        max_discharge_w: float | None = None,
        max_grid_import_w: float | None | object = _UNSET,
        max_grid_export_w: float | None | object = _UNSET,
        max_battery_export_w: float | None | object = _UNSET,
        efficiency: float | None = None,
        backup_reserve: float | None = None,
        grid_charge_soc_cap: float | None = None,
        horizon_hours: int | None = None,
        strict_grid_import_limit: bool = False,
    ) -> None:
        """Update optimizer configuration."""
        if capacity_wh is not None:
            self.capacity_wh = capacity_wh
            self.capacity_kwh = capacity_wh / 1000.0
        if max_charge_w is not None:
            self.max_charge_w = max_charge_w
            self.max_charge_kw = max_charge_w / 1000.0
        if max_discharge_w is not None:
            self.max_discharge_w = max_discharge_w
            self.max_discharge_kw = max_discharge_w / 1000.0
        if max_grid_import_w is not _UNSET:
            self.max_grid_import_w = self._normalize_import_limit_w(
                max_grid_import_w, strict=strict_grid_import_limit,
            )
            self.max_grid_import_kw = (
                self.max_grid_import_w / 1000.0
                if self.max_grid_import_w is not None
                else None
            )
        if max_grid_export_w is not _UNSET:
            self.max_grid_export_w = self._normalize_optional_export_power_w(max_grid_export_w)
        if max_battery_export_w is not _UNSET:
            self.max_battery_export_w = self._normalize_optional_export_power_w(
                max_battery_export_w
            )
            self.max_battery_export_kw = (
                self.max_battery_export_w / 1000.0
                if self.max_battery_export_w is not None
                else None
            )
        if efficiency is not None:
            self.apply_resolved_parameters(
                ResolvedOptimizerParameters.legacy(efficiency)
            )
        if backup_reserve is not None:
            self.backup_reserve = backup_reserve
        if grid_charge_soc_cap is not None:
            self.grid_charge_soc_cap = max(
                0.0,
                min(1.0, float(grid_charge_soc_cap)),
            )
        if horizon_hours is not None:
            try:
                parsed_horizon = int(float(horizon_hours))
            except (TypeError, ValueError):
                parsed_horizon = None
            if parsed_horizon is not None and parsed_horizon > 0:
                self.horizon_hours = parsed_horizon

    def set_quota_bonus_groups(
        self,
        *,
        import_group_ids: list[str | None] | None,
        import_caps_by_group: dict[str, float] | None,
        export_group_ids: list[str | None] | None,
        export_caps_by_group: dict[str, float] | None,
    ) -> None:
        """Set per-tariff-day marginal buckets for the next solve/reconcile."""
        self._quota_import_group_ids = (
            list(import_group_ids) if import_group_ids is not None else None
        )
        self._quota_export_group_ids = (
            list(export_group_ids) if export_group_ids is not None else None
        )
        self._quota_import_caps_by_group = {
            str(key): max(0.0, float(value))
            for key, value in (import_caps_by_group or {}).items()
        }
        self._quota_export_caps_by_group = {
            str(key): max(0.0, float(value))
            for key, value in (export_caps_by_group or {}).items()
        }

    @staticmethod
    def _normalize_optional_power_w(value: float | None | object) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) and parsed > 0 else None

    @staticmethod
    def _normalize_optional_export_power_w(value: float | None | object) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 0 else None

    def _normalize_import_limit_w(self, value: float | None | object, *, strict: bool) -> float | None:
        if strict and value == 0 and not isinstance(value, bool):
            return 0.0
        return self._normalize_optional_power_w(value)

    def _greedy_fallback_allowed(self) -> bool:
        # Greedy is not a proof of zero site import or eligible joint EV draw.
        return self.allow_greedy_fallback and self.max_grid_import_w != 0

    def _charge_limit_kw(
        self,
        load_kw: float,
        solar_kw: float,
        allow_grid_charge: bool,
    ) -> float:
        """Return feasible battery charge power for a slot."""
        charge_limit = self.max_charge_kw
        if not allow_grid_charge:
            charge_limit = min(charge_limit, max(0.0, solar_kw - load_kw))
        elif self.max_grid_import_kw is not None:
            charge_limit = min(
                charge_limit,
                max(0.0, self.max_grid_import_kw - load_kw + solar_kw),
            )
        return max(0.0, charge_limit)

    def update_hardware_reserve(self, hardware_reserve: float) -> None:
        """Update hardware reserve (from manufacturer's app setting)."""
        self.hardware_reserve = max(0.0, min(1.0, float(hardware_reserve or 0.0)))
        self.hardware_reserve_known = True

    def _natural_self_consumption_floor(self, soc_0: float) -> float:
        """SOC floor for displayed natural home-load battery use."""
        optimizer_reserve = max(0.0, min(1.0, self.backup_reserve))
        current_soc = max(0.0, min(1.0, float(soc_0)))
        if not getattr(self, "hardware_reserve_known", False):
            # Do not invent energy when telemetry is already below the
            # conservative fallback floor. Hold at the observed SOC until an
            # economically selected recovery charge can raise it.
            return min(current_soc, optimizer_reserve)
        hardware_reserve = max(0.0, min(1.0, self.hardware_reserve))
        return min(current_soc, hardware_reserve)

    def _configured_export_reserve_floor(self) -> float:
        """Return the transient reserve floor for forced battery export."""
        slot_floors = getattr(self, "export_reserve_floor_slots", None)
        slot_floor = max(slot_floors) if slot_floors else 0.0
        return max(
            0.0,
            min(1.0, float(getattr(self, "export_reserve_floor", 0.0) or 0.0)),
            max(0.0, min(1.0, float(slot_floor or 0.0))),
        )

    def _configured_export_reserve_floor_for_range(self, start: int, end: int) -> float:
        """Return the transient export floor active for a base-slot range."""
        floor = max(
            0.0,
            min(1.0, float(getattr(self, "export_reserve_floor", 0.0) or 0.0)),
        )
        slot_floors = getattr(self, "export_reserve_floor_slots", None)
        if slot_floors:
            active = slot_floors[max(0, start):max(0, end)]
            if active:
                floor = max(floor, max(0.0, min(1.0, max(active))))
        return floor

    @_record_optimizer_cycle
    @capture_attempt
    def optimize(
        self,
        import_prices: list[float],
        export_prices: list[float],
        solar_forecast: list[float],
        load_forecast: list[float],
        current_soc: float,
        cost_function: str = "cost",
        acquisition_cost_kwh: float = 0.0,
        allow_battery_export: bool | list[bool] = False,
        block_battery_charge: bool | list[bool] = False,
        allow_grid_charge: bool = True,
        grid_charge_allowed: bool | list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        export_reserve_floor: float | list[float] | None = None,
        schedule_timestamps: list[datetime] | None = None,
        priority_export_slots: bool | list[bool] | None = None,
        priority_export_enabled: bool = False,
        disable_idle: bool = False,
        grid_export_limits_w: list[float | None] | None = None,
        prevent_simultaneous_grid_flow: bool = False,
        cost_neutral_earnings_cap: float | None = None,
        cost_neutral_slots: bool | list[bool] | None = None,
        cost_neutral_forecast_import_cost: float = 0.0,
        cost_neutral_fixed_cost_allowance: float | None = None,
        cost_neutral_plan: CostNeutralPlan | None = None,
        profit_max_solar_export_slots: bool | list[bool] | None = None,
        manual_control: dict[str, Any] | None = None,
        ev_plan: EVChargePlan | None = None,
        price_valid_slots: list[bool] | None = None,
        acquisition_cost_known_zero: bool = False,
        initial_solar_energy_kwh: float = 0.0,
        negative_import_pv_slots: list[bool] | None = None,
        native_ac_output_limit_w: float | None = None,
        native_ac_input_limit_w: float | None = None,
    ) -> OptimizerResult:
        """
        Run the LP optimization.

        Args:
            import_prices: Import price per kWh for each time step ($/kWh)
            export_prices: Export price per kWh for each time step ($/kWh)
            solar_forecast: Solar generation per time step (kW)
            load_forecast: Home load per time step (kW)
            current_soc: Current battery SOC (0-1)
            cost_function: Optimization objective (only "cost" is supported)
            allow_battery_export: Whether battery-to-grid export is permitted.
                A per-step list restricts export to explicit windows while still
                allowing solar surplus export.
            block_battery_charge: Whether battery charging is blocked for each
                time step. Used for export-only windows where grid charging
                must not occur even when arbitrage appears profitable.
            allow_grid_charge: Whether the optimizer may charge the battery
                from grid import. When false, solar surplus can still charge
                the battery.
            grid_charge_allowed: Optional per-step forced-grid-charge mask.
                False preserves solar surplus charging but blocks grid top-up.
            import_bonus_prices: Optional per-step import credit/top-up values
                for capped free-import settlement windows.
            import_bonus_cap_kwh: Optional kWh cap for import bonuses.
            schedule_timestamps: Optional per-slot timestamps aligned with the
                price forecast.
            priority_export_slots: Optional per-step export-priority mask.
                When omitted and priority_export_enabled is true, uses
                allow_battery_export.
            priority_export_enabled: Mark provider settlement windows where
                modeled export bonuses may make battery export economic.
            disable_idle: Require non-forced slots to use the battery naturally
                rather than holding SOC for a later opportunity.
            grid_export_limits_w: Optional per-slot site export caps. A numeric
                zero is a valid no-export limit; None falls back to the scalar
                configured cap for that slot.
            prevent_simultaneous_grid_flow: Add a HiGHS grid-direction binary.
                Enabled only for tariffs whose marginal prices can otherwise
                reward import/export passthrough.
            cost_neutral_earnings_cap: Maximum positive tariff earnings from
                discretionary battery-to-grid export in cost-neutral slots.
            cost_neutral_slots: Slots belonging to the current local day. The
                earnings cap never applies to natural solar export.
            cost_neutral_forecast_import_cost: Self-consumption baseline import
                cost already included in ``cost_neutral_earnings_cap``. The LP
                replaces it with the import cost induced by its own plan.
            cost_neutral_fixed_cost_allowance: Unclipped local-day balance
                excluding replaceable forecast imports. This preserves surplus
                export credit when the final plan's import cost is substituted.
            cost_neutral_plan: Provider-neutral date-partitioned budgets. When
                supplied, this replaces the legacy scalar/mask constraint.
            price_valid_slots: Optional per-step mask identifying slots whose
                prices came from the provider rather than LP padding. When
                omitted, every supplied price is treated as valid.
            acquisition_cost_known_zero: The stored inventory's zero cost is
                proven by solar or measured free-grid provenance. A default
                zero remains unknown and keeps the conservative fallback guard.
            initial_solar_energy_kwh: Measured remaining solar-origin inventory
                for the active priority export run with grid charging disabled.
                Forecast charging and unknown carry-over must not be included.
            native_ac_input_limit_w: Verified grid-to-battery limit at the
                native AC port, separate from the site import cap and from PV.
            native_ac_output_limit_w: Explicit, verified AC-output rating for
                one native hybrid inverter, in W. ``load_forecast`` must be
                house-only and ``ev_plan`` must represent AC-connected EV
                demand behind that inverter. Native DC battery charging is not
                AC output and is intentionally excluded. ``None`` (or a
                non-positive value) disables this optional topology-specific
                constraint; callers must not infer it from a model name.

        Returns:
            OptimizerResult with schedule and metadata
        """
        start_time = time.monotonic()
        if self.max_grid_import_w == 0:
            # Avoid the ordinary free-window force-charge action: even a zero
            # battery target can stop native discharge and import house load.
            allow_grid_charge = False
        self._acquisition_cost_known_zero = bool(
            acquisition_cost_known_zero and acquisition_cost_kwh <= 0
        )
        # This is measured opening inventory, never a forecast or a previous
        # plan's promised charge. Reset it on every solve, including fallbacks.
        try:
            initial_solar = float(initial_solar_energy_kwh)
        except (TypeError, ValueError):
            initial_solar = 0.0
        self._initial_solar_energy_kwh = (
            min(max(0.0, initial_solar), max(0.0, current_soc) * self.capacity_kwh)
            if math.isfinite(initial_solar) else 0.0
        )
        native_ac_input_limit_w = self._normalize_optional_power_w(native_ac_input_limit_w)
        native_ac_input_limit_kw = native_ac_input_limit_w / 1000 if native_ac_input_limit_w else None
        native_ac_output_limit_w = self._normalize_optional_power_w(
            native_ac_output_limit_w
        )
        native_ac_output_limit_kw = (
            native_ac_output_limit_w / 1000.0
            if native_ac_output_limit_w is not None
            else None
        )

        # Align all arrays to the same length
        n_steps = self._align_forecasts(
            import_prices, export_prices, solar_forecast, load_forecast
        )

        if n_steps == 0:
            _LOGGER.warning("No forecast data available, returning empty schedule")
            return self._empty_result()

        # Pad/truncate arrays
        import_prices = self._pad_array(import_prices, n_steps, DEFAULT_IMPORT_PRICE)
        export_prices = self._pad_array(export_prices, n_steps, DEFAULT_EXPORT_PRICE)
        export_bonus_prices = self._pad_array(
            export_bonus_prices, n_steps, 0.0
        )
        import_bonus_prices = self._pad_array(
            import_bonus_prices, n_steps, 0.0
        )
        solar_forecast = self._pad_array(solar_forecast, n_steps, 0.0)
        load_forecast = self._pad_array(load_forecast, n_steps, 0.0)
        if price_valid_slots is None:
            price_valid_slots = [True] * n_steps
        else:
            price_valid_slots = [
                bool(value) for value in price_valid_slots[:n_steps]
            ]
            if len(price_valid_slots) < n_steps:
                price_valid_slots.extend(
                    [False] * (n_steps - len(price_valid_slots))
                )
        # Pad/truncate the EV window to the solve horizon. A plan whose window
        # falls entirely outside the horizon normalizes to None so every EV
        # code path below is skipped and the model keeps its previous size.
        # A list keeps one entry per vehicle: per-vehicle modeling is what
        # stops the solver stacking two chargers' capability into one slot a
        # single car is supposed to fill.
        if isinstance(ev_plan, (list, tuple)):
            normalized_ev_plans = [
                normalized
                for normalized in (
                    normalize_ev_charge_plan(plan, n_steps) for plan in ev_plan
                )
                if normalized is not None
            ]
            ev_plan = normalized_ev_plans or None
        else:
            ev_plan = normalize_ev_charge_plan(ev_plan, n_steps)
        allow_battery_export = self._normalize_battery_export_flags(
            allow_battery_export, n_steps
        )
        block_battery_charge = self._normalize_battery_charge_blocks(
            block_battery_charge, n_steps
        )
        profit_max_solar_export_slots = self._normalize_battery_charge_blocks(
            profit_max_solar_export_slots or False, n_steps
        )
        grid_charge_allowed = self._normalize_grid_charge_allowed(
            grid_charge_allowed, n_steps
        )
        (
            manual_mode_slots,
            manual_required_charge_kw,
            manual_required_discharge_kw,
        ) = self._normalize_manual_control(manual_control, n_steps)
        for idx, mode in enumerate(manual_mode_slots):
            if mode == "charge":
                block_battery_charge[idx] = False
                grid_charge_allowed[idx] = True
            elif mode == "export":
                allow_battery_export[idx] = True
                block_battery_charge[idx] = True
        grid_charge_allowed = (
            self._block_partial_quota_charge_without_power_control(
                import_prices,
                import_bonus_prices,
                import_bonus_cap_kwh,
                solar_forecast,
                load_forecast,
                grid_charge_allowed,
            )
        )
        effective_priority_export_prices = [
            export_prices[idx] + export_bonus_prices[idx]
            for idx in range(n_steps)
        ]
        priority_export_slots = self._normalize_priority_export_slots(
            priority_export_slots,
            allow_battery_export,
            n_steps,
            priority_export_enabled,
            import_prices,
            effective_priority_export_prices,
            grid_charge_allowed,
        )
        for idx, mode in enumerate(manual_mode_slots):
            if mode is not None:
                priority_export_slots[idx] = False
        cost_neutral_slots = self._normalize_cost_neutral_slots(
            cost_neutral_slots, n_steps
        )
        if cost_neutral_earnings_cap is not None:
            try:
                cost_neutral_earnings_cap = max(
                    0.0, float(cost_neutral_earnings_cap)
                )
            except (TypeError, ValueError):
                cost_neutral_earnings_cap = None
        try:
            cost_neutral_forecast_import_cost = float(
                cost_neutral_forecast_import_cost or 0.0
            )
        except (TypeError, ValueError):
            cost_neutral_forecast_import_cost = 0.0
        if cost_neutral_earnings_cap is not None:
            try:
                cost_neutral_fixed_cost_allowance = float(
                    cost_neutral_fixed_cost_allowance
                    if cost_neutral_fixed_cost_allowance is not None
                    else cost_neutral_earnings_cap
                    - cost_neutral_forecast_import_cost
                )
            except (TypeError, ValueError):
                cost_neutral_fixed_cost_allowance = (
                    cost_neutral_earnings_cap
                    - cost_neutral_forecast_import_cost
                )
        else:
            cost_neutral_fixed_cost_allowance = None
        if cost_neutral_plan is None:
            cost_neutral_plan = CostNeutralPlan.from_legacy(
                length=n_steps,
                earnings_cap=cost_neutral_earnings_cap,
                slots=cost_neutral_slots,
                forecast_import_cost=cost_neutral_forecast_import_cost,
                fixed_cost_allowance=cost_neutral_fixed_cost_allowance,
            )
        else:
            cost_neutral_plan = cost_neutral_plan.normalized(n_steps)
        if cost_neutral_plan is not None:
            cost_neutral_slots = [
                day is not None for day in cost_neutral_plan.day_ids
            ]
        # Priority/provider windows affect export permissions and settlement
        # value only. They must not manufacture a home-load bridge floor: that
        # hidden floor forced recovery charging even when direct future imports
        # were cheaper. Explicit caller-supplied export floors remain supported
        # as forced-export boundaries.
        previous_export_floor = self.export_reserve_floor
        previous_export_floor_slots = self.export_reserve_floor_slots
        previous_grid_export_limits = self._active_grid_export_limits_w
        previous_direction_guard = self._prevent_simultaneous_grid_flow
        self._active_grid_export_limits_w = self._normalize_grid_export_limits(
            grid_export_limits_w, n_steps
        )
        self._last_grid_export_limits_w = (
            list(self._active_grid_export_limits_w)
            if self._active_grid_export_limits_w is not None
            else None
        )
        manual_required_discharge_kw = self._project_manual_discharge_at_site_limit(
            manual_mode_slots, manual_required_discharge_kw, manual_control,
            solar_forecast, load_forecast, current_soc, native_ac_output_limit_kw,
        )
        self._prevent_simultaneous_grid_flow = bool(prevent_simultaneous_grid_flow)
        if export_reserve_floor is not None:
            if isinstance(export_reserve_floor, list):
                floors = [
                    max(0.0, min(1.0, float(value or 0.0)))
                    for value in export_reserve_floor[:n_steps]
                ]
                if len(floors) < n_steps:
                    floors.extend([0.0] * (n_steps - len(floors)))
                self.export_reserve_floor = 0.0
                self.export_reserve_floor_slots = floors
            else:
                self.export_reserve_floor = max(
                    0.0,
                    min(1.0, float(export_reserve_floor)),
                )
                self.export_reserve_floor_slots = None

        modeled_backup_reserve = max(0.0, min(1.0, self.backup_reserve))
        modeled_export_reserve_floor = max(
            0.0,
            min(1.0, float(self.export_reserve_floor or 0.0)),
        )
        modeled_export_reserve_floor_slots = (
            list(self.export_reserve_floor_slots)
            if self.export_reserve_floor_slots is not None
            else None
        )

        fallback_details = {"fallback_reason": "highs_unavailable"}
        suppressed_export_slots: set[int] = set()
        reference_ev_plan = ev_plan
        guard_smart_solar = False
        boost_plans = ev_plan if isinstance(ev_plan, list) else [ev_plan] if ev_plan else []
        boost_plans = boost_plans + [plan.smart_overlap for plan in boost_plans if plan.smart_overlap is not None]
        guard_smart_boost = any(
            vehicle.smart_boost_cutoff_soc is not None and not vehicle.optional_only and any(
                power > 1e-9 and vehicle.allow_battery[t]
                and not vehicle.preserve_home_battery[t]
                and not (vehicle.opportunistic_slots and vehicle.opportunistic_slots[t])
                for t, power in enumerate(vehicle.max_power_kw)
            )
            for vehicle in boost_plans
        )
        if ev_plan and any(
            allow_grid_charge and allowed and not blocked or mode == "charge"
            for allowed, blocked, mode in zip(
                grid_charge_allowed[:-1], block_battery_charge[:-1], manual_mode_slots[:-1],
            )
        ):
            original_plans = ev_plan if isinstance(ev_plan, list) else [ev_plan]
            reference_plans = [_without_floor_gated_smart_solar(plan) for plan in original_plans]
            guard_smart_solar = reference_plans != original_plans
            if guard_smart_solar:
                reference_ev_plan = [
                    normalized for plan in reference_plans
                    if (normalized := normalize_ev_charge_plan(plan, n_steps)) is not None
                ] or None

        def _native_fallback(stats: dict[str, Any]) -> OptimizerResult:
            # Greedy/native self-consumption does not model the shared AC
            # input or output envelope. Do not present it as a safe alternate when the
            # caller explicitly requested this topology-specific constraint.
            if native_ac_output_limit_kw is not None or native_ac_input_limit_kw is not None:
                result = self._empty_result()
                result.degraded = True
                result.lp_stats = {
                    **stats,
                    "fallback_reason": ("native_ac_input_limit_requires_highs" if native_ac_input_limit_kw is not None
                                        else "native_ac_output_limit_requires_highs"),
                    "native_ac_output_limit_w": native_ac_output_limit_w,
                }
                if native_ac_input_limit_w is not None:
                    result.lp_stats["native_ac_input_limit_w"] = native_ac_input_limit_w
                return result
            hold = self._solve_self_consumption_hold(
                n_steps, import_prices, export_prices, solar_forecast,
                load_forecast, current_soc, cost_function,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
                schedule_timestamps=schedule_timestamps,
                ev_plan=_without_unproven_smart_boost(ev_plan) if guard_smart_boost else ev_plan,
            )
            hold.lp_stats = stats
            return hold

        def _finish(result: OptimizerResult) -> OptimizerResult:
            result.solve_time_s = time.monotonic() - start_time
            result.modeled_backup_reserve = modeled_backup_reserve
            result.modeled_export_reserve_floor = modeled_export_reserve_floor
            result.modeled_export_reserve_floor_slots = (
                modeled_export_reserve_floor_slots
            )
            return result

        def _micro_export_slots(result: OptimizerResult) -> list[int]:
            if cost_neutral_plan is None:
                return []
            return self._cost_neutral_micro_export_slots(
                result.schedule, solar_forecast, load_forecast,
                cost_neutral_plan.day_ids,
            )

        def _finish_micro_exports(
            result: OptimizerResult,
            plan: CostNeutralPlan | None,
        ) -> OptimizerResult:
            result = self._finalize_cost_neutral_micro_exports(
                result, plan=plan, import_prices=import_prices,
                export_prices=export_prices, solar=solar_forecast,
                load=load_forecast, initial_soc=current_soc,
                block_battery_charge=block_battery_charge,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
            )
            # The export finalizer only reconciles when it changes an action.
            # Validate a joint greedy plan even when there were no tiny exports.
            if (
                result.solver_used == "greedy"
                and plan is not None
                and any(day is not None for day in plan.day_ids)
                and any(action.ev_charge_w > 0 for action in result.schedule.actions)
                and "ev_sources_reconciled_to_schedule" not in result.lp_stats
            ):
                result = self.reconcile_result_with_schedule(
                    result, result.schedule, import_prices=import_prices,
                    export_prices=export_prices, solar=solar_forecast,
                    load=load_forecast, initial_soc=current_soc,
                    cost_neutral_plan=plan, block_battery_charge=block_battery_charge,
                    export_bonus_prices=export_bonus_prices,
                    export_bonus_cap_kwh=export_bonus_cap_kwh,
                    import_bonus_prices=import_bonus_prices,
                    import_bonus_cap_kwh=import_bonus_cap_kwh,
                    _suppress_micro_exports=False,
                )
            if suppressed_export_slots:
                result.lp_stats["cost_neutral_micro_export_suppressed_slots"] = max(
                    len(suppressed_export_slots),
                    result.lp_stats.get("cost_neutral_micro_export_suppressed_slots", 0),
                )
            return result

        cycle = _SOLVER_CYCLE.get()
        if cycle is not None and self.terminal_weight == 0.3:
            # Preserve exact base-slot price validity through LP-to-greedy fallback.
            cycle["profit_max_refill_valid_slots"] = tuple(price_valid_slots)
        try:
            if HIGHS_AVAILABLE:
                try:
                    def _run_lp_once(
                        plan: CostNeutralPlan | None,
                        account_for_planned_imports: bool | dict[str, bool],
                    ) -> OptimizerResult:
                        legacy_cap = cost_neutral_earnings_cap
                        if (
                            plan is not None
                            and plan.current_day in plan.earnings_caps_by_day
                        ):
                            legacy_cap = plan.earnings_caps_by_day[
                                plan.current_day
                            ]
                        # Reject tiny export slots rather than raising their
                        # power. Re-solve under the existing physical and daily
                        # settlement constraints, with bounded extra work.
                        for micro_pass in range(4):
                            solve_raw = partial(self._solve_lp,
                                n_steps,
                                import_prices,
                                export_prices,
                                solar_forecast,
                                load_forecast,
                                current_soc,
                                cost_function,
                                acquisition_cost_kwh,
                                allow_battery_export,
                                block_battery_charge,
                                allow_grid_charge,
                                grid_charge_allowed,
                                export_bonus_prices,
                                export_bonus_cap_kwh,
                                import_bonus_prices,
                                import_bonus_cap_kwh,
                                schedule_timestamps,
                                priority_export_slots,
                                disable_idle,
                                legacy_cap,
                                cost_neutral_slots,
                                cost_neutral_forecast_import_cost,
                                cost_neutral_fixed_cost_allowance,
                                account_for_planned_imports,
                                plan,
                                profit_max_solar_export_slots,
                                manual_mode_slots,
                                manual_required_charge_kw,
                                manual_required_discharge_kw,
                                price_valid_slots=price_valid_slots,
                                negative_import_pv_slots=negative_import_pv_slots,
                                native_ac_output_limit_kw=native_ac_output_limit_kw,
                                native_ac_input_limit_kw=native_ac_input_limit_kw,
                            )

                            def solve(*, ev_plan):
                                plans = [ev_plan] if isinstance(ev_plan, EVChargePlan) else ev_plan or ()
                                price_plans = [p for p in plans if p.price_battery_priority_now]
                                if not price_plans or solar_forecast[0] <= load_forecast[0]:
                                    return solve_raw(ev_plan=ev_plan)

                                # Get the executable, projected battery target
                                # without current Price demand. Raw LP charge can
                                # be zero where native self-use absorbs all PV.
                                baseline = [replace(p, opportunity_power_kw=0.0,
                                    current_economic_solar=None, charge_now=False,
                                    price_battery_priority_now=False,
                                    max_power_kw=(0.0, *p.max_power_kw[1:]),
                                ) if p.price_battery_priority_now else p for p in plans]
                                reference = solve_raw(ev_plan=baseline)
                                if (highspy is None or not reference.feasible or reference.degraded
                                        or reference.solver_used != "highs"
                                        or reference.lp_stats.get("status") != int(highspy.HighsModelStatus.kOptimal)
                                        or not reference.lp_stats.get("mode_converged")
                                        or not reference.schedule.actions):
                                    return reference

                                def rendered_battery_pv_kw(result):
                                    ev_pv_kw = sum(shares['solar'][0] for shares in
                                                   result.ev_source_by_vehicle_w.values() if shares.get('solar')) / 1000
                                    curtailed = (result.solar_curtailment_w or [0.0])[0] / 1000
                                    return max(0.0, min(result.schedule.actions[0].battery_charge_w / 1000,
                                        solar_forecast[0] - load_forecast[0] - ev_pv_kw - curtailed))

                                floor = rendered_battery_pv_kw(reference)
                                price_token = _PRICE_BATTERY_PV_FLOOR_KW.set(floor)
                                try:
                                    candidate = solve_raw(ev_plan=ev_plan)
                                finally:
                                    _PRICE_BATTERY_PV_FLOOR_KW.reset(price_token)
                                if (not candidate.feasible or candidate.degraded or not candidate.schedule.actions
                                        or candidate.lp_stats.get("status") != int(highspy.HighsModelStatus.kOptimal)):
                                    return reference
                                modes = candidate.lp_stats.get('ev_current_economic_mode') or {}
                                price_draws = [p for p in price_plans if modes.get(p.vehicle_id) != 'solar'
                                    and (candidate.ev_charge_by_vehicle_w.get(p.vehicle_id) or [0.0])[0] > 1e-6]
                                if price_draws and rendered_battery_pv_kw(candidate) + .0002 < floor:
                                    return reference
                                if len(price_plans) == 1 and price_draws:
                                    price_plan = price_draws[0]
                                    profile = price_plan.vehicle_id
                                    economic_ids = candidate.lp_stats.get('ev_joint_economic_vehicles') or ()
                                    source = candidate.ev_source_by_vehicle_w.get(profile) or {}
                                    if (not price_plan.charge_now and price_plan.allow_grid[0]
                                            and profile in economic_ids and source.get('grid')
                                            and source['grid'][0] <= 1.0):
                                        # The proven optimum chose no paid energy. Do
                                        # not publish an executable all-PV Price load.
                                        # Any independently eligible Solar owner keeps
                                        # its own route; a genuine paired Solar winner
                                        # was excluded from price_draws above.
                                        series = dict(reference.ev_charge_by_vehicle_w)
                                        series.setdefault(profile, [0.0] * n_steps)
                                        return replace(reference, ev_charge_by_vehicle_w=series, lp_stats={
                                            **reference.lp_stats,
                                            'ev_joint_economic_vehicles': [profile],
                                            'ev_joint_economic_zero_vehicles': [profile],
                                            'ev_current_economic_mode': {profile: None},
                                        })
                                return candidate

                            reference = None
                            proven = False
                            if guard_smart_solar:
                                token = _SMART_SOLAR_GRID_REFERENCE.set(())
                                boost_token = _SMART_BOOST_REFERENCE.set(False) if guard_smart_boost else None
                                try:
                                    reference = solve(ev_plan=reference_ev_plan)
                                finally:
                                    if boost_token is not None:
                                        _SMART_BOOST_REFERENCE.reset(boost_token)
                                    _SMART_SOLAR_GRID_REFERENCE.reset(token)
                                credit = reference.lp_stats.pop("smart_solar_reference_grid_kw", None)
                                proven = (reference.feasible and not reference.degraded
                                    and reference.solver_used == "highs"
                                    and reference.lp_stats.get("status") == int(highspy.HighsModelStatus.kOptimal)
                                    and credit is not None and len(credit) == n_steps)
                                token = _SMART_SOLAR_GRID_REFERENCE.set(
                                    tuple(credit) if proven else (0.0,) * n_steps,
                                )
                            else:
                                token = None
                            try:
                                if guard_smart_boost:
                                    boost_token = _SMART_BOOST_REFERENCE.set(False)
                                    try:
                                        boost_reference = solve(ev_plan=ev_plan)
                                    finally:
                                        _SMART_BOOST_REFERENCE.reset(boost_token)
                                    boost_proven = (
                                        boost_reference.feasible and not boost_reference.degraded
                                        and boost_reference.solver_used == "highs"
                                        and boost_reference.lp_stats.get("status") == int(highspy.HighsModelStatus.kOptimal)
                                        and len(boost_reference.schedule.actions) == n_steps
                                        and len(boost_reference.grid_import_w) == n_steps
                                    )
                                    if boost_proven:
                                        boost_token = _SMART_BOOST_REFERENCE.set(boost_reference)
                                        try:
                                            result = solve(ev_plan=ev_plan)
                                        finally:
                                            _SMART_BOOST_REFERENCE.reset(boost_token)
                                        if not self._smart_boost_sources_remain_eligible(
                                            result, result.schedule, result.grid_import_w,
                                        ):
                                            result = replace(boost_reference, lp_stats={**boost_reference.lp_stats,
                                                "smart_boost_rejected_rendered_dispatch": True})
                                    else:
                                        # A failed reference never confers forecast authority;
                                        # keep its ordinary feasible routes, if any.
                                        result = boost_reference
                                    result.lp_stats["smart_boost_reference_proven"] = boost_proven
                                else:
                                    result = solve(ev_plan=ev_plan)
                            finally:
                                if token is not None:
                                    _SMART_SOLAR_GRID_REFERENCE.reset(token)
                            if result.lp_stats.get("smart_solar_projection_ineligible"):
                                # The already solved reference excludes the
                                # unproven starts, not the rest of site dispatch.
                                # It also grants no unproven Smart Boost.
                                if (reference is not None and proven
                                        and self._schedule_meets_effective_deadline(reference.schedule, reference.lp_stats)
                                        and self._verify_retained_deadline_plan(reference, solar_forecast, load_forecast)):
                                    result = reference
                                    result.lp_stats["smart_solar_used_projected_reference"] = True
                                else:
                                    return _native_fallback(result.lp_stats)
                            if guard_smart_solar:
                                result.lp_stats["smart_solar_grid_reference_proven"] = proven
                            if not self._greedy_fallback_allowed() and not result.feasible:
                                return result
                            small_slots = _micro_export_slots(result)
                            if not small_slots or micro_pass == 3:
                                break
                            suppressed_export_slots.update(small_slots)
                            for idx in small_slots:
                                allow_battery_export[idx] = False
                        result = _finish_micro_exports(result, plan)
                        # Check the rendered base-slot flow, not just the LP
                        # bounds: a native mode can reintroduce house import.
                        if self.max_grid_import_w == 0 and result.feasible and (
                            len(result.grid_import_w) != n_steps
                            or any(not math.isfinite(w) or w > 1e-3 for w in result.grid_import_w)
                        ):
                            return _native_fallback({
                                **result.lp_stats,
                                "fallback_reason": "projected_zero_import_limit_exceeded",
                            })
                        return result

                    seeded_plan = cost_neutral_plan
                    account_for_planned_imports: bool | dict[str, bool]
                    if seeded_plan is None:
                        account_for_planned_imports = False
                    else:
                        # Each settlement day stands alone. A clipped/negative
                        # day must use the bounded reconciliation path, while a
                        # later day with a valid positive allowance can still
                        # account for its own planned imports. Final-solar
                        # settlement uses the bounded path for every day: an
                        # optional grid top-up cannot fund a new export budget.
                        account_by_day = {
                            day: (
                                day not in seeded_plan.forecast_natural_export_earnings_by_day
                                and seeded_plan.earnings_caps_by_day.get(
                                    day,
                                    0.0,
                                )
                                > 1e-9
                                and seeded_plan.fixed_cost_allowances_by_day.get(
                                    day,
                                    0.0,
                                )
                                >= -1e-9
                            )
                            for day in seeded_plan.earnings_caps_by_day
                        }
                        account_values = set(account_by_day.values())
                        account_for_planned_imports = (
                            account_values.pop()
                            if len(account_values) == 1
                            else account_by_day
                        )
                    result = _run_lp_once(
                        seeded_plan,
                        account_for_planned_imports,
                    )
                    reconciliation_iterations = 0
                    all_days_account_for_imports = (
                        all(account_for_planned_imports.values())
                        if isinstance(account_for_planned_imports, dict)
                        else account_for_planned_imports
                    )
                    if (
                        seeded_plan is not None
                        and not all_days_account_for_imports
                        and (self._greedy_fallback_allowed() or result.feasible)
                    ):
                        # A clipped zero cap or negative fixed balance must
                        # first produce a safe static-cap plan. Required imports
                        # in that emitted plan may then reopen only the uncovered
                        # balance. Bounded static-cap re-solves avoid allowing
                        # arbitrary grid import to bootstrap discretionary export.
                        for _ in range(3):
                            raw_effective_caps = dict(
                                result.lp_stats.get(
                                    "cost_neutral_earnings_caps_by_day",
                                    {},
                                )
                                or {}
                            )
                            if (
                                not raw_effective_caps
                                and seeded_plan.current_day is not None
                                and "cost_neutral_earnings_cap"
                                in result.lp_stats
                            ):
                                raw_effective_caps[
                                    seeded_plan.current_day
                                ] = result.lp_stats[
                                    "cost_neutral_earnings_cap"
                                ]
                            effective_caps = {
                                str(day): max(0.0, float(value))
                                for day, value in {
                                    **seeded_plan.earnings_caps_by_day,
                                    **raw_effective_caps,
                                }.items()
                            }
                            # Final-solar budgets reopen only for imports in
                            # the emitted plan. Do not let the LP buy power to
                            # manufacture a larger discretionary-export budget.
                            settled_imports = dict(
                                seeded_plan.forecast_import_costs_by_day
                            )
                            bonus_import_kw = self._allocate_capped_bonus(
                                [value / 1000.0 for value in result.grid_import_w],
                                import_bonus_prices or [0.0] * n_steps,
                                import_bonus_cap_kwh,
                                self._quota_import_group_ids,
                                self._quota_import_caps_by_group,
                            )
                            for day in seeded_plan.forecast_natural_export_earnings_by_day:
                                settled_imports[day] = sum(
                                    (
                                        (seeded_plan.settlement_import_prices or import_prices)[idx]
                                        * value / 1000.0
                                        - (import_bonus_prices[idx] if import_bonus_prices else 0.0)
                                        * bonus_import_kw[idx]
                                    ) * self.dt_hours
                                    for idx, value in enumerate(result.grid_import_w)
                                    if seeded_plan.day_ids[idx] == day
                                )
                            imports_changed = any(
                                settled_imports[day]
                                > seeded_plan.forecast_import_costs_by_day.get(day, 0.0) + 0.005
                                for day in seeded_plan.forecast_natural_export_earnings_by_day
                            )
                            changed = imports_changed or any(
                                day not in seeded_plan.forecast_natural_export_earnings_by_day
                                and effective_caps.get(day, 0.0)
                                > seeded_plan.earnings_caps_by_day.get(day, 0.0)
                                + 0.005
                                for day in seeded_plan.earnings_caps_by_day
                            )
                            if not changed:
                                break
                            seeded_plan = replace(
                                seeded_plan,
                                earnings_caps_by_day=effective_caps,
                                forecast_import_costs_by_day=settled_imports,
                            )
                            reconciled = _run_lp_once(
                                seeded_plan,
                                account_for_planned_imports,
                            )
                            reconciliation_iterations += 1
                            if not self._greedy_fallback_allowed() and (
                                not reconciled.feasible or reconciled.degraded or reconciled.solver_used != "highs"
                            ):
                                failure = reconciled.lp_stats
                                result.lp_stats.update(
                                    cost_neutral_reconciliation_failure_status=failure.get("status"),
                                    cost_neutral_reconciliation_failure_reason=failure.get("fallback_reason"),
                                )
                                _LOGGER.warning(
                                    "Cost Neutral reconciliation failed (%s); keeping the executable plan",
                                    failure.get("message") or failure.get("fallback_reason"),
                                )
                                break
                            result = reconciled
                    if cost_neutral_plan is not None:
                        baseline_caps = {
                            day: round(cap, 6)
                            for day, cap in (
                                cost_neutral_plan.earnings_caps_by_day.items()
                            )
                        }
                        result.lp_stats[
                            "cost_neutral_baseline_earnings_caps_by_day"
                        ] = baseline_caps
                        current_day = cost_neutral_plan.current_day
                        if current_day in baseline_caps:
                            result.lp_stats[
                                "cost_neutral_baseline_earnings_cap"
                            ] = baseline_caps[current_day]
                        result.lp_stats[
                            "cost_neutral_reconciliation_iterations"
                        ] = reconciliation_iterations
                    if (
                        not self._greedy_fallback_allowed()
                        and (not result.feasible or result.solver_used != "highs")
                        and not result.degraded
                    ):
                        result = _native_fallback(result.lp_stats)
                    return _finish(result)
                except OptimizerPlanSuperseded:
                    raise
                except Exception as e:
                    _LOGGER.error("Battery optimizer solver failed: %s", e)
                    fallback_details = {
                        "fallback_reason": "lp_exception",
                        "error": type(e).__name__,
                        "message": str(e),
                    }

            if (not self._greedy_fallback_allowed() or native_ac_output_limit_kw is not None
                or native_ac_input_limit_kw is not None):
                return _finish(_native_fallback(fallback_details))

            result = self._solve_greedy(
                n_steps,
                import_prices,
                export_prices,
                solar_forecast,
                load_forecast,
                current_soc,
                cost_function,
                acquisition_cost_kwh,
                allow_battery_export,
                block_battery_charge,
                allow_grid_charge,
                grid_charge_allowed,
                export_bonus_prices,
                export_bonus_cap_kwh,
                import_bonus_prices,
                import_bonus_cap_kwh,
                schedule_timestamps,
                priority_export_slots,
                disable_idle,
                cost_neutral_earnings_cap,
                cost_neutral_slots,
                cost_neutral_forecast_import_cost,
                cost_neutral_fixed_cost_allowance,
                cost_neutral_plan,
                profit_max_solar_export_slots,
                manual_mode_slots,
                manual_required_charge_kw,
                manual_required_discharge_kw,
                _without_unproven_smart_boost(reference_ev_plan) if guard_smart_boost else reference_ev_plan,
            )
            result.lp_stats.update(fallback_details)
            result = _finish_micro_exports(result, cost_neutral_plan)
            return _finish(result)
        finally:
            if export_reserve_floor is not None:
                self.export_reserve_floor = previous_export_floor
                self.export_reserve_floor_slots = previous_export_floor_slots
            self._active_grid_export_limits_w = previous_grid_export_limits
            self._prevent_simultaneous_grid_flow = previous_direction_guard

    def _align_forecasts(
        self,
        import_prices: list[float],
        export_prices: list[float],
        solar_forecast: list[float],
        load_forecast: list[float],
    ) -> int:
        """Determine the number of time steps from available data."""
        lengths = [
            len(arr)
            for arr in [import_prices, export_prices, solar_forecast, load_forecast]
            if arr
        ]
        if not lengths:
            return 0

        max_steps = int(self.horizon_hours * 60 / self.interval_minutes)
        return min(max(lengths), max_steps)

    def _pad_array(
        self, arr: list[float] | None, target_len: int, default: float
    ) -> list[float]:
        """Pad or truncate array to target length."""
        if not arr:
            return [default] * target_len
        if len(arr) >= target_len:
            return arr[:target_len]
        # Pad with the caller-supplied default
        return arr + [default] * (target_len - len(arr))

    def _normalize_battery_export_flags(
        self,
        allow_battery_export: bool | list[bool],
        target_len: int,
    ) -> list[bool]:
        """Normalize battery export permission into one flag per time step."""
        if isinstance(allow_battery_export, bool):
            return [allow_battery_export] * target_len

        flags = [bool(v) for v in allow_battery_export[:target_len]]
        if len(flags) < target_len:
            flags.extend([False] * (target_len - len(flags)))
        return flags

    def _normalize_battery_charge_blocks(
        self,
        block_battery_charge: bool | list[bool],
        target_len: int,
    ) -> list[bool]:
        """Normalize battery-charge blocking into one flag per time step."""
        if isinstance(block_battery_charge, bool):
            return [block_battery_charge] * target_len

        flags = [bool(v) for v in block_battery_charge[:target_len]]
        if len(flags) < target_len:
            flags.extend([False] * (target_len - len(flags)))
        return flags

    def _normalize_grid_charge_allowed(
        self,
        grid_charge_allowed: bool | list[bool] | None,
        target_len: int,
    ) -> list[bool]:
        """Normalize grid-charge permission into one flag per time step."""
        if grid_charge_allowed is None:
            return [True] * target_len
        if isinstance(grid_charge_allowed, bool):
            return [grid_charge_allowed] * target_len

        flags = [bool(v) for v in grid_charge_allowed[:target_len]]
        if len(flags) < target_len:
            flags.extend([True] * (target_len - len(flags)))
        return flags

    @staticmethod
    def _normalize_manual_control(
        manual_control: dict[str, Any] | None,
        target_len: int,
    ) -> tuple[list[str | None], list[float], list[float]]:
        """Normalize fixed external-control slots for the LP formulation."""
        payload = manual_control if isinstance(manual_control, dict) else {}
        raw_modes = payload.get("mode_slots")
        raw_charge = payload.get("required_charge_kw")
        raw_discharge = payload.get("required_discharge_kw")
        raw_modes = raw_modes if isinstance(raw_modes, list) else []
        raw_charge = raw_charge if isinstance(raw_charge, list) else []
        raw_discharge = raw_discharge if isinstance(raw_discharge, list) else []
        valid_modes = {"charge", "export", "idle", "self_use"}
        modes: list[str | None] = []
        charge: list[float] = []
        discharge: list[float] = []
        for idx in range(target_len):
            mode = raw_modes[idx] if idx < len(raw_modes) else None
            mode = mode if mode in valid_modes else None
            modes.append(mode)
            for raw_values, target in (
                (raw_charge, charge),
                (raw_discharge, discharge),
            ):
                try:
                    value = float(raw_values[idx]) if idx < len(raw_values) else 0.0
                except (TypeError, ValueError, OverflowError):
                    value = 0.0
                target.append(value if math.isfinite(value) and value > 0 else 0.0)
        return modes, charge, discharge

    def _normalize_cost_neutral_slots(
        self,
        values: bool | list[bool] | None,
        target_len: int,
    ) -> list[bool]:
        """Normalize the current-local-day mask used by Cost Neutral."""
        if values is None:
            return [False] * target_len
        if isinstance(values, bool):
            return [values] * target_len
        flags = [bool(value) for value in values[:target_len]]
        if len(flags) < target_len:
            flags.extend([False] * (target_len - len(flags)))
        return flags

    def _normalize_grid_export_limits(
        self,
        values: list[float | None] | None,
        target_len: int,
    ) -> list[float | None] | None:
        if values is None:
            return None
        normalized: list[float | None] = []
        scalar = self.max_grid_export_w
        for value in values[:target_len]:
            try:
                parsed = float(value) if value is not None else None
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None:
                parsed = max(0.0, parsed)
                if scalar is not None:
                    parsed = min(parsed, scalar)
            else:
                parsed = scalar
            normalized.append(parsed)
        while len(normalized) < target_len:
            normalized.append(scalar)
        return normalized

    def _grid_export_limit_kw_for_range(
        self,
        start: int,
        end: int,
        *,
        default_kw: float | None = None,
    ) -> float | None:
        limits = getattr(self, "_active_grid_export_limits_w", None)
        if limits is None:
            limits = getattr(self, "_last_grid_export_limits_w", None)
        active: list[float] = []
        if limits:
            active = [
                max(0.0, float(value)) / 1000.0
                for value in limits[max(0, start):max(0, end)]
                if value is not None
            ]
        if active:
            limit = min(active)
        elif self.max_grid_export_w is not None:
            limit = max(0.0, self.max_grid_export_w / 1000.0)
        else:
            limit = default_kw
        return limit

    def _project_manual_discharge_at_site_limit(
        self,
        modes: list[str | None],
        required_discharge_kw: list[float],
        manual_control: dict[str, Any] | None,
        solar: list[float],
        load: list[float],
        current_soc: float,
        native_ac_output_limit_kw: float | None,
    ) -> list[float]:
        """Fit manual discharge to the site's limits before pinning either solver."""
        if "export" not in modes:
            return required_discharge_kw
        payload = manual_control if isinstance(manual_control, dict) else {}
        try:
            command_kw = float(payload.get("command_discharge_kw") or 0.0)
        except (TypeError, ValueError, OverflowError):
            command_kw = 0.0
        reproject = math.isfinite(command_kw) and command_kw > 0 and self.capacity_kwh > 0
        available_kwh = (
            max(0.0, current_soc - self._natural_self_consumption_floor(current_soc))
            * self.capacity_kwh * self.efficiency
        )
        projected = list(required_discharge_kw)
        for idx, mode in enumerate(modes):
            if mode != "export":
                continue
            discharge_kw = min(
                self.max_discharge_kw, command_kw if reproject else projected[idx],
            )
            net_load_kw = load[idx] - solar[idx]
            site_limit_kw = self._grid_export_limit_kw_for_range(idx, idx + 1)
            if site_limit_kw is not None:
                # PV uses the export headroom first; discharge must not displace it.
                discharge_kw = min(discharge_kw, max(0.0, site_limit_kw + net_load_kw))
            if self.max_battery_export_kw is not None:
                discharge_kw = min(
                    discharge_kw, self.max_battery_export_kw + max(0.0, net_load_kw),
                )
            if native_ac_output_limit_kw is not None:
                discharge_kw = min(
                    discharge_kw, max(0.0, native_ac_output_limit_kw - solar[idx]),
                )
            if reproject:
                discharge_kw = min(discharge_kw, available_kwh / self.dt_hours)
                available_kwh = max(0.0, available_kwh - discharge_kw * self.dt_hours)
            projected[idx] = discharge_kw
        return projected

    def _normalize_priority_export_slots(
        self,
        priority_export_slots: bool | list[bool] | None,
        allow_battery_export: list[bool],
        target_len: int,
        enabled: bool,
        import_prices: list[float],
        export_prices: list[float],
        grid_charge_allowed: list[bool],
    ) -> list[bool]:
        """Return export-priority slots that should prefer surplus export."""
        if not enabled:
            return [False] * target_len

        if priority_export_slots is None:
            raw = list(allow_battery_export[:target_len])
        elif isinstance(priority_export_slots, bool):
            raw = [priority_export_slots] * target_len
        else:
            raw = [bool(v) for v in priority_export_slots[:target_len]]
            if len(raw) < target_len:
                raw.extend([False] * (target_len - len(raw)))

        flags: list[bool] = []
        round_trip_eff = self.economic_round_trip_efficiency
        for idx in range(target_len):
            if not raw[idx] or not allow_battery_export[idx]:
                flags.append(False)
                continue
            try:
                export_price = float(export_prices[idx] or 0.0)
                import_price = float(import_prices[idx] or 0.0)
            except (TypeError, ValueError):
                flags.append(False)
                continue
            if export_price <= 0.001:
                flags.append(False)
                continue
            # If this slot is already cheap enough to refill the battery after
            # efficiency losses, leave it available for charging. Priority
            # export is for high-price sell windows where the excess can be
            # replenished later, not for cheap import windows.
            if grid_charge_allowed[idx] and import_price <= export_price * round_trip_eff:
                flags.append(False)
                continue
            flags.append(True)
        return flags

    def _priority_export_reserve_floor_slots(
        self,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        priority_export_slots: list[bool],
        block_battery_charge: list[bool],
        allow_grid_charge: bool,
        grid_charge_allowed: list[bool],
        import_bonus_prices: list[float] | None = None,
    ) -> list[float] | None:
        """Build per-slot export floors that bridge home load to next recharge."""
        if not any(priority_export_slots):
            return None
        if self.capacity_kwh <= 0:
            return None

        n = len(priority_export_slots)
        import_bonus_prices = import_bonus_prices or [0.0] * n
        floors = [0.0] * n
        base_floor = max(
            0.0,
            min(1.0, self.backup_reserve),
            min(1.0, self.hardware_reserve),
        )
        round_trip_eff = self.economic_round_trip_efficiency
        threshold_kw = ACTION_THRESHOLD_W / 1000.0
        idx = 0

        def _forecast_kw(values: list[float], pos: int) -> float:
            if pos >= len(values):
                return 0.0
            try:
                return max(0.0, float(values[pos] or 0.0))
            except (TypeError, ValueError):
                return 0.0

        while idx < n:
            if not priority_export_slots[idx]:
                idx += 1
                continue

            start = idx
            while idx < n and priority_export_slots[idx]:
                idx += 1
            end = idx
            reference_export = max(
                max(0.0, float(price or 0.0))
                for price in export_prices[start:end]
            )
            cheap_recharge_price = reference_export * round_trip_eff
            bridge_kwh = 0.0

            for scan_idx in range(end, n):
                solar_kw = _forecast_kw(solar, scan_idx)
                load_kw = _forecast_kw(load, scan_idx)
                if solar_kw - load_kw > threshold_kw:
                    break
                effective_import_price = import_prices[scan_idx] - (
                    import_bonus_prices[scan_idx]
                    if scan_idx < len(import_bonus_prices)
                    else 0.0
                )
                if (
                    allow_grid_charge
                    and scan_idx < len(grid_charge_allowed)
                    and grid_charge_allowed[scan_idx]
                    and not block_battery_charge[scan_idx]
                    and effective_import_price <= cheap_recharge_price
                    and self._charge_limit_kw(load_kw, solar_kw, True) > threshold_kw
                ):
                    break
                bridge_kwh += max(0.0, load_kw - solar_kw) * self.dt_hours

            bridge_soc = bridge_kwh / max(self.capacity_kwh * self.efficiency, 0.001)
            floor = max(base_floor, min(1.0, base_floor + bridge_soc))
            for floor_idx in range(start, end):
                floors[floor_idx] = floor

        return floors if any(value > 0 for value in floors) else None

    @staticmethod
    def _merge_export_reserve_floor(
        explicit_floor: float | list[float] | None,
        priority_floor: list[float] | None,
        target_len: int,
    ) -> float | list[float] | None:
        """Merge user/auto export floors with priority-export bridge floors."""
        if priority_floor is None:
            return explicit_floor
        if explicit_floor is None:
            return priority_floor

        if isinstance(explicit_floor, list):
            explicit = [
                max(0.0, min(1.0, float(value or 0.0)))
                for value in explicit_floor[:target_len]
            ]
            if len(explicit) < target_len:
                explicit.extend([0.0] * (target_len - len(explicit)))
        else:
            explicit_value = max(0.0, min(1.0, float(explicit_floor or 0.0)))
            explicit = [explicit_value] * target_len
        return [
            max(explicit[idx], priority_floor[idx] if idx < len(priority_floor) else 0.0)
            for idx in range(target_len)
        ]

    def _has_future_self_consumption_value(
        self,
        t: int,
        n: int,
        import_prices: list[float],
        solar: list[float],
        load: list[float],
    ) -> bool:
        """Return True when charging now can avoid later higher-price load."""
        return any(
            import_prices[i] > import_prices[t] + 0.001
            and max(0.0, load[i] - solar[i]) > 0.05
            for i in range(t + 1, n)
        )

    def _future_self_consumption_values(
        self,
        n: int,
        import_prices: list[float],
        solar: list[float],
        load: list[float],
        *,
        price_valid_slots: list[bool] | None = None,
    ) -> list[bool]:
        """Precompute whether each period has later higher-price net load.

        Synthetic LP tail prices must not create future value or make a
        synthetic export-profitable period pin solar charging.
        """
        price_valid_slots = price_valid_slots or [True] * n
        future_values = [False] * n
        best_future_price = float("-inf")

        for t in range(n - 1, -1, -1):
            future_values[t] = (
                price_valid_slots[t]
                and best_future_price > import_prices[t] + 0.001
            )
            if (
                price_valid_slots[t]
                and max(0.0, load[t] - solar[t]) > 0.05
            ):
                best_future_price = max(best_future_price, import_prices[t])

        return future_values

    def _future_self_consumption_reservations(
        self,
        n: int,
        import_prices: list[float],
        solar: list[float],
        load: list[float],
        dt_hours: float | list[float],
        *,
        block_battery_charge: list[bool] | None = None,
        mode_slots: list[str | None] | None = None,
        export_values: list[float] | None = None,
    ) -> list[float]:
        """Return stored kWh needed for later, higher-value household load.

        The old guard reduced this question to a boolean and therefore blocked
        every generic export whenever even a small amount of later load had a
        higher import price.  This energy model reserves only the forecast kWh
        that cannot be replenished beforehand by forecast solar. Grid charging
        is deliberately not credited here: generic export may spend existing
        stored surplus, but this guard must not create a charge-then-export loop.

        This guard only ever gates a battery *export* at period ``t``, so the
        value being given up by holding a kWh back is that period's feed-in
        value, not the import price the site is not paying while discharging.
        Later load is therefore only worth reserving for when its import price
        beats both the export value and the local import price.
        """
        if n <= 0:
            return []

        durations = (
            [max(0.0, float(dt_hours))] * n
            if isinstance(dt_hours, (int, float))
            else [max(0.0, float(value)) for value in dt_hours[:n]]
        )
        if len(durations) < n:
            durations.extend([self.dt_hours] * (n - len(durations)))
        block_battery_charge = block_battery_charge or [False] * n
        mode_slots = mode_slots or [None] * n
        export_value_slots = [
            float(export_values[idx]) if export_values and idx < len(export_values)
            else 0.0
            for idx in range(n)
        ]

        reservations = [0.0] * n
        eff = max(self.efficiency, 1e-9)
        cap = max(0.0, self.capacity_kwh)
        for t in range(n):
            required_stored_kwh = 0.0
            threshold_price = (
                max(import_prices[t], export_value_slots[t]) + 0.001
            )
            for idx in range(n - 1, t, -1):
                duration = durations[idx]
                net_load_kw = max(0.0, load[idx] - solar[idx])
                if import_prices[idx] > threshold_price and net_load_kw > 0.05:
                    required_stored_kwh += net_load_kw * duration / eff

                if not block_battery_charge[idx] and mode_slots[idx] not in (
                    "export",
                    "idle",
                ):
                    solar_surplus_kw = max(0.0, solar[idx] - load[idx])
                    solar_charge_kw = min(
                        solar_surplus_kw,
                        self._charge_limit_kw(load[idx], solar[idx], False),
                    )
                    required_stored_kwh -= solar_charge_kw * eff * duration

                required_stored_kwh = max(
                    0.0,
                    min(cap, required_stored_kwh),
                )
            reservations[t] = required_stored_kwh

        return reservations

    def _initial_solar_export_budget(
        self,
        eligible: list[bool],
        home_kwh: list[float],
        *,
        allow_grid_charge: bool,
        has_ev_plan: bool,
    ) -> tuple[set[int], float]:
        """Conservatively fund the active export run from measured solar.

        Restrict opening inventory to the leading uninterrupted priority run:
        it cannot survive an intervening charge/override and be spent again.
        Reserve its household demand first, and apply both conversion losses
        to the measured charge-origin ledger as for in-horizon solar charging.
        EV source allocation retains its existing policy.
        """
        if allow_grid_charge or has_ev_plan:
            return set(), 0.0
        slots: set[int] = set()
        for t, allowed in enumerate(eligible):
            if not allowed:
                break
            slots.add(t)
        output_kwh = max(
            0.0,
            getattr(self, "_initial_solar_energy_kwh", 0.0) * self.efficiency**2
            - sum(home_kwh[t] for t in slots),
        )
        return (slots, output_kwh) if output_kwh > 1e-9 else (set(), 0.0)

    @staticmethod
    def _effective_export_acquisition_costs(
        n: int,
        import_prices: list[float],
        block_battery_charge: list[bool],
        allow_grid_charge: bool,
        acquisition_cost_kwh: float,
        grid_charge_allowed: list[bool] | None = None,
    ) -> list[float]:
        """Return the best known acquisition cost available before each slot."""
        if acquisition_cost_kwh <= 0:
            return [0.0] * n

        costs: list[float] = []
        cheapest_prior_charge: float | None = None
        grid_charge_allowed = grid_charge_allowed or [True] * n
        for t in range(n):
            effective_cost = acquisition_cost_kwh
            if cheapest_prior_charge is not None:
                effective_cost = min(effective_cost, cheapest_prior_charge)
            costs.append(effective_cost)

            if (
                allow_grid_charge
                and not block_battery_charge[t]
                and grid_charge_allowed[t]
            ):
                try:
                    import_price = float(import_prices[t] or 0.0)
                except (TypeError, ValueError):
                    continue
                if cheapest_prior_charge is None:
                    cheapest_prior_charge = import_price
                else:
                    cheapest_prior_charge = min(cheapest_prior_charge, import_price)

        return costs

    def _is_export_profitable(
        self,
        export_price: float,
        import_price: float,
        acquisition_cost_kwh: float,
        effective_acquisition_cost_kwh: float,
    ) -> bool:
        """Return True when a slot can intentionally export battery energy."""
        if export_price <= 0.001:
            return False

        if export_price > import_price:
            return (
                acquisition_cost_kwh <= 0
                or export_price >= effective_acquisition_cost_kwh
            )

        # Some tariffs fill the battery cheaply before a lower-FIT export
        # window. The current import price is still relevant to self-consumption,
        # but it should not completely block exporting energy that was acquired
        # below the export rate.
        return (
            (
                acquisition_cost_kwh > 0
                or (
                    acquisition_cost_kwh <= 0
                    and getattr(self, "_acquisition_cost_known_zero", False)
                )
            )
            and export_price >= effective_acquisition_cost_kwh
        )

    def _build_lp_periods(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        allow_battery_export: list[bool],
        block_battery_charge: list[bool],
        grid_charge_allowed: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        import_bonus_prices: list[float] | None = None,
        priority_export_slots: list[bool] | None = None,
        mode_slots: list[str | None] | None = None,
        required_self_use_kw: list[float] | None = None,
        manual_control_slots: list[str | None] | None = None,
        required_charge_kw: list[float] | None = None,
        required_discharge_kw: list[float] | None = None,
        cost_neutral_slots: list[bool] | None = None,
        cost_neutral_day_ids: list[str | None] | None = None,
        ev_plan: EVChargePlan | list[EVChargePlan] | None = None,
        refine_smart_slots: bool = False,
        cost_neutral_current_day: str | None = None,
    ) -> list[_LpPeriod]:
        """Aggregate base 5-minute slots into internal LP periods."""
        near_slots = int(LP_NEAR_HORIZON_HOURS * 60 / self.interval_minutes)
        mid_slots = int(LP_MID_HORIZON_HOURS * 60 / self.interval_minutes)
        mid_width = max(1, int(LP_MID_PERIOD_MINUTES / self.interval_minutes))
        far_width = max(1, int(LP_FAR_PERIOD_MINUTES / self.interval_minutes))
        bonus_prices = export_bonus_prices or [0.0] * n
        import_bonus = import_bonus_prices or [0.0] * n
        grid_charge_allowed = grid_charge_allowed or [True] * n
        priority_export_slots = priority_export_slots or [False] * n
        mode_slots = mode_slots or [None] * n
        required_self_use_kw = required_self_use_kw or [0.0] * n
        manual_control_slots = manual_control_slots or [None] * n
        required_charge_kw = required_charge_kw or [0.0] * n
        required_discharge_kw = required_discharge_kw or [0.0] * n
        cost_neutral_slots = cost_neutral_slots or [False] * n
        cost_neutral_day_ids = cost_neutral_day_ids or [None] * n
        # The final EV source ledger covers the whole joint schedule once
        # Cost Neutral is active, even if some days use a different goal.
        exact_ev_sources = any(cost_neutral_slots)
        ev_plans = (
            list(ev_plan)
            if isinstance(ev_plan, (list, tuple))
            else ([ev_plan] if ev_plan is not None else [])
        )

        ev_plans += [plan.smart_overlap for plan in ev_plans if plan.smart_overlap is not None]

        def _ev_signature(slot: int) -> tuple:
            return tuple(
                (
                    round(plan.max_power_kw[slot], 6),
                    plan.allow_grid[slot],
                    plan.allow_solar[slot],
                    plan.allow_battery[slot],
                    round(plan.min_start_soc[slot], 6),
                    round(plan.battery_floor_soc[slot], 6),
                    plan.stop_at_battery_floor[slot],
                    plan.preserve_home_battery[slot],
                    plan.limit_grid_import[slot],
                    plan.allow_min_start_solar_exception[slot],
                    round(plan.solar_battery_reserve_kw[slot], 6),
                    round(plan.solar_household_buffer_kw[slot], 6),
                    plan.window_source[slot],
                    bool(plan.opportunistic_slots and plan.opportunistic_slots[slot]),
                    bool(plan.solar_fallback_slots and plan.solar_fallback_slots[slot]),
                    bool(plan.smart_optimizer_only_slots and plan.smart_optimizer_only_slots[slot]),
                    round(plan.smart_solar_preference_per_kwh[slot], 6)
                    if plan.smart_solar_preference_per_kwh else 0.0,
                )
                for plan in ev_plans
            )
        periods: list[_LpPeriod] = []
        idx = 0

        while idx < n:
            # Settle today's executable actions at base resolution. Future
            # days will be re-planned before execution; the existing split
            # logic still preserves quota, permission and deadline boundaries.
            if manual_control_slots[idx] == "export":
                # Fixed discharge and available export headroom are per-slot.
                width = 1
            elif cost_neutral_slots[idx] and (
                cost_neutral_current_day is None
                or cost_neutral_day_ids[idx] == cost_neutral_current_day
            ):
                width = 1
            elif idx < near_slots:
                width = 1
            elif idx < mid_slots:
                width = min(mid_width, mid_slots - idx)
            else:
                width = far_width

            end = min(n, idx + width)
            end = self._split_lp_period_end(
                idx,
                end,
                import_prices,
                export_prices,
                solar,
                load,
                allow_battery_export,
                block_battery_charge,
                grid_charge_allowed,
                bonus_prices,
                import_bonus,
                priority_export_slots,
                mode_slots,
                required_self_use_kw,
                manual_control_slots,
                required_charge_kw,
                required_discharge_kw,
                cost_neutral_slots,
                cost_neutral_day_ids,
            )

            # Source permissions, battery floors and charger on/off state are
            # exact execution policies, not values that can be averaged over a
            # coarse far-horizon period. Keep every policy transition on an LP
            # boundary; the public schedule remains at the base interval.
            if ev_plans and end > idx + 1:
                # A Smart completion exception can only be measured in
                # actual control intervals, not an entire coarse block.
                if refine_smart_slots and any(
                    plan.energy_needed_kwh > 1e-6 and plan.min_power_kw > 1e-6
                    and plan.max_power_kw[idx] > 1e-6
                    and not (plan.opportunistic_slots and plan.opportunistic_slots[idx])
                    for plan in ev_plans
                ):
                    end = idx + 1
                if any(idx < len(plan.price_soc_gate) and plan.price_soc_gate[idx]
                       for plan in ev_plans):
                    end = idx + 1
                end = min((slot + 1 for plan in ev_plans if plan.opportunistic_slots
                           for slot, _ in plan.staged_requirements if idx <= slot < end), default=end)
                # In Cost Neutral, averaged household discharge can spill into
                # the EV's draw when the base slot has less net house load.
                # Preserve that source boundary in the solve, rather than
                # changing the emitted flow or adding a hold after the solve.
                exact_house_deficit = end > idx + 1 and exact_ev_sources and any(
                    plan.max_power_kw[idx] > 1e-6 and plan.allow_grid[idx]
                    and (not plan.allow_battery[idx] or plan.preserve_home_battery[idx]
                         or plan.battery_floor_soc[idx] > 0
                         or plan.allow_min_start_solar_exception[idx]
                         or (plan.solar_fallback_slots and plan.solar_fallback_slots[idx]))
                    for plan in ev_plans
                )
                min_house_deficit = max_house_deficit = max(0., load[idx] - solar[idx])
                first_ev_signature = _ev_signature(idx)
                for candidate in range(idx + 1, end):
                    if exact_house_deficit:
                        deficit = max(0., load[candidate] - solar[candidate])
                        min_house_deficit = min(min_house_deficit, deficit)
                        max_house_deficit = max(max_house_deficit, deficit)
                        if max_house_deficit - min_house_deficit > EV_SOURCE_ROUNDING_TOLERANCE_KW:
                            end = candidate
                            break
                    if (_ev_signature(candidate) != first_ev_signature or any(
                        candidate < len(plan.price_soc_gate) and plan.price_soc_gate[candidate]
                        for plan in ev_plans
                    )):
                        end = candidate
                        break

            # Keep the pre-window SOC deadline on an exact internal boundary.
            if self.pre_window_slot is not None and idx < self.pre_window_slot < end:
                end = self.pre_window_slot

            periods.append(
                _LpPeriod(
                    start=idx,
                    end=end,
                    import_price=sum(import_prices[idx:end]) / (end - idx),
                    export_price=sum(export_prices[idx:end]) / (end - idx),
                    export_bonus_price=sum(bonus_prices[idx:end]) / (end - idx),
                    import_bonus_price=sum(import_bonus[idx:end]) / (end - idx),
                    solar_kw=sum(solar[idx:end]) / (end - idx),
                    load_kw=sum(load[idx:end]) / (end - idx),
                    allow_battery_export=allow_battery_export[idx],
                    block_battery_charge=block_battery_charge[idx],
                    grid_charge_allowed=all(grid_charge_allowed[idx:end]),
                    priority_export=priority_export_slots[idx],
                    cost_neutral=cost_neutral_slots[idx],
                    cost_neutral_day=cost_neutral_day_ids[idx],
                    mode=mode_slots[idx],
                    required_self_use_kw=(
                        sum(required_self_use_kw[idx:end]) / (end - idx)
                    ),
                    manual_control=manual_control_slots[idx] is not None,
                    required_charge_kw=(
                        sum(required_charge_kw[idx:end]) / (end - idx)
                    ),
                    required_discharge_kw=(
                        sum(required_discharge_kw[idx:end]) / (end - idx)
                    ),
                )
            )
            idx = end

        return periods

    def _split_lp_period_end(
        self,
        start: int,
        proposed_end: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        allow_battery_export: list[bool],
        block_battery_charge: list[bool],
        grid_charge_allowed: list[bool],
        export_bonus_prices: list[float],
        import_bonus_prices: list[float],
        priority_export_slots: list[bool],
        mode_slots: list[str | None],
        required_self_use_kw: list[float],
        manual_control_slots: list[str | None],
        required_charge_kw: list[float],
        required_discharge_kw: list[float],
        cost_neutral_slots: list[bool],
        cost_neutral_day_ids: list[str | None],
    ) -> int:
        """Shorten a coarse period when correctness-sensitive inputs change."""
        if proposed_end <= start + 1:
            return proposed_end

        first_allow = allow_battery_export[start]
        first_block = block_battery_charge[start]
        first_grid_charge_allowed = grid_charge_allowed[start]
        first_priority_export = priority_export_slots[start]
        first_cost_neutral = cost_neutral_slots[start]
        first_cost_neutral_day = cost_neutral_day_ids[start]
        first_mode = mode_slots[start]
        first_manual_control = manual_control_slots[start]
        import_group_ids = self._quota_import_group_ids or []
        export_group_ids = self._quota_export_group_ids or []
        first_import_group = (
            import_group_ids[start] if start < len(import_group_ids) else None
        )
        first_export_group = (
            export_group_ids[start] if start < len(export_group_ids) else None
        )
        min_required_self_use = max_required_self_use = required_self_use_kw[start]
        min_required_charge = max_required_charge = required_charge_kw[start]
        min_required_discharge = max_required_discharge = required_discharge_kw[start]
        first_import_free = import_prices[start] <= 0.001
        first_export_free = export_prices[start] <= 0.001
        first_bonus_free = export_bonus_prices[start] <= 0.001
        first_import_bonus_free = import_bonus_prices[start] <= 0.001
        min_import = max_import = import_prices[start]
        min_export = max_export = export_prices[start]
        min_bonus = max_bonus = export_bonus_prices[start]
        min_import_bonus = max_import_bonus = import_bonus_prices[start]
        first_net_load = load[start] - solar[start]
        first_surplus = max(0.0, solar[start] - load[start])
        first_net_load_positive = first_net_load > LP_POWER_SPLIT_THRESHOLD_KW
        first_surplus_positive = first_surplus > LP_POWER_SPLIT_THRESHOLD_KW
        min_net_load = max_net_load = first_net_load
        min_surplus = max_surplus = first_surplus

        for idx in range(start + 1, proposed_end):
            if (
                cost_neutral_slots[idx] != first_cost_neutral
                or cost_neutral_day_ids[idx] != first_cost_neutral_day
            ):
                return idx
            min_import = min(min_import, import_prices[idx])
            max_import = max(max_import, import_prices[idx])
            min_export = min(min_export, export_prices[idx])
            max_export = max(max_export, export_prices[idx])
            min_bonus = min(min_bonus, export_bonus_prices[idx])
            max_bonus = max(max_bonus, export_bonus_prices[idx])
            min_import_bonus = min(min_import_bonus, import_bonus_prices[idx])
            max_import_bonus = max(max_import_bonus, import_bonus_prices[idx])
            min_required_self_use = min(
                min_required_self_use,
                required_self_use_kw[idx],
            )
            max_required_self_use = max(
                max_required_self_use,
                required_self_use_kw[idx],
            )
            min_required_charge = min(min_required_charge, required_charge_kw[idx])
            max_required_charge = max(max_required_charge, required_charge_kw[idx])
            min_required_discharge = min(
                min_required_discharge,
                required_discharge_kw[idx],
            )
            max_required_discharge = max(
                max_required_discharge,
                required_discharge_kw[idx],
            )
            net_load = load[idx] - solar[idx]
            surplus = max(0.0, solar[idx] - load[idx])
            min_net_load = min(min_net_load, net_load)
            max_net_load = max(max_net_load, net_load)
            min_surplus = min(min_surplus, surplus)
            max_surplus = max(max_surplus, surplus)
            if (
                allow_battery_export[idx] != first_allow
                or block_battery_charge[idx] != first_block
                or grid_charge_allowed[idx] != first_grid_charge_allowed
                or priority_export_slots[idx] != first_priority_export
                or mode_slots[idx] != first_mode
                or manual_control_slots[idx] != first_manual_control
                or (
                    import_group_ids[idx] if idx < len(import_group_ids) else None
                )
                != first_import_group
                or (
                    export_group_ids[idx] if idx < len(export_group_ids) else None
                )
                != first_export_group
                or (import_prices[idx] <= 0.001) != first_import_free
                or (export_prices[idx] <= 0.001) != first_export_free
                or (export_bonus_prices[idx] <= 0.001) != first_bonus_free
                or (import_bonus_prices[idx] <= 0.001) != first_import_bonus_free
                or max_import - min_import > LP_PRICE_SPLIT_THRESHOLD
                or max_export - min_export > LP_PRICE_SPLIT_THRESHOLD
                or max_bonus - min_bonus > LP_PRICE_SPLIT_THRESHOLD
                or max_import_bonus - min_import_bonus > LP_PRICE_SPLIT_THRESHOLD
                or max_required_self_use - min_required_self_use
                > LP_POWER_SPLIT_THRESHOLD_KW
                or max_required_charge - min_required_charge
                > LP_POWER_SPLIT_THRESHOLD_KW
                or max_required_discharge - min_required_discharge
                > LP_POWER_SPLIT_THRESHOLD_KW
                or (net_load > LP_POWER_SPLIT_THRESHOLD_KW) != first_net_load_positive
                or (surplus > LP_POWER_SPLIT_THRESHOLD_KW) != first_surplus_positive
                or max_net_load - min_net_load > LP_POWER_SPLIT_THRESHOLD_KW
                or max_surplus - min_surplus > LP_POWER_SPLIT_THRESHOLD_KW
            ):
                return idx

        return proposed_end

    def _period_index_for_base_slot(
        self,
        periods: list[_LpPeriod],
        base_slot: int,
    ) -> int:
        """Return the internal boundary index matching a base slot deadline."""
        for idx, period in enumerate(periods):
            if period.end >= base_slot:
                return idx + 1 if period.end == base_slot else idx
        return len(periods)

    def _pre_window_credited_solar_kwh(
        self,
        *,
        pre_window_boundary: int | None,
        solar: list[float],
        load: list[float],
        dt_hours: list[float],
        charge_pinned: list[bool] | None = None,
        use_learned_margin: bool = True,
    ) -> list[float] | None:
        """Return credited storable solar energy remaining at each boundary.

        Index ``b`` holds the forecast solar surplus, already discounted by the
        configured or learned credit rules, that can still be stored between
        boundary ``b`` and the pre-window deadline. ``None`` means no deadline
        is active or solar crediting is switched off entirely.

        ``use_learned_margin=False`` drops the learned shortfall allowance and
        credits solar with the legacy factor alone. The learned allowance is a
        whole-*day* P90 shortfall, so subtracting it in full from a partial-day
        surplus is a scope error wherever the answer is a yes/no question about
        that surplus rather than a headroom reservation - see
        ``_deadline_import_bias_start``.
        """
        p_n = len(solar)
        if (
            pre_window_boundary is None
            or pre_window_boundary <= 1
            or pre_window_boundary > p_n
            or self.capacity_kwh <= 0
            or self.max_charge_kw <= 0
        ):
            return None

        legacy_credit_factor = max(
            0.0, min(1.0, self.pre_window_solar_credit_factor)
        )
        learned_margin_kwh = (
            self.pre_window_solar_error_margin_kwh if use_learned_margin else None
        )
        learning_confidence = max(
            0.0, min(1.0, self.pre_window_solar_learning_confidence)
        )
        learned_mode = learned_margin_kwh is not None and learning_confidence > 0
        if learned_margin_kwh is not None:
            learned_margin_kwh = max(0.0, float(learned_margin_kwh))
        else:
            learning_confidence = 0.0
        if legacy_credit_factor <= 0 and not learned_mode:
            return None

        remaining_solar_kwh = [0.0] * (p_n + 1)
        for idx in range(pre_window_boundary - 1, -1, -1):
            # Solar surplus can only be stored in periods where charging is
            # actually permitted. Crediting surplus in charge-blocked or
            # export-suppressed periods holds the pre-window SOC ceiling too
            # low to ever meet the deadline floor, making the LP infeasible.
            if charge_pinned is not None and charge_pinned[idx]:
                remaining_solar_kwh[idx] = remaining_solar_kwh[idx + 1]
                continue
            surplus_kw = max(0.0, solar[idx] - load[idx])
            usable_kw = min(self.max_charge_kw, surplus_kw)
            stored_kwh = usable_kw * self.efficiency * dt_hours[idx]
            remaining_solar_kwh[idx] = remaining_solar_kwh[idx + 1] + stored_kwh

        credited = [0.0] * (p_n + 1)
        for boundary in range(pre_window_boundary):
            raw_remaining_kwh = remaining_solar_kwh[boundary]
            legacy_credited_kwh = raw_remaining_kwh * legacy_credit_factor
            if learned_mode:
                # The learned allowance describes AC solar energy. Convert it
                # to stored battery energy before comparing it with the
                # efficiency-adjusted solar surplus.
                learned_credited_kwh = max(
                    0.0,
                    raw_remaining_kwh
                    - ((learned_margin_kwh or 0.0) * self.efficiency),
                )
                credited[boundary] = (
                    legacy_credited_kwh * (1.0 - learning_confidence)
                    + learned_credited_kwh * learning_confidence
                )
            else:
                credited[boundary] = legacy_credited_kwh
        return credited

    def _deadline_import_bias_start(
        self,
        *,
        periods: list[_LpPeriod],
        solar: list[float],
        load: list[float],
        dt_hours: list[float],
        charge_pinned: list[bool] | None,
        n: int,
    ) -> int:
        """Return the first period where the deadline import bias applies.

        The earliest-first grid-import tie-break exists so a binding SOC
        deadline finishes with slack. While credited forecast solar can still
        reach that deadline, buying grid energy early is cost-neutral but
        irreversible: it consumes the headroom solar would have filled for
        free, and no later re-solve can cancel it. Keep the legacy prefer-later
        tie-break until the credited solar still ahead of the deadline can no
        longer move SOC by ``DEADLINE_IMPORT_BIAS_SOLAR_MIN_SOC``.

        This asks whether forecast solar can still help *at all*, so it credits
        solar without the learned shortfall allowance. That allowance is the
        P90 of a whole day's forecast miss; subtracting it in full from the
        partial-day surplus still ahead of the deadline zeroed the credit at
        every boundary on sites whose pre-deadline surplus is smaller than a
        typical daily miss, collapsing the bias start to period 0 and turning
        the whole horizon into an unconditional earliest-first import - the
        exact behaviour the bias start exists to prevent. The allowance keeps
        its job in ``_pre_window_solar_prefill_ceilings``, where reserving
        headroom pessimistically is the point, and the LP already sizes the
        top-up from the nowcast-adjusted forecast, so discounting it again here
        made one solve hold two different beliefs about the same forecast.
        Placing the top-up later is revisited by every rolling re-solve;
        placing it earlier is not.
        """
        if self.pre_window_slot is None or not 0 < self.pre_window_slot <= n:
            return 0
        if getattr(self, "_relaxing", False):
            return 0
        credited = self._pre_window_credited_solar_kwh(
            pre_window_boundary=self._period_index_for_base_slot(
                periods, self.pre_window_slot
            ),
            solar=solar,
            load=load,
            dt_hours=dt_hours,
            charge_pinned=charge_pinned,
            use_learned_margin=False,
        )
        if credited is None:
            return 0
        threshold_kwh = DEADLINE_IMPORT_BIAS_SOLAR_MIN_SOC * self.capacity_kwh
        # `credited` is non-increasing, so the earliest-first region is the
        # suffix beginning at the first period with no meaningful solar left.
        for t in range(len(solar)):
            if credited[t + 1] <= threshold_kwh:
                return t
        return len(solar)

    def _pre_window_solar_prefill_ceilings(
        self,
        *,
        pre_window_boundary: int | None,
        target_soc: float | None,
        solar: list[float],
        load: list[float],
        dt_hours: list[float],
        reserve_floor: list[float],
        current_soc: float,
        charge_pinned: list[bool] | None = None,
    ) -> list[float | None]:
        """Reserve forecast solar headroom against full capacity, not the target.

        Charge By Time sets a minimum. Using it as the storage ceiling
        strands usable capacity even when more charging would pay off.
        """
        p_n = len(solar)
        ceilings: list[float | None] = [None] * (p_n + 1)
        credited_remaining = self._pre_window_credited_solar_kwh(
            pre_window_boundary=pre_window_boundary,
            solar=solar,
            load=load,
            dt_hours=dt_hours,
            charge_pinned=charge_pinned,
        )
        if target_soc is None or credited_remaining is None:
            return ceilings
        # `_pre_window_credited_solar_kwh` only returns a list once the
        # boundary has passed the same validity guards.
        boundary_count = pre_window_boundary or 0

        legacy_credit_factor = max(
            0.0, min(1.0, self.pre_window_solar_credit_factor)
        )
        legacy_buffer_soc = max(0.0, self.pre_window_solar_buffer_soc)
        learned_margin_kwh = self.pre_window_solar_error_margin_kwh
        learning_confidence = max(
            0.0, min(1.0, self.pre_window_solar_learning_confidence)
        )
        learned_mode = learned_margin_kwh is not None and learning_confidence > 0
        if learned_mode:
            learned_margin_kwh = max(0.0, float(learned_margin_kwh or 0.0))
        else:
            learning_confidence = 0.0
        buffer_soc = legacy_buffer_soc * (1.0 - learning_confidence)

        active_count = 0
        min_ceiling = 1.0
        for boundary in range(1, boundary_count):
            credited_kwh = credited_remaining[boundary]
            remaining_soc = credited_kwh / self.capacity_kwh
            if remaining_soc <= 1e-6:
                continue

            ceiling = 1.0 - remaining_soc + buffer_soc
            # Never force a discharge just to make room. This only limits
            # additional prefill above the current SOC.
            ceiling = max(
                current_soc,
                reserve_floor[boundary],
                min(1.0, ceiling),
            )
            ceiling = max(0.0, min(1.0, ceiling))
            if ceiling < 1.0 - 1e-6:
                ceilings[boundary] = ceiling
                active_count += 1
                min_ceiling = min(min_ceiling, ceiling)

        if active_count:
            if learned_mode:
                _LOGGER.debug(
                    "Solar-aware pre-window ceiling: %d boundaries, min %.1f%% "
                    "(target %.1f%%, learned shortfall %.2fkWh, confidence %.0f%%)",
                    active_count,
                    min_ceiling * 100,
                    target_soc * 100,
                    learned_margin_kwh,
                    learning_confidence * 100,
                )
            else:
                _LOGGER.debug(
                    "Solar-aware pre-window ceiling: %d boundaries, min %.1f%% "
                    "(target %.1f%%, credit %.0f%%, buffer %.1f%%)",
                    active_count,
                    min_ceiling * 100,
                    target_soc * 100,
                    legacy_credit_factor * 100,
                    legacy_buffer_soc * 100,
                )

        return ceilings

    def _expand_period_values(
        self,
        periods: list[_LpPeriod],
        values: list[float],
        n: int,
    ) -> list[float]:
        """Expand internal period values back to base schedule slots."""
        expanded = [0.0] * n
        for period, value in zip(periods, values):
            for base_idx in range(period.start, period.end):
                expanded[base_idx] = value
        return expanded

    @staticmethod
    def _schedule_mode_constraints(
        schedule: OptimizationSchedule,
        n: int,
        ev_sources_w: dict[str, dict[str, list[float]]] | None = None,
        discharge_w: list[float] | None = None,
    ) -> tuple[list[str], list[float]]:
        """Return command modes and required natural discharge from a schedule."""
        modes = ["idle"] * n
        required_self_use_kw = [0.0] * n
        for idx, action in enumerate((schedule.actions or [])[:n]):
            if action.action == "charge":
                modes[idx] = "charge"
            elif action.action in ("export", "discharge"):
                modes[idx] = "export"
            elif action.action == "idle":
                modes[idx] = "idle"
            elif action.action == "no_discharge":
                modes[idx] = "no_discharge"
            else:
                modes[idx] = "self_use"
                # Do not turn a re-solvable EV allocation into inelastic
                # household demand on the next command-projection solve.
                ev_battery_w = math.fsum(
                    battery[idx] for sources in (ev_sources_w or {}).values()
                    if len(battery := sources.get("battery", ())) > idx
                )
                if discharge_w is not None and idx < len(discharge_w):
                    physical_discharge_w = discharge_w[idx]
                else:
                    physical_discharge_w = float(action.battery_discharge_w or 0.0)
                    ev_battery_w = min(ev_battery_w, float(action.ev_charge_w or 0.0))
                required_self_use_kw[idx] = max(0.0, physical_discharge_w - max(0.0, ev_battery_w)) / 1000.0
        return modes, required_self_use_kw

    @staticmethod
    def _mode_constraints_match(
        left_modes: Sequence[str | None],
        left_required: list[float],
        right_modes: list[str],
        right_required: list[float],
        slot_hours: float,
    ) -> bool:
        """Return True when two physical command projections are equivalent."""
        if left_modes != right_modes:
            return False

        # Coarse LP periods can shift the exact base slot in which a continuous
        # self-use run reaches its floor. Compare the run's total requested
        # natural discharge rather than requiring an identical sub-slot shape;
        # unlike a modes-only comparison, this still proves the next solve was
        # constrained by the same amount of battery energy that will be emitted.
        idx = 0
        while idx < len(left_modes):
            if left_modes[idx] != "self_use":
                idx += 1
                continue
            end = idx + 1
            while end < len(left_modes) and left_modes[end] == "self_use":
                end += 1
            left_total = math.fsum(
                power_kw * slot_hours for power_kw in left_required[idx:end]
            )
            right_total = math.fsum(
                power_kw * slot_hours for power_kw in right_required[idx:end]
            )
            if not math.isclose(
                left_total,
                right_total,
                rel_tol=MODE_PROJECTION_SELF_USE_REL_TOL,
                abs_tol=MODE_PROJECTION_SELF_USE_ABS_TOL_KWH,
            ):
                return False
            idx = end
        return True

    def _schedule_meets_effective_deadline(
        self,
        schedule: OptimizationSchedule,
        lp_stats: dict[str, Any],
    ) -> bool:
        """Return whether emitted actions still reach the LP deadline floor."""
        target = lp_stats.get("pre_window_effective_target")
        deadline = self.pre_window_slot
        actions = schedule.actions or []
        if target is None or deadline is None or deadline <= 0:
            return True
        if deadline > len(actions):
            return False
        try:
            projected_soc = float(actions[deadline - 1].soc)
            target_soc = float(target)
        except (AttributeError, TypeError, ValueError):
            return False
        return projected_soc >= target_soc - MODE_PROJECTION_DEADLINE_TOLERANCE_SOC

    def _expand_no_idle_charge_slots(
        self,
        result: OptimizerResult,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        eligible: list[bool],
        solve: Callable[..., OptimizerResult],
        *,
        joint: bool,
        priced: list[bool] | None,
        retains_ev_energy: Callable[[OptimizerResult, OptimizerResult], bool],
    ) -> OptimizerResult:
        """Replace expensive imports exposed by projected native self-use."""
        n = len(import_prices)
        dt = self.dt_hours

        def cost(plan: OptimizerResult, valid_only: bool = False) -> float:
            return math.fsum(
                buy * imp - sell * exp
                for idx, (buy, sell, imp, exp) in enumerate(zip(
                    import_prices, export_prices, plan.grid_import_w, plan.grid_export_w, strict=True,
                )) if not valid_only or priced is None or priced[idx]
            ) * dt / 1000

        # One opportunity only for a joint solve: never iterate an expensive
        # EV search merely to polish a projected household shortfall.
        for _ in range(1 if joint else NO_IDLE_CHARGE_EXPANSION_PASSES):
            if not result.feasible or result.degraded or result.solver_used != "highs":
                break
            modes, required = self._schedule_mode_constraints(
                result.schedule, n, result.ev_source_by_vehicle_w, result._projection_discharge_w,
            )
            # A car deliberately using grid is not an unmet household load.
            house_grid_w = list(result.grid_import_w)
            for sources in result.ev_source_by_vehicle_w.values():
                for idx, watts in enumerate(sources.get("grid", ())):
                    house_grid_w[idx] -= watts
            shortfalls = [
                slot for slot in range(n)
                if modes[slot] == "self_use" and load[slot] - solar[slot] > 0.05
                and house_grid_w[slot] > ACTION_THRESHOLD_W
                and (priced is None or priced[slot])
            ]
            if not shortfalls:
                break
            worst = max(shortfalls, key=lambda slot: (import_prices[slot], -slot))
            limit = import_prices[worst] * self.economic_round_trip_efficiency
            start, end = worst, worst + 1
            while start and import_prices[start - 1] > limit:
                start -= 1
            while end < n and import_prices[end] > limit:
                end += 1
            needed = sum(
                min(house_grid_w[slot] / 1000, load[slot] - solar[slot]) * dt
                for slot in shortfalls if start <= slot < end
            ) / self.efficiency**2
            candidates = sorted(
                (slot for slot in range(start) if eligible[slot]
                 and modes[slot] == "self_use" and import_prices[slot] < limit),
                key=lambda slot: (round(import_prices[slot], 3), -slot),
            )
            opened = False
            for slot in candidates:
                if needed <= 0:
                    break
                ev_kw = result.schedule.actions[slot].ev_charge_w / 1000.0
                capacity = self._charge_limit_kw(load[slot] + ev_kw, solar[slot], True)
                if capacity <= 0:
                    continue
                modes[slot] = "charge"
                needed += (required[slot] - capacity) * dt
                required[slot] = 0.0
                opened = True
            if not opened:
                break
            trial = solve(
                mode_slots=modes, required_self_use_kw=required,
                **({"solve_time_limit": 3.0} if joint else {}),
            )
            if not (
                trial.feasible and trial.solver_used == "highs" and not trial.degraded
                and self._schedule_meets_effective_deadline(trial.schedule, result.lp_stats)
                and trial.schedule.actions[-1].soc >= result.schedule.actions[-1].soc - 0.001
                and not trial.lp_stats.get("smart_solar_projection_ineligible")
                and retains_ev_energy(trial, result)
                and self._verify_retained_deadline_plan(trial, solar, load)
                and self._smart_boost_sources_remain_eligible(trial, trial.schedule, trial.grid_import_w)
                and cost(trial) < cost(result) - 0.005
                # A padded tail must neither veto a real morning opportunity
                # nor supply the savings needed to accept an EV retry.
                and (not joint or priced is None or cost(trial, True) < cost(result, True) - 0.005)
            ):
                break
            trial.lp_stats = {**result.lp_stats, **trial.lp_stats, "no_idle_charge_expanded": True}
            result = trial
        return result

    def _reconsider_household_projection(
        self,
        result: OptimizerResult,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        allow_export: list[bool],
        blocked: list[bool],
        priced: list[bool],
        solve: Callable[..., OptimizerResult],
        retains_ev_energy: Callable[[OptimizerResult, OptimizerResult], bool],
        native_ac_output_limit_kw: float | None,
        native_ac_input_limit_kw: float | None,
    ) -> OptimizerResult:
        """Reopen near-term household holds and sales before adopting a plan."""
        n = len(import_prices)
        actions = result.schedule.actions or []
        if (not result.feasible or result.degraded or result.solver_used != "highs"
                or not result.lp_stats.get("mode_converged") or not actions or len(actions) != n
                or (ending_soc := actions[-1].soc) is None):
            return result

        # Consider the first upcoming dark stretch, not every combination in
        # the horizon. There must be forecast surplus later to replenish ESS.
        dark = next((i for i in range(n) if solar[i] <= 0.10), n)
        sun = next((i for i in range(dark + 1, n) if solar[i] - load[i] > 0.10), n)
        end = min(sun, int(18 / self.dt_hours))
        if dark >= end or sun == n:
            return result

        modes, required = self._schedule_mode_constraints(
            result.schedule, n, result.ev_source_by_vehicle_w, result._projection_discharge_w,
        )
        eligible = [
            i for i in range(dark, end) if priced[i] and not blocked[i]
            and solar[i] <= 0.10 and load[i] - solar[i] > 0.10
            and actions[i].ev_charge_w <= 1e-3 and actions[i].control_source is None
            and import_prices[i] > 0.001
        ]
        holds = [
            i for i in eligible if modes[i] == "idle" and actions[i].reason == FUTURE_HOME_USE_HOLD_REASON
            and result.grid_import_w[i] > ACTION_THRESHOLD_W
        ]
        sales = [
            i for i in eligible if modes[i] == "self_use" and allow_export[i]
            and export_prices[i] > 0.001 and (actions[i].soc or 0.0) > self.backup_reserve
            and (self._grid_export_limit_kw_for_range(i, i + 1, default_kw=1.0) or 0.0) > 0.10
        ]
        if not holds and (
            not sales or any(modes[i] in ("export", "idle") for i in range(dark, end))
            or math.fsum((result.solar_curtailment_w or [])[sun:]) * self.dt_hours < 500
        ):
            # With no hold, look only for a missed sale backed by clipped PV.
            return result
        trial_modes: list[str | None] = list(modes)
        for i in holds:
            trial_modes[i] = "self_use"
            required[i] = min(self.max_discharge_kw, load[i] - solar[i])
        for i in sales:
            trial_modes[i] = None  # Restore the export option, never force a sale.

        def improvement(trial: OptimizerResult) -> bool:
            candidate_actions = trial.schedule.actions or []
            if (not trial.feasible or trial.degraded or trial.solver_used != "highs"
                    or trial.lp_stats.get("status") != int(highspy.HighsModelStatus.kOptimal)
                    or trial.lp_stats.get("ev_independent_opportunity") == "unproven"
                    or trial.lp_stats.get("smart_solar_projection_ineligible")
                    or len(candidate_actions) != n
                    or candidate_actions[-1].soc is None
                    or candidate_actions[-1].soc < ending_soc - 0.0001
                    or not retains_ev_energy(trial, result)):
                return False
            saving = 0.0
            for i, action in enumerate(candidate_actions):
                buy = result.grid_import_w[i] - trial.grid_import_w[i]
                sell = trial.grid_export_w[i] - result.grid_export_w[i]
                if not priced[i] and (abs(buy) > 1 or abs(sell) > 1):
                    return False  # Do not depend on any change at padded prices.
                if priced[i]:
                    saving += (buy * import_prices[i] + sell * export_prices[i]) * self.dt_hours / 1000
                if action.action in ("export", "discharge") and (
                    not allow_export[i] or action.soc is None or action.soc < self.backup_reserve - 0.0001
                ):
                    return False
                limit = self._grid_export_limit_kw_for_range(i, i + 1)
                if limit is not None and trial.grid_export_w[i] > limit * 1000 + 1:
                    return False
                native_ac_kw = load[i] + (action.ev_charge_w + trial.grid_export_w[i] - trial.grid_import_w[i]) / 1000
                if ((native_ac_output_limit_kw is not None and native_ac_kw > native_ac_output_limit_kw + 0.001)
                        or (native_ac_input_limit_kw is not None and native_ac_kw < -native_ac_input_limit_kw - 0.001)):
                    return False
            return saving > 0.005

        def commands(trial: OptimizerResult) -> tuple[list[str], list[float]]:
            return self._schedule_mode_constraints(
                trial.schedule, n, trial.ev_source_by_vehicle_w, trial._projection_discharge_w,
            )

        def solve_optional(**kwargs) -> OptimizerResult:
            # A timed-out comparison is not a failed required EV proof.
            # Keep the run/supersession fence, but do not allow this trial to
            # invalidate the incumbent's chain or trip the held-pass retry.
            trace = _SOLVER_CYCLE.set(None)
            checks = _EV_CHECKS.set(None)
            try:
                return solve(minimum_terminal_soc=ending_soc, **kwargs)
            finally:
                _EV_CHECKS.reset(checks)
                _SOLVER_CYCLE.reset(trace)

        # One exploratory solve and at most one confirmation with the
        # rendered command constraints, sharing a small solver budget.
        deadline = time.monotonic() + 3.0
        trial = solve_optional(mode_slots=trial_modes, required_self_use_kw=required, solve_time_limit=2.0)
        if not improvement(trial):
            return result
        projected, projected_required = commands(trial)
        if not self._mode_constraints_match(trial_modes, required, projected, projected_required, self.dt_hours):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result
            trial = solve_optional(mode_slots=projected, required_self_use_kw=projected_required,
                                   solve_time_limit=remaining)
            if (not improvement(trial) or not self._mode_constraints_match(
                projected, projected_required, *commands(trial), self.dt_hours,
            )):
                return result
        if (not self._verify_retained_deadline_plan(trial, solar, load)
                or not self._smart_boost_sources_remain_eligible(trial, trial.schedule, trial.grid_import_w)):
            return result
        trial.lp_stats = {**result.lp_stats, **trial.lp_stats, "household_modes_reconsidered": True}
        return trial

    @_record_lp_chain
    def _solve_lp(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        cost_function: str,
        acquisition_cost_kwh: float = 0.0,
        allow_battery_export: list[bool] | None = None,
        block_battery_charge: list[bool] | None = None,
        allow_grid_charge: bool = True,
        grid_charge_allowed: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        schedule_timestamps: list[datetime] | None = None,
        priority_export_slots: list[bool] | None = None,
        disable_idle: bool = False,
        cost_neutral_earnings_cap: float | None = None,
        cost_neutral_slots: list[bool] | None = None,
        cost_neutral_forecast_import_cost: float = 0.0,
        cost_neutral_fixed_cost_allowance: float | None = None,
        cost_neutral_account_for_planned_imports: bool | dict[str, bool] = True,
        cost_neutral_plan: CostNeutralPlan | None = None,
        profit_max_solar_export_slots: list[bool] | None = None,
        manual_mode_slots: list[str | None] | None = None,
        manual_required_charge_kw: list[float] | None = None,
        manual_required_discharge_kw: list[float] | None = None,
        ev_plan: EVChargePlan | None = None,
        price_valid_slots: list[bool] | None = None,
        negative_import_pv_slots: list[bool] | None = None,
        native_ac_output_limit_kw: float | None = None,
        native_ac_input_limit_kw: float | None = None,
    ) -> OptimizerResult:
        """
        Solve the LP formulation using the HiGHS solver (highspy).

        Variables per time step (4 * n total):
            x[0..n-1]   = grid_import[t]  (kW, >= 0)
            x[n..2n-1]  = grid_export[t]  (kW, >= 0)
            x[2n..3n-1] = battery_charge[t] (kW, >= 0)
            x[3n..4n-1] = battery_discharge[t] (kW, >= 0)
        """
        # If SOC is below the optimiser reserve, self-consumption can still use
        # the battery down to the hardware reserve. Keep the optimiser reserve
        # intact for forced export/discharge decisions, but suppress battery
        # export for this solve and lower only the physical SOC floor used by
        # the LP. This avoids force-charging solely to recover the optimiser
        # reserve while still treating it as the forced-discharge boundary.
        _soc_below_reserve = soc_0 < self.backup_reserve
        allow_battery_export = allow_battery_export or [True] * n
        import_bonus_prices = import_bonus_prices or [0.0] * n
        priority_export_slots = priority_export_slots or [False] * n
        cost_neutral_slots = cost_neutral_slots or [False] * n
        terminal_weight_override: float | None = None
        if _soc_below_reserve:
            effective_reserve = self._natural_self_consumption_floor(soc_0)
            log = _LOGGER.info if self.suppress_reserve_warning else _LOGGER.warning
            log(
                "SOC (%.1f%%) below optimiser reserve (%.0f%%) — using "
                "hardware reserve %.1f%% as self-consumption floor",
                soc_0 * 100, self.backup_reserve * 100, effective_reserve * 100,
            )
            # Do not assign artificial end-of-horizon value to recovering the
            # optimiser reserve. Real import/export prices can still justify
            # charging, but ordinary self-use should be allowed to continue.
            # Pass the override as a solve-local parameter instead of mutating
            # self.terminal_weight: the solve runs in a worker thread while
            # config writers (update_config) run on the event loop, so a
            # save/restore around the solve can revert a concurrent write.
            terminal_weight_override = 0.0
            export_floor = max(
                self.backup_reserve,
                self._configured_export_reserve_floor(),
            )
            allow_battery_export = self._export_allowed_after_reserve_recovery(
                allow_battery_export,
                block_battery_charge or [False] * n,
                import_prices,
                export_prices,
                solar,
                load,
                soc_0,
                export_floor,
                allow_grid_charge,
                grid_charge_allowed or [True] * n,
                acquisition_cost_kwh,
                export_bonus_prices or [0.0] * n,
                priority_export_slots,
                import_bonus_prices,
                import_bonus_cap_kwh,
            )
            # The recovery screen limits automatic export, not an existing
            # user force. Manual discharge was already capped to the hardware
            # floor and this slot's site/AC limits before entering the solver.
            for idx, mode in enumerate((manual_mode_slots or [])[:n]):
                if mode == "export":
                    allow_battery_export[idx] = True

        try:
            fixed_manual_modes = list(manual_mode_slots or [None] * n)
            fixed_manual_charge = list(manual_required_charge_kw or [0.0] * n)
            fixed_manual_discharge = list(
                manual_required_discharge_kw or [0.0] * n
            )
            mode_slots: list[str | None] | None = (
                list(fixed_manual_modes)
                if any(mode is not None for mode in fixed_manual_modes)
                else None
            )
            required_self_use_kw: list[float] | None = None
            last_result: OptimizerResult | None = None
            deadline_slot = self.pre_window_slot
            requested_deadline_target: float | None = None
            projected_deadline_soc_limit: float | None = None
            deadline_limit_plan: OptimizerResult | None = None
            rejected_solar_result: OptimizerResult | None = None
            can_rank_projections = (
                disable_idle and cost_neutral_earnings_cap is None and cost_neutral_plan is None
                and not any(import_bonus_prices) and not any(export_bonus_prices or ())
                and not any(mode is not None for mode in fixed_manual_modes)
                and (price_valid_slots is None or all(price_valid_slots[:n]))
            )
            projections: list[OptimizerResult] = []

            def retains_ev_energy(prior: OptimizerResult, last: OptimizerResult) -> bool:
                # Do not defer a selected car's energy past any deadline.
                for vehicle, old in last.ev_charge_by_vehicle_w.items():
                    balance = 0.0
                    new = prior.ev_charge_by_vehicle_w.get(vehicle, [0.0] * n)
                    for earlier, later in zip(new, old, strict=True):
                        balance += (earlier - later) * self.dt_hours / 1000
                        if balance < -0.001:
                            return False
                return True

            def cheaper_verified_projection(last: OptimizerResult) -> OptimizerResult:
                if not can_rank_projections or projected_deadline_soc_limit is not None:
                    return last

                def cost(plan: OptimizerResult) -> float:
                    return math.fsum(
                        buy * imp - sell * exp
                        for buy, sell, imp, exp in zip(
                            import_prices, export_prices, plan.grid_import_w, plan.grid_export_w, strict=True,
                        )
                    ) * self.dt_hours / 1000

                last_meets_deadline = self._schedule_meets_effective_deadline(last.schedule, last.lp_stats)

                def preserves_deadline(plan: OptimizerResult) -> bool:
                    if last_meets_deadline:
                        return self._schedule_meets_effective_deadline(plan.schedule, last.lp_stats)
                    # An earlier pass may be cheaper without reaching the target,
                    # but it must not worsen the final pass's deadline SoC.
                    if not deadline_slot or deadline_slot > min(
                        len(last.schedule.actions), len(plan.schedule.actions),
                    ):
                        return False
                    prior_soc = plan.schedule.actions[deadline_slot - 1].soc
                    last_soc = last.schedule.actions[deadline_slot - 1].soc
                    return prior_soc is not None and last_soc is not None and prior_soc >= last_soc

                best, best_cost = last, cost(last) - 0.005
                for plan in projections:
                    if (
                        plan is not last and plan.feasible and not plan.degraded
                        and plan.schedule.actions[-1].soc >= last.schedule.actions[-1].soc - 0.001
                        and preserves_deadline(plan)
                        and retains_ev_energy(plan, last)
                        and (plan_cost := cost(plan)) < best_cost
                        and self._verify_retained_deadline_plan(plan, solar, load)
                    ):
                        best, best_cost = plan, plan_cost
                return best

            def finish_projection(result: OptimizerResult) -> OptimizerResult:
                if (not disable_idle and cost_function == "cost" and allow_grid_charge
                        and deadline_slot is None
                        and cost_neutral_earnings_cap is None and cost_neutral_plan is None
                        and not any(cost_neutral_slots) and not any(priority_export_slots)
                        and not any(profit_max_solar_export_slots or ())
                        and not any(import_bonus_prices) and not any(export_bonus_prices or ())
                        and not any(mode is not None for mode in fixed_manual_modes)):
                    return self._reconsider_household_projection(
                        result, import_prices, export_prices, solar, load,
                        allow_battery_export, block_battery_charge or [False] * n,
                        price_valid_slots if price_valid_slots is not None else [True] * n,
                        solve, retains_ev_energy, native_ac_output_limit_kw, native_ac_input_limit_kw,
                    )
                if (
                    not disable_idle or not allow_grid_charge
                    or (ev_plan is not None and (projected_deadline_soc_limit is not None
                        or not result.lp_stats.get("mode_converged")))
                    or cost_neutral_earnings_cap is not None or cost_neutral_plan is not None
                    or any(import_bonus_prices) or any(export_bonus_prices or ())
                    or any(mode is not None for mode in fixed_manual_modes)
                ):
                    return result
                eligible = [
                    allowed and not blocked and (price_valid_slots is None or price_valid_slots[idx])
                    for idx, (allowed, blocked) in enumerate(zip(
                        grid_charge_allowed or [True] * n, block_battery_charge or [False] * n, strict=True,
                    ))
                ]
                return self._expand_no_idle_charge_slots(
                    result, import_prices, export_prices, solar, load, eligible, solve,
                    joint=ev_plan is not None, priced=price_valid_slots,
                    retains_ev_energy=retains_ev_energy,
                )

            def retain_deadline_plan(retry: OptimizerResult, iterations: int) -> OptimizerResult | None:
                """Retain the rendered limit witness only if it can still run."""
                retained = deadline_limit_plan
                if (
                    retained is None or not retained.feasible or retained.degraded
                    or projected_deadline_soc_limit is None or deadline_slot is None
                    or not self._schedule_meets_effective_deadline(
                        retained.schedule, {"pre_window_effective_target": projected_deadline_soc_limit},
                    )
                    or not self._verify_retained_deadline_plan(retained, solar, load)
                ):
                    return None
                retained.lp_stats.update({
                    "mode_iterations": iterations,
                    "mode_converged": False,
                    "fallback_reason": "mode_projection_deadline_retry_projected_highs",
                    "pre_window_effective_target": projected_deadline_soc_limit,
                    "pre_window_requested_effective_target": requested_deadline_target,
                    "pre_window_projected_deadline_soc_limit": projected_deadline_soc_limit,
                    "deadline_retry_projected_soc": float(retry.schedule.actions[deadline_slot - 1].soc),
                    "deadline_unmet_after_mode_projection": True,
                })
                return retained

            for iteration in range(MODE_PROJECTION_MAX_ITERATIONS):
                solve = partial(
                    self._solve_lp_inner,
                    n, import_prices, export_prices, solar, load, soc_0,
                    cost_function,
                    acquisition_cost_kwh,
                    allow_battery_export,
                    block_battery_charge or [False] * n,
                    allow_grid_charge,
                    grid_charge_allowed or [True] * n,
                    export_bonus_prices or [0.0] * n,
                    export_bonus_cap_kwh,
                    import_bonus_prices,
                    import_bonus_cap_kwh,
                    schedule_timestamps,
                    terminal_weight_override=terminal_weight_override,
                    priority_export_slots=priority_export_slots,
                    disable_idle=disable_idle,
                    mode_slots=mode_slots,
                    required_self_use_kw=required_self_use_kw,
                    cost_neutral_earnings_cap=cost_neutral_earnings_cap,
                    cost_neutral_slots=cost_neutral_slots,
                    cost_neutral_forecast_import_cost=(
                        cost_neutral_forecast_import_cost
                    ),
                    cost_neutral_fixed_cost_allowance=(
                        cost_neutral_fixed_cost_allowance
                    ),
                    cost_neutral_account_for_planned_imports=(
                        cost_neutral_account_for_planned_imports
                    ),
                    cost_neutral_plan=cost_neutral_plan,
                    profit_max_solar_export_slots=profit_max_solar_export_slots,
                    manual_control_slots=fixed_manual_modes,
                    required_charge_kw=fixed_manual_charge,
                    required_discharge_kw=fixed_manual_discharge,
                    ev_plan=ev_plan,
                    price_valid_slots=price_valid_slots,
                    negative_import_pv_slots=negative_import_pv_slots,
                    native_ac_output_limit_kw=native_ac_output_limit_kw,
                    native_ac_input_limit_kw=native_ac_input_limit_kw,
                    projected_deadline_soc_limit=projected_deadline_soc_limit,
                )
                result = solve()
                if (result.lp_stats.get("ev_smart_completion") == "base_intervals_required"
                        and not result.lp_stats.get("smart_solar_projection_ineligible")):
                    # Keep the usual resolution unless the strict solve falls
                    # short. Use the existing per-pass budget for the retry.
                    remaining = LP_SOLVER_TIME_LIMIT_SECONDS - result.lp_stats["solver_time_s"]
                    if remaining > 0:
                        refined = solve(refine_smart_slots=True, solve_time_limit=remaining)
                        before = result.lp_stats["ev_smart_shortfalls_kwh"]
                        after = refined.lp_stats.get("ev_smart_shortfalls_kwh", [])
                        if (refined.solver_used == "highs" and refined.feasible
                                and not refined.lp_stats.get("smart_solar_projection_ineligible")
                                and len(after) == len(before)
                                and all(y <= x + 1e-6 for x, y in zip(before, after))
                                and any(y < x - 1e-6 for x, y in zip(before, after))):
                            refined.lp_stats["ev_smart_coarse_solver_time_s"] = result.lp_stats["solver_time_s"]
                            result = refined
                        else:
                            result.lp_stats["ev_smart_refinement"] = (
                                refined.lp_stats.get("ev_smart_completion") or "no_proven_improvement"
                            )
                result.lp_stats["mode_iterations"] = iteration + 1
                if result.solver_used != "highs":
                    if projected_deadline_soc_limit is not None:
                        # The relaxed deadline did not produce a verified plan.
                        # Do not adopt the preceding projected commands or EV allocation.
                        return result
                    if last_result is not None:
                        if (
                            not self._greedy_fallback_allowed()
                            and result.lp_stats.get("status") == int(highspy.HighsModelStatus.kInfeasible)
                            and iteration + 1 < MODE_PROJECTION_MAX_ITERATIONS
                            and deadline_slot is not None
                            and 0 < deadline_slot <= len(last_result.schedule.actions)
                            and not self._schedule_meets_effective_deadline(last_result.schedule, last_result.lp_stats)
                        ):
                            # Native self-use can lower the executable deadline
                            # SOC even when Disable Idle is off. Retry only the
                            # Charge By Time row at the projected reachable SOC.
                            requested_deadline_target = last_result.lp_stats["pre_window_effective_target"]
                            projected_deadline_soc_limit = max(
                                0.0, last_result.schedule.actions[deadline_slot - 1].soc
                                - MODE_PROJECTION_DEADLINE_TOLERANCE_SOC,
                            )
                            deadline_limit_plan = last_result
                            continue
                        if _LOGGER.isEnabledFor(logging.DEBUG):
                            # This is a local observer only; never turn an
                            # otherwise usable previous plan into a failure.
                            try:
                                from ..regression.capture import failed_projection_snapshot

                                record = {
                                    "schema": "powersync_mode_projection_failure_v2",
                                    "pass": iteration + 1, "status": result.lp_stats.get("status"),
                                    "interval_minutes": self.interval_minutes, "soc_0": soc_0,
                                    "mode_slots": mode_slots, "required_self_use_kw": required_self_use_kw,
                                    "solar_kw": solar, "load_kw": load,
                                    "backup_reserve": self.backup_reserve, "hardware_reserve": self.hardware_reserve,
                                    "capacity_kwh": self.capacity_kwh, "max_charge_kw": self.max_charge_kw,
                                    "max_discharge_kw": self.max_discharge_kw, "max_grid_import_kw": self.max_grid_import_kw,
                                    "grid_export_limits_w": self._active_grid_export_limits_w,
                                    "pre_window_slot": deadline_slot, "pre_window_soc_target": self.pre_window_soc_target,
                                    "cost_neutral_slots": cost_neutral_slots,
                                    "cost_neutral_earnings_cap": cost_neutral_earnings_cap,
                                    "previous_soc": [action.soc for action in last_result.schedule.actions],
                                    "previous_discharge_w": last_result._projection_discharge_w,
                                }
                                try:
                                    record.update(failed_projection_snapshot(solve, self, last_result))
                                except Exception:
                                    # Unknown values are never stringified into logs.
                                    record["solve_inputs_omitted"] = True
                                _LOGGER.debug("Optimizer command-mode projection failure inputs: %s",
                                              json.dumps(record, allow_nan=False, separators=(",", ":")))
                            except Exception:
                                _LOGGER.debug("Optimizer projection failure inputs could not be recorded")
                        _LOGGER.warning(
                            "Optimizer command-mode projection became infeasible on "
                            "pass %d; using the previous physically projected HiGHS plan",
                            iteration + 1,
                        )
                        last_result.lp_stats = {
                            **last_result.lp_stats,
                            "mode_iterations": iteration + 1,
                            "mode_converged": False,
                            "fallback_reason": (
                                "mode_projection_infeasible_projected_highs"
                            ),
                        }
                        if not self._schedule_meets_effective_deadline(
                            last_result.schedule,
                            last_result.lp_stats,
                        ):
                            last_result.feasible = False
                            last_result.lp_stats.update(
                                {
                                    "fallback_reason": (
                                        "mode_projection_infeasible_executable_deadline"
                                    ),
                                    "deadline_unmet_after_mode_projection": True,
                                }
                            )
                            last_result.reserve_recommendation = {}
                        return finish_projection(last_result)
                    if rejected_solar_result is not None:
                        break
                    return result

                if requested_deadline_target is not None:
                    result.lp_stats["pre_window_requested_effective_target"] = requested_deadline_target
                    result.lp_stats["deadline_unmet_after_mode_projection"] = not self._schedule_meets_effective_deadline(
                        result.schedule, {"pre_window_effective_target": requested_deadline_target},
                    )
                next_modes, next_required = self._schedule_mode_constraints(
                    result.schedule,
                    n,
                    result.ev_source_by_vehicle_w,
                    result._projection_discharge_w,
                )
                for idx, fixed_mode in enumerate(fixed_manual_modes[:n]):
                    if fixed_mode is not None:
                        next_modes[idx] = fixed_mode
                modes_match = mode_slots is not None and self._mode_constraints_match(
                    mode_slots,
                    required_self_use_kw or [0.0] * n,
                    next_modes,
                    next_required,
                    self.dt_hours,
                )
                if result.lp_stats.get("smart_solar_projection_ineligible"):
                    # This trajectory cannot authorize a start. Its rendered
                    # modes still tell the LP what the inverter will do, so
                    # feed them back before abandoning the bounded projection.
                    rejected_solar_result = result
                    if modes_match:
                        break
                    mode_slots, required_self_use_kw = next_modes, next_required
                    continue
                if modes_match:
                    result.lp_stats["mode_converged"] = True
                    if projected_deadline_soc_limit is not None and not self._schedule_meets_effective_deadline(
                        result.schedule, result.lp_stats,
                    ):
                        # The reduced row was feasible, but its base-slot
                        # projection slipped. Keep the earlier rendered plan
                        # only if its site and joint EV draw remain executable.
                        retained = retain_deadline_plan(result, iteration + 1)
                        if retained is not None:
                            return retained
                        result.feasible = False
                        result.reserve_recommendation = {}
                    return finish_projection(result)

                mode_slots = next_modes
                required_self_use_kw = next_required
                last_result = result
                if can_rank_projections:
                    projections.append(result)

            if last_result is None and rejected_solar_result is not None:
                # This is internal diagnostic data, not EV authority. The
                # caller substitutes the proven reference or native fallback.
                rejected_solar_result.feasible = False
                rejected_solar_result.lp_stats.update(
                    fallback_reason="smart_solar_projection_no_eligible_schedule",
                    mode_converged=False,
                )
                return rejected_solar_result
            # Every pass is rendered through _build_schedule(), which caps the
            # chronological trajectory to the physical and export floors. If
            # the command projection cycles, retain a verified projected
            # HiGHS plan instead of replacing a valuable 48-hour plan with the
            # much less capable emergency greedy heuristic.
            _LOGGER.warning(
                "Optimizer command-mode projection did not converge after %d passes; "
                "selecting a physically projected HiGHS plan",
                MODE_PROJECTION_MAX_ITERATIONS,
            )
            if last_result is None:
                if native_ac_output_limit_kw is not None or native_ac_input_limit_kw is not None:
                    result = self._empty_result()
                    result.degraded = True
                    result.lp_stats = {
                        "fallback_reason": ("native_ac_input_limit_requires_highs" if native_ac_input_limit_kw is not None
                                            else "native_ac_output_limit_requires_highs"),
                        "native_ac_output_limit_w": (native_ac_output_limit_kw or 0) * 1000.0,
                    }
                    if native_ac_input_limit_kw is not None:
                        result.lp_stats["native_ac_input_limit_w"] = native_ac_input_limit_kw * 1000.0
                    return result
                return self._solve_greedy(
                    n, import_prices, export_prices, solar, load, soc_0,
                    cost_function,
                    acquisition_cost_kwh,
                    allow_battery_export,
                    block_battery_charge or [False] * n,
                    allow_grid_charge,
                    grid_charge_allowed or [True] * n,
                    export_bonus_prices or [0.0] * n,
                    export_bonus_cap_kwh,
                    import_bonus_prices,
                    import_bonus_cap_kwh,
                    schedule_timestamps,
                    priority_export_slots,
                    disable_idle,
                    cost_neutral_earnings_cap,
                    cost_neutral_slots,
                    cost_neutral_forecast_import_cost,
                    cost_neutral_fixed_cost_allowance,
                    cost_neutral_plan,
                    profit_max_solar_export_slots,
                    manual_mode_slots,
                    manual_required_charge_kw,
                    manual_required_discharge_kw,
                    ev_plan,
                )
            last_result = cheaper_verified_projection(last_result)
            last_result.lp_stats = {
                **last_result.lp_stats,
                "mode_iterations": MODE_PROJECTION_MAX_ITERATIONS,
                "mode_converged": False,
                "fallback_reason": "mode_non_convergence_projected_highs",
            }
            if not self._schedule_meets_effective_deadline(
                last_result.schedule,
                last_result.lp_stats,
            ):
                retained = retain_deadline_plan(last_result, MODE_PROJECTION_MAX_ITERATIONS)
                if retained is not None:
                    return retained
                last_result.lp_stats["deadline_unmet_after_mode_projection"] = True
                # A feasible solve can drift below its deadline when converted
                # to executable modes. Keep the useful schedule if the rendered
                # site and EV allocations verify. Do not override the stricter
                # witness requirement after an infeasible deadline retry.
                if (
                    projected_deadline_soc_limit is not None
                    or not last_result.feasible or last_result.degraded
                    or not self._verify_retained_deadline_plan(last_result, solar, load)
                ):
                    last_result.feasible = False
                    last_result.lp_stats["fallback_reason"] = "mode_non_convergence_executable_deadline"
                    last_result.reserve_recommendation = {}
            return finish_projection(last_result)
        finally:
            if _soc_below_reserve:
                self._below_reserve_recovery_target = None

    def _verify_retained_deadline_plan(
        self, result: OptimizerResult, solar: list[float], load: list[float],
    ) -> bool:
        """Verify final base-slot import and EV flows, not the LP incumbent."""
        if self.max_grid_import_w is not None and any(
            power > self.max_grid_import_w + 1e-3 for power in result.grid_import_w
        ):
            return False
        if not result.ev_charge_by_vehicle_w:
            return True
        solar = self._projected_solar(result, solar)
        draw = result.ev_charge_by_vehicle_w
        for slot, action in enumerate(result.schedule.actions):
            # Only the emitted aggregate is rounded. Reconcile sources at full precision.
            expected_w = round(sum(power[slot] for power in draw.values()), EV_SCHEDULE_W_DECIMALS)
            if not math.isclose(action.ev_charge_w, expected_w, rel_tol=0, abs_tol=1e-3):
                return False
        sources = _reconcile_ev_sources_to_schedule(
            {vehicle: [power / 1000 for power in series] for vehicle, series in draw.items()},
            {
                vehicle: {
                    source: [power / 1000 for power in series]
                    for source, series in by_source.items()
                }
                for vehicle, by_source in result.ev_source_by_vehicle_w.items()
            },
            result.schedule, solar, load, [power / 1000 for power in result.grid_import_w],
            grid_reallocation_allowed=result.ev_grid_reallocation_allowed,
            solar_reallocation_allowed=result.ev_solar_reallocation_allowed,
            max_grid_import_kw=self.max_grid_import_kw,
            battery_grid_charge_allowed=result.battery_grid_charge_allowed,
            ev_battery_reallocation_floor=result.ev_battery_reallocation_floor,
            guarded_battery_slots=result._boost_source_limits,
        )
        if sources is None:
            return False
        result.ev_source_by_vehicle_w = {
            vehicle: {source: [power * 1000 for power in series] for source, series in by_source.items()}
            for vehicle, by_source in sources.items()
        }
        result.lp_stats["ev_sources_reconciled_to_schedule"] = True
        return True

    def _export_allowed_after_reserve_recovery(
        self,
        allow_battery_export: list[bool],
        block_battery_charge: list[bool],
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        export_floor: float,
        allow_grid_charge: bool,
        grid_charge_allowed: list[bool],
        acquisition_cost_kwh: float,
        export_bonus_prices: list[float],
        priority_export_slots: list[bool],
        import_bonus_prices: list[float],
        import_bonus_cap_kwh: float | None,
    ) -> list[bool]:
        """Allow export slots only after charge headroom can recover SOC."""
        if soc_0 >= export_floor:
            return allow_battery_export

        round_trip_eff = self.economic_round_trip_efficiency
        effective_acquisition_costs = self._effective_export_acquisition_costs(
            len(allow_battery_export),
            import_prices,
            block_battery_charge,
            allow_grid_charge,
            acquisition_cost_kwh,
            grid_charge_allowed,
        )
        # Budget only the credited part of plausible battery charge headroom, after
        # forecast house import, using the same chronological tariff-day caps
        # as replay. This is a reachability screen, not an allocation: the
        # joint LP still settles credit, EV draw and reserve on the final plan.
        credited_charge_kw = [0.0] * len(import_prices)
        if allow_grid_charge and any(price > 0 for price in import_bonus_prices):
            home_import_kw = [max(0.0, house - pv) for house, pv in zip(load, solar)]
            potential_import_kw = list(home_import_kw)
            for idx, (house, pv) in enumerate(zip(load, solar)):
                if (
                    grid_charge_allowed[idx] and not block_battery_charge[idx]
                    and not priority_export_slots[idx]
                ):
                    potential_import_kw[idx] += (
                        self._charge_limit_kw(house, pv, True) - self._charge_limit_kw(house, pv, False)
                    )
            credited_import_kw = self._allocate_capped_bonus(
                potential_import_kw, import_bonus_prices, import_bonus_cap_kwh,
                self._quota_import_group_ids, self._quota_import_caps_by_group,
            )
            credited_charge_kw = [
                max(0.0, credited - house) for credited, house in zip(credited_import_kw, home_import_kw)
            ]

        prior_credit_cost = [float("inf")] * len(import_prices)
        best_credit_cost = float("inf")
        for idx, credit_kw in enumerate(credited_charge_kw):
            prior_credit_cost[idx] = best_credit_cost
            if credit_kw > 1e-9:
                best_credit_cost = min(best_credit_cost, import_prices[idx] - import_bonus_prices[idx])

        def profitable(idx: int, price: float) -> bool:
            # A slot with quota-backed recovery headroom is for refilling,
            # not non-priority export at the ordinary rate.
            if credited_charge_kw[idx] > 1e-9:
                return False
            return self._is_export_profitable(
                price, import_prices[idx], acquisition_cost_kwh, effective_acquisition_costs[idx],
            ) or (price > 0.001 and price * round_trip_eff >= prior_credit_cost[idx] - 1e-9)

        future_recovery_prices = [0.0] * len(allow_battery_export)
        best_future_export = 0.0
        for idx in range(len(allow_battery_export) - 1, -1, -1):
            effective_export_price = (
                export_prices[idx]
                + (export_bonus_prices[idx] if idx < len(export_bonus_prices) else 0.0)
                if idx < len(export_prices)
                else 0.0
            )
            export_profitable = (
                bool(allow_battery_export[idx])
                and idx < len(import_prices)
                and profitable(idx, effective_export_price)
            )
            priority_export = (
                bool(allow_battery_export[idx])
                and idx < len(priority_export_slots)
                and priority_export_slots[idx]
                and effective_export_price > 0.001
            )
            if export_profitable or priority_export:
                best_future_export = max(best_future_export, effective_export_price)
            future_recovery_prices[idx] = best_future_export

        reachable_soc = max(0.0, min(1.0, soc_0))
        recovered: list[bool] = []
        for idx, allowed in enumerate(allow_battery_export):
            effective_export_price = (
                export_prices[idx]
                + (export_bonus_prices[idx] if idx < len(export_bonus_prices) else 0.0)
                if idx < len(export_prices)
                else 0.0
            )
            export_profitable = (
                bool(allowed)
                and idx < len(import_prices)
                and profitable(idx, effective_export_price)
            )
            priority_export = (
                bool(allowed)
                and idx < len(priority_export_slots)
                and priority_export_slots[idx]
                and effective_export_price > 0.001
            )
            # Use this slot's own floor, not the horizon-wide maximum: a high
            # floor scoped to a later window (e.g. tomorrow's export bridge)
            # must not block re-enabling export in an earlier window whose
            # real floor is just the optimiser reserve.
            slot_export_floor = max(
                self.backup_reserve,
                self._configured_export_reserve_floor_for_range(idx, idx + 1),
            )
            # Only re-enable export once charge headroom can restore SOC to
            # this slot's floor AND exporting here is actually profitable.
            # Re-allowing unprofitable slots serves no purpose except to raise
            # the LP reserve floor, which force-charges the battery at the
            # current (often peak) price purely to recover the optimiser
            # reserve — the behaviour this below-reserve path exists to avoid.
            recovered.append(
                (export_profitable or priority_export)
                and reachable_soc >= slot_export_floor - 1e-6
            )
            if idx >= len(solar) or idx >= len(load):
                continue
            blocked = idx < len(block_battery_charge) and block_battery_charge[idx]
            # A bid below this slot's reserve cannot export. Its solar may
            # still recharge the battery even when every daytime tariff looks
            # profitable. An admitted sale or hard charge block adds nothing.
            if blocked or recovered[-1]:
                continue
            solar_only_charge_kw = self._charge_limit_kw(load[idx], solar[idx], False)
            charge_kw = solar_only_charge_kw
            # Keep the fork's grid recovery policy: do not assume a slot with
            # a profitable export bid is also a grid refill opportunity.
            if (
                allow_grid_charge
                and not (export_profitable or priority_export)
                and idx < len(grid_charge_allowed)
                and grid_charge_allowed[idx]
            ):
                future_export_value = (
                    future_recovery_prices[idx + 1]
                    if idx + 1 < len(future_recovery_prices)
                    else 0.0
                )
                try:
                    import_price = float(import_prices[idx])
                except (IndexError, TypeError, ValueError):
                    import_price = None
                if (
                    import_price is not None
                    and future_export_value > 0.001
                    and import_price <= future_export_value * round_trip_eff + 1e-9
                ):
                    charge_kw = self._charge_limit_kw(load[idx], solar[idx], True)
                elif (
                    import_price is not None and future_export_value > 0.001
                    and credited_charge_kw[idx] > 1e-9
                    and import_price - import_bonus_prices[idx] <= future_export_value * round_trip_eff + 1e-9
                ):
                    charge_kw += credited_charge_kw[idx]
            if charge_kw <= 0:
                continue
            reachable_soc = min(
                1.0,
                reachable_soc
                + charge_kw * self.efficiency * self.dt_hours / self.capacity_kwh,
            )
        return recovered

    @_record_lp_pass
    def _solve_lp_inner(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        cost_function: str,
        acquisition_cost_kwh: float = 0.0,
        allow_battery_export: list[bool] | None = None,
        block_battery_charge: list[bool] | None = None,
        allow_grid_charge: bool = True,
        grid_charge_allowed: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        schedule_timestamps: list[datetime] | None = None,
        terminal_weight_override: float | None = None,
        priority_export_slots: list[bool] | None = None,
        disable_idle: bool = False,
        mode_slots: list[str | None] | None = None,
        required_self_use_kw: list[float] | None = None,
        cost_neutral_earnings_cap: float | None = None,
        cost_neutral_slots: list[bool] | None = None,
        cost_neutral_forecast_import_cost: float = 0.0,
        cost_neutral_fixed_cost_allowance: float | None = None,
        cost_neutral_account_for_planned_imports: bool | dict[str, bool] = True,
        cost_neutral_plan: CostNeutralPlan | None = None,
        profit_max_solar_export_slots: list[bool] | None = None,
        manual_control_slots: list[str | None] | None = None,
        required_charge_kw: list[float] | None = None,
        required_discharge_kw: list[float] | None = None,
        ev_plan: EVChargePlan | None = None,
        price_valid_slots: list[bool] | None = None,
        negative_import_pv_slots: list[bool] | None = None,
        native_ac_output_limit_kw: float | None = None,
        native_ac_input_limit_kw: float | None = None,
        refine_smart_slots: bool = False,
        solve_time_limit: float | None = None,
        projected_deadline_soc_limit: float | None = None,
        minimum_terminal_soc: float | None = None,
    ) -> OptimizerResult:
        """Inner LP solver (separated for SOC-below-reserve guard in _solve_lp)."""
        formulation_start = time.monotonic()
        if solve_time_limit is None:
            solve_time_limit = LP_SOLVER_TIME_LIMIT_SECONDS
        eff = self.efficiency
        cap = self.capacity_kwh
        # Solve-local terminal weight so callers can override without mutating
        # shared instance state (thread-safe against concurrent config writes).
        terminal_weight = (
            self.terminal_weight
            if terminal_weight_override is None
            else terminal_weight_override
        )
        allow_battery_export = allow_battery_export or [True] * n
        block_battery_charge = block_battery_charge or [False] * n
        grid_charge_allowed = grid_charge_allowed or [True] * n
        export_bonus_prices = export_bonus_prices or [0.0] * n
        import_bonus_prices = import_bonus_prices or [0.0] * n
        priority_export_slots = priority_export_slots or [False] * n
        cost_neutral_slots = cost_neutral_slots or [False] * n
        profit_max_solar_export_slots = (
            profit_max_solar_export_slots or [False] * n
        )
        manual_control_slots = manual_control_slots or [None] * n
        required_charge_kw = required_charge_kw or [0.0] * n
        required_discharge_kw = required_discharge_kw or [0.0] * n
        price_valid_slots = (
            [True] * n
            if price_valid_slots is None
            else [bool(value) for value in price_valid_slots[:n]]
        )
        if len(price_valid_slots) < n:
            price_valid_slots.extend([False] * (n - len(price_valid_slots)))
        if cost_neutral_plan is None:
            cost_neutral_plan = CostNeutralPlan.from_legacy(
                length=n,
                earnings_cap=cost_neutral_earnings_cap,
                slots=cost_neutral_slots,
                forecast_import_cost=cost_neutral_forecast_import_cost,
                fixed_cost_allowance=cost_neutral_fixed_cost_allowance,
            )
        elif cost_neutral_plan is not None:
            cost_neutral_plan = cost_neutral_plan.normalized(n)
        cost_neutral_day_ids = (
            list(cost_neutral_plan.day_ids)
            if cost_neutral_plan is not None
            else [None] * n
        )
        cost_neutral_slots = [day is not None for day in cost_neutral_day_ids]
        allow_grid_charge = bool(allow_grid_charge)
        periods = self._build_lp_periods(
            n,
            import_prices,
            export_prices,
            solar,
            load,
            allow_battery_export,
            block_battery_charge,
            grid_charge_allowed,
            export_bonus_prices,
            import_bonus_prices,
            priority_export_slots,
            mode_slots,
            required_self_use_kw,
            manual_control_slots,
            required_charge_kw,
            required_discharge_kw,
            cost_neutral_slots,
            cost_neutral_day_ids,
            ev_plan=ev_plan,
            refine_smart_slots=refine_smart_slots,
            cost_neutral_current_day=(
                cost_neutral_plan.current_day if cost_neutral_plan is not None else None
            ),
        )
        p_n = len(periods)
        p_price_valid_slots = [
            all(price_valid_slots[idx] for idx in range(period.start, period.end))
            for period in periods
        ]
        p_import = [period.import_price for period in periods]
        p_export = [period.export_price for period in periods]
        p_export_bonus = [period.export_bonus_price for period in periods]
        p_import_bonus = [period.import_bonus_price for period in periods]
        p_cost_neutral = [period.cost_neutral for period in periods]
        p_cost_neutral_days = [period.cost_neutral_day for period in periods]
        cost_neutral_caps_by_day = (
            dict(cost_neutral_plan.earnings_caps_by_day)
            if cost_neutral_plan is not None
            else {}
        )
        settlement_import_prices = (
            cost_neutral_plan.settlement_import_prices
            if cost_neutral_plan is not None
            and cost_neutral_plan.settlement_import_prices
            else import_prices
        )
        settlement_export_prices = (
            cost_neutral_plan.settlement_export_prices
            if cost_neutral_plan is not None
            and cost_neutral_plan.settlement_export_prices
            else export_prices
        )
        p_cost_neutral_import = [
            sum(settlement_import_prices[period.start:period.end])
            / period.slot_count
            for period in periods
        ]
        p_cost_neutral_export = [
            sum(settlement_export_prices[period.start:period.end])
            / period.slot_count
            for period in periods
        ]
        import_group_ids = list(self._quota_import_group_ids or [])
        export_group_ids = list(self._quota_export_group_ids or [])
        if len(import_group_ids) < n:
            import_group_ids.extend([None] * (n - len(import_group_ids)))
        if len(export_group_ids) < n:
            export_group_ids.extend([None] * (n - len(export_group_ids)))
        p_import_groups = [
            import_group_ids[period.start]
            if import_group_ids
            and all(
                import_group_ids[idx] == import_group_ids[period.start]
                for idx in range(period.start, period.end)
            )
            else None
            for period in periods
        ]
        p_export_groups = [
            export_group_ids[period.start]
            if export_group_ids
            and all(
                export_group_ids[idx] == export_group_ids[period.start]
                for idx in range(period.start, period.end)
            )
            else None
            for period in periods
        ]
        p_solar = [period.solar_kw for period in periods]
        p_load = [period.load_kw for period in periods]
        p_allow_export = [period.allow_battery_export for period in periods]
        p_block_charge = [period.block_battery_charge for period in periods]
        p_grid_charge_allowed = [period.grid_charge_allowed for period in periods]
        p_priority_export = [period.priority_export for period in periods]
        p_mode = [period.mode for period in periods]
        p_required_self_use = [period.required_self_use_kw for period in periods]
        p_manual_control = [period.manual_control for period in periods]
        p_required_charge = [period.required_charge_kw for period in periods]
        p_required_discharge = [
            period.required_discharge_kw for period in periods
        ]
        p_dt = [period.slot_count * self.dt_hours for period in periods]
        native_ac_output_limit_active = (
            native_ac_output_limit_kw is not None
            and math.isfinite(native_ac_output_limit_kw)
            and native_ac_output_limit_kw > 0.0
        )
        p_effective_acquisition = self._effective_export_acquisition_costs(
            p_n,
            p_import,
            p_block_charge,
            allow_grid_charge,
            acquisition_cost_kwh,
            p_grid_charge_allowed,
        )
        cost_neutral_days = sorted(
            {
                day
                for day in p_cost_neutral_days
                if day is not None and day in cost_neutral_caps_by_day
            }
        )
        cost_neutral_active = bool(cost_neutral_days)

        def _priority_export_slot(t: int) -> bool:
            export_value = p_export[t] + p_export_bonus[t]
            return (
                p_priority_export[t]
                and p_allow_export[t]
                and export_value > 0.001
            )

        future_priority_recharge_cost = [float("inf")] * p_n
        best_future_recharge_cost = float("inf")
        import_bonus_active = bool(
            import_bonus_cap_kwh is not None
            and import_bonus_cap_kwh > 1e-6
            and any(price > 1e-6 for price in p_import_bonus)
        )
        for idx in range(p_n - 1, -1, -1):
            future_priority_recharge_cost[idx] = best_future_recharge_cost
            if (
                allow_grid_charge
                and p_grid_charge_allowed[idx]
                and not p_block_charge[idx]
            ):
                net_import_price = max(
                    0.0,
                    p_import[idx]
                    - (p_import_bonus[idx] if import_bonus_active else 0.0),
                )
                best_future_recharge_cost = min(
                    best_future_recharge_cost,
                    net_import_price
                    / max(self.economic_round_trip_efficiency, 1e-9),
                )

        def _profitable_export_slot(t: int) -> bool:
            return (
                p_allow_export[t]
                and self._is_export_profitable(
                    p_export[t] + p_export_bonus[t],
                    p_import[t],
                    acquisition_cost_kwh,
                    p_effective_acquisition[t],
                )
            )

        def _solar_only_export_refill_slot(t: int) -> bool:
            """Return whether a low-FIT slot may refill from solar only.

            The export guard prevents paid grid refill, not storage of PV
            already available after the house load. Let the ordinary cost
            solve value that PV before projecting any inverter commands.
            """
            return (
                p_mode[t] in (None, "self_use")
                and not p_block_charge[t]
                and not _priority_export_slot(t)
                and _profitable_export_slot(t)
                and p_export[t] + p_export_bonus[t] < p_import[t] - 1e-9
                and p_price_valid_slots[t]
                and not future_self_consumption_values[t]
                and p_solar[t] > p_load[t] + 1e-9
                and (
                    (
                        allow_grid_charge and not cost_neutral_active
                        and self.pre_window_slot is None
                        and not p_manual_control[t]
                        and not p_export_bonus[t] and not p_import_bonus[t]
                        and not any(profit_max_solar_export_slots[periods[t].start:periods[t].end])
                    )
                    or getattr(self, "_acquisition_cost_known_zero", False)
                    or (
                        acquisition_cost_kwh > 0
                        and any(
                            p_allow_export[future]
                            and (
                                _priority_export_slot(future)
                                or p_export[future] + p_export_bonus[future]
                                > p_import[future] + 1e-9
                            )
                            for future in range(t + 1, p_n)
                        )
                    )
                )
            )

        def _cost_neutral_export_slot(t: int) -> bool:
            """Return whether today's positive-FIT slot may cover daily costs."""
            day = p_cost_neutral_days[t]
            return bool(
                cost_neutral_active
                and day is not None
                and cost_neutral_caps_by_day.get(day, 0.0) > 1e-9
                and p_cost_neutral[t]
                and p_allow_export[t]
                and (
                    p_cost_neutral_export[t] + p_export_bonus[t]
                ) > 0.001
            )

        future_self_consumption_values = self._future_self_consumption_values(
            p_n,
            p_import,
            p_solar,
            p_load,
            price_valid_slots=p_price_valid_slots,
        )
        future_self_consumption_reservations = (
            self._future_self_consumption_reservations(
                p_n,
                p_import,
                p_solar,
                p_load,
                p_dt,
                block_battery_charge=p_block_charge,
                mode_slots=p_mode,
                export_values=[
                    p_export[t] + p_export_bonus[t] for t in range(p_n)
                ],
            )
        )
        grid_charge_soc_cap = max(
            0.0,
            min(1.0, float(getattr(self, "grid_charge_soc_cap", 1.0) or 0.0)),
        )
        grid_charge_cap_active = allow_grid_charge and grid_charge_soc_cap < 0.999
        grid_charge_cap_energy_kwh = grid_charge_soc_cap * cap
        grid_charge_cap_big_m_kwh = max(
            0.0,
            cap - grid_charge_cap_energy_kwh,
        )

        # Periods where the LP pins battery_charge to zero (see charge bounds
        # below): explicitly blocked windows, or export-profitable slots with
        # no future self-consumption value and no eligible solar surplus.
        # In an eligible lower-FIT slot, the LP can store surplus PV for later
        # home use or export, but cannot buy grid energy to refill there.
        charge_pinned_periods = []
        for t in range(p_n):
            export_profitable_slot = _profitable_export_slot(t)
            charge_pinned_periods.append(
                p_mode[t] in ("export", "idle")
                or p_block_charge[t]
                or _priority_export_slot(t)
                or (
                    export_profitable_slot
                    and p_price_valid_slots[t]
                    and not future_self_consumption_values[t]
                    and not _solar_only_export_refill_slot(t)
                )
            )

        # Best-case reachable SOC at each period boundary starting from soc_0,
        # charging at the permitted limit in every non-pinned period. Used to
        # cap hard SOC floors so they never exceed what is physically reachable
        # (an uncapped floor above reachable SOC makes the whole LP infeasible).
        max_reachable_soc = [min(1.0, soc_0)] * (p_n + 1)
        _reach = min(1.0, soc_0)
        for t in range(p_n):
            if charge_pinned_periods[t]:
                charge_kw = 0.0
            else:
                manual_grid_charge = bool(
                    p_manual_control[t]
                    and p_mode[t] == "charge"
                    and p_required_charge[t] > 0
                )
                charge_kw = self._charge_limit_kw(
                    p_load[t],
                    p_solar[t],
                    (
                        False
                        if p_mode[t] == "self_use"
                        or _solar_only_export_refill_slot(t)
                        else manual_grid_charge
                        or (allow_grid_charge and p_grid_charge_allowed[t])
                    ),
                )
            _reach = min(1.0, _reach + charge_kw * eff * p_dt[t] / cap)
            max_reachable_soc[t + 1] = _reach

        optimizer_reserve = max(0.0, min(1.0, self.backup_reserve))
        # The ordinary energy bound is the physical/natural floor. The
        # optimizer reserve is applied separately to slots that actually emit
        # a forced battery-export command; merely permitting export must not
        # make the software reserve a global hold target.
        self_consumption_floor = self._natural_self_consumption_floor(soc_0)
        reserve_floor = [self_consumption_floor] * (p_n + 1)
        recovery_target = self._below_reserve_recovery_target
        if recovery_target is not None and recovery_target > self_consumption_floor:
            max_reachable = soc_0
            reserve_floor[0] = soc_0
            for t in range(p_n):
                reachable_charge_kw = (
                    0.0
                    if p_block_charge[t]
                    else self._charge_limit_kw(
                        p_load[t],
                        p_solar[t],
                        allow_grid_charge and p_grid_charge_allowed[t],
                    )
                )
                max_reachable = min(
                    recovery_target,
                    max_reachable + reachable_charge_kw * eff * p_dt[t] / cap,
                )
                reserve_floor[t + 1] = max(self_consumption_floor, max_reachable)

        # The export floor is an end-of-window boundary condition, not a floor
        # that later periods' self-consumption must respect. Snapshot the base
        # floor (self-consumption + recovery target only) before the export
        # raises so the intra-period discharge rows below do not carry a raised
        # export floor into the period that follows an export window.
        base_reserve_floor = list(reserve_floor)

        # Even when a solve starts below the optimiser reserve and self-use is
        # allowed down to the hardware floor, forced battery export must still
        # respect the user's optimiser reserve once export is allowed again.
        export_reserve_floor = max(
            optimizer_reserve,
            self._configured_export_reserve_floor(),
        )
        if export_reserve_floor > self_consumption_floor:
            for t, allow_export in enumerate(p_allow_export):
                period_export_floor = max(
                    optimizer_reserve,
                    self._configured_export_reserve_floor_for_range(
                        periods[t].start,
                        periods[t].end,
                    ),
                )
                if (
                    allow_export
                    and p_mode[t] == "export"
                    and not p_manual_control[t]
                ):
                    # Cap at physically reachable SOC (0.5% buffer) so an
                    # export floor above what charging can reach cannot make
                    # the whole LP infeasible and collapse the horizon to a
                    # self-consumption hold.
                    reachable_cap = max(
                        self_consumption_floor,
                        max_reachable_soc[t + 1] - 0.005,
                    )
                    reserve_floor[t + 1] = max(
                        reserve_floor[t + 1],
                        min(period_export_floor, reachable_cap),
                    )

        # Protect only the forecast energy needed for later, higher-priced
        # household load.  The binary constraints below activate this floor
        # only when a generic battery export actually occurs, so an infeasible
        # protection target can suppress export without forcing grid charging
        # or blocking ordinary self-consumption.
        future_reservation_periods = [
            bool(
                _profitable_export_slot(t)
                and future_self_consumption_reservations[t] > 1e-6
                and not _priority_export_slot(t)
                and not _cost_neutral_export_slot(t)
                and not p_block_charge[t]
                and not p_manual_control[t]
            )
            for t in range(p_n)
        ]
        future_protected_energy_kwh = [0.0] * p_n
        for t, active in enumerate(future_reservation_periods):
            if not active:
                continue
            period_export_floor = max(
                optimizer_reserve,
                self._configured_export_reserve_floor_for_range(
                    periods[t].start,
                    periods[t].end,
                ),
            )
            future_protected_energy_kwh[t] = min(
                cap,
                period_export_floor * cap
                + future_self_consumption_reservations[t],
            )
        future_reservation_active = any(future_reservation_periods)
        future_solar_reservation_active = future_reservation_active and any(
            p_solar[t] > p_load[t] + 1e-9
            and not p_block_charge[t]
            and any(future_reservation_periods[t + 1:])
            for t in range(p_n)
        )
        future_export_budget_kwh = max(
            0.0,
            (
                soc_0 * cap
                - max(future_protected_energy_kwh, default=0.0)
            )
            * eff,
        )

        # Boundary-energy state model: power variables per period, battery energy
        # variables at period boundaries. This removes the dense cumulative SOC
        # rows that made the 48h/5min model expensive to build and solve.
        export_group_caps = self._quota_export_caps_by_group
        grouped_export_bonus = bool(export_group_caps and any(p_export_groups))
        has_export_bonus_quota = (
            export_bonus_cap_kwh is not None and export_bonus_cap_kwh > 1e-6
        ) or any(
            float(cap) > 1e-6 for cap in (export_group_caps or {}).values()
        )
        bonus_export_periods = [
            idx
            for idx, price in enumerate(p_export_bonus)
            if price > 1e-6
            and (not grouped_export_bonus or p_export_groups[idx] is not None)
        ]
        bonus_export_active = bool(
            has_export_bonus_quota and bonus_export_periods
        )
        bonus_import_active = (
            import_bonus_cap_kwh is not None
            and import_bonus_cap_kwh > 1e-6
            and any(price > 1e-6 for price in p_import_bonus)
        )
        bonus_import_periods = [
            idx for idx, price in enumerate(p_import_bonus) if price > 1e-6
        ]
        grid_charge_offset = 4 * p_n
        curtail_offset = 5 * p_n
        next_offset = 6 * p_n
        bonus_export_offset = next_offset
        if bonus_export_active:
            next_offset += p_n
        bonus_import_offset = next_offset
        if bonus_import_active:
            next_offset += p_n
        guard_all_directions = bool(
            (cost_neutral_active
             and cost_neutral_plan.forecast_natural_export_earnings_by_day)
            or getattr(self, "_prevent_simultaneous_grid_flow", False)
        )
        max_grid_kw = (
            max(0.0, self.max_grid_import_w / 1000.0)
            if self.max_grid_import_w is not None
            else 100.0
        )
        # Gross buys and sells are not independently settled at one meter.
        # Keep existing full-direction guards, but add binary columns only
        # where ordinary tariffs or eligible bonuses can reward counterflow.
        direction_columns = {}
        for t in range(p_n):
            buy = p_import[t] - (max(0., p_import_bonus[t]) if bonus_import_active else 0.)
            sell = p_export[t] + (max(0., p_export_bonus[t]) if bonus_export_active else 0.)
            # With no surplus and no battery-export permission the export
            # bound is already zero; leave such LPs continuous.
            can_export = p_solar[t] > p_load[t] or p_allow_export[t]
            if guard_all_directions or (can_export and sell > buy):
                direction_columns[t] = next_offset
                next_offset += 1
        grid_charge_cap_binary_offset = next_offset
        if grid_charge_cap_active:
            next_offset += p_n
        future_reservation_binary_offset = next_offset
        if future_reservation_active:
            next_offset += p_n
        future_solar_charge_offset = next_offset
        if future_solar_reservation_active:
            next_offset += p_n
        future_stored_energy_offset = next_offset
        if future_solar_reservation_active:
            next_offset += p_n + 1
        economic_adjustment_active = (
            self.physical_round_trip_efficiency
            > self.economic_round_trip_efficiency + 1e-9
        )
        ev_source_tracking_requested = bool(ev_plan)
        # With grid charging off, newly stored solar can fund later priority
        # export even when today's inventory costs more than that export pays.
        # Match the greedy solver's solar-charge allocation, without treating
        # a forecast surplus (or a manual grid charge) as acquired energy.
        solar_backed_priority_exports: dict[int, list[int]] = {}
        initial_solar_slots, initial_solar_output_kwh = self._initial_solar_export_budget(
            [
                _priority_export_slot(t)
                and not _cost_neutral_export_slot(t)
                and not p_manual_control[t]
                and p_mode[t] in (None, "self_use", "export")
                for t in range(p_n)
            ],
            [max(0.0, p_load[t] - p_solar[t]) * p_dt[t] for t in range(p_n)],
            allow_grid_charge=allow_grid_charge,
            has_ev_plan=bool(ev_plan),
        )
        if not allow_grid_charge and acquisition_cost_kwh > 0:
            for t in range(p_n):
                export_value = p_export[t] + p_export_bonus[t]
                if (
                    not _priority_export_slot(t)
                    or _cost_neutral_export_slot(t)
                    or p_manual_control[t]
                    or export_value + 1e-9 >= p_effective_acquisition[t]
                ):
                    continue
                earlier_solar = [
                    prior for prior in range(t)
                    if not p_manual_control[prior]
                    and p_mode[prior] in (None, "self_use")
                    and not p_block_charge[prior]
                    and p_solar[prior] > p_load[prior] + 1e-9
                    and max(0.0, p_export[prior] + p_export_bonus[prior])
                    < export_value * self.economic_round_trip_efficiency - 0.001
                ]
                if earlier_solar or t in initial_solar_slots:
                    solar_backed_priority_exports[t] = earlier_solar

        # Match ordinary below-acquisition Profit Max export to actual later
        # refill, in delivered kWh. The LP owns both battery and EV lanes.
        refill_pairs: list[tuple[int, int, str]] = []
        if self.terminal_weight == 0.3 and acquisition_cost_kwh > 0:
            refill_costs = [(math.inf, math.inf)] * p_n
            for t in range(p_n):
                if (not p_price_valid_slots[t] or p_block_charge[t] or p_manual_control[t]
                        or p_priority_export[t] or p_mode[t] not in (None, "charge", "self_use")):
                    continue
                grid_cost = max(0.0, p_import[t]) if allow_grid_charge and p_grid_charge_allowed[t] else math.inf
                solar_cost = (max(0.0, p_export[t] + p_export_bonus[t])
                              if p_solar[t] > p_load[t] + 1e-9 else math.inf)
                refill_costs[t] = grid_cost, solar_cost
            for t in range(p_n):
                if (not p_allow_export[t] or not p_price_valid_slots[t] or p_manual_control[t]
                        or _cost_neutral_export_slot(t) or _priority_export_slot(t)
                        or p_mode[t] not in (None, "export")
                        or not 0.001 < p_export[t] < p_effective_acquisition[t]):
                    continue
                limit = p_export[t] * self.economic_round_trip_efficiency
                for future in range(t + 1, p_n):
                    grid_cost, solar_cost = refill_costs[future]
                    if grid_cost < limit:
                        refill_pairs.append((t, future, "grid"))
                    elif (bonus_import_active and p_import_bonus[future] > 0
                          and max(0.0, grid_cost - p_import_bonus[future]) < limit):
                        refill_pairs.append((t, future, "rebate"))
                    if solar_cost < limit:
                        refill_pairs.append((t, future, "solar"))
        # A below-reserve battery can buy credited energy before a later
        # premium export. Link such exports to the same bounded refill ledger
        # as the other economic exceptions, rather than treating the entire
        # battery inventory as cheap whenever a tariff advertises a rebate.
        credited_recovery_exports: set[int] = set()
        if (
            soc_0 < self.backup_reserve and bonus_import_active
            and allow_grid_charge and acquisition_cost_kwh > 0
        ):
            import_caps = self._quota_import_caps_by_group
            grouped = bool(import_caps and any(p_import_groups))
            credited_charges = [
                (t, max(0.0, p_import[t] - p_import_bonus[t]))
                for t in bonus_import_periods
                if p_price_valid_slots[t] and p_grid_charge_allowed[t] and not p_block_charge[t]
                and not p_manual_control[t] and not _priority_export_slot(t)
                and p_mode[t] in (None, "charge")
                and (not grouped or import_caps.get(p_import_groups[t] or "", 0.0) > 1e-6)
            ]
            for t in range(p_n) if credited_charges else ():
                export_value = p_export[t] + p_export_bonus[t]
                priority = _priority_export_slot(t)
                if (not p_allow_export[t] or not p_price_valid_slots[t] or p_manual_control[t]
                        or _cost_neutral_export_slot(t) or p_mode[t] not in (None, "export")
                        or not (priority or p_export_bonus[t] > 1e-6)
                        or not 0.001 < export_value < p_effective_acquisition[t]
                        or (priority and export_value >= future_priority_recharge_cost[t])):
                    continue
                max_refill_price = export_value * self.economic_round_trip_efficiency
                for prior, net_price in credited_charges:
                    if prior >= t:
                        break
                    if net_price < max_refill_price:
                        refill_pairs.append((t, prior, "rebate"))
                        credited_recovery_exports.add(t)
        refill_by_export: dict[int, list[int]] = {}
        refill_by_charge: dict[int, list[int]] = {}
        solar_refill: dict[int, list[int]] = {}
        grid_refill: dict[int, list[int]] = {}
        rebate_refill: dict[int, list[int]] = {}
        for index, (export, charge, source) in enumerate(refill_pairs):
            refill_by_export.setdefault(export, []).append(index)
            refill_by_charge.setdefault(charge, []).append(index)
            (solar_refill if source == "solar" else grid_refill).setdefault(charge, []).append(index)
            if source == "rebate":
                rebate_refill.setdefault(charge, []).append(index)
        battery_to_grid_active = (
            cost_neutral_active
            or economic_adjustment_active
            or future_reservation_active
            or ev_source_tracking_requested
            or bool(solar_backed_priority_exports)
            or bool(refill_pairs)
        )
        battery_to_grid_offset = next_offset
        if battery_to_grid_active:
            # Split battery-to-grid discharge from battery-to-home output when
            # Cost Neutral needs settlement accounting or a higher learned
            # physical RTE needs the legacy economic hurdle. Cold-start/default
            # solves retain the previous model size and exact objective.
            next_offset += p_n

        # EV charging shares the site import limit with the battery. Modeling
        # it as a decision variable lets the LP place the car in the cheapest
        # slots instead of the battery plan silently over-committing headroom
        # the car will take anyway. Solves with no EV demand keep the previous
        # model size exactly.
        ev_plans_lp = (
            [plan for plan in ev_plan if plan is not None]
            if isinstance(ev_plan, (list, tuple))
            else ([ev_plan] if ev_plan is not None else [])
        )
        overlap_by_vehicle = {}
        for vehicle, plan in enumerate(tuple(ev_plans_lp)):
            if plan.smart_overlap is not None:
                overlap_by_vehicle[vehicle] = len(ev_plans_lp)
                ev_plans_lp.append(plan.smart_overlap)
        p_ev_max_by_vehicle = [
            ev_charge_bounds_kw(
                plan,
                [(period.start, period.end) for period in periods],
            )
            for plan in ev_plans_lp
        ]
        # Optional current power is admitted only in the preference solve.
        p_ev_required_max_by_vehicle = [list(values) for values in p_ev_max_by_vehicle]
        for vehicle, plan in enumerate(ev_plans_lp):
            if p_ev_max_by_vehicle[vehicle] and periods[0].start == 0 and periods[0].end == 1:
                p_ev_max_by_vehicle[vehicle][0] = max(
                    p_ev_max_by_vehicle[vehicle][0], plan.opportunity_power_kw,
                    plan.current_economic_solar[0] if plan.current_economic_solar else 0.0,
                )
        # A reduced source envelope can make the slot unusable, but cannot
        # lower the charger's minimum. Keep the deadline row to record unmet
        # demand when the minimum and upper bound force EV power to zero.
        p_ev_min_power_by_vehicle = [
            [plan.min_power_kw] * p_n for plan in ev_plans_lp
        ]
        for vehicle, plan in enumerate(ev_plans_lp):
            if plan.opportunity_power_kw > 1e-6 and p_ev_min_power_by_vehicle[vehicle]:
                p_ev_min_power_by_vehicle[vehicle][0] = min(
                    plan.opportunity_min_power_kw or plan.min_power_kw,
                    plan.current_economic_solar[1] if plan.current_economic_solar else math.inf,
                )
        p_ev_allow_grid = [
            [all(plan.allow_grid[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]
        p_ev_allow_solar = [
            [all(plan.allow_solar[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]
        p_ev_allow_battery = [
            [all(plan.allow_battery[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]
        # Do not use the AC balance's grid-import offset to shift house
        # demand to the grid for a pure priority-Solar EV opportunity. Native
        # battery charging is DC-side and does not consume this AC room.
        if (native_ac_output_limit_active and p_import[0] > 0
                and periods[0].start == 0 and periods[0].end == 1):
            solar_ac_room_kw = max(0., native_ac_output_limit_kw - p_load[0])
            for vehicle, plan in enumerate(ev_plans_lp):
                if (plan.optional_only and plan.solar_priority_now
                        and not p_ev_allow_grid[vehicle][0] and not p_ev_allow_battery[vehicle][0]):
                    p_ev_max_by_vehicle[vehicle][0] = min(
                        p_ev_max_by_vehicle[vehicle][0], solar_ac_room_kw,
                    )
        p_ev_min_start_soc = [
            [max(plan.min_start_soc[period.start:period.end], default=0.0) for period in periods]
            for plan in ev_plans_lp
        ]
        p_ev_battery_floor_soc = [
            [
                max(
                    plan.battery_floor_soc[period.start:period.end],
                    default=0.0,
                )
                for period in periods
            ]
            for plan in ev_plans_lp
        ]
        p_ev_stop_at_floor = [
            [any(plan.stop_at_battery_floor[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]

        def ev_stop_floor_soc(vehicle: int, t: int) -> float:
            floor = p_ev_battery_floor_soc[vehicle][t]
            return min(1.0, floor + .001) if floor > 0.0 and p_ev_stop_at_floor[vehicle][t] else 0.0

        p_ev_preserve_battery = [
            [any(plan.preserve_home_battery[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]
        p_ev_limit_grid_import = [
            [any(plan.limit_grid_import[period.start:period.end]) for period in periods]
            for plan in ev_plans_lp
        ]
        p_ev_allow_min_start_solar_exception = [
            [
                any(
                    plan.allow_min_start_solar_exception[
                        period.start:period.end
                    ]
                )
                for period in periods
            ]
            for plan in ev_plans_lp
        ]
        p_ev_solar_battery_reserve_kw = [
            [
                max(
                    plan.solar_battery_reserve_kw[period.start:period.end],
                    default=0.0,
                )
                for period in periods
            ]
            for plan in ev_plans_lp
        ]
        usable = [
            index
            for index, capability in enumerate(p_ev_max_by_vehicle)
            if any(power > 1e-6 for power in capability)
        ]
        p_ev_required_max_by_vehicle = [p_ev_required_max_by_vehicle[index] for index in usable]
        overlap_by_vehicle = {
            usable.index(vehicle): usable.index(branch)
            for vehicle, branch in overlap_by_vehicle.items()
            if vehicle in usable and branch in usable
        }
        overlap_branches = set(overlap_by_vehicle.values())
        overlap_primary = {branch: vehicle for vehicle, branch in overlap_by_vehicle.items()}
        overlap_lane_ids = overlap_branches | overlap_by_vehicle.keys()
        ev_plans_lp = [ev_plans_lp[index] for index in usable]
        p_ev_max_by_vehicle = [p_ev_max_by_vehicle[index] for index in usable]
        p_ev_min_power_by_vehicle = [
            p_ev_min_power_by_vehicle[index] for index in usable
        ]
        p_ev_allow_grid = [p_ev_allow_grid[index] for index in usable]
        p_ev_allow_solar = [p_ev_allow_solar[index] for index in usable]
        p_ev_allow_battery = [p_ev_allow_battery[index] for index in usable]
        p_ev_min_start_soc = [p_ev_min_start_soc[index] for index in usable]
        p_ev_battery_floor_soc = [
            p_ev_battery_floor_soc[index] for index in usable
        ]
        p_ev_stop_at_floor = [p_ev_stop_at_floor[index] for index in usable]
        p_ev_preserve_battery = [
            p_ev_preserve_battery[index] for index in usable
        ]
        p_ev_limit_grid_import = [
            p_ev_limit_grid_import[index] for index in usable
        ]
        p_ev_allow_min_start_solar_exception = [
            p_ev_allow_min_start_solar_exception[index] for index in usable
        ]
        p_ev_solar_battery_reserve_kw = [
            p_ev_solar_battery_reserve_kw[index] for index in usable
        ]

        def grid_only_needs_hold(vehicle: int, t: int) -> bool:
            period = periods[t]
            plan = ev_plans_lp[vehicle]
            return (cost_neutral_active and not period.manual_control
                    and plan.vehicle_id in {"shared_ev_profile_a", "shared_ev_profile_b"}
                    and plan.window_source[period.start].startswith("grid_")
                    and p_ev_allow_grid[vehicle][t] and not p_ev_allow_battery[vehicle][t])

        # One delivery stage per (vehicle, deadline). Modeling vehicles
        # separately is the point: an aggregate block summed both chargers'
        # capability into every overlapping slot, so the solver could plan
        # 2x a single car's rate where only one car would really charge, and
        # could satisfy one car's deadline with another car's charger.
        ev_stages = [
            (vehicle, stage_slot, stage_kwh)
            for vehicle, plan in enumerate(ev_plans_lp)
            if vehicle not in overlap_branches
            for stage_slot, stage_kwh in plan.staged_requirements
        ]
        ev_optional_plans = [
            (vehicle, plan) for vehicle, plan in enumerate(ev_plans_lp)
            if plan.optional_only or any(plan.opportunistic_slots)
        ]
        def is_opportunistic_period(vehicle: int, t: int) -> bool:
            plan = ev_plans_lp[vehicle]
            return plan.optional_only or bool(
                plan.opportunistic_slots and plan.opportunistic_slots[periods[t].start]
            )
        smart_targets = {
            vehicle: plan.energy_needed_kwh for vehicle, plan in enumerate(ev_plans_lp)
            if plan.energy_needed_kwh > 1e-6 and vehicle not in overlap_branches
        }
        smart_deadlines = {v: max(slot for slot, _ in ev_plans_lp[v].staged_requirements)
                           for v in smart_targets}
        mixed_priority = {
            v for v, plan in ev_optional_plans if v in smart_targets
            and is_opportunistic_period(v, 0) and plan.opportunity_power_kw > 1e-6
            and (plan.charge_now or plan.solar_priority_now)
        }
        physical_ev_caps = {
            vehicle: plan.physical_energy_cap_kwh for vehicle, plan in enumerate(ev_plans_lp)
            if plan.physical_energy_cap_kwh is not None and vehicle not in overlap_branches
        }
        overlapping_periods = {
            vehicle: {t for t, power in enumerate(p_ev_max_by_vehicle[branch]) if power > 1e-6}
            for vehicle, branch in overlap_by_vehicle.items()
        }
        for vehicle, plan in ev_optional_plans:
            minimum = plan.forecast_opportunity_min_power_kw
            if minimum is not None:
                # The merged future policy owns its minimum whether or not
                # Smart also has a window here. Slot zero uses live limits.
                for t, period in enumerate(periods):
                    if period.start > 0 and is_opportunistic_period(vehicle, t):
                        p_ev_min_power_by_vehicle[vehicle][t] = minimum

        def vehicle_lanes(vehicle: int) -> tuple[int, ...]:
            branch = overlap_by_vehicle.get(vehicle)
            return (vehicle, branch) if branch is not None else (vehicle,)
        ev_charge_active = bool(ev_stages or ev_optional_plans)
        ev_price_gates = [
            (vehicle, t, plan.price_soc_gate[period.start], plan)
            for vehicle, plan in ev_optional_plans
            for t, period in enumerate(periods)
            if period.start < len(plan.price_soc_gate)
            and plan.price_soc_gate[period.start] and p_ev_max_by_vehicle[vehicle][t] > 1e-6
        ]
        n_ev_vehicles = len(ev_plans_lp) if ev_charge_active else 0
        ev_charge_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_shortfall_offset = next_offset
        if ev_charge_active:
            next_offset += len(ev_stages)

        ev_grid_source_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_solar_source_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_battery_source_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_on_binary_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_start_binary_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_battery_available_binary_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n
        ev_solar_exception_binary_offset = next_offset
        if ev_charge_active:
            next_offset += n_ev_vehicles * p_n

        price_gate_slots = {(vehicle, t) for vehicle, t, _, _ in ev_price_gates}
        ev_solar_fallback_columns = {
            (v, t): next_offset + i
            for i, (v, t) in enumerate(
                (v, t) for v, plan in ev_optional_plans
                for t, period in enumerate(periods)
                if p_ev_max_by_vehicle[v][t] > 1e-6 and (
                    (period.start == 0 and period.end == 1 and plan.current_economic_solar is not None
                     and plan.opportunity_power_kw > 1e-6 and is_opportunistic_period(v, t))
                    or (period.start > 0 and plan.solar_fallback_policy is not None
                        and plan.solar_fallback_slots and plan.solar_fallback_slots[period.start]
                        and p_solar[t] > p_load[t] and (plan.solar_economic_alternative
                            or (v, t) in price_gate_slots or ev_stop_floor_soc(v, t) > 0.0))
                )
            )
        }
        next_offset += len(ev_solar_fallback_columns)

        # Restrict paid Smart startup source combinations to the two routes
        # the existing controller can actually start. Allocate columns only
        # for plans and periods where battery-powered startup is relevant.
        ev_boost_start_columns = {}
        boost_reference = _SMART_BOOST_REFERENCE.get()
        boost_budgets: dict[tuple[int, int], tuple[float, float]] = {}
        boost_source_slots: dict[tuple[int, int], float] = {}
        boost_source_budgets: dict[tuple[int, int], tuple[float, float]] = {}

        def boost_floor_kwh(vehicle: int, t: int, cutoff: float) -> float:
            return min(1., max(
                cutoff, self.backup_reserve,
                p_ev_min_start_soc[vehicle][t], p_ev_battery_floor_soc[vehicle][t],
            ) + 1e-5) * cap

        if isinstance(boost_reference, OptimizerResult):
            ref_actions = boost_reference.schedule.actions
            ref_open_energy = [soc_0 * cap]
            for idx, action in enumerate(ref_actions):
                # Schedule SOC is rounded. Use the rendered power ledger so
                # rounding near the threshold cannot authorize a pilot.
                ref_open_energy.append(min(cap, max(0., ref_open_energy[-1] + self.dt_hours / 1000 * (
                    action.battery_charge_w * eff - (
                        boost_reference._projection_discharge_w[idx]
                        if len(boost_reference._projection_discharge_w) == n else action.battery_discharge_w
                    ) / eff
                ))))
            ref_ev_grid = [0.] * n
            for sources in boost_reference.ev_source_by_vehicle_w.values():
                for i, watts in enumerate(sources["grid"]):
                    ref_ev_grid[i] += watts
            for vehicle, plan in enumerate(ev_plans_lp):
                if plan.smart_boost_cutoff_soc is None:
                    continue
                ref_ev_battery = boost_reference.ev_source_by_vehicle_w.get(plan.vehicle_id, {}).get("battery", ())
                for t, period in enumerate(periods):
                    start, end = period.start, period.end
                    floor = boost_floor_kwh(vehicle, t, plan.smart_boost_cutoff_soc)
                    discharge_kw = (ref_open_energy[start] - floor) * eff / p_dt[t]
                    if discharge_kw < p_ev_min_power_by_vehicle[vehicle][t]:
                        continue
                    # Replace only this vehicle's reference draw; household
                    # and other EV demands were already using this battery.
                    ref_other_draw_kw = math.fsum(
                        max(0., ref_actions[i].battery_discharge_w
                            - (ref_ev_battery[i] if ref_ev_battery else 0.))
                        for i in range(start, end)
                    ) / (1000 * period.slot_count)
                    if discharge_kw + 1e-7 < ref_other_draw_kw + p_ev_min_power_by_vehicle[vehicle][t]:
                        continue
                    non_ev_grid_kw = math.fsum(
                        max(0., boost_reference.grid_import_w[i] - ref_ev_grid[i])
                        for i in range(start, end)
                    ) / (1000 * period.slot_count)
                    boost_budgets[vehicle, t] = (discharge_kw, non_ev_grid_kw)
        for vehicle in range(n_ev_vehicles):
            cutoff = ev_plans_lp[vehicle].smart_boost_cutoff_soc
            if cutoff is None or ev_plans_lp[vehicle].optional_only:
                continue
            for t in range(p_n):
                if (p_ev_allow_battery[vehicle][t] and not p_ev_preserve_battery[vehicle][t]
                        and p_ev_max_by_vehicle[vehicle][t] > 1e-9
                        and not is_opportunistic_period(vehicle, t)):
                    floor_kwh = min(1., max(cutoff, self.backup_reserve,
                        p_ev_battery_floor_soc[vehicle][t]) + 1e-5) * cap
                    boost_source_slots[vehicle, t] = floor_kwh
                    if isinstance(boost_reference, OptimizerResult) and boost_reference.lp_stats.get("mode_converged"):
                        period = periods[t]
                        # The reference cannot use the guarded EV battery route.
                        # Consume only the power and energy left after its site use.
                        exact_w = boost_reference._projection_discharge_w
                        budget_kw = min(
                            min(self.max_discharge_kw,
                                (ref_open_energy[i] - floor_kwh) * eff / self.dt_hours)
                            - (exact_w[i] if len(exact_w) == n else ref_actions[i].battery_discharge_w) / 1000.
                            for i in range(period.start, period.end)
                        )
                        non_ev_grid_kw = min(
                            max(0., boost_reference.grid_import_w[i] - ref_ev_grid[i]) / 1000.
                            for i in range(period.start, period.end)
                        )
                        if budget_kw > 1e-6:
                            boost_source_budgets[vehicle, t] = (budget_kw, non_ev_grid_kw)
                if (p_import[t] > 0 and p_ev_allow_battery[vehicle][t]
                        and not p_ev_preserve_battery[vehicle][t]
                        and not p_ev_limit_grid_import[vehicle][t]
                        and p_ev_min_power_by_vehicle[vehicle][t] > 0
                        and p_ev_max_by_vehicle[vehicle][t] > 1e-9
                        and not is_opportunistic_period(vehicle, t)):
                    ev_boost_start_columns[vehicle, t] = (next_offset, next_offset + 1)
                    next_offset += 2
        boost_source_columns = {key: next_offset + idx for idx, key in enumerate(boost_source_budgets)}
        next_offset += len(boost_source_columns)

        # At a positive recovery-only tariff, forecast Solar takes priority
        # if it can reach the charger's minimum. Keep ordinary opportunity
        # and free/negative tariff selection unchanged.
        # Use opening battery SoC, not battery charge the solver could choose
        # to divert from the EV in the same period. None records that the
        # parallel reserve still leaves enough PV even below the start floor.
        solar_priority_price_ceiling = {}
        for v, t, gate, plan in ev_price_gates:
            if (t == 0 or gate != -1 or not plan.solar_priority_recovery_slots
                    or not plan.solar_priority_recovery_slots[periods[t].start]
                    or plan.solar_fallback_policy is None or (v, t) not in ev_solar_fallback_columns):
                continue
            threshold = p_ev_min_power_by_vehicle[v][t]
            start_soc, floor_soc, buffer_kw, parallel, reserve = plan.solar_fallback_policy
            available = max(0., p_solar[t] - p_load[t] - buffer_kw)
            if available + 1e-8 < threshold:
                continue
            minimum_soc = max(start_soc, min(1.0, floor_soc + .001) if floor_soc > 0.0 and not parallel else 0.0)
            solar_priority_price_ceiling[v, t] = (
                None if minimum_soc == 0.0 or (parallel and available - reserve + 1e-8 >= threshold)
                else minimum_soc * cap
            )

        # Unless Solar may compete or has recovery-slot priority, it can
        # replace Price only when Price fails its EV-SoC gate OR its house
        # battery floor. Use a branch witness only where both reasons exist.
        solar_price_floor = {
            (v, t): floor * cap
            for v, t in ev_solar_fallback_columns
            if t > 0 and not ev_plans_lp[v].solar_economic_alternative
            and (v, t) not in solar_priority_price_ceiling
            and (floor := ev_stop_floor_soc(v, t)) > 0.0
        }
        solar_price_floor_columns = {
            key: next_offset + i
            for i, key in enumerate(key for key in solar_price_floor if key in price_gate_slots)
        }
        next_offset += len(solar_price_floor_columns)

        # Cost Neutral needs a physical mode witness because the public action
        # builder naturally absorbs solar surplus whenever no explicit charge
        # or export command survives. Keep this disjunction scoped to Cost
        # Neutral; Profit Max and ordinary cost solves retain their existing
        # model and aggregation.
        cost_neutral_mode_periods = [
            t
            for t in range(p_n)
            if p_cost_neutral[t]
            and p_mode[t] in (None, "self_use", "export")
        ]
        cost_neutral_natural_periods = [
            t
            for t in cost_neutral_mode_periods
            if p_mode[t] in (None, "self_use")
        ]
        cost_neutral_export_mode_offset = next_offset
        if cost_neutral_active:
            next_offset += p_n
        cost_neutral_charge_mode_offset = next_offset
        if cost_neutral_active:
            next_offset += p_n
        cost_neutral_surplus_offset = next_offset
        if cost_neutral_active and ev_charge_active:
            next_offset += p_n
        cost_neutral_surplus_sign_offset = next_offset
        if cost_neutral_active and ev_charge_active:
            next_offset += p_n
        cost_neutral_min_surplus_offset = next_offset
        if cost_neutral_active and ev_charge_active:
            next_offset += p_n
        cost_neutral_min_power_offset = next_offset
        if cost_neutral_active and ev_charge_active:
            next_offset += p_n
        cost_neutral_min_capacity_offset = next_offset
        if cost_neutral_active and ev_charge_active:
            next_offset += p_n
        cost_neutral_saturation_offset = next_offset
        if cost_neutral_active and not ev_charge_active:
            next_offset += p_n

        # One switch per settlement day makes the total-credit constraint
        # conditional on discretionary battery export. With no such export,
        # unavoidable solar earnings remain completely unrestricted.
        cost_neutral_final_solar_days = [
            day for day in cost_neutral_days
            if day in cost_neutral_plan.forecast_natural_export_earnings_by_day
        ] if cost_neutral_active else []
        cost_neutral_day_export_offset = next_offset
        next_offset += len(cost_neutral_final_solar_days)

        # Allocate cumulative stored energy across marginal bands. The
        # objective fills descending bands in order; an upward step at an
        # independently configurable cutoff needs one additional binary.
        ev_value_bands = {}
        ev_required_value_bands = {}
        ev_value_steps = []
        for vehicle, plan in ev_optional_plans:
            bands = plan.opportunistic_value_bands
            if not bands:
                continue
            ev_value_bands[vehicle] = tuple(
                (next_offset + index, energy, value / plan.charge_efficiency)
                for index, (energy, value) in enumerate(bands)
            )
            next_offset += len(bands)

        # For a mixed plan, debit the value of energy used by Smart before
        # crediting the value at the final SoC. Both fill the same physical
        # curve; the net reward is for the later energy only.
        for vehicle, bands in ev_value_bands.items():
            if ev_plans_lp[vehicle].optional_only:
                continue
            ev_required_value_bands[vehicle] = tuple(
                (next_offset + i, energy, value)
                for i, (_, energy, value) in enumerate(bands)
            )
            next_offset += len(bands)

        def add_value_steps(bands, *, always: bool):
            nonlocal next_offset
            for index in range(1, len(bands)):
                if always or bands[index][2] > bands[index - 1][2]:
                    ev_value_steps.append((next_offset, bands[:index], bands[index:]))
                    next_offset += 1
        for bands in ev_value_bands.values():
            add_value_steps(bands, always=False)
        for bands in ev_required_value_bands.values():
            add_value_steps(bands, always=True)

        smart_excess_columns = {vehicle: next_offset + i for i, vehicle in enumerate(smart_targets)}
        next_offset += len(smart_excess_columns)
        smart_used_columns = {
            vehicle: next_offset + i
            for i, vehicle in enumerate(sorted(overlap_by_vehicle.keys() | mixed_priority))
        }
        next_offset += len(smart_used_columns)
        refill_pair_offset = next_offset
        next_offset += len(refill_pairs)
        smart_solar_credit = _SMART_SOLAR_GRID_REFERENCE.get()
        guarded_solar_starts = {
            (v, t) for v, plan in enumerate(ev_plans_lp) for t, period in enumerate(periods)
            if t > 0 and _smart_solar_start_floor(plan, period.start)
        } if smart_solar_credit else set()
        solar_credit_offset = next_offset
        solar_credit_horizon = max((t for _, t in guarded_solar_starts), default=-1) + 1
        max_earlier_charge_kwh = [0.0]
        for hours in p_dt[:max(0, solar_credit_horizon - 1)]:
            max_earlier_charge_kwh.append(max_earlier_charge_kwh[-1] + hours * self.max_charge_kw * eff)
        next_offset += solar_credit_horizon
        energy_offset = next_offset
        num_vars = energy_offset + p_n + 1

        def grid_import_var(t: int) -> int:
            return t

        def grid_export_var(t: int) -> int:
            return p_n + t

        def charge_var(t: int) -> int:
            return 2 * p_n + t

        def discharge_var(t: int) -> int:
            return 3 * p_n + t

        def grid_charge_var(t: int) -> int:
            return grid_charge_offset + t

        def curtail_var(t: int) -> int:
            return curtail_offset + t

        def bonus_export_var(t: int) -> int:
            return bonus_export_offset + t

        def bonus_import_var(t: int) -> int:
            return bonus_import_offset + t

        def energy_var(t: int) -> int:
            return energy_offset + t

        def grid_charge_cap_binary_var(t: int) -> int:
            return grid_charge_cap_binary_offset + t

        def future_reservation_binary_var(t: int) -> int:
            return future_reservation_binary_offset + t

        def future_solar_charge_var(t: int) -> int:
            return future_solar_charge_offset + t

        def future_stored_energy_var(t: int) -> int:
            return future_stored_energy_offset + t

        def battery_to_grid_var(t: int) -> int:
            return battery_to_grid_offset + t

        def ev_charge_var(vehicle: int, t: int) -> int:
            return ev_charge_offset + vehicle * p_n + t

        def ev_shortfall_var(stage: int = 0) -> int:
            return ev_shortfall_offset + stage

        def ev_grid_source_var(vehicle: int, t: int) -> int:
            return ev_grid_source_offset + vehicle * p_n + t

        def ev_solar_source_var(vehicle: int, t: int) -> int:
            return ev_solar_source_offset + vehicle * p_n + t

        def ev_battery_source_var(vehicle: int, t: int) -> int:
            return ev_battery_source_offset + vehicle * p_n + t

        def ev_on_var(vehicle: int, t: int) -> int:
            return ev_on_binary_offset + vehicle * p_n + t

        def ev_start_var(vehicle: int, t: int) -> int:
            return ev_start_binary_offset + vehicle * p_n + t

        def ev_battery_available_var(vehicle: int, t: int) -> int:
            return ev_battery_available_binary_offset + vehicle * p_n + t

        def ev_solar_exception_var(vehicle: int, t: int) -> int:
            return ev_solar_exception_binary_offset + vehicle * p_n + t

        def cost_neutral_export_mode_var(t: int) -> int:
            return cost_neutral_export_mode_offset + t

        def cost_neutral_charge_mode_var(t: int) -> int:
            return cost_neutral_charge_mode_offset + t

        def cost_neutral_surplus_var(t: int) -> int:
            return cost_neutral_surplus_offset + t

        def cost_neutral_surplus_sign_var(t: int) -> int:
            return cost_neutral_surplus_sign_offset + t

        def cost_neutral_min_surplus_var(t: int) -> int:
            return cost_neutral_min_surplus_offset + t

        def cost_neutral_min_power_var(t: int) -> int:
            return cost_neutral_min_power_offset + t

        def cost_neutral_min_capacity_var(t: int) -> int:
            return cost_neutral_min_capacity_offset + t

        def cost_neutral_saturation_var(t: int) -> int:
            return cost_neutral_saturation_offset + t

        def cost_neutral_day_export_var(day: str) -> int:
            return cost_neutral_day_export_offset + cost_neutral_final_solar_days.index(day)

        def ev_stage_credit(plan: EVChargePlan, stage_slot: int, t: int) -> float:
            """Return period ``t``'s energy coefficient toward a stage.

            A period that straddles the stage's deadline counts only for the
            slots that fall inside it, so coarsened periods cannot smuggle
            post-deadline energy into a deadline that has already passed.
            """
            period = periods[t]
            span = max(1, period.end - period.start)
            inside = max(0, min(period.end, stage_slot + 1) - period.start)
            if inside <= 0:
                return 0.0
            nominal = p_dt[t] / span
            hours = sum(ev_slot_usable_hours(plan, slot, nominal)
                        for slot in range(period.start, period.start + inside))
            return hours * plan.charge_efficiency

        def ev_delivered_per_kw(plan: EVChargePlan, lane: int, t: int) -> float:
            # Only Smart stops at the departure. Keep the site power balance
            # at the executable rate, but account for usable time in EV kWh.
            period = periods[t]
            hours = p_dt[t]
            if not is_opportunistic_period(lane, t):
                nominal = hours / period.slot_count
                hours = sum(ev_slot_usable_hours(plan, slot, nominal)
                            for slot in range(period.start, period.end))
            return hours * plan.charge_efficiency

        # === Objective function: cost minimization ===
        # minimize SUM(import_price * grid_import - export_price * grid_export) * dt
        c = [0.0] * num_vars
        # Tiny time-preference epsilon to break LP degeneracy.  When multiple
        # timesteps have the same price (e.g. flat TOU rate across a window),
        # the LP is indifferent about which ones to use and HiGHS may scatter
        # actions across non-contiguous timesteps (charge-SC-charge-SC…).
        # Adding a monotonic epsilon concentrates actions into contiguous blocks:
        #   - Exports: prefer earlier (decreasing eps) → discharge first, then SC
        #   - Imports/charging: depends on whether a SOC deadline is binding
        # 1e-7 per step is ~5e-5 across 576 steps — negligible vs real prices.
        eps = 1e-7

        # Deadline mode: when pre_window_soc_target is binding (e.g. must reach
        # 100% before today's Flow Power Happy Hour), flip the import bias so
        # ties resolve to EARLIER charging. Without an explicit deadline, keep
        # the prefer-later default so rolling solves cannot reverse charge timing
        # merely because SOC crossed a reserve-proximity threshold.
        deadline_mode = (
            allow_grid_charge
            and self.pre_window_slot is not None
            and self.pre_window_slot > 0
            and self.pre_window_soc_target > 0.0
        )
        # ...but only from the point where forecast solar can no longer help.
        # A Charge By Time target armed in the evening resolves to the next
        # day, so an unconditional earliest-first bias commits the whole grid
        # top-up before an entire forecast solar day — at identical cost, yet
        # no later re-solve can cancel it when solar over-delivers.
        deadline_earliest_from = (
            self._deadline_import_bias_start(
                periods=periods,
                solar=p_solar,
                load=p_load,
                dt_hours=p_dt,
                charge_pinned=charge_pinned_periods,
                n=n,
            )
            if deadline_mode
            else 0
        )

        # Pre-compute free charging bonus: use median non-free import price
        # so the LP sees free charging as "saving" that future import cost.
        # See use_per_kwh_terminal field: legacy form divides by `cap` (a unit
        # error; attenuates the bonus to noise on large batteries), corrected
        # form drops the `/cap`. _build_schedule has a hard override that
        # forces max charge during 0c periods regardless of solver output —
        # the corrected coefficient just lets the LP arrive at the same
        # answer through its own economics.
        _nonzero_prices = sorted(p for p in p_import if p > 0.01)
        _terminal_unit_divisor = 1.0 if self.use_per_kwh_terminal else cap
        _free_charge_bonus = (
            _nonzero_prices[len(_nonzero_prices) // 2] * eff / _terminal_unit_divisor
            if _nonzero_prices else 0.0
        )
        cost_neutral_free_charge_tiebreak = cost_neutral_active and any(
            price <= 0.001 for price in p_import
        )
        charging_tiebreak_objective = [0.0] * num_vars
        tariff_timing_bias: dict[int, float] = {}
        prefer_economic_solar = any(plan.solar_economic_alternative for _, plan in ev_optional_plans)

        # The two tie-break branches below share one epsilon scale, so without
        # an offset they interleave: the pre-bias branch costs eps*(p_n - t),
        # which falls to eps*(p_n - deadline_earliest_from + 1) just before the
        # bias start, while the post-bias branch costs eps*t there. Whenever
        # the bias start sits past the midpoint of the period array - the
        # normal case for an evening-armed next-day deadline, because tiered
        # aggregation puts the boundary in the last third - the cheapest import
        # period in the whole horizon is the one immediately *before* the bias
        # start, so the LP packs the top-up backwards from it instead of
        # forwards from it. Lifting the pre-bias branch clear of the post-bias
        # range keeps both orderings but makes every post-bias period strictly
        # cheaper than every pre-bias one, which is what the bias start means.
        pre_bias_import_eps_offset = (
            p_n if (deadline_mode and deadline_earliest_from > 0) else 0
        )

        for t in range(p_n):
            # Import/charge tie-breaker: prefer EARLIER once a binding deadline
            # can no longer be served by forecast solar, prefer LATER otherwise
            # (see deadline_mode comment above).
            prefer_earlier_import = (
                deadline_mode and t >= deadline_earliest_from
            )
            import_eps = eps * (
                t
                if prefer_earlier_import
                else (p_n - t) + pre_bias_import_eps_offset
            )
            free_charge_tiebreak_slot = (
                cost_neutral_free_charge_tiebreak and p_import[t] <= 0.001
            )
            c[grid_import_var(t)] = (
                p_import[t] + (0.0 if free_charge_tiebreak_slot else import_eps)
            ) * p_dt[t]
            if prefer_economic_solar and not free_charge_tiebreak_slot:
                tariff_timing_bias[grid_import_var(t)] = import_eps * p_dt[t]
            # Prefer direct grid supply over a price-identical battery cycle.
            # This is only a deterministic tie-breaker (0.001 c/kWh per side),
            # not a degradation-cost model.
            if not free_charge_tiebreak_slot:
                c[charge_var(t)] += 1e-5 * p_dt[t]
            if (
                disable_idle and ev_charge_active and allow_grid_charge
                and p_grid_charge_allowed[t] and p_price_valid_slots[t] and not p_block_charge[t]
                and not cost_neutral_active
                and p_import[t] > NO_IDLE_EV_CHARGE_PREFERENCE_PER_KWH
                and any(
                    p_ev_max_by_vehicle[vehicle][t] > 1e-9
                    and p_ev_allow_grid[vehicle][t] and p_ev_allow_battery[vehicle][t]
                    and not p_ev_preserve_battery[vehicle][t]
                    for vehicle in range(n_ev_vehicles)
                )
            ):
                # With No Idle, tie-break in favour of charging while the EV
                # can draw rather than depleting the ESS before later charging.
                c[charge_var(t)] -= NO_IDLE_EV_CHARGE_PREFERENCE_PER_KWH * p_dt[t]
            c[discharge_var(t)] += 1e-5 * p_dt[t]
            if economic_adjustment_active:
                physical_rte = max(self.physical_round_trip_efficiency, 1e-9)
                economic_loss_fraction = max(
                    0.0,
                    1.0 - self.economic_round_trip_efficiency / physical_rte,
                )
                # Discount the avoided-import value of all battery output to
                # the conservative economic RTE. The battery-to-grid split
                # then substitutes actual export value for home import value.
                c[discharge_var(t)] += (
                    p_import[t] * economic_loss_fraction * p_dt[t]
                )
                effective_export_value = p_export[t] + p_export_bonus[t]
                c[battery_to_grid_var(t)] += (
                    (effective_export_value - p_import[t])
                    * economic_loss_fraction
                    * p_dt[t]
                )
            export_eps = eps * (p_n - t)
            if cost_neutral_active:
                # A binding earnings cap makes equal-credit export plans
                # economically equivalent. Keep the earlier-slot preference
                # below the throughput penalty even for long horizons, so it
                # cannot reward selling more stored energy at a lower price.
                export_eps /= max(1, p_n)
            if p_export[t] > 0:
                c[grid_export_var(t)] = -(
                    p_export[t] + export_eps
                ) * p_dt[t]  # grid_export: prefer earlier
                if prefer_economic_solar:
                    tariff_timing_bias[grid_export_var(t)] = -export_eps * p_dt[t]
            elif bonus_export_active and p_export_bonus[t] > 0:
                # ZeroHero-style capped bonuses make otherwise-zero exports
                # valuable only through the linked bonus variable below.
                c[grid_export_var(t)] = 0.0
            else:
                # Exporting at 0c costs the same as importing — any energy pushed out
                # at 0c must be bought back at the import rate, so it's never worthwhile
                # to intentionally discharge for 0c export (e.g. Flow Power non-happy-hour).
                c[grid_export_var(t)] = max(0.01, p_import[t]) * p_dt[t]

            # Free electricity: strongly incentivize charging.
            # Without this, the LP may idle during free windows because
            # the near-zero import cost doesn't overcome terminal valuation.
            if (
                p_import[t] <= 0.001
                and _free_charge_bonus > 0
                and not cost_neutral_free_charge_tiebreak
            ):
                c[charge_var(t)] -= _free_charge_bonus * p_dt[t]

            if cost_neutral_free_charge_tiebreak:
                # First minimize real costs. Only then prefer low paid import
                # and a full free window; free throughput must never subsidize
                # buying energy just to reopen a Cost Neutral export budget.
                if p_import[t] > 0.001:
                    charging_tiebreak_objective[grid_import_var(t)] = (
                        p_import[t] + import_eps
                    ) * p_dt[t]
                else:
                    charging_tiebreak_objective[charge_var(t)] = -1e-4 * p_dt[t]

            if bonus_export_active and p_export_bonus[t] > 0:
                c[bonus_export_var(t)] = -(
                    p_export_bonus[t] + export_eps
                ) * p_dt[t]

            if bonus_import_active and p_import_bonus[t] > 0:
                # ZeroCharge-style capped import credits reduce the settlement
                # cost of grid import without mutating the base tariff price.
                c[bonus_import_var(t)] = -(
                    p_import_bonus[t] + eps * (p_n - t)
                ) * p_dt[t]

            if _profitable_export_slot(t) or _priority_export_slot(t):
                # During an explicit export window, prefer serving concurrent
                # household load from the battery instead of importing for load
                # while exporting only the capped command amount.
                import_penalty = 0.02
                # Close the phantom import->export loop: with solar surplus and
                # an export price above the import price, the export-backing
                # constraint (export - discharge <= surplus) lets the LP charge
                # the surplus into the battery AND export the same surplus,
                # booking simultaneous grid import and export of one kWh. That
                # only pays when export exceeds import, so raise the import
                # penalty to the full spread in exactly those slots to remove
                # the fictitious revenue without distorting other periods.
                surplus_kw = p_solar[t] - p_load[t]
                phantom_spread = (p_export[t] + p_export_bonus[t]) - p_import[t]
                if surplus_kw > 1e-6 and phantom_spread > import_penalty:
                    import_penalty = phantom_spread + 0.001
                c[grid_import_var(t)] += import_penalty * p_dt[t]

            # Real systems can curtail solar when the battery cannot accept
            # charge and the DNSP/export cap is binding. Penalize curtailment
            # at the better of avoided import or export value so the LP only
            # uses it after available charge/export outlets are exhausted.
            c[curtail_var(t)] = max(0.01, p_import[t], p_export[t]) * p_dt[t]
            if p_export[t] <= 0 and c[grid_export_var(t)] == c[curtail_var(t)]:
                # Break only equal disposal costs. Match the default runtime
                # policy: use available export at zero and curtail when paid
                # export is negative. Positive/bonus tariffs stay unchanged.
                alternative = grid_export_var(t) if p_export[t] < 0 else curtail_var(t)
                c[alternative] += 1e-4 * p_dt[t]
            if grid_charge_cap_active:
                # Keep the grid-charge accounting variable at its minimum
                # feasible value so the cap constrains real grid-to-battery
                # energy, not arbitrary solver slack.
                c[grid_charge_var(t)] = 1e-9 * p_dt[t]

        # Site power and headroom still use the executable kW. Grid-funded
        # Smart EV energy, however, cannot be bought in the elapsed part of
        # slot zero. Remove just that EV share from the full-period tariff
        # charge on site imports, matching the clock used for delivery credit.
        first_slot_hours = p_dt[0] / periods[0].slot_count
        for vehicle in (*smart_targets, *overlap_branches):
            if p_ev_allow_grid[vehicle][0] and not is_opportunistic_period(vehicle, 0):
                usable = ev_slot_usable_hours(
                    ev_plans_lp[vehicle], 0, first_slot_hours, include_departure=False,
                )
                c[ev_grid_source_var(vehicle, 0)] -= p_import[0] * (first_slot_hours - usable)

        smart_solar_preference = {}
        for vehicle in (*smart_targets, *overlap_branches):
            plan = ev_plans_lp[vehicle]
            if not plan.smart_solar_preference_per_kwh or plan.forecast_only:
                continue
            for t, period in enumerate(periods):
                bonus = plan.smart_solar_preference_per_kwh[period.start]
                if (bonus > 0 and p_import[t] > 0
                        and plan.max_power_kw[period.start] > 1e-6
                        and not is_opportunistic_period(vehicle, t)
                        and p_ev_allow_solar[vehicle][t]):
                    col = ev_solar_source_var(vehicle, t)
                    credit = bonus * p_dt[t]
                    c[col] -= credit
                    smart_solar_preference[col] = credit

        # === Terminal valuation: incentivize keeping charge at end of horizon ===
        # Use the cheapest available recharge price as the replacement cost.
        # The battery will recharge during the cheapest period in the horizon,
        # so min is the correct marginal cost. Using median over-penalizes
        # discharge when free/cheap charging windows exist (e.g. GloBird
        # FOUR4FREE has 4 hours at 0c — median would be ~31c, causing the LP
        # to prefer grid import over battery discharge at 31c partial-peak
        # because the efficiency-adjusted penalty 31/0.9=34.4c > 31c import).
        #
        # Solar recharging: when solar is available, the battery can recharge
        # at the opportunity cost of export (foregone export revenue), which
        # is typically much cheaper than grid import. Without this, flat-rate
        # users see terminal_price = import_price, making the efficiency-
        # adjusted penalty > import_price, so the LP prefers IDLE (grid
        # import) over self-consumption — exactly wrong.
        # "Second half of horizon" must be the time midpoint, not the period
        # midpoint: tiered aggregation packs many short periods into the first
        # 6h, so p_n // 2 lands only a few hours in. Map the base-slot time
        # midpoint (n // 2) to its period index instead.
        half_n = self._period_index_for_base_slot(periods, n // 2)
        second_half_prices = p_import[half_n:] if half_n < p_n else p_import
        min_grid_recharge = min(second_half_prices) if second_half_prices else 0.0

        # Check if solar can recharge the battery in the second half of horizon.
        # If so, the marginal recharge cost is the export price (opportunity cost).
        solar_recharge_costs = [
            p_export[t]
            for t in range(half_n, p_n)
            if p_solar[t] > 0.1  # Meaningful solar available
        ]
        if solar_recharge_costs:
            min_solar_recharge = min(solar_recharge_costs)
            terminal_price = max(0.001, min(min_grid_recharge, min_solar_recharge))
        else:
            terminal_price = max(0.001, min_grid_recharge) if min_grid_recharge > 0 else 0.0

        # Floor: even when recharging is free (e.g. GloBird SUPER_OFF_PEAK 0c),
        # round-trip efficiency losses mean discharge isn't free. Use a minimum
        # terminal price so the LP doesn't dump battery energy at 0c sell price
        # just because it can recharge for free later.
        if terminal_price < 0.01:
            # Use efficiency-adjusted median import as minimum replacement cost.
            # This reflects the real cost of the energy already stored.
            all_nonzero = [p for p in p_import if p > 0.01]
            if all_nonzero:
                median_price = sorted(all_nonzero)[len(all_nonzero) // 2]
                economic_one_way_efficiency = math.sqrt(
                    max(self.economic_round_trip_efficiency, 0.0)
                )
                terminal_price = max(
                    terminal_price,
                    median_price * (1 - economic_one_way_efficiency),
                )

        terminal_price *= terminal_weight

        if terminal_price > 0:
            # See use_per_kwh_terminal field for the unit-error history.
            # Correct coefficients are terminal_price * eff * dt (no /cap):
            # terminal_price is $/kWh, so a per-kW objective coefficient over
            # dt hours produces $ — adding /cap would give $·h/kWh², garbage.
            # Solar-equipped users see no behavior change because solar
            # export sets terminal_price low (~5c FiT), keeping the
            # discharge penalty well under avoided-import savings.
            for t in range(p_n):
                # Charging adds SOC → subtract cost (incentivize keeping charge)
                c[charge_var(t)] -= terminal_price * eff * p_dt[t] / _terminal_unit_divisor
                # Discharging removes SOC → add cost (penalize draining)
                c[discharge_var(t)] += terminal_price * p_dt[t] / (eff * _terminal_unit_divisor)

        if ev_charge_active:
            # Undelivered EV energy is priced above any realistic import price
            # so charging always wins where it is physically possible. The
            # energy itself is already priced through grid_import. A tiny
            # elapsed-time coefficient only breaks ties inside free grid
            # windows, anchoring charging to the window's front.
            for stage in range(len(ev_stages)):
                c[ev_shortfall_var(stage)] = EV_SHORTFALL_PENALTY_PER_KWH
            for vehicle, plan in ev_optional_plans:
                if vehicle in ev_value_bands:
                    for idx, _, value_per_stored_kwh in ev_value_bands[vehicle]:
                        c[idx] = -value_per_stored_kwh
                else:
                    for t in range(p_n):
                        if is_opportunistic_period(vehicle, t):
                            c[ev_charge_var(vehicle, t)] -= plan.optional_value_per_ac_kwh * p_dt[t]
                for idx, _, value_per_stored_kwh in ev_required_value_bands.get(vehicle, ()):
                    c[idx] = value_per_stored_kwh
            elapsed_hours = 0.0
            for t in range(p_n):
                for vehicle in range(n_ev_vehicles):
                    if (
                        p_import[t] > 0.001
                        or not p_ev_allow_grid[vehicle][t]
                    ):
                        continue
                    c[ev_charge_var(vehicle, t)] += (
                        EV_EARLY_CHARGE_TIE_BREAK_PER_KWH_HOUR
                        * elapsed_hours
                        * p_dt[t]
                    )
                elapsed_hours += p_dt[t]

        # === Equality constraints: power balance ===
        # solar[t] + grid_import[t] + battery_discharge[t] =
        # load[t] + grid_export[t] + battery_charge[t] + solar_curtail[t]
        # Rearranged:
        # grid_import[t] - grid_export[t] - battery_charge[t]
        # + battery_discharge[t] - solar_curtail[t] = load[t] - solar[t]
        ev_source_rows = n_ev_vehicles * p_n if ev_charge_active else 0
        A_eq = _LpMatrix((2 * p_n + ev_source_rows, num_vars), dtype=float)
        b_eq = [0.0] * (2 * p_n + ev_source_rows)

        for t in range(p_n):
            A_eq[t, grid_import_var(t)] = 1.0
            A_eq[t, grid_export_var(t)] = -1.0
            A_eq[t, charge_var(t)] = -1.0
            A_eq[t, discharge_var(t)] = 1.0
            A_eq[t, curtail_var(t)] = -1.0
            if ev_charge_active:
                # EV charging is load: it consumes import, solar, or battery
                # output exactly like the house does.
                for vehicle in range(n_ev_vehicles):
                    A_eq[t, ev_charge_var(vehicle, t)] = -1.0
            b_eq[t] = p_load[t] - p_solar[t]

            # Energy transition: E[t+1] = E[t] + charge*eff*dt - discharge*dt/eff
            row = p_n + t
            A_eq[row, energy_var(t + 1)] = 1.0
            A_eq[row, energy_var(t)] = -1.0
            A_eq[row, charge_var(t)] = -eff * p_dt[t]
            A_eq[row, discharge_var(t)] = p_dt[t] / eff

        if ev_charge_active:
            # Attribute every vehicle kW to exactly one physical source. This
            # is what makes solar-only, consume-battery and preserve-battery
            # policies expressible without treating the whole house as the EV.
            for vehicle in range(n_ev_vehicles):
                for t in range(p_n):
                    row = 2 * p_n + vehicle * p_n + t
                    A_eq[row, ev_charge_var(vehicle, t)] = 1.0
                    A_eq[row, ev_grid_source_var(vehicle, t)] = -1.0
                    A_eq[row, ev_solar_source_var(vehicle, t)] = -1.0
                    A_eq[row, ev_battery_source_var(vehicle, t)] = -1.0

        # Priority/provider status is permission, not a synthetic subsidy. When
        # export is below the modeled acquisition cost, allow it only when real
        # future charge is both cheap enough and explicitly paired by a linear
        # constraint below. This keeps a one-kWh rebate or charge slot from
        # authorising an entire window of below-cost battery export.
        paired_priority_recharge_periods: dict[int, list[int]] = {}
        for t in range(p_n):
            export_value = p_export[t] + p_export_bonus[t]
            if (
                not _priority_export_slot(t)
                or acquisition_cost_kwh <= 0
                or export_value + 1e-9 >= p_effective_acquisition[t]
                or t in credited_recovery_exports
            ):
                continue
            eligible_recharge = []
            for future_idx in range(t + 1, p_n):
                if (
                    not allow_grid_charge
                    or not p_grid_charge_allowed[future_idx]
                    or p_block_charge[future_idx]
                    # Command-mode passes label ordinary solar charging
                    # self_use. Its charge variable is still solar-bounded;
                    # do not drop that solved refill from the pairing rows.
                    or p_mode[future_idx] not in (None, "charge", "self_use")
                ):
                    continue
                net_import_price = max(
                    0.0,
                    p_import[future_idx]
                    - (
                        p_import_bonus[future_idx]
                        if bonus_import_active
                        else 0.0
                    ),
                )
                if (
                    net_import_price
                    <= export_value * self.economic_round_trip_efficiency + 1e-9
                ):
                    eligible_recharge.append(future_idx)
            if eligible_recharge:
                paired_priority_recharge_periods[t] = eligible_recharge

        pre_window_boundary: int | None = None
        pre_window_effective_target: float | None = None
        A_ub_rows = 2 * p_n
        if native_ac_input_limit_kw is not None:
            A_ub_rows += (3 if ev_charge_active or grid_charge_cap_active else 2) * p_n
        if native_ac_output_limit_active:
            # Shared native-hybrid AC output: home plus AC EV demand and PCC
            # export, less PCC import. Battery DC charging is deliberately not
            # an AC-output term. This is independent of the PCC export cap.
            A_ub_rows += p_n
        if bonus_export_active:
            export_bonus_cap_rows = (
                len(export_group_caps) if grouped_export_bonus else 1
            )
            A_ub_rows += 2 * len(bonus_export_periods) + export_bonus_cap_rows
        if bonus_import_active:
            import_bonus_cap_rows = (
                len(self._quota_import_caps_by_group)
                if self._quota_import_caps_by_group and any(p_import_groups)
                else 1
            )
            A_ub_rows += len(bonus_import_periods) + import_bonus_cap_rows
        A_ub_rows += 2 * len(direction_columns)
        if grid_charge_cap_active:
            A_ub_rows += 5 * p_n
        if paired_priority_recharge_periods:
            A_ub_rows += len(paired_priority_recharge_periods) + 1
        A_ub_rows += len(solar_backed_priority_exports)
        refill_requires_source_split = not (ev_charge_active or grid_charge_cap_active)
        A_ub_rows += (len(refill_by_export) + len(refill_by_charge) + 2 * len(solar_refill)
                      + len(grid_refill) + len(rebate_refill))
        if refill_requires_source_split:
            A_ub_rows += 3 * len(refill_by_charge)
        if future_reservation_active:
            A_ub_rows += 2 * sum(future_reservation_periods)
        if battery_to_grid_active:
            # Four source-split rows per period identify the physical
            # intersection of battery discharge and grid export.
            A_ub_rows += 4 * p_n
        if future_solar_reservation_active:
            A_ub_rows += 4 * p_n + 1 + sum(future_reservation_periods)
        elif future_reservation_active:
            A_ub_rows += 1
        if cost_neutral_active:
            A_ub_rows += len(cost_neutral_days)
        if (
            allow_grid_charge
            and self.pre_window_slot is not None
            and self.pre_window_slot > 0
            and self.pre_window_slot <= n
            and self.pre_window_soc_target > 0.0
            and not getattr(self, "_relaxing", False)
        ):
            pre_window_boundary = self._period_index_for_base_slot(
                periods, self.pre_window_slot
            )
            if pre_window_boundary > 0:
                slots_to_window = pre_window_boundary

                def _deadline_charge_limit_kw(t: int) -> float:
                    export_profitable_slot = _profitable_export_slot(t)
                    if (
                        p_block_charge[t]
                        or _priority_export_slot(t)
                    ):
                        return 0.0
                    if (
                        export_profitable_slot
                        and p_price_valid_slots[t]
                        and not future_self_consumption_values[t]
                    ):
                        return (
                            self._charge_limit_kw(
                                p_load[t], p_solar[t], False
                            )
                            if _solar_only_export_refill_slot(t)
                            else 0.0
                        )
                    return self._charge_limit_kw(
                        p_load[t],
                        p_solar[t],
                        allow_grid_charge and p_grid_charge_allowed[t],
                    )

                reachable_energy_kwh = soc_0 * cap
                for t in range(slots_to_window):
                    charge_limit_kw = _deadline_charge_limit_kw(t)
                    if charge_limit_kw <= 0:
                        continue
                    solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                    solar_charge_kw = min(charge_limit_kw, solar_surplus_kw)
                    grid_charge_kw = max(0.0, charge_limit_kw - solar_charge_kw)
                    if grid_charge_kw > 0:
                        grid_stored_kwh = grid_charge_kw * eff * p_dt[t]
                        if grid_charge_cap_active:
                            grid_stored_kwh = min(
                                grid_stored_kwh,
                                max(
                                    0.0,
                                    grid_charge_cap_energy_kwh
                                    - reachable_energy_kwh,
                                ),
                            )
                        reachable_energy_kwh = min(
                            cap,
                            reachable_energy_kwh + grid_stored_kwh,
                        )
                    # Grid may fill the available capped headroom first; solar
                    # remains free to lift the battery above the grid cap.
                    reachable_energy_kwh = min(
                        cap,
                        reachable_energy_kwh
                        + solar_charge_kw * eff * p_dt[t],
                    )

                max_soc_gain = max(
                    0.0,
                    reachable_energy_kwh / cap - soc_0,
                )
                max_reachable = min(1.0, soc_0 + max_soc_gain)
                # Keep the established 0.5% feasibility margin while the
                # configured target is reachable. Once execution has fallen
                # behind that target, use only a numerical margin: granting a
                # fresh 0.5% on every rolling solve ratchets the deadline down.
                reachability_margin = (
                    PRE_WINDOW_REACHABLE_TARGET_MARGIN_SOC
                    if self.pre_window_soc_target <= max_reachable + 1e-9
                    else PRE_WINDOW_REACHABILITY_MARGIN_SOC
                )
                pre_window_effective_target = min(
                    self.pre_window_soc_target,
                    max_reachable - reachability_margin,
                )
                if projected_deadline_soc_limit is not None:
                    pre_window_effective_target = min(pre_window_effective_target, projected_deadline_soc_limit)
                A_ub_rows += 1

        A_ub_rows += len(guarded_solar_starts) + 3 * max(0, solar_credit_horizon - 1)
        no_grid_floor_periods = [
            (vehicle, t) for vehicle in range(n_ev_vehicles) for t in range(p_n)
            if p_ev_max_by_vehicle[vehicle][t] > 1e-6
            and p_ev_limit_grid_import[vehicle][t] and p_ev_stop_at_floor[vehicle][t]
            and p_ev_allow_battery[vehicle][t] and not p_ev_preserve_battery[vehicle][t]
        ] if ev_charge_active else []
        parallel_solar_periods = {
            (vehicle, t) for vehicle in range(n_ev_vehicles) for t in range(p_n)
            if is_opportunistic_period(vehicle, t)
            and (vehicle, t) not in ev_solar_fallback_columns
            and p_ev_max_by_vehicle[vehicle][t] > 1e-6
            and p_ev_allow_min_start_solar_exception[vehicle][t]
            and p_ev_min_start_soc[vehicle][t] > 0
        } if ev_charge_active else set()
        if ev_charge_active:
            # One soft EV energy-delivery row per cumulative deadline stage.
            A_ub_rows += len(no_grid_floor_periods)
            A_ub_rows += len(ev_stages) + len(ev_optional_plans) + len(ev_value_bands)
            A_ub_rows += 2 * len(ev_required_value_bands)
            A_ub_rows += len(smart_targets) + len(physical_ev_caps)
            A_ub_rows += sum(len(slots) for slots in overlapping_periods.values())
            A_ub_rows += sum(
                p_ev_max_by_vehicle[lane][t] > 1e-6 and not is_opportunistic_period(lane, t)
                for vehicle in smart_used_columns for lane in vehicle_lanes(vehicle)
                for t in range(p_n)
            )
            A_ub_rows += 2 * len(ev_value_steps)
            A_ub_rows += len(ev_price_gates)
            A_ub_rows += 7 * len(ev_solar_fallback_columns)
            A_ub_rows += 7 * len(ev_boost_start_columns)
            A_ub_rows += 2 * sum(key in boost_budgets for key in ev_boost_start_columns)
            A_ub_rows += len(solar_priority_price_ceiling)
            A_ub_rows += len(solar_price_floor)
            A_ub_rows += 3 * sum(
                t == 0 and ev_plans_lp[v].current_economic_solar is not None
                for v, t in ev_solar_fallback_columns
            )
            A_ub_rows += sum(
                (vehicle, t) in ev_solar_fallback_columns and not plan.solar_economic_alternative
                and (vehicle, t) not in solar_priority_price_ceiling
                for vehicle, t, _, plan in ev_price_gates
            )
            # Five source-conservation rows per period plus seventeen exact
            # charger/policy rows per vehicle-period (on, start, minimum
            # power, minimum start SOC, consume floor and preserve mode).
            A_ub_rows += 5 * p_n + 17 * n_ev_vehicles * p_n + len(parallel_solar_periods)
            ev_solar_periods = {
                t for t in range(p_n)
                if p_solar[t] > 0 and any(
                    p_ev_allow_solar[vehicle][t] and p_ev_max_by_vehicle[vehicle][t] > 0
                    for vehicle in range(n_ev_vehicles)
                )
            }
            A_ub_rows += len(ev_solar_periods)
        if cost_neutral_active:
            # Six rows witness a retained executable export mode. Two more
            # rows make the initial grid-charge mode mutually exclusive with
            # export and prevent it from discharging the battery. The
            # remaining rows make native solar absorption exact, including
            # capacity saturation and total-EV surplus crossing zero.
            A_ub_rows += 9 * len(cost_neutral_mode_periods)
            if ev_charge_active:
                A_ub_rows += 11 * len(cost_neutral_natural_periods)
            else:
                A_ub_rows += 4 * len(cost_neutral_natural_periods)
                A_ub_rows += sum(
                    max(0.0, p_solar[t] - p_load[t]) > 1e-9
                    for t in cost_neutral_natural_periods
                )

        A_ub_rows += sum(
            p_cost_neutral_days[t] in cost_neutral_final_solar_days
            and not p_manual_control[t]
            for t in cost_neutral_mode_periods
        )

        A_ub_rows += 3 * len(boost_source_columns)
        A_ub = _LpMatrix((A_ub_rows, num_vars), dtype=float)
        b_ub: list[float] = []
        for (vehicle, t), source_on in boost_source_columns.items():
            budget_kw, house_grid_kw = boost_source_budgets[vehicle, t]
            A_ub[len(b_ub), ev_battery_source_var(vehicle, t)] = 1.
            A_ub[len(b_ub), source_on] = -budget_kw
            b_ub.append(0.)
            # Do not cross the hardware cutoff while allocating battery power
            # to the EV. Count the entire site discharge, not only the EV.
            A_ub[len(b_ub), discharge_var(t)] = p_dt[t] / eff
            A_ub[len(b_ub), energy_var(t)] = -1.
            A_ub[len(b_ub), source_on] = boost_source_slots[vehicle, t]
            b_ub.append(0.)
            # Nor may the solve buy extra power for non-EV load to free up
            # that headroom. The EV's independently permitted grid is separate.
            A_ub[len(b_ub), grid_import_var(t)] = 1.
            for other in range(n_ev_vehicles):
                A_ub[len(b_ub), ev_grid_source_var(other, t)] = -1.
            A_ub[len(b_ub), source_on] = max(0., max_grid_kw - house_grid_kw)
            b_ub.append(max_grid_kw)

        for t, earlier_solar in solar_backed_priority_exports.items():
            # A cumulative output budget prevents one real solar charge from
            # funding multiple export windows. Opening measured solar funds
            # only the active run; later exports spend earlier solved charge.
            # Paid inventory and future solar never relax the guard.
            for export_t in solar_backed_priority_exports:
                if export_t <= t and (
                    (export_t in initial_solar_slots) == (t in initial_solar_slots)
                ):
                    A_ub[len(b_ub), battery_to_grid_var(export_t)] = p_dt[export_t]
            for prior in earlier_solar:
                A_ub[len(b_ub), charge_var(prior)] = -eff * eff * p_dt[prior]
            b_ub.append(initial_solar_output_kwh if t in initial_solar_slots else 0.0)

        for t in range(p_n):
            # Prevent current-period charge from funding same-period discharge.
            # Use the base floor (not the export-raised boundary floor) so the
            # period after an export window can still self-consume below that
            # window's transient export floor.
            A_ub[len(b_ub), discharge_var(t)] = p_dt[t] / eff
            A_ub[len(b_ub), energy_var(t)] = -1.0
            b_ub.append(-base_reserve_floor[t] * cap)

            # Export must be backed by physical energy from solar surplus or
            # battery discharge.
            A_ub[len(b_ub), grid_export_var(t)] = 1.0
            A_ub[len(b_ub), discharge_var(t)] = -1.0
            b_ub.append(max(0.0, p_solar[t] - p_load[t]))

            if future_reservation_periods[t]:
                # y=0 permits solar-surplus export only.  y=1 permits battery
                # export but requires the period's total discharge to leave
                # enough stored energy for the protected future household load.
                solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                export_headroom_kw = max(
                    0.0,
                    self._grid_export_limit_kw_for_range(
                        periods[t].start,
                        periods[t].end,
                        default_kw=100.0,
                    )
                    - solar_surplus_kw,
                )
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), future_reservation_binary_var(t)] = (
                    -export_headroom_kw
                )
                b_ub.append(solar_surplus_kw)

                A_ub[len(b_ub), discharge_var(t)] = p_dt[t] / eff
                A_ub[len(b_ub), energy_var(t)] = -1.0
                A_ub[len(b_ub), future_reservation_binary_var(t)] = cap
                b_ub.append(cap - future_protected_energy_kwh[t])

            if battery_to_grid_active:
                # Pin battery_to_grid to the physical intersection of battery
                # discharge and grid export. Residual discharge may serve home
                # load; residual export may only be solar surplus.
                A_ub[len(b_ub), battery_to_grid_var(t)] = 1.0
                A_ub[len(b_ub), discharge_var(t)] = -1.0
                b_ub.append(0.0)
                A_ub[len(b_ub), battery_to_grid_var(t)] = 1.0
                A_ub[len(b_ub), grid_export_var(t)] = -1.0
                b_ub.append(0.0)
                if ev_charge_active:
                    # Residual battery output may serve the house or an EV
                    # explicitly attributed to battery. Residual export may
                    # be solar. The complete source-capacity rows below close
                    # both balances without pretending EV load is house load.
                    A_ub[len(b_ub), discharge_var(t)] = 1.0
                    A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                    for vehicle in range(n_ev_vehicles):
                        A_ub[
                            len(b_ub), ev_battery_source_var(vehicle, t)
                        ] = -1.0
                    b_ub.append(max(0.0, p_load[t]))
                    A_ub[len(b_ub), grid_export_var(t)] = 1.0
                    A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                    b_ub.append(max(0.0, p_solar[t]))
                else:
                    A_ub[len(b_ub), discharge_var(t)] = 1.0
                    A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                    b_ub.append(max(0.0, p_load[t] - p_solar[t]))
                    A_ub[len(b_ub), grid_export_var(t)] = 1.0
                    A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                    b_ub.append(max(0.0, p_solar[t] - p_load[t]))

            if t in direction_columns:
                # y=1 selects import, y=0 selects export.
                slot_export_limit_kw = self._grid_export_limit_kw_for_range(
                    periods[t].start,
                    periods[t].end,
                    default_kw=100.0,
                )
                A_ub[len(b_ub), grid_import_var(t)] = 1.0
                A_ub[len(b_ub), direction_columns[t]] = -max_grid_kw
                b_ub.append(0.0)
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), direction_columns[t]] = slot_export_limit_kw
                b_ub.append(slot_export_limit_kw)

        if native_ac_input_limit_kw is not None:
            for t in range(p_n):
                # Only import crossing the hybrid's AC port is limited here.
                # The house and AC EV can each draw directly from the grid.
                A_ub[len(b_ub), grid_import_var(t)] = 1.0
                A_ub[len(b_ub), grid_export_var(t)] = -1.0
                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_charge_var(vehicle, t)] = -1.0
                b_ub.append(native_ac_input_limit_kw + p_load[t])

                # DC solar can add to AC input, never beyond uncurtailed PV.
                # Also cap the allocated grid source when that ledger exists.
                A_ub[len(b_ub), charge_var(t)] = 1.0
                A_ub[len(b_ub), curtail_var(t)] = 1.0
                b_ub.append(native_ac_input_limit_kw + p_solar[t])
                if ev_charge_active or grid_charge_cap_active:
                    A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                    b_ub.append(native_ac_input_limit_kw)

        if native_ac_output_limit_active:
            for t in range(p_n):
                # house load + AC EV charge + grid export - grid import <=
                # verified native inverter AC rating. The equality balance
                # separately accounts for DC-side battery charging.
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), grid_import_var(t)] = -1.0
                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_charge_var(vehicle, t)] = 1.0
                b_ub.append(native_ac_output_limit_kw - p_load[t])

        if cost_neutral_active:
            # The existing battery_to_grid variable is the settlement-facing
            # physical intersection of battery discharge and grid export. The
            # Cost Neutral selectors witness an executable export or forced
            # charge action; they do not add a solar-export action.
            # The action builder uses a strict >100 W boundary. Leave a small
            # margin so a binary witness cannot settle at exactly 100 W and
            # disappear when the executable schedule is rendered.
            command_threshold_kw = (ACTION_THRESHOLD_W + 0.1) / 1000.0
            for t in cost_neutral_mode_periods:
                export_mode = cost_neutral_export_mode_var(t)
                charge_mode = cost_neutral_charge_mode_var(t)
                export_cap = min(
                    self.max_discharge_kw,
                    self._grid_export_limit_kw_for_range(
                        periods[t].start,
                        periods[t].end,
                        default_kw=100.0,
                    ),
                )
                charge_cap = max(0.0, self.max_charge_kw)

                if not p_manual_control[t]:
                    # A Cost Neutral selector may introduce an export even in
                    # an unpinned/self-use period. Protect its energy here too:
                    # relying only on p_mode == "export" lets the LP spend SOC
                    # that the physical schedule will retain, then buy it back.
                    period_export_floor = max(
                        optimizer_reserve,
                        self._configured_export_reserve_floor_for_range(
                            periods[t].start, periods[t].end,
                        ),
                    )
                    reachable_floor = max(
                        self_consumption_floor,
                        max_reachable_soc[t + 1] - 0.005,
                    )
                    selector_export_floor = min(period_export_floor, reachable_floor)
                else:
                    selector_export_floor = 0.0
                A_ub[len(b_ub), energy_var(t + 1)] = -1.0
                A_ub[len(b_ub), export_mode] = selector_export_floor * cap
                b_ub.append(0.0)

                # A charge mode may top up from the grid, but it must not
                # overlap an export mode or discharge the battery. Solar can
                # still serve the house and export its genuine surplus via
                # the main power-balance/export-backing rows.
                A_ub[len(b_ub), export_mode] = 1.0
                A_ub[len(b_ub), charge_mode] = 1.0
                b_ub.append(1.0)
                A_ub[len(b_ub), discharge_var(t)] = 1.0
                A_ub[len(b_ub), charge_mode] = self.max_discharge_kw
                b_ub.append(self.max_discharge_kw)

                A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                A_ub[len(b_ub), export_mode] = command_threshold_kw
                b_ub.append(0.0)
                A_ub[len(b_ub), battery_to_grid_var(t)] = 1.0
                A_ub[len(b_ub), export_mode] = -export_cap
                b_ub.append(0.0)
                A_ub[len(b_ub), grid_export_var(t)] = -1.0
                A_ub[len(b_ub), export_mode] = command_threshold_kw
                b_ub.append(0.0)
                A_ub[len(b_ub), discharge_var(t)] = -1.0
                A_ub[len(b_ub), export_mode] = command_threshold_kw
                b_ub.append(0.0)
                A_ub[len(b_ub), charge_var(t)] = 1.0
                A_ub[len(b_ub), export_mode] = charge_cap
                b_ub.append(charge_cap)
                A_ub[len(b_ub), grid_import_var(t)] = 1.0
                A_ub[len(b_ub), export_mode] = max_grid_kw
                b_ub.append(max_grid_kw)

            for t in cost_neutral_natural_periods:
                export_mode = cost_neutral_export_mode_var(t)
                charge_mode = cost_neutral_charge_mode_var(t)
                if ev_charge_active:
                    base_surplus = p_solar[t] - p_load[t]
                    max_ev_kw = sum(
                        p_ev_max_by_vehicle[vehicle][t]
                        for vehicle in range(n_ev_vehicles)
                    )
                    lower_surplus = base_surplus - max_ev_kw
                    upper_surplus = max(0.0, base_surplus)
                    surplus = cost_neutral_surplus_var(t)
                    surplus_sign = cost_neutral_surplus_sign_var(t)
                    min_surplus = cost_neutral_min_surplus_var(t)
                    min_power = cost_neutral_min_power_var(t)
                    min_capacity = cost_neutral_min_capacity_var(t)
                    ev_total = [
                        ev_charge_var(vehicle, t)
                        for vehicle in range(n_ev_vehicles)
                    ]

                    # S = max(0, solar - house - total EV load), using the
                    # existing charger capability bounds.
                    A_ub[len(b_ub), surplus] = -1.0
                    for variable in ev_total:
                        A_ub[len(b_ub), variable] = -1.0
                    b_ub.append(-base_surplus)
                    A_ub[len(b_ub), surplus] = 1.0
                    A_ub[len(b_ub), surplus_sign] = -upper_surplus
                    b_ub.append(0.0)
                    A_ub[len(b_ub), surplus] = 1.0
                    for variable in ev_total:
                        A_ub[len(b_ub), variable] = 1.0
                    A_ub[len(b_ub), surplus_sign] = -lower_surplus
                    b_ub.append(base_surplus - lower_surplus)

                    # Natural charge is exactly min(S, native power,
                    # available stored-energy headroom). Export mode relaxes
                    # these rows, while the mode rows above require a real
                    # executable export witness.
                    A_ub[len(b_ub), charge_var(t)] = 1.0
                    A_ub[len(b_ub), surplus] = -1.0
                    A_ub[len(b_ub), export_mode] = -self.max_charge_kw
                    A_ub[len(b_ub), charge_mode] = -self.max_charge_kw
                    b_ub.append(0.0)
                    A_ub[len(b_ub), charge_var(t)] = 1.0
                    A_ub[len(b_ub), export_mode] = -self.max_charge_kw
                    b_ub.append(self.max_charge_kw)
                    A_ub[len(b_ub), min_surplus] = 1.0
                    A_ub[len(b_ub), min_power] = 1.0
                    A_ub[len(b_ub), min_capacity] = 1.0
                    A_ub[len(b_ub), export_mode] = 1.0
                    b_ub.append(1.0)
                    A_ub[len(b_ub), min_surplus] = -1.0
                    A_ub[len(b_ub), min_power] = -1.0
                    A_ub[len(b_ub), min_capacity] = -1.0
                    A_ub[len(b_ub), export_mode] = -1.0
                    b_ub.append(-1.0)
                    A_ub[len(b_ub), charge_var(t)] = -1.0
                    A_ub[len(b_ub), surplus] = 1.0
                    A_ub[len(b_ub), min_surplus] = upper_surplus
                    A_ub[len(b_ub), export_mode] = -upper_surplus
                    b_ub.append(upper_surplus)
                    A_ub[len(b_ub), charge_var(t)] = -1.0
                    A_ub[len(b_ub), min_power] = self.max_charge_kw
                    A_ub[len(b_ub), export_mode] = -self.max_charge_kw
                    b_ub.append(0.0)
                    A_ub[len(b_ub), energy_var(t + 1)] = -1.0
                    A_ub[len(b_ub), min_capacity] = cap
                    b_ub.append(0.0)
                    A_ub[len(b_ub), discharge_var(t)] = 1.0
                    A_ub[len(b_ub), surplus] = -1.0
                    for variable in ev_total:
                        A_ub[len(b_ub), variable] = -1.0
                    A_ub[len(b_ub), export_mode] = -self.max_discharge_kw
                    b_ub.append(-base_surplus)
                else:
                    q = min(
                        self.max_charge_kw,
                        max(0.0, p_solar[t] - p_load[t]),
                    )
                    saturation = cost_neutral_saturation_var(t)
                    A_ub[len(b_ub), charge_var(t)] = 1.0
                    A_ub[len(b_ub), export_mode] = -self.max_charge_kw
                    A_ub[len(b_ub), charge_mode] = -self.max_charge_kw
                    b_ub.append(q)
                    A_ub[len(b_ub), charge_var(t)] = -1.0
                    A_ub[len(b_ub), export_mode] = -q
                    A_ub[len(b_ub), saturation] = -q
                    b_ub.append(-q)
                    A_ub[len(b_ub), saturation] = 1.0
                    A_ub[len(b_ub), export_mode] = 1.0
                    b_ub.append(1.0)
                    A_ub[len(b_ub), energy_var(t + 1)] = -1.0
                    A_ub[len(b_ub), saturation] = cap
                    b_ub.append(0.0)
                    if q > 1e-9:
                        A_ub[len(b_ub), discharge_var(t)] = 1.0
                        A_ub[len(b_ub), export_mode] = -self.max_discharge_kw
                        b_ub.append(0.0)

        if ev_charge_active:
            for t in range(p_n):
                # A compact exact source network. After these non-house uses
                # are allocated, the main power-balance equality guarantees
                # the non-negative residual of grid/solar/battery is exactly
                # the house load.
                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_grid_source_var(vehicle, t)] = 1.0
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_import_var(t)] = -1.0
                b_ub.append(0.0)

                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_battery_source_var(vehicle, t)] = 1.0
                A_ub[len(b_ub), battery_to_grid_var(t)] = 1.0
                A_ub[len(b_ub), discharge_var(t)] = -1.0
                b_ub.append(0.0)

                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = 1.0
                A_ub[len(b_ub), charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_charge_var(t)] = -1.0
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                A_ub[len(b_ub), curtail_var(t)] = 1.0
                b_ub.append(max(0.0, p_solar[t]))

                if t in ev_solar_periods:
                    # EV and battery solar share only PV left after the house.
                    # Grid-funded battery power and solar export/curtailment
                    # have their own bounds and do not consume this budget.
                    for vehicle in range(n_ev_vehicles):
                        A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = 1.0
                    A_ub[len(b_ub), charge_var(t)] = 1.0
                    A_ub[len(b_ub), grid_charge_var(t)] = -1.0
                    b_ub.append(max(0.0, p_solar[t] - p_load[t]))

                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), charge_var(t)] = -1.0
                b_ub.append(0.0)

                A_ub[len(b_ub), battery_to_grid_var(t)] = 1.0
                A_ub[len(b_ub), grid_export_var(t)] = -1.0
                b_ub.append(0.0)

            for vehicle, plan in enumerate(ev_plans_lp):
                initial_on = 1.0 if plan.initially_charging else 0.0
                for t in range(p_n):
                    capability = p_ev_max_by_vehicle[vehicle][t]
                    minimum_power = p_ev_min_power_by_vehicle[vehicle][t]
                    # Switching from an independent opportunity to Smart (or
                    # back) is a new start, not continuity on the shared plug.
                    previous = ev_on_var(vehicle, t - 1) if t > 0 else None
                    if t > 0 and vehicle in overlap_lane_ids:
                        primary = overlap_primary.get(vehicle, vehicle)
                        previous_optional = is_opportunistic_period(primary, t - 1)
                        if is_opportunistic_period(vehicle, t):
                            previous = ev_on_var(primary, t - 1) if previous_optional else None
                        else:
                            branch = overlap_by_vehicle[primary]
                            prior_smart = branch if t - 1 in overlapping_periods[primary] else primary
                            # Stay continuous across the two Smart lanes, but
                            # not across a Smart Solar -> Smart Grid handover.
                            prior_source = ev_plans_lp[prior_smart].window_source[periods[t - 1].start]
                            source = plan.window_source[periods[t].start]
                            previous = (
                                ev_on_var(prior_smart, t - 1)
                                if not is_opportunistic_period(prior_smart, t - 1)
                                and prior_source.startswith("grid_") == source.startswith("grid_")
                                else None
                            )

                    A_ub[len(b_ub), ev_charge_var(vehicle, t)] = 1.0
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = -capability
                    b_ub.append(0.0)

                    A_ub[len(b_ub), ev_charge_var(vehicle, t)] = -1.0
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = minimum_power
                    b_ub.append(0.0)

                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = 1.0
                    A_ub[len(b_ub), ev_start_var(vehicle, t)] = -1.0
                    if previous is not None:
                        A_ub[len(b_ub), previous] = -1.0
                    b_ub.append(initial_on if t == 0 else 0.0)

                    A_ub[len(b_ub), ev_start_var(vehicle, t)] = 1.0
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = -1.0
                    b_ub.append(0.0)

                    A_ub[len(b_ub), ev_start_var(vehicle, t)] = 1.0
                    if previous is not None:
                        A_ub[len(b_ub), previous] = 1.0
                    b_ub.append(1.0 - initial_on if t == 0 else 1.0)

                    boost = ev_boost_start_columns.get((vehicle, t))
                    if boost is not None:
                        pilot, using_battery = boost
                        # Cold start: PV + permitted grid reach the physical
                        # minimum, or a zero-grid pilot has a full minimum
                        # rate of battery power (not just a small top-up).
                        A_ub[len(b_ub), ev_start_var(vehicle, t)] = minimum_power
                        A_ub[len(b_ub), pilot] = -minimum_power
                        A_ub[len(b_ub), ev_grid_source_var(vehicle, t)] = -1.0
                        A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = -1.0
                        b_ub.append(0.0)
                        A_ub[len(b_ub), pilot] = minimum_power
                        A_ub[len(b_ub), ev_battery_source_var(vehicle, t)] = -1.0
                        b_ub.append(0.0)
                        A_ub[len(b_ub), ev_grid_source_var(vehicle, t)] = 1.0
                        A_ub[len(b_ub), pilot] = capability
                        b_ub.append(capability)
                        A_ub[len(b_ub), pilot] = 1.0
                        A_ub[len(b_ub), ev_start_var(vehicle, t)] = -1.0
                        b_ub.append(0.0)
                        # Reserve room for the full pilot if the battery is
                        # slow to respond. This does not authorize paid EV
                        # grid power for the zero-grid pilot.
                        A_ub[len(b_ub), grid_import_var(t)] = 1.0
                        A_ub[len(b_ub), pilot] = minimum_power
                        b_ub.append(max_grid_kw)
                        # If the startup slot uses any battery budget, pay
                        # for *all* battery discharge (including household
                        # use) before testing the boost cutoff. Charging in
                        # the same period cannot manufacture headroom.
                        A_ub[len(b_ub), ev_battery_source_var(vehicle, t)] = 1.0
                        A_ub[len(b_ub), ev_start_var(vehicle, t)] = capability
                        A_ub[len(b_ub), using_battery] = -capability
                        b_ub.append(capability)
                        cutoff = float(plan.smart_boost_cutoff_soc)
                        A_ub[len(b_ub), discharge_var(t)] = p_dt[t] / eff
                        A_ub[len(b_ub), energy_var(t)] = -1.0
                        A_ub[len(b_ub), using_battery] = boost_floor_kwh(vehicle, t, cutoff)
                        b_ub.append(0.0)
                        if (vehicle, t) in boost_budgets:
                            discharge_kw, non_ev_grid_kw = boost_budgets[vehicle, t]
                            # More forecast inventory or a grid-funded house
                            # cannot create extra battery power for this pilot.
                            A_ub[len(b_ub), discharge_var(t)] = 1.
                            A_ub[len(b_ub), using_battery] = max(0., self.max_discharge_kw - discharge_kw)
                            b_ub.append(self.max_discharge_kw)
                            A_ub[len(b_ub), grid_import_var(t)] = 1.
                            for other in range(n_ev_vehicles):
                                A_ub[len(b_ub), ev_grid_source_var(other, t)] = -1.
                            A_ub[len(b_ub), using_battery] = max(0., max_grid_kw - non_ev_grid_kw)
                            b_ub.append(max_grid_kw)

                    min_start = p_ev_min_start_soc[vehicle][t]
                    solar_fallback = ev_solar_fallback_columns.get((vehicle, t))
                    A_ub[len(b_ub), energy_var(t)] = -1.0
                    A_ub[len(b_ub), ev_start_var(vehicle, t)] = cap
                    A_ub[
                        len(b_ub), ev_solar_exception_var(vehicle, t)
                    ] = -cap
                    if solar_fallback is not None:
                        A_ub[len(b_ub), solar_fallback] = -cap
                    b_ub.append(cap - min_start * cap)

                    raw_floor = p_ev_battery_floor_soc[vehicle][t]
                    if (vehicle, t) in guarded_solar_starts:
                        # Keep the ordinary physical SoC check above. Only
                        # this mode's permission discounts extra grid energy.
                        margin = cap + max_earlier_charge_kwh[t]
                        row = len(b_ub)
                        A_ub[row, energy_var(t)] = -1.0
                        A_ub[row, solar_credit_offset + t] = 1.0
                        A_ub[row, ev_start_var(vehicle, t)] = margin
                        A_ub[row, ev_solar_exception_var(vehicle, t)] = -margin
                        if solar_fallback is not None:
                            A_ub[row, solar_fallback] = -margin
                        b_ub.append(margin - min_start * cap)
                    stop_floor = ev_stop_floor_soc(vehicle, t)
                    A_ub[len(b_ub), energy_var(t + 1)] = -1.0
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = cap
                    if solar_fallback is not None:
                        A_ub[len(b_ub), solar_fallback] = -cap
                    b_ub.append(cap - stop_floor * cap)

                    # Stop-at-floor is evaluated by the runtime before any
                    # new grid draw can lift SOC, so an EV cannot be on when
                    # the period starts at that floor. With fallback enabled,
                    # grid/solar may continue but battery-attributed EV power
                    # is limited to energy that actually exists above it.
                    A_ub[len(b_ub), energy_var(t)] = -1.0
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = cap
                    if solar_fallback is not None:
                        A_ub[len(b_ub), solar_fallback] = -cap
                    b_ub.append(cap - stop_floor * cap)

                    # Classify whether usable battery energy exists above the
                    # EV floor. This lets grid fallback remain feasible below
                    # the floor while still preventing battery-attributed EV
                    # draw from crossing it.
                    floor_energy = raw_floor * cap
                    floor_epsilon = min(0.001 * cap, 0.01)
                    A_ub[len(b_ub), energy_var(t)] = 1.0
                    A_ub[
                        len(b_ub), ev_battery_available_var(vehicle, t)
                    ] = -cap
                    # Unchosen lanes must not classify the same battery
                    # against their unused floor or impose its deadband.
                    inactive_margin = cap + floor_epsilon if vehicle in overlap_lane_ids else 0.0
                    if inactive_margin:
                        A_ub[len(b_ub), ev_on_var(vehicle, t)] = inactive_margin
                    b_ub.append(floor_energy + inactive_margin)

                    A_ub[len(b_ub), energy_var(t)] = -1.0
                    A_ub[
                        len(b_ub), ev_battery_available_var(vehicle, t)
                    ] = cap
                    if inactive_margin:
                        A_ub[len(b_ub), ev_on_var(vehicle, t)] = inactive_margin
                    b_ub.append(cap - floor_energy - floor_epsilon + inactive_margin)

                    A_ub[
                        len(b_ub), ev_battery_source_var(vehicle, t)
                    ] = p_dt[t] / eff
                    A_ub[len(b_ub), energy_var(t)] = -1.0
                    A_ub[
                        len(b_ub), ev_battery_available_var(vehicle, t)
                    ] = cap
                    b_ub.append(cap - floor_energy)

                    A_ub[
                        len(b_ub), ev_battery_source_var(vehicle, t)
                    ] = 1.0
                    A_ub[
                        len(b_ub), ev_battery_available_var(vehicle, t)
                    ] = -capability
                    b_ub.append(0.0)

                    # Limit-grid sessions use solar/battery while usable home
                    # battery energy remains, then match the executor's grid
                    # fallback once that battery reaches its configured floor.
                    limit_grid = bool(
                        p_ev_limit_grid_import[vehicle][t]
                        and p_ev_allow_battery[vehicle][t]
                    )

                    A_ub[
                        len(b_ub), ev_grid_source_var(vehicle, t)
                    ] = 1.0
                    grid_capability = capability
                    if (periods[t].start == 0 and plan.smart_minimum_grid_kw is not None
                            and not is_opportunistic_period(vehicle, t)):
                        grid_capability = min(grid_capability, plan.smart_minimum_grid_kw)
                    if limit_grid:
                        A_ub[
                            len(b_ub), ev_battery_available_var(vehicle, t)
                        ] = capability
                    # Disable Idle forbids the hold, not the household schedule.
                    b_ub.append(0.0 if disable_idle and grid_only_needs_hold(vehicle, t) else grid_capability)

                    A_ub[
                        len(b_ub), ev_solar_exception_var(vehicle, t)
                    ] = 1.0
                    parallel_solar = (vehicle, t) in parallel_solar_periods
                    solar_exception_gate = ev_on_var if parallel_solar else ev_start_var
                    A_ub[len(b_ub), solar_exception_gate(vehicle, t)] = -1.0
                    if solar_fallback is not None:
                        A_ub[len(b_ub), solar_fallback] = -1.0
                    b_ub.append(0.0)
                    if parallel_solar:
                        # A running below-floor Solar opportunity also needs
                        # the exception, so it must pay the same PV reserve.
                        floor_kwh = min_start * cap
                        A_ub[len(b_ub), energy_var(t)] = -1.0
                        A_ub[len(b_ub), ev_on_var(vehicle, t)] = floor_kwh
                        A_ub[len(b_ub), ev_solar_exception_var(vehicle, t)] = -floor_kwh
                        b_ub.append(0.0)

                    # The below-minimum exception is solar-only even if
                    # a low-level caller accidentally enables grid too.
                    A_ub[len(b_ub), ev_charge_var(vehicle, t)] = 1.0
                    A_ub[
                        len(b_ub), ev_solar_source_var(vehicle, t)
                    ] = -1.0
                    A_ub[
                        len(b_ub), ev_solar_exception_var(vehicle, t)
                    ] = capability
                    b_ub.append(capability)

                    reserve_kw = p_ev_solar_battery_reserve_kw[vehicle][t]
                    A_ub[
                        len(b_ub), ev_solar_source_var(vehicle, t)
                    ] = 1.0
                    A_ub[
                        len(b_ub), ev_solar_exception_var(vehicle, t)
                    ] = reserve_kw
                    period = periods[t]
                    solar_buffer_kw = max(
                        plan.solar_household_buffer_kw[period.start:period.end], default=0.0,
                    )
                    b_ub.append(max(0.0, p_solar[t] - p_load[t] - solar_buffer_kw))

                    # A held inverter stops supplying both the car and the
                    # house. Charge that household import to this LP decision.
                    A_ub[len(b_ub), discharge_var(t)] = 1.0
                    if p_ev_preserve_battery[vehicle][t] or (not disable_idle and grid_only_needs_hold(vehicle, t)):
                        A_ub[len(b_ub), ev_on_var(vehicle, t)] = (
                            self.max_discharge_kw
                        )
                        if solar_fallback is not None:
                            A_ub[len(b_ub), solar_fallback] = -self.max_discharge_kw
                    b_ub.append(self.max_discharge_kw)

                    if solar_fallback is not None:
                        current_solar = plan.current_economic_solar if t == 0 else None
                        policy = current_solar[2:] if current_solar else plan.solar_fallback_policy
                        assert policy is not None
                        solar_start, solar_floor, buffer_kw, parallel, solar_reserve = policy
                        exception = ev_solar_exception_var(vehicle, t)
                        A_ub[len(b_ub), solar_fallback] = 1.0
                        A_ub[len(b_ub), ev_on_var(vehicle, t)] = -1.0
                        b_ub.append(0.0)
                        A_ub[len(b_ub), solar_fallback] = capability
                        A_ub[len(b_ub), ev_grid_source_var(vehicle, t)] = 1.0
                        A_ub[len(b_ub), ev_battery_source_var(vehicle, t)] = 1.0
                        b_ub.append(capability)
                        A_ub[len(b_ub), exception] = 1.0
                        if parallel:
                            A_ub[len(b_ub), solar_fallback] = -1.0
                        b_ub.append(0.0)
                        # A Price-Level session does not establish a Solar
                        # session; enforce Solar's own start and floor policy.
                        A_ub[len(b_ub), energy_var(t)] = -1.0
                        A_ub[len(b_ub), solar_fallback] = cap
                        A_ub[len(b_ub), exception] = -cap
                        b_ub.append(cap - solar_start * cap)
                        floor = min(1.0, solar_floor + .001) if solar_floor > 0 and not parallel else 0.0
                        for at in (t, t + 1):
                            A_ub[len(b_ub), energy_var(at)] = -1.0
                            A_ub[len(b_ub), solar_fallback] = cap
                            b_ub.append(cap - floor * cap)
                        surplus = max(0.0, p_solar[t] - p_load[t])
                        A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = 1.0
                        A_ub[len(b_ub), exception] = solar_reserve if parallel else 0.0
                        A_ub[len(b_ub), solar_fallback] = min(buffer_kw, surplus)
                        b_ub.append(surplus)
                        price_floor = solar_price_floor.get((vehicle, t))
                        if price_floor is not None:
                            witness = solar_price_floor_columns.get((vehicle, t), solar_fallback)
                            A_ub[len(b_ub), energy_var(t)] = 1.0
                            A_ub[len(b_ub), witness] = cap
                            b_ub.append(cap + price_floor)
                        if (vehicle, t) in solar_priority_price_ceiling:
                            ceiling = solar_priority_price_ceiling[vehicle, t]
                            # The Price branch is on iff on=1 and Solar=0.
                            # It can run only if the forecast battery starts
                            # below Solar's floor and parallel PV cannot help.
                            A_ub[len(b_ub), ev_on_var(vehicle, t)] = cap if ceiling is not None else 1.0
                            A_ub[len(b_ub), solar_fallback] = -cap if ceiling is not None else -1.0
                            if ceiling is not None:
                                A_ub[len(b_ub), energy_var(t)] = 1.0
                            b_ub.append(cap + ceiling - min(1e-4, ceiling / 2) if ceiling is not None else 0.0)
                        if current_solar:
                            solar_max, solar_min = current_solar[:2]
                            price_max = plan.opportunity_power_kw
                            price_min = plan.opportunity_min_power_kw or plan.min_power_kw
                            # One physical allocation with the selected mode's power limits.
                            A_ub[len(b_ub), ev_charge_var(vehicle, t)] = 1.0
                            A_ub[len(b_ub), ev_on_var(vehicle, t)] = -price_max
                            A_ub[len(b_ub), solar_fallback] = price_max - solar_max
                            b_ub.append(0.0)
                            A_ub[len(b_ub), ev_charge_var(vehicle, t)] = -1.0
                            A_ub[len(b_ub), ev_on_var(vehicle, t)] = price_min
                            A_ub[len(b_ub), solar_fallback] = solar_min - price_min
                            b_ub.append(0.0)
                            # A running Solar session is not a Price start.
                            A_ub[len(b_ub), energy_var(t)] = -1.0
                            A_ub[len(b_ub), ev_on_var(vehicle, t)] = cap
                            A_ub[len(b_ub), solar_fallback] = -cap
                            b_ub.append(cap - min_start * cap)

        if future_solar_reservation_active:
            # Track opening inventory and actual stored solar separately from
            # grid refill. The physical-energy ceiling irreversibly spends
            # this inventory when earlier home use or other exports drain it.
            for t in range(p_n + 1):
                A_ub[len(b_ub), future_stored_energy_var(t)] = 1.0
                A_ub[len(b_ub), energy_var(t)] = -1.0
                b_ub.append(0.0)
            for t in range(p_n):
                A_ub[len(b_ub), future_solar_charge_var(t)] = 1.0
                A_ub[len(b_ub), charge_var(t)] = -1.0
                if ev_charge_active or grid_charge_cap_active:
                    A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                b_ub.append(0.0)

                # Solar cannot fund charging and also be exported, curtailed,
                # or allocated to an EV. Remaining supply serves the house.
                A_ub[len(b_ub), future_solar_charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                A_ub[len(b_ub), curtail_var(t)] = 1.0
                if ev_charge_active:
                    for vehicle in range(n_ev_vehicles):
                        A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = 1.0
                b_ub.append(max(0.0, p_solar[t]))

                A_ub[len(b_ub), future_stored_energy_var(t + 1)] = 1.0
                A_ub[len(b_ub), future_stored_energy_var(t)] = -1.0
                A_ub[len(b_ub), future_solar_charge_var(t)] = -eff * p_dt[t]
                if future_reservation_periods[t]:
                    A_ub[len(b_ub), battery_to_grid_var(t)] = p_dt[t] / eff
                b_ub.append(0.0)

                if future_reservation_periods[t]:
                    # Only inventory present before this period may fund its
                    # export. Keep the existing strongest-floor protection;
                    # same-period or future solar and grid charge add no credit.
                    A_ub[len(b_ub), future_stored_energy_var(t)] = -1.0
                    A_ub[len(b_ub), battery_to_grid_var(t)] = p_dt[t] / eff
                    A_ub[len(b_ub), future_reservation_binary_var(t)] = cap
                    b_ub.append(
                        cap - max(future_protected_energy_kwh, default=0.0)
                    )
        elif future_reservation_active:
            # Across all protected generic-export periods, spend no more than
            # the battery output that was already stored above the strongest
            # protection floor when this solve began. This prevents an earlier
            # grid-charge slot from replenishing an unlimited export loop.
            for t, active in enumerate(future_reservation_periods):
                if active:
                    A_ub[len(b_ub), battery_to_grid_var(t)] = p_dt[t]
            b_ub.append(future_export_budget_kwh)

        if cost_neutral_active:
            for day in cost_neutral_days:
                account_for_day_imports = (
                    cost_neutral_account_for_planned_imports.get(day, False)
                    if isinstance(
                        cost_neutral_account_for_planned_imports,
                        dict,
                    )
                    else cost_neutral_account_for_planned_imports
                )
                if account_for_day_imports:
                    fixed_cost_allowance = float(
                        cost_neutral_plan.fixed_cost_allowances_by_day.get(
                            day,
                            cost_neutral_caps_by_day.get(day, 0.0)
                            - cost_neutral_plan.forecast_import_costs_by_day.get(
                                day,
                                0.0,
                            ),
                        )
                    )
                else:
                    fixed_cost_allowance = max(
                        0.0,
                        cost_neutral_caps_by_day.get(day, 0.0),
                    )
                if day in cost_neutral_final_solar_days:
                    # Undo the baseline solar credit, then settle the *final*
                    # physical export. Previously, export mode could suppress
                    # native charging and create solar revenue that never
                    # reduced the battery allowance, leaving 100.1 W exports
                    # selected throughout otherwise unnecessary windows.
                    gross_allowance = (
                        cost_neutral_plan.fixed_cost_allowances_by_day[day]
                        + cost_neutral_plan.forecast_natural_export_earnings_by_day[day]
                        + (0.0 if account_for_day_imports else
                           cost_neutral_plan.forecast_import_costs_by_day.get(day, 0.0))
                    )
                    day_switch = cost_neutral_day_export_var(day)
                    for t in cost_neutral_mode_periods:
                        if p_cost_neutral_days[t] == day and not p_manual_control[t]:
                            A_ub[len(b_ub), cost_neutral_export_mode_var(t)] = 1.0
                            A_ub[len(b_ub), day_switch] = -1.0
                            b_ub.append(0.0)
                    # Bound the largest possible credit-minus-import balance
                    # from existing finite grid and quota capabilities. This
                    # relaxation applies only when no battery export is chosen.
                    maximum_balance = 0.0
                    for t in range(p_n):
                        if p_cost_neutral_days[t] != day:
                            continue
                        price = p_cost_neutral_export[t]
                        export_limit = self._grid_export_limit_kw_for_range(
                            periods[t].start, periods[t].end, default_kw=100.0,
                        )
                        maximum_balance += (
                            max(0.0, price + p_export_bonus[t]) * export_limit
                            + (max(0.0, -p_cost_neutral_import[t]) * max_grid_kw
                               if account_for_day_imports else 0.0)
                        ) * p_dt[t]
                        A_ub[len(b_ub), grid_export_var(t)] = price * p_dt[t]
                        if bonus_export_active:
                            A_ub[len(b_ub), bonus_export_var(t)] = (
                                p_export_bonus[t] * p_dt[t]
                            )
                        if account_for_day_imports:
                            A_ub[len(b_ub), grid_import_var(t)] = (
                                -p_cost_neutral_import[t] * p_dt[t]
                            )
                            if bonus_import_active:
                                A_ub[len(b_ub), bonus_import_var(t)] = (
                                    p_import_bonus[t] * p_dt[t]
                                )
                    relaxation = max(0.0, maximum_balance - gross_allowance) + 1e-6
                    A_ub[len(b_ub), day_switch] = relaxation
                    b_ub.append(gross_allowance + relaxation)
                    continue
                for t in range(p_n):
                    if p_cost_neutral_days[t] != day:
                        continue
                    if p_manual_control[t]:
                        continue
                    recognised_price = max(
                        0.0,
                        p_cost_neutral_export[t] + p_export_bonus[t],
                    )
                    A_ub[len(b_ub), battery_to_grid_var(t)] = (
                        recognised_price * p_dt[t]
                    )
                    if account_for_day_imports:
                        # Replace this day's self-consumption baseline imports
                        # with the imports caused by the emitted LP plan.
                        A_ub[len(b_ub), grid_import_var(t)] = (
                            -p_cost_neutral_import[t] * p_dt[t]
                        )
                        if bonus_import_active and p_import_bonus[t] > 0:
                            A_ub[len(b_ub), bonus_import_var(t)] = (
                                p_import_bonus[t] * p_dt[t]
                            )
                b_ub.append(fixed_cost_allowance)

        for t, pairs in refill_by_export.items():
            A_ub[len(b_ub), battery_to_grid_var(t)] = p_dt[t]
            for pair in pairs:
                A_ub[len(b_ub), refill_pair_offset + pair] = -1.0
            b_ub.append(0.0)

        for t, pairs in refill_by_charge.items():
            conversion = eff * eff * p_dt[t]
            A_ub[len(b_ub), charge_var(t)] = -conversion
            for pair in pairs:
                A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
            b_ub.append(0.0)
            if refill_requires_source_split:
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_import_var(t)] = -1.0
                b_ub.append(0.0)
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), charge_var(t)] = -1.0
                b_ub.append(0.0)
                A_ub[len(b_ub), charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_charge_var(t)] = -1.0
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), battery_to_grid_var(t)] = -1.0
                A_ub[len(b_ub), curtail_var(t)] = 1.0
                b_ub.append(max(0.0, p_solar[t]))

            solar_pairs = solar_refill.get(t, ())
            if solar_pairs:
                A_ub[len(b_ub), charge_var(t)] = -conversion
                A_ub[len(b_ub), grid_charge_var(t)] = conversion
                for pair in solar_pairs:
                    A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
                b_ub.append(0.0)
                for pair in solar_pairs:
                    A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
                for vehicle in range(n_ev_vehicles):
                    A_ub[len(b_ub), ev_solar_source_var(vehicle, t)] = conversion
                b_ub.append(max(0.0, p_solar[t] - p_load[t]) * conversion)
            for source_pairs, source_var in (
                (grid_refill.get(t, ()), grid_charge_var),
                (rebate_refill.get(t, ()), bonus_import_var),
            ):
                if source_pairs:
                    A_ub[len(b_ub), source_var(t)] = -conversion
                    for pair in source_pairs:
                        A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
                    b_ub.append(0.0)

        if paired_priority_recharge_periods:
            # Per-period pairing prevents a cheap slot before a later export
            # from being counted as its replacement.
            for export_idx, recharge_indices in (
                paired_priority_recharge_periods.items()
            ):
                A_ub[len(b_ub), discharge_var(export_idx)] = p_dt[export_idx]
                for recharge_idx in recharge_indices:
                    A_ub[len(b_ub), charge_var(recharge_idx)] = (
                        -eff * eff * p_dt[recharge_idx]
                    )
                    for pair in refill_by_charge.get(recharge_idx, ()):
                        A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
                b_ub.append(
                    max(0.0, p_load[export_idx] - p_solar[export_idx])
                    * p_dt[export_idx]
                )

            # The aggregate row prevents one future charge kWh from backing
            # multiple earlier below-acquisition priority exports.
            paired_recharge_union: set[int] = set()
            paired_home_kwh = 0.0
            for export_idx, recharge_indices in (
                paired_priority_recharge_periods.items()
            ):
                A_ub[len(b_ub), discharge_var(export_idx)] = p_dt[export_idx]
                paired_home_kwh += (
                    max(0.0, p_load[export_idx] - p_solar[export_idx])
                    * p_dt[export_idx]
                )
                paired_recharge_union.update(recharge_indices)
            for recharge_idx in paired_recharge_union:
                A_ub[len(b_ub), charge_var(recharge_idx)] = (
                    -eff * eff * p_dt[recharge_idx]
                )
                for pair in refill_by_charge.get(recharge_idx, ()):
                    A_ub[len(b_ub), refill_pair_offset + pair] = 1.0
            b_ub.append(paired_home_kwh)

        if bonus_export_active:
            for t in bonus_export_periods:
                # Only physical exports can consume the capped ZeroHero bucket.
                A_ub[len(b_ub), bonus_export_var(t)] = 1.0
                A_ub[len(b_ub), grid_export_var(t)] = -1.0
                b_ub.append(0.0)

            for t in bonus_export_periods:
                # Intentional battery export must fit inside the bonus bucket.
                # Solar surplus may still export at the base FiT outside it.
                A_ub[len(b_ub), grid_export_var(t)] = 1.0
                A_ub[len(b_ub), bonus_export_var(t)] = -1.0
                b_ub.append(max(0.0, p_solar[t] - p_load[t]))

            if grouped_export_bonus:
                for group_id, cap_kwh in export_group_caps.items():
                    for t in bonus_export_periods:
                        if p_export_groups[t] == group_id:
                            A_ub[len(b_ub), bonus_export_var(t)] = p_dt[t]
                    b_ub.append(max(0.0, float(cap_kwh)))
            else:
                for t in bonus_export_periods:
                    A_ub[len(b_ub), bonus_export_var(t)] = p_dt[t]
                b_ub.append(max(0.0, float(export_bonus_cap_kwh or 0.0)))

        if bonus_import_active:
            for t in bonus_import_periods:
                # Only physical grid imports can consume the capped
                # ZeroCharge/free-import bucket.
                A_ub[len(b_ub), bonus_import_var(t)] = 1.0
                A_ub[len(b_ub), grid_import_var(t)] = -1.0
                b_ub.append(0.0)

            import_group_caps = self._quota_import_caps_by_group
            if import_group_caps and any(p_import_groups):
                for group_id, cap_kwh in import_group_caps.items():
                    for t in bonus_import_periods:
                        if p_import_groups[t] == group_id:
                            A_ub[len(b_ub), bonus_import_var(t)] = p_dt[t]
                    b_ub.append(max(0.0, float(cap_kwh)))
            else:
                for t in bonus_import_periods:
                    A_ub[len(b_ub), bonus_import_var(t)] = p_dt[t]
                b_ub.append(max(0.0, float(import_bonus_cap_kwh or 0.0)))

        if grid_charge_cap_active:
            for t in range(p_n):
                # grid_charge[t] <= battery_charge[t]
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), charge_var(t)] = -1.0
                b_ub.append(0.0)

                # grid_charge[t] <= grid_import[t]
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_import_var(t)] = -1.0
                b_ub.append(0.0)

                # battery_charge[t] - grid_charge[t] <= available solar surplus.
                # This lets solar charge above the cap while every kW of charge
                # beyond exogenous surplus is counted as grid-to-battery energy.
                A_ub[len(b_ub), charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_charge_var(t)] = -1.0
                b_ub.append(max(0.0, p_solar[t] - p_load[t]))

                grid_charge_limit_kw = self._charge_limit_kw(
                    p_load[t],
                    p_solar[t],
                    True
                    if p_manual_control[t] and p_mode[t] == "charge"
                    else p_grid_charge_allowed[t],
                )
                # A grid-charge flow activates the conditional SOC-cap row.
                A_ub[len(b_ub), grid_charge_var(t)] = 1.0
                A_ub[len(b_ub), grid_charge_cap_binary_var(t)] = (
                    -grid_charge_limit_kw
                )
                b_ub.append(0.0)

                # When active, grid energy may fill only the headroom present
                # at the start of this period. Prior-period discharge therefore
                # reopens headroom, while solar may still lift E[t+1] above the
                # cap and same-period discharge cannot launder grid energy.
                A_ub[len(b_ub), energy_var(t)] = 1.0
                A_ub[len(b_ub), grid_charge_var(t)] = eff * p_dt[t]
                if p_manual_control[t] and p_mode[t] == "charge":
                    b_ub.append(cap)
                else:
                    A_ub[len(b_ub), grid_charge_cap_binary_var(t)] = (
                        grid_charge_cap_big_m_kwh
                    )
                    b_ub.append(
                        grid_charge_cap_energy_kwh + grid_charge_cap_big_m_kwh
                    )

        # === Pre-window SOC floor ===
        # Force soc[pre_window_slot - 1] >= target so the battery is filled
        # before a known high-value export window (e.g. Flow Power Happy Hour).
        # The 48 h rolling horizon otherwise places grid-charge slots at the
        # globally cheapest periods, which often misses today's HH entirely.
        # Cap target at what's physically reachable to keep the LP feasible.
        if pre_window_boundary is not None and pre_window_boundary > 0:
            if (
                pre_window_effective_target is not None
                and pre_window_effective_target > 0.0
            ):
                A_ub[len(b_ub), energy_var(pre_window_boundary)] = -1.0
                b_ub.append(-pre_window_effective_target * cap)
                _LOGGER.debug(
                    "Pre-window SOC floor: target=%.1f%% (capped from %.1f%%) "
                    "at slot %d (%.1f h ahead), current=%.1f%%",
                    pre_window_effective_target * 100,
                    self.pre_window_soc_target * 100,
                    self.pre_window_slot,
                    sum(p_dt[:pre_window_boundary]),
                    soc_0 * 100,
                )
            else:
                # Keep A_ub row count aligned with b_ub when the pre-window
                # request has no positive effective deadline target. A target
                # below the starting SOC still needs the row above: later
                # natural self-consumption must not spend the SOC reserved for
                # the future deadline.
                b_ub.append(0.0)

        solar_prefill_ceilings = self._pre_window_solar_prefill_ceilings(
            pre_window_boundary=pre_window_boundary,
            target_soc=pre_window_effective_target,
            solar=p_solar,
            load=p_load,
            dt_hours=p_dt,
            reserve_floor=reserve_floor,
            current_soc=soc_0,
            charge_pinned=charge_pinned_periods,
        )

        if cost_neutral_active and solar_prefill_ceilings is not None:
            # Cost Neutral's native-mode witness requires the inverter's
            # available solar surplus to enter the battery before settlement.
            # A headroom ceiling calculated from that same future solar can be
            # lower than the SOC immediately after an unavoidable native
            # charge, making the LP infeasible before it can select either a
            # native or forced-charge mode. Raise only the affected boundary
            # to the native-solar trajectory; the ceiling still applies to
            # discretionary grid top-up and hardware reserve floors remain
            # unchanged.
            native_soc = soc_0
            for t in range(p_n):
                net_load_kw = max(0.0, p_load[t] - p_solar[t])
                discharge_kw = min(
                    self.max_discharge_kw,
                    net_load_kw,
                    max(
                        0.0,
                        (native_soc - self_consumption_floor)
                        * cap
                        * eff
                        / max(p_dt[t], 1e-9),
                    ),
                )
                native_soc = max(
                    self_consumption_floor,
                    native_soc - discharge_kw * p_dt[t] / max(eff * cap, 1e-9),
                )
                if t in cost_neutral_natural_periods:
                    solar_charge_kw = min(
                        self.max_charge_kw,
                        max(0.0, p_solar[t] - p_load[t]),
                    )
                    native_soc = min(
                        1.0,
                        native_soc
                        + solar_charge_kw * eff * p_dt[t] / max(cap, 1e-9),
                    )
                    if solar_prefill_ceilings[t + 1] is not None:
                        solar_prefill_ceilings[t + 1] = max(
                            solar_prefill_ceilings[t + 1],
                            native_soc,
                        )

        # === Variable bounds ===
        # Cap grid at 100 kW by default (generous safety limit; prevents
        # unbounded LP if a price accidentally goes negative or zero). Sites
        # with a known DNSP/export limit override the export side so the LP
        # models the same physical cap the runtime controller will enforce.
        period_grid_export_limits_kw = [
            self._grid_export_limit_kw_for_range(
                period.start,
                period.end,
                default_kw=100.0,
            )
            for period in periods
        ]

        def _export_acquisition_threshold(t: int) -> float:
            threshold = p_effective_acquisition[t]
            if _priority_export_slot(t):
                threshold = min(
                    threshold,
                    future_priority_recharge_cost[t],
                )
            return threshold

        acquisition_blocked_periods = sum(
            1
            for t in range(p_n)
            if p_allow_export[t]
            and not _cost_neutral_export_slot(t)
            and t not in solar_backed_priority_exports
            and t not in refill_by_export
            and acquisition_cost_kwh > 0
            and (p_export[t] + p_export_bonus[t])
            < _export_acquisition_threshold(t)
        )
        active_export_constraint_reasons = []
        if future_reservation_active:
            active_export_constraint_reasons.append(
                "future_self_consumption_energy_reservation"
            )
        if acquisition_blocked_periods:
            active_export_constraint_reasons.append("acquisition_cost")
        battery_export_constraints = {
            "active_reasons": active_export_constraint_reasons,
            "future_reservation_active": future_reservation_active,
            "future_reservation_periods": sum(future_reservation_periods),
            "future_reserved_kwh": round(
                max(
                    (
                        future_self_consumption_reservations[t]
                        for t in range(p_n)
                        if future_reservation_periods[t]
                    ),
                    default=0.0,
                ),
                6,
            ),
            "future_protected_energy_kwh": round(
                max(future_protected_energy_kwh, default=0.0),
                6,
            ),
            "future_export_budget_kwh": round(future_export_budget_kwh, 6),
            "future_solar_budget_active": future_solar_reservation_active,
            "future_planned_export_kwh": 0.0,
            "acquisition_blocked_periods": acquisition_blocked_periods,
        }

        if smart_solar_credit:
            for t in range(solar_credit_horizon - 1):
                period = periods[t]
                duration = p_dt[t] * eff
                reference = math.fsum(smart_solar_credit[period.start:period.end]) / (period.end - period.start)
                # Accumulate only increases above independently planned grid
                # charging. A skipped refill elsewhere cannot cancel them.
                # PV needed by the house cannot be relabelled as surplus by
                # importing on the house's behalf.
                for column, credit_kw in (
                    (None, 0.0), (grid_charge_var(t), reference),
                    (charge_var(t), reference + max(0.0, p_solar[t] - p_load[t])),
                ):
                    row = len(b_ub)
                    A_ub[row, solar_credit_offset + t] = 1.0
                    A_ub[row, solar_credit_offset + t + 1] = -1.0
                    if column is not None:
                        A_ub[row, column] = duration
                    b_ub.append(credit_kw * duration)

        smart_target_rows = {}
        if ev_charge_active:
            for vehicle, branch in overlap_by_vehicle.items():
                for t in overlapping_periods[vehicle]:
                    # One physical charger, with mutually exclusive policy lanes.
                    A_ub[len(b_ub), ev_on_var(vehicle, t)] = 1.0
                    A_ub[len(b_ub), ev_on_var(branch, t)] = 1.0
                    b_ub.append(1.0)
            for vehicle, physical_cap in physical_ev_caps.items():
                plan = ev_plans_lp[vehicle]
                for lane in vehicle_lanes(vehicle):
                    for t in range(p_n):
                        A_ub[len(b_ub), ev_charge_var(lane, t)] = ev_delivered_per_kw(plan, lane, t)
                b_ub.append(physical_cap)
            for vehicle, target in smart_targets.items():
                plan = ev_plans_lp[vehicle]
                branch = overlap_by_vehicle.get(vehicle)
                periods_shared = overlapping_periods.get(vehicle, ())
                smart_used = smart_used_columns.get(vehicle)
                if smart_used is not None:
                    for lane in vehicle_lanes(vehicle):
                        for t in range(p_n):
                            if (p_ev_max_by_vehicle[lane][t] > 1e-6
                                    and not is_opportunistic_period(lane, t)):
                                A_ub[len(b_ub), ev_on_var(lane, t)] = 1.0
                                A_ub[len(b_ub), smart_used] = -1.0
                                b_ub.append(0.0)
                smart_target_rows[vehicle] = len(b_ub)
                for t in range(p_n):
                    if (not is_opportunistic_period(vehicle, t) or t in periods_shared
                            or (vehicle in mixed_priority and periods[t].start <= smart_deadlines[vehicle])):
                        A_ub[len(b_ub), ev_charge_var(vehicle, t)] = ev_stage_credit(
                            plan, smart_deadlines[vehicle], t
                        )
                    if branch is not None and t in periods_shared:
                        A_ub[len(b_ub), ev_charge_var(branch, t)] = ev_stage_credit(
                            plan, smart_deadlines[vehicle], t
                        )
                A_ub[len(b_ub), smart_excess_columns[vehicle]] = -1.0
                # Optional energy can already exceed the target. Apply the
                # target cap only when Smart also contributes energy.
                allowance = plan.optional_capacity_kwh if smart_used is not None else 0.0
                if smart_used is not None:
                    A_ub[len(b_ub), smart_used] = allowance
                b_ub.append(target + allowance)
            for vehicle, plan in ev_optional_plans:
                for lane in vehicle_lanes(vehicle):
                    for t in range(p_n):
                        A_ub[len(b_ub), ev_charge_var(lane, t)] = ev_delivered_per_kw(plan, lane, t)
                b_ub.append(plan.optional_capacity_kwh)
                if vehicle in ev_value_bands:
                    for idx, _, _ in ev_value_bands[vehicle]:
                        A_ub[len(b_ub), idx] = 1.0
                    for lane in vehicle_lanes(vehicle):
                        for t in range(p_n):
                            A_ub[len(b_ub), ev_charge_var(lane, t)] = -ev_delivered_per_kw(plan, lane, t)
                    b_ub.append(0.0)
                required_bands = ev_required_value_bands.get(vehicle)
                if required_bands:
                    for sign in (-1.0, 1.0):
                        for idx, _, _ in required_bands:
                            A_ub[len(b_ub), idx] = sign
                        for lane in vehicle_lanes(vehicle):
                            for t in range(p_n):
                                if not is_opportunistic_period(lane, t):
                                    A_ub[len(b_ub), ev_charge_var(lane, t)] = -sign * ev_delivered_per_kw(plan, lane, t)
                        b_ub.append(0.0)
            for vehicle, t, gate, plan in ev_price_gates:
                # Reproduce the live cutoff at the beginning of an actual
                # control slot (not a hard cap that could mandate subminimum
                # amps). All earlier delivered energy counts regardless of
                # whether it came from grid, solar or the home battery.
                big_m = plan.optional_capacity_kwh + plan.recovery_threshold_kwh + 1.0
                sign = -gate
                for lane in vehicle_lanes(vehicle):
                    for earlier in range(t):
                        A_ub[len(b_ub), ev_charge_var(lane, earlier)] = (
                            sign * ev_delivered_per_kw(plan, lane, earlier)
                        )
                A_ub[len(b_ub), ev_on_var(vehicle, t)] = big_m
                solar_fallback = ev_solar_fallback_columns.get((vehicle, t))
                if solar_fallback is not None:
                    A_ub[len(b_ub), solar_fallback] = -big_m
                # At threshold the live policy uses the ordinary cutoff.
                b_ub.append(big_m + sign * plan.recovery_threshold_kwh - (1e-4 if gate < 0 else 0.0))
                # Priority Solar can displace eligible Price, and economic
                # Solar can compete with it. Otherwise require ineligibility
                # by EV SoC unless the separate battery-floor witness is on.
                if (solar_fallback is not None and not plan.solar_economic_alternative
                        and (vehicle, t) not in solar_priority_price_ceiling):
                    for lane in vehicle_lanes(vehicle):
                        for earlier in range(t):
                            A_ub[len(b_ub), ev_charge_var(lane, earlier)] = (
                                -sign * ev_delivered_per_kw(plan, lane, earlier)
                            )
                    A_ub[len(b_ub), solar_fallback] = big_m
                    floor_witness = solar_price_floor_columns.get((vehicle, t))
                    if floor_witness is not None:
                        A_ub[len(b_ub), floor_witness] = -big_m
                    b_ub.append(big_m - sign * plan.recovery_threshold_kwh - (1e-4 if gate > 0 else 0.0))
            for gate, before, after in ev_value_steps:
                # No later energy can earn value before all stored kWh below
                # the upward step have actually been filled.
                for idx, _, _ in before:
                    A_ub[len(b_ub), idx] = -1.0
                A_ub[len(b_ub), gate] = sum(energy for _, energy, _ in before)
                b_ub.append(0.0)
                for idx, _, _ in after:
                    A_ub[len(b_ub), idx] = 1.0
                A_ub[len(b_ub), gate] = -sum(energy for _, energy, _ in after)
                b_ub.append(0.0)
            # Grid refilling is allowed for the house, but cannot raise a
            # no-grid EV's above-floor battery budget. This conservative
            # bound uses only opening energy and non-grid replenishment.
            grid_charge_hours = [eff * hours for hours in p_dt]
            grid_charge_bound_kwh = self.max_charge_kw * math.fsum(grid_charge_hours)
            floor_margin = cap + grid_charge_bound_kwh
            for vehicle, t in no_grid_floor_periods:
                row = len(b_ub)
                A_ub[row, energy_var(t + 1)] = -1.0
                A_ub[row, ev_on_var(vehicle, t)] = floor_margin
                for earlier in range(t + 1):
                    A_ub[row, grid_charge_var(earlier)] = grid_charge_hours[earlier]
                fallback_col = ev_solar_fallback_columns.get((vehicle, t))
                if fallback_col is not None:
                    A_ub[row, fallback_col] = -floor_margin
                b_ub.append(floor_margin - cap * ev_stop_floor_soc(vehicle, t))

            # Deliver the requested EV energy by the end of its window.
            # Deliberately soft: a hard row would make the whole solve
            # infeasible whenever the car cannot physically finish in time,
            # dropping every user to the greedy fallback over one vehicle.
            # The shortfall price sits above any realistic import price, so
            # the LP only leaves energy undelivered when it must.
            for stage, (vehicle, stage_slot, stage_kwh) in enumerate(ev_stages):
                plan = ev_plans_lp[vehicle]
                for t in range(p_n):
                    credit = ev_stage_credit(plan, stage_slot, t)
                    if credit > 0.0:
                        for lane in vehicle_lanes(vehicle):
                            A_ub[len(b_ub), ev_charge_var(lane, t)] = -credit
                A_ub[len(b_ub), ev_shortfall_var(stage)] = -1.0
                b_ub.append(-stage_kwh)

        bounds = []
        for t in range(p_n):
            bounds.append((0, max_grid_kw))  # grid_import

        # Grid export is always allowed for solar surplus. When battery export is
        # disabled, cap export to exogenous surplus so the LP cannot invent
        # grid-import -> grid-export or battery -> grid arbitrage.
        for t in range(p_n):
            max_grid_export_kw = period_grid_export_limits_kw[t]
            if (
                p_mode[t] == "self_use"
                and p_cost_neutral[t]
                and p_allow_export[t]
            ):
                export_limit_kw = max_grid_export_kw
                if self.max_battery_export_kw is not None:
                    solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                    export_limit_kw = min(
                        export_limit_kw,
                        solar_surplus_kw + self.max_battery_export_kw,
                    )
                bounds.append((0, export_limit_kw))
                continue
            if p_mode[t] is not None and p_mode[t] != "export":
                solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                bounds.append((0, min(max_grid_export_kw, solar_surplus_kw)))
                continue
            if p_allow_export[t]:
                export_limit_kw = max_grid_export_kw
                if self.max_battery_export_kw is not None:
                    solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                    export_limit_kw = min(
                        export_limit_kw,
                        solar_surplus_kw + self.max_battery_export_kw,
                    )
                bounds.append((0, export_limit_kw))  # grid_export
            else:
                solar_surplus_kw = max(0.0, p_solar[t] - p_load[t])
                bounds.append((0, min(max_grid_export_kw, solar_surplus_kw)))

        for t in range(p_n):
            if p_mode[t] in ("export", "idle"):
                bounds.append((0, 0.0))
                continue
            if p_mode[t] in ("self_use", "no_discharge"):
                bounds.append((
                    0,
                    0.0
                    if p_block_charge[t]
                    else self._charge_limit_kw(
                        p_load[t],
                        p_solar[t],
                        False,
                    ),
                ))
                continue
            if p_manual_control[t] and p_mode[t] == "charge":
                upper = self._charge_limit_kw(
                    p_load[t],
                    p_solar[t],
                    True,
                )
                fixed_charge = min(upper, p_required_charge[t])
                bounds.append((fixed_charge, fixed_charge))
                continue
            export_profitable_slot = _profitable_export_slot(t)
            priority_export_slot = _priority_export_slot(t)
            future_self_consumption_value = future_self_consumption_values[t]
            solar_only_export_refill = _solar_only_export_refill_slot(t)
            if p_block_charge[t] or priority_export_slot:
                # Explicit export/charge blocks retain their existing hard
                # zero-charge behavior, including during solar surplus.
                bounds.append((0, 0.0))
            elif (
                export_profitable_slot
                and p_price_valid_slots[t]
                and not future_self_consumption_value
            ):
                # A generic positive FiT is not enough to permit
                # grid-import-to-export passthrough. If forecast solar is
                # available, admit only its surplus so it can be stored for
                # later use.
                bounds.append((
                    0,
                    self._charge_limit_kw(
                        p_load[t], p_solar[t], False
                    )
                    if solar_only_export_refill
                    else 0.0,
                ))
            elif not allow_grid_charge:
                bounds.append((
                    0,
                    self._charge_limit_kw(
                        p_load[t], p_solar[t], allow_grid_charge
                    ),
                ))
            else:
                bounds.append((
                    0,
                    self._charge_limit_kw(
                        p_load[t],
                        p_solar[t],
                        p_grid_charge_allowed[t],
                    ),
                ))  # battery_charge

        for t in range(p_n):
            if p_mode[t] in ("charge", "idle", "no_discharge"):
                bounds.append((0, 0.0))
                continue
            if p_mode[t] == "self_use":
                net_load_kw = max(0.0, p_load[t] - p_solar[t])
                ev_battery_capability = (
                    sum(
                        p_ev_max_by_vehicle[vehicle][t]
                        for vehicle in range(n_ev_vehicles)
                        if p_ev_allow_battery[vehicle][t]
                    )
                    if ev_charge_active
                    else 0.0
                )
                if p_cost_neutral[t] and p_allow_export[t]:
                    upper = self.max_discharge_kw
                    if self.max_battery_export_kw is not None:
                        upper = min(
                            upper,
                            net_load_kw
                            + ev_battery_capability
                            + self.max_battery_export_kw,
                        )
                else:
                    upper = min(
                        self.max_discharge_kw,
                        net_load_kw + ev_battery_capability,
                    )
                lower = min(
                    upper,
                    max(0.0, p_required_self_use[t]),
                )
                bounds.append((lower, upper))
                continue
            if p_manual_control[t] and p_mode[t] == "export":
                upper = self.max_discharge_kw
                fixed_discharge = min(upper, p_required_discharge[t])
                bounds.append((fixed_discharge, fixed_discharge))
                continue
            restrict_to_self_consumption = (
                not p_manual_control[t]
                and (
                    not p_allow_export[t]
                    or (
                        not _cost_neutral_export_slot(t)
                        and t not in solar_backed_priority_exports
                        and t not in refill_by_export
                        and acquisition_cost_kwh > 0
                        and (p_export[t] + p_export_bonus[t])
                        < _export_acquisition_threshold(t)
                    )
                )
            )
            if restrict_to_self_consumption:
                # Allow discharge only for self-consumption (serving home load)
                net_load_kw = max(0.0, p_load[t] - p_solar[t])
                ev_battery_capability = (
                    sum(
                        p_ev_max_by_vehicle[vehicle][t]
                        for vehicle in range(n_ev_vehicles)
                        if p_ev_allow_battery[vehicle][t]
                    )
                    if ev_charge_active
                    else 0.0
                )
                max_self_consumption = net_load_kw + ev_battery_capability
                bounds.append((0, min(self.max_discharge_kw, max_self_consumption)))
            elif self.max_battery_export_kw is not None:
                # Target-export batteries receive a grid-export power command.
                # The battery still has to cover local load before any surplus
                # reaches the grid, so do not let the command cap masquerade as
                # a total battery-discharge cap during export windows.
                net_load_kw = max(0.0, p_load[t] - p_solar[t])
                bounds.append((
                    0,
                    min(
                        self.max_discharge_kw,
                        net_load_kw + self.max_battery_export_kw,
                    ),
                ))
            else:
                bounds.append((0, self.max_discharge_kw))  # battery_discharge

        for t in range(p_n):
            if refill_requires_source_split and t not in refill_by_charge:
                bounds.append((0, 0.0))
                continue
            if p_manual_control[t] and p_mode[t] == "charge":
                bounds.append((
                    0,
                    self._charge_limit_kw(p_load[t], p_solar[t], True),
                ))
                continue
            if (
                not allow_grid_charge
                or p_block_charge[t]
                or not p_grid_charge_allowed[t]
                or _solar_only_export_refill_slot(t)
            ):
                bounds.append((0, 0.0))
            else:
                bounds.append((
                    0,
                    self._charge_limit_kw(
                        p_load[t],
                        p_solar[t],
                        p_grid_charge_allowed[t],
                    ),
                ))

        for t in range(p_n):
            bounds.append((0, max(0.0, p_solar[t])))  # solar_curtail

        if bonus_export_active:
            for t in range(p_n):
                bonus_limit_kw = (
                    period_grid_export_limits_kw[t]
                    if p_export_bonus[t] > 0
                    else 0.0
                )
                bounds.append((0, bonus_limit_kw))

        if bonus_import_active:
            for t in range(p_n):
                bonus_limit_kw = max_grid_kw if p_import_bonus[t] > 0 else 0.0
                bounds.append((0, bonus_limit_kw))

        bounds.extend((0.0, 1.0) for _ in direction_columns)

        if grid_charge_cap_active:
            for _t in range(p_n):
                bounds.append((0.0, 1.0))

        if future_reservation_active:
            for t in range(p_n):
                bounds.append(
                    (0.0, 1.0)
                    if future_reservation_periods[t]
                    else (0.0, 0.0)
                )

        if future_solar_reservation_active:
            for t in range(p_n):
                bounds.append((0.0, max(0.0, p_solar[t] - p_load[t])))
            bounds.append((soc_0 * cap, soc_0 * cap))
            bounds.extend((0.0, cap) for _t in range(p_n))

        if battery_to_grid_active:
            for t in range(p_n):
                bounds.append((
                    0.0,
                    min(
                        self.max_discharge_kw,
                        period_grid_export_limits_kw[t],
                    ),
                ))

        if ev_charge_active:
            for vehicle in range(n_ev_vehicles):
                capability = p_ev_max_by_vehicle[vehicle]
                for t in range(p_n):
                    bounds.append((0.0, capability[t]))
            # A stage's shortfall can never exceed the energy it asked for.
            for _vehicle, _stage_slot, stage_kwh in ev_stages:
                bounds.append((0.0, stage_kwh))
            for permissions in (
                p_ev_allow_grid,
                p_ev_allow_solar,
                p_ev_allow_battery,
            ):
                for vehicle in range(n_ev_vehicles):
                    capability = p_ev_max_by_vehicle[vehicle]
                    for t in range(p_n):
                        permitted = permissions[vehicle][t]
                        if permissions is p_ev_allow_battery and (vehicle, t) in boost_source_slots:
                            permitted = permitted and (vehicle, t) in boost_source_columns
                        bounds.append((0.0, capability[t] if permitted else 0.0))
            # Charger on.
            for vehicle in range(n_ev_vehicles):
                for t in range(p_n):
                    bounds.append(
                        (0.0, 1.0)
                        if p_ev_max_by_vehicle[vehicle][t] > 1e-9
                        else (0.0, 0.0)
                    )
            # Charger start.
            for vehicle in range(n_ev_vehicles):
                for t in range(p_n):
                    bounds.append(
                        (0.0, 1.0)
                        if p_ev_max_by_vehicle[vehicle][t] > 1e-9
                        else (0.0, 0.0)
                    )
            # Battery-above-floor classification must remain free even when
            # this vehicle has no charging capability in the period: battery
            # energy is a shared state and may still be above its EV floor.
            for vehicle in range(n_ev_vehicles):
                for t in range(p_n):
                    bounds.append((0.0, 1.0))
            # Strict-solar minimum-start exception.
            for vehicle in range(n_ev_vehicles):
                for t in range(p_n):
                    bounds.append(
                        (0.0, 1.0)
                        if p_ev_max_by_vehicle[vehicle][t] > 1e-9
                        and (p_ev_allow_min_start_solar_exception[vehicle][t]
                             or (vehicle, t) in ev_solar_fallback_columns)
                        else (0.0, 0.0)
                    )
            bounds.extend((0.0, 1.0) for _ in ev_solar_fallback_columns)
            for vehicle, t in ev_boost_start_columns:
                boost_allowed = boost_reference is None or (vehicle, t) in boost_budgets
                pilot_allowed = boost_allowed and p_ev_allow_grid[vehicle][t]
                bounds.extend(((0.0, float(pilot_allowed)), (0.0, float(boost_allowed))))
            bounds.extend((0., 1.) for _ in boost_source_columns)
            bounds.extend((0.0, 1.0) for _ in solar_price_floor_columns)

        if cost_neutral_active:
            for t in range(p_n):
                if not p_cost_neutral[t] or p_mode[t] in (
                    "charge",
                    "idle",
                ):
                    bounds.append((0.0, 0.0))
                elif p_mode[t] == "export":
                    bounds.append((1.0, 1.0))
                else:
                    bounds.append((0.0, 1.0))

            for t in range(p_n):
                if t in cost_neutral_natural_periods:
                    bounds.append((0.0, 1.0))
                else:
                    bounds.append((0.0, 0.0))

            if ev_charge_active:
                for t in range(p_n):
                    upper_surplus = max(0.0, p_solar[t] - p_load[t])
                    bounds.append(
                        (0.0, upper_surplus)
                        if p_cost_neutral[t]
                        else (0.0, 0.0)
                    )
                for _ in range(4):
                    for t in range(p_n):
                        bounds.append(
                            (0.0, 1.0)
                            if t in cost_neutral_natural_periods
                            else (0.0, 0.0)
                        )
            else:
                for t in range(p_n):
                    bounds.append(
                        (0.0, 1.0)
                        if t in cost_neutral_natural_periods
                        else (0.0, 0.0)
                    )

        bounds.extend((0.0, 1.0) for _ in cost_neutral_final_solar_days)
        for bands in ev_value_bands.values():
            bounds.extend((0.0, energy) for _, energy, _ in bands)
        for bands in ev_required_value_bands.values():
            bounds.extend((0.0, energy) for _, energy, _ in bands)
        bounds.extend((0.0, 1.0) for _ in ev_value_steps)
        # Most solves can meet Smart targets without any excess. Start with
        # an exact cap, even when importing more would improve the bill.
        bounds.extend((0.0, 0.0) for _ in smart_excess_columns)
        bounds.extend((0.0, 1.0) for _ in smart_used_columns)
        bounds.extend((0.0, None) for _ in refill_pairs)

        bounds.extend((0.0, limit) for limit in max_earlier_charge_kwh[:solar_credit_horizon])
        bounds.append((soc_0 * cap, soc_0 * cap))
        for t in range(1, p_n + 1):
            upper_soc = solar_prefill_ceilings[t]
            upper = cap if upper_soc is None else upper_soc * cap
            lower = reserve_floor[t] * cap
            if t == p_n and minimum_terminal_soc is not None:
                # Compare using the incumbent's ending energy, not an apparent
                # saving from spending extra stored energy at the horizon edge.
                lower = max(lower, (minimum_terminal_soc - 0.00005) * cap)
                if lower > max(reserve_floor[t] * cap, upper):
                    return self._empty_result()
            bounds.append((lower, max(lower, upper)))

        A_eq = A_eq.tocsr()
        A_ub = A_ub.tocsr()
        formulation_time_s = time.monotonic() - formulation_start

        # === Solve ===
        _LOGGER.debug(
            "Solving LP: %d base steps, %d periods, %d variables, %d constraints, "
            "%d nonzeros, %.0fs limit",
            n,
            p_n,
            num_vars,
            A_eq.shape[0] + A_ub.shape[0],
            A_eq.nnz + A_ub.nnz,
            solve_time_limit,
        )

        solver_start = wall_start = time.monotonic()
        price_pv_floor = _PRICE_BATTERY_PV_FLOOR_KW.get()
        protected_price_vehicles = [
            v for v, plan in ev_optional_plans
            if plan.price_battery_priority_now and plan.opportunity_power_kw > 1e-6
        ]
        paid_price_hold_vehicles = {
            v for v, plan in ev_optional_plans
            if plan.price_site_hold_now and v in protected_price_vehicles and p_import[0] > 0 and p_ev_allow_grid[v][0]
        }
        for v in paid_price_hold_vehicles:
            # A live paid Price bid must pay for the whole site's residual
            # load while the inverter holds discharge. Do not make the same
            # requirement of the independently selected Solar alternative.
            row = [0.0] * num_vars
            row[discharge_var(0)] = 1.0
            row[ev_on_var(v, 0)] = self.max_discharge_kw
            if (solar_branch := ev_solar_fallback_columns.get((v, 0))) is not None:
                row[solar_branch] = -self.max_discharge_kw
            A_ub = A_ub.with_row(row)
            b_ub.append(self.max_discharge_kw)
        if price_pv_floor is not None and price_pv_floor > 1e-6:
            for v in protected_price_vehicles:
                row = [0.0] * num_vars
                row[charge_var(0)] = -1.0
                row[grid_charge_var(0)] = 1.0
                row[ev_on_var(v, 0)] = price_pv_floor
                if (solar_branch := ev_solar_fallback_columns.get((v, 0))) is not None:
                    row[solar_branch] = -price_pv_floor
                A_ub = A_ub.with_row(row)
                b_ub.append(0.0)
        opportunity_bounds = list(bounds)
        # Establish present battery priority without this car's speculative
        # horizon demand. Otherwise it can cause the very lack of headroom that
        # makes its forecast deferral appear feasible. Other cars/deadlines do
        # not belong to this counterfactual.
        charge_now_vehicles = [
            vehicle for vehicle, plan in ev_optional_plans
            if plan.charge_now and plan.opportunity_power_kw > 1e-6
        ]
        solar_priority_vehicles = [
            vehicle for vehicle, plan in ev_optional_plans
            if plan.solar_priority_now and plan.opportunity_power_kw > 1e-6
        ]
        priority_now_vehicles = set(charge_now_vehicles) | set(solar_priority_vehicles)
        joint_economic_ids = [
            plan.vehicle_id for vehicle, plan in ev_optional_plans
            if vehicle not in priority_now_vehicles and plan.optional_only and plan.opportunity_power_kw > 1e-6
        ]
        legacy_opportunity_vehicles = [
            vehicle for vehicle, plan in enumerate(ev_plans_lp)
            if ev_charge_active and not plan.optional_only and plan.opportunity_power_kw > 1e-6
            and not is_opportunistic_period(vehicle, 0)
        ]
        if legacy_opportunity_vehicles or charge_now_vehicles or mixed_priority:
            bounds = list(bounds)
            for vehicle in legacy_opportunity_vehicles:
                idx = ev_charge_var(vehicle, 0)
                bounds[idx] = (bounds[idx][0], p_ev_required_max_by_vehicle[vehicle][0])
            for vehicle in charge_now_vehicles:
                for t in range(p_n):
                    if is_opportunistic_period(vehicle, t):
                        bounds[ev_charge_var(vehicle, t)] = (0.0, 0.0)
            for vehicle in mixed_priority.intersection(solar_priority_vehicles):
                bounds[ev_charge_var(vehicle, 0)] = (0.0, 0.0)
        integer_indices = [gate for gate, _, _ in ev_value_steps]
        integer_indices.extend(smart_used_columns.values())
        integer_indices.extend(ev_solar_fallback_columns.values())
        integer_indices.extend(solar_price_floor_columns.values())
        integer_indices.extend(direction_columns.values())
        if grid_charge_cap_active:
            integer_indices.extend(
                range(
                    grid_charge_cap_binary_offset,
                    grid_charge_cap_binary_offset + p_n,
                )
            )
        if future_reservation_active:
            integer_indices.extend(
                range(
                    future_reservation_binary_offset,
                    future_reservation_binary_offset + p_n,
                )
            )
        if cost_neutral_active:
            integer_indices.extend(
                range(
                    cost_neutral_export_mode_offset,
                    cost_neutral_export_mode_offset + p_n,
                )
            )
            integer_indices.extend(
                range(
                    cost_neutral_charge_mode_offset,
                    cost_neutral_charge_mode_offset + p_n,
                )
            )
            if ev_charge_active:
                integer_indices.extend(
                    range(
                        cost_neutral_surplus_sign_offset,
                        cost_neutral_surplus_sign_offset + p_n,
                    )
                )
                for offset in (
                    cost_neutral_min_surplus_offset,
                    cost_neutral_min_power_offset,
                    cost_neutral_min_capacity_offset,
                ):
                    integer_indices.extend(range(offset, offset + p_n))
            else:
                integer_indices.extend(
                    range(
                        cost_neutral_saturation_offset,
                        cost_neutral_saturation_offset + p_n,
                    )
                )
        if ev_charge_active:
            integer_indices.extend(
                range(
                    ev_on_binary_offset,
                    ev_on_binary_offset + n_ev_vehicles * p_n,
                )
            )
            # Start is implied integral by the three transition rows and the
            # binary on/off states (including the initial state). Keep its
            # bounds and every start/SOC policy row, but avoid a redundant
            # branching decision.
            integer_indices.extend(
                range(
                    ev_battery_available_binary_offset,
                    ev_battery_available_binary_offset
                    + n_ev_vehicles * p_n,
                )
            )
            integer_indices.extend(
                range(
                    ev_solar_exception_binary_offset,
                    ev_solar_exception_binary_offset
                    + n_ev_vehicles * p_n,
                )
            )
        integer_indices.extend(range(
            cost_neutral_day_export_offset,
            cost_neutral_day_export_offset + len(cost_neutral_final_solar_days),
        ))
        integer_indices.extend(col for pair in ev_boost_start_columns.values() for col in pair)
        integer_indices.extend(boost_source_columns.values())
        if cycle := _SOLVER_CYCLE.get():
            # Leave Cost Neutral's wall-time preference policy and battery-only
            # solves unchanged, including during their repeated passes.
            cycle["reuse_ev_mip_proofs"] = ev_charge_active and not cost_neutral_active
        solar_tie_columns = {
            ev_solar_source_var(vehicle, t): -p_dt[t]
            for vehicle, plan in ev_optional_plans if plan.solar_economic_alternative
            for t, period in enumerate(periods)
            if period.start > 0 and is_opportunistic_period(vehicle, t)
            and p_import[t] > 0 and p_ev_allow_solar[vehicle][t]
            and p_ev_max_by_vehicle[vehicle][t] > 1e-6 and p_solar[t] > p_load[t]
        }

        current_solar_columns = {
            v: col for (v, t), col in ev_solar_fallback_columns.items()
            if t == 0 and ev_plans_lp[v].current_economic_solar is not None
        }
        if current_solar_columns:
            # Prefer the Solar owner, not just PV-sourced Price charging. A
            # current tie takes precedence over a future solar allocation tie.
            weight = 1.0 + sum(
                sum(power * dt for power, dt in zip(p_ev_max_by_vehicle[v], p_dt))
                for v, _ in ev_optional_plans
            )
            solar_tie_columns.update({col: -weight for col in current_solar_columns.values()})

        def prefer_equal_cost_solar(reference, objective, candidate_bounds, rhs, *,
                                    prior_preference=None, budget=None):
            """Maximize eligible solar kWh without changing the economic optimum."""
            remaining = (solve_time_limit if budget is None else budget) - (time.monotonic() - solver_start)
            if (not solar_tie_columns or remaining <= 0 or not reference.success
                    or reference.status != int(highspy.HighsModelStatus.kOptimal)):
                return reference
            preference = [0.0] * num_vars
            for column, weight in solar_tie_columns.items():
                if candidate_bounds[column][1] != 0:
                    preference[column] = weight
            if not any(preference):
                return reference
            # Numerical feasibility tolerance only, not a solar price bonus.
            def value(coefficients, point):
                return math.fsum(weight * power for weight, power in zip(coefficients, point))

            economic = list(objective)
            for column, bias in tariff_timing_bias.items():
                economic[column] -= bias
            economic_limit = value(economic, reference.x) + 1e-7
            inequalities = A_ub.with_row(economic)
            limits = [*rhs, economic_limit]
            if prior_preference is not None:
                inequalities = inequalities.with_row(prior_preference)
                limits.append(value(prior_preference, reference.x) + 1e-7)
            try:
                preferred = _solve_lp_highs(
                    preference, inequalities, limits, A_eq, b_eq, candidate_bounds,
                    time_limit=remaining, integer_indices=integer_indices,
                    solve_role="ev_solar_economic_tiebreak", initial_solution=reference.x,
                )
                if (preferred.success
                        and preferred.status == int(highspy.HighsModelStatus.kOptimal)
                        and value(preference, preferred.x) < value(preference, reference.x) - 1e-6
                        and value(economic, preferred.x) <= economic_limit + 1e-8
                        and _solver_point_is_feasible(
                            preferred.x, inequalities, limits, A_eq, b_eq, candidate_bounds,
                            integer_indices, getattr(preferred, "stats", {}).get("feasibility_tolerance", 1e-7),
                        )):
                    preferred.fun = value(objective, preferred.x)
                    return preferred
            except Exception as error:
                _LOGGER.warning("EV solar tie-break failed; retaining the economic plan: %s", error)
            return reference

        # Select pre-departure opportunities without that vehicle's Smart
        # demand. Lock deliberate zeroes as well as positive power before any
        # deadline penalty can steer those slots. Both solves enforce the same
        # source/site constraints; the final solve can reallocate the battery.
        independent = {
            v: [t for t, period in enumerate(periods)
                if period.start <= deadline and is_opportunistic_period(v, t)
                and (t != 0 or v not in mixed_priority)
                and p_ev_max_by_vehicle[v][t] > 1e-6]
            for v, deadline in smart_deadlines.items()
        }
        independent = {v: slots for v, slots in independent.items() if slots}
        independent_status = None
        recovery_forecasts = {}
        independent_energy = {}
        if independent:
            reference_bounds = list(bounds)
            reference_cost = list(c)
            for v in independent:
                for t in range(p_n):
                    if not is_opportunistic_period(v, t):
                        reference_bounds[ev_charge_var(v, t)] = (0.0, 0.0)
                    elif v in mixed_priority and t != 0:
                        reference_bounds[ev_charge_var(v, t)] = opportunity_bounds[ev_charge_var(v, t)]
                    if v in overlap_by_vehicle:
                        reference_bounds[ev_on_var(overlap_by_vehicle[v], t)] = (0.0, 0.0)
            for stage, (v, _, _) in enumerate(ev_stages):
                if v in independent:
                    reference_cost[ev_shortfall_var(stage)] = 0.0
            selected = None
            independent_status = "unproven"
            try:
                model = (reference_cost, A_ub, b_ub, A_eq, b_eq, reference_bounds)
                options = dict(time_limit=solve_time_limit * 0.25, integer_indices=integer_indices,
                               solve_role="ev_independent_opportunity")
                checks = _EV_CHECKS.get()
                if checks is not None and not cost_neutral_active and integer_indices:
                    reference, reserved = checks.check(model, options)
                    # Retain the independent share of the pass budget even
                    # though it is now being spent on a different thread.
                    solver_start -= reserved
                else:
                    reference = _solve_lp_highs(*model, **options)
                # A contended held solve with a required limit must be
                # retried in isolation; don't run a primary just to discard it.
                work = OPTIMIZATION_RUN.get()
                if work and work.abort_limited_held_pass and cycle:
                    work.check_held_pass(cycle["solves"], -1)
                if (reference.success and reference.status == int(highspy.HighsModelStatus.kOptimal)
                        and _solver_point_is_feasible(
                            reference.x, A_ub, b_ub, A_eq, b_eq, reference_bounds, integer_indices,
                            getattr(reference, "stats", {}).get("feasibility_tolerance", 1e-7),
                        )):
                    selected = prefer_equal_cost_solar(
                        reference, reference_cost, reference_bounds, b_ub,
                        budget=solve_time_limit * 0.25,
                    ).x
                    independent_status = "verified"
            except OptimizerPlanSuperseded:
                raise
            except Exception as error:
                _LOGGER.warning("Independent EV opportunity selection failed: %s", error)
            for v, slots in independent.items():
                plan = ev_plans_lp[v]
                delivered = 0.0
                for t in slots:
                    i = ev_charge_var(v, t)
                    fixed = (min(p_ev_max_by_vehicle[v][t], max(0.0, float(selected[i])))
                             if selected is not None else 0.0)
                    if t in overlapping_periods.get(v, ()) or v in mixed_priority:
                        # A deadline cannot cause opportunity purchases. A
                        # positive choice can yield to Smart or to actual
                        # priority delivery that changes the recovery tariff.
                        opportunity_bounds[i] = (0.0, fixed)
                        if v not in charge_now_vehicles:
                            bounds[i] = opportunity_bounds[i]
                        branch = overlap_by_vehicle.get(v)
                        extras = ev_plans_lp[branch].smart_optimizer_only_slots if branch is not None else ()
                        if (t in overlapping_periods.get(v, ()) and selected is None
                                and extras and extras[periods[t].start]):
                            # An unavailable opportunity result is not a
                            # verified zero on which to base a new window.
                            alternate_on = ev_on_var(branch, t)
                            bounds[alternate_on] = opportunity_bounds[alternate_on] = (0.0, 0.0)
                        continue
                    bounds[i] = opportunity_bounds[i] = (fixed, fixed)
                    energy = fixed * ev_stage_credit(plan, smart_deadlines[v], t)
                    delivered += energy
                    if (t > 0 and energy > 1e-6 and periods[t].start < len(plan.price_soc_gate)
                            and plan.price_soc_gate[periods[t].start] == -1
                            and any(p_ev_max_by_vehicle[v][j] > 1e-6 and not is_opportunistic_period(v, j)
                                    for j in range(t))):
                        recovery_forecasts.setdefault(v, {})[i] = energy
                independent_energy[v] = delivered
                row = smart_target_rows[v]
                allowance = plan.optional_capacity_kwh if v in smart_used_columns else 0.0
                b_ub[row] = max(0.0, smart_targets[v] - delivered) + allowance
                if selected is not None and 0 in slots:
                    joint_economic_ids.append(ev_plans_lp[v].vehicle_id)

        primary_options: dict[str, Any] = {"integer_indices": integer_indices} if integer_indices else {}
        primary_budget = (max(1e-3, solve_time_limit - (time.monotonic() - solver_start))
                          if independent else solve_time_limit)
        # Joint EV economics use the primary result as reference evidence for
        # optional dispatch decisions. Do not relax that reference or the
        # separately verified Smart deadline/minimum-excess stages.
        primary_gap = {"allow_cost_neutral_gap": True} if cost_neutral_active and not ev_source_tracking_requested else {}
        if protected_price_vehicles and price_pv_floor is not None:
            primary_options['solve_role'] = 'price_battery_priority'
        result = _solve_lp_highs(
            c, A_ub, b_ub, A_eq, b_eq, bounds, time_limit=primary_budget,
            **primary_options, **primary_gap,
        )
        primary_optimal = result.success and result.status == int(highspy.HighsModelStatus.kOptimal)
        # A future recovery forecast assumes the car will still be below its
        # threshold. Do not hold Smart back to make that assumption true.
        # Compare with the speculative recovery removed; never change live
        # intent or enable any opportunity the independent selection rejected.
        smart_shortfall_columns = [
            ev_shortfall_var(i) for i, (v, _, _) in enumerate(ev_stages) if v in smart_targets
        ]
        if (recovery_forecasts and result.success
                and any(result.x[i] > 1e-6 for i in smart_shortfall_columns)):
            remaining = solve_time_limit - (time.monotonic() - solver_start)
            if remaining > 0:
                retry_bounds, retry_rhs = list(bounds), list(b_ub)
                for v, reservations in recovery_forecasts.items():
                    for i in reservations:
                        retry_bounds[i] = (0.0, 0.0)
                    retry_rhs[smart_target_rows[v]] = max(
                        0.0, smart_targets[v] - independent_energy[v] + sum(reservations.values()),
                    ) + (ev_plans_lp[v].optional_capacity_kwh if v in smart_used_columns else 0.0)
                try:
                    without_recovery = _solve_lp_highs(
                        c, A_ub, retry_rhs, A_eq, b_eq, retry_bounds,
                        time_limit=remaining, solve_role="ev_recovery_forecast_recheck", **primary_options,
                    )
                    if (without_recovery.success
                            and all(without_recovery.x[i] <= result.x[i] + 1e-6 for i in smart_shortfall_columns)
                            and any(without_recovery.x[i] < result.x[i] - 1e-6 for i in smart_shortfall_columns)
                            and _solver_point_is_feasible(
                                without_recovery.x, A_ub, retry_rhs, A_eq, b_eq, retry_bounds,
                                integer_indices, getattr(without_recovery, "stats", {}).get("feasibility_tolerance", 1e-7),
                            )):
                        result, bounds, b_ub = without_recovery, retry_bounds, retry_rhs
                        for reservations in recovery_forecasts.values():
                            for i in reservations:
                                opportunity_bounds[i] = (0.0, 0.0)
                except Exception as error:
                    _LOGGER.warning("EV recovery forecast recheck failed: %s", error)
        primary_solver_stats = dict(getattr(result, "stats", {}))
        smart_completion_status = None
        smart_shortfall = smart_shortfall_columns and (
            not result.success or any(result.x[i] > 1e-6 for i in smart_shortfall_columns)
        )
        needs_refinement = smart_shortfall and any(
            period.slot_count > 1 and ev_plans_lp[vehicle].min_power_kw > 1e-6
            and p_ev_max_by_vehicle[vehicle][t] > 1e-6
            and not is_opportunistic_period(vehicle, t)
            for vehicle in (*smart_targets, *overlap_branches) for t, period in enumerate(periods)
        )
        if needs_refinement and result.success:
            smart_completion_status = "base_intervals_required"
        elif smart_shortfall and not needs_refinement:
            # Relax only for genuine target fulfillment. Reserve the minimum
            # excess before economics can prefer paid-to-import energy.
            def smart_stage(objective, stage_bounds, role, *, optimal=True, initial=None):
                remaining = solve_time_limit - (time.monotonic() - solver_start)
                if remaining <= 0:
                    return None
                candidate = _solve_lp_highs(
                    objective, A_ub, b_ub, A_eq, b_eq, stage_bounds,
                    time_limit=remaining, integer_indices=integer_indices,
                    solve_role=role, initial_solution=initial,
                )
                if not candidate.success or (
                    optimal and candidate.status != int(highspy.HighsModelStatus.kOptimal)
                ) or not _solver_point_is_feasible(
                    candidate.x, A_ub, b_ub, A_eq, b_eq, stage_bounds,
                    integer_indices, getattr(candidate, "stats", {}).get("feasibility_tolerance", 1e-7),
                ):
                    return None
                return candidate

            smart_completion_status = "shortfall_priority_unproven"
            try:
                completion_bounds = list(bounds)
                for vehicle, i in smart_excess_columns.items():
                    plan = ev_plans_lp[vehicle]
                    completion_bounds[i] = (
                        0.0, plan.min_power_kw * self.dt_hours * plan.charge_efficiency,
                    )
                if result.success:
                    # Never trade away a different deadline to justify extra
                    # energy. All strict-plan shortfalls already have witnesses.
                    for i in smart_shortfall_columns:
                        completion_bounds[i] = (0.0, max(0.0, result.x[i]))
                completion_objective = [0.0] * num_vars
                for i in smart_shortfall_columns:
                    completion_objective[i] = 1.0
                completion = smart_stage(
                    completion_objective, completion_bounds, "smart_deadline",
                    initial=result.x if result.success else None,
                )
                if completion is not None:
                    if result.success and sum(result.x[i] for i in smart_shortfall_columns) <= completion.fun + 1e-6:
                        # Giving up the exact cap cannot help a deadline.
                        smart_completion_status = "no_improvement_possible"
                    else:
                        for i in smart_shortfall_columns:
                            completion_bounds[i] = (0.0, max(0.0, completion.x[i]))
                        excess_objective = [0.0] * num_vars
                        for i in smart_excess_columns.values():
                            excess_objective[i] = 1.0
                        minimum = smart_stage(
                            excess_objective, completion_bounds, "smart_minimum_excess",
                            initial=completion.x,
                        )
                        smart_completion_status = "minimum_excess_unproven"
                        if minimum is not None:
                            for i in smart_excess_columns.values():
                                completion_bounds[i] = (0.0, max(0.0, minimum.x[i]))
                            for i in (*smart_excess_columns.values(), *smart_shortfall_columns):
                                opportunity_bounds[i] = completion_bounds[i]
                            bounds = completion_bounds
                            result = minimum
                            result.fun = math.fsum(coefficient * value for coefficient, value in zip(c, result.x))
                            smart_completion_status = "minimum_excess_verified"
                            economic = smart_stage(
                                c, bounds, "smart_economic", optimal=False, initial=minimum.x,
                            )
                            if economic is not None and economic.fun <= result.fun:
                                result = economic
            except Exception as error:
                _LOGGER.warning("EV deadline preference failed; retaining the proven result: %s", error)
        charging_tiebreak_stats = None
        charging_tiebreak_used = False
        export_tiebreak_active = (
            cost_neutral_active
            and not cost_neutral_free_charge_tiebreak
        )
        export_tiebreak_stats = None
        export_tiebreak_used = False
        if export_tiebreak_active:
            # Equal-credit plans should use a few useful exports, not scatter
            # the same budget across threshold-sized mode witnesses. Preserve
            # the primary economics below, then minimize active export slots.
            charging_tiebreak_objective = [0.0] * num_vars
            for t in cost_neutral_mode_periods:
                if not p_manual_control[t]:
                    charging_tiebreak_objective[cost_neutral_export_mode_var(t)] = 1.0
        if (cost_neutral_free_charge_tiebreak or export_tiebreak_active) and result.success:
            remaining_time = solve_time_limit - (
                time.monotonic() - solver_start
            )
            work = OPTIMIZATION_RUN.get()
            # Free-charge and fewer-export-slots preferences are optional
            # stages of the same solve cycle, not extra primary solve time.
            preference_scope = (
                work.free_preference(remaining_time)
                if work is not None
                else nullcontext(remaining_time)
            )
            with preference_scope as preference_limit:
                if preference_limit > 0.0:
                    # The preference must not displace the proven economic result.
                    economic_limit = float(result.fun) + 1e-6
                    tiebreak_constraints = A_ub.with_row(c)
                    preferred = None
                    try:
                        preferred = _solve_lp_highs(
                            charging_tiebreak_objective,
                            tiebreak_constraints,
                            [*b_ub, economic_limit],
                            A_eq,
                            b_eq,
                            bounds,
                            time_limit=preference_limit,
                            integer_indices=integer_indices,
                            solve_role="tiebreak",
                            initial_solution=result.x,
                        )
                        charging_tiebreak_stats = dict(getattr(preferred, "stats", {}))
                    except OptimizerPlanSuperseded:
                        raise
                    except Exception as error:
                        charging_tiebreak_stats = {"error": type(error).__name__}
                        _LOGGER.warning("Optimizer preference failed; using the primary plan: %s", error)
                    if preferred is not None and preferred.success and _solver_point_is_feasible(
                        preferred.x, tiebreak_constraints, [*b_ub, economic_limit],
                        A_eq, b_eq, bounds, integer_indices,
                        charging_tiebreak_stats.get("feasibility_tolerance", 1e-7),
                    ):
                        preferred_economic_cost = math.fsum(
                            coefficient * value
                            for coefficient, value in zip(c, preferred.x)
                        )
                        if preferred_economic_cost <= economic_limit + 1e-7:
                            preferred.fun = preferred_economic_cost
                            result = preferred
                            charging_tiebreak_used = True
            if export_tiebreak_active:
                export_tiebreak_stats = charging_tiebreak_stats
                export_tiebreak_used = charging_tiebreak_used
                charging_tiebreak_stats = None
                charging_tiebreak_used = False
        if primary_optimal and smart_completion_status in (None, "no_improvement_possible"):
            result = prefer_equal_cost_solar(
                result, c, bounds, b_ub,
                prior_preference=charging_tiebreak_objective
                if charging_tiebreak_used or export_tiebreak_used else None,
            )
        opportunity_solver_stats = None
        opportunity_solve_used = False
        optimal_status = int(highspy.HighsModelStatus.kOptimal)
        reference_proven = primary_optimal and result.success and result.status == optimal_status

        charge_now_stats = (
            {"adoptable": False, "reason": "battery_reference_unproven"}
            if priority_now_vehicles else None
        )
        if charge_now_stats is not None and reference_proven:
            # Protect only the actual current battery allocation. The rest of
            # its trajectory must be free to respond to the car's updated SoC.
            joint_bounds = list(opportunity_bounds)
            current_battery = [charge_var(0), discharge_var(0), grid_charge_var(0)]
            if battery_to_grid_active:
                current_battery.append(battery_to_grid_var(0))
            if charge_now_vehicles:
                for idx in current_battery:
                    value = max(0.0, float(result.x[idx]))
                    joint_bounds[idx] = (value, value)
            # Preserve-home-battery requests no discharge *while charging*.
            # Predicted self-use without the EV is not itself a reason to
            # deny an eligible start. Manual/physical lower bounds still apply.
            preserve_during_charge = any(
                p_ev_preserve_battery[v][0] or v in paid_price_hold_vehicles for v in charge_now_vehicles
            )
            if preserve_during_charge:
                for idx in current_battery[1:]:
                    if idx != grid_charge_var(0):
                        lower = opportunity_bounds[idx][0]
                        joint_bounds[idx] = (lower, max(lower, joint_bounds[idx][1]))
            for vehicle in range(n_ev_vehicles):
                if vehicle not in priority_now_vehicles:
                    idx = ev_charge_var(vehicle, 0)
                    value = max(0.0, float(result.x[idx]))
                    joint_bounds[idx] = (value, value)
            for stage in range(len(ev_stages)):
                idx = ev_shortfall_var(stage)
                joint_bounds[idx] = (0.0, max(0.0, float(result.x[idx])))

            def solve_charge_now(objective, candidate_bounds, initial):
                remaining = solve_time_limit - (time.monotonic() - solver_start)
                if remaining <= 0:
                    return None
                attempt = _solve_lp_highs(
                    objective, A_ub, b_ub, A_eq, b_eq, candidate_bounds,
                    time_limit=remaining, integer_indices=integer_indices,
                    solve_role="tiebreak", initial_solution=initial,
                )
                tolerance = getattr(attempt, "stats", {}).get("feasibility_tolerance", 1e-7)
                if not attempt.success or not _solver_point_is_feasible(
                    attempt.x, A_ub, b_ub, A_eq, b_eq, candidate_bounds,
                    integer_indices, tolerance,
                ):
                    return None
                return attempt

            charge_now_stats["reason"] = "immediate_power_unproven"
            preference = [0.0] * num_vars
            for vehicle in priority_now_vehicles:
                preference[ev_charge_var(vehicle, 0)] = -1.0
            try:
                immediate = solve_charge_now(preference, joint_bounds, result.x)
                if (immediate is not None
                        and immediate.status == optimal_status):
                    charge_now_stats["reason"] = "joint_schedule_unavailable"
                    for vehicle in priority_now_vehicles:
                        idx = ev_charge_var(vehicle, 0)
                        value = max(0.0, float(immediate.x[idx]))
                        joint_bounds[idx] = (value, value)
                    # Spare headroom may still help the battery if it does not
                    # reduce immediate EV charging or displace its reference
                    # battery allocation. At zero EV power, do not let a new
                    # battery allocation become the reason it cannot start.
                    if charge_now_vehicles and all(
                        immediate.x[ev_charge_var(v, 0)] > 1e-6 for v in charge_now_vehicles
                    ):
                        for idx in (charge_var(0), grid_charge_var(0)):
                            lower = joint_bounds[idx][0]
                            joint_bounds[idx] = (lower, max(lower, opportunity_bounds[idx][1]))
                    if preserve_during_charge and not any(
                        immediate.x[ev_charge_var(v, 0)] > 1e-6 for v in charge_now_vehicles
                    ):
                        for idx in current_battery:
                            value = max(0.0, float(result.x[idx]))
                            joint_bounds[idx] = (value, value)
                    final = solve_charge_now(c, joint_bounds, immediate.x)
                    if final is not None and final.status == optimal_status:
                        result = final
                        charge_now_stats["adoptable"] = True
                        charge_now_stats.pop("reason", None)
                    elif final is not None:
                        charge_now_stats["reason"] = "joint_schedule_unproven"
            except Exception as error:
                charge_now_stats["error"] = type(error).__name__
                _LOGGER.warning("Immediate EV priority solve failed; retaining primary schedule: %s", error)
        elif legacy_opportunity_vehicles and reference_proven:
            remaining_time = solve_time_limit - (time.monotonic() - solver_start)
            if remaining_time > 0:
                # Freeze the economically selected battery trajectory and the
                # future deadline allocation, then maximize current eligible EV
                # power. This is lexicographic, not an invented EV price.
                preference_bounds = list(opportunity_bounds)
                for t in range(p_n):
                    for index in (charge_var(t), discharge_var(t), grid_charge_var(t)):
                        value = max(0.0, float(result.x[index]))
                        preference_bounds[index] = (value, value)
                    if battery_to_grid_active:
                        index = battery_to_grid_var(t)
                        value = max(0.0, float(result.x[index]))
                        preference_bounds[index] = (value, value)
                    for vehicle in range(n_ev_vehicles):
                        index = ev_charge_var(vehicle, t)
                        value = max(0.0, float(result.x[index]))
                        if t:
                            preference_bounds[index] = (value, value)
                        else:
                            preference_bounds[index] = (value, preference_bounds[index][1])
                preference_objective = [0.0] * num_vars
                for vehicle in legacy_opportunity_vehicles:
                    preference_objective[ev_charge_var(vehicle, 0)] = -1.0
                    if vehicle in smart_excess_columns:
                        # This is a separately authorized current opportunity;
                        # every future Smart slot is frozen to the primary plan.
                        preference_bounds[smart_excess_columns[vehicle]] = (0.0, None)
                try:
                    preferred = _solve_lp_highs(
                        preference_objective, A_ub, b_ub, A_eq, b_eq, preference_bounds,
                        time_limit=remaining_time, integer_indices=integer_indices,
                        solve_role="tiebreak", initial_solution=result.x,
                    )
                    opportunity_solver_stats = dict(getattr(preferred, "stats", {}))
                    if preferred.success and preferred.status == optimal_status and _solver_point_is_feasible(
                        preferred.x, A_ub, b_ub, A_eq, b_eq, preference_bounds,
                        integer_indices, opportunity_solver_stats.get("feasibility_tolerance", 1e-7),
                    ):
                        preferred.fun = math.fsum(coefficient * value for coefficient, value in zip(c, preferred.x))
                        result = preferred
                        opportunity_solve_used = True
                except Exception as error:
                    opportunity_solver_stats = {"error": type(error).__name__}
                    _LOGGER.warning("EV opportunity solve failed; preserving primary plan: %s", error)
        price_continuations = []
        # A rollover bridge is not a second battery schedule. Test the exact
        # already-commanded EV rate against the accepted trajectory, keeping
        # battery dispatch, all other EV allocations and deadlines untouched.
        if (charge_now_stats or {}).get("adoptable") and p_n > 1 and periods[1].start == 1 and periods[1].end == 2:
            for vehicle in charge_now_vehicles:
                plan = ev_plans_lp[vehicle]
                hold_kw = plan.price_continuation_kw
                hold_idx = ev_charge_var(vehicle, 1)
                if (hold_kw < max(1e-6, plan.min_power_kw, plan.opportunity_min_power_kw)
                        or result.x[ev_charge_var(vehicle, 0)] < hold_kw - 1e-6
                        or hold_kw > opportunity_bounds[hold_idx][1] + 1e-9):
                    continue
                remaining = solve_time_limit - (time.monotonic() - solver_start)
                if remaining <= 0:
                    break
                hold_bounds = list(opportunity_bounds)
                for t in range(p_n):
                    fixed = [charge_var(t), discharge_var(t), grid_charge_var(t)]
                    if battery_to_grid_active:
                        fixed.append(battery_to_grid_var(t))
                    fixed.extend(ev_charge_var(v, t) for v in range(n_ev_vehicles)
                                 if (v, t) != (vehicle, 1))
                    for index in fixed:
                        value = max(0.0, float(result.x[index]))
                        hold_bounds[index] = (value, value)
                hold_bounds[hold_idx] = (hold_kw, hold_kw)
                for stage in range(len(ev_stages)):
                    index = ev_shortfall_var(stage)
                    hold_bounds[index] = (0.0, max(0.0, float(result.x[index])))
                solar_col = ev_solar_fallback_columns.get((vehicle, 1))
                if solar_col is not None:
                    hold_bounds[solar_col] = (0.0, 0.0)
                try:
                    held = _solve_lp_highs(c, A_ub, b_ub, A_eq, b_eq, hold_bounds,
                        time_limit=remaining, integer_indices=integer_indices,
                        solve_role="tiebreak", initial_solution=result.x)
                    if (held.success and held.status == int(highspy.HighsModelStatus.kOptimal)
                            and _solver_point_is_feasible(held.x, A_ub, b_ub, A_eq, b_eq, hold_bounds,
                                integer_indices, getattr(held, "stats", {}).get("feasibility_tolerance", 1e-7))):
                        result = held
                        price_continuations.append(plan.vehicle_id)
                except Exception:
                    _LOGGER.debug("Unproven EV continuation; keeping the current plan", exc_info=True)
        economic_selection_proven = primary_optimal and result.success and result.status == optimal_status
        smart_continuations = []
        if economic_selection_proven and p_n > 1 and periods[1].start == 1 and periods[1].end == 2:
            # Preserve a real, independently selected PV allocation. Merely
            # banning the competing lane can lose the earlier draw when later
            # opportunities already cover the departure requirement.
            for vehicle, branch in overlap_by_vehicle.items():
                plan, smart = ev_plans_lp[vehicle], ev_plans_lp[branch]
                power = float(result.x[ev_charge_var(vehicle, 1)])
                if (plan.vehicle_id not in {"shared_ev_profile_a", "shared_ev_profile_b"}
                        or not smart.smart_solar_continuity or smart.forecast_only
                        or vehicle not in smart_target_rows or 1 not in overlapping_periods[vehicle]
                        or smart.window_source[:2] != ("solar_surplus", "solar_surplus")
                        or (smart.smart_optimizer_only_slots and smart.smart_optimizer_only_slots[1])
                        or (smart.partial_departure_slot and smart.partial_departure_slot[0] == 1)
                        or p_import[1] <= 0 or not p_ev_allow_solar[branch][1]
                        or not max(1e-6, p_ev_min_power_by_vehicle[branch][1]) <= power <= p_ev_max_by_vehicle[branch][1]
                        or abs(result.x[ev_solar_source_var(vehicle, 1)] - power) > 1e-7
                        or result.x[ev_charge_var(branch, 1)] > 1e-7):
                    continue
                delivery = power * ev_stage_credit(plan, smart_deadlines[vehicle], 1)
                earlier = sum(result.x[ev_charge_var(lane, 0)] * ev_stage_credit(plan, smart_deadlines[vehicle], 0)
                              for lane in (vehicle, branch))
                if delivery <= 0.0 or earlier + delivery > smart_targets[vehicle] + 1e-7:
                    continue
                remaining = solve_time_limit - (time.monotonic() - solver_start)
                if remaining <= 0:
                    break

                # Check the substitution in the real model, including Smart's
                # own start/stop floors and battery protections. Pin the site
                # trajectory, every EV/source in every other slot, and both
                # the allocation's watts and its source here. Do not use an
                # economic bonus or relax limits to create a new allocation.
                hold_bounds = list(bounds)
                for t in range(p_n):
                    pinned = [charge_var(t), discharge_var(t), grid_charge_var(t), curtail_var(t),
                              grid_import_var(t), grid_export_var(t)]
                    if battery_to_grid_active:
                        pinned.append(battery_to_grid_var(t))
                    for lane in range(n_ev_vehicles):
                        if t != 1 or lane not in (vehicle, branch):
                            pinned.extend(column(lane, t) for column in (
                                ev_charge_var, ev_grid_source_var, ev_solar_source_var, ev_battery_source_var,
                            ))
                    for i in pinned:
                        value = max(0.0, float(result.x[i]))
                        hold_bounds[i] = (value, value)
                for lane, assigned in ((vehicle, 0.0), (branch, power)):
                    hold_bounds[ev_charge_var(lane, 1)] = (assigned, assigned)
                    hold_bounds[ev_solar_source_var(lane, 1)] = (assigned, assigned)
                    hold_bounds[ev_grid_source_var(lane, 1)] = (0.0, 0.0)
                    hold_bounds[ev_battery_source_var(lane, 1)] = (0.0, 0.0)
                for i in range(len(ev_stages)):
                    col = ev_shortfall_var(i)
                    hold_bounds[col] = (0.0, max(0.0, float(result.x[col])))
                hold_rhs = list(b_ub)
                # Later independent delivery may consume the residual Smart
                # target cap. It cannot preclude this earlier, approved load
                # while the EV is still below target. Add only the energy we
                # are moving; every actual power and the physical cap stay fixed.
                row = smart_target_rows[vehicle]
                hold_rhs[row] += delivery
                try:
                    held = _solve_lp_highs(
                        c, A_ub, hold_rhs, A_eq, b_eq, hold_bounds,
                        time_limit=remaining, integer_indices=integer_indices, solve_role="tiebreak",
                    )
                    if (held.success and held.status == optimal_status and _solver_point_is_feasible(
                        held.x, A_ub, hold_rhs, A_eq, b_eq, hold_bounds, integer_indices,
                        getattr(held, "stats", {}).get("feasibility_tolerance", 1e-7),
                    )):
                        # Keep the economic optimum's score: no bought/sold
                        # or delivered energy changed, only the policy lane.
                        result.x = held.x
                        smart_continuations.append(plan.vehicle_id)
                except OptimizerPlanSuperseded:
                    raise
                except Exception:
                    _LOGGER.debug("Could not prove Smart continuity under its own limits", exc_info=True)
        smart_paid_continuations = []
        if (economic_selection_proven and p_n > 1 and periods[0].end == 1
                and periods[1].start == 1 and periods[1].end == 2):
            for vehicle, deadline in smart_deadlines.items():
                plan = ev_plans_lp[vehicle]
                hours = plan.first_slot_remaining_hours
                if (not plan.smart_paid_continuity or not plan.initially_charging or plan.forecast_only
                        or plan.opportunity_power_kw > 0 or plan.current_economic_solar is not None
                        or hours is None or not 0 < hours <= 2 / 60
                        or not all(0 < price for price in p_import[:2])
                        or not p_ev_allow_grid[vehicle][0] or is_opportunistic_period(vehicle, 0)
                        or result.x[ev_charge_var(vehicle, 0)] > 1e-7):
                    continue
                next_lane = overlap_by_vehicle.get(vehicle, vehicle) if 1 in overlapping_periods.get(vehicle, ()) else vehicle
                if (not p_ev_allow_grid[next_lane][1] or is_opportunistic_period(next_lane, 1)
                        or not all(ev_plans_lp[lane].window_source[t].startswith("grid_")
                                   and ev_plans_lp[lane].window_source[t] != "grid_free"
                                   for lane, t in ((vehicle, 0), (next_lane, 1)))):
                    continue
                minimum = p_ev_min_power_by_vehicle[vehicle][0]
                credit = ev_stage_credit(plan, deadline, 1)
                if (not 0 < minimum <= p_ev_required_max_by_vehicle[vehicle][0] or credit <= 0
                        or any(stage == 0 for stage, _ in plan.staged_requirements)):
                    continue
                adjacent = float(result.x[ev_charge_var(next_lane, 1)])
                shifted = minimum * ev_stage_credit(plan, deadline, 0) / credit
                if (shifted <= 0 or adjacent - shifted < p_ev_min_power_by_vehicle[next_lane][1] - 1e-8
                        or abs(adjacent - result.x[ev_grid_source_var(next_lane, 1)]) > 1e-7):
                    continue
                remaining = solve_time_limit - (time.monotonic() - solver_start)
                if remaining <= 0:
                    break
                # Don't reward charging. Compare the same energy, moving only
                # the remainder at the minimum from the very next Smart slot.
                # Battery, PV export, all other EV power and deadlines are fixed.
                original_bounds = opportunity_bounds if opportunity_solve_used else bounds
                held_bounds = list(original_bounds)
                edits = {(vehicle, 0): minimum, (next_lane, 1): adjacent - shifted}
                for t in range(p_n):
                    fixed = [charge_var(t), discharge_var(t), grid_charge_var(t), curtail_var(t), grid_export_var(t)]
                    if t > 1:
                        fixed.append(grid_import_var(t))
                    if battery_to_grid_active:
                        fixed.append(battery_to_grid_var(t))
                    for lane in range(n_ev_vehicles):
                        columns = (ev_charge_var(lane, t), ev_grid_source_var(lane, t),
                                   ev_solar_source_var(lane, t), ev_battery_source_var(lane, t))
                        if (lane, t) in edits:
                            rate = edits[lane, t]
                            for column, value in zip(columns, (rate, rate, 0., 0.)):
                                held_bounds[column] = (value, value)
                        else:
                            fixed.extend(columns)
                    for column in fixed:
                        value = max(0., float(result.x[column]))
                        held_bounds[column] = (value, value)
                for i in range(len(ev_stages)):
                    column = ev_shortfall_var(i)
                    held_bounds[column] = (0., max(0., float(result.x[column])))
                try:
                    held = _solve_lp_highs(c, A_ub, b_ub, A_eq, b_eq, held_bounds,
                        time_limit=remaining, integer_indices=integer_indices, solve_role="tiebreak")
                    if (held.success and held.status == optimal_status
                            and all(_solver_point_is_feasible(held.x, A_ub, b_ub, A_eq, b_eq, limits,
                                integer_indices, getattr(held, 'stats', {}).get('feasibility_tolerance', 1e-7))
                                for limits in (held_bounds, original_bounds))):
                        result = held
                        smart_paid_continuations.append(plan.vehicle_id)
                except OptimizerPlanSuperseded:
                    raise
                except Exception:
                    _LOGGER.debug("Could not prove the adjacent paid Smart continuation", exc_info=True)
        solver_time_s = time.monotonic() - wall_start
        lp_stats = {
            "backend": "highspy",
            "ev_independent_opportunity": independent_status,
            "ev_opportunity_solve_used": opportunity_solve_used,
            "ev_opportunity_solver": opportunity_solver_stats,
            "ev_charge_now_joint": charge_now_stats,
            "ev_price_continuations": price_continuations,
            "ev_smart_continuations": smart_continuations,
            "ev_smart_paid_continuations": smart_paid_continuations,
            "ev_smart_solar_preference_credit": math.fsum(
                weight * max(0.0, float(result.x[col]))
                for col, weight in smart_solar_preference.items()
            ) if result.success else 0.0,
            "ev_joint_economic_vehicles": joint_economic_ids if economic_selection_proven else [],
            "ev_current_economic_mode": {
                ev_plans_lp[v].vehicle_id: (
                    None if result.x[ev_charge_var(v, 0)] <= 1e-6 else
                    'solar' if result.x[col] >= .5 else 'price'
                )
                for v, col in current_solar_columns.items()
                if ev_plans_lp[v].vehicle_id in joint_economic_ids
            } if economic_selection_proven else {},
            "ev_joint_economic_zero_vehicles": [
                plan.vehicle_id for v, plan in ev_optional_plans
                if plan.vehicle_id in joint_economic_ids and result.x[ev_charge_var(v, 0)] <= 1e-9
            ] if economic_selection_proven else [],
            "ev_smart_completion": smart_completion_status,
            "ev_smart_shortfalls_kwh": (
                [max(0.0, float(result.x[i])) for i in smart_shortfall_columns]
                if result.success else []
            ),
            "base_steps": n,
            "period_count": p_n,
            "variables": num_vars,
            "constraints": int(A_eq.shape[0] + A_ub.shape[0]),
            "nonzeros": int(A_eq.nnz + A_ub.nnz),
            "formulation_time_s": round(formulation_time_s, 4),
            "solver_time_s": round(solver_time_s, 4),
            "time_limit_s": solve_time_limit,
            "status": getattr(result, "status", None),
            "message": getattr(result, "message", ""),
            "cost_neutral_charging_tiebreak_used": charging_tiebreak_used,
            "primary_solver": primary_solver_stats,
            "charging_tiebreak_solver": charging_tiebreak_stats,
            "cost_neutral_export_tiebreak_used": export_tiebreak_used,
            "export_tiebreak_solver": export_tiebreak_stats,
            "battery_export_constraints": battery_export_constraints,
        }
        if pre_window_effective_target is not None:
            lp_stats["pre_window_effective_target"] = round(
                pre_window_effective_target,
                8,
            )

        if not result.success:
            # A later command-mode projection is provisional.  Its fallback
            # result is discarded by _solve_lp when an earlier physically
            # projected HiGHS plan exists, so do not log that temporary hold as
            # the selected optimizer behaviour.  The wrapper emits the single
            # accurate retained-plan warning instead.  A primary-pass failure
            # still needs the full safety warning because its hold is returned.
            projection_pass = mode_slots is not None
            if projection_pass:
                _LOGGER.debug(
                    "LP command-mode projection solver status: %s",
                    result.message,
                )
            else:
                _LOGGER.warning("LP solver status: %s", result.message)
            infeasible = "infeasible" in result.message.lower()
            if not self._greedy_fallback_allowed() or (
                infeasible and not any(mode is not None for mode in manual_control_slots)
            ):
                # The LP could not be satisfied with the real backup-reserve
                # floor. Rather than relaxing that floor to 5% and re-solving
                # — which authorises the battery to discharge to near-empty
                # purely to make the model feasible (and has drained users'
                # batteries to 5%) — fall back to a self-consumption hold that
                # never exports the battery, never grid-charges, and never
                # drops below the genuine reserve.
                if not projection_pass:
                    _LOGGER.warning(
                        "%s — holding in self-consumption: battery serves home "
                        "load and charges from solar only (no grid export/charge), "
                        "drawing down to the hardware reserve floor as the inverter "
                        "would natively",
                        "LP infeasible" if infeasible else "LP plan unavailable",
                    )
                hold = self._solve_self_consumption_hold(
                    n, import_prices, export_prices, solar, load, soc_0, cost_function,
                    acquisition_cost_kwh,
                    allow_battery_export,
                    block_battery_charge,
                    allow_grid_charge,
                    grid_charge_allowed,
                    export_bonus_prices,
                    export_bonus_cap_kwh,
                    import_bonus_prices,
                    import_bonus_cap_kwh,
                    schedule_timestamps,
                    disable_idle=disable_idle,
                    ev_plan=_without_unproven_smart_boost(ev_plan) if boost_source_slots else ev_plan,
                )
                hold.lp_stats = {
                    **lp_stats,
                    "fallback_reason": (
                        "infeasible_self_consumption_hold" if infeasible else "solver_failed"
                    ),
                }
                return hold
            # Fall back to greedy
            fallback_ev_plan = ev_plan
            if smart_solar_credit and ev_plan:
                fallback_ev_plan = [
                    safe for plan in (ev_plan if isinstance(ev_plan, list) else [ev_plan])
                    if (safe := normalize_ev_charge_plan(_without_floor_gated_smart_solar(plan), n)) is not None
                ] or None
            greedy = self._solve_greedy(
                n, import_prices, export_prices, solar, load, soc_0, cost_function,
                acquisition_cost_kwh,
                allow_battery_export,
                block_battery_charge,
                allow_grid_charge,
                grid_charge_allowed,
                export_bonus_prices,
                export_bonus_cap_kwh,
                import_bonus_prices,
                import_bonus_cap_kwh,
                schedule_timestamps,
                priority_export_slots,
                disable_idle,
                cost_neutral_earnings_cap,
                cost_neutral_slots,
                cost_neutral_forecast_import_cost,
                cost_neutral_fixed_cost_allowance,
                cost_neutral_plan,
                profit_max_solar_export_slots,
                manual_control_slots,
                required_charge_kw,
                required_discharge_kw,
                _without_unproven_smart_boost(fallback_ev_plan) if boost_source_slots else fallback_ev_plan,
            )
            greedy.lp_stats = {**lp_stats, "fallback_reason": "solver_failed"}
            return greedy

        # === Extract solution ===
        x = result.x
        # Clamp tiny negative values to 0
        x = [max(0.0, v) for v in x]

        period_grid_import = [x[grid_import_var(t)] for t in range(p_n)]
        period_grid_export = [x[grid_export_var(t)] for t in range(p_n)]
        period_battery_charge = [x[charge_var(t)] for t in range(p_n)]
        if smart_solar_credit == ():
            lp_stats["smart_solar_reference_grid_kw"] = self._expand_period_values(periods, [
                min(period_battery_charge[t], period_grid_import[t], max(
                    max(0.0, period_battery_charge[t] - max(0.0, p_solar[t] - p_load[t])),
                    x[grid_charge_var(t)] if ev_charge_active or grid_charge_cap_active
                        or (refill_requires_source_split and t in refill_by_charge) else 0.0,
                )) for t in range(p_n)
            ], n)
        period_battery_discharge = [x[discharge_var(t)] for t in range(p_n)]
        period_solar_curtailment = [x[curtail_var(t)] for t in range(p_n)]
        period_battery_to_grid = (
            [x[battery_to_grid_var(t)] for t in range(p_n)]
            if battery_to_grid_active
            else [0.0] * p_n
        )
        grid_import = self._expand_period_values(periods, period_grid_import, n)
        grid_export = self._expand_period_values(periods, period_grid_export, n)
        battery_charge = self._expand_period_values(periods, period_battery_charge, n)
        battery_discharge = self._expand_period_values(periods, period_battery_discharge, n)
        solar_curtailment = self._expand_period_values(
            periods, period_solar_curtailment, n
        )
        available_solar = solar
        if native_ac_output_limit_active:
            # A gross LP discharge can displace PV even though native
            # self-use will not execute that discharge. Do not turn this
            # provisional clipping into new inelastic household demand on
            # the next pass. Preserve economic curtailment separately.
            solar = [
                max(0., value - solar_curtailment[t])
                if import_prices[t] <= 0 or export_prices[t] < 0 else value
                for t, value in enumerate(solar)
            ]
        if negative_import_pv_slots:
            # The LP already chose curtailment. The emitted schedule and grid
            # calculations must use generation remaining after that choice.
            solar = [
                (max(0.0, value - solar_curtailment[t]) if battery_charge[t] > 0.001 else 0.0)
                if t < len(negative_import_pv_slots) and negative_import_pv_slots[t]
                else solar[t]
                for t, value in enumerate(available_solar)
            ]
        battery_to_grid = self._expand_period_values(
            periods, period_battery_to_grid, n
        )
        ev_charge_kw_by_vehicle: dict[str, list[float]] = {}
        ev_source_kw_by_vehicle: dict[str, dict[str, list[float]]] = {}
        ev_grid_reallocation_allowed: dict[str, list[bool]] = {}
        ev_solar_reallocation_allowed: dict[str, list[bool]] = {}
        ev_battery_reallocation_floor: dict[str, list[float | None]] = {}
        ev_smart_overlap_slots: dict[str, list[bool]] = {}
        preserve_ev_slots = [False] * n
        grid_ev_hold_slots = [False] * n if ev_charge_active and not disable_idle else None
        grid_only_ev_slots = [False] * n if grid_ev_hold_slots is not None and cost_neutral_active else None
        ev_hold_cutoffs: dict[int, float | None] = {}
        ev_hold_candidates: dict[float, float] = {}
        boost_source_limits: dict[str, dict[int, tuple[float, float, float]]] = {}
        boost_slot_grid_kw = [0.] * n if boost_source_slots else None
        if boost_slot_grid_kw is not None:
            for (vehicle, t), floor_kwh in boost_source_slots.items():
                power_kw = x[ev_grid_source_var(vehicle, t)]
                budget_kw, house_grid_kw = boost_source_budgets.get((vehicle, t), (0., 0.))
                limits = boost_source_limits.setdefault(str(ev_plans_lp[vehicle].vehicle_id), {})
                for slot in range(periods[t].start, periods[t].end):
                    boost_slot_grid_kw[slot] += power_kw
                    limits[slot] = (floor_kwh / cap, budget_kw * 1000., house_grid_kw * 1000.)
        if ev_charge_active:
            for vehicle in range(n_ev_vehicles):
                # HiGHS can leave trace power in an inactive period within
                # its mixed-integer tolerance. The Cost Neutral source ledger
                # must reconcile the draw of the emitted charging schedule.
                period_values = [
                    0.0 if cost_neutral_active and x[ev_on_var(vehicle, t)] < 0.5
                    else x[ev_charge_var(vehicle, t)]
                    for t in range(p_n)
                ]
                expanded = self._expand_period_values(periods, period_values, n)
                for period_index, (period, preserve, power) in enumerate(zip(
                    periods, p_ev_preserve_battery[vehicle], period_values,
                )):
                    solar_col = ev_solar_fallback_columns.get((vehicle, period_index))
                    paid_price = (period_index == 0 and vehicle in paid_price_hold_vehicles
                                  and x[ev_grid_source_var(vehicle, period_index)] > .001)
                    if ((preserve or paid_price) and power > 1e-6
                            and (solar_col is None or x[solar_col] < .5)):
                        for t in range(period.start, period.end):
                            preserve_ev_slots[t] = True
                    if (grid_only_ev_slots is not None and power > 1e-6
                            and grid_only_needs_hold(vehicle, period_index)
                            and x[ev_grid_source_var(vehicle, period_index)] > 1e-6):
                        grid_only_ev_slots[period.start:period.end] = [True] * period.slot_count
                    if (grid_ev_hold_slots is not None
                            and power > ACTION_THRESHOLD_W / 1000.0
                            and p_ev_allow_grid[vehicle][period_index]
                            and p_ev_allow_battery[vehicle][period_index]
                            and not preserve
                            and not p_ev_limit_grid_import[vehicle][period_index]
                            and p_ev_battery_floor_soc[vehicle][period_index] <= 0.0
                            and x[ev_grid_source_var(vehicle, period_index)] > 1e-6):
                        grid_ev_hold_slots[period.start:period.end] = [True] * period.slot_count
                        # Only a proven direct-grid EVAC path can isolate the EV.
                        # Use the actual hardware cutoff, not the higher LP floor.
                        cutoff = (ev_plans_lp[vehicle].smart_boost_cutoff_soc
                                  if (vehicle, period_index) in boost_source_slots else None)
                        for slot in range(period.start, period.end):
                            previous = ev_hold_cutoffs.get(slot, cutoff)
                            ev_hold_cutoffs[slot] = (min(previous, cutoff)
                                                     if previous is not None and cutoff is not None else None)
                vehicle_id = str(ev_plans_lp[vehicle].vehicle_id)
                if vehicle in overlap_branches:
                    ev_smart_overlap_slots[vehicle_id] = [power > 1e-6 for power in expanded]
                if vehicle_id in ev_charge_kw_by_vehicle:
                    expanded = [
                        previous + value
                        for previous, value in zip(
                            ev_charge_kw_by_vehicle[vehicle_id], expanded
                        )
                    ]
                ev_charge_kw_by_vehicle[vehicle_id] = expanded
                source_series = {
                    "grid": self._expand_period_values(
                        periods,
                        [x[ev_grid_source_var(vehicle, t)] for t in range(p_n)],
                        n,
                    ),
                    "solar": self._expand_period_values(
                        periods,
                        [x[ev_solar_source_var(vehicle, t)] for t in range(p_n)],
                        n,
                    ),
                    "battery": self._expand_period_values(
                        periods,
                        [x[ev_battery_source_var(vehicle, t)] for t in range(p_n)],
                        n,
                    ),
                }
                if vehicle_id in ev_source_kw_by_vehicle:
                    for source, series in source_series.items():
                        ev_source_kw_by_vehicle[vehicle_id][source] = [
                            previous + value
                            for previous, value in zip(
                                ev_source_kw_by_vehicle[vehicle_id][source],
                                series,
                            )
                        ]
                else:
                    ev_source_kw_by_vehicle[vehicle_id] = source_series
                if cost_neutral_active:
                    # A grid-limited session keeps its original source split.
                    # A below-minimum-SOC start granted by the solver must use solar.
                    grid_allowed = [False] * n
                    solar_allowed = ev_solar_reallocation_allowed.setdefault(vehicle_id, [True] * n)
                    battery_floors = ev_battery_reallocation_floor.setdefault(vehicle_id, [0.0] * n)
                    for t, period in enumerate(periods):
                        allowed = (
                            p_ev_allow_grid[vehicle][t]
                            and not p_ev_limit_grid_import[vehicle][t]
                            and not (disable_idle and grid_only_needs_hold(vehicle, t))
                            and x[ev_solar_exception_var(vehicle, t)] < 0.5
                            and ((vehicle, t) not in ev_solar_fallback_columns
                                 or x[ev_solar_fallback_columns[vehicle, t]] < .5)
                        )
                        if vehicle in overlap_lane_ids:
                            allowed = allowed and period_values[t] > 1e-6
                        grid_allowed[period.start:period.end] = [allowed] * period.slot_count
                        # All lanes contributing to this physical EV draw must
                        # permit solar. An unselected overlap lane has no draw.
                        if period_values[t] > 1e-6 and not p_ev_allow_solar[vehicle][t]:
                            solar_allowed[period.start:period.end] = [False] * period.slot_count
                        if period_values[t] > 1e-6:
                            # A second selected lane can only tighten the floor
                            # or forbid reallocation. Inactive lanes have no draw.
                            battery_allowed = (
                                p_ev_allow_battery[vehicle][t]
                                and not p_ev_preserve_battery[vehicle][t]
                                and x[ev_solar_exception_var(vehicle, t)] < 0.5
                                and ((vehicle, t) not in ev_solar_fallback_columns
                                     or x[ev_solar_fallback_columns[vehicle, t]] < .5)
                            )
                            floor = float(p_ev_battery_floor_soc[vehicle][t])
                            for slot in range(period.start, period.end):
                                previous_floor = battery_floors[slot]
                                battery_floors[slot] = (max(floor, previous_floor)
                                                        if battery_allowed and previous_floor is not None else None)
                    if vehicle_id in ev_grid_reallocation_allowed:
                        grid_allowed = [
                            (prior or allowed) if vehicle in overlap_branches else (prior and allowed)
                            for prior, allowed in zip(
                                ev_grid_reallocation_allowed[vehicle_id], grid_allowed
                            )
                        ]
                    ev_grid_reallocation_allowed[vehicle_id] = grid_allowed
        ev_charge_kw = (
            [
                sum(series[t] for series in ev_charge_kw_by_vehicle.values())
                for t in range(n)
            ]
            if ev_charge_kw_by_vehicle
            else [0.0] * n
        )
        smart_deadline_evidence: dict[str, list[tuple[int, float, float]]] = {}
        if ev_charge_active:
            for stage, (vehicle, stage_slot, stage_kwh) in enumerate(ev_stages):
                stage_unmet = max(0.0, float(x[ev_shortfall_var(stage)]))
                if vehicle in smart_targets:
                    smart_deadline_evidence.setdefault(ev_plans_lp[vehicle].vehicle_id, []).append(
                        (stage_slot, stage_kwh, stage_unmet),
                    )
                if stage_unmet > 0.01:
                    _LOGGER.info(
                        "EV plan: %.2f kWh of %s's %.2f kWh due by slot %d "
                        "cannot be delivered within the site import limit",
                        stage_unmet,
                        ev_plans_lp[vehicle].vehicle_id,
                        stage_kwh,
                        stage_slot,
                    )

        effective_export_prices = [
            export_prices[t] + export_bonus_prices[t]
            for t in range(n)
        ]
        free_import_command_slots = self._quota_backed_free_import_command_slots(
            import_prices,
            import_bonus_prices,
            import_bonus_cap_kwh,
            solar,
            # The car draws through the same capped free-import quota.
            [value + max(0.0, ev_charge_kw[t]) for t, value in enumerate(load)],
        )

        # Keep display rounding out of the next command-projection solve.
        projection_discharge_w: list[float] = []
        schedule = self._build_schedule(
            n, grid_import, grid_export, battery_charge, battery_discharge,
            solar, load, soc_0, import_prices, effective_export_prices,
            block_battery_charge,
            schedule_timestamps,
            allow_grid_charge,
            grid_charge_allowed,
            priority_export_slots,
            disable_idle,
            free_import_command_slots,
            profit_max_solar_export_slots,
            manual_control_slots,
            ev_charge_kw=ev_charge_kw,
            preserve_ev_slots=preserve_ev_slots,
            boost_slot_grid_kw=boost_slot_grid_kw,
            projection_discharge_w=projection_discharge_w,
            grid_ev_hold_slots=grid_ev_hold_slots,
            grid_only_ev_slots=grid_only_ev_slots,
            ev_hold_cutoffs=ev_hold_cutoffs, ev_hold_candidates=ev_hold_candidates,
            ev_battery_kw=[sum(s["battery"][t] for s in ev_source_kw_by_vehicle.values())
                           for t in range(n)] if ev_source_kw_by_vehicle else None,
            native_ac_output_limit_kw=native_ac_output_limit_kw,
            native_ac_input_limit_kw=native_ac_input_limit_kw,
            battery_export_permission=(
                allow_battery_export if ev_charge_active and not cost_neutral_active else None
            ),
        )

        provisional_grid_import, _ = self._grid_flows_from_schedule(
            schedule, n, solar, load
        )
        effective_cost_neutral_caps = (
            self._cost_neutral_effective_earnings_caps_by_day(
                grid_import_kw=provisional_grid_import,
                import_prices=import_prices,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
                plan=cost_neutral_plan,
                schedule=schedule,
                solar=solar,
                load=load,
                export_prices=export_prices,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
            )
        )
        planned_cost_neutral_by_day: dict[str, float] = {}
        schedule, _ = self.enforce_cost_neutral_schedule(
            schedule,
            export_prices=export_prices,
            solar=solar,
            load=load,
            earnings_cap=None,
            cost_neutral_slots=cost_neutral_slots,
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            export_bonus_group_ids=self._quota_export_group_ids,
            export_bonus_caps_by_group=self._quota_export_caps_by_group,
            cost_neutral_plan=cost_neutral_plan,
            earnings_caps_by_day=effective_cost_neutral_caps,
            planned_earnings_by_day=planned_cost_neutral_by_day,
        )

        if native_ac_output_limit_active:
            # The LP enforces the rating on period means. Settle each base
            # slot with its own PV and emitted DC charge, not the mean. Only
            # unused PV is clipped; DC charge does not use AC headroom.
            for t, action in enumerate(schedule.actions):
                net_dc = (action.battery_charge_w - action.battery_discharge_w) / 1000
                limit = self._grid_export_limit_kw_for_range(t, t + 1)
                outlet = native_ac_output_limit_kw
                if limit is not None:
                    outlet = min(outlet, load[t] + action.ev_charge_w / 1000 + limit)
                solar[t] = min(solar[t], max(0., outlet + net_dc))
                solar_curtailment[t] = max(0., available_solar[t] - solar[t])

        # Settlement may alter individual actions; retain their actual dispatch.
        for i, action in enumerate(schedule.actions[:len(projection_discharge_w)]):
            if action.battery_discharge_w != round(projection_discharge_w[i], 1):
                projection_discharge_w[i] = action.battery_discharge_w

        # _build_schedule re-models "hold" slots (LP imports to serve load while
        # the battery idles) as natural self-consumption discharge, and clamps
        # charge/discharge to physically-available SOC. Recompute the reported
        # grid flows from the schedule the user actually sees so grid_import_w /
        # grid_export_w and predicted_cost describe that schedule — not the raw
        # LP solution, which would double-count imports the schedule covers from
        # the battery.
        grid_import, grid_export = self._grid_flows_from_schedule(
            schedule, n, solar, load
        )
        if smart_solar_credit == ():
            lp_stats["smart_solar_reference_grid_kw"] = [
                min(raw, grid_import[t], schedule.actions[t].battery_charge_w / 1000.0)
                for t, raw in enumerate(lp_stats["smart_solar_reference_grid_kw"])
            ]
        elif smart_solar_credit:
            starts: dict[int, float] = {}
            for v, t in guarded_solar_starts:
                fallback = ev_solar_fallback_columns.get((v, t))
                if (x[ev_start_var(v, t)] > .5 and x[ev_solar_exception_var(v, t)] < .5
                        and (fallback is None or x[fallback] < .5)):
                    slot = periods[t].start
                    starts[slot] = max(starts.get(slot, 0.0), p_ev_min_start_soc[v][t])
            if starts:
                lp_stats["smart_solar_start_floors"] = starts
                lp_stats["smart_solar_grid_credit_kw"] = smart_solar_credit[:max(starts)]
                lp_stats["smart_solar_opening_soc"] = soc_0
                if not self._smart_solar_starts_remain_eligible(lp_stats, schedule, solar, load):
                    lp_stats["smart_solar_projection_ineligible"] = True
        battery_grid_charge_allowed = []
        if ev_charge_active and cost_neutral_active:
            battery_grid_charge_allowed = [
                allow_grid_charge and permitted and not blocked
                for permitted, blocked in zip(grid_charge_allowed, block_battery_charge)
            ]
            reconciled_sources = _reconcile_ev_sources_to_schedule(
                ev_charge_kw_by_vehicle,
                ev_source_kw_by_vehicle,
                schedule,
                solar,
                load,
                grid_import,
                grid_reallocation_allowed=ev_grid_reallocation_allowed,
                solar_reallocation_allowed=ev_solar_reallocation_allowed,
                max_grid_import_kw=self.max_grid_import_kw,
                battery_grid_charge_allowed=battery_grid_charge_allowed,
                ev_battery_reallocation_floor=ev_battery_reallocation_floor,
                guarded_battery_slots=boost_source_limits,
            )
            if reconciled_sources is None:
                raise ValueError(
                    "final schedule cannot physically source the planned EV draw"
                )
            ev_source_kw_by_vehicle = reconciled_sources
            lp_stats["ev_sources_reconciled_to_schedule"] = True
        bonus_export = self._allocate_capped_bonus(
            grid_export,
            export_bonus_prices,
            export_bonus_cap_kwh,
            self._quota_export_group_ids,
            self._quota_export_caps_by_group,
        )
        bonus_import = self._allocate_capped_bonus(
            grid_import,
            import_bonus_prices,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )

        # Calculate costs for first 24 hours only (display as daily cost)
        n_24h = min(n, int(24 * 60 / self.interval_minutes))
        predicted_cost = sum(
            import_prices[t] * grid_import[t] * self.dt_hours
            - import_bonus_prices[t] * bonus_import[t] * self.dt_hours
            - export_prices[t] * grid_export[t] * self.dt_hours
            - export_bonus_prices[t] * bonus_export[t] * self.dt_hours
            for t in range(n_24h)
        )
        baseline_cost = self._calculate_baseline_cost(
            n_24h,
            import_prices,
            export_prices,
            solar,
            # The no-battery baseline still charges the car.
            [value + max(0.0, ev_charge_kw[t]) for t, value in enumerate(load)],
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            import_bonus_prices=import_bonus_prices,
            import_bonus_cap_kwh=import_bonus_cap_kwh,
        )
        predicted_savings = baseline_cost - predicted_cost

        schedule.predicted_cost = round(predicted_cost, 2)
        schedule.predicted_savings = round(predicted_savings, 2)
        reserve_recommendation = self._build_reserve_recommendation(
            schedule,
            solar,
            load,
        )
        if future_reservation_active:
            protected_base_slots = {
                idx
                for period_idx, period in enumerate(periods)
                if future_reservation_periods[period_idx]
                for idx in range(period.start, period.end)
            }
            lp_stats["battery_export_constraints"][
                "future_planned_export_kwh"
            ] = round(
                sum(
                    max(0.0, schedule.battery_export_w[idx])
                    / 1000.0
                    * self.dt_hours
                    for idx in protected_base_slots
                    if idx < len(schedule.battery_export_w)
                ),
                6,
            )
        if cost_neutral_plan is not None:
            lp_stats["cost_neutral_earnings_caps_by_day"] = {
                day: round(value, 6)
                for day, value in effective_cost_neutral_caps.items()
            }
            lp_stats["cost_neutral_baseline_earnings_caps_by_day"] = {
                day: round(value, 6)
                for day, value in (
                    cost_neutral_plan.earnings_caps_by_day.items()
                )
            }
            lp_stats["cost_neutral_planned_earnings_by_day"] = {
                day: round(value, 6)
                for day, value in planned_cost_neutral_by_day.items()
            }
            current_day = cost_neutral_plan.current_day
            if current_day in effective_cost_neutral_caps:
                lp_stats["cost_neutral_earnings_cap"] = round(
                    effective_cost_neutral_caps[current_day],
                    6,
                )
                lp_stats["cost_neutral_baseline_earnings_cap"] = round(
                    cost_neutral_plan.earnings_caps_by_day[current_day],
                    6,
                )
                lp_stats["cost_neutral_planned_earnings"] = round(
                    planned_cost_neutral_by_day.get(current_day, 0.0),
                    6,
                )

        future_export_protection_floor_slots = [0.0] * n
        for period_idx, period in enumerate(periods):
            if not future_reservation_periods[period_idx]:
                continue
            protection_floor = future_protected_energy_kwh[period_idx] / cap
            for idx in range(period.start, period.end):
                future_export_protection_floor_slots[idx] = protection_floor

        return OptimizerResult(
            schedule=schedule,
            objective_value=result.fun,
            solver_used="highs",
            feasible=True,
            grid_import_w=[v * 1000 for v in grid_import],
            grid_export_w=[v * 1000 for v in grid_export],
            battery_to_grid_w=list(schedule.battery_export_w),
            lp_stats=lp_stats,
            reserve_recommendation=reserve_recommendation,
            future_export_protection_floor_slots=(
                future_export_protection_floor_slots
                if future_reservation_active
                else None
            ),
            free_import_command_slots=free_import_command_slots,
            solar_curtailment_w=[value * 1000 for value in solar_curtailment],
            ev_smart_overlap_slots=ev_smart_overlap_slots,
            ev_solver_deadlines=smart_deadline_evidence,
            _projection_discharge_w=projection_discharge_w,
            _native_ac_limit_kw=native_ac_output_limit_kw,
            _boost_source_limits=boost_source_limits,
            _ev_hold_candidates=ev_hold_candidates,
            ev_charge_by_vehicle_w={
                vehicle_id: [value * 1000 for value in series]
                for vehicle_id, series in ev_charge_kw_by_vehicle.items()
            },
            ev_source_by_vehicle_w={
                vehicle_id: {
                    source: [value * 1000 for value in series]
                    for source, series in sources.items()
                }
                for vehicle_id, sources in ev_source_kw_by_vehicle.items()
            },
            ev_grid_reallocation_allowed=ev_grid_reallocation_allowed,
            ev_solar_reallocation_allowed=ev_solar_reallocation_allowed,
            ev_battery_reallocation_floor=ev_battery_reallocation_floor,
            _grid_only_ev_slots=grid_only_ev_slots or [],
            battery_grid_charge_allowed=battery_grid_charge_allowed,
        )

    def _build_reserve_recommendation(
        self,
        schedule: OptimizationSchedule,
        solar: list[float],
        load: list[float],
    ) -> dict[str, Any]:
        """Suggest the optimizer reserve needed to bridge to the next charge."""
        actions = schedule.actions or []
        if not actions:
            return {}

        threshold_w = ACTION_THRESHOLD_W
        next_charge_idx: int | None = None
        next_charge_reason: str | None = None
        for idx, action in enumerate(actions):
            if action.battery_charge_w > threshold_w:
                next_charge_idx = idx
                next_charge_reason = (
                    "scheduled_grid_charge"
                    if action.action == "charge"
                    else "forecast_solar_surplus"
                )
                break

            if idx < len(solar) and idx < len(load):
                if (solar[idx] - load[idx]) * 1000 > threshold_w:
                    next_charge_idx = idx
                    next_charge_reason = "forecast_solar_surplus"
                    break

        bridge_actions = (
            actions[: next_charge_idx + 1]
            if next_charge_idx is not None
            else actions
        )
        soc_points = [
            (idx, action.soc)
            for idx, action in enumerate(bridge_actions)
            if action.soc is not None
        ]
        if not soc_points:
            return {}

        minimum_idx, minimum_soc_raw = min(soc_points, key=lambda item: item[1])
        minimum_soc = float(minimum_soc_raw)
        configured_percent = max(
            0,
            min(100, int(round(self.backup_reserve * 100))),
        )
        hardware_percent = max(
            0,
            min(100, int(round(self.hardware_reserve * 100))),
        )
        starting_soc = float(soc_points[0][1])
        meaningful_bridge_drop = starting_soc - minimum_soc > 0.02
        if meaningful_bridge_drop:
            suggested_ratio = max(self.hardware_reserve, min(1.0, minimum_soc))
        else:
            suggested_ratio = max(self.hardware_reserve, self.backup_reserve)
        suggested_percent = max(0, min(100, int(round(suggested_ratio * 100))))

        recommendation: dict[str, Any] = {
            "suggested_optimizer_reserve_percent": suggested_percent,
            "configured_optimizer_reserve_percent": configured_percent,
            "hardware_reserve_percent": hardware_percent,
            "minimum_forecast_soc_percent": max(
                0,
                min(100, round(minimum_soc * 100, 1)),
            ),
            "minimum_forecast_soc_time": actions[minimum_idx].timestamp.isoformat(),
            "protects_until": (
                actions[next_charge_idx].timestamp.isoformat()
                if next_charge_idx is not None
                else actions[-1].timestamp.isoformat()
            ),
            "next_charge_reason": next_charge_reason or "no_charge_in_horizon",
            "needs_optimizer_reserve_raise": suggested_percent > configured_percent,
        }
        if not meaningful_bridge_drop:
            recommendation["note"] = "No discharge bridge before next charge"
        if next_charge_idx is None:
            recommendation["note"] = "No charging opportunity in optimizer horizon"
        return recommendation

    def _build_home_load_export_bridge(
        self,
        actions: list[ScheduleAction],
        solar: list[float],
        load: list[float],
    ) -> dict[str, Any]:
        """Return an export-only floor that leaves energy for post-export home load."""
        threshold_w = ACTION_THRESHOLD_W
        best_bridge: dict[str, Any] = {}
        best_floor = 0.0
        idx = 0

        while idx < len(actions):
            if actions[idx].action != "export":
                idx += 1
                continue

            export_start_idx = idx
            while idx < len(actions) and actions[idx].action == "export":
                idx += 1
            bridge_start_idx = idx
            if bridge_start_idx >= len(actions):
                continue

            next_charge_idx: int | None = None
            next_charge_reason: str | None = None
            for scan_idx in range(bridge_start_idx, len(actions)):
                action = actions[scan_idx]
                if action.battery_charge_w > threshold_w:
                    next_charge_idx = scan_idx
                    next_charge_reason = (
                        "scheduled_grid_charge"
                        if action.action == "charge"
                        else "forecast_solar_surplus"
                    )
                    break

                if scan_idx < len(solar) and scan_idx < len(load):
                    if (solar[scan_idx] - load[scan_idx]) * 1000 > threshold_w:
                        next_charge_idx = scan_idx
                        next_charge_reason = "forecast_solar_surplus"
                        break

            bridge_end_exclusive = (
                next_charge_idx
                if next_charge_idx is not None
                else len(actions)
            )
            bridge_kwh = 0.0
            for load_idx in range(bridge_start_idx, bridge_end_exclusive):
                if load_idx >= len(solar) or load_idx >= len(load):
                    break
                bridge_kwh += max(0.0, load[load_idx] - solar[load_idx]) * self.dt_hours

            if bridge_kwh <= 0:
                continue

            bridge_soc = bridge_kwh / max(self.capacity_kwh * self.efficiency, 0.001)
            export_floor = max(
                self.hardware_reserve,
                min(1.0, self.hardware_reserve + bridge_soc),
            )
            if export_floor <= best_floor:
                continue

            best_floor = export_floor
            protects_until_idx = (
                next_charge_idx
                if next_charge_idx is not None
                else len(actions) - 1
            )
            best_bridge = {
                "home_load_export_floor_percent": max(
                    0,
                    min(100, int(round(export_floor * 100))),
                ),
                "home_load_bridge_kwh": round(bridge_kwh, 3),
                "home_load_bridge_start": actions[bridge_start_idx].timestamp.isoformat(),
                "home_load_bridge_until": actions[protects_until_idx].timestamp.isoformat(),
                "home_load_bridge_next_charge_reason": (
                    next_charge_reason or "no_charge_in_horizon"
                ),
                "home_load_bridge_after_export_start": actions[
                    export_start_idx
                ].timestamp.isoformat(),
            }

        return best_bridge

    def _solve_self_consumption_hold(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        cost_function: str,
        acquisition_cost_kwh: float = 0.0,
        allow_battery_export: list[bool] | None = None,
        block_battery_charge: list[bool] | None = None,
        allow_grid_charge: bool = True,
        grid_charge_allowed: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        schedule_timestamps: list[datetime] | None = None,
        priority_export_slots: list[bool] | None = None,
        disable_idle: bool = False,
        ev_plan: EVChargePlan | list[EVChargePlan] | None = None,
    ) -> OptimizerResult:
        """Safe fallback when the LP is infeasible: hold in self-consumption.

        The previous fallback relaxed the backup-reserve floor to 5% and
        re-solved the LP. That made the model feasible by deleting the very
        safety floor it exists to protect — so the "optimal" relaxed plan would
        happily discharge the battery to ~5% just to satisfy the objective,
        draining users' batteries overnight.

        Instead, fall back to native self-consumption — the same do-no-harm
        behaviour the inverter exhibits without optimisation:

        * the battery only discharges to serve home load (never exports to grid),
        * the battery only charges from solar surplus (never from the grid),
        * SOC never drops below the genuine reserve floor (or, when already
          below it, holds at the current SOC down to the hardware floor).

        The result is marked ``feasible=False`` with no reserve recommendation
        so Auto-Apply Optimizer Reserve never ratchets the reserve down off the
        back of an infeasible solve.
        """
        eff = self.efficiency
        cap = self.capacity_kwh
        dt = self.dt_hours
        degraded = not self._greedy_fallback_allowed()
        if degraded:
            # Native operation authorizes no economic battery command or
            # planned EV dispatch. Dedicated EV modes keep their own control.
            allow_grid_charge = False
            disable_idle = True
            block_battery_charge = None
            ev_plan = None
        # The coordinator blanks its EV load overlay whenever it hands the
        # solver an ev_plan, because the LP models the car as a decision
        # variable. This hold has no such variable, so without folding the car
        # back in it would simulate a house that never charges an EV -- and
        # emit a schedule the EV controller reads as "no EV demand planned".
        # Same treatment as _solve_greedy: the as-soon-as-possible draw.
        ev_policy = expected_ev_policy_profile(ev_plan, n, self.dt_hours)
        ev_load_kw = list(ev_policy["load_kw"])
        ev_running = [
            bool(vehicle["initially_charging"])
            for vehicle in ev_policy["vehicles"]
        ]
        ev_vehicle_ids = {
            str(vehicle["vehicle_id"]) for vehicle in ev_policy["vehicles"]
        }
        ev_charge_by_vehicle_kw = {
            vehicle_id: [0.0] * n for vehicle_id in ev_vehicle_ids
        }
        ev_source_by_vehicle_kw = {
            vehicle_id: {
                source: [0.0] * n for source in ("grid", "solar", "battery")
            }
            for vehicle_id in ev_vehicle_ids
        }
        # ``load`` (folded) drives the hold's dispatch; the emitted schedule
        # gets house-only load plus ``ev_charge_kw``, the same contract as
        # every other _build_schedule caller.
        house_load = list(load)
        export_bonus_prices = export_bonus_prices or [0.0] * n
        import_bonus_prices = import_bonus_prices or [0.0] * n
        block_battery_charge = block_battery_charge or [False] * n

        # Use the SAME floor the emitted schedule is rebuilt with
        # (_build_schedule -> _natural_self_consumption_floor). In native
        # self-consumption the inverter serves home load down to its hardware
        # reserve, not the software optimiser reserve, so simulating a hold at
        # the optimiser reserve would make grid_import_w/predicted_cost describe
        # a dispatch that never happens and diverge from the displayed SOC.
        self_consumption_floor = self._natural_self_consumption_floor(soc_0)
        def _max_grid_export_kw(t: int) -> float | None:
            return self._grid_export_limit_kw_for_range(t, t + 1)

        grid_import = [0.0] * n
        grid_export = [0.0] * n
        battery_charge = [0.0] * n
        battery_discharge = [0.0] * n

        soc = soc_0
        for t in range(n):
            max_grid_export_kw = _max_grid_export_kw(t)
            ev_slot = _fallback_ev_slot_policy(
                ev_policy["vehicles"],
                ev_running,
                t,
                soc=soc,
                solar_kw=solar[t],
                house_load_kw=house_load[t],
                capacity_kwh=cap,
                efficiency=eff,
                dt_hours=dt,
                max_discharge_kw=self.max_discharge_kw,
                natural_floor_soc=self_consumption_floor,
                paid_import=import_prices[t] > 0,
            )
            ev_power_kw = float(ev_slot["load_kw"])
            for vehicle_id, allocation in ev_slot["vehicles"].items():
                ev_charge_by_vehicle_kw[vehicle_id][t] = allocation["load"]
                for source in ("grid", "solar", "battery"):
                    ev_source_by_vehicle_kw[vehicle_id][source][t] = allocation[
                        source
                    ]
            floor = float(ev_slot["battery_floor_soc"])
            ev_load_kw[t] = ev_power_kw
            net_load = house_load[t] + ev_power_kw - solar[t]
            charge_kw = 0.0
            discharge_kw = 0.0
            if net_load > 0 and not ev_slot["preserve_home_battery"]:
                # Home needs power: discharge the battery to serve load only,
                # bounded by the discharge rate and the energy available above
                # the reserve floor.
                active_floor = max(
                    self_consumption_floor,
                    floor if ev_power_kw > 1e-9 else 0.0,
                )
                discharge_room = max(0.0, soc - active_floor) * cap * eff / dt
                house_deficit_kw = max(0.0, house_load[t] - solar[t])
                ev_battery_kw = min(
                    ev_power_kw,
                    float(ev_slot["battery_allowed_kw"]),
                )
                discharge_kw = min(
                    self.max_discharge_kw,
                    net_load,
                    house_deficit_kw + ev_battery_kw,
                    discharge_room,
                )
            elif net_load < 0 and not block_battery_charge[t]:
                # Solar surplus: charge from solar only (never from the grid).
                surplus = -net_load
                charge_room = max(0.0, 1.0 - soc) * cap / (eff * dt)
                charge_kw = min(self.max_charge_kw, surplus, charge_room)

            battery_charge[t] = charge_kw
            battery_discharge[t] = discharge_kw

            # Power balance: grid_import + solar + discharge = load + export + charge
            net_grid = net_load + charge_kw - discharge_kw
            if net_grid > 0:
                grid_import[t] = net_grid
            else:
                # Only ever solar surplus reaches the grid — the battery is
                # never exported in this fallback.
                export_kw = -net_grid
                if max_grid_export_kw is not None:
                    export_kw = min(export_kw, max_grid_export_kw)
                grid_export[t] = export_kw

            soc += (charge_kw * eff - discharge_kw / eff) * dt / cap
            soc = max(self_consumption_floor, min(1.0, soc))

        load = [base + extra for base, extra in zip(house_load, ev_load_kw)]
        free_import_command_slots = []
        if not degraded:
            free_import_command_slots = self._quota_backed_free_import_command_slots(
                import_prices,
                import_bonus_prices,
                import_bonus_cap_kwh,
                solar,
                load,
            )
        schedule = self._build_schedule(
            n, grid_import, grid_export, battery_charge, battery_discharge,
            solar, house_load, soc_0, import_prices,
            [export_prices[t] + export_bonus_prices[t] for t in range(n)],
            block_battery_charge,
            schedule_timestamps,
            allow_grid_charge,
            grid_charge_allowed,
            disable_idle=disable_idle,
            free_import_command_slots=free_import_command_slots,
            ev_charge_kw=ev_load_kw,
        )

        n_24h = min(n, int(24 * 60 / self.interval_minutes))
        bonus_import = self._allocate_capped_bonus(
            grid_import,
            import_bonus_prices,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )
        bonus_export = self._allocate_capped_bonus(
            grid_export,
            export_bonus_prices,
            export_bonus_cap_kwh,
            self._quota_export_group_ids,
            self._quota_export_caps_by_group,
        )
        predicted_cost = sum(
            import_prices[t] * grid_import[t] * dt
            - import_bonus_prices[t] * bonus_import[t] * dt
            - export_prices[t] * grid_export[t] * dt
            - export_bonus_prices[t] * bonus_export[t] * dt
            for t in range(n_24h)
        )
        baseline_cost = self._calculate_baseline_cost(
            n_24h,
            import_prices,
            export_prices,
            solar,
            load,
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            import_bonus_prices=import_bonus_prices,
            import_bonus_cap_kwh=import_bonus_cap_kwh,
        )
        schedule.predicted_cost = round(predicted_cost, 2)
        schedule.predicted_savings = round(baseline_cost - predicted_cost, 2)

        return OptimizerResult(
            schedule=schedule,
            solver_used="self_consumption_hold",
            # Fallback solve: never let Auto-Apply ratchet the reserve off this.
            feasible=False,
            degraded=degraded,
            grid_import_w=[v * 1000 for v in grid_import],
            grid_export_w=[v * 1000 for v in grid_export],
            reserve_recommendation={},
            free_import_command_slots=free_import_command_slots,
            ev_charge_by_vehicle_w={
                vehicle_id: [value * 1000 for value in series]
                for vehicle_id, series in ev_charge_by_vehicle_kw.items()
            },
            ev_source_by_vehicle_w={
                vehicle_id: {
                    source: [value * 1000 for value in series]
                    for source, series in sources.items()
                }
                for vehicle_id, sources in ev_source_by_vehicle_kw.items()
            },
        )

    def _solve_greedy(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        cost_function: str,
        acquisition_cost_kwh: float = 0.0,
        allow_battery_export: list[bool] | None = None,
        block_battery_charge: list[bool] | None = None,
        allow_grid_charge: bool = True,
        grid_charge_allowed: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        schedule_timestamps: list[datetime] | None = None,
        priority_export_slots: list[bool] | None = None,
        disable_idle: bool = False,
        cost_neutral_earnings_cap: float | None = None,
        cost_neutral_slots: list[bool] | None = None,
        cost_neutral_forecast_import_cost: float = 0.0,
        cost_neutral_fixed_cost_allowance: float | None = None,
        cost_neutral_plan: CostNeutralPlan | None = None,
        profit_max_solar_export_slots: list[bool] | None = None,
        manual_control_slots: list[str | None] | None = None,
        required_charge_kw: list[float] | None = None,
        required_discharge_kw: list[float] | None = None,
        ev_plan: EVChargePlan | list[EVChargePlan] | None = None,
    ) -> OptimizerResult:
        """
        Greedy fallback optimizer.

        Sort time steps by price spread and greedily assign charge/discharge
        while tracking SOC constraints.

        The greedy heuristic cannot co-optimize the EV against the battery, so
        it takes the conservative half of the LP's EV model: the car's
        as-soon-as-possible draw is folded into the load array. That keeps the
        battery plan from committing import headroom the car will take, which
        is the failure the LP's ev_charge variable exists to prevent.
        """
        dt = self.dt_hours
        ev_policy = expected_ev_policy_profile(ev_plan, n, self.dt_hours)
        ev_load_kw = list(ev_policy["load_kw"])
        ev_running = [
            bool(vehicle["initially_charging"])
            for vehicle in ev_policy["vehicles"]
        ]
        ev_vehicle_ids = {
            str(vehicle["vehicle_id"]) for vehicle in ev_policy["vehicles"]
        }
        ev_charge_by_vehicle_kw = {
            vehicle_id: [0.0] * n for vehicle_id in ev_vehicle_ids
        }
        ev_source_by_vehicle_kw = {
            vehicle_id: {
                source: [0.0] * n for source in ("grid", "solar", "battery")
            }
            for vehicle_id in ev_vehicle_ids
        }
        # ``load`` (folded) drives the greedy placement; ``house_load`` is
        # what schedule-derived passes get, because they re-add the car from
        # the actions themselves.
        house_load = list(load)
        if any(power > 1e-9 for power in ev_load_kw):
            load = [
                base + extra
                for base, extra in zip(load, ev_load_kw)
            ]
        eff = self.efficiency
        cap = self.capacity_kwh
        allow_battery_export = allow_battery_export or [True] * n
        block_battery_charge = block_battery_charge or [False] * n
        grid_charge_allowed = grid_charge_allowed or [True] * n
        export_bonus_prices = export_bonus_prices or [0.0] * n
        import_bonus_prices = import_bonus_prices or [0.0] * n
        cost_neutral_slots = cost_neutral_slots or [False] * n
        profit_max_solar_export_slots = (
            profit_max_solar_export_slots or [False] * n
        )
        manual_control_slots = manual_control_slots or [None] * n
        required_charge_kw = required_charge_kw or [0.0] * n
        required_discharge_kw = required_discharge_kw or [0.0] * n
        if cost_neutral_plan is None:
            cost_neutral_plan = CostNeutralPlan.from_legacy(
                length=n,
                earnings_cap=cost_neutral_earnings_cap,
                slots=cost_neutral_slots,
                forecast_import_cost=cost_neutral_forecast_import_cost,
                fixed_cost_allowance=cost_neutral_fixed_cost_allowance,
            )
        else:
            cost_neutral_plan = cost_neutral_plan.normalized(n)
        if cost_neutral_plan is not None:
            cost_neutral_slots = [
                day is not None for day in cost_neutral_plan.day_ids
            ]
        import_group_ids = list(self._quota_import_group_ids or [None] * n)[:n]
        export_group_ids = list(self._quota_export_group_ids or [None] * n)[:n]
        if len(import_group_ids) < n:
            import_group_ids.extend([None] * (n - len(import_group_ids)))
        if len(export_group_ids) < n:
            export_group_ids.extend([None] * (n - len(export_group_ids)))
        import_caps_by_group = dict(self._quota_import_caps_by_group)
        export_caps_by_group = dict(self._quota_export_caps_by_group)

        def _remaining_by_group(
            group_ids: list[str | None],
            caps: dict[str, float],
            fallback_cap: float | None,
        ) -> dict[str, float]:
            if caps and any(group_ids):
                return {key: max(0.0, float(value)) for key, value in caps.items()}
            return {"__all__": max(0.0, float(fallback_cap or 0.0))}

        def _group_key(group_ids: list[str | None], slot: int) -> str:
            return group_ids[slot] or "__all__"

        def _remaining_for(
            remaining: dict[str, float],
            group_ids: list[str | None],
            slot: int,
        ) -> float:
            return max(0.0, remaining.get(_group_key(group_ids, slot), 0.0))

        def _consume_for(
            remaining: dict[str, float],
            group_ids: list[str | None],
            slot: int,
            energy_kwh: float,
        ) -> None:
            key = _group_key(group_ids, slot)
            remaining[key] = max(0.0, remaining.get(key, 0.0) - energy_kwh)
        priority_export_slots = priority_export_slots or [False] * n
        effective_export_prices = [
            export_prices[t] + export_bonus_prices[t]
            for t in range(n)
        ]
        allow_grid_charge = bool(allow_grid_charge)
        effective_acquisition_costs = self._effective_export_acquisition_costs(
            n,
            import_prices,
            block_battery_charge,
            allow_grid_charge,
            acquisition_cost_kwh,
            grid_charge_allowed,
        )

        def _priority_export_slot(t: int) -> bool:
            export_value = effective_export_prices[t]
            return (
                priority_export_slots[t]
                and allow_battery_export[t]
                and export_value > 0.001
            )

        future_priority_recharge_cost = [float("inf")] * n
        best_future_recharge_cost = float("inf")
        import_bonus_active = bool(
            import_bonus_cap_kwh is not None
            and import_bonus_cap_kwh > 1e-6
            and any(price > 1e-6 for price in import_bonus_prices)
        )
        for idx in range(n - 1, -1, -1):
            future_priority_recharge_cost[idx] = best_future_recharge_cost
            if (
                allow_grid_charge
                and grid_charge_allowed[idx]
                and not block_battery_charge[idx]
            ):
                net_import_price = max(
                    0.0,
                    import_prices[idx]
                    - (import_bonus_prices[idx] if import_bonus_active else 0.0),
                )
                best_future_recharge_cost = min(
                    best_future_recharge_cost,
                    net_import_price
                    / max(self.economic_round_trip_efficiency, 1e-9),
                )

        def _economic_export_slot(t: int) -> bool:
            return self._is_export_profitable(
                effective_export_prices[t],
                import_prices[t],
                acquisition_cost_kwh,
                effective_acquisition_costs[t],
            )

        def _cost_neutral_export_slot(t: int) -> bool:
            if cost_neutral_plan is None:
                return False
            day = cost_neutral_plan.day_ids[t]
            settlement_export = (
                cost_neutral_plan.settlement_export_prices[t]
                if cost_neutral_plan.settlement_export_prices
                else export_prices[t]
            )
            return bool(
                day is not None
                and cost_neutral_plan.earnings_caps_by_day.get(day, 0.0) > 1e-9
                and allow_battery_export[t]
                and settlement_export + export_bonus_prices[t] > 0.001
            )

        def _max_grid_export_kw(t: int) -> float | None:
            return self._grid_export_limit_kw_for_range(t, t + 1)
        optimizer_reserve = self.backup_reserve
        below_optimizer_reserve = soc_0 < optimizer_reserve
        self_consumption_floor = self._natural_self_consumption_floor(soc_0)
        future_self_consumption_reservations = (
            self._future_self_consumption_reservations(
                n,
                import_prices,
                solar,
                load,
                dt,
                block_battery_charge=block_battery_charge,
                export_values=effective_export_prices,
            )
        )

        def _generic_future_reservation_slot(t: int) -> bool:
            return bool(
                allow_battery_export[t]
                and not below_optimizer_reserve
                and _economic_export_slot(t)
                and future_self_consumption_reservations[t] > 1e-6
                and not _priority_export_slot(t)
                and not _cost_neutral_export_slot(t)
                and not block_battery_charge[t]
            )

        def _future_export_protection_floor(t: int) -> float:
            base_floor = max(
                optimizer_reserve,
                self._configured_export_reserve_floor_for_range(t, t + 1),
            )
            if not _generic_future_reservation_slot(t):
                return base_floor
            return min(
                1.0,
                base_floor + future_self_consumption_reservations[t] / cap,
            )

        future_reservation_slots = [
            _generic_future_reservation_slot(t) for t in range(n)
        ]
        future_export_protection_floor_slots = [
            _future_export_protection_floor(t)
            if future_reservation_slots[t]
            else 0.0
            for t in range(n)
        ]
        grid_charge_soc_cap = max(
            0.0,
            min(1.0, float(getattr(self, "grid_charge_soc_cap", 1.0) or 0.0)),
        )
        grid_charge_cap_active = allow_grid_charge and grid_charge_soc_cap < 0.999

        grid_import = [0.0] * n
        grid_export = [0.0] * n
        battery_charge = [0.0] * n
        battery_discharge = [0.0] * n

        # Price-based greedy: sort export opportunities by spread, then charge
        # during the cheapest import slots that are not real export windows.
        spreads = []
        for t in range(n):
            net_load = load[t] - solar[t]
            spread = effective_export_prices[t] - import_prices[t]
            spreads.append((spread, t, net_load))

        # Sort: most profitable export first (highest spread)
        spreads.sort(key=lambda x: -x[0])

        # Two-pass: first assign exports (top spread), then imports (bottom spread)
        soc = soc_0
        actions = {}  # t -> (charge_kw, discharge_kw)
        for t, manual_mode in enumerate(manual_control_slots[:n]):
            net_load = load[t] - solar[t]
            if manual_mode == "charge":
                actions[t] = (
                    min(
                        self._charge_limit_kw(load[t], solar[t], True),
                        max(0.0, required_charge_kw[t]),
                    ),
                    0.0,
                )
            elif manual_mode == "export":
                actions[t] = (
                    0.0,
                    min(
                        self.max_discharge_kw,
                        max(0.0, required_discharge_kw[t]),
                    ),
                )
            elif manual_mode == "idle":
                actions[t] = (0.0, 0.0)
            elif manual_mode == "self_use":
                actions[t] = (
                    min(self.max_charge_kw, max(0.0, -net_load)),
                    min(self.max_discharge_kw, max(0.0, net_load)),
                )
        manual_soc_before: list[float] = []
        projected_manual_soc = soc_0
        for t in range(n):
            manual_soc_before.append(projected_manual_soc)
            if manual_control_slots[t] is None:
                continue
            charge_kw, discharge_kw = actions.get(t, (0.0, 0.0))
            projected_manual_soc += (
                charge_kw * eff - discharge_kw / eff
            ) * dt / cap
            projected_manual_soc = max(
                self_consumption_floor,
                min(1.0, projected_manual_soc),
            )

        # Pass 1: assign discharge/export to highest-spread periods.
        initial_solar_slots, initial_solar_remaining_kwh = self._initial_solar_export_budget(
            [
                _priority_export_slot(t)
                and not _cost_neutral_export_slot(t)
                and manual_control_slots[t] is None
                for t in range(n)
            ],
            [max(0.0, load[t] - solar[t]) * dt for t in range(n)],
            allow_grid_charge=allow_grid_charge,
            has_ev_plan=bool(ev_plan),
        )
        # Track the remaining capped bonus-export bucket (e.g. GloBird ZeroHero
        # Super Export). Intentional battery export beyond this bucket earns
        # only the base FiT (often ~0c) and would have to be re-bought at import
        # price — a loss. When the slot is profitable only because of the bonus,
        # cap intentional battery export to what still fits in the bucket, as
        # the LP does.
        bonus_export_remaining = _remaining_by_group(
            export_group_ids,
            export_caps_by_group,
            export_bonus_cap_kwh,
        )
        soc_tracker = soc_0
        for spread, t, net_load in spreads:
            if manual_control_slots[t] is not None:
                continue
            max_grid_export_kw = _max_grid_export_kw(t)
            battery_export_allowed = (
                allow_battery_export[t] and not below_optimizer_reserve
            )
            export_profitable_slot = (
                battery_export_allowed
                and _economic_export_slot(t)
            )
            priority_export_slot = battery_export_allowed and _priority_export_slot(t)
            cost_neutral_export_slot = (
                battery_export_allowed and _cost_neutral_export_slot(t)
            )
            initial_solar_export_slot = (
                t in initial_solar_slots
                and battery_export_allowed
                and acquisition_cost_kwh > 0
                and effective_export_prices[t] < effective_acquisition_costs[t]
                and initial_solar_remaining_kwh > 1e-9
            )
            self_consumption_value_slot = (
                not battery_export_allowed
                and import_prices[t] > export_prices[t]
                and (
                    acquisition_cost_kwh <= 0
                    or import_prices[t] >= acquisition_cost_kwh
                )
            )
            if (
                (
                    export_profitable_slot
                )
                or cost_neutral_export_slot
                or initial_solar_export_slot
                or self_consumption_value_slot
            ):
                forced_export_slot = initial_solar_export_slot or cost_neutral_export_slot or (
                    export_profitable_slot
                )
                # Profitable to discharge; cap to home load when battery export
                # is not explicitly permitted or export is below acquisition cost.
                discharge_limit = self.max_discharge_kw
                if initial_solar_export_slot:
                    discharge_limit = min(
                        discharge_limit,
                        max(0.0, net_load) + initial_solar_remaining_kwh / dt,
                    )
                if forced_export_slot and self.max_battery_export_kw is not None:
                    discharge_limit = min(
                        discharge_limit,
                        max(0.0, net_load) + self.max_battery_export_kw,
                    )
                if max_grid_export_kw is not None:
                    discharge_limit = min(
                        discharge_limit,
                        max(0.0, net_load + max_grid_export_kw),
                    )
                if (
                    not battery_export_allowed
                    or (
                        not priority_export_slot
                        and not cost_neutral_export_slot
                        and acquisition_cost_kwh > 0
                        and effective_export_prices[t] < effective_acquisition_costs[t]
                    )
                ):
                    discharge_limit = min(discharge_limit, max(0.0, net_load))
                # Bonus-cap guard: when this slot is profitable to export only
                # because of the capped bonus (base FiT alone would not be), cap
                # intentional battery export (discharge above home load) to the
                # bonus bucket still remaining.
                bonus_only_profitable = (
                    forced_export_slot
                    and export_bonus_prices[t] > 0
                    and not self._is_export_profitable(
                        export_prices[t],
                        import_prices[t],
                        acquisition_cost_kwh,
                        effective_acquisition_costs[t],
                    )
                )
                if bonus_only_profitable:
                    intentional_export_room_kw = (
                        _remaining_for(bonus_export_remaining, export_group_ids, t)
                        / dt
                    )
                    discharge_limit = min(
                        discharge_limit,
                        max(0.0, net_load) + max(0.0, intentional_export_room_kw),
                    )
                discharge_floor = (
                    _future_export_protection_floor(t)
                    if forced_export_slot
                    else self_consumption_floor
                )
                discharge_room = (
                    min(soc_tracker, manual_soc_before[t]) - discharge_floor
                ) * cap * eff / dt
                discharge_kw = min(discharge_limit, max(0, discharge_room))
                if discharge_kw > 0.01:
                    actions[t] = (0.0, discharge_kw)
                    soc_tracker -= discharge_kw * dt / (eff * cap)
                    if initial_solar_export_slot:
                        initial_solar_remaining_kwh = max(
                            0.0,
                            initial_solar_remaining_kwh
                            - max(0.0, discharge_kw - max(0.0, net_load)) * dt,
                        )
                    if bonus_only_profitable:
                        intentional_export_kw = max(0.0, discharge_kw - max(0.0, net_load))
                        _consume_for(
                            bonus_export_remaining,
                            export_group_ids,
                            t,
                            intentional_export_kw * dt,
                        )

        # Pass 2: buy only the energy that can avoid a strictly more expensive
        # future import. The previous greedy fallback filled every available
        # slot to the battery ceiling, which created mandatory and uneconomic
        # top-ups whenever HiGHS was unavailable.
        remaining_load_kwh = [
            max(
                0.0,
                max(0.0, load[idx] - solar[idx])
                - actions.get(idx, (0.0, 0.0))[1],
            )
            * dt
            for idx in range(n)
        ]
        base_discharge_kw = [
            actions.get(idx, (0.0, 0.0))[1]
            for idx in range(n)
        ]

        # Split future household demand into its rebated and ordinary marginal
        # values. A capped ZeroCharge-style rebate makes only the covered kWh
        # cheap; treating every future kWh at the raw retail tariff can make the
        # fallback buy energy now to avoid a later import that would cost zero.
        remaining_rebated_load_kwh = [0.0] * n
        remaining_standard_load_kwh = list(remaining_load_kwh)
        import_bonus_remaining = _remaining_by_group(
            import_group_ids,
            import_caps_by_group,
            import_bonus_cap_kwh,
        )
        for idx in range(n):
            if import_bonus_prices[idx] <= 0:
                continue
            group_remaining_kwh = _remaining_for(
                import_bonus_remaining, import_group_ids, idx
            )
            if group_remaining_kwh <= 1e-9:
                continue
            covered_kwh = min(
                remaining_standard_load_kwh[idx],
                group_remaining_kwh,
            )
            remaining_rebated_load_kwh[idx] = covered_kwh
            remaining_standard_load_kwh[idx] -= covered_kwh
            _consume_for(
                import_bonus_remaining,
                import_group_ids,
                idx,
                covered_kwh,
            )

        initial_rebated_load_kwh = list(remaining_rebated_load_kwh)
        import_bonus_cap_total_kwh = sum(
            import_caps_by_group.values()
        ) if import_caps_by_group and any(import_group_ids) else max(
            0.0, float(import_bonus_cap_kwh or 0.0)
        )
        bonus_charge_consumed_by_group: dict[str, float] = {}

        # Describe still-available future battery-to-grid output. Pass 1 can
        # spend energy already present at the start of the horizon; these
        # buckets let pass 2 buy additional energy only when a later export
        # pays for the complete round trip. Bonus output is kept separate so a
        # capped provider credit cannot value more export than it settles.
        remaining_bonus_export_kwh = [0.0] * n
        remaining_base_export_kwh = [0.0] * n
        export_bonus_remaining = _remaining_by_group(
            export_group_ids,
            export_caps_by_group,
            export_bonus_cap_kwh,
        )
        for idx in range(n):
            max_grid_export_kw = _max_grid_export_kw(idx)
            solar_surplus_kw = max(0.0, solar[idx] - load[idx])
            if max_grid_export_kw is not None:
                solar_surplus_kw = min(solar_surplus_kw, max_grid_export_kw)

            existing_discharge_kw = actions.get(idx, (0.0, 0.0))[1]
            net_home_kw = max(0.0, load[idx] - solar[idx])
            existing_battery_export_kw = max(
                0.0,
                existing_discharge_kw - net_home_kw,
            )

            slot_export_remaining = _remaining_for(
                export_bonus_remaining, export_group_ids, idx
            )
            if export_bonus_prices[idx] > 0 and slot_export_remaining > 0:
                settled_existing_kwh = min(
                    slot_export_remaining,
                    (solar_surplus_kw + existing_battery_export_kw) * dt,
                )
                _consume_for(
                    export_bonus_remaining,
                    export_group_ids,
                    idx,
                    settled_existing_kwh,
                )

            if not allow_battery_export[idx] or below_optimizer_reserve:
                continue

            battery_export_limit_kw = max(0.0, self.max_discharge_kw - net_home_kw)
            if self.max_battery_export_kw is not None:
                battery_export_limit_kw = min(
                    battery_export_limit_kw,
                    self.max_battery_export_kw,
                )
            if max_grid_export_kw is not None:
                battery_export_limit_kw = min(
                    battery_export_limit_kw,
                    max(0.0, max_grid_export_kw - solar_surplus_kw),
                )
            remaining_output_kwh = max(
                0.0,
                (battery_export_limit_kw - existing_battery_export_kw) * dt,
            )
            if remaining_output_kwh <= 1e-9:
                continue

            bonus_output_kwh = 0.0
            slot_export_remaining = _remaining_for(
                export_bonus_remaining, export_group_ids, idx
            )
            if export_bonus_prices[idx] > 0 and slot_export_remaining > 0:
                bonus_output_kwh = min(
                    remaining_output_kwh,
                    slot_export_remaining,
                )
                _consume_for(
                    export_bonus_remaining,
                    export_group_ids,
                    idx,
                    bonus_output_kwh,
                )
            remaining_bonus_export_kwh[idx] = bonus_output_kwh
            remaining_base_export_kwh[idx] = (
                remaining_output_kwh - bonus_output_kwh
            )

        planned_load_output_kwh = [0.0] * n
        planned_export_output_kwh = [0.0] * n

        def _projected_soc_path(stop: int) -> list[float]:
            """Project assigned actions in time order, including the initial SOC."""
            projected_soc = soc_0
            path = [projected_soc]
            for idx in range(stop):
                charge_kw, discharge_kw = actions.get(idx, (0.0, 0.0))
                charge_kw = min(
                    max(0.0, charge_kw),
                    max(0.0, (1.0 - projected_soc) * cap / (eff * dt)),
                )
                solar_charge_kw = min(
                    charge_kw,
                    max(0.0, solar[idx] - load[idx]),
                )
                grid_charge_kw = max(0.0, charge_kw - solar_charge_kw)
                if (
                    grid_charge_cap_active
                    and manual_control_slots[idx] != "charge"
                ):
                    grid_charge_kw = min(
                        grid_charge_kw,
                        max(0.0, grid_charge_soc_cap - projected_soc)
                        * cap
                        / max(eff * dt, 1e-9),
                    )
                charge_kw = solar_charge_kw + grid_charge_kw
                net_home_kw = max(0.0, load[idx] - solar[idx])
                if (
                    disable_idle
                    and manual_control_slots[idx] is None
                    and charge_kw <= 0.01
                    and discharge_kw <= net_home_kw
                ):
                    discharge_kw = min(self.max_discharge_kw, net_home_kw)
                discharge_floor = self_consumption_floor
                if manual_control_slots[idx] == "export":
                    discharge_floor = self_consumption_floor
                elif (
                    discharge_kw > net_home_kw + 0.001
                    and allow_battery_export[idx]
                    and not below_optimizer_reserve
                ):
                    discharge_floor = _future_export_protection_floor(idx)
                discharge_kw = min(
                    max(0.0, discharge_kw),
                    max(
                        0.0,
                        (projected_soc - discharge_floor) * cap * eff / dt,
                    ),
                )
                projected_soc += (
                    charge_kw * eff - discharge_kw / eff
                ) * dt / cap
                projected_soc = max(
                    self_consumption_floor,
                    min(1.0, projected_soc),
                )
                path.append(projected_soc)
            return path

        def _projected_soc_before(slot: int) -> float:
            return _projected_soc_path(slot)[-1]

        # Solar and grid are separate purchasing opportunities. Sorting whole
        # slots by the retail tariff lets an early paid top-up consume demand
        # that later, cheaper solar could have served. Keep source ordering
        # global while retaining chronological eligibility for each output.
        charge_opportunities = [
            (t, solar_only)
            for t in range(n)
            for solar_only in (True, False)
            if not solar_only or solar[t] > load[t]
        ]
        for t, solar_only in sorted(
            charge_opportunities,
            key=lambda item: (
                0
                if import_bonus_cap_total_kwh > 0
                and not item[1]
                and import_bonus_prices[item[0]] > 0
                else 1,
                item[0]
                if import_bonus_cap_total_kwh > 0
                and not item[1]
                and import_bonus_prices[item[0]] > 0
                else (
                    max(0.0, export_prices[item[0]])
                    if item[1] else import_prices[item[0]]
                ),
                item[0],
                not item[1],
            ),
        ):
            existing_charge_kw, existing_discharge_kw = actions.get(t, (0.0, 0.0))
            if manual_control_slots[t] is not None or existing_discharge_kw > 0.0:
                continue
            battery_export_allowed = (
                allow_battery_export[t] and not below_optimizer_reserve
            )
            export_profitable_slot = (
                battery_export_allowed
                and _economic_export_slot(t)
            )
            priority_export_slot = battery_export_allowed and _priority_export_slot(t)
            cost_neutral_export_slot = (
                battery_export_allowed and _cost_neutral_export_slot(t)
            )
            future_self_consumption_value = self._has_future_self_consumption_value(
                t, n, import_prices, solar, load
            )
            if (
                block_battery_charge[t]
                or priority_export_slot
                or cost_neutral_export_slot
                or (
                    export_profitable_slot
                    and not future_self_consumption_value
                )
            ):
                continue
            projected_path = _projected_soc_path(n)
            projected_soc = projected_path[t]
            # Extra energy must fit until its assigned output, not just at
            # purchase time. Otherwise an early purchase displaces cheaper
            # already allocated solar when the battery fills before that load.
            output_headroom_kwh = [0.0] * n
            headroom_kwh = float("inf")
            for future_idx in range(t + 1, n):
                headroom_kwh = min(
                    headroom_kwh,
                    max(0.0, 1.0 - projected_path[future_idx]) * cap * eff,
                )
                output_headroom_kwh[future_idx] = headroom_kwh
            charge_room = (1.0 - projected_soc) * cap / (eff * dt)
            charge_limit = self._charge_limit_kw(
                load[t], solar[t], allow_grid_charge and grid_charge_allowed[t]
            )
            charge_limit = max(
                0.0, min(charge_limit, max(0, charge_room)) - existing_charge_kw,
            )
            if charge_limit <= 0.01:
                continue

            total_charge_input_capacity_kwh = charge_limit * dt
            solar_charge_input_capacity_kwh = min(
                total_charge_input_capacity_kwh,
                max(0.0, solar[t] - load[t] - existing_charge_kw) * dt,
            )
            grid_charge_input_capacity_kwh = max(
                0.0,
                total_charge_input_capacity_kwh
                - solar_charge_input_capacity_kwh,
            )
            if grid_charge_cap_active:
                grid_charge_input_capacity_kwh = min(
                    grid_charge_input_capacity_kwh,
                    max(0.0, grid_charge_soc_cap - projected_soc)
                    * cap
                    / max(eff, 1e-9),
                )
            bonus_input_capacity_kwh = 0.0
            import_group = _group_key(import_group_ids, t)
            import_group_cap = (
                import_caps_by_group.get(import_group, 0.0)
                if import_caps_by_group and any(import_group_ids)
                else import_bonus_cap_total_kwh
            )
            bonus_load_before_or_at_t = sum(
                initial_rebated_load_kwh[idx]
                for idx in range(t + 1)
                if _group_key(import_group_ids, idx) == import_group
            )
            bonus_available_for_charge_kwh = max(
                0.0,
                import_group_cap
                - bonus_load_before_or_at_t
                - bonus_charge_consumed_by_group.get(import_group, 0.0),
            )
            if (
                import_bonus_prices[t] > 0
                and bonus_available_for_charge_kwh > 1e-9
            ):
                bonus_input_capacity_kwh = min(
                    grid_charge_input_capacity_kwh,
                    bonus_available_for_charge_kwh,
                )
            charge_tiers = []
            if solar_only and solar_charge_input_capacity_kwh > 1e-9:
                charge_tiers.append((
                    max(0.0, export_prices[t]),
                    solar_charge_input_capacity_kwh,
                    False,
                    False,
                ))
            if not solar_only and bonus_input_capacity_kwh > 1e-9:
                charge_tiers.append((
                    max(0.0, import_prices[t] - import_bonus_prices[t]),
                    bonus_input_capacity_kwh,
                    True,
                    True,
                ))
            base_input_capacity_kwh = (
                grid_charge_input_capacity_kwh - bonus_input_capacity_kwh
            )
            if not solar_only and base_input_capacity_kwh > 1e-9:
                charge_tiers.append((
                    import_prices[t],
                    base_input_capacity_kwh,
                    False,
                    True,
                ))
            charge_tiers.sort(key=lambda tier: tier[0])

            charged_input_kwh = 0.0
            for (
                marginal_import_price,
                tier_input_kwh,
                uses_bonus,
                uses_grid,
            ) in charge_tiers:
                delivered_capacity_kwh = tier_input_kwh * eff * eff
                delivered_kwh = 0.0
                # Allocate the charge to the highest-value future output,
                # whether that output avoids a household import or funds an
                # intentional battery export.
                candidates: list[tuple[float, int, str]] = []
                for future_idx in range(t + 1, n):
                    if remaining_rebated_load_kwh[future_idx] > 1e-9:
                        candidates.append((
                            max(
                                0.0,
                                import_prices[future_idx]
                                - import_bonus_prices[future_idx],
                            ),
                            future_idx,
                            "rebated_load",
                        ))
                    if remaining_standard_load_kwh[future_idx] > 1e-9:
                        candidates.append((
                            import_prices[future_idx],
                            future_idx,
                            "standard_load",
                        ))
                    if remaining_bonus_export_kwh[future_idx] > 1e-9:
                        candidates.append((
                            export_prices[future_idx]
                            + export_bonus_prices[future_idx],
                            future_idx,
                            "bonus_export",
                        ))
                    if remaining_base_export_kwh[future_idx] > 1e-9:
                        candidates.append((
                            export_prices[future_idx],
                            future_idx,
                            "base_export",
                        ))

                candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
                for future_value, future_idx, kind in candidates:
                    if delivered_kwh >= delivered_capacity_kwh - 1e-9:
                        break
                    if (
                        future_value * self.economic_round_trip_efficiency
                        <= marginal_import_price + 0.001
                    ):
                        continue
                    if kind == "rebated_load":
                        remaining_kwh = remaining_rebated_load_kwh[future_idx]
                    elif kind == "standard_load":
                        remaining_kwh = remaining_standard_load_kwh[future_idx]
                    elif kind == "bonus_export":
                        remaining_kwh = remaining_bonus_export_kwh[future_idx]
                    else:
                        remaining_kwh = remaining_base_export_kwh[future_idx]
                    take = min(
                        remaining_kwh,
                        delivered_capacity_kwh - delivered_kwh,
                        max(
                            0.0,
                            output_headroom_kwh[future_idx]
                            - charged_input_kwh * eff * eff
                            - delivered_kwh,
                        ),
                    )
                    if kind == "rebated_load":
                        remaining_rebated_load_kwh[future_idx] -= take
                    elif kind == "standard_load":
                        remaining_standard_load_kwh[future_idx] -= take
                    elif kind == "bonus_export":
                        remaining_bonus_export_kwh[future_idx] -= take
                    else:
                        remaining_base_export_kwh[future_idx] -= take

                    if kind in ("rebated_load", "standard_load"):
                        planned_load_output_kwh[future_idx] += take
                    else:
                        planned_export_output_kwh[future_idx] += take
                    total_discharge_kw = (
                        base_discharge_kw[future_idx]
                        + planned_load_output_kwh[future_idx] / dt
                        + planned_export_output_kwh[future_idx] / dt
                    )
                    if planned_export_output_kwh[future_idx] > 0:
                        total_discharge_kw = max(
                            total_discharge_kw,
                            max(0.0, load[future_idx] - solar[future_idx])
                            + planned_export_output_kwh[future_idx] / dt,
                        )
                    actions[future_idx] = (0.0, total_discharge_kw)
                    delivered_kwh += take

                used_input_kwh = delivered_kwh / max(1e-9, eff * eff)
                charged_input_kwh += used_input_kwh
                if uses_bonus:
                    bonus_charge_consumed_by_group[import_group] = (
                        bonus_charge_consumed_by_group.get(import_group, 0.0)
                        + used_input_kwh
                    )
                    # Canonical settlement applies the cap chronologically.
                    # Earlier battery import therefore displaces an equal
                    # amount of credit previously forecast for later home load.
                    displaced_kwh = used_input_kwh
                    for future_idx in range(t + 1, n):
                        if displaced_kwh <= 1e-9:
                            break
                        if (
                            _group_key(import_group_ids, future_idx)
                            != import_group
                        ):
                            continue
                        move_kwh = min(
                            remaining_rebated_load_kwh[future_idx],
                            displaced_kwh,
                        )
                        if move_kwh <= 0:
                            continue
                        remaining_rebated_load_kwh[future_idx] -= move_kwh
                        remaining_standard_load_kwh[future_idx] += move_kwh
                        displaced_kwh -= move_kwh

            charge_kw = charged_input_kwh / max(1e-9, dt)
            if charge_kw > 0.01:
                actions[t] = (existing_charge_kw + charge_kw, 0.0)

        # Pair below-acquisition priority export with actual future recharge.
        # This is deliberately quantity-aware: a one-kWh cheap/rebated slot can
        # fund one round-trip kWh, not authorize the whole battery to be sold
        # below its modeled acquisition cost.
        paired_bonus_export_remaining = _remaining_by_group(
            export_group_ids,
            export_caps_by_group,
            export_bonus_cap_kwh,
        )
        if any(value > 0 for value in paired_bonus_export_remaining.values()):
            for idx in range(n):
                max_grid_export_kw = _max_grid_export_kw(idx)
                if export_bonus_prices[idx] <= 0:
                    continue
                net_home_kw = max(0.0, load[idx] - solar[idx])
                battery_export_kw = max(
                    0.0,
                    actions.get(idx, (0.0, 0.0))[1] - net_home_kw,
                )
                existing_grid_export_kw = (
                    max(0.0, solar[idx] - load[idx]) + battery_export_kw
                )
                if max_grid_export_kw is not None:
                    existing_grid_export_kw = min(
                        existing_grid_export_kw,
                        max_grid_export_kw,
                    )
                _consume_for(
                    paired_bonus_export_remaining,
                    export_group_ids,
                    idx,
                    existing_grid_export_kw * dt,
                )
        cycle = _SOLVER_CYCLE.get() or {}
        refill_valid_slots = cycle.get("profit_max_refill_valid_slots", ())
        profit_max_paired_exports: set[int] = set()
        for t in range(n):
            max_grid_export_kw = _max_grid_export_kw(t)
            priority_pair = _priority_export_slot(t)
            export_value = effective_export_prices[t] if priority_pair else export_prices[t]
            profit_max_pair = (
                not priority_pair and t < len(refill_valid_slots) and refill_valid_slots[t]
                and allow_battery_export[t] and not below_optimizer_reserve
                and manual_control_slots[t] is None and not _cost_neutral_export_slot(t)
                and export_value > 0.001
            )
            if (
                not (priority_pair or profit_max_pair)
                or acquisition_cost_kwh <= 0
                or export_value + 1e-9 >= effective_acquisition_costs[t]
                or (priority_pair and future_priority_recharge_cost[t] > export_value + 1e-9)
            ):
                continue

            net_home_kw = max(0.0, load[t] - solar[t])
            existing_discharge_kw = actions.get(t, (0.0, 0.0))[1]
            if existing_discharge_kw > net_home_kw + 0.001:
                # Already backed by an earlier charge allocation.
                continue

            projected_soc = _projected_soc_before(t)
            export_floor = max(
                optimizer_reserve,
                self._configured_export_reserve_floor_for_range(t, t + 1),
            )
            available_output_kwh = max(
                0.0,
                (projected_soc - export_floor) * cap * eff
                - net_home_kw * dt,
            )
            battery_export_limit_kw = max(0.0, self.max_discharge_kw - net_home_kw)
            if self.max_battery_export_kw is not None:
                battery_export_limit_kw = min(
                    battery_export_limit_kw,
                    self.max_battery_export_kw,
                )
            if max_grid_export_kw is not None:
                solar_surplus_kw = max(0.0, solar[t] - load[t])
                battery_export_limit_kw = min(
                    battery_export_limit_kw,
                    max(0.0, max_grid_export_kw - solar_surplus_kw),
                )
            max_paired_output_kwh = min(
                available_output_kwh,
                battery_export_limit_kw * dt,
            )

            base_export_can_fund_recharge = (
                export_prices[t] + 1e-9 >= future_priority_recharge_cost[t]
            )
            bonus_only_pair = (
                priority_pair and export_bonus_prices[t] > 0
                and not base_export_can_fund_recharge
            )
            if bonus_only_pair:
                max_paired_output_kwh = min(
                    max_paired_output_kwh,
                    _remaining_for(
                        paired_bonus_export_remaining,
                        export_group_ids,
                        t,
                    ),
                )
            if max_paired_output_kwh <= 1e-9:
                continue

            remaining_output_kwh = max_paired_output_kwh
            paired_output_kwh = 0.0
            projected_path = _projected_soc_path(n) if profit_max_pair else ()
            for recharge_idx in range(t + 1, n):
                before_refill = recharge_idx - 1
                if (projected_path and import_prices[before_refill] > export_value
                        and load[before_refill] > solar[before_refill]):
                    # Protect the higher-value load before this refill arrives.
                    home_margin_kwh = max(
                        0.0, (projected_path[recharge_idx] - self_consumption_floor) * cap * eff,
                    )
                    remaining_output_kwh = min(remaining_output_kwh, home_margin_kwh)
                if remaining_output_kwh <= 1e-9:
                    break
                can_grid_refill = allow_grid_charge and grid_charge_allowed[recharge_idx]
                if block_battery_charge[recharge_idx] or (priority_pair and not can_grid_refill):
                    continue
                if profit_max_pair and (not refill_valid_slots[recharge_idx]
                                        or manual_control_slots[recharge_idx] is not None
                                        or priority_export_slots[recharge_idx]):
                    continue
                existing_charge_kw, future_discharge_kw = actions.get(
                    recharge_idx,
                    (0.0, 0.0),
                )
                if future_discharge_kw > 0:
                    continue
                charge_limit_kw = self._charge_limit_kw(
                    load[recharge_idx],
                    solar[recharge_idx],
                    can_grid_refill,
                )
                available_charge_input_kwh = max(
                    0.0,
                    (charge_limit_kw - existing_charge_kw) * dt,
                )
                if available_charge_input_kwh <= 1e-9:
                    continue

                solar_charge_input_kwh = min(
                    available_charge_input_kwh,
                    max(
                        0.0,
                        solar[recharge_idx]
                        - load[recharge_idx]
                        - existing_charge_kw,
                    )
                    * dt,
                )
                grid_charge_input_kwh = (
                    max(0.0, available_charge_input_kwh - solar_charge_input_kwh)
                    if can_grid_refill else 0.0
                )
                if grid_charge_cap_active:
                    projected_soc = _projected_soc_before(recharge_idx)
                    existing_solar_charge_kw = min(
                        existing_charge_kw,
                        max(0.0, solar[recharge_idx] - load[recharge_idx]),
                    )
                    existing_grid_input_kwh = max(
                        0.0,
                        existing_charge_kw - existing_solar_charge_kw,
                    ) * dt
                    grid_charge_input_kwh = min(
                        grid_charge_input_kwh,
                        max(
                            0.0,
                            max(0.0, grid_charge_soc_cap - projected_soc)
                            * cap
                            / max(eff, 1e-9)
                            - existing_grid_input_kwh,
                        ),
                    )

                recharge_group = _group_key(import_group_ids, recharge_idx)
                recharge_group_cap = (
                    import_caps_by_group.get(recharge_group, 0.0)
                    if import_caps_by_group and any(import_group_ids)
                    else import_bonus_cap_total_kwh
                )
                bonus_load_before_or_at_slot = sum(
                    initial_rebated_load_kwh[idx]
                    for idx in range(recharge_idx + 1)
                    if _group_key(import_group_ids, idx) == recharge_group
                )
                bonus_available_kwh = max(
                    0.0,
                    recharge_group_cap
                    - bonus_load_before_or_at_slot
                    - bonus_charge_consumed_by_group.get(recharge_group, 0.0),
                )
                bonus_capacity_kwh = 0.0
                if import_bonus_prices[recharge_idx] > 0:
                    bonus_capacity_kwh = min(
                        grid_charge_input_kwh,
                        bonus_available_kwh,
                    )
                recharge_tiers = []
                if solar_charge_input_kwh > 1e-9:
                    recharge_tiers.append((
                        max(0.0, effective_export_prices[recharge_idx]
                            if profit_max_pair else export_prices[recharge_idx]),
                        solar_charge_input_kwh,
                        False,
                        False,
                    ))
                if bonus_capacity_kwh > 1e-9:
                    recharge_tiers.append((
                        max(
                            0.0,
                            import_prices[recharge_idx]
                            - import_bonus_prices[recharge_idx],
                        ),
                        bonus_capacity_kwh,
                        True,
                        True,
                    ))
                raw_capacity_kwh = grid_charge_input_kwh - bonus_capacity_kwh
                if raw_capacity_kwh > 1e-9:
                    recharge_tiers.append((
                        import_prices[recharge_idx],
                        raw_capacity_kwh,
                        False,
                        True,
                    ))
                recharge_tiers.sort(key=lambda tier: tier[0])

                added_input_kwh = 0.0
                for (
                    marginal_price,
                    tier_input_kwh,
                    uses_bonus,
                    uses_grid,
                ) in recharge_tiers:
                    if (
                        marginal_price
                        >= export_value * self.economic_round_trip_efficiency - 0.001
                    ):
                        continue
                    take_input_kwh = min(
                        tier_input_kwh,
                        remaining_output_kwh / max(eff * eff, 1e-9),
                    )
                    if take_input_kwh <= 1e-9:
                        continue
                    added_input_kwh += take_input_kwh
                    replaced_output_kwh = take_input_kwh * eff * eff
                    remaining_output_kwh -= replaced_output_kwh
                    paired_output_kwh += replaced_output_kwh
                    if uses_bonus:
                        bonus_charge_consumed_by_group[recharge_group] = (
                            bonus_charge_consumed_by_group.get(recharge_group, 0.0)
                            + take_input_kwh
                        )
                        displaced_kwh = take_input_kwh
                        for future_idx in range(recharge_idx + 1, n):
                            if displaced_kwh <= 1e-9:
                                break
                            if (
                                _group_key(import_group_ids, future_idx)
                                != recharge_group
                            ):
                                continue
                            move_kwh = min(
                                remaining_rebated_load_kwh[future_idx],
                                displaced_kwh,
                            )
                            remaining_rebated_load_kwh[future_idx] -= move_kwh
                            remaining_standard_load_kwh[future_idx] += move_kwh
                            displaced_kwh -= move_kwh
                if added_input_kwh > 1e-9:
                    actions[recharge_idx] = (
                        existing_charge_kw + added_input_kwh / dt,
                        0.0,
                    )

            if paired_output_kwh <= 0.001:
                continue
            actions[t] = (
                0.0,
                net_home_kw + paired_output_kwh / dt,
            )
            if profit_max_pair:
                profit_max_paired_exports.add(t)
            if bonus_only_pair:
                _consume_for(
                    paired_bonus_export_remaining,
                    export_group_ids,
                    t,
                    paired_output_kwh,
                )

        # Now compute grid flows in time order. The two price-priority passes
        # above track SOC in assignment order, not chronological order, so an
        # assigned action can exceed the room actually available at its real
        # time (e.g. a charge scheduled before a full battery drains, or a
        # discharge of energy not yet charged). Clamp each action to the SOC
        # physically available now so the emitted schedule — and the grid flows
        # / predicted cost derived from it — cannot overcharge a full battery
        # or discharge energy that is not there.
        pre_window_deadline = None
        pre_window_effective_target = None
        if (
            allow_grid_charge
            and self.pre_window_slot is not None
            and 0 < self.pre_window_slot <= n
            and self.pre_window_soc_target > 0.0
        ):
            pre_window_deadline = self.pre_window_slot

            def _deadline_charge_soc(
                start_idx: int,
                start_soc: float,
                *,
                planned_only: bool,
            ) -> float:
                """Project physically available or already planned deadline charge."""
                projected_soc = start_soc
                for future_idx in range(start_idx, pre_window_deadline):
                    priority_export_slot = _priority_export_slot(future_idx)
                    export_profitable_slot = (
                        allow_battery_export[future_idx]
                        and not below_optimizer_reserve
                        and _economic_export_slot(future_idx)
                    )
                    future_self_consumption_value = (
                        self._has_future_self_consumption_value(
                            future_idx,
                            n,
                            import_prices,
                            solar,
                            load,
                        )
                    )
                    if (
                        block_battery_charge[future_idx]
                        or priority_export_slot
                        or (
                            export_profitable_slot
                            and not future_self_consumption_value
                        )
                    ):
                        continue

                    solar_surplus_kw = max(
                        0.0,
                        solar[future_idx] - load[future_idx],
                    )
                    if planned_only:
                        planned_charge_kw, planned_discharge_kw = actions.get(
                            future_idx,
                            (0.0, 0.0),
                        )
                        charge_limit_kw = (
                            0.0
                            if planned_discharge_kw > 0.0
                            else min(
                                self.max_charge_kw,
                                max(planned_charge_kw, solar_surplus_kw),
                            )
                        )
                    else:
                        charge_limit_kw = self._charge_limit_kw(
                            load[future_idx],
                            solar[future_idx],
                            allow_grid_charge
                            and grid_charge_allowed[future_idx],
                        )

                    charge_limit_kw = min(
                        charge_limit_kw,
                        max(
                            0.0,
                            (1.0 - projected_soc) * cap / (eff * dt),
                        ),
                    )
                    solar_charge_kw = min(charge_limit_kw, solar_surplus_kw)
                    grid_charge_kw = max(
                        0.0,
                        charge_limit_kw - solar_charge_kw,
                    )
                    if grid_charge_cap_active:
                        grid_charge_kw = min(
                            grid_charge_kw,
                            max(0.0, grid_charge_soc_cap - projected_soc)
                            * cap
                            / max(eff * dt, 1e-9),
                        )
                    projected_soc += (
                        solar_charge_kw + grid_charge_kw
                    ) * eff * dt / cap
                    projected_soc = min(1.0, projected_soc)
                return projected_soc

            max_reachable = _deadline_charge_soc(0, soc_0, planned_only=False)
            reachability_margin = (
                PRE_WINDOW_REACHABLE_TARGET_MARGIN_SOC
                if self.pre_window_soc_target <= max_reachable + 1e-9
                else PRE_WINDOW_REACHABILITY_MARGIN_SOC
            )
            pre_window_effective_target = min(
                self.pre_window_soc_target,
                max_reachable - reachability_margin,
            )

        future_export_budget_remaining_kwh = max(
            0.0,
            (
                soc_0
                - max(future_export_protection_floor_slots, default=0.0)
            )
            * cap
            * eff,
        )
        future_solar_reservation_active = any(
            solar[t] > load[t] + 1e-9
            and not block_battery_charge[t]
            and any(future_reservation_slots[t + 1:])
            for t in range(n)
        )
        soc = soc_0
        for t in range(n):
            max_grid_export_kw = _max_grid_export_kw(t)
            previous_ev_power_kw = ev_load_kw[t]
            ev_slot = _fallback_ev_slot_policy(
                ev_policy["vehicles"],
                ev_running,
                t,
                soc=soc,
                solar_kw=solar[t],
                house_load_kw=house_load[t],
                capacity_kwh=cap,
                efficiency=eff,
                dt_hours=dt,
                max_discharge_kw=self.max_discharge_kw,
                natural_floor_soc=self_consumption_floor,
                paid_import=import_prices[t] > 0,
            )
            ev_power_kw = float(ev_slot["load_kw"])
            ev_floor = float(ev_slot["battery_floor_soc"])
            for vehicle_id, allocation in ev_slot["vehicles"].items():
                ev_charge_by_vehicle_kw[vehicle_id][t] = allocation["load"]
                for source in ("grid", "solar", "battery"):
                    ev_source_by_vehicle_kw[vehicle_id][source][t] = allocation[
                        source
                    ]
            load[t] = max(
                0.0,
                load[t] - previous_ev_power_kw + ev_power_kw,
            )
            ev_load_kw[t] = ev_power_kw
            net_load = load[t] - solar[t]
            charge_kw, discharge_kw = actions.get(t, (0.0, 0.0))
            manual_mode = manual_control_slots[t]
            if manual_mode == "charge":
                charge_kw = min(
                    self._charge_limit_kw(load[t], solar[t], True),
                    max(0.0, required_charge_kw[t]),
                )
                discharge_kw = 0.0
            elif manual_mode == "export":
                charge_kw = 0.0
                discharge_kw = min(
                    self.max_discharge_kw,
                    max(0.0, required_discharge_kw[t]),
                )
                if self.max_battery_export_kw is not None:
                    discharge_kw = min(
                        discharge_kw,
                        max(0.0, net_load) + self.max_battery_export_kw,
                    )
                if max_grid_export_kw is not None:
                    discharge_kw = min(
                        discharge_kw,
                        max(0.0, net_load + max_grid_export_kw),
                    )
            elif manual_mode == "idle":
                charge_kw = 0.0
                discharge_kw = 0.0
            elif manual_mode == "self_use":
                charge_kw = min(
                    self.max_charge_kw,
                    max(0.0, -net_load),
                )
                discharge_kw = min(
                    self.max_discharge_kw,
                    max(0.0, net_load),
                )

            if (
                disable_idle
                and manual_mode is None
                and charge_kw <= 0.01
                and discharge_kw <= max(0.0, net_load)
            ):
                # A partially funded household output still emits native
                # self-consumption, which serves the full load. Project that
                # draw before applying floors and deadline protection below.
                discharge_kw = min(self.max_discharge_kw, max(0.0, net_load))

            max_charge_room_kw = max(0.0, (1.0 - soc) * cap / (eff * dt))
            charge_kw = min(charge_kw, max_charge_room_kw)
            discharge_floor = self_consumption_floor
            if ev_power_kw > 1e-9:
                discharge_floor = max(discharge_floor, ev_floor)
            if manual_mode == "export":
                discharge_floor = self._natural_self_consumption_floor(soc_0)
            if discharge_kw > 0:
                battery_export_allowed = (
                    allow_battery_export[t] and not below_optimizer_reserve
                )
                export_profitable_slot = (
                    battery_export_allowed
                    and _economic_export_slot(t)
                )
                priority_export_slot = battery_export_allowed and _priority_export_slot(t)
                if (
                    manual_mode != "export"
                    and (priority_export_slot or export_profitable_slot)
                ):
                    discharge_floor = _future_export_protection_floor(t)
                if t in profit_max_paired_exports:
                    discharge_floor = max(discharge_floor, _future_export_protection_floor(t))
            original_discharge_kw = discharge_kw
            if (
                manual_mode is None
                and pre_window_effective_target is not None
                and pre_window_deadline is not None
                and t < pre_window_deadline
            ):
                soc_after_charge = min(
                    1.0,
                    soc + charge_kw * eff * dt / cap,
                )
                low_soc = discharge_floor
                high_soc = soc_after_charge
                for _ in range(24):
                    candidate_soc = (low_soc + high_soc) / 2.0
                    if (
                        _deadline_charge_soc(
                            t + 1,
                            candidate_soc,
                            planned_only=True,
                        )
                        >= pre_window_effective_target
                    ):
                        high_soc = candidate_soc
                    else:
                        low_soc = candidate_soc
                discharge_floor = max(discharge_floor, high_soc)
            max_discharge_room_kw = max(
                0.0, (soc - discharge_floor) * cap * eff / dt
            )
            discharge_kw = min(discharge_kw, max_discharge_room_kw)
            if ev_power_kw > 1e-9:
                if ev_slot["preserve_home_battery"]:
                    discharge_kw = 0.0
                else:
                    house_deficit_kw = max(
                        0.0, house_load[t] - solar[t]
                    )
                    ev_battery_kw = min(
                        ev_power_kw,
                        float(ev_slot["battery_allowed_kw"]),
                    )
                    discharge_kw = min(
                        discharge_kw,
                        house_deficit_kw + ev_battery_kw,
                    )
            if (
                manual_mode is None
                and future_reservation_slots[t]
                and not future_solar_reservation_active
            ):
                net_home_kw = max(0.0, net_load)
                discharge_kw = min(
                    discharge_kw,
                    net_home_kw
                    + future_export_budget_remaining_kwh / max(dt, 1e-9),
                )
                future_export_budget_remaining_kwh = max(
                    0.0,
                    future_export_budget_remaining_kwh
                    - max(0.0, discharge_kw - net_home_kw) * dt,
                )
            if (
                manual_mode is None
                and discharge_kw + 1e-6 < original_discharge_kw
                and discharge_kw
                <= max(0.0, net_load) + ACTION_THRESHOLD_W / 1000.0
            ):
                # A clipped natural-use discharge is not an executable partial
                # mode; emit a zero-discharge idle candidate instead.
                discharge_kw = 0.0

            battery_charge[t] = charge_kw
            battery_discharge[t] = discharge_kw

            # Power balance: grid_import + solar + discharge = load + grid_export + charge
            net_grid = net_load + charge_kw - discharge_kw
            if net_grid > 0:
                grid_import[t] = net_grid
            else:
                export_kw = -net_grid
                if max_grid_export_kw is not None:
                    export_kw = min(export_kw, max_grid_export_kw)
                if self.max_battery_export_kw is not None:
                    solar_surplus_kw = max(0.0, solar[t] - load[t])
                    export_kw = min(export_kw, solar_surplus_kw + self.max_battery_export_kw)
                grid_export[t] = export_kw

            soc += (charge_kw * eff - discharge_kw / eff) * dt / cap
            soc = max(self_consumption_floor, min(1.0, soc))

        # Build schedule
        free_import_command_slots = self._quota_backed_free_import_command_slots(
            import_prices,
            import_bonus_prices,
            import_bonus_cap_kwh,
            solar,
            load,
        )
        schedule = self._build_schedule(
            n, grid_import, grid_export, battery_charge, battery_discharge,
            solar, house_load, soc_0, import_prices, effective_export_prices,
            block_battery_charge,
            schedule_timestamps,
            allow_grid_charge,
            grid_charge_allowed,
            priority_export_slots,
            disable_idle,
            free_import_command_slots,
            profit_max_solar_export_slots,
            manual_control_slots,
            ev_charge_kw=ev_load_kw,
            future_export_source_floor_slots=(
                future_export_protection_floor_slots
                if future_solar_reservation_active else None
            ),
            required_charge_kw=(
                required_charge_kw if future_solar_reservation_active else None
            ),
        )

        candidate_schedule = schedule
        if cost_neutral_plan is not None:
            import_basis_schedule, _ = self.enforce_cost_neutral_schedule(
                candidate_schedule,
                export_prices=export_prices,
                solar=solar,
                load=house_load,
                earnings_cap=None,
                cost_neutral_slots=cost_neutral_slots,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
                export_bonus_group_ids=self._quota_export_group_ids,
                export_bonus_caps_by_group=self._quota_export_caps_by_group,
                cost_neutral_plan=cost_neutral_plan,
                prefer_higher_prices=True,
            )
        else:
            import_basis_schedule = candidate_schedule
        provisional_grid_import, _ = self._grid_flows_from_schedule(
            import_basis_schedule,
            n,
            solar,
            house_load,
        )
        effective_cost_neutral_caps = (
            self._cost_neutral_effective_earnings_caps_by_day(
                grid_import_kw=provisional_grid_import,
                import_prices=import_prices,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
                plan=cost_neutral_plan,
                schedule=import_basis_schedule,
                solar=solar,
                load=house_load,
                export_prices=export_prices,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
            )
        )
        planned_cost_neutral_by_day: dict[str, float] = {}
        schedule, _ = self.enforce_cost_neutral_schedule(
            candidate_schedule,
            export_prices=export_prices,
            solar=solar,
            load=house_load,
            earnings_cap=None,
            cost_neutral_slots=cost_neutral_slots,
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            export_bonus_group_ids=self._quota_export_group_ids,
            export_bonus_caps_by_group=self._quota_export_caps_by_group,
            cost_neutral_plan=cost_neutral_plan,
            earnings_caps_by_day=effective_cost_neutral_caps,
            planned_earnings_by_day=planned_cost_neutral_by_day,
            prefer_higher_prices=True,
        )

        grid_import, grid_export = self._grid_flows_from_schedule(
            schedule,
            n,
            solar,
            house_load,
        )

        # Calculate costs for first 24 hours only (display as daily cost)
        n_24h = min(n, int(24 * 60 / self.interval_minutes))
        bonus_import = [0.0] * n
        import_bonus_remaining = _remaining_by_group(
            import_group_ids,
            import_caps_by_group,
            import_bonus_cap_kwh,
        )
        if any(value > 0 for value in import_bonus_remaining.values()):
            for t in range(n):
                if import_bonus_prices[t] <= 0:
                    continue
                slot_remaining = _remaining_for(
                    import_bonus_remaining, import_group_ids, t
                )
                bonus_kw = min(grid_import[t], slot_remaining / dt)
                bonus_import[t] = bonus_kw
                _consume_for(
                    import_bonus_remaining,
                    import_group_ids,
                    t,
                    bonus_kw * dt,
                )
        bonus_export = [0.0] * n
        bonus_remaining = _remaining_by_group(
            export_group_ids,
            export_caps_by_group,
            export_bonus_cap_kwh,
        )
        if any(value > 0 for value in bonus_remaining.values()):
            for t in range(n):
                if export_bonus_prices[t] <= 0:
                    continue
                slot_remaining = _remaining_for(
                    bonus_remaining, export_group_ids, t
                )
                bonus_kw = min(grid_export[t], slot_remaining / dt)
                bonus_export[t] = bonus_kw
                _consume_for(
                    bonus_remaining,
                    export_group_ids,
                    t,
                    bonus_kw * dt,
                )
        predicted_cost = sum(
            import_prices[t] * grid_import[t] * dt
            - import_bonus_prices[t] * bonus_import[t] * dt
            - export_prices[t] * grid_export[t] * dt
            - export_bonus_prices[t] * bonus_export[t] * dt
            for t in range(n_24h)
        )
        baseline_cost = self._calculate_baseline_cost(
            n_24h,
            import_prices,
            export_prices,
            solar,
            load,
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            import_bonus_prices=import_bonus_prices,
            import_bonus_cap_kwh=import_bonus_cap_kwh,
        )

        schedule.predicted_cost = round(predicted_cost, 2)
        schedule.predicted_savings = round(baseline_cost - predicted_cost, 2)
        reserve_recommendation = self._build_reserve_recommendation(
            schedule,
            solar,
            load,
        )

        acquisition_blocked_slots = sum(
            1
            for t in range(n)
            if allow_battery_export[t]
            and not _cost_neutral_export_slot(t)
            and t not in profit_max_paired_exports
            and acquisition_cost_kwh > 0
            and effective_export_prices[t] < effective_acquisition_costs[t]
        )
        active_export_constraint_reasons = []
        if any(future_reservation_slots):
            active_export_constraint_reasons.append(
                "future_self_consumption_energy_reservation"
            )
        if acquisition_blocked_slots:
            active_export_constraint_reasons.append("acquisition_cost")
        lp_stats: dict[str, Any] = {
            "battery_export_constraints": {
                "active_reasons": active_export_constraint_reasons,
                "future_reservation_active": any(future_reservation_slots),
                "future_reservation_periods": sum(future_reservation_slots),
                "future_reserved_kwh": round(
                    max(
                        (
                            future_self_consumption_reservations[t]
                            for t in range(n)
                            if future_reservation_slots[t]
                        ),
                        default=0.0,
                    ),
                    6,
                ),
                "future_protected_energy_kwh": round(
                    max(future_export_protection_floor_slots, default=0.0) * cap,
                    6,
                ),
                "future_export_budget_kwh": round(
                    max(
                        0.0,
                        (
                            soc_0
                            - max(
                                future_export_protection_floor_slots,
                                default=0.0,
                            )
                        )
                        * cap
                        * eff,
                    ),
                    6,
                ),
                "future_planned_export_kwh": round(
                    sum(
                        max(0.0, schedule.battery_export_w[t])
                        / 1000.0
                        * dt
                        for t in range(n)
                        if future_reservation_slots[t]
                    ),
                    6,
                ),
                "future_solar_budget_active": future_solar_reservation_active,
                "acquisition_blocked_periods": acquisition_blocked_slots,
            }
        }
        if cost_neutral_plan is not None:
            lp_stats.update({
                "cost_neutral_earnings_caps_by_day": {
                    day: round(value, 6)
                    for day, value in effective_cost_neutral_caps.items()
                },
                "cost_neutral_baseline_earnings_caps_by_day": {
                    day: round(value, 6)
                    for day, value in (
                        cost_neutral_plan.earnings_caps_by_day.items()
                    )
                },
                "cost_neutral_planned_earnings_by_day": {
                    day: round(value, 6)
                    for day, value in planned_cost_neutral_by_day.items()
                },
            })
            current_day = cost_neutral_plan.current_day
            if current_day in effective_cost_neutral_caps:
                lp_stats.update({
                    "cost_neutral_earnings_cap": round(
                        effective_cost_neutral_caps[current_day],
                        6,
                    ),
                    "cost_neutral_baseline_earnings_cap": round(
                        cost_neutral_plan.earnings_caps_by_day[current_day],
                        6,
                    ),
                    "cost_neutral_planned_earnings": round(
                        planned_cost_neutral_by_day.get(current_day, 0.0),
                        6,
                    ),
                })
        return OptimizerResult(
            schedule=schedule,
            solver_used="greedy",
            feasible=True,
            grid_import_w=[v * 1000 for v in grid_import],
            grid_export_w=[v * 1000 for v in grid_export],
            battery_to_grid_w=list(schedule.battery_export_w),
            lp_stats=lp_stats,
            reserve_recommendation=reserve_recommendation,
            future_export_protection_floor_slots=(
                future_export_protection_floor_slots
                if any(future_reservation_slots)
                else None
            ),
            free_import_command_slots=free_import_command_slots,
            ev_charge_by_vehicle_w={
                vehicle_id: [value * 1000 for value in series]
                for vehicle_id, series in ev_charge_by_vehicle_kw.items()
            },
            ev_source_by_vehicle_w={
                vehicle_id: {
                    source: [value * 1000 for value in series]
                    for source, series in sources.items()
                }
                for vehicle_id, sources in ev_source_by_vehicle_kw.items()
            },
        )

    @_record_schedule_stage("schedule_build_time_s")
    def _build_schedule(
        self,
        n: int,
        grid_import: list[float],
        grid_export: list[float],
        battery_charge: list[float],
        battery_discharge: list[float],
        solar: list[float],
        load: list[float],
        soc_0: float,
        import_prices: list[float] | None = None,
        export_prices: list[float] | None = None,
        block_battery_charge: list[bool] | None = None,
        schedule_timestamps: list[datetime] | None = None,
        allow_grid_charge: bool = True,
        grid_charge_allowed: list[bool] | None = None,
        priority_export_slots: list[bool] | None = None,
        disable_idle: bool = False,
        free_import_command_slots: list[bool] | None = None,
        profit_max_solar_export_slots: list[bool] | None = None,
        manual_control_slots: list[str | None] | None = None,
        ev_charge_kw: list[float] | None = None,
        future_export_source_floor_slots: list[float] | None = None,
        required_charge_kw: list[float] | None = None,
        preserve_ev_slots: list[bool] | None = None,
        boost_slot_grid_kw: list[float] | None = None,
        projection_discharge_w: list[float] | None = None,
        grid_ev_hold_slots: list[bool] | None = None,
        grid_only_ev_slots: list[bool] | None = None,
        ev_hold_cutoffs: dict[int, float | None] | None = None,
        ev_hold_candidates: dict[float, float] | None = None,
        battery_export_permission: list[bool] | None = None,
        ev_battery_kw: list[float] | None = None,
        native_ac_output_limit_kw: float | None = None,
        native_ac_input_limit_kw: float | None = None,
    ) -> OptimizationSchedule:
        """
        Map LP solution to battery actions.

        Action mapping:
        - CHARGE: grid → battery. Detected when battery_charge > threshold AND
          grid_import > load (charging from grid, not just from solar excess).
        - EXPORT: battery → grid. Detected when grid_export > threshold AND
          battery_discharge > threshold.
        - IDLE: Hold SOC. Detected when battery is neither charging nor discharging
          significantly, AND there is grid import (home drawing from grid while
          battery holds). Implemented by setting backup reserve = current SOC.
        - SELF_CONSUMPTION: Everything else. Battery charges from solar excess and
          discharges to serve home load naturally.
        """
        dt = self.dt_hours
        eff = self.efficiency
        cap = self.capacity_kwh
        future_stored_energy_kwh = soc_0 * cap
        future_strongest_floor_kwh = (
            max(future_export_source_floor_slots, default=0.0) * cap
            if future_export_source_floor_slots else 0.0
        )
        house_load = load
        # The car is home load. The LP's grid_import already contains its
        # draw, so classifying actions against house-only load misreads an
        # importing car as grid charging, splits export/home service wrong,
        # and walks the SOC of a battery that is really feeding the car as if
        # it were idle. Fold the planned draw in here, once, so every use of
        # ``load`` below is the effective home load. Callers therefore MUST
        # pass house-only load alongside ``ev_charge_kw``.
        if ev_charge_kw and any(value > 1e-9 for value in ev_charge_kw):
            load = [
                base + max(0.0, ev_charge_kw[index])
                if index < len(ev_charge_kw)
                else base
                for index, base in enumerate(load)
            ]
        # Prefer caller-supplied forecast timestamps so displayed actions stay
        # aligned with the price slots that produced them, even if solving
        # crosses a 5-minute boundary in the executor thread.
        if schedule_timestamps:
            now = schedule_timestamps[0]
        else:
            raw_now = dt_util.now()
            now = raw_now.replace(
                minute=(raw_now.minute // self.interval_minutes) * self.interval_minutes,
                second=0, microsecond=0,
            )
        threshold_kw = ACTION_THRESHOLD_W / 1000.0

        block_battery_charge = block_battery_charge or [False] * n
        grid_charge_allowed = grid_charge_allowed or [True] * n
        priority_export_slots = priority_export_slots or [False] * n
        free_import_command_slots = free_import_command_slots or []
        profit_max_solar_export_slots = (
            profit_max_solar_export_slots or [False] * n
        )
        manual_control_slots = manual_control_slots or [None] * n
        # Curtailed PV can make LP round-trip losses free. Project only the
        # net battery flow before lookahead and action selection, otherwise
        # midday PV export can look like a forced battery discharge.
        battery_charge = list(battery_charge)
        battery_discharge = list(battery_discharge)
        for idx in range(min(n, len(battery_charge), len(battery_discharge))):
            if (
                manual_control_slots[idx] is None
                and battery_charge[idx] > 0.0
                and battery_discharge[idx] > 0.0
            ):
                net_kw = battery_charge[idx] - battery_discharge[idx]
                battery_charge[idx] = max(0.0, net_kw)
                battery_discharge[idx] = max(0.0, -net_kw)
        actions = []
        soc = soc_0
        optimizer_reserve = max(0.0, min(1.0, self.backup_reserve))
        self_consumption_floor = self._natural_self_consumption_floor(soc_0)
        grid_charge_soc_cap = max(
            0.0,
            min(1.0, float(getattr(self, "grid_charge_soc_cap", 1.0) or 0.0)),
        )
        grid_charge_cap_active = allow_grid_charge and grid_charge_soc_cap < 0.999

        # Preserve the existing joint EV valuation separately. Only a planned
        # household discharge that later charging cannot cover justifies a
        # home hold. Credit intervening charge to the dearest future use
        # first. A partial top-up need not erase the need for stored energy.
        future_home_use_price = [float("-inf")] * n
        future_joint_price = [float("-inf")] * n if grid_ev_hold_slots else []
        pending_home: list[tuple[float, float]] = []  # (-price, deliverable kWh)
        best_joint_price = float("-inf")
        if import_prices is not None:
            for idx in range(n - 1, -1, -1):
                if future_joint_price:
                    future_joint_price[idx] = best_joint_price
                if pending_home and battery_charge[idx] > 0:
                    # Surplus PV replaces stored energy. A paid refill only
                    # reduces its value to the replacement cost: discharging
                    # and buying it back at the same price wastes energy.
                    grid_kw = min(battery_charge[idx], max(
                        0., grid_import[idx] - max(0., load[idx] - solar[idx]),
                    ))
                    replacement = import_prices[idx] / self.economic_round_trip_efficiency
                    for kw, value in ((battery_charge[idx] - grid_kw, 0.), (grid_kw, replacement)):
                        credit = kw * dt * eff**2
                        while pending_home and credit > 1e-9 and -pending_home[0][0] > value:
                            price, energy = heapq.heappop(pending_home)
                            if energy > credit + 1e-9:
                                heapq.heappush(pending_home, (price, energy - credit))
                            if value > 0.:
                                heapq.heappush(pending_home, (-value, min(credit, energy)))
                            credit -= energy
                if pending_home:
                    future_home_use_price[idx] = -pending_home[0][0]
                if (battery_discharge[idx] > threshold_kw
                        and load[idx] - solar[idx] > threshold_kw
                        and grid_export[idx] <= threshold_kw):
                    best_joint_price = max(best_joint_price, import_prices[idx])
                    # Without an explicit source split, assume the car can
                    # account for its entire draw, not that it is house load.
                    ev_draw = (ev_battery_kw[idx] if ev_battery_kw is not None
                               else load[idx] - house_load[idx])
                    if (house_load[idx] - solar[idx] > threshold_kw
                            and battery_discharge[idx] - ev_draw > threshold_kw):
                        house_kw = min(house_load[idx] - solar[idx], battery_discharge[idx] - ev_draw)
                        heapq.heappush(pending_home, (-import_prices[idx], house_kw * dt))

        # The joint solve already values holding for household demand or export.
        # Distinguish its economically justified EV hold from ordinary standby.
        future_battery_value = future_joint_price.copy()
        if future_battery_value and export_prices is not None:
            best_export_value = float("-inf")
            for idx in range(n - 1, -1, -1):
                future_battery_value[idx] = max(future_battery_value[idx], best_export_value)
                if battery_discharge[idx] > threshold_kw and grid_export[idx] > threshold_kw:
                    best_export_value = max(best_export_value, export_prices[idx])

        # When native PV makes an earlier deadline hold unnecessary, carry
        # that extra recharge into the emitted schedule as well as the check.
        deadline_native_charge_slots: set[int] = set()

        def _home_hold_needed(slot: int, current_soc: float, planned_kwh: float) -> bool:
            # Reserve clipping can leave more stored energy than the solver
            # actually held. Serving this slot from that excess costs nothing.
            draw = min(self.max_discharge_kw, house_load[slot] - solar[slot]) * dt
            if (planned_kwh <= self_consumption_floor * cap + 1e-6
                    or (current_soc * cap - planned_kwh) * eff + 1e-6 >= draw):
                return False
            if current_soc > optimizer_reserve or import_prices is None:
                return True
            # Below the export reserve, a later high price does not imply
            # scarcity. Can the battery cover both loads before an already
            # selected cheaper refill? Don't assume spare capacity through
            # another commitment or invent a new charge window.
            remaining = (current_soc - self_consumption_floor) * cap * eff - draw
            # Do not spend the same spare charge capacity twice when several
            # adjacent holds are converted to natural use in one pass.
            needed = draw + max(0., planned_kwh - current_soc * cap) * eff
            for k in range(slot + 1, n):
                if remaining < -1e-6 or manual_control_slots[k] or (
                    load[k] > house_load[k] + 1e-6 or grid_export[k] > threshold_kw
                ):
                    return True
                remaining -= battery_discharge[k] * dt
                if battery_charge[k] <= threshold_kw:
                    continue
                if remaining < -1e-6:
                    return True
                if grid_import[k] > max(0., load[k] - solar[k]) + threshold_kw:
                    if import_prices[k] >= import_prices[slot] * self.economic_round_trip_efficiency:
                        return True
                    if grid_charge_allowed[k] and not block_battery_charge[k]:
                        spare = self._charge_limit_kw(load[k], solar[k], True) - battery_charge[k]
                        needed -= max(0., spare) * dt * eff**2
                        if needed <= 1e-6:
                            return False
                remaining += battery_charge[k] * dt * eff**2
            return True

        def _future_grid_charge_planned(
            start_idx: int,
            *,
            require_grid_charge_surplus: bool = False,
            minimum_grid_import_price: float | None = None,
        ) -> bool:
            for future_idx in range(start_idx + 1, n):
                if future_idx >= len(battery_charge) or future_idx >= len(grid_import):
                    break
                future_charge_kw = battery_charge[future_idx]
                future_import_kw = grid_import[future_idx]
                if future_charge_kw <= threshold_kw:
                    continue
                if not require_grid_charge_surplus:
                    if (
                        future_idx < len(free_import_command_slots)
                        and free_import_command_slots[future_idx]
                    ) or (
                        not free_import_command_slots
                        and import_prices is not None
                        and future_idx < len(import_prices)
                        and import_prices[future_idx] <= 0.001
                    ):
                        return True
                net_load_kw = max(0.0, load[future_idx] - solar[future_idx])
                if future_import_kw > net_load_kw + threshold_kw:
                    if minimum_grid_import_price is not None:
                        if (
                            import_prices is None
                            or future_idx >= len(import_prices)
                            or import_prices[future_idx]
                            < minimum_grid_import_price - 0.001
                        ):
                            continue
                    return True
            return False

        def _charge_by_time_hold_required(start_idx: int, start_soc: float) -> bool:
            """Return whether natural use now would make the deadline unreachable."""
            if (
                self.pre_window_slot is None
                or start_idx >= self.pre_window_slot
                or self.pre_window_soc_target <= 0.0
                or cap <= 0
                or dt <= 0
            ):
                return False

            deadline = min(n, self.pre_window_slot)
            expanded_native_charge_slots: set[int] = set()

            def _max_reachable_charge_kw(idx: int, projected_soc: float) -> float:
                """Return charge available without changing the projected mode."""
                intentional_export = (
                    grid_export[idx] > threshold_kw
                    and battery_discharge[idx] > threshold_kw
                )
                priority_export_slot = (
                    idx < len(priority_export_slots)
                    and priority_export_slots[idx]
                    and export_prices is not None
                    and idx < len(export_prices)
                    and export_prices[idx] > 0.001
                )
                if (
                    block_battery_charge[idx]
                    or priority_export_slot
                    or intentional_export
                ):
                    return 0.0

                net_load_kw = max(0.0, load[idx] - solar[idx])
                free_import_slot = (
                    (
                        free_import_command_slots[idx]
                        if idx < len(free_import_command_slots)
                        else (
                            import_prices is not None
                            and idx < len(import_prices)
                            and import_prices[idx] <= 0.001
                        )
                    )
                    and allow_grid_charge
                    and grid_charge_allowed[idx]
                )
                planned_charge_mode = free_import_slot or (
                    battery_charge[idx] > threshold_kw
                    and grid_import[idx] > net_load_kw + threshold_kw
                )
                if not planned_charge_mode:
                    planned_charge_kw = max(0.0, battery_charge[idx])
                    if (
                        manual_control_slots[idx] is None
                        and not profit_max_solar_export_slots[idx]
                        and battery_discharge[idx] <= threshold_kw
                    ):
                        # Native self-consumption can absorb unused PV after
                        # earlier household use creates more battery room.
                        # It cannot acquire an unplanned grid-charge command.
                        native_charge_kw = min(
                            self._charge_limit_kw(load[idx], solar[idx], False),
                            max(0.0, 1.0 - projected_soc) * cap / (eff * dt),
                        )
                        if native_charge_kw > planned_charge_kw + 1e-9:
                            expanded_native_charge_slots.add(idx)
                        return native_charge_kw
                    return planned_charge_kw

                charge_limit_kw = self._charge_limit_kw(
                    load[idx],
                    solar[idx],
                    allow_grid_charge and grid_charge_allowed[idx],
                )
                solar_charge_kw = min(
                    charge_limit_kw,
                    max(0.0, solar[idx] - load[idx]),
                )
                grid_charge_kw = max(0.0, charge_limit_kw - solar_charge_kw)
                if grid_charge_cap_active:
                    grid_headroom_kw = (
                        max(0.0, grid_charge_soc_cap - projected_soc)
                        * cap
                        / (eff * dt)
                    )
                    grid_charge_kw = min(grid_charge_kw, grid_headroom_kw)

                battery_headroom_kw = (
                    max(0.0, 1.0 - projected_soc) * cap / (eff * dt)
                )
                return min(
                    charge_limit_kw,
                    solar_charge_kw + grid_charge_kw,
                    battery_headroom_kw,
                )

            projected_soc = start_soc
            for future_idx in range(start_idx, deadline):
                if future_idx == start_idx:
                    net_home_kw = load[future_idx] - solar[future_idx]
                    if net_home_kw > threshold_kw:
                        available_kw = (
                            max(0.0, projected_soc - self_consumption_floor)
                            * cap
                            * eff
                            / dt
                        )
                        charge_future_kw = 0.0
                        discharge_future_kw = min(
                            self.max_discharge_kw,
                            net_home_kw,
                            available_kw,
                        )
                    elif net_home_kw < -threshold_kw:
                        available_kw = (
                            max(0.0, 1.0 - projected_soc) * cap / (eff * dt)
                        )
                        charge_future_kw = min(
                            self.max_charge_kw,
                            -net_home_kw,
                            available_kw,
                        )
                        discharge_future_kw = 0.0
                    else:
                        charge_future_kw = 0.0
                        discharge_future_kw = 0.0
                else:
                    charge_future_kw = _max_reachable_charge_kw(
                        future_idx,
                        projected_soc,
                    )
                    discharge_future_kw = max(0.0, battery_discharge[future_idx])
                    intentional_export = (
                        grid_export[future_idx] > threshold_kw
                        and discharge_future_kw > threshold_kw
                    )
                    if intentional_export:
                        configured_floor = (
                            self._configured_export_reserve_floor_for_range(
                                future_idx,
                                future_idx + 1,
                            )
                        )
                        future_export_floor = max(
                            optimizer_reserve,
                            configured_floor,
                        )
                        export_room_kw = (
                            max(0.0, projected_soc - future_export_floor)
                            * cap
                            * eff
                            / dt
                        )
                        if export_room_kw <= threshold_kw:
                            net_home_kw = max(
                                0.0,
                                load[future_idx] - solar[future_idx],
                            )
                            natural_room_kw = (
                                max(
                                    0.0,
                                    projected_soc - self_consumption_floor,
                                )
                                * cap
                                * eff
                                / dt
                            )
                            discharge_future_kw = min(
                                self.max_discharge_kw,
                                net_home_kw,
                                natural_room_kw,
                            )
                        else:
                            discharge_future_kw = min(
                                discharge_future_kw,
                                export_room_kw,
                            )
                projected_soc += (
                    charge_future_kw * eff - discharge_future_kw / eff
                ) * dt / cap
                projected_soc = max(
                    self_consumption_floor,
                    min(1.0, projected_soc),
                )

            hold_required = projected_soc < self.pre_window_soc_target - 0.0001
            if not hold_required:
                deadline_native_charge_slots.update(expanded_native_charge_slots)
            return hold_required

        # Keep solver intent separate from the command trajectory. An early
        # export clipped by reserve can leave *more* stored energy than the
        # solver held. Spending that excess cannot undermine the later use.
        planned_kwh = soc_0 * cap
        for t in range(n):
            planned_kwh += (battery_charge[t] * eff - battery_discharge[t] / eff) * dt
            ts = (
                schedule_timestamps[t]
                if schedule_timestamps and t < len(schedule_timestamps)
                else now + timedelta(minutes=t * self.interval_minutes)
            )
            action_reason: str | None = None
            configured_export_floor = self._configured_export_reserve_floor_for_range(
                t, t + 1
            )
            export_floor = max(optimizer_reserve, configured_export_floor)
            natural_floor = self_consumption_floor
            manual_mode = manual_control_slots[t]
            if manual_mode == "export":
                export_floor = natural_floor

            charge_kw = battery_charge[t]
            if required_charge_kw is not None and manual_mode == "charge":
                # Native home use may have changed SOC since the greedy raw
                # projection. Clamp the fixed request against actual SOC here.
                charge_kw = min(
                    self._charge_limit_kw(load[t], solar[t], True),
                    max(0.0, required_charge_kw[t]),
                    max(0.0, (1.0 - soc) * cap / (eff * dt)),
                )
            discharge_kw = battery_discharge[t]
            import_kw = grid_import[t]
            export_kw = grid_export[t]
            charge_blocked = block_battery_charge[t]
            priority_export_slot = (
                t < len(priority_export_slots)
                and priority_export_slots[t]
                and export_prices is not None
                and t < len(export_prices)
                and export_prices[t] > 0.001
            )
            free_import_slot = (
                (
                    free_import_command_slots[t]
                    if t < len(free_import_command_slots)
                    else (
                        import_prices is not None
                        and import_prices[t] <= 0.001
                    )
                )
                and not charge_blocked
                and allow_grid_charge
                and grid_charge_allowed[t]
            )

            # Determine action
            if manual_mode == "charge":
                action = "charge"
                power_w = charge_kw * 1000
            elif manual_mode == "export":
                action = "export"
                power_w = export_kw * 1000
            elif manual_mode == "idle":
                action = "idle"
                power_w = 0.0
            elif manual_mode == "self_use":
                action = "self_consumption"
                if discharge_kw > threshold_kw:
                    power_w = discharge_kw * 1000
                elif charge_kw > threshold_kw:
                    power_w = charge_kw * 1000
                else:
                    power_w = 0.0
            elif free_import_slot:
                # Free electricity — always request force charge for the full
                # feasible slot so the action plan does not oscillate with the LP.
                action = "charge"
                full_slot_w = (
                    self._charge_limit_kw(load[t], solar[t], True) * 1000
                    if self.max_grid_import_w is not None
                    else self.max_charge_w
                )
                power_w = max(charge_kw * 1000, full_slot_w)
            elif charge_kw > threshold_kw and import_kw > (
                max(0.0, load[t] - solar[t]) + threshold_kw
            ):
                # Grid draw exceeds the net home load (load minus solar), so
                # the surplus grid power is charging the battery. Comparing
                # against net load — not total load — is essential: with
                # concurrent solar, charge power can be below total solar yet
                # still grid-sourced (load > solar), and that must still count
                # as grid charging rather than self-consumption.
                action = "charge"
                power_w = charge_kw * 1000
            elif (
                export_kw > threshold_kw
                and discharge_kw > threshold_kw
                and (battery_export_permission is None or battery_export_permission[t])
            ):
                # In a joint plan, PV can export while the battery serves local
                # load. Those gross flows alone do not authorize forced export.
                action = "export"
                power_w = export_kw * 1000
            elif (
                t < len(profit_max_solar_export_slots)
                and profit_max_solar_export_slots[t]
                and export_kw > threshold_kw
                and discharge_kw <= threshold_kw
                and charge_kw <= threshold_kw
                and import_kw <= threshold_kw
            ):
                # Profit Max deliberately preserves direct solar export by
                # holding battery charge at zero. This is not battery export.
                action = "solar_export"
                power_w = export_kw * 1000
            elif (
                charge_kw < threshold_kw
                and discharge_kw < threshold_kw
                and import_kw > threshold_kw
            ):
                # Battery idle while home draws from grid.
                meaningful_hold = soc > self.backup_reserve + 0.05
                # The +0.05 band is a heuristic for "enough charge to be worth
                # holding for a later export window". The two guards below do
                # not need it: they already prove economic harm through the
                # optimizer's own round-trip test, and energy anywhere above
                # the reserve is real usable energy. Gating them on the band
                # left them inert within 5 SOC points of the floor, which is
                # exactly where a discharge-to-floor then same-price recharge
                # happens.
                economic_hold = soc > self.backup_reserve
                # Disable Idle is a command policy, so its effective
                # self-consumption must be included in the projected SOC
                # trajectory. An IDLE hold cannot make a deadline feasible
                # when runtime will replace that hold with self-consumption.
                preserve_charge_by_time_hold = (
                    not disable_idle
                    and _charge_by_time_hold_required(t, soc)
                )
                preserve_recovery_hold = (
                    not disable_idle
                    and soc <= optimizer_reserve
                    and soc
                    <= self_consumption_floor
                    + BELOW_RESERVE_RECOVERY_HOLD_MARGIN_SOC
                    and _future_grid_charge_planned(t)
                )
                if preserve_charge_by_time_hold or preserve_recovery_hold:
                    action = "idle"
                elif disable_idle:
                    action = "self_consumption"
                elif (
                    economic_hold
                    and import_prices is not None
                    and export_prices is not None
                    and abs(export_prices[t] - import_prices[t]) <= 0.001
                    and _future_grid_charge_planned(
                        t,
                        require_grid_charge_surplus=True,
                    )
                ):
                    # A zero-charge/zero-discharge LP solution with grid import
                    # is an intentional SOC hold when import and export are at
                    # parity ahead of a planned recharge. Keep it as IDLE
                    # whenever that mode is allowed; otherwise reconciliation
                    # invents natural self-consumption, spending energy through
                    # round-trip losses and changing the LP objective.
                    action = "idle"
                    action_reason = RTE_ECONOMIC_HOLD_REASON
                elif (
                    economic_hold
                    and import_prices is not None
                    and export_prices is not None
                    and import_prices[t] > 0.001
                    and export_prices[t] <= 0.001
                    and _future_grid_charge_planned(
                        t,
                        require_grid_charge_surplus=True,
                        minimum_grid_import_price=(
                            import_prices[t]
                            * self.economic_round_trip_efficiency
                        ),
                    )
                ):
                    # With no export value, a hold ahead of a planned recharge
                    # must remain idle when that recharge is not cheap enough
                    # to repay the optimizer's economic round-trip loss.
                    # Otherwise mode projection invents natural self-consumption
                    # and forces a
                    # more expensive discharge/recharge cycle into the next LP
                    # pass. A genuinely cheaper future recharge still keeps
                    # the existing natural-use behavior.
                    action = "idle"
                    action_reason = RTE_ECONOMIC_HOLD_REASON
                elif (
                    grid_ev_hold_slots and grid_ev_hold_slots[t]
                    and not charge_blocked and soc > self_consumption_floor
                    and import_prices is not None
                    and future_battery_value[t] > import_prices[t] + 0.001
                ):
                    # A grid-fed EV does not need a whole-site discharge block
                    # while EVAC itself excludes the battery. Retain independent
                    # household scarcity, recovery and explicit preservation.
                    action = "idle"
                    cutoff = (ev_hold_cutoffs or {}).get(t)
                    if (cutoff is not None and boost_slot_grid_kw and boost_slot_grid_kw[t] > 0.
                            and not (preserve_ev_slots and preserve_ev_slots[t])
                            and not (ev_battery_kw and ev_battery_kw[t] > 1e-6)):
                        home_hold = (house_load[t] - solar[t] > threshold_kw
                                     and future_home_use_price[t] > import_prices[t] + 0.001
                                     and _home_hold_needed(t, soc, planned_kwh))
                        if not home_hold:
                            if ev_hold_candidates is not None:
                                ev_hold_candidates[ts.timestamp()] = cutoff
                            if soc <= cutoff:
                                action = "self_consumption"
                elif (
                    import_prices is not None
                    and (
                        # Export reserve is not the floor for energy the
                        # inverter may supply to the house. Do not extend
                        # this permission to an EV charging interval.
                        (soc > self_consumption_floor
                         and house_load[t] - solar[t] > threshold_kw
                         and load[t] - house_load[t] <= 1e-6
                         and future_home_use_price[t] > import_prices[t] + 0.001
                         and _home_hold_needed(t, soc, planned_kwh))
                        or (economic_hold and future_joint_price
                            and load[t] - house_load[t] > 1e-6
                            and future_joint_price[t] > import_prices[t] + 0.001)
                    )
                ):
                    action = "idle"
                    action_reason = FUTURE_HOME_USE_HOLD_REASON
                elif meaningful_hold and export_prices is not None and import_prices is not None:
                    # Check if upcoming export prices justify holding battery
                    # over letting it serve load (avoiding import cost).
                    # Need: export_price > import_price / efficiency
                    # (export revenue must exceed the avoided import after losses)
                    cur_import = import_prices[t]
                    min_export_premium = cur_import / eff + 0.02  # +2c/kWh buffer
                    # Look ahead up to 6 hours for a worthwhile export window
                    lookahead = min(n, t + 6 * 60 // self.interval_minutes)
                    best_export = max(
                        (export_prices[k] for k in range(t + 1, lookahead)
                         if grid_export[k] > threshold_kw
                         and battery_discharge[k] - max(0., load[k] - solar[k]) > threshold_kw),
                        default=0,
                    )
                    # Preserve a current premium hold in a charge-blocked
                    # window. A later quote alone is not a battery export.
                    if (best_export >= min_export_premium
                            or (charge_blocked and export_prices[t] >= min_export_premium)):
                        action = "idle"
                    else:
                        action = "self_consumption"
                elif meaningful_hold:
                    action = "idle"
                else:
                    # At or below the optimizer reserve, stay in
                    # self_consumption. IDLE is a separate hold strategy for
                    # preserving useful SOC above that floor for a future
                    # export/avoidance window.
                    action = "self_consumption"
                power_w = 0.0
            else:
                # Natural self-consumption: solar charging or battery serving load
                action = "self_consumption"
                if discharge_kw > threshold_kw:
                    power_w = discharge_kw * 1000
                elif charge_kw > threshold_kw:
                    power_w = charge_kw * 1000
                else:
                    power_w = 0.0

            # Select the actuator *after* the economic decision. A hold to
            # avoid round-trip losses also needs discharge prevention, even
            # without a later peak. Keep manual Standby and PV blocks intact.
            if (action == "idle" and grid_ev_hold_slots and grid_ev_hold_slots[t]
                    and not disable_idle and manual_mode is None and not charge_blocked):
                action_reason = EV_GRID_BATTERY_HOLD_REASON
            if (preserve_ev_slots and preserve_ev_slots[t]
                    and manual_mode is None and action != "charge"):
                # This EV hold still allows solar battery charge. Do not
                # substitute economic IDLE or restore natural discharge.
                action = "no_discharge"
                power_w = 0.0
            reported_charge_w = charge_kw * 1000
            reported_discharge_w = discharge_kw * 1000
            if action == "idle":
                # IDLE is a hold command. A sub-threshold LP charge can be
                # rounded into this mode when grid import is close to the
                # home's net load; retaining it here would publish SOC and
                # grid flows for energy the emitted command cannot provide.
                reported_charge_w = 0.0
                reported_discharge_w = 0.0
            elif free_import_slot and action == "charge":
                reported_charge_w = power_w
                reported_discharge_w = 0.0
            elif action in ("discharge", "export"):
                export_room_kw = (
                    max(0.0, soc - export_floor) * cap * eff / dt
                    if cap > 0 and dt > 0
                    else 0.0
                )
                if export_room_kw <= threshold_kw:
                    net_home_kw = max(0.0, load[t] - solar[t])
                    natural_room_kw = (
                        max(0.0, soc - natural_floor) * cap * eff / dt
                        if cap > 0 and dt > 0
                        else 0.0
                    )
                    natural_discharge_kw = min(
                        self.max_discharge_kw,
                        net_home_kw,
                        max(0.0, natural_room_kw),
                    )
                    action = "self_consumption"
                    power_w = natural_discharge_kw * 1000
                    reported_charge_w = 0.0
                    reported_discharge_w = natural_discharge_kw * 1000
                    # An export witness can be clipped to zero at the
                    # optimizer floor while native PV is still available.
                    # Reclassifying that slot as self-consumption must retain
                    # the native solar charge; otherwise the emitted action
                    # exports the surplus that the inverter would absorb.
                    charge_kw = 0.0
                    discharge_kw = natural_discharge_kw
                    native_solar_surplus_kw = max(0.0, solar[t] - load[t])
                    if native_solar_surplus_kw > threshold_kw:
                        charge_room_kw = (
                            max(0.0, 1.0 - soc) * cap / (eff * dt)
                            if cap > 0 and dt > 0
                            else 0.0
                        )
                        charge_kw = min(
                            self.max_charge_kw,
                            native_solar_surplus_kw,
                            charge_room_kw,
                        )
                        discharge_kw = 0.0
                        reported_charge_w = charge_kw * 1000
                        reported_discharge_w = 0.0
                        power_w = reported_charge_w
                elif discharge_kw > export_room_kw:
                    capped_discharge_w = export_room_kw * 1000
                    reported_charge_w = 0.0
                    reported_discharge_w = capped_discharge_w
                    power_w = min(power_w, capped_discharge_w)
            elif action == "self_consumption" and discharge_kw >= threshold_kw:
                # For an ordinary startup in a Boost-capable slot, the
                # already allocated direct EV import is not battery load.
                direct_ev_grid_kw = boost_slot_grid_kw[t] if boost_slot_grid_kw else 0.
                net_home_kw = max(0.0, load[t] - solar[t] - direct_ev_grid_kw)
                natural_room_kw = (
                    max(0.0, soc - natural_floor) * cap * eff / dt
                    if cap > 0 and dt > 0
                    else 0.0
                )
                natural_discharge_kw = min(
                    self.max_discharge_kw,
                    net_home_kw,
                    discharge_kw,
                    max(0.0, natural_room_kw),
                )
                reported_charge_w = 0.0
                reported_discharge_w = natural_discharge_kw * 1000
                power_w = natural_discharge_kw * 1000
            elif (
                action == "self_consumption"
                and charge_kw < threshold_kw
                and discharge_kw < threshold_kw
            ):
                net_home_kw = load[t] - solar[t]
                if net_home_kw > threshold_kw:
                    direct_ev_grid_kw = boost_slot_grid_kw[t] if boost_slot_grid_kw else 0.
                    available_kw = (
                        max(0.0, soc - natural_floor) * cap * eff / dt
                    )
                    natural_discharge_kw = min(
                        self.max_discharge_kw,
                        max(0.0, net_home_kw - direct_ev_grid_kw),
                        max(0.0, available_kw),
                    )
                    reported_discharge_w = natural_discharge_kw * 1000
                    reported_charge_w = 0.0
                    power_w = natural_discharge_kw * 1000
                elif net_home_kw < -threshold_kw and not charge_blocked:
                    available_kw = (1.0 - soc) * cap / (eff * dt)
                    natural_charge_kw = min(
                        self.max_charge_kw,
                        -net_home_kw,
                        max(0.0, available_kw),
                    )
                    reported_charge_w = natural_charge_kw * 1000
                    reported_discharge_w = 0.0
                    power_w = natural_charge_kw * 1000

            if action in ("export", "solar_export"):
                # Export modes never charge the battery, but they retain the
                # battery discharge selected by the LP and its reserve cap.
                reported_charge_w = 0.0

            if (
                action == "self_consumption"
                and t in deadline_native_charge_slots
                and manual_mode is None
                and not charge_blocked
                and not profit_max_solar_export_slots[t]
                and reported_discharge_w <= ACTION_THRESHOLD_W
            ):
                # Match the recharge that released the earlier hold. Keeping
                # the old PV charge here would invent a reachable deadline.
                reported_charge_w = min(
                    self._charge_limit_kw(load[t], solar[t], False),
                    max(0.0, 1.0 - soc) * cap / (eff * dt),
                ) * 1000.0
                reported_discharge_w = 0.0
                power_w = reported_charge_w

            if action == "self_consumption" and reported_charge_w > 0:
                # Self-consumption may charge only from native solar surplus;
                # any grid portion belongs to the explicit charge action.
                native_solar_surplus_w = max(0.0, solar[t] - load[t]) * 1000.0
                if charge_blocked:
                    native_solar_surplus_w = 0.0
                reported_charge_w = min(
                    reported_charge_w,
                    native_solar_surplus_w,
                )
                if reported_discharge_w <= 0:
                    power_w = reported_charge_w

            if action == "charge" and reported_charge_w > 0:
                preserve_free_charge_command = (
                    free_import_slot and not grid_charge_cap_active
                )
                solar_surplus_w = max(0.0, solar[t] - load[t]) * 1000.0
                solar_charge_w = min(reported_charge_w, solar_surplus_w)
                grid_charge_w = max(0.0, reported_charge_w - solar_charge_w)
                total_cap_headroom_w: float | None = None
                if grid_charge_cap_active and manual_mode != "charge":
                    total_cap_headroom_w = (
                        max(0.0, grid_charge_soc_cap - soc)
                        * cap
                        * 1000.0
                        / max(eff * dt, 1e-9)
                    )
                    allowed_grid_charge_w = total_cap_headroom_w
                    grid_charge_w = min(grid_charge_w, allowed_grid_charge_w)
                reported_charge_w = solar_charge_w + grid_charge_w

                # Fixed-rate charge controls (notably SAJ H2 TOU) cannot honor
                # a reduced power target.  Never turn a bounded LP top-up into
                # a full-rate hardware command: keep any natural solar charge,
                # but emit self-consumption unless a complete fixed-rate slot
                # fits both the modeled request and the configured SOC cap.
                if (
                    grid_charge_cap_active
                    and manual_mode != "charge"
                    and not self.target_charge_power_supported
                ):
                    fixed_charge_w = self.max_charge_kw * 1000.0
                    full_rate_requested = (
                        fixed_charge_w > ACTION_THRESHOLD_W
                        and reported_charge_w
                        >= fixed_charge_w - ACTION_THRESHOLD_W
                    )
                    full_rate_fits_cap = (
                        total_cap_headroom_w is None
                        or fixed_charge_w
                        <= total_cap_headroom_w + ACTION_THRESHOLD_W
                    )
                    if not (full_rate_requested and full_rate_fits_cap):
                        action = "self_consumption"
                        grid_charge_w = 0.0
                        reported_charge_w = solar_charge_w
                        power_w = reported_charge_w

                # A genuinely free import slot owns the inverter's charge mode
                # for the complete slot only when the user has not configured
                # a lower grid-charge SOC cap. With an active cap, command power
                # follows the remaining modeled headroom and stops at the cap.
                if action == "charge" and not preserve_free_charge_command:
                    power_w = min(power_w, reported_charge_w)
                if (
                    action == "charge"
                    and grid_charge_w <= ACTION_THRESHOLD_W
                    and not preserve_free_charge_command
                    and manual_mode != "charge"
                ):
                    action = "self_consumption"
                    power_w = reported_charge_w
            if (grid_only_ev_slots and grid_only_ev_slots[t] and not disable_idle
                    and manual_mode is None and action in ("self_consumption", "idle")):
                # A forecast of household-only discharge does not isolate
                # the EV on the AC bus. Use the existing EV no-discharge hold.
                action = "idle"
                action_reason = EV_GRID_BATTERY_HOLD_REASON
                reported_discharge_w = 0.0
                reported_charge_w = min(reported_charge_w, max(0.0, solar[t] - load[t]) * 1000)
                power_w = 0.0

            protected_source_export_kw = 0.0
            if future_export_source_floor_slots:
                source_floor = future_export_source_floor_slots[t] * cap
                if source_floor > 0.0 and manual_mode is None and action == "export":
                    net_home_kw = max(0.0, load[t] - solar[t])
                    allowed_export_kw = max(
                        0.0,
                        min(
                            (future_stored_energy_kwh - future_strongest_floor_kwh)
                            * eff / dt,
                            (soc * cap - source_floor) * eff / dt - net_home_kw,
                        ),
                    )
                    reported_discharge_w = min(
                        reported_discharge_w,
                        (net_home_kw + allowed_export_kw) * 1000.0,
                    )
                    protected_source_export_kw = max(
                        0.0, reported_discharge_w / 1000.0 - net_home_kw,
                    )
                    if protected_source_export_kw <= threshold_kw:
                        action = "self_consumption"
                        reported_discharge_w = min(
                            reported_discharge_w, net_home_kw * 1000.0,
                        )
                        protected_source_export_kw = 0.0
                        power_w = reported_discharge_w
                    else:
                        power_w = max(
                            0.0, solar[t] - load[t] + reported_discharge_w / 1000.0,
                        ) * 1000.0

            if native_ac_output_limit_kw is not None:
                # Native self-use can replace a zero-discharge LP hold. Limit
                # the actual draw before it enters SoC and the next projection.
                room_w = max(0.0, native_ac_output_limit_kw - solar[t]) * 1000
                if reported_discharge_w > room_w:
                    reported_discharge_w = room_w
                    if action == "self_consumption":
                        power_w = reported_discharge_w
                if action in ("export", "discharge", "solar_export"):
                    power_w = min(power_w, max(0., native_ac_output_limit_kw - load[t]) * 1000)

            if native_ac_input_limit_kw is not None and action == "charge":
                # The renderer already includes co-optimized EV demand in load.
                ac_load = load[t]
                grid_for_battery = native_ac_input_limit_kw
                if self.max_grid_import_kw is not None:
                    grid_for_battery = min(grid_for_battery, self.max_grid_import_kw - ac_load)
                total_charge_limit_w = max(0., solar[t] + grid_for_battery) * 1000
                power_w = min(power_w, total_charge_limit_w)
                reported_charge_w = min(reported_charge_w, total_charge_limit_w)

            source_charge_room_kw = max(0.0, (1.0 - soc) * cap / (eff * dt))
            effective_charge_kw = reported_charge_w / 1000
            effective_discharge_kw = reported_discharge_w / 1000
            soc += (effective_charge_kw * eff - effective_discharge_kw / eff) * dt / cap
            # Floor the *reported* SOC at the real reserve only. The export floor
            # already gates discharge and export through the room calculations
            # above; using it here as a lower clamp would inflate a genuinely-low
            # SOC up to the export floor — e.g. plotting the battery at the 45%
            # export floor while it is really at 23%, and reporting that inflated
            # value as minimum_forecast_soc.
            soc = max(self_consumption_floor, min(1.0, soc))
            if future_export_source_floor_slots:
                # Use emitted native flows, including household discharge.
                # Later grid refill cannot resurrect solar already consumed.
                emitted_export_kw = max(
                    0.0, solar[t] - load[t] + effective_discharge_kw
                    - effective_charge_kw,
                )
                stored_solar_kw = min(
                    effective_charge_kw,
                    source_charge_room_kw,
                    max(0.0, solar[t] - load[t] - emitted_export_kw),
                )
                future_stored_energy_kwh = max(
                    0.0,
                    min(
                        soc * cap,
                        future_stored_energy_kwh + stored_solar_kw * eff * dt
                        - protected_source_export_kw * dt / eff,
                    ),
                )

            if projection_discharge_w is not None:
                projection_discharge_w.append(reported_discharge_w)
            actions.append(ScheduleAction(
                timestamp=ts,
                action=action,
                power_w=round(power_w, 1),
                soc=round(soc, 4),
                battery_charge_w=round(reported_charge_w, 1),
                battery_discharge_w=round(reported_discharge_w, 1),
                # The settlement guard runs before coordinator overlays. Carry
                # manual ownership now so it cannot trim a fixed user request.
                control_source="manual" if manual_mode is not None else None,
                control_action=manual_mode,
                reason=(
                    "profit_max_solar_export"
                    if action == "solar_export"
                    else (action_reason if action == "idle" else None)
                ),
                ev_charge_w=round(
                    max(0.0, (ev_charge_kw[t] if ev_charge_kw and t < len(ev_charge_kw) else 0.0))
                    * 1000,
                    EV_SCHEDULE_W_DECIMALS,
                ),
            ))

        return OptimizationSchedule(
            actions=actions,
            predicted_cost=0.0,
            predicted_savings=0.0,
            last_updated=now,
        )

    def _grid_flows_from_schedule(
        self,
        schedule: OptimizationSchedule,
        n: int,
        solar: list[float],
        load: list[float],
    ) -> tuple[list[float], list[float]]:
        """Recompute per-slot grid import/export (kW) from the emitted schedule.

        Applies the power balance grid_import - grid_export = load - solar +
        charge - discharge to the schedule's reported battery charge/discharge,
        so the reported flows describe the displayed actions rather than the raw
        LP solution (which models "hold" slots as grid import while the schedule
        serves that load from the battery).
        """
        grid_import = [0.0] * n
        grid_export = [0.0] * n
        actions = schedule.actions or []
        for t in range(n):
            if t >= len(actions):
                break
            action = actions[t]
            if action.action == "off_grid":
                # OFF_GRID represents an islanded/curtailed site. Any forecast
                # imbalance is absorbed by local control or curtailment, not by
                # a billable grid flow.
                continue
            charge_kw = action.battery_charge_w / 1000.0
            discharge_kw = action.battery_discharge_w / 1000.0
            solar_kw = solar[t] if t < len(solar) else 0.0
            load_kw = load[t] if t < len(load) else 0.0
            # The action carries the EV draw the LP planned for this slot;
            # it is grid-side home load and belongs in the balance.
            load_kw += max(0.0, float(getattr(action, "ev_charge_w", 0.0) or 0.0)) / 1000.0
            net_grid = (load_kw - solar_kw) + charge_kw - discharge_kw
            if net_grid > 0:
                grid_import[t] = net_grid
            else:
                export_kw = -net_grid
                max_grid_export_kw = self._grid_export_limit_kw_for_range(t, t + 1)
                if max_grid_export_kw is not None:
                    export_kw = min(export_kw, max_grid_export_kw)
                grid_export[t] = export_kw
        return grid_import, grid_export

    def _cost_neutral_effective_earnings_cap(
        self,
        *,
        grid_import_kw: list[float],
        import_prices: list[float],
        import_bonus_prices: list[float] | None,
        import_bonus_cap_kwh: float | None,
        earnings_cap: float | None,
        forecast_import_cost: float,
        cost_neutral_slots: list[bool] | None,
        fixed_cost_allowance: float | None = None,
    ) -> float | None:
        """Replace baseline import cost with the final plan's import cost."""
        if earnings_cap is None:
            return None
        try:
            baseline_cap = max(0.0, float(earnings_cap))
        except (TypeError, ValueError):
            return None
        bonuses = import_bonus_prices or [0.0] * len(grid_import_kw)
        bonus_import = self._allocate_capped_bonus(
            grid_import_kw,
            bonuses,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )
        slots = cost_neutral_slots or [False] * len(grid_import_kw)
        actual_import_cost = sum(
            (
                float(import_prices[idx] if idx < len(import_prices) else 0.0)
                * float(grid_import_kw[idx] or 0.0)
                - float(bonuses[idx] if idx < len(bonuses) else 0.0)
                * float(bonus_import[idx] if idx < len(bonus_import) else 0.0)
            )
            * self.dt_hours
            for idx in range(len(grid_import_kw))
            if idx < len(slots) and slots[idx]
        )
        try:
            fixed_allowance = float(
                fixed_cost_allowance
                if fixed_cost_allowance is not None
                else baseline_cap - float(forecast_import_cost or 0.0)
            )
        except (TypeError, ValueError):
            fixed_allowance = baseline_cap - float(forecast_import_cost or 0.0)
        return max(0.0, fixed_allowance + actual_import_cost)

    def _cost_neutral_effective_earnings_caps_by_day(
        self,
        *,
        grid_import_kw: list[float],
        import_prices: list[float],
        import_bonus_prices: list[float] | None,
        import_bonus_cap_kwh: float | None,
        plan: CostNeutralPlan | None,
        schedule: OptimizationSchedule | None = None,
        solar: list[float] | None = None,
        load: list[float] | None = None,
        export_prices: list[float] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
    ) -> dict[str, float]:
        """Replace baseline import and solar credits with final physical flows."""

        if plan is None:
            return {}
        normalized = plan.normalized(len(grid_import_kw))
        settlement_import_prices = (
            normalized.settlement_import_prices or import_prices
        )
        bonuses = import_bonus_prices or [0.0] * len(grid_import_kw)
        bonus_import = self._allocate_capped_bonus(
            grid_import_kw,
            bonuses,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )
        actual_by_day = {day: 0.0 for day in normalized.earnings_caps_by_day}
        for idx, grid_import in enumerate(grid_import_kw):
            day = normalized.day_ids[idx]
            if day is None or day not in actual_by_day:
                continue
            actual_by_day[day] += (
                float(
                    settlement_import_prices[idx]
                    if idx < len(settlement_import_prices)
                    else 0.0
                )
                * float(grid_import or 0.0)
                - float(bonuses[idx] if idx < len(bonuses) else 0.0)
                * float(bonus_import[idx] if idx < len(bonus_import) else 0.0)
            ) * self.dt_hours
        solar_adjustment = {day: 0.0 for day in normalized.earnings_caps_by_day}
        if schedule is not None and normalized.forecast_natural_export_earnings_by_day:
            _, grid_export_kw = self._grid_flows_from_schedule(
                schedule, len(grid_import_kw), solar or [], load or [],
            )
            export_bonuses = self._pad_array(
                export_bonus_prices, len(grid_export_kw), 0.0,
            )
            bonus_export_kw = self._allocate_capped_bonus(
                grid_export_kw, export_bonuses, export_bonus_cap_kwh,
                self._quota_export_group_ids, self._quota_export_caps_by_group,
            )
            solar_adjustment.update(normalized.forecast_natural_export_earnings_by_day)
            for idx, action in enumerate((schedule.actions or [])[:len(grid_export_kw)]):
                day = normalized.day_ids[idx]
                if day not in normalized.forecast_natural_export_earnings_by_day:
                    continue
                solar_kw = solar[idx] if solar and idx < len(solar) else 0.0
                load_kw = load[idx] if load and idx < len(load) else 0.0
                load_kw += max(
                    0.0, float(getattr(action, "ev_charge_w", 0.0) or 0.0),
                ) / 1000.0
                battery_export_kw = max(
                    0.0, action.battery_discharge_w / 1000.0 - max(0.0, load_kw - solar_kw),
                )
                natural_export_kw = max(0.0, grid_export_kw[idx] - battery_export_kw)
                price_series = normalized.settlement_export_prices or export_prices or []
                price = price_series[idx] if idx < len(price_series) else 0.0
                # Settlement gives chronological natural solar first use of
                # the shared premium quota, just as the export clamp does.
                solar_adjustment[day] -= (
                    price * natural_export_kw
                    + export_bonuses[idx] * min(natural_export_kw, bonus_export_kw[idx])
                ) * self.dt_hours
        return {
            day: max(
                0.0,
                normalized.fixed_cost_allowances_by_day.get(
                    day,
                    normalized.earnings_caps_by_day[day]
                    - normalized.forecast_import_costs_by_day.get(day, 0.0),
                )
                + actual_by_day.get(day, 0.0)
                + solar_adjustment.get(day, 0.0),
            )
            for day in normalized.earnings_caps_by_day
        }

    @staticmethod
    def _cost_neutral_micro_export_slots(
        schedule: OptimizationSchedule,
        solar: list[float],
        load: list[float],
        day_ids: list[str | None],
    ) -> list[int]:
        """Find small automatic battery exports, excluding direct solar flow."""
        small = []
        for idx, action in enumerate(schedule.actions):
            if (
                idx >= min(len(solar), len(load), len(day_ids))
                or day_ids[idx] is None
                or action.control_source == "manual"
                or (
                    action.action not in ("export", "discharge")
                    and action.reason != COST_NEUTRAL_EXPORT_REMOVED_REASON
                )
            ):
                continue
            net_home_w = max(
                0.0, (load[idx] - solar[idx]) * 1000.0
                + max(0.0, action.ev_charge_w),
            )
            battery_export_w = round(max(
                0.0, action.battery_discharge_w - net_home_w,
            ), 1)
            if battery_export_w < COST_NEUTRAL_MIN_BATTERY_EXPORT_W:
                small.append(idx)
        return small

    def _finalize_cost_neutral_micro_exports(
        self,
        result: OptimizerResult,
        *,
        plan: CostNeutralPlan | None,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        initial_soc: float | None,
        block_battery_charge: list[bool] | None = None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        optimizer_reserve: float | None = None,
    ) -> OptimizerResult:
        """Project small Cost Neutral commands back to native physical operation."""
        if plan is None:
            return result
        suppressed: set[int] = set()
        # Every pass removes at least one export mode. Reconciliation may clip
        # another cap remainder, but cannot introduce an export mode, so this
        # settles in at most one pass per schedule slot.
        for _ in range(len(result.schedule.actions) + 1):
            small_slots = self._cost_neutral_micro_export_slots(
                result.schedule, solar, load, plan.day_ids,
            )
            if not small_slots:
                break
            suppressed.update(small_slots)
            actions = list(result.schedule.actions)
            for idx in small_slots:
                action = actions[idx]
                net_load_w = (load[idx] - solar[idx]) * 1000.0 + max(0.0, action.ev_charge_w)
                charge_blocked = bool(
                    block_battery_charge and idx < len(block_battery_charge)
                    and block_battery_charge[idx]
                )
                charge_w = (
                    0.0 if charge_blocked
                    else min(self.max_charge_w, max(0.0, -net_load_w))
                )
                discharge_w = min(self.max_discharge_w, max(0.0, net_load_w))
                actions[idx] = replace(
                    action, action="self_consumption",
                    power_w=max(charge_w, discharge_w),
                    battery_charge_w=charge_w, battery_discharge_w=discharge_w,
                    reason=None,
                )
            result = self.reconcile_result_with_schedule(
                result, replace(result.schedule, actions=actions),
                import_prices=import_prices, export_prices=export_prices,
                solar=solar, load=load, initial_soc=initial_soc,
                optimizer_reserve=optimizer_reserve, cost_neutral_plan=plan,
                block_battery_charge=block_battery_charge,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
                _suppress_micro_exports=False,
            )
        else:
            raise ValueError("Cost Neutral export projection did not settle")
        if suppressed:
            result.lp_stats["cost_neutral_micro_export_suppressed_slots"] = max(
                len(suppressed),
                result.lp_stats.get("cost_neutral_micro_export_suppressed_slots", 0),
            )
        return result

    def enforce_cost_neutral_schedule(
        self,
        schedule: OptimizationSchedule,
        *,
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        earnings_cap: float | None,
        cost_neutral_slots: list[bool] | None,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        export_bonus_group_ids: list[str | None] | None = None,
        export_bonus_caps_by_group: dict[str, float] | None = None,
        cost_neutral_plan: CostNeutralPlan | None = None,
        earnings_caps_by_day: dict[str, float] | None = None,
        planned_earnings_by_day: dict[str, float] | None = None,
        prefer_higher_prices: bool = False,
    ) -> tuple[OptimizationSchedule, float]:
        """Trim discretionary battery export to a chronological earnings cap.

        Natural solar export is never changed. This final schedule guard also
        covers coordinator overlays that run after the LP solve.
        """
        if cost_neutral_plan is not None:
            normalized_plan = cost_neutral_plan.normalized(
                len(schedule.actions or [])
            )
            slots_by_day = normalized_plan.day_ids
            remaining_by_day = {
                day: max(0.0, float(value))
                for day, value in (
                    earnings_caps_by_day
                    or normalized_plan.earnings_caps_by_day
                ).items()
            }
            if normalized_plan.settlement_export_prices:
                export_prices = normalized_plan.settlement_export_prices
        elif earnings_cap is not None:
            legacy_day = "__legacy__"
            slots = cost_neutral_slots or [False] * len(schedule.actions or [])
            slots_by_day = [
                legacy_day if idx < len(slots) and slots[idx] else None
                for idx in range(len(schedule.actions or []))
            ]
            try:
                remaining_by_day = {
                    legacy_day: max(0.0, float(earnings_cap))
                }
            except (TypeError, ValueError):
                return schedule, 0.0
        else:
            return schedule, 0.0
        if planned_earnings_by_day is not None:
            planned_earnings_by_day.clear()
            planned_earnings_by_day.update(
                {day: 0.0 for day in remaining_by_day}
            )
        bonuses = export_bonus_prices or []
        grouped_bonus = bool(
            export_bonus_caps_by_group
            and export_bonus_group_ids
            and any(export_bonus_group_ids)
        )
        bonus_remaining_by_group = (
            {
                str(key): max(0.0, float(value))
                for key, value in (export_bonus_caps_by_group or {}).items()
            }
            if grouped_bonus
            else {"__all__": max(0.0, float(export_bonus_cap_kwh or 0.0))}
        )
        planned_earnings = 0.0
        trimmed = list(schedule.actions or [])
        indexed_actions = list(enumerate(trimmed))
        # Greedy assigns more candidate exports than the daily cap needs.
        # Keep the most valuable candidates before trimming, rather than
        # spending the cap on early low-rate exports that use more energy.
        # Quota settlement and manual ownership retain chronological priority.
        if (
            prefer_higher_prices
            and not any(value > 0 for value in bonus_remaining_by_group.values())
            and not any(action.control_source == "manual" for _, action in indexed_actions)
        ):
            indexed_actions.sort(key=lambda item: -float(
                export_prices[item[0]] if item[0] < len(export_prices) else 0.0
            ))
        for idx, action in indexed_actions:
            day = slots_by_day[idx] if idx < len(slots_by_day) else None
            if day is None or day not in remaining_by_day:
                continue
            remaining = remaining_by_day[day]
            solar_w = max(0.0, float(solar[idx] if idx < len(solar) else 0.0)) * 1000
            load_w = max(0.0, float(load[idx] if idx < len(load) else 0.0)) * 1000
            # Include the planned EV draw: it is home load, and leaving it out
            # overstates the battery-export share this pass is valuing.
            load_w += max(0.0, float(getattr(action, "ev_charge_w", 0.0) or 0.0))
            net_home_w = max(0.0, load_w - solar_w)
            charge_w = max(0.0, float(action.battery_charge_w or 0.0))
            discharge_w = max(0.0, float(action.battery_discharge_w or 0.0))
            battery_export_w = max(0.0, discharge_w - net_home_w)
            base_price = max(
                0.0, float(export_prices[idx] if idx < len(export_prices) else 0.0)
            )
            bonus_price = max(
                0.0, float(bonuses[idx] if idx < len(bonuses) else 0.0)
            )
            group = (
                str(export_bonus_group_ids[idx])
                if (
                    grouped_bonus
                    and idx < len(export_bonus_group_ids or [])
                    and export_bonus_group_ids[idx] is not None
                )
                else "__all__"
            )
            bonus_remaining = bonus_remaining_by_group.get(group, 0.0)

            # Settlement assigns the capped bonus to chronological physical
            # export. Let unavoidable solar consume its share before valuing
            # battery export, so the final overlay guard cannot spend the same
            # bonus quota twice.
            net_grid_w = load_w - solar_w + charge_w - discharge_w
            physical_export_w = max(0.0, -net_grid_w)
            natural_export_w = max(0.0, physical_export_w - battery_export_w)
            natural_bonus_kwh = min(
                natural_export_w / 1000.0 * self.dt_hours,
                bonus_remaining,
            )
            bonus_remaining = max(0.0, bonus_remaining - natural_bonus_kwh)
            bonus_remaining_by_group[group] = bonus_remaining
            if action.control_source == "manual":
                # A user-owned export is fixed input, not discretionary output.
                # Count its earnings against the chronological budget while
                # leaving the requested interval intact.
                manual_export_kwh = battery_export_w / 1000.0 * self.dt_hours
                manual_bonus_kwh = min(manual_export_kwh, bonus_remaining)
                earned = (
                    manual_export_kwh * base_price
                    + manual_bonus_kwh * bonus_price
                )
                bonus_remaining_by_group[group] = max(
                    0.0,
                    bonus_remaining - manual_bonus_kwh,
                )
                remaining_by_day[day] = max(0.0, remaining - earned)
                planned_earnings += earned
                if planned_earnings_by_day is not None:
                    planned_earnings_by_day[day] = (
                        planned_earnings_by_day.get(day, 0.0) + earned
                    )
                continue
            if battery_export_w <= 0:
                continue

            available_kwh = battery_export_w / 1000.0 * self.dt_hours
            allowed_bonus_kwh = 0.0
            allowed_base_kwh = 0.0
            remaining_before_battery = remaining
            bonus_remaining_before_battery = bonus_remaining
            if remaining > 0 and bonus_price > 0 and bonus_remaining > 0:
                bonus_unit_value = base_price + bonus_price
                if bonus_unit_value > 0:
                    allowed_bonus_kwh = min(
                        available_kwh,
                        bonus_remaining,
                        remaining / bonus_unit_value,
                    )
                    remaining = max(
                        0.0, remaining - allowed_bonus_kwh * bonus_unit_value
                    )
                    available_kwh -= allowed_bonus_kwh
                    bonus_remaining -= allowed_bonus_kwh
            if remaining > 0 and available_kwh > 0 and base_price > 0:
                allowed_base_kwh = min(
                    available_kwh,
                    remaining / base_price,
                )
                remaining = max(
                    0.0, remaining - allowed_base_kwh * base_price
                )
            allowed_export_w = (
                allowed_bonus_kwh + allowed_base_kwh
            ) / max(self.dt_hours, 1e-12) * 1000.0
            emitted_export_w = round(allowed_export_w, 1)
            if emitted_export_w <= ACTION_THRESHOLD_W:
                # The rounded action cannot execute as an export command. Do
                # not spend settlement credit on energy that is removed from
                # the emitted flow, and keep only the natural home discharge.
                allowed_bonus_kwh = 0.0
                allowed_base_kwh = 0.0
                allowed_export_w = 0.0
                remaining = remaining_before_battery
                bonus_remaining = bonus_remaining_before_battery
                earned = 0.0
            else:
                    earned = (
                        allowed_bonus_kwh * (base_price + bonus_price)
                        + allowed_base_kwh * base_price
                    )
            bonus_remaining_by_group[group] = bonus_remaining
            planned_earnings += earned
            remaining_by_day[day] = remaining
            if planned_earnings_by_day is not None:
                planned_earnings_by_day[day] = (
                    planned_earnings_by_day.get(day, 0.0) + earned
                )
            new_discharge_w = min(discharge_w, net_home_w) + allowed_export_w
            emitted_action = action.action
            emitted_reason = action.reason
            power_w = float(action.power_w or 0.0)
            if emitted_export_w <= ACTION_THRESHOLD_W:
                emitted_action = "self_consumption"
                if action.action in ("export", "discharge"):
                    emitted_reason = COST_NEUTRAL_EXPORT_REMOVED_REASON
                power_w = min(new_discharge_w, net_home_w)
            else:
                power_w = allowed_export_w
            # Restamp one slot rather than rebuild it: replace() carries every
            # field this branch does not name. Listing them by hand dropped
            # ev_charge_w the moment that field was added.
            trimmed[idx] = replace(
                action,
                action=emitted_action,
                reason=emitted_reason,
                power_w=round(power_w, 1),
                battery_discharge_w=round(new_discharge_w, 1),
            )
        return OptimizationSchedule(
            actions=trimmed,
            predicted_cost=schedule.predicted_cost,
            predicted_savings=schedule.predicted_savings,
            last_updated=schedule.last_updated,
        ), planned_earnings

    def _smart_solar_starts_remain_eligible(self, stats, schedule, solar, load) -> bool:
        """Check battery commands after the LP is rendered or overlaid."""
        floors = stats.get("smart_solar_start_floors", {})
        if not floors:
            return True
        credit = stats["smart_solar_grid_credit_kw"]
        actions = schedule.actions
        if max(floors) >= len(actions):
            return False
        extra_stored_kwh = 0.0
        opening_soc = stats["smart_solar_opening_soc"]
        for t, reference_kw in enumerate(credit):
            action = actions[t]
            if action.soc is None:
                return False
            # Free-import actions can retain a full-rate command even when the
            # battery is full. Discount only energy it can physically store,
            # conservatively allowing for the displayed opening SoC rounding.
            room = max(0.0, 1.0 - opening_soc) * self.capacity_kwh
            discharge = action.battery_discharge_w / 1000 * self.dt_hours / self.efficiency
            accepted_kw = min(action.battery_charge_w / 1000,
                              (room + discharge) / (self.dt_hours * self.efficiency))
            surplus_kw = max(0.0, solar[t] - load[t])
            extra_kw = max(0.0, accepted_kw - surplus_kw - reference_kw)
            extra_stored_kwh += extra_kw * self.dt_hours * self.efficiency
            floor = floors.get(t + 1)
            # ScheduleAction.soc is rounded to 4 decimal places.
            if floor is not None and action.soc + .000051 - extra_stored_kwh / self.capacity_kwh < floor:
                return False
            opening_soc = max(0.0, action.soc - .00005)
        return True

    @staticmethod
    def _smart_boost_sources_remain_eligible(
        result: OptimizerResult, schedule: OptimizationSchedule, grid_import_w: list[float],
    ) -> bool:
        """Do not let rendering or an overlay invent a Boost contribution."""
        for car, slots in getattr(result, "_boost_source_limits", {}).items():
            battery = result.ev_source_by_vehicle_w.get(car, {}).get("battery", [])
            for slot, (floor, budget, house_grid) in slots.items():
                if slot >= len(battery) or battery[slot] <= .2:
                    continue
                if slot >= len(schedule.actions) or slot >= len(grid_import_w):
                    return False
                action = schedule.actions[slot]
                ev_grid = math.fsum(
                    grid[slot] for sources in result.ev_source_by_vehicle_w.values()
                    if slot < len(grid := sources.get("grid", []))
                )
                if (action.soc is None or action.soc + .000051 < floor
                        or battery[slot] > budget + .2
                        or battery[slot] > action.battery_discharge_w + .2
                        or grid_import_w[slot] - ev_grid > house_grid + .2):
                    return False
        return True

    @staticmethod
    def _projected_solar(result: OptimizerResult, forecast: list[float]) -> list[float]:
        """Apply native AC curtailment once, relative to the original forecast."""
        cuts = result.solar_curtailment_w
        if result._native_ac_limit_kw is None or not cuts:
            return forecast
        return [max(0., kw - cuts[t] / 1000.) if t < len(cuts) else kw
                for t, kw in enumerate(forecast)]

    @_record_schedule_stage("schedule_reconciliation_time_s")
    def reconcile_result_with_schedule(
        self,
        result: OptimizerResult,
        schedule: OptimizationSchedule,
        *,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
        initial_soc: float | None = None,
        optimizer_reserve: float | None = None,
        cost_neutral_earnings_cap: float | None = None,
        cost_neutral_slots: list[bool] | None = None,
        cost_neutral_forecast_import_cost: float = 0.0,
        cost_neutral_fixed_cost_allowance: float | None = None,
        cost_neutral_plan: CostNeutralPlan | None = None,
        block_battery_charge: list[bool] | None = None,
        _suppress_micro_exports: bool = True,
    ) -> OptimizerResult:
        """Make result flows and economics describe the final emitted schedule."""
        if (
            getattr(result, "degraded", False)
            or result.lp_stats.get("ev_sources_reconciled_to_schedule") is False
        ):
            # A later coordinator overlay cannot re-authorize a rejected plan.
            return result

        available_solar = solar
        solar = self._projected_solar(result, available_solar)
        ac_limit = result._native_ac_limit_kw

        if cost_neutral_plan is None:
            cost_neutral_plan = CostNeutralPlan.from_legacy(
                length=len(import_prices),
                earnings_cap=cost_neutral_earnings_cap,
                slots=cost_neutral_slots or [False] * len(import_prices),
                forecast_import_cost=cost_neutral_forecast_import_cost,
                fixed_cost_allowance=cost_neutral_fixed_cost_allowance,
            )
        else:
            cost_neutral_plan = cost_neutral_plan.normalized(len(import_prices))
        cost_neutral_settlement_active = bool(
            cost_neutral_plan is not None
            and any(day is not None for day in cost_neutral_plan.day_ids)
        )
        provisional_grid_import, _ = self._grid_flows_from_schedule(
            schedule,
            len(import_prices),
            solar,
            load,
        )
        effective_cost_neutral_caps = (
            self._cost_neutral_effective_earnings_caps_by_day(
                grid_import_kw=provisional_grid_import,
                import_prices=import_prices,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
                plan=cost_neutral_plan,
                schedule=schedule,
                solar=solar,
                load=load,
                export_prices=export_prices,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
            )
        )
        planned_cost_neutral_by_day: dict[str, float] = {}
        schedule, _ = self.enforce_cost_neutral_schedule(
            schedule,
            export_prices=export_prices,
            solar=solar,
            load=load,
            earnings_cap=None,
            cost_neutral_slots=cost_neutral_slots,
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            export_bonus_group_ids=self._quota_export_group_ids,
            export_bonus_caps_by_group=self._quota_export_caps_by_group,
            cost_neutral_plan=cost_neutral_plan,
            earnings_caps_by_day=effective_cost_neutral_caps,
            planned_earnings_by_day=planned_cost_neutral_by_day,
        )
        actions = list(schedule.actions or [])
        if initial_soc is None and actions and actions[0].soc is not None:
            first = actions[0]
            first_delta = (
                max(0.0, first.battery_charge_w) / 1000.0 * self.efficiency
                - max(0.0, first.battery_discharge_w)
                / 1000.0
                / self.efficiency
            ) * self.dt_hours / self.capacity_kwh
            initial_soc = float(first.soc) - first_delta

        if initial_soc is not None and self.capacity_kwh > 0:
            soc_cursor = max(0.0, min(1.0, float(initial_soc)))
            free_import_command_slots = list(
                result.free_import_command_slots or []
            )
            modeled_backup_reserve = optimizer_reserve
            if modeled_backup_reserve is None:
                modeled_backup_reserve = (
                    result.modeled_backup_reserve
                    if result.modeled_backup_reserve is not None
                    else self.backup_reserve
                )
            modeled_backup_reserve = max(
                0.0,
                min(1.0, float(modeled_backup_reserve)),
            )
            if getattr(self, "hardware_reserve_known", False):
                physical_floor = min(
                    soc_cursor,
                    max(0.0, min(1.0, self.hardware_reserve)),
                )
            else:
                physical_floor = min(soc_cursor, modeled_backup_reserve)
            grid_charge_soc_cap = max(
                0.0,
                min(
                    1.0,
                    float(getattr(self, "grid_charge_soc_cap", 1.0) or 0.0),
                ),
            )
            grid_charge_cap_active = grid_charge_soc_cap < 0.999

            def _modeled_export_floor(idx: int) -> float:
                floor = result.modeled_export_reserve_floor
                if floor is None:
                    floor = self._configured_export_reserve_floor_for_range(
                        idx, idx + 1
                    )
                slot_floors = result.modeled_export_reserve_floor_slots
                if slot_floors is not None and idx < len(slot_floors):
                    floor = max(float(floor or 0.0), float(slot_floors[idx] or 0.0))
                protection_floors = result.future_export_protection_floor_slots
                if protection_floors is not None and idx < len(protection_floors):
                    floor = max(
                        float(floor or 0.0),
                        float(protection_floors[idx] or 0.0),
                    )
                return max(0.0, min(1.0, float(floor or 0.0)))

            restamped: list[ScheduleAction] = []
            for idx, action in enumerate(actions):
                emitted_action = action.action
                preserve_free_charge_command = (
                    action.action == "charge"
                    and not grid_charge_cap_active
                    and (
                        (
                            idx < len(free_import_command_slots)
                            and free_import_command_slots[idx]
                        )
                        or (
                            not free_import_command_slots
                            and idx < len(import_prices)
                            and import_prices[idx] <= 0.001
                        )
                    )
                )
                effective_grid_charge_w = 0.0
                solar_w = (
                    max(0.0, float(solar[idx] or 0.0)) * 1000.0
                    if idx < len(solar)
                    else 0.0
                )
                load_w = (
                    max(0.0, float(load[idx] or 0.0)) * 1000.0
                    if idx < len(load)
                    else 0.0
                )
                # The car is home load: without it, a battery serving the car
                # in self-consumption gets clipped to house-only discharge and
                # restamped with a flat SOC it will not actually hold.
                load_w += max(
                    0.0, float(getattr(action, "ev_charge_w", 0.0) or 0.0)
                )
                net_home_w = max(0.0, load_w - solar_w)
                solar_surplus_w = max(0.0, solar_w - load_w)
                charge_w = max(0.0, float(action.battery_charge_w or 0.0))
                discharge_w = max(0.0, float(action.battery_discharge_w or 0.0))
                if action.action == "idle":
                    charge_w = 0.0
                    discharge_w = 0.0
                elif action.action == "charge":
                    discharge_w = 0.0
                elif action.action in ("export", "discharge"):
                    charge_w = 0.0
                elif action.action in ("self_consumption", "consume"):
                    # Natural operation can serve local imbalance only; it must
                    # not hide an unlabelled battery export or grid top-up.
                    charge_w = min(charge_w, solar_surplus_w)
                    discharge_w = min(discharge_w, net_home_w)
                elif action.action == "off_grid":
                    # Islanded operation must locally serve load or absorb solar
                    # before curtailing any remainder.
                    charge_w = solar_surplus_w
                    discharge_w = net_home_w

                charge_room_w = (
                    max(0.0, 1.0 - soc_cursor)
                    * self.capacity_kwh
                    * 1000.0
                    / max(self.efficiency * self.dt_hours, 1e-9)
                )
                charge_w = min(charge_w, self.max_charge_w, charge_room_w)
                if action.action == "charge" and charge_w > 0:
                    solar_charge_w = min(charge_w, solar_surplus_w)
                    grid_charge_w = max(0.0, charge_w - solar_charge_w)
                    if grid_charge_cap_active and action.control_source != "manual":
                        allowed_grid_charge_w = (
                            max(0.0, grid_charge_soc_cap - soc_cursor)
                            * self.capacity_kwh
                            * 1000.0
                            / max(self.efficiency * self.dt_hours, 1e-9)
                        )
                        grid_charge_w = min(grid_charge_w, allowed_grid_charge_w)
                    charge_w = solar_charge_w + grid_charge_w
                    effective_grid_charge_w = grid_charge_w

                discharge_floor = physical_floor
                if (
                    action.action in ("export", "discharge")
                    and action.control_source != "manual"
                ):
                    discharge_floor = max(
                        discharge_floor,
                        modeled_backup_reserve,
                        _modeled_export_floor(idx),
                    )
                discharge_room_w = (
                    max(0.0, soc_cursor - discharge_floor)
                    * self.capacity_kwh
                    * 1000.0
                    * self.efficiency
                    / max(self.dt_hours, 1e-9)
                )
                discharge_w = min(
                    discharge_w,
                    self.max_discharge_w,
                    discharge_room_w,
                )

                if ac_limit is not None:
                    # A spread/bridge can increase discharge or remove the
                    # DC charge that made the original solar output possible.
                    # Round available headroom down to emitted tenths of a watt.
                    headroom_w = max(0., ac_limit * 1000 - solar_w)
                    discharge_w = min(discharge_w, math.floor(headroom_w * 10 + 1e-8) / 10)
                    if idx < len(solar):
                        solar[idx] = min(solar[idx], ac_limit + round(charge_w, 1) / 1000.)

                if action.action in ("export", "discharge"):
                    # Preserve local load first, then cap the intentional battery
                    # export to the remaining site and battery export headroom.
                    home_discharge_w = min(discharge_w, net_home_w)
                    battery_export_w = max(0.0, discharge_w - home_discharge_w)
                    if self.max_battery_export_w is not None:
                        battery_export_w = min(
                            battery_export_w,
                            self.max_battery_export_w,
                        )
                    slot_export_limit_kw = self._grid_export_limit_kw_for_range(
                        idx, idx + 1
                    )
                    if slot_export_limit_kw is not None:
                        battery_export_w = min(
                            battery_export_w,
                            max(0.0, slot_export_limit_kw * 1000.0 - solar_surplus_w),
                        )
                    discharge_w = home_discharge_w + battery_export_w

                soc_cursor += (
                    charge_w / 1000.0 * self.efficiency
                    - discharge_w / 1000.0 / self.efficiency
                ) * self.dt_hours / self.capacity_kwh
                soc_cursor = max(physical_floor, min(1.0, soc_cursor))

                power_w = float(action.power_w or 0.0)
                if action.action == "charge":
                    # Free import keeps the charge command for the whole slot
                    # only when no lower grid-charge SOC cap is active. A user
                    # cap clips both modeled energy and physical commands.
                    if (
                        effective_grid_charge_w <= ACTION_THRESHOLD_W
                        and not preserve_free_charge_command
                        and action.control_source != "manual"
                    ):
                        emitted_action = "self_consumption"
                        power_w = charge_w
                    elif not preserve_free_charge_command:
                        power_w = min(power_w, charge_w)
                elif action.action in ("export", "discharge"):
                    home_discharge_w = min(
                        discharge_w,
                        net_home_w,
                    )
                    battery_export_w = max(0.0, discharge_w - home_discharge_w)
                    emitted_battery_export_w = round(battery_export_w, 1)
                    if (
                        emitted_battery_export_w <= ACTION_THRESHOLD_W
                        and action.control_source != "manual"
                    ):
                        emitted_action = "self_consumption"
                        discharge_w = home_discharge_w
                        power_w = discharge_w
                    else:
                        power_w = battery_export_w
                elif action.action in ("self_consumption", "consume", "off_grid"):
                    power_w = discharge_w if discharge_w > 0 else charge_w
                else:
                    power_w = 0.0
                restamped.append(
                    # replace() keeps the fields this restamp does not touch --
                    # notably ev_charge_w, which a hand-listed rebuild zeroed on
                    # every solve, erasing the car from the published plan.
                    replace(
                        action,
                        action=emitted_action,
                        power_w=round(power_w, 1),
                        soc=round(soc_cursor, 4),
                        battery_charge_w=round(charge_w, 1),
                        battery_discharge_w=round(discharge_w, 1),
                    )
                )
            schedule = OptimizationSchedule(
                actions=restamped,
                predicted_cost=schedule.predicted_cost,
                predicted_savings=schedule.predicted_savings,
                last_updated=schedule.last_updated,
            )

        if not self._smart_solar_starts_remain_eligible(result.lp_stats, schedule, solar, load):
            # Reject the overlay, not the jointly solved controls. The
            # original rendered schedule already passed the same check.
            result.lp_stats["smart_solar_rejected_overlay"] = True
            return result

        n = min(
            len(schedule.actions or []),
            len(import_prices),
            len(export_prices),
            len(solar),
            len(load),
        )
        export_bonus_prices = self._pad_array(export_bonus_prices, n, 0.0)
        import_bonus_prices = self._pad_array(import_bonus_prices, n, 0.0)
        grid_import, grid_export = self._grid_flows_from_schedule(
            schedule,
            n,
            solar,
            load,
        )
        if not self._smart_boost_sources_remain_eligible(result, schedule, [kw * 1000. for kw in grid_import]):
            result.lp_stats["smart_boost_rejected_overlay"] = True
            return result
        bonus_export = self._allocate_capped_bonus(
            grid_export,
            export_bonus_prices,
            export_bonus_cap_kwh,
            self._quota_export_group_ids,
            self._quota_export_caps_by_group,
        )
        bonus_import = self._allocate_capped_bonus(
            grid_import,
            import_bonus_prices,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )
        n_24h = min(n, int(24 * 60 / self.interval_minutes))
        predicted_cost = sum(
            import_prices[t] * grid_import[t] * self.dt_hours
            - import_bonus_prices[t] * bonus_import[t] * self.dt_hours
            - export_prices[t] * grid_export[t] * self.dt_hours
            - export_bonus_prices[t] * bonus_export[t] * self.dt_hours
            for t in range(n_24h)
        )
        # Baseline is "this house without a battery" -- the car still
        # charges in that world, so the comparison keeps its draw. Without it
        # the car's import cost reads as money the optimizer lost.
        reconcile_ev_kw = [
            max(0.0, float(getattr(a, "ev_charge_w", 0.0) or 0.0)) / 1000.0
            for a in (schedule.actions or [])
        ]
        baseline_cost = self._calculate_baseline_cost(
            n_24h,
            import_prices,
            export_prices,
            solar,
            [
                value + (reconcile_ev_kw[t] if t < len(reconcile_ev_kw) else 0.0)
                for t, value in enumerate(load)
            ],
            export_bonus_prices=export_bonus_prices,
            export_bonus_cap_kwh=export_bonus_cap_kwh,
            import_bonus_prices=import_bonus_prices,
            import_bonus_cap_kwh=import_bonus_cap_kwh,
        )
        schedule.predicted_cost = round(predicted_cost, 2)
        schedule.predicted_savings = round(baseline_cost - predicted_cost, 2)
        result.schedule = schedule
        if ac_limit is not None:
            result.solar_curtailment_w = [
                max(0., available_solar[t] - value) * 1000 for t, value in enumerate(solar)
            ]
        result.grid_import_w = [value * 1000 for value in grid_import]
        result.grid_export_w = [value * 1000 for value in grid_export]
        prior_by_vehicle = dict(result.ev_charge_by_vehicle_w or {})
        reconciled_by_vehicle_w = {
            vehicle_id: [0.0] * n for vehicle_id in prior_by_vehicle
        }
        for idx in range(n):
            target_w = (
                reconcile_ev_kw[idx] * 1000.0
                if idx < len(reconcile_ev_kw)
                else 0.0
            )
            prior_total_w = sum(
                max(0.0, float(series[idx] or 0.0))
                for series in prior_by_vehicle.values()
                if idx < len(series)
            )
            if prior_total_w > 1e-9:
                for vehicle_id, series in prior_by_vehicle.items():
                    prior_w = (
                        max(0.0, float(series[idx] or 0.0))
                        if idx < len(series)
                        else 0.0
                    )
                    reconciled_by_vehicle_w[vehicle_id][idx] = (
                        target_w * prior_w / prior_total_w
                    )
            elif target_w > 1e-9:
                reconciled_by_vehicle_w.setdefault("_combined", [0.0] * n)[
                    idx
                ] = target_w
        result.ev_charge_by_vehicle_w = reconciled_by_vehicle_w
        if cost_neutral_settlement_active:
            prior_sources_by_vehicle_w = dict(result.ev_source_by_vehicle_w or {})
            blocked_slots = block_battery_charge or []
            battery_grid_charge_allowed = [
                permitted and not (slot < len(blocked_slots) and blocked_slots[slot])
                for slot, permitted in enumerate(getattr(result, "battery_grid_charge_allowed", ()))
            ]
            reconciled_sources = _reconcile_ev_sources_to_schedule(
                {
                    vehicle_id: [value / 1000.0 for value in series]
                    for vehicle_id, series in reconciled_by_vehicle_w.items()
                },
                {
                    vehicle_id: {
                        source: [value / 1000.0 for value in series]
                        for source, series in sources.items()
                    }
                    for vehicle_id, sources in prior_sources_by_vehicle_w.items()
                },
                schedule,
                list(solar[:n]),
                list(load[:n]),
                list(grid_import[:n]),
                grid_reallocation_allowed=getattr(
                    result, "ev_grid_reallocation_allowed", None
                ),
                solar_reallocation_allowed=getattr(
                    result, "ev_solar_reallocation_allowed", None
                ),
                max_grid_import_kw=self.max_grid_import_kw,
                battery_grid_charge_allowed=battery_grid_charge_allowed,
                ev_battery_reallocation_floor=result.ev_battery_reallocation_floor,
                guarded_battery_slots=result._boost_source_limits,
            )
            if reconciled_sources is None:
                _LOGGER.warning(
                    "Final schedule cannot physically reconcile EV source ledger; "
                    "discarding the joint plan and using native self-consumption"
                )
                # Drop the unverified EV directives and rebuild flows from native
                # operation. Keep independently forecast load in the input and
                # let the next solve propose a fresh joint plan.
                hold = self._solve_self_consumption_hold(
                    n, import_prices, export_prices, solar, load,
                    initial_soc if initial_soc is not None else 0.0,
                    cost_function="cost", block_battery_charge=block_battery_charge,
                    allow_grid_charge=False, disable_idle=True,
                    schedule_timestamps=[
                        action.timestamp for action in schedule.actions[:n]
                    ],
                    export_bonus_prices=export_bonus_prices,
                    export_bonus_cap_kwh=export_bonus_cap_kwh,
                    import_bonus_prices=import_bonus_prices,
                    import_bonus_cap_kwh=import_bonus_cap_kwh,
                )
                hold.solve_time_s = result.solve_time_s
                hold.lp_stats = {
                    key: result.lp_stats[key]
                    for key in ("fallback_reason", "error", "message")
                    if key in result.lp_stats
                }
                hold.lp_stats["ev_sources_reconciled_to_schedule"] = False
                return hold
            result.ev_source_by_vehicle_w = {
                vehicle_id: {
                    source: [value * 1000 for value in series]
                    for source, series in sources.items()
                }
                for vehicle_id, sources in reconciled_sources.items()
            }
            result.lp_stats["ev_sources_reconciled_to_schedule"] = True
        else:
            # Non-Cost-Neutral EV attribution remains the solver/fallback
            # policy ledger; this reconciliation is only for the confirmed
            # settlement path whose final battery export is clipped.
            prior_sources_by_vehicle_w = dict(result.ev_source_by_vehicle_w or {})
            result.ev_source_by_vehicle_w = {
                vehicle_id: {
                    source: [0.0] * n for source in ("grid", "solar", "battery")
                }
                for vehicle_id in reconciled_by_vehicle_w
            }
            for vehicle_id, target_series in reconciled_by_vehicle_w.items():
                prior_sources = prior_sources_by_vehicle_w.get(vehicle_id, {}) or {}
                for idx, target_w in enumerate(target_series):
                    prior_total_w = sum(
                        max(
                            0.0,
                            float(
                                (prior_sources.get(source, []) or [])[idx]
                                if idx < len(prior_sources.get(source, []) or [])
                                else 0.0
                            ),
                        )
                        for source in ("grid", "solar", "battery")
                    )
                    if prior_total_w <= 1e-9:
                        continue
                    for source in ("grid", "solar", "battery"):
                        prior_series = prior_sources.get(source, []) or []
                        prior_w = (
                            max(0.0, float(prior_series[idx] or 0.0))
                            if idx < len(prior_series)
                            else 0.0
                        )
                        result.ev_source_by_vehicle_w[vehicle_id][source][idx] = (
                            target_w * prior_w / prior_total_w
                        )
        result.battery_to_grid_w = [
            max(
                0.0,
                float(action.battery_discharge_w or 0.0)
                - max(
                    0.0,
                    (
                        float(load[idx] if idx < len(load) else 0.0)
                        - float(solar[idx] if idx < len(solar) else 0.0)
                    ) * 1000.0
                    + max(
                        0.0,
                        float(getattr(action, "ev_charge_w", 0.0) or 0.0),
                    ),
                ),
            )
            for idx, action in enumerate(schedule.actions[:n])
        ]
        export_constraints = result.lp_stats.get("battery_export_constraints")
        protection_floors = result.future_export_protection_floor_slots
        if isinstance(export_constraints, dict) and protection_floors:
            export_constraints["future_planned_export_kwh"] = round(
                sum(
                    result.battery_to_grid_w[idx]
                    / 1000.0
                    * self.dt_hours
                    for idx in range(min(n, len(protection_floors)))
                    if protection_floors[idx] > 0.0
                ),
                6,
            )
        if cost_neutral_plan is not None:
            result.lp_stats["cost_neutral_earnings_caps_by_day"] = {
                day: round(value, 6)
                for day, value in effective_cost_neutral_caps.items()
            }
            result.lp_stats["cost_neutral_baseline_earnings_caps_by_day"] = {
                day: round(value, 6)
                for day, value in (
                    cost_neutral_plan.earnings_caps_by_day.items()
                )
            }
            result.lp_stats["cost_neutral_planned_earnings_by_day"] = {
                day: round(value, 6)
                for day, value in planned_cost_neutral_by_day.items()
            }
            current_day = cost_neutral_plan.current_day
            if current_day in effective_cost_neutral_caps:
                result.lp_stats["cost_neutral_planned_earnings"] = round(
                    planned_cost_neutral_by_day.get(current_day, 0.0),
                    6,
                )
                result.lp_stats["cost_neutral_earnings_cap"] = round(
                    effective_cost_neutral_caps[current_day],
                    6,
                )
                result.lp_stats["cost_neutral_baseline_earnings_cap"] = round(
                    cost_neutral_plan.earnings_caps_by_day[current_day],
                    6,
                )
        if result.feasible:
            result.reserve_recommendation = self._build_reserve_recommendation(
                schedule,
                solar,
                load,
            )
        if _suppress_micro_exports:
            result = self._finalize_cost_neutral_micro_exports(
                result, plan=cost_neutral_plan,
                import_prices=import_prices, export_prices=export_prices,
                solar=available_solar, load=load, initial_soc=initial_soc,
                optimizer_reserve=optimizer_reserve,
                block_battery_charge=block_battery_charge,
                export_bonus_prices=export_bonus_prices,
                export_bonus_cap_kwh=export_bonus_cap_kwh,
                import_bonus_prices=import_bonus_prices,
                import_bonus_cap_kwh=import_bonus_cap_kwh,
            )
        return result

    def _allocate_capped_bonus(
        self,
        flows: list[float],
        bonus_prices: list[float],
        cap_kwh: float | None,
        group_ids: list[str | None] | None = None,
        caps_by_group: dict[str, float] | None = None,
    ) -> list[float]:
        """Assign the first ``cap_kwh`` of bonus-priced flow to the bonus bucket."""
        bonus = [0.0] * len(flows)
        grouped = bool(caps_by_group and group_ids and any(group_ids))
        remaining_by_group = (
            {
                str(key): max(0.0, float(value))
                for key, value in (caps_by_group or {}).items()
            }
            if grouped
            else {"__all__": max(0.0, float(cap_kwh or 0.0))}
        )
        if not any(value > 0 for value in remaining_by_group.values()):
            return bonus
        dt = self.dt_hours
        for t in range(len(flows)):
            if t >= len(bonus_prices) or bonus_prices[t] <= 0:
                continue
            group = (
                str(group_ids[t])
                if grouped and t < len(group_ids or []) and group_ids[t] is not None
                else "__all__"
            )
            remaining = remaining_by_group.get(group, 0.0)
            take_kw = min(flows[t], remaining / dt)
            if take_kw <= 0:
                continue
            bonus[t] = take_kw
            remaining_by_group[group] = max(0.0, remaining - take_kw * dt)
        return bonus

    def _quota_backed_free_import_command_slots(
        self,
        import_prices: list[float],
        import_bonus_prices: list[float],
        import_bonus_cap_kwh: float | None,
        solar: list[float],
        load: list[float],
    ) -> list[bool]:
        """Return free slots whose remaining tariff credit covers the command."""
        n = min(
            len(import_prices),
            len(import_bonus_prices),
            len(solar),
            len(load),
        )
        slots = [False] * n
        group_ids = list(self._quota_import_group_ids or [None] * n)[:n]
        if len(group_ids) < n:
            group_ids.extend([None] * (n - len(group_ids)))
        grouped = bool(self._quota_import_caps_by_group and any(group_ids))
        quota_by_group = (
            {
                str(key): max(0.0, float(value))
                for key, value in self._quota_import_caps_by_group.items()
            }
            if grouped
            else {"__all__": max(0.0, float(import_bonus_cap_kwh or 0.0))}
        )
        candidate_slots_by_group: dict[str, list[int]] = {}
        potential_import_by_group: dict[str, float] = {}
        baseline_import_by_group: dict[str, float] = {}
        command_increment_by_slot: dict[int, float] = {}

        for idx in range(n):
            try:
                base_price = float(import_prices[idx] or 0.0)
                bonus_price = max(0.0, float(import_bonus_prices[idx] or 0.0))
            except (TypeError, ValueError):
                continue

            # Native zero-price tariffs are free independently of any optional
            # settlement bonus or its remaining quota.
            if base_price <= 0.001:
                slots[idx] = True
                continue
            if bonus_price <= 0.001:
                continue

            group = (
                str(group_ids[idx])
                if grouped and group_ids[idx] is not None
                else "__all__"
            )
            if quota_by_group.get(group, 0.0) <= 1e-9:
                continue

            load_kw = float(load[idx] or 0.0)
            solar_kw = float(solar[idx] or 0.0)
            net_home_kw = max(0.0, load_kw - solar_kw)
            free_command_candidate = base_price - bonus_price <= 0.001
            site_cap_safe = True
            # Quota settlement and the site cap both apply to net grid import:
            # household load plus battery charge, offset by concurrent solar.
            if self.target_charge_power_supported:
                requested_charge_kw = self._charge_limit_kw(
                    load_kw,
                    solar_kw,
                    True,
                )
                potential_site_import_kw = max(
                    0.0,
                    load_kw + requested_charge_kw - solar_kw,
                )
            else:
                fixed_command_site_import_kw = max(
                    0.0,
                    load_kw + self.max_charge_kw - solar_kw,
                )
                site_cap_safe = (
                    self.max_grid_import_kw is None
                    or fixed_command_site_import_kw
                    <= self.max_grid_import_kw + 1e-9
                )
                potential_site_import_kw = (
                    fixed_command_site_import_kw
                    if free_command_candidate and site_cap_safe
                    else net_home_kw
                )
            potential_import_kwh = (
                potential_site_import_kw * self.dt_hours
            )
            baseline_import_kwh = net_home_kw * self.dt_hours
            potential_import_by_group[group] = (
                potential_import_by_group.get(group, 0.0)
                + potential_import_kwh
            )
            baseline_import_by_group[group] = (
                baseline_import_by_group.get(group, 0.0)
                + baseline_import_kwh
            )
            command_increment_by_slot[idx] = max(
                0.0,
                potential_import_kwh - baseline_import_kwh,
            )
            if not free_command_candidate:
                continue
            if not site_cap_safe:
                continue
            candidate_slots_by_group.setdefault(group, []).append(idx)

        # Fixed-power systems select chronological whole command slots that fit
        # the residual quota. Target-power systems retain the all-or-nothing
        # command mask; when it is false their ordinary LP can allocate a
        # fractional residual credit to a bounded hardware power target.
        for group, candidate_slots in candidate_slots_by_group.items():
            if not self.target_charge_power_supported:
                # A fixed-power actuator can still use a partial free window as
                # long as every emitted command is a whole, quota-safe slot.
                # Reserve forecast home import for the complete tariff group,
                # then spend only the remaining allowance on chronological
                # full-rate commands. This keeps the active free window useful
                # without asking hardware to honor a fractional power target.
                remaining_command_kwh = max(
                    0.0,
                    quota_by_group.get(group, 0.0)
                    - baseline_import_by_group.get(group, 0.0),
                )
                for idx in candidate_slots:
                    command_increment_kwh = command_increment_by_slot.get(
                        idx,
                        0.0,
                    )
                    if command_increment_kwh > remaining_command_kwh + 1e-9:
                        continue
                    slots[idx] = True
                    remaining_command_kwh = max(
                        0.0,
                        remaining_command_kwh - command_increment_kwh,
                    )
                continue
            if (
                quota_by_group.get(group, 0.0) + 1e-9
                < potential_import_by_group.get(group, 0.0)
            ):
                continue
            for idx in candidate_slots:
                slots[idx] = True

        return slots

    def _block_partial_quota_charge_without_power_control(
        self,
        import_prices: list[float],
        import_bonus_prices: list[float],
        import_bonus_cap_kwh: float | None,
        solar: list[float],
        load: list[float],
        grid_charge_allowed: list[bool],
    ) -> list[bool]:
        """Block bounded quota charge when hardware can only charge at full rate."""
        if self.target_charge_power_supported:
            return grid_charge_allowed
        has_import_quota = bool(
            any(self._quota_import_caps_by_group.values())
            or float(import_bonus_cap_kwh or 0.0) > 1e-9
        )
        if not has_import_quota:
            return grid_charge_allowed

        free_command_slots = self._quota_backed_free_import_command_slots(
            import_prices,
            import_bonus_prices,
            import_bonus_cap_kwh,
            solar,
            load,
        )
        safe_grid_charge_allowed = list(grid_charge_allowed)
        blocked = 0
        n = min(
            len(import_prices),
            len(import_bonus_prices),
            len(free_command_slots),
            len(safe_grid_charge_allowed),
        )
        for idx in range(n):
            try:
                base_price = float(import_prices[idx] or 0.0)
                bonus_price = max(
                    0.0,
                    float(import_bonus_prices[idx] or 0.0),
                )
            except (TypeError, ValueError):
                continue
            quota_backed_candidate = (
                base_price > 0.001
                and bonus_price > 0.001
            )
            if (
                quota_backed_candidate
                and not free_command_slots[idx]
                and safe_grid_charge_allowed[idx]
            ):
                safe_grid_charge_allowed[idx] = False
                blocked += 1

        if blocked:
            _LOGGER.info(
                "Blocked grid charging in %d partially quota-backed free slots "
                "because the battery cannot honor a bounded charge target",
                blocked,
            )
        return safe_grid_charge_allowed

    def _calculate_baseline_cost(
        self,
        n: int,
        import_prices: list[float],
        export_prices: list[float],
        solar: list[float],
        load: list[float],
        *,
        export_bonus_prices: list[float] | None = None,
        export_bonus_cap_kwh: float | None = None,
        import_bonus_prices: list[float] | None = None,
        import_bonus_cap_kwh: float | None = None,
    ) -> float:
        """
        Calculate baseline cost without battery.

        All load from grid, all excess solar exported.
        """
        dt = self.dt_hours
        bonus_prices = export_bonus_prices or [0.0] * n
        import_bonus = import_bonus_prices or [0.0] * n
        baseline_import = [max(0.0, load[t] - solar[t]) for t in range(n)]
        baseline_export = [max(0.0, solar[t] - load[t]) for t in range(n)]
        bonus_import_flow = self._allocate_capped_bonus(
            baseline_import,
            import_bonus,
            import_bonus_cap_kwh,
            self._quota_import_group_ids,
            self._quota_import_caps_by_group,
        )
        bonus_export_flow = self._allocate_capped_bonus(
            baseline_export,
            bonus_prices,
            export_bonus_cap_kwh,
            self._quota_export_group_ids,
            self._quota_export_caps_by_group,
        )

        cost = sum(
            import_prices[t] * baseline_import[t] * dt
            - import_bonus[t] * bonus_import_flow[t] * dt
            - export_prices[t] * baseline_export[t] * dt
            - bonus_prices[t] * bonus_export_flow[t] * dt
            for t in range(n)
        )

        return round(cost, 2)

    def _empty_result(self) -> OptimizerResult:
        """Return an empty result when no data is available."""
        return OptimizerResult(
            schedule=OptimizationSchedule(
                actions=[],
                predicted_cost=0.0,
                predicted_savings=0.0,
                last_updated=dt_util.now(),
            ),
            solver_used="none",
            feasible=False,
        )
