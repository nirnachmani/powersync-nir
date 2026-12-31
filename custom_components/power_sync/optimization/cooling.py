"""Opt-in warm-season ducted cooling forecasts. All energy budgets are AC-side kWh."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from statistics import fmean


def valid(values, count, low=-15, high=50):
    return len(values) == count and all(
        isinstance(x, (int, float)) and low <= x <= high for x in values
    )


def targets(day, prior, dew, night):
    """Fixed local calibration; never use target-night measurements as predictors."""
    if not (valid(day, 12) and valid(dew, 4, -15, 30) and valid(night[:5], 5)):
        return {}
    heat = min(202.759202, sum(max(0, x - 24) for x in day))
    if heat < 20:
        return {}
    early = min(32, max(11, fmean(night[:5])))
    moisture = (min(18, max(-1, fmean(dew))) - 10) / 10
    afternoon = min(43, fmean(day[-4:]))
    joint = early - 20 + max(0, afternoon + early - 52)
    result = {
        "hot_evening": max(
            0.0,
            3.24551364
            + 6.62796436 * heat / 100
            + 3.36728819 * joint / 10
            + 2.30374406 * moisture,
        )
    }
    if valid(prior, 48) and valid(night, 10):
        memory = min(
            309.044262,
            sum(
                max(0, x - 24) * 2 ** (-(i + 0.5) / 24)
                for i, x in enumerate(reversed(prior))
            ),
        )
        late = min(33, max(10, fmean(night[5:])))
        result["retained_heat"] = max(
            0.0,
            3.28766537
            + 7.85682054 * heat / 100
            + 4.20277544 * (early - 20) / 10
            + 0.09210009 * (late - 20) / 10
            + 1.09636889 * memory / 100
            + 1.52007452 * moisture,
        )
    return result


# Frozen ridge fits on 51 prior-season nights (standardized inputs, penalty 4).
# Rows keyed by completed hours. Intercept, degree-hours, last two and all
# AC means (kW), outdoor mean and change, optional latest room mean and change.
# fmt: off
_OUTDOOR = {
    3: (-3.875110594, 0.014495231, 1.060594211, 1.869860434, 0.189911552, 0.276430044),
    4: (-2.686951135, 0.012702609, 1.142108240, 1.657836904, 0.136838566, 0.504121377),
    5: (-2.306951290, 0.009450515, 1.467791230, 1.191581269, 0.113413931, 0.237101544),
    6: (-1.589110694, 0.007060666, 1.331904816, 0.870477793, 0.080390135, 0.021724959),
    7: (-1.161254648, 0.004258819, 1.098549003, 0.716779601, 0.052780597, -0.015691536),
    8: (-0.867011644, 0.003993285, 0.616461504, 0.654235386, 0.033553669, -0.014522255),
    9: (-0.528776228, 0.004167274, 0.342964866, 0.414925718, 0.012247063, 0.046301464),
}
_BEDROOM = {
    3: (-10.237694193, 0.010864220, 1.149341848, 1.844656102, 0.190271128, 0.271842156, 0.290563720, -0.013633321),
    4: (-13.377304691, 0.008605200, 1.334591504, 1.705746319, 0.130125122, 0.575694018, 0.491138497, 0.616264713),
    5: (-10.642212626, 0.005658985, 1.437644845, 1.258552464, 0.119493449, 0.246924511, 0.375951727, -1.130720203),
    6: (-8.184994898, 0.004346466, 1.399133729, 0.911110306, 0.082792714, -0.025721476, 0.299198837, 0.118160372),
    7: (-2.267292528, 0.003663359, 0.974216162, 0.821416860, 0.056414835, -0.027726288, 0.046871792, -0.231239957),
    8: (-2.514181276, 0.003332425, 0.575745416, 0.745280627, 0.034700649, 0.012606177, 0.073365793, -1.321372356),
    9: (-2.486407307, 0.003165822, 0.417200819, 0.413606396, 0.009371826, 0.047209149, 0.092720346, 0.388617831),
}
# fmt: on


def checkpoint(start, slot, heat, observed, live_ac, previous):
    """Estimate remaining kWh, never a second increment to the evening target."""
    hours = (slot - start) // timedelta(hours=1)
    if hours < 3 or heat is None:
        return None
    power = observed[0] if live_ac is None else live_ac
    room = observed[3] if len(observed) > 3 else {}
    # Recorder can lag one or more solves. Only accept a contiguous measured
    # prefix; don't rewind an already persisted checkpoint during a data gap.
    for k in range(min(hours, 9), 2, -1):
        if previous and previous["hours"] > k:
            break
        bins = [start + timedelta(hours=i) for i in range(k)]
        ac = [power.get(t) for t in bins]
        outdoor = [observed[1].get(t) for t in bins[-2:]]
        if not valid(ac, k, 0, 10000) or not valid(outdoor, 2):
            continue
        measured = [w / 1000 for w in ac]
        inputs = [
            1,
            heat,
            fmean(measured[-2:]),
            fmean(measured),
            fmean(outdoor),
            outdoor[1] - outdoor[0],
        ]
        bedroom = [room.get(t) for t in bins[-2:]]
        use_room = valid(bedroom, 2, 5, 40)
        if use_room:
            inputs.extend([bedroom[1], bedroom[1] - bedroom[0]])
        weights = (_BEDROOM if use_room else _OUTDOOR)[k]
        estimate = sum(x * w for x, w in zip(inputs, weights, strict=True))
        update = {
            "hours": k,
            "measured": measured,
            "source": "bedroom" if use_room else "outdoor",
            "remaining": max(0.0, min(estimate, 6.0 * (10 - k))),
        }
        if previous and all(
            previous.get(key) == value for key, value in update.items()
        ):
            return previous
        update["issued_minutes"] = (slot - start) // timedelta(minutes=1)
        return update
    return previous


# Relative hourly circuit energy, normalized within each half of the night.
PROFILE = (
    0.12904936,
    0.17877045,
    0.12700636,
    0.10181197,
    0.09336186,
    0.08380380,
    0.08603372,
    0.07425098,
    0.06639113,
    0.05952037,
)


def allocate(target, embedded_w, elapsed, minutes, *, update=None):
    """Preserve previously forecast elapsed kWh and only fill positive deficits."""
    count = 60 // minutes
    if (
        30 % minutes
        or len(elapsed) + len(embedded_w) != 10 * count
        or not all(math.isfinite(x) and x >= 0 for x in [target, *elapsed, *embedded_w])
    ):
        raise ValueError("incomplete paired history")
    scale = 1.0 if update else target
    shape = [
        scale * share * w / sum(group) / count
        for group, share in ((PROFILE[:5], 0.63), (PROFILE[5:], 0.37))
        for w in group
        for _ in range(count)
    ]
    future = shape[len(elapsed) :]
    native = [w * minutes / 60000 for w in embedded_w]
    if update:
        # A late update covers only the unelapsed fraction of its profile.
        # On every subsequent roll also debit intervening planned slots.
        pos = update["hours"] * count
        issued = update["issued_minutes"] // minutes
        ratio = update["remaining"] / sum(shape[pos:])
        left = sum(shape[issued:]) * ratio - sum(elapsed[issued:])
        weight = sum(future)
        future = [value * left / weight for value in future]
    else:
        left = min(sum(future), target - sum(elapsed))
    budget = max(0, left - sum(native))
    deficits = [max(0, goal - base) for goal, base in zip(future, native, strict=True)]
    total = sum(deficits)
    extra = [budget * d / total if total else 0.0 for d in deficits]
    return elapsed + [a + b for a, b in zip(native, extra, strict=True)], [
        x * 60000 / minutes for x in extra
    ]


def observations(rows, sensors, multiplier):
    """Hourly Recorder means. Project each circuit hour onto both half hours."""
    data = []
    for key in sensors:
        series = {}
        for point in rows.get(key, []):
            stamp, value = point.get("start"), point.get("mean")
            if isinstance(stamp, (float, int)):
                stamp = datetime.fromtimestamp(stamp, timezone.utc)
            if (
                not isinstance(stamp, datetime)
                or not stamp.tzinfo
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                continue
            if key == sensors[0]:
                value *= multiplier
                if not 0 <= value < 100000:
                    continue
                series[stamp + timedelta(minutes=30)] = value
            series[stamp] = value
        data.append(series)
    return tuple(data)


def reference(start, observed, forecast, *, slot=None):
    """Use issue-time hourly points, never a daily low or observed future weather."""
    _, outdoor, dew = observed[:3]

    def window(source, first, end):
        return [source.get(start + timedelta(hours=i)) for i in range(first, end)]

    day = window(outdoor, -15, -3)
    prior = window(outdoor, -63, -15)
    humid = window(dew, -7, -3)
    # Providers may label the corresponding local clock hour :00 or :30.
    values = dict(forecast)
    forecast_start = start
    night = window(values, 0, 10)
    if all(x is None for x in night):
        forecast_start -= timedelta(minutes=30)
        night = window({t + timedelta(minutes=30): v for t, v in forecast}, 0, 10)
    estimates = targets(day, prior, humid, night)
    base = estimates.get("retained_heat")
    increment = 0.0
    evening = window(outdoor, -3, -1)
    refreshed = (
        slot is not None and slot >= start - timedelta(hours=1) and valid(evening, 2)
    )
    if base is not None:
        # Two alternative fits, never cumulative. Both require persistent heat
        # in the issue-time forecast for the second half of the night.
        recent = evening if refreshed else day[-2:]
        slope = 1.4192746010998443 if refreshed else 1.29339572291733
        excess = min(fmean(recent) - 32, fmean(night[5:]) - 27)
        increment = max(0.0, min(4.0, 26 - base, slope * excess))
        estimates["retained_heat"] = base + increment
    return {
        "targets_kwh": estimates,
        "base_retained_heat_kwh": base,
        "heat_increment_kwh": increment,
        "heat_stage": "evening" if refreshed else "initial",
        "hourly_start": start.isoformat(),
        "forecast_start": forecast_start.isoformat(),
        "observed_until": (start - timedelta(hours=1 if refreshed else 3)).isoformat(),
        "hourly_c": night,
        "day_hours": sum(v is not None for v in day),
        "prior_hours": sum(v is not None for v in prior),
        "dew_hours": sum(v is not None for v in humid),
        "forecast_hours": sum(v is not None for v in night),
        "degree_hours": sum(max(0, t - 24) for t in day) if valid(day, 12) else None,
    }


class Cooling:
    """One opt-in estimate per local summer night, shared by repeat forecasts."""

    def __init__(self, mode, sensors, store, *, bedroom=None):
        self.mode = mode if mode in ("retained_heat", "hot_evening") else "off"
        self.sensors = sensors
        self.bedroom = bedroom if self.mode == "retained_heat" else None
        self.store = store
        self.saved = None
        self.lock = asyncio.Lock()

    async def read(self, hass, now, start):
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        units = [
            hass.states.get(key).attributes.get("unit_of_measurement")
            for key in self.sensors
        ]
        if units[0] not in ("W", "kW") or units[1:] != ["°C", "°C"]:
            return None
        sensors = self.sensors
        if self.bedroom:
            room = hass.states.get(self.bedroom)
            if room and room.attributes.get("unit_of_measurement") == "°C":
                sensors = (*sensors, self.bedroom)
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            min(start, now - timedelta(hours=72)) - timedelta(hours=1),
            now,
            set(sensors),
            "hour",
            None,
            {"mean"},
        )
        return observations(rows, sensors, 1000 if units[0] == "kW" else 1)

    def status(self, reason):
        return {
            "mode": self.mode,
            "status": reason,
            "added_kwh": 0.0,
            "meter": self.sensors[0],
        }

    @staticmethod
    def window(local, minutes):
        """Share the issue-time gate with the optional non-AC history fit."""
        slot = local.replace(
            minute=local.minute - local.minute % minutes, second=0, microsecond=0
        )
        start = slot.replace(hour=21, minute=30)
        if slot < start - timedelta(hours=14):
            start -= timedelta(days=1)
        end = start + timedelta(hours=10)
        if (
            start.month not in (11, 12, 1, 2, 3)
            or slot < start - timedelta(hours=3)
            or start.utcoffset() != end.utcoffset()
            or 30 % minutes
        ):
            return None
        return slot, start

    async def apply(
        self,
        local,
        minutes,
        load,
        embedded,
        observed,
        forecast,
        source,
        *,
        residual=None,
        live_ac=None,
    ):
        window = self.window(local, minutes)
        if not window:
            return load, self.status("outside_window")
        slot, start = window
        if not observed:
            return load, self.status("missing_statistics")
        offset = int((start - slot).total_seconds() // (60 * minutes))
        first = max(0, offset)
        last = offset + 600 // minutes
        if last > len(load) or last <= first:
            return load, self.status("short_horizon")
        key = [start.isoformat(), minutes, *self.sensors]
        async with self.lock:
            if self.saved is None:
                self.saved = await self.store.async_load() or {}
            previous = self.saved if self.saved.get("key") == key else {}
            if previous and previous["slot"] > slot.timestamp():
                return load, self.status("superseded")
            if local < start:
                if not source or source.get("type") != "hourly":
                    return load, self.status("missing_hourly")
                ref = reference(start, observed, forecast, slot=slot)
                ref.update(
                    issued_at=local.isoformat(),
                    night=start.date().isoformat(),
                    weather=source["entity_id"],
                )
                if not ref["targets_kwh"]:
                    reason = (
                        "below_threshold"
                        if ref["degree_hours"] is not None and ref["degree_hours"] < 20
                        else "missing_inputs"
                    )
                    return load, {**self.status(reason), **ref}
            elif previous:
                ref = previous["reference"]
            else:
                return load, self.status("missing_evening_reference")
            target = ref["targets_kwh"].get(self.mode)
            if self.mode != "off" and target is None:
                return load, {**self.status("missing_inputs"), **ref}
            consumed = previous.get("plan", [])[: max(0, -offset)]
            native = embedded[first:last]
            if (
                len(consumed) != max(0, -offset)
                or len(native) != last - first
                or not all(math.isfinite(v) and v >= 0 for v in native)
            ):
                return load, {**self.status("unpaired_meter"), **ref}
            separate = self.mode == "retained_heat"
            if separate and (
                not residual
                or len(residual) < last
                or not all(math.isfinite(w) and w >= 0 for w in residual[first:last])
            ):
                return load, {**self.status("unpaired_meter"), **ref}
            update = None
            if separate:
                update = checkpoint(
                    start,
                    slot,
                    ref.get("degree_hours"),
                    observed,
                    live_ac,
                    previous.get("checkpoint"),
                )
            plan, delta = allocate(
                target or 0.0, native, consumed, minutes, update=update
            )
            updated = {
                "checkpoint": update,
                "key": key,
                "reference": ref,
                "plan": plan,
                "slot": slot.timestamp(),
            }
            # Keep the last pre-night forecast across reloads; after start only
            # the elapsed prefix survives. Do not write again for an identical solve.
            if updated != previous:
                await self.store.async_save(updated)
                self.saved = updated

            def by_hour(watts):
                # Report remaining energy only; elapsed periods are not measurements.
                slots = [0.0] * len(consumed) + watts
                n = 60 // minutes
                return [
                    round(sum(slots[i : i + n]) * minutes / 60000, 5)
                    for i in range(0, len(slots), n)
                ]

            count = 60 // minutes
            hourly = [sum(plan[i : i + count]) for i in range(0, len(plan), count)]
            measured = update["measured"] if update else []
            hourly[: len(measured)] = measured
            result = load.copy()
            for index, w in enumerate(delta, first):
                if separate:
                    result[index] = residual[index] + embedded[index] + w
                else:
                    result[index] += w
            return result, {
                **self.status("off" if self.mode == "off" else "ready"),
                **ref,
                "slot": slot.isoformat(),
                "non_ac_kwh": sum(residual[first:last]) * minutes / 60000
                if separate
                else None,
                "house_delta_kwh": (sum(result[first:last]) - sum(load[first:last]))
                * minutes
                / 60000,
                "target_kwh": target,
                "elapsed_kwh": sum(consumed),
                "embedded_kwh": sum(native) * minutes / 60000,
                "added_kwh": sum(delta) * minutes / 60000,
                "adaptive_hours": len(measured),
                "adaptive_source": update["source"] if update else None,
                "measured_kwh": sum(measured) if measured else None,
                "remaining_kwh": sum(plan[len(consumed) :]),
                "projected_kwh": sum(hourly),
                "predawn_kwh": sum(hourly[5:]),
                "hourly_added_kwh": by_hour(delta),
                "hourly_embedded_kwh": by_hour(native),
                "hourly_kwh": [round(value, 5) for value in hourly],
            }
