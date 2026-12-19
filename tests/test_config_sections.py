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
    spec = importlib.util.spec_from_file_location(f"{package.__name__}.cost_neutral", COMPONENT / "optimization" / "cost_neutral.py")
    cost_neutral = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, cost_neutral)
    spec.loader.exec_module(cost_neutral)
    tree = ast.parse(FLOW.read_text())
    steps = {
        "async_step_ev_charging": "PowerSyncOptionsFlow",
        "async_step_amber_options": "PowerSyncOptionsFlow",
        "async_step_init": "PowerSyncOptionsFlow",
        "async_step_advanced": "PowerSyncOptionsFlow",
        "async_step_ml_options": "PowerSyncConfigFlow",
    }
    helper_names = {
        "_group_owned_sections", "_flatten_owned_sections", "_normalize_optional_entity",
        "_battery_goal_selector", "_default_optimizer_specs_for", "_optimization_provider_options_for_battery",
        "_preferred_amber_site_id", "_validated_amber_site_id", "_pending_amber_site_required",
    }
    namespace = {
        **{key: value for key, value in vars(constants).items() if key.isupper()},
        **{key: getattr(cost_neutral, key) for key in (
            "CONF_COST_NEUTRAL_DAILY_TARGET", "COST_NEUTRAL_DAILY_TARGET_MAX", "parse_cost_neutral_daily_target",
        )},
        **{key: getattr(mapping, key) for key in ("TeslaBleMappingError", "configured_ble_prefixes", "parse_tesla_ble_vehicle_mapping")},
        "__package__": package.__name__, "vol": vol,
        "section": lambda schema, flags: SchemaNode(schema=schema, collapsed=flags["collapsed"]),
        "NumberSelectorMode": SimpleNamespace(BOX="box", SLIDER="slider"), "SelectSelectorMode": SimpleNamespace(DROPDOWN="dropdown", LIST="list"),
        "TextSelectorType": SimpleNamespace(TEXT="text", PASSWORD="password"),
        "normalize_grid_charge_blackout_windows": constants.normalize_grid_charge_blackout_windows,
        "battery_goal_flags": importlib.import_module(f"{package.__name__}.battery_goal").battery_goal_flags,
    }
    for name in ("Select", "Number", "Entity", "Text"):
        namespace[f"{name}SelectorConfig"] = SimpleNamespace
        namespace[f"{name}Selector"] = lambda config, name=name: SchemaNode(kind=name, config=config)
    namespace["SelectOptionDict"] = dict
    namespace["BooleanSelector"] = bool
    namespace["TimeSelector"] = SchemaNode
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and (node.name in helper_names or node.name.startswith("_form_"))]
    nodes += [node for node in tree.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Name) and (target.id.startswith("CONF_SHARED_PROFILE_")
                      or target.id in {"_OPTIMIZATION_SECTION_FIELDS", "_AMBER_OPTION_SECTION_FIELDS"})
                      for target in node.targets)]
    nodes += [node for cls in tree.body if isinstance(cls, ast.ClassDef)
              for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and steps.get(node.name) == cls.name]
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


@pytest.mark.parametrize("battery, retailer", [("sigenergy", "amber"), ("tesla", "manual")])
def test_grouped_optimizer_setup_renders_and_saves_the_same_settings(flow_namespace, battery, retailer):
    class Flow:
        async_step_ml_options = flow_namespace["async_step_ml_options"]
        _selected_battery_system = battery
        _selected_electricity_provider = retailer
        _ml_options: dict

        def _selector_unit(self, _):
            return "AUD/day"

        def async_show_form(self, **kwargs):
            return kwargs

        async def async_step_battery_connection_profile_setup(self):
            return self._ml_options

    flow = Flow()
    schema = asyncio.run(flow.async_step_ml_options())["data_schema"].schema
    groups = {marker.schema: section for marker, section in schema.items()}
    assert list(groups) == ["core_goals", "reserve_controls", "battery_forecast_inputs",
                            "backup_v2x", "grid_site_constraints", "dispatch_behaviour"]
    assert [name for name, section in groups.items() if not section.collapsed] == ["core_goals"]
    fields = {name: {marker.schema for marker in group.schema.schema}
              for name, group in groups.items()}
    assert fields["backup_v2x"] == {
        "optimization_backup_energy_wh", "optimization_backup_energy_max_power_w",
        "optimization_backup_energy_start", "optimization_backup_energy_end",
    }
    assert all(isinstance(marker, vol.Optional) for marker in groups["backup_v2x"].schema.schema)
    assert ("optimization_spread_export_enabled" in fields["dispatch_behaviour"]) == (battery == "sigenergy")
    assert ("amber_forecast_confidence_enabled" in fields["battery_forecast_inputs"]) == (retailer == "amber")
    if retailer == "amber":
        confidence = next(marker for marker in groups["battery_forecast_inputs"].schema.schema
                          if marker.schema == "amber_forecast_confidence_enabled")
        assert confidence.default() is True
    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        text = json.loads(path.read_text())
        setup = text["config"]["step"]["ml_options"]["sections"]
        options = text["options"]["step"]["optimization"]["sections"]
        for name, keys in fields.items():
            assert setup[name]["name"] == options[name]["name"]
            assert keys <= setup[name]["data"].keys() & setup[name]["data_description"].keys()

    grouped = {
        "core_goals": {"battery_goal": "cost_neutral", "daily_supply_charge": 1.67},
        "reserve_controls": {"optimization_backup_reserve": 40},
        "grid_site_constraints": {"optimization_max_grid_export_w": 0},
        "dispatch_behaviour": {"optimization_spread_export_enabled": True},
    }
    flat = {key: value for section in grouped.values() for key, value in section.items()}
    grouped["core_goals"]["optimization_max_grid_export_w"] = 99
    stored = asyncio.run(flow.async_step_ml_options(grouped))
    assert stored == asyncio.run(flow.async_step_ml_options(flat))
    assert stored["optimization_backup_reserve"] == 0.4
    assert stored["optimization_max_grid_export_w"] == 0
    assert stored["cost_neutral_enabled"] is True
    assert stored["optimization_spread_export_enabled"] is (battery == "sigenergy")
    if retailer == "amber":
        assert stored["amber_forecast_confidence_enabled"] is True
        flat["amber_forecast_confidence_enabled"] = False
        assert asyncio.run(flow.async_step_ml_options(flat))["amber_forecast_confidence_enabled"] is False


def test_amber_forecast_help_matches_the_default_on_each_surface():
    key = "amber_forecast_confidence_enabled"

    def descriptions(node):
        if not isinstance(node, dict):
            return
        if key in node.get("data_description", {}):
            yield node["data_description"][key]
        for child in node.values():
            yield from descriptions(child)

    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        tips = list(descriptions(json.loads(path.read_text())))
        assert len(tips) == 4
        assert all("saved it off" in tip and "miss a real later spike" in tip for tip in tips)
    strategy = (COMPONENT / "frontend" / "power-sync-strategy.js").read_text()
    row = next(line for line in strategy.splitlines() if "reg('switch', 'amber_forecast_confidence')" in line)
    assert "saved it off" in row and "miss a real later spike" in row


@pytest.mark.parametrize("enabled", ["export_boost", "chip_mode"])
def test_amber_options_groups_keep_site_and_tariff_settings_separate(flow_namespace, enabled):
    class Flow:
        configure = flow_namespace["async_step_amber_options"]
        _from_menu = True
        _opt_amber_sites = [{"id": "site", "status": "active"}]
        _pending_amber_site_id: str | None = None
        config_entry = SimpleNamespace(data={"battery_system": "sigenergy", "amber_api_token": "stub"})

        def _get_option(self, key, default):
            return True if key == f"{enabled}_enabled" else default

        def _selector_unit(self):
            return "c/kWh"

        def async_show_form(self, **kwargs):
            return kwargs

        def _save_and_finish(self, data):
            return data

    flow = Flow()
    form = asyncio.run(flow.configure())
    schema = {marker.schema: value for marker, value in form["data_schema"].schema.items()}
    assert {"amber_site_id", "update_amber_token", "auto_sync_enabled"} <= schema.keys()
    assert "force_tariff_mode_toggle" not in schema
    groups = {name: group for name, group in schema.items() if hasattr(group, "collapsed")}
    assert set(groups) == {"export_boost", "chip_mode"}
    assert [name for name, group in groups.items() if not group.collapsed] == [enabled]
    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        sections = json.loads(path.read_text())["options"]["step"]["amber_options"]["sections"]
        for name, group in groups.items():
            keys = [marker.schema for marker in group.schema.schema]
            assert keys[0] == f"{name}_enabled"
            assert set(keys) == sections[name]["data"].keys() == sections[name]["data_description"].keys()

    current = {"amber_site_id": "site", "auto_sync_enabled": False}
    option = {f"{enabled}_enabled": True}
    assert asyncio.run(flow.configure({**current, enabled: {**option, "amber_site_id": "ignored"}})) == (
        asyncio.run(flow.configure({**current, **option}))
    )
    assert flow._pending_amber_site_id == "site"


@pytest.mark.parametrize("retailer", ["amber", "globird"])
def test_options_menu_prioritizes_everyday_settings_with_existing_routes(flow_namespace, retailer):
    class Flow:
        init = flow_namespace["async_step_init"]
        advanced = flow_namespace["async_step_advanced"]

        def _effective_battery_system(self):
            return "sigenergy"

        def _get_option(self, key, default):
            return retailer if key == "electricity_provider" else default

        def async_show_menu(self, **kwargs):
            return kwargs["menu_options"]

    flow = Flow()
    init, advanced = asyncio.run(flow.init()), asyncio.run(flow.advanced())
    portal = ["provider_portal"] if retailer == "globird" else []
    assert init == ["pricing", *portal, "optimization", "ev_charging", "ev_load_management",
                    "battery_system", "battery_connection_profile", "sigenergy_connection", "advanced"]
    assert advanced[:2] == ["back", "display_currency"]
    for path in (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json"):
        steps = json.loads(path.read_text())["options"]["step"]
        assert "display_currency" not in steps["init"]["menu_options"]
        assert steps["advanced"]["menu_options"]["display_currency"] == "Display currency"
