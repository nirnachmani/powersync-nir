"""Exercise grouped Home Assistant option payloads without a live installation."""
from __future__ import annotations

import ast
import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import voluptuous as vol

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
FLOW = COMPONENT / "config_flow.py"


class SchemaNode(SimpleNamespace):
    def __call__(self, value):
        return value


@pytest.fixture
def flow_namespace(monkeypatch):
    package = ModuleType("_ps_config_sections")
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    automations = ModuleType(f"{package.__name__}.automations")
    automations.__path__ = [str(COMPONENT / "automations")]
    monkeypatch.setitem(sys.modules, automations.__name__, automations)
    constants = importlib.import_module(f"{package.__name__}.const")
    mapping = importlib.import_module(f"{package.__name__}.tesla_ble_mapping")
    tree = ast.parse(FLOW.read_text())
    options = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "PowerSyncOptionsFlow")
    helper_names = {"_group_owned_sections", "_flatten_owned_sections", "_normalize_optional_entity"}
    namespace = {
        **{key: value for key, value in vars(constants).items() if key.isupper()},
        **{key: getattr(mapping, key) for key in ("TeslaBleMappingError", "configured_ble_prefixes", "parse_tesla_ble_vehicle_mapping")},
        "__package__": package.__name__, "vol": vol,
        "section": lambda schema, flags: SchemaNode(schema=schema, collapsed=flags["collapsed"]),
        "NumberSelectorMode": SimpleNamespace(BOX="box"), "SelectSelectorMode": SimpleNamespace(DROPDOWN="dropdown"),
        "TextSelectorType": SimpleNamespace(TEXT="text"),
    }
    for name in ("Select", "Number", "Entity", "Text"):
        namespace[f"{name}SelectorConfig"] = SimpleNamespace
        namespace[f"{name}Selector"] = lambda config, name=name: SchemaNode(kind=name, config=config)
    namespace["SelectOptionDict"] = dict
    namespace["BooleanSelector"] = bool
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in helper_names]
    nodes += [node for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Name) and target.id.startswith("CONF_SHARED_PROFILE_") for target in node.targets)]
    nodes += [node for node in options.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_step_ev_charging"]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(FLOW), "exec"), namespace)
    return namespace


@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
def test_ev_options_group_supported_fields_and_keep_shared_binding_submission_flat(flow_namespace, backend):
    activation = f"{backend}_charger_enabled"
    shared = {
        "shared_loadpoint_connected_vehicle_entity": "select.connected_ev",
        "shared_loadpoint_profile_a_name": "Car A", "shared_loadpoint_profile_a_state": "a",
        "shared_loadpoint_profile_b_name": "Car B", "shared_loadpoint_profile_b_state": "b",
    }
    current = {activation: True, **shared}
    class Flow:
        render = flow_namespace["async_step_ev_charging"]
        _get_option = staticmethod(current.get)
        _shared_profile_capacity = staticmethod(lambda _: None)
        async def _shared_schedule_price_cap(self, _):
            return 20.0
        def async_show_form(self, **kwargs):
            return kwargs
        async def _save_ev_options_and_capacities(self, submitted):
            return submitted

    root = asyncio.run(Flow().render())["data_schema"].schema
    groups = {str(marker.schema): value for marker, value in root.items() if hasattr(value, "collapsed")}
    assert set(groups) == {"generic_charger", "sigenergy_charger"}
    group = f"{backend}_charger"
    assert groups[group].collapsed is False
    assert all(value.collapsed for key, value in groups.items() if key != group)
    generic_schema = {marker.schema: value for marker, value in groups["generic_charger"].schema.schema.items()}
    assert "generic_charger_battery_capacity_kwh" not in generic_schema
    assert generic_schema["generic_charger_amps_entity"].kind == "Entity"
    assert generic_schema["generic_charger_amps_entity"].config.domain == ["number", "input_number"]
    assert shared.keys() <= {marker.schema for marker in root}
    settings = {"generic_charger_switch_entity": "switch.ev"} if backend == "generic" else {
        "sigenergy_charger_type": "evac", "sigenergy_evac_battery_boost_cutoff_soc": 22,
    }
    assert asyncio.run(Flow().render({**shared, group: {activation: True, **settings, "zaptec_standalone_enabled": True}})) == {
        **shared, activation: True, **settings,
    }
    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        sections = json.loads(path.read_text())["options"]["step"]["ev_charging"]["sections"]
        for name, section in groups.items():
            assert {marker.schema for marker in section.schema.schema} <= set(sections[name]["data"])
