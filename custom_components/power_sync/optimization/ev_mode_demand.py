"""Advisory site demand for EV charging modes with independent executors."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime
from typing import Callable, Iterable, Sequence

from .ev_load_plan import EVChargePlan
from .price_level_projection import (
    CHARGING_EFFICIENCY,
    PriceLevelVehicleSnapshot,
    opportunistic_headroom_kwh,
)


def admit_independent_mode_plans(
    adopted: list[EVChargePlan] | None,
    candidates: Sequence[EVChargePlan],
    *,
    reserved: Iterable[str],
    canonicalize: Callable[[list[str]], dict[str, str]],
) -> list[EVChargePlan] | None:
    """Do not replace an existing deadline, opportunity or fixed overlay."""
    occupied_ids = [*reserved, *(plan.vehicle_id for plan in adopted or ())]
    canonical = canonicalize([*occupied_ids, *(plan.vehicle_id for plan in candidates)])
    occupied = {canonical.get(identifier, identifier) for identifier in occupied_ids}
    added = []
    for plan in candidates:
        physical = canonical.get(plan.vehicle_id, plan.vehicle_id)
        if physical not in occupied:
            occupied.add(physical)
            added.append(plan)
    return [*(adopted or ()), *added] if added else adopted


def _mode_plan(
    vehicle: PriceLevelVehicleSnapshot,
    rates_kw: Sequence[float],
    *,
    interval_minutes: int,
    source: str,
    fixed: bool,
    no_grid: bool = False,
    preserve: bool = False,
) -> EVChargePlan | None:
    """Account for one charger in the site solve; never publish a directive."""
    headroom = opportunistic_headroom_kwh(replace(vehicle, blocked_by=None))
    if not headroom or not any(rates_kw):
        return None
    per_kw_kwh = interval_minutes / 60 * CHARGING_EFFICIENCY
    powers: list[float] = []
    stages: list[tuple[int, float]] = []
    energy = 0.0
    for index, rate in enumerate(rates_kw):
        if fixed:
            rate = min(rate, max(0., headroom - energy) / per_kw_kwh)
        powers.append(rate)
        if rate > 1e-6:
            energy = min(headroom, energy + rate * per_kw_kwh)
            if fixed:
                stages.append((index, energy))
    if energy <= 1e-6:
        return None
    n = len(powers)
    minimum = float(dict(vehicle.options).get("min_power_w") or 0.) / 1000
    return EVChargePlan(
        vehicle_id=vehicle.vehicle_id, max_power_kw=tuple(powers),
        energy_needed_kwh=energy, charge_efficiency=CHARGING_EFFICIENCY,
        min_power_kw=0. if fixed else minimum,
        allow_grid=(not no_grid,) * n, allow_battery=(not preserve,) * n,
        allow_solar=(True,) * n, preserve_home_battery=(preserve,) * n,
        initially_charging=vehicle.blocked_by in ("scheduled", "manual"),
        window_source=(source,) * n, forecast_only=True,
        deadline_requirements=tuple(stages),
    )


def scheduled_charging_forecast(
    vehicle: PriceLevelVehicleSnapshot,
    settings: dict,
    *,
    timestamps: Sequence[datetime],
    prices_cents: Sequence[float | None],
    interval_minutes: int,
) -> EVChargePlan | None:
    """Forecast only known-price, connected, eligible Scheduled Charging."""
    if not settings.get("enabled") or vehicle.blocked_by not in (None, "scheduled"):
        return None
    try:
        start = datetime.strptime(settings["start_time"], "%H:%M").time()
        end = datetime.strptime(settings["end_time"], "%H:%M").time()
        limit = float(settings["max_price_cents"])
    except (KeyError, TypeError, ValueError):
        return None
    if start == end or not math.isfinite(limit) or interval_minutes <= 0:
        return None
    maximum = (vehicle.charger_power_w or 0.) / 1000
    if not math.isfinite(maximum) or maximum <= 0:
        return None
    no_grid = bool(settings.get("no_grid_import"))
    minimum = float(dict(vehicle.options).get("min_power_w") or 0.) / 1000
    rates = []
    for stamp, price in zip(timestamps, prices_cents, strict=True):
        if price is None or not math.isfinite(price) or price > limit + 1e-6:
            rates.append(0.)
            continue
        inside = 0
        for minute in range(interval_minutes):
            # Step elapsed minutes; local time can jump or repeat at DST.
            at = datetime.fromtimestamp(stamp.timestamp() + 60 * minute, stamp.tzinfo).time()
            inside += start <= at < end if start < end else at >= start or at < end
        rate = maximum * inside / interval_minutes
        # A flexible partial-slot average below the install's minimum has no
        # conservative constant allocation. Leave it to the standalone executor.
        rates.append(rate if not no_grid or rate >= minimum else 0.)
    return _mode_plan(
        vehicle, rates, interval_minutes=interval_minutes, source="scheduled_charging",
        fixed=not no_grid, no_grid=no_grid, preserve=bool(settings.get("preserve_home_battery")),
    )


def manual_session_forecast(
    vehicle: PriceLevelVehicleSnapshot,
    *,
    hass,
    entry,
    loadpoint: str,
    runtime: dict,
    now: datetime,
    timestamps: Sequence[datetime],
    interval_minutes: int,
) -> EVChargePlan | None:
    """Account for a confirmed fixed-rate session until its timer or full SoC."""
    from ..automations.actions import (
        _coerce_positive_int, _effective_max_charge_amps, _effective_min_charge_amps,
        _running_charger_confirms_availability,
    )
    from ..automations.ev_ownership import get_ev_ownership, owner_family

    params = runtime.get("params") or {}
    if (interval_minutes <= 0 or vehicle.blocked_by not in (None, "manual")
            or owner_family(params.get("owner_mode")) != "manual"
            or params.get("no_grid_import") or runtime.get("_policy_input_gaps")):
        return None
    requested = _coerce_positive_int(params.get("fixed_charge_amps"))
    # A retained pilot or manual timer is not evidence that the car is drawing.
    if not requested or not _running_charger_confirms_availability(hass, entry, loadpoint, params, runtime):
        return None
    _, lease = get_ev_ownership(hass, entry, loadpoint)
    if (not lease or runtime.get("ownership") is not lease
            or runtime.get("session_id") != lease.get("session_id")):
        return None
    try:
        minimum = _effective_min_charge_amps(params, hass)
        maximum = _effective_max_charge_amps(params, hass)
        amps = min(max(minimum, min(requested, maximum)), runtime["current_amps"])
        watts = amps * float(params["voltage"]) * float(params["phases"])
        expiry = params.get("expires_at")
        stop = datetime.fromisoformat(expiry) if expiry else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (not math.isfinite(watts) or watts <= 0 or not minimum <= amps <= maximum
            or (stop is not None and (stop.tzinfo is None or stop <= now))):
        return None
    rate = min(watts, vehicle.charger_power_w or 0.) / 1000
    seconds = interval_minutes * 60
    rates = []
    for moment in timestamps:
        begin = moment.timestamp()
        end = min(begin + seconds, stop.timestamp()) if stop else begin + seconds
        rates.append(rate * max(0., end - max(begin, now.timestamp())) / seconds)
    return _mode_plan(
        vehicle, rates, interval_minutes=interval_minutes, source="manual_session", fixed=True,
        preserve=params.get("manual_preserve_home_battery") is True,
    )
