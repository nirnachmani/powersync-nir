"""Local-day EV energy from the existing shared session history."""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from test_shared_loadpoint_binding import COMPONENT_ROOT, PROFILE_A_ID, PROFILE_B_ID, _load_session_manager


@pytest.fixture
def session_module(monkeypatch):
    module = _load_session_manager()
    monkeypatch.setattr(module, "dt_util", SimpleNamespace(
        now=lambda: datetime.fromisoformat("2026-12-01T12:00:00+10:30"),
        DEFAULT_TIME_ZONE=ZoneInfo("Australia/Adelaide"),
    ))
    return module


def test_session_history_and_active_shared_loadpoint_are_counted_once(session_module, tmp_path):
    module = session_module
    completed = module.ChargingSession(
        id="outgoing", vehicle_id=PROFILE_A_ID, loadpoint_id="generic_ev",
        start_time="2026-11-30T22:00:00+10:30", end_time="2026-12-01T02:00:00+10:30",
        completed=True, total_energy_kwh=8.0, solar_energy_kwh=2.0, grid_energy_kwh=6.0,
        segments=[module.ChargingSegment(
            start_time="2026-11-30T22:00:00+10:30", end_time="2026-12-01T02:00:00+10:30",
            energy_kwh=8.0, solar_power_kwh=2.0, grid_power_kwh=6.0,
        )],
    )
    legacy = module.ChargingSession(
        id="legacy", vehicle_id=PROFILE_A_ID, total_energy_kwh=4.0, completed=True,
        start_time="2026-11-30T12:30:00Z", end_time="2026-11-30T14:30:00Z",
    )
    excluded = module.ChargingSession(
        id="pending", vehicle_id=PROFILE_B_ID, total_energy_kwh=25.0, pending=True, completed=True,
        start_time="2026-12-01T06:00:00+10:30", end_time="2026-12-01T07:00:00+10:30",
    )
    async def job(fn):
        return fn()

    async def run():
        path = tmp_path / "sessions.json"
        manager = module.ChargingSessionManager(SimpleNamespace(async_add_executor_job=job), path)
        await manager._load_sessions()
        manager._sessions_cache.extend([completed, completed, legacy, excluded])
        active = await manager.start_session(PROFILE_B_ID, "solar_surplus", loadpoint_id="generic_ev")
        active.total_energy_kwh = 1.75
        active._current_segment_readings = [
            {"timestamp": "2026-12-01T10:00:00+10:30", "energy_kwh": 1.25, "solar_kwh": 1.25},
            {"timestamp": "2026-12-01T11:00:00+10:30", "energy_kwh": 0.5},
        ]
        before = active.to_dict()
        assert await manager.get_energy_today() == {
            "energy_kwh": 7.75, "solar_energy_kwh": 2.25, "grid_energy_kwh": 3.0,
            "sessions": 3, "since": "2026-12-01T00:00:00+10:30",
        }
        assert manager.active_sessions == {"generic_ev": active}
        assert active.to_dict() == before and not path.exists()

    asyncio.run(run())


def test_repeated_dst_hour_uses_elapsed_time_and_counts_active_readings(session_module):
    tz = ZoneInfo("Australia/Adelaide")
    start = datetime(2026, 4, 5, 0, tzinfo=tz)
    end = datetime(2026, 4, 5, 2, 30, tzinfo=tz, fold=1)
    session = session_module.ChargingSession(
        id="session", vehicle_id=PROFILE_A_ID,
        start_time="2026-04-05T02:30:00+10:30", end_time="2026-04-05T03:30:00+09:30",
        total_energy_kwh=4.0,
        _current_segment_readings=[
            {"timestamp": "2026-04-05T02:50:00+10:30", "energy_kwh": 0.5},
            {"timestamp": "2026-04-05T02:50:00+09:30", "energy_kwh": 1.5},
        ],
    )
    # The first reading is within the day, the second is still in the future.
    # Two unsegmented kWh span two elapsed hours; one hour is in scope.
    assert session_module.energy_in_window([session], start, end)["energy_kwh"] == 1.5


def test_unreadable_history_is_not_reported_as_zero(session_module, tmp_path):
    async def job(fn):
        return fn()

    path = tmp_path / "sessions.json"
    path.write_text("unreadable history")
    manager = session_module.ChargingSessionManager(SimpleNamespace(async_add_executor_job=job), path)
    assert asyncio.run(manager.get_energy_today()) is None
    assert path.read_text() == "unreadable history"


def test_today_sensor_uses_current_entry_history_and_cancels_refresh():
    tree = ast.parse((COMPONENT_ROOT / "sensor.py").read_text())
    definition = next(node for node in tree.body
                      if isinstance(node, ast.ClassDef) and node.name == "EVEnergyTodaySensor")
    polls, writes = [], []

    class Sensor:
        native_value: float | None

        async def async_added_to_hass(self):
            pass

        async def async_will_remove_from_hass(self):
            pass

        def async_write_ha_state(self):
            writes.append(self.native_value)

    def track(_hass, callback, interval):
        assert interval == timedelta(minutes=1)
        polls.append(callback)
        return lambda: polls.remove(callback)

    ns = {
        "SensorEntity": Sensor, "ConfigEntry": object, "DOMAIN": "power_sync",
        "SENSOR_TYPE_EV_ENERGY_TODAY": "ev_energy_today",
        "UnitOfEnergy": SimpleNamespace(KILO_WATT_HOUR="kWh"),
        "SensorDeviceClass": SimpleNamespace(ENERGY="energy"),
        "SensorStateClass": SimpleNamespace(TOTAL="total"),
        "async_track_time_interval": track, "datetime": datetime, "timedelta": timedelta,
    }
    exec(compile(ast.Module(body=[definition], type_ignores=[]), "sensor.py", "exec"), ns)
    sensor = ns["EVEnergyTodaySensor"](SimpleNamespace(entry_id="site"))

    async def summary():
        return {"energy_kwh": 0.0, "sessions": 0, "since": "2026-12-01T00:00:00+10:30"}

    entry_data = {"session_manager": SimpleNamespace(get_energy_today=summary)}
    sensor.hass = SimpleNamespace(data={"power_sync": {"site": entry_data, "other": dict(entry_data)}})

    async def run():
        await sensor.async_added_to_hass()
        assert sensor.available and sensor.native_value == 0.0
        assert sensor.last_reset.isoformat() == "2026-12-01T00:00:00+10:30"
        assert sensor._attr_unique_id == "site_ev_energy_today"
        entry_data.clear()
        await polls[0]()
        assert not sensor.available and sensor.native_value is None
        pending_refresh = polls[0]
        await sensor.async_will_remove_from_hass()
        await pending_refresh()
        assert not polls and writes == [0.0, None]

    asyncio.run(run())
