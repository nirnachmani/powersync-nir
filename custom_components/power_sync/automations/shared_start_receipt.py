"""In-memory attribution for shared charger Start dispatch and observation."""
from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

_RECEIPTS = "_shared_start_receipts"
_METER_LISTENER = "_shared_start_meter_listener"
_START_WINDOW = timedelta(seconds=90)
_LOGGER = logging.getLogger(__name__)


def record_dispatch(hass, entry, physical, params, runtime, *, physical_config=None):
    """Record the Start write boundary, not an acknowledgement or a rate write."""
    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    if not params.get("shared_loadpoint_binding"):
        return
    profile = params.get("active_logical_vehicle_id")
    binding = binding_for_entry(entry)
    if binding is None or not profile or resolve_active_shared_profile(hass, entry) != profile:
        return
    _, lease = get_ev_ownership(hass, entry, physical)
    if not lease or lease.get("owner") != "powersync" or lease.get("active_profile_id") != profile:
        return
    if runtime is not None:
        runtime.pop("_idle_solar_monitor", None)
    data = hass.data["power_sync"][entry.entry_id]
    states = data.setdefault(_RECEIPTS, {})
    session_id = runtime.get("session_id") if runtime else None
    solar_discovery = params.get("_shared_solar_load_trial") is True
    state = hass.states.get(binding.connected_vehicle_entity)
    dispatched_at = datetime.now(timezone.utc)
    receipt = states[physical] = {
        "profile": profile, "binding": binding, "selection": getattr(state, "last_changed", None),
        "at": dispatched_at, "lease": lease, "runtime": runtime, "session_id": session_id,
        "notify": params.get("notify_on_start", True),
        "announced": bool(runtime and session_id and runtime.get("_start_announced_session") == session_id),
        "solar_discovery": solar_discovery,
    }
    manager = data.get("session_manager")
    session = getattr(manager, "active_sessions", {}).get(physical)
    if session is not None and session_id and session.id == session_id and session.logical_vehicle_id == profile:
        if solar_discovery and not session._solar_discovery_active and not session.pending:
            session.end_segment()
        elif not solar_discovery and session._solar_discovery_active and not session.pending:
            session.last_reading_time = dispatched_at.isoformat()
        session._solar_discovery_active = solar_discovery
    if physical == "generic_ev" and owner_family(lease.get("owner_mode")) != "manual":
        # Bind the accepted HA feedback to the actuator configuration in use
        # at the write boundary, not a mutable per-vehicle settings copy.
        receipt["generic_config"] = {key: params.get(key) or "" for key in (
            "charger_switch_entity", "charger_amps_entity", "charger_status_entity", "charger_power_entity",
        )}
        _watch_generic_meter(hass, entry, data, receipt["generic_config"]["charger_power_entity"])
    if (physical == "sigenergy_charger" and not params.get("_evac_smart_boost_start_ready")
            and not params.get("_shared_solar_load_trial") and owner_family(lease.get("owner_mode")) != "manual"):
        receipt["waiting_for_power"] = True
        receipt["physical_config"] = physical_config
        if runtime is not None:
            runtime["_shared_start_waiting"] = id(receipt)
            runtime["charging_started"] = False
    return receipt


async def accept_solar_discovery(hass, entry, physical, runtime, authorized):
    """Turn a settled diagnostic pulse into ordinary reporting, without EV I/O."""
    data = hass.data["power_sync"][entry.entry_id]
    profile = runtime.get("active_profile_id")
    receipt = current_receipt(hass, entry, data, physical, profile)
    if not receipt or not receipt.get("solar_discovery") or receipt["runtime"] is not runtime:
        return

    def still_current():
        return (current_receipt(hass, entry, data, physical, profile) is receipt
                and not runtime.get("pending_stop") and authorized())

    if not still_current():
        return
    manager = data.get("session_manager")
    session = getattr(manager, "active_sessions", {}).get(physical)
    if session is not None and session.id == receipt["session_id"] and session.logical_vehicle_id == profile:
        if session.pending:
            if not await manager.promote_pending_session(physical, profile, session.id,
                    still_selected=still_current, accept_solar_discovery=True):
                return
        else:
            session._solar_discovery_active = False
            session.last_reading_time = datetime.now(timezone.utc).isoformat()
    if still_current():
        receipt.update(solar_discovery=False, confirmed=True)
        name = take_start_notification(hass, entry, data, physical, profile, session, receipt)
        if name:
            hass.async_create_task(send_start_notification(hass, name))


def take_start_notification(hass, entry, data, physical, profile, session, receipt):
    """Reserve one normal start push for the exact reported session."""
    session_id = getattr(session, "id", None)
    if (not receipt or receipt.get("solar_discovery") or not receipt.get("notify") or receipt.get("announced")
            or not session_id or receipt.get("session_id") != session_id or getattr(session, "pending", True)
            or data.get("_shared_stop_fences", {}).get(physical)
            or getattr(data.get("session_manager"), "active_sessions", {}).get(physical) is not session
            or current_receipt(hass, entry, data, physical, profile) is not receipt):
        return None
    name = receipt["binding"].profile_name(profile)
    if name:
        receipt["announced"] = True
        receipt["runtime"]["_start_announced_session"] = session_id
    return name


async def send_start_notification(hass, name):
    from .actions import _send_expo_push

    try:
        await _send_expo_push(hass, "EV Charging", f"{name} started", notification_type="ev_charge_started")
    except Exception:
        _LOGGER.debug("Could not send confirmed shared EV start notification", exc_info=True)


def bind_session(entry_data, physical, runtime, previous_lease, lease):
    """Bind the exact just-dispatched Start to the new managed session."""
    receipt = entry_data.get(_RECEIPTS, {}).get(physical)
    if (receipt and receipt["lease"] is previous_lease and receipt["runtime"] is None
            and receipt["session_id"] is None and receipt["profile"] == runtime.get("active_profile_id")):
        receipt.update(runtime=runtime, session_id=runtime.get("session_id"), lease=lease)
        if receipt.get("waiting_for_power"):
            runtime["_shared_start_waiting"] = id(receipt)
            runtime["charging_started"] = False


def current_receipt(hass, entry, entry_data, physical, profile):
    """Find an exact live claimant; a renewed lease is OK only for the same session."""
    receipt = entry_data.get(_RECEIPTS, {}).get(physical)
    if not receipt or receipt["profile"] != profile:
        return None
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    binding = binding_for_entry(entry)
    if binding is None or binding != receipt["binding"] or resolve_active_shared_profile(hass, entry) != profile:
        return None
    selector = hass.states.get(binding.connected_vehicle_entity)
    if getattr(selector, "last_changed", None) != receipt["selection"]:
        return None
    _, lease = get_ev_ownership(hass, entry, physical)
    if not lease or lease.get("owner") != "powersync" or lease.get("active_profile_id") != profile:
        return None
    runtime = entry_data.get("dynamic_ev_state", {}).get(physical)
    if (runtime is not receipt["runtime"] or (runtime is not None and not runtime.get("active"))
            or (runtime is not None and runtime.get("session_id") != receipt["session_id"])):
        return None
    if lease is not receipt["lease"] and (
        receipt.get("waiting_for_power") or generic_pending_receipt(entry_data, runtime) is receipt
        or not receipt["session_id"] or lease.get("session_id") != receipt["session_id"]
    ):
        return None
    return receipt


def generic_pending_receipt(entry_data, runtime):
    """Return the dispatched Start for the exact still-unpromoted history session."""
    receipt = entry_data.get(_RECEIPTS, {}).get("generic_ev")
    if (not runtime or not receipt or receipt.get("solar_discovery")
            or not receipt.get("generic_config") or receipt["runtime"] is not runtime):
        return None
    manager = entry_data.get("session_manager")
    sessions = getattr(manager, "active_sessions", None)
    session = sessions.get("generic_ev") if isinstance(sessions, Mapping) else None
    if (not getattr(session, "pending", False) or not receipt["session_id"]
            or getattr(session, "id", None) != receipt["session_id"] or receipt["session_id"] != runtime.get("session_id")
            or getattr(session, "logical_vehicle_id", None) != receipt["profile"]
            or getattr(session, "loadpoint_id", None) != "generic_ev"):
        return None
    return receipt


def _watch_generic_meter(hass, entry, data, entity_id):
    """Retain transient contrary power before a later HA report can hide it."""
    previous = data.get(_METER_LISTENER)
    if previous and previous[0] == entity_id:
        return
    if previous:
        for remove in previous[1]:
            remove()
        data.pop(_METER_LISTENER)
    if not entity_id or not hasattr(hass, "bus") or not hasattr(entry, "async_on_unload"):
        return

    from homeassistant.const import EVENT_STATE_CHANGED, EVENT_STATE_REPORTED
    from homeassistant.core import callback

    from .actions import is_shared_stop_fenced
    from .external_session_reconciler import _generic_post_dispatch_power_from_state
    from .shared_loadpoint import shared_physical_charger_fields

    @callback
    def matches(event_data):
        return event_data.get("entity_id") == entity_id

    @callback
    def observe_power_report(event):
        if hass.data.get("power_sync", {}).get(entry.entry_id) is not data:
            return
        receipt = data.get(_RECEIPTS, {}).get("generic_ev")
        config = receipt.get("generic_config") if receipt else None
        if not config or config["charger_power_entity"] != entity_id:
            return
        sample = _generic_post_dispatch_power_from_state(
            event.data.get("new_state"), "generic_ev", receipt["at"], datetime.now(timezone.utc), start_feedback=True,
        )
        if (sample.charging is False and not is_shared_stop_fenced(hass, entry, "generic_ev")
                and config == shared_physical_charger_fields(entry)
                and current_receipt(hass, entry, data, "generic_ev", receipt["profile"]) is receipt):
            _remember_low_power(receipt, sample.observed_at)

    # Use filtered @callback jobs to observe both events inline. The indexed
    # state-change helper defers delivery; the selector or lease may already
    # have changed by then. Do not pass the obsolete run_immediately argument.
    listeners = tuple(
        hass.bus.async_listen(topic, observe_power_report, event_filter=matches)
        for topic in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED)
    )
    subscription = data[_METER_LISTENER] = (entity_id, listeners)

    @callback
    def detach():
        if data.get(_METER_LISTENER) is subscription:
            data.pop(_METER_LISTENER)
            for remove in listeners:
                remove()

    entry.async_on_unload(detach)


def _remember_low_power(receipt, observed_at):
    previous = receipt.get("contradicted_at")
    if previous is None or observed_at > previous:
        receipt["contradicted_at"] = observed_at


def generic_receipt_observation(hass, receipt, *, now=None):
    """Remember contrary power on this dispatch, even if the meter disappears."""
    from .external_session_reconciler import generic_start_observation_from_hass

    sample = generic_start_observation_from_hass(
        hass, receipt["generic_config"], receipt["at"], now=now,
        contradicted_at=receipt.get("contradicted_at"),
    )
    if sample.charging is False:
        _remember_low_power(receipt, sample.observed_at)
    return sample


def start_evidence_in_window(receipt, observed_at):
    return observed_at is not None and receipt["at"] < observed_at <= receipt["at"] + _START_WINDOW


def waiting_start_expired(receipt, now):
    return bool(receipt and receipt.get("waiting_for_power") and now - receipt["at"] >= _START_WINDOW)


def native_start_config_matches(entry, receipt):
    """Check that the receipt was issued for this configured native EVAC endpoint."""
    from .actions import _sigenergy_charger_config
    from .shared_loadpoint import shared_physical_charger_fields

    if not receipt or receipt.get("physical_config") is None:
        return False
    try:
        return receipt["physical_config"] == _sigenergy_charger_config(entry, shared_physical_charger_fields(entry))
    except (TypeError, ValueError):
        return False


def expired_start_for_stop(hass, entry, entry_data, physical, profile, now):
    """Authorize teardown only, without reviving a previous selector episode."""
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import (
        binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile, shared_physical_charger_fields,
    )

    receipt = entry_data.get(_RECEIPTS, {}).get(physical)
    if (not receipt or now - receipt["at"] < _START_WINDOW or receipt["profile"] != profile
            or receipt["binding"] != binding_for_entry(entry)
            or resolve_active_shared_profile(hass, entry) != profile
            or canonical_shared_loadpoint_id(entry, profile) != physical):
        return None
    runtime = entry_data.get("dynamic_ev_state", {}).get(physical)
    lease_id, lease = get_ev_ownership(hass, entry, physical)
    if (not runtime or runtime is not receipt["runtime"] or not runtime.get("active")
            or runtime.get("pending_stop") or runtime.get("external_manual_override")
            or runtime.get("_shared_start_waiting") != id(receipt)
            or runtime.get("session_id") != receipt["session_id"] or runtime.get("active_profile_id") != profile
            or lease_id != physical or lease is None or lease is not receipt["lease"]
            or lease.get("owner") != "powersync" or lease.get("active_profile_id") != profile
            or lease.get("session_id") != receipt["session_id"]
            or lease.get("owner_mode") != runtime["params"].get("owner_mode")):
        return None
    physical_fields = shared_physical_charger_fields(entry)
    if physical == "generic_ev":
        if generic_pending_receipt(entry_data, runtime) is not receipt or receipt["generic_config"] != physical_fields:
            return None
        sample = generic_receipt_observation(hass, receipt, now=now)
        # Missing telemetry alone is not a new Stop policy. An unresolved
        # physical contradiction may expire, never an established charge.
        if not receipt.get("contradicted_at") or (
            sample.charging is True and start_evidence_in_window(receipt, sample.observed_at)
        ):
            return None
    elif physical == "sigenergy_charger" and receipt.get("waiting_for_power"):
        if not native_start_config_matches(entry, receipt):
            return None
    else:
        return None
    return receipt


def generic_start_waiting(hass, entry, data, runtime):
    """Check unresolved Generic Start before projection or another positive write."""
    # Once questioned, this Start remains waiting until reconciliation commits
    # new matching evidence (or settles its fenced Stop).
    receipt = generic_pending_receipt(data, runtime)
    if receipt is None:
        return False
    if runtime.get("_shared_start_waiting") == id(receipt):
        return True
    from .shared_loadpoint import shared_physical_charger_fields

    if (receipt is not current_receipt(hass, entry, data, "generic_ev", runtime.get("active_profile_id"))
            or receipt["generic_config"] != shared_physical_charger_fields(entry)):
        return True
    sample = generic_receipt_observation(hass, receipt)
    return not (sample.charging is True and start_evidence_in_window(receipt, sample.observed_at))


def native_read_config_matches(hass, entry, receipt):
    """Require the native telemetry reader to address the dispatched endpoint."""
    from ..sigenergy_charger_config import resolve_sigenergy_charger_connection

    # The existing read path can fall back to retained charger settings. A
    # good reading from that connection isn't evidence about this Start.
    try:
        config = resolve_sigenergy_charger_connection(entry, hass=hass)
        return native_start_config_matches(entry, receipt) and receipt["physical_config"] == {
            "host": str(config["host"]).strip(), "port": int(config["port"]),
            "slave_id": int(config["slave_id"]), "charger_type": str(config["charger_type"]).lower(),
        }
    except (TypeError, ValueError):
        return False


def _managed_display_scope(hass, entry, physical, profile):
    """Identify the managed display episode; do not use it to authorize I/O."""
    data = getattr(hass, "data", {}).get("power_sync", {}).get(getattr(entry, "entry_id", None), {})
    receipt = data.get(_RECEIPTS, {}).get(physical)
    if not receipt or not (receipt.get("generic_config") or receipt.get("physical_config")):
        return None
    runtime = data.get("dynamic_ev_state", {}).get(physical)
    if (not profile or profile != receipt["profile"] or runtime is None
            or runtime is not receipt["runtime"] or not runtime.get("active")
            or runtime.get("active_profile_id") != profile
            or not receipt["session_id"] or runtime.get("session_id") != receipt["session_id"]):
        return None
    from .actions import is_shared_stop_fenced
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import shared_physical_charger_fields

    lease_id, lease = get_ev_ownership(hass, entry, physical)
    sessions = getattr(data.get("session_manager"), "active_sessions", None)
    session = sessions.get(physical) if isinstance(sessions, Mapping) else None
    if (session is None or lease_id != physical or not lease
            or lease.get("owner") != "powersync" or lease.get("active_profile_id") != profile
            or lease.get("session_id") != receipt["session_id"]
            or getattr(session, "id", None) != receipt["session_id"]
            or getattr(session, "logical_vehicle_id", None) != profile
            or getattr(session, "loadpoint_id", None) != physical):
        return None
    pending = session.pending
    fenced = is_shared_stop_fenced(hass, entry, physical)
    if fenced and not pending:
        return None  # A dispatched Stop has a separate observation lifecycle.
    exact = not fenced and current_receipt(hass, entry, data, physical, profile) is receipt and (
        receipt["generic_config"] == shared_physical_charger_fields(entry)
        if physical == "generic_ev" else native_read_config_matches(hass, entry, receipt)
    )
    return receipt, lease, session, exact


def capture_native_display_read(hass, entry):
    """Bind a display-only native read to the episode before awaiting Modbus."""
    from .shared_loadpoint import resolve_active_shared_profile

    profile = resolve_active_shared_profile(hass, entry)
    return _managed_display_scope(hass, entry, "sigenergy_charger", profile), datetime.now(timezone.utc)


def record_display_observation(hass, entry, physical, profile, receipt, charging, observed_at):
    """Remember exact cycle evidence for synchronous mode status, not control."""
    if charging is None or observed_at is None:
        return
    scope = _managed_display_scope(hass, entry, physical, profile)
    if scope and scope[0] is receipt and scope[3] and not scope[2].pending:
        receipt["display_observation"] = (charging, observed_at, scope[1])


def managed_display_evidence(hass, entry, physical, profile, *, native_read=None, for_mode=None):
    """Read-only classification shared by mode, vehicle and loadpoint publishers.

    None means not a managed attempt; "unknown" means the exact controller
    can still hold its lease, but the display has no current proof of draw.
    Consumers must not use this projection for ownership, Start or Stop.
    """
    scope = _managed_display_scope(hass, entry, physical, profile)
    if scope is None:
        # A Modbus result from a replaced episode must not be projected under
        # the newly selected identity, even if it no longer has a receipt.
        return "unknown" if native_read is not None and native_read[0][0] is not None else None
    receipt, lease, session, exact = scope
    if for_mode is not None:
        from .ev_ownership import owner_family

        if owner_family(lease.get("owner_mode")) != for_mode:
            return None
    if not exact:
        return "pending" if session.pending else "unknown"
    from .external_session_reconciler import (
        DEFAULT_FRESHNESS_SECONDS, GENERIC_ACTIVE_POWER_EPSILON_KW, generic_start_observation_from_hass,
    )

    now = datetime.now(timezone.utc)
    observed, at, sampled_lease = receipt.get("display_observation", (None, None, None))
    recent = sampled_lease is lease and at is not None and 0 <= (now - at).total_seconds() <= DEFAULT_FRESHNESS_SECONDS
    if physical == "generic_ev":
        sample = generic_start_observation_from_hass(
            hass, receipt["generic_config"], receipt["at"], now=now, contradicted_at=receipt.get("contradicted_at"),
        )
        if session.pending:
            runtime = receipt["runtime"]
            if (runtime.get("_shared_start_waiting") == id(receipt) or sample.charging is not True
                    or not start_evidence_in_window(receipt, sample.observed_at)):
                return "pending"
        if sample.charging is not None:
            return "charging" if sample.charging else "idle"
        # Preserve the mode's established short outage behavior only while
        # its last exact observation was recent active draw, never after idle.
        low_at = receipt.get("contradicted_at")
        return "charging" if (for_mode and recent and observed is True and (low_at is None or at > low_at)) else "unknown"

    if native_read is not None:
        (before, read_at), raw = native_read
        if (before is None or not before[3] or any(a is not b for a, b in zip(before[:3], scope[:3]))
                or not receipt["at"] < read_at <= now
                or (now - read_at).total_seconds() > DEFAULT_FRESHNESS_SECONDS):
            return "unknown"
        power = getattr(raw, "power_kw", None)
        state = getattr(raw, "raw_state", None)
        charging = getattr(raw, "is_charging", None)
        if (getattr(raw, "charger_type", None) != "evac" or type(state) is not int or state not in (1, 2, 3, 4, 5)
                or type(charging) is not bool or isinstance(power, bool) or not isinstance(power, (float, int))
                or not math.isfinite(power) or power < 0
                or charging != (power > GENERIC_ACTIVE_POWER_EPSILON_KW)):
            return "unknown"
        if not charging:
            return "idle"
        return "pending" if session.pending else "charging"
    if session.pending:
        return "pending"
    if recent and observed is not None:
        return "charging" if observed else "idle"
    return "unknown"


def inactive_profile_for_mode(hass, entry, mode):
    """Project the managed charging observation without changing executor ownership."""
    from .ev_ownership import owner_family

    data = hass.data.get("power_sync", {}).get(entry.entry_id, {})
    runtimes = data.get("dynamic_ev_state", {})
    for physical in ("sigenergy_charger", "generic_ev"):
        runtime = runtimes.get(physical)
        if not runtime or owner_family((runtime.get("params") or {}).get("owner_mode")) != mode:
            continue
        profile = runtime.get("active_profile_id")
        evidence = managed_display_evidence(hass, entry, physical, profile, for_mode=mode)
        if evidence == "pending":
            return profile, "Awaiting physical charger Start confirmation"
        if evidence == "idle":
            return profile, "Charger reports no charging draw"
        if evidence == "unknown":
            return profile, "Physical charging is unconfirmed"
    return None, None


def observe(hass, entry, entry_data, physical, profile, *, at, now, active, idle):
    """Resolve origin only from a post-dispatch sample, not from command success."""
    receipt = current_receipt(hass, entry, entry_data, physical, profile)
    if not receipt or at is None or not receipt["at"] <= at <= now:
        return None
    if receipt.get("waiting_for_power"):
        return receipt if active and not waiting_start_expired(receipt, at) else None
    if receipt.get("solar_discovery"):
        # This probe has its own bounded settlement clock. A long reduced-rate
        # verification or an early zero reading is not ordinary Start expiry.
        headroom = entry_data.get("solar_ev_headroom")
        if idle and headroom is not None and not headroom.lease and not headroom.saved.get("pending"):
            entry_data[_RECEIPTS].pop(physical, None)
        return receipt if active else None
    if (idle and receipt.get("confirmed")) or (not receipt.get("confirmed") and at - receipt["at"] > _START_WINDOW):
        entry_data[_RECEIPTS].pop(physical, None)
        return None
    if not active:
        return None
    receipt["confirmed"] = True
    return receipt
