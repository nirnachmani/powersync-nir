"""Attested native AC path shared by site planning and live Solar control."""
from __future__ import annotations

import math
from typing import Any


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
