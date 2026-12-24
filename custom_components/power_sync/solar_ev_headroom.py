"""Bounded discovery of solar hidden by a native site-export limit.

This grants temporary permission to the existing curtailment writer. It never
executes vehicle commands, manufactures surplus, or resumes a lease after reload.
"""
from __future__ import annotations

import asyncio
import math
import time
from uuid import uuid4
from datetime import datetime, timedelta, timezone


def candidate_token(state):
    params = state.get("params") or {}
    owner = state.get("ownership") or {}
    return tuple(params.get(key) for key in ("dynamic_mode", "owner_mode", "vehicle_vin", "charger_type", "logical_vehicle_id", "active_logical_vehicle_id")) + tuple(
        owner.get(key) for key in ("owner", "owner_mode", "session_id", "ownership_generation", "started_at")
    )


def shared_candidate_current(hass, entry, vehicle_id, state):
    """Require the originating shared profile and physical lease to remain current."""
    params = state.get("params") or {}
    if params.get("charger_type") not in ("generic", "sigenergy"):
        return True
    from .automations.shared_loadpoint import binding_for_entry, resolve_shared_loadpoint_command
    if not params.get("shared_loadpoint_binding") and binding_for_entry(entry) is None:
        return True
    from .automations.ev_ownership import get_ev_ownership, owner_family
    profile = params.get("active_logical_vehicle_id") or params.get("logical_vehicle_id")
    resolved = resolve_shared_loadpoint_command(hass, entry, profile, params)
    if resolved is None or resolved.get("vehicle_id") != vehicle_id:
        return False
    lease_id, lease = get_ev_ownership(hass, entry, vehicle_id)
    return bool(lease_id == vehicle_id and lease and lease.get("owner") == "powersync"
                and lease.get("active_profile_id") == profile
                and owner_family(lease.get("owner_mode")) == owner_family(
                    params.get("owner_mode") or params.get("dynamic_mode")))


def solar_discovery_status(entry_data, states, is_current, ownership=None, *, clock=time.monotonic):
    """Read live discovery deadlines without polling or changing a controller."""
    now = clock()
    trials = {}

    def add(loadpoint_id, state, deadline):
        remaining = deadline - now
        if (remaining <= 0 or states.get(loadpoint_id) is not state
                or not state.get("active") or state.get("pending_stop")
                or state.get("stop_outcome") or not is_current(loadpoint_id, state)):
            return
        params = state.get("params") or {}
        vehicle_id = (params.get("active_logical_vehicle_id")
                      or params.get("logical_vehicle_id") or loadpoint_id)
        trials.setdefault(loadpoint_id, {
            "loadpoint_id": loadpoint_id, "vehicle_id": vehicle_id,
            "remaining_seconds": remaining,
        })

    native = entry_data.get("solar_ev_headroom")
    if native is not None and native.trial_is_current() and native.lease.get("released_at") is not None:
        loadpoint_id, state, token = native.lease["candidate"]
        if token == candidate_token(state):
            add(loadpoint_id, state, native.lease["deadline"])
    legacy = entry_data.get("solar_ev_load_probe")
    if legacy and legacy["phase"] == "trial":
        add(legacy["vehicle_id"], legacy["state"], legacy["deadline"])
    if ownership is not None:
        for loadpoint_id, state in states.items():
            retest = state.get("_zero_export_active_retest")
            if (retest and retest["session"] == state.get("session_id")
                    and retest["lease"] is not None and retest["lease"] is ownership(loadpoint_id)):
                add(loadpoint_id, state, retest["deadline"])
    return list(trials.values())


def usable_discovery_sample(status, *, now=None, min_soc: float = 99):
    """Require an advancing-capable native sample, not cached control intent."""
    now = now or datetime.now(timezone.utc)
    at = status.get("site_observed_at")
    if not isinstance(at, datetime) or at.tzinfo is None:
        return False
    age = (now - at).total_seconds()
    if not 0 <= age <= 90:
        return False
    values = [status.get(k) for k in ("battery_soc", "solar_power", "grid_power", "battery_power")]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        return False
    soc, solar, grid, battery = values
    return (min_soc <= soc <= 100 and solar > 50 and -100 <= grid <= 100 and battery <= 50
            and status.get("native_zero_export") is True
            and not status.get("ac_production_curtailed"))


def active_load_retest_sample(status, at, now, paired_w, ev_kw):
    """Read the same active EV and site sample; never use fleet-only power."""
    if not isinstance(at, datetime) or at.tzinfo is None or not 0 <= (now - at).total_seconds() <= 30:
        return None
    load_w = status.get("site_load_power")
    if load_w is None and status.get("home_load_basis", "includes_ev") == "includes_ev":
        load_w = status.get("load_power")
    pv_w = status.get("solar_power")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
           for value in (paired_w, ev_kw, load_w, pv_w)):
        return None
    if paired_w <= 50 or load_w < paired_w or pv_w <= 50 or abs(ev_kw * 1000 - paired_w) > 150:
        return None
    return at, paired_w, pv_w, load_w - paired_w


def active_load_retest_supported(baseline, sample, *, deficit_kw, household_adjusted=False,
                                redirected_export_w=0.0):
    """A command or a fresh EV sample alone does not prove extra solar."""
    _, old_ev, old_pv, old_house = baseline
    _, ev, pv, house = sample
    household_delta = house - old_house
    if household_adjusted:
        # Caller must establish a balanced power sample at both ends, no
        # paid shortfall, and no loss of protected battery uptake.
        pv_response = pv - old_pv - household_delta + redirected_export_w
    elif abs(household_delta) <= 150:
        pv_response = pv - old_pv
    else:
        return False
    return bool(deficit_kw is not None and deficit_kw <= 0 and ev - old_ev >= 60
                and pv_response >= ev - old_ev - 80)


def price_solar_load_sample(status, meter, now, *, reserve_kw):
    """Pair the configured EV meter with a balanced zero-export site sample."""
    if (not meter or status.get('native_zero_export') is not True
            or status.get('ac_production_curtailed')):
        return None
    site_at = status.get('site_measured_at') or status.get('site_observed_at')
    ev_kw, ev_at = meter
    if (not all(isinstance(t, datetime) and t.utcoffset() is not None for t in (site_at, ev_at))
            or not all(0 <= (now - t).total_seconds() <= 30 for t in (site_at, ev_at))
            or abs((site_at - ev_at).total_seconds()) > 5):
        return None
    pv, grid, battery = (status.get(k) for k in ('solar_power', 'grid_power', 'battery_power'))
    load = status.get('site_load_power')
    if load is None and status.get('home_load_basis', 'includes_ev') == 'includes_ev':
        load = status.get('load_power')
    if (not all(type(x) in (int, float) and math.isfinite(x)
                for x in (pv, grid, battery, load, ev_kw, reserve_kw))
            or min(pv, ev_kw, reserve_kw) < 0 or load < ev_kw * 1000
            or abs(pv + grid + battery - load) > 150):
        return None
    house = load - ev_kw * 1000
    usable = max(0., (pv - house - max(reserve_kw * 1000, -battery)) / 1000)
    return site_at, ev_at, ev_kw, pv / 1000, grid / 1000, battery / 1000, house / 1000, usable


def price_solar_load_result(before, after, *, dispatched_at):
    """Prove extra PV on independent post-write clocks, not grid or battery substitution."""
    if not before or not after:
        return None
    site_at, ev_at, ev, pv, _, battery, house, usable = after
    if (site_at <= max(before[0], dispatched_at) or ev_at <= max(before[1], dispatched_at)
            or ev - before[2] < .06 or pv - before[3] < ev - before[2] - .08
            or abs(house - before[6]) > .15 or battery > max(.05, before[5] + .05)
            or battery - before[5] > .05 or usable <= before[7] + .05):
        return None
    return min(usable, ev)


def price_solar_probe_amps(sample, *, amps, max_amps, kw_per_amp, grid_limit_kw,
                          inverter_limit_kw, reserve_kw, tried):
    """Permit at most one increment, even if it draws entirely from the grid."""
    if (not sample or tried or not 0 < amps < max_amps
            or not all(type(v) in (int, float) and math.isfinite(v) and v > 0
                       for v in (kw_per_amp, grid_limit_kw, inverter_limit_kw))):
        return None
    _, _, ev, pv, grid, battery, house, _ = sample
    if (pv <= .05 or battery > .05 or -battery + .05 < reserve_kw
            or max(0., grid) + kw_per_amp > grid_limit_kw
            or house + max(ev + kw_per_amp, (amps + 1) * kw_per_amp) > inverter_limit_kw):
        return None
    return amps + 1


def solar_trial_paid_shortfall(before, after, dispatched_at):
    """Prove an incremental grid shortfall without losing the incumbent PV."""
    if not before or not after:
        return None
    site_at, ev_at, ev, pv, grid, battery, house, usable = after
    if (min(site_at, ev_at) < dispatched_at + timedelta(seconds=15)
            or site_at <= before[0] or ev_at <= before[1] or ev - before[2] < .06
            or abs(house - before[6]) > .15 or abs(battery - before[5]) > .05
            or battery > .05 or abs(pv - before[3]) > .08
            or before[7] + .05 < before[2] or usable + .05 < before[2]
            or grid - max(before[4], 0.) < .06):
        return None
    return min(before[2], usable)


def claim_price_solar_discovery(runtime, scope):
    """A replacement solve or meter jitter cannot rearm discovery in a slot."""
    session, selector, start, _ = scope
    previous = runtime.get('_price_solar_discovery_scope')
    if previous and previous[:2] == (session, selector):
        if previous[2].timestamp() >= start.timestamp():
            return False
    runtime['_price_solar_discovery_scope'] = scope
    return True


def finish_price_solar_probe(probe, sample, now):
    if now >= probe['deadline']:
        return True, None
    settled = probe['sent_at'] + timedelta(seconds=15)
    if not sample or min(sample[:2]) < settled:
        return False, None
    return True, price_solar_load_result(probe['sample'], sample, dispatched_at=probe['sent_at'])


def price_solar_replan_pv_w(observation, scope, live, now):
    """Keep the originally measured PV input, or reject it; don't chase noisy watts."""
    if not observation or observation[0] != scope or not live:
        return None
    _, observed, usable = observation
    if (not 0 <= (now - observed[0]).total_seconds() <= 75
            or live[0] < observed[0] or live[1] < observed[1]
            or live[7] + .1 < min(usable, live[2]) or live[3] + .3 < observed[3]
            or abs(live[6] - observed[6]) > .15 or live[5] > .05):
        return None
    return observed[3] * 1000


def solar_retry_forecast(snapshot, now):
    """Average potential PV (watts) over two consecutive absolute 5-min windows."""
    if snapshot is None:
        return None
    issued, edges, values = snapshot
    if not timedelta(0) <= now - issued <= timedelta(minutes=30) or len(edges) != len(values) + 1:
        return None
    offset = now.timestamp()
    periods = [(left.timestamp(), right.timestamp(), value)
               for left, right, value in zip(edges, edges[1:], values)
               if right.timestamp() > offset and left.timestamp() < offset + 600]
    result = []
    for left in (offset, offset + 300):
        end = left
        weighted = 0.
        for a, b, kw in periods:
            lo, hi = max(a, left), min(b, left + 300)
            if hi <= lo:
                continue
            if lo != end or type(kw) not in (int, float) or not math.isfinite(kw) or kw < 0:
                return None
            weighted += (hi - lo) * kw
            end = hi
        if end != left + 300:
            return None
        result.append(weighted * 1000 / 300)
    return tuple(result)


def idle_load_probe(entry_data, vehicle_id, state, status, *, eligible,
                    min_amps, power_kw, power_available, clock, utcnow, schedule):
    """Bound the legacy zero-export load trial separately from measured surplus.

    Native Sigenergy/Sungrow use restore-first discovery instead. This retains
    the existing load-following bootstrap for other controllers, with one shared
    trial, a real settling deadline, and immediate unsafe-load rejection.
    """
    record = entry_data.get("solar_ev_load_probe")
    now = clock()
    if record and record["phase"] in {"accepted", "cooldown"}:
        if now < record["not_before"]:
            return None
        entry_data.pop("solar_ev_load_probe", None)
        record = None
    if record and record["state"] is not state:
        if record["phase"] == "waiting":
            entry_data.pop("solar_ev_load_probe", None)
            record = None
        elif now < record["not_before"]:
            return None
        else:
            record = None
    if record and record["phase"] in {"trial", "expired"}:
        at = status.get("site_observed_at")
        values = [status.get(key) for key in ("grid_power", "battery_power")]
        valid = (isinstance(at, datetime) and at.tzinfo is not None
                 and 0 <= (utcnow() - at).total_seconds() <= 90
                 and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                         and math.isfinite(v) for v in values))
        unsafe = not valid or values[0] > 100 or values[1] > 50
        if record["phase"] == "expired" or now >= record["deadline"] or unsafe:
            record["phase"] = "expired"
            record["cancel"]()
            if (state.get("current_amps", 0) == 0 and not state.get("charging_started")
                    and not state.get("transport_recovery_pending") and not state.get("stop_outcome")):
                record["phase"] = "cooldown"
                return None
            return 0  # Bypass the ordinary low-surplus stop-delay grace.
        if (at > record["started_at"] and power_available and power_kw > 0.05):
            record["phase"] = "accepted"
            record["cancel"]()
            return None  # Subsequent control uses only measured surplus.
        return min_amps
    if record and record["phase"] in {"accepted", "expired"}:
        return None
    if record and record["phase"] == "waiting" and not eligible:
        state["high_surplus_start"] = None
        entry_data.pop("solar_ev_load_probe", None)
        return None
    if not eligible:
        return None
    at = status.get("site_observed_at")
    if not isinstance(at, datetime) or at.tzinfo is None or not 0 <= (utcnow() - at).total_seconds() <= 90:
        return None
    if record is None:
        record = {
            "state": state, "vehicle_id": vehicle_id, "phase": "waiting",
            "ready_at": now + max(0, float((state.get("params") or {}).get("sustained_surplus_minutes", 2))) * 60,
            "not_before": now,
        }
        entry_data["solar_ev_load_probe"] = record
    if now >= record["ready_at"]:
        record.update(phase="trial", deadline=now + 90, not_before=now + 900, started_at=utcnow())
        record["cancel"] = schedule(record, 90)
    return min_amps


class SolarEVHeadroom:
    """One non-renewable site lease, with durable pending closure and backoff."""

    def __init__(self, *, identity, saved, persist, eligible, reconcile, abort,
                 schedule, current, clock=time.monotonic, utcnow=None, load_eligible=None):
        self.identity = list(identity)
        self.saved = dict(saved) if isinstance(saved, dict) else ({"pending": True, "identity": None} if saved is not None else {})
        self.persist = persist
        self.eligible = eligible
        self.load_eligible = load_eligible if load_eligible is not None else eligible
        self.reconcile = reconcile
        self.abort = abort
        self.schedule = schedule
        self.current = current
        self.clock = clock
        self.utcnow = utcnow or (lambda: datetime.now(timezone.utc))
        self.lease = None
        self.phase = "closing" if self.saved.get("pending") else "closed"
        self.lock = asyncio.Lock()
        self.cancel = None
        self.error = None
        self._abort_running = False
        self.diagnose = None
        self._load_retry_log = None
        self._load_retry_samples = {}
        self._load_export_open = False
        self.receipt = lambda saved: bool(saved.get('ev_abort_id') and
            saved.get('ev_abort_verified') == saved.get('ev_abort_id'))

    def _diagnostic(self, reason, **evidence):
        if self.diagnose is not None:
            try:
                self.diagnose({'event': 'solar_headroom', 'reason': reason,
                               'trace_id': self.saved.get('discovery_id'), **evidence})
            except Exception:
                pass

    def trial_is_current(self):
        return bool(self.current() and self.lease and self.phase in {"discovery", "trial"}
                    and self.clock() < self.lease["deadline"])

    def permits(self):
        """Only the legacy native-limit trial may temporarily permit export."""
        return self.trial_is_current() and not (self.lease or {}).get("load_only", False)

    @property
    def candidate(self):
        return self.lease["candidate"] if self.permits() else None

    def _retry_deadline(self, load_only):
        if not self.saved:
            return None
        # Old load-only records inherited the export-opening cooldown. Do not
        # carry that forward, but still retain any legacy export budget.
        last_deadline = datetime.fromisoformat(self.saved["not_before"])
        if last_deadline.utcoffset() is None:
            raise ValueError("naive retry deadline")
        if not load_only and not self.saved.get("load_only"):
            return last_deadline
        value = self.saved.get("load_not_before" if load_only else "legacy_not_before")
        return datetime.fromisoformat(value) if value is not None else None

    def _trace_load_retry(self, reason, operands, *, allowed=False):
        key = (reason, operands.get('recent_starts'), self.saved.get('discovery_id'))
        if not allowed and self._load_retry_log == key:
            return
        self._load_retry_log = key
        if self.diagnose is not None:
            try:
                self.diagnose({'event': 'decision_check', 'check': 'solar_retry', 'reason': reason,
                               'discovery_trace_id': self.saved.get('discovery_id'),
                               'allowed': allowed, **operands})
            except Exception:
                pass

    def observe_open_export(self):
        """A verified open cap starts a new episode, not a new physical budget."""
        self._load_export_open = True
        self._load_retry_samples.clear()

    def _load_retry_decision(self, status, evidence):
        memo = self.saved.get('load_retry') or {}
        now = self.utcnow()
        recent = [ts for ts in memo.get('starts', ()) if 0 <= now.timestamp() - ts < 900]
        last = memo.get('last') or {}
        obs = evidence['sample_at']
        home, reserve, buffer, minimum = (evidence[key] for key in ('home_w', 'reserve_w', 'buffer_w', 'minimum_w'))
        forecast = evidence.get('forecast')
        pv = status.get('solar_power')
        operands = {'recent_starts': len(recent), 'minimum_w': minimum, 'home_w': home,
                    'protected_w': reserve, 'solar_w': pv, 'grid_w': status.get('grid_power'),
                    'battery_w': status.get('battery_power'),
                    'sample_at': obs.isoformat() if isinstance(obs, datetime) else None}
        if (not isinstance(obs, datetime) or obs.tzinfo is None
                or not timedelta(0) <= now - obs <= timedelta(seconds=30)
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0
                       for v in (home, reserve, buffer, minimum, pv))):
            self._load_retry_samples.clear()
            return 'idle_sample_invalid', operands, None
        if abs(status['grid_power']) > 100 or status['battery_power'] > 50 or pv + 100 < home:
            self._load_retry_samples.clear()
            return 'house_not_solar_supplied', operands, None
        net = pv - home - reserve - buffer
        slope = forecast[1] - forecast[0] if forecast else None
        rising = slope is not None and slope >= 200
        best_net = max(forecast) - home - reserve - buffer if forecast else None
        operands.update(visible_w=net, forecast_first_w=forecast[0] if forecast else None,
                        forecast_second_w=forecast[1] if forecast else None, forecast_change_w=slope,
                        forecast_best_net_w=best_net)
        closed = last.get('closed')
        tracking = self._load_retry_samples
        if tracking.get('closed') != closed or self.saved.get('pending'):
            tracking.clear()
            tracking['closed'] = closed
        if closed is not None and obs.timestamp() <= closed:
            return 'waiting_post_stop_sample', operands, None
        # Compare like with like: preserve a corroborated, at-rest house
        # baseline before the next pulse. A transient during the previous
        # pulse still limits the claimed improvement, but cannot create it.
        idle_load = tracking.setdefault('idle_load', [])
        if idle_load and obs < idle_load[-1][0]:
            idle_load.clear()
        idle_load[:] = [(at, watts) for at, watts in idle_load if obs - at <= timedelta(seconds=90)]
        if not idle_load or obs > idle_load[-1][0]:
            idle_load.append((obs, home))
        pre_probe_home = (min(watts for _, watts in idle_load)
                          if obs - idle_load[0][0] >= timedelta(seconds=30) else None)
        if closed is not None:
            tracking.setdefault('idle_net', net)
        gain = net - tracking.get('idle_net', net)
        if slope is not None and not rising:
            tracking['observed_non_rising'] = True
        prior_forecast = last.get('forecast_first_w')
        new_rise = rising and (tracking.get('observed_non_rising') or not last.get('rising')
                               or (prior_forecast is not None and forecast[0] >= prior_forecast + 200))
        shortfall = last.get('shortfall')
        gap = minimum - shortfall[1] if shortfall else None
        before = last.get('pre_probe_home_w')
        drop = (min(shortfall[0], before) - home if shortfall and isinstance(before, (int, float))
                and not isinstance(before, bool) and math.isfinite(before) and before >= 0 else None)

        def sustained(key, condition):
            if not condition:
                tracking.pop(key, None)
                return False
            first, latest = tracking.get(key, (obs, obs))
            if obs < latest or obs - latest > timedelta(seconds=90):
                first = latest = obs
            tracking[key] = (first, max(latest, obs))
            return obs - first >= timedelta(seconds=30)

        load_trigger = sustained('load', not self._load_export_open and drop is not None and gap is not None and drop >= gap)
        visible_trigger = sustained('visible', gain >= 300)
        operands.update(last_home_w=shortfall[0] if shortfall else None, last_net_w=shortfall[1] if shortfall else None,
                        shortfall_w=gap, load_drop_w=drop, visible_gain_w=gain, load_sustained=load_trigger,
                        visible_sustained=visible_trigger, stop_age_seconds=now.timestamp()-closed if closed is not None else None)
        if len(recent) >= 3 or (len(recent) == 2 and not load_trigger):
            return 'rolling_budget', operands, None
        if closed is not None and now.timestamp() - closed < 120:
            return 'after_stop_cooldown', operands, None
        unknowns = last.get('unknown_count', 0)
        if not last or self._load_export_open:
            if forecast and not rising and best_net < minimum - 400:
                return 'first_forecast_short', operands, None
            reason = 'first_no_forecast' if not forecast else 'first_rising' if rising else 'first_near_minimum'
        elif load_trigger:
            reason = 'load_drop'
        elif visible_trigger:
            reason = 'visible_improvement'
        elif new_rise:
            reason = 'forecast_rising'
        elif unknowns == 1 and closed is not None and now.timestamp() - closed >= 300:
            reason = 'inconclusive_followup'
        elif (evidence.get('standalone') is True and unknowns >= 2 and shortfall is None
              and closed is not None and now.timestamp() - closed >= 900 and forecast
              and min(forecast) - home - reserve - buffer >= minimum + 400):
            # An inconclusive trial is not a measured shortage. Under a
            # strong forecast, recheck at low frequency even if zero export
            # prevents a visible improvement in the idle PV readings.
            reason = 'forecast_recheck'
        else:
            return 'awaiting_change' if forecast else 'awaiting_forecast_or_live_change', operands, None
        return reason, operands, {'starts': recent, 'last': {} if self._load_export_open else last,
                                 'next': {'rising': rising, 'forecast_first_w': forecast[0] if forecast else None,
                                          'pre_probe_home_w': pre_probe_home}}

    async def request(self, candidate, status, *, sustained_seconds=0, baseline_amps=0, baseline_power_kw=0,
                      load_only=False, load_min_soc: float = 99, retry_inputs=None):
        """Only the EV decision loop may request a lease; price polling cannot."""
        async with self.lock:
            if not self.current() or self.lease or self.saved.get("pending"):
                self._diagnostic('headroom_busy')
                return False
            try:
                not_before = None if load_only and retry_inputs is not None else self._retry_deadline(load_only)
                if not_before is not None and self.utcnow() < not_before:
                    self._diagnostic('headroom_cooldown')
                    return False
            except (KeyError, TypeError, ValueError):
                if self.saved:
                    self.error = "invalid retained headroom budget"
                    self._diagnostic('headroom_invalid_budget')
                    return False
            if self.saved and self.saved.get("identity") != self.identity:
                # Only a confirmed closed record may yield to a new source.
                # Pending mutations were rejected above and remain retained.
                self.saved = {}
            min_soc = load_min_soc if load_only else 99
            if not usable_discovery_sample(status, now=self.utcnow(), min_soc=min_soc):
                if load_only and retry_inputs is not None:
                    self._load_retry_samples.clear()
                    self._trace_load_retry('idle_site_ineligible', {})
                    return False
                self._diagnostic('headroom_sample_ineligible')
                return False
            admission = None
            if load_only and retry_inputs is not None:
                retry_reason, retry_operands, retry = self._load_retry_decision(status, retry_inputs)
                if retry is None:
                    self._trace_load_retry(retry_reason, retry_operands)
                    return False
                admission = (retry_reason, retry_operands, retry)
            eligible = self.load_eligible if load_only else self.eligible
            if not await eligible(candidate) or not self.current():
                self._diagnostic('headroom_policy_ineligible')
                return False
            # Bootstrap must fit the user's sustained-surplus timer as well as
            # the existing read/command window. This is a software permission
            # deadline, not a hardware settling guarantee.
            try:
                duration = (90.0 if load_only else max(180.0, float(sustained_seconds) + 150.0)
                            if baseline_amps <= 0 else 120.0)
            except (TypeError, ValueError, OverflowError):
                return False
            if not math.isfinite(duration) or not 0 < duration <= 3600:
                return False
            record = {
                **{key: self.saved[key] for key in ("legacy_not_before", "load_not_before", "load_misses", "load_retry")
                   if key in self.saved},
                "identity": self.identity, "pending": True,
                "vehicle_id": candidate[0], "owner_token": list(candidate[2]),
                "discovery_id": uuid4().hex,
                "not_before": (self.utcnow() + timedelta(seconds=max(900, duration * 6))).isoformat(),
            }
            if load_only:
                legacy = self._retry_deadline(False)
                if legacy is not None:
                    record["legacy_not_before"] = legacy.isoformat()
                record.update(load_only=True, not_before=self.utcnow().isoformat())
            try:
                await self.persist(record)
            except Exception:
                self.error = "could not persist pending headroom restoration"
                self._diagnostic('headroom_persist_failed')
                return False
            self.saved = record
            if (not self.current() or not await eligible(candidate)
                    or not usable_discovery_sample(status, now=self.utcnow(), min_soc=min_soc)):
                self.phase = "closing"
                await self._close_locked(abort=False)
                return False
            self.lease = {
                "candidate": candidate, "deadline": self.clock() + duration,
                "baseline_amps": baseline_amps, "released_at": None,
                "baseline_power_kw": baseline_power_kw,
                "ev_commanded": False,
                "last_sample": None, "last_power": None, "stable": 0,
                "load_only": load_only,
            }
            self.phase = "discovery"
            if admission is not None:
                self.lease['load_retry_admission'] = admission
            admitted_lease = self.lease
            deadline = admitted_lease['deadline']
            self.cancel = self.schedule(duration, lambda: self.expire(admitted_lease, deadline=deadline))
            if load_only:
                self.lease["released_at"] = self.utcnow()
                return True  # The inverter export cap is never released.
            try:
                opened = await self.reconcile(opening=True)
            except Exception:
                opened = False
            if not opened or not self.permits():
                self._diagnostic('headroom_open_failed')
                await self._close_locked(abort=False)
                return False
            self.lease["released_at"] = self.utcnow()
            self._diagnostic('headroom_opened')
            return True

    def abort_id_for_session_stop(self, vehicle_id, state) -> str | None:
        """Bind the original trial to an independently verified physical Stop."""
        candidate = (self.lease or {}).get("candidate")
        abort_id = self.saved.get("ev_abort_id")
        if (not candidate or candidate[0] != vehicle_id or candidate[1] is not state
                or candidate[2] != candidate_token(state)
                or not self.current() or self.saved.get("identity") != self.identity
                or not self.saved.get("pending") or not self.saved.get("ev_abort_pending")
                or self.saved.get("vehicle_id") != vehicle_id
                or tuple(self.saved.get("owner_token") or ()) != candidate[2]
                or not isinstance(abort_id, str) or not abort_id):
            return None
        # Revoke further discovery now; the existing close path still restores
        # the native limit and waits for the matching physical Stop receipt.
        self.phase = "closing"
        return abort_id

    async def command_started(self, candidate, target_power_kw=None):
        """Persist trial cleanup before the existing EV executor may submit."""
        async with self.lock:
            lease = self.lease
            if (lease is None or lease['ev_commanded'] or not self.trial_is_current()
                    or lease["candidate"] is not candidate):
                return False
            eligible = self.load_eligible if lease.get("load_only") else self.eligible
            if not await eligible(candidate):
                return False
            record = {**self.saved, "ev_abort_pending": True,
                      "ev_abort_id": self.saved.get("ev_abort_id") or uuid4().hex}
            admission = lease.get('load_retry_admission')
            if admission is not None:
                memo = admission[2]
                started = self.utcnow().timestamp()
                record['load_retry'] = {'starts': [*memo['starts'], started], 'last': memo['last'],
                                        'pending_start': memo['next']}
            try:
                await self.persist(record)
            except Exception:
                self.error = "could not persist EV trial cleanup"
                return False
            self.saved = record
            if not self.trial_is_current() or not await eligible(candidate):
                return False
            lease["ev_commanded"] = True
            if admission is not None:
                reason, operands, _ = admission
                self._trace_load_retry(reason, {**operands, 'recent_starts': len(record['load_retry']['starts'])},
                                       allowed=True)
                self._load_retry_samples.clear()
                self._load_export_open = False
            self._diagnostic('headroom_commanded')
            lease["commanded_at"] = self.utcnow()
            lease["target_power_kw"] = target_power_kw
            return True

    async def accept_load_trial(self, lease, authorized):
        """Close without a stop only for this exact and separately authorized load."""
        async with self.lock:
            if (self.lease is not lease or not lease.get("load_only") or not self.trial_is_current()
                    or not authorized()):
                return False
            self._diagnostic('headroom_accepted')
            await self._close_locked(abort=False)
            return not self.saved.get("pending")

    def _extend_trial_for(self, lease, seconds):
        deadline = max(lease['deadline'], self.clock() + seconds)
        if deadline > lease['deadline']:
            if self.cancel:
                self.cancel()
            lease['deadline'] = deadline
            # An old timer queued before cancellation cannot revoke this lease.
            self.cancel = self.schedule(deadline - self.clock(), lambda: self.expire(lease, deadline=deadline))

    async def await_load_settlement(self, lease, eligible, *, standalone=False):
        """Allow one readback window for a reduction supported by measured PV."""
        async with self.lock:
            if (self.lease is not lease or not lease.get('load_only') or not self.trial_is_current()
                    or lease.get('load_settling') or not eligible()):
                return False
            lease['load_settling'] = True
            # The initial high-power deadline remains unchanged until after
            # readback of the reduced current. Allow an extra poll for the
            # 15-second meter settling guard and delayed site/charger pairing.
            self._extend_trial_for(lease, 90 if standalone else 60)
            return True

    async def observe(self, candidate, status, *, power_kw, power_available, safe_amps):
        """Close on acceptance or unsafe/expired trials, using fresh site reads."""
        async with self.lock:
            lease = self.lease
            if not lease or lease["candidate"] is not candidate:
                return
            lease["safe_amps"] = safe_amps
            if not self.permits() or not await self.eligible(candidate):
                await self._close_locked(abort=True)
                return
            at = status.get("site_observed_at")
            if (not isinstance(at, datetime) or at.tzinfo is None
                    or at <= lease["released_at"]
                    or (lease["last_sample"] is not None and at <= lease["last_sample"])):
                return
            if not 0 <= (self.utcnow() - at).total_seconds() <= 90:
                await self._close_locked(abort=True)
                return
            values = [status.get(k) for k in ("grid_power", "battery_power")]
            if (any(isinstance(v, bool) or not isinstance(v, (int, float))
                    or not math.isfinite(v) for v in values)
                    or values[0] > 100 or values[1] > 50):
                await self._close_locked(abort=True)
                return
            lease["last_sample"] = at
            if not power_available or not math.isfinite(power_kw) or power_kw <= 0.05:
                return
            if (not lease.get("ev_commanded") or at <= lease["commanded_at"]
                    or power_kw <= lease["baseline_power_kw"] + 0.05):
                return
            self.phase = "trial"
            previous = lease["last_power"]
            lease["stable"] = lease["stable"] + 1 if previous is not None and abs(power_kw - previous) <= 0.1 else 1
            lease["last_power"] = power_kw
            target = lease.get("target_power_kw")
            if lease["stable"] >= 2 or (target is not None and power_kw >= target * 0.8):
                self._diagnostic('headroom_accepted')
                await self._close_locked(abort=False)

    async def expire(self, expected_lease=None, *, deadline=None):
        # Revoke synchronously before waiting for any in-flight writer.
        if expected_lease is not None and self.lease is not expected_lease:
            return
        if deadline is not None and (self.lease or {}).get('deadline') != deadline:
            return
        if not self.lease and not self.saved.get("pending"):
            return
        self._diagnostic('headroom_expired', expiry_trigger='timer' if deadline is not None else 'guard')
        self.phase = "closing"
        async with self.lock:
            if expected_lease is not None and self.lease is not expected_lease:
                return
            await self._close_locked(abort=True)

    async def recover(self):
        """A restart reconciles the pending mutation and never resumes discovery."""
        async with self.lock:
            if self.saved.get("pending") and (self.lease is None or self.phase == "closing"):
                await self._close_locked(abort=bool(self.saved.get("ev_abort_pending")))

    async def close(self):
        if not self.lease and not self.saved.get("pending"):
            return
        self.phase = "closing"
        async with self.lock:
            await self._close_locked(abort=True)

    async def _close_locked(self, *, abort):
        self.phase = "closing"
        if self._abort_running:
            # Let the EV decision unwind its outer command/ownership lock.
            return
        if self.cancel:
            self.cancel()
            self.cancel = None
        if not self.current() or self.saved.get("identity") != self.identity:
            self.error = "headroom restoration remains pending for its original source"
            return
        # Reapply the native limit before waiting on an EV stop, but only
        # when this trial actually acquired authority to mutate that limit.
        closed = True
        if not self.saved.get("load_only"):
            try:
                closed = await self.reconcile(opening=False)
            except Exception:
                closed = False
        abort_ok = True
        receipt_verified = bool(abort and self.receipt(self.saved))
        if receipt_verified:
            self._diagnostic('headroom_stop_verified')
        if abort and (self.saved.get("ev_abort_pending") or (self.lease and self.lease.get("ev_commanded"))) and not receipt_verified:
            # The EV loop owns its command lock before entering this runtime.
            # Timer cleanup must not hold our lock while waiting for that same
            # command lock. Permission is already revoked, admission remains
            # blocked by pending/lease, and competing closers return above.
            self._abort_running = True
            self.lock.release()
            try:
                abort_ok = bool(await self.abort(self.lease or {
                    "candidate": None, "vehicle_id": self.saved.get("vehicle_id"),
                    "owner_token": self.saved.get("owner_token"),
                    "baseline_amps": 0, "safe_amps": 0,
                }))
            except Exception:
                abort_ok = False
            finally:
                await self.lock.acquire()
                self._abort_running = False
            if not self.current() or self.saved.get("identity") != self.identity:
                self.error = "headroom restoration remains pending for its original source"
                return
            if not abort_ok:
                self.error = "EV trial stop remains unconfirmed"
                self._diagnostic('headroom_abort_unconfirmed')
                self.saved = {**self.saved, "ev_abort_pending": True}
                try:
                    await self.persist(self.saved)
                except Exception:
                    pass  # The original pending native mutation is retained.
        if not self.current() or not closed:
            self.error = "native export-limit restoration remains pending"
            self._diagnostic('headroom_restore_unconfirmed')
            return
        if not abort_ok:
            return
        record = {**self.saved, "pending": False, "ev_abort_pending": False}
        result = None
        if record.get("load_only"):
            attempted = bool(self.saved.get("ev_abort_pending"))
            misses = record.get("load_misses", 0)
            misses = misses if type(misses) is int and 0 <= misses <= 3 else 0
            if abort and attempted:
                misses = min(3, misses + 1)
            elif not abort:
                misses = 0
            delay = (300 if misses >= 3 else 120) if abort and attempted else 0
            until = (self.utcnow() + timedelta(seconds=delay)).isoformat()
            record.update(load_misses=misses, load_not_before=until, not_before=until)
            memo = record.get('load_retry') or {}
            if attempted and 'pending_start' in memo:
                shortfall = (self.lease or {}).get('load_retry_shortfall')
                last = {} if not abort else {**memo['pending_start'], 'closed': self.utcnow().timestamp(),
                    'shortfall': shortfall, 'unknown_count': 0 if shortfall else
                    min(2, (memo.get('last') or {}).get('unknown_count', 0) + 1)}
                record['load_retry'] = {'starts': memo['starts'], 'last': last}
                measurement = (self.lease or {}).get('load_retry_measurement') or shortfall
                result = ('result_supported' if not abort else 'result_below_minimum' if shortfall else 'result_inconclusive',
                          {'confirmed_closed_at': self.utcnow().isoformat(),
                           'last_home_w': measurement[0] if measurement else None,
                           'last_net_w': measurement[1] if measurement else None})
        try:
            await self.persist(record)
        except Exception:
            self.error = "could not persist confirmed headroom closure"
            return
        self.saved = record
        self.lease = None
        self.phase = "cooldown"
        self.error = None
        if result is not None:
            self._trace_load_retry(*result, allowed=not abort)
        self._diagnostic('headroom_closed')
