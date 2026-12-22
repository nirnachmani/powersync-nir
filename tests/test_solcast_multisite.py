"""Regression tests for transactional multi-resource Solcast aggregation."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import aiohttp
import pytest


ROOT = Path(__file__).resolve().parent.parent
COORDINATOR_PATH = ROOT / "custom_components/power_sync/coordinator.py"
NOW = datetime(2026, 10, 10, 0, 5, tzinfo=timezone(timedelta(hours=10)))


def _load_proxy_helpers():
    spec = importlib.util.spec_from_file_location("_solcast_proxy_test", COORDINATOR_PATH.with_name("solcast_proxy.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _FrozenDtUtil:
    @staticmethod
    def now() -> datetime:
        return NOW

    @staticmethod
    def utcnow() -> datetime:
        return NOW.astimezone(timezone.utc)

    @staticmethod
    def as_local(value: datetime) -> datetime:
        return value.astimezone(NOW.tzinfo)


class _Logger:
    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    info = debug
    warning = debug
    error = debug


class _UpdateCoordinator:
    @property
    def update_interval(self):
        return self._update_interval

    @update_interval.setter
    def update_interval(self, interval):
        self._update_interval = interval


def _coordinator_class():
    tree = ast.parse(COORDINATOR_PATH.read_text())
    source = COORDINATOR_PATH.read_text()
    class_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "SolcastForecastCoordinator"
    )
    class_source = ast.get_source_segment(source, class_node)
    assert class_source is not None
    namespace = {
        "Any": Any,
        "DataUpdateCoordinator": _UpdateCoordinator,
        "DEFAULT_SOLCAST_ESTIMATE_TYPE": "estimate",
        "DOMAIN": "power_sync",
        "Store": object,
        "UpdateFailed": RuntimeError,
        "_LOGGER": _Logger(),
        "_SOLCAST_ESTIMATE_FIELDS": {
            "estimate": ("pv_estimate", "pv_estimate10", "pv_estimate50"),
            "estimate10": ("pv_estimate10", "pv_estimate", "pv_estimate50"),
            "estimate90": ("pv_estimate90", "pv_estimate", "pv_estimate50"),
        },
        "aiohttp": aiohttp,
        "asyncio": asyncio,
        "quote": quote,
        "solcast_proxy": _load_proxy_helpers(),
        "datetime": datetime,
        "dt_util": _FrozenDtUtil,
        "timedelta": timedelta,
    }
    imports = [ast.unparse(node) for node in tree.body if isinstance(node, ast.Import)
               and any(alias.name == "hashlib" for alias in node.names)]
    exec("\n".join(["from __future__ import annotations", *imports, class_source]), namespace)
    return namespace["SolcastForecastCoordinator"]


def _period(period_end: str, value: float) -> dict[str, Any]:
    return {"period_end": period_end, "pv_estimate": value}


def _make_coordinator(responses: list[list[dict[str, Any]] | None], calls: int = 2):
    coordinator_class = _coordinator_class()
    coordinator = object.__new__(coordinator_class)
    coordinator._resource_ids = ["site-a", "site-b"]
    coordinator._estimate_type = "estimate"
    coordinator._api_calls_date = _FrozenDtUtil.utcnow().strftime("%Y-%m-%d")
    coordinator._api_calls_today = calls
    coordinator._rate_limited = False
    coordinator._daily_forecast_date = None
    coordinator._daily_forecast_kwh = None
    coordinator._daily_forecast_peak_kw = None
    coordinator._startup_cache_checked = False
    coordinator._direct_cache_refresh_pending = False
    coordinator._budget_interval = coordinator.update_interval = timedelta(hours=6)
    coordinator.data = None
    saved: list[dict[str, Any]] = []
    scheduled: list[asyncio.Task[Any]] = []
    tracked = 0

    async def no_external():
        return None

    async def fetch(_resource_id: str):
        return responses.pop(0)

    async def save(data: dict[str, Any]) -> None:
        saved.append(data)

    def track() -> None:
        nonlocal tracked
        tracked += 1
        coordinator._api_calls_today += 1

    def create_task(coro):
        scheduled.append(asyncio.create_task(coro))

    coordinator.hass = SimpleNamespace(async_create_task=create_task)
    coordinator._scheduled = scheduled
    coordinator._try_read_from_solcast_integration = no_external
    coordinator._fetch_forecast_for_resource = fetch
    coordinator._save_forecast_cache = save
    coordinator._track_api_call = track
    return coordinator, saved, lambda: tracked


class _ProxyResponse:
    def __init__(self, status=200, headers=None, rows=None):
        self.status = status
        self.headers = headers or {}
        self.rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def json(self, **_):
        return {"forecasts": self.rows}


def _proxy_coordinator(responses):
    coordinator, saved, tracked = _make_coordinator([])
    coordinator._api_key = "synthetic-example-key"
    coordinator._custom_url = "https://proxy.example.test/cache"
    coordinator._proxy_discovered = False
    coordinator._proxy_schedule = None
    coordinator._proxy_state = None
    coordinator._next_proxy_refresh_at = None
    coordinator._proxy_mode = False
    coordinator._verify_proxy_ssl = True
    coordinator._endpoint_error = None
    requests = []

    def get(url, **kwargs):
        requests.append((url, kwargs))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    coordinator._session = SimpleNamespace(get=get)
    return coordinator, saved, tracked, requests


def _run_update(coordinator):
    async def run():
        result = await coordinator._async_update_data()
        if coordinator._scheduled:
            await asyncio.gather(*coordinator._scheduled)
            coordinator._scheduled.clear()
        return result

    return asyncio.run(run())


class _ForecastStore:
    data: dict[str, Any] | None = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


def _direct_with_store(store, value, *, sites=("site-a", "site-b"), rows=None):
    if rows is None:
        rows = [_period("2026-10-10T00:30:00+10:00", value),
                _period("2026-10-10T01:30:00+10:00", 2 * value)]
    coordinator, _, tracked = _make_coordinator([rows] * len(sites), calls=4)
    coordinator._resource_ids = list(sites)
    coordinator._api_key = "synthetic-account-key"
    coordinator._verify_proxy_ssl = True
    coordinator._budget_interval = coordinator.update_interval = timedelta(hours=3 if len(sites) == 1 else 6)
    coordinator._api_calls_date = None
    coordinator._rate_limit_store = SimpleNamespace(async_load=lambda: asyncio.sleep(
        0, result={"date": _FrozenDtUtil.utcnow().strftime("%Y-%m-%d"), "calls": 4},
    ))
    coordinator._forecast_store = store
    # Exercise the shipped save and load routines across coordinator instances.
    del coordinator._save_forecast_cache
    return coordinator, tracked


@pytest.mark.parametrize("sites", [("site-a",), ("site-a", "site-b")])
def test_direct_solcast_restart_reuses_forecast_until_original_due_time(monkeypatch, sites):
    store = _ForecastStore()
    first, tracked = _direct_with_store(store, 2, sites=sites)
    first_result = _run_update(first)
    assert tracked() == len(sites)
    assert "synthetic-account-key" not in repr(store.data)

    later = NOW + timedelta(hours=1)
    monkeypatch.setattr(_FrozenDtUtil, "now", lambda: later)
    monkeypatch.setattr(_FrozenDtUtil, "utcnow", lambda: later.astimezone(timezone.utc))
    for _ in range(2):
        restarted, tracked = _direct_with_store(store, 9, sites=sites)
        restarted.data = _run_update(restarted)
        assert tracked() == 0 and restarted._api_calls_today == 4
        assert restarted.data["current_estimate_kw"] == 4 * len(sites)
        assert restarted.data["today_remaining_kwh"] == 2 * len(sites)
        assert restarted.data["today_forecast_kwh"] == first_result["today_forecast_kwh"]
        assert restarted.data["last_update"] == first_result["last_update"]
        assert restarted.update_interval == restarted._budget_interval - timedelta(hours=1)
        assert store.data is not None
        assert store.data["fetched_at"] == first_result["last_update"].isoformat()

    later = NOW + restarted._budget_interval
    monkeypatch.setattr(restarted, "_fetch_forecast_for_resource", lambda _: asyncio.sleep(
        0, result=[_period((later + timedelta(minutes=30)).isoformat(), 9)],
    ))
    assert _run_update(restarted)["current_estimate_kw"] == 9 * len(sites)
    assert tracked() == len(sites)
    assert restarted.update_interval == restarted._budget_interval


def test_two_site_restart_matches_live_rows_at_optimizer_boundary(monkeypatch):
    from test_load_estimator import _FakeStates, _load_estimator_module

    rows = [_period("2026-10-10T00:30:00+10:00", 6),
            _period("2026-10-10T01:00:00+10:00", 2),
            _period("2026-10-10T01:30:00+10:00", 4),
            _period("2026-10-10T02:00:00+10:00", 1)]
    store = _ForecastStore()
    first, _ = _direct_with_store(store, 0, rows=rows)
    first.data = _run_update(first)
    start = NOW.replace(hour=1, minute=0)
    monkeypatch.setattr(_FrozenDtUtil, "now", lambda: start)
    monkeypatch.setattr(_FrozenDtUtil, "utcnow", lambda: start.astimezone(timezone.utc))
    restarted, cached_calls = _direct_with_store(store, 0, rows=rows)
    restarted.data = _run_update(restarted)
    # An ordinary refresh of the original coordinator receives the identical
    # raw payload from each site, including periods ending on/before start.
    rows_by_site = iter([rows, rows])
    monkeypatch.setattr(first, "_fetch_forecast_for_resource", lambda _: asyncio.sleep(0, result=next(rows_by_site)))
    first.data = _run_update(first)
    fresh, fresh_calls = _direct_with_store(_ForecastStore(), 0, rows=rows)
    fresh.data = _run_update(fresh)
    assert cached_calls() == 0
    assert fresh_calls() == 2
    assert restarted.data["forecasts"] == [_period(row["period_end"], 2 * row["pv_estimate"]) for row in rows[2:]]
    module = _load_estimator_module(monkeypatch)
    monkeypatch.setattr(module.dt_util, "utcnow", _FrozenDtUtil.utcnow)
    for coordinator in (restarted, first, fresh):
        hass = SimpleNamespace(states=_FakeStates([], {}),
                               data={"power_sync": {"entry": {"solcast_coordinator": coordinator}}})
        forecaster = module.SolcastForecaster(hass, interval_minutes=30)
        assert asyncio.run(forecaster.get_forecast(1, start)) == [8000, 2000]
        assert forecaster.last_forecast_source == "solcast"
        assert asyncio.run(forecaster.get_daily_summary(1, start))["today_kwh"] == 5
        assert coordinator.data["today_remaining_kwh"] == 5
        assert coordinator.data["today_forecast_kwh"] == coordinator.data["today_total_kwh"] == 13
        assert coordinator.data["today_peak_kw"] == 12
        assert coordinator.data["current_estimate_kw"] == 8


@pytest.mark.parametrize("change", ["key", "endpoint", "site", "estimate", "due", "day", "future",
                                     "legacy", "proxy", "bad_rows", "elapsed"])
def test_direct_solcast_restart_fetches_when_cache_cannot_be_reused(change):
    store = _ForecastStore()
    first, _ = _direct_with_store(store, 2, sites=("site-a",))
    _run_update(first)
    assert store.data is not None
    restarted, tracked = _direct_with_store(store, 9, sites=("other-site" if change == "site" else "site-a",))
    if change == "key":
        restarted._api_key = "synthetic-replacement-key"
    elif change == "endpoint":
        restarted.SOLCAST_API_URL = "https://different.example.test"
    elif change == "estimate":
        restarted._estimate_type = "estimate10"
    elif change in {"due", "future"}:
        when = NOW - restarted._budget_interval if change == "due" else NOW + timedelta(seconds=1)
        store.data["fetched_at"] = when.isoformat()
    elif change == "day":
        store.data["date"] = (NOW - timedelta(days=1)).strftime("%Y-%m-%d")
    elif change == "legacy":
        store.data.pop("account")
        store.data.pop("fetched_at")
    elif change == "proxy":
        store.data["source"] = "proxy"
    elif change == "bad_rows":
        store.data["forecasts"] = ["not a period"]
    elif change == "elapsed":
        store.data["forecasts"] = [_period(NOW.isoformat(), 2)]

    assert _run_update(restarted)["current_estimate_kw"] == 9
    assert tracked() == 1
    assert restarted.update_interval == restarted._budget_interval


@pytest.mark.parametrize("provider", ["integration", "proxy", "custom_direct"])
def test_direct_startup_cache_preserves_source_precedence(provider):
    store = _ForecastStore()
    first, _ = _direct_with_store(store, 2)
    _run_update(first)
    assert store.data is not None
    rows = [_period("2026-10-10T01:30:00+10:00", 5)]
    headers = {"x-solcast-proxy": "true", "x-proxy-forecast-mode": "cron",
               "x-proxy-forecast-cron": "20 14 * * *"}
    proxy, _, tracked, requests = _proxy_coordinator(
        [_ProxyResponse(headers=headers), *[_ProxyResponse(headers=headers, rows=rows) for _ in range(2)]]
        if provider == "proxy" else [_ProxyResponse()]
    )
    proxy._forecast_store = store
    # The custom endpoint may now serve as a proxy even if it used to be direct.
    store.data["account"] = proxy._direct_cache_account()
    integration_result = {"available": True, "today_forecast_kwh": 12, "source": "integration"}
    if provider == "integration":
        proxy._try_read_from_solcast_integration = lambda: asyncio.sleep(0, result=integration_result)
    result = _run_update(proxy)
    assert tracked() == 0
    if provider == "integration":
        assert result == integration_result and not requests
    elif provider == "proxy":
        assert result["source"] == "proxy" and result["current_estimate_kw"] == 10
        assert len(requests) == 3 and proxy.update_interval != proxy._budget_interval
    else:
        assert result["source"] == "api" and result["current_estimate_kw"] == 4
        assert len(requests) == 1  # Discovery only, no forecast request.


def test_direct_solcast_quota_warning_names_the_utc_reset(monkeypatch):
    coordinator, _, _ = _make_coordinator([], calls=9)
    store = _ForecastStore()
    coordinator._rate_limit_store = store
    warnings = []
    monkeypatch.setattr(_Logger, "warning", lambda _, message: warnings.append(message))

    async def run():
        type(coordinator)._track_api_call(coordinator)
        await asyncio.gather(*coordinator._scheduled)

    asyncio.run(run())
    assert coordinator._rate_limited
    assert "PowerSync's counter resets at 00:00 UTC" in warnings[0]
    assert store.data == {"date": _FrozenDtUtil.utcnow().strftime("%Y-%m-%d"), "calls": 10}


def test_direct_solcast_provider_429_does_not_promise_a_reset_time(monkeypatch):
    coordinator, _, _, requests = _proxy_coordinator([_ProxyResponse(status=429)])
    store = _ForecastStore()
    coordinator._rate_limit_store = store
    warnings = []
    monkeypatch.setattr(_Logger, "warning", lambda _, message, *args: warnings.append(message % args))

    async def run():
        assert await type(coordinator)._fetch_forecast_for_resource(coordinator, "site-a") is None
        await asyncio.gather(*coordinator._scheduled)

    asyncio.run(run())
    assert len(requests) == 1 and coordinator._rate_limited
    assert store.data == {"date": _FrozenDtUtil.utcnow().strftime("%Y-%m-%d"), "calls": 10}
    assert any("HTTP 429" in warning for warning in warnings)
    assert all("00:00 UTC" not in warning and "tomorrow" not in warning for warning in warnings)


def test_shared_proxy_registers_once_filters_elapsed_periods_and_keeps_complete_cache():
    headers = {"x-solcast-proxy": "true", "x-proxy-forecast-mode": "cron",
               "x-proxy-forecast-cron": "20 14 * * *", "x-proxy-last-success-at": "2026-10-09T14:00:00Z"}
    expiry = "2026-10-10T00:00:00+10:00"
    next_period = "2026-10-10T00:30:00+10:00"
    responses = [_ProxyResponse(headers=headers),
                 _ProxyResponse(headers=headers, rows=[_period(expiry, 9), _period(next_period, 2)]),
                 _ProxyResponse(headers=headers, rows=[_period(expiry, 7), _period(next_period, 1)]),
                 _ProxyResponse(status=429), _ProxyResponse(status=503)]
    coordinator, saved, tracked, requests = _proxy_coordinator(responses)
    result = _run_update(coordinator)
    assert tracked() == 0
    assert result["source"] == "proxy" and result["forecast_issued_at"] == "2026-10-09T14:00:00+00:00"
    assert result["today_remaining_kwh"] == 1.5 and result["current_estimate_kw"] == 3.0
    assert result["forecast_periods"] == 1 and saved == [result]
    assert coordinator.update_interval == timedelta(minutes=15, seconds=30)
    assert all(url.startswith("https://proxy.example.test/cache/rooftop_sites") for url, _ in requests)
    assert all(kwargs["allow_redirects"] is False and kwargs["ssl"] is True and
               kwargs["params"]["api_key"] == "synthetic-example-key" for _, kwargs in requests)
    coordinator.data = result
    assert _run_update(coordinator) is result
    assert coordinator.endpoint_status["rate_limited"] is True
    assert coordinator.endpoint_status["api_daily_limit"] is None
    assert sum(url.endswith("/rooftop_sites") for url, _ in requests) == 1


def test_proxy_discovery_outage_does_not_expose_request_url():
    coordinator, _, tracked, _ = _proxy_coordinator([
        aiohttp.ClientConnectionError("synthetic-example-key in the outgoing URL"),
    ])
    coordinator.data = {"available": True, "resource_ids": ["site-a", "site-b"]}
    assert _run_update(coordinator) is coordinator.data
    assert coordinator.update_interval == timedelta(minutes=5) and tracked() == 0
    assert "synthetic-example-key" not in str(coordinator.endpoint_status)


def test_direct_uses_bearer_and_no_proxy_query_key():
    coordinator, _, _, requests = _proxy_coordinator([_ProxyResponse(rows=[])])
    coordinator._custom_url = ""
    asyncio.run(coordinator.__class__._fetch_forecast_for_resource(coordinator, "site-a"))
    url, kwargs = requests[0]
    assert url == "https://api.solcast.com.au/rooftop_sites/site-a/forecasts"
    assert kwargs["headers"]["Authorization"] == "Bearer synthetic-example-key"
    assert "api_key" not in kwargs["params"] and "ssl" not in kwargs


def test_exhausted_quota_resets_before_cached_return_on_new_utc_day():
    coordinator, saved, tracked = _make_coordinator([
        [_period("2026-10-10T01:00:00+10:00", 2.0)],
        [_period("2026-10-10T01:00:00+10:00", 1.0)],
    ], calls=10)
    coordinator._api_calls_date = (
        _FrozenDtUtil.utcnow() - timedelta(days=1)
    ).strftime("%Y-%m-%d")
    coordinator._rate_limited = True
    coordinator._rate_limit_verified = True
    coordinator.data = {
        "available": True, "resource_ids": ["site-a", "site-b"],
        "forecasts": [_period("2026-10-10T01:00:00+10:00", 9.0)],
    }

    result = _run_update(coordinator)

    assert tracked() == 2  # Fetch again, rather than returning yesterday's cache.
    assert coordinator._api_calls_today == 2
    assert coordinator._rate_limited is False
    assert coordinator._api_calls_date == _FrozenDtUtil.utcnow().strftime("%Y-%m-%d")
    assert result["forecasts"][0]["pv_estimate"] == 3.0
    assert len(saved) == 1


def test_secondary_empty_response_never_publishes_single_site_forecast():
    coordinator, saved, tracked = _make_coordinator(
        [
            [_period("2026-10-10T01:00:00+10:00", 4.58)],
            [],
        ]
    )

    result = _run_update(coordinator)

    assert result == {"available": False}
    assert saved == []
    assert tracked() == 2
    assert coordinator._daily_forecast_date is None
    assert coordinator._daily_forecast_kwh is None


def test_misaligned_secondary_response_is_not_combined():
    coordinator, saved, _tracked = _make_coordinator(
        [
            [_period("2026-10-10T01:00:00+10:00", 4.58)],
            [_period("2026-10-10T01:30:00+10:00", 8.44)],
        ]
    )

    result = _run_update(coordinator)

    assert result == {"available": False}
    assert saved == []


def test_complete_multi_resource_response_is_combined_and_cached():
    coordinator, saved, tracked = _make_coordinator(
        [
            [_period("2026-10-10T01:00:00+10:00", 4.58)],
            [_period("2026-10-10T01:00:00+10:00", 8.44)],
        ]
    )

    result = _run_update(coordinator)

    assert result["available"] is True
    assert result["today_forecast_kwh"] == 6.51
    assert result["forecasts"] == [_period("2026-10-10T01:00:00+10:00", 13.02)]
    assert result["resource_ids"] == ["site-a", "site-b"]
    assert saved == [result]
    assert tracked() == 2


def test_mixed_estimate_fallback_fields_are_normalized_before_aggregation():
    coordinator, saved, _tracked = _make_coordinator(
        [
            [_period("2026-10-10T01:00:00+10:00", 4.58)],
            [{"period_end": "2026-10-10T01:00:00+10:00", "pv_estimate10": 8.44}],
        ]
    )

    result = _run_update(coordinator)

    assert result["available"] is True
    assert result["today_forecast_kwh"] == 6.51
    assert result["forecasts"] == [
        _period("2026-10-10T01:00:00+10:00", 13.02)
    ]
    assert saved == [result]


def test_secondary_failure_preserves_only_a_known_complete_fallback():
    coordinator, saved, _tracked = _make_coordinator(
        [
            [_period("2026-10-10T01:00:00+10:00", 4.58)],
            None,
        ]
    )
    coordinator.data = {
        "available": True,
        "today_forecast_kwh": 13.02,
        "resource_ids": ["site-a", "site-b"],
    }

    result = _run_update(coordinator)

    assert result is coordinator.data
    assert result["today_forecast_kwh"] == 13.02
    assert saved == []


def test_multi_resource_legacy_cache_without_completeness_metadata_is_rejected():
    coordinator, _saved, _tracked = _make_coordinator([], calls=10)
    coordinator._forecast_store = SimpleNamespace(
        async_load=lambda: asyncio.sleep(
            0,
            result={
                "date": NOW.strftime("%Y-%m-%d"),
                "today_forecast_kwh": 13.02,
                "forecasts": [],
                "estimate_type": "estimate",
            },
        )
    )

    restored = asyncio.run(coordinator._restore_forecast_cache())

    assert restored is None
