"""EV planning rendezvous and ownership of obsolete work."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from test_disable_and_double_command import opt_module


def test_boundary_joins_fresh_ev_replan_without_taking_optimizer_lock(opt_module, monkeypatch):
    async def exercise():
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, 'now', lambda: now)
        c = object.__new__(opt_module.OptimizationCoordinator)
        requests = []
        old = dict(generation='old', profile='car', mode='solar_surplus',
                   decided_at=now-timedelta(seconds=28))
        data = {'_shared_opportunity_request': old}
        c.hass = NS(data={'power_sync': {'site': data}},
                    async_create_background_task=lambda job, name: asyncio.create_task(job))
        c._entry = c.config_entry = NS(entry_id='site')
        c._ev_integration_enabled = c._enabled = True
        c._optimizer = object()
        c._optimization_lock = asyncio.Lock()
        c._config = NS(interval_minutes=5)
        c._energy_telemetry_ready = lambda: False
        run = c._run_optimization
        async def fresh(*, force, execution_trigger=None, boundary=None):
            assert boundary and boundary[0] == "fresh" and boundary[1] >= 0
            assert execution_trigger == 'poll'
            requests.append((force, data['_shared_opportunity_request']['generation']))
        c._run_optimization = fresh
        poll = asyncio.create_task(run(execution_trigger='poll'))
        await asyncio.sleep(0)
        assert not poll.done() and not c._optimization_lock.locked()
        assert not await run(force=True, execution_trigger='price_update')
        assert not await run(force=True)
        data['_shared_opportunity_request'] = dict(old, generation='fresh', decided_at=now)
        c._schedule_settings_reoptimization()
        await asyncio.wait_for(poll, .5)
        await asyncio.sleep(0)
        assert requests == [(True, 'fresh')]
        assert not getattr(c, '_ev_poll_ready', None)
        for stamp in (None, now, now-timedelta(minutes=2)):
            data['_shared_opportunity_request'] = dict(old, decided_at=stamp)
            assert not await asyncio.wait_for(run(execution_trigger='poll'), .2)
    asyncio.run(exercise())



def test_ev_boundary_expires_without_telemetry_and_cleans_on_cancel(opt_module, monkeypatch):
    async def exercise():
        now = datetime(2026, 1, 1, 12, 0, 2, 990000, tzinfo=timezone.utc)
        monkeypatch.setattr(opt_module.dt_util, 'now', lambda: now)
        c = object.__new__(opt_module.OptimizationCoordinator)
        c._entry = NS(entry_id='site')
        data = {'_shared_opportunity_request': dict(generation='old', decided_at=now-timedelta(seconds=30))}
        c.hass = NS(data={'power_sync': {'site': data}})
        c._ev_integration_enabled = True
        c._optimization_lock = asyncio.Lock()
        c._config = NS(interval_minutes=5)
        assert not await asyncio.wait_for(c._join_ev_boundary(), .2)
        task = asyncio.create_task(c._join_ev_boundary())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c._ev_poll_ready is None
        c._entry = None
        assert not await c._join_ev_boundary()
    asyncio.run(exercise())
