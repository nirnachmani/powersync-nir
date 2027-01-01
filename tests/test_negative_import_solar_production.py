"""Amber/Sigenergy/explicit-PV regressions adapted from upstream 24fcc7d."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "custom_components/power_sync"
pkg = ModuleType("_pvfeature")
pkg.__path__ = [str(PACKAGE)]
sys.modules[pkg.__name__] = pkg

def load(name):
    spec = importlib.util.spec_from_file_location(f"_pvfeature.{name}", PACKAGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

pv = load("solar_production")
native = load("solar_production_native")

class Store:
    def __init__(self):
        self.data = None
        self.fail = False
        self.saves = []
    async def async_load(self):
        return deepcopy(self.data)
    async def async_save(self, value):
        if self.fail:
            raise OSError("storage unavailable")
        self.data = deepcopy(value)
        self.saves.append(deepcopy(value))

class Target:
    refresh = False
    def __init__(self, store, value=80):
        self.store = store
        self.value = value
        self.calls = []
        self.fail = False
        self.accept_without_apply = False
        self.unavailable = False
        self.after_read = None
    async def read(self):
        result = None if self.unavailable else {"value": self.value}
        if self.after_read:
            self.after_read()
        return result
    def stopped(self, original):
        return {"value": 0}
    async def write(self, state):
        assert self.store.data["records"], "snapshot must be durable before mutation"
        self.calls.append(deepcopy(state))
        if not self.fail and not self.accept_without_apply:
            self.value = state["value"]
        return not self.fail


def rig():
    store = Store()
    targets = {"a": Target(store), "b": Target(store, 65)}
    allowed = {"yes": True}
    manager = pv.ProductionStopManager(store, lambda identity: targets[identity["id"]], lambda: allowed["yes"])
    return manager, store, targets, allowed


def run(coro):
    return asyncio.run(coro)

@pytest.mark.parametrize("price", [0, 0.001, 20, None, "unknown", float("nan"), float("inf"), -float("inf"), True])
def test_only_finite_strict_negative_price_authorizes_new_stop(price):
    manager, store, targets, _ = rig()
    run(manager.update(price, [{"id": "a"}]))
    assert targets["a"].calls == []
    assert not store.saves

@pytest.mark.parametrize("restore_price", [0, 25, None, float("nan")])
def test_negative_import_independent_of_export_and_soc_restores_exact_prior_limit(restore_price):
    manager, store, targets, _ = rig()
    async def scenario():
        await manager.update(-0.01, [{"id": "a"}])
        assert manager.status == "limit_confirmed"
        assert manager.device_confirmed
        assert manager.physical_converged is None
        await manager.update(-10, [{"id": "a"}])
        assert len(targets["a"].calls) == 1
        assert store.data["records"][0]["original"] == {"value": 80}
        await manager.update(restore_price, [{"id": "a"}])
        assert targets["a"].value == 80
        assert not manager.owns_control
        assert manager.status == "normal"
    run(scenario())


def test_sigenergy_partial_limit_is_bounded_by_original():
    target = native.NativeProductionTarget(None, {"brand": "sigenergy"})
    target._pv_limit_effective = True
    assert target.limit({"pv_limit": 10000}, 7800) == {"pv_limit": 7800}
    assert target.limit({"pv_limit": 10000}, 15000) == {"pv_limit": 10000}


def test_native_partial_limit_tracks_changes_and_restores_original():
    store = Store()
    target = Target(store, value=20000)
    target.limit = lambda original, watts: {"value": min(original["value"], watts)}
    manager = pv.ProductionStopManager(store, lambda identity: target, lambda: True)

    async def scenario():
        await manager.update(-5, [{"id": "a"}], power_limit_w=7800)
        assert target.value == 7800
        await manager.update(-5, [{"id": "a"}], power_limit_w=5000)
        assert target.value == 5000
        await manager.update(1, [{"id": "a"}], power_limit_w=0)
        assert target.value == 20000
        assert not manager.owns_control

    run(scenario())


def test_storage_failure_prevents_first_stop_and_followup_write():
    manager, store, targets, _ = rig()
    async def scenario():
        store.fail = True
        with pytest.raises(OSError):
            await manager.update(-5, [{"id": "a"}])
        assert targets["a"].calls == []
        # A failed save must not let the next tick use an in-memory-only record.
        with pytest.raises(OSError):
            await manager.update(-5, [{"id": "a"}])
        assert targets["a"].calls == []
    run(scenario())


def test_failed_restore_is_retained_and_retried_across_restart():
    manager, store, targets, allowed = rig()
    async def scenario():
        await manager.update(-5, [{"id": "a"}])
        targets["a"].fail = True
        await manager.update(0, [{"id": "a"}])
        assert manager.status == "restore_pending"
        assert manager.owns_control and store.data["records"]
        targets["a"].fail = False
        restarted = pv.ProductionStopManager(store, lambda identity: targets[identity["id"]], lambda: allowed["yes"])
        await restarted.update(None, [])
        assert not restarted.owns_control
        assert targets["a"].value == 80
    run(scenario())


def test_acknowledgement_without_readback_never_reports_confirmed():
    manager, _, targets, _ = rig()
    targets["a"].accept_without_apply = True
    run(manager.update(-5, [{"id": "a"}]))
    assert manager.acknowledged and manager.command_attempted
    assert not manager.device_confirmed
    assert manager.status == "stop_pending"
    assert manager.physical_converged is None


def test_monitoring_denial_and_permission_change_during_read_send_no_commands():
    manager, _, targets, allowed = rig()
    async def scenario():
        allowed["yes"] = False
        await manager.update(-5, [{"id": "a"}])
        assert not targets["a"].calls
        allowed["yes"] = True
        targets["a"].after_read = lambda: allowed.update(yes=False)
        await manager.update(-5, [{"id": "a"}])
        assert not targets["a"].calls
    run(scenario())


def test_price_expiry_during_snapshot_prevents_stop():
    manager, _, targets, _ = rig()
    current = {"negative": True}
    manager.stop_permitted = lambda: current["negative"]
    targets["a"].after_read = lambda: current.update(negative=False)
    run(manager.update(-5, [{"id": "a"}]))
    assert not targets["a"].calls


def test_external_change_is_preserved_and_not_recaptured_as_new_baseline():
    manager, store, targets, _ = rig()
    async def scenario():
        await manager.update(-5, [{"id": "a"}])
        targets["a"].value = 40
        await manager.update(-5, [{"id": "a"}])
        assert manager.status == "external_control"
        assert manager.suspended
        await manager.update(0, [])
        assert targets["a"].value == 40
        assert not manager.owns_control
        assert store.data["records"] == []
    run(scenario())


def test_manual_takeover_restores_owned_state_and_suppresses_reentry_until_price_recovers():
    manager, _, targets, _ = rig()
    async def scenario():
        await manager.update(-5, [{"id": "a"}])
        assert await manager.release(suspend=True)
        targets["a"].value = 60  # manual limit
        await manager.update(-5, [{"id": "a"}])
        assert targets["a"].value == 60
        await manager.update(0, [{"id": "a"}])
        await manager.update(-5, [{"id": "a"}])
        assert targets["a"].value == 0
        await manager.release()
        assert targets["a"].value == 60
    run(scenario())


def test_multiple_devices_keep_independent_baselines_and_failed_stop_does_not_restore_other_owner():
    manager, _, targets, _ = rig()
    targets["b"].value = 0  # somebody else already stopped B
    async def scenario():
        await manager.update(-5, [{"id": "a"}, {"id": "b"}])
        assert not manager.device_confirmed
        await manager.update(10, [])
        assert targets["a"].value == 80
        assert targets["b"].value == 0
        assert not targets["b"].calls
    run(scenario())


def test_device_configuration_change_restores_old_before_stopping_new():
    manager, _, targets, _ = rig()
    async def scenario():
        await manager.update(-5, [{"id": "a"}])
        await manager.update(-5, [{"id": "b"}])
        assert targets["a"].value == 80
        assert targets["b"].value == 0
        await manager.shutdown()
        assert targets["b"].value == 65
        await manager.update(-5, [{"id": "a"}])
        assert targets["a"].value == 80
    run(scenario())


def test_physical_proof_requires_fresh_post_command_pv_not_zero_grid_export():
    manager, _, _, _ = rig()
    manager.observe_power(2500, datetime.now(timezone.utc))
    run(manager.update(-5, [{"id": "a"}]))
    before = manager.last_command_at - timedelta(seconds=1)
    manager.observe_power(0, before)
    assert manager.physical_converged is None
    after = datetime.now(timezone.utc)
    manager.observe_power(2500, after)
    assert manager.physical_converged is False
    manager.observe_power(25, after)
    assert manager.physical_converged is True
    manager.observe_power(float("nan"), after)
    assert manager.physical_converged is None


def interval(price=-5, **changes):
    item = {"type": "CurrentInterval", "channelType": "general", "perKwh": price,
            "estimate": False,
            "startTime": "2026-10-17T05:00:00+00:00", "endTime": "2026-10-17T05:30:00+00:00"}
    item.update(changes)
    return item

NOW = datetime(2026, 10, 17, 5, 10, tzinfo=timezone.utc)

@pytest.mark.parametrize("item", [
    interval(type="ForecastInterval"), interval(channelType="feedIn"), interval(estimate=True),
    interval(startTime="2026-10-17T05:15:00Z"), interval(endTime="2026-10-17T05:10:00Z"),
    interval(startTime="2026-10-17T05:00:00"), interval(endTime=None), interval(float("nan")),
])
def test_invalid_expired_future_or_feed_in_prices_cannot_authorize_production_stop(item):
    assert pv.current_import_price((SimpleNamespace(data={"current": [item]}),), NOW) is None


def test_current_retail_interval_without_feed_in_and_with_duration_is_sufficient():
    for item in (interval(), interval(endTime=None, duration=30)):
        assert pv.current_import_price((SimpleNamespace(data={"current": [item]}),), NOW) == -5
    assert pv.current_import_price((SimpleNamespace(data={"current": [interval(-5), interval(5)]}),), NOW) is None
    assert pv.current_import_price((SimpleNamespace(last_update_success=False, data={"current": [interval()]}),), NOW) is None


def test_projection_potential_uses_site_load_and_battery_capacity():
    assert pv.potential_pv_limits([2, 3], max_charge_w=20000, max_grid_import_w=14200) == [7800, 8800]
    assert pv.potential_pv_limits([2, 3], max_charge_w=20000, max_grid_import_w=14200, ev_max_kw=[7, 0]) == [14800, 8800]


def test_negative_import_pv_allowance_accounts_for_both_ac_limits():
    assert pv.potential_pv_limits([2, 3], max_charge_w=20000, max_grid_import_w=14200,
                                  native_ac_input_limit_w=10000, ev_max_kw=[0, 6]) == [10000, 14800]


def test_negative_import_projection_caps_forecast_to_planned_pv_ceiling():
    solar = [8, 8, 8]
    assert pv.planned_solar(solar, [-0.1, -0.1, 0.1], enabled=True, limits_w=[7800, 0, 0]) == [7.8, 0, 8]


def test_planner_zeros_only_explicitly_covered_pv_at_strict_negative_import():
    solar = [5, 6, 7, 8]
    assert pv.planned_solar(solar, [-0.1, 0, 1], enabled=True) == [0, 6, 7, 8]
    assert pv.planned_solar(solar, [-0.1] * 4, enabled=False) == solar
    assert solar == [5, 6, 7, 8]


def test_only_sigenergy_has_a_native_production_control():
    assert native.NATIVE_BRANDS == frozenset({"sigenergy"})


@pytest.mark.parametrize("brand", ["sigenergy", "generic_a", "generic_b"])
def test_explicit_pv_entity_supports_every_brand_without_touching_export_or_battery(brand):
    states={f"switch.{brand}_pv_enable":SimpleNamespace(state="on",attributes={})}
    calls=[]
    async def call(domain, service, data, blocking):
        calls.append((domain,service,data))
        if domain=="switch":states[data["entity_id"]].state="off" if service=="turn_off" else "on"
    hass=SimpleNamespace(states=SimpleNamespace(get=states.get),services=SimpleNamespace(async_call=call))
    identity={"entity_id":next(iter(states))}
    target=pv.EntityProductionTarget(hass,identity["entity_id"])
    manager=pv.ProductionStopManager(Store(),lambda _:target,lambda:True)
    async def scenario():
        await manager.update(-5,[identity])
        assert manager.device_confirmed
        await manager.update(0,[])
        assert states[identity["entity_id"]].state=="on"
        mutations=[(domain,service) for domain,service,_ in calls if domain!="homeassistant"]
        assert mutations==[("switch","turn_off"),("switch","turn_on")]
    run(scenario())


def test_number_production_control_requires_zero_and_restores_exact_nondefault_value():
    states={"number.pv_limit":SimpleNamespace(state="43",attributes={"min":0,"max":100})}
    async def call(domain,service,data,blocking):
        if domain=="number":states[data["entity_id"]].state=str(data["value"])
    hass=SimpleNamespace(states=SimpleNamespace(get=states.get),services=SimpleNamespace(async_call=call))
    target=pv.EntityProductionTarget(hass,"number.pv_limit")
    identity={"entity_id":"number.pv_limit"}
    manager=pv.ProductionStopManager(Store(),lambda _:target,lambda:True)
    async def scenario():
        await manager.update(-5,[identity])
        assert states[identity["entity_id"]].state=="0.0"
        await manager.update(0,[])
        assert states[identity["entity_id"]].state=="43.0"
        states[identity["entity_id"]].attributes["min"]=1
        assert pv.validate_production_entities(hass,[identity["entity_id"]])
        await manager.update(-5,[identity])
        assert not manager.device_confirmed
    run(scenario())


def test_sigenergy_modulates_pv_and_restores_original():
    from contextlib import asynccontextmanager
    registers = {40029: [1], 40031: [4], 40036: [0, 20000], 40038: [0, 0]}
    writes = []

    @asynccontextmanager
    async def transaction():
        yield

    async def connect():
        return True

    async def read(address, count=1):
        return registers[address]

    async def read_pv():
        return registers[40036][0] * 65536 + registers[40036][1]

    async def write(address, value):
        writes.append((address, value))
        registers[address] = value
        return True

    controller = SimpleNamespace(
        connect=connect, _modbus_transaction=transaction, _read_holding_registers=read,
        _get_current_pv_limit=read_pv, _write_holding_registers=write,
        _from_unsigned32=lambda value: [value >> 16, value & 65535],
        REG_REMOTE_EMS_ENABLE=40029, REG_REMOTE_EMS_CONTROL_MODE=40031,
        REG_PV_MAX_POWER_LIMIT=40036,
    )
    identity = {"brand": "sigenergy"}
    store = Store()
    manager = pv.ProductionStopManager(
        store, lambda _: native.NativeProductionTarget(controller, identity), lambda: True
    )

    async def scenario():
        await manager.update(-5, [identity], power_limit_w=7800)
        assert registers[40036] == [0, 7800]
        assert manager.as_dict()["target_power_w"] == 7800
        await manager.update(-5, [identity], power_limit_w=14800)
        assert registers[40036] == [0, 14800]
        await manager.update(-5, [identity], power_limit_w=0)
        assert registers[40036] == [0, 0]
        await manager.update(0, [])
        assert registers[40036] == [0, 20000]
        assert all(address == 40036 for address, _ in writes)
        assert registers[40038] == [0, 0]

    run(scenario())


@pytest.mark.parametrize("restore_mode", [1, 2])
def test_sigenergy_mode2_negative_price_stops_and_restores_exact_pv_limit(restore_mode):
    from contextlib import asynccontextmanager
    registers = {40029: [1], 40031: [2], 40036: [0, 20000], 40038: [0, 5000]}
    writes = []

    @asynccontextmanager
    async def transaction():
        yield

    async def connect():
        return True

    async def read(address, count=1):
        return registers[address]

    async def read_pv():
        return registers[40036][0] * 65536 + registers[40036][1]

    async def write(address, value):
        writes.append((address, value))
        registers[address] = value
        return True

    controller = SimpleNamespace(
        connect=connect, _modbus_transaction=transaction, _read_holding_registers=read,
        _get_current_pv_limit=read_pv, _write_holding_registers=write,
        _from_unsigned32=lambda value: [value >> 16, value & 65535],
        REG_REMOTE_EMS_ENABLE=40029, REG_REMOTE_EMS_CONTROL_MODE=40031,
        REG_PV_MAX_POWER_LIMIT=40036,
    )
    identity = {"brand": "sigenergy"}
    store = Store()
    manager = pv.ProductionStopManager(
        store, lambda _: native.NativeProductionTarget(controller, identity), lambda: True
    )

    async def scenario():
        await manager.update(-5, [identity])
        assert manager.owns_control, "mode 2 must admit the finite PV limit"
        assert store.data["records"][0]["original"] == {"pv_limit": 20000}
        assert registers[40036] == [0, 0]
        assert manager.device_confirmed and manager.physical_converged is None
        registers[40031] = [restore_mode]
        await manager.update(-5, [identity])
        assert manager.device_confirmed is (restore_mode == 2)
        await manager.update(0, [])
        assert registers[40036] == [0, 20000]
        assert writes == [(40036, [0, 0]), (40036, [0, 20000])]
        assert registers[40029] == [1] and registers[40031] == [restore_mode] and registers[40038] == [0, 5000]
        assert not manager.owns_control

    run(scenario())


def test_sigenergy_pv_only_limit_preserves_ems_and_export_and_recovers_when_mode_changes():
    from contextlib import asynccontextmanager
    registers = {40029:[1],40031:[3],40036:[0,7500],40038:[0,5000]}
    writes=[]
    @asynccontextmanager
    async def transaction():yield
    async def connect():return True
    async def read(address,count=1):return registers[address]
    async def read_pv():return registers[40036][0]*65536+registers[40036][1]
    async def write(address,value):writes.append((address,value));registers[address]=value;return True
    c=SimpleNamespace(connect=connect,_modbus_transaction=transaction,_read_holding_registers=read,
                      _get_current_pv_limit=read_pv,_write_holding_registers=write,
                      _from_unsigned32=lambda n:[n>>16,n&65535],REG_REMOTE_EMS_ENABLE=40029,
                      REG_REMOTE_EMS_CONTROL_MODE=40031,REG_PV_MAX_POWER_LIMIT=40036)
    identity={"brand":"sigenergy"};store=Store()
    manager=pv.ProductionStopManager(store,lambda _:native.NativeProductionTarget(c,identity),lambda:True)
    async def scenario():
        await manager.update(-5,[identity])
        assert manager.device_confirmed and registers[40036]==[0,0]
        assert registers[40029]==[1] and registers[40031]==[3] and registers[40038]==[0,5000]
        registers[40031]=[2]  # optimiser returns to self-consumption
        await manager.update(-5,[identity])
        assert manager.device_confirmed  # the limit remains eligible in mode 2
        await manager.update(0,[])
        assert registers[40036]==[0,7500]
        assert all(address==40036 for address,_ in writes)
        assert not manager.owns_control
    run(scenario())


def test_sigenergy_mode_and_ems_guards_recheck_before_stop():
    from contextlib import asynccontextmanager
    registers: dict[int, list[int] | None] = {40029: [1], 40031: [2]}
    writes = []

    @asynccontextmanager
    async def transaction():
        yield

    async def connect():
        return True

    async def read(address, count=1):
        return registers[address]

    async def write(address, value):
        writes.append((address, value))
        return True

    async def read_pv():
        return 20000

    controller = SimpleNamespace(
        connect=connect, _modbus_transaction=transaction, _read_holding_registers=read,
        _get_current_pv_limit=read_pv, _write_holding_registers=write,
        _from_unsigned32=lambda value: [value >> 16, value & 65535],
        REG_REMOTE_EMS_ENABLE=40029, REG_REMOTE_EMS_CONTROL_MODE=40031,
        REG_PV_MAX_POWER_LIMIT=40036,
    )

    async def scenario():
        target = native.NativeProductionTarget(controller, {"brand": "sigenergy"})
        for mode in (2, 3, 4, 5, 6):
            registers[40031] = [mode]
            original = await target.read()
            assert target.stopped(original) == {"pv_limit": 0}
        for mode in (0, 1, 7, None):
            registers[40031] = [mode] if mode is not None else None
            original = await target.read()
            assert target.stopped(original) is None
        registers[40031] = [2]
        await target.read()
        registers[40031] = [1]  # changed after the initial read
        assert not await target.write({"pv_limit": 0})
        registers[40031] = [2]
        registers[40029] = [0]
        assert not await target.write({"pv_limit": 0})
        assert target.stopped(await target.read()) is None
        assert not writes

    run(scenario())


def test_sigenergy_mode2_rejects_unrestorable_sentinel():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction():
        yield

    async def read(address, count=1):
        return {40029: [1], 40031: [2]}[address]

    async def connect():
        return True

    async def read_pv():
        return 0xFFFFFFFF

    controller = SimpleNamespace(
        connect=connect, _modbus_transaction=transaction,
        _read_holding_registers=read, _get_current_pv_limit=read_pv,
        REG_REMOTE_EMS_ENABLE=40029, REG_REMOTE_EMS_CONTROL_MODE=40031,
    )
    target = native.NativeProductionTarget(controller, {"brand": "sigenergy"})
    assert run(target.read()) is None


def test_one_unavailable_device_does_not_suppress_other_solar_controls():
    manager,_,targets,_=rig()
    async def broken_read():raise TimeoutError("offline inverter A")
    targets["a"].read=broken_read
    async def scenario():
        await manager.update(-5,[{"id":"a"},{"id":"b"}])
        assert targets["b"].value==0
        assert not manager.device_confirmed
        await manager.update(0,[])
        assert targets["b"].value==65
    run(scenario())


def test_zero_pv_at_night_and_precommand_samples_never_prove_a_physical_transition():
    manager,_,_,_=rig()
    manager.observe_power(0,datetime.now(timezone.utc))
    run(manager.update(-5,[{"id":"a"}]))
    manager.observe_power(0,datetime.now(timezone.utc))
    assert manager.device_confirmed and manager.physical_converged is None


@pytest.fixture
def runtime_rig(monkeypatch):
    storage = ModuleType("homeassistant.helpers.storage")
    store = Store()
    storage.Store = lambda *args: store
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    runtime_module = load("solar_production_runtime")
    now = datetime.now(timezone.utc)
    states = {
        "switch.pv_enable": SimpleNamespace(state="on", attributes={}),
        "binary_sensor.grid_connected": SimpleNamespace(state="on", attributes={}, last_updated=now),
        "sensor.import_price": SimpleNamespace(state="-5", attributes={"unit_of_measurement":"c/kWh", "valid_from":(now-timedelta(minutes=1)).isoformat(), "valid_to":(now+timedelta(minutes=1)).isoformat()}),
        "sensor.pv": SimpleNamespace(state="2500", attributes={"unit_of_measurement":"W"}, last_updated=now),
    }
    calls=[]
    async def call(domain,service,data,blocking):
        calls.append((domain,service,data))
        if domain=="switch":
            states[data["entity_id"]].state="on" if service=="turn_on" else "off"
    hass=SimpleNamespace(states=SimpleNamespace(get=states.get),services=SimpleNamespace(async_call=call))
    entry=SimpleNamespace(entry_id="entry",data={},options={pv.ENABLED:True,pv.ENTITIES:["switch.pv_enable"],pv.ALL_PV:True,
        "solar_production_import_price_entity":"sensor.import_price","solar_production_power_entity":"sensor.pv",
        "solar_production_grid_connected_entity":"binary_sensor.grid_connected"})
    data={};permission={"allowed":True}
    runtime=runtime_module.SolarProductionRuntime(hass,entry,data,lambda:permission["allowed"],None)
    return runtime,store,states,calls,permission,data


def test_sensor_reports_partial_limit_as_limited(monkeypatch):
    components = ModuleType("homeassistant.components")
    sensor = ModuleType("homeassistant.components.sensor")
    helpers_entity = ModuleType("homeassistant.helpers.entity")
    sensor.SensorEntity = object
    helpers_entity.DeviceInfo = dict
    monkeypatch.setitem(sys.modules, "homeassistant.components", components)
    monkeypatch.setitem(sys.modules, "homeassistant.components.sensor", sensor)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.entity", helpers_entity)
    const = ModuleType("_pvfeature.const")
    const.DOMAIN = "power_sync"
    monkeypatch.setitem(sys.modules, "_pvfeature.const", const)
    module = load("solar_production_sensor")
    entity = module.SolarProductionControlSensor(SimpleNamespace(entry_id="entry"))
    entity.hass = SimpleNamespace(data={"power_sync": {"entry": {"solar_production_stop": {
        "state": "limit_confirmed", "target_power_w": 7800, "physical_converged": None,
    }}}})
    assert entity.native_value == "Limited"


def test_demand_window_restores_owned_solar_before_start(runtime_rig, monkeypatch):
    runtime, store, states, _, _, data = runtime_rig
    clock = ModuleType("homeassistant.util")
    clock.dt = SimpleNamespace(now=lambda: datetime(2026, 12, 7, 13, 58, tzinfo=timezone.utc))
    monkeypatch.setitem(sys.modules, "homeassistant.util", clock)
    runtime.entry.options.update({
        "demand_charge_enabled": True, "demand_charge_start_time": "14:00",
        "demand_charge_end_time": "20:00", "demand_charge_days": "Weekdays Only",
    })

    async def scenario():
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"
        clock.dt.now = lambda: datetime(2026, 12, 7, 13, 59, tzinfo=timezone.utc)
        await runtime.tick()
        assert states["switch.pv_enable"].state == "on"
        assert data["solar_production_stop"]["state"] == "demand_window"
        assert not store.data["records"]
        clock.dt.now = lambda: datetime(2026, 12, 7, 20, tzinfo=timezone.utc)
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"

    run(scenario())


def test_demand_window_keeps_pv_forecast_even_at_negative_prices():
    assert pv.planned_solar([2., 2., 2.], [-.50] * 3, enabled=True,
                            limits_w=[1000] * 3, demand_slots=[False, True, False]) == [1., 2., 1.]


def test_native_runtime_projects_pv_control_when_negative_import_active(runtime_rig):
    runtime, _, _, _, _, _ = runtime_rig
    runtime.entry.options["battery_system"] = "sigenergy"
    runtime.entry.options[pv.ENTITIES] = []
    runtime.manager.device_confirmed = True
    assert runtime.can_stop()
    assert runtime.can_project()


@pytest.mark.parametrize('acceptance,load,expected', [(16.0, 8., 13800.), (0., 8.07, 0.), (0., 15., 800.)])
def test_native_negative_price_pv_uses_usable_demand_after_confirmed_charge(runtime_rig, acceptance, load, expected):
    runtime, store, states, _, _, data = runtime_rig
    runtime.entry.options.update(battery_system='sigenergy', optimization_native_ac_output_single_hybrid_attested=True,
                                 optimization_native_ac_input_limit_w=10000)
    runtime.entry.options[pv.ENTITIES] = []
    target = Target(store, value=20000)
    target.limit = lambda original, watts: {'value': min(original['value'], watts)}
    runtime.identities = lambda: [{'brand': 'sigenergy'}]
    runtime.manager.target_factory = lambda identity: target
    now = datetime.now(timezone.utc)
    action = SimpleNamespace(action='charge', power_w=16000., timestamp=now-timedelta(minutes=1))
    force = dict(active=True, type='charge', source='optimizer', scope='optimizer', power_w=16000.,
                 charge_command_plan=(action.timestamp, action.power_w), expires_at=now+timedelta(minutes=2))
    energy = dict(site_load_power=load, last_update=now, battery_level=100. if acceptance == 0 else 45.,
                  battery_power=-acceptance)
    optimizer = SimpleNamespace(_enabled=True, _config=SimpleNamespace(max_charge_w=20000, max_grid_import_w=14200),
        _get_current_action=lambda: action, _should_spread_import_schedule=lambda: False,
        _get_energy_data=lambda: energy, _get_active_force_state=lambda: force)
    data['optimization_coordinator'] = optimizer

    async def scenario():
        force['active'] = False
        await runtime.tick()
        assert target.value == 20000  # a solved action is not inverter authority
        force['active'] = True
        await runtime.tick()
        assert target.value == pytest.approx(expected)
        states['sensor.import_price'].state = '0'
        await runtime.tick()
        assert target.value == 20000

    run(scenario())


@pytest.mark.parametrize('exit_rule', ['confirmed_positive', 'self_consumption', 'expired', 'invalid_mode', 'lost_grid', 'next_negative'])
def test_native_pv_rollover_holds_existing_cap_only(runtime_rig, monkeypatch, exit_rule):
    runtime, store, states, _, _, data = runtime_rig
    clock = [datetime.now(timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(sys.modules[runtime.__class__.__module__], 'datetime', Clock)
    runtime.entry.options.update(battery_system='sigenergy')
    runtime.entry.options[pv.ENTITIES] = []
    quote = states['sensor.import_price']
    expiry = clock[0] + timedelta(seconds=1)
    quote.attributes.update(estimate=False, valid_to=expiry.isoformat())
    target = Target(store, value=20000)
    target.require_pv_first = target.effective = True
    target.limit = lambda original, watts: {'value': watts} if target.effective else None
    runtime.identities = lambda: [{'brand': 'sigenergy'}]
    runtime.manager.target_factory = lambda identity: target
    action = SimpleNamespace(action='charge', power_w=6000., timestamp=clock[0]-timedelta(minutes=1))
    force = dict(active=True, type='charge', source='optimizer', scope='optimizer', power_w=6000.,
                 charge_command_plan=(action.timestamp, action.power_w), expires_at=expiry)
    energy = dict(site_load_power=7., site_measured_at=clock[0], battery_power=0., battery_level=100.)
    data['optimization_coordinator'] = SimpleNamespace(_enabled=True,
        _config=SimpleNamespace(max_charge_w=20000, max_grid_import_w=14200),
        _get_current_action=lambda: action, _get_energy_data=lambda: energy, _get_active_force_state=lambda: force)

    async def scenario():
        await runtime.tick()
        assert target.value == 0
        writes = list(target.calls)
        clock[0] = expiry + timedelta(seconds=40)
        energy['site_measured_at'] = clock[0]
        states['binary_sensor.grid_connected'].last_updated = clock[0]
        await runtime.tick()
        assert target.value == 0 and target.calls == writes
        assert runtime.manager.device_confirmed
        if exit_rule == 'self_consumption':
            action.action = 'self_consumption'
        elif exit_rule == 'expired':
            clock[0] = expiry + timedelta(seconds=90)
            energy['site_measured_at'] = clock[0]
        elif exit_rule == 'invalid_mode':
            target.effective = False
        elif exit_rule == 'lost_grid':
            states['binary_sensor.grid_connected'].state = 'off'
        else:
            quote.state = '5' if exit_rule == 'confirmed_positive' else '-8'
            quote.attributes.update(valid_from=expiry.isoformat(), valid_to=(expiry+timedelta(minutes=5)).isoformat())
        await runtime.tick()
        assert target.value == (0 if exit_rule == 'next_negative' else 20000)
        if exit_rule == 'next_negative':
            assert target.calls == writes  # No duplicate write or fresh battery receipt.

    run(scenario())


@pytest.mark.parametrize("inverter_limit", [None, 10000])
def test_runtime_sizes_native_pv_using_charging_capacity_and_site_load(runtime_rig, inverter_limit):
    runtime, store, states, _, _, data = runtime_rig
    runtime.entry.options["battery_system"] = "sigenergy"
    runtime.entry.options[pv.ENTITIES] = []
    if inverter_limit:
        runtime.entry.options.update(optimization_native_ac_output_single_hybrid_attested=True,
                                     optimization_native_ac_input_limit_w=inverter_limit)
    target = Target(store, value=20000)
    target.limit = lambda original, watts: {"value": min(original["value"], watts)}
    runtime.identities = lambda: [{"brand": "sigenergy"}]
    runtime.manager.target_factory = lambda identity: target
    now = datetime.now(timezone.utc)
    action = SimpleNamespace(action="charge", power_w=12200, timestamp=now-timedelta(minutes=1))
    force = dict(active=True, type='charge', source='optimizer', scope='optimizer', power_w=20000.,
                 charge_command_plan=(action.timestamp, action.power_w), expires_at=now+timedelta(minutes=2))
    energy = {"site_load_power": 2, 'last_update': now, 'battery_level': 60., 'battery_power': -6.}
    optimizer = SimpleNamespace(
        _enabled=True, _config=SimpleNamespace(max_charge_w=20000, max_grid_import_w=14200),
        _get_current_action=lambda: action, _get_active_force_state=lambda: force,
        _get_energy_data=lambda: energy,
    )
    data["optimization_coordinator"] = optimizer

    async def scenario():
        await runtime.tick()
        assert target.value == (10000 if inverter_limit else 7800)
        energy["site_load_power"] = 9  # Includes EV demand.
        await runtime.tick()
        assert target.value == 14800
        energy["site_load_power"] = 2
        force['power_w'] = 12200
        await runtime.tick()
        # An attested AC-to-DC clamp is not the battery's combined ceiling.
        assert target.value == (10000 if inverter_limit else 0)
        force['power_w'] = 20000
        # The new negative tariff can arrive before a charge instruction.
        # Do not leave a previous negative-price PV limit in self-consumption.
        for action_name in ("idle", "self_consumption"):
            action.action = action_name
            await runtime.tick()
            assert target.value == 20000
            assert not runtime.can_project()
            assert data["solar_production_stop"]["state"] == "waiting_battery_dispatch"
        action.action = "charge"
        await runtime.tick()
        assert target.value == (10000 if inverter_limit else 7800)
        states["sensor.import_price"].state = "5"
        await runtime.tick()
        assert target.value == 20000

    run(scenario())


@pytest.mark.parametrize('spread,expected', [(False, 10000), (True, 0)])
def test_pv_topup_does_not_use_the_grid_only_charge_as_combined_capacity(runtime_rig, spread, expected):
    runtime, store, _, _, _, data = runtime_rig
    runtime.entry.options.update(battery_system='sigenergy', optimization_native_ac_output_single_hybrid_attested=True,
                                 optimization_native_ac_input_limit_w=10000)
    runtime.entry.options[pv.ENTITIES] = []
    target = Target(store, value=20000)
    target.limit = lambda original, watts: {'value': min(original['value'], watts)}
    runtime.identities = lambda: [{'brand': 'sigenergy'}]
    runtime.manager.target_factory = lambda identity: target
    now = datetime.now(timezone.utc)
    action = SimpleNamespace(action='charge', power_w=5865.3, ev_charge_w=7360, timestamp=now-timedelta(minutes=1))
    force = dict(active=True, type='charge', source='optimizer', scope='optimizer', power_w=5865.3,
                 charge_command_plan=(action.timestamp, action.power_w), expires_at=now+timedelta(minutes=3))
    energy = dict(site_load_power=3.8, last_update=now, battery_level=76.0, battery_power=-5.7)
    data['optimization_coordinator'] = SimpleNamespace(
        _enabled=True, _config=SimpleNamespace(max_charge_w=20000, max_grid_import_w=14200),
        _get_current_action=lambda: action, _get_energy_data=lambda: energy, _get_active_force_state=lambda: force,
        _should_spread_import_schedule=lambda: spread,
    )
    run(runtime.tick())
    assert target.value == expected


def test_pv_stop_reports_separate_confirmed_and_observed_state(runtime_rig, tmp_path):
    import importlib.util, json
    path = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/decision_diagnostics.py'
    spec = importlib.util.spec_from_file_location('pv_diagnostics_test', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime, _, _, _, _, data = runtime_rig
    async def scenario():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        data['decision_diagnostics'] = writer
        await runtime.tick()
        await writer.close()
    run(scenario())
    rows = [json.loads(line) for line in next(tmp_path.glob('optimizer-*.jsonl')).read_text().splitlines()]
    record = next(r for r in rows if r['event'] == 'solar_production_state')
    assert record['device_limit_confirmed'] is True
    assert record['physical_converged'] is None and record['price_cents'] == -5


def test_runtime_current_retail_stop_expiry_outage_and_disabled_option_recovery(runtime_rig):
    runtime,store,states,calls,permission,data=runtime_rig
    async def scenario():
        await runtime.tick()
        assert states["switch.pv_enable"].state=="off"
        assert data["solar_production_stop"]["device_limit_confirmed"]
        assert runtime.can_project()
        assert runtime.blocks_export_control
        # An outage withdraws the stop even while the price remains negative.
        states["binary_sensor.grid_connected"].state="off"
        await runtime.tick()
        assert states["switch.pv_enable"].state=="on"
        assert not runtime.blocks_export_control
        assert data["solar_production_stop"]["state"]=="grid_unavailable"
        states["binary_sensor.grid_connected"].state="on"
        await runtime.tick()
        assert states["switch.pv_enable"].state=="off"
        # Expired retail quote withdraws the stop without a new price callback.
        states["sensor.import_price"].attributes["valid_to"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        await runtime.tick()
        assert states["switch.pv_enable"].state=="on"
        states["sensor.import_price"].attributes["valid_to"]=(datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat()
        await runtime.tick()
        runtime.entry.options[pv.ENABLED]=False
        await runtime.tick()
        assert states["switch.pv_enable"].state=="on"
        assert store.data["records"]==[]
    run(scenario())


@pytest.mark.parametrize("connected,disconnected", [("On Grid", "Off Grid (Auto)"), ("on_grid", "off_grid_auto"), ("on_grid", "off_grid_manual")])
def test_sigenergy_grid_status_allows_fresh_on_grid_and_restores_on_loss(runtime_rig, connected, disconnected):
    runtime, _, states, _, _, data = runtime_rig
    entity = "sensor.sigen_plant_grid_connection_status"
    states[entity] = SimpleNamespace(
        state=connected, attributes={}, last_reported=datetime.now(timezone.utc)
    )
    runtime.entry.options["solar_production_grid_connected_entity"] = entity

    async def scenario():
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"
        states[entity].state = disconnected
        await runtime.tick()
        assert states["switch.pv_enable"].state == "on"
        states[entity].state = connected
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"
        states[entity].last_reported = datetime.now(timezone.utc) - timedelta(minutes=2)
        await runtime.tick()
        assert states["switch.pv_enable"].state == "on"
        assert data["solar_production_stop"]["state"] == "grid_unavailable"
        states[entity].last_reported = datetime.now(timezone.utc)
        states[entity].state = "unknown"
        await runtime.tick()
        assert states["switch.pv_enable"].state == "on"

    run(scenario())


def test_sigenergy_native_grid_readback_only_when_no_explicit_sensor(runtime_rig):
    runtime, _, states, _, _, data = runtime_rig
    runtime.entry.options["battery_system"] = "sigenergy"
    runtime.entry.options.pop("solar_production_grid_connected_entity")
    native = SimpleNamespace(last_update_success=True, data={
        "grid_status": "Active", "last_update": datetime.now(timezone.utc),
    })
    data["sigenergy_coordinator"] = native

    async def scenario():
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"
        native.data["last_update"] -= timedelta(seconds=91)
        await runtime.tick()
        assert states["switch.pv_enable"].state == "on"
        native.data["last_update"] = datetime.now(timezone.utc)
        native.last_update_success = False
        assert not runtime.grid_connected()
        native.last_update_success = True
        runtime.entry.options["solar_production_grid_connected_entity"] = "binary_sensor.grid_connected"
        states["binary_sensor.grid_connected"].state = "off"
        assert not runtime.grid_connected()

    run(scenario())


def test_runtime_never_stops_without_fresh_grid_connection_proof(runtime_rig):
    runtime,_,states,calls,_,data=runtime_rig
    states["binary_sensor.grid_connected"].last_updated=datetime.now(timezone.utc)-timedelta(minutes=2)
    run(runtime.tick())
    assert not [c for c in calls if c[0]=="switch"]
    assert data["solar_production_stop"]["state"]=="grid_unavailable"


def test_runtime_only_uses_selected_retail_provider_and_explicit_units(runtime_rig):
    runtime,_,states,_,_,_=runtime_rig
    assert runtime.price()==-5
    states["sensor.import_price"].attributes["unit_of_measurement"]="$/kWh"
    states["sensor.import_price"].state="-0.05"
    assert runtime.price()==-5
    states["sensor.import_price"].attributes["unit_of_measurement"]="AUD/MWh"
    assert runtime.price() is None
    runtime.entry.options["solar_production_import_price_entity"]=""
    runtime.entry.options["electricity_provider"]="unsupported_provider"
    now=datetime.now(timezone.utc)
    quote=interval(-50,startTime=(now-timedelta(minutes=1)).isoformat(),endTime=(now+timedelta(minutes=1)).isoformat())
    runtime.amber_coordinator=SimpleNamespace(data={"current":[quote]})
    # Non-Amber provider data must not authorize a stop.
    assert runtime.price() is None
    runtime.entry.options["electricity_provider"]="amber"
    assert runtime.price()==-50
    quote['estimate'] = True
    assert runtime.price() is None
    quote.pop('estimate')
    assert runtime.price() is None


def test_runtime_restore_reconciles_export_and_shutdown_blocks_queued_legacy_callbacks(runtime_rig):
    runtime,_,states,_,_,_=runtime_rig
    reconciled=[]
    async def reconcile():reconciled.append(states["switch.pv_enable"].state)
    runtime.after_restore=reconcile
    async def scenario():
        await runtime.tick()
        states["sensor.import_price"].state="0"
        await runtime.tick()
        assert reconciled==["on"]
        states["sensor.import_price"].state="-5"
        await runtime.tick()
        assert await runtime.shutdown()
        assert states["switch.pv_enable"].state=="on"
        assert runtime.blocks_export_control
        await runtime.tick()
        assert states["switch.pv_enable"].state=="on"
    run(scenario())


def test_temporary_handoff_restores_runtime_after_success_failure_and_cancellation(runtime_rig):
    runtime, _, states, _, _, _ = runtime_rig

    async def scenario():
        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"

        assert await runtime.temporary_handoff()
        assert states["switch.pv_enable"].state == "on"
        assert runtime.paused is False
        assert runtime.manager.stopping is False

        await runtime.tick()
        assert states["switch.pv_enable"].state == "off"
        target = runtime.target({"entity_id": "switch.pv_enable"})
        original_target_factory = runtime.manager.target_factory

        async def failed_write(state):
            return False

        target.write = failed_write
        runtime.manager.target_factory = lambda identity: target
        assert not await runtime.temporary_handoff()
        assert runtime.paused is False
        assert runtime.manager.owns_control
        runtime.manager.target_factory = original_target_factory

        release_started = asyncio.Event()

        async def cancelled_release():
            release_started.set()
            await asyncio.Future()

        original_release = runtime.manager.release
        runtime.manager.release = cancelled_release
        task = asyncio.create_task(runtime.temporary_handoff())
        await release_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runtime.paused is False
        runtime.manager.release = original_release

    run(scenario())


def test_overlapping_temporary_handoffs_remain_paused_until_both_finish(runtime_rig):
    runtime, _, _, _, _, _ = runtime_rig

    async def scenario():
        releases = [asyncio.Event(), asyncio.Event()]
        started = [asyncio.Event(), asyncio.Event()]
        calls = 0

        async def controlled_release():
            nonlocal calls
            index = calls
            calls += 1
            started[index].set()
            await releases[index].wait()
            return True

        runtime.manager.release = controlled_release
        first = asyncio.create_task(runtime.temporary_handoff())
        await started[0].wait()
        second = asyncio.create_task(runtime.temporary_handoff())
        await asyncio.sleep(0)
        assert calls == 1
        assert runtime.paused
        assert runtime._temporary_handoffs == 2

        releases[0].set()
        assert await first
        assert runtime.paused
        assert runtime._temporary_handoffs == 1
        await started[1].wait()
        assert runtime.paused
        releases[1].set()

        assert await second
        assert runtime.paused is False
        assert runtime._temporary_handoffs == 0

    run(scenario())


def test_temporary_handoff_cannot_revive_runtime_after_shutdown_starts(runtime_rig):
    runtime, _, _, _, _, _ = runtime_rig

    async def scenario():
        release_started = asyncio.Event()
        finish_release = asyncio.Event()

        async def controlled_release():
            release_started.set()
            await finish_release.wait()
            return True

        runtime.manager.release = controlled_release
        handoff = asyncio.create_task(runtime.temporary_handoff())
        await release_started.wait()
        shutdown = asyncio.create_task(runtime.shutdown())
        await asyncio.sleep(0)
        assert runtime.terminal
        assert runtime.paused

        finish_release.set()
        assert await handoff
        assert await shutdown
        assert runtime.terminal
        assert runtime.paused
        assert not await runtime.temporary_handoff()
        assert not await runtime.manual_handoff()

    run(scenario())


def extracted(path, name, namespace):
    import ast
    import textwrap
    source=path.read_text()
    node=next(node for node in ast.walk(ast.parse(source)) if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name==name)
    exec(textwrap.dedent(ast.get_source_segment(source,node)),namespace)
    return namespace[name]


def test_actual_fast_loop_cannot_overwrite_owned_production_stop():
    ticks=[]
    async def tick():ticks.append(True)
    runtime=SimpleNamespace(tick=tick,blocks_export_control=True)
    data={"solar_production_runtime":runtime}
    def forbidden(*args,**kwargs):raise AssertionError("legacy controller must not run while PV stop is owned")
    namespace={"_aemo_dispatch_entry_data":lambda:data,"ac_inverter_is_same_hybrid":forbidden,
               "_LOGGER":SimpleNamespace(error=forbidden)}
    callback=extracted(PACKAGE/"__init__.py","fast_load_following_update",namespace)
    run(callback(SimpleNamespace(second=0)))
    assert ticks==[True]


def test_legacy_inverter_paths_recheck_production_ownership_after_control_lock():
    import ast

    source = (PACKAGE / "__init__.py").read_text()
    tree = ast.parse(source)
    functions = {
        node.name: ast.get_source_segment(source, node) or ""
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in ("apply_inverter_curtailment", "fast_load_following_update")
    }

    apply_source = functions["apply_inverter_curtailment"]
    lock_index = apply_source.index("await inverter_control_lock.acquire()")
    post_lock_check = apply_source.index(
        'production = entry_data.get("solar_production_runtime")', lock_index
    )
    assert post_lock_check < apply_source.index(
        'controller = entry_data.get("inverter_controller")', post_lock_check
    )

    fast_source = functions["fast_load_following_update"]
    lock_index = fast_source.index("async with inverter_control_lock:")
    post_lock_check = fast_source.index(
        'production = entry_data.get("solar_production_runtime")', lock_index
    )
    assert post_lock_check < fast_source.index(
        "return await controller.curtail", post_lock_check
    )


def test_queued_legacy_curtailment_stops_when_production_takes_lock_ownership():
    lock = asyncio.Lock()
    runtime = SimpleNamespace(blocks_export_control=False)
    data = {"solar_production_runtime": runtime, "inverter_control_lock": lock}
    entry = SimpleNamespace(
        data={},
        options={
            "ac_enabled": True,
            "brand": "sigenergy",
            "host": "inverter.local",
        },
        entry_id="entry",
    )
    namespace = {
        "_aemo_dispatch_entry_data": lambda: data,
        "ac_inverter_is_same_hybrid": lambda: False,
        "entry": entry,
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_enabled",
        "CONF_INVERTER_BRAND": "brand",
        "CONF_INVERTER_HOST": "host",
        "CONF_INVERTER_PORT": "port",
        "DEFAULT_INVERTER_PORT": 502,
        "CONF_INVERTER_SLAVE_ID": "slave",
        "DEFAULT_INVERTER_SLAVE_ID": 1,
        "CONF_INVERTER_MODEL": "model",
        "CONF_INVERTER_TOKEN": "token",
        "CONF_FRONIUS_LOAD_FOLLOWING": "fronius_load_following",
        "CONF_INVERTER_RATED_POWER_W": "rated_power",
        "CONF_ENPHASE_USERNAME": "enphase_username",
        "CONF_ENPHASE_PASSWORD": "enphase_password",
        "CONF_ENPHASE_SERIAL": "enphase_serial",
        "CONF_ENPHASE_NORMAL_PROFILE": "enphase_normal_profile",
        "CONF_ENPHASE_ZERO_EXPORT_PROFILE": "enphase_zero_export_profile",
        "CONF_ENPHASE_IS_INSTALLER": "enphase_is_installer",
        "CONF_POWERWALL_OFFGRID_AS_CURTAILMENT": "powerwall_fallback",
        "_LOGGER": SimpleNamespace(warning=lambda *args: None, debug=lambda *args: None),
    }
    apply = extracted(PACKAGE / "__init__.py", "apply_inverter_curtailment", namespace)

    async def scenario():
        await lock.acquire()
        task = asyncio.create_task(apply(True, import_price=-5))
        await asyncio.sleep(0)
        runtime.blocks_export_control = True
        lock.release()
        assert await task is False

    run(scenario())


def test_queued_fast_loop_stops_when_production_takes_lock_ownership():
    lock = asyncio.Lock()
    calls = []

    async def tick():
        return None

    async def curtail():
        calls.append(True)
        return True

    runtime = SimpleNamespace(tick=tick, blocks_export_control=False)
    controller = SimpleNamespace(curtail=curtail)
    data = {
        "solar_production_runtime": runtime,
        "inverter_control_lock": lock,
        "inverter_controller": controller,
        "inverter_control_mode": "shutdown",
    }
    entry = SimpleNamespace(
        data={},
        options={
            "ac_enabled": True,
            "brand": "enphase",
            "host": "inverter.local",
        },
    )
    namespace = {
        "_aemo_dispatch_entry_data": lambda: data,
        "ac_inverter_is_same_hybrid": lambda: False,
        "entry": entry,
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_enabled",
        "CONF_INVERTER_BRAND": "brand",
        "CONF_INVERTER_HOST": "host",
        "_monitoring_mode_allows_curtailment": lambda enabled: enabled,
        "INVERTER_CONTROL_MODES": {"normal", "load_following", "shutdown", "curtailed"},
        "INVERTER_CONTROL_MODE_NORMAL": "normal",
        "INVERTER_CONTROL_MODE_LOAD_FOLLOWING": "load_following",
        "INVERTER_CONTROL_MODE_SHUTDOWN": "shutdown",
        "INVERTER_CONTROL_MODE_CURTAILED": "curtailed",
        "asyncio": asyncio,
        "datetime": datetime,
        "timedelta": timedelta,
        "_LOGGER": SimpleNamespace(debug=lambda *args: None, error=lambda *args, **kwargs: None),
    }
    callback = extracted(PACKAGE / "__init__.py", "fast_load_following_update", namespace)

    async def scenario():
        await lock.acquire()
        task = asyncio.create_task(callback(SimpleNamespace(second=0)))
        await asyncio.sleep(0)
        runtime.blocks_export_control = True
        lock.release()
        await task
        assert calls == []

    run(scenario())


def test_manual_inverter_services_handoff_production_before_control():
    import ast

    source = (PACKAGE / "__init__.py").read_text()
    tree = ast.parse(source)
    functions = {
        node.name: ast.get_source_segment(source, node) or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in ("handle_curtail_inverter", "handle_restore_inverter")
    }

    for name in ("handle_curtail_inverter", "handle_restore_inverter"):
        handler = functions[name]
        handoff = handler.index("await production.manual_handoff()")
        assert handoff < handler.index("await inverter_control_lock.acquire()")
        assert "production.shutdown()" not in handler


@pytest.mark.parametrize("handler_name", ["handle_curtail_inverter", "handle_restore_inverter"])
def test_manual_inverter_service_queued_before_shutdown_cannot_write(
    runtime_rig, handler_name
):
    runtime, _, _, _, _, entry_data = runtime_rig
    runtime.manager.loaded = True
    runtime.entry.options.update(
        {
            pv.ENABLED: False,
            "ac_enabled": True,
            "brand": "test_inverter",
            "host": "inverter.local",
        }
    )
    lock = entry_data["inverter_control_lock"]
    entry_data["solar_production_runtime"] = runtime
    writes = []

    async def curtail(*args, **kwargs):
        writes.append("curtail")
        return True

    async def restore():
        writes.append("restore")
        return True

    async def disconnect():
        return None

    controller = SimpleNamespace(
        curtail=curtail, restore=restore, disconnect=disconnect
    )
    logger = SimpleNamespace(
        info=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
        debug=lambda *args, **kwargs: None,
    )

    class HandoffRejected(Exception):
        pass

    namespace = {
        "asyncio": asyncio,
        "hass": runtime.hass,
        "entry": runtime.entry,
        "DOMAIN": "power_sync",
        "ServiceCall": object,
        "HomeAssistantError": HandoffRejected,
        "_LOGGER": logger,
        "ac_inverter_is_same_hybrid": lambda: False,
        "get_inverter_controller": lambda **kwargs: controller,
        "get_live_status": lambda: None,
        "_set_inverter_control_state": lambda *args, **kwargs: None,
        "CONF_AC_INVERTER_CURTAILMENT_ENABLED": "ac_enabled",
        "CONF_INVERTER_BRAND": "brand",
        "CONF_INVERTER_HOST": "host",
        "CONF_INVERTER_PORT": "port",
        "DEFAULT_INVERTER_PORT": 502,
        "CONF_INVERTER_SLAVE_ID": "slave_id",
        "DEFAULT_INVERTER_SLAVE_ID": 1,
        "CONF_INVERTER_MODEL": "model",
        "CONF_INVERTER_TOKEN": "token",
        "CONF_FRONIUS_LOAD_FOLLOWING": "fronius_load_following",
        "CONF_INVERTER_RATED_POWER_W": "rated_power_w",
        "CONF_ENPHASE_USERNAME": "enphase_username",
        "CONF_ENPHASE_PASSWORD": "enphase_password",
        "CONF_ENPHASE_SERIAL": "enphase_serial",
        "CONF_ENPHASE_NORMAL_PROFILE": "enphase_normal_profile",
        "CONF_ENPHASE_ZERO_EXPORT_PROFILE": "enphase_zero_export_profile",
        "CONF_ENPHASE_IS_INSTALLER": "enphase_is_installer",
        "CONF_SIGENERGY_EXPORT_LIMIT_KW": "sigenergy_export_limit_kw",
        "CONF_INVERTER_ENTITY_PREFIX": "inverter_entity_prefix",
        "INVERTER_CONTROL_MODE_LOAD_FOLLOWING": "load_following",
        "INVERTER_CONTROL_MODE_SHUTDOWN": "shutdown",
        "INVERTER_CONTROL_MODE_NORMAL": "normal",
    }
    runtime.hass.data = {"power_sync": {runtime.entry.entry_id: entry_data}}
    handler = extracted(PACKAGE / "__init__.py", handler_name, namespace)

    async def scenario():
        await lock.acquire()
        service = asyncio.create_task(handler(SimpleNamespace(data={})))
        await asyncio.sleep(0)
        shutdown = asyncio.create_task(runtime.shutdown())
        await asyncio.sleep(0)
        assert runtime.terminal
        lock.release()

        with pytest.raises(HandoffRejected):
            await service
        assert await shutdown
        assert writes == []

    run(scenario())


def test_intermediate_transitions_use_temporary_not_permanent_shutdown():
    config_source = (PACKAGE / "config_flow.py").read_text()
    monitoring_source = (PACKAGE / "monitoring.py").read_text()
    for source in (config_source, monitoring_source):
        assert "production.temporary_handoff()" in source
        assert "production.shutdown()" not in source


def test_confirmed_stop_replans_and_observed_ineffective_stop_withdraws_projection(runtime_rig):
    runtime,_,states,_,_,data=runtime_rig
    replans=[]
    data["optimization_coordinator"]=SimpleNamespace(_schedule_settings_reoptimization=lambda:replans.append(True))
    async def scenario():
        await runtime.tick()
        assert replans and runtime.can_project()
        # Fresh post-command PV that remains high is evidence the stop has not
        # physically converged. Do not keep a zero-PV planning assumption.
        states["sensor.pv"].last_updated=datetime.now(timezone.utc)
        await runtime.tick()
        assert runtime.manager.physical_converged is False
        assert not runtime.can_project()
    run(scenario())
