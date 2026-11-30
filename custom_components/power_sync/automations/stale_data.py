"""Bounded continuation of a charge through a missing input (upstream 5bdfd2d7)."""

from __future__ import annotations

from collections.abc import MutableMapping
import math
from time import monotonic
from typing import Any

STALE_DATA_GRACE_SECONDS = 15 * 60


def continuation_minutes(
    holder: MutableMapping[str, Any], key: str, *, scope: tuple | None, missing: bool,
) -> int | None:
    """Remember good data and time the gap for the same running session/policy.

    The holder is runtime-only. A changed scope or an ineligible session needs
    another valid reading; neither can renew a missing-data clock.
    """
    if scope is None:
        holder.pop(key, None)
        return None
    if not missing:
        holder[key] = (scope, None)
        return None
    previous = holder.get(key)
    if previous is None or previous[0] != scope:
        return None
    now = monotonic()
    since = previous[1]
    if since is None:
        since = now
        holder[key] = (scope, since)
    age = now - since
    if not 0 <= age < STALE_DATA_GRACE_SECONDS:
        return None
    return math.ceil((STALE_DATA_GRACE_SECONDS - age) / 60)
