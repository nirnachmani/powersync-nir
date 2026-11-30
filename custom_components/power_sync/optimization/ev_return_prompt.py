"""Local advisory value of clarifying an away EV's return time.

Questions describe a counterfactual only. They carry no dispatch authority and
are not sent to a notification service.
"""
from __future__ import annotations

from datetime import timedelta, timezone
import math

ASK_LEAD = timedelta(minutes=90)
RECHECK_INTERVAL = timedelta(minutes=30)
UNCERTAIN_SOURCES = frozenset({"learned", "no_return_evidence"})


def normalize_threshold(value):
    """Use the upstream 0.50 currency-unit steps, or zero to disable."""
    try:
        value = float(value) if not isinstance(value, bool) else 1.0
    except (TypeError, ValueError, OverflowError):
        return 1.0
    return round(min(20., max(0., value)) * 2) / 2 if math.isfinite(value) else 1.0


def alternative_plan(plans, previews, vehicle, source):
    """Replace only a detached required forecast for the exact logical EV."""
    own = [plan for plan in plans if plan.vehicle_id == vehicle]
    if source == "learned":
        if len(own) == 1 and own[0].forecast_only and not own[0].optional_capacity_kwh:
            return [plan for plan in plans if plan is not own[0]], False
    elif source == "no_return_evidence" and not own and vehicle in previews:
        return [*plans, previews[vehicle]], True
    return None


def modeled_powers(result):
    """Compare the scored LP baseline to what survived schedule preparation."""
    if result.grid_import_w is None or result.grid_export_w is None:
        return None
    return (
        tuple(round(value, 3) for value in result.grid_import_w),
        tuple(round(value, 3) for value in result.grid_export_w),
        tuple((round(row.battery_charge_w, 3), round(row.battery_discharge_w, 3))
              for row in result.schedule.actions),
    )


def question_for(*, with_ev, without_ev, vehicle, buy, sell, times, interval, now, threshold, valid_slots):
    """Offer choices only around a material difference on known tariff slots."""
    if threshold <= 0 or not all(
        result.feasible and not result.degraded and result.solver_used == "highs"
        for result in (with_ev, without_ev)
    ):
        return None
    ev = (with_ev.ev_charge_by_vehicle_w or {}).get(vehicle)
    if ev is None:
        return None
    slots = min(len(times), len(buy), len(sell), len(valid_slots))
    series = (ev, with_ev.grid_import_w, with_ev.grid_export_w,
              without_ev.grid_import_w, without_ev.grid_export_w)
    if any(values is None or len(values) < slots for values in series):
        return None
    actions = (with_ev.schedule.actions, without_ev.schedule.actions)
    if min(map(len, actions)) < slots:
        return None
    changes = []
    delta_cost = ev_kwh = 0.
    grid_rates = []
    hours = interval.total_seconds() / 3600
    end_of_trip = now.replace(hour=10, minute=0, second=0, microsecond=0)
    if end_of_trip <= now + timedelta(hours=1):
        end_of_trip += timedelta(days=1)
    now_utc = now.astimezone(timezone.utc)
    for i in range(slots):
        if not (now_utc <= times[i].astimezone(timezone.utc) < end_of_trip.astimezone(timezone.utc)):
            continue
        ev_w, with_import, with_export, without_import, without_export = (values[i] for values in series)
        with_battery, without_battery = (
            rows[i].battery_charge_w - rows[i].battery_discharge_w for rows in actions
        )
        import_delta = with_import - without_import
        export_delta = with_export - without_export
        work_delta = with_battery - without_battery
        relevant = max(abs(import_delta), abs(export_delta), abs(work_delta), abs(ev_w)) > 1.0
        if not valid_slots[i] or not all(math.isfinite(v) for v in (buy[i], sell[i])):
            if relevant:
                return None  # Do not give a cash estimate from tariff padding.
            continue
        grid_rates.append(buy[i])
        delta_cost += (import_delta * buy[i] - export_delta * sell[i]) * hours / 1000
        ev_kwh += max(0., ev_w) * hours / 1000
        if max(abs(work_delta), abs(export_delta)) >= 500.:
            changes.append(i)
    if not changes or ev_kwh <= 0 or not grid_rates:
        return None
    value = max(0., delta_cost - ev_kwh * max(0., min(grid_rates)))
    start = times[changes[0]]
    lead = start.astimezone(timezone.utc) - now_utc
    if not math.isfinite(value) or value < threshold or lead > ASK_LEAD:
        return None
    last = changes[0]
    for i in changes[1:]:
        if i - last > 3:  # End the first material run after a short quiet gap.
            break
        last = i
    end = (times[last].astimezone(timezone.utc) + interval).astimezone(now.tzinfo)
    start = start.astimezone(now.tzinfo)
    options = []
    if lead > RECHECK_INTERVAL:
        options.append({"id": "before", "mode": "home_at", "time": start.isoformat()})
    options.extend((
        {"id": "after", "mode": "home_at", "time": end.isoformat()},
        {"id": "not_tonight", "mode": "not_home"},
    ))
    return {
        "question_at": now.isoformat(), "question_value": round(value, 2),
        "question_threshold": threshold, "question_window": [start.isoformat(), end.isoformat()],
        "question_options": options,
    }
