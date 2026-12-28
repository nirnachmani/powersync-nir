"""Automated shared command sequences are scoped to one serialized evaluation."""

from __future__ import annotations

import ast
import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


SOURCE = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)


def _auto_evaluator() -> ast.AsyncFunctionDef:
    setup = next(
        node
        for node in ast.parse(SOURCE.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    return next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "auto_evaluate_automations"
    )


def _unlocked_auto_evaluator() -> ast.AsyncFunctionDef:
    setup = next(
        node
        for node in ast.parse(SOURCE.read_text()).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    return next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_auto_evaluate_automations_unlocked"
    )


def test_auto_evaluation_serializes_and_cleans_shared_sequence_budget():
    evaluator = _auto_evaluator()
    source = ast.get_source_segment(SOURCE.read_text(), evaluator) or ""

    assert "async with auto_evaluation_lock:" in source
    assert "finally:" in source
    assert "_clear_automated_shared_loadpoint_cycle(hass, entry)" in source
    assert "_begin_automated_shared_loadpoint_cycle(hass, entry)" in SOURCE.read_text()


def test_solar_monitor_preflight_is_not_an_external_policy_grant():
    """The idle Solar monitor only checks setup, not permission for existing draw."""
    source = ast.get_source_segment(SOURCE.read_text(), _unlocked_auto_evaluator()) or ""

    assert "_preflight_shared_solar_surplus_decision" in source
    assert "_record_automated_shared_loadpoint_decision" not in source
    assert "selected_shared_profile_id" in source
    assert "selected_shared_loadpoint_id" in source
    assert "vc.get(\"vehicle_id\") == selected_shared_profile_id" in source
    assert "shared_candidate_matches_selected_loadpoint" in source
    assert source.index("_preflight_shared_solar_surplus_decision") < source.index(
        "await _action_start_ev_charging_dynamic(hass, entry, params, context=None)"
    )


def test_solar_periodic_evaluation_does_not_depend_on_previous_cycle_ledger():
    """Cleanup may remove the transient ledger before the next timer callback."""
    source = ast.get_source_segment(SOURCE.read_text(), _unlocked_auto_evaluator()) or ""

    assert "_automated_shared_loadpoint_decision_ledger" not in source


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("outage", [False, True])
def test_periodic_ev_evaluation_uses_only_fresh_sigenergy_site_power(monkeypatch, retained, outage):
    from test_ev_load_profile_bucketing import ev_planner
    from test_shared_loadpoint_action_guard import _Entry, _Hass

    now = datetime(2026, 11, 25, 4, tzinfo=timezone.utc)
    hass, entry = _Hass(), _Entry()
    entry.options = {**entry.options, "ev_stop_all_during_grid_outage": True,
                     "ev_pause_during_grid_outage": False}
    site: dict[str, Any] = {"grid_power": -2., "solar_power": 5., "battery_power": 0., "battery_level": 90,
            "on_off_grid_status": 1 if outage else 0,
            "last_update": now - timedelta(minutes=3) if retained else now}
    hass.data["power_sync"][entry.entry_id]["sigenergy_coordinator"] = SimpleNamespace(
        data=site, last_update_success=True,
    )
    pricing = importlib.import_module("power_sync.automations.ev_pricing")
    smart, coordinated = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ev_planner, "get_auto_schedule_executor", lambda: SimpleNamespace(evaluate=smart))
    monkeypatch.setattr(ev_planner, "get_ev_charging_coordinator", lambda: SimpleNamespace(evaluate=coordinated))
    monkeypatch.setattr(pricing, "get_automation_import_price", lambda *args, **kwargs: 19.)

    # Execute the production caller up to handover cleanup; no HA/charger operations.
    block = next(node for node in _unlocked_auto_evaluator().body if isinstance(node, ast.Try)
                 and any(isinstance(sub, ast.ImportFrom) and any(
                     alias.name == "get_ev_charging_coordinator" for alias in sub.names
                 ) for sub in node.body))
    end = next(i for i, stmt in enumerate(block.body) if isinstance(stmt, ast.ImportFrom)
               and any(alias.name == "_expire_unconfirmed_shared_handover" for alias in stmt.names))
    fn = ast.parse("async def invoke():\n    pass").body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    fn.body = block.body[:end]
    namespace: dict[str, Any] = {"__package__": "power_sync", "DOMAIN": "power_sync", "hass": hass, "entry": entry,
                 "dt_util": SimpleNamespace(utcnow=lambda: now),
                 "get_current_price_from_tariff_schedule": None}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(SOURCE), "exec"), namespace)
    async def replay():
        if outage:
            await namespace["invoke"]()
            site['on_off_grid_status'] = None
            await namespace["invoke"]()
            smart.assert_not_awaited()
            coordinated.assert_not_awaited()
            site['on_off_grid_status'] = 0
        await namespace["invoke"]()

    asyncio.run(replay())
    smart.assert_awaited_once()
    call = smart.await_args
    assert call is not None
    status, price = call.args
    assert price == 19. and call.kwargs == {"stop_only": retained}
    coordinated.assert_awaited_once_with(status, 19.)
    if retained:
        assert status == {}
    else:
        assert status["grid_power"] == -2000 and status["battery_soc"] == 90


def test_end_of_cycle_external_session_resolution_precedes_shared_cycle_cleanup():
    source = ast.get_source_segment(SOURCE.read_text(), _auto_evaluator()) or ""

    assert "resolve_end_of_cycle_external_shared_session" in source
    assert source.index("resolve_end_of_cycle_external_shared_session") < source.index("_clear_automated_shared_loadpoint_cycle(hass, entry)")


def test_end_of_cycle_resolver_receives_only_this_cycle_fresh_context():
    source = ast.get_source_segment(SOURCE.read_text(), _auto_evaluator()) or ""

    assert "cycle_context=(" in source
    assert 'entry_data.get("_shared_loadpoint_cycle_context")' in source
    assert "now=now" in source
