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


def active_load_retest_supported(baseline, sample, *, deficit_kw):
    """A command or a fresh EV sample alone does not prove extra solar."""
    _, old_ev, old_pv, old_house = baseline
    _, ev, pv, house = sample
    return bool(deficit_kw is not None and deficit_kw <= 0 and ev - old_ev >= 60
                and abs(house - old_house) <= 150 and pv - old_pv >= ev - old_ev - 80)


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

    async def request(self, candidate, status, *, sustained_seconds=0, baseline_amps=0, baseline_power_kw=0,
                      load_only=False, load_min_soc: float = 99):
        """Only the EV decision loop may request a lease; price polling cannot."""
        async with self.lock:
            if not self.current() or self.lease or self.saved.get("pending"):
                self._diagnostic('headroom_busy')
                return False
            try:
                not_before = self._retry_deadline(load_only)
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
                self._diagnostic('headroom_sample_ineligible')
                return False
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
                **{key: self.saved[key] for key in ("legacy_not_before", "load_not_before", "load_misses")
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
            if lease is None or not self.trial_is_current() or lease["candidate"] is not candidate:
                return False
            eligible = self.load_eligible if lease.get("load_only") else self.eligible
            if not await eligible(candidate):
                return False
            record = {**self.saved, "ev_abort_pending": True,
                      "ev_abort_id": self.saved.get("ev_abort_id") or uuid4().hex}
            try:
                await self.persist(record)
            except Exception:
                self.error = "could not persist EV trial cleanup"
                return False
            self.saved = record
            if not self.trial_is_current() or not await eligible(candidate):
                return False
            lease["ev_commanded"] = True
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

    async def await_load_settlement(self, lease, eligible):
        """Allow one readback window for a reduction supported by measured PV."""
        async with self.lock:
            if (self.lease is not lease or not lease.get('load_only') or not self.trial_is_current()
                    or lease.get('load_settling') or not eligible()):
                return False
            lease['load_settling'] = True
            self._extend_trial_for(lease, 60)  # Two normal EV control ticks, not a second trial.
            return True

    async def await_load_plan(self, lease, verified):
        """Once only, hold the measured Solar rate beyond the discovery timer."""
        async with self.lock:
            if (self.lease is not lease or not lease.get("load_only") or not self.trial_is_current()
                    or lease.get("load_verified") or not verified()):
                return
            lease["load_verified"] = True
            self._extend_trial_for(lease, 120)
            self._diagnostic('headroom_waiting_for_solar_plan')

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
        if record.get("load_only"):
            attempted = bool(self.saved.get("ev_abort_pending"))
            verified = bool((self.lease or {}).get("load_verified"))
            misses = record.get("load_misses", 0)
            misses = misses if type(misses) is int and 0 <= misses <= 3 else 0
            if abort and attempted and not verified:
                misses = min(3, misses + 1)
            elif not abort or verified:
                misses = 0
            delay = (300 if misses >= 3 else 120) if abort and attempted else 0
            until = (self.utcnow() + timedelta(seconds=delay)).isoformat()
            record.update(load_misses=misses, load_not_before=until, not_before=until)
        try:
            await self.persist(record)
        except Exception:
            self.error = "could not persist confirmed headroom closure"
            return
        self.saved = record
        self.lease = None
        self.phase = "cooldown"
        self.error = None
        self._diagnostic('headroom_closed')
