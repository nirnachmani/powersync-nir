"""Regression tests for configuration recovery after a failed setup."""

from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


COMPONENT_ROOT = (
    Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
)


def _load_monitoring_module():
    names = ("power_sync", "power_sync.const", "power_sync.monitoring")
    saved = {name: sys.modules.get(name) for name in names}

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    const = types.ModuleType("power_sync.const")
    const.DOMAIN = "power_sync"
    const.SERVICE_RESTORE_NORMAL = "restore_normal"
    sys.modules["power_sync"] = power_sync
    sys.modules["power_sync.const"] = const
    sys.modules.pop("power_sync.monitoring", None)
    module = importlib.import_module("power_sync.monitoring")

    def restore() -> None:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    return module, restore


def test_monitoring_handoff_allows_failed_entry_configuration_recovery():
    """A failed setup has no service or live control state to clean up."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        execute_lock = asyncio.Lock()

        async def async_call(*args, **kwargs):
            raise AssertionError("missing service must not be called")

        hass = SimpleNamespace(
            data={
                "power_sync": {
                    "entry-1": {
                        "optimization_coordinator": SimpleNamespace(
                            _execute_lock=execute_lock,
                            _pre_idle_backup_reserve=None,
                        )
                    }
                }
            },
            services=SimpleNamespace(
                has_service=lambda domain, service: False,
                async_call=async_call,
            ),
        )

        asyncio.run(
            monitoring.async_prepare_monitoring_handoff(
                hass,
                SimpleNamespace(entry_id="entry-1"),
            )
        )
        assert execute_lock.locked() is False
    finally:
        restore_module()


def test_monitoring_handoff_reports_pending_without_refusing_monitoring():
    monitoring, restore_module = _load_monitoring_module()
    try:
        data = {"force_charge_state": {"active": True}}
        calls = []

        async def restore(*args, **kwargs):
            calls.append(args)
            raise RuntimeError("simulated unavailable gateway")

        entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
        hass = SimpleNamespace(data={"power_sync": {"entry-1": data}},
                               services=SimpleNamespace(async_call=restore))
        asyncio.run(monitoring.async_prepare_monitoring_handoff(hass, entry))
        assert data["_monitoring_handoff_active"] is True
        assert data["force_charge_state"]["active"] is True
        assert data["monitoring_restore_pending"]
        assert len(calls) == 1
    finally:
        restore_module()


def test_monitoring_handoff_blocks_when_control_state_still_needs_cleanup():
    """Never bypass cleanup when the failed entry still tracks live control."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        hass = SimpleNamespace(
            data={
                "power_sync": {
                    "entry-1": {"force_charge_state": {"active": True}}
                }
            },
            services=SimpleNamespace(
                has_service=lambda domain, service: False,
                async_call=lambda *args, **kwargs: None,
            ),
        )

        with pytest.raises(
            RuntimeError,
            match="control state still requires cleanup",
        ):
            asyncio.run(
                monitoring.async_prepare_monitoring_handoff(
                    hass,
                    SimpleNamespace(entry_id="entry-1"),
                    strict=True,
                )
            )
    finally:
        restore_module()


@pytest.mark.parametrize("outcome", ["restored", "disabled", "unloaded", "not_persisted"])
def test_only_persisted_monitoring_can_retry_one_pending_restore(monkeypatch, outcome):
    monitoring, restore_module = _load_monitoring_module()
    try:
        entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
        data: dict = {"force_charge_state": {"active": True}}
        calls = []

        async def restore(_domain, _service, payload, *, blocking):
            assert blocking
            assert payload["_monitoring_handoff_restore"] and monitoring.monitoring_owns_restore(hass, entry)
            calls.append(dict(payload))
            if len(calls) < 3:
                raise RuntimeError("simulated unavailable gateway")
            data["force_charge_state"]["active"] = False

        hass = SimpleNamespace(data={"power_sync": {"entry-1": data}},
                               services=SimpleNamespace(async_call=restore))

        async def run():
            await monitoring.async_prepare_monitoring_handoff(hass, entry)
            if outcome != "not_persisted":
                entry.options["monitoring_mode"] = True
            monitoring.finish_monitoring_handoff(hass, entry)
            task = data.get("_monitoring_restore_retry_task")
            if outcome == "not_persisted":
                assert task is None
                return
            assert task is not None
            monkeypatch.setattr(monitoring, "_RETRY_DELAYS_S", (0,))
            monitoring.finish_monitoring_handoff(hass, entry)
            assert task is data["_monitoring_restore_retry_task"]
            if outcome == "disabled":
                entry.options["monitoring_mode"] = False
            elif outcome == "unloaded":
                await monitoring.async_stop_monitoring_restore_retry(hass, entry)
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)

        asyncio.run(run())
        assert len(calls) == (3 if outcome == "restored" else 1)
        assert all(call["_allow_monitoring_restore"] is True for call in calls[1:])
        if outcome == "restored":
            assert "monitoring_restore_pending" not in data
            assert not data["force_charge_state"]["active"]
        assert "_monitoring_handoff_active" not in data
        assert not monitoring.monitoring_owns_restore(hass, entry)
    finally:
        restore_module()


def test_switch_persists_monitoring_and_only_retries_the_failed_pv_restore(monkeypatch):
    monitoring, restore_module = _load_monitoring_module()
    try:
        pv_calls = []
        battery_calls = []
        entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

        async def restore_pv():
            pv_calls.append(True)
            return len(pv_calls) > 1

        async def restore_battery(*args, **kwargs):
            battery_calls.append(True)

        data: dict[str, Any] = {"solar_production_runtime": SimpleNamespace(temporary_handoff=restore_pv)}
        hass = SimpleNamespace(
            data={"power_sync": {"entry-1": data}},
            config_entries=SimpleNamespace(async_update_entry=lambda entry, options: setattr(entry, "options", options)),
            services=SimpleNamespace(async_call=restore_battery),
        )
        path = COMPONENT_ROOT / "switch.py"
        tree = ast.parse(path.read_text())
        switch = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MonitoringModeSwitch")
        switch.bases = []
        switch.body = [node for node in switch.body if getattr(node, "name", None) in {
            "is_on", "extra_state_attributes", "async_turn_on",
        }]
        ns = {**vars(monitoring), "_LOGGER": logging.getLogger(__name__), "Any": Any,
              "CONF_MONITORING_MODE": "monitoring_mode"}
        exec(compile(ast.Module(body=[switch], type_ignores=[]), str(path), "exec"), ns)
        entity = ns["MonitoringModeSwitch"]()
        entity.hass, entity._entry = hass, entry
        entity._current_value = lambda: entry.options.get("monitoring_mode", False)
        entity.async_write_ha_state = lambda: None
        states = []
        monkeypatch.setattr(monitoring, "_notify_monitoring_state", lambda *_: states.append(entity.extra_state_attributes))
        monkeypatch.setattr(monitoring, "_RETRY_DELAYS_S", (0,))

        async def run():
            await entity.async_turn_on()
            assert entry.options["monitoring_mode"] and data["_skip_reload"]
            assert entity.extra_state_attributes["restore_pending"] is True
            await entity.async_turn_on()  # Already enabled, no new restore.
            await asyncio.wait_for(data["_monitoring_restore_retry_task"], 2)

        asyncio.run(run())
        assert battery_calls == [True] and pv_calls == [True, True]
        assert entity.extra_state_attributes == {} and states == [{}]
    finally:
        restore_module()
