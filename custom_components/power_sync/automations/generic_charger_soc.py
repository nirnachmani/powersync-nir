"""Helpers for owner-configured charger EV state of charge sensors."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..const import (
    CONF_GENERIC_CHARGER_ENABLED,
    CONF_GENERIC_CHARGER_SOC_ENTITY,
    CONF_GENERIC_CHARGER_SOC_ENTITY_2,
    CONF_OCPP_ENABLED,
    CONF_SIGENERGY_CHARGER_ENABLED,
    CONF_SIGENERGY_CHARGER_TYPE,
    CONF_ZAPTEC_STANDALONE_ENABLED,
    CONF_ZAPTEC_USERNAME,
    SIGENERGY_CHARGER_EVAC,
)


UNAVAILABLE_STATES = {"", "unavailable", "unknown", "none", "None"}


def generic_charger_soc_entities(opts: Mapping[str, Any]) -> list[str]:
    """Return configured generic charger SOC entities in priority order."""
    entities: list[str] = []
    for key in (CONF_GENERIC_CHARGER_SOC_ENTITY, CONF_GENERIC_CHARGER_SOC_ENTITY_2):
        entity_id = str(opts.get(key) or "").strip()
        if entity_id:
            entities.append(entity_id)
    return entities


def _valid_soc(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if text in UNAVAILABLE_STATES or text.lower() in UNAVAILABLE_STATES:
        return None
    try:
        soc = float(text)
    except (TypeError, ValueError):
        return None
    if 0 <= soc <= 100:
        return soc
    return None


def _soc_from_state(state: Any) -> float | None:
    """Accept percentage states, preserving legacy sensors without units."""
    unit = (getattr(state, "attributes", {}) or {}).get("unit_of_measurement")
    if unit is not None and str(unit).strip().lower() not in ("", "%", "percent"):
        return None
    return _valid_soc(getattr(state, "state", None))


def resolve_generic_charger_soc(hass: Any, opts: Mapping[str, Any]) -> float | None:
    """Return the first valid generic charger SOC from primary then fallback."""
    return read_charger_soc(hass, generic_charger_soc_entities(opts))


def read_charger_soc(hass: Any, entities: list[str]) -> float | None:
    """Read the first valid percentage from an ordered same-car sensor pair."""
    for entity_id in entities:
        state = hass.states.get(entity_id)
        if state is None:
            continue
        soc = _soc_from_state(state)
        if soc is not None:
            return soc
    return None


def standalone_evac_soc_entities(entry: Any, vehicle_id: str | None) -> list[str]:
    """Return the same-car sensor pair only for an unshared, unambiguous EVAC."""
    if entry is None or vehicle_id not in (None, "_default", "ev", "sigenergy_charger"):
        return []
    opts = {**entry.data, **entry.options}
    if (
        not opts.get(CONF_SIGENERGY_CHARGER_ENABLED)
        or opts.get(CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC) != SIGENERGY_CHARGER_EVAC
        or opts.get(CONF_GENERIC_CHARGER_ENABLED)
        or opts.get(CONF_OCPP_ENABLED)
        or (opts.get(CONF_ZAPTEC_STANDALONE_ENABLED) and opts.get(CONF_ZAPTEC_USERNAME))
    ):
        return []

    from .shared_loadpoint import binding_for_entry

    if binding_for_entry(entry) is not None:
        return []
    return generic_charger_soc_entities(opts)


def resolve_standalone_evac_soc(
    hass: Any, entry: Any, vehicle_id: str | None,
) -> float | None:
    """Re-read HA's source; owner sensors are never Modbus telemetry."""
    return read_charger_soc(hass, standalone_evac_soc_entities(entry, vehicle_id))
