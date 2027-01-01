"""Home Assistant wiring for negative-import PV production controls.

Adapted from upstream 24fcc7d for Amber, Sigenergy, and explicitly configured
vendor-neutral PV entities only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import asyncio

from homeassistant.helpers.storage import Store
from .demand_charge_config import configured_demand_window
from .solar_production import (
    ENABLED, ENTITIES, ALL_PV, EntityProductionTarget, ProductionStopManager,
    current_import_quote, finite_number, _datetime,
)
from .solar_production_native import NATIVE_BRANDS, NativeProductionTarget

_LOGGER = logging.getLogger(__name__)
POWER_ENTITY = "solar_production_power_entity"
PRICE_ENTITY = "solar_production_import_price_entity"


class SolarProductionRuntime:
    def __init__(self, hass, entry, data, permitted, amber_coordinator):
        self.hass, self.entry, self.data = hass, entry, data
        self.amber_coordinator = amber_coordinator
        self.controllers = {}
        self._permission = permitted
        self.manager = ProductionStopManager(
            Store(hass, 1, f"power_sync.solar_production.{entry.entry_id}"),
            self.target, permitted,
            data.setdefault("inverter_control_lock", asyncio.Lock()),
            stop_permitted=self.can_stop,
        )
        self.paused = False
        self._terminal = False
        self._lifecycle_lock = asyncio.Lock()
        self._temporary_handoffs = 0
        self._temporary_handoff_base_paused = False
        self.after_restore = None
        self._tick_running = False
        self._confirmed_negative_end = None
        self._gap_timer = None

    @property
    def terminal(self):
        """Return whether irreversible config-entry shutdown has started."""
        return self._terminal

    def option(self, key, default=None):
        return self.entry.options.get(key, self.entry.data.get(key, default))

    def price(self):
        quote = self.price_quote()
        return quote[0] if quote else None

    def price_quote(self, *, confirmed_only=False):
        # A configured retail-price entity extends this to every tariff provider.
        # It must carry explicit interval bounds; last_changed alone is not a
        # tariff validity period (a price can remain unchanged across slots).
        entity = self.option(PRICE_ENTITY)
        if entity:
            state = self.hass.states.get(entity)
            if state is None:
                return None
            attrs = state.attributes
            unit = str(attrs.get("unit_of_measurement", "")).lower()
            factor = 100 if unit in ("$/kwh", "eur/kwh", "gbp/kwh", "aud/kwh", "€/kwh", "£/kwh") else 1 if unit in ("c/kwh", "¢/kwh", "p/kwh") else None
            price = finite_number(state.state)
            if price is None or factor is None:
                return None
            from types import SimpleNamespace
            coordinator = SimpleNamespace(data={"current": [{
                "type": "CurrentInterval", "channelType": "general", "perKwh": price * factor,
                "estimate": attrs.get("estimate"),
                "startTime": attrs.get("startTime") or attrs.get("valid_from"),
                "endTime": attrs.get("endTime") or attrs.get("valid_to"),
            }]})
            return current_import_quote((coordinator,), datetime.now(timezone.utc), confirmed_only=confirmed_only)
        # This private port admits only configured Amber retail intervals.
        if self.option("electricity_provider", "amber") != "amber":
            return None
        return current_import_quote(
            (self.amber_coordinator,), datetime.now(timezone.utc), confirmed_only=True,
        )

    def grid_connected(self):
        now = datetime.now(timezone.utc)
        entity = self.option("solar_production_grid_connected_entity")
        if entity:
            state = self.hass.states.get(entity)
            value = str(state.state).lower() if state else ""
            stamp = _datetime(getattr(state, "last_reported", None) or getattr(state, "last_updated", None))
            connected = value == "on" if str(entity).startswith("binary_sensor.") else value in ("active", "connected", "systemgridconnected", "on-grid", "on grid", "on_grid")
        elif self.option("battery_system") == "sigenergy":
            # A fresh native on/off-grid register can substitute for an
            # unconfigured sensor, not contradict a configured one. Never
            # infer grid connection from inverter power or a retained frame.
            coordinator = self.data.get("sigenergy_coordinator")
            if getattr(coordinator, "last_update_success", False) is not True:
                return False
            data = getattr(coordinator, "data", None)
            if not isinstance(data, dict) or data.get("telemetry_ready") is False:
                return False
            stamp = _datetime(data.get("last_update"))
            connected = str(data.get("grid_status", "")).lower() == "active"
        else:
            return False
        return bool(connected and stamp and timedelta(0) <= now - stamp <= timedelta(seconds=90))

    def wants_import(self):
        price = self.price()
        return (not self.paused and self.option(ENABLED, False) and price is not None
                and price < 0 and self._permission() and not self.demand_protected())

    def demand_protected(self):
        demand = configured_demand_window(self.entry)
        if demand is None:
            return False
        from homeassistant.util import dt as dt_util

        # Start restoring during the minute before the protected window.
        return demand.overlaps(dt_util.now(), 2)

    def can_project(self):
        return bool(
            self.option(ENABLED, False) and self.option(ALL_PV, False)
            and self.manager.device_confirmed and not self.manager.suspended
            and self.manager.physical_converged is not False
            and self._permission() and not self.paused and self.grid_connected()
        )

    def can_stop(self):
        return self.wants_import() and self.grid_connected()

    def _uses_native_pv_control(self):
        return self.option("battery_system") == "sigenergy" and not self.option(ENTITIES, [])

    def useful_pv_limit_w(self, *, use_live_acceptance=False):
        """Size PV beyond grid-only input without authorizing a battery write."""
        from .solar_production import potential_pv_limits
        from .native_ac_input import native_ac_input_limit

        if not self._uses_native_pv_control():
            return None
        optimizer = self.data.get("optimization_coordinator")
        if not optimizer or not getattr(optimizer, "_enabled", False):
            return 0
        action = optimizer._get_current_action()
        if not action or action.action != "charge":
            return None
        force = optimizer._get_active_force_state()
        now = datetime.now(timezone.utc)
        end = _datetime(force.get("expires_at"))
        start = _datetime(getattr(action, "timestamp", None))
        planned_w = finite_number(action.power_w)
        accepted_w = finite_number(force.get("power_w"))
        exact_dispatch = (force.get('active') and force.get('type') == 'charge'
                          and force.get('source') == force.get('scope') == 'optimizer'
                          and start and end and start <= now < end and accepted_w and planned_w
                          and force.get('charge_command_plan') == (start, planned_w))
        if not exact_dispatch and not use_live_acceptance:
            return None
        if not exact_dispatch and force.get('active') and (
                force.get('type') != 'charge' or force.get('source') != 'optimizer'
                or force.get('scope') != 'optimizer'):
            return None  # Never adopt another owner's inverter command.
        config = optimizer._config
        max_charge = finite_number(config.max_charge_w)
        grid_limit = finite_number(config.max_grid_import_w)
        data = optimizer._get_energy_data() or {}
        sampled_at = _datetime(data.get("site_measured_at") or data.get("last_update"))
        load_kw = finite_number(data.get("site_load_power"))
        battery_kw = finite_number(data.get("battery_power"))
        soc = finite_number(data.get("battery_level"))
        ac_input = native_ac_input_limit(self.hass, self.entry)
        if (max_charge is None or max_charge <= 0 or load_kw is None or load_kw < 0
                or (ac_input is None and (grid_limit is None or grid_limit <= 0))
                or data.get('telemetry_ready') is False
                or not sampled_at or not timedelta(0) <= now - sampled_at <= timedelta(seconds=45)
                or battery_kw is None or battery_kw > .1):
            return None
        full_idle = soc is not None and 99.5 <= soc <= 100 and abs(battery_kw) <= .1
        spread_import = getattr(optimizer, '_should_spread_import_schedule', lambda: False)()
        if not exact_dispatch:
            # The writer independently verifies PV First under the inverter
            # lock. Metered uptake does not authorize a new ESS purchase.
            useful_charge = min(max_charge, max(0., -battery_kw * 1000))
        elif full_idle:
            useful_charge = 0.0
        elif spread_import:
            useful_charge = min(max_charge, planned_w, accepted_w)
        elif ac_input is not None and soc is not None and 0 <= soc < 99.5:
            # The accepted setpoint may only reflect what AC could deliver
            # before this PV limit opened (and can already leave room for EV).
            # Size the *production ceiling* with combined capability instead.
            useful_charge = max_charge
        else:
            useful_charge = min(max_charge, max(planned_w, accepted_w))
        return potential_pv_limits([load_kw], max_charge_w=useful_charge, max_grid_import_w=grid_limit,
                                   native_ac_input_limit_w=ac_input)[0]

    def identities(self):
        entities = self.option(ENTITIES, [])
        if entities:
            if not isinstance(entities, list):
                return []
            if any(not isinstance(entity, str) or entity.split(".")[0] not in ("switch", "number") for entity in entities):
                return []
            return [{"entity_id": entity} for entity in dict.fromkeys(entities)]
        identities = []
        sigenergy = self.data.get("sigenergy_coordinator")
        if self.option("battery_system") == "sigenergy" and sigenergy is not None:
            identities.append({"brand": "sigenergy", "host": sigenergy.host,
                               "port": sigenergy.port, "slave_id": sigenergy.slave_id,
                               "model": "sigenstor"})
        return identities

    def target(self, identity):
        if "entity_id" in identity:
            return EntityProductionTarget(self.hass, identity["entity_id"])
        if identity.get("brand") not in NATIVE_BRANDS:
            return None
        key = tuple(sorted(identity.items()))
        if key not in self.controllers:
            from .inverters import get_inverter_controller
            self.controllers[key] = get_inverter_controller(
                **identity, hass=self.hass, entry_id=self.entry.entry_id
            )
        controller = self.controllers[key]
        return NativeProductionTarget(controller, identity, require_pv_first=bool(
            self._uses_native_pv_control() and getattr(self.data.get('optimization_coordinator'), '_enabled', False)
        )) if controller else None

    @property
    def blocks_export_control(self):
        # Loading the journal precedes legacy callbacks even after a restart.
        return (
            self.paused or not self.manager.loaded or self.manager.owns_control
            or (self.manager.status == "external_control" and not self.manager.suspended and self.wants_import())
        )

    def _native_gap_authorized(self):
        end = self._confirmed_negative_end
        now = datetime.now(timezone.utc)
        return (end is not None and timedelta(0) <= now - end < timedelta(seconds=90)
                and self.price() is None and not self.paused and self.option(ENABLED, False)
                and self._permission() and not self.demand_protected() and self.grid_connected()
                and self._uses_native_pv_control() and self.useful_pv_limit_w(use_live_acceptance=True) is not None)

    def _arm_gap_deadline(self):
        if self._gap_timer is None and self._confirmed_negative_end is not None:
            deadline = self._confirmed_negative_end + timedelta(seconds=90)

            def expired():
                self._gap_timer = None
                if not self.terminal:
                    self.hass.async_create_task(self.tick())

            # In production use HA's task lifecycle. Unit/observer adapters
            # without async_create_task can still verify the normal tick path.
            if callable(getattr(self.hass, 'async_create_task', None)):
                delay = max(0., (deadline - datetime.now(timezone.utc)).total_seconds())
                self._gap_timer = asyncio.get_running_loop().call_later(delay, expired)

    def _cancel_gap_deadline(self):
        if self._gap_timer is not None:
            self._gap_timer.cancel()
            self._gap_timer = None

    async def tick(self):
        if self.paused or self._tick_running:
            return
        self._tick_running = True
        try:
            sensor = self.option(POWER_ENTITY)
            state = self.hass.states.get(sensor) if sensor else None
            power = finite_number(state.state) if state else None
            if power is not None:
                unit = state.attributes.get("unit_of_measurement")
                power = power * 1000 if unit == "kW" else power if unit == "W" else None
            self.manager.observe_power(power, state.last_updated if state else None)
            was_owned = self.manager.owns_control
            demand_protected = self.demand_protected()
            admitted = self.can_stop()
            power_limit_w = self.useful_pv_limit_w() if admitted else None
            optimizer = self.data.get('optimization_coordinator')
            verify_mode = bool(admitted and self._uses_native_pv_control()
                               and getattr(optimizer, '_enabled', False) and power_limit_w is None)
            if verify_mode:
                power_limit_w = self.useful_pv_limit_w(use_live_acceptance=True)
            waiting_for_dispatch = (admitted and self._uses_native_pv_control() and power_limit_w is None)
            held = self._native_gap_authorized() and await self.manager.hold_existing_native_limit(
                self.identities(), self._native_gap_authorized)
            if held:
                self._arm_gap_deadline()
            else:
                self._cancel_gap_deadline()
                await self.manager.update(
                    self.price() if self.grid_connected() else None, self.identities(),
                    enabled=admitted and not waiting_for_dispatch,
                    power_limit_w=power_limit_w, verify_native_mode=verify_mode,
                    still_authorized=(lambda: self.useful_pv_limit_w(use_live_acceptance=verify_mode) is not None)
                        if self._uses_native_pv_control() and getattr(optimizer, '_enabled', False) else None,
                )
            if admitted and self.manager.owns_control and self.manager.device_confirmed:
                confirmed = self.price_quote(confirmed_only=True)
                if confirmed and confirmed[0] < 0:
                    self._confirmed_negative_end = confirmed[1]
            elif not held:
                self._confirmed_negative_end = None
            if waiting_for_dispatch and not self.manager.owns_control:
                self.manager.status = "waiting_battery_dispatch"
            if demand_protected and self.option(ENABLED, False) and not self.manager.owns_control:
                self.manager.status = "demand_window"
            if self.wants_import() and not self.grid_connected() and not self.manager.owns_control:
                self.manager.status = "grid_unavailable"
            if was_owned and not self.manager.owns_control and not self.manager.suspended and self.after_restore and self._permission() and self.grid_connected() and self.price() is not None and self.price() >= 0:
                await self.after_restore()
            sensor = self.option(POWER_ENTITY)
            state = self.hass.states.get(sensor) if sensor else None
            power = finite_number(state.state) if state else None
            if power is not None:
                unit = state.attributes.get("unit_of_measurement")
                power = power * 1000 if unit == "kW" else power if unit == "W" else None
            self.manager.observe_power(power, state.last_updated if state else None)
        except Exception:
            self.manager.status = "control_error"
            self.manager.device_confirmed = False
            self.manager.physical_converged = None
            _LOGGER.exception("Negative import solar control failed; restore journal retained")
        finally:
            self._tick_running = False
        self.publish()

    def publish(self):
        before = self.data.get("solar_production_stop", {})
        self.data["solar_production_stop"] = self.manager.as_dict()
        self.data["solar_production_stop"]["enabled"] = bool(self.option(ENABLED, False))
        self.data["solar_production_stop"]["import_price_cents"] = self.price()
        self.data["solar_production_stop"]["grid_connected"] = self.grid_connected()
        self.data["solar_production_stop"]["controls_all_pv"] = bool(self.option(ALL_PV, False))

        current = self.data["solar_production_stop"]
        try:
            observer = self.data.get('decision_diagnostics')
            if observer is not None:
                observer.emit('optimizer', {'event': 'solar_production_state',
                    'production_state': current.get('state'), 'price_cents': current.get('import_price_cents'),
                    'enabled': current.get('enabled'), 'grid_connected': current.get('grid_connected'),
                    'device_limit_confirmed': current.get('device_limit_confirmed'),
                    'physical_converged': current.get('physical_converged'),
                    'restore_required': current.get('restore_required')})
        except Exception:
            pass
        keys = ("device_limit_confirmed", "physical_converged", "restore_required", "state", "grid_connected")
        if not self.paused and any(before.get(key) != current.get(key) for key in keys):
            coordinator = self.data.get("optimization_coordinator")
            replan = getattr(coordinator, "_schedule_settings_reoptimization", None)
            if callable(replan):
                replan()

    async def manual_handoff(self):
        async with self._lifecycle_lock:
            if self._terminal:
                return False
            if self.manager.loaded and not self.option(ENABLED, False) and not self.manager.owns_control:
                return True
            ok = await self.manager.release(suspend=True)
            self.publish()
            return ok and not self._terminal

    async def temporary_handoff(self):
        """Restore owned PV controls without permanently retiring this runtime."""
        if self._terminal:
            return False
        # Acquire a pause lease before waiting for serialized lifecycle work.
        # This closes the gap where one handoff could resume ticks while a
        # second caller was already queued for the lifecycle lock.
        if self._temporary_handoffs == 0:
            self._temporary_handoff_base_paused = self.paused
        self._temporary_handoffs += 1
        self.paused = True
        try:
            async with self._lifecycle_lock:
                if self._terminal:
                    return False
                return await self.manager.release()
        finally:
            self._temporary_handoffs -= 1
            if self._temporary_handoffs == 0:
                self.paused = self._temporary_handoff_base_paused or self._terminal
            else:
                self.paused = True
            self.publish()

    async def shutdown(self):
        self._terminal = True
        self.paused = True
        self._cancel_gap_deadline()
        async with self._lifecycle_lock:
            try:
                await self.manager.shutdown()
            finally:
                self.publish()
                for controller in self.controllers.values():
                    if controller:
                        await controller.disconnect()
        return not self.manager.owns_control
