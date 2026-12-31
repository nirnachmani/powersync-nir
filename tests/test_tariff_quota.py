"""Regression coverage for capped custom-tariff import allowances."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import math
from pathlib import Path
import sys
import textwrap
import types
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
TEST_PACKAGE = "powersync_tariff_quota_testpkg"
package = types.ModuleType(TEST_PACKAGE)
package.__path__ = [str(COMPONENT_ROOT)]
sys.modules[TEST_PACKAGE] = package

for module_name in ("quota", "tariff_quota", "tariff_templates"):
    qualified = f"{TEST_PACKAGE}.{module_name}"
    spec = importlib.util.spec_from_file_location(
        qualified,
        COMPONENT_ROOT / f"{module_name}.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)

quota = sys.modules[f"{TEST_PACKAGE}.quota"]
tariff_quota = sys.modules[f"{TEST_PACKAGE}.tariff_quota"]
templates = sys.modules[f"{TEST_PACKAGE}.tariff_templates"]


def _ergon_tariff() -> dict:
    return templates.TARIFF_TEMPLATES["ergon_solar_sharer_12f_2026"]


def test_ergon_12f_template_has_official_rates_and_allowance() -> None:
    tariff = _ergon_tariff()
    rates = tariff["energy_charges"]["All Year"]
    allowance = tariff["import_quota"]

    assert tariff["currency"] == "AUD"
    assert tariff["daily_supply_charge"] == pytest.approx(1.77853)
    assert rates == {
        "SUPER_OFF_PEAK": pytest.approx(0.08101),
        "SHOULDER": pytest.approx(0.08101),
        "PEAK": pytest.approx(0.48902),
        "OFF_PEAK": pytest.approx(0.26412),
    }
    assert allowance["windows"] == [["11:00", "14:00"]]
    assert allowance["daily_cap_kwh"] == 24
    assert allowance["base_price_c_per_kwh"] == pytest.approx(8.101)
    assert allowance["bonus_price_c_per_kwh"] == pytest.approx(8.101)
    assert allowance["stop_grid_charging_at_quota"] is True


def test_custom_tariff_rule_rejects_malformed_time_and_caps_bonus() -> None:
    tariff = {
        "name": "Test",
        "import_quota": {
            "daily_cap_kwh": 24,
            "base_price_c_per_kwh": 8,
            "bonus_price_c_per_kwh": 9,
            "windows": [["11:00", "14:00"]],
        },
    }
    rule = tariff_quota.custom_tariff_import_quota_rule(
        tariff,
        default_timezone="Australia/Brisbane",
    )

    assert rule is not None
    assert rule.bonus_price_c_per_kwh == 8
    tariff["import_quota"]["windows"] = [["25:00", "14:00"]]
    assert (
        tariff_quota.custom_tariff_import_quota_rule(
            tariff,
            default_timezone="Australia/Brisbane",
        )
        is None
    )


def test_custom_tariff_hash_changes_when_allowance_changes() -> None:
    tariff = _ergon_tariff()
    rule = tariff_quota.custom_tariff_import_quota_rule(
        tariff,
        default_timezone="UTC",
    )
    assert rule is not None
    original = tariff_quota.custom_tariff_quota_hash(tariff, rule)
    changed = {**tariff, "import_quota": {**tariff["import_quota"], "daily_cap_kwh": 25}}
    changed_rule = tariff_quota.custom_tariff_import_quota_rule(
        changed,
        default_timezone="UTC",
    )
    assert changed_rule is not None

    assert tariff_quota.custom_tariff_quota_hash(changed, changed_rule) != original


def test_custom_tariff_ledger_settles_only_window_import_up_to_cap() -> None:
    tariff = _ergon_tariff()
    rule = tariff_quota.custom_tariff_import_quota_rule(
        tariff,
        default_timezone="UTC",
    )
    assert rule is not None
    ledger = quota.QuotaLedger((rule,))
    aest = timezone(timedelta(hours=10))
    before_window = datetime(2026, 7, 14, 10, 55, tzinfo=aest)

    ledger.observe_cumulative("import", 100, before_window)
    settled = ledger.observe_cumulative(
        "import",
        130,
        before_window + timedelta(hours=3, minutes=10),
    )

    assert ledger.state.confidence == "authoritative"
    assert settled == pytest.approx(24)
    assert ledger.remaining_kwh(
        tariff_quota.CUSTOM_TARIFF_IMPORT_RULE_ID
    ) == 0


@pytest.mark.parametrize("reset_case,expected_credit", [
    ("before_window", 18.),
    ("overlaps_window", 0.),
    ("small_decrease", 0.),
    ("earlier_fault", 0.),
])
def test_custom_tariff_daily_meter_restart_preserves_only_proven_allowance(
    reset_case, expected_credit,
):
    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    names = {
        "_ensure_custom_tariff_quota_ledger", "_energy_summary_total_kwh",
        "_settle_custom_tariff_quota_measurements", "_apply_custom_tariff_quota_optimizer_inputs",
    }
    cls = next(node for node in ast.parse(source).body
               if isinstance(node, ast.ClassDef) and node.name == "OptimizationCoordinator")
    cls.body = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in names]
    cls.bases = []
    ns: dict[str, Any] = dict(
        QuotaLedger=quota.QuotaLedger, QuotaLedgerState=quota.QuotaLedgerState,
        custom_tariff_import_quota_rule=tariff_quota.custom_tariff_import_quota_rule,
        custom_tariff_quota_hash=tariff_quota.custom_tariff_quota_hash,
        CUSTOM_TARIFF_IMPORT_RULE_ID=tariff_quota.CUSTOM_TARIFF_IMPORT_RULE_ID,
        tariff_datetime=quota.tariff_datetime, math=math, datetime=datetime, Any=Any,
        _LOGGER=SimpleNamespace(info=lambda *args: None),
    )
    exec(compile(ast.Module(body=[cls], type_ignores=[]), "<custom-quota-coordinator>", "exec"), ns)
    coordinator = ns["OptimizationCoordinator"]()
    coordinator.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Australia/Brisbane"))
    coordinator._custom_tariff = _ergon_tariff
    coordinator._schedule_cost_save = lambda: None
    totals = {"grid_import_today_kwh": 12.}
    coordinator._get_energy_data = lambda: {"energy_summary": totals}
    midnight = datetime.fromisoformat("2026-07-15T00:00:00+10:00")
    now = midnight
    ns["dt_util"] = SimpleNamespace(now=lambda: now)

    def sample(hour, minute, total):
        nonlocal now
        now = midnight + timedelta(hours=hour, minutes=minute)
        totals["grid_import_today_kwh"] = total
        return coordinator._settle_custom_tariff_quota_measurements(now, 0.)

    assert sample(0, 1, 12.) == 0.
    if reset_case == "earlier_fault":
        assert sample(0, 30, 11.9) == 0.
    assert sample(11 if reset_case == "overlaps_window" else 1, 2,
                  11.9 if reset_case == "small_decrease" else 0.) == 0.
    sample(11, 5 if reset_case == "overlaps_window" else 0, 1.)
    earned = sample(12, 0, 7.)
    coordinator._price_timestamps = lambda n: [now]
    coordinator._last_display_import_prices = [0.08101]
    coordinator._apply_custom_tariff_quota_optimizer_inputs([0.08101], [0.])
    ledger = coordinator._custom_tariff_quota_ledger

    if expected_credit:
        assert earned == pytest.approx(6.)
        assert ledger.state.source_kind["import"] == "daily_resettable_total"
    assert coordinator._last_zerocharge_bonus_cap_kwh == pytest.approx(expected_credit)
    assert coordinator._last_display_import_prices == pytest.approx([0. if expected_credit else 0.08101])
    assert ledger.state.confidence == ("authoritative" if expected_credit else "unknown")


def test_optimizer_wires_custom_quota_groups_limits_and_persistence() -> None:
    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()

    assert "def _apply_custom_tariff_quota_optimizer_inputs(" in source
    assert "def _apply_custom_tariff_quota_grid_charge_limit(" in source
    assert "self._capture_provider_quota_measurements_before_plan()" in source
    assert "import_group_ids=self._last_import_bonus_group_ids" in source
    assert '"provider": "custom_tariff"' in source
    assert "custom_tariff_quota_contract(tariff, rule, ledger)" in source

    api_source = (COMPONENT_ROOT / "__init__.py").read_text()
    assert "raw_import_quota = data.get(\"import_quota\")" in api_source
    assert "Import allowance requires a valid HH:MM window" in api_source


def test_exhausted_allowance_restores_post_cap_display_price() -> None:
    coordinator_path = COMPONENT_ROOT / "optimization" / "coordinator.py"
    source = coordinator_path.read_text()
    module = ast.parse(source)
    method = next(
        child
        for node in module.body
        if isinstance(node, ast.ClassDef)
        and node.name == "OptimizationCoordinator"
        for child in node.body
        if isinstance(child, ast.FunctionDef)
        and child.name == "_apply_custom_tariff_quota_optimizer_inputs"
    )
    namespace = {
        "CUSTOM_TARIFF_IMPORT_RULE_ID": (
            tariff_quota.CUSTOM_TARIFF_IMPORT_RULE_ID
        ),
        "_LOGGER": SimpleNamespace(info=lambda *args, **kwargs: None),
        "dt_util": SimpleNamespace(
            now=lambda: datetime(
                2026,
                7,
                31,
                11,
                0,
                tzinfo=timezone(timedelta(hours=10)),
            )
        ),
        "tariff_datetime": quota.tariff_datetime,
    }
    segment = ast.get_source_segment(source, method)
    assert segment is not None
    exec(textwrap.dedent(segment), namespace)

    tariff = _ergon_tariff()
    rule = tariff_quota.custom_tariff_import_quota_rule(
        tariff,
        default_timezone="Australia/Brisbane",
    )
    assert rule is not None
    state = quota.QuotaLedgerState(
        tariff_day="2026-07-31",
        timezone_token="Australia/Brisbane",
        confidence="authoritative",
        settled_kwh={
            tariff_quota.CUSTOM_TARIFF_IMPORT_RULE_ID: rule.daily_cap_kwh,
        },
    )
    ledger = quota.QuotaLedger((rule,), state)
    timestamps = [
        datetime(
            2026,
            7,
            31,
            11,
            0,
            tzinfo=timezone(timedelta(hours=10)),
        ),
        datetime(
            2026,
            8,
            1,
            11,
            0,
            tzinfo=timezone(timedelta(hours=10)),
        ),
    ]
    coordinator = SimpleNamespace(
        _last_display_import_prices=[0.08101, 0.08101],
        _last_grid_charge_cap_import_prices=[0.08101, 0.08101],
        _ensure_custom_tariff_quota_ledger=lambda now=None: (
            tariff,
            rule,
            ledger,
            "hash",
        ),
        _price_timestamps=lambda count: timestamps[:count],
    )

    namespace["_apply_custom_tariff_quota_optimizer_inputs"](
        coordinator,
        [0.08101, 0.08101],
        [0.0, 0.0],
    )

    assert coordinator._last_display_import_prices == pytest.approx(
        [0.08101, 0.0]
    )
    assert coordinator._last_grid_charge_cap_import_prices == pytest.approx(
        [0.08101, 0.0]
    )
    assert coordinator._last_zerocharge_bonus_prices == pytest.approx(
        [0.0, 0.08101]
    )
    assert coordinator._last_import_bonus_group_ids == [None, "2026-08-01"]
    assert coordinator._last_import_bonus_caps_by_group == {
        "2026-08-01": pytest.approx(24.0),
    }


@pytest.mark.parametrize("hour,minute,energy,pending,slot_price,expected", [
    (18, 0, 2.0, 0.0, 0.35, 0.70),
    (12, 0, 2.0, 1.5, 0.35, 0.04),
    (14, 5, 1.0, 0.5, 0.35, 0.31),
    (14, 5, 0.0, 0.5, 0.35, -0.04),
    (18, 0, 2.0, 0.0, 0.00, 0.00),
    (18, 0, 2.0, 0.0, None, 1.20),
])
def test_actual_custom_tariff_prices_the_timestamp_and_keeps_late_quota_credit(
    hour, minute, energy, pending, slot_price, expected,
):
    rule = tariff_quota.custom_tariff_import_quota_rule({"import_quota": {
        "daily_cap_kwh": 24, "base_price_c_per_kwh": 8, "bonus_price_c_per_kwh": 8,
        "windows": [["11:00", "14:00"]],
    }}, default_timezone="Australia/Brisbane")
    assert rule is not None
    now = datetime(2026, 7, 31, hour, minute, tzinfo=timezone(timedelta(hours=10)))
    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    method = next(node for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.FunctionDef) and node.name == "_track_actual_cost")
    branch = next(node for node in ast.walk(method)
                  if isinstance(node, ast.If) and ast.unparse(node.test) == "custom_runtime is not None")
    raw = [0.08, slot_price]
    display = [0.00, 0.60]

    def rate(prices, when):
        assert when == now
        assert prices is raw
        return prices[1]

    self = SimpleNamespace(
        _last_settlement_import_prices=raw,
        _ensure_custom_tariff_quota_ledger=lambda **_: ({}, rule, None, "fixture"),
        _pending_custom_tariff_quota_settlement=pending,
        _settle_custom_tariff_quota_measurements=lambda *_: 0.0,
        _current_import_price_for_action=rate,
    )
    ns = dict(self=self, custom_runtime=self._ensure_custom_tariff_quota_ledger(), now=now,
              grid_import_kw=energy, grid_import_kwh=energy, import_price=display[1])
    exec(compile(ast.Module(body=[branch], type_ignores=[]), "<custom-tariff-settlement>", "exec"), ns)
    assert ns["actual_import_cost"] == pytest.approx(expected)
    assert self._pending_custom_tariff_quota_settlement == 0
