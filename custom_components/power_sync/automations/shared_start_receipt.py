"""In-memory attribution for shared charger Start dispatch and observation."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

_RECEIPTS = "_shared_start_receipts"
_START_WINDOW = timedelta(seconds=90)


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
    states = hass.data["power_sync"][entry.entry_id].setdefault(_RECEIPTS, {})
    session_id = runtime.get("session_id") if runtime else None
    state = hass.states.get(binding.connected_vehicle_entity)
    receipt = states[physical] = {
        "profile": profile, "binding": binding, "selection": getattr(state, "last_changed", None),
        "at": datetime.now(timezone.utc), "lease": lease, "runtime": runtime, "session_id": session_id,
        "notify": params.get("notify_on_start", True),
        "announced": bool(runtime and session_id and runtime.get("_start_announced_session") == session_id),
    }
    if physical == "generic_ev" and owner_family(lease.get("owner_mode")) != "manual":
        # Bind the accepted HA feedback to the actuator configuration in use
        # at the write boundary, not a mutable per-vehicle settings copy.
        receipt["generic_config"] = {key: params.get(key) or "" for key in (
            "charger_switch_entity", "charger_amps_entity", "charger_status_entity", "charger_power_entity",
        )}
    if (physical == "sigenergy_charger" and not params.get("_evac_smart_boost_start_ready")
            and not params.get("_shared_solar_load_trial") and owner_family(lease.get("owner_mode")) != "manual"):
        receipt["waiting_for_power"] = True
        receipt["physical_config"] = physical_config
        if runtime is not None:
            runtime["_shared_start_waiting"] = id(receipt)
            runtime["charging_started"] = False
    return receipt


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
    if not runtime or not receipt or not receipt.get("generic_config") or receipt["runtime"] is not runtime:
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


def generic_receipt_observation(hass, receipt, *, now=None):
    """Remember contrary power on this dispatch, even if the meter disappears."""
    from .external_session_reconciler import generic_start_observation_from_hass

    sample = generic_start_observation_from_hass(
        hass, receipt["generic_config"], receipt["at"], now=now,
        contradicted_at=receipt.get("contradicted_at"),
    )
    if sample.charging is False:
        previous = receipt.get("contradicted_at")
        if previous is None or sample.observed_at > previous:
            receipt["contradicted_at"] = sample.observed_at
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


def inactive_profile_for_mode(hass, entry, mode):
    """Project pending Start or measured idle without changing mode ownership."""
    from .actions import is_shared_stop_fenced
    from .ev_ownership import get_ev_ownership, owner_family
    from .external_session_reconciler import DEFAULT_FRESHNESS_SECONDS, generic_start_observation_from_hass
    from .shared_loadpoint import shared_physical_charger_fields

    data = hass.data.get("power_sync", {}).get(entry.entry_id, {})
    runtimes = data.get("dynamic_ev_state", {})
    for physical in ("sigenergy_charger", "generic_ev"):
        runtime = runtimes.get(physical)
        if not runtime or owner_family((runtime.get("params") or {}).get("owner_mode")) != mode:
            continue
        profile = runtime.get("active_profile_id")
        if ((physical == "sigenergy_charger" and runtime.get("_shared_start_waiting"))
                or (physical == "generic_ev" and generic_start_waiting(hass, entry, data, runtime))):
            return profile, "Awaiting physical charger Start confirmation"
        if not profile or is_shared_stop_fenced(hass, entry, physical):
            continue
        receipt = current_receipt(hass, entry, data, physical, profile)
        _, lease = get_ev_ownership(hass, entry, physical)
        sessions = getattr(data.get("session_manager"), "active_sessions", None)
        session = sessions.get(physical) if isinstance(sessions, Mapping) else None
        if (not receipt or not receipt.get("confirmed") or not receipt.get("session_id")
                or not lease or owner_family(lease.get("owner_mode")) != mode
                or lease.get("session_id") != receipt["session_id"]
                or getattr(session, "id", None) != receipt["session_id"]
                or getattr(session, "logical_vehicle_id", None) != profile
                or getattr(session, "loadpoint_id", None) != physical or getattr(session, "pending", True)):
            continue
        if physical == "generic_ev":
            # Use the same canonical, post-dispatch feedback as reconciliation.
            # Reading the API must not update the receipt or settle a Stop.
            config = receipt.get("generic_config")
            idle = config == shared_physical_charger_fields(entry) and (
                generic_start_observation_from_hass(hass, config, receipt["at"]).charging is False
            )
        else:
            observed_at, observed_lease = receipt.get("evac_idle_observation", (None, None))
            idle = observed_lease is lease and observed_at is not None and (
                0 <= (datetime.now(timezone.utc) - observed_at).total_seconds() <= DEFAULT_FRESHNESS_SECONDS
                and native_start_config_matches(entry, receipt)
            )
        if idle:
            return profile, "Charger reports no charging draw"
    return None, None


def observe(hass, entry, entry_data, physical, profile, *, at, now, active, idle):
    """Resolve origin only from a post-dispatch sample, not from command success."""
    receipt = current_receipt(hass, entry, entry_data, physical, profile)
    if not receipt or at is None or not receipt["at"] <= at <= now:
        return None
    if receipt.get("waiting_for_power"):
        return receipt if active and not waiting_start_expired(receipt, at) else None
    if (idle and receipt.get("confirmed")) or (not receipt.get("confirmed") and at - receipt["at"] > _START_WINDOW):
        entry_data[_RECEIPTS].pop(physical, None)
        return None
    if not active:
        return None
    receipt["confirmed"] = True
    return receipt
