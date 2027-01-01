"""HA-facing namespace contract for the restored PowerSync component."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import difflib
import hashlib
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "power_sync"
BASELINE = "v2.12.1363"
BASELINE_COMMIT = "85f99ea62a174cd9153d5ff2ce71023dda2c9a5c"
OPTIMIZATION = Path("custom_components/power_sync/optimization")
COORDINATOR = OPTIMIZATION / "coordinator.py"
LOAD_ESTIMATOR = OPTIMIZATION / "load_estimator.py"
BATTERY_OPTIMIZER = OPTIMIZATION / "battery_optimizer.py"
SOLAR_EXPORT = OPTIMIZATION / "solar_export.py"
# These separately approved plan-explanation modules do not contain optimizer
# control code and therefore do not belong to this baseline corpus.
EXPLANATION_ONLY_MODULES = {
    OPTIMIZATION / "ai_summary.py",
    OPTIMIZATION / "chatgpt_auth.py",
}

# Amber forecast confidence is an explicitly reviewed, Amber-only optimizer
# extension. Keep its source exact rather than admitting arbitrary new modules.
_AMBER_FORECAST_CONFIDENCE_MODULE = (
    OPTIMIZATION / "price_forecast_confidence.py"
)
_AMBER_FORECAST_CONFIDENCE_SHA256 = (
    "17b159de46f810f27d74c24078f88bc5642edf82f39a1bb680b0d35145f414a3"
)

# Exact upstream ad8b870e bounded HA Store writer; not an optimizer control module.
_BOUNDED_ACCOUNTING_STORE_MODULE = OPTIMIZATION / "coalescing_store.py"
_EXPORT_BUYBACK_MODULE = OPTIMIZATION / "export_buyback.py"
_EXPORT_BUYBACK_SHA256 = "d226319c1ebb61223da64866ac033b6c3ed8e2d9c362e839ff56b927d17d681d"
_BOUNDED_ACCOUNTING_STORE_SHA256 = (
    "792662bdf59bc0e6971c99cb2b203fd5ec25b40c44e1d959e04b7251733e9c39"
)

# Opt-in weekday trip history; exact modules and exact, reviewed deltas only.
_HISTORICAL_EV_MODULES = {
    OPTIMIZATION / "ev_history.py": "4cf0de5b1fa59943a36418913253d5116aa735540696b97057d9af01c86eee3a",
    OPTIMIZATION / "ev_history_recorder.py": "c0fd9a4d24742eb36a4438a0e94bebc164191a1865cafaa04c49f269fa0f050d",
}
_TRIP_ADVICE_HISTORY_RECORDER = OPTIMIZATION / "ev_history_recorder.py"
_TRIP_ADVICE_HISTORY_BASE = "4893b4ca2cf936bab39f0906f37123b9cfb013c5"
_TRIP_ADVICE_HISTORY_DELTA = "807eb093b30dcbe29c600304235612e5b2376a8d7d3a612151a03db740047d21"


def _trip_advice_history_diff_is_allowlisted(actual: str) -> bool:
    actual = _before_ev_latency(actual, _TRIP_ADVICE_HISTORY_RECORDER)
    # Reviewed c31f50a3 port: read-only accessor for the exact retained source.
    previous = _git_show(_TRIP_ADVICE_HISTORY_BASE, _TRIP_ADVICE_HISTORY_RECORDER)
    assert hashlib.sha256(previous.encode()).hexdigest() == _HISTORICAL_EV_MODULES[_TRIP_ADVICE_HISTORY_RECORDER]
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before", tofile="after", lineterm="",
    ))
    return hashlib.sha256(diff.encode()).hexdigest() == _TRIP_ADVICE_HISTORY_DELTA


def test_trip_advice_history_continuity_rejects_identity_and_retention_changes():
    source = (ROOT / _TRIP_ADVICE_HISTORY_RECORDER).read_text(encoding="utf-8")
    assert _trip_advice_history_diff_is_allowlisted(source)
    assert not _trip_advice_history_diff_is_allowlisted(source.replace(
        "self.points.get(source.identity)", "next(iter(self.points.values()), None)", 1,
    ))
    assert not _trip_advice_history_diff_is_allowlisted(source.replace(
        "cutoff <= row[0] < now.timestamp()", "row[0] < now.timestamp()", 1,
    ))


_EV_RETURN_MODULE = OPTIMIZATION / "ev_return.py"
_EV_RETURN_SHA256 = "49d007a81a52e9bd2cc29eacb01c51480c4846b112383af2b2d8490f20d3fec0"
_EV_HOME_TONIGHT_BASE = "6f234f7630a816c4d9fabf9c1620748b16cd2d56"
_EV_HOME_TONIGHT_DELTA = "ab8cf5a23fce3547efedd2f2137f00397f2b9589e44aebd85052cdfafcabbbee"
_EV_RETURN_PROMPT_MODULE = OPTIMIZATION / "ev_return_prompt.py"
_EV_RETURN_PROMPT_SHA256 = "2aca21d303e05d515ccac9c49da77937de3b4a359d8e898f9a51ef33df689b63"
_EV_RETURN_PROJECTION = OPTIMIZATION / "price_level_projection.py"
_EV_RETURN_BASE = "f478b9954f8d7a8a12dcb7dc6ed5365aa653c85c"
_EV_RETURN_PROJECTION_DELTA = "3e1a4aff66df8856bdabc6ab17431d0bcf6df6fa7c446e5148d35b096082f052"


def _before_home_tonight(actual: str) -> str:
    previous = _git_show(_EV_HOME_TONIGHT_BASE, _EV_RETURN_MODULE)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_home_tonight", tofile="home_tonight", lineterm="",
    ))
    return previous if hashlib.sha256(diff.encode()).hexdigest() == _EV_HOME_TONIGHT_DELTA else actual


def test_home_tonight_allowlist_preserves_exact_profile_and_detached_forecast():
    actual = (ROOT / _EV_RETURN_MODULE).read_text(encoding="utf-8")
    assert _before_home_tonight(actual) != actual
    for old, new in (("not shared or key == selected", "True"),
                     ("state = AutoScheduleState(vehicle_id=key)", "state = executor.get_state(key)")):
        changed = actual.replace(old, new, 1)
        assert changed != actual
        assert _before_home_tonight(changed) == changed


def _ev_return_projection_diff_is_allowlisted(actual: str) -> bool:
    actual = _before_2061_ports(actual, _EV_RETURN_PROJECTION)
    expected = _git_show(_EV_RETURN_BASE, _EV_RETURN_PROJECTION)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="before", tofile="after", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_RETURN_PROJECTION_DELTA


_SOLAR_SITE_MODULES = {
    OPTIMIZATION / "solar_forecast_monitor.py": "f4cbf5b4af8a6618f145e13ff414d550eb69bfe9cbe9107874a3761cd2aee904",
    OPTIMIZATION / "solar_site_model.py": "8a12f640bb2f55132aa8c9912bafba65ddd6878c949d7d2322662ff3d94bb5b4",
}
_SOLAR_SITE_MODEL_DATA_SHA256 = "5c54c082a372e473e388ca18775c5ad30bbb28e63e2bbbb7253dc8d3bec35f59"
_HISTORICAL_EV_PREDECESSOR = "4e9a458e31ef938d2f3bcbe8ea0cbea878d660b7"
_HISTORICAL_EV_DELTAS = {
    COORDINATOR: "cca7b699ee4a698f4dcf4ac05c6f461d876a159a92a151b3a6078e4980895cce",
    BATTERY_OPTIMIZER: "160628790a2912d0a3c6888167e06450d3ae27834a9bf0ecac1dcbacf53385f5",
    OPTIMIZATION / "ev_load_plan.py": "efa0b69a2a3950f5872c4e63c66668257894663208b88b5ce8e6db4abc9e7c2d",
    OPTIMIZATION / "price_level_projection.py": "1e8ee5a1ad575c3a1326dc656d25bf4c7d0866c26881eabbdbf1f0fdaf815759",
}


def _historical_ev_diff_is_allowlisted(actual: str, path: Path) -> bool:
    expected = _git_show(_HISTORICAL_EV_PREDECESSOR, path)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_4e9a458e",
        tofile="historical_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _HISTORICAL_EV_DELTAS[path]


# Exact reviewed solar-funding, negative-import and EV opportunity changes.
_SOLAR_HOLD_PREDECESSOR = "88679db3cd6e5d0a3a49444184e533bfc1ac78ea"
_SOLAR_HOLD_DELTAS = {
    COORDINATOR: "5301ea2dce2cef6ea7139ef546fe375703a08951338c9a5857cbad224e920460",
    BATTERY_OPTIMIZER: "b8fd411aa7fce192166f59491fff8d1f2e3a65f75ed89d52868450c66a7bea14",
}


def _solar_hold_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_SOLAR_HOLD_PREDECESSOR, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="private_88679db3",
        tofile="solar_hold_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLAR_HOLD_DELTAS[path]


# Reviewed v1750–1784 optimizer ports on top of published nir.8.
_REVIEWED_CYCLE_BASE = "a155ddea"
_REVIEWED_CYCLE_DELTAS = {
    COORDINATOR: "3671d02bf775900633d46875474dc2e1be9b72d5d9200727276792fd4fe19563",
    BATTERY_OPTIMIZER: "81e724e1a410e6c9d1546910acef52f2ce408499d282c091f2ebaa9f108a237a",
    OPTIMIZATION / "battery_efficiency.py": "09fc30f99fad4e731de7137ad9de6c037378d96f83923f39fcfe3b6e7140f2d3",
}


def _reviewed_cycle_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_REVIEWED_CYCLE_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="published_" + path.name,
        tofile="reviewed_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _REVIEWED_CYCLE_DELTAS[path]


# Reviewed maintenance updates through the fully processed v2.12.1792 checkpoint.
_REVIEWED_MAINTENANCE_BASE = "a220027b0c36ebffb823f5a0502a1dc5d6b1cd95"
_REVIEWED_MAINTENANCE_DELTAS = {
    COORDINATOR: "0f37ac88be40e059f2e886045a93c049f4f0fb39dd92d3973cc9292f98ec4a48",
    BATTERY_OPTIMIZER: "fbe00ef1c29528360147cbd7a7aa8902d8b76f01b70fb796a2176e89723049b2",
    OPTIMIZATION / "battery_efficiency.py": "98bc75a71e78237a353fd07cd7a47ef84712727773a1d712fd50995f93a1ee14",
}


def _reviewed_maintenance_diff_is_allowlisted(actual: str, path: Path) -> bool:
    if path == OPTIMIZATION / "battery_efficiency.py":
        actual = _before_efficiency_midpoint(actual)
    previous = _git_show(_REVIEWED_MAINTENANCE_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="published_" + path.name,
        tofile="maintenance_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _REVIEWED_MAINTENANCE_DELTAS[path]


# Keep the previous maintenance and historical EV checkpoints independently
# verifiable. This layer admits only the reviewed unified-EV delta from them.
_UNIFIED_EV_BASE = "e0658783bbe636d5f480fc2779057a52d0958675"
_UNIFIED_EV_DELTAS = {
    BATTERY_OPTIMIZER: "ae4ab9b1f1e1d2f030ab45c74e13dacaac5b8185ae84f7802cd7ae108dfd7730",
    COORDINATOR: "a20f16d1967ec456cddc7432d8d4288882b2e62cf7c2149d38255b45b51a3704",
    OPTIMIZATION / "ev_load_plan.py": "f87337cfc2ac50d88a2ea37a245ec477ff3d2e70a20172f1722c6309ed576629",
    OPTIMIZATION / "price_level_projection.py": "8cbef8a2f9f2cb61a1daef2de9df42fb433da4fbf01bc04f966e218cba87986d",
}


# Upstream 13cec1b9: admit only the cost-neutral solar source settlement
# adaptation, independently of the earlier unified-planner proof.
_EV_SOLAR_SETTLEMENT_BASE = "91b055576aafee75d738cab3243a28281ce7921d"
_EV_SOLAR_SETTLEMENT_DELTA = "017b7f25606953a3061b5e80214d9fcaed64e47173144da3012caaeefda3e9ea"


def _ev_solar_settlement_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_EV_SOLAR_SETTLEMENT_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_solar_settlement",
        tofile="ev_solar_settlement", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_SOLAR_SETTLEMENT_DELTA


# Upstream bed952c0: only the permitted residual-lane allocation and
# grid-to-battery exchange at the same emitted powers.
_EV_COST_NEUTRAL_CAPACITY_BASE = "dfcf63e74b7be1cb0ab95972e5a013fee4bd20a2"
_EV_COST_NEUTRAL_CAPACITY_DELTA = "8a107991f6ba178ec06f726d4c7b5bb3fbaaa66c455ae9e0592b38f9550963b2"


def _ev_cost_neutral_capacity_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_EV_COST_NEUTRAL_CAPACITY_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_cost_neutral_capacity",
        tofile="ev_cost_neutral_capacity", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_COST_NEUTRAL_CAPACITY_DELTA


# Upstream 2c5fe250: keep the household PV priority as a separate constraint.
_EV_HOUSEHOLD_SOLAR_BASE = "1e7516321e051f01e7c9d534c38dcfca480f27a4"
_EV_HOUSEHOLD_SOLAR_DELTA = "d52b216beea4eaabb9bf1aaac76f870d7ed482e99ab1321241effc576484a542"


def _ev_household_solar_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_EV_HOUSEHOLD_SOLAR_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_household_solar",
        tofile="ev_household_solar", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_HOUSEHOLD_SOLAR_DELTA


# Upstream e5cc4f9a: below-acquisition exports in the joint model may use only
# the exact permitted, physically allocated later refill, net of other demand.
_PROFIT_MAX_JOINT_REFILL_BASE = "8c59b8a5bfc9e036a87f90479fe0bbfe73abf3b9"
_PROFIT_MAX_JOINT_REFILL_DELTA = "6a612e6cf1dfab2436f4149419ac6829a1fb112e77cd459e6862530c203f76e6"


def _profit_max_joint_refill_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_PROFIT_MAX_JOINT_REFILL_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_profit_max_joint_refill",
        tofile="profit_max_joint_refill", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PROFIT_MAX_JOINT_REFILL_DELTA


# Upstream e5cc4f9a fallback pairing is separate from the installed LP path.
_PROFIT_MAX_GREEDY_REFILL_BASE = "72d22e9ff488b2ea0c905a29549bd1475aeeca7e"
_PROFIT_MAX_GREEDY_REFILL_DELTA = "c24e7a1e897d8fcee0a1e484944e76479571cc6f1ace2f7b438f6966983a2e57"


def _profit_max_greedy_refill_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_PROFIT_MAX_GREEDY_REFILL_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_profit_max_greedy_refill",
        tofile="profit_max_greedy_refill", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PROFIT_MAX_GREEDY_REFILL_DELTA


# Upstream 980d19c1: protect more valuable house use until refill is available.
_REFILL_HOME_PROTECTION_BASE = "8799697b72236f4d0d9659fc4230a70e3631f7be"
_REFILL_HOME_PROTECTION_DELTA = "4e8c72e2856a419e880f429a4e1fe609c6c5a68f40f026f9a49bbadf033c8245"


def _refill_home_protection_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_REFILL_HOME_PROTECTION_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_refill_home_protection",
        tofile="refill_home_protection", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _REFILL_HOME_PROTECTION_DELTA


# Upstream 9bd15fbd: verify a reachable deadline under No Idle before adoption.
_NO_IDLE_DEADLINE_RECOVERY_BASE = "f5a1b43d4509385e5adbbcd3be786a0b032f5ac2"
_NO_IDLE_DEADLINE_RECOVERY_DELTA = "f7eee8bcb7bbe55e164aca5f43cd7538723d2f4e239391ac23c598fcb1f8a208"


def _no_idle_deadline_recovery_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_NO_IDLE_DEADLINE_RECOVERY_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_no_idle_deadline_recovery",
        tofile="no_idle_deadline_recovery", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _NO_IDLE_DEADLINE_RECOVERY_DELTA


# Upstream e7f7850b: bound only the optional Cost Neutral preference.
_COST_NEUTRAL_PREFERENCE_BASE = "12c333f20639ec57a19b8261ac96ce8c90a86605"
_COST_NEUTRAL_PREFERENCE_DELTAS = {
    BATTERY_OPTIMIZER: "85b1bb8dabb86a4476b87c6e1ef47d271542da16a1dc4c52fcc3cd9b0a2fbf43",
    COORDINATOR: "2ce85bd6d283828357945f2fb352338c261ce1c8358649add0660ba3ddfbb8d7",
}
_PLANNING_RUN_MODULE = OPTIMIZATION / "planning_run.py"
_PLANNING_RUN_SHA256 = "5f827d2e3549afc88407225634367d8b2f0e3f45b225431aced79f85e3192b82"


def _cost_neutral_preference_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_COST_NEUTRAL_PREFERENCE_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_cost_neutral_preference_budget",
        tofile="cost_neutral_preference_budget", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _COST_NEUTRAL_PREFERENCE_DELTAS[path]


# Upstream e7f7850b: reject superseded solves and unissued commands without licensing.
_ECONOMIC_MODE_REVISION_BASE = "7e98643ed8e4de6bbe4d0e89133289900a17f953"
_ECONOMIC_MODE_REVISION_DELTAS = {
    BATTERY_OPTIMIZER: "855394bf9648f60acf138fed2484cbc1f75e522a93a93fc996b31ec8a4dcabd0",
    COORDINATOR: "78ca4eb332b04a53a8c3ccc23cf5b385431d35ae16d678ed1e74dbeacc074041",
    _PLANNING_RUN_MODULE: "9fe275657e1c07cd329b6855bf08de7704095cfda5bcd3083f0f758412882a0b",
    SOLAR_EXPORT: "37a767ab34c3694db970873f9d05859a1fe27b1b9aa1948eb4ceb6be0a9e5d1a",
}


_PARALLEL_SOLAR_BASE = "f2ec65dc23c01314ac1bf6d1a2c18eee521bb99c"
_PARALLEL_SOLAR_DELTAS = {
    COORDINATOR: "5c5d9ddc690c4648f7f37b73b3e1d965b15f5e48fb30ec3ab6ff70d53046203c",
    _PLANNING_RUN_MODULE: "b1199a96318c8c553646ab65549447646fad55e81e74b2a23226f7a5ad9c3f1b",
}


_EARLY_HELD_RETRY_BASE = "c3a344baaf0533925c5c81c191ea1dd1c083d27d"
_EARLY_HELD_RETRY_DELTAS = {
    BATTERY_OPTIMIZER: "f9eb5d51d2c594455361e3f731b8dcd0f7f5c1b3043661964b6b7199240163cf",
    COORDINATOR: "33727234d91fcd955c0c903a2961ca772db39e627bbfa6392d48cad992bb869a",
    _PLANNING_RUN_MODULE: "5812eb555bd04d5d34e25ba76a6e0340e40beddb87f734054ace6a4adb0b2865",
}


_SMART_START_AND_HANDOVER_BASE = "9510e579a145cbcaf3bad31ba81a4c53db2f6002"
_SMART_START_AND_HANDOVER_DELTA = "37665d8f7bfa9679f1bbce97f7185bb27fd0076c6f1e204dc4a683764aaa0365"


_INDEPENDENT_OPPORTUNITY_DELTAS = {
    COORDINATOR: '09acf91cf780cfa1bcca474d096f4739531021ae77c48e901c23959a9521287e',
    OPTIMIZATION / 'ev_load_plan.py': 'bce4064556d93e7c70a57393075209813b151ad05db2dfc760871f9ef89fd556',
}


_SIGENERGY_EXPORT_HANDOFF_BASE = 'd4d9d56314d4ab4ab37941c814cb522ac5418108'
_SIGENERGY_EXPORT_HANDOFF_DELTA = '43483ebeee5f6b0264f3e62003d01d2a0a37301cbecc750a7a2c70641124de42'


def _before_efficiency_midpoint(actual: str) -> str:
    path = OPTIMIZATION / "battery_efficiency.py"
    unrecognized = actual
    actual = _before_regular_cycle_ev_ports(actual, path)
    previous = _git_show("399f029b46fbf3b2f4aef4b3124b878d7b8bbb20", path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_efficiency_midpoint",
        tofile="efficiency_midpoint", lineterm="",
    ))
    expected = "805e5d5500fb37199ebac05033426be88bbe78cbca144a9ea2c874475a75af36"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else unrecognized


def test_efficiency_midpoint_allowlist_does_not_relax_sample_acceptance():
    actual = (ROOT / OPTIMIZATION / "battery_efficiency.py").read_text(encoding="utf-8")
    assert _before_efficiency_midpoint(actual) != actual
    edited = actual.replace("MIN_ROUND_TRIP_EFFICIENCY <= rte <= MAX_ROUND_TRIP_EFFICIENCY", "True", 1)
    assert edited != actual
    assert _before_efficiency_midpoint(edited) == edited


def _before_settled_price_queue(actual: str) -> str:
    actual = _before_narrow_admission(actual, COORDINATOR)
    # Upstream 5d60bb00: coalesce price requests; do not patch adopted plans.
    previous = _git_show("097ccb7e6e4b2b67f321f2c12222cceb4cf663b4", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_settled_price_queue",
        tofile="settled_price_queue", lineterm="",
    ))
    expected = "07234191bfb7f364f24fe9429eb7f4050fe9a4946a5163acf6ed443c16384c67"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_settled_price_queue_allowlist_rejects_parallel_or_untracked_dispatch():
    actual = _read_existing_surface(COORDINATOR)
    assert _before_settled_price_queue(actual) != actual
    for old, new in (
        ('await self._run_optimization(force=True, execution_trigger="price_update")',
         'await self._execute_cached_current_action_if_changed()'),
        ('if task is None or task.done():\n            self._price_reoptimize_task',
         'if True:\n            self._price_reoptimize_task'),
    ):
        edited = actual.replace(old, new, 1)
        assert edited != actual
        assert _before_settled_price_queue(edited) == edited


def _before_amber_story_labels(actual: str) -> str:
    # Upstream 01598542: only metadata for the exact adopted retail intervals.
    actual = _before_settled_price_queue(actual)
    previous = _git_show("a1f0c2e6b62608ca5fdb853b12b9042cd524dda6", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_amber_story",
        tofile="amber_story", lineterm="",
    ))
    expected = "589892d8565e3674c27ce6e032581518ada4f179e0fdd9993a5d2e2ea0b67442"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_amber_story_allowlist_rejects_unadopted_labels_and_tariff_changes():
    actual = _read_existing_surface(COORDINATOR)
    assert _before_amber_story_labels(actual) != actual
    for old, new in (("if timestamps != [ts.isoformat() for ts in adopted]:", "if False:"),
                     ("import_slots[pos] = price_dollar", "import_slots[pos] = 0")):
        edited = actual.replace(old, new, 1)
        assert edited != actual
        assert _before_amber_story_labels(edited) == edited


def _before_export_buyback_observation(actual: str) -> str:
    # Upstream 5b5e2384: local economics diagnostics run after adoption only.
    actual = _before_amber_story_labels(actual)
    previous = _git_show("3393410df266906d49d62c9ce56a17b2dbe4c055", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_export_buyback_observation",
        tofile="export_buyback_observation", lineterm="",
    ))
    expected = "ba175f2294788e07d4a3f1b27942677a23a56bad882d5cf63d0826deab1970ed"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_export_buyback_allowlist_rejects_acceptance_gate_mutation():
    actual = _before_amber_story_labels(_read_existing_surface(COORDINATOR))
    assert _before_export_buyback_observation(actual) != actual
    edited = actual.replace('if not result.feasible or result.degraded:\n            return\n        actions =',
                            'if False:\n            return\n        actions =', 1)
    assert edited != actual
    assert _before_export_buyback_observation(edited) == edited


def _before_unshared_battery_grid_window(actual: str) -> str:
    # Upstream 5b5e2384: extend the already-planned source only to standalone
    # Generic/EVAC Smart grid windows, without changing recovery or dispatch.
    previous = _git_show("a68f29f074f05b252b8be28f3ea64e10baab622f", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_unshared_battery_grid_window",
        tofile="unshared_battery_grid_window", lineterm="",
    ))
    expected = "7fd34a21c0130619d3e67457c9128b3a34d30c0b2856a34004854f455528e77a"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_unshared_battery_grid_window_allowlist_rejects_ev_policy_bypasses():
    actual = _before_export_buyback_observation(_read_existing_surface(COORDINATOR))
    assert _before_unshared_battery_grid_window(actual) != actual
    for old, new in (("and not retry_without_battery", "and True"),
                     ("unshared_native_ev and source.startswith(\"grid\")", "unshared_native_ev")):
        edited = actual.replace(old, new, 1)
        assert edited != actual
        assert _before_unshared_battery_grid_window(edited) == edited


def _before_mains_charge_limit(actual: str) -> str:
    # Upstream 53ae7e89: the adopted schedule stays unchanged; only command
    # power and restore behavior under a configured live mains limit may differ.
    actual = _before_unshared_battery_grid_window(_before_export_buyback_observation(actual))
    previous = _git_show("0388221b3198877e18df66d1a9b2fb7b71b2e9ca", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_mains_charge_limit",
        tofile="mains_charge_limit", lineterm="",
    ))
    expected = "e675c42ccb035ef9cfa07c0bb1b676433657f7b3dc18218d34c80b17d83dda74"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_mains_charge_allowlist_rejects_grid_headroom_and_restore_bypasses():
    actual = _before_unshared_battery_grid_window(_before_export_buyback_observation(
        _read_existing_surface(COORDINATOR),
    ))
    assert _before_mains_charge_limit(actual) != actual
    for old, new in (("return min(command_w, limit_w)", "return command_w"),
                     ("if restored is False:\n                            _LOGGER.warning(\"Optimizer: Mains charge",
                      "if False:\n                            _LOGGER.warning(\"Optimizer: Mains charge")):
        edited = actual.replace(old, new, 1)
        assert edited != actual
        assert _before_mains_charge_limit(edited) == edited


def _before_grid_charge_cap_units(actual: str) -> str:
    # Upstream 80d50154: normalize only the settings boundary, not stored prices.
    previous = _git_show("2923ba60812769148b1d03afa3a8d926c48e5fd6", COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_grid_charge_cap_units",
        tofile="grid_charge_cap_units", lineterm="",
    ))
    expected = "ea436180f62d02345bed1684a2ba578678e894a54e69f376371ef2c7129acfa3"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def test_grid_charge_cap_units_allowlist_rejects_scale_and_gate_mutations():
    actual = _before_mains_charge_limit(_read_existing_surface(COORDINATOR))
    assert _before_grid_charge_cap_units(actual) != actual
    for old, new in (("return round(parsed / 100.0, 8)", "return parsed"),
                     ("def _grid_charge_allowed_slots(", "def _unreviewed_grid_charge_allowed_slots(")):
        edited = actual.replace(old, new, 1)
        assert edited != actual
        assert _before_grid_charge_cap_units(edited) == edited


# Both exact diffs from this base were checked against the reviewed admission
# change; peel them before (not instead of) the Sigenergy handoff checks.
_NARROW_ADMISSION_BASE = '4940e1af8c35a4cee89c488b406863d0a50e8a76'
_NARROW_ADMISSION_DELTAS = {
    COORDINATOR: '0e39b7e34c672484253c2076dd1fb9716b4bfaf3fbfac2bd197b1d11cf4e5d36',
    _PLANNING_RUN_MODULE: '7de381c1250712eb20fae6e71be6e122c4f9082b9e376c404f009a4819116e6c',
}


_EV_CONTROL_INCIDENT_BASE = "f776dc8d0b7c3fedd70540580aadde962d29f802"
_EV_CONTROL_INCIDENT_DELTA = "fce85e62e663da8f37d03607b88ab20525a3339c046be0757db35798e81c0037"

# The published nir.13 inputs already pass the older lineage gates. Admit only
# these exact successor blobs, then keep running the existing mutation checks.
_DECEMBER_UPSTREAM_BASE = "99d5d923ed608ac7db5f9418c9ec29f4a6a20303"
_DECEMBER_UPSTREAM_SOURCES = {
    # Joint-solve EV hold annotation; no changes to solver constraints.
    BATTERY_OPTIMIZER: "8abd8e52c70aa95fa84b93a14f4ea9069c39dc90",
    # EV hold/restoration, demand window and solver objective, shared Cheapest
    # top-ups, confirmed AC zero export and the automatic battery export veto.
    COORDINATOR: "ba153974b52230fdaff98e323609e316a6c43e48",
}

# Shared Smart Solar next-slot arbitration only relabels an already-selected
# allocation after a second proof with fixed watts, sources and battery/site
# flows. Compare the complete reviewed files before peeling this one delta;
# older source guards must still see any other change, not a refreshed hash.
_SHARED_SMART_SOLAR_BASE = "17459963525e57791934d2a203acbc040fac8a89"
_SHARED_SMART_SOLAR_REVIEWED = "e45710f13e075e2682f75b0b6d48d83c0a98fcf7"
_SHARED_SMART_SOLAR_PATHS = {COORDINATOR, BATTERY_OPTIMIZER, OPTIMIZATION / "ev_load_plan.py"}


_OWNED_EXPORT_AND_SOLAR_PREVIOUS = "7e2bf06f798e4d571e39bd6020f3865c3f31eec5"
_OWNED_EXPORT_AND_SOLAR_REVIEWED = "9d3af9ff2fc4c0de33ad304a4004ff31456b739e"
_OWNED_EXPORT_AND_SOLAR_MUTATIONS = {
    COORDINATOR: 'self._current_schedule is schedule and self._get_current_action() is action',
    COORDINATOR.parent.parent / "inverters/sigenergy.py": "scaled > round(live_cap * self.GAIN_POWER)",
    COORDINATOR.parent.parent / "automations/actions.py": "lease['session_id'] == incumbent.get('session_id')",
    COORDINATOR.parent.parent / "automations/ev_charging_planner.py": "draft.current_soc < draft.target_soc",
}


_NATIVE_SMART_DEPARTURE_PREVIOUS = "74b200c30e446cad3864947ffc77895ffdc646f5"
_NATIVE_SMART_DEPARTURE_REVIEWED = "12fd967edacd41fd36bc70c237a8e5a63733c073"
_NATIVE_SMART_DEPARTURE_MUTATIONS = [
    (COORDINATOR, 'smart_boost_cutoff = _evac_battery_boost_cutoff(self.config_entry)'),
    (COORDINATOR, 'if initially_charging and _shared_smart_pause_without_draw(hass, self.config_entry, vehicle_id):'),
    (COORDINATOR.parent.parent / 'automations/actions.py', 'lease is not paused_lease'),
    (COORDINATOR.parent.parent / 'automations/actions.py', '_datetime_is_after(observed_at, after_pause)'),
    (COORDINATOR.parent.parent / 'automations/ev_charging_planner.py', 'is_pre_dispatch_start_refusal(refusal)'),
    (COORDINATOR.parent.parent / 'automations/ev_start_refusals.py', 'code != "unconfirmed"'),
]
_NATIVE_SMART_DEPARTURE_PATHS = {path for path, _ in _NATIVE_SMART_DEPARTURE_MUTATIONS}


def test_joint_ev_export_permission_admits_only_reviewed_optimizer():
    source = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _before_native_smart_departure(source, BATTERY_OPTIMIZER) == _git_show(
        "ba2cb755779c6b7e7dfb8a9a53efea87578c7fb5", BATTERY_OPTIMIZER
    )
    mutated = source.replace("or battery_export_permission[t])", "or True)", 1)
    assert mutated != source
    assert _before_native_smart_departure(mutated, BATTERY_OPTIMIZER) == mutated


_SMART_INPUT_CLOCK_SOURCES = {
    COORDINATOR: '1ebabdedf255307958f0db28140b5a36d1f5bfeb493c04a30ada39f9e071c028',
    COORDINATOR.parent.parent / 'automations/actions.py': 'ec29b7e7fa156ec07b6223ee30702676d11afe4d6b6027133ce5bbe4574f7ece',
    COORDINATOR.parent.parent / 'automations/ev_charging_planner.py': '0344686964d3410dd0af05fe2a7e0ba8037f4868d6cf4898525a6c87a34823f4',
}


_NATIVE_EVAC_SMART_FLOOR_BASE = 'c88a1b62da7aa32b6434167f8aa219aa7bac8fb6'
_NATIVE_EVAC_SMART_FLOOR_SOURCES = {
    COORDINATOR.parent.parent / 'automations/ev_charging_planner.py': '4d6b8399c42ca9f2893b86ea1af39e38eee855b953fcc0521987fa9abdcf6689',
    OPTIMIZATION / 'ev_load_plan.py': '88d900ae048c5e0d8d576247972636c31c1826c63335e3548b33e4a974d9b128',
}


_SOLAR_RETRY_AND_DEADLINE_BASE = 'c3c798a95040c33808b8ed1b3c20a359e6e78a69'
_SOLAR_RETRY_AND_DEADLINE_SOURCES = {
    COORDINATOR.parent.parent / 'automations/actions.py': 'e8fdc8d922773e4abeb3f972f1f7ab2fffbb5a9b66f54af3a1e2d38b326bcf5e',
    BATTERY_OPTIMIZER: '14adfc0f471200aa15fdfe7498ef535e146b86a8a1868bed0eca853b974f9c6c',
    COORDINATOR: '7544146a7edb8828123ffd88aa7986c5b5f1fda6ef80ea1568e2f5b867010d6f',
    OPTIMIZATION / 'ev_load_plan.py': '2d21fe5ea74ef70361dc0eea4214a4d4af53702251888db6bf9455f7cd8d9403',
}


# The published predecessor passes the earlier continuity chain. Admit only
# the exact reviewed 2061 ports of these five sources before running that chain.
_UPSTREAM_2061_PREVIOUS = 'b9f18198dbd036f6e727c3e63a9c47d66d7f65bf'
_UPSTREAM_2061_REVIEWED = '6103994dc72ab96d5c00fdb09e2deaddbf9b561c'
_UPSTREAM_2061_MUTATIONS = [
    (BATTERY_OPTIMIZER, 'and self._verify_retained_deadline_plan(trial, solar, load)', 'and True'),
    (BATTERY_OPTIMIZER, 'and retains_ev_energy(plan, last)', 'and True'),
    (COORDINATOR, 'if require_load_fits and load_w > limit_w:', 'if False:'),
    (COORDINATOR, 'if entry is None or not selector_current or not (binding and selected and selection_changed):',
     'if entry is None:'),
    (COORDINATOR.parent.parent / 'automations/actions.py', 'or (battery_ramp and new_amps > current_amps and not battery_window_is_current())',
     'or False'),
    (COORDINATOR.parent.parent / 'automations/ev_charging_planner.py',
     '_planned_battery_power_at(battery_power_schedule, hour, start) > 0', 'False'),
    (_EV_RETURN_PROJECTION, 'allow_grid=(False,) * slots, allow_battery=(False,) * slots',
     'allow_grid=(True,) * slots, allow_battery=(True,) * slots'),
    (_EV_RETURN_PROJECTION, 'forecast_only=True,', 'forecast_only=False,'),
]
_UPSTREAM_2061_PATHS = {path for path, _, _ in _UPSTREAM_2061_MUTATIONS}


# The published nir.10 predecessor passed the historical lineage. Only the
# exact reviewed runtime files from the pinned 2096 cycle can rejoin it.
_UPSTREAM_2096_PREVIOUS = '2aa244ba4baa5fc9a3c1d33d4734919d3b9916a5'
_UPSTREAM_2096_REVIEWED = 'c7e572d05c1382f6361422384c9f27b32a43a321'
_EV_MODE_DEMAND = OPTIMIZATION / 'ev_mode_demand.py'
_MANUAL_FORECAST_REVIEWED = '9cc02f69f3a33a665eabd8f9da0d10273547f049'
_MANUAL_FORECAST_PATHS = {COORDINATOR, _EV_MODE_DEMAND, COORDINATOR.parent.parent / 'automations/ev_charging_planner.py'}
_UPSTREAM_2096_MUTATIONS = [
    (BATTERY_OPTIMIZER, 'and (vehicle, t) not in ev_solar_fallback_columns', 'and True'),
    (BATTERY_OPTIMIZER, 'solar_exception_gate = ev_on_var if parallel_solar else ev_start_var',
     'solar_exception_gate = ev_start_var'),
    (BATTERY_OPTIMIZER, 'if _LOGGER.isEnabledFor(logging.DEBUG):\n                            # This is a local observer',
     'if True:\n                            # This is a local observer'),
    (COORDINATOR, 'if getattr(profile, "monitoring_only", False) or entry_data.get(',
     'if entry_data.get('),
    (COORDINATOR, 'if mode_plans and rollover_prepared is None:', 'if mode_plans:'),
    (COORDINATOR, 'if not (selector_current and vehicle.vehicle_id == selected',
     'if not (selector_current'),
    (COORDINATOR.parent.parent / 'automations/actions.py', 'and not held_at_zero:', ':'),
    (COORDINATOR.parent.parent / 'automations/ev_charging_planner.py',
     'or (fc_state.get("active") and not optimizer_charge_active)', ''),
    (_EV_RETURN_PROJECTION, 'if force_state.get("source") == "optimizer":',
     'if force_state.get("scope") == "optimizer":'),
    (_EV_RETURN_PROJECTION, 'allow_min_start_solar_exception=(parallel,) * slots,',
     'allow_min_start_solar_exception=(True,) * slots,'),
    (_EV_MODE_DEMAND, 'window_source=(source,) * n, forecast_only=True,',
     'window_source=(source,) * n, forecast_only=False,'),
    (_EV_MODE_DEMAND, 'if physical not in occupied:', 'if True:'),
    (_EV_MODE_DEMAND, 'runtime.get("ownership") is not lease', 'False'),
    (_EV_MODE_DEMAND,
     'if not requested or not _running_charger_confirms_availability(hass, entry, loadpoint, params, runtime):',
     'if not requested:'),
    (COORDINATOR, "and owner_family(lease.get('owner_mode')) == 'manual'):\n                # An automatic request",
     "and False):\n                # An automatic request"),
    (COORDINATOR.parent.parent / 'automations/ev_charging_planner.py',
     'and lease.get("active_profile_id") == vehicle_id\n                            and owner_family(lease.get("owner_mode")) == "manual"',
     'and owner_family(lease.get("owner_mode")) == "manual"'),
]
_UPSTREAM_2096_PATHS = {path for path, _, _ in _UPSTREAM_2096_MUTATIONS}


_SLOT_BASE = '30ed826c43b1ae3e38775aa071e39243621d1685'
_SLOT_REVIEWED = '2c3a4fbba54916782d0cefcbf1c11906956ad3cc'
_AC_PATH = OPTIMIZATION.parent / 'native_ac_output.py'
_SLOT_PATHS = {COORDINATOR, _PLANNING_RUN_MODULE, OPTIMIZATION.parent / 'automations/actions.py',
               OPTIMIZATION.parent / 'decision_diagnostics.py'}


# Only the three exact passive observer deltas may precede the older guards.
_ARCHIVE_BASE = '73cbd672d3a69eb7010509a73493796ebcb09b5b'
_ARCHIVE_PINS = {
    COORDINATOR: '2383f2d9ec4bf2a8ecab1132fe544b75df3c197ba54fe188d35e591831f7d8e0',
    LOAD_ESTIMATOR: '36c087de77e64afd0ba9b080b8e2c44a8754f887e0825c6a6d5cf1c56db63cf0',
    OPTIMIZATION.parent / 'decision_diagnostics.py': 'ca5f91cae2bc008842ff81415479ea88a8323ebfe6a942f414157ce6b0916af6',
}


_NET_METER_BASE = '7a896a435dfaca06df2bab5ab38fd4902e633b0a'
_NET_METER_REVIEWED = 'b35551bf619a2b91b4844d41861d701b24b98a6f'


_OPEN_COOLING_REVIEWED = '8e11eeefed8c28ddd05625df83a8449fa6a76983'


_AMBER_READY_REVIEWED = 'ba12df2d5f676c364da32d26502a3af18ec27482'


_INTERVAL_EVAC_REVIEWED = '0e0f60105afaaf69a6f5af17c0da373be88cef95'


# The released nir.10 sources remain the predecessor for the full older
# lineage. Admit only the exact tested 2097–2118 successor for each changed
# protected path: net-flow projection, precise interval reserves, Cost Neutral
# target, Smart Solar dispatch and profile selection, and live settlement checks.
_UPSTREAM_2118_PREVIOUS = 'dc51c6a8c4c6e0382be23851b9a6269609b6bd0e'
_UPSTREAM_2118_REVIEWED = 'd425668f3536ba4c075046dd33768518d78b7100'
_UPSTREAM_2118_PATHS = {
    COORDINATOR, BATTERY_OPTIMIZER, OPTIMIZATION / 'cost_neutral.py',
    OPTIMIZATION.parent / 'automations/actions.py',
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py',
}

_SMART_START_REVIEWED = 'e8abc9faaab91763bbf141a4945dcd3077b31b19'
_SMART_START_PATHS = {COORDINATOR} | {
    OPTIMIZATION.parent / f'automations/{name}.py'
    for name in ('actions', 'ev_charging_planner', 'ev_pricing', 'ev_start_refusals')
}


_PAID_SMART_ROLLING_BASE = '28be2e2d060c23a92ce0f97799cebd667d9493fa'
_PAID_SMART_ROLLING_REVIEWED = 'fb2111bf7f5481f99e9a6727bfbc74d997afb682'
_PAID_SMART_ROLLING_PATHS = {BATTERY_OPTIMIZER, COORDINATOR, OPTIMIZATION.parent / 'automations/actions.py'}

_SOLAR_RETEST_ROLLBACK_REVIEWED = '39706f665e41d05e96a97dca21c25572fe94a37a'
_SOLAR_RETEST_ROLLBACK_ACTIONS = OPTIMIZATION.parent / 'automations/actions.py'
_EXTERNAL_SOLAR_ADOPTION_REVIEWED = 'cde8c716e487c48b85007fbbe53dc728ee9f50a0'
_EVAC_SOLAR_REATTACH_REVIEWED = '798ff29ff990ab461dd98235fb0c6bee25b37b99'
_NATIVE_AC_INPUT_REVIEWED = 'ea0605b72381758e5579d837d3932b4b2e7c8734'
_SMART_SOLAR_PARTIAL_RESERVE_SHA256 = '9e7dc1d3e9f9a8be165c7e729670a1307331194d6212aa56802e264fe43ce64a'


_GRID_EV_HOUSE_DEFICIT = '64635fb04763ef289fcb5f29d61a3d98818fcf1b'
_GRID_EV_HOLD = '34e42cdb2f0d5c2fb72a5eede2e44c02b8508184'
_GRID_EV_HOLD_PATHS = {BATTERY_OPTIMIZER, COORDINATOR, _SOLAR_RETEST_ROLLBACK_ACTIONS}
_GRID_EV_HOLD_RELEASE = '55b25d2c8fe1c0242c5a8eb6112be29d7a1bf4dd'
_SIGENERGY_INVERTER = COORDINATOR.parent.parent / 'inverters/sigenergy.py'
_SITE_COORDINATOR = COORDINATOR.parent.parent / 'coordinator.py'
_SOLCAST_RESTART_REVIEWED = '5370ba860835d287264b04258d61868909b7a234'
_SOLCAST_FORECAST_SUMMARY_REVIEWED = '7c575829c7ed5312ed42de1526e18784f795cb01'
_HOME_LOAD_COVERAGE_REVIEWED = '2a2d2bf9d229d62ecdd710ea84496bb2ac76e672'
_GRID_EV_HOLD_RELEASE_PATHS = _GRID_EV_HOLD_PATHS | {
    _SIGENERGY_INVERTER, _SITE_COORDINATOR,
}
_EV_HISTORY_SOURCE_SPLIT = 'fbc2a33ae1ce9b084350fdb3ccb5431072f1c307'
_EV_HISTORY_MUTATIONS = {
    _SOLAR_RETEST_ROLLBACK_ACTIONS: 'grid_share_kw = min(max(grid_kw, 0.0), ev_power_kw)',
    OPTIMIZATION.parent / 'automations/ev_pricing.py': 'signed_amber_export and coordinator_key == "amber_coordinator"',
    OPTIMIZATION.parent / 'automations/ev_charging_session.py': 'solar = min(max(solar, 0.0), 1.0 - grid)',
}
_AMBER_CONFIDENCE_DEFAULT = '1ec72f3d1c935190556913ff090e672b97a7b506'


def _before_amber_confidence_default(actual: str, path: Path) -> str:
    actual = _before_merged_price(actual, path)
    if path == COORDINATOR and actual == _git_show(_AMBER_CONFIDENCE_DEFAULT, path):
        return _git_show(_AMBER_CONFIDENCE_DEFAULT + '^', path)
    return actual


def test_amber_confidence_default_only_admits_reviewed_setting_restore():
    actual = _read_smart_continuity_predecessor(COORDINATOR)
    assert _before_amber_confidence_default(actual, COORDINATOR) == _git_show(_AMBER_CONFIDENCE_DEFAULT + '^', COORDINATOR)
    for before, after in (
        ('self._entry.options.get(\n                    CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,',
         'self._entry.data.get(\n                    CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,'),
        ('_provider == "amber" and self.amber_forecast_confidence_enabled',
         'self.amber_forecast_confidence_enabled'),
    ):
        assert before in actual
        changed = actual.replace(before, after, 1)
        assert _before_amber_confidence_default(changed, COORDINATOR) == changed


def _before_ev_history_source_split(actual: str, path: Path) -> str:
    actual = _before_merged_price(actual, path)
    if path in _EV_HISTORY_MUTATIONS and actual == _git_show(_EV_HISTORY_SOURCE_SPLIT, path):
        return _git_show(_EV_HISTORY_SOURCE_SPLIT + '^', path)
    return actual


@pytest.mark.parametrize('path, guard', _EV_HISTORY_MUTATIONS.items())
def test_ev_history_only_admits_reviewed_cost_source_changes(path, guard):
    actual = _before_merged_price(_read_smart_continuity_predecessor(path), path)
    assert _before_ev_history_source_split(actual, path) == _git_show(_EV_HISTORY_SOURCE_SPLIT + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_ev_history_source_split(changed, path) == changed


def _before_grid_ev_hold_release(actual: str, path: Path) -> str:
    actual = _before_amber_confidence_default(actual, path)
    actual = _before_ev_history_source_split(actual, path)
    if path == _SITE_COORDINATOR:
        for revision in (
            _HOME_LOAD_COVERAGE_REVIEWED, _SOLCAST_FORECAST_SUMMARY_REVIEWED, _SOLCAST_RESTART_REVIEWED,
        ):
            if actual == _git_show(revision, path):
                actual = _git_show(revision + '^', path)
    if path in _GRID_EV_HOLD_RELEASE_PATHS and actual == _git_show(_GRID_EV_HOLD_RELEASE, path):
        return _git_show(_GRID_EV_HOLD_RELEASE + '^', path)
    return actual


@pytest.mark.parametrize('guard,replacement', [
    ('or cache.get("account") != self._direct_cache_account()', 'or False  # bypass account match'),
    ('if period_end_local <= now:', 'if False:  # count elapsed generation'),
])
def test_solcast_restart_only_admits_the_reviewed_source_delta(guard, replacement):
    actual = (ROOT / _SITE_COORDINATOR).read_text(encoding='utf-8')
    assert _before_grid_ev_hold_release(actual, _SITE_COORDINATOR) == _git_show(
        _GRID_EV_HOLD_RELEASE + '^', _SITE_COORDINATOR,
    )
    assert actual.count(guard) == 1
    changed = actual.replace(guard, replacement, 1)
    assert _before_grid_ev_hold_release(changed, _SITE_COORDINATOR) == changed


@pytest.mark.parametrize('guard', [
    'if solar_interval_valid else 0.0',
    'and not self._load_accounting_partial_mtd',
])
def test_home_load_coverage_only_admits_the_reviewed_source_delta(guard):
    actual = (ROOT / _SITE_COORDINATOR).read_text(encoding='utf-8')
    assert _before_grid_ev_hold_release(actual, _SITE_COORDINATOR) == _git_show(
        _GRID_EV_HOLD_RELEASE + '^', _SITE_COORDINATOR,
    )
    assert actual.count(guard) == 1
    changed = actual.replace(guard, '', 1)
    assert _before_grid_ev_hold_release(changed, _SITE_COORDINATOR) == changed


def _before_grid_ev_hold(actual: str, path: Path) -> str:
    actual = _before_grid_ev_hold_release(actual, path)
    if path in _GRID_EV_HOLD_PATHS and actual == _git_show(_GRID_EV_HOLD, path):
        return _git_show(_GRID_EV_HOLD + '^', path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (BATTERY_OPTIMIZER, 'and p_ev_allow_grid[vehicle][t] and not p_ev_allow_battery[vehicle][t]'),
    (COORDINATOR, 'and i < len(intent.allow_battery) and not intent.allow_battery[i]'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, "hold_scope != params.get('_grid_only_hold_proof')"),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'and await _read_shared_grid_only_hold(hass, config_entry)'),
])
def test_grid_ev_hold_lineage_rejects_unreviewed_solver_or_dispatch_changes(path, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_grid_ev_hold(actual, path) == _git_show(_GRID_EV_HOLD + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_grid_ev_hold(changed, path) == changed


@pytest.mark.parametrize('path, guard', [
    (BATTERY_OPTIMIZER, 'disable_idle and grid_only_needs_hold(vehicle, t)'),
    (COORDINATOR, 'and not grid_only_ev_hold_in_use(self.hass, self._entry)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'or hold_lease is not expected_ownership'),
    (_SIGENERGY_INVERTER, 'await self._write_holding_registers(address, previous, authorized=authorized)'),
    (_SITE_COORDINATOR, 'self._controller.release_grid_only_ev_hold(authorized=authorized)'),
])
def test_grid_ev_hold_release_lineage_rejects_solver_or_ownership_mutations(path, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_grid_ev_hold_release(actual, path) == _git_show(_GRID_EV_HOLD_RELEASE + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_grid_ev_hold_release(changed, path) == changed


def _before_grid_ev_house_deficit(actual: str, path: Path) -> str:
    actual = _before_grid_ev_hold(actual, path)
    if path == BATTERY_OPTIMIZER and actual == _git_show(_GRID_EV_HOUSE_DEFICIT, path):
        return _git_show(_GRID_EV_HOUSE_DEFICIT + '^', path)
    return actual


def test_grid_ev_house_deficit_lineage_rejects_scope_and_source_changes():
    path = BATTERY_OPTIMIZER
    actual = _read_smart_continuity_predecessor(path)
    assert _before_grid_ev_house_deficit(actual, path) == _git_show(_GRID_EV_HOUSE_DEFICIT + '^', path)
    for old, new in (
        ('exact_ev_sources = any(cost_neutral_slots)', 'exact_ev_sources = True'),
        ('and plan.allow_grid[idx]\n                    and (not plan.allow_battery', '\n                    and (not plan.allow_battery'),
        ('min_house_deficit = min(min_house_deficit, deficit)', 'min_house_deficit = deficit'),
        ('and action.soc > floor + 1e-6', 'and True'),
    ):
        assert actual.count(old) == 1
        changed = actual.replace(old, new, 1)
        assert _before_grid_ev_house_deficit(changed, path) == changed


# Exact, ledger-reviewed changes between the published nir.6 source and the
# separately pinned grid-hold and EV-history changes. Reverse only matching
# source snapshots, then run the existing historical assertions unchanged.
_EV_PLANNER = OPTIMIZATION.parent / 'automations/ev_charging_planner.py'
_MANUAL_CONTROL = OPTIMIZATION / 'manual_control.py'
_PRE_GRID_HOLD_PORTS = (
    ('acfa7e10b24cfc07ed9b64a2f2f5db7ae66344cb', {_EV_PLANNER}),
    ('001d983f726fd6b2e505e8cc696dcbfa77485d30', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('cb106201b681bfc6a0e0e6586e4ea209604c2359', {COORDINATOR, _SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('93b2fa70f8841a9667b4a5dfd5869c02ebe55a82', {_EV_MODE_DEMAND}),
    ('e7fe9dae7a3eb80f7f9f52d7d426b77761a33289', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('626ae6697e2b3fcfc2ab4784a1903f76396435e0', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('5f30d13c6467082c99dd5deec83e4978c9c5474e', {COORDINATOR, _EV_PLANNER, _SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('531b47c260b91b7dadafab39672fc62433729468', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('a6e618e247d68e90ddaf08af3dfa475cc4eaaf1c', {COORDINATOR, _EV_PLANNER, _SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('6a61e8bdce3b9fac25e94fc7dec571e8fd2d3ec7', {COORDINATOR}),
    ('883e44c79d390f18461a3e58239658ef818973a1', {BATTERY_OPTIMIZER}),
    ('32cb518229d4c9ea01c7bfef83be5cefe3db7046', {BATTERY_OPTIMIZER}),
    ('3f269eff987b8e983845907abe2f82fda633f3c2', {COORDINATOR}),
    ('95817ee7614262025b6754ccce5fa1a0382d152e', {BATTERY_OPTIMIZER, _MANUAL_CONTROL}),
)


def _before_pre_grid_hold_ports(actual: str, path: Path) -> str:
    actual = _before_grid_ev_house_deficit(actual, path)
    for reviewed, paths in _PRE_GRID_HOLD_PORTS:
        if path in paths and actual == _git_show(reviewed, path):
            actual = _git_show(reviewed + '^', path)
    return actual


@pytest.mark.parametrize('path', sorted(set().union(*(paths for _, paths in _PRE_GRID_HOLD_PORTS))))
def test_pre_grid_hold_ports_rejoin_only_exact_source_lineage(path):
    actual = _read_smart_continuity_predecessor(path)
    # The solar reservation change has its own older guard and is peeled later.
    expected = _git_show('ee084ca3abdcb49d63b9876400406f5dbab0bdf0', path)
    assert _before_pre_grid_hold_ports(actual, path) == expected
    assert _before_pre_grid_hold_ports(actual + '\n# unreviewed\n', path) == actual + '\n# unreviewed\n'
    for revision, paths in _PRE_GRID_HOLD_PORTS:
        if path in paths:
            reviewed = _git_show(revision, path)
            assert reviewed != _git_show(revision + '^', path)
            assert _before_pre_grid_hold_ports(reviewed, path) == expected
            assert _before_pre_grid_hold_ports(reviewed + '\n# unreviewed\n', path) == reviewed + '\n# unreviewed\n'

_PRICE_LOCAL_BASE = 'e9e796b382986ca4a6cd6635f5bdcf705dba9648'
_PRICE_LOCAL_REVIEWED = 'e6bd36f0ede18a2b07e706b421aebe66672250c7'
_PRICE_RUNTIME_LOCAL = 'e82f1f5862804d59642ed753a26c849f413a377e'
_PRICE_ZERO_RELEASE_REVIEWED = '292bc4c9cbedf3bae42d1f6ee7d89caf5385153f'
_PRICE_PAID_HOLD_REVIEWED = 'b3fa4bc0930c7982822d63b73dcce4661ca06089'
_PRICE_SOLAR_DISCOVERY_REVIEWED = '79d303442023c3bb95724cdc6ae1938e093ee345'
_MERGED_PRICE_REVIEWED = 'c14f193074b488d58603fba40a3c443812cb7c49'
_MERGED_PRICE_UPSTREAM = '518afc93ccd403428db844d3029a0a2cfec9885b'
_MERGED_PRICE_LOCAL = '04d7d4658fb8e920a303bb7ccc5403161e8d757a'
_MERGED_PRICE_PATHS = {
    COORDINATOR, BATTERY_OPTIMIZER, OPTIMIZATION / 'ev_load_plan.py',
    OPTIMIZATION.parent / 'automations/actions.py', OPTIMIZATION.parent / 'automations/ev_charging_planner.py',
    OPTIMIZATION.parent / 'regression/contract.py', OPTIMIZATION.parent / 'solar_ev_headroom.py',
}
_CHARGE_NOW_AUDIT_REVIEWED = '3fb04b64bbf22465563d8bd5d392c50e9aaf07f4'
_CHARGE_NOW_AUDIT_GUARDS = {
    COORDINATOR: "return _discard_plan('idle_price_shortfall_changed')",
    OPTIMIZATION.parent / 'automations/actions.py': "if receipt.get('request') is not request or not budget or budget[0] <= .001:",
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py': "if runtime.get('_idle_price_comparison') != proof[0]:",
}

_IDLE_MONITOR_REVIEWED = '8f95240cbd1ecb0017d4f86001ced8af07f7051d'
_IDLE_MONITOR_ACTIONS = OPTIMIZATION.parent / 'automations/actions.py'
_IDLE_MONITOR_PATHS = {_IDLE_MONITOR_ACTIONS, OPTIMIZATION.parent / 'automations/ev_charging_session.py'}
_PS042_REVIEWED = '42261f67065701c06cea7c5d7bf20765954e8e77'
_PS042_GUARDS = {
    BATTERY_OPTIMIZER: 'p_ev_max_by_vehicle[vehicle][0], solar_ac_room_kw,',
    COORDINATOR: 'self._optimizer_force_state["charge_target_changed_at"] = charge_target_changed_at',
    _IDLE_MONITOR_ACTIONS: 'and not competing_fresh and not own_arbitration_fresh and not discovery_only',
}
_FULL_SOLAR_REVIEWED = 'e3e7aed124bfc523abd3fe60fae092f2d8291630'
_FULL_SOLAR_GUARDS = {
    COORDINATOR: 'solve_load_forecast = [observed_house_kw, *load_forecast[1:]]',
    _IDLE_MONITOR_ACTIONS: 'and abs(live_status[\'battery_power\']) <= 50',
    _AC_PATH: "or lease.get('owner_mode') != 'solar_surplus' or lease.get('session_id') != request['solar_session']",
    OPTIMIZATION.parent / 'solar_ev_headroom.py': 'pv_response = pv - old_pv - household_delta + redirected_export_w',
}


_HOUSEHOLD_PROJECTION_BASE = '6180e5a4cb1731532ca3eb41f16ddd7941c0dba0'
_HOUSEHOLD_PROJECTION_REVIEWED = '9fd1f77112da3b03f2d24d881dd9d1f265a30c63'


def _before_household_projection(actual, path):
    if path == BATTERY_OPTIMIZER and actual == _git_show(_HOUSEHOLD_PROJECTION_REVIEWED, path):
        return _git_show(_HOUSEHOLD_PROJECTION_BASE, path)
    return actual


def test_household_projection_lineage_preserves_refill_and_verification_guards():
    path = BATTERY_OPTIMIZER
    actual = _read_smart_continuity_predecessor(path)
    assert _before_household_projection(actual, path) == _git_show(_HOUSEHOLD_PROJECTION_BASE, path)
    for guard in ('or _solar_only_export_refill_slot(t)', 'minimum_terminal_soc=ending_soc',
                  'not self._verify_retained_deadline_plan(trial, solar, load)'):
        assert guard in actual
        changed = actual.replace(guard, 'False', 1)
        assert _before_merged_price(changed, path) == changed


_LIVE_DISPATCH_BASE = '3a8d865d6891a0289dbac05a0dd77f35b8f2607b'
_LIVE_DISPATCH_REVIEWED = '657d4373724be2072e15edbb5a3969e1374ed745'
_LIVE_DISPATCH_GUARDS = {
    COORDINATOR: ('live_projected = soc_now - rate * (end - now).total_seconds()',
                  'or self._sigenergy_export_reserve_recheck_due(self._optimizer_force_state)'),
    _IDLE_MONITOR_ACTIONS: ('and 0 < optimizer_ceiling_amps < current_amps',
                            'if not retained_open_export_rate and (abs(new_amps - effective_current_amps)'),
    OPTIMIZATION.parent / 'decision_diagnostics.py': ("'solar_live_pending_plan', 'solar_live_rate_retained'",),
}


_SCHEDULED_PRESERVE_REVIEWED = '6f9026d3597fc08fceec0468a8451dace4eb8d22'
_SOLAR_RATE_SETTLING_REVIEWED = 'b2a69408d6396c58186acd6d71ec89f382ada2b7'
_SOLAR_RAISE_ONLY_REVIEWED = '11f40fdee97dd3a7a2e0d5a6671e5ba75954a758'
_EV_START_REFUSALS = OPTIMIZATION.parent / 'automations/ev_start_refusals.py'
_MAINTAINER_EV_SOURCES = (
    (_SOLAR_RAISE_ONLY_REVIEWED, {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    (_SOLAR_RATE_SETTLING_REVIEWED, {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    (_SCHEDULED_PRESERVE_REVIEWED, {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER}),
    ('34fcc59323ffa8a1cdbb181c378622e28d10bf92', {_EV_PLANNER}),
    ('841aa7dd62919142a086f0e67cb010a54b28ffc2', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER}),
    ('d9e9b9c1b65da5649832020af5fb88dd10edc120', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER, _EV_START_REFUSALS}),
    ('bf12a5c52b1a7285fa392b8b4cbc907311eb37af', {_EV_PLANNER}),
)


_SETTINGS_FORCE_STOP_REVIEWED = 'cd6cbf9fdf8e6568dec38bb81bd0bf383dffcba7'
_SETTINGS_FORCE_STOP_GUARDS = {
    COORDINATOR: 'self._battery_restore_blocked() or self._blocked_optimizer_force_type() != kind',
    _PLANNING_RUN_MODULE: 'committed: bool = False',
    OPTIMIZATION / 'battery_controller.py': 'if force_restore or confirm:',
}


def _before_settings_force_stop(actual, path):
    if path in _SETTINGS_FORCE_STOP_GUARDS and actual == _git_show(_SETTINGS_FORCE_STOP_REVIEWED, path):
        return _git_show(_SETTINGS_FORCE_STOP_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('path,guard', _SETTINGS_FORCE_STOP_GUARDS.items())
def test_settings_force_stop_only_accepts_the_reviewed_source(path, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_settings_force_stop(actual, path) == _git_show(_SETTINGS_FORCE_STOP_REVIEWED + '^', path)
    assert actual.count(guard) == 1
    altered = actual.replace(guard, 'unreviewed', 1)
    assert _before_settings_force_stop(altered, path) == altered


def _before_maintainer_ev_sources(actual, path):
    actual = _before_settings_force_stop(actual, path)
    for revision, paths in _MAINTAINER_EV_SOURCES:
        if path in paths and actual == _git_show(revision, path):
            actual = _git_show(revision + '^', path)
    return actual


@pytest.mark.parametrize('guard,replacement', [
    ('and _site_sample_predates_ev_rate_change(live_status, state))\n    if awaiting_rate_sample:',
     'and False)\n    if awaiting_rate_sample:'),
    ('state["_ev_rate_changed_at"] = dt_util.utcnow()', 'pass'),
])
def test_solar_rate_settling_rejects_unreviewed_control_changes(guard, replacement):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = _git_show(_SOLAR_RATE_SETTLING_REVIEWED, path)
    assert _before_maintainer_ev_sources(actual, path) == _git_show(_LIVE_DISPATCH_REVIEWED, path)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, replacement, 1)
    assert _before_merged_price(changed, path) == changed


@pytest.mark.parametrize('guard,replacement', [
    ('live_status, state, timestamp_key="_solar_rate_changed_at")))', 'live_status, state)))'),
    ('state["_solar_rate_changed_at"] = dt_util.utcnow()', 'state["_ev_rate_changed_at"] = dt_util.utcnow()'),
    ('if _site_sample_predates_ev_rate_change(live_status, state):\n            deficit_kw = 0.0',
     'if _site_sample_predates_ev_rate_change(live_status, state, timestamp_key="_solar_rate_changed_at"):\n            deficit_kw = 0.0'),
])
def test_solar_raise_only_fence_rejects_changed_deficit_or_raise_authority(guard, replacement):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = _read_smart_continuity_predecessor(path)
    assert _before_maintainer_ev_sources(actual, path) == _git_show(_LIVE_DISPATCH_REVIEWED, path)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, replacement, 1)
    assert _before_merged_price(changed, path) == changed


@pytest.mark.parametrize('path,base,guard', [
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, _LIVE_DISPATCH_REVIEWED, 'and (scheduled_ready is None or scheduled_ready())'),
    (_EV_PLANNER, _CHARGE_NOW_AUDIT_REVIEWED, 'if force.get("active") and force.get("type") in {"charge", "discharge"}:'),
])
def test_maintainer_ev_sources_reject_changed_scheduled_write_guards(path, base, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_maintainer_ev_sources(actual, path) == _git_show(base, path)
    changed = actual.replace(guard, 'True  # unreviewed Scheduled control edit', 1)
    assert changed != actual
    assert _before_maintainer_ev_sources(changed, path) == changed
    assert _before_merged_price(changed, path) == changed


def _before_live_dispatch(actual, path):
    actual = _before_maintainer_ev_sources(actual, path)
    if path in _LIVE_DISPATCH_GUARDS and actual == _git_show(_LIVE_DISPATCH_REVIEWED, path):
        return _git_show(_LIVE_DISPATCH_BASE, path)
    return actual


@pytest.mark.parametrize('path,guards', _LIVE_DISPATCH_GUARDS.items())
def test_live_dispatch_guards_are_bound_to_the_exact_reviewed_sources(path, guards):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_live_dispatch(actual, path) == _git_show(_LIVE_DISPATCH_BASE, path)
    for guard in guards:
        assert guard in actual
        unreviewed = actual.replace(guard, '# unreviewed live dispatch edit', 1)
        assert _before_merged_price(unreviewed, path) == unreviewed


def _before_full_solar_recovery(actual, path):
    actual = _before_live_dispatch(actual, path)
    if path in _FULL_SOLAR_GUARDS and actual == _git_show(_FULL_SOLAR_REVIEWED, path):
        return _git_show(_FULL_SOLAR_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('path,guard', _FULL_SOLAR_GUARDS.items())
def test_full_battery_solar_recovery_accepts_only_the_reviewed_source(path, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_full_solar_recovery(actual, path) == _git_show(_FULL_SOLAR_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, '# unreviewed recovery edit', 1)
    assert _before_merged_price(changed, path) == changed


def _before_ps042(actual, path):
    actual = _before_household_projection(actual, path)
    actual = _before_full_solar_recovery(actual, path)
    if path in _PS042_GUARDS and actual == _git_show(_PS042_REVIEWED, path):
        return _git_show(_PS042_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('path,guard', _PS042_GUARDS.items())
def test_zero_export_solar_review_does_not_accept_unreviewed_edits(path, guard):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_ps042(actual, path) == _git_show(_PS042_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, '# removed coordination safeguard', 1)
    assert _before_merged_price(changed, path) == changed


def _before_idle_monitor_fix(actual, path):
    # Rejoin the previous Charge Now lineage only for the exact reviewed
    # ownership/observation edit. No optimizer or charger-policy exemption.
    actual = _before_ps042(actual, path)
    if path in _IDLE_MONITOR_PATHS and actual == _git_show(_IDLE_MONITOR_REVIEWED, path):
        return _git_show(_IDLE_MONITOR_REVIEWED + '^', path)
    return actual


def _before_charge_now_audit(actual, path):
    actual = _before_idle_monitor_fix(actual, path)
    if path in _CHARGE_NOW_AUDIT_GUARDS and actual == _git_show(_CHARGE_NOW_AUDIT_REVIEWED, path):
        return _git_show(_MERGED_PRICE_REVIEWED, path)
    return actual


def _before_merged_price(actual, path, *, base=_MERGED_PRICE_UPSTREAM):
    """On exact equality, verify both independently reviewed parent lineages."""
    actual = _before_charge_now_audit(actual, path)
    if path in _MERGED_PRICE_PATHS and actual == _git_show(_MERGED_PRICE_REVIEWED, path):
        return _git_show(base, path)
    return actual


def _read_price_history(path):
    return _before_merged_price(_read_smart_continuity_predecessor(path), path, base=_MERGED_PRICE_LOCAL)


@pytest.mark.parametrize('path', sorted(_MERGED_PRICE_PATHS))
def test_merged_price_surface_requires_exact_reviewed_source(path):
    actual = _read_smart_continuity_predecessor(path)
    assert _before_charge_now_audit(actual, path) == _git_show(_MERGED_PRICE_REVIEWED, path)
    assert _before_merged_price(actual, path) == _git_show(_MERGED_PRICE_UPSTREAM, path)
    changed = actual + '\n# unreviewed control edit\n'
    assert _before_merged_price(changed, path) == changed
    assert _before_merged_price(changed, path, base=_MERGED_PRICE_LOCAL) == changed


@pytest.mark.parametrize('path,guard', _CHARGE_NOW_AUDIT_GUARDS.items())
def test_charge_now_source_lineage_rejects_bypassed_shortfall_or_paid_guard(path, guard):
    actual = _before_idle_monitor_fix(_read_smart_continuity_predecessor(path), path)
    assert actual == _git_show(_CHARGE_NOW_AUDIT_REVIEWED, path)
    assert guard in actual
    bypassed = actual.replace(guard, 'pass # unreviewed Charge Now bypass', 1)
    assert _before_merged_price(bypassed, path) == bypassed
    assert _before_merged_price(bypassed, path, base=_MERGED_PRICE_LOCAL) == bypassed


def test_idle_monitor_lineage_does_not_accept_weaker_ownership_checks():
    path = _IDLE_MONITOR_ACTIONS
    actual = _read_smart_continuity_predecessor(path)
    assert _before_idle_monitor_fix(actual, path) == _git_show(_CHARGE_NOW_AUDIT_REVIEWED, path)
    for guard in ('and runtime.get("_idle_solar_monitor") is monitor',
                  'and get_ev_ownership(hass, config_entry, physical)[1] is original_lease'):
        changed = actual.replace(guard, 'and True', 1)
        assert changed != actual
        assert _before_merged_price(changed, path) == changed


_PRICE_SOLAR_DISCOVERY_GUARDS = {
    COORDINATOR: 'return _discard_plan(\'price_discovery_no_longer_supported\')',
    OPTIMIZATION.parent / 'automations/actions.py': "and datetime.now(dt_timezone.utc) < probe['deadline'] and ready()",
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py': "runtime['_price_solar_comparison_scope'] = scope",
    OPTIMIZATION.parent / 'solar_ev_headroom.py': 'or ev_at <= max(before[1], dispatched_at)',
}
_PRICE_PAID_HOLD_GUARDS = {
    BATTERY_OPTIMIZER: 'row[ev_on_var(v, 0)] = self.max_discharge_kw',
    COORDINATOR: "if getattr(admitted, 'price_site_hold_now', False) and price_budget[0] > .001:",
    OPTIMIZATION / 'ev_load_plan.py': 'price_site_hold_now=plan.price_site_hold_now is True',
    OPTIMIZATION.parent / 'automations/actions.py': 'or not await verify(intent) or not paid_increase_current()',
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py': "and _shared_opportunity_handover_adopted(hass, entry, physical, params)):",
    OPTIMIZATION.parent / 'regression/contract.py': 'previous_schema = expected - {"price_site_hold_now"}',
}
_PRICE_ZERO_RELEASE_GUARDS = {
    COORDINATOR: 'and series[0] <= final_ev + 1.0 and grid <= site_grid + 1.0',
    OPTIMIZATION.parent / 'automations/actions.py': "or request.get('price_cents', 0) <= 0 or adopted.get('first_slot_kw') != 0",
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py': 'allow_zero=True, price_zero=True,',
}
_PRICE_RUNTIME_GUARDS = {
    COORDINATOR: 'verified = price_budget is not None',
    OPTIMIZATION.parent / 'automations/actions.py': 'price_reduce = (callable(price_reduce_ready) and not starting and not nonpositive_price',
}
_PRICE_LOCAL_GUARDS = {
    BATTERY_OPTIMIZER: 'and price_plan.allow_grid[0]',
    COORDINATOR: 'price_battery_priority_now=plan.opportunity_power_kw > 0',
    OPTIMIZATION / 'ev_load_plan.py': 'price_battery_priority_now=plan.price_battery_priority_now is True',
    OPTIMIZATION.parent / 'automations/actions.py': 'and _running_charger_confirms_availability(',
    OPTIMIZATION.parent / 'automations/ev_charging_planner.py': '"allow_battery": False, "battery_floor_soc": floor,',
    OPTIMIZATION.parent / 'regression/contract.py': 'previous = expected - {"price_battery_priority_now"}',
}


def _before_price_solar_discovery(actual: str, path: Path) -> str:
    if path in _PRICE_SOLAR_DISCOVERY_GUARDS and actual == _git_show(_PRICE_SOLAR_DISCOVERY_REVIEWED, path):
        return _git_show(_PRICE_SOLAR_DISCOVERY_REVIEWED + '^', path)
    return actual


def _before_price_paid_hold(actual: str, path: Path) -> str:
    actual = _before_price_solar_discovery(actual, path)
    if path in _PRICE_PAID_HOLD_GUARDS and actual == _git_show(_PRICE_PAID_HOLD_REVIEWED, path):
        return _git_show(_PRICE_PAID_HOLD_REVIEWED + '^', path)
    return actual


def _before_price_zero_release(actual: str, path: Path) -> str:
    actual = _before_price_paid_hold(actual, path)
    if path in _PRICE_ZERO_RELEASE_GUARDS and actual == _git_show(_PRICE_ZERO_RELEASE_REVIEWED, path):
        return _git_show(_PRICE_ZERO_RELEASE_REVIEWED + '^', path)
    return actual


def _before_price_runtime(actual: str, path: Path) -> str:
    actual = _before_price_zero_release(actual, path)
    if path in _PRICE_RUNTIME_GUARDS and actual == _git_show(_PRICE_RUNTIME_LOCAL, path):
        return _git_show(_PRICE_LOCAL_REVIEWED, path)
    return actual


def _before_price_local(actual: str, path: Path) -> str:
    actual = _before_price_runtime(actual, path)
    if path in _PRICE_LOCAL_GUARDS and actual == _git_show(_PRICE_LOCAL_REVIEWED, path):
        return _git_show(_PRICE_LOCAL_BASE, path)
    return actual


_SMART_CONTINUITY_BASE = 'f40bdc7b6414d62b4bd4c04c3d3d0765cf903e60'
_SMART_CONTINUITY_REVIEWED = '8a74b70282233df76e74cda7d0c90f5a8afedaf5'
_SMART_CONTINUITY_MECHANISMS = {
    _SOLAR_RETEST_ROLLBACK_ACTIONS: 'and 0 < amps < runtime.get(\'current_amps\', 0)',
    _EV_PLANNER: '0 <= now - began < 90',
    _EV_PLANNER.with_name('shared_loadpoint.py'): '0 <= now.timestamp() - began < 30',
    COORDINATOR: 'power_values[0] = 0.',
    BATTERY_OPTIMIZER: 'grid_capability = min(grid_capability, plan.smart_minimum_grid_kw)',
    OPTIMIZATION / 'ev_load_plan.py': 'smart_minimum_grid_kw: float | None = None',
    OPTIMIZATION.parent / 'regression' / 'contract.py': 'previous_latest = expected - {"smart_minimum_grid_kw"}',
}


def _before_smart_session_continuity(actual: str, path: Path) -> str:
    if path in _SMART_CONTINUITY_MECHANISMS and actual == _git_show(_SMART_CONTINUITY_REVIEWED, path):
        return _git_show(_SMART_CONTINUITY_BASE, path)
    return actual


_SMART_DEPARTURE_BASE = '108f7ba7fe297552d7219af32162dc7dcc98d80d'
_SMART_DEPARTURE_REVIEWED = 'd23b5931cc8dc4844208bd0c017317e417804331'
_SMART_DEPARTURE_GUARDS = {
    _SOLAR_RETEST_ROLLBACK_ACTIONS: 'and grid_power_kw <= grid_import_tolerance_kw):',
    _EV_PLANNER: 'physical = shared_owner_id',
    COORDINATOR: 'pv_only_kw >= min_power_kw',
    BATTERY_OPTIMIZER: 'adjacent - shifted < p_ev_min_power_by_vehicle',
    OPTIMIZATION / 'ev_load_plan.py': 'smart_paid_continuity=plan.smart_paid_continuity is True',
    OPTIMIZATION.parent / 'regression' / 'contract.py': 'pre_paid_continuity = expected - {"smart_paid_continuity"}',
}


def _before_smart_departure(actual: str, path: Path) -> str:
    if path in _SMART_DEPARTURE_GUARDS and actual == _git_show(_SMART_DEPARTURE_REVIEWED, path):
        return _git_show(_SMART_DEPARTURE_BASE, path)
    return actual


_CURRENT_SOLAR_BASE = '5e458a020af292ec91846805fed26322a476d2a4'
_CURRENT_SOLAR_REVIEWED = '2bd3e681be71d545c18876ed91d8eaa57ed21179'
_CURRENT_SOLAR_GUARDS = {
    COORDINATOR: "solar_policy == \"surplus\" and not request['allow_grid'] and not request['allow_battery']",
    OPTIMIZATION.parent / 'solar_ev_headroom.py': 'min(shortfall[0], before) - home',
    OPTIMIZATION.parent / 'automations/ev_charging_session.py': 'session.start_time = dt_util.now().isoformat()',
}


_SOLAR_RUNTIME_FIX_BASE = '7e70c2f4193dc9d947d86d1c0dff30f1519bfc76'
_SOLAR_RUNTIME_FIX_REVIEWED = '5eef1f00df9a8d46cc60e174c9c9f0fdce576c7b'
_SOLAR_RUNTIME_FIX_GUARDS = {
    _SOLAR_RETEST_ROLLBACK_ACTIONS: 'slot is None or slot[2] != 0',
    _EV_PLANNER: 'and _shared_smart_pause_without_draw(self.hass, self.config_entry, vehicle_id)',
    COORDINATOR: 'keep_live_allocation=True, supersedes_plan=False',
}

_EV_GRID_CHARGE_RESERVATION_BASE = '5bd5003b71f6ff1ae532415250a97b940748e1f6'
_EV_GRID_CHARGE_RESERVATION_REVIEWED = '16b04ec6ad0a47ccaa54bcd37ec6d411cfd871ed'
_MIXED_PRIORITY_REFILL_REVIEWED = 'bfcb37d4f442352d5294c691b0599a4ef39b7df0'
_ACKNOWLEDGED_BATTERY_CLAMP_BASE = '1e231c6dc642e0319cd96b1e40d8ae2214149407'
_ACKNOWLEDGED_BATTERY_CLAMP_REVIEWED = '151d295f7ed36c98dff6d85aaf46b713d5516346'
_COORDINATED_EXTERNAL_YIELD_REVIEWED = '66b1239256f024519d363534df18b488aac959f9'
_NONPOSITIVE_SOLAR_HANDOVER_REVIEWED = '7a3919b63c9ef4944015aeec50ff563db0a08fd2'
_SHARED_OPPORTUNITY_MODULE = OPTIMIZATION.parent / 'automations/shared_opportunity.py'
_QUIET_SOLAR_DISCOVERY_REVIEWED = '49d4af6dbf53758f3a5d0639a2c35f0d15721444'
_EV_SESSION_REPORTING = OPTIMIZATION.parent / 'automations/ev_charging_session.py'
_NATIVE_NEGATIVE_IMPORT_JOINT_BUDGET = '3203d812ca4d1ea2e32323e7055960835c5119b8'
_NATIVE_PV_RUNTIME = OPTIMIZATION.parent / 'solar_production_runtime.py'
_LIVE_JOINT_CHARGE_TRIM_AND_PRICE_RETRY = 'e7dadc0d6e951556d9fd8b07e6531ff4b98279f3'
_REGULAR_CYCLE_EV_PORTS = (
    (_LIVE_JOINT_CHARGE_TRIM_AND_PRICE_RETRY, {COORDINATOR, _SIGENERGY_INVERTER,
                                             _SHARED_OPPORTUNITY_MODULE, _SOLAR_RETEST_ROLLBACK_ACTIONS}),
    (_NATIVE_NEGATIVE_IMPORT_JOINT_BUDGET, {COORDINATOR, _NATIVE_PV_RUNTIME}),
    ('552e1c12de6daddf4b61ebb361a0a0cab6989b56', {BATTERY_OPTIMIZER}),  # Close the EV floor gap without dropping lane guards.
    ('e7367998f9b940df5f0c1555791b2c5a694af449', {
        COORDINATOR, LOAD_ESTIMATOR, OPTIMIZATION.parent / '__init__.py',
    }),  # Drain the active save before removing the outgoing entry's archive.
    ('1bb41ea7314c4f34e6c04a2a9351b6390ba9c342', {
        COORDINATOR, LOAD_ESTIMATOR, OPTIMIZATION.parent / '__init__.py',
    }),  # Persist only the current isolated weather fit's observations.
    ('0319b9498b05f78b412ac26cd1ebd25d152d0ccb', {
        COORDINATOR, _SIGENERGY_INVERTER, OPTIMIZATION.parent / '__init__.py',
    }),  # Bind custom quota to its committed slot and recheck it before dispatch.
    ('ef6d4d36daa72b38dcccceaf119866b039d6213b', {COORDINATOR}),  # Use known daily totals for custom import only.
    ('97e31b0765df2e2b3ade8d6ad0209e2aa4277026', {BATTERY_OPTIMIZER}),  # Shared acquisition predicate, no routing change.
    ('0eae2b9300c6fb9448d95e9cd21469020fe8c296', {BATTERY_OPTIMIZER}),  # Solar-only recovery under a pending sale.
    ('460b0afd766aa3b7f213d6cf92bc4e8bd2d83ae2', {COORDINATOR, OPTIMIZATION / 'battery_efficiency.py'}),
    ('9463bc068b2a385e29292f988b1662d802cce375', {OPTIMIZATION / 'battery_efficiency.py'}),
    (_QUIET_SOLAR_DISCOVERY_REVIEWED, {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_SESSION_REPORTING}),
    # Retained Heat: each exact reviewed feature delta, newest first.
    ('769b7ee01628d6a57e3522d360baa3dea4f1dd1a', {LOAD_ESTIMATOR, OPTIMIZATION / 'cooling.py'}),
    ('1295787f75e5ecb64cc89b3254ebc43493483851', {COORDINATOR, LOAD_ESTIMATOR, OPTIMIZATION / 'cooling.py'}),
    ('bf838dbf38e54dd37865d8a90a27366c94e4a599', {LOAD_ESTIMATOR, OPTIMIZATION / 'cooling.py'}),
    ('073a356c4df7037f377aebfa5062e74239e4ab53', {LOAD_ESTIMATOR, OPTIMIZATION / 'cooling.py'}),
    ('19057620d177766a5d86c30d392c728b073da21e', {LOAD_ESTIMATOR, OPTIMIZATION / 'cooling.py'}),
    ('50429cbd19a08f28305e615674ad3798443c846e', {
        _SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER, OPTIMIZATION.parent / 'decision_diagnostics.py',
    }),  # Verified Solar continuation and handover after a declined Price purchase.
    ('2c2ac9564428422b4e83e7cbecbfa13a6239e3bd', {OPTIMIZATION.parent / 'solar_production_runtime.py'}),
    ('fd08410f1589a41ede08ac46114da38d92fc5947', {
        OPTIMIZATION.parent / 'solar_production.py', OPTIMIZATION.parent / 'solar_production_runtime.py',
    }),  # Retain only a verified native ceiling through an Amber gap.
    ('ebc90df472fe572ccb0d56259940fae18f99b433', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    ('d90ac46095eb3e15d6a9fe06af0470397c203241', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),
    (_NONPOSITIVE_SOLAR_HANDOVER_REVIEWED, {_SOLAR_RETEST_ROLLBACK_ACTIONS, _SHARED_OPPORTUNITY_MODULE}),
    ('d383c40a3fd47984e0c87581c123df10655ae049', {COORDINATOR}),  # A live import lane requires its Amber feed.
    ('d67b09a03e7e2ff6a8ec7d7da75b7a7e9e2da99a', {
        _SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER, COORDINATOR,
        *(OPTIMIZATION.parent / f'{module}.py' for module in (
            'decision_diagnostics', 'solar_production', 'solar_production_native', 'solar_production_runtime',
        )),
    }),  # Exact tariff transition, source proof, and native PV limit changes.
    ('489059315dec0dec440c6bba1aa2f3c1e97e581b', {COORDINATOR}),  # Exportable acquisition cost and measured discharge
    ('eb17b87f081435819e069dd32ab2d83192df7937', {COORDINATOR}),  # Away pauses Cost Neutral without changing owners
    ('570e6807d169d4f378539fb271cf37e68b1f4ae8', {BATTERY_OPTIMIZER}),  # manual export reserve recovery only
    ('de0e21e2db16dff0bfeaf5c078cd14766cfa5260', {LOAD_ESTIMATOR}),  # elapsed Away horizon across DST
    ('c217cdd590370d9f6ed0c95b6f6b6d4da9d43222', {LOAD_ESTIMATOR}),  # active Away household forecast only
    ('78f4840d2c19bc7cfc2318671dbde0c94322c168', {COORDINATOR}),  # zero charge reason without changing dispatch
    ('a0dfd3565541f101c524b4277600328076284f29', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # measured same-sample down-rate proof
    ('c7ebac8fa1de903d6769158d5b91cae92db70fa8', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # paired-evidence Solar discharge pause
    ('80c2a91b45fcb06c027b3fa771104929b7bfbf8e', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # confirmed Solar pause requalification
    ('3ca7d2168001fceb8514c8ab07290e7712d90dce', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # outage wake and recovery
    ('339e005667380e81651802adf3a4703d8475a399', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # opt-in, exact home loadpoint Stop
    ('7c6c83e375bee7a382fee874c586b67e860384a9', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # outage Stop write-time authority
    ('36bd9922828f538645585c2070b25ff6127150b2', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_PLANNER}),  # exact outage Stop
    ('228c2e1d7ef6cfb78d4753029169414e677420d3', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_START_REFUSALS}),  # outage write hold
    ('44c55b2f0bcd1ed2cd6a0d946092d5af0cdfa4d2', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_START_REFUSALS}),  # HTTP start authority
    ('dc843ecd2fdcc9061968c0a4215b8b67f7dd9eb5', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # hold refusal trace
    ('6f0e45ff9cf0022f0702f167f5f17c39629d13f9', {_SOLAR_RETEST_ROLLBACK_ACTIONS, _EV_START_REFUSALS}),  # manual-stop hold
    ('ab39d92565ebfdcb115bba21d1463e7ffd752f2b', {_EV_PLANNER}),  # preview-only proportional battery reserve
    ('a360bd1ff5fb2bd3bcd40d7b51cc25588b2fc04d', {_EV_PLANNER, _SOLAR_RETEST_ROLLBACK_ACTIONS}),  # deadline write authority
    ('36bebb5564c100cabb499db49755aa39acbe340e', {COORDINATOR, _EV_PLANNER}),  # must-reach solar top-up
    ('af545595585daef3d6df2708d0ab89b624441e1a', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # optimizer takeover
    ('91d57231aa66552468bfaeb4523db24fd2e65ba4', {_SOLAR_RETEST_ROLLBACK_ACTIONS}),  # standalone EVAC trial
    ('d43ccfc0662c7eddf574e76be7359d2188810b23', {_EV_PLANNER}),  # custom preview limits
)
_STANDALONE_GENERIC_ADOPTION_REVIEWED = '8a84c21e04bc699a11dbaf55d57ab6552ce894b6'
_ABOVE_RESERVE_RATE_RETENTION_BASE = '3533b878d0ca079373784b670d9f16dc935004ce'
_ABOVE_RESERVE_RATE_RETENTION_REVIEWED = '35908fb2d3786ec549097be93beb58d971afd1ce'


def _before_ev_grid_charge_reservation(actual: str, path: Path) -> str:
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_EV_GRID_CHARGE_RESERVATION_REVIEWED, path):
        return _git_show(_EV_GRID_CHARGE_RESERVATION_BASE, path)
    return actual


def _before_mixed_priority_refill(actual: str, path: Path) -> str:
    if path == BATTERY_OPTIMIZER and actual == _git_show(_MIXED_PRIORITY_REFILL_REVIEWED, path):
        return _git_show(_MIXED_PRIORITY_REFILL_REVIEWED + '^', path)
    return actual


def _before_acknowledged_battery_clamp(actual: str, path: Path) -> str:
    if path in (_SOLAR_RETEST_ROLLBACK_ACTIONS, COORDINATOR):
        if actual == _git_show(_ACKNOWLEDGED_BATTERY_CLAMP_REVIEWED, path):
            return _git_show(_ACKNOWLEDGED_BATTERY_CLAMP_BASE, path)
    return actual


def _before_regular_cycle_ev_ports(actual: str, path: Path) -> str:
    for reviewed, paths in _REGULAR_CYCLE_EV_PORTS:
        if path in paths and actual == _git_show(reviewed, path):
            actual = _git_show(reviewed + '^', path)
    return actual


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, 'ac_load_w = max(site_w, home_w + ev_w)'),
    (COORDINATOR, 'return max(0., grid_w + pv_w)'),
    (_NATIVE_PV_RUNTIME, 'useful_charge = max_charge'),
])
def test_negative_import_joint_budget_rejects_unreviewed_controls(path, guard):
    current = (ROOT / path).read_text(encoding='utf-8')
    prior = _git_show(_NATIVE_NEGATIVE_IMPORT_JOINT_BUDGET + '^', path)
    assert _before_regular_cycle_ev_ports(current, path) == _before_regular_cycle_ev_ports(prior, path)
    assert current.count(guard) == 1
    mutated = current.replace(guard, 'unreviewed charge rule', 1)
    assert _before_regular_cycle_ev_ports(mutated, path) == mutated


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, 'return max(planned_w, budget)'),
    (COORDINATOR, 'grid_w >= min(site_limit_w, grid_limit_kw * 1000)'),
    (COORDINATOR, "live['_shared_opportunity_price_recheck'] = request"),
    (_SIGENERGY_INVERTER, 'if rate != self._from_unsigned32(previous):'),
    (_SHARED_OPPORTUNITY_MODULE, 'old is not price_recheck'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'await trim(grid_limit_kw=max_grid_import_kw, authorized=can_trim)'),
])
def test_live_joint_charge_trim_and_price_retry_reject_unreviewed_changes(path, guard):
    current = (ROOT / path).read_text(encoding='utf-8')
    prior = _git_show(_LIVE_JOINT_CHARGE_TRIM_AND_PRICE_RETRY + '^', path)
    assert _before_regular_cycle_ev_ports(current, path) == _before_regular_cycle_ev_ports(prior, path)
    assert current.count(guard) == 1
    mutated = current.replace(guard, 'unreviewed change', 1)
    assert _before_regular_cycle_ev_ports(mutated, path) == mutated


@pytest.mark.parametrize('guard', [
    'inactive_margin = cap if vehicle in overlap_lane_ids else 0.0',
    'b_ub.append(cap - floor_energy + inactive_margin)',
    'b_ub.append(cap - floor_energy)',
])
def test_joint_ev_floor_gap_rejects_unreviewed_floor_and_overlap_changes(guard):
    actual = (ROOT / BATTERY_OPTIMIZER).read_text(encoding='utf-8')
    parent = _git_show('552e1c12de6daddf4b61ebb361a0a0cab6989b56^', BATTERY_OPTIMIZER)
    assert _before_regular_cycle_ev_ports(actual, BATTERY_OPTIMIZER) == _before_regular_cycle_ev_ports(parent, BATTERY_OPTIMIZER)
    assert actual.count(guard) == 1
    modified = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(modified, BATTERY_OPTIMIZER) == modified


def test_custom_daily_quota_lineage_rejects_unreviewed_settlement_changes():
    actual = (ROOT / COORDINATOR).read_text(encoding='utf-8')
    parent = _git_show('ef6d4d36daa72b38dcccceaf119866b039d6213b^', COORDINATOR)
    assert _before_regular_cycle_ev_ports(actual, COORDINATOR) == _before_regular_cycle_ev_ports(parent, COORDINATOR)
    guard = 'allow_reset_outside_windows=True'
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'allow_reset_outside_windows=False', 1)
    assert _before_regular_cycle_ev_ports(changed, COORDINATOR) == changed


@pytest.mark.parametrize('path,guard', [
    (LOAD_ESTIMATOR, 'archive = worker._pending_temperature_archive'),
    (LOAD_ESTIMATOR, 'rows = old.get("readings") if matching_entity and saved_unit == unit else None'),
    (COORDINATOR, 'outdoor_temperature_store_key(self.entry_id), private=True, atomic_writes=True,'),
    (OPTIMIZATION.parent / '__init__.py', 'outdoor_temperature_store_key(entry.entry_id), private=True, atomic_writes=True,'),
])
def test_temperature_archive_lineage_rejects_unreviewed_changes(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    parent = _git_show('1bb41ea7314c4f34e6c04a2a9351b6390ba9c342^', path)
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(parent, path)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, path) == changed


@pytest.mark.parametrize('path,guard', [
    (LOAD_ESTIMATOR, 'if not self._temperature_archive_saving:'),
    (LOAD_ESTIMATOR, 'await asyncio.shield(asyncio.gather(task, return_exceptions=True))'),
    (COORDINATOR, 'await estimator.async_stop_history_refresh(retire=True)'),
    (OPTIMIZATION.parent / '__init__.py', 'await coordinator.async_retire_load_history()'),
    (OPTIMIZATION.parent / '__init__.py', 'await opt_coordinator.async_retire_load_history()'),
])
def test_temperature_archive_shutdown_lineage_rejects_unreviewed_changes(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    parent = _git_show('e7367998f9b940df5f0c1555791b2c5a694af449^', path)
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(parent, path)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, path) == changed


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, 'and self._current_schedule is schedule and self._get_current_action() is action'),
    (COORDINATOR, 'if ledger.state.confidence == "unknown":\n                return False'),
    (OPTIMIZATION.parent / '__init__.py', 'sigenergy_result = await controller.force_charge(power_kw=power_kw, **guard_args)'),
    (_SIGENERGY_INVERTER, 'write = partial(write, authorized=authorized)\n            rate_result'),
])
def test_custom_daily_quota_lineage_rejects_dispatch_guard_mutations(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    parent = _git_show('0319b9498b05f78b412ac26cd1ebd25d152d0ccb^', path)
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(parent, path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, path) == changed


@pytest.mark.parametrize('guard', [
    'if p_allow_export[t] and _export_below_acquisition_cost(t)',
    'not p_allow_export[t] or _export_below_acquisition_cost(t)',
])
def test_export_acquisition_refactor_rejects_unreviewed_permission_changes(guard):
    actual = (ROOT / BATTERY_OPTIMIZER).read_text(encoding='utf-8')
    parent = _git_show('97e31b0765df2e2b3ade8d6ad0209e2aa4277026^', BATTERY_OPTIMIZER)
    assert _before_regular_cycle_ev_ports(actual, BATTERY_OPTIMIZER) == _before_regular_cycle_ev_ports(parent, BATTERY_OPTIMIZER)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, BATTERY_OPTIMIZER) == changed


@pytest.mark.parametrize('guard', [
    'if blocked or recovered[-1]:',
    'and not (export_profitable or priority_export)\n                and idx < len(grid_charge_allowed)',
])
def test_solar_export_recovery_rejects_unreviewed_charge_assumptions(guard):
    actual = (ROOT / BATTERY_OPTIMIZER).read_text(encoding='utf-8')
    parent = _git_show('0eae2b9300c6fb9448d95e9cd21469020fe8c296^', BATTERY_OPTIMIZER)
    assert _before_regular_cycle_ev_ports(actual, BATTERY_OPTIMIZER) == _before_regular_cycle_ev_ports(parent, BATTERY_OPTIMIZER)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, BATTERY_OPTIMIZER) == changed


@pytest.mark.parametrize('guard', [
    'and not manual_control_payload and rollover_prepared is None',
    'learned[0] is self._current_schedule and self.battery_efficiency_learning_enabled',
    'home_w=native_home_load_w, solar_kw=solar_forecast, export_allowed=battery_export_allowed',
])
def test_learned_battery_loss_lineage_rejects_unreviewed_dispatch_changes(guard):
    actual = (ROOT / COORDINATOR).read_text(encoding='utf-8')
    parent = _git_show('460b0afd766aa3b7f213d6cf92bc4e8bd2d83ae2^', COORDINATOR)
    assert _before_regular_cycle_ev_ports(actual, COORDINATOR) == _before_regular_cycle_ev_ports(parent, COORDINATOR)
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, COORDINATOR) == changed


@pytest.mark.parametrize('path,guard', [
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'await accept_solar_discovery(hass, entry, physical, state, ordinary_solar_ready)'),
    (_EV_SESSION_REPORTING, 'or session._solar_discovery_active != accept_solar_discovery'),
    (_EV_SESSION_REPORTING, 'if session.pending and (fresh_idle or session._solar_discovery_active):'),
])
def test_solar_discovery_reporting_lineage_rejects_unreviewed_changes(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(
        _git_show(_QUIET_SOLAR_DISCOVERY_REVIEWED + '^', path), path,
    )
    assert actual.count(guard) == 1
    altered = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(altered, path) == altered


@pytest.mark.parametrize('path,guard', [
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'nonpositive_price_timing=config_entry.options.get('),
    (_SHARED_OPPORTUNITY_MODULE, "and request.get('allow_grid') is True"),
    (_SHARED_OPPORTUNITY_MODULE, "and request.get('price_level_timing') == nonpositive_price_timing"),
])
def test_nonpositive_solar_handover_lineage_rejects_unreviewed_guards(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(
        _git_show(_NONPOSITIVE_SOLAR_HANDOVER_REVIEWED + '^', path), path,
    )
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, path) == changed


@pytest.mark.parametrize('guard', [
    'if bucket + bucket_width <= departed:',
    'elif recent_start <= bucket and bucket + bucket_width <= end:',
    'if coverage < timedelta(hours=RECENT_LOAD_MIN_COVERAGE_HOURS):',
    'current_time = start_time.astimezone(timezone.utc) if away and start_time.tzinfo else start_time',
])
def test_away_clock_forecast_admits_only_reviewed_history_sources(guard):
    reviewed = 'c217cdd590370d9f6ed0c95b6f6b6d4da9d43222'
    actual = (ROOT / LOAD_ESTIMATOR).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, LOAD_ESTIMATOR) == _before_regular_cycle_ev_ports(
        _git_show(reviewed + '^', LOAD_ESTIMATOR), LOAD_ESTIMATOR,
    )
    assert actual.count(guard) == 1
    edited = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(edited, LOAD_ESTIMATOR) == edited


@pytest.mark.parametrize('guard', [
    'and components.get("persistent_unknown_kwh", 0.0) <= 1e-6',
    'and (last_soc is None or soc <= last_soc + 1e-6)',
    'if target_kwh > self._battery_provenance_total_kwh() + 1e-6:',
])
def test_exportable_acquisition_and_discharge_accept_only_reviewed_coordinator(guard):
    reviewed = '489059315dec0dec440c6bba1aa2f3c1e97e581b'
    actual = _git_show(reviewed, COORDINATOR)
    assert _before_regular_cycle_ev_ports(actual, COORDINATOR) == _before_regular_cycle_ev_ports(
        _git_show(reviewed + '^', COORDINATOR), COORDINATOR,
    )
    assert actual.count(guard) == 1
    edited = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(edited, COORDINATOR) == edited


@pytest.mark.parametrize('guard', [
    'if self.cost_neutral_enabled and self.away_mode != was_away:',
    'if paused := self._away_cost_neutral_status():',
])
def test_away_cost_neutral_transition_accepts_only_the_reviewed_coordinator(guard):
    reviewed = 'eb17b87f081435819e069dd32ab2d83192df7937'
    actual = (ROOT / COORDINATOR).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, COORDINATOR) == _before_regular_cycle_ev_ports(
        _git_show(reviewed + '^', COORDINATOR), COORDINATOR,
    )
    assert actual.count(guard) == 1
    edited = actual.replace(guard, 'if True:', 1)
    assert _before_regular_cycle_ev_ports(edited, COORDINATOR) == edited


@pytest.mark.parametrize('guard', [
    'if command_w != 0:',
    'if mains_w is None:\n            return None',
    'if charge_block_reason is not None and restored is False:',
])
def test_zero_grid_charge_reason_accepts_only_the_reviewed_source_delta(guard):
    reviewed = '78f4840d2c19bc7cfc2318671dbde0c94322c168'
    actual = (ROOT / COORDINATOR).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, COORDINATOR) == _before_regular_cycle_ev_ports(
        _git_show(reviewed + '^', COORDINATOR), COORDINATOR,
    )
    assert actual.count(guard) == 1
    edited = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(edited, COORDINATOR) == edited


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, '(deadline_top_up and strategy == "time_critical")'),
    (COORDINATOR, 'and not _effective("get_effective_limit_grid_import", "limit_grid_import", False)'),
    (_EV_PLANNER, 'if deadline_top_up and is_time_critical:'),
    (_EV_PLANNER, 'grid_kw = combined_kw - solar_kw'),
    (_EV_PLANNER, 'and not live_settings.get_effective_limit_grid_import(now.weekday())'),
    (_EV_PLANNER, 'or slot[1:] != original_slot[1:]'),
    (_EV_PLANNER, 'self._planned_battery_preview(entry_data, config) if use_battery_plan else None'),
    (_EV_PLANNER, 'forecast_options = {"use_battery_plan": True} if preview else {}'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'battery_charge_ready() and owner_ready()'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'dispatch_kw["authorize_write"] = lambda: shared_guard() and ('),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'def yield_to_adopted_slot():'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, '_optimizer_ev_slot(hass, entry, physical, params) is None'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'if _smart_start_manual_hold(hass, config_entry, vehicle_id, params):'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'and (scheduled_start_ready is None or scheduled_start_ready()))'),
    (_EV_START_REFUSALS, '"manual_stop_hold":'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'selection_episode() != episode'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'lease is original_lease and _generic_start_lease_identity(lease) == identity'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'selection_only=shared_binding is not None'),
    (_EV_START_REFUSALS, '"http_start_superseded":'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'if outage_held():'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'or runtime.get("ownership") is not lease'),
    (_EV_PLANNER, 'or state.charging_generation != snapshot["generation"]'),
    (_EV_START_REFUSALS, '"grid_outage":'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, '"ready": lambda: exact_session() and covered()'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'not lease.get("adoption_provenance") or ev_outage_stops_all_charging(hass, config_entry)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'if config_entry is not None and _automatic_outage_hold(hass, config_entry, params):'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'active_grid_hold() and is_current_ev_power_observation(observed_at)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'if function.__name__ == "_action_start_ev_charging_dynamic_locked":\n                            _explain_start_refusal("stop_unconfirmed")'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'elapsed = min(elapsed, max(0.0, since_idle))'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, '# A new physical Start cannot reuse the pre-Stop surplus timer.\n            state["high_surplus_start"] = None'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'if policy_dispatch is not None and pending.get("dispatch_at") is None:'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'controller._shared_write_authorized = policy_stop_write_authorized'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'or not is_current_ev_power_observation(at, at=now, max_age=age)):'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'in_grace and available_amps + 1e-9 < min_amps and gap_reason is None'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'and not pending["params"].get("_shared_runtime_pause")):'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, "cut['observation'] == downrate_observation"),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, "_datetime_is_after(downrate_meter[1], cut['changed_at'])"),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'shed_kw + grid_import_tolerance_kw + 1e-9 >= grid_power_kw'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'not retained_open_export_rate and not retained_after_cut'),
])
def test_regular_cycle_ev_ports_reject_source_and_takeover_bypasses(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, path) == _git_show('5c979812741850e38ef7a612f39fc5ed26b1b88b', path)
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(mutated, path) == mutated


def test_manual_export_recovery_admits_only_the_reviewed_optimizer_delta():
    reviewed = '570e6807d169d4f378539fb271cf37e68b1f4ae8'
    actual = (ROOT / BATTERY_OPTIMIZER).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, BATTERY_OPTIMIZER) == _before_regular_cycle_ev_ports(
        _git_show(reviewed + '^', BATTERY_OPTIMIZER), BATTERY_OPTIMIZER,
    )
    guard = 'for idx, mode in enumerate((manual_mode_slots or [])[:n]):\n                if mode == "export":'
    assert actual.count(guard) == 1
    edited = actual.replace(guard, 'for idx in range(n):\n                if True:', 1)
    assert _before_regular_cycle_ev_ports(edited, BATTERY_OPTIMIZER) == edited


def _before_above_reserve_rate_retention(actual: str, path: Path) -> str:
    actual = _before_regular_cycle_ev_ports(actual, path)
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_ABOVE_RESERVE_RATE_RETENTION_REVIEWED, path):
        return _git_show(_ABOVE_RESERVE_RATE_RETENTION_BASE, path)
    return actual


def _before_standalone_generic_adoption(actual: str, path: Path) -> str:
    actual = _before_above_reserve_rate_retention(actual, path)
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_STANDALONE_GENERIC_ADOPTION_REVIEWED, path):
        return _git_show(_STANDALONE_GENERIC_ADOPTION_REVIEWED + '^', path)
    return actual


def _before_coordinated_external_yield(actual: str, path: Path) -> str:
    actual = _before_regular_cycle_ev_ports(actual, path)
    if path == _EV_PLANNER and actual == _git_show(_COORDINATED_EXTERNAL_YIELD_REVIEWED, path):
        return _git_show(_COORDINATED_EXTERNAL_YIELD_REVIEWED + '^', path)
    return actual


def _before_solar_runtime_fixes(actual: str, path: Path) -> str:
    actual = _before_standalone_generic_adoption(actual, path)
    actual = _before_coordinated_external_yield(actual, path)
    actual = _before_acknowledged_battery_clamp(actual, path)
    actual = _before_mixed_priority_refill(actual, path)
    actual = _before_ev_grid_charge_reservation(actual, path)
    if path in _SOLAR_RUNTIME_FIX_GUARDS and actual == _git_show(_SOLAR_RUNTIME_FIX_REVIEWED, path):
        return _git_show(_SOLAR_RUNTIME_FIX_BASE, path)
    return actual


@pytest.mark.parametrize('guard', [
    'or p_mode[future_idx] not in (None, "charge", "self_use")',
    'or not p_grid_charge_allowed[future_idx]',
    'or p_block_charge[future_idx]',
    'paired_recharge_union.update(recharge_indices)',
])
def test_mixed_priority_refill_lineage_rejects_unreviewed_edits(guard):
    actual = _before_regular_cycle_ev_ports(
        (ROOT / BATTERY_OPTIMIZER).read_text(encoding='utf-8'), BATTERY_OPTIMIZER,
    )
    assert _before_mixed_priority_refill(actual, BATTERY_OPTIMIZER) == _git_show(
        _MIXED_PRIORITY_REFILL_REVIEWED + '^', BATTERY_OPTIMIZER,
    )
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_mixed_priority_refill(mutated, BATTERY_OPTIMIZER) == mutated


@pytest.mark.parametrize('guard', [
    'start <= changed <= now < expires',
    'allow_provisional_taper=initial_reservation_kw == initial_planned_kw',
    'if not battery_charge_ready():',
    'return latest_force_kw == budgeted_force_kw',
    'or not _ev_battery_charge_reservation_is_current(hass, config_entry, capped, planned_kw, reservation_kw)',
    'or get_ev_ownership(hass, config_entry, vehicle_id)[1] is not shared_lease',
])
def test_ev_grid_charge_reservation_lineage_rejects_unreviewed_edits(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    before_adoption = _before_standalone_generic_adoption((ROOT / path).read_text(encoding='utf-8'), path)
    actual = _before_acknowledged_battery_clamp(before_adoption, path)
    assert _before_ev_grid_charge_reservation(actual, path) == _git_show(_EV_GRID_CHARGE_RESERVATION_BASE, path)
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_ev_grid_charge_reservation(mutated, path) == mutated


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, 'charge_action=force_window_action if force_type == "charge" else None'),
    (COORDINATOR, 'charge_action=action,'),
    (COORDINATOR, 'previous.get("charge_command_plan") == plan'),
    (COORDINATOR, 'recovery_until = now + timedelta(seconds=60)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'force.get("charge_command_plan") == (start, scheduled_w)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'start <= now < min(expires, start + timedelta(minutes=interval))'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, 'and now < recovery_until)'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, '_ev_battery_charge_is_import_limited(hass, entry, params) == import_limited'),
])
def test_acknowledged_battery_clamp_lineage_rejects_unreviewed_edits(path, guard):
    actual = _before_standalone_generic_adoption((ROOT / path).read_text(encoding='utf-8'), path)
    assert _before_acknowledged_battery_clamp(actual, path) == _git_show(
        _ACKNOWLEDGED_BATTERY_CLAMP_BASE, path,
    )
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_acknowledged_battery_clamp(mutated, path) == mutated


@pytest.mark.parametrize('guard', [
    'if is_shared_stop_fenced(hass, config_entry, loadpoint_id):',
    'get_external_control_policy(hass, config_entry, profile) == EXTERNAL_CONTROL_POLICY_YIELD',
    'lease.get("owner") == "external" and lease.get("active_profile_id") == profile',
    'or is_fresh_external_shared_observation(',
])
def test_coordinated_external_yield_lineage_rejects_unreviewed_edits(guard):
    path = _EV_PLANNER
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_coordinated_external_yield(actual, path) == _git_show(
        _COORDINATED_EXTERNAL_YIELD_REVIEWED + '^', path,
    )
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_coordinated_external_yield(mutated, path) == mutated


@pytest.mark.parametrize('guard', [
    'if stopped is not None and changed <= stopped:',
    'max(changed, now - _GENERIC_RUNNING_ADOPTION_MAX_AGE) <= stamp <= now',
    'binding_for_entry(config_entry) is None\n                                    and not params.get("shared_loadpoint_binding")',
    'if standalone_price and switch_domain and not start_dispatched:',
    '_generic_running_switch_observation(hass, params, switch_entity) != running_switch',
])
def test_standalone_generic_adoption_lineage_rejects_unreviewed_edits(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_standalone_generic_adoption(actual, path) == _git_show(
        _STANDALONE_GENERIC_ADOPTION_REVIEWED + '^', path,
    )
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_standalone_generic_adoption(mutated, path) == mutated


@pytest.mark.parametrize('guard', [
    '0 < grid_power_w - max_grid_import_kw * 1000 <= _SITE_HEADROOM_EPSILON_KW * 1000 + 1e-6',
    'not (prioritise_ev or no_grid_import or physical_restart_required or bridge_slot or boost)',
    'not _phase_load_management_applies(hass, config_entry, params)\n        and effective_battery_target_kw > 0',
    'max(target_battery_charge_kw, effective_battery_target_kw) + _BATTERY_TARGET_SHORTFALL_KW',
    'rate_meter is not None and abs(site_at - rate_meter[1]) <= timedelta(seconds=5)',
    'rate_headroom_kw = 0.0 if retain_at_import_limit else grid_headroom_kw',
    'new_amps = min(new_amps, optimizer_ceiling_amps)',
])
def test_above_reserve_rate_retention_lineage_rejects_unreviewed_edits(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_above_reserve_rate_retention(actual, path) == _git_show(
        _ABOVE_RESERVE_RATE_RETENTION_BASE, path,
    )
    assert guard in actual
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_above_reserve_rate_retention(mutated, path) == mutated


@pytest.mark.parametrize('path,guard', _SOLAR_RUNTIME_FIX_GUARDS.items())
def test_solar_runtime_fixes_reject_unreviewed_edits(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_solar_runtime_fixes(actual, path) == _git_show(_SOLAR_RUNTIME_FIX_BASE, path)
    assert guard in actual
    mutated = actual.replace(guard, 'False', 1)
    assert _before_solar_runtime_fixes(mutated, path) == mutated


def _before_current_solar_fixes(actual: str, path: Path) -> str:
    actual = _before_solar_runtime_fixes(actual, path)
    if path in _CURRENT_SOLAR_GUARDS and actual == _git_show(_CURRENT_SOLAR_REVIEWED, path):
        return _git_show(_CURRENT_SOLAR_BASE, path)
    return actual


def _read_before_current_solar_fixes(path: Path) -> str:
    return _before_current_solar_fixes((ROOT / path).read_text(encoding='utf-8'), path)


@pytest.mark.parametrize('path,guard', _CURRENT_SOLAR_GUARDS.items())
def test_current_solar_fixes_admit_only_exact_reviewed_sources(path, guard):
    actual = _before_solar_runtime_fixes((ROOT / path).read_text(encoding='utf-8'), path)
    assert guard in actual
    assert _before_current_solar_fixes(actual, path) == _git_show(_CURRENT_SOLAR_BASE, path)
    mutated = actual.replace(guard, 'unreviewed', 1)
    assert _before_current_solar_fixes(mutated, path) == mutated


def _read_smart_continuity_predecessor(path: Path) -> str:
    return _before_smart_session_continuity(_before_smart_departure(_read_before_current_solar_fixes(path), path), path)


@pytest.mark.parametrize('path,guard', _SMART_DEPARTURE_GUARDS.items())
def test_smart_departure_admits_only_reviewed_changes(path, guard):
    actual = _read_before_current_solar_fixes(path)
    assert guard in actual
    assert _before_smart_departure(actual, path) == _git_show(_SMART_DEPARTURE_BASE, path)
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_smart_departure(changed, path) == changed


@pytest.mark.parametrize('path,guard', _SMART_CONTINUITY_MECHANISMS.items())
def test_smart_session_continuity_admits_only_exact_reviewed_changes(path, guard):
    actual = _before_smart_departure(_read_before_current_solar_fixes(path), path)
    assert guard in actual
    assert _before_smart_session_continuity(actual, path) == _git_show(_SMART_CONTINUITY_BASE, path)
    altered = actual.replace(guard, 'unreviewed', 1)
    assert altered != actual
    assert _before_smart_session_continuity(altered, path) == altered


def _read_existing_surface(path: Path) -> str:
    """Walk older lineage checks from the exact reviewed Price delta only."""
    return _before_price_local(_before_merged_price(_read_smart_continuity_predecessor(path), path), path)


@pytest.mark.parametrize('path,guard', list(_PRICE_LOCAL_GUARDS.items()))
def test_price_local_lineage_only_accepts_the_exact_reviewed_delta(path, guard):
    actual = _before_price_runtime(_read_price_history(path), path)
    assert actual == _git_show(_PRICE_LOCAL_REVIEWED, path)
    assert _before_price_local(actual, path) == _git_show(_PRICE_LOCAL_BASE, path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_price_local(changed, path) == changed


@pytest.mark.parametrize('path,guard', list(_PRICE_RUNTIME_GUARDS.items()))
def test_price_runtime_lineage_rejects_live_proof_bypasses(path, guard):
    actual = _before_price_zero_release(_read_price_history(path), path)
    assert actual == _git_show(_PRICE_RUNTIME_LOCAL, path)
    assert _before_price_runtime(actual, path) == _git_show(_PRICE_LOCAL_REVIEWED, path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_price_local(changed, path) == changed


@pytest.mark.parametrize('path,guard', list(_PRICE_ZERO_RELEASE_GUARDS.items()))
def test_price_zero_release_lineage_rejects_unreviewed_changes(path, guard):
    actual = _before_price_paid_hold(_read_price_history(path), path)
    assert actual == _git_show(_PRICE_ZERO_RELEASE_REVIEWED, path)
    assert _before_price_zero_release(actual, path) == _git_show(_PRICE_ZERO_RELEASE_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_price_local(changed, path) == changed


@pytest.mark.parametrize('path,guard', list(_PRICE_PAID_HOLD_GUARDS.items()))
def test_price_paid_hold_lineage_rejects_unreviewed_changes(path, guard):
    actual = _before_price_solar_discovery(_read_price_history(path), path)
    assert actual == _git_show(_PRICE_PAID_HOLD_REVIEWED, path)
    assert _before_price_paid_hold(actual, path) == _git_show(_PRICE_PAID_HOLD_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_price_local(changed, path) == changed


@pytest.mark.parametrize('path,guard', list(_PRICE_SOLAR_DISCOVERY_GUARDS.items()))
def test_price_solar_discovery_lineage_rejects_unreviewed_changes(path, guard):
    actual = _read_price_history(path)
    assert actual == _git_show(_PRICE_SOLAR_DISCOVERY_REVIEWED, path)
    assert _before_price_solar_discovery(actual, path) == _git_show(_PRICE_SOLAR_DISCOVERY_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_price_local(changed, path) == changed


def _before_native_ac_input(actual: str, path: Path) -> str:
    actual = _before_pre_grid_hold_ports(actual, path)
    if path in {BATTERY_OPTIMIZER, COORDINATOR, OPTIMIZATION.parent / 'native_ac_output.py'} and actual == _git_show(_NATIVE_AC_INPUT_REVIEWED, path):
        return _git_show(_NATIVE_AC_INPUT_REVIEWED + '^', path)
    return actual


def _before_smart_solar_partial_reserve(actual: str, path: Path) -> str:
    actual = _before_pre_grid_hold_ports(actual, path)
    if (path == _SOLAR_RETEST_ROLLBACK_ACTIONS
            and hashlib.sha256(actual.encode('utf-8')).hexdigest() == _SMART_SOLAR_PARTIAL_RESERVE_SHA256):
        return _git_show(_EVAC_SOLAR_REATTACH_REVIEWED, path)
    return actual


@pytest.mark.parametrize('guard', [
    'protected_charge_kw = min(battery_charge_kw, max(0.0, grid_kw))',
    'profile, index, start, power_kw, charge_kw',
    'and _smart_solar_redirect_scope(hass, config_entry, vehicle_id, params) == redirect_scope',
])
def test_smart_solar_partial_reserve_lineage_rejects_guard_mutations(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = _read_smart_continuity_predecessor(path)
    assert _before_smart_solar_partial_reserve(actual, path) == _git_show(_EVAC_SOLAR_REATTACH_REVIEWED, path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_smart_solar_partial_reserve(changed, path) == changed


def _before_evac_solar_reattach(actual: str, path: Path) -> str:
    actual = _before_smart_solar_partial_reserve(actual, path)
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_EVAC_SOLAR_REATTACH_REVIEWED, path):
        return _git_show(_EVAC_SOLAR_REATTACH_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('path, reverse, reviewed, guard', [
    (BATTERY_OPTIMIZER, _before_native_ac_input, _NATIVE_AC_INPUT_REVIEWED,
     'b_ub.append(native_ac_input_limit_kw + p_solar[t])'),
    (COORDINATOR, _before_native_ac_input, _NATIVE_AC_INPUT_REVIEWED,
     'native_ac_input_limit(self.hass, self._entry, plan, fixed_ev_load_w)'),
    (OPTIMIZATION.parent / 'native_ac_output.py', _before_native_ac_input, _NATIVE_AC_INPUT_REVIEWED,
     'values.get("optimization_native_ac_output_single_hybrid_attested") is not True'),
    (_SOLAR_RETEST_ROLLBACK_ACTIONS, _before_evac_solar_reattach, _EVAC_SOLAR_REATTACH_REVIEWED,
     'or not raw.is_connected or not raw.is_charging or limit != expected_amps'),
])
def test_ac_input_and_reload_recovery_admit_only_the_reviewed_source(path, reverse, reviewed, guard):
    actual = _read_existing_surface(path)
    assert reverse(actual, path) == _git_show(reviewed + '^', path)
    assert guard in actual
    edited = actual.replace(guard, 'unreviewed', 1)
    assert reverse(edited, path) == edited


def _before_external_solar_adoption(actual: str, path: Path) -> str:
    actual = _before_evac_solar_reattach(actual, path)
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_EXTERNAL_SOLAR_ADOPTION_REVIEWED, path):
        return _git_show(_EXTERNAL_SOLAR_ADOPTION_REVIEWED + '^', path)
    return actual


def _before_solar_retest_rollback(actual: str, path: Path) -> str:
    actual = _before_external_solar_adoption(actual, path)
    if path == _SOLAR_RETEST_ROLLBACK_ACTIONS and actual == _git_show(_SOLAR_RETEST_ROLLBACK_REVIEWED, path):
        return _git_show(_SOLAR_RETEST_ROLLBACK_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('guard', [
    'and live_plan_bridge and cap is None and allowed and sample is None',
    'state.get(\'current_amps\') == effective_current_amps > new_amps',
    '_sigen_solar_sample_still_current(entry_data, baseline_rollback_at, zero_export=True)',
])
def test_solar_retest_rollback_admits_only_reviewed_rate_reduction(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = _before_external_solar_adoption(_read_existing_surface(path), path)
    assert _before_solar_retest_rollback(actual, path) == _git_show(_SOLAR_RETEST_ROLLBACK_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_solar_retest_rollback(changed, path) == changed


@pytest.mark.parametrize('guard', [
    'or _running_ev_gap_scope(hass, config_entry, vehicle_id, params, state,',
    'and external_sample_is_usable()',
    'supported_kw = max(0., observed_current_power_kw - zero_export_deficit_kw)',
])
def test_external_solar_adoption_admits_only_reviewed_continuation(guard):
    path = _SOLAR_RETEST_ROLLBACK_ACTIONS
    actual = _before_evac_solar_reattach(_read_existing_surface(path), path)
    assert _before_external_solar_adoption(actual, path) == _git_show(_EXTERNAL_SOLAR_ADOPTION_REVIEWED + '^', path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_external_solar_adoption(changed, path) == changed


def _before_paid_smart_rolling(actual: str, path: Path) -> str:
    actual = _before_native_ac_input(actual, path)
    actual = _before_solar_retest_rollback(actual, path)
    if path in _PAID_SMART_ROLLING_PATHS and actual == _git_show(_PAID_SMART_ROLLING_REVIEWED, path):
        return _git_show(_PAID_SMART_ROLLING_BASE, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (BATTERY_OPTIMIZER, 'p_ev_allow_grid[vehicle][0] and not is_opportunistic_period(vehicle, 0)'),
    (COORDINATOR, 'and selector_changed is not None and adopted.get("selector_changed") == selector_changed'),
    (COORDINATOR, 'and not is_shared_stop_fenced(hass, self.config_entry, shared_physical_loadpoint)'),
    (OPTIMIZATION.parent / 'automations/actions.py', 'and observation.binding_id == vehicle_id and observation.charging is False'),
])
def test_paid_smart_rolling_only_admits_the_reviewed_guards(path, guard):
    actual = _before_external_solar_adoption(_read_existing_surface(path), path)
    actual = _before_native_ac_input(actual, path)
    assert _before_paid_smart_rolling(actual, path) == _git_show(_PAID_SMART_ROLLING_BASE, path)
    assert guard in actual
    edited = actual.replace(guard, 'unreviewed', 1)
    assert _before_paid_smart_rolling(edited, path) == edited


def _before_smart_start(actual: str, path: Path) -> str:
    actual = _before_paid_smart_rolling(actual, path)
    if path in _SMART_START_PATHS and actual == _git_show(_SMART_START_REVIEWED, path):
        return _git_show(_SMART_START_REVIEWED + '^', path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (COORDINATOR, 'settlement_import_prices=cost_neutral_import_prices'),
    (COORDINATOR, '_historical_ev_advisory_presence_entities'),
    (COORDINATOR, 'forecast, self._price_timestamps(1)[0]'),
    (OPTIMIZATION.parent / 'automations/actions.py', 'if paid_smart_start:'),
    (OPTIMIZATION.parent / 'automations/actions.py', 'requested is not None and requested > ceiling'),
    (OPTIMIZATION.parent / 'automations/ev_charging_planner.py', 'if waiting_for_paid_allocation:'),
    (OPTIMIZATION.parent / 'automations/ev_pricing.py', 'if start <= now < end:'),
    (OPTIMIZATION.parent / 'automations/ev_start_refusals.py', '"smart_start_tariff_pending"'),
])
def test_smart_start_period_authority_accepts_only_reviewed_sources(path, guard):
    actual = _read_existing_surface(path)
    assert _before_smart_start(actual, path) == _git_show(_SMART_START_REVIEWED + '^', path)
    assert guard in actual
    mutation = actual.replace(guard, 'unreviewed', 1)
    assert _before_smart_start(mutation, path) == mutation


def _before_2118_ports(actual: str, path: Path) -> str:
    actual = _before_smart_start(actual, path)
    if path in _UPSTREAM_2118_PATHS and actual == _git_show(_UPSTREAM_2118_REVIEWED, path):
        return _git_show(_UPSTREAM_2118_PREVIOUS, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (COORDINATOR, 'floors[idx] = max(baseline, floors[idx], best_target)'),
    (COORDINATOR, 'matches_display or math.isclose(profile[0], floor, abs_tol=1e-9)'),
    (COORDINATOR, 'self._current_export_floor_breach(export_action)'),
    (COORDINATOR, 'or forecast_house_kw > load[0] + 1e-9'),
    (BATTERY_OPTIMIZER, 'manual_control_slots[idx] is None'),
    (OPTIMIZATION / 'cost_neutral.py', '0 <= target <= COST_NEUTRAL_DAILY_TARGET_MAX'),
    (OPTIMIZATION.parent / 'automations/actions.py', 'and _smart_solar_redirect_scope(hass, config_entry, vehicle_id, params) == redirect_scope'),
    (OPTIMIZATION.parent / 'automations/ev_charging_planner.py', 'config.get("provider_only") is not True'),
])
def test_2118_ports_reject_other_control_variants(path, guard):
    actual = _read_existing_surface(path)
    assert _before_2118_ports(actual, path) == _git_show(_UPSTREAM_2118_PREVIOUS, path)
    assert guard in actual
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_2118_ports(changed, path) == changed


def test_2118_no_speculative_refill_or_standalone_bridge():
    assert not (ROOT / OPTIMIZATION / 'pre_refill_floor.py').exists()
    assert '_try_pre_refill_reserve' not in _read_existing_surface(COORDINATOR)
    planner = ROOT / OPTIMIZATION.parent / 'automations/ev_charging_planner.py'
    assert '_planned_grid_bridge_window' not in planner.read_text(encoding='utf-8')


def _before_net_meter(actual: str, path: Path) -> str:
    actual = _before_2118_ports(actual, path)
    if path in (COORDINATOR, BATTERY_OPTIMIZER) and actual == _git_show(_INTERVAL_EVAC_REVIEWED, path):
        actual = _git_show(_INTERVAL_EVAC_REVIEWED + '^^', path)
    if path == COORDINATOR and actual == _git_show(_AMBER_READY_REVIEWED, path):
        actual = _git_show(_AMBER_READY_REVIEWED + '^', path)
    if path == LOAD_ESTIMATOR and actual == _git_show(_OPEN_COOLING_REVIEWED, path):
        return _git_show(_OPEN_COOLING_REVIEWED + '^', path)
    if path in (COORDINATOR, BATTERY_OPTIMIZER) and actual == _git_show(_NET_METER_REVIEWED, path):
        return _git_show(_NET_METER_BASE, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (BATTERY_OPTIMIZER, 'can_export and sell > buy'),
    (BATTERY_OPTIMIZER, 'and retains_ev_energy(trial, result)'),
    (BATTERY_OPTIMIZER, 'soc > self_consumption_floor'),
    (BATTERY_OPTIMIZER, 'and not charge_blocked and soc > self_consumption_floor'),
    (BATTERY_OPTIMIZER, 'outlet + net_dc'),
    (BATTERY_OPTIMIZER, 'EV_SCHEDULE_W_DECIMALS = 1'),
    (COORDINATOR, 'planned and len(planned) == len(self._last_solar_forecast)'),
    (COORDINATOR, 'owner is not schedule or used != live'),
    (COORDINATOR, 'if now >= start + timedelta(seconds=120)'),
    (COORDINATOR, 'self._committed_idle_import = (result.schedule, idle_import)'),
    (COORDINATOR, 'planned = min(planned, surplus)'),
    (COORDINATOR, 'min(interval_floors), export_reserve_floor=interval_floors'),
    (COORDINATOR, 'floor = max(floor, planned_floors[i])'),
    (COORDINATOR, 'level / 100 <= cutoff'),
    (BATTERY_OPTIMIZER, 'if soc <= cutoff:'),
    (BATTERY_OPTIMIZER, 'if (vehicle, period_index) in boost_source_slots else None'),
])
def test_net_meter_lineage_rejects_mutations(path, guard):
    actual = _read_existing_surface(path)
    assert guard in actual
    assert _before_net_meter(actual, path) == _git_show(_NET_METER_BASE, path)
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_archive(changed, path) == changed


def _before_archive(actual: str, path: Path) -> str:
    actual = _before_net_meter(actual, path)
    if path in _ARCHIVE_PINS and hashlib.sha256(actual.encode()).hexdigest() == _ARCHIVE_PINS[path]:
        return _git_show(_ARCHIVE_BASE, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (COORDINATOR, 'attach(diagnostic_recorder, self, fixed_ev_load_w, native_home_load_w)'),
    (LOAD_ESTIMATOR, 'tuple(forecast_temps)'),
    (LOAD_ESTIMATOR, 'and all(ts in paired for ts, _ in peers)'),
    (OPTIMIZATION.parent / 'decision_diagnostics.py', "writer.offer('plan', event"),
])
def test_passive_archive_lineage_rejects_mutations(path, guard):
    source = _read_existing_surface(path)
    assert guard in source
    assert hashlib.sha256(_before_net_meter(source, path).encode()).hexdigest() == _ARCHIVE_PINS[path]
    assert _before_archive(source, path) == _git_show(_ARCHIVE_BASE, path)
    changed = source.replace(guard, 'unreviewed', 1)
    assert _before_archive(changed, path) == changed


def _before_slot_coordination(actual: str, path: Path) -> str:
    actual = _before_archive(actual, path)
    if path in _SLOT_PATHS and actual == _git_show(_SLOT_REVIEWED, path):
        return _git_show(_SLOT_BASE, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (COORDINATOR, 'if await self._join_ev_boundary(boundary_timing):'),
    (COORDINATOR, "if site.get('_shared_opportunity_request') is not request:"),
    (COORDINATOR, 'await parallel_reserve.drain(discard=True)'),
    (_PLANNING_RUN_MODULE, 'self.before.backup_reserve != optimizer.backup_reserve'),
    (_PLANNING_RUN_MODULE, "not stats.get('mode_converged')"),
    (_PLANNING_RUN_MODULE, 'not plan.smart_overlap and not plan.deadline_requirements'),
    (OPTIMIZATION.parent / 'automations/actions.py', 'min(executable_available_amps, ceiling)'),
    (_AC_PATH, 'values.get("optimization_native_ac_output_single_hybrid_attested") is not True'),
    (_AC_PATH, 'canonical_shared_loadpoint_id(entry, vehicle) != "sigenergy_charger"'),
    (COORDINATOR, 'return native_ac_output_limit(entry, ev_charge_plan, fixed_ev_load_w)'),
    (OPTIMIZATION.parent / 'decision_diagnostics.py', 'amber_trade_price_changed_during_solve'),
])
def test_slot_reserve_lineage_rejects_unreviewed_changes(path, guard):
    source = _read_existing_surface(path)
    assert _before_archive(source, path) == _git_show(_SLOT_REVIEWED, path)
    if path in _SLOT_PATHS:
        assert _before_slot_coordination(source, path) == _git_show(_SLOT_BASE, path)
    changed = source.replace(guard, 'unreviewed', 1)
    assert changed != _git_show(_SLOT_REVIEWED, path)
    assert _before_slot_coordination(changed, path) == changed


_COOLING_BASE = '5765611dc99f61c23951a6d74deb0880f48e2899'
_COOLING_REVIEWED = '8a2a33a220f541061e49b7a9da04381c21835c81'
_COOLING_MODULE = OPTIMIZATION / 'cooling.py'
_COOLING_CUTOFF_REVIEWED = '7bd5c450af4d63ee08b3662390ca1cf6ac5946f6'


def _before_cooling_cutoff(actual: str, path: Path) -> str:
    if path == LOAD_ESTIMATOR and actual == _git_show(_COOLING_CUTOFF_REVIEWED, path):
        return _git_show(_COOLING_REVIEWED, path)
    return actual


def _before_cooling(actual: str, path: Path) -> str:
    """Peel only the reviewed estimator pairing and opt-in configuration."""
    actual = _before_cooling_cutoff(_before_slot_coordination(actual, path), path)
    if path in (COORDINATOR, LOAD_ESTIMATOR) and actual == _git_show(_COOLING_REVIEWED, path):
        return _git_show(_COOLING_BASE, path)
    return actual


@pytest.mark.parametrize('path, guard', [
    (COORDINATOR, 'self._entry.options.get(CONF_COOLING_MODE, "off")'),
    (LOAD_ESTIMATOR, 'cooling = self.cooling if not self.away_mode else None'),
    (LOAD_ESTIMATOR, 'min(component.get(ts, math.nan), value)'),
    (LOAD_ESTIMATOR, 'if last in outdoor and last in dew:'),
    (LOAD_ESTIMATOR, 'or self._history_snapshot is not snapshot'),
    (LOAD_ESTIMATOR, 'fresh = (previous[0], fresh[1], fresh[2])'),
    (_COOLING_MODULE, 'target - sum(elapsed)'),
    (_COOLING_MODULE, 'not all(math.isfinite(v) and v >= 0 for v in native)'),
])
def test_cooling_lineage_rejects_unreviewed_changes(path, guard):
    source = _read_existing_surface(path)
    if path == LOAD_ESTIMATOR:
        assert _before_archive(source, path) == _git_show(_COOLING_CUTOFF_REVIEWED, path)
    assert _before_cooling_cutoff(_before_slot_coordination(source, path), path) == _git_show(_COOLING_REVIEWED, path)
    assert guard in source
    if path != _COOLING_MODULE:
        assert _before_cooling(source, path) == _git_show(_COOLING_BASE, path)
    changed = source.replace(guard, 'True', 1)
    assert changed != _git_show(_COOLING_REVIEWED, path)
    assert _before_cooling(changed, path) == changed


def _is_reviewed_2096_source(actual: str, path: Path) -> bool:
    actual = _before_smart_start(actual, path)
    actual = _before_cooling(actual, path)
    reviewed = _MANUAL_FORECAST_REVIEWED if path in _MANUAL_FORECAST_PATHS else _UPSTREAM_2096_REVIEWED
    return path in _UPSTREAM_2096_PATHS and actual == _git_show(reviewed, path)


def _before_2096_ports(actual: str, path: Path) -> str:
    actual = _before_slot_coordination(actual, path)
    if path == LOAD_ESTIMATOR:
        return _before_cooling(actual, path)
    if path != _EV_MODE_DEMAND and _is_reviewed_2096_source(actual, path):
        return _git_show(_UPSTREAM_2096_PREVIOUS, path)
    return actual


@pytest.mark.parametrize('path, old, new', _UPSTREAM_2096_MUTATIONS)
def test_2096_ports_reject_unreviewed_source_or_guard_changes(path, old, new):
    actual = _read_existing_surface(path)
    assert _is_reviewed_2096_source(actual, path)
    changed = actual.replace(old, new, 1)
    assert changed != actual
    assert not _is_reviewed_2096_source(changed, path)
    assert _before_2096_ports(changed, path) == changed


_LIVE_SOLAR_AUTHORITY_BASE = '8522ff0d365062500e4837d9c9d7381b1aa0646e'
_LIVE_SOLAR_AUTHORITY_SOURCES = {
    COORDINATOR.parent.parent / 'automations/actions.py': 'd864239e8e815e39c5041df7c1a3a0bcf4ddfc60a8435adfb9e16a71861b40e7',
    COORDINATOR.parent.parent / 'automations/ev_charging_planner.py': '0b7a613f9ff43469a00ad32151d3e28cda7e72c342a8d700b79b756ac5c436ec',
}


_SHARED_SOLAR_RESERVATION_BASE = '90284ab9434567ea883d84180a52ae34812ee42d'
_SHARED_SOLAR_RESERVATION_REVIEWED = '7bb9effd26c58dc2dc0d7e512f5ced26b918d49f'
_SHARED_SOLAR_RESERVATION_ACTIONS = COORDINATOR.parent.parent / 'automations/actions.py'
_AMBER_ACTIVE_EXPORT_REVIEWED = 'c766b836bf893d8bfce754be7d406d18ad3bb4e6'
_NATIVE_AC_REVIEWED = 'ff0423b7f7fa2b7a90cd019d21133b1de49ee9f9'
_NATIVE_AC_PREDECESSORS = {
    COORDINATOR: _AMBER_ACTIVE_EXPORT_REVIEWED,
    BATTERY_OPTIMIZER: _SHARED_SOLAR_RESERVATION_BASE,
}


# Only the exact background forecast-preparation variants may rejoin the
# nir.4 lineage. Other coordinator/forecaster edits must pass their own gate.
_BACKGROUND_FORECAST_BASE = '03be65008a1150bfc38a882e917a12c4519397ae'
_SOLAR_SITE_MODEL = OPTIMIZATION / 'solar_site_model.py'
_BACKGROUND_FORECAST_DIGESTS = {
    COORDINATOR: 'b56a070aa41f03dd481c09dd1c5fe3331cee9e521c271c6f23740340e76afaee',
    LOAD_ESTIMATOR: '29ffa4624550112eba7ef53cbf735291447dc10d934debaa9ee1d6b220202709',
    _SOLAR_SITE_MODEL: 'edab2cd3aee6615379c1da08fcd54dc346e7e1457744501a2badd4cf297ad0bc',
}


_AMBER_TARIFF_SHADOW_BASE = '48e312ea137aeb4b1c52fdf69e1830e1b23e5b06'
_OVERNIGHT_WEATHER_BASE = 'c3a68f9a951fcfcdeff1fc505690888cf70f2921'
_OVERNIGHT_WEATHER_DIGESTS = {
    COORDINATOR: '972c337346afd124b8deb503e8f3bb2d74a736da61b23edeae683ae313e11eb1',
    LOAD_ESTIMATOR: '045c51243ddae28c1237c77a3a75d791ed428a5c2ad7b5ef7b702dad21d2a6d0',
}
_AMBER_TRADE_WITNESS_MODULE = OPTIMIZATION / 'amber_trade_witness.py'
_AMBER_TRADE_WITNESS_SHA256 = 'a61af297bfc86b14328afac7e3174e7d9df3ecef3531e8f3a2cbcb9b30b42185'
_AMBER_TARIFF_SHADOW_DIGESTS = {
    COORDINATOR: '84ff29d9f814dc9243b36aa81120cac888677169903ffa802483d7bc8bfdb5e2',
    BATTERY_OPTIMIZER: 'c90820fb7e36468b504355b389393192274ead4760f97270732422eb684a3a4a',
    _PLANNING_RUN_MODULE: 'fd3ed87b0424386bf48bdb9a4ca2d5e8b0d85a608c65a3ad0f538f91814019f1',
    COORDINATOR.parent.parent / 'inverters/sigenergy.py': 'd702f8c87c731055f7d773e76029b62252876ca416ff8bca6d81ae28028d06c0',
}


_EV_LATENCY_BASE = '4bfa411fa8512b5f573cf19b57d67b69a0a6e110'
_EV_LATENCY_DIGESTS = {
    COORDINATOR.parent.parent / 'decision_diagnostics.py': 'e0c870164d21f6e7f94592f9bf4e9d724fcebac160c1ce9fb25cbcecf6bc5046',
    BATTERY_OPTIMIZER: '78890809607f4f4e7c2719d6238f64626f23712ac6acc2f371db86281726f2e8',
    _PLANNING_RUN_MODULE: '74e2f50fae71b5b7eeab0ce42affe4be2d84e9949956f4bc4c627f57d6fdf2a5',
    _TRIP_ADVICE_HISTORY_RECORDER: '536e30f096b3d37cbb9b457cd871f01eb76e582ac7072e98bab345818550e845',
    COORDINATOR: '334e522780b6531f5214f6d006cc96ac3d19d6ffca80cf56f8bd175352f938e8',
}


@pytest.mark.parametrize(('path', 'guard'), [
    (COORDINATOR, 'planning_run.check_current()'),
    (BATTERY_OPTIMIZER, 'self.answers[index][0] == key'),
    (BATTERY_OPTIMIZER, 'not plan.initially_charging'),
    (_PLANNING_RUN_MODULE, 'await self.drain(discard=True)'),
    (_TRIP_ADVICE_HISTORY_RECORDER, 'bisect_right(soc_times, stamp + tolerance, lo)'),
    (COORDINATOR.parent.parent / 'decision_diagnostics.py', "type(event.get(key)) is int and event[key] >= 0"),
])
def test_ev_latency_rejects_guard_changes(path, guard):
    source = _read_existing_surface(path)
    assert _before_ev_latency(source, path) == _git_show(_EV_LATENCY_BASE, path)
    assert guard in source
    changed = source.replace(guard, 'bypassed_guard', 1)
    assert _before_ev_latency(changed, path) == changed


def _before_ev_latency(actual: str, path: Path) -> str:
    actual = _before_2096_ports(actual, path)
    if path in _EV_LATENCY_DIGESTS and hashlib.sha256(actual.encode()).hexdigest() == _EV_LATENCY_DIGESTS[path]:
        return _git_show(_EV_LATENCY_BASE, path)
    return actual


def _before_amber_tariff_shadow(actual: str, path: Path) -> str:
    """Peel only the detached Amber comparison and its scoped write boundary."""
    actual = _before_overnight_weather(actual, path)
    if hashlib.sha256(actual.encode('utf-8')).hexdigest() == _AMBER_TARIFF_SHADOW_DIGESTS.get(path):
        return _git_show(_AMBER_TARIFF_SHADOW_BASE, path)
    return actual


def _before_overnight_weather(actual: str, path: Path) -> str:
    actual = _before_ev_latency(actual, path)
    if hashlib.sha256(actual.encode('utf-8')).hexdigest() == _OVERNIGHT_WEATHER_DIGESTS.get(path):
        return _git_show(_OVERNIGHT_WEATHER_BASE, path)
    return actual


@pytest.mark.parametrize(('path', 'guard'), [
    (COORDINATOR, 'bridge[0] is not self._current_schedule'),
    (COORDINATOR, 'hardware + tail_kwh / deliverable_kwh'),
    (LOAD_ESTIMATOR, 'significant_changes_only=False'),
    (LOAD_ESTIMATOR, 'candidates.append((secondary, "hourly", 2))'),
])
def test_overnight_weather_lineage_rejects_unreviewed_variants(path, guard):
    actual = _read_existing_surface(path)
    assert _before_overnight_weather(actual, path) == _git_show(_OVERNIGHT_WEATHER_BASE, path)
    assert guard in actual
    mutated = actual.replace(guard, 'bypassed_guard', 1)
    assert _before_overnight_weather(mutated, path) == mutated


@pytest.mark.parametrize(('path', 'guard'), [
    (COORDINATOR, 'and not run.superseded.is_set())'),
    (COORDINATOR, 'and self._amber_trade_denied(action, "charge"),'),
    (COORDINATOR, 'not price_only_stop or live_export_price_allows() is False'),
    (BATTERY_OPTIMIZER, 'if not getattr(run, "interrupt_native_on_supersede", False):'),
    (_PLANNING_RUN_MODULE, 'interrupt_native_on_supersede: bool = False'),
    (COORDINATOR.parent.parent / 'inverters/sigenergy.py', 'if live_rate == rate and authorized():'),
])
def test_amber_tariff_shadow_lineage_rejects_control_guard_mutations(path, guard):
    actual = _read_existing_surface(path)
    assert _before_amber_tariff_shadow(actual, path) == _git_show(_AMBER_TARIFF_SHADOW_BASE, path)
    mutated = actual.replace(guard, 'bypassed_guard', 1)
    assert mutated != actual
    assert _before_amber_tariff_shadow(mutated, path) == mutated


def _before_background_forecast(actual: str, path: Path) -> str:
    actual = _before_amber_tariff_shadow(actual, path)
    if hashlib.sha256(actual.encode('utf-8')).hexdigest() == _BACKGROUND_FORECAST_DIGESTS.get(path):
        return _git_show(_BACKGROUND_FORECAST_BASE, path)
    return actual


@pytest.mark.parametrize(('path', 'guard', 'mutation'), [
    (COORDINATOR, 'await self.hass.async_add_executor_job(load_site_model)', 'load_site_model()'),
    (LOAD_ESTIMATOR, 'age < HISTORY_SNAPSHOT_MAX_AGE', 'True'),
    (_SOLAR_SITE_MODEL, 'model is None or not enabled', 'not enabled'),
])
def test_background_forecast_lineage_rejects_unreviewed_variants(path, guard, mutation):
    actual = _read_existing_surface(path)
    assert _before_background_forecast(actual, path) == _git_show(_BACKGROUND_FORECAST_BASE, path)
    mutated = actual.replace(guard, mutation, 1)
    assert mutated != actual
    assert _before_background_forecast(mutated, path) == mutated


@pytest.mark.parametrize(('path', 'guard'), [
    (COORDINATOR, 'values.get("optimization_native_ac_output_single_hybrid_attested") is not True'),
    (COORDINATOR, 'canonical_shared_loadpoint_id(entry, vehicle) != "sigenergy_charger"'),
    (BATTERY_OPTIMIZER, 'native_ac_output_limit_kw is not None'),
])
def test_native_ac_topology_and_ceiling_lineage_rejects_guard_mutations(path, guard):
    actual = _read_existing_surface(path)
    assert _before_native_ac_limit(actual, path) == _git_show(_NATIVE_AC_PREDECESSORS[path], path)
    # The topology checks now live in native_ac_output.py, pinned and mutated
    # above. Also retain the original mutations on their coordinator ancestor.
    actual = _before_slot_coordination(actual, path)
    mutated = actual.replace(guard, 'False', 1)
    assert mutated != actual
    assert _before_native_ac_limit(mutated, path) == mutated


def _before_native_ac_limit(actual: str, path: Path) -> str:
    actual = _before_background_forecast(actual, path)
    if path in _NATIVE_AC_PREDECESSORS and actual == _git_show(_NATIVE_AC_REVIEWED, path):
        return _git_show(_NATIVE_AC_PREDECESSORS[path], path)
    return actual


@pytest.mark.parametrize('guard', [
    'latest_amber_export != amber_export_input',
    'or self._get_current_action() is not action',
    'not self._amber_cached_export_rate_current(current_action)',
])
def test_amber_active_export_lineage_rejects_guard_mutations(guard):
    actual = _before_amber_tariff_shadow(_read_existing_surface(COORDINATOR), COORDINATOR)
    assert _before_live_solar_authority(actual, COORDINATOR) == _git_show(_SHARED_SOLAR_RESERVATION_BASE, COORDINATOR)
    mutated = actual.replace(guard, 'False', 1)
    assert mutated != actual
    assert _before_live_solar_authority(mutated, COORDINATOR) == mutated


@pytest.mark.parametrize(('old', 'new'), [
    ('or request.get("solar_session") != session', 'or False'),
    ('and awaiting_solar_plan()\n        )\n        if healthy_pending_plan',
     'and True\n        )\n        if healthy_pending_plan'),
    ('and grid_power_kw <= grid_import_tolerance_kw\n            and battery_discharge_kw <= _ACTIVE_EV_POWER_EPSILON_KW',
     'and grid_power_kw <= grid_import_tolerance_kw\n            and True'),
])
def test_shared_solar_reservation_lineage_rejects_guard_mutations(old, new):
    path = _SHARED_SOLAR_RESERVATION_ACTIONS
    actual = _read_existing_surface(path)
    predecessor = _git_show(_LIVE_SOLAR_AUTHORITY_BASE, path)
    assert _before_live_solar_authority(actual, path) == predecessor
    mutated = actual.replace(old, new, 1)
    assert mutated != actual
    assert _before_live_solar_authority(mutated, path) == mutated


_EVAC_SOLAR_RESTART_BASE = 'c1c8fbbdd00a8dd73cbaf3e9b4c87262a115eb62'
_EVAC_SOLAR_RESTART_ACTIONS_SHA256 = 'e9a0ee33267715d0db883a75030737a64b0b47c25add8e402248381526e09c3b'


def _before_evac_solar_restart(actual: str, path: Path) -> str:
    actual = _before_2096_ports(actual, path)
    if (path == _SHARED_SOLAR_RESERVATION_ACTIONS
            and hashlib.sha256(actual.encode('utf-8')).hexdigest() == _EVAC_SOLAR_RESTART_ACTIONS_SHA256):
        return _git_show(_EVAC_SOLAR_RESTART_BASE, path)
    return actual


@pytest.mark.parametrize('guard', [
    'limit != expected_amps',
    'abs(raw_kw - draw) > .25',
    'and not is_shared_stop_fenced(hass, config_entry, physical)',
    'if getattr(coordinator, \'_enabled\', False) and not solar_request_considered():',
])
def test_evac_solar_restart_lineage_rejects_guard_mutations(guard):
    path = _SHARED_SOLAR_RESERVATION_ACTIONS
    source = _read_existing_surface(path)
    assert _before_evac_solar_restart(source, path) == _git_show(_EVAC_SOLAR_RESTART_BASE, path)
    mutated = source.replace(guard, 'bypassed_guard', 1)
    assert mutated != source
    assert _before_evac_solar_restart(mutated, path) == mutated


def _before_live_solar_authority(actual: str, path: Path) -> str:
    actual = _before_native_ac_limit(_before_evac_solar_restart(actual, path), path)
    if path == COORDINATOR and actual == _git_show(_AMBER_ACTIVE_EXPORT_REVIEWED, path):
        actual = _git_show(_SHARED_SOLAR_RESERVATION_BASE, path)
    if path == _SHARED_SOLAR_RESERVATION_ACTIONS and actual == _git_show(_SHARED_SOLAR_RESERVATION_REVIEWED, path):
        actual = _git_show(_SHARED_SOLAR_RESERVATION_BASE, path)
    if hashlib.sha256(actual.encode()).hexdigest() == _LIVE_SOLAR_AUTHORITY_SOURCES.get(path):
        return _git_show(_LIVE_SOLAR_AUTHORITY_BASE, path)
    return actual


@pytest.mark.parametrize('path, old, new', [
    (COORDINATOR.parent.parent / 'automations/actions.py', "request.get('solar_session') == token", 'True'),
    (COORDINATOR.parent.parent / 'automations/actions.py',
     'above_plan_available and paired_balance', 'above_plan_available'),
    (COORDINATOR.parent.parent / 'automations/ev_charging_planner.py',
     "existing_solar and candidate.get('measured_running_solar') is True", 'existing_solar'),
])
def test_live_solar_authority_accepts_only_the_reviewed_source(path, old, new):
    actual = _read_existing_surface(path)
    assert _before_live_solar_authority(actual, path) == _git_show(_LIVE_SOLAR_AUTHORITY_BASE, path)
    mutated = actual.replace(old, new, 1)
    assert mutated != actual
    assert _before_live_solar_authority(mutated, path) == mutated


_DIAGNOSTIC_ACK_PATH = COORDINATOR.parent.parent / 'decision_diagnostics.py'
_DIAGNOSTIC_ACK_BASE = 'ad228eb8c3ae078ebeac81c6a24d0f05299c1af0'
_DIAGNOSTIC_ACK_REVIEWED = '64edc18b82a72e4fff30a12f68e47e4206aaa68f02e86bf6cdaad29671e05a5a'


def _before_diagnostic_ack(actual: str, path: Path) -> str:
    actual = _before_regular_cycle_ev_ports(actual, path)
    actual = _before_ev_latency(actual, path)
    if path == _DIAGNOSTIC_ACK_PATH and hashlib.sha256(actual.encode()).hexdigest() == _DIAGNOSTIC_ACK_REVIEWED:
        return _git_show(_DIAGNOSTIC_ACK_BASE, path)
    return actual


def test_diagnostic_ack_accepts_only_the_reviewed_writer():
    actual = (ROOT / _DIAGNOSTIC_ACK_PATH).read_text(encoding='utf-8')
    assert _before_diagnostic_ack(actual, _DIAGNOSTIC_ACK_PATH) == _git_show(_DIAGNOSTIC_ACK_BASE, _DIAGNOSTIC_ACK_PATH)
    for old, new in (('acknowledge=True', 'acknowledge=False'), ('self.unconfirmed += 1', 'self.dropped += 1')):
        mutated = actual.replace(old, new, 1)
        assert mutated != actual
        assert _before_diagnostic_ack(mutated, _DIAGNOSTIC_ACK_PATH) == mutated


_SOLAR_DISCOVERY_INDEPENDENCE_BASE = '0c67599495af1212631aee173ba88b8157446b54'
_SOLAR_DISCOVERY_INDEPENDENCE_SOURCES = {
    COORDINATOR.parent.parent / 'automations/actions.py': 'a7014f0459255f15a5e0fcc79bae111f4366b5d4e3378fc100a69f8c9411ab4c',
    COORDINATOR.parent.parent / 'solar_ev_headroom.py': 'bf8d58886506088cbf67d0b5902be7dab07f1ebf1fda2d0767eca3e7577b29ea',
    COORDINATOR.parent.parent / 'decision_diagnostics.py': '13e8867c91902205ba9698084f12361280d7bbffd4fc400a82b17587c7e743c4',
}


def _before_solar_discovery_independence(actual: str, path: Path) -> str:
    actual = _before_diagnostic_ack(actual, path)
    actual = _before_live_solar_authority(actual, path)
    if hashlib.sha256(actual.encode()).hexdigest() == _SOLAR_DISCOVERY_INDEPENDENCE_SOURCES.get(path):
        return _git_show(_SOLAR_DISCOVERY_INDEPENDENCE_BASE, path)
    return actual


@pytest.mark.parametrize('path, old, new', [
    (COORDINATOR.parent.parent / 'automations/actions.py', 'or solar_plan_forbids_charge()', 'or False'),
    (COORDINATOR.parent.parent / 'solar_ev_headroom.py', 'self._extend_trial_for(lease, 90 if standalone else 60)',
     'self._extend_trial_for(lease, 900 if standalone else 60)'),
    (COORDINATOR.parent.parent / 'decision_diagnostics.py', "'forecast_recheck'", "'unsafe_retry'"),
])
def test_solar_discovery_independence_allows_only_reviewed_source(path, old, new):
    actual = _read_existing_surface(path)
    assert _before_solar_discovery_independence(actual, path) == _git_show(_SOLAR_DISCOVERY_INDEPENDENCE_BASE, path)
    changed = actual.replace(old, new, 1)
    assert actual != changed
    assert _before_solar_discovery_independence(changed, path) == changed


def _before_2061_ports(actual: str, path: Path) -> str:
    actual = _before_solar_discovery_independence(actual, path)
    if path in _UPSTREAM_2061_PATHS and actual == _git_show(_UPSTREAM_2061_REVIEWED, path):
        return _git_show(_UPSTREAM_2061_PREVIOUS, path)
    return actual


@pytest.mark.parametrize('path, old, new', _UPSTREAM_2061_MUTATIONS)
def test_2061_ports_reject_unreviewed_source_or_guard_changes(path, old, new):
    actual = _read_existing_surface(path)
    assert _before_2061_ports(actual, path) == _git_show(_UPSTREAM_2061_PREVIOUS, path)
    mutated = actual.replace(old, new, 1)
    assert mutated != actual
    assert _before_2061_ports(mutated, path) == mutated
    assert _before_2061_ports(actual + '\n# extra edit\n', path) != _git_show(_UPSTREAM_2061_PREVIOUS, path)


def _before_solar_retry_and_deadline(actual: str, path: Path) -> str:
    """Peel only these exact sources before checking the earlier invariants."""
    actual = _before_2061_ports(actual, path)
    if hashlib.sha256(actual.encode()).hexdigest() == _SOLAR_RETRY_AND_DEADLINE_SOURCES.get(path):
        return _git_show(_SOLAR_RETRY_AND_DEADLINE_BASE, path)
    return actual


@pytest.mark.parametrize('path', _SOLAR_RETRY_AND_DEADLINE_SOURCES)
def test_solar_retry_and_deadline_accepts_only_the_reviewed_sources(path):
    actual = _read_existing_surface(path)
    assert _before_solar_retry_and_deadline(actual, path) == _git_show(_SOLAR_RETRY_AND_DEADLINE_BASE, path)
    edited = actual + '\n# additional runtime edit\n'
    assert _before_solar_retry_and_deadline(edited, path) == edited


def _before_native_evac_smart_floor(actual: str, path: Path) -> str:
    """Allow only the reviewed draft and solver use of the native actuator floor."""
    actual = _before_solar_retry_and_deadline(actual, path)
    if hashlib.sha256(actual.encode()).hexdigest() == _NATIVE_EVAC_SMART_FLOOR_SOURCES.get(path):
        return _git_show(_NATIVE_EVAC_SMART_FLOOR_BASE, path)
    return actual


def test_native_evac_smart_floor_rejects_unreviewed_planning_changes():
    for path, boundary in zip(_NATIVE_EVAC_SMART_FLOOR_SOURCES, (
        'planning_min_amps * charging_power_step_kw',
        'return _effective_min_charge_amps',
    ), strict=True):
        actual = _read_existing_surface(path)
        assert _before_native_evac_smart_floor(actual, path) == _git_show(_NATIVE_EVAC_SMART_FLOOR_BASE, path)
        mutation = actual.replace(boundary, 'configured_min', 1)
        assert mutation != actual
        assert _before_native_evac_smart_floor(mutation, path) == mutation


_SIGENERGY_FORCE_BOUNDARY_BASE = '56469190ab0dcb8d0537647d97201bb51fd57da7'
_SIGENERGY_FORCE_BOUNDARY_SHA256 = '0d53434974cba8236e11a0f08ca715f79058f1b40f62d5a8f2d796739aee243b'
_SMART_SOLAR_PRIORITY_BASE = 'bc11b8eaef329d7f7ae8915a6da7810c5a6c7ae5'
_SMART_SOLAR_PRIORITY_SHA256 = 'c9e86ae83ea811f4c302215cb62845d94004a5a85681620eac91be5e826f10d3'
_DECISION_CHECK_LOGGING_BASE = '6a4efd6eb34083a089782ea49dea6571ce8b6466'
_DECISION_CHECK_LOGGING_SOURCES = {
    COORDINATOR: 'd48669a2797ca163fc56f816991b8410229585f2507961f92b0f54b1b10b8052',
    COORDINATOR.parent.parent / 'automations/actions.py': '534c890ad94552fadbb931589e1bb765ebff064d25042d95a49f84363c116ec5',
}


def _before_decision_check_logging(actual: str, path: Path) -> str:
    """Peel the reviewed diagnostics and SoC refresh fix, never additional edits."""
    actual = _before_solar_retry_and_deadline(actual, path)
    if (path == COORDINATOR.parent.parent / 'automations/actions.py'
            and hashlib.sha256(actual.encode()).hexdigest() == _SMART_SOLAR_PRIORITY_SHA256):
        actual = _git_show(_SMART_SOLAR_PRIORITY_BASE, path)
    if hashlib.sha256(actual.encode()).hexdigest() == _DECISION_CHECK_LOGGING_SOURCES.get(path):
        return _git_show(_DECISION_CHECK_LOGGING_BASE, path)
    return actual


def test_smart_solar_priority_does_not_admit_a_probe_above_paid_authority():
    path = COORDINATOR.parent.parent / 'automations/actions.py'
    source = _read_existing_surface(path)
    assert _before_decision_check_logging(source, path) == _git_show(_DECISION_CHECK_LOGGING_BASE, path)
    mutated = source.replace('share[0] <= 1e-6 and share[1] > 0', 'share[1] > 0', 1)
    assert mutated != source
    assert _before_decision_check_logging(mutated, path) == mutated


def _before_sigenergy_force_boundary(actual: str, path: Path) -> str:
    """Peel only the reviewed one-slot hold and late Sigenergy dispatch change."""
    actual = _before_decision_check_logging(actual, path)
    if path == COORDINATOR and hashlib.sha256(actual.encode()).hexdigest() == _SIGENERGY_FORCE_BOUNDARY_SHA256:
        return _git_show(_SIGENERGY_FORCE_BOUNDARY_BASE, path)
    return actual


@pytest.mark.parametrize("guard", [
    'state.get("sigenergy_gap_start", start) != start',
    'end - now < SIGENERGY_MIN_LATE_FORCE_WINDOW',
    'dispatch_allowed is not None and not dispatch_allowed()',
])
def test_sigenergy_force_boundary_lineage_rejects_guard_mutations(guard):
    source = _read_existing_surface(COORDINATOR)
    assert _before_sigenergy_force_boundary(source, COORDINATOR) == _git_show(
        _SIGENERGY_FORCE_BOUNDARY_BASE, COORDINATOR,
    )
    mutated = source.replace(guard, 'False', 1)
    assert mutated != source
    assert _before_sigenergy_force_boundary(mutated, COORDINATOR) == mutated


def _before_native_smart_departure(actual: str, path: Path) -> str:
    actual = _before_smart_start(actual, path)
    actual = _before_sigenergy_force_boundary(actual, path)
    actual = _before_native_evac_smart_floor(actual, path)
    if (path == COORDINATOR.parent.parent / 'automations/actions.py'
            and hashlib.sha256(actual.encode('utf-8')).hexdigest()
            == '11d702950f40ace5bfcdfc01975a637657d209525444c49afc2c28f739e187c0'):
        actual = _git_show('ed63505b88c5b758bd0d8099a7bf999c2089a5d6', path)
    # Peel only the exact Smart input-clock and discard diagnostics change.
    if path in _SMART_INPUT_CLOCK_SOURCES and hashlib.sha256(actual.encode('utf-8')).hexdigest() == _SMART_INPUT_CLOCK_SOURCES[path]:
        actual = _git_show('90b04ad99ca81687057017397cef2f10e51077a1', path)
    # Peel only the reviewed joint-EV renderer; never normalize additional edits.
    if path == BATTERY_OPTIMIZER and actual == _git_show("140a36568679dca7f23f85e04657b084f7862d27", path):
        actual = _git_show("ba2cb755779c6b7e7dfb8a9a53efea87578c7fb5", path)
    if path in _NATIVE_SMART_DEPARTURE_PATHS and actual == _git_show(_NATIVE_SMART_DEPARTURE_REVIEWED, path):
        return _git_show(_NATIVE_SMART_DEPARTURE_PREVIOUS, path)
    return actual


def test_publication_diagnostics_do_not_admit_a_bypassed_slot_guard():
    source = _read_existing_surface(COORDINATOR)
    assert _before_native_smart_departure(source, COORDINATOR) == _git_show(
        _NATIVE_SMART_DEPARTURE_PREVIOUS, COORDINATOR,
    )
    mutated = source.replace('elif not opportunity_is_in_first_slot(', 'elif False and not opportunity_is_in_first_slot(', 1)
    assert mutated != source
    assert _before_native_smart_departure(mutated, COORDINATOR) == mutated


def test_mixed_evac_trial_lineage_does_not_admit_a_bypassed_floor():
    path = COORDINATOR.parent.parent / 'automations/actions.py'
    source = _read_existing_surface(path)
    assert _before_native_smart_departure(source, path) == _git_show(_NATIVE_SMART_DEPARTURE_PREVIOUS, path)
    mutated = source.replace('floor < battery_soc <= 100', 'battery_soc <= 100', 1)
    assert mutated != source
    assert _before_native_smart_departure(mutated, path) == mutated


@pytest.mark.parametrize("path, needle", _NATIVE_SMART_DEPARTURE_MUTATIONS)
def test_native_smart_departure_admits_only_reviewed_sources(path, needle):
    actual = _read_existing_surface(path)
    assert _before_native_smart_departure(actual, path) == _git_show(_NATIVE_SMART_DEPARTURE_PREVIOUS, path)
    assert needle in actual
    mutation = actual.replace(needle, "True", 1)
    assert _before_native_smart_departure(mutation, path) == mutation


def _before_owned_export_and_solar_handover(actual: str, path: Path) -> str:
    actual = _before_amber_tariff_shadow(actual, path)
    # Peel only reviewed runtime sources and run the earlier invariants on
    # the accepted predecessor, not on an unreviewed fingerprint.
    actual = _before_native_smart_departure(actual, path)
    if path in _OWNED_EXPORT_AND_SOLAR_MUTATIONS and actual == _git_show(_OWNED_EXPORT_AND_SOLAR_REVIEWED, path):
        return _git_show(_OWNED_EXPORT_AND_SOLAR_PREVIOUS, path)
    return actual


@pytest.mark.parametrize("path, needle", _OWNED_EXPORT_AND_SOLAR_MUTATIONS.items())
def test_owned_export_and_solar_handover_does_not_admit_guard_mutations(path, needle):
    actual = _read_existing_surface(path)
    assert _before_owned_export_and_solar_handover(actual, path) == _git_show(_OWNED_EXPORT_AND_SOLAR_PREVIOUS, path)
    assert needle in actual
    mutation = actual.replace(needle, "True", 1)
    assert _before_owned_export_and_solar_handover(mutation, path) == mutation


def _before_shared_smart_solar_continuity(actual: str, path: Path) -> str:
    actual = _before_owned_export_and_solar_handover(actual, path)
    if path in _SHARED_SMART_SOLAR_PATHS and actual == _git_show(_SHARED_SMART_SOLAR_REVIEWED, path):
        return _git_show(_SHARED_SMART_SOLAR_BASE, path)
    return actual


@pytest.mark.parametrize(("path", "old", "new"), [
    (COORDINATOR, 'running["session_id"] == lease.get("session_id")', "True"),
    (BATTERY_OPTIMIZER, 'hold_bounds[ev_grid_source_var(lane, 1)] = (0.0, 0.0)', 'pass'),
    (BATTERY_OPTIMIZER, 'earlier + delivery > smart_targets[vehicle] + 1e-7', 'False'),
    (OPTIMIZATION / "ev_load_plan.py", 'smart_solar_continuity=plan.smart_solar_continuity is True,',
     'smart_solar_continuity=True,'),
])
def test_shared_smart_solar_continuity_admits_only_the_reviewed_sources(path, old, new):
    actual = _read_existing_surface(path)
    assert _before_shared_smart_solar_continuity(actual, path) == _git_show(_SHARED_SMART_SOLAR_BASE, path)
    edited = actual.replace(old, new, 1)
    assert edited != actual
    assert _before_shared_smart_solar_continuity(edited, path) == edited


def _before_december_upstream(actual: str, path: Path) -> str:
    actual = _before_shared_smart_solar_continuity(actual, path)
    reviewed = _DECEMBER_UPSTREAM_SOURCES.get(path)
    if reviewed is not None and actual == _git_show(reviewed, path):
        return _git_show(_DECEMBER_UPSTREAM_BASE, path)
    return actual


@pytest.mark.parametrize(("path", "old", "new"), [
    (BATTERY_OPTIMIZER, "and not p_ev_limit_grid_import[vehicle][period_index]", "and True"),
    (BATTERY_OPTIMIZER, "future_battery_value[t] > import_prices[t] + 0.001", "True"),
    (COORDINATOR, "allowed and not protected", "allowed"),
    (COORDINATOR, "and cents is not None and callable(demand_blocked) and not demand_blocked(comparison)", "and True"),
    (COORDINATOR, 'and state.get("inverter_curtailment_physical_converged") is True', "and True"),
    (COORDINATOR, "if self._user_blocks_battery_export():", "if False:"),
    (COORDINATOR, "return (optimizer_dispatch_is_current(self)", "return (True"),
])
def test_december_upstream_lineage_rejects_changed_control_guards(path, old, new):
    actual = _read_existing_surface(path)
    assert _before_december_upstream(actual, path) == _git_show(_DECEMBER_UPSTREAM_BASE, path)
    edited = actual.replace(old, new, 1)
    assert edited != actual
    assert _before_december_upstream(edited, path) == edited


def _before_amber_tariff_corrections(actual: str) -> str:
    """Peel the reviewed Amber generation-key change, not the solve or writer."""
    actual = _before_december_upstream(actual, COORDINATOR)
    previous = _git_show('4a9690e9d8ac126c1b61ce2b81a747c8e3e0a935', COORDINATOR)
    delta = '\n'.join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
        fromfile='before_amber_tariff_corrections', tofile='amber_tariff_corrections', lineterm=''))
    expected = '5a76cb63a5bf578161506a153677d7b7aec9625139945d3627c0a9cc67cb591b'
    return previous if hashlib.sha256(delta.encode()).hexdigest() == expected else actual


def test_amber_tariff_correction_allowlist_rejects_tariff_or_dispatch_mutations():
    actual = _read_existing_surface(COORDINATOR)
    assert _before_amber_tariff_corrections(actual) != actual
    for needle in ("rates.add(f'{identity}:{channel}:{price or 0.0!r}:",
                   'row.get("estimate") is False',
                   'identity = parsed.timestamp() if parsed else end',
                   'await self._run_optimization(force=True, execution_trigger="price_update")'):
        assert needle in actual
        edited = actual.replace(needle, 'pass', 1)
        assert _before_amber_tariff_corrections(edited) == edited


def _before_ev_control_incident(actual: str) -> str:
    """Peel only the reviewed shared-EV coordinator changes, not site policy."""
    actual = _before_amber_tariff_corrections(actual)
    previous = _git_show(_EV_CONTROL_INCIDENT_BASE, COORDINATOR)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_control_incident",
        tofile="ev_control_incident", lineterm="",
    ))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _EV_CONTROL_INCIDENT_DELTA else actual


def test_ev_control_incident_coordinator_rejects_expiry_or_proof_mutations():
    actual = _read_existing_surface(COORDINATOR)
    assert _before_ev_control_incident(actual) == _git_show(_EV_CONTROL_INCIDENT_BASE, COORDINATOR)
    for before, after in (
        ("if dt_util.now().timestamp() >= end.timestamp():", "if False:"),
        ("(stats.get(\"ev_charge_now_joint\") or {}).get(\"adoptable\") is True", "True"),
        ("price_request and float(request.get(\"price_cents\", math.inf)) <= 0", "price_request"),
    ):
        edited = actual.replace(before, after, 1)
        assert edited != actual
        assert _before_ev_control_incident(edited) == edited


def _before_narrow_admission(actual: str, path: Path) -> str:
    actual = _before_amber_tariff_shadow(actual, path)
    if path == COORDINATOR:
        actual = _before_ev_control_incident(actual)
        # Peel only the reviewed one-line publication fix on the exact nir.2 source.
        previous = _git_show('bf342c18b8a0e16c98ca4a9a29c740154b280040', path)
        if actual == previous.replace('        now = time.monotonic()', '        now = monotonic()', 1):
            actual = previous
    if path not in _NARROW_ADMISSION_DELTAS:
        return actual
    previous = _git_show(_NARROW_ADMISSION_BASE, path)
    delta = '\n'.join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile='pinned_stock', tofile='narrow_admission', lineterm=''))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _NARROW_ADMISSION_DELTAS[path] else actual


def test_narrow_admission_continuity_rejects_loosening_admission_or_export_guard():
    for path, needle in ((COORDINATOR, 'and SolarComparison.worth_precomputing('),
                         (COORDINATOR, 'earnings < exit_threshold_cents'),
                         (_PLANNING_RUN_MODULE, 'and all(plan.optional_only for plan in plans)'),
                         (_PLANNING_RUN_MODULE, 's.get("role") == "primary"')):
        actual = _read_existing_surface(path)
        assert _before_narrow_admission(actual, path) == _git_show(_NARROW_ADMISSION_BASE, path)
        assert needle in actual
        changed = actual.replace(needle, 'True', 1)
        assert _before_independent_opportunity(changed, path) == changed


def _before_sigenergy_export_handoffs(actual: str, path: Path) -> str:
    if path != COORDINATOR:
        return actual
    actual = _before_grid_charge_cap_units(_before_mains_charge_limit(actual))
    previous = _git_show(_SIGENERGY_EXPORT_HANDOFF_BASE, path)
    delta = '\n'.join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile='nir17', tofile='sigenergy_export_handoffs', lineterm=''))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _SIGENERGY_EXPORT_HANDOFF_DELTA else actual


def _before_independent_opportunity(actual: str, path: Path) -> str:
    if path == _PLANNING_RUN_MODULE:
        return _before_narrow_admission(actual, path)
    if path not in _INDEPENDENT_OPPORTUNITY_DELTAS:
        return actual
    previous = _git_show('b4db825b74b6487296ddd9243e01f3399b38be5b', path)
    reviewed = _before_sigenergy_export_handoffs(_before_shared_smart_solar_continuity(actual, path), path)
    delta = '\n'.join(difflib.unified_diff(previous.splitlines(), reviewed.splitlines(),
                                          fromfile='nir16', tofile='independent_ev_opportunity', lineterm=''))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _INDEPENDENT_OPPORTUNITY_DELTAS[path] else actual


def test_sigenergy_export_handoff_allowlist_rejects_bypassing_release_price():
    actual = _read_existing_surface(COORDINATOR)
    assert _before_sigenergy_export_handoffs(actual, COORDINATOR) == _git_show(_SIGENERGY_EXPORT_HANDOFF_BASE, COORDINATOR)
    changed = actual.replace('earnings < exit_threshold_cents', 'False', 1)
    assert changed != actual
    assert _before_sigenergy_export_handoffs(changed, COORDINATOR) == changed
    assert _before_independent_opportunity(changed, COORDINATOR) == changed


def test_opportunity_admission_allowlist_rejects_unreviewed_edits():
    for path in _INDEPENDENT_OPPORTUNITY_DELTAS:
        actual = _read_existing_surface(path)
        assert _before_independent_opportunity(actual, path) != actual
        edited = actual + '\n# unrelated edit\n'
        assert _before_independent_opportunity(edited, path) == edited


def _before_smart_start_and_handover(actual: str, path: Path) -> str:
    actual = _before_independent_opportunity(actual, path)
    # Peel only the reviewed Smart start floor removal and selector fencing.
    if path != COORDINATOR:
        return actual
    previous = _git_show(_SMART_START_AND_HANDOVER_BASE, path)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="nir15",
        tofile="smart_schedule_start_and_handover", lineterm="",
    ))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _SMART_START_AND_HANDOVER_DELTA else actual


def _before_solar_disposal_tie(actual: str, path: Path) -> str:
    # Upstream aa6fbc11: prefer export at zero and curtailment below zero
    # only when these two disposal costs tie. Do not admit other LP changes.
    if path != BATTERY_OPTIMIZER:
        return actual
    actual = _before_december_upstream(actual, path)
    previous = _git_show("712e7a5c283babc93e207fd71cc51a9d4c6a08b9", path)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_solar_disposal_tie",
        tofile="solar_disposal_tie", lineterm="",
    ))
    expected = "1292f3daef38724e1178251b5884a7327a6ba7ea011d42f03f7f7aec53eee94a"
    return previous if hashlib.sha256(delta.encode()).hexdigest() == expected else actual


def test_solar_disposal_tie_continuity_rejects_tariff_and_cap_mutations():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _before_solar_disposal_tie(actual, BATTERY_OPTIMIZER) != actual
    for before, after in (
        ("if p_export[t] <= 0 and c[grid_export_var(t)] == c[curtail_var(t)]:", "if True:"),
        ("A_ub[len(b_ub), grid_export_var(t)] = 1.0", "A_ub[len(b_ub), grid_export_var(t)] = 0.0"),
    ):
        edited = actual.replace(before, after, 1)
        assert edited != actual
        assert _before_solar_disposal_tie(edited, BATTERY_OPTIMIZER) == edited


def _before_early_held_retry(actual: str, path: Path) -> str:
    actual = _before_solar_disposal_tie(actual, path)
    actual = _before_smart_start_and_handover(actual, path)
    if path not in _EARLY_HELD_RETRY_DELTAS:
        return actual
    previous = _git_show(_EARLY_HELD_RETRY_BASE, path)
    delta = "\n".join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile="nir14", tofile="early_held_retry", lineterm=""))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _EARLY_HELD_RETRY_DELTAS[path] else actual


def test_early_held_retry_continuity_keeps_serial_proofs_and_drain():
    for path, marker in ((BATTERY_OPTIMIZER, 'work.check_held_pass(trace["solves"], first_solve)'),
                         (COORDINATOR, "await parallel_solar.solve_held("),
                         (_PLANNING_RUN_MODULE, "await self.drain(discard=True)")):
        actual = _read_existing_surface(path)
        assert _before_early_held_retry(actual, path) == _git_show(_EARLY_HELD_RETRY_BASE, path)
        assert marker in actual
        edited = actual.replace(marker, "pass", 1)
        assert _before_early_held_retry(edited, path) == edited


_EV_NATIVE_REUSE_BASE = "c3c585d819a922c63e87db800d6ffe49f7901d87"
_EV_NATIVE_REUSE_DELTAS = {
    BATTERY_OPTIMIZER: "4dbe31a23c7942c736e4347f29375440b556582227628b1bd82892428380e6c8",
    COORDINATOR: "f27b62174a9d07b7515d7f08505b164a13c27e31517b396640f58fcf4b70ecdf",
    _PLANNING_RUN_MODULE: "5831e0ea8df91366190aaa9bbf662866419d5c34e568a3b149cec431ab663047",
}


def _before_ev_native_reuse(actual: str, path: Path) -> str:
    actual = _before_solar_retry_and_deadline(actual, path)
    actual = _before_early_held_retry(actual, path)
    if path not in _EV_NATIVE_REUSE_DELTAS:
        return actual
    previous = _git_show(_EV_NATIVE_REUSE_BASE, path)
    delta = "\n".join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile="nir13", tofile="ev_native_reuse", lineterm=""))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _EV_NATIVE_REUSE_DELTAS[path] else actual


def test_ev_native_proof_reuse_continuity_requires_exact_input_and_optimal_status():
    for path, marker in ((BATTERY_OPTIMIZER, "proof_key is not None and optimal"),
                         (_PLANNING_RUN_MODULE, 's.get("role") != "ev_solar_economic_tiebreak"'),
                         (COORDINATOR, "monotonic() - request_started")):
        actual = _read_existing_surface(path)
        assert _before_ev_native_reuse(actual, path) == _git_show(_EV_NATIVE_REUSE_BASE, path)
        assert marker in actual
        edited = actual.replace(marker, "True", 1)
        assert _before_ev_native_reuse(edited, path) == edited


def _before_parallel_solar(actual: str, path: Path) -> str:
    actual = _before_ev_native_reuse(actual, path)
    if path not in _PARALLEL_SOLAR_DELTAS:
        return actual
    previous = _git_show(_PARALLEL_SOLAR_BASE, path)
    delta = "\n".join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile="nir12", tofile="parallel_solar", lineterm=""))
    return previous if hashlib.sha256(delta.encode()).hexdigest() == _PARALLEL_SOLAR_DELTAS[path] else actual


def test_parallel_solar_continuity_rejects_unguarded_reuse():
    for path, old, changed in (
        (COORDINATOR, "and rollover_prepared is None and cost_neutral_plan is None", "and True"),
        (_PLANNING_RUN_MODULE, "if not self.matches(optimizer, arguments):", "if False:"),
    ):
        actual = _read_existing_surface(path)
        assert _before_parallel_solar(actual, path) == _git_show(_PARALLEL_SOLAR_BASE, path)
        assert old in actual
        edited = actual.replace(old, changed, 1)
        assert _before_parallel_solar(edited, path) == edited


def _economic_mode_revision_diff_is_allowlisted(actual: str, path: Path) -> bool:
    actual = _before_parallel_solar(actual, path)
    previous = _git_show(_ECONOMIC_MODE_REVISION_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_economic_mode_revision",
        tofile="economic_mode_revision", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _ECONOMIC_MODE_REVISION_DELTAS[path]


_OPTIONAL_REPLAN_RECOVERY_BASE = "55c9542a850596f38dd12ee9162f11881ed274a3"
_OPTIONAL_REPLAN_RECOVERY_DELTAS = {
    BATTERY_OPTIMIZER: "92552de30c04d33d9380a1c0a0234d0981492c08cd7cf7ece8368a75a1ad455d",
    COORDINATOR: "6b8e6f457952118272f2ce84d1333d18d7a55225bd676ae4253d513d612ad6b3",
}


def _optional_replan_recovery_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_OPTIONAL_REPLAN_RECOVERY_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_optional_replan_recovery",
        tofile="optional_replan_recovery", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _OPTIONAL_REPLAN_RECOVERY_DELTAS[path]


def _deadline_without_no_idle_diff_is_allowlisted(actual: str) -> bool:
    # Upstream 866a33da changes only eligibility for the already-reviewed retry.
    changes = (
        (
            '                            not self.allow_greedy_fallback\n'
            '                            and result.lp_stats.get("status") == int(highspy.HighsModelStatus.kInfeasible)',
            '                            disable_idle\n'
            '                            and not self.allow_greedy_fallback\n'
            '                            and result.lp_stats.get("status") == int(highspy.HighsModelStatus.kInfeasible)',
        ),
        (
            '                            # Native self-use can lower the executable deadline\n'
            '                            # SOC even when Disable Idle is off. Retry only the\n'
            '                            # Charge By Time row at the projected reachable SOC.',
            '                            # Retry only the Charge By Time row at the SOC the\n'
            '                            # projected No Idle commands can actually reach.',
        ),
    )
    for candidate, previous in changes:
        if actual.count(candidate) != 1:
            return False
        actual = actual.replace(candidate, previous, 1)
    return _optional_replan_recovery_diff_is_allowlisted(actual, BATTERY_OPTIMIZER)


# Upstream 846fa5db: raw slot-rate lookup for custom tariff measurements only.
_CUSTOM_TARIFF_COST_BASE = "c17902988c7694832325d7b2796182ed14bcc94e"
_CUSTOM_TARIFF_COST_DELTA = "f8df25496645c3582afebf2d0d551750f35e0c6691688b991029bf4c9bf34b31"


def _custom_tariff_cost_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_CUSTOM_TARIFF_COST_BASE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_custom_tariff_cost",
        tofile="custom_tariff_cost", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _CUSTOM_TARIFF_COST_DELTA


# Upstream f58764d2: project sanitized, current-slot service refusals only.
_COMMAND_FAILURE_BASE = "70ec49c03f8a42fa6d0d6468b6860c1215be6484"
_COMMAND_FAILURE_DELTA = "26ba620471873c48db087daeb440e348f98730dbabc59e8a1fbb458d5e6078ec"


def _command_failure_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_COMMAND_FAILURE_BASE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_command_failure",
        tofile="command_failure", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _COMMAND_FAILURE_DELTA


# Exact coordinator lineage after the sanitized command-failure projection:
# stepped discharge provenance, synthetic tariff tail, passive efficiency
# observations, the configured Smart forecast solar margin, and the
# forecast-only away-vehicle demand selector.
_COORDINATOR_FOLLOWUP_DELTAS = (
    ("97fbaa03659fee96f2f45ecb8093643738e0ab16", "650dde554e76b9d51c0980a7645f7df98cfce264cdff0405e720a2caeec67d3a"),
    ("c66e21b1bc82555642a42e79a47cb742e0845712", "b4e67e1dcf0967eee9cdfb19d6b97fb8d732f991b9d0489692b7a83612398b14"),
    ("c05ff2947056d088df4495139238ae364130ab41", "426bb0a0a204988ecef0b31e4d51519befd5b7f7f10b9a70c4703d3e9a311903"),
    ("272e612cb75fb3101d91a4dab5e8bd2dc9fa6ebf", "98ae0a343da1edc3177cb826d4a4d29c8d6503175822bcb88e6fa1e8370cffa5"),
    ("f478b9954f8d7a8a12dcb7dc6ed5365aa653c85c", "17ad12e0aa72c8c7005c1b03e52a019e8ffad8fe1b0e627c94ae07d1dfe48b03"),
    ("8b16a61210366e54abbcff4f9ca2533502428762", "8105d5a2ed3161fd77649447fb8b45cfedac9c9e26c3c23b4f61ea8a0e93cb84"),
    ("2c21d45802c13dedf6278bde90ddc45c75165142", "ee7dbda638489bd25fa2e0d02918372fdb5b2cf83639d6d6d198887b9c48fb9f"),
    ("5c09030352626c0552d14d396ad23d7b95387956", "4017b8018ecf87d508196d00d2d29890859b64566253b110090a1d10ad9cfe77"),
    ("923c1b044c3b6ffb23468c1ca157e94a1fdcfb72", "d898dc77a5e940625f3ab294ff7d568608d644729eed7fef9257b18e6cfbfd8a"),
    ("d2b6c16db1c60ede2abb4e1cd800748477a1c75d", "db23a584096fd037d66ae839eb986c66a233ea1e783500095f41ffbe95874f5b"),
    # Thread the physical shared Generic charger identity to minimum-rate planning.
    ("e4ae4d3644de6b10fb54a929803d9e1a6e5c035d", "d5f7d0999db0446647d1b64c33faba782e2fe9e5049349e55590de48332e0616"),
    # Exclude unavailable battery contribution only for the refused shared Generic start slot.
    ("e1a38f57d4877aa39ab285dcb4ba77891dd13bb8", "03c6f77945aa2e8ee26daca1d7e545bf3fe21242c964cfe13af9a6e9a15946aa"),
)


def _coordinator_followups_are_allowlisted(actual: str) -> bool:
    actual = _before_smart_boost_plan(actual, COORDINATOR)
    sources = [_git_show(revision, COORDINATOR) for revision, _ in _COORDINATOR_FOLLOWUP_DELTAS]
    if not _command_failure_diff_is_allowlisted(sources[0]):
        return False
    for (_, digest), previous, current in zip(_COORDINATOR_FOLLOWUP_DELTAS, sources, [*sources[1:], actual]):
        diff = "\n".join(difflib.unified_diff(
            previous.splitlines(), current.splitlines(), fromfile="before", tofile="after", lineterm="",
        ))
        if hashlib.sha256(diff.encode("utf-8")).hexdigest() != digest:
            return False
    return True


_BATTERY_FAILURE_DELTA = "3ea2754648dde148af536591e385eaf66b6d61ab9248d41c4388a63178096df4"


def _battery_failure_diff_is_allowlisted(actual: str, expected: str) -> bool:
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="pre_battery_failure",
        tofile="battery_failure", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _BATTERY_FAILURE_DELTA


# Upstream 2489da3e: count only tariff-day credit in the below-reserve screen.
_RESERVE_CREDIT_BASE = "8011af946aede43211ab47a8fc84cbbc2b7e6092"
_RESERVE_CREDIT_DELTA = "ef0525877b1ba57dda5502d07685f0cd81bf3a667f1f7c3a124e844b06267fcf"


def _reserve_credit_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_RESERVE_CREDIT_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_reserve_credit",
        tofile="reserve_credit", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _RESERVE_CREDIT_DELTA


# Upstream ca7af4ad: retain the observed deadline plan only after site/EV proof.
_DEADLINE_DRIFT_BASE = "1ffd1a62369176838e88abce55b5bd82efc54422"
_DEADLINE_DRIFT_DELTA = "83e6fcf878e16ab8eead7850447c0f31c6923ecd185d817092c16a290e33e97a"


def _deadline_drift_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_DEADLINE_DRIFT_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_deadline_drift",
        tofile="deadline_drift", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _DEADLINE_DRIFT_DELTA


# Upstream b911223b: use the same capped refill ledger for earlier import credit.
_PREMIUM_REFILL_BASE = "54a83c0952e5e3554e2495514b829d57654399d8"
_PREMIUM_REFILL_DELTA = "d8672aa68edc2c470ebe391d2356c7d0b04283b2d73f78b296ca0487219cbc36"


def _premium_refill_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_PREMIUM_REFILL_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_premium_refill",
        tofile="premium_refill", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PREMIUM_REFILL_DELTA


# Upstream c68e7072: Cost Neutral timing only; joint EV proof remains unchanged.
_COST_NEUTRAL_TIMING_BASE = "6e71a1172fb89208b9514d25bd6b9142631be33b"
_COST_NEUTRAL_TIMING_DELTA = "1c174ad25340188103b3b43ed2e8f2907500283ec56963c4502b237d0c57a274"


def _cost_neutral_timing_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_COST_NEUTRAL_TIMING_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_cost_neutral_timing",
        tofile="cost_neutral_timing", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _COST_NEUTRAL_TIMING_DELTA


# Upstream e96dbc8c: only actual self-consumption output can be reattributed,
# with the active lanes' battery permissions and highest floor intact.
_EV_BATTERY_SOURCES_BASE = "8333c115ff0890edc1e88a533606e8283b996bb4"
_EV_BATTERY_SOURCES_DELTA = "705f78a9a901ca8a6552b87279dac35e062cf0502ed84d4d5704476573431e46"


def _ev_battery_sources_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_EV_BATTERY_SOURCES_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_battery_sources",
        tofile="ev_battery_sources", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_BATTERY_SOURCES_DELTA


# Upstream 835a7d08: exact alternative attribution of the same meter flows.
_EV_HOUSE_IMPORT_BASE = "7a988175bf257cd00dd79b3e1e32b9c5f3cbe6a1"
_EV_HOUSE_IMPORT_DELTA = "dd04fbe054caf3d7a98645c60718f544d0b00631f001f1cc4be23877d6616109"


def _ev_house_import_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_EV_HOUSE_IMPORT_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_house_import",
        tofile="ev_house_import", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_HOUSE_IMPORT_DELTA


# Upstream 98265173: grid-free stop floor and exact EV/non-EV discharge split.
_EV_GRID_FREE_FLOOR_BASE = "22765c8f166b41644ef004e57cf6ca7ef04c641a"
_EV_GRID_FREE_FLOOR_DELTA = "f3cd6fb819f03cc070089e187ea5874699e7f6c2f47e0805947b45e37d638eab"


def _ev_grid_free_floor_diff_is_allowlisted(actual: str) -> bool:
    actual = _before_smart_boost_plan(actual, BATTERY_OPTIMIZER)
    previous = _git_show(_EV_GRID_FREE_FLOOR_BASE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_ev_grid_free_floor",
        tofile="ev_grid_free_floor", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_GRID_FREE_FLOOR_DELTA


# Upstream a89ee59e: only the public adapter verification and shared ownership
# fence, not the unsupported Sungrow endpoints or charge-limit operations.
_SOLAR_HOLD_RECOVERY_BASE = "91b055576aafee75d738cab3243a28281ce7921d"
_SOLAR_HOLD_RECOVERY_DELTA = "c8cca528c8337b9f2b996b2806255acf975e008874e0d27f7335d48c16ea53cf"


def _solar_hold_recovery_diff_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_SOLAR_HOLD_RECOVERY_BASE, SOLAR_EXPORT)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_solar_hold_recovery",
        tofile="solar_hold_recovery", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLAR_HOLD_RECOVERY_DELTA


def _unified_ev_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_UNIFIED_EV_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_unified_ev_" + path.name,
        tofile="unified_ev_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _UNIFIED_EV_DELTAS[path]


# The independently reviewed shutdown adaptation retains the unified-EV
# checkpoint and adds only the exact coordinator/executor lifecycle delta.
_SHUTDOWN_BASE = "9cb99cdf20fa037db73f18f5c601ef05005f732e"
_SHUTDOWN_DELTAS = {
    COORDINATOR: "fd33a4c16467f1559bcfc9226e207661e17abb40bea9955bdcbc8eb48025484c",
    OPTIMIZATION / "executor.py": "7492c95153a6375494f2b680ccb460c5cb67b88c35a514d8c16d0ce5983483bb",
}


def _shutdown_diff_is_allowlisted(actual: str, path: Path) -> bool:
    previous = _git_show(_SHUTDOWN_BASE, path)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="pre_shutdown_" + path.name,
        tofile="shutdown_" + path.name, lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SHUTDOWN_DELTAS[path]


# Only the reviewed disabled-Price-Level projection guard follows shutdown.
_PRICE_PROJECTION_BASE = "f9f30cf0"


def _price_projection_delta_is_allowlisted(actual: str) -> bool:
    previous = _git_show(_PRICE_PROJECTION_BASE, COORDINATOR)
    old = '        settings = executor._get_settings()\n        display_prices = list('
    new = ('        settings = executor._get_settings()\n'
           '        if not settings.get("enabled", False):\n'
           '            return PriceLevelProjection.empty(n_intervals)\n'
           '        display_prices = list(')
    toggle_old = ('            ev_enabled = settings["ev_integration"]\n'
                  '            self._ev_integration_enabled = ev_enabled')
    toggle_new = ('            ev_enabled = settings["ev_integration"]\n'
                  '            if ev_enabled != getattr(self, "_ev_integration_enabled", False):\n'
                  '                self._historical_ev_generation = getattr(self, "_historical_ev_generation", 0) + 1\n'
                  '                self._last_ev_charge_by_vehicle_w = None\n'
                  '                self._last_ev_charge_schedule_updated = None\n'
                  '                self._last_ev_source_by_vehicle_w = None\n'
                  '            self._ev_integration_enabled = ev_enabled')
    return (previous.count(old) == 1 and previous.count(toggle_old) == 1
            and actual == previous.replace(old, new, 1).replace(toggle_old, toggle_new, 1))


# Reviewed resolved physical EVSE limits and solar-only projection correction.
# Keep the previous guards checked independently at the predecessor.
_EVSE_PLANNING_BASE = "43434ca6da6f2825813650ad3a3260ad0b2b0224"
_EVSE_PLANNING_SOURCE = "d601894f"
_EVSE_PLANNING_PATHS = (COORDINATOR, OPTIMIZATION / "ev_load_plan.py")


def _evse_planning_delta_is_allowlisted(actual: str, path: Path) -> bool:
    actual = _before_smart_boost_plan(actual, path)
    if path not in _EVSE_PLANNING_PATHS:
        return False
    previous = _git_show(_EVSE_PLANNING_SOURCE, path)
    if path != COORDINATOR:
        # Keep the original reviewed snapshot and allow only the exact
        # shared Generic actuator-minimum lookup added to this helper.
        diff = "\n".join(difflib.unified_diff(
            previous.splitlines(), actual.splitlines(), fromfile="before", tofile="after", lineterm="",
        ))
        return actual == previous or hashlib.sha256(diff.encode("utf-8")).hexdigest() == (
            "b8b29b56c59218013ba9153299cf2760285bbe4ac2d9d0b92eb6cd671e317f02"
        )
    # Only the reviewed departure-day policy overlay is allowed here.
    changes = (
        ("            get_auto_schedule_executor,\n            is_smart_schedule_grid_price_allowed,\n", "            _plan_policy_weekday,\n            get_auto_schedule_executor,\n            is_smart_schedule_grid_price_allowed,\n"),
        ("                    priority_getter = getattr(\n", "                    pricing_weekday = _plan_policy_weekday(plan, local_weekday)\n                    priority_getter = getattr(\n"),
        ("priority_getter(local_weekday)", "priority_getter(pricing_weekday)"),
        ("max_price_getter(local_weekday)", "max_price_getter(pricing_weekday)"),
    )
    for before, after in changes:
        if previous.count(before) != 1:
            return False
        previous = previous.replace(before, after, 1)
    return actual == previous


def _expected_battery_optimizer_source() -> str:
    """Return the immutable baseline plus this reviewed solar-only hunk."""
    baseline = _git_show(BASELINE_COMMIT, BATTERY_OPTIMIZER)
    expected = baseline.replace(
        '''            Known-free stored energy can make a lower-FIT export slot
            profitable without making grid-import-to-export passthrough safe.
            Preserve that distinction while allowing forecast solar to refill
            the battery for a later premium export window.
            """
            return (
                p_mode[t] in (None, "self_use")
                and not p_block_charge[t]
                and not _priority_export_slot(t)
                and getattr(self, "_acquisition_cost_known_zero", False)
                and _profitable_export_slot(t)
                and p_price_valid_slots[t]
                and not future_self_consumption_values[t]
                and p_solar[t] > p_load[t] + 1e-9
            )
''',
        '''            Known-free or already-profitable stored energy can make a
            lower-FIT export slot profitable without making
            grid-import-to-export passthrough safe. Preserve that distinction
            while allowing forecast solar to refill the battery for a later
            premium export window.
            """
            return (
                p_mode[t] in (None, "self_use")
                and not p_block_charge[t]
                and not _priority_export_slot(t)
                and (
                    getattr(self, "_acquisition_cost_known_zero", False)
                    or (
                        acquisition_cost_kwh > 0
                        and any(
                            p_allow_export[future]
                            and (
                                _priority_export_slot(future)
                                or p_export[future] + p_export_bonus[future]
                                > p_import[future] + 1e-9
                            )
                            for future in range(t + 1, p_n)
                        )
                    )
                )
                and _profitable_export_slot(t)
                and p_export[t] + p_export_bonus[t] < p_import[t] - 1e-9
                and p_price_valid_slots[t]
                and not future_self_consumption_values[t]
                and p_solar[t] > p_load[t] + 1e-9
            )
''',
        1,
    )
    assert expected != baseline
    return expected


def _expected_optimizer_coordinator_source() -> str:
    """Return baseline coordinator plus the one reviewed shared-LP guard."""
    baseline = _git_show(BASELINE_COMMIT, COORDINATOR)
    expected = baseline.replace(
        """            from ..automations.ev_charging_planner import (
                get_auto_schedule_executor,
                is_smart_schedule_grid_price_allowed,
            )
            from ..const import DOMAIN
""",
        """            from ..automations.ev_charging_planner import (
                get_auto_schedule_executor,
                is_smart_schedule_grid_price_allowed,
            )
            from ..automations.shared_loadpoint import (
                PROFILE_A_ID,
                PROFILE_B_ID,
                binding_for_entry,
                canonical_shared_loadpoint_id,
                resolve_active_shared_profile,
            )
            from ..const import DOMAIN
""",
        1,
    ).replace(
        """            now = dt_util.now()
            plans = []
            policy_diagnostics: dict[str, dict[str, Any]] = {}
            for vehicle_id, state in (getattr(executor, "_state", {}) or {}).items():
""",
        """            now = dt_util.now()
            plans = []
            policy_diagnostics: dict[str, dict[str, Any]] = {}
            shared_binding = binding_for_entry(executor.config_entry)
            selected_shared_profile = (
                resolve_active_shared_profile(
                    getattr(self, "hass", None), executor.config_entry
                )
                if shared_binding is not None
                else None
            )
            shared_physical_loadpoint = (
                canonical_shared_loadpoint_id(
                    executor.config_entry, PROFILE_A_ID
                )
                if shared_binding is not None
                else None
            )
            for vehicle_id, state in (getattr(executor, "_state", {}) or {}).items():
                if (
                    shared_binding is not None
                    and (
                        vehicle_id == shared_physical_loadpoint
                        or (
                            vehicle_id in (PROFILE_A_ID, PROFILE_B_ID)
                            and vehicle_id != selected_shared_profile
                        )
                    )
                ):
                    # The planner normally clears this at its availability
                    # boundary. Keep this narrow read-side guard for restored
                    # or selector-race state so two logical profiles cannot
                    # reach the LP as one physical Generic/EVAC loadpoint.
                    continue
""",
        1,
    ).replace(
        """            if by_vehicle:
                api_response["ev_charging_by_vehicle_w"] = {
                    vehicle_id: list(series[:n_sched_pts])
                    for vehicle_id, series in by_vehicle.items()
                }
            elif self._ev_coordinator and data.get("ev"):
""",
        """            if by_vehicle:
                api_response["ev_charging_by_vehicle_w"] = {
                    vehicle_id: list(series[:n_sched_pts])
                    for vehicle_id, series in by_vehicle.items()
                }

                from ..automations.shared_logical_ev_chart import (
                    shared_logical_optimizer_chart_payload_for_coordinator,
                )

                logical_demand = shared_logical_optimizer_chart_payload_for_coordinator(
                    coordinator=self,
                    schedule_response=api_response,
                    series_by_vehicle_w=by_vehicle,
                    plan_snapshot_id=plan_snapshot_id,
                )
                if logical_demand is not None:
                    api_response["logical_ev_planned_demand"] = logical_demand
            elif self._ev_coordinator and data.get("ev"):
""",
        1,
    )
    assert expected != baseline
    return expected


# Exact, path/symbol-specific exception for reviewed Amber, signed-export,
# display-flow, forecast/status, manual-state, and persisted battery-spec
# provenance ports. The baseline-to-shared-LP transform above remains
# mandatory; this digest permits only those bounded coordinator hunks and
# cannot waive an unrelated optimizer change.
_AMBER_COORDINATOR_DIFF_SHA256 = "721fd3d8a5db88106eeeae48e23c960ad0c5e008b73cd838cb3407809c9d30dd"

# Exact allowance for reviewed 24fcc7d solar projection/learning/derating
# hunks, d54e87e6's missing DOMAIN import, 52465064's final solar-credit
# handoff, 3b207aa7's Sigenergy low-target refresh, and 2572e5db's
# Amber current-interval precedence, b0c1570c's failed fallback retry,
# 79cfe227's Sigenergy site export cap, 5c74c936's measured-charge-before-
# provenance settlement, f3a443a8's read-only reserve visibility API
# projection, and ec0d6fa8's current-slot export-reserve decision and
# hardware-source provenance hunks adapted to the private force/restore paths.
# The source is the reviewed provenance cohort; no off-grid, entitlement,
# or unrelated vendor hunk is admitted by this exact digest.
_NEGATIVE_IMPORT_SOLAR_SOURCE = "5ddd156708d1b5b05f1a67be87d1fb0ea99653c7"
_NEGATIVE_IMPORT_SOLAR_DIFF_SHA256 = (
    "1793df84bc2bb8f9afdbac1c291b7b393a5a5adfce20da1a9d6160778ea53940"
)

# Exact generic slot-cap adaptation of upstream 2c875c9b. The prior private
# optimizer contract is checked independently before allowing this delta.
_MANAGED_EV_HEADROOM_SOURCE = "fb4684ff9ac2b582b6e32543fcf07523d9dfb84d"
_MANAGED_EV_HEADROOM_DIFF_SHA256 = (
    "4627a4eeb4353c6f305da989d0f4ef053c68dd5a3cf7a79f062d2223b3294fde"
)

# Exact generic total-grid leveling adaptation of upstream b50a2cba. The
# preceding 2c875c9b source is checked separately; no Tesla actuator follows.
# Also includes only the two reviewed vendor-neutral acknowledgement log lines
# from upstream 9595199b, opt-in solar correction 6f944b49, and measured
# solar provenance through export replans cc49c3d0;
# this exact digest admits no other source change.
_TOTAL_GRID_IMPORT_SOURCE = "11a227e4921164e207d19ee3244d0890bf77cd8c"
_TOTAL_GRID_IMPORT_DIFF_SHA256 = (
    "728003bfc97ff32c4028422226672ca2202ea242fd4d5f93191ed9edba9c5087"
)

# Exact upstream 9c3eef13 EV-integration toggle guard applied before the
# private selected-logical-profile filter. Preserve the previous coordinator
# digest independently and admit only this reviewed four-line source delta.
_EV_PLAN_TOGGLE_SOURCE = "f3099045aa04907f38f726ee12e59afe3965a59b"
_EV_PLAN_TOGGLE_DIFF_SHA256 = (
    "47b7cb350e25757a1c93e83b3ce0ad1f5851beff9e6bcad7cd427ccc14ed35bb"
)

# Reviewed 4cb9124e telemetry-only provenance reconciliation and passive
# shutdown persistence, adapted without the adjacent licensing recovery path.
# Preserve the preceding no-paywall source exactly before admitting this delta.
_PROVENANCE_LIFECYCLE_SOURCE = "b1bcf8ce3d7873bb07d9b9b98f9ab321caa0f669"
_PROVENANCE_LIFECYCLE_DIFF_SHA256 = (
    "a0caf3b3e504162a5ca10cbdd0bf1cb70e556847817c313138b9a2e6c6b76249"
)

# Exact coordinator delta from upstream ad8b870e: four delayed stores and import.
# Preserve the preceding no-paywall source check as a separate assertion.
_BOUNDED_ACCOUNTING_STORE_SOURCE = "5af1b092036a2cd0630128d7035ee8019245e155"
_BOUNDED_ACCOUNTING_STORE_DIFF_SHA256 = (
    "b6eec943580454010b21627a2e419db0717c32f31ef4c871b919276f19c359a2"
)

# Exact upstream 73981018 stale-SoC deferral, preserving the fork's measured
# solar-export debit and all preceding no-paywall coordinator checks.
_STALE_SOC_DEFERRAL_SOURCE = "306dc3606397c3bde66476bc80095f48e101f68e"
_STALE_SOC_DEFERRAL_DIFF_SHA256 = (
    "55d5e99469ce14044315219e1f43fdd815e8d3415db42be9dd7a7032f1500604"
)

# Upstream 1941e867: expose forecast inputs for the chart only on greedy
# fallback; preserve the exact reviewed no-paywall optimizer source beneath it.
_SOLAR_FALLBACK_SOURCE = "4ce4b3c14ea563e87c1de8cec31e3e459b916f40"
_SOLAR_FALLBACK_DIFF_SHA256 = (
    "f899eef7b42b051f5b8572864fde4293bb59ad211be0414bb2fa6ac811203b6f"
)

# Upstream 6ae4d9d5's quota-aware forecast selection and status, reviewed on
# the exact preceding private source. The fork deliberately has no upstream
# no_solar_installed feature; its absence remains part of this exact digest.
_SOLAR_QUOTA_SOURCE = "3bf78c571f03e7ff7c2ba2b488c1ecb562d8d563"
_SOLAR_QUOTA_COORDINATOR_DIFF_SHA256 = (
    "30228543c9cd8c3b47d4709c95ac9031255fe53d119f3ff9b1fb154a7dc6c889"
)
_SOLAR_QUOTA_ESTIMATOR_DIFF_SHA256 = (
    "1be6f5406ecdf42b7dca291f08c93b36ffa7a96f84023743c0e0ae4afb8320f2"
)

# Upstream e524451b: keep measured battery provenance pending through stale-SoC
# optimizer runs, retaining the fork's solar-export debit. Anchor this exact
# reviewed delta to the preceding private coordinator, not the upstream source.
_PENDING_SOC_SOURCE = "3c8dc3e23362c22d70e4a0ec2a30b3542564c847"
_PENDING_SOC_DIFF_SHA256 = (
    "fee74206fff6a8eb6d075e5c16fa97fdbb94c7b3f775e0f5e0d1e0cdf2acb2a7"
)

# Upstream fbdd9f7d EV-preservation transition refresh, adapted without its
# licensing hooks against the exact private pending-SoC successor.
_EV_PRESERVE_SOURCE = "8228643d9525477723b6f206bc3a6900648c6b36"
_EV_PRESERVE_DIFF_SHA256 = (
    "0754d6aa88cf0826690c7e44f86f3d4a178945c5b5357092306a472b2c2f2fd3"
)

# Upstream cddd6a13: exact passive measured-cost listener delta, after the
# previously published solar and shared-loadpoint safeguards.
_MEASURED_COST_SOURCE = "34fb3bfaaf3b5f1bdccc3460db93b63ed2702edf"
_MEASURED_COST_DIFF_SHA256 = "458200be2286b87870c9d5652084e16cd0e06b4e9cafb8c14c7b3ef02d34012f"


def _measured_cost_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_MEASURED_COST_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_34fb3bfa", tofile="measured_cost_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _MEASURED_COST_DIFF_SHA256


# Upstream 813ad249: only the reviewed hypothetical-curtailment cap removal,
# anchored after the existing EV-preservation lineage.
_AVAILABLE_SOLAR_SOURCE = "60d4075f8ae2f2a0c487606ebfdd3168c98fa16c"
_AVAILABLE_SOLAR_DIFF_SHA256 = "911eb13edbebef3f36cda57cd6fac26c18f03b1dc95af84a9ffdcc91f5c74f78"

# Exact, path-specific exception for the reviewed Cost Neutral reachable-
# deadline fix. The normal optimizer baseline contract stays intact: only the
# complete b20bffb2 source delta is admitted.
_COST_NEUTRAL_REACHABLE_DEADLINE_DIFF_SHA256 = (
    "1a31032e30981313684b5a6b0d37f800519f8b76669836de22056873c3aa0298"
)

# Exact, path-specific candidate allowance for upstream 2cc05e2b adapted on
# top of the reviewed private e3c17217 optimizer source. It may neither admit
# a broader optimizer change nor alter the private shared-loadpoint boundary.
_PROJECTED_MODE_ALIGNMENT_SOURCE = "e3c172173565eb7fefd5b2fdee280722b65dd66d"
_PROJECTED_MODE_ALIGNMENT_DIFF_SHA256 = (
    "1a956ec2ccfa2e498a3ac67ad85664a544e06bef3641a24df29f7cebeb1d5ec8"
)

# Exact, path/symbol-specific candidate allowance for upstream 2a53f413 adapted
# on top of the reviewed private projected-mode source. It may neither admit a
# broader optimizer change nor alter the private shared-loadpoint boundary.
_NATIVE_SOLAR_CLIPPED_EXPORT_SOURCE = "8eac5f535f17f68324c98924ab40ce60c27bf5c0"
_NATIVE_SOLAR_CLIPPED_EXPORT_DIFF_SHA256 = (
    "303f33c1f73f95d5eb960c785e2852443c362a77b84aa7dfa68271ff6fe8750f"
)

# Exact allowance for upstream 2ff8c9d2 and 52465064 on top of the fully
# reviewed private optimizer source. Disable Idle projects the runtime action;
# final solar credits constrain discretionary exports, and cc49c3d0 funds
# active export from measured opening solar. No broader delta is admitted.
_DISABLE_IDLE_DEADLINE_SOURCE = "25f388110c1159fbaf08d614e77af6ef4dc32f03"
_DISABLE_IDLE_DEADLINE_DIFF_SHA256 = (
    "8fd4ca651f22488562539ee2da272603038693d0f508bcb0510835c34281bc39"
)

# Upstream e7375697, reviewed against the exact private 905545c3 source:
# protected generic exports credit only earlier physically stored solar. The
# prior measured-opening priority budget and no-paywall optimizer stay intact.
_PROTECTED_SOLAR_EXPORT_SOURCE = "905545c3dbcc51226feb4aa558b47c7e01500c1a"
_PROTECTED_SOLAR_EXPORT_DIFF_SHA256 = (
    "5d1809951bddc75220b0de80cb224e5d55fa8229dde4e927d0a7173147247ee3"
)

# Upstream 6fc7f0a5: exact fallback solar ordering and SOC projection delta.
_SOLAR_FALLBACK_DISPATCH_SOURCE = "cce8559018b5b7c2608c05dd0cfdf269efa8a3f3"
_SOLAR_FALLBACK_DISPATCH_SHA256 = "326fb596511c1f43b54e7af20e279d9f87095a2dcd1bb6b6297f326ceefaaf61"

# Upstream 5de3b03a: disjoint EV surplus selector columns only, based on the
# candidate before this port. The predecessor remains separately validated.
_EV_SELECTOR_SOURCE = "21b70acf925356a998b17a497a922742ceb6e4f3"
_EV_SELECTOR_SHA256 = "5511ed0edbf401190f8ebbb5c721d5e180e46ec0def555c613b99eb4002f29d3"

# Upstream 9c156fe7: cycle timing and opt-in benchmark instrumentation.
_SOLVER_TRACE_SOURCE = "c0cf4bae0cf455c0a9f40c03e71eb5024f5b9fa4"
_SOLVER_TRACE_SHA256 = "649e38c37f78997af52008c351cb2c1752e63d427664fb77c0be79df6af29565"

# Upstream f55a783e: bulk model loading and validated tie-break incumbents.
_BULK_SOLVER_SOURCE = "322bb058df5d6c56c0e3977f431649821fee4e92"
_BULK_SOLVER_SHA256 = "2dec933b1166b4b9753c924033433ba86e319d8c862690522b718f4419a6217f"

# Upstream 7371f0c9: higher-value fallback exports within the cap.
_FALLBACK_EXPORT_SOURCE = "55d65a6e6a36d48b79613ea18278998b18394022"
_FALLBACK_EXPORT_SHA256 = "ffc0c26454a2aa38558cd80901d661e62148f4c0d2aad2f6463a4f02c7714af4"

# Upstream 246de0cf: bound export timing preference under Cost Neutral.
_BOUNDED_TIME_SOURCE = "9e3248b711b7791a8a63d1e4111e77defb6cedb5"
_BOUNDED_TIME_SHA256 = "24fec92d4332f7298139ee3f7bb1eadb8c236ff23ad33d60e72e4410eb0f9221"

# Upstream 3b7f72cb: continuous charge provenance across stepped SOC.
_STEPPED_SOC_SOURCE = "a986af9e0e162d774b4565c29d8c9a7f6c0e9899"
_STEPPED_SOC_SHA256 = "2cfe46955794f990a4a36c45255dd07dd63430cb53523d5147d1ff9cd2695b0f"

# Upstream 702c6849: preserve measured charge over observed zero-power pauses.
_IDLE_SOC_SOURCE = "f474865fb5003af23b4dd8ef198695bd69bf850c"
_IDLE_SOC_SHA256 = "2ad7cea831e0cfc00944e1b3f0dbe4b648021054b66a4918417f8ade35b42660"

# Upstream 5fb1d9db: default-off local solver capture only, no remote support.
_REPLAY_SOURCE = "ba2f85e8becbc0ebafa4ed35f121c22b6ad4151a"
# Includes reviewed local diagnostics and shared-EV identity handling.
_REPLAY_COORDINATOR_SHA256 = "fefac7f824e1e06e6c7866954d94b9331cf5023a34c1a6052563fa26f692b024"
_REPLAY_OPTIMIZER_SHA256 = "9f3a79cc1c4c89b3719c38d39d131f8838399cffa33039cc9aa1e7edc5ca925a"

# Exact upstream 52465064 plan-schema delta. Legacy no-solar callers remain
# supported; this digest does not waive changes elsewhere in cost_neutral.py.
COST_NEUTRAL = OPTIMIZATION / "cost_neutral.py"
_FINAL_SOLAR_CREDIT_SOURCE = "608042abefd68d5de6edbc2fb5f4aafb107c1e58"
_FINAL_SOLAR_CREDIT_DIFF_SHA256 = (
    "a00a1d81861473f06fa6f9cc6414c6af858b1b9e9bdb5f54b03d3ed315ebc9f0"
)


# Upstream a10bb059 moves cached Solcast parsing off the HA loop. The
# predecessor remains separately checked against the quota-selection lineage.
_SOLCAST_EXECUTOR_SOURCE = "0f3da17ce62776065d95b2db8fd4e910ba23bfd1"
_SOLCAST_EXECUTOR_DIFF_SHA256 = "95b9ee9ae13e025912bc411cbf95080e93962811b71aa6b6f915455832a77bca"


def _before_solcast_proxy_quota(actual: str) -> str:
    previous = _git_show("6c3fa70c7a233ed78c10535a254cf491db4d7b72", LOAD_ESTIMATOR)
    diff = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="before_solcast_proxy",
        tofile="solcast_proxy_quota", lineterm="",
    ))
    expected = "6e9e83ed4d783c6e95c3101064cd8357c22fbd11dd1228926c64e1bc3fb095cd"
    return previous if hashlib.sha256(diff.encode()).hexdigest() == expected else actual


def _solcast_executor_diff_is_allowlisted(actual: str) -> bool:
    actual = _before_regular_cycle_ev_ports(actual, LOAD_ESTIMATOR)
    actual = _before_background_forecast(actual, LOAD_ESTIMATOR)
    actual = _before_solcast_proxy_quota(actual)
    expected = _git_show(_SOLCAST_EXECUTOR_SOURCE, LOAD_ESTIMATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_0f3da17c", tofile="solcast_executor_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLCAST_EXECUTOR_DIFF_SHA256


def _final_solar_credit_diff_is_allowlisted(actual: str) -> bool:
    actual = _before_2118_ports(actual, COST_NEUTRAL)
    expected = _git_show(_FINAL_SOLAR_CREDIT_SOURCE, COST_NEUTRAL)
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(), actual.splitlines(),
            fromfile="private_608042ab", tofile="final_solar_credit_candidate",
            lineterm="",
        )
    )
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _FINAL_SOLAR_CREDIT_DIFF_SHA256


def _amber_coordinator_diff_is_allowlisted(expected: str, actual: str) -> bool:
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="shared_lp_baseline",
            tofile="amber_spike_candidate",
            lineterm="",
        )
    )
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _AMBER_COORDINATOR_DIFF_SHA256


def _negative_import_solar_diff_is_allowlisted(actual: str) -> bool:
    """Accept only the reviewed 24fcc7d optimiser subset."""
    expected = _git_show(_NEGATIVE_IMPORT_SOLAR_SOURCE, COORDINATOR)
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="private_5ddd1567",
            tofile="negative_import_solar_candidate",
            lineterm="",
        )
    )
    return (
        hashlib.sha256(diff.encode("utf-8")).hexdigest()
        == _NEGATIVE_IMPORT_SOLAR_DIFF_SHA256
    )


def _managed_ev_headroom_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_MANAGED_EV_HEADROOM_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_fb4684ff", tofile="managed_ev_headroom_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _MANAGED_EV_HEADROOM_DIFF_SHA256


def _total_grid_import_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_TOTAL_GRID_IMPORT_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_11a227e4", tofile="total_grid_import_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _TOTAL_GRID_IMPORT_DIFF_SHA256


def _ev_plan_toggle_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_EV_PLAN_TOGGLE_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_f3099045", tofile="ev_plan_toggle_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_PLAN_TOGGLE_DIFF_SHA256


def _provenance_lifecycle_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_PROVENANCE_LIFECYCLE_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_b1bcf8ce", tofile="provenance_lifecycle_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PROVENANCE_LIFECYCLE_DIFF_SHA256


def _bounded_accounting_store_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_BOUNDED_ACCOUNTING_STORE_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_5af1b092", tofile="bounded_store_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _BOUNDED_ACCOUNTING_STORE_DIFF_SHA256


def _stale_soc_deferral_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_STALE_SOC_DEFERRAL_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_306dc360", tofile="stale_soc_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _STALE_SOC_DEFERRAL_DIFF_SHA256


def _solar_fallback_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_SOLAR_FALLBACK_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_4ce4b3c1", tofile="solar_fallback_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLAR_FALLBACK_DIFF_SHA256


def _solar_quota_diff_is_allowlisted(path: Path, actual: str) -> bool:
    assert path in (COORDINATOR, LOAD_ESTIMATOR)
    expected = _git_show(_SOLAR_QUOTA_SOURCE, path)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile=f"private_{_SOLAR_QUOTA_SOURCE[:8]}",
        tofile=f"solar_quota_{path.stem}_candidate", lineterm="",
    ))
    digest = (
        _SOLAR_QUOTA_COORDINATOR_DIFF_SHA256 if path == COORDINATOR
        else _SOLAR_QUOTA_ESTIMATOR_DIFF_SHA256
    )
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == digest


def _pending_soc_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_PENDING_SOC_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_3c8dc3e2", tofile="pending_soc_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PENDING_SOC_DIFF_SHA256


def _ev_preserve_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_EV_PRESERVE_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_8228643d", tofile="ev_preserve_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_PRESERVE_DIFF_SHA256


def _available_solar_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_AVAILABLE_SOLAR_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_60d4075f", tofile="available_solar_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _AVAILABLE_SOLAR_DIFF_SHA256


def _cost_neutral_reachable_deadline_diff_is_allowlisted(
    expected: str, actual: str
) -> bool:
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="solar_refill_baseline",
            tofile="cost_neutral_reachable_deadline_candidate",
            lineterm="",
        )
    )
    return (
        hashlib.sha256(diff.encode("utf-8")).hexdigest()
        == _COST_NEUTRAL_REACHABLE_DEADLINE_DIFF_SHA256
    )


def _projected_mode_alignment_diff_is_allowlisted(actual: str) -> bool:
    """Accept only the reviewed 2cc05e2b semantic adaptation at this path."""
    expected = _git_show(_PROJECTED_MODE_ALIGNMENT_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="private_e3c17217",
            tofile="projected_mode_alignment_candidate",
            lineterm="",
        )
    )
    return (
        hashlib.sha256(diff.encode("utf-8")).hexdigest()
        == _PROJECTED_MODE_ALIGNMENT_DIFF_SHA256
    )


def _native_solar_clipped_export_diff_is_allowlisted(actual: str) -> bool:
    """Accept only the reviewed 2a53f413 semantic adaptation at this path."""
    expected = _git_show(_NATIVE_SOLAR_CLIPPED_EXPORT_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="private_8eac5f53",
            tofile="native_solar_clipped_export_candidate",
            lineterm="",
        )
    )
    return (
        hashlib.sha256(diff.encode("utf-8")).hexdigest()
        == _NATIVE_SOLAR_CLIPPED_EXPORT_DIFF_SHA256
    )


def _disable_idle_deadline_diff_is_allowlisted(actual: str) -> bool:
    """Accept only the reviewed upstream 2ff8c9d2 optimizer hunk."""
    expected = _git_show(_DISABLE_IDLE_DEADLINE_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile="private_25f38811",
            tofile="disable_idle_deadline_candidate",
            lineterm="",
        )
    )
    return (
        hashlib.sha256(diff.encode("utf-8")).hexdigest()
        == _DISABLE_IDLE_DEADLINE_DIFF_SHA256
    )


def _solar_fallback_dispatch_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_SOLAR_FALLBACK_DISPATCH_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_cce85590",
        tofile="solar_fallback_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLAR_FALLBACK_DISPATCH_SHA256


def _ev_selector_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_EV_SELECTOR_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_21b70acf",
        tofile="selector_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _EV_SELECTOR_SHA256


def _solver_trace_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_SOLVER_TRACE_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_c0cf4bae",
        tofile="solver_trace_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _SOLVER_TRACE_SHA256


def _bulk_solver_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_BULK_SOLVER_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_322bb058",
        tofile="bulk_solver_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _BULK_SOLVER_SHA256


def _fallback_export_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_FALLBACK_EXPORT_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_55d65a6e",
        tofile="fallback_export_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _FALLBACK_EXPORT_SHA256


def _bounded_time_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_BOUNDED_TIME_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_9e3248b7",
        tofile="bounded_time_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _BOUNDED_TIME_SHA256


def _stepped_soc_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_STEPPED_SOC_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_a986af9e",
        tofile="stepped_soc_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _STEPPED_SOC_SHA256


def _idle_soc_diff_is_allowlisted(actual: str) -> bool:
    expected = _git_show(_IDLE_SOC_SOURCE, COORDINATOR)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_f474865f",
        tofile="idle_soc_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _IDLE_SOC_SHA256


def _local_replay_diff_is_allowlisted(actual: str, path: Path) -> bool:
    expected = _git_show(_REPLAY_SOURCE, path)
    label = "replay_coordinator" if path == COORDINATOR else "replay_optimizer"
    digest = _REPLAY_COORDINATOR_SHA256 if path == COORDINATOR else _REPLAY_OPTIMIZER_SHA256
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_ba2f85e8",
        tofile=f"{label}_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == digest


_MICRO_EXPORT_SOURCE = "3214d11f5d950eda7463980f61343d53f10faab1"
_MICRO_EXPORT_DIGESTS = {
    COORDINATOR: "33cd1db68cab5c32de43759f2078d781904fafca0004a7c769da62a0f047644e",
    BATTERY_OPTIMIZER: "b381057dd1d56f6eeae7e280ebedcd722ef1344b242561aa65b51e1d3ebcedce",
}


def _micro_export_diff_is_allowlisted(actual: str, path: Path) -> bool:
    expected = _git_show(_MICRO_EXPORT_SOURCE, path)
    label = "coordinator" if path == COORDINATOR else "battery_optimizer"
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(), fromfile="private_3214d11f",
        tofile=f"micro_export_{label}_candidate", lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _MICRO_EXPORT_DIGESTS[path]


def _protected_solar_export_diff_is_allowlisted(actual: str) -> bool:
    """Only the reviewed no-paywall protected-export source delta is allowed."""
    expected = _git_show(_PROTECTED_SOLAR_EXPORT_SOURCE, BATTERY_OPTIMIZER)
    diff = "\n".join(difflib.unified_diff(
        expected.splitlines(), actual.splitlines(),
        fromfile="private_905545c3", tofile="protected_solar_export_candidate",
        lineterm="",
    ))
    return hashlib.sha256(diff.encode("utf-8")).hexdigest() == _PROTECTED_SOLAR_EXPORT_DIFF_SHA256


def _git(*args: str) -> str:
    """Run git with a direct failure for a checkout missing the baseline tag."""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        pytest.fail(
            "optimizer continuity baseline requires a non-shallow checkout containing tag "
            f"{BASELINE}",
            pytrace=False,
        )
    if completed.returncode:
        pytest.fail(
            "optimizer continuity baseline requires a non-shallow checkout containing "
            f"tag {BASELINE} at {BASELINE_COMMIT}; git {' '.join(args)!r} failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
            pytrace=False,
        )
    return completed.stdout.replace("\r\n", "\n")


@lru_cache(maxsize=128)
def _git_show(revision: str, relative_path: Path) -> str:
    """Read a tracked baseline source file with normalized newlines."""
    return _git("show", f"{revision}:{relative_path.as_posix()}")


_SMART_BOOST_PLAN_BASE = "1b85d155170e516d427aa4708beafeb29bff26cd"
_SMART_BOOST_PLAN_DELTAS = {
    BATTERY_OPTIMIZER: "3cd031a246990828eaa54d20efda7a33698bec08fc243ce8a2eb4989e9f7ff75",
    COORDINATOR: "ef602f6e2af70bee729b81a1186fe2a63163196ea3437abd68e192cec62e5290",
    OPTIMIZATION / "ev_load_plan.py": "4f1a8383036033b2e02a2f3a59b5f454c4c369471f5b1fbe5a560d39ab31e8bd",
}

_SMART_SOLAR_GRID_UNLOCK_BASE = "b4bc135f00c6104b1b1c23bae2882d4ffa2cf91d"
_SMART_SOLAR_GRID_UNLOCK_DELTA = "95ff163f1f30033cb1a87b89698adb72283d8418c7f641dc613e84a408f74381"
_SMART_BOOST_INDEPENDENT_HEADROOM_BASE = "048848846884d3c738778d82dc60d0434292cce9"
_SMART_BOOST_INDEPENDENT_HEADROOM_DELTA = "50eab131e21e1bc706ec51afc80a5ba0a3dab80af93ee83b4b1b50e8ef43e1ff"
_PRECISE_PROJECTION_AND_BOOST_SOURCE_BASE = "acaa235ef10221b1c3e03d8807f365e2d8e9976d"
_PRECISE_PROJECTION_AND_BOOST_SOURCE_DELTA = "8a6b78ee3d9441f981a2dacbcf6d836a689ae4494e04aac5ceddb4bedd99795d"
_SMART_SOLAR_ACCEPTED_ENERGY_BASE = "0eeaf74098b94061156aafd16f93a6520b7b770a"
_SMART_SOLAR_ACCEPTED_ENERGY_DELTA = "7ec66137d33b4fdcf24dafb71379d691bed0ff2d261581f2cd0f87ef794373be"
_SMART_SOLAR_PROJECTION_RETRY_BASE = "064d8b59912ffc482c4b0f65513b9eaa2a753ec2"
_SMART_SOLAR_PROJECTION_RETRY_DELTA = "80f62100e33417e8fa178f5dad17f96eb62a183f3768170bc96b0ccad513e516"


def _smart_solar_projection_retry_is_allowlisted(actual: str) -> bool:
    actual = _before_grid_ev_house_deficit(actual, BATTERY_OPTIMIZER)
    actual = _before_ev_native_reuse(actual, BATTERY_OPTIMIZER)
    previous = _git_show(_SMART_SOLAR_PROJECTION_RETRY_BASE, BATTERY_OPTIMIZER)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="nir11",
        tofile="smart_solar_projection_retry", lineterm="",
    ))
    return hashlib.sha256(delta.encode()).hexdigest() == _SMART_SOLAR_PROJECTION_RETRY_DELTA


def _smart_solar_accepted_energy_is_allowlisted(actual: str) -> bool:
    if _smart_solar_projection_retry_is_allowlisted(actual):
        actual = _git_show(_SMART_SOLAR_PROJECTION_RETRY_BASE, BATTERY_OPTIMIZER)
    previous = _git_show(_SMART_SOLAR_ACCEPTED_ENERGY_BASE, BATTERY_OPTIMIZER)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="nir10",
        tofile="smart_solar_accepted_energy", lineterm="",
    ))
    return hashlib.sha256(delta.encode()).hexdigest() == _SMART_SOLAR_ACCEPTED_ENERGY_DELTA


def _precise_projection_and_boost_source_is_allowlisted(actual: str) -> bool:
    if _smart_solar_accepted_energy_is_allowlisted(actual):
        actual = _git_show(_SMART_SOLAR_ACCEPTED_ENERGY_BASE, BATTERY_OPTIMIZER)
    previous = _git_show(_PRECISE_PROJECTION_AND_BOOST_SOURCE_BASE, BATTERY_OPTIMIZER)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(), fromfile="nir8",
        tofile="precise_projection_and_boost_source", lineterm="",
    ))
    return hashlib.sha256(delta.encode()).hexdigest() == _PRECISE_PROJECTION_AND_BOOST_SOURCE_DELTA


def _smart_boost_independent_headroom_diff_is_allowlisted(actual: str) -> bool:
    if _precise_projection_and_boost_source_is_allowlisted(actual):
        actual = _git_show(_PRECISE_PROJECTION_AND_BOOST_SOURCE_BASE, BATTERY_OPTIMIZER)
    previous = _git_show(_SMART_BOOST_INDEPENDENT_HEADROOM_BASE, BATTERY_OPTIMIZER)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(),
        fromfile="nir7", tofile="smart_boost_independent_headroom", lineterm="",
    ))
    return hashlib.sha256(delta.encode()).hexdigest() == _SMART_BOOST_INDEPENDENT_HEADROOM_DELTA


def _smart_solar_grid_unlock_diff_is_allowlisted(actual: str) -> bool:
    if _smart_boost_independent_headroom_diff_is_allowlisted(actual):
        actual = _git_show(_SMART_BOOST_INDEPENDENT_HEADROOM_BASE, BATTERY_OPTIMIZER)
    previous = _git_show(_SMART_SOLAR_GRID_UNLOCK_BASE, BATTERY_OPTIMIZER)
    delta = "\n".join(difflib.unified_diff(
        previous.splitlines(), actual.splitlines(),
        fromfile="nir6", tofile="smart_solar_grid_unlock", lineterm="",
    ))
    return hashlib.sha256(delta.encode()).hexdigest() == _SMART_SOLAR_GRID_UNLOCK_DELTA


def _smart_boost_plan_diff_is_allowlisted(actual: str, relative_path: Path) -> bool:
    actual = _before_shared_smart_solar_continuity(actual, relative_path)
    actual = _before_parallel_solar(actual, relative_path)
    if relative_path == BATTERY_OPTIMIZER and _smart_solar_grid_unlock_diff_is_allowlisted(actual):
        actual = _git_show(_SMART_SOLAR_GRID_UNLOCK_BASE, relative_path)
    previous = _git_show(_SMART_BOOST_PLAN_BASE, relative_path)
    delta = "\n".join(difflib.unified_diff(previous.splitlines(), actual.splitlines(),
                                          fromfile="nir5", tofile="smart_boost", lineterm=""))
    return hashlib.sha256(delta.encode()).hexdigest() == _SMART_BOOST_PLAN_DELTAS[relative_path]


def _before_smart_boost_plan(actual: str, path: Path) -> str:
    """Run earlier continuity checks below the exact reviewed new delta."""
    if path in _SMART_BOOST_PLAN_DELTAS and _smart_boost_plan_diff_is_allowlisted(actual, path):
        return _git_show(_SMART_BOOST_PLAN_BASE, path)
    return actual


def test_smart_boost_plan_continuity_rejects_additional_optimizer_edits():
    for path in _SMART_BOOST_PLAN_DELTAS:
        actual = _read_existing_surface(path)
        assert _smart_boost_plan_diff_is_allowlisted(actual, path)
        assert not _smart_boost_plan_diff_is_allowlisted(actual + "\n# additional change\n", path)


def test_smart_solar_grid_unlock_continuity_rejects_other_optimizer_edits():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _smart_solar_grid_unlock_diff_is_allowlisted(actual)
    assert not _smart_solar_grid_unlock_diff_is_allowlisted(actual + "\n# additional change\n")


def test_smart_boost_independent_headroom_continuity_rejects_other_optimizer_edits():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    check = _smart_boost_independent_headroom_diff_is_allowlisted
    assert check(actual)
    assert not check(actual + "\n# unrelated change\n")
    edited = actual.replace("max(0., max_grid_kw - non_ev_grid_kw)", "0.", 1)
    assert edited != actual
    assert not check(edited)
    assert not _smart_solar_grid_unlock_diff_is_allowlisted(edited)


def test_precise_projection_and_boost_source_accepts_only_reviewed_delta():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _precise_projection_and_boost_source_is_allowlisted(actual)
    for before, after in (
        ("projection_discharge_w.append(reported_discharge_w)", "projection_discharge_w.append(round(reported_discharge_w, 1))"),
        ("-budget_kw", "-1e4"),
        ("max(0., max_grid_kw - house_grid_kw)", "0."),
    ):
        mutated = actual.replace(before, after, 1)
        assert mutated != actual
        assert not _precise_projection_and_boost_source_is_allowlisted(mutated)
        assert not _smart_boost_independent_headroom_diff_is_allowlisted(mutated)


def test_smart_solar_accepted_energy_continuity_keeps_refill_and_capacity_checks():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _smart_solar_accepted_energy_is_allowlisted(actual)
    for before, after in (
        ("(room + discharge) / (self.dt_hours * self.efficiency)", "1e6"),
        ("accepted_kw - surplus_kw - reference_kw", "0."),
    ):
        mutated = actual.replace(before, after, 1)
        assert mutated != actual
        assert not _smart_solar_accepted_energy_is_allowlisted(mutated)
        assert not _precise_projection_and_boost_source_is_allowlisted(mutated)


def test_smart_solar_projection_retry_continuity_rejects_bypassed_guards():
    actual = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _smart_solar_projection_retry_is_allowlisted(actual)
    for before, after in (
        ('lp_stats["smart_solar_projection_ineligible"] = True', 'pass'),
        ('self._verify_retained_deadline_plan(reference, solar_forecast, load_forecast)', 'True'),
        ('rejected_solar_result.feasible = False', 'rejected_solar_result.feasible = True'),
    ):
        edited = actual.replace(before, after, 1)
        assert edited != actual
        assert not _smart_solar_projection_retry_is_allowlisted(edited)
        assert not _smart_solar_accepted_energy_is_allowlisted(edited)


_ENABLED_TRANSITION_MODULE = OPTIMIZATION / 'enabled_transition.py'
_ENABLED_TRANSITION_REVIEWED = 'fc5e95c29d52e72ae13c0e15d258903e0ee9fa6d'


def _is_reviewed_enabled_transition(source):
    return source == _git_show(_ENABLED_TRANSITION_REVIEWED, _ENABLED_TRANSITION_MODULE)


def test_enabled_transition_continuity_rejects_queue_order_changes():
    actual = (ROOT / _ENABLED_TRANSITION_MODULE).read_text(encoding='utf-8')
    assert _is_reviewed_enabled_transition(actual)
    guard = 'await _wait_for_transition(previous)'
    assert guard in actual
    assert not _is_reviewed_enabled_transition(actual.replace(guard, 'pass', 1))


def test_core_optimizer_sources_match_the_pre_rename_baseline():
    """Domain restoration must not alter grid/PV/battery optimizer behavior."""
    assert _git("rev-parse", f"{BASELINE}^{{}}").strip() == BASELINE_COMMIT

    baseline_files = sorted(
        relative_name
        for relative_name in _git(
            "ls-tree", "-r", "--name-only", BASELINE, "--", OPTIMIZATION.as_posix()
        ).splitlines()
        if Path(relative_name) not in EXPLANATION_ONLY_MODULES
        and Path(relative_name) != _AMBER_FORECAST_CONFIDENCE_MODULE
        and Path(relative_name) != _BOUNDED_ACCOUNTING_STORE_MODULE
    )
    restored_files = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / OPTIMIZATION).rglob("*.py")
        if path.relative_to(ROOT) not in EXPLANATION_ONLY_MODULES
        and path.relative_to(ROOT) != _AMBER_FORECAST_CONFIDENCE_MODULE
        and path.relative_to(ROOT) != _BOUNDED_ACCOUNTING_STORE_MODULE
        and path.relative_to(ROOT) != _EXPORT_BUYBACK_MODULE
        and path.relative_to(ROOT) not in _HISTORICAL_EV_MODULES
        and path.relative_to(ROOT) != _EV_RETURN_MODULE
        and path.relative_to(ROOT) != _EV_RETURN_PROMPT_MODULE
        and path.relative_to(ROOT) not in _SOLAR_SITE_MODULES
        and path.relative_to(ROOT) != _PLANNING_RUN_MODULE
        and path.relative_to(ROOT) != _AMBER_TRADE_WITNESS_MODULE
        and path.relative_to(ROOT) != _EV_MODE_DEMAND
        and path.relative_to(ROOT) != _COOLING_MODULE
        and path.relative_to(ROOT) != _ENABLED_TRANSITION_MODULE
    )
    assert _is_reviewed_enabled_transition((ROOT / _ENABLED_TRANSITION_MODULE).read_text(encoding='utf-8'))
    assert (ROOT / _COOLING_MODULE).read_text(encoding='utf-8') == _git_show(
        '769b7ee01628d6a57e3522d360baa3dea4f1dd1a', _COOLING_MODULE,
    )
    assert _read_existing_surface(_COOLING_MODULE) == _git_show(_COOLING_REVIEWED, _COOLING_MODULE)

    assert _is_reviewed_2096_source((ROOT / _EV_MODE_DEMAND).read_text(encoding='utf-8'), _EV_MODE_DEMAND)
    assert restored_files == baseline_files
    previous_run_module = _git("show", f"{_ECONOMIC_MODE_REVISION_BASE}:{_PLANNING_RUN_MODULE.as_posix()}")
    assert hashlib.sha256(previous_run_module.encode("utf-8")).hexdigest() == _PLANNING_RUN_SHA256
    assert _economic_mode_revision_diff_is_allowlisted(
        (ROOT / _PLANNING_RUN_MODULE).read_text(encoding="utf-8"), _PLANNING_RUN_MODULE,
    )
    assert hashlib.sha256((ROOT / _AMBER_TRADE_WITNESS_MODULE).read_bytes()).hexdigest() == _AMBER_TRADE_WITNESS_SHA256
    assert hashlib.sha256(
        (ROOT / _AMBER_FORECAST_CONFIDENCE_MODULE).read_bytes()
    ).hexdigest() == _AMBER_FORECAST_CONFIDENCE_SHA256
    assert hashlib.sha256(
        (ROOT / _BOUNDED_ACCOUNTING_STORE_MODULE).read_bytes()
    ).hexdigest() == _BOUNDED_ACCOUNTING_STORE_SHA256
    assert hashlib.sha256((ROOT / _EXPORT_BUYBACK_MODULE).read_bytes()).hexdigest() == _EXPORT_BUYBACK_SHA256
    for module, digest in _HISTORICAL_EV_MODULES.items():
        if module == _TRIP_ADVICE_HISTORY_RECORDER:
            assert _trip_advice_history_diff_is_allowlisted((ROOT / module).read_text(encoding="utf-8"))
        else:
            assert hashlib.sha256((ROOT / module).read_bytes()).hexdigest() == digest
    current_return = (ROOT / _EV_RETURN_MODULE).read_text(encoding="utf-8")
    assert hashlib.sha256(_before_home_tonight(current_return).encode()).hexdigest() == _EV_RETURN_SHA256
    assert hashlib.sha256((ROOT / _EV_RETURN_PROMPT_MODULE).read_bytes()).hexdigest() == _EV_RETURN_PROMPT_SHA256
    for module, digest in _SOLAR_SITE_MODULES.items():
        current = (ROOT / module).read_text(encoding='utf-8')
        assert hashlib.sha256(_before_background_forecast(current, module).encode('utf-8')).hexdigest() == digest
    assert hashlib.sha256((ROOT / OPTIMIZATION / "solar_site_model_data.json").read_bytes()).hexdigest() == _SOLAR_SITE_MODEL_DATA_SHA256
    for relative_name in baseline_files:
        relative_path = Path(relative_name)
        actual = _read_existing_surface(relative_path).replace(
            "\r\n", "\n"
        )
        expected = (
            _expected_optimizer_coordinator_source()
            if relative_path == COORDINATOR
            else _expected_battery_optimizer_source()
            if relative_path == BATTERY_OPTIMIZER
            else _git_show(BASELINE_COMMIT, relative_path)
        )
        if relative_path == COORDINATOR:
            source = _git_show(_NEGATIVE_IMPORT_SOLAR_SOURCE, COORDINATOR)
            assert _amber_coordinator_diff_is_allowlisted(expected, source)
            assert _negative_import_solar_diff_is_allowlisted(
                _git_show(_MANAGED_EV_HEADROOM_SOURCE, COORDINATOR)
            )
            assert _managed_ev_headroom_diff_is_allowlisted(
                _git_show(_TOTAL_GRID_IMPORT_SOURCE, COORDINATOR)
            )
            assert _total_grid_import_diff_is_allowlisted(
                _git_show(_EV_PLAN_TOGGLE_SOURCE, COORDINATOR)
            )
            assert _ev_plan_toggle_diff_is_allowlisted(
                _git_show(_PROVENANCE_LIFECYCLE_SOURCE, COORDINATOR)
            )
            assert _provenance_lifecycle_diff_is_allowlisted(
                _git_show(_BOUNDED_ACCOUNTING_STORE_SOURCE, COORDINATOR)
            )
            assert _bounded_accounting_store_diff_is_allowlisted(
                _git_show(_STALE_SOC_DEFERRAL_SOURCE, COORDINATOR)
            )
            assert _stale_soc_deferral_diff_is_allowlisted(
                _git_show(_SOLAR_FALLBACK_SOURCE, COORDINATOR)
            )
            assert _solar_fallback_diff_is_allowlisted(
                _git_show(_SOLAR_QUOTA_SOURCE, COORDINATOR)
            )
            assert _solar_quota_diff_is_allowlisted(
                COORDINATOR, _git_show(_PENDING_SOC_SOURCE, COORDINATOR)
            )
            assert _pending_soc_diff_is_allowlisted(
                _git_show(_EV_PRESERVE_SOURCE, COORDINATOR)
            )
            assert _ev_preserve_diff_is_allowlisted(
                _git_show(_AVAILABLE_SOLAR_SOURCE, COORDINATOR)
            )
            assert _available_solar_diff_is_allowlisted(_git_show(_MEASURED_COST_SOURCE, COORDINATOR))
            assert _measured_cost_diff_is_allowlisted(_git_show(_STEPPED_SOC_SOURCE, COORDINATOR))
            assert _stepped_soc_diff_is_allowlisted(_git_show(_IDLE_SOC_SOURCE, COORDINATOR))
            assert _idle_soc_diff_is_allowlisted(_git_show(_REPLAY_SOURCE, COORDINATOR))
            assert _local_replay_diff_is_allowlisted(_git_show(_MICRO_EXPORT_SOURCE, COORDINATOR), COORDINATOR)
            assert _micro_export_diff_is_allowlisted(_git_show(_HISTORICAL_EV_PREDECESSOR, COORDINATOR), COORDINATOR)
            assert _historical_ev_diff_is_allowlisted(_git_show(_SOLAR_HOLD_PREDECESSOR, COORDINATOR), COORDINATOR)
            assert _solar_hold_diff_is_allowlisted(_git_show(_REVIEWED_CYCLE_BASE, COORDINATOR), COORDINATOR)
            assert _reviewed_cycle_diff_is_allowlisted(_git_show(_REVIEWED_MAINTENANCE_BASE, COORDINATOR), COORDINATOR)
            assert _reviewed_maintenance_diff_is_allowlisted(_git_show(_UNIFIED_EV_BASE, COORDINATOR), COORDINATOR)
            assert _unified_ev_diff_is_allowlisted(_git_show(_SHUTDOWN_BASE, COORDINATOR), COORDINATOR)
            assert _shutdown_diff_is_allowlisted(_git_show(_PRICE_PROJECTION_BASE, COORDINATOR), COORDINATOR)
            assert _price_projection_delta_is_allowlisted(_git_show(_EVSE_PLANNING_BASE, COORDINATOR))
            assert _evse_planning_delta_is_allowlisted(
                _git_show(_COST_NEUTRAL_PREFERENCE_BASE, COORDINATOR), COORDINATOR
            )
            assert _cost_neutral_preference_diff_is_allowlisted(
                _git_show(_ECONOMIC_MODE_REVISION_BASE, COORDINATOR), COORDINATOR,
            )
            assert _economic_mode_revision_diff_is_allowlisted(
                _git_show(_OPTIONAL_REPLAN_RECOVERY_BASE, COORDINATOR), COORDINATOR,
            )
            assert _optional_replan_recovery_diff_is_allowlisted(
                _git_show(_CUSTOM_TARIFF_COST_BASE, COORDINATOR), COORDINATOR,
            )
            assert _custom_tariff_cost_diff_is_allowlisted(_git_show(_COMMAND_FAILURE_BASE, COORDINATOR))
            assert _coordinator_followups_are_allowlisted(actual)
        elif relative_path == BATTERY_OPTIMIZER:
            # Preserve proof that e3c17217 itself contains only the earlier,
            # reviewed solar-refill and reachable-deadline changes before
            # allowing the exact projected-mode candidate delta.
            assert _cost_neutral_reachable_deadline_diff_is_allowlisted(
                expected,
                _git_show(_PROJECTED_MODE_ALIGNMENT_SOURCE, BATTERY_OPTIMIZER),
            )
            assert _projected_mode_alignment_diff_is_allowlisted(
                _git_show(_NATIVE_SOLAR_CLIPPED_EXPORT_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _native_solar_clipped_export_diff_is_allowlisted(
                _git_show(_DISABLE_IDLE_DEADLINE_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _disable_idle_deadline_diff_is_allowlisted(
                _git_show(_PROTECTED_SOLAR_EXPORT_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _protected_solar_export_diff_is_allowlisted(
                _git_show(_SOLAR_FALLBACK_DISPATCH_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _solar_fallback_dispatch_diff_is_allowlisted(
                _git_show(_EV_SELECTOR_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _ev_selector_diff_is_allowlisted(
                _git_show(_SOLVER_TRACE_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _solver_trace_diff_is_allowlisted(
                _git_show(_BULK_SOLVER_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _bulk_solver_diff_is_allowlisted(
                _git_show(_FALLBACK_EXPORT_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _fallback_export_diff_is_allowlisted(
                _git_show(_BOUNDED_TIME_SOURCE, BATTERY_OPTIMIZER)
            )
            assert _bounded_time_diff_is_allowlisted(_git_show(_REPLAY_SOURCE, BATTERY_OPTIMIZER))
            assert _local_replay_diff_is_allowlisted(_git_show(_MICRO_EXPORT_SOURCE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _micro_export_diff_is_allowlisted(_git_show(_HISTORICAL_EV_PREDECESSOR, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _historical_ev_diff_is_allowlisted(_git_show(_SOLAR_HOLD_PREDECESSOR, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _solar_hold_diff_is_allowlisted(_git_show(_REVIEWED_CYCLE_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _reviewed_cycle_diff_is_allowlisted(_git_show(_REVIEWED_MAINTENANCE_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _reviewed_maintenance_diff_is_allowlisted(_git_show(_UNIFIED_EV_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER)
            assert _unified_ev_diff_is_allowlisted(
                _git_show(_EV_SOLAR_SETTLEMENT_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER
            )
            assert _ev_solar_settlement_diff_is_allowlisted(
                _git_show(_EV_COST_NEUTRAL_CAPACITY_BASE, BATTERY_OPTIMIZER)
            )
            assert _ev_cost_neutral_capacity_diff_is_allowlisted(
                _git_show(_EV_HOUSEHOLD_SOLAR_BASE, BATTERY_OPTIMIZER)
            )
            assert _ev_household_solar_diff_is_allowlisted(
                _git_show(_PROFIT_MAX_JOINT_REFILL_BASE, BATTERY_OPTIMIZER)
            )
            assert _profit_max_joint_refill_diff_is_allowlisted(
                _git_show(_PROFIT_MAX_GREEDY_REFILL_BASE, BATTERY_OPTIMIZER)
            )
            assert _profit_max_greedy_refill_diff_is_allowlisted(
                _git_show(_REFILL_HOME_PROTECTION_BASE, BATTERY_OPTIMIZER)
            )
            assert _refill_home_protection_diff_is_allowlisted(
                _git_show(_NO_IDLE_DEADLINE_RECOVERY_BASE, BATTERY_OPTIMIZER)
            )
            assert _no_idle_deadline_recovery_diff_is_allowlisted(
                _git_show(_COST_NEUTRAL_PREFERENCE_BASE, BATTERY_OPTIMIZER)
            )
            assert _cost_neutral_preference_diff_is_allowlisted(
                _git_show(_ECONOMIC_MODE_REVISION_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER,
            )
            assert _economic_mode_revision_diff_is_allowlisted(
                _git_show(_OPTIONAL_REPLAN_RECOVERY_BASE, BATTERY_OPTIMIZER), BATTERY_OPTIMIZER,
            )
            assert _deadline_without_no_idle_diff_is_allowlisted(_git_show(_RESERVE_CREDIT_BASE, BATTERY_OPTIMIZER))
            assert _reserve_credit_diff_is_allowlisted(_git_show(_DEADLINE_DRIFT_BASE, BATTERY_OPTIMIZER))
            assert _deadline_drift_diff_is_allowlisted(_git_show(_PREMIUM_REFILL_BASE, BATTERY_OPTIMIZER))
            assert _premium_refill_diff_is_allowlisted(_git_show(_COST_NEUTRAL_TIMING_BASE, BATTERY_OPTIMIZER))
            assert _cost_neutral_timing_diff_is_allowlisted(_git_show(_EV_BATTERY_SOURCES_BASE, BATTERY_OPTIMIZER))
            assert _ev_battery_sources_diff_is_allowlisted(_git_show(_EV_HOUSE_IMPORT_BASE, BATTERY_OPTIMIZER))
            assert _ev_house_import_diff_is_allowlisted(_git_show(_EV_GRID_FREE_FLOOR_BASE, BATTERY_OPTIMIZER))
            assert _ev_grid_free_floor_diff_is_allowlisted(actual)
        elif relative_path == OPTIMIZATION / "battery_efficiency.py":
            assert _git_show(_REVIEWED_CYCLE_BASE, relative_path) == expected
            assert _reviewed_cycle_diff_is_allowlisted(_git_show(_REVIEWED_MAINTENANCE_BASE, relative_path), relative_path)
            assert _reviewed_maintenance_diff_is_allowlisted(actual, relative_path)
        elif relative_path in _HISTORICAL_EV_DELTAS:
            assert _git_show(_HISTORICAL_EV_PREDECESSOR, relative_path) == expected
            if relative_path in _UNIFIED_EV_DELTAS:
                assert _historical_ev_diff_is_allowlisted(_git_show(_UNIFIED_EV_BASE, relative_path), relative_path)
                if relative_path in _EVSE_PLANNING_PATHS:
                    assert _unified_ev_diff_is_allowlisted(_git_show(_EVSE_PLANNING_BASE, relative_path), relative_path)
                    assert _evse_planning_delta_is_allowlisted(actual, relative_path)
                elif relative_path == _EV_RETURN_PROJECTION:
                    assert _unified_ev_diff_is_allowlisted(_git_show(_EV_RETURN_BASE, relative_path), relative_path)
                    assert _ev_return_projection_diff_is_allowlisted(actual)
                else:
                    assert _unified_ev_diff_is_allowlisted(actual, relative_path)
            else:
                assert _historical_ev_diff_is_allowlisted(actual, relative_path)
        elif relative_path == SOLAR_EXPORT:
            previous = _git_show(_SOLAR_HOLD_RECOVERY_BASE, SOLAR_EXPORT)
            diff = "\n".join(difflib.unified_diff(
                expected.splitlines(), previous.splitlines(),
                fromfile="baseline", tofile="solar_export", lineterm="",
            ))
            assert hashlib.sha256(diff.encode("utf-8")).hexdigest() == (
                "284d3b4c0e64ff83d66965f0901750d4503e3c4b707719bd83ae0b94f91d21d7"
            )
            assert _solar_hold_recovery_diff_is_allowlisted(_git_show(_ECONOMIC_MODE_REVISION_BASE, SOLAR_EXPORT))
            assert _economic_mode_revision_diff_is_allowlisted(actual, SOLAR_EXPORT)
        elif relative_path == COST_NEUTRAL:
            assert _final_solar_credit_diff_is_allowlisted(actual)
        elif relative_path == LOAD_ESTIMATOR:
            assert _solar_quota_diff_is_allowlisted(
                LOAD_ESTIMATOR, _git_show(_SOLCAST_EXECUTOR_SOURCE, LOAD_ESTIMATOR)
            )
            assert _solcast_executor_diff_is_allowlisted(actual)
        elif relative_path == OPTIMIZATION / "executor.py":
            assert _git_show(_SHUTDOWN_BASE, relative_path) == expected
            assert _shutdown_diff_is_allowlisted(actual, relative_path)
        elif relative_path == OPTIMIZATION / "battery_controller.py":
            assert _battery_failure_diff_is_allowlisted(actual, expected)
        else:
            assert _before_pre_grid_hold_ports(actual, relative_path) == expected


def test_stepped_soc_allowlist_rejects_unreviewed_change():
    actual = _git_show(_UNIFIED_EV_BASE, COORDINATOR)
    predecessor = _git_show(_IDLE_SOC_SOURCE, COORDINATOR)
    assert _stepped_soc_diff_is_allowlisted(predecessor)
    assert not _stepped_soc_diff_is_allowlisted(predecessor + "\n# unreviewed change\n")
    idle_candidate = _git_show(_REPLAY_SOURCE, COORDINATOR)
    assert _idle_soc_diff_is_allowlisted(idle_candidate)
    assert not _idle_soc_diff_is_allowlisted(idle_candidate + "\n# unreviewed change\n")
    assert not _idle_soc_diff_is_allowlisted(idle_candidate.replace(
        'charge_run["cost"] += grid_cost', 'charge_run["cost"] += 0', 1))
    coordinator_base = _git_show(_MICRO_EXPORT_SOURCE, COORDINATOR)
    assert _local_replay_diff_is_allowlisted(coordinator_base, COORDINATOR)
    assert not _local_replay_diff_is_allowlisted(coordinator_base + "\n# unreviewed change\n", COORDINATOR)
    prior = _git_show(_HISTORICAL_EV_PREDECESSOR, COORDINATOR)
    assert _micro_export_diff_is_allowlisted(prior, COORDINATOR)
    assert not _micro_export_diff_is_allowlisted(prior + "\n# unreviewed change\n", COORDINATOR)
    historical = _git_show(_SOLAR_HOLD_PREDECESSOR, COORDINATOR)
    assert _historical_ev_diff_is_allowlisted(historical, COORDINATOR)
    assert not _historical_ev_diff_is_allowlisted(historical + "\n# unreviewed change\n", COORDINATOR)
    published_coordinator = _git_show(_REVIEWED_CYCLE_BASE, COORDINATOR)
    assert _solar_hold_diff_is_allowlisted(published_coordinator, COORDINATOR)
    assert not _solar_hold_diff_is_allowlisted(published_coordinator + "\n# unreviewed change\n", COORDINATOR)
    assert not _solar_hold_diff_is_allowlisted(published_coordinator.replace("clipped_funding_slots.add(future_idx)", "pass", 1), COORDINATOR)
    published_coordinator = _git_show(_REVIEWED_MAINTENANCE_BASE, COORDINATOR)
    assert _reviewed_cycle_diff_is_allowlisted(published_coordinator, COORDINATOR)
    assert not _reviewed_cycle_diff_is_allowlisted(published_coordinator + "\n# unreviewed change\n", COORDINATOR)
    assert _reviewed_maintenance_diff_is_allowlisted(actual, COORDINATOR)
    assert not _reviewed_maintenance_diff_is_allowlisted(actual + "\n# unreviewed change\n", COORDINATOR)
    optimizer = _read_existing_surface(BATTERY_OPTIMIZER)
    optimizer_base = _git_show(_MICRO_EXPORT_SOURCE, BATTERY_OPTIMIZER)
    assert _local_replay_diff_is_allowlisted(optimizer_base, BATTERY_OPTIMIZER)
    assert not _local_replay_diff_is_allowlisted(optimizer_base.replace(
        "@capture_attempt", "@other_capture", 1), BATTERY_OPTIMIZER)
    prior_optimizer = _git_show(_HISTORICAL_EV_PREDECESSOR, BATTERY_OPTIMIZER)
    assert _micro_export_diff_is_allowlisted(prior_optimizer, BATTERY_OPTIMIZER)
    assert not _micro_export_diff_is_allowlisted(prior_optimizer.replace(
        "@capture_attempt", "@other_capture", 1), BATTERY_OPTIMIZER)
    historical_optimizer = _git_show(_SOLAR_HOLD_PREDECESSOR, BATTERY_OPTIMIZER)
    assert _historical_ev_diff_is_allowlisted(historical_optimizer, BATTERY_OPTIMIZER)
    assert not _historical_ev_diff_is_allowlisted(historical_optimizer.replace(
        "@capture_attempt", "@other_capture", 1), BATTERY_OPTIMIZER)
    published_optimizer = _git_show(_REVIEWED_CYCLE_BASE, BATTERY_OPTIMIZER)
    assert _solar_hold_diff_is_allowlisted(published_optimizer, BATTERY_OPTIMIZER)
    assert not _solar_hold_diff_is_allowlisted(published_optimizer.replace(
        "action_reason = FUTURE_HOME_USE_HOLD_REASON", "action_reason = None", 1), BATTERY_OPTIMIZER)
    for path in _REVIEWED_CYCLE_DELTAS:
        published = _git_show(_REVIEWED_MAINTENANCE_BASE, path)
        assert _reviewed_cycle_diff_is_allowlisted(published, path)
        assert not _reviewed_cycle_diff_is_allowlisted(published + "\n# unreviewed change\n", path)
        source = _git_show(_UNIFIED_EV_BASE, path) if path in _UNIFIED_EV_DELTAS else _read_existing_surface(path)
        assert _reviewed_maintenance_diff_is_allowlisted(source, path)
        assert not _reviewed_maintenance_diff_is_allowlisted(source + "\n# unreviewed change\n", path)
    for path in (OPTIMIZATION / "ev_load_plan.py", OPTIMIZATION / "price_level_projection.py"):
        source = _git_show(_UNIFIED_EV_BASE, path)
        assert _historical_ev_diff_is_allowlisted(source, path)
        assert not _historical_ev_diff_is_allowlisted(source + "\n# unreviewed change\n", path)


def test_unified_ev_allowlist_rejects_unreviewed_changes():
    for path in _UNIFIED_EV_DELTAS:
        source = (_git_show(_SHUTDOWN_BASE, path) if path == COORDINATOR
                  else _git_show(_EV_SOLAR_SETTLEMENT_BASE, path) if path == BATTERY_OPTIMIZER
                  else _git_show(_EVSE_PLANNING_BASE, path) if path in _EVSE_PLANNING_PATHS
                  else _git_show(_EV_RETURN_BASE, path) if path == _EV_RETURN_PROJECTION
                  else _read_existing_surface(path))
        assert _unified_ev_diff_is_allowlisted(source, path)
        assert not _unified_ev_diff_is_allowlisted(source + "\n# unreviewed change\n", path)


def test_ev_return_projection_rejects_ev_load_before_expected_arrival():
    source = (ROOT / _EV_RETURN_PROJECTION).read_text(encoding="utf-8")
    assert _ev_return_projection_diff_is_allowlisted(source)
    guard = "if arrival is not None and start < arrival.arrival:"
    assert source.count(guard) == 1
    assert not _ev_return_projection_diff_is_allowlisted(source.replace(guard, "if False:", 1))


def test_ev_solar_settlement_allowlist_rejects_unreviewed_changes():
    source = _git_show(_EV_COST_NEUTRAL_CAPACITY_BASE, BATTERY_OPTIMIZER)
    assert _ev_solar_settlement_diff_is_allowlisted(source)
    for old, new in (
        ("and not p_ev_allow_solar[vehicle][t]:", ":"),
        ("grid_reallocation_allowed if within_import_limit else None", "grid_reallocation_allowed"),
    ):
        assert old in source
        assert not _ev_solar_settlement_diff_is_allowlisted(source.replace(old, new, 1))


def test_ev_cost_neutral_capacity_allowlist_rejects_permission_and_budget_mutations():
    source = _git_show(_EV_HOUSEHOLD_SOLAR_BASE, BATTERY_OPTIMIZER)
    assert _ev_cost_neutral_capacity_diff_is_allowlisted(source)
    for old, new in (
        ('target if can_add_grid else incumbent["grid"]', 'target'),
        ("and battery_grid_charge_allowed[slot]", "and True"),
        ("and total_ev_kw <= solar_for_ev + budgets[\"grid\"] + EV_SOURCE_ROUNDING_TOLERANCE_KW", "and True"),
        ("min(grid_for_ev, max(0.0, max_grid_import_kw - grid_to_house - grid_to_battery))", "grid_for_ev"),
    ):
        assert old in source
        assert not _ev_cost_neutral_capacity_diff_is_allowlisted(source.replace(old, new, 1))


def test_ev_household_solar_allowlist_rejects_unreviewed_budget_changes():
    source = _git_show(_PROFIT_MAX_JOINT_REFILL_BASE, BATTERY_OPTIMIZER)
    assert _ev_household_solar_diff_is_allowlisted(source)
    old = 'b_ub.append(max(0.0, p_solar[t] - p_load[t]))\n\n                A_ub[len(b_ub), grid_charge_var(t)]'
    assert source.count(old) == 1
    assert not _ev_household_solar_diff_is_allowlisted(source.replace(old, old.replace(' - p_load[t]', ''), 1))


def test_profit_max_joint_refill_allowlist_rejects_eligibility_and_budget_mutations():
    source = _git_show(_PROFIT_MAX_GREEDY_REFILL_BASE, BATTERY_OPTIMIZER)
    assert _profit_max_joint_refill_diff_is_allowlisted(source)
    for old, new in (
        ("if self.terminal_weight == 0.3 and acquisition_cost_kwh > 0:", "if acquisition_cost_kwh > 0:"),
        ("if grid_cost < limit:", "if grid_cost <= limit:"),
        ("b_ub.append(max(0.0, p_solar[t] - p_load[t]) * conversion)", "b_ub.append(p_solar[t] * conversion)"),
    ):
        assert source.count(old) == 1
        assert not _profit_max_joint_refill_diff_is_allowlisted(source.replace(old, new, 1))


def test_profit_max_greedy_refill_allowlist_rejects_permission_and_floor_mutations():
    source = _git_show(_REFILL_HOME_PROTECTION_BASE, BATTERY_OPTIMIZER)
    assert _profit_max_greedy_refill_diff_is_allowlisted(source)
    for old, new in (
        ("if profit_max_pair and (not refill_valid_slots[recharge_idx]", "if profit_max_pair and (False"),
        ("discharge_floor = max(discharge_floor, _future_export_protection_floor(t))", "discharge_floor = 0"),
    ):
        assert source.count(old) == 1
        assert not _profit_max_greedy_refill_diff_is_allowlisted(source.replace(old, new, 1))


def test_refill_home_protection_rejects_unreviewed_valuable_load_changes():
    source = _git_show(_NO_IDLE_DEADLINE_RECOVERY_BASE, BATTERY_OPTIMIZER)
    assert _refill_home_protection_diff_is_allowlisted(source)
    old = "remaining_output_kwh = min(remaining_output_kwh, home_margin_kwh)"
    assert source.count(old) == 1
    assert not _refill_home_protection_diff_is_allowlisted(source.replace(old, "pass", 1))


def test_no_idle_deadline_recovery_rejects_unreviewed_revalidation_changes():
    source = _git_show(_COST_NEUTRAL_PREFERENCE_BASE, BATTERY_OPTIMIZER)
    assert _no_idle_deadline_recovery_diff_is_allowlisted(source)
    for old, new in (
        ('and result.lp_stats.get("status") == int(highspy.HighsModelStatus.kInfeasible)', "and True"),
        ("pre_window_effective_target = min(pre_window_effective_target, projected_deadline_soc_limit)",
         "pre_window_effective_target = 0.0"),
    ):
        assert source.count(old) == 1
        assert not _no_idle_deadline_recovery_diff_is_allowlisted(source.replace(old, new, 1))


def test_cost_neutral_preference_budget_rejects_unreviewed_scope_changes():
    for path, old, new in (
        (BATTERY_OPTIMIZER, "if cost_neutral_free_charge_tiebreak and work is not None", "if work is not None"),
        (COORDINATOR, "planning_run.solve,\n                            self._optimizer.optimize,", "self._optimizer.optimize,"),
    ):
        source = _git_show(_ECONOMIC_MODE_REVISION_BASE, path)
        assert _cost_neutral_preference_diff_is_allowlisted(source, path)
        assert source.count(old) == 1
        assert not _cost_neutral_preference_diff_is_allowlisted(source.replace(old, new, 1), path)


def test_economic_mode_revision_rejects_unreviewed_adoption_or_write_changes():
    for path, old, new in (
        (COORDINATOR, "planning_run.check_current()\n            provenance =", "provenance ="),
        (SOLAR_EXPORT, "raise _HoldWriteSuperseded\n                return", "pass\n                return"),
        (_PLANNING_RUN_MODULE, "result = await asyncio.shield(worker)", "result = await worker"),
    ):
        source = _git_show(_OPTIONAL_REPLAN_RECOVERY_BASE, path)
        assert _economic_mode_revision_diff_is_allowlisted(source, path)
        assert source.count(old) == 1
        assert not _economic_mode_revision_diff_is_allowlisted(source.replace(old, new, 1), path)


def test_optional_replan_recovery_rejects_unreviewed_executability_changes():
    for path, old, new in (
        (COORDINATOR, "and result.modeled_backup_reserve == self._config.backup_reserve", "and True"),
        (BATTERY_OPTIMIZER, 'or reconciled.solver_used != "highs"', "or False"),
    ):
        source = _read_existing_surface(path)
        if path == BATTERY_OPTIMIZER:
            continuity = _ev_grid_free_floor_diff_is_allowlisted
        else:
            continuity = _coordinator_followups_are_allowlisted
        assert continuity(source)
        assert source.count(old) == 1
        assert not continuity(source.replace(old, new, 1))


def test_deadline_without_no_idle_rejects_unreviewed_retry_mutation():
    source = _git_show(_RESERVE_CREDIT_BASE, BATTERY_OPTIMIZER)
    assert _deadline_without_no_idle_diff_is_allowlisted(source)
    old = 'and result.lp_stats.get("status") == int(highspy.HighsModelStatus.kInfeasible)'
    assert source.count(old) == 1
    assert not _deadline_without_no_idle_diff_is_allowlisted(source.replace(old, "and True", 1))


def test_ev_battery_sources_allowlist_rejects_floor_and_permission_mutations():
    source = _git_show(_EV_HOUSE_IMPORT_BASE, BATTERY_OPTIMIZER)
    assert _ev_battery_sources_diff_is_allowlisted(source)
    for old, new in (
        ("and action.soc > floor + 1e-6", "and True"),
        ("max(floor, previous_floor)", "min(floor, previous_floor)"),
    ):
        assert source.count(old) == 1
        assert not _ev_battery_sources_diff_is_allowlisted(source.replace(old, new, 1))


def test_ev_house_import_allowlist_rejects_double_counting():
    source = _git_show(_EV_GRID_FREE_FLOOR_BASE, BATTERY_OPTIMIZER)
    assert _ev_house_import_diff_is_allowlisted(source)
    old = "grid_import - house_grid_kw - grid_to_battery"
    assert source.count(old) == 1
    assert not _ev_house_import_diff_is_allowlisted(source.replace(old, "grid_import", 1))


def test_ev_grid_free_floor_allowlist_rejects_refill_and_household_projection_mutations():
    source = _read_existing_surface(BATTERY_OPTIMIZER)
    assert _ev_grid_free_floor_diff_is_allowlisted(source)
    for old, new in (
        ("A_ub[row, grid_charge_var(earlier)] = grid_charge_hours[earlier]", "pass"),
        ("physical_discharge_w - max(0.0, ev_battery_w)", "physical_discharge_w - float(action.ev_charge_w or 0.0)"),
    ):
        assert source.count(old) == 1
        assert not _ev_grid_free_floor_diff_is_allowlisted(source.replace(old, new, 1))


def test_reserve_credit_allowlist_rejects_unreviewed_quota_and_export_mutations():
    source = _git_show(_DEADLINE_DRIFT_BASE, BATTERY_OPTIMIZER)
    assert _reserve_credit_diff_is_allowlisted(source)
    for old, new in (
        ("charge_kw += credited_charge_kw[idx]", "charge_kw = self.max_charge_kw"),
        ("and reachable_soc >= slot_export_floor - 1e-6", "and True"),
    ):
        assert source.count(old) == 1
        assert not _reserve_credit_diff_is_allowlisted(source.replace(old, new, 1))


def test_deadline_drift_allowlist_rejects_unverified_retention():
    source = _git_show(_PREMIUM_REFILL_BASE, BATTERY_OPTIMIZER)
    assert _deadline_drift_diff_is_allowlisted(source)
    old = "and self._verify_retained_deadline_plan(retained, solar, load)"
    assert source.count(old) == 1
    assert not _deadline_drift_diff_is_allowlisted(source.replace(old, "and True", 1))


def test_premium_refill_allowlist_rejects_uncredited_or_future_refill():
    source = _git_show(_COST_NEUTRAL_TIMING_BASE, BATTERY_OPTIMIZER)
    assert _premium_refill_diff_is_allowlisted(source)
    for old, new in (
        ('refill_pairs.append((t, prior, "rebate"))', 'refill_pairs.append((t, prior, "grid"))'),
        ("if prior >= t:", "if False:"),
    ):
        assert source.count(old) == 1
        assert not _premium_refill_diff_is_allowlisted(source.replace(old, new, 1))


def test_cost_neutral_timing_allowlist_rejects_broader_gap_or_early_coarsening():
    source = _git_show(_EV_BATTERY_SOURCES_BASE, BATTERY_OPTIMIZER)
    assert _cost_neutral_timing_diff_is_allowlisted(source)
    for old, new in (
        ("if cost_neutral_active and not ev_source_tracking_requested else {}", "if cost_neutral_active else {}"),
        ("or cost_neutral_day_ids[idx] == cost_neutral_current_day", "or False"),
    ):
        assert source.count(old) == 1
        assert not _cost_neutral_timing_diff_is_allowlisted(source.replace(old, new, 1))


def test_custom_tariff_cost_allowlist_rejects_first_rate_mutation():
    source = _git_show(_COMMAND_FAILURE_BASE, COORDINATOR)
    assert _custom_tariff_cost_diff_is_allowlisted(source)
    old = "self._current_import_price_for_action(settlement_import, now)"
    assert source.count(old) == 1
    assert not _custom_tariff_cost_diff_is_allowlisted(source.replace(old, "settlement_import[0]", 1))


def test_command_failure_allowlist_rejects_raw_error_and_out_of_slot_failure():
    source = _git_show(_COORDINATOR_FOLLOWUP_DELTAS[0][0], COORDINATOR)
    assert _command_failure_diff_is_allowlisted(source)
    for old, new in (
        ('else "Battery command was not confirmed."', 'else failure.get("message")'),
        ("action.timestamp.timestamp() <= at <= dt_util.now().timestamp()", "True"),
    ):
        assert source.count(old) == 1
        assert not _command_failure_diff_is_allowlisted(source.replace(old, new, 1))


def test_coordinator_followups_reject_mutated_smart_solar_or_tariff_authority():
    source = _read_existing_surface(COORDINATOR)
    assert _coordinator_followups_are_allowlisted(source)
    for old, new in (
        ("not plan.forecast_only and plan.vehicle_id == selected_shared_profile", "True"),
        ("pv / 1000, house / 1000, solar_surplus_config,", "pv / 1000, 0.0, solar_surplus_config,"),
        ("priced_mask[pos] = True", "priced_mask[:] = [True] * len(priced_mask)"),
        ("forecast_only=forecast_only,", "forecast_only=False,"),
        ("ev_return_previews[vehicle_id] = intent", "plans.append(intent)"),
        ('or generation != saved_generation', 'or False'),
        ("and not _charges_battery(actions[idx])", "and True"),
        ("self._effective_runtime_action(action.action, action.timestamp)", "action.action"),
    ):
        assert old in source
        assert not _coordinator_followups_are_allowlisted(source.replace(old, new, 1))


def test_battery_failure_allowlist_rejects_acceptance_and_raw_error_mutations():
    path = OPTIMIZATION / "battery_controller.py"
    source, expected = _read_existing_surface(path), _git_show(BASELINE_COMMIT, path)
    assert _battery_failure_diff_is_allowlisted(source, expected)
    for old, new in (
        ('self._record_force_result("force_charge", e)\n            return False',
         'self._record_force_result("force_charge", e)\n            return True'),
        ("command, reason, time.time(), time.monotonic()", "command, str(error), time.time(), time.monotonic()"),
    ):
        assert source.count(old) == 1
        assert not _battery_failure_diff_is_allowlisted(source.replace(old, new, 1), expected)


def test_solar_hold_recovery_allowlist_rejects_ownership_mutation():
    source = _git_show(_ECONOMIC_MODE_REVISION_BASE, SOLAR_EXPORT)
    assert _solar_hold_recovery_diff_is_allowlisted(source)
    owner_check = ' or self._state.get("owner_id") != owner_id'
    assert owner_check in source
    assert not _solar_hold_recovery_diff_is_allowlisted(source.replace(owner_check, "", 1))


def test_shutdown_allowlist_rejects_unreviewed_changes():
    for path in _SHUTDOWN_DELTAS:
        source = (_git_show(_PRICE_PROJECTION_BASE, path) if path == COORDINATOR
                  else _read_existing_surface(path))
        assert _shutdown_diff_is_allowlisted(source, path)
        assert not _shutdown_diff_is_allowlisted(source + "\n# unreviewed change\n", path)


def test_price_projection_allowlist_rejects_unreviewed_changes():
    source = _git_show(_EVSE_PLANNING_BASE, COORDINATOR)
    assert _price_projection_delta_is_allowlisted(source)
    assert not _price_projection_delta_is_allowlisted(source + "\n# unreviewed change\n")
    for path in _EVSE_PLANNING_PATHS:
        current = (_git_show(_COST_NEUTRAL_PREFERENCE_BASE, path) if path == COORDINATOR
                   else _read_existing_surface(path))
        assert _evse_planning_delta_is_allowlisted(current, path)
        assert not _evse_planning_delta_is_allowlisted(current + "\n# unreviewed change\n", path)
    coordinator = _git_show(_COST_NEUTRAL_PREFERENCE_BASE, COORDINATOR)
    assert not _evse_planning_delta_is_allowlisted(
        coordinator.replace('and not solar_enabled:', ':', 1), COORDINATOR)
    assert not _evse_planning_delta_is_allowlisted(
        coordinator.replace('priority_getter(pricing_weekday)', 'priority_getter(local_weekday)', 1), COORDINATOR)
    assert not _evse_planning_delta_is_allowlisted(
        coordinator.replace('max_price_getter(pricing_weekday)', 'max_price_getter(local_weekday)', 1), COORDINATOR)
    ev_plan = _read_existing_surface(_EVSE_PLANNING_PATHS[1])
    assert not _evse_planning_delta_is_allowlisted(
        ev_plan.replace('min(configured_kw, physical_kw)', 'configured_kw', 1), _EVSE_PLANNING_PATHS[1])


def test_amber_optimizer_allowlist_rejects_an_unreviewed_coordinator_change():
    """The exception is exact; a nearby optimizer edit must fail closed."""
    expected = _expected_optimizer_coordinator_source()
    actual = _git_show(_NEGATIVE_IMPORT_SOLAR_SOURCE, COORDINATOR)

    assert _amber_coordinator_diff_is_allowlisted(expected, actual)
    assert not _amber_coordinator_diff_is_allowlisted(
        expected,
        actual.replace(
            "return protected\n\n    def _provider_priced_reference_prices",
            "return protected\n        # unreviewed optimizer change\n\n    def _provider_priced_reference_prices",
            1,
        ),
    )


def test_negative_import_solar_allowlist_rejects_a_nearby_policy_mutation():
    """The 24fcc7d/d54e87e6 allowance is exact and fails closed."""
    actual = _read_existing_surface(COORDINATOR).replace(
        "\r\n", "\n"
    )
    prior = _git_show(_MANAGED_EV_HEADROOM_SOURCE, COORDINATOR)

    assert _negative_import_solar_diff_is_allowlisted(prior)
    headroom = _git_show(_TOTAL_GRID_IMPORT_SOURCE, COORDINATOR)
    assert _managed_ev_headroom_diff_is_allowlisted(headroom)
    assert not _managed_ev_headroom_diff_is_allowlisted(
        headroom.replace("- load_w - ev_w + solar_w", "- load_w + solar_w", 1)
    )
    assert _total_grid_import_diff_is_allowlisted(
        _git_show(_EV_PLAN_TOGGLE_SOURCE, COORDINATOR)
    )
    assert _ev_plan_toggle_diff_is_allowlisted(
        _git_show(_PROVENANCE_LIFECYCLE_SOURCE, COORDINATOR)
    )
    assert _provenance_lifecycle_diff_is_allowlisted(
        _git_show(_BOUNDED_ACCOUNTING_STORE_SOURCE, COORDINATOR)
    )
    assert _bounded_accounting_store_diff_is_allowlisted(
        _git_show(_STALE_SOC_DEFERRAL_SOURCE, COORDINATOR)
    )
    assert _stale_soc_deferral_diff_is_allowlisted(
        _git_show(_SOLAR_FALLBACK_SOURCE, COORDINATOR)
    )
    assert _solar_fallback_diff_is_allowlisted(
        _git_show(_SOLAR_QUOTA_SOURCE, COORDINATOR)
    )
    assert _solar_quota_diff_is_allowlisted(
        COORDINATOR, _git_show(_PENDING_SOC_SOURCE, COORDINATOR)
    )
    pending = _git_show(_EV_PRESERVE_SOURCE, COORDINATOR)
    assert _pending_soc_diff_is_allowlisted(pending)
    assert not _pending_soc_diff_is_allowlisted(
        pending.replace('reason in ("measured_interval", "optimizer_run")',
                       'reason == "measured_interval"', 1)
    )
    assert not _pending_soc_diff_is_allowlisted(
        pending.replace('or solar_export > 1e-9', '', 1)
    )
    ev_preserve = _git_show(_AVAILABLE_SOLAR_SOURCE, COORDINATOR)
    assert _ev_preserve_diff_is_allowlisted(ev_preserve)
    retry_call = 'await self._release_scheduled_ev_no_discharge_mode("optimizer disabled retry")'
    assert retry_call in ev_preserve
    assert not _ev_preserve_diff_is_allowlisted(ev_preserve.replace(retry_call, 'pass', 1))
    assert not _ev_preserve_diff_is_allowlisted(
        ev_preserve.replace('execution_trigger="ev_preservation"',
                       'execution_trigger="other"', 1)
    )
    assert not _ev_preserve_diff_is_allowlisted(
        ev_preserve.replace('if not getattr(self, "_ev_preserve_refresh_executing", False):',
                       'if True:', 1)
    )
    assert not _ev_preserve_diff_is_allowlisted(
        ev_preserve.replace('self._scheduled_ev_no_discharge_uncertain = True',
                       'self._scheduled_ev_no_discharge_uncertain = False', 1)
    )
    assert not _ev_preserve_diff_is_allowlisted(
        ev_preserve.replace('if active == applied and not (uncertain and not active):',
                       'if active == applied:', 1)
    )
    predecessor = _git_show(_MEASURED_COST_SOURCE, COORDINATOR)
    assert _available_solar_diff_is_allowlisted(predecessor)
    assert not _available_solar_diff_is_allowlisted(predecessor.replace(
        "enabled=bool(production and production.can_project()),", "enabled=True,", 1
    ))
    measured_candidate = _git_show(_STEPPED_SOC_SOURCE, COORDINATOR)
    assert _measured_cost_diff_is_allowlisted(measured_candidate)
    assert not _measured_cost_diff_is_allowlisted(measured_candidate.replace(
        "self._track_actual_cost(force=True)", "self._track_actual_cost(force=False)", 1
    ))
    assert not _measured_cost_diff_is_allowlisted(measured_candidate.replace(
        "self._cost_tracking_stopping = True", "self._cost_tracking_stopping = False", 1
    ))
    assert not _solar_fallback_diff_is_allowlisted(
        _git_show(_SOLAR_QUOTA_SOURCE, COORDINATOR).replace(
            'getattr(self, "_ev_integration_enabled", False)', 'True', 1
        )
    )
    assert not _solar_fallback_diff_is_allowlisted(
        _git_show(_SOLAR_QUOTA_SOURCE, COORDINATOR).replace(
            'self._cost_store = CoalescingStore(', 'self._cost_store = Store(', 1
        )
    )
    assert not _total_grid_import_diff_is_allowlisted(
        _git_show(_EV_PLAN_TOGGLE_SOURCE, COORDINATOR).replace("middle - base", "middle", 1)
    )
    assert not _negative_import_solar_diff_is_allowlisted(
        prior.replace("from ..const import (\n    DOMAIN,", "from ..const import (", 1)
    )
    assert not _negative_import_solar_diff_is_allowlisted(
        prior.replace(
            "enabled=bool(production and production.can_project()),",
            "enabled=True,",
            1,
        )
    )


def test_solar_quota_allowlists_reject_nearby_unreviewed_changes():
    """Both forecast selection and optimizer status stay predecessor-anchored."""
    for path, source, mutation in (
        (COORDINATOR, 'reason == "solcast_quota_exhausted"', 'reason != "solcast_quota_exhausted"'),
        (LOAD_ESTIMATOR, 'return any(quotas)', 'return all(quotas)'),
    ):
        actual = (
            _git_show(_PENDING_SOC_SOURCE, COORDINATOR)
            if path == COORDINATOR
            else _git_show(_SOLCAST_EXECUTOR_SOURCE, LOAD_ESTIMATOR)
        )
        assert _solar_quota_diff_is_allowlisted(path, actual)
        assert source in actual
        assert not _solar_quota_diff_is_allowlisted(path, actual.replace(source, mutation, 1))


def test_solcast_executor_allowlist_rejects_unreviewed_changes():
    actual = (ROOT / LOAD_ESTIMATOR).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert _solcast_executor_diff_is_allowlisted(actual)
    for source, mutation in (
        ('snapshot = [dict(period) for period in cached]', 'snapshot = list(cached)'),
        ('return any(quotas)', 'return all(quotas)'),
        ('getattr(coordinator, "_rate_limited", False) is True', 'False'),
    ):
        assert source in actual
        assert not _solcast_executor_diff_is_allowlisted(actual.replace(source, mutation, 1))


def test_solar_only_refill_allowlist_rejects_a_nearby_predicate_mutation():
    """The solar-refill exception is an exact reviewed source variant."""
    expected = _expected_battery_optimizer_source()
    actual = _git_show(_PROJECTED_MODE_ALIGNMENT_SOURCE, BATTERY_OPTIMIZER)

    assert _cost_neutral_reachable_deadline_diff_is_allowlisted(expected, actual)
    assert not _cost_neutral_reachable_deadline_diff_is_allowlisted(
        expected,
        actual.replace(
            "acquisition_cost_kwh > 0",
            "acquisition_cost_kwh >= 0",
            1,
        ),
    )


def test_cost_neutral_deadline_allowlist_rejects_a_nearby_mode_mutation():
    """The b20bffb2 exception is exact rather than a general optimizer waiver."""
    expected = _expected_battery_optimizer_source()
    actual = _git_show(_PROJECTED_MODE_ALIGNMENT_SOURCE, BATTERY_OPTIMIZER)

    assert _cost_neutral_reachable_deadline_diff_is_allowlisted(expected, actual)
    assert not _cost_neutral_reachable_deadline_diff_is_allowlisted(
        expected,
        actual.replace(
            "b_ub.append(1.0)",
            "b_ub.append(0.0)",
            1,
        ),
    )


def test_projected_mode_alignment_allowlist_rejects_a_nearby_flow_mutation():
    """The 2cc05e2b bridge remains an exact path/symbol-specific allowance."""
    actual = _git_show(_NATIVE_SOLAR_CLIPPED_EXPORT_SOURCE, BATTERY_OPTIMIZER)

    assert _projected_mode_alignment_diff_is_allowlisted(actual)
    assert not _projected_mode_alignment_diff_is_allowlisted(
        actual.replace(
            'if action in ("export", "solar_export"):',
            'if action == "export":',
            1,
        )
    )


def test_native_solar_clipped_export_allowlist_rejects_a_nearby_flow_mutation():
    """The 2a53f413 allowance fails closed outside its exact bounded hunk."""
    actual = _git_show(_DISABLE_IDLE_DEADLINE_SOURCE, BATTERY_OPTIMIZER)

    assert _native_solar_clipped_export_diff_is_allowlisted(actual)
    assert not _native_solar_clipped_export_diff_is_allowlisted(
        actual.replace(
            "native_solar_surplus_kw = max(0.0, solar[t] - load[t])",
            "native_solar_surplus_kw = 0.0",
            1,
        )
    )


def test_disable_idle_deadline_allowlist_rejects_a_nearby_policy_mutation():
    """The 2ff8c9d2 allowance fails closed outside its exact reviewed hunk."""
    actual = _git_show(_PROTECTED_SOLAR_EXPORT_SOURCE, BATTERY_OPTIMIZER)

    assert _disable_idle_deadline_diff_is_allowlisted(actual)
    assert not _disable_idle_deadline_diff_is_allowlisted(
        actual.replace("not disable_idle", "disable_idle", 1)
    )


def test_protected_solar_export_allowlist_rejects_source_mutations():
    """No nearby change to source credit or private priority budget slips in."""
    actual = _git_show(_SOLAR_FALLBACK_DISPATCH_SOURCE, BATTERY_OPTIMIZER)
    assert _protected_solar_export_diff_is_allowlisted(actual)
    for before, after in (
        ("future_stored_energy_var(t)] = -1.0", "future_stored_energy_var(t)] = 0.0"),
        ("initial_solar_output_kwh if t in initial_solar_slots", "0.0 if t in initial_solar_slots"),
    ):
        assert before in actual
        assert not _protected_solar_export_diff_is_allowlisted(actual.replace(before, after, 1))


def test_solar_fallback_dispatch_allowlist_rejects_mutations():
    actual = _git_show(_EV_SELECTOR_SOURCE, BATTERY_OPTIMIZER)
    assert _solar_fallback_dispatch_diff_is_allowlisted(actual)
    for before, after in (
        ("if not solar_only or solar[t] > load[t]", "if not solar_only or solar[t] >= load[t]"),
        ("output_headroom_kwh[future_idx]", "0.0"),
    ):
        assert before in actual
        assert not _solar_fallback_dispatch_diff_is_allowlisted(actual.replace(before, after, 1))


def test_ev_selector_allowlist_rejects_mutations():
    actual = _git_show(_SOLVER_TRACE_SOURCE, BATTERY_OPTIMIZER)
    assert _ev_selector_diff_is_allowlisted(actual)
    before = "cost_neutral_surplus_sign_offset = next_offset"
    assert before in actual
    assert not _ev_selector_diff_is_allowlisted(actual.replace(before, before + " + 1", 1))


def test_solver_trace_allowlist_rejects_mutations():
    actual = _git_show(_BULK_SOLVER_SOURCE, BATTERY_OPTIMIZER)
    assert _solver_trace_diff_is_allowlisted(actual)
    before = 'h.setOptionValue("time_limit", float(time_limit))'
    assert before in actual
    assert not _solver_trace_diff_is_allowlisted(actual.replace(before, before + "  # changed", 1))


def test_bulk_solver_allowlist_rejects_mutations():
    actual = _git_show(_FALLBACK_EXPORT_SOURCE, BATTERY_OPTIMIZER)
    assert _bulk_solver_diff_is_allowlisted(actual)
    before = 'economic_limit = float(result.fun) + 1e-6'
    assert before in actual
    assert not _bulk_solver_diff_is_allowlisted(actual.replace(before, before + ' + 1', 1))


def test_fallback_export_allowlist_rejects_mutations():
    actual = _git_show(_BOUNDED_TIME_SOURCE, BATTERY_OPTIMIZER)
    assert _fallback_export_diff_is_allowlisted(actual)
    before = 'prefer_higher_prices=True,'
    assert before in actual
    assert not _fallback_export_diff_is_allowlisted(actual.replace(before, 'prefer_higher_prices=False,', 1))


def test_bounded_time_allowlist_rejects_mutations():
    actual = _git_show(_REPLAY_SOURCE, BATTERY_OPTIMIZER)
    assert _bounded_time_diff_is_allowlisted(actual)
    before = 'export_eps /= max(1, p_n)'
    assert before in actual
    assert not _bounded_time_diff_is_allowlisted(actual.replace(before, 'export_eps *= max(1, p_n)', 1))


def test_final_solar_credit_allowlist_rejects_a_nearby_policy_mutation():
    actual = (ROOT / COST_NEUTRAL).read_text(encoding="utf-8")
    assert _final_solar_credit_diff_is_allowlisted(actual)
    assert not _final_solar_credit_diff_is_allowlisted(
        actual.replace("nonnegative=False", "nonnegative=True", 1)
    )


def test_dashboard_assets_are_served_from_restored_power_sync_namespace():
    """Existing Lovelace resources must keep their original public URLs."""
    init_source = (COMPONENT / "__init__.py").read_text()
    strategy_source = (COMPONENT / "frontend" / "power-sync-strategy.js").read_text()

    assert (COMPONENT / "frontend" / "power-sync-strategy.js").is_file()
    assert (COMPONENT / "frontend" / "power-sync-energy-flow.js").is_file()
    assert 'StaticPathConfig("/power_sync/frontend", frontend_dir, True)' in init_source
    assert 'hass.http.register_static_path("/power_sync/frontend", frontend_dir, True)' in init_source
    assert '"/power_sync/frontend/power-sync-strategy.js"' in init_source
    assert '"/power_sync/frontend/power-sync-energy-flow.js"' in init_source
    assert "service: 'power_sync.force_charge'" in strategy_source
    assert "service: 'power_sync.force_discharge'" in strategy_source
    assert "powersync_nir" not in init_source
    assert "powersync_nir" not in strategy_source


@pytest.mark.parametrize('path,guard', [
    (COORDINATOR, 'bedroom=self._entry.options.get("cooling_bedroom")'),
    (LOAD_ESTIMATOR, 'watts - circuit[ts]'),
    (LOAD_ESTIMATOR, 'fresh = (previous[0], *fresh[1:])'),
    (_COOLING_MODULE, '26 - base'),
    (_COOLING_MODULE, 'previous["hours"] > k'),
    (_COOLING_MODULE, 'sum(elapsed[issued:])'),
    (_COOLING_MODULE, 'residual[index] + embedded[index] + w'),
])
def test_adaptive_cooling_lineage_rejects_unreviewed_changes(path, guard):
    actual = (ROOT / path).read_text(encoding='utf-8')
    assert _before_regular_cycle_ev_ports(actual, path) == _before_regular_cycle_ev_ports(
        _git_show('79c6b2cd4b2b10c6e6ad6509e8a3ed302e565e63', path), path,
    )
    assert actual.count(guard) == 1
    changed = actual.replace(guard, 'unreviewed', 1)
    assert _before_regular_cycle_ev_ports(changed, path) == changed
