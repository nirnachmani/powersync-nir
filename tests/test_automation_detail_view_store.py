"""Exercise the Android automation detail route with the real store API."""

import __future__
import ast
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"


def _load_class(path, name, namespace):
    node = next(node for node in ast.parse(path.read_text()).body
                if isinstance(node, ast.ClassDef) and node.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec",
                 flags=__future__.annotations.compiler_flag), namespace)
    return namespace[name]


def test_automation_detail_reads_and_updates_the_real_store():
    save = AsyncMock()
    logger = logging.getLogger(__name__)
    store_cls = _load_class(COMPONENT / "automations" / "__init__.py", "AutomationStore", {
        "_LOGGER": logger, "datetime": datetime,
        "Store": lambda *args: SimpleNamespace(async_save=save),
        "STORAGE_KEY": "test_automations", "STORAGE_VERSION": 1,
    })
    view_cls = _load_class(COMPONENT / "__init__.py", "AutomationDetailView", {
        "HomeAssistantView": object, "DOMAIN": "power_sync", "_LOGGER": logger,
        "web": SimpleNamespace(json_response=lambda body, status=200: (status, body)),
    })
    hass = SimpleNamespace(data={"power_sync": {}})
    store = hass.data["power_sync"]["automation_store"] = store_cls(hass)
    automation = store.create({"name": "Original"})
    view = view_cls(hass)
    automation_id = str(automation["id"])

    async def exercise():
        assert (await view.get(None, automation_id)) == (200, {"success": True, "automation": automation})
        assert (await view.get(None, "99"))[0] == 404
        edit = SimpleNamespace(json=AsyncMock(return_value={"name": "Edited"}))
        status, body = await view.put(edit, automation_id)
        assert status == 200 and body["automation"]["name"] == "Edited"
        assert (await view.put(edit, "99"))[0] == 404
        assert store.get_by_id(automation["id"])["name"] == "Edited"
        save.assert_awaited_once()

    assert view.url == "/api/power_sync/automations/{automation_id}" and view.requires_auth
    asyncio.run(exercise())
