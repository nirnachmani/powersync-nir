"""EV charging policy on a confirmed Sigenergy plant island."""

from ..const import (
    CONF_EV_PAUSE_DURING_GRID_OUTAGE,
    CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
    CONF_MONITORING_MODE,
    DOMAIN,
)

GRID_OUTAGE_REASON = "Sigenergy is off-grid; automatic EV charging is paused"
GRID_OUTAGE_OWNER_FAMILIES = frozenset({"scheduled", "price_level", "smart_schedule"})
STOP_ALL_RETRY_SECONDS = 60
STOP_ALL_CONFIRM_SECONDS = 300


def _options(entry):
    return {**getattr(entry, "data", {}), **getattr(entry, "options", {})}


def _stop_all_enabled(options):
    return options.get(CONF_EV_STOP_ALL_DURING_GRID_OUTAGE) is True and not options.get(CONF_MONITORING_MODE, False)


def ev_outage_stops_all_charging(hass, entry):
    return _stop_all_enabled(_options(entry)) and ev_grid_outage_active(hass, entry)


def ev_grid_outage_active(hass, entry):
    """Unknown data neither begins nor releases the hold for this plant."""
    if hass is None or entry is None:
        return False
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    plant = data.get("sigenergy_coordinator")
    if plant is None:
        return False
    options = _options(entry)
    if options.get(CONF_EV_PAUSE_DURING_GRID_OUTAGE, True) is not True and not _stop_all_enabled(options):
        return False
    previous_plant, islanded = data.get("_ev_grid_outage_hold", (None, False))
    if previous_plant is not plant:
        islanded = False
    readings = getattr(plant, "data", None)
    if getattr(plant, "last_update_success", False) and isinstance(readings, dict):
        code = readings.get("on_off_grid_status")
        if type(code) is int and code in (0, 1, 2):
            islanded = code != 0
    data["_ev_grid_outage_hold"] = (plant, islanded)
    return islanded


def supported_outage_charger(entry, params):
    charger = params.get("charger_type")
    if charger == "sigenergy":
        return (params.get("sigenergy_charger_type") or _options(entry).get("sigenergy_charger_type") or "evac") == "evac"
    return charger == "generic"


def outage_protected_ev_control(entry, params):
    """Install the write guard even if the plant is currently grid-connected."""
    from .ev_ownership import owner_family

    return supported_outage_charger(entry, params) and (
        _stop_all_enabled(_options(entry)) or owner_family(params.get("owner_mode")) in GRID_OUTAGE_OWNER_FAMILIES
    )


def ev_outage_blocks_automatic_control(hass, entry, params):
    return outage_protected_ev_control(entry, params) and ev_grid_outage_active(hass, entry)


def configured_ev_outage_hold(hass, entry):
    """Hold normal mode evaluation for the supported charger on this site."""
    from .ev_charging_planner import _configured_charger_type

    opts = _options(entry)
    return ev_outage_blocks_automatic_control(hass, entry, {
        "owner_mode": "scheduled", "charger_type": _configured_charger_type(opts),
    })
