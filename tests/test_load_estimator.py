"""Regression tests for load forecasting."""

from __future__ import annotations

import ast
import functools
import importlib.util
import logging
import sys
import types

import pytest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
MODULE_PATH = COMPONENT_ROOT / "optimization" / "load_estimator.py"


def _quota_fallback_case(monkeypatch, *, builtin=False, meteo=True):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, tzinfo=timezone.utc)
    quota = (
        SimpleNamespace(_rate_limited=True, _api_calls_today=10,
                        DAILY_API_LIMIT=10, _api_calls_date="2026-05-09")
        if builtin else SimpleNamespace(api_used_count=10, api_limit=10)
    )
    solcast = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today", state="12",
        attributes={"detailedForecast": [
            {"period_start": start.isoformat(), "pv_estimate": 2.0},
        ]},
    )
    hass = SimpleNamespace(
        data={}, states=_FakeStates([solcast], {solcast.entity_id: solcast}),
    )
    if builtin:
        hass.data["power_sync"] = {"entry": {"solcast_coordinator": quota}}
    else:
        hass.config_entries = SimpleNamespace(async_entries=lambda domain: [
            SimpleNamespace(runtime_data=SimpleNamespace(
                coordinator=SimpleNamespace(solcast=quota)
            ))
        ] if domain == "solcast_solar" else [])
    if meteo:
        hass.data["open_meteo_solar_forecast"] = {
            "array": SimpleNamespace(data=SimpleNamespace(watts={start: 1000})),
        }
    return module, start, quota, hass


@pytest.mark.parametrize("builtin", [False, True])
def test_solcast_quota_switches_cached_forecast_and_recovers(monkeypatch, builtin):
    module, start, quota, hass = _quota_fallback_case(monkeypatch, builtin=builtin)
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]
    assert forecaster.last_forecast_source == "open_meteo"
    assert forecaster.forecast_status == {
        "preferred_provider": "solcast", "active_provider": "open_meteo",
        "fallback_reason": "solcast_quota_exhausted", "solcast_quota_exhausted": True,
    }
    # A restart creates a fresh selector, but reads the same restored quota.
    restarted = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(restarted.get_forecast(1, start)) == [1000.0, 0.0]
    if builtin:
        quota._api_calls_today = 0
        quota._rate_limited = False
    else:
        quota.api_used_count = 0
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]
    assert forecaster.provider_preference == "solcast"
    assert forecaster.forecast_status["fallback_reason"] is None
    assert forecaster.forecast_status["solcast_quota_exhausted"] is False


def test_solcast_proxy_quota_overrides_only_the_local_counter(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch, builtin=True)
    quota._proxy_mode = True
    quota._rate_limited = False
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]
    quota._rate_limited = True
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]
    quota._rate_limited = False
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_builtin_yesterdays_quota_does_not_block_solcast_after_utc_midnight(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch, builtin=True)
    quota._api_calls_date = "2026-05-08"
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]
    assert forecaster.forecast_status["solcast_quota_exhausted"] is False


@pytest.mark.parametrize("meteo", [False, True])
def test_solcast_quota_retains_cache_if_fallback_missing_or_expired(monkeypatch, meteo):
    module, start, _, hass = _quota_fallback_case(monkeypatch, meteo=meteo)
    if meteo:
        hass.data["open_meteo_solar_forecast"]["array"].data.watts = {
            start - timedelta(days=1): 1500,
        }
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]
    assert forecaster.forecast_status["active_provider"] == "solcast"
    assert forecaster.forecast_status["fallback_reason"] == (
        "solcast_quota_exhausted_fallback_unavailable"
    )


@pytest.mark.parametrize("used,limit", [(9, 10), ("unknown", 10), (10, 0),
                                          (float("nan"), 10), (10, float("inf")),
                                          (True, 1), (10, None)])
def test_invalid_or_remaining_quota_preserves_primary(monkeypatch, used, limit):
    module, start, quota, hass = _quota_fallback_case(monkeypatch)
    quota.api_used_count, quota.api_limit = used, limit
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_solcast_quota_fallback_keeps_valid_zero_forecast(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch)
    hass.data["open_meteo_solar_forecast"]["array"].data.watts = {start: 0}
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    summary = _run(forecaster.get_daily_summary(1, start))
    assert summary["source"] == "open_meteo"
    assert summary["today_kwh"] == 0
    assert summary["fallback_reason"] == "solcast_quota_exhausted"


def test_solcast_quota_sensors_work_without_runtime_metadata(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch)
    del hass.config_entries
    states = [SimpleNamespace(entity_id=f"sensor.solcast_pv_forecast_api_{name}",
                              state=value) for name, value in [("used", "10"), ("limit", "10")]]
    hass.states = _FakeStates(hass.states.async_all() + states, {
        state.entity_id: state for state in hass.states.async_all() + states
    })
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]
    states[0].state = "0"
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_external_quota_metadata_overrides_unused_builtin_and_sensor_counters(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch)
    quota.api_used_count = 1
    hass.data["power_sync"] = {"entry": {"solcast_coordinator": SimpleNamespace(
        _rate_limited=True, _api_calls_date="2026-05-09",
    )}}
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_builtin_consuming_external_forecast_does_not_report_its_old_quota(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch, builtin=True)
    quota.data = {"source": "solcast_integration"}
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_builtin_quota_counter_is_honored_before_rate_limit_flag_set(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch, builtin=True)
    quota._rate_limited = False
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]


def test_legacy_external_coordinator_reports_quota(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch)
    del hass.config_entries
    hass.data["solcast_solar"] = {"entry": SimpleNamespace(solcast=quota)}
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]


def test_external_yesterdays_usage_cache_recovers_even_before_provider_refresh(monkeypatch):
    module, start, quota, hass = _quota_fallback_case(monkeypatch)
    quota.sites_cache = SimpleNamespace(stale_usage_cache=False)
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]

    # Upstream reports yesterday's counters as stale after UTC midnight,
    # including when HA was offline during the scheduled counter reset.
    quota.sites_cache.stale_usage_cache = True
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]
    restarted = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(restarted.get_forecast(1, start)) == [2000.0, 0.0]
    quota.api_used_count = 0
    quota.sites_cache.stale_usage_cache = False
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_external_startup_empty_quota_cache_does_not_break_forecast(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch)

    class EmptyUsageCache:
        @property
        def api_used_count(self):
            return max([])  # Matches upstream's property before initialization.

    entry = SimpleNamespace(runtime_data=SimpleNamespace(
        coordinator=SimpleNamespace(solcast=EmptyUsageCache())
    ))
    hass.config_entries.async_entries = lambda domain: [entry]
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_quota_limited_solcast_with_no_forecasts_keeps_missing_source(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch, meteo=False)
    hass.states = _FakeStates()
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [0.0, 0.0]
    assert forecaster.last_forecast_source is None
    assert forecaster.forecast_status["fallback_reason"] == "solcast_quota_exhausted_fallback_unavailable"


@pytest.mark.parametrize("bad_power", [float("nan"), float("inf"), -float("inf")])
def test_invalid_meteo_values_do_not_replace_cached_solcast(monkeypatch, bad_power):
    module, start, _, hass = _quota_fallback_case(monkeypatch)
    hass.data["open_meteo_solar_forecast"]["array"].data.watts = {start: bad_power}
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)
    assert _run(forecaster.get_forecast(1, start)) == [2000.0, 0.0]


def test_explicit_open_meteo_preference_is_not_a_quota_fallback(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch)
    forecaster = module.SolcastForecaster(hass, interval_minutes=30, provider_preference="open_meteo")
    assert _run(forecaster.get_forecast(1, start)) == [1000.0, 0.0]
    assert forecaster.forecast_status["fallback_reason"] is None


def test_explicit_volcast_remains_primary_when_solcast_quota_exhausted(monkeypatch):
    module, start, _, hass = _quota_fallback_case(monkeypatch)
    volcast = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_today", state="12",
        attributes={"detailedHourly": [
            {"period_start": start.isoformat(), "power_kw": 0.5, "energy_kwh": 0.5},
        ]},
    )
    states = hass.states.async_all() + [volcast]
    hass.states = _FakeStates(states, {state.entity_id: state for state in states})
    forecaster = module.SolcastForecaster(hass, interval_minutes=30, provider_preference="volcast")
    assert _run(forecaster.get_forecast(1, start))[0] == 500.0
    assert forecaster.last_forecast_source == "volcast"
    assert forecaster.forecast_status["fallback_reason"] is None


def _load_estimator_module(monkeypatch):
    ha_root = types.ModuleType("homeassistant")
    ha_core = types.ModuleType("homeassistant.core")
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    ha_core.HomeAssistant = object
    ha_dt.now = lambda: datetime(2026, 5, 9, tzinfo=timezone.utc)
    ha_dt.utcnow = lambda: datetime(2026, 5, 9, tzinfo=timezone.utc)
    ha_dt.as_local = lambda value: value
    ha_util.dt = ha_dt

    ps_module = types.ModuleType("power_sync")
    ps_module.__path__ = [str(COMPONENT_ROOT)]
    optimization_module = types.ModuleType("power_sync.optimization")
    optimization_module.__path__ = [str(COMPONENT_ROOT / "optimization")]
    const_module = types.ModuleType("power_sync.const")
    const_module.DEFAULT_SOLCAST_ESTIMATE_TYPE = "estimate"
    const_module.DEFAULT_SOLAR_FORECAST_PROVIDER = "solcast"
    const_module.SOLCAST_ESTIMATE = "estimate"
    const_module.SOLCAST_ESTIMATE10 = "estimate10"
    const_module.SOLCAST_ESTIMATE90 = "estimate90"
    const_module.SOLAR_FORECAST_PROVIDER_OPEN_METEO = "open_meteo"
    const_module.SOLAR_FORECAST_PROVIDER_SOLCAST = "solcast"
    const_module.SOLAR_FORECAST_PROVIDER_VOLCAST = "volcast"
    const_module.SOLAR_FORECAST_PROVIDERS = {
        "solcast": "Solcast",
        "open_meteo": "Open-Meteo",
        "volcast": "Volcast",
    }
    const_module.DOMAIN = "power_sync"

    monkeypatch.setitem(sys.modules, "homeassistant", ha_root)
    monkeypatch.setitem(sys.modules, "homeassistant.core", ha_core)
    monkeypatch.setitem(sys.modules, "homeassistant.util", ha_util)
    monkeypatch.setitem(sys.modules, "homeassistant.util.dt", ha_dt)
    monkeypatch.setitem(sys.modules, "power_sync", ps_module)
    monkeypatch.setitem(sys.modules, "power_sync.optimization", optimization_module)
    monkeypatch.setitem(sys.modules, "power_sync.const", const_module)
    monkeypatch.delitem(sys.modules, "power_sync.optimization.load_estimator", raising=False)

    spec = importlib.util.spec_from_file_location(
        "power_sync.optimization.load_estimator",
        MODULE_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_normal_history_fetch_requests_30_days(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    calls = {}

    _install_fake_recorder(
        monkeypatch,
        {
            "sensor.load": [
                SimpleNamespace(
                    state="1200",
                    last_changed=now - timedelta(days=1),
                )
            ],
        },
        calls,
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)

    history = _run(estimator._get_load_history())

    assert calls["start_time"] == now - timedelta(days=30)
    assert calls["end_time"] == now
    assert calls["entity_ids"] == ["sensor.load"]
    assert calls["statistics_period"] == "hour"
    assert calls["statistics_types"] == {"mean"}
    assert len(history) == 48
    assert history[0] == (now - timedelta(days=1), 1200.0)
    assert history[-1] == (now - timedelta(minutes=30), 1200.0)


def test_history_merge_uses_statistics_before_raw_cutover(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    statistics = [
        module.LoadHistoryBucket(
            start=start + timedelta(hours=hour),
            energy_wh=500.0,
            coverage_seconds=3600.0,
            source="statistics",
        )
        for hour in range(4)
    ]
    raw = [
        module.LoadHistoryBucket(
            start=start + timedelta(hours=2, minutes=30 * half),
            energy_wh=250.0,
            coverage_seconds=1800.0,
            source="states",
        )
        for half in range(4)
    ]

    cutover = module.LoadEstimator._history_cutover(raw)
    merged = module.LoadEstimator._merge_history_buckets(statistics, raw, cutover)

    assert cutover == start + timedelta(hours=3)
    assert [bucket.start for bucket in merged] == [
        start,
        start + timedelta(hours=1),
        start + timedelta(hours=2),
        start + timedelta(hours=3),
        start + timedelta(hours=3, minutes=30),
    ]
    assert [bucket.source for bucket in merged[:3]] == ["statistics"] * 3
    assert [bucket.source for bucket in merged[3:]] == ["states"] * 2


def test_hourly_statistics_split_preserves_energy(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)

    buckets = module.LoadEstimator._statistics_to_half_hour_buckets(
        [{"start": start.timestamp(), "mean": 2.0}],
        1000.0,
    )

    assert [bucket.start for bucket in buckets] == [
        start,
        start + timedelta(minutes=30),
    ]
    assert sum(bucket.energy_wh for bucket in buckets) == 2000.0
    assert all(bucket.mean_w == 2000.0 for bucket in buckets)


def test_recorder_statistics_extend_history_before_raw_retention(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    calls = {}
    raw_start = now - timedelta(days=1)
    statistic_start = now - timedelta(days=20)
    _install_fake_recorder(
        monkeypatch,
        {
            "sensor.load": [
                SimpleNamespace(state="1200", last_changed=raw_start),
            ],
        },
        calls,
        statistics={
            "sensor.load": [
                {"start": statistic_start.timestamp(), "mean": 800.0},
            ],
        },
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)

    history = _run(estimator._get_load_history())

    assert history[0] == (statistic_start, 800.0)
    assert history[1] == (statistic_start + timedelta(minutes=30), 800.0)
    assert any(timestamp >= raw_start + timedelta(hours=1) for timestamp, _ in history)
    assert estimator._history_diagnostics["history_source"] == "merged"
    assert estimator._history_diagnostics["history_span_days"] >= 19.0


def test_statistics_only_history_remains_usable_when_raw_is_empty(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    statistic_start = now - timedelta(days=20)
    calls = {}
    _install_fake_recorder(
        monkeypatch,
        {"sensor.load": []},
        calls,
        statistics={
            "sensor.load": [
                {"start": statistic_start.timestamp(), "mean": 750.0},
            ],
        },
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)

    history = _run(estimator._get_load_history())

    assert history == [
        (statistic_start, 750.0),
        (statistic_start + timedelta(minutes=30), 750.0),
    ]
    assert estimator._history_diagnostics["history_source"] == "statistics"


def test_state_normalization_is_independent_of_update_density(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    sparse = [
        SimpleNamespace(state="1000", last_changed=start),
        SimpleNamespace(state="1000", last_changed=start + timedelta(hours=1)),
    ]
    dense = [
        SimpleNamespace(
            state="1000",
            last_changed=start + timedelta(minutes=minute),
        )
        for minute in range(0, 61, 5)
    ]

    sparse_buckets = module.LoadEstimator._states_to_half_hour_buckets(
        sparse, start, start + timedelta(hours=1), 1.0, "states"
    )
    dense_buckets = module.LoadEstimator._states_to_half_hour_buckets(
        dense, start, start + timedelta(hours=1), 1.0, "states"
    )

    assert [(b.start, round(b.mean_w, 6)) for b in sparse_buckets] == [
        (b.start, round(b.mean_w, 6)) for b in dense_buckets
    ]
    assert [b.energy_wh for b in sparse_buckets] == [500.0, 500.0]


def test_state_normalization_does_not_bridge_unavailable_gap(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    states = [
        SimpleNamespace(state="1000", last_changed=start),
        SimpleNamespace(
            state="unavailable",
            last_changed=start + timedelta(minutes=30),
        ),
        SimpleNamespace(state="1000", last_changed=start + timedelta(hours=1)),
        SimpleNamespace(
            state="1000",
            last_changed=start + timedelta(hours=1, minutes=30),
        ),
    ]

    buckets = module.LoadEstimator._states_to_half_hour_buckets(
        states,
        start,
        start + timedelta(hours=1, minutes=30),
        1.0,
        "states",
    )

    assert [bucket.start for bucket in buckets] == [
        start,
        start + timedelta(hours=1),
    ]
    assert [bucket.energy_wh for bucket in buckets] == [500.0, 500.0]


def test_baseline_confidence_counts_distinct_dates_not_updates(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 7, 18, 19, tzinfo=timezone.utc)
    same_saturday_updates = [
        (start - timedelta(days=7) + timedelta(minutes=minute), 1200.0)
        for minute in range(0, 30, 2)
    ]

    samples = estimator._distinct_date_samples(same_saturday_updates)

    assert len(samples) == 1


def test_recent_daytime_anomaly_does_not_scale_evening_slots(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    history = []

    # Prior Thursdays and Fridays establish the exact recent comparison slots.
    for days_ago in (8, 9, 15, 16, 22, 23, 29):
        day = start - timedelta(days=days_ago)
        for half_hour in range(48):
            history.append(
                (
                    day.replace(hour=0, minute=0) + timedelta(minutes=30 * half_hour),
                    500.0,
                )
            )

    # Recent evidence is extreme only around midday; there is no recent
    # evening evidence, so evening forecast slots must remain neutral.
    for days_ago in (1, 2):
        day = start - timedelta(days=days_ago)
        for half_hour in range(20, 29):
            history.append(
                (
                    day.replace(hour=0, minute=0) + timedelta(minutes=30 * half_hour),
                    5000.0,
                )
            )

    horizon_starts = [start + timedelta(minutes=5 * i) for i in range(24 * 12)]
    scales = estimator._recent_load_scales(history, start, horizon_starts)
    scale_19 = scales[int((19 - start.hour) * 12)]
    scale_20 = scales[int((20 - start.hour) * 12)]

    assert scale_19 == 1.0
    assert scale_20 == 1.0
    assert max(scales[:36]) > 1.0
    assert max(scales) <= 2.5


def test_sparse_recent_evidence_cannot_reach_the_scale_cap(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    recent = start - timedelta(days=1)
    history = [
        (recent - timedelta(days=7 * weeks), 1000.0)
        for weeks in (1, 2, 3)
    ]
    history.append((recent, 10_000.0))

    scales = estimator._recent_load_scales(history, start, [start])

    assert scales == [1.375]
    assert scales[0] < module.RECENT_LOAD_MAX_SCALE


def test_recent_scale_temperature_adjustment_is_applied_once(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
    history = []
    recent_samples = []

    for days_ago in (1, 2):
        recent = start - timedelta(days=days_ago)
        recent_samples.append(recent)
        history.extend(
            (recent - timedelta(days=7 * weeks), 1000.0)
            for weeks in (1, 2, 3)
        )
        # The 1.5x observation is fully explained by a 5 C temperature
        # deviation at alpha=0.1, so it must not create another regime scale.
        history.append((recent, 1500.0))

    bucket_temps = {
        (sample.weekday(), sample.hour, 0): 20.0
        for sample in recent_samples
    }
    scales = estimator._recent_load_scales(
        history,
        start,
        [start],
        historical_temps=[(sample, 25.0) for sample in recent_samples],
        bucket_temp_averages=bucket_temps,
        alpha=0.1,
    )

    assert scales == [1.0]


def test_four_saturday_replay_does_not_recreate_extreme_evening_forecast(monkeypatch):
    """Reduced replay of the live 5.86 kW evening forecast regression."""
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 7, 18, 17, tzinfo=timezone.utc)
    saturday_hourly_kw = {
        7: [1.812, 1.401, 2.638, 1.544, 0.857, 0.692],
        14: [1.241, 0.913, 0.286, 0.352, 0.373, 0.357],
        21: [1.215, 2.031, 2.149, 0.612, 0.286, 0.134],
        28: [0.244, 1.399, 0.528, 1.068, 0.638, 0.064],
    }
    history = []
    for days_ago, values in saturday_hourly_kw.items():
        saturday = start - timedelta(days=days_ago)
        for hour_offset, value_kw in enumerate(values):
            for minute in (0, 30):
                history.append(
                    (
                        saturday.replace(
                            hour=17 + hour_offset,
                            minute=minute,
                        ),
                        value_kw * 1000.0,
                    )
                )

    forecast = estimator._forecast_from_history(history, start, 6 * 12)

    assert forecast[2 * 12] < 3000.0  # 19:00 was 5.863 kW
    assert forecast[3 * 12] < 2500.0  # 20:00 was 4.442 kW
    assert forecast[5 * 12] < 1500.0  # 22:00 was 1.514 kW


def test_history_exact_bucket_uses_multiple_weeks(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 5, 11, tzinfo=timezone.utc)
    history = [
        (start - timedelta(days=7), 1000.0),
        (start - timedelta(days=14), 2000.0),
        (start - timedelta(days=21), 3000.0),
        (start - timedelta(days=28), 4000.0),
    ]

    forecast = estimator._forecast_from_history(history, start, 1)

    assert 1000.0 < forecast[0] < 4000.0


def test_history_recency_weights_recent_weeks_more(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 5, 11, tzinfo=timezone.utc)
    history = [
        (start - timedelta(days=7), 1000.0),
        (start - timedelta(days=14), 3000.0),
    ]

    forecast = estimator._forecast_from_history(history, start, 1)

    assert 1000.0 < forecast[0] < 2000.0


def test_recent_load_regime_scales_forecast_up_for_winter_step_change(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)

    history = []
    for half_hour_offset in range(30 * 48, 144, -1):
        history.append((start - timedelta(minutes=30 * half_hour_offset), 500.0))
    for half_hour_offset in range(96, 0, -1):
        history.append((start - timedelta(minutes=30 * half_hour_offset), 1500.0))

    forecast = estimator._forecast_from_history(history, start, 12)

    assert min(forecast) >= 1199.0


def test_recent_load_regime_ignores_short_spike(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)

    history = []
    for hour_offset in range(30 * 24, 6, -1):
        history.append((start - timedelta(hours=hour_offset), 500.0))
    for hour_offset in range(6, 0, -1):
        history.append((start - timedelta(hours=hour_offset), 1500.0))

    forecast = estimator._forecast_from_history(history, start, 12)

    assert max(forecast) < 900.0


def test_recent_load_regime_ignores_short_ev_charging_spike(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)

    history = []
    for hour_offset in range(30 * 24, 48, -1):
        history.append((start - timedelta(hours=hour_offset), 500.0))
    for hour_offset in range(48, 0, -1):
        value = 13_000.0 if 24 >= hour_offset > 21 else 500.0
        history.append((start - timedelta(hours=hour_offset), value))

    forecast = estimator._forecast_from_history(history, start, 12)

    assert max(forecast) < 900.0


def test_active_away_mode_scales_forecast_to_current_low_load(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)
    estimator.away_enabled_at = start - timedelta(days=2)

    history = []
    for hour_offset in range(30 * 24, 48, -1):
        history.append((start - timedelta(hours=hour_offset), 2000.0))
    for hour_offset in range(48, 0, -1):
        history.append((start - timedelta(hours=hour_offset), 300.0))

    forecast = estimator._forecast_from_history(history, start, 12)

    assert max(forecast) < 700.0


def _replay_away_forecast(monkeypatch, *, days_away, start_hour=20, omit_hours=(), local_offset=0):
    module = _load_estimator_module(monkeypatch)
    zone = timezone(timedelta(hours=local_offset))
    monkeypatch.setattr(module.dt_util, "as_local", lambda when: when.astimezone(zone))
    start = datetime(2026, 6, 2, start_hour, tzinfo=zone).astimezone(timezone.utc)
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: start)
    departure = start - timedelta(days=days_away)
    history = []
    for slot in range(30 * 48, 0, -1):
        stamp = start - timedelta(minutes=30 * slot)
        hour = stamp.astimezone(zone).hour
        if stamp >= departure and hour in omit_hours:
            continue
        power = 300.0 if stamp >= departure or hour < 6 or hour >= 23 else 1500.0
        history.append((stamp, power))

    estimator = _away_history_estimator(module, monkeypatch, start, departure, history)
    forecast = _run(estimator.get_forecast(24, start))
    assert estimator._history_diagnostics["history_source"] == "states"
    assert estimator._history_diagnostics["cooling"]["status"] == "away"
    assert estimator.request_history_refresh().history == history
    return forecast, estimator._recent_load_diagnostics


def _away_history_estimator(module, monkeypatch, start, departure, history, *, interval=30):
    async def executor(fn):
        return fn()

    estimator = module.LoadEstimator(SimpleNamespace(async_add_executor_job=executor), "sensor.load", interval_minutes=interval)
    estimator.away_enabled_at = departure
    estimator.cooling = SimpleNamespace(status=lambda status: {"mode": "on", "status": status})
    history_source = estimator._history_source()
    component = {stamp: value / 2 for stamp, value in history}
    snapshot = module._LoadHistorySnapshot(
        generation=estimator._history_generation, source=history_source, as_of=start,
        history=list(history), diagnostics={"history_source": "states"}, historical_temps=[],
        bucket_temp_avgs=None, alpha=None, cooling_data=(component,),
    )
    monkeypatch.setattr(estimator, "request_history_refresh", lambda: snapshot)
    return estimator


@pytest.mark.parametrize("days_away,offset", [(2, 0), (10, 9.5), (20, 0), (40, 0)])
def test_active_away_mode_uses_occupied_baseline_once_and_keeps_overnight_load(monkeypatch, days_away, offset):
    forecast, diagnostics = _replay_away_forecast(monkeypatch, days_away=days_away, local_offset=offset)
    assert forecast[8:20] == pytest.approx([300.0] * 12)  # 00:00–06:00 local
    assert forecast == pytest.approx([300.0] * 48)
    assert diagnostics["observed_slot_count"] == (48 if days_away < 30 else 0)


def test_active_away_mode_leaves_unobserved_hours_at_occupied_load(monkeypatch):
    forecast, diagnostics = _replay_away_forecast(monkeypatch, days_away=14 / 24, start_hour=21)
    assert forecast[2] == pytest.approx(1500.0)   # 22:00, not observed while away.
    assert forecast[36] == pytest.approx(300.0)   # 15:00 was observed while away.
    assert diagnostics["observed_slot_count"] == 28


def test_active_away_mode_does_not_treat_sparse_samples_as_hours_of_coverage(monkeypatch):
    forecast, diagnostics = _replay_away_forecast(
        monkeypatch, days_away=2, omit_hours=set(range(24)) - {1, 15},
    )
    assert forecast[38] == pytest.approx(1500.0)  # 15:00 has two samples per day, not a 12h profile.
    assert diagnostics["observed_slot_count"] == 0


def test_active_away_profile_excludes_departure_and_unfinished_forecast_buckets(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=30)
    start = datetime(2026, 6, 2, 20, 25, tzinfo=timezone.utc)
    departure = start - timedelta(days=2)
    estimator.away_enabled_at = departure
    edge = timedelta(minutes=25)
    history = []
    for slot in range(30 * 48, 0, -1):
        stamp = start - edge - timedelta(minutes=30 * slot)
        history.append((stamp, 1500.0 if stamp < departure else 300.0))
    # Recorder accepts a 25-minute current bucket, but neither this partial
    # measurement nor the departure-straddling bucket should train the split.
    unfinished = start - edge
    history.append((unfinished, 30_000.0))
    occupied, scales = estimator._active_away_profile(history, start)
    assert occupied[-1][0] == departure - edge - timedelta(minutes=30)
    assert scales[unfinished.hour * 2] == pytest.approx(0.2)


@pytest.mark.parametrize("month,day,clock_slots", [(4, 5, 22), (10, 4, 24)], ids=["fall", "spring"])
@pytest.mark.parametrize("evidence", ["complete", "unfinished", "unmatched"])
def test_away_dst_calibration_counts_only_complete_matched_instants(monkeypatch, caplog, month, day, clock_slots, evidence):
    module = _load_estimator_module(monkeypatch)
    zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(module.dt_util, "as_local", lambda when: when.astimezone(zone))
    end = datetime(2026, month, day, 8, tzinfo=zone).astimezone(timezone.utc)
    start = (end - timedelta(minutes=5 if evidence == "unfinished" else 0)).astimezone(zone)
    departure = end - timedelta(hours=12)
    monkeypatch.setattr(module.dt_util, "now", lambda: start)
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: start.astimezone(timezone.utc))
    history = []
    for slot in range(30 * 48, 0, -1):
        stamp = end - timedelta(minutes=30 * slot)
        local = stamp.astimezone(zone)
        if evidence == "unmatched" and stamp < departure and (local.hour, local.minute) == (6, 30):
            continue
        # Wall times are intentionally used in the input so both folds must
        # survive UTC deduplication even when local datetime equality collapses them.
        history.append((local, 1500.0 if stamp < departure else 300.0))
    estimator = _away_history_estimator(module, monkeypatch, start, departure, history, interval=5)
    with caplog.at_level("INFO"):
        forecast = _run(estimator.get_forecast(24))
    assert estimator._history_diagnostics["history_source"] == "states"
    assert estimator.request_history_refresh().history == history
    diagnostics = estimator._recent_load_diagnostics
    if evidence != "complete":
        assert forecast == pytest.approx([1500.0] * 288)
        assert diagnostics["observed_slot_count"] == 0
        assert "Away mode load adjustment" not in caplog.text
        return

    assert "matched=12.0h" in caplog.text
    assert diagnostics["observed_slot_count"] == clock_slots
    assert forecast[210] == pytest.approx(300.0)  # Next 01:30 was measured on both transitions.
    assert forecast[219] == pytest.approx(1500.0 if month == 10 else 300.0)  # Next 02:15.


@pytest.mark.parametrize("month,day,expected_twos", [(4, 5, 4), (10, 4, 0)], ids=["fall", "spring"])
def test_away_dst_horizon_keeps_optimizer_elapsed_slots(monkeypatch, month, day, expected_twos):
    module = _load_estimator_module(monkeypatch)
    zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(module.dt_util, "as_local", lambda when: when.astimezone(zone))
    start = datetime(2026, month, day, tzinfo=zone)
    instant = start.astimezone(timezone.utc)
    departure = instant - timedelta(days=1)
    monkeypatch.setattr(module.dt_util, "now", lambda: start)
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: instant)
    history = []
    for slot in range(30 * 48, 0, -1):
        stamp = instant - timedelta(minutes=30 * slot)
        history.append((stamp, 1500.0 if stamp < departure else 300.0))
    estimator = _away_history_estimator(module, monkeypatch, start, departure, history)
    original = estimator._history_bucket_forecast
    seen = []

    def observe(pattern, samples, dow, hour, half_hour, reference, *args):
        utc = reference.astimezone(timezone.utc)
        if utc >= instant:
            seen.append((utc, hour, half_hour, reference.astimezone(zone).fold))
        return original(pattern, samples, dow, hour, half_hour, reference, *args)

    monkeypatch.setattr(estimator, "_history_bucket_forecast", observe)
    forecast = _run(estimator.get_forecast(5))
    # The optimizer's _interval_timestamps also steps in UTC, then renders local time.
    expected = []
    for slot in range(10):
        utc = instant + timedelta(minutes=30 * slot)
        local = utc.astimezone(zone)
        expected.append((utc, local.hour, local.minute // 30, local.fold))
    assert seen == expected
    assert sum(hour == 2 for _, hour, _, _ in seen) == expected_twos
    assert forecast == pytest.approx([300.0] * 10)


def test_history_outlier_does_not_dominate_bucket(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 5, 11, tzinfo=timezone.utc)
    history = [
        (start - timedelta(days=7), 1000.0),
        (start - timedelta(days=14), 1000.0),
        (start - timedelta(days=21), 1000.0),
        (start - timedelta(days=28), 10000.0),
    ]

    forecast = estimator._forecast_from_history(history, start, 1)

    assert round(forecast[0], 6) == 1000.0


def test_lone_exact_bucket_blends_with_same_day_type(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)
    start = datetime(2026, 5, 11, tzinfo=timezone.utc)
    monday = start - timedelta(days=7)
    history = [(monday, 1000.0)]
    for day_offset in range(1, 5):
        history.append((monday + timedelta(days=day_offset), 2000.0))

    forecast = estimator._forecast_from_history(history, start, 1)

    assert forecast[0] == 1400.0


def test_history_fallback_prefers_same_day_type_for_missing_dow(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    estimator = module.LoadEstimator(SimpleNamespace(), "sensor.load", interval_minutes=5)

    history = []
    monday = datetime(2026, 5, 4, tzinfo=timezone.utc)
    saturday = datetime(2026, 5, 9, tzinfo=timezone.utc)

    # No Sunday or future Monday buckets are present. Weekday history is low,
    # weekend history is high, so missing days should not collapse to one
    # identical "same time any day" profile.
    for day_offset in range(1, 5):
        day = monday + timedelta(days=day_offset)
        for half_hour in range(48):
            history.append((day + timedelta(minutes=30 * half_hour), 500.0))

    for half_hour in range(48):
        history.append((saturday + timedelta(minutes=30 * half_hour), 2000.0))

    forecast = estimator._forecast_from_history(
        history,
        datetime(2026, 5, 10, tzinfo=timezone.utc),
        576,
    )

    sunday_kwh = sum(forecast[:288]) / 1000 / 12
    monday_kwh = sum(forecast[288:576]) / 1000 / 12

    assert sunday_kwh > monday_kwh * 2
    assert abs(sunday_kwh - 48) < 0.1
    assert abs(monday_kwh - 12) < 0.1


def test_away_window_is_excluded_from_30_day_history(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    calls = {}
    before_away = SimpleNamespace(
        state="1000",
        last_changed=datetime(2026, 5, 4, tzinfo=timezone.utc),
    )
    during_away = SimpleNamespace(
        state="9000",
        last_changed=datetime(2026, 5, 6, tzinfo=timezone.utc),
    )
    after_away = SimpleNamespace(
        state="1200",
        last_changed=datetime(2026, 5, 8, tzinfo=timezone.utc),
    )

    _install_fake_recorder(
        monkeypatch,
        {"sensor.load": [before_away, during_away, after_away]},
        calls,
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)
    estimator.away_enabled_at = datetime(2026, 5, 5, tzinfo=timezone.utc)
    estimator.away_disabled_at = datetime(2026, 5, 7, tzinfo=timezone.utc)

    history = _run(estimator._get_load_history())

    assert calls["start_time"] == now - timedelta(days=32)
    assert history
    assert all(
        not (estimator.away_enabled_at <= timestamp < estimator.away_disabled_at)
        for timestamp, _ in history
    )
    assert dict(history)[before_away.last_changed] == 1000.0
    assert dict(history)[estimator.away_disabled_at] == 9000.0
    assert dict(history)[after_away.last_changed] == 1200.0


def test_ev_charger_power_subtracted_from_load_history(monkeypatch):
    """Configured EV charger power is removed from the load history so recurring
    EV charging embedded in the whole-home sensor is not double-counted against
    the planned-EV overlay."""
    module = _load_estimator_module(monkeypatch)
    calls = {}
    load_states = [
        SimpleNamespace(state="500", last_changed=datetime(2026, 5, 5, tzinfo=timezone.utc)),
        SimpleNamespace(state="7500", last_changed=datetime(2026, 5, 6, tzinfo=timezone.utc)),
        SimpleNamespace(state="7500", last_changed=datetime(2026, 5, 7, tzinfo=timezone.utc)),
        SimpleNamespace(state="500", last_changed=datetime(2026, 5, 8, tzinfo=timezone.utc)),
    ]
    ev_states = [
        SimpleNamespace(state="7000", last_changed=datetime(2026, 5, 6, tzinfo=timezone.utc)),
        SimpleNamespace(state="0", last_changed=datetime(2026, 5, 8, tzinfo=timezone.utc)),
    ]
    _install_fake_recorder(
        monkeypatch,
        {"sensor.load": load_states, "sensor.ev_power": ev_states},
        calls,
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)
    estimator.ev_power_entity_ids = ["sensor.ev_power"]

    history = _run(estimator._get_load_history())

    assert history
    assert all(round(value, 6) == 500.0 for _, value in history)


def test_ev_subtraction_noop_without_configured_entity(monkeypatch):
    """No EV entity configured -> load history is unchanged (zero regression)."""
    module = _load_estimator_module(monkeypatch)
    calls = {}
    load_states = [
        SimpleNamespace(state="7500", last_changed=datetime(2026, 5, 6, tzinfo=timezone.utc)),
        SimpleNamespace(state="500", last_changed=datetime(2026, 5, 8, tzinfo=timezone.utc)),
    ]
    _install_fake_recorder(monkeypatch, {"sensor.load": load_states}, calls)
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)

    history = _run(estimator._get_load_history())

    assert history
    history_map = dict(history)
    assert history_map[load_states[0].last_changed] == 7500.0
    assert history_map[load_states[1].last_changed] == 500.0


def test_active_away_mode_records_departure_without_excluding_history(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    calls = {}
    during_away = SimpleNamespace(
        state="9000",
        last_changed=datetime(2026, 5, 8, tzinfo=timezone.utc),
    )

    _install_fake_recorder(
        monkeypatch,
        {"sensor.load": [during_away]},
        calls,
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_fake_executor,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)
    estimator.away_enabled_at = datetime(2026, 5, 7, tzinfo=timezone.utc)
    estimator.away_disabled_at = None

    history = _run(estimator._get_load_history())

    assert calls["start_time"] == now - timedelta(days=30)
    assert len(history) == 48
    assert history[0] == (during_away.last_changed, 9000.0)
    assert all(value == 9000.0 for _, value in history)


def test_open_meteo_hass_data_watts_are_expanded_to_optimizer_slots(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    watts = {
        start.isoformat(): 1000,
        (start + timedelta(minutes=15)).isoformat(): 2000,
        (start + timedelta(minutes=30)).isoformat(): 0,
    }
    hass = SimpleNamespace(
        data={
            "open_meteo_solar_forecast": {
                "entry-1": SimpleNamespace(data=SimpleNamespace(watts=watts)),
            }
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=5)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [
        1000.0,
        1000.0,
        1000.0,
        2000.0,
        2000.0,
        2000.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


def test_open_meteo_zero_fills_after_last_forecast_point(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    watts = {
        start.isoformat(): 1000,
        (start + timedelta(minutes=5)).isoformat(): 2000,
    }
    hass = SimpleNamespace(
        data={
            "open_meteo_solar_forecast": {
                "entry-1": SimpleNamespace(data=SimpleNamespace(watts=watts)),
            }
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=5)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    # Past the last forecast point (start+5min), Open-Meteo should zero-fill
    # like Solcast does rather than carrying the last point's value forward
    # for the rest of the horizon.
    assert forecast[0] == 1000.0
    assert forecast[1] == 2000.0
    assert forecast[2] == 0.0
    assert forecast[-1] == 0.0


def test_open_meteo_multiple_entries_are_summed(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    hass = SimpleNamespace(
        data={
            "open_meteo_solar_forecast": {
                "north": SimpleNamespace(data=SimpleNamespace(watts={start: 1000})),
                "west": SimpleNamespace(data=SimpleNamespace(watts={start: 500})),
            }
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=5)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    # Entries are summed at the shared timestamp (1000 + 500); past that
    # single forecast point Open-Meteo zero-fills rather than carrying the
    # summed value forward for the rest of the horizon.
    assert forecast == [1500.0] + [0.0] * 11


def test_solar_forecast_default_prefers_solcast_when_both_providers_have_data(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="12",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 2.0},
            ],
        },
    )
    hass = SimpleNamespace(
        data={
            "open_meteo_solar_forecast": {
                "entry-1": SimpleNamespace(data=SimpleNamespace(watts={start: 1000})),
            }
        },
        states=_FakeStates([solcast_state], {
            "sensor.solcast_pv_forecast_forecast_today": solcast_state,
        }),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [2000.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_volcast_five_minute_power_is_aligned_without_smearing(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    state = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_today",
        state="18.0",
        attributes={
            "detailedHourly": [
                {
                    "period_start": start.isoformat(),
                    "power_kw": 1.0,
                    "energy_kwh": 1.0,
                },
            ],
            "detailedForecast": [
                {
                    "period_start": start.isoformat(),
                    "power_w": 3600,
                    "energy_wh": 300,
                },
                {
                    "period_start": (start + timedelta(minutes=5)).isoformat(),
                    "power_w": 1800,
                    "energy_wh": 150,
                },
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates([state], {state.entity_id: state}),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=5,
        provider_preference="volcast",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [3600.0, 1800.0] + [1000.0] * 10
    assert forecaster.last_forecast_source == "volcast"


def test_volcast_hourly_sensors_cover_late_day_rolling_horizon(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 27, 23, 30, tzinfo=timezone.utc)
    today = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_today",
        state="0.0",
        attributes={
            "detailedHourly": [
                {
                    "period_start": datetime(
                        2026, 7, 27, 23, 0, tzinfo=timezone.utc
                    ).isoformat(),
                    "power_kw": 0.0,
                    "energy_kwh": 0.0,
                },
            ],
        },
    )
    tomorrow = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_tomorrow",
        state="16.0",
        attributes={
            "detailedHourly": [
                {
                    "period_start": datetime(
                        2026, 7, 28, hour, tzinfo=timezone.utc
                    ).isoformat(),
                    "power_kw": 2.0 if hour == 12 else 0.0,
                    "energy_kwh": 2.0 if hour == 12 else 0.0,
                }
                for hour in range(24)
            ],
        },
    )
    day_three = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_day_3",
        state="20.0",
        attributes={
            "detailedHourly": [
                {
                    "period_start": datetime(
                        2026, 7, 29, hour, tzinfo=timezone.utc
                    ).isoformat(),
                    "power_kw": 3.0 if hour == 12 else 0.0,
                    "energy_kwh": 3.0 if hour == 12 else 0.0,
                }
                for hour in range(24)
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates(
            [today, tomorrow, day_three],
            {
                today.entity_id: today,
                tomorrow.entity_id: tomorrow,
                day_three.entity_id: day_three,
            },
        ),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=30,
        provider_preference="volcast",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=48, start_time=start))

    assert forecast[25:27] == [2000.0, 2000.0]
    assert forecast[73:75] == [3000.0, 3000.0]
    assert forecaster.last_forecast_source == "volcast"


def test_partial_volcast_horizon_falls_back_to_solcast(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    volcast = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_today",
        state="0",
        attributes={
            "detailedHourly": [
                {
                    "period_start": start.isoformat(),
                    "power_kw": 0.0,
                    "energy_kwh": 0.0,
                },
            ],
        },
    )
    solcast = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="10",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 1.5},
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates(
            [volcast, solcast],
            {
                volcast.entity_id: volcast,
                solcast.entity_id: solcast,
            },
        ),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=30,
        provider_preference="volcast",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=48, start_time=start))

    assert forecast[0] == 1500.0
    assert forecaster.last_forecast_source == "solcast"


def test_volcast_current_zero_hour_is_available_but_stale_data_is_not(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)

    def _forecast_for(period_start):
        state = SimpleNamespace(
            entity_id="sensor.volcast_energy_forecast_today",
            state="0",
            attributes={
                "detailedHourly": [
                    {
                        "period_start": period_start.isoformat(),
                        "power_kw": 0.0,
                        "energy_kwh": 0.0,
                    },
                ],
            },
        )
        hass = SimpleNamespace(
            data={},
            states=_FakeStates([state], {state.entity_id: state}),
        )
        forecaster = module.SolcastForecaster(
            hass,
            interval_minutes=30,
            provider_preference="volcast",
        )
        forecast = _run(
            forecaster.get_forecast(horizon_hours=1, start_time=start)
        )
        return forecaster, forecast

    current_forecaster, current = _forecast_for(start)
    stale_forecaster, stale = _forecast_for(start - timedelta(days=1))

    assert current == [0.0, 0.0]
    assert current_forecaster.last_forecast_source == "volcast"
    assert stale == [0.0, 0.0]
    assert stale_forecaster.last_forecast_source is None


def test_volcast_timezone_alignment_does_not_double_count_duplicate_view(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    local_tz = timezone(timedelta(hours=10))
    start = datetime(2026, 7, 27, 10, 0, tzinfo=local_tz)
    utc_period_start = datetime(2026, 7, 27, 0, 0, tzinfo=timezone.utc)

    def _state(entity_id, power_kw):
        return SimpleNamespace(
            entity_id=entity_id,
            state="12",
            attributes={
                "detailedHourly": [
                    {
                        "period_start": utc_period_start.isoformat(),
                        "power_kw": power_kw,
                        "energy_kwh": power_kw,
                    },
                ],
            },
        )

    primary = _state("sensor.volcast_energy_forecast_today", 2.0)
    duplicate = _state("sensor.backup_volcast_forecast", 5.0)
    hass = SimpleNamespace(
        data={},
        states=_FakeStates(
            [duplicate, primary],
            {primary.entity_id: primary},
        ),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=30,
        provider_preference="volcast",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [2000.0, 2000.0]
    assert forecaster.last_forecast_source == "volcast"


def test_volcast_preference_falls_back_without_changing_existing_default(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc)
    solcast = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="10",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 1.5},
            ],
        },
    )
    volcast = SimpleNamespace(
        entity_id="sensor.volcast_energy_forecast_today",
        state="18",
        attributes={
            "detailedHourly": [
                {
                    "period_start": start.isoformat(),
                    "power_kw": 2.5,
                    "energy_kwh": 2.5,
                },
            ],
        },
    )

    volcast_preferred = module.SolcastForecaster(
        SimpleNamespace(
            data={},
            states=_FakeStates(
                [solcast],
                {solcast.entity_id: solcast},
            ),
        ),
        interval_minutes=30,
        provider_preference="volcast",
    )
    default_provider = module.SolcastForecaster(
        SimpleNamespace(
            data={},
            states=_FakeStates(
                [volcast],
                {volcast.entity_id: volcast},
            ),
        ),
        interval_minutes=30,
    )

    fallback = _run(
        volcast_preferred.get_forecast(horizon_hours=1, start_time=start)
    )
    unchanged_default = _run(
        default_provider.get_forecast(horizon_hours=1, start_time=start)
    )

    assert fallback == [1500.0, 0.0]
    assert volcast_preferred.last_forecast_source == "solcast"
    assert unchanged_default == [0.0, 0.0]
    assert default_provider.last_forecast_source is None


def test_solar_forecast_open_meteo_preference_wins_when_both_providers_have_data(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="12",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 2.0},
            ],
        },
    )
    hass = SimpleNamespace(
        data={
            "open_meteo_solar_forecast": {
                "entry-1": SimpleNamespace(data=SimpleNamespace(watts={start: 1000})),
            }
        },
        states=_FakeStates([solcast_state], {
            "sensor.solcast_pv_forecast_forecast_today": solcast_state,
        }),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=30,
        provider_preference="open_meteo",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    # Past the single forecast point, Open-Meteo zero-fills rather than
    # carrying the value forward for the rest of the horizon.
    assert forecast == [1000.0, 0.0]
    assert forecaster.last_forecast_source == "open_meteo"


def test_solar_forecast_preferred_provider_falls_back_when_unavailable(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="12",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 2.0},
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates([solcast_state], {
            "sensor.solcast_pv_forecast_forecast_today": solcast_state,
        }),
    )
    forecaster = module.SolcastForecaster(
        hass,
        interval_minutes=30,
        provider_preference="open_meteo",
    )

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [2000.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_sensor_scan_uses_renamed_detailed_forecast_entities(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_home_forecast_today",
        state="18.8",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 1.5},
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates([solcast_state]),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [1500.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_in_window_zero_sensor_remains_a_valid_provider(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="0",
        attributes={
            "detailedForecast": [
                {"period_start": start.isoformat(), "pv_estimate": 0.0},
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates(
            [solcast_state],
            {solcast_state.entity_id: solcast_state},
        ),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [0.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_stale_sensor_periods_are_not_reported_as_available(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    stale_start = start - timedelta(days=1)
    solcast_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="0",
        attributes={
            "detailedForecast": [
                {"period_start": stale_start.isoformat(), "pv_estimate": 2.0},
            ],
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates(
            [solcast_state],
            {solcast_state.entity_id: solcast_state},
        ),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [0.0, 0.0]
    assert forecaster.last_forecast_source is None


def test_solcast_external_zero_forecast_remains_a_valid_provider(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    hass = SimpleNamespace(
        async_add_executor_job=_fake_executor,
        data={
            "solcast_solar": {
                "entry-1": SimpleNamespace(
                    data_forecasts=[
                        {"period_start": start.isoformat(), "pv_estimate": 0.0},
                    ],
                ),
            },
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [0.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_builtin_stale_periods_are_not_reported_as_available(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    stale_start = start - timedelta(days=1)
    hass = SimpleNamespace(
        data={
            "power_sync": {
                "entry-1": {
                    "solcast_coordinator": SimpleNamespace(
                        data={
                            "forecasts": [
                                {
                                    "period_start": stale_start.isoformat(),
                                    "pv_estimate": 2.0,
                                },
                            ],
                        },
                    ),
                },
            },
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [0.0, 0.0]
    assert forecaster.last_forecast_source is None


def test_solcast_horizon_coverage_uses_half_open_boundaries(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    forecaster = module.SolcastForecaster(
        SimpleNamespace(data={}, states=_FakeStates()),
        interval_minutes=30,
    )

    ending_at_start = forecaster._parse_solcast_data(
        [{"period_end": start.isoformat(), "pv_estimate": 1.0}],
        start,
        2,
    )
    starting_at_end = forecaster._parse_solcast_data(
        [
            {
                "period_start": (start + timedelta(hours=1)).isoformat(),
                "pv_estimate": 1.0,
            },
        ],
        start,
        2,
    )

    assert ending_at_start == []
    assert starting_at_end == []


def test_solcast_horizon_coverage_normalizes_non_utc_offsets(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    local_tz = timezone(timedelta(hours=10))
    start = datetime(2026, 5, 9, 10, 0, tzinfo=local_tz)
    forecaster = module.SolcastForecaster(
        SimpleNamespace(data={}, states=_FakeStates()),
        interval_minutes=30,
    )

    forecast = forecaster._parse_solcast_data(
        [
            {
                "period_start": datetime(
                    2026, 5, 9, 0, 0, tzinfo=timezone.utc
                ).isoformat(),
                "pv_estimate": 1.0,
            },
        ],
        start,
        2,
    )

    assert forecast == [1000.0, 0.0]


def test_solcast_external_async_forecast_list_is_awaited(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)

    class AsyncSolcastApi:
        async def get_forecast_list(self):
            return [
                {
                    "period_start": start.isoformat(),
                    "pv_estimate": 2.5,
                },
            ]

    hass = SimpleNamespace(
        data={
            "solcast_solar": {
                "entry-1": SimpleNamespace(solcast=AsyncSolcastApi()),
            },
        },
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast == [2500.0, 0.0]
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_prefers_full_integration_forecast_over_two_daily_sensors(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 17, 23, 55, tzinfo=timezone.utc)
    today_noon = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)
    tomorrow_noon = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
    day_three_noon = datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc)

    today_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="0",
        attributes={
            "detailedForecast": [
                {"period_start": today_noon.isoformat(), "pv_estimate": 1.0},
            ],
        },
    )
    tomorrow_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_tomorrow",
        state="10",
        attributes={
            "detailedForecast": [
                {"period_start": tomorrow_noon.isoformat(), "pv_estimate": 1.0},
            ],
        },
    )
    solcast_api = SimpleNamespace(
        data_forecasts=[
            {"period_start": tomorrow_noon, "pv_estimate": 1.0},
            {"period_start": day_three_noon, "pv_estimate": 2.0},
        ],
    )
    hass = SimpleNamespace(
        async_add_executor_job=_fake_executor,
        data={"solcast_solar": {"solcast": solcast_api}},
        states=_FakeStates(
            [today_state, tomorrow_state],
            {
                today_state.entity_id: today_state,
                tomorrow_state.entity_id: tomorrow_state,
            },
        ),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=48, start_time=start))

    assert forecast[25] == 1000.0
    assert forecast[73] == 2000.0
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_prefers_nested_full_cache_over_partial_coordinator_data(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 17, 23, 55, tzinfo=timezone.utc)
    tomorrow_noon = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
    day_three_noon = datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc)
    tomorrow_period = {
        "period_start": tomorrow_noon,
        "pv_estimate": 1.0,
    }
    coordinator = SimpleNamespace(
        data={"detailedForecast": [tomorrow_period]},
        solcast=SimpleNamespace(
            data_forecasts=[
                tomorrow_period,
                {"period_start": day_three_noon, "pv_estimate": 2.0},
            ],
        ),
    )
    hass = SimpleNamespace(
        async_add_executor_job=_fake_executor,
        data={"solcast_solar": {"entry-1": coordinator}},
        states=_FakeStates(),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=48, start_time=start))

    assert forecast[25] == 1000.0
    assert forecast[73] == 2000.0
    assert forecaster.last_forecast_source == "solcast"


def test_solcast_prefers_v46_runtime_cache_over_partial_daily_sensors(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 7, 17, 23, 55, tzinfo=timezone.utc)
    tomorrow_noon = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
    day_three_noon = datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc)
    today_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_today",
        state="0",
        attributes={"detailedForecast": []},
    )
    tomorrow_state = SimpleNamespace(
        entity_id="sensor.solcast_pv_forecast_forecast_tomorrow",
        state="10",
        attributes={
            "detailedForecast": [
                {"period_start": tomorrow_noon.isoformat(), "pv_estimate": 1.0},
            ],
        },
    )
    solcast_api = SimpleNamespace(
        data_forecasts=[
            {"period_start": tomorrow_noon, "pv_estimate": 1.0},
            {"period_start": day_three_noon, "pv_estimate": 2.0},
        ],
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            coordinator=SimpleNamespace(solcast=solcast_api),
        ),
    )
    hass = SimpleNamespace(
        async_add_executor_job=_fake_executor,
        data={},
        config_entries=SimpleNamespace(async_entries=lambda domain: [entry]),
        states=_FakeStates(
            [today_state, tomorrow_state],
            {
                today_state.entity_id: today_state,
                tomorrow_state.entity_id: tomorrow_state,
            },
        ),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=30)

    forecast = _run(forecaster.get_forecast(horizon_hours=48, start_time=start))

    assert forecast[25] == 1000.0
    assert forecast[73] == 2000.0
    assert forecaster.last_forecast_source == "solcast"


def test_solar_forecast_invalid_provider_normalizes_to_solcast(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    forecaster = module.SolcastForecaster(
        SimpleNamespace(data={}, states=_FakeStates()),
        provider_preference="invalid",
    )

    assert forecaster.provider_preference == "solcast"


@pytest.mark.parametrize("storage", ["runtime", "legacy"])
@pytest.mark.parametrize("cache_type", [list, tuple])
def test_solcast_cached_parse_preserves_loop_progress_and_snapshot(
    monkeypatch, storage, cache_type,
):
    """A slow full-cache parse must not delay unrelated HA callbacks."""
    import asyncio
    import threading

    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 11, 6, 11, 50, tzinfo=timezone.utc)
    cached = [
        {"period_start": start, "pv_estimate": 2.0, "pv_estimate10": 1.0},
        {"period_start": start + timedelta(hours=36),
         "pv_estimate": 4.0, "pv_estimate10": 3.0},
    ]
    progress = []
    cache_threads = []

    async def scenario():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()

        class SolcastApi:
            @property
            def data_forecasts(self):
                cache_threads.append(threading.get_ident())
                return cache_type(cached)

        api = SolcastApi()

        async def executor(func, *args):
            # A provider update after dispatch must not change this solve's
            # snapshot, including the dictionaries inside the cache list.
            cached[0]["pv_estimate10"] = 99.0
            cached.clear()
            return await asyncio.to_thread(func, *args)

        hass = SimpleNamespace(
            data={"solcast_solar": {"entry": api}} if storage == "legacy" else {},
            config_entries=SimpleNamespace(async_entries=lambda domain: [
                SimpleNamespace(runtime_data=SimpleNamespace(
                    coordinator=SimpleNamespace(solcast=api),
                )),
            ] if storage == "runtime" and domain == "solcast_solar" else []),
            states=_FakeStates(), async_add_executor_job=executor,
        )
        forecaster = module.SolcastForecaster(
            hass, interval_minutes=5, estimate_type="estimate10",
        )
        original = forecaster._parse_detailed_forecast

        def parse_while_callback_is_pending(*args):
            callback_ran = threading.Event()
            loop.call_soon_threadsafe(callback_ran.set)
            progress.append(callback_ran.wait(1.0))
            return original(*args)

        monkeypatch.setattr(
            forecaster, "_parse_detailed_forecast", parse_while_callback_is_pending,
        )
        forecast = await forecaster.get_forecast(48, start)

        assert progress == [True], "forecast parsing prevented an unrelated HA callback"
        assert cache_threads == [loop_thread], "provider access must stay on HA's loop"
        assert len(forecast) == 576
        assert forecast[:6] == [1000.0] * 6
        assert forecast[432:438] == [3000.0] * 6
        assert sum(forecast) == 24000.0
        assert forecaster.last_forecast_source == "solcast"

    asyncio.run(scenario())


def test_open_meteo_sensor_watts_attributes_are_used_without_hass_data(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    state = SimpleNamespace(
        entity_id="sensor.roof_energy_production_today",
        state="12000",
        attributes={
            "watts": {
                start.isoformat(): 800,
                (start + timedelta(minutes=15)).isoformat(): 1200,
            }
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates([state]),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=5)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast[:6] == [800.0, 800.0, 800.0, 1200.0, 0.0, 0.0]


def test_open_meteo_renamed_sensor_watts_attributes_are_used(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    state = SimpleNamespace(
        entity_id="sensor.my_rooftop_forecast",
        state="12000",
        attributes={
            "watts": {
                start.isoformat(): 700,
                (start + timedelta(minutes=15)).isoformat(): 900,
            }
        },
    )
    hass = SimpleNamespace(
        data={},
        states=_FakeStates([state]),
    )
    forecaster = module.SolcastForecaster(hass, interval_minutes=5)

    forecast = _run(forecaster.get_forecast(horizon_hours=1, start_time=start))

    assert forecast[:6] == [700.0, 700.0, 700.0, 900.0, 0.0, 0.0]


class _FakeStates:
    def __init__(self, states=None, state_map=None):
        self._states = states or []
        self._state_map = state_map or {}

    def get(self, entity_id):
        return self._state_map.get(entity_id)

    def async_all(self, domain=None):
        if domain is None:
            return self._states
        return [
            state
            for state in self._states
            if getattr(state, "entity_id", "").startswith(f"{domain}.")
        ]


def _install_fake_recorder(monkeypatch, history, calls, statistics=None):
    components_module = types.ModuleType("homeassistant.components")
    recorder_module = types.ModuleType("homeassistant.components.recorder")
    recorder_history_module = types.ModuleType("homeassistant.components.recorder.history")
    recorder_statistics_module = types.ModuleType(
        "homeassistant.components.recorder.statistics"
    )
    def history_marker(hass, start_time, end_time=None, entity_ids=None, filters=None,
                       include_start_time_state=True, significant_changes_only=True):
        calls.update(start_time=start_time, end_time=end_time, entity_ids=entity_ids,
                     include_start_time_state=include_start_time_state,
                     significant_changes_only=significant_changes_only)
        return history

    statistics_marker = object()

    class FakeRecorder:
        async def async_add_executor_job(self, func, *args):
            if func is history_marker:
                return func(*args)
            if isinstance(func, functools.partial) and func.func is history_marker:
                return func(*args)
            if func is statistics_marker:
                (
                    hass,
                    start_time,
                    end_time,
                    statistic_ids,
                    period,
                    units,
                    types_requested,
                ) = args
                calls["statistics_start_time"] = start_time
                calls["statistics_end_time"] = end_time
                calls["statistic_ids"] = statistic_ids
                calls["statistics_period"] = period
                calls["statistics_types"] = types_requested
                return statistics or {}
            raise AssertionError(f"unexpected recorder function: {func!r}")

    recorder_module.get_instance = lambda hass: FakeRecorder()
    recorder_history_module.get_significant_states = history_marker
    recorder_statistics_module.statistics_during_period = statistics_marker

    monkeypatch.setitem(sys.modules, "homeassistant.components", components_module)
    monkeypatch.setitem(sys.modules, "homeassistant.components.recorder", recorder_module)
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.components.recorder.history",
        recorder_history_module,
    )
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.components.recorder.statistics",
        recorder_statistics_module,
    )


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def test_cold_forecast_does_not_wait_for_recorder_and_next_solve_uses_it(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    now = module.dt_util.utcnow()
    _install_fake_recorder(monkeypatch, {"sensor.load": [
        SimpleNamespace(state="4200", last_changed=now - timedelta(days=1)),
    ]}, {})
    recorder = sys.modules["homeassistant.components.recorder"]
    underlying = recorder.get_instance(None)
    history_marker = sys.modules["homeassistant.components.recorder.history"].get_significant_states

    async def run():
        release = asyncio.Event()
        started = asyncio.Event()
        tasks = []
        reads = []

        async def query(fn, *args):
            if fn is history_marker:
                reads.append(fn)
                started.set()
                await release.wait()
            return await underlying.async_add_executor_job(fn, *args)

        def spawn(coro, *, name):
            task = asyncio.create_task(coro, name=name)
            tasks.append(task)
            return task

        monkeypatch.setattr(recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=query))
        hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="500", attributes={"unit_of_measurement": "W"})),
            async_add_executor_job=_fake_executor,
            async_create_background_task=spawn,
        )
        estimator = module.LoadEstimator(hass, "sensor.load")
        cold = await asyncio.wait_for(estimator.get_forecast(horizon_hours=1), 0.25)
        await asyncio.wait_for(started.wait(), 0.25)
        assert cold == await estimator.get_forecast(horizon_hours=1)
        assert max(cold) < 1000
        assert len(reads) == len(tasks) == 1
        release.set()
        await tasks[0]
        warm = await estimator.get_forecast(horizon_hours=1)
        assert min(warm) > 4000
        assert len(reads) == 1

    _run(run())


async def _fake_executor(func, *args):
    """Run an executor-offloaded function inline (for mock hass in tests)."""
    return func(*args)


def test_stale_compatible_history_survives_failed_refresh_but_not_a_day(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    anchor = module.dt_util.utcnow()
    clock = [anchor]
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: clock[0])
    _install_fake_recorder(monkeypatch, {"sensor.load": [
        SimpleNamespace(state="4200", last_changed=anchor - timedelta(days=1)),
    ]}, {})
    recorder = sys.modules["homeassistant.components.recorder"]
    underlying = recorder.get_instance(None)

    async def run():
        fail = False
        block = asyncio.Event()
        calls = []

        async def query(fn, *args):
            if fail:
                calls.append(fn)
                await block.wait()
                raise OSError("Recorder unavailable")
            return await underlying.async_add_executor_job(fn, *args)

        monkeypatch.setattr(recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=query))
        estimator = module.LoadEstimator(SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="500", attributes={"unit_of_measurement": "W"})),
            async_add_executor_job=_fake_executor, async_create_background_task=asyncio.create_task,
        ), "sensor.load")
        estimator.request_history_refresh()
        await estimator._history_refresh_task
        clock[0] = anchor + timedelta(hours=8)
        fail = True
        warm = await asyncio.wait_for(estimator.get_forecast(1), 0.25)
        assert min(warm) > 4000
        assert estimator._history_diagnostics["snapshot_as_of"] == anchor.isoformat()
        block.set()
        await estimator._history_refresh_task
        assert len(calls) == 2
        assert min(await estimator.get_forecast(1)) > 4000
        assert len(calls) == 2  # Backoff prevents a new attempt on every solve.
        clock[0] = anchor + timedelta(hours=24)
        assert max(await estimator.get_forecast(1)) < 1000
        await estimator.async_stop_history_refresh()

    _run(run())


def test_away_change_discards_a_refresh_completed_under_previous_settings(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    now = module.dt_util.utcnow()
    _install_fake_recorder(monkeypatch, {"sensor.load": [
        SimpleNamespace(state="4200", last_changed=now - timedelta(days=1)),
    ]}, {})
    recorder = sys.modules["homeassistant.components.recorder"]
    underlying = recorder.get_instance(None)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def query(fn, *args):
            entered.set()
            await release.wait()
            return await underlying.async_add_executor_job(fn, *args)

        monkeypatch.setattr(recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=query))
        estimator = module.LoadEstimator(SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="500", attributes={"unit_of_measurement": "W"})),
            async_add_executor_job=_fake_executor, async_create_background_task=asyncio.create_task,
        ), "sensor.load")
        estimator.request_history_refresh()
        await asyncio.wait_for(entered.wait(), 0.25)
        old_task = estimator._history_refresh_task
        estimator.away_enabled_at = now
        estimator.invalidate_cache()
        assert max(await estimator.get_forecast(1)) < 1000
        assert estimator._history_refresh_task is old_task  # Do not pile up queries.
        release.set()
        await old_task
        assert max(await estimator.get_forecast(1)) < 1000
        await estimator._history_refresh_task
        assert min(await estimator.get_forecast(1)) > 4000

    _run(run())


def test_weather_history_reads_attribute_only_changes_at_their_update_time(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    changed, updated = start + timedelta(minutes=5), start + timedelta(minutes=35)
    primary = "weather.station"
    calls = {}
    _install_fake_recorder(monkeypatch, {primary: [
        SimpleNamespace(state="sunny", attributes={"temperature": 24},
                        last_changed=changed, last_updated=changed),
        SimpleNamespace(state="sunny", attributes={"temperature": 29},
                        last_changed=changed, last_updated=updated),
    ]}, calls)
    estimator = module.LoadEstimator(SimpleNamespace(), weather_entity_id=primary)
    assert _run(estimator._fetch_historical_temperatures(start, start + timedelta(hours=1))) == [
        (changed, 24), (updated, 29),
    ]
    assert calls["entity_ids"] == [primary]
    assert calls["include_start_time_state"] is True
    assert calls["significant_changes_only"] is False


@pytest.mark.parametrize("primary_result", ["daily-only", "hourly", "invalid", "error"])
def test_hourly_weather_fallback_does_not_replace_primary_observations(monkeypatch, primary_result):
    from zoneinfo import ZoneInfo

    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    local_zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(module.dt_util, "as_local", lambda ts: ts.astimezone(local_zone))
    monkeypatch.setattr(module.dt_util, "as_utc", lambda ts: (
        ts if ts.tzinfo else ts.replace(tzinfo=local_zone)
    ).astimezone(timezone.utc), raising=False)
    primary, fallback = "weather.station", "weather.forecast"
    calls = []
    forecast_row = {"datetime": now.isoformat(), "temperature": 26}

    async def service(domain, service, data, *, blocking, return_response):
        entity, kind = data["entity_id"], data["type"]
        calls.append((entity, kind))
        if entity == primary and primary_result == "error" and calls.count((primary, "hourly")) == 1:
            raise RuntimeError("weather temporarily unavailable")
        if entity == fallback:
            rows = [dict(forecast_row, datetime=now.astimezone(local_zone).replace(tzinfo=None).isoformat())]
        elif primary_result == "invalid":
            rows = [dict(forecast_row, temperature="NaN")]
        else:
            rows = [forecast_row]
        return {entity: {"forecast": rows}}

    hass = SimpleNamespace(states=_FakeStates(state_map={
        primary: SimpleNamespace(state="sunny", attributes={"supported_features": 1 if primary_result == "daily-only" else 3}),
        fallback: SimpleNamespace(state="sunny", attributes={"supported_features": 2}),
    }), services=SimpleNamespace(async_call=service))
    history_calls = {}
    _install_fake_recorder(monkeypatch, {primary: [
        SimpleNamespace(attributes={"temperature": 23}, last_updated=now),
    ]}, history_calls)
    estimator = module.LoadEstimator(hass, weather_entity_id=primary,
                                     hourly_weather_entity_id=fallback)
    expected_source = primary if primary_result == "hourly" else fallback
    assert _run(estimator._fetch_forecast_temperatures()) == (
        [(now, 26)], {"entity_id": expected_source, "type": "hourly"},
    )
    expected = [] if primary_result == "daily-only" else [(primary, "hourly")]
    if primary_result != "hourly":
        expected.append((fallback, "hourly"))
    assert calls == expected
    assert _run(estimator._fetch_historical_temperatures(now, now + timedelta(hours=1))) == [(now, 23)]
    assert history_calls["entity_ids"] == [primary]
    if primary_result == "error":
        assert _run(estimator._fetch_forecast_temperatures()) == (
            [(now, 26)], {"entity_id": primary, "type": "hourly"},
        )
        assert calls == expected + [(primary, "hourly")]


def test_cached_history_stays_active_until_new_temperature_fit_finishes(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    anchor = module.dt_util.utcnow()
    clock = [anchor]
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: clock[0])
    load, weather = "sensor.load", "weather.local"
    rows = {load: [SimpleNamespace(state="4200", last_changed=anchor - timedelta(days=1))],
            weather: [SimpleNamespace(attributes={"temperature": 20}, last_updated=anchor - timedelta(days=1))]}
    _install_fake_recorder(monkeypatch, rows, {})

    async def run():
        fitting, release = asyncio.Event(), asyncio.Event()
        temperatures = []
        block_fit = False
        fail_fit = False

        async def execute(fn, *args):
            if block_fit and getattr(fn, "__func__", None) is fit:
                fitting.set()
                await release.wait()
            return fn(*args)

        def fit(self, history, temp_history):
            if fail_fit:
                raise OSError("temperature fit failed")
            return None, 0.01 if history[0][1] < 6000 else 0.02

        async def live_weather(self, hours):
            temperatures.append(hours)
            return [], None

        monkeypatch.setattr(module.LoadEstimator, "_compute_temperature_fit", fit)
        monkeypatch.setattr(module.LoadEstimator, "_fetch_forecast_temperatures", live_weather)
        estimator = module.LoadEstimator(SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="500", attributes={"unit_of_measurement": "W"})),
            async_add_executor_job=execute, async_create_background_task=asyncio.create_task,
        ), load, weather_entity_id=weather)
        estimator.request_history_refresh()
        await estimator._history_refresh_task
        assert min(await estimator.get_forecast(1)) > 4000
        assert estimator._temp_alpha == 0.01
        rows[load][0].state = "7000"
        clock[0] = anchor + timedelta(hours=1)
        block_fit = True
        old = await estimator.get_forecast(1)
        await asyncio.wait_for(fitting.wait(), 0.25)
        assert max(old) < 5000
        assert await estimator.get_forecast(1) == old
        assert estimator._temp_alpha == 0.01
        release.set()
        await estimator._history_refresh_task
        assert min(await estimator.get_forecast(1)) > 6500
        assert estimator._temp_alpha == 0.02
        assert temperatures == [1, 1, 1, 1]

        clock[0] += timedelta(hours=1)
        fail_fit = True
        rows[load][0].state = "8000"
        await estimator.get_forecast(1)
        await estimator._history_refresh_task
        assert max(await estimator.get_forecast(1)) < 7500
        assert estimator._temp_alpha == 0.02

    _run(run())


def test_get_forecast_offloads_history_build_to_executor(monkeypatch):
    """The full-history forecast build must run off the event loop.

    _forecast_from_history iterates the entire load history (and re-scans it for
    the recent-regime adjustment), so running it inline on the event loop froze
    HA every optimisation cycle. Regression guard: get_forecast must hand it to
    async_add_executor_job, never call it on the loop.
    """
    import asyncio

    module = _load_estimator_module(monkeypatch)
    now = datetime(2026, 5, 9, tzinfo=timezone.utc)
    calls = {}

    history = [
        (now - timedelta(days=offset), 1000.0)
        for offset in range(1, 21)
    ]
    _install_fake_recorder(monkeypatch, {"sensor.load": [
        SimpleNamespace(state="1000", last_changed=ts) for ts, _ in history
    ]}, calls)

    offloaded: list[str] = []

    async def _spy_executor(func, *args):
        target = func.func if isinstance(func, functools.partial) else func
        offloaded.append(getattr(target, "__name__", repr(target)))
        return func(*args)

    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: SimpleNamespace(
                attributes={"unit_of_measurement": "W"}
            )
        ),
        async_add_executor_job=_spy_executor,
        async_create_background_task=asyncio.create_task,
    )
    estimator = module.LoadEstimator(hass, "sensor.load", interval_minutes=5)

    async def run():
        estimator.request_history_refresh()
        await estimator._history_refresh_task
        return await estimator.get_forecast(horizon_hours=12)

    forecast = _run(run())

    assert forecast, "expected a non-empty forecast"
    assert "_forecast_from_history" in offloaded, (
        f"forecast build was not offloaded to the executor; saw {offloaded}"
    )


def test_optimizer_stop_cancels_inflight_history_refresh(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    _install_fake_recorder(monkeypatch, {}, {})
    recorder = sys.modules["homeassistant.components.recorder"]

    async def run():
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def query(fn, *args):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=query))
        estimator = module.LoadEstimator(SimpleNamespace(
            states=SimpleNamespace(get=lambda _: None),
            async_add_executor_job=_fake_executor, async_create_background_task=asyncio.create_task,
        ), "sensor.load")
        estimator.request_history_refresh()
        old = estimator._history_refresh_task
        await asyncio.wait_for(entered.wait(), 0.25)
        await asyncio.wait_for(estimator.async_stop_history_refresh(), 0.25)
        assert cancelled.is_set() and old.cancelled()
        assert estimator._history_snapshot is None
        assert estimator._history_refresh_task is None
        assert estimator.request_history_refresh() is None
        estimator.start_history_refresh()
        assert estimator._history_refresh_task is not None
        await estimator.async_stop_history_refresh()

    _run(run())


def test_cooling_both_models_and_weather_gaps(monkeypatch):
    _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import targets

    day = [30.0] * 12
    hourly = [25.0] * 5 + [23.0] * 5
    prior = [20.0] * 48
    both = targets(day, prior, [12.0] * 4, hourly)
    assert both == pytest.approx(
        {"retained_heat": 11.37760881, "hot_evening": 11.17222734}
    )
    prior[-1] = 34.0
    b = targets(day, prior, [12.0] * 4, hourly)
    assert b["retained_heat"] - both["retained_heat"] == pytest.approx(
        0.109636889 * 2 ** (-0.5 / 24)
    )
    assert b["hot_evening"] == both["hot_evening"]
    assert targets(day, [], [12.0] * 4, hourly[:5]) == {
        "hot_evening": both["hot_evening"]
    }
    assert not targets(day, prior, [], hourly)
    assert not targets(day, prior, [12.0] * 4, [float("nan")] + hourly[1:])
    assert not targets([24.0] * 12, prior, [12.0] * 4, hourly)


def test_cooling_budget_does_not_reallocate_elapsed_or_double_count(monkeypatch):
    _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import allocate

    initial, add_w = allocate(10, [0.0] * 120, [], 5)
    assert sum(initial) == pytest.approx(10)
    assert sum(initial[60:]) == pytest.approx(3.7)
    assert sum(add_w) / 12000 == pytest.approx(10)
    assert initial[12] > initial[0] > initial[-1]
    # A high early native estimate consumes budget even if later bins are low.
    plan, add_w = allocate(10, [1800.0] * 60 + [0.0] * 60, [], 5)
    assert sum(plan) == pytest.approx(10)
    assert sum(add_w[:60]) == 0
    remaining, watts = allocate(10, [0.0] * 60, plan[:60], 5)
    assert sum(watts) / 12000 == pytest.approx(1.0)
    assert sum(remaining) == pytest.approx(10)
    assert sum(allocate(10, [0.0] * 60, [0.0] * 60, 5)[1]) / 12000 == pytest.approx(3.7)
    assert sum(allocate(10, [1000.0] * 120, [], 5)[1]) == 0
    with pytest.raises(ValueError):
        allocate(10, [float("nan")] * 120, [], 5)


@pytest.mark.parametrize("mode", ["retained_heat", "hot_evening", "off"])
def test_cooling_open_house_bucket_is_not_closed_history(monkeypatch, mode):
    from zoneinfo import ZoneInfo

    m = _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import Cooling

    zone = ZoneInfo("Australia/Adelaide")
    monkeypatch.setattr(m.dt_util, "as_local", lambda t: t.astimezone(zone))
    est = m.LoadEstimator(SimpleNamespace(), interval_minutes=5)
    est.cooling = Cooling(mode, ("sensor.ac", "sensor.temp", "sensor.dew"), None)
    current = datetime(2026, 12, 13, 23, 30, tzinfo=zone).astimezone(timezone.utc)
    start = current + timedelta(minutes=25)
    history = [(current - timedelta(weeks=i) + timedelta(minutes=j), 1000.)
               for i in (3, 2, 1) for j in (0, 30)]
    meter = {ts: 200. for ts, _ in history}
    # Raw house data reaches the 25-minute minimum while the matching
    # circuit statistic cannot exist until the end of the UTC hour.
    history.append((current, 1300.))
    est._recent_load_scales = lambda *a, **k: [1.] * 6
    base = est._forecast_from_history(history, start, 6)
    assert base[0] > 1000.
    embedded = []
    result = est._forecast_from_history(history, start, 6, cooling_pair=(meter, embedded))
    if mode == "off":
        assert result == base
        return
    assert embedded == pytest.approx([200.] * 6)
    assert result == pytest.approx([1000.] * 6)
    # A missing completed sample is not silently dropped or imputed.
    del meter[history[0][0]]
    missing = []
    assert est._forecast_from_history(history, start, 6, cooling_pair=(meter, missing)) == base
    assert missing[0] != missing[0]


def test_cooling_projection_uses_house_outliers_and_temperature_scale(monkeypatch):
    m = _load_estimator_module(monkeypatch)
    est = m.LoadEstimator(SimpleNamespace(), interval_minutes=30)
    t = datetime(2026, 12, 18, 22, tzinfo=timezone.utc)
    history = [
        (t - timedelta(weeks=i), w) for i, w in enumerate((1000, 1000, 1000, 9000), 1)
    ]
    # Unpaired outlier must be clipped by house weights, not AC values.
    paired = {stamp: 200.0 for stamp, _ in history[:-1]}
    est._recent_load_scales = lambda *a, **kw: [1.2]
    embedded = []
    result = est._forecast_from_history(
        history,
        t,
        1,
        [(t, 30)],
        {(t.weekday(), 22, 0): 20},
        0.05,
        cooling_pair=(paired, embedded),
    )
    assert result == pytest.approx([1800])
    assert embedded == pytest.approx([360])
    paired.clear()
    embedded.clear()
    assert est._forecast_from_history(
        history, t, 1, cooling_pair=(paired, embedded)
    ) == pytest.approx([1200])
    assert embedded[0] != embedded[0]  # unavailable, not zero


def test_cooling_statistics_utc_bins_and_local_forecast_alignment(monkeypatch):
    _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import observations, reference
    from zoneinfo import ZoneInfo

    start = datetime(2026, 12, 20, 21, 30, tzinfo=ZoneInfo("Australia/Adelaide"))
    sensors = ("sensor.ac", "sensor.outdoor", "sensor.dew")

    def hours(i):
        return (start + timedelta(hours=i)).timestamp()

    rows = {
        sensors[0]: [
            {"start": hours(-5), "mean": 0.4},
            {"start": hours(-4), "mean": 0},
        ],
        sensors[1]: [
            {"start": hours(i), "mean": 20 if i < -15 else 30} for i in range(-63, -3)
        ],
        sensors[2]: [{"start": hours(i), "mean": 12} for i in range(-7, -3)],
    }
    observed = observations(rows, sensors, 1000)
    assert observed[0][start - timedelta(hours=4, minutes=30)] == 400
    assert observed[0][start - timedelta(hours=4)] == 0
    fc = [
        (datetime.fromtimestamp(hours(i), timezone.utc), 25 if i < 5 else 23)
        for i in range(10)
    ]
    ref = reference(start, observed, fc)
    assert ref["targets_kwh"]["retained_heat"] == pytest.approx(11.37760881)
    assert ref["targets_kwh"]["hot_evening"] == pytest.approx(11.17222734)
    assert not reference(start, observed, fc[1:])["targets_kwh"]
    assert not reference(start, observations({}, sensors, 1), fc)["targets_kwh"]


@pytest.mark.parametrize("mode", ["off", "hot_evening", "retained_heat"])
def test_cooling_forecast_to_restart_and_rollover(monkeypatch, mode):
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo

    m = _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import Cooling

    zone = ZoneInfo("Australia/Adelaide")
    start = datetime(2026, 12, 20, 21, 30, tzinfo=zone)
    now = start - timedelta(minutes=35)
    monkeypatch.setattr(m.dt_util, "as_local", lambda d: d.astimezone(zone))
    monkeypatch.setattr(m.dt_util, "utcnow", lambda: now.astimezone(timezone.utc))
    history = [
        (start - timedelta(days=7) + timedelta(minutes=30 * i), 1000.0)
        for i in range(-2, 26)
    ]
    obs = (
        {ts: 200.0 for ts, _ in history},
        {start + timedelta(hours=i): 20 if i < -15 else 30 for i in range(-63, -3)},
        {start + timedelta(hours=i): 12 for i in range(-7, -3)},
    )
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    fc = [(start + timedelta(hours=i), 25 if i < 5 else 23) for i in range(10)]

    def build():
        est = m.LoadEstimator(
            SimpleNamespace(async_add_executor_job=_fake_executor), "sensor.house"
        )
        est.cooling = Cooling(mode, ("sensor.ac", "sensor.temp", "sensor.dew"), store)
        est.request_history_refresh = lambda: m._LoadHistorySnapshot(
            0, est._history_source(), now, history, {}, [], None, None, obs
        )
        est._fetch_forecast_temperatures = AsyncMock(
            return_value=(fc, {"type": "hourly", "entity_id": "weather.local"})
        )
        est._recent_load_scales = lambda *a, **k: [1.0] * 144
        return est

    est = build()
    out = _run(est.get_forecast(12, now))
    dg = est._history_diagnostics["cooling"]
    assert dg["mode"] == mode and dg["embedded_kwh"] == pytest.approx(2)
    assert dg["targets_kwh"]["retained_heat"] == pytest.approx(11.37760881)
    assert dg["hourly_start"] == start.isoformat()
    assert dg["observed_until"] == (start - timedelta(hours=3)).isoformat()
    assert dg["forecast_start"] == start.isoformat()
    assert sum(dg["hourly_added_kwh"]) == pytest.approx(dg["added_kwh"], abs=0.0001)
    assert sum(dg["hourly_embedded_kwh"]) == pytest.approx(
        dg["embedded_kwh"], abs=0.0001
    )
    goal = dg["targets_kwh"].get(mode, 2.0)
    assert dg["added_kwh"] == pytest.approx(goal - 2)
    assert sum(out[7:127]) / 12000 == pytest.approx(8 + goal)
    assert out[:7] + out[127:] == pytest.approx([1000.0] * 24)
    store.async_load.return_value = store.async_save.call_args.args[0]
    now = start + timedelta(hours=5)
    fc.clear()
    restarted = build()
    later = _run(restarted.get_forecast(12, now))
    assert later[:60] == pytest.approx(out[67:127])
    assert later[60:] == pytest.approx([1000.0] * 84)
    assert restarted._history_diagnostics["cooling"]["issued_at"] == dg["issued_at"]
    store.async_load.return_value = None
    assert _run(build().get_forecast(12, now)) == pytest.approx([1000.0] * 144)
    # Invalidation while persisting an evening reference must discard stale load.
    now = start - timedelta(minutes=35)
    fc.extend((start + timedelta(hours=i), 25) for i in range(10))
    changing = build()
    store.async_save.side_effect = lambda data: changing.invalidate_cache()
    changing._get_current_load = lambda: 400.0
    changing._simple_forecast = lambda *args: [400.0] * 144
    assert _run(changing.get_forecast(12, now)) == [400.0] * 144


def test_cooling_setup_from_options_and_recorder(monkeypatch):
    from unittest.mock import Mock

    m = _load_estimator_module(monkeypatch)
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = Mock()
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    sensors = ("sensor.ac", "sensor.temp", "sensor.dew")
    calls = {}
    _install_fake_recorder(monkeypatch, {}, calls)
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda key: SimpleNamespace(
                attributes={"unit_of_measurement": "W" if key == sensors[0] else "°C"}
            )
        )
    )
    estimator = m.LoadEstimator(hass, "sensor.house")
    estimator.configure_cooling("abc", "off", (None, None, None))
    assert estimator.cooling is None
    estimator.configure_cooling("abc", "retained_heat", sensors)
    assert estimator.cooling.mode == "retained_heat"
    storage.Store.assert_called_once_with(hass, 1, "power_sync.cooling.abc")
    now = m.dt_util.utcnow()
    assert _run(estimator.cooling.read(hass, now, now - timedelta(days=30))) == (
        {},
        {},
        {},
    )
    assert calls["statistics_period"] == "hour"
    assert calls["statistics_types"] == {"mean"}
    coordinator = (COMPONENT_ROOT / "optimization/coordinator.py").read_text()
    assert "self._load_estimator.configure_cooling(" in coordinator
    assert 'bedroom=self._entry.options.get("cooling_bedroom")' in coordinator
    for mode, room, count in (("retained_heat", "sensor.room", 4),
                              ("retained_heat", sensors[1], 3),
                              ("hot_evening", "sensor.room", 3)):
        estimator.configure_cooling("abc", mode, sensors, bedroom=room)
        assert len(_run(estimator.cooling.read(hass, now, now))) == count
    estimator.configure_cooling("abc", "retained_heat", sensors, bedroom="sensor.room")
    get = hass.states.get
    hass.states.get = lambda key: None if key == "sensor.room" else get(key)
    assert len(_run(estimator.cooling.read(hass, now, now))) == 3


@pytest.mark.parametrize("mode", ["retained_heat", "hot_evening", "off"])
def test_cooling_cutoff_refreshes_weather_without_refitting_house(monkeypatch, mode):
    import asyncio
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo

    m = _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import Cooling

    zone = ZoneInfo("Australia/Adelaide")
    cutoff = datetime(2026, 12, 13, 18, 30, tzinfo=zone)
    hour = timedelta(hours=1)
    now = cutoff - timedelta(minutes=8)
    monkeypatch.setattr(m.dt_util, "as_local", lambda d: d.astimezone(zone))
    monkeypatch.setattr(m.dt_util, "utcnow", lambda: now.astimezone(timezone.utc))
    history = [(cutoff - 168 * hour + i * hour / 2, 1000.0) for i in range(30)]
    meter = {t: 200.0 for t, _ in history}
    outdoor = {cutoff - i * hour: 30 if i <= 12 else 20 for i in range(1, 61)}
    dew = {cutoff - i * hour: 12 for i in range(1, 5)}
    stale = (
        meter,
        {t: v for t, v in outdoor.items() if t < cutoff - hour},
        {t: v for t, v in dew.items() if t < cutoff - hour},
    )
    fc = [(cutoff + (i + 3) * hour, 25 if i < 5 else 23) for i in range(10)]
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    est = m.LoadEstimator(
        SimpleNamespace(
            async_create_background_task=asyncio.create_task,
            async_add_executor_job=_fake_executor,
        ),
        "sensor.house",
    )
    est.cooling = Cooling(mode, ("sensor.ac", "sensor.temp", "sensor.dew"), store)
    # Exercise a delayed dew-point bin and a temporary Recorder failure too.
    delayed = {"off": OSError("unavailable"), "hot_evening": (meter, outdoor, stale[2])}
    est.cooling.read = AsyncMock(
        side_effect=[stale, delayed.get(mode, stale), ({}, outdoor, dew)]
    )
    est._fetch_forecast_temperatures = AsyncMock(
        return_value=(fc, {"type": "hourly", "entity_id": "weather.test"})
    )
    get_history = AsyncMock(return_value=history)
    monkeypatch.setattr(m.LoadEstimator, "_get_load_history", get_history)
    monkeypatch.setattr(
        m.LoadEstimator,
        "_fit_history_temperature",
        AsyncMock(return_value=([], None, None)),
    )

    async def run():
        nonlocal now
        assert est.request_history_refresh() is None
        await est._history_refresh_task
        original = est._history_snapshot
        now = cutoff - timedelta(seconds=1)
        assert (
            est.request_history_refresh() is original
            and est._history_refresh_task.done()
        )
        now = cutoff
        assert est.request_history_refresh() is original
        task = est._history_refresh_task
        assert not task.done(), (
            "18:22 snapshot must not defer the 18:30 observation to 19:22"
        )
        assert (
            est.request_history_refresh() is original
            and est._history_refresh_task is task
        )
        await task  # Recorder has not published 17:30–18:30 yet.
        now += timedelta(seconds=15)
        await est.get_forecast(14, now)
        assert est._history_diagnostics["cooling"]["status"] == "missing_inputs"
        assert est._history_refresh_task is task
        now = cutoff + timedelta(minutes=2)
        est.request_history_refresh()
        await est._history_refresh_task
        now += timedelta(minutes=5)
        out = await est.get_forecast(14, now)
        dg = est._history_diagnostics["cooling"]
        assert (dg["day_hours"], dg["dew_hours"], dg["prior_hours"]) == (12, 4, 48)
        assert dg["status"] == ("off" if mode == "off" else "ready")
        assert dg["embedded_kwh"] == pytest.approx(2.0)
        assert dg["added_kwh"] == pytest.approx(dg["targets_kwh"].get(mode, 2.0) - 2.0)
        assert sum(out) / 12000 == pytest.approx(14 + dg["added_kwh"])
        assert est._history_snapshot.as_of == original.as_of
        assert est._history_refresh_task.done() and est.cooling.read.await_count == 3
        get_history.assert_awaited_once()
        # The normal hourly refresh still runs on the original cadence.
        now = original.as_of + hour
        est.cooling.read = AsyncMock(return_value=(meter, outdoor, dew))
        est.request_history_refresh()
        await est._history_refresh_task
        assert get_history.await_count == 2 and est._history_snapshot.as_of == now

    _run(run())


def test_cooling_cutoff_uses_ready_read_in_same_solve_and_discards_obsolete_work(
    monkeypatch,
):
    import asyncio
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo

    m = _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import Cooling

    zone = ZoneInfo("Australia/Adelaide")
    cutoff = datetime(2026, 12, 13, 18, 30, tzinfo=zone)
    hour = timedelta(hours=1)
    now = cutoff + timedelta(minutes=2)
    monkeypatch.setattr(m.dt_util, "as_local", lambda d: d.astimezone(zone))
    monkeypatch.setattr(m.dt_util, "utcnow", lambda: now.astimezone(timezone.utc))
    history = [(cutoff - 168 * hour + i * hour / 2, 1000.0) for i in range(30)]
    meter = {t: 200.0 for t, _ in history}
    available = (
        {},
        {cutoff - i * hour: 30.0 for i in range(1, 61)},
        {cutoff - i * hour: 12.0 for i in range(1, 5)},
    )
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    est = m.LoadEstimator(
        SimpleNamespace(
            async_create_background_task=asyncio.create_task,
            async_add_executor_job=_fake_executor,
        ),
        "sensor.house",
    )
    est.cooling = Cooling(
        "retained_heat", ("sensor.ac", "sensor.temp", "sensor.dew"), store
    )
    est.cooling.read = AsyncMock(return_value=available)
    est._history_requested_source = est._history_source()
    cached = m._LoadHistorySnapshot(
        0,
        est._history_source(),
        cutoff - timedelta(minutes=8),
        history,
        {},
        [],
        None,
        None,
        (meter, {}, {}),
    )
    est._history_snapshot = cached

    async def weather(_):
        await asyncio.sleep(0)
        return [(cutoff + (3 + i) * hour, 23.0) for i in range(10)], {
            "type": "hourly",
            "entity_id": "weather.test",
        }

    est._fetch_forecast_temperatures = weather

    async def run():
        await est.get_forecast(14, now)
        dg = est._history_diagnostics["cooling"]
        assert dg["status"] == "ready" and dg["added_kwh"] > 0
        assert dg["observations_as_of"] == now.astimezone(timezone.utc).isoformat()
        est._history_snapshot = cached
        gate = asyncio.Event()

        async def blocked(*args):
            await gate.wait()
            return available

        est.cooling.read = blocked
        await asyncio.wait_for(est.get_forecast(14, now), timeout=0.5)
        assert est._history_diagnostics["cooling"]["added_kwh"] == 0
        est.invalidate_cache()
        gate.set()
        await est._history_refresh_task
        assert est._history_snapshot is None

    _run(run())


def _night_case(monkeypatch, mode="retained_heat", late=23.0):
    from unittest.mock import AsyncMock

    m = _load_estimator_module(monkeypatch)
    from power_sync.optimization.cooling import Cooling

    zone = ZoneInfo("Australia/Adelaide")
    start = datetime(2026, 12, 20, 21, 30, tzinfo=zone)
    monkeypatch.setattr(m.dt_util, "as_local", lambda t: t.astimezone(zone))
    est = m.LoadEstimator(
        SimpleNamespace(async_add_executor_job=_fake_executor), "sensor.house"
    )
    store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    est.cooling = Cooling(mode, ("sensor.ac", "sensor.temp", "sensor.dew"), store)
    history = [
        (start - timedelta(days=7) + timedelta(minutes=30 * i), 1000.0)
        for i in range(-8, 42)
    ]
    hour = timedelta(hours=1)
    obs = (
        {t: 200.0 for t, _ in history},
        {start + i * hour: 20 if i < -15 else 30 for i in range(-63, -3)},
        {start + i * hour: 12 for i in range(-7, -3)},
    )
    temps = [(start + i * hour, 25 if i < 5 else late) for i in range(10)]
    means = {(t.weekday(), t.hour, t.minute // 30): 15 for t, _ in history}
    est.request_history_refresh = lambda: m._LoadHistorySnapshot(
        0, est._history_source(), start - 3 * hour, history, {}, [], means, 0.05, obs
    )
    est._fetch_forecast_temperatures = AsyncMock(
        return_value=(temps, {"type": "hourly", "entity_id": "weather.test"})
    )
    est._recent_load_scales = lambda *a, **kw: [1.2] * len(a[2])
    return est, start, obs, temps


@pytest.mark.parametrize("mode", ["retained_heat", "off", "hot_evening"])
def test_cooling_independent_house_only_on_active_model_one(monkeypatch, mode):
    est, start, obs, temps = _night_case(monkeypatch, mode)
    now = start - timedelta(hours=3)
    watts = _run(est.get_forecast(14, now))
    native = est._archive_load[2]
    dg = est._history_diagnostics["cooling"]
    assert watts[:36] == list(native[:36]) and watts[156:] == list(native[156:])
    assert native[48] == pytest.approx(1800.0)
    if mode == "retained_heat":
        assert sum(watts[36:156]) / 12000 == pytest.approx(8 + dg["target_kwh"])
        assert dg["non_ac_kwh"] == pytest.approx(8)
        assert dg["house_delta_kwh"] == pytest.approx(
            sum(w - n for w, n in zip(watts, native)) / 12000
        )
    else:
        assert sum(watts) / 12000 == pytest.approx(
            sum(native) / 12000 + dg["added_kwh"]
        )
    obs[0].clear()
    assert _run(est.get_forecast(14, now)) == pytest.approx(native)
    assert est._history_diagnostics["cooling"]["status"] == "unpaired_meter"


def test_cooling_bounded_heat_replaced_after_evening_bins(monkeypatch):
    est, start, obs, _ = _night_case(monkeypatch, late=31)
    hour = timedelta(hours=1)
    obs[1].update({start - i * hour: 37.0 for i in (5, 4)})
    obs[1].update({start - i * hour: 33.0 for i in (3, 2)})

    def issue(time):
        _run(est.get_forecast(14, time))
        dg = est._history_diagnostics["cooling"]
        assert dg["status"] == "ready"
        return dg

    initial = issue(start - 3 * hour)
    refreshed = issue(start - hour)
    assert initial["target_kwh"] - refreshed["target_kwh"] == pytest.approx(
        4 - 1.4192746
    )
    assert initial["heat_increment_kwh"] == 4
    assert refreshed["heat_stage"] == "evening"
    assert (
        refreshed["targets_kwh"]["hot_evening"] == initial["targets_kwh"]["hot_evening"]
    )
    assert issue(start - hour)["target_kwh"] == refreshed["target_kwh"]
    obs[1][start - 2 * hour] = 29
    assert issue(start - hour)["heat_increment_kwh"] == 0
    del obs[1][start - 2 * hour]
    assert issue(start - hour)["heat_increment_kwh"] == 4
    obs[1].update({start - i * hour: 43 for i in range(4, 16)})
    hot = issue(start - hour)
    assert hot["target_kwh"] <= 26


def test_cooling_refresh_late_and_completed_overnight_hours(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    est, start, obs, _ = _night_case(monkeypatch)
    est.hass.async_create_background_task = asyncio.create_task
    hr = timedelta(hours=1)
    est._history_snapshot = est.request_history_refresh()
    meter = obs[0]
    evening = {**obs[1], start - 2 * hr: 32, start - 3 * hr: 34}
    samples = {start + i * hr: 1800 for i in range(3)}
    outside = {**evening, **{t: 30 for t in samples}}
    est.cooling.read = AsyncMock(
        side_effect=[({}, evening, obs[2]), (samples, outside, obs[2])]
    )

    async def refresh():
        for now in [start - hr, start + 3 * hr]:
            est._request_cooling_refresh(est._history_snapshot, now)
            assert est._history_refresh_task is not None
            await est._history_refresh_task
            assert est._history_snapshot.cooling_data[0] is meter
            est._request_cooling_refresh(
                est._history_snapshot, now + timedelta(minutes=5)
            )
        assert est.cooling.read.await_count == 2
        assert est._history_snapshot.cooling_live == samples

    _run(refresh())


@pytest.mark.parametrize(
    "watts,room,expected", [(200, None, 3.451983527), (3000, 22, 11.627059177)]
)
def test_cooling_adaptive_replaces_remaining_and_survives_reload(
    monkeypatch, watts, room, expected
):
    from dataclasses import replace

    est, start, obs, _ = _night_case(monkeypatch)
    hr = timedelta(hours=1)
    snap = est.request_history_refresh()
    live = {start + i * hr: watts for i in range(3)}
    obs[1].update({t: 30 for t in live})
    if room:
        obs = (*obs, {t: room for t in live})
    live[start + 3 * hr] = 9900  # current incomplete hour
    est.request_history_refresh = lambda: replace(
        snap, cooling_data=obs, cooling_live=live
    )

    def solve(t):
        forecast = _run(est.get_forecast(14, t))
        dg = est._history_diagnostics["cooling"]
        assert dg["status"] == "ready"
        return dg, forecast

    solve(start - hr)
    when = start + 3 * hr
    assert not solve(when - timedelta(minutes=5))[0]["adaptive_hours"]
    dg, values = solve(when)
    assert dg["adaptive_hours"] == 3
    assert dg["adaptive_source"] == ("bedroom" if room else "outdoor")
    assert dg["measured_kwh"] == pytest.approx(watts * 3 / 1000)
    assert dg["remaining_kwh"] == pytest.approx(expected)
    assert dg["projected_kwh"] == pytest.approx(expected + dg["measured_kwh"])
    assert sum(values[:84]) / 12000 == pytest.approx(expected + 7 * 0.8)
    assert solve(when)[1] == pytest.approx(values)
    est.cooling.store.async_load.return_value = est.cooling.saved
    est.cooling.saved = None
    live.clear()
    later = solve(when + timedelta(minutes=5))[0]
    assert later["remaining_kwh"] == pytest.approx(expected - (values[0] - 800) / 12000)
    assert later["projected_kwh"] == pytest.approx(dg["projected_kwh"])


def test_cooling_incomplete_meter_never_invents_usage(monkeypatch):
    est, start, obs, _ = _night_case(monkeypatch)
    hr = timedelta(hours=1)
    _run(est.get_forecast(14, start - hr))
    for i in range(4):
        obs[1][start + i * hr] = 28
        if i != 1:
            obs[0][start + i * hr] = 1200
    _run(est.get_forecast(14, start + 4 * hr))
    dg = est._history_diagnostics["cooling"]
    assert dg["status"] == "ready" and not dg["adaptive_hours"]
    obs[0][start + hr] = 1200
    _run(est.get_forecast(14, start + 4 * hr))
    assert est._history_diagnostics["cooling"]["adaptive_hours"] == 4


def test_cooling_daytime_skips_residual_fit(monkeypatch):
    from unittest.mock import Mock

    est, start, _, _ = _night_case(monkeypatch)
    est._history_pattern = Mock(wraps=est._history_pattern)
    result = _run(est.get_forecast(14, start - timedelta(hours=4)))
    assert result == list(est._archive_load[2])
    assert est._history_pattern.call_count == 1


def test_cooling_remaining_budget_survives_uneven_embedded_floor(monkeypatch):
    est, start, obs, _ = _night_case(monkeypatch)
    hour = timedelta(hours=1)
    _run(est.get_forecast(14, start - hour))
    for i in range(3):
        obs[0][start + i * hour] = 2000
        obs[1][start + i * hour] = 30

    def solve(t, native):
        _, dg = _run(
            est.cooling.apply(
                t,
                5,
                [1000] * len(native),
                native,
                obs,
                [],
                None,
                residual=[800] * len(native),
            )
        )
        assert dg["adaptive_hours"] == 3
        return dg["projected_kwh"]

    native = [100] * 72 + [2200] * 12
    at = start + 3 * hour
    projected = solve(at, native)
    assert solve(at + timedelta(minutes=5), native[1:]) == pytest.approx(projected)


class _OutdoorTemperatureStore:
    def __init__(self, data: dict[str, Any] | None = None, *, fail_load=False):
        self.data = data
        self.fail_load = fail_load
        self.saves = 0

    async def async_load(self):
        if self.fail_load:
            raise OSError("unreadable archive")
        return self.data

    async def async_save(self, data):
        self.data = data
        self.saves += 1


def _temperature_archive_fixture(monkeypatch):
    import asyncio

    module = _load_estimator_module(monkeypatch)
    anchor = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    clock = [anchor]
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: clock[0])
    weather = "weather.station"
    states = {"unit": "°C"}
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda _: SimpleNamespace(attributes={"temperature_unit": states["unit"]})),
        async_add_executor_job=_fake_executor, async_create_background_task=asyncio.create_task,
    )
    history = [(anchor - timedelta(minutes=30 * offset), 1000.0) for offset in reversed(range(1, 1441))]

    async def get_load_history(_):
        return history

    monkeypatch.setattr(module.LoadEstimator, "_get_load_history", get_load_history)

    def estimator(store):
        return module.LoadEstimator(hass, "sensor.load", weather_entity_id=weather, temperature_store=store)

    return estimator, clock, states, weather


def _weather_row(at, value, unit="°C"):
    return SimpleNamespace(attributes={"temperature": value, "temperature_unit": unit}, last_updated=at)


async def _finish_weather_refresh(estimator):
    estimator.request_history_refresh()
    assert estimator._history_refresh_task is not None
    await estimator._history_refresh_task
    return estimator._history_snapshot


def test_temperature_archive_survives_recorder_purge_and_feeds_the_fit(monkeypatch):
    estimator, clock, _, weather = _temperature_archive_fixture(monkeypatch)
    now = clock[0]
    old = now - timedelta(days=14)
    recent = now - timedelta(days=7)
    recorder = {weather: [_weather_row(old, 32.), _weather_row(recent, 10.)]}
    _install_fake_recorder(monkeypatch, recorder, {})
    store = _OutdoorTemperatureStore()
    first = _run(_finish_weather_refresh(estimator(store)))
    assert first.historical_temps == [(old, 32.), (recent, 10.)]
    assert store.saves == 1
    recorder[weather] = [_weather_row(recent, 18.), _weather_row(recent + timedelta(minutes=10), 22.)]

    baseline = _run(_finish_weather_refresh(estimator(None)))
    restarted = _run(_finish_weather_refresh(estimator(store)))
    assert [timestamp for timestamp, _ in baseline.historical_temps] == [recent, recent + timedelta(minutes=10)]
    assert restarted.historical_temps == [(old, 32.), (recent, 20.)]
    assert 26. in restarted.bucket_temp_avgs.values()
    assert 26. not in baseline.bucket_temp_avgs.values()
    assert store.saves == 2
    _run(_finish_weather_refresh(estimator(store)))
    assert store.saves == 2


@pytest.mark.parametrize("case", ["expired", "different_entity", "different_unit", "failed_read"])
def test_temperature_archive_does_not_mix_sources_or_overwrite_failed_read(monkeypatch, case):
    estimator, clock, _, weather = _temperature_archive_fixture(monkeypatch)
    recent = clock[0] - timedelta(days=2)
    saved_at = clock[0] - timedelta(days=31 if case == "expired" else 15)
    initial = {
        "entity_id": "weather.old" if case == "different_entity" else weather,
        "unit": "°F" if case == "different_unit" else "°C",
        "readings": [[int(saved_at.timestamp()), 99.]],
    }
    store = _OutdoorTemperatureStore(initial, fail_load=case == "failed_read")
    _install_fake_recorder(monkeypatch, {
        weather: [_weather_row(recent, 18.), _weather_row(recent, 95., "°F")],
    }, {})
    snapshot = _run(_finish_weather_refresh(estimator(store)))
    assert snapshot.historical_temps == [(recent, 18.)]
    if case == "failed_read":
        assert store.saves == 0 and store.data is initial
    else:
        assert store.data == {"entity_id": weather, "unit": "°C", "readings": [[int(recent.timestamp()), 18.]]}


def test_superseded_temperature_archive_refresh_cannot_write(monkeypatch):
    import asyncio

    estimator, clock, _, weather = _temperature_archive_fixture(monkeypatch)
    recent = clock[0] - timedelta(days=2)
    _install_fake_recorder(monkeypatch, {weather: [_weather_row(recent, 18.)]}, {})

    async def scenario():
        entering, release = asyncio.Event(), asyncio.Event()

        class WaitingStore(_OutdoorTemperatureStore):
            async def async_load(self):
                entering.set()
                await release.wait()
                return await super().async_load()

        store = WaitingStore()
        c = estimator(store)
        assert c.request_history_refresh() is None
        await asyncio.wait_for(entering.wait(), timeout=1)
        assert await asyncio.wait_for(c.get_forecast(1), timeout=1)
        assert not release.is_set()
        c.weather_entity_id = "weather.new"
        assert c.request_history_refresh() is None
        release.set()
        await c._history_refresh_task
        assert store.saves == 0
        assert c._history_snapshot is None

    _run(scenario())


def test_temperature_unit_change_invalidates_cached_fit(monkeypatch):
    estimator, clock, states, weather = _temperature_archive_fixture(monkeypatch)
    recent = clock[0] - timedelta(days=2)
    recorder = {weather: [_weather_row(recent, 20.)]}
    _install_fake_recorder(monkeypatch, recorder, {})

    async def scenario():
        store = _OutdoorTemperatureStore()
        c = estimator(store)
        first = await _finish_weather_refresh(c)
        assert first is not None and first.temperature_unit == "°C"
        states["unit"] = "°F"
        recorder[weather] = [_weather_row(recent, 68., "°F")]
        assert c.request_history_refresh() is None  # Same time, new units.
        await c._history_refresh_task
        assert c._history_snapshot.historical_temps == [(recent, 68.)]
        assert store.data is not None and store.data["unit"] == "°F"

    _run(scenario())


def _temperature_archive_removal(monkeypatch, module, store_type):
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    handler = next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_remove_entry"
    )
    # Run the new Store cleanup without invoking the unrelated credential
    # revocation path. The fake store tracks the exact entry-scoped key.
    cleanup = handler.body[1]
    assert isinstance(cleanup, ast.Try)
    handler.body = [cleanup]
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.__dict__["Store"] = store_type
    monkeypatch.setitem(sys.modules, storage.__name__, storage)
    package = module.__package__.rsplit(".", 1)[0]
    namespace: dict[str, Any] = dict(
        __package__=package, HomeAssistant=object, ConfigEntry=object, DOMAIN="power_sync",
        _LOGGER=logging.getLogger(__name__),
    )
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "<remove-entry>", "exec"), namespace)
    return namespace["async_remove_entry"]


def test_remove_entry_clears_only_its_local_temperature_archive(monkeypatch):
    module = _load_estimator_module(monkeypatch)
    archives = {
        module.outdoor_temperature_store_key(entry_id): object()
        for entry_id in ("removed", "retained")
    }

    class Store:
        def __init__(self, _hass, version, key, *, private, atomic_writes):
            assert version == module.OUTDOOR_TEMPERATURE_STORE_VERSION
            assert private and atomic_writes
            self.key = key

        async def async_remove(self):
            archives.pop(self.key)

    remove = _temperature_archive_removal(monkeypatch, module, Store)
    _run(remove(SimpleNamespace(data={}), SimpleNamespace(entry_id="removed")))
    assert set(archives) == {module.outdoor_temperature_store_key("retained")}


@pytest.mark.parametrize("route", ["unload_first", "deferred_unload", "cancelled_stop"])
def test_remove_entry_drains_a_started_temperature_save(monkeypatch, route):
    import asyncio
    import threading

    from test_battery_export_allowed_slots import _isolated_optimizer_module

    estimator, clock, _, weather = _temperature_archive_fixture(monkeypatch)
    _install_fake_recorder(monkeypatch, {weather: [_weather_row(clock[0] - timedelta(days=2), 18.)]}, {})
    module = sys.modules["power_sync.optimization.load_estimator"]
    entry = SimpleNamespace(entry_id="removing")
    file_key = module.outdoor_temperature_store_key(entry.entry_id)
    disk = {file_key: "previous archive"}
    events = []
    init = ast.parse((COMPONENT_ROOT / "__init__.py").read_text())
    unload_handler = next(
        node for node in init.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_unload_entry"
    )
    stop_block = next(
        node for node in unload_handler.body if isinstance(node, ast.If)
        and isinstance(node.test, ast.NamedExpr) and ast.unparse(node.test.target) == "opt_coordinator"
    )
    assert stop_block.lineno < next(node.lineno for node in unload_handler.body if isinstance(node, ast.If)
                                    and ast.unparse(node.test) == "unload_ok")
    unload_handler.body = [stop_block]

    async def scenario():
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        release = threading.Event()

        def save_on_disk(data):
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(timeout=5)
            disk[file_key] = data
            events.append("write completed")

        class WritingStore(_OutdoorTemperatureStore):
            async def async_save(self, data):
                # Cancelling the await cannot undo the already-started thread.
                await loop.run_in_executor(None, save_on_disk, data)

        class RemovingStore:
            def __init__(self, _hass, _version, key, **_kwargs):
                self.key = key

            async def async_remove(self):
                disk.pop(self.key)
                events.append("archive removed")

        c = estimator(WritingStore())
        with _isolated_optimizer_module() as optimizer_module:
            retire = optimizer_module.OptimizationCoordinator.async_retire_load_history
        coordinator = SimpleNamespace(_load_estimator=c, disable=c.async_stop_history_refresh)
        coordinator.async_retire_load_history = lambda: retire(coordinator)
        entry_data = {"optimization_coordinator": coordinator}
        hass = SimpleNamespace(data={"power_sync": {entry.entry_id: entry_data}})
        remove = _temperature_archive_removal(monkeypatch, module, RemovingStore)
        namespace: dict[str, Any] = dict(
            HomeAssistant=object, ConfigEntry=object, entry_data=entry_data, _LOGGER=logging.getLogger(__name__),
        )
        exec(compile(ast.Module(body=[unload_handler], type_ignores=[]), "<unload-entry>", "exec"), namespace)

        async def unload_then_remove():
            await namespace["async_unload_entry"](hass, entry)
            hass.data["power_sync"].pop(entry.entry_id)
            await remove(hass, entry)

        try:
            c.request_history_refresh()
            old = c._history_refresh_task
            await asyncio.wait_for(writing.wait(), timeout=1)
            if route == "cancelled_stop":
                stop = asyncio.create_task(c.async_stop_history_refresh())
                await asyncio.sleep(0)
                stop.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await stop
                assert c._history_refresh_task is old and not old.done()
            removal = asyncio.create_task(unload_then_remove() if route == "unload_first" else remove(hass, entry))
            await asyncio.sleep(0)
            assert not removal.done()
            assert disk[file_key] == "previous archive" and not events
            assert c.request_history_refresh() is None
            assert c._history_refresh_task is old and not old.done()
        finally:
            release.set()
        await asyncio.wait_for(removal, timeout=2)
        c.start_history_refresh()  # Stale owner callbacks cannot reopen it.
        assert c._history_refresh_task is None
        assert events == ["write completed", "archive removed"]
        assert file_key not in disk

    _run(scenario())


def test_temperature_archive_does_not_schedule_a_final_write_while_ha_stops(monkeypatch):
    estimator, clock, _, weather = _temperature_archive_fixture(monkeypatch)
    recent = clock[0] - timedelta(days=2)
    _install_fake_recorder(monkeypatch, {weather: [_weather_row(recent, 18.)]}, {})
    store = _OutdoorTemperatureStore()
    c = estimator(store)
    c.hass.is_stopping = True
    snapshot = _run(_finish_weather_refresh(c))
    assert snapshot.historical_temps == [(recent, 18.)]
    assert store.saves == 0
