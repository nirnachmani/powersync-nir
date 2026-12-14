import sys
import threading
import time
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "custom_components/power_sync"))
import research_archive as a


def test_private_mapping_loaded_off_loop_and_retried(tmp_path, monkeypatch):
    import json

    root = tmp_path / "power_sync_archive"
    root.mkdir()
    (root / "archive.id").write_text(a.MARK)
    monkeypatch.setattr(a, "MOUNT", tmp_path)
    monkeypatch.setattr(a.os.path, "ismount", lambda path: path == tmp_path)
    obs = a.Writer()
    obs.offer("configure")
    obs.tasks.join()
    assert obs.site_map is None and obs.errors == 1
    mapping = {k: "sensor.test_" + k for k in a.SITE_KEYS}
    mapping["hvac"] = "climate.test"
    mapping["export_limit"] = "number.test"
    path = root / "site.json"
    for bad in [
        dict(mapping, extra="sensor.leak"),
        dict(mapping, ac="input_text.test"),
        {},
    ]:
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            a.site_map(root)
    path.write_text(json.dumps(mapping))
    obs.offer("configure")
    obs.tasks.join()
    assert obs.site_map == mapping and obs.errors == 1
    assert not (root / "activated").exists()


def test_sign_and_provenance():
    row = a.prices(
        [
            {
                "channelType": "feedIn",
                "type": "ForecastInterval",
                "duration": 5,
                "endTime": "2026-12-12T00:05:00Z",
                "advancedPrice": {"predicted": -45},
                "perKwh": -12,
            }
        ],
        10,
        "native",
    )[0]
    assert (
        row["predicted"] == 0.45
        and row["price"] == 0.12
        and row["end"] - row["target"] == 300
    )
    assert row["ts"] == 10 and row["source"] == "native"


def test_commit_alignment():
    stamp = {"$datetime": "2026-12-12T00:00:00Z"}
    inputs = {
        "schedule_timestamps": [stamp],
        "export_prices": [0.7],
        "load_forecast": [3],
    }
    cycle = {
        "outcome": "committed",
        "attempts": [{"inputs": inputs}],
        "stages": [
            {"stage": "committed", "schedule": [{"timestamp": stamp, "action": "hold"}]}
        ],
    }
    event = {
        "capture": {"cycles": [cycle]},
        "timestamp_utc": "2026-12-12T00:00:00Z",
        "trace_id": "aa",
    }
    out = a.plan(event)
    assert (
        out["plan_slots"][0]["sell"] == 0.7 and out["decisions"][0]["decision"] == "aa"
    )
    cycle["outcome"] = "aborted"
    assert not a.plan(event)


def test_bad_meter_values():
    assert a.num("unavailable") is None and a.num("nan") is None
    assert a.num("-2.4") == -2.4


def test_observer_survives_stuck_disk(tmp_path, monkeypatch):
    started = threading.Event()
    resume = threading.Event()

    def blocked(*args):
        started.set()
        resume.wait(3)

    monkeypatch.setattr(a, "write", blocked)
    obs = a.Writer()
    obs.offer("sample", {}, None, None)
    assert started.wait(1)
    before = time.monotonic()
    for _ in range(100):
        obs.offer("sample", {}, None, None)
    assert time.monotonic() - before < 0.2 and obs.drops > 0
    resume.set()
    obs.tasks.join()


def test_no_mount_no_spool(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MOUNT", tmp_path)
    with pytest.raises(OSError):
        a.write(1, {})
    assert not list(tmp_path.iterdir())


def test_alignment_only_by_timestamp():
    from datetime import datetime
    from types import SimpleNamespace as NS

    ts = datetime.fromisoformat("2026-12-12T00:05:00+00:00")
    est = NS(
        _archive_load=(ts, 5, (412,)), _archive_weather=(ts.timestamp(), [(ts, 25)])
    )
    opt = NS(
        _load_estimator=est,
        _archive_prices=([ts], [0.3], [0.2], [0.1], ts),
        _last_amber_forecast_confidence={"used": True},
    )
    rec = NS()
    a.attach(rec, opt)
    assert rec.archive_context["raw_sell"] == (0.2,)
    assert rec.archive_context["original_load_w"] == (412,)


def test_energy_estimate_needs_coverage_and_does_not_bridge_outages():
    sampler = a.Integrator()
    for ts in range(0, 301, 30):
        result = sampler.add(
            ts, {"ac_kw": ("1200", "W", ts), "battery_kw": ("-2", "kW", ts)}
        )
    assert result["ac_est_kwh"] == pytest.approx(0.1)
    assert result["discharge_est_kwh"] == pytest.approx(1 / 6)
    assert not sampler.add(900, {"ac_kw": ("1200", "W", 900)})
    assert not sampler.add(1200, {"ac_kw": ("1200", "W", 1200)})


def test_snapshot_never_replaces_missing_meter_with_zero():
    row = a.site(
        1, {"ac": ("unavailable", "Wh", 1), "charge": ("2", "MWh", 1)}, "live"
    )["site_5m"][0]
    assert row["ac"] is None and row["charge"] == 2000


def test_supplementary_current_time_is_not_previous_rest_request():
    row = dict(channelType="general", type="CurrentInterval", duration=5,
               endTime="2026-12-12T00:05:00Z", perKwh=32)
    observed = "2026-12-12T00:00:32Z"
    rows = a.prices([row, dict(row, channelType="feedIn", _observed_at=observed)], 10, "current", 4)
    assert [r["received"] for r in rows] == [4, a.epoch(observed)]
