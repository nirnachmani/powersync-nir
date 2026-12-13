"""One-time read-only history adapters. No HA database access or equipment calls."""

import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "custom_components/power_sync")
)
import research_archive as a


def history(start, end, names):
    params = urllib.parse.urlencode(
        {
            "filter_entity_id": ",".join(names),
            "end_time": end.isoformat(),
            "significant_changes_only": "0",
        }
    )
    if isinstance(names, list):
        params += "&skip_initial_state"
    url = (
        os.environ["HASS_URL"].rstrip("/")
        + "/api/history/period/"
        + start.isoformat()
        + "?"
        + params
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                urllib.request.Request(
                    url, headers={"Authorization": "Bearer " + os.environ["HASS_TOKEN"]}
                ),
                timeout=75,
            ) as f:
                return json.load(f)
        except OSError:
            if attempt == 2:
                raise
            time.sleep(3)


def recorder(start, end, bindings):
    out = defaultdict(list)
    values = {}
    source = "recorder"
    names = {v: k for k, v in bindings.items()}
    changes = []
    for series in history(start, end, names):
        for s in series:
            k = names[s["entity_id"]]
            attr = s["attributes"]
            ts = a.epoch(s["last_updated"])
            changes.append((ts, k, s["state"], attr.get("unit_of_measurement")))
            if k == "hvac":
                changes.extend(
                    [
                        (ts, "indoor_c", attr.get("current_temperature"), "°C"),
                        (ts, "hvac_action", attr.get("hvac_action"), None),
                    ]
                )
    changes.sort(key=lambda x: x[0])
    i = 0
    for t in range(int(start.timestamp()), int(end.timestamp()), 300):
        while i < len(changes) and changes[i][0] <= t:
            ts, k, v, u = changes[i]
            values[k] = (v, u, ts)
            i += 1
        if values:
            for table, rows in a.site(t, values, source).items():
                out[table].extend(rows)
    names = [
        "sensor.home_" + ch + "_" + kind
        for ch in ["general", "feed_in"]
        for kind in ["price", "forecast"]
    ] + ["sensor.power_sync_tariff_schedule", a.LOAD, a.STATUS]
    for series in history(start, end, names):
        for s in series:
            e = s["entity_id"]
            ts = a.epoch(s["last_updated"])
            attr = s["attributes"]
            if ts < start.timestamp() or ts >= end.timestamp():
                continue
            if e in [a.STATUS, a.LOAD]:
                for k, rows in a.context(
                    ts,
                    attr.get("history_diagnostics", {}).get("cooling"),
                    attr.get("reserve_visibility"),
                    source,
                ).items():
                    out[k].extend(rows)
            elif e.endswith("tariff_schedule"):
                for r in attr.get("schedule", []):
                    if not r.get("date"):
                        continue
                    t = (
                        datetime.fromisoformat(r["date"] + "T" + r["time"])
                        .replace(tzinfo=a.ZONE)
                        .timestamp()
                    )
                    out["tariffs"].append(
                        {
                            "ts": ts,
                            "source": "reconstructed_half_hour",
                            "target": t,
                            "buy": a.num(r.get("buy")),
                            "sell": a.num(r.get("sell")),
                        }
                    )
            else:
                fc = e.endswith("forecast")
                for r in attr.get("forecasts", []) if fc else [attr]:
                    stop = a.epoch(r.get("end_time"))
                    minutes = a.num(r.get("duration"))
                    if not stop or not minutes:
                        continue
                    out["amber_forecasts" if fc else "price_revisions"].append(
                        {
                            "ts": ts,
                            "source": "ha_amber",
                            "target": stop - minutes * 60,
                            "end": stop,
                            "channel": "feedIn" if "feed_in" in e else "general",
                            "kind": "ForecastInterval" if fc else "reported",
                            "estimate": r.get("estimate"),
                            "price": a.num(r.get("per_kwh")),
                            "renewables": a.num(r.get("renewables")),
                            "spike": r.get("spike_status"),
                        }
                    )
    return out


def save(root, ts, data, key, apply):
    counts = {k: len(v) for k, v in data.items() if v}
    print(key, counts, flush=True)
    if counts and apply:
        ident = hashlib.sha256(key.encode()).hexdigest()[:32]
        day = datetime.fromtimestamp(ts, a.ZONE).date().isoformat()
        name = day + "-" + ident + ".json.gz"
        # Never overwrite a prior snapshot with re-queried or partial history.
        if (root / "inbox" / name).exists():
            return
        for manifest in root.glob(day + "-*/manifest.json"):
            if name in json.loads(manifest.read_text())["batches"]:
                return
        a.batch(root, ts, data, ident)


def logs(root, f, apply):
    data = defaultdict(list)
    n = 0
    skipped = 0
    with f.open("rb") as fp:
        for line in fp:
            if b'"solver_capture"' not in line[:150] or not line.endswith(b"\n"):
                continue
            try:
                event = json.loads(line)
                rows = a.plan(event)
            except (ValueError, KeyError, TypeError, IndexError):
                skipped += 1
                continue
            if not rows:
                continue
            for k, v in rows.items():
                data[k].extend(v)
            if len(data["decisions"]) >= 80:
                save(root, data["decisions"][0]["ts"], data, f.name + str(n), apply)
                data.clear()
                n += 1
    if data:
        save(root, data["decisions"][0]["ts"], data, f.name + str(n), apply)
    print(f.name, "unparseable", skipped, flush=True)


async def hourly(root, first, last, apply):
    import aiohttp

    metrics = {v: k for k, v in a.site_map(root).items() if v.startswith("sensor.")} | {
        "sensor.home_" + ch + "_" + k: ch + "_" + k
        for ch in ["general", "feed_in"]
        for k in ["price", "forecast"]
    }
    async with (
        aiohttp.ClientSession() as client,
        client.ws_connect(
            os.environ["HASS_URL"].rstrip("/").replace("http", "ws", 1)
            + "/api/websocket",
            max_msg_size=32000000,
        ) as ws,
    ):
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": os.environ["HASS_TOKEN"]})
        if (await ws.receive_json())["type"] != "auth_ok":
            raise ValueError("HA auth")
        await ws.send_json({"id": 1, "type": "recorder/list_statistic_ids"})
        units = {
            v["statistic_id"]: v.get("unit_of_measurement")
            for v in (await ws.receive_json())["result"]
        }
        print("statistics", len(set(metrics) & units.keys()))
        i = 1
        while first <= last:
            i += 1
            end = min(first + timedelta(days=14), last + timedelta(days=1))
            rows = defaultdict(list)
            await ws.send_json(
                {
                    "id": i,
                    "type": "recorder/statistics_during_period",
                    "start_time": datetime.combine(
                        first, datetime.min.time(), a.ZONE
                    ).isoformat(),
                    "end_time": datetime.combine(
                        end, datetime.min.time(), a.ZONE
                    ).isoformat(),
                    "period": "hour",
                    "statistic_ids": list(metrics),
                    "types": ["mean", "min", "max", "sum", "state"],
                }
            )
            msg = await ws.receive_json()
            if not msg["success"]:
                raise ValueError(msg.get("error"))
            for key, stats in msg["result"].items():
                for s in stats:
                    ts = s["start"] / 1000
                    day = datetime.fromtimestamp(ts, a.ZONE).date()
                    if first <= day < end:
                        rows[day].append(
                            dict(
                                ts=ts,
                                source="ha_hourly",
                                metric=metrics[key],
                                unit=units.get(key),
                                **{
                                    k: s.get(k)
                                    for k in ("mean", "min", "max", "sum", "state")
                                },
                            )
                        )
            for day, data in sorted(rows.items()):
                save(
                    root,
                    data[0]["ts"],
                    {"hourly_history": data},
                    "hourly-" + day.isoformat(),
                    apply,
                )
            first = end


if __name__ == "__main__":
    root = Path(sys.argv[1])
    apply = "--apply" in sys.argv
    if sys.argv[2] == "hourly":
        import asyncio

        asyncio.run(
            hourly(
                root,
                date.fromisoformat(sys.argv[3]),
                date.fromisoformat(sys.argv[4]),
                apply,
            )
        )
    elif sys.argv[2] == "logs":
        for f in sorted(
            (root.parent / "power_sync_diagnostics").glob(
                "**/optimizer-????-??-??.jsonl"
            )
        ):
            if sys.argv[3] <= f.stem[-10:] <= sys.argv[4]:
                logs(root, f, apply)
    else:
        bindings = a.site_map(root)
        day = date.fromisoformat(sys.argv[3])
        last = date.fromisoformat(sys.argv[4])
        now = time.time()
        while day <= last:
            midnight = datetime.combine(day, datetime.min.time(), a.ZONE)
            day += timedelta(days=1)
            stop = midnight + timedelta(days=1)
            t = midnight.timestamp()
            while t < min(stop.timestamp(), now):
                until = min(t + 4 * 3600, stop.timestamp(), now)
                start = datetime.fromtimestamp(t, a.ZONE)
                end = datetime.fromtimestamp(until, a.ZONE)
                save(root, t, recorder(start, end, bindings), start.isoformat(), apply)
                t = until
                time.sleep(0.3)
