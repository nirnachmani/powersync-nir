"""Tests for PowerSync auto-update helpers."""

from __future__ import annotations

import asyncio
import enum
import importlib
import sys
import types
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

_MISSING = object()
_STUBBED_MODULES = (
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.update",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.event",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.storage",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.const",
    "power_sync.auto_update",
)
_PREVIOUS_MODULES = {name: sys.modules.get(name, _MISSING) for name in _STUBBED_MODULES}

_ha_root = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
_ha_components = sys.modules.setdefault(
    "homeassistant.components",
    types.ModuleType("homeassistant.components"),
)
_ha_update = sys.modules.setdefault(
    "homeassistant.components.update",
    types.ModuleType("homeassistant.components.update"),
)
_ha_root.components = _ha_components
_ha_components.update = _ha_update


class _UpdateEntityFeature(enum.IntFlag):
    INSTALL = 1
    SPECIFIC_VERSION = 2


_ha_update.UpdateEntityFeature = _UpdateEntityFeature

_ha_config_entries = sys.modules.setdefault(
    "homeassistant.config_entries",
    types.ModuleType("homeassistant.config_entries"),
)
_ha_config_entries.ConfigEntry = object

_ha_const = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
_ha_const.ATTR_ENTITY_ID = "entity_id"

_ha_core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
_ha_core.HomeAssistant = object
_ha_core.callback = lambda func: func

_ha_helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
_ha_event = sys.modules.setdefault(
    "homeassistant.helpers.event",
    types.ModuleType("homeassistant.helpers.event"),
)
_ha_event.async_track_time_change = lambda *args, **kwargs: lambda: None
_ha_event.async_call_later = lambda *args, **kwargs: lambda: None
_ha_helpers.event = _ha_event

_ha_dispatcher = sys.modules.setdefault(
    "homeassistant.helpers.dispatcher",
    types.ModuleType("homeassistant.helpers.dispatcher"),
)
_ha_dispatcher.async_dispatcher_send = lambda *args, **kwargs: None

_ha_entity_registry = sys.modules.setdefault(
    "homeassistant.helpers.entity_registry",
    types.ModuleType("homeassistant.helpers.entity_registry"),
)
setattr(_ha_entity_registry, "async_get", lambda hass: hass.entity_registry)

_ha_storage = sys.modules.setdefault(
    "homeassistant.helpers.storage",
    types.ModuleType("homeassistant.helpers.storage"),
)


class _Store:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def async_load(self):
        return None

    async def async_save(self, data):
        return None


_ha_storage.Store = _Store
_ha_helpers.storage = _ha_storage

_ha_util = sys.modules.setdefault("homeassistant.util", types.ModuleType("homeassistant.util"))
_ha_dt = sys.modules.setdefault("homeassistant.util.dt", types.ModuleType("homeassistant.util.dt"))
_ha_dt.utcnow = lambda: datetime(2026, 5, 2, tzinfo=timezone.utc)
_ha_dt.now = lambda: datetime(2026, 5, 2, tzinfo=timezone.utc)
_ha_util.dt = _ha_dt

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_ps_const = types.ModuleType("power_sync.const")
_ps_const.CONF_AUTO_UPDATE_ENABLED = "auto_update_enabled"
_ps_const.CONF_AUTO_UPDATE_TIME = "auto_update_time"
_ps_const.DEFAULT_AUTO_UPDATE_TIME = "03:00"
_ps_const.DOMAIN = "power_sync"
sys.modules["power_sync.const"] = _ps_const

sys.modules.pop("power_sync.auto_update", None)
auto_update = importlib.import_module("power_sync.auto_update")

for _module_name, _module in _PREVIOUS_MODULES.items():
    if _module is _MISSING:
        sys.modules.pop(_module_name, None)
    else:
        sys.modules[_module_name] = _module  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _offline_github_lookup(monkeypatch):
    """Keep tests offline unless they explicitly supply a release response."""
    import aiohttp

    helper = types.ModuleType("homeassistant.helpers.aiohttp_client")
    setattr(helper, "async_get_clientsession", Mock(side_effect=aiohttp.ClientConnectionError("offline")))
    monkeypatch.setitem(sys.modules, helper.__name__, helper)


class _State:
    def __init__(self, entity_id: str, state: str, attrs: dict) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attrs


class _States:
    def __init__(self, states: list[_State]) -> None:
        self._states = states

    def async_all(self, domain: str) -> list[_State]:
        assert domain == "update"
        return self._states

    def get(self, entity_id: str) -> _State | None:
        for state in self._states:
            if state.entity_id == entity_id:
                return state
        return None


class _Services:
    def __init__(self, hass) -> None:
        self._hass = hass
        self.calls: list[tuple[str, str, dict | None, bool]] = []

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict | None = None,
        *,
        blocking: bool = False,
    ) -> None:
        self.calls.append((domain, service, data, blocking))
        if (domain, service) == ("update", "install"):
            assert blocking and data is not None and "version" in data
            state = self._hass.states.get(data["entity_id"])
            assert state is not None
            state.attributes.update(installed_version=data["version"], in_progress=False)


class _Hass:
    def __init__(self, states: list[_State], *, registry_entries: dict | None = None) -> None:
        self.states = _States(states)
        self.services = _Services(self)
        self.data = {}
        # Existing fixtures represent the HACS fork entity unless overridden.
        if registry_entries is None:
            registry_entries = {
                entity_id: types.SimpleNamespace(platform="hacs", unique_id="1377010839")
                for entity_id in ("update.power_sync_update", "update.powersync_update")
            }
        self.entity_registry = types.SimpleNamespace(async_get=registry_entries.get)
        for state in states:
            entity = registry_entries.get(state.entity_id)
            if (entity is not None and entity.platform == "hacs"
                    and str(entity.unique_id) == "1377010839"
                    and "release_url" not in state.attributes
                    and state.attributes.get("latest_version")):
                state.attributes["release_url"] = (
                    "https://github.com/nirnachmani/powersync-nir/releases/"
                    + str(state.attributes["latest_version"])
                )

    def async_create_task(self, coro, *, name: str) -> None:
        asyncio.run(coro)


class _PrivateHacsRepository:
    """HACS internals that PowerSync must never call or mutate."""

    def __init__(self) -> None:
        self.refresh_count = 0
        self.content = types.SimpleNamespace(
            path=types.SimpleNamespace(remote="custom_components")
        )

    async def update_repository(
        self,
        *,
        ignore_issues: bool = False,
        force: bool = False,
    ) -> None:
        self.refresh_count += 1
        self.content.path.remote = "custom_components/None"
        raise RuntimeError("HACS repository tree is not initialized")


def test_auto_update_time_normalizes_hhmm_and_hhmmss():
    assert auto_update.normalize_auto_update_time("3:05") == "03:05"
    assert auto_update.normalize_auto_update_time("03:05:30") == "03:05"


def test_auto_update_time_rejects_out_of_range_values():
    try:
        auto_update.parse_auto_update_time("24:00")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected invalid hour to raise ValueError")


def test_find_power_sync_update_entities_requires_install_capability():
    hass = _Hass([
        _State(
            "update.power_sync_update",
            "on",
            {"friendly_name": "PowerSync Update", "supported_features": 16,
             "latest_version": "v2.12.1572-nir.1"},
        ),
        _State(
            "update.tesla_amber_sync_update",
            "on",
            {"friendly_name": "Tesla Amber Sync", "supported_features": 1},
        ),
        _State(
            "update.other_addon_update",
            "on",
            {"friendly_name": "Other Add-on", "supported_features": 1},
        ),
    ])

    assert auto_update.find_power_sync_update_entities(hass) == []
    assert auto_update.find_power_sync_update_entities(
        hass,
        require_install=False,
    ) == ["update.power_sync_update"]


def test_refresh_cannot_change_the_repository_before_install():
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
    })
    hass = _Hass([state])
    original_call = hass.services.async_call

    async def changed_during_refresh(domain, service, data=None, *, blocking=False):
        if domain == "homeassistant" and service == "update_entity":
            state.attributes["release_url"] = (
                "https://github.com/another-owner/powersync-nir/releases/v2.12.1572-nir.2"
            )
        await original_call(domain, service, data, blocking=blocking)

    hass.services.async_call = changed_during_refresh
    original_retries = auto_update.HACS_REFRESH_RETRIES
    setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    try:
        assert asyncio.run(auto_update.async_install_power_sync_update(hass)) is None
    finally:
        setattr(auto_update, "HACS_REFRESH_RETRIES", original_retries)
    assert not any(service == "install" for _, service, _, _ in hass.services.calls)


def test_install_pins_the_fork_tag_even_if_hacs_latest_changes():
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
    })
    hass = _Hass([state])
    original_call = hass.services.async_call

    async def changed_during_install(domain, service, data=None, *, blocking=False):
        if domain == "update" and service == "install":
            state.attributes["latest_version"] = "v2.12.1573-nir.1"
            state.attributes["release_url"] = "https://github.com/nirnachmani/powersync-nir/releases/v2.12.1573-nir.1"
        await original_call(domain, service, data, blocking=blocking)

    hass.services.async_call = changed_during_install
    result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    assert result == auto_update.AutoUpdateInstallResult(
        entity_id=state.entity_id, action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert ("update", "install", {
        "entity_id": state.entity_id, "version": "v2.12.1572-nir.2",
    }, True) in hass.services.calls


def test_transferred_repository_id_does_not_authorize_a_new_slug():
    """The GitHub repository ID survives transfers; its HACS slug must not."""
    state = _State("update.powersync_update", "on", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
        "release_url": "https://github.com/another-owner/powersync-nir/releases/v2.12.1572-nir.2",
    })
    hass = _Hass([state])
    assert auto_update.find_power_sync_update_entities(hass) == []


def test_install_targets_only_the_registry_identity_of_the_fork():
    """An old upstream HACS entity can coexist with the fork and appear first."""
    upstream = _State("update.tesla_amber_sync_update", "on", {
        "friendly_name": "PowerSync update",
        "supported_features": 3,
        "installed_version": "2.12.1572",
        "latest_version": "2.12.1573",
    })
    fork = _State("update.renamed_fork", "on", {
        "friendly_name": "My charger integration",
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
    })
    hass = _Hass([upstream, fork], registry_entries={
        upstream.entity_id: types.SimpleNamespace(platform="hacs", unique_id="99999"),
        fork.entity_id: types.SimpleNamespace(platform="hacs", unique_id="1377010839"),
    })

    assert auto_update.find_power_sync_update_entities(hass) == [fork.entity_id]
    result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    assert result == auto_update.AutoUpdateInstallResult(
        entity_id=fork.entity_id, action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert ("update", "install", {
        "entity_id": fork.entity_id, "version": "v2.12.1572-nir.2",
    }, True) in hass.services.calls
    assert not any(
        domain == "update" and data is not None and data.get("entity_id") == upstream.entity_id
        for domain, _, data, _ in hass.services.calls
    )


def test_install_rejects_upstream_only_latest_tag_on_trusted_fork_entity():
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1573",
    })
    hass = _Hass([state])
    original_retries = auto_update.HACS_REFRESH_RETRIES
    original_lookup = auto_update.async_get_latest_published_release
    setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    async def no_release(_hass):
        return None
    setattr(auto_update, "async_get_latest_published_release", no_release)
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        setattr(auto_update, "HACS_REFRESH_RETRIES", original_retries)
        setattr(auto_update, "async_get_latest_published_release", original_lookup)
    assert result is None
    assert not any(domain == "update" and service == "install" for domain, service, _, _ in hass.services.calls)


def test_fork_update_version_comparison_never_guesses_or_downgrades():
    assert auto_update._version_is_newer("v2.12.1572-nir.2", "v2.12.1572-nir.1")
    assert auto_update._version_is_newer("v2.12.1572-nir.1", "2.12.1572")
    assert not auto_update._version_is_newer("v2.12.1571-nir.9", "v2.12.1572-nir.1")
    assert not auto_update._version_is_newer("v2.12.1572-nir.1", "v2.12.1572-nir.1")
    assert not auto_update._version_is_newer("v2.12.1573", "v2.12.1572-nir.1")
    assert not auto_update._version_is_newer("unexpected", "v2.12.1572-nir.1")


def test_missing_or_non_hacs_registry_identity_cannot_install():
    state = _State("update.fork_renamed", "on", {
        "friendly_name": "PowerSync",
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
    })
    original_retries = auto_update.HACS_REFRESH_RETRIES
    setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    try:
        for entries in ({}, {state.entity_id: types.SimpleNamespace(
            platform="power_sync", unique_id="1377010839",
        )}):
            hass = _Hass([state], registry_entries=entries)
            assert auto_update.find_power_sync_update_entities(hass) == []
            assert asyncio.run(auto_update.async_install_power_sync_update(hass)) is None
            assert not any(service == "install" for _, service, _, _ in hass.services.calls)
    finally:
        setattr(auto_update, "HACS_REFRESH_RETRIES", original_retries)


def test_published_release_lookup_uses_fork_and_rejects_upstream_tags():
    requested_urls: list[str] = []
    next_tag = ["v2.12.1572-nir.2"]

    class _Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def json(self):
            return {"tag_name": next_tag[0]}

    class _Session:
        def get(self, url, **_kwargs):
            requested_urls.append(url)
            return _Response()

    module = types.ModuleType("homeassistant.helpers.aiohttp_client")
    setattr(module, "async_get_clientsession", lambda hass: _Session())
    previous = sys.modules.get(module.__name__, _MISSING)
    sys.modules[module.__name__] = module
    try:
        assert asyncio.run(auto_update.async_get_latest_published_release(_Hass([]))) == (
            auto_update.PublishedRelease("v2.12.1572-nir.2", "2.12.1572-nir.2")
        )
        next_tag[0] = "v2.12.1573"
        assert asyncio.run(auto_update.async_get_latest_published_release(_Hass([]))) is None
    finally:
        if previous is _MISSING:
            sys.modules.pop(module.__name__, None)
        else:
            assert isinstance(previous, types.ModuleType)
            sys.modules[module.__name__] = previous
    assert requested_urls == [
        "https://api.github.com/repos/nirnachmani/powersync-nir/releases/latest"
    ] * 2


def test_install_does_not_mutate_hacs_repository_internals():
    state = _State(
        "update.power_sync_update",
        "on",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 3,
            "installed_version": "2.12.272-nir.1",
            "latest_version": "2.12.273-nir.1",
        },
    )
    hass = _Hass([state])
    repository = _PrivateHacsRepository()
    hass.data["hacs"] = types.SimpleNamespace(
        repositories=types.SimpleNamespace(list_downloaded=[repository])
    )

    result = asyncio.run(auto_update.async_install_power_sync_update(hass))

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert repository.refresh_count == 0
    assert repository.content.path.remote == "custom_components"
    assert (
        "update",
        "install",
        {"entity_id": "update.power_sync_update", "version": "2.12.273-nir.1"},
        True,
    ) in hass.services.calls


def test_pending_restart_of_older_fork_release_installs_newer_before_restart():
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.2",
        "release_summary": "Restart of Home Assistant required",
    })
    hass = _Hass([state])
    assert asyncio.run(auto_update.async_install_power_sync_update(hass)) == (
        auto_update.AutoUpdateInstallResult(
            entity_id=state.entity_id, action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
        )
    )
    assert ("update", "install", {
        "entity_id": state.entity_id, "version": "v2.12.1572-nir.2",
    }, True) in hass.services.calls


@pytest.mark.parametrize(("installed", "listed", "published", "pending_restart", "expected"), [
    ("v2.12.2184-nir.1", "v2.12.2184-nir.2", "v2.12.2186-nir.1", False, "v2.12.2186-nir.1"),
    ("v2.12.2186-nir.1", "v2.12.2186-nir.2", "v2.12.2186-nir.10", False, "v2.12.2186-nir.10"),
    ("v2.12.2184-nir.1", "v2.12.2186-nir.2", "v2.12.2186-nir.1", False, "v2.12.2186-nir.2"),
    ("v2.12.2184-nir.1", "v2.12.2186-nir.2", "v2.12.2186-nir.2", False, "v2.12.2186-nir.2"),
    ("v2.12.2184-nir.1", "v2.12.2184-nir.2", None, False, "v2.12.2184-nir.2"),
    ("v2.12.2184-nir.1", "v2.12.2184-nir.2", "v2.12.2186", False, "v2.12.2184-nir.2"),
    ("v2.12.2184-nir.2", "v2.12.2184-nir.2", "v2.12.2186-nir.1", True, "v2.12.2186-nir.1"),
    ("v2.12.2184-nir.2", "v2.12.2184-nir.2", None, True, None),
])
def test_scheduled_update_pins_newest_verified_fork_release(
    monkeypatch, installed, listed, published, pending_restart, expected,
):
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3, "installed_version": installed, "latest_version": listed,
        "release_summary": "Home Assistant restart required" if pending_restart else "",
    })
    hass = _Hass([state])
    lookup = AsyncMock(return_value=(
        auto_update.PublishedRelease(published, published.removeprefix("v")) if published else None
    ))
    monkeypatch.setattr(auto_update, "async_get_latest_published_release", lookup)
    monkeypatch.setattr(auto_update.asyncio, "sleep", AsyncMock())
    asyncio.run(auto_update.async_run_power_sync_auto_update(
        hass, types.SimpleNamespace(entry_id="nightly"), _Store(),
    ))
    assert [call for call in hass.services.calls if call[:2] == ("update", "install")] == (
        [("update", "install", {"entity_id": state.entity_id, "version": expected}, True)]
        if expected else []
    )
    assert hass.services.calls[-1] == ("homeassistant", "restart", None, False)
    lookup.assert_awaited_once_with(hass)


@pytest.mark.parametrize("change", [
    "repository", "registry", "duplicate", "install_lost", "version_lost", "unavailable", "removed", "busy",
    "newer_listing", "newer_installed",
])
def test_pending_update_rechecks_live_entity_and_versions_after_lookup(monkeypatch, change):
    cached = "v2.12.2184-nir.2"
    published = "v2.12.2186-nir.1"
    newer = "v2.12.2186-nir.2"
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3, "installed_version": "v2.12.2184-nir.1", "latest_version": cached,
    })
    hass = _Hass([state])

    async def lookup(_hass):
        if change == "repository":
            state.attributes["release_url"] = f"https://github.com/other/powersync-nir/releases/{cached}"
        elif change == "registry":
            hass.entity_registry.async_get = lambda _: types.SimpleNamespace(platform="hacs", unique_id="123")
        elif change == "duplicate":
            hass.states = _States([state, _State("update.powersync_update", "on", dict(state.attributes))])
        elif change == "install_lost":
            state.attributes["supported_features"] = 2
        elif change == "version_lost":
            state.attributes["supported_features"] = 1
        elif change == "unavailable":
            state.state = "unavailable"
        elif change == "removed":
            hass.states = _States([])
        elif change == "busy":
            state.attributes["in_progress"] = True
        elif change == "newer_listing":
            state.attributes["latest_version"] = newer
            state.attributes["release_url"] = f"https://github.com/nirnachmani/powersync-nir/releases/{newer}"
        elif change == "newer_installed":
            state.attributes["installed_version"] = newer
        return auto_update.PublishedRelease(published, published.removeprefix("v"))

    monkeypatch.setattr(auto_update, "async_get_latest_published_release", lookup)
    monkeypatch.setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    monkeypatch.setattr(auto_update.asyncio, "sleep", AsyncMock())
    asyncio.run(auto_update.async_run_power_sync_auto_update(
        hass, types.SimpleNamespace(entry_id="nightly"), _Store(),
    ))
    expected = [("homeassistant", "update_entity", {"entity_id": [state.entity_id]}, True)]
    if change == "newer_listing":
        expected.extend([
            ("update", "install", {"entity_id": state.entity_id, "version": newer}, True),
            ("homeassistant", "restart", None, False),
        ])
    assert hass.services.calls == expected


@pytest.mark.parametrize("outcome", ["refused", "stale_readback", "still_downloading", "completed"])
def test_older_pending_restart_waits_for_newer_pinned_install(monkeypatch, outcome):
    old = "v2.12.2184-nir.2"
    new = "v2.12.2186-nir.1"
    fork = _State("update.power_sync_update", "off", {
        "supported_features": 3, "installed_version": old, "latest_version": old,
        "release_summary": "Restart of Home Assistant required", "in_progress": False,
    })
    hass = _Hass([fork])
    entry = types.SimpleNamespace(entry_id="nightly")
    install = ("update", "install", {"entity_id": fork.entity_id, "version": new}, True)
    restart = ("homeassistant", "restart", None, False)
    clear_repair = Mock()
    report_failure = Mock()
    sleep = AsyncMock()
    monkeypatch.setattr(auto_update, "_clear_auto_update_failed_notice", clear_repair)
    monkeypatch.setattr(auto_update, "_raise_auto_update_failed_notice", report_failure)
    monkeypatch.setattr(auto_update.asyncio, "sleep", sleep)
    monkeypatch.setattr(auto_update, "async_get_latest_published_release", AsyncMock(
        return_value=auto_update.PublishedRelease(new, new.removeprefix("v")),
    ))

    async def run():
        install_started = asyncio.Event()
        finish_install = asyncio.Event()

        async def call(domain, service, data=None, *, blocking=False):
            request = (domain, service, data, blocking)
            hass.services.calls.append(request)
            if request == install:
                fork.attributes["in_progress"] = True
                install_started.set()
                await finish_install.wait()
                fork.attributes["in_progress"] = outcome == "still_downloading"
                if outcome == "refused":
                    raise RuntimeError("HACS refused the newer release")
                if outcome in ("completed", "still_downloading"):
                    # Even a matching tag is not completion if progress is active.
                    fork.attributes["installed_version"] = new.removeprefix("v")
            elif request == restart:
                assert fork.attributes["installed_version"] == new.removeprefix("v")
                assert fork.attributes["in_progress"] is False
                clear_repair.assert_called_once_with(hass)
                sleep.assert_awaited_once_with(auto_update.AUTO_UPDATE_RESTART_DELAY)

        monkeypatch.setattr(hass.services, "async_call", call)
        task = asyncio.create_task(auto_update.async_run_power_sync_auto_update(hass, entry, _Store()))
        try:
            await asyncio.wait_for(install_started.wait(), 1)
            assert not task.done() and fork.attributes["installed_version"] == old
            assert hass.services.calls == [
                ("homeassistant", "update_entity", {"entity_id": [fork.entity_id]}, True), install,
            ]
            clear_repair.assert_not_called()
            report_failure.assert_not_called()
            sleep.assert_not_awaited()
        finally:
            finish_install.set()
            await asyncio.wait_for(task, 1)

        assert hass.services.calls[2:] == ([restart] if outcome == "completed" else [])
        result = hass.data["power_sync"][entry.entry_id]["auto_update_last_result"]
        if outcome == "completed":
            assert result == auto_update.AUTO_UPDATE_ACTION_INSTALLED
            report_failure.assert_not_called()
        else:
            assert result == "error"
            report_failure.assert_called_once()
            clear_repair.assert_not_called()
            sleep.assert_not_awaited()

    asyncio.run(run())


def test_existing_download_cannot_restart_while_hacs_is_busy(monkeypatch):
    old = "v2.12.2184-nir.2"
    fork = _State("update.power_sync_update", "off", {
        "supported_features": 3, "installed_version": old, "latest_version": old,
        "release_summary": "Restart of Home Assistant required", "in_progress": True,
    })
    hass = _Hass([fork])
    clear_repair = Mock()
    monkeypatch.setattr(auto_update, "_clear_auto_update_failed_notice", clear_repair)
    monkeypatch.setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    monkeypatch.setattr(auto_update.asyncio, "sleep", AsyncMock())
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, types.SimpleNamespace(entry_id="nightly"), _Store()))
    assert hass.services.calls == [("homeassistant", "update_entity", {"entity_id": [fork.entity_id]}, True)]
    clear_repair.assert_not_called()


@pytest.mark.parametrize(("payload", "expected"), [
    ({"tag_name": "v2.12.2186-nir.1"}, "v2.12.2186-nir.1"),
    (ValueError("not JSON"), "v2.12.2184-nir.2"),
    ([], "v2.12.2184-nir.2"),
    (None, "v2.12.2184-nir.2"),
    ({"tag_name": 12}, "v2.12.2184-nir.2"),
    ({"tag_name": "v2.12.2186"}, "v2.12.2184-nir.2"),
    ({"tag_name": " v2.12.2186-nir.1 "}, "v2.12.2184-nir.2"),
])
def test_fork_github_response_selects_published_or_safe_pinned_fallback(monkeypatch, payload, expected):
    tag = "v2.12.2184-nir.2"
    state = _State("update.power_sync_update", "on", {
        "supported_features": 3, "installed_version": "v2.12.2184-nir.1", "latest_version": tag,
    })
    hass = _Hass([state])

    class _Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def json(self):
            if isinstance(payload, Exception):
                raise payload
            return payload

    get = Mock(return_value=_Response())
    helper = types.ModuleType("homeassistant.helpers.aiohttp_client")
    setattr(helper, "async_get_clientsession", lambda _: types.SimpleNamespace(get=get))
    monkeypatch.setitem(sys.modules, helper.__name__, helper)
    assert asyncio.run(auto_update.async_install_power_sync_update(hass)) == (
        auto_update.AutoUpdateInstallResult(state.entity_id, auto_update.AUTO_UPDATE_ACTION_INSTALLED)
    )
    assert hass.services.calls[-1] == ("update", "install", {"entity_id": state.entity_id, "version": expected}, True)
    get.assert_called_once()
    assert get.call_args.args == ("https://api.github.com/repos/nirnachmani/powersync-nir/releases/latest",)


def test_install_handles_hacs_pending_restart_without_reinstalling():
    state = _State(
        "update.power_sync_update",
        "off",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 1,
            "installed_version": "2.12.273-nir.1",
            "latest_version": "2.12.273-nir.1",
            "release_summary": "Restart of Home Assistant required",
        },
    )
    hass = _Hass([state])

    result = asyncio.run(auto_update.async_install_power_sync_update(hass))

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_PENDING_RESTART,
    )
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_install_uses_published_tag_when_hacs_metadata_stays_stale():
    """A generic entity refresh must not hide a newly published release."""
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1238-nir.1",
            "latest_version": "2.12.1238-nir.1",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246-nir.1", "2.12.1246-nir.1")

    original_release_lookup = auto_update.async_get_latest_published_release
    auto_update.async_get_latest_published_release = _published_release
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.powersync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert hass.services.calls == [
        (
            "homeassistant",
            "update_entity",
            {"entity_id": ["update.powersync_update"]},
            True,
        ),
        (
            "update",
            "install",
            {
                "entity_id": "update.powersync_update",
                "version": "v2.12.1246-nir.1",
            },
            True,
        ),
    ]


@pytest.mark.parametrize("pending", [False, True])
def test_hacs_fails_closed_without_specific_version_support(pending):
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 1,
            "installed_version": "2.12.1238-nir.1",
            "latest_version": "2.12.1240-nir.1" if pending else "2.12.1238-nir.1",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246-nir.1", "2.12.1246-nir.1")

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    original_interval = auto_update.HACS_REFRESH_INTERVAL_S
    auto_update.async_get_latest_published_release = _published_release
    auto_update.HACS_REFRESH_RETRIES = 1
    auto_update.HACS_REFRESH_INTERVAL_S = 0
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries
        auto_update.HACS_REFRESH_INTERVAL_S = original_interval

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_stale_release_never_writes_an_upstream_tag_even_if_version_claims_fork():
    state = _State("update.powersync_update", "off", {
        "supported_features": 3,
        "installed_version": "v2.12.1572-nir.1",
        "latest_version": "v2.12.1572-nir.1",
    })
    hass = _Hass([state])

    async def inconsistent_release(_hass):
        return auto_update.PublishedRelease("v2.12.1573", "2.12.1573-nir.1")

    original_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    setattr(auto_update, "async_get_latest_published_release", inconsistent_release)
    setattr(auto_update, "HACS_REFRESH_RETRIES", 1)
    try:
        assert asyncio.run(auto_update.async_install_power_sync_update(hass)) is None
    finally:
        setattr(auto_update, "async_get_latest_published_release", original_lookup)
        setattr(auto_update, "HACS_REFRESH_RETRIES", original_retries)
    assert not any(service == "install" for _, service, _, _ in hass.services.calls)


def test_stale_hacs_metadata_does_not_install_a_non_newer_release():
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1246-nir.1",
            "latest_version": "2.12.1246-nir.1",
        },
    )
    hass = _Hass([state])

    async def _published_release(_hass):
        return auto_update.PublishedRelease("v2.12.1246-nir.1", "2.12.1246-nir.1")

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    auto_update.async_get_latest_published_release = _published_release
    auto_update.HACS_REFRESH_RETRIES = 1
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_stale_hacs_metadata_fails_closed_when_release_lookup_is_unavailable():
    state = _State(
        "update.powersync_update",
        "off",
        {
            "friendly_name": "PowerSync update",
            "supported_features": 3,
            "installed_version": "2.12.1238-nir.1",
            "latest_version": "2.12.1238-nir.1",
        },
    )
    hass = _Hass([state])

    async def _unavailable_release(_hass):
        return None

    original_release_lookup = auto_update.async_get_latest_published_release
    original_retries = auto_update.HACS_REFRESH_RETRIES
    auto_update.async_get_latest_published_release = _unavailable_release
    auto_update.HACS_REFRESH_RETRIES = 1
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.async_get_latest_published_release = original_release_lookup
        auto_update.HACS_REFRESH_RETRIES = original_retries

    assert result is None
    assert not any(
        domain == "update" and service == "install"
        for domain, service, _data, _blocking in hass.services.calls
    )


def test_install_retries_when_hacs_entity_appears_after_scheduler_starts():
    state = _State(
        "update.power_sync_update",
        "on",
        {
            "friendly_name": "PowerSync Update",
            "supported_features": 3,
            "installed_version": "2.12.1231-nir.1",
            "latest_version": "2.12.1232-nir.1",
            "release_url": "https://github.com/nirnachmani/powersync-nir/releases/2.12.1232-nir.1",
        },
    )

    class _DelayedStates(_States):
        def __init__(self) -> None:
            super().__init__([state])
            self.discovery_count = 0

        def async_all(self, domain: str) -> list[_State]:
            assert domain == "update"
            self.discovery_count += 1
            return [] if self.discovery_count == 1 else self._states

    hass = _Hass([])
    hass.states = _DelayedStates()
    original_interval = auto_update.HACS_REFRESH_INTERVAL_S
    auto_update.HACS_REFRESH_INTERVAL_S = 0
    try:
        result = asyncio.run(auto_update.async_install_power_sync_update(hass))
    finally:
        auto_update.HACS_REFRESH_INTERVAL_S = original_interval

    assert result == auto_update.AutoUpdateInstallResult(
        entity_id="update.power_sync_update",
        action=auto_update.AUTO_UPDATE_ACTION_INSTALLED,
    )
    assert hass.states.discovery_count == 5  # rediscovery, then recheck after each awaited boundary


def test_scheduler_dispatches_state_refresh_for_already_ran_decision():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-213"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "09:40",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-04"}

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    original_send = auto_update.async_dispatcher_send
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    auto_update.async_dispatcher_send = (
        lambda hass, signal: captured.setdefault("signals", []).append(signal)
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        captured["callback"](datetime(2026, 9, 4, 9, 40))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker
        auto_update.async_dispatcher_send = original_send

    entry_data = hass.data["power_sync"]["ticket-213"]
    assert entry_data["auto_update_last_check_decision"] == "already_ran_today"
    assert captured["signals"] == ["power_sync_ticket-213_auto_update_state"]


def test_scheduler_keeps_late_evening_window_across_midnight():
    captured: dict[str, object] = {}
    runs: list[date] = []

    class _Entry:
        entry_id = "ticket-401"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-04"}

    async def _record_run(_hass, _entry, _store, *, scheduled_date):
        runs.append(scheduled_date)

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    original_run = auto_update.async_run_power_sync_auto_update
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    auto_update.async_run_power_sync_auto_update = _record_run
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        callback = captured["callback"]
        callback(datetime(2026, 9, 6, 0, 30))
        assert hass.data["power_sync"]["ticket-401"][
            "auto_update_last_check_decision"
        ] == "triggered"
        callback(datetime(2026, 9, 6, 23, 0))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker
        auto_update.async_run_power_sync_auto_update = original_run

    assert runs == [date(2026, 9, 5), date(2026, 9, 6)]


def test_scheduler_keeps_before_and_end_boundaries_for_late_evening_slot():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-401-boundaries"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return None

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        callback = captured["callback"]
        callback(datetime(2026, 9, 5, 22, 59))
        assert hass.data["power_sync"]["ticket-401-boundaries"][
            "auto_update_last_check_decision"
        ] == "before_window"
        callback(datetime(2026, 9, 6, 3, 0))
        assert hass.data["power_sync"]["ticket-401-boundaries"][
            "auto_update_last_check_decision"
        ] == "before_window"
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker


def test_scheduler_does_not_repeat_persisted_prior_evening_slot_after_midnight():
    captured: dict[str, object] = {}

    class _Entry:
        entry_id = "ticket-401-persisted"
        data: dict = {}
        options = {
            "auto_update_enabled": True,
            "auto_update_time": "23:00",
        }

    class _ScheduleStore:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def async_load(self):
            return {"last_run_date": "2026-09-05"}

    original_store = auto_update.Store
    original_tracker = auto_update.async_track_time_change
    auto_update.Store = _ScheduleStore
    auto_update.async_track_time_change = (
        lambda hass, callback, second=0: (
            captured.update(callback=callback, second=second) or (lambda: None)
        )
    )
    try:
        hass = _Hass([])
        asyncio.run(auto_update.async_setup_auto_update(hass, _Entry()))
        captured["callback"](datetime(2026, 9, 6, 0, 30))
    finally:
        auto_update.Store = original_store
        auto_update.async_track_time_change = original_tracker

    assert hass.data["power_sync"]["ticket-401-persisted"][
        "auto_update_last_check_decision"
    ] == "already_ran_today"


def test_auto_update_runner_persists_logical_scheduled_date():
    class _RunStore:
        saved: dict | None = None

        async def async_save(self, data):
            self.saved = data

    async def _no_update(_hass):
        return None

    original_install = auto_update.async_install_power_sync_update
    auto_update.async_install_power_sync_update = _no_update
    try:
        store = _RunStore()
        asyncio.run(
            auto_update.async_run_power_sync_auto_update(
                _Hass([]),
                types.SimpleNamespace(entry_id="ticket-401"),
                store,
                scheduled_date=date(2026, 9, 5),
            )
        )
    finally:
        auto_update.async_install_power_sync_update = original_install

    assert store.saved == {"last_run_date": "2026-09-05"}


@pytest.mark.parametrize("recovery", ["installed", "already_current", "registry_unavailable"])
def test_scheduled_fork_install_failure_opens_repair_until_verified_recovery(
    monkeypatch, recovery
):
    old_tag = "v2.12.2152-nir.8"
    new_tag = "v2.12.2158-nir.1"
    fork = _State(
        "update.power_sync_update", "on",
        {"supported_features": 3, "installed_version": old_tag, "latest_version": new_tag},
    )
    original = _State(
        "update.original_powersync_update", "on",
        {"supported_features": 3, "installed_version": "v2.12.2152",
         "latest_version": "v2.12.2158"},
    )
    hass = _Hass([fork, original])
    entry = types.SimpleNamespace(entry_id="nightly")
    issue_registry = types.SimpleNamespace(
        IssueSeverity=types.SimpleNamespace(WARNING="warning"),
        async_create_issue=Mock(),
        async_delete_issue=Mock(),
    )
    if recovery == "registry_unavailable":
        issue_registry.async_create_issue.side_effect = RuntimeError("Repairs unavailable")
    monkeypatch.setitem(sys.modules, "homeassistant.helpers", types.SimpleNamespace(
        issue_registry=issue_registry,
    ))
    monkeypatch.setattr(auto_update.asyncio, "sleep", AsyncMock())
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(auto_update, "async_get_latest_published_release", lookup)

    async def refuse(domain, service, data=None, *, blocking=False):
        if (domain, service) == ("update", "install"):
            hass.services.calls.append((domain, service, data, blocking))
            raise RuntimeError("Read the Marketplace warning first.\n" + "x" * 500)
        await _Services.async_call(hass.services, domain, service, data, blocking=blocking)

    def run():
        asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _Store()))

    with monkeypatch.context() as failed_install:
        failed_install.setattr(hass.services, "async_call", refuse)
        run()
    assert hass.data["power_sync"]["nightly"]["auto_update_last_result"] == "error"
    assert hass.services.calls == [
        ("homeassistant", "update_entity", {"entity_id": [fork.entity_id]}, True),
        ("update", "install", {"entity_id": fork.entity_id, "version": new_tag}, True),
    ]
    issue_registry.async_create_issue.assert_called_once()
    assert issue_registry.async_create_issue.call_args.args == (hass, "power_sync", "auto_update_failed")
    error = issue_registry.async_create_issue.call_args.kwargs["translation_placeholders"]["error"]
    assert len(error) == 300 and error.endswith("…")
    assert error.startswith("Read the Marketplace warning first. x")
    if recovery == "registry_unavailable":
        issue_registry.async_delete_issue.assert_not_called()
        return

    hass.services.calls.clear()
    release_url = fork.attributes.pop("release_url")
    run()  # The unverified original entity cannot cause install, restart or clear.
    assert hass.services.calls == []
    issue_registry.async_delete_issue.assert_not_called()
    fork.attributes["release_url"] = release_url

    if recovery == "already_current":
        fork.attributes["installed_version"] = new_tag.lstrip("v")
        run()  # Without a verified published-version readback, retain the issue.
        issue_registry.async_delete_issue.assert_not_called()
        lookup.return_value = auto_update.PublishedRelease(new_tag, new_tag.lstrip("v"))
        hass.services.calls.clear()
    run()
    issue_registry.async_delete_issue.assert_called_once_with(hass, "power_sync", "auto_update_failed")
    installs = [call for call in hass.services.calls if call[:2] == ("update", "install")]
    restarts = [call for call in hass.services.calls if call[:2] == ("homeassistant", "restart")]
    if recovery == "installed":
        assert installs == [("update", "install", {"entity_id": fork.entity_id, "version": new_tag}, True)]
        assert len(restarts) == 1
    else:
        assert installs == restarts == []


@pytest.mark.parametrize("change", ["install_feature_lost", "duplicate", "unavailable"])
def test_current_release_does_not_clear_repair_when_fork_entity_is_not_installable(monkeypatch, change):
    tag = "v2.12.2158-nir.1"
    fork = _State("update.power_sync_update", "off", {
        "supported_features": 3, "installed_version": tag, "latest_version": tag,
    })
    hass = _Hass([fork])
    clear = Mock()
    monkeypatch.setattr(auto_update, "_clear_auto_update_failed_notice", clear)
    monkeypatch.setattr(auto_update.asyncio, "sleep", AsyncMock())
    attempts = 0

    async def read_release(_hass):
        nonlocal attempts
        attempts += 1
        if attempts == auto_update.HACS_REFRESH_RETRIES:
            if change == "install_feature_lost":
                # SPECIFIC_VERSION alone does not make an entity install-capable.
                fork.attributes["supported_features"] = 2
            elif change == "duplicate":
                hass.states = _States([fork, _State(
                    "update.powersync_update", "off", dict(fork.attributes),
                )])
            else:
                fork.state = "unavailable"
        return auto_update.PublishedRelease(tag, tag.removeprefix("v"))

    monkeypatch.setattr(auto_update, "async_get_latest_published_release", read_release)
    entry = types.SimpleNamespace(entry_id="nightly")
    asyncio.run(auto_update.async_run_power_sync_auto_update(hass, entry, _Store()))

    assert attempts == auto_update.HACS_REFRESH_RETRIES
    assert hass.services.calls == [
        ("homeassistant", "update_entity", {"entity_id": [fork.entity_id]}, True),
    ] * attempts
    clear.assert_not_called()
