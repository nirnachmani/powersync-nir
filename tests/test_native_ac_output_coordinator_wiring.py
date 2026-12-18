"""Live coordinator gating for the optional native-hybrid AC output ceiling."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from test_shared_loadpoint_binding import shared_loadpoint

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "custom_components" / "power_sync" / "optimization" / "coordinator.py"


def _resolver():
    tree = ast.parse(SOURCE.read_text())
    node = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "_native_ac_output_limit_for_solve"
    )
    namespace = {"math": __import__("math"), "__package__": "custom_components.power_sync.optimization"}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_native_ac_output_limit_for_solve"]


def _entry(**options):
    return SimpleNamespace(data={"battery_system": "sigenergy"}, options=options)


def _plan(vehicle_id):
    return SimpleNamespace(vehicle_id=vehicle_id)


def test_native_ac_output_requires_explicit_attestation_and_validated_rating():
    resolve = _resolver()
    entry = _entry(
        optimization_native_ac_output_single_hybrid_attested=True,
        optimization_native_ac_output_limit_w=10000,
    )

    assert resolve(_entry(), (), None) is None
    assert resolve(_entry(
        optimization_native_ac_output_single_hybrid_attested=True,
        optimization_native_ac_output_limit_w=0,
    ), (), None) is None
    assert resolve(entry, (), None) == 10_000


def test_native_ac_output_rejects_unmodelled_or_unsupported_ev_composition():
    resolve = _resolver()
    base = {
        "optimization_native_ac_output_single_hybrid_attested": True,
        "optimization_native_ac_output_limit_w": 10000,
        "sigenergy_charger_enabled": True,
        "sigenergy_charger_type": "evac",
    }

    assert resolve(_entry(**base), (_plan("sigenergy_charger"),), None) == 10_000
    assert resolve(_entry(**base), (), [0.0, 1.0]) is None
    assert resolve(_entry(**{**base, "sigenergy_charger_type": "evdc"}),
                   (_plan("sigenergy_charger"),), None) is None
    assert resolve(_entry(**base), (_plan("generic_ev"),), None) is None
    assert resolve(_entry(**base), (_plan("unknown"),), None) is None


def test_shared_evac_binding_is_an_ac_load_but_ambiguous_backends_are_not():
    resolve = _resolver()
    settings = {
        'optimization_native_ac_output_single_hybrid_attested': True,
        'optimization_native_ac_output_limit_w': 9999,
        'sigenergy_charger_enabled': True,
        'sigenergy_charger_type': 'evac',
        'shared_loadpoint_connected_vehicle_entity': 'sensor.connected_vehicle',
        'shared_loadpoint_profile_a_name': 'Vehicle A',
        'shared_loadpoint_profile_a_state': 'a',
        'shared_loadpoint_profile_b_name': 'Vehicle B',
        'shared_loadpoint_profile_b_state': 'b',
    }
    plan = [_plan(shared_loadpoint.PROFILE_A_ID)]
    assert resolve(_entry(**settings), plan, None) == 9999
    assert resolve(_entry(**settings, generic_charger_enabled=True), plan, None) is None
    assert resolve(_entry(**settings, battery_system='tesla'), plan, None) is None


def test_native_ac_input_requires_attested_matched_plant_or_explicit_rating(monkeypatch):
    from custom_components.power_sync import native_ac_input as ac

    entry = _entry(optimization_native_ac_output_single_hybrid_attested=True,
                   optimization_native_ac_output_limit_w=8000,
                   sigenergy_modbus_host="plant.test", sigenergy_modbus_port=502,
                   sigenergy_modbus_slave_id=247)
    connection = dict(host="plant.test", port=502, slave_id=247, inverter_slave_ids=1)
    plant = SimpleNamespace(entry_id="native", data={"plant_connection": connection,
                                                    "inverter_connections": ["one"]})
    device = SimpleNamespace(model="SigenStor EC 10.0 SP AU", manufacturer="Sigenergy",
                             identifiers={("sigen", "inverter")}, disabled_by=None)
    devices = [device]
    monkeypatch.setattr(ac, "_sigen_devices", lambda _hass, _entry: devices)
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda _domain: [plant]))

    assert ac.native_ac_input_limit(hass, entry, (), None) == 10000
    assert ac.native_ac_input_limit(hass, entry, (_plan("unknown"),), None) is None
    assert ac.native_ac_input_limit(hass, entry, (), [1000.]) is None
    connection["host"] = "other.test"
    assert ac.native_ac_input_limit(hass, entry, (), None) is None
    connection["host"] = "plant.test"
    connection["inverter_slave_ids"] = [1, 2]
    assert ac.native_ac_input_limit(hass, entry, (), None) is None
    connection["inverter_slave_ids"] = [1]
    assert ac.native_ac_input_limit(hass, entry, (), None) == 10000
    devices.append(device)
    assert ac.native_ac_input_limit(hass, entry, (), None) is None
    devices.pop()
    device.model = "unknown"
    assert ac.native_ac_input_limit(hass, entry, (), None) is None
    entry.options["optimization_native_ac_input_limit_w"] = 7000
    assert ac.native_ac_input_limit(hass, entry, (), None) == 7000
    del entry.options["optimization_native_ac_output_limit_w"]
    assert ac.native_ac_input_limit(hass, entry, (), None) == 7000
    entry.options["optimization_native_ac_output_single_hybrid_attested"] = False
    assert ac.native_ac_input_limit(hass, entry, (), None) is None


def test_both_native_ac_limits_reach_every_optimizer_solve_path():
    tree = ast.parse(SOURCE.read_text())
    arguments = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "solve_arguments"
    )
    returned = next(node.value for node in ast.walk(arguments)
                    if isinstance(node, ast.Return))
    assert isinstance(returned, ast.Tuple)
    assert ast.unparse(returned.elts[-1]) == '*native_ac_limits'
    limit_assignment = next(node for node in arguments.body if isinstance(node, ast.Assign)
                            and isinstance(node.targets[0], ast.Name)
                            and node.targets[0].id == 'native_ac_limits')
    for rated_input, rated_output, expected in [(10000, 9999, (9999, 10000)), (10000, None, (None, 10000)),
                                                (None, 9999, (9999,)), (None, None, ())]:
        assert eval(compile(ast.Expression(limit_assignment.value), str(SOURCE), 'eval'), {
            'native_ac_output_limit_w': rated_output, 'native_ac_input_limit_w': rated_input,
        }) == expected
    resolver = next(node for node in ast.walk(arguments) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == '_native_ac_output_limit_for_solve')
    assert isinstance(resolver.args[1], ast.Name) and resolver.args[1].id == 'plan'

    source = SOURCE.read_text()
    assert "parallel_solar = SolarComparison.start(" in source
    assert "arguments = solve_arguments(plan" in source
    assert "self._optimizer.optimize,\n                            *arguments" in source
