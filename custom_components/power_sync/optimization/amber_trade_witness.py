"""Detached, conservative evidence for a current Amber battery trade.

This module deliberately has no coordinator or Home Assistant dependency.  A
caller supplies an already-detached optimizer, keyword arguments and selected
result; the helper makes exactly one counterfactual solve with only the current
trade permission removed.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any, Literal


TradeKind = Literal["charge", "discharge"]

# Do not turn numerical residue into a live command decision.  Optimizer flows
# are expressed in watts, while prices are dollars/kWh.
_FLOW_TOLERANCE_W = 1.0
_ENERGY_TOLERANCE_KWH = 0.001
_SOC_TOLERANCE = 1e-4
_PRICE_TOLERANCE_CENTS = 1e-6
_CASH_TOLERANCE_DOLLARS = 1e-6


@dataclass(frozen=True)
class TradeWitness:
    """A pairwise, one-sided cash-flow witness for one present-slot trade.

    ``rejects`` only returns true when the detached alternative is verified
    cheaper at an adverse live price.  ``static_*`` contain reconciled cash
    flows for all unchanged prices; current-slot target energy is represented
    separately so no LP objective or per-watt objective allocation is used.
    """

    kind: TradeKind
    reference_cents: float
    selected_static_cost: float
    alternative_static_cost: float
    selected_current_energy_kwh: float
    alternative_current_energy_kwh: float

    def rejects(self, live_cents: float) -> bool:
        """Whether the alternative is strictly cheaper at ``live_cents``.

        Import prices and the externally supplied live value are in cents/kWh.
        Discharge uses positive earnings cents/kWh, rather than an adapter's
        possible raw negative export-price convention.
        """
        try:
            live = float(live_cents)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(live):
            return False

        # A witness is not a generic optimisation replacement.  Preserve the
        # selected plan at its reference price and whenever live pricing is in
        # its favour.
        if self.kind == "charge":
            if live <= self.reference_cents + _PRICE_TOLERANCE_CENTS:
                return False
            selected = self.selected_static_cost + live / 100.0 * self.selected_current_energy_kwh
            alternative = self.alternative_static_cost + live / 100.0 * self.alternative_current_energy_kwh
        else:
            if live >= self.reference_cents - _PRICE_TOLERANCE_CENTS:
                return False
            selected = self.selected_static_cost - live / 100.0 * self.selected_current_energy_kwh
            alternative = self.alternative_static_cost - live / 100.0 * self.alternative_current_energy_kwh
        return selected > alternative + _CASH_TOLERANCE_DOLLARS


def build_trade_witness(
    optimizer: Any,
    arguments: dict[str, Any],
    chosen: Any,
    kind: TradeKind,
    should_stop: Callable[[], bool],
) -> TradeWitness | None:
    """Build a detached counterfactual witness, or decline to make one.

    The caller owns detachment and solver interruption.  This function checks
    cancellation immediately before and after its single ``optimize`` call,
    does not mutate supplied objects, and intentionally declines comparisons
    with capped tariff bonuses: their settlement is non-linear without the
    optimiser's quota allocation state.
    """
    if kind not in ("charge", "discharge") or not isinstance(arguments, dict):
        return None
    if _stopped(should_stop):
        return None

    horizon = _horizon(arguments)
    if horizon is None or not _has_comparable_prices(arguments, horizon):
        return None
    # Bonus caps make the actual cash-flow allocation depend on prior slots;
    # treating a capped credit as a fixed marginal price would be unsafe.
    if arguments.get("import_bonus_cap_kwh") is not None or arguments.get("export_bonus_cap_kwh") is not None:
        return None

    permission = "grid_charge_allowed" if kind == "charge" else "allow_battery_export"
    counterfactual = dict(arguments)
    flags = _current_flags(arguments.get(permission), horizon, kind)
    if flags is None or not flags[0]:
        return None
    flags[0] = False
    counterfactual[permission] = flags

    try:
        alternative = optimizer.optimize(**counterfactual)
    except Exception:
        # A failed or interrupted detached solve is not economic evidence.
        return None
    if _stopped(should_stop):
        return None

    dt_hours = _dt_hours(optimizer)
    if dt_hours is None:
        return None
    if not _verified_result(chosen, horizon) or not _verified_result(alternative, horizon):
        return None
    if not _same_terminal_soc(chosen, alternative):
        return None
    if not _same_ev_commitments(chosen, alternative, dt_hours):
        return None
    if not _no_simultaneous_current_grid_flow(chosen) or not _no_simultaneous_current_grid_flow(alternative):
        return None
    # A tariff event reprices only the traded side. If the other side's
    # current-slot energy differs, judging it from the old quote is unsafe.
    other_side = "grid_export_w" if kind == "charge" else "grid_import_w"
    if abs(getattr(chosen, other_side)[0] - getattr(alternative, other_side)[0]) > _FLOW_TOLERANCE_W:
        return None

    selected_action = _target_action_w(chosen, kind)
    alternative_action = _target_action_w(alternative, kind)
    if selected_action <= _FLOW_TOLERANCE_W or alternative_action > _FLOW_TOLERANCE_W:
        return None

    selected_current = _current_energy_kwh(chosen, kind, dt_hours)
    alternative_current = _current_energy_kwh(alternative, kind, dt_hours)
    if selected_current - alternative_current <= _ENERGY_TOLERANCE_KWH:
        return None

    selected_static = _static_cash_flow(chosen, arguments, kind, dt_hours, horizon)
    alternative_static = _static_cash_flow(alternative, arguments, kind, dt_hours, horizon)
    if selected_static is None or alternative_static is None:
        return None
    prices = arguments["import_prices"] if kind == "charge" else arguments["export_prices"]
    reference_cents = _number(prices[0])
    if reference_cents is None:
        return None

    return TradeWitness(
        kind=kind,
        reference_cents=reference_cents * 100.0,
        selected_static_cost=selected_static,
        alternative_static_cost=alternative_static,
        selected_current_energy_kwh=selected_current,
        alternative_current_energy_kwh=alternative_current,
    )


def _stopped(should_stop: Callable[[], bool]) -> bool:
    try:
        return bool(should_stop())
    except Exception:
        return True


def _horizon(arguments: Mapping[str, Any]) -> int | None:
    prices = arguments.get("import_prices")
    if not _sequence(prices) or not prices:
        return None
    return len(prices)


def _has_comparable_prices(arguments: Mapping[str, Any], horizon: int) -> bool:
    for name in ("import_prices", "export_prices"):
        values = arguments.get(name)
        if not _sequence(values) or len(values) < horizon:
            return False
        if any(_number(value) is None for value in values[:horizon]):
            return False
    for name in ("import_bonus_prices", "export_bonus_prices"):
        values = arguments.get(name)
        if values is not None and (
            not _sequence(values) or len(values) < horizon
            or any(_number(value) is None for value in values[:horizon])
        ):
            return False
    return True


def _current_flags(value: Any, horizon: int, kind: TradeKind) -> list[bool] | None:
    """Mirror the optimizer's public permission defaults without mutating input."""
    if value is None:
        # ``grid_charge_allowed`` defaults to true.  Export defaults false, so
        # an omitted export permission cannot support a selected export witness.
        return [kind == "charge"] * horizon
    if isinstance(value, bool):
        return [value] * horizon
    if not _sequence(value):
        return None
    default = kind == "charge"
    return [bool(value[index]) if index < len(value) else default for index in range(horizon)]


def _dt_hours(optimizer: Any) -> float | None:
    interval = _number(getattr(optimizer, "interval_minutes", 60.0))
    if interval is None or interval <= 0:
        return None
    return interval / 60.0


def _verified_result(result: Any, horizon: int) -> bool:
    if getattr(result, "feasible", False) is not True or bool(getattr(result, "degraded", False)):
        return False
    imports = _flows(result, "grid_import_w", horizon)
    exports = _flows(result, "grid_export_w", horizon)
    return imports is not None and exports is not None


def _flows(result: Any, name: str, horizon: int) -> tuple[float, ...] | None:
    values = getattr(result, name, None)
    if not _sequence(values) or len(values) < horizon:
        return None
    converted = tuple(_number(value) for value in values[:horizon])
    if any(value is None or value < -_FLOW_TOLERANCE_W for value in converted):
        return None
    return tuple(max(0.0, value) for value in converted)  # type: ignore[arg-type]


def _terminal_soc(result: Any) -> float | None:
    actions = getattr(getattr(result, "schedule", None), "actions", None)
    if not _sequence(actions) or not actions:
        return None
    soc = _number(getattr(actions[-1], "soc", None))
    if soc is None or not 0.0 <= soc <= 1.0:
        return None
    return soc


def _same_terminal_soc(chosen: Any, alternative: Any) -> bool:
    selected_soc = _terminal_soc(chosen)
    alternative_soc = _terminal_soc(alternative)
    return (
        selected_soc is not None and alternative_soc is not None
        and abs(selected_soc - alternative_soc) <= _SOC_TOLERANCE
    )


def _same_ev_commitments(chosen: Any, alternative: Any, dt_hours: float) -> bool:
    """Keep current EV draw and future energy obligations comparable."""
    selected = getattr(chosen, "ev_charge_by_vehicle_w", {})
    other = getattr(alternative, "ev_charge_by_vehicle_w", {})
    deadlines = getattr(chosen, "ev_solver_deadlines", {})
    if not _same_deadline_evidence(deadlines, getattr(alternative, "ev_solver_deadlines", {})):
        return False
    if not isinstance(selected, Mapping) or not isinstance(other, Mapping):
        return False
    if set(selected) != set(other):
        return False
    for vehicle in selected:
        left, right = selected[vehicle], other[vehicle]
        if not _sequence(left) or not _sequence(right) or len(left) != len(right):
            return False
        delta = []
        for a, b in zip(left, right):
            first, second = _number(a), _number(b)
            if first is None or second is None or min(first, second) < 0:
                return False
            delta.append((second - first) * dt_hours / 1000.0)
        if delta and (abs(delta[0]) > _ENERGY_TOLERANCE_KWH
                      or abs(math.fsum(delta)) > _ENERGY_TOLERANCE_KWH):
            return False
        for stage in deadlines.get(vehicle, ()):
            if len(stage) != 3 or not 0 <= int(stage[0]) <= len(delta):
                return False
            if math.fsum(delta[:int(stage[0])]) < -_ENERGY_TOLERANCE_KWH:
                return False
    return True


def _same_deadline_evidence(selected: Any, other: Any) -> bool:
    if not isinstance(selected, Mapping) or not isinstance(other, Mapping):
        return False
    if set(selected) != set(other):
        return False
    for vehicle in selected:
        left, right = selected[vehicle], other[vehicle]
        if not _sequence(left) or not _sequence(right) or len(left) != len(right):
            return False
        for first, second in zip(left, right):
            if not _sequence(first) or not _sequence(second) or len(first) != len(second):
                return False
            for first_value, second_value in zip(first, second):
                a, b = _number(first_value), _number(second_value)
                if a is None or b is None or abs(a - b) > _SOC_TOLERANCE:
                    return False
    return True


def _no_simultaneous_current_grid_flow(result: Any) -> bool:
    imports = _flows(result, "grid_import_w", 1)
    exports = _flows(result, "grid_export_w", 1)
    return imports is not None and exports is not None and not (
        imports[0] > _FLOW_TOLERANCE_W and exports[0] > _FLOW_TOLERANCE_W
    )


def _target_action_w(result: Any, kind: TradeKind) -> float:
    actions = getattr(getattr(result, "schedule", None), "actions", None)
    if not _sequence(actions) or not actions:
        return 0.0
    if kind == "charge":
        if getattr(actions[0], "action", None) != "charge":
            return 0.0  # Self-consumption can still accept solar surplus.
        return max(0.0, _number(getattr(actions[0], "battery_charge_w", None)) or 0.0)
    values = getattr(result, "battery_to_grid_w", None)
    if _sequence(values) and values:
        return max(0.0, _number(values[0]) or 0.0)
    exports = getattr(getattr(result, "schedule", None), "battery_export_w", None)
    if _sequence(exports) and exports:
        return max(0.0, _number(exports[0]) or 0.0)
    return 0.0


def _current_energy_kwh(result: Any, kind: TradeKind, dt_hours: float) -> float:
    name = "grid_import_w" if kind == "charge" else "grid_export_w"
    flows = _flows(result, name, 1)
    return 0.0 if flows is None else flows[0] * dt_hours / 1000.0


def _static_cash_flow(
    result: Any, arguments: Mapping[str, Any], kind: TradeKind, dt_hours: float, horizon: int,
) -> float | None:
    imports = _flows(result, "grid_import_w", horizon)
    exports = _flows(result, "grid_export_w", horizon)
    if imports is None or exports is None:
        return None
    import_prices = arguments["import_prices"]
    export_prices = arguments["export_prices"]
    import_bonus = arguments.get("import_bonus_prices") or [0.0] * horizon
    export_bonus = arguments.get("export_bonus_prices") or [0.0] * horizon
    total = 0.0
    for index in range(horizon):
        buy = _number(import_prices[index])
        sell = _number(export_prices[index])
        buy_bonus = _number(import_bonus[index])
        sell_bonus = _number(export_bonus[index])
        if None in (buy, sell, buy_bonus, sell_bonus):
            return None
        # The live price replaces only the current side being witnessed.  The
        # opposite side and all later terms remain at their planned prices.
        if index == 0 and kind == "charge":
            buy = 0.0
        if index == 0 and kind == "discharge":
            sell = 0.0
        total += ((buy - buy_bonus) * imports[index] - (sell + sell_bonus) * exports[index]) * dt_hours / 1000.0
    return total if math.isfinite(total) else None


def _sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
