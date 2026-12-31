"""
EV Charging Planner - Smart scheduling with forecasting.

Plans optimal charging windows based on:
- Solar forecast (Solcast integration)
- Electricity prices (Amber/Flow Power)
- Vehicle departure times
- Current SoC and target SoC
- Historical load patterns
"""

import logging
import math
import statistics
import time
from contextvars import ContextVar
from bisect import bisect_left, bisect_right
from calendar import day_name
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, time as dt_time, timezone
from typing import Optional, List, Dict, Any, Tuple, Iterator, Mapping, Sequence, Callable
from enum import Enum

import aiohttp
import re

from homeassistant.util import dt as dt_util

from ..sensitive_logging import obfuscate_log_arg, obfuscate_vin_tokens
from ..registry_compat import iter_device_entries
from ..ev_load import is_current_ev_power_observation
from .live_status import known_home_battery_soc
from .stale_data import continuation_minutes
from ..ev_mode_settings import charging_mode_settings, finite_price_cents
from ..const import (
    CONF_SOLAR_FORECAST_PROVIDER,
    CONF_SOLCAST_ESTIMATE_TYPE,
    DEFAULT_SOLAR_FORECAST_PROVIDER,
    DEFAULT_SOLCAST_ESTIMATE_TYPE,
    DOMAIN,
    SOLAR_FORECAST_PROVIDER_OPEN_METEO,
    SOLAR_FORECAST_PROVIDERS,
    TESLA_INTEGRATIONS,
)
from ..optimization.load_estimator import SolcastForecaster as SharedSolarForecaster
from ..optimization.price_level_projection import (
    PriceLevelPolicyDecision,
    PriceLevelVehicleSnapshot,
    classify_price_level_policy,
    manual_force_block_reason,
)
from ..solar_surplus_config import (
    DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
    forecast_ev_surplus_kw,
    get_solar_surplus_max_export_price_cents,
    get_stored_solar_surplus_config,
    get_solar_surplus_min_battery_soc,
    normalize_solar_surplus_config,
    solar_surplus_price_allows_charging,
)
from ..tesla_ble_mapping import (
    canonical_tesla_vehicle_id,
    coalesce_paired_vehicle_configs,
    configured_ble_prefixes,
    resolve_ble_prefixes,
    vehicle_ble_prefix,
)
from ..tesla_ble import (
    get_tesla_ble_battery_state,
    get_tesla_ble_charge_power_state,
    get_tesla_ble_charging_state,
    get_tesla_ble_plug_state,
)
from .ev_start_refusals import EV_DECISION_LOGGER
from .ev_vehicle_capacity import (
    CAPACITY_SOURCE_CHARGER_FALLBACK,
    CAPACITY_SOURCE_DEFAULT_ESTIMATE,
    ResolvedEVBatteryCapacity,
    resolve_ev_battery_capacity,
    validate_ev_battery_capacity,
    vehicle_ids_match,
)
from .external_session_reconciler import reconcile_shared_external_session
from .shared_schedule_presentation import logical_schedule_snapshot


class SensitiveDataFilter(logging.Filter):
    """Logging filter that obfuscates VINs in EV planner logs."""

    @staticmethod
    def _obfuscate(value: str, show_chars: int = 4) -> str:
        if len(value) <= show_chars * 2:
            return "*" * len(value)
        return f"{value[:show_chars]}{'*' * (len(value) - show_chars * 2)}{value[-show_chars:]}"

    def _obfuscate_string(self, text: str) -> str:
        if not text:
            return text

        text = re.sub(
            r"(\bvin[\s:=]+)([A-HJ-NPR-Z0-9]{17})\b",
            lambda m: m.group(1) + self._obfuscate(m.group(2)),
            text,
            flags=re.IGNORECASE,
        )
        return obfuscate_vin_tokens(text, self._obfuscate)

    def _obfuscate_arg(self, arg: Any) -> Any:
        return obfuscate_log_arg(arg, self._obfuscate_string)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg:
            record.msg = self._obfuscate_string(str(record.msg))

        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._obfuscate_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._obfuscate_arg(a) for a in record.args)

        return True


_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SensitiveDataFilter())

# EV transition refresh adapted from upstream fbdd9f7.
def _notify_ev_preserve_transition(entry_data: dict, was_active: bool) -> None:
    """Request upstream EV preservation refresh after an accepted state write."""
    state = entry_data.get("scheduled_ev_preserve_state") or {}
    if was_active != bool(state.get("active")):
        optimizer = entry_data.get("optimization_coordinator")
        request_refresh = getattr(optimizer, "request_ev_preservation_refresh", None)
        if callable(request_refresh):
            request_refresh()


# Minimum power (kW) required to start/continue EV charging.
# Default 1.4 kW ≈ 6A @ 230V single-phase. Override per-vehicle
# via charger settings if your charger has a different minimum.
MIN_CHARGING_POWER_KW = 1.4
FULL_EV_SOC = 100
EXTERNAL_SCHEDULED_STOP_SUPPRESS_SECONDS = 15 * 60
EXTERNAL_SMART_SCHEDULE_STOP_SUPPRESS_SECONDS = 15 * 60
AUTO_SCHEDULE_START_RETRY_BASE_SECONDS = 30
SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS = 120.0
AUTO_SCHEDULE_START_RETRY_MAX_SECONDS = 15 * 60
# Logical profile telemetry is only a forecast input while it is recent enough
# to remain attributable to that same vehicle. It never authorizes control.
SHARED_PROFILE_SOC_CACHE_MAX_AGE = timedelta(hours=24)
PRICE_LEVEL_START_RETRY_BASE_SECONDS = 30
PRICE_LEVEL_START_RETRY_MAX_SECONDS = 15 * 60
FREE_GRID_PRICE_EPSILON_CENTS = 0.001
# Ignore only rounding noise from scaling retail dollars into cents.
PRICE_LIMIT_TOLERANCE_CENTS = 1e-6
DEFAULT_MAX_GRID_PRICE_CENTS = 25.0
# The optimizer's fixed schedule interval is five minutes.  EPEX schedules
# normally carry the next timestamp explicitly, but the final returned slot
# needs this fallback to keep its duration bounded as well.
EPEX_FORECAST_INTERVAL = timedelta(minutes=5)

# Executor decisions that mean no vehicle is physically on this loadpoint.
# Their plans are retained to protect future demand, so any consumer that
# models *present* demand must exclude them.
AWAY_EV_DECISIONS = frozenset({"away", "unplugged"})


def _departure_grid_prices(values: Any, *, legacy_fallback: float | None = None) -> dict[int, float]:
    """Normalize weekdays without letting a malformed cap authorize paid grid."""
    if not isinstance(values, dict):
        if legacy_fallback is not None:
            return dict.fromkeys(range(7), legacy_fallback)
        raise ValueError("departure_max_grid_price_cents must map weekdays 0 through 6 to prices")
    prices = {}
    for key, value in values.items():
        if str(key) not in {"0", "1", "2", "3", "4", "5", "6"}:
            if legacy_fallback is not None:
                continue
            raise ValueError("departure_max_grid_price_cents weekday must be 0 through 6")
        try:
            prices[int(key)] = finite_price_cents(
                value, "departure_max_grid_price_cents", legacy=legacy_fallback is not None,
            )
        except ValueError:
            if legacy_fallback is None:
                raise
            prices[int(key)] = legacy_fallback
    return prices


def is_smart_schedule_grid_price_allowed(
    *,
    source: str,
    price_cents: Optional[float],
    max_grid_price_cents: Optional[float],
    priority: Any,
) -> bool:
    """Return whether a planned grid window is executable by price policy."""
    if not str(source or "").startswith("grid"):
        return True

    priority_value = getattr(priority, "value", priority)
    if str(priority_value or "").lower() == "time_critical":
        return True
    if max_grid_price_cents is None:
        return True

    try:
        return _price_within_limit_cents(
            finite_price_cents(price_cents, "price_cents", legacy=True),
            finite_price_cents(max_grid_price_cents, "max_grid_price_cents", legacy=True),
        )
    except ValueError:
        return False


def _price_within_limit_cents(price: float, limit: float) -> bool:
    return math.isfinite(price) and math.isfinite(limit) and price <= limit + PRICE_LIMIT_TOLERANCE_CENTS


def _format_price_log_value(price_cents: Optional[float]) -> str:
    if price_cents is None:
        return "unknown"
    return f"{price_cents:.1f}c"


def _is_free_grid_window(window: Any) -> bool:
    """Return whether a planned window is guaranteed free grid energy."""
    return bool(
        window
        and str(getattr(window, "source", "")).startswith("grid")
        and float(getattr(window, "price_cents_kwh", float("inf")))
        <= FREE_GRID_PRICE_EPSILON_CENTS
    )


def _should_force_deadline_max_rate(
    *,
    is_time_critical: bool,
    source: str,
    limit_grid_import: bool,
    current_window: Any,
) -> bool:
    """Use full EV rate only for paid/urgent deadline windows.

    A feasible free-grid deadline window should retain battery-target control:
    the home battery receives its configured maximum first and the EV consumes
    only residual site headroom. Paid deadline recovery remains full-rate.
    """
    return bool(
        is_time_critical
        and source != "solar_surplus"
        and source != "grid_free"
        and not limit_grid_import
        and not _is_free_grid_window(current_window)
    )


def _should_control_battery_target(source: str, force_max_rate: bool) -> bool:
    """Return whether this session shares the import envelope with the battery.

    Every non-solar source draws against the same grid import limit as an
    optimizer-planned battery charge, so the battery-target controller must be
    armed for all of them. Scoping this to ``grid_*`` sources previously left
    other sessions reading the battery's own grid-charge draw as spare surplus.
    ``force_max_rate`` deadline sessions do not reserve a battery-charge target,
    but still use dynamic balancing to respect the site import capacity.
    """
    return bool(source != "solar_surplus" and not force_max_rate)


def _should_block_smart_schedule_solar_start(
    current_surplus_kw: float,
    min_surplus_kw: float,
    owner_mode: Optional[str],
    *,
    stop_delay_elapsed: bool = False,
) -> bool:
    """Keep start gating distinct from an active solar controller's stop grace."""
    return (
        current_surplus_kw < min_surplus_kw
        and (owner_mode != "smart_schedule_solar_surplus" or stop_delay_elapsed)
    )


def _ha_local_now_naive() -> datetime:
    """Return Home Assistant local time without tzinfo for schedule comparisons."""
    try:
        now = dt_util.now()
        if now is not None:
            return now.replace(tzinfo=None) if now.tzinfo is not None else now
    except Exception:
        pass
    return datetime.now()


def _as_ha_local_naive(value: datetime) -> datetime:
    """Normalize a datetime to Home Assistant local time without tzinfo."""
    if value.tzinfo is None:
        return value
    try:
        return dt_util.as_local(value).replace(tzinfo=None)
    except Exception:
        try:
            ha_now = dt_util.now()
            if ha_now is not None and ha_now.tzinfo is not None:
                return value.astimezone(ha_now.tzinfo).replace(tzinfo=None)
        except Exception:
            pass
    return value.replace(tzinfo=None)


def _plan_policy_weekday(plan: Any, fallback_weekday: int) -> int:
    """Return the HA-local weekday whose departure policy built a plan."""
    target_time = getattr(plan, "target_time", None)
    if not target_time:
        return fallback_weekday
    try:
        parsed_target = datetime.fromisoformat(
            str(target_time).replace("Z", "+00:00")
        )
        return _as_ha_local_naive(parsed_target).weekday()
    except (TypeError, ValueError):
        return fallback_weekday


def _schedule_window_for_comparison(
    start_value: str,
    end_value: str,
    now_naive: Optional[datetime] = None,
) -> tuple[datetime, datetime, datetime]:
    """Parse a schedule window and return a comparable HA-local current time.

    Most schedule windows are deliberately stored as naive HA-local timestamps.
    Repeated DST hours retain their UTC offsets so the two occurrences remain
    distinct.  This helper keeps the normal naive path unchanged while ensuring
    an offset-bearing repeated-hour window is compared with an aware timestamp.
    """
    window_start = datetime.fromisoformat(start_value)
    window_end = datetime.fromisoformat(end_value)
    comparison_tz = window_start.tzinfo or window_end.tzinfo

    if comparison_tz is None:
        return (
            window_start,
            window_end,
            now_naive if now_naive is not None else _ha_local_now_naive(),
        )

    try:
        comparison_now = dt_util.now()
    except Exception:
        comparison_now = None
    if comparison_now is None:
        comparison_now = now_naive or _ha_local_now_naive()
    if comparison_now.tzinfo is None:
        comparison_now = comparison_now.replace(tzinfo=comparison_tz)
    else:
        comparison_now = comparison_now.astimezone(comparison_tz)

    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=comparison_tz)
    if window_end.tzinfo is None:
        window_end = window_end.replace(tzinfo=comparison_tz)
    return window_start, window_end, comparison_now


def _parse_forecast_hour_local_naive(value: str) -> Optional[datetime]:
    """Parse a forecast timestamp as Home Assistant local time without tzinfo."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _as_ha_local_naive(parsed)


def _forecast_hour_key(value: str) -> Optional[str]:
    """Join local hourly forecasts while distinguishing repeated DST hours."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        zone = getattr(dt_util.now(), "tzinfo", None) or parsed.tzinfo or timezone.utc
        local = parsed.astimezone(zone) if parsed.tzinfo else parsed.replace(tzinfo=zone)
        return local.replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def _forecast_window_display_bounds(
    value: str,
    end_dt: datetime,
    *,
    start_dt: Optional[datetime] = None,
    preserve_offset: bool = False,
) -> tuple[str, str]:
    """Return local display bounds while preserving repeated-hour offsets."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        fallback_start = start_dt or _parse_forecast_hour_local_naive(value)
        if fallback_start is None:
            return value, end_dt.isoformat()
        return fallback_start.isoformat(), end_dt.isoformat()

    local_start_naive = _as_ha_local_naive(parsed)
    display_start_naive = start_dt or local_start_naive
    if parsed.tzinfo is None or not preserve_offset:
        return display_start_naive.isoformat(), end_dt.isoformat()

    start_offset = max(timedelta(0), display_start_naive - local_start_naive)
    end_offset = max(timedelta(0), end_dt - local_start_naive)
    try:
        local_start = dt_util.as_local(parsed + start_offset)
        local_end = dt_util.as_local(parsed + end_offset)
    except Exception:
        local_start = (parsed + start_offset).astimezone()
        local_end = (parsed + end_offset).astimezone()
    return local_start.isoformat(), local_end.isoformat()


def _repeated_forecast_local_hours(values: List[str]) -> set[str]:
    """Return local hours represented by multiple absolute intervals."""
    identities_by_local: dict[str, set[str]] = {}
    for value in values:
        local_dt = _parse_forecast_hour_local_naive(value)
        identity = _forecast_hour_key(value)
        if local_dt is None or identity is None:
            continue
        local_key = local_dt.replace(
            minute=0,
            second=0,
            microsecond=0,
        ).isoformat()
        identities_by_local.setdefault(local_key, set()).add(identity)
    return {
        local_key
        for local_key, identities in identities_by_local.items()
        if len(identities) > 1
    }


def _forecast_instant(value: str) -> datetime:
    """Compare offset timestamps and legacy HA-local timestamps in UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        local_zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
        parsed = parsed.replace(tzinfo=local_zone)
    return parsed.astimezone(timezone.utc)


def _planning_now_utc(available_from: Optional[datetime]) -> datetime:
    now = _ha_local_now_naive()
    zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
    start = now.replace(tzinfo=zone).astimezone(timezone.utc)
    return max(start, _forecast_instant(available_from.isoformat())) if available_from is not None else start


def _local_forecast_hours(now: datetime, hours: int) -> Iterator[datetime]:
    """Walk elapsed hours, not wall hours that can repeat or not exist."""
    zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
    start = now.replace(tzinfo=zone).astimezone(timezone.utc)
    for hour in range(hours):
        yield (start + timedelta(hours=hour)).astimezone(zone)


def _local_forecast_stamp(local: datetime) -> str:
    """Keep the offset of an ambiguous hour even if only one fold is present."""
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        return local.isoformat()
    return local.replace(tzinfo=None).isoformat()


def _export_price_intervals(prices: Sequence["PriceForecast"]) -> list[tuple[datetime, datetime, float]]:
    """Read the actual tariff bounds before partitioning surplus estimates."""
    intervals = []
    for i, price in enumerate(prices):
        try:
            start = _forecast_instant(price.hour)
            end = _forecast_interval_end(prices, i, start)
        except (TypeError, ValueError):
            continue
        if end > start:
            intervals.append((start, end, price.export_cents))
    return intervals


def _usable_forecast_window(
    hour_dt: datetime,
    now: datetime,
    target_time: Optional[datetime],
) -> Optional[tuple[datetime, float]]:
    """Return the bounded end and usable fraction for a forecast hour."""
    if target_time is not None and hour_dt >= target_time:
        return None
    end_dt = hour_dt + timedelta(hours=1)
    if target_time is not None and end_dt > target_time:
        end_dt = target_time
    usable_fraction = (
        end_dt - max(hour_dt, now)
    ).total_seconds() / 3600
    usable_fraction = max(0.0, min(1.0, usable_fraction))
    if usable_fraction <= 0.0:
        return None
    return end_dt, usable_fraction


def _forecast_interval_end(
    price_forecast: Sequence["PriceForecast"],
    index: int,
    start_dt: datetime,
) -> datetime:
    """Return the end of a price interval without inflating EPEX slots."""
    price = price_forecast[index]
    if price.end_time:
        start = datetime.fromisoformat(price.hour)
        end = datetime.fromisoformat(price.end_time)
        if start.tzinfo is not None and end.tzinfo is not None:
            duration = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
        else:
            duration = end - start
        return start_dt + duration
    if price.period != "epex":
        return start_dt + timedelta(hours=1)

    for following in price_forecast[index + 1:]:
        if start_dt.tzinfo is not None:
            try:
                following_dt = _forecast_instant(following.hour)
            except (TypeError, ValueError):
                continue
        else:
            following_dt = _parse_forecast_hour_local_naive(following.hour)
        if following_dt is not None and following_dt > start_dt:
            return following_dt

    return start_dt + EPEX_FORECAST_INTERVAL


def _bounded_price_interval(
    prices: Sequence["PriceForecast"], index: int, now: datetime, departure: Optional[datetime],
) -> Optional[tuple[datetime, datetime]]:
    """Clip a tariff interval using elapsed instants, including DST folds."""
    try:
        start = _forecast_instant(prices[index].hour)
        end = _forecast_interval_end(prices, index, start)
        now_utc = _forecast_instant(now.isoformat())
        end_limit = _forecast_instant(departure.isoformat()) if departure is not None else end
    except (TypeError, ValueError):
        return None
    start = max(start, now_utc)
    end = min(end, end_limit)
    return (start, end) if start < end else None


def _price_window_times(start: datetime, end: datetime, keep_offset: bool) -> tuple[str, str]:
    """Display a selected elapsed-time interval in the site's local clock."""
    if start.tzinfo is None:
        return start.isoformat(), end.isoformat()
    zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
    local = (start.astimezone(zone), end.astimezone(zone))
    if keep_offset or any(
        t.replace(fold=0).utcoffset() != t.replace(fold=1).utcoffset()
        for t in local
    ) or local[0].utcoffset() != local[1].utcoffset():
        return local[0].isoformat(), local[1].isoformat()
    return tuple(t.replace(tzinfo=None).isoformat() for t in local)


def _forecast_interval_identity(price: "PriceForecast") -> str:
    """Keep EPEX intervals distinct while preserving hourly de-duplication."""
    if price.period == "epex" or price.end_time:
        return _forecast_instant(price.hour).isoformat()
    return _forecast_hour_key(price.hour) or price.hour


def _configured_ble_prefixes(
    config_entry: Optional["ConfigEntry"],
    vehicle_vin: Optional[str] = None,
    *,
    hass: Optional["HomeAssistant"] = None,
) -> List[str]:
    """Return Tesla BLE prefixes relevant to an optional BLE vehicle id."""
    from ..const import (
        CONF_EV_PROVIDER,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        EV_PROVIDER_BOTH,
    )

    if vehicle_vin and vehicle_vin.startswith("ble_"):
        return [vehicle_vin[4:]]

    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    prefixes = (
        resolve_ble_prefixes(hass, opts)
        if hass is not None
        else configured_ble_prefixes(opts)
    )

    if (
        hass is not None
        and vehicle_vin
        and len(vehicle_vin) == 17
        and vehicle_vin.isalnum()
        and opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
    ):
        from homeassistant.helpers import device_registry as dr

        device_registry = dr.async_get(hass)
        fleet_vins: list[str] = []
        seen_vins: set[str] = set()
        for device in iter_device_entries(device_registry):
            for identifier in device.identifiers:
                if len(identifier) < 2 or identifier[0] not in TESLA_INTEGRATIONS:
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
        prefix = vehicle_ble_prefix(
            opts,
            vehicle_vin,
            fleet_vins,
            prefixes,
        )
        return [prefix] if prefix else []

    return prefixes


def _valid_state(state: Any) -> bool:
    return bool(state and state.state not in ("unavailable", "unknown", "None", None))


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def _read_shared_solar_evac_connection(hass, config_entry, profile_id):
    """Read only the selected Solar profile's bound EVAC; reject stale selection."""
    from .shared_loadpoint import binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile

    binding = binding_for_entry(config_entry)
    if (binding is None or canonical_shared_loadpoint_id(config_entry, profile_id) != "sigenergy_charger"
            or resolve_active_shared_profile(hass, config_entry) != profile_id):
        return None
    selector = binding.connected_vehicle_entity
    selected_at = getattr(hass.states.get(selector), "last_changed", None)
    plugged = await _read_sigenergy_charger_plugged_state(config_entry, hass)
    if (getattr(hass.states.get(selector), "last_changed", None) != selected_at
            or resolve_active_shared_profile(hass, config_entry) != profile_id
            or binding_for_entry(config_entry) != binding
            or canonical_shared_loadpoint_id(config_entry, profile_id) != "sigenergy_charger"):
        return None
    return plugged


async def _read_sigenergy_charger_plugged_state(
    config_entry: "ConfigEntry",
    hass: Optional["HomeAssistant"] = None,
) -> bool | None:
    """Read the configured Sigenergy EV charger connection state."""
    from ..const import (
        CONF_SIGENERGY_CHARGER_ENABLED,
        SIGENERGY_CHARGER_EVAC,
    )
    from ..sigenergy_charger_config import resolve_sigenergy_charger_connection
    from ..sigenergy_charger import SigenergyEVChargerController

    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    if not opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
        return None

    config = resolve_sigenergy_charger_connection(config_entry, hass=hass)
    host = str(config["host"]).strip()
    if not host:
        _LOGGER.debug("Sigenergy charger plug check skipped: no Modbus host configured")
        return None

    controller = SigenergyEVChargerController(
        host=host,
        port=config["port"],
        slave_id=config["slave_id"],
        charger_type=config["charger_type"] or SIGENERGY_CHARGER_EVAC,
    )
    try:
        state = await controller.read_state()
        if state is None:
            _LOGGER.debug("Sigenergy charger plug check: no state returned")
            return None
        if hass is not None:
            entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
            if isinstance(entry_data, dict):
                entry_data["observed_sigenergy_charger_state"] = state
                entry_data["observed_sigenergy_charger_state_at"] = dt_util.utcnow()
        _LOGGER.debug(
            "Sigenergy charger plugged_in check: state=%s connected=%s charging=%s",
            state.status,
            state.is_connected,
            state.is_charging,
        )
        return bool(state.is_connected or state.is_charging)
    except Exception as err:
        _LOGGER.debug("Sigenergy charger plug check failed: %s", err)
        return None
    finally:
        await controller.disconnect()


def _cached_ble_plug_state(hass: "HomeAssistant", prefix: str) -> bool | None:
    """Return a recent cached BLE charge-flap reading when one exists."""
    domain_data = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    cached = (
        domain_data
        and domain_data.get("_ev_cache", {}).get(f"ev_ble_plug_cache_{prefix}")
    )
    if not cached or "is_plugged_in" not in cached:
        return None

    cached_at = cached.get("cached_at")
    try:
        now = dt_util.utcnow()
        if now is not None and cached_at is not None:
            if (now - cached_at).total_seconds() >= 7200:
                return None
    except Exception:
        return None

    return bool(cached.get("is_plugged_in"))


def _tesla_ble_charge_power_kw(hass: "HomeAssistant", prefix: str) -> float:
    power_state = get_tesla_ble_charge_power_state(hass, prefix)
    if not is_current_ev_power_observation(
        getattr(power_state, "last_reported", None)
        or getattr(power_state, "last_updated", None)
        or getattr(power_state, "last_changed", None)
    ):
        return 0.0
    power_w = _state_power_w(power_state)
    return (power_w or 0.0) / 1000


def _tesla_ble_plugged_in_status(
    hass: "HomeAssistant",
    prefix: str,
) -> bool | None:
    """Return definitive BLE plug state, avoiding stale charger-switch existence."""
    from ..const import (
        TESLA_BLE_SWITCH_CHARGER,
    )
    from .loadpoint_status import charging_state_plugged_status

    if _tesla_ble_charge_power_kw(hass, prefix) > 0.05:
        _LOGGER.debug("Tesla BLE %s: charge power present -> plugged in", prefix)
        return True

    charging_state = get_tesla_ble_charging_state(hass, prefix)
    if _valid_state(charging_state):
        plugged = charging_state_plugged_status(charging_state.state)
        if plugged is not None:
            _LOGGER.debug(
                "Tesla BLE %s: charging_state=%s -> plugged=%s",
                prefix,
                charging_state.state,
                plugged,
            )
            return plugged

    charge_flap = get_tesla_ble_plug_state(hass, prefix)
    if charge_flap:
        if charge_flap.state == "on":
            _LOGGER.debug(
                "Tesla BLE %s: no definitive charging state; charge flap "
                "open -> plugged in",
                prefix,
            )
            return True
        if charge_flap.state == "off":
            _LOGGER.debug(
                "Tesla BLE %s: no definitive charging state; charge flap "
                "closed -> not plugged in",
                prefix,
            )
            return False

    charger = hass.states.get(TESLA_BLE_SWITCH_CHARGER.format(prefix=prefix))
    if charger and charger.state == "on":
        _LOGGER.debug("Tesla BLE %s: charger switch is on -> plugged in", prefix)
        return True

    cached = _cached_ble_plug_state(hass, prefix)
    if cached is not None:
        _LOGGER.debug("Tesla BLE %s: cached plug state -> %s", prefix, cached)
        return cached

    return None


def _tesla_ble_presence_says_home(hass: "HomeAssistant", prefix: str) -> bool:
    """Return True only for current BLE signals that imply the vehicle is nearby."""
    from ..const import TESLA_BLE_BINARY_STATUS

    status_state = hass.states.get(TESLA_BLE_BINARY_STATUS.format(prefix=prefix))
    if status_state and status_state.state == "on":
        return True
    return _tesla_ble_plugged_in_status(hass, prefix) is True


def _iter_tesla_vehicle_devices(device_registry) -> Iterator[Tuple[Any, str]]:
    """Yield ``(device, vin)`` tuples for every Tesla vehicle in the HA device registry.

    Scans every device, looking for identifiers from one of the
    ``TESLA_INTEGRATIONS`` domains whose ID value is a 17-character non-digit
    VIN. Yields at most once per device — subsequent identifiers are ignored.

    Replaces seven near-identical open-coded scan loops that repeated the
    same ``for device → for identifier → is_tesla_vehicle`` boilerplate.
    Future BLE-style extensions or new Tesla integrations only need to
    change this helper rather than edit every call site.
    """
    for device in iter_device_entries(device_registry):
        for identifier in device.identifiers:
            if len(identifier) >= 2 and identifier[0] in TESLA_INTEGRATIONS:
                id_str = str(identifier[1])
                if len(id_str) == 17 and not id_str.isdigit():
                    yield device, id_str
                    break


def _state_power_w(state: Any) -> Optional[float]:
    """Return a Home Assistant power sensor state as watts."""
    if not state or state.state in ("unavailable", "unknown", "None", None):
        return None

    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None

    unit = str(state.attributes.get("unit_of_measurement", "W")).lower()
    if unit == "kw":
        value *= 1000

    return value


class ChargingPriority(Enum):
    """Priority for charging source selection."""
    SOLAR_ONLY = "solar_only"  # Only charge from solar surplus
    SOLAR_PREFERRED = "solar_preferred"  # Prefer solar, allow offpeak grid
    COST_OPTIMIZED = "cost_optimized"  # Minimize cost (solar > cheap grid > expensive grid)
    TIME_CRITICAL = "time_critical"  # Must reach target by deadline, any source


@dataclass
class SurplusForecast:
    """Hourly solar surplus forecast."""
    hour: str  # ISO format
    solar_kw: float
    load_kw: float
    surplus_kw: float
    confidence: float  # 0-1


@dataclass
class PriceForecast:
    """Hourly electricity price forecast."""
    hour: str  # ISO format
    import_cents: float
    export_cents: float
    period: str  # 'offpeak', 'shoulder', 'peak'
    end_time: Optional[str] = None


@dataclass(frozen=True)
class _EVPowerReservations:
    """Piecewise-constant simultaneous EV draw indexed by UTC instants."""
    times: tuple[datetime, ...]
    powers_kw: tuple[float, ...]

    def __bool__(self) -> bool:
        return bool(self.times)

    def power_at(self, instant: datetime) -> float:
        if instant.tzinfo is None:
            instant = _forecast_instant(instant.isoformat())
        index = bisect_right(self.times, instant) - 1
        return self.powers_kw[index] if index >= 0 else 0.0


class _BatteryPowerSchedule(dict[str, float]):
    """Hourly fallback plus known base-slot ESS reservations for previews."""

    def __init__(self, hourly: dict[str, float], slots: dict[datetime, float]):
        super().__init__(hourly)
        ordered = sorted(slots)
        cadence = min((b - a for a, b in zip(ordered, ordered[1:])), default=None)
        segments: list[tuple[datetime, datetime, float]] = []
        if cadence is not None:
            for start in ordered:
                end, power = start + cadence, slots[start]
                if segments and segments[-1][1] == start and segments[-1][2] == power:
                    segments[-1] = (segments[-1][0], end, power)
                else:
                    segments.append((start, end, power))
        self._segments = tuple(segments)
        self._starts = tuple(start for start, _, _ in segments)
        self.boundaries = tuple(edge for start, end, _ in segments for edge in (start, end))

    def power_at(self, hour: str, instant: datetime | None) -> float:
        if instant is not None and self._starts:
            now = _forecast_instant(instant.isoformat())
            index = bisect_right(self._starts, now) - 1
            if index >= 0 and now < self._segments[index][1]:
                return self._segments[index][2]
        return self.get(hour, 0.0)


def _planned_battery_power_at(schedule: dict[str, float], hour: str, instant: datetime | None) -> float:
    if isinstance(schedule, _BatteryPowerSchedule):
        return schedule.power_at(hour, instant)
    return schedule.get(hour, 0.0)


@dataclass
class PlannedChargingWindow:
    """A planned charging window."""
    start_time: str  # ISO format
    end_time: str
    source: str  # 'solar_surplus', 'home_battery', 'grid_offpeak', 'grid_peak'
    estimated_power_kw: float
    estimated_energy_kwh: float
    price_cents_kwh: float
    reason: str  # 'solar_forecast', 'offpeak_rate', 'target_deadline'
    solar_top_up: bool = False  # internal source pairing, not part of the HTTP contract


@dataclass
class ChargingPlan:
    """Complete charging plan for a vehicle."""
    vehicle_id: str
    current_soc: int
    target_soc: int
    target_time: Optional[str]  # ISO format
    energy_needed_kwh: float
    battery_capacity_kwh: Optional[float] = None
    effective_battery_capacity_kwh: float = 60.0
    battery_capacity_source: str = CAPACITY_SOURCE_DEFAULT_ESTIMATE

    # Planned windows
    windows: List[PlannedChargingWindow] = field(default_factory=list)

    # Estimates
    estimated_solar_kwh: float = 0.0
    estimated_grid_kwh: float = 0.0
    estimated_cost_cents: float = 0.0
    confidence: float = 0.0  # 0-1, based on forecast reliability

    # Status
    can_meet_target: bool = True
    warning: Optional[str] = None
    priority: Optional[str] = None
    max_grid_price_cents: Optional[float] = None
    # Planning inputs; never serialized to the app or used as live authority.
    available_from: Optional[datetime] = field(default=None, init=False)
    charger_power_kw: Optional[float] = field(default=None, init=False)
    charging_power_step_kw: Optional[float] = field(default=None, init=False)
    settings_revision: int = field(default=0, init=False, repr=False)
    standalone_no_grid: bool = field(default=False, init=False, repr=False)

    def execution_demand(self) -> tuple:
        """Identity of the request, excluding regenerated forecast windows."""
        return (*self.execution_policy(), self.current_soc, self.energy_needed_kwh)

    def execution_policy(self) -> tuple:
        """Settings that authorize dispatch independently of refreshed demand."""
        return (self.vehicle_id, self.settings_revision, self.target_soc,
                self.target_time, self.effective_battery_capacity_kwh,
                self.priority, self.max_grid_price_cents, self.available_from,
                self.charger_power_kw, self.charging_power_step_kw)

    def to_dict(self) -> dict:
        """Convert to dictionary for API response."""
        return {
            "vehicle_id": self.vehicle_id,
            "current_soc": self.current_soc,
            "target_soc": self.target_soc,
            "target_time": self.target_time,
            "energy_needed_kwh": round(self.energy_needed_kwh, 2),
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "effective_battery_capacity_kwh": round(
                self.effective_battery_capacity_kwh, 2
            ),
            "battery_capacity_source": self.battery_capacity_source,
            "planned_windows": [
                {
                    "start_time": w.start_time,
                    "end_time": w.end_time,
                    "source": w.source,
                    "estimated_power_kw": round(w.estimated_power_kw, 2),
                    "estimated_energy_kwh": round(w.estimated_energy_kwh, 2),
                    "price_cents_kwh": round(w.price_cents_kwh, 1),
                    "reason": w.reason,
                }
                for w in self.windows
            ],
            "estimated_solar_kwh": round(self.estimated_solar_kwh, 2),
            "estimated_grid_kwh": round(self.estimated_grid_kwh, 2),
            "estimated_cost_cents": round(self.estimated_cost_cents, 0),
            "confidence": round(self.confidence, 2),
            "can_meet_target": self.can_meet_target,
            "warning": self.warning,
            "priority": self.priority,
            "max_grid_price_cents": self.max_grid_price_cents,
        }


# ============================================================================
# Module-level helper functions for EV state detection
# ============================================================================

async def get_ev_location(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None
) -> str:
    """
    Get EV location from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle. If None, prefers
                     any home vehicle before falling back to the first known
                     vehicle location.

    Returns:
        Location string: "home", "work", "not_home", "unknown", or
        "unavailable" when a VIN-matched tracker exists but has no usable
        state and no cached/local presence can safely resolve it.
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
        CONF_OCPP_ENABLED,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    location = "unknown"
    specific_location_entity_unavailable = False

    # Zaptec standalone — charger is at home by definition
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
            _LOGGER.debug("Zaptec standalone configured, assuming location=home")
            return "home"

    # OCPP — charger is at home by definition
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_OCPP_ENABLED):
            _LOGGER.debug("OCPP charger configured, assuming location=home")
            return "home"

    # Method 0: Teslemetry Bluetooth - has real device_tracker with location
    import re
    for state in hass.states.async_all():
        match = re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                if hass.states.get(f"switch.{candidate}_charge") is not None:
                    # Found Teslemetry BT prefix — check location
                    if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
                        continue
                    loc_entity = f"device_tracker.{candidate}_location"
                    loc_state = hass.states.get(loc_entity)
                    if loc_state and loc_state.state not in ("unavailable", "unknown", "None", None):
                        candidate_location = loc_state.state.lower()
                        _LOGGER.debug(f"Teslemetry BT location from {loc_entity}: {candidate_location}")
                        if vehicle_vin is not None or candidate_location == "home":
                            return candidate_location
                        if location == "unknown":
                            location = candidate_location
                    elif vehicle_vin is not None:
                        specific_location_entity_unavailable = True

    # Method 1: Check Tesla Fleet/Teslemetry device_tracker entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        if vehicle_vin is not None and location != "unknown":
            break

        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            if entity_id.startswith("device_tracker.") and "_location" in entity_id_lower:
                state = hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    candidate_location = state.state.lower()
                    _LOGGER.debug(f"Found EV location from {entity_id} (VIN: {device_vin}): {candidate_location}")
                    if vehicle_vin is not None or candidate_location == "home":
                        location = candidate_location
                    elif location == "unknown":
                        location = candidate_location
                    break
                if vehicle_vin is not None:
                    specific_location_entity_unavailable = True

            elif entity_id.startswith("binary_sensor.") and "located_at_home" in entity_id_lower:
                state = hass.states.get(entity_id)
                if state and state.state == "on":
                    location = "home"
                    _LOGGER.debug(f"Found EV at home from {entity_id} (VIN: {device_vin})")
                    break

        if vehicle_vin is None and location == "home":
            break

    # Method 2 (fallback): Tesla BLE - only current presence/plug signals imply home.
    # Do not treat the charger switch entity merely existing as presence; HA keeps
    # entities around even when the BLE bridge cannot currently see the car.
    if location == "unknown":
        for prefix in _configured_ble_prefixes(
            config_entry,
            vehicle_vin,
            hass=hass,
        ):
            if _tesla_ble_presence_says_home(hass, prefix):
                location = "home"
                _LOGGER.debug("Tesla BLE %s has current presence/plug signal, assuming location=home", prefix)
                break

    # Location caching: remember last known location per vehicle.
    # When car is asleep, all sensors are unavailable — cache lets us remember where it was.
    # This prevents falsely assuming a car asleep at a shopping centre is plugged in at home.
    domain_data = hass.data.get(DOMAIN)
    if isinstance(domain_data, dict):
        cache = domain_data.setdefault("_ev_location_cache", {})
        cache_key = vehicle_vin or "_default"
        if location == "unknown" and cache_key in cache:
            location = cache[cache_key]
            _LOGGER.debug(f"Using cached last known EV location for {cache_key}: {location}")
        elif location != "unknown":
            cache[cache_key] = location

    # A VIN-matched tracker that exists but currently has no usable state is
    # materially different from a setup with no location provider.  After an
    # integration/HA reload the in-memory cache can be empty while the tracker
    # is briefly unavailable; treating that as permissive ``unknown`` lets an
    # automated Tesla path wake and start a car whose last provider location
    # was away.  Preserve compatibility for installations with no tracker, but
    # fail closed at the existing non-home command gates until this known
    # tracker reports again (or a paired BLE source proves local presence).
    if (
        location == "unknown"
        and vehicle_vin is not None
        and specific_location_entity_unavailable
    ):
        location = "unavailable"
        _LOGGER.debug(
            "VIN-matched EV location entity is unavailable for %s; "
            "keeping automated charging outside command scope",
            vehicle_vin,
        )

    return location


async def discover_all_tesla_vehicles(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry"
) -> List[Dict[str, Any]]:
    """
    Discover all Tesla vehicles registered in Home Assistant.

    Searches the device registry for devices from known Tesla integrations
    and returns a list of all discovered vehicles with their VINs.

    For users whose cars are only reachable via ESPHome Tesla BLE (no Fleet
    API / Teslemetry / Tessie integration present), this also discovers
    vehicles from the configured ``tesla_ble_entity_prefix`` setting. A BLE
    vehicle is reported whenever either its optional ESPHome node ``Status``
    entity or its Tesla ``BLE Status`` entity exists in Home Assistant — the
    same compatibility rule that ``EVVehiclesView`` uses for the mobile app.
    The returned ``vin`` for a BLE vehicle is ``ble_{prefix}``, which
    downstream helpers (``_resolve_vehicle_vin``, ``is_ev_plugged_in``,
    ``get_ev_battery_level``, ``get_ev_location``) already handle via their
    existing ``startswith("ble_")`` branches. In ``Both`` mode, an explicitly
    or unambiguously paired BLE bridge is represented by its Fleet vehicle
    instead of a duplicate BLE row.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry

    Returns:
        List of dicts with these keys (extra keys are safe to add in future —
        callers read by key and ignore unknown fields):
            - ``vin`` (str): 17-char VIN for Fleet API vehicles, or
              ``"ble_{prefix}"`` for BLE-only vehicles
            - ``name`` (str): display name
            - ``device_id`` (str): HA device registry ID, or ``"ble_{prefix}"``
              for BLE vehicles (no device registry entry exists for those)
            - ``device`` (DeviceEntry | None): HA device registry entry when
              available; ``None`` for BLE vehicles. Used by ``EVVehiclesView``
              to scan entities belonging to the device without a second lookup.
            - ``source`` (str): ``"fleet_api"`` or ``"tesla_ble"``
            - ``ble_prefix`` (str | None): BLE entity prefix for BLE vehicles,
              ``None`` for Fleet API vehicles
    """
    from homeassistant.helpers import device_registry as dr
    from ..const import (
        CONF_EV_PROVIDER,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        EV_PROVIDER_BOTH,
        EV_PROVIDER_FLEET_API,
        EV_PROVIDER_TESLA_BLE,
    )
    from ..tesla_ble import get_tesla_ble_status_state, tesla_ble_status_entity_ids

    device_registry = dr.async_get(hass)
    vehicles: List[Dict[str, Any]] = []
    opts = {**config_entry.data, **config_entry.options} if config_entry else {}
    ev_provider = opts.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)

    # Method 1 — HA device registry scan for Fleet API / Teslemetry / Tessie /
    # Tesla Custom / legacy Tesla integration devices. Each such device
    # publishes an identifier tuple ``(<integration>, <VIN>)``.
    # Ignore lingering Fleet registry rows in BLE-only mode. Those rows are not
    # controllable by the configured provider and must not become phantom
    # Smart Schedule loadpoints.
    if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
        # A car registered by two Tesla integrations at once -- Fleet API and
        # Teslemetry side by side, say -- has one device row per integration
        # but only one VIN. The VIN is the car, so collapse the rows: yielding
        # both made a two-car household report three vehicles, and the
        # duplicate became a phantom Smart Schedule loadpoint. Every row's
        # device id is kept in ``device_ids`` so entity scans still see what
        # each integration contributes.
        by_vin: Dict[str, Dict[str, Any]] = {}
        for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
            merged = by_vin.get(device_vin)
            if merged is not None:
                merged["device_ids"].append(device.id)
                _LOGGER.debug(
                    f"Tesla vehicle {device_vin} is also registered as device "
                    f"{device.id}; merged into the existing vehicle"
                )
                continue
            by_vin[device_vin] = {
                "vin": device_vin,
                "name": device.name or device.name_by_user or device_vin,
                "device_id": device.id,
                "device": device,
                "device_ids": [device.id],
                "source": "fleet_api",
                "ble_prefix": None,
            }
            _LOGGER.debug(
                f"Discovered Tesla vehicle: {device.name} (VIN: {device_vin})"
            )
        vehicles.extend(by_vin.values())

    # Method 2 — ESPHome Tesla BLE fallback. BLE-only setups don't register a
    # Tesla-domain device in the HA registry (the ESPHome bridge registers under
    # the "esphome" domain with no VIN identifier), so Method 1 never surfaces
    # them. Discover each configured prefix with either the optional ESPHome
    # node-status entity or the Tesla component's BLE connection-status entity.
    # Gated on ``ev_provider`` so fleet_api-only users never see spurious BLE
    # vehicles from unrelated ESPHome devices that happen to match the default
    # prefix.
    if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        ble_prefixes = resolve_ble_prefixes(hass, opts)
        fleet_vins = [vehicle["vin"] for vehicle in vehicles]
        paired_prefixes = (
            {
                prefix
                for fleet_vin in fleet_vins
                if (
                    prefix := vehicle_ble_prefix(
                        opts,
                        fleet_vin,
                        fleet_vins,
                        ble_prefixes,
                    )
                )
            }
            if ev_provider == EV_PROVIDER_BOTH
            else set()
        )
        existing_vins = {v["vin"] for v in vehicles}
        for prefix in ble_prefixes:
            if prefix in paired_prefixes:
                continue
            ble_vin = f"ble_{prefix}"
            if ble_vin in existing_vins:
                continue  # already reported (shouldn't happen, but defensive)
            if get_tesla_ble_status_state(hass, prefix) is None:
                node_status, connection_status = tesla_ble_status_entity_ids(prefix)
                _LOGGER.debug(
                    f"Tesla BLE discovery: skipping prefix '{prefix}' — "
                    f"neither {node_status} nor {connection_status} found"
                )
                continue
            display_name = f"Tesla BLE ({prefix})"
            vehicles.append({
                "vin": ble_vin,
                "name": display_name,
                "device_id": ble_vin,
                "device": None,
                "source": "tesla_ble",
                "ble_prefix": prefix,
            })
            _LOGGER.debug(f"Discovered Tesla BLE vehicle: {display_name}")

    _LOGGER.debug(f"Discovered {len(vehicles)} Tesla vehicle(s)")
    return vehicles


async def is_ev_plugged_in(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None
) -> bool:
    """
    Check if EV is plugged in from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle. If None, returns
                     True if any vehicle is plugged in (backward compatible).

    Returns:
        True if plugged in, False otherwise
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
        CONF_OCPP_ENABLED,
        CONF_GENERIC_CHARGER_ENABLED,
        CONF_GENERIC_CHARGER_STATUS_ENTITY,
        CONF_SIGENERGY_CHARGER_ENABLED,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    # Sigenergy EVAC/EVDC exposes its own Modbus connection state. Check it
    # before OCPP/generic paths, because those can return False early when both
    # charger integrations are configured during migration/testing.
    if config_entry and vehicle_vin in (None, "sigenergy_charger"):
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
            plugged = await _read_sigenergy_charger_plugged_state(config_entry, hass)
            if plugged is True or (vehicle_vin == "sigenergy_charger" and plugged is not None):
                return plugged

    # Zaptec standalone — check cached state first
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
            entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
            zaptec_cached = entry_data.get("zaptec_cached_state")
            if zaptec_cached:
                mode = zaptec_cached.get("charger_operation_mode", "")
                power_w = zaptec_cached.get("total_charge_power_w", 0)
                cable_locked = zaptec_cached.get("cable_locked", False)
                plugged = mode in ("charging", "connected_waiting") or power_w > 50 or cable_locked
                _LOGGER.debug("Zaptec plugged_in check: mode=%s, power=%sW, cable_locked=%s → %s",
                              mode, power_w, cable_locked, plugged)
                return plugged

    # OCPP — check charge point status
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_OCPP_ENABLED):
            entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
            ocpp_server = entry_data.get("ocpp_server")
            if ocpp_server and hasattr(ocpp_server, 'charge_points'):
                for cp_id, cp in ocpp_server.charge_points.items():
                    # A charge point with an active transaction means vehicle is plugged in
                    if hasattr(cp, 'active_transaction') and cp.active_transaction:
                        _LOGGER.debug(f"OCPP charge point {cp_id} has active transaction → plugged in")
                        return True
                    # Also check connector status if available
                    status = getattr(cp, 'status', '').lower()
                    if status in ('preparing', 'charging', 'suspendedev', 'suspendedevse', 'finishing'):
                        _LOGGER.debug(f"OCPP charge point {cp_id} status={status} → plugged in")
                        return True
                _LOGGER.debug("OCPP server found but no charge point has vehicle connected")
                return False

            # No built-in OCPP server — fall back to HACS lbbrhzn/ocpp entities.
            # The connector-level status sensor is the most reliable indicator.
            OCPP_CAR_PRESENT = {'preparing', 'charging', 'suspendedev', 'suspendedevse', 'finishing'}
            for state in hass.states.async_all():
                eid = state.entity_id
                if not (eid.startswith("sensor.") and eid.endswith("_status_connector")):
                    continue
                if state.state in ("unavailable", "unknown"):
                    continue
                # Only consider entities from the ocpp platform
                try:
                    from homeassistant.helpers.entity_registry import async_get as _er_get
                    _er = _er_get(hass)
                    _entry = _er.async_get(eid)
                    if _entry and _entry.platform != "ocpp":
                        continue
                except Exception:
                    pass
                if state.state.lower() in OCPP_CAR_PRESENT:
                    _LOGGER.debug("HACS OCPP: %s=%s → car plugged in", eid, state.state)
                    return True
            _LOGGER.debug("HACS OCPP: no connector shows car present")
            return False

    # Generic charger — check connector status sensor
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_GENERIC_CHARGER_ENABLED):
            status_entity = opts.get(CONF_GENERIC_CHARGER_STATUS_ENTITY, "")
            if not status_entity:
                _LOGGER.debug("Generic charger has no status entity configured, skipping plug detection")
                return True

            if status_entity:
                state = hass.states.get(status_entity)
                if state:
                    status = state.state.lower()
                    if status_entity.startswith("binary_sensor."):
                        # Binary sensors: "on" = vehicle connected
                        plugged = status == "on"
                    else:
                        # OCPP/charger status sensors
                        plugged = status in (
                            "charging", "preparing", "suspended_evse",
                            "suspended_ev", "finishing",
                        )
                        # Charger-level entities can show "available" even when a car is
                        # connected — fall back to connector-level entities before declaring unplugged.
                        if not plugged and status in (
                            "available",
                            "disconnected",
                            "not_plugged_in",
                            "unplugged",
                        ):
                            _OCPP_CAR_PRESENT = {"preparing", "charging", "suspendedev", "suspendedevse", "finishing"}
                            for s in hass.states.async_all():
                                if (s.entity_id.startswith("sensor.") and s.entity_id.endswith("_status_connector")
                                        and s.state not in ("unavailable", "unknown")
                                        and s.state.lower() in _OCPP_CAR_PRESENT):
                                    _LOGGER.debug(
                                        "Generic charger: %s=%s but %s=%s → car present",
                                        status_entity, state.state, s.entity_id, s.state,
                                    )
                                    plugged = True
                                    break
                        elif not plugged:
                            _LOGGER.debug(
                                "Generic charger status %s=%s is not a known unplugged state, treating as ready",
                                status_entity,
                                state.state,
                            )
                            plugged = True
                    _LOGGER.debug(
                        "Generic charger plugged_in check: %s state=%s → %s",
                        status_entity, state.state, plugged,
                    )
                    return plugged
                else:
                    _LOGGER.debug(
                        "Generic charger status entity %s not found, skipping plug detection",
                        status_entity,
                    )
                    return True

    # A physical Tesla VIN can have a specifically paired ESPHome BLE bridge
    # in BOTH mode. Prefer that direct local cable signal for this exact VIN
    # before consulting a stale/asleep Fleet row. If BLE cannot determine the
    # state (for example the bridge is unavailable), continue to Fleet/
    # Teslemetry below. Identity-safe mapping returns no prefix for ambiguous
    # multi-vehicle configurations, so another car's BLE state is never used.
    if vehicle_vin and not vehicle_vin.startswith("ble_"):
        for prefix in _configured_ble_prefixes(
            config_entry,
            vehicle_vin,
            hass=hass,
        ):
            plugged = _tesla_ble_plugged_in_status(hass, prefix)
            if plugged is not None:
                _LOGGER.debug(
                    "Tesla %s plug state from paired BLE %s: %s",
                    vehicle_vin[:8],
                    prefix,
                    plugged,
                )
                return plugged

    # Method 0: Teslemetry Bluetooth — check sensor.*_charging_state
    import re as _re
    for state in hass.states.async_all():
        match = _re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if match:
            candidate = match.group(1)
            if len(candidate) == 17 and candidate.isalnum():
                if hass.states.get(f"switch.{candidate}_charge") is not None:
                    if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
                        continue
                    cs = hass.states.get(f"sensor.{candidate}_charging_state")
                    if cs and cs.state not in ("unavailable", "unknown", "Disconnected", "None", None):
                        _LOGGER.debug(f"Teslemetry BT: vehicle plugged in (state={cs.state})")
                        return True

    # Method 1: Check Tesla Fleet/Teslemetry entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            if entity_id.startswith("binary_sensor.") and "charge_cable" in entity_id_lower:
                state = hass.states.get(entity_id)
                if state:
                    if state.state in ("unavailable", "unknown"):
                        # Car likely asleep — check location to determine if still plugged in
                        location = await get_ev_location(hass, config_entry, device_vin)
                        if location == "home":
                            _LOGGER.debug(f"Charge cable {entity_id} is {state.state} but car is home, treating as plugged in")
                            return True
                        elif location == "unknown":
                            # Both cable AND location unknown, no cached location either.
                            # Car fully asleep with no prior location data (e.g. first boot).
                            # Assume plugged in — missing a charge window is worse than a no-op.
                            _LOGGER.debug(
                                f"Charge cable {entity_id} is {state.state} and location unknown "
                                f"(car asleep, no cached location), assuming still plugged in"
                            )
                            return True
                        else:
                            # Cached or live location says car is away from home
                            _LOGGER.debug(
                                f"Charge cable {entity_id} is {state.state} and car at {location}, "
                                f"treating as unplugged"
                            )
                            if vehicle_vin is not None:
                                return False
                            continue
                    is_plugged = state.state == "on"
                    _LOGGER.debug(f"Found plugged in state from {entity_id} (VIN: {device_vin}): {is_plugged}")
                    if is_plugged or vehicle_vin is not None:
                        return is_plugged
                    continue

            elif entity_id.startswith("sensor.") and "_charging" in entity_id_lower and "charging_" not in entity_id_lower:
                state = hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    if state.state.lower() in ("charging", "complete", "stopped"):
                        _LOGGER.debug(f"EV plugged in (charging state: {state.state}, VIN: {device_vin})")
                        return True

    # Method 2 (fallback): Tesla BLE
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        ble_prefix = vehicle_vin[4:]
        plugged = _tesla_ble_plugged_in_status(hass, ble_prefix)
        if plugged is not None:
            return plugged
        _LOGGER.debug("Tesla BLE %s: could not determine plug status", ble_prefix)
        return False

    if vehicle_vin is None:
        # No specific vehicle — check ALL configured BLE prefixes.  In a
        # dual-car BLE setup (ble_car1,ble_car2) the old code silently used
        # only the first prefix, so if car1 was away and car2 plugged in at
        # home, this returned False incorrectly. Treat any-prefix-plugged-in
        # as "some vehicle is plugged in" for the no-VIN backward-compat path.
        for prefix in _configured_ble_prefixes(config_entry, None, hass=hass):
            if _tesla_ble_plugged_in_status(hass, prefix) is True:
                return True

    return False


async def is_ev_actively_charging(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None,
) -> bool:
    """Probe upstream charger/vehicle state to detect actual charge draw.

    Tesla starts charging on plug-in by default — when that happens without
    PowerSync issuing a start, the planner's per-vehicle `is_charging` flag
    stays False and the stop branch never fires. The same gap appears after
    an integration reload, which wipes the in-memory flag while the vehicle
    keeps charging. This helper queries Teslemetry BT, Tesla Fleet, and BLE
    entities directly so the stop branch can act on physical reality rather
    than PowerSync's bookkeeping.
    """
    from ..const import (
        CONF_EV_PROVIDER,
        EV_PROVIDER_BOTH,
    )
    from homeassistant.helpers import entity_registry as er, device_registry as dr
    from .loadpoint_status import charging_state_plugged_status
    import re as _re

    # Method 0: Teslemetry Bluetooth — sensor.{prefix}_charging_state
    for state in hass.states.async_all():
        match = _re.match(r"sensor\.(\w+)_charging_state$", state.entity_id)
        if not match:
            continue
        candidate = match.group(1)
        if len(candidate) != 17 or not candidate.isalnum():
            continue
        if hass.states.get(f"switch.{candidate}_charge") is None:
            continue
        if vehicle_vin is not None and candidate.upper() != vehicle_vin.upper():
            continue
        if state.state and state.state.lower() == "charging":
            return True
        charge_state_known = charging_state_plugged_status(state.state) is not None
        for suffix in ("_charger_power", "_charge_power"):
            power_state = hass.states.get(f"sensor.{candidate}{suffix}")
            power_w = _state_power_w(power_state)
            if power_w is not None and power_w > 100 and (
                not charge_state_known
                or power_w >= MIN_CHARGING_POWER_KW * 1000
            ):
                _LOGGER.debug(
                    "EV active charging inferred from %s=%sW",
                    power_state.entity_id,
                    power_w,
                )
                return True

    # Method 1: Tesla Fleet/Teslemetry — sensor.{vehicle}_charging == "Charging"
    # (binary_sensor.*_charger is plug-state, not charge-state, so we ignore it)
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue
        charge_state_known = False
        charging_state_active = False
        maximum_power_w = 0.0
        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue
            eid = entity.entity_id
            eid_lower = eid.lower()
            if (
                eid.startswith("sensor.")
                and "_charging" in eid_lower
                and "charging_" not in eid_lower
            ):
                s = hass.states.get(eid)
                if s and charging_state_plugged_status(s.state) is not None:
                    charge_state_known = True
                    if s.state.lower() == "charging":
                        charging_state_active = True
            if (
                eid.startswith("sensor.")
                and (
                    "charger_power" in eid_lower
                    or "charge_power" in eid_lower
                    or "charging_power" in eid_lower
                )
            ):
                s = hass.states.get(eid)
                power_w = _state_power_w(s)
                if power_w is not None and power_w > 100:
                    maximum_power_w = max(maximum_power_w, power_w)
        if charging_state_active:
            return True
        if maximum_power_w > 100 and (
            not charge_state_known
            or maximum_power_w >= MIN_CHARGING_POWER_KW * 1000
        ):
            _LOGGER.debug(
                "EV active charging inferred from Tesla device power=%sW",
                maximum_power_w,
            )
            return True

    # Method 2: Tesla BLE — switch.{prefix}_charger state
    config = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        # An explicit BLE loadpoint must probe that exact bridge only.
        ble_prefixes = [vehicle_vin[4:]]
    elif vehicle_vin:
        # A real Fleet VIN can use a BLE fallback only when the configured
        # provider is BOTH, and then only through an identity-safe VIN/prefix
        # association. Fleet-only (or an unknown VIN) must not probe stale
        # BLE switches belonging to another vehicle.
        ble_prefixes = (
            _configured_ble_prefixes(config_entry, vehicle_vin, hass=hass)
            if (
                config.get(CONF_EV_PROVIDER) == EV_PROVIDER_BOTH
                and len(vehicle_vin) == 17
                and vehicle_vin.isalnum()
            )
            else []
        )
    else:
        # Preserve anonymous backward compatibility: any configured BLE
        # vehicle may satisfy the aggregate probe.
        ble_prefixes = _configured_ble_prefixes(config_entry, None, hass=hass)
    for prefix in ble_prefixes:
        s = hass.states.get(f"switch.{prefix}_charger")
        if s and s.state == "on":
            return True
        for suffix in ("_charge_power", "_charger_power"):
            power_state = hass.states.get(f"sensor.{prefix}{suffix}")
            power_w = _state_power_w(power_state)
            if power_w is not None and power_w > 100:
                _LOGGER.debug(
                    "EV active charging inferred from %s=%sW",
                    power_state.entity_id,
                    power_w,
                )
                return True

    return False


async def get_ev_battery_level(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None
) -> Optional[float]:
    """
    Get EV battery level (SOC) from Home Assistant entities.

    Args:
        hass: Home Assistant instance
        config_entry: Config entry
        vehicle_vin: Optional VIN to check specific vehicle

    Returns:
        Battery level as percentage (0-100), or None if not found
    """
    from ..const import (
        DOMAIN,
        CONF_TESLA_BLE_ENTITY_PREFIX,
        DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        CONF_GENERIC_CHARGER_ENABLED,
    )
    from .generic_charger_soc import resolve_generic_charger_soc, resolve_standalone_evac_soc
    from homeassistant.helpers import entity_registry as er, device_registry as dr

    ev_soc = resolve_standalone_evac_soc(hass, config_entry, vehicle_vin)
    if ev_soc is not None:
        return ev_soc

    # Generic charger — check configured SoC sensor
    if config_entry:
        opts = {**config_entry.data, **config_entry.options}
        if opts.get(CONF_GENERIC_CHARGER_ENABLED):
            level = resolve_generic_charger_soc(hass, opts)
            if level is not None:
                _LOGGER.debug("Generic charger SoC resolved: %.1f%%", level)
                return level

    # Method 1: Tesla BLE
    if vehicle_vin and vehicle_vin.startswith("ble_"):
        # Vehicle-specific BLE — extract prefix from BLE identifier
        ble_prefix = vehicle_vin[4:]
        ble_battery_entity = f"sensor.{ble_prefix}_battery_level"
        ble_state = hass.states.get(ble_battery_entity)
        if ble_state and ble_state.state not in ("unavailable", "unknown", "None", None):
            try:
                return float(ble_state.state)
            except (ValueError, TypeError):
                pass
        return None  # BLE vehicle but no data — don't fall through to Fleet API

    if vehicle_vin is None:
        config = dict(config_entry.options) if config_entry else {}
        raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
        # Scan ALL configured BLE prefixes rather than only the first. Return
        # the first prefix that has a valid reading. In a dual-car BLE setup
        # with no explicit vehicle_vin, this no longer silently reports only
        # the first car's SOC.
        for prefix in (p.strip() for p in raw_prefix.split(",") if p.strip()):
            ble_battery_entity = f"sensor.{prefix}_battery_level"
            ble_state = hass.states.get(ble_battery_entity)
            if ble_state and ble_state.state not in ("unavailable", "unknown", "None", None):
                try:
                    return float(ble_state.state)
                except (ValueError, TypeError):
                    continue

    # Method 2: Check Tesla Fleet/Teslemetry entities
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
        # If specific VIN requested, skip other vehicles
        if vehicle_vin is not None and device_vin != vehicle_vin:
            continue

        for entity in entity_registry.entities.values():
            if entity.device_id != device.id:
                continue

            entity_id = entity.entity_id
            entity_id_lower = entity_id.lower()

            # Look for battery level sensor
            if entity_id.startswith("sensor.") and (
                "battery_level" in entity_id_lower or
                "battery" in entity_id_lower and "level" in entity_id_lower or
                "state_of_charge" in entity_id_lower or
                "_soc" in entity_id_lower
            ):
                state = hass.states.get(entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    try:
                        battery_level = float(state.state)
                        _LOGGER.debug(f"Found EV battery level from {entity_id} (VIN: {device_vin}): {battery_level}%")
                        return battery_level
                    except (ValueError, TypeError):
                        continue

    return None


class LoadProfileEstimator:
    """Estimates household load based on historical patterns."""

    # Default load profile (kW) by hour for weekday
    DEFAULT_WEEKDAY_PROFILE = [
        0.4, 0.3, 0.3, 0.3, 0.3, 0.4,  # 00:00-05:59 (night, low)
        0.8, 1.2, 1.0, 0.6, 0.5, 0.5,  # 06:00-11:59 (morning peak, then low)
        0.5, 0.5, 0.6, 0.7, 0.8, 1.5,  # 12:00-17:59 (afternoon, evening peak starts)
        2.0, 1.8, 1.2, 0.8, 0.6, 0.5,  # 18:00-23:59 (evening peak, then declining)
    ]

    # Weekend profile (slightly different pattern)
    DEFAULT_WEEKEND_PROFILE = [
        0.4, 0.3, 0.3, 0.3, 0.3, 0.3,  # 00:00-05:59 (night)
        0.5, 0.7, 1.0, 1.2, 1.0, 0.8,  # 06:00-11:59 (later wake, higher morning)
        0.7, 0.6, 0.6, 0.7, 0.8, 1.2,  # 12:00-17:59 (more activity)
        1.5, 1.4, 1.0, 0.8, 0.6, 0.5,  # 18:00-23:59 (earlier evening decline)
    ]

    def __init__(self, hass, config_entry=None):
        """Initialize the estimator.

        Args:
            hass: Home Assistant instance
        """
        self.hass = hass
        self.config_entry = config_entry
        self._load_history: Dict[str, List[float]] = {}
        self._last_history_update: Optional[datetime] = None

    async def get_typical_load_profile(self, day_type: str = "weekday") -> List[float]:
        """
        Get 24-hour load profile in kW based on historical data.

        Args:
            day_type: "weekday" or "weekend"

        Returns:
            List of 24 hourly load values in kW
        """
        # Try to get from history first
        if self._load_history.get(day_type):
            return self._load_history[day_type]

        # Fall back to defaults
        if day_type == "weekend":
            return self.DEFAULT_WEEKEND_PROFILE.copy()
        return self.DEFAULT_WEEKDAY_PROFILE.copy()

    async def update_from_history(self, days: int = 14) -> None:
        """
        Update load profiles from Home Assistant history.

        Args:
            days: Number of days of history to analyze
        """
        try:
            # Check if we've updated recently
            if self._last_history_update:
                if (datetime.now() - self._last_history_update).total_seconds() < 3600:
                    return  # Updated within last hour

            sensor_ids = self.hass.states.async_entity_ids("sensor")
            home_id = "sensor.power_sync_home_load"
            if self.config_entry is not None:
                from homeassistant.helpers import entity_registry as er

                registry = er.async_get(self.hass)
                lookup = getattr(registry, "async_get_entity_id", None)
                if callable(lookup):
                    home_id = lookup("sensor", DOMAIN, f"{self.config_entry.entry_id}_home_load")
            candidates = [home_id] if home_id in sensor_ids else []
            fallback = next(
                (entity_id for entity_id in sensor_ids
                 if "load_power" in entity_id.lower() or "home_power" in entity_id.lower()),
                None,
            )
            if fallback and fallback not in candidates:
                candidates.append(fallback)
            if not candidates:
                _LOGGER.debug("No load power entity found for profile estimation")
                return

            # Query history
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.history import get_significant_states

            start_time = datetime.now() - timedelta(days=days)
            end_time = datetime.now()

            recorder = get_instance(self.hass)
            if not recorder:
                return

            # Get historical states
            history = await recorder.async_add_executor_job(
                get_significant_states,
                self.hass,
                start_time,
                end_time,
                candidates,
            )

            load_entity = next(
                (entity_id for entity_id in candidates
                 if any(_state_power_w(row) is not None for row in (history or {}).get(entity_id, ()))),
                None,
            )
            if load_entity is None:
                return

            # Group by hour and day type
            weekday_hours: Dict[int, List[float]] = {h: [] for h in range(24)}
            weekend_hours: Dict[int, List[float]] = {h: [] for h in range(24)}

            for state in history[load_entity]:
                if state.state in ("unknown", "unavailable"):
                    continue
                try:
                    power_w = _state_power_w(state)
                    if power_w is None:
                        continue
                    power_kw = power_w / 1000
                    local_last_updated = dt_util.as_local(state.last_updated)
                    hour = local_last_updated.hour
                    is_weekend = local_last_updated.weekday() >= 5

                    if is_weekend:
                        weekend_hours[hour].append(power_kw)
                    else:
                        weekday_hours[hour].append(power_kw)
                except (ValueError, TypeError):
                    continue

            # Calculate median for each hour
            weekday_profile = []
            weekend_profile = []

            for hour in range(24):
                if weekday_hours[hour]:
                    weekday_profile.append(statistics.median(weekday_hours[hour]))
                else:
                    weekday_profile.append(self.DEFAULT_WEEKDAY_PROFILE[hour])

                if weekend_hours[hour]:
                    weekend_profile.append(statistics.median(weekend_hours[hour]))
                else:
                    weekend_profile.append(self.DEFAULT_WEEKEND_PROFILE[hour])

            self._load_history["weekday"] = weekday_profile
            self._load_history["weekend"] = weekend_profile
            self._last_history_update = datetime.now()

            _LOGGER.info(f"Updated load profiles from {days} days of history")

        except Exception as e:
            _LOGGER.debug(f"Could not update load profiles from history: {e}")

    def estimate_load_at_hour(self, target_hour: datetime) -> Tuple[float, float]:
        """
        Estimate load at a specific hour.

        Args:
            target_hour: The datetime to estimate for

        Returns:
            Tuple of (estimated_load_kw, confidence)
        """
        is_weekend = target_hour.weekday() >= 5
        day_type = "weekend" if is_weekend else "weekday"
        hour = target_hour.hour

        if day_type in self._load_history:
            profile = self._load_history[day_type]
            confidence = 0.8  # Higher confidence with historical data
        else:
            profile = self.DEFAULT_WEEKEND_PROFILE if is_weekend else self.DEFAULT_WEEKDAY_PROFILE
            confidence = 0.5  # Lower confidence with defaults

        return profile[hour], confidence


class SolarForecaster:
    """Gets solar production forecast from Solcast or estimates."""

    def __init__(self, hass, config_entry=None):
        """Initialize the forecaster.

        Args:
            hass: Home Assistant instance
            config_entry: Optional PowerSync config entry with provider settings
        """
        self.hass = hass
        self.config_entry = config_entry

    def _option(self, key: str, default: Any) -> Any:
        if not self.config_entry:
            return default
        return self.config_entry.options.get(
            key,
            self.config_entry.data.get(key, default),
        )

    async def get_solar_forecast(self, hours: int = 24) -> List[Dict[str, Any]]:
        """
        Get hourly solar forecast.

        Uses the configured provider preference, then falls back to simple estimation.

        Args:
            hours: Number of hours to forecast

        Returns:
            List of dicts with hour, pv_estimate_kw, confidence
        """
        provider = self._option(
            CONF_SOLAR_FORECAST_PROVIDER,
            DEFAULT_SOLAR_FORECAST_PROVIDER,
        )
        if provider not in SOLAR_FORECAST_PROVIDERS:
            provider = DEFAULT_SOLAR_FORECAST_PROVIDER
        shared_forecaster = SharedSolarForecaster(
            self.hass,
            interval_minutes=30,
            estimate_type=self._option(
                CONF_SOLCAST_ESTIMATE_TYPE,
                DEFAULT_SOLCAST_ESTIMATE_TYPE,
            ),
            provider_preference=provider,
        )
        start_time = dt_util.now()
        interval_forecast = await shared_forecaster.get_forecast(
            horizon_hours=hours,
            start_time=start_time,
        )
        if shared_forecaster.last_forecast_source:
            confidence = (
                0.7
                if shared_forecaster.last_forecast_source
                == SOLAR_FORECAST_PROVIDER_OPEN_METEO
                else 0.8
            )
            result = []
            intervals_per_hour = max(1, 60 // shared_forecaster.interval_minutes)
            for hour_idx in range(hours):
                start = hour_idx * intervals_per_hour
                values = interval_forecast[start:start + intervals_per_hour]
                avg_kw = sum(values) / len(values) / 1000 if values else 0.0
                result.append({
                    "hour": (start_time + timedelta(hours=hour_idx)).isoformat(),
                    "pv_estimate_kw": avg_kw,
                    "confidence": confidence,
                    "source": shared_forecaster.last_forecast_source,
                })
            return result

        # Fall back to simple estimation
        return await self._estimate_solar(hours)

    async def _get_solcast_forecast(self, hours: int) -> Optional[List[Dict[str, Any]]]:
        """Get forecast from Solcast integration if available."""
        try:
            # Look for Solcast sensors - try multiple patterns
            solcast_entity = None
            solcast_patterns = ["solcast_pv_forecast", "solcast_forecast", "solcast"]

            for entity_id in self.hass.states.async_entity_ids("sensor"):
                entity_lower = entity_id.lower()
                for pattern in solcast_patterns:
                    if pattern in entity_lower and "forecast" in entity_lower:
                        solcast_entity = entity_id
                        _LOGGER.debug(f"Found Solcast entity: {entity_id}")
                        break
                if solcast_entity:
                    break

            if not solcast_entity:
                _LOGGER.debug("No Solcast forecast entity found")
                return None

            state = self.hass.states.get(solcast_entity)
            if not state or not state.attributes:
                _LOGGER.debug(f"Solcast entity {solcast_entity} has no state or attributes")
                return None

            # Solcast stores forecast in attributes - try multiple attribute names
            forecasts = state.attributes.get("forecasts", [])
            if not forecasts:
                forecasts = state.attributes.get("detailedForecast", [])
            if not forecasts:
                forecasts = state.attributes.get("forecast_today", [])
            if not forecasts:
                forecasts = state.attributes.get("detailed_forecast", [])

            if not forecasts:
                return None

            result = []
            now = _ha_local_now_naive()

            # Solcast provides 30-minute intervals, so we need 2x entries for hourly data
            # Aggregate into hourly buckets
            hourly_data = {}

            for entry in forecasts[:hours * 2]:  # Get 2x entries for 30-min intervals
                # Solcast format varies by integration version
                period_end = entry.get("period_end") or entry.get("period")
                pv_estimate = entry.get("pv_estimate") or entry.get("pv_estimate10") or 0

                if isinstance(period_end, str):
                    try:
                        period_dt = datetime.fromisoformat(period_end.replace("Z", "+00:00"))
                    except ValueError:
                        continue
                else:
                    period_dt = period_end

                # Round down to hour for aggregation
                hour_key = period_dt.replace(minute=0, second=0, microsecond=0)

                if hour_key not in hourly_data:
                    hourly_data[hour_key] = {"total_kw": 0, "count": 0}

                # pv_estimate is average kW during 30-min period
                # Sum the averages, we'll divide by count later
                hourly_data[hour_key]["total_kw"] += float(pv_estimate)
                hourly_data[hour_key]["count"] += 1

            # Convert to hourly averages
            for hour_dt, data in sorted(hourly_data.items())[:hours]:
                avg_kw = data["total_kw"] / data["count"] if data["count"] > 0 else 0
                result.append({
                    "hour": hour_dt.isoformat(),
                    "pv_estimate_kw": avg_kw,
                    "confidence": 0.8,  # Solcast is generally reliable
                })

            _LOGGER.debug(f"Got {len(result)} hours of Solcast forecast (aggregated from 30-min intervals)")
            return result if result else None

        except Exception as e:
            _LOGGER.debug(f"Could not get Solcast forecast: {e}")
            return None

    async def _estimate_solar(self, hours: int) -> List[Dict[str, Any]]:
        """
        Simple solar estimation based on time of day.

        Uses a bell curve centered on solar noon with seasonal adjustment.
        """
        result = []
        now = _ha_local_now_naive()

        # Get system size from current peak or estimate
        system_size_kw = await self._estimate_system_size()

        for h in range(hours):
            hour_dt = now + timedelta(hours=h)
            hour_of_day = hour_dt.hour

            # Simple bell curve for solar production
            # Peak around 12:00-13:00
            if 6 <= hour_of_day <= 18:
                # Normalize hour to 0-1 (6am = 0, 12pm = 0.5, 6pm = 1)
                normalized = (hour_of_day - 6) / 12
                # Bell curve: sin for smooth rise and fall
                import math
                production_factor = math.sin(normalized * math.pi)

                # Seasonal adjustment (simplified)
                month = hour_dt.month
                if month in (12, 1, 2):  # Summer in Australia
                    seasonal_factor = 1.0
                elif month in (6, 7, 8):  # Winter
                    seasonal_factor = 0.5
                else:  # Spring/Autumn
                    seasonal_factor = 0.75

                pv_estimate = system_size_kw * production_factor * seasonal_factor
            else:
                pv_estimate = 0

            result.append({
                "hour": hour_dt.isoformat(),
                "pv_estimate_kw": round(pv_estimate, 2),
                "confidence": 0.4,  # Low confidence for estimates
            })

        return result

    async def _estimate_system_size(self) -> float:
        """Estimate solar system size from current or peak production."""
        try:
            # Look for solar power sensor
            for entity_id in self.hass.states.async_entity_ids("sensor"):
                if "solar" in entity_id.lower() and "power" in entity_id.lower():
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unknown", "unavailable"):
                        try:
                            current_power_w = float(state.state)
                            # Estimate system size as ~1.5x current production
                            # (assumes we're not at peak)
                            return max(5.0, current_power_w / 1000 * 1.5)
                        except (ValueError, TypeError):
                            pass

            # Default to 6.6kW (common Australian system size)
            return 6.6

        except Exception:
            return 6.6


class SurplusForecaster:
    """Combines solar forecast with load estimation for surplus prediction."""

    def __init__(self, hass, config_entry=None):
        """Initialize the forecaster."""
        self.hass = hass
        self.config_entry = config_entry
        self.solar_forecaster = SolarForecaster(hass, config_entry)
        self.load_estimator = LoadProfileEstimator(hass, config_entry)

    @staticmethod
    def _planned_battery_preview(entry_data, config):
        """Read the current battery schedule, never feed it back into a solve."""
        coordinator = entry_data.get("optimization_coordinator")
        schedule = getattr(coordinator, "current_schedule", None)
        minutes = getattr(getattr(coordinator, "_config", None), "interval_minutes", None)
        updated = getattr(schedule, "last_updated", None)
        if (not getattr(coordinator, "_enabled", False) or type(minutes) is not int
                or not 0 < minutes <= 60 or not isinstance(updated, datetime) or updated.tzinfo is None):
            return None
        slot = timedelta(minutes=minutes)
        if not timedelta(0) <= dt_util.now() - updated <= 2 * slot:
            return None
        floor = get_solar_surplus_min_battery_soc(config) / 100
        readings = {}
        for action in getattr(schedule, "actions", None) or ():
            stamp = getattr(action, "timestamp", None)
            watts = getattr(action, "battery_charge_w", None)
            soc = getattr(action, "soc", None)
            if not isinstance(stamp, datetime) or stamp.tzinfo is None:
                continue
            stamp = stamp.astimezone(timezone.utc)
            valid = (isinstance(watts, (int, float)) and not isinstance(watts, bool) and 0 <= watts < math.inf
                     and isinstance(soc, (int, float)) and not isinstance(soc, bool) and floor <= soc <= 1)
            readings[stamp] = watts if valid and stamp not in readings else None
        times = sorted(readings)

        def planned_charge_kw(hour):
            start = _forecast_instant(hour.isoformat())
            index = bisect_right(times, start) - 1
            if index < 0 or times[index] + slot <= start:
                return None
            if index > 0 and times[index - 1] + slot > start:
                return None
            cursor = times[index]
            end = start + timedelta(hours=1)
            watt_seconds = 0.0
            while cursor < end:
                watts = readings.get(cursor)
                if watts is None or index >= len(times) or times[index] != cursor:
                    return None
                next_slot = cursor + slot
                covered_until = min(end, next_slot)
                index += 1
                if index < len(times) and times[index] < covered_until:
                    return None
                watt_seconds += watts * (covered_until - max(start, cursor)).total_seconds()
                cursor = next_slot
            return watt_seconds / 3_600_000

        return planned_charge_kw

    async def forecast_surplus(
        self,
        hours: int = 24,
        *,
        use_battery_plan: bool = False,
    ) -> List[SurplusForecast]:
        """Forecast available solar surplus after the configured reserves."""
        entry_id = getattr(self.config_entry, "entry_id", None)
        entry_data = self.hass.data.get(DOMAIN, {}).get(entry_id, {})
        config = get_stored_solar_surplus_config(entry_data)
        # Update load profiles if needed
        await self.load_estimator.update_from_history()

        # Get solar forecast
        solar_forecast = await self.solar_forecaster.get_solar_forecast(hours)
        planned_charge_kw = self._planned_battery_preview(entry_data, config) if use_battery_plan else None

        # Build surplus forecast
        forecasts = []
        now = _ha_local_now_naive()

        for i, solar_data in enumerate(solar_forecast):
            hour_dt = now + timedelta(hours=i)

            # Get solar estimate
            pv_kw = solar_data.get("pv_estimate_kw", 0)
            solar_confidence = solar_data.get("confidence", 0.5)

            # Get load estimate
            load_kw, load_confidence = self.load_estimator.estimate_load_at_hour(hour_dt)

            surplus_kw = forecast_ev_surplus_kw(
                pv_kw, load_kw, config,
                planned_battery_charge_kw=planned_charge_kw(hour_dt) if planned_charge_kw else None,
            )

            # Combined confidence
            confidence = (solar_confidence + load_confidence) / 2

            forecasts.append(SurplusForecast(
                hour=hour_dt.isoformat(),
                solar_kw=pv_kw,
                load_kw=load_kw,
                surplus_kw=round(surplus_kw, 2),
                confidence=round(confidence, 2),
            ))

        return forecasts


_smart_price_forecast_source = ContextVar("smart_price_forecast_source", default="unknown")
_smart_candidate_diagnostics: ContextVar[Optional[list[dict]]] = ContextVar(
    "smart_candidate_diagnostics", default=None
)


class PriceForecaster:
    """Gets electricity price forecasts."""

    def __init__(self, hass, config_entry):
        """Initialize the forecaster."""
        self.hass = hass
        self.config_entry = config_entry

    async def get_price_forecast(self, hours: int = 24) -> List[PriceForecast]:
        """
        Get hourly price forecast (provider-aware).

        For Amber/Flow Power: uses Amber API forecast
        For Globird: uses Tesla tariff TOU schedule
        Falls back to generic TOU estimation.

        Args:
            hours: Number of hours to forecast

        Returns:
            List of PriceForecast objects
        """
        from ..const import CONF_ELECTRICITY_PROVIDER
        _smart_price_forecast_source.set("unknown")

        # Get electricity provider
        electricity_provider = self.config_entry.options.get(
            CONF_ELECTRICITY_PROVIDER,
            self.config_entry.data.get(CONF_ELECTRICITY_PROVIDER, "amber")
        )

        # Amber/Flow Power: Use Amber API for dynamic wholesale pricing (changes every 5 mins)
        if electricity_provider in ("amber", "flow_power"):
            amber_forecast = await (
                self._get_weighted_amber_forecast(hours)
                if electricity_provider == "amber"
                else self._get_amber_forecast(hours)
            )
            if amber_forecast:
                _smart_price_forecast_source.set(
                    "amber_weighted" if electricity_provider == "amber" else "amber"
                )
                return amber_forecast

        # EPEX is a dynamic retail-price provider. A generic Australian TOU
        # estimate is not a safe substitute: it can authorise a grid window
        # precisely when the site's real EPEX price is at its peak.
        elif electricity_provider == "epex":
            epex_forecast = self._get_optimizer_price_forecast(hours)
            if epex_forecast:
                _smart_price_forecast_source.set("epex_optimizer")
                return epex_forecast
            _smart_price_forecast_source.set("unavailable")
            _LOGGER.warning(
                "EV price forecast: EPEX optimizer price coverage is unavailable; "
                "Smart Schedule will not create a grid-price plan"
            )
            return []

        # Globird/AEMO VPP: use the user's tariff schedule for normal prices.
        # AEMO VPP adds spike detection on top; it is not an AEMO spot-price feed.
        elif electricity_provider in ("agl", "globird", "aemo_vpp"):
            tariff_forecast = await self._get_tariff_forecast(hours)
            if tariff_forecast:
                _smart_price_forecast_source.set("site_tariff")
                return tariff_forecast

        # Try Sigenergy tariff if available (for Sigenergy users with Amber)
        sigenergy_forecast = await self._get_sigenergy_tariff_forecast(hours)
        if sigenergy_forecast:
            _smart_price_forecast_source.set("sigenergy_tariff")
            return sigenergy_forecast

        # The site's own tariff schedule, whatever the provider. Gating this
        # on a five-provider list left every fixed/custom TOU site planning
        # against the generic curve below -- including every WA site, which
        # cannot select a NEM retailer at all and can only be configured as
        # "other". The EV was then scheduled against prices the site does not
        # pay, so a real cheap window looked expensive and vice versa.
        tariff_forecast = await self._get_tariff_forecast(hours)
        if tariff_forecast:
            _smart_price_forecast_source.set("site_tariff")
            return tariff_forecast

        # Fall back to TOU estimation. This is a generic guess, not the site's
        # tariff; log it, because falling through silently is what kept the
        # gate above invisible.
        _LOGGER.warning(
            "EV price forecast: no tariff schedule available for provider "
            "'%s'; planning against a generic time-of-use estimate, which may "
            "not match your actual rates",
            electricity_provider,
        )
        _smart_price_forecast_source.set("generic_tou")
        return await self._estimate_tou_prices(hours)

    def _get_optimizer_price_forecast(
        self, hours: int
    ) -> Optional[List[PriceForecast]]:
        """Return real, timestamp-aligned optimizer import prices.

        The optimizer owns the normalized retail EPEX schedule in dollars per
        kWh. Do not pad a short prefix or invent a replacement curve: an absent
        real interval must remain unavailable to Smart Schedule.
        """
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id, {}
        )
        coordinator = entry_data.get("optimization_coordinator")
        if (getattr(coordinator, "enabled", None) is False
                or getattr(coordinator, "last_update_success", None) is False):
            return None
        data = getattr(coordinator, "data", None)
        if not isinstance(data, dict) or data.get("optimization_status") == "stale":
            return None
        schedule = data.get("schedule")
        if not isinstance(schedule, dict):
            return None
        timestamps = schedule.get("timestamps")
        import_prices = schedule.get("import_price")
        export_prices = schedule.get("export_price")
        if (
            not isinstance(timestamps, (list, tuple))
            or not isinstance(import_prices, (list, tuple))
            or not timestamps
            or not import_prices
            or len(import_prices) > len(timestamps)
        ):
            return None

        forecasts: List[PriceForecast] = []
        previous: Optional[datetime] = None
        now = _ha_local_now_naive()
        horizon_end = now + timedelta(hours=hours)
        for index, raw_timestamp in enumerate(timestamps[: len(import_prices)]):
            try:
                timestamp = _as_ha_local_naive(
                    datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
                )
                import_cents = float(import_prices[index]) * 100.0
            except (TypeError, ValueError, OverflowError):
                return None
            if (
                not math.isfinite(import_cents)
                or previous is not None and timestamp <= previous
            ):
                return None
            previous = timestamp
            # Keep the active interval even when it began before ``now``: the
            # planner bounds it to the remaining fraction of the slot. Older
            # elapsed intervals are subsequently discarded by that same
            # bounded-window check.
            if timestamp >= horizon_end:
                continue
            export_cents = 0.0
            if isinstance(export_prices, (list, tuple)) and index < len(export_prices):
                try:
                    export_cents = float(export_prices[index]) * 100.0
                except (TypeError, ValueError, OverflowError):
                    return None
                if not math.isfinite(export_cents):
                    return None
            forecasts.append(
                PriceForecast(
                    hour=timestamp.isoformat(),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period="epex",
                )
            )
        return forecasts or None

    async def _get_weighted_amber_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Aggregate Amber intervals over actual local hours, independently per channel."""
        from ..const import CONF_AMBER_API_TOKEN

        if not self.config_entry.data.get(CONF_AMBER_API_TOKEN):
            return None
        entry = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry.get("amber_coordinator")
        data = getattr(coordinator, "data", None)
        if not isinstance(data, dict) or not data.get("forecast"):
            return None

        now_local = dt_util.now()
        if now_local.tzinfo is None:
            now_local = dt_util.as_local(now_local)
        now = now_local.astimezone(timezone.utc)

        def timestamp(value):
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=now_local.tzinfo)
            return parsed.astimezone(timezone.utc)

        # Records with no known duration are not evidence of an hourly price.
        # In particular startTime-only synthetic fixtures cannot be expanded.
        intervals = {"general": set(), "feedIn": set()}
        invalid_intervals = 0
        for row in data["forecast"]:
            if not isinstance(row, dict):
                continue
            channel = row.get("channelType", "general")
            if channel not in intervals:
                continue
            start = end = None
            try:
                start = timestamp(row["startTime"])
                end = timestamp(row["endTime"])
                if end <= start:
                    start = end = None
                else:
                    # Amber's explicit starts can be one second after the
                    # nominal interval boundary; only adjust that convention.
                    try:
                        duration = row["duration"]
                        if isinstance(duration, bool):
                            raise ValueError("invalid interval duration")
                        duration = float(duration)
                        if not math.isfinite(duration) or duration <= 0:
                            raise ValueError("invalid interval duration")
                        nominal_start = end - timedelta(minutes=duration)
                        if start == nominal_start + timedelta(seconds=1):
                            start = nominal_start
                    except (KeyError, TypeError, ValueError, OverflowError):
                        pass
            except (KeyError, TypeError, ValueError, OverflowError):
                start = end = None
            if start is None:
                try:
                    end = timestamp(row["nemTime"])
                    duration = float(row["duration"])
                    if not math.isfinite(duration) or duration <= 0:
                        raise ValueError("invalid interval duration")
                    start = end - timedelta(minutes=duration)
                except (KeyError, TypeError, ValueError, OverflowError):
                    invalid_intervals += 1
                    continue
            try:
                raw_price = row["perKwh"]
                if isinstance(raw_price, bool):
                    raise ValueError("boolean is not a price")
                price = float(raw_price)
                if not math.isfinite(price):
                    price = None
                elif channel == "feedIn":
                    # Amber reports cost to the customer; Smart Schedule
                    # compares export earnings as the solar opportunity cost.
                    price = -price
            except (KeyError, TypeError, ValueError, OverflowError):
                price = None
            intervals[channel].add((start, end, price))

        if invalid_intervals:
            _LOGGER.warning(
                "Amber EV forecast ignored %d records without valid interval bounds",
                invalid_intervals,
            )
        usable = [record for records in intervals.values() for record in records
                  if record[2] is not None and record[1] > now]
        if not usable or hours <= 0:
            return None

        def hour_start(instant):
            local = dt_util.as_local(instant)
            return local.replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)

        first = hour_start(max(now, min(record[0] for record in usable)))
        last = max(record[1] for record in usable)
        buckets = []
        missing_coverage = {}
        cursor = first
        while cursor < last and len(buckets) < hours:
            local = dt_util.as_local(cursor)
            # Advancing in absolute time preserves both occurrences of a DST fold.
            end = cursor + timedelta(hours=1)
            required_start = max(cursor, now)
            values = []
            for channel, default in (("general", 30.0), ("feedIn", 8.0)):
                pieces = sorted(
                    ((max(start, required_start), min(stop, end), price)
                     for start, stop, price in intervals[channel]
                     if start < end and stop > required_start),
                    key=lambda piece: (piece[0], piece[1]),
                )
                covered = required_start
                weighted = 0.0
                valid = True
                for start, stop, price in pieces:
                    if start != covered or price is None:
                        valid = False
                        break
                    weighted += (stop - start).total_seconds() * price
                    covered = stop
                if not valid or covered != end:
                    if channel not in missing_coverage:
                        missing_coverage[channel] = [0, local, default]
                    missing_coverage[channel][0] += 1
                    values.append(default)
                else:
                    values.append(weighted / (end - required_start).total_seconds())
            buckets.append((local, values))
            cursor = end

        for channel, (count, first_local, default) in missing_coverage.items():
            _LOGGER.warning(
                "Amber EV forecast %s has missing, invalid or overlapping coverage in %d hours; first %s; using %.0fc default",
                channel, count, first_local.isoformat(), default,
            )

        forecasts = []
        for local, (import_cents, export_cents) in buckets:
            forecasts.append(PriceForecast(
                hour=_local_forecast_stamp(local),
                import_cents=import_cents,
                export_cents=export_cents,
                period="offpeak" if import_cents < 15 else "peak" if import_cents > 35 else "shoulder",
            ))
        return forecasts or None

    async def _get_amber_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from Amber coordinator data."""
        try:
            from ..const import DOMAIN, CONF_AMBER_API_TOKEN

            # Check if Amber is configured
            amber_token = self.config_entry.data.get(CONF_AMBER_API_TOKEN)
            if not amber_token:
                return None

            # Get forecast from amber_coordinator
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            amber_coordinator = entry_data.get("amber_coordinator")

            if not amber_coordinator or not amber_coordinator.data:
                _LOGGER.debug("No Amber coordinator data available")
                return None

            # Get forecast data from coordinator (Amber API format)
            forecast_data = amber_coordinator.data.get("forecast", [])
            if not forecast_data:
                _LOGGER.debug("No forecast data in Amber coordinator")
                return None

            # Parse Amber forecast into our format
            # Group by hour and separate import/export prices
            hourly_prices = {}
            now = _ha_local_now_naive()

            for price_item in forecast_data:
                # Parse the NEM time
                nem_time = price_item.get("nemTime") or price_item.get("startTime")
                if not nem_time:
                    continue

                try:
                    # Parse ISO format time. Keep an absolute grouping key for
                    # aware timestamps so the repeated local hour at the end of
                    # daylight saving is not collapsed.
                    if "T" not in nem_time:
                        continue

                    parsed_dt = datetime.fromisoformat(
                        nem_time.replace("Z", "+00:00")
                    )
                    local_aware = None
                    if parsed_dt.tzinfo is not None:
                        try:
                            local_aware = dt_util.as_local(parsed_dt)
                        except Exception:
                            local_aware = parsed_dt.astimezone()
                    hour_dt = _as_ha_local_naive(parsed_dt).replace(
                        minute=0,
                        second=0,
                        microsecond=0,
                    )
                    if parsed_dt.tzinfo is not None:
                        absolute_hour = parsed_dt.astimezone(timezone.utc).replace(
                            minute=0,
                            second=0,
                            microsecond=0,
                        )
                        hour_key = absolute_hour.isoformat()
                        sort_dt = absolute_hour.replace(tzinfo=None)
                    else:
                        hour_key = hour_dt.isoformat()
                        sort_dt = hour_dt

                    if hour_key not in hourly_prices:
                        hourly_prices[hour_key] = {
                            "import": None,
                            "export": None,
                            "hour_dt": hour_dt,
                            "sort_dt": sort_dt,
                            "aware_hour": (
                                local_aware.replace(
                                    minute=0,
                                    second=0,
                                    microsecond=0,
                                )
                                if local_aware is not None
                                and local_aware.tzinfo is not None
                                else None
                            ),
                        }

                    channel = price_item.get("channelType", "general")
                    per_kwh = price_item.get("perKwh", 0)

                    if channel == "general":
                        # Use first price of the hour (or average if multiple)
                        if hourly_prices[hour_key]["import"] is None:
                            hourly_prices[hour_key]["import"] = per_kwh
                    elif channel == "feedIn":
                        if hourly_prices[hour_key]["export"] is None:
                            hourly_prices[hour_key]["export"] = per_kwh

                except Exception as e:
                    _LOGGER.debug(f"Error parsing forecast item: {e}")
                    continue

            # Convert to PriceForecast list, sorted by time
            forecasts = []
            sorted_hours = sorted(
                (
                    item
                    for item in hourly_prices.items()
                    if item[1]["hour_dt"] + timedelta(hours=1) > now
                ),
                key=lambda x: x[1]["sort_dt"],
            )

            local_hour_counts: dict[str, int] = {}
            for _, prices in sorted_hours:
                local_key = prices["hour_dt"].isoformat()
                local_hour_counts[local_key] = local_hour_counts.get(local_key, 0) + 1

            for hour_key, prices in sorted_hours[:hours]:
                import_cents = prices["import"] if prices["import"] is not None else 30
                export_cents = prices["export"] if prices["export"] is not None else 8
                hour_dt = prices["hour_dt"]

                # Determine period based on price
                if import_cents < 15:
                    period = "offpeak"
                elif import_cents > 35:
                    period = "peak"
                else:
                    period = "shoulder"

                local_key = hour_dt.isoformat()
                aware_hour = prices.get("aware_hour")
                display_hour = (
                    aware_hour.isoformat()
                    if local_hour_counts.get(local_key, 0) > 1
                    and aware_hour is not None
                    else local_key
                )

                forecasts.append(PriceForecast(
                    hour=display_hour,
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                _LOGGER.info(f"Got {len(forecasts)} hours of Amber price forecast")
                # Log a few sample prices for debugging
                if len(forecasts) >= 3:
                    _LOGGER.debug(
                        f"Sample prices: now={forecasts[0].import_cents:.1f}c, "
                        f"+1h={forecasts[1].import_cents:.1f}c, +2h={forecasts[2].import_cents:.1f}c"
                    )

            return forecasts if forecasts else None

        except Exception as e:
            _LOGGER.debug(f"Could not get Amber forecast: {e}")
            return None

    async def _get_tariff_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from tariff schedule (Tesla tariff or custom tariff for Globird users)."""
        try:
            from ..const import DOMAIN

            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            tariff_schedule = entry_data.get("tariff_schedule", {})

            # If no tariff_schedule, try custom_tariff from automation_store
            if not tariff_schedule:
                automation_store = entry_data.get("automation_store")
                if automation_store:
                    custom_tariff = automation_store.get_custom_tariff()
                    if custom_tariff:
                        # Convert custom_tariff to tariff_schedule format
                        from .. import convert_custom_tariff_to_schedule
                        from ..currency import currency_for_entry
                        tariff_schedule = convert_custom_tariff_to_schedule(
                            custom_tariff,
                            currency=currency_for_entry(self.config_entry, self.hass),
                        )
                        _LOGGER.debug(f"Using custom tariff for forecast: {custom_tariff.get('name')}")

            if not tariff_schedule:
                return None

            # Get rates and TOU schedule
            buy_rates = tariff_schedule.get("buy_rates", {})
            sell_rates = tariff_schedule.get("sell_rates", {})
            tou_periods = tariff_schedule.get("tou_periods", {})
            current_season = tariff_schedule.get("current_season", "Summer")

            if not buy_rates:
                _LOGGER.debug("No buy_rates in tariff schedule")
                return None

            _LOGGER.debug(f"Tariff forecast using rates: {buy_rates}, TOU periods: {list(tou_periods.keys())}")

            forecasts = []
            # TOU rates change on wall-clock boundaries. Anchoring every row
            # to the current minute shifts a real 10:00-14:00 free period to
            # e.g. 10:47-14:47 in the EV plan.
            now = _ha_local_now_naive().replace(
                minute=0,
                second=0,
                microsecond=0,
            )

            for hour_dt in _local_forecast_hours(now, hours):
                hour = hour_dt.hour
                dow = hour_dt.weekday()
                tesla_dow = (dow + 1) % 7  # Convert Python dow to Tesla dow (0=Sunday)

                # Find the TOU period for this hour using the actual schedule
                period_type = self._find_tou_period(tou_periods, hour, tesla_dow)

                # Get rate for this period - try exact match, then common variations
                import_rate = None
                for rate_key in [period_type, period_type.replace("_", ""), "ALL"]:
                    if rate_key in buy_rates:
                        import_rate = buy_rates[rate_key]
                        break

                if import_rate is None:
                    # Still not found - use first available rate
                    import_rate = next(iter(buy_rates.values()), 0.30)

                export_rate = None
                for rate_key in [period_type, period_type.replace("_", ""), "ALL"]:
                    if rate_key in sell_rates:
                        export_rate = sell_rates[rate_key]
                        break

                if export_rate is None:
                    export_rate = next(iter(sell_rates.values()), 0)

                # Convert to cents if in dollars (rates < 1 are likely $/kWh)
                import_cents = import_rate * 100 if import_rate < 1 else import_rate
                export_cents = export_rate * 100 if export_rate < 1 else export_rate

                # Determine display period name
                period_lower = period_type.lower()
                if "off" in period_lower or "super" in period_lower:
                    period = "offpeak"
                elif "on" in period_lower or "peak" in period_lower:
                    period = "peak"
                else:
                    period = "shoulder"

                forecasts.append(PriceForecast(
                    hour=_local_forecast_stamp(hour_dt),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                # Log sample prices for debugging
                _LOGGER.info(
                    f"Tariff forecast: {len(forecasts)} hours, "
                    f"prices: {forecasts[0].import_cents:.1f}c now, "
                    f"{forecasts[min(3, len(forecasts)-1)].import_cents:.1f}c in 3h, "
                    f"{forecasts[min(12, len(forecasts)-1)].import_cents:.1f}c in 12h"
                )

                # Log any free/cheap periods found
                free_periods = [(f.hour, f.import_cents, f.period) for f in forecasts if f.import_cents <= 0]
                cheap_periods = [(f.hour, f.import_cents, f.period) for f in forecasts if 0 < f.import_cents <= 10]
                if free_periods:
                    _LOGGER.info(f"⚡ Found {len(free_periods)} FREE periods (0c): {[f[0][11:16] for f in free_periods[:5]]}")
                if cheap_periods:
                    _LOGGER.info(f"💰 Found {len(cheap_periods)} cheap periods (≤10c): {[(f[0][11:16], f'{f[1]:.0f}c') for f in cheap_periods[:5]]}")

            return forecasts

        except Exception as e:
            _LOGGER.warning(f"Could not get tariff forecast: {e}")
            return None

    async def _get_sigenergy_tariff_forecast(self, hours: int) -> Optional[List[PriceForecast]]:
        """Get forecast from Sigenergy tariff schedule (for Sigenergy users with Amber).

        Sigenergy tariff is stored as list of 30-min slots:
        {"buy_prices": [{"timeRange": "10:00-10:30", "price": 25.0}, ...]}
        """
        try:
            from ..const import DOMAIN

            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            sigenergy_tariff = entry_data.get("sigenergy_tariff", {})

            if not sigenergy_tariff:
                return None

            buy_prices = sigenergy_tariff.get("buy_prices", [])
            sell_prices = sigenergy_tariff.get("sell_prices", [])

            if not buy_prices:
                return None

            # Convert time slot prices to dict for fast lookup
            # Format: {("10", "00"): 25.0, ("10", "30"): 28.0, ...}
            buy_price_map = {}
            sell_price_map = {}

            for slot in buy_prices:
                time_range = slot.get("timeRange", "")
                if "-" in time_range:
                    start_time = time_range.split("-")[0]
                    if ":" in start_time:
                        h, m = start_time.split(":")
                        buy_price_map[(h, m)] = slot.get("price", 30.0)

            for slot in sell_prices:
                time_range = slot.get("timeRange", "")
                if "-" in time_range:
                    start_time = time_range.split("-")[0]
                    if ":" in start_time:
                        h, m = start_time.split(":")
                        sell_price_map[(h, m)] = slot.get("price", 8.0)

            # Generate hourly forecasts
            forecasts = []
            now = _ha_local_now_naive()

            for hour_dt in _local_forecast_hours(now, hours):
                hour_str = f"{hour_dt.hour:02d}"

                # Get price for :00 slot (use as representative for the hour)
                import_cents = buy_price_map.get((hour_str, "00"), 30.0)
                export_cents = sell_price_map.get((hour_str, "00"), 8.0)

                # Also check :30 slot and use average if both exist
                import_30 = buy_price_map.get((hour_str, "30"))
                export_30 = sell_price_map.get((hour_str, "30"))
                if import_30 is not None:
                    import_cents = (import_cents + import_30) / 2
                if export_30 is not None:
                    export_cents = (export_cents + export_30) / 2

                # Determine period based on price
                if import_cents <= 0:
                    period = "super_offpeak"
                elif import_cents < 15:
                    period = "offpeak"
                elif import_cents > 35:
                    period = "peak"
                else:
                    period = "shoulder"

                forecasts.append(PriceForecast(
                    hour=_local_forecast_stamp(hour_dt),
                    import_cents=import_cents,
                    export_cents=export_cents,
                    period=period,
                ))

            if forecasts:
                _LOGGER.info(f"Got {len(forecasts)} hours of Sigenergy tariff forecast")

            return forecasts if forecasts else None

        except Exception as e:
            _LOGGER.warning(f"Could not get Sigenergy tariff forecast: {e}")
            return None

    def _find_tou_period(self, tou_periods: dict, hour: int, tesla_dow: int) -> str:
        """
        Find the TOU period for a given hour and day of week.

        Args:
            tou_periods: Dict of period_name -> list of time ranges
            hour: Hour of day (0-23)
            tesla_dow: Day of week in Tesla format (0=Sunday)

        Returns:
            Period name (e.g., 'ON_PEAK', 'OFF_PEAK', 'SUPER_OFF_PEAK')
        """
        # Check all defined periods — supports custom names like PEAK_1, PEAK_2.
        # SUPER_OFF_PEAK checked first, OFF_PEAK last as catch-all.
        sorted_priority = sorted(
            tou_periods.keys(),
            key=lambda n: (
                2 if n.startswith("OFF_PEAK") else
                0 if n.startswith("SUPER_OFF_PEAK") else 1
            ),
        )
        for period_name in sorted_priority:
            period_data = tou_periods[period_name]
            if isinstance(period_data, list):
                periods_list = period_data
            elif isinstance(period_data, dict):
                periods_list = period_data.get("periods", [])
            else:
                periods_list = []
            for period in periods_list:
                from_dow = period.get("fromDayOfWeek", 0)
                to_dow = period.get("toDayOfWeek", 6)
                from_hour = period.get("fromHour", 0)
                to_hour = period.get("toHour", 24)

                # Check day of week
                if from_dow <= tesla_dow <= to_dow:
                    # Check time - handle overnight periods (e.g., 21:00 to 10:00)
                    if from_hour <= to_hour:
                        # Normal period (e.g., 10:00 to 14:00)
                        if from_hour <= hour < to_hour:
                            _LOGGER.debug(
                                f"TOU match: hour={hour}, dow={tesla_dow} -> {period_name} "
                                f"(from_hour={from_hour}, to_hour={to_hour})"
                            )
                            return period_name
                    else:
                        # Overnight period (e.g., 21:00 to 10:00)
                        if hour >= from_hour or hour < to_hour:
                            return period_name

        # Default fallback - log when we fall back to ALL
        _LOGGER.debug(f"TOU fallback: hour={hour}, dow={tesla_dow} -> ALL (no match found)")
        return "ALL"

    async def _estimate_tou_prices(self, hours: int) -> List[PriceForecast]:
        """
        Estimate prices based on typical TOU tariff structure.

        Uses common Australian TOU patterns.
        """
        forecasts = []
        now = _ha_local_now_naive()

        # Typical TOU rates (cents/kWh)
        OFFPEAK_RATE = 15
        SHOULDER_RATE = 25
        PEAK_RATE = 45
        EXPORT_RATE = 8

        for hour_dt in _local_forecast_hours(now, hours):
            hour = hour_dt.hour
            is_weekend = hour_dt.weekday() >= 5

            # Determine period and rate
            if is_weekend:
                # Weekend: shoulder all day
                period = "shoulder"
                import_cents = SHOULDER_RATE
            elif 7 <= hour < 9 or 17 <= hour < 21:
                # Weekday peak
                period = "peak"
                import_cents = PEAK_RATE
            elif 21 <= hour or hour < 7:
                # Offpeak (night)
                period = "offpeak"
                import_cents = OFFPEAK_RATE
            else:
                # Shoulder (daytime)
                period = "shoulder"
                import_cents = SHOULDER_RATE

            forecasts.append(PriceForecast(
                hour=_local_forecast_stamp(hour_dt),
                import_cents=import_cents,
                export_cents=EXPORT_RATE,
                period=period,
            ))

        return forecasts


class ChargingPlanner:
    """
    Plans optimal EV charging windows based on forecasts.

    Considers:
    - Solar surplus forecast
    - Electricity prices
    - Vehicle departure time
    - Battery capacity and efficiency
    """

    # Charging efficiency (AC to DC)
    CHARGING_EFFICIENCY = 0.9

    def __init__(self, hass, config_entry, battery_schedule_getter=None, grid_capacity_kw: float = 7.4):
        """Initialize the planner.

        Args:
            hass: Home Assistant instance
            config_entry: Config entry for this integration
            battery_schedule_getter: Optional callback to get battery optimization schedule.
                                    Used to calculate available power for EV when battery
                                    is also charging (dynamic power sharing).
            grid_capacity_kw: Total grid import capacity in kW (default 7.4kW = 32A single phase)
        """
        self.hass = hass
        self.config_entry = config_entry
        self.surplus_forecaster = SurplusForecaster(hass, config_entry)
        self.price_forecaster = PriceForecaster(hass, config_entry)
        self._get_battery_schedule = battery_schedule_getter
        self._grid_capacity_kw = grid_capacity_kw

    async def _get_solar_surplus_config(self) -> dict:
        """Return the normalized Solar Surplus policy for this config entry."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        return get_stored_solar_surplus_config(entry_data)

    def _is_grid_charging_blocked_at(self, when: datetime) -> bool:
        """Return True if grid charging is blocked at `when` due to demand window.

        Honors the user's CONF_DEMAND_ALLOW_GRID_CHARGING override. Solar surplus
        is always allowed; this only filters grid-source charging options.
        """
        from ..const import DOMAIN, CONF_DEMAND_ALLOW_GRID_CHARGING
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        dc_coord = entry_data.get("demand_charge_coordinator")
        if not dc_coord or not dc_coord.enabled:
            return False
        allow_override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if allow_override:
            return False
        try:
            return dc_coord._is_in_peak_period(when)
        except Exception:
            return False

    def _demand_window_segments(self, start: datetime, end: datetime):
        """Split a local interval at demand boundaries and local midnight.

        Midnight matters because the coordinator's day filter can change there,
        even when the configured peak itself wraps overnight.
        """
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry_data.get("demand_charge_coordinator")
        boundaries = {start, end}
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING
        override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if coordinator and coordinator.enabled and not override:
            day = start.replace(hour=0, minute=0, second=0, microsecond=0)
            while day < end:
                if start < day < end:
                    boundaries.add(day)
                for value in (getattr(coordinator, "start_time", None),
                              getattr(coordinator, "end_time", None)):
                    if not isinstance(value, str):
                        continue
                    try:
                        parts = value.split(":")
                        boundary = day.replace(hour=int(parts[0]), minute=int(parts[1]))
                    except (AttributeError, ValueError, IndexError):
                        continue
                    if start < boundary < end:
                        boundaries.add(boundary)
                day += timedelta(days=1)
        points = sorted(boundaries)
        return [(left, right, self._is_grid_charging_blocked_at(left))
                for left, right in zip(points, points[1:])]

    def _planning_price_intervals(self, prices, reservations, *, now=None, departure=None,
                                  extra_boundaries=(), battery_power_schedule=None):
        """Split tariff intervals at local hours, demand and EV reservations."""
        zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
        local_minutes = set(range(0, 1440, 60))
        entry_data = getattr(getattr(self, "hass", None), "data", {}).get(DOMAIN, {})
        demand = entry_data.get(getattr(getattr(self, "config_entry", None), "entry_id", None), {}).get("demand_charge_coordinator")
        if demand is not None:
            for name in ("start_time", "end_time"):
                try:
                    hour, minute = map(int, getattr(demand, name).split(":")[:2])
                    if 0 <= hour < 24 and 0 <= minute < 60:
                        local_minutes.add(hour * 60 + minute)
                except (AttributeError, TypeError, ValueError):
                    continue

        cuts = set(extra_boundaries)
        if isinstance(reservations, _EVPowerReservations):
            cuts.update(reservations.times)
        if isinstance(battery_power_schedule, _BatteryPowerSchedule):
            cuts.update(battery_power_schedule.boundaries)
        days = set()
        source_intervals = []
        for index, price in enumerate(prices):
            try:
                start = _forecast_instant(price.hour)
                end = _forecast_interval_end(prices, index, start)
            except (TypeError, ValueError):
                continue
            if now is not None:
                bounds = _bounded_price_interval(prices, index, now, departure)
                if bounds is None:
                    continue
                start, end = bounds
            if end <= start:
                continue
            source_intervals.append((price, start, end))
            local_start = start.astimezone(zone)
            local_end = (end - timedelta(microseconds=1)).astimezone(zone)
            day = local_start.date()
            while day <= local_end.date():
                if day not in days:
                    days.add(day)
                    for minute in local_minutes:
                        wall = datetime.combine(day, dt_time(minute // 60, minute % 60))
                        for fold in (0, 1):
                            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                            if instant.astimezone(zone).replace(tzinfo=None) == wall:
                                cuts.add(instant)
                day += timedelta(days=1)
            if local_start.utcoffset() != local_end.utcoffset():
                instant = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
                while instant < end:
                    if instant.astimezone(zone).utcoffset() != local_start.utcoffset():
                        cuts.add(instant)
                        break
                    instant += timedelta(minutes=1)

        boundaries = sorted(cuts)
        result = []
        for price, start, end in source_intervals:
            first = bisect_right(boundaries, start)
            last = bisect_left(boundaries, end)
            if first == last and now is None:
                result.append(price)
                continue
            points = (start, *boundaries[first:last], end)
            for left, right in zip(points, points[1:]):
                result.append(replace(price, hour=left.isoformat(), end_time=right.isoformat()))
        return result

    def _solar_planning_intervals(self, forecast, following, reservations, now, departure,
                                  export_prices, battery_power_schedule):
        """Split a surplus estimate at tariff changes as well as capacity changes."""
        try:
            start = _forecast_instant(forecast.hour)
        except (TypeError, ValueError):
            return
        end = start + timedelta(hours=1)
        if following is not None:
            try:
                next_start = _forecast_instant(following.hour)
                if start < next_start < end:
                    end = next_start
            except (TypeError, ValueError):
                pass
        row = PriceForecast(start.isoformat(), 0.0, 0.0, "solar", end.isoformat())
        covering = [(left, right, rate) for left, right, rate in export_prices if left < end and start < right]
        for interval in self._planning_price_intervals(
            [row], reservations, now=now, departure=departure,
            extra_boundaries=(edge for left, right, _ in covering for edge in (left, right)),
            battery_power_schedule=battery_power_schedule,
        ):
            left = _forecast_instant(interval.hour)
            right = _forecast_instant(interval.end_time)
            export_value = next((rate for begin, stop, rate in covering if begin <= left < stop), None)
            yield left, right, export_value

    async def _get_battery_power_schedule(self, hours: int = 24) -> Dict[str, float]:
        """Get battery power usage per hour from optimizer schedule.

        Returns dict of {hour_iso: power_kw} for battery charging periods.
        This allows EV to use remaining grid capacity during shared charging windows.
        """
        try:
            schedule_getter = self._get_battery_schedule
            if schedule_getter is None:
                entry_data = self.hass.data.get(DOMAIN, {}).get(
                    self.config_entry.entry_id,
                    {},
                )
                optimization_coordinator = entry_data.get(
                    "optimization_coordinator"
                )
                current_schedule = getattr(
                    optimization_coordinator,
                    "current_schedule",
                    None,
                )
                if current_schedule is None:
                    return {}
                schedule_getter = lambda: getattr(current_schedule, "actions", None) or current_schedule.to_executor_schedule()

            schedule = schedule_getter()
            if hasattr(schedule, '__await__'):
                schedule = await schedule

            if not schedule:
                return {}

            battery_power = {}
            slots = {}

            for action in schedule:
                if isinstance(action, dict):
                    ts_str = action.get("timestamp")
                    action_type = action.get("action")
                    power_w = action.get("power_w", 0)
                    planned_w = action.get("battery_charge_w")
                else:
                    ts_str = getattr(action, "timestamp", None)
                    action_type = getattr(action, "action", None)
                    power_w = getattr(action, "power_w", 0)
                    planned_w = getattr(action, "battery_charge_w", None)

                if not ts_str:
                    continue

                # Parse timestamp and round to hour
                if isinstance(ts_str, str):
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                else:
                    ts = ts_str

                hour_key = _as_ha_local_naive(ts).replace(
                    minute=0,
                    second=0,
                    microsecond=0,
                ).isoformat()
                if action_type != "charge":
                    power_kw = 0.0
                elif (isinstance(planned_w, (int, float)) and not isinstance(planned_w, bool)
                        and math.isfinite(planned_w) and planned_w >= 0):
                    # Command power persists for the block even when the ESS
                    # has reached full. Reserve the actual planned allocation.
                    power_kw = planned_w / 1000
                else:
                    power_kw = power_w / 1000 if power_w > 100 else power_w  # Legacy W or kW
                if math.isfinite(power_kw) and power_kw >= 0:
                    instant = _forecast_instant(ts.isoformat())
                    slots[instant] = max(slots.get(instant, 0.0), power_kw)
                    if power_kw:
                        battery_power[hour_key] = max(battery_power.get(hour_key, 0.0), power_kw)

            return _BatteryPowerSchedule(battery_power, slots)

        except Exception as e:
            _LOGGER.debug(f"Error getting battery schedule: {e}")
            return {}

    def _get_grid_capacity_kw(self) -> float:
        """Return the configured site import limit used by EV power sharing."""
        from ..grid_import_limit import strict_zero_import_configured

        entry_data: dict[str, Any] = {}
        # Home Power is the runtime EV controller's configured site capacity,
        # so it is authoritative for Smart Schedule too. Otherwise a stale or
        # absent optimizer-only value can make concurrent battery charging
        # falsely remove a feasible free-grid EV slot from the displayed plan.
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id,
                {},
            )
            optimizer_config = getattr(entry_data.get("optimization_coordinator"), "_config", None)
            if strict_zero_import_configured(self.config_entry, optimizer_config):
                return 0.0
            automation_store = entry_data.get("automation_store")
            stored_data = getattr(automation_store, "_data", {}) or {}
            settings = stored_data.get("home_power_settings", {}) or {}
            if settings.get("phase_load_management_enabled"):
                from .ev_phase_allocator import normalize_home_power_settings, required_phases

                # Forecast the aggregate ceiling, not per-phase live delivery.
                # Do not fall back to unreserved grid capacity when the enabled
                # phase limit is invalid. The allocator remains authoritative.
                settings = normalize_home_power_settings(settings)
                try:
                    breaker = float(settings.get("max_grid_import_amps") or 0)
                    margin = settings["phase_current_safety_margin_amps"]
                    voltage = float(settings.get("default_voltage") or 240)
                except (TypeError, ValueError, OverflowError):
                    return 0.0
                if (not all(math.isfinite(v) for v in (breaker, margin, voltage))
                        or not 0 <= margin < breaker or voltage <= 0):
                    return 0.0
                return (breaker - margin) * voltage * len(required_phases(settings)) / 1000.0
            max_grid_import_amps = float(
                settings.get("max_grid_import_amps") or 0
            )
            if math.isfinite(max_grid_import_amps) and max_grid_import_amps > 0:
                phases = 3 if settings.get("phase_type") == "three" else 1
                voltage = float(settings.get("default_voltage") or 240)
                if math.isfinite(voltage) and voltage > 0:
                    return max_grid_import_amps * voltage * phases / 1000.0
        except (AttributeError, TypeError, ValueError):
            pass

        try:
            optimization_coordinator = entry_data.get("optimization_coordinator")
            optimization_config = getattr(
                optimization_coordinator,
                "_config",
                None,
            )
            max_grid_import_w = float(
                getattr(optimization_config, "max_grid_import_w", 0) or 0
            )
            if math.isfinite(max_grid_import_w) and max_grid_import_w > 0:
                return max_grid_import_w / 1000.0
        except (AttributeError, TypeError, ValueError):
            pass
        return self._grid_capacity_kw

    def _get_available_ev_power(
        self,
        hour: str,
        charger_max_kw: float,
        battery_power_schedule: Dict[str, float],
        solar_surplus_kw: float = 0,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        allow_grid_import: bool = True,
        interval_start: Optional[datetime] = None,
    ) -> float:
        """Calculate available power for EV charging at a given hour.

        Dynamic power sharing: EV gets remaining capacity after battery.
        During solar surplus, both can charge at full rate.

        Args:
            hour: Hour in ISO format
            charger_max_kw: Maximum EV charger power
            battery_power_schedule: Dict of hour -> battery charging power
            solar_surplus_kw: Available solar surplus (can exceed grid capacity)

        Returns:
            Available power for EV in kW
        """
        battery_power = _planned_battery_power_at(battery_power_schedule, hour, interval_start)
        reserved_ev_power = (
            reserved_ev_power_schedule.power_at(interval_start or datetime.fromisoformat(hour))
            if isinstance(reserved_ev_power_schedule, _EVPowerReservations)
            else (reserved_ev_power_schedule or {}).get(hour, 0)
        )
        grid_capacity_kw = self._get_grid_capacity_kw()

        if not allow_grid_import:
            # Solar Only must not turn unused grid headroom into forecast solar.
            # Keep the shared battery and other-EV reservations in the same
            # budget, then let the common charger-limit/quantization path below
            # enforce the physical minimum and current step.
            total_available = max(
                0,
                solar_surplus_kw - max(0, battery_power) - reserved_ev_power,
            )
        elif solar_surplus_kw > 0:
            # Solar surplus available - EV can use surplus + remaining grid
            # Solar powers both battery and EV, only grid import is limited
            grid_needed_by_battery = max(0, battery_power - solar_surplus_kw)
            available_grid = (
                grid_capacity_kw - grid_needed_by_battery - reserved_ev_power
            )
            available_solar = max(0, solar_surplus_kw - battery_power)
            total_available = available_grid + available_solar
        else:
            # No solar - share grid capacity with battery
            total_available = (
                grid_capacity_kw - battery_power - reserved_ev_power
            )

        # Clamp to charger limits and minimum charging threshold
        available = min(charger_max_kw, max(0, total_available))

        # Runtime charge-current controls use whole amps. Quantize the plan to
        # the same physical step so a fractional residual is not published as
        # executable power that the charger cannot actually request.
        if charging_power_step_kw and charging_power_step_kw > 0:
            available = (
                math.floor((available + 1e-9) / charging_power_step_kw)
                * charging_power_step_kw
            )

        # Use the vehicle's configured physical minimum when supplied. The
        # historical 1.4 kW fallback remains for compatibility callers.
        if available + 1e-9 < minimum_charging_power_kw:
            return 0

        return available

    def _standalone_battery_budget(self, consume_floor: float) -> tuple[float, float, bool]:
        """Bound a standalone battery forecast by a fresh ESS sample and its specs."""
        from ..const import (
            CONF_HARDWARE_BACKUP_RESERVE,
            CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
            CONF_OPTIMIZATION_MAX_DISCHARGE_W,
        )
        from .live_status import site_live_status

        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        cfg = getattr(coordinator, "_config", None)
        opts = {**self.config_entry.data, **self.config_entry.options}

        def positive(value) -> float:
            return float(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0.0

        capacity = positive(getattr(cfg, "battery_capacity_wh", None)) or positive(opts.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH))
        discharge = positive(getattr(cfg, "max_discharge_w", None)) or positive(opts.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W))
        read_reserve = getattr(coordinator, "_hardware_reserve_ratio", None)
        saved_reserve = positive(opts.get(CONF_HARDWARE_BACKUP_RESERVE))
        hardware_floor = max(positive(read_reserve() if callable(read_reserve) else None) * 100,
                             saved_reserve * 100 if saved_reserve < 1 else saved_reserve)
        floor = max(consume_floor, hardware_floor)
        live, _, _ = site_live_status(entry_data, dt_util.utcnow())
        soc = known_home_battery_soc(live or {})
        if soc is None:
            return 0.0, 0.0, False
        return max(0.0, soc - floor) * capacity / 100000.0, discharge / 1000.0, soc <= floor

    async def plan_charging(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        resolved_capacity: ResolvedEVBatteryCapacity,
        charger_power_kw: float = 7.0,
        priority: ChargingPriority = ChargingPriority.SOLAR_PREFERRED,
        max_grid_price_cents: Optional[float] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        standalone_no_grid: tuple[float, bool, bool] | None = None,
        preview: bool = False,
    ) -> ChargingPlan:
        """
        Create optimal charging plan.

        Args:
            vehicle_id: Vehicle identifier
            current_soc: Current state of charge (%)
            target_soc: Target state of charge (%)
            target_time: Optional deadline (must be charged by this time)
            resolved_capacity: Explicit shared capacity-resolution result
            charger_power_kw: Maximum charger power
            priority: Charging priority strategy

        Returns:
            ChargingPlan with optimal windows
        """
        if not isinstance(resolved_capacity, ResolvedEVBatteryCapacity):
            raise TypeError("resolved_capacity must be a ResolvedEVBatteryCapacity")
        battery_capacity_kwh = resolved_capacity.effective_battery_capacity_kwh

        # Calculate energy needed
        soc_delta = target_soc - current_soc
        if soc_delta <= 0:
            try:
                observer = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
                if observer is not None:
                    observer.emit('ev', {'event': 'smart_schedule_plan', 'plan_state': 'target_met',
                        'profile': vehicle_id, 'priority': priority.value, 'current_soc': current_soc,
                        'target_soc': target_soc, 'target_time': target_time.isoformat() if target_time else None,
                        'energy_needed_kwh': 0, 'can_meet_target': True})
            except Exception:
                _LOGGER.debug('Smart Schedule completion diagnostics unavailable', exc_info=True)
            return ChargingPlan(
                vehicle_id=vehicle_id,
                current_soc=current_soc,
                target_soc=target_soc,
                target_time=target_time.isoformat() if target_time else None,
                energy_needed_kwh=0,
                **resolved_capacity.to_dict(),
                can_meet_target=True,
                priority=priority.value,
                max_grid_price_cents=max_grid_price_cents,
            )

        energy_needed_kwh = (soc_delta / 100) * battery_capacity_kwh / self.CHARGING_EFFICIENCY

        # Calculate hours until deadline
        if target_time:
            now = _ha_local_now_naive()
            # Convert target_time to naive local time for comparison
            target_time_local = target_time
            if target_time.tzinfo is not None:
                try:
                    target_time_local = _as_ha_local_naive(target_time)
                except Exception:
                    target_time_local = target_time.replace(tzinfo=None)
            # Exact hours available until departure — ceil to include the partial final hour
            import math
            hours_available = max(1, math.ceil((target_time_local - now).total_seconds() / 3600))
            # Amber counts the partially elapsed first bucket. Count from its
            # beginning so the final partial bucket is included, also across DST.
            from ..const import CONF_ELECTRICITY_PROVIDER
            provider = self.config_entry.options.get(
                CONF_ELECTRICITY_PROVIDER,
                self.config_entry.data.get(CONF_ELECTRICITY_PROVIDER, "amber"),
            )
            if provider == "amber":
                zone = getattr(dt_util.now(), "tzinfo", None) or timezone.utc
                departure = (target_time.astimezone(zone) if target_time.tzinfo
                             else target_time.replace(tzinfo=zone))
                first_hour = dt_util.now().replace(minute=0, second=0, microsecond=0)
                hours_available = max(1, math.ceil((
                    departure.astimezone(timezone.utc) - first_hour.astimezone(timezone.utc)
                ).total_seconds() / 3600))
        else:
            hours_available = 24

        # Get forecasts. Diagnostic failure must never change planning behavior.
        try:
            forecast_options = {"use_battery_plan": True} if preview else {}
            surplus_forecast = await self.surplus_forecaster.forecast_surplus(hours_available, **forecast_options)
            _smart_price_forecast_source.set("unknown")
            price_forecast = await self.price_forecaster.get_price_forecast(hours_available)
            price_forecast_source = _smart_price_forecast_source.get()
        except Exception:
            try:
                observer = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
                if observer is not None:
                    observer.emit('ev', {'event': 'smart_schedule_plan', 'profile': vehicle_id,
                        'priority': priority.value, 'current_soc': current_soc, 'target_soc': target_soc,
                        'target_time': target_time.isoformat() if target_time else None,
                        'energy_needed_kwh': energy_needed_kwh, 'plan_state': 'forecast_error'})
            except Exception:
                _LOGGER.debug('Smart Schedule failure diagnostics unavailable', exc_info=True)
            raise

        # Get battery power schedule for dynamic power sharing
        # EV uses remaining grid capacity when battery is also charging
        # Both charge during cheap/solar periods - we just share the available power
        battery_power_schedule = await self._get_battery_power_schedule(hours_available)
        if battery_power_schedule:
            _LOGGER.debug(
                f"Battery charging in {len(battery_power_schedule)} hours - "
                f"EV will share grid capacity "
                f"(max {self._get_grid_capacity_kw():.1f}kW)"
            )

        # Reuse the existing strategy for normal plans and the permitted grid
        # remainder after the standalone battery floor.
        _smart_candidate_diagnostics.set(None)
        common: dict[str, Any] = dict(battery_power_schedule=battery_power_schedule,
                      reserved_ev_power_schedule=reserved_ev_power_schedule,
                      minimum_charging_power_kw=minimum_charging_power_kw,
                      charging_power_step_kw=charging_power_step_kw)

        async def by_priority(strategy, energy, start):
            args = (vehicle_id, current_soc, target_soc, target_time, energy,
                    charger_power_kw, surplus_forecast, price_forecast)
            if strategy == ChargingPriority.SOLAR_ONLY:
                return await self._plan_solar_only(*args, available_from=start, **common)
            if strategy == ChargingPriority.SOLAR_PREFERRED and target_time is not None:
                return await self._plan_solar_preferred(*args, available_from=start,
                    max_grid_price_cents=max_grid_price_cents, **common)
            if strategy in (ChargingPriority.COST_OPTIMIZED, ChargingPriority.SOLAR_PREFERRED):
                return await self._plan_cost_optimized(*args, available_from=start,
                    max_grid_price_cents=max_grid_price_cents, **common)
            return await self._plan_time_critical(*args, available_from=start, **common)

        if standalone_no_grid is None or priority == ChargingPriority.SOLAR_ONLY:
            plan = await by_priority(priority, energy_needed_kwh, available_from)
        else:
            floor, stop_at_floor, preserve = standalone_no_grid
            solar_plan = await by_priority(ChargingPriority.SOLAR_ONLY, energy_needed_kwh, available_from)
            budget, discharge_kw, at_floor = self._standalone_battery_budget(floor) if not preserve else (0., 0., False)
            after_solar = max(0., energy_needed_kwh - solar_plan.estimated_solar_kwh)
            solar_spans = [(_forecast_instant(w.start_time), _forecast_instant(w.end_time)) for w in solar_plan.windows]
            earliest = _planning_now_utc(available_from)
            deadline = _forecast_instant(target_time.isoformat()) if target_time else None
            grid_after_floor = not stop_at_floor and not preserve
            intervals = self._planning_price_intervals(
                price_forecast, reserved_ev_power_schedule, now=earliest, departure=target_time,
                extra_boundaries=tuple(edge for span in solar_spans for edge in span),
                battery_power_schedule=battery_power_schedule,
            )
            chronological = sorted(intervals, key=lambda p: _forecast_instant(p.hour))

            async def battery_then_grid(latest_first, battery_deadline):
                trial = replace(solar_plan, windows=list(solar_plan.windows))
                remaining, battery_left = after_solar, budget
                last_end = earliest
                next_start = battery_deadline
                last_battery_end = None
                order = reversed(chronological) if latest_first else chronological
                for interval in order:
                    if remaining <= 1e-9 or battery_left <= 1e-9 or discharge_kw <= 0:
                        break
                    start = _forecast_instant(interval.hour)
                    if not latest_first:
                        start = max(last_end, start)
                    if not interval.end_time:
                        continue
                    end = _forecast_instant(interval.end_time)
                    if latest_first:
                        end = min(next_start, end)
                    if end <= start or any(start < right and left < end for left, right in solar_spans):
                        continue
                    hour = _as_ha_local_naive(start).replace(minute=0, second=0, microsecond=0).isoformat()
                    available_kw = self._get_available_ev_power(
                        hour, charger_power_kw, battery_power_schedule, solar_surplus_kw=discharge_kw,
                        allow_grid_import=False, interval_start=start,
                        reserved_ev_power_schedule=reserved_ev_power_schedule,
                        minimum_charging_power_kw=minimum_charging_power_kw,
                        charging_power_step_kw=charging_power_step_kw,
                    )
                    if available_kw <= 0 or _planned_battery_power_at(battery_power_schedule, hour, start) > 0:
                        continue
                    energy = min(remaining, battery_left, available_kw * (end - start).total_seconds() / 3600)
                    duration = timedelta(hours=energy / available_kw)
                    if latest_first:
                        next_start = start = end - duration
                    else:
                        end = last_end = start + duration
                    display_start, display_end = _price_window_times(start, end, bool(interval.end_time))
                    trial.windows.append(PlannedChargingWindow(
                        display_start, display_end, "home_battery", available_kw, energy, 0., "home_battery",
                    ))
                    last_battery_end = max(last_battery_end or end, end)
                    battery_left -= energy
                    remaining -= energy

                floor_at = earliest if at_floor else last_battery_end if battery_left <= 1e-9 else None
                if floor_at is not None and grid_after_floor:
                    # Keep the normal tariff, reservation and site power rules
                    # for all energy after the physical battery budget is used.
                    trial.windows = [w for w in trial.windows if _forecast_instant(w.end_time) <= floor_at]
                    remaining = energy_needed_kwh - sum(w.estimated_energy_kwh for w in trial.windows)
                    if remaining > 1e-9:
                        after_floor = await by_priority(priority, remaining, floor_at)
                        trial.windows.extend(after_floor.windows)
                        trial.estimated_grid_kwh = after_floor.estimated_grid_kwh
                        trial.estimated_cost_cents = after_floor.estimated_cost_cents
                return trial

            needs_grid = grid_after_floor and after_solar > budget + 1e-9 and budget > 0
            battery_deadline = deadline
            if deadline is not None and needs_grid:
                grid_hours = (after_solar - budget) / max(charger_power_kw, 0.1) + 1.0
                battery_deadline = deadline - timedelta(hours=grid_hours)
            if battery_deadline is not None and battery_deadline > earliest:
                plan = await battery_then_grid(True, battery_deadline)
                if needs_grid and sum(w.estimated_energy_kwh for w in plan.windows) < energy_needed_kwh - 1e-6:
                    late_diagnostics = _smart_candidate_diagnostics.get()
                    early = await battery_then_grid(False, None)
                    if (sum(w.estimated_energy_kwh for w in early.windows)
                            > sum(w.estimated_energy_kwh for w in plan.windows) + 1e-6):
                        plan = early
                    else:
                        _smart_candidate_diagnostics.set(late_diagnostics)
            else:
                plan = await battery_then_grid(False, None)
            plan.windows.sort(key=lambda w: _forecast_instant(w.start_time))
            planned_kwh = sum(w.estimated_energy_kwh for w in plan.windows)
            plan.estimated_solar_kwh = sum(w.estimated_energy_kwh for w in plan.windows if w.source == "solar_surplus")
            plan.can_meet_target = planned_kwh >= 0.9 * energy_needed_kwh
            plan.warning = None if plan.can_meet_target else f"Permitted sources cover {planned_kwh:.1f} of {energy_needed_kwh:.1f} kWh"

        plan.battery_capacity_kwh = resolved_capacity.battery_capacity_kwh
        plan.effective_battery_capacity_kwh = (
            resolved_capacity.effective_battery_capacity_kwh
        )
        plan.battery_capacity_source = resolved_capacity.battery_capacity_source
        plan.priority = priority.value
        plan.max_grid_price_cents = max_grid_price_cents
        plan.available_from = available_from
        plan.charger_power_kw = charger_power_kw
        plan.charging_power_step_kw = charging_power_step_kw
        plan.standalone_no_grid = standalone_no_grid is not None
        try:
            observer = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                surplus_by_hour = {_forecast_hour_key(row.hour): row for row in surplus_forecast}
                candidates = []
                for row in price_forecast:
                    surplus = surplus_by_hour.get(_forecast_hour_key(row.hour))
                    candidates.append({
                        'hour': row.hour, 'import_cents': row.import_cents,
                        'export_cents': row.export_cents,
                        'solar_kw': getattr(surplus, 'solar_kw', None),
                        'load_kw': getattr(surplus, 'load_kw', None),
                        'surplus_kw': getattr(surplus, 'surplus_kw', None),
                    })
                price_hours = {_forecast_hour_key(row.hour) for row in price_forecast}
                for surplus in surplus_forecast:
                    if _forecast_hour_key(surplus.hour) not in price_hours:
                        candidates.append({'hour': surplus.hour, 'import_cents': None,
                            'export_cents': None, 'solar_kw': surplus.solar_kw,
                            'load_kw': surplus.load_kw, 'surplus_kw': surplus.surplus_kw})
                candidate_decisions = _smart_candidate_diagnostics.get()
                candidate_keys = ([_forecast_hour_key(str(row.get('hour') or '')) for row in candidate_decisions]
                                  if candidate_decisions is not None else [])
                expected_count = len(surplus_forecast if priority == ChargingPriority.SOLAR_ONLY else price_forecast)
                capture_complete = (len(candidate_keys) == expected_count and
                    len(candidate_keys) <= 1024 and len(candidates) <= 1024 and
                    all(key is not None for key in candidate_keys) and
                    len(set(candidate_keys)) == len(candidate_keys))
                from .actions import _current_decision_trace
                observer.emit('ev', {
                    'event': 'smart_schedule_plan', 'plan_state': 'complete', 'profile': vehicle_id,
                    'trace_id': _current_decision_trace(),
                    'price_forecast_source': price_forecast_source,
                    'priority': priority.value, 'target_time': plan.target_time,
                    'current_soc': current_soc, 'target_soc': target_soc,
                    'energy_needed_kwh': energy_needed_kwh, 'max_charge_kw': charger_power_kw,
                    'max_price_cents': max_grid_price_cents, 'can_meet_target': plan.can_meet_target,
                    'forecast_candidates': candidates,
                    'candidate_decisions': candidate_decisions,
                    'candidate_capture': ('not_recorded' if candidate_decisions is None else
                                          'complete' if capture_complete else 'partial'),
                    'planned_windows': [
                        {'start': w.start_time, 'end': w.end_time, 'source': w.source,
                         'power_kw': w.estimated_power_kw, 'energy_kwh': w.estimated_energy_kwh,
                         'price_cents': w.price_cents_kwh}
                        for w in plan.windows
                    ],
                })
        except Exception:
            _LOGGER.debug('Smart Schedule plan diagnostics unavailable', exc_info=True)
        return plan

    async def _plan_solar_only(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: Optional[List[PriceForecast]] = None,
        battery_power_schedule: Dict[str, float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """Plan charging using only solar surplus with dynamic power sharing."""
        windows = []
        energy_allocated = 0
        total_confidence = 0
        battery_power_schedule = battery_power_schedule or {}
        planning_now = _planning_now_utc(available_from)
        policy = await self._get_solar_surplus_config()
        export_prices = _export_price_intervals(price_forecast or ())
        diagnostic_rows = [{'hour': forecast.hour, 'solar_selected': False,
                            'solar_reason': 'not_considered'} for forecast in surplus_forecast]
        _smart_candidate_diagnostics.set(diagnostic_rows)
        for index, forecast in enumerate(surplus_forecast):
            if energy_allocated >= energy_needed_kwh:
                break

            diagnostic_rows[index]['solar_rank'] = index + 1
            diagnostic_rows[index]['solar_reason'] = 'insufficient_solar'
            if forecast.surplus_kw >= 1.0:  # Minimum 1kW to charge
                following = surplus_forecast[index + 1] if index + 1 < len(surplus_forecast) else None
                intervals = self._solar_planning_intervals(
                    forecast, following, reserved_ev_power_schedule, planning_now, target_time, export_prices,
                    battery_power_schedule,
                )
                row = diagnostic_rows[index]
                row['solar_reason'] = 'outside_window'
                for start, end, export_value in intervals:
                    remaining = energy_needed_kwh - energy_allocated
                    if remaining <= 0:
                        break
                    if price_forecast is not None and not solar_surplus_price_allows_charging(export_value, policy):
                        if not row.get('solar_selected'):
                            row['solar_reason'] = 'export_limit'
                        continue
                    hour_key = _as_ha_local_naive(start).replace(minute=0, second=0, microsecond=0).isoformat()
                    available_power = self._get_available_ev_power(
                        hour_key, charger_power_kw, battery_power_schedule,
                        solar_surplus_kw=forecast.surplus_kw,
                        reserved_ev_power_schedule=reserved_ev_power_schedule,
                        minimum_charging_power_kw=minimum_charging_power_kw,
                        charging_power_step_kw=charging_power_step_kw,
                        allow_grid_import=False, interval_start=start,
                    )
                    if available_power < minimum_charging_power_kw:
                        if not row.get('solar_selected'):
                            row['solar_reason'] = 'insufficient_power'
                        continue
                    row.update(solar_eligible=True, solar_reason='eligible', solar_selected=True)
                    energy = min(available_power * (end - start).total_seconds() / 3600, remaining)
                    end = min(end, start + timedelta(hours=energy / available_power))
                    display_start, display_end = _price_window_times(start, end, False)
                    windows.append(PlannedChargingWindow(
                        start_time=display_start, end_time=display_end, source="solar_surplus",
                        estimated_power_kw=available_power, estimated_energy_kwh=energy,
                        price_cents_kwh=float(export_value or 0), reason="solar_forecast",
                    ))
                    energy_allocated += energy
                    total_confidence += forecast.confidence

        # Calculate averages
        avg_confidence = total_confidence / len(windows) if windows else 0
        can_meet = energy_allocated >= energy_needed_kwh * 0.9  # 90% is acceptable

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=energy_allocated,
            estimated_grid_kwh=0,
            estimated_cost_cents=0,
            confidence=avg_confidence,
            can_meet_target=can_meet,
            warning=None if can_meet else f"Solar only can provide {energy_allocated:.1f} of {energy_needed_kwh:.1f} kWh needed",
        )

        return plan

    async def _plan_solar_preferred(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        max_grid_price_cents: Optional[float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """Plan charging preferring solar, falling back to offpeak grid with dynamic power sharing."""
        windows = []
        solar_energy = 0
        grid_energy = 0
        total_cost = 0
        total_confidence = 0
        battery_power_schedule = battery_power_schedule or {}
        planning_now = _planning_now_utc(available_from)
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        policy = await self._get_solar_surplus_config()
        export_prices = _export_price_intervals(price_forecast)

        # Diagnostics reflect actual passes; unvisited candidates stay explicit.
        diagnostic_rows = [{'hour': p.hour, 'solar_reason': 'not_considered',
                            'grid_reason': 'not_considered', 'solar_selected': False,
                            'grid_selected': False} for p in price_forecast]
        diagnostic_by_hour = {_forecast_hour_key(row['hour']): row for row in diagnostic_rows}
        for forecast in surplus_forecast:
            key = _forecast_hour_key(forecast.hour)
            if key not in diagnostic_by_hour:
                row = {'hour': forecast.hour, 'solar_reason': 'not_considered',
                       'grid_reason': 'not_considered', 'solar_selected': False,
                       'grid_selected': False}
                diagnostic_rows.append(row)
                diagnostic_by_hour[key] = row
        _smart_candidate_diagnostics.set(diagnostic_rows)

        # First pass: allocate solar
        for rank, forecast in enumerate(surplus_forecast, 1):
            if solar_energy + grid_energy >= energy_needed_kwh:
                break

            row = diagnostic_by_hour.get(_forecast_hour_key(forecast.hour), {})
            row['solar_rank'] = rank
            row['solar_reason'] = 'insufficient_solar'
            if forecast.surplus_kw >= 1.0:
                following = surplus_forecast[rank] if rank < len(surplus_forecast) else None
                intervals = self._solar_planning_intervals(
                    forecast, following, reserved_ev_power_schedule, planning_now, target_time, export_prices,
                    battery_power_schedule,
                )
                row['solar_reason'] = 'outside_window'
                for start, end, export_value in intervals:
                    remaining = energy_needed_kwh - (solar_energy + grid_energy)
                    if remaining <= 0:
                        break
                    if not solar_surplus_price_allows_charging(export_value, policy):
                        if not row.get('solar_selected'):
                            row['solar_reason'] = 'export_limit'
                        continue
                    hour_key = _as_ha_local_naive(start).replace(minute=0, second=0, microsecond=0).isoformat()
                    available_power = self._get_available_ev_power(
                        hour_key, charger_power_kw, battery_power_schedule,
                        solar_surplus_kw=forecast.surplus_kw,
                        reserved_ev_power_schedule=reserved_ev_power_schedule,
                        minimum_charging_power_kw=minimum_charging_power_kw,
                        charging_power_step_kw=charging_power_step_kw,
                        allow_grid_import=False, interval_start=start,
                    )
                    if available_power < minimum_charging_power_kw:
                        if not row.get('solar_selected'):
                            row['solar_reason'] = 'insufficient_power'
                        continue
                    row.update(solar_eligible=True, solar_reason='eligible', solar_selected=True)
                    energy = min(available_power * (end - start).total_seconds() / 3600, remaining)
                    end = min(end, start + timedelta(hours=energy / available_power))
                    display_start, display_end = _price_window_times(start, end, False)
                    windows.append(PlannedChargingWindow(
                        start_time=display_start, end_time=display_end, source="solar_surplus",
                        estimated_power_kw=available_power, estimated_energy_kwh=energy,
                        price_cents_kwh=float(export_value or 0), reason="solar_forecast",
                    ))
                    solar_energy += energy
                    total_confidence += forecast.confidence

        # Second pass: fill with cheapest grid hours if needed
        # Sort by price (cheapest first) to prefer offpeak/cheap hours
        # Cheap hours are when battery also charges - use dynamic power sharing
        remaining_energy = energy_needed_kwh - solar_energy
        if remaining_energy > 0 and price_forecast:
            # Only the occupied part of a grid slot is unavailable. Keep the
            # same demand and reservation boundaries for the remainder.
            intervals = self._planning_price_intervals(
                price_forecast, reserved_ev_power_schedule, now=planning_now,
                departure=target_time,
                battery_power_schedule=battery_power_schedule,
                extra_boundaries=(
                    _forecast_instant(edge) for window in windows
                    for edge in (window.start_time, window.end_time)
                ),
            )
            sorted_by_price = sorted(intervals, key=lambda p: p.import_cents)

            for rank, price_data in enumerate(sorted_by_price, 1):
                if grid_energy >= remaining_energy:
                    break

                row = diagnostic_by_hour.get(_forecast_hour_key(price_data.hour), {})
                row['grid_rank'] = rank
                segment_start = _forecast_instant(price_data.hour)
                segment_end = _forecast_instant(price_data.end_time)
                # Never allocate grid over a selected solar interval.
                already_covered = any(
                    _forecast_instant(w.start_time) < segment_end
                    and segment_start < _forecast_instant(w.end_time)
                    for w in windows
                )
                if already_covered:
                    row['grid_reason'] = 'solar_selected'
                    continue

                hour_dt = _as_ha_local_naive(segment_start)
                hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
                if self._is_grid_charging_blocked_at(hour_dt):
                    row['grid_reason'] = 'demand_window'
                    continue

                source = (
                    f"grid_{price_data.period}"
                    if price_data.period
                    else "grid_cheap"
                )
                if not is_smart_schedule_grid_price_allowed(
                    source=source,
                    price_cents=price_data.import_cents,
                    max_grid_price_cents=max_grid_price_cents,
                    priority=ChargingPriority.SOLAR_PREFERRED,
                ):
                    row['grid_reason'] = 'price_cap'
                    continue

                # Dynamic power sharing: cheap hours = battery charging too
                available_power = self._get_available_ev_power(
                    hour_key,
                    charger_power_kw,
                    battery_power_schedule,
                    solar_surplus_kw=0,  # No solar during grid-only hours
                    reserved_ev_power_schedule=reserved_ev_power_schedule,
                    minimum_charging_power_kw=minimum_charging_power_kw,
                    charging_power_step_kw=charging_power_step_kw,
                    interval_start=segment_start,
                )

                if available_power < minimum_charging_power_kw:
                    row['grid_reason'] = 'insufficient_power'
                    continue  # Not enough capacity, try next hour

                segment_hours = (segment_end - segment_start).total_seconds() / 3600
                row.update(grid_eligible=True, grid_reason='eligible', grid_selected=True)
                energy_this_hour = min(
                    available_power * segment_hours,
                    remaining_energy - grid_energy,
                )
                planned_start = segment_start
                planned_end = segment_end
                if energy_this_hour + 1e-9 < available_power * segment_hours:
                    planned_end = planned_start + timedelta(
                        hours=energy_this_hour / available_power
                    )
                display_start, display_end = _price_window_times(
                    planned_start, planned_end, hour_key in repeated_price_hours,
                )

                # Label source based on period type
                reason = "offpeak_rate" if price_data.period == "offpeak" else "cheap_rate"

                windows.append(PlannedChargingWindow(
                    start_time=display_start,
                    end_time=display_end,
                    source=source,
                    estimated_power_kw=available_power,
                    estimated_energy_kwh=energy_this_hour,
                    price_cents_kwh=price_data.import_cents,
                    reason=reason,
                ))

                grid_energy += energy_this_hour
                total_cost += energy_this_hour * price_data.import_cents
                total_confidence += 0.9  # Grid is reliable

        # Sort windows by time
        windows.sort(key=lambda w: w.start_time)

        # Check if we can meet target
        total_energy = solar_energy + grid_energy
        can_meet = total_energy >= energy_needed_kwh * 0.9

        # Generate warning if target can't be met
        warning = None
        if not can_meet:
            if not windows:
                warning = "No charging windows available - check price/solar forecast"
            elif solar_energy == 0 and grid_energy == 0:
                warning = "No solar or grid windows could be planned"
            else:
                warning = f"Planned {total_energy:.1f}kWh but need {energy_needed_kwh:.1f}kWh"

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=total_confidence / len(windows) if windows else 0,
            can_meet_target=can_meet,
            warning=warning,
        )

        return plan

    async def _plan_cost_optimized(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        max_grid_price_cents: Optional[float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """
        Plan charging to minimize cost while meeting departure deadline.

        Strategy:
        1. Get all available charging windows before departure time
        2. Sort by price (cheapest first), with solar surplus as free (0 cost)
        3. Select cheapest windows until energy requirement is met
        4. If deadline is tight, prioritize meeting deadline over cost
        5. Dynamic power sharing: adjust EV amps based on battery charge rate

        Example scenarios:
        - Plugged in at 11am with 1c/kWh price -> charge immediately
        - Arrive home 6pm at 58c/kWh, depart 6am with 15-20c overnight -> wait for cheap overnight
        - Battery charging at 5kW during cheap period -> EV charges at reduced rate
        """
        planning_now = _planning_now_utc(available_from)
        battery_power_schedule = battery_power_schedule or {}

        # Convert target_time to naive local time for comparison
        # Price forecast hours are stored as naive local time strings
        target_time_local = None
        if target_time:
            if target_time.tzinfo is not None:
                target_time_local = _as_ha_local_naive(target_time)
            else:
                target_time_local = target_time

        _LOGGER.info(
            f"Planning cost-optimized charging: need {energy_needed_kwh:.1f}kWh, "
            f"charger={charger_power_kw}kW, target_time={target_time} (local: {target_time_local})"
        )

        # Build charging options from price forecast (within deadline)
        charging_options = []
        observer = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
        diagnostic_rows = [] if observer is not None else None
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        surplus_by_hour = {
            key: forecast
            for forecast in surplus_forecast
            if (key := _forecast_hour_key(forecast.hour)) is not None
        }
        solar_policy = await self._get_solar_surplus_config()

        intervals = self._planning_price_intervals(
            price_forecast, reserved_ev_power_schedule, now=planning_now,
            departure=target_time,
            battery_power_schedule=battery_power_schedule,
        )
        for price in intervals:
            start = _forecast_instant(price.hour)
            hour_end = _forecast_instant(price.end_time)
            hour_dt = _as_ha_local_naive(start)
            usable_fraction = (hour_end - start).total_seconds() / 3600

            # Check for solar surplus at this hour
            surplus = surplus_by_hour.get(_forecast_hour_key(price.hour))
            solar_available = surplus.surplus_kw if surplus is not None else 0
            hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            preserve_offset = hour_key in repeated_price_hours
            display_start, display_end = _price_window_times(start, hour_end, preserve_offset)
            option_identity = (start, hour_end)

            # Solar surplus is free
            solar_hour = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            solar_power = self._get_available_ev_power(
                solar_hour, charger_power_kw, battery_power_schedule,
                solar_surplus_kw=solar_available,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                allow_grid_import=False, interval_start=start,
            )
            solar_allowed = solar_power > 0 and solar_surplus_price_allows_charging(
                price.export_cents,
                solar_policy,
            )
            if solar_allowed:
                charging_options.append({
                    "hour": display_start,
                    "hour_dt": start,
                    "bounded_start": start,
                    "bounded_end": hour_end,
                    "forecast_hour": price.hour,
                    "preserve_offset": (hour_dt.replace(minute=0, second=0, microsecond=0).isoformat() in repeated_price_hours),
                    "end_time": display_end,
                    "identity": option_identity,
                    "diagnostic_index": len(diagnostic_rows) if diagnostic_rows is not None else None,
                    "source": "solar_surplus",
                    "power_kw": solar_power,
                    "cost_cents": price.export_cents,
                    "actual_price": price.import_cents,  # Store actual price for reference
                    "confidence": surplus.confidence if surplus is not None else 0.5,
                    "usable_fraction": usable_fraction,
                })

            # Grid option. Respect the home battery's optimizer allocation and
            # use only remaining site capacity. Free/negative grid can use all
            # remaining headroom; paid grid still yields forecast solar first.
            hour_key = hour_dt.replace(
                minute=0,
                second=0,
                microsecond=0,
            ).isoformat()
            available_power = self._get_available_ev_power(
                hour_key,
                charger_power_kw,
                battery_power_schedule,
                solar_surplus_kw=solar_available,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw, interval_start=start,
            )

            # When grid is free (0c) or negative, use full charger power - don't reduce for solar
            # Solar forecast is uncertain, but free grid is guaranteed
            if price.import_cents <= FREE_GRID_PRICE_EPSILON_CENTS:
                grid_power = available_power
            else:
                grid_power = min(
                    max(0.0, available_power - (solar_power if solar_allowed else 0.0)),
                    charger_power_kw - (solar_power if solar_allowed else 0.0),
                )

            # Skip grid hours that fall inside a demand-charge peak window unless
            # the user has opted into grid charging during demand windows.
            grid_blocked = self._is_grid_charging_blocked_at(hour_dt)
            grid_source = f"grid_{price.period}"
            price_allowed = is_smart_schedule_grid_price_allowed(
                source=grid_source,
                price_cents=price.import_cents,
                max_grid_price_cents=max_grid_price_cents,
                priority=ChargingPriority.COST_OPTIMIZED,
            )

            if diagnostic_rows is not None:
                diagnostic_rows.append({
                    'hour': price.hour,
                    'solar_eligible': bool(solar_allowed),
                    'grid_eligible': bool(grid_power > 0.5 and not grid_blocked and price_allowed),
                    'solar_reason': ('eligible' if solar_allowed else
                                     'insufficient_solar' if solar_available < 1.0 else 'export_limit'),
                    'grid_reason': ('demand_window' if grid_blocked else
                                    'price_cap' if not price_allowed else
                                    'insufficient_power' if grid_power <= 0.5 else 'eligible'),
                })

            if (
                grid_power > 0.5
                and not grid_blocked
                and price_allowed
            ):  # At least 0.5kW from grid
                charging_options.append({
                    "hour": display_start,
                    "hour_dt": start,
                    "bounded_start": start,
                    "bounded_end": hour_end,
                    "forecast_hour": price.hour,
                    "preserve_offset": (
                        hour_dt.replace(
                            minute=0,
                            second=0,
                            microsecond=0,
                        ).isoformat()
                        in repeated_price_hours
                    ),
                    "end_time": display_end,
                    "identity": option_identity,
                    "diagnostic_index": len(diagnostic_rows) - 1 if diagnostic_rows is not None else None,
                    "source": grid_source,
                    "power_kw": grid_power,
                    "cost_cents": price.import_cents,
                    "actual_price": price.import_cents,
                    "confidence": 0.95,
                    "usable_fraction": usable_fraction,
                })

        # Log available options
        if charging_options:
            prices = [opt["cost_cents"] for opt in charging_options]
            grid_options = [opt for opt in charging_options if opt["source"].startswith("grid")]
            negative_price_windows = [opt for opt in grid_options if opt["cost_cents"] < 0]
            free_grid_windows = [
                opt
                for opt in grid_options
                if opt["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS
            ]

            _LOGGER.info(
                f"Found {len(charging_options)} charging options, "
                f"prices range: {min(prices):.1f}c - {max(prices):.1f}c"
            )

            # Log special pricing conditions
            if negative_price_windows:
                _LOGGER.info(
                    f"💰 {len(negative_price_windows)} negative price windows available "
                    f"(get PAID to charge!) - cheapest: {min(opt['cost_cents'] for opt in negative_price_windows):.1f}c/kWh"
                )
            if free_grid_windows:
                _LOGGER.info(
                    f"⚡ {len(free_grid_windows)} free grid windows available (0c/kWh) - "
                    f"preferring over solar forecast"
                )

        # Keep free grid and solar early. With a fixed departure, put an
        # equal-price paid remainder late so cheaper windows can charge first
        # and the next plan can use the actual shortfall. Without a departure
        # the horizon rolls forward, so deferring would starve the car.
        def sort_key(x):
            cost = x["cost_cents"]
            time = x["hour_dt"]
            # Treat tariff rounding noise at or below the shared free-price
            # threshold as zero. When grid is free/negative, prefer it over
            # forecast solar because grid availability is guaranteed.
            effective_cost = (
                0
                if x["source"].startswith("grid")
                and cost <= FREE_GRID_PRICE_EPSILON_CENTS
                else cost
            )
            # 0 = grid (preferred), 1 = solar
            source_pref = (
                0
                if x["source"].startswith("grid")
                and cost <= FREE_GRID_PRICE_EPSILON_CENTS
                else 1
            )
            late_paid = (
                target_time is not None
                and x["source"].startswith("grid")
                and cost > FREE_GRID_PRICE_EPSILON_CENTS
            )
            # Options are already bounded UTC instants, including both folds
            # of a repeated local hour.
            elapsed = time - planning_now
            return (effective_cost, source_pref, late_paid, -elapsed if late_paid else elapsed)

        charging_options.sort(key=sort_key)
        if diagnostic_rows is not None:
            for rank, option in enumerate(charging_options, start=1):
                row = diagnostic_rows[option["diagnostic_index"]]
                source = "solar" if option["source"] == "solar_surplus" else "grid"
                row[f"{source}_rank"] = rank
                row[f"{source}_selected"] = False
        _smart_candidate_diagnostics.set(diagnostic_rows)

        # Log top 5 cheapest options
        for i, opt in enumerate(charging_options[:5]):
            price_note = ""
            if opt["cost_cents"] < 0:
                price_note = " 💰 GET PAID"
            elif (
                opt["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS
                and opt["source"].startswith("grid")
            ):
                price_note = " ⚡ FREE"
            _LOGGER.debug(
                f"  Option {i+1}: {opt['hour_dt'].strftime('%H:%M')} - "
                f"{opt['cost_cents']:.1f}c/kWh ({opt['source']}){price_note}"
            )

        # Allocate energy to cheapest windows
        windows = []
        energy_allocated = 0
        solar_energy = 0
        grid_energy = 0
        total_cost = 0
        used_intervals: dict[tuple, dict[str, PlannedChargingWindow]] = {}

        for option in charging_options:
            if energy_allocated >= energy_needed_kwh:
                break

            # A paid residual and forecast solar can share one bounded
            # interval. Free grid already includes the whole available draw.
            interval_key = option["identity"]
            family = "solar" if option["source"] == "solar_surplus" else "grid"
            claimed = used_intervals.setdefault(interval_key, {})
            grid_window = claimed.get("grid")
            if (family in claimed
                    or (grid_window and grid_window.price_cents_kwh <= FREE_GRID_PRICE_EPSILON_CENTS)
                    or (claimed and family == "grid" and option["cost_cents"] <= FREE_GRID_PRICE_EPSILON_CENTS)):
                continue

            usable = option.get("usable_fraction", 1.0)
            energy_this_hour = min(option["power_kw"] * usable, energy_needed_kwh - energy_allocated)
            hour_dt = option["hour_dt"]
            start_time = option["hour"]
            end_time = option["end_time"]
            if energy_this_hour + 1e-9 < option["power_kw"] * usable:
                bounded_start = option["bounded_start"]
                bounded_end = bounded_start + timedelta(
                    hours=energy_this_hour / option["power_kw"]
                )
                start_time, end_time = _price_window_times(
                    bounded_start, bounded_end, option["preserve_offset"],
                )

            window = PlannedChargingWindow(
                start_time=start_time,
                end_time=end_time,
                source=option["source"],
                estimated_power_kw=option["power_kw"],
                estimated_energy_kwh=energy_this_hour,
                price_cents_kwh=option["cost_cents"],
                reason="cost_optimized",
            )
            windows.append(window)
            claimed[family] = window
            if "solar" in claimed and "grid" in claimed:
                claimed["grid"].solar_top_up = True

            if diagnostic_rows is not None:
                source = "solar" if option["source"] == "solar_surplus" else "grid"
                diagnostic_rows[option["diagnostic_index"]][f"{source}_selected"] = True

            energy_allocated += energy_this_hour
            if "solar" in option["source"]:
                solar_energy += energy_this_hour
            else:
                grid_energy += energy_this_hour
                total_cost += energy_this_hour * option["cost_cents"]

        # Sort windows by time for display
        windows.sort(key=lambda w: w.start_time)

        # Calculate if we can meet target
        can_meet = energy_allocated >= energy_needed_kwh * 0.9
        warning = None
        if not can_meet:
            warning = (
                f"Planned {energy_allocated:.1f}kWh but need "
                f"{energy_needed_kwh:.1f}kWh within configured price and "
                "site limits"
            )

        # Log the plan
        _LOGGER.info(
            f"Cost-optimized plan: {len(windows)} windows, "
            f"{solar_energy:.1f}kWh solar + {grid_energy:.1f}kWh grid, "
            f"est cost ${total_cost/100:.2f}, can_meet={can_meet}"
        )

        # Log each window
        for w in windows:
            _LOGGER.debug(
                f"  Window: {w.start_time[:16]} - {w.price_cents_kwh:.1f}c/kWh "
                f"({w.source}, {w.estimated_energy_kwh:.1f}kWh)"
            )

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat() if target_time else None,
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=0.8 if can_meet else 0.5,
            can_meet_target=can_meet,
            warning=warning,
        )

        return plan

    async def _plan_time_critical(
        self,
        vehicle_id: str,
        current_soc: int,
        target_soc: int,
        target_time: Optional[datetime],
        energy_needed_kwh: float,
        charger_power_kw: float,
        surplus_forecast: List[SurplusForecast],
        price_forecast: List[PriceForecast],
        battery_power_schedule: Dict[str, float] = None,
        reserved_ev_power_schedule: Optional[Dict[str, float]] = None,
        minimum_charging_power_kw: float = MIN_CHARGING_POWER_KW,
        charging_power_step_kw: Optional[float] = None,
        available_from: Optional[datetime] = None,
    ) -> ChargingPlan:
        """Plan charging to meet deadline, minimizing cost as secondary goal."""
        battery_power_schedule = battery_power_schedule or {}

        if not target_time:
            # No deadline, use cost-optimized
            return await self._plan_cost_optimized(
                vehicle_id, current_soc, target_soc, target_time,
                energy_needed_kwh, charger_power_kw,
                surplus_forecast, price_forecast,
                battery_power_schedule=battery_power_schedule,
                reserved_ev_power_schedule=reserved_ev_power_schedule,
                minimum_charging_power_kw=minimum_charging_power_kw,
                charging_power_step_kw=charging_power_step_kw,
                available_from=available_from,
            )

        # If the target can be met entirely inside guaranteed free-grid
        # windows, use those windows instead of deferring a time-critical plan
        # to the last paid hours before departure. Execution keeps battery
        # target control for these free windows and falls back to full EV rate
        # only when later paid deadline recovery is actually required.
        cost_plan = await self._plan_cost_optimized(
            vehicle_id,
            current_soc,
            target_soc,
            target_time,
            energy_needed_kwh,
            charger_power_kw,
            surplus_forecast,
            price_forecast,
            battery_power_schedule=battery_power_schedule,
            reserved_ev_power_schedule=reserved_ev_power_schedule,
            minimum_charging_power_kw=minimum_charging_power_kw,
            charging_power_step_kw=charging_power_step_kw,
            available_from=available_from,
        )
        if (
            cost_plan.can_meet_target
            and cost_plan.windows
            and all(_is_free_grid_window(window) for window in cost_plan.windows)
        ):
            for window in cost_plan.windows:
                window.reason = "target_deadline_free_grid"
            return cost_plan

        # The EV's requested energy already includes charging losses.
        hours_needed = energy_needed_kwh / charger_power_kw
        planning_now = _planning_now_utc(available_from)

        # Convert target_time to naive local time for comparison
        # Price forecast hours are stored as naive local time strings
        target_time_local = target_time
        if target_time.tzinfo is not None:
            target_time_local = _as_ha_local_naive(target_time)

        # Exact hours available until departure — no padding
        import math
        hours_available = max(1, math.ceil((_forecast_instant(target_time.isoformat()) - planning_now).total_seconds() / 3600))

        if hours_needed > hours_available:
            # Can't meet target even charging continuously
            warning = f"Need {hours_needed:.1f}h but only {hours_available}h available"
        else:
            warning = None

        # Work backwards from deadline
        windows = []
        energy_allocated = 0
        solar_energy = 0
        grid_energy = 0
        total_cost = 0

        # Reverse matched forecast hours to work backwards. Amber price data can
        # contain historical rows, so positional zipping can attach the wrong
        # price to a future solar interval.
        surplus_by_hour = {
            key: surplus
            for surplus in surplus_forecast
            if (key := _forecast_hour_key(surplus.hour)) is not None
        }
        repeated_price_hours = _repeated_forecast_local_hours(
            [price.hour for price in price_forecast]
        )
        intervals = self._planning_price_intervals(
            price_forecast, reserved_ev_power_schedule, now=planning_now, departure=target_time,
            battery_power_schedule=battery_power_schedule,
        )
        combined = [
            (surplus_by_hour.get(_forecast_hour_key(price.hour)), price)
            for price in intervals
        ]
        diagnostic_rows = [{'hour': price.hour, 'solar_reason': 'not_considered',
                            'grid_reason': 'not_considered', 'solar_selected': False,
                            'grid_selected': False} for price in price_forecast]
        diagnostic_by_hour = {_forecast_hour_key(row['hour']): row for row in diagnostic_rows}
        _smart_candidate_diagnostics.set(diagnostic_rows)
        combined.reverse()
        solar_top_ups = []

        for rank, (surplus, price) in enumerate(combined, 1):
            if energy_allocated >= energy_needed_kwh:
                break

            row = diagnostic_by_hour.get(_forecast_hour_key(price.hour), {})
            segment_start = _forecast_instant(price.hour)
            segment_end = _forecast_instant(price.end_time)
            hour_dt = _as_ha_local_naive(segment_start)
            # Deadline demand may displace battery charging, but never another EV.
            hour_key = hour_dt.replace(minute=0, second=0, microsecond=0).isoformat()
            surplus_kw = surplus.surplus_kw if surplus is not None else 0.0
            power_args = {
                'reserved_ev_power_schedule': reserved_ev_power_schedule,
                'minimum_charging_power_kw': minimum_charging_power_kw,
                'charging_power_step_kw': charging_power_step_kw,
                'interval_start': segment_start,
            }
            window_power_kw = self._get_available_ev_power(
                hour_key, charger_power_kw, {}, solar_surplus_kw=surplus_kw,
                allow_grid_import=False, **power_args,
            )
            if window_power_kw > 0:
                source = "solar_surplus"
                cost = 0
                row.update(solar_eligible=True, solar_reason='eligible',
                           solar_rank=rank)
            else:
                row['solar_reason'] = 'insufficient_solar'
                # Skip grid hours that fall inside a demand window (unless override set).
                # If this leaves the deadline unmet, the warning/can_meet_target fields
                # will reflect that — user can opt into demand_allow_grid_charging if needed.
                window_power_kw = self._get_available_ev_power(
                    hour_key, charger_power_kw, {}, solar_surplus_kw=surplus_kw,
                    **power_args,
                )
                source = f"grid_{price.period}"
                cost = price.import_cents
                row.update(grid_eligible=True, grid_reason='eligible',
                           grid_rank=rank)

            if source != "solar_surplus" and self._is_grid_charging_blocked_at(hour_dt):
                row['grid_reason'] = 'demand_window'
                continue
            segment_hours = (segment_end - segment_start).total_seconds() / 3600
            available_kwh = window_power_kw * segment_hours
            remaining_kwh = energy_needed_kwh - energy_allocated
            energy_this_hour = min(available_kwh, remaining_kwh)
            if energy_this_hour <= 0:
                row['solar_reason' if source == 'solar_surplus' else 'grid_reason'] = 'insufficient_power'
                continue

            row['solar_selected' if source == 'solar_surplus' else 'grid_selected'] = True

            if energy_this_hour + 1e-9 < available_kwh:
                planned_start = segment_end - timedelta(
                    hours=energy_this_hour / window_power_kw
                )
                planned_start = max(planned_start, segment_start)
            else:
                planned_start = segment_start

            display_start, display_end = _price_window_times(
                planned_start, segment_end, hour_key in repeated_price_hours,
            )

            windows.append(PlannedChargingWindow(
                start_time=display_start,
                end_time=display_end,
                source=source,
                estimated_power_kw=window_power_kw,
                estimated_energy_kwh=energy_this_hour,
                price_cents_kwh=cost,
                reason="target_deadline",
            ))

            energy_allocated += energy_this_hour
            if source == "solar_surplus":
                solar_energy += energy_this_hour
                if not self._is_grid_charging_blocked_at(hour_dt):
                    solar_top_ups.append((planned_start, segment_end, window_power_kw, price, hour_key, power_args, surplus_kw, row))
            else:
                grid_energy += energy_this_hour
            total_cost += energy_this_hour * cost

        # Only buy the marginal energy if the ordinary grid and solar windows
        # together are short. The overlapping row is a source split, not a
        # second charger; its energy/cost and other-EV reservation are residual.
        for start, end, solar_kw, price, hour_key, power_args, surplus_kw, row in solar_top_ups:
            remaining = energy_needed_kwh - energy_allocated
            if remaining <= 1e-9:
                break
            combined_kw = self._get_available_ev_power(hour_key, charger_power_kw, {},
                                                       solar_surplus_kw=surplus_kw, **power_args)
            grid_kw = combined_kw - solar_kw
            if grid_kw <= 1e-9:
                continue
            start = max(start, end - timedelta(hours=remaining / grid_kw))
            energy = min(remaining, grid_kw * (end - start).total_seconds() / 3600)
            if energy <= 0:
                continue
            display_start, display_end = _price_window_times(start, end, hour_key in repeated_price_hours)
            windows.append(PlannedChargingWindow(
                start_time=display_start, end_time=display_end, source=f"grid_{price.period}",
                estimated_power_kw=grid_kw, estimated_energy_kwh=energy, price_cents_kwh=price.import_cents,
                reason="target_deadline", solar_top_up=True,
            ))
            row.update(grid_eligible=True, grid_reason='eligible', grid_selected=True)
            energy_allocated += energy
            grid_energy += energy
            total_cost += energy * price.import_cents

        windows.sort(key=lambda window: (_forecast_instant(window.start_time), window.solar_top_up))

        plan = ChargingPlan(
            vehicle_id=vehicle_id,
            current_soc=current_soc,
            target_soc=target_soc,
            target_time=target_time.isoformat(),
            energy_needed_kwh=energy_needed_kwh,
            windows=windows,
            estimated_solar_kwh=solar_energy,
            estimated_grid_kwh=grid_energy,
            estimated_cost_cents=total_cost,
            confidence=0.8,
            can_meet_target=energy_allocated >= energy_needed_kwh * 0.9,
            warning=warning,
        )

        return plan

    async def should_charge_now(
        self,
        vehicle_id: str,
        plan: ChargingPlan,
        current_surplus_kw: float,
        current_price_cents: Optional[float],
        battery_soc: float | None,
        current_export_price_cents: Optional[float] = None,
        min_battery_soc: int = DEFAULT_SOLAR_SURPLUS_MIN_BATTERY_SOC,
        is_time_critical: bool = False,
        priority: ChargingPriority = ChargingPriority.COST_OPTIMIZED,
        no_grid: bool = False,
    ) -> Tuple[bool, str, str]:
        """
        Real-time decision: should we charge right now?

        Strategy:
        1. If grid energy is currently free, charge under site/battery control
        2. For time_critical mode: prioritize meeting deadline over paid charging
        3. For other modes: respect home battery priority (min SoC)
        4. If in a planned window from cost-optimized plan, charge
        5. Otherwise wait for the next planned window

        Args:
            vehicle_id: Vehicle identifier
            plan: Current charging plan
            current_surplus_kw: Current solar surplus
            current_price_cents: Current import price
            battery_soc: Current home battery SoC
            min_battery_soc: Minimum home battery SoC before EV charging
            is_time_critical: If True, meeting deadline takes priority over battery/price
            priority: Active Smart Schedule charging strategy

        Returns:
            Tuple of (should_charge, reason, source)
        """
        now = _ha_local_now_naive()
        policy = await self._get_solar_surplus_config()

        def _solar_export_gate() -> tuple[bool, str]:
            allowed = solar_surplus_price_allows_charging(
                current_export_price_cents,
                policy,
                deadline_override=is_time_critical,
            )
            if allowed:
                return True, ""
            if current_export_price_cents is None:
                return False, "Export price unavailable; automatic solar charging paused"
            limit = get_solar_surplus_max_export_price_cents(policy)
            return (
                False,
                f"Export value {current_export_price_cents:.1f}c/kWh exceeds "
                f"Solar Surplus limit {limit:.1f}c/kWh",
            )

        # Note: min_battery_soc is used to prevent battery DISCHARGE during surplus
        # calculation, but does NOT block charging from solar/grid.
        # The Powerwall's own backup reserve handles discharge protection.

        # Check if we're in a planned window. Preserve the adopted-plan
        # path; only a draft marked as a paid top-up gets this choice.
        active_windows = []
        for window in plan.windows:
            try:
                window_start, window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        now,
                    )
                )

                if window_start <= comparison_now < window_end:
                    active_windows.append(window)
            except Exception as e:
                _LOGGER.debug(f"Error parsing window time: {e}")
                continue

        top_up = next((w for w in active_windows if getattr(w, "solar_top_up", False)), None)
        if top_up is not None and not no_grid and not self._is_grid_charging_blocked_at(now):
            deadline_top_up = top_up.reason == "target_deadline"
            if deadline_top_up and is_time_critical:
                return True, "Spare solar with grid top-up to meet departure", top_up.source
            if (not deadline_top_up and priority == ChargingPriority.COST_OPTIMIZED
                    and current_price_cents is not None and math.isfinite(current_price_cents)
                    and is_smart_schedule_grid_price_allowed(
                        source=top_up.source, price_cents=current_price_cents,
                        max_grid_price_cents=getattr(plan, "max_grid_price_cents", None), priority=priority,
                    )):
                return True, "Spare solar with grid top-up within the price limit", top_up.source
        for window in active_windows:
            if getattr(window, "solar_top_up", False):
                continue
            optimized = getattr(window, "reason", None) == "optimizer"
            if (not no_grid and optimized and window.source.startswith("grid_")
                    and current_price_cents is not None
                    and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS):
                return True, f"Free grid power ({current_price_cents:.1f}c/kWh)", "grid_free"
            if window.source == "solar_surplus" and not optimized:
                solar_allowed, solar_reason = _solar_export_gate()
                if not solar_allowed:
                    return False, solar_reason, "waiting"
            return True, f"In planned {window.source} window ({window.price_cents_kwh:.0f}c)", window.source

        # A partially usable free period may not appear in a time-critical
        # plan when it cannot supply all energy required before departure.
        # Still consume that guaranteed free energy now and leave the planner
        # to recover any remainder in its later deadline windows.  Use a
        # distinct source so execution retains battery-target/site-headroom
        # control rather than forcing the EV to its maximum deadline rate.
        free_grid_deadline_pending = True
        if is_time_critical and plan.target_time:
            target_time_local = _parse_forecast_hour_local_naive(
                plan.target_time
            )
            free_grid_deadline_pending = bool(
                target_time_local is not None and now < target_time_local
            )
        if (
            not no_grid and current_price_cents is not None
            and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS
            and free_grid_deadline_pending
        ):
            return (
                True,
                f"Free grid power ({current_price_cents:.1f}c/kWh)",
                "grid_free",
            )

        # A fresh time-critical plan already exhausts every permitted interval
        # when the deadline is infeasible. Do not bypass its timestamps,
        # demand-window exclusions, or configured power with a second duration
        # calculation or opportunistic start.
        if is_time_critical and plan.target_time:
            for window in plan.windows:
                try:
                    window_start, _window_end, comparison_now = (
                        _schedule_window_for_comparison(
                            window.start_time,
                            window.end_time,
                            now,
                        )
                    )
                except (TypeError, ValueError):
                    continue
                if window_start > comparison_now:
                    hours_until = (
                        window_start - comparison_now
                    ).total_seconds() / 3600
                    return (
                        False,
                        f"Waiting for planned deadline window at "
                        f"{window_start.strftime('%H:%M')} "
                        f"({hours_until:.1f}h)",
                        "waiting",
                    )

            if not plan.can_meet_target:
                return (
                    False,
                    "Behind schedule; no permitted planned charging window now",
                    "waiting",
                )
            return False, "No current deadline charging window", "waiting"

        # Paid-price and surplus opportunities belong to Price-Level and
        # Solar Surplus, respectively. Smart Schedule only acts on its own
        # planned windows (and the explicit free-grid path above).
        if current_price_cents is None:
            return False, "Current retail price unavailable", "waiting"

        # Check how far away the next planned window is
        next_window_start = None
        next_window_price = None
        for window in sorted(plan.windows, key=lambda w: w.start_time):
            try:
                window_start, _window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        now,
                    )
                )
                if window_start > comparison_now:
                    next_window_start = window_start
                    next_window_now = comparison_now
                    next_window_price = window.price_cents_kwh
                    break
            except:
                continue

        if next_window_start:
            hours_until = (next_window_start - next_window_now).total_seconds() / 3600
            return False, f"Waiting for {next_window_start.strftime('%H:%M')} ({hours_until:.1f}h, {next_window_price:.0f}c)", "waiting"

        return False, f"Waiting for better rates (current: {current_price_cents:.0f}c)", "waiting"


# Global planner instance (initialized by __init__.py)
_charging_planner: Optional[ChargingPlanner] = None


def get_charging_planner() -> Optional[ChargingPlanner]:
    """Get the global charging planner instance."""
    return _charging_planner


def set_charging_planner(planner: ChargingPlanner) -> None:
    """Set the global charging planner instance."""
    global _charging_planner
    _charging_planner = planner


# =============================================================================
# Auto-Schedule Executor
# =============================================================================

@dataclass
class AutoScheduleSettings:
    """Settings for automatic schedule execution per vehicle."""
    enabled: bool = False
    vehicle_id: str = "_default"
    display_name: str = "EV"

    # Usable EV battery capacity. The manual value is authoritative when set;
    # effective/source are refreshed by the shared resolver before planning.
    battery_capacity_kwh: Optional[float] = None
    effective_battery_capacity_kwh: float = 60.0
    battery_capacity_source: str = CAPACITY_SOURCE_DEFAULT_ESTIMATE
    charger_fallback_battery_capacity_kwh: Optional[float] = None
    provider_battery_capacity_kwh: Optional[float] = None
    vehicle_model: Optional[str] = None
    vehicle_trim: Optional[str] = None

    # Target settings
    target_soc: int = 80
    departure_time: Optional[str] = None  # HH:MM format (legacy, kept for backward compat)
    departure_days: List[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])  # Mon-Fri (legacy)
    departure_times: Dict[int, str] = field(default_factory=dict)  # {day_index: "HH:MM"} e.g. {0: "07:30", 4: "07:30"}

    # Priority mode
    priority: ChargingPriority = ChargingPriority.COST_OPTIMIZED
    departure_priorities: Dict[int, str] = field(default_factory=dict)  # {day_index: "priority"} e.g. {0: "time_critical", 5: "solar_only"}

    # Battery constraints
    min_battery_to_start: int = 20  # Legacy Smart setting retained for app/storage compatibility
    consume_battery_level: int = 0  # Discharge home battery to X% for EV (0 = disabled)
    stop_at_battery_floor: bool = True  # When battery hits consume level, stop EV (no grid fallback)
    limit_grid_import: bool = False  # Dynamically adjust EV charge amps to match inverter capacity
    preserve_home_battery: bool = False  # Request no-discharge mode while Smart Schedule is charging
    # New schedules can learn from already opted-in history. from_dict keeps
    # existing saved schedules off unless the owner had enabled learning.
    auto_apply_suggestions: bool = True
    max_grid_price_cents: float = DEFAULT_MAX_GRID_PRICE_CENTS
    departure_max_grid_price_cents: Dict[int, float] = field(default_factory=dict)

    # Per-day constraint overrides (days without entries fall back to global settings above)
    departure_min_battery_to_start: Dict[int, int] = field(default_factory=dict)  # {day_index: percent}
    departure_consume_battery_level: Dict[int, int] = field(default_factory=dict)  # {day_index: percent}
    departure_stop_at_battery_floor: Dict[int, bool] = field(default_factory=dict)  # {day_index: True/False}
    departure_limit_grid_import: Dict[int, bool] = field(default_factory=dict)  # {day_index: True/False}
    departure_preserve_home_battery: Dict[int, bool] = field(default_factory=dict)  # {day_index: True/False}
    # For supported loadpoints this is the persisted source policy. Legacy
    # attributes remain the projection used by existing planner/dispatch code.
    _canonical_source: dict | None = field(default=None, init=False, repr=False)

    # Charger settings
    charger_type: str = "tesla"  # tesla, ocpp, generic
    min_charge_amps: int = 5  # Tesla minimum is 5A
    max_charge_amps: int = 32
    voltage: int = 230  # Australia standard voltage
    phases: int = 1  # 1 for single phase, 3 for three phase

    def get_min_surplus_kw(self) -> float:
        """Calculate minimum surplus based on charger electrical requirements.

        Tesla requires minimum 5A to charge:
        - Single phase: 5A × 230V = 1.15kW
        - Three phase: 5A × 230V × 3 = 3.45kW
        """
        return (self.min_charge_amps * self.voltage * self.phases) / 1000

    def get_max_charge_power_kw(self) -> float:
        """Return the configured AC charge ceiling in kW."""
        return (self.max_charge_amps * self.voltage * self.phases) / 1000

    def get_effective_priority(self, weekday: int) -> "ChargingPriority":
        """Get the effective priority for a given weekday, falling back to global priority."""
        if weekday in self.departure_priorities:
            try:
                return ChargingPriority(self.departure_priorities[weekday])
            except ValueError:
                pass
        return self.priority

    def get_effective_limit_grid_import(self, weekday: int) -> bool:
        """Get the effective limit_grid_import for a given weekday."""
        if weekday in self.departure_limit_grid_import:
            return self.departure_limit_grid_import[weekday]
        return self.limit_grid_import

    def get_effective_min_battery_to_start(self, weekday: int) -> int:
        """Get the effective min_battery_to_start for a given weekday."""
        if weekday in self.departure_min_battery_to_start:
            return self.departure_min_battery_to_start[weekday]
        return self.min_battery_to_start

    def get_effective_consume_battery_level(self, weekday: int) -> int:
        """Get the effective consume_battery_level for a given weekday."""
        if self.get_effective_preserve_home_battery(weekday):
            return 0
        return self.departure_consume_battery_level.get(weekday, self.consume_battery_level)

    def conflicting_battery_rules(self) -> dict[int, int]:
        """Find stored floors that conflict with preserve after weekday inheritance."""
        conflicts = {}
        for day in range(7):
            floor = _safe_int(self.departure_consume_battery_level.get(day, self.consume_battery_level))
            if floor > 0 and self.get_effective_preserve_home_battery(day):
                conflicts[day] = floor
        return conflicts

    def get_effective_stop_at_battery_floor(self, weekday: int) -> bool:
        """Get the effective stop_at_battery_floor for a given weekday."""
        if weekday in self.departure_stop_at_battery_floor:
            return self.departure_stop_at_battery_floor[weekday]
        return self.stop_at_battery_floor

    def get_effective_preserve_home_battery(self, weekday: int) -> bool:
        """Get the effective preserve_home_battery setting for a given weekday."""
        if weekday in self.departure_preserve_home_battery:
            return self.departure_preserve_home_battery[weekday]
        return self.preserve_home_battery

    def get_effective_max_grid_price(self, weekday: int) -> float:
        """Get the effective max_grid_price_cents for a given weekday."""
        return self.departure_max_grid_price_cents.get(weekday, self.max_grid_price_cents)

    # Optional entity overrides for generic chargers
    charger_switch_entity: Optional[str] = None
    charger_amps_entity: Optional[str] = None
    charger_status_entity: Optional[str] = None
    charger_power_entity: Optional[str] = None
    ocpp_charger_id: Optional[int] = None
    pre_charge_wake_entity: Optional[str] = None
    pre_charge_wake_duration_seconds: Optional[int] = None
    pre_charge_wake_on_service: Optional[str] = None
    pre_charge_wake_off_service: Optional[str] = None
    pre_charge_wake_on_service_data: Optional[dict] = None
    pre_charge_wake_off_service_data: Optional[dict] = None

    def apply_charger_config(self, config: Mapping[str, Any]) -> None:
        """Apply app-managed physical charger settings to these settings."""
        field_map = {
            "display_name": "display_name",
            "max_amps": "max_charge_amps",
            "max_charge_amps": "max_charge_amps",
            "min_amps": "min_charge_amps",
            "min_charge_amps": "min_charge_amps",
            "voltage": "voltage",
            "phases": "phases",
            "charger_type": "charger_type",
            "charger_switch_entity": "charger_switch_entity",
            "charger_amps_entity": "charger_amps_entity",
            "charger_status_entity": "charger_status_entity",
            "charger_power_entity": "charger_power_entity",
            "ocpp_charger_id": "ocpp_charger_id",
            "pre_charge_wake_entity": "pre_charge_wake_entity",
            "pre_charge_wake_duration_seconds": "pre_charge_wake_duration_seconds",
            "pre_charge_wake_on_service": "pre_charge_wake_on_service",
            "pre_charge_wake_off_service": "pre_charge_wake_off_service",
            "pre_charge_wake_on_service_data": "pre_charge_wake_on_service_data",
            "pre_charge_wake_off_service_data": "pre_charge_wake_off_service_data",
            "battery_capacity_kwh": "battery_capacity_kwh",
            "charger_fallback_battery_capacity_kwh": "charger_fallback_battery_capacity_kwh",
            "provider_battery_capacity_kwh": "provider_battery_capacity_kwh",
            "vehicle_model": "vehicle_model",
            "model": "vehicle_model",
            "vehicle_trim": "vehicle_trim",
            "trim": "vehicle_trim",
        }
        for source_key, attr_name in field_map.items():
            if source_key in config:
                value = config[source_key]
                if source_key == "display_name" and not str(value or "").strip():
                    continue
                setattr(self, attr_name, value)

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        # Derive legacy fields from departure_times for backward compat
        legacy_departure_time = None
        legacy_departure_days = []
        if self.departure_times:
            legacy_departure_days = sorted(self.departure_times.keys())
            # Use first found time as legacy departure_time
            legacy_departure_time = next(iter(self.departure_times.values()), None)
        return {
            "enabled": self.enabled,
            "vehicle_id": self.vehicle_id,
            "display_name": self.display_name,
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "effective_battery_capacity_kwh": self.effective_battery_capacity_kwh,
            "battery_capacity_source": self.battery_capacity_source,
            "charger_fallback_battery_capacity_kwh": self.charger_fallback_battery_capacity_kwh,
            "provider_battery_capacity_kwh": self.provider_battery_capacity_kwh,
            "vehicle_model": self.vehicle_model,
            "vehicle_trim": self.vehicle_trim,
            "target_soc": self.target_soc,
            "departure_time": legacy_departure_time,
            "departure_days": legacy_departure_days,
            "departure_times": {str(k): v for k, v in self.departure_times.items()},
            "departure_max_grid_price_cents": {str(k): v for k, v in self.departure_max_grid_price_cents.items()},
            "departure_priorities": {str(k): v for k, v in self.departure_priorities.items()},
            "departure_min_battery_to_start": {str(k): v for k, v in self.departure_min_battery_to_start.items()},
            "departure_consume_battery_level": {str(k): v for k, v in self.departure_consume_battery_level.items()},
            "departure_stop_at_battery_floor": {str(k): v for k, v in self.departure_stop_at_battery_floor.items()},
            "departure_limit_grid_import": {str(k): v for k, v in self.departure_limit_grid_import.items()},
            "departure_preserve_home_battery": {str(k): v for k, v in self.departure_preserve_home_battery.items()},
            "priority": self.priority.value,
            "min_battery_to_start": self.min_battery_to_start,
            "consume_battery_level": self.consume_battery_level,
            "stop_at_battery_floor": self.stop_at_battery_floor,
            "limit_grid_import": self.limit_grid_import,
            "preserve_home_battery": self.preserve_home_battery,
            "auto_apply_suggestions": self.auto_apply_suggestions,
            "max_grid_price_cents": self.max_grid_price_cents,
            # Backward compat aliases for older mobile clients
            "home_battery_minimum": self.min_battery_to_start,
            "no_grid_import": self.limit_grid_import,
            "charger_type": self.charger_type,
            "min_charge_amps": self.min_charge_amps,
            "max_charge_amps": self.max_charge_amps,
            "voltage": self.voltage,
            "phases": self.phases,
            "min_surplus_kw": self.get_min_surplus_kw(),  # Calculated from phases/voltage/amps
            "charger_switch_entity": self.charger_switch_entity,
            "charger_amps_entity": self.charger_amps_entity,
            "charger_status_entity": self.charger_status_entity,
            "charger_power_entity": self.charger_power_entity,
            "ocpp_charger_id": self.ocpp_charger_id,
            "pre_charge_wake_entity": self.pre_charge_wake_entity,
            "pre_charge_wake_duration_seconds": self.pre_charge_wake_duration_seconds,
            "pre_charge_wake_on_service": self.pre_charge_wake_on_service,
            "pre_charge_wake_off_service": self.pre_charge_wake_off_service,
            "pre_charge_wake_on_service_data": self.pre_charge_wake_on_service_data,
            "pre_charge_wake_off_service_data": self.pre_charge_wake_off_service_data,
            **({**self._canonical_source, "charge_source": self._canonical_source["charge_from"]}
               if self._canonical_source is not None else {}),
        }

    def apply_canonical_source(self, source: dict) -> None:
        from ..ev_mode_settings import canonical_smart_policy, SMART_LEGACY_DAY_KEYS

        self._canonical_source = dict(source)
        policy = canonical_smart_policy(source)
        policy["priority"] = ChargingPriority(policy["priority"])
        for key, value in policy.items():
            setattr(self, key, value)
        for key in SMART_LEGACY_DAY_KEYS & self.__dataclass_fields__.keys():
            setattr(self, key, {})

    def to_storage_dict(self, existing: Mapping | None = None) -> dict:
        data = {**(existing or {}), **self.to_dict()}
        if self._canonical_source is not None:
            from ..ev_mode_settings import SMART_LEGACY_DAY_KEYS, SMART_POLICY_KEYS

            for key in SMART_LEGACY_DAY_KEYS | SMART_POLICY_KEYS | {"departure_time", "departure_days", "charge_source"}:
                data.pop(key, None)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "AutoScheduleSettings":
        """Create from dictionary."""
        if data.get("charge_from") in ("cheapest", "solar_battery", "solar_only"):
            from ..ev_mode_settings import SMART_LEGACY_DAY_KEYS, SMART_POLICY_KEYS

            data = {k: v for k, v in data.items() if k not in SMART_LEGACY_DAY_KEYS | SMART_POLICY_KEYS}
        priority_str = data.get("priority", "cost_optimized")
        try:
            priority = ChargingPriority(priority_str)
        except ValueError:
            priority = ChargingPriority.COST_OPTIMIZED

        # Backward compatibility: map old field names to new names
        # min_battery_soc → home_battery_minimum → min_battery_to_start
        old_min_battery = data.get("min_battery_soc", 20)
        legacy_home_battery_min = data.get("home_battery_minimum", old_min_battery if old_min_battery <= 30 else 20)
        min_battery_to_start = data.get("min_battery_to_start", legacy_home_battery_min)

        # no_grid_import → limit_grid_import
        legacy_no_grid = data.get("no_grid_import", False)
        limit_grid_import = data.get("limit_grid_import", legacy_no_grid)

        # New fields with defaults
        consume_battery_level = data.get("consume_battery_level", 0)
        stop_at_battery_floor = data.get("stop_at_battery_floor", True)
        preserve_home_battery = data.get("preserve_home_battery", False)
        if preserve_home_battery and consume_battery_level:
            consume_battery_level = 0

        try:
            max_grid_price = finite_price_cents(
                data.get("max_grid_price_cents", DEFAULT_MAX_GRID_PRICE_CENTS), "max_grid_price_cents", legacy=True,
            )
        except ValueError:
            max_grid_price = 0.0
        departure_grid_prices = _departure_grid_prices(
            data.get("departure_max_grid_price_cents", {}), legacy_fallback=min(0.0, max_grid_price),
        )

        # Handle departure_priorities (per-day strategy overrides)
        departure_priorities: Dict[int, str] = {}
        raw_departure_priorities = data.get("departure_priorities")
        if isinstance(raw_departure_priorities, dict):
            departure_priorities = {int(k): v for k, v in raw_departure_priorities.items()}

        # Handle per-day constraint overrides (new names, with backward compat from old names)
        departure_min_battery_to_start: Dict[int, int] = {}
        raw_dmbts = (
            data.get("departure_min_battery_to_start")
            if isinstance(data.get("departure_min_battery_to_start"), dict)
            else data.get("departure_home_battery_min")
        )
        if isinstance(raw_dmbts, dict):
            departure_min_battery_to_start = {int(k): int(v) for k, v in raw_dmbts.items()}

        departure_limit_grid_import: Dict[int, bool] = {}
        raw_dlgi = (
            data.get("departure_limit_grid_import")
            if isinstance(data.get("departure_limit_grid_import"), dict)
            else data.get("departure_no_grid_import")
        )
        if isinstance(raw_dlgi, dict):
            departure_limit_grid_import = {int(k): bool(v) for k, v in raw_dlgi.items()}

        departure_consume_battery_level: Dict[int, int] = {}
        raw_dcbl = data.get("departure_consume_battery_level")
        if isinstance(raw_dcbl, dict):
            departure_consume_battery_level = {int(k): int(v) for k, v in raw_dcbl.items()}

        departure_stop_at_battery_floor: Dict[int, bool] = {}
        raw_dsabf = data.get("departure_stop_at_battery_floor")
        if isinstance(raw_dsabf, dict):
            departure_stop_at_battery_floor = {int(k): bool(v) for k, v in raw_dsabf.items()}

        departure_preserve_home_battery: Dict[int, bool] = {}
        raw_dphb = data.get("departure_preserve_home_battery")
        if isinstance(raw_dphb, dict):
            departure_preserve_home_battery = {int(k): bool(v) for k, v in raw_dphb.items()}
            for day, preserve in departure_preserve_home_battery.items():
                if preserve and departure_consume_battery_level.get(day, 0) > 0:
                    departure_consume_battery_level[day] = 0

        # Handle departure_times migration from legacy format
        departure_times: Dict[int, str] = {}
        raw_departure_times = data.get("departure_times")
        if isinstance(raw_departure_times, dict):
            # New format: {"0": "07:30", "4": "07:30"} or {0: "07:30"}
            departure_times = {int(k): v for k, v in raw_departure_times.items()}
            # An explicit modern schedule, including {}, owns the deadline.
            # Keep the runtime legacy fallback consistent with the API output.
            legacy_time = next(iter(departure_times.values()), None)
            legacy_days = sorted(departure_times)
        else:
            # Legacy format: departure_time + departure_days → build departure_times dict
            legacy_time = data.get("departure_time")
            legacy_days = data.get("departure_days", [0, 1, 2, 3, 4])
            if legacy_time:
                departure_times = {day: legacy_time for day in legacy_days}

        settings = cls(
            enabled=data.get("enabled", False),
            vehicle_id=data.get("vehicle_id", "_default"),
            display_name=data.get("display_name", "EV"),
            battery_capacity_kwh=data.get("battery_capacity_kwh"),
            effective_battery_capacity_kwh=data.get(
                "effective_battery_capacity_kwh", 60.0
            ),
            battery_capacity_source=data.get(
                "battery_capacity_source", CAPACITY_SOURCE_DEFAULT_ESTIMATE
            ),
            charger_fallback_battery_capacity_kwh=data.get(
                "charger_fallback_battery_capacity_kwh"
            ),
            provider_battery_capacity_kwh=data.get(
                "provider_battery_capacity_kwh"
            ),
            vehicle_model=data.get("vehicle_model", data.get("model")),
            vehicle_trim=data.get("vehicle_trim", data.get("trim")),
            target_soc=data.get("target_soc", 80),
            departure_time=legacy_time,
            departure_days=legacy_days,
            departure_times=departure_times,
            departure_priorities=departure_priorities,
            departure_min_battery_to_start=departure_min_battery_to_start,
            departure_consume_battery_level=departure_consume_battery_level,
            departure_stop_at_battery_floor=departure_stop_at_battery_floor,
            departure_limit_grid_import=departure_limit_grid_import,
            departure_preserve_home_battery=departure_preserve_home_battery,
            priority=priority,
            min_battery_to_start=min_battery_to_start,
            consume_battery_level=consume_battery_level,
            stop_at_battery_floor=stop_at_battery_floor,
            limit_grid_import=limit_grid_import,
            preserve_home_battery=preserve_home_battery,
            auto_apply_suggestions=data.get("auto_apply_suggestions") is True,
            max_grid_price_cents=max_grid_price,
            departure_max_grid_price_cents=departure_grid_prices,
            charger_type=data.get("charger_type", "tesla"),
            min_charge_amps=data.get("min_charge_amps", 5),
            max_charge_amps=data.get("max_charge_amps", 32),
            voltage=data.get("voltage", 230),
            phases=data.get("phases", 1),
            charger_switch_entity=data.get("charger_switch_entity"),
            charger_amps_entity=data.get("charger_amps_entity"),
            charger_status_entity=data.get("charger_status_entity"),
            ocpp_charger_id=data.get("ocpp_charger_id"),
            pre_charge_wake_entity=data.get("pre_charge_wake_entity"),
            pre_charge_wake_duration_seconds=data.get("pre_charge_wake_duration_seconds"),
            pre_charge_wake_on_service=data.get("pre_charge_wake_on_service"),
            pre_charge_wake_off_service=data.get("pre_charge_wake_off_service"),
            pre_charge_wake_on_service_data=data.get("pre_charge_wake_on_service_data"),
            pre_charge_wake_off_service_data=data.get("pre_charge_wake_off_service_data"),
        )
        if data.get("charge_from") in ("cheapest", "solar_battery", "solar_only"):
            settings.apply_canonical_source({
                "charge_from": data["charge_from"],
                "home_battery_floor": min(100, max(0, _safe_int(data.get("home_battery_floor"), 0))),
                "grid_after_floor": data.get("grid_after_floor") is True,
                "must_reach_by_departure": data.get("must_reach_by_departure") is True,
            })
        return settings


async def save_shared_auto_schedule_price_caps(store, updates: dict[str, float]) -> None:
    """Persist logical EV price ceilings in the existing Smart Schedule store."""
    from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID

    if not updates:
        return
    validated = {}
    for profile_id, value in updates.items():
        if profile_id not in (PROFILE_A_ID, PROFILE_B_ID) or isinstance(value, bool):
            raise ValueError("Invalid logical EV price ceiling")
        try:
            price = float(value)
        except (TypeError, ValueError) as err:
            raise ValueError("Invalid logical EV price ceiling") from err
        if not math.isfinite(price):
            raise ValueError("Invalid logical EV price ceiling")
        validated[profile_id] = price

    from .ev_store_lock import run_ev_store_transaction

    generations = vars(store).setdefault("_power_sync_ev_generations", {})
    captured = {profile_id: generations.get(profile_id, 0) for profile_id in validated}

    async def save():
        if any(generations.get(profile_id, 0) != generation
               for profile_id, generation in captured.items()):
            raise RuntimeError("Logical EV was deleted while saving price ceilings")
        stored = await store.async_load() or {}
        schedules = dict(stored.get("auto_schedule_settings", {}))
        for profile_id, price in validated.items():
            existing = schedules.get(profile_id)
            if existing is None:
                existing = AutoScheduleSettings(vehicle_id=profile_id).to_dict()
            schedules[profile_id] = {**existing, "max_grid_price_cents": price}
        await store.async_save({**stored, "auto_schedule_settings": schedules})

    await run_ev_store_transaction(store, save)


def project_optimizer_smart_plan(
    draft, intent, actions, watts, sources, retail_prices, interval, *, smart_overlap_slots=(),
):
    """Project accepted Smart slots, not independent Price/Solar allocations."""
    if not isinstance(draft, ChargingPlan) or not actions or len(watts) != len(actions):
        return None
    if any(len(sources.get(kind, ())) != len(actions) for kind in ("grid", "solar", "battery")):
        return None
    try:
        deadline = datetime.fromisoformat(str(draft.target_time))
    except (TypeError, ValueError):
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    deadline = deadline.astimezone(timezone.utc)
    windows = []
    window_sources: list[str | None] = [None] * len(actions)
    grid_energy = solar_energy = cost_cents = before_departure_kwh = 0.0
    for i, action in enumerate(actions):
        if watts[i] <= 1e-6:
            continue
        start = action.timestamp.astimezone(timezone.utc)
        end = min(deadline, actions[i + 1].timestamp.astimezone(timezone.utc)
                  if i + 1 < len(actions) else start + interval)
        if end <= start:
            continue
        hours = (end - start).total_seconds() / 3600
        energy = watts[i] / 1000 * hours
        before_departure_kwh += energy
        policy = intent
        if i < len(smart_overlap_slots) and smart_overlap_slots[i]:
            policy = getattr(intent, "smart_overlap", None)
            if policy is None:
                return None
        elif ((i < len(intent.opportunistic_slots) and intent.opportunistic_slots[i])
                or (i == 0 and intent.opportunity_power_kw > 0)):
            continue
        if i >= len(policy.max_power_kw) or policy.max_power_kw[i] <= 1e-6:
            continue
        grid_w, solar_w, battery_w = (sources[kind][i] for kind in ("grid", "solar", "battery"))
        if not math.isclose(grid_w + solar_w + battery_w, watts[i], abs_tol=1.0):
            return None
        policy_source = policy.window_source[i] if i < len(policy.window_source) else ""
        # A rate/source-share change is not a controller transition. Keep the
        # grid-capable controller for grid-eligible Smart slots, even if this
        # particular optimum uses all PV (and therefore grants zero paid kW).
        grid_slot = policy_source.startswith("grid_") or grid_w > 1e-6 or battery_w > 1e-6
        retail = retail_prices[i] if i < len(retail_prices) else None
        if grid_slot and (retail is None or not math.isfinite(retail)):
            return None
        price = 100 * retail if grid_slot and retail is not None else 0.0
        forecast_only_slots = getattr(policy, 'smart_optimizer_only_slots', ())
        admitted_free_grid = (i == 0 and policy_source == 'grid_free' and price <= 0
                              and not (forecast_only_slots and forecast_only_slots[0]))
        source = (policy_source if policy_source.startswith("grid_") and (policy_source != "grid_free" or admitted_free_grid)
                  else "grid_offpeak") if grid_slot else "solar_surplus"
        window_sources[i] = source
        grid_energy += grid_w / 1000 * hours
        solar_energy += solar_w / 1000 * hours
        cost_cents += grid_w / 1000 * hours * price
        windows.append(PlannedChargingWindow(
            start.isoformat(), end.isoformat(), source, watts[i] / 1000, energy, price, "optimizer",
        ))
    can_meet = before_departure_kwh + 1e-5 >= draft.energy_needed_kwh
    return replace(
        draft, windows=windows, estimated_grid_kwh=grid_energy,
        estimated_solar_kwh=solar_energy, estimated_cost_cents=cost_cents,
        can_meet_target=can_meet,
        warning=None if can_meet else "Target not covered by the current optimizer forecast",
    ), tuple(window_sources)


@dataclass
class AutoScheduleState:
    """Current state of auto-schedule execution for a vehicle."""
    vehicle_id: str
    is_charging: bool = False
    current_window: Optional[PlannedChargingWindow] = None
    current_plan: Optional[ChargingPlan] = None
    last_plan_update: Optional[datetime] = None
    last_decision: str = "idle"
    last_decision_reason: str = ""
    started_at: Optional[datetime] = None
    charging_generation: int = 0

    # Curtailment override management - track original export rule to restore after charging
    original_export_rule: Optional[str] = None
    curtailment_override_active: bool = False

    # Cached SoC - used when vehicle is asleep and can't report live SoC
    last_known_soc: Optional[int] = None
    last_soc_update: Optional[datetime] = None
    settings_revision: int = 0
    settings_write_pending: bool = False
    unshared_charge_intent_at: Optional[float] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for API."""
        return {
            "vehicle_id": self.vehicle_id,
            "is_charging": self.is_charging,
            "current_window": {
                "start_time": self.current_window.start_time,
                "end_time": self.current_window.end_time,
                "source": self.current_window.source,
                "price_cents_kwh": self.current_window.price_cents_kwh,
            } if self.current_window else None,
            "last_decision": self.last_decision,
            "last_decision_reason": self.last_decision_reason,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "original_export_rule": self.original_export_rule,
            "curtailment_override_active": self.curtailment_override_active,
            "last_known_soc": self.last_known_soc,
            "last_soc_update": self.last_soc_update.isoformat() if self.last_soc_update else None,
            "plan_summary": {
                "windows": len(self.current_plan.windows) if self.current_plan else 0,
                "estimated_solar_kwh": self.current_plan.estimated_solar_kwh if self.current_plan else 0,
                "estimated_grid_kwh": self.current_plan.estimated_grid_kwh if self.current_plan else 0,
                "estimated_cost_cents": self.current_plan.estimated_cost_cents if self.current_plan else 0,
                "battery_capacity_kwh": self.current_plan.battery_capacity_kwh if self.current_plan else None,
                "effective_battery_capacity_kwh": self.current_plan.effective_battery_capacity_kwh if self.current_plan else 60.0,
                "battery_capacity_source": self.current_plan.battery_capacity_source if self.current_plan else CAPACITY_SOURCE_DEFAULT_ESTIMATE,
            } if self.current_plan else None,
        }


def _vehicle_config_matches(vehicle_id: str | None, config_vehicle_id: str | None) -> bool:
    """Return True when a stored charger config belongs to this runtime vehicle."""
    return vehicle_ids_match(vehicle_id, config_vehicle_id)


def _vehicle_config_value(
    config: Mapping[str, Any],
    key: str,
    legacy_key: str,
    default: Any,
) -> Any:
    """Read a vehicle charger setting across app and legacy storage keys."""
    value = config.get(key)
    if value is not None:
        return value
    legacy_value = config.get(legacy_key)
    if legacy_value is not None:
        return legacy_value
    return default


def _observe_smart_schedule(function):
    """Observe completed policy evaluation without changing its result."""
    from functools import wraps
    @wraps(function)
    async def wrapped(self, vehicle_id, settings, live_status, current_price_cents):
        # Preserve a decision only if this evaluation actually refreshed it.
        # Early returns (e.g. missing SoC/load) otherwise leave an old denial
        # masquerading as a fresh decision for up to 90 seconds.
        records = None
        identity = str(vehicle_id or '').upper()
        if identity in {'SHARED_EV_PROFILE_A', 'SHARED_EV_PROFILE_B'}:
            from .actions import _smart_schedule_effective_authorizations
            records = _smart_schedule_effective_authorizations.get(self.config_entry.entry_id, {})
        previous = records.get(identity) if records is not None else None
        failed = False
        token = None
        trace_context = None
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                from .actions import _current_decision_trace, _decision_trace_id
                if _current_decision_trace() is None:
                    from uuid import uuid4
                    import asyncio
                    trace_context = _decision_trace_id
                    token = trace_context.set((asyncio.current_task(), uuid4().hex))
        except Exception:
            pass
        try:
            return await function(self, vehicle_id, settings, live_status, current_price_cents)
        except BaseException:
            failed = True
            raise
        finally:
            if previous is not None and records is not None and records.get(identity) is previous:
                records.pop(identity, None)
                entry = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {})
                coordinator = entry.get('optimization_coordinator')
                refresh = getattr(coordinator, '_schedule_settings_reoptimization', None)
                if getattr(coordinator, '_enabled', False) and callable(refresh):
                    coordinator._smart_availability_generation = getattr(coordinator, '_smart_availability_generation', 0) + 1
                    refresh()
            try:
                observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
                if observer is not None:
                    from .actions import _shared_smart_pause_without_draw

                    state = self._state.get(vehicle_id)
                    paused = _shared_smart_pause_without_draw(self.hass, self.config_entry, vehicle_id)
                    reported = getattr(state, 'last_decision', None)
                    if paused and reported in ('charging', 'started', 'switched'):
                        reported = 'waiting'
                    trace_id = None
                    try:
                        from .actions import _current_decision_trace
                        trace_id = _current_decision_trace()
                    except Exception:
                        pass
                    observer.emit('ev', {'event': 'smart_schedule_decision', 'trace_id': trace_id,
                        'reported_state': 'exception' if failed else reported,
                        'target_soc': settings.target_soc, 'price_cents': current_price_cents,
                        'battery_soc': live_status.get('battery_soc'),
                        'solar_power_w': live_status.get('solar_power'),
                        'grid_power_w': live_status.get('grid_power'),
                        'load_power_w': live_status.get('load_power'),
                        'is_charging': False if paused else getattr(state, 'is_charging', None)})
            except Exception:
                pass
            finally:
                if token is not None and trace_context is not None:
                    trace_context.reset(token)
    return wrapped


class AutoScheduleExecutor:
    """
    Automatically executes charging plans based on optimal windows.

    Integrates with:
    - ChargingPlanner for optimal window generation
    - PriceForecaster for Amber/Globird/FlowPower pricing
    - SolarForecaster for Solcast surplus predictions
    - Dynamic EV charging actions for actual control
    """

    def __init__(self, hass, config_entry, planner: ChargingPlanner):
        self.hass = hass
        self.config_entry = config_entry
        self.planner = planner

        # Settings per vehicle (loaded from storage)
        self._settings: Dict[str, AutoScheduleSettings] = {}
        # Fleet VINs discovered during settings load.  Runtime API/state
        # calls use this same identity set so a paired BLE alias cannot create
        # a second in-memory loadpoint.
        self._fleet_vins: tuple[str, ...] = ()
        self._resolved_ble_prefixes: tuple[str, ...] = ()

        # Runtime state per vehicle
        self._state: Dict[str, AutoScheduleState] = {}

        # Cached SoC values per vehicle (persisted to storage)
        # Used when vehicle is asleep and can't report live SoC
        self._cached_soc: Dict[str, dict] = {}  # {vehicle_id: {"soc": int, "updated": isoformat}}
        self._missing_soc_warned: set[str] = set()

        # Store reference for saving cached SoC
        self._store = None
        self._last_cache_save: Optional[datetime] = None
        self._cache_save_interval = timedelta(minutes=5)  # Save cache every 5 minutes max

        # Plan regeneration interval (regenerate every 5 minutes to match Amber/AEMO pricing)
        self._plan_update_interval = timedelta(minutes=5)

        # Variable charge rate tracking (per vehicle)
        self._current_charge_amps: Dict[str, int] = {}  # {vehicle_id: current_amps}
        self._charge_rate_change_threshold = 2  # Only change rate if diff >= 2 amps
        self._charger_capability_signatures: Dict[
            str, Tuple[bool, bool, int, int, int, str]
        ] = {}

        # Home-battery preservation is owned only by vehicles that Smart
        # Schedule is actively charging.  A future plan for an unavailable EV
        # must not hold the home battery at the vehicle's current SOC.
        self._active_charging_preserve_vehicles: set[str] = set()
        self._active_charging_preserve_reasons: Dict[str, str] = {}
        self._last_external_smart_schedule_stops: Dict[
            str, Tuple[str, float]
        ] = {}
        self._start_failure_state: Dict[str, Tuple[int, float]] = {}
        self._start_in_flight: set[str] = set()
        self._capability_refresh_coordinator = None

    def _settings_for_vehicle_vin(
        self,
        vehicle_vin: str,
    ) -> Optional[tuple[str, AutoScheduleSettings]]:
        """Return the enabled Smart Schedule loadpoint for one exact VIN."""
        normalized_vin = str(vehicle_vin or "").upper()
        for vehicle_id, settings in self._settings.items():
            if not settings.enabled:
                continue
            try:
                resolved_vin = self._resolve_vehicle_vin(vehicle_id)
            except (AttributeError, KeyError, TypeError):
                continue
            if str(resolved_vin or "").upper() == normalized_vin:
                return vehicle_id, settings
        return None

    async def _resolve_capability_refresh_vin(
        self,
        vehicle_vin: str,
    ) -> Optional[dict]:
        """Resolve capability for the Smart Schedule loadpoint owning a VIN."""
        match = self._settings_for_vehicle_vin(vehicle_vin)
        if match is None:
            return None
        vehicle_id, settings = match
        return await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )

    async def _capability_refresh_still_eligible(
        self,
        vehicle_vin: str,
        connector_serial: str,
    ) -> bool:
        """Fail closed when a probe's exact loadpoint or policy changes."""
        from ..const import CONF_MONITORING_MODE
        from .actions import _tesla_physical_charging_snapshot
        from .ev_ownership import get_ev_ownership, manual_stop_hold_reason

        if self.config_entry.options.get(
            CONF_MONITORING_MODE,
            self.config_entry.data.get(CONF_MONITORING_MODE, False),
        ):
            return False
        match = self._settings_for_vehicle_vin(vehicle_vin)
        if match is None:
            return False
        vehicle_id, _settings = match
        state = self.get_state(vehicle_id)
        if state.is_charging or vehicle_id in getattr(self, "_start_in_flight", set()):
            return False
        if manual_stop_hold_reason(
            self.hass, self.config_entry, vehicle_vin
        ):
            return False
        _lease_id, lease = get_ev_ownership(
            self.hass, self.config_entry, vehicle_vin
        )
        if lease is not None:
            return False
        recovered = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("ev_recovered_ownership", {})
        )
        if isinstance(recovered, Mapping) and vehicle_vin in recovered:
            return False
        capability = await self._resolve_capability_refresh_vin(vehicle_vin)
        if not capability or str(
            capability.get("active_wall_connector_serial") or ""
        ).upper() != str(connector_serial or "").upper():
            return False
        if not capability.get("capability_refresh_required"):
            return False
        snapshot = _tesla_physical_charging_snapshot(
            self.hass,
            self.config_entry,
            vehicle_vin,
            {"charger_type": "tesla", "vehicle_vin": vehicle_vin},
        )
        return not bool(snapshot.get("charging") or snapshot.get("measurements"))

    def _invalidate_capability_refresh_plan(self, vehicle_id: str) -> None:
        """Force the next evaluation to rebuild a newly measured plan."""
        state = self.get_state(vehicle_id)
        state.current_plan = None
        state.current_window = None
        self._charger_capability_signatures.pop(vehicle_id, None)
        _LOGGER.info(
            "Auto-schedule: refreshed active charger capability for %s; "
            "regenerating the plan",
            vehicle_id,
        )

    def _get_capability_refresh_coordinator(self):
        """Create the refresh coordinator lazily for lightweight test adapters."""
        coordinator = getattr(self, "_capability_refresh_coordinator", None)
        if coordinator is None:
            from .ev_capability_refresh import TeslaCapabilityRefreshCoordinator

            coordinator = TeslaCapabilityRefreshCoordinator(
                self.hass,
                self.config_entry,
                resolve_capability=self._resolve_capability_refresh_vin,
                is_eligible=self._capability_refresh_still_eligible,
                invalidate_plan=self._invalidate_capability_refresh_plan,
            )
            self._capability_refresh_coordinator = coordinator
        return coordinator

    def _resolve_vehicle_vin(self, vehicle_id: str) -> Optional[str]:
        """Resolve sequential vehicle_id to actual VIN or BLE identifier.

        The auto-schedule stores vehicle IDs as sequential numbers (e.g. "1", "3").
        This maps them to the actual VIN or BLE identifier needed by
        is_ev_plugged_in() and get_ev_location().
        """
        from ..const import (
            CONF_EV_PROVIDER,
            EV_PROVIDER_FLEET_API,
            EV_PROVIDER_BOTH,
            EV_PROVIDER_TESLA_BLE,
        )

        # Already a BLE identifier or VIN — return as-is
        if vehicle_id and vehicle_id.startswith("ble_"):
            return vehicle_id
        if vehicle_id and len(vehicle_id) == 17 and vehicle_id.isalnum():
            return vehicle_id

        # Resolve sequential number to BLE prefix
        config = dict(self.config_entry.options) if self.config_entry else {}
        ev_provider = config.get(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)

        vehicle_num = 0
        fleet_vins: list[str] = []

        # Fleet API vehicles numbered first (same order as EVVehiclesView)
        if ev_provider in (EV_PROVIDER_FLEET_API, EV_PROVIDER_BOTH):
            from homeassistant.helpers import device_registry as dr
            device_registry = dr.async_get(self.hass)
            seen_vins: set[str] = set()
            for device in iter_device_entries(device_registry):
                for identifier in device.identifiers:
                    if len(identifier) < 2:
                        continue
                    domain = identifier[0]
                    id_str = str(identifier[1])
                    vin_key = id_str.strip().lower()
                    if (
                        domain in TESLA_INTEGRATIONS
                        and len(id_str) == 17
                        and not id_str.isdigit()
                        and vin_key not in seen_vins
                    ):
                        seen_vins.add(vin_key)
                        fleet_vins.append(id_str)
                        vehicle_num += 1
                        if str(vehicle_num) == str(vehicle_id):
                            return id_str
                        break

        # BLE vehicles follow fleet vehicles
        if ev_provider in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
            ble_prefixes = resolve_ble_prefixes(self.hass, config)
            paired_prefixes = (
                {
                    prefix
                    for fleet_vin in fleet_vins
                    if (
                        prefix := vehicle_ble_prefix(
                            config,
                            fleet_vin,
                            fleet_vins,
                            ble_prefixes,
                        )
                    )
                }
                if ev_provider == EV_PROVIDER_BOTH
                else set()
            )
            for prefix in ble_prefixes:
                if prefix in paired_prefixes:
                    continue
                vehicle_num += 1
                if str(vehicle_num) == str(vehicle_id):
                    return f"ble_{prefix}"

        _LOGGER.debug(f"Could not resolve vehicle_id {vehicle_id} to VIN/BLE identifier")
        return None

    def _power_to_amps(
        self,
        power_w: float,
        voltage: int = 230,
        phases: int = 1,
        max_amps: int = 32,
        min_amps: int = 5,
    ) -> int:
        """
        Convert power in watts to charging amps.

        Args:
            power_w: Power in watts
            voltage: Voltage (default 230V for Australia)
            phases: Number of phases (1 or 3)
            max_amps: Maximum charge amps for this vehicle's charger

        Returns:
            Charging amps (clamped to the configured min/max range)
        """
        if power_w <= 0:
            return 0

        # P = V * I * phases (for AC charging)
        amps = power_w / (voltage * phases)

        # Clamp to the configured per-vehicle current range. Different charger
        # backends can have a minimum above Tesla's usual 5A floor.
        # Apply the ceiling last so even malformed legacy data with min > max
        # can never command above the configured maximum.
        amps = min(max_amps, max(min_amps, int(amps)))

        return amps

    def _power_to_amps_for_settings(
        self,
        power_w: float,
        settings: "AutoScheduleSettings",
    ) -> int:
        """Convert watts to amps using the vehicle's charger configuration."""
        return self._power_to_amps(
            power_w,
            settings.voltage,
            settings.phases,
            settings.max_charge_amps,
            settings.min_charge_amps,
        )

    async def _set_vehicle_charge_rate(
        self,
        vehicle_id: str,
        power_w: float,
        settings: "AutoScheduleSettings",
    ) -> bool:
        """
        Set the charging rate for a vehicle based on target power.

        Supports:
        - Tesla Fleet API
        - Tesla BLE
        - Teslemetry

        Args:
            vehicle_id: Vehicle identifier (VIN)
            power_w: Target charging power in watts
            settings: Vehicle's auto-schedule settings

        Returns:
            True if charge rate was set successfully
        """
        from .actions import _set_vehicle_amps

        opts = {**self.config_entry.data, **self.config_entry.options}
        if _effective_auto_schedule_charger_type(settings, opts) is None:
            return False
        active_charger = await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )
        effective_max_amps = (
            active_charger["max_charge_amps"]
            if active_charger is not None
            else settings.max_charge_amps
        )
        effective_voltage = (
            active_charger["voltage"]
            if active_charger is not None
            else settings.voltage
        )
        effective_phases = (
            active_charger["phases"]
            if active_charger is not None
            else settings.phases
        )
        target_amps = self._power_to_amps(
            power_w,
            effective_voltage,
            effective_phases,
            effective_max_amps,
            settings.min_charge_amps,
        )

        if target_amps == 0:
            return False

        # Check if rate change is significant enough
        current_amps = self._current_charge_amps.get(vehicle_id, 0)
        if abs(target_amps - current_amps) < self._charge_rate_change_threshold:
            _LOGGER.debug(
                f"Charge rate change too small ({current_amps}A → {target_amps}A), skipping"
            )
            return True  # Not an error, just no change needed

        # Set the charge rate — resolve to actual VIN/BLE identifier
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id) if vehicle_id != "_default" else None
        opts = {**self.config_entry.data, **self.config_entry.options}
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        if charger_type is None:
            return False
        params = {
            "owner_mode": "smart_schedule",
            "current_charge_amps": current_amps,
            "vehicle_vin": vehicle_vin,
            "amps": target_amps,
            "min_charge_amps": settings.min_charge_amps,
            "configured_max_charge_amps": settings.max_charge_amps,
            "max_charge_amps": effective_max_amps,
            "max_charge_amps_source": (
                active_charger["max_charge_amps_source"]
                if active_charger is not None
                else "configured_charger"
            ),
            "voltage": effective_voltage,
            "phases": effective_phases,
            "allow_stale_entity_max_override": bool(
                active_charger
                and active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger
                and active_charger.get("prefer_vin_scoped_current_control")
            ),
            "charger_type": charger_type,
            "charger_switch_entity": settings.charger_switch_entity,
            "charger_amps_entity": settings.charger_amps_entity,
            "charger_status_entity": settings.charger_status_entity,
            "ocpp_charger_id": settings.ocpp_charger_id,
            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
        }
        if charger_type == "generic" and settings.charger_type == "sigenergy":
            params["vehicle_id"] = "generic_ev"  # Use configured entities, not the retired route's fields.
        params = _with_configured_charger_entities(self.hass, params, opts, charger_type)
        if charger_type == "sigenergy" and not params.get("supports_rate_control", True):
            _LOGGER.debug(
                "Auto-schedule: Sigenergy EVDC rate update skipped; charger uses one-shot control"
            )
            return True

        if charger_type == "tesla":
            location = await get_ev_location(
                self.hass,
                self.config_entry,
                vehicle_vin,
            )
            if location not in ("home", "unknown"):
                _LOGGER.info(
                    "Auto-schedule leaving %s outside automation scope while away (%s); "
                    "skipping charge-rate update",
                    vehicle_id,
                    location,
                )
                return False

        try:
            success = await _set_vehicle_amps(
                self.hass, self.config_entry, vehicle_vin or vehicle_id, target_amps, params
            )

            if success:
                self._current_charge_amps[vehicle_id] = target_amps
                _LOGGER.info(
                    f"⚡ Variable charge rate: Set {vehicle_id} to {target_amps}A "
                    f"({power_w/1000:.1f}kW @ {settings.voltage}V/{settings.phases}ph)"
                )
                return True
            else:
                _LOGGER.warning(f"Failed to set charge rate for {vehicle_id}")
                return False

        except Exception as e:
            _LOGGER.error(f"Error setting charge rate for {vehicle_id}: {e}")
            return False

    def _supports_canonical_source(self, vehicle_id: str) -> bool:
        from .shared_loadpoint import binding_for_entry, PROFILE_A_ID, PROFILE_B_ID

        entry = self.config_entry
        if entry is None:
            return False
        opts = {**entry.data, **entry.options}
        backend = _configured_charger_type(opts)
        physical = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}.get(backend)
        if physical is None or (backend == "sigenergy" and str(opts.get("sigenergy_charger_type") or "evac").lower() != "evac"):
            return False
        if binding_for_entry(entry) is not None:
            return vehicle_id in (PROFILE_A_ID, PROFILE_B_ID)
        return vehicle_id == physical

    async def load_settings(self, store) -> None:
        """Load settings from storage."""
        self._store = store  # Store reference for saving cached SoC later
        migrated: dict[str, dict] = {}

        try:
            stored_data = await store.async_load() if hasattr(store, 'async_load') else {}
            if not stored_data:
                stored_data = {}

            fleet_vins: list[str] = []
            try:
                discovered_vehicles = await discover_all_tesla_vehicles(
                    self.hass,
                    self.config_entry,
                )
                fleet_vins = list(dict.fromkeys(
                    str(vehicle.get("vin") or "").strip()
                    for vehicle in discovered_vehicles or []
                    if str(vehicle.get("vin") or "").strip()
                    and not str(vehicle.get("vin") or "").strip().startswith("ble_")
                ))
            except Exception as err:
                _LOGGER.debug(
                    "Auto-schedule Fleet VIN discovery unavailable during load: %s",
                    err,
                )
            self._fleet_vins = tuple(fleet_vins)
            resolved_prefixes = _configured_ble_prefixes(
                self.config_entry,
                None,
                hass=self.hass,
            )
            self._resolved_ble_prefixes = tuple(resolved_prefixes)

            storage_changed = _normalize_stored_auto_schedule_ids(
                self.hass,
                self.config_entry,
                stored_data,
                fleet_vins=self._fleet_vins,
                resolved_prefixes=resolved_prefixes,
            )
            auto_schedule_data = stored_data.get("auto_schedule_settings", {})
            from ..ev_mode_settings import canonical_smart_source, SMART_LEGACY_DAY_KEYS

            for vehicle_id, settings_dict in auto_schedule_data.items():
                normalized_settings = {
                    **settings_dict,
                    "vehicle_id": vehicle_id,
                }
                model = AutoScheduleSettings.from_dict(normalized_settings)
                if model._canonical_source is None and self._supports_canonical_source(vehicle_id):
                    model.apply_canonical_source(canonical_smart_source(model.to_dict()))
                    migrated[vehicle_id] = settings_dict
                self._settings[vehicle_id] = model
                self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)

            # A configured Generic Charger is a supported Smart Schedule
            # loadpoint even before it has saved schedule settings.  Expose a
            # disabled runtime candidate so the UI can create its first
            # departure schedule; do not persist it or evaluate a command.
            opts = {
                **getattr(self.config_entry, "data", {}),
                **getattr(self.config_entry, "options", {}),
            }
            if (
                _configured_charger_type(opts) == "generic"
                and "generic_ev" not in self._settings
            ):
                self._settings["generic_ev"] = self._default_settings("generic_ev")
                self._settings["generic_ev"].charger_type = "generic"
                self._state["generic_ev"] = AutoScheduleState(
                    vehicle_id="generic_ev"
                )

            # Physical charger settings are stored in AutomationStore by the app,
            # while auto_schedule_settings live in the HA Store passed here.
            # Sync them immediately so restored plans do not fall back to 32A.
            for vehicle_id, settings in self._settings.items():
                self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
                self.resolve_vehicle_capacity(vehicle_id, settings)

            # Load cached SoC values
            self._cached_soc = stored_data.get("cached_vehicle_soc", {})

            # Restore last known SoC to state from cache
            # Create state entries for vehicles with cached SOC even if no settings exist
            for vehicle_id, soc_data in self._cached_soc.items():
                if vehicle_id not in self._state:
                    self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)

                self._state[vehicle_id].last_known_soc = soc_data.get("soc")
                if soc_data.get("updated"):
                    try:
                        self._state[vehicle_id].last_soc_update = datetime.fromisoformat(soc_data["updated"])
                    except (ValueError, TypeError):
                        pass

            if self._cached_soc:
                soc_summary = ', '.join(f"{v}={d.get('soc')}%" for v, d in self._cached_soc.items())
                _LOGGER.info(f"Restored cached SoC for {len(self._cached_soc)} vehicles: {soc_summary}")

            needs_save = storage_changed
            if needs_save:
                await self.save_settings(store, raise_errors=bool(migrated))
            elif migrated:
                from .ev_store_lock import run_ev_store_transaction

                async def persist_migration():
                    latest = await store.async_load() or {}
                    profiles = dict(latest.get("auto_schedule_settings") or {})
                    for vehicle_id, original in migrated.items():
                        if profiles.get(vehicle_id) != original:
                            raise OSError("Smart Schedule settings changed during policy migration")
                        profiles[vehicle_id] = self._settings[vehicle_id].to_storage_dict(original)
                    await store.async_save({**latest, "auto_schedule_settings": profiles})
                    from homeassistant.helpers.storage import Store

                    if isinstance(store, Store):
                        reader = Store(store.hass, store.version, store.key, minor_version=store.minor_version)
                        persisted = (await reader.async_load() or {}).get("auto_schedule_settings", {})
                        if any(persisted.get(key) != profiles[key] for key in migrated):
                            raise OSError("Smart Schedule policy migration was not persisted")

                await run_ev_store_transaction(store, persist_migration)
            for vehicle_id, old in migrated.items():
                dropped = sorted(key for key in SMART_LEGACY_DAY_KEYS if old.get(key))
                current = self._settings[vehicle_id]
                if dropped or old.get("consume_battery_level") or old.get("min_battery_to_start"):
                    _LOGGER.warning(
                        "Smart Schedule %s migrated to %s; removed weekday fields %s; EV consume floor %s%% → %s%%",
                        vehicle_id, (current._canonical_source or {}).get("charge_from"), ", ".join(dropped) or "none",
                        old.get("consume_battery_level", 0), current.consume_battery_level,
                    )

            _LOGGER.debug(f"Loaded auto-schedule settings for {len(self._settings)} vehicles")
        except Exception as e:
            _LOGGER.error(f"Failed to load auto-schedule settings: {e}")
            # Do not execute newly migrated policy when its save was not
            # confirmed. Startup/reload can retry the same legacy rows.
            for vehicle_id in migrated:
                self._settings[vehicle_id].enabled = False

    async def save_settings(self, store, *, raise_errors: bool = False) -> None:
        """Save settings to storage under the EV transaction lock."""
        from .ev_store_lock import run_ev_store_transaction

        await run_ev_store_transaction(
            store, lambda: AutoScheduleExecutor._save_settings_locked(self, store, raise_errors=raise_errors)
        )

    async def _save_settings_locked(self, store, *, raise_errors: bool = False) -> None:
        try:
            stored_data = await store.async_load() if hasattr(store, 'async_load') else {}
            if not stored_data:
                stored_data = {}

            auto_schedule_data = {}
            for vehicle_id, settings in self._settings.items():
                auto_schedule_data[vehicle_id] = settings.to_storage_dict(
                    (stored_data.get("auto_schedule_settings") or {}).get(vehicle_id)
                )

            stored_data["auto_schedule_settings"] = auto_schedule_data

            # Save cached SoC values
            stored_data["cached_vehicle_soc"] = self._cached_soc

            if hasattr(store, 'async_save'):
                store._data = stored_data
                await store.async_save(stored_data)
                if raise_errors:
                    from homeassistant.helpers.storage import Store

                    if isinstance(store, Store):
                        reader = Store(store.hass, store.version, store.key, minor_version=store.minor_version)
                        if (await reader.async_load() or {}).get("auto_schedule_settings") != auto_schedule_data:
                            raise OSError("Smart Schedule settings were not persisted")

            _LOGGER.debug(f"Saved auto-schedule settings for {len(self._settings)} vehicles")
        except Exception as e:
            _LOGGER.error(f"Failed to save auto-schedule settings: {e}")
            if raise_errors:
                raise

    def _settings_vehicle_id(self, vehicle_id: str) -> str:
        return _canonical_auto_schedule_vehicle_id(
            getattr(self, "hass", None),
            getattr(self, "config_entry", None),
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )

    def enabled_target_soc(self, vehicle_id: str) -> int | None:
        """Read the vehicle's saved enabled target without creating settings."""
        settings = self._settings.get(self._settings_vehicle_id(vehicle_id))
        return settings.target_soc if settings is not None and settings.enabled else None

    def claims_unshared_solar_candidate(self, vehicle_id: str | None, charger_type: str | None) -> bool:
        """Leave the exact unshared charger to a fresh Smart start decision."""
        from .shared_loadpoint import validate_shared_loadpoint_options

        if vehicle_id is None or (charger_type, vehicle_id) not in {
            ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
        }:
            return False
        entry = self.config_entry
        opts = {**entry.data, **entry.options}
        if (validate_shared_loadpoint_options(opts) is not None
                or _configured_charger_type(opts) != charger_type
                or (charger_type == "sigenergy"
                    and str(opts.get("sigenergy_charger_type") or "evac").lower() != "evac")):
            return False
        settings = self._settings.get(vehicle_id)
        state = self._state.get(vehicle_id)
        if (settings is None or not settings.enabled or state is None
                or state.settings_write_pending or state.unshared_charge_intent_at is None):
            return False
        return 0 <= time.monotonic() - state.unshared_charge_intent_at <= SMART_SCHEDULE_CLAIM_MAX_AGE_SECONDS

    def get_settings(self, vehicle_id: str) -> AutoScheduleSettings:
        """Get settings for a vehicle, creating defaults if needed."""
        vehicle_id = self._settings_vehicle_id(vehicle_id)
        if vehicle_id not in self._settings:
            self._settings[vehicle_id] = self._default_settings(vehicle_id)
            self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)
        settings = self._settings[vehicle_id]
        self.resolve_vehicle_capacity(vehicle_id, settings)
        return settings

    def _default_settings(self, vehicle_id: str) -> AutoScheduleSettings:
        settings = AutoScheduleSettings(vehicle_id=vehicle_id)
        if getattr(self, "_store", None) is not None and self._supports_canonical_source(vehicle_id):
            from ..ev_mode_settings import canonical_smart_source

            settings.apply_canonical_source(canonical_smart_source(settings.to_dict()))
        return settings

    async def async_save_settings_update(
        self, store, vehicle_id: str, updates: dict, *, toggle: bool = False,
    ) -> tuple[AutoScheduleSettings, bool]:
        """Commit a Smart Schedule patch before exposing it to runtime readers."""
        from copy import deepcopy
        from homeassistant.helpers.storage import Store
        from ..ev_mode_settings import (
            SMART_MOBILE_SOURCE_FIELDS, check_smart_settings_precondition,
            smart_mobile_settings_patch,
        )
        from .ev_store_lock import run_ev_store_transaction

        async def commit():
            identifier = self._settings_vehicle_id(vehicle_id)
            previous = self._settings.get(identifier)
            original = previous if previous is not None else self._default_settings(identifier)
            candidate = deepcopy(original)
            patch = {"enabled": not original.enabled} if toggle else updates
            guarded = "expected_settings" in updates
            mobile = bool(SMART_MOBILE_SOURCE_FIELDS & updates.keys()) and not toggle
            if original._canonical_source is not None:
                if guarded:
                    if toggle:
                        raise ValueError("A guarded toggle requires an explicit enabled value")
                    check_smart_settings_precondition(candidate.to_dict(), updates)
            elif mobile:
                patch = smart_mobile_settings_patch(original.to_dict(), updates)
            elif guarded:
                if toggle:
                    raise ValueError("A guarded toggle requires an explicit enabled value")
                check_smart_settings_precondition(original.to_dict(), updates)
                patch = {key: value for key, value in updates.items() if key != "expected_settings"}
            self._apply_settings_update(candidate, patch, explicit_battery_rules=guarded or mobile)
            if (guarded or mobile) and previous is not None and candidate == original:
                return previous, False
            self.resolve_vehicle_capacity(identifier, candidate)
            changed = candidate != original
            state = self.get_state(identifier)
            try:
                if changed:
                    state.settings_write_pending = True
                    self._invalidate_settings_plan(identifier, state)
                stored = dict(await store.async_load() or {}) if hasattr(store, "async_load") else {}
                profiles = dict(stored.get("auto_schedule_settings") or {})
                for other_id, settings in self._settings.items():
                    if other_id not in profiles and other_id != identifier:
                        profiles[other_id] = settings.to_storage_dict()
                if candidate._canonical_source is not None:
                    profiles[identifier] = candidate.to_storage_dict(profiles.get(identifier))
                elif mobile and isinstance(profiles.get(identifier), dict):
                    profiles[identifier] = {**profiles[identifier], **candidate.to_dict()}
                else:
                    profiles[identifier] = candidate.to_dict()
                stored["auto_schedule_settings"] = profiles
                await store.async_save(stored)
                if isinstance(store, Store):
                    # HA may defer or suppress a failed save; the writing Store
                    # can still report buffered data. Read the same key afresh.
                    reader = Store(store.hass, store.version, store.key, minor_version=store.minor_version)
                    saved_profiles = (await reader.async_load() or {}).get("auto_schedule_settings", {})
                    if saved_profiles.get(identifier) != profiles[identifier]:
                        raise OSError("Smart Schedule settings were not persisted")
            finally:
                state.settings_write_pending = False

            if previous is None:
                self._settings[identifier] = candidate
                return candidate, changed
            vars(previous).update(vars(candidate))
            return previous, changed

        return await run_ev_store_transaction(store, commit)

    def update_settings(self, vehicle_id: str, updates: dict) -> AutoScheduleSettings:
        """Publish settings written by a caller holding the EV transaction lock."""
        from copy import deepcopy

        vehicle_id = self._settings_vehicle_id(vehicle_id)
        settings = self.get_settings(vehicle_id)
        candidate = deepcopy(settings)
        self._apply_settings_update(candidate, updates)
        self.resolve_vehicle_capacity(vehicle_id, candidate)
        changed = candidate != settings
        vars(settings).update(vars(candidate))
        if changed and self._shared_smart_optimizer(vehicle_id) is not None:
            self._invalidate_settings_plan(vehicle_id, self.get_state(vehicle_id))
        return settings

    def _apply_settings_update(
        self, settings: AutoScheduleSettings, updates: dict, *, explicit_battery_rules: bool = False,
    ) -> None:
        """Normalize known fields without allowing a patch to change identity."""

        updates = dict(updates)
        if settings._canonical_source is not None:
            from ..ev_mode_settings import canonical_smart_settings_patch

            updates, source = canonical_smart_settings_patch(settings.to_dict(), updates)
            settings.apply_canonical_source(source)
        updates.pop("vehicle_id", None)
        updates.pop("_canonical_source", None)
        if "auto_apply_suggestions" in updates and type(updates["auto_apply_suggestions"]) is not bool:
            raise ValueError("auto_apply_suggestions must be true or false")
        if "max_grid_price_cents" in updates:
            updates["max_grid_price_cents"] = finite_price_cents(updates["max_grid_price_cents"], "max_grid_price_cents")
        if "departure_max_grid_price_cents" in updates:
            updates["departure_max_grid_price_cents"] = _departure_grid_prices(updates["departure_max_grid_price_cents"])
        battery_edit = updates.keys() & {
            "preserve_home_battery", "consume_battery_level",
            "departure_preserve_home_battery", "departure_consume_battery_level",
        }
        previous_conflicts = settings.conflicting_battery_rules() if battery_edit else {}

        for key, value in updates.items():
            if key in (
                "battery_capacity_kwh",
                "charger_fallback_battery_capacity_kwh",
            ):
                value = validate_ev_battery_capacity(value)
            if key == "priority" and isinstance(value, str):
                try:
                    value = ChargingPriority(value)
                except ValueError:
                    continue
            if key == "departure_times" and isinstance(value, dict):
                # Convert string keys from JSON to int day indices
                value = {int(k): v for k, v in value.items()}
            if key == "departure_priorities" and isinstance(value, dict):
                # Convert string keys from JSON to int day indices
                value = {int(k): v for k, v in value.items()}
            if key == "departure_limit_grid_import" and isinstance(value, dict):
                value = {int(k): bool(v) for k, v in value.items()}
            if key == "departure_min_battery_to_start" and isinstance(value, dict):
                value = {int(k): int(v) for k, v in value.items()}
            if key == "departure_consume_battery_level" and isinstance(value, dict):
                value = {int(k): int(v) for k, v in value.items()}
            if key == "departure_stop_at_battery_floor" and isinstance(value, dict):
                value = {int(k): bool(v) for k, v in value.items()}
            if key == "departure_preserve_home_battery" and isinstance(value, dict):
                value = {int(k): bool(v) for k, v in value.items()}
            # Backward compat: map old field names to new ones
            if key == "home_battery_minimum":
                key = "min_battery_to_start"
            if key == "no_grid_import":
                key = "limit_grid_import"
            if key == "departure_no_grid_import" and isinstance(value, dict):
                key = "departure_limit_grid_import"
                value = {int(k): bool(v) for k, v in value.items()}
            if key == "departure_home_battery_min" and isinstance(value, dict):
                key = "departure_min_battery_to_start"
                value = {int(k): int(v) for k, v in value.items()}
            if key in AutoScheduleSettings.__dataclass_fields__:
                previous_value = getattr(settings, key)
                setattr(settings, key, value)
                if explicit_battery_rules:
                    # Guarded editors should never rewrite a paired, unedited
                    # field or turn a blank weekday into an implicit override.
                    continue
                if key == "preserve_home_battery" and bool(value):
                    settings.consume_battery_level = 0
                elif key == "consume_battery_level" and _safe_int(value, 0) > 0:
                    settings.preserve_home_battery = False
                elif key == "departure_preserve_home_battery" and isinstance(value, dict):
                    for day, preserve in value.items():
                        if preserve and previous_value.get(day) != preserve:
                            settings.departure_consume_battery_level[day] = 0
                elif key == "departure_consume_battery_level" and isinstance(value, dict):
                    for day, consume_level in value.items():
                        if consume_level > 0 and previous_value.get(day) != consume_level:
                            settings.departure_preserve_home_battery[day] = False

        if battery_edit:
            for day, floor in settings.conflicting_battery_rules().items():
                if previous_conflicts.get(day) != floor:
                    raise ValueError(
                        f"On {day_name[day]}, keep the home battery for the house or allow the car to use it. "
                        "Change the conflicting weekday or vehicle default."
                    )

        if "departure_times" not in updates and ("departure_time" in updates or "departure_days" in updates):
            settings.departure_times = (
                dict.fromkeys(settings.departure_days or [], settings.departure_time)
                if settings.departure_time else {}
            )
        if any(key in updates for key in ("departure_times", "departure_time", "departure_days")):
            # Apply after all fields so stale compatibility aliases cannot
            # revive a cleared deadline regardless of JSON field order.
            settings.departure_time = next(iter(settings.departure_times.values()), None)
            settings.departure_days = sorted(settings.departure_times)

    def _invalidate_settings_plan(self, vehicle_id: str, state: AutoScheduleState) -> None:
        # An awaited write or forecast must not leave the old draft authorized.
        # Keep an active session's bookkeeping for its existing controller.
        state.settings_revision += 1
        state.unshared_charge_intent_at = None
        state.current_plan = None
        state.last_plan_update = None
        if not state.is_charging:
            state.current_window = None
        coordinator = self._shared_smart_optimizer(vehicle_id)
        if coordinator is not None:
            from .actions import _smart_schedule_effective_authorizations

            (getattr(coordinator, "_adopted_smart_handover", None) or {}).pop(vehicle_id, None)
            records = _smart_schedule_effective_authorizations.get(self.config_entry.entry_id, {})
            records.pop(vehicle_id.upper(), None)
            coordinator._smart_availability_generation = getattr(coordinator, "_smart_availability_generation", 0) + 1

    def _shared_smart_optimizer(self, vehicle_id: str):
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

        entry = getattr(self, "config_entry", None)
        hass = getattr(self, "hass", None)
        if (entry is None or hass is None or vehicle_id not in (PROFILE_A_ID, PROFILE_B_ID)
                or binding_for_entry(entry) is None):
            return None
        coordinator = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id, {}).get("optimization_coordinator")
        return coordinator if getattr(coordinator, "_enabled", False) else None

    def request_shared_smart_replan(self, vehicle_id: str) -> None:
        """Replan after a settings transaction has regenerated the draft."""
        coordinator = self._shared_smart_optimizer(vehicle_id)
        if coordinator is not None:
            coordinator._smart_availability_generation = getattr(coordinator, "_smart_availability_generation", 0) + 1
            coordinator._schedule_settings_reoptimization()

    def get_state(self, vehicle_id: str) -> AutoScheduleState:
        """Get current state for a vehicle."""
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            getattr(self, "hass", None),
            getattr(self, "config_entry", None),
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        if vehicle_id not in self._state:
            self._state[vehicle_id] = AutoScheduleState(vehicle_id=vehicle_id)
        return self._state[vehicle_id]

    def adopt_observed_shared_session(
        self, vehicle_id: str, observed_at: datetime | None
    ) -> bool:
        """Mark a proven external shared session as Smart Schedule-owned.

        This updates bookkeeping only; it deliberately emits no physical command.
        """
        state = self.get_state(vehicle_id)
        if state.is_charging:
            return False
        state.charging_generation += 1
        state.is_charging = True
        state.started_at = observed_at or dt_util.now()
        state.last_decision = "charging"
        state.last_decision_reason = "Adopted observed external Smart Schedule session"
        _bind_shared_executor_runtime(self, state, vehicle_id, "smart_schedule")
        return True

    def get_execution_plan(self, vehicle_id: str, state: AutoScheduleState) -> ChargingPlan | None:
        """Resolve the accepted optimizer view without feeding it back into planning."""
        if getattr(state, "settings_write_pending", False):
            return None
        draft = state.current_plan
        entry = getattr(self, "config_entry", None)
        if draft is None or entry is None:
            return draft
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry, resolve_active_shared_profile

        if (vehicle_id in (PROFILE_A_ID, PROFILE_B_ID) and binding_for_entry(entry) is not None
                and resolve_active_shared_profile(self.hass, entry) != vehicle_id):
            return None  # Pending planning identity is never an execution fallback.
        data = getattr(getattr(self, "hass", None), "data", {}).get(DOMAIN, {})
        coordinator = data.get(entry.entry_id, {}).get("optimization_coordinator")
        if not getattr(coordinator, "_enabled", False):
            return draft
        if getattr(draft, "standalone_no_grid", False):
            return None  # Wait for a unified-planner input after enabling it.
        record = (getattr(coordinator, "_adopted_smart_handover", None) or {}).get(vehicle_id) or {}
        updated = record.get("schedule_updated")
        inputs_at = record.get("inputs_at", updated)
        original = record.get("input_plan")
        same_request = original is draft
        if isinstance(original, ChargingPlan) and isinstance(draft, ChargingPlan):
            # A new preview is advisory. Retain the exact solved schedule and
            # its source permissions, never promote the new preview itself.
            same_request = (original.settings_revision == state.settings_revision
                            and (original.execution_demand() == draft.execution_demand()
                                 or (record.get("selector_changed") is not None
                                     and original.execution_policy() == draft.execution_policy()
                                     and original.current_soc is not None
                                     and draft.current_soc is not None
                                     and 0 <= original.current_soc < original.target_soc
                                     and 0 <= draft.current_soc < draft.target_soc)))
        if (updated is not None and inputs_at is not None and same_request
                and updated == getattr(getattr(coordinator, "_current_schedule", None), "last_updated", None)
                and -60 <= dt_util.now().timestamp() - inputs_at.timestamp()
                <= 120 * getattr(getattr(coordinator, "_config", None), "interval_minutes", 5)):
            if record.get("optimizer_only_starts") or record.get("selector_changed") is not None:
                binding = binding_for_entry(self.config_entry)
                selected = resolve_active_shared_profile(self.hass, self.config_entry) if binding else None
                selector = self.hass.states.get(binding.connected_vehicle_entity) if binding else None
                changed = getattr(selector, "last_changed", None)
                if selected != vehicle_id or changed is None or changed != record.get("selector_changed"):
                    return draft
            return record["plan"]
        return draft

    async def preview_saved_schedule(
        self, vehicle_id: str, current_soc: int | None, target_soc: int,
        *, target_time: datetime | None, priority: ChargingPriority | None,
    ) -> ChargingPlan | None:
        """Project the exact saved request without editing settings or live state."""
        from copy import deepcopy
        from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

        settings = self._settings.get(vehicle_id)
        if settings is None or not settings.enabled or current_soc is None or settings.target_soc != target_soc:
            return None
        state = self._state.get(vehicle_id)
        if state is not None and state.settings_write_pending:
            return None
        revision = state.settings_revision if state is not None else 0

        def matches(plan):
            if not isinstance(plan, ChargingPlan) or (plan.vehicle_id, plan.current_soc, plan.target_soc) != (
                vehicle_id, current_soc, target_soc,
            ):
                return False
            weekday = _plan_policy_weekday(plan, dt_util.now().weekday())
            if priority is not None and priority != settings.get_effective_priority(weekday):
                return False
            try:
                deadline = _forecast_instant(plan.target_time) if plan.target_time else None
                if target_time is not None and deadline != _forecast_instant(target_time.isoformat()):
                    return False
                return deadline is None or deadline > _planning_now_utc(None)
            except (TypeError, ValueError):
                return False

        if state is not None and (
            binding_for_entry(self.config_entry) is None
            or resolve_active_shared_profile(self.hass, self.config_entry) == vehicle_id
        ):
            plan = self.get_execution_plan(vehicle_id, state)
            if getattr(state.current_plan, "settings_revision", None) == revision and matches(plan):
                return plan

        detached = AutoScheduleState(vehicle_id=vehicle_id, settings_revision=revision)
        preview_settings = deepcopy(settings)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, preview_settings)
        await self._regenerate_plan(vehicle_id, preview_settings, detached, current_soc=current_soc, preview=True)
        if (self._settings.get(vehicle_id) is not settings or self._state.get(vehicle_id) is not state
                or (state is not None and (state.settings_write_pending or state.settings_revision != revision))):
            return None
        return detached.current_plan if matches(detached.current_plan) else None

    def _smart_grid_hold_reason(self, vehicle_id: str) -> str | None:
        """Describe a retained 0 A grid controller without changing its authority."""
        from .shared_loadpoint import canonical_shared_loadpoint_id, is_retired_shared_vehicle_id

        entry = self.config_entry
        shared_id = canonical_shared_loadpoint_id(entry, vehicle_id)
        physical = shared_id or vehicle_id
        charger = {"generic_ev": "generic", "sigenergy_charger": "sigenergy"}.get(physical)
        if charger is None or is_retired_shared_vehicle_id(entry, vehicle_id):
            return None
        if charger == "sigenergy":
            opts = {**entry.data, **entry.options}
            if str(opts.get("sigenergy_charger_type") or "evac").lower() != "evac":
                return None

        from .actions import (
            _dynamic_ev_state,
            _shared_smart_pause_without_draw,
            _supported_charger_has_fresh_draw,
        )
        from .ev_ownership import get_ev_ownership

        runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical) or {}
        params = runtime.get("params") or {}
        if (not runtime.get("active") or params.get("owner_mode") != "smart_schedule"
                or params.get("charger_type") != charger
                or params.get("dynamic_mode") != "battery_target"
                or runtime.get("current_amps") != 0 or runtime.get("target_amps") != 0
                or runtime.get("pending_stop") or runtime.get("stop_outcome")
                or runtime.get("transport_recovery_pending")):
            return None
        lease_id, lease = get_ev_ownership(self.hass, entry, physical)
        if (lease_id != physical or not lease or lease.get("owner") != "powersync"
                or lease.get("owner_mode") != "smart_schedule" or lease.get("stop_settling")
                or lease.get("session_id") != runtime.get("session_id")):
            return None
        if shared_id:
            if not _shared_smart_pause_without_draw(self.hass, entry, vehicle_id, display=True):
                return None
        elif _supported_charger_has_fresh_draw(self.hass, entry, physical):
            return None
        reason = runtime.get("paused_reason") or runtime.get("reason") or "waiting to resume grid charging"
        return f"Held at 0 A: {reason}"

    def get_all_states(self, *, enabled_only: bool = False) -> Dict[str, dict]:
        """Get API-safe vehicle states, optionally limited to enabled schedules."""
        from .actions import _shared_smart_pause_without_draw
        from .shared_start_receipt import inactive_profile_for_mode

        states: Dict[str, dict] = {}
        settings_by_vehicle = getattr(self, "_settings", {}) or {}
        inactive_profile, inactive_reason = inactive_profile_for_mode(self.hass, self.config_entry, "smart_schedule")

        for vehicle_id, state in self._state.items():
            settings = settings_by_vehicle.get(vehicle_id)
            enabled = bool(settings and settings.enabled)
            if enabled_only and not enabled:
                continue

            effective = self.get_execution_plan(vehicle_id, state) if enabled else state.current_plan
            state_data = (state if effective is state.current_plan else replace(state, current_plan=effective)).to_dict()
            state_data["enabled"] = enabled
            state_data["plan_source"] = self.execution_plan_source(vehicle_id, state, effective, enabled=enabled)
            state_data["display_name"] = (
                settings.display_name
                if settings and str(settings.display_name or "").strip()
                else vehicle_id
            )

            # A cached plan is executor bookkeeping, not an active schedule.
            # Do not expose it as a current decision after the schedule is off.
            if not enabled:
                state_data.update({
                    "is_charging": False,
                    "current_window": None,
                    "last_decision": "disabled",
                    "last_decision_reason": "Smart Schedule is disabled",
                    "started_at": None,
                    "plan_summary": None,
                })
            elif vehicle_id == inactive_profile:
                state_data.update(is_charging=False, started_at=None, last_decision="waiting",
                                  last_decision_reason=inactive_reason)
            else:
                grid_hold = self._smart_grid_hold_reason(vehicle_id)
                if grid_hold or _shared_smart_pause_without_draw(self.hass, self.config_entry, vehicle_id, display=True):
                    state_data.update(is_charging=False, started_at=None)
                    if state_data.get("last_decision") in {"charging", "started", "switched"}:
                        state_data.update(last_decision="waiting", last_decision_reason=(
                            grid_hold or "Smart charger paused; waiting for verified draw"
                        ))

            states[vehicle_id] = state_data

        return states

    def execution_plan_source(
        self, vehicle_id: str, state: AutoScheduleState, effective: ChargingPlan | None, *, enabled: bool,
    ) -> str:
        """Distinguish forecast-only drafts from a matching adopted solve."""
        if not enabled:
            return "disabled"
        if effective is None:
            return "unavailable"
        if effective is not state.current_plan:
            return "adopted"
        return "draft" if self._shared_smart_optimizer(vehicle_id) is not None else "planner"

    def get_logical_schedule_presentations(
        self,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return advisory plan snapshots for each configured shared profile.

        This reads only the configured selector and cached executor state.  It
        deliberately does not inspect a charger, mutate schedule state, or
        participate in command/lease/ownership arbitration.
        """
        from .shared_loadpoint import (
            PROFILE_A_ID,
            PROFILE_B_ID,
            binding_for_entry,
            resolve_active_shared_profile,
        )

        if binding_for_entry(self.config_entry) is None:
            return {}
        presentation_now = now or dt_util.now() or datetime.now(timezone.utc)
        selected_profile_id = resolve_active_shared_profile(self.hass, self.config_entry)
        snapshots = {}
        for profile_id in (PROFILE_A_ID, PROFILE_B_ID):
            state = self._state.get(profile_id)
            if state is not None and profile_id == selected_profile_id:
                effective = self.get_execution_plan(profile_id, state)
                if effective is not state.current_plan:
                    state = replace(state, current_plan=effective)
            snapshots[profile_id] = logical_schedule_snapshot(
                profile_id=profile_id,
                selected_profile_id=selected_profile_id,
                state=state,
                now=presentation_now,
            )
        return snapshots

    async def _cache_vehicle_soc(self, vehicle_id: str, soc: int) -> None:
        """Cache the vehicle SoC for use when vehicle is asleep.

        Saves immediately to ensure persistence across restarts.
        """
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        now = datetime.now()

        # Check if SOC actually changed to avoid unnecessary saves
        old_soc = self._cached_soc.get(vehicle_id, {}).get("soc")
        soc_changed = old_soc != soc

        self._cached_soc[vehicle_id] = {
            "soc": soc,
            "updated": now.isoformat(),
        }

        # Also update state if it exists
        if vehicle_id in self._state:
            self._state[vehicle_id].last_known_soc = soc
            self._state[vehicle_id].last_soc_update = now

        _LOGGER.debug(f"Cached SoC for vehicle {vehicle_id}: {soc}%")

        # Save immediately if SOC changed (ensures persistence across restarts)
        if soc_changed and self._store is not None:
            await self._force_save_cached_soc()

    def _get_cached_soc(self, vehicle_id: str) -> Optional[int]:
        """Get cached SoC for a vehicle, or None if not cached or stale."""
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

        is_shared_profile = (
            vehicle_id in (PROFILE_A_ID, PROFILE_B_ID)
            and binding_for_entry(self.config_entry) is not None
        )
        vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", ()),
        )
        if is_shared_profile:
            cache_entry = self._cached_soc.get(vehicle_id)
            if not isinstance(cache_entry, Mapping):
                return None
            try:
                updated = datetime.fromisoformat(str(cache_entry["updated"]))
                now = datetime.now(tz=updated.tzinfo) if updated.tzinfo else datetime.now()
                cache_age = now - updated
                soc = float(cache_entry["soc"])
            except (KeyError, TypeError, ValueError):
                return None
            if (
                cache_age < timedelta(0)
                or cache_age > SHARED_PROFILE_SOC_CACHE_MAX_AGE
                or not math.isfinite(soc)
                or not 0 <= soc <= 100
            ):
                return None
            metadata = getattr(self, "_shared_profile_soc_metadata", None)
            if metadata is None:
                metadata = {}
                self._shared_profile_soc_metadata = metadata
            metadata[vehicle_id] = {
                "source": "cache",
                "updated": updated.isoformat(),
                "cache_age_seconds": cache_age.total_seconds(),
                "stale": True,
            }
            return int(soc)

        # Check state first (in-memory)
        if vehicle_id in self._state and self._state[vehicle_id].last_known_soc is not None:
            return self._state[vehicle_id].last_known_soc

        # Check persisted cache
        if vehicle_id in self._cached_soc:
            return self._cached_soc[vehicle_id].get("soc")

        # Check for _default vehicle
        if "_default" in self._cached_soc:
            return self._cached_soc["_default"].get("soc")

        return None

    async def _force_save_cached_soc(self) -> None:
        """Force save cached SoC to storage immediately."""
        if self._store is None:
            return

        from .ev_store_lock import run_ev_store_transaction

        await run_ev_store_transaction(
            self._store, lambda: AutoScheduleExecutor._force_save_cached_soc_locked(self)
        )

    async def _force_save_cached_soc_locked(self) -> None:
        try:
            stored_data = await self._store.async_load() if hasattr(self._store, 'async_load') else {}
            if not stored_data:
                stored_data = {}

            stored_data["cached_vehicle_soc"] = self._cached_soc

            if hasattr(self._store, 'async_save'):
                self._store._data = stored_data
                await self._store.async_save(stored_data)

            self._last_cache_save = datetime.now()
            _LOGGER.debug(f"Force-saved cached SoC for {len(self._cached_soc)} vehicles")
        except Exception as e:
            _LOGGER.warning(f"Failed to force-save cached SoC: {e}")

    async def _save_cached_soc_if_needed(self) -> None:
        """Save cached SoC to storage if enough time has passed since last save."""
        if self._store is None:
            return

        now = datetime.now()
        if self._last_cache_save and (now - self._last_cache_save) < self._cache_save_interval:
            return  # Too soon since last save

        await self._force_save_cached_soc()

    def _log_missing_soc(self, vehicle_id: str, message: str) -> None:
        if vehicle_id in self._missing_soc_warned:
            _LOGGER.debug(message, vehicle_id)
        else:
            self._missing_soc_warned.add(vehicle_id)
            _LOGGER.warning(message, vehicle_id)

    async def _get_vehicle_soc(self, vehicle_id: str) -> Optional[int]:
        """Get current SoC for a vehicle from Home Assistant entities.

        Uses the same approach as EVVehiclesView to find Tesla vehicles.
        Caches the SoC so we can use it when the vehicle is asleep.

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            Current battery level (0-100). Uses cached value if vehicle is asleep,
            or defaults to 50 if no cached value exists.
        """
        from .shared_loadpoint import (
            PROFILE_A_ID,
            PROFILE_B_ID,
            resolve_shared_profile_soc,
        )

        if vehicle_id in (PROFILE_A_ID, PROFILE_B_ID):
            sample = resolve_shared_profile_soc(
                self.hass,
                self.config_entry,
                vehicle_id,
            )
            if sample is not None:
                live_soc = int(sample.value)
                self._missing_soc_warned.discard(vehicle_id)
                await self._cache_vehicle_soc(vehicle_id, live_soc)
                return live_soc

            cached_soc = self._get_cached_soc(vehicle_id)
            if cached_soc is not None:
                _LOGGER.info(
                    "Shared logical profile %s has no live SoC; using its bounded "
                    "cached SoC: %s%%",
                    vehicle_id,
                    cached_soc,
                )
                return cached_soc

            self._log_missing_soc(
                vehicle_id,
                "Shared logical profile %s has no valid live or fresh cached SoC; "
                "skipping Smart Schedule",
            )
            return None

        from ..const import (
            DOMAIN,
            CONF_GENERIC_CHARGER_ENABLED,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        )
        from .generic_charger_soc import read_charger_soc, resolve_generic_charger_soc, standalone_evac_soc_entities
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        evac_entities = standalone_evac_soc_entities(self.config_entry, vehicle_id)
        if evac_entities:
            # Never substitute the legacy estimate or another vehicle's cache
            # for an explicit owner binding whose sensors are unavailable.
            ev_soc = read_charger_soc(self.hass, evac_entities)
            return int(ev_soc) if ev_soc is not None else None

        live_soc = None
        entries = self.hass.config_entries.async_entries(DOMAIN)

        for entry in entries:
            opts = {**entry.data, **entry.options}
            if not opts.get(CONF_GENERIC_CHARGER_ENABLED):
                continue
            if vehicle_id not in ("_default", "generic_ev", "ev"):
                continue
            generic_soc = resolve_generic_charger_soc(self.hass, opts)
            if generic_soc is not None:
                live_soc = int(generic_soc)
                _LOGGER.debug("Found generic charger SoC: %s%%", live_soc)
                break

        # Method 1: Check Tesla BLE sensor with configured prefix
        config = {}
        if entries:
            config = dict(entries[0].options)

        # Resolve vehicle-specific BLE prefix if available
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        if live_soc is None:
            if vehicle_vin and vehicle_vin.startswith("ble_"):
                ble_prefixes = [vehicle_vin[4:]]
            elif (
                vehicle_vin
                and len(vehicle_vin) == 17
                and vehicle_vin.isalnum()
            ):
                # BLE prefixes are user-defined and have no authoritative
                # relationship to a Fleet VIN. Borrowing one here can build
                # and execute a different car's Smart Schedule.
                ble_prefixes = []
            else:
                raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
                # Scan every configured BLE prefix — in dual-car setups the old
                # code silently used only the first prefix and returned its SoC
                # for any vehicle whose VIN couldn't be resolved.
                ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]
            for prefix in ble_prefixes:
                ble_state = get_tesla_ble_battery_state(self.hass, prefix)
                if ble_state and ble_state.state not in ("unavailable", "unknown", "None", None):
                    try:
                        level = float(ble_state.state)
                        if 0 <= level <= 100:
                            live_soc = int(level)
                            _LOGGER.debug("Found Tesla BLE SoC from compatibility entity: %s%%", live_soc)
                            break
                    except (ValueError, TypeError):
                        continue

        # Method 2: Check Tesla Fleet/Teslemetry entities via device registry
        if live_soc is None:
            entity_registry = er.async_get(self.hass)
            device_registry = dr.async_get(self.hass)

            for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
                if live_soc is not None:
                    break

                # If we have a resolved VIN, only match the correct vehicle
                if vehicle_vin and len(vehicle_vin) == 17 and vehicle_vin.isalnum():
                    if device_vin != vehicle_vin:
                        continue

                # Find battery/charge_level sensor for this Tesla device
                for entity in entity_registry.entities.values():
                    if entity.device_id != device.id:
                        continue

                    entity_id = entity.entity_id
                    entity_id_lower = entity_id.lower()

                    # Match battery level sensors (not power sensors, not powerwall)
                    if entity_id.startswith("sensor."):
                        # Skip powerwall entities entirely
                        if "powerwall" in entity_id_lower:
                            continue

                        # Skip power sensors (battery_power, etc)
                        if "battery_power" in entity_id_lower or entity_id_lower.endswith("_power"):
                            continue

                        # Only match explicit level sensors (battery_level, charge_level)
                        if any(x in entity_id_lower for x in ["battery_level", "charge_level", "_level"]):
                            state = self.hass.states.get(entity_id)
                            if state and state.state not in ("unavailable", "unknown", "None", None):
                                try:
                                    level = float(state.state)
                                    if 0 <= level <= 100:
                                        live_soc = int(level)
                                        _LOGGER.debug(f"Found Tesla Fleet/Teslemetry SoC from {entity_id}: {live_soc}%")
                                        break
                                except (ValueError, TypeError):
                                    continue

        # Method 3: Check cached Tesla vehicles from PowerSync
        if live_soc is None:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            tesla_vehicles = entry_data.get("tesla_vehicles", [])
            for vehicle in tesla_vehicles:
                vid = str(vehicle.get("id", ""))
                if vehicle_id == "_default" or vehicle_id == vid or vehicle_id in vid:
                    battery_level = vehicle.get("battery_level")
                    if battery_level is not None:
                        live_soc = int(battery_level)
                        _LOGGER.debug(f"Found vehicle SoC from cached data: {live_soc}%")
                        break

        # If we got a live SoC, cache it and return
        if live_soc is not None:
            self._missing_soc_warned.discard(vehicle_id)
            await self._cache_vehicle_soc(vehicle_id, live_soc)
            return live_soc

        # Vehicle is likely asleep - use cached SoC
        cached_soc = self._get_cached_soc(vehicle_id)
        if cached_soc is not None:
            _LOGGER.info(f"Vehicle {vehicle_id} appears asleep, using cached SoC: {cached_soc}%")
            return cached_soc

        # No cached value available - use default
        self._log_missing_soc(vehicle_id, "Could not find SoC for vehicle %s and no cached value, using default 50%%")
        return 50

    async def _get_vehicle_location(self, vehicle_id: str) -> str:
        """Get current location for a vehicle from Home Assistant entities.

        Caches the last known location per vehicle so that when the car goes to
        sleep (all entities unavailable), we can return where it was last seen
        rather than "unknown".

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            Location string: "home", "work", "not_home", or "unknown"
        """
        from ..const import (
            DOMAIN,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        )
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        # Initialize location cache if needed
        if not hasattr(self, '_location_cache'):
            self._location_cache: Dict[str, str] = {}

        location = "unknown"

        # Resolve vehicle VIN for matching
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)

        # Method 1: Check Tesla Fleet/Teslemetry device_tracker entities
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)

        for device, device_vin in _iter_tesla_vehicle_devices(device_registry):
            if location != "unknown":
                break

            # If we have a resolved VIN, only match the correct vehicle
            if vehicle_vin and len(vehicle_vin) == 17 and vehicle_vin.isalnum():
                if device_vin != vehicle_vin:
                    continue

            # Find location entities for this Tesla vehicle
            for entity in entity_registry.entities.values():
                if entity.device_id != device.id:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Check device_tracker for location (Tesla Fleet/Teslemetry)
                if entity_id.startswith("device_tracker.") and "_location" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        location = state.state.lower()
                        _LOGGER.debug(f"Found vehicle location from {entity_id}: {location}")
                        break

                # Check binary_sensor for located_at_home (Teslemetry)
                elif entity_id.startswith("binary_sensor.") and "located_at_home" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state == "on":
                        location = "home"
                        _LOGGER.debug(f"Found vehicle at home from {entity_id}")
                        break

                # Check binary_sensor for located_at_work (Teslemetry)
                elif entity_id.startswith("binary_sensor.") and "located_at_work" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state == "on" and location != "home":
                        location = "work"
                        _LOGGER.debug(f"Found vehicle at work from {entity_id}")
                        break

        # Method 2 (fallback): Tesla BLE - require a current presence/plug signal.
        # The charger switch entity can exist while the car is away, so existence
        # alone must not mark the vehicle as home.
        if location == "unknown":
            config = {}
            entries = self.hass.config_entries.async_entries(DOMAIN)
            if entries:
                config = {**entries[0].data, **entries[0].options}

            if vehicle_vin and vehicle_vin.startswith("ble_"):
                ble_prefixes = [vehicle_vin[4:]]
            else:
                raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
                ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]
            for ble_prefix in ble_prefixes:
                if not _tesla_ble_presence_says_home(self.hass, ble_prefix):
                    continue
                location = "home"
                _LOGGER.debug(
                    "Tesla BLE %s has current presence/plug signal, assuming location=home",
                    ble_prefix,
                )
                break

        # Method 3 (fallback): Use last known location from cache
        # If car is asleep and all sensors are unavailable, use where it was last seen.
        if location == "unknown" and vehicle_id in self._location_cache:
            location = self._location_cache[vehicle_id]
            _LOGGER.debug(f"Using cached last known location for {vehicle_id}: {location}")

        # Cache valid locations for future use when car goes to sleep
        if location != "unknown":
            self._location_cache[vehicle_id] = location

        return location

    async def _is_vehicle_plugged_in(self, vehicle_id: str) -> bool:
        """Check if vehicle is plugged in from Home Assistant entities.

        Args:
            vehicle_id: Vehicle identifier

        Returns:
            True if plugged in, False otherwise
        """
        from ..const import (
            DOMAIN,
            CONF_TESLA_BLE_ENTITY_PREFIX,
            DEFAULT_TESLA_BLE_ENTITY_PREFIX,
        )
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        # Method 1: Check Tesla Fleet/Teslemetry entities
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)

        for device, _device_vin in _iter_tesla_vehicle_devices(device_registry):
            # Find plugged in sensor for this Tesla vehicle
            for entity in entity_registry.entities.values():
                if entity.device_id != device.id:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Check binary_sensor for charge_cable (plugged in)
                if entity_id.startswith("binary_sensor.") and "charge_cable" in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state:
                        if state.state in ("unavailable", "unknown"):
                            # Car likely asleep — check location to determine if still plugged in
                            location = await self._get_vehicle_location(vehicle_id)
                            if location == "home":
                                _LOGGER.debug(f"Charge cable {entity_id} is {state.state} but car is home, treating as plugged in")
                                return True
                            elif location == "unknown":
                                # Both cable AND location unknown, no cached location either.
                                # Car fully asleep with no prior location data (e.g. first boot).
                                # Assume plugged in — missing a charge window is worse than a no-op.
                                _LOGGER.debug(
                                    f"Charge cable {entity_id} is {state.state} and location unknown "
                                    f"(car asleep, no cached location), assuming still plugged in"
                                )
                                return True
                            else:
                                # Cached or live location says car is away from home
                                _LOGGER.debug(
                                    f"Charge cable {entity_id} is {state.state} and car at {location}, "
                                    f"treating as unplugged"
                                )
                                return False
                        is_plugged = state.state == "on"
                        _LOGGER.debug(f"Found plugged in state from {entity_id}: {is_plugged}")
                        return is_plugged

                # Also check charging state sensor
                elif entity_id.startswith("sensor.") and "_charging" in entity_id_lower and "charging_" not in entity_id_lower:
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        # If actively charging, must be plugged in
                        if state.state.lower() in ("charging", "complete", "stopped"):
                            _LOGGER.debug(f"Vehicle plugged in (charging state: {state.state})")
                            return True

        # Method 2 (fallback): Tesla BLE — only if no authoritative sensor found above.
        # Require charge-flap/charging/power evidence; charger-switch existence is stale.
        config = {}
        entries = self.hass.config_entries.async_entries(DOMAIN)
        if entries:
            config = {**entries[0].data, **entries[0].options}

        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        if vehicle_vin and vehicle_vin.startswith("ble_"):
            ble_prefixes = [vehicle_vin[4:]]
        else:
            raw_prefix = config.get(CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX)
            ble_prefixes = [p.strip() for p in raw_prefix.split(",") if p.strip()]

        for ble_prefix in ble_prefixes:
            if _tesla_ble_plugged_in_status(self.hass, ble_prefix) is True:
                return True

        return False

    def setting_suggestions(self, vehicle_id: str) -> dict:
        """Read advisory data only from this entry's exact recorded vehicle."""
        from .ev_settings_advisor import suggest_settings
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry, is_retired_shared_vehicle_id
        from ..optimization.ev_history_recorder import discover_sources

        entry = self.config_entry
        cfg = self._settings.get(vehicle_id)
        empty = {"suggestions": [], "conflicts": [], "auto_apply": bool(cfg and cfg.auto_apply_suggestions)}
        if entry is None or vehicle_id not in {PROFILE_A_ID, PROFILE_B_ID, "generic_ev", "sigenergy_charger"}:
            return empty
        if vehicle_id in {PROFILE_A_ID, PROFILE_B_ID} and binding_for_entry(entry) is None:
            return empty
        entry_data = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        optimizer = entry_data.get("optimization_coordinator")
        if (cfg is None or not cfg.enabled or is_retired_shared_vehicle_id(entry, vehicle_id)
                or entry_data.get("auto_schedule_executor") is not self
                or getattr(optimizer, "_entry", None) is not entry
                or not getattr(optimizer, "_use_historical_ev_data", False)):
            return empty
        current_status = getattr(optimizer, "_historical_ev_status", {})
        read_points = getattr(getattr(optimizer, "_ev_history_recorder", None), "retained_points", None)
        if vehicle_id not in current_status.get("vehicles", {}) or not callable(read_points):
            return empty
        sources = discover_sources(self.hass, entry, {key: self._resolve_vehicle_vin(key) or key
                                                       for key in self._settings})
        source = sources.get(vehicle_id)
        # Do not learn for ambiguous aliases or logical vehicles with the
        # same SoC or presence tracker, even if a recorder key is available.
        if source is None or any(other != vehicle_id and (pair.soc == source.soc or pair.home == source.home)
                                 for other, pair in sources.items()):
            return empty
        now = dt_util.now()
        points = read_points(source, now)
        if not points:
            return empty
        home_capacity = getattr(getattr(optimizer, "_config", None), "battery_capacity_wh", None)
        return {**empty, **suggest_settings(
            points, cfg.to_dict(), now=now, car_capacity_kwh=cfg.effective_battery_capacity_kwh,
            home_battery_capacity_kwh=(home_capacity / 1000 if type(home_capacity) in (int, float) else None),
        )}

    async def async_apply_setting_suggestions(
        self, store, vehicle_id: str, *, expected: dict | None = None,
        resolution: dict | None = None,
    ):
        """Apply current advice under the same lock as profile edits and deletion."""
        from .ev_settings_advisor import settings_patch
        from .ev_store_lock import run_ev_store_transaction
        from ..ev_mode_settings import SmartScheduleSettingsConflict

        async def commit():
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            cfg = self._settings.get(vehicle_id)
            if (cfg is None or not cfg.enabled or entry_data.get("store") is not store
                    or entry_data.get("auto_schedule_executor") is not self
                    or self._settings_vehicle_id(vehicle_id) != vehicle_id):
                raise SmartScheduleSettingsConflict("trip_suggestions")
            if expected is None and not cfg.auto_apply_suggestions:
                return cfg, False
            today = dt_util.now().date() if expected is None else None
            applied = self.__dict__.setdefault("_suggestions_applied_on", {})
            if today is not None and applied.get(vehicle_id) == today:
                return cfg, False
            advice = self.setting_suggestions(vehicle_id)
            if expected is not None and expected != advice:
                raise SmartScheduleSettingsConflict("trip_suggestions")
            settings = cfg.to_dict()
            patch: dict[str, Any]
            if resolution is not None:
                if expected is None or type(resolution.get("weekday")) is not int:
                    raise ValueError("A policy choice requires the current weekday's offered advice")
                weekday = resolution["weekday"]
                conflict = next((row for row in advice["conflicts"] if row["weekday"] == weekday), None)
                if conflict is None:
                    raise SmartScheduleSettingsConflict("trip_suggestions")
                action = resolution.get("action")
                if action == "set_target_soc" and conflict["battery_only_target_soc"] > 0:
                    patch = {"target_soc": conflict["battery_only_target_soc"]}
                elif action == "allow_grid_after_floor":
                    if cfg._canonical_source is not None:
                        patch = {"grid_after_floor": True}
                    else:
                        patch = {"departure_stop_at_battery_floor": {
                            **settings["departure_stop_at_battery_floor"], str(weekday): False,
                        }}
                else:
                    raise ValueError("Unknown battery policy choice")
            else:
                patch = settings_patch(settings, advice, ("departure_time", "remove_departure", "target_soc"))
            if not patch:
                return cfg, False
            patch["expected_settings"] = {key: settings[key] for key in patch}
            updated, changed = await self.async_save_settings_update(store, vehicle_id, patch)
            if today is not None and changed:
                applied[vehicle_id] = today
            return updated, changed

        return await run_ev_store_transaction(store, commit)

    async def _auto_apply_setting_suggestions(self) -> None:
        opted_in = [key for key, cfg in self._settings.items()
                    if cfg.enabled and cfg.auto_apply_suggestions]
        if not opted_in:
            return
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        runtime = getattr(self.hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id, {})
        if (runtime.get("auto_schedule_executor") is not self
                or not getattr(runtime.get("optimization_coordinator"), "_use_historical_ev_data", False)):
            return
        store = runtime.get("store")
        if store is None:
            return
        today = dt_util.now().date()
        applied = self.__dict__.setdefault("_suggestions_applied_on", {})
        for vehicle_id in opted_in:
            if applied.get(vehicle_id) == today:
                continue
            try:
                _, changed = await self.async_apply_setting_suggestions(store, vehicle_id)
                if changed:
                    self.request_shared_smart_replan(vehicle_id)
            except Exception as err:
                _LOGGER.debug("Local Smart Schedule advice was not applied: %s", err)

    async def evaluate(self, live_status: dict, current_price_cents: Optional[float] = None, *, stop_only: bool = False) -> None:
        """
        Evaluate all vehicles and start/stop charging as needed.

        This should be called periodically (e.g., every 30-60 seconds).

        Args:
            live_status: Current Powerwall/system status with battery_soc, solar_power, etc.
            current_price_cents: Current import price (from Amber/tariff)
        """
        from .shared_loadpoint import is_retired_shared_vehicle_id
        for vehicle_id, settings in self._settings.items():
            if self.config_entry and is_retired_shared_vehicle_id(self.config_entry, vehicle_id):
                if settings.enabled:
                    reported = getattr(self, "_reported_retired_shared_plans", set())
                    if vehicle_id not in reported:
                        _LOGGER.warning(
                            "Parked Smart Schedule for %s is enabled while a shared "
                            "logical EV is bound; it will not execute. Review at an idle window.",
                            vehicle_id,
                        )
                        reported.add(vehicle_id)
                        self._reported_retired_shared_plans = reported
                # Preserve the old record and any in-flight state for review;
                # neither start a second physical session nor silently stop one.
                continue
            if not settings.enabled:
                self._clear_start_failure(vehicle_id)
                # A lost executor flag does not end a previously owned shared
                # session. Disable already authorizes stopping; retain all
                # ancillary state until that stop is actually settled.
                if not self.get_state(vehicle_id).is_charging and _matching_shared_mode_owner(
                    self.hass, self.config_entry, vehicle_id, "smart_schedule"
                ):
                    location = await get_ev_location(self.hass, self.config_entry, vehicle_id)
                    plugged = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_id)
                    if location not in ("home", "unknown") or not plugged:
                        continue
                    if not _matching_shared_mode_owner(
                        self.hass, self.config_entry, vehicle_id, "smart_schedule"
                    ):
                        continue
                    state = self.get_state(vehicle_id)
                    if not await self._stop_charging(
                        vehicle_id, settings, state, reason="Smart Schedule disabled"
                    ):
                        state.last_decision = "disabled"
                        state.last_decision_reason = "Smart Schedule disabled; stop unconfirmed"
                        continue
                self._clear_active_charging_preserve_intent(
                    vehicle_id,
                    "Smart Schedule disabled",
                )
                # Restore curtailment if modified and auto-schedule is now disabled
                state = self._state.get(vehicle_id)
                if state:
                    if state.curtailment_override_active:
                        _LOGGER.info(
                            f"Auto-schedule disabled for {vehicle_id}, restoring curtailment"
                        )
                        await self._restore_curtailment(state)
                    # Also stop charging if still active
                    if state.is_charging:
                        await self._stop_charging(
                            vehicle_id,
                            settings,
                            state,
                            reason="Smart Schedule disabled",
                        )
                continue

            # With no site telemetry, only disabled-mode cleanup may run.
            if stop_only:
                continue
            try:
                await self._evaluate_vehicle(vehicle_id, settings, live_status, current_price_cents)
                self._log_decision_change(vehicle_id)
            except Exception as e:
                _LOGGER.error(f"Auto-schedule evaluation failed for {vehicle_id}: {e}")

        self._sync_inactive_smart_schedule_preserve_intent()
        apply_advice = getattr(self, "_auto_apply_setting_suggestions", None)
        if not stop_only and callable(apply_advice):
            await apply_advice()

        # Periodically save cached SoC values to storage
        await self._save_cached_soc_if_needed()

        # Clean up stale sessions (0 kWh for 30+ min = ghost session)
        try:
            from .ev_charging_session import get_session_manager

            sm = get_session_manager()
            if sm:
                await sm.cleanup_stale_sessions(timeout_minutes=30)
        except Exception as cleanup_err:
            _LOGGER.warning("Stale EV session cleanup failed: %s", cleanup_err)

    def _log_decision_change(self, vehicle_id: str) -> None:
        """Record a supported Smart decision without exposing dynamic reason text."""
        from ..const import CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC
        from .shared_loadpoint import canonical_shared_loadpoint_id, validate_shared_loadpoint_options

        entry = self.config_entry
        state = self._state.get(vehicle_id)
        if entry is None or state is None:
            return
        shared, selected = _selected_shared_coordinated_vehicle(self.hass, entry)
        if shared:
            if vehicle_id != selected or not canonical_shared_loadpoint_id(entry, vehicle_id):
                return
        else:
            options = {**entry.data, **entry.options}
            charger_type = _configured_charger_type(options)
            if (validate_shared_loadpoint_options(options) is not None
                    or (charger_type, vehicle_id) not in {
                        ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
                    }
                    or (charger_type == "sigenergy" and
                        (options.get(CONF_SIGENERGY_CHARGER_TYPE) or SIGENERGY_CHARGER_EVAC) != SIGENERGY_CHARGER_EVAC)):
                return
        decision = state.last_decision
        if decision not in {
            "away", "charging", "complete", "disabled", "external", "forecast_ready",
            "no_plan", "no_soc", "soc_unavailable", "stopped", "unplugged", "waiting",
        }:
            return
        reason = state.last_decision_reason
        if reason not in {
            "Home Load unavailable", "Solar power unavailable", "No charging plan available",
            "Current retail price unavailable", "Selected vehicle SOC unavailable",
            "A timed Solar Surplus session controls charging",
            "Waiting for the home battery level (currently unknown)",
        }:
            reason = decision
        key = (decision, bool(state.is_charging), reason)
        now = time.monotonic()
        logged = self.__dict__.setdefault("_decision_log", {})
        previous = logged.get(vehicle_id)
        if previous is not None and previous[0] == key and now - previous[1] < 900:
            return
        logged[vehicle_id] = (key, now)
        EV_DECISION_LOGGER.info("EV decision: Smart Schedule %s -> %s (charging=%s): %s", vehicle_id, *key)

    def _sync_charger_params_from_vehicle_configs(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> None:
        """Sync charger params from vehicle_charging_configs into settings.

        vehicle_charging_configs is the source of truth for physical charger
        properties (max_amps, voltage, phases) set by the app. AutoScheduleSettings
        defaults to 32A which may not match the user's actual charger.
        """
        try:
            from ..const import DOMAIN

            entry_data = (
                self.hass.data.get(DOMAIN, {})
                .get(self.config_entry.entry_id, {})
                if self.config_entry
                else {}
            )
            automation_store = entry_data.get("automation_store")
            candidate_vehicle_ids = [vehicle_id]
            resolved_vehicle_id = (
                self._resolve_vehicle_vin(vehicle_id)
                if str(vehicle_id).isdigit()
                else None
            )
            if (
                resolved_vehicle_id
                and not any(
                    _vehicle_config_matches(resolved_vehicle_id, candidate)
                    for candidate in candidate_vehicle_ids
                )
            ):
                candidate_vehicle_ids.append(resolved_vehicle_id)

            stores = [automation_store, self._store]
            for store in stores:
                stored_data = getattr(store, '_data', {}) or {}
                vehicle_configs = _safe_vehicle_charging_configs(
                    self.config_entry,
                    stored_data.get("vehicle_charging_configs", []),
                )
                for vc in vehicle_configs:
                    if any(
                        _vehicle_config_matches(candidate, vc.get("vehicle_id"))
                        for candidate in candidate_vehicle_ids
                    ):
                        settings.apply_charger_config(vc)
                        opts = {
                            **getattr(self.config_entry, "data", {}),
                            **getattr(self.config_entry, "options", {}),
                        }
                        backend = _effective_auto_schedule_charger_type(settings, opts)
                        # An unavailable or replacement backend is a runtime
                        # decision, not a reason to rewrite a saved EVAC row.
                        if backend is not None and not (
                            settings.charger_type == "sigenergy" and backend != "sigenergy"
                        ):
                            settings.charger_type = backend
                        if backend == "generic":
                            _with_configured_charger_entities(
                                self.hass, settings.__dict__, opts, "generic"
                            )
                        return
        except Exception:
            pass

    async def _resolve_effective_charger_capability(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> Optional[dict]:
        """Return live Tesla EVSE limits; keep other charger models unchanged."""
        opts = {
            **getattr(self.config_entry, "data", {}),
            **getattr(self.config_entry, "options", {}),
        }
        if _effective_auto_schedule_charger_type(settings, opts) != "tesla":
            return None

        try:
            vehicle_vin = (
                self._resolve_vehicle_vin(vehicle_id)
                if vehicle_id != "_default"
                else None
            )
        except (AttributeError, KeyError, TypeError):
            # Minimal test/runtime adapters and non-Tesla synthetic loadpoints
            # may not expose device registries. Preserve their configured path.
            vehicle_vin = None
        if vehicle_vin is None and len(str(vehicle_id)) == 17 and str(vehicle_id).isalnum():
            vehicle_vin = str(vehicle_id)

        # BLE-only and synthetic loadpoint IDs retain their existing
        # entity/config-bound limits. The live charger resolver is intentionally
        # VIN-scoped so it cannot associate one car's pilot with another car.
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_vin or "").upper()):
            return None

        from . import actions as actions_module

        resolver = getattr(
            actions_module,
            "_resolve_tesla_active_charger_capability",
            None,
        )
        if resolver is None or not hasattr(self.hass, "states"):
            return None

        return await resolver(
            self.hass,
            self.config_entry,
            vehicle_vin,
            configured_max_amps=settings.max_charge_amps,
            configured_voltage=settings.voltage,
            configured_phases=settings.phases,
        )

    @staticmethod
    def _is_anonymous_loadpoint(
        vehicle_id: str,
        settings: AutoScheduleSettings,
    ) -> bool:
        """Return whether a generic/OCPP ID represents a shared charger only."""
        if settings.charger_type not in ("generic", "ocpp"):
            return False
        stable_id = str(vehicle_id or "").strip().lower()
        if stable_id.startswith("ble_"):
            return False
        if len(stable_id) == 17 and stable_id.isalnum():
            return False
        if stable_id.startswith(("byd_", "vehicle_", "provider_")):
            return False
        return True

    def resolve_vehicle_capacity(
        self,
        vehicle_id: str,
        settings: Optional[AutoScheduleSettings] = None,
    ) -> ResolvedEVBatteryCapacity:
        """Resolve and publish one vehicle's usable planning capacity."""
        settings = settings or self.get_settings(vehicle_id)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)

        from ..const import CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

        config = {}
        config_entry = getattr(self, "config_entry", None)
        if config_entry:
            config = {
                **getattr(config_entry, "data", {}),
                **getattr(config_entry, "options", {}),
            }
        shared_logical_profile = (
            vehicle_id in (PROFILE_A_ID, PROFILE_B_ID)
            and binding_for_entry(config_entry) is not None
        )
        anonymous_loadpoint = (
            self._is_anonymous_loadpoint(vehicle_id, settings)
            and not shared_logical_profile
        )
        charger_fallback = (
            None
            if shared_logical_profile
            else settings.charger_fallback_battery_capacity_kwh
        )
        if charger_fallback is None and not shared_logical_profile:
            charger_fallback = config.get(CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH)
        resolved = resolve_ev_battery_capacity(
            manual_capacity_kwh=(
                None if anonymous_loadpoint else settings.battery_capacity_kwh
            ),
            charger_fallback_capacity_kwh=(
                settings.battery_capacity_kwh
                if anonymous_loadpoint and settings.battery_capacity_kwh is not None
                else charger_fallback
            ),
            provider_capacity_kwh=settings.provider_battery_capacity_kwh,
            model=settings.vehicle_model,
            trim=settings.vehicle_trim,
            anonymous_loadpoint=anonymous_loadpoint,
        )
        if anonymous_loadpoint:
            settings.charger_fallback_battery_capacity_kwh = (
                resolved.effective_battery_capacity_kwh
                if resolved.battery_capacity_source == CAPACITY_SOURCE_CHARGER_FALLBACK
                else None
            )
        settings.battery_capacity_kwh = resolved.battery_capacity_kwh
        settings.effective_battery_capacity_kwh = (
            resolved.effective_battery_capacity_kwh
        )
        settings.battery_capacity_source = resolved.battery_capacity_source
        return resolved

    def _reconcile_shared_profile_plan_eligibility(self, vehicle_id: str) -> bool:
        """Keep forecast authority with the selector's one shared profile.

        Logical profiles retain their own settings and SoC cache, but only the
        selected profile can reserve the sole physical Generic/EVAC loadpoint.
        Clearing stale runtime plans here also makes selector changes and a
        restored executor fail closed before the optimizer refreshes them.
        """
        from .shared_loadpoint import (
            PROFILE_A_ID,
            PROFILE_B_ID,
            binding_for_entry,
            shared_planning_profile,
        )

        if vehicle_id not in (PROFILE_A_ID, PROFILE_B_ID):
            return True
        if binding_for_entry(self.config_entry) is None:
            return True

        selected_profile, pending_profile = shared_planning_profile(self.hass, self.config_entry, dt_util.now())
        for profile_id in (PROFILE_A_ID, PROFILE_B_ID):
            if profile_id == selected_profile:
                continue
            sibling_state = self._state.get(profile_id)
            if sibling_state is None:
                continue
            if profile_id == pending_profile:
                sibling_state.current_window = None
                sibling_state.last_decision = 'waiting'
                sibling_state.last_decision_reason = 'Vehicle selection temporarily unverified; plan pending'
                continue
            sibling_state.current_plan = None
            sibling_state.current_window = None
            sibling_state.last_decision = "unselected_shared_profile"
            sibling_state.last_decision_reason = (
                "Shared loadpoint selector does not authorize this logical profile"
            )

        return selected_profile == vehicle_id

    @_observe_smart_schedule
    async def _evaluate_vehicle(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        live_status: dict,
        current_price_cents: Optional[float],
    ) -> None:
        """Evaluate and control charging for a single vehicle."""
        # Sync charger params from vehicle_charging_configs (source of truth)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)

        state = self.get_state(vehicle_id)
        state.unshared_charge_intent_at = None
        if not self._reconcile_shared_profile_plan_eligibility(vehicle_id):
            return
        opts = {**self.config_entry.data, **self.config_entry.options}
        if _effective_auto_schedule_charger_type(settings, opts) is None:
            state.current_plan = None
            state.current_window = None
            state.last_decision = "waiting"
            state.last_decision_reason = "No configured charger for this Smart Schedule"
            return
        now = datetime.now()
        ha_now = dt_util.now()
        weekday = ha_now.weekday() if hasattr(ha_now, "weekday") else now.weekday()
        effective_preserve_home_battery = settings.get_effective_preserve_home_battery(weekday)

        # Resolve sequential vehicle_id to actual VIN/BLE identifier
        # so per-vehicle checks work correctly for multi-vehicle setups
        vehicle_vin = self._resolve_vehicle_vin(vehicle_id)
        from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_shared_profile_soc
        shared_owner_id = canonical_shared_loadpoint_id(self.config_entry, vehicle_id)
        owner_lookup_id = shared_owner_id or vehicle_vin or vehicle_id
        charger_capability = await self._resolve_effective_charger_capability(
            vehicle_id,
            settings,
        )
        if charger_capability is not None:
            signature = (
                bool(charger_capability["association_known"]),
                bool(charger_capability["capability_known"]),
                int(charger_capability["max_charge_amps"]),
                int(charger_capability["voltage"]),
                int(charger_capability["phases"]),
                str(charger_capability["max_charge_amps_source"]),
            )
            signatures = getattr(
                self,
                "_charger_capability_signatures",
                None,
            )
            if signatures is None:
                signatures = {}
                self._charger_capability_signatures = signatures
            previous_signature = signatures.get(vehicle_id)
            signatures[vehicle_id] = signature
            if previous_signature is not None and previous_signature != signature:
                state.current_plan = None
                state.current_window = None
                _LOGGER.info(
                    "Auto-schedule: active charger capability changed for %s; "
                    "regenerating the plan",
                    vehicle_id,
                )

        # Keep the plan fresh before checking availability.
        from .generic_charger_soc import read_charger_soc, standalone_evac_soc_entities

        evac_entities = standalone_evac_soc_entities(self.config_entry, vehicle_id)

        def current_owner_soc():
            if evac_entities != standalone_evac_soc_entities(self.config_entry, vehicle_id):
                return None
            return read_charger_soc(self.hass, evac_entities)

        ev_soc = await self._get_vehicle_soc(vehicle_id)
        gap_runtime, gap_scope = _running_policy_gap_scope(self.hass, self.config_entry, vehicle_id, "smart_schedule")
        if shared_owner_id is not None and gap_scope is not None:
            # A cached level remains useful to forecasts, but does not end a
            # running session's live-data gap or renew charger authority.
            sample = resolve_shared_profile_soc(self.hass, self.config_entry, vehicle_id)
            ev_soc = int(sample.value) if sample is not None else None
        soc_hold = _policy_data_gap(
            gap_runtime, "smart_soc", gap_scope, (settings.target_soc, state.settings_revision),
            missing=ev_soc is None, valid=ev_soc is not None and ev_soc < settings.target_soc,
            label="EV battery level unavailable",
        )
        if ev_soc is None and soc_hold is None:
            state.current_plan = None
            state.current_window = None
            state.last_decision = "no_soc"
            state.last_decision_reason = (
                "No valid live or fresh profile-scoped SoC available"
            )
            if gap_scope is not None:
                await self._stop_charging(vehicle_id, settings, state, reason=state.last_decision_reason)
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            return
        if ev_soc is not None and ev_soc >= settings.target_soc:
            # A previously generated plan is no longer needed. Clear it before
            # any availability gate returns, otherwise the optimiser may keep
            # reserving EV load from a stale plan.
            state.current_plan = None
            state.current_window = None

        # Regenerate the plan before availability checks. The optimiser consumes
        # this plan as forecast load, so an away/unplugged EV with a deadline can
        # still protect future charging demand without issuing charger commands.
        draft = state.current_plan
        if isinstance(draft, ChargingPlan):
            standalone = self._standalone_no_grid_policy(settings, _plan_policy_weekday(draft, weekday))
            if draft.standalone_no_grid != (standalone is not None):
                state.current_plan = None
                state.current_window = None
        if (
            ev_soc is not None and ev_soc < settings.target_soc and
            (
                state.current_plan is None or
                state.last_plan_update is None or
                # last_plan_update is stamped with HA-local time in
                # _regenerate_plan(); read it back on the same clock (OB-31),
                # not the OS-local `now` used elsewhere in this method.
                _ha_local_now_naive() - state.last_plan_update > self._plan_update_interval
            )
        ):
            await self._regenerate_plan(
                vehicle_id,
                settings,
                state,
                current_soc=ev_soc,
                charger_capability=charger_capability,
            )

        availability = _RunningAvailabilityCheck(self.hass, self.config_entry, vehicle_id, "smart_schedule")
        location = await get_ev_location(self.hass, self.config_entry, vehicle_vin)
        if location not in ("home", "unknown") and not availability.permits(location=location):
            # Vehicle is away - don't try to charge
            if state.is_charging:
                # Stop any active charging session tracking
                state.is_charging = False
            state.last_decision = "away"
            state.last_decision_reason = f"Vehicle not at home (location: {location})"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            _LOGGER.debug(f"Auto-schedule: Vehicle {vehicle_id} not at home ({location}), skipping")
            return

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin)
        if not plugged_in and not availability.permits(plug_unreadable=True):
            if state.is_charging:
                state.is_charging = False
            state.last_decision = "unplugged"
            state.last_decision_reason = "Vehicle not plugged in"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            _LOGGER.debug(f"Auto-schedule: Vehicle {vehicle_id} not plugged in, skipping")
            return

        # Check if EV has reached target SoC
        if evac_entities:
            live_soc = current_owner_soc()
            if live_soc is None:
                state.current_plan = state.current_window = None
                state.last_decision = "no_soc"
                state.last_decision_reason = "Standalone EVAC battery reading or binding changed"
                return
            ev_soc = int(live_soc)
            if ev_soc >= settings.target_soc:
                state.current_plan = state.current_window = None
        if ev_soc is not None and ev_soc >= settings.target_soc:
            if shared_owner_id is not None:
                from .actions import record_smart_schedule_effective_authorization

                record_smart_schedule_effective_authorization(
                    self.config_entry, vehicle_id, allowed=False, source="target_reached", hass=self.hass,
                )
                transferred = await self._yield_to_ready_shared_solar(vehicle_id, live_status)
                if transferred is None:
                    return  # The awaited handover superseded the original stop decision.
                if transferred:
                    state.last_decision = "complete"
                    state.last_decision_reason = f"EV reached target {settings.target_soc}%; Solar Surplus took over"
                    return
            # Stop charging if still charging
            if state.is_charging or _matching_shared_mode_owner(
                self.hass, self.config_entry, vehicle_id, "smart_schedule"
            ):
                stopped = await self._stop_charging(
                    vehicle_id,
                    settings,
                    state,
                    reason=f"EV reached target {settings.target_soc}%",
                )
                state.last_decision = "complete"
                state.last_decision_reason = f"EV reached target {settings.target_soc}%"
                if not stopped:
                    state.last_decision_reason += "; stop unconfirmed, retry scheduled"
                    if not state.is_charging:
                        if effective_preserve_home_battery:
                            self._set_active_charging_preserve_intent(vehicle_id, state.last_decision_reason)
                        return
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    state.last_decision_reason,
                )
                return
            else:
                state.last_decision = "complete"
                state.last_decision_reason = f"EV at {ev_soc}% (target: {settings.target_soc}%)"
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    state.last_decision_reason,
                )
                return

        # Stop/target cleanup above remains available, but missing site inputs
        # must not become a synthetic zero that authorizes a positive start.
        solar_power = live_status.get("solar_power")
        load_power = live_status.get("load_power")
        if solar_power is None or load_power is None:
            state.last_decision = "waiting"
            state.last_decision_reason = "Home Load unavailable" if load_power is None else "Solar power unavailable"
            self._sync_active_charging_preserve_intent(
                vehicle_id, effective_preserve_home_battery, state, state.last_decision_reason,
            )
            return

        # Tesla integrations can retain the previous EVSE pilot limit while a
        # moved vehicle is idle.  The refresh coordinator first waits/polls,
        # then wakes the exact VIN, and only as a final fallback performs one
        # minimum-current probe for this exact Wall Connector connection
        # episode.  The task is backgrounded so the 30-second executor loop and
        # other vehicles remain independent.
        if (
            charger_capability is not None
            and charger_capability.get("capability_refresh_required")
            and re.fullmatch(
                r"[A-HJ-NPR-Z0-9]{17}",
                str(vehicle_vin or "").upper(),
            )
        ):
            await self._get_capability_refresh_coordinator().request(
                vehicle_id=vehicle_id,
                vehicle_vin=str(vehicle_vin).upper(),
                capability=charger_capability,
                configured_max_amps=settings.max_charge_amps,
                min_charge_amps=settings.min_charge_amps,
                voltage=settings.voltage,
                phases=settings.phases,
            )

        # =====================================================================
        # STANDARD CHARGING PLANNER
        # =====================================================================

        execution_plan = self.get_execution_plan(vehicle_id, state)
        if execution_plan is None:
            state.last_decision = "no_plan"
            state.last_decision_reason = "No charging plan available"
            self._sync_active_charging_preserve_intent(
                vehicle_id,
                effective_preserve_home_battery,
                state,
                state.last_decision_reason,
            )
            return

        # Get current conditions
        battery_soc = known_home_battery_soc(live_status)
        if battery_soc is None and not state.is_charging:
            from .actions import _dynamic_ev_state

            runtime = (_dynamic_ev_state.get(self.config_entry.entry_id, {}).get(shared_owner_id, {})
                       if shared_owner_id is not None else {})
            continuing = (runtime.get("active_profile_id") == vehicle_id
                          and runtime.get("active") and runtime.get("charging_started")
                          and not runtime.get("paused") and not runtime.get("pending_stop")
                          and not runtime.get("stop_outcome")
                          and _matching_shared_mode_owner(self.hass, self.config_entry, vehicle_id, "smart_schedule"))
            if not continuing:
                state.last_decision = "waiting"
                state.last_decision_reason = "Waiting for the home battery level (currently unknown)"
                self._sync_active_charging_preserve_intent(
                    vehicle_id, effective_preserve_home_battery, state, state.last_decision_reason,
                )
                return
        solar_power_kw = solar_power / 1000
        grid_power_kw = live_status.get("grid_power", 0) / 1000
        load_power_kw = load_power / 1000

        # Calculate current surplus
        current_surplus_kw = max(0, solar_power_kw - load_power_kw)

        # The shared loop may have sampled Amber in the previous period.
        # Read coverage again here instead of trusting a bare cents value.
        from .ev_pricing import uses_amber_smart_price

        price_entry = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        if current_price_cents is None or uses_amber_smart_price(self.config_entry, price_entry):
            current_price_cents = await self._get_current_price()
        try:
            current_price_cents = finite_price_cents(current_price_cents, "price_cents", legacy=True)
        except ValueError:
            current_price_cents = None

        # Keep the legacy start minimum for diagnostics/clients, not for
        # Smart start authorization. The inverter handles native discharge.
        # Use the departure-day policy that built the current plan. Falling
        # back to the current HA-local day preserves behavior when there is
        # no deadline or when an older plan has no target timestamp.
        policy_weekday = _plan_policy_weekday(execution_plan, weekday)
        effective_priority = settings.get_effective_priority(policy_weekday)
        effective_limit_grid = settings.get_effective_limit_grid_import(weekday)
        # A user can lower the ceiling while a previous plan remains cached
        # (for example if a replan fails). Enforce the live setting at the
        # command boundary rather than the old plan's price snapshot.
        effective_max_price = settings.get_effective_max_grid_price(policy_weekday)
        effective_home_min = settings.get_effective_min_battery_to_start(weekday)
        effective_consume_level = settings.get_effective_consume_battery_level(weekday)
        effective_stop_at_floor = settings.get_effective_stop_at_battery_floor(weekday)
        is_time_critical = effective_priority == ChargingPriority.TIME_CRITICAL

        # Consume battery logic: if consume_battery_level > 0, allow charging while
        # battery is above the consume level. When battery hits the floor:
        # - stop_at_battery_floor=True: block charging entirely
        # - stop_at_battery_floor=False: allow grid charging (planner proceeds normally)
        if battery_soc is not None and effective_consume_level > 0 and battery_soc <= effective_consume_level:
            if effective_stop_at_floor:
                reason = (
                    f"Battery {battery_soc:.0f}% at consume floor "
                    f"{effective_consume_level}% (stop at floor enabled)"
                )
                if state.is_charging or _matching_shared_mode_owner(
                    self.hass, self.config_entry, vehicle_id, "smart_schedule"
                ):
                    stopped = await self._stop_charging(
                        vehicle_id,
                        settings,
                        state,
                        reason=reason,
                    )
                    state.last_decision = "stopped" if stopped else "charging"
                    if not stopped:
                        reason += "; stop unconfirmed, retry scheduled"
                        if not state.is_charging:
                            state.last_decision_reason = reason
                            if effective_preserve_home_battery:
                                self._set_active_charging_preserve_intent(vehicle_id, reason)
                            return
                elif await self._stop_external_charging_if_needed(
                    vehicle_id,
                    settings,
                    state,
                    reason,
                ):
                    state.last_decision = "stopped"
                else:
                    state.last_decision = "waiting"
                state.last_decision_reason = reason
                self._sync_active_charging_preserve_intent(
                    vehicle_id,
                    effective_preserve_home_battery,
                    state,
                    reason,
                )
                return

        # Use planner's should_charge_now logic
        from .ev_pricing import get_current_export_price

        current_export_price_cents = get_current_export_price(
            self.hass,
            self.config_entry.entry_id,
        )
        should_charge, reason, source = await self.planner.should_charge_now(
            vehicle_id=vehicle_id,
            plan=execution_plan,
            current_surplus_kw=current_surplus_kw,
            current_price_cents=current_price_cents,
            current_export_price_cents=current_export_price_cents,
            battery_soc=battery_soc,
            min_battery_soc=effective_home_min,
            is_time_critical=is_time_critical,
            priority=effective_priority,
            no_grid=effective_limit_grid,
        )

        # The planner can refuse before the executor's tariff guard sees a
        # source. A missing quote is not the same as an ended paid window.
        price_hold = None
        amber_rollover = False
        running_mode = (gap_runtime.get("params") or {}).get("owner_mode") if gap_runtime else None
        if running_mode == "smart_schedule_solar_surplus":
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            solar_policy = get_stored_solar_surplus_config(entry_data)
            missing_export = (not should_charge and current_export_price_cents is None
                              and reason == "Export price unavailable; automatic solar charging paused")
            price_hold = _policy_data_gap(
                gap_runtime, "smart_export_price", gap_scope,
                (state.settings_revision, id(execution_plan), effective_priority,
                 get_solar_surplus_max_export_price_cents(solar_policy)),
                missing=missing_export, valid=(should_charge and source == "solar_surplus"
                    and current_export_price_cents is not None
                    and solar_surplus_price_allows_charging(current_export_price_cents, solar_policy)),
                label="Export price unavailable",
            )
            if price_hold is not None:
                should_charge, source = True, "solar_surplus"
        elif running_mode == "smart_schedule" and shared_owner_id is not None and (
            'amber_coordinator' in price_entry and uses_amber_smart_price(self.config_entry, price_entry)
        ):
            from .actions import _running_charger_confirms_availability
            from .ev_pricing import get_covering_amber_import_quote

            amber_rollover = True
            confirmed = get_covering_amber_import_quote(price_entry, now=ha_now, confirmed_only=True)
            policy = (state.settings_revision, settings.target_soc, effective_priority, effective_max_price,
                      effective_limit_grid, effective_preserve_home_battery)
            can_hold = bool(gap_scope and not effective_limit_grid and soc_hold is None
                and not self.planner._is_grid_charging_blocked_at(ha_now)
                and _running_charger_confirms_availability(self.hass, self.config_entry,
                    shared_owner_id, gap_runtime['params'], gap_runtime))
            flags = gap_runtime.setdefault('_policy_input_gaps', {})
            if confirmed is not None:
                flags.pop('smart_price', None)
                gap_runtime.pop('_smart_amber_price_grant', None)
                if (can_hold and should_charge and source.startswith('grid') and source != 'grid_opportunistic'
                        and current_price_cents == confirmed[2] and is_smart_schedule_grid_price_allowed(
                            source=source, price_cents=confirmed[2], max_grid_price_cents=effective_max_price,
                            priority=effective_priority)):
                    gap_runtime['_smart_amber_price_grant'] = (gap_scope, policy, confirmed[1], source)
            else:
                grant = gap_runtime.get('_smart_amber_price_grant')
                flags.pop('smart_price', None)
                if (can_hold and grant and grant[:2] == (gap_scope, policy)
                        and 0 <= (ha_now - grant[2]).total_seconds() < 90):
                    price_hold = flags['smart_price'] = 'Current grid import price unavailable; holding for up to 90 s after expiry'
                    should_charge, source = True, grant[3]
                elif source.startswith('grid'):
                    should_charge, source, reason = False, 'waiting', 'Current retail price unavailable'
        elif running_mode == "smart_schedule":
            missing_retail = (not should_charge and current_price_cents is None
                              and reason == "Current retail price unavailable")
            price_hold = _policy_data_gap(
                gap_runtime, "smart_free_price", gap_scope,
                (state.settings_revision, id(execution_plan), effective_priority,
                 effective_max_price, effective_limit_grid),
                missing=missing_retail, valid=(should_charge and source == "grid_free"
                    and current_price_cents is not None and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS
                    and is_smart_schedule_grid_price_allowed(source=source, price_cents=current_price_cents,
                        max_grid_price_cents=effective_max_price, priority=effective_priority)
                    and not self.planner._is_grid_charging_blocked_at(ha_now)),
                label="Current retail price unavailable",
            )
            if price_hold is not None:
                should_charge, source = True, "grid_free"

        opts = {**self.config_entry.data, **self.config_entry.options}
        effective_charger_type = _effective_auto_schedule_charger_type(settings, opts)
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry_data.get("optimization_coordinator")
        if should_charge and source == "home_battery":
            # This is a standalone forecast, never a substitute for an adopted
            # dispatch or permission to use grid when the battery runs out.
            standalone = not getattr(coordinator, "_enabled", False)
            budget, _, at_floor = self.planner._standalone_battery_budget(effective_consume_level) if standalone else (0., 0., False)
            if (not standalone or effective_preserve_home_battery
                    or battery_soc is None or battery_soc <= effective_consume_level or budget <= 0):
                should_charge = False
                reason = "Waiting for permitted home battery supply"
                if (at_floor and battery_soc is not None and not effective_stop_at_floor
                        and not effective_preserve_home_battery):
                    # Regenerate a separately priced grid window on the next
                    # evaluation; the expired battery window cannot grant it.
                    state.last_plan_update = None
            effective_limit_grid = True
        # A standalone forecast window does not need to throttle to live
        # solar when grid is free. Do not broaden the adopted site's source
        # allocation or change modes on a running-data grace period.
        standalone_free_grid = (
            not getattr(coordinator, "_enabled", False)
            and (shared_owner_id or vehicle_id, effective_charger_type) in {
                ("generic_ev", "generic"), ("sigenergy_charger", "sigenergy"),
            }
            and (effective_charger_type != "sigenergy"
                 or str(opts.get("sigenergy_charger_type") or "evac").lower() == "evac")
            and battery_soc is not None
            and soc_hold is None and availability.reason is None
        )
        if (not should_charge and source == "waiting" and standalone_free_grid
                and settings._canonical_source is not None and price_hold is None):
            # The enabled site optimizer handles solar opportunities through its
            # adopted allocation. Only standalone Smart may add a live window.
            from .actions import _calculate_solar_surplus

            solar_policy = await self._get_solar_surplus_config()
            if solar_surplus_price_allows_charging(current_export_price_cents, solar_policy):
                spare_kw = _calculate_solar_surplus(live_status, 0.0, solar_policy, self.hass, site_data=entry_data)
                if spare_kw >= max(1.5, settings.get_min_surplus_kw()) or running_mode == "smart_schedule_solar_surplus":
                    should_charge, source = True, "solar_surplus"
                    reason = f"Measured spare solar ({spare_kw:.1f} kW) outside the standalone schedule"
        if (
            should_charge and price_hold is None
            and source == "solar_surplus"
            and (standalone_free_grid or effective_priority == ChargingPriority.SOLAR_PREFERRED)
            and current_price_cents is not None
            and current_price_cents <= FREE_GRID_PRICE_EPSILON_CENTS
            and not effective_limit_grid
            and not self.planner._is_grid_charging_blocked_at(ha_now)
        ):
            if standalone_free_grid:
                source = "grid_free"
                reason = f"Free grid power ({current_price_cents:.1f}c/kWh) during a planned solar window"
            else:
                from .actions import _calculate_solar_surplus

                solar_config = {
                    **await self._get_solar_surplus_config(),
                    "home_battery_minimum": 0,
                    "min_battery_soc": 0,
                }
                available_surplus_kw = _calculate_solar_surplus(
                    live_status, (live_status.get("ev_power") or 0) / 1000,
                    solar_config, self.hass, site_data=entry_data,
                )
                if available_surplus_kw < settings.get_min_surplus_kw():
                    source = "grid_free"
                    reason = (f"Free grid power ({current_price_cents:.1f}c/kWh); "
                              f"usable solar surplus is {available_surplus_kw:.1f} kW")

        # Apply additional constraints based on priority mode
        checks_running_grid_price = bool(price_hold and amber_rollover)
        demand_blocked = False
        grid_policy_denied = False
        shared_paid_gap = (shared_owner_id is not None and running_mode == 'smart_schedule' and gap_scope is not None
                           and not amber_rollover and gap_runtime['params'].get('shared_loadpoint_binding'))
        ordinary_paid = source.startswith('grid') and source not in {'grid_free', 'grid_opportunistic'}
        slot = None
        if shared_paid_gap:
            from . import actions

            physical = shared_owner_id
            slot = actions._optimizer_ev_slot(self.hass, self.config_entry, physical, gap_runtime['params'])
            # Preserve the existing explicit-window hold when there never was
            # a usable optimizer row. It cannot extend a former optimizer hold
            # after its authority disappears, or mask a known zero.
            if slot is None and should_charge and ordinary_paid and '_smart_paid_price_gap' not in gap_runtime:
                shared_paid_gap = False
        if shared_paid_gap:
            _policy_data_gap(gap_runtime, 'smart_price', None, (), missing=False, valid=False, label='')
            eligible = (slot is not None and slot[3] > 0 and not effective_limit_grid
                        and effective_priority not in {ChargingPriority.SOLAR_ONLY, ChargingPriority.TIME_CRITICAL}
                        and not self.planner._is_grid_charging_blocked_at(ha_now)
                        and actions._running_charger_confirms_availability(
                            self.hass, self.config_entry, physical, gap_runtime['params'], gap_runtime))
            policy = (state.settings_revision, effective_priority, effective_max_price, settings.target_soc)
            allowed_quote = (current_price_cents is not None and current_price_cents > FREE_GRID_PRICE_EPSILON_CENTS
                             and is_smart_schedule_grid_price_allowed(source='grid_offpeak',
                                 price_cents=current_price_cents, max_grid_price_cents=effective_max_price,
                                 priority=effective_priority))
            missing = (eligible and current_price_cents is None and
                       ((should_charge and ordinary_paid) or reason == 'Current retail price unavailable'))
            shared_hold = _shared_paid_smart_price_gap(
                gap_runtime, (*gap_scope, policy), ha_now.timestamp(), missing=missing,
                valid=eligible and should_charge and ordinary_paid and allowed_quote,
            )
            if shared_hold:
                price_hold = shared_hold
                should_charge, source = True, source if ordinary_paid else 'grid_offpeak'
            checks_running_grid_price = missing or bool(shared_hold)
        if should_charge and source.startswith("grid"):
            # Check price constraint (but not for time_critical - deadline takes priority)
            price_allowed = is_smart_schedule_grid_price_allowed(
                source=source,
                price_cents=current_price_cents,
                max_grid_price_cents=effective_max_price,
                priority=effective_priority,
            )
            if not amber_rollover and not shared_paid_gap and source not in {"grid_free", "grid_opportunistic"} and effective_priority not in {
                ChargingPriority.SOLAR_ONLY, ChargingPriority.TIME_CRITICAL,
            }:
                checks_running_grid_price = True
                price_scope = gap_scope if (gap_runtime and gap_runtime.get("params", {}).get("owner_mode") == "smart_schedule") else None
                price_hold = _policy_data_gap(
                    gap_runtime, "smart_price", price_scope,
                    (state.settings_revision, effective_max_price, effective_priority, id(execution_plan), source),
                    missing=current_price_cents is None and not price_allowed, valid=price_allowed and current_price_cents is not None,
                    label="Current retail price unavailable",
                )
            if not price_allowed and price_hold is None:
                should_charge = False
                grid_policy_denied = True
                if current_price_cents is None:
                    reason = "Current retail price unavailable"
                else:
                    try:
                        cap = finite_price_cents(effective_max_price, "max_grid_price_cents", legacy=True)
                    except ValueError:
                        reason = "Smart Schedule grid price limit is invalid"
                    else:
                        reason = f"Grid price {current_price_cents:g}c > max {cap:g}c"

            # Solar-only blocks paid grid energy; the explicit free-grid
            # policy applies across every Smart Schedule strategy.
            elif (
                effective_priority == ChargingPriority.SOLAR_ONLY
                and source != "grid_free"
            ):
                should_charge = False
                reason = "Solar-only mode - no grid charging"
                grid_policy_denied = True

            # Block grid charging during demand-charge peak windows.
            # Mirrors the existing Tesla Powerwall block in __init__.py — when
            # demand_allow_grid_charging is False, grid imports during the peak
            # window would raise the billed peak. Manual/automation-initiated
            # charging (HA service calls, switch presses) bypasses this path.
            elif self.planner._is_grid_charging_blocked_at(dt_util.now()):
                should_charge = False
                demand_blocked = True
                grid_policy_denied = True
                reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"
        if not checks_running_grid_price or demand_blocked:
            _policy_data_gap(gap_runtime, "smart_price", None, (), missing=False, valid=False, label="")

        # For opportunistic grid charging, defer to price-level policy if configured.
        # The plan's cheapest window (e.g. 30c) can make even 12c look "opportunistic",
        # but the user may have a tighter threshold (e.g. 5c) in price-level settings.
        # Planned windows (source != "grid_opportunistic") are never blocked this way.
        if should_charge and source == "grid_opportunistic":
            executor = get_price_level_executor()
            if executor is not None:
                pl_settings = executor._get_settings()
                if pl_settings.get("enabled", False):
                    pl_should_charge, pl_reason, _ = await executor.get_charging_decision_for_vehicle(
                        vehicle_vin, current_price_cents
                    )
                    if not pl_should_charge:
                        should_charge = False
                        reason = f"Opportunistic blocked by price policy: {pl_reason}"
                        _LOGGER.debug(
                            f"Auto-schedule: opportunistic grid charging for {vehicle_id} "
                            f"blocked by price-level policy: {pl_reason}"
                        )

        # Check the live surplus constraint for solar charging. The minimum is
        # vehicle/path-specific: Tesla HA current entities commonly expose 0A
        # as stop and 1A as their lowest positive command, while missing or
        # invalid bounds retain the conservative 5A fallback.
        if should_charge and source == "solar_surplus":
            def _use_deadline_grid_fallback() -> bool:
                """Keep a permitted deadline from becoming solar-only at runtime."""
                nonlocal source, reason
                if (
                    not is_time_critical
                    or effective_limit_grid
                    or self.planner._is_grid_charging_blocked_at(dt_util.now())
                ):
                    return False
                source = "grid_deadline_fallback"
                reason = (
                    "Deadline solar forecast unavailable; using permitted grid "
                    "fallback"
                )
                _LOGGER.info(
                    "Auto-schedule: deadline solar window for %s lost live surplus; "
                    "using permitted grid fallback",
                    vehicle_id,
                )
                return True

            # Smart Solar does not spend the home battery. The controller
            # still checks live surplus, reserve and sustained-start timing.
            min_surplus = settings.get_min_surplus_kw()
            active_owner_mode = None
            from .actions import _dynamic_ev_state, _shared_smart_pause_without_draw, _shared_smart_solar_current_cap
            runtime = (_dynamic_ev_state.get(self.config_entry.entry_id, {}).get(shared_owner_id, {})
                       if shared_owner_id else {})
            runtime_params = runtime.get("params") or {}
            matching_runtime = bool(
                runtime.get("active")
                and runtime.get("active_profile_id") == vehicle_id
                and runtime_params.get("owner_mode") == "smart_schedule_solar_surplus"
            )
            # The executor flag can lag an established controller's stop grace.
            active_runtime = matching_runtime and bool(
                runtime.get("charging_started") or runtime.get("current_amps", 0) > 0
            )
            # A settled optimizer pause is not a physically running session.
            # Keep the future draft, but let the existing yield/stop path free
            # live priority so independent Solar can try its own discovery.
            if (matching_runtime and runtime.get("smart_solar_optimizer_pause") and not active_runtime
                    and not (runtime.get("target_amps") or runtime.get("_shared_start_waiting")
                             or runtime.get("pending_stop") or runtime.get("stop_outcome"))
                    and getattr(coordinator, "_enabled", False)
                    and _shared_smart_pause_without_draw(self.hass, self.config_entry, vehicle_id)
                    and _shared_smart_solar_current_cap(
                        self.hass, self.config_entry, shared_owner_id, runtime_params,
                    ) is None):
                should_charge, source = False, "waiting"
                reason = "Waiting for a current Smart Solar allocation"
            preserve_smart_owner = (
                active_runtime or bool(runtime.get("smart_solar_optimizer_pause"))
                if matching_runtime else state.is_charging
            )
            if preserve_smart_owner:
                from .ev_ownership import get_active_ev_owner_mode

                active_owner_mode = get_active_ev_owner_mode(self.hass, self.config_entry, owner_lookup_id)
            stop_delay_elapsed = bool(matching_runtime and runtime.get("smart_solar_stop_delay_elapsed"))
            if should_charge and _should_block_smart_schedule_solar_start(
                current_surplus_kw, min_surplus, active_owner_mode, stop_delay_elapsed=stop_delay_elapsed,
            ):
                hidden_solar_trial = False
                if shared_owner_id is not None and not effective_limit_grid and not stop_delay_elapsed:
                    from .actions import _smart_solar_discovery_grant

                    hidden_solar_trial = _smart_solar_discovery_grant(
                        self.hass, self.config_entry, shared_owner_id,
                        {"active_logical_vehicle_id": vehicle_id, "owner_mode": "smart_schedule_solar_surplus",
                         "_smart_handover_source": "solar_surplus", "_smart_handover_plan_id": id(execution_plan),
                         "voltage": settings.voltage, "phases": settings.phases,
                         "min_charge_amps": settings.min_charge_amps, "max_charge_amps": settings.max_charge_amps},
                        live_status, require_intent=False,
                    ) is not None
                if hidden_solar_trial:
                    reason = "Checking for solar hidden by zero export"
                elif not _use_deadline_grid_fallback():
                    should_charge = False
                    reason = f"Surplus {current_surplus_kw:.1f}kW < min {min_surplus:.1f}kW"
            elif should_charge and current_surplus_kw < min_surplus:
                reason = (
                    f"Active Solar Surplus session controls low-surplus stop "
                    f"({current_surplus_kw:.1f}kW < {min_surplus:.1f}kW)"
                )

        # A running controller must follow the selected source. A source-family
        # replacement is a new start; do not grant it with unknown battery SoC.
        desired_owner_mode = (
            "smart_schedule_solar_surplus" if source == "solar_surplus" else "smart_schedule"
        )
        active_owner_mode = None
        switch_active_controller = False
        data_hold = soc_hold is not None or price_hold is not None or availability.reason is not None
        if should_charge and (state.is_charging or battery_soc is None or data_hold):
            from .ev_ownership import get_active_ev_owner_mode

            active_owner_mode = get_active_ev_owner_mode(self.hass, self.config_entry, owner_lookup_id)
            switch_active_controller = (
                active_owner_mode in {"smart_schedule", "smart_schedule_solar_surplus"}
                and active_owner_mode != desired_owner_mode
            )
            if switch_active_controller and (battery_soc is None or data_hold):
                should_charge = False
                reason = "Waiting for missing data before changing charging source" if data_hold else (
                    "Waiting for the home battery level before changing charging source"
                )
        if should_charge and data_hold:
            current_runtime, current_scope = _running_policy_gap_scope(
                self.hass, self.config_entry, vehicle_id, "smart_schedule",
            )
            if (availability.reason is not None and not availability.still_running()
                    or ((soc_hold is not None or price_hold is not None)
                        and (current_runtime is not gap_runtime or current_scope != gap_scope))
                    or (not (amber_rollover and price_hold) and self.get_execution_plan(vehicle_id, state) is not execution_plan)):
                return
            state.last_decision = "charging"
            state.last_decision_reason = "; ".join(note for note in (soc_hold, price_hold, availability.reason) if note)
            return  # No new authorization, plan, start, or source change from grace.

        if (
            should_charge and state.is_charging and battery_soc is not None and not active_owner_mode
            and (effective_charger_type == "generic" or (
                effective_charger_type == "sigenergy"
                and str(opts.get("sigenergy_charger_type") or "evac").lower() == "evac"
            ))
        ):
            from .actions import is_shared_stop_fenced
            from .ev_ownership import ev_boost_dispatch_in_flight

            if (owner_lookup_id not in self._start_in_flight and vehicle_id not in self._start_in_flight
                    and not _get_active_dynamic_ev_mode(self.hass, self.config_entry, owner_lookup_id)
                    and not ev_boost_dispatch_in_flight(self.hass, self.config_entry, owner_lookup_id)
                    and not is_shared_stop_fenced(self.hass, self.config_entry, owner_lookup_id)):
                # A replacement controller may have ended without updating
                # this executor's flag. Rearm through the same adopted-plan
                # and live dispatch checks; this is not evidence of a stop.
                state.is_charging = False
                state.started_at = None

        # Record the post-policy decision and the operands actually consumed.
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                reason_code = ('price_unavailable' if reason == 'Current retail price unavailable' else
                               'above_price_cap' if reason.startswith('Grid price ') else
                               'solar_only' if reason.startswith('Solar-only') else
                               'demand_window' if reason.startswith('In demand peak') else
                               'price_policy_blocked' if reason.startswith('Opportunistic blocked') else
                               'battery_below_pause_floor' if reason.startswith('Battery ') else
                               'insufficient_surplus' if reason.startswith(('Surplus ', 'Strict solar surplus ')) and not should_charge else
                               'evaluation')
                try:
                    from .actions import _current_decision_trace
                    trace_id = _current_decision_trace()
                except Exception:
                    trace_id = None
                observer.emit('ev', {'event': 'smart_schedule_policy', 'trace_id': trace_id, 'profile': vehicle_id,
                    'should_charge': should_charge, 'reason': reason_code, 'source': source,
                    'ev_soc': ev_soc, 'target_soc': settings.target_soc,
                    'battery_soc': battery_soc, 'min_battery_soc': effective_home_min,
                    'price_cents': current_price_cents, 'export_price_cents': current_export_price_cents,
                    'max_price_cents': effective_max_price, 'solar_power_kw': solar_power_kw,
                    'home_load_kw': load_power_kw, 'solar_surplus_kw': current_surplus_kw,
                    'time_critical': is_time_critical})
        except Exception:
            pass

        if not should_charge and source == "waiting" and gap_runtime is not None and shared_owner_id is not None:
            from .actions import _resolve_max_grid_import_kw, _shared_smart_reprice_hold, _shared_smart_solar_rollover_hold

            if (current_price_cents is not None and current_price_cents > 0 and gap_scope is not None
                    and (gap_runtime.get('params') or {}).get('owner_mode') == 'smart_schedule'):
                limit = await _resolve_max_grid_import_kw(self.hass, self.config_entry, gap_runtime['params'])
                live_runtime, live_scope = _running_policy_gap_scope(
                    self.hass, self.config_entry, vehicle_id, 'smart_schedule',
                )
                if (live_runtime is not gap_runtime or live_scope != gap_scope
                        or self.get_execution_plan(vehicle_id, state) is not execution_plan):
                    return  # A successor decision must use the new scope/plan.
                if _shared_smart_reprice_hold(self.hass, self.config_entry, shared_owner_id,
                        gap_runtime, live_status, 12.5 if limit is None else limit):
                    state.last_decision = 'charging'
                    state.last_decision_reason = 'Holding verified rate while Smart replans at the confirmed price'
                    return

            if _shared_smart_solar_rollover_hold(
                self.hass, self.config_entry, shared_owner_id, gap_runtime, live_status,
            ):
                state.last_decision = "charging"
                state.last_decision_reason = "Holding verified Smart Solar rate while the next plan is pending"
                return  # No new Start, rate permission, or transfer from this hold.

        waiting_for_paid_allocation = (
            should_charge and not state.is_charging and shared_owner_id is not None
            and source.startswith("grid") and source != "grid_free"
            and getattr(coordinator, "_enabled", False) and execution_plan is state.current_plan
        )
        if waiting_for_paid_allocation:
            should_charge = False
            reason = "Waiting for the optimizer to allocate paid Smart charging"

        if should_charge and evac_entities:
            live_soc = current_owner_soc()
            if live_soc is None or live_soc >= settings.target_soc:
                state.current_plan = state.current_window = None
                state.last_decision = "waiting"
                state.last_decision_reason = "Standalone EVAC battery reading changed; rechecking next cycle"
                return

        # Publish the effective, post-policy decision separately from the
        # stored optimizer envelope. A bounded exact-VIN free-grid signal is
        # the only authority dynamic control may use to disregard an LP zero.
        if should_charge and (effective_charger_type, vehicle_id) in {
            ("generic", "generic_ev"), ("sigenergy", "sigenergy_charger"),
        }:
            # This defers the standalone Solar candidate, not a dispatch decision.
            state.unshared_charge_intent_at = time.monotonic()
        if (
            effective_charger_type == "generic"
            or (
                effective_charger_type == "sigenergy"
                and str(opts.get("sigenergy_charger_type") or "evac").lower()
                == "evac"
            )
        ):
            from .actions import _record_automated_shared_loadpoint_decision

            _record_automated_shared_loadpoint_decision(
                self.hass,
                self.config_entry,
                allowed=should_charge,
                responsible_mode="smart_schedule",
                reason=reason,
                source=source,
            )

        from . import actions as actions_module

        record_authorization = getattr(
            actions_module,
            "record_smart_schedule_effective_authorization",
            None,
        )
        if callable(record_authorization):
            record_authorization(
                self.config_entry,
                vehicle_id if vehicle_id in ("shared_ev_profile_a", "shared_ev_profile_b") else (vehicle_vin or vehicle_id),
                allowed=should_charge,
                source=source,
                hass=self.hass,
                grid_policy_denied=grid_policy_denied and not data_hold,
                # A fresh adopted schedule can leave this slot empty. That
                # yields live ownership but is not a ban on reconsidering it.
                # A shared draft with no window is likewise not a policy
                # veto of PV that the joint optimizer can allocate itself.
                optimizer_wait=(waiting_for_paid_allocation or (
                    not should_charge and source == "waiting" and not data_hold
                    and ((execution_plan is not state.current_plan and (is_time_critical or current_price_cents is not None))
                         or (shared_owner_id is not None and getattr(coordinator, "_enabled", False)
                             and current_price_cents is not None))
                )),
            )

        # Find current window (if in one)
        current_window = None
        battery_window = None
        for window in execution_plan.windows:
            try:
                window_start, window_end, comparison_now = (
                    _schedule_window_for_comparison(
                        window.start_time,
                        window.end_time,
                        _ha_local_now_naive(),
                    )
                )
                if window_start <= comparison_now < window_end:
                    if current_window is None:
                        current_window = window
                    if window.source == source:
                        current_window = window
                        if should_charge and source == "home_battery" and not data_hold:
                            battery_window = (
                                time.monotonic() + (window_end - comparison_now).total_seconds(),
                                window.estimated_power_kw,
                                effective_consume_level,
                            )
                        break
            except (TypeError, ValueError):
                continue

        state.current_window = current_window
        # Relax this per-day setting only on a valid grid decision at the
        # floor. An idle ESS or a solar/battery window is not grid authority.
        grid_after_floor_pct = None
        if (
            effective_limit_grid and not effective_stop_at_floor
            and not effective_preserve_home_battery and not data_hold
            and should_charge and source.startswith("grid")
            and current_price_cents is not None and battery_soc is not None
            and (effective_charger_type == "generic" or (
                effective_charger_type == "sigenergy"
                and str(opts.get("sigenergy_charger_type") or "evac").lower() == "evac"
            ))
            and (not getattr(coordinator, "_enabled", False)
                 or execution_plan is not state.current_plan)
        ):
            reserve_reader = getattr(coordinator, "_hardware_reserve_ratio", None)
            reserve_ratio = reserve_reader() if callable(reserve_reader) else None
            reserve = float(reserve_ratio) * 100 if isinstance(reserve_ratio, (int, float)) else 0.0
            floor = max(effective_consume_level, reserve)
            if 0 < floor and battery_soc <= floor:
                grid_after_floor_pct = floor

        if availability.still_running() and self.get_execution_plan(vehicle_id, state) is execution_plan:
            runtime_params = (availability.runtime or {}).get("params") or {}
            if runtime_params.get("owner_mode") == "smart_schedule":
                runtime_params["no_grid_import"] = effective_limit_grid and grid_after_floor_pct is None
                runtime_params["_smart_grid_after_floor_pct"] = grid_after_floor_pct
                runtime_params["_smart_grid_after_floor_at"] = time.monotonic()
                runtime_params["_smart_home_battery_window"] = battery_window

        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                from .actions import _current_decision_trace
                observer.emit('ev', {'event': 'smart_schedule_window', 'trace_id': _current_decision_trace(),
                    'profile': vehicle_id, 'source': source, 'should_charge': should_charge,
                    'window_start': getattr(current_window, 'start_time', None),
                    'window_end': getattr(current_window, 'end_time', None),
                    'window_price_cents': getattr(current_window, 'price_cents_kwh', None),
                    'target_time': getattr(state.current_plan, 'target_time', None)})
        except Exception:
            pass

        # Log the decision
        _LOGGER.debug(
            f"Auto-schedule decision for {vehicle_id}: should_charge={should_charge}, "
            f"reason={reason}, source={source}, is_charging={state.is_charging}"
        )

        # Take action
        if should_charge and battery_soc is not None and (not state.is_charging or switch_active_controller):
            if self.get_execution_plan(vehicle_id, state) is not execution_plan:
                return
            started = await self._start_charging(
                vehicle_id,
                settings,
                state,
                source,
                force_max_rate=_should_force_deadline_max_rate(
                    is_time_critical=is_time_critical,
                    source=source,
                    limit_grid_import=effective_limit_grid,
                    current_window=current_window,
                ),
                **({"grid_after_floor_pct": grid_after_floor_pct} if grid_after_floor_pct is not None else {}),
                **({"standalone_evac_soc_scope": (tuple(evac_entities), settings.target_soc)} if evac_entities else {}),
            )
            if started is not False and state.is_charging:
                if (
                    switch_active_controller
                    and desired_owner_mode == "smart_schedule"
                ):
                    await self._restore_curtailment(state)
                state.last_decision = (
                    "switched" if switch_active_controller else "started"
                )
                state.last_decision_reason = reason
                if switch_active_controller:
                    _LOGGER.info(
                        "Auto-schedule: Switched %s controller from %s to %s",
                        vehicle_id,
                        active_owner_mode,
                        desired_owner_mode,
                    )
            else:
                if switch_active_controller:
                    # A replacement can fail either before or after the shared
                    # start path releases the previous controller. Reconcile
                    # the executor with ownership instead of assuming teardown
                    # happened.
                    remaining_owner_mode = get_active_ev_owner_mode(
                        self.hass,
                        self.config_entry,
                        owner_lookup_id,
                    )
                    state.is_charging = remaining_owner_mode in {
                        "smart_schedule",
                        "smart_schedule_solar_surplus",
                    }
                    if (
                        remaining_owner_mode
                        != "smart_schedule_solar_surplus"
                    ):
                        await self._restore_curtailment(state)
                if state.is_charging:
                    state.last_decision = "charging"
                    suffix = "controller switch"
                else:
                    state.last_decision = "waiting"
                    suffix = "start"
                wait = "retry scheduled" if vehicle_id in self._start_failure_state else "deferred"
                reason = f"{reason}; {suffix} {wait}"
                state.last_decision_reason = reason
        elif not should_charge:
            self._clear_start_failure(vehicle_id)
            if source == "waiting" and shared_owner_id is not None:
                transferred = await self._yield_to_ready_shared_solar(vehicle_id, live_status)
                if transferred is None:
                    return
                if transferred:
                    state.last_decision = "waiting"
                    state.last_decision_reason = f"{reason}; Solar Surplus took over"
                    return
            if state.is_charging or _matching_shared_mode_owner(
                self.hass, self.config_entry, vehicle_id, "smart_schedule"
            ):
                # Restore backup reserve when stopping - we'll set it again when next window starts
                stopped = await self._stop_charging(
                    vehicle_id,
                    settings,
                    state,
                    reason=reason,
                )
                if stopped:
                    state.last_decision = "stopped"
                else:
                    state.last_decision = "charging"
                    reason = f"{reason}; stop unconfirmed, retry scheduled"
                    if not state.is_charging:
                        state.last_decision_reason = reason
                        if effective_preserve_home_battery:
                            self._set_active_charging_preserve_intent(vehicle_id, reason)
                        return
            elif await self._stop_external_charging_if_needed(
                vehicle_id,
                settings,
                state,
                reason,
            ):
                state.last_decision = "stopped"
            else:
                state.last_decision = "waiting"
            state.last_decision_reason = reason
        elif active_owner_mode == "manual_solar_surplus":
            state.last_decision = "external"
            state.last_decision_reason = "A timed Solar Surplus session controls charging"
        else:
            state.last_decision = "charging"
            state.last_decision_reason = reason
            if active_owner_mode == "smart_schedule_solar_surplus":
                from .actions import _dynamic_ev_state

                runtime = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(owner_lookup_id, {})
                if (runtime.get("active") and not runtime.get("pending_stop")
                        and not runtime.get("stop_outcome")
                        and (runtime.get("params") or {}).get("owner_mode") == active_owner_mode
                        and (not shared_owner_id or runtime.get("active_profile_id") == vehicle_id)
                        and runtime.get("current_amps") == 0
                        and (runtime.get("target_amps") or 0) <= 0
                        and not runtime.get("transport_recovery_pending")):
                    pause_reason = runtime.get("paused_reason") or runtime.get("reason") or "waiting for surplus"
                    state.last_decision = "waiting"
                    state.last_decision_reason = f"Solar controller paused: {pause_reason}"
            elif active_owner_mode == "smart_schedule" and (grid_hold := self._smart_grid_hold_reason(vehicle_id)):
                state.last_decision = "waiting"
                state.last_decision_reason = grid_hold
        self._sync_active_charging_preserve_intent(
            vehicle_id,
            effective_preserve_home_battery,
            state,
            reason,
        )

    def custom_preview_charger_inputs(self, vehicle_id: str) -> dict[str, Any]:
        """Reuse the supported charger's planning constraints for a custom preview."""
        from copy import deepcopy
        from ..const import (
            CONF_GENERIC_CHARGER_ENABLED, CONF_SIGENERGY_CHARGER_ENABLED,
            CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC,
        )
        from ..optimization.ev_load_plan import smart_schedule_min_amps

        entry = self.config_entry
        settings = self._settings.get(self._settings_vehicle_id(vehicle_id))
        if entry is None or settings is None:
            return {}
        settings = deepcopy(settings)
        self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
        opts = {**entry.data, **entry.options}
        backend = _effective_auto_schedule_charger_type(settings, opts)
        if not (
            (backend == "generic" and opts.get(CONF_GENERIC_CHARGER_ENABLED))
            or (backend == "sigenergy" and opts.get(CONF_SIGENERGY_CHARGER_ENABLED)
                and (opts.get(CONF_SIGENERGY_CHARGER_TYPE) or SIGENERGY_CHARGER_EVAC) == SIGENERGY_CHARGER_EVAC)
        ):
            return {}
        step_kw = settings.voltage * settings.phases / 1000.0
        if not math.isfinite(step_kw) or step_kw <= 0:
            return {}
        minimum_amps = smart_schedule_min_amps(
            self.hass, entry, vehicle_id, settings.min_charge_amps, charger_type=backend,
        )
        return {
            "reserved_ev_power_schedule": self._other_planned_ev_power_schedule(vehicle_id),
            "charging_power_step_kw": step_kw,
            "minimum_charging_power_kw": minimum_amps * step_kw,
        }

    def _other_planned_ev_power_schedule(
        self,
        vehicle_id: str,
    ) -> _EVPowerReservations:
        """Sum other cars' simultaneous reservations over their actual windows."""
        events: dict[datetime, list[tuple[tuple[str, bool], float, int]]] = {}
        from .shared_loadpoint import (
            canonical_shared_loadpoint_id,
            is_retired_shared_vehicle_id,
        )

        shared_loadpoint = canonical_shared_loadpoint_id(self.config_entry, vehicle_id)
        for other_id, other_state in self._state.items():
            if vehicle_ids_match(vehicle_id, other_id):
                continue
            if self.config_entry and is_retired_shared_vehicle_id(self.config_entry, other_id):
                continue
            # A settings POST can plan before selector reconciliation. A sibling's
            # retained draft is not concurrent demand on the same physical outlet.
            if shared_loadpoint is not None and shared_loadpoint == canonical_shared_loadpoint_id(
                self.config_entry, other_id
            ):
                continue
            other_settings = self._settings.get(other_id)
            if other_settings is None or not other_settings.enabled:
                continue
            # An absent vehicle keeps its plan so the optimiser can protect its
            # future demand, but it cannot compete for site import capacity
            # right now. Counting it here throttles the car that IS on the
            # charger -- symmetrically, so with two cars neither plans at the
            # charger's real rate even when only one is home.
            if other_state.last_decision in AWAY_EV_DECISIONS:
                continue
            other_plan = other_state.current_plan
            if other_plan is None:
                continue

            for window in other_plan.windows:
                try:
                    start = _forecast_instant(window.start_time)
                    end = _forecast_instant(window.end_time)
                    power_kw = float(window.estimated_power_kw)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(power_kw) or power_kw <= 0:
                    continue
                if end <= start:
                    continue
                reservation = (other_id, bool(getattr(window, "solar_top_up", False)))
                events.setdefault(start, []).append((reservation, power_kw, 1))
                events.setdefault(end, []).append((reservation, power_kw, -1))

        active: dict[tuple[str, bool], Counter[float]] = {}
        times = []
        powers = []
        for instant, changes in sorted(events.items()):
            for other_id, power_kw, delta in changes:
                counts = active.setdefault(other_id, Counter())
                counts[power_kw] += delta
                if counts[power_kw] == 0:
                    del counts[power_kw]
                if not counts:
                    del active[other_id]
            # Only explicitly paired residuals add to a car's ordinary draw.
            total = sum(max(counts) for counts in active.values())
            if not powers or abs(total - powers[-1]) > 1e-9:
                times.append(instant)
                powers.append(total)
        return _EVPowerReservations(tuple(times), tuple(powers))

    def _standalone_no_grid_policy(self, settings, weekday) -> tuple[float, bool, bool] | None:
        """The unified optimizer owns the source split whenever enabled."""
        entry = self.config_entry
        opts = {**entry.data, **entry.options}
        backend = _effective_auto_schedule_charger_type(settings, opts)
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("optimization_coordinator")
        if (getattr(coordinator, "_enabled", False) or not settings.get_effective_limit_grid_import(weekday)
                or backend not in ("generic", "sigenergy")
                or (backend == "sigenergy" and str(opts.get("sigenergy_charger_type") or "evac").lower() != "evac")):
            return None
        return (settings.get_effective_consume_battery_level(weekday),
                settings.get_effective_stop_at_battery_floor(weekday),
                settings.get_effective_preserve_home_battery(weekday))

    async def _regenerate_plan(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        current_soc: Optional[int] = None,
        charger_capability: Optional[dict] = None,
        available_from: Optional[datetime] = None,
        *,
        preview: bool = False,
    ) -> None:
        """Regenerate the charging plan based on current forecasts."""
        if getattr(state, "settings_write_pending", False):
            return
        opts = {**self.config_entry.data, **self.config_entry.options}
        if _effective_auto_schedule_charger_type(settings, opts) is None:
            state.current_plan = None
            return
        settings_revision = getattr(state, "settings_revision", 0)
        # HA-local, not OS-local: on UTC-container installs with a non-UTC HA
        # timezone, datetime.now() can disagree with the true local weekday
        # for the whole UTC-offset window each day, picking the wrong day's
        # departure_times entry/priority (OB-15). last_plan_update is also
        # stamped from this same value below, so refresh_optimizer_forecast_plans()
        # and _evaluate_vehicle() must read staleness against this same
        # HA-local clock (OB-31) rather than a mismatched datetime.now().
        now = _ha_local_now_naive()
        departure_reference = max(now, _as_ha_local_naive(available_from)) if available_from is not None else now

        # Determine target time from per-day departure_times
        target_time = None
        departures = settings.departure_times
        if not departures and settings.departure_time:
            departures = dict.fromkeys(settings.departure_days or [], settings.departure_time)
        for days_ahead in range(8):
            check_time = departure_reference + timedelta(days=days_ahead)
            weekday = check_time.weekday()
            if weekday not in departures:
                continue
            try:
                dep_hour, dep_min = map(int, departures[weekday].split(":"))
                candidate = check_time.replace(hour=dep_hour, minute=dep_min, second=0, microsecond=0)
            except (AttributeError, TypeError, ValueError):
                _LOGGER.warning("Invalid departure time for weekday %s", weekday)
                continue
            if candidate > departure_reference:
                target_time = candidate
                break

        # Get current SoC from vehicle sensors when the caller has not already
        # done so for availability/target checks.
        if current_soc is None:
            current_soc = await self._get_vehicle_soc(vehicle_id)
        if getattr(state, "settings_revision", 0) != settings_revision:
            return
        if current_soc is None:
            state.current_plan = None
            state.current_window = None
            state.last_decision = "soc_unavailable"
            state.last_decision_reason = "Selected vehicle SOC unavailable"
            return

        try:
            resolved_capacity = self.resolve_vehicle_capacity(vehicle_id, settings)
            if charger_capability is None:
                charger_capability = (
                    await self._resolve_effective_charger_capability(
                        vehicle_id,
                        settings,
                    )
                )
            charger_power_kw = settings.get_max_charge_power_kw()
            charger_voltage = settings.voltage
            charger_phases = settings.phases
            # A live EVSE limit is a planning fact only once the resolver has
            # actually identified the charger. Its unknown-charger result is
            # the 5A command-path safety floor
            # (TESLA_UNKNOWN_CHARGER_SAFE_AMPS), which is what an away,
            # unplugged, or asleep vehicle reports -- and this plan is
            # deliberately regenerated *before* the availability gates so an
            # absent EV still protects its future demand in the optimiser.
            # Planning at that floor forecasts 1.15kW single-phase (3.45kW on
            # three phases) for a 32A loadpoint, under-reserving the real
            # demand and stretching the plan across hours it does not need.
            # The floor still governs the command path in _start_charging()
            # and _set_vehicle_charge_rate(), where the EVSE is present.
            if charger_capability is not None and charger_capability.get(
                "capability_known"
            ):
                charger_voltage = charger_capability["voltage"]
                charger_phases = charger_capability["phases"]
                charger_power_kw = (
                    charger_capability["max_charge_amps"]
                    * charger_voltage
                    * charger_phases
                    / 1000.0
                )
            elif charger_capability is not None:
                _LOGGER.debug(
                    "Auto-schedule: planning %s at its configured %.1fkW; the "
                    "live charger capability is unavailable (%s)",
                    vehicle_id,
                    charger_power_kw,
                    charger_capability.get("max_charge_amps_source"),
                )
            # Use per-day priority based on the target departure day
            planning_weekday = (
                target_time.weekday() if target_time else now.weekday()
            )
            effective_priority = settings.get_effective_priority(planning_weekday)
            charging_power_step_kw = (
                charger_voltage * charger_phases / 1000.0
            )
            from ..optimization.ev_load_plan import smart_schedule_min_amps

            planning_min_amps = smart_schedule_min_amps(
                self.hass, self.config_entry, vehicle_id, settings.min_charge_amps,
                charger_type=settings.charger_type,
            )
            preview_options = {"preview": True} if preview else {}
            plan = await self.planner.plan_charging(
                vehicle_id=vehicle_id,
                current_soc=current_soc,
                available_from=available_from,
                target_soc=settings.target_soc,
                target_time=target_time,
                resolved_capacity=resolved_capacity,
                priority=effective_priority,
                charger_power_kw=charger_power_kw,
                max_grid_price_cents=settings.get_effective_max_grid_price(
                    planning_weekday
                ),
                minimum_charging_power_kw=(
                    planning_min_amps * charging_power_step_kw
                ),
                charging_power_step_kw=charging_power_step_kw,
                reserved_ev_power_schedule=(
                    self._other_planned_ev_power_schedule(vehicle_id)
                ),
                standalone_no_grid=self._standalone_no_grid_policy(settings, planning_weekday),
                **preview_options,
            )

            if getattr(state, "settings_revision", 0) != settings_revision:
                return
            if isinstance(plan, ChargingPlan):
                plan.settings_revision = settings_revision
            state.current_plan = plan
            state.last_plan_update = now

            _LOGGER.info(
                f"Auto-schedule: Regenerated plan for {vehicle_id} - "
                f"{len(plan.windows)} windows, {plan.estimated_solar_kwh:.1f}kWh solar, "
                f"{plan.estimated_grid_kwh:.1f}kWh grid, ${plan.estimated_cost_cents/100:.2f} est cost"
            )
        except Exception as e:
            _LOGGER.error(f"Failed to regenerate plan for {vehicle_id}: {e}")

    def _sync_inactive_smart_schedule_preserve_intent(
        self,
        reason: str = "no active Smart Schedule charging",
    ) -> None:
        """Clear Smart Schedule preserve unless a vehicle is actively charging."""
        from ..const import DOMAIN

        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") != "smart_schedule":
            return

        if self._active_charging_preserve_vehicles:
            self._write_smart_schedule_preserve_state(
                self._smart_schedule_active_preserve_reason(reason)
            )
            return

        was_active = bool(state.get("active"))
        state.update({
            "active": False,
            "mode": "no_discharge_charge_allowed",
            "source": "smart_schedule",
            "reason": reason,
        })
        _notify_ev_preserve_transition(entry_data, was_active)
        if was_active:
            _LOGGER.info(
                "Smart Schedule: cleared inactive home battery preserve request%s",
                f" ({reason})" if reason else "",
            )

    def _write_smart_schedule_preserve_state(self, reason: str) -> None:
        """Publish Smart Schedule preserve state without overwriting other EV modes."""
        from ..const import DOMAIN

        entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        existing = entry_data.get("scheduled_ev_preserve_state", {})
        if existing.get("active") and existing.get("source") not in (None, "smart_schedule"):
            return
        was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
        entry_data["scheduled_ev_preserve_state"] = {
            "active": True,
            "mode": "no_discharge_charge_allowed",
            "source": "smart_schedule",
            "reason": reason,
        }
        _notify_ev_preserve_transition(entry_data, was_active)

    def _smart_schedule_active_preserve_reason(self, fallback: str = "") -> str:
        """Return a representative reason for active Smart Schedule preserve."""
        for vehicle_id in sorted(self._active_charging_preserve_vehicles):
            reason = self._active_charging_preserve_reasons.get(vehicle_id)
            if reason:
                return reason
        return fallback

    def _set_active_charging_preserve_intent(self, vehicle_id: str, reason: str) -> None:
        """Request no-discharge mode while Smart Schedule is actively charging."""
        self._active_charging_preserve_vehicles.add(vehicle_id)
        self._active_charging_preserve_reasons[vehicle_id] = reason
        self._write_smart_schedule_preserve_state(reason)

    def _clear_active_charging_preserve_intent(
        self,
        vehicle_id: str,
        reason: str = "",
    ) -> None:
        """Clear Smart Schedule active-charge preserve intent."""
        from ..const import DOMAIN

        self._active_charging_preserve_vehicles.discard(vehicle_id)
        self._active_charging_preserve_reasons.pop(vehicle_id, None)
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") != "smart_schedule":
            return
        if self._active_charging_preserve_vehicles:
            self._write_smart_schedule_preserve_state(
                self._smart_schedule_active_preserve_reason(reason)
            )
            return
        self._sync_inactive_smart_schedule_preserve_intent(reason)

    def _sync_active_charging_preserve_intent(
        self,
        vehicle_id: str,
        preserve_home_battery: bool,
        state: AutoScheduleState,
        reason: str,
    ) -> None:
        """Keep active Smart Schedule preserve aligned with charging state."""
        if state.is_charging and preserve_home_battery:
            self._set_active_charging_preserve_intent(vehicle_id, reason)
        else:
            self._clear_active_charging_preserve_intent(vehicle_id, reason)

    async def refresh_optimizer_forecast_plans(
        self,
        current_price_cents: Optional[float] = None,
    ) -> None:
        """Refresh EV forecast plans for the optimiser without charger commands."""
        for vehicle_id, settings in self._settings.items():
            if not settings.enabled:
                continue

            try:
                self._sync_charger_params_from_vehicle_configs(vehicle_id, settings)
                state = self.get_state(vehicle_id)
                now = _ha_local_now_naive()
                vehicle_vin = self._resolve_vehicle_vin(vehicle_id)

                ev_soc = await self._get_vehicle_soc(vehicle_id)
                if ev_soc is None:
                    state.current_plan = None
                    state.current_window = None
                    state.last_decision = "no_soc"
                    state.last_decision_reason = (
                        "No valid live or fresh profile-scoped SoC available"
                    )
                    continue
                if ev_soc >= settings.target_soc:
                    state.current_plan = None
                    state.current_window = None
                    state.last_decision = "complete"
                    state.last_decision_reason = (
                        f"EV at {ev_soc}% (target: {settings.target_soc}%)"
                    )
                    continue

                if getattr(state.current_plan, "standalone_no_grid", False):
                    state.current_plan = None
                    state.current_window = None
                if (
                    state.current_plan is None
                    or state.last_plan_update is None
                    or now - state.last_plan_update > self._plan_update_interval
                ):
                    await self._regenerate_plan(
                        vehicle_id,
                        settings,
                        state,
                        current_soc=ev_soc,
                    )

                location = await get_ev_location(
                    self.hass,
                    self.config_entry,
                    vehicle_vin,
                )
                if location not in ("home", "unknown"):
                    state.last_decision = "away"
                    state.last_decision_reason = (
                        f"Vehicle not at home (location: {location})"
                    )
                    continue

                plugged_in = await is_ev_plugged_in(
                    self.hass,
                    self.config_entry,
                    vehicle_vin,
                )
                if not plugged_in:
                    state.last_decision = "unplugged"
                    state.last_decision_reason = "Vehicle not plugged in"
                    continue

                if state.current_plan is None:
                    state.last_decision = "no_plan"
                    state.last_decision_reason = "No charging plan available"
                else:
                    state.last_decision = "forecast_ready"
                    state.last_decision_reason = (
                        "EV forecast refreshed for Smart Optimization"
                    )

            except Exception as err:
                _LOGGER.debug(
                    "Auto-schedule forecast refresh failed for %s: %s",
                    vehicle_id,
                    err,
                )

        self._sync_inactive_smart_schedule_preserve_intent()

    async def _get_current_price(self) -> Optional[float]:
        """Get current import price from available sources (provider-aware).

        Uses real-time TOU calculation for custom/Tesla tariffs to ensure prices
        update when TOU periods change throughout the day.
        """
        from ..const import DOMAIN, CONF_ELECTRICITY_PROVIDER

        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})

            # Get electricity provider
            electricity_provider = self.config_entry.options.get(
                CONF_ELECTRICITY_PROVIDER,
                self.config_entry.data.get(CONF_ELECTRICITY_PROVIDER, "amber")
            )

            if electricity_provider == "amber":
                from .ev_pricing import get_covering_amber_import_quote
                quote = get_covering_amber_import_quote(entry_data)
                return quote[2] if quote is not None else None
            if electricity_provider == "flow_power":
                from .ev_pricing import get_automation_import_price
                return get_automation_import_price(entry_data)

            elif electricity_provider == "epex":
                from .ev_pricing import get_current_retail_price

                return get_current_retail_price(
                    self.hass,
                    self.config_entry.entry_id,
                )

            elif electricity_provider in ("agl", "globird", "aemo_vpp"):
                # Static providers: use real-time calculation from tariff schedule.
                tariff_schedule = entry_data.get("tariff_schedule", {})
                if tariff_schedule:
                    from ..__init__ import get_current_price_from_tariff_schedule

                    # Use real-time TOU calculation if TOU periods are defined
                    if tariff_schedule.get("tou_periods"):
                        buy_cents, _, current_period = get_current_price_from_tariff_schedule(tariff_schedule)
                        _LOGGER.debug(f"Current price from TOU: {buy_cents}c ({current_period})")
                        return buy_cents
                    # Fallback to cached buy_price
                    buy_price = tariff_schedule.get("buy_price")
                    if buy_price is not None:
                        return buy_price  # Already in cents

            # Fallback: Try tariff schedule with TOU calculation for any provider
            tariff_schedule = entry_data.get("tariff_schedule", {})
            if tariff_schedule:
                from ..__init__ import get_current_price_from_tariff_schedule

                # Real-time TOU calculation
                if tariff_schedule.get("tou_periods"):
                    buy_cents, _, _ = get_current_price_from_tariff_schedule(tariff_schedule)
                    return buy_cents

                # Try Amber format with PERIOD_HH_MM keys
                now = dt_util.now()  # HA tz, not container UTC
                period_key = f"PERIOD_{now.hour:02d}_{30 if now.minute >= 30 else 0:02d}"
                buy_prices = tariff_schedule.get("buy_prices", {})
                if period_key in buy_prices:
                    return buy_prices[period_key] * 100

            # Fallback: Try Sigenergy tariff (for Sigenergy users with Amber)
            sigenergy_tariff = entry_data.get("sigenergy_tariff", {})
            if sigenergy_tariff:
                buy_prices = sigenergy_tariff.get("buy_prices", [])
                if buy_prices:
                    # Find current time slot price
                    # Format: [{"timeRange": "10:00-10:30", "price": 25.0}, ...]
                    now = dt_util.now()  # HA tz, not container UTC
                    current_time = f"{now.hour:02d}:{30 if now.minute >= 30 else 0:02d}"
                    for slot in buy_prices:
                        time_range = slot.get("timeRange", "")
                        if time_range.startswith(current_time):
                            return slot.get("price", 30.0)  # Already in cents

            # Default fallback based on time of day
            hour = dt_util.now().hour  # HA tz, not container UTC
            if 7 <= hour < 9 or 17 <= hour < 21:
                return 45.0  # Peak
            elif 9 <= hour < 17:
                return 25.0  # Shoulder
            else:
                return 15.0  # Off-peak

        except Exception as e:
            _LOGGER.debug(f"Failed to get current price: {e}")
            if locals().get("electricity_provider") in ("epex", "amber", "flow_power"):
                return None
            return 25.0  # Default shoulder rate

    def _is_sigenergy_system(self) -> bool:
        """Check if this is a SigEnergy system (vs Tesla Powerwall)."""
        from ..const import CONF_SIGENERGY_STATION_ID
        return bool(self.config_entry.data.get(CONF_SIGENERGY_STATION_ID))

    async def _get_solar_surplus_config(self) -> dict:
        """Get the solar surplus config from storage.

        Returns:
            Config dict with min_battery_soc, household_buffer_kw, etc.
        """
        try:
            from ..const import DOMAIN
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})

            # Try to get from automation_store
            automation_store = entry_data.get("automation_store")
            if automation_store:
                stored_data = getattr(automation_store, '_data', {}) or {}
                config = stored_data.get("solar_surplus_config", {})
                if config:
                    return normalize_solar_surplus_config(config)

            # Return defaults
            return normalize_solar_surplus_config()
        except Exception as e:
            _LOGGER.debug(f"Failed to get solar surplus config: {e}")
            return normalize_solar_surplus_config()

    async def _get_home_power_settings(self) -> dict:
        """Get home power settings from storage.

        Returns:
            Config dict with phase_type, max_amps_per_phase, etc.
        """
        try:
            from ..const import DOMAIN
            entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})

            # Try to get from automation_store
            automation_store = entry_data.get("automation_store")
            if automation_store:
                stored_data = getattr(automation_store, '_data', {}) or {}
                config = stored_data.get("home_power_settings", {})
                if config:
                    return config

            # Return defaults
            return {
                "phase_type": "single",
                "max_charge_speed_enabled": False,
                "max_amps_per_phase": 32,
                "max_grid_import_amps": 0,
                "default_voltage": 240,
            }
        except Exception as e:
            _LOGGER.debug(f"Failed to get home power settings: {e}")
            return {
                "phase_type": "single",
                "max_amps_per_phase": 32,
                "max_grid_import_amps": 0,
                "default_voltage": 240,
            }

    async def _get_sigenergy_controller(self):
        """Get a SigEnergy controller instance."""
        from ..const import (
            CONF_SIGENERGY_MODBUS_HOST,
            CONF_SIGENERGY_MODBUS_PORT,
            CONF_SIGENERGY_MODBUS_SLAVE_ID,
            CONF_SIGENERGY_EXPORT_LIMIT_KW,
        )
        from ..inverters.sigenergy import SigenergyController

        modbus_host = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_HOST,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_HOST)
        )
        if not modbus_host:
            _LOGGER.warning("SigEnergy Modbus host not configured")
            return None

        modbus_port = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_PORT,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_PORT, 502)
        )
        modbus_slave_id = self.config_entry.options.get(
            CONF_SIGENERGY_MODBUS_SLAVE_ID,
            self.config_entry.data.get(CONF_SIGENERGY_MODBUS_SLAVE_ID, 247)
        )
        export_limit_kw = self.config_entry.data.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)

        return SigenergyController(
            host=modbus_host,
            port=modbus_port,
            slave_id=modbus_slave_id,
            max_export_limit_kw=export_limit_kw,
        )

    async def _get_current_backup_reserve(self) -> Optional[int]:
        """Get the current battery backup reserve percentage.

        Supports both Tesla Powerwall and SigEnergy systems.
        """
        # Check if SigEnergy system
        if self._is_sigenergy_system():
            return await self._get_sigenergy_backup_reserve()

        # Tesla Powerwall
        return await self._get_tesla_backup_reserve()

    async def _get_sigenergy_backup_reserve(self) -> Optional[int]:
        """Get backup reserve from SigEnergy via Modbus."""
        try:
            controller = await self._get_sigenergy_controller()
            if not controller:
                return None

            reserve = await controller.get_backup_reserve()
            await controller.disconnect()

            _LOGGER.debug(f"SigEnergy backup reserve: {reserve}%")
            return reserve

        except Exception as e:
            _LOGGER.error(f"Error getting SigEnergy backup reserve: {e}")
            return None

    async def _get_tesla_backup_reserve(self) -> Optional[int]:
        """Get backup reserve from Tesla Powerwall via Fleet API."""
        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                _LOGGER.debug("No Tesla site ID or token for backup reserve")
                return None

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            async with session.get(
                f"{api_base}/api/1/energy_sites/{site_id}/site_info",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    site_info = data.get("response", {})
                    reserve = site_info.get("backup_reserve_percent")
                    _LOGGER.debug(f"Tesla backup reserve: {reserve}%")
                    return reserve
                else:
                    _LOGGER.warning(f"Failed to get Tesla backup reserve: {response.status}")
                    return None

        except Exception as e:
            _LOGGER.error(f"Error getting Tesla backup reserve: {e}")
            return None

    async def _set_backup_reserve(self, percent: int) -> bool:
        """Set the battery backup reserve percentage.

        Supports both Tesla Powerwall and SigEnergy systems.
        """
        # Check if SigEnergy system
        if self._is_sigenergy_system():
            return await self._set_sigenergy_backup_reserve(percent)

        # Tesla Powerwall
        return await self._set_tesla_backup_reserve(percent)

    async def _set_sigenergy_backup_reserve(self, percent: int) -> bool:
        """Set backup reserve on SigEnergy via Modbus."""
        try:
            controller = await self._get_sigenergy_controller()
            if not controller:
                return False

            success = await controller.set_backup_reserve(percent)
            await controller.disconnect()

            if success:
                _LOGGER.info(f"✅ EV Charging: Set SigEnergy backup reserve to {percent}%")
            return success

        except Exception as e:
            _LOGGER.error(f"Error setting SigEnergy backup reserve: {e}")
            return False

    async def _set_tesla_backup_reserve(self, percent: int) -> bool:
        """Set backup reserve on Tesla Powerwall via Fleet API."""
        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                _LOGGER.warning("No Tesla site ID or token for setting backup reserve")
                return False

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            async with session.post(
                f"{api_base}/api/1/energy_sites/{site_id}/backup",
                headers=headers,
                json={"backup_reserve_percent": percent},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    _LOGGER.info(f"✅ EV Charging: Set Tesla backup reserve to {percent}%")
                    return True
                else:
                    text = await response.text()
                    _LOGGER.error(f"Failed to set Tesla backup reserve: {response.status} - {text}")
                    return False

        except Exception as e:
            _LOGGER.error(f"Error setting Tesla backup reserve: {e}")
            return False

    async def _get_current_export_rule(self) -> Optional[str]:
        """Get the current grid export rule.

        Returns:
            Export rule: "never", "pv_only", or "battery_ok"
        """
        # Only Tesla Powerwall supports export rule control
        if self._is_sigenergy_system():
            return None

        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                return None

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            async with session.get(
                f"{api_base}/api/1/energy_sites/{site_id}/site_info",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    site_info = data.get("response", {})
                    components = site_info.get("components", {})
                    # Map Tesla API values to our rules
                    disallow_export = components.get("disallow_charge_from_grid_with_solar_installed", False)
                    customer_preferred = components.get("customer_preferred_export_rule")
                    if customer_preferred:
                        return customer_preferred
                    return "never" if disallow_export else "pv_only"
                return None

        except Exception as e:
            _LOGGER.debug(f"Error getting export rule: {e}")
            return None

    async def _set_export_rule(self, rule: str) -> bool:
        """Set the grid export rule.

        Args:
            rule: "never", "pv_only", or "battery_ok"

        Returns:
            True if successful
        """
        # Only Tesla Powerwall supports export rule control
        if self._is_sigenergy_system():
            _LOGGER.debug("SigEnergy does not support export rule control")
            return False

        if rule not in ("never", "pv_only", "battery_ok"):
            _LOGGER.warning(f"Invalid export rule: {rule}")
            return False

        try:
            from ..const import (
                CONF_FLEET_API_BASE_URL,
                CONF_TESLA_ENERGY_SITE_ID,
                get_tesla_api_base_url,
            )
            from .. import get_tesla_api_token

            current_token, provider = get_tesla_api_token(self.hass, self.config_entry)
            site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)

            if not site_id or not current_token:
                _LOGGER.warning("No Tesla site ID or token for setting export rule")
                return False

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            headers = {
                "Authorization": f"Bearer {current_token}",
                "Content-Type": "application/json",
            }
            api_base = get_tesla_api_base_url(
                provider, self.config_entry.data.get(CONF_FLEET_API_BASE_URL)
            )

            # Map our rule names to Tesla API
            disallow_export = rule == "never"

            async with session.post(
                f"{api_base}/api/1/energy_sites/{site_id}/grid_import_export",
                headers=headers,
                json={
                    "disallow_charge_from_grid_with_solar_installed": disallow_export,
                    "customer_preferred_export_rule": rule,
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    _LOGGER.info(f"✅ EV Charging: Set grid export rule to '{rule}'")
                    return True
                else:
                    text = await response.text()
                    _LOGGER.error(f"Failed to set export rule: {response.status} - {text}")
                    return False

        except Exception as e:
            _LOGGER.error(f"Error setting export rule: {e}")
            return False

    async def _disable_curtailment_for_ev(self, state: AutoScheduleState) -> bool:
        """Disable curtailment to allow full solar production for EV charging.

        When solar surplus EV charging starts, we want to use all available solar
        rather than curtailing it. This sets export rule to 'pv_only' and marks
        that we've overridden the curtailment system.

        Args:
            state: The vehicle's auto-schedule state

        Returns:
            True if curtailment was disabled (or already disabled)
        """
        if state.curtailment_override_active:
            return True  # Already overridden

        # Get current export rule
        current_rule = await self._get_current_export_rule()
        if current_rule is None:
            _LOGGER.debug("Could not get current export rule, skipping curtailment override")
            return False

        # Only override if currently curtailed (export = never)
        if current_rule != "never":
            _LOGGER.debug(f"Export rule is '{current_rule}', no curtailment override needed")
            return True

        # Save original rule and set to pv_only to allow full solar production
        state.original_export_rule = current_rule
        if await self._set_export_rule("pv_only"):
            state.curtailment_override_active = True
            _LOGGER.info(
                f"☀️ EV Charging: Disabled curtailment for solar surplus charging "
                f"(export rule: never → pv_only)"
            )

            # Mark this as EV override so curtailment scheduler doesn't immediately revert it
            from ..const import DOMAIN
            entry_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(self.config_entry.entry_id, {})
            entry_data["ev_curtailment_override"] = True
            entry_data["cached_export_rule"] = "pv_only"

            return True
        return False

    async def _restore_curtailment(self, state: AutoScheduleState) -> None:
        """Restore curtailment after EV charging stops.

        Args:
            state: The vehicle's auto-schedule state
        """
        if not state.curtailment_override_active:
            return

        # Clear the EV override flag first
        from ..const import DOMAIN
        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        if entry_data:
            entry_data.pop("ev_curtailment_override", None)

        # Restore original export rule if we saved one
        if state.original_export_rule:
            if await self._set_export_rule(state.original_export_rule):
                _LOGGER.info(
                    f"☀️ EV Charging: Restored curtailment after charging stopped "
                    f"(export rule: pv_only → {state.original_export_rule})"
                )
                # Update cached rule
                if entry_data:
                    entry_data["cached_export_rule"] = state.original_export_rule
            else:
                _LOGGER.warning("Failed to restore export rule after EV charging")

        state.curtailment_override_active = False
        state.original_export_rule = None

    def _clear_start_failure(self, vehicle_id: str) -> None:
        """Clear any pending failed-start cooldown for one vehicle."""
        getattr(self, "_start_failure_state", {}).pop(vehicle_id, None)

    def _record_start_failure(self, vehicle_id: str) -> tuple[int, int]:
        """Record a failed start and return its count and bounded retry delay."""
        failures = getattr(self, "_start_failure_state", None)
        if failures is None:
            failures = {}
            self._start_failure_state = failures
        previous_count = failures.get(vehicle_id, (0, 0.0))[0]
        count = previous_count + 1
        delay = min(
            AUTO_SCHEDULE_START_RETRY_BASE_SECONDS
            * (2 ** min(previous_count, 5)),
            AUTO_SCHEDULE_START_RETRY_MAX_SECONDS,
        )
        failures[vehicle_id] = (count, time.monotonic() + delay)
        return count, delay

    async def _yield_to_ready_shared_solar(self, profile: str, live: dict) -> bool | None:
        """Try Solar before Stop; None leaves the existing controller untouched."""
        from .actions import _shared_smart_intent, _hold_smart_while_solar_pending
        from .shared_loadpoint import canonical_shared_loadpoint_id

        if not _matching_shared_mode_owner(self.hass, self.config_entry, profile, "smart_schedule"):
            return False
        price_executor = get_price_level_executor()
        if price_executor is None or price_executor.config_entry is not self.config_entry:
            return False
        state = self.get_state(profile)
        plan = self.get_execution_plan(profile, state)
        revision = state.settings_revision
        physical = canonical_shared_loadpoint_id(self.config_entry, profile)
        candidate = await _evaluate_solar_for_idle_smart(price_executor)
        if _matching_shared_mode_owner(self.hass, self.config_entry, profile, "solar_surplus"):
            return True
        if (not _matching_shared_mode_owner(self.hass, self.config_entry, profile, "smart_schedule")
                or state is not self.get_state(profile) or revision != state.settings_revision
                or self.get_execution_plan(profile, state) is not plan
                or _shared_smart_intent(self.hass, self.config_entry, physical,
                                       {"active_logical_vehicle_id": profile}) is not False):
            return None
        if candidate and _hold_smart_while_solar_pending(self.hass, self.config_entry, physical, live, candidate):
            state.last_decision_reason = "Holding the verified solar rate while the Solar Surplus plan is pending"
            return None
        return False

    async def _start_charging(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        source: str,
        force_max_rate: bool = False,
        *,
        grid_after_floor_pct: float | None = None,
        standalone_evac_soc_scope: tuple[tuple[str, ...], int] | None = None,
    ) -> bool:
        """Coalesce one full dynamic start transaction per physical vehicle."""
        failure = getattr(self, "_start_failure_state", {}).get(vehicle_id)
        if failure:
            _count, retry_at = failure
            retry_in = retry_at - time.monotonic()
            if retry_in > 0:
                _LOGGER.debug(
                    "Auto-schedule: Start retry for %s deferred for %.0fs",
                    vehicle_id,
                    retry_in,
                )
                return False

        resolved_vehicle_id = self._resolve_vehicle_vin(vehicle_id)
        physical_vehicle_id = _canonical_auto_schedule_vehicle_id(
            self.hass,
            self.config_entry,
            resolved_vehicle_id or vehicle_id,
            getattr(self, "_fleet_vins", ()),
            getattr(self, "_resolved_ble_prefixes", None),
        )
        starts_in_flight = getattr(self, "_start_in_flight", None)
        if starts_in_flight is None:
            starts_in_flight = set()
            self._start_in_flight = starts_in_flight
        if physical_vehicle_id in starts_in_flight:
            _LOGGER.debug(
                "Auto-schedule: Start already in flight for %s; deferring %s",
                physical_vehicle_id,
                vehicle_id,
            )
            return False

        starts_in_flight.add(physical_vehicle_id)
        try:
            return await self._start_charging_transaction(
                vehicle_id,
                settings,
                state,
                source,
                force_max_rate=force_max_rate,
                grid_after_floor_pct=grid_after_floor_pct,
                standalone_evac_soc_scope=standalone_evac_soc_scope,
            )
        finally:
            starts_in_flight.discard(physical_vehicle_id)

    async def _start_charging_transaction(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        source: str,
        force_max_rate: bool = False,
        *,
        grid_after_floor_pct: float | None = None,
        standalone_evac_soc_scope: tuple[tuple[str, ...], int] | None = None,
    ) -> bool:
        """Start dynamic charging after per-vehicle admission succeeds."""
        from .actions import _action_start_ev_charging_dynamic, _optimizer_ev_slot

        execution_plan = self.get_execution_plan(vehicle_id, state)
        failure = getattr(self, "_start_failure_state", {}).get(vehicle_id)
        if failure:
            _count, retry_at = failure
            retry_in = retry_at - time.monotonic()
            if retry_in > 0:
                _LOGGER.debug(
                    "Auto-schedule: Start retry for %s deferred for %.0fs",
                    vehicle_id,
                    retry_in,
                )
                return False

        opts = {**self.config_entry.data, **self.config_entry.options}
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        if charger_type is None:
            return False
        # Resolve an anonymous Tesla loadpoint before any curtailment override,
        # dynamic-session state, or ownership claim can be created.  A default
        # start with multiple (or no) plugged-in Teslas is fail-closed.
        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        if charger_type == "tesla" and vehicle_vin is None:
            vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                self.hass,
                self.config_entry,
                None,
            )
            if vehicle_vin is None:
                _LOGGER.info(
                    "Auto-schedule: Start blocked for %s because Tesla default "
                    "loadpoint is not uniquely resolved",
                    vehicle_id,
                )
                return False

        active_charger = None
        if charger_type == "tesla" and re.fullmatch(
            r"[A-HJ-NPR-Z0-9]{17}", str(vehicle_vin or "").upper()
        ):
            active_charger = await self._resolve_effective_charger_capability(
                vehicle_vin,
                settings,
            )
        effective_max_amps = (
            active_charger["max_charge_amps"]
            if active_charger is not None
            else settings.max_charge_amps
        )
        effective_voltage = (
            active_charger["voltage"]
            if active_charger is not None
            else settings.voltage
        )
        effective_phases = (
            active_charger["phases"]
            if active_charger is not None
            else settings.phases
        )
        if (
            active_charger is not None
            and effective_max_amps < settings.max_charge_amps
        ):
            _LOGGER.warning(
                "Auto-schedule: %s is configured for %dA but its active "
                "charger currently reports a %dA limit (%s); preserving the "
                "live limit for planning and commands",
                vehicle_id,
                settings.max_charge_amps,
                effective_max_amps,
                active_charger["max_charge_amps_source"],
            )

        # Determine mode based on source
        control_battery_target = _should_control_battery_target(
            source,
            force_max_rate,
        )
        battery_params = _get_optimizer_battery_params(
            self.hass,
            self.config_entry,
            include_target=control_battery_target,
        )
        target_battery_charge_kw = battery_params.get("target_battery_charge_kw", 0)

        if source == "solar_surplus":
            dynamic_mode = "solar_surplus"
            from .shared_loadpoint import canonical_shared_loadpoint_id

            site = self.hass.data.get("power_sync", {}).get(self.config_entry.entry_id, {})
            # The shared Sigenergy load trial finds PV without opening export.
            # Preserve the legacy export-rule override on other sites.
            if not (site.get("sigenergy_coordinator") is not None
                    and canonical_shared_loadpoint_id(self.config_entry, vehicle_id) is not None):
                await self._disable_curtailment_for_ev(state)
            solar_surplus_policy = await self.planner._get_solar_surplus_config()
        else:
            dynamic_mode = "battery_target"
            solar_surplus_policy = {}

        params = {
            "vehicle_id": vehicle_id,
            "vehicle_vin": vehicle_vin,
            "vehicle_name": settings.display_name,
            "dynamic_mode": dynamic_mode,
            "owner_mode": "smart_schedule_solar_surplus" if source == "solar_surplus" else "smart_schedule",
            "allow_ownership_takeover": True,
            "_smart_handover_plan_id": id(execution_plan) if execution_plan else None,
            "_smart_handover_source": source,
            "_optimizer_smart_start": execution_plan is not state.current_plan and source != "grid_free",
            "_smart_max_grid_price_cents": settings.get_effective_max_grid_price(
                _plan_policy_weekday(execution_plan, dt_util.now().weekday())
            ),
            "preserve_home_battery": settings.get_effective_preserve_home_battery(dt_util.now().weekday()),
            "min_charge_amps": settings.min_charge_amps,
            "configured_max_charge_amps": settings.max_charge_amps,
            "max_charge_amps": effective_max_amps,
            "max_charge_amps_source": (
                active_charger["max_charge_amps_source"]
                if active_charger is not None
                else "configured_charger"
            ),
            "voltage": effective_voltage,
            "phases": effective_phases,
            "allow_stale_entity_max_override": bool(
                active_charger
                and active_charger.get("allow_stale_entity_max_override")
            ),
            "prefer_vin_scoped_current_control": bool(
                active_charger
                and active_charger.get("prefer_vin_scoped_current_control")
            ),
            "charger_type": charger_type,
            "require_physical_start_confirmation": charger_type == "tesla",
            "min_battery_soc": 0,
            "pause_below_soc": settings.get_effective_consume_battery_level(dt_util.now().weekday()),
            "stop_at_battery_floor": settings.get_effective_stop_at_battery_floor(dt_util.now().weekday()),
            "charger_switch_entity": settings.charger_switch_entity,
            "charger_amps_entity": settings.charger_amps_entity,
            "charger_status_entity": settings.charger_status_entity,
            "ocpp_charger_id": settings.ocpp_charger_id,
            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
            "no_grid_import": source == "home_battery" or (
                grid_after_floor_pct is None and settings.get_effective_limit_grid_import(dt_util.now().weekday())
            ),
            "_smart_grid_after_floor_pct": grid_after_floor_pct,
            "_smart_grid_after_floor_at": time.monotonic(),
            **battery_params,
            "target_battery_charge_kw": target_battery_charge_kw,
            "max_export_price_cents": get_solar_surplus_max_export_price_cents(
                solar_surplus_policy
            ),
            "solar_export_price_deadline_override": bool(
                source == "solar_surplus" and force_max_rate
            ),
        }
        if charger_type == "generic" and settings.charger_type == "sigenergy":
            params["vehicle_id"] = "generic_ev"
        params = _with_configured_charger_entities(self.hass, params, opts, charger_type)
        if charger_type != "tesla":
            configured_vehicle_id = None if settings.vehicle_id == "_default" else settings.vehicle_id
            loadpoint_id = _resolve_dynamic_loadpoint_id(
                charger_type,
                vehicle_vin,
                params,
                configured_vehicle_id,
                config_entry=self.config_entry,
            )
            params["vehicle_id"] = loadpoint_id
            params["vehicle_vin"] = loadpoint_id
            from .shared_loadpoint import resolve_shared_loadpoint_command

            resolved_shared_params = resolve_shared_loadpoint_command(
                self.hass,
                self.config_entry,
                vehicle_id,
                params,
            )
            if not resolved_shared_params:
                _LOGGER.info(
                    "Auto-schedule: Start blocked for %s because no selected "
                    "shared logical EV profile is active",
                    vehicle_id,
                )
                return False
            params = resolved_shared_params
        if force_max_rate:
            params.update({
                "start_amps": effective_max_amps,
                # A deadline requests the fastest safe rate; it cannot bypass
                # initial site headroom or subsequent shared-load adjustment.
                "target_battery_charge_kw": 0,
                "reserve_battery_charge": False,
            })

        if self.get_execution_plan(vehicle_id, state) is not execution_plan:
            return False
        plan_priority = getattr(execution_plan, "priority", None)
        if (execution_plan is not None and source.startswith("grid_") and source != "grid_free"
                and params.get("charger_type") in ("generic", "sigenergy")
                and (charger_type == "generic" or str(opts.get("sigenergy_charger_type") or "evac").lower() == "evac")
                and grid_after_floor_pct is None
                and getattr(plan_priority, "value", plan_priority) == ChargingPriority.TIME_CRITICAL.value):
            # A paid deadline window is authority for this Start only. Keep
            # the same plan, window and effective rules across adapter awaits.
            # A standalone residual is marked explicitly; the adopted plan
            # deliberately exposes only its executable source and rate.
            def window_current(window):
                try:
                    start, end, now = _schedule_window_for_comparison(window.start_time, window.end_time)
                    return start <= now < end
                except (TypeError, ValueError):
                    return False

            adopted_start = params["_optimizer_smart_start"]
            window = next((w for w in execution_plan.windows if w.source == source
                           and (adopted_start or (w.solar_top_up and w.reason == "target_deadline"))
                           and window_current(w)), None)
            if window is not None:
                revision = state.settings_revision
                from .shared_loadpoint import binding_for_entry

                binding = binding_for_entry(self.config_entry)
                selector = self.hass.states.get(binding.connected_vehicle_entity) if binding else None
                selection = getattr(selector, "last_changed", None)
                physical = params["vehicle_id"]
                original_slot = (_optimizer_ev_slot(self.hass, self.config_entry, physical, params)
                                 if adopted_start else None)

                def deadline_start_ready():
                    now = dt_util.now()
                    live_settings = self.get_settings(vehicle_id)
                    if binding is not None:
                        current_selector = self.hass.states.get(binding.connected_vehicle_entity)
                        if selection is None or getattr(current_selector, "last_changed", None) != selection:
                            return False
                    if adopted_start:
                        slot = _optimizer_ev_slot(self.hass, self.config_entry, physical, params)
                        if (slot is None or original_slot is None or slot[0] is not original_slot[0]
                                or slot[1:] != original_slot[1:]):
                            return False
                    return (self.get_state(vehicle_id) is state
                            and state.settings_revision == revision and live_settings.enabled
                            and self.get_execution_plan(vehicle_id, state) is execution_plan
                            and window_current(window)
                            and live_settings.get_effective_priority(_plan_policy_weekday(
                                execution_plan, now.weekday(),
                            )) == ChargingPriority.TIME_CRITICAL
                            and not live_settings.get_effective_limit_grid_import(now.weekday())
                            and not self.planner._is_grid_charging_blocked_at(now))

                if not deadline_start_ready():
                    return False
                params["_scheduled_start_ready"] = deadline_start_ready
        if standalone_evac_soc_scope is not None:
            params["_standalone_evac_soc_scope"] = standalone_evac_soc_scope
        try:
            from asyncio import current_task
            from .ev_start_refusals import is_pre_dispatch_start_refusal, start_refusal_scope

            refusals: list[str] = []
            token = start_refusal_scope.set((current_task(), refusals))
            try:
                success = await _action_start_ev_charging_dynamic(
                    self.hass, self.config_entry, params, context=None
                )
            finally:
                start_refusal_scope.reset(token)

            if success:
                self._clear_start_failure(vehicle_id)
                state.charging_generation += 1
                state.is_charging = True
                state.started_at = datetime.now()
                _bind_shared_executor_runtime(self, state, vehicle_id, "smart_schedule")
                stop_key = vehicle_vin or vehicle_id
                self._last_external_smart_schedule_stops.pop(stop_key, None)
                _LOGGER.info(f"Auto-schedule: Started {dynamic_mode} charging for {vehicle_id}")
                # Note: Notifications are sent by _action_start_ev_charging_dynamic
                return True
            else:
                if params.get("shared_loadpoint_binding"):
                    from .actions import _shared_handover_waiting
                    if _shared_handover_waiting(
                        self.hass, self.config_entry, params.get("vehicle_id"),
                        params.get("active_logical_vehicle_id"), params.get("owner_mode"),
                    ):
                        self._clear_start_failure(vehicle_id)
                        _LOGGER.debug("Auto-schedule: waiting for shared charger stop for %s", vehicle_id)
                        return False
                if charger_type == "tesla":
                    state.current_plan = None
                    state.current_window = None
                refusal = refusals[-1] if refusals else None
                if (success is False and charger_type in {"generic", "sigenergy"}
                        and is_pre_dispatch_start_refusal(refusal)):
                    _LOGGER.debug("Auto-schedule: start for %s deferred: %s", vehicle_id, refusal)
                    return False
                count, delay = self._record_start_failure(vehicle_id)
                _LOGGER.warning(
                    "Auto-schedule: Failed to start charging for %s "
                    "(attempt %d; retry in %ds)",
                    vehicle_id,
                    count,
                    delay,
                )
                return False
        except Exception as e:
            count, delay = self._record_start_failure(vehicle_id)
            _LOGGER.error(
                "Auto-schedule: Error starting charging for %s "
                "(attempt %d; retry in %ds): %s",
                vehicle_id,
                count,
                delay,
                e,
            )
            return False

    def _external_smart_schedule_stop_recent(
        self,
        vehicle_id: str,
        reason: str,
    ) -> bool:
        """Return whether the same external Smart Schedule stop was just sent."""
        last_stop = self._last_external_smart_schedule_stops.get(vehicle_id)
        if not last_stop:
            return False
        last_reason, last_time = last_stop
        if last_reason != reason:
            return False
        return (
            time.monotonic() - last_time
        ) < EXTERNAL_SMART_SCHEDULE_STOP_SUPPRESS_SECONDS

    async def _stop_external_charging_if_needed(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        reason: str,
    ) -> bool:
        """Stop verified untracked charging while Smart Schedule wants to wait."""
        from ..const import DOMAIN
        from .ev_ownership import owner_family

        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        if vehicle_vin is None:
            opts = {
                **getattr(self.config_entry, "data", {}),
                **getattr(self.config_entry, "options", {}),
            }
            if _effective_auto_schedule_charger_type(settings, opts) != "tesla":
                return False
            vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                self.hass,
                self.config_entry,
                None,
            )
            if vehicle_vin is None:
                _LOGGER.debug(
                    "Auto-schedule external stop skipped: no unique Tesla loadpoint"
                )
                return False
        loadpoint_id = vehicle_vin or vehicle_id
        active_mode = _get_active_dynamic_ev_mode(
            self.hass,
            self.config_entry,
            loadpoint_id,
        )
        if active_mode and owner_family(active_mode) != owner_family("smart_schedule"):
            _LOGGER.info(
                "Auto-schedule leaving %s charging state alone: %s owns the loadpoint",
                loadpoint_id,
                active_mode,
            )
            return False

        if self._external_smart_schedule_stop_recent(loadpoint_id, reason):
            _LOGGER.debug(
                "Auto-schedule external stop suppressed for %s: %s",
                loadpoint_id,
                reason,
            )
            return False

        if not await is_ev_actively_charging(
            self.hass,
            self.config_entry,
            vehicle_vin=vehicle_vin,
        ):
            return False

        if _claim_external_charging_ownership(
            self.hass,
            self.config_entry,
            loadpoint_id,
            reason="Tesla charging started outside PowerSync Smart Schedule",
        ):
            _LOGGER.info(
                "Auto-schedule leaving externally-started charging alone for %s",
                loadpoint_id,
            )
            return False

        _LOGGER.info(
            "Auto-schedule detected %s charging while waiting — sending stop: %s",
            loadpoint_id,
            reason,
        )
        stopped = await _stop_coordinated_charging(
            self.hass,
            DOMAIN,
            self.config_entry,
            expected_owner_mode="smart_schedule",
            reason=reason,
            vehicle_vin=loadpoint_id,
            command="stop_smart_schedule_external",
            stop_untracked=True,
            log_prefix="Auto-schedule",
        )
        if stopped:
            state.is_charging = False
            state.started_at = None
            state.current_window = None
            await self._restore_curtailment(state)
            _LOGGER.info(
                "Auto-schedule: Stopped untracked charging for %s",
                vehicle_id,
            )
            self._last_external_smart_schedule_stops[loadpoint_id] = (
                reason,
                time.monotonic(),
            )
        return stopped

    async def _stop_charging(
        self,
        vehicle_id: str,
        settings: AutoScheduleSettings,
        state: AutoScheduleState,
        *,
        reason: Optional[str] = None,
    ) -> bool:
        """Stop charging for the vehicle and report the decision reason."""
        from ..const import DOMAIN

        opts = {**self.config_entry.data, **self.config_entry.options}
        charger_type = _effective_auto_schedule_charger_type(settings, opts)
        if charger_type is None:
            return False
        vehicle_vin = (
            self._resolve_vehicle_vin(vehicle_id)
            if vehicle_id != "_default"
            else None
        )
        if vehicle_vin is None and charger_type == "tesla":
            vehicle_vin = await _resolve_unspecified_tesla_start_vin(
                self.hass,
                self.config_entry,
                None,
            )
            if vehicle_vin is None:
                _LOGGER.info(
                    "Auto-schedule: Stop skipped for %s because Tesla default "
                    "loadpoint is not uniquely resolved",
                    vehicle_id,
                )
                return False

        loadpoint_id = vehicle_vin or vehicle_id
        stop_generation = state.charging_generation
        stop_state = self._state.get(vehicle_id)
        try:
            stopped = await _stop_coordinated_charging(
                self.hass,
                DOMAIN,
                self.config_entry,
                expected_owner_mode="smart_schedule",
                reason=reason or "Auto-schedule window ended",
                vehicle_vin=loadpoint_id,
                command="stop_smart_schedule",
                stop_untracked=False,
                log_prefix="Auto-schedule",
            )
            if (state.charging_generation != stop_generation
                    or (stop_state is not None and self._state.get(vehicle_id) is not stop_state)):
                return False
            if not stopped:
                return False
            state.is_charging = False
            state.started_at = None
            state.current_window = None
            _LOGGER.info(f"Auto-schedule: Stopped charging for {vehicle_id}")
            await self._restore_curtailment(state)
            return True
        except Exception as e:
            _LOGGER.error(f"Auto-schedule: Error stopping charging for {vehicle_id}: {e}")
            return False



# Global auto-schedule executor instance
_auto_schedule_executor: Optional[AutoScheduleExecutor] = None


def get_auto_schedule_executor() -> Optional[AutoScheduleExecutor]:
    """Get the global auto-schedule executor instance."""
    return _auto_schedule_executor


def set_auto_schedule_executor(executor: AutoScheduleExecutor) -> None:
    """Set the global auto-schedule executor instance."""
    global _auto_schedule_executor
    _auto_schedule_executor = executor


# ============================================================================
# PRICE-LEVEL CHARGING EXECUTOR
# ============================================================================

@dataclass
class PriceLevelChargingState:
    """State for price-level charging."""
    is_charging: bool = False
    last_decision: str = "idle"
    last_decision_reason: str = ""
    charging_mode: str = ""  # "recovery" or "opportunity"
    # Circuit breaker for charger start failures
    consecutive_start_failures: int = 0
    start_cooldown_until: float = 0.0
    start_retry_reason: str = ""
    consecutive_stop_failures: int = 0
    stop_cooldown_until: float = 0.0
    # Track whether PowerSync has paused the charger
    managed_by_powersync: bool = False
    pending_shared_stop: Any = None
    charging_generation: int = 0


def _get_active_dynamic_ev_mode(hass: "HomeAssistant", config_entry: "ConfigEntry", vehicle_id: str) -> Optional[str]:
    """Return the active dynamic EV mode that currently owns a vehicle, if any."""
    try:
        from .ev_ownership import get_active_ev_owner_mode
        owner_mode = get_active_ev_owner_mode(hass, config_entry, vehicle_id)
        if owner_mode:
            return owner_mode
    except Exception:
        pass

    try:
        from .actions import DEFAULT_VEHICLE_ID, _dynamic_ev_state
    except Exception:
        return None

    entry_vehicles = _dynamic_ev_state.get(config_entry.entry_id, {})
    candidate_ids = [vehicle_id]
    if vehicle_id != DEFAULT_VEHICLE_ID:
        candidate_ids.append(DEFAULT_VEHICLE_ID)
    else:
        candidate_ids.extend(vid for vid in entry_vehicles if vid != DEFAULT_VEHICLE_ID)

    for candidate_id in candidate_ids:
        state = entry_vehicles.get(candidate_id)
        if not state or not state.get("active"):
            continue
        params = state.get("params") or {}
        return str(params.get("owner_mode") or params.get("dynamic_mode") or "dynamic")

    return None


def _claim_external_charging_ownership(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    *,
    reason: str,
) -> bool:
    """Latch unowned physical charging before an automated mode can act."""
    from .ev_ownership import ensure_external_ev_ownership

    return ensure_external_ev_ownership(
        hass,
        config_entry,
        vehicle_id,
        reason=reason,
    )


def _dynamic_ev_owner_suspended_control(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str,
) -> bool:
    """Return whether the dynamic owner has suspended its own rate control.

    Solar Surplus adopts an externally started charge by setting
    ``external_manual_override`` and returning before every downstream guard,
    so from that point the session commands nothing. The ownership lease still
    names it as the owner, which would otherwise mask the modes that are still
    willing to act on the loadpoint.
    """
    try:
        from .actions import DEFAULT_VEHICLE_ID, _dynamic_ev_state

        entry_vehicles = _dynamic_ev_state.get(
            getattr(config_entry, "entry_id", None), {}
        )
        candidate_ids = [vehicle_id]
        if vehicle_id != DEFAULT_VEHICLE_ID:
            candidate_ids.append(DEFAULT_VEHICLE_ID)
        else:
            candidate_ids.extend(
                vid for vid in entry_vehicles if vid != DEFAULT_VEHICLE_ID
            )

        for candidate_id in candidate_ids:
            state = entry_vehicles.get(candidate_id)
            if not state or not state.get("active"):
                continue
            return bool(state.get("external_manual_override"))
    except Exception as err:
        _LOGGER.debug("Dynamic EV control-suspension check failed: %s", err)

    return False


def _paired_ble_aliases_for_fleet_vins(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicles: list[dict[str, Any]],
) -> set[str]:
    """Return every BLE discovery alias paired to a discovered Fleet VIN.

    The shared identity resolver keeps price-level duplicate suppression
    aligned with command routing, including partial mappings.
    """
    fleet_vins = [
        str(vehicle.get("vin") or "").strip()
        for vehicle in vehicles
        if str(vehicle.get("vin") or "").strip()
        and not str(vehicle.get("vin") or "").strip().startswith("ble_")
    ]
    if not fleet_vins:
        return set()
    opts = {**config_entry.data, **config_entry.options}
    resolved_prefixes = _configured_ble_prefixes(
        config_entry,
        None,
        hass=hass,
    )
    return {
        f"ble_{prefix}"
        for fleet_vin in fleet_vins
        if (
            prefix := vehicle_ble_prefix(
                opts,
                fleet_vin,
                fleet_vins,
                resolved_prefixes,
            )
        )
    }


def _can_stop_owned_loadpoint(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str,
    *,
    expected_owner_mode: str,
    command: str = "stop",
) -> bool:
    """Return whether a direct charger path may stop a loadpoint."""
    return _can_stop_loadpoint_for_mode(
        hass,
        config_entry,
        vehicle_id,
        expected_owner_mode=expected_owner_mode,
        command=command,
    )


def _can_stop_loadpoint_for_mode(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: Optional[str],
    *,
    expected_owner_mode: str,
    command: str = "stop",
    allow_unowned: bool = False,
    allow_no_owner: bool = False,
) -> bool:
    """Return whether a mode may send a physical stop command."""
    try:
        from .ev_ownership import (
            ev_boost_dispatch_in_flight,
            owner_family,
            record_ev_command,
        )

        active_mode = _get_active_dynamic_ev_mode(hass, config_entry, vehicle_id or "_default")
        boost_starting = allow_unowned and ev_boost_dispatch_in_flight(hass, config_entry, vehicle_id)
        if boost_starting:
            active_mode = "boost"
        if active_mode and owner_family(active_mode) == owner_family(expected_owner_mode):
            return True
        if (
            active_mode
            and not boost_starting
            and _dynamic_ev_owner_suspended_control(
                hass, config_entry, vehicle_id or "_default"
            )
        ):
            # The owner suspended its own rate control, so it is not governing
            # this loadpoint and must not block another mode's stop.
            _LOGGER.info(
                "EV ownership for %s ignored: %s holds it but suspended its own "
                "rate control",
                vehicle_id,
                active_mode,
            )
            active_mode = None
        if not active_mode and (allow_unowned or allow_no_owner):
            return True

        reason = (
            f"{active_mode} owns this loadpoint"
            if active_mode else
            "loadpoint is not owned by this mode"
        )
        try:
            observer = hass.data.get('power_sync', {}).get(config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                from .actions import _current_decision_trace
                observer.emit('ev', {'event': 'ownership_stop_blocked',
                    'trace_id': _current_decision_trace(), 'profile': vehicle_id,
                    'owner_mode': active_mode, 'requested_mode': expected_owner_mode,
                    'reason': 'owner_conflict' if active_mode else 'owner_missing'})
        except Exception:
            pass
        record_ev_command(
            hass,
            config_entry,
            vehicle_id,
            command=command,
            success=False,
            reason=reason,
            record_type="ownership_blocked",
        )
        _LOGGER.info(
            "EV stop blocked for %s: expected %s, found %s",
            vehicle_id,
            expected_owner_mode,
            active_mode or "unowned",
        )
        return False
    except Exception as err:
        _LOGGER.debug("EV ownership stop guard failed for %s: %s", vehicle_id, err)
        return False


def _configured_charger_type(opts: Mapping[str, Any]) -> str:
    """Return the configured charger backend used by dynamic EV actions."""
    from ..const import (
        CONF_GENERIC_CHARGER_ENABLED,
        CONF_OCPP_ENABLED,
        CONF_SIGENERGY_CHARGER_ENABLED,
        CONF_ZAPTEC_STANDALONE_ENABLED,
        CONF_ZAPTEC_USERNAME,
    )

    if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
        return "zaptec"
    if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
        return "sigenergy"
    if opts.get(CONF_GENERIC_CHARGER_ENABLED):
        return "generic"
    if opts.get(CONF_OCPP_ENABLED):
        return "ocpp"
    return "tesla"


def _selected_shared_coordinated_vehicle(
    hass: Any, config_entry: Any,
) -> tuple[bool, Optional[str]]:
    """Resolve the live logical identity before a coordinated physical command.

    A configured binding with no known selection must fail closed; the legacy
    ``None``/physical pseudo-ID fallback must never borrow another EV's config.
    """
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    if binding_for_entry(config_entry) is None:
        return False, None
    return True, resolve_active_shared_profile(hass, config_entry)


def _restore_active_smart_preserve(hass: Any, config_entry: Any, state: dict) -> bool:
    """Keep an eligible Smart hold when another EV mode relinquishes its hold."""
    smart = get_auto_schedule_executor()
    if not smart or smart.config_entry.entry_id != config_entry.entry_id:
        return False
    active = smart._active_charging_preserve_vehicles
    shared, selected = _selected_shared_coordinated_vehicle(hass, config_entry)
    if not active or (shared and (not selected or selected not in active)):
        return False
    reason = (smart._active_charging_preserve_reasons.get(selected)
              if shared else smart._smart_schedule_active_preserve_reason())
    was_active = bool(state.get("active"))
    state.update({
        "active": True,
        "mode": "no_discharge_charge_allowed",
        "source": "smart_schedule",
        "reason": reason or "Smart Schedule charging",
    })
    if shared:
        state["active_profile_id"] = selected
    else:
        state.pop("active_profile_id", None)
    from ..const import DOMAIN

    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    _notify_ev_preserve_transition(entry_data, was_active)
    return True


def _running_policy_gap_scope(hass, entry, vehicle_id, family, *, allow_zero_rate=False):
    """Read the exact existing runtime and lease; never create a session."""
    from . import actions
    from .ev_ownership import owner_family
    from .shared_loadpoint import canonical_shared_loadpoint_id

    shared, selected = _selected_shared_coordinated_vehicle(hass, entry)
    if shared:
        if not selected or vehicle_id not in (None, selected):
            return None, None
        physical = canonical_shared_loadpoint_id(entry, selected)
    else:
        charger = _configured_charger_type({**entry.data, **entry.options})
        physical = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}.get(charger)
        if physical is None or vehicle_id not in (None, physical):
            return None, None
    runtime = getattr(actions, "_dynamic_ev_state", {}).get(entry.entry_id, {}).get(physical)
    params = (runtime or {}).get("params") or {}
    if runtime is None or owner_family(params.get("owner_mode")) != family:
        return None, None
    if physical == "sigenergy_charger" and params.get("sigenergy_charger_type") != "evac":
        return None, None
    resolver = getattr(actions, "_running_ev_gap_scope", None)
    if resolver is None:
        return runtime, None
    return runtime, resolver(hass, entry, physical, params, runtime, allow_zero_rate=allow_zero_rate)


class _RunningAvailabilityCheck:
    """Execution-only evidence; never a plug or location result for planning."""

    def __init__(self, hass, entry, vehicle_id, family):
        self.hass, self.entry, self.vehicle_id, self.family = hass, entry, vehicle_id, family
        self.runtime, self.scope = _running_policy_gap_scope(hass, entry, vehicle_id, family)
        self.reason: str | None = None

    def still_running(self):
        runtime, scope = _running_policy_gap_scope(self.hass, self.entry, self.vehicle_id, self.family)
        return self.scope is not None and runtime is self.runtime and scope == self.scope

    def permits(self, *, location=None, plug_unreadable=False):
        if (not plug_unreadable and location != "unavailable") or self.runtime is None or not self.still_running():
            return False
        from .actions import _running_charger_confirms_availability

        params = self.runtime["params"]
        if not _running_charger_confirms_availability(
            self.hass, self.entry, params.get("vehicle_id"), params, self.runtime,
            plug_unreadable=plug_unreadable,
        ):
            return False
        missing = "Plug reading unavailable" if plug_unreadable else "Location unavailable"
        self.reason = f"{missing}; continuing the verified running charge"
        return True


async def _coordinated_live_decision(executor, price, vehicle_id, family):
    """Apply the usual policy before allowing continuation, not a new Start."""
    hass, entry = getattr(executor, "hass", None), getattr(executor, "config_entry", None)
    check = _RunningAvailabilityCheck(hass, entry, vehicle_id, family) if hass is not None and entry is not None else None
    if family == "price_level" and check is not None:
        # A retained zero-rate session may update its rule too, but it must
        # not inherit the running-session availability exception below.
        runtime, scope = (check.runtime, check.scope) if check.scope is not None else _running_policy_gap_scope(
            hass, entry, vehicle_id, family, allow_zero_rate=True,
        )
        if runtime is not None and scope is not None:
            # A rule update is not command authority. Rate callbacks still
            # fence old decisions and the optimizer must adopt changed requests.
            current = runtime["params"]
            limit_grid = bool(executor._get_settings().get("no_grid_import", False))
            if bool(current.get("no_grid_import", False)) != limit_grid:
                runtime["params"] = {**current, "no_grid_import": limit_grid}
    if check is None or check.scope is None or check.runtime is None:
        return await executor.get_charging_decision(price), None
    decision = await executor.get_charging_decision(price, _availability=check)
    if check.reason is None:
        return decision, None
    if not check.still_running():
        return None, None  # The awaited result belongs to a replaced session.
    allowed, _reason, mode = decision
    if not allowed:
        return decision, None
    if mode != check.runtime["params"].get("owner_mode"):
        return (False, "Availability unavailable for changing charging mode", ""), None
    return (False, check.reason, ""), check.reason


def _policy_data_gap(runtime, key, scope, policy, *, missing, valid, label):
    if runtime is None:
        return None
    minutes = continuation_minutes(
        runtime.setdefault("_live_data_gaps", {}), key,
        scope=(*scope, policy) if scope and (valid or missing) else None, missing=missing,
    )
    gaps = runtime.setdefault("_policy_input_gaps", {})
    if missing:
        gaps[key] = f"{label}; continuing for up to {minutes} min while it returns" if minutes else label
    else:
        gaps.pop(key, None)
    return gaps[key] if minutes is not None else None


def _shared_paid_smart_price_gap(runtime, scope, now, *, missing, valid):
    """Remember an approved session, not the identity of its replaceable plan."""
    key = 'smart_price'
    flags = runtime.setdefault('_policy_input_gaps', {})
    if valid:
        runtime['_smart_paid_price_gap'] = (scope, now, None)
        flags.pop(key, None)
        return None
    if not missing:
        runtime.pop('_smart_paid_price_gap', None)
        flags.pop(key, None)
        return None
    label = 'Current retail price unavailable'
    flags[key] = label
    previous = runtime.get('_smart_paid_price_gap')
    if previous is None or previous[0] != scope:
        return None
    _, confirmed_at, began = previous
    if began is None:
        began = now
        runtime['_smart_paid_price_gap'] = (scope, confirmed_at, began)
    # Cover a delayed interval handoff, not a prolonged loss of paid pricing.
    if not (0 <= began - confirmed_at <= 90 and 0 <= now - began < 90):
        return None
    flags[key] = label + '; keeping the verified charge briefly while it returns'
    return flags[key]


async def _hold_coordinated_import_gap(executor, vehicle_id, family, decision):
    """Check an already-running lease, without turning a policy refusal into a start."""
    runtime, scope = _running_policy_gap_scope(executor.hass, executor.config_entry, vehicle_id, family)
    if runtime is None:
        return None
    allowed, reason, mode = decision
    settings = executor._get_settings()
    owner_mode = runtime["params"].get("owner_mode")
    if family == "scheduled":
        start, end = settings.get("start_time", "00:00"), settings.get("end_time", "06:00")
        policy = (start, end, settings.get("max_price_cents", 30))
        missing = not allowed and reason == f"Scheduled: {start}-{end}, current retail price unavailable"
        valid = allowed and mode == "scheduled"
    else:
        policy = tuple(settings.get(key, default) for key, default in (
            ("recovery_soc", 40), ("recovery_price_cents", 30), ("opportunity_price_cents", 10),
            ("home_battery_minimum", 20),
        )) + (executor._optimize_price_level_timing(),)
        missing = not allowed and reason == "No price data available"
        valid = allowed and mode == owner_mode
        if missing and scope is not None and owner_mode == "price_level_recovery":
            # A known transition out of recovery cannot retain the old cap.
            soc = await executor._get_ev_soc()
            current_runtime, current_scope = _running_policy_gap_scope(executor.hass, executor.config_entry, vehicle_id, family)
            if current_runtime is not runtime or current_scope != scope:
                return None
            if soc is not None and soc >= policy[0]:
                scope = None
    return _policy_data_gap(runtime, family, scope, policy, missing=missing, valid=valid, label=reason)


def _matching_shared_mode_owner(hass: Any, config_entry: Any, profile: str, family: str) -> bool:
    """Find only the selected profile's existing PowerSync mode ownership.

    Conflicting runtime and lease records fail closed. This is evidence of
    ownership, not a policy decision or evidence of physical charging.
    """
    from .shared_loadpoint import canonical_shared_loadpoint_id
    from .ev_ownership import get_ev_ownerships, owner_family
    from .actions import _dynamic_ev_state

    shared, selected = _selected_shared_coordinated_vehicle(hass, config_entry)
    if not shared or not selected or selected != profile:
        return False
    physical = canonical_shared_loadpoint_id(config_entry, selected)
    if physical not in {"generic_ev", "sigenergy_charger"}:
        return False
    lease = get_ev_ownerships(hass, config_entry).get(physical)
    runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical)
    found = False
    if lease:
        if (lease.get("owner") != "powersync" or lease.get("active_profile_id") != selected
                or owner_family(lease.get("owner_mode")) != family):
            return False
        found = True
    if runtime and runtime.get("active"):
        params = runtime.get("params") or {}
        if (runtime.get("active_profile_id", params.get("active_logical_vehicle_id")) != selected
                or owner_family(params.get("owner_mode") or params.get("dynamic_mode")) != family):
            return False
        found = True
    return found


def _effective_auto_schedule_charger_type(
    settings: AutoScheduleSettings,
    opts: Mapping[str, Any],
) -> str | None:
    """Return the current Smart Schedule backend, or no authorized fallback."""
    from ..const import CONF_SIGENERGY_CHARGER_ENABLED

    configured_charger_type = _configured_charger_type(opts)
    vehicle_id = str(getattr(settings, "vehicle_id", None) or "_default").lower()
    charger_type = str(getattr(settings, "charger_type", None) or "").lower()
    if ((charger_type == "sigenergy" or vehicle_id == "sigenergy_charger")
            and not opts.get(CONF_SIGENERGY_CHARGER_ENABLED)):
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, SharedLoadpointBinding

        if configured_charger_type == "generic" and (
            vehicle_id in {"_default", "ev", "generic_ev"}
            or (vehicle_id in (PROFILE_A_ID, PROFILE_B_ID) and SharedLoadpointBinding.from_options(opts) is not None)
        ):
            return "generic"
        # Do not turn a retired physical ID or VIN into permission to use
        # another car or backend. Shared Generic still needs live selection.
        return None
    configured_synthetic_ids = {
        "generic": {"_default", "ev", "generic_ev"},
        "ocpp": {"_default", "ocpp_charger"},
        "sigenergy": {"_default", "sigenergy_charger"},
        "zaptec": {"_default", "zaptec_standalone"},
    }
    if (
        configured_charger_type != "tesla"
        and (
            vehicle_id in configured_synthetic_ids.get(
                configured_charger_type,
                set(),
            )
            or (
                configured_charger_type == "ocpp"
                and vehicle_id.startswith("ocpp_")
            )
        )
    ):
        return configured_charger_type

    if not charger_type or charger_type == "tesla":
        return configured_charger_type
    return charger_type


def _canonical_auto_schedule_vehicle_id(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_id: str | None,
    fleet_vins: Sequence[str] = (),
    resolved_prefixes: Sequence[str] | None = None,
) -> str:
    """Normalize a stored/runtime ID without collapsing logical profiles."""
    normalized = str(vehicle_id or "_default")

    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    if config_entry is not None:
        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

        if (
            normalized in (PROFILE_A_ID, PROFILE_B_ID)
            and binding_for_entry(config_entry) is not None
        ):
            return normalized
    if normalized.startswith("ble_"):
        return canonical_tesla_vehicle_id(
            opts,
            normalized,
            fleet_vins,
            resolved_prefixes,
        )

    if normalized != "_default":
        return normalized

    charger_type = _configured_charger_type(opts)
    if charger_type == "generic":
        return "generic_ev"
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "sigenergy":
        return "sigenergy_charger"
    if charger_type == "ocpp":
        charger_id = _resolve_ocpp_charger_id(
            hass,
            opts.get("ocpp_charger_id"),
        )
        return (
            charger_id
            if charger_id.startswith("ocpp_")
            else f"ocpp_{charger_id}"
        )
    return "_default"


def _normalize_stored_auto_schedule_ids(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    stored_data: dict[str, Any],
    *,
    fleet_vins: Sequence[str] = (),
    resolved_prefixes: Sequence[str] | None = None,
) -> bool:
    """Migrate stored schedule IDs to one profile per physical loadpoint."""
    changed = False
    auto_schedule_data = dict(stored_data.get("auto_schedule_settings", {}) or {})
    cached_soc = dict(stored_data.get("cached_vehicle_soc", {}) or {})

    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    from ..const import CONF_EV_PROVIDER, EV_PROVIDER_TESLA_BLE
    from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

    # The legacy anonymous Generic cache has no logical-vehicle attribution.
    # Once a shared binding exists, retain only fresh, valid caches explicitly
    # keyed to one of its profiles; never promote ``_default``/``generic_ev``
    # into either profile during restart migration.
    if binding_for_entry(config_entry) is not None:
        valid_shared_cache: dict[str, Any] = {}
        for vehicle_id in (PROFILE_A_ID, PROFILE_B_ID):
            cache_entry = cached_soc.get(vehicle_id)
            if not isinstance(cache_entry, Mapping):
                continue
            try:
                soc = float(cache_entry["soc"])
                updated = datetime.fromisoformat(str(cache_entry["updated"]))
                now = datetime.now(tz=updated.tzinfo) if updated.tzinfo else datetime.now()
                age = now - updated
            except (KeyError, TypeError, ValueError):
                continue
            if (
                math.isfinite(soc)
                and 0 <= soc <= 100
                and timedelta(0) <= age <= SHARED_PROFILE_SOC_CACHE_MAX_AGE
            ):
                valid_shared_cache[vehicle_id] = cache_entry
        if valid_shared_cache != cached_soc:
            cached_soc = valid_shared_cache
            changed = True

    if opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE:
        stale_fleet_ids = [
            str(vehicle_id)
            for vehicle_id in auto_schedule_data
            if len(str(vehicle_id)) == 17
            and str(vehicle_id).isalnum()
            and not str(vehicle_id).isdigit()
        ]
        stale_fleet_cache_ids = [
            str(vehicle_id)
            for vehicle_id in cached_soc
            if len(str(vehicle_id)) == 17
            and str(vehicle_id).isalnum()
            and not str(vehicle_id).isdigit()
        ]
        if stale_fleet_ids or stale_fleet_cache_ids:
            # v2.12.1098 could incorrectly canonicalize multiple standalone BLE
            # aliases onto lingering Fleet VINs. Their intended BLE owner is
            # ambiguous, so fail closed instead of migrating a schedule to the
            # wrong car. The reporter can explicitly re-enable each BLE alias.
            for vehicle_id in stale_fleet_ids:
                auto_schedule_data.pop(vehicle_id, None)
            for vehicle_id in stale_fleet_cache_ids:
                cached_soc.pop(vehicle_id, None)
            _LOGGER.warning(
                "Removed stale Fleet auto-schedule identities in Tesla BLE-only "
                "mode: settings=%s, cached_soc=%s",
                stale_fleet_ids,
                stale_fleet_cache_ids,
            )
            changed = True
    if resolved_prefixes is None:
        resolved_prefixes = _configured_ble_prefixes(
            config_entry,
            None,
            hass=hass,
        )

    # Auto Schedule storage historically used the BLE discovery ID as a
    # separate profile from the Fleet VIN.  Coalesce those profiles before
    # loading runtime settings/state.  The shared helper establishes all VIN
    # profiles first, so a VIN profile wins regardless of persisted order.
    coalesced_data = auto_schedule_data
    if any(str(vehicle_id).startswith("ble_") for vehicle_id in auto_schedule_data):
        stored_configs = [
            {
                **settings,
                "vehicle_id": vehicle_id,
            }
            for vehicle_id, settings in auto_schedule_data.items()
            if isinstance(settings, Mapping)
        ]
        coalesced_data = {}
        # Establish VIN-backed and other non-BLE profiles first so their
        # settings always win over a stale duplicate BLE profile.
        for config in stored_configs:
            vehicle_id = str(config.get("vehicle_id") or "")
            if vehicle_id.startswith("ble_"):
                continue
            coalesced_data[vehicle_id] = {
                **config,
                "vehicle_id": vehicle_id,
            }
        # Then migrate an alias-only profile to the mapped physical VIN.
        # Passing discovered VINs preserves safe single-vehicle inference
        # without inventing an empty VIN profile that discards its settings.
        for config in stored_configs:
            vehicle_id = str(config.get("vehicle_id") or "")
            if not vehicle_id.startswith("ble_"):
                continue
            canonical_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            )
            coalesced_data.setdefault(
                canonical_id,
                {
                    **config,
                    "vehicle_id": canonical_id,
                },
            )
    if coalesced_data != auto_schedule_data:
        auto_schedule_data = coalesced_data
        changed = True

    # Cached SOC is keyed independently from settings.  Move an alias cache to
    # its physical VIN, but never replace a cache already keyed by that VIN.
    canonical_cached_soc: dict[str, Any] = {}
    for vehicle_id, soc_data in cached_soc.items():
        canonical_id = canonical_tesla_vehicle_id(
            opts,
            str(vehicle_id),
            fleet_vins,
            resolved_prefixes,
        )
        if canonical_id not in canonical_cached_soc or canonical_id == vehicle_id:
            canonical_cached_soc[canonical_id] = soc_data
    if canonical_cached_soc != cached_soc:
        cached_soc = canonical_cached_soc
        changed = True

    stable_ids = [
        vehicle_id
        for vehicle_id in auto_schedule_data
        if vehicle_id != "_default" and not vehicle_id.isdigit()
    ]
    stale_ids = [
        vehicle_id
        for vehicle_id in auto_schedule_data
        if vehicle_id == "_default" or vehicle_id.isdigit()
    ]
    if stable_ids and stale_ids:
        for vehicle_id in stale_ids:
            auto_schedule_data.pop(vehicle_id, None)
            cached_soc.pop(vehicle_id, None)
        _LOGGER.info(
            "Removed stale legacy auto-schedule entries %s "
            "(superseded by stable vehicle entries: %s)",
            stale_ids,
            stable_ids,
        )
        changed = True

    canonical_id = _canonical_auto_schedule_vehicle_id(
        hass,
        config_entry,
        "_default",
        fleet_vins,
        resolved_prefixes,
    )
    if canonical_id != "_default":
        if "_default" in auto_schedule_data:
            default_settings = auto_schedule_data.pop("_default")
            if canonical_id not in auto_schedule_data:
                auto_schedule_data[canonical_id] = {
                    **default_settings,
                    "vehicle_id": canonical_id,
                }
            changed = True
        configured_charger_type = _configured_charger_type(
            {
                **getattr(config_entry, "data", {}),
                **getattr(config_entry, "options", {}),
            }
        )
        canonical_settings = auto_schedule_data.get(canonical_id)
        if isinstance(canonical_settings, Mapping):
            normalized_settings = {
                **canonical_settings,
                "vehicle_id": canonical_id,
                "charger_type": configured_charger_type,
            }
            if normalized_settings != canonical_settings:
                auto_schedule_data[canonical_id] = normalized_settings
                changed = True

        if "_default" in cached_soc:
            default_soc = cached_soc.pop("_default")
            if canonical_id not in cached_soc:
                cached_soc[canonical_id] = default_soc
            changed = True

    if changed:
        stored_data["auto_schedule_settings"] = auto_schedule_data
        stored_data["cached_vehicle_soc"] = cached_soc

    return changed


def _resolve_dynamic_loadpoint_id(
    charger_type: str,
    vehicle_vin: Optional[str],
    params: Mapping[str, Any],
    configured_vehicle_id: Optional[str] = None,
    *,
    config_entry: Any = None,
) -> Optional[str]:
    """Return the runtime loadpoint id for a configured charger backend."""
    if config_entry is not None:
        from .shared_loadpoint import canonical_shared_loadpoint_id

        shared_physical_id = canonical_shared_loadpoint_id(
            config_entry,
            vehicle_vin or configured_vehicle_id,
            charger_type,
        )
        if shared_physical_id is not None:
            return shared_physical_id
    if vehicle_vin:
        return vehicle_vin
    if charger_type == "zaptec":
        return "zaptec_standalone"
    if charger_type == "generic":
        return configured_vehicle_id or "generic_ev"
    if charger_type == "sigenergy":
        return configured_vehicle_id or "sigenergy_charger"
    if charger_type == "ocpp":
        charger_id = str(params.get("ocpp_charger_id") or "ocpp_charger")
        return charger_id if charger_id.startswith("ocpp_") else f"ocpp_{charger_id}"
    return vehicle_vin


def _is_configured_non_tesla_loadpoint(
    hass: "HomeAssistant",
    opts: Mapping[str, Any],
    charger_type: str,
    vehicle_id: Optional[str],
) -> bool:
    """Return whether vehicle_id is the synthetic id for the configured charger."""
    if not vehicle_id:
        return True
    if charger_type == "generic":
        return _vehicle_config_matches(vehicle_id, "generic_ev")
    if charger_type == "zaptec":
        return _vehicle_config_matches(vehicle_id, "zaptec_standalone")
    if charger_type == "sigenergy":
        return _vehicle_config_matches(vehicle_id, "sigenergy_charger")
    if charger_type == "ocpp":
        ocpp_charger_id = _resolve_ocpp_charger_id(hass, opts.get("ocpp_charger_id"))
        expected = _resolve_dynamic_loadpoint_id(
            "ocpp",
            None,
            {"ocpp_charger_id": ocpp_charger_id},
        )
        return _vehicle_config_matches(vehicle_id, expected)
    return False


def _drop_stale_charger_backend(
    hass: "HomeAssistant",
    opts: Mapping[str, Any],
    vehicle_charger_params: dict,
    configured_vehicle_id: Optional[str],
    vehicle_vin: Optional[str],
) -> tuple[dict, Optional[str], Optional[str]]:
    """Discard stale stored backend params when entry config selects a non-Tesla charger."""
    configured_charger_type = _configured_charger_type(opts)
    stored_charger_type = vehicle_charger_params.get("charger_type")
    if (
        configured_charger_type != "tesla"
        and stored_charger_type
        and stored_charger_type != configured_charger_type
        and _is_configured_non_tesla_loadpoint(
            hass,
            opts,
            configured_charger_type,
            vehicle_vin,
        )
    ):
        vehicle_charger_params = {
            key: value
            for key, value in vehicle_charger_params.items()
            if key in ("min_charge_amps", "max_charge_amps", "voltage", "phases")
        }
        configured_vehicle_id = None
        stored_charger_type = None
    return vehicle_charger_params, configured_vehicle_id, stored_charger_type


def _resolve_ocpp_charger_id(
    hass: "HomeAssistant",
    configured_id: Optional[str] = None,
) -> str:
    """Resolve the OCPP charger prefix used by HACS OCPP switch entities."""
    configured = str(configured_id or "ocpp_charger")
    states = getattr(hass, "states", None)
    if states and states.get(f"switch.{configured}_charge_control"):
        return configured

    detected: set[str] = set()

    try:
        from homeassistant.helpers import entity_registry as er
        from .ocpp_status import extract_hacs_ocpp_prefix

        entity_reg = er.async_get(hass)
        for entity in getattr(entity_reg, "entities", {}).values():
            if getattr(entity, "platform", None) != "ocpp":
                continue
            prefix = extract_hacs_ocpp_prefix(getattr(entity, "entity_id", ""))
            if prefix:
                detected.add(prefix)
    except Exception:
        pass

    if states:
        try:
            for entity_id in states.async_entity_ids("switch"):
                if not entity_id.endswith("_charge_control"):
                    continue
                prefix = entity_id.split(".", 1)[1][: -len("_charge_control")]
                if (
                    states.get(f"sensor.{prefix}_status_connector")
                    or states.get(f"sensor.{prefix}_status")
                ):
                    detected.add(prefix)
        except Exception:
            pass

    if len(detected) == 1:
        resolved = next(iter(detected))
        if resolved != configured:
            _LOGGER.debug(
                "OCPP charger id resolved from %s to detected HACS prefix %s",
                configured,
                resolved,
            )
        return resolved

    return configured


def _with_configured_charger_entities(
    hass: "HomeAssistant",
    params: dict,
    opts: Mapping[str, Any],
    charger_type: str,
) -> dict:
    """Attach charger-specific entity ids to dynamic EV action params."""
    if charger_type == "generic":
        from ..const import (
            CONF_GENERIC_CHARGER_AMPS_ENTITY,
            CONF_GENERIC_CHARGER_POWER_ENTITY,
            CONF_GENERIC_CHARGER_STATUS_ENTITY,
            CONF_GENERIC_CHARGER_SWITCH_ENTITY,
        )

        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID

        for param_key, option_key in (
            ("charger_switch_entity", CONF_GENERIC_CHARGER_SWITCH_ENTITY),
            ("charger_amps_entity", CONF_GENERIC_CHARGER_AMPS_ENTITY),
            ("charger_status_entity", CONF_GENERIC_CHARGER_STATUS_ENTITY),
            ("charger_power_entity", CONF_GENERIC_CHARGER_POWER_ENTITY),
        ):
            # The selected shared loadpoint has one physical actuator. A stale
            # per-EV app record cannot override it during planning or action.
            vehicle_id = str(params.get("vehicle_id") or "").lower()
            if vehicle_id in ("generic_ev", PROFILE_A_ID, PROFILE_B_ID):
                params[param_key] = opts.get(option_key) or ""
            else:
                params[param_key] = params.get(param_key) or opts.get(option_key, "")
    elif charger_type == "ocpp":
        params["ocpp_charger_id"] = _resolve_ocpp_charger_id(
            hass,
            params.get("ocpp_charger_id") or opts.get("ocpp_charger_id"),
        )
    elif charger_type == "sigenergy":
        from ..const import (
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
            CONF_SIGENERGY_CHARGER_HOST,
            CONF_SIGENERGY_CHARGER_PORT,
            CONF_SIGENERGY_CHARGER_SLAVE_ID,
            CONF_SIGENERGY_CHARGER_TYPE,
            CONF_SIGENERGY_MODBUS_HOST,
            DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY,
            DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY,
        )

        from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID
        shared_profile = str(params.get("vehicle_id") or "") in (PROFILE_A_ID, PROFILE_B_ID)
        configured_host = opts.get(CONF_SIGENERGY_CHARGER_HOST) or opts.get(CONF_SIGENERGY_MODBUS_HOST)
        params["sigenergy_charger_host"] = (
            configured_host if shared_profile else
            params.get("sigenergy_charger_host") or configured_host
        )
        for key in ("sigenergy_charger_port", "sigenergy_charger_slave_id", "sigenergy_charger_type"):
            params[key] = (
                opts.get(key) if shared_profile else params.get(key) or opts.get(key)
            )
        charge_limit_entity = str(
            params.get(CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY)
            or opts.get(CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY)
            or ""
        ).strip()
        discharge_limit_entity = str(
            params.get(CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY)
            or opts.get(CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY)
            or ""
        ).strip()
        if not charge_limit_entity and _valid_state(
            hass.states.get(DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY)
        ):
            charge_limit_entity = DEFAULT_SIGENERGY_EVDC_CHARGE_POWER_LIMIT_ENTITY
        if not discharge_limit_entity and _valid_state(
            hass.states.get(DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY)
        ):
            discharge_limit_entity = DEFAULT_SIGENERGY_EVDC_DISCHARGE_POWER_LIMIT_ENTITY
        if charge_limit_entity:
            params[CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY] = charge_limit_entity
        if discharge_limit_entity:
            params[CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY] = discharge_limit_entity
        normalized_type = str(params.get("sigenergy_charger_type") or "evac").lower()
        is_evdc = normalized_type == "evdc"
        params["sigenergy_charger_type"] = "evdc" if is_evdc else "evac"
        params["supports_rate_control"] = (not is_evdc) or bool(charge_limit_entity)
        params["supports_restart_while_plugged"] = not is_evdc
        params["control_strategy"] = "one_shot" if is_evdc else "dynamic_rate"
        params["solar_control_strategy"] = (
            "dynamic_rate"
            if params["supports_rate_control"]
            else "native_handoff"
        )
        params["charger_capabilities"] = {
            "charger_type": params["sigenergy_charger_type"],
            "supports_start_stop": True,
            "supports_rate_control": params["supports_rate_control"],
            "supports_restart_while_plugged": params["supports_restart_while_plugged"],
            "control_strategy": params["control_strategy"],
            "solar_control_strategy": params["solar_control_strategy"],
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY: charge_limit_entity,
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY: discharge_limit_entity,
        }
    return params


def _safe_vehicle_charging_configs(
    config_entry: "ConfigEntry",
    raw_configs: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Exclude ambiguous stale VIN profiles from multi-bridge BLE-only control."""
    configs = [dict(config) for config in raw_configs if isinstance(config, Mapping)]
    opts = {
        **getattr(config_entry, "data", {}),
        **getattr(config_entry, "options", {}),
    }
    from ..const import CONF_EV_PROVIDER, EV_PROVIDER_TESLA_BLE

    if (
        opts.get(CONF_EV_PROVIDER) != EV_PROVIDER_TESLA_BLE
        or len(configured_ble_prefixes(opts)) <= 1
    ):
        return configs

    safe_configs: list[dict[str, Any]] = []
    rejected_ids: list[str] = []
    for config in configs:
        vehicle_id = str(config.get("vehicle_id") or "")
        is_stale_vin = (
            len(vehicle_id) == 17
            and vehicle_id.isalnum()
            and not vehicle_id.isdigit()
        )
        if is_stale_vin:
            rejected_ids.append(vehicle_id)
            continue
        safe_configs.append(config)
    if rejected_ids:
        _LOGGER.warning(
            "Ignoring ambiguous Fleet vehicle charger profiles in Tesla BLE-only "
            "multi-bridge mode: %s",
            rejected_ids,
        )
    return safe_configs


def get_solar_surplus_vehicle_configs(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    stored: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return app solar-surplus vehicle configs, falling back to the entry charger."""
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    raw_configs = stored.get("vehicle_charging_configs", [])
    # A telemetry record (including legacy BYD sync rows) is never a charger.
    configs = [config for config in _safe_vehicle_charging_configs(config_entry, raw_configs)
               if config.get("provider_only") is not True
               and not str(config.get("vehicle_id") or "").lower().startswith("byd_")]
    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    shared_binding = binding_for_entry(config_entry)
    if configs:
        selected_profile = (
            resolve_active_shared_profile(hass, config_entry)
            if shared_binding is not None else None
        )
        return [
            _with_configured_charger_entities(hass, config, opts, "generic")
            if (opts.get("generic_charger_enabled")
                and str(config.get("vehicle_id") or "").lower() == "generic_ev"
                and config.get("charger_type") in (None, "", "generic"))
            else config
            for config in coalesce_paired_vehicle_configs(
                opts,
                configs,
                _configured_ble_prefixes(config_entry, None, hass=hass),
            )
            if config.get("solar_charging_enabled", True) is not False
            and (
                shared_binding is None
                or config.get("charger_type") not in {"generic", "sigenergy"}
                or config.get("vehicle_id") == selected_profile
            )
        ]

    if shared_binding is not None:
        return []  # A shared physical ID is never a standalone fallback.
    charger_type = _configured_charger_type(opts)
    if charger_type == "tesla":
        from ..const import CONF_EV_PROVIDER, EV_PROVIDER_TESLA_BLE

        # Tesla BLE installations created before the per-vehicle editor can
        # have Solar Surplus enabled without a stored vehicle profile.  A
        # single configured BLE prefix is an unambiguous physical loadpoint;
        # start selection still applies location and plugged-in checks below.
        ble_prefixes = _configured_ble_prefixes(config_entry, None, hass=hass)
        if (
            opts.get(CONF_EV_PROVIDER) == EV_PROVIDER_TESLA_BLE
            and len(ble_prefixes) == 1
        ):
            return [{
                "vehicle_id": f"ble_{ble_prefixes[0]}",
                "display_name": "Tesla BLE charger",
                "charger_type": "tesla",
            }]
        return []

    params = _with_configured_charger_entities(
        hass,
        {"charger_type": charger_type},
        opts,
        charger_type,
    )
    vehicle_id = _resolve_dynamic_loadpoint_id(charger_type, None, params)
    if not vehicle_id:
        return []

    labels = {
        "generic": "Generic charger",
        "ocpp": "OCPP charger",
        "sigenergy": "Sigenergy charger",
        "zaptec": "Zaptec charger",
    }
    config: dict[str, Any] = {
        "vehicle_id": vehicle_id,
        "display_name": labels.get(charger_type, "EV charger"),
        "charger_type": charger_type,
    }
    for key in (
        "charger_switch_entity",
        "charger_amps_entity",
        "charger_status_entity",
        "charger_power_entity",
        "ocpp_charger_id",
        "sigenergy_charger_host",
        "sigenergy_charger_port",
        "sigenergy_charger_slave_id",
        "sigenergy_charger_type",
        "sigenergy_charger_charge_power_limit_entity",
        "sigenergy_charger_discharge_power_limit_entity",
        "supports_rate_control",
        "supports_restart_while_plugged",
        "control_strategy",
        "solar_control_strategy",
        "charger_capabilities",
    ):
        value = params.get(key)
        if value not in (None, ""):
            config[key] = value
    return [config]


async def get_solar_surplus_start_configs(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_configs: list[dict[str, Any]],
    active_vehicle_ids: set[str],
    *,
    allow_parallel: bool,
) -> list[dict[str, Any]]:
    """Select plugged-in Solar Surplus vehicles in configured priority order."""
    from .shared_loadpoint import canonical_shared_loadpoint_id

    configs_to_start: list[dict[str, Any]] = []
    entry_data = hass.data.get(DOMAIN, {}).get(getattr(config_entry, "entry_id", None), {})
    executor = entry_data.get("auto_schedule_executor")
    for config in sorted(
        vehicle_configs,
        key=lambda candidate: candidate.get("priority", 999),
    ):
        vehicle_id = config.get("vehicle_id")
        if vehicle_id and vehicle_id in active_vehicle_ids:
            continue
        if vehicle_id and config.get("charger_type", "tesla") == "tesla":
            location = await get_ev_location(
                hass,
                config_entry,
                vehicle_vin=vehicle_id,
            )
            if location not in ("home", "unknown"):
                _LOGGER.info(
                    "Solar surplus leaving %s outside automation scope while away (%s)",
                    config.get("display_name") or vehicle_id,
                    location,
                )
                continue
        if (config.get("charger_type") == "sigenergy"
                and canonical_shared_loadpoint_id(config_entry, vehicle_id) == "sigenergy_charger"):
            if ("sigenergy_charger" in active_vehicle_ids
                    or await _read_shared_solar_evac_connection(hass, config_entry, vehicle_id) is not True):
                continue
        elif vehicle_id and not await is_ev_plugged_in(
            hass,
            config_entry,
            vehicle_vin=vehicle_id,
        ):
            continue
        if vehicle_id and config.get("charger_type", "tesla") == "tesla":
            # Reject a complete vehicle before a zero-amp dynamic session,
            # ownership lease, history record, or notification can be opened.
            # The later timer guard remains necessary for completion races.
            from .actions import _is_vehicle_charge_complete

            if await _is_vehicle_charge_complete(hass, vehicle_id):
                _LOGGER.debug(
                    "Solar surplus skipping %s because charging is complete",
                    config.get("display_name") or vehicle_id,
                )
                continue
        if vehicle_id and executor is not None:
            from .actions import _solar_surplus_target_reason

            if await _solar_surplus_target_reason(
                hass, config_entry, vehicle_id, {**config, "owner_mode": "solar_surplus"},
            ):
                continue
        if isinstance(executor, AutoScheduleExecutor) and executor.claims_unshared_solar_candidate(
            vehicle_id, config.get("charger_type"),
        ):
            continue
        configs_to_start.append(config)
        if not allow_parallel:
            break
    return configs_to_start


def _build_dynamic_charging_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    opts: Mapping[str, Any],
    *,
    owner_mode: str,
    vehicle_vin: Optional[str] = None,
    dynamic_mode: str = "battery_target",
    no_grid_import: bool = False,
    allow_ownership_takeover: bool = False,
) -> dict:
    """Build dynamic EV start params consistently for all coordinated modes."""
    vehicle_charger_params = _get_vehicle_charger_params(
        hass,
        domain,
        config_entry,
        vehicle_vin,
    )
    configured_vehicle_id = vehicle_charger_params.pop("_configured_vehicle_id", None)
    configured_charger_type = _configured_charger_type(opts)
    vehicle_charger_params, configured_vehicle_id, stored_charger_type = (
        _drop_stale_charger_backend(
            hass,
            opts,
            vehicle_charger_params,
            configured_vehicle_id,
            vehicle_vin,
        )
    )
    charger_type = (
        configured_charger_type
        if not stored_charger_type and configured_charger_type != "tesla"
        else stored_charger_type or configured_charger_type
    )

    params = {
        "dynamic_mode": dynamic_mode,
        "owner_mode": owner_mode,
        **vehicle_charger_params,
        **_get_optimizer_battery_params(hass, config_entry),
        "charger_type": charger_type,
        "target_battery_charge_kw": 0,
    }
    if no_grid_import:
        params["no_grid_import"] = True
    if allow_ownership_takeover:
        params["allow_ownership_takeover"] = True
    if charger_type == "generic":
        params["vehicle_id"] = vehicle_vin or configured_vehicle_id
    params = _with_configured_charger_entities(hass, params, opts, charger_type)
    loadpoint_id = _resolve_dynamic_loadpoint_id(
        charger_type,
        vehicle_vin,
        params,
        configured_vehicle_id,
        config_entry=config_entry,
    )
    params["vehicle_vin"] = loadpoint_id
    params["vehicle_id"] = loadpoint_id
    from .shared_loadpoint import resolve_shared_loadpoint_command

    resolved = resolve_shared_loadpoint_command(
        hass,
        config_entry,
        vehicle_vin or configured_vehicle_id,
        params,
    )
    return resolved or {}


async def _shared_live_opportunity_decision(executor, selected, price_decision, price):
    """Arbitrate current mode decisions using a passive, real Solar observation."""
    from .actions import _dynamic_ev_state, _evaluate_shared_solar_candidate
    from .shared_opportunity import LIVE_OPPORTUNITY_MAX_AGE_SECONDS, SolarBoundary, choose_positive_price_owner
    hass, entry = executor.hass, executor.config_entry
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    opts = {**entry.data, **entry.options}
    params = _build_dynamic_charging_params(hass, executor._domain, entry, opts,
        owner_mode='solar_surplus', vehicle_vin=selected, allow_ownership_takeover=True)
    if not params:
        data.pop('_shared_solar_boundary', None)
        return None, None
    candidate = await _evaluate_shared_solar_candidate(hass, entry, params)
    if candidate is None:
        data.pop('_shared_solar_boundary', None)
        return None, None
    changed = candidate.get('selection_changed')
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(params.get('vehicle_id'), {})
    existing_solar = (runtime.get('active') and runtime.get('active_profile_id') == selected
                      and runtime.get('params', {}).get('owner_mode') == 'solar_surplus'
                      and runtime.get('charging_started') and not runtime.get('paused')
                      and not runtime.get('pending_stop')
                      and runtime.get('current_amps', 0) > 0)
    tracker = data.get('_shared_solar_boundary')
    now = time.monotonic()
    policy = candidate.get('params') or {}
    boundary_config = (candidate.get('max_kw'), candidate.get('min_kw'),
                       policy.get('sustained_surplus_minutes', 2), policy.get('stop_delay_minutes', 5))
    matches_tracker = (isinstance(tracker, dict) and tracker.get('profile') == selected
                       and tracker.get('selection_changed') == changed and tracker.get('boundary_config') == boundary_config)
    # A tariff boundary does not interrupt measured surplus; a gap longer
    # than the live opportunity freshness window cannot earn start time.
    stale_sample = isinstance(tracker, dict) and not (
        0 <= now - tracker.get('observed_at', float('-inf')) <= LIVE_OPPORTUNITY_MAX_AGE_SECONDS
    )
    if not matches_tracker or stale_sample:
        initial_full = bool(not stale_sample and existing_solar and candidate.get('eligible')
            and candidate.get('capacity_kw', 0) >= candidate.get('max_kw', float('inf')))
        tracker = {'profile': selected, 'selection_changed': changed, 'boundary_config': boundary_config,
                   'boundary': SolarBoundary(full=initial_full), 'eligible': bool(existing_solar and not stale_sample),
                   'above': None, 'below': None}
        data['_shared_solar_boundary'] = tracker
    tracker['observed_at'] = now
    solar_params = candidate.get('params', {})
    start_delay = float(solar_params.get('sustained_surplus_minutes', 2)) * 60
    stop_delay = float(solar_params.get('stop_delay_minutes', 5)) * 60
    raw_eligible = bool(candidate.get('eligible'))
    if raw_eligible:
        tracker['below'] = None
        if tracker['above'] is None:
            tracker['above'] = now
        # The start delay qualifies a new start, not an owned session with
        # fresh draw and enough live solar. The arbitration clock can go idle
        # while Price is ineligible, even as Solar keeps charging normally.
        if (existing_solar and candidate.get('measured_running_solar') is True
                or now - tracker['above'] >= start_delay):
            tracker['eligible'] = True
    elif 'capacity_kw' not in candidate or not existing_solar:
        # Hard denials and an unowned Solar candidate do not get a stop grace.
        tracker.update(eligible=False, above=None, below=None)
    else:
        tracker['above'] = None
        if tracker['below'] is None:
            tracker['below'] = now
        if now - tracker['below'] >= stop_delay:
            tracker['eligible'] = False
    capacity = candidate.get('capacity_kw', 0.0)
    maximum = candidate.get('max_kw', 1.0)
    result = choose_positive_price_owner(tracker['boundary'], now=now,
        solar_eligible=raw_eligible or tracker['eligible'], solar_capacity_kw=capacity,
        maximum_kw=maximum, price_cents=price,
        opportunity_price_cents=executor._get_settings().get('opportunity_price_cents', 10),
        price_eligible=bool(price_decision[0]), start_delay_s=start_delay, stop_delay_s=stop_delay)
    if (result is not None and tracker['eligible'] and 'capacity_kw' in candidate and price_decision[0]
            and (data.get('_shared_loadpoint_cycle_context') or {}).get('origin') != 'external'
            and opts.get('solar_opportunistic_policy') == 'economic'
            and opts.get('price_level_timing') == 'optimize_timing'
            and getattr(data.get('optimization_coordinator'), '_enabled', False)):
        return 'economic_pair', candidate
    if result == 'solar_surplus' and not tracker['eligible']:
        result = 'price_level' if price_decision[0] else None
    if (result == 'solar_surplus' and price_decision[0]
            and opts.get('solar_opportunistic_policy') == 'economic'
            and opts.get('price_level_timing', 'charge_now') == 'charge_now'):
        deferred_until = _shared_solar_deferral_until(executor, selected, candidate, price)
        if deferred_until is not None:
            return 'price_level', {**candidate, 'solar_deferred_until': deferred_until}
    return result, candidate


def _shared_solar_deferral_until(executor, selected, candidate, price):
    """Accept only an exact, optimal current Solar zero; carry it through one slot."""
    from .actions import _optimizer_ev_slot, _shared_smart_intent
    from .ev_pricing import get_automation_import_price
    from .shared_opportunity import opportunity_is_in_first_slot, shared_arbitration_request_matches

    hass, entry = executor.hass, executor.config_entry
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    coordinator = data.get('optimization_coordinator')
    request = data.get('_shared_opportunity_request')
    params = candidate.get('params') or {}
    physical = params.get('vehicle_id')
    if (not coordinator or not getattr(coordinator, '_enabled', False) or not isinstance(request, dict)
            or not physical or _shared_smart_intent(hass, entry, physical, params) is True):
        return None
    stored = getattr(data.get('automation_store'), '_data', {}) or {}
    now = dt_util.now()
    try:
        if (request.get('price_cents') != float(price) or not shared_arbitration_request_matches(
                request, now=now, profile=selected, selection_changed=candidate.get('selection_changed'),
                price=get_automation_import_price(data), stored=stored)):
            return None
        if str(request.get('mode') or '').startswith('price_level_'):
            until = request.get('solar_deferred_until')
            return until if until is not None and now.timestamp() < until.timestamp() else None

        adopted = getattr(coordinator, '_adopted_shared_opportunity', None) or {}
        schedule = getattr(coordinator, '_current_schedule', None)
        if (schedule is None or request.get('mode') != 'solar_surplus'
                or request.get('solar_opportunistic_policy') != 'economic'
                or adopted.get('request') is not request or adopted.get('economic_zero') is not True
                or adopted.get('schedule_updated') != getattr(schedule, 'last_updated', None)):
            return None
        slot = _optimizer_ev_slot(hass, entry, physical, params)
        if slot is None or slot[2:] != (0, 0.0):
            return None
        timestamps = [action.timestamp for action in schedule.actions[:2]]
        return timestamps[1] if opportunity_is_in_first_slot(
            timestamps, now=now, decided_at=request.get('decided_at'),
        ) else None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _publish_price_only_shared_opportunity(executor, selected, should_charge, mode, price, *,
                                          solar_arbitrated=False, solar_deferred_until=None,
                                          prepare_only=False):
    """Publish Price's real decision when no Solar arbitration is needed.

    Solar-enabled decisions are deliberately left to the shared arbiter: the
    Solar preflight by itself is not evidence of usable surplus.
    """
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    from .shared_opportunity import update_opportunity_request, withdraw_opportunity_request
    from ..solar_surplus_config import get_stored_solar_surplus_config
    from .actions import _effective_min_charge_amps

    hass, config_entry = executor.hass, executor.config_entry
    entry = hass.data.get(executor._domain, {}).get(config_entry.entry_id, {})
    coordinator = entry.get("optimization_coordinator")
    binding = binding_for_entry(config_entry)
    selector = hass.states.get(binding.connected_vehicle_entity) if binding else None
    changed_at = getattr(selector, "last_changed", None)
    old = entry.get("_shared_opportunity_request")
    def withdraw():
        if not prepare_only and isinstance(old, dict) and str(old.get("mode", "")).startswith("price_level"):
            if withdraw_opportunity_request(entry) and coordinator and getattr(coordinator, "_enabled", False):
                coordinator._schedule_settings_reoptimization()
    try:
        valid_price = price is not None and not isinstance(price, bool) and math.isfinite(float(price))
        nonpositive = valid_price and float(price) <= 0
    except (TypeError, ValueError, OverflowError):
        valid_price = nonpositive = False
    requires_coordination = bool(coordinator and getattr(coordinator, "_enabled", False)
        and binding and selected and should_charge and valid_price
        and (nonpositive or solar_arbitrated or not get_stored_solar_surplus_config(entry).get("enabled", False)))
    if (not requires_coordination
            or resolve_active_shared_profile(hass, config_entry) != selected
            or changed_at is None or mode not in {"price_level_recovery", "price_level_opportunity"}):
        withdraw()
        return False if requires_coordination else None
    settings = executor._get_settings()
    opts = {**config_entry.data, **config_entry.options}
    params = _build_dynamic_charging_params(
        hass, executor._domain, config_entry, opts, owner_mode=mode,
        vehicle_vin=selected, no_grid_import=settings.get("no_grid_import", False),
        allow_ownership_takeover=True,
    )
    if not params or params.get("active_logical_vehicle_id") != selected:
        withdraw()
        return False
    try:
        voltage = float(params.get("voltage", 240))
        phases = float(params.get("phases", 1))
        maximum = float(params.get("max_charge_amps", 32))
        minimum = float(_effective_min_charge_amps(params, hass))
        floor = float(settings.get("home_battery_minimum", 20)) / 100
        if not all(math.isfinite(x) for x in (voltage, phases, maximum, minimum, floor)):
            raise ValueError("invalid limits")
        if voltage <= 0 or phases <= 0 or minimum <= 0 or maximum < minimum or not 0 <= floor <= 1:
            raise ValueError("invalid limits")
    except (TypeError, ValueError, OverflowError):
        withdraw()
        return False
    preserve = bool(settings.get("preserve_home_battery", False))
    store = entry.get("automation_store")
    stored_data = getattr(store, "_data", {}) or {}
    price_config = stored_data.get("price_level_charging", {})
    if not isinstance(price_config, dict) or not price_config.get("enabled"):
        withdraw()
        return False
    facts = {"profile": selected, "mode": mode, "selection_changed": changed_at,
             "price_level_timing": opts.get("price_level_timing", "charge_now"),
             "price_config": dict(price_config),
             "solar_config": dict(stored_data.get("solar_surplus_config") or {}),
             "solar_arbitrated": bool(solar_arbitrated),
             "price_cents": float(price),
             "power_kw": maximum * voltage * phases / 1000,
             "min_power_kw": minimum * voltage * phases / 1000,
             "allow_grid": not bool(settings.get("no_grid_import", False)),
             # Price Level never budgets battery power for the EV. The
             # optional preserve flag is a separate whole-house discharge hold.
             "allow_battery": False, "battery_floor_soc": floor,
             "min_start_soc": floor, "preserve_home_battery": preserve}
    if solar_deferred_until is not None:
        facts['solar_deferred_until'] = solar_deferred_until
    if prepare_only:
        return facts
    if (old and facts['price_level_timing'] == 'charge_now' and facts['allow_grid']
            and facts['price_cents'] > 0 and solar_arbitrated):
        from .actions import _dynamic_ev_state, _idle_charge_now_solar_proof

        physical = params['vehicle_id']
        rows = getattr(getattr(coordinator, '_current_schedule', None), 'actions', ())
        now = dt_util.now()
        if (len(rows) >= 2 and rows[0].timestamp.timestamp() <= now.timestamp() < rows[1].timestamp.timestamp()
                and all(old.get(key) == value for key, value in facts.items())):
            runtime = _dynamic_ev_state.get(config_entry.entry_id, {}).get(physical, {})
            token = old.get('idle_solar_shortfall')
            if token and (runtime.get('params') or {}).get('_opportunity_generation') == old['generation']:
                return old  # The measured first-slot grant has already started this session.
            proof = _idle_charge_now_solar_proof(hass, config_entry, physical, old, rows[0].timestamp)
            if proof:
                if token == proof[0]:
                    return old
                # Do not queue a new comparison for the same physical test.
                if runtime.get('_idle_price_comparison') != proof[0]:
                    runtime['_idle_price_comparison'] = proof[0]
                    facts['idle_solar_shortfall'] = proof[0]
    request, changed = update_opportunity_request(entry, facts, dt_util.now())
    if changed:
        coordinator._schedule_settings_reoptimization()
    return request


def _economic_solar_terms(candidate):
    """Same sustained live Solar policy, independent of the winning owner."""
    params = candidate['params']
    floor = candidate['floor_soc']
    parallel = candidate['parallel']
    return (candidate['max_kw'], candidate['min_kw'], floor,
            max(0.0, floor - .1), max(0.0, float(params.get('household_buffer_kw', 0.0))),
            parallel, float(params.get('max_battery_charge_rate_kw', 5)) if parallel else 0.0)


def _solar_opportunity_session(executor, selected, physical):
    """Bind a Solar decision to the active Solar controller, not just the car."""
    from .actions import _dynamic_ev_state

    state = _dynamic_ev_state.get(executor.config_entry.entry_id, {}).get(physical, {})
    if (state.get('active') and state.get('active_profile_id') == selected
            and (state.get('params') or {}).get('owner_mode') == 'solar_surplus'):
        return state.get('session_id')
    return None


async def _request_solar_takeover(executor, selected, candidate, price, *,
                                  prepare_only=False, economic_request=None):
    """Ask the optimizer before Solar displaces an existing Price controller."""
    from .actions import (_action_start_ev_charging_dynamic, _dynamic_ev_state,
                          _record_automated_shared_loadpoint_decision,
                          _shared_smart_has_inactive_intent, _shared_opportunity_handover_adopted)
    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_opportunity import update_opportunity_request
    hass, entry = executor.hass, executor.config_entry
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    params = dict(candidate.get('params') or {})
    physical = params.get('vehicle_id')
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    handover = data.get('_shared_loadpoint_handover') or {}
    retained_handover = (handover.get('profile') == selected and handover.get('loadpoint') == physical
                         and owner_family(handover.get('owner_mode')) == 'solar_surplus')
    outgoing_price = (runtime.get('active') and runtime.get('active_profile_id') == selected
                      and owner_family(runtime.get('params', {}).get('owner_mode')) == 'price_level')
    outgoing_smart = (runtime.get('active') and runtime.get('active_profile_id') == selected
                      and owner_family(runtime.get('params', {}).get('owner_mode')) == 'smart_schedule'
                      and _shared_smart_has_inactive_intent(hass, entry, physical, params))
    handoff = outgoing_price or outgoing_smart or retained_handover
    coordinator = data.get('optimization_coordinator')
    solar_policy = entry.options.get(
        'solar_opportunistic_policy', entry.data.get('solar_opportunistic_policy', 'surplus'))
    if not handoff and economic_request is None:
        if not physical or solar_policy != 'economic' or not getattr(coordinator, '_enabled', False):
            return
        _, lease = get_ev_ownership(hass, entry, physical)
        if lease is not None and (owner_family(lease.get('owner_mode')) != 'solar_surplus'
                                  or lease.get('stop_settling')):
            return
    if economic_request is None and handoff and not prepare_only:
        _record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='solar_surplus',
            reason='', source='solar_surplus')
    params.update(owner_mode='solar_surplus', dynamic_mode='solar_surplus',
                  allow_ownership_takeover=True)
    if economic_request is not None:
        params['_opportunity_generation'] = economic_request['generation']
        if not _shared_opportunity_handover_adopted(hass, entry, physical, params):
            return
        _record_automated_shared_loadpoint_decision(
            hass, entry, allowed=True, responsible_mode='solar_surplus', reason='', source='solar_surplus')
        if (runtime.get('active') and runtime.get('active_profile_id') == selected
                and runtime.get('params', {}).get('owner_mode') == 'solar_surplus'):
            old_params = runtime['params']
            if old_params.get('_opportunity_generation') != params['_opportunity_generation']:
                runtime['params'] = {**old_params, '_opportunity_generation': params['_opportunity_generation']}
            return  # Do not restart an already monitored Solar session.
        await _action_start_ev_charging_dynamic(hass, entry, params)
        return
    store = data.get('automation_store')
    stored = getattr(store, '_data', {}) or {}
    facts = {'profile': selected, 'mode': 'solar_surplus',
        'selection_changed': candidate['selection_changed'],
        'solar_opportunistic_policy': solar_policy,
        'price_cents': float(price), 'price_config': dict(stored.get('price_level_charging') or {}),
        'solar_config': dict(stored.get('solar_surplus_config') or {}), 'solar_arbitrated': True,
        'power_kw': candidate['max_kw'], 'min_power_kw': candidate['min_kw'],
        'allow_grid': False, 'allow_battery': False,
        'battery_floor_soc': candidate['floor_soc'], 'min_start_soc': candidate['floor_soc'],
        'allow_min_start_solar_exception': candidate['parallel'],
        'solar_battery_reserve_kw': float(params.get('max_battery_charge_rate_kw', 5)) if candidate['parallel'] else 0.0}
    session = _solar_opportunity_session(executor, selected, physical)
    if session is not None:
        facts['solar_session'] = session
    if prepare_only:
        return facts
    request, changed = update_opportunity_request(data, facts, dt_util.now())
    params['_opportunity_generation'] = request['generation']
    if coordinator and getattr(coordinator, '_enabled', False):
        if changed:
            coordinator._schedule_settings_reoptimization()
        if not handoff:
            return
        if not _shared_opportunity_handover_adopted(hass, entry, physical, params):
            return
    await _action_start_ev_charging_dynamic(hass, entry, params)


async def _stage_running_price_solar_rollover(executor, selected, decision, price, candidate):
    """Compare Solar against active Price privately, before replacing its plan."""
    from .actions import _dynamic_ev_state
    from .ev_ownership import get_ev_ownership
    from .shared_opportunity import update_opportunity_request

    entry = executor.config_entry
    options = {**entry.data, **entry.options}
    data = executor.hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    current = data.get('_shared_opportunity_request')
    coordinator = data.get('optimization_coordinator')
    adopted = getattr(coordinator, '_adopted_shared_opportunity', None) or {}
    physical = candidate.get('params', {}).get('vehicle_id')
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    params = runtime.get('params') or {}
    if (options.get('solar_opportunistic_policy') != 'economic'
            or options.get('price_level_timing', 'charge_now') != 'charge_now'
            or not runtime.get('active') or not runtime.get('charging_started')
            or runtime.get('pending_stop') or runtime.get('active_profile_id') != selected
            or not isinstance(current, dict) or current.get('solar_deferred_until') is None
            or adopted.get('request') is not current
            or current.get('mode') != params.get('owner_mode')):
        return False
    _, lease = get_ev_ownership(executor.hass, entry, physical)
    if (lease is None or lease.get('owner') != 'powersync' or lease.get('stop_settling')
            or lease.get('active_profile_id') != selected or lease.get('owner_mode') != current['mode']):
        return False
    price_facts = _publish_price_only_shared_opportunity(
        executor, selected, decision[0], decision[2], price, solar_arbitrated=True, prepare_only=True)
    solar_facts = await _request_solar_takeover(executor, selected, candidate, price, prepare_only=True)
    if not isinstance(price_facts, dict) or not isinstance(solar_facts, dict):
        return False
    if any(current.get(key) != price_facts[key] for key in ('profile', 'selection_changed', 'mode',
           'price_config', 'solar_config', 'price_level_timing', 'allow_grid', 'allow_battery')):
        # Protect continuity, not a superseded Price setting or owner.
        return False
    # Reuse the same generation for repeated polls with unchanged facts.
    pending = {'_shared_opportunity_request': data.get('_shared_solar_rollover')}
    request, changed = update_opportunity_request(pending, {
        'solar': solar_facts, 'price': price_facts, 'prior_generation': current['generation'],
        'physical': physical, 'runtime_id': id(runtime), 'session_id': runtime.get('session_id'),
    }, dt_util.now())
    data['_shared_solar_rollover'] = request
    if changed:
        coordinator._schedule_settings_reoptimization()
    return True


async def _evaluate_solar_for_idle_smart(executor):
    """Let a real Solar contender replace a Smart owner with no current intent."""
    from .actions import _dynamic_ev_state, _shared_smart_has_inactive_intent
    from .ev_ownership import owner_family
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile
    hass, entry = executor.hass, executor.config_entry
    selected = resolve_active_shared_profile(hass, entry)
    physical = canonical_shared_loadpoint_id(entry, selected) if selected else None
    if not physical:
        return
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    handover = data.get('_shared_loadpoint_handover') or {}
    retained = (handover.get('profile') == selected and handover.get('loadpoint') == physical
                and owner_family(handover.get('owner_mode')) == 'solar_surplus')
    params = runtime.get('params') or {'active_logical_vehicle_id': selected}
    smart_owner = (runtime.get('active') and runtime.get('active_profile_id') == selected
                   and owner_family(params.get('owner_mode')) == 'smart_schedule')
    if ((not smart_owner and not retained)
            or not _shared_smart_has_inactive_intent(hass, entry, physical, params)):
        return
    price = get_automation_import_price(data)
    if price is None or not math.isfinite(float(price)) or price <= 0:
        return
    decision = await executor.get_charging_decision(price)
    choice, candidate = await _shared_live_opportunity_decision(executor, selected, decision, price)
    if choice == 'solar_surplus' and candidate:
        await _request_solar_takeover(executor, selected, candidate, price)
    _emit_shared_opportunity_decision(executor, selected, decision, price, choice, candidate)
    return candidate if choice == 'solar_surplus' else None


def _emit_shared_opportunity_decision(executor, selected, decision, price, choice, candidate):
    """Record the bounded inputs actually used for positive-price arbitration."""
    data = executor.hass.data.get(executor._domain, {}).get(executor.config_entry.entry_id, {})
    observer = data.get('decision_diagnostics')
    if observer is None:
        return
    try:
        from .actions import _current_decision_trace
        request = data.get('_shared_opportunity_request')
        tracker = data.get('_shared_solar_boundary') or {}
        boundary = tracker.get('boundary')
        values = candidate or {}
        observer.emit('ev', {'event': 'shared_opportunity_decision',
            'trace_id': _current_decision_trace(), 'profile': selected, 'source': choice,
            'price_cents': price, 'price_eligible': bool(decision[0]),
            'opportunity_price_cents': executor._get_settings().get('opportunity_price_cents'),
            'solar_eligible': values.get('eligible'), 'solar_surplus_kw': values.get('capacity_kw'),
            'max_charge_kw': values.get('max_kw'),
            'solar_full': getattr(boundary, 'full', None),
            'opportunity_generation': request.get('generation') if isinstance(request, dict) else None})
    except Exception:
        _LOGGER.exception('Failed to record shared opportunity decision')


def _shared_price_declined_current_purchase(executor, selected, mode):
    """A verified current Price zero removes eligibility, not just the pilot."""
    from .actions import _shared_opportunity_handover_adopted

    hass, entry = executor.hass, executor.config_entry
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    request = data.get('_shared_opportunity_request') or {}
    if request.get('profile') != selected or request.get('mode') != mode:
        return False
    params = _build_dynamic_charging_params(
        hass, executor._domain, entry, {**entry.data, **entry.options},
        owner_mode=mode, vehicle_vin=selected,
    )
    physical = params.get('vehicle_id')
    return bool(physical and _shared_opportunity_handover_adopted(
        hass, entry, physical, {**params, '_opportunity_generation': request.get('generation')},
        allow_zero=True, price_zero=True,
    ))


async def _yield_declined_price_to_running_solar(executor, selected, mode, price):
    """Stage a separate Solar allocation before stopping a solar-fed Price session.

    None: ordinary arbitration; False: the declined Price purchase must stop;
    True: an exact running lease is safely waiting or has transferred.
    """
    from .actions import _dynamic_ev_state, _get_tesla_live_status, _hold_smart_while_solar_pending
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import canonical_shared_loadpoint_id
    from .shared_opportunity import update_opportunity_request

    hass, entry = executor.hass, executor.config_entry
    data = hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    physical = canonical_shared_loadpoint_id(entry, selected) if selected else None
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    hold = runtime.get('_price_yield_solar_hold')
    if not hold and not _shared_price_declined_current_purchase(executor, selected, mode):
        return None
    if (not price or price <= 0 or not runtime.get('charging_started')
            or (runtime.get('params') or {}).get('owner_mode') != mode):
        return False
    _, candidate = await _shared_live_opportunity_decision(executor, selected, (False, '', mode), price)
    if not candidate or not candidate.get('eligible'):
        return False
    live = await _get_tesla_live_status(hass, entry)
    if (get_automation_import_price(data) != price
            or _dynamic_ev_state.get(entry.entry_id, {}).get(physical) is not runtime):
        return True  # Do not act on the obsolete result of the awaited read.
    if hold is None:
        facts = await _request_solar_takeover(executor, selected, candidate, price, prepare_only=True)
        if (not isinstance(facts, dict) or not _shared_price_declined_current_purchase(executor, selected, mode)
                or not _hold_smart_while_solar_pending(hass, entry, physical, live, candidate,
                    price_yield=True, proposed={**facts, 'decided_at': dt_util.now()})):
            return False
        update_opportunity_request(data, facts, dt_util.now())
        if not _hold_smart_while_solar_pending(hass, entry, physical, live, candidate, price_yield=True):
            return False
        data['optimization_coordinator']._schedule_settings_reoptimization()
        return True
    if not _hold_smart_while_solar_pending(hass, entry, physical, live, candidate, price_yield=True):
        return False
    await _request_solar_takeover(executor, selected, candidate, price)
    return True


async def _compare_discovered_price_solar(executor, data, selected, decision, price, candidate):
    """Stage one comparison without withdrawing the running Price grant."""
    from .actions import _dynamic_ev_state, _shared_opportunity_handover_adopted
    from .shared_loadpoint import canonical_shared_loadpoint_id
    from .shared_opportunity import update_opportunity_request

    entry = executor.config_entry
    core = data.get('optimization_coordinator')
    physical = canonical_shared_loadpoint_id(entry, selected) if selected else None
    if not physical or not getattr(core, '_enabled', False) or not decision[0] or price <= 0:
        return None
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    current = data.get('_shared_opportunity_request') or {}
    adopted = getattr(core, '_adopted_shared_opportunity', None) or {}
    snapshot = data.get('_shared_solar_rollover') or {}
    mode = (runtime.get('params') or {}).get('owner_mode')
    if mode != decision[2] or not runtime.get('charging_started') or runtime.get('pending_stop'):
        return None
    if (current.get('price_solar_discovery') and adopted.get('request') is current
            and current.get('profile') == selected and current.get('price_cents') == price):
        if adopted.get('winning_mode') == 'solar_surplus':
            if candidate and candidate.get('eligible') and _shared_opportunity_handover_adopted(
                executor.hass, entry, physical, {**candidate['params'], 'owner_mode': 'solar_surplus',
                                                 '_opportunity_generation': current['generation']},
            ):
                await _request_solar_takeover(executor, selected, candidate, price, economic_request=current)
                return False
        if adopted.get('winning_mode') == mode and _shared_opportunity_handover_adopted(
            executor.hass, entry, physical, {**runtime['params'], '_opportunity_generation': current['generation']},
        ):
            _refresh_running_economic_price(executor, selected, current)
            return current
    if (snapshot.get('price_solar_discovery') and snapshot.get('session_id') == runtime.get('session_id')
            and snapshot.get('prior_generation') == current.get('generation')
            and snapshot.get('price', {}).get('price_cents') == price
            and (dt_util.now() - snapshot['decided_at']).total_seconds() < 60):
        return current
    if snapshot.get('price_solar_discovery'):
        data.pop('_shared_solar_rollover', None)
    if runtime.get('_price_solar_probe') and adopted.get('request') is current:
        return current  # Keep charge authority unchanged until the tiny pulse is restored.
    observation = runtime.get('_price_solar_discovery_result')
    if (not observation or not candidate or not candidate.get('eligible')
            or adopted.get('request') is not current or current.get('mode') != mode
            or observation[0] == runtime.get('_price_solar_comparison_scope')):
        return None
    scope, measured, usable = observation
    schedule = getattr(core, '_current_schedule', None)
    slots = getattr(schedule, 'actions', ())
    now = dt_util.now()
    if (len(slots) < 2 or scope != (runtime.get('session_id'), candidate['selection_changed'], slots[0].timestamp, price)
            or not 0 <= (now - measured[0]).total_seconds() <= 60
            or not slots[0].timestamp <= now < slots[1].timestamp):
        return None
    facts = _publish_price_only_shared_opportunity(
        executor, selected, True, mode, price, solar_arbitrated=True, prepare_only=True)
    if not isinstance(facts, dict):
        return None
    solar_max = min(candidate['max_kw'], usable)
    if solar_max < candidate['min_kw']:
        return None
    solar = _economic_solar_terms({**candidate, 'max_kw': solar_max})
    policy = {**entry.data, **entry.options}.get('solar_opportunistic_policy', 'surplus')
    timing = facts.get('price_level_timing')
    solar_facts = None
    if timing == 'charge_now':
        solar_facts = await _request_solar_takeover(executor, selected, candidate, price, prepare_only=True)
        if not isinstance(solar_facts, dict) or data.get('_shared_opportunity_request') is not current:
            return None
        solar_facts = {**solar_facts, 'power_kw': solar_max, 'price_solar_discovery': True}
    elif timing != 'optimize_timing':
        return None
    pending = {'_shared_opportunity_request': None}
    staged, _ = update_opportunity_request(pending, {
        'price_solar_discovery': observation, 'price_solar_policy': policy,
        'price': {**facts, 'economic_solar': solar if timing == 'optimize_timing' else None,
                  'price_solar_discovery': True, 'price_solar_policy': policy},
        'solar': solar_facts,
        'prior_generation': current['generation'], 'physical': physical,
        'runtime_id': id(runtime), 'session_id': runtime['session_id'],
    }, now)
    runtime['_price_solar_comparison_scope'] = scope
    data['_shared_solar_rollover'] = staged
    core._schedule_settings_reoptimization()
    return current


async def _compare_running_solar_topup(executor, data, selected, decision, price, candidate):
    """Preserve a verified outgoing Solar grant while testing a paid top-up."""
    from .actions import _dynamic_ev_state, _shared_opportunity_handover_adopted
    from .ev_ownership import get_ev_ownership
    from .shared_opportunity import update_opportunity_request

    if not decision[0] or not candidate or not candidate.get('eligible'):
        return None
    entry, hass = executor.config_entry, executor.hass
    physical = candidate['params'].get('vehicle_id')
    core = data.get('optimization_coordinator')
    state = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    params = state.get('params') or {}
    if not (state.get('active') and state.get('charging_started') and not state.get('paused')
            and not state.get('pending_stop') and params.get('owner_mode') == 'solar_surplus'
            and state.get('active_profile_id') == selected and state.get('session_id')):
        return None
    request = data.get('_shared_opportunity_request') or {}
    adopted = getattr(core, '_adopted_shared_opportunity', None) or {}
    if request.get('solar_discovery_topup') and adopted.get('request') is request:
        return request if _shared_opportunity_handover_adopted(hass, entry, physical, {
            **params, 'owner_mode': decision[2], '_opportunity_generation': request['generation'],
        }) else False
    solar = {**params, '_opportunity_generation': request.get('generation')}
    _, lease = get_ev_ownership(hass, entry, physical)
    slots = getattr(getattr(core, '_current_schedule', None), 'actions', ())
    now = dt_util.now()
    if (not lease or lease.get('session_id') != state['session_id'] or len(slots) < 2
            or not adopted or adopted.get('request') is not request or request.get('mode') != 'solar_surplus'
            or not _shared_opportunity_handover_adopted(hass, entry, physical, solar)
            or not slots[0].timestamp <= now < slots[1].timestamp):
        return None
    if candidate.get('native_zero_export') is not True:
        return None
    if state.get('_zero_export_active_retest'):
        return False
    measurement = state.get('_running_solar_paid_shortfall')
    if measurement is None and {**entry.data, **entry.options}.get('price_level_timing', 'charge_now') == 'charge_now':
        measurement = state.get('_running_solar_paid_fallback')
    if (not measurement or measurement[0] is not request or measurement[1] != state['session_id']
            or not 0 <= (now - measurement[2][0]).total_seconds() <= 60):
        return False  # Inconclusive is not permission to displace running Solar.
    key = (state['session_id'], slots[0].timestamp)
    if state.get('_running_solar_paid_comparison') == key:
        return False
    facts = _publish_price_only_shared_opportunity(executor, selected, True, decision[2], price,
                                                  solar_arbitrated=True, prepare_only=True)
    if not isinstance(facts, dict) or facts['selection_changed'] != candidate['selection_changed']:
        return False
    solar_facts = {**request, 'power_kw': min(measurement[3], candidate['max_kw'])}
    policy = {**entry.data, **entry.options}.get('solar_opportunistic_policy', 'surplus')
    price_facts = {**facts, 'price_solar_discovery': True, 'price_solar_policy': policy,
                   'solar_discovery_topup': True, 'solar_session': state['session_id']}
    if facts['price_level_timing'] == 'optimize_timing':
        price_facts['economic_solar'] = _economic_solar_terms({**candidate, 'max_kw': solar_facts['power_kw']})
    staged, _ = update_opportunity_request({'_shared_opportunity_request': None}, {
        'running_solar_topup': measurement, 'price_solar_policy': policy,
        'solar': solar_facts, 'price': price_facts, 'physical': physical,
        'runtime_id': id(state), 'session_id': state['session_id'], 'prior_generation': request['generation'],
    }, now)
    state['_running_solar_paid_comparison'] = key
    data['_shared_solar_rollover'] = staged
    core._schedule_settings_reoptimization()
    return False


async def _select_shared_price_opportunity(executor, selected, decision, price):
    """Keep ordinary free-price handling separate from positive-price arbitration."""
    from ..solar_surplus_config import get_stored_solar_surplus_config
    from .ev_pricing import get_automation_import_price
    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile
    data = executor.hass.data.get(executor._domain, {}).get(executor.config_entry.entry_id, {})
    solar_enabled = get_stored_solar_surplus_config(data).get('enabled', False)
    entry = executor.config_entry
    options = {**entry.data, **entry.options}
    economic_pairing = (options.get('solar_opportunistic_policy') == 'economic'
                        and options.get('price_level_timing') == 'optimize_timing'
                        and getattr(data.get('optimization_coordinator'), '_enabled', False))
    try:
        positive = price is not None and math.isfinite(float(price)) and float(price) > 0
    except (TypeError, ValueError, OverflowError):
        positive = False
    if (not positive and price is not None and decision[0]
            and not getattr(data.get('optimization_coordinator'), '_enabled', False)):
        # Legacy, optimizer-disabled Price charging does not have an adopted
        # request. Replace parameters rather than weakening an in-flight write.
        from .actions import _dynamic_ev_state
        from .shared_loadpoint import canonical_shared_loadpoint_id
        try:
            current_price = get_automation_import_price(data)
            if (math.isfinite(float(price)) and float(price) <= 0
                    and current_price is not None and float(current_price) == float(price)
                    and selected is not None
                    and resolve_active_shared_profile(executor.hass, executor.config_entry) == selected):
                physical = canonical_shared_loadpoint_id(executor.config_entry, selected)
                runtime = (_dynamic_ev_state.get(executor.config_entry.entry_id, {}).get(physical, {})
                           if physical is not None else {})
                old_params = runtime.get('params') or {}
                if (runtime.get('active') and runtime.get('active_profile_id') == selected
                        and old_params.get('owner_mode') == decision[2]
                        and '_opportunity_generation' in old_params):
                    runtime['params'] = {k: v for k, v in old_params.items() if k != '_opportunity_generation'}
        except (TypeError, ValueError, OverflowError):
            pass
    if solar_enabled and positive and (decision[0] or economic_pairing):
        binding = binding_for_entry(entry)
        selector = executor.hass.states.get(binding.connected_vehicle_entity) if binding else None
        selection_changed = getattr(selector, 'last_changed', None)
        choice, candidate = await _shared_live_opportunity_decision(executor, selected, decision, price)
        outgoing = await _compare_running_solar_topup(executor, data, selected, decision, price, candidate)
        if outgoing is not None:
            return outgoing
        comparison = await _compare_discovered_price_solar(executor, data, selected, decision, price, candidate)
        if comparison is not None:
            return comparison
        if economic_pairing:
            # Both policies must refer to the same current tariff and selector
            # episode, including any await in Solar's read-only observation.
            selector = executor.hass.states.get(binding.connected_vehicle_entity) if binding else None
            if (not selected or selection_changed is None
                    or getattr(selector, 'last_changed', None) != selection_changed
                    or resolve_active_shared_profile(executor.hass, entry) != selected
                    or get_automation_import_price(data) != price):
                return False
            if candidate is None and decision[0]:
                # Unknown Solar evidence is not a denial of Price's own policy.
                choice = 'price_level'
        if choice == 'economic_pair' and candidate is not None:
            from .actions import _shared_economic_opportunity_mode
            from .shared_opportunity import update_opportunity_request

            facts = _publish_price_only_shared_opportunity(
                executor, selected, True, decision[2], price, solar_arbitrated=True, prepare_only=True)
            if not isinstance(facts, dict) or facts['selection_changed'] != candidate['selection_changed']:
                return False
            data.pop('_shared_solar_rollover', None)
            session = _solar_opportunity_session(executor, selected, candidate['params'].get('vehicle_id'))
            if session is not None:
                facts['solar_session'] = session
            request, changed = update_opportunity_request(
                data, {**facts, 'economic_solar': _economic_solar_terms(candidate)}, dt_util.now())
            if changed:
                data['optimization_coordinator']._schedule_settings_reoptimization()
            mode = _shared_economic_opportunity_mode(data, request)
            if mode == 'solar_surplus':
                await _request_solar_takeover(executor, selected, candidate, price, economic_request=request)
            elif mode == facts['mode']:
                _refresh_running_economic_price(executor, selected, request)
            _emit_shared_opportunity_decision(executor, selected, decision, price,
                'price_level' if mode == facts['mode'] else mode, candidate)
            return request if mode == facts['mode'] else False
        if (choice == 'solar_surplus' and candidate
                and await _stage_running_price_solar_rollover(executor, selected, decision, price, candidate)):
            _emit_shared_opportunity_decision(executor, selected, decision, price, 'price_level', candidate)
            return False
        data.pop('_shared_solar_rollover', None)
        if choice != 'price_level':
            _publish_price_only_shared_opportunity(executor, selected, False, decision[2], price)
            if choice == 'solar_surplus' and candidate:
                await _request_solar_takeover(executor, selected, candidate, price)
            _emit_shared_opportunity_decision(executor, selected, decision, price, choice, candidate)
            return False
        request = _publish_price_only_shared_opportunity(
            executor, selected, decision[0], decision[2], price, solar_arbitrated=True,
            solar_deferred_until=(candidate or {}).get('solar_deferred_until'))
        _refresh_running_economic_price(executor, selected, request)
        _emit_shared_opportunity_decision(executor, selected, decision, price, choice, candidate)
        return request
    data.pop('_shared_solar_rollover', None)
    request = _publish_price_only_shared_opportunity(executor, selected, decision[0], decision[2], price)
    _refresh_running_economic_price(executor, selected, request)
    return request


def _refresh_running_economic_price(executor, selected, request):
    """Roll an active same-mode session onto freshly adopted authority only."""
    if not isinstance(request, dict):
        return
    from .actions import _dynamic_ev_state, _shared_opportunity_handover_adopted
    from .shared_loadpoint import canonical_shared_loadpoint_id

    entry = executor.config_entry
    physical = canonical_shared_loadpoint_id(entry, selected)
    if not physical:
        return
    runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
    params = runtime.get('params') or {}
    data = executor.hass.data.get(executor._domain, {}).get(entry.entry_id, {})
    grant = getattr(data.get('optimization_coordinator'), '_adopted_shared_opportunity', None) or {}
    nonpositive = request.get('price_cents', math.inf) <= 0
    if (not nonpositive and not params.get('_shared_nonpositive_price_grant')
            and not params.get('_price_paid_hold')
            and not (grant.get('request') is request and grant.get('price_source_budget_kw') is not None)
            and request.get('price_level_timing') != 'optimize_timing'):
        return
    generation = request['generation']
    if (runtime.get('active') and not runtime.get('pending_stop')
            and runtime.get('active_profile_id') == selected and params.get('owner_mode') == request['mode']
            and params.get('_opportunity_generation') != generation):
        updated = {**params, '_opportunity_generation': generation, '_shared_nonpositive_price_grant': nonpositive}
        if nonpositive:
            adopted = _shared_opportunity_handover_adopted(executor.hass, entry, physical, updated, allow_zero=True)
        else:
            adopted = _shared_opportunity_handover_adopted(executor.hass, entry, physical, updated)
        if adopted:
            runtime['params'] = updated


def _build_dynamic_stop_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    opts: Mapping[str, Any],
    *,
    vehicle_vin: Optional[str] = None,
    stop_untracked: bool = False,
    reason: Optional[str] = None,
) -> dict:
    """Build dynamic EV stop params consistently for all coordinated modes."""
    vehicle_charger_params = _get_vehicle_charger_params(
        hass,
        domain,
        config_entry,
        vehicle_vin,
    )
    configured_vehicle_id = vehicle_charger_params.pop("_configured_vehicle_id", None)
    configured_charger_type = _configured_charger_type(opts)
    vehicle_charger_params, configured_vehicle_id, stored_charger_type = (
        _drop_stale_charger_backend(
            hass,
            opts,
            vehicle_charger_params,
            configured_vehicle_id,
            vehicle_vin,
        )
    )
    charger_type = stored_charger_type or configured_charger_type

    params = {
        **vehicle_charger_params,
        "charger_type": charger_type,
    }
    if stop_untracked:
        params["stop_untracked"] = True
    if reason:
        params["stop_reason"] = reason
    if charger_type == "generic":
        params["vehicle_id"] = vehicle_vin or configured_vehicle_id
    params = _with_configured_charger_entities(hass, params, opts, charger_type)
    loadpoint_id = _resolve_dynamic_loadpoint_id(
        charger_type,
        vehicle_vin,
        params,
        configured_vehicle_id,
        config_entry=config_entry,
    )
    params["vehicle_id"] = loadpoint_id
    params["vehicle_vin"] = loadpoint_id
    from .shared_loadpoint import resolve_shared_loadpoint_command

    resolved = resolve_shared_loadpoint_command(
        hass,
        config_entry,
        vehicle_vin or configured_vehicle_id,
        params,
    )
    return resolved or {}


async def _resolve_unspecified_tesla_start_vin(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str],
) -> Optional[str]:
    """Resolve a default Tesla start to one physical home loadpoint.

    Discovery exposes a Fleet row and a BLE row for the same car in BOTH
    mode. Coalesce explicitly paired aliases before counting candidates so a
    single Fleet vehicle does not become spuriously ambiguous.  Unpaired BLE
    rows remain independent loadpoints and therefore keep the fail-closed
    behaviour when more than one physical vehicle is plugged in.
    """
    if vehicle_vin:
        return vehicle_vin

    try:
        vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    except Exception as err:
        _LOGGER.debug("Tesla start VIN discovery unavailable: %s", err)
        return None

    fleet_vins: list[str] = []
    for vehicle in vehicles or []:
        candidate = str(vehicle.get("vin") or vehicle.get("vehicle_id") or "").strip()
        if candidate and not candidate.startswith("ble_"):
            fleet_vins.append(candidate)
    opts = {**config_entry.data, **config_entry.options}
    resolved_prefixes = _configured_ble_prefixes(
        config_entry,
        None,
        hass=hass,
    )
    paired_ble_to_fleet = {
        f"ble_{prefix}": fleet_vin
        for fleet_vin in fleet_vins
        if (
            prefix := vehicle_ble_prefix(
                opts,
                fleet_vin,
                fleet_vins,
                resolved_prefixes,
            )
        )
    }

    # Keep rows grouped by physical loadpoint before querying plug state.  If
    # either a Fleet row or its paired BLE alias reports plugged-in, that
    # physical loadpoint is a candidate exactly once.
    grouped_rows: dict[str, list[str]] = {}
    for vehicle in vehicles or []:
        vin = str(vehicle.get("vin") or vehicle.get("vehicle_id") or "").strip()
        if not vin:
            continue
        physical_id = paired_ble_to_fleet.get(vin, vin)
        grouped_rows.setdefault(physical_id, []).append(vin)

    candidates: list[str] = []
    for physical_id, row_vins in grouped_rows.items():
        for vin in row_vins:
            try:
                location = await get_ev_location(hass, config_entry, vehicle_vin=vin)
                if location not in ("home", "unknown"):
                    continue
                if await is_ev_plugged_in(hass, config_entry, vehicle_vin=vin):
                    candidates.append(physical_id)
                    break
            except Exception as err:
                _LOGGER.debug("Tesla start VIN check failed for %s: %s", vin[:8], err)

    candidates = list(dict.fromkeys(candidates))

    if len(candidates) == 1:
        _LOGGER.debug(
            "Tesla coordinated start resolved default loadpoint to %s",
            candidates[0][:8],
        )
        return candidates[0]
    if len(candidates) > 1:
        _LOGGER.debug(
            "Tesla coordinated start found multiple plugged-in vehicles; keeping default loadpoint"
        )
    return None


async def _start_coordinated_charging(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    *,
    owner_mode: str,
    reason: str,
    vehicle_vin: Optional[str] = None,
    no_grid_import: bool = False,
    allow_ownership_takeover: bool = False,
    cooldown_state: Optional[Any] = None,
    require_physical_start_confirmation: bool = False,
    opportunity_generation: Optional[str] = None,
    price_preserve_prestart: Optional[dict] = None,
    scheduled_start_ready: Callable[[], bool] | None = None,
    log_prefix: str = "EV charging",
) -> bool:
    """Start charging through the configured dynamic charger action."""
    opts = {**config_entry.data, **config_entry.options}
    resolved_vehicle_vin = vehicle_vin
    if _configured_charger_type(opts) == "tesla":
        resolved_vehicle_vin = await _resolve_unspecified_tesla_start_vin(
            hass,
            config_entry,
            vehicle_vin,
        )
        if resolved_vehicle_vin is None:
            _LOGGER.info(
                "%s start blocked: Tesla default loadpoint is not uniquely resolved",
                log_prefix,
            )
            return False
    params = _build_dynamic_charging_params(
        hass,
        domain,
        config_entry,
        opts,
        owner_mode=owner_mode,
        vehicle_vin=resolved_vehicle_vin,
        no_grid_import=no_grid_import,
        allow_ownership_takeover=allow_ownership_takeover,
    )
    if not params:
        _LOGGER.info(
            "%s start blocked: no selected shared logical EV profile",
            log_prefix,
        )
        return False
    if opportunity_generation is not None:
        params["_opportunity_generation"] = opportunity_generation
    charger_type = params.get("charger_type", _configured_charger_type(opts))
    confirm_tesla_start = (
        require_physical_start_confirmation and charger_type == "tesla"
    )
    confirm_generic_start = (
        require_physical_start_confirmation and charger_type == "generic"
    )
    if confirm_tesla_start or confirm_generic_start:
        params["require_physical_start_confirmation"] = True
    loadpoint_id = params.get("vehicle_id") or vehicle_vin
    try:
        from .ev_ownership import can_claim_ev_ownership, record_ev_command

        if params.get("shared_loadpoint_binding"):
            from .actions import is_shared_stop_fenced
            from .ev_ownership import (
                EXTERNAL_CONTROL_POLICY_YIELD,
                get_ev_ownership,
                get_external_control_policy,
            )
            from .external_session_reconciler import is_fresh_external_shared_observation

            # Check before can_claim: an override claim can release an external
            # lease, whereas a pending shared Stop must retain it until settlement.
            if is_shared_stop_fenced(hass, config_entry, loadpoint_id):
                return False
            profile = params.get("active_logical_vehicle_id")
            if (
                profile
                and get_external_control_policy(hass, config_entry, profile) == EXTERNAL_CONTROL_POLICY_YIELD
            ):
                entry_data = hass.data.get(domain, {}).get(config_entry.entry_id, {})
                _, lease = get_ev_ownership(hass, config_entry, loadpoint_id)
                if (
                    lease and lease.get("owner") == "external" and lease.get("active_profile_id") == profile
                ) or is_fresh_external_shared_observation(
                    entry_data.get("_shared_loadpoint_cycle_context"), loadpoint_id, profile,
                    datetime.now(timezone.utc),
                ):
                    # Leave attribution to the selected-loadpoint resolver. A
                    # Scheduled/Price-Level decision is not a manual takeover.
                    return False

        can_claim, _lease_id, _lease, blocked_reason = can_claim_ev_ownership(
            hass,
            config_entry,
            loadpoint_id,
            owner_mode=owner_mode,
            allow_takeover=allow_ownership_takeover,
        )
        if not can_claim:
            record_ev_command(
                hass,
                config_entry,
                loadpoint_id,
                command=f"start_{owner_mode}",
                success=False,
                reason=blocked_reason,
            )
            _LOGGER.info(
                "%s start blocked for %s: %s",
                log_prefix,
                loadpoint_id,
                blocked_reason,
            )
            return False
    except Exception as err:
        _LOGGER.debug("EV ownership start guard failed for %s: %s", loadpoint_id, err)
        return False

    if (
        charger_type == "zaptec"
        and cooldown_state is not None
        and time.time() < getattr(cooldown_state, "start_cooldown_until", 0.0)
    ):
        remaining = getattr(cooldown_state, "start_cooldown_until", 0.0) - time.time()
        _LOGGER.debug("Zaptec start in cooldown (%.0fs remaining)", remaining)
        return False

    if (
        confirm_tesla_start
        and cooldown_state is not None
        and time.time() < getattr(cooldown_state, "start_cooldown_until", 0.0)
    ):
        remaining = getattr(cooldown_state, "start_cooldown_until", 0.0) - time.time()
        _LOGGER.debug("Tesla physical start retry in cooldown (%.0fs remaining)", remaining)
        return False

    from .actions import _action_start_ev_charging_dynamic

    try:
        if scheduled_start_ready is not None:
            params["_scheduled_start_ready"] = scheduled_start_ready
        if price_preserve_prestart is not None:
            from .actions import _shared_opportunity_handover_adopted, _shared_smart_intent

            def authorized() -> bool:
                if not price_preserve_prestart["authorized"]():
                    return False
                if params.get("shared_loadpoint_binding") and (
                    _shared_smart_intent(hass, config_entry, loadpoint_id, params) is True
                    or (opportunity_generation is not None and not _shared_opportunity_handover_adopted(
                        hass, config_entry, loadpoint_id, params,
                    ))
                ):
                    return False
                return can_claim_ev_ownership(
                    hass, config_entry, loadpoint_id, owner_mode=owner_mode,
                    allow_takeover=allow_ownership_takeover,
                )[0]

            async def prepare() -> bool:
                price_preserve_prestart["waiting"] = True
                ok = await price_preserve_prestart["optimizer"].prepare_price_ev_preserve(
                    price_preserve_prestart, authorized,
                )
                price_preserve_prestart["waiting"] = not ok
                return ok

            if not authorized():
                return False
            params["_price_preserve_authorized"] = authorized
            params["_price_preserve_prepare"] = prepare
            params["_price_preserve_ready"] = lambda: price_preserve_prestart.get("ready", lambda: False)()
            params["_price_paid_hold"] = price_preserve_prestart.get("paid_topup", False)
        success = await _action_start_ev_charging_dynamic(
            hass,
            config_entry,
            params,
            context=None,
        )
        if success and charger_type == "zaptec" and cooldown_state is not None:
            cooldown_state.consecutive_start_failures = 0
            cooldown_state.start_cooldown_until = 0.0
            cooldown_state.start_retry_reason = ""
            if hasattr(cooldown_state, "managed_by_powersync"):
                cooldown_state.managed_by_powersync = False
        if success and confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures = 0
            cooldown_state.start_cooldown_until = 0.0
            cooldown_state.start_retry_reason = ""
        elif not success and confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures += 1
            cooldown_state.start_retry_reason = (
                "Tesla physical start was not confirmed"
            )
            retry_delay = min(
                PRICE_LEVEL_START_RETRY_BASE_SECONDS
                * (
                    2
                    ** min(
                        5,
                        max(0, cooldown_state.consecutive_start_failures - 1),
                    )
                ),
                PRICE_LEVEL_START_RETRY_MAX_SECONDS,
            )
            cooldown_state.start_cooldown_until = time.time() + retry_delay
            _LOGGER.warning(
                "%s: Tesla physical start was not confirmed; retrying in %ds",
                log_prefix,
                retry_delay,
            )
        return success
    except Exception as err:
        if confirm_tesla_start and cooldown_state is not None:
            cooldown_state.consecutive_start_failures += 1
            cooldown_state.start_retry_reason = (
                "Tesla physical start was not confirmed"
            )
            retry_delay = min(
                PRICE_LEVEL_START_RETRY_BASE_SECONDS
                * (
                    2
                    ** min(
                        5,
                        max(0, cooldown_state.consecutive_start_failures - 1),
                    )
                ),
                PRICE_LEVEL_START_RETRY_MAX_SECONDS,
            )
            cooldown_state.start_cooldown_until = time.time() + retry_delay
        if charger_type == "zaptec" and cooldown_state is not None:
            cooldown_state.consecutive_start_failures += 1
            if cooldown_state.consecutive_start_failures >= 3:
                cooldown_state.start_cooldown_until = time.time() + 300
                _LOGGER.warning(
                    "Zaptec start failed %d times, cooling down 5min: %s",
                    cooldown_state.consecutive_start_failures,
                    err,
                )
                return False
        _LOGGER.error("%s: Error starting: %s", log_prefix, err)
        return False


async def _stop_coordinated_charging(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    *,
    expected_owner_mode: str,
    reason: str,
    vehicle_vin: Optional[str] = None,
    command: str = "stop",
    stop_untracked: bool = False,
    cooldown_state: Optional[Any] = None,
    log_prefix: str = "EV charging",
    stop_episode_report: Optional[dict] = None,
) -> bool:
    """Stop charging through the configured dynamic charger action."""
    opts = {**config_entry.data, **config_entry.options}
    params = _build_dynamic_stop_params(
        hass,
        domain,
        config_entry,
        opts,
        vehicle_vin=vehicle_vin,
        stop_untracked=stop_untracked,
        reason=reason,
    )
    if not params:
        _LOGGER.info(
            "%s stop blocked: no selected shared logical EV profile",
            log_prefix,
        )
        return False
    params["owner_mode"] = expected_owner_mode
    if stop_episode_report is not None:
        params["_stop_episode_report"] = stop_episode_report
    charger_type = params.get("charger_type", _configured_charger_type(opts))
    loadpoint_id = params.get("vehicle_id") or params.get("vehicle_vin")
    if charger_type == "zaptec":
        if cooldown_state is not None and time.time() < getattr(cooldown_state, "stop_cooldown_until", 0.0):
            remaining = getattr(cooldown_state, "stop_cooldown_until", 0.0) - time.time()
            _LOGGER.debug("Zaptec stop in cooldown (%.0fs remaining)", remaining)
            return False

    if not _can_stop_loadpoint_for_mode(
        hass,
        config_entry,
        loadpoint_id,
        expected_owner_mode=expected_owner_mode,
        command=command,
        allow_unowned=stop_untracked,
        allow_no_owner=not stop_untracked,
    ):
        return False

    from .actions import _action_stop_ev_charging_dynamic
    from .ev_ownership import owner_family

    # A lease without a runtime still needs the direct shared stop transaction:
    # dynamic stop otherwise either skips it or dispatches an untracked write
    # without creating the pending fence. Ownership alone is not a stop trigger;
    # this helper is reached only after the mode's ordinary stop decision.
    profile = params.get("active_logical_vehicle_id")
    lease_only_shared = False
    if params.get("shared_loadpoint_binding") and profile:
        from .actions import _dynamic_ev_state
        lease_only_shared = (
            loadpoint_id not in _dynamic_ev_state.get(config_entry.entry_id, {})
            and _matching_shared_mode_owner(hass, config_entry, profile, owner_family(expected_owner_mode))
        )
    if lease_only_shared:
        from .ev_ownership import get_ev_ownership
        lease = get_ev_ownership(hass, config_entry, loadpoint_id)[1]
        if lease is None:
            return False
        params["_expected_shared_stop_lease"] = lease
        params["_expected_shared_stop_identity"] = {key: lease.get(key) for key in (
            "owner", "owner_mode", "session_id", "active_profile_id", "started_at", "resolver_stop_lease_token"
        )}

    try:
        if lease_only_shared:
            from .actions import _action_stop_ev_charging
            success = await _action_stop_ev_charging(hass, config_entry, params)
        else:
            if charger_type in ("generic", "sigenergy"):
                params["_coordinated_stop_command"] = command
            success = await _action_stop_ev_charging_dynamic(hass, config_entry, params)
        if success and charger_type == "zaptec" and cooldown_state is not None:
            cooldown_state.consecutive_stop_failures = 0
            cooldown_state.stop_cooldown_until = 0.0
            if hasattr(cooldown_state, "managed_by_powersync"):
                cooldown_state.managed_by_powersync = True
        return success
    except Exception as err:
        if charger_type == "zaptec" and cooldown_state is not None:
            cooldown_state.consecutive_stop_failures += 1
            if cooldown_state.consecutive_stop_failures >= 3:
                cooldown_state.stop_cooldown_until = time.time() + 300
                _LOGGER.warning(
                    "Zaptec stop failed %d times, cooling down 5min: %s",
                    cooldown_state.consecutive_stop_failures,
                    err,
                )
                return False
        _LOGGER.error("%s: Error stopping: %s", log_prefix, err)
        return False


def _get_vehicle_charger_params(
    hass: "HomeAssistant",
    domain: str,
    config_entry: "ConfigEntry",
    vehicle_vin: Optional[str] = None,
) -> dict:
    """Get per-vehicle charger params from vehicle_charging_configs or AutoScheduleSettings.

    Looks up charger settings (min/max amps, voltage, phases) for a specific vehicle,
    falling back to the first available config or defaults.

    Priority: vehicle_charging_configs (source of truth from app) > AutoScheduleSettings > defaults
    """
    defaults = {"min_charge_amps": 5, "max_charge_amps": 32, "voltage": 230, "phases": 1}

    # Try vehicle_charging_configs first (source of truth — app writes charger params here)
    try:
        entry_data = hass.data.get(domain, {}).get(config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        if store:
            stored_data = getattr(store, '_data', {}) or {}
            configs = _safe_vehicle_charging_configs(
                config_entry,
                stored_data.get("vehicle_charging_configs", []),
            )
            for vc in configs:
                if vehicle_vin and _vehicle_config_matches(vehicle_vin, vc.get("vehicle_id")):
                    params = {
                        "_configured_vehicle_id": vc.get("vehicle_id"),
                        "min_charge_amps": _vehicle_config_value(
                            vc, "min_charge_amps", "min_amps", 5
                        ),
                        "max_charge_amps": _vehicle_config_value(
                            vc, "max_charge_amps", "max_amps", 32
                        ),
                        "voltage": vc.get("voltage", 230),
                        "phases": vc.get("phases", 1),
                    }
                    for key in (
                        "charger_type",
                        "charger_switch_entity",
                        "charger_amps_entity",
                        "charger_status_entity",
                        "charger_power_entity",
                        "ocpp_charger_id",
                        "sigenergy_charger_host",
                        "sigenergy_charger_port",
                        "sigenergy_charger_slave_id",
                        "sigenergy_charger_type",
                        "sigenergy_charger_charge_power_limit_entity",
                        "sigenergy_charger_discharge_power_limit_entity",
                        "pre_charge_wake_entity",
                        "pre_charge_wake_duration_seconds",
                        "pre_charge_wake_on_service",
                        "pre_charge_wake_off_service",
                        "pre_charge_wake_on_service_data",
                        "pre_charge_wake_off_service_data",
                    ):
                        if vc.get(key) is not None:
                            params[key] = vc.get(key)
                    return params
            # A selected shared logical profile must never inherit another
            # profile's app-owned limits just because it appears first. Runtime
            # command identity is physical, but profile settings remain logical.
            from .shared_loadpoint import (
                PROFILE_A_ID,
                PROFILE_B_ID,
                binding_for_entry,
            )
            if (
                vehicle_vin in (PROFILE_A_ID, PROFILE_B_ID)
                and binding_for_entry(config_entry) is not None
            ):
                return defaults
            # No VIN match — use first config
            if configs:
                vc = configs[0]
                params = {
                    "_configured_vehicle_id": vc.get("vehicle_id"),
                    "min_charge_amps": _vehicle_config_value(
                        vc, "min_charge_amps", "min_amps", 5
                    ),
                    "max_charge_amps": _vehicle_config_value(
                        vc, "max_charge_amps", "max_amps", 32
                    ),
                    "voltage": vc.get("voltage", 230),
                    "phases": vc.get("phases", 1),
                }
                for key in (
                    "charger_type",
                    "charger_switch_entity",
                    "charger_amps_entity",
                    "charger_status_entity",
                    "charger_power_entity",
                    "ocpp_charger_id",
                    "sigenergy_charger_host",
                    "sigenergy_charger_port",
                    "sigenergy_charger_slave_id",
                    "sigenergy_charger_type",
                    "sigenergy_charger_charge_power_limit_entity",
                    "sigenergy_charger_discharge_power_limit_entity",
                    "pre_charge_wake_entity",
                    "pre_charge_wake_duration_seconds",
                    "pre_charge_wake_on_service",
                    "pre_charge_wake_off_service",
                    "pre_charge_wake_on_service_data",
                    "pre_charge_wake_off_service_data",
                ):
                    if vc.get(key) is not None:
                        params[key] = vc.get(key)
                return params
    except Exception:
        pass

    # Fallback: try AutoScheduleSettings
    try:
        exec_instance = get_auto_schedule_executor()
        if exec_instance:
            if vehicle_vin:
                for vid, settings in exec_instance._settings.items():
                    if _vehicle_config_matches(vehicle_vin, vid):
                        return {
                            "_configured_vehicle_id": vid,
                            "min_charge_amps": settings.min_charge_amps,
                            "max_charge_amps": settings.max_charge_amps,
                            "voltage": settings.voltage,
                            "phases": settings.phases,
                            "charger_type": settings.charger_type,
                            "charger_switch_entity": settings.charger_switch_entity,
                            "charger_amps_entity": settings.charger_amps_entity,
                            "charger_status_entity": settings.charger_status_entity,
                            "ocpp_charger_id": settings.ocpp_charger_id,
                            "pre_charge_wake_entity": settings.pre_charge_wake_entity,
                            "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
                            "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
                            "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
                            "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
                            "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
                        }
            # No VIN match — use first available settings
            for vid, settings in exec_instance._settings.items():
                return {
                    "_configured_vehicle_id": vid,
                    "min_charge_amps": settings.min_charge_amps,
                    "max_charge_amps": settings.max_charge_amps,
                    "voltage": settings.voltage,
                    "phases": settings.phases,
                    "charger_type": settings.charger_type,
                    "charger_switch_entity": settings.charger_switch_entity,
                    "charger_amps_entity": settings.charger_amps_entity,
                    "charger_status_entity": settings.charger_status_entity,
                    "ocpp_charger_id": settings.ocpp_charger_id,
                    "pre_charge_wake_entity": settings.pre_charge_wake_entity,
                    "pre_charge_wake_duration_seconds": settings.pre_charge_wake_duration_seconds,
                    "pre_charge_wake_on_service": settings.pre_charge_wake_on_service,
                    "pre_charge_wake_off_service": settings.pre_charge_wake_off_service,
                    "pre_charge_wake_on_service_data": settings.pre_charge_wake_on_service_data,
                    "pre_charge_wake_off_service_data": settings.pre_charge_wake_off_service_data,
                }
    except Exception:
        pass

    return defaults


def _get_optimizer_battery_params(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
    *,
    include_target: bool = False,
) -> dict:
    """Get battery charge/discharge specs from the optimizer coordinator.

    Returns battery capability params derived from the optimizer's auto-detected
    or manually-configured battery specs.
    Falls back to empty dict if the optimizer isn't available.
    """
    try:
        from ..const import DOMAIN
        entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
        opt_coordinator = entry_data.get("optimization_coordinator")
        if opt_coordinator and hasattr(opt_coordinator, '_config'):
            max_charge_kw = opt_coordinator._config.max_charge_w / 1000.0
            max_discharge_kw = opt_coordinator._config.max_discharge_w / 1000.0
            params = {}
            if max_charge_kw > 0 and max_discharge_kw > 0:
                params = {
                    "max_inverter_kw": max_discharge_kw,
                    "max_battery_charge_rate_kw": max_charge_kw,
                }
                if include_target:
                    params["target_battery_charge_kw"] = max_charge_kw
            return params
    except Exception:
        pass

    return {}


def _generic_charger_charge_state(
    hass: "HomeAssistant", params: Mapping[str, Any],
) -> bool | None:
    """Read fresh charging/stopped evidence without treating missing data as stopped."""
    from .ocpp_status import normalize_ocpp_status

    stopped = False
    for key in ("charger_status_entity", "charger_power_entity"):
        entity_id = params.get(key)
        entity = hass.states.get(entity_id) if entity_id else None
        if entity is None or not is_current_ev_power_observation(
            getattr(entity, "last_reported", None)
            or getattr(entity, "last_updated", None)
            or getattr(entity, "last_changed", None)
        ):
            continue
        if key == "charger_status_entity":
            status = normalize_ocpp_status(entity.state)
            if status == "charging":
                return True
            if status in {
                "connected", "complete", "completed", "finishing", "stopped",
                "suspendedev", "suspendedevse", "available", "disconnected", "idle",
            }:
                stopped = True
        else:
            power_w = _state_power_w(entity)
            if power_w is not None and math.isfinite(power_w) and power_w >= 0:
                if power_w > 50:
                    return True
                stopped = True
    return False if stopped else None


def _has_current_disconnected_sigenergy_evac(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
) -> bool:
    """Require fresh, explicit EVAC disconnection before releasing a battery hold."""
    entry_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id, {})
    observed = entry_data.get("observed_sigenergy_charger_state")
    if not is_current_ev_power_observation(
        entry_data.get("observed_sigenergy_charger_state_at")
    ):
        return False
    return _is_disconnected_sigenergy_evac(observed)


def _is_disconnected_sigenergy_evac(observed: Any) -> bool:
    """Require an explicit, nonfault EVAC disconnect and zero power."""
    try:
        power_kw = float(getattr(observed, "power_kw", None))
    except (TypeError, ValueError):
        return False
    return (
        getattr(observed, "charger_type", None) == "evac"
        and getattr(observed, "status", None) == "a1_a2"
        and getattr(observed, "is_connected", None) is False
        and getattr(observed, "is_charging", None) is False
        and getattr(observed, "is_discharging", None) is False
        and math.isfinite(power_kw)
        and abs(power_kw) <= 0.05
    )


def _observe_price_decision(function):
    """Record each completed Price-Level policy return, including early exits."""
    from functools import wraps

    @wraps(function)
    async def wrapped(self, *args, **kwargs):
        result = await function(self, *args, **kwargs)
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                reason = result[1]
                code = ('price_level_disabled' if reason == 'Price-level charging is disabled' else
                        'demand_window' if reason.startswith('In demand peak period') else
                        'unplugged' if reason == 'Vehicle not plugged in' else
                        'away' if reason.startswith('Vehicle not at home') else
                        'home_battery_low' if reason.startswith('Home battery ') else
                        'price_policy')
                price = kwargs.get('current_price_cents', args[-1] if args else None)
                profile = kwargs.get('vehicle_vin', args[0] if len(args) > 1 else None)
                observer.emit('ev', {'event': 'price_level_result', 'reason': code,
                    'price_cents': price, 'profile': profile, 'should_charge': result[0],
                    'owner_mode': result[2]})
        except Exception:
            pass
        return result
    return wrapped


class PriceLevelChargingExecutor:
    """
    Executes price-level charging based on current price thresholds.

    Two modes:
    - Recovery: Below recovery_soc, charge when price <= recovery_price_cents
    - Opportunity: Above recovery_soc, charge when price <= opportunity_price_cents
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._state = PriceLevelChargingState()  # Legacy single-vehicle state
        self._vehicle_states: Dict[str, PriceLevelChargingState] = {}  # Per-VIN state tracking
        self._preserve_home_battery_active = False
        self._missing_soc_notified: set[str] = set()

    def _optimize_price_level_timing(self) -> bool:
        return self.config_entry.options.get(
            "price_level_timing", self.config_entry.data.get("price_level_timing"),
        ) == "optimize_timing"

    async def _paid_start_soc_gate(self, decision, price, soc, state, vehicle_id=None):
        """Keep missing EV telemetry from turning Optimize timing into Charge now."""
        key = vehicle_id or "default"
        valid_soc = isinstance(soc, (int, float)) and not isinstance(soc, bool) and 0 <= soc <= 100
        optimize_timing = self._optimize_price_level_timing()
        pending_stop = state.pending_shared_stop or {}
        continuing = state.is_charging and pending_stop.get("settled_observation") is None
        block = bool(optimize_timing and not continuing and not valid_soc
                     and decision.should_charge and price is not None and price > 0)
        create = block and key not in self._missing_soc_notified
        dismiss = key in self._missing_soc_notified and (valid_soc or not optimize_timing)
        if create or dismiss:
            import hashlib

            key_hash = hashlib.sha256(key.encode()).hexdigest()[:16]
            notification_id = f"power_sync_ev_soc_{self.config_entry.entry_id}_{key_hash}"
            data = {"notification_id": notification_id}
            if create:
                self._missing_soc_notified.add(key)
                data.update(title="PowerSync: EV SoC is unavailable",
                            message="Price-Level Optimize timing is waiting for a usable EV "
                                    "battery level before starting paid charging. Check the EV "
                                    "battery level sensor for the connected vehicle.")
            else:
                self._missing_soc_notified.discard(key)
            try:
                await self.hass.services.async_call(
                    "persistent_notification", "create" if create else "dismiss", data,
                    blocking=True,
                )
            except Exception:
                if create:
                    self._missing_soc_notified.discard(key)
                else:
                    self._missing_soc_notified.add(key)
                _LOGGER.warning("Could not update EV SoC notification", exc_info=True)
        if block:
            return PriceLevelPolicyDecision(False, "EV SoC is unavailable; Optimize timing is waiting")
        return decision

    def _get_settings(self) -> dict:
        """Get price-level charging settings from store."""
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        stored = (getattr(store, "_data", None) or {}).get("price_level_charging")
        settings = charging_mode_settings("price_level_charging", stored)
        settings.setdefault("min_battery_to_start", 20)
        return settings

    async def _get_home_battery_soc(self) -> Optional[float]:
        """Get home battery (Powerwall/Sigenergy/Sungrow) state of charge.

        Returns the battery percentage from the active battery coordinator or
        other sources.
        """
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})

        def _valid_soc(value: Any) -> Optional[float]:
            if isinstance(value, bool):
                return None
            try:
                soc = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(soc) or not 0 <= soc <= 100:
                return None
            return soc

        # Setup selects the active battery coordinator for the configured
        # topology, including native Sigenergy Modbus. Keep Tesla as a legacy
        # fallback for entries created before that active key existed.
        for coordinator_key in ("battery_energy_coordinator", "tesla_coordinator"):
            coordinator = entry_data.get(coordinator_key)
            data = getattr(coordinator, "data", None) if coordinator else None
            if (not isinstance(data, Mapping) or data.get("telemetry_ready") is False
                    or getattr(coordinator, "last_update_success", None) is False):
                continue
            battery_level = _valid_soc(data.get("battery_level"))
            if battery_level is not None:
                return battery_level

        # Fallback: Try to find battery level from common entity patterns
        entity_patterns = [
            "sensor.powerwall_charge",
            "sensor.powerwall_battery_remaining",
            "sensor.sigenergy_battery_soc",
            "sensor.sungrow_battery_soc",
        ]

        for pattern in entity_patterns:
            # Check for entities matching the pattern
            for entity_id in self.hass.states.async_entity_ids("sensor"):
                if pattern.replace("*", "") in entity_id.lower() or entity_id == pattern:
                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unknown", "unavailable"):
                        battery_level = _valid_soc(state.state)
                        if battery_level is not None:
                            return battery_level

        return None

    async def _home_battery_floor_refusal(
        self, minimum: float, vehicle_id: str | None = None,
        availability: _RunningAvailabilityCheck | None = None,
    ) -> str | None:
        """Refuse a supported new start without battery-floor evidence."""
        if minimum <= 0:
            return None
        reading = await self._get_home_battery_soc()
        if reading is not None:
            return f"Home battery {reading:.0f}% < {minimum}% minimum" if reading < minimum else None

        opts = {**self.config_entry.data, **self.config_entry.options}
        backend = _configured_charger_type(opts)
        if backend not in {"generic", "sigenergy"} or (
            backend == "sigenergy" and str(opts.get("sigenergy_charger_type") or "evac").lower() != "evac"
        ):
            return None
        if vehicle_id not in (None, "generic_ev", "sigenergy_charger", "shared_ev_profile_a", "shared_ev_profile_b"):
            return None
        if availability is not None and availability.still_running():
            # Return through the exact-session hold path after the other price
            # and demand checks. No fresh start/opportunity or source switch.
            availability.reason = availability.reason or "Home battery level unavailable; continuing the verified running charge"
            return None
        return f"Home battery level unknown; waiting to check the {minimum:g}% minimum"

    async def _get_ev_soc(self, vehicle_vin: Optional[str] = None) -> Optional[int]:
        """Get EV's current state of charge from HA entities.

        Searches for battery level sensors from various Tesla integrations:
        - Teslemetry (sensor.*_battery_level)
        - Tesla Custom Integration
        - Tesla BLE

        Args:
            vehicle_vin: Optional VIN to check specific vehicle. If None, returns
                         SoC of first vehicle found (backward compatible).
        """
        from ..const import (
            CONF_GENERIC_CHARGER_ENABLED,
        )
        from .generic_charger_soc import resolve_generic_charger_soc, resolve_standalone_evac_soc
        from .shared_loadpoint import (
            PROFILE_A_ID, PROFILE_B_ID, resolve_shared_profile_soc,
        )
        from homeassistant.helpers import entity_registry as er, device_registry as dr

        shared, selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if shared and vehicle_vin in (
            None, "_default", "generic_ev", "sigenergy_charger", "ev",
            PROFILE_A_ID, PROFILE_B_ID,
        ):
            profile_id = vehicle_vin if vehicle_vin in (PROFILE_A_ID, PROFILE_B_ID) else selected
            sample = (
                resolve_shared_profile_soc(self.hass, self.config_entry, profile_id)
                if profile_id else None
            )
            # Never inherit a sibling's or the retired charger's SoC.
            return int(sample.value) if sample is not None else None

        ev_soc = resolve_standalone_evac_soc(self.hass, self.config_entry, vehicle_vin)
        if ev_soc is not None:
            return int(ev_soc)

        config_entries = getattr(self.hass, "config_entries", None)
        if vehicle_vin in (None, "_default", "generic_ev", "ev") and config_entries:
            for entry in config_entries.async_entries(self._domain):
                opts = {**entry.data, **entry.options}
                if not opts.get(CONF_GENERIC_CHARGER_ENABLED):
                    continue
                generic_soc = resolve_generic_charger_soc(self.hass, opts)
                if generic_soc is not None:
                    return int(generic_soc)
                break

        # ESPHome Tesla BLE bridges are not Tesla-domain devices in Home
        # Assistant's registry, so a BLE vehicle id must be resolved directly
        # to its configured charge-level entity before the registry searches.
        if vehicle_vin and vehicle_vin.startswith("ble_"):
            ble_prefix = vehicle_vin[4:]
            ble_state = get_tesla_ble_battery_state(self.hass, ble_prefix)
            if ble_state and ble_state.state not in (
                "unavailable",
                "unknown",
                "None",
                None,
            ):
                try:
                    level = float(ble_state.state)
                    if 0 <= level <= 100:
                        _LOGGER.debug(
                            "Found Tesla BLE battery level from compatibility entity: %s%%",
                            level,
                        )
                        return int(level)
                except (ValueError, TypeError):
                    pass

        # Method 1: Check tesla_vehicles in entry_data (legacy)
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        tesla_vehicles = entry_data.get("tesla_vehicles", [])

        for vehicle in tesla_vehicles:
            # If VIN specified, only return matching vehicle's battery level
            if vehicle_vin is not None:
                if vehicle.get("vin") == vehicle_vin:
                    battery_level = vehicle.get("battery_level")
                    if battery_level is not None:
                        return int(battery_level)
            else:
                battery_level = vehicle.get("battery_level")
                if battery_level is not None:
                    return int(battery_level)

        # Method 2: Search HA entity registry for EV battery sensors
        try:
            entity_reg = er.async_get(self.hass)
            device_reg = dr.async_get(self.hass)

            # Find Tesla devices (with VIN mapping)
            tesla_device_map: Dict[str, str] = {}  # device_id -> VIN
            for device in iter_device_entries(device_reg):
                # Check various Tesla integration identifiers.
                # Historical note: an earlier version also tested
                # `domain in ("tesla_ble", "tesla_bluetooth")` here, but
                # neither is a real HA integration domain — ESPHome Tesla
                # BLE bridges register under `esphome` with empty
                # identifiers[], so that extra check never matched. Removed
                # to avoid misleading future readers. BLE discovery is
                # handled separately via binary_sensor.{prefix}_status.
                for identifier in device.identifiers:
                    if len(identifier) >= 2:
                        domain = identifier[0]
                        id_str = str(identifier[1])
                        if domain in TESLA_INTEGRATIONS:
                            # Only a 17-char VIN identifies a vehicle. The
                            # Powerwall and the Wall Connectors register under
                            # these same integrations with non-VIN identifiers;
                            # they used to be mapped in with an empty VIN,
                            # which then read as "matches every vehicle" below
                            # and let the home battery's state of charge be
                            # returned as a car's SoC.
                            if len(id_str) == 17 and not id_str.isdigit():
                                tesla_device_map[device.id] = id_str
                            break

            # Search for battery level sensors
            for entity in entity_reg.entities.values():
                if entity.device_id not in tesla_device_map:
                    continue

                # If specific VIN requested, skip other vehicles
                device_vin = tesla_device_map.get(entity.device_id, "")
                if vehicle_vin is not None and device_vin != vehicle_vin:
                    continue

                entity_id = entity.entity_id
                entity_id_lower = entity_id.lower()

                # Match battery level sensors
                if entity_id.startswith("sensor.") and any(
                    x in entity_id_lower for x in ["battery_level", "charge_level", "battery"]
                ):
                    # Skip power sensors
                    if "power" in entity_id_lower or "range" in entity_id_lower:
                        continue

                    state = self.hass.states.get(entity_id)
                    if state and state.state not in ("unavailable", "unknown", "None", None):
                        try:
                            level = float(state.state)
                            if 0 <= level <= 100:
                                _LOGGER.debug(f"Found EV battery level from {entity_id} (VIN: {device_vin}): {level}%")
                                return int(level)
                        except (ValueError, TypeError):
                            continue

        except Exception as e:
            _LOGGER.debug(f"Error searching for EV battery sensor: {e}")

        # Method 3: Search known EV integration platforms for battery sensors
        # Uses entity registry platform field to only match real EV integrations
        EV_PLATFORMS = ("byd_vehicle", "kia_uvo", "hyundai_kia_connect", "bmw_connected_drive",
                        "volkswagencarnet", "mbapi2020", "polestar", "rivian", "myskoda")
        EV_BATTERY_KEYS = ("_elec_percent", "_battery_level", "_charge_level", "_soc", "_battery")
        try:
            for entity in entity_reg.entities.values():
                if entity.platform not in EV_PLATFORMS:
                    continue
                if not entity.entity_id.startswith("sensor."):
                    continue
                entity_lower = entity.entity_id.lower()
                if not any(k in entity_lower for k in EV_BATTERY_KEYS):
                    continue
                # Skip power/range sensors
                if "power" in entity_lower or "range" in entity_lower:
                    continue
                state = self.hass.states.get(entity.entity_id)
                if state and state.state not in ("unavailable", "unknown", "None", None):
                    try:
                        level = float(state.state)
                        if 0 <= level <= 100:
                            _LOGGER.debug(f"Found EV battery level from {entity.platform} sensor {entity.entity_id}: {level}%")
                            return int(level)
                    except (ValueError, TypeError):
                        continue
        except Exception as e:
            _LOGGER.debug(f"Error in EV platform battery sensor search: {e}")

        _LOGGER.warning(f"Could not find EV battery level from any source (VIN: {vehicle_vin})")
        return None

    def _is_grid_charging_blocked_now(self) -> bool:
        """Return True if grid charging is blocked right now due to demand window.

        Honors the user's CONF_DEMAND_ALLOW_GRID_CHARGING override. Price-level
        charging is always grid-sourced, so this gates the entire decision path.
        """
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        dc_coord = entry_data.get("demand_charge_coordinator")
        if not dc_coord or not dc_coord.enabled:
            return False
        allow_override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if allow_override:
            return False
        try:
            return dc_coord._is_in_peak_period(dt_util.now())
        except Exception:
            return False

    def is_grid_charging_blocked_at(self, when: datetime) -> bool:
        """Return whether Price-Level grid charging is blocked in a future slot."""
        from ..const import CONF_DEMAND_ALLOW_GRID_CHARGING

        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id, {}
        )
        dc_coord = entry_data.get("demand_charge_coordinator")
        if not dc_coord or not dc_coord.enabled:
            return False
        allow_override = self.config_entry.options.get(
            CONF_DEMAND_ALLOW_GRID_CHARGING,
            self.config_entry.data.get(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
        )
        if allow_override:
            return False
        try:
            return bool(dc_coord._is_in_peak_period(when))
        except Exception:
            return False

    async def collect_projection_snapshots(self) -> list[PriceLevelVehicleSnapshot]:
        """Collect read-only loadpoint facts for the optimiser projection.

        This method deliberately performs no ownership claims or charger actions.
        It reuses the same discovery and identity helpers as live execution.
        """
        from .ev_ownership import (
            get_active_ev_owner_mode,
            get_ev_ownership,
            manual_stop_hold_reason,
            owner_family,
        )

        opts = {**self.config_entry.data, **self.config_entry.options}
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id, {}
        )
        store = entry_data.get("automation_store")
        stored = getattr(store, "_data", {}) or {}
        raw_configs = _safe_vehicle_charging_configs(
            self.config_entry,
            stored.get("vehicle_charging_configs", []),
        )

        try:
            discovered = await discover_all_tesla_vehicles(
                self.hass, self.config_entry
            )
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection vehicle discovery unavailable: %s", err
            )
            discovered = []
        fleet_vins = [
            str(vehicle.get("vin") or "")
            for vehicle in discovered
            if vehicle.get("vin") and not str(vehicle.get("vin")).startswith("ble_")
        ]
        resolved_prefixes = _configured_ble_prefixes(
            self.config_entry, None, hass=self.hass
        )
        try:
            configs = coalesce_paired_vehicle_configs(
                opts,
                raw_configs,
                resolved_prefixes,
            )
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection identity coalescing unavailable: %s", err
            )
            configs = list(raw_configs)

        from .shared_loadpoint import (
            PROFILE_A_ID,
            PROFILE_B_ID,
            binding_for_entry,
            canonical_shared_loadpoint_id,
            resolve_active_shared_profile,
        )
        shared_binding = binding_for_entry(self.config_entry)
        selected = physical = selection_changed = None
        if shared_binding is not None:
            selected = resolve_active_shared_profile(self.hass, self.config_entry)
            physical = canonical_shared_loadpoint_id(self.config_entry, PROFILE_A_ID)
            selection = self.hass.states.get(shared_binding.connected_vehicle_entity)
            selection_changed = getattr(selection, 'last_changed', None)
            configs = [
                config for config in configs
                if config.get("vehicle_id") not in {PROFILE_A_ID, PROFILE_B_ID, physical}
                or (selected is not None and config.get("vehicle_id") == selected)
            ]
            if selected and physical and not any(
                config.get("vehicle_id") == selected for config in configs
            ):
                configs.append({
                    "vehicle_id": selected,
                    "charger_type": "generic" if physical == "generic_ev" else "sigenergy",
                })

        # Preserve discovered vehicles even when the user has not opened the
        # per-vehicle charger editor yet. Their charger capability remains
        # unknown, so they can only produce conditional windows.
        for vehicle in discovered:
            vehicle_id = str(vehicle.get("vin") or "")
            if not vehicle_id:
                continue
            physical_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            )
            if any(
                canonical_tesla_vehicle_id(
                    opts,
                    str(config.get("vehicle_id") or ""),
                    fleet_vins,
                    resolved_prefixes,
                )
                == physical_id
                for config in configs
            ):
                continue
            configs.append(
                {
                    "vehicle_id": vehicle_id,
                    "display_name": vehicle.get("name") or vehicle_id,
                    "provider_battery_capacity_kwh": vehicle.get(
                        "provider_battery_capacity_kwh",
                        vehicle.get("battery_capacity_kwh"),
                    ),
                    "vehicle_model": vehicle.get("model"),
                    "vehicle_trim": vehicle.get("trim"),
                    "charger_type": "tesla",
                }
            )

        # Standalone non-Tesla chargers may predate vehicle_charging_configs.
        if not configs and shared_binding is None:
            charger_type = _configured_charger_type(opts)
            if charger_type != "tesla":
                params = _with_configured_charger_entities(
                    self.hass,
                    {"charger_type": charger_type},
                    opts,
                    charger_type,
                )
                loadpoint_id = _resolve_dynamic_loadpoint_id(
                    charger_type, None, params
                )
                if loadpoint_id:
                    configs.append(
                        {
                            "vehicle_id": loadpoint_id,
                            "display_name": f"{charger_type.title()} charger",
                            "charger_type": charger_type,
                        }
                    )

        try:
            home_battery_soc = await self._get_home_battery_soc()
        except Exception as err:
            _LOGGER.debug(
                "Price-Level projection home-battery observation unavailable: %s",
                err,
            )
            home_battery_soc = None
        force_block_reason = None
        optimizer = entry_data.get("optimization_coordinator")
        if optimizer is not None:
            try:
                force_state = optimizer._get_active_force_state()
                force_block_reason = manual_force_block_reason(force_state)
            except Exception:
                pass

        snapshots: list[PriceLevelVehicleSnapshot] = []
        seen_loadpoints: set[str] = set()
        auto_executor = get_auto_schedule_executor()
        from ..const import CONF_EV_PROVIDER

        for config in configs:
            vehicle_id = str(config.get("vehicle_id") or "").strip()
            if not vehicle_id:
                continue
            loadpoint_id = canonical_tesla_vehicle_id(
                opts,
                vehicle_id,
                fleet_vins,
                resolved_prefixes,
            ) or vehicle_id
            if loadpoint_id in seen_loadpoints:
                continue
            seen_loadpoints.add(loadpoint_id)

            try:
                charger_params = _get_vehicle_charger_params(
                    self.hass,
                    self._domain,
                    self.config_entry,
                    vehicle_id,
                )
            except Exception as err:
                _LOGGER.debug(
                    "Price-Level projection charger config unavailable for %s: %s",
                    obfuscate_log_arg(vehicle_id),
                    err,
                )
                charger_params = {}
            charger_power_known = any(
                config.get(key) is not None
                for key in ("max_charge_amps", "max_amps")
            )
            if not charger_power_known and auto_executor is not None:
                for settings_id, auto_settings in getattr(
                    auto_executor, "_settings", {}
                ).items():
                    if _vehicle_config_matches(vehicle_id, settings_id):
                        charger_power_known = all(
                            float(value) > 0
                            for value in (
                                auto_settings.max_charge_amps,
                                auto_settings.voltage,
                                auto_settings.phases,
                            )
                        )
                        break
            try:
                charger_power_w = (
                    float(charger_params.get("max_charge_amps"))
                    * float(charger_params.get("voltage"))
                    * float(charger_params.get("phases"))
                )
            except (TypeError, ValueError):
                charger_power_w = None
            try:
                charger_min_power_w = (
                    float(charger_params["min_charge_amps"])
                    * float(charger_params["voltage"]) * float(charger_params["phases"])
                )
            except (KeyError, TypeError, ValueError):
                charger_min_power_w = None

            charger_type = str(
                config.get("charger_type")
                or charger_params.get("charger_type")
                or "tesla"
            )
            from .shared_loadpoint import PROFILE_A_ID, PROFILE_B_ID, binding_for_entry

            logical_profile = bool(
                binding_for_entry(self.config_entry)
                and vehicle_id in (PROFILE_A_ID, PROFILE_B_ID)
            )
            if logical_profile and vehicle_id == selected and physical:
                from .actions import (
                    _effective_max_charge_amps, _effective_min_charge_amps,
                    _generic_charger_entity_bounds,
                )

                charger_type = 'generic' if physical == 'generic_ev' else 'sigenergy'
                bound = _with_configured_charger_entities(
                    self.hass, {**charger_params, 'vehicle_id': vehicle_id, 'charger_type': charger_type},
                    opts, charger_type,
                )
                try:
                    watts_per_amp = float(bound['voltage']) * float(bound['phases'])
                    if not math.isfinite(watts_per_amp) or watts_per_amp <= 0:
                        raise ValueError('invalid charger voltage or phases')
                    min_amps = _effective_min_charge_amps(bound, self.hass)
                    max_amps = _effective_max_charge_amps(bound, self.hass)
                    if charger_type == 'generic':
                        _min, entity_max, valid = _generic_charger_entity_bounds(
                            self.hass, str(bound.get('charger_amps_entity') or ''),
                        )
                        charger_power_known = valid and (charger_power_known or entity_max is not None)
                    charger_power_known = charger_power_known and 0 < min_amps <= max_amps
                    charger_min_power_w, charger_power_w = min_amps * watts_per_amp, max_amps * watts_per_amp
                except (KeyError, TypeError, ValueError, OverflowError):
                    charger_power_known = False
            anonymous = charger_type in {
                "generic",
                "ocpp",
                "sigenergy",
                "zaptec",
            } and not (
                (len(vehicle_id) == 17 and vehicle_id.isalnum() and not vehicle_id.isdigit())
                or logical_profile
            )
            try:
                resolved_capacity = resolve_ev_battery_capacity(
                    manual_capacity_kwh=(
                        None if anonymous else config.get("battery_capacity_kwh")
                    ),
                    charger_fallback_capacity_kwh=(None if logical_profile else config.get(
                        "charger_fallback_battery_capacity_kwh",
                        config.get("battery_capacity_kwh") if anonymous else None,
                    )),
                    provider_capacity_kwh=config.get(
                        "provider_battery_capacity_kwh"
                    ),
                    model=config.get("vehicle_model", config.get("model")),
                    trim=config.get("vehicle_trim", config.get("trim")),
                    anonymous_loadpoint=anonymous,
                )
                capacity_source = resolved_capacity.battery_capacity_source
                capacity_kwh = (
                    None
                    if capacity_source == CAPACITY_SOURCE_DEFAULT_ESTIMATE
                    else resolved_capacity.effective_battery_capacity_kwh
                )
            except Exception as err:
                _LOGGER.debug(
                    "Price-Level projection capacity unavailable for %s: %s",
                    obfuscate_log_arg(vehicle_id),
                    err,
                )
                capacity_source = None
                capacity_kwh = None

            location, plugged_in = 'unknown', None
            if logical_profile:
                if vehicle_id == selected and physical and selection_changed is not None:
                    # A verified cable at the selected, fixed home loadpoint
                    # is location evidence. A logical profile is not a Tesla VIN.
                    if physical == 'generic_ev':
                        from .ocpp_status import OCPP_VEHICLE_PRESENT_STATES, normalize_ocpp_status

                        entity = opts.get('generic_charger_status_entity') or ''
                        state = self.hass.states.get(entity) if entity else None
                        status = normalize_ocpp_status(getattr(state, 'state', None))
                        if entity.startswith('binary_sensor.'):
                            plugged_in = {'on': True, 'off': False}.get(status)
                        elif status in OCPP_VEHICLE_PRESENT_STATES | {'connected', 'stopped', 'evready'}:
                            plugged_in = True
                        elif status in {'available', 'disconnected', 'notpluggedin', 'unplugged'}:
                            plugged_in = False
                    else:
                        plugged_in = await _read_sigenergy_charger_plugged_state(self.config_entry, self.hass)
                    if plugged_in is True:
                        location = 'home'
            else:
                try:
                    location = await get_ev_location(self.hass, self.config_entry, vehicle_id)
                except Exception:
                    pass
                try:
                    plugged_in = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_id)
                except Exception:
                    pass
            try:
                ev_soc = await self._get_ev_soc(vehicle_id)
            except Exception:
                ev_soc = None
            if logical_profile and (shared_binding is None
                or resolve_active_shared_profile(self.hass, self.config_entry) != vehicle_id
                or binding_for_entry(self.config_entry) != shared_binding
                or canonical_shared_loadpoint_id(self.config_entry, vehicle_id) != physical
                or getattr(self.hass.states.get(shared_binding.connected_vehicle_entity), 'last_changed', None)
                != selection_changed
            ):
                continue
            try:
                owner_mode = get_active_ev_owner_mode(
                    self.hass, self.config_entry, loadpoint_id
                )
                if logical_profile and vehicle_id == selected and physical:
                    # A manual session owns the physical charger, not the
                    # profile key used to publish the forecast.
                    lease_id, lease = get_ev_ownership(self.hass, self.config_entry, physical)
                    if (lease_id == physical and lease and lease.get("owner") == "powersync"
                            and lease.get("active_profile_id") == vehicle_id
                            and owner_family(lease.get("owner_mode")) == "manual"):
                        owner_mode = lease["owner_mode"]
            except Exception:
                owner_mode = None
            blocked_by = None
            blocking_reason = None
            try:
                hold_reason = manual_stop_hold_reason(
                    self.hass, self.config_entry, loadpoint_id
                )
            except Exception:
                hold_reason = None
            if hold_reason:
                blocked_by = "manual_stop"
                blocking_reason = hold_reason
            elif force_block_reason:
                blocked_by = "force_mode"
                blocking_reason = force_block_reason
            elif owner_mode and owner_family(owner_mode) != "price_level":
                blocked_by = owner_family(owner_mode)
                blocking_reason = f"{owner_mode} currently owns this loadpoint"

            assumptions: list[str] = []
            if location == "unknown":
                assumptions.append("Vehicle must still be at home")
            if plugged_in is not True:
                assumptions.append("Vehicle must still be plugged in")
            if capacity_kwh is None:
                assumptions.append("Usable EV battery capacity is unavailable")
            if not charger_power_known:
                assumptions.append("Configured charger capability is unavailable")

            snapshots.append(
                PriceLevelVehicleSnapshot(
                    vehicle_id=vehicle_id,
                    loadpoint_id=loadpoint_id,
                    display_name=str(
                        config.get("display_name")
                        or next(
                            (
                                vehicle.get("name")
                                for vehicle in discovered
                                if str(vehicle.get("vin") or "") == vehicle_id
                            ),
                            None,
                        )
                        or vehicle_id
                    ),
                    ev_soc_percent=float(ev_soc) if ev_soc is not None else None,
                    location=str(location or "unknown"),
                    plugged_in=bool(plugged_in) if plugged_in is not None else None,
                    home_battery_soc_percent=home_battery_soc,
                    charger_power_w=charger_power_w,
                    charger_power_known=charger_power_known,
                    battery_capacity_kwh=capacity_kwh,
                    battery_capacity_source=capacity_source,
                    provider=str(opts.get(CONF_EV_PROVIDER) or charger_type),
                    observation_quality=(
                        "high"
                        if ev_soc is not None
                        and location == "home"
                        and plugged_in is True
                        else "low"
                    ),
                    options=(
                        ("charger_type", charger_type),
                        ("capacity_source", capacity_source),
                        ("min_power_w", charger_min_power_w),
                        ("opportunistic_value", config.get("opportunistic_value")),
                        ("solar_charging_enabled", config.get("solar_charging_enabled", True)),
                    ),
                    blocked_by=blocked_by,
                    blocking_reason=blocking_reason,
                    assumptions=tuple(dict.fromkeys(assumptions)),
                )
            )
        return snapshots

    def _get_or_create_vehicle_state(self, vehicle_vin: str) -> PriceLevelChargingState:
        """Get or create per-vehicle charging state."""
        if vehicle_vin not in self._vehicle_states:
            self._vehicle_states[vehicle_vin] = PriceLevelChargingState()
        return self._vehicle_states[vehicle_vin]

    def reconcile_evac_unplug(self, vehicle_id: str) -> None:
        """Retire only the originating profile after verified EVAC unplug."""
        state = self._vehicle_states.get(vehicle_id)
        if state and not getattr(state, "start_pending", False) and not getattr(state, "stop_pending", False):
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "unplugged"
            state.last_decision_reason = "Vehicle not plugged in"

    def _retire_ended_generic_session(self, vehicle_id: str, state: PriceLevelChargingState, *, shared: bool) -> None:
        """Retire stale Price-Level state without dispatching a Stop or settling a fence."""
        if (not state.is_charging or state.pending_shared_stop
                or getattr(state, "start_pending", False) or getattr(state, "stop_pending", False)):
            return
        from .actions import _dynamic_ev_state, is_shared_stop_fenced
        from .ev_ownership import get_ev_ownerships, owner_family

        hass, entry = self.hass, self.config_entry
        physical = "generic_ev"
        data = hass.data.get(self._domain, {}).get(entry.entry_id, {})
        pending = data.get("_pending_generic_ev_starts") or {}
        if physical in pending or vehicle_id in pending or is_shared_stop_fenced(hass, entry, physical):
            return
        lease = get_ev_ownerships(hass, entry).get(physical) or {}
        runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical) or {}
        if runtime.get("pending_stop") or runtime.get("stop_outcome"):
            return
        for record in (lease, runtime if runtime.get("active") else {}):
            if (not shared or record.get("active_profile_id") == vehicle_id) and owner_family(
                (record.get("params") or record).get("owner_mode")
            ) == "price_level":
                return
        if shared and lease.get("active_profile_id") != vehicle_id:
            # An absent or different profile lease does not settle a handoff.
            # The shared settlement path owns that proof and hold.
            return
        state.is_charging = False
        state.charging_mode = ""

    async def adopt_observed_shared_session(
        self,
        binding_id: str,
        active_profile_id: str,
        selected_params: Mapping[str, Any],
        observed_at: datetime | None,
    ) -> bool:
        """Adopt one permitted external Generic or EVAC Price-Level session."""
        expected_charger = "generic" if binding_id == "generic_ev" else "sigenergy"
        if (
            binding_id not in {"generic_ev", "sigenergy_charger"}
            or not active_profile_id
            or str(selected_params.get("charger_type") or "").lower()
            != expected_charger
        ):
            return False

        from .actions import _adopt_observed_price_level_shared_session

        adopted = await _adopt_observed_price_level_shared_session(
            self.hass,
            self.config_entry,
            binding_id=binding_id,
            active_profile_id=active_profile_id,
            selected_params=selected_params,
            observed_at=observed_at,
        )
        if not adopted:
            return False
        self.mark_observed_shared_session_adopted(binding_id, active_profile_id)
        return True

    def mark_observed_shared_session_adopted(
        self, binding_id: str, active_profile_id: str,
    ) -> None:
        """Mark the adopted logical EV, while retaining physical runtime ownership."""
        shared, _selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        state = self._get_or_create_vehicle_state(
            active_profile_id if shared else binding_id
        )
        state.charging_generation += 1
        state.pending_shared_stop = None
        state.is_charging = True
        state.charging_mode = "price_level"
        state.last_decision = "charging"
        state.last_decision_reason = "Adopted observed external Price-Level session"
        if shared:
            _bind_shared_executor_runtime(self, state, active_profile_id, "price_level")

    def _set_preserve_home_battery_intent(self, reason: str, *, paid_topup: bool = False) -> None:
        """Publish price-level EV preserve intent for the optimiser to execute."""
        entry_data = self.hass.data.setdefault(self._domain, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        from .shared_loadpoint import (
            binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile,
        )

        binding = binding_for_entry(self.config_entry)
        previous = entry_data.get("scheduled_ev_preserve_state") or {}
        profile_id = None
        if binding is not None:
            # Do not reattribute a live hold on selector handoff or replace
            # another mode's hold with a physical charger readback.
            if previous.get("active"):
                self._preserve_home_battery_active = (
                    previous.get("source") == "price_level_charging"
                )
                return
            profile_id = resolve_active_shared_profile(self.hass, self.config_entry)
            from .ev_ownership import get_ev_ownerships

            physical_id = canonical_shared_loadpoint_id(self.config_entry, profile_id)
            lease = (get_ev_ownerships(self.hass, self.config_entry).get(physical_id)
                     if physical_id else None)
            if not (
                profile_id
                and isinstance(lease, dict)
                and lease.get("active_profile_id") == profile_id
                and lease.get("owner") == "powersync"
                and str(lease.get("owner_mode") or "").startswith("price_level")
            ):
                profile_id = None
        was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
        entry_data["scheduled_ev_preserve_state"] = {
            "active": True,
            "mode": "no_discharge_charge_allowed",
            "source": "price_level_charging",
            "reason": reason,
            **({"paid_topup": True} if paid_topup else {}),
            **({"active_profile_id": profile_id} if binding else {}),
        }
        _notify_ev_preserve_transition(entry_data, was_active)
        self._preserve_home_battery_active = True

    def _clear_preserve_home_battery_intent(self, reason: str = "") -> None:
        """Clear price-level EV preserve intent without clearing scheduled intent."""
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") not in (None, "price_level_charging"):
            self._preserve_home_battery_active = False
            return
        shared, selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if (
            shared and state.get("active") and state.get("active_profile_id")
            and state["active_profile_id"] != selected
        ):
            # A sibling's policy decision cannot release an active A hold.
            # Once this cycle actually observes the physical charger idle and
            # A no longer owns it, the old hold must not remain latched forever.
            from .shared_loadpoint import canonical_shared_loadpoint_id
            from .ev_ownership import get_ev_ownerships
            from .actions import _dynamic_ev_state
            from .external_session_reconciler import DEFAULT_FRESHNESS_SECONDS

            physical_id = canonical_shared_loadpoint_id(self.config_entry, selected) or ""
            if not physical_id:
                return
            context = entry_data.get("_shared_loadpoint_cycle_context") or {}
            observed_at = context.get("observed_at")
            age = (
                (datetime.now(timezone.utc) - observed_at).total_seconds()
                if isinstance(observed_at, datetime) and observed_at.tzinfo else None
            )
            evidence = (
                "fresh_power" if physical_id == "generic_ev"
                else "fresh_evac_state"
            )
            lease = get_ev_ownerships(self.hass, self.config_entry).get(physical_id)
            runtime = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(
                physical_id, {}
            )
            if not (
                context.get("binding_id") == physical_id
                and context.get("active_profile_id") == selected
                and context.get("physical_active") is False
                and context.get("evidence") == evidence
                and age is not None and 0 <= age <= DEFAULT_FRESHNESS_SECONDS
                and not (isinstance(lease, dict) and lease.get("active_profile_id") == state["active_profile_id"])
                and not (runtime.get("active") and runtime.get("active_profile_id") == state["active_profile_id"])
            ):
                return
        scheduled = get_scheduled_charging_executor()
        if scheduled and getattr(scheduled, "_preserve_home_battery_active", False):
            was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
            state.update({
                "active": True,
                "mode": "no_discharge_charge_allowed",
                "source": "scheduled_charging",
                "reason": reason,
            })
            _notify_ev_preserve_transition(entry_data, was_active)
            self._preserve_home_battery_active = False
            return
        if _restore_active_smart_preserve(self.hass, self.config_entry, state):
            self._preserve_home_battery_active = False
            return
        was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
        state.update({
            "active": False,
            "mode": "no_discharge_charge_allowed",
            "source": "price_level_charging",
            "reason": reason,
        })
        _notify_ev_preserve_transition(entry_data, was_active)
        self._preserve_home_battery_active = False

    async def apply_preserve_home_battery(
        self,
        wants_charge: bool,
        reason: str,
    ) -> None:
        """Sync preserve-home-battery mode with the price-level decision."""
        preserve_enabled = self._get_settings().get("preserve_home_battery", False)
        if wants_charge and preserve_enabled:
            self._set_preserve_home_battery_intent(reason)
        elif wants_charge and self._paid_topup_hold_is_current():
            self._set_preserve_home_battery_intent(reason, paid_topup=True)
        else:
            self._clear_preserve_home_battery_intent(reason)

    def _paid_topup_hold_is_current(self):
        from .actions import _dynamic_ev_state, _optimized_recovery_rate_scope, _shared_opportunity_handover_adopted
        from .ev_ownership import get_ev_ownership
        from .shared_loadpoint import canonical_shared_loadpoint_id, resolve_active_shared_profile

        hass, entry = self.hass, self.config_entry
        data = hass.data.get(self._domain, {}).get(entry.entry_id, {})
        intent = data.get('scheduled_ev_preserve_state') or {}
        profile = resolve_active_shared_profile(hass, entry)
        if (not profile or intent.get('active_profile_id') != profile
                or intent.get('source') != 'price_level_charging' or not intent.get('paid_topup')):
            return False
        physical = canonical_shared_loadpoint_id(entry, profile)
        if physical is None:
            return False
        runtime = _dynamic_ev_state.get(entry.entry_id, {}).get(physical, {})
        params = runtime.get('params') or {}
        _, lease = get_ev_ownership(hass, entry, physical)
        if (lease is None or lease.get('owner') != 'powersync' or lease.get('active_profile_id') != profile
                or lease.get('session_id') != runtime.get('session_id')
                or not str(params.get('owner_mode') or '').startswith('price_level_')
                or lease.get('owner_mode') != params.get('owner_mode')):
            return False
        if runtime.get('pending_stop'):
            return True  # Do not drop a verified hold until the paid session stops.
        if not runtime.get('active') or runtime.get('paused'):
            return False
        opt = data.get('optimization_coordinator')
        grant = getattr(opt, '_adopted_shared_opportunity', None) or {}
        if (grant.get('price_site_hold') is True
                and _shared_opportunity_handover_adopted(hass, entry, physical, params)):
            return True
        recovery = _optimized_recovery_rate_scope(hass, entry, physical, runtime, params)
        return recovery is not None and recovery[0] == 'hold'

    def _price_preserve_prestart_request(self, vehicle_vin, state, settings):
        """Capture the exact live Price-Level request, without publishing an intent."""
        from ..const import CONF_MONITORING_MODE
        from .ev_ownership import manual_stop_hold_reason
        from .ev_pricing import get_automation_import_price
        from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

        hass, entry = self.hass, self.config_entry
        data = hass.data.get(self._domain, {}).get(entry.entry_id, {})
        optimizer = data.get("optimization_coordinator")
        binding = binding_for_entry(entry)
        selector_changed = getattr(hass.states.get(binding.connected_vehicle_entity), "last_changed", None) if binding else None
        generation = state.charging_generation
        current_price = get_automation_import_price(data)
        request = {"optimizer": optimizer}

        def authorized() -> bool:
            opts = {**entry.data, **entry.options}
            return bool(
                hass.data.get(self._domain, {}).get(entry.entry_id) is data
                and data.get("optimization_coordinator") is optimizer
                and getattr(optimizer, "_price_ev_preserve_control_available", lambda: False)()
                and not (opts.get(CONF_MONITORING_MODE) or data.get("_monitoring_handoff_active"))
                and settings.get("enabled") and self._get_settings() == settings
                and get_automation_import_price(data) == current_price
                and state.charging_generation == generation and not state.is_charging
                and not manual_stop_hold_reason(hass, entry, vehicle_vin)
                and binding_for_entry(entry) == binding
                and (binding is None or (
                    selector_changed is not None
                    and resolve_active_shared_profile(hass, entry) == vehicle_vin
                    and getattr(hass.states.get(binding.connected_vehicle_entity), "last_changed", None) == selector_changed
                ))
            )

        request["authorized"] = authorized
        return request

    async def _start_charging(
        self,
        mode: str,
        reason: str,
        vehicle_vin: Optional[str] = None,
        opportunity_generation: Optional[str] = None,
    ) -> bool:
        """Start EV charging.

        Args:
            mode: Charging mode (e.g., "price_level_recovery")
            reason: Reason for starting charging
            vehicle_vin: Optional VIN for specific vehicle. If None, uses default.
        """
        from .actions import _is_vehicle_charge_complete
        from .ev_ownership import manual_stop_hold_reason

        state = (
            self._get_or_create_vehicle_state(vehicle_vin)
            if vehicle_vin
            else self._state
        )
        settings = self._get_settings()
        prestart = (self._price_preserve_prestart_request(vehicle_vin, state, settings)
                    if settings.get("preserve_home_battery") else None)

        if vehicle_vin and await _is_vehicle_charge_complete(self.hass, vehicle_vin):
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "waiting"
            state.last_decision_reason = "vehicle reports charge complete"
            await self.apply_preserve_home_battery(False, state.last_decision_reason)
            _LOGGER.info(
                "Price-level charging: start suppressed for %s - vehicle reports charge complete",
                vehicle_vin,
            )
            return False

        hold_reason = manual_stop_hold_reason(
            self.hass,
            self.config_entry,
            vehicle_vin,
        )
        if hold_reason:
            state.is_charging = False
            state.last_decision = "waiting"
            state.last_decision_reason = hold_reason
            await self.apply_preserve_home_battery(False, hold_reason)
            _LOGGER.info(
                "Price-level charging: start suppressed for %s - %s",
                vehicle_vin or "_default",
                hold_reason,
            )
            return False

        paid_topup_hold = False
        if opportunity_generation is not None:
            from .actions import _shared_opportunity_handover_adopted
            opts = {**self.config_entry.data, **self.config_entry.options}
            opportunity_params = _build_dynamic_charging_params(
                self.hass, self._domain, self.config_entry, opts,
                owner_mode=mode, vehicle_vin=vehicle_vin,
                no_grid_import=self._get_settings().get("no_grid_import", False),
                allow_ownership_takeover=True,
            )
            opportunity_params["_opportunity_generation"] = opportunity_generation
            physical = opportunity_params.get("vehicle_id")
            if not physical or not _shared_opportunity_handover_adopted(
                self.hass, self.config_entry, physical, opportunity_params
            ):
                state.last_decision = "waiting"
                state.last_decision_reason = "Waiting for an adopted optimizer opportunity"
                return False
            data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            opt = data.get('optimization_coordinator')
            grant = getattr(opt, '_adopted_shared_opportunity', None) or {}
            if grant.get('price_site_hold') is True:
                paid_topup_hold = True
                if prestart is None:
                    prestart = self._price_preserve_prestart_request(vehicle_vin, state, settings)
                if prestart is not None:
                    prestart['paid_topup'] = True

        if prestart is None:
            settings = self._get_settings()
            if settings.get("preserve_home_battery"):
                state.last_decision = "waiting"
                state.last_decision_reason = "Waiting for home battery no-discharge mode"
                return False
        elif not (
            prestart["authorized"]()
            and callable(getattr(prestart["optimizer"], "prepare_price_ev_preserve", None))
        ):
            state.last_decision = "waiting"
            state.last_decision_reason = "Waiting for home battery no-discharge mode"
            return False
        retry_already_pending = state.start_cooldown_until > time.time()
        start_options: dict[str, Any] = {}
        if opportunity_generation is not None:
            start_options["opportunity_generation"] = opportunity_generation
        if prestart is not None:
            start_options["price_preserve_prestart"] = prestart
        try:
            success = await _start_coordinated_charging(
                self.hass,
                self._domain,
                self.config_entry,
                owner_mode=mode,
                reason=reason,
                vehicle_vin=vehicle_vin,
                no_grid_import=settings.get("no_grid_import", False),
                allow_ownership_takeover=True,
                cooldown_state=state,
                require_physical_start_confirmation=True,
                log_prefix="Price-level charging",
                **start_options,
            )
            if prestart is not None and success:
                if paid_topup_hold and not settings.get('preserve_home_battery'):
                    self._set_preserve_home_battery_intent(reason, paid_topup=True)
                else:
                    await self.apply_preserve_home_battery(True, reason)
        finally:
            if prestart is not None:
                prestart["optimizer"].finish_price_ev_preserve(prestart)
        if not success and prestart is not None and prestart.get("waiting"):
            state.last_decision = "waiting"
            state.last_decision_reason = "Waiting for home battery no-discharge mode"
            return False
        if not success:
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "waiting"
            if state.start_cooldown_until > time.time():
                retry_seconds = max(1, round(state.start_cooldown_until - time.time()))
                retry_reason = state.start_retry_reason or "charger start cooling down"
                state.last_decision_reason = (
                    f"{reason}; {retry_reason}, retrying in {retry_seconds}s"
                )
            else:
                state.last_decision_reason = f"{reason}; start failed"
            await self.apply_preserve_home_battery(False, reason)
            if retry_already_pending:
                _LOGGER.info(
                    "Price-level charging: waiting for physical-start retry - %s",
                    state.last_decision_reason,
                )
            else:
                _LOGGER.warning(f"Price-level charging: Failed to start - {reason}")
            return False

        state.charging_generation += 1
        state.pending_shared_stop = None
        if vehicle_vin:
            state.is_charging = True
            state.charging_mode = mode
            state.last_decision = "started"
            state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Started ({mode}) for VIN {vehicle_vin} - {reason}")
        else:
            state.is_charging = True
            state.charging_mode = mode
            state.last_decision = "started"
            state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Started ({mode}) - {reason}")
        _bind_shared_executor_runtime(self, state, vehicle_vin, "price_level")
        if prestart is None:
            await self.apply_preserve_home_battery(True, reason)
        if opportunity_generation is not None and not settings.get('preserve_home_battery'):
            entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            request = entry_data.get('_shared_opportunity_request') or {}
            optimizer = entry_data.get('optimization_coordinator')
            if (getattr(optimizer, '_enabled', False) and request.get('generation') == opportunity_generation
                    and request.get('solar_deferred_until') and request.get('allow_grid')
                    and request.get('price_level_timing') == 'charge_now'):
                # A forecast at the next scheduled boundary is too late; use
                # the existing coalesced refresh after the confirmed start.
                optimizer._schedule_settings_reoptimization()
        return True

    async def _stop_charging(self, reason: str, vehicle_vin: Optional[str] = None) -> bool:
        """Stop EV charging.

        Args:
            reason: Reason for stopping charging
            vehicle_vin: Optional VIN for specific vehicle. If None, uses default.
        """
        expected_owner_mode = "price_level"
        if vehicle_vin:
            expected_owner_mode = self._get_or_create_vehicle_state(vehicle_vin).charging_mode or "price_level"
        elif self._state.charging_mode:
            expected_owner_mode = self._state.charging_mode

        stop_state = self._get_or_create_vehicle_state(vehicle_vin) if vehicle_vin else self._state
        stop_generation = stop_state.charging_generation
        episode_report = {}
        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode=expected_owner_mode,
            reason=reason,
            vehicle_vin=vehicle_vin,
            stop_untracked=True,
            cooldown_state=self._get_or_create_vehicle_state("zaptec_standalone"),
            log_prefix="Price-level charging",
            stop_episode_report=episode_report,
        )
        current_state = self._get_or_create_vehicle_state(vehicle_vin) if vehicle_vin else self._state
        if current_state is not stop_state or stop_state.charging_generation != stop_generation:
            return False
        if not success and vehicle_vin:
            from .ev_ownership import owner_family

            state = self._get_or_create_vehicle_state(vehicle_vin)
            pending = episode_report.get("pending")
            record = (pending or {}).get("record") or (pending or {}).get("volatile_record") or {}
            if (pending and record.get("profile_id") == vehicle_vin
                    and owner_family(record.get("owner_mode")) == owner_family(expected_owner_mode)):
                state.pending_shared_stop = pending
        if not success:
            return False

        if vehicle_vin:
            state = self._get_or_create_vehicle_state(vehicle_vin)
            state.is_charging = False
            state.charging_mode = ""
            state.last_decision = "stopped"
            state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Stopped for VIN {vehicle_vin} - {reason}")
        else:
            self._state.is_charging = False
            self._state.charging_mode = ""
            self._state.last_decision = "stopped"
            self._state.last_decision_reason = reason
            _LOGGER.info(f"Price-level charging: Stopped - {reason}")
        await self.apply_preserve_home_battery(False, reason)
        return True

    @_observe_price_decision
    async def get_charging_decision(
        self, current_price_cents: Optional[float], *, _availability: _RunningAvailabilityCheck | None = None,
    ) -> Tuple[bool, str, str]:
        """
        Get charging decision without taking action.

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "price_level_recovery" or "price_level_opportunity"
        """
        settings = self._get_settings()

        _LOGGER.debug(
            f"Price-level charging decision: enabled={settings.get('enabled')}, "
            f"price={_format_price_log_value(current_price_cents)}, recovery_soc={settings.get('recovery_soc')}, "
            f"recovery_price={settings.get('recovery_price_cents')}c, "
            f"opportunity_price={settings.get('opportunity_price_cents')}c"
        )

        # Check if enabled
        if not settings.get("enabled", False):
            self._state.last_decision = "disabled"
            self._state.last_decision_reason = "Price-level charging is disabled"
            return False, "Price-level charging is disabled", ""

        # Block grid charging during demand-charge peak windows.
        # Price-level charging is always grid-sourced. Manual/automation-initiated
        # charging (HA service calls, switch presses) bypasses this path.
        if self._is_grid_charging_blocked_now():
            reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry)
        if location not in ("home", "unknown") and not (_availability and _availability.permits(location=location)):
            self._state.last_decision = "away"
            self._state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry)
        if not plugged_in and not (_availability and _availability.permits(plug_unreadable=True)):
            self._state.last_decision = "unplugged"
            self._state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        # Check minimum home battery SOC
        floor_refusal = await self._home_battery_floor_refusal(
            settings.get("home_battery_minimum", 20), availability=_availability,
        )
        if floor_refusal is not None:
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = floor_refusal
            return False, floor_refusal, ""

        # Get current EV SoC. SOC may be unavailable for chargers without a
        # paired vehicle integration (e.g. generic OCPP / Sigen EVAC). In that
        # case we still allow price-driven charging: opportunity price first,
        # then a conservative recovery-price fallback.
        ev_soc = await self._get_ev_soc()
        decision = classify_price_level_policy(
            ev_soc_percent=ev_soc,
            price_cents=current_price_cents,
            recovery_soc=settings.get("recovery_soc", 40),
            recovery_price_cents=settings.get("recovery_price_cents", 30),
            opportunity_price_cents=settings.get("opportunity_price_cents", 10),
        )
        if self._optimize_price_level_timing() or self._missing_soc_notified:
            shared, selected = _selected_shared_coordinated_vehicle(self.hass, self.config_entry)
            if shared and selected:
                decision = await self._paid_start_soc_gate(
                    decision, current_price_cents, ev_soc,
                    self._get_or_create_vehicle_state(selected), selected,
                )
            else:
                decision = await self._paid_start_soc_gate(decision, current_price_cents, ev_soc, self._state)
        self._state.last_decision = (
            "wants_charge" if decision.should_charge else "waiting"
        )
        self._state.last_decision_reason = decision.reason
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                observer.emit('ev', {'event': 'price_level_decision',
                    'price_cents': current_price_cents, 'ev_soc': ev_soc,
                    'recovery_soc': settings.get('recovery_soc', 40),
                    'recovery_price_cents': settings.get('recovery_price_cents', 30),
                    'opportunity_price_cents': settings.get('opportunity_price_cents', 10),
                    'should_charge': decision.should_charge, 'owner_mode': decision.mode})
        except Exception:
            pass
        return decision.should_charge, decision.reason, decision.mode

    async def evaluate(self, current_price_cents: Optional[float]) -> None:
        """
        Evaluate charging decision (legacy method for standalone use).
        For coordinated mode, use get_charging_decision() instead.
        """
        shared, _selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if shared:
            # Even legacy callers must use the selected logical profile. A
            # default start/stop would be rejected by the shared command gate.
            await self.evaluate_all_vehicles(current_price_cents)
            return
        decision, availability_hold = await _coordinated_live_decision(self, current_price_cents, None, "price_level")
        if decision is None:
            return
        should_charge, reason, mode = decision
        hold = availability_hold or await _hold_coordinated_import_gap(self, None, "price_level", decision)
        if hold is not None:
            self._state.last_decision = "charging"
            self._state.last_decision_reason = hold
            return

        # Take action
        if should_charge and not self._state.is_charging:
            await self._start_charging(mode, reason)
        elif not should_charge and self._state.is_charging:
            await self._stop_charging(reason)
        else:
            self._state.last_decision = "charging" if self._state.is_charging else "waiting"
            self._state.last_decision_reason = reason

    @_observe_price_decision
    async def get_charging_decision_for_vehicle(
        self,
        vehicle_vin: str,
        current_price_cents: Optional[float]
    ) -> Tuple[bool, str, str]:
        """
        Make charging decision for a specific vehicle.

        Args:
            vehicle_vin: VIN of the vehicle to evaluate
            current_price_cents: Current electricity price in cents

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "price_level_recovery" or "price_level_opportunity"
        """
        settings = self._get_settings()
        vehicle_state = self._get_or_create_vehicle_state(vehicle_vin)

        _LOGGER.debug(
            f"Price-level charging decision for VIN {vehicle_vin}: enabled={settings.get('enabled')}, "
            f"price={_format_price_log_value(current_price_cents)}"
        )

        # Check if enabled
        if not settings.get("enabled", False):
            vehicle_state.last_decision = "disabled"
            vehicle_state.last_decision_reason = "Price-level charging is disabled"
            return False, "Price-level charging is disabled", ""

        # Block grid charging during demand-charge peak windows.
        # Price-level charging is always grid-sourced. Manual/automation-initiated
        # charging (HA service calls, switch presses) bypasses this path.
        if self._is_grid_charging_blocked_now():
            reason = "In demand peak period - grid charging blocked (toggle 'Allow grid charging during demand windows' to override)"
            vehicle_state.last_decision = "waiting"
            vehicle_state.last_decision_reason = reason
            return False, reason, ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry, vehicle_vin)
        if location not in ("home", "unknown"):
            vehicle_state.last_decision = "away"
            vehicle_state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin)
        if not plugged_in:
            vehicle_state.last_decision = "unplugged"
            vehicle_state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        # Check minimum home battery SOC
        floor_refusal = await self._home_battery_floor_refusal(
            settings.get("home_battery_minimum", 20), vehicle_id=vehicle_vin,
        )
        if floor_refusal is not None:
            vehicle_state.last_decision = "waiting"
            vehicle_state.last_decision_reason = floor_refusal
            return False, floor_refusal, ""

        # Get current EV SoC. May be unavailable for chargers without a paired
        # vehicle integration (generic OCPP, Sigen EVAC, etc). When unknown,
        # still allow price-driven charging: opportunity price first, then a
        # conservative recovery-price fallback.
        ev_soc = await self._get_ev_soc(vehicle_vin)
        decision = classify_price_level_policy(
            ev_soc_percent=ev_soc,
            price_cents=current_price_cents,
            recovery_soc=settings.get("recovery_soc", 40),
            recovery_price_cents=settings.get("recovery_price_cents", 30),
            opportunity_price_cents=settings.get("opportunity_price_cents", 10),
        )
        decision = await self._paid_start_soc_gate(decision, current_price_cents, ev_soc, vehicle_state, vehicle_vin)
        vehicle_state.last_decision = (
            "wants_charge" if decision.should_charge else "waiting"
        )
        vehicle_state.last_decision_reason = decision.reason
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                observer.emit('ev', {'event': 'price_level_decision',
                                     'price_cents': current_price_cents, 'ev_soc': ev_soc,
                                     'recovery_soc': settings.get('recovery_soc', 40),
                                     'recovery_price_cents': settings.get('recovery_price_cents', 30),
                                     'opportunity_price_cents': settings.get('opportunity_price_cents', 10),
                                     'should_charge': decision.should_charge, 'owner_mode': decision.mode})
        except Exception:
            pass
        return decision.should_charge, decision.reason, decision.mode

    async def evaluate_all_vehicles(
        self,
        current_price_cents: Optional[float]
    ) -> Dict[str, Tuple[bool, str, str]]:
        """
        Evaluate charging decisions for all discovered vehicles.

        Args:
            current_price_cents: Current electricity price in cents

        Returns:
            Dict mapping VIN to (should_charge, reason, mode) tuple
        """
        vehicles = await discover_all_tesla_vehicles(self.hass, self.config_entry)
        results: Dict[str, Tuple[bool, str, str]] = {}

        if not vehicles:
            # No Tesla vehicles — check if Zaptec standalone is configured
            # and fall back to single-vehicle evaluation (no VIN needed)
            from ..const import CONF_ZAPTEC_STANDALONE_ENABLED, CONF_ZAPTEC_USERNAME
            opts = {**self.config_entry.data, **self.config_entry.options}
            if opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME):
                decision = await self.get_charging_decision(current_price_cents)
                should_charge, reason, mode = decision
                pseudo_vin = "zaptec_standalone"
                results[pseudo_vin] = decision

                vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
                _LOGGER.debug(
                    f"Zaptec standalone decision: should_charge={should_charge}, reason={reason}"
                )

                # Release charger when price-level charging is disabled
                if not should_charge and reason == "Price-level charging is disabled":
                    if vehicle_state.managed_by_powersync:
                        from .actions import _action_start_ev_charging

                        await _action_start_ev_charging(
                            self.hass,
                            self.config_entry,
                            {
                                "charger_type": "zaptec",
                                "vehicle_id": "zaptec_standalone",
                                "vehicle_vin": "zaptec_standalone",
                                "amps": 16,
                            },
                            context=None,
                        )
                        vehicle_state.managed_by_powersync = False
                        vehicle_state.is_charging = False
                        _LOGGER.info("Price-level disabled: released Zaptec charger control")
                    await self.apply_preserve_home_battery(False, reason)
                    return results

                if should_charge and not vehicle_state.is_charging:
                    await self._start_charging(mode, reason, vehicle_vin="zaptec_standalone")
                elif not should_charge and vehicle_state.is_charging:
                    await self._stop_charging(reason, vehicle_vin="zaptec_standalone")
                else:
                    vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                    vehicle_state.last_decision_reason = reason

                await self.apply_preserve_home_battery(vehicle_state.is_charging, reason)
                return results

            # Also check OCPP
            from ..const import (
                CONF_GENERIC_CHARGER_ENABLED,
                CONF_OCPP_ENABLED,
                CONF_SIGENERGY_CHARGER_ENABLED,
            )
            if opts.get(CONF_OCPP_ENABLED):
                decision = await self.get_charging_decision(current_price_cents)
                should_charge, reason, mode = decision
                # vehicle_id of the form "ocpp_<charger_id>" so price-level
                # initiated sessions share an identifier with the OCPP poll's
                # session tracker — prevents double-counted sessions when both
                # see the same charging cycle.
                ocpp_charger_id = _resolve_ocpp_charger_id(
                    self.hass,
                    opts.get("ocpp_charger_id"),
                )
                pseudo_vin = f"ocpp_{ocpp_charger_id}"
                results[pseudo_vin] = decision

                vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
                _LOGGER.debug(
                    f"OCPP charger decision: should_charge={should_charge}, reason={reason}"
                )

                if should_charge and not vehicle_state.is_charging:
                    await self._start_charging(mode, reason, vehicle_vin=pseudo_vin)
                elif not should_charge and vehicle_state.is_charging:
                    await self._stop_charging(reason, vehicle_vin=pseudo_vin)
                else:
                    vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                    vehicle_state.last_decision_reason = reason

                await self.apply_preserve_home_battery(vehicle_state.is_charging, reason)
                return results

            if opts.get(CONF_SIGENERGY_CHARGER_ENABLED):
                shared, selected = _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry,
                )
                if shared and not selected:
                    _LOGGER.info("Price-level charging: shared EV selector unresolved; not commanding EVAC")
                    return results
                pseudo_vin = selected or "sigenergy_charger"
                decision, availability_hold = await _coordinated_live_decision(self, current_price_cents, pseudo_vin, "price_level")
                if decision is None or (shared and _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry,
                )[1] != selected):
                    _LOGGER.info("Price-level EVAC selector changed during decision; retrying next cycle")
                    return results
                should_charge, reason, mode = decision
                results[pseudo_vin] = decision
                hold = availability_hold or await _hold_coordinated_import_gap(self, pseudo_vin, "price_level", decision)
                if shared and _selected_shared_coordinated_vehicle(self.hass, self.config_entry)[1] != selected:
                    return results
                if hold is not None:
                    vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
                    vehicle_state.last_decision = "charging"
                    vehicle_state.last_decision_reason = hold
                    results[pseudo_vin] = (False, hold, "")
                    return results
                yielding = (await _yield_declined_price_to_running_solar(self, selected, mode, current_price_cents)
                            if should_charge and shared else None)
                if yielding is True:
                    results[pseudo_vin] = (False, "Price Level yielded to Solar Surplus", mode)
                    return results
                opportunity = (await _select_shared_price_opportunity(
                    self, selected, decision, current_price_cents
                ) if shared and yielding is None else False if yielding is False else None)
                if shared and _selected_shared_coordinated_vehicle(self.hass, self.config_entry)[1] != selected:
                    return results
                if should_charge and shared and (yielding is False or _shared_price_declined_current_purchase(self, selected, mode)):
                    should_charge = False
                    reason = "Optimizer declined the current Price Level purchase"
                    results[pseudo_vin] = (False, reason, mode)

                try:
                    from .actions import _record_automated_shared_loadpoint_decision

                    _record_automated_shared_loadpoint_decision(
                        self.hass,
                        self.config_entry,
                        allowed=should_charge and opportunity is not False,
                        responsible_mode="price_level",
                        reason=reason,
                        source=mode,
                    )
                except Exception as err:
                    _LOGGER.debug("Price-level shared decision ledger record failed: %s", err)

                vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
                _LOGGER.debug(
                    f"Sigenergy charger decision: should_charge={should_charge}, reason={reason}"
                )

                pending = vehicle_state.pending_shared_stop
                if pending and pending.get("settled_observation") is not None:
                    vehicle_state.is_charging = False
                    vehicle_state.charging_mode = ""
                    vehicle_state.pending_shared_stop = None
                stop_unconfirmed = False
                if should_charge and not vehicle_state.is_charging:
                    if opportunity:
                        await self._start_charging(mode, reason, vehicle_vin=pseudo_vin,
                            opportunity_generation=opportunity["generation"])
                    elif opportunity is None:
                        await self._start_charging(mode, reason, vehicle_vin=pseudo_vin)
                elif not should_charge and (vehicle_state.is_charging or (
                    shared and self._state.last_decision not in ("away", "unplugged")
                    and _matching_shared_mode_owner(self.hass, self.config_entry, pseudo_vin, "price_level")
                )):
                    stopped = await self._stop_charging(reason, vehicle_vin=pseudo_vin)
                    if not stopped and shared:
                        stop_unconfirmed = True
                        vehicle_state.last_decision = "charging"
                        vehicle_state.last_decision_reason = f"{reason}; stop unconfirmed"
                else:
                    vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                    vehicle_state.last_decision_reason = reason

                preserve_charging = vehicle_state.is_charging or stop_unconfirmed
                if (
                    preserve_charging
                    and reason == "Vehicle not plugged in"
                    and not getattr(vehicle_state, "start_pending", False)
                    and not getattr(vehicle_state, "stop_pending", False)
                    and _has_current_disconnected_sigenergy_evac(self.hass, self.config_entry)
                ):
                    # Keep the session armed, but release only the originating
                    # price-level battery hold after fresh physical idle proof.
                    preserve_charging = False
                await self.apply_preserve_home_battery(preserve_charging, reason)
                return results

            # Also check Generic Charger (OCPP via lbbrhzn/ocpp or any switch-based charger)
            if opts.get(CONF_GENERIC_CHARGER_ENABLED):
                shared, selected = _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry,
                )
                if shared and not selected:
                    _LOGGER.info("Price-level charging: shared EV selector unresolved; not commanding charger")
                    return results
                pseudo_vin = selected or "generic_ev"
                vehicle_state = self._get_or_create_vehicle_state(pseudo_vin)
                self._retire_ended_generic_session(pseudo_vin, vehicle_state, shared=shared)
                decision, availability_hold = await _coordinated_live_decision(self, current_price_cents, pseudo_vin, "price_level")
                if decision is None or (shared and _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry,
                )[1] != selected):
                    _LOGGER.info("Price-level Generic selector changed during decision; retrying next cycle")
                    return results
                should_charge, reason, mode = decision
                results[pseudo_vin] = decision
                hold = availability_hold or await _hold_coordinated_import_gap(self, pseudo_vin, "price_level", decision)
                if shared and _selected_shared_coordinated_vehicle(self.hass, self.config_entry)[1] != selected:
                    return results
                if hold is not None:
                    vehicle_state.last_decision = "charging"
                    vehicle_state.last_decision_reason = hold
                    results[pseudo_vin] = (False, hold, "")
                    return results
                yielding = (await _yield_declined_price_to_running_solar(self, selected, mode, current_price_cents)
                            if should_charge and shared else None)
                if yielding is True:
                    results[pseudo_vin] = (False, "Price Level yielded to Solar Surplus", mode)
                    return results
                opportunity = (await _select_shared_price_opportunity(
                    self, selected, decision, current_price_cents
                ) if shared and yielding is None else False if yielding is False else None)
                if shared and _selected_shared_coordinated_vehicle(self.hass, self.config_entry)[1] != selected:
                    return results
                if should_charge and shared and (yielding is False or _shared_price_declined_current_purchase(self, selected, mode)):
                    should_charge = False
                    reason = "Optimizer declined the current Price Level purchase"
                    results[pseudo_vin] = (False, reason, mode)

                try:
                    from .actions import _record_automated_shared_loadpoint_decision

                    _record_automated_shared_loadpoint_decision(
                        self.hass,
                        self.config_entry,
                        allowed=should_charge and opportunity is not False,
                        responsible_mode="price_level",
                        reason=reason,
                        source=mode,
                    )
                except Exception as err:
                    _LOGGER.debug("Price-level shared decision ledger record failed: %s", err)

                _LOGGER.debug(
                    f"Generic Charger decision: should_charge={should_charge}, reason={reason}"
                )

                pending = vehicle_state.pending_shared_stop
                if pending and pending.get("settled_observation") is not None:
                    vehicle_state.is_charging = False
                    vehicle_state.charging_mode = ""
                    vehicle_state.pending_shared_stop = None
                stop_unconfirmed = False
                if should_charge and not vehicle_state.is_charging:
                    if opportunity:
                        await self._start_charging(mode, reason, vehicle_vin=pseudo_vin,
                            opportunity_generation=opportunity["generation"])
                    elif opportunity is None:
                        await self._start_charging(mode, reason, vehicle_vin=pseudo_vin)
                elif not should_charge and (vehicle_state.is_charging or (
                    shared and self._state.last_decision not in ("away", "unplugged")
                    and _matching_shared_mode_owner(self.hass, self.config_entry, pseudo_vin, "price_level")
                )):
                    stopped = await self._stop_charging(reason, vehicle_vin=pseudo_vin)
                    if not stopped and shared:
                        stop_unconfirmed = True
                        vehicle_state.last_decision = "charging"
                        vehicle_state.last_decision_reason = f"{reason}; stop unconfirmed"
                else:
                    vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                    vehicle_state.last_decision_reason = reason

                preserve_charging = vehicle_state.is_charging or stop_unconfirmed
                if (preserve_charging and not stop_unconfirmed and not getattr(vehicle_state, "start_pending", False)
                        and not getattr(vehicle_state, "stop_pending", False)):
                    from .shared_loadpoint import binding_for_entry, resolve_active_shared_profile

                    binding = binding_for_entry(self.config_entry)
                    profile_id = (
                        resolve_active_shared_profile(self.hass, self.config_entry)
                        if binding else None
                    )
                    params = _build_dynamic_stop_params(
                        self.hass, self._domain, self.config_entry, opts,
                        vehicle_vin=profile_id if binding else pseudo_vin,
                    ) if not binding or profile_id else {}
                    if params.get("charger_type") == "generic":
                        can_release = True
                        if binding:
                            from .ev_ownership import get_ev_ownerships

                            lease = get_ev_ownerships(self.hass, self.config_entry).get("generic_ev")
                            hold = self.hass.data.get(self._domain, {}).get(
                                self.config_entry.entry_id, {}
                            ).get("scheduled_ev_preserve_state") or {}
                            can_release = bool(
                                params.get("vehicle_id") == "generic_ev"
                                and params.get("logical_vehicle_id") == profile_id
                                and isinstance(lease, dict)
                                and lease.get("active_profile_id") == profile_id
                                and lease.get("owner") == "powersync"
                                and str(lease.get("owner_mode") or "").startswith("price_level")
                                and hold.get("source") == "price_level_charging"
                                and hold.get("active_profile_id") == profile_id
                            )
                        # Retain logical ownership and restart semantics. Unknown
                        # telemetry or an unverified shared lease retains the hold.
                        if can_release:
                            preserve_charging = (
                                _generic_charger_charge_state(self.hass, params) is not False
                            )
                await self.apply_preserve_home_battery(preserve_charging, reason)
                return results

            _LOGGER.debug("No Tesla vehicles discovered for multi-vehicle evaluation")
            await self.apply_preserve_home_battery(False, "No Tesla vehicles discovered")
            return results

        has_vehicle_specific_tesla = any(
            not vehicle["vin"].startswith("ble_") for vehicle in vehicles
        )
        paired_ble_aliases = (
            _paired_ble_aliases_for_fleet_vins(
                self.hass,
                self.config_entry,
                vehicles,
            )
            if has_vehicle_specific_tesla
            else set()
        )

        for vehicle in vehicles:
            vin = vehicle["vin"]
            name = vehicle.get("name", vin)

            # A real VIN uses the first configured BLE prefix as its command
            # fallback. The matching BLE discovery row is therefore a second
            # identifier for the same charger, not an independent vehicle.
            # Suppress it regardless of whether BLE SOC is available; allowing
            # a known-SOC alias to act would reintroduce duplicate starts/stops.
            if vin in paired_ble_aliases:
                reason = (
                    "Tesla BLE control path shares the configured charger with "
                    "another Tesla vehicle; using the vehicle-specific decision"
                )
                results[vin] = (False, reason, "")
                vehicle_state = self._get_or_create_vehicle_state(vin)
                vehicle_state.is_charging = False
                vehicle_state.charging_mode = ""
                vehicle_state.last_decision = "waiting"
                vehicle_state.last_decision_reason = reason
                _LOGGER.debug(
                    "Multi-vehicle decision for %s (%s): should_charge=False, reason=%s",
                    name,
                    vin,
                    reason,
                )
                continue

            # Get charging decision for this vehicle
            decision = await self.get_charging_decision_for_vehicle(vin, current_price_cents)

            should_charge, reason, mode = decision
            vehicle_state = self._get_or_create_vehicle_state(vin)

            results[vin] = decision

            _LOGGER.debug(
                f"Multi-vehicle decision for {name} ({vin}): "
                f"should_charge={should_charge}, reason={reason}"
            )

            # Take action per vehicle
            # An away result is a scope boundary, not a stop decision. Price-level
            # policy only manages charging at home; charging at another location
            # may be owned by the driver or that site's charger automation.
            if not should_charge and vehicle_state.last_decision == "away":
                _LOGGER.info(
                    "Price-level charging leaving %s (%s) alone while away: %s",
                    name,
                    vin,
                    reason,
                )
            elif should_charge and not vehicle_state.is_charging:
                await self._start_charging(mode, reason, vehicle_vin=vin)
            elif not should_charge:
                # Stop only if this executor started the session. External
                # charging and other PowerSync modes (solar surplus, scheduled,
                # auto-schedule) must not be treated as price-level ownership.
                stop_due_to_state = vehicle_state.is_charging

                if stop_due_to_state:
                    await self._stop_charging(reason, vehicle_vin=vin)
                else:
                    active_dynamic_mode = _get_active_dynamic_ev_mode(self.hass, self.config_entry, vin)
                    if active_dynamic_mode and _dynamic_ev_owner_suspended_control(
                        self.hass, self.config_entry, vin
                    ):
                        # That mode suspended its own rate control for an
                        # externally started charge, so it governs nothing.
                        _LOGGER.info(
                            f"Price-level charging no longer deferring to "
                            f"{active_dynamic_mode} for {name} ({vin}): that session "
                            f"suspended its own rate control"
                        )
                        active_dynamic_mode = None
                    if active_dynamic_mode:
                        vehicle_state.last_decision = "waiting"
                        vehicle_state.last_decision_reason = (
                            f"{reason}; {active_dynamic_mode} mode owns the active charging session"
                        )
                        _LOGGER.info(
                            f"Price-level charging leaving {name} ({vin}) alone: "
                            f"{active_dynamic_mode} mode owns the active session"
                        )
                    elif reason == "Price-level charging is disabled":
                        vehicle_state.last_decision = "disabled"
                        vehicle_state.last_decision_reason = reason
                    else:
                        # Price-level remains enabled, so it may enforce the
                        # user's high-price policy against Tesla auto-start.
                        external_charge = await is_ev_actively_charging(
                            self.hass, self.config_entry, vehicle_vin=vin
                        )
                        if external_charge:
                            if _claim_external_charging_ownership(
                                self.hass,
                                self.config_entry,
                                vin,
                                reason="Tesla charging started outside PowerSync Price-Level",
                            ):
                                vehicle_state.last_decision = "external"
                                vehicle_state.last_decision_reason = (
                                    f"{reason}; external charging controls this session"
                                )
                                _LOGGER.info(
                                    "%s (%s) is externally charging; Price-Level is yielding",
                                    name,
                                    vin,
                                )
                            else:
                                await self._stop_charging(reason, vehicle_vin=vin)
                        else:
                            vehicle_state.last_decision = "waiting"
                            vehicle_state.last_decision_reason = reason
            else:
                vehicle_state.last_decision = "charging" if vehicle_state.is_charging else "waiting"
                vehicle_state.last_decision_reason = reason

        any_price_level_charging = any(
            state.is_charging for state in self._vehicle_states.values()
        )
        reason = next(
            (
                state.last_decision_reason
                for state in self._vehicle_states.values()
                if state.is_charging and state.last_decision_reason
            ),
            "No price-level charging active",
        )
        await self.apply_preserve_home_battery(any_price_level_charging, reason)
        return results

    def update_charging_state(self, is_charging: bool, mode: str = "", reason: str = "") -> None:
        """Update internal state when coordinator controls charging."""
        self._state.is_charging = is_charging
        self._state.charging_mode = mode if is_charging else ""
        self._state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            self._state.last_decision_reason = reason

    def update_vehicle_charging_state(
        self,
        vehicle_vin: str,
        is_charging: bool,
        mode: str = "",
        reason: str = ""
    ) -> None:
        """Update per-vehicle state when coordinator controls charging."""
        state = self._get_or_create_vehicle_state(vehicle_vin)
        state.is_charging = is_charging
        state.charging_mode = mode if is_charging else ""
        state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            state.last_decision_reason = reason

    def get_state(self) -> dict:
        """Get current state for API."""
        settings = self._get_settings()

        # Build per-vehicle state info
        from .shared_start_receipt import inactive_profile_for_mode

        inactive_profile, inactive_reason = inactive_profile_for_mode(self.hass, self.config_entry, "price_level")
        vehicle_states = {}
        for vin, state in self._vehicle_states.items():
            waiting = vin == inactive_profile
            vehicle_states[vin] = {
                "is_charging": state.is_charging and not waiting,
                "charging_mode": "" if waiting else state.charging_mode,
                "last_decision": "waiting" if waiting else state.last_decision,
                "last_decision_reason": inactive_reason if waiting else state.last_decision_reason,
            }
        only_waiting = inactive_profile is not None and not any(row["is_charging"] for row in vehicle_states.values())
        return {
            "enabled": settings.get("enabled", False),
            "is_charging": self._state.is_charging and not only_waiting,
            "charging_mode": "" if only_waiting else self._state.charging_mode,
            "last_decision": "waiting" if only_waiting else self._state.last_decision,
            "last_decision_reason": inactive_reason if only_waiting else self._state.last_decision_reason,
            "preserve_home_battery_active": self._preserve_home_battery_active,
            "settings": settings,
            "vehicle_states": vehicle_states,  # Per-vehicle state tracking
        }


# Global price-level charging executor instance
_price_level_executor: Optional[PriceLevelChargingExecutor] = None


def get_price_level_executor() -> Optional[PriceLevelChargingExecutor]:
    """Get the global price-level charging executor instance."""
    return _price_level_executor


def set_price_level_executor(executor: PriceLevelChargingExecutor) -> None:
    """Set the global price-level charging executor instance."""
    global _price_level_executor
    _price_level_executor = executor


# ============================================================================
# SCHEDULED CHARGING EXECUTOR
# ============================================================================

@dataclass
class ScheduledChargingState:
    """State for scheduled charging."""
    is_charging: bool = False
    charging_generation: int = 0
    last_decision: str = "idle"
    last_decision_reason: str = ""


def _observe_scheduled_decision(function):
    """Observe the Scheduled Charging result without changing its policy."""
    from functools import wraps
    @wraps(function)
    async def wrapped(self, current_price_cents, **kwargs):
        observer = None
        settings = {}
        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                settings = dict(self._get_settings())
        except Exception:
            observer = None
        result = await function(self, current_price_cents, **kwargs)
        try:
            if observer is not None:
                reason = result[1]
                code = ('scheduled_disabled' if reason == 'Scheduled charging is disabled' else
                        'outside_schedule' if reason.startswith('Outside schedule') else
                        'unplugged' if reason == 'Vehicle not plugged in' else
                        'away' if reason.startswith('Vehicle not at home') else
                        'price_unavailable' if 'current retail price unavailable' in reason else
                        'price_policy')
                observer.emit('ev', {'event': 'scheduled_policy', 'reason': code,
                    'price_cents': current_price_cents, 'max_price_cents': settings.get('max_price_cents', 30),
                    'start_time': settings.get('start_time', '00:00'), 'end_time': settings.get('end_time', '06:00'),
                    'should_charge': result[0], 'owner_mode': 'scheduled'})
        except Exception:
            pass
        return result
    return wrapped


class ScheduledChargingExecutor:
    """
    Executes scheduled charging based on time window and max price.

    Charges when:
    - Current time is within start_time - end_time window
    - Current price is <= max_price_cents
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._state = ScheduledChargingState()
        self._active_shared_profile_id: Optional[str] = None
        self._preserve_home_battery_active = False
        self._vehicle_results: dict[str, dict] = {}
        self._pending_stops: dict[str, dict] = {}
        self._fleet_vins: list[str] = []
        self._failed_start_scope: tuple[str, Optional[str], Optional[datetime]] | None = None

    def _get_settings(self) -> dict:
        """Get scheduled charging settings from store."""
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        store = entry_data.get("automation_store")
        stored = (getattr(store, "_data", None) or {}).get("scheduled_charging")
        return charging_mode_settings("scheduled_charging", stored)

    def _set_preserve_home_battery_intent(self, reason: str) -> None:
        """Publish scheduled EV preserve intent for the optimiser to execute."""
        entry_data = self.hass.data.setdefault(self._domain, {}).setdefault(
            self.config_entry.entry_id,
            {},
        )
        was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
        entry_data["scheduled_ev_preserve_state"] = {
            "active": True,
            "mode": "no_discharge_charge_allowed",
            "source": "scheduled_charging",
            "reason": reason,
        }
        _notify_ev_preserve_transition(entry_data, was_active)
        if not self._preserve_home_battery_active:
            _LOGGER.info(
                "Scheduled charging: requested home battery preserve mode (%s)",
                reason,
            )
        self._preserve_home_battery_active = True

    def _clear_preserve_home_battery_intent(self, reason: str = "") -> None:
        """Clear scheduled EV preserve intent."""
        entry_data = self.hass.data.get(self._domain, {}).get(
            self.config_entry.entry_id,
            {},
        )
        state = entry_data.setdefault("scheduled_ev_preserve_state", {})
        if state.get("source") not in (None, "scheduled_charging"):
            self._preserve_home_battery_active = False
            return
        price_level = get_price_level_executor()
        if price_level and getattr(price_level, "_preserve_home_battery_active", False):
            was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
            state.update({
                "active": True,
                "mode": "no_discharge_charge_allowed",
                "source": "price_level_charging",
                "reason": reason,
            })
            _notify_ev_preserve_transition(entry_data, was_active)
            self._preserve_home_battery_active = False
            return
        if _restore_active_smart_preserve(self.hass, self.config_entry, state):
            self._preserve_home_battery_active = False
            return
        was_active = bool((entry_data.get("scheduled_ev_preserve_state") or {}).get("active"))
        state.update({
            "active": False,
            "mode": "no_discharge_charge_allowed",
            "source": "scheduled_charging",
            "reason": reason,
        })
        _notify_ev_preserve_transition(entry_data, was_active)
        if not self._preserve_home_battery_active:
            return
        self._preserve_home_battery_active = False
        _LOGGER.info(
            "Scheduled charging: cleared home battery preserve request%s",
            f" ({reason})" if reason else "",
        )

    async def apply_preserve_home_battery(
        self,
        wants_charge: bool,
        reason: str,
    ) -> None:
        """Sync preserve-home-battery mode with the current schedule decision."""
        preserve_enabled = self._get_settings().get("preserve_home_battery", False)
        if wants_charge and preserve_enabled:
            self._set_preserve_home_battery_intent(reason)
        else:
            self._clear_preserve_home_battery_intent(reason)

    def _is_in_time_window(self, start_time_str: str, end_time_str: str) -> bool:
        """Check if current time is within the scheduled window."""
        try:
            now = dt_util.now()  # HA tz; container UTC would mis-trigger schedule windows
            current_time = now.time()

            # Parse start and end times
            start_parts = start_time_str.split(":")
            end_parts = end_time_str.split(":")

            start_time = dt_time(int(start_parts[0]), int(start_parts[1]))
            end_time = dt_time(int(end_parts[0]), int(end_parts[1]))

            if start_time == end_time:
                return False

            # Handle overnight windows (e.g., 22:00 - 06:00)
            if start_time < end_time:
                # Same day window
                return start_time <= current_time < end_time
            else:
                # Overnight window
                return current_time >= start_time or current_time < end_time

        except Exception as e:
            _LOGGER.error(f"Error parsing time window: {e}")
            return False

    def _tesla_session_modes(self) -> dict[str, str]:
        """Exact runtime/lease ids only; never spread a default owner to all cars."""
        from .actions import _dynamic_ev_state
        from .ev_ownership import get_ev_ownerships

        modes = {
            vid: str((state.get("params") or {}).get("owner_mode")
                     or (state.get("params") or {}).get("dynamic_mode") or "dynamic")
            for vid, state in _dynamic_ev_state.get(self.config_entry.entry_id, {}).items()
            if state.get("active")
        }
        # A live lease is authoritative over a superseded controller snapshot.
        modes.update({
            vid: str(lease.get("owner_mode") or lease.get("owner") or "")
            for vid, lease in get_ev_ownerships(self.hass, self.config_entry).items()
            if lease.get("owner")
        })
        return modes

    def _physical_tesla_id(self, vehicle_id: str) -> str:
        from .actions import _canonical_dynamic_tesla_vehicle_id

        # Use the actuator's registry-backed identity even before discovery has
        # run (restored sessions can need cleanup immediately after reload).
        command_id = _canonical_dynamic_tesla_vehicle_id(self.hass, self.config_entry, vehicle_id)
        if command_id and command_id != vehicle_id:
            return command_id
        opts = {**self.config_entry.data, **self.config_entry.options}
        return canonical_tesla_vehicle_id(
            opts, vehicle_id, getattr(self, "_fleet_vins", []),
            _configured_ble_prefixes(self.config_entry, None, hass=self.hass),
        )

    def _tesla_owner_groups(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for vid, mode in self._tesla_session_modes().items():
            groups.setdefault(self._physical_tesla_id(vid), []).append(mode)
        return groups

    def _has_scheduled_tesla_sessions(self) -> bool:
        from .ev_ownership import owner_family
        shared, _ = _selected_shared_coordinated_vehicle(self.hass, self.config_entry)
        if shared:
            return False
        return any(owner_family(mode) == "scheduled" for mode in self._tesla_session_modes().values())

    async def _pending_stop_observed(self, vin: str, pending: dict) -> bool:
        """Observe a later stop without issuing commands or attributing its cause."""
        from .actions import (
            _get_tesla_charging_state, _get_tesla_charging_state_changed_at,
            _get_observed_ev_power_reading_kw, _datetime_is_after,
            _TESLA_NON_CHARGING_STATES, _ACTIVE_EV_POWER_EPSILON_KW,
        )
        params = pending["params"]
        entity = params.get("tesla_charging_state_entity")
        if _get_tesla_charging_state(self.hass, vin, entity) not in _TESLA_NON_CHARGING_STATES:
            return False
        if not _datetime_is_after(
            _get_tesla_charging_state_changed_at(self.hass, vin, entity), pending["at"],
        ):
            return False
        power, available = await _get_observed_ev_power_reading_kw(
            self.hass, vin, params, allow_wall_connector_fallback=False,
        )
        return available and power <= _ACTIVE_EV_POWER_EPSILON_KW

    def _supported_start_scope(self) -> tuple[str, Optional[str], Optional[datetime]] | None:
        """Identify a supported loadpoint and, when shared, its selection episode."""
        from ..const import CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC
        from .shared_loadpoint import (
            binding_for_entry, canonical_shared_loadpoint_id, resolve_active_shared_profile,
        )

        entry = self.config_entry
        opts = {**entry.data, **entry.options}
        charger = _configured_charger_type(opts)
        if (charger == "sigenergy"
                and opts.get(CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC) != SIGENERGY_CHARGER_EVAC):
            return None
        physical = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}.get(charger)
        if physical is None:
            return None
        binding = binding_for_entry(entry)
        if binding is None:
            return physical, None, None
        selected = resolve_active_shared_profile(self.hass, entry)
        if not selected or canonical_shared_loadpoint_id(entry, selected, charger) != physical:
            return None
        selector = self.hass.states.get(binding.connected_vehicle_entity)
        return physical, selected, getattr(selector, "last_changed", None)

    def _failed_start_has_unowned_draw(self, scope: tuple[str, Optional[str], Optional[datetime]]) -> bool:
        """Keep battery intent on measured draw, without adopting charger control."""
        from .actions import (
            DEFAULT_VEHICLE_ID, _dynamic_ev_state, _supported_charger_has_fresh_draw, is_shared_stop_fenced,
        )
        from .ev_ownership import ev_boost_dispatch_in_flight, get_ev_ownership

        physical, selected, selection_changed = scope
        if selected is not None and selection_changed is None:
            return False  # Cannot attribute a shared sample to this selection.
        entry = self.config_entry
        runtimes = _dynamic_ev_state.get(entry.entry_id, {})
        return (
            get_ev_ownership(self.hass, entry, physical)[1] is None
            and not any(runtimes.get(key, {}).get("active") for key in (physical, DEFAULT_VEHICLE_ID))
            and not ev_boost_dispatch_in_flight(self.hass, entry, physical)
            and not is_shared_stop_fenced(self.hass, entry, physical)
            and _supported_charger_has_fresh_draw(
                self.hass, entry, physical, selection_changed=selection_changed,
            )
        )

    def _start_preserve_ready(self, scope: tuple[str, Optional[str], Optional[datetime]], reason: str) -> bool:
        """Recheck force authority and request the ordinary hold before a positive write."""
        settings = self._get_settings()
        if scope != self._supported_start_scope() or not settings.get("enabled"):
            return False
        entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
        if any((entry_data.get(key) or {}).get("active") for key in ("force_discharge_state", "force_charge_state")):
            return False
        optimizer = entry_data.get("optimization_coordinator")
        force_state = getattr(optimizer, "_get_active_force_state", None)
        force = force_state() if callable(force_state) else {}
        if force.get("active") and force.get("type") in {"charge", "discharge"}:
            return False  # Includes a native optimizer force absent from entry data.
        if settings.get("preserve_home_battery"):
            self._set_preserve_home_battery_intent(reason)
        return True

    async def _start_charging(self, reason: str) -> bool:
        """Acquire Scheduled control, then publish only the accepted outcome."""
        scope = self._supported_start_scope()
        shared, selected = _selected_shared_coordinated_vehicle(self.hass, self.config_entry)
        # Keep the first attempt's early request. A retry waits until the
        # charger write boundary instead of toggling the hold during preflight.
        if (not shared or selected) and (scope is None or scope != self._failed_start_scope):
            await self.apply_preserve_home_battery(True, reason)
        success = await self._start_scheduled_tesla_vehicles(reason)
        keep_unowned_draw = False
        if success is None:
            shared, selected = _selected_shared_coordinated_vehicle(
                self.hass, self.config_entry,
            )
            previous_profile = self._active_shared_profile_id
            previous_charging = self._state.is_charging
            if shared and not selected:
                success = False
            else:
                start_scope = scope
                start_options = {}
                if start_scope is not None and self._get_settings().get("preserve_home_battery"):
                    # A refused preflight need not toggle the inverter. Request
                    # the hold before the first write of any authorized retry.
                    start_options["scheduled_start_ready"] = lambda: self._start_preserve_ready(start_scope, reason)
                success = await _start_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    owner_mode="scheduled", reason=reason,
                    vehicle_vin=selected,
                    no_grid_import=self._get_settings().get("no_grid_import", False),
                    allow_ownership_takeover=True, log_prefix="Scheduled charging",
                    **start_options,
                )
            # A failed B handoff must not erase evidence of A's still-owned
            # session; the physical lease/idle fence decides when B can start.
            self._state.is_charging = bool(success) or bool(
                shared and previous_charging and previous_profile
                and previous_profile != selected
            )
            if success and shared:
                self._state.charging_generation += 1
                self._active_shared_profile_id = selected
                _bind_shared_executor_runtime(self, self._state, selected, "scheduled")
            self._state.last_decision = "started" if success else "start_failed"
            self._state.last_decision_reason = reason if success else f"{reason}; start unsuccessful"
            self._failed_start_scope = (
                scope if not success and scope is not None and scope == self._supported_start_scope() else None
            )
            if self._failed_start_scope is not None and self._get_settings().get("preserve_home_battery"):
                keep_unowned_draw = self._failed_start_has_unowned_draw(self._failed_start_scope)
        await self.apply_preserve_home_battery(
            bool(self._state.is_charging) or bool(self._pending_stops) or keep_unowned_draw,
            self._state.last_decision_reason,
        )
        return bool(success)

    async def _start_scheduled_tesla_vehicles(self, reason: str) -> Optional[bool]:
        """Reconcile each physical Tesla's ownership, not just charging telemetry."""
        opts = {**self.config_entry.data, **self.config_entry.options}
        if _configured_charger_type(opts) != "tesla":
            return None
        from .ev_ownership import can_take_over_ev_ownership, owner_family

        discovery_failed = False
        try:
            vehicles = await discover_all_tesla_vehicles(self.hass, self.config_entry)
        except Exception as err:
            _LOGGER.debug("Scheduled charging Tesla discovery unavailable: %s", err)
            vehicles = []
            discovery_failed = True
        if vehicles:
            self._fleet_vins = [
                str(v.get("vin") or v.get("vehicle_id") or "") for v in vehicles
                if not str(v.get("vin") or v.get("vehicle_id") or "").startswith("ble_")
            ]
        elif not discovery_failed and not self._has_scheduled_tesla_sessions() and not self._pending_stops:
            self._vehicle_results = {}
            return None  # The fallback still requires unambiguous resolution.

        physical_id = self._physical_tesla_id
        results: dict[str, dict] = {}
        for vehicle in vehicles:
            vin = physical_id(str(vehicle.get("vin") or vehicle.get("vehicle_id") or ""))
            if not vin or vin in results:
                continue
            results[vin] = {"active": False, "reason": "Vehicle is not eligible"}
            try:
                if await get_ev_location(self.hass, self.config_entry, vehicle_vin=vin) not in ("home", "unknown"):
                    continue
                if not await is_ev_plugged_in(self.hass, self.config_entry, vehicle_vin=vin):
                    continue
                session_modes = self._tesla_session_modes()
                if "_default" in session_modes and vin != "_default":
                    results[vin]["reason"] = "Unresolved default loadpoint ownership"
                    continue
                modes = [mode for vid, mode in session_modes.items()
                         if physical_id(vid) == vin]
                blocked = next((mode for mode in modes if not can_take_over_ev_ownership(
                    mode, "scheduled", allow_takeover=True,
                )), None)
                if blocked:
                    results[vin]["reason"] = f"{blocked} owns this loadpoint"
                    continue
                if modes and all(owner_family(mode) == "scheduled" for mode in modes):
                    # Its dynamic controller owns restart/readback/retry policy.
                    # Re-running start here would reset that controller.
                    results[vin] = {"active": True, "reason": "Scheduled control active"}
                    continue
                if vin in self._pending_stops:
                    results[vin]["reason"] = "Previous stop unconfirmed; awaiting vehicle observation"
                    if not await self._pending_stop_observed(vin, self._pending_stops[vin]):
                        continue
                    self._pending_stops.pop(vin, None)
                success = await _start_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    owner_mode="scheduled", reason=reason, vehicle_vin=vin,
                    no_grid_import=self._get_settings().get("no_grid_import", False),
                    allow_ownership_takeover=True, log_prefix="Scheduled charging",
                )
                results[vin] = {
                    "active": bool(success),
                    "reason": "Scheduled start accepted" if success else "Scheduled start unsuccessful; will retry",
                }
            except Exception as err:
                results[vin]["reason"] = "Scheduled reconciliation unsuccessful; will retry"
                _LOGGER.warning("Scheduled charging reconciliation failed for %s: %s", vin[:8], err)

        # Re-read after every awaited eligibility/start operation. A manual
        # takeover during those awaits must replace even an earlier success.
        for vin, modes in self._tesla_owner_groups().items():
            if modes and all(owner_family(mode) == "scheduled" for mode in modes):
                if not results.get(vin, {}).get("active"):
                    results[vin] = {
                        "active": True,
                        "reason": "Scheduled ownership retained; eligibility unavailable",
                    }
            elif vin in results:
                results[vin] = {"active": False, "reason": "Another mode owns this loadpoint"}
        self._vehicle_results = results
        active = sum(result["active"] for result in results.values())
        self._state.is_charging = active > 0
        self._state.last_decision = "partial" if 0 < active < len(results) else "charging" if active else "start_failed"
        self._state.last_decision_reason = f"{reason}; Scheduled control active for {active}/{len(results)} vehicle(s)"
        return active > 0

    async def _stop_charging(self, reason: str) -> bool:
        """Stop only canonically Scheduled-owned loadpoints; retain uncertain stops."""
        from .ev_ownership import owner_family

        opts = {**self.config_entry.data, **self.config_entry.options}
        stop_state = self._state
        stop_generation = stop_state.charging_generation
        stop_profile = self._active_shared_profile_id
        if _configured_charger_type(opts) == "tesla":
            groups = self._tesla_owner_groups()
            targets = {vin for vin, modes in groups.items()
                       if modes and all(owner_family(mode) == "scheduled" for mode in modes)}
            success = True
            transferred = any(
                any(owner_family(mode) == "scheduled" for mode in modes)
                and any(owner_family(mode) != "scheduled" for mode in modes)
                for modes in groups.values()
            )
            for vin in sorted(targets | set(self._pending_stops)):
                groups = self._tesla_owner_groups()
                modes = groups.get(vin, [])
                if any(owner_family(mode) != "scheduled" for mode in modes):
                    # A foreign alias owns this physical car. End our tracking,
                    # not its charge, even if another alias has a stale lease.
                    self._pending_stops.pop(vin, None)
                    transferred = True
                    continue
                if vin in self._pending_stops:
                    if await self._pending_stop_observed(vin, self._pending_stops[vin]):
                        self._pending_stops.pop(vin, None)
                        if vin not in targets:
                            continue
                    elif vin not in targets:
                        success = False
                        continue  # Teardown released ownership: no unowned retry.
                # Prior stops and observation checks await. Recheck physical
                # aliases at the last synchronous point before stop dispatch.
                groups = self._tesla_owner_groups()
                modes = groups.get(vin, [])
                if any(owner_family(mode) != "scheduled" for mode in modes):
                    self._pending_stops.pop(vin, None)
                    transferred = True
                    continue
                if not modes:
                    success = not bool(self._pending_stops.get(vin)) and success
                    continue
                if "_default" in groups and len(groups) > 1:
                    success = False
                    continue  # Legacy ambiguous ownership must fail closed.
                params = _build_dynamic_stop_params(
                    self.hass, self._domain, self.config_entry, opts, vehicle_vin=vin,
                )
                from .actions import _dynamic_ev_state
                # Preserve exact entity mappings before teardown deletes them.
                runtime = _dynamic_ev_state.get(self.config_entry.entry_id, {}).get(vin, {})
                params = {**params, **(runtime.get("params") or {})}
                attempted_at = datetime.now(timezone.utc)
                stopped = await _stop_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    expected_owner_mode="scheduled", reason=reason,
                    vehicle_vin=vin, log_prefix="Scheduled charging",
                )
                if stopped:
                    self._pending_stops.pop(vin, None)
                else:
                    self._pending_stops.setdefault(vin, {"at": attempted_at, "params": params})
                    success = False
            live_groups = self._tesla_owner_groups()
            self._vehicle_results = {
                vin: {
                    "active": bool(live_groups.get(vin)) and all(
                        owner_family(mode) == "scheduled" for mode in live_groups[vin]
                    ),
                    "reason": (
                        "Stop unconfirmed" if vin in self._pending_stops
                        else "Scheduled control retained" if live_groups.get(vin) and all(
                            owner_family(mode) == "scheduled" for mode in live_groups[vin]
                        ) else "Scheduled control inactive"
                    ),
                }
                for vin in targets | set(self._pending_stops)
            }
            self._state.is_charging = (
                any(result["active"] for result in self._vehicle_results.values())
                if not success else False
            )
        else:
            transferred = False
            shared, selected = _selected_shared_coordinated_vehicle(
                self.hass, self.config_entry,
            )
            if shared and not selected:
                success = False
            else:
                success = await _stop_coordinated_charging(
                    self.hass, self._domain, self.config_entry,
                    expected_owner_mode="scheduled", reason=reason,
                    vehicle_vin=selected,
                    log_prefix="Scheduled charging",
                )
        if (self._state is not stop_state or stop_state.charging_generation != stop_generation
                or (self._active_shared_profile_id is not None
                    and self._active_shared_profile_id != stop_profile)):
            return False
        if not success:
            self._state.last_decision = "stop_failed"
            self._state.last_decision_reason = f"{reason}; stop unconfirmed"
            return False
        self._state.is_charging = False
        self._active_shared_profile_id = None
        self._state.last_decision = "released" if transferred else "stopped"
        self._state.last_decision_reason = f"{reason}; control transferred" if transferred else reason
        self._vehicle_results = {}
        self._clear_preserve_home_battery_intent(reason)
        return True

    @_observe_scheduled_decision
    async def get_charging_decision(
        self, current_price_cents: Optional[float], *, _availability: _RunningAvailabilityCheck | None = None,
    ) -> Tuple[bool, str, str]:
        """
        Get charging decision without taking action.

        Returns:
            Tuple of (should_charge, reason, mode)
            mode is "scheduled"
        """
        settings = self._get_settings()

        # Check if enabled
        if not settings.get("enabled", False):
            self._state.last_decision = "disabled"
            self._state.last_decision_reason = "Scheduled charging is disabled"
            return False, "Scheduled charging is disabled", ""

        # Check if vehicle is at home
        location = await get_ev_location(self.hass, self.config_entry)
        if location not in ("home", "unknown") and not (_availability and _availability.permits(location=location)):
            self._state.last_decision = "away"
            self._state.last_decision_reason = f"Vehicle not at home (location: {location})"
            return False, f"Vehicle not at home ({location})", ""

        # Check if vehicle is plugged in
        plugged_in = await is_ev_plugged_in(self.hass, self.config_entry)
        if not plugged_in and not (_availability and _availability.permits(plug_unreadable=True)):
            self._state.last_decision = "unplugged"
            self._state.last_decision_reason = "Vehicle not plugged in"
            return False, "Vehicle not plugged in", ""

        start_time = settings.get("start_time", "00:00")
        end_time = settings.get("end_time", "06:00")
        max_price = settings.get("max_price_cents", 30)

        # Check if in time window
        in_window = self._is_in_time_window(start_time, end_time)

        if not in_window:
            reason = f"Outside schedule ({start_time}-{end_time})"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

        # In time window - check price.  The coordinator normally supplies a
        # provider-specific current value.  When that value is unavailable,
        # resolve only the timestamp-aligned retail slot from the optimizer;
        # never treat an unknown price as permission to start.
        price_was_missing = current_price_cents is None
        if current_price_cents is None:
            from .ev_pricing import get_current_retail_price

            current_price_cents = get_current_retail_price(
                self.hass,
                self.config_entry.entry_id,
            )
            if current_price_cents is None:
                reason = (
                    f"Scheduled: {start_time}-{end_time}, current retail price unavailable"
                )
                self._state.last_decision = "waiting"
                self._state.last_decision_reason = reason
                return False, reason, ""

        try:
            observer = self.hass.data.get('power_sync', {}).get(self.config_entry.entry_id, {}).get('decision_diagnostics')
            if observer is not None:
                observer.emit('ev', {'event': 'scheduled_price', 'price_cents': current_price_cents,
                    'max_price_cents': max_price, 'price_fallback': price_was_missing})
        except Exception:
            pass
        if _price_within_limit_cents(current_price_cents, max_price):
            reason = f"Scheduled: {start_time}-{end_time}, price {current_price_cents:.1f}c <= {max_price}c"
            self._state.last_decision = "wants_charge"
            self._state.last_decision_reason = reason
            return True, reason, "scheduled"
        else:
            reason = f"Scheduled: {start_time}-{end_time}, but price {current_price_cents:.1f}c > {max_price}c"
            self._state.last_decision = "waiting"
            self._state.last_decision_reason = reason
            return False, reason, ""

    async def evaluate(self, current_price_cents: Optional[float]) -> None:
        """
        Evaluate charging decision (legacy method for standalone use).
        For coordinated mode, use get_charging_decision() instead.
        """
        shared, selected = _selected_shared_coordinated_vehicle(self.hass, self.config_entry)
        decision, availability_hold = await _coordinated_live_decision(self, current_price_cents, selected, "scheduled")
        if decision is None:
            return
        should_charge, reason, mode = decision
        hold = availability_hold or await _hold_coordinated_import_gap(self, selected, "scheduled", decision)
        if hold is not None:
            self._state.last_decision = "charging"
            self._state.last_decision_reason = hold
            return

        if not should_charge:
            self._failed_start_scope = None
        # Take action
        if should_charge and (not self._state.is_charging or _configured_charger_type(
            {**self.config_entry.data, **self.config_entry.options}
        ) == "tesla"):
            await self._start_charging(reason)
        elif not should_charge and (self._state.is_charging or self._pending_stops or self._has_scheduled_tesla_sessions() or (
            shared and selected and self._state.last_decision not in ("away", "unplugged")
            and _matching_shared_mode_owner(self.hass, self.config_entry, selected, "scheduled")
        )):
            await self._stop_charging(reason)
        else:
            await self.apply_preserve_home_battery(should_charge, reason)
            self._state.last_decision = "charging" if self._state.is_charging else "waiting"
            self._state.last_decision_reason = reason

    def update_charging_state(self, is_charging: bool, reason: str = "") -> None:
        """Update internal state when coordinator controls charging."""
        if is_charging and not self._state.is_charging:
            self._state.charging_generation += 1
        self._state.is_charging = is_charging
        if not is_charging:
            self._active_shared_profile_id = None
        self._state.last_decision = "charging" if is_charging else "waiting"
        if reason:
            self._state.last_decision_reason = reason

    def get_state(self) -> dict:
        """Get current state for API."""
        from .shared_start_receipt import inactive_profile_for_mode

        settings = self._get_settings()
        inactive_profile, inactive_reason = inactive_profile_for_mode(self.hass, self.config_entry, "scheduled")
        waiting = inactive_profile is not None
        return {
            "enabled": settings.get("enabled", False),
            "is_charging": self._state.is_charging and not waiting,
            "last_decision": "waiting" if waiting else self._state.last_decision,
            "last_decision_reason": inactive_reason if waiting else self._state.last_decision_reason,
            "preserve_home_battery_active": self._preserve_home_battery_active,
            "settings": settings,
            "vehicle_results": dict(getattr(self, "_vehicle_results", {})),
            "pending_stop_vehicle_ids": sorted(getattr(self, "_pending_stops", {})),
        }


# Global scheduled charging executor instance
_scheduled_charging_executor: Optional[ScheduledChargingExecutor] = None


def get_scheduled_charging_executor() -> Optional[ScheduledChargingExecutor]:
    """Get the global scheduled charging executor instance."""
    return _scheduled_charging_executor


def set_scheduled_charging_executor(executor: ScheduledChargingExecutor) -> None:
    """Set the global scheduled charging executor instance."""
    global _scheduled_charging_executor
    _scheduled_charging_executor = executor


async def _can_stop_external_scheduled_session(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
) -> Tuple[bool, str]:
    """Return whether Scheduled Charging may stop an external session."""
    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    charger_type = _configured_charger_type(opts)
    try:
        from .actions import DEFAULT_VEHICLE_ID
        from .ev_ownership import (
            EXTERNAL_OWNER_MODE, ev_boost_dispatch_in_flight, get_active_ev_owner_mode,
            get_ev_ownership, owner_family,
        )

        physical = {"generic": "generic_ev", "sigenergy": "sigenergy_charger"}.get(charger_type)
        if physical and ev_boost_dispatch_in_flight(hass, config_entry, physical):
            return False, "Boost is starting on the loadpoint"

        active_mode = (
            _get_active_dynamic_ev_mode(hass, config_entry, DEFAULT_VEHICLE_ID)
            or get_active_ev_owner_mode(hass, config_entry, DEFAULT_VEHICLE_ID)
        )
        if active_mode and owner_family(active_mode) != owner_family("scheduled"):
            if active_mode == EXTERNAL_OWNER_MODE and (
                charger_type == "generic" or (
                    charger_type == "sigenergy" and str(opts.get("sigenergy_charger_type") or "evac").lower() == "evac"
                )
            ):
                physical = "generic_ev" if charger_type == "generic" else "sigenergy_charger"
                try:
                    lease_id, lease = get_ev_ownership(hass, config_entry, DEFAULT_VEHICLE_ID)
                    if (lease_id in (physical, DEFAULT_VEHICLE_ID) and lease
                            and lease.get("owner") == EXTERNAL_OWNER_MODE and lease.get("stop_settling")):
                        return False, "awaiting vehicle confirmation of PowerSync's Stop"
                except Exception:
                    pass  # An unavailable description must not turn refusal into permission.
            return False, f"{active_mode} owns the active loadpoint"
    except Exception as err:
        _LOGGER.debug("Scheduled external-stop ownership guard failed: %s", err)

    if charger_type in ("generic", "ocpp", "sigenergy", "zaptec"):
        return True, f"configured {charger_type} home charger"

    location = await get_ev_location(hass, config_entry)
    if location == "home":
        return True, "vehicle is at home"

    return False, f"vehicle location is {location or 'unknown'}"


async def _find_external_scheduled_charging_vehicle(
    hass: "HomeAssistant",
    config_entry: "ConfigEntry",
) -> Tuple[Optional[str], bool, str]:
    """Return the active Tesla VIN that Scheduled Charging may stop."""
    opts = {**getattr(config_entry, "data", {}), **getattr(config_entry, "options", {})}
    charger_type = _configured_charger_type(opts)
    if charger_type in ("generic", "ocpp", "sigenergy", "zaptec"):
        can_stop, reason = await _can_stop_external_scheduled_session(hass, config_entry)
        if not can_stop:
            return None, False, reason
        if await is_ev_actively_charging(hass, config_entry):
            if charger_type in ("generic", "sigenergy"):
                can_stop, reason = await _can_stop_external_scheduled_session(hass, config_entry)
                if not can_stop:
                    return None, False, reason
            if _claim_external_charging_ownership(
                hass,
                config_entry,
                None,
                reason="Charging started outside PowerSync Scheduled Charging",
            ):
                return None, False, "external charging controls the loadpoint"
            return None, True, reason
        return None, False, "no active external scheduled session"

    blocked_reason = ""
    saw_home_vehicle = False
    vehicles = await discover_all_tesla_vehicles(hass, config_entry)
    for vehicle in vehicles:
        vehicle_vin = vehicle.get("vin")
        if not vehicle_vin:
            continue

        try:
            from .ev_ownership import get_active_ev_owner_mode, owner_family

            active_mode = (
                _get_active_dynamic_ev_mode(hass, config_entry, vehicle_vin)
                or get_active_ev_owner_mode(hass, config_entry, vehicle_vin)
            )
            if active_mode and owner_family(active_mode) != owner_family("scheduled"):
                blocked_reason = f"{active_mode} owns the active loadpoint"
                continue
        except Exception as err:
            _LOGGER.debug(
                "Scheduled external-stop ownership guard failed for %s: %s",
                vehicle_vin,
                err,
            )
            continue

        location = await get_ev_location(hass, config_entry, vehicle_vin)
        if location != "home":
            blocked_reason = f"vehicle location is {location or 'unknown'}"
            continue

        saw_home_vehicle = True
        if await is_ev_actively_charging(hass, config_entry, vehicle_vin):
            if _claim_external_charging_ownership(
                hass,
                config_entry,
                vehicle_vin,
                reason="Tesla charging started outside PowerSync Scheduled Charging",
            ):
                return vehicle_vin, False, "external charging controls the loadpoint"
            return vehicle_vin, True, "vehicle is at home"

    if vehicles:
        if saw_home_vehicle:
            return None, False, "no active external scheduled session"
        return None, False, blocked_reason or "no active external scheduled session"

    can_stop, reason = await _can_stop_external_scheduled_session(hass, config_entry)
    if not can_stop:
        return None, False, reason
    if await is_ev_actively_charging(hass, config_entry):
        if _claim_external_charging_ownership(
            hass,
            config_entry,
            None,
            reason="Charging started outside PowerSync Scheduled Charging",
        ):
            return None, False, "external charging controls the loadpoint"
        return None, True, reason
    return None, False, "no active external scheduled session"


# ============================================================================
# EV CHARGING MODE COORDINATOR
# ============================================================================

@dataclass
class ChargingModeDecision:
    """Decision from a charging mode."""
    mode_name: str
    wants_charge: bool
    reason: str
    source: str  # e.g., "price_level_recovery", "scheduled", "smart_schedule"


def _coordinator_owner_mode(modes: List[str]) -> str:
    """Return the owner mode used by the combined EV charging coordinator."""
    if "Scheduled" in modes:
        return "scheduled"
    return modes[0].lower().replace("-", "_") if modes else "ev_coordinator"


class EVChargingModeCoordinator:
    """
    Coordinates multiple EV charging modes using OR logic.

    If ANY enabled mode says "charge", charging starts.
    Only stops when ALL enabled modes say "don't charge".
    """

    def __init__(
        self,
        hass: "HomeAssistant",
        config_entry: "ConfigEntry",
    ):
        from ..const import DOMAIN
        self.hass = hass
        self.config_entry = config_entry
        self._domain = DOMAIN
        self._is_charging = False
        self._active_modes: List[str] = []
        self._last_reason = ""
        self._last_external_scheduled_stop: Optional[Tuple[Optional[str], str, float]] = None

    async def _start_charging(self, modes: List[str], reason: str) -> bool:
        """Start EV charging."""
        owner_mode = _coordinator_owner_mode(modes)
        shared, selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if shared and not selected:
            return False
        success = await _start_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            owner_mode=owner_mode,
            reason=reason,
            vehicle_vin=selected,
            allow_ownership_takeover=True,
            log_prefix="EV Coordinator",
        )
        if not success:
            _LOGGER.warning("EV Coordinator: Failed to start charging")
            return False

        self._is_charging = True
        self._active_modes = modes
        self._last_reason = reason
        self._last_external_scheduled_stop = None
        _LOGGER.info(f"EV Coordinator: Started charging - modes: {modes}, reason: {reason}")
        return True

    async def _stop_charging(self, reason: str) -> bool:
        """Stop EV charging."""
        shared, selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if shared and not selected:
            return False
        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode=_coordinator_owner_mode(self._active_modes),
            reason=reason,
            vehicle_vin=selected,
            log_prefix="EV Coordinator",
        )
        if not success:
            return False

        self._is_charging = False
        self._active_modes = []
        self._last_reason = reason
        _LOGGER.info(f"EV Coordinator: Stopped charging - {reason}")
        return True

    async def _stop_external_scheduled_charging(
        self,
        reason: str,
        vehicle_vin: Optional[str] = None,
    ) -> bool:
        """Stop an externally-started session that violates Scheduled Charging."""
        shared, selected = _selected_shared_coordinated_vehicle(
            self.hass, self.config_entry,
        )
        if shared and (not selected or vehicle_vin not in (None, selected)):
            return False
        success = await _stop_coordinated_charging(
            self.hass,
            self._domain,
            self.config_entry,
            expected_owner_mode="scheduled",
            reason=reason,
            vehicle_vin=selected if shared else vehicle_vin,
            command="stop_scheduled_external",
            stop_untracked=True,
            log_prefix="Scheduled charging",
        )
        if not success:
            return False

        self._is_charging = False
        self._active_modes = []
        self._last_reason = reason
        _LOGGER.info("EV Coordinator: Stopped external scheduled charging - %s", reason)
        return True

    def _external_scheduled_stop_recent(
        self,
        vehicle_vin: Optional[str],
        reason: str,
    ) -> bool:
        """Return true when the same external scheduled stop was just sent."""
        if not self._last_external_scheduled_stop:
            return False
        last_vin, last_reason, last_time = self._last_external_scheduled_stop
        if last_vin != vehicle_vin or last_reason != reason:
            return False
        return (time.monotonic() - last_time) < EXTERNAL_SCHEDULED_STOP_SUPPRESS_SECONDS

    def _record_external_scheduled_stop(
        self,
        vehicle_vin: Optional[str],
        reason: str,
    ) -> None:
        self._last_external_scheduled_stop = (vehicle_vin, reason, time.monotonic())

    async def evaluate(
        self,
        live_status: dict,
        current_price_cents: Optional[float],
    ) -> None:
        """
        Evaluate all charging modes and coordinate start/stop.

        Uses OR logic: if ANY enabled mode wants to charge, charge.
        For Price-Level charging, evaluates all discovered vehicles independently.
        """
        _LOGGER.debug(
            f"EV Coordinator evaluating: price={_format_price_log_value(current_price_cents)}, "
            f"currently_charging={self._is_charging}"
        )

        optimizer_charge_active = False
        # Stop here for discharge or a user force. Only an optimizer-owned
        # charge can coexist with the normal Price-Level allocation checks.
        try:
            entry_data = self.hass.data.get(self._domain, {}).get(self.config_entry.entry_id, {})
            fd_state = entry_data.get("force_discharge_state", {})
            fc_state = entry_data.get("force_charge_state", {})
            optimizer_charge_active = bool(fc_state.get("active") and fc_state.get("source") == "optimizer")
            if fd_state.get("active") or (fc_state.get("active") and not optimizer_charge_active):
                force_type = "discharge" if fd_state.get("active") else "charge"
                _LOGGER.debug(
                    "EV Coordinator: skipping — force %s active", force_type
                )
                return
        except Exception:
            pass  # Don't let force state check break EV evaluation

        # Get price-level executor for multi-vehicle evaluation
        price_level_exec = get_price_level_executor()
        scheduled_exec = None if optimizer_charge_active else get_scheduled_charging_executor()

        # Multi-vehicle evaluation for Price-Level charging
        # This handles per-vehicle start/stop directly
        if price_level_exec:
            vehicle_results = await price_level_exec.evaluate_all_vehicles(current_price_cents)

            # Log per-vehicle decisions
            for vin, (should_charge, reason, mode) in vehicle_results.items():
                _LOGGER.debug(
                    f"EV Coordinator: Vehicle {vin} - should_charge={should_charge}, "
                    f"mode={mode}, reason={reason}"
                )

            # Track successful Price-Level-owned sessions for coordinator state.
            # ``should_charge`` is only the policy intent; a start may have
            # been rejected by another mode's ownership lease.
            vehicle_states = getattr(price_level_exec, "_vehicle_states", {})
            any_price_level_charging = any(
                getattr(vehicle_states.get(vin), "is_charging", False)
                for vin in vehicle_results
            )
        else:
            any_price_level_charging = False
            vehicle_results = {}

        scheduled_active = optimizer_charge_active and "Scheduled" in self._active_modes
        scheduled_stop_unconfirmed = False
        scheduled_reason = self._last_reason if scheduled_active else ""
        if scheduled_exec:
            shared_before, selected_before = _selected_shared_coordinated_vehicle(
                self.hass, self.config_entry,
            )
            decision, scheduled_hold = await _coordinated_live_decision(
                scheduled_exec, current_price_cents, selected_before, "scheduled",
            )
            if decision is None:
                return
            wants_charge, reason, _source = decision
            if (scheduled_hold is None and _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry) == (shared_before, selected_before)):
                scheduled_hold = await _hold_coordinated_import_gap(
                    scheduled_exec, selected_before, "scheduled", decision,
                )
            try:
                from .actions import _record_automated_shared_loadpoint_decision

                _record_automated_shared_loadpoint_decision(
                    self.hass,
                    self.config_entry,
                    allowed=wants_charge,
                    responsible_mode="scheduled",
                    reason=reason,
                    source=_source,
                )
            except Exception as err:
                _LOGGER.debug("Scheduled shared decision ledger record failed: %s", err)
            had_scheduled_control = (
                scheduled_exec._state.is_charging or "Scheduled" in self._active_modes
                or scheduled_exec._pending_stops or scheduled_exec._has_scheduled_tesla_sessions()
                or (shared_before and selected_before
                    and scheduled_exec._state.last_decision not in ("away", "unplugged")
                    and _matching_shared_mode_owner(self.hass, self.config_entry, selected_before, "scheduled"))
            )
            if not wants_charge and scheduled_hold is None:
                scheduled_exec._failed_start_scope = None
            if scheduled_hold is not None:
                scheduled_active = True
                scheduled_exec._state.last_decision = "charging"
                scheduled_exec._state.last_decision_reason = scheduled_hold
            elif wants_charge:
                is_tesla = _configured_charger_type(
                    {**self.config_entry.data, **self.config_entry.options}
                ) == "tesla"
                shared, selected = _selected_shared_coordinated_vehicle(
                    self.hass, self.config_entry,
                )
                if shared and not selected:
                    if scheduled_exec._failed_start_scope is not None and not had_scheduled_control:
                        await scheduled_exec.apply_preserve_home_battery(False, "Shared EV selector unresolved")
                    scheduled_exec._failed_start_scope = None
                    scheduled_active = False
                    scheduled_exec._state.last_decision = "waiting"
                    scheduled_exec._state.last_decision_reason = "Shared EV selector unresolved"
                elif (
                    is_tesla or not scheduled_exec._state.is_charging
                    or (shared and scheduled_exec._active_shared_profile_id != selected)
                ):
                    # A prior A start is not proof that B owns this physical
                    # charger. Retry B through the lease/idle handoff fence.
                    scheduled_active = await scheduled_exec._start_charging(reason)
                else:
                    scheduled_active = True
                    await scheduled_exec.apply_preserve_home_battery(True, reason)
            elif had_scheduled_control:
                # End Scheduled independently of Price-Level on another car.
                stopped = await scheduled_exec._stop_charging(reason)
                scheduled_stop_unconfirmed = not stopped
                scheduled_active = scheduled_exec._state.is_charging
            elif not any_price_level_charging and reason != "Scheduled charging is disabled":
                external_vehicle_vin, external_charge, external_guard_reason = (
                    await _find_external_scheduled_charging_vehicle(
                        self.hass,
                        self.config_entry,
                    )
                )
                if not external_charge and external_guard_reason != "no active external scheduled session":
                    _LOGGER.info(
                        "Scheduled charging leaving external session alone: %s",
                        external_guard_reason,
                    )
                if external_charge:
                    scheduled_reason = reason or "Scheduled charging inactive"
                    if self._external_scheduled_stop_recent(
                        external_vehicle_vin,
                        scheduled_reason,
                    ):
                        _LOGGER.info(
                            "Scheduled charging suppressing repeat external stop for %s: %s",
                            external_vehicle_vin or "configured charger",
                            scheduled_reason,
                        )
                    else:
                        _LOGGER.info(
                            "Scheduled charging stopping external session: %s",
                            scheduled_reason,
                        )
                        if await self._stop_external_scheduled_charging(
                            scheduled_reason,
                            vehicle_vin=external_vehicle_vin,
                        ):
                            self._record_external_scheduled_stop(
                                external_vehicle_vin,
                                scheduled_reason,
                            )
                            scheduled_exec.update_charging_state(False, scheduled_reason)
                            scheduled_exec._state.last_decision = "stopped"
                            scheduled_exec._state.last_decision_reason = scheduled_reason
                else:
                    self._last_external_scheduled_stop = None
            if not wants_charge and not scheduled_active and not scheduled_stop_unconfirmed and not scheduled_exec._pending_stops:
                await scheduled_exec.apply_preserve_home_battery(False, reason)
            scheduled_reason = scheduled_exec._state.last_decision_reason or reason

        self._active_modes = []
        reasons = []
        if scheduled_active:
            self._active_modes.append("Scheduled")
            reasons.append(scheduled_reason)
        if any_price_level_charging:
            self._active_modes.append("Price-Level")
            reasons.append("Per-vehicle Price-Level charging active")
        self._is_charging = bool(self._active_modes)
        self._last_reason = " | ".join(reasons) or scheduled_reason

    def get_state(self) -> dict:
        """Get coordinator state for API."""
        from .shared_start_receipt import inactive_profile_for_mode

        active_modes = []
        inactive_reason = None
        for label in self._active_modes:
            profile, reason = inactive_profile_for_mode(self.hass, self.config_entry, _coordinator_owner_mode([label]))
            if profile is not None and label == "Price-Level":
                price = get_price_level_executor()
                if price is not None and price.config_entry is self.config_entry and any(
                    vin != profile and state.is_charging for vin, state in price._vehicle_states.items()
                ):
                    profile = None  # Don't hide another vehicle's Price-Level charge.
            if profile is not None:
                inactive_reason = reason
            else:
                active_modes.append(label)
        inactive = inactive_reason is not None and not active_modes
        return {
            "is_charging": self._is_charging and not inactive,
            "active_modes": active_modes,
            "last_reason": inactive_reason if inactive else self._last_reason,
        }


# Global coordinator instance
_ev_charging_coordinator: Optional[EVChargingModeCoordinator] = None


def get_ev_charging_coordinator() -> Optional[EVChargingModeCoordinator]:
    """Get the global EV charging mode coordinator instance."""
    return _ev_charging_coordinator


def set_ev_charging_coordinator(coordinator: EVChargingModeCoordinator) -> None:
    """Set the global EV charging mode coordinator instance."""
    global _ev_charging_coordinator
    _ev_charging_coordinator = coordinator


def _bind_shared_executor_runtime(executor: Any, state: Any, profile: str | None, family: str) -> None:
    """Bind an accepted executor generation to its exact owned runtime."""
    if not profile:
        return
    from .actions import _dynamic_ev_state
    from .ev_ownership import get_ev_ownership, owner_family
    from .shared_loadpoint import canonical_shared_loadpoint_id

    physical = canonical_shared_loadpoint_id(executor.config_entry, profile)
    if not physical:
        return
    runtime = _dynamic_ev_state.get(executor.config_entry.entry_id, {}).get(physical)
    lease_id, lease = get_ev_ownership(executor.hass, executor.config_entry, physical)
    if (not isinstance(runtime, dict) or runtime.get("active_profile_id") != profile
            or lease_id != physical or not lease or lease.get("owner") != "powersync"
            or lease.get("active_profile_id") != profile
            or owner_family(lease.get("owner_mode")) != family):
        return
    runtime["executor_stop_snapshot"] = {
        "executor": executor, "state": state, "profile": profile,
        "family": family, "generation": state.charging_generation,
        "complete": _complete_shared_executor_stop,
    }


def _capture_shared_executor_stop(config_entry: Any, lease: dict, *, standalone_loadpoint: str | None = None) -> dict | None:
    """Capture only the outgoing executor generation named by the fenced lease."""
    from .ev_ownership import owner_family

    if lease.get("owner") != "powersync":
        return None
    profile = lease.get("active_profile_id") or standalone_loadpoint
    family = owner_family(lease.get("owner_mode"))
    if not profile:
        return None
    if family == "smart_schedule":
        executor = get_auto_schedule_executor()
        state = getattr(executor, "_state", {}).get(profile) if executor else None
    elif family == "scheduled":
        executor = get_scheduled_charging_executor()
        state = getattr(executor, "_state", None) if executor else None
        if getattr(executor, "_active_shared_profile_id", None) != (None if standalone_loadpoint else profile):
            return None
    elif family == "price_level":
        executor = get_price_level_executor()
        state = getattr(executor, "_vehicle_states", {}).get(profile) if executor else None
    else:
        return None
    if (executor is None or state is None or not state.is_charging
            or getattr(getattr(executor, "config_entry", None), "entry_id", None)
            != config_entry.entry_id):
        return None
    return {"executor": executor, "state": state, "profile": profile, "standalone": standalone_loadpoint is not None,
            "family": family, "generation": state.charging_generation,
            "complete": _complete_shared_executor_stop}


def _complete_shared_executor_stop(config_entry: Any, snapshot: dict | None) -> None:
    """Clear bookkeeping for the matching confirmed stop, never another episode."""
    if not snapshot:
        return
    executor, state = snapshot["executor"], snapshot["state"]
    profile, family = snapshot["profile"], snapshot["family"]
    reason = "Off-grid Stop accepted" if snapshot.get("standalone") else "Shared stop confirmed"
    if (getattr(getattr(executor, "config_entry", None), "entry_id", None) != config_entry.entry_id
            or state.charging_generation != snapshot["generation"]):
        return
    if family == "smart_schedule":
        if get_auto_schedule_executor() is not executor or executor._state.get(profile) is not state:
            return
        state.is_charging = False
        state.started_at = None
        state.current_window = None
        executor._clear_active_charging_preserve_intent(profile, reason)
        if state.curtailment_override_active:
            executor.__dict__.setdefault("_settled_curtailment_cleanup", []).append(snapshot)
    elif family == "scheduled":
        if (get_scheduled_charging_executor() is not executor or executor._state is not state
                or executor._active_shared_profile_id != (None if snapshot.get("standalone") else profile)):
            return
        state.is_charging = False
        executor._active_shared_profile_id = None
        executor._clear_preserve_home_battery_intent(reason)
        coordinator = get_ev_charging_coordinator()
        if (coordinator and getattr(coordinator.config_entry, "entry_id", None) == config_entry.entry_id
                and "Scheduled" in coordinator._active_modes):
            coordinator._active_modes = [m for m in coordinator._active_modes if m != "Scheduled"]
            coordinator._is_charging = bool(coordinator._active_modes)
    elif family == "price_level":
        if (get_price_level_executor() is not executor
                or executor._vehicle_states.get(profile) is not state):
            return
        state.is_charging = False
        state.charging_mode = ""
        state.pending_shared_stop = None


async def async_cleanup_settled_shared_executors(config_entry: Any) -> None:
    """Run deferred ancillary cleanup outside the physical transition lock."""
    executor = get_auto_schedule_executor()
    if (executor is None or getattr(executor.config_entry, "entry_id", None) != config_entry.entry_id):
        return
    queued = executor.__dict__.pop("_settled_curtailment_cleanup", [])
    for snapshot in queued:
        state, profile = snapshot["state"], snapshot["profile"]
        if (executor._state.get(profile) is not state or state.is_charging
                or state.charging_generation != snapshot["generation"]):
            continue
        from .ev_ownership import get_ev_ownerships
        if get_ev_ownerships(executor.hass, config_entry):
            executor.__dict__.setdefault("_settled_curtailment_cleanup", []).append(snapshot)
            continue
        await executor._restore_curtailment(state)
