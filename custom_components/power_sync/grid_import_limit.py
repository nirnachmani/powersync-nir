"""Keep an explicit zero-watt site limit distinct from an unset limit."""
from __future__ import annotations

import math
from typing import Any


def parse_grid_import_limit_w(value: Any) -> int | None:
    """Parse the new settings field; a malformed value must not clear a cap."""
    if value in (None, "", []):
        return None
    try:
        watts = float(value) if not isinstance(value, bool) else math.nan
    except (TypeError, ValueError, OverflowError):
        watts = math.nan
    if not math.isfinite(watts) or watts < 0 or not watts.is_integer():
        raise ValueError("max_grid_import_limit_w must be blank or a non-negative whole number of watts")
    return int(watts)


def strict_zero_import_configured(entry: Any, optimizer_config: Any) -> bool:
    """Read strict zero even with no optimizer, but never from pre-migration entries."""
    value = getattr(optimizer_config, "max_grid_import_w", None)
    if type(value) in (int, float) and value == 0:
        return True
    version = getattr(entry, "version", None)
    if type(version) is not int or version < 11:
        return False
    from .const import CONF_OPTIMIZATION_MAX_GRID_IMPORT_W as key

    value = entry.options.get(key, entry.data.get(key))
    return type(value) in (int, float) and value == 0
