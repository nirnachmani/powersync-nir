"""NAS research observer. Only detached diagnostic values, no device interfaces."""

import gzip
import json
import math
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Australia/Adelaide")
MARK = "powersync-nas-v1"
MOUNT = Path("/share/NAS_Backup")
SITE_KEYS = frozenset(
    [
        "grid_in",
        "grid_out",
        "pv",
        "house",
        "charge",
        "discharge",
        "soc_pct",
        "battery_kw",
        "house_kw",
        "pv_kw",
        "grid_in_kw",
        "grid_out_kw",
        "capacity",
        "ev",
        "ev_kw",
        "ac",
        "ac_kw",
        "export_limit",
        "curtailment",
        "hvac",
        "outdoor_c",
        "humidity",
        "dew_c",
        "wind_kmh",
        "bedroom_c",
        "guest_c",
    ]
)
METERS = ["grid_in", "grid_out", "pv", "house", "charge", "discharge", "ev", "ac"]
WEATHER = [
    "outdoor_c",
    "humidity",
    "dew_c",
    "wind_kmh",
    "bedroom_c",
    "guest_c",
    "indoor_c",
]
LOAD = "sensor.power_sync_lp_load_forecast"
STATUS = "sensor.power_sync_optimization_status"


def site_map(root):
    """Read the private metric bindings from the provisioned archive only."""
    path = root / "site.json"
    if (
        root.is_symlink()
        or path.is_symlink()
        or (root / "archive.id").read_text() != MARK
    ):
        raise OSError("archive not armed")
    with path.open("rb") as stream:
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("oversized site mapping")
    mapping = json.loads(data)
    if not isinstance(mapping, dict) or mapping.keys() != SITE_KEYS:
        raise ValueError("invalid archive metrics")
    for key, entity in mapping.items():
        domain = {"hvac": "climate", "export_limit": "number"}.get(key, "sensor")
        if not isinstance(entity, str) or not re.fullmatch(
            domain + r"\.[a-z0-9_]+", entity
        ):
            raise ValueError("invalid archive entity")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("duplicate archive entity")
    return mapping


def num(v):
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def epoch(v):
    if isinstance(v, dict):
        v = v.get("$datetime")
    if not v:
        return None
    d = datetime.fromisoformat(str(v))
    return d.timestamp() if d.tzinfo else None


def prices(entries, ts, source, received=None, selected=None):
    rows = []
    for e in entries or ():
        channel = e.get("channelType")
        end = epoch(e.get("endTime") or e.get("nemTime"))
        duration = num(e.get("duration"))
        if channel not in ("general", "feedIn") or not end or not duration:
            continue
        scale = -0.01 if channel == "feedIn" else 0.01
        adv = e.get("advancedPrice") or {}
        variants = {k: num(v) * scale for k, v in adv.items() if num(v) is not None}
        value = num(e.get("perKwh"))
        rows.append(
            {
                "ts": ts,
                "source": source,
                "received": epoch(e.get("_observed_at")) or received,
                "issued": epoch(e.get("issuedAt")),
                "target": end - 60 * duration,
                "end": end,
                "channel": channel,
                "kind": e.get("type"),
                "estimate": e.get("estimate"),
                "price": None if value is None else value * scale,
                "selected": selected,
                "predicted": variants.get("predicted"),
                "variants": json.dumps(variants, sort_keys=True),
                "renewables": num(e.get("renewables")),
                "spike": e.get("spikeStatus"),
            }
        )
    return rows


def at(series, i):
    return (
        num(series[i])
        if isinstance(series, (list, tuple)) and i is not None and i < len(series)
        else None
    )


def plan(event, extra=None):
    extra = extra or {}
    for c in event["capture"]["cycles"]:
        if c.get("outcome") != "committed" or not c.get("attempts"):
            continue
        attempt = c["attempts"][-1]
        inputs = attempt["inputs"]
        state = attempt.get("state", {})
        ts = epoch(event["timestamp_utc"])
        key = event.get("trace_id") or str(event["session_id"]) + "-" + str(
            event["sequence"]
        )
        meta = {"ts": ts, "decision": key, "source": extra.get("source", "capture")}
        reserve = extra.get("reserve") or {}
        decision = dict(
            **meta,
            recommended_pct=num(reserve.get("suggested_optimizer_reserve_percent")),
            configured_pct=num(reserve.get("configured_optimizer_reserve_percent")),
            hardware_pct=num(reserve.get("hardware_reserve_percent")),
            version=event.get("version"),
            started=epoch(attempt.get("decision_time")),
            soc=num(inputs.get("current_soc")),
            cost_function=inputs.get("cost_function"),
            allow_export=inputs.get("allow_battery_export"),
            allow_charge=inputs.get("allow_grid_charge"),
            manual=inputs.get("manual_control"),
            confidence=json.dumps(extra.get("confidence")),
            curve_ts=extra.get("curve_ts"),
            **{
                k: num(state.get(k))
                for k in [
                    "backup_reserve",
                    "hardware_reserve",
                    "capacity_kwh",
                    "charge_efficiency",
                    "discharge_efficiency",
                    "interval_minutes",
                    "max_charge_w",
                    "max_discharge_w",
                    "max_grid_export_w",
                    "max_grid_import_w",
                    "export_reserve_floor",
                ]
            },
        )
        price_index = {t: i for i, t in enumerate(extra.get("targets", ()))}
        idx = {
            epoch(t): i for i, t in enumerate(inputs.get("schedule_timestamps") or [])
        }
        slots = []
        for s in c["stages"][-1]["schedule"]:
            t = epoch(s["timestamp"])
            i = idx.get(t)
            row = dict(
                **meta,
                target=t,
                action=s.get("action"),
                control=s.get("control_action"),
                aligned=i is not None,
                **{
                    k: num(s.get(k))
                    for k in [
                        "battery_charge_w",
                        "battery_discharge_w",
                        "ev_charge_w",
                        "soc",
                        "power_w",
                    ]
                },
            )
            for k, v in {
                "buy": "import_prices",
                "sell": "export_prices",
                "pv_kw": "solar_forecast",
                "load_kw": "load_forecast",
                "limit_w": "grid_export_limits_w",
            }.items():
                row[k] = at(inputs.get(v), i)
            for k in ("raw_buy", "raw_sell", "weighted_sell"):
                row[k] = at(extra.get(k), price_index.get(t))
            row["original_load_w"] = at(extra.get("original_load_w"), i)
            row["load_start"] = extra.get("load_start")
            row["fixed_ev_w"] = at(extra.get("fixed_ev"), i)
            row["adjusted_home_w"] = at(extra.get("house"), i)
            # Net AC balance estimate, not a metered import or an inverter command.
            keys = (
                "load_kw",
                "pv_kw",
                "battery_charge_w",
                "battery_discharge_w",
                "ev_charge_w",
            )
            if all(row[k] is not None for k in keys):
                row["balance_w"] = (
                    1000 * (row["load_kw"] - row["pv_kw"])
                    + row["battery_charge_w"]
                    - row["battery_discharge_w"]
                    + row["ev_charge_w"]
                )
            slots.append(row)
        if not slots:
            raise ValueError("empty schedule")
        return {"decisions": [decision], "plan_slots": slots}
    return {}


def context(ts, cooling, reserve, source):
    c = cooling or {}
    r = reserve or {}
    start = epoch(c.get("hourly_start"))
    out = {}
    if c:
        out["load_adjustments"] = [
            dict(
                ts=ts,
                source=source,
                issued=epoch(c.get("issued_at")),
                mode=c.get("mode"),
                status=c.get("status"),
                **{
                    k: num(c.get(k))
                    for k in ("added_kwh", "target_kwh", "embedded_kwh", "elapsed_kwh")
                },
                hourly_added=json.dumps(c.get("hourly_added_kwh")),
                hourly_embedded=json.dumps(c.get("hourly_embedded_kwh")),
            )
        ]
        if start:
            out["weather_forecasts"] = [
                {
                    "ts": ts,
                    "source": source,
                    "issued": epoch(c.get("issued_at")),
                    "target": start + 3600 * i,
                    "temp_c": num(v),
                }
                for i, v in enumerate(c.get("hourly_c") or [])
            ]
    if r:
        out["reserves"] = [
            {
                "ts": ts,
                "source": source,
                "manual_pct": num(r.get("manual_minimum_percent")),
                "recommended_pct": num(r.get("recommended_percent")),
                "active_pct": num(r.get("active_software_floor_percent")),
                "hardware_pct": num(r.get("hardware_baseline_percent")),
                "auto_apply": r.get("auto_apply_enabled"),
            }
        ]
    return out


def site(ts, values, source):
    # Each value includes its own observation timestamp and unit.
    row = {"ts": ts, "source": source}
    weather = row.copy()
    for k, (v, unit, seen) in values.items():
        dst = weather if k in WEATHER else row
        if k not in ("hvac", "curtailment", "hvac_action"):
            v = num(v)
            if v is not None:
                if unit == "MWh":
                    v *= 1000
                if unit in ("W", "Wh"):
                    v /= 1000
                if k in METERS and unit not in ("Wh", "kWh", "MWh"):
                    v = None
        dst[k] = v
        dst[k + "_at"] = seen
    return {"site_5m": [row], "weather_5m": [weather]}


def batch(root, ts, tables, identity=None):
    day = datetime.fromtimestamp(ts, ZONE).date().isoformat()
    name = day + "-" + (identity or uuid.uuid4().hex) + ".json.gz"
    folder = root / "inbox"
    if folder.is_symlink() or (root / "archive.id").read_text() != MARK:
        raise OSError("archive not armed")
    path = folder / name
    part = folder / (name + ".part")
    payload = json.dumps(
        {"schema": 1, "tables": tables}, allow_nan=False, separators=(",", ":")
    ).encode()
    with part.open("xb") as f:
        f.write(gzip.compress(payload, compresslevel=2, mtime=0))
        f.flush()
        os.fsync(f.fileno())
    part.replace(path)
    return path


def attach(rec, opt, fixed_ev=None, house=None):
    # Detached tuples belong to this solve, not the next queued solve.
    extra = {
        "source": "live",
        "fixed_ev": tuple(fixed_ev or ()),
        "house": tuple(house or ()),
        "reserve": dict(
            getattr(
                getattr(opt, "_last_optimizer_result", None),
                "reserve_recommendation",
                {},
            )
            or {}
        ),
        "confidence": dict(getattr(opt, "_last_amber_forecast_confidence", {}) or {}),
    }
    prices_snapshot = getattr(opt, "_archive_prices", None)
    if prices_snapshot:
        times, buy, sell, weighted, stamp = prices_snapshot
        extra.update(
            targets=tuple(v.timestamp() for v in times),
            raw_buy=tuple(buy),
            raw_sell=tuple(sell),
            weighted_sell=tuple(weighted),
            curve_ts=stamp.timestamp() if isinstance(stamp, datetime) else None,
        )
    est = getattr(opt, "_load_estimator", None)
    if (load := getattr(est, "_archive_load", None)) and (
        not prices_snapshot
        or abs(load[0].timestamp() - extra["targets"][0]) < load[1] * 60
    ):
        start, minutes, original = load
        extra.update(
            original_load_w=original,
            load_start=start.timestamp(),
            load_step=minutes * 60,
        )
        extra["weather"] = getattr(est, "_archive_weather", None)
    rec.archive_context = extra


def write(ts, tables):
    # Using a directory descriptor also prevents local fallback on a lazy unmount.
    if not os.path.ismount(MOUNT):
        raise OSError("NAS offline")
    fd = os.open(MOUNT, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.ismount(MOUNT) or not os.path.samestat(
            os.fstat(fd), MOUNT.stat()
        ):
            raise OSError("mount changed")
        base = Path("/proc/self/fd") / str(fd) / "power_sync_archive"
        if base.is_symlink() or base.stat().st_dev != os.fstat(fd).st_dev:
            raise OSError("invalid archive")
        batch(base, ts, tables)
        if not (base / "activated").exists():
            with (base / "activated").open("x") as f:
                f.write(str(ts))
        kind = tables["health"][0]["source"]
        for flag in ("live", "last-" + kind):
            part = base / (flag + "-" + uuid.uuid4().hex + ".tmp")
            with part.open("x") as f:
                f.write(str(ts))
            part.replace(base / flag)
    finally:
        os.close(fd)


class Writer:
    def __init__(self):
        self.tasks = queue.Queue(maxsize=6)
        self.drops = self.errors = self.seq = 0
        self.session = uuid.uuid4().hex
        self.last_ok = None
        self.site_map = None
        threading.Thread(name="PowerSync archive", daemon=True, target=self.run).start()

    def offer(self, kind, *args):
        self.seq += 1
        try:
            self.tasks.put_nowait((time.time(), self.seq, kind, args))
        except queue.Full:
            self.drops += 1

    def run(self):
        while True:
            ts, n, kind, args = self.tasks.get()
            try:
                if time.time() - ts > 60:
                    self.drops += 1
                    continue
                if kind == "configure":
                    if not os.path.ismount(MOUNT):
                        raise OSError("NAS offline")
                    self.site_map = site_map(MOUNT / "power_sync_archive")
                    continue
                if kind == "plan":
                    tables = plan(*args)
                    if not tables:
                        continue
                    if weather := args[1].get("weather"):
                        received, temperatures = weather
                        tables["weather_forecasts"] = [
                            {
                                "ts": ts,
                                "source": "load_weather",
                                "issued": None,
                                "received": received,
                                "target": t.timestamp(),
                                "temp_c": num(v),
                            }
                            for t, v in temperatures
                        ]
                elif kind == "prices":
                    curves, selected = args
                    items = []
                    for src, received, rows in curves:
                        items.extend(prices(rows, ts, src, epoch(received), selected))
                    if not items:
                        raise ValueError("no Amber data")
                    tables = {
                        "amber_forecasts": [
                            e for e in items if e["kind"] == "ForecastInterval"
                        ],
                        "price_revisions": [
                            e for e in items if e["kind"] != "ForecastInterval"
                        ],
                    }
                else:
                    values, cooling, reserve, *estimates = args
                    tables = site(ts, values, "live")
                    if estimates:
                        tables["site_5m"][0].update(estimates[0])
                    tables.update(context(ts, cooling, reserve, "live"))
                tables["health"] = [
                    {
                        "ts": ts,
                        "source": kind,
                        "session": self.session,
                        "seq": n,
                        "drops": self.drops,
                        "errors": self.errors,
                    }
                ]
                write(ts, tables)
                self.last_ok = ts
            except Exception:  # noqa: BLE001 - Never let telemetry interrupt the coordinator or kill its writer.
                self.errors += 1
            finally:
                self.tasks.task_done()


class Integrator:
    """Left-hold estimate from recent HA states; only publish complete windows."""

    def __init__(self):
        self.previous = {}
        self.last = None
        self.energy = {}
        self.seconds = {}

    def add(self, ts, values):
        current = {}
        for k in METERS:
            key = "battery_kw" if k in ("charge", "discharge") else k + "_kw"
            value, unit, seen = values.get(key, (None, None, None))
            n = num(value)
            if (
                n is None
                or unit not in ("W", "kW")
                or seen is None
                or abs(ts - seen) > 120
            ):
                continue
            if unit == "W":
                n /= 1000
            current[k] = max(0, -n if k == "discharge" else n)
        elapsed = ts - self.last if self.last is not None else 0
        if 0 < elapsed <= 40:
            for k, power in self.previous.items():
                if k in current:
                    self.energy[k] = self.energy.get(k, 0) + power * elapsed / 3600
                    self.seconds[k] = self.seconds.get(k, 0) + elapsed
        else:
            self.energy.clear()
            self.seconds.clear()
        self.previous = current
        self.last = ts
        if round(ts / 30) % 10:
            return {}
        result = {
            k + "_est_kwh": v
            for k, v in self.energy.items()
            if 295 <= self.seconds[k] <= 305
        }
        self.energy.clear()
        self.seconds.clear()
        return result


_writer = None


def start(hass, entry, amber, diagnostics):
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_track_utc_time_change

    global _writer
    if _writer is None:
        _writer = Writer()
    writer = _writer
    writer.offer("configure")
    integrator = Integrator()

    @callback
    def sample(now):
        try:
            values = {}
            bindings = writer.site_map
            if bindings is None:
                writer.offer("configure")
                return
            for k, e in bindings.items():
                if (s := hass.states.get(e)) is None:
                    continue
                seen = getattr(s, "last_reported", s.last_updated).timestamp()
                values[k] = (s.state, s.attributes.get("unit_of_measurement"), seen)
                if k == "hvac":
                    values["indoor_c"] = (
                        s.attributes.get("current_temperature"),
                        "°C",
                        seen,
                    )
                    values["hvac_action"] = (
                        s.attributes.get("hvac_action"),
                        None,
                        seen,
                    )
            estimates = integrator.add(now.timestamp(), values)
            if now.minute % 5 or now.second != 0:
                return
            load = hass.states.get(LOAD)
            status = hass.states.get(STATUS)
            writer.offer(
                "sample",
                values,
                dict(
                    load.attributes.get("history_diagnostics", {}).get("cooling") or {}
                )
                if load
                else {},
                dict(status.attributes.get("reserve_visibility") or {})
                if status
                else {},
                estimates,
            )
        except Exception:  # noqa: BLE001 - Never let telemetry interrupt the coordinator or kill its writer.
            writer.errors += 1

    @callback
    def capture():
        try:
            d = amber.data or {}
            curves = []
            for name, stamp, entries in [
                (
                    "native_5m",
                    getattr(amber, "_forecast_5min_fetched_at", None),
                    d.get("forecast_5min"),
                ),
                (
                    "native_30m",
                    getattr(amber, "_forecast_30min_fetched_at", None),
                    getattr(amber, "_forecast_30min_cache", None),
                ),
                ("current", d.get("current_observed_at"), d.get("current")),
            ]:
                curves.append(
                    (
                        name,
                        stamp,
                        tuple(
                            {
                                **e,
                                "advancedPrice": dict(e.get("advancedPrice") or {}),
                                "_observed_at": (d.get("confirmed_observed_at", {}).get(e.get("channelType"))
                                                 if name == "current" else None),
                            }
                            for e in entries or ()
                            if isinstance(e, dict)
                        ),
                    )
                )
            writer.offer(
                "prices",
                curves,
                entry.options.get(
                    "amber_forecast_type",
                    entry.data.get("amber_forecast_type", "predicted"),
                ),
            )
        except Exception:  # noqa: BLE001 - Never let telemetry interrupt the coordinator or kill its writer.
            writer.errors += 1

    entry.async_on_unload(async_track_utc_time_change(hass, sample, second=(0, 30)))
    entry.async_on_unload(amber.async_add_listener(capture))
    diagnostics.archive_writer = writer
    capture()
