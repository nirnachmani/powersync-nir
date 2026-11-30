"""Tests for the persisted Profit Max solar-export hold lifecycle."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "optimization"
    / "solar_export.py"
)
_SPEC = importlib.util.spec_from_file_location("solar_export_under_test", _PATH)
assert _SPEC and _SPEC.loader
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MODULE
_SPEC.loader.exec_module(_MODULE)
SolarExportHoldController = _MODULE.SolarExportHoldController


class _Store:
    def __init__(self, initial=None):
        self.data = dict(initial or {})
        self.saved = []

    async def async_load(self):
        return dict(self.data)

    async def async_save(self, value):
        self.data = dict(value)
        self.saved.append(dict(value))


class _Adapter:
    def __init__(self, *, apply=True, clear=True, restore=True):
        self.apply_result = apply
        self.clear_result = clear
        self.restore_result = restore
        self.entered = []
        self.exited = []
        self.restored = []
        self.held = False
        self.capability_calls = []

    def capability(self, *, held=False):
        self.capability_calls.append(held)
        return SimpleNamespace(
            as_dict=lambda: {
                "supported": True,
                "reason": "supported",
                "export_limit_kw": 5.0,
            }
        )

    async def prepare_charge_hold(self, owner, generation):
        return {
            "schema_version": 1,
            "adapter": "test.limit.v1",
            "owner_id": owner,
            "plan_generation": generation,
            "targets": [{"id": "battery", "value": 5.0}],
        }

    async def apply_charge_hold(self, plan):
        self.entered.append(plan["owner_id"])
        self.held = self.apply_result
        return self.apply_result

    async def verify_charge_hold(self, plan):
        return self.held

    async def clear_charge_hold(self, plan):
        self.exited.append(plan.get("owner_id"))
        if self.clear_result:
            self.held = False
        return self.clear_result

    async def restore_normal(self, plan):
        self.restored.append(plan.get("owner_id") if plan else None)
        if self.restore_result:
            self.held = False
        return self.restore_result

    async def verify_charge_hold_cleared(self, plan):
        return not self.held

    def migrate_legacy_plan(self, state):
        if state.get("adapter") != "sigenergy":
            return None
        return {
            "schema_version": 1,
            "adapter": "test.limit.v1",
            "owner_id": state.get("owner_id"),
            "targets": [{"id": "battery", "value": 5.0}],
        }


import pytest


@pytest.mark.parametrize('limit,expected', [(5.0, True), (0.0, False), (None, False), (float('nan'), False)])
def test_sigenergy_hold_write_refuses_zero_export_limit_at_hardware_boundary(limit, expected):
    class Controller:
        def __init__(self):
            self.writes = []
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def get_grid_export_limit_kw(self):
            return limit
        async def set_charge_rate_limit(self, value):
            self.writes.append(value)
            return True
    device = Controller()
    adapter = _MODULE.SolarExportChargeHoldAdapter('sigenergy', SimpleNamespace(_controller=device))
    assert asyncio.run(adapter._write_target({'id': 'battery', 'value': 5.0}, hold=True)) is expected
    assert device.writes == ([0.0] if expected else [])


def test_sigenergy_hold_rechecks_dc_owner_after_live_limit_read():
    state = {'sigenergy_export_limit_owner': 'normal'}
    class Controller:
        writes = []
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_grid_export_limit_kw(self):
            state['sigenergy_export_limit_owner'] = 'dc_zero'
            return 5.0
        async def set_charge_rate_limit(self, value):
            self.writes.append(value)
            return True
    device = Controller()
    coordinator = SimpleNamespace(_controller=device, _entry_id='entry',
        hass=SimpleNamespace(data={'power_sync': {'entry': state}}))
    adapter = _MODULE.SolarExportChargeHoldAdapter('sigenergy', coordinator)
    assert not asyncio.run(adapter._write_target({'id': 'ess', 'value': 5.0}, hold=True))
    assert device.writes == []


def test_real_sigenergy_hold_lifecycle_compensates_when_export_closes_before_write():
    class Device:
        def __init__(self):
            self.charge = 5.0
            self.writes = []
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_grid_export_limit_kw(self): return None
        async def get_charge_rate_limit_kw(self): return self.charge
        async def set_charge_rate_limit(self, value):
            self.writes.append(value)
            self.charge = value
            return True
    device = Device()
    coordinator = SimpleNamespace(_controller=device, data={'export_limit_kw': 5.0})
    adapter = _MODULE.SolarExportChargeHoldAdapter('sigenergy', coordinator)
    store = _Store()
    hold = SolarExportHoldController(store, adapter)
    assert not asyncio.run(hold.apply('entry', 'generation'))
    assert 0.0 not in device.writes
    assert device.charge == 5.0
    assert not hold.active and store.data == {}


@pytest.mark.parametrize("interruption", ["persist", "export_limit"])
def test_sigenergy_supersession_removes_unwritten_intent_without_restoring(interruption):
    current = True

    class Device:
        writes = []
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_charge_rate_limit_kw(self): return 5.0
        async def get_grid_export_limit_kw(self):
            nonlocal current
            if interruption == "export_limit":
                current = False
            return 5.0
        async def set_charge_rate_limit(self, value):
            self.writes.append(value)
            return True

    class Store(_Store):
        async def async_save(self, value):
            nonlocal current
            await super().async_save(value)
            if interruption == "persist" and value.get("phase") == "apply_pending":
                current = False

    device = Device()
    store = Store()
    check = lambda: current
    adapter = _MODULE.resolve_solar_export_adapter(
        "sigenergy", SimpleNamespace(_controller=device, data={"export_limit_kw": 5.0}),
        before_apply=check,
    )
    hold = SolarExportHoldController(store, adapter, before_apply=check)
    assert not asyncio.run(hold.apply("entry", "old"))
    assert store.saved[0]["phase"] == "apply_pending"
    assert not device.writes
    assert not hold.active and store.data == {}


def test_apply_is_idempotent_and_clear_removes_persisted_owner():
    store = _Store()
    adapter = _Adapter()
    controller = SolarExportHoldController(store, adapter)

    assert asyncio.run(controller.apply("entry", "generation"))
    assert asyncio.run(controller.apply("entry", "generation"))
    assert adapter.entered == ["entry"]
    assert controller.active
    assert asyncio.run(controller.clear("transition"))
    assert adapter.exited == ["entry"]
    assert adapter.restored == ["entry"]
    assert store.data == {}


def test_failed_apply_compensates_and_does_not_report_active():
    store = _Store()
    adapter = _Adapter(apply=False, clear=True)
    controller = SolarExportHoldController(store, adapter)

    assert not asyncio.run(controller.apply("entry", "generation"))
    assert adapter.exited == ["entry"]
    assert adapter.restored == ["entry"]
    assert not controller.active
    assert store.data == {}


def test_failed_clear_persists_retry_and_startup_reconciles():
    state = {
        "phase": "active",
        "owner_id": "entry",
        "plan_generation": "old",
        "adapter": "sigenergy",
    }
    store = _Store(state)
    adapter = _Adapter(clear=False)
    controller = SolarExportHoldController(store, adapter)

    assert not asyncio.run(controller.async_reconcile_startup())
    assert controller.status["phase"] == "clear_pending"
    adapter.clear_result = True
    assert asyncio.run(controller.async_reconcile_startup())
    assert store.data == {}


def test_failed_clear_still_restores_normal_and_retains_retry_state():
    store = _Store()
    adapter = _Adapter(clear=False, restore=True)
    controller = SolarExportHoldController(store, adapter)

    assert asyncio.run(controller.apply("entry", "generation"))
    assert not asyncio.run(controller.clear("transition"))
    assert adapter.exited == ["entry"]
    assert adapter.restored == ["entry"]
    assert controller.status["phase"] == "clear_pending"


def test_cached_solar_action_cannot_replace_a_pending_restore_plan():
    store = _Store()
    adapter = _Adapter(clear=False, restore=False)
    controller = SolarExportHoldController(store, adapter)
    assert asyncio.run(controller.apply("entry", "first-slot"))
    assert not asyncio.run(controller.clear("transition"))
    pending = controller.status

    assert not asyncio.run(controller.apply("entry", "cached-slot"))
    assert controller.status == store.data == pending
    assert adapter.entered == ["entry"]

    adapter.clear_result = adapter.restore_result = True
    assert asyncio.run(controller.clear("retry"))
    assert asyncio.run(controller.apply("entry", "new-slot"))
    assert adapter.entered == ["entry", "entry"]


def test_new_owner_cannot_replace_a_verified_active_hold():
    store = _Store()
    adapter = _Adapter()
    controller = SolarExportHoldController(store, adapter)
    assert asyncio.run(controller.apply("entry", "first-slot"))
    active = controller.status

    assert not asyncio.run(controller.apply("other-entry", "new-slot"))
    assert controller.status == store.data == active
    assert adapter.entered == ["entry"]


def test_sigenergy_does_not_verify_a_different_adapter_plan():
    class Controller:
        async def __aenter__(self):
            raise AssertionError("foreign adapter plan must not read the device")

        async def __aexit__(self, *args):
            pass

    adapter = _MODULE.SolarExportChargeHoldAdapter(
        "sigenergy", SimpleNamespace(_controller=Controller()),
    )
    plan = {"adapter": "other", "schema_version": 1, "targets": [{"id": "ess", "value": 5.0}]}
    assert not asyncio.run(adapter.verify_charge_hold(plan))
    assert not asyncio.run(adapter.verify_charge_hold_cleared(plan))


def test_dashboard_prefers_additive_solar_export_details():
    dashboard = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "power_sync"
        / "frontend"
        / "power-sync-strategy.js"
    ).read_text()

    assert "data.current_action_detail || data.current_action" in dashboard
    assert "action: action.action_detail || action.action" in dashboard
    assert "solar_export: { label: 'Solar Export'" in dashboard


def test_active_verified_hold_does_not_report_itself_as_cleanup_pending():
    store = _Store()
    adapter = _Adapter()
    controller = SolarExportHoldController(store, adapter)

    assert controller.capability()["supported"] is True
    assert adapter.capability_calls == [False]

    assert asyncio.run(controller.apply("entry", "generation"))
    capability = controller.capability()

    # A hold that applied and verified is the strongest evidence the primitive
    # works, so the next solve must still be allowed to select solar export.
    assert capability["supported"] is True
    assert capability["reason"] == "supported"
    assert adapter.capability_calls[-1] is True


def test_pending_lifecycle_phases_still_report_cleanup_pending():
    store = _Store()
    adapter = _Adapter(clear=False)
    controller = SolarExportHoldController(store, adapter)

    assert asyncio.run(controller.apply("entry", "generation"))
    assert not asyncio.run(controller.clear("transition"))
    assert controller.status["phase"] == "clear_pending"

    assert controller.capability() == {
        "supported": False,
        "reason": "cleanup_pending",
    }
