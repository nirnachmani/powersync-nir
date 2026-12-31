"""Regression tests for OB-23: EV load profile must bucket by LOCAL hour/weekday.

`LoadProfileEstimator.update_from_history` builds a 24-hour weekday/weekend
load profile from Home Assistant history. `State.last_updated` is UTC-aware,
so bucketing directly off it (pre-fix) rotates the learned curve by the
local UTC offset on any non-UTC install. Consumers (`estimate_load_at_hour`
and friends) query the profile using the LOCAL hour, so the buckets must be
built in local time too.
"""

from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import math
import sys
import textwrap
import types
from typing import Any
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import pin_power_sync_clock, pinned_sys_modules


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

# --- Home Assistant stub environment -----------------------------------
# Mirrors the proven-working stub set from tests/test_ev_price_level_ownership.py
# (confirmed to import power_sync.automations.ev_charging_planner standalone),
# plus a recorder/recorder.history stub (mirroring tests/test_load_estimator.py)
# since update_from_history() does a function-local
# `from homeassistant.components.recorder import get_instance` import.

sys.modules.setdefault("aiohttp", types.ModuleType("aiohttp"))

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries", types.ModuleType("homeassistant.config_entries")
)
_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_exceptions = sys.modules.setdefault(
    "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
)
_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage", types.ModuleType("homeassistant.helpers.storage")
)
_ha_update = sys.modules.setdefault(
    "homeassistant.helpers.update_coordinator",
    types.ModuleType("homeassistant.helpers.update_coordinator"),
)
_ha_er = sys.modules.setdefault(
    "homeassistant.helpers.entity_registry",
    types.ModuleType("homeassistant.helpers.entity_registry"),
)
_ha_dr = sys.modules.setdefault(
    "homeassistant.helpers.device_registry",
    types.ModuleType("homeassistant.helpers.device_registry"),
)
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event", types.ModuleType("homeassistant.helpers.event")
)
_ha_aiohttp_client = sys.modules.setdefault(
    "homeassistant.helpers.aiohttp_client",
    types.ModuleType("homeassistant.helpers.aiohttp_client"),
)
_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_components = sys.modules.setdefault(
    "homeassistant.components", types.ModuleType("homeassistant.components")
)
_ha_recorder = sys.modules.setdefault(
    "homeassistant.components.recorder", types.ModuleType("homeassistant.components.recorder")
)
_ha_recorder_history = sys.modules.setdefault(
    "homeassistant.components.recorder.history",
    types.ModuleType("homeassistant.components.recorder.history"),
)

_ha_core.HomeAssistant = type("HomeAssistant", (), {})
_ha_config_entries.ConfigEntry = type("ConfigEntry", (), {})
_ha_exceptions.ConfigEntryNotReady = type("ConfigEntryNotReady", (Exception,), {})
_ha_er.async_get = lambda hass: getattr(hass, "entity_registry", None)
_ha_dr.async_get = lambda hass: getattr(hass, "device_registry", None)
_ha_storage.Store = type("Store", (), {"__init__": lambda self, *args, **kwargs: None})
_ha_update.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {
        "__class_getitem__": classmethod(lambda cls, item: cls),
        "__init__": lambda self, *args, **kwargs: None,
    },
)
_ha_event.async_track_time_interval = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_time_change = lambda *args, **kwargs: (lambda: None)
_ha_event.async_track_point_in_time = lambda *args, **kwargs: (lambda: None)

# The fixture under test converts UTC -> a fixed local offset of +10h
# (e.g. Australia/Sydney, AEST) to make the bug's rotation observable.
LOCAL_OFFSET = timedelta(hours=10)

_ha_recorder.get_instance = lambda hass: getattr(hass, "_fake_recorder", None)
_ha_recorder_history.get_significant_states = object()  # never actually called by the fake recorder

_ha_helpers.entity_registry = _ha_er
_ha_helpers.device_registry = _ha_dr
_ha_helpers.storage = _ha_storage
_ha_helpers.update_coordinator = _ha_update
_ha_helpers.event = _ha_event
_ha_helpers.aiohttp_client = _ha_aiohttp_client
_ha_root.helpers = _ha_helpers
_ha_util.dt = _ha_dt
_ha_root.util = _ha_util
_ha_root.components = _ha_components
_ha_components.recorder = _ha_recorder
_ha_recorder.history = _ha_recorder_history

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_optimization = types.ModuleType("power_sync.optimization")
_optimization.__path__ = [str(ROOT / "optimization")]
sys.modules["power_sync.optimization"] = _optimization

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

if not hasattr(sys.modules.get("power_sync.const"), "TESLA_INTEGRATIONS"):
    sys.modules.pop("power_sync.const", None)

ev_planner = importlib.import_module("power_sync.automations.ev_charging_planner")


@pytest.fixture(autouse=True)
def _pin_local_offset_clock():
    """Hold this module's +10h local clock regardless of collection order."""
    _ha_recorder.get_instance = lambda hass: getattr(hass, "_fake_recorder", None)
    with pinned_sys_modules(
        {
            "homeassistant.util.dt": _ha_dt,
            "homeassistant.components.recorder": _ha_recorder,
            "homeassistant.components.recorder.history": _ha_recorder_history,
        }
    ), pin_power_sync_clock(
        ev_planner,
        now=lambda *args, **kwargs: datetime.now(timezone.utc) + LOCAL_OFFSET,
        utcnow=lambda *args, **kwargs: datetime.now(timezone.utc),
        as_local=lambda value: value + LOCAL_OFFSET,
        DEFAULT_TIME_ZONE=timezone(LOCAL_OFFSET),
    ):
        yield


# --- Fakes ---------------------------------------------------------------


class _FakeState:
    def __init__(
        self,
        entity_id: str,
        state: str,
        last_updated: datetime,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.state = state
        self.last_updated = last_updated
        self.attributes = attributes or {}


class _FakeStates:
    """Minimal hass.states stub supporting async_entity_ids()."""

    def __init__(self, entity_ids: list[str]) -> None:
        self._entity_ids = entity_ids

    def async_entity_ids(self, domain: str | None = None):
        if domain is None:
            return list(self._entity_ids)
        return [e for e in self._entity_ids if e.startswith(f"{domain}.")]


class _FakeRecorder:
    """Returns canned history without touching get_significant_states."""

    def __init__(self, history: dict) -> None:
        self._history = history

    async def async_add_executor_job(self, func, hass, start_time, end_time, entity_ids):
        return self._history


class _FakeHass:
    def __init__(self, load_entity: str, history_states: list[_FakeState]) -> None:
        self.states = _FakeStates([load_entity])
        self._fake_recorder = _FakeRecorder({load_entity: history_states})


LOAD_ENTITY = "sensor.home_load_power"


def _run(coro):
    return asyncio.run(coro)


# --- Tests -----------------------------------------------------------------


def test_load_profile_bucketed_by_local_hour_not_utc():
    """08:00 UTC == 18:00 local (+10h). The reading must land in local bucket 18."""
    utc_instant = datetime(2026, 7, 8, 8, 0, tzinfo=timezone.utc)  # Wed both UTC and local
    state = _FakeState(LOAD_ENTITY, "3500", utc_instant)  # 3500 W -> 3.5 kW
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    weekday_profile = estimator._load_history["weekday"]

    # Fixed (local-hour) behaviour: the learned reading lands at local hour 18.
    assert weekday_profile[18] == pytest.approx(3.5)
    # Bucket 8 (the UTC hour) must NOT have been touched by this reading -
    # it should still hold the untouched default for that hour.
    assert weekday_profile[8] == pytest.approx(
        ev_planner.LoadProfileEstimator.DEFAULT_WEEKDAY_PROFILE[8]
    )
    assert weekday_profile[8] != pytest.approx(3.5)


def test_load_profile_weekend_flag_uses_local_weekday():
    """Sun 23:00 UTC == Mon 09:00 local (+10h): must bucket as WEEKDAY hour 9."""
    utc_instant = datetime(2026, 7, 12, 23, 0, tzinfo=timezone.utc)  # Sunday in UTC
    state = _FakeState(LOAD_ENTITY, "2500", utc_instant)  # 2500 W -> 2.5 kW
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    weekday_profile = estimator._load_history["weekday"]
    weekend_profile = estimator._load_history["weekend"]

    # Fixed behaviour: local time is Monday 09:00 -> weekday bucket 9.
    assert weekday_profile[9] == pytest.approx(2.5)
    # The weekend bucket for hour 23 must remain the untouched default -
    # the UTC-Sunday reading must not have landed there.
    assert weekend_profile[23] == pytest.approx(
        ev_planner.LoadProfileEstimator.DEFAULT_WEEKEND_PROFILE[23]
    )
    assert weekend_profile[23] != pytest.approx(2.5)


def test_load_profile_preserves_kw_sensor_units():
    """Recorder states already expressed in kW must not be divided twice."""
    utc_instant = datetime(2026, 8, 17, 22, 0, tzinfo=timezone.utc)
    state = _FakeState(
        LOAD_ENTITY,
        "1.514",
        utc_instant,
        {"unit_of_measurement": "kW"},
    )
    hass = _FakeHass(LOAD_ENTITY, [state])

    estimator = ev_planner.LoadProfileEstimator(hass)
    _run(estimator.update_from_history(days=14))

    # 22:00 UTC is 08:00 local on the following weekday. Before the fix this
    # became 0.001514 kW, fabricating early-morning solar surplus for EV plans.
    assert estimator._load_history["weekday"][8] == pytest.approx(1.514)


@pytest.mark.parametrize("home_state,expected", [("1.2", 1.2), ("unavailable", 4.0)])
def test_load_profile_prefers_entry_home_load_then_usable_fallback(home_state, expected):
    instant = datetime(2026, 7, 8, 8, 0, tzinfo=timezone.utc)
    renamed = "sensor.renamed_home"
    hass = _FakeHass(LOAD_ENTITY, [_FakeState(LOAD_ENTITY, "4000", instant)])
    hass.states = _FakeStates([LOAD_ENTITY, renamed])
    hass._fake_recorder._history[renamed] = [
        _FakeState(renamed, home_state, instant, {"unit_of_measurement": "kW"})
    ]
    calls = []
    hass.entity_registry = SimpleNamespace(async_get_entity_id=lambda *args: calls.append(args) or renamed)
    estimator = ev_planner.LoadProfileEstimator(hass, SimpleNamespace(entry_id="entry"))
    with pinned_sys_modules({"homeassistant.helpers.entity_registry": _ha_er}):
        _run(estimator.update_from_history())
    assert calls == [("sensor", "power_sync", "entry_home_load")]
    assert estimator._load_history["weekday"][18] == pytest.approx(expected)


# --- HD-16: dual EV-load overlays must not stack ---------------------------
#
# `OptimizationCoordinator._run_optimization` overlays EV charging demand
# onto the LP load forecast from two independent sources: the external
# `planned_ev_load_entity` sensor (`_get_planned_ev_load_forecast`) and the
# internal AutoScheduleExecutor plan (`_get_ev_planned_load`). Pre-fix, both
# overlays are added unconditionally with no mutual exclusion, so a user who
# configures both for the same vehicle double-counts EV demand in the LP
# load forecast. The overlay block is extracted straight from
# coordinator.py's source (AST/text-slice, per the AGENTS.md source-extraction
# pattern) and exec'd against a fake coordinator, so the test runs the real
# production logic rather than a re-implementation.

COORDINATOR_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "optimization"
    / "coordinator.py"
)


def _ev_overlay_block_source() -> str:
    source = COORDINATOR_PATH.read_text()
    marker = "# Overlay EV charging plan onto load forecast"
    marker_idx = source.index(marker)
    line_start = source.rindex("\n", 0, marker_idx) + 1
    end_marker = "import_prices = prices[0] if prices else []"
    end_idx = source.index(end_marker, marker_idx)
    return textwrap.dedent(source[line_start:end_idx])


class _FakeOverlayCoordinator:
    """Stands in for `self` inside the extracted overlay block."""

    def __init__(
        self,
        *,
        external_forecast: list[float] | None,
        internal_forecast: list[float] | None,
        ev_integration_enabled: bool,
    ) -> None:
        self._external_forecast = external_forecast
        self._internal_forecast = internal_forecast
        self._ev_integration_enabled = ev_integration_enabled
        self._config = SimpleNamespace(interval_minutes=5)
        self.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Australia/Brisbane"), data={})
        self.config_entry = SimpleNamespace(entry_id='test-entry')
        self._last_planned_ev_load_forecast_w = None
        self._last_effective_ev_load_forecast_w = None
        self._last_smart_schedule_ev_load_w = None
        self._last_price_level_expected_ev_load_w = None
        self._last_price_level_projection = None
        self._last_ev_optimizer_policy = None
        self._last_display_import_prices = []
        self._last_priced_import_mask = None
        self._planned_ev_load_entity_id = "sensor.external" if external_forecast else None
        self._warned_dual_ev_overlay = False
        self._ev_charge_plan = None
        self._price_components = {}
        self._policy_loadpoints = []

    def _get_planned_ev_load_forecast(self, n_intervals: int) -> list[float] | None:
        return self._external_forecast

    def _price_timestamps(self, n: int) -> list:
        return [None] * n

    def _build_ev_charge_plan(self, schedule_timestamps, **forecast_inputs):
        # These cases cover the overlay's own internal/external merge, so LP
        # co-optimization is off; when it is on the overlay is superseded and
        # there is nothing here to merge.
        forecast_inputs['policy_diagnostics_out'].update({
            identifier: {} for identifier in self._policy_loadpoints
        })
        return self._ev_charge_plan

    def _merge_shared_opportunity(self, plans, schedule_timestamps):
        return plans

    async def _build_price_level_projection(self, n_intervals: int):
        return SimpleNamespace(
            expected_w=tuple(0.0 for _ in range(n_intervals)),
            expected_by_loadpoint=self._price_components,
            conditional_cap_w=tuple(0.0 for _ in range(n_intervals)),
            windows=(),
            warnings=(),
            with_suppressed_expected=lambda **_kwargs: self._empty_projection(n_intervals),
        )

    def _empty_projection(self, n_intervals: int):
        return SimpleNamespace(
            expected_w=tuple(0.0 for _ in range(n_intervals)),
            expected_by_loadpoint={},
            conditional_cap_w=tuple(0.0 for _ in range(n_intervals)),
            windows=(),
            warnings=(),
        )

    def _get_ev_planned_load_components(self, n_intervals: int):
        return {"ev": self._internal_forecast} if self._internal_forecast else {}

    def _canonical_ev_loadpoint_ids(self, identifiers):
        return {str(identifier): str(identifier) for identifier in identifiers}

    def _merge_internal_ev_load_components(
        self,
        *,
        n_intervals,
        smart_components,
        price_components,
        suppressed_loadpoints=None,
        price_marginal_by_loadpoint_out=None,
    ):
        suppressed = set(suppressed_loadpoints or ())
        by_loadpoint = {}
        for source in (smart_components, price_components):
            for identifier, values in source.items():
                if identifier in suppressed:
                    continue
                target = by_loadpoint.setdefault(
                    identifier,
                    {
                        "smart": [0.0] * n_intervals,
                        "price": [0.0] * n_intervals,
                    },
                )
                key = "smart" if source is smart_components else "price"
                for index in range(min(n_intervals, len(values))):
                    target[key][index] = max(
                        target[key][index], float(values[index] or 0.0)
                    )
        effective = [0.0] * n_intervals
        smart = [0.0] * n_intervals
        marginal = [0.0] * n_intervals
        for values in by_loadpoint.values():
            for index in range(n_intervals):
                smart_value = values["smart"][index]
                selected = max(smart_value, values["price"][index])
                effective[index] += selected
                smart[index] += smart_value
                marginal[index] += max(0.0, selected - smart_value)
        self._last_ev_optimizer_policy = {
            identifier: {} for identifier in self._policy_loadpoints
        }
        return effective, smart, marginal

    def _price_level_projection_payload(self, **_kwargs):
        return {"schema_version": 1, "components": {}, "windows": []}


def _run_overlay(coordinator: _FakeOverlayCoordinator, load: list[float]) -> list[float]:
    source = _ev_overlay_block_source()
    wrapped = ("async def _run(load):\n    solar = []\n    native_home_load_w = list(load)\n"
               + textwrap.indent(source, "    ") + "\n    return load\n")
    namespace: dict[str, Any] = {
        "__name__": "power_sync.optimization._ev_overlay_test",
        "__package__": "power_sync.optimization",
        "self": coordinator,
        "DOMAIN": "power_sync",
        "_LOGGER": SimpleNamespace(
            warning=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        ),
    }
    exec(compile(wrapped, "<ev_overlay_block>", "exec"), namespace)
    return asyncio.run(namespace["_run"](list(load)))


def test_ev_overlay_external_entity_only_applies_external_forecast():
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=None,
        ev_integration_enabled=False,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])
    assert result == [3000.0, 3000.0, 3000.0, 3000.0]


def test_ev_overlay_internal_plan_only_applies_internal_forecast():
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])
    assert result == [2500.0, 2500.0, 2500.0, 2500.0]


def test_ev_overlay_both_configured_does_not_double_count_ev_demand():
    """HD-16 regression: external planned_ev_load_entity AND an internal
    AutoScheduleExecutor plan configured for the same vehicle must not both
    land in the load forecast. External wins (it is the user's explicit,
    most current configuration) - the internal overlay must be skipped."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    # Only the external overlay should be applied (2000 + 1000 = 3000).
    # Pre-fix this stacks both overlays: 2000 + 1000 + 500 = 3500.
    assert result == [3000.0, 3000.0, 3000.0, 3000.0]


def test_ev_overlay_external_entity_suppresses_internal_lp_plan():
    """External EV demand and the internal LP variable are mutually exclusive."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=[1000.0, 1000.0, 1000.0, 1000.0],
        internal_forecast=[500.0, 500.0, 500.0, 500.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = [object()]

    result = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert result == [3000.0, 3000.0, 3000.0, 3000.0]
    assert coordinator._pending_ev_charge_plan is None


def _extract_coordinator_method(name: str):
    tree = ast.parse(COORDINATOR_PATH.read_text())
    method = next(
        node
        for class_node in tree.body
        if isinstance(class_node, ast.ClassDef)
        and class_node.name == "OptimizationCoordinator"
        for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )
    namespace = {
        "__name__": "power_sync.optimization._ev_plan_test",
        "__package__": "power_sync.optimization",
        "DOMAIN": "power_sync",
        "datetime": datetime,
        "timedelta": timedelta,
        "dt_util": _ha_dt,
        "math": math,
        "Any": Any,
        "_LOGGER": logging.getLogger(__name__),
    }
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    program = ast.fix_missing_locations(ast.Module(body=[future, method], type_ignores=[]))
    exec(compile(program, str(COORDINATOR_PATH), "exec"), namespace)
    return namespace[name]


def test_price_window_inclusion_matches_fixed_overlay_per_loadpoint():
    from unittest.mock import AsyncMock
    load_plan = importlib.import_module('power_sync.optimization.ev_load_plan')
    price_projection = importlib.import_module('power_sync.optimization.price_level_projection')

    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    slots = [now + timedelta(minutes=5 * i) for i in range(4)]
    loadpoints = ('joint', 'ordinary', 'partially_overlaid')
    windows = tuple(
        price_projection.PriceLevelProjectionWindow(
            vehicle_id=identifier, loadpoint_id=identifier, display_name=identifier,
            start=slots[1], end=slots[3], trigger='recovery', classification='expected',
            power_cap_w=2000., expected_energy_wh=2000. / 6, included_in_optimizer=True,
            confidence='high', price_threshold_cents=15.,
        ) for identifier in loadpoints
    )
    plan = load_plan.EVChargePlan(vehicle_id='joint', max_power_kw=(0., 2., 2., 0.),
                                  energy_needed_kwh=0., optional_capacity_kwh=5.)
    projection = price_projection.PriceLevelProjection(
        expected_w=(0., 6000., 6000., 0.), conditional_cap_w=(0.,) * 4,
        expected_by_loadpoint={key: (0., 2000., 2000., 0.) for key in loadpoints},
        windows=windows, joint_price_plans=(plan,),
    )
    coordinator: Any = _FakeOverlayCoordinator(
        external_forecast=None, internal_forecast=None, ev_integration_enabled=True,
    )
    coordinator._build_price_level_projection = AsyncMock(return_value=projection)
    coordinator._price_timestamps = lambda _: slots
    coordinator._get_ev_planned_load_components = lambda _: {
        'partially_overlaid': [0., 0., 2500., 0.],
    }
    coordinator._admit_joint_price_plans = _extract_coordinator_method(
        '_admit_joint_price_plans',
    ).__get__(coordinator)
    coordinator._merge_internal_ev_load_components = _extract_coordinator_method(
        '_merge_internal_ev_load_components',
    ).__get__(coordinator)
    payloads = []
    serialize = _extract_coordinator_method('_price_level_projection_payload')
    def capture_payload(**kwargs):
        payloads.append(serialize(coordinator, **kwargs))
        return payloads[-1]
    coordinator._price_level_projection_payload = capture_payload

    assert _run_overlay(coordinator, [1000.] * 4) == [1000., 5000., 5500., 1000.]
    payload, = payloads
    assert payload['components']['price_level_expected_w'] == [0., 4000., 2000., 0.]
    assert {w['vehicle_id']: w['included_in_optimizer'] for w in payload['windows']} == {
        'joint': False, 'ordinary': True, 'partially_overlaid': False,
    }


def test_inactive_smart_window_is_removed_only_from_current_slot_without_opportunity(monkeypatch):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.ev_load_plan import EVChargePlan
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    hass, entry = _Hass(), _Entry()
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *args, **kwargs: False)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry)
    smart = EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(6.05, 6.05),
                         energy_needed_kwh=5.0, allow_grid=(False, False))
    result = merge(coordinator, [smart], [now, now + timedelta(minutes=5)])
    assert result[0].max_power_kw == (0.0, 6.05)
    assert result[0].energy_needed_kwh == 5.0
    assert smart.max_power_kw == (6.05, 6.05)


@pytest.mark.parametrize('intent,expected', [(True, 6.05), (None, 6.05), (False, 0.0)])
def test_smart_current_slot_respects_selected_live_intent(monkeypatch, intent, expected):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.ev_load_plan import EVChargePlan
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    hass, entry = _Hass(), _Entry()
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *args, **kwargs: intent)
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    plan = EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(6.05, 6.05), energy_needed_kwh=5)
    assert merge(SimpleNamespace(hass=hass, config_entry=entry), [plan], [now, now])[0].max_power_kw == (expected, 6.05)


@pytest.mark.parametrize('smart_kw', [0., 1., 3.68])
def test_price_can_bid_when_smart_intent_has_no_executable_current_lane(monkeypatch, smart_kw):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.ev_load_plan import EVChargePlan

    now = datetime(2026, 12, 31, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *args, **kwargs: True)
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    hass.data['power_sync'][entry.entry_id].update(_shared_opportunity_request={
        'profile': profile, 'selection_changed': now, 'generation': 1, 'mode': 'price_level_recovery',
        'decided_at': now, 'price_cents': -1.5, 'power_kw': 4., 'min_power_kw': 1.38,
        'allow_grid': True, 'allow_battery': False})
    draft = EVChargePlan(vehicle_id=profile, max_power_kw=(smart_kw, 6.), min_power_kw=1.38,
                         energy_needed_kwh=6.)
    [plan] = _extract_coordinator_method('_merge_shared_opportunity')(
        SimpleNamespace(hass=hass, config_entry=entry), [draft], [now, now+timedelta(minutes=5)])
    assert plan.opportunity_power_kw == (4. if smart_kw < 1.38 else 0.)
    assert plan.max_power_kw[1] == 6.


@pytest.mark.parametrize('result,old_price,switch_to_price', [
    (0., -.015, True), (1., -.015, True), (3.68, -.015, False), (0., -.02, False),
])
def test_free_grid_smart_gets_first_solve_then_price_can_bid_after_exact_zero(monkeypatch, result, old_price, switch_to_price):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.ev_load_plan import EVChargePlan

    now = datetime(2026, 12, 31, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *args, **kwargs: True)
    monkeypatch.setattr(actions, '_shared_confirmed_free_grid_price', lambda *args: -1.5)
    hass, entry = _Hass(), _Entry()
    profile = 'shared_ev_profile_a'
    hass.states.get('sensor.connected_vehicle').last_changed = now
    request = dict(profile=profile, selection_changed=now, generation=1, mode='price_level_recovery',
                   decided_at=now, price_cents=-1.5, power_kw=4., min_power_kw=1.38,
                   allow_grid=True, allow_battery=False)
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
                                  _current_schedule=SimpleNamespace(actions=[SimpleNamespace(timestamp=now)]),
                                  _adopted_smart_handover={profile: dict(selector_changed=now, settlement_import_prices=[old_price])})
    monkeypatch.setattr(actions, '_optimizer_ev_slot', lambda *args: (coordinator, profile, 0, result))
    draft = EVChargePlan(vehicle_id=profile, max_power_kw=(4., 6.), min_power_kw=1.38,
                         window_source=('grid_free', 'grid'), energy_needed_kwh=6.)
    [plan] = _extract_coordinator_method('_merge_shared_opportunity')(coordinator, [draft], [now, now+timedelta(minutes=5)])
    assert plan.opportunity_power_kw == (4. if switch_to_price else 0.)
    assert plan.max_power_kw == (0. if switch_to_price else 4., 6.)


@pytest.mark.parametrize('smart_intent', [None, True])
def test_rolled_optimizer_window_does_not_preempt_a_live_request_without_smart_intent(monkeypatch, smart_intent):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.ev_load_plan import EVChargePlan

    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(actions, '_shared_smart_intent', lambda *args, **kwargs: smart_intent)
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = {
        'profile': profile, 'selection_changed': now, 'generation': 1,
        'mode': 'price_level_opportunity', 'decided_at': now,
        'power_kw': 4., 'min_power_kw': 1.4, 'allow_grid': True, 'allow_battery': False,
    }
    intent = EVChargePlan(vehicle_id=profile, max_power_kw=(6., 6.), energy_needed_kwh=.5,
                          smart_optimizer_only_slots=(True, True))
    [plan] = _extract_coordinator_method('_merge_shared_opportunity')(
        SimpleNamespace(hass=hass, config_entry=entry), [intent], [now, now + timedelta(minutes=5)],
    )
    assert plan.max_power_kw[0] == (6. if smart_intent else 0.)
    assert plan.opportunity_power_kw == (0. if smart_intent else 4.)


@pytest.mark.parametrize('mode,decision', [
    ('manual_solar_surplus', 'external'), ('smart_schedule_solar_surplus', 'charging'),
])
def test_smart_schedule_reports_timed_solar_owner_on_shared_loadpoint(monkeypatch, mode, decision):
    from unittest.mock import AsyncMock
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass, entry = _Hass(profile_a_soc='40'), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    lease = {'owner': 'powersync', 'owner_mode': mode, 'active_profile_id': profile}
    entry_data = hass.data['power_sync'][entry.entry_id]
    entry_data['ev_ownership'] = {'generic_ev': lease}
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, 'should_charge_now', AsyncMock(return_value=(True, 'Planned solar window', 'solar_surplus')))
    monkeypatch.setattr(planner, '_get_solar_surplus_config', AsyncMock(return_value={}))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, '_get_vehicle_soc', AsyncMock(return_value=40))
    monkeypatch.setattr(executor, '_resolve_effective_charger_capability', AsyncMock(return_value=None))
    executor._start_charging = AsyncMock()
    executor._stop_charging = AsyncMock()
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile, target_soc=55)
    state = executor.get_state(profile)
    state.current_plan = SimpleNamespace(windows=[])
    state.last_plan_update = ev_planner._ha_local_now_naive()
    state.is_charging = True
    asyncio.run(executor._evaluate_vehicle(profile, settings,
        {'battery_soc': 95, 'solar_power': 11000, 'load_power': 1000, 'grid_power': -1000}, 8.))
    executor._start_charging.assert_not_awaited()
    executor._stop_charging.assert_not_awaited()
    assert state.is_charging and state.last_decision == decision
    assert state.last_decision_reason == ('A timed Solar Surplus session controls charging' if decision == 'external' else 'Planned solar window')
    assert entry_data['ev_ownership']['generic_ev'] is lease


@pytest.mark.parametrize('scenario', ['wait', 'price', 'blocked', 'blocked_grid_with_pv', 'valuable_export'])
def test_adopted_smart_wait_does_not_become_optimizer_policy_denial(monkeypatch, scenario):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    from power_sync.optimization.battery_optimizer import BatteryOptimizer
    from power_sync.optimization.ev_load_plan import EVChargePlan

    merge = _extract_coordinator_method('_merge_shared_opportunity')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, 'now', lambda: now)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    hass, entry = _Hass(profile_a_soc='40'), _Entry()
    profile = 'shared_ev_profile_a'
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now
    entry_data = hass.data['power_sync'][entry.entry_id]
    interval = timedelta(minutes=5)
    later = now + interval
    current = ev_planner.PlannedChargingWindow(now.isoformat(), later.isoformat(),
        'grid_offpeak', 6., .5, 8., 'optimizer')
    future = ev_planner.PlannedChargingWindow(later.isoformat(), (later + interval).isoformat(),
        'grid_offpeak', 6., .5, 8., 'optimizer')
    draft = ev_planner.ChargingPlan(profile, 40, 55, (later + interval).isoformat(), .5,
                                    windows=[current, future])
    pv = scenario in ('blocked_grid_with_pv', 'valuable_export')
    blocked_grid = scenario == 'blocked' or pv
    adopted = replace(draft, windows=[current, future] if blocked_grid else [future])
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
        _current_schedule=SimpleNamespace(last_updated=now),
        _adopted_smart_handover={profile: {'input_plan': draft, 'plan': adopted,
                                         'schedule_updated': now}})
    entry_data['optimization_coordinator'] = coordinator
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, '_get_solar_surplus_config', AsyncMock(return_value={}))
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    monkeypatch.setattr(executor, '_get_vehicle_soc', AsyncMock(return_value=40))
    monkeypatch.setattr(executor, '_resolve_effective_charger_capability', AsyncMock(return_value=None))
    start = AsyncMock(return_value=False)
    monkeypatch.setattr(executor, '_start_charging', start)
    settings = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile,
        target_soc=55, max_grid_price_cents=10.)
    state = executor.get_state(profile)
    state.current_plan = draft
    state.last_plan_update = ev_planner._ha_local_now_naive()
    try:
        asyncio.run(executor._evaluate_vehicle(profile, settings,
            {'battery_soc': 80, 'solar_power': 0, 'load_power': 1000, 'grid_power': 1000},
            12. if blocked_grid else 8.))
        start.assert_not_awaited()
        assert actions._shared_smart_intent(hass, entry, 'generic_ev',
                   {'active_logical_vehicle_id': profile}) is False
        if scenario == 'price':
            entry_data['_shared_opportunity_request'] = {
                'profile': profile, 'selection_changed': now, 'generation': 1,
                'mode': 'price_level_opportunity', 'decided_at': now,
                'power_kw': 4., 'min_power_kw': 1.4, 'allow_grid': True, 'allow_battery': False,
            }
        plan = EVChargePlan(vehicle_id=profile, max_power_kw=(6., 6.), energy_needed_kwh=.5,
                            charge_efficiency=1., allow_grid=(not pv, True),
                            allow_solar=(pv, False), allow_battery=(False, False),
                            window_source=('solar_surplus' if pv else 'grid_offpeak', 'grid_offpeak'))
        [intent] = merge(coordinator, [plan], [now, later])
        assert intent.max_power_kw == (6. if scenario == 'wait' or pv else 0., 6.)
        assert intent.opportunity_power_kw == (4. if scenario == 'price' else 0.)
        optimizer = BatteryOptimizer(capacity_wh=40_000, max_charge_w=0, max_discharge_w=0,
                                     interval_minutes=5, horizon_hours=1)
        result = optimizer.optimize(import_prices=[.12 if blocked_grid else .08, .10],
            export_prices=[.20 if scenario == 'valuable_export' else 0., 0.],
            solar_forecast=[6. if pv else 0., 0.], load_forecast=[0., 0.], current_soc=1., allow_grid_charge=False,
            schedule_timestamps=[now, later], ev_plan=[intent])
        assert result.feasible and not result.degraded and result.solver_used == 'highs'
        if scenario in ('wait', 'blocked_grid_with_pv'):
            assert result.ev_charge_by_vehicle_w[profile][:2] == pytest.approx([6000., 0.], abs=1)
            if pv:
                assert result.ev_source_by_vehicle_w[profile]['solar'][0] == pytest.approx(6000., abs=1)
                assert result.ev_source_by_vehicle_w[profile]['grid'][0] == 0
        elif scenario in ('blocked', 'valuable_export'):
            assert result.ev_charge_by_vehicle_w[profile][:2] == pytest.approx([0., 6000.], abs=1)
        else:
            assert result.lp_stats['ev_opportunity_solve_used'] is True
            assert result.ev_charge_by_vehicle_w[profile][0] == pytest.approx(4000., abs=1)
    finally:
        actions._smart_schedule_effective_authorizations.pop(entry.entry_id, None)


def test_smart_intent_transitions_request_reoptimization_once():
    from unittest.mock import Mock
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = datetime.now(timezone.utc)
    refresh = Mock()
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = SimpleNamespace(
        _enabled=True, _schedule_settings_reoptimization=refresh)
    actions._smart_schedule_effective_authorizations.clear()
    for allowed in (True, True, False, False, True):
        actions.record_smart_schedule_effective_authorization(
            entry, 'shared_ev_profile_a', allowed=allowed, source='solar_surplus', hass=hass)
    assert refresh.call_count == 3
    coordinator = hass.data['power_sync'][entry.entry_id]['optimization_coordinator']
    assert coordinator._smart_availability_generation == 3
    actions._smart_schedule_effective_authorizations.clear()


def test_selected_fresh_opportunity_enters_optimizer_without_smart_plan(monkeypatch):
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from power_sync.optimization.ev_load_plan import EVChargePlan
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    hass, entry = _Hass(), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    request = {'profile': 'shared_ev_profile_a', 'mode': 'price_level_opportunity',
               'generation': object(), 'selection_changed': selector.last_changed, 'decided_at': now,
               'power_kw': 4.0, 'min_power_kw': 1.4,
               'allow_grid': True, 'allow_battery': False}
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _pending_shared_opportunity=None)
    plans = merge(coordinator, None, [now, now + timedelta(minutes=5)])
    assert len(plans) == 1 and isinstance(plans[0], EVChargePlan)
    assert plans[0].vehicle_id == 'shared_ev_profile_a'
    assert plans[0].opportunity_power_kw == 4.0
    assert coordinator._pending_shared_opportunity is request
    selector.last_changed = now
    assert merge(coordinator, None, [now]) is None
    assert coordinator._pending_shared_opportunity is None
    selector.last_changed = request['selection_changed']
    request['decided_at'] = now - timedelta(seconds=91)
    assert merge(coordinator, None, [now]) is None
    assert coordinator._pending_shared_opportunity is None


def test_real_solver_opportunity_is_adopted_with_same_request(monkeypatch):
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    hass, entry = _Hass(), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    request = {'profile': 'shared_ev_profile_a', 'mode': 'solar_surplus',
               'generation': object(), 'selection_changed': selector.last_changed,
               'decided_at': now, 'power_kw': 4., 'min_power_kw': 1.4,
               'allow_grid': False, 'allow_battery': False}
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    timestamps = [now + timedelta(hours=i) for i in range(8)]
    plans = merge(coordinator, None, timestamps)
    coordinator._pending_ev_charge_plan = plans
    optimizer = optimizer_module.BatteryOptimizer(capacity_wh=40000, max_charge_w=14700,
        max_discharge_w=10000, max_grid_import_w=5000, backup_reserve=.05,
        interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(import_prices=[.1]*8, export_prices=[.05]*8,
        solar_forecast=[6.] + [0.]*7, load_forecast=[.5]*8,
        current_soc=1., schedule_timestamps=timestamps, allow_grid_charge=False, ev_plan=plans)
    assert result.lp_stats['ev_charge_now_joint']['adoptable']
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request
    assert coordinator._last_ev_charge_by_vehicle_w['shared_ev_profile_a'][0] == pytest.approx(4000, abs=1)
    from test_shared_loadpoint_action_guard import actions
    coordinator._enabled = True
    coordinator._config = SimpleNamespace(interval_minutes=60)
    coordinator._current_schedule = result.schedule
    coordinator._get_current_action = lambda: result.schedule.actions[0]
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    params = {'active_logical_vehicle_id': 'shared_ev_profile_a', 'owner_mode': 'solar_surplus',
              '_opportunity_generation': request['generation'], 'voltage': 230, 'phases': 1,
              'min_charge_amps': 6, 'max_charge_amps': 32}
    assert actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)


@pytest.mark.parametrize(('policy', 'soc', 'pv_kw', 'ev_kw'), [
    ('surplus', .85, 5.84, 4.73),
    ('surplus', .79, 5.84, 0.),
    ('surplus', .85, 2.2, 0.),  # Below the 1.44 kW minimum after house and buffer.
    ('economic', .85, 5.84, 0.),
])
@pytest.mark.parametrize('backend,physical', [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
def test_current_shared_solar_priority_without_vehicle_forecast(monkeypatch, policy, soc, pv_kw, ev_kw,
                                                                 backend, physical):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'solar_opportunistic_policy': policy,
                     'generic_charger_enabled': backend == 'generic',
                     'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac'}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    profile = 'shared_ev_profile_a'
    request = dict(profile=profile, mode='solar_surplus', generation=object(), decided_at=now,
                   selection_changed=selector.last_changed, solar_opportunistic_policy=policy,
                   power_kw=7.68, min_power_kw=1.44, allow_grid=False, allow_battery=False,
                   battery_floor_soc=.8, min_start_soc=.8)
    site = hass.data['power_sync'][entry.entry_id]
    site['_shared_opportunity_request'] = request
    site['solar_surplus_config'] = {'household_buffer_kw': .3}
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    timestamps = [now + timedelta(minutes=5*i) for i in range(12)]
    plans = merge(coordinator, None, timestamps)  # No SoC or future forecast.
    coordinator._pending_ev_charge_plan = plans
    optimizer = optimizer_module.BatteryOptimizer(capacity_wh=40000, max_charge_w=14700,
        max_discharge_w=10000, max_grid_import_w=10000, backup_reserve=.05,
        interval_minutes=5, horizon_hours=1)
    result = optimizer.optimize(import_prices=[.28]*12, export_prices=[0.]*12,
        solar_forecast=[pv_kw] + [0.]*11, load_forecast=[.81]*12,
        current_soc=soc, schedule_timestamps=timestamps, allow_grid_charge=False,
        native_ac_output_limit_w=10000, ev_plan=plans)
    assert result.feasible and not result.degraded
    series = result.ev_charge_by_vehicle_w[profile]
    assert series[0] == pytest.approx(ev_kw * 1000, abs=1)
    assert not any(series[1:])
    assert result.ev_source_by_vehicle_w[profile]['solar'][0] == pytest.approx(ev_kw * 1000, abs=1)
    assert result.ev_source_by_vehicle_w[profile]['grid'][0] == 0
    assert result.ev_source_by_vehicle_w[profile]['battery'][0] == 0
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request
    assert profile not in coordinator._joint_opportunistic_profiles
    coordinator._enabled = True
    coordinator._config = SimpleNamespace(interval_minutes=5)
    coordinator._current_schedule = result.schedule
    coordinator._get_current_action = lambda: result.schedule.actions[0]
    site['optimization_coordinator'] = coordinator
    params = dict(active_logical_vehicle_id=profile, owner_mode='solar_surplus', charger_type=backend,
                  _opportunity_generation=request['generation'], voltage=240, phases=1,
                  min_charge_amps=6, max_charge_amps=32)
    assert actions._shared_opportunity_handover_adopted(hass, entry, physical, params) is bool(ev_kw)


@pytest.mark.parametrize('valid', [True, False])
def test_joint_charge_now_adopts_only_verified_solve(monkeypatch, valid):
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    hass, entry = _Hass(), _Entry()
    vehicle_id = 'shared_ev_profile_a'
    request = {'profile': vehicle_id, 'mode': 'price_level_opportunity', 'generation': 'current'}
    plan = optimizer_module.EVChargePlan(
        vehicle_id=vehicle_id, max_power_kw=(0.0,) * 8, energy_needed_kwh=0.0,
        optional_capacity_kwh=4.0, opportunity_power_kw=4.0, charge_now=True,
        allow_battery=(False,) * 8,
    )
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(import_prices=[.08] * 8, export_prices=[.05] * 8,
        solar_forecast=[0.0] * 8, load_forecast=[.5] * 8, current_soc=1.,
        allow_grid_charge=False, ev_plan=[plan])
    assert result.ev_charge_by_vehicle_w[vehicle_id][0] > 0
    assert result.lp_stats['ev_charge_now_joint']['adoptable']
    assert not result.lp_stats['ev_opportunity_solve_used']
    if not valid:
        result.lp_stats['ev_charge_now_joint']['adoptable'] = False
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _pending_ev_charge_plan=[plan],
        _pending_shared_opportunity=request, _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    adopt(coordinator, result)
    if valid:
        assert coordinator._adopted_shared_opportunity['request'] is request
    else:
        assert coordinator._adopted_shared_opportunity is None


@pytest.mark.parametrize(('timing', 'value', 'current_w', 'next_w', 'priced'), [
    ('charge_now', None, 4000, 0, True), ('optimize_timing', None, 0, 4000, True),
    ('optimize_timing', {'fixed_cents': 1}, 0, 0, True),
    pytest.param('optimize_timing', None, 4000, 0, False, id='filled-amber-gap'),
])
def test_joint_price_forecast_through_real_coordinator_and_solver(monkeypatch, timing, value, current_w, next_w, priced):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    battery_optimizer = importlib.import_module('power_sync.optimization.battery_optimizer')
    price_level_projection = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', price_level_projection.build_price_level_projection)
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    timestamps = [now + timedelta(hours=i) for i in range(8)]
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'price_level_timing': timing}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    vehicle_id = 'shared_ev_profile_a'
    snapshot = price_level_projection.PriceLevelVehicleSnapshot(
        vehicle_id, 'generic_ev', 'Car A', 94, 'home', True, 100, 4000, True, 60,
        options=(('min_power_w', 1400), ('opportunistic_value', value)),
    )
    executor = SimpleNamespace(_get_settings=lambda: {'enabled': True, 'opportunity_price_cents': 30},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    prices = [.25, .02] + [.6] * 6
    priced_slots = [True, priced] + [True] * 6
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=prices, _price_timestamps=lambda _: timestamps,
        _last_priced_import_mask=priced_slots,
        _config=SimpleNamespace(interval_minutes=60), _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    projection = asyncio.run(build(coordinator, 8))
    plan, = projection.joint_price_plans
    assert projection.joint_selector == (vehicle_id, 'sensor.connected_vehicle', selector.last_changed)
    request = {'profile': vehicle_id, 'mode': 'price_level_opportunity', 'generation': object(),
               'price_level_timing': timing,
               'selection_changed': selector.last_changed, 'decided_at': now,
               'price_cents': 25., 'allow_grid': True, 'allow_battery': False, 'power_kw': 4., 'min_power_kw': 1.4}
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    plans = merge(coordinator, [plan], timestamps)
    assert plans[0].price_battery_priority_now
    coordinator._pending_ev_charge_plan = plans
    optimizer = battery_optimizer.BatteryOptimizer(interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(import_prices=prices, export_prices=[0.0] * 8,
        solar_forecast=[0.0] * 8, load_forecast=[0.0] * 8, current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=plans,
        schedule_timestamps=timestamps, price_valid_slots=priced_slots)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle_id][:2] == pytest.approx([current_w, next_w], abs=1)
    assert plan.max_power_kw == (0., 4. if priced else 0.) + (0.,) * 6
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request


def test_disabled_price_level_cannot_create_projection(monkeypatch):
    from test_ev_price_level_ownership import ev_planner
    from unittest.mock import AsyncMock
    build = _extract_coordinator_method('_build_price_level_projection')
    projection_class = importlib.import_module('power_sync.optimization.price_level_projection').PriceLevelProjection
    monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', projection_class)
    executor = SimpleNamespace(_get_settings=lambda: {'enabled': False}, collect_projection_snapshots=AsyncMock())
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    projection = asyncio.run(build(SimpleNamespace(), 4))
    executor.collect_projection_snapshots.assert_not_awaited()
    assert not projection.joint_price_plans
    assert not any(projection.expected_w)


def test_joint_projection_drops_stale_shared_snapshot_without_dropping_other_ev(monkeypatch):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    hass, entry = _Hass(), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)

    async def snapshots():
        await asyncio.sleep(0)
        selector.state = 'unavailable'
        selector.last_changed = now
        return [
            module.PriceLevelVehicleSnapshot(vehicle, physical, 'Car', 20, 'home', True,
                90, 4000, True, 60, options=(('min_power_w', 1400),))
            for vehicle, physical in [('shared_ev_profile_a', 'generic_ev'), ('independent', 'independent')]
        ]

    executor = SimpleNamespace(_get_settings=lambda: {'enabled': True},
        collect_projection_snapshots=snapshots, is_grid_charging_blocked_at=lambda _: False)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=[.02] * 8,
        _price_timestamps=lambda n: [now + timedelta(hours=i) for i in range(n)],
        _config=SimpleNamespace(interval_minutes=60))
    projection = asyncio.run(build(coordinator, 8))
    assert not projection.joint_price_plans and not projection.joint_solar_plans
    assert set(projection.expected_by_loadpoint) == {'independent'}
    assert projection.expected_w[0] == pytest.approx(4000)
    assert all(window.vehicle_id == 'independent' for window in projection.windows)


def test_joint_projection_keeps_pre_discovery_settings_for_publication_check(monkeypatch):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    live = hass.data['power_sync'][entry.entry_id]
    raw_settings = {'enabled': True}
    live['automation_store'] = SimpleNamespace(_data={'price_level_charging': raw_settings})
    before = module.shared_forecast_settings_snapshot(entry, live)

    async def snapshots():
        await asyncio.sleep(0)
        raw_settings['enabled'] = False
        return [module.PriceLevelVehicleSnapshot('shared_ev_profile_a', 'generic_ev', 'Car',
                 20, 'home', True, 90, 4000, True, 60, options=(('min_power_w', 1400),))]

    executor = SimpleNamespace(_get_settings=lambda: dict(raw_settings),
        collect_projection_snapshots=snapshots, is_grid_charging_blocked_at=lambda _: False)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=[.02] * 8,
        _price_timestamps=lambda n: [now + timedelta(hours=i) for i in range(n)],
        _config=SimpleNamespace(interval_minutes=60))

    projection = asyncio.run(build(coordinator, 8))

    assert projection.joint_price_plans
    assert projection.shared_forecast_settings == before
    assert projection.shared_forecast_settings != module.shared_forecast_settings_snapshot(entry, live)


@pytest.mark.parametrize(('battery_soc', 'solar_enabled', 'parallel', 'expected_solar_w'), [
    (.65, True, False, 3500), (.30, True, False, 0), (.65, False, False, 0),
    (.30, True, True, 2000),
])
def test_future_solar_can_charge_when_price_recovery_ceases_to_be_eligible(
    monkeypatch, battery_soc, solar_enabled, parallel, expected_solar_w,
):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    timestamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': solar_enabled, 'household_buffer_kw': .5,
                                 'home_battery_minimum': 50, 'allow_parallel_charging': parallel,
                                 'max_battery_charge_rate_kw': 1.5},
    })
    vehicle = 'shared_ev_profile_a'
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 39, 'home', True, 100, 4000, True, battery_soc * 100,
        options=(('min_power_w', 1400),),
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': True, 'recovery_soc': 40, 'recovery_price_cents': 15,
                               'opportunity_price_cents': 5, 'home_battery_minimum': 20},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    # Smart's 4¢ hour takes the car across 40% SoC. The next tariff (12¢)
    # can only serve recovery, so PV must use Solar's policy.
    prices = [.60, .04, .12, .60]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _last_display_import_prices=prices,
        _price_timestamps=lambda _: timestamps, _config=SimpleNamespace(interval_minutes=60))
    projection = asyncio.run(build(coordinator, 4))
    candidates = (*projection.joint_price_plans, *projection.joint_solar_plans)
    coordinator._canonical_ev_loadpoint_ids = lambda ids: {key: 'generic_ev' for key in ids}
    smart = module.EVChargePlan(vehicle_id=vehicle, max_power_kw=(0., 4., 0., 0.),
        energy_needed_kwh=4., deadline_requirements=((1, 4.),), min_power_kw=1.4,
        charge_efficiency=1., allow_battery=(False,) * 4)
    plans = _extract_coordinator_method('_admit_joint_price_plans')(coordinator, [smart], candidates)
    assert len(plans) == 1
    optimizer = module.BatteryOptimizer(interval_minutes=60, horizon_hours=4,
        max_charge_w=0, max_discharge_w=0, backup_reserve=.05)
    result = optimizer.optimize(import_prices=prices, export_prices=[0.] * 4,
        solar_forecast=[0., 0., 4., 0.], load_forecast=[0.] * 4, current_soc=battery_soc,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=plans, schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle] == pytest.approx([0., 4000., expected_solar_w, 0.], abs=1)
    assert result.grid_import_w[2] == pytest.approx(0., abs=1)


@pytest.mark.parametrize(('price', 'pv_kw', 'soc', 'parallel', 'expected_kw', 'grid_kw'), [
    (.12, 3.0, .65, False, 2.0, 0.0),   # viable Solar above the ordinary cutoff
    (.12, 2.0, .65, False, 4.0, 2.5),   # Solar below minimum: independent recovery
    (.12, 0.0, .65, False, 4.0, 4.0),   # no PV: keep independently eligible Price
    (.12, 3.0, .30, False, 4.0, 1.5),   # home-battery SoC blocks Solar but not Price
    (.12, 3.0, .30, True, 4.0, 1.5),    # parallel reserve leaves less than minimum
    (.12, 4.5, .30, True, 2.0, 0.0),    # parallel reserve leaves enough for Solar
    (.05, 3.0, .65, False, 4.0, 1.5),   # ordinary cutoff: supplement partial PV
    (.05, 5.0, .65, False, 4.0, 0.0),   # ordinary cutoff: Solar sustains the maximum
    (.16, 3.0, .65, False, 2.0, 0.0),   # neither Price-Level cutoff qualifies
])
@pytest.mark.parametrize('with_departure', [False, True])
def test_future_surplus_priority_respects_independent_price_eligibility(
    monkeypatch, price, pv_kw, soc, parallel, expected_kw, grid_kw, with_departure,
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    timestamps = [now + timedelta(minutes=5 * i) for i in range(12)]
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    hass.data['power_sync'][entry.entry_id]['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': True, 'household_buffer_kw': .5,
                                 'home_battery_minimum': 50, 'allow_parallel_charging': parallel,
                                 'max_battery_charge_rate_kw': 1.5},
    })
    vehicle = 'shared_ev_profile_a'
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 39, 'home', True, 100, 4000, True, soc * 100,
        options=(('min_power_w', 1400),),
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': True, 'recovery_soc': 40, 'recovery_price_cents': 15,
                               'opportunity_price_cents': 5, 'home_battery_minimum': 20},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    prices = [.60, price, *([.60] * 9), .02 if with_departure else .60]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _last_display_import_prices=prices,
        _price_timestamps=lambda _: timestamps, _config=SimpleNamespace(interval_minutes=5))
    projection = asyncio.run(build(coordinator, len(timestamps)))
    plan, = (*projection.joint_price_plans, *projection.joint_solar_plans)
    if with_departure:
        # Give Smart a separate late window. Remove future Price/Solar from
        # that interval so its delivery must come from the actual Smart lane.
        plan = replace(plan, max_power_kw=(*plan.max_power_kw[:-1], 0.0))
        smart = module.EVChargePlan(vehicle_id=vehicle, max_power_kw=(0.,) * 11 + (4.,),
            energy_needed_kwh=.30, deadline_requirements=((11, .30),), min_power_kw=1.4,
            charge_efficiency=1., allow_battery=(False,) * 12)
        coordinator._canonical_ev_loadpoint_ids = lambda ids: {key: 'generic_ev' for key in ids}
        plan, = _extract_coordinator_method('_admit_joint_price_plans')(coordinator, [smart], [plan])
    result = module.BatteryOptimizer(interval_minutes=5, horizon_hours=1, capacity_wh=40_000,
        max_charge_w=6000 if with_departure else 0, max_discharge_w=6000 if with_departure else 0,
        backup_reserve=.05).optimize(
            import_prices=prices, export_prices=[0.] * 12,
            solar_forecast=[0., pv_kw, *([0.] * 10)], load_forecast=[.5] * 12,
            current_soc=soc, allow_grid_charge=False, allow_battery_export=False,
            prevent_simultaneous_grid_flow=True, ev_plan=plan, schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle][:2] == pytest.approx([0., expected_kw * 1000], abs=1)
    sources = result.ev_source_by_vehicle_w[vehicle]
    assert sum(sources[source][1] for source in ('solar', 'grid', 'battery')) == pytest.approx(
        expected_kw * 1000, abs=1,
    )
    if not with_departure or grid_kw == 0.0:
        assert sources['grid'][1] == pytest.approx(grid_kw * 1000, abs=1)
        assert sources['solar'][1] == pytest.approx((expected_kw - grid_kw) * 1000, abs=1)
    if with_departure:
        # With the normal five-minute duration, the selected independent AC
        # kWh counts just once against the .30 kWh AC departure requirement.
        assert sum(result.ev_charge_by_vehicle_w[vehicle]) / 12_000 >= .30 - 1e-6
        if expected_kw == 2.0:
            assert result.ev_charge_by_vehicle_w[vehicle][-1] == pytest.approx(1600, abs=1)
        if price == .12 and expected_kw == 2.0:
            # PV left after house and EV returns to the home battery rather
            # than supplementing the EV with stored energy or grid power.
            assert sources['battery'][1] == pytest.approx(0., abs=1)
            assert result.schedule.charge_w[1] == pytest.approx((pv_kw - .5 - expected_kw) * 1000, abs=1)
            assert result.schedule.discharge_w[1] == pytest.approx(0., abs=1)


@pytest.mark.parametrize(('price', 'soc', 'expected_w', 'grid_w'), [
    (.04, .65, 2000, 0),   # Ordinary Price eligible by tariff, blocked by its floor.
    (.12, .65, 2000, 0),   # Recovery-only tariff; same independent Solar outcome.
    (.04, .90, 4000, 1500),  # Price floor satisfied, so partial PV can be supplemented.
    (.04, .30, 0, 0),      # Below both floors: do not invent a Solar exception.
])
def test_priority_solar_does_not_inherit_price_battery_floor(
    monkeypatch, price, soc, expected_w, grid_w,
):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    timestamps = [now + timedelta(minutes=5 * i) for i in range(12)]
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    hass.data['power_sync'][entry.entry_id]['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': True, 'household_buffer_kw': .5,
                                 'home_battery_minimum': 50, 'allow_parallel_charging': False},
    })
    vehicle = 'shared_ev_profile_a'
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 39, 'home', True, 100, 4000, True, soc * 100,
        options=(('min_power_w', 1400),),
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': True, 'recovery_soc': 40, 'recovery_price_cents': 15,
                               'opportunity_price_cents': 5, 'home_battery_minimum': 80},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    prices = [.60, price, *([.60] * 10)]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _last_display_import_prices=prices,
        _price_timestamps=lambda _: timestamps, _config=SimpleNamespace(interval_minutes=5))
    plan, = asyncio.run(build(coordinator, len(timestamps))).joint_price_plans
    result = module.BatteryOptimizer(interval_minutes=5, horizon_hours=1,
        max_charge_w=0, max_discharge_w=0, backup_reserve=.05).optimize(
            import_prices=prices, export_prices=[0.] * 12,
            solar_forecast=[0., 3., *([0.] * 10)], load_forecast=[.5] * 12, current_soc=soc,
            allow_grid_charge=False, allow_battery_export=False,
            prevent_simultaneous_grid_flow=True, ev_plan=plan, schedule_timestamps=timestamps)

    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle][:2] == pytest.approx([0., expected_w], abs=1)
    sources = result.ev_source_by_vehicle_w[vehicle]
    assert sources['grid'][1] == pytest.approx(grid_w, abs=1)
    assert sources['solar'][1] == pytest.approx(expected_w - grid_w, abs=1)


@pytest.mark.parametrize('import_price', [.04, .12])
@pytest.mark.parametrize(('export_price', 'expected_w'), [(.05, 3500), (.40, 0)])
def test_economic_solar_keeps_its_own_forecast_policy_in_price_slots(
    monkeypatch, import_price, export_price, expected_w,
):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    timestamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'solar_opportunistic_policy': 'economic',
                     'price_level_timing': 'optimize_timing'}
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    hass.data['power_sync'][entry.entry_id]['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': True, 'household_buffer_kw': .5,
                                 'home_battery_minimum': 50, 'allow_parallel_charging': False},
    })
    vehicle = 'shared_ev_profile_a'
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 39, 'home', True, 100, 4000, True, 65,
        options=(('min_power_w', 1400),),
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': True, 'recovery_soc': 40, 'recovery_price_cents': 15,
                               'opportunity_price_cents': 5, 'home_battery_minimum': 80},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    prices = [.60, import_price, .60, .60]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _last_display_import_prices=prices,
        _price_timestamps=lambda _: timestamps, _config=SimpleNamespace(interval_minutes=60))
    projection = asyncio.run(build(coordinator, 4))
    plan, = projection.joint_price_plans
    assert plan.max_power_kw == (0., 4., 4., 4.)
    result = module.BatteryOptimizer(interval_minutes=60, horizon_hours=4,
        max_charge_w=0, max_discharge_w=0, backup_reserve=.05).optimize(
            import_prices=prices, export_prices=[0., export_price, 0., 0.],
            solar_forecast=[0., 4., 0., 0.], load_forecast=[0.] * 4, current_soc=.65,
            allow_grid_charge=False, allow_battery_export=False,
            prevent_simultaneous_grid_flow=True, ev_plan=plan, schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle] == pytest.approx([0., expected_w, 0., 0.], abs=1)
    assert result.ev_source_by_vehicle_w[vehicle]['solar'][1] == pytest.approx(expected_w, abs=1)
    assert result.grid_import_w[1] == pytest.approx(0., abs=1)


@pytest.mark.parametrize('owner', [None, 'smart_schedule', 'manual_stop'])
@pytest.mark.parametrize('mode', ['price', 'solar'])
@pytest.mark.parametrize(('soc', 'headroom_ac', 'later_w'), [(94, 4., 2000), (95, 3. / .9, 0)])
def test_shared_smart_departure_and_future_opportunity_share_one_headroom(monkeypatch, mode, soc, headroom_ac, later_w, owner):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    admit = _extract_coordinator_method('_admit_joint_price_plans')
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    timestamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    vehicle = 'shared_ev_profile_a'
    hass.data['power_sync'][entry.entry_id]['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': mode == 'solar', 'household_buffer_kw': 0},
    })
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', soc, 'home', True, 100, 4000, True, 60, blocked_by=owner,
        options=(('min_power_w', 1400), ('solar_charging_enabled', True)),
    )
    executor = SimpleNamespace(
        _get_settings=lambda: {'enabled': mode == 'price', 'opportunity_price_cents': 10},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    prices = [.15, .60, .02, .60]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=prices, _price_timestamps=lambda _: timestamps,
        _config=SimpleNamespace(interval_minutes=60))
    coordinator._canonical_ev_loadpoint_ids = lambda ids: {
        key: 'generic_ev' if key in (vehicle, 'generic_ev') else key for key in ids
    }
    projection = asyncio.run(build(coordinator, 4))
    candidates = (*projection.joint_price_plans, *projection.joint_solar_plans)
    if owner == 'manual_stop':
        # Clearing an automatic forecast reservation must not clear a manual stop.
        assert not candidates
        return
    assert len(candidates) == 1 and candidates[0].max_power_kw[2] == 4.
    # 2 AC kWh required before departure; the later slot must fit the
    # remaining physical headroom at or above the same charger's minimum.
    smart = optimizer_module.EVChargePlan(
        vehicle_id=vehicle, max_power_kw=(4., 0., 0., 0.), energy_needed_kwh=2.,
        deadline_requirements=((1, 2.),), min_power_kw=1.4,
        charge_efficiency=1., physical_energy_cap_kwh=headroom_ac,
        allow_battery=(False,) * 4,
    )
    plans = merge(coordinator, admit(coordinator, [smart], candidates), timestamps)
    assert len(plans) == 1
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=4)
    result = optimizer.optimize(import_prices=prices, export_prices=[0.] * 4,
        solar_forecast=[0., 0., 4., 0.] if mode == 'solar' else [0.] * 4,
        load_forecast=[0.] * 4, current_soc=1., allow_grid_charge=False,
        allow_battery_export=False, ev_plan=plans, schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle] == pytest.approx([2000, 0, later_w, 0], abs=1)
    if mode == 'solar':
        assert result.grid_import_w[2] == pytest.approx(0, abs=1)


@pytest.mark.parametrize(('mode', 'value', 'target_kwh', 'opportunity_w'), [
    ('price', 10, 6., 0), ('price', 35, 6., 4000), ('solar', 10, 6., 4000),
    ('price', 35, 2., 4000), ('solar_without_pv', 35, 6., 0),
    ('unproven_price', 35, 6., 0),
])
@pytest.mark.parametrize('opportunity_slot', [0, 1])
def test_predeparture_opportunity_is_selected_without_smart_deadline_pressure(
    monkeypatch, mode, value, target_kwh, opportunity_w, opportunity_slot,
):
    from unittest.mock import AsyncMock
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    if mode == 'unproven_price':
        solve = battery._solve_lp_highs

        def without_verified_selection(*args, **kwargs):
            if kwargs.get('solve_role') == 'ev_independent_opportunity':
                return SimpleNamespace(success=False)
            return solve(*args, **kwargs)

        monkeypatch.setattr(battery, '_solve_lp_highs', without_verified_selection)
    price_enabled = mode in {'price', 'unproven_price'}
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    admit = _extract_coordinator_method('_admit_joint_price_plans')
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', projection_module.PriceLevelProjection)
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    timestamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'price_level_timing': 'optimize_timing',
                     'solar_opportunistic_policy': 'economic'}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    vehicle = 'shared_ev_profile_a'
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={
        'solar_surplus_config': {'enabled': not price_enabled, 'household_buffer_kw': 0,
                                 'home_battery_minimum': 50},
    })
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 39, 'home', True, 100, 4000, True, 60,
        options=(('min_power_w', 1400), ('opportunistic_value', {'fixed_cents': value})),
    )
    executor = SimpleNamespace(
        _get_settings=lambda: {'enabled': price_enabled, 'recovery_soc': 40,
                               'recovery_price_cents': 15, 'opportunity_price_cents': 5},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    prices = [.60, .60, .04, .60]
    prices[opportunity_slot] = .12  # Above Smart's cap, below recovery, above ordinary cutoff.
    solar = [0.] * 4
    if mode == 'solar':
        solar[opportunity_slot] = 4.
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=prices, _price_timestamps=lambda _: timestamps,
        _config=SimpleNamespace(interval_minutes=60), _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    coordinator._canonical_ev_loadpoint_ids = lambda ids: {key: 'generic_ev' for key in ids}
    projection = asyncio.run(build(coordinator, 4))
    candidates = (*projection.joint_price_plans, *projection.joint_solar_plans)
    assert len(candidates) == 1 and candidates[0].max_power_kw[0] == 0.
    request = None
    if opportunity_slot == 0:
        request = {'profile': vehicle, 'mode': 'price_level_recovery' if price_enabled else 'solar_surplus',
                   'generation': object(), 'selection_changed': selector.last_changed, 'decided_at': now,
                   'price_level_timing': 'optimize_timing', 'solar_opportunistic_policy': 'economic',
                   'allow_grid': price_enabled, 'allow_battery': False, 'power_kw': 4., 'min_power_kw': 1.4,
                   'min_start_soc': .50 if not price_enabled else .20}
        data['_shared_opportunity_request'] = request
    # Smart's grid price cap is 10¢/kWh; only the 4¢ slot can serve its target.
    smart = battery.EVChargePlan(vehicle_id=vehicle, max_power_kw=(0., 0., 4., 0.),
        energy_needed_kwh=target_kwh, deadline_requirements=((2, target_kwh),), min_power_kw=1.4,
        charge_efficiency=1., allow_battery=(False,) * 4)
    plans = merge(coordinator, admit(coordinator, [smart], candidates), timestamps)
    assert len(plans) == 1
    coordinator._pending_ev_charge_plan = plans
    optimizer = battery.BatteryOptimizer(interval_minutes=60, horizon_hours=4,
        max_charge_w=0, max_discharge_w=0, backup_reserve=.05)
    result = optimizer.optimize(import_prices=prices, export_prices=[0.] * 4,
        solar_forecast=solar, load_forecast=[0.] * 4, current_soc=.60,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=plans,
        schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    smart_w = min(4000., max(0., target_kwh * 1000 - opportunity_w))
    if mode == 'price' and value == 35:
        # The 4¢ slot is independently eligible for Price after recovery.
        # Its extra energy is not cut off at the Smart target and is not a
        # Smart window, even though it contributes to the departure minimum.
        assert not result.ev_smart_overlap_slots[vehicle][2]
        smart_w = 4000.
    expected_w = [0., 0., smart_w, 0.]
    expected_w[opportunity_slot] = opportunity_w
    assert result.ev_charge_by_vehicle_w[vehicle] == pytest.approx(expected_w, abs=1)
    if not price_enabled:
        assert result.grid_import_w[opportunity_slot] == pytest.approx(0, abs=1)
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([
        max(0., target_kwh - (opportunity_w + smart_w) / 1000),
    ])
    assert result.lp_stats['ev_independent_opportunity'] == (
        'unproven' if mode == 'unproven_price' else 'verified'
    )
    adopt(coordinator, result)
    if request is not None and mode != 'unproven_price':
        assert coordinator._adopted_shared_opportunity['request'] is request
    else:
        assert coordinator._adopted_shared_opportunity is None


@pytest.mark.parametrize(('mode', 'target_kwh', 'later_smart_w'), [
    ('price', 2., 0.), ('solar', 2., 0.), ('price_recovery', 6., 2000.),
])
def test_live_priority_credits_current_delivery_before_planning_smart_departure(
    monkeypatch, mode, target_kwh, later_smart_w,
):
    from test_shared_loadpoint_action_guard import _Hass, _Entry

    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    plans_module = importlib.import_module('power_sync.optimization.ev_load_plan')

    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    timestamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    vehicle = 'shared_ev_profile_a'
    price = mode != 'solar'
    recovery = mode == 'price_recovery'
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={'solar_surplus_config': {
        'enabled': not price, 'household_buffer_kw': 0,
    }})
    request = {'profile': vehicle, 'mode': 'price_level_recovery' if price else 'solar_surplus',
               'generation': object(), 'selection_changed': selector.last_changed, 'decided_at': now,
               'power_kw': 4., 'min_power_kw': 1.4, 'allow_grid': price, 'allow_battery': False}
    data['_shared_opportunity_request'] = request
    subject = SimpleNamespace(hass=hass, config_entry=entry, _config=SimpleNamespace(interval_minutes=60),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    smart = battery.EVChargePlan(vehicle_id=vehicle, max_power_kw=(0., 0., 4., 0.),
        energy_needed_kwh=target_kwh, deadline_requirements=((2, target_kwh),), min_power_kw=1.4,
        charge_efficiency=1., allow_grid=(False,) * 4, allow_battery=(False,) * 4)
    opportunity = battery.EVChargePlan(vehicle_id=vehicle,
        max_power_kw=(0., 4., 0., 0.) if recovery else (0., 0., 0., 4.),
        price_soc_gate=(0, -1, 0, 0) if recovery else (), recovery_threshold_kwh=2. if recovery else 0.,
        energy_needed_kwh=0., optional_capacity_kwh=8., optional_value_per_ac_kwh=.35 if recovery else .01,
        charge_efficiency=1., allow_grid=(price,) * 4, allow_battery=(False,) * 4)
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    plans = merge(subject, [plans_module.merge_deadline_opportunity(smart, opportunity)], timestamps)
    subject._pending_ev_charge_plan = plans
    result = battery.BatteryOptimizer(interval_minutes=60, horizon_hours=4, max_charge_w=0,
        max_discharge_w=0).optimize(import_prices=[.12, .12 if recovery else .4, .4, .4],
        export_prices=[.3, 0., .01, 0.], solar_forecast=[0. if price else 4., 0., 4., 0.],
        load_forecast=[0.] * 4, current_soc=.60, allow_grid_charge=False,
        allow_battery_export=False, ev_plan=plans, schedule_timestamps=timestamps)

    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle] == pytest.approx([4000., 0., later_smart_w, 0.], abs=1)
    assert result.ev_source_by_vehicle_w[vehicle]['grid' if price else 'solar'][0] == pytest.approx(4000.)
    assert result.lp_stats['ev_smart_shortfalls_kwh'] == pytest.approx([0.])
    assert result.lp_stats['ev_charge_now_joint']['adoptable'] is True
    adopt(subject, result)
    assert subject._adopted_shared_opportunity['request'] is request


@pytest.mark.parametrize(('policy', 'expected', 'ceiling'), [
    ('economic', [0, 4, 0], None), ('surplus', [4, 0, 0], None),
    ('economic', [0, 0, 4], 5), ('surplus', [0, 0, 4], 5),
])
def test_solar_only_uses_full_soc_headroom_and_never_buys_cheap_grid(monkeypatch, policy, expected, ceiling):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    timestamps = [now + timedelta(hours=i) for i in range(8)]
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'solar_opportunistic_policy': policy}
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=1)
    vehicle = 'shared_ev_profile_a'
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={'solar_surplus_config': {
        'enabled': True, 'home_battery_minimum': 20, 'household_buffer_kw': 0,
    }})
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle, 'generic_ev', 'Car A', 94, 'home', True, 100, 4000, True, 60,
        options=(('min_power_w', 1400), ('solar_charging_enabled', True)),
    )
    executor = SimpleNamespace(_get_settings=lambda: {'enabled': False},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    prices = [.4, .4, .01] + [.4] * 5
    coordinator = SimpleNamespace(hass=hass, config_entry=entry,
        _last_display_import_prices=prices, _price_timestamps=lambda _: timestamps,
        _config=SimpleNamespace(interval_minutes=60), _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    if ceiling is not None:
        data['automation_store']._data['solar_surplus_config']['max_export_price_cents'] = ceiling
        coordinator._last_display_export_prices = [.50, .10, .05] + [.0] * 5
    projection = asyncio.run(build(coordinator, 8))
    assert not projection.joint_price_plans
    plan, = projection.joint_solar_plans
    assert plan.max_power_kw[0] == 0  # Forecast alone cannot start the charger.
    assert plan.optional_capacity_kwh == pytest.approx(3.6)
    if ceiling is not None:
        assert plan.max_power_kw[:3] == (0., 0., 4.)
        coordinator._pending_ev_charge_plan = [plan]
        result = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=8).optimize(
            import_prices=prices, export_prices=coordinator._last_display_export_prices,
            solar_forecast=[4., 4., 4.] + [0.] * 5, load_forecast=[0.] * 8, current_soc=1.,
            allow_grid_charge=False, allow_battery_export=False, ev_plan=[plan],
            schedule_timestamps=timestamps,
        )
        assert result.feasible and not result.degraded
        assert result.ev_charge_by_vehicle_w[vehicle][:3] == pytest.approx([1000 * x for x in expected], abs=1)
        assert result.ev_source_by_vehicle_w[vehicle]['grid'] == pytest.approx([0.] * 8)
        adopt(coordinator, result)
        assert coordinator._adopted_shared_opportunity is None
        return
    request = {'profile': vehicle, 'mode': 'solar_surplus', 'generation': object(),
               'selection_changed': selector.last_changed, 'decided_at': now,
               'allow_grid': False, 'allow_battery': False, 'power_kw': 4., 'min_power_kw': 1.4}
    data['_shared_opportunity_request'] = request
    plans = merge(coordinator, [plan], timestamps)
    coordinator._pending_ev_charge_plan = plans
    optimizer = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=8)
    result = optimizer.optimize(import_prices=prices, export_prices=[.5, .05] + [0.] * 6,
        solar_forecast=[4., 4.] + [0.] * 6, load_forecast=[0.] * 8, current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=plans,
        schedule_timestamps=timestamps)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle][:3] == pytest.approx([1000 * x for x in expected], abs=1)
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request


@pytest.mark.parametrize(('backend', 'loadpoint'), [('generic', 'generic_ev'), ('sigenergy', 'sigenergy_charger')])
@pytest.mark.parametrize('blocked', [None, 'manual_stop', 'battery_floor', 'unplugged', 'price_level'])
def test_unshared_solar_surplus_forecast_never_grants_dispatch(monkeypatch, backend, loadpoint, blocked):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    shared_module = importlib.import_module('power_sync.automations.shared_loadpoint')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    monkeypatch.setattr(shared_module, 'binding_for_entry', lambda _: None)
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'sigenergy_charger_type': 'evac'}
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={'solar_surplus_config': {
        'enabled': True, 'home_battery_minimum': 30, 'household_buffer_kw': 0,
        'max_export_price_cents': 5,
    }})
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        loadpoint, loadpoint, 'Car', 25 if blocked == 'price_level' else 94, 'home', blocked != 'unplugged',
        20 if blocked == 'battery_floor' else 90, 4000, True, 60,
        options=(('min_power_w', 1400), ('charger_type', backend)),
        blocked_by='manual_stop' if blocked == 'manual_stop' else None,
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': blocked == 'price_level', 'opportunity_price_cents': 20},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    timestamps = [datetime(2026, 8, 21, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(4)]
    imports, exports = [.40, .40, .10, .40], [.02, .10, .05, .02]
    subject = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _last_display_import_prices=imports, _last_display_export_prices=exports,
        _config=SimpleNamespace(interval_minutes=60), _price_timestamps=lambda _: timestamps,
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    projection = asyncio.run(build(subject, 4))
    assert projection.joint_selector is None and not projection.joint_price_plans
    if blocked:
        assert not projection.joint_solar_plans
        if blocked == 'price_level':
            assert any(projection.expected_by_loadpoint[loadpoint])
        return
    plan, = projection.joint_solar_plans
    assert plan.forecast_only and plan.max_power_kw == (0., 0., 4., 4.)
    subject._pending_ev_charge_plan = [plan]
    result = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=4).optimize(
        import_prices=imports, export_prices=exports, solar_forecast=[4., 4., 4., 0.],
        load_forecast=[0.] * 4, current_soc=1., allow_grid_charge=True,
        allow_battery_export=False, ev_plan=[plan], schedule_timestamps=timestamps,
    )
    assert result.feasible and result.ev_charge_by_vehicle_w[loadpoint] == pytest.approx([0., 0., 4000., 0.])
    assert result.ev_source_by_vehicle_w[loadpoint]['grid'] == pytest.approx([0.] * 4)
    assert result.ev_source_by_vehicle_w[loadpoint]['battery'] == pytest.approx([0.] * 4)
    _extract_coordinator_method('_adopt_solved_ev_series')(subject, result)
    assert subject._last_ev_charge_by_vehicle_w is None and subject._adopted_shared_opportunity is None


@pytest.mark.parametrize(('backend', 'no_grid', 'shared'), [
    ('generic', False, False), ('sigenergy', True, False), ('generic', False, True),
])
def test_scheduled_charging_uses_retail_slots_but_grants_no_directive(monkeypatch, backend, no_grid, shared):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry
    from unittest.mock import AsyncMock

    projection_module = importlib.import_module('power_sync.optimization.price_level_projection')
    shared_module = importlib.import_module('power_sync.automations.shared_loadpoint')
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', projection_module.build_price_level_projection)
    monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', projection_module.PriceLevelProjection)
    if not shared:
        monkeypatch.setattr(shared_module, 'binding_for_entry', lambda _: None)
    monkeypatch.setattr(_ha_dt, 'as_local', lambda value: value, raising=False)
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, 'sigenergy_charger_type': 'evac'}
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={'scheduled_charging': {
        'enabled': True, 'start_time': '23:30', 'end_time': '03:00',
        'max_price_cents': 30, 'no_grid_import': no_grid, 'preserve_home_battery': not no_grid,
    }})
    loadpoint = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    vehicle_id = 'shared_ev_profile_a' if shared else loadpoint
    if shared:
        hass.states.get('sensor.connected_vehicle').last_changed = datetime(2026, 8, 21, tzinfo=timezone.utc)
    snapshot = projection_module.PriceLevelVehicleSnapshot(
        vehicle_id, vehicle_id, 'Car', 50, 'home', True, 90, 4000, True, 60,
        options=(('min_power_w', 1400), ('charger_type', backend), ('solar_charging_enabled', False)),
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': False},
        collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    stamps = [datetime(2026, 8, 21, 23, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(5)]
    imports = [.30, .01, .45, .05, .10]
    subject = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _last_display_import_prices=imports, _last_priced_import_mask=[True, False, True, True, True],
        _config=SimpleNamespace(interval_minutes=60), _price_timestamps=lambda _: stamps)
    projection = asyncio.run(build(subject, 5))
    plans = getattr(projection, 'independent_mode_plans', None)
    assert plans and len(plans) == 1
    plan = plans[0]
    assert plan.forecast_only and plan.max_power_kw == (2., 0., 0., 4., 0.)
    assert all(plan.preserve_home_battery) is not no_grid
    assert any(plan.allow_battery) is no_grid
    assert any(plan.allow_grid) is not no_grid
    mode_demand = importlib.import_module('power_sync.optimization.ev_mode_demand')
    assert mode_demand.admit_independent_mode_plans(
        [], plans, reserved=['active_smart_profile'], canonicalize=lambda ids: dict.fromkeys(ids, loadpoint),
    ) == []
    subject._pending_ev_charge_plan = mode_demand.admit_independent_mode_plans(
        [], plans, reserved=[], canonicalize=lambda ids: dict.fromkeys(ids, loadpoint),
    )
    result = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=5).optimize(
        import_prices=imports, export_prices=[0.] * 5, solar_forecast=[4.] * 5,
        load_forecast=[0.] * 5, current_soc=1., allow_grid_charge=False,
        allow_battery_export=False, ev_plan=subject._pending_ev_charge_plan, schedule_timestamps=stamps,
    )
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[vehicle_id] == pytest.approx([2000., 0., 0., 4000., 0.])
    _extract_coordinator_method('_adopt_solved_ev_series')(subject, result)
    assert subject._last_ev_charge_by_vehicle_w is None and subject._adopted_shared_opportunity is None


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('blocked', [None, 'stop', 'other_profile', 'no_fixed_rate', 'expired', 'zero_current',
                                    'idle_meter', 'stale_meter', 'missing_meter'])
def test_manual_charge_forecast_uses_only_the_exact_running_session(monkeypatch, backend, blocked):
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry, _generic_params, actions, ownership
    from unittest.mock import AsyncMock

    mod = importlib.import_module('power_sync.optimization.price_level_projection')
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', mod.build_price_level_projection)
    monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', mod.PriceLevelProjection)
    now = datetime(2026, 8, 21, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    power_module = importlib.import_module('power_sync.ev_load')
    monkeypatch.setattr(power_module, 'utc_now', lambda: now)
    hass, entry = _Hass(selector_state='tesla' if blocked == 'other_profile' else 'tank'), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=3)
    profile = 'shared_ev_profile_a'
    physical = 'sigenergy_charger' if backend == 'sigenergy' else 'generic_ev'
    sample_at = now - timedelta(minutes=2) if blocked == 'stale_meter' else now
    power_kw = 0. if blocked == 'idle_meter' else 1.44
    if backend == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
        if blocked != 'missing_meter':
            hass.data['power_sync'][entry.entry_id].update(
                observed_sigenergy_charger_state_at=sample_at,
                observed_sigenergy_charger_state=SimpleNamespace(
                    charger_type='evac', is_connected=True, is_charging=power_kw > 0,
                    status='c1' if power_kw > 0 else 'b2', power_kw=power_kw,
                ),
            )
    elif blocked != 'missing_meter':
        old_state_get = hass.states.get
        hass.states.get = lambda entity: SimpleNamespace(
            state=str(power_kw), attributes={'unit_of_measurement': 'kW'}, last_reported=sample_at,
        ) if entity == 'sensor.shared_ev_power' else old_state_get(entity)
    params = {**_generic_params(), 'charger_type': backend, 'sigenergy_charger_type': 'evac',
              'owner_mode': 'manual', 'voltage': 240, 'phases': 1,
              'active_logical_vehicle_id': profile, 'fixed_charge_amps': None if blocked == 'no_fixed_rate' else 4,
              'expires_at': (now + timedelta(minutes=-1 if blocked == 'expired' else 90)).isoformat()}
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='manual',
        session_id='test-session', extra={'active_profile_id': profile})
    state = {'params': params, 'active': True, 'charging_started': True, 'session_id': 'test-session',
             'active_profile_id': profile, 'current_amps': 0 if blocked == 'zero_current' else 6,
             'ownership': lease, 'pending_stop': blocked == 'stop'}
    monkeypatch.setattr(actions, '_dynamic_ev_state', {entry.entry_id: {physical: state}})
    snapshot = mod.PriceLevelVehicleSnapshot(
        profile, profile, 'Car', 50, 'home', True, 70, 4000, True, 60,
        options=(('min_power_w', 1440), ('charger_type', backend)), blocked_by='manual',
    )
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: SimpleNamespace(
        _get_settings=lambda: {'enabled': False}, collect_projection_snapshots=AsyncMock(return_value=[snapshot]),
        is_grid_charging_blocked_at=lambda _: False,
    ))
    stamps = [now + timedelta(hours=i) for i in range(4)]
    subject = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _last_display_import_prices=[.40, .40, .01, .01],
        _config=SimpleNamespace(interval_minutes=60), _price_timestamps=lambda _: stamps)
    projection = asyncio.run(build(subject, 4))
    plans = projection.independent_mode_plans
    if blocked:
        assert not plans
        return
    assert len(plans) == 1 and plans[0].max_power_kw == pytest.approx((1.44, .72, 0., 0.))
    subject._pending_ev_charge_plan = list(plans)
    result = optimizer_module.BatteryOptimizer(interval_minutes=60, horizon_hours=4).optimize(
        import_prices=[.40, .40, .01, .01], export_prices=[0.] * 4, solar_forecast=[0.] * 4,
        load_forecast=[0.] * 4, current_soc=1., allow_grid_charge=False,
        allow_battery_export=False, ev_plan=plans, schedule_timestamps=stamps,
    )
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[profile] == pytest.approx([1440., 720., 0., 0.])
    _extract_coordinator_method('_adopt_solved_ev_series')(subject, result)
    assert subject._last_ev_charge_by_vehicle_w is None and subject._adopted_shared_opportunity is None
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('opportunity', ['price', 'solar', 'both', 'prior_request', 'preserve'])
def test_measured_manual_load_reaches_site_plan_before_opportunistic_forecasts(monkeypatch, backend, opportunity):
    from unittest.mock import AsyncMock
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry, _generic_params, actions, ownership

    mod = importlib.import_module('power_sync.optimization.price_level_projection')
    opt = importlib.import_module('power_sync.optimization.battery_optimizer')
    build = _extract_coordinator_method('_build_price_level_projection')
    monkeypatch.setitem(build.__globals__, 'build_price_level_projection', mod.build_price_level_projection)
    monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', mod.PriceLevelProjection)
    now = datetime(2026, 8, 21, 18, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    power_module = importlib.import_module('power_sync.ev_load')
    monkeypatch.setattr(actions, 'is_current_ev_power_observation',
                        lambda stamp: power_module.is_current_ev_power_observation(stamp, at=now))
    hass, entry = _Hass(), _Entry()
    selected_at = now - timedelta(minutes=3)
    hass.states.get('sensor.connected_vehicle').last_changed = selected_at
    physical = 'sigenergy_charger' if backend == 'sigenergy' else 'generic_ev'
    profile = 'shared_ev_profile_a'
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = SimpleNamespace(_data={
        'price_level_charging': {'enabled': opportunity != 'solar'},
        'solar_surplus_config': {'enabled': opportunity in {'solar', 'both', 'prior_request'}},
        'vehicle_charging_configs': [{'vehicle_id': profile, 'charger_type': backend,
                                      'max_charge_amps': 32, 'battery_capacity_kwh': 37.1}],
    })
    if backend == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
        data.update(observed_sigenergy_charger_state_at=now, observed_sigenergy_charger_state=SimpleNamespace(
            charger_type='evac', is_connected=True, is_charging=True, status='c1', power_kw=3.84,
        ))
        monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=True))
    else:
        entry.options = {**entry.options, 'generic_charger_status_entity': 'sensor.shared_ev_status'}
        old_get = hass.states.get
        physical_states = {
            'sensor.shared_ev_power': SimpleNamespace(state='3840', attributes={'unit_of_measurement': 'W'}, last_reported=now),
            'sensor.shared_ev_status': SimpleNamespace(state='charging'),
        }
        hass.states.get = lambda entity: physical_states.get(entity) or old_get(entity)
    lease = ownership.claim_ev_ownership(hass, entry, physical, owner_mode='manual',
        session_id='active-manual', extra={'active_profile_id': profile})
    runtime: dict[str, Any] = dict(active=True, active_profile_id=profile, charging_started=True,
                   current_amps=16, session_id='active-manual', ownership=lease,
                   params={**_generic_params(), 'charger_type': backend, 'sigenergy_charger_type': 'evac',
                           'owner_mode': 'manual', 'active_logical_vehicle_id': profile, 'fixed_charge_amps': 16,
                           'min_charge_amps': 6, 'max_charge_amps': 32, 'voltage': 240, 'phases': 1,
                           'expires_at': (now + timedelta(minutes=90)).isoformat()})
    if opportunity == 'preserve':
        runtime['params']['manual_preserve_home_battery'] = True
    monkeypatch.setattr(actions, '_dynamic_ev_state', {entry.entry_id: {physical: runtime}})
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(ev_planner, '_configured_ble_prefixes', lambda *a, **k: [])
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, '_get_ev_soc', AsyncMock(return_value=75))
    monkeypatch.setattr(executor, '_get_home_battery_soc', AsyncMock(return_value=65))
    monkeypatch.setattr(executor, 'is_grid_charging_blocked_at', lambda _: False)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    if opportunity == 'prior_request':
        # It is still within the time/selector check, but the manual lease has since taken over.
        data['_shared_opportunity_request'] = dict(
            generation='outgoing', profile=profile, selection_changed=selected_at,
            decided_at=now, mode='price_level_opportunity', allow_grid=True, allow_battery=True,
            power_kw=3.84, min_power_kw=1.44, price_cents=4.,
        )
    subject: Any = _FakeOverlayCoordinator(external_forecast=None, internal_forecast=None, ev_integration_enabled=True)
    subject.hass, subject.config_entry, subject._entry = hass, entry, entry
    subject._config.interval_minutes = 60
    slots = [now + timedelta(hours=i) for i in range(4)]
    subject._price_timestamps = lambda _: slots
    subject._last_display_import_prices = [.04, .40, .02, .40]
    subject._build_price_level_projection = lambda n: build(subject, n)
    for method in ('_canonical_ev_loadpoint_ids', '_admit_joint_price_plans', '_merge_shared_opportunity'):
        setattr(subject, method, _extract_coordinator_method(method).__get__(subject))
    _run_overlay(subject, [1000.] * 4)
    plan, = subject._pending_ev_charge_plan
    assert plan.forecast_only and set(plan.window_source) == {'manual_session'}
    assert plan.opportunity_power_kw == 0 and subject._pending_shared_opportunity is None
    def solve(demand):
        return opt.BatteryOptimizer(interval_minutes=60, horizon_hours=4).optimize(
            import_prices=subject._last_display_import_prices, export_prices=[0.] * 4,
            solar_forecast=[0.] * 4, load_forecast=[0. if opportunity == 'preserve' else 1.] * 4,
            current_soc=1., allow_grid_charge=False,
            allow_battery_export=False, ev_plan=[demand], schedule_timestamps=slots,
        )

    result = solve(plan)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w[profile] == pytest.approx([3840., 1920., 0., 0.])
    if opportunity == 'preserve':
        assert result.ev_source_by_vehicle_w[profile]['battery'] == pytest.approx([0.] * 4)
        assert result.ev_source_by_vehicle_w[profile]['grid'] == pytest.approx([3840., 1920., 0., 0.])
        runtime['params'].pop('manual_preserve_home_battery')
        unprotected, = asyncio.run(build(subject, 4)).independent_mode_plans
        assert solve(unprotected).ev_source_by_vehicle_w[profile]['battery'] == pytest.approx([3840., 1920., 0., 0.])
    _extract_coordinator_method('_adopt_solved_ev_series')(subject, result)
    assert subject._last_ev_charge_by_vehicle_w is None and subject._adopted_shared_opportunity is None
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize('price_change_phase', [
    'none', 'number', 'confirm', 'slot_rollover', 'five_min_rollover', 'dst_fold_rollover', 'optimize_recovery',
])
def test_real_price_policy_to_solver_adoption_and_controller(monkeypatch, price_change_phase):
    from unittest.mock import AsyncMock, Mock
    from zoneinfo import ZoneInfo
    from test_ev_price_level_ownership import ev_planner
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions, _generic_params
    from test_shared_stop_storage import Store
    # These stand-alone HA objects reuse entry-1. Never inherit another
    # suite's runtime or its outstanding handover/confirmation state.
    monkeypatch.setattr(actions, '_dynamic_ev_state', {})
    optimizer_module = importlib.import_module('power_sync.optimization.battery_optimizer')
    merge = _extract_coordinator_method('_merge_shared_opportunity')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    folded = price_change_phase == 'dst_fold_rollover'
    rollover = price_change_phase in ('slot_rollover', 'five_min_rollover') or folded
    optimize_recovery = price_change_phase == 'optimize_recovery'
    interval_minutes = 5 if price_change_phase == 'five_min_rollover' or folded or optimize_recovery else 60
    step = timedelta(minutes=interval_minutes)
    slots = 12 if interval_minutes == 5 else 8
    if folded:
        now = datetime(2026, 4, 5, 2, 59, 50, tzinfo=ZoneInfo('Australia/Adelaide'))
    elif rollover:
        now = now.replace(minute=0) + step - timedelta(seconds=10)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    hass, entry = _Hass(), _Entry()
    if optimize_recovery:
        entry.options = {**entry.options, 'price_level_timing': 'optimize_timing'}
    hass.states.get('switch.shared_ev').state = 'off'
    hass.states.async_all = lambda: []
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    data = hass.data['power_sync'][entry.entry_id]
    data['automation_store'] = Store()
    data['automation_store']._data['price_level_charging'] = {
        'enabled': True, 'home_battery_minimum': 20, 'opportunity_price_cents': 10}
    data['amber_prices'] = {'import_cents': 8}
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
        _schedule_settings_reoptimization=Mock(), _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None, _config=SimpleNamespace(interval_minutes=interval_minutes))
    data['optimization_coordinator'] = coordinator
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    executor._get_home_battery_soc = AsyncMock(return_value=60)
    executor._get_ev_soc = AsyncMock(return_value=14 if optimize_recovery else 50)
    monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='home'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=True))
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(actions, '_is_vehicle_charge_complete', AsyncMock(return_value=False))
    async def observed_start(*args, **kwargs):
        if price_change_phase == 'confirm':
            data['amber_prices']['import_cents'] = 20
        return True, 'controlled fresh readback'
    async def service(domain, name, *args, **kwargs):
        if price_change_phase == 'number' and (domain, name) == ('number', 'set_value'):
            data['amber_prices']['import_cents'] = 20
    hass.services.async_call.side_effect = service
    monkeypatch.setattr(actions, '_wait_for_generic_physical_start', observed_start)
    monkeypatch.setattr(ev_planner, '_build_dynamic_charging_params', lambda *a, **k: {
        **_generic_params(), 'vehicle_id': 'generic_ev', 'active_logical_vehicle_id': 'shared_ev_profile_a',
        'owner_mode': k['owner_mode'], 'dynamic_mode': 'battery_target',
        'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 16})
    asyncio.run(executor.evaluate_all_vehicles(8))
    hass.services.async_call.assert_not_awaited()
    request = data['_shared_opportunity_request']
    start = now.replace(minute=(now.minute // interval_minutes) * interval_minutes, second=0) if rollover else now
    timestamps = [(start.astimezone(timezone.utc) + step * i).astimezone(start.tzinfo)
                  for i in range(slots)]
    from power_sync.optimization.ev_load_plan import EVChargePlan
    actions.record_smart_schedule_effective_authorization(
        entry, 'shared_ev_profile_a', allowed=False, source='solar_surplus', hass=hass)
    smart = EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(6.05,) * slots,
                         energy_needed_kwh=5 if interval_minutes == 60 else .5,
                         deadline_requirements=() if interval_minutes == 60 else ((1, .5),),
                         allow_grid=(False,) * slots)
    if optimize_recovery:
        smart = EVChargePlan(vehicle_id='shared_ev_profile_a', max_power_kw=(6.05,) * slots,
                             energy_needed_kwh=0., optional_capacity_kwh=5.,
                             optional_value_per_ac_kwh=.40, allow_grid=(True,) * slots)
    plans = merge(coordinator, [smart], timestamps)
    assert plans[0].max_power_kw[0] == 0.0
    assert plans[0].max_power_kw[1] == 6.05
    assert plans[0].opportunity_power_kw > 0
    optimizer = optimizer_module.BatteryOptimizer(capacity_wh=40000, max_charge_w=14700,
        max_discharge_w=10000, max_grid_import_w=5000, backup_reserve=.05,
        interval_minutes=interval_minutes, horizon_hours=slots * interval_minutes // 60)
    get_action = _extract_coordinator_method('_get_current_action')
    coordinator._get_current_action = lambda: get_action(coordinator)

    def solve_and_adopt(plan, slot_times):
        coordinator._pending_ev_charge_plan = plan
        result = optimizer.optimize(import_prices=[.08]*slots, export_prices=[.05]*slots,
            solar_forecast=[0.]*slots, load_forecast=[.5]*slots, current_soc=1.,
            schedule_timestamps=slot_times, allow_grid_charge=False, ev_plan=plan)
        coordinator._current_schedule = result.schedule
        adopt(coordinator, result)
        return result

    result = solve_and_adopt(plans, timestamps)
    assert coordinator._adopted_shared_opportunity['request'] is request
    if rollover:
        params = {
            **_generic_params(), 'active_logical_vehicle_id': 'shared_ev_profile_a',
            'owner_mode': request['mode'], '_opportunity_generation': request['generation'],
            'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 16,
        }
        assert coordinator._get_current_action() is result.schedule.actions[0]
        assert actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
        assert result.ev_charge_by_vehicle_w['shared_ev_profile_a'][1] >= 1380
        now = timestamps[1]
        if folded:
            assert now.hour == 2 and now.minute == 0 and now.fold == 1
        assert coordinator._get_current_action() is result.schedule.actions[1]
        assert actions._optimizer_planned_ev_charge_kw(hass, entry, 'generic_ev', params) == pytest.approx(
            result.ev_charge_by_vehicle_w['shared_ev_profile_a'][1] / 1000.0,
        )
        assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
        rolled_timestamps = [*timestamps[1:], timestamps[-1] + step]
        assert merge(coordinator, [smart], rolled_timestamps)[0].opportunity_power_kw == 0
        assert coordinator._pending_shared_opportunity is None
        asyncio.run(executor.evaluate_all_vehicles(8))
        new_request = data['_shared_opportunity_request']
        assert new_request['generation'] != request['generation']
        new_plans = merge(coordinator, [smart], rolled_timestamps)
        assert new_plans[0].opportunity_power_kw > 0
        assert coordinator._pending_shared_opportunity is new_request
        hass.services.async_call.assert_not_awaited()
        solve_and_adopt(new_plans, rolled_timestamps)
        asyncio.run(executor.evaluate_all_vehicles(8))
        assert actions._dynamic_ev_state[entry.entry_id]['generic_ev']['active']
        assert any(call.args[:2] == ('switch', 'turn_on')
                   for call in hass.services.async_call.await_args_list)
        actions._dynamic_ev_state.clear()
        return
    asyncio.run(executor.evaluate_all_vehicles(8))
    if optimize_recovery:
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert request['mode'] == 'price_level_recovery' and 'economic_solar' not in request
        assert runtime['params']['_opportunity_generation'] == request['generation']
        assert runtime.get('_optimized_recovery_hold')
        now = timestamps[1]
        pending = AsyncMock(return_value=False)
        monkeypatch.setattr(actions, '_set_vehicle_amps', pending)
        asyncio.run(actions._dynamic_ev_update(hass, entry, entry.entry_id, 'generic_ev'))
        pending.assert_not_awaited()
        assert 'awaiting the next recovery plan' in runtime['reason']
        actions._dynamic_ev_state.clear()
        return
    if price_change_phase != 'none':
        runtime = actions._dynamic_ev_state[entry.entry_id]['generic_ev']
        assert not runtime['active'] and runtime.get('pending_stop')
        assert any(call.args[:2] == ('switch', 'turn_off') for call in hass.services.async_call.await_args_list), hass.services.async_call.await_args_list
        if price_change_phase == 'number':
            assert not any(call.args[:2] == ('switch', 'turn_on') for call in hass.services.async_call.await_args_list)
    else:
        assert actions._dynamic_ev_state[entry.entry_id]['generic_ev']['active']
    assert hass.services.async_call.await_count > 0
    actions._dynamic_ev_state.clear()


def test_adopted_opportunity_rejects_stale_or_wrong_profile(monkeypatch):
    from test_shared_loadpoint_action_guard import _Hass, _Entry, actions
    hass, entry = _Hass(), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    changed_at = datetime(2026, 8, 21, tzinfo=timezone.utc)
    selector.last_changed = changed_at
    now = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(actions.dt_util, 'now', lambda: now)
    generation = object()
    request = {'profile': 'shared_ev_profile_a', 'mode': 'price_level_opportunity',
               'price_cents': 8.0, 'price_config': {'enabled': True},
               'generation': generation, 'selection_changed': selector.last_changed, 'decided_at': now}
    hass.data['power_sync'][entry.entry_id]['automation_store'] = SimpleNamespace(
        _data={'price_level_charging': {'enabled': True}})
    hass.data['power_sync'][entry.entry_id]['amber_prices'] = {'import_cents': 8.0}
    updated = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    schedule = SimpleNamespace(last_updated=updated, actions=[
        SimpleNamespace(timestamp=updated + timedelta(minutes=5 * index)) for index in range(2)
    ])
    coordinator = SimpleNamespace(_enabled=True, _current_schedule=schedule,
        _adopted_shared_opportunity={'request': request, 'schedule_updated': updated})
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    monkeypatch.setattr(actions, '_optimizer_ev_slot', lambda *a: (coordinator, request['profile'], 0, 4.0))
    params = {'active_logical_vehicle_id': 'shared_ev_profile_a',
              'owner_mode': 'price_level_opportunity', '_opportunity_generation': generation,
              'min_charge_amps': 6, 'max_charge_amps': 32, 'voltage': 230, 'phases': 1}
    assert actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    actions.record_smart_schedule_effective_authorization(entry, 'shared_ev_profile_a',
        allowed=True, source='grid_offpeak', hass=hass)
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    actions._smart_schedule_effective_authorizations.clear()
    hass.data['power_sync'][entry.entry_id]['amber_prices']['import_cents'] = 20.0
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    hass.data['power_sync'][entry.entry_id]['amber_prices']['import_cents'] = 8.0
    hass.data['power_sync'][entry.entry_id]['automation_store']._data['price_level_charging']['enabled'] = False
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    hass.data['power_sync'][entry.entry_id]['automation_store']._data['price_level_charging']['enabled'] = True
    settings = hass.data['power_sync'][entry.entry_id]['automation_store']._data['price_level_charging']
    settings['no_grid_import'] = True
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    settings.pop('no_grid_import')
    selector.last_changed = datetime(2026, 8, 22, tzinfo=timezone.utc)
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    selector.last_changed = request['selection_changed']
    params['_opportunity_generation'] = object()
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    params['_opportunity_generation'] = generation
    params['owner_mode'] = 'solar_surplus'
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    params['owner_mode'] = 'price_level_opportunity'
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = dict(request)
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    hass.data['power_sync'][entry.entry_id]['_shared_opportunity_request'] = request
    request['decided_at'] = now - timedelta(seconds=91)
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)
    request['decided_at'] = now
    coordinator._current_schedule.last_updated = datetime(2026, 8, 21, 0, 10, tzinfo=timezone.utc)
    assert not actions._shared_opportunity_handover_adopted(hass, entry, 'generic_ev', params)


def test_opportunity_adoption_is_bound_to_selected_solve_and_success():
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    updated = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    request = {'profile': 'profile-a', 'mode': 'price_level_opportunity', 'generation': object()}
    result = SimpleNamespace(schedule=SimpleNamespace(last_updated=updated, actions=[]),
                             feasible=True, degraded=False, ev_charge_by_vehicle_w={'profile-a': [4000.]},
                             ev_source_by_vehicle_w={}, lp_stats={'ev_opportunity_solve_used': True})
    coordinator = SimpleNamespace(_pending_shared_opportunity=request,
        _pending_ev_charge_plan=[SimpleNamespace(vehicle_id='profile-a', opportunity_power_kw=4)],
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity['request'] is request
    assert coordinator._adopted_shared_opportunity['schedule_updated'] == updated
    result.lp_stats['ev_opportunity_solve_used'] = False
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity is None
    result.lp_stats['ev_opportunity_solve_used'] = True
    coordinator._pending_ev_charge_plan = []
    adopt(coordinator, result)
    assert coordinator._adopted_shared_opportunity is None


def test_smart_handover_policy_is_frozen_only_with_adopted_ev_series():
    adopt = _extract_coordinator_method("_adopt_solved_ev_series")
    updated = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    plan = object()
    policy = {"profile-a": {"current": {"window_source": "grid_offpeak", "max_power_kw": 7.0}}}
    result = SimpleNamespace(schedule=SimpleNamespace(last_updated=updated, actions=[]),
                             ev_charge_by_vehicle_w={"profile-a": [7000.0]},
                             ev_source_by_vehicle_w={})
    coordinator = SimpleNamespace(_last_ev_optimizer_policy=policy,
        _pending_smart_plan_refs={"profile-a": plan},
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    adopt(coordinator, result)
    policy["profile-a"]["current"]["window_source"] = "unavailable_now"
    assert coordinator._adopted_smart_handover["profile-a"]["plan"] is plan
    assert coordinator._adopted_smart_handover["profile-a"]["source"] == "grid_offpeak"
    assert coordinator._adopted_smart_handover["profile-a"]["schedule_updated"] == updated


@pytest.mark.parametrize("feasible,degraded,expected_hour", [(True, False, 1), (False, False, None), (True, True, None)])
def test_smart_schedule_publishes_final_solved_windows_not_legacy_or_optional(
    feasible, degraded, expected_hour
):
    from power_sync.optimization.ev_load_plan import EVChargePlan

    adopt = _extract_coordinator_method("_adopt_solved_ev_series")
    now = datetime(2026, 8, 21, 0, tzinfo=timezone.utc)
    stamps = [now + timedelta(hours=i) for i in range(3)]
    draft = ev_planner.ChargingPlan("car", 50, 55, stamps[2].isoformat(), 2.0, windows=[
        ev_planner.PlannedChargingWindow(now.isoformat(), stamps[1].isoformat(),
                                         "grid_offpeak", 2.0, 2.0, 20.0, "legacy"),
    ])
    intent = EVChargePlan("car", (4.0, 4.0, 4.0), 2.0, charge_efficiency=1.0,
                          opportunistic_slots=(False, False, True),
                          window_source=("grid_offpeak", "grid_offpeak", "solar_surplus"))
    schedule = SimpleNamespace(last_updated=now, actions=[
        SimpleNamespace(timestamp=stamp, ev_charge_w=watts, import_price=rate, export_price=0.0)
        for stamp, watts, rate in zip(stamps, (0, 2000, 4000), (0.20, 0.12, 0.25))
    ])
    result = SimpleNamespace(schedule=schedule, feasible=feasible, degraded=degraded,
        ev_charge_by_vehicle_w={"car": [0, 2000, 4000]},
        ev_source_by_vehicle_w={"car": {"grid": [0, 1000, 0], "solar": [0, 1000, 4000], "battery": [0, 0, 0]}})
    coordinator = SimpleNamespace(_current_schedule=schedule, _config=SimpleNamespace(interval_minutes=60),
        _last_display_import_prices=[0.20, 0.12, 0.25],
        _pending_ev_charge_plan=[intent], _pending_smart_plan_refs={"car": draft},
        _last_ev_optimizer_policy={"car": {"current": {"max_power_kw": 4.0, "window_source": "grid_offpeak"}}},
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    adopt(coordinator, result)
    record = coordinator._adopted_smart_handover.get("car", {})
    assert draft.windows[0].start_time == now.isoformat()
    if expected_hour is None:
        assert not record
        return
    plan = record["plan"]
    assert record["input_plan"] is draft
    assert len(plan.windows) == 1
    assert plan.windows[0].start_time == stamps[expected_hour].isoformat()
    assert plan.windows[0].source == "grid_offpeak"
    assert plan.estimated_solar_kwh == pytest.approx(1.0)
    assert plan.estimated_grid_kwh == pytest.approx(1.0)
    assert plan.estimated_cost_cents == pytest.approx(12.0)


def test_solved_ev_series_keeps_exact_vehicle_zeroes_and_schedule_identity():
    """Execution may trust only the per-vehicle series from this exact solve."""
    adopt = _extract_coordinator_method("_adopt_solved_ev_series")
    updated = datetime(2026, 8, 21, 0, 5, tzinfo=timezone.utc)
    schedule = SimpleNamespace(
        last_updated=updated,
        actions=[
            SimpleNamespace(ev_charge_w=1380.0),
            SimpleNamespace(ev_charge_w=230.0),
        ],
    )
    result = SimpleNamespace(
        schedule=schedule,
        ev_charge_by_vehicle_w={
            "car-a": [0.0, 230.0],
            "car-b": [1380.0, 0.0],
        },
        ev_source_by_vehicle_w={},
    )
    coordinator = SimpleNamespace(
        _last_ev_charge_by_vehicle_w=None,
        _last_ev_charge_schedule_updated=None,
        _last_ev_source_by_vehicle_w=None,
        _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None,
    )

    adopt(coordinator, result)

    assert coordinator._last_ev_charge_by_vehicle_w == {
        "car-a": [0.0, 230.0],
        "car-b": [1380.0, 0.0],
    }
    assert coordinator._last_ev_charge_schedule_updated is updated
    assert coordinator._last_planned_ev_load_forecast_w == [1380.0, 230.0]
    assert coordinator._last_effective_ev_load_forecast_w == [1380.0, 230.0]


@pytest.mark.parametrize("cost_neutral", [False, True], ids=["cost", "cost-neutral"])
@pytest.mark.parametrize("grid_battery", [False, True], ids=["solar-battery", "grid-battery"])
def test_shared_joint_ev_and_battery_reserve_household_solar(monkeypatch, cost_neutral, grid_battery):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    battery = importlib.import_module("power_sync.optimization.battery_optimizer")
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, "now", lambda: now)
    monkeypatch.setattr(_ha_dt, "parse_datetime", datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, "UTC", timezone.utc, raising=False)
    stamps = [now, now + timedelta(minutes=30)]
    hass, entry = _Hass(profile_a_soc="50"), _Entry()
    hass.states.get("sensor.connected_vehicle").last_changed = now
    profile = "shared_ev_profile_a"
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        vehicle_id=profile, enabled=True, target_soc=53, min_battery_to_start=0,
        priority=ev_planner.ChargingPriority.SOLAR_ONLY,
    )
    window = ev_planner.PlannedChargingWindow(stamps[0].isoformat(), stamps[1].isoformat(), "solar_surplus", 3., 1.5, 0., "solar")
    draft = ev_planner.ChargingPlan(profile, 50, 53, stamps[1].isoformat(), 1.5, windows=[window])
    draft.charger_power_kw = 3.
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: executor)
    buy, zeros, solar, house = [0. if grid_battery else .05, .70], [0., 0.], [6., 0.], [2., 2.]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=30), _last_display_import_prices=buy,
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    [intent] = _extract_coordinator_method("_build_ev_charge_plan")(coordinator, stamps, retail_import_prices=buy)
    optimizer = battery.BatteryOptimizer(capacity_wh=10_000, max_charge_w=3_000, max_discharge_w=5_000,
        max_grid_import_w=9_000, efficiency=.92, backup_reserve=.2, hardware_reserve=0.,
        interval_minutes=30, horizon_hours=1, allow_greedy_fallback=False)
    options = dict(cost_neutral_earnings_cap=.7 if cost_neutral else None, cost_neutral_slots=[cost_neutral] * 2)
    result = optimizer.optimize(import_prices=buy, export_prices=zeros, solar_forecast=solar, load_forecast=house,
        current_soc=.60, allow_grid_charge=grid_battery, allow_battery_export=True,
        schedule_timestamps=stamps, ev_plan=[intent], **options)
    result = optimizer.reconcile_result_with_schedule(result, result.schedule,
        import_prices=buy, export_prices=zeros, solar=solar, load=house, initial_soc=.60, **options)
    first = result.schedule.actions[0]
    assert (result.feasible, result.degraded, first.ev_charge_w, first.battery_charge_w, result.grid_import_w[0]) == (
        True, False, pytest.approx(3000), pytest.approx(3000 if grid_battery else 1000),
        pytest.approx(2000 if grid_battery else 0),
    )
    result.schedule.last_updated = now
    coordinator._current_schedule = result.schedule
    coordinator._pending_ev_charge_plan = [intent]
    _extract_coordinator_method("_adopt_solved_ev_series")(coordinator, result)
    assert coordinator._last_ev_source_by_vehicle_w[profile] == {"solar": pytest.approx([3000, 0]), "grid": zeros, "battery": zeros}
    assert coordinator._adopted_smart_handover[profile]["plan"].can_meet_target


@pytest.mark.parametrize("final_block", [False, True], ids=["permitted", "final-block"])
def test_cost_neutral_adopts_shared_solar_ev_during_permitted_free_home_charge(monkeypatch, final_block):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    battery = importlib.import_module("power_sync.optimization.battery_optimizer")
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, "now", lambda: now)
    monkeypatch.setattr(_ha_dt, "parse_datetime", datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, "UTC", timezone.utc, raising=False)
    stamps = [now + timedelta(minutes=30 * i) for i in range(4)]
    hass, entry = _Hass(profile_a_soc="50"), _Entry()
    hass.states.get("sensor.connected_vehicle").last_changed = now
    profile = "shared_ev_profile_a"
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        vehicle_id=profile, enabled=True, target_soc=54, min_battery_to_start=0,
        priority=ev_planner.ChargingPriority.SOLAR_ONLY,
    )
    window = ev_planner.PlannedChargingWindow(
        stamps[0].isoformat(), stamps[1].isoformat(), "solar_surplus", 4., 2., 0., "solar available",
    )
    draft = ev_planner.ChargingPlan(profile, 50, 54, stamps[1].isoformat(), 2., windows=[window])
    draft.charger_power_kw = 4.
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: executor)
    buy, zeros, solar, house = [0., .6, .6, .6], [0.] * 4, [7., 0., 0., 0.], [3., 6., 6., 6.]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=30),
        _last_display_import_prices=buy, _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None)
    [intent] = _extract_coordinator_method("_build_ev_charge_plan")(coordinator, stamps, retail_import_prices=buy)
    assert intent.vehicle_id == profile and intent.allow_solar[0] and not intent.allow_grid[0]
    optimizer = battery.BatteryOptimizer(capacity_wh=16_000, max_charge_w=10_000, max_discharge_w=9_000,
        max_grid_import_w=10_000, efficiency=.92, backup_reserve=.2, hardware_reserve=0.,
        interval_minutes=30, horizon_hours=4, allow_greedy_fallback=False)
    options = dict(cost_neutral_earnings_cap=.5, cost_neutral_slots=[True] * 4)
    result = optimizer.optimize(import_prices=buy, export_prices=zeros, solar_forecast=solar, load_forecast=house,
        current_soc=.24, allow_grid_charge=True, allow_battery_export=True, disable_idle=True,
        schedule_timestamps=stamps, ev_plan=[intent], **options)
    assert result.solver_used == "highs" and result.feasible
    result = optimizer.reconcile_result_with_schedule(result, result.schedule,
        import_prices=buy, export_prices=zeros, solar=solar, load=house, initial_soc=.24,
        block_battery_charge=[final_block, False, False, False], **options)
    action = result.schedule.actions[0]
    if final_block:
        assert result.degraded and not result.feasible and action.ev_charge_w == 0
        return
    assert (result.feasible, result.degraded, action.ev_charge_w) == (True, False, pytest.approx(4000))
    assert action.action == "charge" and action.battery_charge_w == pytest.approx(10_000)
    assert result.grid_import_w[0] == pytest.approx(10_000)
    result.schedule.last_updated = now
    coordinator._current_schedule = result.schedule
    coordinator._pending_ev_charge_plan = [intent]
    _extract_coordinator_method("_adopt_solved_ev_series")(coordinator, result)
    adopted = coordinator._adopted_smart_handover[profile]["plan"]
    assert adopted.can_meet_target and adopted.estimated_grid_kwh == 0
    sources = coordinator._last_ev_source_by_vehicle_w[profile]
    assert sources["solar"] == pytest.approx([4_000, 0, 0, 0])
    assert sources["grid"] == sources["battery"] == zeros


@pytest.mark.parametrize("preserve,grid_cap_w,later_solar,disable_idle,grid_w,legacy_floor", [
    (False, 4000, False, False, 0, 0),
    (False, 4000, False, True, 0, 0),
    (False, 1000, False, True, 1000, 0),
    (True, 4000, False, False, 4000, 0),
    (True, 4000, False, True, 4000, 0),
    (True, 1000, True, True, 0, 0),
    (True, 1000, False, True, 0, 0),
    pytest.param(True, 4000, False, False, 4000, 60, id="legacy-inherited-preserve-wins"),
])
def test_shared_smart_native_battery_supply_is_planned_only_when_permitted(
    monkeypatch, preserve, grid_cap_w, later_solar, disable_idle, grid_w, legacy_floor,
):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, "now", lambda: now)
    monkeypatch.setattr(_ha_dt, "parse_datetime", datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, "UTC", timezone.utc, raising=False)
    stamps = [now + timedelta(minutes=5*i) for i in range(4)]
    hass, entry = _Hass(profile_a_soc="50"), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    demand = 4. / 12
    planner = ev_planner.ChargingPlanner(hass, entry)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=profile, max_grid_price_cents=25.,
        consume_battery_level=0, min_battery_to_start=0,
        preserve_home_battery=preserve, limit_grid_import=False,
        departure_consume_battery_level={now.weekday(): legacy_floor} if legacy_floor else {},
    )
    departure = stamps[3] if later_solar else stamps[2]
    draft = ev_planner.ChargingPlan(profile, 50, 55, departure.isoformat(), demand, windows=[
        ev_planner.PlannedChargingWindow(stamps[1].isoformat(), stamps[2].isoformat(),
                                         "grid_offpeak", 4., demand, 5., "legacy"),
    ])
    if later_solar:
        draft.windows.append(ev_planner.PlannedChargingWindow(
            stamps[2].isoformat(), stamps[3].isoformat(), "solar_surplus", 4., demand, 0., "legacy",
        ))
    draft.charger_power_kw = 4.
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
          _enabled=True, _config=SimpleNamespace(interval_minutes=5),
          _last_display_import_prices=[.05] * 4, _last_planned_ev_load_forecast_w=None,
          _last_effective_ev_load_forecast_w=None)
    [intent] = _extract_coordinator_method("_build_ev_charge_plan")(
        coordinator, stamps, retail_import_prices=coordinator._last_display_import_prices,
    )
    assert intent.allow_battery[1] is not preserve
    optimizer = battery.BatteryOptimizer(capacity_wh=10_000, max_discharge_w=10_000,
        max_grid_import_w=grid_cap_w, interval_minutes=5, horizon_hours=1)
    buy, zeros = [.05] * 4, [0.] * 4
    solar = [0., 0., 4. if later_solar else 0., 0.]
    initial_soc = .35 if legacy_floor else .95
    result = optimizer.optimize(import_prices=buy, export_prices=zeros,
        solar_forecast=solar, load_forecast=zeros, current_soc=initial_soc,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=[intent],
        schedule_timestamps=stamps, disable_idle=disable_idle)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    final = optimizer.reconcile_result_with_schedule(result, result.schedule,
        import_prices=buy, export_prices=zeros, solar=solar, load=zeros, initial_soc=initial_soc)
    final.schedule.last_updated = now
    coordinator._current_schedule = final.schedule
    coordinator._pending_ev_charge_plan = [intent]
    _extract_coordinator_method("_adopt_solved_ev_series")(coordinator, final)
    adopted = coordinator._adopted_smart_handover[profile]['plan']
    acted = final.schedule.actions[1]
    sources = coordinator._last_ev_source_by_vehicle_w[profile]
    if legacy_floor:
        assert (intent.battery_floor_soc[1], acted.ev_charge_w, sources['battery'][1]) == pytest.approx((0, 4000, 0))
    if preserve and grid_cap_w < 4000:
        assert acted.ev_charge_w == pytest.approx(0)
        assert not any(sources['battery'])
        assert adopted.can_meet_target is later_solar
        if later_solar:
            assert [window.start_time for window in adopted.windows] == [stamps[2].isoformat()]
            assert sources['solar'][2] == pytest.approx(4000)
        else:
            assert not adopted.windows
            assert 'Target not covered' in adopted.warning
        return
    assert adopted.can_meet_target
    assert [window.start_time for window in adopted.windows] == [stamps[1].isoformat()]
    assert adopted.estimated_grid_kwh == pytest.approx(grid_w / 1000 / 12)
    assert acted.ev_charge_w == pytest.approx(4000)
    assert acted.action == ('no_discharge' if preserve else 'self_consumption')
    assert acted.battery_discharge_w == pytest.approx(4000 - grid_w)
    assert final.grid_import_w[1] == pytest.approx(grid_w)
    assert sources['grid'][1] == pytest.approx(final.grid_import_w[1])
    assert sources['battery'][1] == pytest.approx(acted.battery_discharge_w)


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize("home_tonight", [False, True])
def test_return_answer_shapes_one_forecast_without_adopting_an_away_ev(monkeypatch, backend, home_tonight):
    from unittest.mock import AsyncMock
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry

    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    ev_return = importlib.import_module('power_sync.optimization.ev_return')

    now = datetime(2026, 11, 20, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(_ha_dt, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    times = [now + timedelta(hours=index) for index in range(4)]
    a, b = 'shared_ev_profile_a', 'shared_ev_profile_b'
    hass = _FakeHass(states={
        'sensor.selector': 'a', 'sensor.a_soc': '50', 'sensor.b_soc': '40',
        'device_tracker.a': 'work', 'device_tracker.b': 'home',
    })
    hass.entity_registry.entities = {
        name: SimpleNamespace(entity_id=name, device_id=device) for name, device in (
            ('sensor.a_soc', 'a'), ('device_tracker.a', 'a'),
            ('sensor.b_soc', 'b'), ('device_tracker.b', 'b'),
        )
    }
    selector = hass.states.get('sensor.selector')
    assert selector is not None
    selector.last_changed = now - timedelta(minutes=1)
    entry = _FakeConfigEntry()
    entry.options = {
        f'{backend}_charger_enabled': True, 'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.selector',
        'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
        'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
        'shared_loadpoint_profile_a_soc_entity': 'sensor.a_soc',
        'shared_loadpoint_profile_b_soc_entity': 'sensor.b_soc',
    }
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    for key in (a, b):
        executor._settings[key] = ev_planner.AutoScheduleSettings(
            enabled=True, vehicle_id=key, min_battery_to_start=0, max_grid_price_cents=25,
            max_charge_amps=16, charger_type=backend,
        )
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    monkeypatch.setattr(executor.planner, '_is_grid_charging_blocked_at', lambda _: False)

    def plan(key, start, available_from=None):
        result = ev_planner.ChargingPlan(
            key, 50, 55, times[3].isoformat(), 2.4, windows=[ev_planner.PlannedChargingWindow(
                start.isoformat(), times[3].isoformat(), 'grid_offpeak', 2.4, 2.4, 10., 'test window',
            )],
        )
        result.charger_power_kw = 2.4
        result.available_from = available_from
        return result

    original = plan(a, times[0])
    executor.get_state(a).current_plan = original
    executor.get_state(b).current_plan = plan(b, times[0])

    async def forecast(key, cfg, detached, *, current_soc, charger_capability, available_from):
        assert key == a and current_soc == 50 and available_from == times[2]
        assert detached is not executor.get_state(key) and not charger_capability['capability_known']
        detached.current_plan = plan(key, available_from, available_from)

    monkeypatch.setattr(executor, '_regenerate_plan', forecast)
    data = hass.data['power_sync'][entry.entry_id]
    answers = ev_return.ReturnAnswers(SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
    data.update(ev_return_answers=answers, auto_schedule_executor=executor)
    coordinator = SimpleNamespace(
        hass=hass, _entry=entry, config_entry=entry, _ev_integration_enabled=True, _enabled=True,
        _config=SimpleNamespace(horizon_hours=4, interval_minutes=60),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None,
        _price_timestamps=lambda n: times[:n], _get_planned_ev_load_forecast=lambda _: None,
    )
    coordinator._restore_local_ev_return_questions = _extract_coordinator_method('_restore_local_ev_return_questions').__get__(coordinator)
    refresh = _extract_coordinator_method('_refresh_ev_return_demand')
    charge_plan = _extract_coordinator_method('_build_ev_charge_plan')
    overlay = _extract_coordinator_method('_get_ev_planned_load_components')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')

    async def scenario():
        # Before the return decision, the fork considered the current plan
        # eligible from slot zero even though the car was known to be away.
        [baseline] = charge_plan(coordinator, times)
        assert baseline.vehicle_id == a and not baseline.forecast_only
        assert baseline.max_power_kw[0] == 2.4
        await refresh(coordinator)
        previews, diagnostics = {}, {}
        assert not charge_plan(coordinator, times, ev_return_previews=previews, policy_diagnostics_out=diagnostics)
        assert not diagnostics and set(previews) == {a}
        assert previews[a].forecast_only and previews[a].max_power_kw[0] == 2.4
        assert a not in coordinator._pending_smart_plan_refs
        assert overlay(coordinator, len(times)) == {}
        assert coordinator._ev_return_status[a]['source'] == 'no_return_evidence'
        assert coordinator._ev_return_status[a]['entry_id'] == entry.entry_id
        assert b not in coordinator._ev_return_status

        coordinator._use_historical_ev_data = True
        coordinator._historical_ev_plans = {a: plan(a, times[1], times[1])}
        await refresh(coordinator)
        [learned] = charge_plan(coordinator, times)
        assert learned.forecast_only and learned.max_power_kw[:2] == (0, 2.4)
        await answers.set(a, ev_return.build_answer('not_home', times[3], now))
        await refresh(coordinator)
        assert not charge_plan(coordinator, times)
        assert overlay(coordinator, len(times)) == {}

        answer = ev_return.build_answer('home_at', None if home_tonight else times[2], now)
        assert answer.until == times[2]
        assert ev_return.ReturnAnswer.parse(answer.as_dict()) == answer
        if home_tonight:
            assert answer.active(now + timedelta(hours=8))
            assert not answer.active(now + timedelta(hours=18))
        await answers.set(a, answer)
        await refresh(coordinator)
        [expected] = charge_plan(coordinator, times)
        assert expected.forecast_only and expected.vehicle_id == a
        assert expected.max_power_kw[:3] == (0, 0, 2.4)
        assert coordinator._ev_return_status[a]['source'] == ('owner_home_tonight' if home_tonight else 'owner_home_at')
        assert overlay(coordinator, len(times)) == {a: [0, 0, 2400, 0]}
        optimizer = battery.BatteryOptimizer(capacity_wh=10000, max_grid_import_w=3000,
                                             interval_minutes=60, horizon_hours=4)
        def solve(intent):
            return optimizer.optimize(
                import_prices=[.01, .2, .2, .2], export_prices=[0] * 4,
                solar_forecast=[0] * 4, load_forecast=[0] * 4, current_soc=.05,
                schedule_timestamps=times, ev_plan=[intent],
                allow_grid_charge=False, allow_battery_export=False,
            )
        normal, shifted = solve(baseline), solve(expected)
        assert normal.feasible and shifted.feasible
        assert normal.ev_charge_by_vehicle_w[a][:3] == pytest.approx([2400, 0, 0], abs=1)
        assert shifted.ev_charge_by_vehicle_w[a][:3] == pytest.approx([0, 0, 2400], abs=1)
        coordinator._current_schedule = shifted.schedule
        coordinator._pending_ev_charge_plan = [expected]
        adopt(coordinator, shifted)
        assert coordinator._adopted_smart_handover == {}
        assert a not in coordinator._pending_smart_plan_refs
        assert executor.get_state(a).current_plan is original

        tracker = hass.states.get('device_tracker.a')
        assert tracker is not None
        tracker.state = 'unknown'
        await refresh(coordinator)
        assert coordinator._ev_return_status == {}
        assert a in await answers.snapshot()  # Unknown is not proof of arrival.
        tracker.state = 'home'
        coordinator._historical_ev_plans = {}  # The existing recorder retires its estimate on arrival.
        await refresh(coordinator)
        assert await answers.snapshot() == {}
        [home] = charge_plan(coordinator, times)
        assert not home.forecast_only and home.vehicle_id == a
        hass.services.async_call.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize('stale', ['none', 'became_home', 'answer_changed', 'unpriced', 'disabled'])
def test_ev_return_question_compares_a_real_solve_without_dispatch(monkeypatch, stale):
    from unittest.mock import AsyncMock
    from test_ev_price_level_ownership import _FakeHass, _FakeConfigEntry

    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    load_plan = importlib.import_module('power_sync.optimization.ev_load_plan')
    now = datetime(2026, 11, 20, 19, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    times = [now + timedelta(hours=i) for i in range(4)]
    key = 'generic_ev'
    hass = _FakeHass(states={'device_tracker.car': 'work', 'sensor.car_soc': '50'})
    tracked = hass.states.get('device_tracker.car')
    assert tracked is not None
    tracked.last_changed = now - timedelta(hours=2)
    hass.entity_registry.entities = {
        name: SimpleNamespace(entity_id=name, device_id='car') for name in ('device_tracker.car', 'sensor.car_soc')
    }
    entry = _FakeConfigEntry()
    entry.options = {'generic_charger_enabled': True, 'generic_charger_soc_entity': 'sensor.car_soc'}
    entry_data = hass.data['power_sync'][entry.entry_id]
    entry_data['automation_store']._data['vehicle_charging_configs'] = [
        {'vehicle_id': key, 'return_prompt_threshold': 0 if stale == 'disabled' else 1}
    ]
    plan = load_plan.EVChargePlan(
        vehicle_id=key, max_power_kw=(0., 2.4, 0., 0.), energy_needed_kwh=2.4, charge_efficiency=1.,
        allow_grid=(False,) * 4, allow_battery=(True,) * 4, forecast_only=True,
    )
    buy, sell = [.05, .5, .5, .5], [0., .8, 0., 0.]
    optimizer = battery.BatteryOptimizer(capacity_wh=4000, max_charge_w=3000, max_discharge_w=3000,
                                         backup_reserve=.05, interval_minutes=60, horizon_hours=4)

    def compare(plans):
        return optimizer.optimize(
            import_prices=buy, export_prices=sell, solar_forecast=[0] * 4, load_forecast=[0] * 4,
            current_soc=.95, schedule_timestamps=times, ev_plan=plans,
            allow_grid_charge=False, allow_battery_export=[True] * 4,
        )

    baseline = compare([])
    status = {'away': True, 'source': 'no_return_evidence'}
    coordinator = SimpleNamespace(
        hass=hass, _entry=entry, _enabled=True, _config=SimpleNamespace(interval_minutes=60),
        _ev_return_status={key: status}, _last_optimizer_result=baseline,
        _last_priced_import_mask=[True, stale != 'unpriced', True, True], _last_display_export_prices=sell,
    )

    async def alternative(*, ev_plan_override):
        assert ev_plan_override == [plan]
        tracker = hass.states.get('device_tracker.car')
        assert tracker is not None
        if stale == 'became_home':
            tracker.state = 'home'
        if stale == 'answer_changed':
            coordinator._smart_availability_generation = 1
        return compare(ev_plan_override)

    solve = AsyncMock(side_effect=alternative)
    prompt = _extract_coordinator_method('_update_local_ev_return_question')
    asyncio.run(prompt(coordinator, baseline, solve, [], {key: plan}, times, buy, sell, 0))
    assert coordinator._last_optimizer_result is baseline
    hass.services.async_call.assert_not_awaited()
    if stale == 'none':
        assert status['question_value'] == pytest.approx(1.80)
        assert status['question_window'][0] == times[1].isoformat()
        assert [choice['id'] for choice in status['question_options']] == ['before', 'after', 'not_tonight']

        restored_status = {'away': True, 'source': 'no_return_evidence'}
        restore = _extract_coordinator_method('_restore_local_ev_return_questions')
        coordinator._ev_return_status = {key: restored_status}
        restore(coordinator, entry, entry_data, now + timedelta(minutes=10))
        assert restored_status['question_value'] == status['question_value']
        assert restored_status['question_at'] == status['question_at']
        restore(coordinator, entry, entry_data, now + timedelta(minutes=70))
        assert [choice['id'] for choice in restored_status['question_options']] == ['after', 'not_tonight']

        # A new absence must not inherit a prior answer prompt.
        tracker = hass.states.get('device_tracker.car')
        assert tracker is not None
        tracker.last_changed = now + timedelta(minutes=75)
        coordinator._ev_return_status[key] = {'away': True, 'source': 'no_return_evidence'}
        restore(coordinator, entry, entry_data, now + timedelta(minutes=75))
        assert 'question_at' not in coordinator._ev_return_status[key]
        assert coordinator._local_ev_return_questions == {}
    else:
        assert 'question_at' not in status
    assert solve.await_count == (0 if stale == 'disabled' else 1)


@pytest.mark.parametrize(('owner', 'power_w', 'continuing'), [
    ('smart_schedule_solar_surplus', 0, False),
    ('smart_schedule_solar_surplus', 1500, False),
    ('smart_schedule', 0, False),
    ('smart_schedule', 1500, True),
])
def test_paid_smart_boost_plans_from_physical_session_not_logical_charging_flag(
    monkeypatch, owner, power_w, continuing,
):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    now = datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    slots = [now + timedelta(minutes=5 * i) for i in range(3)]
    hass, entry = _Hass(profile_a_soc='45'), _Entry()
    entry.options = {**entry.options, 'generic_charger_evac_boost_cutoff_soc': 40}
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=5)
    original_get = hass.states.get
    meter = SimpleNamespace(state=str(power_w), attributes={'unit_of_measurement': 'W'}, last_reported=now)
    hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else original_get(entity)
    profile = 'shared_ev_profile_a'
    hass.data['power_sync'][entry.entry_id]['ev_ownership'] = {'generic_ev': {
        'owner': 'powersync', 'owner_mode': owner, 'active_profile_id': profile,
    }}
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings.from_dict({
        'vehicle_id': profile, 'enabled': True, 'charger_type': 'generic', 'voltage': 230,
        'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32,
    })
    state = executor.get_state(profile)
    state.is_charging = True
    state.current_plan = ev_planner.ChargingPlan(profile, 45, 52, slots[1].isoformat(), .6, windows=[
        ev_planner.PlannedChargingWindow(slots[0].isoformat(), slots[1].isoformat(),
                                         'grid_offpeak', 7.36, .6, 25., 'legacy'),
    ])
    state.current_plan.charger_power_kw = 7.36
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=5))
    [plan] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, slots, retail_import_prices=[.25] * 3)
    assert plan.smart_boost_cutoff_soc == pytest.approx(.4)
    assert plan.initially_charging is continuing
    if not continuing:
        module = importlib.import_module('power_sync.optimization.battery_optimizer')
        result = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
            max_discharge_w=10000, interval_minutes=5, horizon_hours=1).optimize(
            import_prices=[.25] * 3, export_prices=[0.] * 3,
            solar_forecast=[2.446, 0., 0.], load_forecast=[1.082, 0., 0.],
            current_soc=.402, allow_grid_charge=False, ev_plan=[plan], schedule_timestamps=slots)
        assert result.feasible and result.solver_used == 'highs'
        sources = result.ev_source_by_vehicle_w[profile]
        assert sources['grid'][0] + sources['solar'][0] >= 1379.8


@pytest.mark.parametrize('running', [False, True])
def test_native_paid_smart_keeps_grid_available_below_evac_boost_cutoff(monkeypatch, running):
    from test_shared_pause_evac_behavior import setup

    now = datetime(2026, 12, 2, 2, 35, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    slots = [now + timedelta(minutes=5 * i) for i in range(3)]
    profile = 'shared_ev_profile_a'
    hass, entry, _, _, params, runtime, lease = setup('sigenergy')
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=5)
    entry.options['sigenergy_evac_battery_boost_cutoff_soc'] = 40
    params.update(owner_mode='smart_schedule', dynamic_mode='battery_target')
    lease.update(owner_mode='smart_schedule', session_id='session')
    runtime.update(charging_started=running, session_id='session')
    data = hass.data['power_sync'][entry.entry_id]
    data['observed_sigenergy_charger_state'] = SimpleNamespace(
        charger_type='evac', status='c1' if running else 'b2', is_connected=True,
        is_charging=running, power_kw=7.36 if running else 0.,
    )
    data['observed_sigenergy_charger_state_at'] = now
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings.from_dict({
        'vehicle_id': profile, 'enabled': True, 'charger_type': 'sigenergy',
        'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32,
    })
    state = executor.get_state(profile)
    state.is_charging = running
    state.current_plan = ev_planner.ChargingPlan(profile, 35, 50, slots[1].isoformat(), .60, windows=[
        ev_planner.PlannedChargingWindow(slots[0].isoformat(), slots[1].isoformat(),
                                         'grid_offpeak', 7.36, .60, 25., 'legacy'),
    ])
    state.current_plan.charger_power_kw = 7.36
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=5))
    [plan] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, slots, retail_import_prices=[.25] * 3)
    assert plan.smart_boost_cutoff_soc == pytest.approx(.4)
    assert plan.initially_charging is running
    module = importlib.import_module('power_sync.optimization.battery_optimizer')
    result = module.BatteryOptimizer(capacity_wh=40_000, max_charge_w=0,
        max_discharge_w=10000, interval_minutes=5, horizon_hours=1).optimize(
        import_prices=[.25] * 3, export_prices=[0.] * 3,
        solar_forecast=[0.] * 3, load_forecast=[.8, .8, .8], current_soc=.33,
        allow_grid_charge=False, disable_idle=True, ev_plan=[plan], schedule_timestamps=slots)
    assert result.feasible and result.solver_used == 'highs'
    sources = result.ev_source_by_vehicle_w[profile]
    assert sources['battery'][0] == pytest.approx(0.)
    assert sources['grid'][0] >= 1380.


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('sample', ['running', 'stale', 'idle', 'wrong_owner'])
def test_smart_solar_continuity_input_requires_bound_running_draw(monkeypatch, backend, sample):
    from test_shared_pause_evac_behavior import setup
    from test_shared_loadpoint_action_guard import actions

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    slots = [now + timedelta(minutes=5 * i) for i in range(4)]
    profile = 'shared_ev_profile_a'
    hass, entry, _, physical, params, runtime, lease = setup(backend)
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=10)
    owner = 'smart_schedule_solar_surplus' if sample != 'wrong_owner' else 'solar_surplus'
    params.update(owner_mode=owner, sigenergy_charger_type='evac')
    lease.update(owner_mode=owner, session_id='session')
    runtime.update(charging_started=True, session_id='session')
    sample_at = now - (timedelta(minutes=8) if sample == 'stale' else timedelta())
    watts = 0 if sample == 'idle' else 1800
    data = hass.data['power_sync'][entry.entry_id]
    data['dynamic_ev_state'] = actions._dynamic_ev_state[entry.entry_id]
    if backend == 'sigenergy':
        data['observed_sigenergy_charger_state'] = SimpleNamespace(
            charger_type='evac', status='c1', is_connected=True, is_charging=True, power_kw=watts / 1000,
        )
        data['observed_sigenergy_charger_state_at'] = sample_at
    else:
        original_get = hass.states.get
        meter = SimpleNamespace(state=str(watts), attributes={'unit_of_measurement': 'W'}, last_reported=sample_at)
        hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else original_get(entity)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings.from_dict({
        'vehicle_id': profile, 'enabled': True, 'charger_type': backend,
        'voltage': 230, 'phases': 1, 'min_charge_amps': 6, 'max_charge_amps': 32,
    })
    state = executor.get_state(profile)
    state.is_charging = True  # Not sufficient evidence on its own.
    state.current_plan = ev_planner.ChargingPlan(profile, 40, 50, slots[-1].isoformat(), .5, windows=[
        ev_planner.PlannedChargingWindow(slots[0].isoformat(), slots[2].isoformat(),
                                         'solar_surplus', 4., .5, 0., 'legacy'),
    ])
    state.current_plan.charger_power_kw = 4.
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=5))
    try:
        [plan] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, slots, retail_import_prices=[.25] * 4)
        assert plan.vehicle_id == profile
        assert plan.smart_solar_continuity is (sample == 'running')
        if sample == 'running':
            optimizer = importlib.import_module('power_sync.optimization.battery_optimizer')
            ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
            surplus = optimizer.EVChargePlan(profile, (0., 4., 4., 0.), 0., min_power_kw=1.38,
                allow_grid=(False,) * 4, allow_battery=(False,) * 4,
                optional_capacity_kwh=1., optional_value_per_ac_kwh=.35)
            joined = ev_load.merge_deadline_opportunity(plan, surplus)
            solver = optimizer.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_charge_w=0, max_discharge_w=0)
            result = solver.optimize(import_prices=[.25] * 4, export_prices=[0.] * 4, solar_forecast=[2., 4., 4., 0.],
                load_forecast=[0.] * 4, current_soc=1., allow_battery_export=False, allow_grid_charge=False,
                ev_plan=joined, schedule_timestamps=slots)
            assert result.feasible and result.solver_used == 'highs'
            assert result.ev_charge_by_vehicle_w[profile][1:3] == pytest.approx([4000., 4000.])
            assert result.ev_smart_overlap_slots[profile][1:3] == [True, False]
            result.schedule.last_updated = now
            coordinator._pending_ev_charge_plan = (joined,)
            coordinator._current_schedule = result.schedule
            coordinator._last_display_import_prices = [.25] * 4
            data['optimization_coordinator'] = coordinator
            coordinator._enabled = True
            _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
            adopted = executor.get_execution_plan(profile, state)
            assert adopted is not state.current_plan
            next_window = next(window for window in adopted.windows if window.start_time == slots[1].isoformat())
            assert next_window.source == 'solar_surplus' and next_window.estimated_power_kw == pytest.approx(4.)
            assert not any(window.start_time == slots[2].isoformat() for window in adopted.windows)
    finally:
        actions._dynamic_ev_state.pop(entry.entry_id, None)


def test_joint_plan_drops_cached_ev_demand_for_disabled_sigenergy(monkeypatch):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    now = datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    slots = [now + timedelta(minutes=5 * i) for i in range(3)]
    hass, entry = _Hass(profile_a_soc='35'), _Entry()
    entry.options = {**entry.options, 'generic_charger_enabled': False,
                     'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    profile = 'shared_ev_profile_a'
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings(vehicle_id=profile, enabled=True, charger_type='sigenergy')
    draft = ev_planner.ChargingPlan(profile, 35, 50, slots[-1].isoformat(), 0.5, windows=[
        ev_planner.PlannedChargingWindow(slots[0].isoformat(), slots[-1].isoformat(),
                                         'grid_offpeak', 7.36, 0.5, 20., 'legacy'),
    ])
    draft.charger_power_kw = 7.36
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
                                  _enabled=True, _config=SimpleNamespace(interval_minutes=5))
    build = _extract_coordinator_method('_build_ev_charge_plan')
    [intent] = build(coordinator, slots, retail_import_prices=[0.2] * 3)
    assert intent.vehicle_id == profile and intent.energy_needed_kwh == 0.5
    entry.options['sigenergy_charger_enabled'] = False
    assert not build(coordinator, slots, retail_import_prices=[0.2] * 3)
    assert executor.get_state(profile).current_plan is draft


@pytest.mark.parametrize(('backend', 'configured_min', 'hardware_min'), [
    ('generic', 5, 6), ('sigenergy', 5, 6), ('sigenergy', 8, 8),
])
def test_shared_smart_draft_and_solver_respect_charger_minimum(
    monkeypatch, backend, configured_min, hardware_min,
):
    from unittest.mock import AsyncMock
    from test_shared_loadpoint_action_guard import _Entry, _Hass, actions

    now = datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    slots = [now + timedelta(minutes=5 * i) for i in range(4)]
    hass, entry = _Hass(profile_a_soc='35'), _Entry()
    if backend == 'sigenergy':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac'}
    hass.states.get('number.shared_ev_amps').attributes.update(min=6, max=32, step=1)
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=10)
    profile = 'shared_ev_profile_a'
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    settings = ev_planner.AutoScheduleSettings.from_dict({
        'vehicle_id': profile, 'enabled': True, 'charger_type': backend,
        'min_charge_amps': configured_min, 'max_charge_amps': 32, 'voltage': 230, 'phases': 1,
    })
    executor._settings[profile] = settings
    draft = ev_planner.ChargingPlan(profile, 35, 52, slots[-1].isoformat(), 1.15 / 12, windows=[
        ev_planner.PlannedChargingWindow(slots[0].isoformat(), slots[-1].isoformat(),
                                         'grid_offpeak', 7.36, 1.15 / 12, 20., 'legacy'),
    ])
    draft.charger_power_kw = 7.36
    draft.charging_power_step_kw = .23
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    prices = [.20, .21, .22, .23]
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=5), _last_display_import_prices=prices)
    [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, slots, retail_import_prices=prices)
    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    optimizer = battery.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_discharge_w=0)
    result = optimizer.optimize(import_prices=prices, export_prices=[0.] * 4,
        solar_forecast=[0.] * 4, load_forecast=[0.] * 4, current_soc=.46,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=intent, schedule_timestamps=slots)
    assert result.feasible and result.solver_used == 'highs'
    watts = result.ev_charge_by_vehicle_w[profile]
    assert intent.min_power_kw == pytest.approx(hardware_min * .23)
    assert any(w > 0 for w in watts)
    assert all(w == 0 or actions._optimizer_ev_ceiling_amps(
        w / 1000, voltage=230, phases=1, min_amps=hardware_min, max_amps=32) >= hardware_min
        for w in watts), watts
    plan_charging = AsyncMock(return_value=draft)
    monkeypatch.setattr(executor.planner, 'plan_charging', plan_charging)
    asyncio.run(executor._regenerate_plan(profile, settings, executor.get_state(profile), current_soc=35))
    call = plan_charging.await_args
    assert call is not None and call.kwargs['minimum_charging_power_kw'] == pytest.approx(hardware_min * .23)
    assert settings.min_charge_amps == configured_min  # resolution must not rewrite user settings


@pytest.mark.parametrize('solar_refill', [False, True])
def test_smart_solar_starts_without_battery_refill_through_rolling_adoption(monkeypatch, solar_refill):
    from test_shared_loadpoint_action_guard import _Entry, _Hass
    from unittest.mock import AsyncMock
    battery = importlib.import_module('power_sync.optimization.battery_optimizer')

    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    clock = [now]
    monkeypatch.setattr(_ha_dt, "now", lambda: clock[0])
    monkeypatch.setattr(_ha_dt, "parse_datetime", datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, "UTC", timezone.utc, raising=False)
    stamps = [now + timedelta(hours=i) for i in range(5)]
    hass, entry = _Hass(profile_a_soc="45"), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    planner = ev_planner.ChargingPlanner(hass, entry)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        vehicle_id=profile, enabled=True, min_battery_to_start=40,
        priority=ev_planner.ChargingPriority.SOLAR_ONLY,
    )
    monkeypatch.setattr(planner, '_get_solar_surplus_config', AsyncMock(return_value={}))
    state = executor.get_state(profile)
    state.current_plan = ev_planner.ChargingPlan(profile, 45, 50, stamps[3].isoformat(), 2.5,
        windows=[ev_planner.PlannedChargingWindow(stamps[2].isoformat(), stamps[3].isoformat(),
                                                  'solar_surplus', 3., 2.5, 0., 'surplus')])
    state.current_plan.charger_power_kw = 3.
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=60),
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    build = _extract_coordinator_method('_build_ev_charge_plan')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    opt = battery.BatteryOptimizer(capacity_wh=40_000, max_charge_w=8000, max_discharge_w=10_000,
        backup_reserve=.05, efficiency=1., interval_minutes=60, horizon_hours=5)
    opt.terminal_weight = 0.
    buy = [.29, .24, .33, .35, .35]
    pv = [0., 2. if solar_refill else 0., 3., 0., 0.]
    soc = .355
    for i in range(3):
        clock[0] = stamps[i]
        coordinator._last_display_import_prices = buy[i:]
        [intent] = build(coordinator, stamps[i:], retail_import_prices=buy[i:])
        assert intent.min_start_soc[2 - i] == 0.
        assert not intent.allow_grid[2 - i] and not intent.allow_battery[2 - i]
        options = dict(import_prices=buy[i:], export_prices=[.02] * (5-i))
        result = opt.optimize(**options, solar_forecast=pv[i:], load_forecast=[0.] * (5-i),
            current_soc=soc, allow_battery_export=False, ev_plan=[intent], schedule_timestamps=stamps[i:])
        assert result.feasible and not result.degraded and result.solver_used == 'highs'

        final = opt.reconcile_result_with_schedule(result, result.schedule, **options,
            solar=pv[i:], load=[0.] * (5-i), initial_soc=soc)
        assert max(final.grid_import_w) < 1.
        final.schedule.last_updated = clock[0]
        coordinator._current_schedule = final.schedule
        coordinator._pending_ev_charge_plan = [intent]
        adopt(coordinator, final)
        adopted = executor.get_execution_plan(profile, state)
        assert adopted.windows
        if i == 2:
            assert final.schedule.actions[0].ev_charge_w == pytest.approx(2500, abs=1.)
            decision = asyncio.run(planner.should_charge_now(profile, adopted, 3., 33., soc * 100,
                min_battery_soc=40, priority=ev_planner.ChargingPriority.SOLAR_ONLY))
            assert decision[0]
        else:
            assert final.schedule.actions[0].action != 'charge'
            # Simulate only the first emitted battery action before replanning.
            soc = final.schedule.actions[0].soc


@pytest.mark.parametrize('home_soc, max_discharge_w, expected_source', [
    (.38, 0, 'grid'), (.38, 8000, 'battery'), (.34, 8000, None),
])
def test_smart_grid_window_ignores_start_minimum_but_keeps_consume_floor(
    monkeypatch, home_soc, max_discharge_w, expected_source,
):
    from test_shared_loadpoint_action_guard import _Entry, _Hass
    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    stamps = [now + timedelta(minutes=5 * i) for i in range(3)]
    hass, entry = _Hass(profile_a_soc='45'), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    planner = ev_planner.ChargingPlanner(hass, entry)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        vehicle_id=profile, enabled=True, min_battery_to_start=40,
        consume_battery_level=35, max_grid_price_cents=35.)
    draft = ev_planner.ChargingPlan(profile, 45, 50, stamps[1].isoformat(), .12,
        windows=[ev_planner.PlannedChargingWindow(stamps[0].isoformat(), stamps[1].isoformat(),
                                                   'grid_offpeak', 3., .12, 25., 'paid')])
    draft.charger_power_kw = 3.
    executor.get_state(profile).current_plan = draft
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=5))
    prices = [.25] * 3
    [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, stamps, retail_import_prices=prices)
    opt = BatteryOptimizer(capacity_wh=40_000, max_charge_w=0, max_discharge_w=max_discharge_w,
        backup_reserve=.05, efficiency=1., interval_minutes=5, horizon_hours=1, terminal_weight=0.)
    result = opt.optimize(import_prices=prices, export_prices=[0.] * 3, solar_forecast=[0.] * 3,
        load_forecast=[0.] * 3, current_soc=home_soc, allow_grid_charge=False,
        allow_battery_export=False, disable_idle=True, ev_plan=intent, schedule_timestamps=stamps)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    sources = result.ev_source_by_vehicle_w[profile]
    if expected_source is None:
        assert result.schedule.actions[0].ev_charge_w == pytest.approx(0., abs=.2)
        return
    assert sources[expected_source][0] >= 1379.8
    assert sources['battery' if expected_source == 'grid' else 'grid'][0] == pytest.approx(0., abs=.2)
    assert result.grid_import_w[0] == pytest.approx(sources['grid'][0], abs=.2)
    assert result.schedule.actions[0].battery_discharge_w == pytest.approx(sources['battery'][0], abs=.2)


@pytest.mark.parametrize('backend', ['generic', 'evac'])
def test_confirmed_free_grid_enters_current_smart_lane_without_draft_window(monkeypatch, backend):
    from test_shared_loadpoint_action_guard import _Entry, _Hass, actions
    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    monkeypatch.setattr(actions, '_smart_schedule_effective_authorizations', {})
    now = datetime(2026, 12, 31, 0, 6, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    start = now - timedelta(minutes=1)
    step = timedelta(minutes=5)
    stamps = [start + i*step for i in range(4)]
    hass, entry = _Hass(profile_a_soc='45'), _Entry()
    entry.options = dict(entry.options)
    if backend == 'evac':
        entry.options.update(generic_charger_enabled=False, sigenergy_charger_enabled=True,
                             sigenergy_charger_type='evac', sigenergy_charger_host='charger.invalid')
    hass.states.get('sensor.connected_vehicle').last_changed = start
    profile = 'shared_ev_profile_a'
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 50
    settings.voltage, settings.phases, settings.min_charge_amps, settings.max_charge_amps = 230, 1, 6, 16
    executor.get_state(profile).current_plan = ev_planner.ChargingPlan(profile, 45, 50, stamps[-1].isoformat(), 2., windows=[])
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    monkeypatch.setattr(executor.planner, '_is_grid_charging_blocked_at', lambda _: False)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
                                  _enabled=True, _config=SimpleNamespace(interval_minutes=5))
    current = dict(channelType='general', type='CurrentInterval', startTime=start.isoformat(),
                   endTime=(start+step).isoformat(), duration=5, perKwh=-1.5, estimate=False)
    hass.data['power_sync'][entry.entry_id].update(optimization_coordinator=coordinator,
        amber_coordinator=SimpleNamespace(data={'current': [current]}))
    actions.record_smart_schedule_effective_authorization(entry, profile, allowed=True, source='grid_free', hass=hass)

    build = _extract_coordinator_method('_build_ev_charge_plan')
    prices = [-.015, .25, .25, .25]
    [plan] = build(coordinator, stamps, retail_import_prices=prices)
    assert plan.window_source[0] == 'grid_free' and plan.allow_grid[0] and not plan.allow_battery[0]
    assert plan.max_power_kw[0] >= 1.38
    result = BatteryOptimizer(max_charge_w=0, max_discharge_w=0, interval_minutes=5, horizon_hours=1).optimize(
        import_prices=prices, export_prices=[0.]*4, solar_forecast=[0.]*4, load_forecast=[0.]*4,
        current_soc=.5, allow_battery_export=False, ev_plan=[plan], schedule_timestamps=stamps)
    assert result.feasible and not result.degraded and result.ev_source_by_vehicle_w[profile]['grid'][0] >= 1379
    result.schedule.last_updated = now
    coordinator._pending_ev_charge_plan = [plan]
    coordinator._last_display_import_prices = prices
    coordinator._current_schedule = result.schedule
    coordinator._get_current_action = lambda: result.schedule.actions[0]
    _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result, settlement_import_prices=prices)
    adopted = coordinator._adopted_smart_handover[profile]
    physical = 'generic_ev' if backend == 'generic' else 'sigenergy_charger'
    params = dict(owner_mode='smart_schedule', active_logical_vehicle_id=profile,
                  _smart_handover_plan_id=id(adopted['plan']), _smart_handover_source='grid_free')
    checks = []
    monkeypatch.setattr(actions, '_trace_ev_check', lambda *args, **kwargs: checks.append((args[3:], kwargs)))
    assert actions._shared_smart_handover_adopted(hass, entry, physical, params), checks
    current['estimate'] = True
    assert not actions._shared_smart_handover_adopted(hass, entry, physical, params)
    [forecast] = build(coordinator, stamps, retail_import_prices=prices)
    assert forecast.max_power_kw[0] == 0 and forecast.max_power_kw[1:] == plan.max_power_kw[1:]


@pytest.mark.parametrize('backend', ['generic', 'evac'])
def test_smart_paid_topup_through_adopted_site_plan(monkeypatch, backend):
    from test_shared_loadpoint_action_guard import _Entry, _Hass
    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    now = datetime(2026, 12, 19, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'DEFAULT_TIME_ZONE', timezone.utc, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    stamps = [now + timedelta(hours=i) for i in range(4)]
    prices = [.31, 0., .31, .31]
    hass, entry = _Hass(profile_a_soc='44'), _Entry()
    if backend == 'evac':
        entry.options = {**entry.options, 'generic_charger_enabled': False,
                         'sigenergy_charger_enabled': True, 'sigenergy_charger_type': 'evac',
                         'sigenergy_charger_host': 'charger.invalid'}
    hass.states.get('sensor.connected_vehicle').last_changed = now - timedelta(minutes=1)
    profile = 'shared_ev_profile_a'
    planner = ev_planner.ChargingPlanner(hass, entry)
    monkeypatch.setattr(planner, '_get_grid_capacity_kw', lambda: 5.0)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    settings = executor.get_settings(profile)
    settings.enabled, settings.target_soc = True, 80
    settings.priority = ev_planner.ChargingPriority.COST_OPTIMIZED
    settings.max_grid_price_cents = 35.
    settings.min_charge_amps, settings.max_charge_amps = 6, 16
    settings.voltage, settings.phases = 230, 1
    draft = asyncio.run(planner._plan_cost_optimized(
        vehicle_id=profile, current_soc=44, target_soc=80, target_time=stamps[3],
        energy_needed_kwh=5.68, charger_power_kw=3.68, surplus_forecast=[],
        price_forecast=[ev_planner.PriceForecast(stamp.isoformat(), price * 100, 0., 'offpeak')
                        for stamp, price in zip(stamps, prices)],
        max_grid_price_cents=35.,
    ))
    draft.charger_power_kw = 3.68
    state = executor.get_state(profile)
    state.current_plan = draft
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
        _enabled=True, _config=SimpleNamespace(interval_minutes=60),
        _last_display_import_prices=prices,
        _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
        coordinator, stamps, retail_import_prices=prices, priced_slots=[True] * 4,
    )
    solver = BatteryOptimizer(interval_minutes=60, horizon_hours=4, max_grid_import_w=5000,
                              max_discharge_w=0)
    result = solver.optimize(import_prices=prices, export_prices=[0.] * 4,
        solar_forecast=[0.] * 4, load_forecast=[.5] * 4, current_soc=.5,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=intent, schedule_timestamps=stamps)
    assert result.feasible and not result.degraded and result.solver_used == 'highs'
    assert result.ev_source_by_vehicle_w[profile]['grid'] == pytest.approx([0., 3680., 2000., 0.], abs=1.)
    assert result.ev_solver_deadlines[profile][0][2] == pytest.approx(0.)
    assert max(result.grid_import_w) <= 5000.
    result.schedule.last_updated = now
    coordinator._current_schedule = result.schedule
    coordinator._pending_ev_charge_plan = [intent]
    _extract_coordinator_method('_adopt_solved_ev_series')(coordinator, result)
    adopted = executor.get_execution_plan(profile, state)
    assert adopted is not draft and adopted.estimated_grid_kwh == pytest.approx(5.68)
    assert not asyncio.run(planner.should_charge_now(profile, adopted, 0., 31., 50.))[0]
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize('opportunity_value,weekday_cap,legacy_future', [
    (None, None, False), (.05, None, False), (.35, None, False), (None, 10.0, False),
    (None, None, True),
])
def test_real_smart_solve_drives_the_display_and_live_window(monkeypatch, opportunity_value, weekday_cap, legacy_future):
    from copy import copy
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from test_shared_loadpoint_action_guard import _Entry, _Hass, actions

    from power_sync.optimization.battery_optimizer import BatteryOptimizer

    now = datetime(2026, 8, 21, 22 if weekday_cap is not None else 0, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, "now", lambda: now)
    monkeypatch.setattr(_ha_dt, "parse_datetime", datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, "UTC", timezone.utc, raising=False)
    stamps = [now + timedelta(hours=i) for i in range(4)]
    hass, entry = _Hass(profile_a_soc="50"), _Entry()
    hass.states.get('sensor.connected_vehicle').last_changed = now
    profile = 'shared_ev_profile_a'
    draft = ev_planner.ChargingPlan(profile, 50, 55, stamps[3].isoformat(), 2.0, windows=[
        ev_planner.PlannedChargingWindow(stamps[0].isoformat(), stamps[1].isoformat(),
                                         "grid_offpeak", 2.0, 2.0, 25.0, "legacy"),
    ])
    draft.charger_power_kw = 2.0
    planner = ev_planner.ChargingPlanner(hass, entry)
    executor = ev_planner.AutoScheduleExecutor(hass, entry, planner)
    settings = ev_planner.AutoScheduleSettings.from_dict({
        "enabled": True, "vehicle_id": profile, "max_grid_price_cents": 25.,
        **({"departure_max_grid_price_cents": {str(stamps[3].weekday()): weekday_cap}}
           if weekday_cap is not None else {}),
    })
    executor._settings[profile] = settings
    state = executor.get_state(profile)
    state.current_plan = draft
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: executor)
    coordinator = SimpleNamespace(hass=hass, config_entry=entry, _ev_integration_enabled=True,
         _enabled=True, _config=SimpleNamespace(interval_minutes=60),
         _last_display_import_prices=[.25, .12, .25, .25],
         _last_planned_ev_load_forecast_w=None, _last_effective_ev_load_forecast_w=None)
    intents = _extract_coordinator_method("_build_ev_charge_plan")(
        coordinator, stamps, retail_import_prices=coordinator._last_display_import_prices,
    )
    intent = intents[0] if intents else None
    if weekday_cap is None:
        assert intent is not None
        assert intent.smart_optimizer_only_slots == (False, True, True, False)
    if legacy_future:
        draft.windows.append(ev_planner.PlannedChargingWindow(
            stamps[1].isoformat(), stamps[2].isoformat(), 'grid_cheap', 2., 2., 12., 'legacy',
        ))
        [intent] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, stamps, retail_import_prices=coordinator._last_display_import_prices,
        )
        assert not intent.smart_optimizer_only_slots[1]
    if opportunity_value is not None:
        assert intent is not None
        ev_load = importlib.import_module('power_sync.optimization.ev_load_plan')
        price = type(intent)(vehicle_id=profile, max_power_kw=(0., 4., 0., 0.),
            energy_needed_kwh=0., charge_efficiency=1., optional_capacity_kwh=8.,
            optional_value_per_ac_kwh=opportunity_value, allow_battery=(False,) * 4)
        intent = ev_load.merge_deadline_opportunity(intent, price)
    # Isolate paid-grid price and overlapping mode selection from battery supply.
    optimizer = BatteryOptimizer(interval_minutes=60, horizon_hours=4, max_discharge_w=0)
    result = optimizer.optimize(import_prices=[.25, .08, .25, .25], export_prices=[0.] * 4,
        solar_forecast=[0.] * 4, load_forecast=[0.] * 4, current_soc=1.,
        allow_grid_charge=False, allow_battery_export=False, ev_plan=intent,
        schedule_timestamps=stamps)
    assert result.feasible and not result.degraded and result.solver_used == "highs"
    if weekday_cap is not None:
        assert not any(result.ev_charge_by_vehicle_w.get(profile, []))
        return
    price_wins = opportunity_value == .35
    assert result.ev_charge_by_vehicle_w[profile] == pytest.approx(
        [0, 4000 if price_wins else 2000, 0, 0], abs=1,
    )
    result.schedule.last_updated = now
    coordinator._current_schedule = result.schedule
    coordinator._pending_ev_charge_plan = [intent]
    # The five-minute preview can refresh while the real solve works with
    # the prior draft. Its changing forecast is not dispatch authority.
    refreshed = copy(draft)
    refreshed.windows = [replace(draft.windows[0], price_cents_kwh=22.0)]
    state.current_plan = refreshed
    _extract_coordinator_method("_adopt_solved_ev_series")(coordinator, result)
    hass.data["power_sync"][entry.entry_id]["optimization_coordinator"] = coordinator
    monkeypatch.setattr(planner, "_get_solar_surplus_config", AsyncMock(return_value={}))
    adopted = executor.get_execution_plan(profile, state)
    assert state.current_plan is refreshed
    assert adopted is not refreshed
    # The 17:17 refresh recomputed remaining kWh from a one-point SoC change.
    # It was not a change to the selected car, deadline, or source policy.
    soc_refresh = copy(refreshed)
    soc_refresh.current_soc += 1
    soc_refresh.energy_needed_kwh -= .5
    state.current_plan = soc_refresh
    assert executor.get_execution_plan(profile, state) is adopted
    soc_refresh.current_soc = soc_refresh.target_soc
    soc_refresh.energy_needed_kwh = 0
    assert executor.get_execution_plan(profile, state) is state.current_plan
    state.current_plan = refreshed
    if price_wins:
        assert adopted.can_meet_target and not adopted.windows
        monkeypatch.setattr(_ha_dt, "now", lambda: stamps[1])
        assert not asyncio.run(planner.should_charge_now(profile, adopted, 0.0, 12.0, 100))[0]
        return
    assert [(win.start_time, win.price_cents_kwh) for win in adopted.windows] == [(stamps[1].isoformat(), 12.0)]
    assert adopted.estimated_cost_cents == pytest.approx(24.0)
    assert not asyncio.run(planner.should_charge_now(profile, adopted, 0.0, 25.0, 100))[0]
    monkeypatch.setattr(_ha_dt, "now", lambda: stamps[1])
    assert asyncio.run(planner.should_charge_now(profile, adopted, 0.0, 12.0, 100))[2] == "grid_cheap"
    if legacy_future:
        assert stamps[1] not in coordinator._adopted_smart_handover[profile]['optimizer_only_starts']
        assert executor.get_execution_plan(profile, state) is adopted
        site = hass.data['power_sync'][entry.entry_id]
        site['ev_ownership'] = {'generic_ev': {
            'owner': 'powersync', 'owner_mode': 'smart_schedule',
            'active_profile_id': profile, 'session_id': 'paid-smart',
        }}
        site['dynamic_ev_state'] = {'generic_ev': {
            'active': True, 'active_profile_id': profile, 'session_id': 'paid-smart',
            'charging_started': True, 'current_amps': 8,
            'params': {'owner_mode': 'smart_schedule', 'charger_type': 'generic',
                       'active_logical_vehicle_id': profile},
        }}
        monkeypatch.setitem(actions._dynamic_ev_state, entry.entry_id, site['dynamic_ev_state'])
        get_entity = hass.states.get
        power = SimpleNamespace(state='2000', attributes={'unit_of_measurement': 'W'},
                                last_reported=stamps[1] - timedelta(seconds=2))
        ev_load = importlib.import_module('power_sync.ev_load')
        monkeypatch.setattr(ev_load, 'utc_now', lambda: stamps[1])
        monkeypatch.setattr(hass.states, 'get', lambda key: (
            power if key == 'sensor.shared_ev_power' else get_entity(key)))
        [idle] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, stamps[1:], retail_import_prices=coordinator._last_display_import_prices[1:],
        )
        assert idle.max_power_kw[0] == 0.0  # This is not a fresh-start exception.
        state.is_charging = True
    [rolled] = _extract_coordinator_method("_build_ev_charge_plan")(
        coordinator, stamps[1:], retail_import_prices=coordinator._last_display_import_prices[1:],
    )
    assert rolled.max_power_kw[0] == 2.0
    assert rolled.smart_optimizer_only_slots[0]
    [repriced] = _extract_coordinator_method("_build_ev_charge_plan")(
        coordinator, stamps[1:], retail_import_prices=[.26, .25, .25],
    )
    assert repriced.max_power_kw[0] == 0.0
    if legacy_future:
        power.state = '0'
        [no_draw] = _extract_coordinator_method('_build_ev_charge_plan')(
            coordinator, stamps[1:], retail_import_prices=coordinator._last_display_import_prices[1:],
        )
        assert no_draw.max_power_kw[0] == 0.0
    # Live free grid keeps its own authorization even inside an optimizer window.
    assert asyncio.run(planner.should_charge_now(profile, adopted, 0.0, 0.0, 100))[2] == "grid_free"
    selector = hass.states.get('sensor.connected_vehicle')
    state.current_plan = replace(refreshed, target_time=stamps[2].isoformat())
    assert executor.get_execution_plan(profile, state) is state.current_plan
    state.current_plan = refreshed
    state.settings_revision += 1
    assert executor.get_execution_plan(profile, state) is refreshed
    state.settings_revision -= 1
    assert executor.get_execution_plan(profile, state) is adopted
    selector.last_changed = stamps[1]  # Even a switch away and back invalidates the plan.
    assert executor.get_execution_plan(profile, state) is refreshed
    _extract_coordinator_method("_adopt_solved_ev_series")(coordinator, result)
    assert profile not in coordinator._adopted_smart_handover


def test_internal_ev_forecast_prorates_trimmed_time_critical_window():
    """Optimizer demand must start at the trimmed boundary and conserve energy."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 7, 24, 2, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    plan = ev_planner.ChargingPlan(
        vehicle_id="ev",
        current_soc=57,
        target_soc=80,
        target_time="2026-07-24T05:00:00",
        energy_needed_kwh=19.1666666667,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T02:23:45",
                end_time="2026-07-24T03:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=4.4466666667,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T03:00:00",
                end_time="2026-07-24T04:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
            ev_planner.PlannedChargingWindow(
                start_time="2026-07-24T04:00:00",
                end_time="2026-07-24T05:00:00",
                source="grid_offpeak",
                estimated_power_kw=7.36,
                estimated_energy_kwh=7.36,
                price_cents_kwh=50.0,
                reason="target_deadline",
            ),
        ],
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=32,
        voltage=230,
        phases=1,
    )
    executor = SimpleNamespace(
        _state={"ev": SimpleNamespace(current_plan=plan)},
        _settings={"ev": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(
            coordinator,
            36,
        )
        ev_load = [
            sum(values[index] for values in components.values())
            for index in range(36)
        ] if components else None
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert ev_load is not None
    assert ev_load[:4] == [0.0, 0.0, 0.0, 0.0]
    assert ev_load[4] == pytest.approx(1840.0)
    assert max(ev_load) == pytest.approx(7360.0)
    assert sum(ev_load) / 1000 * (5 / 60) == pytest.approx(
        plan.energy_needed_kwh
    )


def test_internal_ev_forecast_ignores_disabled_vehicle_beside_enabled_vehicle():
    """Only the enabled vehicle may contribute to a multi-EV optimiser overlay."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 11, 12, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    disabled_plan = ev_planner.ChargingPlan(
        vehicle_id="tessy",
        current_soc=50,
        target_soc=80,
        target_time="2026-08-11T14:00:00",
        energy_needed_kwh=4.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-11T12:00:00+10:00",
                end_time="2026-08-11T14:00:00+10:00",
                source="grid_peak",
                estimated_power_kw=2.0,
                estimated_energy_kwh=4.0,
                price_cents_kwh=31.0,
                reason="cached_disabled_plan",
            ),
        ],
    )
    enabled_plan = ev_planner.ChargingPlan(
        vehicle_id="w3rt1e",
        current_soc=64,
        target_soc=80,
        target_time="2026-08-11T14:00:00",
        energy_needed_kwh=4.0,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time="2026-08-11T12:00:00+10:00",
                end_time="2026-08-11T14:00:00+10:00",
                source="grid_peak",
                estimated_power_kw=2.0,
                estimated_energy_kwh=4.0,
                price_cents_kwh=31.0,
                reason="enabled_plan",
            ),
        ],
    )
    executor = SimpleNamespace(
        _state={
            "tessy": SimpleNamespace(current_plan=disabled_plan),
            "w3rt1e": SimpleNamespace(current_plan=enabled_plan),
        },
        _settings={
            "tessy": SimpleNamespace(
                enabled=False,
                max_charge_amps=10,
                voltage=230,
                phases=1,
            ),
            "w3rt1e": SimpleNamespace(
                enabled=True,
                max_charge_amps=10,
                voltage=230,
                phases=1,
            ),
        },
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(
            coordinator,
            24,
        )
        ev_load = [
            sum(values[index] for values in components.values())
            for index in range(24)
        ] if components else None
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert ev_load == pytest.approx([2000.0] * 24)


def test_internal_ev_forecast_suppresses_price_blocked_plan_but_keeps_deadline():
    """Cached non-executable windows must not become optimiser household load."""
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    def plan(vehicle_id, priority):
        return ev_planner.ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=60,
            target_soc=80,
            target_time=None,
            energy_needed_kwh=2.3,
            windows=[
                ev_planner.PlannedChargingWindow(
                    start_time=now.isoformat(),
                    end_time=(now + timedelta(hours=1)).isoformat(),
                    source="grid_peak",
                    estimated_power_kw=2.3,
                    estimated_energy_kwh=2.3,
                    price_cents_kwh=31.0,
                    reason="cached_plan",
                )
            ],
            priority=priority,
            # Deliberately stale: current settings below are authoritative.
            max_grid_price_cents=40.0,
        )

    def settings(priority):
        return SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
        get_effective_priority=lambda _weekday: priority,
        get_effective_max_grid_price=lambda _weekday: 25.0,
        )
    executor = SimpleNamespace(
        _state={
            "w3rt1e": SimpleNamespace(
                current_plan=plan("w3rt1e", "cost_optimized")
            ),
            "tessy": SimpleNamespace(
                current_plan=plan("tessy", "time_critical")
            ),
        },
        _settings={
            "w3rt1e": settings("cost_optimized"),
            "tessy": settings("time_critical"),
        },
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert set(components) == {"tessy"}
    assert components["tessy"] == pytest.approx([2300.0] * 12)


def test_internal_ev_forecast_applies_per_day_policy_across_midnight():
    """Each slot uses its own local weekday, not the window start weekday."""
    now = datetime(2026, 8, 17, 23, 30, tzinfo=timezone(LOCAL_OFFSET))
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    plan = ev_planner.ChargingPlan(
        vehicle_id="ev",
        current_soc=60,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=2.3,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.isoformat(),
                end_time=(now + timedelta(hours=1)).isoformat(),
                source="grid_peak",
                estimated_power_kw=2.3,
                estimated_energy_kwh=2.3,
                price_cents_kwh=30.0,
                reason="cross_midnight",
            )
        ],
        priority="cost_optimized",
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
        get_effective_priority=lambda _weekday: "cost_optimized",
        get_effective_max_grid_price=lambda weekday: 40.0 if weekday == 0 else 20.0,
    )
    executor = SimpleNamespace(
        _state={"ev": SimpleNamespace(current_plan=plan)},
        _settings={"ev": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert components["ev"][:6] == pytest.approx([2300.0] * 6)
    assert components["ev"][6:] == pytest.approx([0.0] * 6)



def test_internal_ev_forecast_uses_departure_day_before_midnight():
    """A real departure uses its policy day on both sides of midnight."""
    now = datetime(2026, 8, 17, 23, 30, tzinfo=timezone(LOCAL_OFFSET))
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now

    plan = ev_planner.ChargingPlan(
        vehicle_id="ev",
        current_soc=60,
        target_soc=80,
        target_time=(now + timedelta(hours=1)).isoformat(),
        energy_needed_kwh=2.3,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.isoformat(),
                end_time=(now + timedelta(hours=1)).isoformat(),
                source="grid_peak",
                estimated_power_kw=2.3,
                estimated_energy_kwh=2.3,
                price_cents_kwh=30.0,
                reason="cross_midnight",
            )
        ],
        priority="cost_optimized",
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
        get_effective_priority=lambda _weekday: "cost_optimized",
        get_effective_max_grid_price=lambda weekday: 40.0 if weekday == 0 else 20.0,
    )
    executor = SimpleNamespace(
        _state={"ev": SimpleNamespace(current_plan=plan)},
        _settings={"ev": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
    )
    ev_planner.set_auto_schedule_executor(executor)

    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert components == {}  # all 12 slots are excluded by departure policy


def test_internal_ev_forecast_suppresses_grid_slots_blocked_by_demand_window():
    brisbane_tz = timezone(timedelta(hours=10))
    now = datetime(2026, 8, 18, 16, 0, tzinfo=brisbane_tz)
    old_now = _ha_dt.now
    old_executor = ev_planner.get_auto_schedule_executor()
    _ha_dt.now = lambda: now
    plan = ev_planner.ChargingPlan(
        vehicle_id="car",
        current_soc=60,
        target_soc=80,
        target_time=None,
        energy_needed_kwh=2.3,
        windows=[
            ev_planner.PlannedChargingWindow(
                start_time=now.isoformat(),
                end_time=(now + timedelta(hours=1)).isoformat(),
                source="grid_peak",
                estimated_power_kw=2.3,
                estimated_energy_kwh=2.3,
                price_cents_kwh=10.0,
                reason="cached_plan",
            )
        ],
        priority="time_critical",
        max_grid_price_cents=25.0,
    )
    settings = SimpleNamespace(
        enabled=True,
        max_charge_amps=10,
        voltage=230,
        phases=1,
    )
    executor = SimpleNamespace(
        _state={"car": SimpleNamespace(current_plan=plan)},
        _settings={"car": settings},
        _sync_charger_params_from_vehicle_configs=lambda *_args: None,
        planner=SimpleNamespace(
            _is_grid_charging_blocked_at=lambda _timestamp: True
        ),
    )
    ev_planner.set_auto_schedule_executor(executor)
    try:
        coordinator = SimpleNamespace(
            _config=SimpleNamespace(interval_minutes=5),
            _price_timestamps=lambda count: [
                now + timedelta(minutes=5 * index) for index in range(count)
            ],
        )
        components = _extract_coordinator_method(
            "_get_ev_planned_load_components"
        )(coordinator, 12)
    finally:
        _ha_dt.now = old_now
        ev_planner.set_auto_schedule_executor(old_executor)

    assert components == {}


@pytest.mark.parametrize("selection,expected", [("a", ["shared_ev_profile_a"]), ("b", ["shared_ev_profile_b"]), ("none", [])])
@pytest.mark.parametrize("only_legacy", [False, True])
@pytest.mark.parametrize("backend,physical", [("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")])
def test_shared_price_projection_collects_only_selected_profile(monkeypatch, selection, expected, only_legacy, backend, physical):
    entry = SimpleNamespace(entry_id="entry", data={}, options={
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_ev",
        "shared_loadpoint_profile_a_name": "A", "shared_loadpoint_profile_a_state": "a",
        "shared_loadpoint_profile_b_name": "B", "shared_loadpoint_profile_b_state": "b",
        "generic_charger_enabled": backend == "generic",
        "sigenergy_charger_enabled": backend == "sigenergy", "sigenergy_charger_type": "evac",
    })
    configs = [{"vehicle_id": i, "charger_type": backend} for i in
               (physical, "shared_ev_profile_a", "shared_ev_profile_b")]
    if only_legacy:
        configs = configs[:1]
    hass = SimpleNamespace(data={"power_sync": {"entry": {"automation_store":
        SimpleNamespace(_data={"vehicle_charging_configs": configs})}}},
        states=SimpleNamespace(get=lambda _: SimpleNamespace(state=selection)))
    async def no_vehicles(*args, **kwargs): return []
    async def home(*args, **kwargs): return "home"
    async def plugged(*args, **kwargs): return True
    async def soc(*args, **kwargs): return 30
    monkeypatch.setattr(ev_planner, "discover_all_tesla_vehicles", no_vehicles)
    monkeypatch.setattr(ev_planner, "get_ev_location", home)
    monkeypatch.setattr(ev_planner, "is_ev_plugged_in", plugged)
    monkeypatch.setattr(ev_planner, "_configured_ble_prefixes", lambda *a, **k: [])
    monkeypatch.setattr(ev_planner, "_get_vehicle_charger_params", lambda *a, **k: {"max_charge_amps": 32, "voltage": 230, "phases": 1})
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, "_get_ev_soc", soc)
    monkeypatch.setattr(executor, "_get_home_battery_soc", soc)
    snapshots = asyncio.run(executor.collect_projection_snapshots())
    assert [s.vehicle_id for s in snapshots] == expected


@pytest.mark.parametrize('backend, status, expected', [
    ('generic', 'stopped', True), ('generic', 'disconnected', False),
    ('generic', 'unavailable', False), ('sigenergy', True, True), ('sigenergy', None, False),
])
def test_shared_projection_uses_bound_charger_instead_of_tesla_location(monkeypatch, backend, status, expected):
    from unittest.mock import AsyncMock

    profile = 'shared_ev_profile_a'
    now = _ha_dt.now()
    entry = SimpleNamespace(entry_id='entry', data={}, options={
        'shared_loadpoint_connected_vehicle_entity': 'sensor.selected',
        'shared_loadpoint_profile_a_name': 'A', 'shared_loadpoint_profile_a_state': 'a',
        'shared_loadpoint_profile_b_name': 'B', 'shared_loadpoint_profile_b_state': 'b',
        'generic_charger_enabled': backend == 'generic', 'generic_charger_status_entity': 'sensor.connector',
        'generic_charger_amps_entity': 'number.current',
        'sigenergy_charger_enabled': backend == 'sigenergy', 'sigenergy_charger_type': 'evac',
    })
    configs = [{'vehicle_id': profile, 'charger_type': backend, 'battery_capacity_kwh': 37.1,
                **({'max_charge_amps': 32} if backend == 'sigenergy' else {})}]
    states = {'sensor.selected': SimpleNamespace(state='a', last_changed=now),
              'sensor.connector': SimpleNamespace(state=status),
              'number.current': SimpleNamespace(state='6', attributes={'min': 6, 'max': 30})}
    hass = SimpleNamespace(data={'power_sync': {'entry': {'automation_store':
                           SimpleNamespace(_data={'vehicle_charging_configs': configs})}}},
                           states=SimpleNamespace(get=states.get))
    monkeypatch.setattr(ev_planner, 'get_ev_location', AsyncMock(return_value='unknown'))
    monkeypatch.setattr(ev_planner, 'is_ev_plugged_in', AsyncMock(return_value=False))
    monkeypatch.setattr(ev_planner, '_read_sigenergy_charger_plugged_state', AsyncMock(return_value=status))
    monkeypatch.setattr(ev_planner, 'discover_all_tesla_vehicles', AsyncMock(return_value=[]))
    monkeypatch.setattr(ev_planner, '_configured_ble_prefixes', lambda *a, **k: [])
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: None)
    executor = ev_planner.PriceLevelChargingExecutor(hass, entry)
    monkeypatch.setattr(executor, '_get_ev_soc', AsyncMock(return_value=33))
    monkeypatch.setattr(executor, '_get_home_battery_soc', AsyncMock(return_value=100))
    snapshot, = asyncio.run(executor.collect_projection_snapshots())
    opportunistic_headroom_kwh = importlib.import_module(
        'power_sync.optimization.price_level_projection').opportunistic_headroom_kwh
    assert (opportunistic_headroom_kwh(snapshot) is not None) is expected
    if expected:
        assert snapshot.location == 'home'
        assert dict(snapshot.options)['min_power_w'] == 1380
        assert snapshot.charger_power_w == (6900 if backend == 'generic' else 7360)
        # Exercise the existing economic pair with the real connected snapshot,
        # a live, Solar-eligible request, and a full home battery. The future
        # forecast never grants authority on its own.
        mod = importlib.import_module('power_sync.optimization.price_level_projection')
        battery = importlib.import_module('power_sync.optimization.battery_optimizer')
        build = _extract_coordinator_method('_build_price_level_projection')
        merge = _extract_coordinator_method('_merge_shared_opportunity')
        adopt = _extract_coordinator_method('_adopt_solved_ev_series')
        monkeypatch.setitem(build.__globals__, 'build_price_level_projection', mod.build_price_level_projection)
        monkeypatch.setitem(build.__globals__, 'PriceLevelProjection', mod.PriceLevelProjection)
        monkeypatch.setattr(ev_planner, 'get_price_level_executor', lambda: executor)
        monkeypatch.setattr(executor, '_get_settings', lambda: {
            'enabled': True, 'recovery_soc': 50, 'recovery_price_cents': 10, 'opportunity_price_cents': 5,
        })
        monkeypatch.setattr(executor, 'is_grid_charging_blocked_at', lambda _: False)
        ev_pricing = importlib.import_module('power_sync.automations.ev_pricing')
        monkeypatch.setattr(ev_pricing, 'get_automation_import_price', lambda *_: 1.)
        entry.options.update(solar_opportunistic_policy='economic', price_level_timing='optimize_timing')
        runtime = hass.data['power_sync']['entry']
        stored = runtime['automation_store']._data
        stored['solar_surplus_config'] = {'enabled': True, 'home_battery_minimum': 80, 'household_buffer_kw': .5}
        stored['price_level_charging'] = {'enabled': True}
        lucky_now = now.replace(second=0, microsecond=0)
        stamps = [lucky_now + timedelta(minutes=5*i) for i in range(4)]
        monkeypatch.setattr(_ha_dt, 'now', lambda: lucky_now)
        prices = [.01, .04, .60, .60]
        coordinator = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True,
            _last_display_import_prices=prices, _price_timestamps=lambda _: stamps,
            _config=SimpleNamespace(interval_minutes=5), _last_planned_ev_load_forecast_w=None,
            _last_effective_ev_load_forecast_w=None)
        runtime['optimization_coordinator'] = coordinator
        projection = asyncio.run(build(coordinator, len(stamps)))
        joint, = projection.joint_price_plans
        assert joint.max_power_kw[0] == 0. and joint.optional_capacity_kwh > 0
        assert joint.max_power_kw[1] > 0. and joint.allow_grid[1]
        assert not any(joint.allow_battery)
        request = {'mode': 'price_level_recovery', 'profile': profile, 'generation':'test',
            'decided_at': lucky_now, 'selection_changed': now, 'allow_grid': False, 'allow_battery': False,
            'power_kw': 3., 'min_power_kw': 1.38, 'solar_arbitrated': True, 'price_cents': 1.,
            'price_level_timing':'optimize_timing', 'price_config': stored['price_level_charging'],
            'solar_config': stored['solar_surplus_config'],
            'economic_solar': (6.9, 1.38, .8, .7, .5, False, 0.)}
        runtime['_shared_opportunity_request'] = request
        plans = merge(coordinator, [joint], stamps)
        assert plans[0].current_economic_solar is not None
        coordinator._pending_ev_charge_plan = plans
        result = battery.BatteryOptimizer(interval_minutes=5, horizon_hours=1, max_charge_w=0,
            max_discharge_w=0).optimize(import_prices=prices, export_prices=[0.]*4,
            solar_forecast=[7.5, 0., 0., 0.], load_forecast=[1.]*4, current_soc=1.,
            allow_grid_charge=False, allow_battery_export=False, ev_plan=plans, schedule_timestamps=stamps)
        assert result.feasible and not result.degraded
        adopt(coordinator, result)
        assert coordinator._adopted_shared_opportunity['winning_mode'] == 'solar_surplus'
        sources = result.ev_source_by_vehicle_w[profile]
        assert sources['solar'][0] >= 1380 and sources['battery'][0] == sources['grid'][0] == 0.


def test_shared_optimizer_loadpoint_aliases_are_canonicalized():
    canonical = _extract_coordinator_method("_canonical_ev_loadpoint_ids")
    entry = SimpleNamespace(data={}, options={
        "shared_loadpoint_connected_vehicle_entity": "sensor.connected_ev",
        "shared_loadpoint_profile_a_name": "A", "shared_loadpoint_profile_a_state": "a",
        "shared_loadpoint_profile_b_name": "B", "shared_loadpoint_profile_b_state": "b",
        "generic_charger_enabled": True,
    })
    coordinator = SimpleNamespace(_entry=entry)
    ids = ["shared_ev_profile_a", "shared_ev_profile_b", "generic_ev"]
    assert canonical(coordinator, ids) == {key: "generic_ev" for key in ids}


def test_internal_ev_arbitration_uses_max_for_one_loadpoint_and_sum_for_distinct():
    """Smart and Price-Level candidates share a charger without stacking."""
    merge = _extract_coordinator_method("_merge_internal_ev_load_components")
    coordinator = SimpleNamespace(
        _canonical_ev_loadpoint_ids=lambda identifiers: {
            "fleet_vin": "physical_a",
            "ble_alias": "physical_a",
            "other": "physical_b",
        },
    )

    effective, smart, price = merge(
        coordinator,
        n_intervals=2,
        smart_components={"fleet_vin": [7000, 0]},
        price_components={
            "ble_alias": (3600, 7200),
            "other": (2000, 2000),
        },
    )

    assert effective == pytest.approx([9000, 9200])
    assert smart == pytest.approx([7000, 0])
    assert price == pytest.approx([2000, 9200])

    suppressed_effective, suppressed_smart, suppressed_price = merge(
        coordinator,
        n_intervals=2,
        smart_components={"fleet_vin": [7000, 0]},
        price_components={
            "ble_alias": (3600, 7200),
            "other": (2000, 2000),
        },
        suppressed_loadpoints={"physical_a"},
    )

    assert suppressed_effective == pytest.approx([2000, 2000])
    assert suppressed_smart == pytest.approx([0, 0])
    assert suppressed_price == pytest.approx([2000, 2000])


def test_price_level_projection_payload_is_versioned_and_array_aligned():
    payload_method = _extract_coordinator_method("_price_level_projection_payload")
    now = datetime(2026, 8, 17, 8, 0, tzinfo=timezone.utc)
    old_now = _ha_dt.now
    _ha_dt.now = lambda: now
    try:
        projection = SimpleNamespace(
            conditional_cap_w=(0.0, 7400.0),
            windows=(SimpleNamespace(included_in_optimizer=False,
                                     to_dict=lambda: {"id": "window"}),),
            warnings=("diagnostic",),
        )
        coordinator = SimpleNamespace(
            hass=SimpleNamespace(config=SimpleNamespace(time_zone="Australia/Brisbane")),
            _config=SimpleNamespace(interval_minutes=5),
        )
        payload = payload_method(
            coordinator,
            projection=projection,
            effective_source="internal",
            external_w=[0.0, 0.0],
            smart_w=[7000.0, 0.0],
            price_expected_w=[0.0, 7200.0],
            schedule_timestamps=[now, now + timedelta(minutes=5)],
            fixed_price_windows={"car": [0.0, 7200.0]},
        )
    finally:
        _ha_dt.now = old_now

    assert payload["schema_version"] == 1
    assert payload["timezone"] == "Australia/Brisbane"
    assert payload["interval_minutes"] == 5
    assert payload["effective_source"] == "internal"
    assert payload["components"] == {
        "external_w": [0.0, 0.0],
        "smart_schedule_w": [7000.0, 0.0],
        "price_level_expected_w": [0.0, 7200.0],
        "price_level_conditional_cap_w": [0.0, 7400.0],
    }
    assert payload["windows"] == [{"id": "window"}]
    assert payload["warnings"] == ["diagnostic"]


def test_ev_overlay_is_suppressed_when_the_lp_co_optimizes():
    """The decision variable supersedes the overlay; counting both doubles EV."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    # _build_ev_charge_plan returns one plan per vehicle.
    coordinator._ev_charge_plan = [
        SimpleNamespace(
            energy_needed_kwh=6.0,
            vehicle_id="ev",
        )
    ]

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    # Load is untouched: the car is now the solver's decision variable.
    assert load == [2000.0, 2000.0, 2000.0, 2000.0]
    assert coordinator._last_planned_ev_load_forecast_w is None


def test_policy_blocked_empty_ev_plan_suppresses_internal_overlay():
    """An empty authoritative plan means every managed EV slot is blocked."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [2000.0, 2000.0, 2000.0, 2000.0]
    assert coordinator._last_planned_ev_load_forecast_w is None


def test_empty_smart_plan_preserves_unrelated_price_level_demand():
    """A blocked/no-op Smart plan must not erase another EV loadpoint."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=None,
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []
    coordinator._price_components = {
        "price-level-ev": [6800.0, 6800.0, 0.0, 0.0]
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [8800.0, 8800.0, 2000.0, 2000.0]


def test_blocked_smart_loadpoint_still_suppresses_price_level_takeover():
    """A blocked Smart owner protects its loadpoint, not unrelated EVs."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=None,
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = []
    coordinator._policy_loadpoints = ["smart-ev"]
    coordinator._price_components = {
        "smart-ev": [6800.0, 6800.0, 0.0, 0.0],
        "other-ev": [1200.0, 1200.0, 0.0, 0.0],
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [3200.0, 3200.0, 2000.0, 2000.0]


def test_current_only_opportunity_preserves_future_price_projection():
    coordinator = _FakeOverlayCoordinator(external_forecast=None, internal_forecast=None,
                                           ev_integration_enabled=True)
    coordinator._price_components = {'ev': [6800.0, 6800.0, 6800.0, 0.0]}
    coordinator._internal_forecast = [3000.0, 0.0, 0.0, 0.0]
    def merge(_plans, _timestamps):
        coordinator._pending_shared_opportunity = {'profile': 'ev'}
        return [SimpleNamespace(vehicle_id='ev', energy_needed_kwh=0,
                                opportunity_power_kw=4)]
    coordinator._merge_shared_opportunity = merge
    load = _run_overlay(coordinator, [2000.0] * 4)
    assert load == [2000.0, 8800.0, 8800.0, 2000.0]


def test_lp_plan_suppresses_only_its_loadpoint_overlay():
    """Co-optimizing one EV must retain independent Price-Level demand."""
    coordinator = _FakeOverlayCoordinator(
        external_forecast=None,
        internal_forecast=[3000.0, 3000.0, 0.0, 0.0],
        ev_integration_enabled=True,
    )
    coordinator._ev_charge_plan = [
        SimpleNamespace(
            energy_needed_kwh=6.0,
            vehicle_id="ev",
        )
    ]
    coordinator._price_components = {
        "ev": [6800.0, 6800.0, 0.0, 0.0],
        "other-ev": [1200.0, 1200.0, 0.0, 0.0],
    }

    load = _run_overlay(coordinator, [2000.0, 2000.0, 2000.0, 2000.0])

    assert load == [3200.0, 3200.0, 2000.0, 2000.0]


@pytest.mark.parametrize('resolution', ['confirmed_return', 'confirmed_disconnect', 'timeout'])
def test_unknown_selector_preserves_one_pending_smart_plan_without_dispatch_authority(monkeypatch, resolution):
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    now = datetime(2026, 12, 23, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    times = [now + timedelta(minutes=5*i) for i in range(4)]
    hass, entry = _Hass(profile_a_soc='50'), _Entry()
    selector = hass.states.get('sensor.connected_vehicle')
    selector.last_changed = now - timedelta(minutes=30)
    profile = 'shared_ev_profile_a'
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings(enabled=True, vehicle_id=profile)
    state = executor.get_state(profile)
    draft = ev_planner.ChargingPlan(profile, 50, 60, times[3].isoformat(), .5, windows=[
        ev_planner.PlannedChargingWindow(times[0].isoformat(), times[3].isoformat(), 'grid_offpeak', 4., .5, 10., 'window'),
    ])
    state.current_plan = draft
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    old_series = [4000., 4000., 0., 0.]
    coordinator = SimpleNamespace(
        hass=hass, config_entry=entry, _enabled=True, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=5), _last_ev_charge_by_vehicle_w={profile: old_series},
        _adopted_smart_handover={profile: {'plan': draft}},
    )
    hass.data['power_sync'][entry.entry_id]['optimization_coordinator'] = coordinator
    build = _extract_coordinator_method('_build_ev_charge_plan')
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    [initial] = build(coordinator, times, retail_import_prices=[.10]*4)
    assert not initial.forecast_only
    assert executor._reconcile_shared_profile_plan_eligibility(profile)

    selector.state, selector.last_changed = 'unknown', now
    assert not executor._reconcile_shared_profile_plan_eligibility(profile)
    assert state.current_plan is draft
    assert executor.get_execution_plan(profile, state) is None
    [pending] = build(coordinator, times, retail_import_prices=[.10]*4)
    assert pending.vehicle_id == profile and pending.forecast_only
    assert pending.max_power_kw[0] == 0 and any(pending.max_power_kw[1:])
    coordinator._pending_ev_charge_plan = [pending]
    adopt(coordinator, SimpleNamespace(schedule=SimpleNamespace(last_updated=now, actions=[]),
                                       ev_charge_by_vehicle_w={profile: [0., 4000., 0., 0.]}))
    assert coordinator._last_ev_charge_by_vehicle_w is None
    assert coordinator._pending_unverified_smart_allocation[1] == tuple(old_series)
    assert profile not in coordinator._adopted_smart_handover

    if resolution == 'confirmed_return':
        selector.state, selector.last_changed = 'tank', now + timedelta(seconds=2)
        now += timedelta(seconds=2)
        [resolved] = build(coordinator, times, retail_import_prices=[.10]*4)
        assert not resolved.forecast_only
        assert coordinator._pending_smart_selector[-1] == selector.last_changed
        assert coordinator._last_ev_charge_by_vehicle_w is None  # Nothing old became executable.
        coordinator._pending_ev_charge_plan = [resolved]
        adopt(coordinator, SimpleNamespace(schedule=SimpleNamespace(last_updated=now, actions=[]),
                                           ev_charge_by_vehicle_w={profile: [0.] * 4}))
        assert coordinator._last_ev_charge_by_vehicle_w == {profile: [0.] * 4}
        assert coordinator._pending_unverified_smart_allocation is None
        return
    if resolution == 'confirmed_disconnect':
        selector.state, selector.last_changed = 'none', now + timedelta(seconds=2)
    else:
        now += timedelta(seconds=31)
    assert not build(coordinator, times, retail_import_prices=[.10]*4)
    assert not executor._reconcile_shared_profile_plan_eligibility(profile)
    assert state.current_plan is None
    assert coordinator._pending_unverified_smart_allocation is None


def test_measured_smart_minimum_shortfall_requests_only_one_current_slot_solve(monkeypatch):
    from unittest.mock import Mock
    from test_shared_pause_evac_behavior import setup
    from test_shared_loadpoint_action_guard import actions

    hass, entry, _, physical, params, runtime, lease = setup('generic')
    now = datetime(2026, 12, 23, 0, tzinfo=timezone.utc)
    times = [now + timedelta(minutes=5*i) for i in range(4)]
    slot = times[0]
    now = now + timedelta(seconds=30)
    monkeypatch.setattr(_ha_dt, 'now', lambda: now)
    monkeypatch.setattr(_ha_dt, 'parse_datetime', datetime.fromisoformat, raising=False)
    monkeypatch.setattr(_ha_dt, 'UTC', timezone.utc, raising=False)
    profile = 'shared_ev_profile_a'
    changed = times[0] - timedelta(minutes=15)
    hass.states.get('sensor.connected_vehicle').last_changed = changed
    params.update(owner_mode='smart_schedule')
    runtime.update(session_id='paid', charging_started=True, ownership=lease)
    lease.update(owner_mode='smart_schedule', session_id='paid')
    entry.options = {**entry.options, 'electricity_provider': 'amber'}
    data = hass.data['power_sync'][entry.entry_id]
    data['amber_coordinator'] = SimpleNamespace(data={'current': [dict(
        type='CurrentInterval', channelType='general', estimate=False,
        endTime=times[1].isoformat(), duration=5, perKwh=20.,
    )]})
    executor = ev_planner.AutoScheduleExecutor(hass, entry, ev_planner.ChargingPlanner(hass, entry))
    executor._settings[profile] = ev_planner.AutoScheduleSettings(
        enabled=True, vehicle_id=profile, max_grid_price_cents=35.,
    )
    state = executor.get_state(profile)
    state.current_plan = ev_planner.ChargingPlan(profile, 50, 60, times[3].isoformat(), .5, windows=[
        ev_planner.PlannedChargingWindow(times[0].isoformat(), times[3].isoformat(), 'grid_offpeak', 4., .5, 20., 'window'),
    ])
    opt = SimpleNamespace(hass=hass, config_entry=entry, _enabled=True, _ev_integration_enabled=True,
        _config=SimpleNamespace(interval_minutes=5),
        _current_schedule=SimpleNamespace(actions=[SimpleNamespace(timestamp=t) for t in times]),
        _schedule_settings_reoptimization=Mock())
    data['optimization_coordinator'] = opt
    monkeypatch.setattr(ev_planner, 'get_auto_schedule_executor', lambda: executor)
    monkeypatch.setattr(actions, '_price_source_meter', lambda *args: 1.38)
    share = (.05, 1.33, 0.)
    monkeypatch.setattr(actions, '_exact_smart_grid_share', lambda *args: share)
    monkeypatch.setattr(actions, '_optimizer_ev_slot', lambda *args: (opt, profile, 0, 1.38))
    build = _extract_coordinator_method('_build_ev_charge_plan')
    try:
        [initial] = build(opt, times, retail_import_prices=[.20]*4)
        assert actions._request_smart_minimum_topup(hass, entry, physical, runtime, share, (1.15, 0.), 1.38, {})
        assert not actions._request_smart_minimum_topup(hass, entry, physical, runtime, share, (1.15, 0.), 1.38, {})
        [topup] = build(opt, times, retail_import_prices=[.20]*4)
        assert topup.max_power_kw[0] == pytest.approx(topup.min_power_kw)
        assert topup.max_power_kw[1:] == initial.max_power_kw[1:]
        assert topup.smart_minimum_grid_kw == pytest.approx(.23)
        assert opt._pending_smart_minimum_topup is data['_smart_minimum_topup']
        opt._schedule_settings_reoptimization.assert_called_once()
        state.settings_revision += 1
        assert actions._smart_minimum_topup_input(hass, entry, profile, changed, state.settings_revision, slot, now) is None
        hass.services.async_call.assert_not_awaited()
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('solar, expected', [(1.15, 1380.), (.9, 0.)])
def test_smart_minimum_topup_cannot_spend_more_grid_than_the_live_shortfall(solar, expected):
    battery = importlib.import_module('power_sync.optimization.battery_optimizer')
    start = datetime(2026, 12, 23, 0, tzinfo=timezone.utc)
    times = [start + timedelta(minutes=5*i) for i in range(3)]
    plan = battery.EVChargePlan('car', (1.38, 1.38, 0.), 1.38 / 12.,
        min_power_kw=1.38, charge_efficiency=1., allow_battery=(False,)*3,
        smart_minimum_grid_kw=.23)
    optimizer = battery.BatteryOptimizer(max_discharge_w=0, max_charge_w=0,
                                         interval_minutes=5, horizon_hours=1)
    result = optimizer.optimize(import_prices=[.20, .40, .40], export_prices=[0.]*3,
        solar_forecast=[solar, 0., 0.], load_forecast=[0.]*3, current_soc=.5,
        ev_plan=plan, schedule_timestamps=times, allow_grid_charge=False, allow_battery_export=False)
    assert result.feasible and not result.degraded
    assert result.ev_charge_by_vehicle_w['car'][0] == pytest.approx(expected)
    assert result.ev_source_by_vehicle_w['car']['grid'][0] <= 230 + 1e-4


def test_historical_jobs_are_displayed_but_never_published_as_ev_directives():
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    updated = datetime(2026, 11, 16, 10, tzinfo=timezone.utc)
    coordinator = SimpleNamespace(
        _last_planned_ev_load_forecast_w=None,
        _last_effective_ev_load_forecast_w=None,
        _pending_ev_charge_plan=[SimpleNamespace(vehicle_id='away-car', forecast_only=True),
                                 SimpleNamespace(vehicle_id='home-car', forecast_only=False)],
    )
    result = SimpleNamespace(
        schedule=SimpleNamespace(last_updated=updated,
            actions=[SimpleNamespace(ev_charge_w=1000), SimpleNamespace(ev_charge_w=7000)]),
        ev_charge_by_vehicle_w={'away-car': [0, 7000], 'home-car': [1000, 0]},
        ev_source_by_vehicle_w={},
    )
    adopt(coordinator, result)
    assert coordinator._last_ev_charge_by_vehicle_w == {'home-car': [1000, 0]}
    assert coordinator._last_planned_ev_load_forecast_w == [1000, 7000]
    assert coordinator._last_ev_charge_schedule_updated is updated


def test_adopted_ev_display_counts_fixed_and_solved_loadpoints_once():
    adopt = _extract_coordinator_method('_adopt_solved_ev_series')
    coordinator = SimpleNamespace(
        _last_planned_ev_load_forecast_w=[1200., 1200.],
        _last_effective_ev_load_forecast_w=[1200., 1200.],
        _pending_ev_charge_plan=[SimpleNamespace(vehicle_id='smart-car', forecast_only=False)],
    )
    result = SimpleNamespace(
        schedule=SimpleNamespace(last_updated=datetime(2026, 11, 16, 10, tzinfo=timezone.utc),
            actions=[SimpleNamespace(ev_charge_w=0), SimpleNamespace(ev_charge_w=7000)]),
        ev_charge_by_vehicle_w={'smart-car': [0, 7000]}, ev_source_by_vehicle_w={},
    )
    adopt(coordinator, result, fixed_ev_load_w=[1200., 1200.])
    assert coordinator._last_ev_charge_by_vehicle_w == {'smart-car': [0, 7000]}
    assert coordinator._last_planned_ev_load_forecast_w == [1200., 8200.]
    assert coordinator._last_effective_ev_load_forecast_w == [1200., 8200.]


@pytest.mark.parametrize("preview, age, expected", [
    (False, 0, [0, 0, 0, 0, 0]), (True, 11, [0, 0, 0, 0, 0]),
    (True, 0, [12, 11.92, 0, 0, 0]),
])
def test_smart_solar_preview_uses_only_fully_covered_battery_reserve(monkeypatch, preview, age, expected):
    from unittest.mock import AsyncMock

    now = datetime(2026, 12, 2, 11, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    actions = [SimpleNamespace(timestamp=now + timedelta(minutes=5 * i),
                               battery_charge_w=1000 if i == 14 else 0,
                               soc=0.6 if i >= 36 else 0.95)
               for i in range(48) if i != 30]
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=5),
                                  current_schedule=SimpleNamespace(actions=actions,
                                      last_updated=now - timedelta(minutes=age)))
    data = {"solar_surplus_config": {"household_buffer_kw": 1, "allow_parallel_charging": True,
                                    "max_battery_charge_rate_kw": 15},
            "optimization_coordinator": coordinator}
    forecaster = ev_planner.SurplusForecaster(SimpleNamespace(data={"power_sync": {"entry-1": data}}),
                                             SimpleNamespace(entry_id="entry-1"))
    forecaster.solar_forecaster.get_solar_forecast = AsyncMock(return_value=[{"pv_estimate_kw": 14}] * 5)
    forecaster.load_estimator.update_from_history = AsyncMock()
    forecaster.load_estimator.estimate_load_at_hour = lambda _hour: (1.0, 1.0)
    # Only the advisory preview can see the 1 kW five-minute slice; do not
    # release the full reserve with a stale plan, a gap, low SoC or no coverage.
    kwargs = {"use_battery_plan": True} if preview else {}
    assert [row.surplus_kw for row in asyncio.run(forecaster.forecast_surplus(5, **kwargs))] == expected


@pytest.mark.parametrize("first_w, middle_w, last_w, overlap, expected", [
    (0, 0, 0, False, 12.0), (100, 100, 100, False, 11.9),
    (17000, 17000, 17000, False, 8.0), (0, float('nan'), 0, False, 8.0),
    (6000, 0, 1200, False, 11.66), (6000, 0, 1200, True, 8.0),
])
def test_smart_solar_preview_tracks_small_charges_and_caps_the_reserve(
    monkeypatch, first_w, middle_w, last_w, overlap, expected,
):
    from unittest.mock import AsyncMock

    now = datetime(2026, 12, 2, 11, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(ev_planner.dt_util, "now", lambda: now)
    actions = [SimpleNamespace(timestamp=now + timedelta(minutes=5 * i - 2),
                               battery_charge_w=watts, soc=.95)
               for i, watts in enumerate([first_w] + [middle_w] * 11 + [last_w])]
    if overlap:
        actions.append(SimpleNamespace(timestamp=now + timedelta(minutes=1), battery_charge_w=0, soc=.95))
    coordinator = SimpleNamespace(_enabled=True, _config=SimpleNamespace(interval_minutes=5),
                                  current_schedule=SimpleNamespace(actions=actions, last_updated=now))
    data = {"solar_surplus_config": {"household_buffer_kw": 1, "allow_parallel_charging": True,
                                    "max_battery_charge_rate_kw": 4},
            "optimization_coordinator": coordinator}
    forecaster = ev_planner.SurplusForecaster(SimpleNamespace(data={"power_sync": {"entry-1": data}}),
                                             SimpleNamespace(entry_id="entry-1"))
    forecaster.solar_forecaster.get_solar_forecast = AsyncMock(return_value=[{"pv_estimate_kw": 14}])
    forecaster.load_estimator.update_from_history = AsyncMock()
    forecaster.load_estimator.estimate_load_at_hour = lambda _hour: (1.0, 1.0)
    assert asyncio.run(forecaster.forecast_surplus(1, use_battery_plan=True))[0].surplus_kw == expected
    assert asyncio.run(forecaster.forecast_surplus(1))[0].surplus_kw == 8.0
