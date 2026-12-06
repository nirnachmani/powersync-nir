"""Sigenergy uses the latest Amber interval for the existing serialized writer."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import logging
import math
from pathlib import Path
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_sungrow_curtailment_runtime import _function_source


path = Path(__file__).resolve().parents[1] / 'custom_components/power_sync/amber_export_tariff.py'
spec = importlib.util.spec_from_file_location('amber_export_tariff_test', path)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def row(price, *, channel='feedIn', end=600, kind='CurrentInterval'):
    return {'channelType': channel, 'type': kind, 'perKwh': price,
            'duration': 5, 'endTime': datetime.fromtimestamp(end, timezone.utc).isoformat()}


def test_amber_export_rejects_outdated_ambiguous_and_forecast_prices():
    tariff = module.AmberExportTariff()
    assert tariff.observe_rows([row(1.39), row(10.54, channel='general')], observed_at=370, now=370)
    assert not tariff.observe_rows([row(-28.47)], observed_at=360, now=371)
    assert not tariff.observe_rows([row(-32), row(1.39)], observed_at=371, now=371)
    assert not tariff.observe_rows([row(-32, kind='ForecastInterval')], observed_at=371, now=371)
    assert not tariff.observe_rows([row(-32, end=300)], observed_at=371, now=371)
    assert tariff.current(372).feedin == 1.39
    assert tariff.current(372).retail == 10.54
    assert tariff.current(600) is None


def test_amber_websocket_does_not_run_second_native_writer_or_drop_separate_ac():
    native, ac = AsyncMock(), AsyncMock()
    namespace = {'entry': SimpleNamespace(entry_id='test', options={'ac': True}, data={}),
                 'DOMAIN': 'power_sync', 'hass': SimpleNamespace(data={'power_sync': {'test': {}}}),
                 'CONF_AC_INVERTER_CURTAILMENT_ENABLED': 'ac', 'CONF_INVERTER_BRAND': 'brand',
                 'ac_inverter_is_same_hybrid': lambda: False, '_monitoring_mode_allows_curtailment': lambda _: True,
                 'get_effective_solar_curtailment_configuration': lambda _: (False, True),
                 'handle_sigenergy_curtailment': native, 'handle_ac_inverter_curtailment_only': ac}
    exec(textwrap.dedent(_function_source('handle_sigenergy_and_ac_inverter_curtailment')), namespace)
    asyncio.run(namespace['handle_sigenergy_and_ac_inverter_curtailment'](
        feedin_price=1.39, price_source='websocket', native_queued=True))
    native.assert_not_awaited()
    ac.assert_awaited_once_with(feedin_price=1.39, import_price=None, price_source='websocket', refresh_prices=False)


def test_sigenergy_keeps_zero_through_correction_then_closes_immediately_when_open():
    async def run():
        now = 360.0
        tariff = module.AmberExportTariff()
        timer = Mock()
        physical = []

        def observe(feedin):
            return tariff.observe_rows([row(feedin)], observed_at=now, now=now)

        async def curtail(*, still_eligible):
            assert still_eligible()
            physical.append('zero')
            return True

        async def restore(*, still_eligible):
            assert still_eligible()
            physical.append('restore')
            return True

        data = {'_sigenergy_amber_tariff': tariff, 'sigenergy_export_limit_owner': 'dc_zero',
                'sigenergy_curtailment_state': 'curtailed', 'sigenergy_coordinator': SimpleNamespace(
                    _controller=SimpleNamespace(curtail=curtail, restore=restore))}
        namespace = {'DOMAIN': 'power_sync', 'entry': SimpleNamespace(
            entry_id='test', options={'dc': True}, data={}),
            'hass': SimpleNamespace(data={'power_sync': {'test': data}}),
            'CONF_SIGENERGY_DC_CURTAILMENT_ENABLED': 'dc', '_LOGGER': logging.getLogger(__name__),
            'math': math, 'time': SimpleNamespace(time=lambda: now), 'force_discharge_state': {},
            '_arm_amber_export_release': timer, '_direct_dc_curtailment_write_allowed': lambda: True,
            '_active_solar_surplus_ev_needs_inverter_headroom': AsyncMock(return_value=False),
            'export_earnings_are_uneconomic': lambda earnings, *_: earnings < 2}
        exec(textwrap.dedent(_function_source('handle_sigenergy_curtailment')), namespace)
        handler = namespace['handle_sigenergy_curtailment']
        assert observe(-28.47)
        await handler()
        timer.assert_called_once_with(15)
        assert physical == [] and data['sigenergy_export_limit_owner'] == 'dc_zero'
        now = 370
        assert observe(1.39)
        await handler(-28.47)  # A delayed push cannot restore over the current correction.
        physical.clear()  # A same-direction reassert is permitted.
        now = 375
        await handler()
        assert 'restore' not in physical and data['sigenergy_export_limit_owner'] == 'dc_zero'
        now = 400
        assert observe(-5.53)
        await handler()
        assert 'restore' not in physical
        now = 415
        await handler()
        assert physical[-1] == 'restore'
        now = 425
        assert observe(1.2)
        await handler()
        assert physical[-2:] == ['restore', 'zero']
        assert data['sigenergy_export_limit_owner'] == 'dc_zero'

    asyncio.run(run())
