"""Verified grid-to-battery AC input for a single native hybrid inverter."""
from __future__ import annotations

from collections.abc import Mapping

from .const import CONF_OPTIMIZATION_NATIVE_AC_INPUT_LIMIT_W
from .native_ac_output import native_ac_topology_is_attested

_VERIFIED_INPUT_W = {"SigenStor EC 10.0 SP AU": 10_000}


def _sigen_devices(hass, entry_id):
    from homeassistant.helpers import device_registry

    return device_registry.async_entries_for_config_entry(
        device_registry.async_get(hass), entry_id,
    )


def native_ac_input_limit(hass, entry, ev_charge_plan=None, fixed_ev_load_w=None):
    """Use an explicit rating or identify the exact model on the same Modbus plant.

    Do not infer input from the output nameplate, site limit, ESS charge rating,
    or an unrelated Sigenergy device in the HA registry.
    """
    if not native_ac_topology_is_attested(entry, ev_charge_plan, fixed_ev_load_w):
        return None
    values = {**entry.data, **entry.options}
    if values.get("sigenergy_charger_enabled") and str(values.get("sigenergy_charger_type") or "").lower() != "evac":
        return None  # An enabled DC (or unresolved) charger is outside the AC model.
    if CONF_OPTIMIZATION_NATIVE_AC_INPUT_LIMIT_W in values:
        try:
            rating = values[CONF_OPTIMIZATION_NATIVE_AC_INPUT_LIMIT_W]
            if isinstance(rating, bool):
                return None
            limit = int(float(rating))
        except (TypeError, ValueError, OverflowError):
            return None
        return limit if limit > 0 else None

    entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    host = values.get("sigenergy_modbus_host")
    if not callable(entries) or not host:
        return None
    endpoint = (host, values.get("sigenergy_modbus_port", 502), values.get("sigenergy_modbus_slave_id", 247))
    matches = []
    for plant in entries("sigen"):
        connection = plant.data.get("plant_connection")
        if isinstance(connection, Mapping) and tuple(connection.get(k) for k in ("host", "port", "slave_id")) == endpoint:
            matches.append((plant, connection))
    if len(matches) != 1:
        return None
    plant, connection = matches[0]
    inverter_ids = connection.get("inverter_slave_ids")
    # Sigen stores a single Modbus inverter as an integer on some entries.
    if type(inverter_ids) is int:
        inverter_ids = (inverter_ids,)
    configured = plant.data.get("inverter_connections")
    if (not isinstance(inverter_ids, (tuple, list)) or len(inverter_ids) != 1
            or type(inverter_ids[0]) is not int or not 1 <= inverter_ids[0] <= 247
            or not isinstance(configured, (tuple, list, Mapping)) or len(configured) != 1):
        return None
    devices = [d for d in _sigen_devices(hass, plant.entry_id)
               if d.manufacturer == "Sigenergy" and d.model in _VERIFIED_INPUT_W
               and d.disabled_by is None and any(domain == "sigen" for domain, _ in d.identifiers)]
    return _VERIFIED_INPUT_W[devices[0].model] if len(devices) == 1 else None


def grid_charge_headroom_w(site_limit_w, ac_input_w, site_ac_load_w):
    """Signed site headroom: a negative value needs PV just to cover AC load."""
    if site_limit_w is None:
        return ac_input_w
    site_room = site_limit_w - site_ac_load_w
    return site_room if ac_input_w is None else min(site_room, ac_input_w)
