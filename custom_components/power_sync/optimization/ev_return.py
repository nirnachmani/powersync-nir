"""Entry-local owner answers and forecast-only home EV demand selection.

A charger, plug or inactive selector is not a location sensor. Suppression
requires a vehicle-bound tracker, never a report from the other logical EV.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..const import DOMAIN
from .ev_history import valid_soc
from .ev_history_recorder import EVHistorySources, presence

RETURN_MODES = ("auto", "not_home", "home_at")
LATE_ARRIVAL_GRACE = timedelta(hours=1)


def _next_morning(now):
    morning = now.replace(hour=10, minute=0, second=0, microsecond=0)
    return morning if morning > now + timedelta(hours=1) else morning + timedelta(days=1)


def _tracker_on_soc_device(registry, soc_id):
    registration = registry.entities.get(soc_id) if soc_id else None
    if not registration or not registration.device_id or getattr(registration, "disabled_by", None):
        return None
    trackers = [entity.entity_id for entity in registry.entities.values()
                if entity.device_id == registration.device_id
                and entity.entity_id.startswith("device_tracker.")
                and not getattr(entity, "disabled_by", None)]
    return EVHistorySources(soc_id, trackers[0]) if len(trackers) == 1 else None


def supported_vehicle_sources(hass, entry, identifiers) -> dict[str, EVHistorySources]:
    """Find only profile-bound or unshared Generic vehicle presence inputs."""
    from ..automations.shared_loadpoint import (
        binding_for_entry, canonical_shared_loadpoint_id, PROFILE_A_ID, PROFILE_B_ID,
    )
    from ..const import CONF_GENERIC_CHARGER_ENABLED, CONF_GENERIC_CHARGER_SOC_ENTITY
    from homeassistant.helpers import entity_registry as er

    binding = binding_for_entry(entry)
    opts = {**entry.data, **entry.options}
    if binding:
        if canonical_shared_loadpoint_id(entry, PROFILE_A_ID) is None:
            return {}
        soc_ids = {key: binding.profile_soc_entity(key) for key in (PROFILE_A_ID, PROFILE_B_ID)}
    elif opts.get(CONF_GENERIC_CHARGER_ENABLED) and "generic_ev" in identifiers:
        soc_ids = {"generic_ev": opts.get(CONF_GENERIC_CHARGER_SOC_ENTITY)}
    else:
        return {}
    if not any(key in identifiers and soc_id for key, soc_id in soc_ids.items()):
        return {}
    registry = er.async_get(hass)
    sources = {key: source for key, soc_id in soc_ids.items()
               if (source := _tracker_on_soc_device(registry, soc_id)) is not None}
    # One tracker cannot independently identify both logical EVs.
    if len(sources) > 1 and len({source.home for source in sources.values()}) != len(sources):
        return {}
    return {key: source for key, source in sources.items() if key in identifiers}


@dataclass(frozen=True)
class ReturnAnswer:
    mode: str
    until: datetime
    set_at: datetime
    flexible: bool = False

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict) or raw.get("mode") not in RETURN_MODES[1:]:
            return None
        try:
            until = datetime.fromisoformat(raw["until"])
            set_at = datetime.fromisoformat(raw["set_at"])
        except (TypeError, ValueError, KeyError):
            return None
        if until.tzinfo is None or set_at.tzinfo is None:
            return None
        return cls(raw["mode"], until, set_at, raw["mode"] == "home_at" and raw.get("flexible") is True)

    def active(self, now):
        if self.flexible:
            return now < _next_morning(self.set_at.astimezone(now.tzinfo))
        return now < self.until + (timedelta(days=1) if self.mode == "home_at" else timedelta())

    def as_dict(self):
        answer = {"mode": self.mode, "until": self.until.isoformat(), "set_at": self.set_at.isoformat()}
        return answer | {"flexible": True} if self.flexible else answer


def build_answer(mode, when, now):
    if mode == "auto":
        return None
    if mode not in RETURN_MODES:
        raise ValueError("Select a supported return mode")
    flexible = mode == "home_at" and when is None
    if mode == "not_home" and when is None:
        when = _next_morning(now)
    elif flexible:
        evening = now.replace(hour=18, minute=0, second=0, microsecond=0)
        when = now if now.hour < 9 else max(now, evening)
    if when is None or when.tzinfo is None:
        raise ValueError("A time with a time zone is required")
    if mode == "not_home" and when <= now:
        raise ValueError("The 'not home until' time must be in the future")
    return ReturnAnswer(mode, when, now, flexible)


class ReturnAnswers:
    """Publish answers only after the entry's Store has saved the new snapshot."""

    def __init__(self, store):
        self._store = store
        self._lock = asyncio.Lock()
        self._answers = None

    async def _load(self):
        if self._answers is None:
            raw = await self._store.async_load()
            self._answers = {vehicle: answer for vehicle, record in (raw.items() if isinstance(raw, dict) else ())
                             if (answer := ReturnAnswer.parse(record)) is not None}
        return self._answers

    async def snapshot(self):
        async with self._lock:
            return dict(await self._load())

    async def _save(self, answers):
        await self._store.async_save({vehicle: answer.as_dict() for vehicle, answer in answers.items()})
        self._answers = answers

    async def set(self, vehicle, answer):
        from ..automations.ev_store_lock import run_ev_store_transaction

        async def write():
            async with self._lock:
                answers = dict(await self._load())
                if answer is None:
                    answers.pop(vehicle, None)
                else:
                    answers[vehicle] = answer
                if answers != self._answers:
                    await self._save(answers)

        await run_ev_store_transaction(self, write)

    async def retire(self, expired):
        """Do not delete a newer answer published since this solve read it."""
        from ..automations.ev_store_lock import run_ev_store_transaction

        async def write():
            async with self._lock:
                current = await self._load()
                keep = {key: answer for key, answer in current.items() if expired.get(key) != answer}
                if keep != current:
                    await self._save(keep)

        await run_ev_store_transaction(self, write)


def answers_for_entry(hass, entry):
    runtime = hass.data[DOMAIN][entry.entry_id]
    answers = runtime.get("ev_return_answers")
    if answers is None:
        from homeassistant.helpers.storage import Store

        answers = ReturnAnswers(Store(hass, 1, f"{DOMAIN}.ev_return.{entry.entry_id}", atomic_writes=True))
        runtime["ev_return_answers"] = answers
    return answers


@dataclass(frozen=True)
class ExpectedReturn:
    arrival: datetime
    soc: float
    source: str = "owner_home_at"


@dataclass(frozen=True)
class AwayDemand:
    plan: Any = None
    use_learned: bool = False
    arrival: ExpectedReturn | None = None


def select_home_demand_plan(vehicle, current_plan, historical_plan, away_demand):
    """Return a plan and whether it is ineligible for adoption/dispatch."""
    decision = away_demand.get(vehicle)
    if decision is not None:
        plan = historical_plan if decision.use_learned else decision.plan
        return plan, plan is not None
    return historical_plan or current_plan, historical_plan is not None


async def collect_away_demand(hass, entry, executor, learned_plans, now):
    """Use the existing detached planner, never change its live state."""
    from ..automations.ev_charging_planner import AutoScheduleState
    from ..automations.shared_loadpoint import binding_for_entry, resolve_active_shared_profile

    vehicles = {key: settings for key, settings in executor._settings.items() if settings.enabled}
    sources = supported_vehicle_sources(hass, entry, vehicles)
    if not sources:
        return {}, {}
    store = answers_for_entry(hass, entry)
    answers = await store.snapshot()
    shared = binding_for_entry(entry)
    selected = resolve_active_shared_profile(hass, entry) if shared else None
    expired, demand, status = {}, {}, {}
    for key, source in sources.items():
        tracker = hass.states.get(source.home)
        raw = getattr(tracker, "state", None)
        home = presence(raw, source.binary)
        answer = answers.get(key)
        if answer is not None and (home is True or not answer.active(now)):
            expired[key], answer = answer, None
        if home is not False:
            continue
        plan, arrival, expected = None, None, None
        reason = "learned" if key in learned_plans else "no_return_evidence"
        if answer is not None:
            reason = "owner_not_home" if answer.mode == "not_home" else "owner_home_at_overdue"
            if answer.mode == "home_at" and (answer.flexible or now <= answer.until + LATE_ARRIVAL_GRACE):
                reason = "owner_home_tonight" if answer.flexible else "owner_home_at"
                arrival = max(now, answer.until)
                level = valid_soc(getattr(hass.states.get(source.soc), "state", None))
                if level is not None and (not shared or key == selected):
                    expected = ExpectedReturn(arrival=arrival, soc=level)
                    state = AutoScheduleState(vehicle_id=key)
                    await executor._regenerate_plan(
                        key, vehicles[key], state, current_soc=level,
                        charger_capability={"capability_known": False}, available_from=arrival,
                    )
                    plan = state.current_plan
        latest = hass.states.get(source.home)
        if (getattr(latest, "state", None) != raw
                or getattr(latest, "last_changed", None) != getattr(tracker, "last_changed", None)):
            continue
        demand[key] = AwayDemand(plan=plan, use_learned=reason == "learned", arrival=expected)
        status[key] = {
            "away": True, "source": reason, "location": str(raw),
            "counts_as_home_demand": plan is not None or expected is not None or reason == "learned",
            "forecast_only": True,
        }
        if arrival is not None:
            status[key]["expected_arrival"] = arrival.isoformat()
        if expected is not None:
            status[key]["expected_arrival_soc"] = expected.soc
        if answer is not None:
            status[key]["owner_answer"] = answer.as_dict()
    if expired:
        await store.retire(expired)
    return demand, status
