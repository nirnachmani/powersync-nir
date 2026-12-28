#!/usr/bin/env bash
# Run the immutable optimizer continuity corpus in the project virtualenv.
# This is test-only tooling; it does not deploy or modify Home Assistant.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
cd "$ROOT"

if [[ ! -x "$PYTHON" ]]; then
    printf 'Bootstrapping project test virtual environment with uv.\n'
    uv venv .venv
fi

printf 'Installing pinned optimizer-gate test dependencies into the project virtual environment.\n'
uv pip install --python "$PYTHON" -r requirements-test.txt

if ! "$PYTHON" -c 'import aiohttp; import cryptography; import highspy; import tesla_protocol' >/dev/null 2>&1; then
    printf '%s\n' \
        'Failed to import required optimizer-gate test dependencies (aiohttp, cryptography, highspy, or tesla-protocol).' \
        "Verify the pinned requirements installed into: $PYTHON" >&2
    exit 1
fi

printf 'Verifying pytest is available in the project virtual environment.\n'
if ! "$PYTHON" -m pytest --version; then
    printf '%s\n' \
        'Failed to execute pytest from the project test virtual environment.' \
        "Verify the pinned requirements installed into: $PYTHON" >&2
    exit 1
fi

core_tests=(
    tests/test_auto_apply_reserve_relaxed.py
    tests/test_cost_neutral_optimizer.py
    tests/test_current_export_reserve_decision.py
    tests/test_custom_optimizer_telemetry.py
    tests/test_ev_plan_clock.py
    tests/test_ev_must_reach_solar_top_up.py
    tests/test_money_event_manager_optimizer_gate.py
    tests/test_optimization_enabled_switch.py
    tests/test_optimizer_ev_cooptimization.py
    tests/test_optimizer_ev_load_plan.py
    # Solver changes must keep capture schemas and real diagnostic output aligned.
    tests/test_optimizer_replay.py
    tests/test_optimizer_hardware_floor_alignment.py
    tests/test_optimizer_restore_retry.py
    tests/test_profit_max_charge_hold_capabilities.py
    tests/test_profit_max_solar_export_guard.py
    tests/test_parallel_solar_comparison.py
    tests/test_quota_optimizer_constraints.py
    tests/test_run_optimization_atomicity.py
    tests/test_schedule_soc_export_floor_clamp.py
    tests/test_solar_export_hold.py
    tests/test_time_window_slots_flooring.py
    tests/test_tou_season_boundary_forecast.py
)

printf 'Running optimizer continuity gate: %d core suites plus telemetry, baseline, and runner contracts.\n' "${#core_tests[@]}"
"$PYTHON" -m pytest -q \
    "${core_tests[@]}" \
    tests/test_home_load_telemetry.py \
    tests/test_power_sync_surface_contract.py \
    tests/test_optimizer_regression_runner.py

"$PYTHON" -m pytest -q tests/test_battery_optimizer_export_guard.py \
    -k 'first_pass_can_store_low_fit_surplus or reopens_earlier_command_choices or synthetic_price_tail_does_not_pin_solar_charge'
