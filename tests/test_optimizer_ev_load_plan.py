"""Tests for EV demand modeled inside the LP battery optimizer.

The home-load forecast excludes EV charging, so before this the optimizer
planned battery charge windows against the full site import limit while the
car quietly consumed part of it. These cover the EV decision variable, the
soft delivery constraint, and the greedy fallback's known-load treatment.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
MODULE_PATH = ROOT / "optimization" / "ev_load_plan.py"
SPEC = importlib.util.spec_from_file_location("ev_load_plan", MODULE_PATH)
ev_load_plan = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
# dataclass() resolves annotations through sys.modules, so register first.
sys.modules["ev_load_plan"] = ev_load_plan
SPEC.loader.exec_module(ev_load_plan)

EVChargePlan = ev_load_plan.EVChargePlan


@pytest.mark.parametrize('shape', ['linear', 'logarithmic'])
def test_declining_opportunistic_value_uses_independent_cutoff_values(shape):
    curve = ev_load_plan.EVOpportunisticValue(
        shape=shape, below_cutoff_cents=100, cutoff_soc_percent=50,
        decline_start_cents=35, full_soc_cents=20,
    )
    bands = curve.bands(capacity_kwh=80, starting_soc_percent=45, target_soc_percent=53)
    assert curve.cents_per_ac_kwh(49.99) == 100
    assert curve.cents_per_ac_kwh(50) == 35
    assert curve.cents_per_ac_kwh(100) == 20
    assert bands[0] == pytest.approx((4.0, 1.0))
    assert bands[1][1] < 0.35
    assert sum(size for size, _ in bands) == pytest.approx(6.4)
    assert curve.bands(capacity_kwh=80, starting_soc_percent=53, target_soc_percent=53) == ()


def _plan(**overrides):
    kwargs = {
        "vehicle_id": "car",
        "max_power_kw": (7.0,) * 8,
        "energy_needed_kwh": 21.0,
        "charge_efficiency": 1.0,
        "min_power_kw": 1.4,
    }
    kwargs.update(overrides)
    return EVChargePlan(**kwargs)


# ---------------------------------------------------------------------------
# Plan normalization
# ---------------------------------------------------------------------------


def test_current_opportunity_attaches_without_replacing_future_deadline():
    future = _plan(vehicle_id='car', max_power_kw=(0.0, 7.0, 7.0), energy_needed_kwh=5)
    plans = ev_load_plan.add_current_opportunity(
        [future], vehicle_id='car', n_slots=3, power_kw=4, min_power_kw=2.0,
        allow_grid=False, allow_battery=False)
    assert len(plans) == 1
    assert plans[0].min_power_kw == 1.4
    assert plans[0].opportunity_min_power_kw == 2.0
    assert plans[0].max_power_kw == (0.0, 7.0, 7.0)
    assert plans[0].energy_needed_kwh == 5
    assert plans[0].opportunity_power_kw == 4
    assert plans[0].allow_grid[0] is False
    assert plans[0].allow_battery[0] is False


def test_opportunity_keeps_its_own_battery_policy_separate_from_future_smart():
    future = _plan(vehicle_id='car', max_power_kw=(0., 7.), energy_needed_kwh=5,
                   battery_floor_soc=(0.8, 0.8), preserve_home_battery=(True, True))
    plans = ev_load_plan.add_current_opportunity(
        [future], vehicle_id='car', n_slots=2, power_kw=4, min_power_kw=1.4,
        allow_grid=True, allow_battery=False, battery_floor_soc=0.25,
        preserve_home_battery=False)
    assert plans[0].battery_floor_soc == (0.25, 0.8)
    assert plans[0].preserve_home_battery == (False, True)


def test_current_smart_window_keeps_priority_and_its_source_permissions():
    smart = _plan(vehicle_id='car', max_power_kw=(7.0, 0.0),
                  allow_grid=(True, False), energy_needed_kwh=5)
    result = ev_load_plan.add_current_opportunity(
        [smart], vehicle_id='car', n_slots=2, power_kw=4, min_power_kw=1.4,
        allow_grid=False, allow_battery=False)
    assert result == [smart]


def test_current_opportunity_never_adds_duplicate_selected_car():
    first, second = _plan(vehicle_id='car'), _plan(vehicle_id='car')
    result = ev_load_plan.add_current_opportunity(
        [first, second], vehicle_id='car', n_slots=8, power_kw=4,
        min_power_kw=1.4, allow_grid=True, allow_battery=False)
    assert result == [first, second]


def test_subminimum_current_opportunity_does_not_create_ev_plan():
    assert ev_load_plan.add_current_opportunity(
        [], vehicle_id='car', n_slots=3, power_kw=1, min_power_kw=1.4,
        allow_grid=False, allow_battery=False) == []


def test_current_opportunity_creates_vehicle_when_smart_target_met():
    plans = ev_load_plan.add_current_opportunity(
        [], vehicle_id='car', n_slots=3, power_kw=4, min_power_kw=1.4,
        allow_grid=True, allow_battery=False)
    assert len(plans) == 1
    assert plans[0].energy_needed_kwh == 0
    assert plans[0].opportunity_power_kw == 4
    assert plans[0].max_power_kw == (0.0,) * 3


def test_plan_is_padded_to_the_solve_horizon():
    normalized = ev_load_plan.normalize_ev_charge_plan(_plan(), 12)

    assert len(normalized.max_power_kw) == 12
    assert normalized.max_power_kw[8:] == (0.0, 0.0, 0.0, 0.0)


def test_plan_is_truncated_to_the_solve_horizon():
    normalized = ev_load_plan.normalize_ev_charge_plan(_plan(), 4)

    assert len(normalized.max_power_kw) == 4
    assert normalized.deadline_index == 3


def test_plan_outside_the_horizon_disappears():
    plan = _plan(max_power_kw=(0.0,) * 8)

    assert ev_load_plan.normalize_ev_charge_plan(plan, 8) is None


def test_plan_with_no_energy_need_disappears():
    assert ev_load_plan.normalize_ev_charge_plan(_plan(energy_needed_kwh=0.0), 8) is None


def test_absent_plan_stays_absent():
    assert ev_load_plan.normalize_ev_charge_plan(None, 8) is None


def test_implausible_efficiency_falls_back_to_the_default():
    normalized = ev_load_plan.normalize_ev_charge_plan(
        _plan(charge_efficiency=0.0), 8
    )

    assert normalized.charge_efficiency == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# Combining vehicles
# ---------------------------------------------------------------------------


def test_two_vehicles_combine_into_one_site_demand():
    combined = ev_load_plan.combine_ev_charge_plans(
        [
            _plan(vehicle_id="a", max_power_kw=(7.0,) * 8, energy_needed_kwh=21.0),
            _plan(vehicle_id="b", max_power_kw=(3.0,) * 8, energy_needed_kwh=9.0),
        ],
        8,
    )

    assert combined.max_power_kw[0] == pytest.approx(10.0)
    assert combined.energy_needed_kwh == pytest.approx(30.0)


def test_combining_nothing_returns_nothing():
    assert ev_load_plan.combine_ev_charge_plans([None, None], 8) is None


def test_a_single_vehicle_is_not_relabeled():
    combined = ev_load_plan.combine_ev_charge_plans([_plan(vehicle_id="a")], 8)

    assert combined.vehicle_id == "a"


# ---------------------------------------------------------------------------
# Period bounds and the greedy profile
# ---------------------------------------------------------------------------


def test_period_bounds_average_the_slots_they_cover():
    plan = _plan(max_power_kw=(7.0, 7.0, 0.0, 0.0, 7.0, 7.0, 7.0, 7.0))

    bounds = ev_load_plan.ev_charge_bounds_kw(plan, [(0, 4), (4, 8)])

    # A period that is only half available carries half the power, so its
    # energy budget over the period matches the slots it stands for.
    assert bounds == [pytest.approx(3.5), pytest.approx(7.0)]


def test_greedy_profile_charges_as_soon_as_the_window_allows():
    profile = ev_load_plan.expected_ev_load_kw(_plan(), 8, 1.0)

    assert profile[:3] == [pytest.approx(7.0)] * 3
    assert profile[3:] == [pytest.approx(0.0)] * 5


def test_greedy_profile_skips_unavailable_slots():
    plan = _plan(max_power_kw=(0.0, 0.0, 7.0, 7.0, 7.0, 7.0, 7.0, 7.0))

    profile = ev_load_plan.expected_ev_load_kw(plan, 8, 1.0)

    assert profile[:2] == [pytest.approx(0.0)] * 2
    assert profile[2:5] == [pytest.approx(7.0)] * 3


def test_greedy_profile_respects_charge_efficiency():
    plan = _plan(energy_needed_kwh=6.3, charge_efficiency=0.9)

    profile = ev_load_plan.expected_ev_load_kw(plan, 8, 1.0)

    # 7 kW for one hour at 90% lands 6.3 kWh, so one slot is enough.
    assert profile[0] == pytest.approx(7.0)
    assert profile[1] == pytest.approx(0.0)


def test_greedy_profile_is_empty_without_a_plan():
    assert ev_load_plan.expected_ev_load_kw(None, 4, 1.0) == [0.0, 0.0, 0.0, 0.0]


def test_unmet_energy_reports_the_undelivered_remainder():
    plan = ev_load_plan.normalize_ev_charge_plan(_plan(), 8)

    assert ev_load_plan.unmet_ev_energy_kwh(plan, [7.0, 7.0], 1.0) == pytest.approx(7.0)
    assert ev_load_plan.unmet_ev_energy_kwh(plan, [7.0] * 3, 1.0) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Building a plan from the EV planner's figures
# ---------------------------------------------------------------------------


def _timestamps(count=8):
    from datetime import datetime, timedelta, timezone

    start = datetime(2026, 8, 19, 22, 0, tzinfo=timezone.utc)
    return [start + timedelta(hours=index) for index in range(count)]


def test_demand_builds_the_physical_window_up_to_the_deadline():
    from datetime import datetime, timezone

    plan = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        deadline=datetime(2026, 8, 20, 2, 0, tzinfo=timezone.utc),
    )

    # Four hours of window, then nothing.
    assert plan.max_power_kw[:4] == (7.0, 7.0, 7.0, 7.0)
    assert plan.max_power_kw[4:] == (0.0, 0.0, 0.0, 0.0)


def test_demand_respects_a_later_availability_start():
    from datetime import datetime, timezone

    plan = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        available_from=datetime(2026, 8, 20, 0, 0, tzinfo=timezone.utc),
    )

    assert plan.max_power_kw[:2] == (0.0, 0.0)
    assert plan.max_power_kw[2] == 7.0


def test_demand_without_energy_or_a_charger_is_no_plan():
    assert (
        ev_load_plan.ev_plan_from_demand(
            vehicle_id="car",
            energy_needed_kwh=0.0,
            charger_power_kw=7.0,
            schedule_timestamps=_timestamps(),
        )
        is None
    )
    assert (
        ev_load_plan.ev_plan_from_demand(
            vehicle_id="car",
            energy_needed_kwh=14.0,
            charger_power_kw=0.0,
            schedule_timestamps=_timestamps(),
        )
        is None
    )


def test_a_deadline_already_past_leaves_no_window():
    from datetime import datetime, timezone

    assert (
        ev_load_plan.ev_plan_from_demand(
            vehicle_id="car",
            energy_needed_kwh=14.0,
            charger_power_kw=7.0,
            schedule_timestamps=_timestamps(),
            deadline=datetime(2026, 8, 19, 20, 0, tzinfo=timezone.utc),
        )
        is None
    )


def test_a_naive_deadline_is_read_on_the_schedule_clock():
    """#371: the EV planner stores HA-local *naive* deadlines.

    Comparing one directly against the optimizer's aware schedule timestamps
    raises TypeError, which the coordinator's guard turned into "no EV plan".
    A naive boundary means the same instant as the aware one on that clock.
    """
    from datetime import datetime, timezone

    aware = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        deadline=datetime(2026, 8, 20, 2, 0, tzinfo=timezone.utc),
    )
    naive = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        deadline=datetime(2026, 8, 20, 2, 0),
    )

    assert naive is not None
    assert aware is not None
    assert naive.max_power_kw == aware.max_power_kw


def test_a_naive_available_from_is_read_on_the_schedule_clock():
    from datetime import datetime, timezone

    aware = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        available_from=datetime(2026, 8, 20, 0, 0, tzinfo=timezone.utc),
    )
    naive = ev_load_plan.ev_plan_from_demand(
        vehicle_id="car",
        energy_needed_kwh=14.0,
        charger_power_kw=7.0,
        schedule_timestamps=_timestamps(),
        available_from=datetime(2026, 8, 20, 0, 0),
    )

    assert naive is not None
    assert aware is not None
    assert naive.max_power_kw == aware.max_power_kw
    assert naive.max_power_kw[0] == 0.0


def test_chart_series_prefers_the_load_overlay():
    assert ev_load_plan.ev_chart_series([0.0, 7000.0, 0.0], [0.0, 0.0, 0.0], 3) == [
        0.0,
        7000.0,
        0.0,
    ]


def test_chart_series_falls_back_to_the_solved_ev_power():
    """#371: the overlay is zeroed whenever the LP co-optimizes the car.

    Publishing only the overlay left the app's planned-EV-load chart empty for
    exactly the sites whose EV the solver had placed.
    """
    assert ev_load_plan.ev_chart_series(None, [0.0, 0.0, 11040.0, 0.0], 4) == [
        0.0,
        0.0,
        11040.0,
        0.0,
    ]
    assert ev_load_plan.ev_chart_series([], [11040.0, 0.0], 2) == [11040.0, 0.0]


def test_chart_series_is_absent_when_no_ev_is_planned():
    assert ev_load_plan.ev_chart_series(None, [0.0, 0.0], 2) is None
    assert ev_load_plan.ev_chart_series(None, None, 2) is None


def test_chart_series_is_truncated_to_the_schedule_length():
    assert ev_load_plan.ev_chart_series(None, [7000.0, 7000.0, 7000.0], 2) == [
        7000.0,
        7000.0,
    ]
