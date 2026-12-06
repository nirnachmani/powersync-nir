"""Helpers for normalizing coordinator power data for EV automation."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
import math

from ..ev_load import EvLoadQuality, ObservedEvLoadSnapshot, is_current_ev_power_observation


# Order is the existing EV-control coordinator preference.
SITE_LIVE_STATUS_COORDINATOR_KEYS = (
    "tesla_coordinator",
    "sigenergy_coordinator",
    "sungrow_coordinator",
    "foxess_coordinator",
    "goodwe_coordinator",
    "alphaess_coordinator",
    "esy_sunhome_coordinator",
    "solax_coordinator",
    "saj_h2_coordinator",
    "fronius_reserva_coordinator",
    "neovolt_coordinator",
    "solaredge_coordinator",
    "anker_solix_coordinator",
    "custom_energy_coordinator",
)


def _snapshot_max_age(coordinator: Any) -> timedelta:
    interval = getattr(coordinator, "update_interval", None)
    return max(interval * 4 if interval is not None else timedelta(seconds=120),
               timedelta(seconds=60))


def _snapshot_age(now: datetime, observed_at: datetime) -> timedelta:
    if now.tzinfo is None and observed_at.tzinfo is not None:
        now = now.replace(tzinfo=observed_at.tzinfo)
    elif now.tzinfo is not None and observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=now.tzinfo)
    return now - observed_at


def coordinator_snapshot_is_usable(coordinator: Any, now: datetime) -> bool:
    """Validate a cached normalized snapshot before relying on its power."""
    if getattr(coordinator, "last_update_success", None) is not True:
        return False
    data = getattr(coordinator, "data", None)
    if (not isinstance(data, dict) or data.get("telemetry_ready") is False
            or data.get("grid_power_valid") is False):
        return False
    for key in ("grid_power", "solar_power", "battery_power"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return False
    try:
        stale_after = _snapshot_max_age(coordinator)
        for observed_at in (getattr(coordinator, "last_update_success_time", None), data.get("last_update")):
            if (observed_at is not None
                    and not -timedelta(seconds=5) <= _snapshot_age(now, observed_at) <= stale_after):
                return False
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False
    return True


def _fronius_source_is_fresh(coordinator: Any, site: dict[str, Any], now: datetime) -> bool:
    """Retained Fronius source values cannot steer existing load-following."""
    if site.get("telemetry_ready") is not True:
        return False
    observed = site.get("telemetry_observed_at")
    if observed is None:
        return True  # Compatibility with older bridge snapshots.
    if not isinstance(observed, dict):
        return False
    try:
        max_age = _snapshot_max_age(coordinator)
        return all(
            -timedelta(seconds=5) <= _snapshot_age(now, observed[key]) <= max_age
            for key in ("load_power", "grid_power", "battery_power")
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def site_live_status(
    entry_data: Mapping[str, Any], now: datetime,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Return normalized status, its raw source, and whether a coordinator exists."""
    configured = False
    for key in SITE_LIVE_STATUS_COORDINATOR_KEYS:
        coordinator = entry_data.get(key)
        if coordinator is None:
            continue
        configured = True
        if not coordinator_snapshot_is_usable(coordinator, now):
            continue
        site = coordinator.data
        if key == "fronius_reserva_coordinator" and not _fronius_source_is_fresh(coordinator, site, now):
            continue
        status = coordinator_data_to_ev_live_status(site)
        # Normal external AC production cannot erase the hybrid's own limit.
        if entry_data.get("inverter_last_state") == "curtailed":
            status["is_curtailed"] = True
            status["ac_production_curtailed"] = True
        return status, site, True
    return None, None, configured


def site_surplus_inputs(
    entry_data: Mapping[str, Any], now: datetime,
) -> tuple[dict[str, Any] | None, float]:
    """Give views the validated site sample and its time-paired measured EV load."""
    live_status, site, _ = site_live_status(entry_data, now)
    if live_status is None or site is None:
        return None, 0.0
    draw_kw = measured_ev_draw_for_surplus(site, entry_data.get("observed_ev_load_snapshot"), now=now)
    # The draw is already paired; do not apply drift for a different EV reading.
    live_status.pop("ev_power_at_site_sample", None)
    return live_status, draw_kw


def measured_ev_draw_for_surplus(
    site: dict[str, Any], observation: ObservedEvLoadSnapshot | None, *, now: datetime,
) -> float:
    """Return measured draw near the site sample, never a charger command."""
    site_at = site.get("last_update")
    if not is_current_ev_power_observation(site_at, at=now):
        return 0.0
    for key in ("grid_power", "battery_power"):
        value = site.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return 0.0

    def paired(at: datetime | None) -> bool:
        skew = timedelta(seconds=15)
        return is_current_ev_power_observation(at, at=now) and (
            is_current_ev_power_observation(at, at=site_at, max_age=skew)
            or is_current_ev_power_observation(site_at, at=at, max_age=skew)
        )

    # Sigenergy's native sample is already pinned to the plant meter read.
    # Do not add an independently collected copy of the same loadpoint to it.
    evac_kw = site.get("evac_power_at_site_sample")
    if (isinstance(evac_kw, (int, float)) and not isinstance(evac_kw, bool)
            and math.isfinite(evac_kw) and evac_kw > 0.05 and paired(site.get("evac_site_observed_at"))):
        return float(evac_kw)
    if (isinstance(observation, ObservedEvLoadSnapshot) and observation.quality == EvLoadQuality.COMPLETE
            and observation.components and paired(observation.observed_at)
            and all(paired(component.observed_at) for component in observation.components)):
        return max(0.0, observation.power_kw) if math.isfinite(observation.power_kw) else 0.0
    return 0.0


def _native_zero_export(data: dict[str, Any]) -> bool:
    """Recognize an actual site-export register readback, including WiNet-S's floor."""
    for key, scale, enabled in (
        ("export_limit_kw", 1000.0, True),
        ("export_limit_w", 1.0, data.get("export_limit_enabled") is True),
    ):
        value = data.get(key)
        if not enabled or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        watts = value * scale
        if math.isfinite(watts) and 0 <= watts <= 50:
            return True
    return False


def _kw_to_w(value: Any) -> float:
    """Convert coordinator kW values to watts, treating missing values as 0."""
    try:
        return float(value or 0) * 1000
    except (TypeError, ValueError):
        return 0.0


def _optional_kw_to_w(value: Any) -> float | None:
    """Convert coordinator kW values to watts without inventing missing data."""
    if value is None:
        return None
    try:
        return float(value) * 1000
    except (TypeError, ValueError):
        return None


def _known_battery_percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value <= 100 else None


def known_home_battery_soc(live_status: Mapping[str, Any]) -> float | None:
    """Read a valid home battery percent without inventing an empty battery."""
    return _known_battery_percent(live_status.get("battery_soc"))


def coordinator_data_to_ev_live_status(data: dict[str, Any]) -> dict[str, Any]:
    """Convert coordinator data into the EV automation live_status shape.

    TeslaEnergyCoordinator, Sigenergy, Sungrow, and the other site coordinators
    expose power fields in kW. EV automation math expects these fields in watts.
    """
    load_power = data.get("load_power")
    site_load_power = (
        data.get("site_load_power")
        if "site_load_power" in data
        else load_power
    )
    native_zero_export = _native_zero_export(data)
    return {
        "battery_soc": _known_battery_percent(data.get("battery_level")),
        "grid_power": _kw_to_w(data.get("grid_power", 0)),
        "solar_power": (
            None if data.get("solar_power_valid") is False
            else _kw_to_w(data.get("solar_power", 0))
        ),
        "battery_power": _kw_to_w(data.get("battery_power", 0)),
        # Home Load deliberately becomes unavailable when an active EV power
        # observation is stale.  Preserve that absence: zero is a real
        # measurement and must not be synthesized for displays or controls.
        "load_power": _optional_kw_to_w(load_power),
        "site_load_power": _optional_kw_to_w(site_load_power),
        "ev_power": _kw_to_w(data.get("ev_power", 0)),
        # EV power as it stood when the site aggregate above was last measured.
        # Absent for coordinators whose telemetry is single-vintage already.
        "ev_power_at_site_sample": _optional_kw_to_w(
            data.get("ev_power_at_site_sample")
        ),
        "evac_power_at_site_sample": _optional_kw_to_w(data.get("evac_power_at_site_sample")),
        "evac_site_observed_at": data.get("evac_site_observed_at"),
        "evac_plant_observed_at": data.get("evac_plant_observed_at"),
        "home_load_basis": data.get("home_load_basis", "includes_ev"),
        "is_curtailed": bool(data.get("is_curtailed", False)) or native_zero_export,
        "native_zero_export": native_zero_export,
        "ac_production_curtailed": False,
        "site_observed_at": data.get("last_update"),
        "site_measured_at": data.get("site_measured_at") or data.get("last_update"),
    }
