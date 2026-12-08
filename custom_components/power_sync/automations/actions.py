"""
Action execution logic for HA automations.

Supported actions:
- set_backup_reserve: Set battery backup reserve percentage (Tesla/Sigenergy)
- preserve_charge: Prevent battery discharge (Tesla: hold current SOC via backup reserve, Sigenergy: set discharge to 0)
- set_operation_mode: Set Powerwall operation mode (Tesla only)
- force_discharge: Force battery discharge for a duration (Tesla/Sigenergy)
- force_charge: Force battery charge for a duration (Tesla/Sigenergy)
- curtail_inverter: Curtail AC-coupled solar inverter
- restore_inverter: Restore inverter to normal operation
- send_notification: Send push notification to user
- set_grid_export: Set grid export rule (Tesla only)
- set_grid_charging: Enable/disable grid charging (Tesla only)
- restore_normal: Restore normal battery operation
- set_charge_rate: Set charge rate limit (Sigenergy only)
- set_discharge_rate: Set discharge rate limit (Sigenergy only)
- set_export_limit: Set export power limit (Sigenergy only)

EV Actions (Tesla Fleet/Teslemetry, Tesla BLE, OCPP, generic HA, Zaptec, or HA-native chargers):
- start_ev_charging: Start charging an EV
- stop_ev_charging: Stop charging an EV
- set_ev_charge_limit: Set EV charge limit percentage
- set_ev_charging_amps: Set EV charging amperage
- start_ev_charging_dynamic: Start dynamic EV charging that adjusts amps based on battery/grid
- stop_ev_charging_dynamic: Stop dynamic EV charging and cancel the adjustment timer
"""

import logging
import asyncio
import math
import re
import time
from collections.abc import Awaitable, Mapping
from contextvars import ContextVar
from typing import List, Dict, Any, Optional, Callable
from inspect import isawaitable

_shared_stop_dispatch = ContextVar("shared_stop_dispatch", default=None)
_GENERIC_VALIDATION_REJECTED = object()


class _EVACConnectRejectedBeforeDispatch:
    """A connection failed before any stop operation was entered."""

    def __bool__(self):
        return False


_EVAC_CONNECT_REJECTED = _EVACConnectRejectedBeforeDispatch()


def _log_ev_stop_request(backend, params, *, hass=None, entry=None, rate_reason=None):
    """Write the reason on the local EV decision logger, not a success claim."""
    from .ev_start_refusals import EV_DECISION_LOGGER

    mode = params.get("owner_mode") or params.get("dynamic_mode")
    reason = params.get("stop_reason") or rate_reason or params.get("reason")
    try:
        reason = str(reason or ("Manual stop" if params.get("manual_stop") else mode or "Charging stop"))
        if hass is not None and entry is not None:
            # Unshared stops may be retried every tick; ignore changing meter
            # figures, but log a changed reason immediately.
            site = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
            logged = site.setdefault("_ev_stop_reasons_logged", {})
            key = re.sub(r"-?\d+(?:\.\d+)?", "#", reason)
            now = time.monotonic()
            previous = logged.get(backend)
            if previous and previous[0] == key and now - previous[1] < 30 * 60:
                return
            logged[backend] = (key, now)
        EV_DECISION_LOGGER.info("EV decision: %s -> stop requested: %s", backend, reason)
    except Exception:
        # A log handler failure must never prevent a required stop.
        pass


def _mark_shared_stop_dispatch():
    """Mark the command boundary separately from the first attempt time."""
    pending = _shared_stop_dispatch.get()
    if pending is not None:
        if not pending.get("dispatch_at"):
            backend = (pending.get("physical_params") or {}).get("charger_type") or "shared charger"
            _log_ev_stop_request(backend, pending.get("params") or {})
        pending["dispatch_at"] = datetime.now(dt_timezone.utc)

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er, device_registry as dr
from homeassistant.helpers.event import async_track_time_interval, async_track_point_in_time
from datetime import timedelta, datetime, timezone as dt_timezone, time as dt_time
from homeassistant.util import dt as dt_util

from ..const import (
    DOMAIN,
    CONF_EV_PROVIDER,
    CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
    EV_PROVIDER_FLEET_API,
    EV_PROVIDER_TESLA_BLE,
    EV_PROVIDER_TESLEMETRY_BT,
    EV_PROVIDER_BOTH,
    CONF_TESLA_BLE_ENTITY_PREFIX,
    DEFAULT_TESLA_BLE_ENTITY_PREFIX,
    TESLA_BLE_SWITCH_CHARGER,
    TESLA_BLE_NUMBER_CHARGING_AMPS,
    TESLA_BLE_NUMBER_CHARGING_LIMIT,
    TESLA_BLE_BUTTON_WAKE_UP,
    TESLA_BLE_BINARY_ASLEEP,
    TESLA_BLE_SENSOR_CHARGING_STATE,
    TESLA_BLE_SENSOR_CHARGING,
    TESLEMETRY_BT_SWITCH_CHARGE,
    TESLEMETRY_BT_NUMBER_CHARGE_AMPS,
)
from .live_status import SITE_LIVE_STATUS_COORDINATOR_KEYS as EV_LIVE_STATUS_COORDINATOR_KEYS
from ..solar_surplus_config import (
    DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    get_household_buffer_kw,
    get_parallel_charge_rate_kw,
    get_solar_surplus_max_export_price_cents,
    get_solar_surplus_min_battery_soc,
    normalize_solar_surplus_config,
    solar_surplus_price_allows_charging,
)
from ..tesla_ble_mapping import (
    canonical_tesla_vehicle_id,
    coalesce_paired_vehicle_configs,
    resolve_ble_prefixes,
    vehicle_ble_prefix,
)
from .ev_phase_allocator import (
    PHASE_CURRENT_FRESHNESS_SECONDS,
    LoadpointRequest,
    PhaseSample,
    allocate_phase_currents,
    normalize_home_power_settings,
    required_phases,
)
from ..ev_load import (
    is_current_ev_power_observation,
    is_ev_power_contradicted_by_state,
)
from ..registry_compat import iter_device_entries
from ..sensitive_logging import install_vin_log_filter

_LOGGER = logging.getLogger(__name__)
install_vin_log_filter(_LOGGER)

# Identity-only capability for the one internal physical stop dispatched while
# changing a selected shared EV profile. It is never serialisable or accepted
# by public command entry points.
_SHARED_HANDOFF_STOP_AUTHORIZATION = object()

# Tesla integrations supported for EV control via Fleet API
from ..const import TESLA_INTEGRATIONS
TESLA_EV_INTEGRATIONS = TESLA_INTEGRATIONS

# Global lock to prevent concurrent wake/charging attempts
_ev_wake_lock: Dict[str, bool] = {}  # vehicle_id -> is_waking

PRE_CHARGE_WAKE_ENTITY_KEYS = (
    "pre_charge_wake_entity",
    "ev_wake_entity",
    "wake_entity",
)
OCPP_MIN_CHARGE_AMPS = 6
TESLA_UNKNOWN_CHARGER_SAFE_AMPS = 5
TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS = 60
TESLA_MIN_CONFIRMED_CHARGING_POWER_KW = 1.4
FULL_EV_SOC = 100
SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW = 25.0
PRE_CHARGE_WAKE_DURATION_KEYS = (
    "pre_charge_wake_duration_seconds",
    "pre_charge_wake_wait_seconds",
    "ev_wake_duration_seconds",
    "wake_duration_seconds",
)
PRE_CHARGE_WAKE_DONE_KEY = "_pre_charge_wake_done_entity"
DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS = 5
MAX_PRE_CHARGE_WAKE_DURATION_SECONDS = 120

# API credit exhaustion tracking - prevents retry loops when Teslemetry credits are depleted
_api_credit_exhausted: Dict[str, datetime] = {}  # "teslemetry" -> exhaustion_timestamp
API_CREDIT_COOLDOWN_MINUTES = 15  # Wait before retrying after credit exhaustion

# Error messages that indicate API credit/payment issues
API_CREDIT_ERROR_PATTERNS = [
    "payment is required",
    "insufficient command credits",
    "insufficient credits",
    "payment required",
    "credits exhausted",
]

def _is_api_credit_error(error_message: str) -> bool:
    """Check if an error message indicates API credit exhaustion."""
    error_lower = str(error_message).lower()
    return any(pattern in error_lower for pattern in API_CREDIT_ERROR_PATTERNS)


def _is_number_range_error(error_message: str) -> bool:
    """Return true when HA rejected a number.set_value write as out of range."""
    error_lower = str(error_message).lower()
    return any(
        pattern in error_lower
        for pattern in (
            "out_of_range",
            "out of range",
            "outside valid range",
        )
    )


def _generic_charger_entity_bounds(
    hass: HomeAssistant,
    entity_id: str,
) -> tuple[Optional[int], Optional[int], bool]:
    """Return the current HA number bounds for a generic charger entity."""
    entity_id = str(entity_id or "").strip()
    states = getattr(hass, "states", None)
    state = states.get(entity_id) if states is not None else None
    attributes = getattr(state, "attributes", {}) if state is not None else {}
    if not isinstance(attributes, Mapping):
        # A missing state has no authoritative bounds and may use configured
        # fallback values. An existing state with malformed attributes is
        # different: fail closed rather than risking an invalid write.
        return (None, None, state is None)

    def _bound(value: Any, key: str) -> tuple[Optional[int], bool]:
        if key not in attributes:
            return None, True
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None, False
        if not math.isfinite(numeric) or numeric < 0:
            return None, False
        # HA accepts decimal number bounds, but charger commands are integer
        # amps. Never round a command below min or above max.
        return (
            math.ceil(numeric) if key == "min" else math.floor(numeric),
            True,
        )

    entity_min, min_valid = _bound(attributes.get("min"), "min")
    entity_max, max_valid = _bound(attributes.get("max"), "max")
    return entity_min, entity_max, min_valid and max_valid


def _normalize_generic_charger_amps(
    hass: HomeAssistant,
    entity_id: str,
    amps: int,
) -> Optional[int]:
    """Clamp a nonzero generic current command to the HA entity bounds."""
    amps = int(amps)
    if amps == 0:
        return 0
    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(hass, entity_id)
    if not bounds_valid:
        _LOGGER.error(
            "Generic charger amps entity %s reports invalid number bounds",
            entity_id,
        )
        return None
    if entity_min is not None and entity_max is not None and entity_min > entity_max:
        _LOGGER.error(
            "Generic charger amps entity %s reports contradictory bounds min=%s max=%s",
            entity_id,
            entity_min,
            entity_max,
        )
        return None
    if entity_min is not None:
        amps = max(amps, entity_min)
    if entity_max is not None:
        amps = min(amps, entity_max)
    if amps <= 0:
        _LOGGER.error(
            "Generic charger amps entity %s has no valid positive integer current range",
            entity_id,
        )
        return None
    return amps


def _tesla_charge_current_positive_floor(
    hass: HomeAssistant,
    entity_id: Optional[str],
) -> Optional[int]:
    """Return a Tesla current entity's lowest positive integer current."""
    entity_id = str(entity_id or "").strip()
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    state_value = str(getattr(state, "state", "") or "").strip().lower()
    if state is None or state_value in {"", "unknown", "unavailable"}:
        return None

    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(
        hass,
        entity_id,
    )
    if not bounds_valid or entity_min is None:
        return None
    positive_floor = max(1, entity_min)
    if entity_max is not None and positive_floor > entity_max:
        return None
    return positive_floor


def _tesla_hardware_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the proven positive floor for the selected Tesla command path."""
    if hass is not None:
        entity_floor = _tesla_charge_current_positive_floor(
            hass,
            params.get("tesla_charge_current_entity"),
        )
        if entity_floor is not None:
            return entity_floor
    return TESLA_UNKNOWN_CHARGER_SAFE_AMPS


async def _resolve_tesla_charge_current_entity(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: Optional[str],
) -> Optional[str]:
    """Return the current entity used by the selected Tesla command path."""
    ev_provider = _get_ev_config(config_entry)["ev_provider"]
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    if (
        ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH)
        and _is_ble_available(hass, ble_prefix)
    ):
        return TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)

    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
        tbt_matches_vehicle = (
            not vehicle_vin
            or not (len(vehicle_vin) == 17 and vehicle_vin.isalnum())
            or str(tbt_prefix or "").lower() == vehicle_vin.lower()
        )
        if tbt_matches_vehicle and _is_teslemetry_bt_available(hass, tbt_prefix):
            return TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix)

    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        try:
            return await _get_tesla_ev_entity(
                hass,
                r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
                vehicle_vin,
                warn_on_missing=False,
            )
        except Exception as err:
            _LOGGER.debug(
                "Could not resolve optional Tesla charge-current entity: %s",
                err,
            )
    return None


def _generic_charger_effective_integer_bounds(
    hass: HomeAssistant,
    params: dict,
    configured_max: Optional[int] = None,
) -> tuple[int, int, bool]:
    """Resolve a generic charger's usable integer current range."""
    configured_min = _coerce_positive_int(params.get("min_charge_amps"), 5) or 5
    configured_max = (
        _coerce_positive_int(configured_max, 32)
        if configured_max is not None
        else _coerce_positive_int(params.get("max_charge_amps"), 32)
    ) or 32
    entity_min, entity_max, bounds_valid = _generic_charger_entity_bounds(
        hass,
        params.get("charger_amps_entity"),
    )
    if not bounds_valid:
        return configured_min, configured_max, False

    effective_min = max(configured_min, entity_min) if entity_min is not None else configured_min
    effective_max = min(configured_max, entity_max) if entity_max is not None else configured_max
    valid_positive_range = effective_max >= max(1, effective_min)
    return effective_min, effective_max, valid_positive_range


async def _set_generic_charger_amps_entity(
    hass: HomeAssistant,
    entity_id: str,
    amps: int,
    manual_failure: dict | None = None,
    *,
    on_dispatch: Callable[[], None] | None = None,
) -> bool:
    """Set a generic charger's current through its configured HA entity domain."""
    entity_id = str(entity_id or "").strip()
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
    if domain not in ("number", "input_number"):
        _LOGGER.error(
            "Generic charger amps entity %s must be number.* or input_number.*",
            entity_id or "<empty>",
        )
        _record_manual_generic_failure(
            manual_failure, "amps_validation", entity_id
        )
        return False

    # HA may skip a missing or unavailable target without raising. A returned
    # service call in that case must not advance the controller's current.
    state = hass.states.get(entity_id)
    if state is None or str(state.state).lower() == "unavailable":
        _LOGGER.warning("Generic charger amps entity %s is missing or unavailable", entity_id)
        _record_manual_generic_failure(manual_failure, "amps_unavailable", entity_id)
        return False

    # A generic number entity is the authoritative last-mile contract. Keep
    # zero as the explicit pause/stop value, but clamp every nonzero command
    # before Home Assistant validates it.
    applied_amps = _normalize_generic_charger_amps(hass, entity_id, amps)
    if applied_amps is None:
        _record_manual_generic_failure(
            manual_failure, "amps_validation", entity_id
        )
        return False

    try:
        if amps == 0:
            _mark_shared_stop_dispatch()
        if on_dispatch is not None:
            on_dispatch()
        await hass.services.async_call(
            domain,
            "set_value",
            {"entity_id": entity_id, "value": applied_amps},
            blocking=True,
        )
        return True
    except Exception as err:
        _LOGGER.error("Generic charger set amps failed via %s: %s", entity_id, err)
        _record_manual_generic_failure(manual_failure, "amps_service", entity_id)
        return False


def _is_sigen_evac_current_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """Match the device-backed Sigenergy ESS control, not an optimistic helper."""
    if not entity_id.startswith("number."):
        return False
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    lookup = getattr(registry, "async_get", None)
    entry = lookup(entity_id) if callable(lookup) else None
    return bool(getattr(entry, "platform", None) == "sigen"
                and str(getattr(entry, "unique_id", "")).endswith("_ac_charger_output_current"))


async def _set_active_sigen_generic_limit(hass, runtime, entity_id, amps, authorized, identity):
    """Use post-dispatch reports without holding the physical lock while polling."""
    if not authorized():
        return False

    def read_limit_after(barrier):
        sample = hass.states.get(entity_id)
        if not _datetime_is_after(getattr(sample, "last_reported", None), barrier):
            return None
        try:
            value = float(sample.state)
        except (AttributeError, TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value > 0 else None

    key = "_pending_generic_current_write"
    pending = runtime.get(key)
    if pending and (pending["entity_id"] != entity_id or pending["identity"] != identity):
        runtime.pop(key, None)
        pending = None
    if pending:
        reported = read_limit_after(pending["dispatched_at"])
        if reported is None:
            return False
        # The current policy still allows this exact target. Consume the
        # existing report instead of issuing a duplicate write.
        if reported == amps:
            runtime.pop(key, None)
            return True

    def mark_dispatch():
        runtime[key] = {
            "entity_id": entity_id, "identity": identity, "requested_amps": amps,
            "dispatched_at": datetime.now(dt_timezone.utc),
        }

    # A backend error can arrive after the write; keep a dispatched receipt in
    # that case too. The ordinary policy tick retries only after valid readback.
    await _set_generic_charger_amps_entity(hass, entity_id, amps, on_dispatch=mark_dispatch)
    receipt = runtime.get(key)
    if (authorized() and receipt is not None and receipt is not pending
            and read_limit_after(receipt["dispatched_at"]) == amps):
        runtime.pop(key, None)
        return True
    return False


def _record_manual_generic_failure(
    manual_failure: dict | None,
    stage: str,
    entity_id: str | None = None,
) -> None:
    """Preserve a safe Generic Charger failure boundary for manual commands.

    Automation callers retain their boolean contract.  A dashboard-initiated
    command supplies the transient dictionary, allowing its HTTP response to
    identify the failed service boundary without exposing a provider exception.
    """
    if not isinstance(manual_failure, dict):
        return
    manual_failure.setdefault("stage", stage)
    if entity_id:
        manual_failure.setdefault("entity_id", str(entity_id).strip())


def _generic_charger_switch_domain(entity_id: str) -> str | None:
    domain, _, object_id = entity_id.partition(".")
    if domain in ("switch", "input_boolean") and object_id and "." not in object_id:
        return domain
    return None


def _generic_switch_needs_reset(hass: HomeAssistant, entity_id: str) -> bool:
    if not (entity_id.startswith("switch.") and entity_id.endswith("_charge_control")):
        return False
    charger_id = entity_id.removeprefix("switch.").removesuffix("_charge_control")
    connector = hass.states.get(f"sensor.{charger_id}_status_connector")
    return connector is not None and str(connector.state).lower() == "finishing"


async def _start_generic_charger_switch(
    hass: HomeAssistant,
    entity_id: str,
    manual_failure: dict | None = None,
    authorize_write=None,
    on_start_dispatch=None,
    *,
    before_turn_on: Callable[[], Awaitable[bool]] | None = None,
) -> bool:
    """Start a generic charger switch without duplicating active transactions."""
    entity_id = str(entity_id or "").strip()
    domain = _generic_charger_switch_domain(entity_id)
    if domain is None:
        _LOGGER.error("Generic charger start: invalid switch entity %s", entity_id)
        _record_manual_generic_failure(
            manual_failure, "switch_validation", entity_id
        )
        return False

    switch_state = hass.states.get(entity_id)
    if switch_state is None or str(switch_state.state).lower() in {
        "unknown",
        "unavailable",
    }:
        _LOGGER.error(
            "Generic charger start: switch entity %s is missing or unavailable",
            entity_id,
        )
        _record_manual_generic_failure(
            manual_failure, "switch_unavailable", entity_id
        )
        return False
    needs_reset = _generic_switch_needs_reset(hass, entity_id)

    if (
        switch_state is not None
        and str(switch_state.state).lower() == "on"
        and not needs_reset
    ):
        _LOGGER.debug(
            "Generic charger %s already on; skipping duplicate start",
            entity_id,
        )
        return True

    try:
        if needs_reset and switch_state and str(switch_state.state).lower() == "on":
            if authorize_write is not None and not authorize_write():
                return False
            await hass.services.async_call(
                "switch",
                "turn_off",
                {"entity_id": entity_id},
                blocking=True,
            )
            await asyncio.sleep(1)
        if before_turn_on is not None and not await before_turn_on():
            return False
        if authorize_write is not None and not authorize_write():
            return False
        if on_start_dispatch is not None:
            on_start_dispatch()
        await hass.services.async_call(
            domain,
            "turn_on",
            {"entity_id": entity_id},
            blocking=True,
        )
        return True
    except Exception as err:
        _LOGGER.error("Generic charger start failed via %s: %s", entity_id, err)
        _record_manual_generic_failure(manual_failure, "switch_service", entity_id)
        return False


# Cloud-backed HA entities can lag an accepted start by tens of seconds.
# Keep the request pending without replaying it or publishing a managed session.
_GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS = 60
_GENERIC_START_CONFIRMATION_POLL_SECONDS = 1
_GENERIC_ACTIVE_POWER_EPSILON_KW = 0.05


def _shared_generic_automatic_start(params: Mapping[str, Any]) -> bool:
    from .ev_ownership import owner_family

    return bool(
        params.get("charger_type") == "generic"
        and params.get("shared_loadpoint_binding")
        and owner_family(params.get("owner_mode") or params.get("dynamic_mode")) != "manual"
    )


def _generic_start_feedback_configured(params: Mapping[str, Any]) -> bool:
    return any(str(params.get(key) or "").strip().startswith("sensor.")
               for key in ("charger_power_entity", "charger_status_entity"))


def _generic_start_confirmation_evidence(
    hass: HomeAssistant,
    params: Dict[str, Any],
    command_started_at: datetime,
    *, start_receipt: dict | None = None,
) -> list[str]:
    """Return fresh Generic charger state/power evidence after a start."""
    if _shared_generic_automatic_start(params):
        from .external_session_reconciler import generic_start_observation_from_hass
        from .shared_start_receipt import generic_receipt_observation

        observation = (generic_receipt_observation(hass, start_receipt) if start_receipt is not None
                       else generic_start_observation_from_hass(hass, params, command_started_at))
        if observation.charging is not True:
            return []
        if observation.power_kw is not None:
            return [f"{params['charger_power_entity']}={observation.power_kw:.2f}kW"]
        return [f"{params['charger_status_entity']}=charging"]

    evidence: list[str] = []

    def report_at(state):
        reported = getattr(state, "last_reported", None)
        return reported or getattr(state, "last_updated", None) or getattr(state, "last_changed", None)

    status_entity = str(params.get("charger_status_entity") or "").strip()
    if status_entity:
        status = hass.states.get(status_entity)
        status_value = str(getattr(status, "state", "") or "").strip().lower()
        status_updated_at = report_at(status)
        if (
            status_value == "charging"
            and _datetime_is_after(status_updated_at, command_started_at)
        ):
            evidence.append(f"{status_entity}=charging")

    power_entity = str(params.get("charger_power_entity") or "").strip()
    if power_entity:
        power_state = hass.states.get(power_entity)
        power_kw, available = _power_state_kw_reading(power_state)
        power_updated_at = report_at(power_state)
        if (
            available
            and power_kw > _GENERIC_ACTIVE_POWER_EPSILON_KW
            and _datetime_is_after(power_updated_at, command_started_at)
        ):
            evidence.append(f"{power_entity}={power_kw:.2f}kW")

    return evidence


async def _wait_for_generic_physical_start(
    hass: HomeAssistant,
    params: Dict[str, Any],
    command_started_at: datetime,
    *, start_receipt: dict | None = None,
) -> tuple[bool, str]:
    """Require fresh Generic charger status or measured power after start."""
    if not (
        str(params.get("charger_status_entity") or "").strip()
        or str(params.get("charger_power_entity") or "").strip()
    ):
        return False, "no Generic charger status or power readback entity is configured"

    timeout_seconds = params.get(
        "_generic_start_confirmation_timeout_seconds",
        _GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS,
    )
    try:
        timeout_seconds = max(0.0, float(timeout_seconds))
    except (TypeError, ValueError):
        timeout_seconds = _GENERIC_START_CONFIRMATION_TIMEOUT_SECONDS

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        if (params.get("_generic_pending_start") or {}).get("cancelled"):
            return False, "Generic charger start was cancelled by a stop request"
        evidence = _generic_start_confirmation_evidence(
            hass,
            params,
            command_started_at,
            start_receipt=start_receipt,
        )
        if evidence:
            return True, ", ".join(sorted(evidence))

        remaining = deadline - loop.time()
        if remaining <= 0:
            return False, "no fresh charging state or positive power readback"
        await asyncio.sleep(
            min(_GENERIC_START_CONFIRMATION_POLL_SECONDS, remaining)
        )


def _tesla_entity_max_fallback_amps(
    requested_amps: int,
    entity_min: int,
    entity_max: int,
    *,
    allow_stale_entity_max_override: bool,
    configured_max_amps: Optional[int],
) -> Optional[int]:
    """Return a lower entity-max fallback after a stale-max override is rejected."""
    if (
        not allow_stale_entity_max_override
        or configured_max_amps is None
        or entity_max <= 0
        or configured_max_amps <= entity_max
    ):
        return None

    fallback_amps = max(entity_min, entity_max)
    if requested_amps <= fallback_amps:
        return None

    return fallback_amps


def _mark_api_credits_exhausted(api_name: str = "teslemetry") -> None:
    """Mark that API credits are exhausted, triggering cooldown."""
    _api_credit_exhausted[api_name] = datetime.now()
    _LOGGER.warning(
        f"🚫 {api_name.title()} API credits exhausted. "
        f"Commands will be blocked for {API_CREDIT_COOLDOWN_MINUTES} minutes. "
        f"Please top up your API credits."
    )


def _is_api_credit_available(api_name: str = "teslemetry") -> bool:
    """Check if API credits are available (not in cooldown period)."""
    if api_name not in _api_credit_exhausted:
        return True

    exhausted_at = _api_credit_exhausted[api_name]
    cooldown_end = exhausted_at + timedelta(minutes=API_CREDIT_COOLDOWN_MINUTES)

    if datetime.now() >= cooldown_end:
        # Cooldown expired, clear the exhaustion flag
        del _api_credit_exhausted[api_name]
        _LOGGER.info(f"✅ {api_name.title()} API credit cooldown expired, retrying commands")
        return True

    remaining = (cooldown_end - datetime.now()).total_seconds() / 60
    _LOGGER.debug(
        f"🚫 {api_name.title()} API credits exhausted, {remaining:.1f} minutes remaining in cooldown"
    )
    return False


def _coerce_positive_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Return a positive integer from user/config input, or default when invalid."""
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


def _coerce_positive_float(value: Any) -> Optional[float]:
    """Return a positive float from user/config input, or None when invalid."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _kw_from_power_state(state: Any) -> float:
    """Return a power state as kW, accepting W or kW entities."""
    power_kw, _available = _power_state_kw_reading(state)
    return power_kw


def _power_state_kw_reading(state: Any) -> tuple[float, bool]:
    """Return ``(kW, available)`` without conflating numeric zero and missing."""
    raw_state = getattr(state, "state", None) if state else None
    if raw_state is None or raw_state in ("unknown", "unavailable", ""):
        return 0.0, False
    try:
        power = float(raw_state)
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(power):
        return 0.0, False

    unit = str((getattr(state, "attributes", {}) or {}).get("unit_of_measurement", "")).strip().lower()
    if unit in ("w", "watt", "watts"):
        return max(0.0, power / 1000.0), True
    if unit in ("kw", "kilowatt", "kilowatts"):
        return max(0.0, power), True
    return max(0.0, power / 1000.0 if abs(power) > 100 else power), True


def _is_sigenergy(config_entry: ConfigEntry) -> bool:
    """Check if this is a Sigenergy system."""
    from ..const import CONF_SIGENERGY_STATION_ID
    return bool(config_entry.data.get(CONF_SIGENERGY_STATION_ID))


def _is_tesla_battery(config_entry: ConfigEntry) -> bool:
    """Return whether the home battery is Tesla, including legacy entries."""
    from ..const import CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA

    data = getattr(config_entry, "data", {}) or {}
    options = getattr(config_entry, "options", {}) or {}
    return (
        options.get(
            CONF_BATTERY_SYSTEM,
            data.get(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA),
        )
        == BATTERY_SYSTEM_TESLA
    )


def _sigenergy_native_control_active(config_entry: ConfigEntry) -> bool:
    """Return True when Sigenergy native/VPP control should own dispatch."""
    from ..const import (
        CONF_MONITORING_MODE,
        CONF_OPTIMIZATION_ENABLED,
        CONF_OPTIMIZATION_PROVIDER,
        OPT_PROVIDER_NATIVE,
        OPT_PROVIDER_POWERSYNC,
    )

    if not _is_sigenergy(config_entry):
        return False
    if config_entry.options.get(
        CONF_MONITORING_MODE,
        config_entry.data.get(CONF_MONITORING_MODE, False),
    ):
        return True
    optimization_provider = config_entry.options.get(
        CONF_OPTIMIZATION_PROVIDER,
        config_entry.data.get(CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE),
    )
    optimization_enabled = config_entry.options.get(
        CONF_OPTIMIZATION_ENABLED,
        config_entry.data.get(
            CONF_OPTIMIZATION_ENABLED,
            optimization_provider == OPT_PROVIDER_POWERSYNC,
        ),
    )
    return (
        optimization_provider != OPT_PROVIDER_POWERSYNC
        or not bool(optimization_enabled)
    )


def _coerce_percent(value: Any) -> Optional[int]:
    """Return a 0-100 percent integer from coordinator/entity values."""
    if value in (None, "", "unknown", "unavailable"):
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if 0 < percent <= 1:
        percent *= 100
    return max(0, min(100, int(round(percent))))


def _tesla_preserve_reserve_percent(current_soc: int) -> int:
    """Map current SOC to a Tesla-valid reserve value for preserve-charge."""
    if current_soc >= 99:
        return 100
    if current_soc > 80:
        return 80
    return max(0, current_soc)


def _get_current_home_battery_soc(hass: HomeAssistant, config_entry: ConfigEntry) -> Optional[int]:
    """Resolve the current home battery SOC from runtime coordinators or HA states."""
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})

    for key in (
        "tesla_coordinator",
        "powerwall_local_coordinator",
        "sigenergy_coordinator",
        "sungrow_coordinator",
        "foxess_coordinator",
        "goodwe_coordinator",
    ):
        coord = entry_data.get(key)
        data = getattr(coord, "data", None)
        if isinstance(data, dict):
            for data_key in ("battery_level", "percentage_charged", "battery_soc"):
                percent = _coerce_percent(data.get(data_key))
                if percent is not None:
                    return percent

    local_runtime = entry_data.get("powerwall_local")
    local_coord = local_runtime.get("coordinator") if isinstance(local_runtime, dict) else None
    local_data = getattr(local_coord, "data", None)
    if isinstance(local_data, dict):
        for data_key in ("battery_level", "percentage_charged", "battery_soc"):
            percent = _coerce_percent(local_data.get(data_key))
            if percent is not None:
                return percent

    states = getattr(hass, "states", None)
    if states is not None:
        for entity_id in (
            "sensor.power_sync_battery_level",
            "sensor.power_sync_tesla_battery_level",
        ):
            state = states.get(entity_id)
            percent = _coerce_percent(getattr(state, "state", None))
            if percent is not None:
                return percent

    return None


async def _get_tesla_ev_entity(
    hass: HomeAssistant,
    entity_pattern: str,
    vehicle_vin: Optional[str] = None,
    *,
    warn_on_missing: bool = True,
) -> Optional[str]:
    """
    Find a Tesla EV entity by pattern.

    Args:
        hass: Home Assistant instance
        entity_pattern: Pattern to match (e.g., "button.*charge_start", "number.*charge_limit")
        vehicle_vin: Optional VIN to filter by specific vehicle
        warn_on_missing: Log missing entities as warnings for required command
            paths; use debug for optional telemetry probes.

    Returns:
        Entity ID if found, None otherwise
    """
    import re

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    def _device_name(device: Any) -> str:
        """Return a registry device label without requiring optional metadata."""
        return str(getattr(device, "name", None) or getattr(device, "id", "unknown"))

    def _device_id(device: Any) -> Optional[str]:
        """Return a registry device ID when the registry object exposes one."""
        value = getattr(device, "id", None)
        return str(value) if value else None

    # EV-specific entity patterns that only vehicles have (not energy products)
    ev_entity_markers = [
        r"button\..*_charge",  # charge_start, force_data_update
        r"switch\..*(?<!dis)charge(?:_\d+)?$",  # charger switch
        r"number\..*_charge_limit",  # charge limit
        r"number\..*_charging_amps",  # charging amps
        r"sensor\..*_battery_level$",  # vehicle battery (not Powerwall)
        r"device_tracker\.",  # vehicle location
    ]
    ev_marker_patterns = [re.compile(p, re.IGNORECASE) for p in ev_entity_markers]

    def _device_has_ev_entities(device_id: str) -> bool:
        """Check if device has EV-specific entities."""
        for entity in entity_registry.entities.values():
            if getattr(entity, "disabled_by", None):
                continue
            if entity.device_id == device_id:
                for marker in ev_marker_patterns:
                    if marker.search(entity.entity_id):
                        return True
        return False

    # Find devices from Tesla integrations
    tesla_devices = []
    all_domains_found = set()
    all_tesla_domain_devices = []  # Track all devices from Tesla domains

    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            # Use index access instead of tuple unpacking (identifiers can have >2 values)
            if len(identifier) < 2:
                continue
            domain = identifier[0]
            identifier_value = identifier[1]
            all_domains_found.add(domain)
            if domain in TESLA_EV_INTEGRATIONS:
                id_str = str(identifier_value)
                id_len = len(id_str)
                is_all_digit = id_str.isdigit()
                _LOGGER.debug(f"Tesla domain device: {_device_name(device)}, domain={domain}, id={id_str}, len={id_len}, all_digit={is_all_digit}")

                all_tesla_domain_devices.append((device, domain, id_str))

                # Check if it's a vehicle (VIN is 17 chars, not all numeric)
                if id_len == 17 and not is_all_digit:
                    if vehicle_vin is None or id_str == vehicle_vin:
                        tesla_devices.append(device)
                        _LOGGER.info(f"Found Tesla EV vehicle by VIN: {_device_name(device)}, VIN: {id_str}")
                        break
                    else:
                        _LOGGER.debug(f"Tesla device VIN format OK but doesn't match filter: {_device_name(device)}, VIN={id_str}, filter={vehicle_vin}")
                else:
                    _LOGGER.debug(f"Tesla device skipped VIN check (not VIN format): {_device_name(device)}, id={id_str} (len={id_len}, all_digit={is_all_digit})")

    # Fallback only when no explicit vehicle was requested. An explicit VIN or
    # BLE pseudo-id must never degrade to an arbitrary Tesla-domain device.
    if not tesla_devices and all_tesla_domain_devices and vehicle_vin is None:
        _LOGGER.debug(f"No VIN-based devices found, checking {len(all_tesla_domain_devices)} Tesla domain devices for EV entities")
        for device, domain, id_str in all_tesla_domain_devices:
            device_id = _device_id(device)
            if device_id and _device_has_ev_entities(device_id):
                tesla_devices.append(device)
                _LOGGER.info(f"Found Tesla EV device by entity detection: {_device_name(device)}, domain={domain}, id={id_str}")
                break

    if not tesla_devices:
        log_missing = _LOGGER.warning if warn_on_missing else _LOGGER.debug
        log_missing(f"No Tesla EV devices found. Looking for domains {TESLA_EV_INTEGRATIONS}, found domains: {sorted(all_domains_found)}")
        if all_tesla_domain_devices:
            log_missing(f"Found {len(all_tesla_domain_devices)} Tesla domain devices but none matched VIN format or had EV entities:")
            for device, domain, id_str in all_tesla_domain_devices[:5]:
                log_missing(f"  - {_device_name(device)}: domain={domain}, id={id_str}")
        return None

    # A vehicle can be exposed by more than one Tesla integration at once. Do
    # not blindly use the first registry device: an old/re-authentication-needed
    # integration can retain the same VIN while all of its command entities are
    # unavailable, masking a healthy provider registered later.
    pattern = re.compile(entity_pattern, re.IGNORECASE)
    health_patterns = [
        (
            re.compile(r"switch\..*(?<!dis)charge(?:_\d+)?$", re.IGNORECASE),
            100,
        ),
        (
            re.compile(
                r"number\..*_(charge_limit|charging_amps|charge_current)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            10,
        ),
        (
            re.compile(
                r"binary_sensor\..*_(status|asleep|online|charge_cable|charger)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            5,
        ),
        (
            re.compile(
                r"sensor\..*_(battery_level|charging_state|charging)(?:_\d+)?$",
                re.IGNORECASE,
            ),
            1,
        ),
    ]

    def _has_usable_state(entity_id: str) -> bool:
        state = hass.states.get(entity_id)
        if state is None:
            return False
        return str(state.state or "").strip().lower() not in {
            "",
            "none",
            "unknown",
            "unavailable",
        }

    entities_by_device: dict[str, list[str]] = {}
    for device in tesla_devices:
        device_id = _device_id(device)
        if device_id:
            entities_by_device[device_id] = []
    for entity in entity_registry.entities.values():
        if getattr(entity, "disabled_by", None):
            continue
        if entity.device_id in entities_by_device:
            entities_by_device[entity.device_id].append(entity.entity_id)

    candidates: list[tuple[int, int, int, int, Any, str]] = []
    for registry_index, device in enumerate(tesla_devices):
        device_id = _device_id(device)
        device_entities = entities_by_device.get(device_id or "", [])
        matching_entities = [
            entity_id for entity_id in device_entities if pattern.match(entity_id)
        ]
        if not matching_entities:
            continue

        # Score only EV readiness/control signals, not every cached telemetry
        # entity. This makes an asleep-but-connected provider usable while an
        # integration whose entities are all unknown/unavailable loses.
        health_score = sum(
            weight
            for entity_id in device_entities
            if _has_usable_state(entity_id)
            for marker, weight in health_patterns
            if marker.match(entity_id)
        )
        matching_entity = max(
            matching_entities,
            key=lambda entity_id: (
                int(
                    str(getattr(hass.states.get(entity_id), "state", "") or "")
                    .strip()
                    .lower()
                    == "charging"
                ),
                int(_has_usable_state(entity_id)),
            ),
        )
        # Button states are timestamps/unknown rather than availability signals,
        # so choose their provider from sibling control health. For stateful
        # command/telemetry entities, a usable direct match is decisive.
        matching_usable = int(
            not matching_entity.startswith("button.")
            and _has_usable_state(matching_entity)
        )
        matching_active = int(
            str(getattr(hass.states.get(matching_entity), "state", "") or "")
            .strip()
            .lower()
            == "charging"
        )
        candidates.append(
            (
                matching_active,
                matching_usable,
                health_score,
                -registry_index,
                device,
                matching_entity,
            )
        )

    if candidates:
        (
            _matching_active,
            _matching_usable,
            health_score,
            _index,
            target_device,
            matching_entity,
        ) = max(
            candidates, key=lambda candidate: candidate[:4]
        )
        if len(candidates) > 1:
            _LOGGER.info(
                "Selected Tesla EV provider device %s for %s from %d VIN-matching "
                "devices (health score %d)",
                _device_name(target_device),
                matching_entity,
                len(candidates),
                health_score,
            )
        else:
            _LOGGER.debug(
                "Found Tesla EV device: %s (id: %s)",
                _device_name(target_device),
                _device_id(target_device),
            )
        _LOGGER.debug("Found matching entity: %s", matching_entity)
        return matching_entity

    log_missing = _LOGGER.warning if warn_on_missing else _LOGGER.debug
    log_missing(f"No entity matching pattern '{entity_pattern}' found for Tesla EV")
    available_entities = [
        entity_id
        for device_entities in entities_by_device.values()
        for entity_id in device_entities
    ]
    if available_entities:
        _LOGGER.debug(
            "Available entities for VIN-matching devices: %s",
            available_entities[:20],
        )
    return None


def _get_vehicle_name_from_vin(hass: HomeAssistant, vehicle_vin: str) -> str:
    """
    Look up the friendly name of a Tesla vehicle from its VIN.

    Args:
        hass: Home Assistant instance
        vehicle_vin: The vehicle's VIN

    Returns:
        The vehicle's friendly name (e.g., "PRIMARY EV") or a truncated VIN if not found
    """
    device_registry = dr.async_get(hass)

    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            if len(identifier) < 2:
                continue
            domain = identifier[0]
            identifier_value = identifier[1]
            if domain in TESLA_EV_INTEGRATIONS:
                id_str = str(identifier_value)
                # VIN is 17 chars, not all numeric
                if len(id_str) == 17 and not id_str.isdigit():
                    if id_str == vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
                        return device.name or id_str[:8]

    return ""


_TESLA_NON_CHARGING_STATES = frozenset(
    {
        "complete",
        "disconnected",
        "not_plugged_in",
        "stopped",
        "unplugged",
    }
)
_TESLA_RESTART_TELEMETRY_GRACE_SECONDS = 90
_TESLA_DYNAMIC_RESTART_RETRY_SECONDS = 300
# Cloud-backed Tesla providers can acknowledge the start command before their
# charging-state and measured-draw entities catch up. Production telemetry has
# shown the physical transition arriving just after the old 90-second cutoff,
# at which point the compensating stop cancelled a valid deadline charge. Keep
# the VIN-scoped state-plus-draw requirement, but allow that telemetry to settle.
_TESLA_START_CONFIRMATION_TIMEOUT_SECONDS = 150
_TESLA_START_CONFIRMATION_POLL_SECONDS = 5


def _get_tesla_charging_state(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    entity_id: Optional[str] = None,
) -> Optional[str]:
    """Return a usable Tesla charging state for one VIN, when exposed by HA."""
    import re

    entity_id = str(entity_id or "").strip()
    if entity_id:
        state = hass.states.get(entity_id)
        value = str(getattr(state, "state", "") or "").strip().lower()
        if state is not None and value not in {"", "unknown", "unavailable", "none"}:
            return value

    if not vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
        return None

    if vehicle_vin.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        state = get_tesla_ble_charging_state(hass, vehicle_vin[4:])
        value = str(getattr(state, "state", "") or "").strip().lower()
        return value if value not in {"", "unknown", "unavailable", "none"} else None

    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match or match.group(1).upper() != str(vehicle_vin).upper():
            continue
        value = str(state.state or "").strip().lower()
        if value and value not in {"unknown", "unavailable", "none"}:
            return value
    return None


def _get_tesla_charging_state_changed_at(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    entity_id: Optional[str] = None,
) -> Optional[datetime]:
    """Return when the usable VIN-scoped Tesla charging state last changed."""
    import re

    entity_id = str(entity_id or "").strip()
    if entity_id:
        state = hass.states.get(entity_id)
        value = str(getattr(state, "state", "") or "").strip().lower()
        changed_at = getattr(state, "last_changed", None)
        if (
            state is not None
            and value not in {"", "unknown", "unavailable", "none"}
            and isinstance(changed_at, datetime)
        ):
            return changed_at

    if not vehicle_vin or vehicle_vin == DEFAULT_VEHICLE_ID:
        return None

    if vehicle_vin.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        state = get_tesla_ble_charging_state(hass, vehicle_vin[4:])
        changed_at = getattr(state, "last_changed", None)
        return changed_at if isinstance(changed_at, datetime) else None

    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match or match.group(1).upper() != str(vehicle_vin).upper():
            continue
        value = str(state.state or "").strip().lower()
        changed_at = getattr(state, "last_changed", None)
        if (
            value
            and value not in {"unknown", "unavailable", "none"}
            and isinstance(changed_at, datetime)
        ):
            return changed_at
    return None


def _datetime_is_after(candidate: Optional[datetime], reference: Any) -> bool:
    """Compare HA timestamps without allowing mixed-awareness errors."""
    if not isinstance(candidate, datetime) or not isinstance(reference, datetime):
        return False
    if (candidate.tzinfo is None) != (reference.tzinfo is None):
        return False
    return candidate > reference


def _tesla_restart_telemetry_pending(state: Dict[str, Any]) -> bool:
    """Keep commanded load during the short lag after a physical restart."""
    started_at = state.get("last_start_command_at")
    if not isinstance(started_at, datetime):
        return False
    now = datetime.now(started_at.tzinfo) if started_at.tzinfo else datetime.now()
    return (
        now - started_at
    ).total_seconds() < _TESLA_RESTART_TELEMETRY_GRACE_SECONDS


def _tesla_dynamic_restart_due(state: Dict[str, Any]) -> bool:
    """Bound retries after an owned Tesla session stops unexpectedly."""
    attempted_at = state.get("last_physical_restart_attempt_at")
    if not isinstance(attempted_at, datetime):
        return True
    now = (
        datetime.now(attempted_at.tzinfo)
        if attempted_at.tzinfo
        else datetime.now()
    )
    return (
        now - attempted_at
    ).total_seconds() >= _TESLA_DYNAMIC_RESTART_RETRY_SECONDS


async def _reconcile_stopped_smart_schedule_tesla(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: Dict[str, Any],
) -> bool:
    """Replace stale commanded current with fresh stopped/zero-A telemetry."""
    params = state.get("params") or {}
    current_amps = int(state.get("current_amps", 0) or 0)
    if (
        params.get("charger_type", "tesla") != "tesla"
        or params.get("owner_mode") != "smart_schedule"
        or current_amps <= 0
        or _tesla_restart_telemetry_pending(state)
    ):
        return False

    if vehicle_id.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charging_state

        charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
        if not is_current_ev_power_observation(
            getattr(charging, "last_reported", None)
            or getattr(charging, "last_updated", None)
        ):
            return False

    observed_amps = await _observed_owned_charge_amps(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    charging_state = _get_tesla_charging_state(
        hass,
        vehicle_id,
        (
            params.get("tesla_charging_state_entity")
            or params.get("charger_status_entity")
        ),
    )
    if observed_amps is None or observed_amps > 0.5 or charging_state != "stopped":
        return False

    state["physical_restart_required"] = True
    state["current_amps"] = 0
    state["target_amps"] = 0
    state["charging_started"] = False
    _LOGGER.warning(
        "Dynamic EV: Tesla %s reports stopped at %.1fA while the Smart "
        "Schedule controller still holds a %sA command; restarting the "
        "active deadline session",
        vehicle_id,
        observed_amps,
        current_amps,
    )
    return True


def _tesla_start_confirmation_entity_ids(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
) -> set[str]:
    """Return only telemetry entities associated with one Tesla loadpoint."""
    # Do not trust a caller-supplied state/power entity here. Confirmation is
    # safety-sensitive and must come from a registry-proven VIN device or the
    # BLE bridge explicitly paired to this VIN.
    entity_ids: set[str] = set()

    normalized_vin = str(vehicle_vin or "").upper()
    if len(normalized_vin) == 17 and normalized_vin.isalnum():
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        for device in iter_device_entries(device_registry):
            if not any(
                len(identifier) >= 2
                and identifier[0] in TESLA_EV_INTEGRATIONS
                and str(identifier[1]).upper() == normalized_vin
                for identifier in getattr(device, "identifiers", set())
            ):
                continue
            entity_ids.update(
                entity.entity_id
                for entity in entity_registry.entities.values()
                if entity.device_id == device.id
            )

    paired_prefix = _resolve_ble_prefix_for_vehicle(
        hass,
        config_entry,
        vehicle_vin,
    )
    if paired_prefix:
        entity_ids.update(
            {
                f"sensor.{paired_prefix}_charging_state",
                f"sensor.{paired_prefix}_charging",
                f"sensor.{paired_prefix}_charge_current",
                f"sensor.{paired_prefix}_charger_current",
                f"sensor.{paired_prefix}_charger_actual_current",
                f"sensor.{paired_prefix}_charge_power",
                f"sensor.{paired_prefix}_charger_power",
            }
        )
    return entity_ids


def _tesla_physical_charging_snapshot(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
    *,
    updated_after: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read VIN-scoped physical charging evidence, excluding control limits."""
    charging_observations: list[tuple[Optional[datetime], str, bool]] = []
    measurements: set[str] = set()
    fresh_measurements: set[str] = set()
    direct_measurements: set[str] = set()
    fresh_direct_measurements: set[str] = set()

    for entity_id in _tesla_start_confirmation_entity_ids(
        hass,
        config_entry,
        vehicle_vin,
        params,
    ):
        state = hass.states.get(entity_id)
        if state is None:
            continue
        value = str(getattr(state, "state", "") or "").strip().lower()
        if value in {"", "unknown", "unavailable", "none"}:
            continue
        entity_id_lower = entity_id.lower()
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charging|charging_state|charge_state)(?:_\d+)?$",
            entity_id_lower,
        ):
            updated_at = getattr(state, "last_updated", None) or getattr(
                state,
                "last_changed",
                None,
            )
            charging_observations.append(
                (updated_at, entity_id, value == "charging")
            )
            continue

        measurement = None
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_current|charge_current|charging_current|"
            r"charger_actual_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            current = _coerce_positive_float(value)
            if current is not None and current > 0.5:
                measurement = f"{entity_id}={current:.1f}A"
        elif entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_power|charge_power|charging_power)(?:_\d+)?$",
            entity_id_lower,
        ):
            power_kw, available = _power_state_kw_reading(state)
            if available and power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
                measurement = f"{entity_id}={power_kw:.2f}kW"

        if measurement is None:
            continue
        measurements.add(measurement)
        updated_at = getattr(state, "last_updated", None) or getattr(
            state,
            "last_changed",
            None,
        )
        if updated_after is not None and _datetime_is_after(
            updated_at,
            updated_after,
        ):
            fresh_measurements.add(measurement)

    # Tesla's energy coordinator exposes Wall Connector readings by exact
    # physical vehicle key. This is stronger start evidence than a lagging
    # cloud charging-state sensor, but only when the sample is typed as power,
    # is attributable to this exact VIN, exceeds viable charging draw, and was
    # observed after the command. VIN-less connector totals are deliberately
    # excluded from this safety-sensitive gate.
    normalized_vin_key = re.sub(
        r"[^a-z0-9]+",
        "",
        str(vehicle_vin or "").lower(),
    )
    if len(normalized_vin_key) == 17:
        entry_data = (
            getattr(hass, "data", {})
            .get(DOMAIN, {})
            .get(config_entry.entry_id, {})
        )
        coordinator = entry_data.get("tesla_coordinator")
        coordinator_data = getattr(coordinator, "data", None)
        if isinstance(coordinator_data, Mapping):
            physical_key = f"vehicle:{normalized_vin_key}"
            power_by_key = coordinator_data.get(
                "ev_power_fallback_by_physical_key"
            )
            if isinstance(power_by_key, Mapping) and physical_key in power_by_key:
                try:
                    direct_power_kw = float(power_by_key[physical_key])
                except (TypeError, ValueError, OverflowError):
                    direct_power_kw = -1.0
                if (
                    math.isfinite(direct_power_kw)
                    and direct_power_kw
                    >= TESLA_MIN_CONFIRMED_CHARGING_POWER_KW
                ):
                    measurement = (
                        f"tesla_coordinator:{physical_key}="
                        f"{direct_power_kw:.2f}kW"
                    )
                    measurements.add(measurement)
                    direct_measurements.add(measurement)
                    if updated_after is not None and _datetime_is_after(
                        coordinator_data.get("last_update"),
                        updated_after,
                    ):
                        fresh_measurements.add(measurement)
                        fresh_direct_measurements.add(measurement)

    # Fleet, Teslemetry, and a paired BLE bridge can all publish the same
    # vehicle's charging state at different cadences.  Treating those values
    # as a boolean OR lets an older cloud "charging" sample overrule a newer
    # local/BLE "stopped" sample.  A Smart Schedule restart then incorrectly
    # recovers an already-stopped car without sending a physical start command.
    # Prefer the newest usable observation; if providers updated inside the
    # existing connection-conflict window disagree, fail closed and require
    # the normal confirmed-start path.
    timestamped_observations = [
        observation
        for observation in charging_observations
        if isinstance(observation[0], datetime)
    ]
    if timestamped_observations:
        def _observation_timestamp(
            observation: tuple[Optional[datetime], str, bool],
        ) -> float:
            observed_at = observation[0]
            assert isinstance(observed_at, datetime)
            try:
                return observed_at.timestamp()
            except (OSError, OverflowError, ValueError):
                return float("-inf")

        newest_timestamp = max(
            _observation_timestamp(observation)
            for observation in timestamped_observations
        )
        newest_observations = [
            observation
            for observation in timestamped_observations
            if (
                newest_timestamp - _observation_timestamp(observation)
                < TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
            )
        ]
        charging = bool(newest_observations) and all(
            observation[2] for observation in newest_observations
        )
    else:
        # Lightweight test doubles and legacy HA states may omit timestamps.
        # Preserve the single-source behavior, while still refusing an exact
        # same-snapshot disagreement.
        charging = bool(charging_observations) and all(
            observation[2] for observation in charging_observations
        )

    return {
        "charging": charging,
        "measurements": frozenset(measurements),
        "fresh_measurements": frozenset(fresh_measurements),
        "direct_measurements": frozenset(direct_measurements),
        "fresh_direct_measurements": frozenset(fresh_direct_measurements),
    }


async def _wait_for_tesla_physical_start(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: str,
    params: Dict[str, Any],
    baseline: Dict[str, Any],
    command_started_at: datetime,
    *,
    timeout_seconds: int = _TESLA_START_CONFIRMATION_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Wait for fresh VIN-scoped charging state plus measured draw."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, timeout_seconds)
    while True:
        snapshot = _tesla_physical_charging_snapshot(
            hass,
            config_entry,
            vehicle_vin,
            params,
            updated_after=command_started_at,
        )
        measurement_appeared = bool(
            snapshot["measurements"] - baseline.get("measurements", frozenset())
        )
        measurement_refreshed = bool(snapshot["fresh_measurements"])
        direct_physical_confirmation = bool(
            snapshot.get("fresh_direct_measurements", frozenset())
        )
        if (
            direct_physical_confirmation
            or (
                snapshot["charging"]
                and snapshot["measurements"]
                and (
                    measurement_appeared
                    or measurement_refreshed
                )
            )
        ):
            evidence_set = (
                snapshot.get("fresh_direct_measurements", frozenset())
                if direct_physical_confirmation
                else snapshot["measurements"]
            )
            evidence = ", ".join(sorted(evidence_set))
            return True, evidence

        remaining = deadline - loop.time()
        if remaining <= 0:
            return False, (
                "no fresh VIN-scoped charging state and measured draw or "
                "fresh exact-VIN Wall Connector charging power"
            )
        await asyncio.sleep(
            min(_TESLA_START_CONFIRMATION_POLL_SECONDS, remaining)
        )


def _effective_ev_power_kw(
    commanded_power_kw: float,
    observed_power_kw: float,
    observed_power_available: bool,
    *,
    charging_state: Optional[str] = None,
    restart_telemetry_pending: bool = False,
) -> float:
    """Resolve the EV load used for surplus accounting.

    A usable positive meter reading is the best representation of the load
    after the short post-restart grace. During that grace, retain the larger
    of the command and reading while telemetry catches up. A prior command is
    otherwise only a fallback when the meter has no numeric value. An explicit
    stopped Tesla with an available numeric zero remains a safe exception.
    """
    try:
        commanded_kw = max(0.0, float(commanded_power_kw))
    except (TypeError, ValueError):
        commanded_kw = 0.0
    try:
        observed_kw = max(0.0, float(observed_power_kw))
    except (TypeError, ValueError):
        observed_kw = 0.0

    if restart_telemetry_pending:
        return max(commanded_kw, observed_kw)

    if observed_power_available and observed_kw > _ACTIVE_EV_POWER_EPSILON_KW:
        return observed_kw

    if (
        observed_power_available
        and observed_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and charging_state in _TESLA_NON_CHARGING_STATES
        and not restart_telemetry_pending
    ):
        return 0.0

    return commanded_kw


async def _is_vehicle_charge_complete(
    hass: HomeAssistant,
    vehicle_vin: str,
    charging_state_entity: Optional[str] = None,
) -> bool:
    """Return whether exact-VIN Tesla telemetry says it reached its target.

    Tesla Fleet entity IDs are based on the device name, not necessarily the
    VIN.  Prefer a previously resolved state entity, then bind through the
    VIN's device registry entry before retaining the legacy VIN-prefix probe.
    """
    state = _get_tesla_charging_state(hass, vehicle_vin, charging_state_entity)
    if state is None:
        charging_state_entity = await _get_tesla_ev_entity(
            hass,
            r"sensor\..*(charging_state|charging)(?:_\d+)?$",
            vehicle_vin,
            warn_on_missing=False,
        )
        state = _get_tesla_charging_state(hass, vehicle_vin, charging_state_entity)
    return state == "complete"


def _dynamic_ev_soc_vehicle_vin(vehicle_id: str, params: Dict[str, Any]) -> Optional[str]:
    """Return the VIN/vehicle identifier to use for dynamic EV SOC lookups."""
    return (
        params.get("vehicle_vin")
        or params.get("vehicle_id")
        or (vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None)
    )


async def _get_dynamic_ev_battery_level(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[float]:
    """Return current EV SOC for dynamic charging when available."""
    try:
        from .ev_charging_planner import get_ev_battery_level
    except (ImportError, AttributeError) as err:
        _LOGGER.debug("Dynamic EV: could not import EV battery lookup: %s", err)
        return None

    try:
        soc = await get_ev_battery_level(
            hass,
            config_entry,
            _dynamic_ev_soc_vehicle_vin(vehicle_id, params),
        )
    except Exception as err:
        _LOGGER.debug("Dynamic EV: could not read EV battery level: %s", err)
        return None

    if soc is None:
        return None

    try:
        return float(soc)
    except (TypeError, ValueError):
        return None


async def _ev_session_soc(hass, config_entry, vehicle_id: str, params: dict) -> int | None:
    """Use the identified EV's SoC, never the home battery's site telemetry."""
    if _dynamic_ev_soc_vehicle_vin(vehicle_id, params) in (None, DEFAULT_VEHICLE_ID):
        return None
    # The planner's legacy lookup prefers Generic SoC globally; it cannot
    # identify a non-Generic car when a Generic charger is also configured.
    from ..const import CONF_GENERIC_CHARGER_ENABLED
    options = {**config_entry.data, **config_entry.options}
    if options.get(CONF_GENERIC_CHARGER_ENABLED) and params.get("charger_type") != "generic":
        return None
    level = await _get_dynamic_ev_battery_level(hass, config_entry, vehicle_id, params)
    return int(level) if level is not None and math.isfinite(level) and 0 <= level <= 100 else None


def _solar_surplus_target_soc(hass, config_entry, vehicle_id, params) -> int | None:
    """Return standalone Solar's ceiling; shared EVs do not inherit Smart's target."""
    from .shared_loadpoint import binding_for_entry

    mode = params.get("owner_mode") or params.get("dynamic_mode")
    charger = params.get("charger_type")
    if mode != "solar_surplus" or charger not in ("generic", "sigenergy"):
        return None
    if charger == "sigenergy" and (
        params.get("sigenergy_charger_type") or config_entry.options.get(
            "sigenergy_charger_type", config_entry.data.get("sigenergy_charger_type", "evac")
        )
    ) != "evac":
        return None
    if binding_for_entry(config_entry) is not None:
        return FULL_EV_SOC
    return _enabled_smart_target_soc(hass, config_entry, vehicle_id)


def _enabled_smart_target_soc(hass, config_entry, vehicle_id) -> int | None:
    executor = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("auto_schedule_executor")
    read_target = getattr(executor, "enabled_target_soc", None)
    return read_target(vehicle_id) if read_target is not None else None


_SOLAR_TARGET_SOC_UNAVAILABLE = "EV battery level unavailable for Solar Surplus ceiling"


def _solar_target_reason_for_soc(soc: float | None, target: int) -> str | None:
    if soc is None or not math.isfinite(soc) or not 0 <= soc <= 100:
        return f"{_SOLAR_TARGET_SOC_UNAVAILABLE} {target:g}%"
    if soc >= target:
        return f"EV {soc:g}% reached Solar Surplus ceiling {target:g}%"
    return None


def _shared_solar_target_reason(hass, config_entry, profile, target) -> str | None:
    from .shared_loadpoint import resolve_active_shared_profile, resolve_shared_profile_soc

    if target is None or resolve_active_shared_profile(hass, config_entry) != profile:
        return None  # The command/ownership fence handles absent or changed selection.
    sample = resolve_shared_profile_soc(hass, config_entry, profile)
    # Preserve the existing missing-SoC behavior: the guard was required when
    # Smart was configured, but Solar without Smart allowed reactive control.
    if sample is None and _enabled_smart_target_soc(hass, config_entry, profile) is None:
        return None
    return _solar_target_reason_for_soc(sample.value if sample else None, target)


async def _solar_surplus_target_reason(hass, config_entry, vehicle_id, params) -> str | None:
    from .shared_loadpoint import binding_for_entry

    profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id") or vehicle_id
    target = _solar_surplus_target_soc(hass, config_entry, profile, params)
    if target is None:
        return None
    if binding_for_entry(config_entry) is not None:
        return _shared_solar_target_reason(hass, config_entry, profile, target)
    soc = await _get_dynamic_ev_battery_level(hass, config_entry, vehicle_id, params)
    return _solar_target_reason_for_soc(soc, target)


async def _dynamic_ev_full_soc_reason(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[str]:
    """Return the stop/block reason at the applicable SoC ceiling."""
    profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id") or vehicle_id
    if _solar_surplus_target_soc(hass, config_entry, profile, params) is not None:
        return await _solar_surplus_target_reason(hass, config_entry, vehicle_id, params)
    ev_soc = await _get_dynamic_ev_battery_level(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    if ev_soc is None or ev_soc < FULL_EV_SOC:
        return None
    return f"EV {ev_soc}% >= {FULL_EV_SOC}%, already full"


async def _get_observed_ev_power_reading_kw(
    hass: HomeAssistant,
    vehicle_id: str,
    params: dict,
    *,
    allow_wall_connector_fallback: bool = False,
    charger_meter_power_kw: Optional[float] = None,
) -> tuple[float, bool]:
    """Return measured EV power and whether a numeric source was available."""
    power_entity_keys = (
        "charger_power_entity",
        "charger_power_sensor",
        "charger_power_sensor_entity",
        "ev_power_entity",
        "ev_power_sensor",
        "power_entity",
    )
    for key in power_entity_keys:
        entity_id = params.get(key)
        if entity_id:
            state = hass.states.get(str(entity_id))
            power_kw, available = _power_state_kw_reading(state)
            available = available and is_current_ev_power_observation(
                getattr(state, "last_reported", None)
                or getattr(state, "last_updated", None)
                or getattr(state, "last_changed", None)
            )
            if available:
                return power_kw, True

    charger_type = params.get("charger_type", "tesla")

    # The BLE-only Solar Surplus fallback deliberately uses a synthetic
    # ``ble_<prefix>`` loadpoint ID.  It has no Fleet VIN to resolve, but it
    # still has a prefix-scoped, fresh BLE meter.  Do not silently turn that
    # observed draw into zero: an already-charging session needs it to retain
    # its existing draw when calculating the next rate.
    if charger_type == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import (
            get_tesla_ble_charge_power_state,
            get_tesla_ble_charging_state,
        )

        state = get_tesla_ble_charge_power_state(hass, vehicle_id[4:])
        power_kw, available = _power_state_kw_reading(state)
        available = available and is_current_ev_power_observation(
            getattr(state, "last_reported", None)
            or getattr(state, "last_updated", None)
            or getattr(state, "last_changed", None)
        )
        if available:
            # The bridge keeps re-reporting an unchanged watt value, so the
            # freshness gate above cannot retire it.  An explicit non-charging
            # state disproves it; surplus accounting must not spend phantom
            # kilowatts (Discord #409).  This is the same invariant the
            # display path applies, via the same provider-neutral helper.
            charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
            if is_ev_power_contradicted_by_state(
                power_kw,
                getattr(charging, "state", ""),
                state_changed_at=getattr(charging, "last_updated", None),
                state_reported_at=getattr(charging, "last_reported", None),
                power_value_updated_at=getattr(state, "last_updated", None),
            ):
                return 0.0, True
            return power_kw, True

    # Sigenergy exposes no power *meter* entity — only charge/discharge power
    # *limit* entities — so the loop above can never resolve a reading for it.
    # Without one, surplus accounting falls back to commanded amps, which are
    # zero after a reload while the charger keeps delivering. The caller reads
    # the charger's own meter over Modbus and supplies it here.
    if charger_type == "sigenergy" and charger_meter_power_kw is not None:
        try:
            return max(0.0, float(charger_meter_power_kw)), True
        except (TypeError, ValueError):
            pass

    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        wall_power_kw = 0.0
        wall_power_available = False
        if allow_wall_connector_fallback:
            for state in hass.states.async_all("sensor"):
                entity_id = state.entity_id.lower()
                if "wall_connector" not in entity_id or "power" not in entity_id:
                    continue
                if any(token in entity_id for token in ("voltage", "current", "energy", "frequency")):
                    continue
                power_kw, available = _power_state_kw_reading(state)
                available = available and is_current_ev_power_observation(
                    getattr(state, "last_reported", None)
                    or getattr(state, "last_updated", None)
                    or getattr(state, "last_changed", None)
                )
                if available:
                    wall_power_available = True
                    wall_power_kw = max(wall_power_kw, power_kw)
            if wall_power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
                return wall_power_kw, True

        try:
            entity = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charger_power|charging_power|charge_power)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            )
            if entity:
                state = hass.states.get(entity)
                power_kw, available = _power_state_kw_reading(state)
                available = available and is_current_ev_power_observation(
                    getattr(state, "last_reported", None)
                    or getattr(state, "last_updated", None)
                    or getattr(state, "last_changed", None)
                )
                if available:
                    return power_kw, True
        except Exception as err:
            _LOGGER.debug("Solar surplus EV: could not read Tesla EV power entity: %s", err)

    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID and wall_power_available:
        return wall_power_kw, True

    # Some BLE bridges expose measured current but no power sensor. Fresh
    # Stopped + exactly 0 A is still proof of zero draw: retaining a previous
    # commanded rate here prevents the surplus controller from issuing a new
    # start. Never use a writable current limit, another car, or stale samples.
    # Positive current is deliberately not converted to estimated power.
    if charger_type == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import (
            get_tesla_ble_charge_current_state,
            get_tesla_ble_charging_state,
        )

        current = get_tesla_ble_charge_current_state(hass, vehicle_id[4:])
        charging = get_tesla_ble_charging_state(hass, vehicle_id[4:])
        if (
            current is not None
            and charging is not None
            and str(charging.state).strip().lower() == "stopped"
            and str(current.attributes.get("unit_of_measurement", "")).lower() == "a"
            and all(
                is_current_ev_power_observation(
                    getattr(sample, "last_reported", None)
                    or getattr(sample, "last_updated", None)
                )
                for sample in (current, charging)
            )
            and float(current.state) == 0.0
        ):
            return 0.0, True
    return 0.0, False


def _configured_ev_power_reading_with_timestamp(
    hass: HomeAssistant,
    params: dict,
) -> tuple[float, bool, Optional[datetime]]:
    """Return one configured meter value with its own observation timestamp."""
    for key in (
        "charger_power_entity",
        "charger_power_sensor",
        "charger_power_sensor_entity",
        "ev_power_entity",
        "ev_power_sensor",
        "power_entity",
    ):
        entity_id = params.get(key)
        if not entity_id:
            continue
        state = hass.states.get(str(entity_id))
        power_kw, available = _power_state_kw_reading(state)
        observed_at = (
            getattr(state, "last_reported", None)
            or getattr(state, "last_updated", None)
            or getattr(state, "last_changed", None)
        )
        if available and is_current_ev_power_observation(observed_at):
            return power_kw, True, observed_at
    return 0.0, False, None


async def _get_observed_ev_power_kw(
    hass: HomeAssistant,
    vehicle_id: str,
    params: dict,
    *,
    allow_wall_connector_fallback: bool = False,
    charger_meter_power_kw: Optional[float] = None,
) -> float:
    """Return measured EV charging power for dynamic surplus control."""
    power_kw, _available = await _get_observed_ev_power_reading_kw(
        hass,
        vehicle_id,
        params,
        allow_wall_connector_fallback=allow_wall_connector_fallback,
        charger_meter_power_kw=charger_meter_power_kw,
    )
    return power_kw


async def _read_sigenergy_charger_power_kw(
    hass: Optional[HomeAssistant],
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> Optional[float]:
    """Return the Sigenergy charger's own measured power, in kW.

    This is the charger's meter, not the site EV total, so it stays correct
    when several EV sources contribute to the site aggregate.  Returns None
    when the charger is not Sigenergy or the reading is unavailable, so a
    missing meter is never mistaken for a measured zero.
    """
    if hass is None or str(params.get("charger_type") or "").lower() != "sigenergy":
        return None

    config = _sigenergy_charger_config(config_entry, params)
    if not config.get("host"):
        return None

    controller = _new_sigenergy_charger(config)
    try:
        state = await controller.read_state()
    except Exception as err:
        _LOGGER.debug("Solar surplus EV: Sigenergy charger power read failed: %s", err)
        return None
    finally:
        await controller.disconnect()

    if state is None or state.power_kw is None:
        return None
    try:
        return max(0.0, float(state.power_kw))
    except (TypeError, ValueError):
        return None


async def _wake_tesla_ev(
    hass: HomeAssistant,
    vehicle_vin: Optional[str] = None,
    wait_timeout: int = 45,
    max_retries: int = 3,
) -> bool:
    """
    Wake up a Tesla vehicle before sending commands.

    Tesla vehicles can take 15-60 seconds to wake from deep sleep.
    This function sends the wake command, waits, and verifies the car is awake.

    Args:
        hass: Home Assistant instance
        vehicle_vin: Optional VIN to filter by specific vehicle
        wait_timeout: Maximum seconds to wait for car to wake (default 45)
        max_retries: Number of wake command retries (default 3)

    Returns:
        True if vehicle is awake (or timeout reached), False if wake failed completely
    """
    import asyncio

    # Check if API credits are exhausted (cooldown period active)
    if not _is_api_credit_available("teslemetry"):
        _LOGGER.warning("Skipping Tesla wake - API credits exhausted, in cooldown period")
        return False

    # Generate a lock key (use VIN if available, otherwise generic)
    lock_key = vehicle_vin or "default"

    # Check if wake is already in progress for this vehicle
    if _ev_wake_lock.get(lock_key, False):
        _LOGGER.info(f"Wake already in progress for Tesla EV (key={lock_key}), waiting for it to complete")
        # Wait up to wait_timeout for the other wake to complete
        wait_start = asyncio.get_event_loop().time()
        while _ev_wake_lock.get(lock_key, False):
            if (asyncio.get_event_loop().time() - wait_start) > wait_timeout:
                _LOGGER.warning(f"Timed out waiting for existing wake to complete")
                return True  # Proceed anyway
            await asyncio.sleep(2)
        _LOGGER.info(f"Previous wake completed, proceeding")
        return True

    # Acquire lock
    _ev_wake_lock[lock_key] = True
    _LOGGER.debug(f"Acquired wake lock for Tesla EV (key={lock_key})")

    try:
        # Find the wake up button entity
        wake_entity = await _get_tesla_ev_entity(
            hass,
            r"button\..*wake(_up)?(?:_\d+)?$",
            vehicle_vin
        )

        if not wake_entity:
            _LOGGER.warning("Could not find Tesla wake button entity")
            return False

        # Try multiple entity patterns to verify wake status
        # Different Tesla integrations use different entity naming conventions
        # Order matters - more specific patterns first to avoid matching wrong entities
        status_patterns = [
            # Teslemetry uses binary_sensor.*_status (on=online, off=offline)
            (r"binary_sensor\..*_status(?:_\d+)?$", "binary", "on"),
            # Other integrations use binary_sensor.*_asleep (off=awake)
            (r"binary_sensor\..*_asleep(?:_\d+)?$", "binary", "off"),
            (r"binary_sensor\..*asleep(?:_\d+)?$", "binary", "off"),
            # Fallback: sensor.*_vehicle_state (avoid shift_state which is drive gear)
            (r"sensor\..*_vehicle_state(?:_\d+)?$", "state", "online"),
            (r"sensor\..*vehicle_state(?:_\d+)?$", "state", "online"),
        ]

        status_entity = None
        status_type = None
        awake_value = None

        for pattern, stype, awake_val in status_patterns:
            entity = await _get_tesla_ev_entity(hass, pattern, vehicle_vin)
            if entity:
                status_entity = entity
                status_type = stype
                awake_value = awake_val
                _LOGGER.info(f"Found Tesla status entity: {entity} (type={stype}, awake_value={awake_val})")
                break

        if not status_entity:
            _LOGGER.warning(
                "Could not find Tesla status/asleep sensor. "
                "Will send wake command but cannot verify wake completion. "
                "Tried patterns: binary_sensor.*_status, binary_sensor.*_asleep, "
                "sensor.*_vehicle_state"
            )

        def _is_awake() -> bool:
            """Check if the vehicle is currently awake."""
            if not status_entity:
                return False
            state = hass.states.get(status_entity)
            if not state:
                return False
            if status_type == "binary":
                return state.state == awake_value
            else:
                return state.state.lower() == awake_value.lower()

        # Check if already awake
        if _is_awake():
            _LOGGER.debug(f"Tesla EV is already awake ({status_entity})")
            return True

        # Send wake command with retries
        for attempt in range(1, max_retries + 1):
            try:
                _LOGGER.info(f"Sending wake command to Tesla EV (attempt {attempt}/{max_retries}): {wake_entity}")
                await hass.services.async_call(
                    "button",
                    "press",
                    {"entity_id": wake_entity},
                    blocking=True,
                )
            except Exception as e:
                _LOGGER.warning(f"Wake command attempt {attempt} failed: {e}")

                # Check if this is a credit/payment error - if so, stop retrying
                if _is_api_credit_error(str(e)):
                    _mark_api_credits_exhausted("teslemetry")
                    _LOGGER.error(f"Failed to wake Tesla EV - API credits exhausted")
                    return False

                if attempt == max_retries:
                    _LOGGER.error(f"Failed to wake Tesla EV after {max_retries} attempts")
                    # Still return True to attempt the charging command anyway
                    return True
                await asyncio.sleep(5)
                continue

            # If we don't have a status sensor, just wait a fixed time
            if not status_entity:
                _LOGGER.info(f"No status sensor available, waiting {wait_timeout // max_retries}s before proceeding")
                await asyncio.sleep(wait_timeout // max_retries)
                if attempt == max_retries:
                    return True
                continue

            # Wait for car to wake up (poll every 3 seconds)
            start_time = asyncio.get_event_loop().time()
            poll_interval = 3
            wake_timeout_per_attempt = wait_timeout // max_retries

            while (asyncio.get_event_loop().time() - start_time) < wake_timeout_per_attempt:
                await asyncio.sleep(poll_interval)
                elapsed = int(asyncio.get_event_loop().time() - start_time)

                if _is_awake():
                    _LOGGER.info(f"Tesla EV is now awake after {elapsed}s ({status_entity})")
                    await asyncio.sleep(2)  # Extra buffer for readiness
                    return True

                _LOGGER.debug(f"Waiting for Tesla EV to wake... {elapsed}s elapsed")

            _LOGGER.info(f"Wake attempt {attempt} timed out after {wake_timeout_per_attempt}s, will retry...")

        _LOGGER.warning(f"Tesla EV wake timed out after {wait_timeout}s total, attempting command anyway")
        return True

    finally:
        # Always release the lock
        _ev_wake_lock[lock_key] = False
        _LOGGER.debug(f"Released wake lock for Tesla EV (key={lock_key})")


async def _wake_tesla_ev_for_command(
    hass: HomeAssistant,
    vehicle_vin: Optional[str],
    command_entity: str,
) -> bool:
    """Wake an EV unless its official Fleet entity owns that operation.

    Home Assistant's official Tesla Fleet command entities call
    ``wake_up_if_asleep()`` themselves. Their Charge switch is available with
    the Vehicle Charging Commands scope, whereas the separate Wake button
    exists only with Vehicle Commands. Requiring that button therefore makes
    a usable Charge switch unreachable for a supported Fleet setup.
    """
    entity = er.async_get(hass).entities.get(command_entity)
    if getattr(entity, "platform", None) == "tesla_fleet":
        _LOGGER.debug(
            "Tesla Fleet command entity %s will perform its own wake-up",
            command_entity,
        )
        return True
    return await _wake_tesla_ev(hass, vehicle_vin)


def _get_ev_config(config_entry: ConfigEntry) -> dict:
    """Get EV configuration from config entry."""
    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    return {
        "ev_provider": config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API),
        "ble_prefix": config.get(
            CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX
        ),
    }


def _resolve_ble_prefix_for_vehicle(
    hass: HomeAssistant, config_entry: ConfigEntry, vehicle_vin: str | None
) -> str:
    """Get the correct BLE prefix for a specific vehicle.

    If vehicle_vin is a BLE identifier (ble_*), extract the prefix from it.
    In Fleet + BLE mode, use an explicit VIN-to-prefix association. A safe
    single-vehicle configuration may be inferred, but multi-vehicle setups
    must never depend on registry discovery order.
    """
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        return vehicle_vin[4:]  # "ble_vehicle_bridge" → "vehicle_bridge"

    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    resolved_prefixes = resolve_ble_prefixes(hass, config)
    is_vehicle_vin = bool(
        vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
        and not vehicle_vin.isdigit()
    )
    if (
        is_vehicle_vin
        and config.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE
        and len(resolved_prefixes) != 1
    ):
        _LOGGER.warning(
            "Refusing ambiguous Tesla BLE command for stale Fleet VIN %s "
            "across prefixes %s",
            vehicle_vin,
            resolved_prefixes,
        )
        return ""
    explicitly_mapped_prefix = vehicle_ble_prefix(
        config,
        vehicle_vin,
        resolved_prefixes=resolved_prefixes,
    )
    if explicitly_mapped_prefix:
        return explicitly_mapped_prefix

    if (
        is_vehicle_vin
        and config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API) == EV_PROVIDER_BOTH
    ):
        try:
            device_registry = dr.async_get(hass)
            fleet_vins: list[str] = []
            seen_vins: set[str] = set()
            for device in iter_device_entries(device_registry):
                for identifier in device.identifiers:
                    if len(identifier) < 2 or identifier[0] not in TESLA_EV_INTEGRATIONS:
                        continue
                    candidate = str(identifier[1])
                    candidate_key = candidate.strip().lower()
                    if (
                        len(candidate) == 17
                        and not candidate.isdigit()
                        and candidate_key not in seen_vins
                    ):
                        seen_vins.add(candidate_key)
                        fleet_vins.append(candidate)
                    break
            return vehicle_ble_prefix(
                config,
                vehicle_vin,
                fleet_vins,
                resolved_prefixes,
            ) or ""
        except Exception as err:
            _LOGGER.debug(
                "Could not associate Fleet VIN %s with a BLE prefix: %s",
                vehicle_vin,
                err,
            )
            return ""

    # BLE-only and anonymous paths retain the first-prefix fallback.
    return vehicle_ble_prefix(
        config,
        vehicle_vin,
        resolved_prefixes=resolved_prefixes,
    ) or DEFAULT_TESLA_BLE_ENTITY_PREFIX


def _canonical_dynamic_tesla_vehicle_id(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str | None,
) -> str:
    """Collapse a paired BLE alias onto its physical VIN for runtime state."""
    normalized_id = str(vehicle_id or "")
    if not normalized_id.startswith("ble_"):
        return normalized_id

    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    explicitly_canonical_id = canonical_tesla_vehicle_id(config, normalized_id)
    if explicitly_canonical_id != normalized_id:
        return explicitly_canonical_id
    try:
        device_registry = dr.async_get(hass)
        fleet_vins: list[str] = []
        seen_vins: set[str] = set()
        for device in iter_device_entries(device_registry):
            for identifier in device.identifiers:
                if len(identifier) < 2 or identifier[0] not in TESLA_EV_INTEGRATIONS:
                    continue
                candidate = str(identifier[1])
                candidate_key = candidate.strip().lower()
                if (
                    len(candidate) == 17
                    and not candidate.isdigit()
                    and candidate_key not in seen_vins
                ):
                    seen_vins.add(candidate_key)
                    fleet_vins.append(candidate)
                break
        return canonical_tesla_vehicle_id(
            config,
            normalized_id,
            fleet_vins,
            resolve_ble_prefixes(hass, config),
        )
    except Exception as err:
        _LOGGER.debug(
            "Could not canonicalize dynamic Tesla vehicle %s: %s",
            normalized_id,
            err,
        )
        return normalized_id


def _is_ble_available(hass: HomeAssistant, ble_prefix: str) -> bool:
    """Check if Tesla BLE entities are available."""
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)
    state = hass.states.get(charger_entity)
    # ESPHome commonly reports ``unknown`` while the vehicle is asleep; the
    # bridge can still wake it and then issue the command.  ``unavailable`` is
    # different: Home Assistant cannot currently reach the control entity, so
    # Both mode must proceed directly to its Teslemetry/Fleet fallback.
    return state is not None and state.state != "unavailable"


_TESLA_BLE_COMMAND_CONFIRMATION_SECONDS = 10
_TESLA_BLE_WAKE_FRESHNESS_SECONDS = 120


def _ble_state_observed_after(state: Any, since: datetime) -> bool:
    """Require an actual HA observation, not a restored or missing value."""
    observed = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    if not isinstance(observed, datetime):
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=dt_timezone.utc)
    return since <= observed <= datetime.now(dt_timezone.utc)


async def _wait_for_ble_command_readback(
    hass: HomeAssistant,
    entity_id: str | tuple[str, ...],
    expected: str | float | tuple[str, ...],
    command_started_at: datetime,
    *,
    charging_prefix: str | None = None,
) -> bool:
    """Confirm a BLE write from fresh vehicle state, plus draw for a start."""
    from ..tesla_ble import get_tesla_ble_charge_current_state, get_tesla_ble_charge_power_state

    entity_ids = (entity_id,) if isinstance(entity_id, str) else entity_id
    deadline = asyncio.get_running_loop().time() + _TESLA_BLE_COMMAND_CONFIRMATION_SECONDS
    while True:
        for candidate in entity_ids:
            state = hass.states.get(candidate)
            if state is None or not _ble_state_observed_after(state, command_started_at):
                continue
            value = str(state.state).strip().lower()
            if isinstance(expected, str):
                matches = value == expected.lower()
            elif isinstance(expected, tuple):
                matches = value in {candidate.lower() for candidate in expected}
            else:
                try:
                    matches = math.isfinite(float(value)) and abs(float(value) - expected) < 0.1
                except (TypeError, ValueError):
                    matches = False
            if not matches:
                continue
            if charging_prefix is None:
                return True
            # Writable amperage limits and bridge switches are not measured
            # charging. Both supported sensor aliases remain prefix-scoped.
            current = get_tesla_ble_charge_current_state(hass, charging_prefix)
            power = get_tesla_ble_charge_power_state(hass, charging_prefix)
            for measured, minimum in ((current, 0.1), (power, 50.0)):
                if measured is None or not _ble_state_observed_after(measured, command_started_at):
                    continue
                try:
                    observed_value = float(measured.state)
                    if measured is power and measured.attributes.get("unit_of_measurement") == "kW":
                        observed_value *= 1000
                    if math.isfinite(observed_value) and observed_value >= minimum:
                        return True
                except (TypeError, ValueError):
                    continue
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            _LOGGER.warning("Tesla BLE command not confirmed by fresh vehicle readback from %s", entity_ids)
            return False
        await asyncio.sleep(min(1, remaining))


def _ble_block_report_due(
    hass: HomeAssistant, ble_prefix: str, reason: str, interval: float = 60.0
) -> bool:
    """Rate-limit a repeated "command not sent" report to once per interval.

    The automatic surplus loop can request the same blocked command every
    tick. Reporting each one at WARNING buried the real evidence in the very
    logs support asks for, so keep the report but not the flood.
    """
    reported = hass.data.setdefault(DOMAIN, {}).setdefault(
        "_ev_ble_block_reported_at", {}
    )
    key = f"{ble_prefix}:{reason}"
    now = time.monotonic()
    last = reported.get(key)
    if last is not None and (now - last) < interval:
        return False
    reported[key] = now
    return True


async def _wake_tesla_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    wait_timeout: int = 30,
    *,
    allow_backoff: bool = True,
) -> bool:
    """Wake up Tesla via BLE and wait for it to be awake.

    Args:
        hass: Home Assistant instance
        ble_prefix: The BLE entity prefix (e.g., "tesla_ble")
        wait_timeout: Maximum seconds to wait for car to wake up (default 30)
        allow_backoff: Whether the shared failed-bridge backoff may skip the
            wake attempt. The backoff exists to stop a repeating automatic loop
            from spending a full wake timeout every tick, so an explicit user
            command must never be dropped by it.
    """
    import asyncio

    wake_entity = TESLA_BLE_BUTTON_WAKE_UP.format(prefix=ble_prefix)
    asleep_entity = TESLA_BLE_BINARY_ASLEEP.format(prefix=ble_prefix)

    state = hass.states.get(wake_entity)
    if state is None:
        _LOGGER.warning(f"Tesla BLE wake entity not found: {wake_entity}")
        return False

    # Bridge availability/discovery is not vehicle wake acknowledgement.
    # A recent vehicle observation can avoid an unnecessary wake request.
    asleep_state = hass.states.get(asleep_entity)
    if (
        asleep_state and asleep_state.state == "off"
        and _ble_state_observed_after(
            asleep_state,
            datetime.now(dt_timezone.utc) - timedelta(seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS),
        )
    ):
        hass.data.get(DOMAIN, {}).get("_ev_ble_wake_retry_after", {}).pop(ble_prefix, None)
        return True
    retry_after = hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_wake_retry_after", {})
    backoff_until = retry_after.get(ble_prefix, 0)
    now = asyncio.get_running_loop().time()
    if now < backoff_until:
        if not allow_backoff:
            _LOGGER.info(
                "Tesla BLE %s: wake backoff bypassed for an explicit user "
                "command (%.0fs remaining)",
                ble_prefix,
                backoff_until - now,
            )
        else:
            # Suppressing silently made every blocked command invisible in the
            # very logs support asks for (Discord #56).
            if _ble_block_report_due(hass, ble_prefix, "wake_backoff"):
                _LOGGER.warning(
                    "Tesla BLE %s: skipping wake for %.0fs after a failed "
                    "bridge wake; the requested command was not sent",
                    ble_prefix,
                    backoff_until - now,
                )
            return False
    wake_started_at = datetime.now(dt_timezone.utc)

    try:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": wake_entity},
            blocking=True,
        )
        _LOGGER.info(f"Sent wake command via Tesla BLE: {wake_entity}")

        # Wait for car to wake up (poll every 2 seconds)
        start_time = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start_time) < wait_timeout:
            await asyncio.sleep(2)

            asleep_state = hass.states.get(asleep_entity)
            if (
                asleep_state and asleep_state.state == "off"
                and _ble_state_observed_after(asleep_state, wake_started_at)
            ):
                _LOGGER.info(f"Tesla BLE: Car is now awake after {int(asyncio.get_event_loop().time() - start_time)}s")
                # Give it a bit more time to be fully ready
                await asyncio.sleep(2)
                return True

        # Do not spend another full wake timeout on the same failed bridge
        # during the following amps/start operation. Other cars are unaffected.
        retry_after[ble_prefix] = asyncio.get_running_loop().time() + 60
        _LOGGER.warning(f"Tesla BLE: Timed out waiting for confirmed vehicle wake after {wait_timeout}s")
        return False
    except Exception as e:
        _LOGGER.error(f"Failed to wake Tesla via BLE: {e}")
        return False


def _ble_command_has_fresh_charging_evidence(
    hass: HomeAssistant, ble_prefix: str
) -> bool:
    """Whether vehicle-originated telemetry proves the vehicle is awake.

    This applies only to a command on an already-charging vehicle — a rate
    adjustment or a stop.  A start or charge-limit request still needs the
    normal explicit wake acknowledgement, because neither implies a measured
    draw to corroborate.  The current/power corroboration prevents a writable
    entity, bridge status, or stale ``Charging`` state from standing in for the
    vehicle itself.
    """
    freshness_cutoff = datetime.now(dt_timezone.utc) - timedelta(
        seconds=_TESLA_BLE_WAKE_FRESHNESS_SECONDS
    )
    charging_states = (
        TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
        TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
    )
    charging_statuses = [
        state
        for entity_id in charging_states
        if (state := hass.states.get(entity_id)) is not None
    ]

    from ..tesla_ble import (
        get_tesla_ble_charge_current_state,
        get_tesla_ble_charge_power_state,
    )

    current = get_tesla_ble_charge_current_state(hass, ble_prefix)
    power = get_tesla_ble_charge_power_state(hass, ble_prefix)
    for measured, minimum in ((current, 0.1), (power, 50.0)):
        if measured is None or not _ble_state_observed_after(
            measured, freshness_cutoff
        ):
            continue
        try:
            value = float(measured.state)
            if (
                measured is power
                and measured.attributes.get("unit_of_measurement") == "kW"
            ):
                value *= 1000
            if not math.isfinite(value) or value < minimum:
                continue

            measured_at = measured.last_updated or measured.last_changed
            # A positive, fresh vehicle measurement is enough for a rate-only
            # adjustment when BLE leaves its unchanged Charging state stale.
            # Do not override a newer explicit state that says charging has
            # stopped, completed, or disconnected.
            if any(
                str(status.state).strip().lower() in _TESLA_NON_CHARGING_STATES
                and (status.last_updated or status.last_changed) > measured_at
                for status in charging_statuses
            ):
                return False
            if math.isfinite(value) and value >= minimum:
                return True
        except (TypeError, ValueError):
            continue
    return False


async def _start_ev_charging_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    *,
    allow_backoff: bool = True,
) -> Optional[bool]:
    """Return True if confirmed, False before dispatch, None if unconfirmed."""
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)

    if hass.states.get(charger_entity) is None:
        _LOGGER.error(f"Tesla BLE charger entity not found: {charger_entity}")
        return False

    command_dispatched = False
    try:
        if not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff
        ):
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_start_dispatched_at", {})[ble_prefix] = command_started_at
        command_dispatched = True
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": charger_entity},
            blocking=True,
        )
        confirmed = await _wait_for_ble_command_readback(
            hass, (
                TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
                TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            ),
            "charging", command_started_at, charging_prefix=ble_prefix,
        )
        return True if confirmed else None
    except Exception as e:
        err_str = str(e).lower()
        if "complete" in err_str:
            _LOGGER.info(f"EV charging is complete (at target SOC) via BLE — skipping start")
        else:
            _LOGGER.error("Failed to start EV charging via BLE (%s): %s", type(e).__name__, e)
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


async def _stop_ev_charging_ble(
    hass: HomeAssistant, ble_prefix: str, *, allow_backoff: bool = True
) -> Optional[bool]:
    """Stop Tesla BLE charging; do not treat service acceptance as readback."""
    charger_entity = TESLA_BLE_SWITCH_CHARGER.format(prefix=ble_prefix)

    if hass.states.get(charger_entity) is None:
        _LOGGER.error(f"Tesla BLE charger entity not found: {charger_entity}")
        return False

    command_dispatched = False
    try:
        # A vehicle that is already awake never changes ``asleep``, so the
        # bridge has nothing to publish and the wake acknowledgement can never
        # arrive — which is exactly the car that is charging and needs
        # stopping (Discord #56).  Fresh, measured, positive vehicle
        # current/power is stronger proof of wakefulness than the binary, and
        # is already trusted to carry a rate update on the same vehicle.
        if _ble_command_has_fresh_charging_evidence(hass, ble_prefix):
            _LOGGER.info(
                "Tesla BLE %s: stop proceeding on fresh measured charging "
                "evidence without a wake acknowledgement",
                ble_prefix,
            )
        elif not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff
        ):
            # The start path already reports a blocked dispatch; without the
            # same line here a dropped stop left no trace at all.
            if _ble_block_report_due(hass, ble_prefix, "stop_not_dispatched"):
                _LOGGER.warning(
                    "Tesla BLE %s: stop not dispatched - no confirmed vehicle "
                    "wake",
                    ble_prefix,
                )
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        command_dispatched = True
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": charger_entity},
            blocking=True,
        )
        confirmed = await _wait_for_ble_command_readback(
            hass,
            (
                TESLA_BLE_SENSOR_CHARGING_STATE.format(prefix=ble_prefix),
                TESLA_BLE_SENSOR_CHARGING.format(prefix=ble_prefix),
            ),
            ("stopped", "complete", "disconnected", "not charging"),
            command_started_at,
        )
        if confirmed:
            _LOGGER.info(f"Stopped EV charging via Tesla BLE: {charger_entity}")
            return True
        _LOGGER.warning(
            "Tesla BLE stop accepted but not confirmed by fresh vehicle readback"
        )
        return None
    except Exception as e:
        _LOGGER.error(f"Failed to stop EV charging via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


async def _set_ev_charge_limit_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    percent: int,
    *,
    allow_backoff: bool = True,
) -> Optional[bool]:
    """Set EV charge limit via Tesla BLE."""
    limit_entity = TESLA_BLE_NUMBER_CHARGING_LIMIT.format(prefix=ble_prefix)

    if hass.states.get(limit_entity) is None:
        _LOGGER.error(f"Tesla BLE charge limit entity not found: {limit_entity}")
        return False

    command_dispatched = False
    try:
        if not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff
        ):
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        command_dispatched = True
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": limit_entity, "value": percent},
            blocking=True,
        )
        confirmed = await _wait_for_ble_command_readback(
            hass, limit_entity, float(percent), command_started_at
        )
        return True if confirmed else None
    except Exception as e:
        _LOGGER.error(f"Failed to set EV charge limit via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


async def _set_ev_charging_amps_ble(
    hass: HomeAssistant,
    ble_prefix: str,
    amps: int,
    *,
    allow_stale_entity_max_override: bool = False,
    configured_max_amps: Optional[int] = None,
    params: Optional[dict] = None,
    allow_backoff: bool = True,
) -> Optional[bool]:
    """Set EV charging amps via Tesla BLE."""
    amps_entity = TESLA_BLE_NUMBER_CHARGING_AMPS.format(prefix=ble_prefix)

    state = hass.states.get(amps_entity)
    if state is None:
        _LOGGER.error(f"Tesla BLE charging amps entity not found: {amps_entity}")
        return False

    # Cap amps to entity's min/max range. Tesla integrations can report a stale
    # 16A max while idle, so solar-surplus callers may opt into the configured
    # app/home-power max instead.
    entity_min = (
        _tesla_charge_current_positive_floor(hass, amps_entity)
        or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    )
    entity_max = _coerce_positive_int(state.attributes.get("max"), int(amps)) or int(amps)
    effective_max = entity_max
    if (
        allow_stale_entity_max_override
        and configured_max_amps is not None
        and configured_max_amps > entity_max
    ):
        effective_max = configured_max_amps
        _LOGGER.debug(
            "BLE amps using configured max %dA over entity max %dA",
            configured_max_amps,
            entity_max,
        )
    capped_amps = max(entity_min, min(effective_max, int(amps)))
    if capped_amps != amps:
        _LOGGER.debug(f"BLE amps capped from {amps}A to {capped_amps}A (entity range: {entity_min}-{entity_max})")

    command_dispatched = False
    try:
        if not _ble_command_has_fresh_charging_evidence(
            hass, ble_prefix
        ) and not await _wake_tesla_ble(
            hass, ble_prefix, allow_backoff=allow_backoff
        ):
            return False
        command_started_at = datetime.now(dt_timezone.utc)
        command_dispatched = True
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": amps_entity, "value": capped_amps},
            blocking=True,
        )
        confirmed = await _wait_for_ble_command_readback(
            hass, amps_entity, float(capped_amps), command_started_at
        )
        return True if confirmed else None
    except Exception as e:
        fallback_amps = None
        if _is_number_range_error(str(e)):
            fallback_amps = _tesla_entity_max_fallback_amps(
                capped_amps,
                entity_min,
                entity_max,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
            )
        if fallback_amps is not None:
            try:
                await hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": amps_entity, "value": fallback_amps},
                    blocking=True,
                )
                _LOGGER.info(
                    "Set EV charging amps to %dA via Tesla BLE after entity range fallback: %s",
                    fallback_amps,
                    amps_entity,
                )
                if not await _wait_for_ble_command_readback(
                    hass, amps_entity, float(fallback_amps), command_started_at
                ):
                    return None
                if params is not None:
                    params["max_charge_amps"] = fallback_amps
                    params["_tesla_entity_range_fallback_amps"] = fallback_amps
                return True
            except Exception as fallback_error:
                _LOGGER.error(
                    "Failed Tesla BLE entity range fallback to %dA: %s",
                    fallback_amps,
                    fallback_error,
                )
        _LOGGER.error(f"Failed to set EV charging amps via BLE: {e}")
        if type(e).__name__ in {"ServiceNotFound", "ServiceValidationError"}:
            return False
        return None if command_dispatched else False


# =============================================================================
# Teslemetry Bluetooth helpers (native HA integration: tesla_bluetooth)
# =============================================================================


def _resolve_teslemetry_bt_prefix(hass: HomeAssistant) -> str | None:
    """Auto-detect Teslemetry Bluetooth entity prefix (VIN).

    Scans for sensor.*_charging_state entities where the prefix is a 17-char
    alphanumeric VIN (distinguishes from ESPHome BLE which contains 'ble').
    """
    import re
    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                charge_switch = f"switch.{candidate}_charge"
                if hass.states.get(charge_switch) is not None:
                    return candidate
    return None


def _is_teslemetry_bt_available(hass: HomeAssistant, tbt_prefix: str | None) -> bool:
    """Check if Teslemetry Bluetooth entities are available."""
    if not tbt_prefix:
        return False
    charge_entity = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    state = hass.states.get(charge_entity)
    return state is not None


async def _start_ev_charging_teslemetry_bt(hass: HomeAssistant, tbt_prefix: str) -> bool:
    """Start EV charging via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    if hass.states.get(entity_id) is None:
        _LOGGER.error(f"Teslemetry BT charge entity not found: {entity_id}")
        return False
    try:
        await hass.services.async_call(
            "switch", "turn_on",
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info(f"Started EV charging via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        err_str = str(e).lower()
        if "complete" in err_str:
            _LOGGER.info(f"EV charging is complete (at target SOC) via Teslemetry BT — skipping start")
        else:
            _LOGGER.error(f"Failed to start EV charging via Teslemetry BT: {e}")
        return False


async def _stop_ev_charging_teslemetry_bt(hass: HomeAssistant, tbt_prefix: str) -> bool:
    """Stop EV charging via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_SWITCH_CHARGE.format(prefix=tbt_prefix)
    if hass.states.get(entity_id) is None:
        _LOGGER.error(f"Teslemetry BT charge entity not found: {entity_id}")
        return False
    try:
        await hass.services.async_call(
            "switch", "turn_off",
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info(f"Stopped EV charging via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to stop EV charging via Teslemetry BT: {e}")
        return False


async def _set_ev_charging_amps_teslemetry_bt(
    hass: HomeAssistant,
    tbt_prefix: str,
    amps: int,
    *,
    allow_stale_entity_max_override: bool = False,
    configured_max_amps: Optional[int] = None,
    params: Optional[dict] = None,
) -> bool:
    """Set EV charging amps via Teslemetry Bluetooth."""
    entity_id = TESLEMETRY_BT_NUMBER_CHARGE_AMPS.format(prefix=tbt_prefix)
    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.error(f"Teslemetry BT charge amps entity not found: {entity_id}")
        return False
    min_val = (
        _tesla_charge_current_positive_floor(hass, entity_id)
        or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    )
    max_val = _coerce_positive_int(state.attributes.get("max"), 32) or 32
    effective_max = max_val
    if (
        allow_stale_entity_max_override
        and configured_max_amps is not None
        and configured_max_amps > max_val
    ):
        effective_max = configured_max_amps
        _LOGGER.debug(
            "Teslemetry BT amps using configured max %dA over entity max %dA",
            configured_max_amps,
            max_val,
        )
    capped = max(min_val, min(effective_max, int(amps)))
    if capped != amps:
        _LOGGER.debug(f"Teslemetry BT amps capped from {amps}A to {capped}A (range: {min_val}-{max_val})")
    try:
        await hass.services.async_call(
            "number", "set_value",
            {"entity_id": entity_id, "value": capped},
            blocking=True,
        )
        if params is not None:
            params.pop("_tesla_entity_range_fallback_amps", None)
            if configured_max_amps is not None:
                params["max_charge_amps"] = configured_max_amps
        _LOGGER.info(f"Set EV charging amps to {capped}A via Teslemetry BT: {entity_id}")
        return True
    except Exception as e:
        fallback_amps = None
        if _is_number_range_error(str(e)):
            fallback_amps = _tesla_entity_max_fallback_amps(
                capped,
                min_val,
                max_val,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
            )
        if fallback_amps is not None:
            try:
                await hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": entity_id, "value": fallback_amps},
                    blocking=True,
                )
                _LOGGER.info(
                    "Set EV charging amps to %dA via Teslemetry BT after entity range fallback: %s",
                    fallback_amps,
                    entity_id,
                )
                if params is not None:
                    params["max_charge_amps"] = fallback_amps
                    params["_tesla_entity_range_fallback_amps"] = fallback_amps
                return True
            except Exception as fallback_error:
                _LOGGER.error(
                    "Failed Teslemetry BT entity range fallback to %dA: %s",
                    fallback_amps,
                    fallback_error,
                )
        _LOGGER.error(f"Failed to set EV charging amps via Teslemetry BT: {e}")
        return False


async def _get_sigenergy_controller(config_entry: ConfigEntry) -> Optional["SigenergyController"]:
    """Get a Sigenergy controller for Modbus operations.

    Returns:
        SigenergyController instance or None if not configured
    """
    from ..const import (
        CONF_SIGENERGY_MODBUS_HOST,
        CONF_SIGENERGY_MODBUS_PORT,
        CONF_SIGENERGY_MODBUS_SLAVE_ID,
        CONF_SIGENERGY_EXPORT_LIMIT_KW,
    )
    from ..inverters.sigenergy import SigenergyController

    # Check both data and options for Modbus settings
    modbus_host = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_HOST,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_HOST)
    )
    if not modbus_host:
        _LOGGER.warning("Sigenergy Modbus host not configured")
        return None

    modbus_port = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_PORT,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_PORT, 502)
    )
    modbus_slave_id = config_entry.options.get(
        CONF_SIGENERGY_MODBUS_SLAVE_ID,
        config_entry.data.get(CONF_SIGENERGY_MODBUS_SLAVE_ID, 1)
    )
    export_limit_kw = config_entry.data.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)

    return SigenergyController(
        host=modbus_host,
        port=modbus_port,
        slave_id=modbus_slave_id,
        max_export_limit_kw=export_limit_kw,
    )


async def execute_actions(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    actions: List[Dict[str, Any]],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Execute a list of automation actions.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry for this integration
        actions: List of action dicts to execute
        context: Optional context with time_window_start, time_window_end, timezone

    Returns:
        True if at least one action executed successfully
    """
    success_count = 0

    for action in actions:
        try:
            action_type = action.get("action_type")
            params = action.get("parameters", {})
            if isinstance(params, str):
                import json
                params = json.loads(params) if params else {}

            result = await _execute_single_action(hass, config_entry, action_type, params, context)
            if result:
                success_count += 1
                _LOGGER.info(f"Executed action '{action_type}'")
            elif result is None:
                _LOGGER.debug(f"Action '{action_type}' skipped (not applicable for this system)")
            else:
                _LOGGER.warning(f"Action '{action_type}' returned False")
                try:
                    await _send_expo_push(
                        hass, "⚠️ Automation Action Failed", f"Action '{action_type}' did not complete successfully",
                        notification_type="automation_error",
                    )
                except Exception:
                    pass
        except Exception as e:
            _LOGGER.error(f"Error executing action '{action.get('action_type')}': {e}")
            try:
                await _send_expo_push(
                    hass, "⚠️ Automation Error", f"Action '{action.get('action_type')}' failed: {e}",
                    notification_type="automation_error",
                )
            except Exception:
                pass

    return success_count > 0


def _ev_action_loadpoint_id(params: Dict[str, Any]) -> str:
    """Return the physical loadpoint id for direct EV automation actions."""
    charger_type = str(params.get("charger_type") or "").lower()
    if params.get("shared_loadpoint_binding"):
        logical_vehicle_id = (
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
        )
        if logical_vehicle_id in ("shared_ev_profile_a", "shared_ev_profile_b"):
            if charger_type == "generic":
                return "generic_ev"
            if charger_type == "sigenergy":
                return "sigenergy_charger"

    vehicle_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if vehicle_id:
        return str(vehicle_id)

    if charger_type == "generic":
        return "generic_ev"
    if charger_type == "ocpp":
        charger_id = str(params.get("ocpp_charger_id") or "ocpp_charger")
        return charger_id if charger_id.startswith("ocpp_") else f"ocpp_{charger_id}"
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "sigenergy":
        return "sigenergy_charger"

    return DEFAULT_VEHICLE_ID


def _canonical_manual_stop_loadpoint_id(
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> str:
    """Map an OCPP stop to a matching generic-backed tracked loadpoint.

    A charger configured through PowerSync's generic entity adapter can also be
    discovered by the mobile app as an OCPP loadpoint.  Only collapse those two
    ids when the tracked generic controller names the exact same OCPP charger
    or charge-control switch; never infer equivalence from charger type alone.
    """
    loadpoint_id = _ev_action_loadpoint_id(params)
    if str(params.get("charger_type") or "").lower() != "ocpp":
        return loadpoint_id

    charger_id = str(params.get("ocpp_charger_id") or "").strip()
    if not charger_id:
        return loadpoint_id
    expected_switch = f"switch.{charger_id}_charge_control".lower()

    matches: list[str] = []
    for vehicle_id, state in _dynamic_ev_state.get(config_entry.entry_id, {}).items():
        if not isinstance(state, dict) or not state.get("active"):
            continue
        state_params = state.get("params") or {}
        if str(state_params.get("charger_type") or "").lower() != "generic":
            continue
        tracked_ocpp_id = str(state_params.get("ocpp_charger_id") or "").strip()
        tracked_switch = str(state_params.get("charger_switch_entity") or "").lower()
        if tracked_ocpp_id == charger_id or tracked_switch == expected_switch:
            matches.append(str(vehicle_id))

    if len(matches) == 1:
        _LOGGER.info(
            "Manual OCPP stop for %s matched tracked generic loadpoint %s",
            loadpoint_id,
            matches[0],
        )
        return matches[0]
    return loadpoint_id


async def _resolve_manual_stop_hold_vehicle_id(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    loadpoint_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve which vehicle a no-VIN manual stop's restart-suppression hold
    should be scoped to.

    ``_ev_action_loadpoint_id`` falls back to DEFAULT_VEHICLE_ID (``_default``)
    whenever a ``stop_ev_charging`` call carries no vehicle_id/vin (Tesla or
    unset charger type). ``manual_stop_hold_reason`` treats ``_default`` as a
    fallback candidate for EVERY vin (see ``ev_ownership.py``), so recording
    the hold under ``_default`` suppresses every configured vehicle's
    automated restart for 15 minutes — not just the one the user actually
    stopped. Prefer the VIN of the vehicle that is actually charging; if that
    can't be determined and more than one vehicle is configured, return None
    so the caller skips the hold entirely rather than blocking a vehicle that
    was never touched. Single-vehicle installs keep falling back to
    ``_default`` exactly as before.
    """
    loadpoint_id = loadpoint_id or _ev_action_loadpoint_id(params)
    if loadpoint_id != DEFAULT_VEHICLE_ID:
        return loadpoint_id

    entry_id = config_entry.entry_id
    vehicles = _dynamic_ev_state.get(entry_id, {})
    active_vins = [
        vid
        for vid, state in vehicles.items()
        if vid != DEFAULT_VEHICLE_ID and isinstance(state, dict) and state.get("active")
    ]
    if len(active_vins) == 1:
        return active_vins[0]

    # No single actively-tracked session to attribute the stop to. If more
    # than one vehicle is configured we can't safely tell which one this stop
    # was for — skip the hold rather than scope it under "_default" and
    # accidentally block the other vehicle's scheduled/price start.
    try:
        from .ev_charging_planner import discover_all_tesla_vehicles

        configured = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as err:
        _LOGGER.debug("Manual stop hold: could not discover configured vehicles: %s", err)
        configured = []

    if len(configured) > 1:
        _LOGGER.info(
            "⚡ Manual stop hold: no VIN supplied, %d active dynamic session(s), "
            "%d vehicles configured — skipping restart-suppression hold to avoid "
            "blocking the other vehicle",
            len(active_vins),
            len(configured),
        )
        return None

    return loadpoint_id


def _session_energy_tracked_by_charger_poll(params: Dict[str, Any]) -> bool:
    """Return true when a charger poll provides authoritative session metering."""
    return str(params.get("charger_type") or "").lower() == "ocpp"


def _get_hass_state(hass: HomeAssistant | None, entity_id: str | None) -> Any:
    """Return a HA state object when available."""
    if not hass or not entity_id:
        return None
    try:
        return hass.states.get(entity_id)
    except Exception:
        return None


def _resolve_sigenergy_evdc_power_limit_entity(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    *,
    limit_type: str,
) -> str:
    """Resolve configured or auto-detected Sigenergy EVDC kW limit number entity."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
        CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
        DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY,
        DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY,
    )

    if limit_type == "discharge":
        key = CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY
        default_entity = DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY
    else:
        key = CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY
        default_entity = DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY

    opts = (
        {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
        if config_entry is not None
        else {}
    )
    configured = str(params.get(key) or opts.get(key) or "").strip()
    if configured:
        return configured

    return default_entity if _get_hass_state(hass, default_entity) else ""


def _sigenergy_charger_config(config_entry: ConfigEntry, params: Dict[str, Any]) -> dict:
    """Resolve Sigenergy EV charger Modbus connection details."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_HOST,
        CONF_SIGENERGY_CHARGER_PORT,
        CONF_SIGENERGY_CHARGER_SLAVE_ID,
        CONF_SIGENERGY_CHARGER_TYPE,
        CONF_SIGENERGY_MODBUS_HOST,
        DEFAULT_SIGENERGY_CHARGER_PORT,
        DEFAULT_SIGENERGY_CHARGER_SLAVE_ID,
        SIGENERGY_CHARGER_EVAC,
    )

    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    host = (
        params.get("sigenergy_charger_host")
        or opts.get(CONF_SIGENERGY_CHARGER_HOST)
        or opts.get(CONF_SIGENERGY_MODBUS_HOST)
        or ""
    )
    return {
        "host": str(host).strip(),
        "port": int(
            params.get("sigenergy_charger_port")
            or opts.get(CONF_SIGENERGY_CHARGER_PORT)
            or DEFAULT_SIGENERGY_CHARGER_PORT
        ),
        "slave_id": int(
            params.get("sigenergy_charger_slave_id")
            or opts.get(CONF_SIGENERGY_CHARGER_SLAVE_ID)
            or DEFAULT_SIGENERGY_CHARGER_SLAVE_ID
        ),
        "charger_type": str(
            params.get("sigenergy_charger_type")
            or opts.get(CONF_SIGENERGY_CHARGER_TYPE)
            or SIGENERGY_CHARGER_EVAC
        ).lower(),
    }


def _sigenergy_charger_capability_payload(
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    hass: HomeAssistant | None = None,
) -> dict:
    """Return Sigenergy charger capability flags without touching Modbus."""
    charger_type = str(params.get("sigenergy_charger_type") or "").lower()
    if not charger_type and config_entry is not None:
        try:
            charger_type = _sigenergy_charger_config(config_entry, params)["charger_type"]
        except Exception:
            charger_type = ""

    try:
        from ..sigenergy_charger import (
            SIGENERGY_CHARGER_EVAC,
            sigenergy_charger_capabilities,
        )

        capabilities = sigenergy_charger_capabilities(charger_type or SIGENERGY_CHARGER_EVAC)
        payload = capabilities.as_dict()
    except Exception:
        normalized = charger_type or "evac"
        if normalized == "evdc":
            payload = {
                "charger_type": "evdc",
                "supports_start_stop": True,
                "supports_rate_control": False,
                "supports_restart_while_plugged": False,
                "control_strategy": "one_shot",
                "solar_control_strategy": "native_handoff",
            }
        else:
            payload = {
                "charger_type": "evac",
                "supports_start_stop": True,
                "supports_rate_control": True,
                "supports_restart_while_plugged": True,
                "control_strategy": "dynamic_rate",
                "solar_control_strategy": "dynamic_rate",
            }

    if payload.get("charger_type") == "evdc":
        from ..const import (
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
        )

        charge_entity = _resolve_sigenergy_evdc_power_limit_entity(
            hass,
            config_entry,
            params,
            limit_type="charge",
        )
        discharge_entity = _resolve_sigenergy_evdc_power_limit_entity(
            hass,
            config_entry,
            params,
            limit_type="discharge",
        )
        payload[CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY] = charge_entity
        payload[CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY] = discharge_entity
        if charge_entity:
            payload["supports_rate_control"] = True
            payload["solar_control_strategy"] = "dynamic_rate"

    return payload


def _with_sigenergy_charger_capabilities(
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    hass: HomeAssistant | None = None,
) -> Dict[str, Any]:
    """Attach Sigenergy charger capability flags to action params."""
    if str(params.get("charger_type") or "").lower() != "sigenergy":
        return params

    capabilities = _sigenergy_charger_capability_payload(config_entry, params, hass)
    params["sigenergy_charger_type"] = capabilities["charger_type"]
    params["supports_rate_control"] = capabilities["supports_rate_control"]
    params["supports_restart_while_plugged"] = capabilities["supports_restart_while_plugged"]
    params["control_strategy"] = capabilities["control_strategy"]
    params["solar_control_strategy"] = capabilities["solar_control_strategy"]
    params["charger_capabilities"] = capabilities
    for key in (
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
    ):
        if capabilities.get(key):
            params[key] = capabilities[key]
    return params


def _is_sigenergy_evdc(params: Dict[str, Any]) -> bool:
    """Return true when params target a Sigenergy EVDC charger."""
    return (
        str(params.get("charger_type") or "").lower() == "sigenergy"
        and str(params.get("sigenergy_charger_type") or "").lower() == "evdc"
    )


def _sigenergy_evdc_runtime(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """Return runtime state for EVDC one-shot restart protection."""
    from ..const import DOMAIN

    return (
        hass.data.setdefault(DOMAIN, {})
        .setdefault(config_entry.entry_id, {})
        .setdefault("sigenergy_evdc_runtime", {})
    )


async def _sigenergy_evdc_start_allowed(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Block EVDC restarts after a managed stop until an unplug is observed."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return True

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    if not runtime.get("blocked_until_unplugged"):
        return True

    config = _sigenergy_charger_config(config_entry, params)
    if not config.get("host"):
        _LOGGER.warning(
            "Sigenergy EVDC restart blocked until unplug/replug; no Modbus host available to clear lock"
        )
        return False

    controller = _new_sigenergy_charger(config)
    try:
        state = await controller.read_state()
        if state is not None and not state.is_connected and not state.is_charging:
            runtime.clear()
            _LOGGER.info("Sigenergy EVDC unplug/replug observed; clearing one-shot restart lock")
            return True
    except Exception as err:
        _LOGGER.debug("Sigenergy EVDC restart lock state read failed: %s", err)
    finally:
        await controller.disconnect()

    _LOGGER.warning(
        "Sigenergy EVDC restart blocked until the vehicle is physically unplugged/replugged"
    )
    return False


def _mark_sigenergy_evdc_started(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> None:
    """Remember that PowerSync has started an EVDC session on this plug-in."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    runtime["started_since_plug"] = True


def _mark_sigenergy_evdc_stopped(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> None:
    """Prevent EVDC restart until the next physical unplug/replug."""
    params = _with_sigenergy_charger_capabilities(config_entry, dict(params))
    if hass is None or not _is_sigenergy_evdc(params):
        return

    runtime = _sigenergy_evdc_runtime(hass, config_entry)
    if runtime.get("started_since_plug"):
        runtime["blocked_until_unplugged"] = True


def _new_sigenergy_charger(config: dict):
    """Return a configured Sigenergy EV charger controller."""
    from ..sigenergy_charger import SigenergyEVChargerController

    return SigenergyEVChargerController(**config)


def _shared_positive_write_guard(hass, config_entry, params, *, amps=None):
    """Capture exact shared authority for rechecking at each write boundary."""
    preserve_ready = params.get("_price_preserve_ready", lambda: True)
    solar_ready = params.get("_unmodeled_solar_write_ready", lambda: True)
    boost_ready = params.get("_evac_smart_boost_start_ready", lambda: True)
    physical = str(params.get("vehicle_id") or "")

    def policy_data_ready():
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical) if config_entry is not None else None
        return not (runtime and runtime.get("_policy_input_gaps")
                    and (runtime.get("params") or {}).get("owner_mode") == params.get("owner_mode"))

    if not params.get("shared_loadpoint_binding"):
        return lambda: preserve_ready() and solar_ready() and policy_data_ready()
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import resolve_shared_loadpoint_command, resolve_shared_profile_soc
    from .shared_start_receipt import generic_start_waiting
    profile = str(params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id") or "")
    lease = get_ev_ownership(hass, config_entry, physical)[1]
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical)
    session = runtime.get("session_id") if runtime else None
    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    paired = _shared_economic_request_for(entry, config_entry, params)
    coordinator = entry.get('optimization_coordinator')
    nonpositive_price = _nonpositive_shared_price_requires_grant(entry, params)
    adopted_pair = getattr(coordinator, '_adopted_shared_opportunity', None) if paired or nonpositive_price else None
    def checked():
        # SoC is required only for Smart Schedule positive commands.
        resolved = resolve_shared_loadpoint_command(hass, config_entry, profile, params)
        current = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical)
        return bool(preserve_ready() and solar_ready() and boost_ready() and policy_data_ready() and _shared_callback_authorized(config_entry, physical)
                    and lease is not None and get_ev_ownership(hass, config_entry, physical)[1] is lease
                    and current is runtime and (current is None or current.get("session_id") == session)
                    and (not current or not current.get("_smart_yield_solar_hold")
                         or params.get("_solar_reduction_only")
                         or _shared_smart_intent(hass, config_entry, physical, params) is True)
                    and not (current and current.get("_shared_start_waiting"))
                    and not (physical == "generic_ev" and generic_start_waiting(hass, config_entry, entry, current))
                    and not is_shared_stop_fenced(hass, config_entry, physical)
                    and resolved and resolved.get("vehicle_id") == physical
                    and (params.get('_shared_idle_free_grid') is not _SHARED_IDLE_FREE_GRID
                         or _shared_free_grid_authorized(hass, config_entry, physical, params))
                    and (not params.get("_optimizer_smart_start") or
                         _shared_smart_handover_adopted(hass, config_entry, physical, params))
                    and ("_opportunity_generation" not in params or
                         _shared_opportunity_handover_adopted(hass, config_entry, physical, params))
                    and _shared_economic_request_for(entry, config_entry, params) is paired
                    and _nonpositive_shared_price_requires_grant(entry, params) == nonpositive_price
                    and (not (paired or nonpositive_price)
                         or getattr(coordinator, '_adopted_shared_opportunity', None) is adopted_pair)
                    and (not (paired or nonpositive_price) or amps is None or amps <= (
                        _shared_opportunity_ceiling_amps(hass, config_entry, physical, params) or 0))
                    and (not nonpositive_price or (params.get('_opportunity_generation')
                         and _shared_opportunity_handover_adopted(hass, config_entry, physical, params)))
                    and _shared_economic_write_allowed(hass, config_entry, physical, params)
                    and not _shared_solar_target_reason(
                        hass, config_entry, profile,
                        _solar_surplus_target_soc(hass, config_entry, profile, params),
                    )
                    and ((params.get("owner_mode") or params.get("dynamic_mode")) != "smart_schedule"
                         or resolve_shared_profile_soc(hass, config_entry, profile) is not None))
    return checked


async def _start_sigenergy_charger(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    amps: int | None = None,
) -> bool:
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    config = _sigenergy_charger_config(config_entry, params)
    if not config["host"]:
        _LOGGER.error("Sigenergy charger start: no Modbus host configured")
        return False

    shared_guard = _shared_positive_write_guard(hass, config_entry, params, amps=amps)
    if not await _sigenergy_evdc_start_allowed(hass, config_entry, params):
        return False
    if not shared_guard():
        return False

    start_amps = amps
    if config["charger_type"] == "evdc" and amps is not None:
        if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
            return False
        start_amps = None

    controller = _new_sigenergy_charger(config)
    dispatched = False
    if (hass is not None and params.get("shared_loadpoint_binding")
            and config["charger_type"] == "evac" and start_amps is None):
        from .shared_start_receipt import record_dispatch

        physical = "sigenergy_charger"
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical)
        diagnostic_link = _opportunity_diagnostic_link(hass, config_entry)
        # With the limit already applied, this adapter call has exactly one
        # write: START. The guard runs after connection at the write seam.
        def authorize_observed_start():
            nonlocal dispatched
            if not shared_guard():
                return False
            dispatched = True
            record_dispatch(hass, config_entry, physical, params, runtime, physical_config=config)
            if diagnostic_link:
                _record_shared_start_evidence(hass, config_entry, params, 'sigenergy', 'shared_start_dispatched')
            return True

        start_guard = authorize_observed_start
    else:
        start_guard = shared_guard
    if params.get("shared_loadpoint_binding") or "_price_preserve_ready" in params or "_unmodeled_solar_write_ready" in params:
        controller._shared_write_authorized = start_guard
    try:
        success = await controller.start_charging(amps=start_amps)
        if success:
            _mark_sigenergy_evdc_started(hass, config_entry, params)
        return success
    finally:
        if dispatched:
            _record_shared_start_evidence(hass, config_entry, params, 'sigenergy', 'shared_start_observation')
        await controller.disconnect()


def _shared_generic_stop_authorized(hass, config_entry, physical, params):
    """Revalidate the exact fenced episode synchronously at the write boundary."""
    pending = _shared_stop_dispatch.get()
    if pending is None:
        return not params.get("shared_loadpoint_binding")
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile
    vehicles = _dynamic_ev_state.get(config_entry.entry_id, {})
    runtime = vehicles.get(physical)
    lease = pending.get("lease")
    lease_id, live = get_ev_ownership(hass, config_entry, physical)
    profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
    selected = resolve_active_shared_profile(hass, config_entry)
    direct = _direct_shared_stop_owner.get()
    handoff = bool(direct and direct[0] is asyncio.current_task() and direct[1] is runtime
                   and direct[2] is pending
                   and direct[3].get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION
                   and direct[3].get("_shared_handoff_outgoing_profile_id") == profile
                   and params.get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION
                   and params.get("_shared_handoff_outgoing_profile_id") == profile
                   and selected and selected != profile)
    return bool(runtime and runtime is pending.get("runtime")
                and (not pending.get("retry_guard") or pending["retry_guard"]())
                and vehicles is pending.get("vehicles")
                and runtime.get("pending_stop") is pending
                and runtime.get("session_id") == pending.get("session_id")
                and hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).get(physical) is pending
                and lease is not None and lease_id == physical and live is lease
                and all(lease.get(k) == v for k, v in pending["lease_identity"].items())
                and lease.get("active_profile_id") == profile
                and canonical_shared_loadpoint_id(config_entry, profile, "generic") == physical
                and _shared_stop_binding_snapshot(config_entry) == pending.get("binding_snapshot")
                and (selected == profile or handoff))


async def _stop_sigenergy_charger(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool | _EVACConnectRejectedBeforeDispatch:
    config = _sigenergy_charger_config(config_entry, params)
    if not config["host"]:
        _LOGGER.error("Sigenergy charger stop: no Modbus host configured")
        return False

    pending = _shared_stop_dispatch.get()
    if params.get("shared_loadpoint_binding") and pending is None:
        _LOGGER.warning("Shared Sigenergy stop blocked without fenced dispatch")
        return False
    controller = _new_sigenergy_charger(config)
    if pending is not None:
        from .ev_ownership import get_ev_ownership
        from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile

        physical = str(params.get("vehicle_id") or "")
        profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
        vehicles = _dynamic_ev_state.get(config_entry.entry_id, {})
        runtime = vehicles.get(physical)
        lease = pending.get("lease")
        session = pending.get("session_id")
        direct = _direct_shared_stop_owner.get()
        task = asyncio.current_task()

        def authorized():
            lease_id, current_lease = get_ev_ownership(hass, config_entry, physical)
            selected = resolve_active_shared_profile(hass, config_entry)
            handoff = bool(
                direct and _direct_shared_stop_owner.get() is direct
                and direct[0] is task and direct[1] is runtime and direct[2] is pending
                and direct[3].get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION
                and direct[3].get("_shared_handoff_outgoing_profile_id") == profile
                and params.get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION
                and params.get("_shared_handoff_outgoing_profile_id") == profile
                and selected and selected != profile
            )
            return bool(
                asyncio.current_task() is task and _shared_stop_dispatch.get() is pending
                and (not pending.get("retry_guard") or pending["retry_guard"]())
                and _dynamic_ev_state.get(config_entry.entry_id) is vehicles
                and runtime is not None and vehicles.get(physical) is runtime
                and runtime.get("pending_stop") is pending and runtime.get("session_id") == session
                and hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).get(physical) is pending
                and lease is not None and lease_id == physical and current_lease is lease
                and all(lease.get(k) == v for k, v in pending["lease_identity"].items())
                and lease.get("active_profile_id") == profile
                and canonical_shared_loadpoint_id(config_entry, profile, "sigenergy") == physical
                and _shared_stop_binding_snapshot(config_entry) == pending.get("binding_snapshot")
                and (selected == profile or handoff)
            )

        def write_authorized():
            if not authorized():
                return False
            _mark_shared_stop_dispatch()
            return True

        controller._shared_write_authorized = write_authorized
    else:
        authorized = None
    try:
        if pending is not None:
            assert authorized is not None
            if not authorized():
                return False
            connected = await controller.connect()
            if not authorized():
                return False
            if not connected:
                if connected is False and config["charger_type"] == "evac":
                    return _EVAC_CONNECT_REJECTED
                return False
        success = await controller.stop_charging()
        if success:
            _mark_sigenergy_evdc_stopped(hass, config_entry, params)
        return success
    finally:
        await controller.disconnect()


async def _set_sigenergy_charger_amps(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    config = _sigenergy_charger_config(config_entry, params)
    if config["charger_type"] == "evdc":
        return await _set_sigenergy_evdc_charge_power_limit(
            hass,
            config_entry,
            params,
            amps,
        )
    if not config["host"]:
        _LOGGER.error("Sigenergy charger set amps: no Modbus host configured")
        return False

    controller = _new_sigenergy_charger(config)
    if params.get("shared_loadpoint_binding") or "_price_preserve_ready" in params or "_unmodeled_solar_write_ready" in params:
        setattr(controller, '_shared_write_authorized', _shared_positive_write_guard(hass, config_entry, params, amps=amps))
    try:
        return await controller.set_charging_amps(amps)
    finally:
        await controller.disconnect()


async def _set_sigenergy_evdc_charge_power_limit(
    hass: HomeAssistant | None,
    config_entry: ConfigEntry | None,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    """Set EVDC max charging power through the HA number entity when available."""
    entity_id = _resolve_sigenergy_evdc_power_limit_entity(
        hass,
        config_entry,
        params,
        limit_type="charge",
    )
    if not entity_id:
        _LOGGER.info(
            "Sigenergy EVDC charge power limit entity unavailable; keeping start/stop-only control"
        )
        return True

    if not hass:
        _LOGGER.error("Sigenergy EVDC charge power limit requires Home Assistant context")
        return False

    voltage = _coerce_positive_float(params.get("voltage")) or 240.0
    phases = _coerce_positive_int(params.get("phases"), 1) or 1
    target_kw = max(0.0, round((int(amps) * voltage * phases) / 1000, 2))

    state = _get_hass_state(hass, entity_id)
    min_kw = 0.0
    max_kw = SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW
    if state is not None:
        try:
            min_kw = float(state.attributes.get("min", min_kw))
        except (TypeError, ValueError):
            min_kw = 0.0
        try:
            max_kw = float(state.attributes.get("max", max_kw))
        except (TypeError, ValueError):
            max_kw = SIGENERGY_EVDC_DEFAULT_POWER_LIMIT_KW
    target_kw = round(max(min_kw, min(max_kw, target_kw)), 2)

    try:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": target_kw},
            blocking=True,
        )
        _LOGGER.info("Set Sigenergy EVDC charge power limit to %.2fkW via %s", target_kw, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("Sigenergy EVDC charge power limit update failed via %s: %s", entity_id, err)
        return False




async def _execute_single_action(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    action_type: str,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Execute a single action.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        action_type: Type of action to execute
        params: Action parameters
        context: Optional context with time_window_start, time_window_end, timezone

    Returns:
        True if action executed successfully
    """
    if action_type == "set_backup_reserve":
        return await _action_set_backup_reserve(hass, config_entry, params)
    elif action_type == "preserve_charge":
        return await _action_preserve_charge(hass, config_entry)
    elif action_type == "set_operation_mode":
        return await _action_set_operation_mode(hass, config_entry, params)
    elif action_type == "force_discharge":
        return await _action_force_discharge(hass, config_entry, params)
    elif action_type == "force_charge":
        return await _action_force_charge(hass, config_entry, params)
    elif action_type == "curtail_inverter":
        return await _action_curtail_inverter(hass, config_entry, params)
    elif action_type == "restore_inverter":
        return await _action_restore_inverter(hass, config_entry)
    elif action_type == "send_notification":
        return await _action_send_notification(hass, params)
    elif action_type == "set_grid_export":
        return await _action_set_grid_export(hass, config_entry, params)
    elif action_type == "set_grid_charging":
        return await _action_set_grid_charging(hass, config_entry, params)
    elif action_type == "set_storm_watch":
        return await _action_set_storm_watch(hass, config_entry, params)
    elif action_type == "set_off_grid_ev_reserve":
        return await _action_set_off_grid_ev_reserve(hass, config_entry, params)
    elif action_type == "set_vpp_enrollment":
        return await _action_set_vpp_enrollment(hass, config_entry, params)
    elif action_type == "restore_normal":
        return await _action_restore_normal(hass, config_entry)
    elif action_type == "set_amber_forecast_type":
        return await _action_set_amber_forecast_type(hass, config_entry, params)
    elif action_type == "set_charge_rate":
        return await _action_set_charge_rate(hass, config_entry, params)
    elif action_type == "set_discharge_rate":
        return await _action_set_discharge_rate(hass, config_entry, params)
    elif action_type == "set_export_limit":
        return await _action_set_export_limit(hass, config_entry, params)
    # EV Charging Actions (pass context for time window support)
    elif action_type == "start_ev_charging":
        if params.get("skip_ownership"):
            return await _action_start_ev_charging(
                hass,
                config_entry,
                params,
                context,
            )
        return await _start_manual_ev_charging(
            hass,
            config_entry,
            params,
            context,
        )
    elif action_type == "stop_ev_charging":
        context_vehicle_id = context.get("ev_vehicle_id") if context else None
        if (
            context_vehicle_id
            and not params.get("vehicle_id")
            and not params.get("vehicle_vin")
        ):
            params = {**params, "vehicle_vin": context_vehicle_id}
        success = await _action_stop_ev_charging(hass, config_entry, params)
        if success and not params.get("skip_ownership"):
            from .ev_ownership import record_manual_stop_hold

            loadpoint_id = _canonical_manual_stop_loadpoint_id(config_entry, params)
            # Resolve which vehicle to scope the restart-suppression hold to
            # BEFORE clearing tracked session state below — a "_default"
            # loadpoint_id makes clear_tracked_ev_charging_session drop every
            # tracked vehicle's dynamic-session entry (the "_default ↔ VIN
            # overlap" stop-all behavior), which would erase the very
            # "who was actively charging" signal this resolution depends on.
            hold_vehicle_id = await _resolve_manual_stop_hold_vehicle_id(
                hass, config_entry, params, loadpoint_id
            )
            await clear_tracked_ev_charging_session(
                hass,
                config_entry,
                loadpoint_id,
                reason=params.get("reason", "Manual automation stop"),
            )
            if hold_vehicle_id is not None:
                record_manual_stop_hold(
                    hass,
                    config_entry,
                    hold_vehicle_id,
                    reason=params.get("reason", "Manual automation stop"),
                )
        return success
    elif action_type == "set_ev_charge_limit":
        return await _action_set_ev_charge_limit(hass, config_entry, params)
    elif action_type == "set_ev_charging_amps":
        return await _action_set_ev_charging_amps(hass, config_entry, params)
    elif action_type == "start_ev_charging_dynamic":
        return await _action_start_ev_charging_dynamic(hass, config_entry, params, context)
    elif action_type == "stop_ev_charging_dynamic":
        return await _action_stop_ev_charging_dynamic(hass, config_entry, params)
    elif action_type == "enable_optimizer":
        return await _action_enable_optimizer(hass, config_entry)
    elif action_type == "disable_optimizer":
        return await _action_disable_optimizer(hass, config_entry)
    elif action_type == "powerwall_go_off_grid":
        return await _action_powerwall_off_grid(hass, config_entry, "go_off_grid")
    elif action_type == "powerwall_reconnect_grid":
        return await _action_powerwall_off_grid(hass, config_entry, "reconnect")
    else:
        _LOGGER.warning(f"Unknown action type: {action_type}")
        return False


async def _action_powerwall_off_grid(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    action: str,
) -> bool:
    """Dispatch an automation into the Powerwall local off-grid service.

    Wraps ``power_sync.powerwall_go_off_grid`` / ``powerwall_reconnect_grid``
    with a single retry. Raises no exceptions — returns False on failure so
    the automation engine can surface a notification.
    """
    from ..const import DOMAIN
    service = (
        "powerwall_go_off_grid" if action == "go_off_grid" else "powerwall_reconnect_grid"
    )
    try:
        await hass.services.async_call(DOMAIN, service, {}, blocking=True)
        return True
    except Exception as e:
        _LOGGER.error(f"powerwall local {action} failed: {e}")
        return False


async def _action_set_backup_reserve(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set battery backup reserve percentage.

    Supports both Tesla Powerwall and SigEnergy systems.
    """
    from ..const import DOMAIN, SERVICE_SET_BACKUP_RESERVE

    # Accept both "percent" and "reserve_percent" for flexibility
    reserve_percent = params.get("percent") or params.get("reserve_percent")
    if reserve_percent is None:
        _LOGGER.error("set_backup_reserve: missing percent parameter")
        return False

    # Clamp to valid range
    reserve_percent = max(0, min(100, int(reserve_percent)))

    for attempt in range(10):
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_BACKUP_RESERVE,
                {"percent": reserve_percent, "source": "automation"},
                blocking=True,
            )
            if attempt > 0:
                _LOGGER.info(f"set_backup_reserve succeeded on attempt {attempt + 1}")
            return True
        except Exception as e:
            delay = min(60, 5 * (2 ** attempt))  # 5, 10, 20, 40, 60, 60...
            _LOGGER.warning(f"set_backup_reserve attempt {attempt + 1}/10 failed: {e} — retrying in {delay}s")
            await asyncio.sleep(delay)
    _LOGGER.error(f"Failed to set backup reserve to {reserve_percent}% after 10 attempts")
    return False


async def _action_preserve_charge(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Prevent battery discharge."""
    if _is_sigenergy(config_entry):
        # Sigenergy: Set discharge rate limit to 0 to prevent discharge
        controller = await _get_sigenergy_controller(config_entry)
        if not controller:
            _LOGGER.error("preserve_charge: Sigenergy Modbus not configured")
            return False
        try:
            result = await controller.set_discharge_rate_limit(0)
            if result:
                _LOGGER.info("Sigenergy: Set discharge rate to 0 (preserve charge)")
            return result
        except Exception as e:
            _LOGGER.error(f"Failed to preserve charge (Sigenergy): {e}")
            return False
        finally:
            await controller.disconnect()

    from ..const import DOMAIN, SERVICE_SET_BACKUP_RESERVE
    if not _is_tesla_battery(config_entry):
        _LOGGER.debug("preserve_charge not supported for this non-Tesla system")
        return None

    current_soc = _get_current_home_battery_soc(hass, config_entry)
    if current_soc is None:
        _LOGGER.error("preserve_charge: could not determine current home battery SOC")
        return False

    reserve_percent = _tesla_preserve_reserve_percent(current_soc)
    if current_soc > 80 and reserve_percent == 80:
        _LOGGER.info(
            "preserve_charge: Tesla rejects backup reserve values 81-99%%; "
            "holding at 80%% for current SOC %d%%",
            current_soc,
        )

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_BACKUP_RESERVE,
            {
                "percent": reserve_percent,
                "source": "automation_preserve_charge",
            },
            blocking=True,
        )
        _LOGGER.info(
            "preserve_charge: set Tesla backup reserve to %d%% (current SOC %d%%)",
            reserve_percent,
            current_soc,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to preserve charge: {e}")
        return False


async def _action_set_operation_mode(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set battery operation mode (Tesla only)."""
    if _is_sigenergy(config_entry):
        _LOGGER.warning("set_operation_mode not supported for Sigenergy")
        return False

    from ..const import DOMAIN, SERVICE_SET_OPERATION_MODE

    mode = params.get("mode")
    if not mode:
        _LOGGER.error("set_operation_mode: missing mode parameter")
        return False

    valid_modes = ["self_consumption", "autonomous", "backup"]
    if mode not in valid_modes:
        _LOGGER.error(f"set_operation_mode: invalid mode '{mode}'")
        return False

    for attempt in range(10):
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_OPERATION_MODE,
                {"mode": mode, "source": "automation"},
                blocking=True,
            )
            if attempt > 0:
                _LOGGER.info(f"set_operation_mode succeeded on attempt {attempt + 1}")
            return True
        except Exception as e:
            delay = min(60, 5 * (2 ** attempt))  # 5, 10, 20, 40, 60, 60...
            _LOGGER.warning(f"set_operation_mode attempt {attempt + 1}/10 failed: {e} — retrying in {delay}s")
            await asyncio.sleep(delay)
    _LOGGER.error(f"Failed to set operation mode to {mode} after 10 attempts")
    return False


async def _action_force_discharge(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Force battery discharge for a specified duration."""
    # Web app stores as "minutes", mobile app as "duration_minutes", HA automations as "duration"
    duration = params.get("duration") or params.get("duration_minutes") or params.get("minutes", 30)

    from ..const import DOMAIN, SERVICE_FORCE_DISCHARGE

    try:
        service_data: Dict[str, Any] = {"duration": duration, "source": "automation"}
        power_w = params.get("power_w")
        if power_w is not None:
            service_data["power_w"] = int(power_w)
        if _is_tesla_battery(config_entry):
            response = await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_DISCHARGE,
                service_data,
                blocking=True,
                return_response=True,
            )
            if not isinstance(response, Mapping) or response.get("success") is not True:
                error = response.get("error") if isinstance(response, Mapping) else None
                _LOGGER.warning(
                    "Tesla force discharge automation was not confirmed%s",
                    f": {error}" if error else "",
                )
                return False
        else:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_DISCHARGE,
                service_data,
                blocking=True,
            )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to activate force discharge: {e}")
        return False


async def _action_force_charge(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Force battery charge for a specified duration."""
    # Web app stores as "minutes", mobile app as "duration_minutes", HA automations as "duration"
    duration = params.get("duration") or params.get("duration_minutes") or params.get("minutes", 60)

    from ..const import DOMAIN, SERVICE_FORCE_CHARGE

    try:
        service_data: Dict[str, Any] = {"duration": duration, "source": "automation"}
        power_w = params.get("power_w")
        if power_w is not None:
            service_data["power_w"] = int(power_w)
        if _is_tesla_battery(config_entry):
            response = await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_CHARGE,
                service_data,
                blocking=True,
                return_response=True,
            )
            if not isinstance(response, Mapping) or response.get("success") is not True:
                error = response.get("error") if isinstance(response, Mapping) else None
                _LOGGER.warning(
                    "Tesla force charge automation was not confirmed%s",
                    f": {error}" if error else "",
                )
                return False
        else:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_FORCE_CHARGE,
                service_data,
                blocking=True,
            )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to activate force charge: {e}")
        return False


async def _action_enable_optimizer(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> bool:
    """Enable the LP optimizer via opt_coordinator.set_settings().

    Uses the same code path as the mobile app to avoid triggering a full
    integration reload. The set_settings() method sets _skip_reload before
    updating the config entry, so the options listener skips the reload.
    """
    from ..const import DOMAIN

    try:
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator:
            await opt_coordinator.set_settings({"enabled": True})
            _LOGGER.info("Optimizer enabled via automation action (set_settings path)")
        else:
            # Fallback: no coordinator exists because Smart Optimization was
            # disabled at setup. Persist enabled state and let the options
            # listener reload so setup can create the coordinator.
            from ..const import CONF_OPTIMIZATION_ENABLED, CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_POWERSYNC
            new_data = dict(config_entry.data)
            new_options = dict(config_entry.options)
            new_data[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC
            new_options[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC
            new_options[CONF_OPTIMIZATION_ENABLED] = True
            hass.config_entries.async_update_entry(config_entry, data=new_data, options=new_options)
            _LOGGER.info("Optimizer enabled via automation action (direct config path; reload required)")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to enable optimizer: {e}")
        return False


async def _action_disable_optimizer(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> bool:
    """Disable the LP optimizer and restore normal battery operation.

    Uses opt_coordinator.set_settings() to avoid triggering a full
    integration reload (same path as the mobile app).
    """
    from ..const import DOMAIN, SERVICE_RESTORE_NORMAL

    try:
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator:
            await opt_coordinator.set_settings({"enabled": False})
            _LOGGER.info("Optimizer disabled via automation action (set_settings path)")
        else:
            # Fallback: no coordinator, update config directly with skip flag
            entry_data["_skip_reload"] = True
            from ..const import CONF_OPTIMIZATION_ENABLED, CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE
            new_data = dict(config_entry.data)
            new_options = dict(config_entry.options)
            new_data[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_NATIVE
            new_options[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_NATIVE
            new_options[CONF_OPTIMIZATION_ENABLED] = False
            hass.config_entries.async_update_entry(config_entry, data=new_data, options=new_options)
            _LOGGER.info("Optimizer disabled via automation action (direct config path)")
        # Restore normal battery operation so the battery isn't stuck in a forced mode
        try:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_RESTORE_NORMAL,
                {"source": "automation", "_native_control": True},
                blocking=True,
            )
        except Exception as restore_err:
            _LOGGER.warning(f"disable_optimizer: restore_normal failed (non-fatal): {restore_err}")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to disable optimizer: {e}")
        return False


async def _action_curtail_inverter(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Curtail AC-coupled solar inverter (works for both Tesla and Sigenergy)."""
    from ..const import DOMAIN, SERVICE_CURTAIL_INVERTER

    # Service expects "mode": "load_following" or "shutdown"
    # Accept both "mode" and "curtailment_mode" for flexibility
    # Default to "load_following" (limit to home load / zero-export)
    mode = params.get("mode") or params.get("curtailment_mode", "load_following")

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CURTAIL_INVERTER,
            {"mode": mode},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to curtail inverter: {e}")
        return False


async def _action_send_notification(
    hass: HomeAssistant,
    params: Dict[str, Any]
) -> bool:
    """Send push notification via Expo Push API to the PowerSync mobile app."""
    message = params.get("message", "Automation triggered")
    title = params.get("title", "PowerSync")

    try:
        # Send push notification to PowerSync app via Expo Push API
        await _send_expo_push(hass, title, message, notification_type="automation")
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to send notification: {e}")
        return False


async def _send_expo_push(
    hass: HomeAssistant,
    title: str,
    message: str,
    *,
    notification_type: str | None = None,
) -> None:
    """Send Expo pushes to devices that accept this notification type."""
    from ..const import DOMAIN
    import aiohttp

    _LOGGER.info(f"📱 PUSH DEBUG: Attempting to send notification - Title: '{title}', Message: '{message}'")

    # Get registered push tokens
    push_tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {})
    if not push_tokens:
        _LOGGER.warning("📱 PUSH DEBUG: No push tokens registered in hass.data[DOMAIN]['push_tokens'], skipping notification")
        return

    _LOGGER.info(f"📱 PUSH DEBUG: Found {len(push_tokens)} registered push token(s)")

    preferences = None
    if notification_type is not None:
        from ..notification_preferences import async_get_notification_preferences

        preferences = await async_get_notification_preferences(hass)

    # Prepare messages for Expo Push API
    messages = []
    skipped_tokens = 0
    for _device_id, token_data in push_tokens.items():
        token = token_data.get("token")
        if (
            notification_type is not None and preferences is not None and token
            and not preferences.allows(token, notification_type)
        ):
            continue
        platform = token_data.get("platform", "unknown")
        device = token_data.get("device_name", "unknown")
        registered_at = token_data.get("registered_at", "unknown")
        _LOGGER.info(
            "📱 PUSH DEBUG: Token entry - platform=%s, device=%s, registered_at=%s",
            platform,
            device,
            registered_at,
        )

        if token and token.startswith("ExponentPushToken"):
            messages.append({
                "to": token,
                "title": title,
                "body": message,
                "sound": "default",
                "priority": "high",
                "channelId": "default",  # Android channel ID
            })
            _LOGGER.info(f"📱 PUSH DEBUG: Including token for {device} ({platform})")
        else:
            skipped_tokens += 1
            _LOGGER.warning(
                "📱 PUSH DEBUG: Skipping invalid push token for %s (%s)",
                device,
                platform,
            )

    if not messages:
        _LOGGER.debug("No eligible push devices (skipped %d invalid tokens)", skipped_tokens)
        return

    _LOGGER.info(f"📱 PUSH DEBUG: Sending {len(messages)} message(s) to Expo Push API")

    # Send to Expo Push API
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://exp.host/--/api/v2/push/send",
                json=messages,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
            ) as response:
                response_text = await response.text()
                _LOGGER.info(f"📱 PUSH DEBUG: Expo API response status: {response.status}")
                _LOGGER.info(f"📱 PUSH DEBUG: Expo API response body: {response_text}")

                if response.status == 200:
                    try:
                        result = await response.json()
                        # Check individual ticket status
                        data = result.get("data", [])
                        for i, ticket in enumerate(data):
                            status = ticket.get("status")
                            ticket_id = ticket.get("id", "no-id")
                            if status == "ok":
                                _LOGGER.info(f"📱 PUSH DEBUG: Ticket {i+1}/{len(data)} - SUCCESS (id={ticket_id})")
                            else:
                                # Error in ticket
                                error_msg = ticket.get("message", "unknown error")
                                error_details = ticket.get("details", {})
                                _LOGGER.error(f"📱 PUSH DEBUG: Ticket {i+1}/{len(data)} - FAILED: {error_msg}")
                                _LOGGER.error(f"📱 PUSH DEBUG: Error details: {error_details}")
                                # Common errors:
                                # - DeviceNotRegistered: FCM token is invalid/expired
                                # - MessageTooBig: Payload too large
                                # - MessageRateExceeded: Too many messages
                                # - MismatchSenderId: FCM sender ID mismatch
                                # - InvalidCredentials: FCM credentials not configured in Expo
                                if "InvalidCredentials" in str(error_details) or "InvalidCredentials" in error_msg:
                                    _LOGGER.error("📱 PUSH DEBUG: ⚠️ FCM credentials may not be configured in Expo! "
                                                "Upload google-services.json to Expo for Android push notifications.")
                                if "DeviceNotRegistered" in str(error_details) or "DeviceNotRegistered" in error_msg:
                                    _LOGGER.error("📱 PUSH DEBUG: ⚠️ Device token is no longer valid. "
                                                "App may need to re-register for push notifications.")
                    except Exception as parse_err:
                        _LOGGER.error(f"📱 PUSH DEBUG: Failed to parse Expo response: {parse_err}")
                else:
                    _LOGGER.error(f"📱 PUSH DEBUG: Expo Push API HTTP error: {response.status} - {response_text}")
    except Exception as e:
        _LOGGER.error(f"📱 PUSH DEBUG: Exception sending Expo push notification: {e}", exc_info=True)


async def _action_set_grid_export(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set grid export rule (Tesla only)."""
    from ..const import DOMAIN, SERVICE_SET_GRID_EXPORT
    if not _is_tesla_battery(config_entry):
        _LOGGER.debug("set_grid_export not supported for non-Tesla systems")
        return None

    # Accept both "rule" and "grid_export_rule" for flexibility
    rule = params.get("rule") or params.get("grid_export_rule")
    if not rule:
        _LOGGER.error("set_grid_export: missing rule parameter")
        return False

    valid_rules = ["never", "pv_only", "battery_ok"]
    if rule not in valid_rules:
        _LOGGER.error(f"set_grid_export: invalid rule '{rule}'")
        return False

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_GRID_EXPORT,
            {"rule": rule, "source": "automation"},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set grid export: {e}")
        return False


async def _action_set_grid_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Enable or disable grid charging (Tesla only)."""
    if _is_sigenergy(config_entry):
        _LOGGER.warning("set_grid_charging not supported for Sigenergy")
        return False

    from ..const import DOMAIN, SERVICE_SET_GRID_CHARGING

    enabled = params.get("enabled", True)

    try:
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_GRID_CHARGING,
            {"enabled": enabled, "source": "automation"},
            blocking=True,
            return_response=True,
        )
        return isinstance(response, dict) and response.get("success") is True
    except Exception as e:
        _LOGGER.error(f"Failed to set grid charging: {e}")
        return False


async def _action_set_storm_watch(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Enable or disable Tesla Storm Watch via the set_storm_watch service."""
    from ..const import DOMAIN

    enabled = bool(params.get("enabled", True))
    try:
        await hass.services.async_call(
            DOMAIN, "set_storm_watch", {"enabled": enabled}, blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set Storm Watch: {e}")
        return False


async def _action_set_off_grid_ev_reserve(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Set off-grid vehicle charging reserve percent."""
    from ..const import DOMAIN

    percent = params.get("off_grid_ev_reserve_percent")
    if percent is None:
        percent = params.get("percent")
    if percent is None:
        _LOGGER.error("set_off_grid_ev_reserve: missing percent parameter")
        return False
    try:
        percent = int(percent)
    except (ValueError, TypeError):
        _LOGGER.error("set_off_grid_ev_reserve: invalid percent %r", percent)
        return False
    percent = max(0, min(100, percent))

    try:
        await hass.services.async_call(
            DOMAIN, "set_off_grid_ev_reserve", {"percent": percent}, blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set off-grid EV reserve: {e}")
        return False


async def _action_set_vpp_enrollment(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Enroll or unenroll the site in a Tesla VPP / grid-services program."""
    from ..const import DOMAIN

    program_id = params.get("vpp_program_id") or params.get("program_id")
    if not program_id:
        _LOGGER.error("set_vpp_enrollment: missing program_id parameter")
        return False
    # Automation UI reuses the `enabled` key for clarity alongside storm_watch/grid_charging
    enrolled = params.get("enrolled")
    if enrolled is None:
        enrolled = params.get("enabled", True)
    enrolled = bool(enrolled)

    try:
        await hass.services.async_call(
            DOMAIN,
            "set_vpp_enrollment",
            {"program_id": str(program_id), "enrolled": enrolled},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to set VPP enrollment: {e}")
        return False


async def _action_set_amber_forecast_type(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Switch the Amber forecast type (predicted/low/high).

    Updates the config entry options and triggers a TOU sync so the new
    forecast type takes effect immediately.
    """
    from ..const import DOMAIN, CONF_AMBER_FORECAST_TYPE

    forecast_type = params.get("forecast_type", "predicted")
    if forecast_type not in ("predicted", "low", "high"):
        _LOGGER.error("Invalid Amber forecast type: %s (must be predicted, low, or high)", forecast_type)
        return False

    try:
        new_options = dict(config_entry.options)
        new_options[CONF_AMBER_FORECAST_TYPE] = forecast_type
        hass.config_entries.async_update_entry(config_entry, options=new_options)
        _LOGGER.info("Amber forecast type changed to '%s' via automation", forecast_type)

        # Trigger a TOU sync so the new forecast type takes effect immediately
        try:
            await hass.services.async_call(DOMAIN, "sync_tou", {}, blocking=True)
        except Exception:
            pass  # Non-critical — next scheduled sync will pick it up

        return True
    except Exception as e:
        _LOGGER.error("Failed to set Amber forecast type: %s", e)
        return False


async def _action_restore_normal(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Restore normal battery operation (cancel force charge/discharge)."""
    from ..const import DOMAIN, SERVICE_RESTORE_NORMAL

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESTORE_NORMAL,
            {"source": "automation"},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to restore normal: {e}")
        return False


async def _action_set_charge_rate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set charge rate limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_charge_rate only supported for Sigenergy")
        return False

    # Accept both "rate" and "rate_limit_kw" for flexibility
    rate_kw = params.get("rate") or params.get("rate_limit_kw")
    if rate_kw is None:
        _LOGGER.error("set_charge_rate: missing rate parameter")
        return False

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_charge_rate: Sigenergy Modbus not configured")
        return False

    try:
        # Clamp to valid range (0-10 kW typical)
        rate_kw = max(0, min(10, float(rate_kw)))
        result = await controller.set_charge_rate_limit(rate_kw)
        if result:
            _LOGGER.info(f"Set charge rate limit to {rate_kw} kW")
        return result
    except Exception as e:
        _LOGGER.error(f"Failed to set charge rate: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_set_discharge_rate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set discharge rate limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_discharge_rate only supported for Sigenergy")
        return False

    # Accept both "rate" and "rate_limit_kw" for flexibility
    rate_kw = params.get("rate") or params.get("rate_limit_kw")
    if rate_kw is None:
        _LOGGER.error("set_discharge_rate: missing rate parameter")
        return False

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_discharge_rate: Sigenergy Modbus not configured")
        return False

    try:
        # Clamp to valid range (0-10 kW typical)
        rate_kw = max(0, min(10, float(rate_kw)))
        result = await controller.set_discharge_rate_limit(rate_kw)
        if result:
            _LOGGER.info(f"Set discharge rate limit to {rate_kw} kW")
        return result
    except Exception as e:
        _LOGGER.error(f"Failed to set discharge rate: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_set_export_limit(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """Set export power limit (Sigenergy only)."""
    if not _is_sigenergy(config_entry):
        _LOGGER.warning("set_export_limit only supported for Sigenergy")
        return False

    # Accept both "limit" and "export_limit_kw" for flexibility
    # None means unlimited
    limit_kw = params.get("limit")
    if limit_kw is None:
        limit_kw = params.get("export_limit_kw")

    controller = await _get_sigenergy_controller(config_entry)
    if not controller:
        _LOGGER.error("set_export_limit: Sigenergy Modbus not configured")
        return False

    entry_data = None
    prior_owner = None
    try:
        # Validate before accepting register ownership; malformed actions have
        # no physical side effect and must not disarm an active DC decision.
        if limit_kw is not None:
            limit_kw = max(0, min(10, float(limit_kw)))
        # This action is a one-shot register owner, not a DC policy decision.
        # Fence any queued reassertion before the awaited Modbus command.
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        prior_owner = entry_data.get("sigenergy_export_limit_owner", "normal")
        if prior_owner == "manual_force":
            _LOGGER.info("Export-limit action deferred: manual Force Discharge owns the register")
            return False
        entry_data["sigenergy_export_limit_owner"] = "explicit"
        if limit_kw is None:
            # Unlimited export
            result = await controller.restore_export_limit(still_eligible=lambda: (
                entry_data.get("sigenergy_export_limit_owner") == "explicit"
            ))
            _LOGGER.info("Restored unlimited export")
        else:
            result = await controller.set_export_limit(limit_kw, still_eligible=lambda: (
                entry_data.get("sigenergy_export_limit_owner") == "explicit"
            ))
            _LOGGER.info(f"Set export limit to {limit_kw} kW")
        if prior_owner == "dc_zero" and (limit_kw is None or limit_kw > 0):
            # Do not infer a positive ceiling from a Modbus ACK. An action
            # explicitly hands off once; a confirmed unchanged zero remains
            # under DC ownership, and an unknown readback fails closed.
            try:
                actual = await controller._get_current_export_limit()
            except Exception:
                actual = None
            if actual == controller.EXPORT_LIMIT_ZERO:
                entry_data["sigenergy_export_limit_owner"] = "dc_zero"
                return False
            if actual is None:
                return False
        return result
    except Exception as e:
        if (isinstance(entry_data, dict) and prior_owner == "dc_zero"
                and entry_data.get("sigenergy_export_limit_owner") == "explicit"):
            # The action may have failed before changing the physical cap.
            # Re-arm only on fresh proof that the prior zero is still present.
            try:
                if await controller._get_current_export_limit() == controller.EXPORT_LIMIT_ZERO:
                    entry_data["sigenergy_export_limit_owner"] = "dc_zero"
            except Exception:
                pass
        _LOGGER.error(f"Failed to set export limit: {e}")
        return False
    finally:
        await controller.disconnect()


async def _action_restore_inverter(
    hass: HomeAssistant,
    config_entry: ConfigEntry
) -> bool:
    """Restore inverter to normal operation."""
    from ..const import DOMAIN, SERVICE_RESTORE_INVERTER

    try:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESTORE_INVERTER,
            {},
            blocking=True,
        )
        return True
    except Exception as e:
        _LOGGER.error(f"Failed to restore inverter: {e}")
        return False


# =============================================================================
# EV Charging Actions (Tesla Fleet/Teslemetry or Tesla BLE via Home Assistant)
# =============================================================================


def _pre_charge_wake_entity(params: Dict[str, Any]) -> str:
    """Return the configured pre-charge wake entity, if any."""
    for key in PRE_CHARGE_WAKE_ENTITY_KEYS:
        value = str(params.get(key) or "").strip()
        if value:
            return value
    return ""


def _has_pre_charge_wake(params: Dict[str, Any]) -> bool:
    """Return whether a charger start should run a wake sequence first."""
    return bool(_pre_charge_wake_entity(params))


def _pre_charge_wake_duration(params: Dict[str, Any]) -> int:
    """Return the wake hold duration in seconds, clamped to a safe range."""
    raw_value = None
    for key in PRE_CHARGE_WAKE_DURATION_KEYS:
        if params.get(key) is not None:
            raw_value = params.get(key)
            break

    if raw_value is None:
        raw_value = DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS

    try:
        seconds = int(float(raw_value))
    except (TypeError, ValueError):
        seconds = DEFAULT_PRE_CHARGE_WAKE_DURATION_SECONDS

    return max(0, min(MAX_PRE_CHARGE_WAKE_DURATION_SECONDS, seconds))


def _split_pre_charge_wake_service(
    entity_domain: str,
    configured: Any,
    default_domain: str,
    default_service: str,
) -> tuple[str, str]:
    """Resolve a wake service override into HA service domain/name."""
    value = str(configured or "").strip()
    if not value:
        return default_domain, default_service

    if "." in value:
        service_domain, service = value.split(".", 1)
    else:
        service_domain, service = entity_domain, value

    return service_domain.strip(), service.strip()


def _pre_charge_wake_service_data(params: Dict[str, Any], key: str) -> dict:
    """Return optional extra service data for the wake service."""
    value = params.get(key)
    return dict(value) if isinstance(value, dict) else {}


def _default_pre_charge_wake_services(
    entity_domain: str,
    params: Dict[str, Any],
) -> tuple[tuple[str, str], tuple[str, str] | None]:
    """Return default on/off service calls for a wake entity."""
    if entity_domain == "button":
        on_default = ("button", "press")
        off_default = None
    elif entity_domain in ("script", "scene"):
        on_default = (entity_domain, "turn_on")
        off_default = None
    else:
        on_default = (entity_domain, "turn_on")
        off_default = (entity_domain, "turn_off")

    on_service = _split_pre_charge_wake_service(
        entity_domain,
        params.get("pre_charge_wake_on_service"),
        on_default[0],
        on_default[1],
    )

    off_override = params.get("pre_charge_wake_off_service")
    if str(off_override or "").strip().lower() in ("none", "skip", "disabled"):
        off_service = None
    elif off_default is None and not off_override:
        off_service = None
    else:
        fallback = off_default or (entity_domain, "turn_off")
        off_service = _split_pre_charge_wake_service(
            entity_domain,
            off_override,
            fallback[0],
            fallback[1],
        )

    return on_service, off_service


async def _run_pre_charge_wake_sequence(
    hass: HomeAssistant,
    params: Dict[str, Any],
    charger_type: str,
) -> bool:
    """Run an optional EV wake action before enabling a non-Tesla charger."""
    entity_id = _pre_charge_wake_entity(params)
    if not entity_id:
        return True

    if params.get(PRE_CHARGE_WAKE_DONE_KEY) == entity_id:
        return True

    if "." not in entity_id:
        _LOGGER.error("Pre-charge wake entity is invalid: %s", entity_id)
        return False

    state = hass.states.get(entity_id)
    if state is None:
        _LOGGER.error("Pre-charge wake entity not found: %s", entity_id)
        return False

    entity_domain = entity_id.split(".", 1)[0]
    on_service, off_service = _default_pre_charge_wake_services(entity_domain, params)
    duration_seconds = _pre_charge_wake_duration(params)

    try:
        on_data = {"entity_id": entity_id}
        on_data.update(_pre_charge_wake_service_data(params, "pre_charge_wake_on_service_data"))
        await hass.services.async_call(
            on_service[0],
            on_service[1],
            on_data,
            blocking=True,
        )
        _LOGGER.info(
            "Pre-charge wake: called %s.%s for %s before %s start",
            on_service[0],
            on_service[1],
            entity_id,
            charger_type,
        )

        if duration_seconds > 0:
            await asyncio.sleep(duration_seconds)

        if off_service is not None:
            off_data = {"entity_id": entity_id}
            off_data.update(_pre_charge_wake_service_data(params, "pre_charge_wake_off_service_data"))
            await hass.services.async_call(
                off_service[0],
                off_service[1],
                off_data,
                blocking=True,
            )
            _LOGGER.info(
                "Pre-charge wake: called %s.%s for %s",
                off_service[0],
                off_service[1],
                entity_id,
            )

        params[PRE_CHARGE_WAKE_DONE_KEY] = entity_id
        return True
    except Exception as err:
        _LOGGER.error("Pre-charge wake failed for %s: %s", entity_id, err)
        return False


def _ocpp_charger_ready_for_wake(
    hass: HomeAssistant,
    charger_id: str,
) -> tuple[bool, str | None]:
    """Return whether an OCPP connector appears to have a vehicle plugged in."""
    connector_state = hass.states.get(f"sensor.{charger_id}_status_connector")
    if not connector_state or connector_state.state in ("unavailable", "unknown"):
        return True, None

    if connector_state.state.lower() in ("available", "disconnected"):
        return False, "Vehicle is not plugged in"

    return True, None


def _ocpp_charger_base_and_connector(charger_id: str) -> tuple[str, int | None]:
    """Return HACS OCPP base charge-point id and optional connector id."""
    from .ocpp_status import split_hacs_ocpp_connector_prefix

    return split_hacs_ocpp_connector_prefix(str(charger_id))


async def _call_hacs_ocpp_charger_state(
    hass: HomeAssistant,
    charger_id: str,
    service_name: str,
    state: bool,
) -> Optional[bool]:
    """Call HACS OCPP CentralSystem directly when available.

    The HA switch service path is optimistic from PowerSync's perspective: it
    does not return the charge point's RemoteStart/RemoteStop result. The
    CentralSystem API does, so prefer it when present.
    """
    base_id, connector_id = _ocpp_charger_base_and_connector(charger_id)
    target_connector = connector_id or 1
    found_api = False

    for central_system in (hass.data.get("ocpp") or {}).values():
        if not hasattr(central_system, "set_charger_state"):
            continue
        found_api = True
        try:
            success = await central_system.set_charger_state(
                base_id,
                service_name,
                state,
                connector_id=target_connector,
            )
            if success:
                return True
        except Exception as err:
            _LOGGER.error(
                "OCPP charger %s %s failed through HACS OCPP API: %s",
                charger_id,
                service_name,
                err,
            )

    if found_api:
        return False
    return None


async def _start_ocpp_charging(hass: HomeAssistant, charger_id: str) -> bool:
    """Start charging on an OCPP charger via its HA switch entity.

    When the connector is in "Finishing" (the post-stop state some chargers
    sit in until the cable is unplugged), a plain turn_on can be a no-op:
    HACS lbbrhzn/ocpp's charge_control switch caches its is_on state and the
    underlying RemoteStartTransaction never gets sent. Toggle off→on first
    in that case to force a fresh RemoteStartTransaction.
    """
    entity_id = f"switch.{charger_id}_charge_control"
    state = hass.states.get(entity_id)
    if not state:
        _LOGGER.error("OCPP start: entity %s not found", entity_id)
        return False

    connector_state = hass.states.get(f"sensor.{charger_id}_status_connector")
    needs_reset = (
        connector_state is not None
        and connector_state.state.lower() == "finishing"
    )
    if str(state.state).lower() == "on" and not needs_reset:
        _LOGGER.debug(
            "OCPP charger %s: %s already on; skipping duplicate start",
            charger_id,
            entity_id,
        )
        return True

    direct_result = await _call_hacs_ocpp_charger_state(
        hass,
        str(charger_id),
        "service_charge_start",
        True,
    )
    if direct_result is True:
        _LOGGER.info("OCPP charger %s: start charging via HACS OCPP API", charger_id)
        return True
    if direct_result is False:
        _LOGGER.warning("OCPP charger %s rejected remote start", charger_id)
        return False

    try:
        if needs_reset:
            try:
                await hass.services.async_call(
                    "switch", "turn_off", {"entity_id": entity_id}, blocking=True
                )
                await asyncio.sleep(1)
            except Exception as off_err:
                _LOGGER.debug("OCPP pre-start reset turn_off failed for %s: %s", charger_id, off_err)
        await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
        if needs_reset:
            _LOGGER.info(
                "OCPP charger %s: start charging via %s (reset from Finishing)",
                charger_id, entity_id,
            )
        else:
            _LOGGER.info("OCPP charger %s: start charging via %s", charger_id, entity_id)
        return True
    except Exception as e:
        _LOGGER.error("OCPP start charging failed for %s: %s", charger_id, e)
        return False


async def _stop_ocpp_charging(hass: HomeAssistant, charger_id: str) -> bool:
    """Stop charging on an OCPP charger via its HA switch entity."""
    entity_id = f"switch.{charger_id}_charge_control"
    state = hass.states.get(entity_id)
    if not state:
        _LOGGER.error("OCPP stop: entity %s not found", entity_id)
        return False
    direct_result = await _call_hacs_ocpp_charger_state(
        hass,
        str(charger_id),
        "service_charge_stop",
        False,
    )
    if direct_result is True:
        _LOGGER.info("OCPP charger %s: stop charging via HACS OCPP API", charger_id)
        return True
    if direct_result is False:
        _LOGGER.warning("OCPP charger %s rejected remote stop", charger_id)
        return False

    try:
        await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
        _LOGGER.info("OCPP charger %s: stop charging via %s", charger_id, entity_id)
        return True
    except Exception as e:
        _LOGGER.error("OCPP stop charging failed for %s: %s", charger_id, e)
        return False


def _find_ocpp_current_limit_entity(hass: HomeAssistant, charger_id: str) -> Optional[str]:
    """Find a HACS OCPP number entity that can set a charger's current limit."""
    charger_key = str(charger_id).lower()
    current_keys = (
        "maximum_current",
        "max_current",
        "current_limit",
        "charging_current",
        "charge_current",
        "current",
        "amps",
    )

    def _matches(entity_id: str) -> bool:
        entity_lower = entity_id.lower()
        if not entity_lower.startswith("number."):
            return False
        object_id = entity_lower.split(".", 1)[1]
        if not object_id.startswith(f"{charger_key}_"):
            return False
        return any(key in object_id for key in current_keys)

    candidates: List[str] = []

    try:
        entity_reg = er.async_get(hass)
        for entity in entity_reg.entities.values():
            if getattr(entity, "platform", None) != "ocpp":
                continue
            if _matches(entity.entity_id):
                candidates.append(entity.entity_id)
    except Exception:
        pass

    if not candidates:
        try:
            for entity_id in hass.states.async_entity_ids("number"):
                if _matches(entity_id):
                    candidates.append(entity_id)
        except Exception:
            pass

    if not candidates:
        return None

    def _priority(entity_id: str) -> int:
        object_id = entity_id.lower().split(".", 1)[1]
        for idx, key in enumerate(current_keys):
            if object_id.endswith(key) or f"_{key}_" in object_id:
                return idx
        return len(current_keys)

    return sorted(set(candidates), key=_priority)[0]


def _generic_charger_ready_for_start(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> tuple[bool, str | None]:
    """Return whether a generic charger appears to have a vehicle connected."""
    status_entity = params.get("charger_status_entity")
    if not status_entity:
        return True, None

    state = hass.states.get(status_entity)
    if not state or state.state in ("unavailable", "unknown"):
        return True, None

    status_lower = state.state.lower()
    if status_lower not in (
        "available",
        "disconnected",
        "not_plugged_in",
        "unplugged",
    ):
        return True, None

    car_present_states = {
        "preparing",
        "charging",
        "suspendedev",
        "suspendedevse",
        "suspended_ev",
        "suspended_evse",
        "finishing",
    }
    car_on_connector = any(
        s.state.lower() in car_present_states
        for s in hass.states.async_all()
        if s.entity_id.startswith("sensor.")
        and s.entity_id.endswith("_status_connector")
        and s.state not in ("unavailable", "unknown")
    )
    if car_on_connector:
        _LOGGER.debug(
            "Generic charger: %s=%s but connector shows car present",
            status_entity,
            state.state,
        )
        return True, None

    return False, "Vehicle is not plugged in"


def _get_zaptec_standalone(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
) -> Optional[Dict[str, Any]]:
    """Return the configured Zaptec standalone client and cached charger state."""
    from ..const import (
        CONF_ZAPTEC_CHARGER_ID,
        CONF_ZAPTEC_INSTALLATION_ID_CLOUD,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
    )

    candidates = [config_entry] if config_entry is not None else []
    try:
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry is not config_entry:
                candidates.append(entry)
    except Exception:
        pass

    for entry in candidates:
        opts = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
        if not (
            opts.get(CONF_ZAPTEC_STANDALONE_ENABLED)
            and opts.get(CONF_ZAPTEC_USERNAME)
        ):
            continue

        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        client = entry_data.get("zaptec_client")
        charger_id = opts.get(CONF_ZAPTEC_CHARGER_ID, "")
        if not client or not charger_id:
            continue

        return {
            "client": client,
            "charger_id": charger_id,
            "installation_id": opts.get(CONF_ZAPTEC_INSTALLATION_ID_CLOUD, ""),
            "cached_state": entry_data.get("zaptec_cached_state", {}),
        }

    return None


def _zaptec_state_value(cached_state: Dict[str, Any], key: str, default: Any = None) -> Any:
    """Read Zaptec cached state defensively; tests use simple dict stubs."""
    value = cached_state.get(key, default)
    return default if value is None else value


async def _set_zaptec_charging_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    amps: int,
) -> bool:
    """Set Zaptec standalone installation current."""
    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec set amps: standalone charger is not configured")
        return False

    installation_id = zaptec.get("installation_id")
    if not installation_id:
        _LOGGER.error("Zaptec set amps: no installation ID configured")
        return False

    target_amps = max(0, min(80, int(amps)))
    try:
        await zaptec["client"].set_installation_current(installation_id, target_amps)
        _LOGGER.info("Zaptec charger set to %dA", target_amps)
        return True
    except Exception as e:
        _LOGGER.error("Zaptec set amps failed: %s", e)
        return False


async def _start_zaptec_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    amps: Optional[int] = None,
    params: Dict[str, Any] | None = None,
) -> bool:
    """Start Zaptec standalone charging with state-aware command selection."""
    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec start: standalone charger is not configured")
        return False

    cached_state = zaptec.get("cached_state") or {}
    charger_mode = str(_zaptec_state_value(cached_state, "charger_operation_mode", "")).lower()
    try:
        power_w = float(_zaptec_state_value(cached_state, "total_charge_power_w", 0) or 0)
    except (TypeError, ValueError):
        power_w = 0
    cable_locked = bool(_zaptec_state_value(cached_state, "cable_locked", False))

    if charger_mode not in ("connected_waiting", "charging") and power_w <= 50 and not cable_locked:
        _LOGGER.warning("Zaptec start: vehicle is not plugged in")
        return False

    target_amps = int(amps) if amps is not None else None

    if charger_mode == "charging":
        if target_amps is not None:
            await _set_zaptec_charging_amps(hass, config_entry, target_amps)
        _LOGGER.info("Zaptec charger is already charging")
        return True

    if params is not None and not await _run_pre_charge_wake_sequence(hass, params, "zaptec"):
        return False

    if charger_mode == "connected_waiting":
        if not await _set_zaptec_charging_amps(hass, config_entry, target_amps or 16):
            _LOGGER.warning("Zaptec start: waiting charger could not be assigned current")
            return False
        _LOGGER.info("Zaptec charger waiting: set installation current instead of resume")
        return True

    try:
        if target_amps is not None and zaptec.get("installation_id"):
            await _set_zaptec_charging_amps(hass, config_entry, target_amps)
        await zaptec["client"].resume_charging(zaptec["charger_id"])
        _LOGGER.info("Zaptec charger resumed via Cloud API")
        return True
    except Exception as e:
        _LOGGER.error("Zaptec start charging failed: %s", e)
        return False


async def _stop_zaptec_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
) -> bool:
    """Stop Zaptec standalone charging, treating already-idle states as success."""
    zaptec = _get_zaptec_standalone(hass, config_entry)
    if not zaptec:
        _LOGGER.error("Zaptec stop: standalone charger is not configured")
        return False

    cached_state = zaptec.get("cached_state") or {}
    charger_mode = str(_zaptec_state_value(cached_state, "charger_operation_mode", "")).lower()
    try:
        power_w = float(_zaptec_state_value(cached_state, "total_charge_power_w", 0) or 0)
    except (TypeError, ValueError):
        power_w = 0

    if charger_mode in ("connected_waiting", "disconnected", "") and power_w <= 50:
        _LOGGER.info(
            "Zaptec charger already in %s mode, skipping stop command",
            charger_mode or "unknown",
        )
        return True

    try:
        await zaptec["client"].stop_charging(zaptec["charger_id"])
        _LOGGER.info("Zaptec charger stopped via Cloud API")
        return True
    except Exception as e:
        _LOGGER.error("Zaptec stop charging failed: %s", e)
        return False


# Physical I/O is serialized per config entry and canonical loadpoint.  Task
# identity is checked as ContextVars propagate to child tasks: an inherited
# context alone must never authorize bypassing the lock.
_shared_io_owner = ContextVar("shared_io_owner", default=None)
_direct_shared_stop_owner: ContextVar[Any] = ContextVar("direct_shared_stop_owner", default=None)
_shared_callback_capability: ContextVar[Any] = ContextVar("shared_callback_capability", default=None)
_decision_trace_id: ContextVar[Any] = ContextVar("ev_decision_trace_id", default=None)
_opportunity_diagnostic_scope: ContextVar[Any] = ContextVar("ev_opportunity_diagnostic_scope", default=None)


def _explain_start_refusal(code: str) -> None:
    from .ev_start_refusals import start_refusal_scope

    scope = start_refusal_scope.get()
    if scope is not None and scope[0] is asyncio.current_task():
        scope[1].append(code)


def _diagnostic_elapsed_seconds(value):
    if not isinstance(value, datetime):
        return None
    try:
        return (datetime.now(value.tzinfo) - value).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None


def _current_decision_trace():
    trace = _decision_trace_id.get()
    return trace[1] if trace is not None and trace[0] is asyncio.current_task() else None


def _opportunity_diagnostic_link(hass, config_entry):
    scope = _opportunity_diagnostic_scope.get()
    if (scope is not None and scope[0] is asyncio.current_task()
            and scope[1] is hass and scope[2] is config_entry):
        return scope[3]
    return {}

def _record_shared_start_evidence(hass, config_entry, params, backend, event, *, charging=None):
    """Log a linked dispatch/readback without claiming measured energy or source."""
    try:
        link = _opportunity_diagnostic_link(hass, config_entry)
        if not link:
            return
        observer = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            observer.emit('ev', {
                'event': event,
                'trace_id': _current_decision_trace(),
                'charger_type': backend,
                'profile': params.get('active_logical_vehicle_id'),
                'owner_mode': params.get('owner_mode'),
                'charging': charging,
                **link,
            })
    except Exception:
        pass  # Diagnostics never control dispatch or readback.


def _record_shared_opportunity_execution(hass, config_entry, params):
    """Record the adopted trigger, not a later write's authority or outcome."""
    try:
        link = _opportunity_diagnostic_link(hass, config_entry)
        entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        observer = entry.get('decision_diagnostics')
        coordinator = entry.get('optimization_coordinator')
        if observer is None or not getattr(coordinator, '_enabled', False):
            return
        adopted = getattr(coordinator, '_adopted_shared_opportunity', None)
        request = entry.get('_shared_opportunity_request')
        generation = params.get('_opportunity_generation')
        plan_trace = getattr(coordinator, '_last_diagnostic_plan_trace_id', None)
        if (not isinstance(adopted, dict) or not isinstance(request, dict)
                or adopted.get('request') is not request or not generation
                or request.get('generation') != generation or plan_trace is None):
            return
        link.update(trigger_plan_trace_id=plan_trace, trigger_opportunity_generation=generation)
        observer.emit('ev', {'event': 'shared_opportunity_execution',
            'trace_id': _current_decision_trace(), 'owner_mode': params.get('owner_mode'),
            'profile': params.get('active_logical_vehicle_id'), **link})
    except Exception:
        pass  # Observation never controls EV eligibility or writes.


def _decision_trace_scope(function):
    from functools import wraps

    @wraps(function)
    async def wrapped(hass, config_entry, entry_id, vehicle_id=DEFAULT_VEHICLE_ID):
        if _current_decision_trace() is not None:
            return await function(hass, config_entry, entry_id, vehicle_id)
        token = None
        try:
            observer = hass.data.get('power_sync', {}).get(entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                from uuid import uuid4
                token = _decision_trace_id.set((asyncio.current_task(), uuid4().hex))
        except Exception:
            pass
        try:
            return await function(hass, config_entry, entry_id, vehicle_id)
        finally:
            if token is not None:
                _decision_trace_id.reset(token)
    return wrapped


def _shared_callback_authorized(config_entry, physical):
    capability = _shared_callback_capability.get()
    if capability is None or capability[0] is not asyncio.current_task():
        return True
    _, entry_id, vehicle_id, state, generation = capability
    if config_entry is None or config_entry.entry_id != entry_id or vehicle_id != physical:
        return True
    current = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    return bool(current is state and current.get("active") and not current.get("pending_stop")
                and current.get("_shared_pause_generation", 0) == generation)


def _shared_callback_capability_scope(function):
    from functools import wraps

    @wraps(function)
    async def wrapped(hass, config_entry, entry_id, vehicle_id=DEFAULT_VEHICLE_ID):
        existing = _shared_callback_capability.get()
        if existing is not None and existing[0] is asyncio.current_task():
            return await function(hass, config_entry, entry_id, vehicle_id)
        state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if not state or not state.get("params", {}).get("shared_loadpoint_binding"):
            return await function(hass, config_entry, entry_id, vehicle_id)
        token = _shared_callback_capability.set(
            (asyncio.current_task(), entry_id, vehicle_id, state,
             state.get("_shared_pause_generation", 0))
        )
        try:
            return await function(hass, config_entry, entry_id, vehicle_id)
        finally:
            _shared_callback_capability.reset(token)
    return wrapped


def _observe_command(command):
    """Observe handler input and return without equating it to physical state."""
    from functools import wraps
    from inspect import signature
    from uuid import uuid4

    def decorate(function):
        call_signature = signature(function)
        @wraps(function)
        async def wrapped(hass, config_entry, *args, **kwargs):
            observer = None
            token = None
            params = {}
            amps = None
            try:
                observer = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
            except Exception:
                observer = None
            if observer is None:
                return await function(hass, config_entry, *args, **kwargs)
            try:
                values = call_signature.bind_partial(hass, config_entry, *args, **kwargs).arguments
                params = values.get('params') or {}
                amps = values.get('amps', params.get('amps'))
                if _current_decision_trace() is None:
                    token = _decision_trace_id.set((asyncio.current_task(), uuid4().hex))
            except Exception:
                observer = None
            def record(event, outcome=None):
                try:
                    if observer is not None:
                        observer.emit('ev', {'event': event, 'command': command,
                            'trace_id': _current_decision_trace(),
                            'charger_type': params.get('charger_type'),
                            'profile': params.get('active_logical_vehicle_id') or params.get('logical_vehicle_id') or params.get('vehicle_id'),
                            'owner_mode': params.get('owner_mode') or params.get('dynamic_mode'),
                            'requested_amps': amps, 'outcome': outcome,
                            **_opportunity_diagnostic_link(hass, config_entry)})
                except Exception:
                    pass
            record('command_handler_requested')
            try:
                result = await function(hass, config_entry, *args, **kwargs)
                record('command_handler_result', 'returned_true' if result is True else 'not_confirmed')
                return result
            except BaseException:
                record('command_handler_result', 'exception')
                raise
            finally:
                if token is not None:
                    _decision_trace_id.reset(token)
        return wrapped
    return decorate


def _shared_physical_io(function):
    from functools import wraps
    from inspect import signature

    call_signature = signature(function)

    @wraps(function)
    async def wrapped(hass, config_entry, *args, **kwargs):
        if config_entry is None:
            return await function(hass, config_entry, *args, **kwargs)
        from .shared_loadpoint import binding_for_entry, canonical_shared_loadpoint_id
        if binding_for_entry(config_entry) is None:
            return await function(hass, config_entry, *args, **kwargs)
        params = call_signature.bind(hass, config_entry, *args, **kwargs).arguments.get("params", {})
        # A dynamic stop may name a physical ID or no ID at all. The binding
        # itself determines its one physical endpoint, independent of selection.
        physical = canonical_shared_loadpoint_id(config_entry, "shared_ev_profile_a")
        if physical is None:
            return await function(hass, config_entry, *args, **kwargs)
        if function.__name__ == "_action_stop_ev_charging_dynamic_locked":
            requested = params.get("vehicle_id") or params.get("vehicle_vin")
            if requested not in (None, "_default", physical,
                                 "shared_ev_profile_a", "shared_ev_profile_b"):
                return await function(hass, config_entry, *args, **kwargs)
        else:
            expected = "generic" if physical == "generic_ev" else "sigenergy"
            if str(params.get("charger_type", "tesla")).lower() != expected:
                return await function(hass, config_entry, *args, **kwargs)
        entry = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
        lock = entry.setdefault("_shared_physical_io_locks", {}).setdefault(physical, asyncio.Lock())
        task = asyncio.current_task()
        owner = _shared_io_owner.get()
        if owner == (task, lock):
            return await function(hass, config_entry, *args, **kwargs)

        async def run_locked():
            async with lock:
                token = _shared_io_owner.set((task, lock))
                try:
                    if (function.__name__ != "_action_stop_ev_charging_dynamic_locked"
                            and is_shared_stop_fenced(hass, config_entry, physical)):
                        return False
                    if (function.__name__ in ("_action_start_ev_charging", "_set_vehicle_amps_io")
                            and (function.__name__ != "_set_vehicle_amps_io"
                                 or call_signature.bind(hass, config_entry, *args, **kwargs).arguments["amps"] > 0)
                            and not _shared_callback_authorized(config_entry, physical)):
                        return False
                    return await function(hass, config_entry, *args, **kwargs)
                finally:
                    _shared_io_owner.reset(token)
        # Match dynamic start/stop lock ordering; the private handoff callback
        # already runs under the transition lock.
        if (function.__name__ == "_action_stop_ev_charging"
                and params.get("_shared_handoff_stop_authorization") is not _SHARED_HANDOFF_STOP_AUTHORIZATION):
            async with _start_dynamic_lock:
                return await run_locked()
        return await run_locked()
    return wrapped


@_observe_command('start')
@_shared_physical_io
async def _action_start_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Start EV charging via Tesla, OCPP, generic, or Zaptec charger.

    Dispatches based on charger_type parameter. Tesla uses BLE/Fleet API,
    OCPP uses HA switch entities, generic uses configured switch entity,
    Zaptec uses the standalone Cloud client.

    Parameters:
        stop_outside_window: If True, schedule charging to stop at end of time window
    """
    charger_type = params.get("charger_type", "tesla")
    vehicle_id = params.get("vehicle_vin") or params.get("vehicle_id") or DEFAULT_VEHICLE_ID
    reason = await _solar_surplus_target_reason(hass, config_entry, vehicle_id, params)
    if reason:
        _LOGGER.info("Solar Surplus start blocked for %s: %s", vehicle_id, reason)
        return False
    _physical_vehicle_id = None

    if str(charger_type).strip().lower() in ("generic", "sigenergy"):
        requested_vehicle_id = (
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
            or params.get("vehicle_vin")
            or params.get("vehicle_id")
        )
        from .shared_loadpoint import canonical_shared_loadpoint_id
        physical_id = canonical_shared_loadpoint_id(
            config_entry, requested_vehicle_id, charger_type
        )
        pending_runtime = (
            _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical_id)
            if physical_id is not None else None
        )
        if pending_runtime and pending_runtime.get("pending_stop"):
            return False
        resolved_command = await _resolve_shared_loadpoint_direct_command(
            hass,
            config_entry,
            requested_vehicle_id,
            params,
            acquire_shared_lease=True,
            require_live_shared_profile_soc=True,
            require_start_feedback=True,
        )
        if resolved_command is None:
            return False
        _physical_vehicle_id, params = resolved_command
        if not _shared_callback_authorized(config_entry, _physical_vehicle_id):
            return False
        # A retained stop owns this physical loadpoint until observation settles.
        # This check is defense-in-depth; serialization of concurrent writes is
        # required separately to close the in-flight race.
        pending_runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(_physical_vehicle_id)
        if pending_runtime and pending_runtime.get("pending_stop"):
            return False
        if not _reserve_automated_shared_loadpoint_sequence(hass, config_entry, params):
            return False

    if charger_type == "tesla" and not params.get("vehicle_vin") and params.get(
        "vehicle_id"
    ) in (None, DEFAULT_VEHICLE_ID):
        # The skip-ownership/manual command seam can call this low-level
        # action directly.  Resolve an anonymous Tesla before any hardware
        # command so it cannot fall back to the first configured device.
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Tesla EV start blocked because the default loadpoint is not uniquely resolved"
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }

    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if charger_type == "tesla" and owner_mode:
        from .ev_ownership import owner_family

        if owner_family(owner_mode) != "manual":
            vehicle_id = (
                params.get("vehicle_vin")
                or params.get("vehicle_id")
                or DEFAULT_VEHICLE_ID
            )
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vehicle_id,
                params,
            )
            if away_location:
                _LOGGER.info(
                    "Automated Tesla start blocked for %s because the vehicle is away (%s)",
                    vehicle_id,
                    away_location,
                )
                return False

    # OCPP charger: use HA switch entity
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP start: no charger ID configured")
            return False
        if _has_pre_charge_wake(params):
            entity_id = f"switch.{ocpp_charger_id}_charge_control"
            if not hass.states.get(entity_id):
                _LOGGER.error("OCPP start: entity %s not found", entity_id)
                return False
            ready, block_reason = _ocpp_charger_ready_for_wake(hass, str(ocpp_charger_id))
            if not ready:
                _LOGGER.warning("OCPP pre-charge wake blocked: %s", block_reason)
                return False
            if not await _run_pre_charge_wake_sequence(hass, params, "ocpp"):
                return False
        return await _start_ocpp_charging(hass, ocpp_charger_id)

    # Zaptec standalone charger: use configured Cloud API client
    if charger_type == "zaptec":
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        return await _start_zaptec_charging(
            hass,
            config_entry,
            int(amps) if amps is not None else None,
            params,
        )

    # Sigenergy EVAC/EVDC direct Modbus charger.
    if charger_type == "sigenergy":
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        return await _start_sigenergy_charger(
            hass,
            config_entry,
            params,
            int(amps) if amps is not None else None,
        )

    # Generic charger: use configured switch entity
    if charger_type == "generic":
        ready, block_reason = _generic_charger_ready_for_start(hass, params)
        if not ready:
            _LOGGER.warning("Generic charger start blocked: %s", block_reason)
            return False

        switch_entity = (params.get("charger_switch_entity") or "").strip()
        if not switch_entity:
            _LOGGER.error("Generic charger start: no switch entity configured")
            return False
        if _generic_charger_switch_domain(switch_entity) is None:
            _LOGGER.error("Generic charger start: invalid switch entity %s", switch_entity)
            return False
        start_lease = None
        shared_guard = _shared_positive_write_guard(hass, config_entry, params)
        if params.get("shared_loadpoint_binding"):
            if _physical_vehicle_id is None:
                return False
            from .ev_ownership import get_ev_ownership
            start_lease = get_ev_ownership(hass, config_entry, _physical_vehicle_id)[1]
        if not await _run_pre_charge_wake_sequence(hass, params, "generic"):
            return False
        if params.get("shared_loadpoint_binding"):
            if _physical_vehicle_id is None:
                return False
            from .ev_ownership import get_ev_ownership
            # Wake can suspend while the selector, owner or stop fence changes.
            # Revalidate without acquiring a new lease before the switch call.
            runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(_physical_vehicle_id)
            if runtime and runtime.get("pending_stop"):
                return False
            validated = await _resolve_shared_loadpoint_direct_command(
                hass, config_entry, _physical_vehicle_id, params,
                require_live_shared_profile_soc=True,
            )
            if (validated is None or start_lease is None or not shared_guard()
                    or get_ev_ownership(hass, config_entry, _physical_vehicle_id)[1] is not start_lease):
                return False
        if params.get("shared_loadpoint_binding"):
            if _physical_vehicle_id is None:
                return False
            from .ev_ownership import get_ev_ownership
            physical_id = _physical_vehicle_id

            def authorize_shared_write():
                return bool(shared_guard()
                            and get_ev_ownership(hass, config_entry, physical_id)[1] is start_lease
                            and _generic_shared_start_still_authorized(hass, config_entry, physical_id, params))
            if _shared_generic_automatic_start(params):
                runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical_id)
                identity = _generic_start_lease_identity(start_lease)
                command_started_at = datetime.now(dt_timezone.utc)
                dispatched = False
                start_receipt = None

                def mark_start_dispatch():
                    nonlocal command_started_at, dispatched, start_receipt
                    command_started_at = datetime.now(dt_timezone.utc)
                    dispatched = True
                    from .shared_start_receipt import record_dispatch
                    start_receipt = record_dispatch(hass, config_entry, physical_id, params, runtime)

                confirmed = False
                try:
                    started = await _start_generic_charger_switch(
                        hass, switch_entity, authorize_write=authorize_shared_write,
                        on_start_dispatch=mark_start_dispatch,
                    )
                    if started:
                        observed, _ = await _wait_for_generic_physical_start(
                            hass, params, command_started_at, start_receipt=start_receipt,
                        )
                        confirmed = bool(observed and authorize_shared_write()
                                         and _generic_start_lease_identity(start_lease) == identity)
                    started = confirmed
                finally:
                    if dispatched and not confirmed:
                        await _stop_unconfirmed_shared_generic_start(
                            hass, config_entry, physical_id, params, start_lease, identity, runtime,
                        )
            else:
                started = await _start_generic_charger_switch(hass, switch_entity, authorize_write=authorize_shared_write)
        else:
            started = await _start_generic_charger_switch(hass, switch_entity)
        if started:
            _LOGGER.info("Generic charger started via %s", switch_entity)
            return True
        return False

    # HA-native charger integrations: Wallbox, Easee, native Zaptec, ev_charger,
    # and similar entities that expose service-domain start/stop methods.
    if _is_ha_native_charger_type(charger_type):
        amps = params.get("amps")
        if amps is None:
            amps = params.get("charging_amps")
        if amps is not None:
            amps_ok = await _set_ha_native_charging_amps(hass, params, int(amps))
            if not amps_ok:
                _LOGGER.debug(
                    "HA-native charger start will continue although current limit update failed"
                )
        if not await _run_pre_charge_wake_sequence(hass, params, str(charger_type)):
            return False
        return await _start_ha_native_charger(hass, params)

    # Tesla charger: existing logic below
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    stop_outside_window = params.get("stop_outside_window", False)

    # Get time window from context
    time_window_start = context.get("time_window_start") if context else None
    time_window_end = context.get("time_window_end") if context else None
    timezone = context.get("timezone", "UTC") if context else "UTC"

    charging_started = False

    # Prefer the free, explicitly paired ESPHome BLE control path.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            hass.data.setdefault(DOMAIN, {}).setdefault("_ev_ble_start_dispatched_at", {}).pop(ble_prefix, None)
            command_started_at = datetime.now(dt_timezone.utc)
            result = await _start_ev_charging_ble(
                hass,
                ble_prefix,
                allow_backoff=not bool(params.get("_user_initiated")),
            )
            if result is None:
                # A sent BLE command can start charging after its local
                # readback times out. Settle it through the existing VIN-scoped
                # confirmation/compensation path, never a second start provider.
                command_started_at = hass.data.get(DOMAIN, {}).get(
                    "_ev_ble_start_dispatched_at", {}
                ).get(ble_prefix, command_started_at)
                # Rebaseline after the local wait: a value that merely
                # appeared while waking is not proof of the later start write.
                baseline = _tesla_physical_charging_snapshot(
                    hass, config_entry, vehicle_vin, params
                )
                stop_params = {
                    **params, "vehicle_vin": vehicle_vin,
                    "_force_tesla_stop_request": True,
                }
                try:
                    # Dynamic sessions normally apply their initial rate after
                    # start. A car with a zero prior rate needs that permitted
                    # target before physical draw can be confirmed here.
                    if params.get("amps") is not None:
                        await _action_set_ev_charging_amps(hass, config_entry, params)
                    confirmed, evidence = await _wait_for_tesla_physical_start(
                        hass, config_entry, vehicle_vin, params,
                        baseline, command_started_at,
                    )
                except asyncio.CancelledError:
                    await asyncio.shield(_action_stop_ev_charging(
                        hass, config_entry, stop_params
                    ))
                    raise
                if not confirmed:
                    stopped = await _action_stop_ev_charging(hass, config_entry, stop_params)
                    _LOGGER.warning(
                        "Tesla BLE start unconfirmed (%s); exact-vehicle compensating stop accepted=%s",
                        evidence, stopped,
                    )
                    return False
                result = True
            if result:
                charging_started = True
            elif ev_provider == EV_PROVIDER_TESLA_BLE:
                return False

    # Teslemetry Bluetooth is the next local fallback. Its entity prefix is a
    # VIN, so never apply one vehicle's bridge to a different requested VIN.
    if not charging_started and ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
        tbt_matches_vehicle = (
            not vehicle_vin
            or not (len(vehicle_vin) == 17 and vehicle_vin.isalnum())
            or str(tbt_prefix or "").lower() == vehicle_vin.lower()
        )
        if tbt_matches_vehicle and _is_teslemetry_bt_available(hass, tbt_prefix):
            result = await _start_ev_charging_teslemetry_bt(hass, tbt_prefix)
            if result:
                charging_started = True
            elif ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                return False

    # Use Fleet API
    if not charging_started and ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # Tesla Fleet uses switch.X_charge, not button.X_charge_start
        charge_switch_entity = await _get_tesla_ev_entity(
            hass,
            r"switch\..*(?<!dis)charge(?:_\d+)?$",
            vehicle_vin
        )

        if not charge_switch_entity:
            _LOGGER.error("Could not find Tesla charge switch entity (switch.*charge)")
            return False

        try:
            # Check API credits before attempting
            if not _is_api_credit_available("teslemetry"):
                _LOGGER.warning("Skipping EV charging start - API credits exhausted, in cooldown period")
                return False

            wake_success = await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charge_switch_entity
            )
            if not wake_success:
                _LOGGER.warning("Wake failed (possibly due to API credits), skipping charge command")
                return False

            await hass.services.async_call(
                "switch",
                "turn_on",
                {"entity_id": charge_switch_entity},
                blocking=True,
            )
            _LOGGER.info(f"Started EV charging via {charge_switch_entity}")
            charging_started = True
        except Exception as e:
            err_str = str(e).lower()
            # If the car is already charging, treat as success
            if "is_charging" in err_str or "already" in err_str:
                _LOGGER.info(f"EV is already charging — proceeding with session")
                charging_started = True
            elif "complete" in err_str:
                # Vehicle has reached its charge limit — not an error
                _LOGGER.info(f"EV charging is complete (at target SOC) — skipping start")
                return False
            elif "disconnected" in str(e).lower() or "not_plugged" in str(e).lower():
                _LOGGER.info(f"EV not plugged in — skipping start charge")
                return False
            else:
                _LOGGER.error(f"Failed to start EV charging: {e}")

                # Check if this is a credit/payment error
                if _is_api_credit_error(str(e)):
                    _mark_api_credits_exhausted("teslemetry")

                return False

    if not charging_started:
        return False

    # Schedule stop at end of time window if requested
    if stop_outside_window and time_window_end:
        entry_id = config_entry.entry_id

        # Cancel any existing scheduled stop
        if entry_id in _ev_scheduled_stop:
            cancel_func = _ev_scheduled_stop[entry_id].get("cancel")
            if cancel_func:
                cancel_func()
            del _ev_scheduled_stop[entry_id]

        # Calculate when the window ends
        end_datetime = _get_window_end_datetime(time_window_end, time_window_start, timezone)
        if end_datetime:
            scheduled_stop_token = object()

            async def stop_charging_at_window_end(now) -> None:
                """Stop charging when time window ends."""
                current_stop = _ev_scheduled_stop.get(entry_id)
                if (
                    not isinstance(current_stop, dict)
                    or current_stop.get("token") is not scheduled_stop_token
                ):
                    _LOGGER.debug(
                        "Skipping stale EV window-end callback for %s",
                        entry_id,
                    )
                    return
                _LOGGER.info(f"⏰ Time window ended, stopping EV charging")
                stop_report: dict[str, Any] = {}
                stop_success = await _action_stop_ev_charging(
                    hass, config_entry, {**params, "_window_stop_report": stop_report}
                )
                if stop_success and not params.get("skip_ownership"):
                    await clear_tracked_ev_charging_session(
                        hass,
                        config_entry,
                        _ev_action_loadpoint_id(params),
                        reason="time window ended",
                    )
                if stop_success:
                    await _send_expo_push(
                        hass, "EV Charging", "Stopped - time window ended", notification_type="ev_charge_stopped",
                    )
                elif stop_report.get("authorized"):
                    # This finite stop bypasses the dynamic command recorder.
                    # Never replace a shared physical command record if an
                    # obsolete A/B callback failed its selector/lease guard.
                    from .ev_ownership import record_ev_command

                    record_ev_command(
                        hass, config_entry, _ev_action_loadpoint_id(params),
                        command="stop", success=False,
                        reason="time window ended; physical stop not confirmed",
                    )
                    _LOGGER.warning(
                        "EV charging stop not confirmed at time-window end for %s",
                        _ev_action_loadpoint_id(params),
                    )
                # Clean up the scheduled stop entry
                current_stop = _ev_scheduled_stop.get(entry_id)
                if (
                    isinstance(current_stop, dict)
                    and current_stop.get("token") is scheduled_stop_token
                ):
                    del _ev_scheduled_stop[entry_id]

            cancel_func = async_track_point_in_time(
                hass,
                stop_charging_at_window_end,
                end_datetime,
            )

            _ev_scheduled_stop[entry_id] = {
                "cancel": cancel_func,
                "end_time": end_datetime,
                "token": scheduled_stop_token,
            }
            _LOGGER.info(f"⚡ EV charging started, will stop at {end_datetime.strftime('%H:%M')}")
        else:
            _LOGGER.warning("Could not parse time window for scheduled stop")

    return True


async def _stop_external_shared_session_guarded(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Mapping[str, Any],
) -> bool:
    """Stop a proven external selected shared session through the normal guard."""
    return await _action_stop_ev_charging(
        hass,
        config_entry,
        {**params, "_external_session_stop_authorization": _EXTERNAL_SESSION_STOP_AUTHORIZATION},
    )


@_observe_command('stop')
@_shared_physical_io
async def _action_stop_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    return await _action_stop_ev_charging_locked_impl(hass, config_entry, params)


async def _action_stop_ev_charging_locked_impl(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Stop EV charging via Tesla, OCPP, generic, or Zaptec charger.

    Dispatches based on charger_type parameter.
    Also cancels any scheduled stop from stop_outside_window.
    """
    entry_id = config_entry.entry_id
    charger_type = params.get("charger_type", "tesla")
    force_tesla_stop_request = bool(
        charger_type == "tesla"
        and params.get("_force_tesla_stop_request")
    )

    if str(charger_type).strip().lower() in ("generic", "sigenergy"):
        requested_vehicle_id = (
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
            or params.get("vehicle_vin")
            or params.get("vehicle_id")
        )
        from .shared_loadpoint import canonical_shared_loadpoint_id
        physical = canonical_shared_loadpoint_id(config_entry, requested_vehicle_id, charger_type)
        tracked = _dynamic_ev_state.get(entry_id, {}).get(physical) if physical else None
        expected_lease = params.get("_expected_shared_stop_lease")
        if expected_lease is not None:
            from .ev_ownership import get_ev_ownership
            lease_id, current_lease = get_ev_ownership(hass, config_entry, physical)
            identity = params.get("_expected_shared_stop_identity")
            if (lease_id != physical or current_lease is None or current_lease is not expected_lease
                    or tracked is not params.get("_expected_shared_stop_runtime")
                    or not isinstance(identity, dict)
                    or any(current_lease.get(key) != value for key, value in identity.items())):
                return False
        resolved_command = await _resolve_shared_loadpoint_direct_command(
            hass,
            config_entry,
            requested_vehicle_id,
            params,
            allow_shared_handoff_stop=(
                params.get("_shared_handoff_stop_authorization")
                is _SHARED_HANDOFF_STOP_AUTHORIZATION
            ),
            allow_external_session_stop=(
                params.get("_external_session_stop_authorization")
                is _EXTERNAL_SESSION_STOP_AUTHORIZATION
            ),
            acquire_shared_lease=(
                params.get("_external_session_stop_authorization")
                is not _EXTERNAL_SESSION_STOP_AUTHORIZATION
                and expected_lease is None
                and not (tracked and tracked.get("params", {}).get("shared_loadpoint_binding"))
            ),
        )
        if resolved_command is None:
            return False
        _physical_vehicle_id, params = resolved_command
        if not _reserve_automated_shared_loadpoint_sequence(hass, config_entry, params):
            return False

        runtime = _dynamic_ev_state.get(entry_id, {}).get(_physical_vehicle_id)
        if runtime is None and params.get("shared_loadpoint_binding"):
            profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
            from .ev_ownership import get_ev_ownership
            lease_id, lease = get_ev_ownership(hass, config_entry, _physical_vehicle_id)
            if not profile or lease_id != _physical_vehicle_id or lease is None:
                return False
            runtime = {"active": False, "params": dict(params), "active_profile_id": profile,
                       "session_id": None, "direct_stop_only": True}
            vehicles = _dynamic_ev_state.setdefault(entry_id, {})
            vehicles[_physical_vehicle_id] = runtime
            hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})["dynamic_ev_state"] = vehicles
        if runtime and runtime.get("params", {}).get("shared_loadpoint_binding"):
            profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
            runtime_profile = runtime.get("active_profile_id") or runtime["params"].get("active_logical_vehicle_id")
            dispatch = _direct_shared_stop_owner.get()
            if not (dispatch and dispatch[2] is not None and dispatch[0] is asyncio.current_task()
                    and dispatch[1] is runtime and dispatch[2] is runtime.get("pending_stop")):
                if not profile or profile != runtime_profile:
                    return False
                token = _direct_shared_stop_owner.set((asyncio.current_task(), runtime, None, params))
                try:
                    return await _action_stop_ev_charging_dynamic_locked(
                        hass, config_entry, {"vehicle_id": _physical_vehicle_id,
                                             "stop_charging": True, "_expected_state": runtime,
                                             "stop_reason": (params.get("stop_reason") or params.get("reason")
                                                             or ("Manual stop" if params.get("manual_stop")
                                                                 else params.get("owner_mode") or "Charging stop")),
                                             "_stop_episode_report": params.get("_stop_episode_report")})
                finally:
                    _direct_shared_stop_owner.reset(token)

    # Cancel any scheduled stop
    if charger_type in ("generic", "sigenergy"):
        stop_report = params.get("_window_stop_report")
        if isinstance(stop_report, dict):
            stop_report["authorized"] = True
    if not force_tesla_stop_request and entry_id in _ev_scheduled_stop:
        cancel_func = _ev_scheduled_stop[entry_id].get("cancel")
        if cancel_func:
            cancel_func()
            _LOGGER.debug("Cancelled scheduled EV charging stop")
        del _ev_scheduled_stop[entry_id]

    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if charger_type == "tesla" and owner_mode and not force_tesla_stop_request:
        from .ev_ownership import owner_family

        if owner_family(owner_mode) != "manual":
            vehicle_id = (
                params.get("vehicle_vin")
                or params.get("vehicle_id")
                or DEFAULT_VEHICLE_ID
            )
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vehicle_id,
                params,
            )
            if away_location:
                _LOGGER.info(
                    "Automated Tesla stop skipped for %s because the vehicle is away (%s)",
                    vehicle_id,
                    away_location,
                )
                return True

    # OCPP charger
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP stop: no charger ID configured")
            return False
        return await _stop_ocpp_charging(hass, ocpp_charger_id)

    # Zaptec standalone charger
    if charger_type == "zaptec":
        return await _stop_zaptec_charging(hass, config_entry)

    # Sigenergy EVAC/EVDC direct Modbus charger
    if charger_type == "sigenergy":
        if not _shared_stop_dispatch.get() and _sigenergy_charger_config(config_entry, params)["charger_type"] == "evac":
            _log_ev_stop_request("sigenergy", params, hass=hass, entry=config_entry)
        return await _stop_sigenergy_charger(hass, config_entry, params)

    # Generic charger
    if charger_type == "generic":
        switch_entity = (params.get("charger_switch_entity") or "").strip()
        if not switch_entity:
            _LOGGER.error("Generic charger stop: no switch entity configured")
            return False
        domain = _generic_charger_switch_domain(switch_entity)
        if domain is None:
            _LOGGER.error("Generic charger stop: invalid switch entity %s", switch_entity)
            return False
        if not hass.states.get(switch_entity):
            _LOGGER.error("Generic charger stop: switch entity %s is not available", switch_entity)
            return False
        try:
            _log_ev_stop_request("generic", params, hass=hass, entry=config_entry)
            await hass.services.async_call(domain, "turn_off", {"entity_id": switch_entity}, blocking=True)
            _LOGGER.info("Generic charger stopped via %s", switch_entity)
            return True
        except Exception as e:
            _LOGGER.error("Generic charger stop failed: %s", e)
            return False

    # HA-native charger integrations
    if _is_ha_native_charger_type(charger_type):
        return await _stop_ha_native_charger(hass, params)

    # Tesla charger: existing logic below
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)

    charging_entity = await _get_tesla_ev_entity(
        hass, r"sensor\..*_charging(?:_\d+)?$", vehicle_vin
    )
    if charging_entity and not force_tesla_stop_request:
        charging_state = hass.states.get(charging_entity)
        if charging_state and charging_state.state not in ("unavailable", "unknown"):
            state_lower = charging_state.state.lower()
            if state_lower and state_lower != "charging":
                if params.get("stop_untracked"):
                    _LOGGER.info(
                        "EV charging state is %s, but independent charging "
                        "detection requested an untracked stop; sending the "
                        "stop command",
                        state_lower,
                    )
                else:
                    _LOGGER.info(
                        "EV is not charging (state: %s) - treating stop as complete",
                        state_lower,
                    )
                    return True

    # Prefer the free, explicitly paired ESPHome BLE control path.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            # An explicit user stop must always attempt the wake: the shared
            # failed-bridge backoff is armed by the automatic surplus loop and
            # would otherwise discard the command before dispatch.
            user_initiated = bool(
                params.get("_user_initiated")
                or params.get("manual_stop")
                or params.get("quick_control")
            )
            result = await _stop_ev_charging_ble(
                hass, ble_prefix, allow_backoff=not user_initiated
            )
            if result or ev_provider == EV_PROVIDER_TESLA_BLE:
                return result

    # Teslemetry Bluetooth is the next local, vehicle-specific fallback.
    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
        tbt_matches_vehicle = (
            not vehicle_vin
            or not (len(vehicle_vin) == 17 and vehicle_vin.isalnum())
            or str(tbt_prefix or "").lower() == vehicle_vin.lower()
        )
        if tbt_matches_vehicle and _is_teslemetry_bt_available(hass, tbt_prefix):
            result = await _stop_ev_charging_teslemetry_bt(hass, tbt_prefix)
            if result or ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                return result

    # Use Fleet API
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # Check API credits before attempting
        if not _is_api_credit_available("teslemetry"):
            _LOGGER.warning("Skipping EV charging stop - API credits exhausted, in cooldown period")
            return False

        # Tesla Fleet uses switch.X_charge, not button.X_charge_stop
        charge_switch_entity = await _get_tesla_ev_entity(
            hass,
            r"switch\..*(?<!dis)charge(?:_\d+)?$",
            vehicle_vin
        )

        if not charge_switch_entity:
            _LOGGER.error("Could not find Tesla charge switch entity (switch.*charge)")
            return False

        try:
            wake_success = await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charge_switch_entity
            )
            if not wake_success:
                _LOGGER.warning("Wake failed (possibly due to API credits), skipping stop charge command")
                return False

            await hass.services.async_call(
                "switch",
                "turn_off",
                {"entity_id": charge_switch_entity},
                blocking=True,
            )
            _LOGGER.info(f"Stopped EV charging via {charge_switch_entity}")
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to stop EV charging: {e}")

            # Check if this is a credit/payment error
            if _is_api_credit_error(str(e)):
                _mark_api_credits_exhausted("teslemetry")

            return False

    return False


async def _action_set_ev_charge_limit(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Set EV charge limit percentage via Tesla Fleet/Teslemetry or Tesla BLE.
    OCPP, generic, and Zaptec chargers don't support vehicle charge limits — returns True (no-op).
    """
    charger_type = params.get("charger_type", "tesla")
    if charger_type in ("ocpp", "generic", "zaptec"):
        _LOGGER.info("set_ev_charge_limit: not supported for %s chargers (no-op)", charger_type)
        return True

    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)

    # Accept multiple parameter names for flexibility
    percent = params.get("percent") or params.get("limit") or params.get("charge_limit_percent")
    if percent is None:
        _LOGGER.error("set_ev_charge_limit: missing percent parameter")
        return False

    # Clamp to valid range (50-100%)
    percent = max(50, min(100, int(percent)))

    # Teslemetry BT doesn't support charge limit — skip to BLE/Fleet API

    # Try ESPHome BLE if configured
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            result = await _set_ev_charge_limit_ble(
                hass,
                ble_prefix,
                percent,
                allow_backoff=not bool(params.get("_user_initiated")),
            )
            if result is None:
                return False
            if result or ev_provider == EV_PROVIDER_TESLA_BLE:
                return result

    # Use Fleet API (also fallback for Teslemetry BT which lacks charge limit)
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        # Check API credits before attempting
        if not _is_api_credit_available("teslemetry"):
            _LOGGER.debug("Skipping set EV charge limit - API credits exhausted, in cooldown period")
            return False

        charge_limit_entity = await _get_tesla_ev_entity(
            hass,
            r"number\..*charge_limit(?:_\d+)?$",
            vehicle_vin
        )

        if not charge_limit_entity:
            _LOGGER.error("Could not find Tesla charge_limit number entity")
            return False

        try:
            wake_success = await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charge_limit_entity
            )
            if not wake_success:
                _LOGGER.debug("Wake failed (possibly due to API credits), skipping set charge limit command")
                return False

            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": charge_limit_entity, "value": percent},
                blocking=True,
            )
            _LOGGER.info(f"Set EV charge limit to {percent}% via {charge_limit_entity}")
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to set EV charge limit: {e}")

            # Check if this is a credit/payment error
            if _is_api_credit_error(str(e)):
                _mark_api_credits_exhausted("teslemetry")

            return False

    return False


@_shared_physical_io
async def _action_set_ev_charging_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any]
) -> bool:
    """
    Set EV charging amperage via Tesla, OCPP, generic, or Zaptec charger.
    """
    # Accept both "amps" and "charging_amps" for flexibility. Preserve 0A
    # values for charger APIs that use amps=0 as a pause/stop command.
    amps = params.get("amps")
    if amps is None:
        amps = params.get("charging_amps")
    if amps is None:
        _LOGGER.error("set_ev_charging_amps: missing amps parameter")
        return False

    charger_type = params.get("charger_type", "tesla")

    if int(amps) == 0 and str(charger_type).strip().lower() in ("generic", "sigenergy"):
        from .shared_loadpoint import binding_for_entry
        if binding_for_entry(config_entry) is not None:
            return await _action_stop_ev_charging(hass, config_entry, params)

    if str(charger_type).strip().lower() in ("generic", "sigenergy"):
        requested_vehicle_id = (
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
            or params.get("vehicle_vin")
            or params.get("vehicle_id")
        )
        resolved_command = await _resolve_shared_loadpoint_direct_command(
            hass,
            config_entry,
            requested_vehicle_id,
            params,
            acquire_shared_lease=True,
            require_live_shared_profile_soc=int(amps) > 0,
        )
        if resolved_command is None:
            return False
        _physical_vehicle_id, params = resolved_command
        if is_shared_stop_fenced(hass, config_entry, _physical_vehicle_id):
            return False
        if not _reserve_automated_shared_loadpoint_sequence(hass, config_entry, params):
            return False

    # OCPP charger
    if charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP set amps: no charger ID configured")
            return False
        return await _set_ocpp_charging_amps(hass, ocpp_charger_id, int(amps))

    # Zaptec standalone charger
    if charger_type == "zaptec":
        return await _set_zaptec_charging_amps(hass, config_entry, int(amps))

    # Sigenergy EVAC direct Modbus charger
    if charger_type == "sigenergy":
        params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
        if not params.get("supports_rate_control", True):
            _LOGGER.info(
                "Sigenergy EVDC does not expose writable charge-current control; ignoring amps update"
            )
            return True
        return await _set_sigenergy_charger_amps(hass, config_entry, params, int(amps))

    # HA-native charger integrations
    if _is_ha_native_charger_type(charger_type):
        return await _set_ha_native_charging_amps(hass, params, int(amps))

    # Generic charger
    if charger_type == "generic":
        amps_entity = params.get("charger_amps_entity")
        if not amps_entity:
            _LOGGER.error("Generic charger set amps: no amps entity configured")
            return False
        applied_amps = _normalize_generic_charger_amps(hass, amps_entity, int(amps))
        if applied_amps is None:
            return False
        if await _set_generic_charger_amps_entity(hass, amps_entity, int(amps)):
            _LOGGER.info("Generic charger set to %dA via %s", applied_amps, amps_entity)
            return True
        return False

    # Tesla charger: existing logic below
    params.pop("_tesla_entity_range_fallback_amps", None)
    ev_config = _get_ev_config(config_entry)
    ev_provider = ev_config["ev_provider"]
    vehicle_vin = params.get("vehicle_vin")
    ble_prefix = _resolve_ble_prefix_for_vehicle(hass, config_entry, vehicle_vin)
    configured_max_amps = _coerce_positive_int(params.get("max_charge_amps"))
    allow_stale_entity_max_override = bool(
        params.get("allow_stale_entity_max_override")
    )

    # Tesla current entities can expose and sustain a positive current below
    # the conventional 5A floor. Each command helper validates the selected
    # entity's own positive minimum and otherwise falls back conservatively.
    amps = max(1, min(80, int(amps)))
    if configured_max_amps is not None:
        amps = min(configured_max_amps, amps)

    # Prefer the free, explicitly paired ESPHome BLE control path.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        if _is_ble_available(hass, ble_prefix):
            result = await _set_ev_charging_amps_ble(
                hass,
                ble_prefix,
                amps,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
                params=params,
                allow_backoff=not bool(params.get("_user_initiated")),
            )
            if result is None:
                return False
            range_fallback_applied = (
                params.get("_tesla_entity_range_fallback_amps") is not None
            )
            if (
                result
                and range_fallback_applied
                and ev_provider == EV_PROVIDER_BOTH
                and params.get("prefer_vin_scoped_current_control")
            ):
                params["max_charge_amps"] = configured_max_amps
                _LOGGER.info(
                    "Tesla BLE accepted a temporary entity-range fallback; "
                    "trying the VIN-scoped provider for %dA",
                    amps,
                )
            elif result or ev_provider == EV_PROVIDER_TESLA_BLE:
                return result

    # Teslemetry Bluetooth is the next local, vehicle-specific fallback.
    if ev_provider in (EV_PROVIDER_TESLEMETRY_BT, EV_PROVIDER_BOTH):
        tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
        tbt_matches_vehicle = (
            not vehicle_vin
            or not (len(vehicle_vin) == 17 and vehicle_vin.isalnum())
            or str(tbt_prefix or "").lower() == vehicle_vin.lower()
        )
        if tbt_matches_vehicle and _is_teslemetry_bt_available(hass, tbt_prefix):
            result = await _set_ev_charging_amps_teslemetry_bt(
                hass,
                tbt_prefix,
                amps,
                allow_stale_entity_max_override=allow_stale_entity_max_override,
                configured_max_amps=configured_max_amps,
                params=params,
            )
            range_fallback_applied = (
                params.get("_tesla_entity_range_fallback_amps") is not None
            )
            if (
                result
                and range_fallback_applied
                and ev_provider == EV_PROVIDER_BOTH
                and params.get("prefer_vin_scoped_current_control")
            ):
                params["max_charge_amps"] = configured_max_amps
                _LOGGER.info(
                    "Teslemetry BT accepted a temporary entity-range fallback; "
                    "trying the VIN-scoped provider for %dA",
                    amps,
                )
            elif result or ev_provider == EV_PROVIDER_TESLEMETRY_BT:
                return result

    # Use Fleet API
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # Check API credits before attempting
        if not _is_api_credit_available("teslemetry"):
            _LOGGER.debug("Skipping set EV charging amps - API credits exhausted, in cooldown period")
            return False

        # Tesla Fleet uses charge_current, some versions use charging_amps
        charging_amps_entity = await _get_tesla_ev_entity(
            hass,
            r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
            vehicle_vin
        )

        if not charging_amps_entity:
            _LOGGER.error("Could not find Tesla charge_current/charging_amps number entity")
            return False

        entity_min = TESLA_UNKNOWN_CHARGER_SAFE_AMPS
        entity_max = 32
        try:
            # Check entity's actual min/max limits and clamp accordingly
            entity_state = hass.states.get(charging_amps_entity)
            if entity_state:
                entity_min = (
                    _tesla_charge_current_positive_floor(
                        hass,
                        charging_amps_entity,
                    )
                    or TESLA_UNKNOWN_CHARGER_SAFE_AMPS
                )
                entity_max = _coerce_positive_int(entity_state.attributes.get("max"), 32) or 32
                effective_max = entity_max
                if (
                    allow_stale_entity_max_override
                    and configured_max_amps is not None
                    and configured_max_amps > entity_max
                ):
                    effective_max = configured_max_amps
                    _LOGGER.debug(
                        "Tesla charging amps using configured max %dA over entity max %dA",
                        configured_max_amps,
                        entity_max,
                    )
                original_amps = amps
                amps = max(entity_min, min(effective_max, amps))
                if amps != original_amps:
                    _LOGGER.info(
                        f"Clamped charging amps from {original_amps}A to {amps}A "
                        f"(entity range: {entity_min}-{entity_max}A)"
                    )

            wake_success = await _wake_tesla_ev_for_command(
                hass, vehicle_vin, charging_amps_entity
            )
            if not wake_success:
                _LOGGER.debug("Wake failed (possibly due to API credits), skipping set amps command")
                return False

            # Waking the vehicle can invalidate the Fleet number entity while
            # HA refreshes its state. Never send a command using the stale
            # pre-wake entity snapshot.
            entity_state = hass.states.get(charging_amps_entity)
            entity_state_value = str(
                getattr(entity_state, "state", "") or ""
            ).strip().lower()
            if entity_state is None or entity_state_value in {
                "",
                "unknown",
                "unavailable",
            }:
                _LOGGER.error(
                    "Tesla charge-current entity %s unavailable after wake; "
                    "refusing to set charging amps",
                    charging_amps_entity,
                )
                return False

            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": charging_amps_entity, "value": amps},
                blocking=True,
            )
            params.pop("_tesla_entity_range_fallback_amps", None)
            if configured_max_amps is not None:
                params["max_charge_amps"] = configured_max_amps
            _LOGGER.info(f"Set EV charging amps to {amps}A via {charging_amps_entity}")
            return True
        except Exception as e:
            fallback_amps = None
            if _is_number_range_error(str(e)):
                fallback_amps = _tesla_entity_max_fallback_amps(
                    amps,
                    entity_min,
                    entity_max,
                    allow_stale_entity_max_override=allow_stale_entity_max_override,
                    configured_max_amps=configured_max_amps,
                )
            if fallback_amps is not None:
                try:
                    await hass.services.async_call(
                        "number",
                        "set_value",
                        {"entity_id": charging_amps_entity, "value": fallback_amps},
                        blocking=True,
                    )
                    params["max_charge_amps"] = fallback_amps
                    params["_tesla_entity_range_fallback_amps"] = fallback_amps
                    _LOGGER.info(
                        "Set EV charging amps to %dA via %s after entity range fallback",
                        fallback_amps,
                        charging_amps_entity,
                    )
                    return True
                except Exception as fallback_error:
                    _LOGGER.error(
                        "Failed Tesla entity range fallback to %dA: %s",
                        fallback_amps,
                        fallback_error,
                    )

            _LOGGER.error(f"Failed to set EV charging amps: {e}")

            # Check if this is a credit/payment error
            if _is_api_credit_error(str(e)):
                _mark_api_credits_exhausted("teslemetry")

            return False

    return False


# =============================================================================
# Dynamic EV Charging (adjusts amps based on battery discharge and grid import)
# =============================================================================

# Global storage for dynamic EV charging state per config entry
# Structure: { entry_id: { vehicle_id: { state... }, ... }, ... }
_dynamic_ev_state: Dict[str, Dict[str, Dict[str, Any]]] = {}
_smart_schedule_effective_authorizations: Dict[
    str, Dict[str, Dict[str, Any]]
] = {}
_SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS = 90
_BATTERY_FULL_RESERVE_BYPASS_SOC = 99.0
_BATTERY_TAPER_BYPASS_SOC = 95.0
_BATTERY_TARGET_SHORTFALL_KW = 0.2
_SITE_HEADROOM_EPSILON_KW = 0.1
_BATTERY_ACCEPTANCE_MATCH_KW = 0.5
_BATTERY_ACCEPTANCE_MARGIN_KW = 0.3
_BATTERY_ACCEPTANCE_STABLE_SAMPLES = 2
_BATTERY_ACCEPTANCE_EMA_ALPHA = 0.35
_ACTIVE_EV_POWER_EPSILON_KW = 0.05
_BATTERY_FLOOR_STOP_RETRY_SECONDS = 30

# Lock to prevent duplicate dynamic EV charging sessions from concurrent triggers
_start_dynamic_lock = asyncio.Lock()
_dynamic_start_lock_task: ContextVar[asyncio.Task | None] = ContextVar("dynamic_start_lock_task", default=None)
_dynamic_ev_update_locks: Dict[str, asyncio.Lock] = {}
_dynamic_ev_solar_update_locks: Dict[str, asyncio.Lock] = {}
_phase_load_management_locks: Dict[str, asyncio.Lock] = {}
_phase_load_management_targets: Dict[str, Dict[str, Dict[str, Any]]] = {}

_AUTOMATED_SHARED_SEQUENCE_BUDGET_KEY = "_automated_shared_loadpoint_sequence_budget"
_AUTOMATED_SHARED_DECISION_LEDGER_KEY = "_automated_shared_loadpoint_decision_ledger"
_AUTOMATED_SHARED_SEQUENCE_TOKEN_KEY = "_automated_shared_sequence_token"
_SHARED_HANDOVER_KEY = "_shared_loadpoint_handover"
_EXTERNAL_SESSION_STOP_AUTHORIZATION = object()


def _automated_shared_sequence_entry_data(
    hass: HomeAssistant, config_entry: ConfigEntry | None
) -> dict[str, Any] | None:
    """Return the transient entry data used only by an auto-evaluation cycle."""
    if config_entry is None:
        return None
    entry_data = getattr(hass, "data", {}).get(DOMAIN, {}).get(config_entry.entry_id)
    return entry_data if isinstance(entry_data, dict) else None


def _begin_automated_shared_loadpoint_cycle(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Start a private, per-evaluation shared-loadpoint sequence budget."""
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is not None:
        handover = entry_data.get(_SHARED_HANDOVER_KEY)
        if isinstance(handover, dict):
            handover["reaffirmed"] = False
        entry_data[_AUTOMATED_SHARED_SEQUENCE_BUDGET_KEY] = {
            "generation": object(),
            "reservations": {},
        }
        entry_data[_AUTOMATED_SHARED_DECISION_LEDGER_KEY] = {}


def _clear_automated_shared_loadpoint_cycle(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Discard the private budget when its auto-evaluation cycle completes."""
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is not None:
        entry_data.pop(_AUTOMATED_SHARED_SEQUENCE_BUDGET_KEY, None)
        entry_data.pop(_AUTOMATED_SHARED_DECISION_LEDGER_KEY, None)


def _expire_unconfirmed_shared_handover(hass, config_entry):
    """Do not reserve a charger for a policy that did not allow it this cycle."""
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    handover = entry_data.get(_SHARED_HANDOVER_KEY) if entry_data is not None else None
    if handover and not handover.get("reaffirmed"):
        entry_data.pop(_SHARED_HANDOVER_KEY, None)


def _shared_handover_waiting(hass, config_entry, loadpoint, profile, owner_mode):
    """Distinguish a pending stop from a failed charger start."""
    from .ev_ownership import owner_family
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    handover = entry_data.get(_SHARED_HANDOVER_KEY) if entry_data is not None else None
    return bool(handover and handover.get("loadpoint") == loadpoint
                and handover.get("profile") == profile
                and owner_family(handover.get("owner_mode")) == owner_family(owner_mode))


def _remember_shared_handover(hass, config_entry, loadpoint, params, pending):
    """Remember only a current selected profile's allowed automated successor."""
    from .ev_ownership import owner_family
    from .shared_loadpoint import resolve_active_shared_profile

    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is None or not pending:
        return
    profile = params.get("active_logical_vehicle_id")
    if not profile or resolve_active_shared_profile(hass, config_entry) != profile:
        return
    ledger = entry_data.get(_AUTOMATED_SHARED_DECISION_LEDGER_KEY, {})
    decision = ledger.get(loadpoint, {}).get(profile, {})
    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    if decision.get("allowed") and owner_family(decision.get("responsible_mode")) == owner_family(owner_mode):
        entry_data[_SHARED_HANDOVER_KEY] = {
            "loadpoint": loadpoint, "profile": profile, "owner_mode": owner_mode,
            "pending": pending, "reaffirmed": True,
        }


async def _preflight_shared_solar_surplus_decision(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> dict[str, Any] | None:
    """Return a command-neutral Solar Surplus admission for a shared loadpoint.

    This bridge intentionally only reads the current selected binding, persisted
    Solar Surplus policy, and cycle reconciliation.  It does not reserve a
    command sequence, claim ownership, or create/update a dynamic session.
    """
    from .shared_loadpoint import (
        canonical_shared_loadpoint_id,
        resolve_active_shared_profile,
    )

    active_profile_id = resolve_active_shared_profile(hass, config_entry)
    if active_profile_id is None:
        return None
    loadpoint_id = canonical_shared_loadpoint_id(config_entry, active_profile_id)
    if loadpoint_id not in {"generic_ev", "sigenergy_charger"}:
        return None

    denied = lambda reason: {
        "allowed": False,
        "reason": reason,
        "source": "solar_surplus",
    }
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is None:
        return denied("shared loadpoint cycle context is unavailable")
    context = entry_data.get("_shared_loadpoint_cycle_context")
    if not isinstance(context, Mapping):
        return denied("shared loadpoint cycle context is unavailable")
    if (
        context.get("active_profile_id") != active_profile_id
        or context.get("binding_id") != loadpoint_id
    ):
        return denied("shared loadpoint cycle context does not match the selected profile")
    if context.get("physical_active") is None or context.get("evidence") == "managed_charging_status":
        # Status alone can confirm a managed Start for reporting; it is not
        # a site/load observation for standalone Solar admission.
        return denied("shared loadpoint cycle context is unknown or stale")

    store = entry_data.get("automation_store")
    stored_data = getattr(store, "_data", {}) or {}
    solar_config = stored_data.get("solar_surplus_config")
    if not isinstance(solar_config, Mapping) or not normalize_solar_surplus_config(
        solar_config
    ).get("enabled", False):
        return denied("Solar Surplus is disabled")

    vehicle_configs = stored_data.get("vehicle_charging_configs", [])
    selected_config = next(
        (
            candidate
            for candidate in vehicle_configs
            if isinstance(candidate, Mapping)
            and candidate.get("vehicle_id") == active_profile_id
        ),
        None,
    )
    if selected_config is None:
        return denied("selected shared profile has no Solar Surplus configuration")
    if selected_config.get("solar_charging_enabled", True) is False:
        return denied("Solar Surplus is disabled for the selected shared profile")
    expected_charger_type = "generic" if loadpoint_id == "generic_ev" else "sigenergy"
    if str(selected_config.get("charger_type") or "").strip().lower() != expected_charger_type:
        return denied("selected shared profile backend does not match its physical loadpoint")

    if loadpoint_id == "sigenergy_charger":
        from .ev_charging_planner import _read_shared_solar_evac_connection

        plugged = await _read_shared_solar_evac_connection(hass, config_entry, active_profile_id)
        if plugged is None:
            return denied("Sigenergy charger connection is unavailable")
    else:
        from .ev_charging_planner import is_ev_plugged_in

        plugged = await is_ev_plugged_in(hass, config_entry, vehicle_vin=active_profile_id)
    if not plugged:
        return denied("vehicle is not plugged in")
    return {"allowed": True, "reason": "", "source": "solar_surplus"}


async def _evaluate_shared_solar_candidate(hass, config_entry, params):
    """Observe Solar's actual admission inputs without creating a session or trial.

    ``None`` means unknown and must not authorize an ownership transition.
    The existing Solar rate controller remains authoritative after handover.
    """
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    binding = binding_for_entry(config_entry)
    profile = resolve_active_shared_profile(hass, config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    changed = getattr(selector, 'last_changed', None)
    if not profile or changed is None or profile != params.get('active_logical_vehicle_id'):
        return None

    def selection_unchanged():
        current = hass.states.get(binding.connected_vehicle_entity)
        return (resolve_active_shared_profile(hass, config_entry) == profile
                and getattr(current, 'last_changed', None) == changed)

    admission = await _preflight_shared_solar_surplus_decision(hass, config_entry)
    if not selection_unchanged() or admission is None:
        return None
    if not admission.get('allowed'):
        return {'eligible': False, 'reason': admission.get('reason')}
    solar_params = _refresh_solar_surplus_runtime_params(
        hass, config_entry.entry_id, {**params, 'owner_mode': 'solar_surplus'})
    soc_reason = await _dynamic_ev_full_soc_reason(hass, config_entry, params['vehicle_id'], solar_params)
    if soc_reason:
        reason = 'vehicle_full' if soc_reason.endswith('already full') else soc_reason
        return {'eligible': False, 'reason': reason} if selection_unchanged() else None
    live = await _get_tesla_live_status(hass, config_entry)
    if not selection_unchanged() or not isinstance(live, dict):
        return None
    try:
        values = [float(live[k]) for k in ('battery_soc', 'solar_power', 'grid_power', 'battery_power')]
        if not all(math.isfinite(v) for v in values):
            return None
        soc, _, grid, battery = values
        if not 0 <= soc <= 100:
            return None
        voltage, phases = float(solar_params.get('voltage', 240)), float(solar_params.get('phases', 1))
        configured_max = float(solar_params.get('max_charge_amps', 32))
        min_amps = float(_effective_min_charge_amps(solar_params, hass))
        if not all(math.isfinite(v) and v > 0 for v in (voltage, phases, configured_max, min_amps)):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    price = _get_current_ev_export_price(hass, config_entry.entry_id)
    if (not _shared_solar_uses_joint_plan(hass, config_entry, params['vehicle_id'], solar_params)
            and not solar_surplus_price_allows_charging(price, solar_params)):
        return {'eligible': False, 'reason': 'export_price'} if selection_unchanged() else None
    charger_meter = None
    if solar_params.get('charger_type') == 'sigenergy':
        charger_meter = await _read_sigenergy_charger_power_kw(hass, config_entry, solar_params)
    ev_kw, available = await _get_observed_ev_power_reading_kw(
        hass, params['vehicle_id'], solar_params,
        allow_wall_connector_fallback=True, charger_meter_power_kw=charger_meter)
    if not selection_unchanged():
        return None
    context = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get('_shared_loadpoint_cycle_context', {})
    if not available:
        if context.get('physical_active') is not False:
            return None
        ev_kw = 0.0
    try:
        ev_kw = float(ev_kw)
        if not math.isfinite(ev_kw) or ev_kw < 0:
            return None
        capacity = float(_calculate_solar_surplus(
            live, ev_kw, solar_params, hass,
            site_data=hass.data.get(DOMAIN, {}).get(config_entry.entry_id),
            learn_battery_acceptance=True,
        ))
        floor = float(get_solar_surplus_min_battery_soc(solar_params))
        battery_charge = max(0.0, -battery / 1000)
        parallel = _solar_parallel_start_available(
            allow_parallel=solar_params.get('allow_parallel_charging'), battery_soc=soc,
            min_soc=floor, battery_charge_kw=battery_charge,
            battery_discharge_kw=max(0.0, battery / 1000), grid_power_kw=grid / 1000,
            grid_import_tolerance_kw=float(solar_params.get('grid_import_tolerance_kw', 0.1)),
            raw_surplus_kw=capacity)
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(params['vehicle_id'], {})
        continuing = bool(runtime.get('active') and runtime.get('active_profile_id') == profile
            and runtime.get('charging_started') and not runtime.get('paused')
            and runtime.get('params', {}).get('owner_mode') == 'solar_surplus'
            and soc >= float(solar_params.get('pause_below_soc', max(0, floor - 10)))
            and (not solar_params.get('allow_parallel_charging') or soc >= floor or parallel))
        battery_permits = soc >= floor or parallel or continuing
        if not battery_permits:
            return {'eligible': False, 'reason': 'battery_floor', 'selection_changed': changed}
        eligible = capacity >= min_amps * voltage * phases / 1000
        return {'eligible': bool(eligible), 'capacity_kw': capacity,
                'max_kw': configured_max * voltage * phases / 1000,
                'min_kw': min_amps * voltage * phases / 1000,
                'floor_soc': floor / 100, 'parallel': bool(parallel),
                'params': solar_params, 'selection_changed': changed}
    except (TypeError, ValueError, OverflowError):
        return None


def _record_automated_shared_loadpoint_decision(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    *,
    allowed: bool,
    responsible_mode: str,
    reason: str,
    source: str,
) -> None:
    """Record a policy decision for the selected shared loadpoint in this cycle."""
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is None:
        return
    ledger = entry_data.get(_AUTOMATED_SHARED_DECISION_LEDGER_KEY)
    if not isinstance(ledger, dict):
        return

    from .shared_loadpoint import (
        canonical_shared_loadpoint_id,
        resolve_active_shared_profile,
    )

    active_profile_id = resolve_active_shared_profile(hass, config_entry)
    if active_profile_id is None:
        return
    loadpoint_id = canonical_shared_loadpoint_id(config_entry, active_profile_id)
    if loadpoint_id not in ("generic_ev", "sigenergy_charger"):
        return
    from .ev_ownership import owner_family
    handover = entry_data.get(_SHARED_HANDOVER_KEY)
    if handover and handover.get("profile") == active_profile_id and (
        owner_family(handover.get("owner_mode")) == owner_family(responsible_mode)
    ):
        if allowed:
            handover["reaffirmed"] = True
        else:
            entry_data.pop(_SHARED_HANDOVER_KEY, None)
    ledger.setdefault(loadpoint_id, {})[active_profile_id] = {
        "allowed": bool(allowed),
        "responsible_mode": responsible_mode,
        "reason": reason,
        "source": source,
    }
    try:
        observer = entry_data.get('decision_diagnostics')
        if observer is not None:
            safe_reasons = {
                'shared loadpoint cycle context is unavailable': 'cycle_unavailable',
                'shared loadpoint cycle context does not match the selected profile': 'selector_changed',
                'shared loadpoint cycle context is unknown or stale': 'telemetry_unknown',
                'Solar Surplus is disabled': 'solar_disabled',
                'selected shared profile has no Solar Surplus configuration': 'profile_unconfigured',
                'Solar Surplus is disabled for the selected shared profile': 'profile_solar_disabled',
                'selected shared profile backend does not match its physical loadpoint': 'backend_mismatch',
                'vehicle is not plugged in': 'unplugged',
                'Solar-only mode - no grid charging': 'solar_only',
            }
            reason_code = safe_reasons.get(reason)
            if reason.startswith('Grid price '):
                reason_code = 'above_price_cap'
            elif reason.startswith('In demand peak period'):
                reason_code = 'demand_window'
            elif reason.startswith('Opportunistic blocked by price policy:'):
                reason_code = 'price_policy_blocked'
            observer.emit('ev', {'event': 'shared_policy_decision', 'profile': active_profile_id,
                                 'owner_mode': responsible_mode, 'source': source, 'reason': reason_code,
                                 'allowed': bool(allowed), 'trace_id': _current_decision_trace()})
    except Exception:
        pass


async def _adopt_observed_solar_surplus_shared_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    binding_id: str,
    active_profile_id: str,
    selected_params: Mapping[str, Any],
    observed_at: datetime | None,
) -> bool:
    """Attach Solar runtime state to a proven active shared loadpoint.

    This deliberately creates no command and no timer.  The next ordinary Solar
    tick owns all rate and stop decisions through its existing dynamic guards.
    """
    expected_charger = "generic" if binding_id == "generic_ev" else "sigenergy"
    if (
        binding_id not in {"generic_ev", "sigenergy_charger"}
        or not active_profile_id
        or str(selected_params.get("charger_type") or "").lower() != expected_charger
    ):
        return False
    entry_id = config_entry.entry_id
    existing = _dynamic_ev_state.get(entry_id, {}).get(binding_id)
    if isinstance(existing, dict) and existing.get("active"):
        return existing.get("active_profile_id") == active_profile_id

    from .ev_ownership import claim_ev_ownership, get_ev_ownership

    _lease_id, lease = get_ev_ownership(hass, config_entry, binding_id)
    if isinstance(lease, Mapping) and lease.get("owner") == "powersync":
        return False

    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})
    store = entry_data.get("automation_store")
    stored = getattr(store, "_data", {}) or {}
    solar_config = normalize_solar_surplus_config(stored.get("solar_surplus_config"))
    params = {
        **dict(selected_params),
        "vehicle_id": binding_id,
        "vehicle_vin": binding_id,
        "active_logical_vehicle_id": active_profile_id,
        "dynamic_mode": "solar_surplus",
        "owner_mode": "solar_surplus",
        "charger_type": expected_charger,
        "min_charge_amps": selected_params.get("min_amps", selected_params.get("min_charge_amps", 5)),
        "max_charge_amps": selected_params.get("max_amps", selected_params.get("max_charge_amps", 32)),
        "voltage": selected_params.get("voltage", 240),
        "phases": selected_params.get("phases", 1),
        "household_buffer_kw": solar_config.get("household_buffer_kw", 0.5),
        "surplus_calculation": solar_config.get("surplus_calculation", "grid_based"),
        "sustained_surplus_minutes": solar_config.get("sustained_surplus_minutes", 2),
        "stop_delay_minutes": solar_config.get("stop_delay_minutes", 5),
        "min_battery_soc": get_solar_surplus_min_battery_soc(solar_config),
        "pause_below_soc": max(0, get_solar_surplus_min_battery_soc(solar_config) - 10),
        "adoption_provenance": "observed_external_session",
        "adopted_at": (observed_at or dt_util.now()).isoformat(),
    }
    _dynamic_ev_state.setdefault(entry_id, {})[binding_id] = {
        "active": True,
        "active_profile_id": active_profile_id,
        "params": params,
        "current_amps": 0,
        "target_amps": 0,
        "cancel_timer": None,
        "priority": selected_params.get("priority", 1),
        "paused": False,
        "paused_reason": None,
        "charging_started": True,
        "external_generic_session": expected_charger == "generic",
        "external_start_detection_armed": False,
        "external_manual_override": False,
        "reason": "Adopted observed external Solar Surplus session",
        "vehicle_name": selected_params.get("display_name"),
        "session_id": None,
    }
    try:
        from .ev_charging_session import get_session_manager

        manager = get_session_manager()
        if manager is not None:
            existing_session = getattr(manager, "active_sessions", {}).get(binding_id)
            if existing_session is not None and not getattr(existing_session, "completed", False):
                if getattr(existing_session, "vehicle_id", None) != active_profile_id:
                    _dynamic_ev_state[entry_id].pop(binding_id, None)
                    return False
                session = existing_session
            else:
                session = await manager.start_session(
                    vehicle_id=active_profile_id,
                    logical_vehicle_id=active_profile_id,
                    loadpoint_id=binding_id,
                    mode="solar_surplus",
                    start_time=observed_at or dt_util.now(),
                    **_logical_session_soc_provenance(hass, config_entry, active_profile_id),
                )
            _dynamic_ev_state[entry_id][binding_id]["session_id"] = session.id
    except Exception as err:
        _LOGGER.debug("Solar surplus observed-session tracking failed: %s", err)

    state = _dynamic_ev_state[entry_id][binding_id]
    state["ownership"] = claim_ev_ownership(
        hass,
        config_entry,
        binding_id,
        owner_mode="solar_surplus",
        session_id=state.get("session_id"),
        reason=state["reason"],
        extra={
            "active_profile_id": active_profile_id,
            "charger_type": expected_charger,
            "adoption_provenance": "observed_external_session",
        },
    )
    entry_data["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
    return True


async def _adopt_observed_price_level_shared_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    binding_id: str,
    active_profile_id: str,
    selected_params: Mapping[str, Any],
    observed_at: datetime | None,
) -> bool:
    """Attach Price-Level to a proven externally active shared loadpoint.

    This adoption is runtime, session, and lease bookkeeping only. It emits no
    hardware start/current write and schedules no timer; the next Price-Level
    evaluation owns the normal start or stop decision.
    """
    expected_charger = "generic" if binding_id == "generic_ev" else "sigenergy"
    if (
        binding_id not in {"generic_ev", "sigenergy_charger"}
        or not active_profile_id
        or str(selected_params.get("charger_type") or "").lower() != expected_charger
    ):
        return False
    entry_id = config_entry.entry_id
    existing = _dynamic_ev_state.get(entry_id, {}).get(binding_id)
    if isinstance(existing, dict) and existing.get("active"):
        return existing.get("active_profile_id") == active_profile_id

    from .ev_ownership import claim_ev_ownership, get_ev_ownership

    _lease_id, lease = get_ev_ownership(hass, config_entry, binding_id)
    if isinstance(lease, Mapping) and lease.get("owner") == "powersync":
        return False
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})
    params = {
        **dict(selected_params),
        "vehicle_id": binding_id,
        "vehicle_vin": binding_id,
        "active_logical_vehicle_id": active_profile_id,
        "dynamic_mode": "price_level",
        "owner_mode": "price_level",
        "charger_type": expected_charger,
        "min_charge_amps": selected_params.get("min_amps", selected_params.get("min_charge_amps", 5)),
        "max_charge_amps": selected_params.get("max_amps", selected_params.get("max_charge_amps", 32)),
        "voltage": selected_params.get("voltage", 240),
        "phases": selected_params.get("phases", 1),
        "adoption_provenance": "observed_external_session",
        "adopted_at": (observed_at or dt_util.now()).isoformat(),
    }
    _dynamic_ev_state.setdefault(entry_id, {})[binding_id] = {
        "active": True,
        "active_profile_id": active_profile_id,
        "params": params,
        "current_amps": 0,
        "target_amps": 0,
        "cancel_timer": None,
        "priority": selected_params.get("priority", 1),
        "paused": False,
        "paused_reason": None,
        "charging_started": True,
        "reason": "Adopted observed external Price-Level session",
        "vehicle_name": selected_params.get("display_name"),
        "session_id": None,
    }
    try:
        from .ev_charging_session import get_session_manager

        manager = get_session_manager()
        if manager is not None:
            existing_session = getattr(manager, "active_sessions", {}).get(binding_id)
            if existing_session is not None and not getattr(existing_session, "completed", False):
                if getattr(existing_session, "vehicle_id", None) != active_profile_id:
                    _dynamic_ev_state[entry_id].pop(binding_id, None)
                    return False
                session = existing_session
            else:
                session = await manager.start_session(
                    vehicle_id=active_profile_id,
                    logical_vehicle_id=active_profile_id,
                    loadpoint_id=binding_id,
                    mode="price_level",
                    start_time=observed_at or dt_util.now(),
                    **_logical_session_soc_provenance(hass, config_entry, active_profile_id),
                )
            _dynamic_ev_state[entry_id][binding_id]["session_id"] = session.id
    except Exception as err:
        _LOGGER.debug("Price-Level observed-session tracking failed: %s", err)

    state = _dynamic_ev_state[entry_id][binding_id]
    state["ownership"] = claim_ev_ownership(
        hass,
        config_entry,
        binding_id,
        owner_mode="price_level",
        session_id=state.get("session_id"),
        reason=state["reason"],
        extra={
            "active_profile_id": active_profile_id,
            "charger_type": expected_charger,
            "adoption_provenance": "observed_external_session",
        },
    )
    entry_data["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
    return True


async def _adopt_observed_scheduled_shared_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    binding_id: str,
    active_profile_id: str,
    selected_params: Mapping[str, Any],
    observed_at: datetime | None,
) -> bool:
    """Attach Scheduled runtime state to a proven active shared loadpoint.

    Adoption emits neither a hardware start/current write nor a timer. The next
    Scheduled evaluation owns normal rate and stop behavior.
    """
    expected_charger = "generic" if binding_id == "generic_ev" else "sigenergy"
    if (
        binding_id not in {"generic_ev", "sigenergy_charger"}
        or not active_profile_id
        or str(selected_params.get("charger_type") or "").lower() != expected_charger
    ):
        return False
    entry_id = config_entry.entry_id
    existing = _dynamic_ev_state.get(entry_id, {}).get(binding_id)
    if isinstance(existing, dict) and existing.get("active"):
        return existing.get("active_profile_id") == active_profile_id

    from .ev_ownership import claim_ev_ownership, get_ev_ownership

    _lease_id, lease = get_ev_ownership(hass, config_entry, binding_id)
    if isinstance(lease, Mapping) and lease.get("owner") == "powersync":
        return False

    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})
    params = {
        **dict(selected_params),
        "vehicle_id": binding_id,
        "vehicle_vin": binding_id,
        "active_logical_vehicle_id": active_profile_id,
        "dynamic_mode": "scheduled",
        "owner_mode": "scheduled",
        "charger_type": expected_charger,
        "min_charge_amps": selected_params.get("min_amps", selected_params.get("min_charge_amps", 5)),
        "max_charge_amps": selected_params.get("max_amps", selected_params.get("max_charge_amps", 32)),
        "voltage": selected_params.get("voltage", 240),
        "phases": selected_params.get("phases", 1),
        "adoption_provenance": "observed_external_session",
        "adopted_at": (observed_at or dt_util.now()).isoformat(),
    }
    _dynamic_ev_state.setdefault(entry_id, {})[binding_id] = {
        "active": True,
        "active_profile_id": active_profile_id,
        "params": params,
        "current_amps": 0,
        "target_amps": 0,
        "cancel_timer": None,
        "priority": selected_params.get("priority", 1),
        "paused": False,
        "paused_reason": None,
        "charging_started": True,
        "reason": "Adopted observed external Scheduled Charging session",
        "vehicle_name": selected_params.get("display_name"),
        "session_id": None,
    }
    try:
        from .ev_charging_session import get_session_manager

        manager = get_session_manager()
        if manager is not None:
            existing_session = getattr(manager, "active_sessions", {}).get(binding_id)
            if existing_session is not None and not getattr(existing_session, "completed", False):
                if getattr(existing_session, "vehicle_id", None) != active_profile_id:
                    _dynamic_ev_state[entry_id].pop(binding_id, None)
                    return False
                session = existing_session
            else:
                session = await manager.start_session(
                    vehicle_id=active_profile_id,
                    logical_vehicle_id=active_profile_id,
                    loadpoint_id=binding_id,
                    mode="scheduled",
                    start_time=observed_at or dt_util.now(),
                    **_logical_session_soc_provenance(hass, config_entry, active_profile_id),
                )
            _dynamic_ev_state[entry_id][binding_id]["session_id"] = session.id
    except Exception as err:
        _LOGGER.debug("Scheduled observed-session tracking failed: %s", err)

    state = _dynamic_ev_state[entry_id][binding_id]
    state["ownership"] = claim_ev_ownership(
        hass,
        config_entry,
        binding_id,
        owner_mode="scheduled",
        session_id=state.get("session_id"),
        reason=state["reason"],
        extra={
            "active_profile_id": active_profile_id,
            "charger_type": expected_charger,
            "adoption_provenance": "observed_external_session",
        },
    )
    entry_data["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
    return True


async def _adopt_observed_smart_schedule_shared_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    binding_id: str,
    active_profile_id: str,
    selected_params: Mapping[str, Any],
    observed_at: datetime | None,
) -> bool:
    """Attach Smart Schedule to a proven externally active shared loadpoint.

    This is session and ownership bookkeeping only; it deliberately does not
    invoke a charger start, current write, or timer.
    """
    expected_charger = "generic" if binding_id == "generic_ev" else "sigenergy"
    if (
        binding_id not in {"generic_ev", "sigenergy_charger"}
        or not active_profile_id
        or str(selected_params.get("charger_type") or "").lower() != expected_charger
    ):
        return False
    entry_id = config_entry.entry_id
    existing = _dynamic_ev_state.get(entry_id, {}).get(binding_id)
    if isinstance(existing, dict) and existing.get("active"):
        return existing.get("active_profile_id") == active_profile_id

    from .ev_ownership import claim_ev_ownership, get_ev_ownership

    _lease_id, lease = get_ev_ownership(hass, config_entry, binding_id)
    if isinstance(lease, Mapping) and lease.get("owner") == "powersync":
        return False
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {})
    params = {
        **dict(selected_params), "vehicle_id": binding_id, "vehicle_vin": binding_id,
        "active_logical_vehicle_id": active_profile_id, "dynamic_mode": "smart_schedule",
        "owner_mode": "smart_schedule", "charger_type": expected_charger,
        "min_charge_amps": selected_params.get("min_amps", selected_params.get("min_charge_amps", 5)),
        "max_charge_amps": selected_params.get("max_amps", selected_params.get("max_charge_amps", 32)),
        "voltage": selected_params.get("voltage", 240), "phases": selected_params.get("phases", 1),
        "adoption_provenance": "observed_external_session",
        "adopted_at": (observed_at or dt_util.now()).isoformat(),
    }
    _dynamic_ev_state.setdefault(entry_id, {})[binding_id] = {
        "active": True, "active_profile_id": active_profile_id, "params": params,
        "current_amps": 0, "target_amps": 0, "cancel_timer": None,
        "priority": selected_params.get("priority", 1), "paused": False,
        "paused_reason": None, "charging_started": True,
        "reason": "Adopted observed external Smart Schedule session",
        "vehicle_name": selected_params.get("display_name"), "session_id": None,
    }
    try:
        from .ev_charging_session import get_session_manager

        manager = get_session_manager()
        if manager is not None:
            existing_session = getattr(manager, "active_sessions", {}).get(binding_id)
            if existing_session is not None and not getattr(existing_session, "completed", False):
                if getattr(existing_session, "vehicle_id", None) != active_profile_id:
                    _dynamic_ev_state[entry_id].pop(binding_id, None)
                    return False
                session = existing_session
            else:
                session = await manager.start_session(
                    vehicle_id=active_profile_id, loadpoint_id=binding_id,
                    logical_vehicle_id=active_profile_id,
                    mode="smart_schedule", start_time=observed_at or dt_util.now(),
                    **_logical_session_soc_provenance(hass, config_entry, active_profile_id),
                )
            _dynamic_ev_state[entry_id][binding_id]["session_id"] = session.id
    except Exception as err:
        _LOGGER.debug("Smart Schedule observed-session tracking failed: %s", err)

    state = _dynamic_ev_state[entry_id][binding_id]
    state["ownership"] = claim_ev_ownership(
        hass, config_entry, binding_id, owner_mode="smart_schedule",
        session_id=state.get("session_id"), reason=state["reason"],
        extra={"active_profile_id": active_profile_id, "charger_type": expected_charger,
               "adoption_provenance": "observed_external_session"},
    )
    entry_data["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
    return True


def _reserve_automated_shared_loadpoint_sequence(
    hass: HomeAssistant, config_entry: ConfigEntry | None, params: dict[str, Any]
) -> bool:
    """Reserve one shared physical command sequence for this auto-evaluation.

    Direct and manual commands run without a cycle budget and deliberately keep
    their existing behavior.  Within an active automated cycle, nested writes
    from the same logical profile receive the original opaque token while a
    competing profile is refused before it can reach hardware.
    """
    if not params.get("shared_loadpoint_binding"):
        return True
    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is None:
        return True
    budget = entry_data.get(_AUTOMATED_SHARED_SEQUENCE_BUDGET_KEY)
    if not isinstance(budget, dict):
        return True

    logical_profile_id = str(
        params.get("active_logical_vehicle_id")
        or params.get("logical_vehicle_id")
        or ""
    )
    charger_type = str(params.get("charger_type") or "").strip().lower()
    if not logical_profile_id or charger_type not in ("generic", "sigenergy"):
        return False
    from .shared_loadpoint import canonical_shared_loadpoint_id

    loadpoint_id = canonical_shared_loadpoint_id(
        config_entry, logical_profile_id, charger_type
    )
    if loadpoint_id not in ("generic_ev", "sigenergy_charger"):
        return False
    reservations = budget.setdefault("reservations", {})
    reservation = reservations.get(loadpoint_id)
    if reservation is None:
        reservation = {
            "logical_profile_id": logical_profile_id,
            "token": object(),
        }
        reservations[loadpoint_id] = reservation
    if reservation.get("logical_profile_id") != logical_profile_id:
        _LOGGER.info(
            "Shared loadpoint automated command blocked: %s is already reserved "
            "by logical profile %s for this evaluation cycle",
            loadpoint_id,
            reservation.get("logical_profile_id"),
        )
        return False
    params[_AUTOMATED_SHARED_SEQUENCE_TOKEN_KEY] = reservation["token"]
    return True


def _generic_start_lease_identity(lease):
    return {key: (lease or {}).get(key) for key in (
        "owner", "owner_mode", "session_id", "active_profile_id",
        "started_at", "resolver_stop_lease_token",
    )}


async def _stop_unconfirmed_shared_generic_start(
    hass, config_entry, vehicle_id, params, lease, identity, runtime,
):
    """Compensate only this attempt, using the normal durable Stop fence."""
    if lease is None or not _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params):
        return False
    await _action_stop_ev_charging_locked_impl(hass, config_entry, {
        **params,
        "_expected_shared_stop_lease": lease,
        "_expected_shared_stop_identity": identity,
        "_expected_shared_stop_runtime": runtime,
        "stop_reason": "Generic charger Start was dispatched but not confirmed",
    })
    return True


def _generic_shared_start_still_authorized(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> bool:
    """Require the original private fences after delayed Generic readback.

    A cloud acknowledgement is evidence only; it cannot restore command
    authority after selector, physical lease, handoff, or evaluation-cycle
    authority has moved while the readback wait was in flight.
    """
    if not params.get("shared_loadpoint_binding"):
        return True
    if config_entry is None:
        return False

    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_loadpoint import resolve_shared_loadpoint_command

    profile_id = str(
        params.get("active_logical_vehicle_id")
        or params.get("logical_vehicle_id")
        or ""
    )
    if not profile_id:
        return False
    resolved = resolve_shared_loadpoint_command(
        hass, config_entry, profile_id, params
    )
    if (
        resolved is None
        or str(resolved.get("vehicle_id") or "") != str(vehicle_id)
        or str(resolved.get("active_logical_vehicle_id") or "") != profile_id
        or any(resolved.get(field) != params.get(field) for field in (
            "charger_switch_entity", "charger_amps_entity", "charger_status_entity", "charger_power_entity",
        ))
    ):
        return False

    entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
    if entry_data is None:
        return False
    pending = params.get("_generic_pending_start")
    if isinstance(pending, dict):
        pending_starts = entry_data.get("_pending_generic_ev_starts", {})
        if pending.get("cancelled") or pending_starts.get(vehicle_id) is not pending:
            return False

    cycle_token = params.get(_AUTOMATED_SHARED_SEQUENCE_TOKEN_KEY)
    if cycle_token is not None:
        budget = entry_data.get(_AUTOMATED_SHARED_SEQUENCE_BUDGET_KEY)
        reservation = (
            budget.get("reservations", {}).get(vehicle_id)
            if isinstance(budget, dict)
            else None
        )
        if (
            not isinstance(reservation, dict)
            or reservation.get("logical_profile_id") != profile_id
            or reservation.get("token") is not cycle_token
        ):
            return False

    _lease_id, lease = get_ev_ownership(hass, config_entry, vehicle_id)
    requested_mode = params.get("owner_mode") or params.get("dynamic_mode")
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id, {})
    return bool(
        isinstance(lease, dict)
        and lease.get("owner") == "powersync"
        and str(lease.get("active_profile_id") or "") == profile_id
        and requested_mode
        and lease.get("owner_mode") is not None
        and owner_family(requested_mode) == owner_family(lease.get("owner_mode"))
        and not bool(isinstance(runtime, dict) and runtime.get("handoff_settling"))
    )


# Global storage for regular EV charging scheduled stop (for stop_outside_window)
_ev_scheduled_stop: Dict[str, Any] = {}

# Default vehicle ID for single-vehicle setups
DEFAULT_VEHICLE_ID = "_default"


def cleanup_dynamic_ev_entry(hass: HomeAssistant, entry_id: str) -> None:
    """Cancel and remove dynamic EV runtime state for one config entry.

    This is deliberately command-neutral: unload must not send a charger
    command, release ownership belonging to another/newer runtime, or touch
    another config entry.  Persistence is performed by the caller before this
    helper runs; this helper only invalidates local callbacks and mirrors.
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    for state in list(vehicles.values()):
        if not isinstance(state, dict):
            continue
        state["active"] = False
        for timer_key in ("cancel_timer", "quick_stop_timer"):
            cancel_timer = state.get(timer_key)
            if callable(cancel_timer):
                try:
                    cancel_timer()
                except Exception as err:
                    _LOGGER.debug(
                        "Dynamic EV: failed to cancel %s for %s: %s",
                        timer_key,
                        entry_id,
                        err,
                    )
            state[timer_key] = None

    scheduled_stop = _ev_scheduled_stop.pop(entry_id, None)
    if isinstance(scheduled_stop, dict):
        cancel_timer = scheduled_stop.get("cancel")
        if callable(cancel_timer):
            try:
                cancel_timer()
            except Exception as err:
                _LOGGER.debug(
                    "Dynamic EV: failed to cancel scheduled stop for %s: %s",
                    entry_id,
                    err,
                )

    _dynamic_ev_state.pop(entry_id, None)
    _smart_schedule_effective_authorizations.pop(entry_id, None)
    _dynamic_ev_update_locks.pop(entry_id, None)
    for lock_key in tuple(_dynamic_ev_solar_update_locks):
        if lock_key.startswith(f"{entry_id}:"):
            _dynamic_ev_solar_update_locks.pop(lock_key, None)
    _phase_load_management_locks.pop(entry_id, None)
    _phase_load_management_targets.pop(entry_id, None)

    entry_data = (
        hass.data.get(DOMAIN, {}).get(entry_id)
        if isinstance(getattr(hass, "data", None), dict)
        else None
    )
    if isinstance(entry_data, dict):
        entry_data.pop("dynamic_ev_state", None)


def _fence_shared_handoff_runtime(
    hass: HomeAssistant,
    entry_id: str,
    vehicle_id: str,
    state: dict[str, Any],
) -> None:
    """Fence an outgoing shared runtime before its physical stop is dispatched.

    The stopped runtime remains stored, with its original physical parameters,
    until fresh readback confirms idle.  Marking it inactive first makes an
    already-scheduled callback fail its identity/active guard before it can
    send a stale rate or start command.
    """
    state["handoff_settling"] = True
    state["active"] = False
    for timer_key in ("cancel_timer", "quick_stop_timer"):
        cancel_timer = state.get(timer_key)
        if callable(cancel_timer):
            try:
                cancel_timer()
            except Exception as err:
                _LOGGER.debug(
                    "Dynamic EV: failed to cancel shared handoff %s for %s: %s",
                    timer_key,
                    vehicle_id,
                    err,
                )
        state[timer_key] = None

    entry_data = (
        hass.data.get(DOMAIN, {}).get(entry_id)
        if isinstance(getattr(hass, "data", None), dict)
        else None
    )
    if isinstance(entry_data, dict):
        entry_data["dynamic_ev_state"] = _dynamic_ev_state.get(entry_id, {})


def record_smart_schedule_effective_authorization(
    config_entry: ConfigEntry,
    vehicle_id: str,
    *,
    allowed: bool,
    source: str,
    hass: Optional[HomeAssistant] = None,
    optimizer_wait: bool = False,
) -> None:
    """Publish one exact-vehicle Smart Schedule execution decision.

    The optimizer plan is intentionally separate from the live executor. This
    short-lived record lets dynamic rate control recognize the one case where
    the live executor authorizes free grid charging outside its stored plan.
    """
    normalized_vin = str(vehicle_id or "").upper()
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    logical_ids = {"SHARED_EV_PROFILE_A", "SHARED_EV_PROFILE_B"}
    binding = binding_for_entry(config_entry)
    selection_changed = None
    if normalized_vin in logical_ids:
        if binding is None or hass is None or resolve_active_shared_profile(hass, config_entry) != normalized_vin.lower():
            return
        selector = hass.states.get(binding.connected_vehicle_entity)
        selection_changed = getattr(selector, "last_changed", None)
        if selection_changed is None:
            return
    elif not _is_explicit_tesla_vin(normalized_vin):
        return
    records = _smart_schedule_effective_authorizations.setdefault(config_entry.entry_id, {})
    previous = records.get(normalized_vin)
    now = time.monotonic()
    optimizer_wait = not allowed and optimizer_wait
    records[normalized_vin] = {
        "allowed": bool(allowed),
        "source": str(source or ""),
        "recorded_at": now,
        "selection_changed": selection_changed,
        "optimizer_wait": optimizer_wait,
    }
    if normalized_vin in logical_ids and hass is not None:
        stale = not isinstance(previous, dict) or previous.get("selection_changed") != selection_changed
        if isinstance(previous, dict) and not stale:
            try:
                stale = not -1 <= now - float(previous["recorded_at"]) <= _SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS
            except (KeyError, TypeError, ValueError):
                stale = True
        if stale or (isinstance(previous, dict) and (
            previous.get("allowed") is not bool(allowed)
            or previous.get("optimizer_wait", False) != optimizer_wait
        )):
            coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("optimization_coordinator")
            refresh = getattr(coordinator, "_schedule_settings_reoptimization", None)
            if getattr(coordinator, "_enabled", False) and callable(refresh):
                coordinator._smart_availability_generation = getattr(coordinator, "_smart_availability_generation", 0) + 1
                refresh()


def _shared_smart_intent(hass, config_entry, vehicle_id, params, *, for_planning=False) -> Optional[bool]:
    """Read live ownership intent, or ignore an optimizer no-allocation for planning."""
    from .shared_loadpoint import binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile
    selected = resolve_active_shared_profile(hass, config_entry)
    binding = binding_for_entry(config_entry)
    if (not selected or binding is None or selected != params.get('active_logical_vehicle_id')
            or vehicle_id != canonical_shared_loadpoint_id(config_entry, selected)):
        return None
    selector = hass.states.get(binding.connected_vehicle_entity)
    changed = getattr(selector, 'last_changed', None)
    record = _smart_schedule_effective_authorizations.get(config_entry.entry_id, {}).get(selected.upper())
    if not changed or not isinstance(record, dict) or record.get('selection_changed') != changed:
        return None
    try:
        age = time.monotonic() - float(record['recorded_at'])
    except (KeyError, TypeError, ValueError):
        return None
    if not -1 <= age <= _SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS:
        return None
    if record.get('idle_free_grid_wait'):
        # A live free-grid policy can be valid without an executable takeover.
        # Keep deadline planning separate; only the live ownership veto yields.
        return None if for_planning else False
    if for_planning and record.get('optimizer_wait') is True:
        return None
    if (not for_planning and record.get('allowed') is True
            and (params.get('owner_mode') or params.get('dynamic_mode')) == 'solar_surplus'):
        incumbent = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) or {}
        if (incumbent.get('active') and not incumbent.get('pending_stop')
                and incumbent.get('active_profile_id') == selected
                and (incumbent.get('params') or {}).get('owner_mode') == 'solar_surplus'
                and (incumbent.get('current_amps') or 0) > 0):
            from .ev_ownership import get_ev_ownership

            lease = get_ev_ownership(hass, config_entry, vehicle_id)[1] or {}
            if (lease.get('owner') == 'powersync' and lease.get('owner_mode') == 'solar_surplus'
                    and lease.get('active_profile_id') == selected
                    and lease.get('session_id') and lease['session_id'] == incumbent.get('session_id')):
                # Intent is not a takeover. The incoming Smart path must prove
                # its grant and transport before releasing the incumbent, even
                # during bounded discovery. Solar's own safety checks still apply.
                return None
    return record.get('allowed') if type(record.get('allowed')) is bool else None


def _shared_smart_has_inactive_intent(hass, config_entry, vehicle_id, params) -> bool:
    return _shared_smart_intent(hass, config_entry, vehicle_id, params) is False


def _smart_schedule_has_fresh_free_grid_authorization(
    config_entry: ConfigEntry,
    vehicle_id: str,
    hass: Optional[HomeAssistant] = None,
    params: Optional[dict] = None,
) -> bool:
    """Return whether this exact selected vehicle has fresh authorization."""
    normalized_vin = str(vehicle_id or "").upper()
    selector_changed = None
    if not _is_explicit_tesla_vin(normalized_vin):
        from .shared_loadpoint import binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile
        if hass is None:
            return False
        selected = resolve_active_shared_profile(hass, config_entry)
        profile = (params or {}).get("active_logical_vehicle_id") or (params or {}).get("logical_vehicle_id")
        if not selected or selected != profile or vehicle_id != canonical_shared_loadpoint_id(config_entry, selected):
            return False
        binding = binding_for_entry(config_entry)
        selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
        selector_changed = getattr(selector, "last_changed", None)
        if selector_changed is None:
            return False
        normalized_vin = selected.upper()
    record = _smart_schedule_effective_authorizations.get(
        config_entry.entry_id, {}
    ).get(normalized_vin)
    if not isinstance(record, dict):
        return False
    if selector_changed is not None and record.get("selection_changed") != selector_changed:
        return False
    try:
        age = time.monotonic() - float(record["recorded_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return bool(
        record.get("allowed")
        and record.get("source") == "grid_free"
        and -1 <= age <= _SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS
    )


def reset_phase_load_management_runtime(
    hass: HomeAssistant,
    entry_id: str,
    *,
    enabled: bool,
) -> None:
    """Discard remembered allocations after Home Power settings change."""
    _phase_load_management_targets.pop(entry_id, None)
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if isinstance(entry_data, dict):
        entry_data["phase_load_management_status"] = {
            "enabled": enabled,
            "available": None,
            "reason": "awaiting_control_cycle" if enabled else "disabled",
        }

# Internal charger type for HA-native charger integrations that expose their
# own service domains rather than the generic switch/number model.
HA_NATIVE_CHARGER_TYPES = {
    "ha_native",
    "native",
    "ev_charger",
    "wallbox",
    "easee",
    "zaptec_native",
}


def _is_ha_native_charger_type(charger_type: Any) -> bool:
    """Return whether params refer to a HA-native charger integration."""
    return str(charger_type or "").lower() in HA_NATIVE_CHARGER_TYPES


def _ha_native_charger_entity(params: Dict[str, Any]) -> str:
    """Return the HA entity id used by a HA-native charger adapter."""
    return str(
        params.get("charger_entity_id")
        or params.get("entity_id")
        or params.get("charger_switch_entity")
        or ""
    ).strip()


def _ha_native_charger_domain(params: Dict[str, Any], entity_id: str) -> str:
    """Return the HA service domain for a native charger entity."""
    configured_domain = str(params.get("charger_domain") or "").strip()
    if configured_domain:
        return configured_domain
    if "." in entity_id:
        return entity_id.split(".", 1)[0]
    charger_type = str(params.get("charger_type") or "").strip()
    if charger_type in HA_NATIVE_CHARGER_TYPES and charger_type not in ("ha_native", "native", "zaptec_native"):
        return charger_type
    if charger_type == "zaptec_native":
        return "zaptec"
    return "homeassistant"


def _ha_native_charger_amps_entity(hass: HomeAssistant, params: Dict[str, Any], entity_id: str) -> str:
    """Find a number entity that controls HA-native charger amps."""
    explicit_entity = str(params.get("charger_amps_entity") or "").strip()
    if explicit_entity:
        return explicit_entity

    candidates: list[str] = []
    if entity_id:
        candidates.append(
            entity_id.replace("switch.", "number.").replace("_charger", "_charging_amps")
        )
        candidates.extend(
            entity_id.replace("switch.", "number.") + suffix
            for suffix in ("_amps", "_charging_amps", "_current", "_charging_current")
        )

    for number_entity in candidates:
        if hass.states.get(number_entity):
            return number_entity
    return ""


async def _set_ha_native_charging_amps(
    hass: HomeAssistant,
    params: Dict[str, Any],
    amps: int,
) -> bool:
    """Set charging current for HA-native charger integrations."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id and domain != "zaptec":
        _LOGGER.error("HA-native charger set amps: no charger entity configured")
        return False

    try:
        if domain == "wallbox":
            await hass.services.async_call(
                "wallbox",
                "set_charging_current",
                {"entity_id": entity_id, "charging_current": amps},
                blocking=True,
            )
            _LOGGER.debug("Set Wallbox charging amps to %dA", amps)
            return True

        if domain == "easee":
            await hass.services.async_call(
                "easee",
                "set_charger_dynamic_limit",
                {"entity_id": entity_id, "current": amps},
                blocking=True,
            )
            _LOGGER.debug("Set Easee charging amps to %dA", amps)
            return True

        if domain == "zaptec":
            installation_id = str(
                params.get("zaptec_installation_id")
                or params.get("zaptec_installation_id_cloud")
                or ""
            ).strip()
            if installation_id:
                await hass.services.async_call(
                    "zaptec",
                    "limit_current",
                    {"device_id": installation_id, "available_current": amps},
                    blocking=True,
                )
                _LOGGER.debug("Set HA Zaptec charging amps to %dA", amps)
                return True

        if domain == "ocpp":
            await hass.services.async_call(
                "ocpp",
                "set_charge_rate",
                {"entity_id": entity_id, "limit_amps": amps},
                blocking=True,
            )
            _LOGGER.debug("Set native OCPP charging amps to %dA", amps)
            return True

        amps_entity = _ha_native_charger_amps_entity(hass, params, entity_id)
        if amps_entity:
            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": amps_entity, "value": amps},
                blocking=True,
            )
            _LOGGER.debug("Set HA-native charger amps via %s to %dA", amps_entity, amps)
            return True
    except Exception as err:
        _LOGGER.error("Failed to set HA-native charger amps: %s", err)
        return False

    _LOGGER.debug("No HA-native charger amp control found for %s", entity_id or domain)
    return False


async def _start_ha_native_charger(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> bool:
    """Start charging through a HA-native charger integration."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id:
        _LOGGER.error("HA-native charger start: no charger entity configured")
        return False

    try:
        if domain == "switch":
            service_domain = "switch"
            service = "turn_on"
        elif domain in ("ev_charger", "ocpp", "wallbox", "easee", "zaptec"):
            service_domain = domain
            service = "resume_charging" if domain == "zaptec" else "start_charging"
        else:
            service_domain = "homeassistant"
            service = "turn_on"

        await hass.services.async_call(
            service_domain,
            service,
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info("Started HA-native charger via %s.%s for %s", service_domain, service, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("HA-native charger start failed: %s", err)
        return False


async def _stop_ha_native_charger(
    hass: HomeAssistant,
    params: Dict[str, Any],
) -> bool:
    """Stop charging through a HA-native charger integration."""
    entity_id = _ha_native_charger_entity(params)
    domain = _ha_native_charger_domain(params, entity_id)

    if not entity_id:
        _LOGGER.error("HA-native charger stop: no charger entity configured")
        return False

    try:
        if domain == "switch":
            service_domain = "switch"
            service = "turn_off"
        elif domain in ("ev_charger", "ocpp", "wallbox", "easee", "zaptec"):
            service_domain = domain
            service = "stop_charging"
        else:
            service_domain = "homeassistant"
            service = "turn_off"

        await hass.services.async_call(
            service_domain,
            service,
            {"entity_id": entity_id},
            blocking=True,
        )
        _LOGGER.info("Stopped HA-native charger via %s.%s for %s", service_domain, service, entity_id)
        return True
    except Exception as err:
        _LOGGER.error("HA-native charger stop failed: %s", err)
        return False


async def _manual_session_target_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> int:
    """Resolve the fixed rate a manual session should hold.

    An explicit request wins.  Otherwise adopt the rate the charger is already
    delivering — a manual start on an already-charging car, and a session
    restored after a restart, must not be silently sped up to the configured
    maximum.  Only a genuinely idle charger falls back to that maximum.
    """
    requested_amps = _coerce_positive_int(
        params.get("phase_requested_amps")
        or params.get("fixed_charge_amps")
        or params.get("amps")
        or params.get("charging_amps")
    )
    if requested_amps is not None:
        return requested_amps

    observed_amps = await _observed_owned_charge_amps(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    observed_int = _coerce_positive_int(observed_amps)
    if observed_int is not None:
        return min(observed_int, _effective_max_charge_amps(dict(params), hass))

    resolved_amps, _amps_source = _resolve_dynamic_max_charge_amps(
        hass,
        config_entry,
        dict(params),
    )
    return resolved_amps


async def record_manual_ev_charging_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    reason: str = "Manual charging",
) -> None:
    """Record a user-started EV session so automation modes do not fight it."""
    from ..const import DOMAIN

    entry_id = config_entry.entry_id
    resolved_vehicle_id = vehicle_id or DEFAULT_VEHICLE_ID

    # If another PowerSync mode owned this loadpoint, release its timers and
    # session bookkeeping without sending another physical stop command.
    await clear_tracked_ev_charging_session(
        hass,
        config_entry,
        resolved_vehicle_id,
        reason="manual override",
    )

    full_params = {
        "dynamic_mode": "manual",
        "owner_mode": "manual",
        "vehicle_id": resolved_vehicle_id,
        "vehicle_vin": None if resolved_vehicle_id == DEFAULT_VEHICLE_ID else resolved_vehicle_id,
        **(params or {}),
    }

    # Manual sessions run through the same dynamic controller as every other
    # mode.  Without one the session never re-evaluates its rate: it holds
    # whatever current the charger was left on, and under phase management it
    # spends headroom the shared allocator can never reclaim.  The rate stays
    # the one the user asked for -- fixed_charge_amps short-circuits the
    # battery-target balancing -- but every tick re-applies it through the
    # command wrapper, which is where the phase clamp lives.
    requested_amps = await _manual_session_target_amps(
        hass,
        config_entry,
        resolved_vehicle_id,
        full_params,
    )
    # dynamic_mode stays "manual": _dynamic_ev_update routes everything except
    # solar_surplus through the battery-target logic, and fixed_charge_amps
    # short-circuits that to "hold this rate".  Rewriting the mode would only
    # lose the session's identity in status payloads.
    full_params.update(
        {
            "owner_mode": "manual",
            "fixed_charge_amps": requested_amps,
            "requested_fixed_charge_amps": requested_amps,
            "phase_requested_amps": requested_amps,
            "phase_load_management_required": True,
        }
    )
    # This function adopts a session that is already charging -- a takeover, or
    # a restore after restart.  Reconciling the charger immediately is only
    # warranted when there is a budget to enforce; otherwise the adoption stays
    # silent, which is the documented contract (see
    # test_manual_session_replaces_existing_owner_without_physical_stop).
    reconcile_now = _phase_load_management_applies(
        hass,
        config_entry,
        full_params,
    )

    if entry_id not in _dynamic_ev_state:
        _dynamic_ev_state[entry_id] = {}

    session_id = None
    try:
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if session_manager:
            logical_vehicle_id = (
                full_params.get("active_logical_vehicle_id")
                or full_params.get("logical_vehicle_id")
                or resolved_vehicle_id
            )
            shared_soc = (
                _logical_session_soc_provenance(hass, config_entry, logical_vehicle_id)
                if full_params.get("shared_loadpoint_binding")
                else {}
            )
            session = await session_manager.start_session(
                vehicle_id=logical_vehicle_id,
                logical_vehicle_id=logical_vehicle_id,
                loadpoint_id=resolved_vehicle_id,
                mode="manual",
                **shared_soc,
            )
            session_id = session.id
    except Exception as e:
        _LOGGER.debug("Manual EV: could not start session tracking: %s", e)

    # The fixed-rate branch of _dynamic_ev_update only commands when the target
    # differs from current_amps.  When a clamp is due, seed 0 so the first pass
    # actually re-applies the rate through the phase wrapper; otherwise seed the
    # rate the charger is already on so the controller holds it silently.
    _dynamic_ev_state[entry_id][resolved_vehicle_id] = {
        "active": True,
        "active_profile_id": full_params.get("active_logical_vehicle_id"),
        "params": full_params,
        "current_amps": 0 if reconcile_now else requested_amps,
        "target_amps": requested_amps,
        "cancel_timer": None,
        "priority": 0,
        "paused": False,
        "paused_reason": None,
        "charging_started": True,
        "entity_max_rechecked": True,
        "allocated_surplus_kw": 0,
        "reason": reason,
        "vehicle_name": full_params.get("vehicle_name"),
        "session_id": session_id,
    }
    from .ev_ownership import claim_ev_ownership
    _dynamic_ev_state[entry_id][resolved_vehicle_id]["ownership"] = claim_ev_ownership(
        hass,
        config_entry,
        resolved_vehicle_id,
        owner_mode="manual",
        session_id=session_id,
        reason=reason,
        command="start",
        extra={
            "active_profile_id": full_params.get("active_logical_vehicle_id"),
            "charger_type": full_params.get("charger_type", "tesla"),
            "source_mode": full_params.get("source_mode"),
            "duration_minutes": full_params.get("duration_minutes"),
            "expires_at": full_params.get("expires_at"),
            "quick_control": full_params.get("quick_control"),
        },
    )

    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]

    async def periodic_update(_now) -> None:
        await _dynamic_ev_update(
            hass,
            config_entry,
            entry_id,
            resolved_vehicle_id,
        )

    _dynamic_ev_state[entry_id][resolved_vehicle_id]["cancel_timer"] = (
        async_track_time_interval(
            hass,
            periodic_update,
            timedelta(seconds=30),
        )
    )
    if reconcile_now:
        await _dynamic_ev_update(
            hass,
            config_entry,
            entry_id,
            resolved_vehicle_id,
        )

    _LOGGER.info("Manual EV charging session recorded for %s", resolved_vehicle_id)


async def clear_tracked_ev_charging_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: Optional[str] = None,
    reason: str = "manual stop",
) -> None:
    """Clear PowerSync EV ownership without sending a physical stop command."""
    await _action_stop_ev_charging_dynamic(
        hass,
        config_entry,
        {
            "vehicle_id": vehicle_id or DEFAULT_VEHICLE_ID,
            "stop_charging": False,
            "manual_stop": True,
            "stop_reason": reason,
        },
    )


async def _start_manual_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> bool:
    """Start a manual session through the shared dynamic controller."""
    loadpoint_id = _ev_action_loadpoint_id(params)
    if params.get("charger_type", "tesla") == "tesla" and loadpoint_id == DEFAULT_VEHICLE_ID:
        # Resolve an anonymous Tesla manual start before ownership bookkeeping
        # or the physical command path.  Ambiguous/default starts fail closed
        # and never create a default lease/session.
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Manual EV start blocked because the Tesla default loadpoint "
                "is not uniquely resolved"
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }
        loadpoint_id = resolved_vehicle_id

    # Manual starts take the same dynamic path as every other mode.  That path
    # already serializes on _start_dynamic_lock, claims ownership, and clamps
    # the initial command, so a manual start is gated by the shared phase
    # budget before the charger is energized rather than after.
    requested_amps = await _manual_session_target_amps(
        hass,
        config_entry,
        loadpoint_id,
        params,
    )
    return await _action_start_ev_charging_dynamic(
        hass,
        config_entry,
        {
            **params,
            "vehicle_id": loadpoint_id,
            "vehicle_vin": (
                None if loadpoint_id == DEFAULT_VEHICLE_ID else loadpoint_id
            ),
            "dynamic_mode": "battery_target",
            "owner_mode": "manual",
            "fixed_charge_amps": requested_amps,
            "start_amps": requested_amps,
            "phase_requested_amps": requested_amps,
            "phase_load_management_required": True,
            "reason": params.get("reason", "Manual automation start"),
        },
        context,
    )


async def stop_solar_surplus_ev_charging(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    *,
    reason: str = "Solar surplus disabled",
) -> bool:
    """Stop only Solar Surplus sessions and release any orphaned leases."""
    from .ev_ownership import (
        get_ev_ownerships,
        owner_family,
        release_ev_ownership,
    )

    entry_id = config_entry.entry_id
    all_stopped = True
    async with _start_dynamic_lock:
        vehicles = _dynamic_ev_state.get(entry_id, {})
        solar_vehicle_ids = [
            vehicle_id
            for vehicle_id, state in list(vehicles.items())
            if state.get("active")
            and owner_family(
                (state.get("params") or {}).get("owner_mode")
                or (state.get("params") or {}).get("dynamic_mode")
            )
            == "solar_surplus"
        ]
        for vehicle_id in solar_vehicle_ids:
            state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
            state_params = (state or {}).get("params") or {}
            if (
                not state
                or owner_family(
                    state_params.get("owner_mode")
                    or state_params.get("dynamic_mode")
                )
                != "solar_surplus"
            ):
                continue
            stopped = await _stop_dynamic_under_transition_lock(
                hass,
                config_entry,
                {
                    "vehicle_id": vehicle_id,
                    "stop_charging": True,
                    "stop_reason": reason,
                },
            )
            all_stopped = bool(stopped) and all_stopped

        # A prior interrupted teardown can leave a lease after its runtime
        # session has disappeared. Clear only Solar Surplus leases; a manual
        # takeover that won the transition lock must remain untouched.
        from .shared_loadpoint import binding_for_entry

        for vehicle_id, lease in list(
            get_ev_ownerships(hass, config_entry).items()
        ):
            if owner_family(lease.get("owner_mode")) == "solar_surplus":
                if (
                    binding_for_entry(config_entry) is not None
                    and vehicle_id in ("generic_ev", "sigenergy_charger")
                ):
                    # A missing controller is not physical stop evidence.
                    all_stopped = False
                    continue
                release_ev_ownership(
                    hass,
                    config_entry,
                    vehicle_id,
                    reason=reason,
                    command="release",
                )

    return all_stopped


def _parallel_battery_reserve_kw(
    live_status: dict,
    config: dict,
    method: str,
    battery_charge_kw: float,
    *,
    site_data: dict | None = None,
    learn_battery_acceptance: bool = False,
) -> float:
    """Return the extra battery charge reserve to withhold from EV surplus."""
    max_charge_kw = get_parallel_charge_rate_kw(config)
    if max_charge_kw <= 0:
        return 0.0

    battery_soc = live_status.get("battery_soc")
    try:
        battery_soc = float(battery_soc) if battery_soc is not None else None
    except (TypeError, ValueError):
        battery_soc = None

    if battery_soc is not None and (not math.isfinite(battery_soc) or not 0 <= battery_soc <= 100):
        battery_soc = None
    key = "_solar_parallel_battery_acceptance"
    learned = site_data.get(key) if site_data is not None else None
    if learned is not None and (battery_soc is None or battery_soc < learned["soc"] - 1.0):
        if learn_battery_acceptance and site_data is not None:
            site_data.pop(key, None)
        learned = None
    if battery_soc is not None and battery_soc >= _BATTERY_FULL_RESERVE_BYPASS_SOC:
        return 0.0

    min_soc = get_solar_surplus_min_battery_soc(config)
    battery_below_min = battery_soc is not None and battery_soc < min_soc
    battery_currently_charging = battery_charge_kw > 0.05
    if not battery_below_min and not battery_currently_charging:
        return 0.0
    if battery_soc is not None and not battery_below_min:
        grid_w = live_status.get("grid_power")
        if (isinstance(grid_w, (int, float)) and not isinstance(grid_w, bool)
                and math.isfinite(grid_w) and grid_w <= -200):
            # The battery is already charging while PV is being exported.
            learned = {"kw": battery_charge_kw, "soc": battery_soc}
        elif learned is not None:
            # Carry the cap when the EV absorbs the export; let it rise
            # immediately when the battery accepts more power.
            learned = {
                "kw": max(learned["kw"], battery_charge_kw),
                "soc": max(learned["soc"], battery_soc),
            }
        if learned is not None:
            if learn_battery_acceptance and site_data is not None:
                site_data[key] = learned
            max_charge_kw = min(max_charge_kw, learned["kw"])

    if method == "direct":
        return max(0.0, max_charge_kw - battery_charge_kw)
    return max_charge_kw


def _curtailed_full_battery_active_ev(
    live_status: dict,
    current_ev_power_kw: float,
) -> bool:
    """Return true when zero-export curtailment is hiding active EV headroom."""
    battery_soc = live_status.get("battery_soc")
    try:
        battery_soc = float(battery_soc) if battery_soc is not None else None
    except (TypeError, ValueError):
        battery_soc = None

    return (
        bool(live_status.get("is_curtailed"))
        and battery_soc is not None
        and battery_soc >= _BATTERY_FULL_RESERVE_BYPASS_SOC
        and current_ev_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
    )


def _curtailed_full_battery_idle_ev_probe_kw(
    live_status: dict,
    current_ev_power_kw: float,
    config: dict,
    hass: Optional[HomeAssistant] = None,
) -> float:
    """Return a minimum-amp probe when curtailment hides idle EV headroom."""
    if current_ev_power_kw > _ACTIVE_EV_POWER_EPSILON_KW:
        return 0.0
    if not bool(live_status.get("is_curtailed")):
        return 0.0

    battery_soc = live_status.get("battery_soc")
    try:
        battery_soc = float(battery_soc) if battery_soc is not None else None
    except (TypeError, ValueError):
        battery_soc = None
    if battery_soc is None or not math.isfinite(battery_soc) or battery_soc < _BATTERY_FULL_RESERVE_BYPASS_SOC:
        return 0.0

    # A probe must not turn missing telemetry or battery-supported load into
    # apparent solar. These values are admission evidence, not display defaults.
    readings = [live_status.get(key) for key in ("solar_power", "grid_power", "battery_power")]
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in readings):
        return 0.0
    solar_kw, grid_kw, battery_kw = (value / 1000 for value in readings)
    if solar_kw <= 0.05:
        return 0.0
    if battery_kw > 0.05:
        return 0.0
    grid_import_tolerance_kw = config.get("grid_import_tolerance_kw", 0.1)
    if grid_kw > grid_import_tolerance_kw:
        return 0.0

    min_amps = _effective_min_charge_amps(config, hass)
    voltage = config.get("voltage", 240)
    phases = config.get("phases", 1)
    return max(0.0, (min_amps * voltage * phases) / 1000)


def _site_sample_predates_ev_rate_change(live_status: dict, state: dict) -> bool:
    """Whether this site's measurement cannot include the latest EV rate command."""
    changed_at = state.get("_ev_rate_changed_at")
    measured_at = live_status.get("site_measured_at") or live_status.get("site_observed_at")
    return (isinstance(changed_at, datetime) and changed_at.tzinfo is not None
            and isinstance(measured_at, datetime) and measured_at.tzinfo is not None
            and measured_at < changed_at + timedelta(seconds=15))


def _ev_power_drift_since_site_sample_kw(live_status: dict) -> float:
    """Return how far the EV draw has moved since the site aggregate was measured.

    Positive means the car is drawing more now than the cached site telemetry
    accounted for. Zero when the coordinator publishes single-vintage telemetry
    or the reading is unusable, so brands without the split are unaffected.
    """
    sampled_w = live_status.get("ev_power_at_site_sample")
    observed_w = live_status.get("ev_power")
    if sampled_w is None or observed_w is None:
        return 0.0
    try:
        return (float(observed_w) - float(sampled_w)) / 1000
    except (TypeError, ValueError):
        return 0.0


def _solar_parallel_start_available(*, allow_parallel, battery_soc, min_soc,
                                    battery_charge_kw, battery_discharge_kw,
                                    grid_power_kw, grid_import_tolerance_kw,
                                    raw_surplus_kw):
    """Shared strict below-floor admission used by Solar and passive evaluation."""
    return bool(allow_parallel and battery_soc < min_soc
                and battery_charge_kw > 0.05 and battery_discharge_kw <= 0.05
                and grid_power_kw <= grid_import_tolerance_kw and raw_surplus_kw > 0)


def _calculate_solar_surplus(
    live_status: dict,
    current_ev_power_kw: float,
    config: dict,
    hass: Optional[HomeAssistant] = None,
    *,
    site_data: dict | None = None,
    learn_battery_acceptance: bool = False,
) -> float:
    """
    Calculate available solar surplus for EV charging.

    Two methods are supported:
    - direct: surplus = solar - load - battery_charge - buffer
    - grid_based (AmpPilot style): surplus = -grid + current_ev + battery_charge
    Reserve the configured battery rate, limited above the floor by proven
    export during battery charging. Read-only callers can use, but not teach,
    the site's learned acceptance.

    Args:
        live_status: Dict with solar_power, grid_power, battery_power, load_power (all in W)
        current_ev_power_kw: Current EV charging power in kW (sum of all EVs currently charging)
        config: Dict with surplus_calculation method and household_buffer_kw

    Returns:
        Available surplus in kW (always >= 0)
    """
    # Convert from W to kW
    solar_kw = (live_status.get("solar_power") or 0) / 1000
    grid_kw = (live_status.get("grid_power") or 0) / 1000  # Positive = import, Negative = export
    battery_kw = (live_status.get("battery_power") or 0) / 1000  # Positive = discharge, Negative = charge
    buffer_kw = get_household_buffer_kw(config)
    if _curtailed_full_battery_active_ev(live_status, current_ev_power_kw):
        buffer_kw = 0.0

    method = config.get("surplus_calculation", "grid_based")

    # The direct method cannot distinguish household consumption from solar
    # without Home Load.  Fail closed instead of treating unavailable as a
    # measured zero and potentially starting or increasing EV charging.
    if method != "grid_based" and live_status.get("load_power") is None:
        _LOGGER.debug(
            "Surplus calc (direct): Home Load unavailable, no safe surplus"
        )
        return 0.0

    load_kw = (live_status.get("load_power") or 0) / 1000
    battery_charge_kw = max(0.0, -battery_kw)
    battery_reserve_kw = _parallel_battery_reserve_kw(
        live_status, config, method, battery_charge_kw,
        site_data=site_data, learn_battery_acceptance=learn_battery_acceptance,
    )

    if method == "grid_based":
        # AmpPilot style: what's being exported + EV power + battery charge
        # If grid_kw is negative (exporting), -grid_kw is positive (available surplus)
        # Add back current EV power (since we want to know what's available if EV wasn't charging)
        # Add battery charging power (we can redirect it to EV instead)
        battery_discharge_kw = max(0, battery_kw)  # Positive = discharging
        # The grid term and the EV term have to describe the same instant: the
        # formula adds the EV draw back precisely because the meter already
        # netted it off. Tesla's cloud aggregate is cached ~60s while the wall
        # connector reading updates every poll, so every watt the car ramped up
        # since the aggregate was measured was added to a grid reading that
        # never saw it - surplus tracked the car's own draw one-for-one and
        # drove the amps up until the aggregate refreshed and collapsed them.
        # Discount that drift when the coordinator reports both. Discord #284.
        ev_term_kw = current_ev_power_kw
        ev_drift_kw = _ev_power_drift_since_site_sample_kw(live_status)
        if ev_drift_kw:
            ev_term_kw = max(0.0, current_ev_power_kw - ev_drift_kw)
        # Subtract battery discharge: grid export from battery isn't solar surplus
        surplus = -grid_kw + ev_term_kw + battery_charge_kw - battery_discharge_kw
        available_kw = max(0, surplus - buffer_kw - battery_reserve_kw)
        _LOGGER.debug(
            f"Surplus calc (grid_based): grid={grid_kw:.2f}kW, ev={ev_term_kw:.2f}kW "
            f"(observed={current_ev_power_kw:.2f}kW, drift={ev_drift_kw:.2f}kW), "
            f"bat_charge={battery_charge_kw:.2f}kW, bat_discharge={battery_discharge_kw:.2f}kW → "
            f"raw={surplus:.2f}kW, buffer={buffer_kw:.2f}kW, "
            f"battery_reserve={battery_reserve_kw:.2f}kW, available={available_kw:.2f}kW"
        )
    else:  # direct method
        # Direct calculation: what solar is producing minus what's being used
        # IMPORTANT: If load sensor includes EV power (e.g., mobile connector), we need to
        # subtract it to get the "real" household load, then calculate true surplus
        real_household_load_kw = (
            load_kw
            if live_status.get("home_load_basis") == "excludes_ev"
            else load_kw - current_ev_power_kw
        )
        surplus = solar_kw - real_household_load_kw - battery_charge_kw
        available_kw = max(0, surplus - buffer_kw - battery_reserve_kw)
        _LOGGER.debug(
            f"Surplus calc (direct): solar={solar_kw:.2f}kW, load={load_kw:.2f}kW (real={real_household_load_kw:.2f}kW), "
            f"bat_charge={battery_charge_kw:.2f}kW → raw={surplus:.2f}kW, "
            f"buffer={buffer_kw:.2f}kW, battery_reserve={battery_reserve_kw:.2f}kW, "
            f"available={available_kw:.2f}kW"
        )

    # Speculative discovery belongs to the bounded controller path. Never
    # replace measured surplus with a charger's minimum electrical load.
    return available_kw


def _is_ev_charging_from_solar(live_status: dict, ev_power_kw: float) -> bool | None:
    """Classify history only when the site meters support the source."""
    def measured_w(key: str) -> float | None:
        value = live_status.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        return value

    if not math.isfinite(ev_power_kw) or ev_power_kw <= 0:
        return None
    ev_w = ev_power_kw * 1000
    grid_w = measured_w("grid_power")
    if grid_w is None:
        return None
    if grid_w >= ev_w * 0.2:
        return False
    solar_w = measured_w("solar_power")
    battery_w = measured_w("battery_power")
    if solar_w is not None and battery_w is not None and solar_w >= ev_w * 0.8 and battery_w < ev_w * 0.2:
        return True
    return None


def _get_current_ev_prices(hass, entry_id: str) -> tuple:
    """Get current import/export prices with multi-source fallback.

    Returns:
        (import_price_cents, export_price_cents) tuple with defaults of (30.0, 8.0)
    """
    from .ev_pricing import get_current_ev_prices

    return get_current_ev_prices(hass, entry_id)


def _get_current_ev_export_price(hass, entry_id: str) -> float | None:
    """Get an authoritative live export value without synthetic fallbacks."""
    from .ev_pricing import get_current_export_price

    return get_current_export_price(hass, entry_id)


def get_price_recommendation(
    import_price_cents: float,
    export_price_cents: float,
    surplus_kw: float,
    battery_soc: float,
    min_battery_soc: float = DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    prefer_export_threshold_cents: float = 15.0,
) -> dict:
    """
    Get a charging recommendation based on current prices and surplus.

    Logic:
    - If surplus > 0 and battery SoC >= min: recommend charge (free solar)
    - If export price > threshold and surplus > 0: recommend export (sell high)
    - If import price < export price (negative spread): recommend charge (arbitrage)
    - If import price very low (< 5c): recommend charge (cheap grid)
    - Otherwise: recommend wait

    Args:
        import_price_cents: Current import price in cents/kWh
        export_price_cents: Current export price (feed-in tariff) in cents/kWh
        surplus_kw: Current solar surplus in kW
        battery_soc: Current battery SoC (0-100)
        min_battery_soc: Home battery must be at least this % before EV charging (default 80)
        prefer_export_threshold_cents: Export price above which to prefer selling (default 15c)

    Returns:
        Dictionary with recommendation, reason, and prices
    """
    recommendation = "wait"
    reason = "No clear advantage to charge now"

    # Exporting valuable solar can be cheaper than consuming it in the EV.
    if surplus_kw > 0 and export_price_cents > prefer_export_threshold_cents:
        recommendation = "export"
        reason = f"High export rate ({export_price_cents:.1f}c/kWh) - sell to grid instead"
    elif surplus_kw >= 1.0 and battery_soc >= min_battery_soc:
        recommendation = "charge"
        reason = f"Solar surplus available ({surplus_kw:.1f}kW)"
    elif surplus_kw >= 1.0 and battery_soc < min_battery_soc:
        recommendation = "wait"
        reason = f"Solar surplus available but battery only at {battery_soc:.0f}% (need {min_battery_soc}%)"
    # Check for arbitrage opportunity (import < export is rare but possible)
    elif import_price_cents < export_price_cents:
        recommendation = "charge"
        reason = f"Arbitrage: import ({import_price_cents:.1f}c) cheaper than export ({export_price_cents:.1f}c)"
    # Check for very cheap grid power (off-peak)
    elif import_price_cents < 10:
        recommendation = "charge"
        reason = f"Very cheap grid power ({import_price_cents:.1f}c/kWh) - good time to charge"
    # Check for cheap-ish grid power
    elif import_price_cents < 20:
        recommendation = "charge"
        reason = f"Reasonable grid price ({import_price_cents:.1f}c/kWh)"
    # High import price - wait for cheaper
    elif import_price_cents > 35:
        recommendation = "wait"
        reason = f"High grid price ({import_price_cents:.1f}c/kWh) - wait for cheaper rates"
    else:
        recommendation = "wait"
        reason = f"Grid at {import_price_cents:.1f}c/kWh - consider waiting for solar or off-peak"

    return {
        "import_price_cents": round(import_price_cents, 2),
        "export_price_cents": round(export_price_cents, 2),
        "surplus_kw": round(surplus_kw, 2),
        "recommendation": recommendation,
        "reason": reason,
    }


def _distribute_surplus(entry_id: str, vehicle_id: str, total_surplus_kw: float, strategy: str) -> float:
    """
    Distribute available surplus between multiple vehicles based on strategy.

    Args:
        entry_id: Config entry ID
        vehicle_id: The vehicle requesting its allocation
        total_surplus_kw: Total available surplus in kW
        strategy: Distribution strategy (even, priority_first, priority_only)

    Returns:
        Allocated surplus for this vehicle in kW
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    active_vehicles = [
        (vid, v) for vid, v in vehicles.items()
        if v.get("active") and not v.get("paused")
    ]

    if len(active_vehicles) <= 1:
        _LOGGER.debug(f"Distribute surplus: single vehicle {vehicle_id[:8]}... gets all {total_surplus_kw:.2f}kW")
        return total_surplus_kw

    # Get current vehicle info
    my_vehicle = vehicles.get(vehicle_id, {})
    my_priority = my_vehicle.get("priority", 1)
    my_params = my_vehicle.get("params", {})

    vehicle_names = [(vid[:8], v.get("priority", 1)) for vid, v in active_vehicles]
    _LOGGER.debug(f"Distribute surplus: {len(active_vehicles)} vehicles active: {vehicle_names}, strategy={strategy}")

    allocated = 0.0

    if strategy == "even":
        # Split evenly between all active vehicles
        allocated = total_surplus_kw / len(active_vehicles)

    elif strategy == "priority_first":
        # Highest priority (lowest number) gets first allocation up to max
        # Sort by priority (1 = highest priority)
        sorted_vehicles = sorted(active_vehicles, key=lambda x: x[1].get("priority", 1))

        if my_priority == 1:
            # Primary vehicle gets first allocation up to max
            max_kw = (my_params.get("max_charge_amps", 32) * my_params.get("voltage", 240)) / 1000
            allocated = min(total_surplus_kw, max_kw)
        else:
            # Secondary vehicles get the remainder
            remaining = total_surplus_kw
            for vid, v in sorted_vehicles:
                if v.get("priority", 1) < my_priority:
                    v_params = v.get("params", {})
                    v_max_kw = (v_params.get("max_charge_amps", 32) * v_params.get("voltage", 240)) / 1000
                    remaining = max(0, remaining - min(remaining, v_max_kw))
            allocated = remaining

    elif strategy == "priority_only":
        # Only the highest priority vehicle gets surplus
        if my_priority == 1:
            allocated = total_surplus_kw
        else:
            allocated = 0

    else:
        allocated = total_surplus_kw

    _LOGGER.debug(
        f"Distribute surplus: {vehicle_id[:8]}... (priority={my_priority}) "
        f"gets {allocated:.2f}kW of {total_surplus_kw:.2f}kW ({strategy})"
    )
    return allocated


def _dynamic_ev_vehicle_vin(vehicle_id: str, params: Dict[str, Any]) -> Optional[str]:
    """Return the specific vehicle identifier used by plug-status checks."""
    return (
        params.get("vehicle_vin")
        or params.get("vehicle_id")
        or (vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None)
    )


# Number of CONSECUTIVE "not plugged in" reads required before tearing down an
# active NON-BLE dynamic session. ``is_ev_plugged_in`` returns False both for a
# genuine unplug AND for a transient loss of telemetry (cloud integration
# momentarily down, empty entity registry, OCPP "no connector shows present").
# Clearing on a single False would falsely stop an actively-charging car and
# drop its lease on any brief telemetry blip — worse than the lease leak we are
# fixing. Requiring 2 consecutive reads makes a one-cycle blip harmless while a
# genuinely unplugged car still clears ~one cycle (~30-60s) later.
#
# BLE sessions are exempt: their plug status is a direct local ESPHome read
# (``binary_sensor.{prefix}_status`` + charge-cable sensor), not a cloud/
# registry lookup, so it was already trusted for single-cycle clearing before
# OB-18 generalized this helper. Keeping BLE on clear-on-first-read preserves
# that established behavior.
_DYNAMIC_UNPLUG_DEBOUNCE_CYCLES = 2


async def _clear_ble_dynamic_session_if_unplugged(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
    expected_state: Optional[Dict[str, Any]] = None,
) -> bool:
    """Clear a stale dynamic session when the vehicle is definitively unplugged.

    Despite the name (kept to avoid touching every call site), this checks
    plug state for ALL providers via ``is_ev_plugged_in`` — not just BLE.
    ``is_ev_plugged_in`` itself dispatches to the right provider (Sigenergy,
    Zaptec, OCPP, generic charger, Fleet/Teslemetry, or Tesla BLE) and already
    treats an asleep/unavailable vehicle as "assume plugged in" rather than
    unplugged, so this is safe to call unconditionally from both the
    battery-target and solar-surplus dynamic loops. Without this, only BLE
    vehicles ever had their mid-session unplug detected — Fleet/Teslemetry/
    OCPP/generic loadpoints kept a stale ev_ownership lease (blocking the
    other vehicle's cross-family start) and kept issuing amp commands against
    an unplugged car.

    Non-BLE teardown is debounced: the session is only cleared after
    ``_DYNAMIC_UNPLUG_DEBOUNCE_CYCLES`` CONSECUTIVE unplugged reads, tracked on
    ``state["consecutive_unplugged"]`` in the dynamic-session dict. A single
    unplugged read (which may just be a momentary cloud-telemetry gap) keeps the
    session; a plugged read resets the counter. BLE sessions (local plug read)
    keep the original clear-on-first-read behavior. Returns True only on the
    cycle that actually clears the session.
    """
    vehicle_vin = _dynamic_ev_vehicle_vin(vehicle_id, params)
    is_ble = bool(vehicle_vin) and str(vehicle_vin).startswith("ble_")

    try:
        from .ev_charging_planner import is_ev_plugged_in

        plugged_in = await is_ev_plugged_in(hass, config_entry, vehicle_vin=vehicle_vin)
    except Exception as err:
        _LOGGER.debug("Dynamic EV: could not verify plug state for %s: %s", vehicle_id, err)
        return False

    state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
    if expected_state is not None and state is not expected_state:
        _LOGGER.debug(
            "Dynamic EV: session changed during plug-state check for %s; "
            "discarding stale result",
            vehicle_id,
        )
        return False

    continued = bool(not plugged_in and state is not None and _running_charger_confirms_availability(
        hass, config_entry, vehicle_id, params, state, plug_unreadable=True,
    ))
    if plugged_in or continued:
        # Fresh draw on this exact lease disproves a missing plug read, not
        # an explicit disconnect. Do not let it accumulate unplug debounce.
        if isinstance(state, dict) and state.get("consecutive_unplugged"):
            state["consecutive_unplugged"] = 0
        return False

    # Not plugged in — for non-BLE providers this could be a genuine unplug OR a
    # transient cloud-telemetry gap, so debounce over consecutive reads. BLE
    # reads locally and clears on the first unplugged read (original behavior).
    if not is_ble:
        consecutive = 0
        if isinstance(state, dict):
            consecutive = int(state.get("consecutive_unplugged", 0) or 0) + 1
            state["consecutive_unplugged"] = consecutive

        if consecutive < _DYNAMIC_UNPLUG_DEBOUNCE_CYCLES:
            _LOGGER.debug(
                "⚡ Dynamic EV: %s read as not plugged in (%d/%d) — keeping "
                "session in case plug telemetry is momentarily unavailable",
                vehicle_id,
                consecutive,
                _DYNAMIC_UNPLUG_DEBOUNCE_CYCLES,
            )
            return False

    _LOGGER.info(
        "⚡ Dynamic EV: clearing stale session for %s because vehicle is not "
        "plugged in",
        vehicle_id,
    )
    from .ev_ownership import owner_family
    price_level_evac = (
        params.get("charger_type") == "sigenergy"
        and params.get("sigenergy_charger_type", "evac") == "evac"
        and owner_family(params.get("owner_mode")) == "price_level"
    )
    stop_params = {
        **(params if price_level_evac else {}),
        "vehicle_id": vehicle_id,
        "stop_charging": False,
        "stop_reason": "vehicle unplugged",
        "_expected_state": state,
        "_confirm_price_evac_unplug": price_level_evac,
    }
    await _action_stop_ev_charging_dynamic(hass, config_entry, stop_params)
    return True


async def _solar_surplus_switch_to_next_vehicle(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    completed_vehicle_id: str,
    current_params: Dict[str, Any],
) -> None:
    """
    When a vehicle finishes charging in solar surplus mode, stop its session
    and try to start surplus charging on the next available vehicle.
    """
    from .ev_charging_planner import discover_all_tesla_vehicles, is_ev_plugged_in

    completed_name = _get_vehicle_name_from_vin(hass, completed_vehicle_id) or completed_vehicle_id[:8]

    # Stop the completed vehicle's dynamic session (don't send stop command — it's already done)
    await _action_stop_ev_charging_dynamic(
        hass, config_entry,
        {
            "vehicle_id": completed_vehicle_id,
            "stop_charging": False,
            "stop_reason": f"charge complete",
        }
    )

    # Send notification about completion
    try:
        await _send_expo_push(
            hass, "EV Charging",
            f"{completed_name} charge complete — checking other vehicles",
            notification_type="ev_charge_completed",
        )
    except Exception:
        pass

    # Discover all Tesla vehicles and find one that's plugged in and not complete
    try:
        all_vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as e:
        _LOGGER.warning(f"Solar surplus: Could not discover vehicles for fallback: {e}")
        return

    for vehicle in all_vehicles:
        vin = vehicle["vin"]
        name = vehicle["name"]

        # Skip the completed vehicle
        if vin == completed_vehicle_id:
            continue

        # Check if plugged in
        plugged_in = await is_ev_plugged_in(hass, config_entry, vehicle_vin=vin)
        if not plugged_in:
            _LOGGER.debug(f"Solar surplus fallback: {name} ({vin[:8]}...) not plugged in, skipping")
            continue

        # Check if charge is already complete
        if await _is_vehicle_charge_complete(hass, vin):
            _LOGGER.debug(f"Solar surplus fallback: {name} ({vin[:8]}...) already complete, skipping")
            continue

        # Found a candidate — start surplus charging with same params but new VIN
        _LOGGER.info(
            f"⚡ Solar surplus EV: Switching from {completed_name} to {name} ({vin[:8]}...)"
        )
        new_params = dict(current_params)
        new_params["vehicle_vin"] = vin
        new_params["vehicle_name"] = name

        try:
            await _action_start_ev_charging_dynamic(hass, config_entry, new_params, context=None)
            await _send_expo_push(
                hass, "EV Charging",
                f"Solar surplus switching to {name}",
                notification_type="ev_vehicle_switched",
            )
        except Exception as e:
            _LOGGER.error(f"Solar surplus fallback: Failed to start {name}: {e}")
        return

    _LOGGER.info(f"⚡ Solar surplus EV: No other vehicles available for charging")



async def _observe_shared_loadpoint_for_direct_lease(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    physical_vehicle_id: str,
    params: Mapping[str, Any],
):
    """Return a fresh physical observation for a direct idle-lease handoff."""
    from .external_session_reconciler import (
        evac_observation_from_state,
        generic_observation_from_hass,
    )

    charger_type = str(params.get("charger_type") or "").strip().lower()
    if charger_type == "generic":
        return generic_observation_from_hass(
            hass, binding_id=physical_vehicle_id, params=dict(params)
        )
    if charger_type != "sigenergy":
        return None
    config = _sigenergy_charger_config(config_entry, dict(params))
    if not config.get("host"):
        return evac_observation_from_state(binding_id=physical_vehicle_id, state=None)
    controller = _new_sigenergy_charger(config)
    try:
        state = await controller.read_state()
    except Exception:
        state = None
    finally:
        await controller.disconnect()
    return evac_observation_from_state(binding_id=physical_vehicle_id, state=state)


async def _resolve_shared_loadpoint_direct_command(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: Any,
    params: Mapping[str, Any],
    *,
    allow_shared_handoff_stop: bool = False,
    allow_external_session_stop: bool = False,
    acquire_shared_lease: bool = False,
    require_live_shared_profile_soc: bool = False,
    require_start_feedback: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """Authorise direct Generic/EVAC writes through the logical profile gate."""
    charger_type = str(params.get("charger_type") or "tesla").strip().lower()
    if charger_type not in ("generic", "sigenergy"):
        return str(vehicle_id), dict(params)
    if config_entry is None:
        _LOGGER.error("Shared loadpoint command blocked: no config entry")
        return None

    from .shared_loadpoint import (
        canonical_shared_loadpoint_id,
        resolve_shared_loadpoint_command,
    )

    # Only the private end-of-cycle resolver may stop a selected externally
    # owned loadpoint. It still resolves the current selector and canonical
    # binding, so a physical pseudo-ID or a stale profile cannot bypass this.
    if allow_external_session_stop and (
        params.get("_external_session_stop_authorization")
        is _EXTERNAL_SESSION_STOP_AUTHORIZATION
    ):
        from .ev_ownership import get_ev_ownership

        requested_profile_id = (
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
            or vehicle_id
        )
        resolved_params = resolve_shared_loadpoint_command(
            hass, config_entry, requested_profile_id, params
        )
        if resolved_params is None:
            return None
        if not resolved_params.get("shared_loadpoint_binding"):
            return str(vehicle_id), resolved_params
        physical_vehicle_id = str(resolved_params["vehicle_id"])
        _lease_id, lease = get_ev_ownership(hass, config_entry, physical_vehicle_id)
        if not isinstance(lease, dict) or lease.get("owner") != "external":
            return None
        return physical_vehicle_id, resolved_params

    # During an active A -> B handoff the selector already names B, but the
    # fenced outgoing A controller alone may issue its physical stop. The
    # private identity capability prevents API payloads from forging this
    # exception, and the outgoing logical profile must still own this exact
    # canonical physical lease.
    if (
        allow_shared_handoff_stop
        and params.get("_shared_handoff_stop_authorization")
        is _SHARED_HANDOFF_STOP_AUTHORIZATION
    ):
        from .ev_ownership import get_ev_ownership, owner_family

        outgoing_profile_id = str(
            params.get("_shared_handoff_outgoing_profile_id") or ""
        )
        requested_profile_id = str(
            params.get("active_logical_vehicle_id")
            or params.get("logical_vehicle_id")
            or vehicle_id
            or ""
        )
        physical_vehicle_id = canonical_shared_loadpoint_id(
            config_entry,
            outgoing_profile_id,
            charger_type,
        )
        _lease_id, lease = get_ev_ownership(
            hass, config_entry, physical_vehicle_id
        )
        requested_owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
        lease_owner_mode = lease.get("owner_mode") if isinstance(lease, dict) else None
        if (
            outgoing_profile_id
            and requested_profile_id == outgoing_profile_id
            and physical_vehicle_id is not None
            and isinstance(lease, dict)
            and lease.get("owner") == "powersync"
            and lease.get("active_profile_id") == outgoing_profile_id
            and (
                not requested_owner_mode
                or (
                    lease_owner_mode is not None
                    and owner_family(requested_owner_mode)
                    == owner_family(lease_owner_mode)
                )
            )
        ):
            return physical_vehicle_id, {
                **params,
                "vehicle_id": physical_vehicle_id,
                "vehicle_vin": physical_vehicle_id,
                "logical_vehicle_id": outgoing_profile_id,
                "active_logical_vehicle_id": outgoing_profile_id,
                "shared_loadpoint_binding": True,
            }
        _LOGGER.info(
            "Shared handoff stop blocked: outgoing profile no longer owns the physical lease"
        )
        return None

    requested_profile_id = (
        params.get("active_logical_vehicle_id")
        or params.get("logical_vehicle_id")
        or vehicle_id
    )
    resolved_params = resolve_shared_loadpoint_command(
        hass,
        config_entry,
        requested_profile_id,
        params,
    )
    if resolved_params is None:
        _LOGGER.info(
            "Shared loadpoint command blocked: no selected shared logical EV profile"
        )
        return None
    if (require_start_feedback and _shared_generic_automatic_start(resolved_params)
            and not _generic_start_feedback_configured(resolved_params)):
        _LOGGER.warning("Shared Generic charger Start blocked: configure charger power or charging status feedback")
        return None

    if not resolved_params.get("shared_loadpoint_binding"):
        return str(vehicle_id), resolved_params

    selected_profile_id = str(
        resolved_params.get("active_logical_vehicle_id")
        or resolved_params.get("logical_vehicle_id")
        or ""
    )
    owner_mode = str(
        resolved_params.get("owner_mode") or resolved_params.get("dynamic_mode") or ""
    )
    # A fresh same-profile SoC cache remains a Smart Schedule forecast input,
    # but is never evidence that a vehicle is presently safe to command.  Read
    # the selected profile's state again at the physical action boundary.
    if require_live_shared_profile_soc and owner_mode == "smart_schedule":
        from .ev_ownership import record_ev_command
        from .shared_loadpoint import resolve_shared_profile_soc

        if resolve_shared_profile_soc(hass, config_entry, selected_profile_id) is None:
            reason = "current valid live selected profile SoC is unavailable"
            _LOGGER.info(
                "Shared Smart Schedule command blocked for %s: %s",
                selected_profile_id,
                reason,
            )
            record_ev_command(
                hass,
                config_entry,
                selected_profile_id,
                command="authorize_smart_schedule",
                success=False,
                reason=reason,
            )
            return None

    # A logical selector proves which profile is active, but direct hardware
    # commands must also respect the single physical lease. Starts and current
    # writes acquire that canonical lease synchronously, so a selector change
    # cannot let a second lease-free profile write before the first command
    # reaches hardware.
    if resolved_params.get("shared_loadpoint_binding"):
        physical_vehicle_id = str(resolved_params["vehicle_id"])
        selected_profile_id = str(
            resolved_params.get("active_logical_vehicle_id")
            or resolved_params.get("logical_vehicle_id")
            or ""
        )
        requested_owner_mode = (
            resolved_params.get("owner_mode")
            or resolved_params.get("dynamic_mode")
        )
        if acquire_shared_lease:
            from .ev_ownership import (
                acquire_shared_loadpoint_ownership,
                get_ev_ownership,
                transfer_idle_shared_loadpoint_ownership,
            )

            _lease_id, existing_lease = get_ev_ownership(
                hass, config_entry, physical_vehicle_id
            )
            if (
                isinstance(existing_lease, dict)
                and existing_lease.get("owner") == "powersync"
                and str(existing_lease.get("active_profile_id") or "") != selected_profile_id
            ):
                observation = await _observe_shared_loadpoint_for_direct_lease(
                    hass, config_entry, physical_vehicle_id, resolved_params
                )
                # The selector and stop generation may change during readback.
                fresh = resolve_shared_loadpoint_command(
                    hass, config_entry, selected_profile_id, resolved_params
                )
                if (fresh is None or fresh.get("vehicle_id") != physical_vehicle_id
                        or is_shared_stop_fenced(hass, config_entry, physical_vehicle_id)):
                    return None
                transfer_idle_shared_loadpoint_ownership(
                    hass,
                    config_entry,
                    physical_vehicle_id,
                    active_profile_id=selected_profile_id,
                    observation=observation,
                )
            lease = acquire_shared_loadpoint_ownership(
                hass,
                config_entry,
                physical_vehicle_id,
                active_profile_id=selected_profile_id,
                owner_mode=requested_owner_mode,
            )
            if lease is None:
                _LOGGER.info(
                    "Shared loadpoint command blocked: physical lease belongs to another owner or profile"
                )
                return None
        else:
            from .ev_ownership import get_ev_ownership

            _lease_id, lease = get_ev_ownership(
                hass,
                config_entry,
                physical_vehicle_id,
            )
        if lease is not None:
            from .ev_ownership import owner_family

            lease_profile_id = str(lease.get("active_profile_id") or "")
            lease_owner_mode = lease.get("owner_mode")
            owner_matches = (
                lease.get("owner") == "powersync"
                and (
                    not requested_owner_mode
                    or (
                        lease_owner_mode is not None
                        and owner_family(requested_owner_mode)
                        == owner_family(lease_owner_mode)
                    )
                )
            )
            if (
                not lease_profile_id
                or lease_profile_id != selected_profile_id
                or not owner_matches
            ):
                _LOGGER.info(
                    "Shared loadpoint command blocked: physical lease belongs to another owner or profile"
                )
                return None
    return str(resolved_params["vehicle_id"]), resolved_params


_SHARED_PHASE_STOP_REQUIRED = object()


def _active_shared_sigen_limit(hass, params, state) -> bool:
    """Whether this is an adjustment on an established shared Sigenergy EVAC."""
    from .ev_ownership import owner_family

    if (not params.get("shared_loadpoint_binding") or not state or not state.get("active")
            or not state.get("charging_started") or state.get("paused")
            or (state.get("current_amps") or 0) <= 0
            or owner_family(params.get("owner_mode") or params.get("dynamic_mode")) == "manual"):
        return False
    if params.get("charger_type") == "sigenergy":
        return params.get("sigenergy_charger_type") == "evac"
    return (params.get("charger_type") == "generic"
            and _is_sigen_evac_current_entity(hass, params.get("charger_amps_entity") or ""))


def _has_pending_sigen_limit(state):
    return bool(state.get("_pending_generic_current_write") or state.get("_pending_native_limit_check"))


async def _set_vehicle_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    amps: int,
    params: dict,
    *,
    headroom_abort_id: str | None = None,
    expected_pause_lease: dict | None = None,
) -> bool | None:
    """Route shared runtime pauses through the transition fence before I/O."""
    # Each rate request must derive its own applied limit; a previous phase
    # cap must not be mistaken for the result of a later uncapped command.
    params.pop("_phase_load_management_applied_amps", None)
    if amps > 0 and config_entry is not None:
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
        if runtime and runtime.get("_shared_start_waiting"):
            return False  # Do not replay or adjust a submitted Start awaiting evidence.
        if (runtime and runtime.get("_policy_input_gaps")
                and (runtime.get("params") or {}).get("owner_mode") == params.get("owner_mode")):
            return False
    if (amps == 0 and config_entry is not None
            and params.get("shared_loadpoint_binding")
            and _shared_stop_dispatch.get() is None):
        io_owner = _shared_io_owner.get()
        if io_owner and io_owner[0] is asyncio.current_task():
            # A caller already holding physical I/O must never wait for transition.
            return False
        from .shared_loadpoint import canonical_shared_loadpoint_id
        from .ev_ownership import get_ev_ownership, owner_family

        profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
        physical = canonical_shared_loadpoint_id(config_entry, profile, params.get("charger_type"))
        if not physical:
            return False
        async with _start_dynamic_lock:
            state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical)
            lease_id, lease = get_ev_ownership(hass, config_entry, physical)
            if (not state or not state.get("active") or state.get("pending_stop")
                    or state.get("params") is not params or lease_id != physical or not lease
                    or (expected_pause_lease is not None and (lease is not expected_pause_lease
                        or lease.get("session_id") != state.get("session_id")))
                    or lease.get("owner") != "powersync" or lease.get("active_profile_id") != profile
                    or owner_family(lease.get("owner_mode")) != owner_family(params.get("owner_mode") or params.get("dynamic_mode"))):
                return False
            try:
                observer = hass.data.get('power_sync', {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
                if observer is not None:
                    observer.emit('ev', {'event': 'shared_pause_requested', 'trace_id': _current_decision_trace(), 'requested_amps': 0,
                                         'owner_mode': params.get('owner_mode')})
            except Exception:
                # Observation must never block a required physical stop.
                pass
            await _stop_dynamic_under_transition_lock(hass, config_entry, {
                **params, "vehicle_id": physical, "_expected_state": state,
                "_shared_runtime_pause": True,
                "_headroom_abort_id": headroom_abort_id,
                "_expected_pause_lease": expected_pause_lease,
                "stop_reason": (params.get("stop_reason")
                                or (state.get("stop_outcome") or {}).get("cause")
                                or "Charging rate set to 0 A"),
            })
            return None
    result = await _set_vehicle_amps_io(hass, config_entry, vehicle_id, amps, params)
    if result is _SHARED_PHASE_STOP_REQUIRED:
        # Both physical I/O and phase locks are released before transition lock.
        return await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params)
    return result


@_observe_command('set_amps')
@_shared_physical_io
async def _set_vehicle_amps_io(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    amps: int,
    params: dict,
) -> Any:
    """Apply the final per-phase clamp to an owned rate command."""
    caller_params = params
    confirmed_rate: list[int] = []
    # A fenced stop must use the existing lease without refreshing or
    # reacquiring it. The runtime's own params object is the capability.
    retained_stop = False
    state = None
    if config_entry is not None and params.get("charger_type") in ("generic", "sigenergy"):
        from .shared_loadpoint import canonical_shared_loadpoint_id

        profile_id = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id") or vehicle_id
        physical_id = canonical_shared_loadpoint_id(
            config_entry, profile_id, params.get("charger_type")
        ) or vehicle_id
        pending_state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical_id)
        if amps > 0 and pending_state and pending_state.get("pending_stop"):
            return False
    if amps == 0 and config_entry is not None:
        state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
        retained_stop = bool(
            state and state.get("pending_stop") and state.get("params") is params
        )
        if retained_stop:
            from .ev_ownership import get_ev_ownership

            if get_ev_ownership(hass, config_entry, vehicle_id)[1] is None:
                return False
    direct_dispatch = _direct_shared_stop_owner.get()
    handoff = bool(
        retained_stop and state is not None and direct_dispatch and direct_dispatch[0] is asyncio.current_task()
        and direct_dispatch[1] is state and direct_dispatch[2] is state.get("pending_stop")
        and direct_dispatch[3].get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION
    )
    if handoff:
        params = {**params, "_shared_handoff_stop_authorization": _SHARED_HANDOFF_STOP_AUTHORIZATION,
                  "_shared_handoff_outgoing_profile_id": direct_dispatch[3].get("_shared_handoff_outgoing_profile_id")}
    # An existing dynamic runtime already owns its lease. Do not replace that
    # lease merely to calculate a phase clamp; it is the stop's identity fence.
    reuse_runtime_lease = False
    if amps > 0 and config_entry is not None:
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
        original = runtime.get("params") if runtime else None
        # Scoped discovery copies carry the original runtime capability so
        # adding a temporary write proof never replaces the exact lease.
        if (original is not None and (original is params or original is params.get("_exact_runtime_rate_params"))
                and params.get("shared_loadpoint_binding")):
            from .ev_ownership import get_ev_ownership
            reuse_runtime_lease = get_ev_ownership(hass, config_entry, vehicle_id)[1] is not None
    resolved_command = await _resolve_shared_loadpoint_direct_command(
        hass,
        config_entry,
        vehicle_id,
        params,
        allow_shared_handoff_stop=handoff,
        acquire_shared_lease=not retained_stop and not reuse_runtime_lease,
        require_live_shared_profile_soc=amps > 0,
    )
    if resolved_command is None:
        return False
    vehicle_id, params = resolved_command
    if amps > 0 and params.get("shared_loadpoint_binding") and not _shared_callback_authorized(config_entry, vehicle_id):
        return False
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) if config_entry else None
    confirm_limit = amps > 0 and _active_shared_sigen_limit(hass, params, runtime)
    if not _phase_load_management_applies(hass, config_entry, params):
        if not confirm_limit:
            return await _set_vehicle_amps_unchecked(hass, config_entry, vehicle_id, amps, params)
        success = await _set_vehicle_amps_unchecked(
            hass, config_entry, vehicle_id, amps, params, confirmed_rate=confirmed_rate,
        )
        if success and confirmed_rate:
            caller_params["_phase_load_management_applied_amps"] = confirmed_rate[0]
        return success

    entry_id = config_entry.entry_id
    lock = _phase_load_management_locks.setdefault(entry_id, asyncio.Lock())
    async with lock:
        applied_amps = await _phase_load_managed_target_amps(
            hass,
            config_entry,
            vehicle_id,
            amps,
            params,
        )
        if amps > 0 and params.get("shared_loadpoint_binding") and not _shared_callback_authorized(config_entry, vehicle_id):
            return False
        params["_phase_load_management_applied_amps"] = applied_amps
        active_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        current_amps = int(
            (active_state or {}).get(
                "current_amps", params.get("current_charge_amps", 0)
            )
            or 0
        )
        if (amps > 0 and applied_amps <= 0 and current_amps > 0
                and params.get("shared_loadpoint_binding")
                and params.get("charger_type") in ("generic", "sigenergy")):
            return _SHARED_PHASE_STOP_REQUIRED
        if amps > 0 and applied_amps <= 0 and current_amps <= 0:
            _explain_start_refusal("phase_headroom")
            _LOGGER.info(
                "EV phase load management blocked the managed start for %s",
                vehicle_id,
            )
            return False
        success = await _set_vehicle_amps_unchecked(
            hass, config_entry, vehicle_id, applied_amps, params,
            **({"confirmed_rate": confirmed_rate} if confirm_limit else {}),
        )
        if success:
            if confirmed_rate:
                applied_amps = confirmed_rate[0]
                caller_params["_phase_load_management_applied_amps"] = applied_amps
            entry_targets = _phase_load_management_targets.setdefault(entry_id, {})
            if applied_amps > 0:
                target_params = dict(params)
                target_params.pop("_user_initiated", None)
                entry_targets[vehicle_id] = {
                    "amps": applied_amps,
                    "params": target_params,
                }
            else:
                entry_targets.pop(vehicle_id, None)
        return success


def _prioritise_switch_only_price_level(hass, config_entry, params) -> bool:
    from .ev_ownership import owner_family
    from .shared_loadpoint import binding_for_entry, shared_physical_charger_fields

    if config_entry is None or params.get("charger_type") != "generic":
        return False
    physical = (
        shared_physical_charger_fields(config_entry)
        if binding_for_entry(config_entry) is not None else params
    )
    return (
        bool(physical.get("charger_switch_entity"))
        and not physical.get("charger_amps_entity")
        and owner_family(params.get("owner_mode")) == "price_level"
        and not params.get("no_grid_import", False)
        and config_entry.options.get(
            CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
            config_entry.data.get(CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV),
        ) is True
        and not _phase_load_management_enabled(hass, config_entry)
    )


async def _switch_only_price_level_start_fits(hass, config_entry, vehicle_id, params) -> bool:
    """Budget an additional full switch load, without credit for charger telemetry."""
    limit_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
    site = await _get_initial_smart_schedule_live_status(hass, config_entry)
    grid_w = (site or {}).get("grid_power")
    voltage = _coerce_positive_float(params.get("voltage", 240))
    if (
        isinstance(grid_w, bool)
        or not isinstance(grid_w, (int, float))
        or not math.isfinite(grid_w)
        or voltage is None
    ):
        _LOGGER.info("Price Level: waiting for valid site import and charger voltage before switch-on")
        return False
    full_w = _effective_max_charge_amps(params, hass) * voltage * _get_phases_from_config(hass, config_entry, params)
    headroom_w = (limit_kw if limit_kw is not None else 12.5) * 1000 - grid_w
    planned_kw = _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id, params)
    if full_w > headroom_w + 1e-6 or (planned_kw is not None and full_w > planned_kw * 1000 + 1e-6):
        _LOGGER.info(
            "Price Level: holding switch off (full rate %.0f W, site headroom %.0f W, EV plan %s kW)",
            full_w, headroom_w, planned_kw,
        )
        return False
    return True


async def _set_vehicle_amps_unchecked(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    vehicle_id: str,
    amps: int,
    params: dict,
    *,
    confirmed_rate: list[int] | None = None,
) -> bool:
    """
    Set charging amps for any charger type (Tesla, OCPP, generic HA entities, Zaptec).

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_id: Vehicle identifier (VIN for Tesla, charger ID for OCPP)
        amps: Target charging amperage (0 = stop charging)
        params: Charger parameters including charger_type

    Returns:
        True if successful
    """
    direct_dispatch = _direct_shared_stop_owner.get()
    state = (_dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
             if config_entry is not None else None)
    handoff = bool(amps == 0 and state and direct_dispatch
                   and direct_dispatch[0] is asyncio.current_task()
                   and direct_dispatch[1] is state
                   and direct_dispatch[2] is state.get("pending_stop")
                   and direct_dispatch[2] is not None
                   and params.get("_shared_handoff_stop_authorization") is _SHARED_HANDOFF_STOP_AUTHORIZATION)
    resolved_command = await _resolve_shared_loadpoint_direct_command(
        hass,
        config_entry,
        vehicle_id,
        params,
        allow_shared_handoff_stop=handoff,
        require_live_shared_profile_soc=amps > 0,
    )
    if resolved_command is None:
        return False
    vehicle_id, params = resolved_command
    if amps > 0 and params.get("shared_loadpoint_binding") and not _shared_callback_authorized(config_entry, vehicle_id):
        return False
    if amps > 0 and not params.get("_price_preserve_ready", lambda: True)():
        return False
    if not _reserve_automated_shared_loadpoint_sequence(hass, config_entry, params):
        return False
    charger_type = params.get("charger_type", "tesla")
    rate_stop_reason = ((state or {}).get("stop_outcome") or {}).get("cause") or "Charging rate set to 0 A"

    if charger_type == "tesla":
        owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
        if owner_mode:
            from .ev_ownership import owner_family

            if owner_family(owner_mode) != "manual":
                away_location = await _tesla_vehicle_away_location(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                if away_location:
                    _LOGGER.info(
                        "Automated Tesla rate update blocked for %s because the vehicle "
                        "is away (%s)",
                        vehicle_id,
                        away_location,
                    )
                    return False
        if amps == 0:
            return await _action_stop_ev_charging(hass, config_entry, {"vehicle_vin": vehicle_id})
        command_params = {
            **params,
            "amps": amps,
            "vehicle_vin": vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None,
            "max_charge_amps": params.get("max_charge_amps"),
            "allow_stale_entity_max_override": params.get(
                "allow_stale_entity_max_override",
                False,
            ),
        }
        success = await _action_set_ev_charging_amps(
            hass,
            config_entry,
            command_params,
        )
        params["max_charge_amps"] = command_params.get("max_charge_amps")
        fallback_key = "_tesla_entity_range_fallback_amps"
        if fallback_key in command_params:
            params[fallback_key] = command_params[fallback_key]
        else:
            params.pop(fallback_key, None)
        return success

    elif charger_type == "ocpp":
        ocpp_charger_id = params.get("ocpp_charger_id")
        if not ocpp_charger_id:
            _LOGGER.error("OCPP charger ID not configured")
            return False
        if amps == 0:
            return await _stop_ocpp_charging(hass, ocpp_charger_id)
        # Set amps then ensure charger is on (idempotent)
        amps_ok = True
        if params.get("_ocpp_current_limit_unsupported"):
            _LOGGER.debug(
                "OCPP charger %s: blocking managed start to %sA after previous current-limit rejection",
                ocpp_charger_id,
                amps,
            )
            return False
        else:
            amps_ok = await _set_ocpp_charging_amps(hass, ocpp_charger_id, amps)
            if not amps_ok:
                params["_ocpp_current_limit_unsupported"] = True
                _LOGGER.warning(
                    "OCPP charger %s: current limit update to %sA failed; refusing managed start",
                    ocpp_charger_id,
                    amps,
                )
                return False
        if _has_pre_charge_wake(params):
            ready, block_reason = _ocpp_charger_ready_for_wake(hass, str(ocpp_charger_id))
            if not ready:
                _LOGGER.warning("OCPP charger wake/start blocked: %s", block_reason)
                return False
            if not await _run_pre_charge_wake_sequence(hass, params, "ocpp"):
                return False
        start_ok = await _start_ocpp_charging(hass, ocpp_charger_id)
        if not amps_ok:
            _LOGGER.debug(
                "OCPP charger %s start command %s even though current limit update failed",
                ocpp_charger_id, "succeeded" if start_ok else "failed",
            )
        return start_ok

    elif charger_type == "zaptec":
        if amps == 0:
            return await _stop_zaptec_charging(hass, config_entry)
        return await _start_zaptec_charging(hass, config_entry, amps, params)

    elif charger_type == "sigenergy":
        if config_entry is None:
            _LOGGER.error("Sigenergy charger control requires a config entry")
            return False
        params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
        if amps == 0:
            if not _shared_stop_dispatch.get() and params.get("sigenergy_charger_type") == "evac":
                _log_ev_stop_request("sigenergy", params, hass=hass, entry=config_entry, rate_reason=rate_stop_reason)
            return await _stop_sigenergy_charger(hass, config_entry, params)
        config = _sigenergy_charger_config(config_entry, params)
        if config["charger_type"] == "evdc":
            if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
                return False
            if params.get("_sigenergy_start_after_rate_limit"):
                return await _start_sigenergy_charger(hass, config_entry, params)
            return True
        shared_guard = _shared_positive_write_guard(hass, config_entry, params, amps=amps)
        if state is not None and _active_shared_sigen_limit(hass, params, state):
            if not config["host"] or not shared_guard():
                return False
            from .shared_loadpoint import shared_physical_charger_fields

            binding = shared_physical_charger_fields(config_entry)

            def authorize_limit():
                return shared_guard() and shared_physical_charger_fields(config_entry) == binding

            controller = _new_sigenergy_charger(config)
            controller._shared_write_authorized = authorize_limit
            pending_key = "_pending_native_limit_check"
            try:
                verified = None
                if state.get(pending_key) == binding:
                    reported = await controller.read_evac_charging_amps()
                    if reported is None or not authorize_limit():
                        return False
                    if reported == amps:
                        verified = amps
                if verified is None:
                    state[pending_key] = binding
                    verified = await controller.set_verified_evac_charging_amps(amps)
            finally:
                await controller.disconnect()
            if verified is None or not authorize_limit():
                return False
            state.pop(pending_key, None)
            if confirmed_rate is not None:
                confirmed_rate.append(verified)
            return True
        if params.get("_solar_reduction_only"):
            return False  # An active rate reduction must never fall through to Start.
        if not await _set_sigenergy_charger_amps(hass, config_entry, params, amps):
            return False
        if not shared_guard():
            return False
        return await _start_sigenergy_charger(hass, config_entry, params)

    elif _is_ha_native_charger_type(charger_type):
        if amps == 0:
            return await _stop_ha_native_charger(hass, params)

        amps_ok = await _set_ha_native_charging_amps(hass, params, amps)
        if not amps_ok and params.get("_enforce_smart_paid_rate"):
            return False
        if not await _run_pre_charge_wake_sequence(hass, params, str(charger_type)):
            return False
        start_ok = await _start_ha_native_charger(hass, params)
        if not amps_ok:
            _LOGGER.debug(
                "HA-native charger start command %s even though current limit update failed",
                "succeeded" if start_ok else "failed",
            )
        return start_ok

    elif charger_type == "generic":
        priority_switch = amps > 0 and _prioritise_switch_only_price_level(hass, config_entry, params)
        shared_lease = None
        shared_guard = _shared_positive_write_guard(hass, config_entry, params, amps=amps)
        from .ev_ownership import get_ev_ownership
        if config_entry is not None and params.get("shared_loadpoint_binding"):
            shared_lease = get_ev_ownership(hass, config_entry, vehicle_id)[1]
        # Use HA service calls to switch and number entities
        # Supports two modes:
        #   1) Switch + optional amps: switch on/off to start/stop, amps to set rate
        #   2) Amps-only (no switch): set amps to 0 to pause, >0 to charge
        #      (e.g. Evnex pauses at <=5A — the min_charge_amps floor handles this)
        switch_entity = str(params.get("charger_switch_entity") or "").strip()
        switch_domain = _generic_charger_switch_domain(switch_entity)
        amps_entity = params.get("charger_amps_entity")
        applied_amps = amps
        manual_failure = params.get("_manual_command_failure")
        boost_pilot = params.get("_generic_evac_boost_pilot") if amps > 0 else None
        boost_stop_identity = None
        start_runtime = (_dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
                         if config_entry is not None else None)
        automatic = amps > 0 and _shared_generic_automatic_start(params)
        automatic_start = automatic and not (
            start_runtime and start_runtime.get("active") and start_runtime.get("charging_started")
            and not start_runtime.get("paused") and (start_runtime.get("current_amps") or 0) > 0
            and (not switch_entity or getattr(hass.states.get(switch_entity), "state", None) == "on")
            and not _generic_switch_needs_reset(hass, switch_entity)
        )
        if params.get("_solar_reduction_only") and (
            not automatic or automatic_start or not amps_entity
        ):
            return False
        if automatic_start and not _generic_start_feedback_configured(params):
            _LOGGER.warning("Shared Generic charger Start blocked: configure charger power or charging status feedback")
            return False
        automatic_start_identity = _generic_start_lease_identity(shared_lease) if automatic else None
        confirmation_started_at = (
            datetime.now(dt_timezone.utc)
            if amps > 0 and (automatic_start or params.get("require_physical_start_confirmation"))
            else None
        )
        start_dispatched = False
        start_receipt = None

        if not switch_entity and not amps_entity:
            _LOGGER.error(
                "Generic charger control requires a switch or amps entity"
            )
            _record_manual_generic_failure(manual_failure, "control_validation")
            return False

        if switch_entity and switch_domain is None:
            _record_manual_generic_failure(manual_failure, "switch_validation", switch_entity)
            return False

        async def compensate_guarded_start():
            if automatic_start and not boost_pilot:
                if not start_dispatched:
                    return False
                return await _stop_unconfirmed_shared_generic_start(
                    hass, config_entry, vehicle_id, params, shared_lease, automatic_start_identity, start_runtime,
                )
            if (("_opportunity_generation" not in params and "_price_preserve_ready" not in params
                    and not boost_pilot)
                    or _dynamic_start_lock_task.get() is not asyncio.current_task()
                    or shared_lease is None):
                return False
            if boost_pilot:
                from .shared_loadpoint import shared_physical_charger_fields

                if (boost_stop_identity is None
                        or shared_physical_charger_fields(config_entry).get("charger_switch_entity") != switch_entity):
                    return False
            elif not _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params):
                return False
            cleanup_params = dict(params)
            cleanup_params.pop("require_physical_start_confirmation", None)
            cleanup_params["_expected_shared_stop_lease"] = shared_lease
            cleanup_params["_expected_shared_stop_identity"] = boost_stop_identity if boost_pilot else {
                key: shared_lease.get(key) for key in (
                    "owner", "owner_mode", "session_id", "active_profile_id",
                    "started_at", "resolver_stop_lease_token")}
            if boost_pilot and boost_stop_identity is not None:
                cleanup_params["_shared_handoff_stop_authorization"] = _SHARED_HANDOFF_STOP_AUTHORIZATION
                cleanup_params["_shared_handoff_outgoing_profile_id"] = boost_stop_identity["active_profile_id"]
            await _action_stop_ev_charging_locked_impl(hass, config_entry, cleanup_params)
            return True

        try:
            if amps == 0:
                # Stop/pause charging; no await between authority check and dispatch.
                if params.get("shared_loadpoint_binding") and not _shared_generic_stop_authorized(
                    hass, config_entry, vehicle_id, params
                ):
                    return False
                if not _shared_stop_dispatch.get():
                    _log_ev_stop_request("generic", params, hass=hass, entry=config_entry, rate_reason=rate_stop_reason)
                if switch_domain:
                    _mark_shared_stop_dispatch()
                    await hass.services.async_call(
                        switch_domain, "turn_off",
                        {"entity_id": switch_entity},
                        blocking=True
                    )
                elif amps_entity and not await _set_generic_charger_amps_entity(
                    hass, amps_entity, 0, manual_failure
                ):
                    return False
            else:
                # Set amps and ensure charger is on
                ready, block_reason = _generic_charger_ready_for_start(hass, params)
                if not ready:
                    _LOGGER.warning("Generic charger set amps blocked: %s", block_reason)
                    _record_manual_generic_failure(
                        manual_failure, "readiness", params.get("charger_status_entity")
                    )
                    return False
                if (not params.get("_solar_reduction_only")
                        and not await _run_pre_charge_wake_sequence(hass, params, "generic")):
                    _record_manual_generic_failure(
                        manual_failure, "pre_charge_wake", params.get("pre_charge_wake_entity")
                    )
                    return False
                if shared_lease is not None:
                    validated = await _resolve_shared_loadpoint_direct_command(
                        hass, config_entry, vehicle_id, params,
                        require_live_shared_profile_soc=True,
                    )
                    if (validated is None or not shared_guard()
                            or is_shared_stop_fenced(hass, config_entry, vehicle_id)
                            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not shared_lease):
                        return False
                elif params.get("shared_loadpoint_binding"):
                    return False
                local_guarded = "_price_preserve_ready" in params or "_unmodeled_solar_write_ready" in params
                if local_guarded and not shared_guard():
                    return False
                if confirmation_started_at is not None:
                    confirmation_started_at = datetime.now(dt_timezone.utc)
                if amps_entity:
                    normalized_amps = _normalize_generic_charger_amps(
                        hass,
                        amps_entity,
                        amps,
                    )
                    power_request_limited = "_unmodeled_solar_write_ready" in params
                    if config_entry is not None and params.get('shared_loadpoint_binding'):
                        charger_entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
                        power_request_limited = power_request_limited or bool(
                            _shared_economic_request_for(charger_entry_data, config_entry, params)
                            or _nonpositive_shared_price_requires_grant(charger_entry_data, params)
                        )
                    if (normalized_amps is None or (boost_pilot and normalized_amps != amps)
                            or (power_request_limited and normalized_amps > amps)):
                        return False
                    applied_amps = normalized_amps
                    if (automatic and not automatic_start and start_runtime is not None and shared_lease is not None
                            and _is_sigen_evac_current_entity(hass, amps_entity)):
                        from .shared_loadpoint import binding_for_entry

                        def selector_stamp():
                            binding = binding_for_entry(config_entry)
                            selected = hass.states.get(binding.connected_vehicle_entity) if binding else None
                            return (binding, getattr(selected, "last_changed", None))

                        selector_identity = selector_stamp()
                        pause_generation = start_runtime.get("_shared_pause_generation", 0)
                        session_id = start_runtime.get("session_id")

                        def current_write_authorized():
                            return (
                                _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is start_runtime
                                and start_runtime.get("_shared_pause_generation", 0) == pause_generation
                                and start_runtime.get("session_id") == session_id
                                and selector_stamp() == selector_identity
                                and get_ev_ownership(hass, config_entry, vehicle_id)[1] is shared_lease
                                and _generic_start_lease_identity(shared_lease) == automatic_start_identity
                                and shared_guard()
                                and _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params)
                            )

                        identity = (
                            id(shared_lease), session_id, pause_generation, selector_identity,
                            tuple(automatic_start_identity.items()),
                        )
                        if not await _set_active_sigen_generic_limit(
                            hass, start_runtime, amps_entity, applied_amps, current_write_authorized, identity,
                        ):
                            return False
                        if confirmed_rate is not None:
                            confirmed_rate.append(applied_amps)
                        return True
                    # A dispatched initial rate belongs to the Start transaction.
                    if automatic_start and not shared_guard():
                        return False

                    def mark_initial_current_dispatch():
                        nonlocal start_dispatched, confirmation_started_at, start_receipt
                        start_dispatched = True
                        if not switch_entity:  # Here the current write itself is Start.
                            confirmation_started_at = datetime.now(dt_timezone.utc)
                            from .shared_start_receipt import record_dispatch
                            start_receipt = record_dispatch(hass, config_entry, vehicle_id, params, start_runtime)

                    try:
                        dispatch_kw = {"on_dispatch": mark_initial_current_dispatch} if automatic_start else {}
                        rate_set = await _set_generic_charger_amps_entity(
                            hass, amps_entity, applied_amps, manual_failure, **dispatch_kw,
                        )
                    except asyncio.CancelledError:
                        if automatic_start and start_dispatched:
                            await compensate_guarded_start()
                        raise
                    if not rate_set:
                        if automatic_start and start_dispatched:
                            await compensate_guarded_start()
                        return False
                if shared_lease is not None:
                    validated = await _resolve_shared_loadpoint_direct_command(
                        hass, config_entry, vehicle_id, params,
                        require_live_shared_profile_soc=True,
                    )
                    if (validated is None or not shared_guard()
                            or is_shared_stop_fenced(hass, config_entry, vehicle_id)
                            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not shared_lease):
                        await compensate_guarded_start()
                        return False
                if ("_opportunity_generation" in params and not
                        _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params)):
                    await compensate_guarded_start()
                    return False
                diagnostic_link = False
                if switch_entity and not params.get("_solar_reduction_only"):
                    switch_kwargs = {}
                    guarded = shared_lease is not None or local_guarded
                    diagnostic_link = guarded and _opportunity_diagnostic_link(hass, config_entry)
                    if priority_switch:
                        assert config_entry is not None
                        from .shared_loadpoint import shared_physical_charger_fields

                        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
                        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
                        lease = get_ev_ownership(hass, config_entry, vehicle_id)[1]

                        async def admit_switch_start() -> bool:
                            if not await _switch_only_price_level_start_fits(hass, config_entry, vehicle_id, params):
                                return False
                            current = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
                            pending = params.get("_generic_pending_start")
                            pending_now = entry_data.get("_pending_generic_ev_starts", {}).get(vehicle_id)
                            return (
                                current is runtime
                                and (current is None or current.get("active") is True)
                                and get_ev_ownership(hass, config_entry, vehicle_id)[1] is lease
                                and _prioritise_switch_only_price_level(hass, config_entry, params)
                                and (not params.get("shared_loadpoint_binding") or
                                     shared_physical_charger_fields(config_entry).get("charger_switch_entity") == switch_entity)
                                and (pending is None or (pending_now is pending and not pending.get("cancelled")))
                            )

                        switch_kwargs["before_turn_on"] = admit_switch_start
                    if confirmation_started_at is not None or automatic or priority_switch or diagnostic_link or boost_pilot:
                        def on_start_dispatch():
                            nonlocal automatic_start, confirmation_started_at, start_dispatched, boost_stop_identity, start_receipt
                            # Even a rate update can energize a switch that went
                            # off during setup. Only post-switch reports count.
                            automatic_start |= automatic
                            if automatic_start or confirmation_started_at is not None:
                                confirmation_started_at = datetime.now(dt_timezone.utc)
                            if boost_pilot:
                                observation = _generic_evac_boost_observation(hass, config_entry, params)
                                if observation is None or shared_lease is None:
                                    raise RuntimeError("Battery Boost lost metering or lease before Start")
                                site, _ = observation
                                boost_pilot["baseline_grid_kw"] = site["grid_power"] / 1000
                                boost_stop_identity = {key: shared_lease.get(key) for key in (
                                    "owner", "owner_mode", "session_id", "active_profile_id",
                                    "started_at", "resolver_stop_lease_token")}
                                confirmation_started_at = datetime.now(dt_timezone.utc)
                            start_dispatched = True
                            from .shared_start_receipt import record_dispatch
                            start_receipt = record_dispatch(hass, config_entry, vehicle_id, params, start_runtime)
                            if diagnostic_link:
                                _record_shared_start_evidence(hass, config_entry, params, 'generic', 'shared_start_dispatched')

                        switch_kwargs["on_start_dispatch"] = on_start_dispatch
                    if guarded:
                        def authorize_write():
                            return bool(shared_guard()
                                        and (not automatic or _generic_start_feedback_configured(params))
                                        and get_ev_ownership(hass, config_entry, vehicle_id)[1] is shared_lease
                                        and _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params)
                                        and ("_opportunity_generation" not in params or
                                             _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params)))
                        switch_kwargs["authorize_write"] = authorize_write
                    try:
                        async with asyncio.timeout(_GENERIC_EVAC_BOOST_VERIFY_SECONDS if boost_pilot else None):
                            started = await _start_generic_charger_switch(hass, switch_entity, manual_failure, **switch_kwargs)
                    except TimeoutError:
                        # A service timeout does not prove the switch stayed off.
                        started = False
                    except asyncio.CancelledError:
                        if (boost_pilot or automatic_start) and start_dispatched:
                            await compensate_guarded_start()
                        raise
                    if not started:
                        if start_dispatched and diagnostic_link:
                            _record_shared_start_evidence(hass, config_entry, params, 'generic', 'shared_start_observation')
                        if start_dispatched or (not priority_switch and not boost_pilot):
                            await compensate_guarded_start()
                        return False
                if boost_pilot and not start_dispatched:
                    return False
                if confirmation_started_at is not None:
                    confirmed = False
                    try:
                        if boost_pilot:
                            confirmed, evidence = await _confirm_generic_evac_boost(
                                hass, config_entry, vehicle_id, params, boost_pilot, confirmation_started_at,
                                lambda: get_ev_ownership(hass, config_entry, vehicle_id)[1] is shared_lease
                                and _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params),
                            )
                        else:
                            confirmed, evidence = await _wait_for_generic_physical_start(
                                hass, params, confirmation_started_at,
                                start_receipt=start_receipt,
                            )
                        if confirmed and (
                            not _generic_shared_start_still_authorized(hass, config_entry, vehicle_id, params)
                            # Boost's physical settlement revalidates against a new
                            # site sample; its pre-dispatch sample guard has expired.
                            or (automatic_start and ((not boost_pilot and not shared_guard())
                                or _generic_start_lease_identity(shared_lease) != automatic_start_identity))
                            or ("_price_preserve_ready" in params and not shared_guard())
                            or ("_opportunity_generation" in params and not
                                _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params))
                        ):
                            confirmed = False
                            evidence = (
                                "fresh readback arrived after shared loadpoint "
                                "authority changed"
                            )
                    finally:
                        if start_dispatched and diagnostic_link:
                            _record_shared_start_evidence(hass, config_entry, params, 'generic',
                                                          'shared_start_observation', charging=True if confirmed else None)
                        # Cancellation during cloud settlement must compensate
                        # only while this start still owns the selected physical
                        # lease. A late acknowledgement cannot stop a handoff,
                        # external owner, or newer automated cycle.
                        if not confirmed and (boost_pilot or automatic_start):
                            await compensate_guarded_start()
                        elif not confirmed and _generic_shared_start_still_authorized(
                            hass, config_entry, vehicle_id, params
                        ):
                            cleanup_params = dict(params)
                            cleanup_params.pop("require_physical_start_confirmation", None)
                            try:
                                if not await compensate_guarded_start():
                                    await _set_vehicle_amps_unchecked(
                                        hass,
                                        config_entry,
                                        vehicle_id,
                                        0,
                                        cleanup_params,
                                    )
                            except Exception as cleanup_error:
                                _LOGGER.warning(
                                    "Generic charger start cleanup failed for %s: %s",
                                    vehicle_id,
                                    cleanup_error,
                                )
                    if not confirmed:
                        _LOGGER.warning(
                            "Generic charger start was not promoted to a session: %s",
                            evidence,
                        )
                        _record_manual_generic_failure(
                            manual_failure,
                            "start_readback",
                            params.get("charger_power_entity")
                            or params.get("charger_status_entity"),
                        )
                        return False
                elif start_dispatched and diagnostic_link:
                    _record_shared_start_evidence(hass, config_entry, params, 'generic', 'shared_start_observation')
            _LOGGER.info(
                "Set generic charger to %sA via %s",
                applied_amps,
                amps_entity or switch_entity,
            )
            return True
        except Exception as e:
            _LOGGER.error(f"Failed to set generic charger amps: {e}")
            return False

    _LOGGER.warning(f"Unknown charger type: {charger_type}")
    return False


def _effective_max_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the configured max current, capped by a generic HA entity max."""
    configured_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
    if params.get("charger_type", "tesla") != "generic" or hass is None:
        return configured_max
    _effective_min, effective_max, bounds_valid = _generic_charger_effective_integer_bounds(
        hass,
        params,
        configured_max,
    )
    if bounds_valid:
        return effective_max
    return configured_max


def _effective_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the minimum current the selected charger can actually accept."""
    configured_min = _coerce_positive_int(params.get("min_charge_amps"), 5) or 5
    charger_type = params.get("charger_type", "tesla")
    if charger_type == "tesla":
        return max(
            configured_min,
            _tesla_hardware_min_charge_amps(params, hass),
        )
    if charger_type == "ocpp":
        # OCPP AC charging follows the EVSE/J1772 6A floor. Some HACS OCPP
        # entities expose a stale or capability range below that; do not let
        # dynamic control chase invalid 0-5A targets.
        return max(configured_min, OCPP_MIN_CHARGE_AMPS)
    if charger_type == "sigenergy":
        return max(configured_min, OCPP_MIN_CHARGE_AMPS)
    if charger_type == "generic" and hass is not None:
        effective_min, _effective_max, bounds_valid = _generic_charger_effective_integer_bounds(
            hass,
            params,
        )
        if not bounds_valid:
            configured_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
            return max(configured_min, configured_max) + 1
        configured_min = effective_min
    return configured_min


def _hardware_min_charge_amps(
    params: dict,
    hass: Optional[HomeAssistant] = None,
) -> int:
    """Return the physical floor independently of the configured start floor."""
    if params.get("charger_type", "tesla") == "tesla":
        return _tesla_hardware_min_charge_amps(params, hass)
    return _effective_min_charge_amps(params, hass)


async def _set_ocpp_charging_amps(
    hass: HomeAssistant,
    charger_id: int,
    amps: int,
) -> bool:
    """Set charging amps for an OCPP charger.

    HACS OCPP 0.12+ exposes a transaction-bound session-current API alongside
    the station-wide maximum API.  Per-EV rate control must use the former
    whenever it is available; a station maximum is not connector-scoped and
    OCPP 2.x rejects its default relative profile.
    """
    from ..const import DOMAIN

    charger_id = str(charger_id)
    base_id, connector_id = _ocpp_charger_base_and_connector(charger_id)
    server_found = False
    hacs_server_found = False
    session_api_found = False

    central_systems = tuple((hass.data.get("ocpp") or {}).values())

    for central_system in central_systems:
        session_rate_api = getattr(central_system, "set_session_charge_rate_amps", None)
        if session_rate_api is not None:
            session_api_found = True
            target_connector = connector_id or 1
            session_available = getattr(central_system, "session_limit_available", None)
            if session_available is None:
                _LOGGER.warning(
                    "OCPP charger %s exposes transaction current control without "
                    "an availability check; refusing a station-wide fallback",
                    charger_id,
                )
                continue
            try:
                if not session_available(base_id, target_connector):
                    _LOGGER.debug(
                        "OCPP charger %s session current limit is unavailable for connector %s; "
                        "an active transaction is required",
                        charger_id,
                        target_connector,
                    )
                    continue
                success = await session_rate_api(
                    base_id,
                    target_connector,
                    float(amps),
                )
                if success:
                    _LOGGER.info(
                        "Set OCPP charger %s connector %s to %dA via HACS OCPP session API",
                        charger_id,
                        target_connector,
                        amps,
                    )
                    return True
            except Exception as e:
                _LOGGER.error(
                    "Failed to set OCPP session charging amps through HACS OCPP API: %s",
                    e,
                )

    if session_api_found:
        _LOGGER.warning(
            "OCPP charger %s transaction current limit was unavailable or rejected; "
            "not using the station-wide maximum API",
            charger_id,
        )
        return False

    for central_system in central_systems:
        if not hasattr(central_system, "set_max_charge_rate_amps"):
            continue
        hacs_server_found = True
        try:
            kwargs = {}
            if connector_id is not None:
                kwargs["connector_id"] = connector_id
            success = await central_system.set_max_charge_rate_amps(
                base_id,
                float(amps),
                **kwargs,
            )
            if success:
                _LOGGER.info("Set OCPP charger %s to %dA via HACS OCPP API", charger_id, amps)
                return True
        except Exception as e:
            _LOGGER.error("Failed to set OCPP charging amps through HACS OCPP API: %s", e)

    if hacs_server_found:
        _LOGGER.warning(
            "OCPP charger %s current limit rejected by HACS OCPP/charge point",
            charger_id,
        )
        return False

    try:
        # Find the OCPP charger controller in hass.data
        for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
            if isinstance(entry_data, dict) and "ocpp_server" in entry_data:
                ocpp_server = entry_data["ocpp_server"]
                if hasattr(ocpp_server, "set_charging_profile"):
                    server_found = True
                    success = await ocpp_server.set_charging_profile(charger_id, amps)
                    if success:
                        _LOGGER.info(f"Set OCPP charger {charger_id} to {amps}A")
                        return True

    except Exception as e:
        _LOGGER.error(f"Failed to set OCPP charging amps through server: {e}")

    current_entity = _find_ocpp_current_limit_entity(hass, charger_id)
    if current_entity:
        try:
            target_amps = max(OCPP_MIN_CHARGE_AMPS, int(amps))
            entity_state = hass.states.get(current_entity)
            if entity_state:
                entity_min = entity_state.attributes.get("min")
                entity_max = entity_state.attributes.get("max")
                if entity_max is not None and int(entity_max) < OCPP_MIN_CHARGE_AMPS:
                    _LOGGER.warning(
                        "OCPP charger %s current-limit entity %s reports max=%sA below the 6A EVSE minimum; treating current limiting as unsupported",
                        charger_id,
                        current_entity,
                        entity_max,
                    )
                    return False
                if entity_min is not None:
                    target_amps = max(int(entity_min), target_amps)
                if entity_max is not None:
                    target_amps = min(int(entity_max), target_amps)

            await hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": current_entity, "value": target_amps},
                blocking=True,
            )
            _LOGGER.info(
                "Set OCPP charger %s to %dA via %s",
                charger_id, target_amps, current_entity,
            )
            return True
        except Exception as e:
            _LOGGER.error("Failed to set OCPP amps via %s: %s", current_entity, e)

    if server_found:
        _LOGGER.warning(
            "OCPP charger %s current limit not updated: server command failed and no current-limit number entity was found",
            charger_id,
        )
    else:
        _LOGGER.warning(
            "OCPP charger %s current limit not updated: no OCPP server or current-limit number entity found",
            charger_id,
        )
    return False


def _parse_time_window(time_str: str) -> Optional[dt_time]:
    """Parse time string (HH:MM) to time object."""
    if not time_str:
        return None
    try:
        parts = time_str.split(":")
        return dt_time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return None


def _get_window_end_datetime(
    window_end_str: str,
    window_start_str: str,
    timezone_str: str
) -> Optional[datetime]:
    """Calculate the datetime when the time window ends.

    Handles windows that cross midnight (e.g., 22:00 - 06:00).
    Returns None if parsing fails.
    """
    from zoneinfo import ZoneInfo

    window_end = _parse_time_window(window_end_str)
    window_start = _parse_time_window(window_start_str)

    if not window_end:
        return None

    try:
        tz = ZoneInfo(timezone_str)
    except Exception:
        tz = ZoneInfo("UTC")

    now = datetime.now(tz)
    today = now.date()

    # Create end datetime for today
    end_datetime = datetime.combine(today, window_end, tzinfo=tz)

    # Handle cross-midnight windows
    if window_start and window_end < window_start:
        # Window crosses midnight (e.g., 22:00 - 06:00)
        # If we're past midnight (current time < start time), end is today
        # If we're before midnight (current time >= start time), end is tomorrow
        if now.time() >= window_start:
            # We're in the first part of the window (before midnight)
            # End is tomorrow
            from datetime import timedelta as td
            end_datetime = end_datetime + td(days=1)

    # If end time has already passed today, move to tomorrow
    if end_datetime <= now:
        from datetime import timedelta as td
        end_datetime = end_datetime + td(days=1)

    return end_datetime


def _is_inside_time_window(
    window_start_str: str,
    window_end_str: str,
    timezone_str: str
) -> bool:
    """Check if current time is inside the specified time window."""
    from zoneinfo import ZoneInfo

    window_start = _parse_time_window(window_start_str)
    window_end = _parse_time_window(window_end_str)

    if not window_start or not window_end:
        return True  # No window defined, always inside

    try:
        tz = ZoneInfo(timezone_str)
    except Exception:
        tz = ZoneInfo("UTC")

    now = datetime.now(tz).time()

    # Handle cross-midnight windows
    if window_end < window_start:
        # Window crosses midnight (e.g., 22:00 - 06:00)
        return now >= window_start or now < window_end
    else:
        # Normal window (e.g., 06:00 - 22:00)
        return window_start <= now < window_end


def _coordinator_has_normalized_ev_live_data(coordinator: Any) -> bool:
    """Return whether a battery coordinator has a usable normalized snapshot."""
    from .live_status import coordinator_snapshot_is_usable

    return coordinator_snapshot_is_usable(coordinator, dt_util.utcnow())


async def _get_tesla_live_status(hass: HomeAssistant, config_entry: ConfigEntry) -> Optional[Dict[str, Any]]:
    """Get live status from Tesla API for battery and grid power.

    Returns:
        Dict with battery_power, grid_power, solar_power, load_power, battery_soc
        - battery_power: Positive = discharging, Negative = charging
        - grid_power: Positive = importing, Negative = exporting
    """
    from ..const import DOMAIN
    from .live_status import site_live_status

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})

    live_status, _, coordinator_found = site_live_status(entry_data, dt_util.utcnow())
    if live_status is not None:
        return live_status

    # A configured but unhealthy coordinator must not be bypassed by a raw
    # provider API call.  The coordinator is the canonical site telemetry path.
    if coordinator_found:
        return None

    # Fall back to direct API call
    token_getter = entry_data.get("token_getter")
    site_id = entry_data.get("site_id")

    if not token_getter or not site_id:
        _LOGGER.debug("No Tesla token getter or site_id available")
        return None

    try:
        current_token, current_provider = token_getter()
        if not current_token:
            return None

        import aiohttp

        if current_provider == "teslemetry":
            url = f"https://api.teslemetry.com/api/energy_sites/{site_id}/live_status"
        else:
            url = f"https://fleet-api.prd.na.vn.cloud.tesla.com/api/1/energy_sites/{site_id}/live_status"

        headers = {"Authorization": f"Bearer {current_token}"}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status == 200:
                    data = await response.json()
                    site_status = data.get("response", {})
                    return {
                        "battery_soc": site_status.get("percentage_charged"),
                        "grid_power": site_status.get("grid_power"),  # Positive = importing
                        "solar_power": site_status.get("solar_power"),
                        "battery_power": site_status.get("battery_power"),  # Positive = discharging
                        "load_power": site_status.get("load_power"),
                    }
                else:
                    _LOGGER.debug(f"Failed to get live_status: {response.status}")
                    return None
    except Exception as e:
        _LOGGER.debug(f"Error getting Tesla live status: {e}")
        return None


def _coordinator_has_usable_ev_start_snapshot(
    coordinator: Any,
    *,
    freshly_refreshed: bool = False,
) -> bool:
    """Return whether cached coordinator data is safe for an initial EV write."""
    if getattr(coordinator, "last_update_success", False) is not True:
        return False

    data = getattr(coordinator, "data", None)
    if not isinstance(data, dict) or data.get("telemetry_ready") is False:
        return False
    for key in ("grid_power", "solar_power", "battery_power"):
        value = data.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            return False

    last_update = getattr(coordinator, "last_update_success_time", None)
    update_interval = getattr(coordinator, "update_interval", None)
    if last_update is None:
        return freshly_refreshed
    try:
        stale_after = max(
            update_interval * 4
            if update_interval is not None
            else timedelta(seconds=120),
            timedelta(seconds=60),
        )
        now = dt_util.utcnow()
        if (
            getattr(now, "tzinfo", None) is None
            and getattr(last_update, "tzinfo", None) is not None
        ):
            now = now.replace(tzinfo=last_update.tzinfo)
        elif (
            getattr(now, "tzinfo", None) is not None
            and getattr(last_update, "tzinfo", None) is None
        ):
            last_update = last_update.replace(tzinfo=now.tzinfo)
        return (now - last_update) <= stale_after
    except Exception:
        return False


async def _get_initial_smart_schedule_live_status(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> Optional[Dict[str, Any]]:
    """Return a fresh, complete live snapshot before the first EV command."""
    from ..const import DOMAIN
    from .live_status import coordinator_data_to_ev_live_status

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    coordinator_found = False
    for coord_key in EV_LIVE_STATUS_COORDINATOR_KEYS:
        coordinator = entry_data.get(coord_key)
        if coordinator is None:
            continue
        coordinator_found = True
        refresh = getattr(coordinator, "async_refresh", None)
        freshly_refreshed = False
        if callable(refresh):
            try:
                await refresh()
                freshly_refreshed = True
            except Exception as err:
                _LOGGER.debug(
                    "Dynamic EV: Site coordinator refresh failed before start: %s",
                    err,
                )
                return None
        if _coordinator_has_usable_ev_start_snapshot(
            coordinator,
            freshly_refreshed=freshly_refreshed,
        ):
            return coordinator_data_to_ev_live_status(coordinator.data)
        return None

    # Never route around a known unhealthy cached site coordinator. Without a
    # coordinator, the normal helper may still obtain a fresh Tesla API sample.
    if coordinator_found:
        return None
    return await _get_tesla_live_status(hass, config_entry)


def _live_status_power_kw(live_status: dict, key: str) -> float:
    """Return a live_status power value in kW."""
    try:
        return (float(live_status.get(key) or 0.0)) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def _non_ev_home_load_kw(live_status: dict, current_ev_power_kw: float) -> float:
    """Derive non-EV home load from site balance when possible."""
    ev_kw = max(0.0, current_ev_power_kw)
    balance_keys = ("solar_power", "grid_power", "battery_power")
    if all(key in live_status and live_status.get(key) is not None for key in balance_keys):
        balanced_total_kw = (
            _live_status_power_kw(live_status, "solar_power")
            + _live_status_power_kw(live_status, "grid_power")
            + _live_status_power_kw(live_status, "battery_power")
        )
        return max(0.0, balanced_total_kw - ev_kw)

    load_power_kw = _live_status_power_kw(live_status, "load_power")
    if live_status.get("home_load_basis") == "excludes_ev":
        return max(0.0, load_power_kw)
    return max(0.0, load_power_kw - ev_kw)


def _optimizer_planned_battery_charge_kw(hass, config_entry) -> Optional[float]:
    """Return the LP's planned home-battery charge power for this interval.

    ``None`` means the optimizer cannot answer (disabled, no schedule, stale
    plan); callers then fall back to the session's start-time target. A live
    plan of 0 kW is a real answer — the battery is not scheduled to charge, so
    the EV may use the whole import envelope.
    """
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        if not coordinator or not getattr(coordinator, "_enabled", True):
            return None
        get_action = getattr(coordinator, "_get_current_action", None)
        if not callable(get_action):
            return None
        action = get_action()
        if action is None:
            return None
        charge_w = float(getattr(action, "battery_charge_w", 0.0) or 0.0)
        if charge_w <= 0 and str(getattr(action, "action", "")) == "charge":
            # Older schedule rows only carry the generic command power.
            charge_w = float(getattr(action, "power_w", 0.0) or 0.0)
        if not math.isfinite(charge_w):
            return None
        return max(0.0, charge_w / 1000.0)
    except Exception as err:
        _LOGGER.debug("Could not read planned battery charge power: %s", err)
        return None


def _running_price_continuation(hass, config_entry, physical, request):
    """Identity only: can this existing runtime still use the Price budget?"""
    from .ev_ownership import get_ev_ownership
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    if data.get('_shared_opportunity_request') is not request or not physical:
        return None
    coordinator = data.get('optimization_coordinator')
    adopted = getattr(coordinator, '_adopted_shared_opportunity', None) or {}
    if not getattr(coordinator, '_enabled', False) or adopted.get('request') is not request:
        return None
    options = {**config_entry.data, **config_entry.options}
    binding = binding_for_entry(config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    selected = resolve_active_shared_profile(hass, config_entry) if binding else None
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical) or {}
    params = runtime.get('params') or {}
    stored = getattr(data.get('automation_store'), '_data', {}) or {}
    _, lease = get_ev_ownership(hass, config_entry, physical)
    if (runtime.get('active') and runtime.get('charging_started') and not runtime.get('pending_stop')
            and not runtime.get('physical_restart_required')
            and selected and selected == request.get('profile') == runtime.get('active_profile_id')
            and getattr(selector, 'last_changed', None) == request.get('selection_changed')
            and params.get('_opportunity_generation', request.get('generation')) == request.get('generation')
            and params.get('owner_mode') == request.get('mode')
            and lease and lease.get('owner') == 'powersync' and not lease.get('stop_settling')
            and lease.get('active_profile_id') == selected and lease.get('owner_mode') == request.get('mode')
            and options.get('solar_opportunistic_policy') == 'economic'
            and options.get('price_level_timing', 'charge_now') == 'charge_now'
            and request.get('price_config') == stored.get('price_level_charging', {})
            and request.get('solar_config') == stored.get('solar_surplus_config', {})
            and get_automation_import_price(data) == request.get('price_cents')
            and _shared_smart_intent(hass, config_entry, physical, params) is not True):
        return runtime
    return None


def _optimized_recovery_rate_scope(hass, config_entry, physical, state, params):
    """A live first-slot rate, or a bounded hold that cannot authorize I/O."""
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    from .shared_opportunity import opportunity_is_in_first_slot

    mode = 'price_level_recovery'
    options = {**config_entry.data, **config_entry.options}
    if (params.get('owner_mode') != mode or not params.get('shared_loadpoint_binding')
            or '_opportunity_generation' not in params or options.get('price_level_timing') != 'optimize_timing'):
        return None
    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    price = get_automation_import_price(data)
    if price is not None and price <= 0:
        return None  # Existing free/negative-price handling owns this transition.
    if price is None or _shared_smart_intent(hass, config_entry, physical, params) is True:
        return 'pause', None
    opt = data.get('optimization_coordinator')
    if not getattr(opt, '_enabled', False):
        return 'pause', None

    binding = binding_for_entry(config_entry)
    profile = resolve_active_shared_profile(hass, config_entry) if binding else None
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    selector_changed = getattr(selector, 'last_changed', None)
    if not profile or profile != params.get('active_logical_vehicle_id') or selector_changed is None:
        return 'pause', None
    scope = _running_ev_gap_scope(hass, config_entry, physical, params, state)
    store = getattr(data.get('automation_store'), '_data', {}) or {}

    def matching(request):
        return (isinstance(request, dict) and request.get('profile') == profile
                and request.get('selection_changed') == selector_changed
                and request.get('price_level_timing') == 'optimize_timing'
                and (request.get('economic_solar') is None or options.get('solar_opportunistic_policy') == 'economic')
                and request.get('price_config') == (store.get('price_level_charging') or {})
                and request.get('solar_config') == (store.get('solar_surplus_config') or {}))

    now = dt_util.now()
    adopted = getattr(opt, '_adopted_shared_opportunity', None) or {}
    current = data.get('_shared_opportunity_request') or {}
    timestamps = adopted.get('first_slot') or ()
    if (matching(current) and adopted.get('request') is current
            and current.get('price_cents') == price
            and adopted.get('schedule_updated') == getattr(getattr(opt, '_current_schedule', None), 'last_updated', None)
            and opportunity_is_in_first_slot(timestamps, now=now, decided_at=current.get('decided_at'))):
        if adopted.get('winning_mode') != mode or not (adopted.get('first_slot_kw', 0) > 0):
            state.pop('_optimized_recovery_hold', None)
            return 'pause', None
        updated = {**params, '_opportunity_generation': current['generation']}
        if _shared_opportunity_handover_adopted(hass, config_entry, physical, updated):
            if params['_opportunity_generation'] != current['generation']:
                state['params'] = updated
            if scope is not None:
                state['_optimized_recovery_hold'] = (scope, adopted)
            return 'live', adopted['first_slot_kw']

    if scope is None:
        return 'pause', None
    saved = state.get('_optimized_recovery_hold')
    if not saved or saved[0] != scope:
        return 'pause', None
    grant = saved[1]
    request = grant.get('request') or {}
    if (not matching(request) or not matching(current) or current.get('mode') != mode
            or grant.get('winning_mode') != mode or request.get('allow_grid') != current.get('allow_grid')):
        return 'pause', None
    start, end = (stamp.timestamp() for stamp in grant['first_slot'])
    # Do not extend a hold using a later forecast row or a repeated poll.
    # Never extend the approved five-minute grace on a coarser solver grid.
    slot_seconds = min(end - start, 5 * 60)
    rate = state['current_amps'] * params.get('voltage', 240) * params.get('phases', 1) / 1000
    if (start <= now.timestamp() < end + slot_seconds
            and 0 < rate <= min(grant['first_slot_kw'], current['power_kw']) + 1e-6):
        return 'hold', (grant, price)
    return 'pause', None


def _optimizer_planned_ev_charge_kw(
    hass, config_entry, vehicle_id: Optional[str] = None, params: Optional[dict] = None
) -> Optional[float]:
    """Return the EV charge power the LP planned for this interval.

    ``None`` means there is no fresh, exact-vehicle optimizer directive, so the
    EV controller keeps its own reactive rate control. ``0.0`` is an explicit
    pause for this slot, while a positive value is that vehicle's ceiling. The
    aggregate is never an execution fallback: using a fleet total for one
    loadpoint lets a single car ramp toward every charger on site.
    """
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    return slot[3] if slot else None


def _optimizer_ev_slot(hass, config_entry, vehicle_id, params):
    """Resolve one fresh, adopted interval and its exact logical vehicle."""
    try:
        from ..const import DOMAIN
        from .shared_loadpoint import (
            binding_for_entry, canonical_shared_loadpoint_id,
            resolve_active_shared_profile,
        )
        physical = canonical_shared_loadpoint_id(config_entry, "shared_ev_profile_a")
        if binding_for_entry(config_entry) is not None and vehicle_id in (
            physical, "shared_ev_profile_a", "shared_ev_profile_b"
        ):
            selected = resolve_active_shared_profile(hass, config_entry)
            if not selected:
                return None
            profile = (params or {}).get("active_logical_vehicle_id") or (params or {}).get("logical_vehicle_id")
            if vehicle_id == physical:
                if profile != selected:
                    return None
                vehicle_id = selected
            elif vehicle_id != selected:
                return None
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        if not coordinator or not getattr(coordinator, "_enabled", True):
            return None
        get_action = getattr(coordinator, "_get_current_action", None)
        if not callable(get_action):
            return None
        action = get_action()
        if action is None or not vehicle_id:
            return None

        schedule = getattr(coordinator, "_current_schedule", None)
        actions = getattr(schedule, "actions", None) or []
        schedule_updated = getattr(schedule, "last_updated", None)
        adopted_updated = getattr(
            coordinator, "_last_ev_charge_schedule_updated", None
        )
        if schedule_updated is None or adopted_updated != schedule_updated:
            return None

        interval_minutes = max(
            1,
            int(
                getattr(
                    getattr(coordinator, "_config", None),
                    "interval_minutes",
                    5,
                )
                or 5
            ),
        )
        now = dt_util.now()
        inputs_at = schedule_updated
        if ((params or {}).get("owner_mode") in ("smart_schedule", "smart_schedule_solar_surplus")
                or (params or {}).get("_smart_handover_plan_id") is not None):
            adopted = (getattr(coordinator, "_adopted_smart_handover", None) or {}).get(vehicle_id) or {}
            if adopted.get("schedule_updated") == adopted_updated:
                inputs_at = adopted.get("inputs_at", schedule_updated)
                # The battery display can return the first future row. A
                # fresh Smart snapshot does not make that row executable.
                if actions and now.timestamp() < actions[0].timestamp.timestamp():
                    return None
        age_seconds = now.timestamp() - inputs_at.timestamp()
        if age_seconds < -60 or age_seconds > interval_minutes * 120:
            return None

        by_vehicle = getattr(coordinator, "_last_ev_charge_by_vehicle_w", None)
        if str(vehicle_id) in (getattr(coordinator, "_historical_ev_plans", {}) or {}):
            # A speculative visit can shape battery planning but never an EV
            # ceiling, even if an older directive is still cached.
            return None
        if by_vehicle is None or str(vehicle_id) not in by_vehicle:
            return None
        series = by_vehicle[str(vehicle_id)]
        for index, candidate in enumerate(actions):
            if candidate is not action:
                continue
            if index >= len(series):
                return None
            planned_w = float(series[index])
            if not math.isfinite(planned_w) or planned_w < 0:
                return None
            return coordinator, str(vehicle_id), index, planned_w / 1000.0
        return None
    except Exception as err:
        _LOGGER.debug("Could not read planned EV charge power: %s", err)
        return None


def _unmodeled_solar_schedule(hass, entry, vehicle_id, params):
    """Prove that a zero is absent Smart demand, not a site or shared pause."""
    from .shared_loadpoint import binding_for_entry

    opts = {**entry.data, **entry.options}
    backend = params.get("charger_type")
    if (binding_for_entry(entry) is not None or params.get("shared_loadpoint_binding")
            or params.get("owner_mode") not in {"solar_surplus", "smart_schedule_solar_surplus"}
            or (backend, vehicle_id) not in {("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")}
            or not opts.get(f"{backend}_charger_enabled")
            or (backend == "generic" and not params.get("charger_amps_entity"))
            or (backend == "sigenergy" and opts.get("sigenergy_charger_type", "evac") != "evac")):
        return None
    slot = _optimizer_ev_slot(hass, entry, vehicle_id, params)
    if slot is None or slot[1:] != (vehicle_id, 0, 0.0):
        return None
    coordinator = slot[0]
    schedule = coordinator._current_schedule
    result = getattr(coordinator, "_last_optimizer_result", None)
    if (getattr(result, "schedule", None) is not schedule
            or not getattr(result, "feasible", False) or getattr(result, "degraded", True)
            or getattr(coordinator, "_joint_opportunistic_profiles", ())):
        return None
    try:
        local_now = dt_util.now()
        now = local_now.timestamp()
        start = schedule.actions[0].timestamp.timestamp()
        end = (schedule.actions[1].timestamp.timestamp() if len(schedule.actions) > 1 else
               start + 60 * getattr(getattr(coordinator, "_config", None), "interval_minutes", 5))
        if not start <= now < end:
            return None
        if any(float(series[0]) != 0 for series in coordinator._last_ev_charge_by_vehicle_w.values()):
            return None
        vehicle_policy = coordinator._last_ev_optimizer_policy[vehicle_id]
        segments = vehicle_policy["segments"]
        if not isinstance(segments, list):
            return None
        for segment in segments:
            segment_start = datetime.fromisoformat(segment["start"])
            segment_end = datetime.fromisoformat(segment["end"])
            if (segment_start.tzinfo is None or segment_end.tzinfo is None
                    or segment_end <= segment_start or segment_start <= local_now < segment_end):
                return None
        policy = vehicle_policy["current"]
        if (policy["constraint_reason"] == "outside_smart_schedule_window"
                and policy["window_source"] == "" and policy["max_power_kw"] == 0
                and all(policy[f"allow_{source}"] is False for source in ("grid", "battery", "solar"))):
            return schedule
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _optimizer_zero_from_unavailability(hass, entry, vehicle_id, params):
    """Identify the exact adopted first-slot zero caused only by old availability."""
    slot = _optimizer_ev_slot(hass, entry, vehicle_id, params)
    if slot is None or slot[2:] != (0, 0.0):
        return False
    coordinator, profile, _, _ = slot
    schedule = coordinator._current_schedule
    result = getattr(coordinator, "_last_optimizer_result", None)
    if (getattr(result, "schedule", None) is not schedule
            or not getattr(result, "feasible", False) or getattr(result, "degraded", True)):
        return False
    try:
        now = dt_util.now().timestamp()
        start = schedule.actions[0].timestamp.timestamp()
        end = (schedule.actions[1].timestamp.timestamp() if len(schedule.actions) > 1 else
               start + 60 * getattr(getattr(coordinator, "_config", None), "interval_minutes", 5))
        policy = coordinator._last_ev_optimizer_policy[profile]["current"]
        return (start <= now < end
                and policy["constraint_reason"] == policy["window_source"] == "unavailable_now"
                and policy["max_power_kw"] == 0
                and all(policy[f"allow_{source}"] is False for source in ("grid", "battery", "solar"))
                and all(float(series[0]) == 0 for series in coordinator._last_ev_charge_by_vehicle_w.values()))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


def _shared_solar_discovery_allowed_at_zero(hass, config_entry, vehicle_id, params):
    """A power ceiling is not a PV measurement; preserve an audited Solar deferral."""
    if (not params.get('shared_loadpoint_binding')
            or params.get('owner_mode') not in {'solar_surplus', 'smart_schedule_solar_surplus'}):
        return False
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    from .shared_opportunity import opportunity_is_in_first_slot, opportunity_is_recent

    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    coordinator = data.get('optimization_coordinator')
    adopted = getattr(coordinator, '_adopted_shared_opportunity', None) or {}
    request = data.get('_shared_opportunity_request')
    if (not isinstance(request, dict) or adopted.get('request') is not request
            or adopted.get('economic_zero') is not True
            or (request.get('mode') != 'solar_surplus' and request.get('economic_solar') is None)):
        return True
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    if slot is None or slot[2:] != (0, 0.0):
        return True
    schedule = coordinator._current_schedule
    binding = binding_for_entry(config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    selected = resolve_active_shared_profile(hass, config_entry)
    changed = getattr(selector, 'last_changed', None)
    stored = getattr(data.get('automation_store'), '_data', {}) or {}
    now = dt_util.now()
    deferral_current = (
        selected == slot[1] == request.get('profile')
        and changed is not None and changed == request.get('selection_changed')
        and adopted.get('schedule_updated') == schedule.last_updated
        and opportunity_is_recent(now, request.get('decided_at'))
        and opportunity_is_in_first_slot([action.timestamp for action in schedule.actions[:2]],
                                         now=now, decided_at=request.get('decided_at'))
        and request.get('solar_config') == (stored.get('solar_surplus_config') or {})
        and (not request.get('solar_arbitrated') or (
            request.get('price_cents') == get_automation_import_price(data)
            and request.get('price_config') == (stored.get('price_level_charging') or {})))
    )
    return not deferral_current


def _smart_grid_after_floor_current(params, live_status) -> bool:
    """Require current floor evidence as well as the executor's grid decision."""
    from .live_status import known_home_battery_soc

    floor = params.get("_smart_grid_after_floor_pct")
    decided = params.get("_smart_grid_after_floor_at")
    soc = known_home_battery_soc(live_status or {})
    return (type(floor) in (int, float) and type(decided) in (int, float)
            and soc is not None and 0 <= soc <= floor <= 100
            and 0 <= time.monotonic() - decided <= _SMART_SCHEDULE_AUTHORIZATION_MAX_AGE_SECONDS)


def _smart_paid_grid_share(hass, config_entry, vehicle_id, params, *, starting=False):
    """Keep a mixed Smart authorization until an exact newer solve replaces it."""
    if (params.get("owner_mode") != "smart_schedule"
            or params.get("reserve_battery_charge") is False
            or params.get("no_grid_import")
            or (starting and params.get("_smart_handover_source") == "grid_free")):
        return None
    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    optimizer = entry.get("optimization_coordinator")
    if optimizer is not None and not getattr(optimizer, "_enabled", True):
        return None
    if _smart_schedule_has_fresh_free_grid_authorization(config_entry, vehicle_id, hass, params):
        from .ev_pricing import get_automation_import_price

        price = get_automation_import_price(entry)
        if price is not None and math.isfinite(price) and price <= 0:
            return None
    held = params.get("_smart_paid_grid_share")
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    if slot is None:
        return held
    coordinator, profile, index, total_kw = slot
    adopted = (getattr(coordinator, "_adopted_smart_handover", None) or {}).get(profile) or {}
    plan = adopted.get("plan")
    source = _adopted_smart_slot_source(adopted, index) or ""
    if (plan is None or not source.startswith("grid")
            or adopted.get("schedule_updated") != coordinator._last_ev_charge_schedule_updated
            or (starting and (params.get("_smart_handover_plan_id") != id(plan)
                              or params.get("_smart_handover_source") != source))):
        return held
    if source == "grid_free":
        return held
    if getattr(plan, "priority", None) == "time_critical":
        return None
    if params.get("shared_loadpoint_binding"):
        from .shared_loadpoint import binding_for_entry

        binding = binding_for_entry(config_entry)
        selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
        changed = getattr(selector, "last_changed", None)
        inputs_at = adopted.get("inputs_at", adopted["schedule_updated"])
        selection = adopted.get("selector_changed")
        if (changed is None or changed > inputs_at
                or (selection is not None and changed != selection)):
            return held
    sources = (getattr(coordinator, "_last_ev_source_by_vehicle_w", None) or {}).get(profile) or {}
    try:
        grid, solar, battery = (float(sources[key][index]) / 1000 for key in ("grid", "solar", "battery"))
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return held
    if (not all(math.isfinite(kw) and kw >= 0 for kw in (grid, solar, battery))
            or not math.isclose(grid + solar + battery, total_kw, abs_tol=0.001)):
        return held
    if held is None and (total_kw <= 0 or solar + battery <= 0.001):
        return None
    share = (grid, solar, battery)
    params["_smart_paid_grid_share"] = share
    return share


def _smart_grid_share_live_sources_kw(live_status, reserve_kw, *, starting=False, ev_kw_at_sample=None):
    """Credit measured generation only after household demand and battery reserve."""
    if not live_status:
        return 0.0, 0.0
    try:
        solar, grid, battery = (
            float(live_status[key]) / 1000 for key in ("solar_power", "grid_power", "battery_power")
        )
        ev_w = live_status.get("ev_power_at_site_sample")
        if ev_w is None:
            ev_w = live_status.get("ev_power")
        ev_kw = (ev_kw_at_sample if ev_kw_at_sample is not None else
                 0.0 if starting or ev_w is None else float(ev_w) / 1000)
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0, 0.0
    if not all(math.isfinite(kw) for kw in (solar, grid, battery, ev_kw)):
        return 0.0, 0.0
    household_kw = max(0.0, solar + grid + battery - max(0.0, ev_kw))
    non_ev_kw = household_kw + max(reserve_kw, -battery, 0.0)
    return (
        max(0.0, solar - non_ev_kw),
        max(0.0, battery - max(0.0, non_ev_kw - solar)),
    )


_EVAC_BOOST_SAMPLE_MAX_AGE = timedelta(seconds=30)


def _evac_meter_kw_at_site_sample(live_status, *, tolerance_kw=0.1):
    """Return the exact EVAC draw only when it fits a fresh site balance."""
    sample_at = live_status.get("evac_site_observed_at")
    if (sample_at != live_status.get("evac_plant_observed_at")
            or not is_current_ev_power_observation(
                sample_at, at=dt_util.utcnow(), max_age=_EVAC_BOOST_SAMPLE_MAX_AGE,
            )):
        return None
    values = [live_status.get(key) for key in (
        "evac_power_at_site_sample", "solar_power", "grid_power", "battery_power",
    )]
    if not all(type(value) in (int, float) and math.isfinite(value) for value in values):
        return None
    ev, solar, grid, battery = values
    return ev / 1000 if 50 < ev <= solar + grid + battery + tolerance_kw * 1000 else None


def _evac_battery_boost_cutoff(config_entry):
    """Read the optional user-confirmed mySigen setting, not the ESS floor."""
    key = "sigenergy_evac_battery_boost_cutoff_soc"
    value = config_entry.options.get(key, config_entry.data.get(key))
    return float(value) if type(value) in (int, float) and 0 <= value < 100 else None


def _generic_evac_boost_cutoff(config_entry):
    """An explicit mySigen mirror for the Generic-controlled EVAC only."""
    key = "generic_charger_evac_boost_cutoff_soc"
    value = config_entry.options.get(key, config_entry.data.get(key))
    return float(value) if type(value) in (int, float) and 0 <= value < 100 else None


_GENERIC_EVAC_BOOST_PAIR_SKEW = timedelta(seconds=5)
_GENERIC_EVAC_BOOST_MAX_AGE = timedelta(seconds=15)
_GENERIC_EVAC_BOOST_VERIFY_SECONDS = 12


def _generic_evac_boost_observation(hass, config_entry, params, *, after=None):
    """Pair native plant readings with the exact bound Generic power entity."""
    from .live_status import coordinator_data_to_ev_live_status
    from .shared_loadpoint import shared_physical_charger_fields

    if params.get("charger_type") != "generic" or not params.get("shared_loadpoint_binding"):
        return None
    bound = shared_physical_charger_fields(config_entry)
    for key in ("charger_power_entity", "charger_amps_entity", "charger_switch_entity"):
        if not params.get(key) or params[key] != bound.get(key):
            return None
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("sigenergy_coordinator")
    site = getattr(coordinator, "data", None)
    if getattr(coordinator, "last_update_success", None) is not True or not isinstance(site, dict):
        return None
    power = hass.states.get(bound["charger_power_entity"])
    unit = str((getattr(power, "attributes", None) or {}).get("unit_of_measurement") or "").lower()
    kw, valid = _power_state_kw_reading(power)
    ev_at = getattr(power, "last_reported", None)
    site_at = site.get("evac_plant_observed_at")  # actual native plant poll, not coordinator publication
    now = dt_util.utcnow()
    if (unit not in {"w", "kw"} or not valid
            or not isinstance(ev_at, datetime) or not isinstance(site_at, datetime)
            or not all(t.tzinfo is not None
                       and is_current_ev_power_observation(t, at=now, max_age=_GENERIC_EVAC_BOOST_MAX_AGE)
                       for t in (ev_at, site_at))
            or abs(ev_at - site_at) > _GENERIC_EVAC_BOOST_PAIR_SKEW
            or (after is not None and not all(_datetime_is_after(t, after) for t in (ev_at, site_at)))):
        return None
    snapshot = coordinator_data_to_ev_live_status(site)
    if not all(type(snapshot.get(k)) in (float, int) and math.isfinite(snapshot[k])
               for k in ("grid_power", "solar_power", "battery_power", "battery_soc")):
        return None
    return snapshot, kw


async def _confirm_generic_evac_boost(hass, config_entry, vehicle_id, params, pilot, started_at, owns_start):
    """Keep minimum current until post-command metering proves the allocation."""
    minimum_kw = pilot["minimum_kw"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0., _GENERIC_EVAC_BOOST_VERIFY_SECONDS
                                 - (datetime.now(dt_timezone.utc) - started_at).total_seconds())
    native = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("sigenergy_coordinator")
    refresh = getattr(native, "async_refresh", None)
    refreshed = False
    for attempt in range(_GENERIC_EVAC_BOOST_VERIFY_SECONDS + 1):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        share = _smart_paid_grid_share(hass, config_entry, vehicle_id, dict(params), starting=True)
        if (not owns_start() or _generic_evac_boost_cutoff(config_entry) != pilot["cutoff"]
                or share != pilot["share"] or not _evac_smart_boost_tariff_allowed(hass, config_entry, params)):
            return False, "Smart Schedule Battery Boost authority changed"
        observation = _generic_evac_boost_observation(hass, config_entry, params, after=started_at)
        if observation is not None:
            site, ev_kw = observation
            grid_kw = site["grid_power"] / 1000
            tolerance_kw = 0.1
            if (site["battery_soc"] <= pilot["floor"]
                    or grid_kw > min(pilot["max_grid_kw"], max(0., pilot["baseline_grid_kw"]) + tolerance_kw)
                    or ev_kw > minimum_kw + tolerance_kw):
                return False, "Battery Boost exceeded the planned current, grid allowance or battery floor"
            if ev_kw > _GENERIC_ACTIVE_POWER_EPSILON_KW:
                house_kw = _non_ev_home_load_kw(site, ev_kw)
                solar_kw = max(0., site["solar_power"] / 1000 - house_kw)
                battery_kw = max(0., site["battery_power"] / 1000
                                 - max(0., house_kw - site["solar_power"] / 1000))
                if (battery_kw > 0 and battery_kw + tolerance_kw >= min(share[2], ev_kw)
                        and min(solar_kw, share[1]) + min(battery_kw, share[2]) + tolerance_kw >= ev_kw):
                    return True, "matched post-start charger and site power"
        elif not refreshed and callable(refresh):
            # Native site polling can be slower than the HA charger meter. Once
            # the latter sees draw, request one bounded site refresh to pair it.
            meter = hass.states.get(params["charger_power_entity"])
            kw, valid = _power_state_kw_reading(meter)
            if (valid and kw > _GENERIC_ACTIVE_POWER_EPSILON_KW
                    and _datetime_is_after(getattr(meter, "last_reported", None), started_at)):
                refreshed = True
                try:
                    async with asyncio.timeout(min(4., remaining)):
                        pending_refresh = refresh()
                        if isawaitable(pending_refresh):
                            await pending_refresh
                except Exception as err:
                    _LOGGER.debug("Battery Boost site refresh did not complete: %s", type(err).__name__)
                continue
        if attempt < _GENERIC_EVAC_BOOST_VERIFY_SECONDS:
            await asyncio.sleep(min(1., remaining))
    return False, "no matched post-start Battery Boost power evidence"


def _evac_smart_boost_tariff_allowed(hass, config_entry, params):
    from .ev_pricing import get_automation_import_price

    cap = params.get("_smart_max_grid_price_cents")
    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    # The automation lookup returns retail cents, including Amber perKwh.
    price = get_automation_import_price(entry)
    return (isinstance(cap, (int, float)) and not isinstance(cap, bool) and math.isfinite(cap)
            and isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price)
            and price <= cap)


def _evac_smart_boost_start_ready(
    hass, config_entry, vehicle_id, params, live_status, share, minimum_kw, *, replacing=False, max_grid_kw=None,
):
    """Allow minimum-rate startup, without claiming the idle ESS is supplying the EV."""
    generic = params.get("charger_type") == "generic"
    observed_kw = 0.0
    cutoff = (_generic_evac_boost_cutoff(config_entry) if generic else _evac_battery_boost_cutoff(config_entry))
    if generic:
        observation = _generic_evac_boost_observation(hass, config_entry, params)
        if observation is None:
            return False
        live_status, observed_kw = observation
        switch = hass.states.get(params["charger_switch_entity"])
        if not replacing and (getattr(switch, "state", None) != "off" or observed_kw > _GENERIC_ACTIVE_POWER_EPSILON_KW):
            return False
        # The battery might not respond immediately, even with valid mySigen
        # settings. Budget the full pilot against the freshly paired grid poll.
        if max_grid_kw is not None and live_status["grid_power"] / 1000 + minimum_kw > max_grid_kw:
            return False
    else:
        native = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("sigenergy_coordinator")
        if (params.get("charger_type") != "sigenergy" or params.get("sigenergy_charger_type") != "evac"
                or not callable(getattr(native, "_async_read_boost_evac_state", None))):
            return False
    if (cutoff is None or not params.get("shared_loadpoint_binding")
            or params.get("preserve_home_battery") is not False
            or params.get("no_grid_import") or share[0] > 1e-6
            or share[2] + 1e-6 < minimum_kw
            or not is_current_ev_power_observation(
                (live_status or {}).get("evac_plant_observed_at"), at=dt_util.utcnow(),
                max_age=_EVAC_BOOST_SAMPLE_MAX_AGE,
            )
            or not _shared_smart_handover_adopted(hass, config_entry, vehicle_id, params)
            or not _evac_smart_boost_tariff_allowed(hass, config_entry, params)):
        return False
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    if slot is None:
        return False
    coordinator, _, _, _ = slot
    action = coordinator._get_current_action()
    cfg = coordinator._config
    try:
        soc = float(live_status["battery_soc"])
        floor = max(cutoff, float(params.get("min_battery_soc", 0)),
                    float(params.get("pause_below_soc", 0)), float(cfg.backup_reserve) * 100)
        ev_kw = ((observed_kw if generic else _evac_meter_kw_at_site_sample(live_status)) or 0.0) if replacing else 0.0
        non_ev_kw = _non_ev_home_load_kw(live_status, ev_kw)
        home_battery_kw = max(0.0, non_ev_kw - float(live_status["solar_power"]) / 1000)
        discharge_kw = float(cfg.max_discharge_w) / 1000
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False
    return (getattr(action, "action", None) in ("self_consumption", "discharge")
            and getattr(action, "battery_discharge_w", 0) + 1e-6 >= minimum_kw * 1000
            and floor < soc <= 100 and math.isfinite(discharge_kw)
            and discharge_kw + 1e-6 >= home_battery_kw + minimum_kw)


_SHARED_IDLE_FREE_GRID = object()


def _shared_free_grid_authorized(hass, config_entry, vehicle_id, params):
    from .ev_ownership import manual_stop_hold_reason
    from .ev_pricing import get_automation_import_price

    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    price = get_automation_import_price(data)
    return (params.get('_smart_handover_source') == 'grid_free'
            and not params.get('no_grid_import') and price is not None and math.isfinite(price) and price <= 0
            and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
            and _smart_schedule_has_fresh_free_grid_authorization(config_entry, vehicle_id, hass, params))


async def _shared_idle_free_grid_ready(hass, config_entry, vehicle_id, params):
    """Qualify a command-neutral idle takeover independently of forecast rows."""
    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_loadpoint import resolve_shared_profile_soc

    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id)
    _, lease = get_ev_ownership(hass, config_entry, vehicle_id)
    if (not runtime or not runtime.get('active') or runtime.get('current_amps') or runtime.get('charging_started')
            or runtime.get('pending_stop') or not lease or lease.get('owner') != 'powersync'
            or lease.get('stop_settling') or runtime.get('active_profile_id') != params.get('active_logical_vehicle_id')
            or lease.get('active_profile_id') != runtime.get('active_profile_id')
            or owner_family(lease.get('owner_mode')) not in {'solar_surplus', 'price_level'}
            or resolve_shared_profile_soc(hass, config_entry, runtime['active_profile_id']) is None
            or not _shared_free_grid_authorized(hass, config_entry, vehicle_id, params)):
        return False
    capped = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    minimum = _effective_min_charge_amps(capped, hass)
    maximum, _ = _resolve_dynamic_max_charge_amps(hass, config_entry, capped)
    if capped.get('charger_type') == 'generic':
        entity = capped.get('charger_amps_entity')
        number = hass.states.get(entity) if entity else None
        switch_entity = capped.get('charger_switch_entity')
        switch = hass.states.get(switch_entity) if switch_entity else None
        if (not entity or getattr(number, 'state', None) in (None, 'unavailable', 'unknown')
                or (switch_entity and getattr(switch, 'state', None) not in ('off', 'on'))
                or not _generic_charger_ready_for_start(hass, capped)[0]
                or not _generic_start_feedback_configured(capped)
                or _normalize_generic_charger_amps(hass, entity, minimum) != minimum):
            return False
    elif (capped.get('charger_type') != 'sigenergy'
          or not _sigenergy_charger_config(config_entry, capped).get('host')):
        return False
    if not capped.get('supports_rate_control', True) or minimum > maximum:
        return False
    grid_limit = await _resolve_max_grid_import_kw(hass, config_entry, capped)
    live = await _get_initial_smart_schedule_live_status(hass, config_entry)
    reserve = _resolve_battery_reservation_kw(
        session_target_kw=capped.get('target_battery_charge_kw', capped.get('max_battery_discharge_kw', 5.0)),
        reserve_battery_charge=capped.get('reserve_battery_charge', True),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=capped.get('max_battery_charge_rate_kw'),
    )
    available = _initial_smart_schedule_battery_target_amps(
        live or {}, max_grid_import_kw=grid_limit if grid_limit is not None else 12.5,
        target_battery_charge_kw=reserve, min_amps=minimum, max_amps=maximum,
        voltage=capped.get('voltage', 240), phases=_get_phases_from_config(hass, config_entry, capped),
    )
    if (available is None or available < minimum or (_phase_load_management_applies(hass, config_entry, capped)
            and await _phase_load_managed_target_amps(hass, config_entry, vehicle_id, minimum, capped) < minimum)):
        return False
    observation = await _observe_shared_loadpoint_for_direct_lease(hass, config_entry, vehicle_id, runtime['params'])
    if (observation is None or not observation.fresh or observation.charging is not False
            or _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id) is not runtime
            or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not lease
            or runtime.get('pending_stop') or runtime.get('current_amps') or runtime.get('charging_started')
            or is_shared_stop_fenced(hass, config_entry, vehicle_id)
            or resolve_shared_profile_soc(hass, config_entry, runtime['active_profile_id']) is None
            or not _shared_free_grid_authorized(hass, config_entry, vehicle_id, params)):
        return False
    params['_shared_idle_free_grid'] = _SHARED_IDLE_FREE_GRID
    return True


async def _evac_battery_only_handover_ready(hass, config_entry, vehicle_id, params):
    """A battery-only allocation cannot by itself justify evicting a running EVAC mode."""
    if params.get('_smart_handover_source') == 'grid_free':
        runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(vehicle_id, {})
        if not runtime.get('charging_started') and not runtime.get('current_amps'):
            return await _shared_idle_free_grid_ready(hass, config_entry, vehicle_id, params)
    if not _shared_smart_handover_adopted(hass, config_entry, vehicle_id, params):
        return False
    share = _smart_paid_grid_share(hass, config_entry, vehicle_id, dict(params), starting=True)
    if share is None or share[0] > 1e-6 or share[1] > 1e-6:
        return True  # Other Smart allocations retain their existing handover path.
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    minimum = _effective_min_charge_amps(params, hass)
    maximum, _ = _resolve_dynamic_max_charge_amps(hass, config_entry, params)
    voltage = params.get("voltage", 240)
    phases = _get_phases_from_config(hass, config_entry, params)
    if params.get("charger_type") == "generic":
        current_entity = params.get("charger_amps_entity")
        if not current_entity or _normalize_generic_charger_amps(hass, current_entity, minimum) != minimum:
            return False
        cutoff = _generic_evac_boost_cutoff(config_entry)
    else:
        cutoff = _evac_battery_boost_cutoff(config_entry)
    if (not params.get("supports_rate_control", True) or minimum > maximum
            or (_coerce_positive_int(params.get("start_amps"), maximum) or maximum) < minimum
            or cutoff is None):
        return False
    grid_limit_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
    live_status = await _get_initial_smart_schedule_live_status(hass, config_entry)
    if not live_status:
        return False
    if (_phase_load_management_applies(hass, config_entry, params)
            and await _phase_load_managed_target_amps(hass, config_entry, vehicle_id, minimum, params) < minimum):
        return False
    # Do not assume any current import will disappear when the other mode
    # stops. A later attempt checks actual idle site headroom again.
    target_kw = _resolve_battery_reservation_kw(
        session_target_kw=params.get("target_battery_charge_kw", params.get("max_battery_discharge_kw", 5.0)),
        reserve_battery_charge=params.get("reserve_battery_charge", True),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=params.get("max_battery_charge_rate_kw"),
    )
    capped_amps = _initial_smart_schedule_battery_target_amps(
        live_status, max_grid_import_kw=12.5 if grid_limit_kw is None else grid_limit_kw,
        target_battery_charge_kw=target_kw, min_amps=minimum, max_amps=maximum,
        voltage=voltage, phases=phases,
    )
    # Bind eligibility to the still-current allocation after awaited telemetry.
    current_share = _smart_paid_grid_share(hass, config_entry, vehicle_id, dict(params), starting=True)
    return (capped_amps is not None and capped_amps >= minimum and current_share == share
            and _evac_smart_boost_start_ready(hass, config_entry, vehicle_id, params, live_status,
                                             share, minimum * voltage * phases / 1000, replacing=True))


def _smart_grid_share_rate_kw(hass, config_entry, share, available_sources_kw, state=None, *, replan=True):
    """Bound the paid share and ask for a refresh once per live source shortfall."""
    grid, solar, battery = share
    available_solar_kw, available_battery_kw = available_sources_kw
    used_solar = min(solar, max(0.0, available_solar_kw))
    used_battery = min(battery, max(0.0, available_battery_kw))
    short = used_solar + used_battery + 0.05 < solar + battery
    if replan and short and (state is None or not state.get("_smart_grid_share_replan_requested")):
        coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("optimization_coordinator")
        refresh = getattr(coordinator, "_schedule_settings_reoptimization", None)
        if callable(refresh):
            refresh()
    if state is not None:
        state["_smart_grid_share_replan_requested"] = short
    return grid + used_solar + used_battery, used_solar, used_battery


def _request_smart_start_without_battery(hass, config_entry, vehicle_id, params):
    """Ask the optimizer for a new start budget, never authorize a grid write here."""
    from .ev_charging_planner import get_auto_schedule_executor
    from .shared_loadpoint import binding_for_entry

    if not _shared_smart_handover_adopted(hass, config_entry, vehicle_id, params):
        return False
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    if slot is None:
        return False
    coordinator, profile, index, _ = slot
    executor = get_auto_schedule_executor()
    if executor is None or executor.config_entry is not config_entry:
        return False
    binding = binding_for_entry(config_entry)
    if binding is None:
        return False
    selector = hass.states.get(binding.connected_vehicle_entity)
    changed = getattr(selector, "last_changed", None)
    refresh = getattr(coordinator, "_schedule_settings_reoptimization", None)
    if changed is None or not callable(refresh):
        return False
    key = (profile, binding.connected_vehicle_entity, changed,
           executor.get_state(profile).settings_revision,
           coordinator._current_schedule.actions[index].timestamp.timestamp())
    if getattr(coordinator, "_smart_start_without_battery", None) != key:
        coordinator._smart_start_without_battery = key
        refresh()
    return True


def _shared_solar_uses_joint_plan(hass, config_entry, vehicle_id, params):
    """Check whether the exact selected EV has a usable economic model."""
    from .shared_loadpoint import binding_for_entry

    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    coordinator = entry.get("optimization_coordinator")
    profile = params.get("active_logical_vehicle_id")
    if (params.get("owner_mode") != "solar_surplus"
            or profile not in getattr(coordinator, "_joint_opportunistic_profiles", ())):
        return False
    binding = binding_for_entry(config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    changed = getattr(selector, "last_changed", None)
    updated = getattr(coordinator, "_last_ev_charge_schedule_updated", None)
    return (changed is not None and updated is not None and changed <= updated
            and _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id, params) is not None)


def _shared_economic_opportunity_mode(entry, request):
    """The winner still belongs to the exact adopted pair, not its forecast."""
    coordinator = entry.get('optimization_coordinator')
    adopted = getattr(coordinator, '_adopted_shared_opportunity', None) or {}
    schedule = getattr(coordinator, '_current_schedule', None)
    if (request.get('economic_solar') is not None and adopted.get('request') is request
            and schedule is not None and adopted.get('schedule_updated') == getattr(schedule, 'last_updated', None)):
        return adopted.get('winning_mode')
    return None


def _nonpositive_shared_price_requires_grant(entry, params):
    """Free tariff is policy eligibility, not permission to bypass the site solve."""
    if (not str(params.get('owner_mode') or '').startswith('price_level_')
            or not getattr(entry.get('optimization_coordinator'), '_enabled', False)):
        return False
    from .ev_pricing import get_automation_import_price

    price = get_automation_import_price(entry)
    return price is not None and price <= 0


def _shared_economic_request_for(entry, config_entry, params):
    """Return the command-governing pair, if any, for this mode."""
    mode = params.get('owner_mode') or ''
    if mode != 'solar_surplus' and not mode.startswith('price_level_'):
        return None
    request = entry.get('_shared_opportunity_request') or {}
    opts = {**config_entry.data, **config_entry.options}
    if (request.get('economic_solar') is None
            or not getattr(entry.get('optimization_coordinator'), '_enabled', False)
            or opts.get('solar_opportunistic_policy') != 'economic'
            or opts.get('price_level_timing') != 'optimize_timing'):
        return None
    from .ev_pricing import get_automation_import_price
    price = get_automation_import_price(entry)
    if price is not None and price <= 0:
        return None  # Leave the existing free/negative-price paths alone.
    return request


def _shared_economic_write_allowed(hass, config_entry, physical, params):
    """An already-running controller cannot use the other mode's allocation."""
    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    request = _shared_economic_request_for(entry, config_entry, params)
    if request is None:
        return True
    return _shared_opportunity_handover_adopted(
        hass, config_entry, physical, {**params, '_opportunity_generation': request.get('generation')})


def _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params, *, allow_zero=False):
    """Require the selected opportunity's own fresh adopted optimizer result."""
    from .shared_loadpoint import binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile
    from .shared_opportunity import opportunity_is_in_first_slot, opportunity_is_recent

    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    if _shared_smart_intent(hass, config_entry, vehicle_id, params) is True:
        return False
    coordinator = entry.get("optimization_coordinator")
    if coordinator is None or not getattr(coordinator, "_enabled", True):
        return True
    adopted = getattr(coordinator, "_adopted_shared_opportunity", None)
    if not isinstance(adopted, dict):
        return False
    request = adopted.get("request")
    if not isinstance(request, dict) or entry.get("_shared_opportunity_request") is not request:
        return False
    schedule = getattr(coordinator, "_current_schedule", None)
    now = dt_util.now()
    if not opportunity_is_recent(now, request.get("decided_at"), skew_seconds=1) or not opportunity_is_in_first_slot(
        [getattr(action, "timestamp", None) for action in (getattr(schedule, "actions", None) or ())[:2]],
        now=now, decided_at=request["decided_at"],
    ):
        return False
    paired = request.get('economic_solar') is not None
    winner = _shared_economic_opportunity_mode(entry, request) if paired else request.get('mode')
    if paired and (winner is None or {**config_entry.data, **config_entry.options}.get(
            'solar_opportunistic_policy') != 'economic'):
        return False
    if str(request.get("mode") or "").startswith("price_level"):
        from ..solar_surplus_config import get_stored_solar_surplus_config
        from .ev_pricing import get_automation_import_price
        options = {**config_entry.data, **config_entry.options}
        if request.get("price_level_timing", "charge_now") != options.get("price_level_timing", "charge_now"):
            return False
        try:
            deferred_until = request.get('solar_deferred_until')
            if (deferred_until is not None
                    and (options.get('solar_opportunistic_policy') != 'economic'
                         or now.timestamp() >= deferred_until.timestamp())):
                return False
            price = get_automation_import_price(entry)
            if price is None or float(price) != request.get("price_cents"):
                return False
        except (AttributeError, TypeError, ValueError, OverflowError, OSError, ImportError):
            return False
        store = entry.get("automation_store")
        stored_data = getattr(store, "_data", {}) or {}
        price_config = stored_data.get("price_level_charging", {})
        if (not isinstance(price_config, dict) or not price_config.get("enabled")
                or price_config != request.get("price_config")):
            return False
        solar_config = stored_data.get('solar_surplus_config') or {}
        if solar_config != request.get('solar_config', {}):
            return False
        if (price > 0 and get_stored_solar_surplus_config(entry).get("enabled", False)
                and not request.get('solar_arbitrated')):
            return False
    if request.get('mode') == 'solar_surplus' and 'solar_opportunistic_policy' in request:
        options = {**config_entry.data, **config_entry.options}
        if request['solar_opportunistic_policy'] != options.get('solar_opportunistic_policy', 'surplus'):
            return False
    if request.get('solar_arbitrated') and request.get('mode') == 'solar_surplus':
        from .ev_pricing import get_automation_import_price
        store = entry.get('automation_store')
        stored = getattr(store, '_data', {}) or {}
        try:
            price = get_automation_import_price(entry)
            if (price is None or float(price) != request.get('price_cents')
                    or stored.get('solar_surplus_config', {}) != request.get('solar_config')
                    or stored.get('price_level_charging', {}) != request.get('price_config')):
                return False
        except (TypeError, ValueError, OverflowError, ImportError):
            return False
    profile = params.get("active_logical_vehicle_id")
    binding = binding_for_entry(config_entry)
    selected = resolve_active_shared_profile(hass, config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    changed = getattr(selector, "last_changed", None)
    if (not profile or selected != profile or request.get("profile") != profile
            or vehicle_id != canonical_shared_loadpoint_id(config_entry, profile)
            or changed is None or request.get("selection_changed") != changed
            or not request.get("generation")
            or request.get("generation") != params.get("_opportunity_generation")
            or winner != params.get("owner_mode")
            or adopted.get("schedule_updated") != getattr(schedule, "last_updated", None)):
        return False
    ceiling = _shared_opportunity_ceiling_amps(hass, config_entry, vehicle_id, params)
    if (not allow_zero and (paired or _nonpositive_shared_price_requires_grant(entry, params))
            and params.get('charger_type') == 'generic' and params.get('charger_switch_entity')
            and not params.get('charger_amps_entity') and ceiling != params.get('max_charge_amps', 32)):
        return False  # A switch cannot enforce a fractional allocation.
    return ceiling is not None and (allow_zero or ceiling > 0)


def _shared_opportunity_ceiling_amps(hass, config_entry, vehicle_id, params):
    # Adoption proves the request only in slot zero. A later forecast may
    # describe a different mode; continuation has its own guarded budget.
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    if slot is None or slot[2] != 0:
        return None
    planned_kw = slot[3]
    return _optimizer_ev_ceiling_amps(
        planned_kw, voltage=params.get('voltage', 230), phases=params.get('phases', 1),
        min_amps=params.get('min_charge_amps', 6), max_amps=params.get('max_charge_amps', 32),
    )


async def _shared_opportunity_revalidate(hass, config_entry, vehicle_id, params):
    """Re-run the originating mode after awaited work and recheck adoption."""
    if not _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params):
        return False
    if str(params.get("owner_mode") or "").startswith("price_level"):
        from .ev_charging_planner import get_price_level_executor
        from .ev_pricing import get_automation_import_price
        executor = get_price_level_executor()
        if executor is None or getattr(executor.config_entry, "entry_id", None) != config_entry.entry_id:
            return False
        entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        price = get_automation_import_price(entry)
        allowed, reason, mode = await executor.get_charging_decision(price)
        if not allowed or mode != params.get("owner_mode"):
            return False
        request = entry.get('_shared_opportunity_request')
        if isinstance(request, dict) and request.get('solar_arbitrated'):
            from .ev_charging_planner import _economic_solar_terms, _shared_live_opportunity_decision
            choice, candidate = await _shared_live_opportunity_decision(
                executor, params.get('active_logical_vehicle_id'), (allowed, reason, mode), price)
            if request.get('economic_solar') is not None:
                if choice != 'economic_pair' or _economic_solar_terms(candidate) != request['economic_solar']:
                    return False
            elif choice != 'price_level':
                return False
    elif params.get('owner_mode') == 'solar_surplus':
        entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        request = entry.get('_shared_opportunity_request')
        if isinstance(request, dict) and request.get('solar_arbitrated'):
            from .ev_charging_planner import (_economic_solar_terms, get_price_level_executor,
                                              _shared_live_opportunity_decision)
            from .ev_pricing import get_automation_import_price
            executor = get_price_level_executor()
            if executor is None or getattr(executor.config_entry, 'entry_id', None) != config_entry.entry_id:
                return False
            price = get_automation_import_price(entry)
            decision = await executor.get_charging_decision(price)
            choice, candidate = await _shared_live_opportunity_decision(
                executor, params.get('active_logical_vehicle_id'), decision, price)
            if request.get('economic_solar') is not None:
                if (choice != 'economic_pair' or decision[2] != request['mode']
                        or _economic_solar_terms(candidate) != request['economic_solar']):
                    return False
            elif choice != 'solar_surplus':
                return False
    return _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params)


def _adopted_smart_slot_source(adopted, index):
    slots = adopted.get("sources_by_slot")
    if slots is None:
        return adopted.get("source")
    return slots[index] if index is not None and index < len(slots) else None


def _shared_smart_handover_adopted(hass, config_entry, vehicle_id, params):
    """Require a fresh directive for the exact currently selected Smart plan."""
    from ..const import DOMAIN

    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    coordinator = entry.get("optimization_coordinator")
    if coordinator is None or not getattr(coordinator, "_enabled", True):
        return not params.get("_optimizer_smart_start")
    if params.get('_smart_handover_source') == 'grid_free':
        if params.get('_shared_idle_free_grid') is _SHARED_IDLE_FREE_GRID:
            return _shared_free_grid_authorized(hass, config_entry, vehicle_id, params)
        from .ev_pricing import get_automation_import_price
        try:
            price = get_automation_import_price(entry)
            if (price is not None and math.isfinite(float(price)) and float(price) <= 0
                    and _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id, params) == 0
                    and _smart_schedule_has_fresh_free_grid_authorization(config_entry, vehicle_id, hass, params)):
                # Preserve the existing exact-profile free-grid zero exception;
                # the separate negative-price controls decide the energy source.
                return True
        except (TypeError, ValueError, OverflowError):
            pass
    profile = params.get("active_logical_vehicle_id")
    adopted = (getattr(coordinator, "_adopted_smart_handover", {}) or {}).get(profile)
    if not adopted or adopted.get("plan") is None:
        return False
    from .ev_charging_planner import ChargingPlan, get_auto_schedule_executor

    if isinstance(adopted.get("input_plan"), ChargingPlan):
        executor = get_auto_schedule_executor()
        if (executor is None or executor.config_entry is not config_entry
                or executor.get_execution_plan(profile, executor.get_state(profile)) is not adopted["plan"]):
            return False
    schedule = getattr(coordinator, "_current_schedule", None)
    slot = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
    current_source = _adopted_smart_slot_source(adopted, slot[2] if slot else None)
    if (
        adopted.get("schedule_updated") != getattr(schedule, "last_updated", None)
        or params.get("_smart_handover_plan_id") != id(adopted["plan"])
        or not current_source or params.get("_smart_handover_source") != current_source
    ):
        return False
    if adopted.get("sources_by_slot") is not None:
        from .shared_loadpoint import binding_for_entry

        binding = binding_for_entry(config_entry)
        selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
        changed = getattr(selector, "last_changed", None)
        selection = adopted.get("selector_changed")
        inputs_at = adopted.get("inputs_at", adopted["schedule_updated"])
        if (changed is None or changed > inputs_at
                or (selection is not None and changed != selection)):
            return False
    planned_kw = _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id, params)
    return _optimizer_ev_ceiling_amps(
        planned_kw,
        voltage=params.get("voltage", 230),
        phases=params.get("phases", 1),
        min_amps=params.get("min_charge_amps", 6),
        max_amps=params.get("max_charge_amps", 32),
    ) not in (None, 0)


def _optimizer_ev_ceiling_amps(
    planned_kw: Optional[float],
    *,
    voltage: float,
    phases: int,
    min_amps: int,
    max_amps: int,
) -> Optional[int]:
    """Convert an optimizer power ceiling to an executable current ceiling."""
    if planned_kw is None:
        return None
    try:
        unit_w = max(1.0, float(voltage) * max(1, int(phases)))
        ceiling_amps = int(math.floor(float(planned_kw) * 1000.0 / unit_w + 1e-9))
    except (TypeError, ValueError, OverflowError):
        return None
    if ceiling_amps < max(1, int(min_amps)):
        return 0
    return min(max(0, int(max_amps)), ceiling_amps)


def _battery_target_available_kw(
    grid_headroom_kw: float,
    effective_battery_target_kw: float,
    battery_charging_kw: float,
    *,
    acceptance_learned: bool,
) -> float:
    """Return the EV power delta after reserving the battery's shortfall.

    Once live acceptance is learned the reserve is the battery's observed
    intake plus ``_BATTERY_ACCEPTANCE_MARGIN_KW`` of room to grow back into.
    That margin may legitimately soak up spare headroom, but it must never
    push the EV *below* its current rate: on an import-limited site the margin
    never fills, so the car sheds an amp, the battery absorbs it, the reserve
    rises with the new intake, and the identical gap reappears next cycle —
    ratcheting the car to its minimum. A shortfall larger than the margin is
    real and still reduces the EV.
    """
    gap_kw = max(
        0.0,
        float(effective_battery_target_kw) - float(battery_charging_kw),
    )
    available_kw = float(grid_headroom_kw) - gap_kw
    if (
        acceptance_learned
        and available_kw < 0.0
        and gap_kw <= _BATTERY_ACCEPTANCE_MARGIN_KW + 1e-9
    ):
        return 0.0
    return available_kw


def _resolve_battery_reservation_kw(
    *,
    session_target_kw: Any,
    planned_charge_kw: Optional[float],
    max_battery_charge_rate_kw: Any = None,
    reserve_battery_charge: bool = True,
) -> float:
    """Return the battery charge reserve to protect from EV load.

    The LP's planned charge power for the current interval wins over the
    session's start-time target. That start-time value is the battery's
    *hardware maximum*, and it is 0 whenever the session did not start inside
    a grid window — which let the EV read the battery's own grid-charging draw
    as spare surplus. The result feeds ``_effective_battery_charge_reserve_kw``,
    so live BMS taper still releases headroom the battery cannot accept.
    """
    if not reserve_battery_charge:
        return 0.0
    reservation = planned_charge_kw
    if reservation is None:
        try:
            reservation = float(session_target_kw or 0.0)
        except (TypeError, ValueError):
            reservation = 0.0
    if not math.isfinite(reservation) or reservation <= 0:
        return 0.0

    max_rate = _coerce_positive_float(max_battery_charge_rate_kw)
    if max_rate is not None:
        reservation = min(reservation, max_rate)
    return max(0.0, reservation)


def _initial_smart_schedule_battery_target_amps(
    live_status: dict,
    *,
    max_grid_import_kw: float,
    target_battery_charge_kw: float,
    min_amps: int,
    max_amps: int,
    voltage: float,
    phases: int,
    acceptance_learner: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Return a safe first Tesla rate from one usable live site sample."""
    if not isinstance(live_status, dict):
        return None

    powers_kw: Dict[str, float] = {}
    for key in ("grid_power", "solar_power", "battery_power"):
        value = live_status.get(key)
        if value is None:
            return None
        try:
            value_kw = float(value) / 1000.0
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value_kw):
            return None
        powers_kw[key] = value_kw

    try:
        max_grid_import_kw = float(max_grid_import_kw)
        target_battery_charge_kw = max(0.0, float(target_battery_charge_kw))
        voltage = float(voltage)
        phases = int(phases)
        min_amps = int(min_amps)
        max_amps = int(max_amps)
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(max_grid_import_kw)
        or not math.isfinite(target_battery_charge_kw)
        or not math.isfinite(voltage)
        or max_grid_import_kw <= 0
        or voltage <= 0
        or phases <= 0
        or min_amps <= 0
        or max_amps < min_amps
    ):
        return None

    try:
        battery_soc = float(live_status.get("battery_soc", 0) or 0)
    except (TypeError, ValueError):
        battery_soc = 0.0
    if not math.isfinite(battery_soc):
        return None

    # No EV command has been sent yet, so the current grid import is the
    # complete pre-start site baseline. Never add EV load above that envelope.
    site_budget_kw = max(
        0.0,
        max_grid_import_kw - powers_kw["grid_power"],
    )
    effective_battery_target_kw, _acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=powers_kw["battery_power"],
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=site_budget_kw,
            allow_provisional=True,
        )
    )
    budget_kw = site_budget_kw
    if effective_battery_target_kw > 0:
        non_ev_home_kw = max(
            0.0,
            powers_kw["solar_power"]
            + powers_kw["grid_power"]
            + powers_kw["battery_power"],
        )
        battery_target_budget_kw = max(
            0.0,
            max_grid_import_kw
            + powers_kw["solar_power"]
            - non_ev_home_kw
            - effective_battery_target_kw,
        )
        budget_kw = min(site_budget_kw, battery_target_budget_kw)

    unit_kw = voltage * phases / 1000.0
    safe_amps = min(max_amps, int((budget_kw + 1e-9) / unit_kw))
    return safe_amps if safe_amps >= min_amps else 0


def _effective_battery_charge_reserve_kw(
    learner: Optional[Dict[str, Any]],
    *,
    battery_power_kw: float,
    battery_soc: float,
    target_battery_charge_kw: float,
    grid_headroom_kw: float,
    allow_provisional: bool = False,
) -> tuple[float, bool]:
    """Learn the battery's live acceptance and return its protected reserve.

    The configured target remains authoritative until a shortfall is first
    observed with unused site-import headroom and then confirmed by a second
    consistent sample. Once learned, reductions are smoothed while increases
    are adopted immediately. This lets an EV use genuine BMS taper headroom at
    any SOC without learning a temporary site constraint as battery behavior.
    The learner is deliberately session-local so temperature or hardware
    conditions from an old charge do not become a permanent capacity limit.
    """
    try:
        battery_power_kw = float(battery_power_kw)
        battery_soc = float(battery_soc)
        target_battery_charge_kw = max(
            0.0,
            float(target_battery_charge_kw),
        )
        grid_headroom_kw = float(grid_headroom_kw)
    except (TypeError, ValueError):
        return 0.0, False
    if not all(
        math.isfinite(value)
        for value in (
            battery_power_kw,
            battery_soc,
            target_battery_charge_kw,
            grid_headroom_kw,
        )
    ):
        return target_battery_charge_kw, False
    if target_battery_charge_kw <= 0:
        if learner is not None:
            learner.clear()
        return 0.0, battery_soc >= _BATTERY_TAPER_BYPASS_SOC

    actual_charge_kw = max(0.0, -battery_power_kw)
    if learner is None:
        learner = {}

    previous_target = learner.get("target_kw")
    previous_soc = learner.get("last_soc")
    if (
        previous_target is not None
        and abs(float(previous_target) - target_battery_charge_kw)
        > _BATTERY_TARGET_SHORTFALL_KW
    ) or (
        previous_soc is not None
        and battery_soc < float(previous_soc) - 2.0
    ):
        learner.clear()
    learner["target_kw"] = target_battery_charge_kw
    learner["last_soc"] = battery_soc

    # Meeting the configured request proves that any earlier taper estimate is
    # stale. Restore the full reserve immediately.
    if (
        actual_charge_kw
        >= target_battery_charge_kw - _BATTERY_TARGET_SHORTFALL_KW
    ):
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)
        learner.pop("learned_kw", None)
        return target_battery_charge_kw, False

    # The long-standing near-full behavior remains immediate. Below this SOC,
    # zero battery power is not treated as taper because a control transition
    # or unavailable battery could otherwise give its whole reserve to the EV.
    if battery_soc >= _BATTERY_TAPER_BYPASS_SOC:
        learner["learned_kw"] = actual_charge_kw
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)
        return min(target_battery_charge_kw, actual_charge_kw), True

    learned_kw = learner.get("learned_kw")
    if learned_kw is not None:
        learned_kw = max(0.0, min(target_battery_charge_kw, float(learned_kw)))
        # Battery demand can recover quickly as operating conditions change;
        # reserve that observed increase immediately before offering more to
        # the EV. Lower acceptance needs spare grid headroom and confirmation.
        if actual_charge_kw > learned_kw + _BATTERY_TARGET_SHORTFALL_KW:
            learned_kw = actual_charge_kw
            learner["learned_kw"] = learned_kw

    candidate_kw = learner.get("candidate_kw")
    candidate_samples = int(learner.get("candidate_samples", 0) or 0)
    can_start_candidate = bool(
        actual_charge_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and grid_headroom_kw > _SITE_HEADROOM_EPSILON_KW
    )
    can_continue_candidate = bool(
        candidate_kw is not None
        and actual_charge_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and abs(actual_charge_kw - float(candidate_kw))
        <= _BATTERY_ACCEPTANCE_MATCH_KW
    )
    should_sample_lower = bool(
        learned_kw is None
        or actual_charge_kw < learned_kw - _BATTERY_TARGET_SHORTFALL_KW
    )

    if should_sample_lower and (can_start_candidate or can_continue_candidate):
        if can_continue_candidate:
            candidate_samples += 1
            candidate_kw = (
                float(candidate_kw) * (candidate_samples - 1)
                + actual_charge_kw
            ) / candidate_samples
        else:
            candidate_kw = actual_charge_kw
            candidate_samples = 1
        learner["candidate_kw"] = candidate_kw
        learner["candidate_samples"] = candidate_samples
        if candidate_samples >= _BATTERY_ACCEPTANCE_STABLE_SAMPLES:
            if learned_kw is None:
                learned_kw = candidate_kw
            else:
                learned_kw = (
                    (1.0 - _BATTERY_ACCEPTANCE_EMA_ALPHA) * learned_kw
                    + _BATTERY_ACCEPTANCE_EMA_ALPHA * candidate_kw
                )
            learner["learned_kw"] = learned_kw
            learner.pop("candidate_kw", None)
            learner.pop("candidate_samples", None)
    elif candidate_kw is not None and not can_continue_candidate:
        learner.pop("candidate_kw", None)
        learner.pop("candidate_samples", None)

    if learned_kw is not None:
        reserve_kw = min(
            target_battery_charge_kw,
            max(learned_kw, actual_charge_kw)
            + _BATTERY_ACCEPTANCE_MARGIN_KW,
        )
        return reserve_kw, True

    if allow_provisional and can_start_candidate:
        return min(
            target_battery_charge_kw,
            actual_charge_kw + _BATTERY_ACCEPTANCE_MARGIN_KW,
        ), False

    return target_battery_charge_kw, False


def _smart_schedule_battery_target_states(
    entry_id: str,
) -> list[tuple[str, Dict[str, Any]]]:
    """Return adaptive Smart Schedule sessions sharing the site meter."""
    states: list[tuple[str, Dict[str, Any]]] = []
    for vehicle_id, state in _dynamic_ev_state.get(entry_id, {}).items():
        params = state.get("params") or {}
        if (
            state.get("active")
            and params.get("dynamic_mode", "battery_target") == "battery_target"
            and params.get("owner_mode") == "smart_schedule"
            and params.get("charger_type", "tesla") == "tesla"
            and not params.get("no_grid_import", False)
            and not _coerce_positive_int(params.get("fixed_charge_amps"))
        ):
            states.append((vehicle_id, state))
    return sorted(states, key=lambda item: (item[1].get("priority", 1), item[0]))


def _dynamic_ev_commanded_power_kw(state: Dict[str, Any]) -> float:
    """Return the power implied by one dynamic session's commanded amps."""
    params = state.get("params") or {}
    try:
        return max(
            0.0,
            float(state.get("current_amps", 0) or 0)
            * float(params.get("voltage", 240) or 240)
            * float(params.get("phases", 1) or 1)
            / 1000.0,
        )
    except (TypeError, ValueError):
        return 0.0


def _allocate_dynamic_ev_site_budget(
    sessions: list[tuple[str, Dict[str, Any]]],
    budget_kw: float,
    *,
    max_amps_by_vehicle: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Allocate one aggregate site budget without rounding above it."""
    records: list[dict[str, Any]] = []
    for vehicle_id, state in sessions:
        params = state.get("params") or {}
        voltage = max(1.0, float(params.get("voltage", 240) or 240))
        phases = max(1.0, float(params.get("phases", 1) or 1))
        min_amps = max(1, int(params.get("min_charge_amps", 5) or 5))
        max_amps = max(min_amps, int(params.get("max_charge_amps", 32) or 32))
        if max_amps_by_vehicle is not None and vehicle_id in max_amps_by_vehicle:
            max_amps = min(max_amps, max_amps_by_vehicle[vehicle_id])
            if max_amps < min_amps:
                min_amps = 0
                max_amps = 0
        unit_kw = voltage * phases / 1000.0
        records.append(
            {
                "vehicle_id": vehicle_id,
                "state": state,
                "unit_kw": unit_kw,
                "min_amps": min_amps,
                "max_amps": max_amps,
                "min_kw": min_amps * unit_kw,
                "max_kw": max_amps * unit_kw,
                "allocated_kw": 0.0,
            }
        )

    remaining_kw = max(0.0, float(budget_kw or 0.0))
    minimum_total_kw = sum(record["min_kw"] for record in records)
    selected = records
    if remaining_kw + 1e-9 >= minimum_total_kw:
        for record in records:
            record["allocated_kw"] = record["min_kw"]
            remaining_kw -= record["min_kw"]
    else:
        selected = []
        for record in records:
            if remaining_kw + 1e-9 < record["min_kw"]:
                continue
            record["allocated_kw"] = record["min_kw"]
            remaining_kw -= record["min_kw"]
            selected.append(record)

    # Water-fill only sessions that received their physical minimum. When the
    # site can run just one car, keeping that stable avoids alternating stops.
    unsaturated = list(selected)
    while remaining_kw > 1e-9 and unsaturated:
        share_kw = remaining_kw / len(unsaturated)
        consumed_kw = 0.0
        next_unsaturated: list[dict[str, Any]] = []
        for record in unsaturated:
            capacity_kw = record["max_kw"] - record["allocated_kw"]
            addition_kw = min(share_kw, capacity_kw)
            record["allocated_kw"] += addition_kw
            consumed_kw += addition_kw
            if capacity_kw - addition_kw > 1e-9:
                next_unsaturated.append(record)
        if consumed_kw <= 1e-9:
            break
        remaining_kw -= consumed_kw
        unsaturated = next_unsaturated

    targets: Dict[str, int] = {}
    for record in records:
        # Floor rather than round: the sum of commanded phase power must never
        # exceed the shared site budget.
        amps = int((record["allocated_kw"] + 1e-9) / record["unit_kw"])
        if amps < record["min_amps"]:
            amps = 0
        targets[record["vehicle_id"]] = min(record["max_amps"], amps)
    return targets


async def _tesla_vehicle_away_location(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Dict[str, Any],
) -> Optional[str]:
    """Return an explicit away location for a Tesla loadpoint, if known."""
    if params.get("charger_type", "tesla") != "tesla":
        return None

    try:
        from .ev_charging_planner import get_ev_location

        vehicle_vin = params.get("vehicle_vin") or (
            vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
        )
        location = await get_ev_location(
            hass,
            config_entry,
            vehicle_vin=vehicle_vin,
        )
    except Exception as err:
        _LOGGER.debug(
            "Dynamic EV: Could not check vehicle location for %s: %s",
            vehicle_id,
            err,
        )
        return None

    return location if location not in ("home", "unknown") else None


async def _release_dynamic_tesla_if_away(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
    state: Dict[str, Any],
    *,
    log_prefix: str = "Dynamic EV",
) -> bool:
    """Passively release an away Tesla session without touching its charger."""
    params = state.get("params") or {}
    location = await _tesla_vehicle_away_location(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if not location or current_state is not state or not current_state.get("active"):
        return False

    _LOGGER.info(
        "%s leaving %s outside automation scope while away (%s); "
        "releasing the PowerSync session without a charger command",
        log_prefix,
        vehicle_id,
        location,
    )
    await _action_stop_ev_charging_dynamic(
        hass,
        config_entry,
        {
            "vehicle_id": vehicle_id,
            "stop_charging": False,
            "stop_reason": f"vehicle away ({location})",
            "_expected_state": state,
        },
    )
    return True


async def _update_smart_schedule_battery_target_group(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    sessions: list[tuple[str, Dict[str, Any]]],
) -> None:
    """Allocate and apply one atomic battery-target decision for all EVs."""
    plan_tokens = {
        vehicle_id: {
            "state": state,
            "owner_mode": (state.get("params") or {}).get("owner_mode"),
            "ownership": state.get("ownership"),
        }
        for vehicle_id, state in sessions
    }

    def _plan_still_owns_vehicle(vehicle_id: str) -> bool:
        token = plan_tokens[vehicle_id]
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        current_params = (
            current_state.get("params") or {}
            if isinstance(current_state, dict)
            else {}
        )
        return bool(
            token["owner_mode"] == "smart_schedule"
            and current_state is token["state"]
            and current_state.get("active")
            and current_params.get("owner_mode") == "smart_schedule"
            and current_params.get("dynamic_mode", "battery_target")
            == "battery_target"
            and current_params.get("charger_type", "tesla") == "tesla"
            and not current_params.get("no_grid_import", False)
            and not _coerce_positive_int(current_params.get("fixed_charge_amps"))
            and current_state.get("ownership") is token["ownership"]
        )

    def _plan_is_current() -> bool:
        return all(
            _plan_still_owns_vehicle(vehicle_id)
            for vehicle_id, _state in sessions
        )

    if not _plan_is_current():
        return

    for vehicle_id, state in sessions:
        if await _release_dynamic_tesla_if_away(
            hass,
            config_entry,
            entry_id,
            vehicle_id,
            state,
            log_prefix="Smart Schedule",
        ):
            # Rebuild the group on the next timer tick after removing the away
            # vehicle. This keeps the current group decision command-neutral.
            return

    live_status = await _get_tesla_live_status(hass, config_entry)
    if not _plan_is_current():
        _LOGGER.debug(
            "Dynamic EV group: ownership changed while reading site status"
        )
        return
    missing_site_status = not live_status
    if missing_site_status:
        if not any(_smart_paid_grid_share(hass, config_entry, vehicle_id, state["params"])
                   is not None for vehicle_id, state in sessions):
            return
        live_status = {}

    # Refresh each VIN independently after the shared lifecycle/ownership
    # boundary. This lets two simultaneous vehicles follow different active
    # charging sources without allowing a stale group plan to write either car.
    for vehicle_id, state in sessions:
        if not await _refresh_dynamic_tesla_charger_capability(
            hass,
            config_entry,
            entry_id,
            vehicle_id,
            state,
        ):
            return
        if not _plan_is_current():
            return
        await _reconcile_stopped_smart_schedule_tesla(
            hass,
            config_entry,
            vehicle_id,
            state,
        )
        if not _plan_is_current():
            return

    max_grid_limits = []
    for _vehicle_id, state in sessions:
        params = state.get("params") or {}
        max_grid_limits.append(
            await _resolve_max_grid_import_kw(hass, config_entry, params) or 12.5
        )
        if not _plan_is_current():
            return
    max_grid_import_kw = min(max_grid_limits)

    session_ids = {vehicle_id for vehicle_id, _state in sessions}
    group_commanded_kw = sum(
        _dynamic_ev_commanded_power_kw(state) for _vehicle_id, state in sessions
    )
    other_commanded_kw = sum(
        _dynamic_ev_commanded_power_kw(state)
        for vehicle_id, state in _dynamic_ev_state.get(entry_id, {}).items()
        if vehicle_id not in session_ids and state.get("active")
    )
    observed_ev_kw = _live_status_power_kw(live_status, "ev_power")
    commanded_site_ev_kw = group_commanded_kw + other_commanded_kw
    effective_site_ev_kw = (
        min(observed_ev_kw, commanded_site_ev_kw)
        if observed_ev_kw > _ACTIVE_EV_POWER_EPSILON_KW
        else commanded_site_ev_kw
    )

    grid_power_kw = _live_status_power_kw(live_status, "grid_power")
    battery_power_kw = _live_status_power_kw(live_status, "battery_power")
    base_grid_kw = grid_power_kw - effective_site_ev_kw
    site_budget_kw = max(
        0.0,
        max_grid_import_kw - base_grid_kw - other_commanded_kw,
    )

    params_list = [(state.get("params") or {}) for _vehicle_id, state in sessions]
    # Same reservation rule as the single-vehicle path.
    target_battery_charge_kw = _resolve_battery_reservation_kw(
        # A deadline takes priority over a shared discretionary battery reserve.
        reserve_battery_charge=all(
            params.get("reserve_battery_charge", True) for params in params_list
        ),
        session_target_kw=max(
            float(params.get("target_battery_charge_kw", 0) or 0)
            for params in params_list
        ),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=max(
            (
                _coerce_positive_float(params.get("max_battery_charge_rate_kw")) or 0.0
                for params in params_list
            ),
            default=0.0,
        )
        or None,
    )
    try:
        battery_soc = float(live_status.get("battery_soc", 0) or 0)
    except (TypeError, ValueError):
        battery_soc = 0.0
    grid_headroom_kw = max_grid_import_kw - grid_power_kw
    acceptance_learner = sessions[0][1].setdefault(
        "_battery_acceptance_learner",
        {},
    )
    effective_battery_target_kw, acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=battery_power_kw,
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=grid_headroom_kw,
        )
    )

    if effective_battery_target_kw > 0:
        actual_battery_charge_kw = max(0.0, -battery_power_kw)
        effective_group_ev_kw = max(
            0.0,
            effective_site_ev_kw - other_commanded_kw,
        )
        budget_kw = min(
            site_budget_kw,
            max(
                0.0,
                effective_group_ev_kw
                + _battery_target_available_kw(
                    grid_headroom_kw,
                    effective_battery_target_kw,
                    actual_battery_charge_kw,
                    acceptance_learned=acceptance_learned,
                ),
            ),
        )
    elif acceptance_learned:
        budget_kw = site_budget_kw
    else:
        target_battery_power_kw = -target_battery_charge_kw
        battery_deficit_kw = target_battery_power_kw - battery_power_kw
        if battery_deficit_kw > 0.1:
            budget_kw = group_commanded_kw + battery_deficit_kw
        elif battery_deficit_kw < -0.2:
            budget_kw = (
                group_commanded_kw + battery_deficit_kw + grid_headroom_kw
            )
        else:
            budget_kw = group_commanded_kw + grid_headroom_kw
        budget_kw = min(site_budget_kw, max(0.0, budget_kw))

    # Uncapped controllers may claim PV too. Reserve their possible draw
    # before dividing a single measured solar budget among bounded sessions.
    shares = {
        vehicle_id: _smart_paid_grid_share(hass, config_entry, vehicle_id, state["params"])
        for vehicle_id, state in sessions
    }
    unbounded_kw = sum(
        _effective_max_charge_amps(state["params"], hass)
        * state["params"].get("voltage", 240) * state["params"].get("phases", 1) / 1000
        for vehicle_id, state in sessions if shares[vehicle_id] is None
    ) if any(share is not None for share in shares.values()) else 0.0
    live_solar_kw, live_battery_kw = _smart_grid_share_live_sources_kw(live_status, effective_battery_target_kw)
    solar_remaining_kw = max(0.0, live_solar_kw - other_commanded_kw - unbounded_kw)
    battery_remaining_kw = max(0.0, live_battery_kw - other_commanded_kw - unbounded_kw)
    optimizer_ceilings: Dict[str, int] = {}
    for vehicle_id, state in sessions:
        params = state.get("params") or {}
        planned_kw = _optimizer_planned_ev_charge_kw(
            hass, config_entry, vehicle_id, params
        )
        if (
            planned_kw == 0
            and params.get("owner_mode") == "smart_schedule"
            and _smart_schedule_has_fresh_free_grid_authorization(
                config_entry, vehicle_id, hass, params
            )
        ):
            planned_kw = None
        share = shares[vehicle_id]
        if share is not None:
            share_kw, used_solar, used_battery = _smart_grid_share_rate_kw(
                hass, config_entry, share, (solar_remaining_kw, battery_remaining_kw), state
            )
            solar_remaining_kw -= used_solar
            battery_remaining_kw -= used_battery
            planned_kw = share_kw if planned_kw is None else min(planned_kw, share_kw)
        ceiling_amps = _optimizer_ev_ceiling_amps(
            planned_kw,
            voltage=params.get("voltage", 240),
            phases=params.get("phases", 1),
            min_amps=_effective_min_charge_amps(params, hass),
            max_amps=_effective_max_charge_amps(params, hass),
        )
        if ceiling_amps is not None:
            optimizer_ceilings[vehicle_id] = ceiling_amps
    targets = _allocate_dynamic_ev_site_budget(
        sessions,
        budget_kw,
        max_amps_by_vehicle=optimizer_ceilings,
    )
    previous_amps = {
        vehicle_id: int(state.get("current_amps", 0) or 0)
        for vehicle_id, state in sessions
    }
    if missing_site_status:
        # Absent telemetry never authorizes increasing either car's rate.
        targets = {
            vehicle_id: min(previous, optimizer_ceilings.get(vehicle_id, previous))
            if shares[vehicle_id] is not None else previous
            for vehicle_id, previous in previous_amps.items()
        }
    if not _plan_is_current():
        return
    for vehicle_id, state in sessions:
        state["target_amps"] = targets[vehicle_id]
        state.setdefault(
            "charging_started",
            int(state.get("current_amps", 0) or 0) > 0,
        )

    _LOGGER.debug(
        "Dynamic EV group: grid=%.1fkW max=%.1fkW base=%.1fkW "
        "battery_reserve=%.1fkW learned=%s budget=%.1fkW targets=%s",
        grid_power_kw,
        max_grid_import_kw,
        base_grid_kw,
        effective_battery_target_kw,
        acceptance_learned,
        budget_kw,
        targets,
    )

    async def _apply_target(vehicle_id: str, state: Dict[str, Any]) -> bool:
        params = state.get("params") or {}
        current_amps = int(state.get("current_amps", 0) or 0)
        target_amps = targets[vehicle_id]
        if not _plan_still_owns_vehicle(vehicle_id):
            return False
        physical_restart_required = bool(
            state.get("physical_restart_required")
        )
        if (
            current_amps <= 0 < target_amps
            and physical_restart_required
            and not _tesla_dynamic_restart_due(state)
        ):
            state["target_amps"] = current_amps
            return True

        amps_set = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            target_amps,
            params,
        )
        target_amps = _phase_applied_amps(params, target_amps)
        if not _plan_still_owns_vehicle(vehicle_id):
            return False

        success = amps_set
        if (
            amps_set
            and params.get("charger_type", "tesla") == "tesla"
            and current_amps <= 0 < target_amps
        ):
            if physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
            start_params = dict(params)
            start_params["vehicle_vin"] = (
                vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
            )
            start_params["amps"] = target_amps
            success = await _action_start_ev_charging(
                hass,
                config_entry,
                start_params,
                context=None,
            )
            if not _plan_still_owns_vehicle(vehicle_id):
                return False

        if success:
            state["current_amps"] = target_amps
            state["target_amps"] = target_amps
            state["charging_started"] = target_amps > 0
            if current_amps <= 0 < target_amps:
                state["last_start_command_at"] = datetime.now().astimezone()
                state.pop("physical_restart_required", None)
            return True

        if _plan_still_owns_vehicle(vehicle_id):
            state["target_amps"] = current_amps
        return False

    changes = sorted(
        sessions,
        key=lambda item: (item[1].get("priority", 1), item[0]),
    )
    decreases = [
        item
        for item in changes
        if targets[item[0]] < int(item[1].get("current_amps", 0) or 0)
    ]
    increases = [
        item
        for item in changes
        if targets[item[0]] > int(item[1].get("current_amps", 0) or 0)
    ]

    decreases_succeeded = True
    for vehicle_id, state in decreases:
        if not await _apply_target(vehicle_id, state):
            decreases_succeeded = False

    if decreases_succeeded:
        for vehicle_id, state in increases:
            if not await _apply_target(vehicle_id, state):
                break
    elif increases:
        _LOGGER.warning(
            "Dynamic EV group: rate decrease failed; withholding %d increase(s)",
            len(increases),
        )

    # A target is only a reservation for this decision. Do not leave a stale
    # increase behind for another callback after a prerequisite write failed.
    for vehicle_id, state in sessions:
        if (
            _plan_still_owns_vehicle(vehicle_id)
            and int(state.get("current_amps", 0) or 0) != targets[vehicle_id]
        ):
            state["target_amps"] = int(state.get("current_amps", 0) or 0)

    try:
        from .ev_charging_session import get_session_manager

        session_manager = get_session_manager()
        if session_manager:
            import_price, export_price = _get_current_ev_prices(hass, entry_id)
            for vehicle_id, state in sessions:
                params = state.get("params") or {}
                if _session_energy_tracked_by_charger_poll(params):
                    continue
                prior_amps = previous_amps[vehicle_id]
                current_amps = int(state.get("current_amps", 0) or 0)
                if prior_amps > 0 and current_amps <= 0:
                    end_soc_kwargs: dict[str, Any]
                    if params.get("shared_loadpoint_binding"):
                        end_soc_kwargs = _shared_session_end_soc_provenance(
                            hass, config_entry, params
                        )
                    else:
                        end_soc_kwargs = {
                            "end_soc": await _ev_session_soc(hass, config_entry, vehicle_id, params),
                        }
                    await session_manager.end_session(
                        vehicle_id=vehicle_id,
                        reason="battery_target_stop",
                        expected_session_id=state.get("session_id"),
                        **end_soc_kwargs,
                    )
                elif current_amps > 0:
                    power_kw = _dynamic_ev_commanded_power_kw(state)
                    await session_manager.update_session(
                        vehicle_id=vehicle_id,
                        power_kw=power_kw,
                        amps=current_amps,
                        is_solar=_is_ev_charging_from_solar(live_status, power_kw),
                        import_price_cents=import_price,
                        export_price_cents=export_price,
                    )
    except Exception as err:
        _LOGGER.debug("Dynamic EV group: session tracking failed: %s", err)


def _solar_surplus_vehicle_opted_out(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
) -> bool:
    from .ev_ownership import external_control_vehicle_ids_match

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    store = entry_data.get("automation_store")
    stored_data = getattr(store, "_data", {}) or {}
    configs = stored_data.get("vehicle_charging_configs")
    if not configs or not isinstance(configs, list):
        return False
    from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID
    if vehicle_id in (PROFILE_A_ID, PROFILE_B_ID):
        return any(isinstance(config, dict) and config.get("vehicle_id") == vehicle_id
                   and config.get("solar_charging_enabled") is False for config in configs)
    options = {**config_entry.data, **config_entry.options}
    profiles = coalesce_paired_vehicle_configs(
        options, configs, resolve_ble_prefixes(hass, options)
    )
    return any(
        config.get("solar_charging_enabled") is False
        and external_control_vehicle_ids_match(
            hass, config_entry, config.get("vehicle_id"), vehicle_id
        )
        for config in profiles
    )


def _refresh_solar_surplus_runtime_params(
    hass: HomeAssistant,
    entry_id: str,
    params: dict,
) -> dict:
    """Apply the latest persisted Solar Surplus policy to an active session."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    store = entry_data.get("automation_store") if isinstance(entry_data, dict) else None
    stored_data = getattr(store, "_data", {}) or {}
    raw_config = stored_data.get("solar_surplus_config")
    if not isinstance(raw_config, dict):
        return params

    config = normalize_solar_surplus_config(raw_config)
    params.update(
        {
            "household_buffer_kw": config.get("household_buffer_kw", 0.5),
            "surplus_calculation": config.get("surplus_calculation", "grid_based"),
            "sustained_surplus_minutes": config.get("sustained_surplus_minutes", 2),
            "stop_delay_minutes": config.get("stop_delay_minutes", 5),
            "dual_vehicle_strategy": config.get("dual_vehicle_strategy", "priority_first"),
            "allow_parallel_charging": config.get("allow_parallel_charging", False),
            "max_battery_charge_rate_kw": config.get("max_battery_charge_rate_kw", 5.0),
            "max_export_price_cents": get_solar_surplus_max_export_price_cents(config),
        }
    )
    # Smart Solar uses its own consume-floor policy and has no SoC start
    # gate. Do not import the standalone Solar Surplus mode's thresholds.
    if params.get("owner_mode") != "smart_schedule_solar_surplus":
        min_battery_soc = get_solar_surplus_min_battery_soc(config)
        params.update(
            {
                "home_battery_minimum": min_battery_soc,
                "min_battery_soc": min_battery_soc,
                "pause_below_soc": max(0, min_battery_soc - 10),
            }
        )
    return params


def _is_explicit_tesla_vin(vehicle_id: Any) -> bool:
    """Return whether an identifier can safely scope Tesla telemetry/commands."""
    return bool(re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_id or "").upper()))


async def _refresh_dynamic_tesla_charger_capability(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
    state: dict,
) -> bool:
    """Refresh one active VIN's EVSE limit and immediately enforce a lower cap."""
    params = state.get("params") or {}
    if (
        params.get("charger_type") != "tesla"
        or not _is_explicit_tesla_vin(vehicle_id)
    ):
        return True

    active_charger = await _resolve_tesla_active_charger_capability(
        hass,
        config_entry,
        vehicle_id,
        configured_max_amps=_coerce_positive_int(
            params.get(
                "configured_max_charge_amps",
                params.get("max_charge_amps"),
            ),
            32,
        ),
        configured_voltage=_coerce_positive_int(
            params.get("voltage"),
            240,
        )
        or 240,
        configured_phases=(
            params.get("phases") if params.get("phases") in (1, 3) else 1
        ),
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if current_state is not state or not current_state.get("active"):
        return False

    old_max = _coerce_positive_int(params.get("max_charge_amps"), 32) or 32
    new_max = active_charger["max_charge_amps"]
    params.update(
        {
            "max_charge_amps": new_max,
            "max_charge_amps_source": active_charger[
                "max_charge_amps_source"
            ],
            "voltage": active_charger["voltage"],
            "phases": active_charger["phases"],
            "active_charger_association_known": active_charger[
                "association_known"
            ],
            "active_charger_capability_known": active_charger[
                "capability_known"
            ],
            "allow_stale_entity_max_override": bool(
                active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger.get("prefer_vin_scoped_current_control")
            ),
        }
    )
    ev_provider = _get_ev_config(config_entry)["ev_provider"]
    charge_current_entity = await _resolve_tesla_charge_current_entity(
        hass,
        config_entry,
        vehicle_id,
    )
    current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    if current_state is not state or not current_state.get("active"):
        return False
    if charge_current_entity:
        params["tesla_charge_current_entity"] = charge_current_entity
    else:
        params.pop("tesla_charge_current_entity", None)
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        charging_state_entity = await _get_tesla_ev_entity(
            hass,
            r"sensor\..*(charging_state|charging)(?:_\d+)?$",
            vehicle_id,
            warn_on_missing=False,
        )
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is not state or not current_state.get("active"):
            return False
        if charging_state_entity:
            params["tesla_charging_state_entity"] = charging_state_entity
        else:
            params.pop("tesla_charging_state_entity", None)
    else:
        params.pop("tesla_charging_state_entity", None)
    requested_fixed_amps = _coerce_positive_int(
        params.get("requested_fixed_charge_amps", params.get("fixed_charge_amps"))
    )
    if requested_fixed_amps is not None:
        params["requested_fixed_charge_amps"] = requested_fixed_amps
        params["fixed_charge_amps"] = min(new_max, requested_fixed_amps)
    if new_max != old_max:
        _LOGGER.info(
            "Dynamic EV: active charger cap changed %dA -> %dA (%s)",
            old_max,
            new_max,
            active_charger["max_charge_amps_source"],
        )

    current_amps = _coerce_positive_int(state.get("current_amps"), 0) or 0
    if current_amps > new_max:
        success = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            new_max,
            params,
        )
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if current_state is not state or not current_state.get("active"):
            return False
        if success:
            state["current_amps"] = new_max
            state["target_amps"] = min(
                _coerce_positive_int(state.get("target_amps"), new_max) or new_max,
                new_max,
            )

    state["entity_max_rechecked"] = True
    return True


@_decision_trace_scope
@_shared_callback_capability_scope
async def _dynamic_ev_update_surplus(
    hass: HomeAssistant, config_entry: ConfigEntry, entry_id: str, vehicle_id: str,
) -> None:
    """Update Solar and invalidate its previous opportunity on early exits."""
    state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
    original_entry = hass.data.get(DOMAIN, {}).get(entry_id, {})
    original_request = original_entry.get('_shared_opportunity_request')
    token = object()
    if isinstance(state, dict):
        state['_solar_opportunity_cycle'] = token
    try:
        await _dynamic_ev_update_surplus_impl(hass, config_entry, entry_id, vehicle_id)
    finally:
        entry = hass.data.get(DOMAIN, {}).get(entry_id, {})
        request = entry.get('_shared_opportunity_request')
        if (isinstance(state, dict) and state.get('_solar_opportunity_cycle') is token
                and entry is original_entry and request is original_request
                and entry.get('_solar_opportunity_state') is state
                and isinstance(request, dict) and request.get('mode') == 'solar_surplus'):
            from .shared_opportunity import withdraw_opportunity_request
            if withdraw_opportunity_request(entry):
                coordinator = entry.get('optimization_coordinator')
                if coordinator and getattr(coordinator, '_enabled', False):
                    coordinator._schedule_settings_reoptimization()
        if isinstance(state, dict) and state.get('_solar_opportunity_cycle') is token:
            state.pop('_solar_opportunity_cycle', None)


def _running_ev_gap_scope(hass, config_entry, physical, params, state, *, allow_zero_rate=False,
                          require_started=True) -> tuple | None:
    """Identify a running Generic/EVAC lease, not authority to command it."""
    from .ev_ownership import get_ev_ownership
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    charger = params.get("charger_type")
    if (charger, physical) not in {("generic", "generic_ev"), ("sigenergy", "sigenergy_charger")}:
        return None
    if charger == "sigenergy" and params.get("sigenergy_charger_type") != "evac":
        return None
    if (not state.get("active") or (require_started and not state.get("charging_started"))
            or (not allow_zero_rate and state.get("current_amps", 0) <= 0)
            or state.get("paused") or state.get("external_manual_override") or state.get("external_generic_session")
            or state.get("pending_stop") or state.get("handoff_settling") or state.get("stop_outcome")):
        return None
    owner_mode = params.get("owner_mode") or params.get("dynamic_mode")
    lease_id, lease = get_ev_ownership(hass, config_entry, physical)
    if (lease_id != physical or lease is None or lease.get("owner") != "powersync"
            or lease.get("owner_mode") != owner_mode or lease.get("stop_settling")):
        return None
    binding = binding_for_entry(config_entry)
    selection = None
    if binding is not None:
        profile = params.get("active_logical_vehicle_id")
        if (not profile or resolve_active_shared_profile(hass, config_entry) != profile
                or state.get("active_profile_id") != profile or lease.get("active_profile_id") != profile):
            return None
        changed = getattr(hass.states.get(binding.connected_vehicle_entity), "last_changed", None)
        if changed is None:
            return None
        selection = (profile, changed)
    return (id(state), state.get("session_id"), state.get("_shared_pause_generation"), id(lease), owner_mode, selection)


def _running_charger_confirms_availability(
    hass, config_entry, physical, params, state, *, plug_unreadable=False, after_pause=None,
) -> bool:
    """Read exact supported charger draw to retain an existing session only."""
    from ..const import CONF_GENERIC_CHARGER_POWER_ENTITY, CONF_GENERIC_CHARGER_STATUS_ENTITY
    from .shared_loadpoint import canonical_shared_loadpoint_id

    if _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical) is not state:
        return False
    scope = _running_ev_gap_scope(hass, config_entry, physical, params, state,
                                  require_started=after_pause is None)
    if scope is None:
        return False
    selection = scope[-1]
    if selection is not None and canonical_shared_loadpoint_id(config_entry, selection[0]) != physical:
        return False
    if physical == "generic_ev":
        opts = {**config_entry.data, **config_entry.options}
        status_id = opts.get(CONF_GENERIC_CHARGER_STATUS_ENTITY)
        status = hass.states.get(status_id) if status_id else None
        value = str(getattr(status, "state", "") or "").strip().lower()
        if (value in {"off", "available", "disconnected", "not_plugged_in", "unplugged", "fault", "faulted"}
                or (plug_unreadable and value not in {"", "unknown", "unavailable"})):
            return False
        power_id = opts.get(CONF_GENERIC_CHARGER_POWER_ENTITY)
        sample = hass.states.get(power_id) if power_id else None
        unit = str((getattr(sample, "attributes", {}) or {}).get("unit_of_measurement") or "").strip().lower()
        if unit not in {"w", "kw"}:
            return False
        power_kw, valid_power = _power_state_kw_reading(sample)
        observed_at = getattr(sample, "last_reported", None)
    else:
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        sample = entry_data.get("observed_sigenergy_charger_state")
        if (getattr(sample, "charger_type", None) != "evac" or getattr(sample, "status", None) not in {"c1", "c2"}
                or getattr(sample, "is_connected", None) is not True or getattr(sample, "is_charging", None) is not True):
            return False
        try:
            power_kw = float(getattr(sample, "power_kw", None))
        except (TypeError, ValueError, OverflowError):
            return False
        valid_power = math.isfinite(power_kw)
        observed_at = entry_data.get("observed_sigenergy_charger_state_at")
    return (valid_power and power_kw > _GENERIC_ACTIVE_POWER_EPSILON_KW
            and is_current_ev_power_observation(observed_at)
            and (after_pause is None or _datetime_is_after(observed_at, after_pause))
            and (selection is None or _datetime_is_after(observed_at, selection[1])))


def _shared_smart_pause_without_draw(hass, config_entry, profile):
    """A settled pause retains control but is not physical charging."""
    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile

    physical = canonical_shared_loadpoint_id(config_entry, profile)
    if not physical:
        return False
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical) or {}
    pause = runtime.get("_shared_confirmed_pause")
    params = runtime.get("params") or {}
    if (not pause or not runtime.get("active") or runtime.get("active_profile_id") != profile
            or owner_family(params.get("owner_mode")) != "smart_schedule"
            or resolve_active_shared_profile(hass, config_entry) != profile):
        return False
    observed_at, paused_lease, session = pause
    lease_id, lease = get_ev_ownership(hass, config_entry, physical)
    if (lease_id != physical or not lease or lease is not paused_lease or lease.get("session_id") != session
            or runtime.get("session_id") != session or lease.get("owner") != "powersync"
            or lease.get("active_profile_id") != profile or lease.get("owner_mode") != params.get("owner_mode")):
        return False
    return bool(runtime.get("_shared_start_waiting")) or not _running_charger_confirms_availability(
        hass, config_entry, physical, params, runtime, after_pause=observed_at,
    )


def _hold_smart_while_solar_pending(hass, entry, physical, live, candidate=None):
    """Briefly retain an already solar-fed Smart load for an eligible Solar request."""
    from .ev_ownership import get_ev_ownership, manual_stop_hold_reason, owner_family
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    from .shared_opportunity import shared_arbitration_request_matches
    from ..solar_surplus_config import get_stored_solar_surplus_config, solar_surplus_price_allows_charging

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical) or {}
    params = runtime.get("params") or {}
    coordinator = data.get("optimization_coordinator")
    request = data.get("_shared_opportunity_request") or {}
    profile = params.get("active_logical_vehicle_id")
    binding = binding_for_entry(entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    _, lease = get_ev_ownership(hass, entry, physical)
    hold = runtime.get("_smart_yield_solar_hold")
    solar_settings = get_stored_solar_surplus_config(data)
    saved = getattr(data.get("automation_store"), "_data", {}) or {}
    solar_policy = entry.options.get("solar_opportunistic_policy", entry.data.get("solar_opportunistic_policy", "surplus"))
    adopted = getattr(coordinator, "_adopted_shared_opportunity", None) or {}
    schedule = getattr(coordinator, "_current_schedule", None)
    amps, session = runtime.get("current_amps", 0), runtime.get("session_id")
    if (not getattr(coordinator, "_enabled", False) or not isinstance(live, dict)
            or not session or not runtime.get("active") or not runtime.get("charging_started") or runtime.get("paused")
            or not lease or lease.get("owner") != "powersync" or lease.get("session_id") != session
            or lease.get("active_profile_id") != profile or lease.get("owner_mode") != params.get("owner_mode")
            or owner_family(params.get("owner_mode")) != "smart_schedule"
            or _shared_smart_intent(hass, entry, physical, params) is not False
            or profile != resolve_active_shared_profile(hass, entry) or request.get("mode") != "solar_surplus"
            or not shared_arbitration_request_matches(request, now=dt_util.now(), profile=profile,
                selection_changed=getattr(selector, "last_changed", None), price=get_automation_import_price(data), stored=saved)
            or lease.get("stop_settling") or is_shared_stop_fenced(hass, entry, physical)
            or manual_stop_hold_reason(hass, entry, physical) or runtime.get("external_manual_override")
            or runtime.get("stop_outcome") or runtime.get("_zero_export_active_retest") or _has_pending_sigen_limit(runtime)
            or getattr(data.get("solar_ev_headroom"), "lease", None) or live.get("ac_production_curtailed")
            or not solar_settings.get("enabled") or solar_policy != request.get("solar_opportunistic_policy")
            or (candidate is None and hold is None)):
        return False
    if hold and (hold["lease"] is not lease or hold["request"] is not request or hold["session"] != session
                 or hold["params"] is not params
                 or hold["amps"] != amps or time.monotonic() >= hold["deadline"]):
        return False  # No renewal on re-evaluation, rate change, or request replacement.
    if candidate is not None and not candidate.get("eligible"):
        return False
    incoming = candidate["params"] if candidate is not None else (hold or {}).get("incoming", {})
    if (_phase_load_management_applies(hass, entry, incoming)
            or (not _shared_solar_uses_joint_plan(hass, entry, physical, incoming)
                and not solar_surplus_price_allows_charging(_get_current_ev_export_price(hass, entry.entry_id), incoming))):
        return False
    # A fresh adoption, including an economic zero, ends a provisional wait.
    # If a viable Solar result appeared between planner ticks, hold only a
    # rate that already fits it until the planner transfers the same session.
    if adopted.get("request") is request and adopted.get("schedule_updated") == getattr(schedule, "last_updated", None):
        bound = {**incoming, "owner_mode": "solar_surplus", "_opportunity_generation": request.get("generation")}
        if (not hold or not _shared_opportunity_handover_adopted(hass, entry, physical, bound)
                or (_shared_opportunity_ceiling_amps(hass, entry, physical, bound) or 0) < amps):
            return False
    elif hold:
        updated = getattr(schedule, "last_updated", None)
        if schedule is not hold["schedule"] and isinstance(updated, datetime) and updated >= request["decided_at"]:
            return False  # A newer commitment that did not adopt this request.

    site_at = live.get("site_measured_at") or live.get("site_observed_at")
    if not is_current_ev_power_observation(site_at, max_age=timedelta(seconds=30)):
        return False
    if physical == "generic_ev":
        from .shared_loadpoint import shared_physical_charger_fields
        fields = shared_physical_charger_fields(entry)
        power = hass.states.get(fields.get("charger_power_entity"))
        kw, valid = _power_state_kw_reading(power)
        draw_at = getattr(power, "last_reported", None)
    else:
        kw = _evac_meter_kw_at_site_sample(live)
        valid = kw is not None
        draw_at = live.get("evac_site_observed_at")
    if (not valid or kw is None or kw <= .05 or not isinstance(site_at, datetime)
            or not isinstance(draw_at, datetime) or abs((draw_at - site_at).total_seconds()) > 5
            or not is_current_ev_power_observation(draw_at, max_age=timedelta(seconds=30))):
        return False
    try:
        voltage, phases = incoming["voltage"], incoming["phases"]
        commanded_kw = amps * voltage * phases / 1000
        if not request["min_power_kw"] <= commanded_kw <= request["power_kw"] or kw > commanded_kw + .1:
            return False
        grid, battery, pv = (live[key] for key in ("grid_power", "battery_power", "solar_power"))
        load = live.get("site_load_power")
        if load is None and live.get("home_load_basis", "includes_ev") == "includes_ev":
            load = live.get("load_power")
        if not isinstance(load, (int, float)):
            return False
        if (not all(type(w) in (float, int) and math.isfinite(w) for w in (grid, battery, pv, load))
                or grid > 100 or battery > 50 or load < kw * 1000 - 100 or abs(pv + grid + battery - load) > 150):
            return False
        soc = live.get("battery_soc")
        if not isinstance(soc, (float, int)) or isinstance(soc, bool) or not request["battery_floor_soc"] * 100 <= soc <= 100:
            return False  # Do not assume a parallel-start exception is still valid.
        reserve = max(0., -battery / 1000, _optimizer_planned_battery_charge_kw(hass, entry) or 0.,
                      request.get("solar_battery_reserve_kw", 0.))
        pv_kw, _ = _smart_grid_share_live_sources_kw(live, reserve, ev_kw_at_sample=kw)
        if pv_kw < kw + get_household_buffer_kw(incoming) - .1:
            return False
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False
    if hold is None:
        runtime["_smart_yield_solar_hold"] = {"lease": lease, "session": session, "amps": amps, "request": request,
            "params": params, "schedule": schedule, "incoming": incoming, "deadline": time.monotonic() + 60}
        runtime["_shared_pause_generation"] = runtime.get("_shared_pause_generation", 0) + 1
    return True


def _shared_smart_solar_rollover_hold(hass, entry, physical, runtime, live):
    """Retain only the exact measured Smart Solar load while its next solve is late."""
    from ..const import CONF_GENERIC_CHARGER_POWER_ENTITY
    from .ev_charging_planner import ChargingPriority, _plan_policy_weekday, get_auto_schedule_executor
    from .ev_ownership import get_ev_ownership, manual_stop_hold_reason
    from .live_status import known_home_battery_soc
    from .shared_loadpoint import resolve_shared_profile_soc
    from ..solar_surplus_config import get_stored_solar_surplus_config, solar_surplus_price_allows_charging

    params = runtime.get("params") or {}
    profile = params.get("active_logical_vehicle_id")
    if (not isinstance(profile, str) or not params.get("shared_loadpoint_binding")
            or params.get("owner_mode") != "smart_schedule_solar_surplus"):
        return False
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = data.get("optimization_coordinator")
    schedule = getattr(coordinator, "_current_schedule", None)
    rows = getattr(schedule, "actions", None) or ()
    if not getattr(coordinator, "_enabled", False) or len(rows) < 2:
        return False
    now = dt_util.now()
    updated = getattr(schedule, "last_updated", None)
    record = (getattr(coordinator, "_adopted_smart_handover", None) or {}).get(profile) or {}
    start, boundary = (getattr(row, "timestamp", None) for row in rows[:2])
    if (not isinstance(start, datetime) or not isinstance(boundary, datetime)
            or not isinstance(updated, datetime) or record.get("schedule_updated") != updated
            or getattr(coordinator, "_last_ev_charge_schedule_updated", None) != updated
            or not (start.timestamp() <= updated.timestamp() < boundary.timestamp())
            or not 0 <= now.timestamp() - boundary.timestamp() < min(300, boundary.timestamp() - start.timestamp())
            or (record.get("sources_by_slot") or ())[:1] != ("solar_surplus",)):
        return False  # A fresh commitment, including zero, always wins.
    scope = _running_ev_gap_scope(hass, entry, physical, params, runtime)
    lease = get_ev_ownership(hass, entry, physical)[1]
    if (not scope or scope[-1] != (profile, record.get("selector_changed"))
            or not lease or not runtime.get("session_id") or runtime["session_id"] != lease.get("session_id")
            or manual_stop_hold_reason(hass, entry, physical) or _has_pending_sigen_limit(runtime)
            or _phase_load_management_applies(hass, entry, params)
            or runtime.get("_policy_input_gaps") or runtime.get("_zero_export_active_retest")
            or data.get("solar_ev_load_probe") or getattr(data.get("solar_ev_headroom"), "lease", None)
            or not _running_charger_confirms_availability(hass, entry, physical, params, runtime)):
        return False
    executor = get_auto_schedule_executor()
    if executor is None or executor.config_entry is not entry:
        return False
    settings, state = executor.get_settings(profile), executor.get_state(profile)
    draft = state.current_plan
    old_input = record.get("input_plan")
    if (not settings.enabled or state.settings_write_pending or draft is None or old_input is None
            or old_input.settings_revision != state.settings_revision
            or executor.get_execution_plan(profile, state) is not record.get("plan")):
        return False
    # Require an actual solar window in the current draft, not merely generic
    # eligibility or an old future opportunity row in the optimiser schedule.
    def within_solar_window(window):
        try:
            return (window.source == "solar_surplus"
                    and datetime.fromisoformat(window.start_time).timestamp() <= now.timestamp()
                    < datetime.fromisoformat(window.end_time).timestamp())
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    ev_soc = resolve_shared_profile_soc(hass, entry, profile)
    home_soc = known_home_battery_soc(live)
    weekday = now.weekday()
    floor = settings.get_effective_consume_battery_level(weekday)
    if (ev_soc is None or ev_soc.value >= settings.target_soc or home_soc is None
            or (floor > 0 and home_soc <= floor and settings.get_effective_stop_at_battery_floor(weekday))
            or not any(within_solar_window(window) for window in draft.windows)):
        return False
    if not solar_surplus_price_allows_charging(
        _get_current_ev_export_price(hass, entry.entry_id), get_stored_solar_surplus_config(data),
        deadline_override=settings.get_effective_priority(_plan_policy_weekday(draft, weekday)) == ChargingPriority.TIME_CRITICAL,
    ):
        return False
    site_at = live.get("site_measured_at") or live.get("site_observed_at")
    if physical == "generic_ev":
        meter = entry.options.get(CONF_GENERIC_CHARGER_POWER_ENTITY, entry.data.get(CONF_GENERIC_CHARGER_POWER_ENTITY))
        sample = hass.states.get(meter) if meter else None
        draw_kw, usable = _power_state_kw_reading(sample)
        draw_at = getattr(sample, "last_reported", None)
    else:
        draw_kw = _evac_meter_kw_at_site_sample(live)
        usable = draw_kw is not None
        draw_at = live.get("evac_site_observed_at")
    if (not usable or draw_kw is None or draw_kw <= .05
            or not isinstance(draw_at, datetime) or not isinstance(site_at, datetime)
            or not is_current_ev_power_observation(draw_at, max_age=timedelta(seconds=30))
            or not is_current_ev_power_observation(site_at, max_age=timedelta(seconds=30))
            or abs((draw_at - site_at).total_seconds()) > 5):
        return False
    try:
        sources = coordinator._last_ev_source_by_vehicle_w[profile]
        grid, battery, pv = live["grid_power"], live["battery_power"], live["solar_power"]
        load = live.get("site_load_power")
        if load is None and live.get("home_load_basis", "includes_ev") == "includes_ev":
            load = live.get("load_power")
        if not isinstance(load, (int, float)) or isinstance(load, bool) or not math.isfinite(load):
            return False
        if (sources["solar"][0] + 100 < draw_kw * 1000 or sources["grid"][0] > 1 or sources["battery"][0] > 1
                or not all(type(value) in (int, float) and math.isfinite(value) for value in (grid, battery, pv))
                or grid > 100 or battery > 50 or load < draw_kw * 1000 - 100
                or abs(pv + grid + battery - load) > 150):
            return False
        battery_charge_kw = max(0.0, -battery / 1000)
        method = params.get("surplus_calculation", "grid_based")
        reserve_kw = _parallel_battery_reserve_kw(live, params, method, battery_charge_kw, site_data=data)
        if method == "direct":
            reserve_kw += battery_charge_kw
        pv_kw, _ = _smart_grid_share_live_sources_kw(live, reserve_kw, ev_kw_at_sample=draw_kw)
        return (pv_kw >= draw_kw + get_household_buffer_kw(params) - .1
                and params.get("min_charge_amps", 6) <= runtime.get("current_amps", 0) <= params.get("max_charge_amps", 32))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return False


def _smart_solar_discovery_grant(hass, entry, physical, params, live, *, require_intent):
    """Return the exact Smart Solar settlement ceiling, not permission to ramp."""
    from .ev_charging_planner import _ha_local_now_naive, get_auto_schedule_executor
    from .ev_ownership import get_ev_ownership, manual_stop_hold_reason
    from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile

    profile = params.get("active_logical_vehicle_id")
    if (not profile or resolve_active_shared_profile(hass, entry) != profile
            or physical != canonical_shared_loadpoint_id(entry, profile)
            or params.get("owner_mode") != "smart_schedule_solar_surplus"
            or params.get("no_grid_import") or params.get("no_battery_discharge")
            or live.get("native_zero_export") is not True or live.get("ac_production_curtailed")
            or not is_current_ev_power_observation(live.get("evac_plant_observed_at"), max_age=timedelta(seconds=30))
            or manual_stop_hold_reason(hass, entry, physical) or is_shared_stop_fenced(hass, entry, physical)):
        return None
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    production = data.get("solar_production_stop") or {}
    if (data.get("solar_ev_headroom") is None or production.get("restore_required")
            or production.get("state", "normal") not in {"normal", "protection_limited"}
            or data.get("inverter_last_state") == "curtailed"):
        return None
    _, lease = get_ev_ownership(hass, entry, physical)
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical)
    if ((lease and (lease.get("owner") != "powersync" or lease.get("owner_mode") != params["owner_mode"]
                    or lease.get("active_profile_id") != profile or lease.get("stop_settling")))
            or (not require_intent and runtime and (runtime.get("charging_started") or runtime.get("current_amps", 0) > 0))
            or (require_intent and _shared_smart_intent(hass, entry, physical, params) is not True)):
        return None
    executor = get_auto_schedule_executor()
    if (executor is None or executor.config_entry is not entry or not executor.get_settings(profile).enabled
            or executor.planner._is_grid_charging_blocked_at(_ha_local_now_naive())):
        return None
    slot = _optimizer_ev_slot(hass, entry, physical, params)
    if slot is None or not _shared_smart_handover_adopted(hass, entry, physical, params):
        return None
    coordinator, _, index, power_kw = slot
    try:
        sources = coordinator._last_ev_source_by_vehicle_w[profile]
        solar, grid, battery = (sources[key][index] for key in ("solar", "grid", "battery"))
        if (not all(type(value) in (int, float) and math.isfinite(value) for value in (solar, grid, battery))
                or grid > 1. or battery > 1. or abs(solar - power_kw * 1000) > 1.):
            return None
        cap = _optimizer_ev_ceiling_amps(power_kw, voltage=params["voltage"], phases=params["phases"],
                                         min_amps=params["min_charge_amps"], max_amps=params["max_charge_amps"])
        return cap or None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None


async def _shared_zero_export_idle_trial(
    hass, entry, physical, state, params, live, headroom, *, minimum, maximum,
    watts_per_amp, owned_power_kw, owned_power_available, reserve_kw,
):
    """Use the existing finite headroom lease, but never open the export limit."""
    from .ev_ownership import get_ev_ownership, manual_stop_hold_reason
    from .live_status import _native_zero_export, coordinator_data_to_ev_live_status
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    from ..solar_ev_headroom import candidate_token, usable_discovery_sample
    from ..solar_surplus_config import get_stored_solar_surplus_config

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    lease = get_ev_ownership(hass, entry, physical)[1]
    profile = params.get("active_logical_vehicle_id")
    binding = binding_for_entry(entry)
    if binding is None or lease is None or not state.get("session_id"):
        return
    selector = getattr(hass.states.get(binding.connected_vehicle_entity), "last_changed", None)
    site = data.get("sigenergy_coordinator")
    if not selector or site is None:
        return
    settings = dict(get_stored_solar_surplus_config(data))
    smart_trial = params.get("owner_mode") == "smart_schedule_solar_surplus"
    mode = "smart_schedule_solar_surplus" if smart_trial else "solar_surplus"
    min_soc = (params.get("pause_below_soc", 0) if params.get("stop_at_battery_floor") else 0) if smart_trial else (
        get_solar_surplus_min_battery_soc(settings))
    charger_binding = _shared_stop_binding_snapshot(entry)
    signature = candidate_token(state)
    own = (physical, state, signature)
    probe = headroom.lease

    def current_policy():
        # This is a bounded physical measurement, not a tariff-based grant.
        # Revalidate ordinary charging separately once the sources settle.
        latest_site = getattr(site, "data", {}) or {}
        soc = latest_site.get("battery_level")
        production = data.get("solar_production_stop") or {}
        return bool(hass.data.get(DOMAIN, {}).get(entry.entry_id) is data
            and _dynamic_ev_state.get(entry.entry_id, {}).get(physical) is state
            and state.get("params") is params and state.get("active") and not state.get("paused")
            and candidate_token(state) == signature and get_ev_ownership(hass, entry, physical)[1] is lease
            and lease.get("owner") == "powersync" and lease.get("owner_mode") == mode
            and lease.get("session_id") == state.get("session_id") and lease.get("active_profile_id") == profile
            and not state.get("external_manual_override") and not state.get("transport_recovery_pending")
            and _shared_stop_binding_snapshot(entry) == charger_binding
            and resolve_active_shared_profile(hass, entry) == profile
            and getattr(hass.states.get(binding.connected_vehicle_entity), "last_changed", None) == selector
            and (smart_trial or (settings.get("enabled", False) and get_stored_solar_surplus_config(data) == settings))
            and not production.get("restore_required")
            and production.get("state", "normal") not in {"stop_pending", "limit_confirmed", "external_control", "control_error"}
            and data.get("inverter_last_state") != "curtailed" and not live.get("ac_production_curtailed")
            and not params.get("no_grid_import") and not params.get("no_battery_discharge")
            and getattr(site, "last_update_success", False) and _native_zero_export(latest_site)
            and isinstance(soc, (float, int)) and not isinstance(soc, bool) and min_soc <= soc <= 100
            and is_current_ev_power_observation(latest_site.get("evac_plant_observed_at"), max_age=timedelta(seconds=30))
            and not manual_stop_hold_reason(hass, entry, physical) and not is_shared_stop_fenced(hass, entry, physical)
            and ((_smart_solar_discovery_grant(hass, entry, physical, params,
                  coordinator_data_to_ev_live_status(latest_site), require_intent=True) is not None)
                 if smart_trial else (_shared_smart_intent(hass, entry, physical, params) is not True
                                      and _shared_solar_discovery_allowed_at_zero(hass, entry, physical, params)))
            and not data.get("_shared_solar_rollover"))

    if probe and probe.get("load_only"):
        if probe["candidate"][0] != physical or probe["candidate"][1] is not state:
            return
        if (not headroom.trial_is_current() or not probe.get("policy", lambda: False)()
                or not current_policy() or live.get("native_zero_export") is not True):
            await headroom.expire(probe)
            return
        if not probe.get("attempt_finished"):
            return
        settled = probe.get("commanded_at")
        last_write = probe.get("reduced_at") or settled
        at = live.get("evac_plant_observed_at")
        if (not isinstance(last_write, datetime) or not isinstance(at, datetime)
                or at < last_write + timedelta(seconds=15) or not owned_power_available):
            return
        if params.get("charger_type") == "generic":
            paired = _generic_evac_boost_observation(hass, entry, params, after=last_write)
            paired_w = paired[1] * 1000 if paired is not None and paired[0].get("evac_plant_observed_at") == at else None
        else:
            paired_w = live.get("evac_power_at_site_sample") if at == live.get("evac_site_observed_at") else None
        from ..solar_ev_headroom import active_load_retest_sample
        sample = active_load_retest_sample(live, at, datetime.now(dt_timezone.utc), paired_w, owned_power_kw)
        if sample is None:
            return  # Unknown/no uptake is not proof of hidden PV; timer bounds the trial.
        _, draw_w, pv_w, home_w = sample
        battery_w, grid_w = live.get("battery_power"), live.get("grid_power")
        if any(type(w) not in (float, int) or not math.isfinite(w) for w in (battery_w, grid_w)):
            return
        planned_kw = _optimizer_planned_battery_charge_kw(hass, entry) or 0
        protected_w = max(probe["protected_battery_w"], reserve_kw * 1000, planned_kw * 1000)
        deficit_w = max(0, protected_w + battery_w)
        buffer_w = 1000 * get_household_buffer_kw(params)
        sustainable_w = pv_w - home_w - max(protected_w, -battery_w) - buffer_w
        if probe.get("reduced_at") and (deficit_w > 50 or battery_w > 50):
            await headroom.expire(probe)
            return
        # The initial trial credits no more solar than was actually exposed.
        # After a verified reduction, a measured sustainable operating point
        # does not need to be divided by nominal voltage again (#6 ratchet).
        balanced = (grid_w <= 100 and battery_w <= 50 and deficit_w <= 50
                    and sustainable_w + buffer_w >= draw_w - 100)
        if probe.get("reduced_at") and balanced:
            safe_amps = state["current_amps"]
        else:
            safe_amps = min(state["current_amps"], math.floor(max(0, min(draw_w, sustainable_w)) / watts_per_amp))
        if safe_amps < minimum:
            await headroom.expire(probe)
            return
        state["charging_started"] = True  # Only the paired, advancing physical observation.
        request = data.get("_shared_opportunity_request") or {}
        bound_params = (params if smart_trial else {**params, "_opportunity_generation": request.get("generation")})

        def settlement_cap():
            if smart_trial:
                return _smart_solar_discovery_grant(hass, entry, physical, params, live, require_intent=True)
            return _shared_opportunity_ceiling_amps(hass, entry, physical, bound_params) if request else None

        granted = settlement_cap()
        if smart_trial and (granted is None or granted < minimum):
            await headroom.expire(probe)
            return
        if granted is not None and granted >= minimum:
            safe_amps = min(safe_amps, granted)
        if safe_amps < state["current_amps"]:
            # Keep the full-power deadline until the lower setting is read back.
            after = {**params, "_exact_runtime_rate_params": params, "_solar_reduction_only": True,
                     "_unmodeled_solar_write_ready": lambda: current_policy() and headroom.trial_is_current()}
            after.pop("_opportunity_generation", None)
            if await _set_vehicle_amps(hass, entry, physical, safe_amps, after) and current_policy():
                state["current_amps"] = state["target_amps"] = _phase_applied_amps(after, safe_amps)
                probe["reduced_at"] = datetime.now(dt_timezone.utc)
                # A single reduced-rate verification window; never renew it.
                if not probe.get("load_settling") and not await headroom.await_load_settlement(probe, current_policy):
                    await headroom.expire(probe)
            else:
                await headroom.expire(probe)
            return  # Verify the new operating point before turning a trial into normal charging.

        def ordinary_solar_ready():
            grant = settlement_cap()
            return (balanced and current_policy() and grant is not None
                    and (smart_trial or _shared_opportunity_handover_adopted(hass, entry, physical, bound_params))
                    and minimum <= state["current_amps"] <= min(grant, safe_amps))
        if not balanced:
            await headroom.expire(probe)
            return
        if await headroom.accept_load_trial(probe, ordinary_solar_ready):
            if ordinary_solar_ready():
                state["params"] = bound_params
                state["_shared_pause_generation"] = state.get("_shared_pause_generation", 0) + 1
            elif get_ev_ownership(hass, entry, physical)[1] is lease:
                await _set_vehicle_amps(hass, entry, physical, 0, params)
        elif current_policy():
            if (granted is not None and granted < minimum
                    and _shared_opportunity_handover_adopted(hass, entry, physical, bound_params, allow_zero=True)):
                await headroom.expire(probe)
            else:
                await headroom.await_load_plan(probe, lambda: current_policy() and balanced)
        return

    if probe is not None or not current_policy() or not owned_power_available or owned_power_kw > 0.05:
        return
    # Require the exact bound meter and a paired, at-rest site sample. For
    # Generic, a switch and a controllable limit are required for this test.
    if params.get("charger_type") == "generic":
        paired = _generic_evac_boost_observation(hass, entry, params)
        if paired is None or paired[1] > 0.05 or not _generic_start_feedback_configured(params):
            return
    elif (live.get("evac_site_observed_at") != live.get("evac_plant_observed_at")
          or type(live.get("evac_power_at_site_sample")) not in (int, float)
          or not 0 <= live["evac_power_at_site_sample"] <= 50):
        return
    if not usable_discovery_sample({**live, "site_observed_at": live.get("evac_plant_observed_at")}, min_soc=min_soc):
        return
    if await _is_vehicle_charge_complete(hass, physical, params.get("tesla_charging_state_entity")):
        return
    import_kw = await _resolve_max_grid_import_kw(hass, entry, params)
    if not current_policy() or import_kw is None or not math.isfinite(import_kw):
        return
    amps = min(maximum, math.floor(max(0, import_kw * 1000 - max(0, live["grid_power"])) / watts_per_amp))
    protected_battery_w = max(-live["battery_power"], reserve_kw * 1000,
                              (_optimizer_planned_battery_charge_kw(hass, entry) or 0) * 1000)
    if amps < minimum or not await headroom.request(own, live, load_only=True, load_min_soc=min_soc):
        return
    probe = headroom.lease
    if probe is None or not current_policy():
        await headroom.expire(probe)
        return
    probe["policy"] = current_policy
    # A replan caused by the experimental EV demand must not retroactively
    # count the battery's previous allocation as newly discovered solar.
    probe["protected_battery_w"] = protected_battery_w
    if not await headroom.command_started(own, amps * watts_per_amp / 1000):
        await headroom.expire(probe)
        return

    def authorize():
        return current_policy() and headroom.lease is probe and headroom.trial_is_current()

    experimental = {**params, "_exact_runtime_rate_params": params, "_unmodeled_solar_write_ready": authorize,
                    "_shared_solar_load_trial": True}
    experimental.pop("_opportunity_generation", None)  # No ordinary plan authority for the pulse.
    try:
        success = authorize() and await _set_vehicle_amps(hass, entry, physical, amps, experimental)
    finally:
        probe["attempt_finished"] = True
    if success and authorize():
        state["current_amps"] = state["target_amps"] = _phase_applied_amps(experimental, amps)
    else:
        await headroom.expire(probe)


def _active_solar_retest_grant_params(params, request):
    if (isinstance(request, dict) and request.get("generation")
            and request.get("profile") == params.get("active_logical_vehicle_id")
            and (request.get("mode") == "solar_surplus" or request.get("economic_solar") is not None)):
        return {**params, "_opportunity_generation": request["generation"]}
    return None


def _active_solar_retest_rate_verifiable(hass, params, state):
    if not _active_shared_sigen_limit(hass, params, state):
        return False
    switch = params.get("charger_switch_entity") if params.get("charger_type") == "generic" else None
    return not switch or (getattr(hass.states.get(switch), "state", None) == "on"
                          and not _generic_switch_needs_reset(hass, switch))


async def _expire_active_solar_retest_without_site_status(hass, entry, physical, state, params):
    """Close an expired experimental step even without a new site snapshot."""
    retest = state.get("_zero_export_active_retest")
    if not retest or time.monotonic() < retest["deadline"]:
        return

    from .ev_ownership import get_ev_ownership, manual_stop_hold_reason, update_ev_ownership_details

    lease, session, baseline = retest["lease"], retest["session"], retest["amps"]
    profile = params.get("active_logical_vehicle_id")
    mode = params.get("owner_mode")

    def still_owns_trial():
        lease_id, current_lease = get_ev_ownership(hass, entry, physical)
        return (lease_id == physical and current_lease is lease and lease.get("owner") == "powersync"
                and mode in {"solar_surplus", "smart_schedule_solar_surplus"}
                and lease.get("owner_mode") == mode and lease.get("session_id") == session
                and lease.get("active_profile_id") == profile == state.get("active_profile_id")
                and _dynamic_ev_state.get(entry.entry_id, {}).get(physical) is state
                and state.get("active") and state.get("params") is params and state.get("session_id") == session
                and state.get("_zero_export_active_retest") is retest and not state.get("external_manual_override")
                and not state.get("pending_stop") and not is_shared_stop_fenced(hass, entry, physical))

    if not still_owns_trial():
        return
    if state.get("current_amps", 0) <= baseline and not _has_pending_sigen_limit(state):
        state.pop("_zero_export_active_retest", None)
        return

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    request = data.get("_shared_opportunity_request")
    granted = _active_solar_retest_grant_params(params, request) if mode == "solar_surplus" else None
    cap = _shared_opportunity_ceiling_amps(hass, entry, physical, granted) if granted else None
    amps = min(baseline, cap) if cap is not None else 0

    def rollback_ready():
        # Without plant telemetry, only give back the test increment under an
        # existing grant. Never treat the outage as new charging authority.
        wake = _pre_charge_wake_entity(params) if params.get("charger_type") == "generic" else None
        return (still_owns_trial() and not manual_stop_hold_reason(hass, entry, physical)
                and (not wake or params.get(PRE_CHARGE_WAKE_DONE_KEY) == wake)
                and _active_solar_retest_rate_verifiable(hass, params, state)
                and data.get("_shared_opportunity_request") is request
                and _shared_opportunity_handover_adopted(hass, entry, physical, granted)
                and (_shared_opportunity_ceiling_amps(hass, entry, physical, granted) or 0) >= amps)

    if granted is not None and amps >= params.get("min_charge_amps", 6) and rollback_ready():
        rollback = {**granted, "_exact_runtime_rate_params": params, "_unmodeled_solar_write_ready": rollback_ready}
        try:
            verified = await _set_vehicle_amps(hass, entry, physical, amps, rollback)
        except Exception:
            _LOGGER.debug("Active Solar test rollback failed during site telemetry loss", exc_info=True)
        else:
            applied = rollback.get("_phase_load_management_applied_amps")
            if verified and applied is not None and 0 < applied <= amps and still_owns_trial():
                state["current_amps"] = state["target_amps"] = applied
                state.pop("_zero_export_active_retest", None)
                state["reason"] = "Active Solar test restored its rate without site telemetry"
                state["ownership"] = update_ev_ownership_details(hass, entry, physical, last_commanded_amps=applied)
                return

    if still_owns_trial():
        state["reason"] = "Active Solar test expired without a verified rate restore"
        await _set_vehicle_amps(hass, entry, physical, 0, params, expected_pause_lease=lease)


async def _dynamic_ev_update_surplus_impl(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str,
) -> None:
    """
    Solar surplus mode update - adjusts EV charging amps based on available solar surplus.

    This mode prioritizes battery SoC and only charges the EV when there's excess solar
    that would otherwise be exported to the grid.
    """
    vehicles = _dynamic_ev_state.get(entry_id, {})
    state = vehicles.get(vehicle_id)
    if not state or not state.get("active") or state.get("pending_stop"):
        return
    callback_generation = state.get("_shared_pause_generation", 0)

    def _session_was_replaced(stage: str) -> bool:
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if (current_state is state and current_state.get("active")
                and not current_state.get("pending_stop")
                and current_state.get("_shared_pause_generation", 0) == callback_generation):
            return False
        _LOGGER.debug(
            "Solar surplus EV: Session changed during %s for %s; "
            "discarding stale update",
            stage,
            vehicle_id,
        )
        return True

    from .ev_ownership import owner_family

    params = state.get("params", {})
    if (
        owner_family(params.get("owner_mode") or params.get("dynamic_mode"))
        == "solar_surplus"
        and _solar_surplus_vehicle_opted_out(
            hass, config_entry, params.get("active_logical_vehicle_id") or vehicle_id
        )
    ):
        await _action_stop_ev_charging_dynamic(
            hass,
            config_entry,
            {
                **params,
                "vehicle_id": vehicle_id,
                "stop_charging": True,
                "stop_reason": "Solar Surplus disabled for this vehicle",
                "_expected_state": state,
            },
        )
        return
    params = _refresh_solar_surplus_runtime_params(hass, entry_id, params)
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    state["params"] = params

    if await _release_dynamic_tesla_if_away(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
        log_prefix="Solar surplus",
    ):
        return
    if _session_was_replaced("location check"):
        return

    if params.get("charger_type", "tesla") == "generic":
        _effective_min, _effective_max, bounds_valid = (
            _generic_charger_effective_integer_bounds(hass, params)
        )
        if not bounds_valid:
            _LOGGER.error(
                "Solar surplus EV: stopping generic charger session with invalid current bounds"
            )
            await _action_stop_ev_charging_dynamic(
                hass,
                config_entry,
                {
                    "vehicle_id": vehicle_id,
                    "stop_charging": True,
                    "stop_reason": "invalid charger current range",
                },
            )
            return

    unplugged = await _clear_ble_dynamic_session_if_unplugged(
        hass,
        config_entry,
        vehicle_id,
        params,
        expected_state=state,
    )
    if unplugged or _session_was_replaced("plug-state check"):
        return

    profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id") or vehicle_id
    solar_target = _solar_surplus_target_soc(hass, config_entry, profile, params)
    has_solar_target = solar_target is not None
    full_soc_reason = await _dynamic_ev_full_soc_reason(
        hass,
        config_entry,
        vehicle_id,
        params,
    )
    if _session_was_replaced("charge-limit check"):
        return
    from .stale_data import continuation_minutes

    gaps = state.setdefault("_live_data_gaps", {})
    gap_reason = next(iter((state.get("_policy_input_gaps") or {}).values()), None)
    missing_soc = bool(full_soc_reason and full_soc_reason.startswith(_SOLAR_TARGET_SOC_UNAVAILABLE))
    gap_scope = _running_ev_gap_scope(hass, config_entry, vehicle_id, params, state) if has_solar_target else None
    minutes = continuation_minutes(
        gaps, "ev_soc", scope=(*gap_scope, solar_target) if gap_scope and (not full_soc_reason or missing_soc) else None,
        missing=missing_soc,
    )
    if minutes is not None:
        gap_reason = f"{_SOLAR_TARGET_SOC_UNAVAILABLE}; continuing for up to {minutes} min while it returns"
        full_soc_reason = None
    if full_soc_reason:
        stop_params = {"vehicle_id": vehicle_id, "stop_charging": True, "stop_reason": "already full"}
        if has_solar_target:
            from .ev_ownership import get_ev_ownership

            _, lease = get_ev_ownership(hass, config_entry, vehicle_id)
            if state.get("external_manual_override") or (lease and lease.get("owner") != "powersync"):
                state["reason"] = full_soc_reason
                return
            stop_params = {
                **params, **stop_params, "stop_reason": full_soc_reason,
                "_expected_state": state, "_expected_solar_stop_lease": lease,
            }
        _LOGGER.info("⚡ Solar surplus EV: Stopping - %s", full_soc_reason)
        await _action_stop_ev_charging_dynamic(hass, config_entry, stop_params)
        return

    # Get live status
    live_status = await _get_tesla_live_status(hass, config_entry)
    if _session_was_replaced("live-status lookup"):
        return
    if not live_status:
        _LOGGER.debug("Solar surplus EV: Could not get live status")
        await _expire_active_solar_retest_without_site_status(hass, config_entry, vehicle_id, state, params)
        return

    # Re-resolve the VIN-scoped EVSE capability every cycle. This follows the
    # vehicle when it moves between charging sources and enforces a lower pilot
    # or site limit before surplus-control calculations can issue another rate.
    # The live read above is an intentional lifecycle boundary: cleanup during
    # that await makes this callback command-neutral.
    if not await _refresh_dynamic_tesla_charger_capability(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
    ):
        return

    if (
        params.get("charger_type") == "sigenergy"
        and params.get("solar_control_strategy") == "native_handoff"
    ):
        await _dynamic_ev_update_sigenergy_evdc_native_solar(
            hass,
            config_entry,
            vehicle_id,
            state,
            params,
            live_status,
        )
        return

    from .live_status import known_home_battery_soc

    battery_soc = known_home_battery_soc(live_status)

    # Battery priority check
    min_soc = get_solar_surplus_min_battery_soc(params)
    pause_soc = params.get("pause_below_soc", max(0, min_soc - 10))

    # Parallel charging parameters
    allow_parallel = params.get("allow_parallel_charging", False)
    max_battery_charge_kw = params.get("max_battery_charge_rate_kw", 5.0)

    # For parallel charging check, we need to calculate surplus early
    # Calculate current EV power for THIS vehicle
    voltage = params.get("voltage", 240)
    phases = params.get("phases", 1)
    current_amps = state.get("current_amps", 0)

    # Calculate TOTAL EV power from ALL active vehicles
    total_ev_power_kw = 0.0
    all_vehicles = _dynamic_ev_state.get(entry_id, {})
    active_vehicles = [
        (vid, v_state)
        for vid, v_state in all_vehicles.items()
        if v_state.get("active") and not v_state.get("paused")
    ]
    observed_current_power_kw = 0.0
    current_vehicle_power_available = False
    current_vehicle_charging_state = None
    current_vehicle_charging_state_changed_at = None
    # Sigenergy publishes no power meter entity, so read its charger meter
    # once per tick and share it across the loop. Without it, surplus
    # accounting falls back to commanded amps, which are zero after a reload
    # while the charger keeps delivering.
    sigenergy_charger_power_kw = None
    sigenergy_params = next(
        (
            v_state.get("params") or {}
            for _vid, v_state in active_vehicles
            if str((v_state.get("params") or {}).get("charger_type") or "").lower()
            == "sigenergy"
        ),
        None,
    )
    if sigenergy_params is not None:
        sigenergy_charger_power_kw = await _read_sigenergy_charger_power_kw(
            hass,
            config_entry,
            sigenergy_params,
        )
        if _session_was_replaced("Sigenergy charger-power read"):
            return
    for vid, v_state in all_vehicles.items():
        if not v_state.get("active"):
            continue
        if v_state.get("paused") and not (
            vid == vehicle_id
            and str((v_state.get("params") or {}).get("charger_type") or "").lower()
            in {"generic", "sigenergy"}
            and v_state.get("stop_outcome")
        ):
            continue
        v_params = v_state.get("params", {})
        v_amps = v_state.get("current_amps", 0)
        v_voltage = v_params.get("voltage", 240)
        v_phases = v_params.get("phases", 1)
        commanded_power_kw = (v_amps * v_voltage * v_phases) / 1000
        observed_power_kw, observed_power_available = await _get_observed_ev_power_reading_kw(
            hass,
            vid,
            v_params,
            allow_wall_connector_fallback=len(active_vehicles) == 1,
            charger_meter_power_kw=sigenergy_charger_power_kw,
        )
        if _session_was_replaced("charger-power lookup"):
            return
        charging_state = None
        if v_params.get("charger_type", "tesla") == "tesla":
            charging_state = _get_tesla_charging_state(
                hass,
                _dynamic_ev_vehicle_vin(vid, v_params),
                v_params.get("tesla_charging_state_entity"),
            )
        if vid == vehicle_id:
            observed_current_power_kw = observed_power_kw
            current_vehicle_power_available = observed_power_available
            current_vehicle_charging_state = charging_state
            if charging_state is not None:
                current_vehicle_charging_state_changed_at = (
                    _get_tesla_charging_state_changed_at(
                        hass,
                        _dynamic_ev_vehicle_vin(vid, v_params),
                        v_params.get("tesla_charging_state_entity"),
                    )
                )
        actual_power_kw = _effective_ev_power_kw(
            commanded_power_kw,
            observed_power_kw,
            observed_power_available,
            charging_state=charging_state,
            restart_telemetry_pending=_tesla_restart_telemetry_pending(v_state),
        )
        total_ev_power_kw += actual_power_kw

    restart_telemetry_pending = _tesla_restart_telemetry_pending(state)
    external_tesla_charge_active = (
        params.get("charger_type", "tesla") == "tesla"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state == "charging"
        and not restart_telemetry_pending
    )
    external_start_after_last_stop = _datetime_is_after(
        current_vehicle_charging_state_changed_at,
        state.get("last_stop_command_at"),
    )
    from .ev_ownership import (
        EXTERNAL_CONTROL_POLICY_YIELD,
        can_claim_ev_ownership,
        claim_ev_ownership,
        ensure_external_ev_ownership,
        ev_boost_dispatch_in_flight,
        get_external_control_policy,
        get_ev_ownership,
        record_ev_command,
        release_ev_ownership,
        release_external_ev_ownership,
    )

    yield_external_control = (
        get_external_control_policy(hass, config_entry, vehicle_id)
        == EXTERNAL_CONTROL_POLICY_YIELD
    )

    generic_readback_kw, generic_readback_available, generic_readback_at = (
        _configured_ev_power_reading_with_timestamp(hass, params)
    )
    generic_stop_readback_confirmed = (
        params.get("charger_type", "tesla") == "generic"
        and bool(state.get("external_generic_session"))
        and bool(state.get("stop_outcome"))
        and generic_readback_available
        and generic_readback_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and _datetime_is_after(
            generic_readback_at,
            (state.get("stop_outcome") or {}).get("requested_at"),
        )
    )
    if generic_stop_readback_confirmed:
        state.pop("stop_outcome", None)
        state.pop("_battery_floor_stop_retry_at", None)
        state.pop("external_generic_session", None)
        state.pop("last_stop_command_at", None)
        state["current_amps"] = 0
        state["target_amps"] = 0
        state["charging_started"] = False
        state["external_start_detection_armed"] = True
        state["reason"] = "Generic Charger stop confirmed by fresh power readback"
        current_amps = 0

    async def _request_external_generic_stop(
        stop_reason: str,
        *,
        battery_floor: bool = False,
    ) -> bool | None:
        """Request a stop while retaining the physical session until readback."""
        if not (
            params.get("charger_switch_entity")
            or params.get("charger_amps_entity")
        ):
            state["stop_outcome"] = {
                "status": "failed",
                "requested_at": datetime.now(dt_timezone.utc),
                "reason": (
                    "Generic Charger is still drawing power, but no configured "
                    "stop entity is available"
                ),
                "battery_floor": battery_floor,
            }
            return False

        state["stop_outcome"] = {
            "status": "pending",
            "requested_at": datetime.now(dt_timezone.utc),
            "reason": "Stop requested; awaiting fresh zero-power readback",
            "battery_floor": battery_floor,
        }
        success = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            0,
            params,
        )
        if _session_was_replaced("external Generic Charger stop"):
            return None

        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command="stop",
            success=bool(success),
            reason=stop_reason,
        )
        if success:
            state["target_amps"] = 0
            state["last_stop_command_at"] = datetime.now().astimezone()
            state["stop_outcome"].update(
                status="unconfirmed",
                reason=(
                    "Stop command accepted; awaiting fresh zero-power readback; "
                    "retry pending"
                ),
            )
        else:
            state["stop_outcome"].update(
                status="unconfirmed" if success is None else "failed",
                reason=(
                    "Stop unconfirmed; retry pending"
                    if success is None
                    else "Stop unsuccessful; retry pending"
                ),
            )
        return success

    async def _request_battery_floor_stop() -> None:
        """Retry an unsettled floor stop without erasing physical demand.

        Compatible adaptation of upstream 50ef9cc0. Shared Generic/EVAC writes
        deliberately remain behind ``_set_vehicle_amps`` so selector, canonical
        loadpoint, physical-lease, and replacement-session fences still apply.
        """
        stop_outcome = state.get("stop_outcome") or {}
        if state.get("current_amps", 0) <= 0 and not stop_outcome:
            return
        if (
            stop_outcome.get("battery_floor")
            and time.monotonic() < state.get("_battery_floor_stop_retry_at", 0)
        ):
            return

        state["target_amps"] = 0
        state["_battery_floor_stop_retry_at"] = (
            time.monotonic() + _BATTERY_FLOOR_STOP_RETRY_SECONDS
        )
        if state.get("external_generic_session"):
            await _request_external_generic_stop(
                state.get("paused_reason") or "Battery floor stop requested",
                battery_floor=True,
            )
            return

        state["stop_outcome"] = {
            "status": "pending",
            "requested_at": datetime.now(dt_timezone.utc),
            "reason": "Battery floor stop requested; awaiting result",
            "battery_floor": True,
        }
        success = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            0,
            params,
        )
        if _session_was_replaced("battery-floor stop"):
            return
        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command="stop",
            success=bool(success),
            reason=state.get("paused_reason"),
        )
        if success:
            state.pop("stop_outcome", None)
            state.pop("_battery_floor_stop_retry_at", None)
            state["current_amps"] = 0
        else:
            state["stop_outcome"].update(
                status="unconfirmed" if success is None else "failed",
                reason=(
                    "Battery floor stop unconfirmed; retry pending"
                    if success is None
                    else "Battery floor stop unsuccessful; retry pending"
                ),
            )

    if state.get("external_manual_override") and not yield_external_control:
        release_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="PowerSync control policy restored",
            command="external_policy_override",
            source="powersync",
        )
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Solar Surplus resumed under PowerSync control policy",
        )
        state["external_manual_override"] = False
        state["external_start_detection_armed"] = True
        _LOGGER.info(
            "Solar surplus EV: PowerSync control policy restored for %s; "
            "resuming automated rate control",
            vehicle_id,
        )
    if state.get("external_manual_override"):
        external_manual_charge_ended = (
            current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
            or (
                current_vehicle_charging_state != "charging"
                and current_vehicle_power_available
                and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
            )
        )
        if not external_manual_charge_ended:
            state["reason"] = (
                "External manual charging active; Solar Surplus rate control suspended"
            )
            return
        state["external_manual_override"] = False
        state["external_start_detection_armed"] = True
        state["charging_started"] = False
        state["current_amps"] = 0
        state["target_amps"] = 0
        state["low_surplus_start"] = None
        state["high_surplus_start"] = None
        release_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="External vehicle charge ended",
        )
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Solar Surplus resumed after external charge ended",
        )
        _LOGGER.info(
            "Solar surplus EV: external manual charge ended for %s; "
            "resuming automated control",
            vehicle_id,
        )
    elif (
        yield_external_control
        and external_tesla_charge_active
        and (
            state.get(
                "external_start_detection_armed",
                not state.get("charging_started"),
            )
            or external_start_after_last_stop
        )
    ):
        release_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="Solar Surplus yielded to external charging",
            command="external_handoff",
            source="external",
        )
        ensure_external_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            reason="Tesla charging started outside PowerSync Solar Surplus",
            observed_at=current_vehicle_charging_state_changed_at,
        )
        state["ownership"] = get_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
        )[1]
        state["external_manual_override"] = True
        state["external_start_detection_armed"] = False
        state["reason"] = (
            "External manual charging active; Solar Surplus rate control suspended"
        )
        _LOGGER.info(
            "Solar surplus EV: detected external manual start for %s at %.2fkW; "
            "suspending automated rate control",
            vehicle_id,
            observed_current_power_kw,
        )
        return
    elif (
        params.get("charger_type", "tesla") == "tesla"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
        and not restart_telemetry_pending
    ):
        state["external_start_detection_armed"] = True

    external_generic_charge_active = (
        params.get("charger_type", "tesla") == "generic"
        and current_amps <= 0
        and current_vehicle_power_available
        and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
    )
    if external_generic_charge_active:
        if ev_boost_dispatch_in_flight(hass, config_entry, vehicle_id):
            # The exact physical loadpoint is in a live Boost start. Its draw
            # is not evidence to release Solar's lease or claim external control.
            return
        if yield_external_control:
            release_ev_ownership(
                hass,
                config_entry,
                vehicle_id,
                reason="Solar Surplus yielded to external Generic Charger",
                command="external_handoff",
                source="external",
            )
            if not ensure_external_ev_ownership(
                hass,
                config_entry,
                vehicle_id,
                reason="Generic Charger is charging outside PowerSync",
            ):
                state["reason"] = (
                    "Generic Charger is charging; awaiting external ownership "
                    "reconciliation"
                )
                return
            state["external_manual_override"] = True
            state["external_start_detection_armed"] = False
            state["reason"] = (
                "External manual charging active; Solar Surplus rate control suspended"
            )
            _LOGGER.info(
                "Solar surplus EV: detected external Generic Charger start for %s at %.2fkW; "
                "suspending automated rate control",
                vehicle_id,
                observed_current_power_kw,
            )
            return

        if not (
            params.get("charger_switch_entity")
            or params.get("charger_amps_entity")
        ):
            state["paused"] = True
            state["paused_reason"] = (
                "Observed Generic Charger power, but no configured stop/control entity "
                "is available"
            )
            state["reason"] = state["paused_reason"]
            return

        can_claim, _lease_id, _lease, block_reason = can_claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
        )
        if not can_claim:
            state["reason"] = (
                block_reason
                or "Generic Charger session is owned by another PowerSync mode"
            )
            return

        observed_amps = max(
            1,
            int(round((observed_current_power_kw * 1000) / (voltage * phases))),
        )
        normalized_observed_amps = _normalize_generic_charger_amps(
            hass,
            params.get("charger_amps_entity"),
            observed_amps,
        )
        if normalized_observed_amps is None:
            state["paused"] = True
            state["paused_reason"] = (
                "Observed Generic Charger power, but its current range is invalid"
            )
            state["reason"] = state["paused_reason"]
            return

        state["current_amps"] = normalized_observed_amps
        state["target_amps"] = normalized_observed_amps
        state["charging_started"] = True
        state["external_generic_session"] = True
        state["external_start_detection_armed"] = False
        state["ownership"] = claim_ev_ownership(
            hass,
            config_entry,
            vehicle_id,
            owner_mode=str(params.get("owner_mode") or "solar_surplus"),
            reason="Adopted fresh power from an externally started Generic Charger",
            extra={"observed": True},
        )
        current_amps = normalized_observed_amps
        _LOGGER.info(
            "Solar surplus EV: adopted external Generic Charger session for %s at %sA",
            vehicle_id,
            normalized_observed_amps,
        )

    export_price_cents = _get_current_ev_export_price(hass, entry_id)
    deadline_override = bool(
        params.get("solar_export_price_deadline_override", False)
    )
    joint_solar = _shared_solar_uses_joint_plan(hass, config_entry, vehicle_id, params)
    export_allowed = solar_surplus_price_allows_charging(
        export_price_cents,
        params,
        deadline_override=deadline_override,
    )
    limit = get_solar_surplus_max_export_price_cents(params)
    price_gap_scope = _running_ev_gap_scope(hass, config_entry, vehicle_id, params, state) if not joint_solar else None
    minutes = continuation_minutes(
        gaps, "export_price",
        scope=(*price_gap_scope, limit) if price_gap_scope and (export_allowed or export_price_cents is None) else None,
        missing=export_price_cents is None,
    )
    if minutes is not None and not export_allowed:
        reason = f"Export price unavailable; continuing for up to {minutes} min while it returns"
        gap_reason = f"{gap_reason}; {reason}" if gap_reason else reason
    if not joint_solar and not export_allowed and minutes is None:
        solar_w = live_status.get("solar_power")
        if (isinstance(solar_w, (int, float)) and not isinstance(solar_w, bool)
                and math.isfinite(solar_w) and 0 <= solar_w < 50):
            paused_reason = "No solar generation right now"
        elif export_price_cents is None:
            paused_reason = "Export price unavailable; automatic solar charging paused"
        else:
            paused_reason = (
                f"Export value {export_price_cents:.1f}c/kWh exceeds "
                f"Solar Surplus limit {limit:.1f}c/kWh"
            )
        state["paused"] = True
        state["paused_by_export_price"] = True
        state["paused_reason"] = paused_reason
        state["reason"] = paused_reason
        state["high_surplus_start"] = None
        if state.get("external_generic_session") and current_amps > 0:
            await _request_external_generic_stop(paused_reason)
            return
        if current_amps > 0:
            success = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                0,
                params,
            )
            if _session_was_replaced("export-value pause"):
                return
            if success:
                state["current_amps"] = 0
                state["target_amps"] = 0
        return

    if gap_reason is not None and state.get("stop_outcome"):
        if state["stop_outcome"].get("battery_floor"):
            await _request_battery_floor_stop()
        return

    if battery_soc is None:
        stop_outcome = state.get("stop_outcome") or {}
        if stop_outcome:
            if stop_outcome.get("battery_floor"):
                await _request_battery_floor_stop()
            return  # Missing level cannot cancel or supersede a submitted stop.
        if (not state.get("charging_started") or state.get("paused") or current_amps <= 0
                or (current_vehicle_power_available and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW)):
            reason = "Waiting for the home battery level (currently unknown)"
            state.update(paused=True, paused_reason=reason, reason=reason, high_surplus_start=None)
            return

    if state.pop("paused_by_export_price", False):
        state["paused"] = False
        state["paused_reason"] = None
        state["reason"] = "Export value permits Solar Surplus charging"
        state["low_surplus_start"] = None
        state["high_surplus_start"] = None

    # Calculate available surplus after the household buffer and any configured
    # parallel battery reserve.
    raw_surplus_kw = _calculate_solar_surplus(
        live_status,
        total_ev_power_kw,
        params,
        hass,
        site_data=hass.data.get(DOMAIN, {}).get(entry_id),
        learn_battery_acceptance=params.get("charger_type") in {"generic", "sigenergy"},
    )

    # Check if parallel charging is possible below the battery floor. At this
    # point raw_surplus_kw is already the amount left for EV charging after
    # reserving max_battery_charge_kw for the battery.
    battery_power_kw = (live_status.get("battery_power", 0) or 0) / 1000
    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    grid_import_tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)
    battery_charge_kw = max(0.0, -battery_power_kw)
    battery_discharge_kw = max(0.0, battery_power_kw)
    strict_surplus_available = battery_soc is not None and _solar_parallel_start_available(
        allow_parallel=allow_parallel, battery_soc=battery_soc, min_soc=min_soc,
        battery_charge_kw=battery_charge_kw, battery_discharge_kw=battery_discharge_kw,
        grid_power_kw=grid_power_kw, grid_import_tolerance_kw=grid_import_tolerance_kw,
        raw_surplus_kw=raw_surplus_kw,
    )
    parallel_charging_available = (
        allow_parallel and battery_soc is not None and
        battery_soc < min_soc and
        strict_surplus_available
    )

    if allow_parallel and battery_soc is not None and battery_soc < min_soc and state.get("charging_started"):
        unsafe_reason = None
        if battery_discharge_kw > 0.05:
            unsafe_reason = (
                f"battery is discharging {battery_discharge_kw:.1f}kW below "
                f"the {min_soc}% floor"
            )
        elif grid_power_kw > grid_import_tolerance_kw:
            unsafe_reason = (
                f"grid import {grid_power_kw:.1f}kW exceeds "
                f"{grid_import_tolerance_kw:.1f}kW tolerance below the {min_soc}% floor"
            )
        elif battery_charge_kw <= 0.05:
            unsafe_reason = (
                f"battery is not charging below the {min_soc}% floor"
            )

        if unsafe_reason:
            if not state.get("paused"):
                state["paused"] = True
                state["paused_reason"] = f"Strict surplus paused - {unsafe_reason}"
                _LOGGER.info(f"⚡ Solar surplus EV: {state['paused_reason']}")
            await _request_battery_floor_stop()
            if _session_was_replaced("strict-surplus pause"):
                return
            return

    # Don't start charging until battery reaches min_soc (unless strict solar surplus is available)
    external_generic_floor_stop = (
        bool(state.get("external_generic_session"))
        and battery_soc is not None
        and battery_soc < min_soc
        and not parallel_charging_available
    )
    if battery_soc is not None and (not state.get("charging_started") or external_generic_floor_stop):
        if battery_soc < min_soc:
            if parallel_charging_available:
                state["paused"] = False
                state["paused_reason"] = None
                state["parallel_charging_mode"] = True
                _LOGGER.info(
                    f"⚡ Solar surplus EV: Strict surplus below floor - "
                    f"{raw_surplus_kw:.1f}kW remains after reserving "
                    f"{max_battery_charge_kw}kW for the battery "
                    f"(battery at {battery_soc:.0f}%, charging {battery_charge_kw:.1f}kW)"
                )
            else:
                state["paused"] = True
                if allow_parallel:
                    state["paused_reason"] = (
                        f"Waiting for battery to reach {min_soc}% or strict solar surplus "
                        f"(battery charging {battery_charge_kw:.1f}kW, grid {grid_power_kw:.1f}kW, "
                        f"available after {max_battery_charge_kw}kW reserve {raw_surplus_kw:.1f}kW)"
                    )
                else:
                    state["paused_reason"] = f"Waiting for battery to reach {min_soc}% (currently {battery_soc:.0f}%)"
                _LOGGER.debug(f"Solar surplus EV: {state['paused_reason']}")
                if external_generic_floor_stop:
                    await _request_battery_floor_stop()
                return
        else:
            state["paused"] = False
            state["paused_reason"] = None
            state["parallel_charging_mode"] = False

    # Pause if battery drops below pause threshold. In parallel mode, a plain
    # loss of reserved surplus is handled by the stop-delay hysteresis below.
    if battery_soc is not None and state.get("charging_started") and battery_soc < pause_soc:
        # In parallel mode, keep the session active long enough for the stop
        # delay to absorb short cloud dips when only reserved surplus is gone.
        if state.get("parallel_charging_mode"):
            if raw_surplus_kw <= 0:
                state["paused"] = False
                state["paused_reason"] = None
        else:
            # Normal mode: pause below pause_soc threshold
            try:
                observer = hass.data.get('power_sync', {}).get(entry_id, {}).get('decision_diagnostics')
                if observer is not None:
                    observer.emit('ev', {
                        'event': 'solar_battery_floor', 'trace_id': _current_decision_trace(), 'reason': 'battery_below_pause_floor',
                        'owner_mode': params.get('owner_mode'), 'battery_soc': battery_soc,
                        'min_battery_soc': min_soc, 'pause_battery_soc': pause_soc,
                        'battery_power_kw': battery_power_kw, 'grid_power_kw': grid_power_kw,
                        'available_power_kw': raw_surplus_kw, 'current_amps': current_amps,
                        'allow_parallel': bool(allow_parallel),
                    })
            except Exception:
                pass
            newly_paused = not state.get("paused")
            if newly_paused:
                state["paused"] = True
                state["paused_reason"] = f"Battery dropped to {battery_soc:.0f}% (pause threshold: {pause_soc}%)"
                _LOGGER.info(f"⚡ Solar surplus EV: Pausing - {state['paused_reason']}")
            await _request_battery_floor_stop()
            if _session_was_replaced("battery-floor pause"):
                return
            if newly_paused:
                # Send pause notification
                notify_on_error = params.get("notify_on_error", True)
                if notify_on_error:
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            f"{vehicle_name} {'stop pending' if state.get('stop_outcome') else 'paused'} "
                            f"- battery low ({battery_soc:.0f}%)",
                            notification_type=(
                                "ev_charge_stop_pending" if state.get("stop_outcome") else "ev_charge_paused"
                            ),
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send pause notification: {e}")
            return

    # Resume logic
    if battery_soc is not None and state.get("paused"):
        stop_at_floor = params.get("stop_at_battery_floor", True)
        can_resume = False
        if battery_soc >= min_soc:
            # Battery recovered above start threshold - always resume
            can_resume = True
            state["parallel_charging_mode"] = False
            _LOGGER.info(f"⚡ Solar surplus EV: Resuming - battery at {battery_soc:.0f}%")
        elif stop_at_floor and battery_soc < pause_soc:
            # stop_at_battery_floor=True: don't resume until battery recovers above min_soc
            _LOGGER.debug(
                f"Solar surplus EV: Not resuming - stop_at_floor=True, "
                f"battery {battery_soc:.0f}% < floor {pause_soc}%"
            )
        elif not stop_at_floor and battery_soc >= pause_soc:
            # Normal pause policy resumes once the pause threshold is met.
            can_resume = True
            _LOGGER.info(
                f"⚡ Solar surplus EV: Resuming - battery recovered to "
                f"{battery_soc:.0f}% (pause threshold: {pause_soc}%)"
            )
        elif state.get("parallel_charging_mode") and strict_surplus_available:
            # Parallel mode: surplus recovered
            can_resume = True
            _LOGGER.info(
                f"⚡ Solar surplus EV: Resuming strict surplus below floor - "
                f"{raw_surplus_kw:.1f}kW remains after battery reserve"
            )

        if can_resume:
            was_paused = state.get("paused")
            state["paused"] = False
            state["paused_reason"] = None

            # Send resume notification
            if was_paused and not params.get("shared_loadpoint_binding"):
                notify_on_start = params.get("notify_on_start", True)
                if notify_on_start:
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            f"{vehicle_name} resumed",
                            notification_type="ev_charge_resumed",
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send resume notification: {e}")
                    if _session_was_replaced("resume notification"):
                        return
        else:
            # A paused session must not fall through to the surplus allocator.
            # Otherwise sustained solar can issue a new current/start command
            # while the battery is still below its resume threshold.
            if (state.get("stop_outcome") or {}).get("battery_floor"):
                await _request_battery_floor_stop()
            return

    # Calculate current EV power for THIS vehicle. Prefer measured charger
    # power so an already-active charge is treated as controllable load.
    current_ev_kw = _effective_ev_power_kw(
        (current_amps * voltage * phases) / 1000,
        observed_current_power_kw,
        current_vehicle_power_available,
        charging_state=current_vehicle_charging_state,
        restart_telemetry_pending=restart_telemetry_pending,
    )
    effective_current_amps = current_amps
    stopped_without_restart_lag = (
        params.get("charger_type", "tesla") == "tesla"
        and current_vehicle_power_available
        and observed_current_power_kw <= _ACTIVE_EV_POWER_EPSILON_KW
        and current_vehicle_charging_state in _TESLA_NON_CHARGING_STATES
        and not restart_telemetry_pending
    )
    if stopped_without_restart_lag:
        current_ev_kw = 0.0
        effective_current_amps = 0
        stop_outcome = state.get("stop_outcome") or {}
        if stop_outcome and _datetime_is_after(
            current_vehicle_charging_state_changed_at,
            stop_outcome.get("requested_at"),
        ):
            # A later independent stopped observation retires the warning,
            # without attributing that stop to our unsuccessful command.
            state.pop("stop_outcome", None)
            state["low_surplus_start"] = None
    elif current_amps <= 0 and observed_current_power_kw > 0.05:
        effective_current_amps = max(1, int(round((observed_current_power_kw * 1000) / (voltage * phases))))

    if params.get("charger_type", "tesla") == "generic" and effective_current_amps > 0:
        normalized_current_amps = _normalize_generic_charger_amps(
            hass,
            params.get("charger_amps_entity"),
            effective_current_amps,
        )
        if normalized_current_amps is None:
            _LOGGER.error(
                "Solar surplus EV: refusing generic charger update with invalid current bounds"
            )
            await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params)
            if _session_was_replaced("invalid generic current bounds stop"):
                return
            state["current_amps"] = 0
            state["target_amps"] = 0
            return
        effective_current_amps = normalized_current_amps

    started_at_target = False
    # Determine available surplus for EV. _calculate_solar_surplus already
    # applies the household buffer and any configured parallel battery reserve.
    if battery_soc is not None and state.get("parallel_charging_mode") and battery_soc < min_soc:
        surplus_kw = raw_surplus_kw
        _LOGGER.debug(
            f"Solar surplus EV (parallel mode): available_after_battery_reserve={surplus_kw:.2f}kW"
        )
    else:
        surplus_kw = raw_surplus_kw

    # Apply dual vehicle distribution strategy
    strategy = params.get("dual_vehicle_strategy", "priority_first")
    my_surplus_kw = _distribute_surplus(entry_id, vehicle_id, surplus_kw, strategy)

    # Convert to amps (P = V × I × phases for AC charging)
    available_amps = (my_surplus_kw * 1000) / (voltage * phases)
    site_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    discovery = site_data.get('solar_ev_headroom')
    powers = tuple(live_status.get(key) for key in ('grid_power', 'battery_power', 'solar_power'))
    zero_export_deficit_kw = None
    if (params.get('shared_loadpoint_binding') and params.get('charger_type') in {'generic', 'sigenergy'}
            and (params.get('surplus_calculation', 'grid_based') == 'grid_based'
                 or params.get('owner_mode') == 'solar_surplus')
            and live_status.get('native_zero_export') is True and gap_reason is None
            and battery_soc is not None and battery_soc >= min_soc
            and state.get('charging_started') and not state.get('paused') and not state.get('stop_outcome')
            and current_vehicle_power_available and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
            and current_amps > 0 and effective_current_amps == current_amps
            and not getattr(discovery, 'lease', None) and not site_data.get('solar_ev_load_probe')
            and all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                    for value in powers)
            and grid_power_kw >= -grid_import_tolerance_kw):
        # PV output beneath a zero-export cap follows the EV's actual draw.
        # Use the confirmed limit as the baseline, not draw divided by nominal
        # voltage (which would ratchet the limit down on every tick).
        reserve_kw = _parallel_battery_reserve_kw(
            live_status, params, 'grid_based', battery_charge_kw, site_data=site_data,
        )
        deficit_kw = (grid_power_kw + battery_discharge_kw
                      + max(0.0, reserve_kw - battery_charge_kw) - grid_import_tolerance_kw)
        zero_export_deficit_kw = deficit_kw
        if _site_sample_predates_ev_rate_change(live_status, state):
            deficit_kw = 0.0  # Do not spend the same transient error twice.
        available_amps = max(0.0, current_amps - max(0.0, deficit_kw) * 1000 / (voltage * phases))

    # Apply constraints
    min_amps = _effective_min_charge_amps(params, hass)
    hardware_min_amps = _hardware_min_charge_amps(params, hass)
    max_amps = _effective_max_charge_amps(params, hass)
    # A plan for the same logical vehicle can still be for a different
    # charging session, or contain only its inactive Smart row.
    live_scope = None
    if params.get("owner_mode") == "solar_surplus" and params.get("shared_loadpoint_binding"):
        live_scope = _running_ev_gap_scope(hass, config_entry, vehicle_id, params, state)
    solar_session = state.get('session_id')
    low_since = state.get("low_surplus_start")
    within_stop_delay = (
        effective_current_amps > 0
        and (low_since is None or
             (datetime.now() - low_since).total_seconds() < float(params.get("stop_delay_minutes", 5)) * 60)
    )
    competing_fresh = False
    if (gap_reason is None and battery_soc is not None and params.get("owner_mode") == "solar_surplus"
            and params.get("shared_loadpoint_binding")
            and (available_amps >= min_amps or within_stop_delay)):
        from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
        from .shared_opportunity import update_opportunity_request
        binding = binding_for_entry(config_entry)
        selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
        changed_at = getattr(selector, "last_changed", None)
        selected = resolve_active_shared_profile(hass, config_entry)
        entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        competing = entry_data.get('_shared_opportunity_request')
        from .ev_pricing import get_automation_import_price
        from .shared_opportunity import shared_arbitration_request_matches

        stored = getattr(entry_data.get('automation_store'), '_data', {}) or {}
        fresh = shared_arbitration_request_matches(
            competing, now=dt_util.now(), profile=selected, selection_changed=changed_at,
            price=get_automation_import_price(entry_data),
            stored=stored,
        )
        competing_fresh = bool(fresh and isinstance(competing, dict)
                               and str(competing.get('mode', '')).startswith('price_level'))
        own_arbitration_fresh = bool(
            fresh and isinstance(competing, dict) and competing.get('mode') == 'solar_surplus'
            and competing.get('solar_opportunistic_policy') == 'economic'
            and {**config_entry.data, **config_entry.options}.get('solar_opportunistic_policy') == 'economic'
        )
        if own_arbitration_fresh:
            # Valid telemetry confirmed the arbiter's request; leave the exact
            # request available for an in-flight solve and later adoption.
            entry_data['_solar_opportunity_state'] = state
            state.pop('_solar_opportunity_cycle', None)
        if (coordinator and getattr(coordinator, "_enabled", False)
                and not competing_fresh and not own_arbitration_fresh
                and selected and selected == params.get("active_logical_vehicle_id")
                and changed_at is not None and voltage > 0 and phases > 0):
            # Use the actual pre-optimizer solar decision. The existing Solar
            # controller still enforces its minimum-surplus start/stop timers.
            # The solver may plan up to the configured maximum; live Solar
            # rate control below still clamps to measured surplus. Keeping the
            # envelope stable avoids a re-solve for each one-amp PV fluctuation.
            floor = max(0.0, min(1.0, float(min_soc) / 100.0))
            parallel = bool(state.get("parallel_charging_mode") and battery_soc < min_soc)
            facts = {"profile": selected, "mode": "solar_surplus",
                "selection_changed": changed_at,
                "solar_config": dict(stored.get("solar_surplus_config") or {}),
                "solar_opportunistic_policy": config_entry.options.get(
                    "solar_opportunistic_policy", config_entry.data.get("solar_opportunistic_policy", "surplus")),
                "power_kw": max_amps * voltage * phases / 1000,
                "min_power_kw": min_amps * voltage * phases / 1000,
                "allow_grid": False, "allow_battery": False,
                "battery_floor_soc": floor, "min_start_soc": floor,
                "allow_min_start_solar_exception": parallel,
                "solar_battery_reserve_kw": float(max_battery_charge_kw) if parallel else 0.0}
            if solar_session is not None:
                facts['solar_session'] = solar_session
            _request, changed = update_opportunity_request(entry_data, facts, dt_util.now())
            if '_opportunity_generation' in params:
                params['_opportunity_generation'] = _request['generation']
            entry_data['_solar_opportunity_state'] = state
            state.pop('_solar_opportunity_cycle', None)
            if changed:
                coordinator._schedule_settings_reoptimization()
    # The timed manual Solar Surplus lease uses live surplus, not the
    # automated EV allocation. The normal physical write guards still apply.
    planned_ev_charge_kw = None
    if params.get("owner_mode") != "manual_solar_surplus":
        planned_ev_charge_kw = _optimizer_planned_ev_charge_kw(
            hass, config_entry, vehicle_id, params
        )
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
    headroom = entry_data.get("solar_ev_headroom")
    coordinator = entry_data.get('optimization_coordinator')

    if (planned_ev_charge_kw in (None, 0.) and gap_reason is None
            and _shared_smart_solar_rollover_hold(hass, config_entry, vehicle_id, state, live_status)):
        state["reason"] = "Holding verified Smart Solar rate while the next plan is pending"
        return  # Never hold by dispatching another rate or Start.

    def awaiting_solar_plan():
        request = entry_data.get('_shared_opportunity_request') or {}
        bound = {**params, '_opportunity_generation': request.get('generation')}
        if request.get('economic_solar') is not None:
            winner = _shared_economic_opportunity_mode(entry_data, request)
            if winner is not None:
                bound['owner_mode'] = winner
        considered = (request.get('solar_session') == solar_session
                      and _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, bound, allow_zero=True))
        return (getattr(coordinator, '_enabled', False) and not considered
                and not _shared_smart_intent(hass, config_entry, vehicle_id, params)
                and _shared_solar_discovery_allowed_at_zero(hass, config_entry, vehicle_id, params))

    live_sample_at = live_status.get('site_observed_at')
    live_plan_bridge = bool(
        live_scope and solar_session and gap_reason is None and battery_soc is not None
        and current_vehicle_power_available and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
        and effective_current_amps > 0 and is_current_ev_power_observation(live_sample_at)
        and all(type(v) in (int, float) and math.isfinite(v) for v in powers)
        and not getattr(headroom, 'lease', None) and not entry_data.get('solar_ev_load_probe')
        and awaiting_solar_plan()
    )
    if live_plan_bridge:
        planned_ev_charge_kw = None  # An unmodeled slot is neither a Stop nor an increase grant.
        if (zero_export_deficit_kw is None and grid_power_kw <= grid_import_tolerance_kw
                and battery_discharge_kw <= _ACTIVE_EV_POWER_EPSILON_KW
                and my_surplus_kw + 1e-9 >= observed_current_power_kw):
            # A taper or lower actual line voltage does not require lowering
            # the pilot when Solar is already covering the measured draw.
            available_amps = max(available_amps, effective_current_amps)
        available_amps = min(effective_current_amps, available_amps)
    # Keep an already measured, live-safe rate for the remainder of an
    # availability-only zero. Do not turn it into permission to start, ramp,
    # or supersede an opportunity allocation or a pending stop.
    if (planned_ev_charge_kw == 0 and params.get("owner_mode") == "smart_schedule_solar_surplus"
            and params.get("charger_type") in {"generic", "sigenergy"}
            and (params["charger_type"] == "generic" or params.get("sigenergy_charger_type") == "evac")
            and state.get("charging_started") and not state.get("stop_outcome")
            and gap_reason is None and battery_soc is not None and not competing_fresh
            and not getattr(headroom, "lease", None) and not entry_data.get("solar_ev_load_probe")
            and not _phase_load_management_applies(hass, config_entry, params)
            and current_vehicle_power_available and observed_current_power_kw > _ACTIVE_EV_POWER_EPSILON_KW
            and min_amps <= effective_current_amps <= min(available_amps, max_amps)
            and all(type(live_status.get(key)) in (int, float) and math.isfinite(live_status[key])
                    and live_status[key] <= 0 for key in ("grid_power", "battery_power"))
            and _optimizer_zero_from_unavailability(hass, config_entry, vehicle_id, params)):
        state.pop("smart_solar_optimizer_pause", None)
        state["reason"] = "Holding measured solar charging until the availability plan refreshes"
        return
    unmodeled_schedule = None
    if (planned_ev_charge_kw == 0 and gap_reason is None and battery_soc is not None
            and not getattr(headroom, "lease", None) and not state.get("stop_outcome")
            and not entry_data.get("solar_ev_load_probe")):
        unmodeled_schedule = _unmodeled_solar_schedule(hass, config_entry, vehicle_id, params)
    if unmodeled_schedule is not None:
        # Only redirect measured export in this slot, not battery charge,
        # a future forecast allocation, or estimated headroom.
        values = tuple(live_status.get(key) for key in ("grid_power", "battery_power", "solar_power"))
        if all(type(value) in (int, float) and math.isfinite(value) for value in values):
            grid_w, battery_w, pv_w = values
            # Never add back a commanded rate or a sample taken after the grid
            # measurement. At most credit this EV's observed draw.
            paired_w = live_status.get("ev_power_at_site_sample")
            own_kw = (min(observed_current_power_kw, paired_w / 1000)
                      if current_vehicle_power_available and type(paired_w) in (int, float)
                      and math.isfinite(paired_w) and paired_w > 0 else 0.0)
            spare_kw = max(0.0, min(pv_w / 1000, (-grid_w - max(0, battery_w)) / 1000 + own_kw))
            spare_amps = math.floor(min(available_amps, spare_kw * 1000 / (voltage * phases)))
            if spare_amps >= min_amps:
                planned_ev_charge_kw = spare_amps * voltage * phases / 1000
            else:
                unmodeled_schedule = None
        else:
            unmodeled_schedule = None

    def solar_write_ready():
        return (unmodeled_schedule is not None
                and not _session_was_replaced("unmodeled Solar write")
                and state.get("params") is params
                and not state.get("stop_outcome")
                and not entry_data.get("solar_ev_load_probe")
                and not getattr(entry_data.get("solar_ev_headroom"), "lease", None)
                and _unmodeled_solar_schedule(hass, config_entry, vehicle_id, params) is unmodeled_schedule)

    command_params = ({**params, "_unmodeled_solar_write_ready": solar_write_ready}
                      if unmodeled_schedule is not None else params)
    solar_request = entry_data.get('_shared_opportunity_request')
    if (effective_current_amps <= 0 and competing_fresh
            and not (solar_request.get('economic_solar') is not None
                     and _shared_economic_write_allowed(hass, config_entry, vehicle_id, params))):
        planned_ev_charge_kw = 0.0
    adopted_solar_start = None
    if (effective_current_amps <= 0 and entry_data.get('_solar_opportunity_state') is state
            and isinstance(solar_request, dict) and solar_request.get('mode') == 'solar_surplus'):
        guarded_params = {**params, '_opportunity_generation': solar_request.get('generation')}
        if not _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, guarded_params):
            # A positive Smart/Price result is not an adopted Solar opportunity.
            planned_ev_charge_kw = 0.0
        else:
            adopted_solar_start = guarded_params
    optimizer_ceiling_amps = _optimizer_ev_ceiling_amps(
        planned_ev_charge_kw,
        voltage=voltage,
        phases=phases,
        min_amps=min_amps,
        max_amps=max_amps,
    )
    executable_available_amps = available_amps
    if optimizer_ceiling_amps is not None:
        executable_available_amps = min(
            executable_available_amps,
            optimizer_ceiling_amps,
        )

    # An active zero-export retest is a one-amp rate adjustment, not an
    # export-limit release. Leave legacy/Sungrow and pending restoration alone.
    owner = params.get("owner_mode")
    smart_retest = owner == "smart_schedule_solar_surplus"
    active_native_test = bool(
        params.get("shared_loadpoint_binding") and owner in {"solar_surplus", "smart_schedule_solar_surplus"}
        and current_amps > 0 and live_status.get("native_zero_export") is True
        and (params.get("charger_type") == "generic" or params.get("sigenergy_charger_type") == "evac")
    )
    retest_offer = None
    retest_rollback = False
    retest = state.get("_zero_export_active_retest")

    def trial_rate_can_be_verified():
        return _active_solar_retest_rate_verifiable(hass, params, state)

    if active_native_test or retest:
        from .ev_ownership import get_ev_ownership, manual_stop_hold_reason
        from ..solar_ev_headroom import active_load_retest_sample

        now = datetime.now(dt_timezone.utc)
        paired_status = live_status
        if params.get("charger_type") == "sigenergy":
            site_at = live_status.get("evac_site_observed_at")
            paired_w = live_status.get("evac_power_at_site_sample") if site_at == live_status.get("evac_plant_observed_at") else None
        else:
            paired = _generic_evac_boost_observation(hass, config_entry, params)
            paired_status, paired_kw = paired if paired is not None else ({}, None)
            site_at = paired_status.get("evac_plant_observed_at")
            paired_w = paired_kw * 1000 if paired_kw is not None else None
        sample = active_load_retest_sample(paired_status, site_at, now, paired_w,
                                            observed_current_power_kw if current_vehicle_power_available else None)
        planned_battery_kw = _optimizer_planned_battery_charge_kw(hass, config_entry) or 0
        # Keep source proof independent of the selected ordinary PV estimate.
        # Apply separate deadbands so one meter cannot mask another source.
        protected_battery_kw = max(planned_battery_kw, retest.get("battery_charge_kw", 0) if retest else 0)
        sources_safe = (zero_export_deficit_kw is not None and zero_export_deficit_kw <= 0
                        and grid_power_kw <= min(0.1, (retest or {}).get("grid_kw", 0) + 0.1)
                        and battery_discharge_kw <= 0.05
                        and battery_charge_kw + 0.05 >= protected_battery_kw)
        token = state.get("session_id")
        lease = get_ev_ownership(hass, config_entry, vehicle_id)[1]
        request = entry_data.get("_shared_opportunity_request")
        profile = params.get("active_logical_vehicle_id")
        if smart_retest:
            adoption = (getattr(coordinator, "_adopted_smart_handover", None) or {}).get(profile) or {}
            retest_params = {**params, "_smart_handover_source": "solar_surplus",
                             "_smart_handover_plan_id": id(adoption.get("plan"))}
        else:
            retest_params = _active_solar_retest_grant_params(params, request)

        def active_trial_cap(probe_params):
            if smart_retest:
                return _smart_solar_discovery_grant(hass, config_entry, vehicle_id, probe_params,
                                                    live_status, require_intent=True)
            if (_shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, probe_params)
                    and entry_data.get("_shared_opportunity_request") is request):
                return _shared_opportunity_ceiling_amps(hass, config_entry, vehicle_id, probe_params)
            return None

        cap = active_trial_cap(retest_params) if retest_params is not None else None
        production = entry_data.get('solar_production_stop') or {}
        allowed = bool(active_native_test and token and lease and lease.get("session_id") == token
            and lease.get("owner") == "powersync" and lease.get("active_profile_id") == profile
            and lease.get("owner_mode") == owner and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
            and not is_shared_stop_fenced(hass, config_entry, vehicle_id) and not state.get("pending_stop")
            and not state.get("external_manual_override") and not state.get("stop_outcome")
            and not getattr(headroom, "lease", None) and not getattr(headroom, "saved", {}).get("pending")
            and unmodeled_schedule is None and not production.get('restore_required')
            and not live_status.get("ac_production_curtailed")
            and site_at == live_status.get("evac_plant_observed_at") and trial_rate_can_be_verified())
        if retest and retest["session"] == token and retest["lease"] is lease:
            from ..solar_ev_headroom import active_load_retest_supported

            baseline = retest["amps"]
            expired = time.monotonic() >= retest["deadline"]
            settled = sample is not None and sample[0] >= retest["settled_after"]
            supported = settled and sources_safe and active_load_retest_supported(
                retest["sample"], sample, deficit_kw=zero_export_deficit_kw,
            )
            # A missing next-slot decision is not a refusal. Keep only the
            # already-dispatched increment while its own proof window remains
            # open. Returning here cannot write amps or start a second test.
            waiting = live_plan_bridge and cap is None and allowed and sample is not None
            if (waiting and not expired and sources_safe and retest.get("dispatched")
                    and sample[0] > retest["sample"][0] and current_amps == baseline + 1
                    and not _has_pending_sigen_limit(state) and (not settled or supported)):
                return
            if not allowed or cap is None or cap < baseline + 1 or expired:
                retest_rollback = True
            elif settled and current_amps == baseline + 1:
                if supported:
                    state.pop("_zero_export_active_retest", None)
                    # Usable PV actually rose with the last step. The next fresh
                    # sample can keep climbing; back off only after a miss.
                    state['_zero_export_last_retest_sample'] = sample[0]
                    entry_data.pop("_active_solar_retest_after", None)
                else:
                    retest_rollback = True
            if retest_rollback:
                if current_amps <= baseline and not _has_pending_sigen_limit(state):
                    state.pop("_zero_export_active_retest", None)
                    retest_rollback = False
                else:
                    # A probe's authority is finite. Use the normal authorized
                    # reduction, or fence a Stop of this lease if it cannot be verified.
                    executable_available_amps = min(executable_available_amps, baseline)
                    if ((cap is None or cap < min_amps)
                            and (not waiting or executable_available_amps + 1e-9 < min_amps)):
                        state["reason"] = "Active Solar test ended without authority to restore its rate"
                        await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params, expected_pause_lease=lease)
                        return
        elif retest:
            state.pop("_zero_export_active_retest", None)
        elif (allowed and cap is not None and cap >= current_amps + 1
              and max_amps > current_amps >= min_amps and sources_safe
              and not _site_sample_predates_ev_rate_change(live_status, state)
              and not _has_pending_sigen_limit(state) and sample and optimizer_ceiling_amps is not None
              and (state.get('_zero_export_last_retest_sample') is None
                   or sample[0] > state['_zero_export_last_retest_sample'])
              and optimizer_ceiling_amps >= current_amps + 1
              and time.monotonic() >= entry_data.get("_active_solar_retest_after", 0)):
            executable_available_amps = max(executable_available_amps, current_amps + 1)
            retest_offer = (lease, sample, retest_params, battery_charge_kw, grid_power_kw)
    if headroom is not None:
        lease = headroom.lease
        load_first = (params.get("shared_loadpoint_binding") and owner in {"solar_surplus", "smart_schedule_solar_surplus"}
                      and (params.get("charger_type") == "generic" or params.get("sigenergy_charger_type") == "evac")
                      and entry_data.get("sigenergy_coordinator") is not None)
        if ((lease and lease.get("load_only")) or (load_first and not lease and effective_current_amps == 0
              and live_status.get("native_zero_export") is True and gap_reason is None
              and battery_soc is not None and (executable_available_amps < min_amps))):
            await _shared_zero_export_idle_trial(
                hass, config_entry, vehicle_id, state, params, live_status, headroom,
                minimum=min_amps, maximum=max_amps, watts_per_amp=voltage * phases,
                owned_power_kw=observed_current_power_kw, owned_power_available=current_vehicle_power_available,
                reserve_kw=_parallel_battery_reserve_kw(live_status, params, params.get("surplus_calculation", "grid_based"),
                                                        battery_charge_kw, site_data=entry_data),
            )
            return  # Never fall back to opening export for this shared controller.
        if load_first and owner == "smart_schedule_solar_surplus" and effective_current_amps == 0 and lease is not None:
            return  # A busy site discovery lease cannot be borrowed to start Smart.
        if lease and lease["candidate"][0] == vehicle_id and lease["candidate"][1] is state:
            await headroom.observe(
                lease["candidate"], live_status, power_kw=observed_current_power_kw,
                power_available=current_vehicle_power_available,
                safe_amps=int(max(0, executable_available_amps)),
            )
            if _session_was_replaced("headroom observation"):
                return
            if headroom.lease is not lease or headroom.phase == "closing":
                if effective_current_amps == 0:
                    state["high_surplus_start"] = None
                return  # Wait for a post-closure sample before another command.
        elif (not active_native_test and not (load_first and smart_retest) and not retest_rollback
              and unmodeled_schedule is None and gap_reason is None and battery_soc is not None and not lease
              and (optimizer_ceiling_amps != 0 or (effective_current_amps == 0
                   and current_vehicle_power_available and observed_current_power_kw <= 0.05
                   and _shared_solar_discovery_allowed_at_zero(hass, config_entry, vehicle_id, params)))
              and executable_available_amps < effective_current_amps + 1
              and (effective_current_amps == 0 or current_vehicle_power_available)
              and effective_current_amps < max_amps):
            if effective_current_amps == 0 and await _is_vehicle_charge_complete(
                hass, vehicle_id, params.get("tesla_charging_state_entity")
            ):
                if _session_was_replaced("headroom completion check"):
                    return
                return
            if _session_was_replaced("headroom admission"):
                return
            from ..solar_ev_headroom import candidate_token
            candidate = (vehicle_id, state, candidate_token(state))
            if await headroom.request(
                candidate, live_status,
                sustained_seconds=max(0, float(params.get("sustained_surplus_minutes", 2))) * 60,
                baseline_amps=effective_current_amps if observed_current_power_kw > 0.05 else 0,
                baseline_power_kw=observed_current_power_kw if current_vehicle_power_available else 0,
            ):
                if not _session_was_replaced("headroom discovery"):
                    if effective_current_amps == 0:
                        state["high_surplus_start"] = None
                    state["reason"] = "Discovering solar headroom under a bounded export-limit lease"
                return

    load_probe_amps = None
    from ..solar_surplus_config import get_stored_solar_surplus_config
    legacy_probe_allowed = headroom is None or (
        not get_stored_solar_surplus_config(entry_data).get("enabled", False)
        and headroom.lease is None and not headroom.saved.get("pending")
    )
    if (not live_plan_bridge and unmodeled_schedule is None and gap_reason is None and battery_soc is not None
            and legacy_probe_allowed and optimizer_ceiling_amps != 0):
        from ..solar_ev_headroom import idle_load_probe

        def _schedule_load_probe(record, seconds):
            def expired(_when):
                if (hass.data.get("power_sync", {}).get(entry_id) is not entry_data
                        or entry_data.get("solar_ev_load_probe") is not record):
                    return
                record["phase"] = "expired"
                if (_dynamic_ev_state.get(entry_id) or {}).get(vehicle_id) is state:
                    hass.async_create_task(_dynamic_ev_update(hass, config_entry, entry_id, vehicle_id))
            return async_track_point_in_time(
                hass, expired, datetime.now(dt_timezone.utc) + timedelta(seconds=seconds)
            )

        load_probe_amps = idle_load_probe(
            entry_data, vehicle_id, state, live_status,
            eligible=_curtailed_full_battery_idle_ev_probe_kw(
                live_status, current_ev_kw, params, hass
            ) > 0,
            min_amps=min_amps, power_kw=observed_current_power_kw,
            power_available=current_vehicle_power_available,
            clock=time.monotonic, utcnow=lambda: datetime.now(dt_timezone.utc),
            schedule=_schedule_load_probe,
        )
        if load_probe_amps:
            # This is explicitly a finite experiment, never measured surplus.
            executable_available_amps = max(executable_available_amps, min(load_probe_amps, max_amps))
            if optimizer_ceiling_amps is not None:
                executable_available_amps = min(executable_available_amps, optimizer_ceiling_amps)

    new_amps = int(round(max(0, min(max_amps, executable_available_amps))))
    if available_amps + 1e-9 >= min_amps:
        state.pop("smart_solar_stop_delay_elapsed", None)

    # Hysteresis: don't start unless we have sustained surplus
    sustained_minutes = params.get("sustained_surplus_minutes", 2)
    stop_delay_minutes = params.get("stop_delay_minutes", 5)

    # Keep the existing nearest-amp targeting once charging is viable, but do
    # not let rounding manufacture the minimum needed to start or continue.
    # For example, 5.5 A of physical surplus cannot satisfy a 6 A floor.
    if optimizer_ceiling_amps != 0:
        state.pop("smart_solar_optimizer_pause", None)
    if optimizer_ceiling_amps == 0 or load_probe_amps == 0:
        if params.get("owner_mode") == "smart_schedule_solar_surplus":
            state["smart_solar_optimizer_pause"] = optimizer_ceiling_amps == 0
        # An exact LP zero is a slot boundary, not a transient solar dip. Pause
        # immediately while leaving the owned controller alive for a later
        # positive slot.
        state["low_surplus_start"] = None
        # The elapsed live surplus is evidence even while a bounded native
        # lease is waiting for adoption. A zero still forbids all EV writes.
        discovery = headroom.candidate if headroom is not None else None
        lease_sample = (headroom.lease or {}).get('last_sample') if headroom is not None else None
        waiting_on_solar_plan = (
            params.get('owner_mode') == 'solar_surplus' and params.get('shared_loadpoint_binding')
            and not _shared_smart_intent(hass, config_entry, vehicle_id, params)
            and is_current_ev_power_observation(live_sample_at)
        )
        verified_discovery = (headroom is not None and discovery
                and discovery[0] == vehicle_id and discovery[1] is state
                and lease_sample == live_status.get('site_observed_at')
                and is_current_ev_power_observation(lease_sample, at=headroom.utcnow()))
        if (load_probe_amps is None and (waiting_on_solar_plan or verified_discovery)
                and current_vehicle_power_available and effective_current_amps == 0
                and available_amps >= min_amps and gap_reason is None):
            if state.get("high_surplus_start") is None:
                state["high_surplus_start"] = datetime.now()
        else:
            state["high_surplus_start"] = None
        new_amps = 0
    elif executable_available_amps + 1e-9 < min_amps:
        # A later start requires a fresh uninterrupted surplus window.
        state["high_surplus_start"] = None
        if effective_current_amps > 0:
            # Track how long we've been below threshold
            low_surplus_start = state.get("low_surplus_start")
            if low_surplus_start is None:
                state["low_surplus_start"] = datetime.now()
                # Preserve the active charging session during the stop-delay
                # grace period, but shed any current above the charger's real
                # minimum immediately. Holding the previous target here can
                # needlessly draw from the home battery or grid for the full
                # delay even though the surplus has already disappeared.
                new_amps = min(effective_current_amps, hardware_min_amps)
            elif (datetime.now() - low_surplus_start).total_seconds() >= stop_delay_minutes * 60:
                # Keep the reason distinct from an LP zero or start delay so the
                # Smart executor can release only after this actual grace.
                if (params.get("owner_mode") == "smart_schedule_solar_surplus"
                        and available_amps + 1e-9 < min_amps):
                    state["smart_solar_stop_delay_elapsed"] = True
                _LOGGER.info(f"⚡ Solar surplus EV: Stopping - insufficient surplus for {stop_delay_minutes} min")
                new_amps = 0
            else:
                # Keep charging at no more than the hardware floor during the
                # grace period so a transient dip does not stop the session.
                new_amps = min(effective_current_amps, hardware_min_amps)
        else:
            new_amps = 0
    else:
        # Sufficient surplus - reset low surplus timer
        state["low_surplus_start"] = None
        state.pop("stop_outcome", None)

        if effective_current_amps == 0 and gap_reason is not None:
            state["high_surplus_start"] = None
            new_amps = 0
        elif effective_current_amps == 0:
            # Track how long we've had surplus before starting
            high_surplus_start = state.get("high_surplus_start")
            if high_surplus_start is None and params.get('_opportunity_generation'):
                from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
                from .shared_opportunity import LIVE_OPPORTUNITY_MAX_AGE_SECONDS
                entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
                tracker = entry_data.get('_shared_solar_boundary') or {}
                binding = binding_for_entry(config_entry)
                selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
                selected = resolve_active_shared_profile(hass, config_entry) if binding else None
                since = tracker.get('above')
                observed_at = tracker.get('observed_at')
                now_monotonic = time.monotonic()
                if (tracker.get('eligible') and selected == params.get('active_logical_vehicle_id')
                        and tracker.get('profile') == selected
                        and tracker.get('selection_changed') == getattr(selector, 'last_changed', None)
                        and isinstance(since, (int, float))
                        and isinstance(observed_at, (int, float))
                        and since <= observed_at
                        and 0 <= now_monotonic - observed_at <= LIVE_OPPORTUNITY_MAX_AGE_SECONDS
                        and _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params)):
                    elapsed = now_monotonic - since
                    if math.isfinite(elapsed) and elapsed >= 0:
                        high_surplus_start = datetime.now() - timedelta(seconds=elapsed)
                        state['high_surplus_start'] = high_surplus_start
            if high_surplus_start is None:
                state["high_surplus_start"] = datetime.now()
                new_amps = 0  # Don't set amps yet, wait for sustained surplus
            elif (datetime.now() - high_surplus_start).total_seconds() >= sustained_minutes * 60:
                # Start charging after sustained surplus
                _LOGGER.info(f"⚡ Solar surplus EV: Starting - sustained surplus for {sustained_minutes} min")

                # Check if this vehicle's charge is already complete before trying
                charge_complete = await _is_vehicle_charge_complete(
                    hass,
                    vehicle_id,
                    params.get("tesla_charging_state_entity"),
                )
                if _session_was_replaced("pre-start charge-complete lookup"):
                    return
                if charge_complete:
                    _LOGGER.info(
                        f"⚡ Solar surplus EV: {vehicle_id[:8]}... is charge complete — "
                        f"looking for next vehicle"
                    )
                    await _solar_surplus_switch_to_next_vehicle(
                        hass, config_entry, entry_id, vehicle_id, params
                    )
                    return

                # Send the actual start-charging command to the vehicle.
                start_params = dict(params)
                if start_params.get("charger_type") in {"sigenergy", "tesla"}:
                    start_params["amps"] = new_amps
                if headroom is not None and headroom.lease:
                    trial = headroom.lease["candidate"]
                    if trial[0] == vehicle_id and trial[1] is state:
                        if not await headroom.command_started(trial, new_amps * voltage * phases / 1000) or _session_was_replaced("headroom trial persistence"):
                            return
                # Start a paired Solar winner at its adopted rate, not at
                # the last physical rate left by the outgoing Price mode.
                paired_solar = (isinstance(solar_request, dict)
                    and solar_request.get('economic_solar') is not None
                    and params.get('_opportunity_generation') == solar_request.get('generation'))
                if state.get("_shared_start_waiting"):
                    return
                if paired_solar:
                    if (not await _shared_opportunity_revalidate(hass, config_entry, vehicle_id, params)
                            or _session_was_replaced('paired Solar policy refresh')):
                        return
                    start_success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, params)
                    started_at_target = bool(start_success)
                elif unmodeled_schedule is not None:
                    # Use the existing rate-before-start adapter and recheck
                    # the exact slot at each physical write.
                    if not solar_write_ready():
                        return
                    start_success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, command_params)
                    started_at_target = bool(start_success)
                elif adopted_solar_start is not None:
                    # Carry the exact authority across the awaited charge-
                    # complete lookup and into the physical write guard.
                    start_success = await _set_vehicle_amps(
                        hass, config_entry, vehicle_id, new_amps, adopted_solar_start,
                    )
                    started_at_target = bool(start_success)
                elif (params.get("shared_loadpoint_binding") and params.get("sigenergy_charger_type") == "evac"
                      and owner_family(params.get("owner_mode")) != "manual"):
                    # Keep the limit and the exact Start dispatch boundary separate.
                    start_success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, params)
                    started_at_target = bool(start_success)
                else:
                    start_success = await _action_start_ev_charging(
                        hass, config_entry, start_params, context=None,
                    )
                if _session_was_replaced("solar charging start"):
                    return
                if not start_success:
                    # Check if failure was due to charge complete
                    charge_complete = await _is_vehicle_charge_complete(
                        hass,
                        vehicle_id,
                        params.get("tesla_charging_state_entity"),
                    )
                    if _session_was_replaced("failed-start charge-complete lookup"):
                        return
                    if charge_complete:
                        _LOGGER.info(
                            f"⚡ Solar surplus EV: {vehicle_id[:8]}... charge complete — "
                            f"looking for next vehicle"
                        )
                        await _solar_surplus_switch_to_next_vehicle(
                            hass, config_entry, entry_id, vehicle_id, params
                        )
                    else:
                        _LOGGER.warning("⚡ Solar surplus EV: Failed to send start charging command")
                    return

                state["last_start_command_at"] = datetime.now()
                state["charging_started"] = not state.get("_shared_start_waiting")
                # The physical restart satisfied this sustained-surplus
                # window. If Tesla telemetry remains stopped, require a new
                # window after the post-command grace period instead of
                # replaying the start command on every update.
                state["high_surplus_start"] = None

                # Shared starts are announced by physical reconciliation.
                notify_on_start = params.get("notify_on_start", True)
                if notify_on_start and not params.get("shared_loadpoint_binding"):
                    try:
                        vehicle_name = params.get("vehicle_name")
                        if not vehicle_name and vehicle_id:
                            vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
                        if not vehicle_name:
                            vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
                        await _send_expo_push(
                            hass,
                            "EV Charging",
                            (f"{vehicle_name}: solar availability trial started"
                             if load_probe_amps else f"{vehicle_name} started - {surplus_kw:.1f}kW solar"),
                            notification_type="ev_solar_trial_started" if load_probe_amps else "ev_charge_started",
                        )
                    except Exception as e:
                        _LOGGER.debug(f"Could not send solar start notification: {e}")
                    if _session_was_replaced("start notification"):
                        return
            else:
                # Don't start yet, waiting for sustained surplus
                new_amps = 0
        else:
            state["high_surplus_start"] = None

    if live_plan_bridge and new_amps > 0 and _phase_load_management_applies(hass, config_entry, params):
        new_amps = await _phase_load_managed_target_amps(hass, config_entry, vehicle_id, new_amps, params)
        if _session_was_replaced('Solar live-plan phase check'):
            return

    if live_plan_bridge and new_amps > 0:
        if available_amps >= min_amps:
            new_amps = min(new_amps, effective_current_amps, max(min_amps, math.floor(available_amps)))
        from .ev_ownership import manual_stop_hold_reason

        def live_reduction_ready():
            return (not _session_was_replaced('Solar live-plan reduction') and state.get('params') is params
                    and _running_ev_gap_scope(hass, config_entry, vehicle_id, params, state) == live_scope
                    and is_current_ev_power_observation(live_sample_at) and awaiting_solar_plan()
                    and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
                    and not getattr(headroom, 'lease', None) and not entry_data.get('solar_ev_load_probe'))

        command_params = {**params, '_solar_reduction_only': True, '_exact_runtime_rate_params': params,
                          '_unmodeled_solar_write_ready': live_reduction_ready}
        command_params.pop('_opportunity_generation', None)

    if gap_reason is not None:
        # Grace can keep the physical rate, never submit a positive write.
        # If the live/adopted budget requires shedding, use the normal Stop.
        new_amps = effective_current_amps if new_amps >= effective_current_amps else 0

    # Record the resolved inputs without changing the rate or stop policy.
    try:
        observer = hass.data.get('power_sync', {}).get(entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            decision_reason = ('optimizer_zero' if optimizer_ceiling_amps == 0 else
                               'trial_ended' if load_probe_amps == 0 else
                               'surplus_stop_delay_elapsed' if executable_available_amps + 1e-9 < min_amps and effective_current_amps > 0 and new_amps == 0 else
                               'surplus_stop_delay_wait' if executable_available_amps + 1e-9 < min_amps and effective_current_amps > 0 else
                               'insufficient_surplus' if executable_available_amps + 1e-9 < min_amps else
                               'sustained_surplus_wait' if effective_current_amps == 0 and new_amps == 0 else
                               'solar_live_pending_plan' if live_plan_bridge else 'surplus_available')
            observer.emit('ev', {
                'event': 'solar_rate_decision', 'trace_id': _current_decision_trace(), 'reason': decision_reason,
                'owner_mode': params.get('owner_mode'), 'battery_soc': battery_soc,
                'battery_power_kw': battery_power_kw, 'grid_power_kw': grid_power_kw,
                'available_power_kw': raw_surplus_kw, 'solar_surplus_kw': surplus_kw,
                'allocated_surplus_kw': my_surplus_kw, 'available_amps': available_amps,
                'executable_amps': executable_available_amps, 'current_amps': effective_current_amps,
                'requested_amps': new_amps, 'min_amps': min_amps, 'max_amps': max_amps,
                'planned_ev_kw': planned_ev_charge_kw, 'optimizer_ceiling_amps': optimizer_ceiling_amps,
                'stop_delay_minutes': stop_delay_minutes, 'sustained_minutes': sustained_minutes,
                'low_surplus_seconds': _diagnostic_elapsed_seconds(state.get('low_surplus_start')),
                'high_surplus_seconds': _diagnostic_elapsed_seconds(state.get('high_surplus_start')),
                'ev_power_kw': observed_current_power_kw,
                'power_available': current_vehicle_power_available,
            })
    except Exception:
        pass

    # Store decision reason
    battery_label = "unknown" if battery_soc is None else f"{battery_soc:.0f}%"
    state["allocated_surplus_kw"] = my_surplus_kw
    state["reason"] = (
        f"Surplus: {surplus_kw:.1f}kW, Allocated: {my_surplus_kw:.1f}kW, "
        f"Battery: {battery_label}, Target: {new_amps}A"
    )
    if load_probe_amps is not None:
        state["reason"] = "Bounded solar availability trial; " + state["reason"]
    if gap_reason is not None and new_amps > 0:
        state["reason"] = gap_reason

    # Update charging session with current power reading
    if effective_current_amps > 0 and not _session_energy_tracked_by_charger_poll(params):
        try:
            from .ev_charging_session import get_session_manager
            session_manager = get_session_manager()
            if session_manager:
                is_solar = _is_ev_charging_from_solar(live_status, current_ev_kw)

                import_price, export_price = _get_current_ev_prices(hass, config_entry.entry_id)

                await session_manager.update_session(
                    vehicle_id=vehicle_id,
                    power_kw=current_ev_kw,
                    amps=effective_current_amps,
                    is_solar=is_solar,
                    import_price_cents=import_price,
                    export_price_cents=export_price,
                    battery_soc=int(battery_soc) if battery_soc is not None else None,
                )
        except Exception as e:
            _LOGGER.debug(f"Could not update session: {e}")
        if _session_was_replaced("session accounting"):
            return

    # Only update if change is significant (>= 1 amp)
    if (abs(new_amps - effective_current_amps) >= 1 or load_probe_amps == 0
            or (new_amps > 0 and _has_pending_sigen_limit(state))):
        if not started_at_target and new_amps > 0 and headroom is not None and headroom.lease:
            trial = headroom.lease["candidate"]
            if trial[0] == vehicle_id and trial[1] is state:
                if not await headroom.command_started(trial, new_amps * voltage * phases / 1000) or _session_was_replaced("headroom rate persistence"):
                    return
        _LOGGER.info(
            f"⚡ Solar surplus EV: {effective_current_amps}A -> {new_amps}A "
            f"(surplus={my_surplus_kw:.1f}kW, battery={battery_label})"
        )
        if new_amps == 0:
            state["stop_outcome"] = {
                "status": "pending",
                "requested_at": datetime.now(dt_timezone.utc),
                "reason": "Stop requested; awaiting result",
                "cause": ("Solar Surplus: optimizer planned 0 kW for this slot" if optimizer_ceiling_amps == 0
                          else f"Solar Surplus: {state['reason']}"),
            }
        if new_amps > 0 and unmodeled_schedule is not None and not solar_write_ready() and not retest_rollback:
            return
        if retest_rollback and new_amps > 0:
            # A rollback is only a verified active limit change, never a Start.
            ordinary_ready = command_params.get("_unmodeled_solar_write_ready", lambda: True)
            command_params = {**command_params, "_exact_runtime_rate_params": params,
                "_unmodeled_solar_write_ready": lambda: ordinary_ready() and trial_rate_can_be_verified()}
        if retest_offer is not None and new_amps == effective_current_amps + 1:
            probe_lease, probe_sample, probe_params, baseline_battery_kw, baseline_grid_kw = retest_offer

            def probe_ready():
                return (not _session_was_replaced("active Solar retest")
                        and state.get("params") is params and state.get("current_amps") == effective_current_amps
                        and get_ev_ownership(hass, config_entry, vehicle_id)[1] is probe_lease
                        and (active_trial_cap(probe_params) or 0) >= new_amps
                        and not is_shared_stop_fenced(hass, config_entry, vehicle_id)
                        and not manual_stop_hold_reason(hass, config_entry, vehicle_id)
                        and entry_data.get("inverter_last_state") != "curtailed" and trial_rate_can_be_verified()
                        and is_current_ev_power_observation(probe_sample[0], max_age=timedelta(seconds=30)))

            if not probe_ready() or state.get("_zero_export_active_retest"):
                return
            entry_data["_active_solar_retest_after"] = time.monotonic() + 120
            retest = {"session": state.get("session_id"), "lease": probe_lease, "amps": effective_current_amps,
                      "sample": probe_sample, "deadline": time.monotonic() + 60,
                      "battery_charge_kw": baseline_battery_kw, "grid_kw": baseline_grid_kw,
                      "settled_after": datetime.now(dt_timezone.utc) + timedelta(seconds=15)}
            state["_zero_export_active_retest"] = retest
            command_params = {**probe_params, "_exact_runtime_rate_params": params,
                              "_unmodeled_solar_write_ready": probe_ready}
        success = started_at_target or await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, command_params)
        if retest_offer is not None and retest is not None:
            retest["dispatched"] = True
        if _session_was_replaced("amp adjustment"):
            return
        if retest_rollback and new_amps > 0 and not success:
            state["reason"] = "Active Solar test rollback was not verified"
            await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params, expected_pause_lease=retest["lease"])
            return
        if new_amps == 0 and not success:
            # False can mean a pre-command block OR a backend error after
            # dispatch. None is explicitly unconfirmed. Neither proves a
            # physical stop, nor warrants clearing commanded amps/ownership.
            state["stop_outcome"].update(
                status="unconfirmed" if success is None else "failed",
                reason=(
                    "Stop unconfirmed; retry pending"
                    if success is None else "Stop unsuccessful; retry pending"
                ),
            )
        if success:
            state.pop("stop_outcome", None)
            applied_amps = _phase_applied_amps(command_params, new_amps)
            max_after_set = _coerce_positive_int(params.get("max_charge_amps"))
            if max_after_set is not None and applied_amps > 0:
                applied_amps = min(applied_amps, max_after_set)
            state["current_amps"] = applied_amps
            state["target_amps"] = applied_amps
            if retest_rollback and applied_amps <= retest["amps"]:
                state.pop("_zero_export_active_retest", None)
            from .ev_ownership import update_ev_ownership_details

            updated_ownership = update_ev_ownership_details(
                hass,
                config_entry,
                vehicle_id,
                last_commanded_amps=applied_amps,
            )
            if updated_ownership is not None:
                state["ownership"] = updated_ownership
            if applied_amps > 0:
                state["external_start_detection_armed"] = False
                state["charging_started"] = not state.get("_shared_start_waiting")
                state.pop("last_stop_command_at", None)
            else:
                # Wait for a confirmed stopped observation before treating a
                # later positive draw as an external manual start. This avoids
                # mistaking post-stop telemetry lag for a driver override.
                state["external_start_detection_armed"] = False
                state["charging_started"] = False
                state["last_stop_command_at"] = datetime.now().astimezone()
            if applied_amps != new_amps:
                state["reason"] = state["reason"].replace(
                    f"Target: {new_amps}A",
                    f"Target: {applied_amps}A",
                )

            # End session when transitioning to 0 amps (stopping charging)
            if new_amps == 0 and effective_current_amps > 0:
                try:
                    from .ev_charging_session import get_session_manager
                    session_manager = get_session_manager()
                    if session_manager:
                        reason = "insufficient_surplus"
                        if state.get("paused"):
                            reason = "battery_low"
                        end_soc_kwargs: dict[str, Any]
                        if params.get("shared_loadpoint_binding"):
                            end_soc_kwargs = _shared_session_end_soc_provenance(
                                hass, config_entry, params
                            )
                        else:
                            end_soc_kwargs = {
                                "end_soc": await _ev_session_soc(hass, config_entry, vehicle_id, params),
                            }
                        await session_manager.end_session(
                            vehicle_id=vehicle_id,
                            reason=reason,
                            expected_session_id=state.get("session_id"),
                            **end_soc_kwargs,
                        )
                        _LOGGER.debug(f"Solar surplus EV: Ended session for {vehicle_id} ({reason})")
                except Exception as e:
                    _LOGGER.debug(f"Could not end session: {e}")


def _get_home_power_settings(hass, config_entry) -> dict:
    """Return app-managed home power settings from automation storage."""
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        if store:
            stored = getattr(store, '_data', {}) or {}
            settings = stored.get("home_power_settings", {})
            if isinstance(settings, dict):
                return settings
    except Exception:
        pass
    return {}


def _phase_load_management_enabled(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
) -> bool:
    """Return whether the opt-in per-phase EV load manager is configured on."""
    if config_entry is None:
        return False
    settings = normalize_home_power_settings(
        _get_home_power_settings(hass, config_entry)
    )
    return bool(settings.get("phase_load_management_enabled"))


def _phase_load_management_applies(
    hass: HomeAssistant,
    config_entry: ConfigEntry | None,
    params: Mapping[str, Any],
) -> bool:
    """Return whether this is an owned command covered by phase management."""
    if not _phase_load_management_enabled(hass, config_entry):
        return False
    owner_mode = params.get("owner_mode") or params.get("_phase_owner_mode")
    if not owner_mode:
        return False
    # Manual and Boost starts opt in explicitly.  They only carry this flag once
    # they run under the dynamic controller, which is what makes their current
    # commandable; an uncontrolled manual command must still bypass the clamp
    # rather than be counted as a reservation PowerSync cannot actually honour.
    if params.get("phase_load_management_required"):
        return True
    try:
        from .ev_ownership import owner_family

        return owner_family(str(owner_mode)) != "manual"
    except Exception:
        return False


def _phase_current_state_amps(state: Any) -> tuple[float | None, str | None, float]:
    """Return a fresh current reading normalized to amps."""
    if state is None:
        return None, "entity is missing", math.inf
    raw_state = str(getattr(state, "state", "") or "").strip().lower()
    if raw_state in ("", "unknown", "unavailable", "none"):
        return None, f"state is {raw_state or 'empty'}", math.inf
    try:
        value = float(raw_state)
    except (TypeError, ValueError):
        return None, "state is not numeric", math.inf
    if not math.isfinite(value):
        return None, "state is not finite", math.inf

    attributes = getattr(state, "attributes", {}) or {}
    unit = str(attributes.get("unit_of_measurement") or "").strip().lower()
    if unit in ("a", "amp", "amps", "ampere", "amperes"):
        multiplier = 1.0
    elif unit in ("ma", "milliamp", "milliamps", "milliampere", "milliamperes"):
        multiplier = 0.001
    elif unit in ("ka", "kiloamp", "kiloamps", "kiloampere", "kiloamperes"):
        multiplier = 1000.0
    else:
        return None, f"unit {unit or 'is missing'} is not electric current", math.inf

    observed_at = (
        getattr(state, "last_reported", None)
        or getattr(state, "last_updated", None)
    )
    if observed_at is None:
        return None, "reading timestamp is missing", math.inf
    try:
        now = dt_util.utcnow()
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=now.tzinfo)
        age_seconds = max(0.0, (now - observed_at).total_seconds())
    except (AttributeError, TypeError, ValueError):
        return None, "reading timestamp is invalid", math.inf
    if age_seconds > PHASE_CURRENT_FRESHNESS_SECONDS:
        return None, f"reading is stale ({age_seconds:.0f}s)", age_seconds
    return abs(value * multiplier), None, age_seconds


def _phase_loadpoint_footprint(
    params: Mapping[str, Any],
    configured_phases: frozenset[str],
) -> frozenset[str]:
    """Return a safe phase footprint; unknown single-phase uses every phase."""
    if int(params.get("phases", 1) or 1) == 3:
        return configured_phases
    assignment = str(
        params.get("phase_assignment") or params.get("charging_phase") or ""
    ).strip().lower()
    if assignment in configured_phases:
        return frozenset((assignment,))
    return configured_phases


async def _observed_owned_charge_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: Mapping[str, Any],
) -> float | None:
    """Return only a fresh, observed current attributable to one owned EV."""
    current_entity_keys = (
        "observed_charge_current_entity",
        "charger_current_entity",
        "ev_current_entity",
    )
    for key in current_entity_keys:
        entity_id = str(params.get(key) or "").strip()
        if not entity_id:
            continue
        amps, error, _age = _phase_current_state_amps(hass.states.get(entity_id))
        if error is None:
            return amps

    if params.get("charger_type", "tesla") == "tesla" and vehicle_id.startswith("ble_"):
        from ..tesla_ble import get_tesla_ble_charge_current_state

        current = get_tesla_ble_charge_current_state(hass, vehicle_id[4:])
        amps, error, _age = _phase_current_state_amps(
            current
        )
        if error is None and is_current_ev_power_observation(
            getattr(current, "last_reported", None)
            or getattr(current, "last_updated", None)
        ):
            return amps

    power_entities = (
        "observed_charge_power_entity",
        "charger_power_entity",
        "ev_power_entity",
        "ev_power_sensor",
        "power_entity",
    )
    entity_id = next(
        (str(params.get(key) or "").strip() for key in power_entities if params.get(key)),
        "",
    )
    if not entity_id and params.get("charger_type", "tesla") == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        try:
            entity_id = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charger_power|charging_power|charge_power)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            ) or ""
        except Exception:
            entity_id = ""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    observed_at = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    if observed_at is None:
        return None
    now = dt_util.utcnow()
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=now.tzinfo)
    if (now - observed_at).total_seconds() > PHASE_CURRENT_FRESHNESS_SECONDS:
        return None
    power_kw, available = _power_state_kw_reading(state)
    if not available or power_kw < 0:
        return None
    try:
        voltage = max(1.0, float(params.get("voltage", 240) or 240))
        phases = 3 if int(params.get("phases", 1) or 1) == 3 else 1
    except (TypeError, ValueError):
        return None
    return max(0.0, power_kw * 1000.0 / (voltage * phases))


async def _phase_load_managed_target_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    requested_amps: int,
    params: Mapping[str, Any],
) -> int:
    """Return the final site-wide phase-safe target for one owned command."""
    settings = normalize_home_power_settings(
        _get_home_power_settings(hass, config_entry)
    )
    if not settings.get("phase_load_management_enabled"):
        return max(0, int(requested_amps))

    samples: dict[str, PhaseSample] = {}
    telemetry_error: str | None = None
    for phase in required_phases(settings):
        entity_id = settings[f"phase_current_entity_{phase}"]
        amps, error, age_seconds = _phase_current_state_amps(
            hass.states.get(entity_id)
        )
        if error:
            telemetry_error = f"{phase.upper()} {entity_id}: {error}"
            break
        samples[phase] = PhaseSample(
            phase=phase,
            amps=amps or 0.0,
            age_seconds=age_seconds,
            entity_id=entity_id,
        )

    configured_phases = frozenset(required_phases(settings))
    records: list[LoadpointRequest] = []
    active_states = _dynamic_ev_state.get(config_entry.entry_id, {})
    included_current = False
    for active_vehicle_id, state in active_states.items():
        if not state.get("active"):
            continue
        active_params = state.get("params") or {}
        if not _phase_load_management_applies(hass, config_entry, active_params):
            continue
        is_current = active_vehicle_id == vehicle_id
        target = requested_amps if is_current else int(
            state.get("target_amps", state.get("current_amps", 0)) or 0
        )
        observed_amps = await _observed_owned_charge_amps(
            hass, config_entry, active_vehicle_id, active_params
        )
        records.append(LoadpointRequest(
            loadpoint_id=active_vehicle_id,
            requested_amps=target,
            min_amps=_effective_min_charge_amps(active_params, hass),
            max_amps=_effective_max_charge_amps(active_params, hass),
            phases=_phase_loadpoint_footprint(active_params, configured_phases),
            current_amps=float(state.get("current_amps", 0) or 0),
            observed_amps=observed_amps,
            priority=int(state.get("priority", active_params.get("priority", 1)) or 1),
        ))
        included_current = included_current or is_current

    included_ids = {record.loadpoint_id for record in records}
    remembered_targets = _phase_load_management_targets.get(
        config_entry.entry_id, {}
    )
    for remembered_vehicle_id, remembered in remembered_targets.items():
        if remembered_vehicle_id in included_ids:
            continue
        remembered_params = remembered.get("params") or {}
        if not _phase_load_management_applies(
            hass, config_entry, remembered_params
        ):
            continue
        is_current = remembered_vehicle_id == vehicle_id
        remembered_amps = int(remembered.get("amps", 0) or 0)
        target = requested_amps if is_current else remembered_amps
        records.append(LoadpointRequest(
            loadpoint_id=remembered_vehicle_id,
            requested_amps=target,
            min_amps=_effective_min_charge_amps(remembered_params, hass),
            max_amps=_effective_max_charge_amps(remembered_params, hass),
            phases=_phase_loadpoint_footprint(
                remembered_params, configured_phases
            ),
            current_amps=remembered_amps,
            observed_amps=await _observed_owned_charge_amps(
                hass, config_entry, remembered_vehicle_id, remembered_params
            ),
            priority=int(remembered_params.get("priority", 1) or 1),
        ))
        included_current = included_current or is_current

    if not included_current:
        records.append(LoadpointRequest(
            loadpoint_id=vehicle_id,
            requested_amps=requested_amps,
            min_amps=_effective_min_charge_amps(dict(params), hass),
            max_amps=_effective_max_charge_amps(dict(params), hass),
            phases=_phase_loadpoint_footprint(params, configured_phases),
            current_amps=float(params.get("current_charge_amps", 0) or 0),
            observed_amps=await _observed_owned_charge_amps(
                hass, config_entry, vehicle_id, params
            ),
            priority=int(params.get("priority", 1) or 1),
        ))

    try:
        breaker_amps = float(settings.get("max_grid_import_amps") or 0)
        margin_amps = float(settings.get("phase_current_safety_margin_amps") or 0)
    except (TypeError, ValueError):
        breaker_amps = 0.0
        margin_amps = 0.0
        telemetry_error = telemetry_error or "breaker settings are invalid"
    if breaker_amps <= 0 or margin_amps < 0 or margin_amps >= breaker_amps:
        telemetry_error = telemetry_error or "breaker settings are invalid"

    allocation = allocate_phase_currents(
        samples=samples,
        breaker_amps=breaker_amps,
        safety_margin_amps=margin_amps,
        loadpoints=records,
        telemetry_reason=telemetry_error,
    )
    applied_amps = allocation.allocations.get(vehicle_id, 0)
    status = {
        "enabled": True,
        "available": allocation.telemetry_valid,
        "reason": allocation.reasons.get(vehicle_id),
        "telemetry_reason": allocation.telemetry_reason,
        "phase_readings_amps": allocation.phase_readings_amps,
        "phase_budgets_amps": allocation.phase_budgets_amps,
        "limiting_phase": allocation.limiting_phase,
        "requested_amps": max(0, int(requested_amps)),
        "allocated_amps": applied_amps,
        "freshness_seconds": PHASE_CURRENT_FRESHNESS_SECONDS,
    }
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if isinstance(entry_data, dict):
        entry_data["phase_load_management_status"] = status

    # Mirror the same decision onto every managed loadpoint so the normalized
    # endpoint can report per-loadpoint allocation without re-deriving it.
    for allocated_vehicle_id, allocated_amps in allocation.allocations.items():
        loadpoint_state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(
            allocated_vehicle_id
        )
        if not isinstance(loadpoint_state, dict):
            continue
        loadpoint_status = dict(status)
        loadpoint_status["reason"] = allocation.reasons.get(allocated_vehicle_id)
        loadpoint_status["allocated_amps"] = allocated_amps
        if allocated_vehicle_id != vehicle_id:
            loadpoint_status.pop("requested_amps", None)
        loadpoint_state["load_management"] = loadpoint_status

    if telemetry_error:
        _LOGGER.warning(
            "EV phase load management fail-closed for %s: %s",
            vehicle_id,
            telemetry_error,
        )
    elif applied_amps < max(0, int(requested_amps)):
        _LOGGER.info(
            "EV phase load management limited %s from %dA to %dA (%s)",
            vehicle_id,
            requested_amps,
            applied_amps,
            allocation.limiting_phase or "phase budget",
        )
    return applied_amps


def _phase_applied_amps(params: Mapping[str, Any], requested_amps: int) -> int:
    """Return the final amps most recently applied by the command wrapper."""
    try:
        return max(
            0,
            int(
                params.get(
                    "_tesla_entity_range_fallback_amps",
                    params.get(
                        "_phase_load_management_applied_amps",
                        requested_amps,
                    ),
                )
            ),
        )
    except (TypeError, ValueError):
        return max(0, int(requested_amps))


def _get_home_power_max_charge_amps(hass, config_entry) -> Optional[int]:
    """Return configured per-phase max charger speed from Home Power settings."""
    settings = _get_home_power_settings(hass, config_entry)
    if not settings.get("max_charge_speed_enabled"):
        return None
    return _coerce_positive_int(settings.get("max_amps_per_phase"))


def _get_home_power_max_grid_import_kw(hass, config_entry) -> Optional[float]:
    """Return configured site grid import capacity from Home Power settings."""
    settings = _get_home_power_settings(hass, config_entry)
    max_grid_import_amps = _coerce_positive_int(settings.get("max_grid_import_amps"))
    if max_grid_import_amps is None:
        return None

    phases = 3 if settings.get("phase_type") == "three" else 1
    voltage = _coerce_positive_int(settings.get("default_voltage"), 240) or 240
    return round((max_grid_import_amps * voltage * phases) / 1000.0, 3)


def _extract_tesla_site_max_meter_power_kw(data: Any) -> Optional[float]:
    """Return Tesla's max site import limit from site_info/config payloads."""
    if not isinstance(data, dict):
        return None

    for key in (
        "max_site_meter_power_ac",
        "max_site_meter_power",
        "maxSiteMeterPowerAc",
        "MaxSiteMeterPowerAc",
    ):
        value_kw = _coerce_positive_float(data.get(key))
        if value_kw is not None:
            # Tesla cloud site_info normally reports kW here; local config
            # variants may report watts, so normalize large values.
            return round(value_kw / 1000.0 if value_kw > 1000 else value_kw, 3)

    for nested_key in ("site_info", "components", "config"):
        nested_value = _extract_tesla_site_max_meter_power_kw(data.get(nested_key))
        if nested_value is not None:
            return nested_value

    return None


def _get_cached_tesla_max_site_meter_power_kw(hass, config_entry) -> Optional[float]:
    """Return Tesla's cached max site import limit when available."""
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    except Exception:
        return None

    for coord_key in ("tesla_coordinator", "coordinator"):
        coordinator = entry_data.get(coord_key)
        site_info = getattr(coordinator, "_site_info_cache", None) if coordinator else None
        value_kw = _extract_tesla_site_max_meter_power_kw(site_info)
        if value_kw is not None:
            return value_kw

    local_runtime = entry_data.get("powerwall_local") or {}
    local_coordinator = local_runtime.get("coordinator")
    local_snapshot = getattr(local_coordinator, "data", None) if local_coordinator else None
    raw_snapshot = getattr(local_snapshot, "raw", None) if local_snapshot else None
    value_kw = _extract_tesla_site_max_meter_power_kw(raw_snapshot)
    if value_kw is not None:
        return value_kw

    return _extract_tesla_site_max_meter_power_kw(entry_data.get("site_info"))


async def _get_tesla_max_site_meter_power_kw(hass, config_entry) -> Optional[float]:
    """Return Tesla's max site import limit, preferring cached data."""
    cached = _get_cached_tesla_max_site_meter_power_kw(hass, config_entry)
    if cached is not None:
        return cached

    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    except Exception:
        return None

    for coord_key in ("tesla_coordinator", "coordinator"):
        coordinator = entry_data.get(coord_key)
        if not coordinator or not hasattr(coordinator, "async_get_site_info"):
            continue
        try:
            site_info = await coordinator.async_get_site_info()
        except Exception as err:
            _LOGGER.debug("Could not fetch Tesla site_info for max site import: %s", err)
            continue
        value_kw = _extract_tesla_site_max_meter_power_kw(site_info)
        if value_kw is not None:
            return value_kw

    token_getter = entry_data.get("token_getter")
    site_id = entry_data.get("site_id")
    if not token_getter or not site_id:
        return None

    try:
        current_token, current_provider = token_getter()
        if not current_token:
            return None

        import aiohttp

        if current_provider == "teslemetry":
            url = f"https://api.teslemetry.com/api/energy_sites/{site_id}/site_info"
        else:
            url = f"https://fleet-api.prd.na.vn.cloud.tesla.com/api/1/energy_sites/{site_id}/site_info"

        headers = {"Authorization": f"Bearer {current_token}"}
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status != 200:
                    _LOGGER.debug("Failed to get Tesla site_info for max site import: %s", response.status)
                    return None
                data = await response.json()
                return _extract_tesla_site_max_meter_power_kw(data.get("response", {}))
    except Exception as err:
        _LOGGER.debug("Error getting Tesla max site import from site_info: %s", err)

    return None


async def _resolve_max_grid_import_kw(
    hass,
    config_entry,
    params: Optional[dict] = None,
) -> Optional[float]:
    """Resolve site import capacity without bypassing a lower safety limit."""
    if params is None:
        params = {}
    explicit = _coerce_positive_float(params.get("max_grid_import_kw"))
    tesla_limit = await _get_tesla_max_site_meter_power_kw(hass, config_entry)
    # Keep the provider ceiling when a later read is temporarily unavailable.
    if tesla_limit is not None:
        params["_last_tesla_site_import_kw"] = tesla_limit
    else:
        tesla_limit = params.get("_last_tesla_site_import_kw")

    runtime = getattr(hass, "data", {}).get("power_sync", {}).get(
        getattr(config_entry, "entry_id", None), {}
    )
    optimizer = runtime.get("optimization_coordinator")
    optimizer_limit_w = _coerce_positive_float(
        getattr(getattr(optimizer, "_config", None), "max_grid_import_w", None)
    )
    optimizer_limit = optimizer_limit_w / 1000 if optimizer_limit_w is not None else None
    home_power_limit = _get_home_power_max_grid_import_kw(hass, config_entry)

    # An explicit session target is another ceiling, not permission to exceed
    # the site's configured capacity (including when a planner pre-resolves it).
    limits = [
        limit for limit in (explicit, optimizer_limit, tesla_limit, home_power_limit)
        if limit is not None
    ]

    return min(limits) if limits else None


def _resolve_dynamic_max_charge_amps(
    hass,
    config_entry,
    params: dict,
    default: int = 32,
) -> tuple[int, str]:
    """Resolve dynamic EV max amps, giving Home Power max-speed priority."""
    home_max = _get_home_power_max_charge_amps(hass, config_entry)
    if home_max is not None:
        return home_max, "home_power"

    source = params.get("max_charge_amps_source")
    configured = _coerce_positive_int(params.get("max_charge_amps"), default)
    if source:
        return configured or default, str(source)
    if "max_charge_amps" in params:
        return configured or default, "params"
    return default, "default"


def _tesla_connection_observation_timestamp(state: Any) -> Optional[float]:
    """Return a comparable HA observation timestamp when one is available."""
    observed_at = getattr(state, "last_updated", None) or getattr(
        state,
        "last_changed",
        None,
    )
    if observed_at is None:
        return None
    try:
        return float(observed_at.timestamp())
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _reconcile_tesla_connection_observations(
    observations: list[tuple[bool, Optional[float]]],
) -> tuple[Optional[bool], Optional[float]]:
    """Resolve plug-state conflicts only when one observation is clearly newer."""
    if not observations:
        return None, None

    values = {value for value, _observed_at in observations}
    timestamps = [
        observed_at
        for _value, observed_at in observations
        if observed_at is not None
    ]
    newest_timestamp = max(timestamps) if timestamps else None
    if len(values) == 1:
        return observations[0][0], newest_timestamp

    # Missing timestamps or near-simultaneous disagreement must remain
    # fail-closed. A clearly older provider state may be ignored during Tesla
    # integration plug/unplug propagation, which is not atomic across sources.
    if len(timestamps) != len(observations):
        return None, newest_timestamp
    newest_by_value = {
        value: max(
            observed_at
            for observed_value, observed_at in observations
            if observed_value == value and observed_at is not None
        )
        for value in values
    }
    newest_value = max(newest_by_value, key=newest_by_value.get)
    oldest_value = min(newest_by_value, key=newest_by_value.get)
    if (
        newest_by_value[newest_value] - newest_by_value[oldest_value]
        < TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
    ):
        return None, newest_timestamp
    return newest_value, newest_by_value[newest_value]


def _tesla_source_connection_observation(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> tuple[Optional[bool], Optional[float]]:
    """Return a Tesla plug state and source timestamp for one integration."""
    observations: list[tuple[bool, Optional[float]]] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None):
            continue
        entity_id_lower = entity_id.lower()
        state_value = str(state.state).strip().lower()
        if entity_id.startswith("binary_sensor.") and (
            "charge_cable" in entity_id_lower
            or "charge_flap" in entity_id_lower
        ):
            if state_value in ("on", "off"):
                observations.append(
                    (
                        state_value == "on",
                        _tesla_connection_observation_timestamp(state),
                    )
                )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charging|charging_state|charge_state)(?:_\d+)?$",
            entity_id_lower,
        ):
            if state_value in ("charging", "complete", "stopped", "full_charge"):
                observations.append(
                    (True, _tesla_connection_observation_timestamp(state))
                )
            elif state_value in ("disconnected", "not_connected"):
                observations.append(
                    (False, _tesla_connection_observation_timestamp(state))
                )

    return _reconcile_tesla_connection_observations(observations)


def _tesla_source_connection_state(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> Optional[bool]:
    """Return a definitive Tesla plug state for one telemetry source."""
    connection_state, _observed_at = _tesla_source_connection_observation(
        hass,
        entity_ids,
    )
    return connection_state


def _tesla_source_capability(
    hass: HomeAssistant,
    entity_ids: list[str],
) -> dict[str, Any]:
    """Read current, voltage, and phase capability from one Tesla source."""
    caps: list[int] = []
    voltages: list[int] = []
    phases: list[int] = []
    measured_current: Optional[float] = None
    measured_power_kw: Optional[float] = None
    capability_observed_at: Optional[float] = None
    measured_current_observed_at: Optional[float] = None
    measured_power_observed_at: Optional[float] = None

    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None):
            continue
        entity_id_lower = entity_id.lower()
        if entity_id.startswith("number.") and re.search(
            r"_(?:charging_amps|charge_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            cap = _coerce_positive_int(state.attributes.get("max"))
            if cap is not None:
                caps.append(cap)
                observed_at = _tesla_connection_observation_timestamp(state)
                if observed_at is not None:
                    capability_observed_at = max(
                        capability_observed_at or observed_at,
                        observed_at,
                    )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_charge_current_request_max(?:_\d+)?$",
            entity_id_lower,
        ):
            cap = _coerce_positive_int(state.state)
            if cap is not None:
                caps.append(cap)
                observed_at = _tesla_connection_observation_timestamp(state)
                if observed_at is not None:
                    capability_observed_at = max(
                        capability_observed_at or observed_at,
                        observed_at,
                    )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_voltage|charge_voltage)(?:_\d+)?$",
            entity_id_lower,
        ):
            voltage = _coerce_positive_int(state.state)
            if voltage is not None and 100 <= voltage <= 500:
                voltages.append(voltage)
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_phases|charge_phases)(?:_\d+)?$",
            entity_id_lower,
        ):
            phase_count = _coerce_positive_int(state.state)
            if phase_count in (1, 3):
                phases.append(phase_count)
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_current|charge_current)(?:_\d+)?$",
            entity_id_lower,
        ):
            measured_current = _coerce_positive_float(state.state)
            observed_at = _tesla_connection_observation_timestamp(state)
            if measured_current is not None and observed_at is not None:
                measured_current_observed_at = max(
                    measured_current_observed_at or observed_at,
                    observed_at,
                )
            continue
        if entity_id.startswith("sensor.") and re.search(
            r"_(?:charger_power|charge_power|charging_power)(?:_\d+)?$",
            entity_id_lower,
        ):
            measured_power_kw = _coerce_positive_float(state.state)
            unit = str(state.attributes.get("unit_of_measurement") or "").lower()
            if measured_power_kw is not None and unit in ("w", "watts"):
                measured_power_kw /= 1000.0
            observed_at = _tesla_connection_observation_timestamp(state)
            if measured_power_kw is not None and observed_at is not None:
                measured_power_observed_at = max(
                    measured_power_observed_at or observed_at,
                    observed_at,
                )

    if not phases and measured_current and measured_power_kw and voltages:
        inferred = measured_power_kw * 1000.0 / (measured_current * voltages[0])
        if 0.6 <= inferred <= 1.4:
            phases.append(1)
        elif 2.2 <= inferred <= 3.8:
            phases.append(3)

    result = {
        "max_amps": min(caps) if caps else None,
        "voltage": min(voltages) if voltages else None,
        "phases": phases[0] if phases and len(set(phases)) == 1 else None,
        "capability_observed_at": capability_observed_at,
    }
    if measured_current is not None:
        result["measured_current"] = measured_current
        if measured_current_observed_at is not None:
            result["measured_current_observed_at"] = (
                measured_current_observed_at
            )
    if measured_power_kw is not None:
        result["measured_power_kw"] = measured_power_kw
        if measured_power_observed_at is not None:
            result["measured_power_observed_at"] = measured_power_observed_at
    return result


def _tesla_wall_connector_serial(device: Any) -> Optional[str]:
    """Return a normalized Wall Connector serial from an HA device."""
    serial = str(getattr(device, "serial_number", "") or "").strip().upper()
    return serial or None


def _exact_tesla_wall_connector_vehicle_associations(
    hass: HomeAssistant,
    entity_registry: Any,
    device_registry: Any,
) -> dict[str, dict[str, Any]]:
    """Return exact VIN-to-connected-Wall-Connector associations.

    Fleet/Teslemetry and the local Wall Connector integration create separate
    HA devices, but expose the same connector serial. Correlating on that
    physical identifier keeps multiple Wall Connectors independent while
    rejecting conflicting VIN observations for any individual connector.
    """
    try:
        sensor_states = hass.states.async_all("sensor")
        binary_states = hass.states.async_all("binary_sensor")
    except (AttributeError, TypeError):
        return {}

    connected_serials: dict[str, Optional[float]] = {}
    for state in binary_states:
        entity_id = str(getattr(state, "entity_id", "") or "").lower()
        if (
            "wall_connector" not in entity_id
            or "vehicle_connected" not in entity_id
            or str(getattr(state, "state", "") or "").strip().lower() != "on"
        ):
            continue
        registered = entity_registry.entities.get(state.entity_id)
        device = (
            device_registry.async_get(getattr(registered, "device_id", None))
            if registered is not None
            else None
        )
        identifiers = getattr(device, "identifiers", ()) or ()
        if not any(
            len(identifier) >= 1 and identifier[0] == "tesla_wall_connector"
            for identifier in identifiers
        ):
            continue
        serial = _tesla_wall_connector_serial(device)
        if serial:
            # ``last_updated`` can move when unrelated Wall Connector
            # attributes refresh.  The once-per-plug episode identifier must
            # be anchored to the connected boolean's actual state transition.
            changed_at = getattr(state, "last_changed", None)
            try:
                observed_at = (
                    float(changed_at.timestamp())
                    if changed_at is not None
                    else None
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                observed_at = None
            previous = connected_serials.get(serial)
            if previous is None or (
                observed_at is not None and observed_at > previous
            ):
                connected_serials[serial] = observed_at
    if not connected_serials:
        return {}

    identified_vins_by_serial: dict[str, set[str]] = {}
    for state in sensor_states:
        entity_id = str(getattr(state, "entity_id", "") or "").lower()
        if "wall_connector" not in entity_id or "vehicle" not in entity_id:
            continue
        registered = entity_registry.entities.get(state.entity_id)
        if (
            registered is None
            or getattr(registered, "platform", None)
            not in TESLA_EV_INTEGRATIONS
        ):
            continue
        device = device_registry.async_get(
            getattr(registered, "device_id", None)
        )
        serial = _tesla_wall_connector_serial(device)
        if not serial or serial not in connected_serials:
            continue
        candidate = str(getattr(state, "state", "") or "").strip().upper()
        if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", candidate):
            identified_vins_by_serial.setdefault(serial, set()).add(candidate)

    serial_by_vin: dict[str, set[str]] = {}
    for serial, identified_vins in identified_vins_by_serial.items():
        if len(identified_vins) != 1:
            continue
        vin = next(iter(identified_vins))
        serial_by_vin.setdefault(vin, set()).add(serial)
    return {
        vin: {
            "serial": next(iter(serials)),
            "connected_observed_at": connected_serials.get(
                next(iter(serials))
            ),
        }
        for vin, serials in serial_by_vin.items()
        if len(serials) == 1
    }


def _exact_tesla_wall_connector_vehicle_vins(
    hass: HomeAssistant,
    entity_registry: Any,
    device_registry: Any,
) -> set[str]:
    """Return VINs uniquely paired to their own connected Wall Connector."""
    return set(
        _exact_tesla_wall_connector_vehicle_associations(
            hass,
            entity_registry,
            device_registry,
        )
    )


async def _resolve_tesla_active_charger_capability(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_vin: Optional[str],
    *,
    configured_max_amps: Optional[int] = None,
    configured_voltage: int = 240,
    configured_phases: int = 1,
) -> dict[str, Any]:
    """Resolve the charger currently attached to one VIN without guessing.

    Tesla's VIN-scoped charge-current entity exposes the live EVSE pilot limit.
    An explicitly paired BLE bridge is the only anonymous source accepted. If
    connected Wall Connector sensors uniquely identify this vehicle, use the
    VIN-scoped capability instead of a paired bridge that can retain the prior
    EVSE's pilot after a charger swap. Unknown or conflicting associations keep
    the conservative path.
    """
    site_max = _get_home_power_max_charge_amps(hass, config_entry)
    fallback_max = TESLA_UNKNOWN_CHARGER_SAFE_AMPS
    if site_max is not None:
        fallback_max = min(fallback_max, site_max)
    result = {
        "association_known": False,
        "capability_known": False,
        "max_charge_amps": fallback_max,
        "max_charge_amps_source": "safe_unknown_charger",
        "voltage": configured_voltage if configured_voltage > 0 else 240,
        "phases": configured_phases if configured_phases in (1, 3) else 1,
    }
    if not (
        vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
    ):
        return result

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    source_entity_ids: list[tuple[list[str], str]] = []
    normalized_vin = vehicle_vin.upper()
    for device in iter_device_entries(device_registry):
        matches_vin = any(
            len(identifier) >= 2
            and identifier[0] in TESLA_EV_INTEGRATIONS
            and str(identifier[1]).upper() == normalized_vin
            for identifier in device.identifiers
        )
        if not matches_vin:
            continue
        source_entity_ids.append(([
            entity.entity_id
            for entity in entity_registry.entities.values()
            if entity.device_id == device.id
        ], "vin"))

    paired_prefix = _resolve_ble_prefix_for_vehicle(
        hass,
        config_entry,
        vehicle_vin,
    )
    if paired_prefix:
        source_entity_ids.append(([
            f"binary_sensor.{paired_prefix}_charge_flap",
            f"sensor.{paired_prefix}_charging_state",
            f"number.{paired_prefix}_charging_amps",
            f"sensor.{paired_prefix}_charge_current_request_max",
            f"sensor.{paired_prefix}_charge_voltage",
            f"sensor.{paired_prefix}_charger_voltage",
            f"sensor.{paired_prefix}_charger_phases",
            f"sensor.{paired_prefix}_charge_current",
            f"sensor.{paired_prefix}_charge_power",
            f"sensor.{paired_prefix}_charger_power",
        ], "paired_ble"))

    wall_connector_associations = (
        _exact_tesla_wall_connector_vehicle_associations(
            hass, entity_registry, device_registry
        )
    )
    wall_connector_association = wall_connector_associations.get(normalized_vin)
    exact_wall_connector_vehicle = wall_connector_association is not None

    connection_observations: list[
        tuple[bool, Optional[float], dict[str, Any], str]
    ] = []
    for entity_ids, source_kind in source_entity_ids:
        connection_state, observed_at = _tesla_source_connection_observation(
            hass,
            entity_ids,
        )
        if connection_state is None:
            continue
        connection_observations.append(
            (
                connection_state,
                observed_at,
                _tesla_source_capability(hass, entity_ids),
                source_kind,
            )
        )

    connection_state, _observed_at = _reconcile_tesla_connection_observations(
        [
            (source_state, source_observed_at)
            for source_state, source_observed_at, _capability, _source_kind
            in connection_observations
        ]
    )
    if connection_state is None:
        if connection_observations:
            result["max_charge_amps_source"] = "safe_ambiguous_charger"
        return result
    if connection_state is False:
        result["max_charge_amps_source"] = "safe_unplugged"
        return result

    ignored_paired_ble_capability = exact_wall_connector_vehicle and any(
        source_state is True
        and source_kind == "paired_ble"
        and capability.get("max_amps") is not None
        for source_state, _source_observed_at, capability, source_kind
        in connection_observations
    )
    plugged_capabilities = [
        capability
        for source_state, _source_observed_at, capability, source_kind
        in connection_observations
        if source_state is True
        and not (
            exact_wall_connector_vehicle and source_kind == "paired_ble"
        )
    ]
    result["association_known"] = True
    live_caps = [
        capability["max_amps"]
        for capability in plugged_capabilities
        if capability.get("max_amps") is not None
    ]
    if not live_caps:
        result["max_charge_amps_source"] = "safe_unavailable_charger_capability"
        return result

    raw_effective_max = min(live_caps)
    physically_proven_max = None
    if wall_connector_association is not None:
        connected_observed_at = wall_connector_association.get(
            "connected_observed_at"
        )
        for capability in plugged_capabilities:
            measured_current = capability.get("measured_current")
            measured_power_kw = capability.get("measured_power_kw")
            current_observed_at = capability.get(
                "measured_current_observed_at"
            )
            power_observed_at = capability.get("measured_power_observed_at")
            voltage = capability.get("voltage")
            phases = capability.get("phases")
            if not all(
                value is not None
                for value in (
                    measured_current,
                    measured_power_kw,
                    current_observed_at,
                    power_observed_at,
                    voltage,
                    phases,
                    connected_observed_at,
                )
            ):
                continue
            expected_power_kw = (
                float(measured_current) * float(voltage) * int(phases) / 1000.0
            )
            if (
                float(current_observed_at) < float(connected_observed_at)
                or float(power_observed_at) < float(connected_observed_at)
                or abs(float(current_observed_at) - float(power_observed_at))
                > TESLA_CONNECTION_CONFLICT_FRESHNESS_SECONDS
                or float(measured_current) <= raw_effective_max
                or expected_power_kw <= 0
                or not 0.65
                <= float(measured_power_kw) / expected_power_kw
                <= 1.35
            ):
                continue
            proven = max(1, int(float(measured_current)))
            physically_proven_max = max(physically_proven_max or 0, proven)

    if physically_proven_max is not None:
        raw_effective_max = physically_proven_max
    effective_max = raw_effective_max
    if physically_proven_max is not None:
        source = "active_wall_connector_measured"
    else:
        source = (
            "active_wall_connector_vehicle"
            if ignored_paired_ble_capability
            else "active_charger"
        )
    configured_max = _coerce_positive_int(configured_max_amps)
    if configured_max is not None and configured_max < effective_max:
        effective_max = configured_max
        source += "_and_configured_limit"
    if site_max is not None and site_max < effective_max:
        effective_max = site_max
        source += "_and_site_limit"
    result.update({
        "capability_known": True,
        "max_charge_amps": effective_max,
        "max_charge_amps_source": source,
    })
    if ignored_paired_ble_capability or physically_proven_max is not None:
        result["allow_stale_entity_max_override"] = True
        result["prefer_vin_scoped_current_control"] = True

    if wall_connector_association is not None:
        provider_caps = sorted(set(live_caps))
        capability_timestamps = [
            capability.get("capability_observed_at")
            for capability in plugged_capabilities
            if capability.get("max_amps") is not None
            and capability.get("capability_observed_at") is not None
        ]
        capability_observed_at = (
            max(capability_timestamps) if capability_timestamps else None
        )
        connection_observed_at = wall_connector_association.get(
            "connected_observed_at"
        )
        capability_predates_connection = bool(
            physically_proven_max is None
            and connection_observed_at is not None
            and (
                capability_observed_at is None
                or capability_observed_at < connection_observed_at
            )
        )
        expected_ceiling_candidates = [
            value
            for value in (configured_max, site_max)
            if value is not None
        ]
        expected_ceiling = (
            min(expected_ceiling_candidates)
            if expected_ceiling_candidates
            else None
        )
        capability_below_expected_ceiling = bool(
            expected_ceiling is not None
            and expected_ceiling - raw_effective_max >= 2
        )
        result.update({
            "active_wall_connector_serial": wall_connector_association["serial"],
            "wall_connector_connected_observed_at": connection_observed_at,
            "capability_observed_at": capability_observed_at,
            "provider_max_charge_amps": provider_caps,
            "capability_refresh_required": (
                len(provider_caps) > 1
                or capability_predates_connection
                or capability_below_expected_ceiling
            ),
        })

    live_voltages = [
        capability["voltage"]
        for capability in plugged_capabilities
        if capability.get("voltage") is not None
    ]
    if live_voltages and max(live_voltages) - min(live_voltages) <= 10:
        result["voltage"] = min(live_voltages)
    live_phases = [
        capability["phases"]
        for capability in plugged_capabilities
        if capability.get("phases") is not None
    ]
    if live_phases and len(set(live_phases)) == 1:
        result["phases"] = live_phases[0]
    return result


def _get_phases_from_config(hass, config_entry, params):
    """Get charging phases: from params, or fall back to home_power_settings."""
    if "phases" in params and params["phases"] in (1, 3):
        return params["phases"]
    settings = _get_home_power_settings(hass, config_entry)
    if settings:
        phase_type = settings.get("phase_type", "single")
        return 3 if phase_type == "three" else 1
    return 1


async def _dynamic_ev_update_sigenergy_evdc_native_solar(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    state: dict,
    params: dict,
    live_status: dict,
) -> None:
    """Monitor EVDC solar handoff without sending dynamic rate commands."""
    if _sigenergy_native_control_active(config_entry):
        if not state.get("native_solar_mode_attempted"):
            _LOGGER.info(
                "Sigenergy EVDC solar surplus: native/VPP control active; "
                "leaving Remote EMS disabled"
            )
        state["native_solar_mode_attempted"] = True
        state["native_solar_mode_set"] = False
        state["native_solar_mode_skipped"] = "native_control"
        return

    if not state.get("native_solar_mode_attempted"):
        state["native_solar_mode_attempted"] = True
        controller = await _get_sigenergy_controller(config_entry)
        if controller:
            try:
                if await controller.set_self_consumption_mode():
                    state["native_solar_mode_set"] = True
                    _LOGGER.info(
                        "Sigenergy EVDC solar surplus: using native PV-surplus handoff in self-consumption mode"
                    )
                else:
                    state["native_solar_mode_set"] = False
                    _LOGGER.warning(
                        "Sigenergy EVDC solar surplus: failed to set self-consumption mode"
                    )
            except Exception as err:
                state["native_solar_mode_set"] = False
                _LOGGER.warning(
                    "Sigenergy EVDC solar surplus: self-consumption mode failed: %s",
                    err,
                )
            finally:
                await controller.disconnect()
        else:
            state["native_solar_mode_set"] = False
            _LOGGER.warning(
                "Sigenergy EVDC solar surplus: Sigenergy Modbus controller unavailable"
            )

    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    current_ev_kw = await _get_observed_ev_power_kw(
        hass,
        vehicle_id,
        params,
        allow_wall_connector_fallback=False,
        charger_meter_power_kw=await _read_sigenergy_charger_power_kw(
            hass,
            config_entry,
            params,
        ),
    )
    tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)
    state["current_amps"] = 0
    state["target_amps"] = 0
    state["charging_started"] = current_ev_kw > 0.05
    state["allocated_surplus_kw"] = max(0.0, current_ev_kw)
    state["reason"] = (
        "Sigenergy EVDC native solar handoff; PowerSync is monitoring "
        f"grid={grid_power_kw:.1f}kW, ev={current_ev_kw:.1f}kW"
    )

    if current_ev_kw > 0.05 and grid_power_kw > tolerance_kw:
        if not state.get("native_solar_grid_import_logged"):
            state["native_solar_grid_import_logged"] = True
            _LOGGER.warning(
                "Sigenergy EVDC native solar handoff is charging while importing %.1fkW from grid",
                grid_power_kw,
            )
    else:
        state["native_solar_grid_import_logged"] = False


@_decision_trace_scope
@_shared_callback_capability_scope
async def _dynamic_ev_update(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entry_id: str,
    vehicle_id: str = DEFAULT_VEHICLE_ID,
) -> None:
    """Periodic update function for dynamic EV charging.

    Supports two modes:
    - battery_target: Maintains a target battery charge rate (e.g., 5kW into battery)
    - solar_surplus: Only charges EV when there's excess solar

    Battery power convention: Positive = discharging, Negative = charging
    Grid power convention: Positive = importing, Negative = exporting
    """
    from .ev_ownership import owner_family

    vehicles = _dynamic_ev_state.get(entry_id, {})
    state = vehicles.get(vehicle_id)
    if not state or not state.get("active") or state.get("pending_stop"):
        return
    callback_generation = state.get("_shared_pause_generation", 0)

    def _session_is_current() -> bool:
        """Return whether this callback still owns its entry/vehicle state."""
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        return bool(current_state is state and current_state.get("active")
                    and not current_state.get("pending_stop")
                    and current_state.get("_shared_pause_generation", 0) == callback_generation)

    params = state.get("params", {})
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    state["params"] = params

    hold = state.get("_smart_yield_solar_hold")
    if hold:
        try:
            live = await _get_tesla_live_status(hass, config_entry)
        except Exception:
            _LOGGER.debug("Could not verify the live sources during a Smart-to-Solar hold", exc_info=True)
            live = None
        if not _session_is_current() or state.get("_smart_yield_solar_hold") is not hold:
            return
        if _hold_smart_while_solar_pending(hass, config_entry, vehicle_id, live):
            return  # No current write while the independent Solar request is pending.
        intent = _shared_smart_intent(hass, config_entry, vehicle_id, params)
        if intent is True:
            state.pop("_smart_yield_solar_hold", None)  # Smart has since requalified.
        else:
            await _action_stop_ev_charging_dynamic(hass, config_entry, {**params, "vehicle_id": vehicle_id,
                "stop_charging": True, "_expected_state": state, "_expected_pause_lease": hold["lease"],
                "_expected_smart_yield_hold": hold, "reason": "Smart-to-Solar hold expired or became ineligible"})
            return

    # Check which mode we're in
    mode = params.get("dynamic_mode", "battery_target")
    if mode == "solar_surplus":
        # BLE Solar Surplus ticks run every 10 seconds, but a wake/readback can
        # take longer.  Keep one physical vehicle's decision-to-command path
        # single-flight so a later tick cannot duplicate a wake or current
        # attempt while the previous one is still awaiting confirmation.
        lock_key = f"{entry_id}:{vehicle_id}"
        update_lock = _dynamic_ev_solar_update_locks.setdefault(lock_key, asyncio.Lock())
        async with update_lock:
            if not _session_is_current():
                return
            try:
                await _dynamic_ev_update_surplus(hass, config_entry, entry_id, vehicle_id)
            finally:
                headroom = hass.data.get("power_sync", {}).get(entry_id, {}).get("solar_ev_headroom")
                lease = headroom.lease if headroom is not None else None
                if headroom is not None and lease and lease["candidate"][0] == vehicle_id:
                    eligible = headroom.load_eligible if lease.get("load_only") else headroom.eligible
                    if not await eligible(lease["candidate"]) and headroom.lease is lease:
                        await headroom.expire(lease)
        return

    if await _release_dynamic_tesla_if_away(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
        log_prefix="Dynamic EV",
    ):
        return

    if not _session_is_current():
        return

    if await _clear_ble_dynamic_session_if_unplugged(
        hass,
        config_entry,
        vehicle_id,
        params,
        expected_state=state,
    ):
        return

    # Unload can invalidate this callback while the asynchronous unplug probe
    # is in flight.  Never dispatch an outside-window stop for removed state.
    if not _session_is_current():
        return

    # Check time window if stop_outside_window is enabled
    stop_outside_window = params.get("stop_outside_window", False)
    if stop_outside_window:
        time_window_start = params.get("time_window_start")
        time_window_end = params.get("time_window_end")
        timezone = params.get("timezone", "UTC")

        if time_window_start and time_window_end:
            if not _is_inside_time_window(time_window_start, time_window_end, timezone):
                _LOGGER.info("⏰ Dynamic EV: Outside time window, stopping charging")
                if not _session_is_current():
                    return
                target_vehicle_id = (
                    params.get("vehicle_vin")
                    if vehicle_id == DEFAULT_VEHICLE_ID and params.get("vehicle_vin")
                    else vehicle_id
                )
                physical_stop_report: dict[str, Any] = {}
                stop_success = await _action_stop_ev_charging_dynamic(
                    hass,
                    config_entry,
                    {
                        "vehicle_id": target_vehicle_id,
                        "vehicle_vin": target_vehicle_id,
                        "stop_charging": True,
                        "stop_reason": "time window ended",
                        "_physical_stop_report": physical_stop_report,
                    },
                )
                if stop_success and physical_stop_report.get("physical_stop_vehicle_ids"):
                    await _send_expo_push(
                        hass, "EV Charging", "Stopped - time window ended", notification_type="ev_charge_stopped",
                    )
                return

    group_sessions = _smart_schedule_battery_target_states(entry_id)
    if len(group_sessions) > 1:
        group_leader = group_sessions[0][0]
        if vehicle_id != group_leader:
            return
        update_lock = _dynamic_ev_update_locks.setdefault(entry_id, asyncio.Lock())
        async with update_lock:
            group_sessions = _smart_schedule_battery_target_states(entry_id)
            if len(group_sessions) <= 1 or group_sessions[0][0] != vehicle_id:
                return
            await _update_smart_schedule_battery_target_group(
                hass,
                config_entry,
                entry_id,
                group_sessions,
            )
        return

    # Read live state before any single-vehicle rate write. Group sessions do
    # their own shared telemetry read and ownership validation above. This await
    # is a lifecycle boundary: cleanup or takeover makes the callback exit
    # without issuing a stale charger command.
    live_status = await _get_tesla_live_status(hass, config_entry)
    if not _session_is_current():
        _LOGGER.debug(
            "Dynamic EV: Session changed while reading live status for %s; "
            "skipping stale rate update",
            vehicle_id,
        )
        return

    # Battery-target and Smart Schedule sessions need the same live EVSE cap
    # refresh as solar-surplus sessions.
    if not await _refresh_dynamic_tesla_charger_capability(
        hass,
        config_entry,
        entry_id,
        vehicle_id,
        state,
    ):
        return
    if not _session_is_current():
        return
    params = state.get("params") or {}

    prioritise_ev = _prioritise_switch_only_price_level(hass, config_entry, params)
    # The current optimizer interval outranks the battery target at session start.
    target_battery_charge_kw = _resolve_battery_reservation_kw(
        session_target_kw=params.get("target_battery_charge_kw", 5.0),
        reserve_battery_charge=(
            not prioritise_ev and params.get("reserve_battery_charge", True)
        ),
        planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
        max_battery_charge_rate_kw=params.get("max_battery_charge_rate_kw"),
    )
    max_grid_import_kw = (
        await _resolve_max_grid_import_kw(hass, config_entry, params)
        or 12.5
    )
    if not _session_is_current():
        return

    grid_import_tolerance_kw = params.get("grid_import_tolerance_kw", 0.1)  # 100W buffer
    max_inverter_kw = params.get("max_inverter_kw", 10.0)  # PW3=10kW, PW2=5kW per unit

    min_amps = _effective_min_charge_amps(params, hass)
    max_amps = _effective_max_charge_amps(params, hass)
    voltage = params.get("voltage", 240)
    phases = params.get("phases", 1)
    fixed_charge_amps = _coerce_positive_int(params.get("fixed_charge_amps"))
    current_amps = state.get("current_amps", max_amps)
    owner_mode = str(
        params.get("owner_mode")
        or params.get("dynamic_mode")
        or ""
    ).lower()
    if await _reconcile_stopped_smart_schedule_tesla(
        hass,
        config_entry,
        vehicle_id,
        state,
    ):
        current_amps = 0
    if not _session_is_current():
        return
    physical_restart_required = bool(state.get("physical_restart_required"))
    expected_ownership = state.get("ownership")
    grid_rule = (params.get("no_grid_import", False), params.get("_smart_grid_after_floor_pct"))
    no_grid_import = grid_rule[0] or (
        grid_rule[1] is not None and not _smart_grid_after_floor_current(params, live_status)
    )
    scheduled_floor_active = owner_mode == "scheduled" and not no_grid_import

    recovery = _optimized_recovery_rate_scope(hass, config_entry, vehicle_id, state, params)
    if recovery is not None and recovery[0] == 'hold':
        from .ev_charging_planner import get_price_level_executor

        _, price = recovery[1]
        executor = get_price_level_executor()
        if executor is not None and executor.config_entry is config_entry:
            allowed, _, mode_now = await executor.get_charging_decision(price)
            if not _session_is_current():
                return
            refreshed = _optimized_recovery_rate_scope(hass, config_entry, vehicle_id, state, state['params'])
            if refreshed != recovery or current_amps != state.get('current_amps'):
                return  # A new decision arrived during the policy read; let the next tick use it.
            grid_w = (live_status or {}).get('grid_power')
            grid_ok = not no_grid_import or (
                isinstance(grid_w, (int, float)) and not isinstance(grid_w, bool)
                and grid_w <= grid_import_tolerance_kw * 1000
            )
            if allowed and mode_now == 'price_level_recovery' and grid_ok and min_amps <= current_amps <= max_amps:
                state['reason'] = 'Holding confirmed EV rate while awaiting the next recovery plan'
                return
        recovery = ('pause', None)
    params = state.get('params') or params

    def _session_still_owns_vehicle() -> bool:
        current_state = _dynamic_ev_state.get(entry_id, {}).get(vehicle_id)
        if not _session_is_current():
            return False
        current_params = current_state.get("params") or {}
        current_owner_mode = str(
            current_params.get("owner_mode")
            or current_params.get("dynamic_mode")
            or ""
        ).lower()
        if (current_owner_mode != owner_mode or grid_rule != (
            current_params.get("no_grid_import", False), current_params.get("_smart_grid_after_floor_pct"),
        )):
            return False
        current_ownership = current_state.get("ownership")
        return (
            expected_ownership is None
            or current_ownership is expected_ownership
        )

    rate_control_unsupported = (
        params.get("charger_type") == "sigenergy"
        and not params.get("supports_rate_control", True)
    )
    share = None if no_grid_import else _smart_paid_grid_share(hass, config_entry, vehicle_id, params)
    if rate_control_unsupported and share is None:
        state["target_amps"] = current_amps
        state["reason"] = (
            "Sigenergy EVDC one-shot charging active; dynamic rate control is unsupported"
        )
        _LOGGER.debug("Dynamic EV: %s", state["reason"])
        return

    # Hard inverter cap: even if reactive logic miscalculates, amps never exceed inverter capacity
    # A switch-only EVSE still draws its physical full rate when enabled.
    uncapped_max_amps = max_amps
    if no_grid_import:
        inverter_max_amps = int((max_inverter_kw * 1000) / (voltage * phases))
        if max_amps > inverter_max_amps:
            _LOGGER.debug(
                f"Dynamic EV: Capping max_amps {max_amps}A → {inverter_max_amps}A "
                f"(inverter={max_inverter_kw}kW, {phases}-phase)"
            )
            max_amps = inverter_max_amps

    if fixed_charge_amps and recovery is None:
        fixed_amps = max(min_amps, min(max_amps, fixed_charge_amps))
        if state.get("_policy_input_gaps"):
            fixed_amps = current_amps if fixed_amps >= current_amps else 0
        if not _active_shared_sigen_limit(hass, params, state):
            state["target_amps"] = fixed_amps
        if (abs(fixed_amps - current_amps) >= 1
                or (fixed_amps > 0 and _has_pending_sigen_limit(state))):
            if (
                physical_restart_required
                and not _tesla_dynamic_restart_due(state)
            ):
                return
            if not _session_is_current():
                return
            _LOGGER.info(
                f"⚡ Dynamic EV: Holding fixed charge rate {fixed_amps}A "
                f"(current={current_amps}A)"
            )
            amps_set = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                fixed_amps,
                params,
            )
            if not _session_is_current():
                return
            success = amps_set
            if amps_set and physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
                start_params = dict(params)
                start_params["vehicle_vin"] = (
                    vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
                )
                start_params["amps"] = fixed_amps
                success = await _action_start_ev_charging(
                    hass,
                    config_entry,
                    start_params,
                    context=None,
                )
                if not _session_is_current():
                    return
                if success:
                    state["last_start_command_at"] = datetime.now().astimezone()
                    state["charging_started"] = True
                    state.pop("physical_restart_required", None)
                else:
                    _LOGGER.warning(
                        "Dynamic EV: Failed to restart stopped Tesla charging "
                        "at fixed %sA",
                        fixed_amps,
                    )
            if success:
                applied_amps = _phase_applied_amps(params, fixed_amps)
                state["current_amps"] = applied_amps
                state["target_amps"] = applied_amps
            elif not amps_set:
                _LOGGER.warning(f"Dynamic EV: Failed to set fixed amps to {fixed_amps}A")
        return

    entry_data = hass.data.get('power_sync', {}).get(entry_id, {})
    optimizer = entry_data.get('optimization_coordinator')
    continuation = getattr(optimizer, '_adopted_shared_price_continuation', None) or {}
    action_lookup = getattr(optimizer, '_get_current_action', None)
    action = action_lookup() if continuation and callable(action_lookup) else None
    action_start = getattr(action, 'timestamp', None)
    bridge_slot = bool(
        continuation and isinstance(action_start, datetime)
        and continuation['schedule'] is getattr(optimizer, '_current_schedule', None)
        and continuation['timestamp'].timestamp() == action_start.timestamp()
        and continuation['request']['profile'] == params.get('active_logical_vehicle_id')
    )
    bridge_ok = False
    if bridge_slot and callable(action_lookup):
        from .ev_charging_planner import get_price_level_executor

        request = continuation['request']
        executor = get_price_level_executor()
        if (live_status and executor is not None and executor.config_entry is config_entry
                and 0 < current_amps <= continuation['amps']
                and continuation['timestamp'].timestamp() <= dt_util.now().timestamp() < continuation['expires_epoch']
                and callback_generation == continuation['pause_generation']
                and state.get('session_id') == continuation['session_id']
                and _running_price_continuation(hass, config_entry, vehicle_id, request) is continuation['runtime']):
            allowed, _, price_mode = await executor.get_charging_decision(request['price_cents'])
            if (not _session_is_current()
                    or continuation is not getattr(optimizer, '_adopted_shared_price_continuation', None)
                    or action is not action_lookup()):
                return
            bridge_ok = bool(allowed and price_mode == request['mode']
                and continuation['timestamp'].timestamp() <= dt_util.now().timestamp() < continuation['expires_epoch']
                and state.get('session_id') == continuation['session_id']
                and state.get('current_amps') == current_amps
                and _running_price_continuation(hass, config_entry, vehicle_id, request) is continuation['runtime'])
    if not live_status:
        if share is None and not bridge_slot and recovery != ('pause', None):
            _LOGGER.debug("Dynamic EV: Could not get live status, keeping current amps")
            return
        # Missing telemetry never authorizes an increase or any solar credit.
        live_status = {}
    missing_site_status = not live_status

    if prioritise_ev and recovery != ('pause', None):
        grid_power = live_status.get("grid_power")
        if (
            isinstance(grid_power, bool)
            or not isinstance(grid_power, (int, float))
            or not math.isfinite(grid_power)
        ):
            _LOGGER.debug("Dynamic EV: No valid grid power for switch-only Price Level adjustment")
            return

    # Convert to kW for cleaner math (matching HA automation)
    # battery_power: Positive = discharging, Negative = charging
    battery_power_kw = (live_status.get("battery_power", 0) or 0) / 1000
    grid_power_kw = (live_status.get("grid_power", 0) or 0) / 1000
    site_ev_power_kw = _live_status_power_kw(live_status, "ev_power")
    observed_ev_power_kw = site_ev_power_kw
    paired_evac_kw = None
    boost = state.get("_evac_smart_boost_start")
    native_evac = params.get("charger_type") == "sigenergy" and params.get("sigenergy_charger_type") == "evac"
    if native_evac and params.get("shared_loadpoint_binding"):
        from ..ev_load import ObservedEvLoadSnapshot

        # A fleet reading is valid for site accounting, never as the draw to
        # subtract from this charger's optimizer ceiling. Prefer the paired
        # native sample, then the canonical (possibly alias-backed) meter.
        paired_evac_kw = _evac_meter_kw_at_site_sample(live_status, tolerance_kw=grid_import_tolerance_kw)
        own_kw = paired_evac_kw
        if own_kw is None:
            snapshot = entry_data.get("observed_ev_load_snapshot")
            if isinstance(snapshot, ObservedEvLoadSnapshot):
                own_kw = next((reading.power_kw for reading in snapshot.components
                               if reading.physical_load_key == "sigenergy:evac"
                               and is_current_ev_power_observation(reading.observed_at)), None)
        observed_ev_power_kw = own_kw or 0.0
    elif native_evac and share is not None:
        # Preserve the legacy non-shared controller's metering behavior.
        paired_evac_kw = _evac_meter_kw_at_site_sample(live_status, tolerance_kw=grid_import_tolerance_kw)
        if paired_evac_kw is not None:
            observed_ev_power_kw = paired_evac_kw
    elif share is not None and params.get("charger_type") == "generic" and current_amps == min_amps:
        paired = _generic_evac_boost_observation(hass, config_entry, params)
        if paired is not None and paired[0].get("evac_plant_observed_at") == live_status.get("evac_plant_observed_at"):
            paired_evac_kw = observed_ev_power_kw = paired[1]
    current_ev_power_kw = (
        observed_ev_power_kw
        if observed_ev_power_kw > 0.05
        else (current_amps * voltage * phases) / 1000
    )
    if params.get("shared_loadpoint_binding") and (native_evac or paired_evac_kw is not None):
        site_ev_power_kw = max(site_ev_power_kw, observed_ev_power_kw)
    else:
        site_ev_power_kw = current_ev_power_kw
    solar_power_kw = _live_status_power_kw(live_status, "solar_power")
    home_load_kw = _non_ev_home_load_kw(live_status, site_ev_power_kw)
    battery_soc = live_status.get("battery_soc", 0) or 0

    # Target battery power in same convention (negative = charging)
    # If target_battery_charge_kw = 5, we want battery_power = -5 kW
    target_battery_power_kw = -target_battery_charge_kw

    # A battery near full, or one whose lower acceptance has been learned from
    # consistent live samples, can taper naturally. The EV uses only the
    # resulting site budget and sheds current if battery demand returns.
    battery_full = battery_soc >= _BATTERY_TAPER_BYPASS_SOC

    # Battery deficit: How much more the battery should be charging
    # Positive deficit = battery is charging MORE than target (surplus available for EV)
    # Negative deficit = battery isn't meeting charge target
    battery_deficit_kw = target_battery_power_kw - battery_power_kw

    # Grid headroom: How much more we could import before hitting limit
    grid_headroom_kw = max_grid_import_kw - grid_power_kw
    acceptance_learner = state.setdefault("_battery_acceptance_learner", {})
    effective_battery_target_kw, acceptance_learned = (
        _effective_battery_charge_reserve_kw(
            acceptance_learner,
            battery_power_kw=battery_power_kw,
            battery_soc=battery_soc,
            target_battery_charge_kw=target_battery_charge_kw,
            grid_headroom_kw=grid_headroom_kw,
        )
    )

    battery_charging_kw = max(0.0, -battery_power_kw)  # positive when battery is charging
    ev_relevant_grid_kw = grid_power_kw - battery_charging_kw
    if prioritise_ev:
        # Leave battery taper to the inverter and budget only measured grid headroom.
        available_power_kw = grid_headroom_kw
    elif effective_battery_target_kw > 0:
        available_power_kw = _battery_target_available_kw(
            grid_headroom_kw,
            effective_battery_target_kw,
            battery_charging_kw,
            acceptance_learned=acceptance_learned,
        )
    elif no_grid_import:
        available_power_kw = grid_headroom_kw
    elif acceptance_learned:
        available_power_kw = grid_headroom_kw
        if scheduled_floor_active and current_amps > 0:
            min_power_delta_kw = (
                (min_amps - current_amps) * voltage * phases
            ) / 1000
            available_power_kw = max(
                available_power_kw,
                min_power_delta_kw,
            )
    elif battery_deficit_kw > 0.1:
        # Battery has surplus beyond target — available for EV
        available_power_kw = battery_deficit_kw
    elif battery_deficit_kw < -0.2:
        # Battery is NOT meeting its charge target — EV is consuming too much.
        # Reduce EV amps by accounting for both the battery shortfall and grid headroom.
        # deficit is negative (e.g. -1.4kW means battery needs 1.4kW more),
        # grid_headroom is positive (e.g. 0.2kW still available on grid).
        # Net: if deficit=-1.4 and headroom=0.2, available = -1.4 + 0.2 = -1.2kW → reduce EV
        available_power_kw = battery_deficit_kw + grid_headroom_kw
    else:
        available_power_kw = grid_headroom_kw

    # Hard ceiling for every branch above: never command EV load that pushes
    # site import past the meter limit. The battery-surplus branch spends the
    # battery's own grid-charging draw, which is not spare capacity. The
    # scheduled minimum-rate floor below still overrides this at amp level.
    available_power_kw = min(available_power_kw, grid_headroom_kw)
    if no_grid_import:
        # An idle ESS does not authorize grid use. Apply the ceiling even when
        # the battery target already computed a smaller site power budget.
        # Within meter tolerance, keep the existing rate instead of ratcheting
        # battery-backed charging down at every update.
        grid_reactive_kw = (
            0.0 if abs(ev_relevant_grid_kw) <= grid_import_tolerance_kw
            else -(ev_relevant_grid_kw + grid_import_tolerance_kw)
        )
        available_power_kw = min(
            available_power_kw,
            max_inverter_kw - max(0, home_load_kw) - site_ev_power_kw,
            grid_reactive_kw,
        )

    # When the optimizer has co-planned the car against prices and the import
    # limit, its figure for this interval is a ceiling. Deliberately a ceiling
    # and not a setpoint: reactive control may still cut below it for live
    # conditions, and a stale or absent plan can never strand a plugged-in car
    # at zero. Start/stop stays with the EV planner.
    nonpositive_waiting = False
    if params.get('shared_loadpoint_binding') and _nonpositive_shared_price_requires_grant(entry_data, params):
        if _shared_opportunity_handover_adopted(hass, config_entry, vehicle_id, params, allow_zero=True):
            planned_ev_charge_kw = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)[3]
        else:
            # No adopted answer to this live request. Don't raise the rate or
            # mistake a later forecast/old tariff's zero for a new verdict.
            planned_ev_charge_kw = None
            nonpositive_waiting = True
    elif recovery is None:
        planned_ev_charge_kw = _optimizer_planned_ev_charge_kw(hass, config_entry, vehicle_id, params)
    else:
        planned_ev_charge_kw = recovery[1] if recovery[0] == 'live' else 0.0
    if (
        planned_ev_charge_kw == 0
        and params.get("owner_mode") == "smart_schedule"
        and _smart_schedule_has_fresh_free_grid_authorization(
            config_entry, vehicle_id, hass, params
        )
    ):
        _LOGGER.debug(
            "Dynamic EV: ignoring conflicting optimizer zero for fresh "
            "free-grid Smart Schedule authorization on %s",
            vehicle_id,
        )
        planned_ev_charge_kw = None
    params["_enforce_smart_paid_rate"] = share is not None
    if share is not None:
        other_kw = sum(
            _dynamic_ev_commanded_power_kw(other)
            for identifier, other in _dynamic_ev_state.get(entry_id, {}).items()
            if identifier != vehicle_id and other.get("active")
        )
        live_solar_kw, live_battery_kw = _smart_grid_share_live_sources_kw(
            live_status, effective_battery_target_kw,
            ev_kw_at_sample=0.0 if boost is not None and paired_evac_kw is None else paired_evac_kw,
        )
        share_kw, _, _ = _smart_grid_share_rate_kw(
            hass, config_entry, share, (live_solar_kw - other_kw, live_battery_kw - other_kw), state
        )
        planned_ev_charge_kw = (share_kw if planned_ev_charge_kw is None
                                else min(planned_ev_charge_kw, share_kw))
    if boost is not None:
        # Only a post-command, matched EV/site sample can clear the pilot.
        # On a failed check the existing guarded zero-amp path settles a stop.
        boost_soc = live_status.get("battery_soc")
        if (_datetime_is_after(live_status.get("evac_site_observed_at"), boost["started_at"])
                and paired_evac_kw is not None
                and 0.05 < paired_evac_kw <= min_amps * voltage * phases / 1000 + grid_import_tolerance_kw
                and isinstance(boost_soc, (int, float)) and not isinstance(boost_soc, bool)
                and boost["cutoff"] < boost_soc <= 100
                and _evac_battery_boost_cutoff(config_entry) == boost["cutoff"]
                and _evac_smart_boost_tariff_allowed(hass, config_entry, params)
                and share is not None and planned_ev_charge_kw is not None
                and planned_ev_charge_kw + 1e-6 >= paired_evac_kw
                and grid_power_kw <= max(0.0, boost["baseline_grid_kw"]) + share[0] + grid_import_tolerance_kw):
            state.pop("_evac_smart_boost_start", None)
        else:
            planned_ev_charge_kw = 0.0
    if planned_ev_charge_kw is not None:
        available_power_kw = min(
            available_power_kw,
            planned_ev_charge_kw - current_ev_power_kw,
        )

    # Convert available power to amps (P = V × I × phases for AC charging)
    available_amps = (available_power_kw * 1000) / (voltage * phases)

    # Calculate new target amps
    raw_new_amps = current_amps + available_amps
    if scheduled_floor_active and current_amps > 0 and raw_new_amps + 1e-9 < min_amps:
        new_amps = min_amps
    elif raw_new_amps + 1e-9 < min_amps:
        new_amps = 0
    else:
        new_amps = int(round(max(min_amps, min(max_amps, raw_new_amps))))
        if params.get("charger_type") in ("generic", "sigenergy"):
            # Rounding must not grant an extra amp beyond live site headroom.
            site_ceiling_amps = max(0, math.floor(
                current_amps + grid_headroom_kw * 1000 / (voltage * phases) + 1e-9
            ))
            new_amps = min(new_amps, site_ceiling_amps)
            if 0 < new_amps < min_amps:
                new_amps = 0
    optimizer_ceiling_amps = _optimizer_ev_ceiling_amps(
        planned_ev_charge_kw,
        voltage=voltage,
        phases=phases,
        min_amps=min_amps,
        max_amps=max_amps,
    )
    # Retaining an already delivered minimum is different from authorizing a
    # start or an increase. The nominal watts-per-amp estimate cannot veto
    # a verified operating point that fits the adopted and live budgets.
    if (params.get("shared_loadpoint_binding") and share is not None
            and current_amps == min_amps <= max_amps and optimizer_ceiling_amps == 0
            and paired_evac_kw is not None and 0.05 < paired_evac_kw
            and planned_ev_charge_kw is not None and planned_ev_charge_kw + 1e-6 >= paired_evac_kw
            and available_power_kw >= -1e-6 and grid_headroom_kw >= -1e-6
            and grid_power_kw <= share[0] + grid_import_tolerance_kw
            and not _site_sample_predates_ev_rate_change(live_status, state)):
        optimizer_ceiling_amps = new_amps = min_amps
    if optimizer_ceiling_amps is not None:
        new_amps = min(new_amps, optimizer_ceiling_amps)
    if bridge_slot:
        # Continuation is permission to keep an existing rate, never to
        # start, resume, increase, or issue a new paid positive command.
        new_amps = (current_amps if bridge_ok and planned_ev_charge_kw is not None
                    and planned_ev_charge_kw >= continuation['kw'] - 1e-6
                    and new_amps >= current_amps else 0)
    if missing_site_status or nonpositive_waiting:
        new_amps = min(new_amps, current_amps)
    if rate_control_unsupported:
        # One-shot EVDC sessions must pause instead of issuing a down-rate.
        new_amps = 0 if optimizer_ceiling_amps is not None and optimizer_ceiling_amps < current_amps else current_amps

    if params.get("charger_type") == "generic":
        from .shared_loadpoint import binding_for_entry, shared_physical_charger_fields
        amps_entity = params.get("charger_amps_entity")
        if binding_for_entry(config_entry) is not None:
            amps_entity = shared_physical_charger_fields(config_entry).get("charger_amps_entity")
        if not amps_entity:
            # A switch-only EVSE cannot enforce a reduced positive rate. Compare
            # against its physical full rate, not the inverter-capped maximum.
            full_rate_fits = new_amps >= uncapped_max_amps
            if prioritise_ev:
                full_rate_fits = full_rate_fits and raw_new_amps + 1e-9 >= uncapped_max_amps
            new_amps = uncapped_max_amps if full_rate_fits else 0

    if state.get("_policy_input_gaps"):
        new_amps = current_amps if new_amps >= current_amps else 0

    if (new_amps > current_amps and not rate_control_unsupported
            and params.get("charger_type") in {"generic", "sigenergy"}
            and _site_sample_predates_ev_rate_change(live_status or {}, state)):
        # Do not spend the cached headroom again. Reductions are never delayed.
        new_amps = current_amps

    try:
        observer = hass.data.get('power_sync', {}).get(entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            observer.emit('ev', {
                'event': 'battery_target_decision', 'trace_id': _current_decision_trace(), 'owner_mode': owner_mode,
                'grid_limit_kw': max_grid_import_kw, 'grid_power_kw': grid_power_kw,
                'battery_target_kw': target_battery_charge_kw,
                'battery_effective_target_kw': effective_battery_target_kw,
                'battery_power_kw': battery_power_kw, 'battery_soc': battery_soc,
                'solar_power_kw': solar_power_kw, 'home_load_kw': home_load_kw,
                'ev_power_kw': observed_ev_power_kw, 'available_power_kw': available_power_kw,
                'planned_ev_kw': planned_ev_charge_kw, 'current_amps': current_amps,
                'smart_paid_grid_ceiling_kw': share[0] if share is not None else None,
                'requested_amps': new_amps, 'min_amps': min_amps, 'max_amps': max_amps,
            })
    except Exception:
        pass  # Diagnostics must not influence charging decisions.

    # In no_grid_import mode, respond immediately to grid imports (don't wait for 1A threshold)
    # Use ev_relevant_grid_kw (excludes battery charging) to avoid throttling due to
    # intentional home battery grid-charging by the LP optimizer
    if no_grid_import and ev_relevant_grid_kw > grid_import_tolerance_kw:
        # We're importing (beyond battery charging) - reduce aggressively
        if new_amps < current_amps:
            _LOGGER.info(
                f"⚡ No-grid-import: Grid importing {grid_power_kw:.2f}kW "
                f"(battery_charging={battery_charging_kw:.2f}kW, "
                f"ev_relevant={ev_relevant_grid_kw:.2f}kW, inverter_max={max_inverter_kw:.1f}kW), "
                f"reducing to {new_amps}A"
            )
            success = await _set_vehicle_amps(hass, config_entry, vehicle_id, new_amps, params)
            if not _session_is_current():
                return
            if success:
                applied = _phase_applied_amps(params, new_amps)
                if applied != current_amps:
                    state["_ev_rate_changed_at"] = datetime.now(dt_timezone.utc)
                state["current_amps"] = applied
            return

    _LOGGER.debug(
        f"Dynamic EV: battery={battery_power_kw:.1f}kW (target={target_battery_power_kw:.1f}kW), "
        f"solar={solar_power_kw:.1f}kW, home_load={home_load_kw:.1f}kW, "
        f"deficit={battery_deficit_kw:.1f}kW, grid={grid_power_kw:.1f}kW (max={max_grid_import_kw:.1f}kW), "
        f"headroom={grid_headroom_kw:.1f}kW, available={available_power_kw:.1f}kW, "
        f"battery_reserve={effective_battery_target_kw:.1f}kW, "
        f"ev_plan={('%.1fkW' % planned_ev_charge_kw) if planned_ev_charge_kw is not None else 'none'}, "
        f"current={current_amps}A, target={new_amps}A, no_grid_import={no_grid_import}"
        f"{', battery_full=True' if battery_full else ''}"
        f"{', battery_acceptance_learned=True' if acceptance_learned else ''}"
        f"{', prioritise_switch_only_ev=True' if prioritise_ev else ''}"
    )

    # Only update if change is >= 1 amp (avoid constant micro-adjustments)
    if (abs(new_amps - current_amps) >= 1
            or (new_amps > 0 and _has_pending_sigen_limit(state))):
        _LOGGER.info(
            f"⚡ Dynamic EV: Adjusting from {current_amps}A to {new_amps}A "
            f"(battery={battery_power_kw:.1f}kW, grid={grid_power_kw:.1f}kW, "
            f"solar={solar_power_kw:.1f}kW, home_load={home_load_kw:.1f}kW, "
            f"available={available_power_kw:.1f}kW)"
        )
        tesla_restart_required = (
            params.get("charger_type", "tesla") == "tesla"
            and current_amps <= 0
            and new_amps > 0
        )
        if (
            tesla_restart_required
            and physical_restart_required
            and not _tesla_dynamic_restart_due(state)
        ):
            return
        if not _session_still_owns_vehicle():
            _LOGGER.debug(
                "Dynamic EV: Session changed before applying %sA to %s",
                new_amps,
                vehicle_id,
            )
            return
        amps_set = await _set_vehicle_amps(
            hass,
            config_entry,
            vehicle_id,
            new_amps,
            params,
        )
        if not _session_is_current():
            return
        if (amps_set is False and share is not None and 0 < new_amps < current_amps
                and _session_still_owns_vehicle()
                and not _active_shared_sigen_limit(hass, params, state)):
            # If the charger rejected a mandatory reduction, pause via its
            # ordinary ownership/settlement path instead of retaining the rate.
            new_amps = 0
            amps_set = await _set_vehicle_amps(hass, config_entry, vehicle_id, 0, params)
            if not _session_is_current():
                return
        applied_amps = _phase_applied_amps(params, new_amps)
        success = amps_set
        if amps_set and tesla_restart_required and applied_amps > 0:
            if not _session_still_owns_vehicle():
                _LOGGER.debug(
                    "Dynamic EV: Session changed while applying %sA to %s; "
                    "skipping stale restart",
                    new_amps,
                    vehicle_id,
                )
                return
            start_params = dict(params)
            start_params["vehicle_vin"] = (
                vehicle_id if vehicle_id != DEFAULT_VEHICLE_ID else None
            )
            start_params["amps"] = applied_amps
            if physical_restart_required:
                state["last_physical_restart_attempt_at"] = (
                    datetime.now().astimezone()
                )
            success = await _action_start_ev_charging(
                hass,
                config_entry,
                start_params,
                context=None,
            )
            if not _session_is_current():
                return
            if not success:
                _LOGGER.warning(
                    "Dynamic EV: Failed to restart Tesla charging at %sA",
                    applied_amps,
                )
        if success:
            if applied_amps != current_amps:
                state["_ev_rate_changed_at"] = datetime.now(dt_timezone.utc)
            state["current_amps"] = applied_amps
            state["target_amps"] = applied_amps
            if tesla_restart_required:
                state["last_start_command_at"] = datetime.now().astimezone()
                state["charging_started"] = True
                state.pop("physical_restart_required", None)
        elif not amps_set:
            _LOGGER.warning(f"Dynamic EV: Failed to set amps to {new_amps}A")

    # Update session tracking (battery target mode)
    try:
        from ..const import DOMAIN
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if session_manager and not _session_energy_tracked_by_charger_poll(params):
            if current_amps > 0 and new_amps > 0:
                # Session update - still charging
                is_solar = _is_ev_charging_from_solar(live_status, current_ev_power_kw)
                import_price, export_price = _get_current_ev_prices(hass, entry_id)

                await session_manager.update_session(
                    vehicle_id=vehicle_id,
                    power_kw=current_ev_power_kw,
                    amps=current_amps,
                    is_solar=is_solar,
                    import_price_cents=import_price,
                    export_price_cents=export_price,
                )
            elif current_amps > 0 and new_amps == 0 and state.get("current_amps") == 0:
                # Session end - charging stopped
                end_soc_kwargs: dict[str, Any]
                if params.get("shared_loadpoint_binding"):
                    end_soc_kwargs = _shared_session_end_soc_provenance(
                        hass, config_entry, params
                    )
                else:
                    end_soc_kwargs = {
                        "end_soc": await _ev_session_soc(hass, config_entry, vehicle_id, params),
                    }
                await session_manager.end_session(
                    vehicle_id=vehicle_id,
                    reason="battery_target_stop",
                    expected_session_id=state.get("session_id"),
                    **end_soc_kwargs,
                )
                _LOGGER.debug(f"Dynamic EV: Ended session for {vehicle_id}")
    except Exception as e:
        _LOGGER.debug(f"Dynamic EV: Session tracking failed: {e}")


async def _action_start_ev_charging_dynamic(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Start dynamic EV charging that adjusts charge rate based on battery/grid or solar surplus.

    Supports two modes:
    - battery_target: Maintains target battery charge rate while EV charges
    - solar_surplus: Only charges EV when there's excess solar (battery priority)

    Parameters (battery_target mode):
        target_battery_charge_kw: Target battery charge rate in kW (default 5.0)
        max_grid_import_kw: Max grid import allowed (default 12.5)
        no_grid_import: If True, prevent ALL grid imports by dynamically adjusting
            EV charge rate. Useful for overnight Powerwall-to-EV charging. (default False)
        grid_import_tolerance_kw: Small buffer to prevent oscillation (default 0.1 = 100W)
        max_inverter_kw: Maximum inverter output capacity in kW (default 10.0 = single PW3).
            PW2: 5kW per unit, PW3: 10kW per unit. Used with no_grid_import to proactively
            limit EV charging based on available inverter headroom.

    Parameters (solar_surplus mode):
        household_buffer_kw: Buffer to keep from surplus (default 0.5)
        surplus_calculation: Method - "grid_based" or "direct" (default grid_based)
        min_battery_soc: Don't start/continue until home battery >= this % (default 80)
        pause_below_soc: Pause EV charging if home battery drops below this % (default 70)
        sustained_surplus_minutes: Wait time before starting (default 2)
        stop_delay_minutes: Wait time before stopping (default 5)
        dual_vehicle_strategy: "even", "priority_first", "priority_only" (default priority_first)
        allow_parallel_charging: Allow EV charging while battery is still charging if surplus
            exceeds max_battery_charge_rate_kw (default False)
        max_battery_charge_rate_kw: Maximum charge rate of your battery system in kW (default 5.0).
            Single PW2/PW3 = 5kW, dual = 10kW, triple = 15kW. When allow_parallel_charging is
            enabled, EV charging starts when solar exceeds this rate, even if battery isn't full.

    Common parameters:
        dynamic_mode: "battery_target" or "solar_surplus" (default battery_target)
        owner_mode: Business mode that owns the session, e.g. smart_schedule,
            price_level_recovery, scheduled, solar_surplus. Defaults to dynamic_mode.
        min_charge_amps: Minimum EV charge amps (default 5)
        max_charge_amps: Maximum EV charge amps (default 32)
        voltage: Assumed charging voltage (default 240)
        stop_outside_window: Stop when outside time window (default False)
        vehicle_vin: Optional VIN to filter by specific vehicle
        charger_type: "tesla", "ocpp", "generic", or "zaptec" (default tesla)
        priority: Vehicle priority for dual-vehicle setups (default 1)
    """
    from ..const import DOMAIN

    diagnostic_token = trace_token = None
    try:
        if ('_opportunity_generation' in params and hass.data.get(DOMAIN, {}).get(
                config_entry.entry_id, {}).get('decision_diagnostics') is not None):
            from uuid import uuid4
            task = asyncio.current_task()
            diagnostic_token = _opportunity_diagnostic_scope.set((task, hass, config_entry, {}))
            if _current_decision_trace() is None:
                trace_token = _decision_trace_id.set((task, uuid4().hex))
    except Exception:
        pass
    try:
        async with _start_dynamic_lock:
            from .ev_start_refusals import record_start_refusal, start_refusal_scope

            task = asyncio.current_task()
            token = _dynamic_start_lock_task.set(task)
            caller_scope = start_refusal_scope.get()
            refusal = caller_scope[1] if caller_scope is not None and caller_scope[0] is task else []
            refusal_token = start_refusal_scope.set((task, refusal))
            try:
                result = await _action_start_ev_charging_dynamic_locked(
                    hass, config_entry, params, context
                )
                if result is False and params.get("charger_type") in ("generic", "sigenergy"):
                    record_start_refusal(hass, config_entry, params, refusal[-1] if refusal else "unconfirmed")
                return result
            finally:
                start_refusal_scope.reset(refusal_token)
                _dynamic_start_lock_task.reset(token)
    finally:
        if trace_token is not None:
            _decision_trace_id.reset(trace_token)
        if diagnostic_token is not None:
            _opportunity_diagnostic_scope.reset(diagnostic_token)


def _consume_recovered_solar_surplus_continuation_amps(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    vehicle_id: str,
    params: dict,
) -> Optional[int]:
    """Return live amps for one safely recoverable Solar Surplus session."""
    if (
        params.get("charger_type", "tesla") != "tesla"
        or len(str(vehicle_id)) != 17
        or not str(vehicle_id).isalnum()
    ):
        return None

    from .ev_ownership import consume_recovered_ev_ownership

    recovered = consume_recovered_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        expected_owner_family="solar_surplus",
    )
    if recovered is None:
        return None

    def reject(reason: str) -> None:
        _LOGGER.info(
            "Solar surplus EV: not resuming recovered session for %s because %s",
            vehicle_id,
            reason,
        )

    if recovered.get("charger_type") != "tesla":
        reject("the recovered charger type is not Tesla")
        return None
    if not recovered.get("session_id"):
        reject("the recovered session has no session identity")
        return None

    charging_state = _get_tesla_charging_state(
        hass,
        vehicle_id,
        params.get("tesla_charging_state_entity"),
    )
    if charging_state != "charging":
        reject(f"live charging state is {charging_state or 'unknown'}")
        return None

    current_entity = str(params.get("tesla_charge_current_entity") or "").strip()
    current_state = hass.states.get(current_entity) if current_entity else None
    live_amps = _coerce_positive_int(getattr(current_state, "state", None))
    if live_amps is None:
        reject("the live charge-current entity is unavailable or not positive")
        return None

    max_amps = _effective_max_charge_amps(params, hass)
    if live_amps > max_amps:
        reject(f"live current {live_amps}A exceeds the resolved {max_amps}A limit")
        return None

    if "last_commanded_amps" in recovered:
        recovered_amps = _coerce_positive_int(recovered.get("last_commanded_amps"))
        if recovered_amps is None:
            reject("the last PowerSync command was a stop")
            return None
        if live_amps != recovered_amps:
            reject(
                f"live current {live_amps}A differs from PowerSync's last "
                f"{recovered_amps}A command"
            )
            return None

    _LOGGER.info(
        "Solar surplus EV: resuming recovered PowerSync session for %s at %dA "
        "after Home Assistant restart",
        vehicle_id,
        live_amps,
    )
    return live_amps


def _logical_session_soc_provenance(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    logical_vehicle_id: Any,
) -> dict[str, Any]:
    """Return only a shared profile's own current SoC sample for history.

    A shared physical charger has no vehicle SoC.  Do not borrow the house
    battery, sibling profile, cache, or Generic legacy entity when a profile's
    configured state is unavailable.
    """
    try:
        from .shared_loadpoint import resolve_shared_profile_soc

        sample = resolve_shared_profile_soc(hass, config_entry, str(logical_vehicle_id or ""))
    except Exception:
        sample = None
    if sample is None:
        return {}
    timestamp = sample.timestamp
    return {
        "start_soc": int(sample.value),
        "start_soc_entity": sample.entity_id,
        "start_soc_time": timestamp.isoformat() if hasattr(timestamp, "isoformat") else str(timestamp),
        "start_soc_source": sample.source,
    }


def _shared_session_end_soc_provenance(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Return final SoC fields for a shared session without physical fallbacks."""
    logical_vehicle_id = (
        params.get("active_logical_vehicle_id")
        or params.get("logical_vehicle_id")
    )
    sample = (
        _logical_session_soc_provenance(hass, config_entry, logical_vehicle_id)
        if params.get("shared_loadpoint_binding") and logical_vehicle_id
        else {}
    )
    return {
        "end_soc": sample.get("start_soc"),
        "end_soc_entity": sample.get("start_soc_entity"),
        "end_soc_time": sample.get("start_soc_time"),
        "end_soc_source": sample.get("start_soc_source"),
    }


# Leave time for one normal 15 s site poll plus the paired charger report.
_SMART_SOLAR_HANDOVER_VERIFY_SECONDS = 20


async def _try_active_shared_opportunity_handover(
    hass, entry, physical, runtime, incoming, *, live_import_limit_kw, start_amps,
    _after_reduction=None, _deadline=None, _awaiting_amps=None,
):
    """Keep an exact active session only when its measured operating point fits.

    True transfers without Start/Stop. False retains the fenced Stop path.
    None means authority changed while observing, so the caller must not Stop.
    The caller holds the existing transition and physical I/O locks.
    """
    from .ev_ownership import claim_ev_ownership, get_ev_ownership, manual_stop_hold_reason, owner_family
    from .external_session_reconciler import generic_stop_observation_from_hass

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    vehicles = _dynamic_ev_state.get(entry.entry_id, {})
    if not isinstance(runtime, dict) or not runtime.get("active") or not runtime.get("charging_started"):
        return False
    prior = runtime.get("params") or {}
    outgoing_mode = prior.get("owner_mode")
    incoming_mode = incoming.get("owner_mode")
    from_smart = owner_family(outgoing_mode) == "smart_schedule" and incoming_mode == "solar_surplus"
    to_smart = outgoing_mode == "solar_surplus" and incoming_mode == "smart_schedule_solar_surplus"
    if not (from_smart or to_smart) and {owner_family(outgoing_mode), owner_family(incoming_mode)} != {"solar_surplus", "price_level"}:
        return False
    if from_smart and not _shared_smart_has_inactive_intent(hass, entry, physical, incoming):
        return None
    profile = incoming.get("active_logical_vehicle_id")
    sid, recorded_amps = runtime.get("session_id"), runtime.get("current_amps", 0)
    amps = recorded_amps if _awaiting_amps is None else _awaiting_amps
    manager = data.get("session_manager")
    managed_session = getattr(manager, "active_sessions", {}).get(physical)
    _, lease = get_ev_ownership(hass, entry, physical)
    if (not sid or not amps or not profile or not managed_session or getattr(managed_session, "pending", True)
            or getattr(managed_session, "id", None) != sid or getattr(managed_session, "logical_vehicle_id", None) != profile
            or runtime.get("active_profile_id") != profile or runtime.get("paused")
            or runtime.get("external_manual_override") or not lease or lease.get("owner") != "powersync"
            or lease.get("active_profile_id") != profile or lease.get("owner_mode") != outgoing_mode
            or lease.get("session_id") != sid or lease.get("stop_settling")
            or (not to_smart and "_opportunity_generation" not in incoming)):
        return False
    if runtime.get("pending_stop") or is_shared_stop_fenced(hass, entry, physical):
        return None
    coordinator = data.get("optimization_coordinator")
    grant = getattr(coordinator, "_adopted_shared_opportunity", None)
    request = data.get("_shared_opportunity_request") or {}
    slot = None
    if to_smart:
        if (not getattr(coordinator, "_enabled", False)
                or incoming.get("_smart_handover_source") != "solar_surplus"
                or _shared_smart_intent(hass, entry, physical, incoming) is not True
                or not _shared_smart_handover_adopted(hass, entry, physical, incoming)):
            return None
        slot = _optimizer_ev_slot(hass, entry, physical, incoming)
        if slot is None:
            return None
    # A new battery hold needs the existing dedicated pre-start proof.
    if not (from_smart or to_smart) and incoming_mode != "solar_surplus" and (
            request.get("preserve_home_battery") or incoming.get("_price_preserve_ready")):
        return False
    cap = (_optimizer_ev_ceiling_amps(slot[3], voltage=incoming["voltage"], phases=incoming["phases"],
                                    min_amps=incoming["min_charge_amps"], max_amps=incoming["max_charge_amps"])
           if slot is not None else _shared_opportunity_ceiling_amps(hass, entry, physical, incoming))
    minimum = incoming.get("min_charge_amps", 6)
    if cap is None or cap < minimum or amps < minimum or (amps > cap and not from_smart):
        return False
    if not to_smart and incoming_mode != "solar_surplus" and (amps > start_amps
            or (incoming.get("fixed_charge_amps") is not None and amps > incoming["fixed_charge_amps"])):
        return False
    probe = runtime.get("_zero_export_active_retest")
    if probe and time.monotonic() < probe["deadline"]:
        return None  # Do not displace the session while its finite test settles.
    if _has_pending_sigen_limit(runtime) or _phase_load_management_applies(hass, entry, incoming):
        return False  # The command-neutral path cannot verify a new phase limit.
    if (prior.get("voltage", 240), prior.get("phases", 1)) != (incoming.get("voltage", 240), incoming.get("phases", 1)):
        return False

    def still_authorized():
        return (vehicles.get(physical) is runtime and runtime.get("params") is prior
                and runtime.get("session_id") == sid and runtime.get("current_amps") == recorded_amps
                and get_ev_ownership(hass, entry, physical)[1] is lease
                and getattr(manager, "active_sessions", {}).get(physical) is managed_session
                and data.get("_shared_opportunity_request") is request
                and getattr(coordinator, "_adopted_shared_opportunity", None) is grant
                and _shared_opportunity_handover_adopted(hass, entry, physical, incoming)
                and _shared_smart_has_inactive_intent(hass, entry, physical, incoming)
                and not is_shared_stop_fenced(hass, entry, physical)
                and not manual_stop_hold_reason(hass, entry, physical))

    observed_at = datetime.now(dt_timezone.utc)
    charge_kw = None
    if physical == "generic_ev":
        observation = generic_stop_observation_from_hass(
            hass, binding_id=physical, params=incoming, now=observed_at,
            stop_at=observed_at - timedelta(seconds=30),
        )
        if observation.charging is True:
            charge_kw, observed_at = observation.power_kw, observation.observed_at
        entity = incoming.get("charger_amps_entity")
        switch = incoming.get("charger_switch_entity")
        if switch and getattr(hass.states.get(switch), "state", None) != "on":
            return False
        if entity:
            limit = hass.states.get(entity)
            try:
                limit_at = getattr(limit, "last_reported", None)
                if (float(limit.state) != amps or not is_current_ev_power_observation(
                        limit_at, max_age=timedelta(seconds=90))
                        or (_after_reduction is not None and limit_at <= _after_reduction)):
                    charge_kw = None
            except (AttributeError, TypeError, ValueError):
                charge_kw = None
        elif amps != incoming.get("max_charge_amps", 32):
            return False
    elif physical == "sigenergy_charger" and incoming.get("sigenergy_charger_type") == "evac":
        config = _sigenergy_charger_config(entry, incoming)
        if not config.get("host"):
            return False
        controller = _new_sigenergy_charger(config)
        try:
            raw = await controller.read_state()
            limit = await controller.read_evac_charging_amps()
            if (getattr(raw, "raw_state", None) in (4, 5) and getattr(raw, "is_charging", None) is True
                    and limit == amps):
                charge_kw = getattr(raw, "power_kw", None)
        except Exception:
            _LOGGER.debug("Could not verify the active EVAC handover rate", exc_info=True)
        finally:
            try:
                await controller.disconnect()
            except Exception:
                charge_kw = None
    live = await _get_tesla_live_status(hass, entry) if charge_kw is not None else None
    if to_smart:
        if (_shared_smart_intent(hass, entry, physical, incoming) is not True
                or not _shared_smart_handover_adopted(hass, entry, physical, incoming)
                or _optimizer_ev_slot(hass, entry, physical, incoming) != slot):
            return None
    elif not await _shared_opportunity_revalidate(hass, entry, physical, incoming):
        return None
    if from_smart and not _shared_smart_has_inactive_intent(hass, entry, physical, incoming):
        return None
    if (vehicles.get(physical) is not runtime or runtime.get("params") is not prior
            or runtime.get("session_id") != sid or runtime.get("current_amps") != recorded_amps
            or get_ev_ownership(hass, entry, physical)[1] is not lease
            or getattr(manager, "active_sessions", {}).get(physical) is not managed_session
            or (not to_smart and (data.get("_shared_opportunity_request") is not request
                or getattr(coordinator, "_adopted_shared_opportunity", None) is not grant))
            or is_shared_stop_fenced(hass, entry, physical) or manual_stop_hold_reason(hass, entry, physical)):
        return None
    site_at = (live.get("site_measured_at") or live.get("site_observed_at")) if live else None
    now = datetime.now(dt_timezone.utc)
    credible_draw = (type(charge_kw) in (int, float) and math.isfinite(charge_kw) and charge_kw > .05)
    if credible_draw and _awaiting_amps is not None:
        credible_draw = charge_kw <= (amps * incoming["voltage"] * incoming["phases"] / 1000
                                      + incoming.get("grid_import_tolerance_kw", 0.1))
    paired = (is_current_ev_power_observation(site_at, at=now, max_age=timedelta(seconds=30))
              and is_current_ev_power_observation(observed_at, at=now, max_age=timedelta(seconds=30))
              and abs((site_at - observed_at).total_seconds()) <= 15
              and (_after_reduction is None or min(site_at, observed_at) > _after_reduction))
    if _deadline is not None and time.monotonic() >= _deadline:
        return False
    if not credible_draw or charge_kw is None or not paired or live is None:
        if _deadline is not None and time.monotonic() < _deadline:
            await asyncio.sleep(1)
            if not still_authorized():
                return None
            return await _try_active_shared_opportunity_handover(
                hass, entry, physical, runtime, incoming, live_import_limit_kw=live_import_limit_kw,
                start_amps=start_amps, _after_reduction=_after_reduction, _deadline=_deadline,
                _awaiting_amps=_awaiting_amps,
            )
        return False
    if _awaiting_amps is not None:
        # The command result alone is not evidence of the running limit (Generic).
        runtime["current_amps"] = runtime["target_amps"] = recorded_amps = amps
    grid, battery = (live.get(key) for key in ("grid_power", "battery_power"))
    if (not isinstance(grid, (int, float)) or isinstance(grid, bool) or not math.isfinite(grid)
            or not isinstance(battery, (int, float)) or isinstance(battery, bool) or not math.isfinite(battery)):
        return False
    tolerance_w = 1000 * incoming.get("grid_import_tolerance_kw", 0.1)
    if incoming_mode == "solar_surplus" or to_smart:
        sources = (getattr(coordinator, "_last_ev_source_by_vehicle_w", None) or {}).get(profile, {})
        index = slot[2] if slot is not None else 0
        try:
            solar, planned_grid, planned_battery = (sources[key][index] for key in ("solar", "grid", "battery"))
        except (KeyError, IndexError, TypeError):
            return False
        if (not all(type(value) in (int, float) and math.isfinite(value) for value in (solar, planned_grid, planned_battery))
                or max(planned_grid, planned_battery) > 1):
            return False
        if from_smart:
            pv = live.get("solar_power")
            load = live.get("site_load_power")
            load_excludes_ev = False
            if load is None:
                load = live.get("load_power")
                load_excludes_ev = live.get("home_load_basis") == "excludes_ev"
            if (not isinstance(pv, (int, float)) or isinstance(pv, bool) or not math.isfinite(pv)
                    or not isinstance(load, (int, float)) or isinstance(load, bool) or not math.isfinite(load)):
                return False
            if load_excludes_ev:
                load += charge_kw * 1000
            total = pv + grid + battery
            if total < charge_kw * 1000 - tolerance_w or abs(total - load) > tolerance_w:
                return False
            charging_kw = max(0., -battery / 1000)
            method = incoming.get("surplus_calculation", "grid_based")
            parallel_kw = _parallel_battery_reserve_kw(live, incoming, method, charging_kw, site_data=data)
            reserve_kw = max(
                charging_kw + parallel_kw if method == "direct" else max(charging_kw, parallel_kw),
                _optimizer_planned_battery_charge_kw(hass, entry) or 0.,
            )
            pv_kw, _ = _smart_grid_share_live_sources_kw(live, reserve_kw, ev_kw_at_sample=charge_kw)
            pv_kw = min(pv_kw - get_household_buffer_kw(incoming), solar / 1000)
            watts_per_amp = incoming["voltage"] * incoming["phases"]
            if amps > cap or charge_kw > pv_kw + tolerance_w / 1000:
                target = min(amps - 1, cap, math.floor((pv_kw * 1000 + 1e-6) / watts_per_amp))
                if target < minimum or (_deadline is not None and time.monotonic() >= _deadline):
                    return False
                if not still_authorized():
                    return None
                boundary = datetime.now(dt_timezone.utc)
                deadline = (_deadline if _deadline is not None else
                            time.monotonic() + _SMART_SOLAR_HANDOVER_VERIFY_SECONDS)
                command = {**prior, "_exact_runtime_rate_params": prior, "_solar_reduction_only": True,
                           "_unmodeled_solar_write_ready": still_authorized}
                command.pop("_opportunity_generation", None)
                if not await _set_vehicle_amps(hass, entry, physical, target, command):
                    return False if still_authorized() else None
                if not still_authorized():
                    return None
                runtime["_shared_pause_generation"] = runtime.get("_shared_pause_generation", 0) + 1
                return await _try_active_shared_opportunity_handover(
                    hass, entry, physical, runtime, incoming, live_import_limit_kw=live_import_limit_kw,
                    start_amps=start_amps, _after_reduction=boundary, _deadline=deadline,
                    _awaiting_amps=_phase_applied_amps(command, target),
                )
        elif solar < charge_kw * 1000 - tolerance_w or grid > tolerance_w or battery > tolerance_w:
            return False
    else:
        if live_import_limit_kw is None or grid > live_import_limit_kw * 1000:
            return False
        if (incoming.get("no_grid_import") or not request.get("allow_grid")) and grid > tolerance_w:
            return False
        if not request.get("allow_battery") and battery > tolerance_w:
            return False

    # Commit both owners synchronously. Old callbacks cannot write under the
    # successor and history keeps the exact physical session and attribution.
    from .ev_charging_planner import (
        _capture_shared_executor_stop, _complete_shared_executor_stop, get_ev_charging_coordinator,
    )

    snapshot = runtime.pop("executor_stop_snapshot", None) or _capture_shared_executor_stop(entry, lease)
    next_params = _with_sigenergy_charger_capabilities(entry, incoming, hass)
    runtime.pop("_smart_yield_solar_hold", None)
    runtime["params"] = next_params
    runtime["_shared_pause_generation"] = runtime.get("_shared_pause_generation", 0) + 1
    runtime["target_amps"] = amps
    runtime["ownership"] = claim_ev_ownership(
        hass, entry, physical, owner_mode=incoming_mode, session_id=sid, command=f"update_{incoming_mode}",
        extra={"active_profile_id": profile, "charger_type": incoming.get("charger_type"), "last_commanded_amps": amps},
    )
    if incoming_mode == "solar_surplus" or to_smart:
        runtime["high_surplus_start"] = None
        runtime["low_surplus_start"] = None
        runtime["parallel_charging_mode"] = False
    if from_smart and snapshot:
        _complete_shared_executor_stop(entry, snapshot)
    elif owner_family(outgoing_mode) == "price_level" and snapshot:
        _complete_shared_executor_stop(entry, snapshot)
        executor = snapshot["executor"]
        if not any(state.is_charging for state in executor._vehicle_states.values()):
            executor._clear_preserve_home_battery_intent("Shared EV handed off to Solar Surplus")
            mode_coordinator = get_ev_charging_coordinator()
            if mode_coordinator is not None and mode_coordinator.config_entry is entry:
                mode_coordinator._active_modes = [mode for mode in mode_coordinator._active_modes if mode != "Price-Level"]
                mode_coordinator._is_charging = bool(mode_coordinator._active_modes)
    _LOGGER.info("Transferred active shared EV session from %s to %s without restarting", outgoing_mode, incoming_mode)
    return True


@_shared_physical_io
async def _action_start_ev_charging_dynamic_locked(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> bool:
    """Inner implementation of dynamic EV charging start (caller holds _start_dynamic_lock)."""
    from ..const import DOMAIN

    entry_id = config_entry.entry_id
    vehicle_id = params.get("vehicle_vin") or params.get("vehicle_id") or DEFAULT_VEHICLE_ID

    shared_binding = None
    # A logical shared profile must be authorised and canonicalised before any
    # state, lease, timer, session, or hardware-command lookup is made.
    if params.get("charger_type") in ("generic", "sigenergy"):
        from .shared_loadpoint import (
            SharedLoadpointBinding,
            binding_for_entry,
            resolve_shared_loadpoint_command,
        )

        shared_binding: SharedLoadpointBinding | None = binding_for_entry(config_entry)
        if shared_binding is not None:
            requested_profile_id = params.get("active_logical_vehicle_id") or params.get(
                "logical_vehicle_id"
            ) or vehicle_id
            resolved_params = resolve_shared_loadpoint_command(
                hass,
                config_entry,
                requested_profile_id,
                params,
            )
            if resolved_params is None:
                _LOGGER.info(
                    "Dynamic EV start blocked: shared loadpoint profile is not selected"
                )
                _explain_start_refusal("profile_not_selected")
                return False
            params = resolved_params
            vehicle_id = params["vehicle_id"]
            if _shared_generic_automatic_start(params) and not _generic_start_feedback_configured(params):
                _explain_start_refusal("charger_feedback_not_configured")
                _LOGGER.warning("Shared Generic charger Start blocked: configure charger power or charging status feedback")
                return False

    if params.get("charger_type", "tesla") == "tesla":
        canonical_vehicle_id = _canonical_dynamic_tesla_vehicle_id(
            hass,
            config_entry,
            vehicle_id,
        )
        if canonical_vehicle_id and canonical_vehicle_id != vehicle_id:
            _LOGGER.info(
                "Dynamic EV: paired BLE alias %s resolved to its physical VIN",
                vehicle_id,
            )
            params = {
                **params,
                "vehicle_id": canonical_vehicle_id,
                "vehicle_vin": canonical_vehicle_id,
            }
            vehicle_id = canonical_vehicle_id

    # Anonymous Tesla starts must resolve to exactly one physical loadpoint
    # before any ownership claim, timer, or dynamic-session state is created.
    # Keep the planner import local to avoid the actions ↔ planner import cycle.
    if params.get("charger_type", "tesla") == "tesla" and vehicle_id == DEFAULT_VEHICLE_ID:
        from .ev_charging_planner import _resolve_unspecified_tesla_start_vin

        resolved_vehicle_id = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            None,
        )
        if resolved_vehicle_id is None:
            _LOGGER.info(
                "Dynamic EV: anonymous Tesla start blocked because the loadpoint "
                "is not uniquely resolved"
            )
            return False
        params = {
            **params,
            "vehicle_id": resolved_vehicle_id,
            "vehicle_vin": resolved_vehicle_id,
        }
        vehicle_id = resolved_vehicle_id

    from .ev_ownership import owner_family as _owner_family

    requested_owner_mode = params.get("owner_mode") or params.get(
        "dynamic_mode",
        "battery_target",
    )
    if _owner_family(requested_owner_mode) != "manual":
        away_location = await _tesla_vehicle_away_location(
            hass,
            config_entry,
            vehicle_id,
            params,
        )
        if away_location:
            _LOGGER.info(
                "Dynamic EV start blocked for %s because the vehicle is away (%s)",
                vehicle_id,
                away_location,
            )
            return False

    preserve_authorized = params.get("_price_preserve_authorized")
    if preserve_authorized is not None and not preserve_authorized():
        return False

    # Determine mode
    dynamic_mode = params.get("dynamic_mode", "battery_target")
    owner_mode = params.get("owner_mode", dynamic_mode)
    allow_takeover = bool(params.get("allow_ownership_takeover", False))
    entry_vehicles = _dynamic_ev_state.get(entry_id, {})

    if shared_binding is not None:
        if not _shared_economic_write_allowed(hass, config_entry, vehicle_id, params):
            _explain_start_refusal("plan_superseded")
            return False
        if ("_opportunity_generation" in params
                and not await _shared_opportunity_revalidate(hass, config_entry, vehicle_id, params)):
            return False
        from .ev_ownership import can_take_over_ev_ownership, owner_family
        if (owner_family(owner_mode) in {'price_level', 'solar_surplus'}
                and _shared_smart_intent(hass, config_entry, vehicle_id, params) is True):
            return False
        entry_data = _automated_shared_sequence_entry_data(hass, config_entry)
        handover = entry_data.get(_SHARED_HANDOVER_KEY) if entry_data is not None else None
        if handover:
            if (handover.get("loadpoint") != vehicle_id or
                    handover.get("profile") != params.get("active_logical_vehicle_id")):
                entry_data.pop(_SHARED_HANDOVER_KEY, None)
            elif owner_family(owner_mode) != owner_family(handover["owner_mode"]):
                if can_take_over_ev_ownership(handover["owner_mode"], owner_mode,
                                              allow_takeover=allow_takeover):
                    entry_data.pop(_SHARED_HANDOVER_KEY, None)
                else:
                    _LOGGER.debug("Dynamic EV: %s waiting for %s handover", owner_mode, handover["owner_mode"])
                    return False
            elif not handover.get("pending", {}).get("settled_observation"):
                return False
            elif handover.get("reaffirmed"):
                if (owner_family(owner_mode) == "smart_schedule"
                        and not _shared_smart_handover_adopted(
                            hass, config_entry, vehicle_id, params
                        )):
                    return False
                # The successor is evaluated again by its own policy; no saved
                # command or parameters are replayed after the stop settles.
                entry_data.pop(_SHARED_HANDOVER_KEY, None)
            else:
                return False

    # A selector change never authorises us to disturb a live shared charger.
    # If the physical runtime is already attributed to the other profile, only
    # a fresh idle observation can move its logical attribution.  This returns
    # before ownership arbitration and all command paths, preserving the live
    # runtime's timer and session identity.
    if shared_binding is not None:
        requested_profile_id = params.get("active_logical_vehicle_id")
        existing_state = entry_vehicles.get(vehicle_id)
        if (
            isinstance(existing_state, dict)
            and (existing_state.get("handoff_settling") or existing_state.get("pending_stop"))
        ):
            # A failed/unknown/timed-out stop leaves the outgoing physical
            # runtime fenced until a later reconciliation can prove it idle.
            _explain_start_refusal("stop_unconfirmed")
            return False
        if (
            isinstance(existing_state, dict)
            and existing_state.get("active")
            and requested_profile_id
            and existing_state.get("active_profile_id") != requested_profile_id
        ):
            from .external_session_reconciler import (
                evac_observation_from_state,
                generic_observation_from_hass,
                load_reconciliation_state,
                persist_reconciliation_state,
                reconcile_shared_external_session,
            )
            from .ev_ownership import get_ev_ownership, release_ev_ownership
            from .shared_loadpoint import handoff_idle_shared_profile

            # The active runtime owns the physical charger, so its stored
            # parameters—not the incoming profile's policy—select both the
            # stop transport and its fresh readback source.
            existing_params = existing_state.get("params")
            if not isinstance(existing_params, dict):
                return False
            old_params = dict(existing_params)
            old_charger_type = str(old_params.get("charger_type") or "").lower()

            history_idle_confirmed = False
            if old_charger_type == "generic":
                async def observe_shared_loadpoint():
                    nonlocal history_idle_confirmed
                    from .external_session_reconciler import generic_stop_observation_from_hass
                    now = datetime.now(dt_timezone.utc)
                    strict = generic_stop_observation_from_hass(
                        hass, binding_id=vehicle_id, params=old_params,
                        stop_at=now - timedelta(seconds=91), now=now,
                    )
                    history_idle_confirmed = strict.charging is False
                    return generic_observation_from_hass(
                        hass, binding_id=vehicle_id, params=old_params
                    )
            elif old_charger_type == "sigenergy":
                async def observe_shared_loadpoint():
                    nonlocal history_idle_confirmed
                    config = _sigenergy_charger_config(config_entry, old_params)
                    if not config.get("host"):
                        return evac_observation_from_state(
                            binding_id=vehicle_id, state=None
                        )
                    controller = _new_sigenergy_charger(config)
                    try:
                        charger_state = await controller.read_state()
                    except Exception:
                        charger_state = None
                    finally:
                        await controller.disconnect()
                    try:
                        power = getattr(charger_state, "power_kw", None)
                        raw = getattr(charger_state, "raw_state", None)
                        history_idle_confirmed = (
                            getattr(charger_state, "charger_type", None) == "evac"
                            and type(raw) is int and raw in (1, 2, 3)
                            and getattr(charger_state, "is_charging", None) is False
                            and isinstance(power, (int, float)) and not isinstance(power, bool)
                            and math.isfinite(power) and 0 <= power <= 0.05
                        )
                    except (TypeError, ValueError, OverflowError):
                        history_idle_confirmed = False
                    return evac_observation_from_state(
                        binding_id=vehicle_id, state=charger_state
                    )
            else:
                return False

            observation = await observe_shared_loadpoint()
            reconciliation = reconcile_shared_external_session(
                observation,
                previous=load_reconciliation_state(hass, config_entry, vehicle_id),
                active_profile_id=existing_state.get("active_profile_id"),
            )
            _lease_id, stored_lease = get_ev_ownership(
                hass, config_entry, vehicle_id
            )
            lease = stored_lease if isinstance(stored_lease, dict) else {}
            if not observation.fresh:
                return False
            if observation.charging is False:
                # Fresh idle ends A's logical history.  It is not evidence that
                # B has started, so never retag A's session or keep an active B
                # runtime/lease. B must wait for its own real start/adoption.
                if existing_state.get("session_id"):
                    try:
                        from .ev_charging_session import get_session_manager

                        session_manager = get_session_manager()
                        end_soc_kwargs = _shared_session_end_soc_provenance(
                            hass,
                            config_entry,
                            {
                                "shared_loadpoint_binding": True,
                                "active_logical_vehicle_id": existing_state.get("active_profile_id"),
                            },
                        )
                        if session_manager and not await session_manager.transfer_idle_session_attribution(
                            loadpoint_id=vehicle_id,
                            from_vehicle_id=str(existing_state.get("active_profile_id") or ""),
                            to_vehicle_id=requested_profile_id,
                            fresh_idle=True,
                            history_idle_confirmed=history_idle_confirmed,
                            **end_soc_kwargs,
                        ):
                            _LOGGER.warning(
                                "Dynamic EV: refusing idle shared profile split because "
                                "the outgoing session could not be finalized for %s",
                                vehicle_id,
                            )
                            return False
                    except Exception as err:
                        _LOGGER.warning(
                            "Dynamic EV: refusing idle shared profile split for %s: %s",
                            vehicle_id,
                            err,
                        )
                        return False
                live_lease_id, live_lease = get_ev_ownership(hass, config_entry, vehicle_id)
                exact_outgoing = (entry_vehicles.get(vehicle_id) is existing_state
                                  and live_lease_id == vehicle_id
                                  and stored_lease is not None and live_lease is stored_lease)
                release_ev_ownership(
                    hass, config_entry, vehicle_id,
                    reason="managed shared charging profile ended at fresh idle",
                    command="release",
                )
                snapshot = existing_state.get("executor_stop_snapshot")
                if exact_outgoing and snapshot:
                    try:
                        snapshot["complete"](config_entry, snapshot)
                    except Exception:
                        _LOGGER.exception("Could not reconcile outgoing executor at idle handoff")
                entry_vehicles.pop(vehicle_id, None)
                reconciliation.active_profile_id = None
                await persist_reconciliation_state(hass, config_entry, vehicle_id, reconciliation)
                if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
                    hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = entry_vehicles
                _remember_shared_handover(
                    hass, config_entry, vehicle_id, params,
                    {"settled_observation": observation},
                )
                # Cleanup did not start or adopt the selected profile.
                return False
            if observation.charging is not True:
                return False

            # The caller already holds the transition and physical I/O locks.
            # Restrict the selector exception to this exact outgoing runtime and
            # lease; the pending-stop transaction supplies the dispatch fence.
            old_stop_params = {
                **old_params,
                "_shared_handoff_stop_authorization": _SHARED_HANDOFF_STOP_AUTHORIZATION,
                "_shared_handoff_outgoing_profile_id": existing_state.get("active_profile_id"),
            }
            token = _direct_shared_stop_owner.set(
                (asyncio.current_task(), existing_state, None, old_stop_params)
            )
            try:
                await _stop_dynamic_under_transition_lock(
                    hass, config_entry,
                    {"vehicle_id": vehicle_id, "stop_charging": True,
                     "stop_reason": "profile handoff", "_expected_state": existing_state},
                )
            finally:
                _direct_shared_stop_owner.reset(token)
            _remember_shared_handover(
                hass, config_entry, vehicle_id, params, existing_state.get("pending_stop")
            )
            # No successor start occurs in the stop transaction, even if it
            # eventually settles; normal policy must retry B in a later cycle.
            return False

    prevalidated_generic_max: Optional[int] = None
    prevalidated_generic_max_source: Optional[str] = None
    if params.get("charger_type", "tesla") == "generic":
        prevalidated_generic_max, prevalidated_generic_max_source = (
            _resolve_dynamic_max_charge_amps(hass, config_entry, params)
        )
        _generic_min, _generic_max, generic_range_valid = (
            _generic_charger_effective_integer_bounds(
                hass,
                params,
                prevalidated_generic_max,
            )
        )
        if not generic_range_valid:
            _LOGGER.warning(
                "Dynamic EV: refusing generic charger start because no positive "
                "integer current is valid for the configured/entity bounds"
            )
            _explain_start_refusal("invalid_current")
            return False
    elif (
        params.get("charger_type", "tesla") == "tesla"
        and len(str(vehicle_id)) == 17
        and str(vehicle_id).isalnum()
    ):
        configured_max_charge_amps = _coerce_positive_int(
            params.get(
                "configured_max_charge_amps",
                params.get("max_charge_amps"),
            ),
            32,
        ) or 32
        active_charger = await _resolve_tesla_active_charger_capability(
            hass,
            config_entry,
            vehicle_id,
            configured_max_amps=configured_max_charge_amps,
            configured_voltage=_coerce_positive_int(
                params.get("voltage"),
                240,
            ) or 240,
            configured_phases=(
                params.get("phases")
                if params.get("phases") in (1, 3)
                else 1
            ),
        )
        params = {
            **params,
            "configured_max_charge_amps": configured_max_charge_amps,
            "max_charge_amps": active_charger["max_charge_amps"],
            "max_charge_amps_source": active_charger[
                "max_charge_amps_source"
            ],
            "voltage": active_charger["voltage"],
            "phases": active_charger["phases"],
            "active_charger_association_known": active_charger[
                "association_known"
            ],
            "active_charger_capability_known": active_charger[
                "capability_known"
            ],
            "allow_stale_entity_max_override": bool(
                active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger.get("prefer_vin_scoped_current_control")
            ),
        }
        ev_provider = _get_ev_config(config_entry)["ev_provider"]
        charge_current_entity = await _resolve_tesla_charge_current_entity(
            hass,
            config_entry,
            vehicle_id,
        )
        if charge_current_entity:
            params["tesla_charge_current_entity"] = charge_current_entity
        if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
            charging_state_entity = await _get_tesla_ev_entity(
                hass,
                r"sensor\..*(charging_state|charging)(?:_\d+)?$",
                vehicle_id,
                warn_on_missing=False,
            )
            if charging_state_entity:
                params["tesla_charging_state_entity"] = charging_state_entity

    def _same_loadpoint(candidate_id: str) -> bool:
        return (
            candidate_id == vehicle_id
            or candidate_id == DEFAULT_VEHICLE_ID
            or vehicle_id == DEFAULT_VEHICLE_ID
        )

    from .ev_ownership import (
        can_claim_ev_ownership,
        can_take_over_ev_ownership,
        claim_ev_ownership,
        manual_stop_hold_reason,
        owner_family,
        record_ev_command,
    )

    if owner_family(owner_mode) == "solar_surplus":
        entry_data = hass.data.get(DOMAIN, {}).get(entry_id, {})
        automation_store = (
            entry_data.get("automation_store")
            if isinstance(entry_data, dict)
            else None
        )
        stored_data = getattr(automation_store, "_data", {}) or {}
        stored_solar_config = stored_data.get("solar_surplus_config")
        disabled_globally = (
            isinstance(stored_solar_config, dict)
            and not normalize_solar_surplus_config(
                stored_solar_config
            ).get("enabled", False)
        )
        if disabled_globally or _solar_surplus_vehicle_opted_out(
            hass, config_entry, params.get("active_logical_vehicle_id") or vehicle_id
        ):
            reason = "Solar Surplus was disabled before the session started"
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            _LOGGER.info(
                "Solar surplus EV: stale start blocked for %s because "
                "Solar Surplus is disabled globally or for this vehicle",
                vehicle_id,
            )
            return False

    # A manual dashboard start is an explicit user request and must be able
    # to restart immediately after a user stop.  Keep the restart hold for
    # automated Solar Surplus owners only.
    if dynamic_mode == "solar_surplus" and owner_family(owner_mode) != "manual":
        hold_reason = manual_stop_hold_reason(
            hass,
            config_entry,
            vehicle_id,
        )
        if hold_reason:
            _LOGGER.info(
                "Solar surplus EV: start suppressed for %s - %s",
                vehicle_id,
                hold_reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=hold_reason,
            )
            return False

        # The app-level Solar Surplus toggle is evaluated independently of
        # EV triggers, so it can reach this shared start path while the
        # selected vehicle is explicitly unplugged. Reject that initial start
        # before ownership, timers, and session tracking are created. The
        # periodic two-sample unplug debounce remains for an active session,
        # where a momentary telemetry flap should not stop real charging.
        from .ev_charging_planner import is_ev_plugged_in

        active_session_exists = any(
            v_state.get("active") and _same_loadpoint(candidate_id)
            for candidate_id, v_state in entry_vehicles.items()
        )
        if not active_session_exists and not await is_ev_plugged_in(
            hass, config_entry, vehicle_vin=vehicle_id
        ):
            reason = "vehicle is not plugged in"
            _LOGGER.info(
                "Solar surplus EV: start blocked for %s because %s",
                vehicle_id,
                reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False

    allowed, _lease_id, _lease, block_reason = can_claim_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        owner_mode=owner_mode,
        allow_takeover=allow_takeover,
        allow_adopted_solar_takeover=(shared_binding is not None and '_opportunity_generation' in params
            and owner_family(owner_mode) == 'solar_surplus'),
        allow_smart_yield=(_shared_smart_has_inactive_intent(hass, config_entry, vehicle_id, params)
            if shared_binding is not None else None),
    )
    if not allowed:
        if _lease and _lease.get("stop_settling"):
            _explain_start_refusal("stop_unconfirmed")
        elif _lease and _lease.get("owner") == "powersync":
            _explain_start_refusal("owner_busy")
        reason = block_reason or "another EV mode owns this loadpoint"
        _LOGGER.info(
            "Dynamic EV: %s start blocked for %s because %s",
            owner_mode,
            vehicle_id,
            reason,
        )
        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command=f"start_{owner_mode}",
            success=False,
            reason=reason,
        )
        return False

    if dynamic_mode == "solar_surplus":
        full_soc_reason = await _dynamic_ev_full_soc_reason(
            hass,
            config_entry,
            vehicle_id,
            params,
        )
        if full_soc_reason:
            _LOGGER.info(
                "Solar surplus EV: start blocked for %s because %s",
                vehicle_id,
                full_soc_reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=full_soc_reason,
            )
            return False

    if shared_binding is not None and "_opportunity_generation" in params:
        if not await _shared_opportunity_revalidate(hass, config_entry, vehicle_id, params):
            return False
        _record_shared_opportunity_execution(hass, config_entry, params)

    # Both same-controller and cross-controller takeover paths below can
    # dispatch Stop. Check that a proposed Battery Boost start is executable first.
    outgoing_evac = entry_vehicles.get(vehicle_id)
    if (shared_binding is not None and owner_mode == "smart_schedule"
            and dynamic_mode == "battery_target"
            and (params.get("sigenergy_charger_type") == "evac"
                 or (params.get("charger_type") == "generic" and (
                     params.get('_smart_handover_source') == 'grid_free'
                     or _generic_evac_boost_cutoff(config_entry) is not None)))
            and outgoing_evac and outgoing_evac.get("active")
            and outgoing_evac.get("active_profile_id") == params.get("active_logical_vehicle_id")
            and owner_family((outgoing_evac.get("params") or {}).get("owner_mode")) in {"price_level", "solar_surplus"}):
        from .ev_ownership import get_ev_ownership
        lease_before = get_ev_ownership(hass, config_entry, vehicle_id)[1]
        profile_key = str(params.get('active_logical_vehicle_id') or '').upper()
        records = _smart_schedule_effective_authorizations.get(entry_id, {})
        evaluated = records.get(profile_key)
        if not await _evac_battery_only_handover_ready(hass, config_entry, vehicle_id, params):
            if (evaluated is not None and records.get(profile_key) is evaluated
                    and evaluated.get('source') == 'grid_free'
                    and params.get('_smart_handover_source') == 'grid_free'
                    and not outgoing_evac.get('charging_started') and not outgoing_evac.get('current_amps')
                    and entry_vehicles.get(vehicle_id) is outgoing_evac):
                evaluated['idle_free_grid_wait'] = True
            _explain_start_refusal("evac_handover_rate")
            record_ev_command(hass, config_entry, vehicle_id, command="start_smart_schedule",
                              success=False, reason="no executable EVAC Smart Schedule handover rate")
            return False
        if (entry_vehicles.get(vehicle_id) is not outgoing_evac or outgoing_evac.get("pending_stop")
                or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not lease_before):
            return False

    # Legacy fallback for runtime state created before explicit ownership was
    # claimed. This keeps old dynamic sessions from being hijacked by another
    # automated mode during an in-place upgrade.
    for vid, v_state in entry_vehicles.items():
        if not v_state.get("active") or not _same_loadpoint(vid):
            continue
        existing_params = v_state.get("params") or {}
        existing_owner_mode = (
            existing_params.get("owner_mode")
            or existing_params.get("dynamic_mode")
            or "dynamic"
        )
        if (
            shared_binding is not None
            and owner_family(existing_owner_mode) == "price_level"
            and owner_family(owner_mode) == "smart_schedule"
            and not _shared_smart_handover_adopted(hass, config_entry, vid, params)
        ):
            return False
        if not can_take_over_ev_ownership(
            existing_owner_mode,
            owner_mode,
            allow_takeover=allow_takeover,
            allow_adopted_solar_takeover=(shared_binding is not None and '_opportunity_generation' in params
                and owner_family(owner_mode) == 'solar_surplus'),
            allow_smart_yield=(_shared_smart_has_inactive_intent(hass, config_entry, vehicle_id, params)
                if shared_binding is not None else None),
        ):
            if not v_state.get("external_manual_override"):
                _explain_start_refusal("owner_busy")
            reason = f"{existing_owner_mode} already owns this loadpoint"
            _LOGGER.info(
                "Dynamic EV: %s start blocked for %s because legacy state says %s",
                owner_mode,
                vehicle_id,
                reason,
            )
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False

    # Prevent duplicate sessions for the same vehicle/mode
    # _default and a resolved VIN (e.g. 5YJTEST0000000001) refer to the same physical
    # vehicle in single-vehicle setups. Treat them as duplicates to prevent two update
    # loops fighting over the same car's charge current.
    for vid, v_state in entry_vehicles.items():
        if vid == vehicle_id and params.get('_shared_idle_free_grid') is _SHARED_IDLE_FREE_GRID:
            continue  # Exact idle teardown below reconciles the old executor.
        if (
            v_state.get("active")
            and _same_loadpoint(vid)
            and v_state.get("params", {}).get("dynamic_mode") == dynamic_mode
        ):
            existing_params = v_state.setdefault("params", {})
            existing_owner_mode = (
                existing_params.get("owner_mode")
                or existing_params.get("dynamic_mode")
                or dynamic_mode
            )

            # A duplicate start from the same business owner is idempotent.
            # A different owner using the same dynamic control mode refreshes
            # the existing controller in place. Keep this command-neutral so a
            # policy handoff cannot interrupt an EV that is already charging.
            if owner_family(existing_owner_mode) != owner_family(owner_mode):
                if (shared_binding is not None and vid == vehicle_id
                        and ((owner_family(existing_owner_mode) == "smart_schedule" and owner_mode == "solar_surplus")
                             or (existing_owner_mode == "solar_surplus" and owner_mode == "smart_schedule_solar_surplus"))):
                    # Both ways require a current plan and measured power. A
                    # parameter swap would bypass the verified handover below.
                    if owner_mode == "smart_schedule_solar_surplus" and (
                            _shared_smart_intent(hass, config_entry, vid, params) is not True
                            or not _shared_smart_handover_adopted(hass, config_entry, vid, params)):
                        return False
                    continue
                if (
                    shared_binding is not None
                    and owner_family(existing_owner_mode) == "price_level"
                    and owner_family(owner_mode) == "smart_schedule"
                    and allow_takeover
                ):
                    if not _shared_smart_handover_adopted(
                        hass, config_entry, vid, params
                    ):
                        return False
                    # A business-owner change must settle Price-Level's exact
                    # executor/session before Smart Schedule may start. A
                    # command-neutral parameter swap leaves the old executor
                    # believing it still owns charging.
                    token = _direct_shared_stop_owner.set(
                        (asyncio.current_task(), v_state, None, dict(existing_params))
                    )
                    try:
                        await _stop_dynamic_under_transition_lock(
                            hass, config_entry,
                            {"vehicle_id": vid, "stop_charging": True,
                             "stop_reason": "mode handoff", "_expected_state": v_state},
                        )
                    finally:
                        _direct_shared_stop_owner.reset(token)
                    _remember_shared_handover(
                        hass, config_entry, vid, params, v_state.get("pending_stop")
                    )
                    return False
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    # Carry only explicitly supplied policy onto the live
                    # controller. Shared Solar Surplus controls that Smart
                    # Schedule does not provide must retain their current
                    # values until the normal persisted-config refresh.
                    existing_params.update(
                        {
                            key: value
                            for key, value in params.items()
                            if key != "allow_ownership_takeover"
                        }
                    )
                    if dynamic_mode == "solar_surplus":
                        previous_floor = get_solar_surplus_min_battery_soc(
                            existing_params
                        )
                        incoming_floor = get_solar_surplus_min_battery_soc(
                            params,
                            previous_floor,
                        )
                        existing_params["home_battery_minimum"] = incoming_floor
                        existing_params["min_battery_soc"] = incoming_floor
                        existing_params["pause_below_soc"] = params.get(
                            "pause_below_soc",
                            max(0, incoming_floor - 10),
                        )
                    existing_params["owner_mode"] = owner_mode
                    v_state["paused"] = False
                    v_state["paused_reason"] = None
                    v_state["parallel_charging_mode"] = False
                    v_state["reason"] = ""
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vid,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=None,
                        command=f"update_{owner_mode}",
                        extra={
                            "charger_type": existing_params.get(
                                "charger_type", "tesla"
                            )
                        },
                    )
                    _LOGGER.info(
                        "Dynamic session (%s) for %s updated in place for owner %s "
                        "(previously %s)",
                        dynamic_mode,
                        vid,
                        owner_mode,
                        existing_owner_mode,
                    )
                return True

            if vid == vehicle_id:
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    existing_params["owner_mode"] = owner_mode
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vehicle_id,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=v_state.get("reason") or None,
                        command=f"update_{owner_mode}",
                        extra={"charger_type": existing_params.get("charger_type", "tesla")},
                    )
                _LOGGER.debug(f"Dynamic session ({dynamic_mode}) already active for vehicle {vid}, skipping duplicate")
                return True
            # _default overlaps with any VIN (single-vehicle setup)
            if vid == DEFAULT_VEHICLE_ID or vehicle_id == DEFAULT_VEHICLE_ID:
                if can_take_over_ev_ownership(
                    existing_owner_mode,
                    owner_mode,
                    allow_takeover=allow_takeover,
                ):
                    existing_params["owner_mode"] = owner_mode
                    v_state["ownership"] = claim_ev_ownership(
                        hass,
                        config_entry,
                        vid,
                        owner_mode=owner_mode,
                        session_id=v_state.get("session_id"),
                        reason=v_state.get("reason") or None,
                        command=f"update_{owner_mode}",
                        extra={"charger_type": existing_params.get("charger_type", "tesla")},
                    )
                _LOGGER.info(
                    f"Dynamic session ({dynamic_mode}) already active for {vid}, "
                    f"skipping duplicate start for {vehicle_id}"
                )
                return True

    # Get common parameters with defaults
    min_charge_amps = _effective_min_charge_amps(params, hass)
    if prevalidated_generic_max is not None:
        max_charge_amps = prevalidated_generic_max
        max_charge_amps_source = prevalidated_generic_max_source or "params"
    else:
        max_charge_amps, max_charge_amps_source = _resolve_dynamic_max_charge_amps(
            hass,
            config_entry,
            params,
        )
    if params.get("charger_type", "tesla") == "generic":
        max_charge_amps = _effective_max_charge_amps(
            {
                **params,
                "max_charge_amps": max_charge_amps,
            },
            hass,
        )
    voltage = params.get("voltage", 240)
    stop_outside_window = params.get("stop_outside_window", False)
    charger_type = params.get("charger_type", "tesla")
    params = _with_sigenergy_charger_capabilities(config_entry, params, hass)
    priority = params.get("priority", 1)
    adaptive_smart_schedule_start = (
        dynamic_mode == "battery_target"
        and params.get("owner_mode") == "smart_schedule"
        and not params.get("no_grid_import", False)
        and not _coerce_positive_int(params.get("fixed_charge_amps"))
    )
    # A Scheduled Sigenergy EVAC start uses the same shared site envelope as
    # Smart Schedule, but it starts through the charger abstraction rather
    # than the Tesla branch below.  Do not let that routing difference bypass
    # the first-command headroom check.
    scheduled_sigenergy_headroom_start = (
        dynamic_mode == "battery_target"
        and params.get("owner_mode") == "scheduled"
        and params.get("charger_type") == "sigenergy"
        and not params.get("no_grid_import", False)
        and not _coerce_positive_int(params.get("fixed_charge_amps"))
    )
    initial_site_headroom_start = (
        adaptive_smart_schedule_start or scheduled_sigenergy_headroom_start
        or params.get('_shared_idle_free_grid') is _SHARED_IDLE_FREE_GRID
    )
    defer_battery_target_start = (
        adaptive_smart_schedule_start
        and charger_type == "tesla"
        and any(
            candidate_id != vehicle_id
            and candidate_state.get("active")
            and (
                candidate_params := candidate_state.get("params") or {}
            ).get("dynamic_mode", "battery_target") == "battery_target"
            and candidate_params.get("owner_mode") == "smart_schedule"
            and candidate_params.get("charger_type", "tesla") == "tesla"
            and not candidate_params.get("no_grid_import", False)
            and not _coerce_positive_int(candidate_params.get("fixed_charge_amps"))
            for candidate_id, candidate_state in entry_vehicles.items()
        )
    )
    allow_stale_entity_max_override = bool(
        params.get("allow_stale_entity_max_override")
    )
    if dynamic_mode == "solar_surplus" and max_charge_amps_source != "default":
        allow_stale_entity_max_override = True

    # Resolve phases early for logging and start_amps capping
    resolved_phases = _get_phases_from_config(hass, config_entry, params)

    # Mode-specific parameters
    max_grid_import_kw = 12.5  # Only the battery-target branch consumes this bound.
    if dynamic_mode == "solar_surplus":
        min_battery_soc = get_solar_surplus_min_battery_soc(params)
        mode_params = {
            "household_buffer_kw": params.get("household_buffer_kw", 0.5),
            "surplus_calculation": params.get("surplus_calculation", "grid_based"),
            "min_battery_soc": min_battery_soc,
            "pause_below_soc": params.get("pause_below_soc", max(0, min_battery_soc - 10)),
            "sustained_surplus_minutes": params.get("sustained_surplus_minutes", 2),
            "stop_delay_minutes": params.get("stop_delay_minutes", 5),
            "dual_vehicle_strategy": params.get("dual_vehicle_strategy", "priority_first"),
            "allow_parallel_charging": params.get("allow_parallel_charging", False),
            "max_battery_charge_rate_kw": params.get("max_battery_charge_rate_kw", 5.0),
        }
        start_amps = 0  # Don't start immediately in solar surplus mode
        parallel_info = ""
        if mode_params["allow_parallel_charging"]:
            parallel_info = f", parallel_charging=enabled (battery_max={mode_params['max_battery_charge_rate_kw']}kW)"
        _LOGGER.info(
            f"⚡ Starting solar surplus EV charging: buffer={mode_params['household_buffer_kw']}kW, "
            f"min_soc={mode_params['min_battery_soc']}%, amps={min_charge_amps}-{max_charge_amps}A, "
            f"phases={resolved_phases}{parallel_info}"
        )
    else:
        # Battery target mode (existing behavior)
        target_battery_charge_kw = params.get(
            "target_battery_charge_kw",
            params.get("max_battery_discharge_kw", 5.0)  # Fallback for old param name
        )
        no_grid_import = params.get("no_grid_import", False)
        resolved_import_kw = await _resolve_max_grid_import_kw(hass, config_entry, params)
        max_grid_import_kw = 12.5 if resolved_import_kw is None else resolved_import_kw
        mode_params = {
            "target_battery_charge_kw": target_battery_charge_kw,
            "reserve_battery_charge": params.get("reserve_battery_charge", True),
            "no_grid_import": no_grid_import,
            "grid_import_tolerance_kw": params.get("grid_import_tolerance_kw", 0.1),
            "max_inverter_kw": params.get("max_inverter_kw", 10.0),
            "fixed_charge_amps": (
                min(
                    max_charge_amps,
                    _coerce_positive_int(params.get("fixed_charge_amps"))
                    or max_charge_amps,
                )
                if params.get("fixed_charge_amps") is not None
                else None
            ),
            "requested_fixed_charge_amps": (
                _coerce_positive_int(params.get("fixed_charge_amps"))
                if params.get("fixed_charge_amps") is not None
                else None
            ),
        }
        start_amps = min(
            max_charge_amps,
            _coerce_positive_int(params.get("start_amps"), max_charge_amps)
            or max_charge_amps,
        )
        if no_grid_import:
            inverter_max_amps = int((mode_params["max_inverter_kw"] * 1000) / (voltage * resolved_phases))
            start_amps = min(start_amps, inverter_max_amps)
        if defer_battery_target_start:
            start_amps = 0
        no_grid_info = f", no_grid_import=enabled (inverter={mode_params['max_inverter_kw']}kW)" if no_grid_import else ""
        _LOGGER.info(
            f"⚡ Starting dynamic EV charging: target_battery_charge={target_battery_charge_kw}kW, "
            f"max_grid_import={max_grid_import_kw}kW, amps={min_charge_amps}-{max_charge_amps}A, "
            f"phases={resolved_phases}{no_grid_info}"
        )

        optimizer_start_ceiling_amps = None
        if owner_mode == "smart_schedule":
            planned_start_kw = _optimizer_planned_ev_charge_kw(
                hass, config_entry, vehicle_id, params
            )
            if (
                (planned_start_kw == 0 or params.get('_shared_idle_free_grid') is _SHARED_IDLE_FREE_GRID)
                and not _is_explicit_tesla_vin(str(vehicle_id or "").upper())
                and _smart_schedule_has_fresh_free_grid_authorization(
                    config_entry, vehicle_id, hass, params
                )
            ):
                planned_start_kw = None
            optimizer_start_ceiling_amps = _optimizer_ev_ceiling_amps(
                planned_start_kw,
                voltage=voltage,
                phases=resolved_phases,
                min_amps=min_charge_amps,
                max_amps=max_charge_amps,
            )
            if optimizer_start_ceiling_amps is not None:
                # A fresh LP directive supersedes the deadline-only fixed
                # rate: the LP already carries the deadline shortfall penalty.
                mode_params["fixed_charge_amps"] = None
                mode_params["requested_fixed_charge_amps"] = None
                start_amps = min(start_amps, optimizer_start_ceiling_amps)
                if optimizer_start_ceiling_amps <= 0:
                    if (shared_binding is not None and charger_type == "generic"
                            and owner_mode == "smart_schedule" and params.get("_optimizer_smart_start")):
                        # An adopted subminimum allocation is not a successful
                        # start. Do not claim a new zero-amp controller or mark
                        # this EV charging while waiting for a new solve.
                        _explain_start_refusal("optimizer_start_rate")
                        record_ev_command(
                            hass, config_entry, vehicle_id, command="start_smart_schedule", success=False,
                            reason="adopted Smart allocation is below the shared charger minimum",
                        )
                        return False
                    defer_battery_target_start = True
                    start_amps = 0

    # Get time window from context (passed from automation trigger)
    time_window_start = context.get("time_window_start") if context else None
    time_window_end = context.get("time_window_end") if context else None
    timezone = context.get("timezone", "UTC") if context else "UTC"

    # Validate and clamp the initial owned command before any physical start.
    # The command wrapper repeats this calculation under the site lock so a
    # concurrent trigger cannot double-spend the same phase headroom.
    if dynamic_mode == "battery_target" and not defer_battery_target_start:
        phase_safe_start_amps = await _phase_load_managed_target_amps(
            hass,
            config_entry,
            vehicle_id,
            start_amps,
            params,
        ) if _phase_load_management_applies(hass, config_entry, params) else start_amps
        if start_amps > 0 and phase_safe_start_amps <= 0:
            _explain_start_refusal("phase_headroom")
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason="per-phase mains headroom is unavailable",
            )
            return False
        start_amps = phase_safe_start_amps

    # Stop any existing dynamic charging for this vehicle.  Record whether that
    # teardown actually commanded the charger off: cloud EV telemetry lags the
    # command by a poll interval, so the not-yet-settled aftermath of our own
    # stop must never read back as evidence that the car is already charging.
    teardown_report: Dict[str, Any] = {}
    teardown_stop_charging = True
    free_grid_idle = params.get('_shared_idle_free_grid') is _SHARED_IDLE_FREE_GRID
    outgoing = entry_vehicles.get(vehicle_id)
    if (shared_binding is not None and isinstance(outgoing, dict) and outgoing.get('active')
            and owner_family((outgoing.get('params') or {}).get('owner_mode')) == 'smart_schedule'
            and owner_family(owner_mode) in {'price_level', 'solar_surplus'}
            and not _shared_smart_has_inactive_intent(hass, config_entry, vehicle_id, params)):
        return False
    if (shared_binding is not None and ('_opportunity_generation' in params or free_grid_idle)
            and isinstance(outgoing, dict) and outgoing.get('active')
            and outgoing.get('active_profile_id') == params.get('active_logical_vehicle_id')
            and not outgoing.get('pending_stop') and not outgoing.get('charging_started')
            and not outgoing.get('current_amps')):
        from .ev_ownership import get_ev_ownership
        lease_before = get_ev_ownership(hass, config_entry, vehicle_id)[1]
        observation = await _observe_shared_loadpoint_for_direct_lease(
            hass, config_entry, vehicle_id, outgoing.get('params') or {})
        if free_grid_idle:
            if not _shared_free_grid_authorized(hass, config_entry, vehicle_id, params):
                return False
        elif not await _shared_opportunity_revalidate(hass, config_entry, vehicle_id, params):
            return False
        if (entry_vehicles.get(vehicle_id) is not outgoing or outgoing.get('pending_stop')
                or lease_before is None or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not lease_before):
            return False
        if observation is None or not observation.fresh or observation.charging is None:
            return False
        if observation.charging is False:
            teardown_stop_charging = False
    if free_grid_idle and teardown_stop_charging:
        return False
    if (shared_binding is not None and isinstance(outgoing, dict) and outgoing.get('active')
            and owner_family((outgoing.get('params') or {}).get('owner_mode')) == 'smart_schedule'
            and owner_family(owner_mode) in {'price_level', 'solar_surplus'}
            and not _shared_smart_has_inactive_intent(hass, config_entry, vehicle_id, params)):
        return False
    if preserve_authorized is not None and not preserve_authorized():
        return False
    if shared_binding is not None and teardown_stop_charging:
        active_handover = await _try_active_shared_opportunity_handover(
            hass, config_entry, vehicle_id, outgoing,
            {**params, **mode_params, "voltage": voltage, "phases": resolved_phases,
             "min_charge_amps": min_charge_amps, "max_charge_amps": max_charge_amps},
            live_import_limit_kw=max_grid_import_kw, start_amps=start_amps,
        )
        if active_handover is not False:
            return bool(active_handover)
    teardown_ok = await _stop_dynamic_under_transition_lock(
        hass,
        config_entry,
        {
            "vehicle_id": vehicle_id,
            "stop_charging": teardown_stop_charging,
            "_physical_stop_report": teardown_report,
            "_user_initiated": bool(params.get("_user_initiated")),
        },
    )
    if not teardown_ok:
        if shared_binding is not None:
            _remember_shared_handover(
                hass, config_entry, vehicle_id, params,
                entry_vehicles.get(vehicle_id, {}).get("pending_stop"),
            )
        return False
    if not teardown_stop_charging and outgoing is not None:
        from .ev_ownership import get_ev_ownership
        snapshot = outgoing.get('executor_stop_snapshot')
        if (entry_vehicles.get(vehicle_id) is None
                and get_ev_ownership(hass, config_entry, vehicle_id)[1] is None and snapshot):
            try:
                snapshot['complete'](config_entry, snapshot)
            except Exception:
                _LOGGER.exception('Could not reconcile outgoing executor at idle handover')
    self_stopped_during_teardown = bool(
        teardown_report.get("physical_stop_vehicle_ids")
    )

    initial_battery_acceptance_learner: Dict[str, Any] = {}
    initial_amps_pre_set = False
    deferred_observed_amps: Optional[int] = None

    # The first physical command must respect the same measured site budget
    # as periodic dynamic updates.  Tesla needs a separate rate write before
    # its start command; Sigenergy's charger abstraction writes the safe rate
    # and starts atomically in the branch below.
    if dynamic_mode == "battery_target":
        paid_share = _smart_paid_grid_share(hass, config_entry, vehicle_id, params, starting=True)
    else:
        paid_share = None
    boost_start: dict[str, Any] | None = None
    grid_after_floor = params.get("_smart_grid_after_floor_pct") is not None
    standalone_battery = owner_mode == "smart_schedule" and params.get("_smart_handover_source") == "home_battery"
    if (dynamic_mode == "battery_target"
            and (initial_site_headroom_start or paid_share is not None or grid_after_floor or standalone_battery)
            and not defer_battery_target_start):
        live_status = await _get_initial_smart_schedule_live_status(
            hass,
            config_entry,
        )
        if grid_after_floor and not _smart_grid_after_floor_current(params, live_status):
            _explain_start_refusal("grid_after_floor")
            return False
        initial_reserve_kw = _resolve_battery_reservation_kw(
            session_target_kw=mode_params.get("target_battery_charge_kw", 0.0),
            reserve_battery_charge=params.get("reserve_battery_charge", True),
            planned_charge_kw=_optimizer_planned_battery_charge_kw(hass, config_entry),
            max_battery_charge_rate_kw=params.get("max_battery_charge_rate_kw"),
        )
        initial_amps = _initial_smart_schedule_battery_target_amps(
            live_status,
            max_grid_import_kw=max_grid_import_kw,
            target_battery_charge_kw=initial_reserve_kw,
            min_amps=min_charge_amps,
            max_amps=max_charge_amps,
            voltage=voltage,
            phases=resolved_phases,
            acceptance_learner=initial_battery_acceptance_learner,
        )
        if initial_amps is not None and optimizer_start_ceiling_amps is not None:
            initial_amps = min(initial_amps, optimizer_start_ceiling_amps)
        if standalone_battery:
            # A forecast of ESS energy is not proof it can supply a start.
            # Require measured non-grid power; do not probe an idle battery.
            from .live_status import known_home_battery_soc

            soc = known_home_battery_soc(live_status or {})
            measured_kw = sum(_smart_grid_share_live_sources_kw(live_status, initial_reserve_kw, starting=True))
            battery_start_amps = _optimizer_ev_ceiling_amps(
                measured_kw, voltage=voltage, phases=resolved_phases,
                min_amps=min_charge_amps, max_amps=max_charge_amps,
            )
            initial_amps = min(initial_amps or 0, battery_start_amps or 0, start_amps)
            switch_only = charger_type == "generic" and not params.get("charger_amps_entity")
            if (soc is None or soc <= params.get("pause_below_soc", 0) or initial_amps < min_charge_amps
                    or (switch_only and initial_amps < max_charge_amps)):
                _explain_start_refusal("home_battery_supply")
                return False
        paid_share_limited_start = False
        if initial_amps is not None and owner_mode == "smart_schedule":
            paid_share = _smart_paid_grid_share(hass, config_entry, vehicle_id, params, starting=True)
            if paid_share is not None:
                live_sources = _smart_grid_share_live_sources_kw(live_status, initial_reserve_kw, starting=True)
                min_start_kw = min_charge_amps * voltage * resolved_phases / 1000
                generic_boost = charger_type == "generic"
                cutoff_getter = _generic_evac_boost_cutoff if generic_boost else _evac_battery_boost_cutoff
                cutoff = cutoff_getter(config_entry)
                boost_candidate = cutoff is not None and (
                    (generic_boost and bool(params.get("charger_amps_entity")))
                    or (charger_type == "sigenergy" and params.get("sigenergy_charger_type") == "evac")
                )
                share_kw, _, used_battery = _smart_grid_share_rate_kw(
                    hass, config_entry, paid_share, live_sources, replan=not boost_candidate,
                )
                share_amps = _optimizer_ev_ceiling_amps(
                    share_kw, voltage=voltage, phases=resolved_phases,
                    min_amps=min_charge_amps, max_amps=max_charge_amps,
                )
                params["_enforce_smart_paid_rate"] = True
                paid_share_limited_start = (share_amps or 0) < initial_amps
                def boost_ready():
                    current_share = _smart_paid_grid_share(hass, config_entry, vehicle_id, params, starting=True)
                    return (current_share is not None and (not generic_boost or current_share == paid_share)
                            and cutoff_getter(config_entry) == cutoff
                            and _evac_smart_boost_start_ready(hass, config_entry, vehicle_id, params,
                                                             live_status, current_share, min_start_kw,
                                                             max_grid_kw=max_grid_import_kw if generic_boost else None))

                if cutoff is not None and boost_candidate and (share_amps or 0) < min_charge_amps <= min(initial_amps, start_amps) and boost_ready():
                    share_amps = min_charge_amps
                    params["_evac_smart_boost_start_ready"] = boost_ready
                    if generic_boost:
                        optimizer, _, _, _ = _optimizer_ev_slot(hass, config_entry, vehicle_id, params)
                        params["_generic_evac_boost_pilot"] = {
                            "cutoff": cutoff, "minimum_kw": min_start_kw, "share": paid_share,
                            "max_grid_kw": max_grid_import_kw,
                            "floor": max(cutoff, float(params.get("min_battery_soc", 0)),
                                         float(params.get("pause_below_soc", 0)),
                                         float(optimizer._config.backup_reserve) * 100),
                        }
                    else:
                        boost_start = {"cutoff": cutoff,
                                       "baseline_grid_kw": _live_status_power_kw(live_status or {}, "grid_power")}
                elif boost_candidate:
                    # Refusing a cold start should not send the same unusable
                    # battery share back to the actuator on every solve. Keep
                    # initial rate, source permissions and all write guards.
                    requested_retry = (
                        generic_boost and params.get("shared_loadpoint_binding")
                        and (share_amps or 0) < min_charge_amps <= min(initial_amps, start_amps)
                        and used_battery + 0.05 < paid_share[2]
                        and _evac_smart_boost_tariff_allowed(hass, config_entry, params)
                        and _request_smart_start_without_battery(hass, config_entry, vehicle_id, params)
                    )
                    if not requested_retry:
                        _smart_grid_share_rate_kw(hass, config_entry, paid_share, live_sources)
                initial_amps = min(initial_amps, start_amps, share_amps or 0)
                if ((charger_type == "generic" and not params.get("charger_amps_entity"))
                        or (charger_type == "sigenergy" and not params.get("supports_rate_control", True))):
                    if initial_amps < max_charge_amps:
                        initial_amps = 0
                        paid_share_limited_start = True
        if initial_amps is None:
            reason = "live site power is unavailable or invalid"
            _explain_start_refusal("site_power_unavailable")
            _LOGGER.info("Dynamic EV: start waiting for %s", reason)
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False
        if initial_amps <= 0:
            reason = ("adopted Smart grid share cannot support an executable rate"
                      if paid_share_limited_start else
                      f"site import headroom is below the configured {min_charge_amps}A minimum")
            _explain_start_refusal("smart_paid_source_shortfall" if paid_share_limited_start else "phase_headroom")
            _LOGGER.info("Dynamic EV: start waiting because %s", reason)
            record_ev_command(
                hass,
                config_entry,
                vehicle_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=reason,
            )
            return False
        start_amps = min(start_amps, initial_amps) if free_grid_idle else initial_amps
        if charger_type == "tesla":
            initial_amps_pre_set = await _set_vehicle_amps(
                hass,
                config_entry,
                vehicle_id,
                start_amps,
                params,
            )
            if initial_amps_pre_set:
                start_amps = _phase_applied_amps(params, start_amps)
            else:
                reason = f"could not pre-set the safe initial rate to {start_amps}A"
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason=reason,
                )
                return False

    prepare_preserve = params.get("_price_preserve_prepare")
    if prepare_preserve is not None and not await prepare_preserve():
        return False
    if free_grid_idle and not _shared_free_grid_authorized(hass, config_entry, vehicle_id, params):
        return False

    # For battery_target mode, start EV charging immediately
    # For solar_surplus mode, we wait for sufficient surplus before starting
    if dynamic_mode == "battery_target":
        if defer_battery_target_start:
            start_success = True
            if not self_stopped_during_teardown:
                observed_amps = await _observed_owned_charge_amps(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                if observed_amps is not None and observed_amps > 0.5:
                    deferred_observed_amps = max(
                        1,
                        int(round(observed_amps)),
                    )
            if deferred_observed_amps is not None:
                _LOGGER.info(
                    "Dynamic EV: Deferring %s at the optimizer's 0A ceiling; "
                    "fresh physical telemetry shows %dA, so the managed "
                    "session will reconcile it on the next controller update",
                    vehicle_id,
                    deferred_observed_amps,
                )
            else:
                _LOGGER.info(
                    "Dynamic EV: Deferring %s until the active site controller "
                    "allocates shared grid headroom",
                    vehicle_id,
                )
        elif charger_type in ("ocpp", "generic", "zaptec", "sigenergy") or _is_ha_native_charger_type(charger_type):
            start_params = dict(params)
            priority_switch = _prioritise_switch_only_price_level(hass, config_entry, params)
            if priority_switch:
                start_amps = max_charge_amps
                start_params["max_charge_amps"] = max_charge_amps
            if shared_binding is not None and (
                _shared_economic_request_for(hass.data.get(DOMAIN, {}).get(entry_id, {}), config_entry, params)
                or _nonpositive_shared_price_requires_grant(hass.data.get(DOMAIN, {}).get(entry_id, {}), params)
            ):
                ceiling = _shared_opportunity_ceiling_amps(hass, config_entry, vehicle_id, params)
                if ceiling in (None, 0) or (priority_switch and ceiling < start_amps):
                    return False  # No executable rate, not a stop request.
                start_amps = min(start_amps, ceiling)
            if charger_type == "sigenergy":
                start_params["_sigenergy_start_after_rate_limit"] = True
            start_entry = hass.data.get(DOMAIN, {}).get(entry_id, {})
            previous_native_receipt = start_entry.get("_shared_start_receipts", {}).get(vehicle_id)
            pending_starts = None
            if charger_type == "generic" and (
                _shared_generic_automatic_start(start_params) or start_params.get("require_physical_start_confirmation")
            ):
                pending_starts = hass.data.setdefault(DOMAIN, {}).setdefault(
                    entry_id, {}
                ).setdefault("_pending_generic_ev_starts", {})
                start_params["_generic_pending_start"] = {"cancelled": False}
                pending_starts[vehicle_id] = start_params["_generic_pending_start"]
            try:
                start_success = await _set_vehicle_amps(
                    hass, config_entry, vehicle_id, start_amps, start_params
                )
            finally:
                if (
                    pending_starts is not None
                    and pending_starts.get(vehicle_id)
                    is start_params.get("_generic_pending_start")
                ):
                    pending_starts.pop(vehicle_id, None)
            if start_success:
                start_amps = _phase_applied_amps(start_params, start_amps)
                if boost_start is not None:
                    boost_start["started_at"] = datetime.now(dt_timezone.utc)
            if not start_success:
                from .ev_ownership import get_ev_ownership

                native_receipt = start_entry.get("_shared_start_receipts", {}).get(vehicle_id)
                if (charger_type == "sigenergy" and native_receipt is not None
                        and native_receipt is not previous_native_receipt and native_receipt.get("waiting_for_power")
                        and native_receipt["lease"] is get_ev_ownership(hass, config_entry, vehicle_id)[1]):
                    # The write may have reached the charger. Bind the exact
                    # submitted attempt below rather than allowing a replay.
                    _LOGGER.info("Dynamic EV: EVAC Start dispatched without acknowledgement; awaiting observation")
                else:
                    _LOGGER.info(
                        "Dynamic EV: Could not set charger to %sA and start %s charging",
                        start_amps, charger_type,
                    )
                    record_ev_command(
                        hass, config_entry, vehicle_id, command=f"start_{owner_mode}",
                        success=False, reason="current limit or physical start failed",
                    )
                    return False
        else:
            require_physical_confirmation = bool(
                params.get("require_physical_start_confirmation")
                and charger_type == "tesla"
            )
            confirmation_baseline = None
            already_physically_charging = False
            command_started_at = None
            if require_physical_confirmation:
                confirmation_baseline = _tesla_physical_charging_snapshot(
                    hass,
                    config_entry,
                    vehicle_id,
                    params,
                )
                # Adopting a car that is genuinely already charging skips the
                # physical start *and* short-circuits this confirmation gate.
                # That is only safe when PowerSync did not just command this
                # charger off: after our own teardown stop the pre-stop
                # telemetry still reads "charging", so the recovery branch
                # would suppress the start command entirely and then confirm
                # it from stale evidence.  Fail closed to the normal
                # start-then-confirm path, which retries with bounded backoff.
                already_physically_charging = bool(
                    confirmation_baseline["charging"]
                    and confirmation_baseline["measurements"]
                    and not self_stopped_during_teardown
                )
                command_started_at = datetime.now().astimezone()

            start_params = dict(params)
            start_params["amps"] = start_amps
            if already_physically_charging:
                start_success = True
                _LOGGER.info(
                    "Dynamic EV: %s was already physically charging; "
                    "recovering it into the managed %s session",
                    vehicle_id,
                    owner_mode,
                )
            else:
                start_success = await _action_start_ev_charging(
                    hass,
                    config_entry,
                    start_params,
                    context,
                )
            if not start_success:
                _LOGGER.info("Dynamic EV: Could not start EV charging (vehicle may be disconnected)")
                record_ev_command(
                    hass,
                    config_entry,
                    vehicle_id,
                    command=f"start_{owner_mode}",
                    success=False,
                    reason="physical start failed",
                )
                return False

            # Set initial amps through the charger abstraction so OCPP and generic
            # chargers do not fall back to the Tesla-only amperage path.
            if not initial_amps_pre_set:
                amps_success = await _set_vehicle_amps(
                    hass, config_entry, vehicle_id, start_amps, params
                )
                applied_start_amps = _phase_applied_amps(params, start_amps)
                if amps_success or applied_start_amps != start_amps:
                    start_amps = applied_start_amps
                if not amps_success:
                    # This is expected - Tesla reports lower max amps until charging actually starts
                    _LOGGER.debug(f"Dynamic EV: Could not set initial amps to {start_amps}A (will adjust once charging starts)")

            if require_physical_confirmation:
                if already_physically_charging:
                    confirmed = True
                    evidence = ", ".join(
                        sorted(confirmation_baseline["measurements"])
                    )
                else:
                    confirmed, evidence = await _wait_for_tesla_physical_start(
                        hass,
                        config_entry,
                        vehicle_id,
                        params,
                        confirmation_baseline or {},
                        command_started_at or datetime.now().astimezone(),
                    )
                if not confirmed:
                    stop_success = await _action_stop_ev_charging(
                        hass,
                        config_entry,
                        {
                            **params,
                            "vehicle_id": vehicle_id,
                            "vehicle_vin": vehicle_id,
                            # A normal automated Tesla stop deliberately skips
                            # vehicles reported stopped or away. This request
                            # reconciles an accepted start whose telemetry may
                            # be stale, so it must reach the exact-VIN command
                            # path instead of trusting those suppressors.
                            "_force_tesla_stop_request": True,
                        },
                    )
                    stop_outcome = (
                        "accepted"
                        if stop_success
                        else "failed or was not accepted"
                    )
                    reason = (
                        "start request accepted but physical charging was not "
                        f"confirmed: {evidence}; compensating stop request "
                        f"{stop_outcome}"
                    )
                    _LOGGER.warning(
                        "Dynamic EV: %s for %s; no timer, session, or ownership "
                        "was created",
                        reason,
                        vehicle_id,
                    )
                    record_ev_command(
                        hass,
                        config_entry,
                        vehicle_id,
                        command=f"start_{owner_mode}",
                        success=False,
                        reason=reason,
                    )
                    return False
                _LOGGER.info(
                    "Dynamic EV: Confirmed physical Tesla charging for %s (%s)",
                    vehicle_id,
                    evidence,
                )
                still_allowed, _lease_id, _lease, block_reason = (
                    can_claim_ev_ownership(
                        hass,
                        config_entry,
                        vehicle_id,
                        owner_mode=owner_mode,
                        allow_takeover=allow_takeover,
                    )
                )
                if not still_allowed:
                    reason = (
                        block_reason
                        or "another EV mode claimed the loadpoint during start confirmation"
                    )
                    _LOGGER.info(
                        "Dynamic EV: Physical charging confirmed for %s but %s; "
                        "leaving charging command-neutral",
                        vehicle_id,
                        reason,
                    )
                    record_ev_command(
                        hass,
                        config_entry,
                        vehicle_id,
                        command=f"start_{owner_mode}",
                        success=False,
                        reason=reason,
                    )
                    return False

    if charger_type == "generic":
        still_allowed, _lease_id, _lease, block_reason = can_claim_ev_ownership(
            hass, config_entry, vehicle_id,
            owner_mode=owner_mode, allow_takeover=allow_takeover,
        )
        if not still_allowed:
            # A different controller owns the loadpoint now. Do not overwrite
            # its lease or stop its charging after our readback wait.
            record_ev_command(
                hass, config_entry, vehicle_id,
                command=f"start_{owner_mode}", success=False,
                reason=block_reason or "ownership changed during Generic start confirmation",
            )
            return False

    # Create the periodic update callback for this vehicle
    async def periodic_update(now) -> None:
        await _dynamic_ev_update(hass, config_entry, entry_id, vehicle_id)

    # Use faster update interval for BLE (no API rate limits) vs Fleet API
    ev_config = _get_ev_config(config_entry)
    ble_prefix = ev_config.get("ble_prefix", "")
    use_ble = _is_ble_available(hass, ble_prefix) if ble_prefix else False
    tbt_prefix = _resolve_teslemetry_bt_prefix(hass)
    use_tbt = _is_teslemetry_bt_available(hass, tbt_prefix)
    use_bt = use_ble or use_tbt
    update_interval = 10 if use_bt else 30
    _LOGGER.debug(f"Dynamic EV update interval: {update_interval}s (BLE={use_ble}, teslemetry_bt={use_tbt})")

    cancel_timer = async_track_time_interval(
        hass,
        periodic_update,
        timedelta(seconds=update_interval),
    )

    # Build full params dict
    full_params = {
        "dynamic_mode": dynamic_mode,
        "owner_mode": owner_mode,
        "vehicle_vin": params.get("vehicle_vin"),
        "vehicle_name": params.get("vehicle_name"),
        "notify_on_start": params.get("notify_on_start", True),
        # Preserve the selected shared-profile identity for periodic rate and
        # teardown commands, which are keyed by the physical loadpoint.
        "logical_vehicle_id": params.get("logical_vehicle_id"),
        "active_logical_vehicle_id": params.get("active_logical_vehicle_id"),
        "shared_loadpoint_binding": bool(params.get("shared_loadpoint_binding")),
        "min_charge_amps": min_charge_amps,
        "configured_max_charge_amps": params.get(
            "configured_max_charge_amps",
            params.get("max_charge_amps"),
        ),
        "max_charge_amps": max_charge_amps,
        "max_charge_amps_source": max_charge_amps_source,
        "allow_stale_entity_max_override": allow_stale_entity_max_override,
        "prefer_vin_scoped_current_control": bool(
            params.get("prefer_vin_scoped_current_control")
        ),
        "voltage": voltage,
        "phases": _get_phases_from_config(hass, config_entry, params),
        "stop_outside_window": stop_outside_window,
        "time_window_start": time_window_start,
        "time_window_end": time_window_end,
        "timezone": timezone,
        "charger_type": charger_type,
        **mode_params,
        "_smart_paid_grid_share": params.get("_smart_paid_grid_share"),
        "_smart_grid_after_floor_pct": params.get("_smart_grid_after_floor_pct"),
        "_smart_grid_after_floor_at": params.get("_smart_grid_after_floor_at"),
        "_smart_max_grid_price_cents": params.get("_smart_max_grid_price_cents"),
        # Resolve site settings again on each tick. Keep only the session's
        # explicit ceiling here so a live setting change can take effect.
        "max_grid_import_kw": params.get("max_grid_import_kw"),
        "_last_tesla_site_import_kw": params.get("_last_tesla_site_import_kw"),
        # Pass through generic charger entities if present
        "charger_switch_entity": params.get("charger_switch_entity"),
        "charger_amps_entity": params.get("charger_amps_entity"),
        "charger_status_entity": params.get("charger_status_entity"),
        "charger_power_entity": params.get("charger_power_entity"),
        "tesla_charge_current_entity": params.get(
            "tesla_charge_current_entity"
        ),
        "tesla_charging_state_entity": params.get(
            "tesla_charging_state_entity"
        ),
        "ocpp_charger_id": params.get("ocpp_charger_id"),
        "sigenergy_charger_host": params.get("sigenergy_charger_host"),
        "sigenergy_charger_port": params.get("sigenergy_charger_port"),
        "sigenergy_charger_slave_id": params.get("sigenergy_charger_slave_id"),
        "sigenergy_charger_type": params.get("sigenergy_charger_type"),
        "sigenergy_charger_charge_power_limit_entity": params.get(
            "sigenergy_charger_charge_power_limit_entity"
        ),
        "sigenergy_charger_discharge_power_limit_entity": params.get(
            "sigenergy_charger_discharge_power_limit_entity"
        ),
        # Manual and Boost sessions opt into the shared phase budget explicitly;
        # the periodic controller needs the flag on the stored params to keep
        # clamping their rate on every later tick.
        "phase_load_management_required": bool(
            params.get("phase_load_management_required")
        ),
        "phase_requested_amps": params.get("phase_requested_amps"),
    }
    if shared_binding is not None and '_opportunity_generation' in params:
        opportunity_entry = hass.data.get(DOMAIN, {}).get(entry_id, {})
        opportunity = opportunity_entry.get('_shared_opportunity_request') or {}
        nonpositive = _nonpositive_shared_price_requires_grant(opportunity_entry, params)
        if ((opportunity.get('economic_solar') is not None or nonpositive
             or (owner_mode == 'price_level_recovery' and opportunity.get('price_level_timing') == 'optimize_timing'))
                and opportunity.get('generation') == params['_opportunity_generation']):
            full_params['_opportunity_generation'] = params['_opportunity_generation']
            if nonpositive:
                full_params['_shared_nonpositive_price_grant'] = True
    full_params = _with_sigenergy_charger_capabilities(config_entry, full_params, hass)

    # Initialize entry-level state dict if needed
    if entry_id not in _dynamic_ev_state:
        _dynamic_ev_state[entry_id] = {}

    # Store vehicle-specific state
    # Read entity max for Tesla chargers to avoid over-reporting amps
    # Note: Tesla reports max=16A when car is idle; real max (e.g. 32A for wall connector)
    # only appears once charging starts. We apply a preliminary cap here and re-check later.
    if charger_type == "tesla" and vehicle_id != DEFAULT_VEHICLE_ID:
        try:
            entity = await _get_tesla_ev_entity(
                hass,
                r"number\..*(charging_amps|charge_current)(?:_\d+)?$",
                vehicle_id,
            )
            if entity:
                entity_state = hass.states.get(entity)
                if entity_state:
                    entity_max = int(entity_state.attributes.get("max", max_charge_amps))
                    if (
                        entity_max < full_params.get("max_charge_amps", 32)
                        and full_params.get("allow_stale_entity_max_override")
                    ):
                        _LOGGER.debug(
                            "Skipping Tesla idle entity max cap %dA; "
                            "using configured max %dA from %s",
                            entity_max,
                            full_params.get("max_charge_amps", 32),
                            full_params.get("max_charge_amps_source", "params"),
                        )
                    elif entity_max < full_params.get("max_charge_amps", 32):
                        _LOGGER.info(
                            f"Preliminary cap: max_charge_amps to {entity_max}A "
                            f"(will re-check after charging starts)"
                        )
                        full_params["max_charge_amps"] = entity_max
        except Exception:
            pass

    recovered_continuation_amps = None
    if dynamic_mode == "solar_surplus":
        recovered_continuation_amps = (
            _consume_recovered_solar_surplus_continuation_amps(
                hass,
                config_entry,
                vehicle_id,
                full_params,
            )
        )
    initial_current_amps = (
        recovered_continuation_amps
        if recovered_continuation_amps is not None
        else (
            deferred_observed_amps
            if deferred_observed_amps is not None
            else start_amps
        )
    )
    recovered_continuation = recovered_continuation_amps is not None

    _dynamic_ev_state[entry_id][vehicle_id] = {
        "active": True,
        "active_profile_id": full_params.get("active_logical_vehicle_id"),
        "params": full_params,
        "current_amps": initial_current_amps,
        "target_amps": initial_current_amps,
        "_ev_rate_changed_at": (datetime.now(dt_timezone.utc)
                                if initial_current_amps and dynamic_mode == "battery_target" else None),
        "cancel_timer": cancel_timer,
        "priority": priority,
        "paused": False,
        "paused_reason": None,
        "charging_started": (
            recovered_continuation
            or deferred_observed_amps is not None
            or (dynamic_mode == "battery_target" and not defer_battery_target_start)
        ),
        "external_start_detection_armed": (
            dynamic_mode == "solar_surplus" and not recovered_continuation
        ),
        "external_manual_override": False,
        "entity_max_rechecked": False,  # Re-check Tesla entity max after charging starts
        "allocated_surplus_kw": 0,
        "_battery_acceptance_learner": initial_battery_acceptance_learner,
        "reason": (
            "Recovered Solar Surplus session after Home Assistant restart"
            if recovered_continuation
            else ""
        ),
        "vehicle_name": full_params.get("vehicle_name"),
        "session_id": None,  # Will be set when session tracking starts
    }

    # Start charging session tracking
    if boost_start is not None:
        _dynamic_ev_state[entry_id][vehicle_id]["_evac_smart_boost_start"] = boost_start
    try:
        from .ev_charging_session import get_session_manager
        session_manager = get_session_manager()
        if session_manager:
            logical_vehicle_id = params.get("active_logical_vehicle_id", vehicle_id)
            shared_soc = _logical_session_soc_provenance(
                hass, config_entry, logical_vehicle_id
            )
            # Shared logical sessions may use only their selected profile's
            # state entity. Other vehicle types retain their existing live
            # Tesla start SoC behavior.
            if shared_soc:
                initial_soc = shared_soc["start_soc"]
            elif params.get("shared_loadpoint_binding"):
                initial_soc = None
            else:
                initial_soc = await _ev_session_soc(hass, config_entry, vehicle_id, params)

            session = await session_manager.start_session(
                vehicle_id=logical_vehicle_id,
                logical_vehicle_id=logical_vehicle_id,
                loadpoint_id=vehicle_id,
                mode=owner_mode,
                **({"pending": True} if params.get("shared_loadpoint_binding") else {}),
                start_soc=int(initial_soc) if initial_soc is not None else None,
                **{key: value for key, value in shared_soc.items() if key != "start_soc"},
            )
            _dynamic_ev_state[entry_id][vehicle_id]["session_id"] = session.id
            _LOGGER.info(f"📊 Started charging session {session.id}")
    except Exception as e:
        _LOGGER.debug(f"Could not start session tracking: {e}")

    session_runtime = _dynamic_ev_state[entry_id][vehicle_id]
    session_id = session_runtime.get("session_id")
    dispatch_lease = None
    if shared_binding is not None:
        from .ev_ownership import get_ev_ownership

        dispatch_lease = get_ev_ownership(hass, config_entry, vehicle_id)[1]
    session_runtime["ownership"] = claim_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        owner_mode=owner_mode,
        session_id=session_id,
        reason=_dynamic_ev_state[entry_id][vehicle_id].get("reason") or None,
        command=(
            f"resume_{owner_mode}"
            if recovered_continuation
            else f"start_{owner_mode}"
        ),
        extra={
            "active_profile_id": params.get("active_logical_vehicle_id"),
            "charger_type": charger_type,
            # A fresh physical observation is runtime truth, not a command.
            # Keep the deferred LP directive as the last commanded value so
            # restart recovery cannot misrepresent an observed 32A draw as a
            # rate PowerSync issued.
            "last_commanded_amps": (
                start_amps
                if deferred_observed_amps is not None
                else initial_current_amps
            ),
        },
    )

    if shared_binding is not None:
        from .shared_start_receipt import bind_session

        bind_session(hass.data.get(DOMAIN, {}).get(entry_id, {}), vehicle_id,
                     session_runtime, dispatch_lease, session_runtime["ownership"])

    # Bind continuation at the actual session boundary, even if no periodic
    # charger tick runs between this Start and the next tariff slot.
    if owner_mode == 'price_level_recovery' and '_opportunity_generation' in full_params:
        _optimized_recovery_rate_scope(hass, config_entry, vehicle_id, _dynamic_ev_state[entry_id][vehicle_id], full_params)

    # Also store in hass.data for access from other places (for API endpoints)
    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]

    mode_label = "solar surplus" if dynamic_mode == "solar_surplus" else "battery target"
    _LOGGER.info("⚡ Dynamic EV %s (%s mode, vehicle=%s)",
                 "awaiting Start confirmation" if session_runtime.get("_shared_start_waiting") else "controller armed",
                 mode_label, vehicle_id)

    # Send push notification if enabled
    # For solar_surplus mode, skip the immediate notification — a notification will be
    # sent when charging actually starts (after conditions are met) in _dynamic_ev_update
    notify_on_start = params.get("notify_on_start", True)
    if notify_on_start and dynamic_mode != "solar_surplus" and shared_binding is None:
        try:
            # Look up vehicle name from VIN, fallback to param or truncated VIN
            vehicle_name = params.get("vehicle_name")
            if not vehicle_name and vehicle_id:
                vehicle_name = _get_vehicle_name_from_vin(hass, vehicle_id)
            if not vehicle_name:
                vehicle_name = (vehicle_id[:8] if len(vehicle_id) > 8 else vehicle_id) if vehicle_id and vehicle_id != DEFAULT_VEHICLE_ID else "EV"
            await _send_expo_push(
                hass,
                "EV Charging",
                f"{vehicle_name} started",
                notification_type="ev_charge_started",
            )
        except Exception as e:
            _LOGGER.debug(f"Could not send start notification: {e}")

    return True


def _warn_shared_stop_storage_failure(hass, config_entry, vid, pending):
    from ..action_events import publish_ev_command
    publish_ev_command(hass, config_entry, vid, {
        "command": "stop", "at": pending["requested_at"].isoformat(),
        "source": "powersync", "success": False,
        "reason": "Stop recovery storage failed; restart recovery is not assured.",
    })


def is_shared_stop_fenced(hass, config_entry, physical_id):
    """Whether the canonical Generic/EVAC loadpoint has an unresolved stop.

    Call after recovery and recheck immediately at every serialized I/O boundary;
    this predicate alone does not serialize a check with a device write.
    """
    state = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical_id)
    entry = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    return bool(entry.get("_shared_stop_fences", {}).get(physical_id)
                or (state and state.get("pending_stop")))


def _shared_stop_binding_snapshot(config_entry):
    """Record configuration affecting the physical endpoint and selector."""
    import json
    from .shared_loadpoint import binding_for_entry
    binding = binding_for_entry(config_entry)
    if binding is None:
        return None
    options = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    relevant = {k: v for k, v in options.items() if k.startswith((
        "shared_loadpoint_", "generic_charger_", "sigenergy_charger_", "sigenergy_modbus_host"
    ))}
    return json.dumps(relevant, sort_keys=True, separators=(",", ":"), default=str)


async def async_load_pending_shared_stops(hass, config_entry):
    """Restore command fences, never ownership or authorization to redispatch."""
    from .shared_stop_storage import PHYSICAL_IDS, load_pending_stop
    entry = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    store = entry.get("automation_store")
    vehicles = _dynamic_ev_state.setdefault(config_entry.entry_id, {})
    for vid in PHYSICAL_IDS:
        try:
            record = await load_pending_stop(store, vid)
        except Exception:
            _LOGGER.exception("Cannot recover pending EV stops; fencing %s", vid)
            record = None
            pending = {"requested_at": datetime.now(dt_timezone.utc), "record": None,
                       "status": "storage_error", "recovered": True}
            _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
        else:
            if record is None:
                continue
            pending = {"requested_at": datetime.fromisoformat(record["first_attempt_at"]),
                       "record": record, "status": "recovered", "recovered": True}
            if record.get("last_status") == "validation_rejected_before_dispatch":
                _LOGGER.warning("Pending Generic stop for %s was rejected before dispatch; "
                                "ownership cannot be proven after restart, retaining fence", vid)
        existing = vehicles.get(vid)
        if existing and existing.get("pending_stop"):
            pending = existing["pending_stop"]
        elif existing:
            existing["pending_stop"] = pending
        else:
            vehicles[vid] = {"active": False, "params": (record or {}).get("parameters", {}),
                             "session_id": (record or {}).get("session_id"),
                             "pending_stop": pending}
        entry.setdefault("_shared_stop_fences", {})[vid] = pending
    if vehicles:
        entry["dynamic_ev_state"] = vehicles
    else:
        _dynamic_ev_state.pop(config_entry.entry_id, None)


async def async_reconcile_pending_shared_stops(hass, config_entry):
    """Observe pending stops and retry only proven pre-dispatch rejections."""
    from .ev_ownership import get_ev_ownerships
    from .shared_stop_storage import settle_pending_stop, load_pending_stop, upsert_pending_stop
    from .external_session_reconciler import generic_stop_observation_from_hass, evac_stop_observation_from_reader
    from ..action_events import update_unverified_stop_alert

    async with _start_dynamic_lock:
        vehicles = _dynamic_ev_state.get(config_entry.entry_id, {})
        store = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("automation_store")
        for vid, state in list(vehicles.items()):
            pending = state.get("pending_stop")
            if not pending:
                continue
            record = pending.get("record")
            if not record:
                if pending.get("recovered") or not pending.get("volatile_record"):
                    continue
                record = pending["volatile_record"]
            observation = None
            settled = False
            if not pending.get("recovered"):
                settled = await _settle_pending_shared_stop(hass, config_entry, vid, state, vehicles)
                observation = pending.get("latest_observation")
                if not settled:
                    await _retry_pending_evac_stop(hass, config_entry, vid, state, vehicles, pending, store)
                    record = pending.get("record") or pending.get("volatile_record") or record
            else:
                def current():
                    from .ev_charging_session import get_session_manager
                    owners = get_ev_ownerships(hass, config_entry)
                    manager = get_session_manager()
                    active = manager.active_sessions.get(vid) if manager else None
                    return (vehicles.get(vid) is state and state.get("pending_stop") is pending
                            and pending.get("record") == record
                            and (active is None or active.id == record["session_id"])
                            and vid not in owners and "_default" not in owners
                            and record.get("binding_id") == vid
                            and record.get("binding_snapshot") is not None
                            and record["binding_snapshot"] == _shared_stop_binding_snapshot(config_entry))
                timestamp = record.get("dispatch_at")
                if current() and timestamp:
                    stop_at = datetime.fromisoformat(timestamp)
                    physical = record["parameters"]
                    if vid == "generic_ev" and physical.get("charger_type") == "generic":
                        observation = generic_stop_observation_from_hass(hass, binding_id=vid, params=physical, stop_at=stop_at)
                    elif vid == "sigenergy_charger" and physical.get("charger_type") == "sigenergy":
                        config = _sigenergy_charger_config(config_entry, physical)
                        if config.get("host") and config.get("charger_type") == "evac":
                            try:
                                controller = _new_sigenergy_charger(config)
                                try:
                                    observation = await evac_stop_observation_from_reader(binding_id=vid, stop_at=stop_at, read_input_registers=controller._read_input_registers)
                                finally:
                                    await controller.disconnect()
                            except Exception:
                                _LOGGER.exception("Could not observe recovered EVAC stop for %s", vid)
                    if observation and observation.charging is False and current():
                        try:
                            latest = await load_pending_stop(store, vid)
                            if latest == record and current():
                                await settle_pending_stop(store, vid, expected_generation=record["generation"], expected_revision=record["revision"], entry_id=config_entry.entry_id)
                                if current():
                                    del vehicles[vid]
                                    hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).pop(vid, None)
                                    settled = True
                                else:
                                    await _restore_deleted_shared_stop(store, vid, pending, record)
                        except Exception:
                            _LOGGER.exception("Cannot settle recovered EV stop for %s", vid)
                            _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            if settled and observation is not None and record.get("owner_kind") == "external" and record.get("observed_session_token"):
                from .external_session_reconciler import load_reconciliation_state, persist_reconciliation_state
                external = load_reconciliation_state(hass, config_entry, vid)
                if (external.observed_session_token == record["observed_session_token"]
                        and external.active_profile_id == record["profile_id"]):
                    external.stop_outcome = {"status": "confirmed"}
                    external.origin = "unknown"
                    external.physical_active = False
                    external.observed_at = observation.observed_at
                    if external.temporary_external_lease_token == record.get("resolver_stop_lease_token"):
                        external.temporary_external_lease_token = None
                    try:
                        await persist_reconciliation_state(hass, config_entry, vid, external)
                    except Exception:
                        _LOGGER.exception("Cannot persist confirmed external EV stop for %s", vid)
                        _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            now = datetime.now(dt_timezone.utc)
            alert_state = {"entry_id": config_entry.entry_id, "loadpoint_id": vid,
                           "episode_id": record["generation"], "first_stop_at": record["first_attempt_at"],
                           "warned": record["alerted"], "cleared": False}
            evidence = None
            if observation is not None:
                evidence = {"episode_id": record["generation"], "observed_at": observation.observed_at,
                            "charging": observation.charging}
            if not settled or pending.get("recovered"):
                update_unverified_stop_alert(hass, config_entry, vid, now=now, first_stop_at=pending["requested_at"],
                                             episode_id=record["generation"], status="verified" if settled else "unresolved",
                                             observation=evidence, episode_state=alert_state)
            if not pending.get("record"):
                record["alerted"] = alert_state["warned"]
            elif not settled and alert_state["warned"] and not record["alerted"]:
                try:
                    pending["record"] = await upsert_pending_stop(store, vid, {**record, "alerted": True},
                        expected_generation=record["generation"], expected_revision=record["revision"])
                except Exception:
                    _LOGGER.exception("Cannot persist EV stop alert for %s", vid)
                    _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
        if not vehicles:
            _dynamic_ev_state.pop(config_entry.entry_id, None)
            hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).pop("dynamic_ev_state", None)
    # Hardware/ancillary cleanup must not run while the transition lock is held.
    import sys
    planner = sys.modules.get(f"{__package__}.ev_charging_planner")
    cleanup = getattr(planner, "async_cleanup_settled_shared_executors", None)
    if cleanup:
        try:
            await cleanup(config_entry)
        except Exception:
            _LOGGER.exception("Could not clean up settled shared EV executors")


async def _retry_pending_evac_stop(hass, config_entry, vid, state, vehicles, pending, store):
    """Retry a live, definitely undispatched stop under both existing locks."""
    from copy import deepcopy
    from .ev_ownership import get_ev_ownership, get_ev_ownerships
    from .ev_charging_session import get_session_manager
    from .external_session_reconciler import load_reconciliation_state
    from .shared_loadpoint import resolve_active_shared_profile
    from .shared_stop_storage import MalformedPendingStop, PendingStopConflict, upsert_pending_stop

    record = pending.get("record") or pending.get("volatile_record")
    generic = vid == "generic_ev" and state.get("direct_stop_only")
    if ((vid != "sigenergy_charger" and not generic) or pending.get("recovered") or not record
            or pending.get("status") != "failed"
            or record.get("last_status") != ("validation_rejected_before_dispatch" if generic else "connect_rejected_before_dispatch")
            or record.get("dispatch_at") is not None or pending.get("dispatch_at")
            or record.get("attempt_count", 3) >= 3
            or (not generic and (not pending.get("evac_config") or pending["evac_config"].get("charger_type") != "evac"))):
        return
    now = datetime.now(dt_timezone.utc)
    try:
        if (now - datetime.fromisoformat(record["last_attempt_at"])).total_seconds() < 30:
            return
    except (KeyError, TypeError, ValueError):
        return
    generation = record.get("generation")
    if not generation or generation != pending.get("generation"):
        return
    expected_record = record
    expected_value = deepcopy(record)
    lease = pending.get("lease")
    selected = pending.get("selected_profile")

    def current():
        live_record = pending.get("record") or pending.get("volatile_record")
        lease_id, live = get_ev_ownership(hass, config_entry, vid)
        manager = get_session_manager()
        active = manager.active_sessions.get(vid) if manager else None
        if (live_record is not expected_record or live_record != expected_value
                or live_record.get("generation") != generation or pending.get("generation") != generation
                or _dynamic_ev_state.get(config_entry.entry_id) is not vehicles
                or vehicles.get(vid) is not state or state.get("pending_stop") is not pending
                or state.get("session_id") != pending.get("session_id")
                or (active is not None and active.id != pending.get("session_id"))
                or (manager is not None and pending.get("session_id") is not None and active is None)
                or hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).get(vid) is not pending
                or lease is None or live is not lease or lease_id != vid
                or "_default" in get_ev_ownerships(hass, config_entry)
                or any(lease.get(k) != v for k, v in pending["lease_identity"].items())
                or pending.get("binding_snapshot") != _shared_stop_binding_snapshot(config_entry)
                or not selected or resolve_active_shared_profile(hass, config_entry) != selected):
            return False
        if generic:
            physical = pending.get("physical_params", {})
            original = state.get("params", {})
            for key in ("charger_type", "charger_switch_entity", "charger_amps_entity"):
                if physical.get(key) != live_record["parameters"].get(key) or original.get(key) != physical.get(key):
                    return False
        if live_record.get("owner_kind") == "external":
            external = load_reconciliation_state(hass, config_entry, vid)
            if (not live_record.get("observed_session_token")
                    or external.observed_session_token != live_record["observed_session_token"]
                    or external.active_profile_id != live_record["profile_id"]
                    or external.temporary_external_lease_token != live_record.get("resolver_stop_lease_token")):
                return False
        return True

    entry = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    lock = entry.setdefault("_shared_physical_io_locks", {}).setdefault(vid, asyncio.Lock())
    async with lock:
        if not current() or (pending.get("record") or pending.get("volatile_record")) is not record:
            return
        now = datetime.now(dt_timezone.utc)
        updated = {**record, "last_status": "unknown", "attempt_count": record["attempt_count"] + 1,
                   "last_attempt_at": now.isoformat()}
        pending["volatile_record"] = updated
        if pending.get("record") is not None:
            try:
                saved = await upsert_pending_stop(store, vid, updated, expected_generation=generation,
                                                  expected_revision=record["revision"])
            except (MalformedPendingStop, PendingStopConflict):
                pending["status"] = "storage_conflict"
                _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
                return
            except asyncio.CancelledError:
                pending["record"] = None
                pending["status"] = "unconfirmed"
                raise
            except Exception:
                pending["record"] = None
                expected_record = updated
                expected_value = deepcopy(updated)
                _LOGGER.exception("Could not persist shared stop retry for %s; attempting with in-memory fence", vid)
                _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            else:
                if not current():
                    return
                pending["record"] = saved
                updated = saved
                expected_record = saved
                expected_value = deepcopy(saved)
        else:
            expected_record = updated
            expected_value = deepcopy(updated)
        if not current():
            return
        pending["status"] = "unconfirmed"
        pending["retry_guard"] = current
        dispatch_token = _shared_stop_dispatch.set(pending)
        direct_token = None
        params = dict(pending["physical_params"])
        params["vehicle_id"] = vid
        direct = pending.get("direct_request")
        if direct:
            for key in ("_shared_handoff_stop_authorization", "_shared_handoff_outgoing_profile_id"):
                if key in direct:
                    params[key] = direct[key]
            direct_token = _direct_shared_stop_owner.set((asyncio.current_task(), state, pending, direct))
        try:
            if generic:
                switch = (params.get("charger_switch_entity") or "").strip()
                domain = _generic_charger_switch_domain(switch)
                amps_entity = (params.get("charger_amps_entity") or "").strip()
                if not _shared_generic_stop_authorized(hass, config_entry, vid, params):
                    result = False
                elif domain and hass.states.get(switch):
                    _mark_shared_stop_dispatch()
                    await hass.services.async_call(domain, "turn_off", {"entity_id": switch}, blocking=True)
                    result = True
                elif switch or not amps_entity:
                    result = _GENERIC_VALIDATION_REJECTED
                else:
                    result = await _set_generic_charger_amps_entity(hass, amps_entity, 0)
            else:
                result = await _stop_sigenergy_charger(hass, config_entry, params)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Shared stop retry failed for %s", vid)
            result = False
        finally:
            _shared_stop_dispatch.reset(dispatch_token)
            if direct_token is not None:
                _direct_shared_stop_owner.reset(direct_token)
            pending.pop("retry_guard", None)
        if not current():
            return
        status = ("validation_rejected_before_dispatch" if result is _GENERIC_VALIDATION_REJECTED
                  else "connect_rejected_before_dispatch" if result is _EVAC_CONNECT_REJECTED
                  else "unconfirmed" if result else "unknown")
        updated = {**updated, "last_status": status,
                   "dispatch_at": pending["dispatch_at"].isoformat() if pending.get("dispatch_at") else None}
        pending["volatile_record"] = updated
        pending["status"] = "failed" if result is _GENERIC_VALIDATION_REJECTED or not result else "unconfirmed"
        if pending.get("record") is not None:
            before = pending["record"]
            try:
                saved = await upsert_pending_stop(store, vid, updated, expected_generation=generation,
                                                  expected_revision=before["revision"])
                if current() and pending.get("record") is before:
                    pending["record"] = saved
            except Exception:
                pending["record"] = None
                _LOGGER.exception("Could not persist shared stop retry outcome for %s", vid)
                _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)


async def _restore_deleted_shared_stop(store, vid, pending, record):
    """Restore the old episode if its identity changed during deletion.

    CAS refuses to overwrite any newer persisted episode; the in-memory fence
    remains in place regardless of the outcome.
    """
    from .shared_stop_storage import upsert_pending_stop
    try:
        pending["record"] = await upsert_pending_stop(
            store, vid, record, expected_generation=None, expected_revision=None
        )
    except Exception:
        _LOGGER.exception("Could not restore pending EV stop for %s after identity change", vid)


async def _settle_pending_shared_stop(hass, config_entry, vid, state, vehicles):
    """Settle only the exact fenced runtime after post-request idle evidence.

    Caller holds the dynamic transition lock. Direct readback establishes
    observed low delivery, not contactor position or causation.
    """
    from .ev_ownership import get_ev_ownership, get_ev_ownerships, get_ev_last_commands, release_ev_ownership
    from .external_session_reconciler import (
        generic_stop_observation_from_hass, evac_stop_observation_from_reader,
    )

    pending = state["pending_stop"]
    lease = pending.get("lease")
    session_id = pending.get("session_id")

    def current():
        lease_id, live = get_ev_ownership(hass, config_entry, vid)
        return (
            _dynamic_ev_state.get(config_entry.entry_id) is vehicles
            and vehicles.get(vid) is state and state.get("pending_stop") is pending
            and state.get("session_id") == session_id
            and lease_id == vid and lease is not None and live is lease
            # release_ev_ownership also removes the default alias.
            and "_default" not in get_ev_ownerships(hass, config_entry)
            and all(lease.get(k) == v for k, v in pending["lease_identity"].items())
        )

    pending["latest_observation"] = None
    if (not current() or pending.get("status") == "pending"
            or not pending.get("dispatch_at")):
        return False
    physical_params = pending["physical_params"]
    if physical_params.get("charger_type") == "generic":
        observation = generic_stop_observation_from_hass(
            hass, binding_id=vid,
            params=physical_params,
            stop_at=pending["dispatch_at"],
        )
    else:
        config = pending["evac_config"]
        if not config["host"] or config["charger_type"] != "evac":
            return False
        try:
            controller = _new_sigenergy_charger(config)
            try:
                observation = await evac_stop_observation_from_reader(
                    binding_id=vid, stop_at=pending["dispatch_at"],
                    read_input_registers=controller._read_input_registers,
                )
            finally:
                await controller.disconnect()
        except Exception:
            _LOGGER.exception("EVAC stop observation failed for %s", vid)
            return False
    try:
        observer = hass.data.get('power_sync', {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            observer.emit('ev', {'event': 'stop_observation',
                                 'trace_id': pending.get('diagnostic_trace_id'),
                                 'charging': observation.charging,
                                 'power_kw': observation.power_kw,
                                 'charger_type': physical_params.get('charger_type'),
                                 'observation_age_seconds': ((datetime.now(dt_timezone.utc) - observation.observed_at).total_seconds()
                                                             if observation.observed_at is not None else None),
                                 **pending.get('diagnostic_opportunity_link', {})})
    except Exception:
        pass
    if current():
        pending["latest_observation"] = observation
    if observation.charging is not False or not current():
        return False

    # A warning is tied to the command and alert present when this stop was
    # fenced. Never let an older transaction settle a replacement episode.
    warning_command = pending.get("warning_command")
    warning_episode = pending.get("warning_episode")
    commands = get_ev_last_commands(hass, config_entry)
    alerts = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("ev_stop_alerts", {})

    # End only the matching history generation under the session manager's
    # lock. Its ordinary end_session is keyed solely by vehicle, so checking
    # outside that lock could accidentally close a newer session.
    try:
        from .ev_charging_session import get_session_manager
        manager = get_session_manager()
        if manager:
            async with manager._session_lock:
                active = manager.active_sessions.get(vid)
                if active is not None and active.id != session_id:
                    return False
                if (active is not None and session_id and current()
                        and not pending["params"].get("_shared_runtime_pause")):
                    profile = state.get("active_profile_id") or physical_params.get("active_logical_vehicle_id")
                    sample = _logical_session_soc_provenance(hass, config_entry, profile) if profile else {}
                    await manager._end_session_unlocked(
                        vid, pending["params"].get("stop_reason", "manual" if pending["params"].get("manual_stop") else "stopped"),
                        sample.get("start_soc"), sample.get("start_soc_entity"),
                        sample.get("start_soc_time"), sample.get("start_soc_source"),
                        fresh_idle=True,
                    )
    except Exception:
        _LOGGER.exception("Could not finalize EV charging history for %s", vid)
    if not current():
        return False
    from .shared_stop_storage import settle_pending_stop
    record = pending.get("record")
    store = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("automation_store")
    if record is not None:
        try:
            await settle_pending_stop(store, vid, expected_generation=record["generation"],
                                      expected_revision=record["revision"], entry_id=config_entry.entry_id)
        except Exception:
            _LOGGER.exception("Could not delete pending EV stop for %s; retaining fence", vid)
            _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            return False
    elif not pending.get("volatile_record") or pending["volatile_record"].get("headroom_abort_id"):
        return False
    if not current():
        _LOGGER.error("EV stop identity changed during durable deletion for %s", vid)
        if record is not None:
            await _restore_deleted_shared_stop(store, vid, pending, record)
        return False
    alert_record = record or pending["volatile_record"]
    from ..action_events import update_unverified_stop_alert
    update_unverified_stop_alert(
        hass, config_entry, vid, now=datetime.now(dt_timezone.utc),
        first_stop_at=pending["requested_at"], episode_id=alert_record["generation"],
        status="verified", observation={"episode_id": alert_record["generation"],
        "observed_at": observation.observed_at, "charging": observation.charging},
        episode_state={"entry_id": config_entry.entry_id, "loadpoint_id": vid,
                       "episode_id": alert_record["generation"], "first_stop_at": alert_record["first_attempt_at"],
                       "warned": alert_record["alerted"], "cleared": False})
    if (warning_episode is not None and warning_command is not None
            and commands.get(vid) is warning_command
            and alerts.get(vid) is warning_episode
            and not warning_episode.get("rearmed")):
        from ..action_events import observe_ev_stop
        observe_ev_stop(hass, config_entry, vid, warning_command,
                        observation.observed_at, charging=False)
    if pending["params"].get("_shared_runtime_pause"):
        state["current_amps"] = 0
        state["target_amps"] = 0
        state["charging_started"] = False
        state["_shared_confirmed_pause"] = (observation.observed_at, pending["lease"], state.get("session_id"))
        state.pop("_zero_export_active_retest", None)
        waiting = state.pop("_shared_start_waiting", None)
        if waiting is not None:
            receipts = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_start_receipts", {})
            if id(receipts.get(vid)) == waiting:
                receipts.pop(vid)
        # A stopped startup trial is not a pending verification of any future
        # charge. A later positive request must qualify under current policy.
        state.pop("_evac_smart_boost_start", None)
        state.pop("stop_outcome", None)
        state.pop("_battery_floor_stop_retry_at", None)
        if physical_params.get("charger_type") == "generic" and state.get("external_generic_session"):
            state.pop("external_generic_session", None)
            state.pop("last_stop_command_at", None)
            state["external_start_detection_armed"] = True
            state["reason"] = "Generic Charger stop confirmed by fresh power readback"
        pending["settled_observation"] = observation
        state.pop("pending_stop", None)
        hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).pop(vid, None)
        return True
    release_ev_ownership(hass, config_entry, vid, command="stop", success=True,
                         reason=pending["params"].get("stop_reason", "stopped"))
    snapshot = pending.get("executor_stop_snapshot")
    if snapshot:
        try:
            snapshot["complete"](config_entry, snapshot)
        except Exception:
            _LOGGER.exception("Could not reconcile executor after confirmed shared stop")
    # The replacement diagnostic command is not a new stop dispatch. Prevent
    # ordinary reconciliation from confirming it using a weaker observation.
    commands[vid]["settled_at"] = observation.observed_at.isoformat()
    pending["settled_observation"] = observation
    hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).get("_shared_stop_fences", {}).pop(vid, None)
    del vehicles[vid]
    if not vehicles:
        _dynamic_ev_state.pop(config_entry.entry_id, None)
        hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {}).pop("dynamic_ev_state", None)
    return True


_dynamic_stop_lock_owner: ContextVar[Any] = ContextVar("dynamic_stop_lock_owner", default=None)


async def _stop_dynamic_under_transition_lock(hass, config_entry, params):
    """Call the ordinary seam when this task already owns the start lock."""
    token = _dynamic_stop_lock_owner.set(asyncio.current_task())
    try:
        return await _action_stop_ev_charging_dynamic(hass, config_entry, params)
    finally:
        _dynamic_stop_lock_owner.reset(token)


@_observe_command('stop')
async def _action_stop_ev_charging_dynamic(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    params: Dict[str, Any],
) -> bool:
    """Serialize stop/reconciliation with dynamic starts and replacements."""
    observer = None
    try:
        observer = hass.data.get('power_sync', {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            observer.emit('ev', {'event': 'dynamic_stop_requested', 'trace_id': _current_decision_trace(),
                                 'stop_charging': bool(params.get('stop_charging', True)),
                                 'runtime_pause': bool(params.get('_shared_runtime_pause')),
                                 'owner_mode': params.get('owner_mode'),
                                 **_opportunity_diagnostic_link(hass, config_entry)})
    except Exception:
        observer = None
    result = None
    failed = False
    try:
        if _dynamic_stop_lock_owner.get() is asyncio.current_task():
            result = await _action_stop_ev_charging_dynamic_locked(hass, config_entry, params)
        else:
            from .shared_loadpoint import binding_for_entry
            if binding_for_entry(config_entry) is None:
                result = await _action_stop_ev_charging_dynamic_locked(hass, config_entry, params)
            else:
                async with _start_dynamic_lock:
                    result = await _action_stop_ev_charging_dynamic_locked(hass, config_entry, params)
        return result
    except BaseException:
        failed = True
        raise
    finally:
        try:
            if observer is not None:
                observer.emit('ev', {'event': 'dynamic_stop_result', 'trace_id': _current_decision_trace(),
                                     'outcome': 'exception' if failed else 'returned_true' if result is True else 'not_confirmed',
                                     'runtime_pause': bool(params.get('_shared_runtime_pause')),
                                     'owner_mode': params.get('owner_mode'),
                                     **_opportunity_diagnostic_link(hass, config_entry)})
        except Exception:
            pass


@_shared_physical_io
async def _action_stop_ev_charging_dynamic_locked(
    hass: HomeAssistant, config_entry: ConfigEntry, params: Dict[str, Any]
) -> bool:
    """
    Stop dynamic EV charging and cancel the adjustment timer.

    Parameters:
        vehicle_id: Specific vehicle to stop (default: stop all)
        stop_charging: If True (default), also stop the EV charging. If False, just stop adjustments.
    """
    from ..const import DOMAIN

    entry_id = config_entry.entry_id
    stop_charging = params.get("stop_charging", True)
    vehicle_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if params.get("charger_type") in ("generic", "sigenergy"):
        from .shared_loadpoint import binding_for_entry, resolve_shared_loadpoint_command

        if binding_for_entry(config_entry) is not None:
            requested_profile_id = params.get("active_logical_vehicle_id") or params.get(
                "logical_vehicle_id"
            ) or vehicle_id
            resolved_params = resolve_shared_loadpoint_command(
                hass,
                config_entry,
                requested_profile_id,
                params,
            )
            if resolved_params is None:
                _LOGGER.info(
                    "Dynamic EV stop blocked: shared loadpoint profile is not selected"
                )
                return False
            params = resolved_params
            vehicle_id = params["vehicle_id"]
    if vehicle_id:
        canonical_vehicle_id = _canonical_dynamic_tesla_vehicle_id(
            hass,
            config_entry,
            vehicle_id,
        )
        if canonical_vehicle_id and canonical_vehicle_id != vehicle_id:
            params = {
                **params,
                "vehicle_id": canonical_vehicle_id,
                "vehicle_vin": canonical_vehicle_id,
            }
            vehicle_id = canonical_vehicle_id

    coordinated_stop = params.get("_coordinated_stop_command")
    if coordinated_stop is not None:
        from .ev_charging_planner import _can_stop_loadpoint_for_mode

        # Recheck against the resolved loadpoint after the physical lock and
        # before touching the current runtime, timers or durable stop fence.
        stop_untracked = bool(params.get("stop_untracked"))
        if not _can_stop_loadpoint_for_mode(
            hass, config_entry, vehicle_id,
            expected_owner_mode=params["owner_mode"], command=coordinated_stop,
            allow_unowned=stop_untracked, allow_no_owner=not stop_untracked,
        ):
            return False
        params = {key: value for key, value in params.items() if key != "_coordinated_stop_command"}

    if params.get("stop_untracked") and params.get("charger_type") in ("generic", "sigenergy"):
        from .ev_ownership import ev_boost_dispatch_in_flight, get_active_ev_owner_mode

        # A queued stop may enter the physical lock after a Boost acquired its
        # lease. Recheck before cancelling a pending start or touching hardware.
        if (ev_boost_dispatch_in_flight(hass, config_entry, vehicle_id)
                or get_active_ev_owner_mode(hass, config_entry, vehicle_id) == "boost"):
            return False

    if params.get("_expected_state") is None:
        pending_starts = hass.data.get(DOMAIN, {}).get(entry_id, {}).get(
            "_pending_generic_ev_starts", {}
        )
        for pending_id, pending in pending_starts.items():
            if not vehicle_id or vehicle_id == DEFAULT_VEHICLE_ID or pending_id == vehicle_id:
                pending["cancelled"] = True

    vehicles = _dynamic_ev_state.get(entry_id, {})

    if vehicle_id:
        # Stop specific vehicle — also match _default ↔ VIN overlap
        if vehicle_id in vehicles:
            vehicle_ids_to_stop = [vehicle_id]
        elif vehicle_id != DEFAULT_VEHICLE_ID and DEFAULT_VEHICLE_ID in vehicles:
            vehicle_ids_to_stop = [DEFAULT_VEHICLE_ID]
        elif vehicle_id == DEFAULT_VEHICLE_ID:
            vehicle_ids_to_stop = list(vehicles.keys())  # Stop all (single vehicle)
        else:
            # Caller asked to stop a specific vehicle that isn't tracked in
            # dynamic state. Treat that as a cleanup no-op unless the caller
            # explicitly owns the session and asks to stop an untracked vehicle.
            if params.get("stop_untracked"):
                vehicle_ids_to_stop = [vehicle_id]
            else:
                _LOGGER.debug(
                    "Dynamic EV: no tracked session for %s; skipping downstream stop",
                    vehicle_id,
                )
                vehicle_ids_to_stop = []
    else:
        # Stop all vehicles for this entry
        vehicle_ids_to_stop = list(vehicles.keys())

    expected_state = params.get("_expected_state")
    if expected_state is not None:
        vehicle_ids_to_stop = [
            candidate_id
            for candidate_id in vehicle_ids_to_stop
            if vehicles.get(candidate_id) is expected_state
        ]
    if (expected_pause_lease := params.get("_expected_pause_lease")) is not None:
        from .ev_ownership import get_ev_ownership, owner_family

        if len(vehicle_ids_to_stop) != 1 or expected_state is None or expected_state.get("pending_stop"):
            return False
        vid = vehicle_ids_to_stop[0]
        lease_id, lease = get_ev_ownership(hass, config_entry, vid)
        if (lease_id != vid or lease is None or lease is not expected_pause_lease or lease.get("owner") != "powersync"
                or lease.get("session_id") != expected_state.get("session_id")
                or lease.get("active_profile_id") != params.get("active_logical_vehicle_id")
                or owner_family(lease.get("owner_mode")) != owner_family(params.get("owner_mode"))):
            return False
    if (yield_hold := params.get("_expected_smart_yield_hold")) is not None:
        if (len(vehicle_ids_to_stop) != 1 or expected_state is None
                or expected_state.get("_smart_yield_solar_hold") is not yield_hold
                or expected_state.get("params") is not yield_hold["params"]
                or expected_state.get("session_id") != yield_hold["session"]
                or _shared_smart_intent(hass, config_entry, vehicle_ids_to_stop[0], params) is True):
            return False
    if (start_receipt := params.get("_expected_shared_start_receipt")) is not None:
        from .shared_start_receipt import expired_start_for_stop

        data = hass.data.get(DOMAIN, {}).get(entry_id, {})
        if (len(vehicle_ids_to_stop) != 1 or expected_state is not start_receipt["runtime"]
                or expired_start_for_stop(hass, config_entry, data, vehicle_ids_to_stop[0],
                                          start_receipt["profile"], datetime.now(dt_timezone.utc)) is not start_receipt):
            return False
    if "_expected_solar_stop_lease" in params:
        from .ev_ownership import get_ev_ownership
        from .shared_loadpoint import resolve_active_shared_profile

        if len(vehicle_ids_to_stop) != 1:
            return False
        vid = vehicle_ids_to_stop[0]
        _, lease = get_ev_ownership(hass, config_entry, vid)
        if (lease is not params["_expected_solar_stop_lease"]
                or vehicles[vid].get("external_manual_override")
                or (lease and (lease.get("owner") != "powersync" or lease.get("owner_mode") != "solar_surplus"))
                or (params.get("shared_loadpoint_binding") and (
                    not lease or lease.get("active_profile_id") != params.get("active_logical_vehicle_id")
                    or resolve_active_shared_profile(hass, config_entry) != lease.get("active_profile_id")
                ))):
            return False

    if params.get("_confirm_price_evac_unplug"):
        from .ev_ownership import get_ev_ownership, owner_family
        from .ev_charging_planner import _is_disconnected_sigenergy_evac
        from .shared_loadpoint import resolve_active_shared_profile
        if len(vehicle_ids_to_stop) != 1:
            return False
        vid = vehicle_ids_to_stop[0]
        current = vehicles.get(vid)
        if not current or current.get("pending_stop") or not current.get("active"):
            return False
        current_params = current.get("params", {})
        lease_id, lease = get_ev_ownership(hass, config_entry, vid)
        profile = current.get("active_profile_id") or current_params.get("active_logical_vehicle_id")
        if current_params.get("shared_loadpoint_binding") and (
            lease_id != vid or lease is None or lease.get("active_profile_id") != profile
            or resolve_active_shared_profile(hass, config_entry) != profile
        ):
            return False
        if current_params.get("charger_type") != "sigenergy" or owner_family(current_params.get("owner_mode")) != "price_level":
            return False
        charger_config = _sigenergy_charger_config(config_entry, current_params)
        if not charger_config.get("host"):
            return False
        controller = _new_sigenergy_charger(charger_config)
        read_started = datetime.now(dt_timezone.utc)
        try:
            observed = await controller.read_state()
        except Exception:
            return False
        finally:
            await controller.disconnect()
        if (not is_current_ev_power_observation(read_started)
                or not _is_disconnected_sigenergy_evac(observed)
                or vehicles.get(vid) is not current or current.get("pending_stop")
                or (current_params.get("shared_loadpoint_binding") and (
                    get_ev_ownership(hass, config_entry, vid)[1] is not lease
                    or resolve_active_shared_profile(hass, config_entry) != profile))):
            return False

    pending_shared_stop = False
    remaining_vehicle_ids = []
    for vid in vehicle_ids_to_stop:
        state = vehicles.get(vid)
        state_params = state.get("params", {}) if state else {}
        if state and state.get("pending_stop"):
            pending = state["pending_stop"]
            if stop_charging and pending["params"].get("_shared_runtime_pause") and not params.get("_shared_runtime_pause"):
                from .ev_ownership import owner_family
                from .ev_ownership import get_ev_ownership
                lease_id, lease = get_ev_ownership(hass, config_entry, vid)
                requested_profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
                requested_mode = params.get("owner_mode") or params.get("dynamic_mode")
                if (lease_id != vid or lease is not pending.get("lease")
                        or not requested_mode or owner_family(requested_mode) != owner_family(lease.get("owner_mode"))
                        or requested_profile != lease.get("active_profile_id")):
                    pending_shared_stop = True
                    continue
                pending["params"]["_shared_runtime_pause"] = False
                pending["params"]["stop_reason"] = params.get("stop_reason", "stopped")
                pending["executor_stop_snapshot"] = state.get("executor_stop_snapshot")
                state["active"] = False
                for timer_key in ("cancel_timer", "quick_stop_timer"):
                    cancel = state.get(timer_key)
                    if cancel:
                        cancel()
                        state[timer_key] = None
            if not stop_charging or not await _settle_pending_shared_stop(
                hass, config_entry, vid, state, vehicles
            ):
                report = params.get("_stop_episode_report")
                if isinstance(report, dict):
                    report["pending"] = pending
                pending_shared_stop = True
            continue
        if not (
            stop_charging
            and state
            and state_params.get("shared_loadpoint_binding")
            and state_params.get("charger_type") in ("generic", "sigenergy")
        ):
            remaining_vehicle_ids.append(vid)
            continue

        # Fence before awaiting the physical command, retaining the exact
        # runtime, lease and session until a later observation reconciles it.
        from .ev_ownership import get_ev_ownership, get_ev_last_commands
        lease_id, lease = get_ev_ownership(hass, config_entry, vid)
        if lease_id != vid or lease is None:
            pending_shared_stop = True
            continue
        options = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
        physical_params = dict(state_params)
        if physical_params.get("charger_type") == "generic":
            physical_params["charger_power_entity"] = options.get("generic_charger_power_entity")
        from .shared_loadpoint import resolve_active_shared_profile
        direct_request = _direct_shared_stop_owner.get()
        # Invalidate all callbacks that began before this stop, including those
        # that wake only after a fast settlement removed pending_stop.
        state["_shared_pause_generation"] = state.get("_shared_pause_generation", 0) + 1
        state.pop("_pending_generic_current_write", None)
        state.pop("_pending_native_limit_check", None)
        state.pop('_optimized_recovery_hold', None)
        state["pending_stop"] = {
            "diagnostic_trace_id": _current_decision_trace(),
            "diagnostic_opportunity_link": dict(_opportunity_diagnostic_link(hass, config_entry)),
            "requested_at": datetime.now(dt_timezone.utc),
            "runtime": state,
            "vehicles": vehicles,
            "params": dict(params),
            "status": "pending",
            "lease": lease,
            "lease_identity": {key: lease.get(key) for key in (
                "owner", "owner_mode", "session_id", "active_profile_id", "started_at", "resolver_stop_lease_token"
            )},
            "session_id": state.get("session_id"),
            "warning_command": get_ev_last_commands(hass, config_entry).get(vid),
            "warning_episode": hass.data.get(DOMAIN, {}).get(entry_id, {}).get("ev_stop_alerts", {}).get(vid),
            "binding_snapshot": _shared_stop_binding_snapshot(config_entry),
            "selected_profile": resolve_active_shared_profile(hass, config_entry),
            "direct_request": (dict(direct_request[3]) if direct_request
                               and direct_request[0] is asyncio.current_task()
                               and direct_request[1] is state else None),
            "physical_params": physical_params,
            "evac_config": (_sigenergy_charger_config(config_entry, physical_params)
                            if physical_params.get("charger_type") == "sigenergy" else None),
        }
        hass.data.setdefault(DOMAIN, {}).setdefault(entry_id, {}).setdefault("_shared_stop_fences", {})[vid] = state["pending_stop"]
        if not params.get("_shared_runtime_pause"):
            state["active"] = False
            for timer_key in ("cancel_timer", "quick_stop_timer"):
                cancel = state.get(timer_key)
                if cancel:
                    cancel()
                    state[timer_key] = None
        pending_shared_stop = True
        from uuid import uuid4
        from .shared_stop_storage import (
            PARAMETER_NAMES, MalformedPendingStop, PendingStopConflict, upsert_pending_stop,
        )
        pending = state["pending_stop"]
        if not params.get("_shared_runtime_pause"):
            pending["executor_stop_snapshot"] = state.get("executor_stop_snapshot")
            if pending["executor_stop_snapshot"] is None and state.get("direct_stop_only"):
                # Only an already-loaded planner can own an in-memory executor.
                # Do not make a physical stop depend on importing the planner.
                import sys
                planner = sys.modules.get(f"{__package__}.ev_charging_planner")
                capture = getattr(planner, "_capture_shared_executor_stop", None)
                if capture:
                    try:
                        pending["executor_stop_snapshot"] = capture(config_entry, lease)
                    except Exception:
                        _LOGGER.exception("Could not capture executor for shared stop")
        report = params.get("_stop_episode_report")
        if isinstance(report, dict):
            report["pending"] = pending
        session_id = state.get("session_id")
        durable_session = str(session_id) if session_id is not None else f"runtime-{uuid4()}"
        profile = state.get("active_profile_id") or state_params.get("active_logical_vehicle_id")
        owner = lease.get("owner_mode") or state_params.get("owner_mode") or state_params.get("dynamic_mode")
        now = pending["requested_at"].isoformat()
        durable_params = {key: physical_params[key] for key in PARAMETER_NAMES if key in physical_params}
        if pending["evac_config"]:
            config = pending["evac_config"]
            for key, config_key in (("sigenergy_charger_host", "host"),
                                    ("sigenergy_charger_port", "port"),
                                    ("sigenergy_charger_slave_id", "slave_id"),
                                    ("sigenergy_charger_type", "charger_type")):
                if config_key in config:
                    durable_params[key] = config[config_key]
        record = {"generation": str(uuid4()), "binding_id": vid, "profile_id": profile,
                  "owner_mode": owner, "session_id": durable_session,
                  "first_attempt_at": now, "last_attempt_at": now, "attempt_count": 1,
                  "last_status": "pending", "parameters": durable_params, "alerted": False,
                  "binding_snapshot": _shared_stop_binding_snapshot(config_entry), "dispatch_at": None}
        abort_id = params.get("_headroom_abort_id")
        if not abort_id and lease.get("owner") == "powersync":
            headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
            bind_abort = getattr(headroom, "abort_id_for_session_stop", None)
            if callable(bind_abort):
                abort_id = bind_abort(vid, state)
        if abort_id:
            record["headroom_abort_id"] = abort_id
        pending["generation"] = record["generation"]
        if lease.get("owner") == "external":
            direct_request = _direct_shared_stop_owner.get()
            request_params = (direct_request[3] if direct_request
                              and direct_request[0] is asyncio.current_task()
                              and direct_request[1] is state else state_params)
            record.update(owner_kind="external",
                          observed_session_token=request_params.get("_observed_session_token"),
                          resolver_stop_lease_token=lease.get("resolver_stop_lease_token"))
        pending["volatile_record"] = dict(record)
        store = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("automation_store")
        try:
            record = await upsert_pending_stop(store, vid, record,
                                               expected_generation=None, expected_revision=None)
            pending["record"] = record
        except (MalformedPendingStop, PendingStopConflict):
            pending["status"] = "storage_conflict"
            _LOGGER.exception("Conflicting pending EV stop for %s; retaining fence", vid)
            _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            continue
        except Exception:
            pending["record"] = None
            _LOGGER.exception("Could not persist pending EV stop for %s; attempting stop with in-memory fence", vid)
            _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            record = None
        current_id, current_lease = get_ev_ownership(hass, config_entry, vid)
        if (vehicles.get(vid) is not state or state.get("pending_stop") is not pending
                or state.get("session_id") != session_id or current_id != vid
                or current_lease is not lease
                or any(lease.get(k) != v for k, v in pending["lease_identity"].items())):
            pending["status"] = "identity_changed"
            _LOGGER.error("EV stop identity changed before dispatch for %s", vid)
            continue
        direct_owner = _direct_shared_stop_owner.get()
        direct_token = None
        if direct_owner and direct_owner[0] is asyncio.current_task() and direct_owner[1] is state:
            direct_token = _direct_shared_stop_owner.set((direct_owner[0], state, pending, direct_owner[3]))
        token = _shared_stop_dispatch.set(pending)
        try:
            if state.get("direct_stop_only"):
                if state_params.get("charger_type") == "generic":
                    switch = (state_params.get("charger_switch_entity") or "").strip()
                    domain = _generic_charger_switch_domain(switch)
                    amps_entity = (state_params.get("charger_amps_entity") or "").strip()
                    if not _shared_generic_stop_authorized(hass, config_entry, vid, state_params):
                        success = False
                    elif ((switch and (not domain or not hass.states.get(switch)))
                          or (not switch and not amps_entity)):
                        success = _GENERIC_VALIDATION_REJECTED
                    elif domain:
                        _mark_shared_stop_dispatch()
                        await hass.services.async_call(domain, "turn_off", {"entity_id": switch}, blocking=True)
                        success = True
                    else:
                        success = await _set_generic_charger_amps_entity(hass, amps_entity, 0)
                else:
                    success = await _stop_sigenergy_charger(hass, config_entry, state_params)
            else:
                success = await _set_vehicle_amps(hass, config_entry, vid, 0, state_params)
        except asyncio.CancelledError:
            pending["status"] = "unconfirmed"
            try:
                if record is not None:
                    pending["record"] = await upsert_pending_stop(
                        store, vid, {**record, "last_status": "unknown", "dispatch_at": pending["dispatch_at"].isoformat() if pending.get("dispatch_at") else None},
                        expected_generation=record["generation"], expected_revision=record["revision"])
            except BaseException:
                pending["record"] = None
                _LOGGER.exception("Could not persist cancelled EV stop outcome for %s", vid)
                _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
            raise
        except Exception:
            _LOGGER.exception("Dynamic EV stop command failed for %s", vid)
            success = False
        finally:
            _shared_stop_dispatch.reset(token)
            if direct_token is not None:
                _direct_shared_stop_owner.reset(direct_token)
            # The transport marked the actual dispatch boundary, even if the
            # handler later raised. Do not infer dispatch from its return.
            try:
                link = pending.get('diagnostic_opportunity_link')
                if link and pending.get('dispatch_at') is not None:
                    observer = hass.data[DOMAIN][entry_id].get('decision_diagnostics')
                    if observer is not None:
                        observer.emit('ev', {'event': 'shared_stop_dispatched',
                            'trace_id': pending.get('diagnostic_trace_id'),
                            'stop_dispatched_at': pending['dispatch_at'].isoformat(),
                            'charger_type': state_params.get('charger_type'),
                            'owner_mode': state_params.get('owner_mode'), **link})
            except Exception:
                pass
        status = ("validation_rejected_before_dispatch" if success is _GENERIC_VALIDATION_REJECTED
                  else "connect_rejected_before_dispatch" if success is _EVAC_CONNECT_REJECTED
                  else "unconfirmed" if success else "unknown")
        pending["status"] = "failed" if success is _GENERIC_VALIDATION_REJECTED or not success else "unconfirmed"
        pending["volatile_record"].update(last_status=status,
            dispatch_at=pending["dispatch_at"].isoformat() if pending.get("dispatch_at") else None)
        if record is not None:
            try:
                record = await upsert_pending_stop(
                    store, vid, {**record, "last_status": status, "dispatch_at": pending["dispatch_at"].isoformat() if pending.get("dispatch_at") else None},
                    expected_generation=record["generation"], expected_revision=record["revision"])
                pending["record"] = record
            except Exception:
                _LOGGER.exception("Could not persist EV stop outcome for %s; retaining fence", vid)
                pending["record"] = None
                _warn_shared_stop_storage_failure(hass, config_entry, vid, pending)
        physical_stop_report = params.get("_physical_stop_report")
        if isinstance(physical_stop_report, dict) and pending.get("dispatch_at"):
            physical_stop_report.setdefault("physical_stop_vehicle_ids", set()).add(vid)

    vehicle_ids_to_stop = remaining_vehicle_ids
    if pending_shared_stop and not vehicle_ids_to_stop:
        return False

    # Collect per-vehicle params before deleting state (needed for stop)
    vehicle_params: Dict[str, dict] = {}
    released_vehicle_ids: set[str] = set()
    passive_vehicle_ids: set[str] = set()
    replaced_vehicle_ids: set[str] = set()
    notify_after_physical_stop: Dict[str, dict] = {}

    from .ev_ownership import owner_family

    for vid in vehicle_ids_to_stop:
        state = vehicles.get(vid)
        if state:
            vehicle_params[vid] = state.get("params", {})
        elif params.get("stop_untracked") and vid == vehicle_id:
            vehicle_params[vid] = params

        state_params = vehicle_params.get(vid, {})
        state_owner = state_params.get("owner_mode") or state_params.get("dynamic_mode")
        if (
            stop_charging
            and state_owner
            and (state or params.get("stop_untracked"))
            and owner_family(state_owner) != "manual"
        ):
            away_location = await _tesla_vehicle_away_location(
                hass,
                config_entry,
                vid,
                state_params,
            )
            if away_location:
                passive_vehicle_ids.add(vid)
                _LOGGER.info(
                    "Dynamic EV leaving %s outside automation scope while away (%s); "
                    "releasing the PowerSync session without a charger command",
                    vid,
                    away_location,
                )

        if params.get("_confirm_price_evac_unplug") and (
            vehicles.get(vid) is not state
            or (state_params.get("shared_loadpoint_binding") and (
                get_ev_ownership(hass, config_entry, vid)[1] is not lease
                or resolve_active_shared_profile(hass, config_entry) != profile))
        ):
            return False
        if state is not None and vehicles.get(vid) is not state:
            replaced_vehicle_ids.add(vid)
            continue

        if state:

            # Cancel the timer
            cancel_timer = state.get("cancel_timer")
            if cancel_timer:
                cancel_timer()
                _LOGGER.debug(f"Dynamic EV: Cancelled periodic timer for {vid}")
            quick_stop_timer = state.get("quick_stop_timer")
            if quick_stop_timer:
                quick_stop_timer()
                _LOGGER.debug(f"Dynamic EV: Cancelled quick-stop timer for {vid}")

            # End charging session tracking
            try:
                from .ev_charging_session import get_session_manager
                session_manager = get_session_manager()
                if session_manager and state.get("session_id"):
                    # Shared sessions use only the same logical profile's
                    # live SoC; unavailable is faithfully persisted as null.
                    session_kwargs = {}
                    logical_vehicle_id = state.get("active_profile_id") or state_params.get(
                        "active_logical_vehicle_id"
                    )
                    if state_params.get("shared_loadpoint_binding") and logical_vehicle_id:
                        sample = _logical_session_soc_provenance(
                            hass, config_entry, logical_vehicle_id
                        )
                        end_soc = sample.get("start_soc")
                        session_kwargs = {
                            "end_soc_entity": sample.get("start_soc_entity"),
                            "end_soc_time": sample.get("start_soc_time"),
                            "end_soc_source": sample.get("start_soc_source"),
                        }
                    else:
                        end_soc = await _ev_session_soc(hass, config_entry, vid, state_params)

                    await session_manager.end_session(
                        vehicle_id=vid,
                        reason="manual" if params.get("manual_stop") else "stopped",
                        end_soc=end_soc,
                        expected_session_id=state["session_id"],
                        **session_kwargs,
                    )
                    _LOGGER.debug(f"Dynamic EV: Ended charging session for {vid}")
            except Exception as e:
                _LOGGER.warning(f"Dynamic EV: Failed to end session for {vid}: {e}")

            # A dynamic session is controller state, not physical stop
            # confirmation. Delay the user-facing stopped notification until
            # the downstream charger command has returned success.
            notify_after_physical_stop[vid] = state.get("params", {})

            if vehicles.get(vid) is not state:
                replaced_vehicle_ids.add(vid)
                _LOGGER.debug(
                    "Dynamic EV: Session for %s was replaced during teardown; "
                    "leaving the replacement untouched",
                    vid,
                )
                continue

            state["active"] = False
            from .ev_ownership import release_ev_ownership
            release_ev_ownership(
                hass,
                config_entry,
                vid,
                reason=params.get("stop_reason", "manual" if params.get("manual_stop") else "stopped"),
                command=(
                    "stop"
                    if stop_charging and vid not in passive_vehicle_ids
                    else "release"
                ),
                # The physical stop is attempted below.  Preserve that this
                # pre-command teardown is not a vehicle confirmation.
                success=not (stop_charging and vid not in passive_vehicle_ids),
            )
            released_vehicle_ids.add(vid)
            del vehicles[vid]
            if params.get("_confirm_price_evac_unplug"):
                from .ev_charging_planner import get_price_level_executor
                executor = get_price_level_executor()
                if executor and executor.hass is hass and executor.config_entry is config_entry:
                    executor.reconcile_evac_unplug(state.get("active_profile_id") or vid)
            _LOGGER.info(f"⚡ Dynamic EV charging stopped for {vid}")

    # Clean up entry if no vehicles remain
    if not vehicles and entry_id in _dynamic_ev_state:
        del _dynamic_ev_state[entry_id]

    # Update hass.data
    if DOMAIN in hass.data and entry_id in hass.data[DOMAIN]:
        if _dynamic_ev_state.get(entry_id):
            hass.data[DOMAIN][entry_id]["dynamic_ev_state"] = _dynamic_ev_state[entry_id]
        else:
            hass.data[DOMAIN][entry_id].pop("dynamic_ev_state", None)

    # Stop EV charging if requested
    headroom = hass.data.get(DOMAIN, {}).get(entry_id, {}).get("solar_ev_headroom")
    if headroom is not None and headroom.lease:
        if headroom.lease["candidate"][0] in vehicle_ids_to_stop:
            await headroom.close()
    if stop_charging and vehicle_ids_to_stop:
        physical_stop_failed = False
        for vid_to_stop in vehicle_ids_to_stop:
            if vid_to_stop in replaced_vehicle_ids:
                continue
            if vid_to_stop in passive_vehicle_ids:
                if params.get("stop_untracked") and vid_to_stop not in released_vehicle_ids:
                    from .ev_ownership import release_ev_ownership

                    release_ev_ownership(
                        hass,
                        config_entry,
                        vid_to_stop,
                        reason=params.get("stop_reason", "vehicle away"),
                        command="release",
                    )
                    released_vehicle_ids.add(vid_to_stop)
                continue
            v_params = vehicle_params.get(vid_to_stop, {})
            charger_type = v_params.get("charger_type", "tesla")
            if charger_type in ("generic", "ocpp", "zaptec", "sigenergy"):
                # Use _set_vehicle_amps which handles all charger types
                stop_success = await _set_vehicle_amps(hass, config_entry, vid_to_stop, 0, v_params)
            else:
                stop_params = {**v_params, **params}
                stop_params["vehicle_vin"] = vid_to_stop
                stop_success = await _action_stop_ev_charging(hass, config_entry, stop_params)
            # Report the commanded stop to the caller whether or not the
            # charger accepted it: either way the commanded state is off, so
            # telemetry captured immediately afterwards is not evidence of
            # charging.
            physical_stop_report = params.get("_physical_stop_report")
            if isinstance(physical_stop_report, dict):
                physical_stop_report.setdefault(
                    "physical_stop_vehicle_ids",
                    set(),
                ).add(vid_to_stop)
            if not stop_success:
                physical_stop_failed = True
                _LOGGER.warning(
                    "Dynamic EV charging stop for %s was not confirmed; "
                    "no stopped notification was sent",
                    vid_to_stop,
                )
            elif (
                notify_after_physical_stop.get(vid_to_stop, {}).get(
                    "notify_on_complete", True
                )
            ):
                try:
                    # Look up vehicle name from VIN, fallback to param or truncated VIN
                    vehicle_name = notify_after_physical_stop[vid_to_stop].get(
                        "vehicle_name"
                    )
                    if not vehicle_name and vid_to_stop:
                        vehicle_name = _get_vehicle_name_from_vin(hass, vid_to_stop)
                    if not vehicle_name:
                        vehicle_name = (
                            vid_to_stop[:8]
                            if len(vid_to_stop) > 8
                            else vid_to_stop
                        )
                    reason = params.get("stop_reason", "stopped")
                    await _send_expo_push(
                        hass,
                        "EV Charging",
                        f"{vehicle_name} {reason}",
                        notification_type="ev_charge_stopped",
                    )
                except Exception as e:
                    _LOGGER.debug(f"Could not send stop notification: {e}")
            from .ev_ownership import record_ev_command
            record_ev_command(
                hass,
                config_entry,
                vid_to_stop,
                command="stop",
                success=bool(stop_success),
                reason=params.get("stop_reason", "stopped"),
            )
            if params.get("stop_untracked") and vid_to_stop not in released_vehicle_ids:
                from .ev_ownership import release_ev_ownership
                release_ev_ownership(
                    hass,
                    config_entry,
                    vid_to_stop,
                    reason=params.get("stop_reason", "stopped"),
                    command="stop",
                    success=stop_success,
                )
        return not physical_stop_failed and not pending_shared_stop

    return not pending_shared_stop
