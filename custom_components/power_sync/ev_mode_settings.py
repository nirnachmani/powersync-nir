"""Validation shared by EV mode settings and their policy consumers."""

from __future__ import annotations

import math
import re
from typing import Any


MODE_DEFAULTS = {
    "scheduled_charging": {
        "enabled": False, "start_time": "00:00", "end_time": "06:00",
        "max_price_cents": 30, "preserve_home_battery": False, "no_grid_import": False,
    },
    "price_level_charging": {
        "enabled": False, "recovery_soc": 40, "recovery_price_cents": 30,
        "opportunity_price_cents": 10, "preserve_home_battery": False,
        "no_grid_import": False, "home_battery_minimum": 20,
    },
}


def finite_price_cents(value: Any, field: str, *, legacy: bool = False) -> float:
    """Require finite minor units per kWh; accept old numeric strings on reads."""
    if legacy and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise ValueError(f"{field} must be a finite number in minor currency units/kWh")


def _mode_value(field: str, value: Any, *, legacy: bool) -> Any:
    if field.endswith("_price_cents"):
        return finite_price_cents(value, field, legacy=legacy)
    if field in ("recovery_soc", "home_battery_minimum"):
        if legacy and isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                pass
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
            return value
        raise ValueError(f"{field} must be a percentage from 0 to 100")
    if field in ("start_time", "end_time"):
        if isinstance(value, str) and re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", value):
            return value.zfill(5)
        raise ValueError(f"{field} must be a local time in HH:MM format")
    if isinstance(value, bool):
        return value
    if legacy and value in (0, 1, "true", "false"):
        return value in (1, "true")
    raise ValueError(f"{field} must be a boolean")


def charging_mode_settings(mode: str, stored: Any = None, updates: dict | None = None) -> dict:
    """Read or apply a partial patch without using corrupt values for control."""
    defaults = MODE_DEFAULTS[mode]
    updates = updates or {}
    stored = stored if isinstance(stored, dict) else {}
    settings = {**defaults, **stored}
    invalid_protection = False
    for key in (defaults.keys() & stored.keys()) - updates.keys():
        try:
            settings[key] = _mode_value(key, stored[key], legacy=True)
        except ValueError:
            if key.endswith("_price_cents"):
                settings[key] = 0.0
            else:
                settings[key] = defaults[key]
                invalid_protection = True
    for key in defaults.keys() & updates.keys():
        settings[key] = _mode_value(key, updates[key], legacy=False)
    if invalid_protection:
        if updates.get("enabled") is True:
            raise ValueError("Repair invalid EV charging settings before enabling this mode")
        settings["enabled"] = False
    if updates.get("no_grid_import") is True and not updates.get("preserve_home_battery"):
        settings["preserve_home_battery"] = False
    if settings["preserve_home_battery"]:
        settings["no_grid_import"] = False
    return settings


class SmartScheduleSettingsConflict(ValueError):
    """A guarded setting changed after the editor read it."""

    def __init__(self, field: str):
        self.field = field
        super().__init__(f"{field} changed while editing. Reload the vehicle settings.")


_SMART_DAY_FIELDS = {
    "departure_times": "time",
    "departure_priorities": "priority",
    "departure_max_grid_price_cents": "max_grid_price_cents",
    "departure_min_battery_to_start": "min_battery_to_start",
    "departure_consume_battery_level": "consume_battery_level",
    "departure_stop_at_battery_floor": "stop_at_battery_floor",
    "departure_limit_grid_import": "limit_grid_import",
    "departure_preserve_home_battery": "preserve_home_battery",
}

SMART_MOBILE_SOURCE_FIELDS = frozenset({
    "charge_from", "home_battery_floor", "grid_after_floor", "must_reach_by_departure",
})
_SMART_MOBILE_COMMON = frozenset({
    "enabled", "target_soc", "departure_times", "max_grid_price_cents", "auto_apply_suggestions",
})

SMART_POLICY_KEYS = frozenset({
    "priority", "consume_battery_level", "stop_at_battery_floor", "limit_grid_import",
    "preserve_home_battery", "min_battery_to_start", "home_battery_minimum", "no_grid_import",
})
SMART_LEGACY_DAY_KEYS = frozenset(_SMART_DAY_FIELDS) - {"departure_times"} | {
    "departure_no_grid_import", "departure_home_battery_min",
}


def canonical_smart_source(legacy: dict) -> dict:
    """Convert a saved legacy policy once, using upstream's source precedence."""
    no_grid = legacy.get("limit_grid_import", legacy.get("no_grid_import", False))
    if no_grid and not legacy.get("preserve_home_battery"):
        source = "solar_battery"
    elif no_grid or legacy.get("priority") == "solar_only":
        source = "solar_only"
    else:
        source = "cheapest"
    return {
        "charge_from": source,
        "home_battery_floor": legacy.get("consume_battery_level", 0) if source == "solar_battery" else 0,
        "grid_after_floor": source == "solar_battery" and not legacy.get("stop_at_battery_floor", True),
        "must_reach_by_departure": legacy.get("priority") == "time_critical",
    }


def canonical_smart_policy(source: dict) -> dict:
    """Derive the one policy consumed by Smart planning and execution."""
    charge_from = source["charge_from"]
    battery = charge_from == "solar_battery"
    grid_after = battery and source["grid_after_floor"]
    priority = "cost_optimized"
    if charge_from == "solar_only":
        priority = "solar_only"
    elif source["must_reach_by_departure"] and (not battery or grid_after):
        priority = "time_critical"
    return {"priority": priority, "limit_grid_import": charge_from != "cheapest",
            "consume_battery_level": source["home_battery_floor"] if battery else 0,
            "stop_at_battery_floor": not grid_after, "preserve_home_battery": charge_from == "solar_only",
            "min_battery_to_start": 0}


def canonical_smart_settings_patch(current: dict, updates: dict) -> tuple[dict, dict]:
    """Validate canonical values and translate changed compatibility fields."""
    updates = {k: v for k, v in updates.items() if k not in {"entry_id", "vehicle_id", "expected_settings"}}
    for key in SMART_LEGACY_DAY_KEYS | {"home_battery_minimum", "min_battery_to_start"}:
        if key in updates and updates.pop(key) != ({} if key in SMART_LEGACY_DAY_KEYS else 0):
            raise ValueError("Per-day charging policies and minimum start SoC are not supported; update the app")
    source = smart_mobile_source_view(current)
    legacy = {k: updates.pop(k) for k in SMART_POLICY_KEYS if k in updates}
    legacy = {k: v for k, v in legacy.items() if current.get(k) != v}
    if "no_grid_import" in legacy:
        legacy.setdefault("limit_grid_import", legacy.pop("no_grid_import"))
    if any(not _valid_guarded_field(k, v) for k, v in legacy.items()):
        raise ValueError("Invalid legacy Smart Schedule policy")
    preset = updates.pop("charge_source", None)
    if preset is not None and preset not in ("cheapest", "solar_battery", "solar_only", "custom"):
        raise ValueError("Invalid Smart Schedule charge source")
    if legacy:
        mapped = canonical_smart_source({**current, "consume_battery_level": source["home_battery_floor"],
                                        "stop_at_battery_floor": not source["grid_after_floor"], **legacy})
        if mapped["charge_from"] == "solar_battery" or "consume_battery_level" in legacy:
            source["home_battery_floor"] = mapped["home_battery_floor"]
        if mapped["charge_from"] == "solar_battery":
            source["grid_after_floor"] = mapped["grid_after_floor"]
        source["charge_from"] = mapped["charge_from"]
        if "priority" in legacy:
            source["must_reach_by_departure"] = mapped["must_reach_by_departure"]
    if preset and preset != "custom":
        source["charge_from"] = preset
    for key in SMART_MOBILE_SOURCE_FIELDS | _SMART_MOBILE_COMMON:
        if key in updates and not _valid_guarded_field(key, updates[key]):
            raise ValueError(f"Invalid Smart Schedule setting: {key}")
        if key in SMART_MOBILE_SOURCE_FIELDS and key in updates:
            source[key] = updates.pop(key)
    return updates, {k: source[k] for k in SMART_MOBILE_SOURCE_FIELDS}


def smart_mobile_source_view(current: dict) -> dict:
    """Project vehicle-wide defaults, not a replacement for weekday policies."""
    if current.get("charge_from") in ("cheapest", "solar_battery", "solar_only"):
        return {k: current[k] for k in SMART_MOBILE_SOURCE_FIELDS | {"auto_apply_suggestions"}}
    priority = current["priority"]
    no_grid = current["limit_grid_import"]
    if priority == "solar_only" or (no_grid and current["preserve_home_battery"]):
        source = "solar_only"
    elif no_grid:
        source = "solar_battery"
    else:
        source = "cheapest"
    return {
        "charge_from": source,
        "home_battery_floor": current["consume_battery_level"] if source == "solar_battery" else 0,
        "grid_after_floor": source == "solar_battery" and not current["stop_at_battery_floor"],
        "must_reach_by_departure": priority == "time_critical",
        "auto_apply_suggestions": current["auto_apply_suggestions"],
    }


def smart_mobile_settings_patch(current: dict, updates: dict) -> dict:
    """Translate only edits the fork can apply without reinterpreting energy sources."""
    source = smart_mobile_source_view(current)
    allowed = _SMART_MOBILE_COMMON | SMART_MOBILE_SOURCE_FIELDS
    changes = {}
    for key, value in updates.items():
        if key in {"entry_id", "vehicle_id", "expected_settings"}:
            continue
        if key not in allowed:
            # Clients may echo old field values; never mix a canonical edit
            # with a change to a legacy rule, charger parameter or identity.
            if key in current and value == current[key]:
                continue
            if key == "settings_precondition_supported" and value is True:
                continue
            raise ValueError(f"{key} cannot be edited in the mobile Smart Schedule editor; use Home Assistant")
        if not _valid_guarded_field(key, value):
            raise ValueError(f"Invalid Smart Schedule setting: {key}")
        if key in _SMART_MOBILE_COMMON:
            changes[key] = value

    if "expected_settings" in updates:
        expected = updates["expected_settings"]
        if not isinstance(expected, dict) or expected.keys() - allowed:
            raise ValueError("expected_settings must name editable mobile Smart Schedule fields")
        check_smart_settings_precondition({**current, **source}, updates)

    edited = {key for key in SMART_MOBILE_SOURCE_FIELDS if key in updates and updates[key] != source[key]}
    if edited == {"must_reach_by_departure"} and (
        source["charge_from"] == "cheapest"
        and current["priority"] in {"cost_optimized", "time_critical"}
        and not current["preserve_home_battery"]
        # A global priority toggle cannot replace per-day policy. Keep all
        # such edits in the detailed editor, including on inactive weekdays.
        and not any(current[k] for k in _SMART_DAY_FIELDS if k != "departure_times")
    ):
        changes["priority"] = "time_critical" if updates["must_reach_by_departure"] else "cost_optimized"
        edited.clear()
    if edited:
        raise ValueError("This charge-source or deadline-policy edit cannot preserve the fork's charging rules. "
                         "Use the Smart Schedule editor in Home Assistant; nothing was saved.")
    return changes


def _valid_guarded_value(key: str, value: Any) -> bool:
    if key == "max_grid_price_cents":
        finite_price_cents(value, key)
        return True
    if key == "priority":
        return value in ("solar_only", "solar_preferred", "cost_optimized", "time_critical")
    if key == "charge_from":
        return value in ("cheapest", "solar_battery", "solar_only")
    if key == "time":
        return isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) is not None
    if key in ("target_soc", "consume_battery_level", "min_battery_to_start", "home_battery_floor"):
        minimum = 1 if key == "target_soc" else 0
        return type(value) in (int, float) and minimum <= value <= 100 and value == int(value)
    if key in ("enabled", "preserve_home_battery", "limit_grid_import", "stop_at_battery_floor",
               "auto_apply_suggestions", "grid_after_floor", "must_reach_by_departure"):
        return type(value) is bool
    return False


def _valid_guarded_field(key: str, value: Any) -> bool:
    if key in _SMART_DAY_FIELDS:
        return isinstance(value, dict) and all(
            day in ("0", "1", "2", "3", "4", "5", "6") and _valid_guarded_value(_SMART_DAY_FIELDS[key], item)
            for day, item in value.items()
        )
    return key != "time" and _valid_guarded_value(key, value)


def check_smart_settings_precondition(current: dict, updates: dict) -> None:
    """Check the proposed JSON patch against the latest editable vehicle snapshot."""
    expected = updates["expected_settings"]
    if not isinstance(expected, dict) or not expected:
        raise ValueError("expected_settings must be a nonempty object of edited settings")
    for key, before in expected.items():
        if key not in updates or key not in current:
            raise ValueError(f"expected_settings must name an edited setting: {key}")
        if not _valid_guarded_field(key, before) or not _valid_guarded_field(key, updates[key]):
            raise ValueError(f"Invalid expected_settings or update for {key}")
    for key, before in expected.items():
        latest = current[key]
        try:
            valid = _valid_guarded_field(key, latest)
        except ValueError:
            valid = False
        if not valid or (latest != before and latest != updates[key]):
            raise SmartScheduleSettingsConflict(key)
