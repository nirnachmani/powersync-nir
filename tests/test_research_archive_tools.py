import datetime as dt
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("duckdb")
spec = importlib.util.spec_from_file_location(
    "warehouse",
    Path(__file__).resolve().parents[1] / "scripts/private-fork/archive_warehouse.py",
)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def setup(tmp_path):
    (tmp_path / "archive.id").write_text(w.a.MARK)
    (tmp_path / "inbox").mkdir()
    t = dt.datetime(2026, 12, 12, tzinfo=w.a.ZONE).timestamp()
    return w.a.batch(
        tmp_path, t, {"site_5m": [{"ts": t, "grid_in": 3, "source": "test"}]}
    )


def test_publish_crash_and_late(tmp_path, monkeypatch):
    p = setup(tmp_path)
    day = p.name[:10]
    db = w.connect()
    w.load(db, tmp_path, day, day)
    assert db.execute("select grid_in from site_5m").fetchone() == (3,)
    with monkeypatch.context() as m:
        m.setattr(w, "check", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            w.convert(tmp_path, day)
    assert p.exists()
    w.convert(tmp_path, day)
    assert not p.exists()
    w.convert(tmp_path, day)
    db = w.connect()
    w.load(db, tmp_path, day, day)
    assert db.execute("select count(*) from site_5m").fetchone() == (1,)
    assert w.cutoff(dt.date(2024, 2, 29)) == "2022-02-28"


def test_bad_batch(tmp_path):
    p = setup(tmp_path)
    p.write_bytes(b"bad")
    with pytest.raises(OSError):
        w.convert(tmp_path, p.name[:10])
    assert p.exists()


def test_health_and_expiry(tmp_path):
    raw = setup(tmp_path)
    w.convert(tmp_path, raw.name[:10])
    (tmp_path / "unrelated").touch()
    w.nightly(tmp_path, dt.date(2028, 12, 12))
    assert len(list(w.generations(tmp_path, "", "z"))) == 1
    w.nightly(tmp_path, dt.date(2028, 12, 13))
    assert not list(w.generations(tmp_path, "", "z"))
    assert (tmp_path / "unrelated").exists()
    assert "awaiting" in w.health(tmp_path)
    (tmp_path / "live").write_text("1")
    with pytest.raises(ValueError):
        w.health(tmp_path)


def test_meter_gaps_and_resets():
    db = w.connect()
    db.execute(
        "create table site_5m as select * from (values (0,1),(300,2),(900,5),(1200,1)) as t(ts,grid_in)"
    )
    w.views(db, {"site_5m"})
    assert db.execute("select grid_in_kwh from energy order by ts").fetchall() == [
        (None,),
        (1,),
        (None,),
        (None,),
    ]


def test_live_writer_to_forecast_report(tmp_path, monkeypatch):
    root = tmp_path / "power_sync_archive"
    root.mkdir()
    setup(root)
    monkeypatch.setattr(w.a, "MOUNT", tmp_path)
    monkeypatch.setattr(w.a.os.path, "ismount", lambda path: path == tmp_path)
    obs = w.a.Writer()
    now = dt.datetime.now(dt.UTC)
    target = int(now.timestamp() // 300) * 300 + 300
    stamp = dt.datetime.fromtimestamp(target + 300, dt.UTC).isoformat()
    e = {
        "channelType": "feedIn",
        "endTime": stamp,
        "perKwh": -30,
        "duration": 5,
        "advancedPrice": {"predicted": -50},
        "type": "ForecastInterval",
    }
    obs.offer(
        "prices",
        [("native_5m", now, [e, dict(e, type="ActualInterval", perKwh=-10)])],
        "predicted",
    )
    obs.offer("sample", {"grid_in": ("1", "MWh", now.timestamp())}, None, None)
    obs.tasks.join()
    assert obs.errors == 0
    day = now.astimezone(w.a.ZONE).date().isoformat()
    for raw in (True, False):
        if not raw:
            w.convert(root, day)
        db = w.connect()
        tables = w.load(db, root, day, day)
        w.views(db, tables)
        assert db.execute("select predicted,actual_price from scored").fetchone() == (
            0.5,
            0.1,
        )
        assert db.execute("select max(grid_in) from site_5m").fetchone() == (1000,)
        assert db.execute("select count(*) from prices_as_of(0)").fetchone() == (0,)
        assert db.execute("select count(*) from health").fetchone() == (2,)


def test_corrupt_parquet_keeps_new_source(tmp_path):
    p = setup(tmp_path)
    day = p.name[:10]
    w.convert(tmp_path, day)
    f = next(tmp_path.glob("*/site_5m.parquet"))
    f.write_bytes(b"bad")
    r = w.a.batch(
        tmp_path,
        dt.datetime(2026, 12, 12, tzinfo=w.a.ZONE).timestamp(),
        {"site_5m": [{"ts": 3, "source": "late"}]},
    )
    with pytest.raises(ValueError):
        w.convert(tmp_path, day)
    assert r.exists()


def test_kuma_reports_failure_and_limits_repair(monkeypatch, tmp_path):
    from io import BytesIO

    monkeypatch.syspath_prepend(str(Path(w.__file__).parent))
    import archive_monitor as monitor

    monkeypatch.setattr(monitor, "HOME", tmp_path)
    (tmp_path / "push").write_text("test")
    state = ["powersync-archive.service failed"]

    def status():
        if state:
            raise ValueError(state[0])
        return "ready"

    attempts = []
    messages = []

    def push(url, timeout):
        messages.append(url)
        return BytesIO(b'{"ok":true}')

    monkeypatch.setattr(monitor, "status", status)
    monkeypatch.setattr(monitor.urllib.request, "urlopen", push)
    monkeypatch.setattr(
        monitor.subprocess, "run", lambda argv, **kw: attempts.append(argv)
    )
    monitor.main()
    monitor.main()
    state.clear()
    monitor.main()
    assert len(attempts) == 1 and attempts[0][-2:] == [
        "powersync-archive.timer",
        "powersync-archive.service",
    ]
    assert ["status=down" in item for item in messages] == [True, True, False]
    assert "status=up" in messages[-1]


def test_adelaide_daylight_saving_coverage(tmp_path):
    from types import SimpleNamespace

    setup(tmp_path)
    for day, n in [("2026-04-05", 300), ("2026-10-04", 276)]:
        db = w.connect()
        w.load(db, tmp_path, "2026-12-12", "2026-12-12")
        result = w.report(
            db, {"site_5m"}, SimpleNamespace(start=day, end=day, command="coverage")
        ).fetchone()
        assert result[1:] == (n, 0, n)
