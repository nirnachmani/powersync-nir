"""Local decision-log file rotation primitives.

Call only in a worker thread. This module does not attach to HA or controls.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import asyncio
import hashlib
import json
import logging
import math
import os
import queue
import threading
from concurrent.futures import Future
import time
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

_LOGGER = logging.getLogger(__name__)
_NAME = re.compile(r"^(ev|optimizer)-(\d{4}-\d{2}-\d{2})\.jsonl$")
_NAS_MOUNT = Path('/share/NAS_Backup')

# Deliberately separate from free-form HA messages. Only these fixed tokens
# and explicitly typed operands can leave the process in a decision check.
_CHECK_CONTRACT = {
    'historical_ev_input': ('optimizer', {'forecast_inputs_changed'},
                            {'previous_soc', 'current_soc', 'generation'},
                            {'had_live_allocation', 'retained_live_allocation'}, {'event_at'}),
    'smart_slot': ('ev', {'selection_unresolved', 'profile_mismatch', 'optimizer_unavailable',
        'no_current_action', 'allocation_generation_mismatch', 'future_slot', 'inputs_stale',
        'forecast_only', 'vehicle_allocation_missing', 'slot_index_missing', 'invalid_power', 'lookup_error'},
        {'age_seconds'}, set(), {'inputs_at', 'slot_start', 'schedule_at', 'allocation_at'}),
    'smart_handover': ('ev', {'optimizer_unavailable', 'projection_missing', 'execution_projection_changed',
        'schedule_generation_mismatch', 'projection_replaced', 'slot_source_missing',
        'slot_source_changed', 'selector_episode_changed', 'allocation_unavailable', 'invalid_current_conversion',
        'no_executable_current', 'free_grid_authority_lost'}, {'planned_kw', 'granted_amps', 'min_amps', 'max_amps'},
        set(), {'slot_start', 'inputs_at', 'selector_at', 'expected_selector_at'}),
    'opportunity_grant': ('ev', {'smart_has_priority', 'adoption_missing', 'request_replaced', 'request_stale',
        'not_first_slot', 'economic_policy_changed', 'price_or_settings_changed', 'selector_episode_changed',
        'request_generation_changed', 'mode_not_selected', 'schedule_generation_mismatch', 'switch_only_rate',
        'no_executable_slot', 'adopted_zero'}, {'granted_amps'}, set(),
        {'decision_at', 'slot_start', 'selector_at', 'expected_selector_at'}),
    'price_rate_hold': ('ev', {'missing_price_or_smart_priority', 'selector_changed', 'adopted_refusal',
        'running_session_unverified', 'prior_grant_missing', 'settings_or_sources_changed',
        'request_price_not_current', 'hold_expired_or_rate_exceeded', 'live_policy_or_power_rejected', 'retained'},
        {'price_cents', 'current_amps'}, set(), set()),
    'solar_price_handover': ('ev', {'electrical_parameters_differ', 'awaiting_readback', 'transferred'},
        {'outgoing_voltage', 'incoming_voltage', 'outgoing_phases', 'incoming_phases', 'current_amps'}, set(), set()),
    'positive_ev_write': ('ev', {'price_preserve_not_ready', 'solar_trial_not_authorized', 'boost_not_authorized',
        'policy_input_missing', 'callback_superseded', 'lease_changed', 'runtime_changed', 'solar_yield_hold',
        'physical_start_pending', 'generic_start_pending', 'stop_pending', 'selector_or_binding_rejected',
        'free_grid_authority_lost', 'smart_handover_rejected', 'opportunity_not_adopted', 'arbitration_changed',
        'price_class_changed', 'opportunity_replaced', 'opportunity_rate_exceeded', 'free_grid_grant_missing',
        'economic_write_blocked', 'solar_target_reached', 'vehicle_soc_unknown', 'smart_start_rate_exceeded'},
        {'requested_amps'}, set(), set()),
    'evac_write': ('ev', {'connection_failed', 'authority_revoked', 'submitted', 'device_rejected',
        'acknowledged', 'transport_exception'}, set(), set(), set()),
    'smart_solar_step': ('ev', {'attempted', 'verified', 'rollback', 'telemetry_timeout'},
        {'baseline_amps', 'requested_amps', 'pv_kw', 'ev_kw'}, set(), {'sample_at'}),
    'solar_retry': ('ev', {'first_no_forecast', 'first_rising', 'first_near_minimum', 'first_forecast_short',
        'idle_sample_invalid', 'idle_site_ineligible', 'house_not_solar_supplied', 'waiting_post_stop_sample',
        'rolling_budget', 'after_stop_cooldown', 'forecast_rising', 'visible_improvement', 'load_drop',
        'inconclusive_followup', 'forecast_recheck', 'awaiting_change', 'awaiting_forecast_or_live_change',
        'result_supported', 'result_below_minimum', 'result_inconclusive'},
        {'recent_starts', 'home_w', 'minimum_w', 'protected_w', 'solar_w', 'visible_w', 'visible_gain_w',
         'forecast_first_w', 'forecast_second_w', 'forecast_change_w', 'forecast_best_net_w', 'last_home_w',
         'last_net_w', 'shortfall_w', 'load_drop_w', 'stop_age_seconds', 'grid_w', 'battery_w'},
        {'allowed', 'load_sustained', 'visible_sustained'}, {'sample_at', 'confirmed_closed_at'}),
    'solar_trial': ('ev', {'trial_not_current', 'admission_policy_revoked', 'ownership_or_selection_changed',
        'production_blocked', 'source_policy_blocked', 'zero_export_or_telemetry_lost', 'battery_floor_or_soc_invalid',
        'plant_sample_stale', 'stop_or_manual_hold', 'smart_grant_lost', 'smart_has_priority', 'solar_discovery_not_authorized',
        'rollover_pending', 'settling_or_missing_draw', 'paired_sample_unusable', 'site_power_invalid',
        'battery_reserve_shortfall', 'below_charger_minimum', 'reduction_not_confirmed', 'settlement_not_authorized',
        'site_balance_unsupported', 'ordinary_grant_below_minimum', 'command_not_armed', 'start_not_confirmed'},
        {'ev_power_kw', 'solar_power_kw', 'home_load_kw', 'battery_power_kw', 'grid_power_kw', 'protected_battery_kw',
         'sustainable_kw', 'safe_amps', 'min_amps', 'granted_amps', 'paired_ev_w', 'battery_soc', 'battery_floor_soc'},
        set(), {'sample_at', 'command_at'}),
    'optimizer_dispatch': ('optimizer', {'late_poll_deferred', 'late_poll_allowed', 'slot_missing_or_future',
        'insufficient_slot_time', 'action_superseded', 'settled_price_missing', 'planned_price_missing',
        'settled_price_worse', 'export_threshold', 'static_tariff', 'demand_protection'},
        {'remaining_seconds', 'actual_price_cents', 'planned_price_cents'}, set(), {'slot_start', 'slot_end'}),
}


def _decision_check_schema(stream, event):
    name = event.get('check')
    schema = _CHECK_CONTRACT.get(name) if type(name) is str else None
    reason = event.get('reason')
    if schema is None or stream != schema[0] or type(reason) is not str or reason not in schema[1]:
        return None
    return schema


def emit_decision_check(hass, entry_id, stream, check, reason, **evidence):
    """Best-effort, nonblocking observer; never decide or repeat a control check."""
    try:
        observer = hass.data.get('power_sync', {}).get(entry_id, {}).get('decision_diagnostics')
        if observer is not None:
            observer.emit(stream, {'event': 'decision_check', 'check': check, 'reason': reason, **evidence})
    except Exception:
        pass

# One daemon per integration module: a hung NFS operation cannot occupy HA's
# shared executor or create an unbounded thread per retry/reload.
_disk_jobs = queue.Queue(maxsize=1)
_disk_start_lock = threading.Lock()
_disk_thread = None
_DISK_TIMEOUT_SECONDS = 5.0


class _DiskQueueBusy(OSError):
    """The disk worker did not accept this operation."""


class _AppendUnconfirmed(OSError):
    """The write or close errored after bytes could have reached storage."""


def _disk_worker():
    while True:
        future, func, args = _disk_jobs.get()
        try:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(func(*args))
                except BaseException as exc:
                    future.set_exception(exc)
        finally:
            _disk_jobs.task_done()


async def _disk_call(func, *args, acknowledge=False):
    global _disk_thread
    with _disk_start_lock:
        if _disk_thread is None or not _disk_thread.is_alive():
            _disk_thread = threading.Thread(target=_disk_worker, name='powersync-diagnostics-disk', daemon=True)
            _disk_thread.start()
    future = Future()
    try:
        _disk_jobs.put_nowait((future, func, args))
    except queue.Full as exc:
        raise _DiskQueueBusy from exc
    result = asyncio.wrap_future(future)
    if acknowledge:
        # An append already running in the kernel can finish after a timeout.
        # Await its actual result once: neither count it as lost nor write again.
        # Only this observer awaits; producers and unload remain bounded.
        return await result
    return await asyncio.wait_for(result, timeout=_DISK_TIMEOUT_SECONDS)


class DecisionFileWriter:
    """Append JSON Lines and remove only expired files owned by the logger."""

    def __init__(self, directory: Path, *, required_mount: Path | None = None):
        self.directory = Path(directory)
        self.required_mount = required_mount

    def _check_mount(self) -> None:
        if self.required_mount is not None and not os.path.ismount(self.required_mount):
            raise OSError('decision diagnostics NAS share is not mounted')

    def append(self, stream: str, day: date, event: dict) -> None:
        if stream not in {"ev", "optimizer"}:
            raise ValueError("unknown decision stream")
        self._check_mount()
        data = json.dumps(event, separators=(",", ":"), allow_nan=False)
        self.directory.mkdir(parents=True, exist_ok=True)
        output = (self.directory / f"{stream}-{day.isoformat()}.jsonl").open("a", encoding="utf-8")
        try:
            with output as handle:
                handle.write(data + "\n")
        except OSError as exc:
            raise _AppendUnconfirmed from exc

    def prune(self, today: date) -> None:
        self._check_mount()
        if not self.directory.exists():
            return
        cutoff = today - timedelta(days=7)
        for path in self.directory.iterdir():
            match = _NAME.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            try:
                file_date = date.fromisoformat(match.group(2))
            except ValueError:
                continue
            if file_date < cutoff:
                path.unlink()


def start_entry_diagnostics(hass, entry_id, version, *, enabled=True):
    """Start the entry-local writer using Home Assistant's configured timezone."""
    if not enabled:
        return None
    writer = AsyncDecisionWriter(_NAS_MOUNT / 'power_sync_diagnostics',
                                 tz=ZoneInfo(hass.config.time_zone), version=version,
                                 required_mount=_NAS_MOUNT)
    writer.entry_alias = hashlib.sha256(entry_id.encode()).hexdigest()[:12]
    writer.start()
    return writer


class AsyncDecisionWriter:
    """Bounded producer queue; all file work runs off the event loop."""

    def __init__(self, directory: Path, *, capacity: int = 1024, tz=None, clock=None, shutdown_timeout: float = 5.0, maintenance_interval: float = 3600, version=None, required_mount: Path | None = None):
        self.version = version
        self.entry_alias: str | None = None
        self.session_id = uuid4().hex
        self.files = DecisionFileWriter(directory, required_mount=required_mount)
        self.shutdown_timeout = shutdown_timeout
        self.maintenance_interval = maintenance_interval
        self.tz = tz
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=capacity)
        self.dropped = 0
        self.errors = 0
        self.unconfirmed = 0
        self._last_failure = None
        self.sequence = 0
        self._task = None
        self._closing = False
        self._last_warning = float('-inf')

    def _warn_health(self, *, force=False) -> None:
        now = time.monotonic()
        if force or now - self._last_warning >= 300:
            self._last_warning = now
            _LOGGER.warning(
                "PowerSync decision logging degraded; dropped=%d errors=%d unconfirmed=%d failure=%s",
                self.dropped, self.errors, self.unconfirmed, self._last_failure,
            )

    def _record_write_error(self, error, stage, *, stream=None, sequence=None, dropped=False):
        # Do not put paths, raw exception messages, event payloads or tracebacks in the logs.
        kind = next((label for cls, label in (
            (_DiskQueueBusy, 'queue_busy'), (_AppendUnconfirmed, 'io_unconfirmed'),
            (TimeoutError, 'timeout'), (OSError, 'io'),
            ((TypeError, ValueError), 'invalid_data'),
        ) if isinstance(error, cls)), 'unexpected')
        self._last_failure = {'stage': stage, 'kind': kind, 'stream': stream, 'sequence': sequence}
        self.errors += 1
        if dropped:
            if isinstance(error, _AppendUnconfirmed):
                self.unconfirmed += 1
            else:
                self.dropped += 1
        self._warn_health()

    def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("writer already started")
        self._task = asyncio.create_task(self._run())

    def emit(self, stream: str, event: dict) -> bool:
        if self._closing or self._task is None:
            self.dropped += 1
            return False
        timing = event.get('event') == 'optimizer_timing'
        plan_discard = event.get('event') == 'optimizer_plan_discarded'
        is_check = event.get('event') == 'decision_check'
        check_schema = _decision_check_schema(stream, event) if is_check else None
        if (is_check and check_schema is None) or ((plan_discard or timing) and stream != 'optimizer') or (not is_check and not plan_discard and not timing and (
            stream not in {'ev', 'optimizer'} or event.get('event') not in {'shared_opportunity_timing', 'solar_headroom', 'shared_opportunity_adoption', 'shared_opportunity_decision', 'shared_opportunity_execution', 'shared_stop_dispatched', 'shared_start_dispatched', 'shared_start_observation', 'smart_schedule_plan', 'pause', 'solve', 'first', 'lost', 'shared_pause_requested', 'battery_target_decision', 'solar_export_slot', 'solar_export_budget', 'solar_battery_floor', 'solar_rate_decision', 'dynamic_stop_requested', 'dynamic_stop_result', 'stop_observation', 'price_level_decision', 'smart_schedule_decision', 'ownership_claimed', 'ownership_released', 'ev_command', 'ownership_blocked', 'shared_policy_decision', 'shared_observation', 'optimizer_action', 'optimizer_action_result', 'optimizer_dispatch_hold', 'command_handler_requested', 'command_handler_result', 'price_level_result', 'smart_schedule_policy', 'solar_production_state', 'sigenergy_curtailment_decision', 'sigenergy_curtailment_result', 'scheduled_policy', 'scheduled_price', 'solar_export_summary', 'smart_schedule_window', 'ownership_stop_blocked'}
        )):
            self.dropped += 1
            self._warn_health()
            return False
        # Minimal prototype allowlist: production event schemas must expand this
        # explicitly before any control path connects to the writer.
        snapshot = {'event': event['event']}
        if check_schema is not None:
            snapshot.update(check=event['check'], reason=event['reason'])
            for key in check_schema[3]:
                if type(event.get(key)) is bool:
                    snapshot[key] = event[key]
            if event.get('check') == 'evac_write' and event.get('write_kind') in (
                'current_limit', 'start', 'stop', 'other',
            ):
                snapshot['write_kind'] = event['write_kind']
        triggers = ('poll', 'price_update', 'ev_preservation', 'sigenergy_curtailment_release')
        if event['event'] in ('optimizer_action', 'optimizer_action_result') or event.get('check') == 'optimizer_dispatch':
            if event.get('execution_trigger') in triggers:
                snapshot['execution_trigger'] = event['execution_trigger']
        if event['event'] == 'shared_start_observation':
            # A start has no metered session total or measured source split.
            snapshot.update(delivered_kwh=None, actual_source='unknown')
        if event['event'] == 'shared_opportunity_adoption':
            economic_outcome = event.get('economic_outcome')
            if type(economic_outcome) is str and economic_outcome in ('solar', 'price', 'verified_zero', 'unverified'):
                snapshot['economic_outcome'] = economic_outcome
            for key in ('planned_ev_grid_kw', 'planned_ev_solar_kw', 'planned_ev_battery_kw'):
                if key not in event:
                    continue
                value = event[key]
                if value is None or type(value) in (int, float):
                    if type(value) is float and not math.isfinite(value):
                        snapshot[key] = None
                        snapshot.setdefault('invalid_numeric_fields', []).append(key)
                    else:
                        snapshot[key] = value
        if event['event'] == 'smart_schedule_plan':
            for key, fields in (
                ('forecast_candidates', ('hour', 'import_cents', 'export_cents', 'solar_kw', 'load_kw', 'surplus_kw')),
                ('candidate_decisions', ('hour', 'solar_eligible', 'grid_eligible', 'solar_reason', 'grid_reason',
                                         'solar_rank', 'grid_rank', 'solar_selected', 'grid_selected')),
                ('planned_windows', ('start', 'end', 'source', 'power_kw', 'energy_kwh', 'price_cents')),
            ):
                raw = event.get(key)
                if not isinstance(raw, list) or len(raw) > 1024:
                    continue
                clean = []
                for index, item in enumerate(raw):
                    if not isinstance(item, dict):
                        continue
                    row = {}
                    for field in fields:
                        value = item.get(field)
                        if field in ('hour', 'start', 'end'):
                            if isinstance(value, str) and len(value) <= 40:
                                try:
                                    datetime.fromisoformat(value)
                                    row[field] = value
                                except ValueError:
                                    pass
                        elif field == 'source':
                            if value == 'solar_surplus':
                                row[field] = value
                            elif isinstance(value, str) and value.startswith('grid_'):
                                row[field] = 'grid'
                        elif field in ('solar_eligible', 'grid_eligible', 'solar_selected', 'grid_selected'):
                            if type(value) is bool:
                                row[field] = value
                        elif field in ('solar_reason', 'grid_reason'):
                            if value in {'eligible', 'insufficient_solar', 'export_limit',
                                         'demand_window', 'price_cap', 'insufficient_power',
                                         'not_considered', 'invalid_time', 'outside_window',
                                         'solar_selected'}:
                                row[field] = value
                        elif value is None or type(value) in (int, float):
                            if type(value) is float and not math.isfinite(value):
                                row[field] = None
                                snapshot.setdefault('invalid_numeric_fields', []).append(f'{key}[{index}].{field}')
                            else:
                                row[field] = value
                    clean.append(row)
                snapshot[key] = clean
            if event.get('candidate_capture') in {'complete', 'partial', 'not_recorded'}:
                snapshot['candidate_capture'] = event['candidate_capture']
            if event.get('plan_state') in {'forecast_error', 'complete', 'target_met'}:
                snapshot['plan_state'] = event['plan_state']
            if event.get('price_forecast_source') in {'unknown', 'unavailable', 'amber_weighted', 'amber', 'epex_optimizer', 'site_tariff', 'sigenergy_tariff', 'generic_tou'}:
                snapshot['price_forecast_source'] = event['price_forecast_source']
            if event.get('priority') in {'solar_only', 'solar_preferred', 'cost_optimized', 'time_critical'}:
                snapshot['priority'] = event['priority']
            if type(event.get('can_meet_target')) is bool:
                snapshot['can_meet_target'] = event['can_meet_target']
        generation = event.get('opportunity_generation')
        if isinstance(generation, str) and re.fullmatch(r'[0-9a-f]{32}(?:-solar|-price)?', generation):
            snapshot['opportunity_generation'] = generation
        if timing:
            for key in ('request_ms', 'lock_ms', 'history_ms', 'history_reads', 'history_rows', 'history_superseded', 'boundary_wait_ms',
                        'history_read_ms', 'history_normalize_ms', 'history_errors', 'early_ev_retry',
                        'workers', 'checks_started', 'checks_completed', 'check_limits',
                        'worker_errors', 'chain_retries', 'proof_replays', 'reserve_prediction_pct',
                        'reserve_actual_pct', 'reserve_worker_ms'):
                if type(event.get(key)) is int and event[key] >= 0:
                    snapshot[key] = event[key]
            for key in ('published', 'feasible', 'degraded', 'boundary_joined'):
                if type(event.get(key)) is bool:
                    snapshot[key] = event[key]
            if event.get('reserve_outcome') in ('unused', 'wrong_floor', 'inputs_changed', 'unproven',
                                                'accepted', 'worker_error', 'interrupted', 'reference_retry'):
                snapshot['reserve_outcome'] = event['reserve_outcome']
            if event.get('independent') in ('verified', 'unproven'):
                snapshot['independent'] = event['independent']
        if event['event'] == 'shared_opportunity_timing':
            if event.get('phase') in {'decision_requested', 'replan_queued', 'first_slot_expired', 'adoption_checked'}:
                snapshot['phase'] = event['phase']
            for key in ('lock_wait_seconds', 'run_elapsed_seconds'):
                value = event.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                    snapshot[key] = value
            for key in ('coalesced', 'usable_grant'):
                if type(event.get(key)) is bool:
                    snapshot[key] = event[key]
        for key in ('solar_eligible', 'price_eligible', 'solar_full'):
            if type(event.get(key)) is bool:
                snapshot[key] = event[key]
        for key in ('trace_id', 'trigger_plan_trace_id', 'trigger_opportunity_generation', 'discovery_trace_id'):
            value = event.get(key)
            if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value):
                snapshot[key] = value
        numeric_fields = ('amps', 'requested_amps', 'grid_limit_kw', 'grid_power_kw',
                    'battery_target_kw', 'battery_effective_target_kw', 'battery_power_kw',
                    'battery_soc', 'solar_power_kw', 'home_load_kw', 'ev_power_kw',
                    'available_power_kw', 'planned_ev_kw', 'current_amps', 'min_amps', 'max_amps',
                    'current_soc', 'interval_hours', 'slot_index', 'grid_export_limit_w',
                    'solar_surplus_kw', 'export_price_per_kwh', 'remaining_headroom_kwh',
                    'deferred_kwh', 'eligible_replenishment_kwh', 'cheapest_replenishment_cost_per_kwh',
                    'deadline_target_kwh', 'deadline_capacity_remaining_kwh', 'energy_needed_kwh',
                    'max_charge_kw', 'capacity_kwh', 'efficiency', 'deadline_slot', 'max_grid_import_w',
                    'min_battery_soc', 'pause_battery_soc', 'allocated_surplus_kw', 'available_amps',
                    'ac_limit_w', 'ac_headroom_kw', 'ac_ceiling_amps',
                    'executable_amps', 'optimizer_ceiling_amps', 'stop_delay_minutes', 'sustained_minutes',
                    'power_kw', 'observation_age_seconds', 'ev_soc', 'price_cents', 'recovery_soc',
                    'recovery_price_cents', 'opportunity_price_cents', 'target_soc', 'solar_power_w',
                    'grid_power_w', 'load_power_w', 'power_w', 'battery_charge_w', 'battery_discharge_w',
                    'export_price_cents', 'max_price_cents', 'low_surplus_seconds', 'high_surplus_seconds',
                    'selected_slots', 'horizon_slots', 'enter_threshold_cents', 'exit_threshold_cents', 'window_price_cents')
        if check_schema is not None:
            numeric_fields = tuple(sorted(check_schema[2]))
        elif event['event'] == 'battery_target_decision':
            numeric_fields += ('raw_optimizer_ev_kw', 'smart_paid_grid_ceiling_kw', 'smart_paid_solar_ceiling_kw',
                               'smart_paid_battery_ceiling_kw', 'usable_solar_kw', 'usable_battery_kw',
                               'planned_source_budget_kw', 'paired_ev_kw', 'grid_headroom_kw',
                               'live_power_delta_kw', 'unconstrained_amps', 'planned_battery_charge_kw')
            for field, values in (
                ('limit_source', ('optimizer_allocation', 'live_battery_reserve', 'live_site_import',
                                  'live_source_budget', 'physical_or_policy_cap', 'unbound')),
                ('battery_reserve_source', ('none', 'acceptance', 'native_dispatch_limit',
                                            'raised_dispatch_target', 'optimizer_plan', 'session_default')),
            ):
                if event.get(field) in values:
                    snapshot[field] = event[field]
        for key in numeric_fields:
            if key not in event:
                continue
            value = event[key]
            if value is None or type(value) in (int, float):
                if type(value) is float and not math.isfinite(value):
                    snapshot[key] = None
                    snapshot.setdefault('invalid_numeric_fields', []).append(key)
                else:
                    snapshot[key] = value
        date_fields = ('window_start', 'window_end', 'target_time', 'stop_dispatched_at')
        if check_schema is not None:
            date_fields = tuple(sorted(check_schema[4]))
        elif event['event'] in ('battery_target_decision', 'solar_rate_decision'):
            date_fields += ('plant_sample_at', 'paired_site_sample_at')
        if plan_discard:
            date_fields += ('slot_start', 'decision_at')
            if event.get('reason') in (
                'amber_trade_price_changed_during_solve',
                'historical_ev_changed', 'smart_availability_changed', 'reserve_inputs_changed',
                'joint_forecast_settings_changed', 'selector_episode_changed', 'opportunity_replaced',
                'opportunity_selector_changed', 'opportunity_not_recent', 'opportunity_slot_expired',
                'opportunity_arbitration_changed', 'opportunity_paired_policy_changed',
                'opportunity_price_timing_changed', 'opportunity_price_changed',
                'opportunity_price_or_solar_settings_changed', 'opportunity_solar_deferral_invalid',
                'opportunity_solar_policy_or_settings_changed', 'price_continuation_waiting',
                'optimizer_lifecycle_changed', 'planning_run_superseded', 'solar_rollover_commit_rejected',
            ):
                snapshot['reason'] = event['reason']
        if event['event'] == 'shared_opportunity_timing':
            date_fields += ('slot_start', 'slot_end', 'decision_at')
        if event['event'] == 'optimizer_dispatch_hold':
            date_fields += ('slot_start', 'hardware_expires_at')
            if event.get('reason') == 'force_discharge_anti_cycling':
                snapshot['reason'] = event['reason']
            if event.get('effective_action') in ('export', 'discharge', 'battery_export'):
                snapshot['effective_action'] = event['effective_action']
        for key in date_fields:
            value = event.get(key)
            if value is None and key in event:
                snapshot[key] = None
            elif isinstance(value, str) and len(value) <= 40:
                try:
                    datetime.fromisoformat(value)
                except ValueError:
                    pass
                else:
                    snapshot[key] = value
        for key in ('start_time', 'end_time'):
            value = event.get(key)
            if isinstance(value, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
                snapshot[key] = value
        if event.get('export_owner') in {'normal', 'dc_zero', 'manual_force', 'optimizer'}:
            snapshot['export_owner'] = event['export_owner']
        if event.get('production_state') in {'normal', 'restore_pending', 'external_control', 'blocked',
                                               'stop_pending', 'unsupported', 'limit_confirmed',
                                               'grid_unavailable', 'control_error', 'waiting_battery_dispatch'}:
            snapshot['production_state'] = event['production_state']
        for key in ('device_limit_confirmed', 'physical_converged', 'restore_required', 'grid_connected', 'enabled'):
            if key in event and (event[key] is None or type(event[key]) is bool):
                snapshot[key] = event[key]
        if event.get('reported_action') in {'self_consumption', 'charge', 'discharge', 'idle', 'no_discharge', 'solar_export', 'grid_charge', 'battery_export', 'export'}:
            snapshot['reported_action'] = event['reported_action']
        if event.get('planned_action') in {'self_consumption', 'charge', 'discharge', 'idle', 'no_discharge', 'solar_export', 'grid_charge', 'battery_export', 'export'}:
            snapshot['planned_action'] = event['planned_action']
        if event.get('source') in {'grid', 'solar', 'solar_surplus', 'battery', 'scheduled',
                                    'price_level', 'price_level_recovery', 'price_level_opportunity', 'grid_free', 'grid_offpeak',
                                    'grid_peak', 'grid_negative', 'grid_opportunistic', 'grid_deadline_fallback', 'waiting',
                                    'sigenergy_curtailment_release'}:
            snapshot['source'] = event['source']
        if event.get('evidence') in {'fresh_power', 'stale_or_missing_power', 'fresh_evac_state', 'managed_charging_status',
                                     'stale_or_missing_evac', 'selector_unresolved', 'unknown'}:
            snapshot['evidence'] = event['evidence']
        if event.get('origin') in {'powersync', 'external', 'unknown', 'settling'}:
            snapshot['origin'] = event['origin']
        if event.get('owner') in {'powersync', 'external'}:
            snapshot['owner'] = event['owner']
        if event.get('profile') in {'shared_ev_profile_a', 'shared_ev_profile_b'}:
            snapshot['profile'] = event['profile']
        if event.get('command') in {'start', 'stop', 'set_amps', 'release', 'external_policy_override',
                                     'external_handoff', 'stop_observed', 'stop_smart_schedule',
                                     'stop_scheduled_external', 'stop_smart_schedule_external'}:
            snapshot['command'] = event['command']
        if event.get('requested_mode') in {'solar_surplus', 'smart_schedule', 'smart_schedule_solar_surplus', 'price_level_recovery', 'price_level_opportunity', 'scheduled', 'price_level', 'manual', 'external', 'dynamic'}:
            snapshot['requested_mode'] = event['requested_mode']
        if event.get('owner_mode') in {'solar_surplus', 'smart_schedule', 'smart_schedule_solar_surplus', 'price_level_recovery', 'price_level_opportunity', 'scheduled', 'price_level', 'manual', 'external', 'dynamic'}:
            snapshot['owner_mode'] = event['owner_mode']
        if event.get('event') == 'solar_headroom' and event.get('reason') in {
            'headroom_busy', 'headroom_cooldown', 'headroom_invalid_budget', 'headroom_sample_ineligible',
            'headroom_policy_ineligible', 'headroom_persist_failed', 'headroom_open_failed',
            'headroom_opened', 'headroom_commanded', 'headroom_accepted', 'headroom_expired',
            'headroom_waiting_for_solar_plan',
            'headroom_abort_unconfirmed', 'headroom_restore_unconfirmed', 'headroom_stop_verified', 'headroom_closed'}:
            snapshot['reason'] = event['reason']
            if event['reason'] == 'headroom_expired' and event.get('expiry_trigger') in ('timer', 'guard'):
                snapshot['expiry_trigger'] = event['expiry_trigger']
        if event.get('reason') in {'selected', 'grid_export_limit_blocked', 'dc_curtailment', 'insufficient_solar_surplus',
                                    'battery_headroom_exhausted', 'hard_charge_block',
                                    'non_positive_export_price', 'insufficient_cheaper_replenishment',
                                    'charge_by_time_target_protection', 'battery_below_pause_floor',
                                    'optimizer_zero', 'trial_ended', 'insufficient_surplus',
                                    'sustained_surplus_wait', 'surplus_available', 'surplus_stop_delay_elapsed',
                                    'solar_live_pending_plan', 'solar_live_rate_retained',
                                    'surplus_stop_delay_wait', 'cycle_unavailable',
                                    'selector_changed', 'telemetry_unknown', 'solar_disabled', 'profile_unconfigured',
                                    'profile_solar_disabled', 'backend_mismatch', 'unplugged', 'solar_only',
                                    'above_price_cap', 'demand_window', 'price_policy_blocked', 'optimizer_disabled', 'optimizer_unavailable',
                                    'executor_unavailable', 'restore_in_progress', 'evaluation', 'price_level_disabled', 'away',
                                    'home_battery_low', 'price_policy', 'price_unavailable', 'scheduled_disabled', 'outside_schedule',
                                    'profit_max_disabled', 'insufficient_horizon', 'capability_unsupported', 'battery_limits_unknown',
                                    'monitoring_mode', 'adapter_unavailable', 'capability_check_failed', 'cleanup_pending',
                                    'zero_export_site', 'export_limit_not_configured', 'upstream_integration_not_loaded', 'owner_conflict', 'owner_missing'}:
            snapshot['reason'] = event['reason']
        if event.get('outcome') in {'returned', 'returned_true', 'not_confirmed', 'exception'}:
            snapshot['outcome'] = event['outcome']
        if event.get('charger_type') in {'generic', 'sigenergy'}:
            snapshot['charger_type'] = event['charger_type']
        if 'charging' in event and (event['charging'] is None or type(event['charging']) is bool):
            snapshot['charging'] = event['charging']
        if event.get('reported_state') in {'exception', 'charging', 'disabled', 'unselected_shared_profile',
                                      'no_soc', 'away', 'unplugged', 'complete', 'no_plan', 'waiting',
                                      'stopped', 'soc_unavailable', 'forecast_ready', 'started', 'wants_charge', 'normal', 'curtailed'}:
            snapshot['reported_state'] = event['reported_state']
        for key in ('solar_trial_active', 'selected', 'allow_grid_charge', 'allow_parallel', 'power_available', 'stop_charging', 'runtime_pause', 'should_charge', 'is_charging', 'success', 'allowed', 'time_critical', 'export_uneconomic', 'ev_headroom', 'write_pending', 'price_fallback'):
            if type(event.get(key)) is bool:
                snapshot[key] = event[key]
        for key in ('future_capacity_kwh', 'future_solar_capacity_kwh', 'future_grid_capacity_kwh',
                    'future_cost_per_kwh', 'import_prices',
                    'export_prices', 'solar_forecast', 'load_forecast', 'grid_export_limits_w',
                    'replenishment_slots', 'replenishment_used_kwh'):
            if key not in event:
                continue
            value = event[key]
            if value is None:
                snapshot[key] = None
            elif isinstance(value, list) and len(value) <= 1024 and all(x is None or type(x) in (int, float) for x in value):
                snapshot[key] = []
                for index, item in enumerate(value):
                    if type(item) is float and not math.isfinite(item):
                        snapshot[key].append(None)
                        snapshot.setdefault('invalid_numeric_fields', []).append(f'{key}[{index}]')
                    else:
                        snapshot[key].append(item)
        for key in ('hard_charge_blocks', 'grid_charge_allowed'):
            value = event.get(key)
            if isinstance(value, list) and len(value) <= 1024 and all(type(x) is bool for x in value):
                snapshot[key] = list(value)
        now = self.clock()
        self.sequence += 1
        snapshot.update(schema_version=1, sequence=self.sequence, version=self.version,
                        session_id=self.session_id, entry_alias=self.entry_alias, stream=stream,
                        timestamp_utc=now.astimezone(timezone.utc).isoformat(),
                        timestamp_local=now.astimezone(self.tz).isoformat())
        try:
            self.queue.put_nowait((stream, now.astimezone(self.tz).date(), snapshot))
        except asyncio.QueueFull:
            self.dropped += 1
            self._warn_health()
            return False
        return True

    def new_solver_recorder(self, currency: str):
        from .regression.capture import CaptureRecorder
        return CaptureRecorder(None, currency=currency, max_cycles=1, local_diagnostics=True)

    def emit_solver_capture(self, recorder, *, trace_id=None) -> bool:
        """Queue a private, closed-contract recorder; serialization is off-loop."""
        from .regression.capture import CaptureRecorder
        if type(recorder) is not CaptureRecorder or self._closing or self._task is None:
            self.dropped += 1
            if type(recorder) is CaptureRecorder:
                recorder.close()
            self._warn_health()
            return False
        now = self.clock()
        self.sequence += 1
        event = {'event': 'solver_capture', 'schema_version': 1, 'version': self.version,
                 'session_id': self.session_id, 'entry_alias': self.entry_alias, 'stream': 'optimizer',
                 'sequence': self.sequence,
                 'timestamp_utc': now.astimezone(timezone.utc).isoformat(),
                 'timestamp_local': now.astimezone(self.tz).isoformat()}
        if isinstance(trace_id, str) and re.fullmatch(r'[0-9a-f]{32}', trace_id):
            event['trace_id'] = trace_id
        try:
            self.queue.put_nowait(('optimizer', now.astimezone(self.tz).date(), (event, recorder)))
        except asyncio.QueueFull:
            self.dropped += 1
            recorder.close()
            self._warn_health()
            return False
        return True

    async def _run(self) -> None:
        last_day = None
        reported_dropped = 0
        reported_errors = 0
        try:
            initial_day = self.clock().astimezone(self.tz).date()
            await _disk_call(self.files.prune, initial_day)
            last_day = initial_day
        except Exception as exc:
            self._record_write_error(exc, 'prune')
        while True:
            try:
                item = await asyncio.wait_for(self.queue.get(), self.maintenance_interval)
            except TimeoutError:
                try:
                    today = self.clock().astimezone(self.tz).date()
                    if today != last_day:
                        await _disk_call(self.files.prune, today)
                        last_day = today
                except Exception as exc:
                    self._record_write_error(exc, 'prune')
                continue
            stage, stream, sequence = 'prune', None, None
            try:
                if item is None:
                    return
                stream, day, event = item
                sequence = (event[0] if isinstance(event, tuple) else event)['sequence']
                if day != last_day:
                    try:
                        await _disk_call(self.files.prune, day)
                    except Exception as exc:
                        self._record_write_error(exc, 'prune')
                    last_day = day
                if isinstance(event, tuple):
                    stage = 'capture'
                    event, recorder = event
                    try:
                        event['capture'] = await asyncio.to_thread(recorder.export)
                        try:
                            if writer := getattr(self, 'archive_writer', None):
                                writer.offer('plan', event, getattr(recorder, 'archive_context', {}))
                        except Exception:
                            pass
                    finally:
                        recorder.close()
                stage = 'append'
                await _disk_call(self.files.append, stream, day, event, acknowledge=True)
                if self.dropped != reported_dropped or self.errors != reported_errors:
                    gap_now = self.clock()
                    gap = {'event': 'diagnostic_gap', 'schema_version': 1, 'version': self.version,
                           'session_id': self.session_id, 'entry_alias': self.entry_alias, 'stream': stream,
                           'timestamp_utc': gap_now.astimezone(timezone.utc).isoformat(),
                           'timestamp_local': gap_now.astimezone(self.tz).isoformat(),
                           'after_sequence': event['sequence'], 'dropped_total': self.dropped,
                           'errors_total': self.errors, 'unconfirmed_total': self.unconfirmed}
                    if self._last_failure is not None and self.errors != reported_errors:
                        gap['failure'] = self._last_failure
                    stage = 'gap_marker'
                    try:
                        await _disk_call(self.files.append, stream, day, gap, acknowledge=True)
                    except Exception as exc:
                        self._record_write_error(exc, stage, stream=stream)
                    else:
                        reported_dropped, reported_errors = self.dropped, self.errors
            except asyncio.CancelledError:
                if stage == 'append':
                    self.unconfirmed += 1
                    self._last_failure = {'stage': stage, 'kind': 'shutdown_unconfirmed',
                                          'stream': stream, 'sequence': sequence}
                elif stage != 'gap_marker':
                    self.dropped += 1
                raise
            except Exception as exc:
                self._record_write_error(exc, stage, stream=stream, sequence=sequence, dropped=True)
            finally:
                # If retention failed before a queued solver capture could be
                # exported, release it rather than retaining its large buffers.
                if item is not None and isinstance(item[2], tuple):
                    item[2][1].close()
                self.queue.task_done()

    async def close(self) -> None:
        self._closing = True
        if self._task is None:
            return
        try:
            async with asyncio.timeout(self.shutdown_timeout):
                await self.queue.put(None)
                await self._task
        except TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            while not self.queue.empty():
                item = self.queue.get_nowait()
                try:
                    if item is not None:
                        self.dropped += 1
                        if isinstance(item[2], tuple):
                            item[2][1].close()
                finally:
                    self.queue.task_done()
            if self.dropped or self.unconfirmed:
                self._warn_health(force=True)
