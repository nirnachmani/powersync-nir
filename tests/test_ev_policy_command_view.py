"""Regression tests for dashboard EV policy command wiring."""

from __future__ import annotations

import ast
import asyncio
import copy
import pytest
from types import SimpleNamespace
from pathlib import Path


INIT_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)
ACTIONS_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "automations"
    / "actions.py"
)
FRONTEND_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "frontend"
    / "power-sync-strategy.js"
)


def test_vehicle_command_view_accepts_start_policy_charging():
    source = INIT_PATH.read_text()
    command_start = source.index("class EVVehicleCommandView")
    command_source = source[command_start:source.index("class SolarSurplusStatusView", command_start)]

    assert '"start_policy_charging"' in command_source
    assert "elif command == \"start_policy_charging\":" in command_source
    assert "self._finish_or_accept_start(" in command_source
    assert "lambda: self._start_policy_charging(" in command_source
    assert "except ValueError as err:" in command_source


def test_start_policy_charging_uses_mapping_and_owner_guard():
    source = INIT_PATH.read_text()
    method_start = source.index("    async def _start_policy_charging(")
    method_source = source[method_start:source.index("    async def _start_charging(", method_start)]

    assert "from .ev_policy import build_ev_policy_action" in method_source
    assert "build_ev_policy_action(policy, duration_minutes, preserve_home_battery)" in method_source
    assert "if action.action_type == \"start_ev_charging\":" in method_source
    assert "self._active_non_manual_owner_message(vehicle_vin)" in method_source
    assert "\"start_ev_charging_dynamic\"" not in method_source
    assert "\"Manual EV policy start from HA dashboard\"" in method_source


def _command_view_method(name: str, namespace: dict):
    """Compile one command-view method with its dependencies supplied by a test."""
    tree = ast.parse(INIT_PATH.read_text())
    command_view = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "EVVehicleCommandView"
    )
    method = copy.deepcopy(next(
        node for node in command_view.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name
    ))
    method.decorator_list = []
    method.returns = None
    for arg in [*method.args.args, *method.args.kwonlyargs]:
        arg.annotation = None
    method.body = [
        node for node in method.body
        if not isinstance(node, ast.ImportFrom)
    ]
    compiled = ast.Module(body=[method], type_ignores=[])
    ast.fix_missing_locations(compiled)

    exec(compile(compiled, str(INIT_PATH), "exec"), namespace)
    return namespace[name]


def test_manual_generic_service_failure_reaches_command_response_safely():
    async def failed_action(_hass, _entry, _action, params):
        params["_manual_command_failure"].update({
            "stage": "switch_service",
            "entity_id": "switch.garage_ev",
        })
        return False

    execute = _command_view_method(
        "_execute_manual_ev_action_for_entry",
        {"_execute_single_action": failed_action},
    )

    class _View:
        _hass = object()

        @staticmethod
        def _manual_action_params(_vehicle):
            return {"charger_type": "generic"}

    success, message = asyncio.run(
        execute(_View(), object(), "start_ev_charging", None, {}, "manual test")
    )

    assert success is False
    assert message == "Generic Charger switch service for switch.garage_ev failed"


def test_manual_generic_options_override_a_stale_app_profile():
    from test_ev_vehicle_status import _power_sync_module

    manual_params = {
        "charger_type": "generic",
        "charger_switch_entity": "switch.replacement",
        "charger_amps_entity": "number.replacement_amps",
        "charger_status_entity": "sensor.replacement_status",
        "charger_power_entity": "sensor.replacement_power",
    }
    module = _power_sync_module()

    class _View(module.EVVehicleCommandView):

        @staticmethod
        def _get_powersync_entry():
            return SimpleNamespace(entry_id="test", data={}, options={})

        @staticmethod
        def _manual_session_identity(_vehicle):
            return "generic_ev", manual_params

        @staticmethod
        def _get_vehicle_charging_config(*_vehicle_ids):
            return {
                "vehicle_id": "generic_ev",
                "charger_type": "generic",
                "charger_switch_entity": "input_boolean.deleted",
                "charger_amps_entity": "number.old_amps",
            }

    params = _View(SimpleNamespace())._manual_action_params("generic_ev")

    assert params["charger_switch_entity"] == "switch.replacement"
    assert params["charger_amps_entity"] == "number.replacement_amps"
    assert params["vehicle_id"] == "generic_ev"
    assert params["vehicle_vin"] is None


def test_manual_start_returns_the_safe_generic_failure_to_the_ui():
    start = _command_view_method("_start_charging", {})

    class _View:
        @staticmethod
        def _manual_action_params(_vehicle):
            return {"charger_type": "generic"}

        @staticmethod
        def _active_non_manual_owner_message(_vehicle):
            return None

        async def _loadpoint_ready_for_manual_start(self, _vehicle, _params):
            return True, ""

        async def _execute_manual_ev_action(self, *_args):
            return False, "Generic Charger switch service for switch.garage_ev failed"

    success, message = asyncio.run(start(_View(), None, None, "grid_allowed"))

    assert success is False
    assert message == "Generic Charger switch service for switch.garage_ev failed"


@pytest.mark.parametrize("policy,label", [
    ("solar_only", "Solar-only EV charging request accepted"),
    ("limited_grid_solar", "Limited grid + solar EV charging request accepted"),
])
@pytest.mark.parametrize("accepted", [True, False])
def test_dynamic_policy_response_distinguishes_acceptance_from_charging(policy, label, accepted):
    """An armed controller can wait without any positive vehicle command."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "manual_policy_response_helpers", INIT_PATH.with_name("ev_policy.py")
    )
    policy_module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through the module registry.
    import sys
    sys.modules[spec.name] = policy_module
    try:
        spec.loader.exec_module(policy_module)
    finally:
        sys.modules.pop(spec.name, None)

    start = _command_view_method("_start_policy_charging", {
        "build_ev_policy_action": policy_module.build_ev_policy_action,
        "_LOGGER": SimpleNamespace(info=lambda *_args: None),
    })
    actions = []
    deadlines = []

    class View:
        def _active_non_manual_owner_message(self, _vehicle):
            return None

        def _manual_action_params(self, _vehicle):
            return {"charger_type": "generic"}

        async def _loadpoint_ready_for_manual_start(self, *_args):
            return True, ""

        async def _execute_manual_ev_action(self, action, vehicle, params, _reason):
            actions.append((action, vehicle, params))
            # Dynamic action success means registration, including a pending
            # transport hold or waiting for solar; it need not issue Start.
            return accepted, ""

        def _schedule_policy_quick_stop(self, vehicle, duration, source):
            deadlines.append((vehicle, duration, source))
            return "scheduled"

        def _manual_loadpoint_id(self, vehicle):
            return vehicle

    success, message = asyncio.run(start(View(), policy, "VIN", 60))

    assert success is accepted
    assert len(actions) == 1
    assert actions[0][0:2] == ("start_ev_charging_dynamic", "VIN")
    if accepted:
        assert message == f"{label} for 60 minutes"
        assert "started" not in message.lower()
        assert deadlines == [("VIN", 60, policy)]
    else:
        assert message == f"Failed to start {policy} charging"
        assert deadlines == []


def test_known_manual_command_rejection_is_a_resolved_application_response(monkeypatch):
    """Keep a safe action failure visible to the dashboard's response branch."""
    from test_ev_vehicle_status import _power_sync_module

    module = _power_sync_module()

    class _Request:
        async def json(self):
            return {
                "command": "start_policy_charging",
                "policy": "full_grid_solar",
                "duration_minutes": 60,
                "preserve_home_battery": True,
            }

    class _Web:
        @staticmethod
        def json_response(payload, **kwargs):
            return {"payload": payload, "status": kwargs.get("status", 200)}

    monkeypatch.setattr(module, "web", _Web)

    class _View(module.EVVehicleCommandView):
        @staticmethod
        def _get_powersync_entry():
            return None

        @staticmethod
        def _get_vin_from_vehicle_id(_vehicle_id):
            return "generic_ev"

        async def _start_policy_charging(self, policy, vehicle, duration, preserve):
            assert (policy, vehicle, duration, preserve) == ("full_grid_solar", "generic_ev", 60, True)
            return False, "Generic Charger switch service for switch.garage_ev failed"

    response = asyncio.run(_View(SimpleNamespace()).post(_Request(), "generic_ev"))

    assert response == {
        "payload": {
            "success": False,
            "error": "Generic Charger switch service for switch.garage_ev failed",
        },
        "status": 200,
    }


@pytest.mark.parametrize("command", ["start_charging", "start_policy_charging"])
@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("case", ["fast_failure", "slow_success", "slow_failure", "disconnect", "stop", "unload"])
def test_mobile_start_response_does_not_own_the_whole_charger_transaction(monkeypatch, caplog, command, backend, case):
    from test_ev_vehicle_status import _power_sync_module

    module = _power_sync_module()
    physical = "generic_ev" if backend == "generic" else "sigenergy_charger"
    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})
    entry_data = {}
    hass = SimpleNamespace(data={"power_sync": {entry.entry_id: entry_data}})
    monkeypatch.setattr(module.web, "json_response", lambda payload, **kwargs: (kwargs.get("status", 200), payload))

    async def run():
        entered, finish, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stopping, finish_stop = asyncio.Event(), asyncio.Event()
        events = []

        class View(module.EVVehicleCommandView):
            _start_response_wait_seconds = 0.01 if case != "disconnect" else 10

            def _get_powersync_entry(self):
                return entry

            def _manual_action_params(self, vehicle):
                assert vehicle == physical
                return {"charger_type": backend, "vehicle_id": physical, "sigenergy_charger_type": "evac"}

            async def _loadpoint_ready_for_manual_start(self, vehicle, params):
                return True, ""

            async def _execute_manual_ev_action(self, action, vehicle, params, reason):
                assert vehicle == physical
                if action == "stop_ev_charging":
                    events.append("stop")
                    stopping.set()
                    await finish_stop.wait()
                    return True, ""
                events.append("start requested")
                entered.set()
                try:
                    if case != "fast_failure":
                        await finish.wait()
                    if case in ("fast_failure", "slow_failure"):
                        return False, "Charger refused offline test"
                    events.append("start completed")
                    return True, ""
                finally:
                    cleaned.set()

            def _schedule_manual_quick_stop(self, *args):
                events.append("timer armed")

        view = View(hass)

        async def post(action):
            async def body():
                return {"command": action, "vin": physical, "policy": "full_grid_solar", "duration_minutes": 60}
            return await view.post(SimpleNamespace(json=body), physical)

        request = asyncio.create_task(post(command))
        await asyncio.wait_for(entered.wait(), timeout=1)
        if case == "disconnect":
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            assert cleaned.is_set() and events == ["start requested"]
        elif case == "fast_failure":
            assert await request == (200, {"success": False, "error": "Charger refused offline test"})
        else:
            done, _ = await asyncio.wait({request}, timeout=0.2)
            if not done:
                finish.set()
                await request
                raise AssertionError("The HTTP response waited for the physical start to finish")
            status, result = request.result()
            assert status == 200 and result["success"] is True
            assert "accepted" in result["data"]["message"].lower() and not cleaned.is_set()
            if case == "stop":
                stop_request = asyncio.create_task(post("stop_charging"))
                await asyncio.wait_for(stopping.wait(), timeout=1)
                assert cleaned.is_set() and events == ["start requested", "stop"]
                status, result = await post(command)
                assert status == 200 and result == {"success": False, "error": "A stop is already in progress for this charger"}
                finish_stop.set()
                assert (await stop_request)[1]["success"] is True
            elif case == "unload":
                await module._cancel_entry_ev_http_starts(hass, entry)
                assert cleaned.is_set() and events == ["start requested"]
                assert (await post(command))[1]["success"] is False
            else:
                status, result = await post(command)
                assert status == 200 and result["success"] is False and "in progress" in result["error"]
                assert events == ["start requested"]
                finish.set()
                await cleaned.wait()
                await asyncio.sleep(0)
                assert events == (["start requested", "start completed", "timer armed"] if case == "slow_success"
                                  else ["start requested"])
                if case == "slow_failure":
                    assert "Charger refused offline test" in caplog.text
        assert not entry_data.get("_ev_http_start_tasks")
        assert not entry_data.get("_ev_http_stopping_loadpoints")

    asyncio.run(run())


@pytest.mark.parametrize("command,policy", [
    ("start_charging", None),
    ("start_policy_charging", "limited_grid_solar"),
])
@pytest.mark.parametrize("backend", ["generic", "sigenergy"])
@pytest.mark.parametrize("change", ["none", "selected_profile", "selector_episode", "lease", "queued_lease",
                                    "unshared_none", "unshared_lease"])
def test_http_accepted_start_keeps_original_write_authority(monkeypatch, command, policy, backend, change):
    """Pause the real action at the charger boundary, then change live authority."""
    import sys
    from datetime import datetime, timezone

    from test_ev_vehicle_status import _power_sync_module
    from test_shared_loadpoint_action_guard import _Entry, _Hass, actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac

    module = _power_sync_module()
    monkeypatch.setitem(sys.modules, "power_sync.automations.actions", actions)
    monkeypatch.setitem(sys.modules, "power_sync.automations.ev_ownership", ownership)
    monkeypatch.setattr(module.web, "json_response", lambda payload, **kwargs: (kwargs.get("status", 200), payload))
    monkeypatch.setattr(module.dt_util, "UTC", timezone.utc, raising=False)
    monkeypatch.setattr(module, "async_track_point_in_utc_time", lambda *_: lambda: None)
    shared = not change.startswith("unshared_")
    physical = "generic_ev" if backend == "generic" else "sigenergy_charger"
    profile = "shared_ev_profile_a" if shared else physical
    hass, entry = _Hass(profile_a_soc="50"), _Entry()
    monkeypatch.setattr(hass, "config_entries", SimpleNamespace(async_entries=lambda _domain: [entry]), raising=False)
    hass.states.async_all = lambda: []
    selector = hass.states.get("sensor.connected_vehicle")
    selector.last_changed = datetime.now(timezone.utc)
    hass.states.get("switch.shared_ev").state = "off"
    if backend == "sigenergy":
        entry.options = {**entry.options, "generic_charger_enabled": False,
                         "sigenergy_charger_enabled": True, "sigenergy_charger_type": "evac",
                         "sigenergy_charger_host": "charger.invalid"}
    if not shared:
        entry.options = {key: val for key, val in entry.options.items() if not key.startswith("shared_loadpoint_")}

    class View(module.EVVehicleCommandView):
        _start_response_wait_seconds = .01

        def _get_vehicle_charging_config(self, *ids):
            assert profile in ids
            return {"vehicle_id": profile, "charger_type": backend}

    class Request:
        async def json(self):
            return {"command": command, "policy": policy, "duration_minutes": 60, "vin": profile}

    async def run():
        reached, resume = asyncio.Event(), asyncio.Event()
        writes = []
        if change == "queued_lease":
            admit = actions._action_start_ev_charging_dynamic_locked

            async def delay_admission(*args, **kwargs):
                reached.set()
                await resume.wait()
                return await admit(*args, **kwargs)

            monkeypatch.setattr(actions, "_action_start_ev_charging_dynamic_locked", delay_admission)
        if backend == "generic":
            start = actions._start_generic_charger_switch

            async def delay_switch(*args, **kwargs):
                assert callable(kwargs["authorize_write"])
                reached.set()
                await resume.wait()
                return await start(*args, **kwargs)

            monkeypatch.setattr(actions, "_start_generic_charger_switch", delay_switch)

            async def record_service(domain, service, *_args, **_kwargs):
                writes.append((domain, service))

            hass.services.async_call.side_effect = record_service
        else:
            controller = FakeEvac()

            async def delay_register_write(amps=None):
                reached.set()
                await resume.wait()
                if not controller._shared_write_authorized():
                    return False
                writes.append(("evac", "start"))
                return True

            controller.start_charging.side_effect = delay_register_write
            controller.stop_charging.side_effect = lambda: writes.append(("evac", "stop")) or True
            monkeypatch.setattr(actions, "_new_sigenergy_charger", lambda _config: controller)

        status, response = await asyncio.wait_for(View(hass).post(Request(), profile), timeout=2)
        assert status == 200 and response["success"] is True and "accepted" in response["data"]["message"].lower(), response
        await asyncio.wait_for(reached.wait(), timeout=1)
        data = hass.data["power_sync"][entry.entry_id]
        task = data["_ev_http_start_tasks"][physical]
        original = ownership.get_ev_ownership(hass, entry, physical)[1]
        if change == "queued_lease" or not shared:
            assert original is None
        else:
            assert original is not None and original["active_profile_id"] == profile
        assert all(service not in ("turn_on", "turn_off", "start", "stop") for _, service in writes)
        before = list(writes)
        replacement = None
        if change == "selected_profile":
            selector.state, selector.last_changed = "tesla", datetime.now(timezone.utc)
        elif change == "selector_episode":
            # A → B → A before the write: the selected ID is the same, but
            # it no longer represents the selection on which the user acted.
            selector.last_changed = datetime.now(timezone.utc)
        elif change in ("lease", "queued_lease", "unshared_lease"):
            replacement = ownership.claim_ev_ownership(hass, entry, physical, owner_mode="manual",
                session_id="replacement", extra={"active_profile_id": profile} if shared else None)
            assert replacement is not original
        resume.set()
        success, _ = await asyncio.wait_for(task, timeout=1)
        if change in ("none", "unshared_none"):
            assert success is True
            assert writes[len(before):] == [("switch", "turn_on") if backend == "generic" else ("evac", "start")]
        else:
            assert writes == before
            assert success is False
            assert physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
            if replacement is not None:
                assert ownership.get_ev_ownership(hass, entry, physical)[1] is replacement

    actions._dynamic_ev_state.clear()
    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


def test_manual_owner_guard_uses_manual_takeover_policy():
    source = INIT_PATH.read_text()
    method_start = source.index(
        "    def _active_non_manual_owner_message("
    )
    method_source = source[
        method_start:source.index(
            "    async def _loadpoint_ready_for_manual_start(",
            method_start,
        )
    ]

    assert "can_claim_ev_ownership(" in method_source
    assert 'owner_mode="manual"' in method_source
    assert "return None if allowed else reason" in method_source
    assert "owner_family(" not in method_source


def test_dashboard_manual_start_does_not_block_automated_owner_takeover():
    source = FRONTEND_PATH.read_text()
    method_start = source.index("  _canStart(loadpoint) {")
    method_source = source[
        method_start:source.index("  _canStop(loadpoint) {", method_start)
    ]

    assert "loadpoint.connected" in method_source
    assert "!this._ownerConflict(loadpoint)" not in method_source


def test_manual_vehicle_config_lookup_filters_ambiguous_ble_only_vins():
    source = INIT_PATH.read_text()
    method_start = source.index("    def _get_vehicle_charging_config(")
    method_source = source[
        method_start:source.index("    def _manual_session_identity(", method_start)
    ]

    assert "_safe_vehicle_charging_configs" in method_source
    assert "safe_configs = _safe_vehicle_charging_configs(" in method_source
    assert "for config in safe_configs:" in method_source


def test_manual_action_params_carries_stored_vehicle_display_name():
    source = INIT_PATH.read_text()
    method_start = source.index("    def _manual_action_params(")
    method_source = source[
        method_start:source.index("    def _generic_charger_ready_for_start(", method_start)
    ]

    assert 'if stored_config.get("display_name"):' in method_source
    assert 'params["vehicle_name"] = stored_config["display_name"]' in method_source


def test_widget_data_uses_canonical_display_snapshot():
    source = INIT_PATH.read_text()
    view_start = source.index("class EVWidgetDataView")
    view_source = source[
        view_start:source.index("class EVLoadpointStatusView", view_start)
    ]

    assert "_get_ev_display_coordinator(" in view_source
    assert "display_snapshot_to_widgets(snapshot)" in view_source
    assert "_get_ev_vehicles_status" not in view_source


def test_solar_surplus_api_uses_shared_settings_writer():
    import ast

    source = INIT_PATH.read_text()
    view = next(node for node in ast.parse(source).body
                if isinstance(node, ast.ClassDef) and node.name == "SolarSurplusConfigView")
    post = next(node for node in view.body
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "post")
    post_source = ast.get_source_segment(source, post)
    assert "await async_update_solar_surplus_config(" in post_source
    assert "self._hass, entry, store, data" in post_source


def test_policy_quick_stop_does_not_replace_dynamic_controller_timer():
    source = INIT_PATH.read_text()
    method_start = source.index("    def _schedule_policy_quick_stop(")
    method_source = source[method_start:source.index("    async def _start_policy_charging(", method_start)]

    assert "quick_stop_timer" in method_source
    assert "state[\"quick_stop_timer\"]" in method_source
    assert "stop_ev_charging_dynamic" in method_source
    assert "state[\"cancel_timer\"]" not in method_source


def test_dynamic_stop_cancels_policy_quick_stop_timer():
    source = ACTIONS_PATH.read_text()
    method_start = source.index("async def _action_stop_ev_charging_dynamic(")
    method_source = source[method_start:]

    assert "quick_stop_timer = state.get(\"quick_stop_timer\")" in method_source
    assert "quick_stop_timer()" in method_source


def test_manual_quick_session_restart_resumes_deadline_without_start_resend():
    source = INIT_PATH.read_text()
    method_start = source.index("    async def restore_manual_quick_sessions(")
    method_source = source[
        method_start:source.index("    def _schedule_policy_quick_stop(", method_start)
    ]

    assert '"start_ev_charging"' not in method_source
    assert '"stop_ev_charging"' in method_source
    assert 'if loadpoint_id in expired:' in method_source
    assert 'switch_state.state == "off"' in method_source
    assert "await record_manual_ev_charging_session(" in method_source
    assert "self._arm_manual_quick_stop(" in method_source
    assert "stops_at.astimezone(dt_util.UTC)" in method_source
    assert "dt_util.utcnow()" not in method_source


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
def test_timed_manual_hold_recovery_and_expiry_are_scoped_to_original_session(monkeypatch, backend):
    from datetime import datetime, timedelta, timezone
    import sys
    from unittest.mock import AsyncMock

    from test_ev_vehicle_status import _power_sync_module
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import setup

    module = _power_sync_module()
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.setitem(sys.modules, 'power_sync.automations.ev_ownership', ownership)
    monkeypatch.setattr(module.dt_util, 'UTC', timezone.utc, raising=False)

    async def run():
        hass, entry, store, physical, params, runtime, lease = setup(backend)
        profile = 'shared_ev_profile_a'
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(hours=1)
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = now - timedelta(minutes=6)
        lease.update(owner_mode='manual', started_at=(now - timedelta(minutes=5)).isoformat())
        runtime['ownership'] = lease
        params.update(owner_mode='manual', manual_preserve_home_battery=True)
        data = hass.data['power_sync'][entry.entry_id]
        if backend == 'sigenergy':
            data.update(observed_sigenergy_charger_state_at=now, observed_sigenergy_charger_state=SimpleNamespace(
                charger_type='evac', status='c1', is_connected=True, is_charging=True, power_kw=1.38))
        else:
            get = hass.states.get
            meter = SimpleNamespace(state='1380', attributes={'unit_of_measurement': 'W'}, last_reported=now)
            hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else get(entity)

        class View(module.EVVehicleCommandView):
            def _manual_loadpoint_id(self, vehicle):
                assert vehicle == profile
                return physical

            def _manual_action_params(self, vehicle):
                assert vehicle == profile
                return dict(params)

        timers, cancels = [], []

        def arm(_hass, callback, expires):
            timers.append((callback, expires))
            return lambda: cancels.append(expires)

        monkeypatch.setattr(module, 'async_track_point_in_utc_time', arm)
        view = View(hass)
        stop = AsyncMock()
        monkeypatch.setattr(view, '_execute_manual_ev_action_for_entry', stop)
        assert view._arm_manual_quick_stop(entry, profile, deadline, 60, 'grid_allowed') == deadline.isoformat()
        assert lease['resume_params']['manual_preserve_home_battery'] is True
        await ownership.persist_ev_runtime_state(hass, entry, store)
        restart_store = type(store)(copy.deepcopy(store.saved))
        params['manual_preserve_home_battery'] = False
        renewal = deadline + timedelta(minutes=10)
        view._arm_manual_quick_stop(entry, profile, renewal, 70, 'grid_allowed')
        assert lease['resume_params']['manual_preserve_home_battery'] is False
        assert cancels == [deadline]
        await timers[0][0](deadline)
        stop.assert_not_awaited()
        await timers[1][0](renewal)
        assert [call.args[1:3] for call in stop.await_args_list] == [('stop_ev_charging', profile)]
        stop_params = stop.await_args_list[0].args[3]
        assert stop_params['_expected_shared_stop_lease'] is lease
        assert stop_params['_expected_shared_stop_runtime'] is runtime
        assert stop_params['_expected_shared_stop_identity']['expires_at'] == renewal.isoformat()
        stop.reset_mock()

        recorded = AsyncMock()
        monkeypatch.setattr(actions, 'record_manual_ev_charging_session', recorded)
        monkeypatch.setattr(view, '_arm_manual_quick_stop', lambda *_: None)
        del params['manual_preserve_home_battery']  # Restoring must source it from the saved timer.
        recovery = ownership.restore_ev_runtime_state(hass, entry, restart_store)
        resumable = recovery['resumable_manual_sessions']
        assert list(resumable) == [physical]
        await view.restore_manual_quick_sessions(entry, resumable, recovery['expired_manual_sessions'])
        recorded.assert_awaited_once()
        _, _, loadpoint, restored = recorded.await_args_list[0].args
        assert loadpoint == physical
        assert restored['manual_preserve_home_battery'] is True
        assert restored['expires_at'] == deadline.isoformat()
        stop.assert_not_awaited()
        recorded.reset_mock()
        await view.restore_manual_quick_sessions(entry, {}, resumable)
        assert [call.args[1:3] for call in stop.await_args_list] == [('stop_ev_charging', profile)]
        recorded.assert_not_awaited()
        stop.reset_mock()
        selector.last_changed = now  # Same label, but a different selection episode.
        await view.restore_manual_quick_sessions(entry, resumable, {})
        await view.restore_manual_quick_sessions(entry, {}, resumable)
        recorded.assert_not_awaited()
        stop.assert_not_awaited()

    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


@pytest.mark.parametrize('backend', ['generic', 'sigenergy'])
@pytest.mark.parametrize('case', ['timer', 'already_expired', 'replacement', 'superseded', 'limited'])
def test_manual_hold_restart_uses_real_charger_action_path(monkeypatch, backend, case):
    import sys
    from datetime import datetime, timedelta, timezone

    from test_ev_vehicle_status import _power_sync_module
    from test_shared_loadpoint_action_guard import actions, ownership
    from test_shared_pause_evac_behavior import FakeEvac, setup

    module = _power_sync_module()
    monkeypatch.setitem(sys.modules, 'power_sync.automations.actions', actions)
    monkeypatch.setitem(sys.modules, 'power_sync.automations.ev_ownership', ownership)
    monkeypatch.setattr(module.dt_util, 'UTC', timezone.utc, raising=False)
    monkeypatch.setattr(actions, 'async_track_time_interval', lambda *_: lambda: None)

    async def run():
        hass, entry, store, physical, params, _, lease = setup(backend)
        profile = 'shared_ev_profile_a'
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(minutes=-1 if case == 'already_expired' else 10)
        selector = hass.states.get('sensor.connected_vehicle')
        selector.last_changed = now - timedelta(minutes=30)
        data = hass.data['power_sync'][entry.entry_id]
        if backend == 'sigenergy':
            params['sigenergy_charger_type'] = 'evac'
            data.update(observed_sigenergy_charger_state_at=now, observed_sigenergy_charger_state=SimpleNamespace(
                charger_type='evac', status='c1', is_connected=True, is_charging=True, power_kw=1.38))
        else:
            get = hass.states.get
            meter = SimpleNamespace(state='1380', attributes={'unit_of_measurement': 'W'}, last_reported=now)
            hass.states.get = lambda entity: meter if entity == 'sensor.shared_ev_power' else get(entity)
        params.update(vehicle_id=physical, vehicle_vin=None, voltage=230, phases=1)
        lease.update(owner_mode='manual_limited_grid_solar' if case == 'limited' else 'manual',
                     source_mode='limited_grid_solar' if case == 'limited' else 'grid_allowed',
                     started_at=(now - timedelta(minutes=15)).isoformat(), expires_at=deadline.isoformat(),
                     duration_minutes=25, quick_control=True,
                     resume_params={'manual_preserve_home_battery': True, 'fixed_charge_amps': 6})
        await ownership.persist_ev_runtime_state(hass, entry, store)
        actions._dynamic_ev_state.clear()
        recovery = ownership.restore_ev_runtime_state(hass, entry, type(store)(copy.deepcopy(store.saved)))
        controller = FakeEvac()
        monkeypatch.setattr(actions, '_new_sigenergy_charger', lambda _: controller)
        fenced_writes = []

        def assert_write_ahead_fence():
            pending = store.saved['_shared_pending_stops'][physical]
            assert pending['profile_id'] == profile
            assert actions.is_shared_stop_fenced(hass, entry, physical)
            fenced_writes.append(physical)

        async def generic_write(domain, service, *_args, **_kwargs):
            assert (domain, service) == ('switch', 'turn_off')
            assert_write_ahead_fence()

        async def evac_stop():
            assert_write_ahead_fence()
            return await controller.stop()

        hass.services.async_call.side_effect = generic_write
        controller.stop_charging.side_effect = evac_stop
        timers, cancelled = [], []

        def track(_hass, callback, expires):
            timers.append((callback, expires))
            return lambda: cancelled.append(callback)

        monkeypatch.setattr(module, 'async_track_point_in_utc_time', track)

        class View(module.EVVehicleCommandView):
            def _manual_action_params(self, vehicle):
                assert vehicle == profile
                return {key: value for key, value in params.items() if key not in ('dynamic_mode', 'owner_mode')}

        def charger_writes():
            return [(call.args[0], call.args[1]) for call in hass.services.async_call.await_args_list]

        def assert_no_start():
            assert not any(service == 'turn_on' for _, service in charger_writes())
            controller.start_charging.assert_not_awaited()

        view = View(hass)
        await view.restore_manual_quick_sessions(entry, recovery['resumable_manual_sessions'],
                                                recovery['expired_manual_sessions'])
        assert_no_start()
        if case == 'limited':
            assert not recovery['resumable_manual_sessions'] and not recovery['expired_manual_sessions']
            assert not timers and physical not in actions._dynamic_ev_state.get(entry.entry_id, {})
            assert not charger_writes()
            controller.stop_charging.assert_not_awaited()
            return
        if case != 'already_expired':
            assert not charger_writes()
            controller.stop_charging.assert_not_awaited()
            recovered = actions._dynamic_ev_state[entry.entry_id][physical]
            assert recovered['params']['manual_preserve_home_battery'] is True
            assert len(timers) == 1 and timers[0][1] == deadline
            callback = timers[0][0]
            if case == 'replacement':
                await actions.clear_tracked_ev_charging_session(hass, entry, physical)
                assert callback in cancelled
                await actions.record_manual_ev_charging_session(hass, entry, physical, params)
                replacement = actions._dynamic_ev_state[entry.entry_id][physical]
                assert replacement is not recovered
                await callback(deadline)  # Deliver an already queued callback after cancellation.
                assert actions._dynamic_ev_state[entry.entry_id][physical] is replacement
                assert not charger_writes()
                controller.stop_charging.assert_not_awaited()
                assert not actions.is_shared_stop_fenced(hass, entry, physical)
                return
            if case == 'superseded':
                deadline += timedelta(minutes=10)
                assert view._arm_manual_quick_stop(entry, profile, deadline, 35, 'grid_allowed') == deadline.isoformat()
                assert callback in cancelled
                await callback(timers[0][1])
                assert not charger_writes()
                controller.stop_charging.assert_not_awaited()
                assert not actions.is_shared_stop_fenced(hass, entry, physical)
                callback = timers[-1][0]
            await callback(deadline)
            await callback(deadline)
        else:
            assert not timers
        assert_no_start()
        if backend == 'generic':
            assert charger_writes() == [('switch', 'turn_off')]
        else:
            controller.stop_charging.assert_awaited_once()
            controller.set_charging_amps.assert_not_awaited()
        pending = store.saved['_shared_pending_stops'][physical]
        assert pending['profile_id'] == profile and pending['dispatch_at']
        assert actions.is_shared_stop_fenced(hass, entry, physical)
        assert fenced_writes == [physical]

    try:
        asyncio.run(run())
    finally:
        actions._dynamic_ev_state.clear()


def test_unload_does_not_drop_nonmanual_dynamic_ev_sessions():
    source = INIT_PATH.read_text()
    unload_start = source.index("async def async_unload_entry(")
    unload_source = source[unload_start:]

    assert "_dynamic_ev_state.pop(entry.entry_id" not in unload_source
