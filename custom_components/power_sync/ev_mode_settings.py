"""Validation shared by EV mode settings and their policy consumers."""

from __future__ import annotations

import math
from typing import Any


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
