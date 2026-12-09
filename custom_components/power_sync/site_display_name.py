"""Authenticated access to the cosmetic site name shown by the app."""

from __future__ import annotations

import unicodedata

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN

CONF_SITE_DISPLAY_NAME = "site_display_name"
SITE_DISPLAY_NAME_MAX_LENGTH = 40


def normalize_site_display_name(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Site name must be text.")
    if any(unicodedata.category(ch) == "Cc" and not ch.isspace() for ch in value):
        raise ValueError("Site name cannot contain control characters.")
    name = " ".join(value.split())
    if len(name) > SITE_DISPLAY_NAME_MAX_LENGTH:
        raise ValueError(f"Site name must be {SITE_DISPLAY_NAME_MAX_LENGTH} characters or fewer.")
    return name


class SiteDisplayNameView(HomeAssistantView):
    """Read and update the app site name without reloading PowerSync."""

    url = "/api/power_sync/site_name"
    name = "api:power_sync:site_name"
    requires_auth = True

    def __init__(self, hass):
        self._hass = hass

    def _entry(self):
        loaded = self._hass.data.get(DOMAIN, {})
        return next((entry for entry in self._hass.config_entries.async_entries(DOMAIN)
                     if isinstance(loaded.get(entry.entry_id), dict)), None)

    @staticmethod
    def _body(name: str) -> dict:
        return {"success": True, "site_name": name, "max_length": SITE_DISPLAY_NAME_MAX_LENGTH}

    @staticmethod
    def _error(message: str, status: int):
        return web.json_response({"success": False, "error": message}, status=status)

    async def get(self, request):
        entry = self._entry()
        if entry is None:
            return self._error("PowerSync entry not found", 404)
        try:
            name = normalize_site_display_name(entry.options.get(CONF_SITE_DISPLAY_NAME))
        except ValueError:
            name = ""
        return web.json_response(self._body(name))

    async def post(self, request):
        if getattr(request.get("hass_user"), "is_admin", False) is not True:
            return self._error("An administrator must change the site name.", 403)
        try:
            data = await request.json()
            if not isinstance(data, dict) or "site_name" not in data:
                raise ValueError("Provide site_name.")
            name = normalize_site_display_name(data["site_name"])
        except (TypeError, ValueError) as err:
            return self._error(str(err), 400)
        entry = self._entry()
        if entry is None:
            return self._error("PowerSync entry not found", 404)
        options = dict(entry.options)
        if name:
            options[CONF_SITE_DISPLAY_NAME] = name
        else:
            options.pop(CONF_SITE_DISPLAY_NAME, None)
        if options != entry.options:
            runtime = self._hass.data[DOMAIN][entry.entry_id]
            already_skipping = "_skip_reload" in runtime
            runtime.setdefault("_skip_reload", True)
            changed = False
            try:
                changed = self._hass.config_entries.async_update_entry(entry, options=options)
            finally:
                if not changed and not already_skipping:
                    runtime.pop("_skip_reload", None)
            if not changed:
                return self._error("The site name could not be saved.", 500)
        return web.json_response(self._body(name))
