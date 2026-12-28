"""Hold automatic EV charging on a confirmed Sigenergy plant island."""

from ..const import CONF_EV_PAUSE_DURING_GRID_OUTAGE, DOMAIN

GRID_OUTAGE_REASON = "Sigenergy is off-grid; automatic EV charging is paused"
GRID_OUTAGE_OWNER_FAMILIES = frozenset({"scheduled", "price_level", "smart_schedule"})


def ev_grid_outage_active(hass, entry):
    """Unknown data neither begins nor releases the hold for this plant."""
    if hass is None or entry is None:
        return False
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    plant = data.get("sigenergy_coordinator")
    if plant is None:
        return False
    options = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    if options.get(CONF_EV_PAUSE_DURING_GRID_OUTAGE, True) is not True:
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


def outage_protected_ev_control(entry, params):
    """Protect only scheduled/price/Smart control of Generic and Sigenergy EVAC."""
    from .ev_ownership import owner_family

    if owner_family(params.get("owner_mode")) not in GRID_OUTAGE_OWNER_FAMILIES:
        return False
    charger = params.get("charger_type")
    if charger == "sigenergy":
        opts = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
        if (params.get("sigenergy_charger_type") or opts.get("sigenergy_charger_type") or "evac") != "evac":
            return False
    elif charger != "generic":
        return False
    return True


def ev_outage_blocks_automatic_control(hass, entry, params):
    return outage_protected_ev_control(entry, params) and ev_grid_outage_active(hass, entry)


def configured_ev_outage_hold(hass, entry):
    """Hold normal mode evaluation for the supported charger on this site."""
    from .ev_charging_planner import _configured_charger_type

    opts = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    return ev_outage_blocks_automatic_control(hass, entry, {
        "owner_mode": "scheduled", "charger_type": _configured_charger_type(opts),
    })
