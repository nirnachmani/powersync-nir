"""Local notification type preferences for registered mobile devices."""

from __future__ import annotations

import asyncio
import hashlib
import re

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

DATA_KEY = f"{DOMAIN}.notification_preferences"
_TYPE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)


def normalize_disabled_notification_types(value: object) -> list[str]:
    """Validate a full device preference list, including future event IDs."""
    if not isinstance(value, list) or len(value) > 128 or any(
        not isinstance(item, str) or not _TYPE_PATTERN.fullmatch(item)
        for item in value
    ):
        raise ValueError("invalid_disabled_notification_types")
    return sorted(set(value))


def _token_key(token: str) -> str:
    # Keep the send credential in its existing registration store only.
    return hashlib.sha256(token.encode("utf-8", errors="surrogatepass")).hexdigest()


class NotificationPreferences:
    """Load once and serialize settings writes across registration requests."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, DATA_KEY, private=True, atomic_writes=True)
        self._lock = asyncio.Lock()
        self._disabled: dict[str, list[str]] | None = None

    async def async_load(self) -> None:
        if self._disabled is not None:
            return
        async with self._lock:
            if self._disabled is None:
                saved = await self._store.async_load() or {}
                self._disabled = saved.get("disabled_by_device") or {}

    async def async_set_device_types(self, token: str, disabled: list[str]) -> None:
        await self.async_load()
        key = _token_key(token)
        async with self._lock:
            current = self._disabled or {}
            if current.get(key, []) == disabled:
                return
            updated = dict(current)
            if disabled:
                updated[key] = disabled
            else:
                updated.pop(key, None)
            snapshot = {"disabled_by_device": updated}
            await self._store.async_save(snapshot)
            if await self._store.async_load() != snapshot:
                raise RuntimeError("notification_preferences_not_persisted")
            self._disabled = updated

    def allows(self, token: str, notification_type: str) -> bool:
        return notification_type not in (self._disabled or {}).get(_token_key(token), [])


async def async_get_notification_preferences(hass: HomeAssistant) -> NotificationPreferences:
    preferences = hass.data.get(DATA_KEY)
    if preferences is None:
        preferences = hass.data[DATA_KEY] = NotificationPreferences(hass)
    await preferences.async_load()
    return preferences
