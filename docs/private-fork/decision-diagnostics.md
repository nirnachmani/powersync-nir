# Local decision diagnostics

Decision logging is enabled by default. In PowerSync's integration options, choose **Advanced settings → Decision logging** to turn it on or off. Saving reloads PowerSync. When off, the writer and local diagnostic solver capture are not started; existing logs are left in place and are not pruned until logging is enabled again. Other HA logging and independently enabled developer regression capture are unchanged. The logger records future decisions only; it cannot reconstruct inputs that were not recorded in the past.

## Storage and privacy

Records are local JSON Lines on the configured Home Assistant network share at `/share/NAS_Backup/power_sync_diagnostics/`: `ev-YYYY-MM-DD.jsonl` and `optimizer-YYYY-MM-DD.jsonl`. Files from earlier versions remain under `/config/power_sync_diagnostics/`; they are not moved or deleted. The filename date uses the Home Assistant timezone; timestamps are UTC. Cleanup keeps the current local calendar date and the previous seven dates. Consequently the retained interval varies with the time of day and daylight-saving transitions. Cleanup runs at startup and periodically while idle.

The share must be mounted as `/share/NAS_Backup`; otherwise diagnostics are dropped and a warning is logged, with no fallback to local storage. Network filesystem writes and retention cleanup use a dedicated daemon worker, separate from Home Assistant's shared executor. If NAS I/O stalls, the control path continues and the bounded diagnostics queue can drop records; logging resumes when the share and worker recover. An in-flight network write may complete after a timeout, so a warning does not prove that particular write was absent. A blocked kernel operation cannot be cancelled by Python, but it does not prevent integration unload indefinitely or require spawning further disk workers.

Data can contain energy consumption, price forecasts, charging schedules and battery states. Treat the NAS directory as private. The logger uses explicitly allowed fields, logical profile IDs and an opaque entry alias; it does not deliberately include tokens, VINs or exact location. Records are sent to the configured NAS share, not to a support service.

## Reading records

Use `timestamp_utc`, `session_id`, `sequence` and, when present, `trace_id` to order and correlate records. Sequences are scoped to one writer session. `command_handler_result` describes a function return, not physical confirmation. `stop_observation` and `shared_observation` record later telemetry separately; null or missing is not zero. `reported_state` and `reported_action` are stored software state, not proof of physical effect. `diagnostic_gap`, warnings and counters indicate missing observations; a crash or continuing disk failure can prevent a final gap record from being written.

For a charging stop, follow `smart_schedule_policy`, `price_level_result`, `scheduled_policy` or `solar_rate_decision`, then ownership, `dynamic_stop_requested`, `command_handler_*` and `stop_observation`. A trace ID joins the relevant dynamic stop and its later observation where the pending stop carries one. For a solar-export hold, use `solar_export_budget` and `solar_export_slot`, then the same trace's `solver_capture` and optimizer action records. Funding-capacity arrays are separate estimates for solar and grid; they are not additive promises that both sources can simultaneously fill the battery. `sigenergy_curtailment_*` and `solar_production_state` represent different controls.

Solver captures include `negative_import_pv_slots`. If local diagnostics encounter an unreviewed optimizer input or unsupported value, known inputs and the result are retained where possible, `coverage.complete` is false, and `coverage.unsupported_inputs` names omitted inputs. Raw unsupported values are not recorded. Capture `error_reasons` contains bounded, non-sensitive reason codes and counts; `errors` and `dropped_cycles` show capture failures or omissions. Empty cycles cannot explain a historical solve. Exact replay remains strict and local captures are not source-bound replay artifacts.

### Finding the check that blocked a decision

`decision_check` records name the failed check within the evaluated guard and include only allowlisted operands. A single decision may have a specific inner failure and an outer rejection. Read them in sequence; the outer rejection is not an independent failure. Join EV records to the optimizer via `trigger_plan_trace_id` or `opportunity_generation` when present.

| Symptom | Records to inspect |
| --- | --- |
| A running Smart charge loses its planned cap | `historical_ev_input` records the state change, forecast generation, and whether an existing allocation was retained. A valid SoC-only refresh retains the committed allocation under its existing validity checks. `smart_slot` distinguishes a missing allocation for the published schedule from stale inputs or a forecast-only row. A genuine zero allocation is not a lookup failure. |
| Smart or an opportunity refuses to start or transfer | Follow `smart_slot`, `smart_handover` or `opportunity_grant`, then `positive_ev_write`. Compare the source ceilings, live source budget and paired measurements in `battery_target_decision` rather than inferring permission from the total kW. |
| Solar discovery stops before its timer | Join `solar_trial.discovery_trace_id` to `solar_headroom.trace_id`. `headroom_expired.expiry_trigger` distinguishes the scheduled timer from a non-timer expiry; check the paired sample, protected battery target, sustainable power, or policy rejection before it. |
| Idle zero-export discovery retries or waits | `solar_retry` records the eligibility change, potential-PV windows, measured gap, sustained load drop or visible surplus, and recent physical start count. Join its `discovery_trace_id` to `solar_headroom.trace_id` for the dispatch and closed result. `result_below_minimum` is measured; `result_inconclusive` is not a zero-solar reading. Repeated identical deferrals are not written on every tick. |
| A running Smart charge tries to use solar above its plan | `smart_solar_step` records the one-amp load test, verification against a new paired PV/EV sample, rollback, or telemetry timeout. `attempted` is not a confirmed current write. A measured solar increase need not use a load test if export is already visible. |
| A native EVAC request did not take effect | `evac_write` distinguishes a revoked write, submission, device error, transport exception, and acknowledgment. Acknowledgment still does not establish fresh current readback or charging. |
| A battery plan was discarded or not dispatched | A discard is not a commitment: check `optimizer_plan_discarded` first. For a committed plan, `optimizer_dispatch` can distinguish late-slot timing, demand protection, and absent or worse settled tariff. Passing a late-slot check does not prove a command passed all subsequent protections or reached the battery. |

When changing optimizer inputs, state dependencies or result schema, update the reviewed capture/replay contracts and coverage tests in the same change. The private release gate runs `tests/test_optimizer_replay.py`, including signature and state inventory checks plus a real solver-to-disk diagnostic capture; these checks must pass rather than merely updating a source-diff digest.

## Storage measurement

A 576-slot synthetic solver fixture persisted a single 186,644-byte optimizer record. At an illustrative 288 such captures per day (one every five minutes), that single record type would occupy approximately 53.8 MB per day or 430 MB over eight days, excluding other optimizer and EV events and filesystem overhead. This is arithmetic on one fixture, not a measurement of actual site frequency or growth; extra event-triggered solves could increase it. There is no silent size cap.

## Current limitations

Coverage is aimed at the supported Generic and Sigenergy EVAC paths and the optimizer, but individual records do not include every input, freshness indicator or command/readback across every branch. Not all EV and optimizer events share a cross-stream cycle ID; correlate their timestamps and available trace IDs. Solver capture is not a source-bound replay artifact. File-write failures and queue loss are reported by warnings and gap records when possible; if startup fails or the disk remains unwritable, there may be no file record of that failure. Actual disk growth and impact on the live system have not been measured.
