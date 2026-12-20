"""Live coordinator gating for the optional native-hybrid AC output ceiling."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast

import pytest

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


@pytest.mark.parametrize('fault', [None, 'stale', 'unpaired', 'unbalanced', 'import', 'not_full',
                                   'open_export', 'wrong_lease', 'wrong_profile', 'paid', 'not_priority',
                                   'outside_slot', 'different_candidate', 'third_party_pv'])
def test_running_native_solar_uses_paired_house_load_for_current_solve_slot(fault):
    from custom_components.power_sync import native_ac_output as ac

    now = datetime(2026, 6, 8, 13, 6, 3, tzinfo=timezone.utc)
    stamps = [now.replace(second=0), now.replace(minute=11, second=0)]
    entry = _entry()
    entry.entry_id = 'test'
    profile = shared_loadpoint.PROFILE_A_ID
    lease = dict(owner='powersync', owner_mode='solar_surplus', session_id='solar-run',
                 active_profile_id=profile)
    request = dict(mode='solar_surplus', solar_session='solar-run', profile=profile,
                   decided_at=now, allow_grid=False, allow_battery=False)
    plan = [SimpleNamespace(vehicle_id=profile, optional_only=True, solar_priority_now=True,
                            opportunity_power_kw=7.68)]
    site = dict(evac_plant_observed_at=now, evac_site_observed_at=now,
                battery_level=100, battery_power=0., grid_power=0., export_limit_kw=0.,
                solar_power=4.11, site_load_power=4.11, evac_power_at_site_sample=1.32,
                telemetry_observed_at={'battery_level': now, 'battery_power': now})
    entry_data = dict(sigenergy_coordinator=SimpleNamespace(data=site, last_update_success=True),
                      ev_ownership={'sigenergy_charger': lease}, _shared_opportunity_request=request)
    hass = SimpleNamespace(data={'power_sync': {'test': entry_data}})
    if fault == 'stale':
        site.update(evac_plant_observed_at=now-timedelta(seconds=31),
                    evac_site_observed_at=now-timedelta(seconds=31))
    elif fault == 'unpaired':
        site['evac_site_observed_at'] = now-timedelta(seconds=2)
    elif fault == 'unbalanced':
        site['solar_power'] = 3.2
    elif fault == 'import':
        site.update(grid_power=0.3, solar_power=3.81)
    elif fault == 'not_full':
        site['battery_level'] = 99.7
    elif fault == 'open_export':
        site['export_limit_kw'] = 0.2
    elif fault == 'wrong_lease':
        lease['session_id'] = 'different'
    elif fault == 'wrong_profile':
        lease['active_profile_id'] = shared_loadpoint.PROFILE_B_ID
    elif fault == 'paid':
        request['allow_grid'] = True
    elif fault == 'not_priority':
        plan[0].solar_priority_now = False
    elif fault == 'outside_slot':
        request['decided_at'] = stamps[0]-timedelta(seconds=1)
    elif fault == 'different_candidate':
        entry_data['_shared_opportunity_request'] = dict(request)
    elif fault == 'third_party_pv':
        site['third_party_pv_power_kw'] = 0.5
    forecast = [4.74, 3.9]
    first = ac.running_solar_first_slot_load_kw(hass, entry, plan, request, stamps, now=now)
    if fault is None:
        assert first == pytest.approx(2.79)
    else:
        assert first is None

    # Check the actual argument builder, not just a detached measurement helper.
    tree = ast.parse(SOURCE.read_text())
    solve_args = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'solve_arguments')
    scope = {n.id: None for n in ast.walk(solve_args) if isinstance(n, ast.Name)}
    scope.update(__package__='custom_components.power_sync.optimization',
                 self=SimpleNamespace(hass=hass, _entry=entry, _pending_shared_opportunity=request,
                     _cost_function=SimpleNamespace(value='cost'), _config=SimpleNamespace(allow_grid_charge=True),
                     _last_zerohero_bonus_prices=None, _last_zerohero_bonus_cap_kwh=None,
                     _last_zerocharge_bonus_prices=None, _last_zerocharge_bonus_cap_kwh=None,
                     _last_import_bonus_group_ids=None, _last_export_bonus_group_ids=None,
                     _last_optimizer_price_valid_slots=None, _should_disable_idle_schedule=lambda: False,
                     _battery_provenance_is_usable=lambda: False),
                 _native_ac_output_limit_for_solve=lambda *_: 10000,
                 dt_util=SimpleNamespace(utcnow=lambda: now), priority_export_slots=[],
                 load_forecast=forecast, schedule_timestamps=stamps, bool=bool, any=any, getattr=getattr)
    exec(compile(ast.Module(body=[solve_args], type_ignores=[]), str(SOURCE), 'exec'), scope)
    build_arguments = cast(Callable[..., tuple[Any, ...]], scope['solve_arguments'])
    args = build_arguments(plan)
    assert args[3] == pytest.approx([2.79, 3.9] if fault is None else forecast)
    assert forecast == [4.74, 3.9] and args[-1] == 10000
