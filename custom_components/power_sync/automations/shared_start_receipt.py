"""In-memory attribution for shared charger Start dispatch and observation."""
from __future__ import annotations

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
        receipt.get("waiting_for_power") or not receipt["session_id"] or lease.get("session_id") != receipt["session_id"]
    ):
        return None
    return receipt


def waiting_start_expired(receipt, now):
    return bool(receipt and receipt.get("waiting_for_power") and now - receipt["at"] >= _START_WINDOW)


def expired_start_for_stop(hass, entry, entry_data, physical, profile, now):
    """Authorize teardown only, without reviving a previous selector episode."""
    from .actions import _sigenergy_charger_config
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import (
        binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile, shared_physical_charger_fields,
    )

    if physical != "sigenergy_charger":
        return None
    receipt = entry_data.get(_RECEIPTS, {}).get(physical)
    if (not receipt or not waiting_start_expired(receipt, now) or receipt["profile"] != profile
            or receipt["binding"] != binding_for_entry(entry)
            or resolve_active_shared_profile(hass, entry) != profile
            or canonical_shared_loadpoint_id(entry, profile) != physical):
        return None
    try:
        if receipt["physical_config"] != _sigenergy_charger_config(entry, shared_physical_charger_fields(entry)):
            return None
    except (TypeError, ValueError):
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
    return receipt


def waiting_profile_for_mode(hass, entry, mode):
    """Project pending Start separately from the executor's internal ownership flag."""
    from .ev_ownership import owner_family

    data = hass.data.get("power_sync", {}).get(entry.entry_id, {})
    runtimes = data.get("dynamic_ev_state", {})
    runtime = runtimes.get("sigenergy_charger")
    if runtime and runtime.get("_shared_start_waiting") and owner_family(runtime["params"].get("owner_mode")) == mode:
        return runtime.get("active_profile_id")

    # A fresh low reading can arrive after Generic's synchronous status-based
    # success but before history promotion. Report the unverified Start without
    # tearing down the exact attempt or making it eligible for a second Start.
    runtime = runtimes.get("generic_ev")
    if not runtime or owner_family(runtime["params"].get("owner_mode")) != mode:
        return None
    profile = runtime.get("active_profile_id")
    receipt = current_receipt(hass, entry, data, "generic_ev", profile)
    if not receipt or not receipt.get("session_id"):
        return None
    manager = data.get("session_manager")
    session = getattr(manager, "active_sessions", {}).get("generic_ev")
    if (session is None or not getattr(session, "pending", False) or session.id != receipt["session_id"]
            or session.logical_vehicle_id != profile or session.loadpoint_id != "generic_ev"):
        return None
    from .external_session_reconciler import generic_start_observation_from_hass
    from .shared_loadpoint import shared_physical_charger_fields

    config = receipt.get("generic_config")
    if config and config == shared_physical_charger_fields(entry):
        observation = generic_start_observation_from_hass(hass, config, receipt["at"])
        if observation.charging is False:
            return profile
    return None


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
