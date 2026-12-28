"""Behavior tests for pure shared-loadpoint observation reconciliation."""

import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = (
    ROOT
    / "custom_components"
    / "power_sync"
    / "automations"
    / "external_session_reconciler.py"
)
SPEC = importlib.util.spec_from_file_location("powersync_external_session_reconciler_test", MODULE_PATH)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


UTC = timezone.utc
NOW = datetime(2026, 10, 10, 4, 0, tzinfo=UTC)


def test_pending_generic_warning_requires_strict_post_dispatch_power(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    now = datetime.now(UTC)
    dispatch = now - timedelta(seconds=10)
    state = SimpleNamespace(state="0", attributes={"unit_of_measurement": "W"},
                            last_reported=None, last_updated=now - timedelta(seconds=1))
    record = {"dispatch_at": dispatch.isoformat(), "parameters": {"charger_power_entity": "sensor.ev"}}
    store = SimpleNamespace(_data={"vehicle_charging_configs": [], "_shared_pending_stops": {"generic_ev": record}})
    async def save(): pass
    store.async_save = save
    entry = SimpleNamespace(entry_id="entry", data={"generic_charger_power_entity": "sensor.ev"}, options={})
    hass = SimpleNamespace(data={"power_sync": {"entry": {"automation_store": store, "_shared_stop_fences": {"generic_ev": {"record": record}}}}},
                           states=SimpleNamespace(get=lambda entity: state))
    shared = SimpleNamespace(binding_for_entry=lambda e: True, resolve_active_shared_profile=lambda h, e: "car",
                             canonical_shared_loadpoint_id=lambda e, p: "generic_ev")
    command = {"settled_at": None}
    observed = Mock(side_effect=lambda *args, **kwargs: command.update(settled_at="yes"))
    ownership = SimpleNamespace(get_ev_last_commands=lambda h, e: {"generic_ev": command}, _schedule_runtime_save=Mock())
    monkeypatch.setattr(module, "__package__", "custom_components.power_sync.automations")
    monkeypatch.setitem(sys.modules, "custom_components.power_sync.automations.shared_loadpoint", shared)
    monkeypatch.setitem(sys.modules, "custom_components.power_sync.automations.ev_ownership", ownership)
    monkeypatch.setitem(sys.modules, "custom_components.power_sync.action_events", SimpleNamespace(observe_ev_stop=observed))
    async def scenario():
        await module.reconcile_selected_shared_loadpoint_cycle(hass, entry, now=now)
        assert not observed.called
        state.last_reported = now - timedelta(seconds=1)
        state.attributes["unit_of_measurement"] = "MW"
        await module.reconcile_selected_shared_loadpoint_cycle(hass, entry, now=now)
        assert not observed.called
        state.attributes["unit_of_measurement"] = "W"
        record["dispatch_at"] = None
        await module.reconcile_selected_shared_loadpoint_cycle(hass, entry, now=now)
        assert not observed.called
        record["dispatch_at"] = dispatch.isoformat()
        await module.reconcile_selected_shared_loadpoint_cycle(hass, entry, now=now)
        # Only the identity-bound stop lifecycle may clear a pending warning.
        assert not observed.called
        observed.reset_mock()
        hass.data["power_sync"]["entry"]["_shared_stop_fences"].clear()
        store._data["_shared_pending_stops"].clear()
        state.last_reported = None
        await module.reconcile_selected_shared_loadpoint_cycle(hass, entry, now=now)
        assert observed.call_count == 1
    asyncio.run(scenario())


def test_strict_generic_stop_observation_rejects_cached_low_power() -> None:
    from types import SimpleNamespace

    state = SimpleNamespace(state="0", attributes={"unit_of_measurement": "W"}, last_reported=NOW)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: state))
    observe = getattr(module, "generic_stop_observation_from_hass", None)
    assert observe is not None
    result = observe(hass, binding_id="generic_ev", params={"charger_power_entity": "sensor.ev"},
                     stop_at=NOW, now=NOW + timedelta(seconds=1))
    assert result.charging is None


@pytest.mark.parametrize("report_field", ["missing", "none"])
def test_strict_generic_stop_rejects_attribute_only_update(report_field) -> None:
    from types import SimpleNamespace

    state = SimpleNamespace(
        state="0", attributes={"unit_of_measurement": "W"},
        last_updated=NOW + timedelta(seconds=1), last_changed=NOW - timedelta(seconds=1),
    )
    if report_field == "none":
        state.last_reported = None
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: state))
    result = module.generic_stop_observation_from_hass(
        hass, binding_id="generic_ev", params={"charger_power_entity": "sensor.ev"},
        stop_at=NOW, now=NOW + timedelta(seconds=2),
    )
    assert result.charging is None
    assert result.evidence == "unknown_stop_observation"


def test_strict_evac_stop_observation_reads_twelve_input_registers() -> None:
    calls = []

    async def read(address, count):
        calls.append((address, count))
        return [2, 0, 0, 0, 50, 0, 0, 0, 0, 0, 0, 0]

    observe = getattr(module, "evac_stop_observation_from_reader", None)
    assert observe is not None
    result = asyncio.run(observe(binding_id="sigenergy_charger", stop_at=NOW,
                                 read_input_registers=read,
                                 clock=lambda: NOW + timedelta(seconds=1)))
    assert calls == [(32000, 12)]
    assert result.charging is False
    assert result.power_kw == 0.05


@pytest.mark.parametrize("value,unit,reported,charging,expected", [
    ("50", "W", NOW, None, False),
    ("0.05", "kW", NOW, None, False),
    ("51", "W", NOW, None, True),
    ("0", "W", NOW, True, None),
    ("100", "W", NOW, False, None),
    ("-1", "W", NOW, None, None),
    ("nan", "W", NOW, None, None),
    ("inf", "kW", NOW, None, None),
    ("unknown", "W", NOW, None, None),
    ("0", None, NOW, None, None),
    ("0", "MW", NOW, None, None),
    ("0", "W", None, None, None),
    ("0", "W", NOW + timedelta(seconds=1), None, None),
    ("0", "W", NOW - timedelta(seconds=91), None, None),
    ("0", "W", NOW - timedelta(seconds=90), None, False),
])
def test_strict_generic_stop_validation(value, unit, reported, charging, expected) -> None:
    from types import SimpleNamespace

    state = SimpleNamespace(state=value, attributes={"unit_of_measurement": unit},
                            last_reported=reported)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: state))
    result = module.generic_stop_observation_from_hass(
        hass, binding_id="generic_ev", params={"charger_power_entity": "sensor.ev"},
        stop_at=NOW - timedelta(seconds=100), now=NOW, charging=charging,
    )
    assert result.charging is expected
    if expected is False:
        assert result.evidence == "observed_low_power"


@pytest.mark.parametrize("raw_state,watts,expected", [
    (1, 0, False), (2, 50, False), (3, 0, False),
    (1, 51, True), (4, 0, False), (4, 51, True), (5, 0, True),
    (0, 0, None), (6, 0, None), (7, 0, None), (8, 0, None),
    (2, -1, None),
])
def test_strict_evac_stop_classification(raw_state, watts, expected) -> None:
    unsigned = watts & 0xffffffff
    regs = [raw_state, 0, 0, unsigned >> 16, unsigned & 0xffff, 0, 0, 0, 0, 0, 0, 0]

    async def read(_address, _count):
        return regs

    result = asyncio.run(module.evac_stop_observation_from_reader(
        binding_id="sigenergy_charger", stop_at=NOW, read_input_registers=read,
        clock=lambda: NOW + timedelta(seconds=1),
    ))
    assert result.charging is expected


@pytest.mark.parametrize("regs", [None, [], [2] * 11, [2] * 13,
                                   [2, 0, 0, float('nan')] + [0] * 8])
def test_strict_evac_stop_rejects_incomplete_or_invalid_reads(regs) -> None:
    async def read(_address, _count):
        return regs

    result = asyncio.run(module.evac_stop_observation_from_reader(
        binding_id="sigenergy_charger", stop_at=NOW, read_input_registers=read,
        clock=lambda: NOW + timedelta(seconds=1),
    ))
    assert result.charging is None


def test_strict_evac_stop_requires_a_post_stop_read_and_handles_failure() -> None:
    calls = []

    async def read(address, count):
        calls.append((address, count))
        raise OSError("unavailable")

    async def exercise():
        before = await module.evac_stop_observation_from_reader(
            binding_id="sigenergy_charger", stop_at=NOW, read_input_registers=read,
            clock=lambda: NOW,
        )
        assert before.charging is None
        assert calls == []
        failed = await module.evac_stop_observation_from_reader(
            binding_id="sigenergy_charger", stop_at=NOW, read_input_registers=read,
            clock=lambda: NOW + timedelta(seconds=1),
        )
        assert failed.charging is None
        assert calls == [(32000, 12)]

    asyncio.run(exercise())


def test_reconciliation_state_round_trips_through_private_binding_record() -> None:
    class Entry:
        entry_id = "entry-1"

    class Store:
        def __init__(self) -> None:
            self._data = {}
            self.saved = 0

        async def async_save(self) -> None:
            self.saved += 1

    class Hass:
        def __init__(self, store: Store) -> None:
            self.data = {"power_sync": {"entry-1": {"automation_store": store}}}

    store = Store()
    hass = Hass(store)
    expected = module.ReconciliationState(
        origin="external",
        physical_active=True,
        active_profile_id="shared_ev_profile_a",
        stop_outcome={"status": "pending"},
        observed_session_token="session-1",
    )

    persist = getattr(module, "persist_reconciliation_state", None)
    load = getattr(module, "load_reconciliation_state", None)
    assert persist is not None
    assert load is not None
    asyncio.run(persist(hass, Entry(), "garage", expected))

    assert store.saved == 1
    assert store._data["_shared_loadpoint_reconciliation_state"] == {
        "binding_id": "garage",
        "origin": "external",
        "physical_active": True,
        "active_profile_id": "shared_ev_profile_a",
        "stop_outcome": {"status": "pending"},
        "observed_session_token": "session-1",
    }
    assert load(hass, Entry(), "garage") == expected


def test_fresh_evac_charging_read_is_physically_active() -> None:
    class EvacState:
        charger_type = "evac"
        is_connected = True
        is_charging = True
        power_kw = 7.2

    async def read_state():
        return EvacState()

    reconcile = getattr(module, "reconcile_evac_session_from_reader", None)
    assert reconcile is not None

    state = asyncio.run(
        reconcile(
            object(),
            object(),
            "shared-garage-loadpoint",
            read_state=read_state,
            now=NOW,
            get_last_commands=lambda hass, entry: {},
        )
    )

    assert state.physical_active is True
    assert state.origin == "external"


def test_fresh_evac_idle_read_is_physically_inactive() -> None:
    class EvacState:
        charger_type = "evac"
        is_connected = True
        is_charging = False
        power_kw = None

    async def read_state():
        return EvacState()

    state = asyncio.run(
        module.reconcile_evac_session_from_reader(
            object(),
            object(),
            "shared-garage-loadpoint",
            read_state=read_state,
            now=NOW,
            get_last_commands=lambda hass, entry: {},
        )
    )

    assert state.physical_active is False
    assert state.origin == "unknown"


@pytest.mark.parametrize("read_fails", [False, True])
def test_failed_or_unknown_evac_read_is_indeterminate(read_fails: bool) -> None:
    async def read_state():
        if read_fails:
            raise RuntimeError("Modbus unavailable")
        return None

    state = asyncio.run(
        module.reconcile_evac_session_from_reader(
            object(),
            object(),
            "shared-garage-loadpoint",
            read_state=read_state,
            now=NOW,
            get_last_commands=lambda hass, entry: {},
        )
    )

    assert state.physical_active is None
    assert state.origin == "unknown"


@pytest.mark.parametrize(
    ("command", "expected_origin"),
    [
        (
            {"at": NOW.isoformat(), "source": "powersync", "success": True},
            "powersync",
        ),
        ({"at": NOW.isoformat(), "source": "external", "success": True}, "external"),
    ],
)
def test_fresh_evac_charging_uses_canonical_command_ledger_origin(
    command: dict[str, object],
    expected_origin: str,
) -> None:
    class EvacState:
        charger_type = "evac"
        is_connected = True
        is_charging = True
        power_kw = 7.2

    async def read_state():
        return EvacState()

    state = asyncio.run(
        module.reconcile_evac_session_from_reader(
            object(),
            object(),
            "shared-garage-loadpoint",
            read_state=read_state,
            now=NOW,
            get_last_commands=lambda hass, entry: {"shared-garage-loadpoint": command},
        )
    )

    assert state.physical_active is True
    assert state.origin == expected_origin


def test_fresh_positive_generic_power_without_powersync_command_is_external() -> None:
    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=7.2,
        observed_at=NOW,
        now=NOW,
    )

    state = module.reconcile_shared_external_session(observation)

    assert state.physical_active is True
    assert state.origin == "external"


def test_fresh_positive_generic_power_with_powersync_command_is_powersync() -> None:
    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=7.2,
        observed_at=NOW,
        now=NOW,
    )

    state = module.reconcile_shared_external_session(
        observation,
        powersync_command_observed=True,
    )

    assert state.physical_active is True
    assert state.origin == "powersync"


def test_mark_requested_stop_pending_waits_for_fresh_readback() -> None:
    state = module.ReconciliationState(origin="powersync", physical_active=True)

    mark_pending = getattr(module, "mark_stop_pending", None)
    assert mark_pending is not None
    mark_pending(state)

    assert state.stop_outcome == {"status": "pending"}

    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=7.2,
        observed_at=NOW,
        now=NOW,
    )
    reconciled = module.reconcile_shared_external_session(observation, previous=state)

    assert reconciled.stop_outcome == {"status": "pending"}
    assert reconciled.origin == "settling"


def test_fresh_inactive_readback_confirms_a_failed_stop_request() -> None:
    state = module.ReconciliationState(origin="powersync", physical_active=True)

    mark_failed = getattr(module, "mark_stop_failed", None)
    assert mark_failed is not None
    mark_failed(state)
    assert state.stop_outcome == {"status": "failed"}

    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=0.0,
        observed_at=NOW,
        now=NOW,
    )
    reconciled = module.reconcile_shared_external_session(observation, previous=state)

    assert reconciled.stop_outcome == {"status": "confirmed"}
    assert reconciled.physical_active is False


def test_stale_readback_makes_a_failed_stop_request_indeterminate() -> None:
    state = module.ReconciliationState(origin="powersync", physical_active=True)
    module.mark_stop_failed(state)

    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=7.2,
        observed_at=NOW - timedelta(seconds=91),
        now=NOW,
    )
    reconciled = module.reconcile_shared_external_session(observation, previous=state)

    assert reconciled.stop_outcome == {"status": "indeterminate"}
    assert reconciled.physical_active is None
    assert reconciled.origin == "unknown"


def test_fresh_inactive_readback_confirms_an_indeterminate_stop_request() -> None:
    state = module.ReconciliationState(
        origin="unknown",
        physical_active=None,
        stop_outcome={"status": "indeterminate"},
    )
    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=0.0,
        observed_at=NOW,
        now=NOW,
    )

    reconciled = module.reconcile_shared_external_session(observation, previous=state)

    assert reconciled.stop_outcome == {"status": "confirmed"}
    assert reconciled.physical_active is False


@pytest.mark.parametrize(
    ("power_kw", "observed_at"),
    [
        (7.2, NOW - timedelta(seconds=91)),
        (None, NOW),
    ],
)
def test_stale_or_missing_power_makes_pending_stop_indeterminate(
    power_kw: float | None,
    observed_at: datetime,
) -> None:
    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=power_kw,
        observed_at=observed_at,
        now=NOW,
    )
    previous = module.ReconciliationState(
        origin="powersync",
        physical_active=True,
        stop_outcome={"status": "pending"},
    )

    state = module.reconcile_shared_external_session(observation, previous=previous)

    assert state.physical_active is None
    assert state.origin == "unknown"
    assert state.stop_outcome == {"status": "indeterminate"}


def test_fresh_zero_power_confirms_pending_stop() -> None:
    observation = module.generic_power_observation(
        binding_id="garage",
        power_kw=0.0,
        observed_at=NOW,
        now=NOW,
    )
    previous = module.ReconciliationState(
        origin="powersync",
        physical_active=True,
        stop_outcome={"status": "pending"},
    )

    state = module.reconcile_shared_external_session(observation, previous=previous)

    assert state.physical_active is False
    assert state.stop_outcome == {"status": "confirmed"}


def test_managed_handoff_stops_then_waits_for_fresh_idle_before_finalizing() -> None:
    handoff = getattr(module, "stop_and_confirm_shared_handoff", None)
    assert handoff is not None
    state = module.ReconciliationState(
        origin="powersync",
        physical_active=True,
        active_profile_id="shared_ev_profile_a",
    )
    observations = iter(
        [
            module.generic_power_observation(
                binding_id="garage", power_kw=7.2, observed_at=NOW, now=NOW
            ),
            module.generic_power_observation(
                binding_id="garage", power_kw=0.0, observed_at=NOW, now=NOW
            ),
        ]
    )
    events = []

    async def stop() -> bool:
        events.append("stop")
        return True

    async def observe():
        events.append("observe")
        return next(observations)

    async def persist(updated):
        events.append(("persist", updated.stop_outcome["status"]))

    async def sleep(_seconds):
        events.append("sleep")

    async def finalize():
        events.append("finalize")

    assert asyncio.run(
        handoff(
            state,
            active_profile_id="shared_ev_profile_a",
            stop=stop,
            observe=observe,
            persist=persist,
            finalize=finalize,
            max_polls=2,
            poll_seconds=0,
            sleep=sleep,
        )
    )
    assert events == [
        ("persist", "pending"),
        "stop",
        "observe",
        ("persist", "pending"),
        "sleep",
        "observe",
        ("persist", "confirmed"),
        "finalize",
    ]
    assert state.stop_outcome == {"status": "confirmed"}


def test_managed_handoff_never_finalizes_after_failed_stop_or_unknown_readback() -> None:
    handoff = getattr(module, "stop_and_confirm_shared_handoff", None)
    assert handoff is not None

    async def exercise(stop_result, observation):
        state = module.ReconciliationState(physical_active=True)
        finalized = []

        async def stop():
            return stop_result

        async def observe():
            return observation

        async def persist(_state):
            return None

        async def finalize():
            finalized.append(True)

        result = await handoff(
            state,
            active_profile_id="shared_ev_profile_a",
            stop=stop,
            observe=observe,
            persist=persist,
            finalize=finalize,
            max_polls=1,
            poll_seconds=0,
            sleep=lambda _seconds: None,
        )
        return result, state, finalized

    failed_stop = asyncio.run(exercise(False, None))
    unknown = asyncio.run(
        exercise(
            True,
            module.generic_power_observation(
                binding_id="garage", power_kw=None, observed_at=NOW, now=NOW
            ),
        )
    )
    timed_out = asyncio.run(
        exercise(
            True,
            module.generic_power_observation(
                binding_id="garage", power_kw=7.2, observed_at=NOW, now=NOW
            ),
        )
    )

    assert failed_stop[0] is False
    assert failed_stop[1].stop_outcome == {"status": "failed"}
    assert failed_stop[2] == []
    assert unknown[0] is False
    assert unknown[1].stop_outcome == {"status": "indeterminate"}
    assert unknown[2] == []
    assert timed_out[0] is False
    assert timed_out[1].stop_outcome == {"status": "timed_out"}
    assert timed_out[2] == []


def test_generic_hass_observation_uses_fresh_power_entity() -> None:
    class State:
        state = "7200"
        last_updated = NOW
        attributes = {"unit_of_measurement": "W"}

    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return State() if entity_id == "sensor.charger_power" else None

    observe = getattr(module, "generic_observation_from_hass", None)
    assert observe is not None
    observation = observe(
        Hass(),
        binding_id="garage",
        params={"charger_power_entity": "sensor.charger_power"},
        now=NOW,
    )

    assert observation.evidence == "fresh_power"
    assert observation.power_kw == 7.2
    assert observation.charging is True


def test_fresh_generic_power_with_recent_successful_canonical_command_is_powersync() -> None:
    class State:
        state = "7200"
        last_updated = NOW
        attributes = {"unit_of_measurement": "W"}

    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return State() if entity_id == "sensor.charger_power" else None

    class Entry:
        entry_id = "entry-1"

    reconcile = getattr(module, "reconcile_generic_session_from_hass", None)
    assert reconcile is not None
    state = reconcile(
        Hass(),
        Entry(),
        "shared-garage-loadpoint",
        {"charger_power_entity": "sensor.charger_power"},
        now=NOW,
        get_last_commands=lambda hass, entry: {
            "shared-garage-loadpoint": {
                "at": (NOW - timedelta(seconds=1)).isoformat(),
                "source": "powersync",
                "success": True,
            }
        },
    )

    assert state.physical_active is True
    assert state.origin == "powersync"


def test_fresh_generic_power_without_canonical_powersync_command_is_external() -> None:
    class State:
        state = "7.2"
        last_updated = NOW
        attributes = {"unit_of_measurement": "kW"}

    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return State() if entity_id == "sensor.charger_power" else None

    class Entry:
        entry_id = "entry-1"

    state = module.reconcile_generic_session_from_hass(
        Hass(),
        Entry(),
        "shared-garage-loadpoint",
        {"charger_power_entity": "sensor.charger_power"},
        now=NOW,
        get_last_commands=lambda hass, entry: {
            "logical-profile-a": {
                "at": NOW.isoformat(),
                "source": "powersync",
                "success": True,
            }
        },
    )

    assert state.physical_active is True
    assert state.origin == "external"


def test_fresh_generic_power_with_stale_canonical_command_is_external() -> None:
    class State:
        state = "7.2"
        last_updated = NOW
        attributes = {"unit_of_measurement": "kW"}

    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return State() if entity_id == "sensor.charger_power" else None

    class Entry:
        entry_id = "entry-1"

    state = module.reconcile_generic_session_from_hass(
        Hass(),
        Entry(),
        "shared-garage-loadpoint",
        {"charger_power_entity": "sensor.charger_power"},
        now=NOW,
        get_last_commands=lambda hass, entry: {
            "shared-garage-loadpoint": {
                "at": (NOW - timedelta(seconds=91)).isoformat(),
                "source": "powersync",
                "success": True,
            }
        },
    )

    assert state.physical_active is True
    assert state.origin == "external"


def test_stale_generic_power_remains_unknown_despite_recent_command() -> None:
    class State:
        state = "7.2"
        last_updated = NOW - timedelta(seconds=91)
        attributes = {"unit_of_measurement": "kW"}

    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return State() if entity_id == "sensor.charger_power" else None

    class Entry:
        entry_id = "entry-1"

    state = module.reconcile_generic_session_from_hass(
        Hass(),
        Entry(),
        "shared-garage-loadpoint",
        {"charger_power_entity": "sensor.charger_power"},
        now=NOW,
        get_last_commands=lambda hass, entry: {
            "shared-garage-loadpoint": {
                "at": NOW.isoformat(),
                "source": "powersync",
                "success": True,
            }
        },
    )

    assert state.physical_active is None
    assert state.origin == "unknown"


def test_missing_generic_power_remains_unknown_despite_recent_command() -> None:
    class Hass:
        class states:
            @staticmethod
            def get(entity_id):
                return None

    class Entry:
        entry_id = "entry-1"

    state = module.reconcile_generic_session_from_hass(
        Hass(),
        Entry(),
        "shared-garage-loadpoint",
        {"charger_power_entity": "sensor.charger_power"},
        now=NOW,
        get_last_commands=lambda hass, entry: {
            "shared-garage-loadpoint": {
                "at": NOW.isoformat(),
                "source": "powersync",
                "success": True,
            }
        },
    )

    assert state.physical_active is None
    assert state.origin == "unknown"


@pytest.mark.parametrize(
    ("binding_id", "active_profile_id", "selected_params", "cycle_context"),
    [
        (None, "shared_ev_profile_a", {"charger_type": "generic"}, None),
        ("unmapped", "shared_ev_profile_a", {"charger_type": "generic"}, None),
        ("generic_ev", None, {"charger_type": "generic"}, None),
        ("generic_ev", "shared_ev_profile_a", None, None),
    ],
)
def test_end_of_cycle_invalid_selection_is_a_noop_without_invoking_callbacks(
    binding_id, active_profile_id, selected_params, cycle_context
) -> None:
    """The end-cycle caller supplies no lease callback without a selected binding."""
    callbacks = []

    async def ensure_external_ownership(_profile_id):
        callbacks.append("ownership")

    async def stop_and_confirm(**_kwargs):
        callbacks.append("stop")
        return True

    async def release_temporary_external_ownership(_lease_token):
        callbacks.append("release")

    result = asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id=binding_id,
            active_profile_id=active_profile_id,
            selected_params=selected_params,
            state=module.ReconciliationState(),
            cycle_context=cycle_context,
            now=NOW,
            external_control_policy="override",
            cycle_ledger={},
            get_lease=None,
            ensure_external_ownership=ensure_external_ownership,
            stop_and_confirm=stop_and_confirm,
            release_temporary_external_ownership=release_temporary_external_ownership,
        )
    )

    assert result is False
    assert callbacks == []


def test_end_of_cycle_yield_claims_only_an_unowned_external_shared_session() -> None:
    state = module.ReconciliationState(origin="external", physical_active=True)
    claimed = []
    stopped = []

    async def claim_external(profile_id):
        claimed.append(profile_id)

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    result = asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev",
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"},
            state=state,
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "external", "physical_active": True,
                "observed_at": NOW, "evidence": "fresh_power",
            },
            now=NOW,
            external_control_policy="yield",
            cycle_ledger={},
            get_lease=lambda: None,
            ensure_external_ownership=claim_external,
            stop_and_confirm=stop_and_confirm,
        )
    )

    assert result is False
    assert claimed == ["shared_ev_profile_a"]
    assert stopped == []


@pytest.mark.parametrize(
    ("binding_id", "charger_type", "evidence"),
    [
        ("generic_ev", "generic", "fresh_power"),
        ("sigenergy_charger", "sigenergy", "fresh_evac_state"),
    ],
)
@pytest.mark.parametrize("external_control_policy", ["yield", "override"])
def test_end_of_cycle_never_mutates_a_newer_external_profile_lease(
    binding_id: str,
    charger_type: str,
    evidence: str,
    external_control_policy: str,
) -> None:
    """A current observation cannot let an older selected profile affect B's lease."""
    claimed = []
    stopped = []

    async def claim_external(profile_id):
        claimed.append(profile_id)

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id=binding_id,
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": binding_id,
                "active_profile_id": "shared_ev_profile_a",
                "origin": "external",
                "physical_active": True,
                "observed_at": NOW,
                "evidence": evidence,
            },
            now=NOW,
            external_control_policy=external_control_policy,
            cycle_ledger={},
            get_lease=lambda: {
                "owner": "external",
                "active_profile_id": "shared_ev_profile_b",
            },
            ensure_external_ownership=claim_external,
            stop_and_confirm=stop_and_confirm,
        )
    )
    assert claimed == []
    assert stopped == []


def test_end_of_cycle_override_stops_once_only_without_an_allowed_cycle_decision() -> None:
    state = module.ReconciliationState(origin="external", physical_active=True)
    calls = []

    async def stop_and_confirm(**kwargs):
        calls.append(kwargs)
        return False

    result = asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="sigenergy_charger",
            active_profile_id="shared_ev_profile_b",
            selected_params={"charger_type": "sigenergy"},
            state=state,
            cycle_context={
                "binding_id": "sigenergy_charger", "active_profile_id": "shared_ev_profile_b",
                "origin": "external", "physical_active": True,
                "observed_at": NOW, "evidence": "fresh_evac_state",
            },
            now=NOW,
            external_control_policy="override",
            cycle_ledger={"sigenergy_charger": {"shared_ev_profile_b": {"allowed": False}}},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=stop_and_confirm,
        )
    )

    assert result is False
    assert calls == [{
        "binding_id": "sigenergy_charger",
        "active_profile_id": "shared_ev_profile_b",
        "selected_params": {"charger_type": "sigenergy"},
        "state": state,
    }]


@pytest.mark.parametrize(
    ("binding_id", "charger_type"),
    [("generic_ev", "generic"), ("sigenergy_charger", "sigenergy")],
)
def test_end_of_cycle_override_claims_unowned_fresh_external_session_before_guarded_stop(
    binding_id: str, charger_type: str
) -> None:
    """A fresh external session receives the guarded stop only after an external lease."""
    state = module.ReconciliationState(origin="external", physical_active=True)
    lease = None
    claimed = []
    stopped = []
    context = {
        "binding_id": binding_id,
        "active_profile_id": "shared_ev_profile_a",
        "origin": "external",
        "physical_active": True,
        "observed_at": NOW,
        "evidence": "fresh_power" if binding_id == "generic_ev" else "fresh_evac_state",
    }

    async def claim_external(profile_id):
        nonlocal lease
        claimed.append(profile_id)
        lease = {"owner": "external", "active_profile_id": profile_id}
        return True

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id=binding_id,
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            state=state,
            cycle_context=context,
            now=NOW,
            external_control_policy="override",
            cycle_ledger={},
            get_lease=lambda: lease,
            ensure_external_ownership=claim_external,
            stop_and_confirm=stop_and_confirm,
        )
    )

    assert claimed == ["shared_ev_profile_a"]
    assert len(stopped) == 1
    assert stopped[0]["binding_id"] == binding_id


def test_end_of_cycle_override_never_replaces_conflicting_powersync_lease() -> None:
    state = module.ReconciliationState(origin="external", physical_active=True)
    claimed = []
    stopped = []
    context = {
        "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
        "origin": "external", "physical_active": True, "observed_at": NOW,
        "evidence": "fresh_power",
    }

    async def claim_external(profile_id):
        claimed.append(profile_id)
        return True

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"}, state=state,
            cycle_context=context, now=NOW, external_control_policy="override",
            cycle_ledger={},
            get_lease=lambda: {"owner": "powersync", "active_profile_id": "other"},
            ensure_external_ownership=claim_external, stop_and_confirm=stop_and_confirm,
        )
    )
    assert claimed == []
    assert stopped == []


def test_end_of_cycle_does_not_authorize_persisted_external_state_without_current_context() -> None:
    stopped = []

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context=None, now=NOW, external_control_policy="override", cycle_ledger={},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None, stop_and_confirm=stop_and_confirm,
        )
    )
    assert stopped == []


def test_end_of_cycle_does_not_stop_after_selector_changes_from_reconciled_context() -> None:
    stopped = []

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_b",
            selected_params={"charger_type": "generic"},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "external", "physical_active": True, "observed_at": NOW,
                "evidence": "fresh_power",
            },
            now=NOW, external_control_policy="override", cycle_ledger={},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None, stop_and_confirm=stop_and_confirm,
        )
    )
    assert stopped == []


@pytest.mark.parametrize(
    ("binding_id", "charger_type", "evidence"),
    [
        ("generic_ev", "generic", "fresh_power"),
        ("sigenergy_charger", "sigenergy", "fresh_evac_state"),
    ],
)
@pytest.mark.parametrize('outage,mode,adoptions', [(False, 'solar_surplus', 1),
                                                 (True, 'solar_surplus', 1), (True, 'scheduled', 0)])
def test_end_of_cycle_adopts_only_selected_allowed_solar_external_session(
    binding_id: str, charger_type: str, evidence: str, outage: bool, mode: str, adoptions: int,
) -> None:
    """Solar may adopt the fresh selected physical session without a stop."""
    adopted = []
    stopped = []
    lease = None

    async def adopt(**kwargs):
        adopted.append(kwargs)
        return True

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id=binding_id,
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": binding_id,
                "active_profile_id": "shared_ev_profile_a",
                "origin": "external",
                "physical_active": True,
                "observed_at": NOW,
                "evidence": evidence,
            },
            now=NOW,
            external_control_policy="override",
            cycle_ledger={
                binding_id: {
                    "shared_ev_profile_a": {
                        "allowed": True,
                        "responsible_mode": mode,
                    }
                }
            },
            get_lease=lambda: lease,
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=stop_and_confirm,
            adopt_solar_session=adopt,
            adopt_scheduled_session=adopt,
            hold_non_solar_policy=lambda: outage,
        )
    )

    assert len(adopted) == adoptions
    if adopted:
        assert adopted[0]["binding_id"] == binding_id
        assert adopted[0]["active_profile_id"] == "shared_ev_profile_a"
    assert stopped == []


def test_end_of_cycle_allowed_solar_adoption_decline_never_stops_same_cycle() -> None:
    adopted = []
    stopped = []

    async def adopt(**_kwargs):
        adopted.append(True)
        return False

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev",
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "external", "physical_active": True,
                "observed_at": NOW, "evidence": "fresh_power",
            },
            now=NOW, external_control_policy="override",
            cycle_ledger={"generic_ev": {"shared_ev_profile_a": {
                "allowed": True, "responsible_mode": "solar_surplus",
            }}},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=stop_and_confirm,
            adopt_solar_session=adopt,
        )
    )
    assert adopted == [True]
    assert stopped == []


@pytest.mark.parametrize(
    ("binding_id", "charger_type", "evidence"),
    [
        ("generic_ev", "generic", "fresh_power"),
        ("sigenergy_charger", "sigenergy", "fresh_evac_state"),
    ],
)
def test_end_of_cycle_adopts_only_selected_allowed_scheduled_external_session(
    binding_id: str, charger_type: str, evidence: str
) -> None:
    """Scheduled admission adopts instead of starting or stopping the session."""
    adopted = []
    stopped = []

    async def adopt(**kwargs):
        adopted.append(kwargs)
        return True

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id=binding_id,
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": charger_type},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": binding_id,
                "active_profile_id": "shared_ev_profile_a",
                "origin": "external",
                "physical_active": True,
                "observed_at": NOW,
                "evidence": evidence,
            },
            now=NOW,
            external_control_policy="override",
            cycle_ledger={binding_id: {"shared_ev_profile_a": {
                "allowed": True,
                "responsible_mode": "scheduled",
            }}},
            get_lease=lambda: None,
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=stop_and_confirm,
            adopt_scheduled_session=adopt,
        )
    )

    assert len(adopted) == 1
    assert adopted[0]["binding_id"] == binding_id
    assert adopted[0]["active_profile_id"] == "shared_ev_profile_a"
    assert stopped == []


@pytest.mark.parametrize(
    ("binding_id", "charger_type", "evidence"),
    [("generic_ev", "generic", "fresh_power"), ("sigenergy_charger", "sigenergy", "fresh_evac_state")],
)
def test_end_of_cycle_adopts_only_selected_allowed_smart_schedule_external_session(
    binding_id: str, charger_type: str, evidence: str
) -> None:
    """Smart Schedule admission adopts rather than commanding the session."""
    adopted = []
    stopped = []

    async def adopt(**kwargs):
        adopted.append(kwargs)
        return True

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(module.resolve_end_of_cycle_external_shared_session(
        binding_id=binding_id, active_profile_id="shared_ev_profile_a",
        selected_params={"charger_type": charger_type},
        state=module.ReconciliationState(origin="external", physical_active=True),
        cycle_context={"binding_id": binding_id, "active_profile_id": "shared_ev_profile_a", "origin": "external", "physical_active": True, "observed_at": NOW, "evidence": evidence},
        now=NOW, external_control_policy="override",
        cycle_ledger={binding_id: {"shared_ev_profile_a": {"allowed": True, "responsible_mode": "smart_schedule"}}},
        get_lease=lambda: None, ensure_external_ownership=lambda _profile: None,
        stop_and_confirm=stop_and_confirm, adopt_smart_schedule_session=adopt,
    ))

    assert len(adopted) == 1
    assert adopted[0]["binding_id"] == binding_id
    assert adopted[0]["active_profile_id"] == "shared_ev_profile_a"
    assert stopped == []


@pytest.mark.parametrize(
    ("binding_id", "charger_type", "evidence"),
    [("generic_ev", "generic", "fresh_power"), ("sigenergy_charger", "sigenergy", "fresh_evac_state")],
)
def test_end_of_cycle_adopts_only_selected_allowed_price_level_external_session(
    binding_id: str, charger_type: str, evidence: str
) -> None:
    """Price-Level admission adopts a fresh selected session without a stop."""
    adopted = []
    stopped = []

    async def adopt(**kwargs):
        adopted.append(kwargs)
        return True

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert not asyncio.run(module.resolve_end_of_cycle_external_shared_session(
        binding_id=binding_id, active_profile_id="shared_ev_profile_a",
        selected_params={"charger_type": charger_type},
        state=module.ReconciliationState(origin="external", physical_active=True),
        cycle_context={"binding_id": binding_id, "active_profile_id": "shared_ev_profile_a", "origin": "external", "physical_active": True, "observed_at": NOW, "evidence": evidence},
        now=NOW, external_control_policy="override",
        cycle_ledger={binding_id: {"shared_ev_profile_a": {"allowed": True, "responsible_mode": "price_level"}}},
        get_lease=lambda: None, ensure_external_ownership=lambda _profile: None,
        stop_and_confirm=stop_and_confirm, adopt_price_level_session=adopt,
    ))

    assert len(adopted) == 1
    assert adopted[0]["binding_id"] == binding_id
    assert adopted[0]["active_profile_id"] == "shared_ev_profile_a"
    assert stopped == []


@pytest.mark.parametrize(
    "record",
    [
        {"allowed": False, "responsible_mode": "solar_surplus"},
        {"allowed": True, "responsible_mode": "scheduled"},
    ],
)
def test_end_of_cycle_nonadoptable_allowed_record_never_solar_adopts(record) -> None:
    adopted = []

    async def adopt(**_kwargs):
        adopted.append(True)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"},
            state=module.ReconciliationState(origin="external", physical_active=True),
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "external", "physical_active": True,
                "observed_at": NOW, "evidence": "fresh_power",
            },
            now=NOW, external_control_policy="override",
            cycle_ledger={"generic_ev": {"shared_ev_profile_a": record}},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=(
                (lambda **_kwargs: _false_async())
            ),
            adopt_solar_session=adopt,
        )
    )
    assert adopted == []


async def _false_async() -> bool:
    return False


def test_end_of_cycle_does_not_stop_when_allowed_or_already_resolved() -> None:
    stopped = []

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    for state, ledger in (
        (module.ReconciliationState(origin="external", physical_active=True), {"generic_ev": {"a": {"allowed": True}}}),
        (module.ReconciliationState(origin="settling", physical_active=True), {}),
        (module.ReconciliationState(origin="external", physical_active=True, stop_outcome={"status": "failed"}), {}),
    ):
        assert not asyncio.run(
            module.resolve_end_of_cycle_external_shared_session(
                binding_id="generic_ev", active_profile_id="a",
                selected_params={"charger_type": "generic"}, state=state,
                cycle_context={
                    "binding_id": "generic_ev", "active_profile_id": "a",
                    "origin": "external", "physical_active": True,
                    "observed_at": NOW, "evidence": "fresh_power",
                },
                now=NOW,
                external_control_policy="override", cycle_ledger=ledger,
                get_lease=lambda: None, ensure_external_ownership=lambda _profile: None,
                stop_and_confirm=stop_and_confirm,
            )
        )

    assert stopped == []


def test_cycle_reconciliation_clears_previous_context_before_attempting_a_new_read() -> None:
    source = MODULE_PATH.read_text()
    function = source[source.index("async def reconcile_selected_shared_loadpoint_cycle("):]

    assert "    clear_cycle_context()\n\n    from .shared_loadpoint import" in function


def test_confirmed_stop_rearms_for_a_later_fresh_external_session() -> None:
    """A confirmed stop fences A, but does not suppress a proven later session B."""
    state = module.ReconciliationState(
        origin="unknown",
        physical_active=False,
        stop_outcome={"status": "confirmed"},
        observed_session_token=NOW.isoformat(),
        observed_at=NOW,
    )
    observation = module.generic_power_observation(
        binding_id="generic_ev", power_kw=7.2, observed_at=NOW + timedelta(seconds=1),
        now=NOW + timedelta(seconds=1),
    )
    reconciled = module.reconcile_shared_external_session(observation, previous=state)
    stopped = []

    async def stop_and_confirm(**kwargs):
        stopped.append(kwargs)
        return True

    assert reconciled.stop_outcome is None
    assert reconciled.origin == "external"
    assert reconciled.observed_session_token == (NOW + timedelta(seconds=1)).isoformat()
    assert asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"}, state=reconciled,
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "external", "physical_active": True,
                "observed_at": NOW + timedelta(seconds=1), "evidence": "fresh_power",
            },
            now=NOW + timedelta(seconds=1), external_control_policy="override",
            cycle_ledger={}, get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None, stop_and_confirm=stop_and_confirm,
        )
    )
    assert len(stopped) == 1


@pytest.mark.parametrize("observation", [
    module.generic_power_observation(
        binding_id="generic_ev", power_kw=7.2, observed_at=NOW - timedelta(seconds=91), now=NOW,
    ),
    module.generic_power_observation(binding_id="generic_ev", power_kw=None, observed_at=NOW, now=NOW),
])
def test_stale_or_unknown_active_data_does_not_rearm_confirmed_stop(observation) -> None:
    state = module.ReconciliationState(
        stop_outcome={"status": "confirmed"}, observed_session_token=NOW.isoformat(), observed_at=NOW,
    )

    reconciled = module.reconcile_shared_external_session(observation, previous=state)

    assert reconciled.stop_outcome == {"status": "confirmed"}
    assert reconciled.observed_session_token == NOW.isoformat()


@pytest.mark.parametrize("status", ["pending", "failed", "indeterminate"])
def test_later_fresh_idle_releases_only_the_temporary_resolver_lease(status: str) -> None:
    state = module.ReconciliationState(
        stop_outcome={"status": status}, temporary_external_lease_token="resolver-lease-a",
    )
    idle = module.generic_power_observation(
        binding_id="generic_ev", power_kw=0.0, observed_at=NOW, now=NOW,
    )
    reconciled = module.reconcile_shared_external_session(idle, previous=state)
    released = []

    async def release_temporary_external_ownership(token):
        released.append(token)

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"}, state=reconciled,
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "unknown", "physical_active": False,
                "observed_at": NOW, "evidence": "fresh_power",
            },
            now=NOW, external_control_policy="override", cycle_ledger={},
            get_lease=lambda: {"owner": "external", "resolver_stop_lease_token": "resolver-lease-a"},
            ensure_external_ownership=lambda _profile: None,
            release_temporary_external_ownership=release_temporary_external_ownership,
            stop_and_confirm=lambda **_kwargs: None,
        )
    )
    assert released == ["resolver-lease-a"]
    assert reconciled.temporary_external_lease_token is None


@pytest.mark.parametrize("observation", [
    module.generic_power_observation(
        binding_id="generic_ev", power_kw=0.0, observed_at=NOW - timedelta(seconds=91), now=NOW,
    ),
    module.generic_power_observation(binding_id="generic_ev", power_kw=None, observed_at=NOW, now=NOW),
    module.generic_power_observation(binding_id="generic_ev", power_kw=7.2, observed_at=NOW, now=NOW),
])
def test_stale_unknown_or_active_observation_never_releases_temporary_resolver_lease(observation) -> None:
    state = module.ReconciliationState(
        stop_outcome={"status": "pending"}, temporary_external_lease_token="resolver-lease-a",
    )
    reconciled = module.reconcile_shared_external_session(observation, previous=state)
    released = []

    async def release_temporary_external_ownership(token):
        released.append(token)

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"}, state=reconciled,
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": reconciled.origin, "physical_active": reconciled.physical_active,
                "observed_at": NOW, "evidence": observation.evidence,
            },
            now=NOW, external_control_policy="override", cycle_ledger={},
            get_lease=lambda: {"owner": "powersync"}, ensure_external_ownership=lambda _profile: None,
            release_temporary_external_ownership=release_temporary_external_ownership,
            stop_and_confirm=lambda **_kwargs: None,
        )
    )
    assert released == []
    assert reconciled.temporary_external_lease_token == "resolver-lease-a"


def test_confirmed_stop_keeps_its_fresh_observation_boundary_across_persistence() -> None:
    class Entry:
        entry_id = "entry-1"

    class Store:
        _data = {}

        async def async_save(self) -> None:
            return None

    class Hass:
        data = {"power_sync": {"entry-1": {"automation_store": Store()}}}

    state = module.ReconciliationState(
        stop_outcome={"status": "confirmed"}, observed_session_token="session-a", observed_at=NOW,
    )
    hass = Hass()
    asyncio.run(module.persist_reconciliation_state(hass, Entry(), "generic_ev", state))

    loaded = module.load_reconciliation_state(hass, Entry(), "generic_ev")

    assert loaded.observed_at == NOW


@pytest.mark.parametrize("lease", [
    {"owner": "powersync"},
    {"owner": "external", "resolver_stop_lease_token": "resolver-lease-b"},
])
def test_fresh_idle_never_releases_a_conflicting_or_newer_lease(lease) -> None:
    state = module.ReconciliationState(
        stop_outcome={"status": "confirmed"}, temporary_external_lease_token="resolver-lease-a",
    )
    released = []

    async def release_temporary_external_ownership(token):
        released.append(token)

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev", active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"}, state=state,
            cycle_context={
                "binding_id": "generic_ev", "active_profile_id": "shared_ev_profile_a",
                "origin": "unknown", "physical_active": False,
                "observed_at": NOW, "evidence": "fresh_power",
            },
            now=NOW, external_control_policy="override", cycle_ledger={}, get_lease=lambda: lease,
            ensure_external_ownership=lambda _profile: None,
            release_temporary_external_ownership=release_temporary_external_ownership,
            stop_and_confirm=lambda **_kwargs: None,
        )
    )
    assert released == []
    assert state.temporary_external_lease_token == "resolver-lease-a"


def test_restart_with_persisted_external_activity_requires_a_fresh_cycle_observation() -> None:
    """Restarted runtime state cannot authorize a stop from yesterday's observation."""
    class Entry:
        entry_id = "entry-1"

    class Store:
        def __init__(self) -> None:
            self._data = {}

        async def async_save(self) -> None:
            return None

    class Hass:
        def __init__(self, store) -> None:
            self.data = {"power_sync": {"entry-1": {"automation_store": store}}}

    store = Store()
    before_restart = Hass(store)
    asyncio.run(
        module.persist_reconciliation_state(
            before_restart,
            Entry(),
            "generic_ev",
            module.ReconciliationState(
                origin="external",
                physical_active=True,
                active_profile_id="shared_ev_profile_a",
                observed_at=NOW,
            ),
        )
    )
    after_restart = Hass(store)
    recovered = module.load_reconciliation_state(after_restart, Entry(), "generic_ev")
    stopped = []

    async def stop_and_confirm(**_kwargs):
        stopped.append(True)
        return True

    assert not asyncio.run(
        module.resolve_end_of_cycle_external_shared_session(
            binding_id="generic_ev",
            active_profile_id="shared_ev_profile_a",
            selected_params={"charger_type": "generic"},
            state=recovered,
            cycle_context=None,
            now=NOW + timedelta(minutes=1),
            external_control_policy="override",
            cycle_ledger={},
            get_lease=lambda: {"owner": "external"},
            ensure_external_ownership=lambda _profile: None,
            stop_and_confirm=stop_and_confirm,
        )
    )
    assert stopped == []


def test_restart_with_persisted_stop_pending_needs_fresh_idle_readback() -> None:
    """Restart recovery retains pending instead of claiming the charger stopped."""
    class Entry:
        entry_id = "entry-1"

    class Store:
        def __init__(self) -> None:
            self._data = {}

        async def async_save(self) -> None:
            return None

    class Hass:
        def __init__(self, store) -> None:
            self.data = {"power_sync": {"entry-1": {"automation_store": store}}}

    store = Store()
    before_restart = Hass(store)
    asyncio.run(
        module.persist_reconciliation_state(
            before_restart,
            Entry(),
            "generic_ev",
            module.ReconciliationState(
                origin="settling",
                physical_active=True,
                stop_outcome={"status": "pending"},
                observed_at=NOW,
            ),
        )
    )
    recovered = module.load_reconciliation_state(Hass(store), Entry(), "generic_ev")

    assert recovered.stop_outcome == {"status": "pending"}
    assert recovered.physical_active is True
    assert module.reconcile_shared_external_session(
        module.generic_power_observation(
            binding_id="generic_ev",
            power_kw=0.0,
            observed_at=NOW + timedelta(seconds=1),
            now=NOW + timedelta(seconds=1),
        ),
        previous=recovered,
    ).stop_outcome == {"status": "confirmed"}
