"""Exercise HA EV actions against isolated entries, storage and executors."""

import ast
import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol

ROOT = Path(__file__).resolve().parent.parent / "custom_components/power_sync"


@pytest.fixture
def actions():
    async def transaction(store, operation):
        return await operation()

    namespace = {
        "__package__": "power_sync",
        "asyncio": asyncio, "vol": vol, "DOMAIN": "power_sync",
        "HomeAssistantError": RuntimeError,
        "SupportsResponse": SimpleNamespace(OPTIONAL="optional"),
        "cv": SimpleNamespace(string=str, boolean=vol.Boolean(), datetime=lambda value: value),
        "RETURN_MODES": ("auto", "not_home", "home_at"),
        "async_update_solar_surplus_config": AsyncMock(return_value={"enabled": False}),
        "charging_mode_settings": runpy.run_path(str(ROOT / "ev_mode_settings.py"))["charging_mode_settings"],
        "run_ev_store_transaction": transaction,
        "is_retired_shared_vehicle_id": lambda entry, vehicle_id: vehicle_id == "generic_ev",
    }
    tree = ast.parse((ROOT / "ev_charging_services.py").read_text())
    tree.body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))]
    exec(compile(tree, "ev_charging_services", "exec"), namespace)
    return SimpleNamespace(**namespace)


def runtime():
    entry = SimpleNamespace(entry_id="one", domain="power_sync")
    store = SimpleNamespace(_data={}, async_save=AsyncMock())
    data = {"automation_store": store}
    hass = SimpleNamespace(data={"power_sync": {"one": data}})
    return hass, entry, store, data


def _charging_action(actions, hass, entry, mode):
    registered = {}
    hass.services = SimpleNamespace(
        has_service=lambda domain, name: name in registered,
        async_register=lambda domain, name, handler, **kw: registered.update(
            {name: (handler, kw["schema"])}),
    )
    hass.config_entries = SimpleNamespace(async_get_entry=lambda eid: entry)
    actions.register_services(hass)
    handler, schema = registered[f"set_{mode}_charging"]
    return lambda **data: asyncio.run(handler(SimpleNamespace(data=schema({"entry_id": "one", **data}))))


@pytest.mark.parametrize("enabled", [True, False])
def test_price_level_action_updates_thresholds_without_toggling(actions, enabled):
    hass, entry, store, data = runtime()
    store._data["price_level_charging"] = {"enabled": enabled, "preserve_home_battery": True}
    refresh = Mock()
    data["optimization_coordinator"] = SimpleNamespace(_schedule_settings_reoptimization=refresh)
    call = _charging_action(actions, hass, entry, "price_level")
    saved = call(recovery_soc=55, recovery_price_cents=18.5, opportunity_price_cents=-2)
    assert saved["enabled"] is enabled and saved["preserve_home_battery"] is True
    assert (saved["recovery_soc"], saved["recovery_price_cents"], saved["opportunity_price_cents"]) == (55, 18.5, -2)
    assert store._data["price_level_charging"] == saved
    refresh.assert_called_once_with()
    with pytest.raises(RuntimeError, match="finite number"):
        call(recovery_price_cents=float("nan"))
    with pytest.raises(RuntimeError, match="at least one"):
        call()
    store.async_save.assert_awaited_once()


def test_solar_surplus_action_routes_only_supplied_settings(actions):
    hass, entry, store, _ = runtime()
    call = _charging_action(actions, hass, entry, "solar_surplus")
    call(household_buffer_kw=1.5, home_battery_minimum=60)
    actions.async_update_solar_surplus_config.assert_awaited_once_with(
        hass, entry, store, {"household_buffer_kw": 1.5, "home_battery_minimum": 60}
    )
    for bad in ({"household_buffer_kw": 6}, {"stop_delay_minutes": 0}, {"recovery_soc": 40}):
        with pytest.raises(vol.Invalid):
            call(**bad)


def test_threshold_action_descriptions_match_validated_fields(actions):
    import yaml

    described = yaml.safe_load((ROOT / "services.yaml").read_text())
    for mode, rules in actions.ACTION_SETTINGS.items():
        fields = described[f"set_{mode}_charging"]["fields"]
        assert set(fields) == {"entry_id", "enabled", *rules}
        assert all(not fields[key]["required"] for key in ("enabled", *rules))


@pytest.mark.parametrize("mode", ["scheduled", "price_level"])
def test_mode_action_preserves_settings_and_other_modes(actions, mode):
    hass, entry, store, data = runtime()
    key = f"{mode}_charging"
    store._data = {key: {"enabled": True, "max_price_cents": 0, "custom": 12},
                   "solar_surplus_config": {"enabled": True}}
    refresh = Mock()
    data["optimization_coordinator"] = SimpleNamespace(_schedule_settings_reoptimization=refresh)
    asyncio.run(actions.async_set_charging_mode(hass, entry, mode, False))
    assert store._data[key]["enabled"] is False
    assert store._data[key]["max_price_cents"] == 0
    assert store._data[key]["custom"] == 12
    assert store._data["solar_surplus_config"]["enabled"] is True
    store.async_save.assert_awaited_once()
    refresh.assert_called_once_with()
    # No executor is required and no direct stop/start bypasses the coordinator.
    asyncio.run(actions.async_set_charging_mode(hass, entry, mode, False))
    assert store._data[key]["enabled"] is False


@pytest.mark.parametrize("mode", ["scheduled_charging", "price_level_charging"])
@pytest.mark.parametrize("previous", [None, {"enabled": True, "custom": 7}])
def test_save_failure_restores_original_and_does_not_refresh(actions, mode, previous):
    hass, entry, store, data = runtime()
    if previous is not None:
        store._data[mode] = previous
    store.async_save.side_effect = OSError("disk full")
    data["optimization_coordinator"] = SimpleNamespace(_schedule_settings_reoptimization=Mock())
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(actions.async_update_charging_config(hass, entry, store, mode, {"enabled": False}))
    assert store._data.get(mode) == previous
    data["optimization_coordinator"]._schedule_settings_reoptimization.assert_not_called()


@pytest.mark.parametrize("mode,field", [("scheduled_charging", "max_price_cents"),
                                         ("price_level_charging", "opportunity_price_cents")])
def test_mode_rejects_invalid_price_without_saving_other_edits(actions, mode, field):
    hass, entry, store, _ = runtime()
    previous = {"enabled": False, field: -3.25, "custom": 12}
    store._data[mode] = previous.copy()
    with pytest.raises(ValueError, match="finite number"):
        asyncio.run(actions.async_update_charging_config(hass, entry, store, mode,
                                                        {"enabled": True, field: float("inf")}))
    assert store._data[mode] == previous
    store.async_save.assert_not_awaited()


def test_scheduled_enable_requires_repairing_corrupt_protection(actions):
    hass, entry, store, _ = runtime()
    mode = "scheduled_charging"
    store._data[mode] = {"start_time": "24:00", "max_price_cents": "-2.5",
                         "preserve_home_battery": True, "enabled": False}
    with pytest.raises(ValueError, match="Repair invalid"):
        asyncio.run(actions.async_set_charging_mode(hass, entry, "scheduled", True))
    store.async_save.assert_not_awaited()
    result = asyncio.run(actions.async_update_charging_config(hass, entry, store, mode,
                         {"enabled": True, "start_time": "7:05", "no_grid_import": True}))
    assert result["start_time"] == "07:05" and result["max_price_cents"] == -2.5
    assert result["no_grid_import"] is True and result["preserve_home_battery"] is False


def test_action_and_api_updates_serialize_and_keep_latest_options(actions):
    hass, entry, store, _ = runtime()

    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def save():
            entered.set()
            await resume.wait()

        store.async_save.side_effect = save
        first = asyncio.create_task(actions.async_set_charging_mode(hass, entry, "scheduled", False))
        await entered.wait()
        second = asyncio.create_task(actions.async_update_charging_config(
            hass, entry, store, "scheduled_charging", {"start_time": "05:00", "max_price_cents": 0}))
        await asyncio.sleep(0)
        resume.set()
        await asyncio.gather(first, second)

    asyncio.run(run())
    assert store._data["scheduled_charging"]["enabled"] is False
    assert store._data["scheduled_charging"]["start_time"] == "05:00"
    assert store._data["scheduled_charging"]["max_price_cents"] == 0


def test_two_entries_are_independent_and_solar_uses_existing_cleanup(actions):
    hass, entry, store, _ = runtime()
    other = SimpleNamespace(_data={"scheduled_charging": {"enabled": True}}, async_save=AsyncMock())
    hass.data["power_sync"]["two"] = {"automation_store": other}
    asyncio.run(actions.async_set_charging_mode(hass, entry, "scheduled", False))
    assert other._data["scheduled_charging"]["enabled"] is True
    other.async_save.assert_not_called()
    asyncio.run(actions.async_set_charging_mode(hass, entry, "solar_surplus", False))
    actions.async_update_solar_surplus_config.assert_awaited_once_with(hass, entry, store, {"enabled": False})


def test_smart_schedule_requires_existing_vehicle_and_preserves_other_vehicle(actions):
    hass, entry, _, data = runtime()
    one, two = SimpleNamespace(enabled=True), SimpleNamespace(enabled=True)
    executor = SimpleNamespace(_settings={"VIN1": one, "VIN2": two},
                               _settings_vehicle_id=lambda vid: vid,
                               request_shared_smart_replan=Mock())

    async def commit(_store, vid, updates):
        settings = executor._settings[vid]
        changed = settings.enabled != updates["enabled"]
        settings.enabled = updates["enabled"]
        return settings, changed

    executor.async_save_settings_update = AsyncMock(side_effect=commit)
    data.update(auto_schedule_executor=executor, store=object())
    with pytest.raises(RuntimeError, match="existing Smart Schedule"):
        asyncio.run(actions.async_set_charging_mode(hass, entry, "smart_schedule", False, "unknown"))
    executor._settings["generic_ev"] = SimpleNamespace(enabled=True)
    with pytest.raises(RuntimeError, match="existing Smart Schedule"):
        asyncio.run(actions.async_set_charging_mode(hass, entry, "smart_schedule", False, "generic_ev"))
    assert executor._settings["generic_ev"].enabled is True
    executor.async_save_settings_update.assert_not_called()
    asyncio.run(actions.async_set_charging_mode(hass, entry, "smart_schedule", False, "VIN1"))
    assert one.enabled is False and two.enabled is True
    executor.async_save_settings_update.assert_awaited_once_with(data["store"], "VIN1", {"enabled": False})
    executor.request_shared_smart_replan.assert_called_once_with("VIN1")
    executor.async_save_settings_update.side_effect = OSError("disk full")
    with pytest.raises(OSError):
        asyncio.run(actions.async_set_charging_mode(hass, entry, "smart_schedule", True, "VIN1"))
    assert one.enabled is False


def test_registered_actions_validate_entry_and_route_each_mode(actions):
    hass, entry, store, data = runtime()
    registered = {}

    def register(domain, name, handler, **kwargs):
        registered[name] = (handler, kwargs["schema"])

    hass.services = SimpleNamespace(has_service=lambda domain, name: name in registered, async_register=register)
    hass.config_entries = SimpleNamespace(async_get_entry=lambda eid: entry if eid == "one" else None)
    actions.register_services(hass)
    actions.register_services(hass)
    assert set(registered) == {"set_scheduled_charging", "set_price_level_charging",
                               "set_solar_surplus_charging", "set_smart_schedule_charging", "set_ev_return"}
    for mode in ("scheduled", "price_level", "solar_surplus"):
        handler, schema = registered[f"set_{mode}_charging"]
        asyncio.run(handler(SimpleNamespace(data=schema({"entry_id": "one", "enabled": False}))))
        with pytest.raises(RuntimeError, match="loaded PowerSync"):
            asyncio.run(handler(SimpleNamespace(data={"entry_id": "other", "enabled": False})))
    assert store._data["scheduled_charging"]["enabled"] is False
    assert store._data["price_level_charging"]["enabled"] is False
    _, schema = registered["set_smart_schedule_charging"]
    with pytest.raises(vol.Invalid):
        schema({"entry_id": "one", "enabled": False})
    _, schema = registered["set_scheduled_charging"]
    with pytest.raises(vol.Invalid):
        schema({"entry_id": "one", "enabled": "not a boolean"})
    handler, schema = registered["set_ev_return"]
    request = {"entry_id": "one", "vehicle_id": "shared_ev_profile_a", "mode": "not_home"}
    assert schema(request) == request
    with pytest.raises(vol.Invalid):
        schema({**request, "mode": "tomorrow"})
    with pytest.raises(vol.Invalid):
        schema({"entry_id": "one", "mode": "auto"})
    with pytest.raises(RuntimeError, match="loaded PowerSync"):
        asyncio.run(handler(SimpleNamespace(data={**request, "entry_id": "other"})))


def test_return_action_uses_exact_vehicle_and_committed_entry_store(actions, monkeypatch):
    from datetime import datetime, timedelta
    from importlib import import_module
    from zoneinfo import ZoneInfo

    import_module("test_ev_price_level_ownership")  # Install the package stubs if run alone.
    dt = import_module("homeassistant.util").dt
    module = import_module("power_sync.optimization.ev_return")
    lock = import_module("power_sync.automations.ev_store_lock")
    monkeypatch.setitem(actions.async_set_ev_return.__globals__, "run_ev_store_transaction", lock.run_ev_store_transaction)
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 11, 20, 19, tzinfo=zone)
    monkeypatch.setattr(dt, "now", lambda: now, raising=False)
    monkeypatch.setattr(dt, "DEFAULT_TIME_ZONE", zone, raising=False)
    hass, entry, _, data = runtime()
    profile = "shared_ev_profile_a"
    store = SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock())
    answers = module.ReturnAnswers(store)
    sibling_store = module.ReturnAnswers(SimpleNamespace(async_load=AsyncMock(return_value={}), async_save=AsyncMock()))
    data["ev_return_answers"] = answers
    hass.data["power_sync"]["two"] = {"ev_return_answers": sibling_store}
    data["auto_schedule_executor"] = SimpleNamespace(
        _settings={profile: SimpleNamespace(enabled=True), "generic_ev": SimpleNamespace(enabled=True)},
        _settings_vehicle_id=lambda key: key,
    )
    refresh = Mock()
    data["optimization_coordinator"] = SimpleNamespace(_schedule_settings_reoptimization=refresh)
    monkeypatch.setattr(module, "supported_vehicle_sources", lambda _hass, _entry, ids: {key: object() for key in ids})
    registered = {}
    hass.services = SimpleNamespace(
        has_service=lambda _domain, name: name in registered,
        async_register=lambda _domain, name, handler, **kwargs: registered.update({name: (handler, kwargs["schema"])}),
        async_call=AsyncMock(),
    )
    hass.config_entries = SimpleNamespace(async_get_entry=lambda key: entry if key == entry.entry_id else None)
    actions.register_services(hass)
    handle, schema = registered["set_ev_return"]

    async def submit(mode, vehicle=profile, **extra):
        return await handle(SimpleNamespace(data=schema(dict(entry_id=entry.entry_id, vehicle_id=vehicle, mode=mode, **extra))))

    async def scenario():
        with pytest.raises(RuntimeError, match="own location tracker"):
            await submit("not_home", vehicle="generic_ev")
        store.async_save.assert_not_awaited()
        reply = await submit("not_home")
        expected = (now + timedelta(days=1)).replace(hour=10).isoformat()
        assert reply == {"vehicle_id": profile, "mode": "not_home", "until": expected}
        disk = store.async_save.await_args.args[0]
        assert disk[profile]["until"] == expected
        restarted = module.ReturnAnswers(SimpleNamespace(async_load=AsyncMock(return_value=disk)))
        assert (await restarted.snapshot()) == await answers.snapshot()
        assert await sibling_store.snapshot() == {}
        store.async_save.side_effect = OSError("test write failure")
        with pytest.raises(RuntimeError, match="could not be saved"):
            await submit("auto")
        assert (await answers.snapshot())[profile].until.isoformat() == expected
        refresh.assert_called_once_with()
        store.async_save.side_effect = None
        old = await answers.snapshot()
        await submit("home_at", time=now.replace(hour=23, tzinfo=None))
        await answers.retire(old)
        assert (await answers.snapshot())[profile].mode == "home_at"
        await submit("auto")
        assert await answers.snapshot() == {}
        hass.services.async_call.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("hour,minute,days", [(18, 0, 1), (6, 0, 0), (9, 30, 1)])
def test_default_not_home_expiry_uses_next_eligible_local_morning(hour, minute, days):
    from datetime import datetime, timedelta
    from importlib import import_module
    from zoneinfo import ZoneInfo

    import_module("test_ev_price_level_ownership")
    module = import_module("power_sync.optimization.ev_return")
    zone = ZoneInfo("Australia/Adelaide")
    now = datetime(2026, 10, 3, hour, minute, tzinfo=zone)
    answer = module.build_answer("not_home", None, now)
    expected = (now + timedelta(days=days)).replace(hour=10, minute=0)
    assert answer.until.isoformat() == expected.isoformat()
    assert answer.active(expected - timedelta(seconds=1))
    assert not answer.active(expected)


@pytest.mark.parametrize("existing,hidden_by", [(False, None), (True, None), (True, "user")])
def test_legacy_solar_switch_keeps_identity_and_visibility_but_new_setups_use_actions(existing, hidden_by):
    tree = ast.parse((ROOT / "switch.py").read_text())
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_legacy_solar_surplus_switch")
    entity_id = "switch.renamed_solar" if existing else None
    registry = SimpleNamespace(
        async_get_entity_id=Mock(return_value=entity_id),
        async_get=Mock(return_value=SimpleNamespace(hidden_by=hidden_by)),
        async_update_entity=Mock(), async_remove=Mock(),
    )
    factory = Mock(return_value="legacy entity")
    ns = {"er": SimpleNamespace(async_get=lambda hass: registry,
                                RegistryEntryHider=SimpleNamespace(INTEGRATION="integration")),
          "DOMAIN": "power_sync", "SolarSurplusChargingSwitch": factory}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "legacy switch", "exec"), ns)
    hass, entry = object(), SimpleNamespace(entry_id="one")
    result = ns["_legacy_solar_surplus_switch"](hass, entry)
    registry.async_get_entity_id.assert_called_once_with("switch", "power_sync", "one_solar_surplus_ev_charging")
    registry.async_remove.assert_not_called()
    if existing:
        assert result == "legacy entity"
        factory.assert_called_once_with(hass, entry)
        registry.async_update_entity.assert_not_called()
    else:
        assert result is None
        factory.assert_not_called()
        registry.async_update_entity.assert_not_called()


def test_actions_unregister_and_register_again_after_reload(actions):
    registered = {}
    hass = SimpleNamespace(services=SimpleNamespace(
        has_service=lambda domain, name: name in registered,
        async_register=lambda domain, name, handler, **kw: registered.update({name: handler}),
        async_remove=lambda domain, name: registered.pop(name),
    ))
    actions.register_services(hass)
    expected = set(registered)
    assert "set_ev_return" in expected
    actions.unregister_services(hass)
    assert registered == {}
    actions.register_services(hass)
    assert set(registered) == expected


def test_smart_action_waits_for_ev_transaction_and_rechecks_profile(actions):
    import importlib.util

    spec = importlib.util.spec_from_file_location("ev_test_lock", ROOT / "automations/ev_store_lock.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    globals_ = actions.async_set_charging_mode.__globals__
    globals_["run_ev_store_transaction"] = module.run_ev_store_transaction
    hass, entry, _, data = runtime()
    car = SimpleNamespace(enabled=True)
    executor = SimpleNamespace(_settings={"car": car}, save_settings=AsyncMock())
    store = SimpleNamespace()
    data.update(auto_schedule_executor=executor, store=store)

    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def delete_profile():
            entered.set()
            await resume.wait()
            del executor._settings["car"]

        deletion = asyncio.create_task(module.run_ev_store_transaction(store, delete_profile))
        await entered.wait()
        action = asyncio.create_task(actions.async_set_charging_mode(hass, entry, "smart_schedule", False, "car"))
        await asyncio.sleep(0)
        resume.set()
        await deletion
        with pytest.raises(RuntimeError, match="existing Smart Schedule"):
            await action

    asyncio.run(run())
    assert car.enabled is True
    executor.save_settings.assert_not_called()


@pytest.mark.parametrize("remaining", [False, True])
def test_action_unload_ignores_global_metadata_but_preserves_other_entries(remaining):
    tree = ast.parse((ROOT / "__init__.py").read_text())
    unload = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_unload_entry")
    cleanup = next(n for n in unload.body if isinstance(n, ast.If)
                   and "_unregister_ev_charging_services" in ast.unparse(n))
    cleanup.body = [n for n in cleanup.body if not isinstance(n, ast.ImportFrom)]
    remove = Mock()
    unregister = Mock()
    data = {"automation_store": object()}
    if remaining:
        data["other"] = {}
    hass = SimpleNamespace(data={"power_sync": data}, services=SimpleNamespace(async_remove=remove),
                           config_entries=SimpleNamespace(async_entries=lambda domain: [SimpleNamespace(entry_id="other")]))
    ns = {"hass": hass, "DOMAIN": "power_sync", "SERVICE_SYNC_TOU": "sync_tou",
          "SERVICE_SYNC_NOW": "sync_now", "_unregister_ev_charging_services": unregister}
    exec(compile(ast.Module(body=[cleanup], type_ignores=[]), "unload", "exec"), ns)
    assert unregister.call_count == (0 if remaining else 1)
