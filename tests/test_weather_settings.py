"""Exercise the real authenticated Android weather settings view without HA I/O."""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import logging
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from aiohttp import web
import pytest


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"


@pytest.fixture
def weather_view(monkeypatch):
    package = ModuleType("_power_sync_weather_settings_test")
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    registry = ModuleType(f"{package.__name__}.registry_compat")
    vars(registry)["device_parent_info"] = lambda *_: {}
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    const = importlib.import_module(f"{package.__name__}.const")
    path = COMPONENT / "__init__.py"
    names = {"WeatherSolcastSettingsView", "_solcast_builtin_configured", "_normalize_solar_forecast_provider",
             "_SOLCAST_SETTINGS_KEYS", "_SOLCAST_EXTERNAL_SENSOR_PATTERNS", "_VOLCAST_EXTERNAL_SENSOR_PATTERNS",
             "_has_external_solcast_integration", "_has_external_volcast_integration",
             "_weather_entity_choices", "_solar_forecast_runtime_status"}
    body = [node for node in ast.parse(path.read_text()).body if (
        getattr(node, "name", None) in names or isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)
    )]
    namespace = {**vars(const), "__package__": package.__name__, "HomeAssistant": object,
                 "HomeAssistantView": object, "web": web, "Any": Any, "re": re,
                 "_LOGGER": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    entry = SimpleNamespace(entry_id="test", data={}, options={})
    reload_entry = AsyncMock()

    def update_entry(current, **changes):
        for name, value in changes.items():
            setattr(current, name, value)

    view = namespace["WeatherSolcastSettingsView"](SimpleNamespace(
        config=SimpleNamespace(components={"open_meteo_solar_forecast"}),
        config_entries=SimpleNamespace(async_entries=lambda _: [entry], async_reload=reload_entry,
                                       async_update_entry=update_entry),
        states=SimpleNamespace(get=lambda _: None, async_all=lambda domain: [
            SimpleNamespace(entity_id="weather.house", name="House"),
        ] if domain == "weather" else []),
        data={"power_sync": {"test": {}}},
        async_create_task=lambda coro: coro.close(),
    ))
    return view, entry, reload_entry


def test_weather_settings_reports_open_meteo_and_additive_choices(weather_view):
    view, entry, _ = weather_view
    entry.options.update(solcast_api_key="example-saved-key", weather_display_location="House")
    result = json.loads(asyncio.run(view.get(SimpleNamespace())).text)
    assert view.requires_auth
    assert result["solar_forecast_source"] == "open_meteo"
    assert result["solar_forecast_active"] is True
    assert result["solcast_api_key"] == "example-saved-key"
    assert result["solcast_api_key_set"] is True
    assert result["weather_entities"] == [{"entity_id": "weather.house", "name": "House"}]
    assert result["weather_display_location"] == "House"
    assert result["solar_forecast_integrations"]["open_meteo"] is True
    assert {item["value"] for item in result["solar_forecast_providers"]} == {"open_meteo", "solcast", "volcast"}


def test_weather_settings_round_trips_picker_without_solcast_reload(weather_view):
    view, entry, reload_entry = weather_view
    entry.data["weather_entity"] = "weather.old"
    request = SimpleNamespace(json=AsyncMock(return_value={"weather_entity": " weather.house ",
                                                           "weather_display_location": " House "}))
    assert asyncio.run(view.post(request)).status == 200
    assert entry.options == {"weather_entity": "weather.house", "weather_display_location": "House"}
    assert "weather_entity" not in entry.data
    reload_entry.assert_not_called()
    request.json.return_value = {"weather_entity": "sensor.not_weather"}
    assert asyncio.run(view.post(request)).status == 400
    assert entry.options["weather_entity"] == "weather.house"
