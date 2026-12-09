"""App site-name HTTP contract against an isolated config entry."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"


class Request(dict):
    def __init__(self, payload, *, admin=True):
        super().__init__(hass_user=SimpleNamespace(is_admin=admin))
        self.payload = payload

    async def json(self):
        return self.payload


@pytest.fixture
def site():
    tree = ast.parse((COMPONENT / "site_display_name.py").read_text())
    tree.body = [n for n in tree.body if not isinstance(n, ast.ImportFrom) or n.module == "__future__"]
    namespace: dict[str, Any] = dict(HomeAssistantView=object, DOMAIN="power_sync", web=SimpleNamespace(
        json_response=lambda body, status=200: SimpleNamespace(body=body, status=status)))
    exec(compile(tree, "site_display_name.py", "exec"), namespace)
    entry = SimpleNamespace(entry_id="one", options={"keep": 1})
    unloaded = SimpleNamespace(entry_id="old", options={"site_display_name": "Old"})
    runtime = {}

    def save(target, *, options):
        assert target is entry and runtime["_skip_reload"] is True
        target.options = options
        return True

    entries = SimpleNamespace(async_update_entry=Mock(side_effect=save),
                              async_entries=lambda domain: (unloaded, entry))
    hass = SimpleNamespace(config_entries=entries, data={"power_sync": {"one": runtime}})
    return namespace["SiteDisplayNameView"](hass), entry, entries.async_update_entry, runtime


def test_site_name_saves_reads_and_clears_without_changing_other_settings(site):
    view, entry, save, runtime = site
    assert view.requires_auth and view.url == "/api/power_sync/site_name"
    assert "register_view(SiteDisplayNameView(hass))" in (COMPONENT / "__init__.py").read_text()
    saved = asyncio.run(view.post(Request({"site_name": "  Beach   House  "})))
    assert saved.body == {"success": True, "site_name": "Beach House", "max_length": 40}
    assert asyncio.run(view.get(None)).body == saved.body
    assert entry.options == {"keep": 1, "site_display_name": "Beach House"}
    runtime.clear()
    assert asyncio.run(view.post(Request({"site_name": "Beach House"}))).status == 200
    assert save.call_count == 1 and not runtime
    assert asyncio.run(view.post(Request({"site_name": None}))).body["site_name"] == ""
    assert entry.options == {"keep": 1}


@pytest.mark.parametrize("payload,admin,status", [
    ({"site_name": "Home"}, False, 403), ({}, True, 400), ({"site_name": 5}, True, 400),
    ({"site_name": "a" * 41}, True, 400), ({"site_name": "Bad\x00name"}, True, 400),
])
def test_site_name_rejects_invalid_or_unauthorized_writes(site, payload, admin, status):
    view, entry, save, runtime = site
    response = asyncio.run(view.post(Request(payload, admin=admin)))
    assert response.status == status and response.body["success"] is False
    assert entry.options == {"keep": 1} and not runtime
    save.assert_not_called()


def test_failed_site_name_save_does_not_skip_next_reload(site):
    view, entry, save, runtime = site
    save.side_effect = None
    save.return_value = False
    assert asyncio.run(view.post(Request({"site_name": "Home"}))).status == 500
    assert "site_display_name" not in entry.options and not runtime
