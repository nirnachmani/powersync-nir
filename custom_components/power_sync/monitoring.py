"""Monitoring-mode transition helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any

from .const import DOMAIN, SERVICE_RESTORE_NORMAL

_HANDOFF_ACTIVE = "_monitoring_handoff_active"
MONITORING_RESTORE_PENDING = "monitoring_restore_pending"
_RESTORE_PHASES = "_monitoring_restore_phases"
_RESTORE_TASK = "_monitoring_restore_retry_task"
_RESTORE_STOPPING = "_monitoring_restore_stopping"
_RESTORE_IN_FLIGHT = "_monitoring_restore_in_flight"
_RETRY_DELAYS_S = (60, 120, 300, 600, 900)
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


async def _async_release_battery(
    hass: Any, entry_data: dict, *, phases: set[str], retry_authorized: Callable[[], bool] | None = None,
    owns_retry: bool = False,
) -> dict[str, str]:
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
        if retry_authorized is not None and not retry_authorized():
            return {}
        solaredge = entry_data.get("solaredge_coordinator")
        active_before = _active_force_states(entry_data)
        if solaredge is not None and solaredge.control_health != "ready":
            # Do not attempt device writes while the controller is unsafe.
            return {key: "Battery controller is not ready for restore" for key in phases
                    if (key == "battery" and (active_before or retry_authorized is not None))
                    or (key == "reserve" and reserve_pending())}

        pending: dict[str, str] = {}
        if "battery" in phases:
            has_service = getattr(hass.services, "has_service", None)
            if callable(has_service) and not has_service(DOMAIN, SERVICE_RESTORE_NORMAL):
                if active_before or reserve_pending() or retry_authorized is not None:
                    pending["battery"] = "Restore normal service unavailable while PowerSync control state still requires cleanup"
            else:
                payload = {"source": "manual", "_force_restore": True}
                if owns_retry:
                    payload["_monitoring_handoff_restore"] = True
                    payload["_allow_monitoring_restore"] = True
                try:
                    await hass.services.async_call(DOMAIN, SERVICE_RESTORE_NORMAL, payload, blocking=True)
                except Exception:
                    pending["battery"] = "Restore normal was not confirmed"
                if remaining := _active_force_states(entry_data):
                    pending["battery"] = "Restore normal left active control state: " + ", ".join(remaining)

        if ("reserve" in phases and coordinator is not None and reserve_pending()
                and (retry_authorized is None or retry_authorized())):
            try:
                restored = await coordinator._restore_pre_idle_backup_reserve(
                    coordinator.battery_controller, "monitoring enabled", bypass_monitoring=True,
                )
            except Exception:
                restored = False
            if not restored:
                pending["reserve"] = "pre-IDLE backup reserve restore failed"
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
    phases = await _async_release_battery(hass, entry_data, phases={"battery", "reserve"}, owns_retry=not strict)
    if strict and phases:
        raise RuntimeError("; ".join(phases.values()))
    if pending:
        phases["production"] = pending[0]
    _set_pending(entry_data, phases)
    if phases:
        _LOGGER.warning("Monitoring restore pending: %s", "; ".join(phases.values()))


def _set_pending(entry_data: dict, phases: dict[str, str]) -> None:
    if phases:
        entry_data[_RESTORE_PHASES] = phases
        entry_data[MONITORING_RESTORE_PENDING] = list(phases.values())
    else:
        entry_data.pop(_RESTORE_PHASES, None)
        entry_data.pop(MONITORING_RESTORE_PENDING, None)


def _monitoring_enabled(entry: Any) -> bool:
    return bool(getattr(entry, "options", {}).get("monitoring_mode", getattr(entry, "data", {}).get("monitoring_mode", False)))


def monitoring_owns_restore(hass: Any, entry: Any) -> bool:
    """Recognize an active handoff or retry, not an arbitrary service flag."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    return bool(runtime.get(_HANDOFF_ACTIVE) or (_monitoring_enabled(entry) and runtime.get(_RESTORE_IN_FLIGHT)))


def _notify_monitoring_state(hass: Any, entry: Any) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    async_dispatcher_send(hass, f"{DOMAIN}_{entry.entry_id}_monitoring_mode", _monitoring_enabled(entry))


def finish_monitoring_handoff(hass: Any, entry: Any) -> None:
    """Clear the temporary write-block after monitoring persistence."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if not isinstance(entry_data, dict) or not entry_data.pop(_HANDOFF_ACTIVE, False):
        return
    if not _monitoring_enabled(entry):
        _set_pending(entry_data, {})
        return
    if not entry_data.get(_RESTORE_PHASES) or entry_data.get(_RESTORE_STOPPING):
        return
    previous = entry_data.get(_RESTORE_TASK)
    if previous is not None and not previous.done():
        return
    retry = _async_retry_restore(hass, entry, entry_data)
    try:
        create = getattr(hass, "async_create_background_task", None)
        task = create(retry, f"{DOMAIN} monitoring restore") if callable(create) else asyncio.get_running_loop().create_task(retry)
    except RuntimeError:
        retry.close()
        _LOGGER.warning("Monitoring restore is still pending; unable to schedule a retry")
        return
    entry_data[_RESTORE_TASK] = task


async def _async_retry_restore(hass: Any, entry: Any, entry_data: dict) -> None:
    def authorized() -> bool:
        return (hass.data.get(DOMAIN, {}).get(entry.entry_id) is entry_data
                and not entry_data.get(_RESTORE_STOPPING) and _monitoring_enabled(entry))

    attempt = 0
    try:
        while authorized() and entry_data.get(_RESTORE_PHASES):
            await asyncio.sleep(_RETRY_DELAYS_S[min(attempt, len(_RETRY_DELAYS_S) - 1)])
            if not authorized():
                break
            if entry_data.get(_HANDOFF_ACTIVE):
                continue
            attempt += 1
            phases = dict(entry_data[_RESTORE_PHASES])
            entry_data[_RESTORE_IN_FLIGHT] = True
            try:
                if "production" in phases:
                    production_pending = await _async_release_production(entry_data)
                    if production_pending:
                        phases["production"] = production_pending[0]
                    else:
                        phases.pop("production")
                if authorized() and (battery_phases := set(phases) & {"battery", "reserve"}):
                    remaining = await _async_release_battery(
                        hass, entry_data, phases=battery_phases, retry_authorized=authorized, owns_retry=True,
                    )
                    for key in battery_phases:
                        phases.pop(key)
                    phases.update(remaining)
            except Exception:
                # A transient failure obtaining a controller or its lock does
                # not retire work that hasn't reached the restore call yet.
                _LOGGER.warning("Monitoring restore attempt could not run; retrying")
            finally:
                entry_data.pop(_RESTORE_IN_FLIGHT, None)
            if not authorized():
                break
            _set_pending(entry_data, phases)
            try:
                _notify_monitoring_state(hass, entry)
            except (ImportError, AttributeError):
                pass  # No entity dispatcher when Home Assistant is unavailable.
            if not phases:
                _LOGGER.info("Monitoring restore completed")
        if not _monitoring_enabled(entry):
            _set_pending(entry_data, {})
    finally:
        if entry_data.get(_RESTORE_TASK) is asyncio.current_task():
            entry_data.pop(_RESTORE_TASK, None)


async def async_stop_monitoring_restore_retry(hass: Any, entry: Any) -> None:
    """Fence the worker before unload and wait for any restore already in I/O."""
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    data[_RESTORE_STOPPING] = True
    task = data.get(_RESTORE_TASK)
    if task is not None and not task.done():
        if not data.get(_RESTORE_IN_FLIGHT):
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    data.pop(_RESTORE_TASK, None)
