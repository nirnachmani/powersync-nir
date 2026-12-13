"""Server-only archive. One writer, immutable generations, read-only analytical views."""

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

import duckdb

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "custom_components/power_sync")
)
import research_archive as a

TABLES = {
    "site_5m",
    "weather_5m",
    "amber_forecasts",
    "price_revisions",
    "tariffs",
    "decisions",
    "plan_slots",
    "reserves",
    "weather_forecasts",
    "load_adjustments",
    "health",
    "hourly_history",
}
TEXT = {
    "source",
    "decision",
    "version",
    "action",
    "control",
    "kind",
    "channel",
    "variants",
    "spike",
    "selected",
    "cost_function",
    "confidence",
    "curtailment",
    "hvac",
    "hvac_action",
    "mode",
    "status",
    "hourly_added",
    "hourly_embedded",
    "session",
    "metric",
    "unit",
    "allow_charge",
    "allow_export",
    "manual",
}
RAW = r"\d{4}-\d\d-\d\d-[0-9a-f]{32}\.json\.gz"
GEN = r"\d{4}-\d\d-\d\d-[0-9a-f]{32}"


def connect():
    db = duckdb.connect(
        config={"threads": 2, "memory_limit": "1200MB", "temp_directory": ""}
    )
    db.execute("set timezone='Australia/Adelaide'")
    return db


def cutoff(today):
    try:
        return today.replace(year=today.year - 2).isoformat()
    except ValueError:
        return today.replace(year=today.year - 2, day=28).isoformat()


def guard(root):
    if (
        root.is_symlink()
        or (root / "inbox").is_symlink()
        or (root / "archive.id").read_text() != a.MARK
    ):
        raise ValueError("wrong archive")


def digest(p):
    if p.is_symlink():
        raise ValueError("link")
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pending(root):
    return sorted(
        p
        for p in (root / "inbox").iterdir()
        if re.fullmatch(RAW, p.name) and not p.is_symlink()
    )


def generations(root, start, end):
    for p in sorted(root.iterdir()):
        if (
            re.fullmatch(GEN, p.name)
            and start <= p.name[:10] <= end
            and not p.is_symlink()
        ):
            m = json.loads((p / "manifest.json").read_text())
            assert_manifest(m, p.name[:10])
            yield p, m


def assert_manifest(m, day):
    if (
        m["schema"] != 1
        or not m["tables"]
        or not set(m["tables"]) <= TABLES
        or not m["batches"]
        or not all(
            re.fullmatch(RAW, n) and n.startswith(day + "-") for n in m["batches"]
        )
    ):
        raise ValueError("bad manifest")


def check(p, m):
    for table, meta in m["tables"].items():
        if digest(p / (table + ".parquet")) != meta["sha256"]:
            raise ValueError("checksum failed: " + str(p))


def ingest(db, paths):
    cols = {}
    buffer = {}

    def flush(table):
        rows = buffer[table]
        names = sorted(set().union(*(r.keys() for r in rows)))
        if (
            "ts" not in names
            or "source" not in names
            or not all(re.fullmatch("[a-z][a-z0-9_]*", k) for k in names)
        ):
            raise ValueError("invalid fields")
        if table not in cols:
            cols[table] = set()
            db.execute(
                f"create temp table raw_{table} (ts double not null, source varchar not null)"
            )
            cols[table].update(["ts", "source"])
        for k in set(names) - cols[table]:
            kind = "varchar" if k in TEXT else "double"
            db.execute(f'alter table raw_{table} add column "{k}" {kind}')
            cols[table].add(k)
        select = ",".join(f'unnest(?) as "{k}"' for k in names)
        db.execute(
            f"insert into raw_{table} by name select " + select,
            [[r.get(k) for r in rows] for k in names],
        )
        rows.clear()

    for path in paths:
        with gzip.open(path, "rt") as f:
            b = json.load(f)
        if b["schema"] != 1 or not b["tables"] or not set(b["tables"]) <= TABLES:
            raise ValueError("unsupported batch")
        for table, rows in b["tables"].items():
            if not isinstance(rows, list):
                raise TypeError("invalid rows")
            if table == "decisions":
                for row in rows:
                    for k in ("allow_export", "allow_charge", "manual"):
                        row[k] = json.dumps(row.get(k), separators=(",", ":"))
            buffer.setdefault(table, []).extend(rows)
            if len(buffer[table]) >= 20000:
                flush(table)
    for t, rows in buffer.items():
        if rows:
            flush(t)
    return cols


def remove_committed(root, m):
    for name, sha in m["batches"].items():
        p = root / "inbox" / name
        if p.exists():
            if digest(p) != sha:
                raise ValueError("batch id reused: " + name)
            p.unlink()


def convert(root, day):
    guard(root)
    dt.date.fromisoformat(day)
    for p, m in generations(root, day, day):
        check(p, m)
        remove_committed(root, m)
    paths = [p for p in pending(root) if p.name.startswith(day + "-")]
    if not paths:
        return
    m = {"schema": 1, "tables": {}, "batches": {p.name: digest(p) for p in paths}}
    dest = root / (day + "-" + uuid.uuid4().hex)
    stage = root / ("." + dest.name)
    stage.mkdir()
    try:
        with connect() as db:
            for table in ingest(db, paths):
                file = stage / (table + ".parquet")
                raw = "raw_" + table
                db.execute(
                    f"copy (select * from {raw} order by ts) to ? (format parquet,compression zstd)",
                    [str(file)],
                )
                with file.open("rb") as f:
                    os.fsync(f.fileno())
                db.read_parquet(str(file)).create_view("verify", replace=True)
                if (
                    db.table(raw).types != db.table("verify").types
                    or db.table(raw).columns != db.table("verify").columns
                ):
                    raise ValueError("schema mismatch")
                count, lo, hi = db.execute(
                    f"select count(*),min(ts),max(ts) from {raw}"
                ).fetchone()
                if (
                    count != db.execute("select count(*) from verify").fetchone()[0]
                    or db.execute(
                        f"select * from {raw} except all select * from verify limit 1"
                    ).fetchone()
                ):
                    raise ValueError("content mismatch")
                m["tables"][table] = {
                    "rows": count,
                    "first": lo,
                    "last": hi,
                    "sha256": digest(file),
                }
        assert_manifest(m, day)
        with (stage / "manifest.json").open("x") as f:
            json.dump(m, f)
            f.flush()
            os.fsync(f.fileno())
        stage.rename(dest)
        if json.loads((dest / "manifest.json").read_text()) != m:
            raise ValueError("bad publication")
        check(dest, m)
        remove_committed(root, m)
        print(day, {k: v["rows"] for k, v in m["tables"].items()}, flush=True)
    finally:
        if stage.exists():
            discard(stage)


def discard(p):
    if p.is_symlink():
        raise ValueError("unsafe folder")
    for f in p.iterdir():
        if not f.is_symlink() and f.name in {
            "manifest.json",
            *(t + ".parquet" for t in TABLES),
        }:
            f.unlink()
    p.rmdir()


def nightly(root, today):
    guard(root)
    old = cutoff(today)
    for p in root.iterdir():
        if re.fullmatch(GEN, p.name) and p.name[:10] < old and not p.is_symlink():
            dt.date.fromisoformat(p.name[:10])
            expired = root / ("." + p.name)
            p.rename(expired)
            discard(expired)
        elif (
            p.name.startswith(".")
            and re.fullmatch(GEN, p.name[1:])
            and not p.is_symlink()
        ):
            discard(p)
    for p in pending(root):
        if p.name[:10] < old:
            dt.date.fromisoformat(p.name[:10])
            p.unlink()
    for p in (root / "inbox").glob("*.part"):
        if (
            not p.is_symlink()
            and re.fullmatch(RAW, p.name[:-5])
            and time.time() - p.stat().st_mtime > 86400
        ):
            p.unlink()
    failures = []
    for day in sorted(
        {p.name[:10] for p in pending(root) if p.name[:10] < today.isoformat()}
    ):
        try:
            convert(root, day)
        except Exception as exc:  # noqa: BLE001 - Continue independent days and fail the job with the bad date.
            print(day, type(exc).__name__, file=sys.stderr)
            failures.append(day)
    if failures:
        raise ValueError("failed conversion for " + ",".join(failures))
    # Audit the most recent full day and one rotating weekday of older generations.
    for folder, manifest in generations(root, old, today.isoformat()):
        age = (today - dt.date.fromisoformat(folder.name[:10])).days
        if age <= 1 or age % 28 == 0:
            check(folder, manifest)
    marker = root / ".converted"
    marker.write_text(str(time.time()))
    marker.replace(root / "converted")


def load(db, root, start, end):
    guard(root)
    files = {}
    seen = set()
    paths = [p for p in pending(root) if start <= p.name[:10] <= end]
    for path, m in generations(root, start, end):
        seen.update(m["batches"])
        for table in m["tables"]:
            files.setdefault(table, []).append(str(path / (table + ".parquet")))
    raw = ingest(db, [p for p in paths if p.name not in seen])
    tables = set(files) | set(raw)
    for t in tables:
        parts = []
        if t in files:
            db.read_parquet(files[t], union_by_name=True).create_view("disk_" + t)
            parts.append("select * from disk_" + t)
        if t in raw:
            parts.append("select * from raw_" + t)
        db.execute(
            f"create view {t} as select *,to_timestamp(ts) as observed_at from ("
            + " union all by name ".join(parts)
            + ")"
        )
    solar = root.parent / "power_sync_diagnostics/solar-forecast"
    solarfiles = [
        str(p)
        for p in solar.glob("solar-????-??-??.jsonl")
        if start <= p.stem[-10:] <= end
    ]
    if solarfiles:
        db.read_json(
            solarfiles, format="newline_delimited", union_by_name=True
        ).create_view("solar_observations")
    return tables


def health(root, installed=None):
    guard(root)
    now = time.time()
    if now - float((root / "converted").read_text()) > 28 * 3600:
        raise ValueError("nightly archive job overdue")
    if any(now - p.stat().st_mtime > 32 * 3600 for p in pending(root)):
        raise ValueError("conversion backlog")
    if not (root / "live").exists():
        # An installer restart is not part of the archive job.
        if installed and installed.is_file() and now - installed.stat().st_mtime > 3600:
            raise ValueError("observer installed but silent; check manual activation")
        return "storage ready; awaiting HA activation"
    if now - float((root / "live").read_text()) > 1200:
        raise ValueError("collector silent")
    for stream, limit in [("sample", 1200), ("prices", 1800), ("plan", 3600)]:
        file = root / ("last-" + stream)
        if not file.exists():
            if (root / "activated").exists() and now - (
                root / "activated"
            ).stat().st_mtime < 1200:
                continue
            raise ValueError(stream + " missing")
        if now - float(file.read_text()) > limit:
            raise ValueError(stream + " stale")
    return "collector and conversion healthy"


def views(db, tables):
    if "site_5m" in tables:
        cols = db.table("site_5m").columns
        expr = []
        for k in a.METERS:
            if k not in cols:
                continue
            valid = f"ts-lag(ts) over w between 270 and 330 and {k}>=lag({k}) over w"
            if k + "_at" in cols:
                valid += f" and ts-{k}_at<=600 and lag(ts-{k}_at) over w<=600"
            estimate = k + "_est_kwh" if k + "_est_kwh" in cols else "null"
            expr.extend(
                [
                    f"case when {valid} then {k}-lag({k}) over w else {estimate} end as {k}_kwh",
                    f"case when {valid} then 'meter' when {estimate} is not null then 'estimated' else 'missing' end as {k}_quality",
                ]
            )

        if expr:
            db.execute(
                "create view energy as select *, "
                + ",".join(expr)
                + " from site_5m window w as (order by ts)"
            )
    if "price_revisions" in tables:
        db.execute("""create macro prices_as_of(cutoff_ts) as table
    select * from price_revisions where ts<=cutoff_ts
    qualify row_number() over(partition by target,channel,source order by ts desc)=1""")
        db.execute(
            """create view actual as select * from price_revisions where (kind='ActualInterval' or (source='ha_amber' and estimate=0)) and price is not null and "end"-target=300 qualify row_number() over(partition by target,channel order by (kind='ActualInterval') desc,ts desc)=1"""
        )
        if "amber_forecasts" in tables:
            forecast = (
                "amber_forecasts"
                if "predicted" in db.table("amber_forecasts").columns
                else "(select *,null::double predicted from amber_forecasts)"
            )
            db.execute(f"""create view scored as
    select f.source,f.ts,f.target,f.channel,f.price,f.predicted,(f.target-f.ts)/60 as lead_minutes,
    case when count(distinct p.target)*300=f."end"-f.target then avg(p.price) end as actual_price
    from {forecast} f cross join lateral range(f.target::bigint,f."end"::bigint,300) x(t)
    left join actual p on p.channel=f.channel and p.target=x.t
    where f.ts<f.target group by f.source,f.ts,f.target,f.channel,f.price,f.predicted,f."end" """)
        if "site_5m" in tables and {"grid_in_kwh", "grid_out_kwh"} <= set(
            db.table("energy").columns
        ):
            db.execute(
                """create view costs as select e.*,b.price as buy,s.price as sell,e.grid_in_kwh*b.price-e.grid_out_kwh*s.price as net_aud from energy e left join actual b on b.target=round(e.ts/300)*300-300 and b.channel='general' left join actual s on s.target=round(e.ts/300)*300-300 and s.channel='feedIn'"""
            )


def report(db, tables, args):
    views(db, tables)
    reports = {
        "interval_cost": "select observed_at,grid_in_kwh,grid_out_kwh,buy,sell,net_aud from costs order by ts",
        "morning_heating": "select e.observed_at,w.outdoor_c,e.hvac,e.ac_kwh from energy e join weather_5m w using(ts) where hour(e.observed_at) between 4 and 10 order by ts",
        "forecast_vs_actual": "select source,channel,to_timestamp(ts) as observed,to_timestamp(target) as forecast_for,lead_minutes,price,predicted,actual_price from scored",
        "decision_at": "select d.observed_at,d.decision,d.version,d.soc as start_soc,s.* from decisions d join plan_slots s using(decision) where d.ts=(select max(ts) from decisions where ts<=?) order by s.target",
    }
    gap = """with days as (select d,epoch(d+interval 1 day)-epoch(d) as day_sec from generate_series(?::date::timestamptz,?::date::timestamptz,interval 1 day) t(d)) select d::date as day,day_sec/300 as expected,count(distinct round(ts/300)) as site_samples,expected-site_samples as missing from days left join site_5m on observed_at>=d and observed_at<d+interval 1 day group by 1,2 order by 1"""
    if "site_5m" in tables:
        coverage = db.execute(gap, [args.start, args.end]).fetchall()
        print("Missing site periods:", sum(x[3] for x in coverage), file=sys.stderr)
        if args.command == "coverage":
            return db.execute(gap, [args.start, args.end])
    else:
        print("No detailed site samples", file=sys.stderr)
    if args.command == "coverage":
        return db.execute(
            " union all ".join(
                f"select '{t}' as stream,count(*) as rows from {t}"
                for t in sorted(tables)
            )
            or "select 0 as streams"
        )
    if args.command == "sql":
        st = db.extract_statements(args.sql)
        if len(st) != 1 or st[0].type != duckdb.StatementType.SELECT:
            raise ValueError("single SELECT required")
        return db.execute(args.sql)
    return db.execute(
        reports[args.command],
        [a.epoch(args.at)] if args.command == "decision_at" else [],
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "convert",
            "coverage",
            "decision_at",
            "interval_cost",
            "forecast_vs_actual",
            "morning_heating",
            "sql",
            "verify",
        ],
    )
    parser.add_argument(
        "--root", type=Path, default=Path("/media/backup/power_sync_archive")
    )
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--at")
    parser.add_argument("--sql")
    args = parser.parse_args()
    root = args.root
    today = dt.datetime.now(a.ZONE).date()
    guard(root)
    if args.command == "convert":
        import fcntl

        if not root.parent.is_mount() or root.name != "power_sync_archive":
            raise ValueError("NAS mount required")
        with (Path.home() / "powersync-archive" / "conversion.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            nightly(root, today)
        return
    args.start = args.start or today.isoformat()
    args.end = args.end or args.start
    if args.command == "verify":
        for p, m in generations(root, args.start, args.end):
            check(p, m)
            print(p.name, {k: v["rows"] for k, v in m["tables"].items()})
        return
    with connect() as db:
        tables = load(db, root, args.start, args.end)
        cur = report(db, tables, args)
        writer = csv.writer(sys.stdout)
        writer.writerow([v[0] for v in cur.description])
        while rows := cur.fetchmany(2000):
            writer.writerows(rows)


if __name__ == "__main__":
    main()
