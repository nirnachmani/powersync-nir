"""Local decision log writer: filesystem and retention contracts."""
import importlib.util
import json
import asyncio
from zoneinfo import ZoneInfo
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/decision_diagnostics.py'


def load_writer():
    spec = importlib.util.spec_from_file_location('decision_diagnostics_test', MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ev_rate_budget_diagnostic_preserves_binding_cause_and_command_join(tmp_path):
    trace = 'a' * 32
    event = dict(event='battery_target_decision', trace_id=trace, limit_source='live_battery_reserve',
        battery_reserve_source='native_dispatch_limit', grid_headroom_kw=.291,
        live_power_delta_kw=-6.128, unconstrained_amps=5.36, planned_battery_charge_kw=16.0378,
        battery_target_kw=10., requested_amps=0)

    async def exercise():
        writer = load_writer().AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', dict(event, sensor_id='sensor.private'))
        assert writer.emit('ev', dict(event='command_handler_requested', trace_id=trace,
                                     command='set_amps', requested_amps=0))
        assert writer.emit('ev', dict(event='stop_observation', trace_id=trace, charging=False))
        assert writer.emit('ev', dict(event='battery_target_decision', limit_source='sensor.private',
                                     battery_reserve_source='private value'))
        assert writer.emit('ev', dict(event='decision_check', check='price_rate_hold',
                                     reason='retained', trace_id=trace, trigger_plan_trace_id='b'*32,
                                     price_cents=.37729, current_amps=32, private='not a field'))
        await writer.close()

    asyncio.run(exercise())
    decision, command, observed, censored, hold = map(json.loads, next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines())
    assert {name: decision[name] for name in event} == event
    assert decision['trace_id'] == command['trace_id'] == observed['trace_id']
    assert 'sensor_id' not in decision and 'limit_source' not in censored and 'battery_reserve_source' not in censored
    assert hold['trace_id'] == trace and hold['trigger_plan_trace_id'] == 'b'*32
    assert hold['reason'] == 'retained' and hold['price_cents'] == .37729 and hold['current_amps'] == 32
    assert 'private' not in hold


def test_optimizer_timing_closed_contract(tmp_path):
    event = dict(event='optimizer_timing', trace_id='a' * 32, published=True,
                 feasible=True, degraded=False, request_ms=123222, lock_ms=42,
                 history_ms=253, history_reads=1, history_rows=7000, history_read_ms=92,
                 history_normalize_ms=140, early_ev_retry=1, checks_started=3,
                 checks_completed=2, check_limits=1, worker_errors=1, chain_retries=1,
                 proof_replays=1, workers=3, independent='unproven', history_superseded=1,
                 boundary_wait_ms=1928, boundary_joined=True, reserve_prediction_pct=59,
                 reserve_actual_pct=65, reserve_worker_ms=9081, reserve_outcome='wrong_floor')

    async def exercise():
        writer = load_writer().AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('optimizer', dict(event, raw='private', history_errors=-2))
        await writer.close()

    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text())
    assert {k: record[k] for k in event} == event
    assert 'raw' not in record and 'history_errors' not in record


def test_dispatch_hold_reaches_disk_with_plan_effective_mode_and_expiry(tmp_path):
    module = load_writer()
    event = {
        'event': 'optimizer_dispatch_hold', 'reason': 'force_discharge_anti_cycling',
        'trace_id': 'a' * 32, 'planned_action': 'self_consumption', 'effective_action': 'export',
        'slot_start': '2026-12-04T19:10:00+10:30', 'hardware_expires_at': '2026-12-04T19:15:00+10:30',
        'grid_export_limit_w': 5626.2,
    }

    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('optimizer', event)
        await writer.close()

    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text())
    assert {k: record[k] for k in event} == event


@pytest.mark.parametrize('reason', ['opportunity_slot_expired', 'amber_trade_price_changed_during_solve'])
def test_discard_reaches_disk_with_reason_and_both_clocks(tmp_path, reason):
    event = {
        'event': 'optimizer_plan_discarded', 'reason': reason,
        'trace_id': 'b' * 32, 'slot_start': '2026-12-08T08:00:00+10:30',
        'decision_at': '2026-12-08T08:03:52+10:30',
    }

    async def exercise():
        writer = load_writer().AsyncDecisionWriter(tmp_path)
        writer.start()
        try:
            assert writer.emit('optimizer', {**event, 'private_entity': 'do-not-log'})
        finally:
            await writer.close()

    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text())
    assert {key: record[key] for key in event} == event
    assert 'private_entity' not in record


@pytest.mark.parametrize('expiry_trigger', ('guard', 'timer'))
def test_headroom_lifecycle_reaches_real_writer(tmp_path, expiry_trigger):
    from test_solar_ev_headroom import Site
    module = load_writer()
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        site = Site()
        site.runtime.diagnose = lambda event: writer.emit('ev', event)
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate)
        site.abort_ok = False
        if expiry_trigger == 'timer':
            await site.runtime.expire(site.runtime.lease, deadline=site.runtime.lease['deadline'])
        else:
            await site.runtime.expire()
        await writer.close()
    asyncio.run(exercise())
    rows = [json.loads(x) for x in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    reasons = [x.get('reason') for x in rows]
    assert 'headroom_opened' in reasons
    assert 'headroom_commanded' in reasons
    assert 'headroom_expired' in reasons
    assert rows[reasons.index('headroom_expired')]['expiry_trigger'] == expiry_trigger
    assert 'headroom_abort_unconfirmed' in reasons
    trace_ids = {r['trace_id'] for r in rows if r.get('reason', '').startswith('headroom_')}
    assert len(trace_ids) == 1


def test_retry_admission_and_measured_shortfall_share_the_persisted_discovery_id(tmp_path):
    from test_solar_ev_headroom import Site

    async def exercise():
        writer = load_writer().AsyncDecisionWriter(tmp_path)
        writer.start()
        site = Site()
        site.runtime.diagnose = lambda event: writer.emit('ev', event)
        evidence = dict(sample_at=site.utcnow(), home_w=1200, reserve_w=0, buffer_w=300,
                        minimum_w=1380, forecast=(2000, 2300))
        assert await site.runtime.request(site.candidate, site.status(), load_only=True, retry_inputs=evidence)
        assert await site.runtime.command_started(site.candidate)
        site.runtime.lease['load_retry_shortfall'] = (1200, 331)
        site.seconds = 60
        await site.runtime.expire()
        await writer.close()

    asyncio.run(exercise())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    checks = [r for r in rows if r.get('check') == 'solar_retry']
    start, result = checks
    assert start['reason'] == 'first_rising' and start['allowed']
    assert start['forecast_change_w'] == 300 and start['recent_starts'] == 1
    assert result['reason'] == 'result_below_minimum' and result['last_net_w'] == 331
    assert start['discovery_trace_id'] == result['discovery_trace_id']
    assert any(r.get('trace_id') == start['discovery_trace_id'] and r.get('reason') == 'headroom_closed' for r in rows)


def test_entry_diagnostics_use_nas_directory(tmp_path):
    from types import SimpleNamespace
    module = load_writer()
    async def exercise():
        hass = SimpleNamespace(config=SimpleNamespace(time_zone='Australia/Adelaide', path=lambda name: str(tmp_path / name)))
        writer = module.start_entry_diagnostics(hass, 'entry', '1')
        assert writer.files.directory == Path('/share/NAS_Backup/power_sync_diagnostics')
        await writer.close()
    asyncio.run(exercise())


def test_missing_nas_mount_does_not_create_local_directory(tmp_path):
    module = load_writer()
    mount = tmp_path / 'not_mounted'
    mount.mkdir()
    files = module.DecisionFileWriter(mount / 'power_sync_diagnostics', required_mount=mount)
    try:
        files.append('ev', date(2026, 11, 14), {'event': 'pause'})
        assert False, 'expected missing mount to fail'
    except OSError:
        pass
    assert not files.directory.exists()


def test_stalled_network_io_does_not_block_default_executor_or_shutdown(tmp_path):
    import threading
    module = load_writer()
    entered, release = threading.Event(), threading.Event()
    threads = []
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path, shutdown_timeout=0.05)
        def stuck(*args):
            threads.append(threading.current_thread())
            entered.set()
            release.wait(3)
        writer.files.prune = stuck
        writer.start()
        try:
            for _ in range(100):
                if entered.is_set():
                    break
                await asyncio.sleep(.001)
            assert entered.is_set()
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 'available'), .3) == 'available'
            await asyncio.wait_for(writer.close(), .3)
            assert writer.dropped == writer.unconfirmed == 0  # no record, only retention work
            assert threads[0].daemon and threads[0].name.startswith('powersync-diagnostics')
        finally:
            release.set()
    asyncio.run(exercise())


def test_nas_unavailable_then_recovers_without_affecting_producers(tmp_path, monkeypatch):
    module = load_writer()
    available = [False]
    monkeypatch.setattr(module.os.path, 'ismount', lambda path: available[0])
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path / 'logs', required_mount=tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'first'})
        await writer.queue.join()
        assert writer.dropped >= 1 and writer.errors >= 1
        available[0] = True
        assert writer.emit('ev', {'event': 'pause', 'amps': 6})
        await writer.close()
    asyncio.run(exercise())
    rows = [json.loads(line) for line in next((tmp_path / 'logs').glob('ev-*.jsonl')).read_text().splitlines()]
    assert [row['event'] for row in rows] == ['pause', 'diagnostic_gap']


def test_streams_are_separate_and_retention_does_not_remove_other_files(tmp_path):
    module = load_writer()
    writer = module.DecisionFileWriter(tmp_path)
    unrelated = tmp_path / 'other-2026-01-01.jsonl'
    unrelated.write_text('keep')
    old = tmp_path / 'ev-2026-11-06.jsonl'
    old.write_text('expired')
    kept = tmp_path / 'optimizer-2026-11-07.jsonl'
    kept.write_text('retained')
    writer.append('ev', date(2026, 11, 14), {'event': 'pause', 'amps': 0})
    writer.append('optimizer', date(2026, 11, 14), {'event': 'solve'})
    writer.prune(date(2026, 11, 14))
    assert not old.exists()
    assert kept.read_text() == 'retained'
    assert unrelated.read_text() == 'keep'
    assert json.loads((tmp_path / 'ev-2026-11-14.jsonl').read_text()) == {'event': 'pause', 'amps': 0}
    assert json.loads((tmp_path / 'optimizer-2026-11-14.jsonl').read_text()) == {'event': 'solve'}


def test_async_buffer_flushes_independent_streams(tmp_path):
    module = load_writer()

    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path, capacity=16)
        logger.start()
        assert logger.emit('ev', {'event': 'pause', 'amps': 0})
        assert logger.emit('optimizer', {'event': 'solve'})
        await logger.close()
        assert logger.dropped == 0
        assert logger.errors == 0

    asyncio.run(exercise())
    assert len(list(tmp_path.glob('ev-*.jsonl'))) == 1
    assert len(list(tmp_path.glob('optimizer-*.jsonl'))) == 1


def test_overflow_and_disk_error_are_visible_and_do_not_raise(tmp_path):
    module = load_writer()

    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path, capacity=1)
        logger.start()
        assert logger.emit('ev', {'event': 'first'})
        assert not logger.emit('ev', {'event': 'lost'})
        assert logger.dropped == 1
        def fail(*args):
            raise OSError('disk full')
        logger.files.append = fail
        await logger.close()
        assert logger.errors == 1
    asyncio.run(exercise())


def test_emit_snapshots_only_allowed_fields_and_rejects_sensitive_content(tmp_path):
    module = load_writer()

    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path, capacity=4)
        logger.start()
        payload = {'event': 'pause', 'amps': 6, 'api_key': 'do-not-write'}
        assert logger.emit('ev', payload)
        payload['amps'] = 32
        await logger.close()
    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert record['amps'] == 6
    assert 'api_key' not in record


def test_rotation_uses_ha_timezone_not_host_timezone(tmp_path):
    module = load_writer()

    async def exercise():
        when = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        logger = module.AsyncDecisionWriter(tmp_path, tz=ZoneInfo('Australia/Adelaide'), clock=lambda: when)
        logger.start()
        assert logger.emit('ev', {'event': 'pause', 'amps': 6})
        await logger.close()
    asyncio.run(exercise())
    assert (tmp_path / 'ev-2026-11-15.jsonl').exists()


def test_shared_pause_event_survives_writer(tmp_path):
    module = load_writer()
    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path)
        logger.start()
        assert logger.emit('ev', {'event': 'shared_pause_requested', 'requested_amps': 0, 'owner_mode': 'solar_surplus'})
        await logger.close()
    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert record['requested_amps'] == 0
    assert record['owner_mode'] == 'solar_surplus'


def test_accepted_events_include_utc_timestamp_and_order(tmp_path):
    module = load_writer()
    async def exercise():
        when = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        logger = module.AsyncDecisionWriter(tmp_path, clock=lambda: when)
        logger.start()
        assert logger.emit('ev', {'event': 'pause', 'amps': 6})
        assert logger.emit('ev', {'event': 'pause', 'amps': 0})
        await logger.close()
    asyncio.run(exercise())
    records = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    assert [record['sequence'] for record in records] == [1, 2]
    assert records[0]['timestamp_utc'] == '2026-11-14T14:00:00+00:00'
    assert records[0]['schema_version'] == 1


def test_numeric_fields_cannot_hide_secrets(tmp_path):
    module = load_writer()
    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path)
        logger.start()
        assert logger.emit('ev', {'event': 'shared_pause_requested', 'requested_amps': 'secret'})
        await logger.close()
    asyncio.run(exercise())
    text = next(tmp_path.glob('ev-*.jsonl')).read_text()
    assert 'secret' not in text


def test_battery_target_fields_survive_writer(tmp_path):
    module = load_writer()
    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path)
        logger.start()
        assert logger.emit('ev', {'event': 'battery_target_decision', 'grid_limit_kw': 12.5,
                                  'battery_target_kw': 10.0, 'planned_ev_kw': None,
                                  'requested_amps': 0, 'owner_mode': 'smart_schedule'})
        await logger.close()
    asyncio.run(exercise())
    record = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert record['grid_limit_kw'] == 12.5 and record['battery_target_kw'] == 10.0
    assert 'planned_ev_kw' in record and record['planned_ev_kw'] is None


def test_close_is_bounded_when_io_is_stuck(tmp_path):
    module = load_writer()
    import threading
    entered, release = threading.Event(), threading.Event()
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path, shutdown_timeout=0.05)
        original = writer.files.append
        def stalled(*args):
            entered.set()
            release.wait(2)
            original(*args)
        writer.files.append = stalled
        writer.start()
        assert writer.emit('ev', {'event': 'pause', 'amps': 0})
        assert await asyncio.to_thread(entered.wait, 1)
        assert writer.emit('ev', {'event': 'pause', 'amps': 7})
        await asyncio.wait_for(writer.close(), 0.5)
        assert writer.dropped == 1  # queued record, not the shutdown sentinel
        assert writer.unconfirmed == 1  # the disk may yet finish the in-flight record
        assert writer.queue.empty()
        release.set()
    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_preliminary_optimizer_budget_and_slots_survive_writer(tmp_path):
    module = load_writer()
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('optimizer', {'event': 'solar_export_budget', 'current_soc': .13,
            'trace_id': 'a' * 32,
            'future_capacity_kwh': [0.1, 2.0], 'future_solar_capacity_kwh': [0.1, 0],
            'future_grid_capacity_kwh': [0, 2.0], 'future_cost_per_kwh': [None, 0.0], 'interval_hours': 1/12,
            'import_prices': [0.1, 0.2], 'grid_charge_allowed': [False, True],
            'grid_export_limits_w': None, 'allow_grid_charge': True})
        assert writer.emit('optimizer', {'event': 'solar_export_slot', 'slot_index': 0,
            'reason': 'selected', 'selected': True, 'eligible_replenishment_kwh': 2.0,
            'replenishment_slots': [1], 'replenishment_used_kwh': [0.2]})
        await writer.close()
    asyncio.run(exercise())
    rows = [json.loads(line) for line in next(tmp_path.glob('optimizer-*.jsonl')).read_text().splitlines()]
    assert rows[0]['trace_id'] == 'a' * 32
    assert rows[0]['future_capacity_kwh'] == [0.1, 2.0]
    assert rows[0]['future_solar_capacity_kwh'] == [0.1, 0]
    assert rows[0]['future_grid_capacity_kwh'] == [0, 2.0]
    assert rows[0]['import_prices'] == [0.1, 0.2]
    assert rows[0]['grid_charge_allowed'] == [False, True]
    assert rows[0]['grid_export_limits_w'] is None and rows[0]['allow_grid_charge'] is True
    assert rows[1]['reason'] == 'selected' and rows[1]['eligible_replenishment_kwh'] == 2.0
    assert rows[1]['replenishment_slots'] == [1]
    assert rows[1]['replenishment_used_kwh'] == [0.2]


def test_start_prunes_expired_files_without_events(tmp_path):
    module = load_writer()
    from datetime import datetime, timezone
    stale = tmp_path / 'ev-2026-11-01.jsonl'
    stale.write_text('old\n')
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path, clock=lambda: datetime(2026, 11, 14, tzinfo=timezone.utc), tz=timezone.utc)
        writer.start()
        await writer.close()
    asyncio.run(exercise())
    assert not stale.exists()


def test_failed_write_increments_dropped_counter(tmp_path):
    module = load_writer()
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        def fail(*args):
            raise OSError('disk full')
        writer.files.append = fail
        writer.start()
        assert writer.emit('ev', {'event': 'pause', 'amps': 0})
        await writer.close()
        assert writer.errors == 1
        assert writer.dropped == 1
    asyncio.run(exercise())


def test_idle_writer_prunes_after_day_changes(tmp_path):
    module = load_writer()
    from datetime import datetime, timezone
    now = [datetime(2026, 11, 9, tzinfo=timezone.utc)]
    stale = tmp_path / 'ev-2026-11-03.jsonl'
    stale.write_text('old\n')
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path, clock=lambda: now[0], tz=timezone.utc, maintenance_interval=0.01)
        writer.start()
        await asyncio.sleep(.03)
        assert stale.exists()
        now[0] = datetime(2026, 11, 14, tzinfo=timezone.utc)
        await asyncio.sleep(.05)
        await writer.close()
    asyncio.run(exercise())
    assert not stale.exists()


def test_stop_observation_persists_unknown_and_fresh_values(tmp_path):
    module = load_writer()
    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'stop_observation', 'trace_id': 'c' * 32,
                                  'charging': None, 'power_kw': None, 'charger_type': 'generic',
                                  'observation_age_seconds': None})
        assert writer.emit('ev', {'event': 'stop_observation', 'trace_id': 'c' * 32,
                                  'charging': False, 'power_kw': 0.0, 'charger_type': 'generic',
                                  'observation_age_seconds': .5})
        await writer.close()
    asyncio.run(exercise())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    assert rows[0]['charging'] is None and rows[0]['power_kw'] is None
    assert rows[1]['charging'] is False and rows[1]['power_kw'] == 0
    assert rows[1]['charger_type'] == 'generic' and rows[1]['trace_id'] == 'c' * 32


def test_price_decision_persists_missing_soc(tmp_path):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'price_level_decision', 'ev_soc': None, 'price_cents': 25,
                                  'recovery_soc': 40, 'recovery_price_cents': 30,
                                  'opportunity_price_cents': 10, 'should_charge': True,
                                  'owner_mode': 'price_level_recovery'})
        await writer.close()
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['ev_soc'] is None and row['price_cents'] == 25
    assert row['should_charge'] and row['owner_mode'] == 'price_level_recovery'


def test_smart_schedule_decision_persists_missing_values(tmp_path):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'smart_schedule_decision', 'reported_state': 'complete',
                                  'target_soc': 80, 'price_cents': None, 'is_charging': False})
        await writer.close()
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['reported_state'] == 'complete' and row['target_soc'] == 80
    assert row['price_cents'] is None and row['is_charging'] is False


def test_live_solar_rate_retention_reason_is_persisted(tmp_path):
    module = load_writer()

    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'solar_rate_decision', 'reason': 'solar_live_rate_retained',
                                  'current_amps': 24, 'requested_amps': 24, 'optimizer_ceiling_amps': 6})
        await writer.close()

    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['reason'] == 'solar_live_rate_retained'
    assert row['current_amps'] == row['requested_amps'] == 24 and row['optimizer_ceiling_amps'] == 6


def test_nonfinite_numbers_do_not_erase_entire_event(tmp_path):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'solar_rate_decision', 'reason': 'optimizer_zero',
                                  'ac_limit_w': 10000, 'ac_ceiling_amps': 13, 'ac_headroom_kw': 3.22,
                                  'solar_trial_active': False, 'plant_sample_at': '2026-01-01T01:00:00+00:00',
                                  'battery_soc': float('nan'), 'requested_amps': 0})
        await writer.close()
        assert writer.errors == 0
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('ev-*.jsonl')).read_text())
    assert row['ac_limit_w'] == 10000 and row['ac_headroom_kw'] == 3.22 and row['ac_ceiling_amps'] == 13
    assert row['solar_trial_active'] is False and row['plant_sample_at'].startswith('2026-01-01')
    assert row['battery_soc'] is None and row['requested_amps'] == 0
    assert row['invalid_numeric_fields'] == ['battery_soc']


def test_nonfinite_forecast_values_are_marked_not_lost(tmp_path):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('optimizer', {'event': 'solar_export_budget', 'import_prices': [0.1, float('inf')]})
        await writer.close()
        assert writer.errors == 0
    asyncio.run(run())
    row = json.loads(next(tmp_path.glob('optimizer-*.jsonl')).read_text())
    assert row['import_prices'] == [0.1, None]
    assert row['invalid_numeric_fields'] == ['import_prices[1]']


def test_write_recovery_records_diagnostic_gap(tmp_path):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        original = writer.files.append
        failures = [True]
        def intermittent(stream, day, event):
            if failures:
                failures.pop()
                raise OSError('full')
            return original(stream, day, event)
        writer.files.append = intermittent
        writer.start()
        assert writer.emit('ev', {'event': 'pause'})
        assert writer.emit('ev', {'event': 'pause'})
        await writer.close()
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()]
    gap = next(r for r in rows if r['event'] == 'diagnostic_gap')
    assert gap['dropped_total'] == 1 and gap['errors_total'] == 1


def test_write_error_warns_without_logging_sensitive_exception(tmp_path, caplog):
    module = load_writer()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        def fail(*args):
            raise OSError('private-data-sentinel')
        writer.files.append = fail
        writer.start()
        writer.emit('ev', {'event': 'pause'})
        await writer.close()
    asyncio.run(run())
    assert 'PowerSync decision logging' in caplog.text
    assert 'private-data-sentinel' not in caplog.text


@pytest.mark.parametrize('fail_after_wait', (False, True))
def test_slow_append_waits_for_the_real_outcome_without_retrying(tmp_path, monkeypatch, caplog, fail_after_wait):
    import threading
    module = load_writer()
    monkeypatch.setattr(module, '_DISK_TIMEOUT_SECONDS', 0.02, raising=False)
    wait_for = asyncio.wait_for
    async def shorten_legacy_disk_timeout(awaitable, timeout):
        return await wait_for(awaitable, 0.02 if timeout == 5.0 and asyncio.isfuture(awaitable) else timeout)
    monkeypatch.setattr(module.asyncio, 'wait_for', shorten_legacy_disk_timeout)
    entered, release = threading.Event(), threading.Event()
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        original = writer.files.append
        attempts = []
        def slow(stream, day, event):
            if event.get('sequence') == 1:
                attempts.append(1)
                entered.set()
                assert release.wait(6)
                if fail_after_wait:
                    raise OSError('private-data-sentinel')
            original(stream, day, event)
        writer.files.append = slow
        writer.start()
        try:
            assert writer.emit('ev', {'event': 'pause'})
            assert await asyncio.to_thread(entered.wait, 2)
            assert writer.emit('optimizer', {'event': 'solve'})
            # Advance past the deadline with the disk worker still running.
            await asyncio.sleep(module._DISK_TIMEOUT_SECONDS * 4)
            assert (writer.dropped, writer.errors) == (0, 0)
            release.set()
            await asyncio.wait_for(writer.queue.join(), 2)
            assert attempts == [1]
            assert (writer.dropped, writer.errors) == ((1, 1) if fail_after_wait else (0, 0))
        finally:
            release.set()
            await writer.close()
    asyncio.run(run())
    rows = [json.loads(line) for path in tmp_path.glob('*.jsonl') for line in path.read_text().splitlines()]
    assert sorted(row['sequence'] for row in rows if 'sequence' in row) == ([2] if fail_after_wait else [1, 2])
    markers = [row for row in rows if row['event'] == 'diagnostic_gap']
    if fail_after_wait:
        marker, = markers
        assert marker['failure'] == {'stage': 'append', 'kind': 'io', 'stream': 'ev', 'sequence': 1}
    else:
        assert not markers
    assert 'private-data-sentinel' not in caplog.text


def test_close_error_does_not_claim_record_was_lost(tmp_path, monkeypatch):
    module = load_writer()
    original = module.Path.open
    calls = 0
    class LateCloseError:
        def __init__(self, context): self.context = context
        def __enter__(self): return self.context.__enter__()
        def __exit__(self, *args):
            self.context.__exit__(*args)
            raise OSError('private-data-sentinel')
    def file_open(path, mode='r', *args, **kwargs):
        nonlocal calls
        result = original(path, mode, *args, **kwargs)
        if mode == 'a':
            calls += 1
            if calls == 1:
                return LateCloseError(result)
        return result
    monkeypatch.setattr(module.Path, 'open', file_open)
    async def run():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        assert writer.emit('ev', {'event': 'pause'})
        assert writer.emit('ev', {'event': 'pause'})
        await writer.close()
        assert (writer.dropped, writer.errors, writer.unconfirmed) == (0, 1, 1)
    asyncio.run(run())
    rows = [json.loads(line) for line in next(tmp_path.glob('*.jsonl')).read_text().splitlines()]
    assert [r['sequence'] for r in rows if 'sequence' in r] == [1, 2]
    assert rows[-1]['unconfirmed_total'] == 1
    assert rows[-1]['failure']['kind'] == 'io_unconfirmed'


def test_rollover_prune_failure_does_not_discard_valid_record(tmp_path):
    module = load_writer()
    today = datetime(2026, 12, 12, tzinfo=timezone.utc)
    async def run():
        now = [today]
        writer = module.AsyncDecisionWriter(tmp_path, clock=lambda: now[0])
        def prune(day):
            if day != today.date():
                raise PermissionError('private-data-sentinel')
        writer.files.prune = prune
        writer.start()
        writer.emit('ev', {'event': 'pause'})
        await writer.queue.join()
        now[0] = today.replace(day=13)
        writer.emit('ev', {'event': 'pause'})
        await writer.close()
        assert (writer.dropped, writer.errors) == (0, 1)
    asyncio.run(run())
    rows = [json.loads(line) for line in (tmp_path / 'ev-2026-12-13.jsonl').read_text().splitlines()]
    assert rows[0]['sequence'] == 2 and rows[1]['failure']['stage'] == 'prune'


def test_entry_lifecycle_records_on_nas_and_flushes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    module = load_writer()
    monkeypatch.setattr(module, '_NAS_MOUNT', tmp_path)
    monkeypatch.setattr(module.os.path, 'ismount', lambda path: path == tmp_path)
    config = SimpleNamespace(path=lambda name: str(tmp_path / name), time_zone='Australia/Adelaide')
    hass = SimpleNamespace(config=config)
    async def run():
        writer = module.start_entry_diagnostics(hass, 'entry-1', 'test-version')
        assert writer.emit('ev', {'event': 'price_level_decision', 'price_cents': 25})
        await writer.close()
    asyncio.run(run())
    row = json.loads(next((tmp_path / 'power_sync_diagnostics').glob('ev-*.jsonl')).read_text())
    assert row['price_cents'] == 25 and row['version'] == 'test-version'
    assert row['session_id']


def test_event_name_rejects_unrecognized_or_sensitive_string(tmp_path):
    module = load_writer()

    async def exercise():
        logger = module.AsyncDecisionWriter(tmp_path)
        logger.start()
        assert not logger.emit('ev', {'event': 'secret-user-token'})
        await logger.close()
    asyncio.run(exercise())
    assert not list(tmp_path.glob('ev-*.jsonl'))


def test_first_failure_evidence_is_joinable_bounded_and_stream_scoped(tmp_path):
    module = load_writer()

    async def exercise():
        writer = module.AsyncDecisionWriter(tmp_path)
        writer.start()
        trace = 'a' * 32
        event = {'event': 'decision_check', 'check': 'historical_ev_input',
                 'reason': 'forecast_inputs_changed', 'trace_id': trace,
                 'trigger_plan_trace_id': 'b' * 32, 'event_at': '2026-12-09T04:36:17+10:30',
                 'had_live_allocation': True, 'previous_soc': 40, 'current_soc': 41,
                 'entity_id': 'sensor.private-name', 'settings': {'token': 'secret'},
                 'actual_price_cents': 999}
        assert writer.emit('optimizer', event)
        assert not writer.emit('ev', event)
        assert not writer.emit('optimizer', {**event, 'reason': 'private free text'})
        assert writer.emit('ev', {'event': 'battery_target_decision',
                                 'smart_paid_grid_ceiling_kw': 0.065})
        await writer.close()

    asyncio.run(exercise())
    row, = [json.loads(line) for line in next(tmp_path.glob('optimizer-*.jsonl')).read_text().splitlines()
            if json.loads(line)['event'] == 'decision_check']
    assert (row['previous_soc'], row['current_soc'], row['had_live_allocation']) == (40, 41, True)
    assert row['trigger_plan_trace_id'] == 'b' * 32 and row['event_at'].startswith('2026-12-09T04:36')
    assert not {'entity_id', 'settings', 'actual_price_cents'} & row.keys()
    ev, = [json.loads(line) for line in next(tmp_path.glob('ev-*.jsonl')).read_text().splitlines()
           if json.loads(line)['event'] == 'battery_target_decision']
    assert ev['smart_paid_grid_ceiling_kw'] == 0.065
