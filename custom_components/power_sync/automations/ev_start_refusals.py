"""Local, non-authoritative diagnostics for supported dynamic EV starts."""

from __future__ import annotations

from asyncio import Task
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
import time
from typing import Any

from ..const import CONF_SIGENERGY_CHARGER_TYPE, DOMAIN, SIGENERGY_CHARGER_EVAC
from .shared_loadpoint import (
    PROFILE_A_ID,
    PROFILE_B_ID,
    binding_for_entry,
    canonical_shared_loadpoint_id,
)

EV_DECISION_LOGGER = logging.getLogger("custom_components.power_sync.automations.ev_decisions")
if EV_DECISION_LOGGER.level == logging.NOTSET or EV_DECISION_LOGGER.level > logging.INFO:
    EV_DECISION_LOGGER.setLevel(logging.INFO)
_STORE_KEY = "ev_start_refusals"
_LOG_REPEAT_SECONDS = 900
_PHYSICAL_IDS = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}
start_refusal_scope: ContextVar[tuple[Task | None, list[str]] | None] = ContextVar(
    "ev_start_refusal_scope", default=None,
)
_REASONS = {
    "unconfirmed": "Start was refused or not confirmed; no specific reason was recorded.",
    "charger_feedback_not_configured": "Configure a measured EV charging power sensor or a charger status sensor that reports charging.",
    "profile_not_selected": "The requested logical EV is not the selected shared charger profile.",
    "plan_superseded": "The current site plan does not authorize this start.",
    "owner_busy": "Another PowerSync mode currently owns this loadpoint.",
    "stop_unconfirmed": "Waiting for fresh idle evidence for the previous shared charger session.",
    "manual_stop_hold": "Automatic charging is waiting for the manual Stop hold to expire.",
    "http_start_superseded": "The selected EV or charger session changed before this Start could run.",
    "grid_outage": "Sigenergy is off-grid; automatic EV charging is paused.",
    "invalid_current": "No valid charge current within the configured and entity bounds.",
    "phase_headroom": "Per-phase mains headroom could not support the start rate.",
    "grid_after_floor": "The current home battery reading or grid-after-floor decision no longer permits this start.",
    "home_battery_supply": "The measured non-grid supply cannot support this Smart Schedule battery start.",
    "evac_handover_rate": "Smart Schedule could not verify an executable EVAC handover rate; no Start was sent.",
    "evac_owner_soc_changed": "The EVAC battery reading reached the target, became unavailable, or no longer matches the charger binding.",
    "optimizer_start_rate": "The adopted Smart Schedule allocation is below the shared charger's minimum current.",
    "smart_start_tariff_pending": "Waiting for an eligible Smart Schedule plan at the current Amber buy price.",
    "smart_paid_source_shortfall": "The adopted Smart Schedule sources cannot supply a usable start rate; no Start was sent.",
    "site_power_unavailable": "Live site power is unavailable or invalid; no Start was sent.",
}


def is_pre_dispatch_start_refusal(code: str | None) -> bool:
    """Only explicit guard refusals may skip charger failure backoff."""
    return code in _REASONS and code != "unconfirmed"


def _start_key(entry: Any, params: dict[str, Any]) -> tuple[str, str | None] | None:
    charger_type = params.get("charger_type")
    if charger_type not in ("generic", "sigenergy"):
        return None
    physical_id = _PHYSICAL_IDS[charger_type]
    # Bind diagnostics to explicit logical identity, not whatever is selected
    # after an awaited start. Never give a legacy physical request an A/B ID.
    if binding_for_entry(entry) is not None:
        profile_id = (params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
                      or params.get("vehicle_vin") or params.get("vehicle_id"))
        if canonical_shared_loadpoint_id(entry, profile_id, charger_type) != physical_id:
            return None
        if profile_id == PROFILE_A_ID:
            return physical_id, PROFILE_A_ID
        if profile_id == PROFILE_B_ID:
            return physical_id, PROFILE_B_ID
        return None
    if charger_type == "sigenergy":
        opts = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
        if (params.get("sigenergy_charger_type") or opts.get(CONF_SIGENERGY_CHARGER_TYPE)
                or SIGENERGY_CHARGER_EVAC) != SIGENERGY_CHARGER_EVAC:
            return None
    return physical_id, None


def _entry_data(hass: Any, entry: Any) -> dict | None:
    data = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id)
    return data if isinstance(data, dict) else None


def record_start_refusal(hass: Any, entry: Any, params: dict[str, Any], code: str) -> None:
    """Remember one safe reason without recording a command or touching a lease."""
    key = _start_key(entry, params)
    data = _entry_data(hass, entry)
    if key is None or data is None:
        return
    records = data.setdefault(_STORE_KEY, {})
    previous, logged = records.get(key, (None, None))
    now = time.monotonic()
    reason = _REASONS[code]
    at = datetime.now(timezone.utc).isoformat()
    same = previous is not None and previous["code"] == code
    count = previous["count"] + 1 if previous is not None and same else 1
    record = {"command": "start", "code": code, "reason": reason, "at": at, "count": count}
    if not same or logged is None or now - logged >= _LOG_REPEAT_SECONDS:
        EV_DECISION_LOGGER.info("EV start not completed (%s): %s", key[1] or key[0], reason)
        logged = now
    records[key] = record, logged


def _latest(hass: Any, entry: Any, key: tuple[str, str | None] | None) -> dict | None:
    data = _entry_data(hass, entry)
    if data is None or key is None:
        return None
    saved = data.get(_STORE_KEY, {}).get(key)
    return dict(saved[0]) if saved is not None else None


def latest_start_refusal(hass: Any, entry: Any, params: dict[str, Any]) -> dict | None:
    return _latest(hass, entry, _start_key(entry, params))


def add_start_refusals_to_status(hass: Any, entry: Any, payload: dict[str, Any]) -> None:
    """Add the last refusal only to the supported row for that logical identity."""
    binding = binding_for_entry(entry)
    for row in payload.get("loadpoints") or ():
        physical_id = row.get("loadpoint_id")
        if physical_id not in _PHYSICAL_IDS.values():
            continue
        profile = None
        if binding is not None:
            profile = payload.get("selected_vehicle_id")
            if (not row.get("shared_loadpoint") or profile not in (PROFILE_A_ID, PROFILE_B_ID)
                    or row.get("vehicle_id") != profile):
                continue
        refusal = _latest(hass, entry, (physical_id, profile))
        if refusal is not None:
            row["last_refusal"] = refusal
