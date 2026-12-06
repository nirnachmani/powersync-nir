"""Amber price arrival ordering and zero-export release timing for Sigenergy."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math


# The regular check runs a minute into the five-minute interval. Amber can
# still revise that interval immediately afterwards. Keep an already applied
# cap through a short tail of this window; never delay tightening the cap.
_SETTLEMENT_SECONDS = 75
_RELEASE_STABILITY_SECONDS = 15


@dataclass(frozen=True)
class ExportTariff:
    feedin: float  # Amber sign convention: positive means it costs to export.
    retail: float | None
    observed_at: float
    interval_end: float


class AmberExportTariff:
    """Retain only the newest live price; defer paid-export release, not zero."""

    def __init__(self):
        self.latest: ExportTariff | None = None
        self._feedin_since: float = 0

    def observe_rows(self, rows, *, observed_at, now):
        """Accept only covering current prices, not a forecast or the prior slot."""
        channels = {}
        for row in rows:
            if not isinstance(row, dict) or row.get('type') != 'CurrentInterval':
                continue
            try:
                end = datetime.fromisoformat((row.get('endTime') or row['nemTime']).replace('Z', '+00:00'))
                if end.utcoffset() is None:
                    continue
                end_at = end.timestamp()
                duration = float(row.get('duration', 5)) * 60
                value = float(row['perKwh'])
                if duration not in (300, 900, 1800) or not math.isfinite(value):
                    continue
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
            channel = row.get('channelType')
            if channel in ('feedIn', 'general') and end_at - duration <= now < end_at:
                channels.setdefault(channel, set()).add((value, end_at))
        feeds = channels.get('feedIn', set())
        if len(feeds) != 1:
            return False
        feedin, end_at = next(iter(feeds))
        retail = {value for value, end in channels.get('general', ()) if end == end_at}
        return self.observe(feedin, next(iter(retail)) if len(retail) == 1 else None,
                            observed_at=observed_at, interval_end=end_at, now=now)

    def observe(self, feedin, retail, *, observed_at, interval_end, now):
        try:
            feedin = float(feedin)
            retail = float(retail) if retail is not None else None
            if not math.isfinite(feedin) or not 0 <= now - observed_at < 300 or not now < interval_end:
                return False
            if retail is not None and not math.isfinite(retail):
                retail = None
        except (TypeError, ValueError, OverflowError):
            return False
        previous = self.latest
        if previous is not None and observed_at <= previous.observed_at:
            return False
        changed = (previous is None or previous.interval_end != interval_end or previous.feedin != feedin)
        if changed:
            self._feedin_since = observed_at
        self.latest = ExportTariff(feedin, retail, observed_at, interval_end)
        return changed or (previous is not None and previous.retail != retail)

    def current(self, now):
        latest = self.latest
        if latest is not None and now < latest.interval_end:
            return latest
        return None

    def release_delay(self, now):
        sample = self.current(now)
        if sample is None:
            return math.inf
        slot_start = (sample.observed_at // 300) * 300
        return max(0, slot_start + _SETTLEMENT_SECONDS - now,
                   self._feedin_since + _RELEASE_STABILITY_SECONDS - now)
