"""Pure, cycle-local arbitration for eligible shared EV opportunities.

The caller supplies the results of the existing mode checks; this module does
not infer plug state, run a discovery trial, or authorize charger commands.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from uuid import uuid4

LIVE_OPPORTUNITY_MAX_AGE_SECONDS = 90


def opportunity_is_in_first_slot(timestamps, *, now, decided_at):
    """Require the observation and its use to fall in the same solved slot."""
    try:
        start, end = timestamps[:2]
        if any(value.utcoffset() is None for value in (start, end, now, decided_at)):
            return False
        # Compare instants: local datetime ordering can fold at DST rollover.
        lower, upper = start.timestamp(), end.timestamp()
        return lower <= now.timestamp() < upper and lower <= decided_at.timestamp() < upper
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return False


def opportunity_is_recent(now, decided_at, *, skew_seconds: float = 0.0) -> bool:
    """Check elapsed time, not the difference between local clock readings."""
    try:
        if now.utcoffset() is None or decided_at.utcoffset() is None:
            return False
        return -skew_seconds <= now.timestamp() - decided_at.timestamp() <= LIVE_OPPORTUNITY_MAX_AGE_SECONDS
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return False


def update_opportunity_request(entry: dict, facts: dict, now):
    """Publish a fresh, identity-bound decision; return (request, changed).

    The caller must withdraw on every ineligible or uncertain evaluation. A
    decision which expired cannot be revived by refreshing the same object: an
    already adopted solver result belongs to the old decision episode.
    """
    old = entry.get('_shared_opportunity_request')
    price_recheck = entry.pop('_shared_opportunity_price_recheck', None)
    try:
        fresh = isinstance(old, dict) and opportunity_is_recent(now, old.get('decided_at'))
        interval = getattr(getattr(entry.get('optimization_coordinator'), '_config', None),
                           'interval_minutes', None)
        if isinstance(old, dict) and fresh and type(interval) is int and interval > 0:
            start = now.replace(minute=(now.minute // interval) * interval, second=0, microsecond=0)
            # Identical live facts in a new interval still need a new solve.
            fresh = old['decided_at'].timestamp() >= start.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        fresh = False
    previous = {key: value for key, value in old.items()
                if key not in {'generation', 'decided_at'}} if isinstance(old, dict) else None
    if isinstance(old, dict) and fresh and old is not price_recheck and previous == facts:
        old['decided_at'] = now
        return old, False
    request = {**facts, 'generation': uuid4().hex, 'decided_at': now}
    entry['_shared_opportunity_request'] = request
    observer = entry.get('decision_diagnostics')
    if observer is not None:
        try:
            observer.emit('ev', {
                'event': 'shared_opportunity_timing', 'phase': 'decision_requested',
                'profile': request.get('profile'), 'source': request.get('mode'),
                'opportunity_generation': request['generation'], 'decision_at': now.isoformat(),
            })
        except Exception:
            pass  # Observability cannot change the request or prevent a replan.
    return request, True


def withdraw_opportunity_request(entry: dict) -> bool:
    """Invalidate the exact request and any result previously bound to it."""
    entry.pop('_shared_opportunity_price_recheck', None)
    return entry.pop('_shared_opportunity_request', None) is not None


def shared_arbitration_request_matches(request, *, now, profile, selection_changed, price, stored,
                                       nonpositive_price_timing=None):
    """Validate the existing arbitration episode against current live facts."""
    if not isinstance(request, dict):
        return False
    try:
        # The Solar publisher also honors the live free-grid lane. Unlike
        # positive-price bids, it does not pass through Solar arbitration.
        if not request.get('solar_arbitrated') and not (
            nonpositive_price_timing is not None and price is not None
            and math.isfinite(float(price)) and float(price) <= 0
            and request.get('mode') in {'price_level_opportunity', 'price_level_recovery'}
            and request.get('allow_grid') is True
            and request.get('price_level_timing') == nonpositive_price_timing
            and (stored.get('price_level_charging') or {}).get('enabled') is True
        ):
            return False
        return (profile is not None and request.get('profile') == profile
                and selection_changed is not None and request.get('selection_changed') == selection_changed
                and opportunity_is_recent(now, request.get('decided_at'))
                and price is not None and float(price) == request.get('price_cents')
                and request.get('solar_config') == (stored.get('solar_surplus_config') or {})
                and request.get('price_config') == (stored.get('price_level_charging') or {}))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


@dataclass
class SolarBoundary:
    """Sustained evidence at the configured maximum-rate boundary."""

    full: bool = False
    above_since: float | None = None
    below_since: float | None = None


def choose_positive_price_owner(
    state: SolarBoundary, *, now: float, solar_eligible: bool,
    solar_capacity_kw: float, maximum_kw: float, price_cents: float | None,
    opportunity_price_cents: float, price_eligible: bool,
    start_delay_s: float, stop_delay_s: float,
) -> str | None:
    """Select a mode only for known positive import prices.

    ``None`` leaves free/negative or unknown-price handling to its existing
    controller. The mode eligibility and raw sustainable power must be derived
    from the existing live checks before calling this function.
    """
    try:
        values = (now, solar_capacity_kw, maximum_kw, opportunity_price_cents,
                  start_delay_s, stop_delay_s)
        if not all(math.isfinite(float(value)) for value in values):
            return None
        if price_cents is None or not math.isfinite(float(price_cents)) or price_cents <= 0:
            return None
        if maximum_kw <= 0 or solar_capacity_kw < 0 or start_delay_s < 0 or stop_delay_s < 0:
            return None
    except (TypeError, ValueError, OverflowError):
        return None

    if not solar_eligible:
        state.full = False
        state.above_since = state.below_since = None
        return 'price_level' if price_eligible else None

    if solar_capacity_kw >= maximum_kw:
        state.below_since = None
        if state.above_since is None or now < state.above_since:
            state.above_since = now
        if now - state.above_since >= start_delay_s:
            state.full = True
    else:
        state.above_since = None
        if state.below_since is None or now < state.below_since:
            state.below_since = now
        if now - state.below_since >= stop_delay_s:
            state.full = False

    if not price_eligible or price_cents > opportunity_price_cents or state.full:
        return 'solar_surplus'
    return 'price_level'
