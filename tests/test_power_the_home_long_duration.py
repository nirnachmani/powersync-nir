"""Long manual battery timer presets with no live service calls."""

import ast
from functools import lru_cache
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from test_dashboard_board import _run_board

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"


@lru_cache
def _duration_resolver(handler):
    tree = ast.parse((COMPONENT / "__init__.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == handler)
    start = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", None) == "raw_duration")
    end = next(i for i, node in enumerate(fn.body) if i >= start and isinstance(node, ast.If)
               and isinstance(node.test, ast.Compare) and isinstance(node.test.ops[0], ast.NotIn))
    constants = {"DISCHARGE_DURATIONS", "DEFAULT_DISCHARGE_DURATION", "SELF_CONSUMPTION_DURATIONS", "HOLD_SOC_DURATIONS"}
    nodes = [n for n in ast.parse((COMPONENT / "const.py").read_text()).body if isinstance(n, ast.Assign)
             and any(getattr(t, "id", None) in constants for t in n.targets)]
    resolver = ast.parse("def resolve(call, source): pass").body[0]
    assert isinstance(resolver, ast.FunctionDef)
    resolver.body = [*fn.body[start:end + 1], ast.Return(value=ast.Name(id="duration", ctx=ast.Load()))]
    ns: dict[str, Any] = {"_LOGGER": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[*nodes, resolver], type_ignores=[])), "duration", "exec"), ns)
    return ns["resolve"]


def _resolve(handler, source, duration):
    return _duration_resolver(handler)(SimpleNamespace(data={"duration": duration}), source)


@pytest.mark.parametrize("source,value,expected", [("user", "720", 720), ("user", "300", 300),
                                                     ("user", "721", 30), ("optimizer", "720", 30)])
def test_self_consumption_duration(source, value, expected):
    assert _resolve("handle_set_self_consumption", source, value) == expected


def test_self_consumption_action_offers_manual_long_presets():
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    options = services["set_self_consumption"]["fields"]["duration"]["selector"]["select"]["options"]
    assert options[-1]["value"] == "720"
    assert all(_resolve("handle_set_self_consumption", "user", item["value"]) == int(item["value"]) for item in options)


def test_dashboard_long_preset_scope():
    result = _run_board(r"""
      const card = new T.PsControlsCard();
      card._config = {entities: {}};
      card._hass = {states: {}};
      card._duration = 720;
      card._customOn = () => false;
      console.log(JSON.stringify({last: card._durations().slice(-2),
        blocked: ['self', 'hold', 'charge', 'discharge', 'restore'].map(kind => card._longPresetBlocks(kind))}));
    """)
    assert result == {"last": [480, 720], "blocked": [False, True, True, True, False]}
