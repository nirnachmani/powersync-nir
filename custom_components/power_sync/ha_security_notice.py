"""Repairs notice for Home Assistant cores affected by the orjson advisory."""

from __future__ import annotations

import re

from .const import DOMAIN

ISSUE_ID = "home_assistant_orjson_update"
MINIMUM_SAFE_VERSION = (2026, 12, 2)
LEARN_MORE_URL = "https://github.com/home-assistant/core/releases/tag/2026.12.2"
_VERSION = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")


def parse_core_version(version: str) -> tuple[int, int, int] | None:
    """Compare development and beta versions by their base calendar release."""
    match = _VERSION.match(version or "")
    if not match:
        return None
    year, month, patch = match.groups()
    return int(year), int(month), int(patch or 0)


def needs_update(version: str) -> bool:
    """Return whether a recognized version predates the Core fix."""
    parsed = parse_core_version(version)
    return parsed is not None and parsed < MINIMUM_SAFE_VERSION


def async_check_core_security(hass, version: str | None = None) -> bool:
    """Raise or clear the local Repairs notice without changing Core."""
    from homeassistant.helpers import issue_registry as ir

    if version is None:
        from homeassistant.const import __version__ as version

    if needs_update(version):
        ir.async_create_issue(
            hass, DOMAIN, ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.CRITICAL,
            learn_more_url=LEARN_MORE_URL,
            translation_key=ISSUE_ID,
            translation_placeholders={"version": version},
        )
        return True
    ir.async_delete_issue(hass, DOMAIN, ISSUE_ID)
    return False
