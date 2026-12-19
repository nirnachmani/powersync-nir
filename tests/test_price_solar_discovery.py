"""Meter evidence for a Price Level zero-export load test."""
from datetime import datetime, timedelta, timezone

import pytest


def _readings(at, ev, pv, grid, battery=0, house=0.5):
    return dict(site_measured_at=at, native_zero_export=True, solar_power=pv * 1000,
                grid_power=grid * 1000, battery_power=battery * 1000,
                site_load_power=(house + ev) * 1000)


@pytest.mark.parametrize('outcome', ['all_pv', 'partial_pv', 'stale', 'same_sample',
                                    'house_changed', 'battery_diverted', 'grid_only', 'production_stopped'])
def test_price_solar_discovery_measures_ev_solar_without_spending_reserve(outcome):
    from test_solar_ev_headroom import module

    price_solar_load_sample = module.price_solar_load_sample
    price_solar_load_result = module.price_solar_load_result

    at = datetime.now(timezone.utc)
    later = at + timedelta(seconds=12)
    before = _readings(at, 4.0, 4.5, 1, -1)  # 3 kW EV solar, 1 kW protected ESS charge
    after = _readings(later, 5.0, 6.5, 0, -1)
    sample_at = later
    expected = {'all_pv': 5., 'partial_pv': 4.0}.get(outcome)
    if outcome == 'partial_pv':
        after = _readings(later, 5., 5.5, 1., -1)
    elif outcome == 'stale':
        sample_at = later - timedelta(seconds=6)
    elif outcome == 'same_sample':
        after = _readings(at, 5., 6.5, 0, -1)
        sample_at = at
    elif outcome == 'house_changed':
        after = _readings(later, 5., 6.8, 0, -1, house=.8)
    elif outcome == 'battery_diverted':
        after = _readings(later, 5., 5.5, 0)
    elif outcome == 'grid_only':
        after = _readings(later, 5., 4.5, 2., -1)
    elif outcome == 'production_stopped':
        after['ac_production_curtailed'] = True
    first = price_solar_load_sample(before, (4., at), at, reserve_kw=1.)
    second = price_solar_load_sample(after, (5., sample_at), later, reserve_kw=1.)
    result = price_solar_load_result(first, second, dispatched_at=at + timedelta(seconds=1))
    assert result == expected


@pytest.mark.parametrize('change,expected', [(None, 23), ('no_grid_room', None),
    ('no_ac_room', None), ('at_limit', None), ('battery_discharge', None), ('already_tried', None)])
def test_price_probe_adds_only_one_amp_with_worst_case_site_headroom(change, expected):
    from test_solar_ev_headroom import module

    at = datetime.now(timezone.utc)
    live = _readings(at, 5., 3.5, 2.)
    if change == 'battery_discharge':
        live.update(battery_power=120, grid_power=1880)
    sample = module.price_solar_load_sample(live, (5., at), at, reserve_kw=0.)
    assert module.price_solar_probe_amps(sample, amps=22, max_amps=22 if change == 'at_limit' else 32,
        kw_per_amp=.23, grid_limit_kw=2.2 if change == 'no_grid_room' else 10.,
        inverter_limit_kw=5.7 if change == 'no_ac_room' else 10.,
        reserve_kw=0., tried=change == 'already_tried') == expected


def test_price_probe_compares_fresh_meter_clocks_and_cannot_renew_the_slot():
    from test_solar_ev_headroom import module

    at = datetime.now(timezone.utc)
    scope = ('session', 'selector', at, 8.)
    changed_grant_same_slot = ('session', 'selector', at, 8.)
    runtime = {}
    assert module.claim_price_solar_discovery(runtime, scope)
    assert not module.claim_price_solar_discovery(runtime, changed_grant_same_slot)
    assert module.claim_price_solar_discovery(runtime, (*scope[:2], at + timedelta(minutes=5), 8.))
    # Reordered old ticks cannot reopen a previous slot.
    assert not module.claim_price_solar_discovery(runtime, scope)


def test_price_probe_ends_on_fresh_evidence_or_deadline():
    from test_solar_ev_headroom import module

    at = datetime.now(timezone.utc)
    first = module.price_solar_load_sample(_readings(at, 5., 3.5, 2.), (5., at), at, reserve_kw=0.)
    probe = dict(sample=first, sent_at=at, deadline=at + timedelta(seconds=30))
    later = at + timedelta(seconds=17)
    post = module.price_solar_load_sample(_readings(later, 5.23, 5.73, 0.), (5.23, later), later,
                                         reserve_kw=0.)
    assert module.finish_price_solar_probe(probe, first, later) == (False, None)
    assert module.finish_price_solar_probe(probe, None, probe['deadline']) == (True, None)
    assert module.finish_price_solar_probe(probe, post, later) == (True, pytest.approx(5.23))


def test_price_solar_replan_revalidates_the_measured_surplus_without_replacing_it_on_jitter():
    from test_solar_ev_headroom import module

    at = datetime.now(timezone.utc)
    later = at + timedelta(seconds=20)
    scope = ('session', 'selector', at, 8.)
    first = module.price_solar_load_sample(_readings(at, 5., 6.5, 0., -1.), (5., at), at, reserve_kw=1.)
    good = module.price_solar_load_sample(_readings(later, 5., 6.46, .04, -1.), (5., later), later, reserve_kw=1.)
    cloud = module.price_solar_load_sample(_readings(later, 5., 5.5, 1., -1.), (5., later), later, reserve_kw=1.)
    observation = (scope, first, 5.)
    assert module.price_solar_replan_pv_w(observation, scope, good, later) == 6500.
    assert module.price_solar_replan_pv_w(observation, scope, cloud, later) is None
    assert module.price_solar_replan_pv_w(observation, (*scope[:3], 9.), good, later) is None


@pytest.mark.parametrize('case', ['no_response', 'extra_solar', 'stale', 'house_change', 'battery_used', 'no_ev_response'])
def test_running_solar_proves_a_paid_shortfall_only_after_a_settled_load_step(case):
    from test_solar_ev_headroom import module

    at = datetime.now(timezone.utc)
    later = at + timedelta(seconds=20)
    before = module.price_solar_load_sample(_readings(at, 5., 6.5, 0., -1.), (5., at), at, reserve_kw=1.)
    pv = 6.73 if case == 'extra_solar' else 6.5
    ev = 5. if case == 'no_ev_response' else 5.23
    battery = -.8 if case == 'battery_used' else -1.
    house = .8 if case == 'house_change' else .5
    sample_at = at if case == 'stale' else later
    after = module.price_solar_load_sample(_readings(sample_at, ev, pv, house + ev - pv - battery, battery, house),
                                         (ev, sample_at), later, reserve_kw=1.)
    result = module.solar_trial_paid_shortfall(before, after, at + timedelta(seconds=1))
    assert result == (5. if case == 'no_response' else None)
