"""Estimate expensive grid import after an adopted plan exports battery energy."""
from __future__ import annotations

import math
from collections.abc import Sequence


def estimate_export_buyback(
    battery_export_w: Sequence[float],
    grid_import_w: Sequence[float],
    battery_charge_w: Sequence[float],
    import_prices: Sequence[float],
    export_prices: Sequence[float],
    slot_hours: float,
    price_valid_slots: Sequence[bool] | None = None,
) -> tuple[float, float] | None:
    """Return matched kWh and estimated extra retail cost before the next refill.

    This is a heuristic, not proof that the export was avoidable, and does not
    feed back into the optimizer. Discard padded/unknown price segments.
    """
    n = len(battery_export_w)
    if not n or not math.isfinite(slot_hours) or slot_hours <= 0 or any(len(series) != n for series in (
        grid_import_w, battery_charge_w, import_prices, export_prices,
    )) or (price_valid_slots is not None and len(price_valid_slots) != n):
        return None
    lots: list[list[float]] = []  # [sale price, remaining sold kWh]
    bought_back = extra_cost = 0.0
    scale = slot_hours / 1000
    for i, (sold, bought, charge, buy_price, sell_price) in enumerate(zip(
        battery_export_w, grid_import_w, battery_charge_w, import_prices, export_prices, strict=True,
    )):
        if (price_valid_slots is not None and not price_valid_slots[i]) or not all(
            type(value) in (int, float) and math.isfinite(value)
            for value in (sold, bought, charge, buy_price, sell_price)
        ):
            lots.clear()
            continue
        if charge > 50.0:
            lots.clear()
            continue
        remaining = max(0.0, bought) * scale
        for lot in lots:
            if remaining <= 1e-9:
                break
            if buy_price <= lot[0] + 1e-6 or lot[1] <= 1e-9:
                continue
            matched = min(lot[1], remaining)
            lot[1] -= matched
            remaining -= matched
            bought_back += matched
            extra_cost += matched * (buy_price - lot[0])
        if sold > 0:
            # Same-slot import is not a later purchase.
            lots.append([sell_price, sold * scale])
    return round(bought_back, 3), round(extra_cost, 4)
