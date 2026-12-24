"""Discovery permission, restoration, shared budget and load-trial regressions."""
from __future__ import annotations

import asyncio
import ast
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


PATH = Path(__file__).parents[1] / "custom_components/power_sync/solar_ev_headroom.py"
spec = importlib.util.spec_from_file_location("solar_ev_headroom_test", PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
SolarEVHeadroom = module.SolarEVHeadroom


class Site:
    def __init__(self, saved=None, identity=None):
        self.seconds = 0
        self.base = datetime(2026, 11, 9, tzinfo=timezone.utc)
        self.saved = saved
        self.calls = []
        self.timers = []
        self.valid = True
        self.active = True
        self.persist_ok = True
        self.close_ok = True
        self.abort_ok = True
        self.identity = identity or ["sigenergy", "site", 502, 1]
        self.state = {"active": True, "params": {"dynamic_mode": "solar_surplus"}}
        self.candidate = ("EV-A", self.state, module.candidate_token(self.state))
        self.runtime = self.make_runtime()

    def utcnow(self):
        return self.base + timedelta(seconds=self.seconds)

    def status(self, **overrides):
        return {"battery_soc": 100, "solar_power": 1200, "grid_power": 0,
                "battery_power": 0, "native_zero_export": True,
                "site_observed_at": self.utcnow(), **overrides}

    async def persist(self, record):
        self.calls.append("persist-pending" if record["pending"] else "persist-closed")
        if not self.persist_ok:
            raise OSError("disk unavailable")
        self.saved = dict(record)

    async def eligible(self, candidate):
        return self.valid and candidate is self.candidate

    async def reconcile(self, *, opening):
        self.calls.append("release" if opening else "reapply-and-readback")
        if opening:
            assert self.saved["pending"] is True
            assert self.runtime.permits()
            assert self.timers
        return opening or self.close_ok

    async def abort(self, lease):
        self.calls.append("trial-cleanup")
        return self.abort_ok

    def schedule(self, seconds, callback):
        timer = {"seconds": seconds, "callback": callback, "cancelled": False}
        self.timers.append(timer)
        return lambda: timer.update(cancelled=True)

    def make_runtime(self):
        return SolarEVHeadroom(
            identity=self.identity, saved=self.saved, persist=self.persist,
            eligible=self.eligible, reconcile=self.reconcile, abort=self.abort,
            schedule=self.schedule, current=lambda: self.active,
            clock=lambda: self.seconds, utcnow=self.utcnow,
        )


def test_shared_idle_discovery_retries_only_with_evidence_and_saves_physical_budget():
    async def scenario():
        site = Site()

        async def probe(house, forecast, *, grid=0):
            return await site.runtime.request(site.candidate, site.status(solar_power=house, grid_power=grid),
                load_only=True, retry_inputs=dict(sample_at=site.utcnow(), home_w=house,
                    reserve_w=0, buffer_w=300, minimum_w=1380, forecast=forecast))

        async def fail(home, net):
            assert await site.runtime.command_started(site.candidate)
            site.runtime.lease['load_retry_shortfall'] = (home, net)
            site.seconds += 60
            await site.runtime.expire(site.runtime.lease)
            assert not site.runtime.saved['pending']

        assert not await probe(2500, (3200, 3200))  # 400 W forecast net; flat.
        assert not await probe(2500, (3200, 3700), grid=200)
        assert await probe(2500, (3200, 3700))
        await fail(2500, 300)
        site.seconds = 179
        assert not await probe(2500, (3800, 4050))  # Wait from confirmed Stop.
        site.seconds = 180
        assert not await probe(2500, (3200, 3700))  # Same rise, no progress.
        site.seconds = 210
        assert not await probe(2500, (3300, 3000))  # Falling and no load relief.
        site.seconds = 240
        assert await probe(2500, (3800, 4400))
        await fail(2500, 600)
        site.runtime = site.make_runtime()
        site.seconds = 420
        assert not await probe(2500, (4200, 4800))  # Forecast cannot use third.
        assert not await probe(1650, (2800, 2600))  # Drop must be sustained.
        site.seconds = 450
        assert await probe(1650, (2800, 2600))
        await fail(1650, 600)
        site.seconds = 630
        assert not await probe(800, (2800, 2600))
        site.seconds = 660
        assert not await probe(800, (2800, 2600))  # No fourth, even via load drop.

    asyncio.run(scenario())


def test_idle_retry_does_not_treat_a_temporary_probe_load_as_improvement():
    async def run():
        site = Site()

        async def request(house, pv, forecast):
            return await site.runtime.request(site.candidate, site.status(solar_power=pv),
                load_only=True, retry_inputs=dict(sample_at=site.utcnow(), home_w=house,
                    reserve_w=0, buffer_w=300, minimum_w=1440, forecast=forecast, standalone=True))

        # Establish a steady idle load, then admit a trial on a rising forecast.
        assert not await request(1100, 1100, (1900, 1900))
        site.seconds = 31
        assert await request(1100, 1100, (2400, 2900))
        assert await site.runtime.command_started(site.candidate)
        site.runtime.lease['load_retry_shortfall'] = (3658, 632)
        site.seconds = 91
        await site.runtime.expire(site.runtime.lease)
        site.runtime = site.make_runtime()  # The trial baseline must survive reload.
        site.seconds = 211
        assert not await request(1240, 1240, (2900, 2900))
        site.seconds = 242
        assert not await request(1240, 1240, (2900, 2900))
        # A real improvement still warrants a probe despite zero visible export.
        site.seconds = 273
        assert not await request(250, 250, (2900, 2900))
        site.seconds = 304
        assert await request(250, 250, (2900, 2900))

    asyncio.run(run())


def test_solar_retry_forecast_weights_absolute_windows_and_rejects_stale_data():
    start = datetime(2026, 11, 9, tzinfo=timezone.utc)
    ends = tuple(start + timedelta(minutes=5*i) for i in range(4))
    snapshot = (start, ends, (1., 2., 3.))
    assert module.solar_retry_forecast(snapshot, start+timedelta(minutes=2, seconds=30)) == (1500., 2500.)
    assert module.solar_retry_forecast(snapshot, start+timedelta(minutes=32)) is None


def test_standalone_solar_can_retest_legacy_inconclusive_record_under_strong_sun():
    site = Site()
    site.runtime.saved['load_retry'] = {'starts': [], 'last': {
        'unknown_count': 2, 'closed': site.utcnow().timestamp(), 'forecast_first_w': 10000., 'rising': False,
    }}

    def reason(seconds, forecast, standalone=True):
        site.seconds = seconds
        return site.runtime._load_retry_decision(site.status(solar_power=800), dict(
            sample_at=site.utcnow(), home_w=800., reserve_w=0., buffer_w=300., minimum_w=1440.,
            forecast=forecast, standalone=standalone))[0]

    assert reason(899, (10000., 10000.)) == 'awaiting_change'
    assert reason(900, (10000., 10000.)) == 'forecast_recheck'
    assert reason(900, (10000., 2000.)) == 'awaiting_change'
    assert reason(900, (10000., 10000.), standalone=False) == 'awaiting_change'
    site.runtime.saved['load_retry']['last']['shortfall'] = (800., 600.)
    assert reason(900, (10000., 10000.)) == 'awaiting_change'


def test_dashboard_discovery_follows_current_lease_through_handoff():
    async def scenario():
        site = Site()
        site.state["params"]["active_logical_vehicle_id"] = "shared_ev_profile_a"
        site.candidate = ("EV-A", site.state, module.candidate_token(site.state))
        data = {"solar_ev_headroom": site.runtime}
        states = {"EV-A": site.state}
        status = lambda: module.solar_discovery_status(
            data, states, lambda *_: site.valid, clock=lambda: site.seconds,
        )
        assert status() == []
        assert await site.runtime.request(site.candidate, site.status(), load_only=True)
        assert await site.runtime.command_started(site.candidate)
        calls = site.calls[:]
        expected = {"loadpoint_id": "EV-A", "vehicle_id": "shared_ev_profile_a"}
        assert status() == [{**expected, "remaining_seconds": 90}]
        assert site.calls == calls  # Reading status never touches the charger or store.
        states["EV-A"] = dict(site.state)
        assert status() == []
        states["EV-A"] = site.state
        site.valid = False
        assert status() == []
        site.valid = True
        site.seconds = 80
        lease = site.runtime.lease
        assert await site.runtime.await_load_settlement(lease, lambda: True)
        assert status() == [{**expected, "remaining_seconds": 60}]
        assert await site.runtime.accept_load_trial(lease, lambda: True)
        assert status() == []
        assert not any(call == "trial-cleanup" for call in site.calls)

    asyncio.run(scenario())


def test_dashboard_discovery_excludes_expired_or_closing_trials():
    async def scenario():
        site = Site()
        trial = site.runtime
        assert await trial.request(site.candidate, site.status(), load_only=True)
        site.seconds = 90
        status = lambda: module.solar_discovery_status(
            {"solar_ev_headroom": trial}, {"EV-A": site.state}, lambda *_: True,
            clock=lambda: site.seconds,
        )
        assert status() == []  # Timer callback has not run yet.
        site.seconds = 30
        trial.phase = "closing"
        assert status() == []

    asyncio.run(scenario())


def test_dashboard_discovery_includes_only_current_legacy_or_active_test():
    lease = {"owner": "powersync"}
    state = {"session_id": "run", "active": True, "params": {},
             "_zero_export_active_retest": {"session": "run", "lease": lease, "deadline": 40}}
    legacy = {"phase": "trial", "vehicle_id": "legacy", "deadline": 30, "state": {"active": True}}
    data = {"solar_ev_load_probe": legacy}
    states = {"active": state, "legacy": legacy["state"]}
    status = lambda owner: module.solar_discovery_status(
        data, states, lambda *_: True, lambda _: owner, clock=lambda: 10,
    )
    assert status(lease) == [
        {"loadpoint_id": "legacy", "vehicle_id": "legacy", "remaining_seconds": 20},
        {"loadpoint_id": "active", "vehicle_id": "active", "remaining_seconds": 30},
    ]
    legacy["phase"] = "cooldown"
    assert status(dict(lease)) == []  # Replacement owner, even with the same fields.


def test_zero_export_reduction_gets_one_fresh_read_window():
    async def scenario():
        site = Site()
        trial = site.runtime
        assert await trial.request(site.candidate, site.status(), load_only=True)
        assert await trial.command_started(site.candidate)
        lease = trial.lease
        site.seconds = 80
        assert await trial.await_load_settlement(lease, lambda: True)
        assert lease['deadline'] == 140  # Allow up to two 30s ticks for readback.
        site.seconds = 90
        await site.timers[0]['callback']()
        assert trial.lease is lease and not lease.get('load_verified')
        assert not await trial.await_load_settlement(lease, lambda: True)
        assert lease['deadline'] == 140
        site.seconds = 140
        await site.timers[-1]['callback']()
        assert trial.lease is None and 'trial-cleanup' in site.calls

    asyncio.run(scenario())


def test_zero_export_discovery_backoff_is_outcome_based_and_survives_reload():
    async def scenario():
        site = Site()
        for wait in (120, 120, 300):
            trial = site.runtime
            assert await trial.request(site.candidate, site.status(), load_only=True)
            assert await trial.command_started(site.candidate)
            site.seconds += 90
            await site.timers[-1]['callback']()
            assert not site.saved['pending']
            site.runtime = site.make_runtime()
            site.seconds += wait - 1
            assert not await site.runtime.request(site.candidate, site.status(), load_only=True)
            site.seconds += 1
        trial = site.runtime
        assert await trial.request(site.candidate, site.status(), load_only=True)
        assert await trial.accept_load_trial(trial.lease, lambda: True)
        assert await trial.request(site.candidate, site.status(), load_only=True)
        assert not trial.permits() and 'release' not in site.calls

    asyncio.run(scenario())


def test_zero_export_retry_does_not_erase_legacy_export_budget():
    async def scenario():
        site = Site()
        trial = site.runtime
        assert await trial.request(site.candidate, site.status(), baseline_amps=6)
        legacy_deadline = site.saved['not_before']
        await trial.close()
        assert await trial.request(site.candidate, site.status(), load_only=True)
        assert await trial.accept_load_trial(trial.lease, lambda: True)
        site.runtime = site.make_runtime()
        assert not await site.runtime.request(site.candidate, site.status(), baseline_amps=6)
        site.seconds = int((datetime.fromisoformat(legacy_deadline) - site.base).total_seconds())
        assert await site.runtime.request(site.candidate, site.status(), baseline_amps=6)

    asyncio.run(scenario())

def test_unknown_soc_does_not_itself_grant_a_standing_export_exception():
    site = Site()
    assert not site.runtime.permits()
    assert site.runtime.candidate is None


def test_discovery_is_persisted_armed_and_expires_without_price_polling():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status(), sustained_seconds=120)
        deadline = site.runtime.lease["deadline"]
        assert deadline == 270  # Preserve start delay plus command/site sampling.
        site.seconds = 60
        assert not await site.runtime.request(site.candidate, site.status(), sustained_seconds=120)
        assert site.runtime.lease["deadline"] == deadline
        site.seconds = deadline
        assert not site.runtime.permits()
        await site.timers[0]["callback"]()
        assert site.runtime.phase == "cooldown"
        assert site.saved["pending"] is False
        assert not await site.runtime.request(site.candidate, site.status())

    asyncio.run(scenario())
    assert site.calls[:2] == ["persist-pending", "release"]
    assert site.calls[-2:] == ["reapply-and-readback", "persist-closed"]
    assert "trial-cleanup" not in site.calls  # No EV command was submitted.


@pytest.mark.parametrize("bad", [
    {"battery_soc": float("nan")}, {"grid_power": None},
    {"battery_power": 1000}, {"grid_power": -1150},
    {"native_zero_export": False}, {"ac_production_curtailed": True},
    {"site_observed_at": None},
])
def test_discovery_does_not_release_on_invalid_or_incompatible_evidence(bad):
    site = Site()
    assert not asyncio.run(site.runtime.request(site.candidate, site.status(**bad)))
    assert "release" not in site.calls


def test_persistence_failure_cannot_open_export():
    site = Site()
    site.persist_ok = False
    assert not asyncio.run(site.runtime.request(site.candidate, site.status()))
    assert "release" not in site.calls
    assert not site.runtime.permits()


def test_periodic_recovery_preserves_an_active_finite_discovery():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        site.seconds = 30
        await site.runtime.recover()
        assert site.runtime.permits()
        assert site.calls == ["persist-pending", "release"]
        await site.runtime.expire()
        assert not site.saved["pending"]

    asyncio.run(scenario())


def test_expiry_cleanup_cannot_invert_the_ev_command_lock():
    site = Site()

    async def scenario():
        command_lock = asyncio.Lock()
        abort_waiting = asyncio.Event()

        async def abort(_lease):
            abort_waiting.set()
            async with command_lock:
                site.calls.append("ordered-stop")
                return True

        site.runtime.abort = abort
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate)
        async with command_lock:  # The real EV update's outer ownership guard.
            expiry = asyncio.create_task(site.runtime.expire())
            await abort_waiting.wait()
            assert not site.runtime.permits()
            assert site.calls[-1] == "reapply-and-readback"
            assert site.saved["pending"] is True  # EV cleanup still owns work.
            # A new EV tick must be able to unwind and release its command lock
            # while the timer is waiting to submit the compensating stop.
            await asyncio.wait_for(site.runtime.observe(site.candidate, site.status(),
                power_kw=0, power_available=True, safe_amps=0), timeout=1)
            assert not await site.runtime.command_started(site.candidate)
            assert not await site.runtime.request(site.candidate, site.status())
        await asyncio.wait_for(expiry, timeout=1)
        assert site.calls[-3:] == ["reapply-and-readback", "ordered-stop", "persist-closed"]
        assert not site.saved["pending"]

    asyncio.run(scenario())


@pytest.mark.parametrize("sample_age,aware,limit,expected", [
    (0, True, 0, True), (1, True, 0, False),
    (0, False, 0, False), (0, True, 12.6, False),
])
def test_native_closure_requires_fresh_register_readback(sample_age, aware, limit, expected):
    """Exercise the real setup callback, not the generic runtime fake."""
    site = Site()
    source = (PATH.parent / "__init__.py").read_text()
    tree = ast.parse(source)
    callback = next(node for node in ast.walk(tree)
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "_headroom_reconcile")
    live = importlib.import_module("test_live_status")._live_status
    observed_at = site.utcnow() - timedelta(seconds=sample_age)
    if not aware:
        observed_at = observed_at.replace(tzinfo=None)
    calls = []

    async def curtail(_):
        calls.append("reconcile-price")

    async def refresh():
        calls.append("fresh-read")

    scope = {
        "_headroom_current": lambda: True,
        "handle_solar_curtailment_check": curtail,
        "is_sigenergy": True,
        "_headroom_entry": {"sigenergy_curtailment_state": "curtailed"},
        "dt_util": SimpleNamespace(utcnow=site.utcnow), "datetime": datetime,
        "_headroom_coord": SimpleNamespace(async_refresh=refresh, last_update_success=True,
            data={"last_update": observed_at, "export_limit_kw": limit}),
        "_native_zero_export": live._native_zero_export,
        "get_current_prices_for_curtailment": lambda *_: (1, 20, "test"),
        "export_earnings_are_uneconomic": lambda *_: True,
        "entry": object(),
        **dict.fromkeys(("amber_coordinator", "localvolts_coordinator", "aemo_sensor_coordinator",
                        "flow_power_kwatch_coordinator", "octopus_coordinator")),
    }
    exec(compile(ast.Module(body=[callback], type_ignores=[]), str(PATH.parent / "__init__.py"), "exec"), scope)
    assert asyncio.run(scope["_headroom_reconcile"](opening=False)) is expected
    assert calls == ["reconcile-price", "fresh-read"]


def test_revoked_candidate_during_persistence_cannot_open_export():
    site = Site()
    persist = site.persist

    async def replace(record):
        await persist(record)
        site.valid = False

    site.runtime.persist = replace
    assert not asyncio.run(site.runtime.request(site.candidate, site.status()))
    assert "release" not in site.calls


def test_fresh_accepted_load_closes_and_out_of_order_samples_do_not_count():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate, target_power_kw=5)
        site.seconds = 10
        await site.runtime.observe(site.candidate, site.status(), power_kw=3.0, power_available=True, safe_amps=12)
        site.seconds = 20
        await site.runtime.observe(site.candidate, site.status(site_observed_at=site.base + timedelta(seconds=5)),
                                   power_kw=3.0, power_available=True, safe_amps=12)
        assert site.runtime.permits()
        await site.runtime.observe(site.candidate, site.status(), power_kw=3.0, power_available=True, safe_amps=12)
        assert site.runtime.phase == "cooldown"
        assert "trial-cleanup" not in site.calls  # Accepted draw is retained.

    asyncio.run(scenario())


def test_failed_closure_survives_restart_without_resuming_permission():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        site.close_ok = False
        await site.runtime.close()
        assert site.saved["pending"]
        restarted = site.make_runtime()
        assert not restarted.permits()
        await restarted.recover()
        assert site.saved["pending"]
        site.close_ok = True
        await restarted.recover()
        assert site.saved["pending"] is False

    asyncio.run(scenario())


def test_trial_abort_id_is_never_transferred_to_a_replacement_session():
    async def run():
        site = Site()
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate)
        assert site.runtime.abort_id_for_session_stop('EV-B', site.state) is None
        assert site.runtime.abort_id_for_session_stop('EV-A', dict(site.state)) is None
        site.state['params']['owner_mode'] = 'scheduled'
        assert site.runtime.abort_id_for_session_stop('EV-A', site.state) is None
        site.state['params'].pop('owner_mode')
        assert site.runtime.permits()
        assert site.saved is not None
        assert site.runtime.abort_id_for_session_stop('EV-A', site.state) == site.saved['ev_abort_id']
        assert not site.runtime.permits()
        assert site.saved['pending'] and site.saved['ev_abort_pending']

    asyncio.run(run())


def test_matching_receipt_retires_pending_abort_after_restart_without_stop():
    site = Site()
    async def scenario():
        site.abort_ok = False
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate)
        await site.runtime.close()
        abort_id = site.saved['ev_abort_id']
        site.saved['ev_abort_verified'] = abort_id
        restarted = site.make_runtime()
        restarted.receipt = lambda saved: site.saved.get('ev_abort_verified') == saved.get('ev_abort_id')
        before = site.calls.count('trial-cleanup')
        await restarted.recover()
        assert site.calls.count('trial-cleanup') == before
        assert not site.saved['pending']
    asyncio.run(scenario())


def test_unconfirmed_trial_cleanup_remains_pending_after_native_closure():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        assert await site.runtime.command_started(site.candidate)
        site.abort_ok = False
        await site.runtime.close()
        assert "reapply-and-readback" in site.calls
        assert site.saved["pending"] and site.saved["ev_abort_pending"]
        assert site.runtime.phase == "closing"
        site.abort_ok = True
        await site.runtime.recover()
        assert not site.saved["pending"]

    asyncio.run(scenario())


def test_old_timer_cannot_revoke_a_later_lease_and_budget_is_shared_across_evs():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        old_timer = site.timers[0]["callback"]
        await site.runtime.close()
        second = ("EV-B", {"active": True}, ())
        site.candidate = second
        assert not await site.runtime.request(second, site.status())
        site.seconds = 1081
        assert await site.runtime.request(second, site.status())
        await old_timer()
        assert site.runtime.permits()

    asyncio.run(scenario())


def test_source_change_keeps_retained_pending_mutation():
    site = Site()

    async def scenario():
        assert await site.runtime.request(site.candidate, site.status())
        site.identity = ["sigenergy", "different-site", 502, 1]
        restarted = site.make_runtime()
        before = list(site.calls)
        await restarted.recover()
        assert site.calls == before
        assert site.saved["pending"]

    asyncio.run(scenario())


def test_expiry_revokes_permission_while_release_is_in_flight_and_closes_afterward():
    site = Site()

    async def scenario():
        entered = asyncio.Event()
        finish = asyncio.Event()
        original = site.reconcile

        async def staged(*, opening):
            if opening:
                entered.set()
                await finish.wait()
                return True
            return await original(opening=False)

        site.runtime.reconcile = staged
        task = asyncio.create_task(site.runtime.request(site.candidate, site.status()))
        await entered.wait()
        expiry = asyncio.create_task(site.timers[0]["callback"]())
        await asyncio.sleep(0)
        assert not site.runtime.permits()
        finish.set()
        assert not await task
        await expiry
        assert not site.saved["pending"]
        assert "reapply-and-readback" in site.calls

    asyncio.run(scenario())


def test_load_probe_is_finite_and_unsafe_load_bypasses_five_minute_delay():
    site = Site()
    entry = {}
    site.state["params"]["sustained_surplus_minutes"] = 0
    site.state.update(current_amps=6, charging_started=True)

    def trial(status):
        return module.idle_load_probe(
            entry, "EV-A", site.state, status, eligible=True, min_amps=6,
            power_kw=0, power_available=True, clock=lambda: site.seconds,
            utcnow=site.utcnow, schedule=lambda record, seconds: lambda: None,
        )

    assert trial(site.status()) == 6
    assert entry["solar_ev_load_probe"]["deadline"] == 90
    site.seconds = 10
    assert trial(site.status(battery_power=1000)) == 0
    assert entry["solar_ev_load_probe"]["phase"] == "expired"
