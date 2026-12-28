"""Fresh physical observation and origin classification for one shared loadpoint."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any, Awaitable, Callable, Mapping

try:
    from ..const import DOMAIN
except ImportError:  # Lightweight behavior tests load this module by path.
    DOMAIN = "power_sync"


_LOGGER = logging.getLogger(__name__)
GENERIC_ACTIVE_POWER_EPSILON_KW = 0.05
DEFAULT_FRESHNESS_SECONDS = 90
DEFAULT_COMMAND_FRESHNESS_SECONDS = 90
_RECONCILIATION_STATE_STORAGE_KEY = "_shared_loadpoint_reconciliation_state"


@dataclass(frozen=True)
class SharedLoadpointObservation:
    """One physical observation; absent freshness is never treated as proof."""

    binding_id: str
    connected: bool | None
    charging: bool | None
    power_kw: float | None
    observed_at: datetime | None
    evidence: str

    @property
    def fresh_power(self) -> bool:
        return self.evidence == "fresh_power" and self.power_kw is not None

    @property
    def fresh(self) -> bool:
        """Return whether this is a successful current physical read."""
        return self.fresh_power or self.evidence == "fresh_evac_state"


@dataclass
class ReconciliationState:
    """Persistable physical session state, separate from policy ownership."""

    origin: str = "unknown"
    physical_active: bool | None = None
    active_profile_id: str | None = None
    stop_outcome: dict[str, Any] | None = None
    observed_session_token: str | None = None
    temporary_external_lease_token: str | None = None
    observed_at: datetime | None = None
    evidence: str | None = None


def mark_stop_pending(state: ReconciliationState) -> ReconciliationState:
    """Record that a stop was requested and needs fresh physical readback."""
    state.stop_outcome = {"status": "pending"}
    return state


def mark_stop_failed(state: ReconciliationState) -> ReconciliationState:
    """Record that issuing the requested stop failed before readback."""
    state.stop_outcome = {"status": "failed"}
    return state


async def stop_and_confirm_shared_handoff(
    state: ReconciliationState,
    *,
    active_profile_id: str,
    stop: Callable[[], Awaitable[bool]],
    observe: Callable[[], Awaitable[SharedLoadpointObservation | None]],
    persist: Callable[[ReconciliationState], Awaitable[None]],
    finalize: Callable[[], Awaitable[None]],
    max_polls: int = 3,
    poll_seconds: float = 1.0,
    sleep: Callable[[float], Awaitable[None]],
) -> bool:
    """Stop one managed physical session and finalize only after fresh idle proof.

    The callbacks deliberately keep this policy-free: callers retain their
    physical stop path and old runtime/session ownership until the reconciler
    has seen a fresh inactive observation.  A failed, unknown, or timed-out
    readback never invokes ``finalize``.
    """
    mark_stop_pending(state)
    state.active_profile_id = active_profile_id
    await persist(state)
    try:
        stopped = await stop()
    except Exception:
        stopped = False
    if not stopped:
        mark_stop_failed(state)
        await persist(state)
        return False

    try:
        attempts = max(1, int(max_polls))
    except (TypeError, ValueError):
        attempts = 3
    try:
        delay = max(0.0, float(poll_seconds))
    except (TypeError, ValueError):
        delay = 1.0

    for attempt in range(attempts):
        try:
            observation = await observe()
        except Exception:
            observation = None
        if observation is None:
            observation = SharedLoadpointObservation(
                binding_id="",
                connected=None,
                charging=None,
                power_kw=None,
                observed_at=None,
                evidence="failed_or_unknown_read",
            )
        reconcile_shared_external_session(
            observation,
            previous=state,
            active_profile_id=active_profile_id,
        )
        await persist(state)
        if state.stop_outcome == {"status": "confirmed"}:
            await finalize()
            return True
        if state.stop_outcome == {"status": "indeterminate"}:
            return False
        if attempt + 1 < attempts:
            await sleep(delay)

    state.stop_outcome = {"status": "timed_out"}
    await persist(state)
    return False


def _automation_store(hass: Any, config_entry: Any) -> Any | None:
    """Return this entry's storage without creating runtime or policy state."""
    entry = getattr(hass, "data", {}).get(DOMAIN, {}).get(config_entry.entry_id, {})
    return entry.get("automation_store") if isinstance(entry, Mapping) else None


async def persist_reconciliation_state(
    hass: Any,
    config_entry: Any,
    binding_id: str,
    state: ReconciliationState,
) -> None:
    """Persist one private physical-session record for this entry's binding."""
    store = _automation_store(hass, config_entry)
    data = getattr(store, "_data", None)
    if not isinstance(data, dict):
        return
    data[_RECONCILIATION_STATE_STORAGE_KEY] = {
        "binding_id": binding_id,
        "origin": state.origin,
        "physical_active": state.physical_active,
        "active_profile_id": state.active_profile_id,
        "stop_outcome": dict(state.stop_outcome) if state.stop_outcome is not None else None,
        "observed_session_token": state.observed_session_token,
    }
    if state.temporary_external_lease_token is not None:
        data[_RECONCILIATION_STATE_STORAGE_KEY]["temporary_external_lease_token"] = (
            state.temporary_external_lease_token
        )
    if state.observed_at is not None:
        data[_RECONCILIATION_STATE_STORAGE_KEY]["observed_at"] = state.observed_at.isoformat()
    save = getattr(store, "async_save", None)
    if save is None:
        return
    result = save()
    if hasattr(result, "__await__"):
        await result


def load_reconciliation_state(
    hass: Any,
    config_entry: Any,
    binding_id: str,
) -> ReconciliationState:
    """Load only the record for this binding; unrelated or malformed data is unknown."""
    store = _automation_store(hass, config_entry)
    data = getattr(store, "_data", None)
    record = data.get(_RECONCILIATION_STATE_STORAGE_KEY) if isinstance(data, Mapping) else None
    if not isinstance(record, Mapping) or record.get("binding_id") != binding_id:
        return ReconciliationState()
    origin = record.get("origin")
    if not isinstance(origin, str):
        origin = "unknown"
    observed_at = record.get("observed_at")
    if isinstance(observed_at, str):
        try:
            observed_at = _as_utc(datetime.fromisoformat(observed_at))
        except ValueError:
            observed_at = None
    elif not isinstance(observed_at, datetime):
        observed_at = None
    return ReconciliationState(
        origin=origin,
        physical_active=(
            record.get("physical_active")
            if isinstance(record.get("physical_active"), bool)
            else None
        ),
        active_profile_id=(
            record.get("active_profile_id")
            if isinstance(record.get("active_profile_id"), str)
            else None
        ),
        stop_outcome=(
            dict(record["stop_outcome"])
            if isinstance(record.get("stop_outcome"), Mapping)
            else None
        ),
        observed_session_token=(
            record.get("observed_session_token")
            if isinstance(record.get("observed_session_token"), str)
            else None
        ),
        temporary_external_lease_token=(
            record.get("temporary_external_lease_token")
            if isinstance(record.get("temporary_external_lease_token"), str)
            else None
        ),
        observed_at=observed_at,
    )


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _stop_observation(binding_id: str, charging: bool | None, power_kw: float | None,
                      observed_at: datetime | None, evidence: str) -> SharedLoadpointObservation:
    return SharedLoadpointObservation(binding_id, None, charging, power_kw, observed_at, evidence)


def _valid_post_command_time(observed: Any, dispatched_at: Any, now: Any) -> bool:
    """Require real HA/read timestamps strictly after dispatch and at most 90s old."""
    if not all(isinstance(value, datetime) and value.utcoffset() is not None
               for value in (observed, dispatched_at, now)):
        return False
    return dispatched_at < observed <= now and (now - observed).total_seconds() <= DEFAULT_FRESHNESS_SECONDS


def generic_stop_observation_from_hass(
    hass: Any, *, binding_id: str, params: Mapping[str, Any], stop_at: datetime,
    now: datetime | None = None, charging: bool | None = None,
) -> SharedLoadpointObservation:
    """Classify post-stop HA power; low draw is not contactor/disabled proof.

    The caller supplies the stop timestamp and optionally independent charging
    evidence. No update_entity service or device command is issued.
    """
    return _generic_post_dispatch_power(
        hass, binding_id, params, stop_at, now=now, charging=charging,
    )


def _generic_post_dispatch_power(
    hass: Any, binding_id: str, params: Mapping[str, Any], dispatched_at: datetime,
    *, now: datetime | None = None, charging: bool | None = None,
    start_feedback: bool = False,
) -> SharedLoadpointObservation:
    """Read numeric charger power reported after a command boundary."""
    current = now if now is not None else datetime.now(timezone.utc)
    entity_id = params.get("charger_power_entity")
    state = hass.states.get(entity_id) if isinstance(entity_id, str) and entity_id else None
    return _generic_post_dispatch_power_from_state(
        state, binding_id, dispatched_at, current, charging=charging, start_feedback=start_feedback,
    )


def _generic_post_dispatch_power_from_state(
    state: Any, binding_id: str, dispatched_at: datetime, current: datetime,
    *, charging: bool | None = None, start_feedback: bool = False,
) -> SharedLoadpointObservation:
    """Validate the exact HA State, including a transient report at ingress."""
    unknown = _stop_observation(binding_id, None, None, None, "unknown_stop_observation")
    if state is None:
        return unknown
    # Attribute-only updates do not establish a fresh power report.
    observed = getattr(state, "last_reported", None)
    if not _valid_post_command_time(observed, dispatched_at, current):
        return unknown
    attributes = getattr(state, "attributes", None)
    unit = attributes.get("unit_of_measurement") if isinstance(attributes, Mapping) else None
    unit = unit.strip().lower() if isinstance(unit, str) else ""
    if not start_feedback and unit not in ("w", "kw"):
        return unknown
    raw = getattr(state, "state", None)
    if isinstance(raw, bool):
        return unknown
    try:
        power = float(raw)
    except (TypeError, ValueError, OverflowError):
        return unknown
    if not math.isfinite(power) or power < 0:
        return unknown
    if unit in ("w", "watt", "watts"):
        power /= 1000
    elif start_feedback and not unit and power > 100:
        # Preserve Generic's unitless power convention for Start only.
        power /= 1000
    elif unit not in ("kw", "kilowatt", "kilowatts", ""):
        return unknown
    active = power > GENERIC_ACTIVE_POWER_EPSILON_KW
    if charging is not None and (not isinstance(charging, bool) or charging != active):
        return unknown
    return _stop_observation(binding_id, active, power, observed,
                             "observed_active_power" if active else "observed_low_power")


def generic_start_observation_from_hass(
    hass: Any, params: Mapping[str, Any], dispatched_at: datetime, *, now: datetime | None = None,
    contradicted_at: datetime | None = None,
) -> SharedLoadpointObservation:
    """Use measured post-Start power first; use charging status only without it."""
    current = now if now is not None else datetime.now(timezone.utc)
    power = _generic_post_dispatch_power(
        hass, "generic_ev", params, dispatched_at, now=current, start_feedback=True,
    )
    if power.power_kw is not None:
        if power.charging is False or contradicted_at is None or (
            power.observed_at is not None and power.observed_at > contradicted_at
        ):
            return power
    entity_id = str(params.get("charger_status_entity") or "").strip()
    status = hass.states.get(entity_id) if entity_id.startswith("sensor.") else None
    reported_at = getattr(status, "last_reported", None)
    if (str(getattr(status, "state", "") or "").strip().lower() == "charging"
            and isinstance(reported_at, datetime)
            and _valid_post_command_time(reported_at, dispatched_at, current)
            and (contradicted_at is None or reported_at > contradicted_at)):
        return SharedLoadpointObservation("generic_ev", None, True, None, reported_at, "managed_charging_status")
    return SharedLoadpointObservation("generic_ev", None, None, None, None, "unknown")


async def evac_stop_observation_from_reader(
    *, binding_id: str, stop_at: datetime,
    read_input_registers: Callable[[int, int], Awaitable[Any]],
    clock: Callable[[], datetime] | None = None,
) -> SharedLoadpointObservation:
    """Read raw EVAC input registers after a stop, without issuing any writes.

    The supplied reader must be the charger controller's direct input-register
    reader, not a cached normalized state. A successful read is not proof of
    when the charger itself measured power or that its contactor is open.
    """
    unknown = _stop_observation(binding_id, None, None, None, "unknown_stop_observation")
    clock = clock or (lambda: datetime.now(timezone.utc))
    started = clock()
    if not _valid_post_command_time(started, stop_at, started):
        return unknown
    try:
        regs = await read_input_registers(32000, 12)
        finished = clock()
    except Exception:
        return unknown
    if not _valid_post_command_time(started, stop_at, finished):
        return unknown
    if not isinstance(regs, (list, tuple)) or len(regs) != 12 or any(
        type(reg) is not int or not 0 <= reg <= 0xffff for reg in regs
    ):
        return unknown
    raw_state = regs[0]
    if raw_state not in (1, 2, 3, 4, 5):
        return unknown
    raw_power = (regs[3] << 16) | regs[4]
    if raw_power & 0x80000000:
        return unknown
    power = raw_power / 1000
    active = raw_state == 5 or power > GENERIC_ACTIVE_POWER_EPSILON_KW
    return _stop_observation(binding_id, active, power, finished,
                             "observed_evac_active" if active else "observed_evac_low_power")


def generic_power_observation(
    *,
    binding_id: str,
    power_kw: float | None,
    observed_at: datetime | None,
    charging: bool | None = None,
    connected: bool | None = None,
    now: datetime | None = None,
    freshness_seconds: int = DEFAULT_FRESHNESS_SECONDS,
) -> SharedLoadpointObservation:
    """Return a Generic-Charger observation without inventing stale power state."""
    current = _as_utc(now) or datetime.now(timezone.utc)
    observed = _as_utc(observed_at)
    fresh = (
        observed is not None
        and 0 <= (current - observed).total_seconds() <= freshness_seconds
        and power_kw is not None
    )
    if not fresh:
        return SharedLoadpointObservation(
            binding_id=binding_id,
            connected=connected,
            charging=None,
            power_kw=None,
            observed_at=observed,
            evidence="stale_or_missing_power",
        )
    assert power_kw is not None
    numeric_power = max(0.0, float(power_kw))
    physically_charging = numeric_power > GENERIC_ACTIVE_POWER_EPSILON_KW
    if charging is not None:
        physically_charging = physically_charging or charging
    return SharedLoadpointObservation(
        binding_id=binding_id,
        connected=connected,
        charging=physically_charging,
        power_kw=numeric_power,
        observed_at=observed,
        evidence="fresh_power",
    )


def generic_observation_from_hass(
    hass: Any,
    *,
    binding_id: str,
    params: dict[str, Any],
    now: datetime | None = None,
    freshness_seconds: int = DEFAULT_FRESHNESS_SECONDS,
) -> SharedLoadpointObservation:
    """Read only Generic-Charger power telemetry into the reconciler contract."""
    entity_id = str(params.get("charger_power_entity") or "").strip()
    state = hass.states.get(entity_id) if entity_id else None
    if state is None:
        return generic_power_observation(
            binding_id=binding_id,
            power_kw=None,
            observed_at=None,
            now=now,
            freshness_seconds=freshness_seconds,
        )
    try:
        power = float(getattr(state, "state", ""))
    except (TypeError, ValueError):
        power = None
    unit = str(getattr(state, "attributes", {}).get("unit_of_measurement") or "").lower()
    if power is not None and unit in ("w", "watt", "watts"):
        power /= 1000
    observed_at = (
        getattr(state, "last_reported", None)
        or getattr(state, "last_updated", None)
        or getattr(state, "last_changed", None)
    )
    return generic_power_observation(
        binding_id=binding_id,
        power_kw=power,
        observed_at=observed_at,
        now=now,
        freshness_seconds=freshness_seconds,
    )


def evac_observation_from_state(
    *,
    binding_id: str,
    state: Any | None,
    observed_at: datetime | None = None,
) -> SharedLoadpointObservation:
    """Map one just-read normalized EVAC state into the reconciler contract."""
    if state is None or str(getattr(state, "charger_type", "")).lower() != "evac":
        return SharedLoadpointObservation(
            binding_id=binding_id,
            connected=None,
            charging=None,
            power_kw=None,
            observed_at=None,
            evidence="failed_or_unknown_evac_read",
        )
    try:
        power_kw = getattr(state, "power_kw", None)
        numeric_power = max(0.0, float(power_kw)) if power_kw is not None else None
    except (TypeError, ValueError):
        numeric_power = None
    return SharedLoadpointObservation(
        binding_id=binding_id,
        connected=bool(getattr(state, "is_connected", False)),
        charging=bool(getattr(state, "is_charging", False)),
        power_kw=numeric_power,
        observed_at=_as_utc(observed_at),
        evidence="fresh_evac_state",
    )


def _recent_successful_powersync_command(
    commands: Mapping[str, Mapping[str, Any]],
    *,
    loadpoint_id: str,
    now: datetime,
    freshness_seconds: int,
) -> bool:
    """Return whether the canonical loadpoint has recent successful command evidence."""
    command = commands.get(loadpoint_id)
    if not isinstance(command, Mapping):
        return False
    command_at = command.get("at")
    if isinstance(command_at, str):
        try:
            command_at = datetime.fromisoformat(command_at)
        except ValueError:
            return False
    timestamp = _as_utc(command_at) if isinstance(command_at, datetime) else None
    if timestamp is None:
        return False
    current = _as_utc(now)
    assert current is not None
    age_seconds = (current - timestamp).total_seconds()
    return bool(
        command.get("source") == "powersync"
        and command.get("success")
        and 0 <= age_seconds <= freshness_seconds
    )


def reconcile_generic_session_from_hass(
    hass: Any,
    config_entry: Any,
    loadpoint_id: str,
    params: dict[str, Any],
    *,
    previous: ReconciliationState | None = None,
    active_profile_id: str | None = None,
    now: datetime | None = None,
    freshness_seconds: int = DEFAULT_FRESHNESS_SECONDS,
    command_freshness_seconds: int = DEFAULT_COMMAND_FRESHNESS_SECONDS,
    get_last_commands: Callable[[Any, Any], Mapping[str, Mapping[str, Any]]] | None = None,
    observation: SharedLoadpointObservation | None = None,
) -> ReconciliationState:
    """Reconcile Generic telemetry with the canonical PowerSync command ledger."""
    current = _as_utc(now) or datetime.now(timezone.utc)
    if observation is None:
        observation = generic_observation_from_hass(
            hass,
            binding_id=loadpoint_id,
            params=params,
            now=current,
            freshness_seconds=freshness_seconds,
        )
    if get_last_commands is None:
        from .ev_ownership import get_ev_last_commands

        get_last_commands = get_ev_last_commands
    powersync_command_observed = _recent_successful_powersync_command(
        get_last_commands(hass, config_entry),
        loadpoint_id=loadpoint_id,
        now=current,
        freshness_seconds=command_freshness_seconds,
    )
    return reconcile_shared_external_session(
        observation,
        previous=previous,
        powersync_command_observed=powersync_command_observed,
        active_profile_id=active_profile_id,
    )


async def reconcile_selected_shared_loadpoint_cycle(
    hass: Any,
    config_entry: Any,
    *,
    now: datetime | None = None,
    read_evac_state: Callable[[], Awaitable[Any | None]] | None = None,
) -> dict[str, Any] | None:
    """Reconcile the selected shared physical loadpoint and publish cycle context.

    This is observation-only: it neither changes ownership nor invokes charging
    policy.  A complete binding and one currently selected logical profile are
    required before any backend telemetry is read.
    """
    entry_data = getattr(hass, "data", {}).get(DOMAIN, {}).get(config_entry.entry_id)

    def clear_cycle_context() -> None:
        if isinstance(entry_data, dict):
            entry_data.pop("_shared_loadpoint_cycle_context", None)

    clear_cycle_context()

    from .shared_loadpoint import (
        canonical_shared_loadpoint_id,
        binding_for_entry,
        resolve_active_shared_profile,
    )

    if binding_for_entry(config_entry) is None:
        clear_cycle_context()
        return None
    active_profile_id = resolve_active_shared_profile(hass, config_entry)
    if active_profile_id is None:
        clear_cycle_context()
        try:
            observer = entry_data.get('decision_diagnostics') if isinstance(entry_data, dict) else None
            if observer is not None:
                observer.emit('ev', {'event': 'shared_observation', 'charging': None,
                                     'evidence': 'selector_unresolved', 'origin': 'unknown'})
        except Exception:
            pass
        return None
    loadpoint_id = canonical_shared_loadpoint_id(config_entry, active_profile_id)
    if loadpoint_id is None:
        clear_cycle_context()
        return None

    options = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    store = _automation_store(hass, config_entry)
    stored_configs = getattr(store, "_data", {}).get("vehicle_charging_configs", [])
    selected_params = next(
        (
            dict(candidate)
            for candidate in stored_configs
            if isinstance(candidate, Mapping)
            and str(candidate.get("vehicle_id") or "") == active_profile_id
        ),
        {},
    )
    if not selected_params.get("charger_power_entity"):
        selected_params["charger_power_entity"] = options.get(
            "generic_charger_power_entity"
        )
    manager = entry_data.get("session_manager") if isinstance(entry_data, dict) else None
    runtime = entry_data.get("dynamic_ev_state", {}).get(loadpoint_id) if isinstance(entry_data, dict) else None
    runtime_session = runtime.get("session_id") if runtime else None
    binding = binding_for_entry(config_entry)
    selector_entity = getattr(binding, "connected_vehicle_entity", None)
    selector = hass.states.get(selector_entity) if selector_entity else None
    selection_changed = getattr(selector, "last_changed", None)
    sessions = getattr(manager, "active_sessions", None)
    session = sessions.get(loadpoint_id) if isinstance(sessions, Mapping) else None
    session_id = getattr(session, "id", None)
    if not (isinstance(session_id, str) and session_id
            and getattr(session, "logical_vehicle_id", None) == active_profile_id
            and getattr(session, "loadpoint_id", None) == loadpoint_id):
        session_id = None

    from .shared_start_receipt import (
        capture_native_display_read, current_receipt, expired_start_for_stop, generic_pending_receipt,
        generic_receipt_observation, managed_display_evidence, native_read_config_matches, native_start_config_matches,
        observe as observe_start_dispatch, record_display_observation, start_evidence_in_window,
    )

    def managed_generic_observation(expected_receipt: dict | None, sample_now: datetime) -> SharedLoadpointObservation | None:
        """Read feedback for the exact managed session, not for Stop or external policy."""
        if (not expected_receipt or not expected_receipt.get("generic_config")
                or manager is None or not session_id or not runtime or runtime.get("pending_stop")
                or not (runtime.get("charging_started") or runtime.get("_shared_start_waiting") == id(expected_receipt))
                or expected_receipt.get("session_id") != session_id):
            return None
        from .actions import is_shared_stop_fenced
        from .shared_loadpoint import shared_physical_charger_fields

        if (entry_data.get("session_manager") is not manager
                or manager.active_sessions.get(loadpoint_id) is not session
                or current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id) is not expected_receipt
                or is_shared_stop_fenced(hass, config_entry, loadpoint_id)
                or expected_receipt["generic_config"] != shared_physical_charger_fields(config_entry)):
            return None
        return generic_receipt_observation(hass, expected_receipt, now=sample_now)

    expected = expected_native = generic_pending_start = generic_start_sample = None
    generic_managed_dispatch = generic_continuation = False
    trusted_active = False
    fresh_start_power = False
    start_observed_at = None
    evac_idle_power_confirmed = False
    evac_continuation = False
    waiting_native = False
    native_display_read = None
    same_native_observer: Callable[[], bool] | None = None
    if loadpoint_id == "generic_ev":
        current = now if now is not None else datetime.now(timezone.utc)
        cycle_observation = None
        if isinstance(entry_data, dict):
            dispatched = entry_data.get("_shared_start_receipts", {}).get(loadpoint_id)
            generic_managed_dispatch = bool(dispatched and dispatched.get("generic_config")
                                            and runtime and dispatched.get("runtime") is runtime
                                            and dispatched.get("session_id") == runtime_session)
            expected = current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id)
            generic_pending_start = generic_pending_receipt(entry_data, runtime)
            generic_start_sample = managed_generic_observation(expected, current)
        if generic_start_sample is not None:
            # Use the exact physical meter before and after promotion, even
            # at zero draw or when unknown. A retained per-profile meter
            # cannot establish either idle or active for this attempt.
            # Status-only feedback remains separate from the numeric read.
            generic_continuation = getattr(session, "pending", True) is False
            cycle_observation = generic_power_observation(
                binding_id=loadpoint_id, power_kw=generic_start_sample.power_kw,
                observed_at=generic_start_sample.observed_at if generic_start_sample.power_kw is not None else None,
                now=current,
            )
            start_observed_at = cycle_observation.observed_at
            fresh_start_power = cycle_observation.charging is True
        elif not generic_managed_dispatch and isinstance(current, datetime) and current.utcoffset() is not None:
            observation = generic_stop_observation_from_hass(
                hass, binding_id=loadpoint_id, params=selected_params,
                stop_at=current - timedelta(seconds=DEFAULT_FRESHNESS_SECONDS + 1), now=current,
            )
            # This strict reader only returns a numeric value for a valid
            # last_reported sample. Its evidence labels are stop-specific.
            start_observed_at = observation.observed_at if observation.power_kw is not None else None
            fresh_start_power = start_observed_at is not None and observation.charging is True
            try:
                session_start_text = getattr(session, "start_time", None)
                session_started = datetime.fromisoformat(session_start_text) if isinstance(session_start_text, str) else None
                if session_started is not None and session_started.utcoffset() is None:
                    session_started = None
            except (AttributeError, TypeError, ValueError):
                session_started = None
            trusted_active = (
                session_started is not None
                and observation.observed_at is not None
                and observation.observed_at >= session_started
                and observation.power_kw is not None and observation.power_kw > 0
            )
        if runtime and runtime.get("_idle_solar_monitor") and cycle_observation is None:
            cycle_observation = generic_observation_from_hass(
                hass, binding_id=loadpoint_id, params=selected_params, now=current,
            )
        state = reconcile_generic_session_from_hass(
            hass,
            config_entry,
            loadpoint_id,
            selected_params,
            previous=load_reconciliation_state(hass, config_entry, loadpoint_id),
            active_profile_id=active_profile_id,
            now=now,
            observation=cycle_observation,
        )
    elif loadpoint_id == "sigenergy_charger":
        waiting_native = bool(runtime and runtime.get("_shared_start_waiting") and getattr(session, "pending", False))
        expected_native = (current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id)
                           if isinstance(entry_data, dict) else None)

        def native_observation_lease() -> dict | None:
            if expected_native is None:
                return None
            from .actions import is_shared_stop_fenced
            from .ev_ownership import get_ev_ownership

            lease_id, lease = get_ev_ownership(hass, config_entry, loadpoint_id)
            return lease if lease_id == loadpoint_id and not is_shared_stop_fenced(hass, config_entry, loadpoint_id) else None

        native_lease = native_observation_lease()
        evac_continuation = bool(expected_native and expected_native.get("confirmed")
                                 and session_id and expected_native.get("session_id") == session_id
                                 and getattr(session, "pending", True) is False
                                 and native_start_config_matches(config_entry, expected_native))
        native_endpoint_matched_at_read = False

        def native_observation_still_current() -> bool:
            current_sessions = getattr(manager, "active_sessions", None)
            return (expected_native is not None and expected_native.get("session_id") == session_id
                    and current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id) is expected_native
                    and native_lease is not None and native_observation_lease() is native_lease
                    and entry_data.get("session_manager") is manager
                    and isinstance(current_sessions, Mapping) and current_sessions.get(loadpoint_id) is session
                    and native_endpoint_matched_at_read
                    and native_read_config_matches(hass, config_entry, expected_native))

        same_native_observer = native_observation_still_current
        if read_evac_state is None:
            state = ReconciliationState()
        else:
            async def read_evac_for_stop_observation() -> Any | None:
                nonlocal evac_idle_power_confirmed, trusted_active, fresh_start_power, start_observed_at, native_display_read
                nonlocal native_endpoint_matched_at_read
                display_scope = capture_native_display_read(hass, config_entry) if expected_native else None
                native_endpoint_matched_at_read = bool(display_scope and display_scope[0] and display_scope[0][3])
                started = datetime.now(timezone.utc)
                raw = await read_evac_state()
                if display_scope is not None:
                    native_display_read = (display_scope, raw)
                elapsed = (datetime.now(timezone.utc) - started).total_seconds()
                raw_state = getattr(raw, "raw_state", None)
                charging = getattr(raw, "is_charging", None)
                power = getattr(raw, "power_kw", None)
                if (str(getattr(raw, "charger_type", "")).lower() == "evac"
                        and type(raw_state) is int and raw_state in (1, 2, 3, 4, 5)
                        and type(charging) is bool and power is not None
                        and not isinstance(power, bool)
                        and 0 <= elapsed <= DEFAULT_FRESHNESS_SECONDS):
                    try:
                        numeric_power = float(power)
                        if math.isfinite(numeric_power) and numeric_power >= 0:
                            start_observed_at = started
                            fresh_start_power = charging and numeric_power > GENERIC_ACTIVE_POWER_EPSILON_KW
                            trusted_active = numeric_power > GENERIC_ACTIVE_POWER_EPSILON_KW or raw_state == 5
                    except (TypeError, ValueError, OverflowError):
                        pass
                if waiting_native or evac_continuation:
                    # The normalized EVAC Charging state can be true at zero
                    # watts. That proves neither activity nor confirmed idle.
                    if (start_observed_at is None
                            or (charging and not fresh_start_power)
                            or (expected_native is not None and not native_observation_still_current())
                            or (charging and waiting_native and (expected_native is None
                                or not start_evidence_in_window(expected_native, start_observed_at)))):
                        trusted_active = fresh_start_power = False
                        return None
                if (
                    str(getattr(raw, "charger_type", "")).lower() == "evac"
                    and getattr(raw, "is_charging", None) is False
                ):
                    try:
                        power_kw = float(getattr(raw, "power_kw"))
                        evac_idle_power_confirmed = 0 <= power_kw <= GENERIC_ACTIVE_POWER_EPSILON_KW
                    except (TypeError, ValueError):
                        pass
                return raw

            state = await reconcile_evac_session_from_reader(
                hass,
                config_entry,
                loadpoint_id,
                read_state=read_evac_for_stop_observation,
                previous=load_reconciliation_state(hass, config_entry, loadpoint_id),
                active_profile_id=active_profile_id,
                now=now,
            )
    else:
        return None

    if loadpoint_id == "sigenergy_charger" and runtime and evac_idle_power_confirmed:
        runtime.pop("_evac_solar_recovered", None)
    if runtime and (handover := runtime.get("_managed_shared_handover")):
        from .actions import _shared_stop_binding_snapshot, is_shared_stop_fenced
        from .ev_ownership import get_ev_ownership

        if state.physical_active is False and (
            evac_idle_power_confirmed or state.evidence == "fresh_power"
        ):
            runtime.pop("_managed_shared_handover", None)
        elif (state.origin == "external" and state.physical_active is True and session_id
                and (fresh_start_power if loadpoint_id == "sigenergy_charger" else state.evidence == "fresh_power")
                and selection_changed is not None and handover == (
                    session_id, _shared_stop_binding_snapshot(config_entry), selection_changed,
                ) and getattr(hass.states.get(selector_entity), "last_changed", None) == selection_changed
                and resolve_active_shared_profile(hass, config_entry) == active_profile_id
                and runtime.get("active") and runtime.get("active_profile_id") == active_profile_id
                and runtime.get("session_id") == session_id and runtime.get("charging_started")
                and entry_data.get("dynamic_ev_state", {}).get(loadpoint_id) is runtime
                and getattr(manager, "active_sessions", {}).get(loadpoint_id) is session
                and not getattr(session, "pending", True) and not is_shared_stop_fenced(hass, config_entry, loadpoint_id)):
            _, lease = get_ev_ownership(hass, config_entry, loadpoint_id)
            if (lease and lease.get("owner") == "powersync" and not lease.get("stop_settling")
                    and lease.get("session_id") == session_id and lease.get("active_profile_id") == active_profile_id
                    and lease.get("owner_mode") == runtime.get("params", {}).get("owner_mode")):
                state.origin = "powersync"
    if (loadpoint_id == "sigenergy_charger" and runtime and runtime.get("_evac_solar_recovered")
            and session_id and state.origin == "external" and fresh_start_power and state.physical_active):
        from .actions import is_shared_stop_fenced
        from .ev_ownership import get_ev_ownership

        _, lease = get_ev_ownership(hass, config_entry, loadpoint_id)
        if (isinstance(lease, Mapping) and lease.get("owner") == "powersync"
                and lease.get("owner_mode") == "solar_surplus" and not lease.get("stop_settling")
                and lease.get("active_profile_id") == active_profile_id
                and lease.get("session_id") == session_id == runtime.get("session_id")
                and runtime.get("active_profile_id") == active_profile_id
                and runtime.get("charging_started") and not runtime.get("paused")
                and entry_data.get("dynamic_ev_state", {}).get(loadpoint_id) is runtime
                and getattr(manager, "active_sessions", {}).get(loadpoint_id) is session
                and resolve_active_shared_profile(hass, config_entry) == active_profile_id
                and getattr(hass.states.get(selector_entity), "last_changed", None) == selection_changed
                and not is_shared_stop_fenced(hass, config_entry, loadpoint_id)):
            state.origin = "powersync"

    receipt = None
    status_observed_at = None
    waiting = runtime.get("_shared_start_waiting") if runtime is not None else None
    if isinstance(entry_data, dict):
        if waiting:
            trusted_active = False  # Only the exact post-dispatch receipt can promote a pending native Start.
        if loadpoint_id == "generic_ev":
            if generic_pending_start:
                # A new managed session needs the same post-dispatch proof at
                # promotion as at Start, not generic site-activity inference.
                trusted_active = False
                start_observed_at = None
                if generic_start_sample and generic_start_sample.charging is True and state.origin != "settling":
                    observed_at = generic_start_sample.observed_at
                    if start_evidence_in_window(expected, observed_at):
                        receipt = expected
                        start_observed_at = observed_at
            elif (generic_start_sample and generic_start_sample.evidence == "managed_charging_status"
                    and state.physical_active is not True):
                status_observed_at = generic_start_sample.observed_at
        if not generic_pending_start and (not generic_managed_dispatch or generic_continuation):
            receipt = observe_start_dispatch(
                hass, config_entry, entry_data, loadpoint_id, active_profile_id,
                at=status_observed_at or start_observed_at, now=datetime.now(timezone.utc),
                active=status_observed_at is not None or (fresh_start_power and state.physical_active is True),
                # Low draw clears the live observation, not the feedback
                # source for a still-owned, exact managed session.
                idle=(not (generic_continuation or evac_continuation) and status_observed_at is None and state.physical_active is False
                      and state.evidence in ("fresh_power", "fresh_evac_state")
                      and (loadpoint_id == "generic_ev" or evac_idle_power_confirmed)),
            )
        if (receipt and not generic_pending_start and status_observed_at is None
                and state.origin != "settling" and not (runtime and runtime.get("pending_stop"))):
            state.origin = "powersync"

    promote: Any = getattr(manager, "promote_pending_session", None)
    sessions = getattr(manager, "active_sessions", None)
    current_session = sessions.get(loadpoint_id) if isinstance(sessions, Mapping) else None
    managed_active = bool(receipt and receipt.get("session_id") == session_id
                          and (status_observed_at is not None or (state.origin != "settling"
                               and (generic_pending_start or state.origin == "powersync")))
                          and not (runtime and runtime.get("pending_stop")))

    def generic_start_still_current() -> bool:
        if not (generic_pending_start or status_observed_at is not None):
            return True
        latest = managed_generic_observation(receipt, datetime.now(timezone.utc))
        return latest is not None and latest == generic_start_sample

    if (not generic_continuation and (trusted_active or managed_active) and session_id and callable(promote)
            and not (runtime and runtime.get("_idle_solar_monitor") and not managed_active)
            and isinstance(entry_data, dict) and entry_data.get("session_manager") is manager
            and resolve_active_shared_profile(hass, config_entry) == active_profile_id
            and canonical_shared_loadpoint_id(config_entry, active_profile_id) == loadpoint_id
            and current_session is session
            and getattr(current_session, "id", None) == session_id
            and getattr(current_session, "logical_vehicle_id", None) == active_profile_id
            and getattr(current_session, "loadpoint_id", None) == loadpoint_id):
        await promote(
            loadpoint_id, active_profile_id, session_id,
            still_selected=lambda: (
                entry_data.get("session_manager") is manager
                and resolve_active_shared_profile(hass, config_entry) == active_profile_id
                and canonical_shared_loadpoint_id(config_entry, active_profile_id) == loadpoint_id
                and not (runtime and runtime.get("_idle_solar_monitor") and not managed_active)
                and (not managed_active or current_receipt(
                    hass, config_entry, entry_data, loadpoint_id, active_profile_id,
                ) is receipt)
                and generic_start_still_current()
                and (not waiting_native or (same_native_observer is not None and same_native_observer()))
            ),
        )

    if (waiting_native and managed_active and (
            getattr(session, "pending", True) or same_native_observer is None or not same_native_observer())):
        # Endpoint, selector or lease can change while awaiting the history lock.
        state.origin, state.physical_active, state.observed_at, state.evidence = "unknown", None, None, None
        receipt = None
        managed_active = False

    if status_observed_at is not None or (generic_pending_start and receipt is not None):
        if receipt and managed_active and generic_start_still_current() and getattr(session, "pending", True) is False:
            if generic_pending_start and generic_start_sample is not None:
                receipt["confirmed"] = True
                state.observed_at = start_observed_at
                state.evidence = "fresh_power" if generic_start_sample.power_kw is not None else "managed_charging_status"
            elif status_observed_at is not None:
                start_observed_at = state.observed_at = status_observed_at
                state.evidence = "managed_charging_status"
            state.origin = "powersync"
            state.physical_active = True
            state.active_profile_id = active_profile_id
        else:
            if generic_pending_start and receipt is not None and state.origin != "settling":
                # A report that lost exact identity or was superseded while
                # waiting for history cannot serve as fresh cycle authority.
                state.origin, state.physical_active, state.observed_at, state.evidence = "unknown", None, None, None
            receipt = None
            managed_active = False

    if (generic_pending_start and runtime is not None and getattr(session, "pending", False)
            and not runtime.get("pending_stop") and runtime.get("active")):
        from .ev_ownership import get_ev_ownership

        if (generic_pending_receipt(entry_data, runtime) is generic_pending_start
                and entry_data.get("dynamic_ev_state", {}).get(loadpoint_id) is runtime
                and get_ev_ownership(hass, config_entry, loadpoint_id)[1] is generic_pending_start["lease"]):
            waiting = runtime["_shared_start_waiting"] = id(generic_pending_start)
            runtime["charging_started"] = False
            if state.origin != "settling" and state.physical_active is True:
                state.origin, state.physical_active, state.observed_at, state.evidence = "unknown", None, None, None

    if runtime is not None and waiting and isinstance(entry_data, dict) and not runtime.get("pending_stop"):
        exact_receipt = current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id)
        if exact_receipt is not None and id(exact_receipt) == waiting and receipt is exact_receipt and managed_active:
            exact_receipt.update(confirmed=True, waiting_for_power=False)
            runtime.pop("_shared_start_waiting", None)
            runtime["charging_started"] = True
            from .actions import _optimized_recovery_rate_scope

            _optimized_recovery_rate_scope(hass, config_entry, loadpoint_id, runtime, runtime["params"])
        else:
            expired = expired_start_for_stop(
                hass, config_entry, entry_data, loadpoint_id, active_profile_id, datetime.now(timezone.utc),
            )
            if expired is not None and expired["runtime"] is runtime:
                # An interrupted selector episode cannot confirm Start. It
                # need not prevent stopping the exact attempt after A returns.
                from .actions import _action_stop_ev_charging_dynamic

                await _action_stop_ev_charging_dynamic(hass, config_entry, {
                    **runtime["params"], "vehicle_id": loadpoint_id, "_expected_state": runtime,
                    "_expected_shared_start_receipt": expired, "stop_reason": "Shared charger Start was not observed",
                })

    if (runtime is not None and isinstance(entry_data, dict)
            and entry_data.get("dynamic_ev_state", {}).get(loadpoint_id) is runtime
            and runtime.get("session_id") == runtime_session == session_id):
        selector_now = hass.states.get(selector_entity) if selector_entity else None
        if (session_id and (trusted_active or managed_active) and start_observed_at is not None
                and state.physical_active is True and not getattr(session, "pending", True)
                and binding_for_entry(config_entry) == binding
                and resolve_active_shared_profile(hass, config_entry) == active_profile_id
                and getattr(selector_now, "last_changed", None) == selection_changed):
            runtime["_shared_charging_observation"] = (session_id, start_observed_at, selection_changed)
        else:
            runtime.pop("_shared_charging_observation", None)

    if loadpoint_id == "generic_ev" and generic_start_sample is not None and (
        generic_continuation or managed_active
    ):
        record_display_observation(hass, config_entry, loadpoint_id, active_profile_id, expected,
                                   generic_start_sample.charging, generic_start_sample.observed_at)
    elif expected_native is not None:
        # This cycle has completed its read; a missing or contradictory
        # result replaces the previous display sample with unknown.
        expected_native.pop("display_observation", None)
        if native_display_read is not None and (evac_continuation or managed_active):
            evidence = managed_display_evidence(hass, config_entry, loadpoint_id, active_profile_id,
                                                native_read=native_display_read)
            if (state.physical_active, evidence) in ((True, "charging"), (False, "idle")):
                record_display_observation(hass, config_entry, loadpoint_id, active_profile_id, expected_native,
                                           state.physical_active, start_observed_at)

    if (receipt and receipt.get("notify") and not receipt.get("announced") and session_id
            and receipt.get("session_id") == session_id and getattr(session, "pending", True) is False
            and state.origin == "powersync" and isinstance(entry_data, dict)
            and not entry_data.get("_shared_stop_fences", {}).get(loadpoint_id)
            and entry_data.get("session_manager") is manager and manager.active_sessions.get(loadpoint_id) is session
            and current_receipt(hass, config_entry, entry_data, loadpoint_id, active_profile_id) is receipt):
        name = receipt["binding"].profile_name(active_profile_id)
        if name:
            from .actions import _send_expo_push

            receipt["announced"] = True  # Deduplicate before any await.
            receipt["runtime"]["_start_announced_session"] = session_id
            try:
                await _send_expo_push(hass, "EV Charging", f"{name} started", notification_type="ev_charge_started")
            except Exception:
                _LOGGER.debug("Could not send confirmed shared EV start notification", exc_info=True)

    await persist_reconciliation_state(hass, config_entry, loadpoint_id, state)
    # A fresh physical idle read may settle the latest recorded PowerSync stop
    # warning, even if selection has since moved from A to B. Keep this strictly
    # observational: do not call confirm_powersync_ev_stop (it releases leases)
    # or infer a stop from stale/unknown/charging telemetry.
    observed_time = _as_utc(state.observed_at) if isinstance(state.observed_at, datetime) else None
    # Pending shared stops are settled by the identity-bound lifecycle, not
    # by ordinary reconciliation: even valid idle telemetry must not dismiss
    # a warning belonging to a replaced owner or session.
    fences = entry_data.get("_shared_stop_fences", {}) if isinstance(entry_data, dict) else {}
    pending = fences.get(loadpoint_id) if isinstance(fences, Mapping) else None
    records = getattr(store, "_data", {}).get("_shared_pending_stops", {})
    stored = records.get(loadpoint_id) if isinstance(records, Mapping) else None
    no_pending_stop = pending is None and stored is None
    if (
        no_pending_stop
        and state.physical_active is False
        and state.evidence in ("fresh_power", "fresh_evac_state")
        and (loadpoint_id == "generic_ev" or evac_idle_power_confirmed)
        and observed_time is not None
        and 0 <= (datetime.now(timezone.utc) - observed_time).total_seconds() <= DEFAULT_FRESHNESS_SECONDS
    ):
        from .ev_ownership import get_ev_last_commands, _schedule_runtime_save
        from ..action_events import observe_ev_stop

        command = get_ev_last_commands(hass, config_entry).get(loadpoint_id)
        if isinstance(command, dict):
            was_settled = command.get("settled_at")
            observe_ev_stop(hass, config_entry, loadpoint_id, command,
                            observed_time, charging=False)
            if not was_settled and command.get("settled_at"):
                _schedule_runtime_save(hass, config_entry)
    context = {
        "binding_id": loadpoint_id,
        "active_profile_id": active_profile_id,
        "origin": state.origin,
        "physical_active": state.physical_active,
        "observed_at": state.observed_at,
        "evidence": state.evidence,
    }
    if state.physical_active is False or (runtime and runtime.get("_idle_solar_monitor")):
        context["selection_changed"] = selection_changed
    if runtime and runtime.get("_idle_solar_monitor"):
        context["measured_active"] = (
            fresh_start_power if loadpoint_id == "sigenergy_charger"
            else bool(cycle_observation and cycle_observation.fresh_power and cycle_observation.charging is True)
        )
    if isinstance(entry_data, dict):
        entry_data["_shared_loadpoint_cycle_context"] = context
        try:
            observer = entry_data.get('decision_diagnostics')
            if observer is not None:
                observed_at = _as_utc(state.observed_at)
                sampled_at = _as_utc(now or datetime.now(timezone.utc))
                age = (sampled_at - observed_at).total_seconds() if observed_at and sampled_at else None
                observer.emit('ev', {'event': 'shared_observation', 'profile': active_profile_id,
                                     'charging': state.physical_active, 'evidence': state.evidence,
                                     'origin': state.origin, 'observation_age_seconds': age})
        except Exception:
            pass
    return context


async def reconcile_evac_session_from_reader(
    hass: Any,
    config_entry: Any,
    loadpoint_id: str,
    *,
    read_state: Callable[[], Awaitable[Any | None]],
    previous: ReconciliationState | None = None,
    active_profile_id: str | None = None,
    now: datetime | None = None,
    command_freshness_seconds: int = DEFAULT_COMMAND_FRESHNESS_SECONDS,
    get_last_commands: Callable[[Any, Any], Mapping[str, Mapping[str, Any]]] | None = None,
) -> ReconciliationState:
    """Reconcile a freshly read Sigenergy EVAC state with the command ledger."""
    current = _as_utc(now) or datetime.now(timezone.utc)
    try:
        observation = evac_observation_from_state(
            binding_id=loadpoint_id,
            state=await read_state(),
            observed_at=current,
        )
    except Exception:
        observation = evac_observation_from_state(binding_id=loadpoint_id, state=None)
    if get_last_commands is None:
        from .ev_ownership import get_ev_last_commands

        get_last_commands = get_ev_last_commands
    powersync_command_observed = _recent_successful_powersync_command(
        get_last_commands(hass, config_entry),
        loadpoint_id=loadpoint_id,
        now=current,
        freshness_seconds=command_freshness_seconds,
    )
    return reconcile_shared_external_session(
        observation,
        previous=previous,
        powersync_command_observed=powersync_command_observed,
        active_profile_id=active_profile_id,
    )


def reconcile_shared_external_session(
    observation: SharedLoadpointObservation,
    *,
    previous: ReconciliationState | None = None,
    powersync_command_observed: bool = False,
    active_profile_id: str | None = None,
) -> ReconciliationState:
    """Classify one observed physical state without deciding a charging policy."""
    state = previous or ReconciliationState()
    previous_observed_at = state.observed_at
    state.observed_at = observation.observed_at
    state.evidence = observation.evidence
    if not observation.fresh:
        state.origin = "unknown"
        state.physical_active = None
        if state.stop_outcome and state.stop_outcome.get("status") in {"pending", "failed"}:
            state.stop_outcome = {"status": "indeterminate"}
        return state

    state.physical_active = bool(observation.charging)
    state.active_profile_id = active_profile_id
    if not state.physical_active:
        if state.stop_outcome and state.stop_outcome.get("status") in {
            "pending",
            "failed",
            "indeterminate",
        }:
            state.stop_outcome = {"status": "confirmed"}
        state.origin = "unknown"
        return state

    if state.stop_outcome and state.stop_outcome.get("status") == "pending":
        state.origin = "settling"
        return state
    if (
        state.stop_outcome == {"status": "confirmed"}
        and not powersync_command_observed
        and observation.observed_at is not None
        and previous_observed_at is not None
        and observation.observed_at > previous_observed_at
    ):
        # A confirmed stop fences its observed session only. A later fresh
        # external observation is a new session; stale/unknown data returned
        # above can never re-arm it.
        state.stop_outcome = None
        state.observed_session_token = observation.observed_at.isoformat()
    elif state.observed_session_token is None and observation.observed_at is not None:
        state.observed_session_token = observation.observed_at.isoformat()
    state.origin = "powersync" if powersync_command_observed else "external"
    return state


def is_fresh_external_shared_observation(
    context: Mapping[str, Any] | None,
    binding_id: str | None,
    active_profile_id: str | None,
    now: datetime,
) -> bool:
    """Whether the selected physical loadpoint has fresh external draw."""
    if binding_id not in {"generic_ev", "sigenergy_charger"} or not active_profile_id:
        return False
    if not isinstance(context, Mapping):
        return False
    timestamp = context.get("observed_at")
    observed_at = _as_utc(timestamp) if isinstance(timestamp, datetime) else None
    expected_evidence = "fresh_power" if binding_id == "generic_ev" else "fresh_evac_state"
    return (
        context.get("binding_id") == binding_id
        and context.get("active_profile_id") == active_profile_id
        and context.get("origin") == "external"
        and context.get("physical_active") is True
        and context.get("evidence") == expected_evidence
        and observed_at is not None
        and 0 <= (now - observed_at).total_seconds() <= DEFAULT_FRESHNESS_SECONDS
    )


async def resolve_end_of_cycle_external_shared_session(
    *,
    binding_id: str | None,
    active_profile_id: str | None,
    selected_params: Mapping[str, Any] | None,
    state: ReconciliationState,
    cycle_context: Mapping[str, Any] | None,
    now: datetime | None,
    external_control_policy: str,
    cycle_ledger: Mapping[str, Any] | None,
    get_lease: Callable[[], Mapping[str, Any] | None] | None,
    ensure_external_ownership: Callable[[str], Awaitable[None]],
    stop_and_confirm: Callable[..., Awaitable[bool]],
    release_temporary_external_ownership: Callable[[str], Awaitable[None]] | None = None,
    adopt_solar_session: Callable[..., Awaitable[bool]] | None = None,
    adopt_scheduled_session: Callable[..., Awaitable[bool]] | None = None,
    adopt_smart_schedule_session: Callable[..., Awaitable[bool]] | None = None,
    adopt_price_level_session: Callable[..., Awaitable[bool]] | None = None,
    hold_non_solar_policy: Callable[[], bool] | None = None,
) -> bool:
    """Resolve one proven external selected shared session after a cycle.

    Physical I/O and ownership mechanics are injected so this policy boundary
    stays independent from action dispatch and runtime/session state.
    """
    current = _as_utc(now) or datetime.now(timezone.utc)
    observed_at = (
        _as_utc(cycle_context.get("observed_at"))
        if isinstance(cycle_context, Mapping)
        and isinstance(cycle_context.get("observed_at"), datetime)
        else None
    )
    expected_evidence = (
        "fresh_power" if binding_id == "generic_ev" else "fresh_evac_state"
    )
    context_is_current_fresh_external_session = is_fresh_external_shared_observation(
        cycle_context, binding_id, active_profile_id, current,
    )
    context_is_current_fresh_idle = (
        isinstance(cycle_context, Mapping)
        and cycle_context.get("binding_id") == binding_id
        and cycle_context.get("active_profile_id") == active_profile_id
        and cycle_context.get("physical_active") is False
        and cycle_context.get("evidence") == expected_evidence
        and observed_at is not None
        and 0 <= (current - observed_at).total_seconds() <= DEFAULT_FRESHNESS_SECONDS
    )
    if (
        binding_id not in {"generic_ev", "sigenergy_charger"}
        or not active_profile_id
        or not isinstance(selected_params, Mapping)
        or not (
            context_is_current_fresh_external_session
            or context_is_current_fresh_idle
        )
        or get_lease is None
    ):
        return False

    temporary_lease_token = state.temporary_external_lease_token
    lease = get_lease()
    # A current physical read does not prove that this selected profile still
    # owns an existing external lease.  Do not retag, stop, or release a lease
    # that a newer selector/profile transition attributed elsewhere.
    if (
        isinstance(lease, Mapping)
        and lease.get("active_profile_id") is not None
        and lease.get("active_profile_id") != active_profile_id
    ):
        return False
    if (
        state.stop_outcome == {"status": "confirmed"}
        and temporary_lease_token is not None
        and context_is_current_fresh_idle
        and isinstance(lease, Mapping)
        and lease.get("owner") == "external"
        and lease.get("resolver_stop_lease_token") == temporary_lease_token
        and release_temporary_external_ownership is not None
    ):
        await release_temporary_external_ownership(temporary_lease_token)
        state.temporary_external_lease_token = None
        return False
    if (
        not context_is_current_fresh_external_session
        or state.origin != "external"
        or state.stop_outcome is not None
    ):
        return False

    lease = get_lease()
    if external_control_policy == "yield":
        if lease is None or lease.get("owner") == "external":
            await ensure_external_ownership(active_profile_id)
        return False

    records = cycle_ledger.get(binding_id, {}) if isinstance(cycle_ledger, Mapping) else {}
    selected_record = (
        records.get(active_profile_id)
        if isinstance(records, Mapping)
        else None
    )
    selected_solar_admission = (
        isinstance(selected_record, Mapping)
        and selected_record.get("allowed") is True
        and selected_record.get("responsible_mode") == "solar_surplus"
    )
    selected_scheduled_admission = (
        isinstance(selected_record, Mapping)
        and selected_record.get("allowed") is True
        and selected_record.get("responsible_mode") == "scheduled"
    )
    if selected_solar_admission:
        # An allowed Solar decision owns this cycle even if the runtime adapter
        # declines (or fails): never turn a failed adoption into an immediate
        # physical stop.  A PowerSync lease is a conflict and remains untouched.
        if (
            adopt_solar_session is not None
            and (lease is None or lease.get("owner") != "powersync")
        ):
            try:
                await adopt_solar_session(
                    binding_id=binding_id,
                    active_profile_id=active_profile_id,
                    selected_params=dict(selected_params),
                    observed_at=observed_at,
                )
            except Exception:
                pass
        return False
    if hold_non_solar_policy is not None and hold_non_solar_policy():
        return False  # Keep Solar adoption and terminal idle cleanup above.
    if selected_scheduled_admission:
        # An allowed Scheduled decision owns this cycle even if its runtime
        # adapter declines: do not convert an adoption failure into a stop.
        if (
            adopt_scheduled_session is not None
            and (lease is None or lease.get("owner") != "powersync")
        ):
            try:
                await adopt_scheduled_session(
                    binding_id=binding_id,
                    active_profile_id=active_profile_id,
                    selected_params=dict(selected_params),
                    observed_at=observed_at,
                )
            except Exception:
                pass
        return False
    selected_smart_schedule_admission = (
        isinstance(selected_record, Mapping)
        and selected_record.get("allowed") is True
        and selected_record.get("responsible_mode") == "smart_schedule"
    )
    if selected_smart_schedule_admission:
        # Smart Schedule owns this allowed cycle. An adapter decline must not
        # turn external charging into a same-cycle physical stop.
        if (
            adopt_smart_schedule_session is not None
            and (lease is None or lease.get("owner") != "powersync")
        ):
            try:
                await adopt_smart_schedule_session(
                    binding_id=binding_id,
                    active_profile_id=active_profile_id,
                    selected_params=dict(selected_params),
                    observed_at=observed_at,
                )
            except Exception:
                pass
        return False
    selected_price_level_admission = (
        isinstance(selected_record, Mapping)
        and selected_record.get("allowed") is True
        and selected_record.get("responsible_mode") == "price_level"
    )
    if selected_price_level_admission:
        # Price-Level owns this allowed cycle. An adapter decline must not turn
        # external charging into a same-cycle physical stop.
        if (
            adopt_price_level_session is not None
            and (lease is None or lease.get("owner") != "powersync")
        ):
            try:
                await adopt_price_level_session(
                    binding_id=binding_id,
                    active_profile_id=active_profile_id,
                    selected_params=dict(selected_params),
                    observed_at=observed_at,
                )
            except Exception:
                pass
        return False
    if isinstance(records, Mapping) and any(
        isinstance(record, Mapping) and record.get("allowed") is True
        for record in records.values()
    ):
        return False

    # The private guarded stop accepts only the external owner.  Fresh physical
    # observation never displaces a PowerSync lease: when unowned, create the
    # temporary external lease through the ownership API, then read it back.
    created_temporary_lease = lease is None
    if created_temporary_lease:
        await ensure_external_ownership(active_profile_id)
        lease = get_lease()
    if not isinstance(lease, Mapping) or lease.get("owner") != "external":
        return False
    if created_temporary_lease and isinstance(lease, dict):
        lease_token = state.observed_session_token or (
            observed_at.isoformat() if observed_at is not None else None
        )
        if lease_token is None:
            return False
        state.observed_session_token = lease_token
        lease["resolver_stop_lease_token"] = lease_token
        state.temporary_external_lease_token = lease_token

    return await stop_and_confirm(
        binding_id=binding_id,
        active_profile_id=active_profile_id,
        selected_params=dict(selected_params),
        state=state,
    )
