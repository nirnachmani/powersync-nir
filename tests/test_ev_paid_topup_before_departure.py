"""Equal-price paid remainders wait only for a fixed Smart departure."""

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from test_ev_price_level_ownership import VIN, _FakeConfigEntry, _FakeHass, ev_planner


START = datetime(2026, 12, 19, 7, tzinfo=ZoneInfo("Australia/Adelaide"))


def _planner(monkeypatch, now):
    clock = [now]
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: clock[0])
    monkeypatch.setattr(ev_planner.dt_util, "as_local", lambda value: value.astimezone(now.tzinfo), raising=False)
    planner = ev_planner.ChargingPlanner(_FakeHass(), _FakeConfigEntry())
    monkeypatch.setattr(planner, "_get_grid_capacity_kw", lambda: 5.0)
    return planner, clock


def _prices(start, costs):
    return [ev_planner.PriceForecast(
        hour=(start.astimezone(timezone.utc) + timedelta(hours=i)).isoformat(),
        import_cents=cost, export_cents=0.0, period="offpeak",
    ) for i, cost in enumerate(costs)]


def _plan(planner, prices, deadline, energy, *, solar=()):
    return asyncio.run(planner._plan_cost_optimized(
        vehicle_id=VIN, current_soc=44, target_soc=80, target_time=deadline,
        energy_needed_kwh=energy, charger_power_kw=3.68, surplus_forecast=solar,
        price_forecast=prices, max_grid_price_cents=35.0,
    ))


def test_paid_remainder_moves_after_free_windows_before_fixed_departure(monkeypatch):
    planner, clock = _planner(monkeypatch, START)
    costs = [0.0 if 10 <= (START + timedelta(hours=i)).hour < 14 else 31.0 for i in range(48)]
    deadline = START + timedelta(hours=46)
    plan = _plan(planner, _prices(START, costs), deadline, 32.0)
    paid = [window for window in plan.windows if window.price_cents_kwh > 0]
    assert sum(window.estimated_energy_kwh for window in paid) == pytest.approx(2.56)
    assert plan.estimated_grid_kwh == pytest.approx(32.0)
    assert plan.estimated_cost_cents == pytest.approx(79.36)
    assert plan.can_meet_target
    assert not asyncio.run(planner.should_charge_now(VIN, plan, 0.0, 31.0, 50.0))[0]
    clock[0] = START + timedelta(hours=3)
    assert asyncio.run(planner.should_charge_now(VIN, plan, 0.0, 0.0, 50.0))[0]
    assert [ev_planner._forecast_instant(window.start_time) for window in paid] == [deadline - timedelta(hours=1)]
    assert ev_planner._forecast_instant(paid[0].end_time) <= deadline
    clock[0] = deadline - timedelta(hours=1)
    assert asyncio.run(planner.should_charge_now(VIN, plan, 0.0, 31.0, 50.0))[0]


@pytest.mark.parametrize("costs, deadline_hours, expected_hour", [
    ([31.0, 31.0], None, 0),   # No fixed deadline: no sliding postponement.
    ([0.0, 0.0], 2, 0),       # Equal free/negative grid still runs early.
    ([-1.0, -1.0], 2, 0),
    ([31.0, 32.0], 2, 0),     # A real price difference still wins.
    ([31.0, 36.0], 2, 0),     # A later slot above the cap cannot defer charge.
    ([31.0, 31.0], 2, 1),
])
def test_paid_departure_preference_is_only_an_equal_price_tiebreak(monkeypatch, costs, deadline_hours, expected_hour):
    planner, _ = _planner(monkeypatch, START)
    deadline = START + timedelta(hours=deadline_hours) if deadline_hours is not None else None
    plan = _plan(planner, _prices(START, costs), deadline, 1.0)
    assert [ev_planner._forecast_instant(window.start_time) for window in plan.windows] == [
        START + timedelta(hours=expected_hour),
    ]


def test_paid_deadline_tiebreak_compares_actual_instants_at_dst_fold(monkeypatch):
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 4, 5, 2, tzinfo=zone)
    planner, _ = _planner(monkeypatch, now)
    plan = _plan(planner, _prices(now, [31.0, 31.0]), datetime(2026, 4, 5, 3, tzinfo=zone), 1.0)
    assert [window.start_time for window in plan.windows] == ["2026-04-05T02:00:00+09:30"]


def test_fixed_departure_prefers_eligible_solar_at_equal_cost(monkeypatch):
    planner, _ = _planner(monkeypatch, START)
    prices = _prices(START, [10.0, 10.0])
    prices[1].export_cents = 10.0
    solar = [ev_planner.SurplusForecast(hour=prices[1].hour, solar_kw=2.0, load_kw=0.0,
                                        surplus_kw=2.0, confidence=0.9)]
    plan = _plan(planner, prices, START + timedelta(hours=2), 2.0, solar=solar)
    assert plan.estimated_solar_kwh == pytest.approx(2.0)
    assert plan.estimated_grid_kwh == 0.0
    assert plan.can_meet_target
