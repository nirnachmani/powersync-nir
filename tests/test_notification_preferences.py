"""Exercise registration, local preference persistence and the Expo boundary."""

from __future__ import annotations

import ast
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
PACKAGE = "power_sync_notification_fixture"
MUTED = "ExponentPushToken[muted-fixture]"
ACTIVE = "ExponentPushToken[active-fixture]"


def _json_response(payload, *, status=200):
    return SimpleNamespace(body=json.dumps(payload).encode(), status=status)


class MemoryStore:
    def __init__(self, hass, version, key, *, private, atomic_writes):
        assert private and atomic_writes
        self.hass = hass

    async def async_load(self):
        return deepcopy(self.hass.saved)

    async def async_save(self, value):
        if not self.hass.drop_write:
            self.hass.saved = deepcopy(value)


@pytest.fixture
def notifications(monkeypatch):
    package = ModuleType(PACKAGE)
    package.__path__ = []
    monkeypatch.setitem(sys.modules, PACKAGE, package)
    constants = ModuleType(f"{PACKAGE}.const")
    constants.__dict__["DOMAIN"] = "power_sync"
    monkeypatch.setitem(sys.modules, constants.__name__, constants)
    module = ModuleType(f"{PACKAGE}.notification_preferences")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    tree = ast.parse((ROOT / "notification_preferences.py").read_text())
    omitted = {"homeassistant.core", "homeassistant.helpers.storage"}
    tree.body = [node for node in tree.body
                 if not isinstance(node, ast.ImportFrom) or node.module not in omitted]
    module.__dict__.update(HomeAssistant=object, Store=MemoryStore)
    exec(compile(tree, "notification_preferences.py", "exec"), module.__dict__)
    return module


def _load_node(relative_path, name, *, package=PACKAGE, **bindings):
    path = ROOT / relative_path
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if getattr(node, "name", None) == name]
    namespace = {"__package__": package, "HomeAssistant": object,
                 "_LOGGER": logging.getLogger(__name__), **bindings}
    exec(compile(tree, str(path), "exec"), namespace)
    return namespace[name]


def _registration(hass):
    view = _load_node("__init__.py", "PushTokenRegisterView", HomeAssistantView=object,
                      web=SimpleNamespace(Request=object, Response=object, json_response=_json_response),
                      DOMAIN="power_sync",
                      dt_util=SimpleNamespace(now=lambda: datetime.now(timezone.utc)))
    assert view.requires_auth and view.url == "/api/power_sync/push/register"
    return view(hass)


async def _register(view, payload):
    result = await view.post(SimpleNamespace(json=AsyncMock(return_value=payload)))
    return result.status, json.loads(result.body)


@asynccontextmanager
async def _context(value):
    yield value


@pytest.mark.asyncio
async def test_device_preferences_filter_expo_after_restart(monkeypatch, notifications):
    tokens = SimpleNamespace(register_push_token=Mock(), async_save=AsyncMock())
    hass = SimpleNamespace(data={"power_sync": {"entry": {"automation_store": tokens}}},
                           saved=None, drop_write=False)
    view = _registration(hass)
    assert await _register(view, {"push_token": MUTED, "disabled_notification_types": [
        "grid_outage", "grid_outage", "future_type",
    ]}) == (200, {"success": True, "notification_preferences_supported": True})
    assert await _register(view, {"push_token": ACTIVE}) == (200, {"success": True})
    assert await _register(view, {"push_token": MUTED}) == (200, {"success": True})
    assert tokens.async_save.await_count == 3
    assert MUTED not in json.dumps(hass.saved)
    assert list(hass.saved["disabled_by_device"].values()) == [["future_type", "grid_outage"]]

    restarted = SimpleNamespace(data=hass.data.copy(), saved=hass.saved, drop_write=False)
    del restarted.data[notifications.DATA_KEY]
    sends = []
    collapse_ids = []
    response = SimpleNamespace(status=200, text=AsyncMock(return_value="{}"),
                               json=AsyncMock(return_value={}))

    def post(_url, *, json, **_kwargs):
        sends.append([(message["to"], message["channelId"]) for message in json])
        ids = {message["collapseId"] for message in json}
        assert len(ids) == 1 and ids == {message["tag"] for message in json}
        collapse_ids.extend(ids)
        return _context(response)

    aiohttp = ModuleType("aiohttp")
    aiohttp.__dict__["ClientSession"] = lambda: _context(SimpleNamespace(post=post))
    monkeypatch.setitem(sys.modules, "aiohttp", aiohttp)
    sender = _load_node("automations/actions.py", "_send_expo_push",
                        package=f"{PACKAGE}.automations")
    await sender(restarted, "Grid outage", "An outage", notification_type="grid_outage")
    await sender(restarted, "Grid restored", "Restored", notification_type="grid_restored")
    await sender(restarted, "PowerSync Test", "Test")
    assert sends == [[(ACTIVE, "default")], [(MUTED, "default"), (ACTIVE, "default")],
                     [(MUTED, "default"), (ACTIVE, "default")]]
    assert len(set(collapse_ids)) == len(sends)
    sends.clear()

    view = _registration(restarted)
    await _register(view, {"push_token": ACTIVE, "disabled_notification_types": ["grid_outage"]})
    await sender(restarted, "Grid outage", "An outage", notification_type="grid_outage")
    assert not sends
    await _register(view, {"push_token": MUTED, "disabled_notification_types": []})
    await sender(restarted, "Grid outage", "An outage", notification_type="grid_outage")
    assert sends == [[(MUTED, "default")]]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "automation", [1], ["Automation"], [" "], ["x"] * 129])
async def test_rejects_malformed_notification_preferences(notifications, value):
    hass = SimpleNamespace(data={}, saved=None, drop_write=False)
    result = await _register(_registration(hass), {"push_token": MUTED,
                                                   "disabled_notification_types": value})
    assert result == (400, {"success": False, "error": "invalid_disabled_notification_types"})
    assert hass.saved is None and not hass.data


@pytest.mark.asyncio
async def test_unconfirmed_save_does_not_publish_new_preferences(notifications):
    hass = SimpleNamespace(data={}, saved=None, drop_write=False)
    view = _registration(hass)
    status, _ = await _register(view, {"push_token": MUTED, "disabled_notification_types": ["automation"]})
    assert status == 200
    persisted = deepcopy(hass.saved)
    hass.drop_write = True
    status, response = await _register(view, {"push_token": MUTED, "disabled_notification_types": []})
    assert status == 500 and not response["success"]
    assert hass.saved == persisted
    prefs = await notifications.async_get_notification_preferences(hass)
    assert not prefs.allows(MUTED, "automation")


@pytest.mark.asyncio
async def test_automation_event_uses_typed_sender_and_retains_persistent_notice(monkeypatch):
    actions = ModuleType(f"{PACKAGE}.automations.actions")
    push = AsyncMock()
    actions.__dict__["_send_expo_push"] = push
    monkeypatch.setitem(sys.modules, actions.__name__, actions)
    path = ROOT / "automations" / "__init__.py"
    node = next(node for node in ast.walk(ast.parse(path.read_text()))
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "_async_send_notification")
    namespace: dict[str, Any] = {"__package__": f"{PACKAGE}.automations"}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
    await namespace[node.name](SimpleNamespace(_hass=hass), "Trigger")
    hass.services.async_call.assert_awaited_once_with("persistent_notification", "create", {
        "title": "PowerSync Automation", "message": "Trigger",
    })
    push.assert_awaited_once_with(hass, "PowerSync", "Trigger", notification_type="automation")
