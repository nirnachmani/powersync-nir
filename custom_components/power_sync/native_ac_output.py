"""Attested native AC path shared by site planning and live Solar control."""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, cast


def native_ac_output_limit(
    entry: Any | None,
    ev_charge_plan: Any | None,
    fixed_ev_load_w: list[float] | None,
) -> int | None:
    """Return an attested native-hybrid limit only for a known-safe load mix.

    The coordinator has no source-of-truth topology discovery.  In particular,
    a PCC/DNSP export cap says nothing about the inverter's AC rating.  An
    explicit attestation and a positive rating are therefore mandatory.  EVAC
    is the only EV plan whose AC topology is identified by current source;
    either its physical identity or a logical profile on that exact binding
    is supported. DC, unresolved and unmetered overlays fail closed.
    """
    if not native_ac_topology_is_attested(entry, ev_charge_plan, fixed_ev_load_w):
        return None
    values = {**entry.data, **entry.options}
    try:
        limit_w = int(float(values.get("optimization_native_ac_output_limit_w")))
    except (TypeError, ValueError, OverflowError):
        return None
    return limit_w if limit_w > 0 else None


def native_ac_topology_is_attested(entry, ev_charge_plan, fixed_ev_load_w) -> bool:
    if entry is None:
        return False
    data = getattr(entry, "data", {}) or {}
    options = getattr(entry, "options", {}) or {}
    values = {**data, **options}
    if (values.get("battery_system") != "sigenergy"
            or values.get("optimization_native_ac_output_single_hybrid_attested") is not True):
        return False

    # A fixed overlay is not represented by the optimizer's AC EV decision
    # variable, so its DC/third-party composition cannot be verified here.
    if fixed_ev_load_w is not None:
        for value in fixed_ev_load_w:
            try:
                if not math.isfinite(float(value)) or float(value) > 0:
                    return False
            except (TypeError, ValueError, OverflowError):
                return False

    plans = ev_charge_plan or ()
    if not isinstance(plans, (tuple, list)):
        plans = (plans,)
    for plan in plans:
        if values.get("sigenergy_charger_enabled") is not True:
            return False
        if (values.get("generic_charger_enabled") or
                str(values.get("sigenergy_charger_type") or "").lower() != "evac"):
            return False
        vehicle = getattr(plan, "vehicle_id", None)
        if vehicle != "sigenergy_charger":
            from .automations.shared_loadpoint import canonical_shared_loadpoint_id

            if canonical_shared_loadpoint_id(entry, vehicle) != "sigenergy_charger":
                return False
    return True


def running_solar_first_slot_load_kw(hass, entry, plans, request, timestamps, *, now: datetime) -> float | None:
    """Use observed AC demand for an already-running, fully solar current slot.

    The caller verifies native AC topology. This is a load observation, not a
    PV estimate or an authorization to ramp. Future slots keep their forecast.
    """
    from .automations.ev_ownership import get_ev_ownership
    from .automations.shared_opportunity import opportunity_is_in_first_slot
    from .ev_load import is_current_ev_power_observation

    if (len(plans) != 1 or not isinstance(request, dict) or request.get('mode') != 'solar_surplus'
            or request.get('allow_grid') is not False or request.get('allow_battery') is not False
            or request.get('economic_solar') is not None or not request.get('solar_session')
            or not opportunity_is_in_first_slot(timestamps[:2], now=now, decided_at=request.get('decided_at'))):
        return None
    plan = plans[0]
    if (plan.vehicle_id != request.get('profile') or not plan.optional_only
            or not plan.solar_priority_now or plan.opportunity_power_kw <= 0):
        return None
    site = hass.data.get('power_sync', {}).get(entry.entry_id, {})
    if (site.get('_shared_opportunity_request') is not request or site.get('solar_ev_load_probe')
            or getattr(site.get('solar_ev_headroom'), 'lease', None)
            or (site.get('solar_production_stop') or {}).get('restore_required')):
        return None
    loadpoint, lease = get_ev_ownership(hass, entry, 'sigenergy_charger')
    if (loadpoint != 'sigenergy_charger' or not lease or lease.get('owner') != 'powersync'
            or lease.get('owner_mode') != 'solar_surplus' or lease.get('session_id') != request['solar_session']
            or lease.get('active_profile_id') != plan.vehicle_id):
        return None
    native = site.get('sigenergy_coordinator')
    if native is None or not native.last_update_success:
        return None
    data = native.data or {}
    at = data.get('evac_plant_observed_at')
    evidence = data.get('telemetry_observed_at') or {}
    if (at != data.get('evac_site_observed_at') or evidence.get('battery_level') != at
            or evidence.get('battery_power') != at
            or not is_current_ev_power_observation(at, at=now, max_age=timedelta(seconds=30))):
        return None
    if (data.get('battery_level') != 100 or data.get('solar_power_valid') is False
            or data.get('third_party_pv_power_kw', 0) != 0):
        return None
    powers = tuple(data.get(key) for key in (
        'solar_power', 'grid_power', 'battery_power', 'site_load_power',
        'evac_power_at_site_sample', 'export_limit_kw',
    ))
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
               for value in powers):
        return None
    pv, grid, battery, site_load, ev, export = cast(tuple[float, float, float, float, float, float], powers)
    if (not 0 <= export <= 0.05 or not -0.25 <= grid <= 0.10 or abs(battery) > 0.05
            or pv <= 0 or ev <= 0.05 or site_load < ev
            or abs(pv + grid + battery - site_load) > 0.15):
        return None
    return site_load - ev
