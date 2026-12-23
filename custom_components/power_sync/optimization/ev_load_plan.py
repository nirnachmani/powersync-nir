"""EV charging demand expressed for the LP battery optimizer.

The home-load forecast deliberately excludes EV charging
(``load_estimator._subtract_ev_buckets``), so the optimizer has historically
planned battery charge windows as if the whole grid import limit were
available. This module carries the missing demand in two forms:

* :func:`ev_charge_bounds_kw` — per-period charging capability, used to bound
  the LP's ``ev_charge`` decision variable so the solver co-optimizes the car
  against the battery and the site import limit.
* :func:`expected_ev_load_kw` — a deterministic as-soon-as-possible profile
  used where co-optimization is not available (the greedy fallback), so the
  battery plan still accounts for the car rather than over-committing import
  headroom.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timezone
import math
from typing import Iterable, Mapping, Sequence


# Charging that is scheduled but unfinished is worth more than any realistic
# import price, so the LP fills the car unless doing so is physically or
# limit-infeasible. Expressed in $/kWh against import prices in the same unit.
EV_SHORTFALL_PENALTY_PER_KWH = 100.0


def smart_schedule_min_amps(hass, entry, vehicle_id, configured_min, *, charger_type=None) -> float:
    """Resolve the planning floor for the charger that will execute Smart."""
    minimum = float(configured_min or 0)
    from ..automations.shared_loadpoint import canonical_shared_loadpoint_id

    physical = canonical_shared_loadpoint_id(entry, vehicle_id) if entry is not None else None
    if physical == "sigenergy_charger" or (physical is None and charger_type == "sigenergy"):
        from ..automations.actions import _effective_min_charge_amps

        return _effective_min_charge_amps({"charger_type": "sigenergy", "min_charge_amps": configured_min})
    if physical != "generic_ev" or getattr(hass, "states", None) is None:
        return minimum
    from ..automations.shared_loadpoint import shared_physical_charger_fields

    entity = shared_physical_charger_fields(entry).get("charger_amps_entity")
    if not entity:
        return minimum
    from ..automations.actions import _generic_charger_entity_bounds

    entity_min, _, valid = _generic_charger_entity_bounds(hass, entity)
    return max(minimum, entity_min or 0) if valid else minimum


def smart_schedule_charger_limits_kw(settings, plan, *, hass=None, entry=None, vehicle_id=None) -> tuple[float, float]:
    """Return charger limits using the resolved physical EVSE phase count."""
    step_kw = getattr(plan, "charging_power_step_kw", None)
    if step_kw is None:
        step_kw = (
            float(getattr(settings, "voltage", 240) or 240)
            * int(getattr(settings, "phases", 1) or 1) / 1000.0
        )
    configured_kw = float(getattr(settings, "max_charge_amps", 0) or 0) * step_kw
    physical_kw = getattr(plan, "charger_power_kw", None)
    maximum_kw = min(configured_kw, physical_kw) if physical_kw is not None else configured_kw
    minimum_kw = smart_schedule_min_amps(
        hass, entry, vehicle_id, getattr(settings, "min_charge_amps", 0),
        charger_type=getattr(settings, "charger_type", None),
    ) * step_kw
    return maximum_kw, minimum_kw


@dataclass(frozen=True)
class EVOpportunisticValue:
    """Per-car value in cents per metered AC kWh, indexed by stored SoC."""

    shape: str = "fixed"
    fixed_cents: float = 35.0
    below_cutoff_cents: float = 35.0
    cutoff_soc_percent: float = 50.0
    decline_start_cents: float = 35.0
    full_soc_cents: float = 0.0

    @classmethod
    def from_config(cls, values: object) -> EVOpportunisticValue:
        if values is None:
            return cls()
        if not isinstance(values, Mapping):
            raise ValueError("EV value must be an object")
        shape = values.get("shape", "fixed")
        if not isinstance(shape, str):
            raise ValueError("Invalid EV value curve")
        fields = {
            "fixed_cents": 35.0, "below_cutoff_cents": 35.0,
            "cutoff_soc_percent": 50.0, "decline_start_cents": 35.0,
            "full_soc_cents": 0.0,
        }
        if set(values) - (fields.keys() | {"shape"}):
            raise ValueError("Unknown EV value fields")
        for key, default in fields.items():
            value = values.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (float, int)):
                raise ValueError(f"EV value field {key} must be numeric")
            try:
                fields[key] = float(value)
            except OverflowError as err:
                raise ValueError(f"EV value field {key} is out of range") from err
        return cls(shape=shape, **fields)

    def __post_init__(self) -> None:
        if self.shape not in {"fixed", "linear", "logarithmic"}:
            raise ValueError("Unknown EV value curve")
        if not 0 <= self.cutoff_soc_percent < 100:
            raise ValueError("EV value cutoff must be in [0, 100)")
        if not all(math.isfinite(x) and x >= 0 for x in (
            self.fixed_cents, self.below_cutoff_cents,
            self.decline_start_cents, self.full_soc_cents,
        )) or self.full_soc_cents > self.decline_start_cents:
            raise ValueError("Invalid EV value or ascending decline")

    def cents_per_ac_kwh(self, soc_percent: float) -> float:
        if self.shape == "fixed":
            return self.fixed_cents
        cutoff = self.cutoff_soc_percent
        if soc_percent < cutoff:
            return self.below_cutoff_cents
        x = (min(100.0, soc_percent) - cutoff) / (100.0 - cutoff)
        decline = x if self.shape == "linear" else math.log1p(9.0 * x) / math.log(10.0)
        return self.full_soc_cents + (self.decline_start_cents - self.full_soc_cents) * (1.0 - decline)

    def bands(
        self, *, capacity_kwh: float, starting_soc_percent: float,
        target_soc_percent: float,
    ) -> tuple[tuple[float, float], ...]:
        """Bounded stored-energy bands with tariff units per metered AC kWh."""
        start, end = starting_soc_percent, target_soc_percent
        if (not math.isfinite(capacity_kwh) or capacity_kwh <= 0
                or not 0 <= start < end <= 100):
            return ()
        # Each fading interval approximates the curve by its midpoint. Include
        # the cutoff separately even if it falls between whole percentages.
        boundaries = [start]
        if self.shape != "fixed":
            if start < self.cutoff_soc_percent < end:
                boundaries.append(self.cutoff_soc_percent)
            boundaries.extend(float(i) for i in range(1, 100)
                              if max(start, self.cutoff_soc_percent) < i < end)
        boundaries.append(end)
        return tuple(
            ((hi - lo) * capacity_kwh / 100, self.cents_per_ac_kwh((lo + hi) / 2) / 100)
            for lo, hi in zip(boundaries, boundaries[1:])
        )


def _finite(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


@dataclass(frozen=True)
class EVChargePlan:
    """One vehicle's charging demand over the optimization horizon.

    ``max_power_kw`` is per schedule slot and already encodes availability:
    a slot the car cannot charge in (unplugged, outside its allowed window,
    past its deadline) carries 0.0.
    """

    vehicle_id: str
    max_power_kw: tuple[float, ...]
    energy_needed_kwh: float
    charge_efficiency: float = 0.9
    min_power_kw: float = 0.0
    # Time-indexed Smart Schedule policy. Empty tuples preserve the historical
    # unconstrained source behaviour for callers that only provide physical
    # capability; normalized plans always contain one value per base slot.
    allow_grid: tuple[bool, ...] = ()
    allow_solar: tuple[bool, ...] = ()
    allow_battery: tuple[bool, ...] = ()
    min_start_soc: tuple[float, ...] = ()
    battery_floor_soc: tuple[float, ...] = ()
    stop_at_battery_floor: tuple[bool, ...] = ()
    preserve_home_battery: tuple[bool, ...] = ()
    limit_grid_import: tuple[bool, ...] = ()
    allow_min_start_solar_exception: tuple[bool, ...] = ()
    solar_battery_reserve_kw: tuple[float, ...] = ()
    window_source: tuple[str, ...] = ()
    initially_charging: bool = False
    # Speculative future visits affect battery planning, never EV directives.
    forecast_only: bool = False
    # Cumulative energy that must be delivered by a given slot, as
    # ``(last_usable_slot, kwh_by_then)`` sorted by slot. Empty means the one
    # implicit stage every single-vehicle plan has: all of its energy by its
    # own deadline. Combining vehicles is the only thing that produces more
    # than one stage, and it is the whole reason the field exists -- summing
    # two cars into one energy figure otherwise discards the earlier car's
    # deadline, letting the solver satisfy the total in a cheap window that
    # car can no longer use.
    deadline_requirements: tuple[tuple[int, float], ...] = ()
    # Current-slot opportunity is distinct from the departure requirement.
    opportunity_power_kw: float = 0.0
    opportunity_min_power_kw: float = 0.0
    # Economic-only envelope with no departure stage. Capacity is stored EV
    # kWh; marginal value is per metered AC kWh, in tariff currency.
    optional_capacity_kwh: float = 0.0
    optional_value_per_ac_kwh: float = 0.0
    # Ordered (stored kWh, tariff currency per metered AC kWh) segments.
    opportunistic_value_bands: tuple[tuple[float, float], ...] = ()
    # Live Price-Level Charge now intent, independent of forecast eligibility.
    charge_now: bool = False
    solar_priority_now: bool = False
    solar_household_buffer_kw: tuple[float, ...] = ()
    # Price-only opportunities with different recovery/ordinary cutoffs.
    # -1: below recovery SoC at slot start; +1: at or above; 0: either.
    recovery_threshold_kwh: float = 0.0
    price_soc_gate: tuple[int, ...] = ()
    # Physical headroom to full, in the same units as energy_needed_kwh.
    physical_energy_cap_kwh: float | None = None
    # Independently eligible forecast slots on a plan that also has a deadline.
    opportunistic_slots: tuple[bool, ...] = ()
    # Forecast-only Solar branch in an overlapping Price-Level slot.
    # Policy: (start SoC, stop floor, household buffer kW, parallel, reserve kW).
    solar_fallback_slots: tuple[bool, ...] = ()
    solar_fallback_policy: tuple[float, float, float, bool, float] | None = None
    solar_economic_alternative: bool = False
    # In positive-price recovery-only forecast slots, usable Solar wins.
    solar_priority_recovery_slots: tuple[bool, ...] = ()
    # Provisional hold of an already-running Price rate in the next base slot.
    price_continuation_kw: float = 0.0
    # Smart Solar Preferred only; tariff currency per AC kWh allocated from PV.
    smart_solar_preference_per_kwh: tuple[float, ...] = ()
    # Extra Smart policy intervals, not part of the legacy fallback schedule.
    smart_optimizer_only_slots: tuple[bool, ...] = ()
    # Independent Smart policy for future slots also offered to Price/Solar.
    # This is a branch of the same vehicle, not a second vehicle or deadline.
    smart_overlap: EVChargePlan | None = None
    forecast_opportunity_min_power_kw: float | None = None
    # Slot-zero alternative: max/min kW, start/stop SoC, buffer, parallel, reserve.
    current_economic_solar: tuple[float, float, float, float, float, bool, float] | None = None
    # (slot, usable hours) for a departure inside a base slot. Rate limits
    # are instantaneous and must not be scaled down to a slot average.
    partial_departure_slot: tuple[int, float] | None = None
    first_slot_remaining_hours: float | None = None
    # Shared Generic EVAC, paid Smart starts; None keeps ordinary EV policy.
    smart_boost_cutoff_soc: float | None = None
    # Confirmed selected shared Smart Solar owner at the time of the solve.
    # Forecast arbitration only; this never grants runtime actuator authority.
    smart_solar_continuity: bool = False
    # Current live Price-Level request: reserve independently planned battery PV.
    price_battery_priority_now: bool = False
    # The live paid Price lane can enforce a whole-site no-discharge hold.
    price_site_hold_now: bool = False
    # Measured shortfall for this Smart EV at its physical minimum, slot zero only.
    smart_minimum_grid_kw: float | None = None
    # A proven running paid Smart session may retain its minimum in slot zero.
    smart_paid_continuity: bool = False

    @property
    def optional_only(self) -> bool:
        return (self.optional_capacity_kwh > 1e-6
                and self.energy_needed_kwh <= 1e-6
                and not self.deadline_requirements)

    @property
    def staged_requirements(self) -> tuple[tuple[int, float], ...]:
        """Return the cumulative delivery stages, deriving the implicit one."""
        if self.deadline_requirements:
            return self.deadline_requirements
        if self.optional_only:
            return ()
        deadline = self.deadline_index
        if deadline < 0:
            return ((0, 0.0),) if self.opportunity_power_kw > 1e-6 else ()
        return ((deadline, self.energy_needed_kwh),)

    @property
    def active(self) -> bool:
        """Return whether this plan asks for any schedulable energy."""
        return (
            ((self.energy_needed_kwh > 1e-6 or self.optional_only)
             and any(power > 1e-6 for power in self.max_power_kw))
            or self.opportunity_power_kw > 1e-6
        )

    @property
    def deadline_index(self) -> int:
        """Return the last slot that can contribute, or -1 when none can."""
        for index in range(len(self.max_power_kw) - 1, -1, -1):
            if self.max_power_kw[index] > 1e-6:
                return index
        return -1


def normalize_ev_charge_plan(
    plan: EVChargePlan | None,
    n_slots: int,
) -> EVChargePlan | None:
    """Return a plan padded or truncated to the solve horizon.

    A plan whose window falls entirely outside the horizon returns ``None`` so
    callers can skip every EV code path instead of carrying an empty block.
    """
    if plan is None or n_slots <= 0:
        return None

    powers = [max(0.0, _finite(value)) for value in plan.max_power_kw[:n_slots]]
    powers.extend([0.0] * (n_slots - len(powers)))
    efficiency = _finite(plan.charge_efficiency, 0.9)
    if not 0.1 <= efficiency <= 1.0:
        efficiency = 0.9

    def _bool_slots(values: Sequence[object], default: bool) -> tuple[bool, ...]:
        normalized = [bool(value) for value in values[:n_slots]]
        normalized.extend([default] * (n_slots - len(normalized)))
        return tuple(normalized)

    def _soc_slots(values: Sequence[object]) -> tuple[float, ...]:
        normalized = [
            max(0.0, min(1.0, _finite(value))) for value in values[:n_slots]
        ]
        normalized.extend([0.0] * (n_slots - len(normalized)))
        return tuple(normalized)

    def _power_slots(values: Sequence[object]) -> tuple[float, ...]:
        normalized = [max(0.0, _finite(value)) for value in values[:n_slots]]
        normalized.extend([0.0] * (n_slots - len(normalized)))
        return tuple(normalized)

    sources = [str(value or "") for value in plan.window_source[:n_slots]]
    sources.extend([""] * (n_slots - len(sources)))

    # A stage whose deadline falls past the horizon is clamped to the last
    # slot rather than dropped: the energy is still required, and dropping it
    # would quietly relax the requirement to zero.
    stages: list[tuple[int, float]] = []
    for raw_slot, raw_kwh in plan.deadline_requirements or ():
        try:
            slot = int(raw_slot)
        except (TypeError, ValueError):
            continue
        kwh = max(0.0, _finite(raw_kwh))
        if kwh <= 1e-9:
            continue
        stages.append((max(0, min(n_slots - 1, slot)), kwh))
    stages.sort(key=lambda stage: stage[0])

    partial = plan.partial_departure_slot
    if partial is not None and not (0 <= partial[0] < n_slots and _finite(partial[1]) > 0):
        partial = None
    boost_cutoff = (
        _finite(plan.smart_boost_cutoff_soc, -1.0)
        if not isinstance(plan.smart_boost_cutoff_soc, bool) else -1.0
    )
    normalized = EVChargePlan(
        vehicle_id=str(plan.vehicle_id or "_default"),
        forecast_only=bool(getattr(plan, "forecast_only", False)),
        max_power_kw=tuple(powers),
        energy_needed_kwh=max(0.0, _finite(plan.energy_needed_kwh)),
        charge_efficiency=efficiency,
        min_power_kw=max(0.0, _finite(plan.min_power_kw)),
        allow_grid=_bool_slots(plan.allow_grid, True),
        allow_solar=_bool_slots(plan.allow_solar, True),
        allow_battery=_bool_slots(plan.allow_battery, True),
        min_start_soc=_soc_slots(plan.min_start_soc),
        battery_floor_soc=_soc_slots(plan.battery_floor_soc),
        stop_at_battery_floor=_bool_slots(plan.stop_at_battery_floor, True),
        preserve_home_battery=_bool_slots(plan.preserve_home_battery, False),
        limit_grid_import=_bool_slots(plan.limit_grid_import, False),
        allow_min_start_solar_exception=_bool_slots(
            plan.allow_min_start_solar_exception, False
        ),
        solar_battery_reserve_kw=_power_slots(plan.solar_battery_reserve_kw),
        window_source=tuple(sources),
        initially_charging=bool(plan.initially_charging),
        deadline_requirements=tuple(stages),
        partial_departure_slot=partial,
        first_slot_remaining_hours=(None if plan.first_slot_remaining_hours is None
                                    else max(0., _finite(plan.first_slot_remaining_hours))),
        opportunity_power_kw=max(0.0, _finite(plan.opportunity_power_kw)),
        opportunity_min_power_kw=max(0.0, _finite(plan.opportunity_min_power_kw)),
        optional_capacity_kwh=max(0.0, _finite(plan.optional_capacity_kwh)),
        optional_value_per_ac_kwh=max(0.0, _finite(plan.optional_value_per_ac_kwh)),
        opportunistic_value_bands=tuple(
            (_finite(energy), max(0.0, _finite(value)))
            for energy, value in plan.opportunistic_value_bands
            if _finite(energy) > 1e-6
        ),
        charge_now=bool(plan.charge_now),
        solar_priority_now=bool(plan.solar_priority_now),
        solar_household_buffer_kw=_power_slots(plan.solar_household_buffer_kw),
        recovery_threshold_kwh=max(0.0, _finite(plan.recovery_threshold_kwh)),
        price_soc_gate=tuple(
            value if type(value) is int and value in (-1, 1) else 0
            for value in plan.price_soc_gate[:n_slots]
        ),
        physical_energy_cap_kwh=(None if plan.physical_energy_cap_kwh is None
                                 else max(0.0, _finite(plan.physical_energy_cap_kwh))),
        opportunistic_slots=(_bool_slots(plan.opportunistic_slots, False) if plan.opportunistic_slots else ()),
        solar_fallback_slots=_bool_slots(plan.solar_fallback_slots, False) if plan.solar_fallback_slots else (),
        solar_fallback_policy=plan.solar_fallback_policy,
        solar_economic_alternative=bool(plan.solar_economic_alternative),
        solar_priority_recovery_slots=(
            _bool_slots(plan.solar_priority_recovery_slots, False) if plan.solar_priority_recovery_slots else ()
        ),
        price_continuation_kw=max(0.0, _finite(plan.price_continuation_kw)),
        smart_solar_preference_per_kwh=_power_slots(plan.smart_solar_preference_per_kwh)
        if plan.smart_solar_preference_per_kwh else (),
        smart_optimizer_only_slots=_bool_slots(plan.smart_optimizer_only_slots, False)
        if plan.smart_optimizer_only_slots else (),
        smart_overlap=normalize_ev_charge_plan(
            replace(plan.smart_overlap, smart_overlap=None), n_slots,
        ) if plan.smart_overlap is not None else None,
        forecast_opportunity_min_power_kw=(
            max(0.0, _finite(plan.forecast_opportunity_min_power_kw))
            if plan.forecast_opportunity_min_power_kw is not None else None
        ),
        current_economic_solar=plan.current_economic_solar,
        smart_boost_cutoff_soc=boost_cutoff if 0 <= boost_cutoff < 1 else None,
        smart_solar_continuity=plan.smart_solar_continuity is True,
        price_battery_priority_now=plan.price_battery_priority_now is True,
        price_site_hold_now=plan.price_site_hold_now is True,
        smart_minimum_grid_kw=(None if plan.smart_minimum_grid_kw is None
                               else max(0.0, _finite(plan.smart_minimum_grid_kw))),
        smart_paid_continuity=plan.smart_paid_continuity is True,
    )
    return normalized if normalized.active else None


_SLOT_POLICIES = (
    ("max_power_kw", 0.0), ("allow_grid", False), ("allow_solar", False),
    ("allow_battery", False), ("min_start_soc", 0.0), ("battery_floor_soc", 0.0),
    ("stop_at_battery_floor", True), ("preserve_home_battery", False),
    ("limit_grid_import", False), ("allow_min_start_solar_exception", False),
    ("solar_battery_reserve_kw", 0.0), ("solar_household_buffer_kw", 0.0),
    ("window_source", ""), ("price_soc_gate", 0),
)


def _select_slot_policies(primary, alternative, mask):
    def choose(required, optional, default):
        return tuple((optional[i] if i < len(optional) else default) if use_alternative
                     else (required[i] if i < len(required) else default)
                     for i, use_alternative in enumerate(mask))

    return {name: choose(getattr(primary, name), getattr(alternative, name), default)
            for name, default in _SLOT_POLICIES}


def merge_deadline_opportunity(smart: EVChargePlan, opportunity: EVChargePlan) -> EVChargePlan:
    """Share one physical envelope without letting forecasts authorize slot zero."""
    n = len(smart.max_power_kw)
    smart_plan = normalize_ev_charge_plan(smart, n)
    projected = normalize_ev_charge_plan(opportunity, n)
    if (smart_plan is None or smart_plan.energy_needed_kwh <= 1e-6
            or not opportunity.optional_only or smart_plan.forecast_only
            or opportunity.forecast_only or smart_plan.vehicle_id != opportunity.vehicle_id
            or not smart_plan.staged_requirements):
        return smart
    if projected is None:
        # A projection may carry valid economics/headroom without eligible
        # future slots. Only a separate live request can give it slot zero.
        projected = opportunity

    slots = tuple(i > 0 and i < len(projected.max_power_kw) and projected.max_power_kw[i] > 1e-6
                  for i in range(n))
    overlap = tuple(enabled and power > 1e-6 for enabled, power in zip(slots, smart_plan.max_power_kw))
    # Smart has already grossed up its requirement for charging losses.
    # Put the projection's stored-energy fields into the Smart plan's units.
    scale = smart_plan.charge_efficiency / projected.charge_efficiency

    return replace(
        smart_plan, deadline_requirements=smart_plan.staged_requirements,
        opportunistic_slots=slots,
        smart_overlap=replace(smart_plan, smart_overlap=None, max_power_kw=tuple(
            power if shared else 0.0 for power, shared in zip(smart_plan.max_power_kw, overlap)
        )) if any(overlap) else None,
        forecast_opportunity_min_power_kw=projected.min_power_kw if any(slots) else None,
        solar_fallback_slots=tuple(
            enabled and i < len(projected.solar_fallback_slots) and projected.solar_fallback_slots[i]
            for i, enabled in enumerate(slots)
        ) if projected.solar_fallback_slots else (),
        solar_fallback_policy=projected.solar_fallback_policy,
        solar_economic_alternative=projected.solar_economic_alternative,
        solar_priority_recovery_slots=projected.solar_priority_recovery_slots,
        optional_capacity_kwh=projected.optional_capacity_kwh * scale,
        optional_value_per_ac_kwh=projected.optional_value_per_ac_kwh,
        opportunistic_value_bands=tuple((energy * scale, value)
                                        for energy, value in projected.opportunistic_value_bands),
        recovery_threshold_kwh=projected.recovery_threshold_kwh * scale,
        **_select_slot_policies(smart_plan, projected, slots),
    )


def add_current_opportunity(
    plans: Sequence[EVChargePlan], *, vehicle_id: str, n_slots: int,
    power_kw: float, min_power_kw: float, allow_grid: bool, allow_battery: bool,
    battery_floor_soc: float = 0.0, preserve_home_battery: bool = False,
    min_start_soc: float = 0.0, stop_at_battery_floor: bool = True,
    limit_grid_import: bool = False, solar_battery_reserve_kw: float = 0.0,
    allow_min_start_solar_exception: bool = False,
) -> list[EVChargePlan]:
    """Merge one already-authorized opportunity without duplicating its EV.

    This is only a data transformation; callers must independently establish
    current mode eligibility and selected physical binding before using it.
    """
    result = list(plans)
    power = max(0.0, _finite(power_kw))
    minimum = max(0.0, _finite(min_power_kw))
    if not vehicle_id or n_slots <= 0 or power <= 1e-6 or power + 1e-9 < minimum:
        return result
    matches = [i for i, plan in enumerate(result) if plan.vehicle_id == vehicle_id]
    if len(matches) > 1:
        return result
    if matches:
        index = matches[0]
        plan = normalize_ev_charge_plan(result[index], n_slots)
        if plan is None:
            plan = result[index]
        # A current planned Smart window already has priority.
        if plan.max_power_kw and plan.max_power_kw[0] > 1e-6:
            return result
    else:
        index = len(result)
        plan = EVChargePlan(vehicle_id=vehicle_id, max_power_kw=(0.0,) * n_slots,
                            energy_needed_kwh=0.0)
    def first(values, default, value):
        padded = list(values[:n_slots]) + [default] * max(0, n_slots - len(values))
        padded[0] = value
        return tuple(padded)
    merged = replace(
        plan, opportunity_power_kw=power,
        opportunity_min_power_kw=max(0.0, _finite(min_power_kw)),
        allow_grid=first(plan.allow_grid, True, allow_grid),
        allow_solar=first(plan.allow_solar, True, True),
        allow_battery=first(plan.allow_battery, True, allow_battery),
        battery_floor_soc=first(plan.battery_floor_soc, 0.0, max(0.0, min(1.0, _finite(battery_floor_soc)))),
        preserve_home_battery=first(plan.preserve_home_battery, False, preserve_home_battery),
        min_start_soc=first(plan.min_start_soc, 0.0, max(0.0, min(1.0, _finite(min_start_soc)))),
        stop_at_battery_floor=first(plan.stop_at_battery_floor, True, stop_at_battery_floor),
        limit_grid_import=first(plan.limit_grid_import, False, limit_grid_import),
        allow_min_start_solar_exception=first(plan.allow_min_start_solar_exception, False, allow_min_start_solar_exception),
        solar_battery_reserve_kw=first(plan.solar_battery_reserve_kw, 0.0, max(0.0, _finite(solar_battery_reserve_kw))),
    )
    if matches:
        result[index] = merged
    else:
        result.append(merged)
    return result


def combine_ev_charge_plans(
    plans: Iterable[EVChargePlan | None],
    n_slots: int,
) -> EVChargePlan | None:
    """Merge every vehicle into one aggregate demand for the solver.

    The LP models total EV load against the shared site import limit, so
    multiple vehicles combine into a single block: capability adds per slot and
    required energy sums. Per-vehicle allocation stays with the EV controller,
    which already arbitrates a shared site budget between loadpoints.
    """
    normalized = [
        normalized_plan
        for normalized_plan in (
            normalize_ev_charge_plan(plan, n_slots) for plan in plans
        )
        if normalized_plan is not None
    ]
    if not normalized:
        return None
    if len(normalized) == 1:
        return normalized[0]

    combined_power = tuple(
        sum(plan.max_power_kw[index] for plan in normalized)
        for index in range(n_slots)
    )
    total_energy = sum(plan.energy_needed_kwh for plan in normalized)
    # Energy-weighted efficiency keeps the delivered-kWh accounting honest when
    # vehicles charge at different efficiencies.
    weighted_efficiency = (
        sum(plan.charge_efficiency * plan.energy_needed_kwh for plan in normalized)
        / total_energy
        if total_energy > 1e-9
        else normalized[0].charge_efficiency
    )
    # Each vehicle's own deadline becomes a cumulative stage. By the earliest
    # deadline the aggregate must already have delivered everything owed to the
    # vehicles that expire then -- otherwise the solver is free to park the
    # whole total in a later cheap window those vehicles cannot reach.
    energy_by_deadline: dict[int, float] = {}
    for plan in normalized:
        for slot, kwh in plan.staged_requirements:
            energy_by_deadline[slot] = energy_by_deadline.get(slot, 0.0) + kwh
    cumulative = 0.0
    stages: list[tuple[int, float]] = []
    for slot in sorted(energy_by_deadline):
        cumulative += energy_by_deadline[slot]
        stages.append((slot, cumulative))

    return EVChargePlan(
        vehicle_id="_combined",
        forecast_only=any(plan.forecast_only for plan in normalized),
        max_power_kw=combined_power,
        energy_needed_kwh=total_energy,
        charge_efficiency=weighted_efficiency,
        min_power_kw=min(plan.min_power_kw for plan in normalized),
        allow_grid=tuple(
            any(plan.allow_grid[index] for plan in normalized)
            for index in range(n_slots)
        ),
        allow_solar=tuple(
            any(plan.allow_solar[index] for plan in normalized)
            for index in range(n_slots)
        ),
        allow_battery=tuple(
            any(plan.allow_battery[index] for plan in normalized)
            for index in range(n_slots)
        ),
        min_start_soc=tuple(
            max(plan.min_start_soc[index] for plan in normalized)
            for index in range(n_slots)
        ),
        battery_floor_soc=tuple(
            max(plan.battery_floor_soc[index] for plan in normalized)
            for index in range(n_slots)
        ),
        stop_at_battery_floor=tuple(
            any(plan.stop_at_battery_floor[index] for plan in normalized)
            for index in range(n_slots)
        ),
        preserve_home_battery=tuple(
            any(plan.preserve_home_battery[index] for plan in normalized)
            for index in range(n_slots)
        ),
        limit_grid_import=tuple(
            any(plan.limit_grid_import[index] for plan in normalized)
            for index in range(n_slots)
        ),
        allow_min_start_solar_exception=tuple(
            any(plan.allow_min_start_solar_exception[index] for plan in normalized)
            for index in range(n_slots)
        ),
        solar_battery_reserve_kw=tuple(
            max(plan.solar_battery_reserve_kw[index] for plan in normalized)
            for index in range(n_slots)
        ),
        window_source=tuple("combined" for _ in range(n_slots)),
        initially_charging=any(plan.initially_charging for plan in normalized),
        deadline_requirements=tuple(stages),
    )


def ev_chart_series(overlay_w, solved_ev_w, n_slots: int):
    """Return the planned-EV-load series to publish, or None.

    The load overlay and the LP's ``ev_charge`` decision variable model the
    same demand and are mutually exclusive: whenever the solver co-optimizes
    the car, the overlay is deliberately zeroed. Publishing only the overlay
    therefore showed no planned EV load at all for exactly the sites whose car
    the solver had placed.
    """
    if overlay_w:
        return list(overlay_w[:n_slots])
    solved = [float(value or 0.0) for value in (solved_ev_w or [])[:n_slots]]
    if any(value > 0 for value in solved):
        return solved
    return None


def _match_awareness(value, reference):
    """Return ``value`` made comparable with ``reference``.

    A naive boundary is read as being on the reference's own clock, which is
    what the EV planner means by it: both are HA-local.
    """
    if value is None or reference is None:
        return value
    reference_tz = getattr(reference, "tzinfo", None)
    value_tz = getattr(value, "tzinfo", None)
    if reference_tz is not None and value_tz is None:
        return value.replace(tzinfo=reference_tz)
    if reference_tz is None and value_tz is not None:
        return value.replace(tzinfo=None)
    return value


def minimum_horizon_energy_kwh(energy_kwh, power_kw, efficiency, deadline, horizon_end):
    """Minimum progress now, assuming only physical charging capacity after the horizon.

    Both endpoints must be on the same absolute timeline (UTC for aware times).
    """
    if deadline is None or horizon_end is None:
        return energy_kwh
    later_hours = max(0.0, (deadline - horizon_end).total_seconds() / 3600)
    return max(0.0, energy_kwh - later_hours * power_kw * efficiency)


def ev_plan_from_demand(
    *,
    vehicle_id: str,
    energy_needed_kwh: float,
    charger_power_kw: float,
    schedule_timestamps: Sequence,
    deadline=None,
    horizon_end=None,
    decision_time=None,
    available_from=None,
    charge_efficiency: float = 0.9,
    min_power_kw: float = 0.0,
    max_power_by_slot_kw: Sequence[float] | None = None,
    allow_grid: Sequence[bool] = (),
    allow_solar: Sequence[bool] = (),
    allow_battery: Sequence[bool] = (),
    min_start_soc: Sequence[float] = (),
    battery_floor_soc: Sequence[float] = (),
    stop_at_battery_floor: Sequence[bool] = (),
    preserve_home_battery: Sequence[bool] = (),
    limit_grid_import: Sequence[bool] = (),
    allow_min_start_solar_exception: Sequence[bool] = (),
    solar_battery_reserve_kw: Sequence[float] = (),
    window_source: Sequence[str] = (),
    initially_charging: bool = False,
    forecast_only: bool = False,
    physical_energy_cap_kwh: float | None = None,
    smart_solar_preference_per_kwh: Sequence[float] = (),
    smart_optimizer_only_slots: Sequence[bool] = (),
    smart_boost_cutoff_soc: float | None = None,
    smart_solar_continuity: bool = False,
) -> EVChargePlan | None:
    """Build one vehicle's LP demand from the EV planner's figures.

    Availability is the *physical* envelope — from when the car can start
    until its deadline, at the charger's rate — not the windows the EV planner
    already picked. Handing the solver the physical envelope is the whole
    point: it chooses the timing against prices and the import limit, where
    the EV planner could only choose against prices.
    """
    energy_kwh = max(0.0, _finite(energy_needed_kwh))
    power_kw = max(0.0, _finite(charger_power_kw))
    if energy_kwh <= 1e-6 or power_kw <= 1e-6 or not schedule_timestamps:
        return None

    # The EV planner stores its deadlines as HA-local *naive* times while the
    # schedule timestamps are aware. Align them here so the availability
    # comparisons below cannot raise TypeError on a caller that forgot to.
    reference = schedule_timestamps[0]
    deadline = _match_awareness(deadline, reference)
    available_from = _match_awareness(available_from, reference)
    horizon_end = _match_awareness(horizon_end, reference)
    decision_time = _match_awareness(decision_time, reference)
    def absolute(ts):
        return ts.astimezone(timezone.utc) if ts is not None and ts.tzinfo else ts

    deadline, available_from, horizon_end, decision_time = map(
        absolute, (deadline, available_from, horizon_end, decision_time),
    )
    instants = [ts.astimezone(timezone.utc) if ts.tzinfo else ts for ts in schedule_timestamps]
    requirements = ()
    partial_departure_slot = None
    first_slot_remaining_hours = None
    if deadline is not None:
        if decision_time is not None and deadline <= decision_time:
            return None
        last_usable_slot = max((i for i, ts in enumerate(instants) if ts < deadline), default=-1)
        if last_usable_slot < 0:
            return None
        required_in_horizon = minimum_horizon_energy_kwh(
            energy_kwh, power_kw, _finite(charge_efficiency, 0.9), deadline, horizon_end,
        )
        if required_in_horizon <= 1e-6:
            return None
        requirements = ((last_usable_slot, required_in_horizon),)
        if decision_time is not None and decision_time > instants[0]:
            first_end = instants[1] if len(instants) > 1 else horizon_end
            if first_end is not None:
                first_slot_remaining_hours = max(0., (first_end - decision_time).total_seconds() / 3600)
        end = instants[last_usable_slot + 1] if last_usable_slot + 1 < len(instants) else horizon_end
        slot_start = instants[last_usable_slot]
        usable_start = max(slot_start, decision_time) if decision_time is not None else slot_start
        if end is not None and deadline <= end and (deadline < end or usable_start > slot_start):
            # A rolling solve cannot deliver the elapsed part of the slot.
            hours = (deadline - usable_start).total_seconds() / 3600
            partial_departure_slot = (last_usable_slot, hours)

    powers: list[float] = []
    for index, timestamp in enumerate(instants):
        available = True
        if available_from is not None and timestamp < available_from:
            available = False
        if deadline is not None and timestamp >= deadline:
            available = False
        slot_power = (
            max(0.0, _finite(max_power_by_slot_kw[index]))
            if max_power_by_slot_kw is not None
            and index < len(max_power_by_slot_kw)
            else power_kw
        )
        powers.append(min(power_kw, slot_power) if available else 0.0)

    return normalize_ev_charge_plan(
        EVChargePlan(
            vehicle_id=str(vehicle_id or "_default"),
            forecast_only=forecast_only,
            max_power_kw=tuple(powers),
            energy_needed_kwh=energy_kwh,
            charge_efficiency=_finite(charge_efficiency, 0.9),
            min_power_kw=max(0.0, _finite(min_power_kw)),
            allow_grid=tuple(allow_grid),
            allow_solar=tuple(allow_solar),
            allow_battery=tuple(allow_battery),
            min_start_soc=tuple(min_start_soc),
            battery_floor_soc=tuple(battery_floor_soc),
            stop_at_battery_floor=tuple(stop_at_battery_floor),
            preserve_home_battery=tuple(preserve_home_battery),
            limit_grid_import=tuple(limit_grid_import),
            allow_min_start_solar_exception=tuple(
                allow_min_start_solar_exception
            ),
            solar_battery_reserve_kw=tuple(solar_battery_reserve_kw),
            window_source=tuple(window_source),
            initially_charging=bool(initially_charging),
            smart_boost_cutoff_soc=smart_boost_cutoff_soc,
            smart_solar_continuity=smart_solar_continuity,
            deadline_requirements=requirements,
            partial_departure_slot=partial_departure_slot,
            first_slot_remaining_hours=first_slot_remaining_hours,
            physical_energy_cap_kwh=physical_energy_cap_kwh,
            smart_solar_preference_per_kwh=tuple(smart_solar_preference_per_kwh),
            smart_optimizer_only_slots=tuple(smart_optimizer_only_slots),
        ),
        len(schedule_timestamps),
    )


def ev_charge_bounds_kw(
    plan: EVChargePlan,
    periods: Sequence[tuple[int, int]],
) -> list[float]:
    """Return the per-LP-period charging capability for one plan.

    The LP coarsens slots into periods; a period's capability is the mean of
    its slots so the period's energy budget (``power * period_hours``) matches
    the slot-level budget it stands for.
    """
    bounds: list[float] = []
    for start, end in periods:
        span = max(1, end - start)
        window = plan.max_power_kw[start:end]
        bounds.append(sum(window) / span if window else 0.0)
    return bounds


def _legacy_smart_view(plan: EVChargePlan) -> EVChargePlan:
    """Restore shortlisted Smart policies only, never a new forecast branch."""
    if plan.smart_overlap is not None:
        use_smart = tuple(power > 1e-6 for power in plan.smart_overlap.max_power_kw)
        plan = replace(plan, smart_overlap=None, opportunistic_slots=tuple(
            optional and not overlap for optional, overlap in zip(plan.opportunistic_slots, use_smart)
        ), **_select_slot_policies(plan, plan.smart_overlap, use_smart))
    if plan.smart_optimizer_only_slots:
        plan = replace(plan, max_power_kw=tuple(
            0.0 if extra else power for extra, power in zip(plan.smart_optimizer_only_slots, plan.max_power_kw)
        ))
    return plan


def ev_slot_usable_hours(plan: EVChargePlan, index: int, nominal: float, *, include_departure: bool = True) -> float:
    """Clip Smart energy credit, not the executable charger power."""
    hours = nominal
    if index == 0 and plan.first_slot_remaining_hours is not None:
        hours = min(hours, plan.first_slot_remaining_hours)
    if include_departure and (partial := plan.partial_departure_slot) is not None and index == partial[0]:
        hours = min(hours, partial[1])
    return hours


def expected_ev_load_kw(
    plan,
    n_slots: int,
    dt_hours: float,
) -> list[float]:
    """Return an as-soon-as-possible EV draw profile in kW per slot.

    Used where the solver cannot co-optimize the car. Budget eligible demand
    as early as possible without inventing subminimum power or allocating
    energy beyond the target or physical headroom. For a list of plans,
    sum each vehicle's own ASAP profile without projecting its draw through
    another vehicle's charger.
    """
    profile = [0.0] * max(0, n_slots)
    plans = plan if isinstance(plan, (list, tuple)) else [plan]
    for entry in plans:
        normalized = normalize_ev_charge_plan(entry, n_slots)
        if normalized is None or dt_hours <= 0:
            continue
        normalized = _legacy_smart_view(normalized)
        remaining_kwh = normalized.energy_needed_kwh
        if normalized.physical_energy_cap_kwh is not None:
            remaining_kwh = min(remaining_kwh, normalized.physical_energy_cap_kwh)
        for index in range(n_slots):
            if remaining_kwh <= 1e-9:
                break
            if normalized.opportunistic_slots and normalized.opportunistic_slots[index]:
                continue
            available_kw = normalized.max_power_kw[index]
            if available_kw <= 1e-9:
                continue
            # Grid-side kW needed to land ``remaining_kwh`` in the pack.
            usable_hours = ev_slot_usable_hours(normalized, index, dt_hours)
            if usable_hours <= 0:
                continue
            needed_kw = remaining_kwh / (usable_hours * normalized.charge_efficiency)
            draw_kw = min(available_kw, needed_kw)
            if draw_kw + 1e-9 < normalized.min_power_kw:
                continue
            profile[index] += draw_kw
            remaining_kwh -= draw_kw * usable_hours * normalized.charge_efficiency
    return profile


def expected_ev_policy_profile(
    plan,
    n_slots: int,
    dt_hours: float,
) -> dict[str, list]:
    """Return the conservative fallback load plus its execution policy.

    HiGHS uses exact source variables and charger binaries. Greedy/hold paths
    cannot choose timing, so they take each car's ASAP profile and carry enough
    policy alongside it to avoid inventing grid supply, battery consumption or
    discharge below the configured EV floor.
    """
    plans = plan if isinstance(plan, (list, tuple)) else [plan]
    total = [0.0] * max(0, n_slots)
    grid_forbidden = [0.0] * max(0, n_slots)
    battery_allowed = [0.0] * max(0, n_slots)
    preserve = [False] * max(0, n_slots)
    floor = [0.0] * max(0, n_slots)
    stop = [False] * max(0, n_slots)
    vehicles: list[dict] = []
    for entry in plans:
        normalized = normalize_ev_charge_plan(entry, n_slots)
        if normalized is None:
            continue
        normalized = _legacy_smart_view(normalized)
        if not normalized.active:
            continue
        profile = expected_ev_load_kw(normalized, n_slots, dt_hours)
        vehicles.append(
            {
                "vehicle_id": normalized.vehicle_id,
                "load_kw": profile,
                "min_power_kw": normalized.min_power_kw,
                "allow_grid": list(normalized.allow_grid),
                "allow_solar": list(normalized.allow_solar),
                "allow_battery": list(normalized.allow_battery),
                "min_start_soc": list(normalized.min_start_soc),
                "battery_floor_soc": list(normalized.battery_floor_soc),
                "stop_at_battery_floor": list(
                    normalized.stop_at_battery_floor
                ),
                "preserve_home_battery": list(
                    normalized.preserve_home_battery
                ),
                "limit_grid_import": list(normalized.limit_grid_import),
                "allow_min_start_solar_exception": list(
                    normalized.allow_min_start_solar_exception
                ),
                "solar_battery_reserve_kw": list(
                    normalized.solar_battery_reserve_kw
                ),
                "initially_charging": normalized.initially_charging,
                "smart_boost_cutoff_soc": normalized.smart_boost_cutoff_soc,
                "smart_solar_continuity": normalized.smart_solar_continuity,
            }
        )
        for index, power in enumerate(profile):
            if power <= 1e-9:
                continue
            total[index] += power
            if not normalized.allow_grid[index]:
                grid_forbidden[index] += power
            if normalized.allow_battery[index]:
                battery_allowed[index] += power
            preserve[index] = (
                preserve[index] or normalized.preserve_home_battery[index]
            )
            floor[index] = max(
                floor[index], normalized.battery_floor_soc[index]
            )
            stop[index] = (
                stop[index] or normalized.stop_at_battery_floor[index]
            )
    return {
        "load_kw": total,
        "grid_forbidden_kw": grid_forbidden,
        "battery_allowed_kw": battery_allowed,
        "preserve_home_battery": preserve,
        "battery_floor_soc": floor,
        "stop_at_battery_floor": stop,
        "vehicles": vehicles,
    }


def unmet_ev_energy_kwh(
    plan: EVChargePlan | None,
    delivered_kw: Sequence[float],
    dt_hours: float,
) -> float:
    """Return the plan energy a solved profile failed to deliver."""
    if plan is None or dt_hours <= 0:
        return 0.0
    delivered_kwh = sum(
        max(0.0, _finite(value)) * dt_hours * plan.charge_efficiency
        for value in delivered_kw
    )
    return max(0.0, plan.energy_needed_kwh - delivered_kwh)
