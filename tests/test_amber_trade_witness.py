"""Detached economic evidence for a current-slot Amber trade."""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
_SENTINEL = object()
_STUBS = (
    "homeassistant", "homeassistant.util", "homeassistant.util.dt", "power_sync",
    "power_sync.optimization", "power_sync.optimization.amber_trade_witness",
    "power_sync.optimization.battery_optimizer", "power_sync.optimization.ev_load_plan",
    "power_sync.optimization.schedule_reader",
)


@pytest.fixture()
def modules():
    saved = {name: sys.modules.get(name, _SENTINEL) for name in _STUBS}
    for name in _STUBS:
        sys.modules.pop(name, None)
    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: datetime(2026, 12, 11, tzinfo=timezone.utc)
    dt.utcnow = dt.now
    dt.UTC = timezone.utc
    util.dt = dt
    ha.util = util
    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules.update({
        "homeassistant": ha, "homeassistant.util": util,
        "homeassistant.util.dt": dt, "power_sync": package,
        "power_sync.optimization": optimization,
    })
    try:
        yield (
            importlib.import_module("power_sync.optimization.amber_trade_witness"),
            importlib.import_module("power_sync.optimization.battery_optimizer"),
        )
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


@dataclass
class _Action:
    soc: float
    battery_charge_w: float = 0.0
    battery_discharge_w: float = 0.0
    power_w: float = 0.0
    action: str = "idle"


@dataclass
class _Schedule:
    actions: list[_Action]

    @property
    def battery_export_w(self):
        return [
            min(action.power_w, action.battery_discharge_w)
            if action.action in ("export", "discharge") else 0.0
            for action in self.actions
        ]


@dataclass
class _Result:
    schedule: _Schedule
    grid_import_w: list[float]
    grid_export_w: list[float]
    battery_to_grid_w: list[float] = field(default_factory=list)
    feasible: bool = True
    degraded: bool = False
    ev_charge_by_vehicle_w: dict[str, list[float]] = field(default_factory=dict)
    ev_solver_deadlines: dict = field(default_factory=dict)


def _result(*, charge=0.0, battery_export=0.0, imported=0.0, exported=0.0,
            final_soc=0.5, ev=None, deadlines=None):
    action = _Action(
        final_soc, battery_charge_w=charge, battery_discharge_w=battery_export,
        power_w=battery_export, action="export" if battery_export else "charge" if charge else "idle",
    )
    return _Result(
        _Schedule([action]), [imported], [exported], [battery_export],
        ev_charge_by_vehicle_w=ev or {}, ev_solver_deadlines=deadlines or {},
    )


class _Optimizer:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def optimize(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def test_charge_witness_clones_arguments_disables_only_current_permission_and_is_one_sided(modules):
    witness_module, _ = modules
    chosen = _result(charge=2000, imported=2000)
    alternative = _result(imported=0)
    optimizer = _Optimizer(alternative)
    arguments = {
        "import_prices": [.20], "export_prices": [0.0],
        "grid_charge_allowed": [True], "allow_battery_export": [False],
        "prevent_simultaneous_grid_flow": True,
    }

    witness = witness_module.build_trade_witness(
        optimizer, arguments, chosen, "charge", lambda: False,
    )

    assert witness is not None
    assert optimizer.calls[0] is not arguments
    assert optimizer.calls[0]["grid_charge_allowed"] == [False]
    assert optimizer.calls[0]["allow_battery_export"] == [False]
    assert arguments["grid_charge_allowed"] == [True]
    assert not witness.rejects(20.0)  # planned price: no stale-plan veto
    assert witness.rejects(21.0)
    assert not witness.rejects(-5.0)  # signed Amber import prices are valid
    assert not witness.rejects(float("nan"))


def test_discharge_witness_uses_positive_earnings_not_amber_raw_export_sign(modules):
    witness_module, _ = modules
    chosen = _Result(
        _Schedule([_Action(.5, battery_discharge_w=3000, power_w=3000, action="export"), _Action(.5)]),
        [0, 3000], [3000, 0], [3000],
    )
    alternative = _Result(_Schedule([_Action(.5), _Action(.5)]), [0, 0], [0, 0])
    optimizer = _Optimizer(alternative)
    witness = witness_module.build_trade_witness(
        optimizer,
        {"import_prices": [0.0, .30], "export_prices": [.30, 0.0],
         "grid_charge_allowed": [False, False], "allow_battery_export": [True, False]},
        chosen, "discharge", lambda: False,
    )

    assert witness is not None
    assert optimizer.calls[0]["allow_battery_export"] == [False, False]
    assert not witness.rejects(30.0)
    assert witness.rejects(29.0)
    assert not witness.rejects(31.0)


def test_deferring_grid_charge_preserves_solar_and_allows_equally_served_future_ev(modules):
    module, _ = modules
    deadlines = {"car": [(3, .08, 0.)]}
    chosen = _Result(_Schedule([_Action(.5, battery_charge_w=2000, action="charge"), _Action(.5), _Action(.5)]),
                     [1000, 1000, 0], [0, 0, 0], ev_charge_by_vehicle_w={"car": [0, 1000, 0]},
                     ev_solver_deadlines=deadlines)
    alternative = _Result(_Schedule([_Action(.5, battery_charge_w=1000, action="self_consumption"), _Action(.5), _Action(.5)]),
                          [0, 0, 1000], [0, 0, 0], ev_charge_by_vehicle_w={"car": [0, 0, 1000]},
                          ev_solver_deadlines=deadlines)
    args = {"import_prices": [.2, .05, .1], "export_prices": [0.0] * 3, "grid_charge_allowed": [True] * 3}
    witness = module.build_trade_witness(_Optimizer(alternative), args, chosen, "charge", lambda: False)
    assert witness is not None and witness.rejects(30)
    alternative.ev_charge_by_vehicle_w = {"car": [1000, 0, 0]}
    assert module.build_trade_witness(_Optimizer(alternative), args, chosen, "charge", lambda: False) is None


@pytest.mark.parametrize("when", ["before", "after"])
def test_cancellation_never_returns_or_uses_partial_evidence(modules, when):
    witness_module, _ = modules
    optimizer = _Optimizer(_result())
    calls = 0

    def should_stop():
        nonlocal calls
        calls += 1
        return when == "before" or calls > 1

    witness = witness_module.build_trade_witness(
        optimizer, {"import_prices": [.2], "export_prices": [0.0],
                    "grid_charge_allowed": [True]},
        _result(charge=1000, imported=1000), "charge", should_stop,
    )
    assert witness is None
    assert bool(optimizer.calls) is (when == "after")


def test_native_shadow_interrupt_is_scoped_to_its_own_solver(modules):
    from threading import Event
    from types import SimpleNamespace

    _, battery = modules
    callbacks = []
    live = SimpleNamespace(cbMipInterrupt=SimpleNamespace(subscribe=callbacks.append))
    cancelled = Event()
    battery._arm_shadow_highs_interrupt(live, SimpleNamespace(interrupt_native_on_supersede=False, superseded=cancelled))
    assert not callbacks
    battery._arm_shadow_highs_interrupt(live, SimpleNamespace(interrupt_native_on_supersede=True, superseded=cancelled))
    event = SimpleNamespace(interrupt=lambda: callbacks.append('interrupted'))
    callbacks[0](event)
    assert len(callbacks) == 1
    cancelled.set()
    callbacks[0](event)
    assert callbacks[-1] == 'interrupted'


def test_invalid_or_incomparable_results_decline_including_soc_ev_and_grid_flow_guards(modules):
    witness_module, _ = modules
    base = {"import_prices": [.2], "export_prices": [0.0], "grid_charge_allowed": [True]}
    chosen = _result(charge=1000, imported=1000, ev={"car": [1000]})

    assert witness_module.build_trade_witness(
        _Optimizer(_result(final_soc=.6)), base, chosen, "charge", lambda: False,
    ) is None
    assert witness_module.build_trade_witness(
        _Optimizer(_result(ev={"car": [500]})), base, chosen, "charge", lambda: False,
    ) is None
    simultaneous = _result(imported=1000, exported=1)
    assert witness_module.build_trade_witness(
        _Optimizer(_result()), base, simultaneous, "charge", lambda: False,
    ) is None
    # A disabled alternative action is essential; otherwise this is not a
    # counterfactual for the requested trade.
    assert witness_module.build_trade_witness(
        _Optimizer(_result(charge=10, imported=10)), base, chosen, "charge", lambda: False,
    ) is None


def test_real_highs_charge_fixture_builds_reconciled_witness(modules):
    witness_module, optimizer_module = modules
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=4_000, max_discharge_w=4_000,
        backup_reserve=.1, interval_minutes=60, horizon_hours=2,
    )
    arguments = {
        "import_prices": [.10, .50], "export_prices": [0.0, 0.0],
        "solar_forecast": [0.0, 0.0], "load_forecast": [0.0, 4.0],
        "current_soc": .1, "allow_grid_charge": True,
        "grid_charge_allowed": [True, True], "allow_battery_export": [False, False],
        "prevent_simultaneous_grid_flow": True,
    }
    chosen = optimizer.optimize(**arguments)
    assert chosen.solver_used == "highs" and chosen.feasible
    witness = witness_module.build_trade_witness(
        optimizer, arguments, chosen, "charge", lambda: False,
    )
    assert witness is not None
    assert witness.rejects(60.0)
    assert not witness.rejects(10.0)


def test_real_highs_discharge_fixture_builds_reconciled_witness(modules):
    witness_module, optimizer_module = modules
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=10_000, max_charge_w=4_000, max_discharge_w=4_000,
        backup_reserve=.1, interval_minutes=60, horizon_hours=2,
    )
    arguments = {
        "import_prices": [.10, .30], "export_prices": [.50, 0.0],
        "solar_forecast": [0.0, 0.0], "load_forecast": [0.0, 4.0],
        "current_soc": .5, "allow_grid_charge": False,
        "grid_charge_allowed": [False, False], "allow_battery_export": [True, False],
        "prevent_simultaneous_grid_flow": True,
    }
    chosen = optimizer.optimize(**arguments)
    assert chosen.solver_used == "highs" and chosen.feasible
    witness = witness_module.build_trade_witness(
        optimizer, arguments, chosen, "discharge", lambda: False,
    )
    assert witness is not None
    assert witness.rejects(29.0)
    assert not witness.rejects(50.0)
