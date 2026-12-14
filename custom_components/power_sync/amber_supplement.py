"""Optional native Amber current prices. No forecast or hardware subscriptions."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import math

_LOGGER = logging.getLogger(__name__)
BLOCK = timedelta(minutes=5)
CHANNELS = {"general": "general", "feedIn": "feed_in"}


def instant(value):
    try:
        result = datetime.fromisoformat(str(value))
        return result if result.utcoffset() is not None else None
    except ValueError:
        return None


def confirmed(row, now):
    """Canonical interval and cents, independent of timestamp spelling."""
    if (not isinstance(row, dict) or row.get("type") != "CurrentInterval"
            or row.get("channelType") not in CHANNELS or row.get("estimate") is not False
            or row.get("duration") != 5):
        return None
    end = instant(row.get("endTime") or row.get("nemTime"))
    if (not end or end.timestamp() % 300 or not end - BLOCK <= now < end
            or (row.get("nemTime") and instant(row["nemTime"]) != end)):
        return None
    if "startTime" in row and instant(row["startTime"]) not in (
        end - BLOCK, end - BLOCK + timedelta(seconds=1)
    ):
        return None
    try:
        value = float(str(row.get("perKwh")))
    except ValueError:
        return None
    return (end, value) if math.isfinite(value) else None


def sensor_row(channel, state, now):
    if not state or channel not in CHANNELS:
        return None
    attrs = state.attributes
    if (attrs.get("unit_of_measurement") != "$/kWh" or attrs.get("channel_type") != channel
            or attrs.get("restored") or attrs.get("estimate") is not False):
        return None
    try:
        cents = float(Decimal(str(state.state)) * (100 if channel == "general" else -100))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    row = dict(type="CurrentInterval", channelType=channel, duration=attrs.get("duration"),
               estimate=False, perKwh=cents, startTime=attrs.get("start_time"),
               endTime=attrs.get("end_time"), nemTime=attrs.get("nem_date") or attrs.get("end_time"))
    key = confirmed(row, now)
    stamp = instant(state.last_updated)
    if not key or not stamp or not key[0] - BLOCK <= stamp <= now:
        return None
    for attr, field in (("renewables", "renewables"), ("spike_status", "spikeStatus"), ("date", "date")):
        if attr in attrs:
            row[field] = attrs[attr]
    if isinstance(attrs.get("spot_per_kwh"), (int, float)) and math.isfinite(attrs["spot_per_kwh"]):
        row["spotPerKwh"] = attrs["spot_per_kwh"] * 100
    return row


def merge(previous, incoming, now, *, states=None):
    """Reconcile at publication, after any asynchronous forecast fetch.

    Keep per-channel watermarks: a slow REST request must not overwrite an
    observation made while it was in flight. Only PowerSync may revise it.
    """
    old = [r for r in (previous or {}).get("current") or [] if isinstance(r, dict)]
    stamps = dict((previous or {}).get("confirmed_observed_at", {}))
    rows = [r for r in incoming.get("current") or [] if isinstance(r, dict)]
    changed = False
    for channel in CHANNELS:
        prior = next((r for r in old if confirmed(r, now) and r["channelType"] == channel), None)
        if states is not None:
            state = states.get(channel)
            candidate = sensor_row(channel, state, now)
            if candidate is None:
                continue
            observed = state.last_updated
        else:
            candidate = next((r for r in rows if confirmed(r, now) and r["channelType"] == channel), None)
            observed = instant(incoming.get("current_observed_at"))
        if prior is not None:
            if candidate and confirmed(prior, now) != confirmed(candidate, now):
                _LOGGER.warning("Amber confirmed %s prices disagree: %s vs %s cents for %s",
                                channel, prior["perKwh"], candidate["perKwh"], candidate.get("endTime"))
            if states is not None:
                continue
            watermark = stamps.get(channel) or instant(previous.get("current_observed_at"))
            if not candidate or not observed or (watermark and observed < watermark):
                candidate, observed = prior, watermark
        if candidate is None:
            stamps.pop(channel, None)
            continue
        stamps[channel] = observed
        changed = True
        # Replace, never mutate a published snapshot or a WebSocket cache.
        index = next((i for i, r in enumerate(rows) if r.get("channelType") == channel), len(rows))
        rows = [r for r in rows if r.get("channelType") != channel]
        rows.insert(index, candidate)
    if not changed:
        return incoming
    if states is not None:
        # Do not present an expired companion channel as part of the new block.
        rows = [r for r in rows if r.get("channelType") not in CHANNELS
                or ((end := instant(r.get("endTime") or r.get("nemTime"))) and now < end)]
    return dict(incoming, current=rows, confirmed_observed_at=stamps)


def subscribe(hass, entry, prices, registry, track):
    """Resolve only native, same-site sensors. Never fall back from an explicit mismatch."""
    if not entry.options.get("amber_ha_enabled") or not prices.site_id:
        return

    def matches(entity_id, channel):
        record = registry.async_get(entity_id)
        if (not record or record.platform != "amberelectric" or record.disabled_by
                or record.unique_id != f"{prices.site_id}-current-{CHANNELS[channel]}"):
            return False
        source = hass.config_entries.async_get_entry(record.config_entry_id)
        return source and source.domain == "amberelectric" and source.data.get("site_id") == prices.site_id

    bound = {}
    for channel, suffix in CHANNELS.items():
        choice = entry.options.get(f"amber_ha_{suffix}")
        candidates = [choice] if choice else registry.entities
        valid = [key for key in candidates if key.startswith("sensor.") and matches(key, channel)]
        if len(valid) == 1:
            bound[channel] = valid[0]
        else:
            _LOGGER.info("No unique matching native Amber %s sensor; using PowerSync pricing", channel)
    if not bound:
        return
    pending = None
    stopped = False

    def publish():
        nonlocal pending
        pending = None
        if not stopped:
            prices.publish_supplement({channel: hass.states.get(key) for channel, key in bound.items()
                                       if matches(key, channel)})

    def changed(_event):
        nonlocal pending
        if pending is None and not stopped:
            # The two entities report separately. Read one snapshot per update burst.
            pending = hass.loop.call_later(0.5, publish)

    unsub = track(hass, list(bound.values()), changed)

    def stop():
        nonlocal stopped
        stopped = True
        unsub()
        if pending is not None:
            pending.cancel()

    entry.async_on_unload(stop)
    changed(None)
