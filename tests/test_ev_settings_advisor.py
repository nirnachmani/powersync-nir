"""Trip suggestions use observed local history, never charger commands."""
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType
from zoneinfo import ZoneInfo

import pytest


@pytest.fixture
def advice_modules(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
    for name, path in (("_ps_advisor", root), ("_ps_advisor.optimization", root / "optimization"),
                       ("_ps_advisor.automations", root / "automations")):
        package = ModuleType(name)
        package.__path__ = [str(path)]
        monkeypatch.setitem(sys.modules, name, package)
    # Import under a private namespace; do not install stub HA modules.
    names = ("_ps_advisor.automations.ev_settings_advisor", "_ps_advisor.optimization.ev_history")
    try:
        yield tuple(import_module(name) for name in names)
    finally:
        for name in names:
            sys.modules.pop(name, None)


def test_same_vehicle_history_suggests_local_departure_and_daily_soc(advice_modules):
    advisor, history = advice_modules
    start = datetime(2026, 11, 2, 7, 0, tzinfo=ZoneInfo("Australia/Adelaide"))
    points = []
    for offset in (0, 1, 2, 7, 8, 14):
        day = start + timedelta(days=offset)
        for minute, soc, home in ((0, 80, True), (25, 75, False), (75, 63, False), (125, 60, True)):
            points.append(history.EVHistoryPoint((day + timedelta(minutes=minute)).astimezone(timezone.utc), soc, home))
    settings = {"departure_times": {"0": "08:00"}, "target_soc": 80, "limit_grid_import": True,
                "stop_at_battery_floor": True, "consume_battery_level": 30}
    advice = advisor.suggest_settings(points, settings, now=start + timedelta(days=17),
                                      car_capacity_kwh=60, home_battery_capacity_kwh=20)
    assert [(row["kind"], row["suggested"]) for row in advice["suggestions"]] == [
        ("departure_time", "07:15"), ("target_soc", 35),
    ]
    assert advice["conflicts"] == []
    assert advisor.settings_patch(settings, advice, ["departure_time", "target_soc"]) == {
        "departure_times": {"0": "07:15"}, "target_soc": 35,
    }
    assert settings["target_soc"] == 80


def test_sparse_history_does_not_remove_departures(advice_modules):
    advisor, history = advice_modules
    start = datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc)
    settings = {"departure_times": {"0": "08:00", "1": "09:00"}, "target_soc": 80}
    sparse = [history.EVHistoryPoint(start + timedelta(weeks=week), 80, True) for week in range(3)]
    now = start + timedelta(weeks=3)
    assert advisor.suggest_settings(sparse, settings, now=now)["suggestions"] == []
    measured = [history.EVHistoryPoint(start + timedelta(weeks=week, hours=hour), 80, True)
                for week in range(3) for hour in range(25)]
    advice = advisor.suggest_settings(measured, settings, now=now)
    assert advisor.settings_patch(settings, advice, ["remove_departure"]) == {"departure_times": {"1": "09:00"}}


@pytest.mark.parametrize("away_soc,home", [(86, False), (None, False), (64, None)])
def test_offsite_charging_and_missing_trip_evidence_cannot_teach_target(advice_modules, away_soc, home):
    advisor, history = advice_modules
    start = datetime(2026, 11, 2, 7, 0, tzinfo=timezone.utc)
    points = [history.EVHistoryPoint(start + timedelta(days=day, hours=hour), soc, presence)
              for day in range(10) for hour, soc, presence in
              ((0, 75, True), (1, 70, False), (2, away_soc, home), (3, 62, True))]
    settings = {"departure_times": {"0": "08:00"}, "target_soc": 90, "limit_grid_import": True,
                "stop_at_battery_floor": True, "consume_battery_level": 30}
    advice = advisor.suggest_settings(points, settings, now=start + timedelta(days=10),
                                      car_capacity_kwh=60, home_battery_capacity_kwh=15)
    assert all(row["kind"] != "target_soc" for row in advice["suggestions"])
    assert advisor.settings_patch(settings, advice, ["target_soc", "allow_grid_after_floor"]) == {}
    if home is False:
        assert advice["conflicts"][0]["auto_applicable"] is False
