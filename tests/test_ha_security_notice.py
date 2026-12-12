"""Local Repairs coverage for the Home Assistant Core JSON advisory."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"


@pytest.fixture
def notice(monkeypatch):
    package = ModuleType("ps_security_test")
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    spec = importlib.util.spec_from_file_location(
        "ps_security_test.ha_security_notice", COMPONENT / "ha_security_notice.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    calls = []
    registry = SimpleNamespace(
        IssueSeverity=SimpleNamespace(CRITICAL="critical"),
        async_create_issue=lambda *a, **kw: calls.append(("create", a, kw)),
        async_delete_issue=lambda *a, **kw: calls.append(("delete", a, kw)),
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", SimpleNamespace(issue_registry=registry))
    return module, calls


@pytest.mark.parametrize(("version", "affected"), [
    ("2026.12.1", True), ("2026.12.0b3", True), ("2026.11.4", True), ("2024.8.0", True),
    ("2026.12.2", False), ("2026.12.3", False), ("2027.1.0.dev20261220", False),
    ("2027.1", False), ("", False), ("unknown", False),
])
def test_only_known_affected_cores_need_update(notice, version, affected):
    module, _ = notice
    assert module.needs_update(version) is affected


def test_affected_core_raises_local_critical_notice_and_fixed_core_clears_it(notice, monkeypatch):
    module, calls = notice
    hass = object()
    monkeypatch.setitem(sys.modules, "homeassistant.const", SimpleNamespace(__version__="2026.12.1"))
    assert module.async_check_core_security(hass) is True
    kind, args, options = calls[-1]
    assert kind == "create"
    assert args == (hass, "power_sync", "home_assistant_orjson_update")
    assert options["severity"] == "critical" and options["is_fixable"] is False
    assert options["translation_key"] == "home_assistant_orjson_update"
    assert options["translation_placeholders"] == {"version": "2026.12.1"}
    assert module.async_check_core_security(hass, "2026.12.2") is False
    assert calls[-1] == ("delete", (hass, "power_sync", "home_assistant_orjson_update"), {})


def test_startup_check_is_local_and_guarded():
    for path in ("strings.json", "translations/en.json"):
        issue = json.loads((COMPONENT / path).read_text())["issues"]["home_assistant_orjson_update"]
        assert "2026.12.2" in issue["title"] and "{version}" in issue["description"]
    source = ast.parse((COMPONENT / "__init__.py").read_text())
    setup = next(n for n in source.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup")
    assert any(isinstance(n, ast.Try) and any(
        isinstance(expr, ast.Expr) and isinstance(expr.value, ast.Call)
        and isinstance(expr.value.func, ast.Name) and expr.value.func.id == "async_check_core_security"
        for expr in n.body
    ) and any(isinstance(handler.type, ast.Name) and handler.type.id == "Exception" for handler in n.handlers)
        for n in setup.body)
