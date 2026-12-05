"""Monitoring-mode transition helpers."""

from __future__ import annotations

import logging
from typing import Any

from .const import DOMAIN, SERVICE_RESTORE_NORMAL

_HANDOFF_ACTIVE = "_monitoring_handoff_active"
MONITORING_RESTORE_PENDING = "monitoring_restore_pending"
_FORCE_STATES = ("force_charge_state", "force_discharge_state")
_LOGGER = logging.getLogger(__name__)


def _active_force_states(entry_data: dict) -> list[str]:
    return [key for key in _FORCE_STATES if isinstance(state := entry_data.get(key), dict) and state.get("active")]


async def _async_release_production(entry_data: dict) -> list[str]:
    production = entry_data.get("solar_production_runtime")
    if production:
        try:
            if not await production.temporary_handoff():
                return ["PV production restore is pending"]
        except Exception:
            return ["PV production restore failed"]
    return []


async def _async_release_battery(hass: Any, entry_data: dict, *, retry: bool = False) -> list[str]:
    coordinator = entry_data.get("optimization_coordinator")
    lock = getattr(coordinator, "_execute_lock", None)

    def reserve_pending() -> bool:
        return (
            getattr(coordinator, "_pre_idle_backup_reserve", None) is not None
            and getattr(coordinator, "battery_controller", None) is not None
        )

    if lock is not None:
        await lock.acquire()
    try:
        solaredge = entry_data.get("solaredge_coordinator")
        active_before = _active_force_states(entry_data)
        if solaredge is not None and solaredge.control_health != "ready":
            # Do not attempt device writes while the controller is unsafe.
            return ["Battery controller is not ready for restore"] if active_before or reserve_pending() else []

        pending: list[str] = []
        has_service = getattr(hass.services, "has_service", None)
        if callable(has_service) and not has_service(DOMAIN, SERVICE_RESTORE_NORMAL):
            if active_before or reserve_pending() or retry:
                pending.append("Restore normal service unavailable while PowerSync control state still requires cleanup")
        else:
            payload = {"source": "manual", "_force_restore": True}
            if retry:
                payload["_allow_monitoring_restore"] = True
            try:
                await hass.services.async_call(DOMAIN, SERVICE_RESTORE_NORMAL, payload, blocking=True)
            except Exception:
                pending.append("Restore normal was not confirmed")

        if remaining := _active_force_states(entry_data):
            pending.append("Restore normal left active control state: " + ", ".join(remaining))
        if coordinator is not None and reserve_pending():
            try:
                restored = await coordinator._restore_pre_idle_backup_reserve(
                    coordinator.battery_controller, "monitoring enabled", bypass_monitoring=True,
                )
            except Exception:
                restored = False
            if not restored:
                pending.append("pre-IDLE backup reserve restore failed")
        return pending
    finally:
        if lock is not None:
            lock.release()


async def async_prepare_monitoring_handoff(hass: Any, entry: Any, *, strict: bool = False) -> None:
    """Fence normal dispatch and attempt cleanup before persisting monitoring.

    Explicit monitoring enable may proceed with a visibly unconfirmed restore.
    A connection replacement must not abandon the old hardware's restore path.
    Already-enabled monitoring saves and ordinary reloads must remain write-free.
    """
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    entry_data[_HANDOFF_ACTIVE] = True
    pending = await _async_release_production(entry_data)
    if strict and pending:
        raise RuntimeError("; ".join(pending))
    pending.extend(await _async_release_battery(hass, entry_data))
    if strict and pending:
        raise RuntimeError("; ".join(pending))
    if pending:
        entry_data[MONITORING_RESTORE_PENDING] = pending
        _LOGGER.warning("Monitoring restore pending: %s", "; ".join(pending))
    else:
        entry_data.pop(MONITORING_RESTORE_PENDING, None)


def finish_monitoring_handoff(hass: Any, entry: Any) -> None:
    """Clear the temporary write-block after monitoring persistence."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if isinstance(entry_data, dict):
        entry_data.pop(_HANDOFF_ACTIVE, None)
