"""Advisory Smart Schedule settings derived from exact-vehicle trip samples."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
import math
from statistics import median
from typing import Iterable, Mapping

from ..optimization.ev_history import EVHistoryPoint, RETENTION_DAYS, valid_soc

MAX_PRESENCE_GAP = timedelta(minutes=75)
MAX_TRIP = timedelta(hours=18)
_MIN_DEPARTURE_DAYS = 3
_MIN_USE_DAYS = 5


def _minutes(value) -> int | None:
    try:
        parsed = time.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.hour * 60 + parsed.minute


def _saved_departures(settings: Mapping) -> dict[int, str]:
    raw = settings.get("departure_times") or {
        day: settings.get("departure_time") for day in settings.get("departure_days", ())
    }
    return {day: value[:5] for day in range(7)
            if (value := raw.get(day, raw.get(str(day)))) and _minutes(value) is not None}


def _day_value(settings: Mapping, name: str, day: int, default):
    overrides = settings.get(f"departure_{name}") or {}
    return overrides.get(day, overrides.get(str(day), settings.get(name, default)))


def _high_use(values: Iterable[float]) -> float:
    ordered = sorted(values)
    index = 0.8 * (len(ordered) - 1)
    lower, upper = math.floor(index), math.ceil(index)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def suggest_settings(
    points: Iterable[EVHistoryPoint], settings: Mapping, *, now: datetime,
    car_capacity_kwh: float | None = None, home_battery_capacity_kwh: float | None = None,
    charge_efficiency: float = 0.9,
) -> dict:
    """Use bounded, local observations; never mutate settings or dispatch."""
    if now.tzinfo is None:
        return {"suggestions": [], "conflicts": []}
    cutoff = now.timestamp() - RETENTION_DAYS * 86400
    history = sorted({point.timestamp.timestamp(): point for point in points
                      if point.timestamp.tzinfo is not None
                      and cutoff <= point.timestamp.timestamp() < now.timestamp()}.values(),
                     key=lambda point: point.timestamp.timestamp())
    departures: dict = defaultdict(dict)
    daily_use: dict = defaultdict(float)
    incomplete_days = set()
    arrivals = []
    home_spans = []
    span_start = None
    trip = []
    trip_start_soc = None
    previous = None
    last_present = None
    for point in history:
        stamp = point.timestamp.timestamp()
        local = point.timestamp.astimezone(now.tzinfo)
        day = local.date()
        gap = previous is not None and stamp - previous.timestamp.timestamp() > MAX_PRESENCE_GAP.total_seconds()
        if gap or point.home is not True:
            if span_start is not None and previous is not None:
                home_spans.append((span_start, previous.timestamp))
            span_start = None
        if point.home is True and span_start is None:
            span_start = point.timestamp

        if (last_present is not None and last_present.home is True and point.home is False
                and stamp - last_present.timestamp.timestamp() <= MAX_PRESENCE_GAP.total_seconds()):
            departures[local.weekday()].setdefault(day, local.hour * 60 + local.minute)
            trip = [last_present, point]
            trip_start_soc = valid_soc(last_present.soc)
            if previous is not last_present and previous is not None:
                # A short tracker outage can hide home charging, but an
                # increased first-away SoC alone could be an off-site top-up.
                # Only a matching pre-departure SoC corroborates the increase.
                before, away = valid_soc(previous.soc), valid_soc(point.soc)
                if before is not None and away is not None and abs(before - away) <= 1:
                    trip_start_soc = max(before, trip_start_soc if trip_start_soc is not None else before)
        elif trip:
            if (gap or point.home is None
                    or stamp - trip[1].timestamp.timestamp() > MAX_TRIP.total_seconds()):
                incomplete_days.add(trip[1].timestamp.astimezone(now.tzinfo).date())
                trip = []
            elif point.home is False:
                trip.append(point)
            elif point.home is True:
                trip_day = trip[1].timestamp.astimezone(now.tzinfo).date()
                socs = [trip_start_soc, *(valid_soc(sample.soc) for sample in (*trip[1:], point))]
                known = [soc for soc in socs if soc is not None]
                if socs[-1] is not None:
                    arrivals.append(socs[-1])
                if (len(known) == len(socs)
                        and not any(later > earlier + 1 for earlier, later in zip(known, known[1:]))):
                    daily_use[trip_day] += max(0.0, known[0] - known[-1])
                else:
                    incomplete_days.add(trip_day)
                trip = []
        elif point.home is False and (gap or previous is None or previous.home is None):
            incomplete_days.add(day)
        if point.home is not None:
            last_present = point
        previous = point
    if trip:
        incomplete_days.add(trip[1].timestamp.astimezone(now.tzinfo).date())
    if span_start is not None and previous is not None:
        home_spans.append((span_start, previous.timestamp))

    # A sparse sample alone cannot prove no trip. Only fully covered, known
    # home days count toward an explicit removal suggestion.
    home_days: dict = defaultdict(set)
    for start, end in home_spans:
        day = start.astimezone(now.tzinfo).date()
        while day < end.astimezone(now.tzinfo).date():
            start_of_day = datetime.combine(day, time.min, now.tzinfo)
            end_of_day = datetime.combine(day + timedelta(days=1), time.min, now.tzinfo)
            if start.timestamp() <= start_of_day.timestamp() and end.timestamp() >= end_of_day.timestamp():
                home_days[day.weekday()].add(day)
            day += timedelta(days=1)

    saved = _saved_departures(settings)
    rows = []
    for weekday in range(7):
        minutes = list(departures[weekday].values())
        if len(minutes) >= _MIN_DEPARTURE_DAYS:
            middle = median(minutes)
            spread = median(abs(value - middle) for value in minutes)
            rounded = int(middle // 15) * 15
            old = _minutes(saved.get(weekday))
            if spread <= 60 and (old is None or abs(rounded - old) >= 30):
                rows.append({"kind": "departure_time", "weekday": weekday,
                             "current": saved.get(weekday), "suggested": f"{rounded // 60:02d}:{rounded % 60:02d}",
                             "sample_days": len(minutes), "auto_applicable": True})
        elif not minutes and weekday in saved and len(home_days[weekday]) >= _MIN_DEPARTURE_DAYS:
            rows.append({"kind": "remove_departure", "weekday": weekday,
                         "current": saved[weekday], "suggested": None,
                         "sample_days": len(home_days[weekday]), "auto_applicable": True})

    target = valid_soc(settings.get("target_soc"))
    use = [amount for day, amount in daily_use.items() if day not in incomplete_days]
    if len(use) >= _MIN_USE_DAYS:
        high_use = _high_use(use)
        learned_target = min(100, max(30, math.ceil((high_use + 15) / 5) * 5))
        # The saved target is a floor for learning, not for explicit edits.
        if target is None or learned_target - target >= 10:
            rows.append({"kind": "target_soc", "current": target, "suggested": learned_target,
                         "typical_daily_use_soc": round(median(use), 1),
                         "sample_days": len(use), "auto_applicable": True})

    conflicts = []
    if (arrivals and target is not None and car_capacity_kwh and home_battery_capacity_kwh
            and math.isfinite(car_capacity_kwh) and math.isfinite(home_battery_capacity_kwh)
            and car_capacity_kwh > 0 and home_battery_capacity_kwh > 0 and 0 < charge_efficiency <= 1):
        typical_soc = median(arrivals)
        for day in sorted(saved):
            if not (_day_value(settings, "limit_grid_import", day, False)
                    and _day_value(settings, "stop_at_battery_floor", day, True)):
                continue
            floor = valid_soc(_day_value(settings, "consume_battery_level", day, 0))
            if floor is None:
                continue
            available_kwh = (1 - floor / 100) * home_battery_capacity_kwh
            reachable = typical_soc + available_kwh * charge_efficiency / car_capacity_kwh * 100
            if target > reachable + 1e-6:
                conflicts.append({"kind": "target_unreachable_without_grid", "weekday": day,
                                  "target_soc": target, "typical_arrival_soc": round(typical_soc, 1),
                                  "battery_only_target_soc": max(0, math.floor(reachable / 5) * 5),
                                  "auto_applicable": False})
    return {"suggestions": rows, "conflicts": conflicts}


def settings_patch(settings: Mapping, advice: Mapping, accepted_kinds: Iterable[str]) -> dict:
    """Translate accepted routine advice to canonical settings, not policy edits."""
    accepted = set(accepted_kinds)
    departures = _saved_departures(settings)
    changed_departures = False
    update = {}
    for row in advice.get("suggestions", ()):
        kind = row["kind"]
        if kind not in accepted or row.get("auto_applicable") is not True:
            continue
        if kind == "departure_time":
            departures[row["weekday"]] = row["suggested"]
            changed_departures = True
        elif kind == "remove_departure":
            departures.pop(row["weekday"], None)
            changed_departures = True
        elif kind == "target_soc":
            update["target_soc"] = row["suggested"]
    if changed_departures:
        update["departure_times"] = {str(day): value for day, value in sorted(departures.items())}
    return update
