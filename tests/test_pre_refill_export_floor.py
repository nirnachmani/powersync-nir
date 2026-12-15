"""Regression coverage for refill-backed Auto-Apply easing."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_battery_optimizer_export_guard import battery_optimizer_module


@pytest.mark.parametrize("can_refill", [True, False])
def test_eased_floors_keep_manual_minimum_and_require_actual_refill(
    battery_optimizer_module, can_refill,
):
    import importlib

    module = importlib.import_module("power_sync.optimization.pre_refill_floor")
    start = datetime(2026, 12, 13, 8, tzinfo=timezone.utc)
    normal = [.65, .60, .50, .50, .50, .55]
    actions = [SimpleNamespace(
        timestamp=start + timedelta(hours=i), action="self_consumption",
        battery_charge_w=0, soc=.9,
    ) for i in range(len(normal))]
    kwargs = dict(minimum=.2, target=.9, capacity_kwh=10, charge_kw=4,
                  import_limit_kw=5, interval_hours=1, efficiency=1,
                  solar_kw=[0] * 6, load_kw=[1] * 6, local_day=datetime.date)
    plan = module.build_pre_refill_floor_plan(
        actions, [.25, .25, .25, 0, 0, .25], [True] * 3 + [can_refill] * 2 + [True],
        normal, **kwargs,
    )
    if not can_refill:
        assert plan is None
        return
    assert plan.floors == pytest.approx([.4, .3, .2, *normal[3:]])
    actions[0].action, actions[0].soc = "export", .4
    actions[4].soc = .7
    used = plan.used_slots(actions, normal)
    assert used == {0}
    assert not plan.refills(actions, used)
    actions[4].soc = .9
    assert plan.refills(actions, used)


def test_refill_does_not_ease_previous_day_or_precede_fixed_control(battery_optimizer_module):
    import importlib

    module = importlib.import_module("power_sync.optimization.pre_refill_floor")
    start = datetime(2026, 12, 13, 23, tzinfo=timezone.utc)
    actions = [SimpleNamespace(
        timestamp=start + timedelta(hours=i), action="self_consumption",
        battery_charge_w=0, soc=1, control_action="idle" if i == 2 else None,
    ) for i in range(6)]
    plan = module.build_pre_refill_floor_plan(
        actions, [.35, .35, .35, .35, 0, 0], [True] * 6, [.6] * 6,
        minimum=.2, target=1., capacity_kwh=10, charge_kw=5,
        import_limit_kw=None, interval_hours=1, efficiency=1,
        solar_kw=[0] * 6, load_kw=[0] * 6, local_day=datetime.date,
    )
    assert plan.floors == [.6, .6, .6, .2, .6, .6]
