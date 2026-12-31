# Local private-architecture inventory

This is a source-maintenance inventory for the private fork. It describes the
current repository only; it is not a deployment or upstream-update procedure.

## EV planning latency and solar AC headroom (fork only)

- A routine poll can wait up to the first three seconds of its slot for a recent shared opportunity to refresh. The resulting joint solve builds fresh inputs. Cached dispatch, user requests and price updates do not wait. An invalidated EV snapshot must not publish or continue to another expensive pass. No percentage deadband or new telemetry timeout applies.
- On four or more available CPUs an optional, standalone Solar Priority plan can try one isolated second pass at the last committed reserve. The manual-baseline calculation still selects the reserve. Require a matching floor, same effective inputs, converged and optimal proof, and the existing publication checks. Never overlap a hold comparison, deadline or Recovery with this prediction. Changed initial solar inventory is immaterial only under the guarded EV plus grid-charge path, where both export-budget consumers exclude it. Keep the current ledger.
- For an attested single Sigenergy hybrid with native EVAC, ordinary running solar-only rates also respect measured AC capacity after other demand. Count physical EV draw once; missing paired evidence cannot raise the rate. Preserve minimum-current grace, bounded hidden-PV trials, separate paid charging and the existing write fences.
- Local diagnostics distinguish a joined poll, supersession, reserve prediction and result, and measured AC ceiling. Preserve the Amber repricing discard reason; do not infer missing historical values.

## Overnight AC forecast (fork only)

- Advanced settings → Weather & solar forecast: `cooling_mode` defaults to `off`. With all three measurement sensors configured, compute both targets even when off. Retained Heat (48 hours) uses decaying prior degree-hours and both overnight halves; Hot Afternoon & Evening uses a stronger joint afternoon/evening response. These are fixed, site-specific fits, not general HVAC control.
- `optimization/cooling.py` uses local November–March days with at least 20 degree-hours above 24°C during 06:30–18:30, afternoon dew point, and issued hourly weather. Hourly observations assume UTC hour boundaries align with local :30. Prepare before 21:30, then use the saved reference through 07:30. Missing required inputs or away mode leave native demand unchanged.
- The first warm-season forecast request from 18:30 to before 21:30 local checks the cooling observations independently of the hourly house cache. Refresh in the background, retry missing final bins on requests at least a minute apart, preserve the paired circuit series and original house timestamp, and reject superseded results. Compare `cooling.observations_as_of` with `snapshot_as_of`; a fresh weather read does not mean a new house fit. The current solve can use a completed read but must never wait on Recorder.
- `LoadEstimator` keeps the native whole-house forecast for fallback and comparison. Project the paired hourly circuit through the original selection, clipping, weighting and adjustment path as an AC floor. Model 2 adds only a missing deficit. On eligible Model 1 nights subtract AC from paired non-EV household history **before** fitting the other loads, without temperature or recent scaling. Combine that residual with the AC floor and any deficit; the total can now fall below native load. No second correction to EV overlays, schedules or inverter dispatch.
- Model 1 adds at most 4 kWh, without raising the target above 26 kWh or reducing an already higher estimate. Both the 16:30–18:30 outdoor mean and the forecast 02:30–07:30 mean must exceed their respective 32°C and 27°C thresholds. From 20:30 use the completed 18:30–20:30 mean and its own fit **instead**, if available.
- From 00:30 through 06:30, refresh on solves for each newly completed hour. Use a separate live circuit series; preserve the original paired history. A fixed fit uses day heat, mean AC since 21:30 and over the last two hours, outdoor mean and change, and optionally the latest bedroom hourly mean and change (`cooling_bedroom`, °C). Re-estimate remaining AC only, bounded between zero and 6 kWh per remaining hour before the native floor. Preserve the 63/37 shape as weights, not a second reserve. Persist the checkpoint and debit elapsed slots across repeated solves. With insufficient data retain the prior checkpoint or evening forecast.
- Preserve `history_diagnostics.cooling` on load forecast sensors. `target_kwh` is the evening estimate; `elapsed_kwh` is planned, `measured_kwh` covers `adaptive_hours` only, and `projected_kwh` includes measured hours, any intervening plan and `remaining_kwh`. `added_kwh` is AC-only, **not** `house_delta_kwh`. In archived plans compare adjusted vs original home watts for the net change. Tests: `test_load_estimator.py`, `test_config_flow_weather_options.py`, `test_power_sync_surface_contract.py`.
- Upstream `3f50a4d1`: while Away Mode is active, estimate each local half-hour against pre-departure household history before smoothing. With a usable occupied baseline, require 12 hours of matched half-hour readings (not timestamp span) and leave unobserved hours at their occupied estimate. Exclude departure-straddling and unfinished buckets from the adjustment. Step the historical forecast on the optimizer's elapsed timeline: repeated local times share the clock profile but remain distinct plan slots, and nonexistent times get no slot. If fewer than seven occupied dates remain, use measured history without multiplying it again. Do not change the after-return filter, background history refresh, normal weather scaling, cooling gate or separate EV allocation.

## Weather history for household load

- Upstream `e3c32278`: the primary weather entity's observed temperatures
  are kept in a private, per-entry Home Assistant store for up to 30 days.
  Use half-hour means and prefer Recorder over the stored value for the same
  slot. The isolated history worker stages the data; only the current refresh
  may save it. Keep the existing nonblocking forecast fallback, primary and
  secondary forecast selection, and separate cooling observations. Do not
  mix weather entities or units, overwrite an unreadable archive, or retain
  this store after deleting its integration entry. Retire the old worker and
  let any started save finish before removing its archive, even if unload
  was deferred.

## Optimizer battery permission edits

- Upstream `58ce9910`: while the optimizer owns a force, enabling Block Battery
  Export or disabling grid charging queues cleanup behind the hardware lock,
  independently of the solver or a cached plan. Recheck ownership and the live
  setting, preserve monitoring and manual controls, and require the existing
  restore service's confirmation before clearing the local force. No extra
  self-use or EV command is sent by the settings task.
- A stale charge row cannot issue or extend a grid force after grid charging is
  disabled. Native solar-only charging stays on the self-use path. Real
  settings changes supersede unfinished solves without cancelling a published
  command or replacing the fork's EV plan-publication fences.

## Solcast startup and quota

- Upstream `31fdba28`: on restart, the built-in direct client can reuse a
  complete same-day forecast for the same endpoint, account, sites and
  estimate type until its original refresh is due. Elapsed periods are not
  republished as remaining solar, and reuse never rewrites the acquisition
  time. In offline startup checks, one- and two-site setups spent zero calls
  instead of one and two respectively. The HA Solcast integration and the
  configured proxy retain precedence and their own cadence. For identical
  two-site rows, cached and live polling deliver the same 5 kWh remaining to
  the optimizer and preserve the 13 kWh full-day total. The local quota counter
  resets at midnight UTC; provider HTTP 429 warnings promise no reset time.

## Reviewed upstream baseline

- The reviewed upstream baseline is `v2.12.1363` /
  `85f99ea62a174cd9153d5ff2ce71023dda2c9a5c`. The `v2.12.1418` tag is
  `d8936f7d`; the reviewed target is post-tag cleanup `e3a2ec1`.
- `upstream-1363-1408-port-manifest.md` is the exhaustive, Git-derived
  classification for that range. It is a review record, not permission to
  cherry-pick or merge upstream production code.
- Any future selected port must preserve the inventory below and pass
  `validate_local_architecture.py` plus `run_private_tests.sh`; an unamended
  relevant no-interaction port preserves its upstream regression without adding
  a private test.

## Smart Optimization switch shutdown

- Upstream `28f93ebf`: turning off the Home Assistant Smart Optimization
  switch now stops the optimizer and attempts its existing battery restore
  before requesting an options reload. This also covers pending optimizer
  cleanup while the entry is still loaded. Monitoring mode, a manual battery
  owner, Sigenergy DC export ownership, and EVAC reload fences are unchanged.
  Switch and app toggle requests share one per-entry queue. If an unresolved
  EVAC stop prevents reload, a later switch-on re-enables the still-loaded
  optimizer after cleanup without clearing the EVAC fence.

## Interval reserve and EVAC discharge protection

- Derive the export floor profile from the frozen manual reference. Bind the
  accepted profile to its schedule for cached execution and preserve it through
  the reserve rerun, export spread, gap filling and reconciliation. Do not use
  gross PV as a refill or store forecast values in entry settings.
- Keep the EVAC hardware cutoff separate from the optimizer export reserve.
  Preserve independent holds and suppress EV-only holds only with the matching
  Smart direct-grid evidence. Recheck actual SoC at cached and fresh dispatch.
  Private candidate metadata does not authorize EV charging or change ownership.

## Amber first confirmation and household Idle

- Optional HA Amber sensors are bound by native registry identity, channel and
  site. Combine their first confirmed five-minute current rates with the
  normal Amber coordinator data only. Never feed those events to the direct
  WebSocket/REST curtailment callback or reset the forecast refresh clock.
  Preserve confirmation across slow requests and estimates, accept later
  first-party corrections, and deduplicate equivalent times and prices.
- New household future-use holds require a committed decision using the live
  import interval and rate. With no confirmation, recheck the latest eligible
  action at block start + 120 s. Preserve continued holds, immediate exits,
  fixed and solved EV load, manual commands and trade price witnesses.

## Amber Forecast Confidence

- Upstream `85fa3fc6`: Amber Forecast Confidence is on for new entries and
  entries with no saved choice. Options still override entry data and a saved
  off value stays off. It can favor earlier exports by discounting uncertain
  future spikes, without changing settlement, tariff eligibility, site limits,
  reserve or charger authority. It does not affect other retailers' plans.
  Setup, options, the dashboard switch, accuracy advice and the Android settings
  response use the same default; users can turn it off in Optimiser settings.

## Amber hourly Smart Schedule forecast

- For configured Amber, Smart Schedule converts actual forecast interval bounds
  to duration-weighted HA-local hourly import and export prices, preserving
  repeated daylight-saving hours. The current hour uses its remaining covered
  portion; insufficient or conflicting channel coverage uses the existing
  30c import / 8c export estimates. Preserve Amber's one-second start-boundary
  convention and the distinction between actual interval data and estimates.
- Upstream `85e79be2`: convert raw Amber feed-in cost to earnings before
  weighting, so the Smart Schedule solar opportunity cost and export cap
  compare the same signed tariff. This does not change Flow Power, the
  unified optimizer's tariff feed or the live write guards.
- This is an EV Smart Schedule projection only: do not overwrite it with the
  upstream first-price UTC-hour grouping. Preserve the shared Amber feed, Flow
  Power behavior, hourly plan/API format, runtime price ceiling and physical
  charger guards. Better EV plans may legitimately affect the optimizer's EV
  input without changing the optimizer's own price forecast.

## HACS-only scheduled updates (fork identity)

- The optional PowerSync auto-update scheduler in `auto_update.py` may install
  and restart HA. It must select only a live HACS update entity whose entity
  registry entry has platform `hacs` and the fork's GitHub repository ID
  (`1377010839`, `nirnachmani/powersync-nir`) as its unique ID, and whose
  HACS-generated release URL names that exact current repository slug. Do not
  select by friendly name or entity ID: the original upstream HACS entry can
  coexist. If either identity check is missing or ambiguous, fail closed.
  Recheck the repository identity after every awaited HACS refresh or GitHub
  lookup, immediately before the install/restart decision.
- Accept only a newer `v<major>.<minor>.<patch>-nir.<serial>` fork release from
  the fork's GitHub API or the verified HACS entity, and pin that exact tag in
  `update.install` (never rely on a mutable latest-version default). An unknown
  or upstream-only tag, or unverifiable ordering, must fail closed rather than
  install or restart. If a newer fork tag is available while an older download
  is pending restart, install the newer tag before the restart. Leave manual
  HACS updates and HACS repository internals to HACS.
- When porting settings/dashboard UI for the scheduler, trace through the
  options API, scheduled install, version source, and final HA restart seam;
  ensure a new UI cannot expose an old upstream-only actuator unchanged.
- Upstream `2d53c9c9`: a scheduled update exception raises a local Repairs
  warning with a bounded error message. Clear it on a successful pinned
  install or a fresh published-version check that verifies the installed fork
  is current. A missing, ambiguous or unverified entity is not recovery.
- Upstream `4b9dccd4`: repeat that install-capable HACS entity check after the
  awaited release lookup. Keep the existing Repairs notice if the verified
  entity became unavailable, lost install support, or is no longer unique.
- Upstream `1001eb1e`: check the fork's GitHub release even when HACS already
  lists an update or reports a downloaded version awaiting restart. Compare
  against current HACS state after the lookup, including the fork serial, and
  pin the newer valid release. If GitHub is unavailable or its response is
  malformed, use the HACS tag only if it is still verified, newer and pinnable.
  Busy HACS cannot trigger a restart. After a pinned install, wait for the
  blocking service and verify the same idle HACS entity reports the requested
  downloaded version before clearing Repairs or starting the restart delay.
  An older pending restart is not confirmation of the newer download.

## Shared EV stop, ownership and handoff lifecycle

- For a shared Generic Charger or Sigenergy EVAC, retain and fence the exact physical lease, logical profile and session through an actual stop until a valid post-dispatch low-power observation. Serialize physical commands; prevent old callbacks and direct/zero-current commands from bypassing a pending stop. A confirmed stop may leave the loadpoint unowned until existing policy selects a successor; do not change mode decision triggers or priority.
- Preserve A→B attribution, the distinction between stop acknowledgment and post-stop observation, and command-neutral fresh-idle handoffs. Generic verification requires a post-dispatch `last_reported` power report with valid W/kW units; EVAC requires the existing direct read with valid nonfault state and power. No observation proves contactor position.
- Use the existing automation Store for pending-stop recovery, recognizing that HA may suppress or defer save failures; a reported save failure must not prevent an authorized physical stop and must generate a persistent HA warning. Preserve the two-minute unresolved-stop warning without additional phone push, exact-episode dismissal, and the bounded EVAC pre-dispatch connection-rejection retry (three total, at least 30 seconds apart); never blindly retry a timeout or uncertain write. A recovered record without a saved dispatch timestamp remains fenced rather than assuming a stop was delivered.
- Preserve the focused stop transaction, Generic/EVAC direct and external override, retries, restart, warning, Boost and history regression tests; do not overwrite fork-specific ownership or Android API behavior when porting upstream.
- Upstream `e1ff76aa`: only an unshared Generic or EVAC provisional attribution lease can expire on its stored timer or yield to an explicit manual/Boost request. A shared pending stop still requires the original fresh physical observation, not elapsed time or user intent. Neither kind of lease expiry proves physical idle.
- Upstream `002a0083`: when a configured Generic switch reports off and there is no configured plug sensor, the board offers manual Start without claiming the vehicle is connected. Duplicate telemetry must retain the configured idle row; a shared row still uses the selected profile. The existing authenticated command, ownership and pending-stop checks are unchanged.
- Upstream `b942c9ea`: the Today card shows EV energy recorded by the entry's existing session manager since Home Assistant local midnight. Count a shared physical session once, exclude pending unconfirmed energy, and prorate closed segments across midnight. This is a local estimate from tracked sessions, not an additional physical meter or Android history change.

## Shared physical loadpoint selection and binding

- `custom_components/power_sync/automations/shared_loadpoint.py` defines the
  two logical IDs (`shared_ev_profile_a`, `shared_ev_profile_b`) and
  `SharedLoadpointBinding`.
- A binding requires a selector entity, distinct profile names, and distinct
  normalized selector states. `resolve_active_shared_profile()` returns `None`
  for absent, unknown, unavailable, or unmapped selection; it does not choose
  profile A or another fallback.
- `canonical_shared_loadpoint_id()` maps the selected logical profile to exactly
  one physical target: `generic_ev` or `sigenergy_charger`. It rejects missing,
  ambiguous, or backend-mismatched configuration.
- `resolve_shared_loadpoint_command()` is the shared gate. It rejects a
  Generic/EVAC command addressed to an unselected logical profile or directly
  to a legacy physical ID, then supplies canonical physical and logical IDs.
- Solar Surplus candidate selection must exclude retained physical charger
  records and non-selected logical profiles for a configured shared binding,
  before single-charger priority ordering. A legacy record can otherwise win
  the first slot and be rejected at the command guard, starving the selected
  profile. Unknown selection yields no shared-charger candidate; leave saved
  records intact and preserve unbound charger behavior.
- Scheduled Charging, its external-session stop, and the combined coordinator
  must resolve the live logical profile before invoking the dynamic command
  builders. The unbound `None` lookup can otherwise select the first retained
  physical charger record and fail the shared command gate. Price-Level must
  use the selected profile as its decision/result/start/stop identity and read
  only its SoC (never the Generic charger fallback or its sibling). Adoption
  must seed the same logical decision state, while the command action retains
  one canonical physical runtime/lease. An unknown selector issues no shared
  command; an explicit retired physical ID remains rejected. Smart Schedule
  already supplies the selected logical ID, but verify both backends and both
  profiles at the physical start seam. Scheduled's global charging flag alone
  cannot prove that a newly selected B started after A; retry the new profile
  through the physical lease/idle fence without discarding A's state on a
  failed handoff. Price-Level must recheck the selector after an awaited price
  decision before recording a permission or action. Keep home-battery preserve
  intent bound to its originating logical EV across selector handoffs; release
  an old hold only after a fresh idle observation and no origin lease/runtime.

## Logical EV capacity and physical settings (intentional fork divergence)

- A/B are vehicle identities even when `charger_type` is `generic` or
  `sigenergy`. `battery_capacity_kwh` is owned by each logical EV in
  `vehicle_charging_configs`. The integration Options Flow edits that **same**
  record as the app/dashboard; it must never create a parallel options copy.
  An absent manual capacity may be an estimate, never the sibling's or the
  former Generic Charger's value. The charging-schedule preview and Price-Level
  projection must make the same identity distinction as the executor, vehicle
  config GET/POST, vehicle list, and selected loadpoint status.
- The four Generic switch/amps/status/power entities and the Sigenergy EVAC
  connection/transport fields belong to the physical charger entry options.
  Logical EV records may carry policy/limits, not independent actuator entity
  overrides. The app's per-EV fields project the current physical values for
  display; a POST may echo those values but must reject edits that conflict with
  entry options. Start/stop/current, external-session stop, handoff, manual
  controls, and planner hydration must use the physical options even when old
  per-EV records contain stale entities. A missing physical switch must remain
  missing; never resurrect an old profile's switch as a fallback.
- Changing options must not silently clear per-EV capacity when a form field is
  absent. The explicit clear control deletes only that EV's manual override.
  Do not resurrect the retired global Generic capacity in logical mode.
- Each logical EV's `max_grid_price_cents` belongs to its own existing
  `auto_schedule_settings` record (default 25 c/kWh). Options → EV Charging
  edits that same Smart Schedule store as the authenticated app/API, not a
  duplicate config-entry option or a charger-wide limit. A/B ceilings remain
  independent even while B is disabled; unrelated Options saves preserve them,
  and reload/restart must restore them from the store. Options prefill must
  `await store.async_load()`, not inspect HA Store's transient `_data` write
  buffer (which is `None` after a completed write). A lowered ceiling must
  constrain execution even while an older plan is cached. The ceiling applies
  to Smart Schedule grid windows, not Solar Surplus, Scheduled or Price-Level
  Charging. Review upstream changes to this Options/API/store seam as semantic
  overlap; preserve the focused A/B round-trip and reload regression.
- Any upstream change to these paths is a **semantic private overlap**, even if
  the same file also contains upstream code. Review the changed hunk against
  current fork behavior and its callers; preserve this identity/ownership split
  before accepting a port. Run the focused logical-capacity/app/preview and
  shared-action regressions. Do not rely on the architecture validator's
  structural checks alone.

## Generic/EVAC physical command guards

The shared gate is enforced at these command boundaries:

- `automations/actions.py`:
  `_action_start_ev_charging`, `_action_stop_ev_charging`, and
  `_action_set_ev_charging_amps` call
  `_resolve_shared_loadpoint_direct_command()` before a Generic/EVAC write;
  `_set_vehicle_amps` and `_set_vehicle_amps_unchecked` use the same helper.
  The helper calls `resolve_shared_loadpoint_command()` and checks the physical
  ownership lease. Dynamic start and dynamic stop independently resolve the
  selected profile before runtime state or charger access.
- `automations/ev_charging_planner.py`: auto-schedule starts and the shared
  dynamic start/stop parameter builders call `resolve_shared_loadpoint_command()`.
- `__init__.py`: manual-app parameter construction calls the same resolver
  before manual lease acquisition or charger write.

The direct guard also has narrow internal stop capabilities for a fenced
profile handoff and an end-of-cycle external-session stop. Both remain bound to
canonical identity and ownership checks; they are not API payload bypasses.

## Reconciliation, override/yield, and adoption lifecycle

- `automations/external_session_reconciler.py` turns fresh Generic power or
  EVAC state reads into `SharedLoadpointObservation` and
  `ReconciliationState`. It does not dispatch hardware commands.
- `reconcile_selected_shared_loadpoint_cycle()` runs before policy evaluation
  from `__init__.py`, records observational cycle context, and has no policy or
  ownership mutation path.
- `resolve_end_of_cycle_external_shared_session()` runs after policy evaluation.
  For `yield`, an external observed session receives external ownership and no
  stop. For `override`, an allowed solar/scheduled/smart-schedule/price-level
  decision can adopt the observed session. Otherwise, a guarded stop occurs
  only through an external ownership lease and fresh idle readback.
- `stop_and_confirm_shared_handoff()` persists pending/failed/indeterminate
  state and finalizes only after fresh inactive proof. A selector handoff uses
  the same stop/readback fence; an idle handoff changes attribution only.

## Ownership, sessions, and adoption

- Physical ownership is keyed by the canonical loadpoint in
  `automations/ev_ownership.py`; logical attribution is kept as
  `active_profile_id`.
- `automations/actions.py` acquires or transfers the shared physical lease only
  after selection and, for transfer, fresh idle evidence. It preserves the
  existing session/controller during metadata-only idle handoff.
- Observed-session adoption helpers in `actions.py` create/update runtime and
  session bookkeeping for Solar Surplus, Scheduled, Smart Schedule, and Price
  Level without starting hardware or timers. Their provenance is
  `observed_external_session`.
- `automations/ev_charging_session.py` keys a shared session by `loadpoint_id`
  when supplied, separating physical session identity from logical vehicle
  attribution.

## Logical-profile SoC recovery

- Shared profiles read only their own configured SoC entity. Anonymous Generic
  primary/fallback SoC remains a legacy-only path and is never used for either
  logical profile.
- On planner storage normalization after restart, a shared binding retains only
  fresh finite 0–100 caches keyed exactly as `shared_ev_profile_a` or
  `shared_ev_profile_b`; ambiguous `_default`/`generic_ev`, malformed, and
  expired values are discarded. A cache is forecast-only, never control proof.
- A selector change clears the non-selected logical forecast; control remains
  fenced by a fresh selected profile plus physical loadpoint guard.

## Upstream v2.12.1787 compatibility (candidate)

- Solver failure now projects native self-consumption and does not authorize
  economic battery or planned EV dispatch; user-owned force is retained. Private
  solar forecasts, shared charger fences and Android routes remain intact.
- Battery-efficiency learning checkpoints unfinished cycles atomically across
  reload/restart, retaining fresh-reading, topology and telemetry gap guards.
  Local learner, persistence, optimizer and Android contract tests passed.
- No deployment or physical-device verification was performed.

## Reviewed EV safety ports

### Upstream v2.12.1745–1784 compatibility

- Shared Generic and EVAC controls retain selected logical-profile identity,
  physical lease, fresh stop confirmation, and Android routes. Solar start
  debounce resets after a dip; per-profile opt-out uses the fenced stop path.
  EVAC Price-Level unplug reconciliation requires direct nonfault idle evidence
  and the same live lease/profile. Import ceilings refresh during sessions.
- The opt-in switch-only Price-Level priority uses the actual physical charger
  configuration and cannot bypass phase management, grid limits or stop fencing.
- Battery efficiency learning uses paired fresh Sigenergy readings, full-depth
  cycles and non-overlapping integration. Profit Max deadline ties, rolling EV
  windows, and Cost Neutral EV source verification and rounding are updated.
- Upstream `e4ac28d9`: **Learn battery efficiency** also learns battery overhead
  from at least five recent low-discharge sessions. A qualifying adopted plan
  can retain enough charge after selling to cover the extra overnight draw;
  the Battery Power Forecast sensor reports measured and applied loss under
  `efficiency_learning.overnight_loss`. Keep the allowance in the export-only
  reserve, not the home or EV forecast, grid power, or tariff accounting. Use
  the existing live reserve check; don't replan a partial battery-only window
  or trade away the active EV allocation or its modeled deadline energy.
- Sigenergy export-limit ownership and fork-only HACS targeting remain unchanged.
  Unsupported vendors, Localvolts, remote support and licensing are excluded.
  Targeted Android contracts and private architecture/optimizer gates passed.
  Physical hardware behavior and HA deployment were not tested.


### Upstream v2.12.1726–1744 compatibility

- Profit Max values known export-capped solar as zero-cost replenishment while
  retaining finite shared recharge budgets, charge-by-time protection and
  private decision diagnostics. Household peak holds retain their economic
  reason near reserve; the Sigenergy backup-mode route remains unchanged.
- The plan card shows live requested battery control separately from measured
  flow. Tariff display uses major-to-minor conversion for price spikes and the
  Home Assistant tariff clock rather than the browser clock when supplied.
- Shared EV selection, lease and stop fencing, Sigenergy export-limit ownership,
  fork HACS targeting and Android routes were not changed. Remote support,
  unsupported provider and vendor changes were excluded. Focused solar,
  Sigenergy, dashboard and Android contract tests and private gates passed.

### Upstream v2.12.1708–1720 compatibility

- Network-envelope solver callbacks are background-owned and cancelled on unload;
  a late refresh cannot dispatch listeners after shutdown. The export guard and
  selected shared-EV command/lease/stop handoff are unchanged.
- EV preserve mode is re-applied after an intervening battery action; optimizer
  plans, EV series and prices are published only after all planning passes.
  Battery holds may preserve energy for a later higher-priced home-load peak.
- Weekday EV history is opt-in and advisory. For shared profiles, use only the
  profile's own SoC and an unambiguous tracker on the same device; never map
  anonymous physical charger history or a sibling's SoC onto that profile.
  Selector, location or SoC changes invalidate speculative plans, and a
  historical forecast cannot authorize an EV command. Unsupported Tesla
  schedule forecasting was not imported.
- Sigenergy off-grid status is read-only from the plant poll. Failed or unknown
  readings stay unknown; meter connectivity is separate. It does not establish
  physical protection or change the fork's export-limit ownership.
- Focused EV, optimizer, Sigenergy ownership and Android route-contract tests
  exercised these adaptations. The source-continuity gate retains its predecessor
  and mutation checks and admits only the reviewed exact optimizer deltas.


- Upstream `1198830f` is ported only at the Price-Level home-battery read:
  `battery_energy_coordinator` is preferred over the legacy Tesla coordinator,
  and all coordinator/entity SoC values must be finite percentages. This is a
  physical site-safety input; it does not alter logical-profile identity,
  capacity, target, selector, command, lease, or session behavior.
- From upstream `26874402`, Solar Only now budgets only forecast solar after
  battery and already-reserved EV demand. Spare grid-import headroom cannot be
  labelled as solar. The private selected-profile gate continues to emit one
  physical demand; selector A/B handoff and unknown-selector zero demand are
  already covered by `test_shared_schedule_keeps_only_the_selected_profile_plan`
  and the shared-loadpoint optimizer tests.
- Upstream `5404735c` is rejected as incompatible: its anonymous `_default`
  profile-to-config mapping would reintroduce upstream profile selection and
  policy fields. The private resolver already derives `override`/`yield` only
  from the selected shared profile and fresh cycle evidence; no upstream
  mapping, OCPP, or profile-policy storage is imported.
- Upstream `fbd33c0b`'s delayed Generic pending-marker outcome is redundant
  with the private `2b12e687`/`cab62150` command-boundary fence. The compatible
  reconciliation adaptation additionally rejects a fresh but stale selected
  profile when an external physical lease is now attributed to another logical
  profile. That prevents `yield` from retagging it and `override` from stopping
  it for both Generic and Sigenergy EVAC; fresh evidence remains necessary for
  every resolver stop or cleanup.
- The upstream stale solar-controller rearm hunk is intentionally not ported.
  It infers that no owner means a stale session and clears executor state;
  private reconciliation/physical leases use owner absence as insufficient
  proof and require fresh telemetry before transfer or command. No upstream
  multi-profile identity or licensing code was imported.
- From upstream `f2c0e07f`, the Generic delayed-start/readback safety is adapted
  only at the private command boundary. A fresh delayed acknowledgement is
  rejected, and its cleanup suppressed, if `resolve_shared_loadpoint_command()`
  no longer selects the originating logical profile, the canonical physical
  lease/profile changes, a live handoff is fenced, the pending marker is
  replaced/cancelled, or its automated-cycle token is stale. The private action
  guard tests cover selector change, idle/live handoff, external ownership, and
  newer-cycle invalidation. OCPP price-policy changes and configuration/UI
  timeout model are intentionally excluded from this private safety slice.
- From upstream `50ef9cc0`, unsuccessful Generic/Sigenergy solar battery-floor
  stops retain physical demand and retry after a bounded delay. Shared writes
  still pass the selected logical-profile, canonical loadpoint, physical lease,
  and replacement-session fences. An adopted external Generic session settles
  only from a usable power sample whose own timestamp follows the stop request.
- Upstream `1b3b91e3`: grid-eligible Price Level on standalone Generic can adopt
  a running charge from consistent feedback from the current switch-on period
  (at most one hour old). Record Generic switch Stops before dispatch even if
  they fail; a later switch-on and its own feedback are required to adopt again.
  Do not stop an external charge just because a no-write adoption lacks proof.
  Actual starts retain post-command confirmation and shared chargers retain
  the selected profile, freshly observed draw, exact lease, and plan checks.
- Upstream `2ff8c9d2` is ported verbatim at the vendor-neutral Disable Idle
  projection seam: charge-by-time feasibility now includes the effective
  self-consumption action that runtime will execute. The exact optimizer source
  delta remains fail-closed in the continuity allowlist.
- Upstream `3f90add6` and its dependent `38e606e0` are ported together as a
  reviewed persisted zero-cost provenance cohort.
- From upstream `24fcc7d5`, negative retail import prices may stop production
  only through the private scope: configured Amber intervals (or an explicitly
  configured bounded retail-price entity), Sigenergy's PV-only limit, and
  explicitly selected PV-only switch/number entities. No native AC controls for
  excluded vendors, licensing, export-price substitution, or battery-control
  writes were imported. Legacy inverter writes re-check production ownership
  after the shared control lock, and manual inverter services first hand off any
  overlapping production stop.

## Sigenergy external export-limit drift

- SA Power Networks Flexible Exports can raise Sigenergy plant register 40038
  after native PowerSync zero-export curtailment. A polled Sigen HA number is
  only a drift hint, never command provenance or independent policy authority.
  The existing scheduled Sigenergy DC handler alone decides whether zero is
  required from the tariff and EV headroom. A confirmed zero grants entry-local
  `dc_zero` ownership; the event listener reads the physical register and
  repairs a nonzero limit only while that owner is current, rechecking at the
  write seam. It does not independently evaluate tariff age, threshold or EV
  headroom. Its three-attempt/rolling-five-minute bound and ten-second gap
  affect only fast repair; the existing policy cadence is unchanged.
- Manual Force Discharge owns 40038 until its successful end, when the DC
  handler reassesses once. Native handoff and optional automation cap writes
  relinquish DC ownership as one-shot commands; Controls durable cap edits
  preserve current DC zero and cannot override manual force. Non-export
  cleanup and coordinator helpers must use the current owner rather than a
  stale `curtailed` acknowledgement. Restore/readback failures and a zero
  write acknowledged without physical confirmation remain pending for
  reconciliation at the next policy assessment. Battery-curtailment disable
  cannot undo an enabled DC zero; DC-disable or permission-off fences all
  scheduled DC writes through the restore and entry reload. A separately
  configured AC-Sigenergy path cannot address the same plant endpoint.
- Preserve the original pre-curtail cap; neither temporary force ceilings nor
  an external limit rise become the restore baseline. Never disable CSIP/DNSP
  control or add a competing HA-number writer. On startup the entry-local
  owner is normal: a pre-restart physical zero has no reliable writer provenance
  and is not automatically lifted at profitable prices without a separately
  agreed durable-recovery design. Local tests cannot establish live inverter
  behavior; HA deployment and physical validation remain separate.

- Upstream `a89ee59e`: the shared Profit Max charge-hold controller retains its
  saved restore plan while cleanup is pending and rejects replacement by a
  different owner. Verification rejects a mismatched adapter plan. This does
  not change Sigenergy export-limit ownership, the legacy Sigenergy restore,
  charger commands, or Android routes. Sungrow register changes were excluded.

## HACS-only update surface

- HACS owns the fork's install-capable update entity and download action. The
  retired `Platform.UPDATE`/`update.py` was a notification-only duplicate that
  checked upstream releases and could never install them. On entry setup,
  remove only the exact legacy `update` entity with platform `power_sync` and
  this config entry's unique ID; never remove HACS-owned entities, including
  an older HACS registry row left by a prior repository.
- The separate opt-in scheduled updater in `auto_update.py` is not part of this
  change; it still has an upstream-release fallback and must not be described
  as a verified automatic fork-update mechanism. HACS discovery of a new fork
  release is distinct from this retired entity and must be checked separately.

## Android and diagnostics contracts

- `tests/test_android_app_contract.py` and
  `tests/contracts/android_app/fixtures/android-1.0.7-336-static-routes.json`
  protect the released Android app's registered HTTP route strings.
- `SharedLoadpointDiagnosticsView` in `__init__.py` registers the authenticated
  route `/api/power_sync/ev/shared_loadpoints/diagnostics`.
- `automations/shared_loadpoint_diagnostics.py` projects persisted physical
  evidence, ownership, last command, and selected decision without inventing
  ownership or converting unknown state into a control action.
- Upstream `8cf5dc8b`: Dynamic EV history no longer infers solar from low
  import alone. If site power does not support either attribution, existing
  `mixed` segments retain their energy in the total without assigning grid
  cost or solar savings. This does not recalculate past history or change the
  Android response fields, physical loadpoint key, or logical profile filter.
- Upstream `d18126a3`: Generic and Sigenergy EVAC session history estimates
  grid and solar shares from the EV draw and site meters. It caps grid at the
  EV draw, leaves unexplained or battery-supplied energy unpriced, and keeps
  Amber's signed feed-in price. It reports mixed segments under the same
  logical profile; simultaneous loadpoints do not each claim the site import.
  This is a site-meter estimate, not per-source billing or a control input.

## Unified EV and site energy planning

- Upstream `dd581125`: the joint optimizer no longer treats the narrow band
  just above a car's home-battery floor as infeasible. With 5 Wh above a 35%
  floor in an offline 40 kWh case, the old solve fell back to self-consumption;
  the new solve keeps the EV off at the floor and can allocate 0.25 kWh of
  later solar after the home battery recovers. The EV minimum, source budget,
  stop-at-floor policy and inactive shared-lane guards remain in place. An
  offline replay sent a 13 A pilot and Start to the selected Generic or EVAC
  charger with fresh surplus. A replaced plan or changed selection blocked
  Start even after the pilot write; an existing different owner also blocked
  the pilot. No live delivery was measured.

- Upstream `15e42444`: an alternate-target Smart Schedule preview for Generic
  or Sigenergy EVAC now accounts for existing plan windows of separate EV
  loadpoints, but never reserves the sibling profile on the same charger.
  The preview also uses that charger's whole-amp step and minimum. In an
  offline 8 kW slot, a separate 2.3 kW reservation left a 5.52 kW preview for
  a three-phase charger; the same-port sibling left 7.59 kW. A 3.95 kW slot
  fell below that charger's 4.14 kW minimum. This does not change saved or
  adopted plans, dispatch, or the Android request/response shape. Tesla
  Wall Connector group forecasting was not imported.

- Upstream `0a07f972`: an already-running grid-eligible Generic or Sigenergy
  EVAC can retain its current rate with paired fresh charger and site readings,
  a battery already above its reserve and at most 100 W of import-limit noise.
  No additional capacity is granted. The current allocation, genuine battery
  shortfall, site overshoot, no-grid and phase limits still take precedence.
  Starts and optimizer battery dispatch are unchanged. The Tesla-only group
  update and BLE restart/Stop workaround are not ported.

- Upstream `d75b6347`: a Sigenergy grid-charge command reduced by the site
  import cap no longer trains the EV controller to treat the reduction as
  battery taper. Use the accepted command for the current battery slot and
  reserve its planned rate without changing the adopted EV allocation. In the
  14.2 kW offline replay with an 8 kW battery plan, both shared Generic and EVAC
  went from retaining 32 A to requesting 9 A after a 2.4 kW battery command;
  the next simulated battery command rose to 7.89 kW. The following EV
  updates sent no increase while battery telemetry lagged. After the bounded
  recovery window, two consistent low-intake observations restored spare room.
  An in-flight Start or idle handover rechecks new clamp evidence. Near-full
  taper, genuine taper,
  EV priority and manual ownership retain their separate behavior. No device
  delivery was measured.

- Upstream `bc200e13`: ordinary Scheduled Charging still requests battery
  preservation before the first Generic/EVAC Start. Repeated refusals before
  a charger write no longer toggle the hold for that loadpoint and selection
  episode. A retry that reaches a positive write requests the hold before
  dispatch and rechecks force ownership, including native optimizer force.
  A device rejection after dispatch can still request and release the hold.
  Ordinary Scheduled preservation is asynchronous: self-consumption can
  supply load until the inverter applies the hold; unlike a paid Price-Level
  start, it does not wait for verified inverter readback. Fresh unowned draw
  can keep the hold without claiming a charge. A foreign owner, unresolved
  Stop, or sample from an old selector episode cannot retain it. Smart
  Schedule and the optimizer's site allocation are unchanged.

- Upstream `4d5f5e37`: Smart Schedule reports a retained 0 A grid controller
  as waiting, not charging, for Generic and Sigenergy EVAC. On a shared
  charger require the selected profile's exact lease and a settled pause
  with no new verified draw. A positive target from Smart Solar is not a
  zero-current hold. Plan, control ownership, and charger writes are unchanged.

- Upstream `931f17e7`: an unshared native Sigenergy EVAC can use the existing
  EV battery percentage sensor and fallback under EV Charging → Generic
  charger, with Generic control disabled. Android and Home Assistant show
  that reading separately from charger availability. Smart Schedule and
  Price Level read it directly, not from the Modbus cache. With this sensor
  pair configured, Smart Schedule waits when both readings are unavailable
  instead of guessing 50%, and checks the same sensor pair and charger again
  at the Start write. A valid backup still works; a stale Smart session cannot
  stop its replacement owner. Shared EVs still use their individual sensors,
  and a separately enabled charger cannot lend its sensor pair to EVAC.

- On shared Generic and Sigenergy EVAC, a fixed-rate manual forecast needs
  fresh measured draw as well as the exact running physical lease and matching
  selected profile. A retained pilot, an armed timer, or a plugged-in idle
  car is insufficient. Use the physical manual lease to exclude competing
  Solar Surplus and Price-Level forecasts for that charger, including a prior
  automatic request still within its time window. This changes site demand
  only: the solver's manual series grants no charger command authority and
  does not replace a Smart departure plan or an external load forecast.

- Upstream `bc6653e4`: the dashboard's two grid-based manual Starts can opt
  into no discharge through the existing inverter guards. Require fresh draw
  for the exact active manual runtime and physical lease; a paused, replaced
  or fenced session cannot grant a new hold. A confirmed fixed-rate forecast
  keeps the same timed demand but cannot source it from the battery. A finite
  Full Grid + Solar timer saves the preference; shared recovery requires the
  original selection episode, present draw and no Stop fence. Do not restore
  Limited Grid + Solar as fixed-rate charging or change Android/Boost inputs.

- Upstream `87a8e006`: supported Generic and Sigenergy EVAC Smart Schedules
  migrate to one vehicle-wide Charge from policy. Weekday departure times,
  independent vehicle settings/SoC, and the selected physical loadpoint guard
  remain. Profile A's accepted migration chooses Cheapest, removes Thursday
  and Saturday Solar Only, and resets its 35% EV consume floor to 0%; its
  35 c/kWh cap is unchanged. To use a 35% floor again, select Solar + home
  battery and set Home battery floor to 35%. This applies every day; use
  Grid after floor only if grid charging should be allowed after the floor.
  In offline dispatch tests, a valid 20 c/kWh window at 30% home SoC can
  request charging after migrating to Cheapest, while restoring Solar +
  home battery with a 35% floor and no grid fallback refuses the same request,
  including without a departure. Neither case bypasses the site's dispatch
  or stop-settlement guards. No live installation was changed.

- Upstream `d86dc748`: Cheapest with a fixed departure plans paid grid later
  only when the price ties. Standalone fixtures move a 2.56 kWh top-up from
  Saturday morning to Monday's final hour without changing cost or energy.
  Free windows and schedules without a departure still use earlier slots.
  Use actual instants through a repeated local hour. The site optimizer still
  owns its allocation: Generic and EVAC joint fixtures assigned the same
  3.68 kWh free and 2.00 kWh later paid before and after, within the site cap.
  Offline dispatch on both chargers skipped the old paid Start and reached
  the later Start only with valid tariff, site headroom and selected owner.
  Equal-cost solar did not fall back to paid grid when live surplus vanished.
  A valid adopted slot authorized Start; a draft alone did not, and revoking
  the allocation after the rate write prevented Start. No site-solver policy
  or independent charging command changed.

- Upstream `900f54a1`: an explicit 0 W is a planning and managed charging
  limit, not an islanding mode. Migration clears legacy zero-as-unset values;
  older Android clients still clear with zero. The joint plan can allocate
  solar to an EV and the battery. At dispatch the battery uses native solar
  charging instead of forcing a mode that can supplement from the grid;
  shared EV charging must still fit fresh site measurements at the final
  write. A bound meter can credit the EV's measured current draw, not its
  requested pilot. Existing manual battery force ownership is unchanged.

- Upstream `e7e5e276`: disabling Sigenergy EVAC stops stale Smart Schedule
  profiles from allocating EV energy or issuing new commands to that charger.
  If a logical profile maps to the selected, enabled shared Generic charger,
  it can use that configured charger instead. Old physical IDs and VIN rows
  do not grant authority over a different charger. A missing enable flag is
  off unless inherited as enabled from entry data. Disabling EVAC saves
  without contacting it and blocks new Smart Schedule commands immediately.
  The exact outgoing owner and durable Stop fence are retained; Generic cannot
  start until the old episode is observed idle. A plugged-in but idle EVAC can
  qualify; if unreachable, restore connectivity and stop charging at the
  charger if needed. Recovery observes the old endpoint without taking over
  its lease or replaying a Stop after restart.

Review the affected behavior against the fork's adopted plan, not against the
upstream planner's decomposition. A change in a shared optimizer or EV file
may still fix a real fork issue (for example, export shaping dropping EV power
or site-budget enforcement before a Generic switch-on). Check the actual fork
caller and port only the missing outcome; don't copy a second planning path.

- **Planning:** `optimization/coordinator.py`, `battery_optimizer.py`, and
  `ev_load_plan.py` produce one adopted site allocation, even when the solver
  runs multiple stages. Smart charging uses the real departure and usable
  time in each slot, not the last offered slot. `merge_deadline_opportunity`
  keeps required Smart demand and independently eligible Solar Surplus or
  Price-Level opportunity distinct while accounting for each physical unit of
  energy once. Plan with forecast solar and reassess against live conditions;
  grid supplementation needs independent Price-Level eligibility and must
  fit site limits. The Time Critical price exception does not waive limits.
- **Policy and execution:** Keep Price-Level **Charge now** as the default,
  with battery-plan priority subject to Smart demand and site limits. Preserve
  saved choices and keep **Optimize timing** opt-in. A rejected, stale, or
  future-only proposal does not authorise dispatch. Follow the adopted
  decision through `automations/ev_charging_planner.py` and `actions.py`; live
  price/power limits and the physical ownership and stop-settlement guards
  above still apply. Forecast, dispatch, readback and delivered energy are
  separate evidence. Preserve standalone operation.
- **Targeted checks:** Use `tests/test_optimizer_ev_cooptimization.py` and
  `tests/test_ev_load_profile_bucketing.py` for planning and energy accounting;
  `tests/test_run_optimization_atomicity.py` for adoption; and
  `tests/test_shared_executor_stop_settlement.py` or the shared-loadpoint action
  tests for command changes. Exercise Generic and EVAC separately when the
  change affects both. Keep existing optimizer continuity and mutation gates:
  review the source delta and behavior before extending the exact protected
  lineage, never as a shortcut to make a failed gate pass.

- Upstream `5d60bb00`: queue the latest settled price behind a busy site
  solve and coalesce companion callbacks. The locked regression went from
  zero follow-up solves to one with the newest interval; an optimizer force
  that started during the wait is still respected. The fork does not apply
  upstream's two-hour battery-only patch to the adopted plan: fixed EV
  demand alone does not preserve source allocation, site limits and the
  shared charger's acceptance proof. The full site planner still owns adoption
  and dispatch, so there is no claim of a faster physical response mid-solve.

- Upstream `fb0e847b`: Smart uses saved Solar household margin and optional
  battery reserve in the standalone preview and forecast-only unified Smart
  slots, without creating dispatch authority. With 5 kW PV, 1 kW native load
  and a 0.5 kW household margin, the offline preview changed from 3.0 kWh
  to 1.5 kWh with a 2 kW parallel reserve, or 3.5 kWh without it. For the same
  forecast, the joint solver reduced its one selected EV's solar allocation
  from 4.0 kW to 1.5 kW or 3.5 kW, with no EV grid allocation. Live battery
  floor, taper/full-battery handling, and the adopted plan's ownership and
  command checks remain authoritative. No live delivery was exercised.

- Upstream `2f48b2af`: EV/automation periodic control and legacy surplus
  advice share one validated cached site snapshot. Retained Sigenergy data
  that previously advertised 2.75 kW now contributes no surplus; Smart still
  gets its stop-only pass and independent retail price. The first physical
  write retains its separate fresh-snapshot checks. Generic/EVAC advice
  retains the paired meter (3.75 kW in the test, not the separately displayed
  7 kW), with no new command-based add-back or API fields. Native site-export
  readback is still independent of an external AC inverter's state.

- Upstream `2600e248`: a positive Price-Level home-battery minimum now waits
  for a reading before starting Generic or EVAC. Unknown SoC alone does not
  stop an exact running lease or authorize a fresh opportunity; a real 0%
  or a tariff cutoff still stops it. Smart Schedule does not apply the legacy
  home-battery minimum to new starts. Its separate consume floor, source checks
  and stop/readback are retained. Standalone Solar and Price-Level keep their
  own floor policies.

- Upstream `87249937`: ordinary shared Generic/EVAC teardown can settle its
  own native zero-export discovery. Bind the original trial ID to the
  durable Stop transaction; release discovery only after the same Stop's
  fresh physical idle receipt and native-limit restoration. A dispatch ack,
  stale observation, disappeared runtime or replacement owner is not proof.
  Standalone teardown without a matching physical receipt stays fail-closed.

- Upstream `82b25118`: with site optimisation disabled, Smart Schedule can
  use its existing headroom-limited free-grid controller during a forecast
  solar window. At a live 0c/kWh and 6.5 kW of export, the offline Generic
  and EVAC decision changed from solar tracking to free grid in all four
  strategies, without forcing maximum current. Paid, unknown-price,
  import-limited and demand-blocked cases keep the solar path. The adopted
  example keeps its 2.4 kW solar window; the update adds no allocation or
  write authority when site optimisation is enabled. No live energy was measured.

- Upstream `074cb782`: a fresh adopted EV zero outside every described window
  can leave measured PV export available to an unshared Generic or EVAC Solar
  Surplus controller. In the offline replay 3.84 kW export changed the request
  from no start to 16 A at 240 V, without changing the adopted allocation.
  An in-window zero, unavailable car, missing policy, other EV allocation,
  battery-fed export or replaced plan cannot authorize that write. Shared
  profiles still require their adopted opportunity; headroom discovery does
  does not run under this exception. No live delivery was exercised.

- Upstream `e96dbc8c`: Cost Neutral can reattribute existing self-consumption
  output to the same EV draw the solver had assigned to grid. In an emitted
  slot with 3.895 kW discharge and 1.495 kW household demand, 2.4 kW EV draw
  is reconciled at 38% SoC above a 30% floor rather than rejected. All active
  lanes must allow battery supply; a preserve or solar-only grant, insufficient
  output, or missing/at-floor SoC cannot authorize new battery attribution.
  This does not change dispatch authority or create battery headroom.

- Upstream `835a7d08`: an emitted 2.4 kW battery-only EV draw can reconcile
  with 1.013 kW of existing household import without assigning any grid power
  to the EV. Insufficient import or an import-cap violation still rejects the
  alternative attribution. No flow, source eligibility or EV draw is changed.

- Upstream `98265173`: with Limit grid import and Stop at battery floor set,
  grid refill for the house cannot replenish the EV's above-floor budget.
  The unified replay scheduled 7.3232 kWh of a 14 kWh request from a 40 kWh
  battery starting at 50% with a 30% EV floor, versus 14 kWh on the baseline
  that recycled planned grid charge. Command projection fixes only the
  non-EV share of self-consumption discharge. Forecast averaging cannot
  widen the exact emitted source proof, import limit or hardware floor.

- Upstream `8e53fed6`: split coarse Cost Neutral periods where a grid-eligible
  EV has restricted battery access and the household deficit changes. For a
  shared Smart grid window that forbids ESS supply, native self-consumption
  cannot guarantee that restriction. With Idle enabled the solver accounts
  for a real no-discharge hold and the import cost and capacity of both loads.
  The offline replay restored 3.68 kWh of EV grid energy from a discarded
  plan; a 7.2 kW import cap left 3.27 kWh after house load. Sigenergy's EMS
  stays in self-consumption with a zero-discharge limit. The shared Start
  needs that limit confirmed by readback, not merely a forecast or mode
  label. Both Generic and EVAC reduced 16 A to 10 A on lost mains headroom and
  sent Stop on lost hold or unexpected discharge only for the original lease.
  A replacement lease receives no stale Stop. At slot exit PowerSync waits
  for that session's idle evidence before restoring only its borrowed
  discharge cap; a newer manual battery command wins. Disable Idle leaves
  household self-consumption intact and withholds this grid-only allocation
  rather than letting the EV draw on the home battery.

- Upstream `c31f50a3`: the Home Assistant Smart Schedule card can suggest
  weekday departures and charge targets from the exact EV's opted-in local
  history, without collecting new data. Sparse days cannot delete a
  departure, and missing/charged-away trips cannot train the target. Apply
  under the existing entry/profile settings lock and reject stale advice.
  Daily auto-apply is per car; changes to battery/grid policy require an
  explicit weekday choice. The dashboard opts into these fields on existing
  authenticated routes; Android's default status/settings shape is unchanged.

- Upstream `09c9a1f7`: trip learning can suggest a raise of at least 10
  percentage points but cannot lower the saved target. Auto-apply recomputes
  under the settings lock and previously displayed advice must still match.
  Explicit edits and no-grid conflict choices can lower the target. The EV
  charging actions guide and Smart Optimization wiki cover this behavior;
  Tesla target sync and its car-side ownership rules are not included.

- Upstream `d9d3ad3e`: the Home Assistant Smart Schedule card shows learning
  and Charge from first; target, capacity, departure times and detailed rules
  remain editable under Advanced. Presets are derived from saved rules and
  applied as one guarded policy; no parallel setting or Android field is
  added. New schedules can learn when local EV history is opted in; loaded
  schedules without an explicit preference stay off.

- Upstream `e31566a7`: Generic charging controls accept a `switch` or an
  `input_boolean` helper. Shared start, Stop and retry retain their existing
  authority and physical readback: helper state and service acknowledgement
  do not establish EV charging or settle a pending Stop.

- Upstream `447352bc`: standalone Smart Schedule's site import forecast
  reserves the enabled phase margin using the same Home Power settings as the
  live allocator. At 20 A mains, 4 A margin and 230 V on three phases, with
  5 kW of concurrent grid battery charging, estimated EV headroom is 6.04 kW
  rather than 8.8 kW. This is not a per-phase delivery guarantee and does not
  replace the unified site's adopted allocation or live telemetry checks.

- Upstream `8b088c5f`: expected-return answers are local to an entry and
  exact Smart Schedule vehicle ID. The fork uses one unambiguous tracker on
  the configured vehicle SoC device; a plug, the shared selector, unknown
  location, or another vehicle's tracker does not establish absence. No
  Tesla navigation, range or native charging schedule inputs are added.
  Confirmed-away demand without a return estimate is excluded. An owner
  answer can suppress a learned estimate or move forecast demand to the
  expected return; confirmed home clears the answer. In the offline Generic
  and EVAC example, 2.4 kWh moved from the first slot to the expected-return
  slot, or was omitted with no return evidence. That forecast is not adopted
  as an executable EV plan, cannot reserve the other logical profile, and
  does not touch external overlays or hardware. No new Android command route.

- Upstream `6cc3e9f9`: estimate the value of answering a return question
  using one optional local counterfactual on the same site's tariffs and
  limits, after applying the adopted plan. The offline 2.4 kWh demand case
  had a 1.80 currency-unit effect beyond the cheapest charging energy and
  generated a question only while the tracker still read away. Rules reject
  synthetic tariffs and skip when other inputs cannot be held constant.
  Questions are local advisory data for Home Assistant, not Expo pushes;
  the installed Android route fixture does not establish support for the
  new action category. No data is sent to a notification provider.

- Upstream `1b25f173`: the HA EV panel shows the optimizer's away forecasts
  and local question estimates for configured vehicles. Its answer buttons
  call `power_sync.set_ev_return` with the exact entry and vehicle; a separate
  per-vehicle threshold edit does not change charger settings or ownership.
  The slider uses the backend's range and the site's currency. No new route
  or notification delivery is introduced.

- Upstream `d8e946eb`: normalized EV loadpoint status and Android widgets
  now calculate spare solar from the same freshness and EV-sample pairing
  guards as the Solar recommendation. Display power and unknown readings
  remain separate. A retained Sigenergy sample that formerly showed 2.75 kW
  now shows no usable surplus; a fresh paired 2 kW EVAC sample contributes
  exactly once. No charger or dispatch behavior is changed.

- Upstream `a8c326c4`: Spread export ends a same-price window at a planned
  battery refill, including self-consumption slots with battery charging.
  In an offline Sigenergy/Amber schedule with Spread enabled, 0.42 kWh moved
  after the refill before the fix, versus none after it; 0.70 kWh remains
  before the refill and the blocked 2.4 kW EV slot is preserved. The existing
  adopted scheduling and dispatch checks remain in place.

- Upstream `b8a22306`: the HA board labels plan slots by the effective
  planned action, not instantaneous watts or an implied hardware receipt.
  Older responses still use power-based labels. Setup and Optimization
  options expose one Battery goal choice but store and live-apply the
  existing Profit Max and Cost Neutral flags; Standard clears both.
  No Android settings fields or optimizer objective changed.

- Upstream `2710a118`: the standalone Solar fallback leaves an unshared
  Generic or EVAC charger to an enabled Smart Schedule while its live
  charge decision is fresh, even between Start retries. This does not
  authorize dispatch. Shared profiles retain their existing selected-profile
  intent, adopted allocation and stop fences.

- Upstream `13cec1b9`: Cost Neutral settlement can reassign the unchanged
  planned EV draw to spare solar only when the solved charging lanes permit
  it. Retain the current grid-import limit and reject unverified source splits.
  The fork already fences joint EV slots against export spreading and bridging;
  no coordinator, standalone planner, Android, or physical command path changed.
  A five-minute shared-EV projection retained 0.30 kWh of planned solar charging
  instead of dropping the plan, at zero grid import. The installed Amber/Sigenergy
  configuration uses the Cost goal, so this does not establish a live benefit.

- Upstream `de38ef28`: Smart Schedule price ceilings can vary by departure
  weekday per logical EV. A capped grid window needs a finite current tariff;
  existing Time Critical, demand and physical limits remain separate. Preview,
  site planning and live authorization read the same saved ceilings. A staged
  settings edit invalidates old plans, but the API publishes the new policy
  only after the owning store confirms the save. Both logical profiles, legacy
  Android departure fields and the physical charger boundary are preserved.
  Scheduled and Price-Level share price/protection validation without changing
  Charge now or Optimize timing. No deployment or hardware testing was performed.

- Upstream `44c6e5b3`: the Solar Surplus dashboard editor exposes the already
  supported grid-meter and direct measurements, accepts fractional export prices,
  and shows the configured tariff unit. It posts only changed settings through
  the same authenticated API; calculation and shared charger guards are unchanged.

- Upstream `bed952c0`: Cost Neutral can redistribute already-emitted EV sources
  through permitted lanes, or move a home battery's solar share to a solar-only
  EV when the battery is allowed to use the same grid import. No action, site
  load, import limit, or charger authority changes. In a joint projection with
  7 kW solar, 3 kW home load and a permitted 10 kW grid battery charge, the
  selected logical EV kept 2.0 kWh of planned solar energy instead of a degraded
  zero-EV schedule. A final charge block still rejects the exchange. This is not
  an observed benefit on the installed Cost goal or evidence of physical delivery.

- Upstream `2c5fe250`: the joint Cost and Cost Neutral solve models household
  PV first; EV solar and battery solar share only the remaining budget. In a
  6 kW solar / 2 kW house projection with battery grid charging disabled, the
  selected EV still plans 1.5 kWh from solar by departure, the battery charges
  at 1 kW, and grid import is zero. Previously Cost showed 2 kW of unintended
  import and Cost Neutral could reject the EV plan. Grid-funded battery charge
  remains available only when permitted; separate curtailment is unchanged.

- Upstream `72683ee2`: with switch-only Price-Level priority enabled, Generic
  starts and resumes require the full configured draw to fit fresh site import
  headroom and any current exact-profile EV allocation. Check after wake/reset
  at the actual switch write, then recheck the selected profile, lease and
  adopted opportunity. A report received during preparation does not confirm
  the later switch-on. A 7.680 kW switch stayed off with 7.679 kW of headroom or
  selected EV allocation and started when both fit. No plan creation, EVAC
  control, or Android contract changed; this is mocked dispatch evidence.

- Upstream `236f6c21`: standalone Solar Surplus on Generic and EVAC respects
  that EV's enabled Smart Schedule SoC target. Both ordinary admission and
  the shared solar opportunity reject an at-target or unavailable reading;
  the physical write rechecks the selected EV's own reading. Active shared
  sessions use the existing stop fence with the captured runtime and lease.
  Smart Schedule solar windows, disabled targets, and Tesla limits are not
  changed. No new planner or Android fields were introduced.

- Upstream `f1506ed0`: running Generic and EVAC solar control records applied
  rate changes and withholds ordinary raises when a timestamped site sample
  is known to predate settling. In the offline dispatch replay the first
  12 A write remained, but the second 16 A write based on the cached site
  reading did not go out. A settled reading allowed 15 A; surplus and phase
  cuts still reached the adapter at 7 A. Untimed inputs retain their existing
  behavior. The adopted allocation and separately guarded solar trials stay
  in charge of their own decisions. Keep the ordinary raise-only timestamp
  separate from the older deficit-settling marker: a fresh severe deficit
  during trial rollover must still dispatch the normal fenced Stop.

- Upstream `e5cc4f9a`: ordinary Profit Max export below the stored acquisition
  price can use an affordable later refill, bounded by the allocated solar or
  permitted grid/rebate charge after losses. The unified solve subtracts
  household demand and the selected EV's allocation. In the comparison it
  retained 1 kWh of EV energy and planned 0.8464 kWh of export instead of zero;
  stale or blocked replacement still disallows export. Greedy has separate
  bounded fallback coverage; the installed coordinator still uses native
  fail-closed behavior rather than greedy when the LP cannot solve.
- Upstream `980d19c1`: the greedy fallback now protects higher-value home
  load before a later refill and counts only actually assigned replacement
  energy. In the comparison it planned 0.18 kWh of export instead of 3.22 kWh
  and kept the intervening household period at zero import. The installed
  HiGHS path already kept that behavior; no coordinator change.

- Upstream `60ef6b75`: local replay checks native self-consumption against
  the applicable hardware floor and non-manual export against the optimizer
  reserve. The exact trusted recorder's fixed state inventory does not freeze
  solver-only methods; unknown or changed dynamic lookups still do. This is
  offline comparison only and does not alter capture, HA control or Android.

- Upstream `66cb430a`: Away Mode pauses the saved Cost Neutral budget and
  resumes it on return. Both transitions use the existing economic-plan
  revision and replan guard, without reloading the entry or transferring
  live battery/charger ownership. The optimizer still applies export and
  reserve limits and uses the same joint EV planner. The dashboard separates
  the saved goal from the temporary Standard policy.

- Upstream `9bd15fbd` and `866a33daf`: the fail-closed HiGHS planner can retry an
  infeasible command-mode projection at the lower, projected Charge By Time
  charge level, including when Disable Idle is off.
  The retry retains the joint EV allocation and all existing power and reserve
  constraints; an unsuccessful retry still returns the native hold, without a
  new EV allocation. The saved target is unchanged and the miss is reported.

- Upstream `e7f7850b`: the optional Cost Neutral free-charge preference has
  a three-second allowance per attempt and 12 seconds shared across the cycle;
  primary solves and the joint EV allocation keep their original gates. A mode
  change supersedes the old solve and unissued commands, coalesces a replan,
  and retains live device ownership and recovery. The dashboard uses the
  existing optimizer status message; Android fields and licensing are unchanged.

- Upstream `fb9aa857`: a timed-out optional Cost Neutral settlement rerun
  retains the proven joint plan under the original limits. A failed staged
  reserve rerun retains the reference only when it used the current reserve
  and did not depend on an override. The prospective reserve is not applied.

- Upstream `db147b78`: a timed dashboard Solar Only session already holding
  the selected loadpoint can respond to live surplus without inheriting a
  zero rate from Smart Schedule. In the shared Generic and EVAC fixture, 3.84 kW
  of measured export requested 16 A instead of zero; no-surplus and automated
  Smart solar cases still withheld start. The adopted plan, physical write
  guards and Android contract are unchanged. This is not hardware readback.

- Upstream `b213a733`: reconcile a continuous proportional discharge from its
  opening energy mix when SOC arrives in steps. Unchanged SOC still defers
  to measured energy; a missing sample, capacity change, new charge, or
  solar-specific export ends the episode. Metered export debits and the
  persisted inventory schema are unchanged. A 6 kWh final inventory retained
  0.60 kWh solar rather than 0.47 kWh in the same stepped-SOC fixture.

- Upstream `5bafb3ed` and `251b73db`: supported Smart Schedule transitions and
  bounded start refusals use a dedicated local INFO logger, including on
  default WARNING installs. The new lines use fixed decision text and the
  logical slot or supported physical type; they include no raw vehicle ID,
  location, or exception. They have no command authority or remote delivery.

- Upstream `063d6ed6`: the legacy Solar Surplus status and price
  recommendation use measured EV draw near the site sample, never a requested
  current or the legacy display power fallback. The direct method preserves
  EV-exclusive Home Load and declines unavailable readings. Identical Generic
  and EVAC fixtures changed the displayed surplus from 0 to 3.0 kW, without
  changing API fields or charging control.

- Upstream `69efa4fc`: a running Solar charger can keep its already-reduced
  rate while the same recent site reading still includes its prior draw. The
  exact Generic or EVAC meter must confirm enough load was shed; the evidence
  is limited to the same session and sample, and never authorizes a Start or
  raise. A changed site reading, lower optimizer limit or zero, battery
  discharge, phase control or a pending Stop still follows the existing rules.
  The direct method leaves EV-exclusive Home Load untouched.

- Upstream `873f3046`: a measured near-zero PV reading reports no solar
  generation in the existing export-price pause branch, while missing PV and
  daytime readings keep the real price reason. The pause, stop and retry
  behavior, price authorization, and economic allocation are unchanged.

- Upstream `5bdfd2d7`: after valid data, the exact running Generic/EVAC session
  can coast for up to 15 minutes through missing EV SoC or tariff inputs used
  by Solar Surplus, Smart Schedule, Price-Level, or Scheduled charging. Cached
  logical EV SoC is not live proof. This hold neither starts nor resumes a
  charger, changes its positive current, nor authorizes a new plan or source.
  A changed lease, selector, or applicable policy ends that hold; independent
  demand, availability, allocation, and stop guards still apply. Android
  request and response fields are unchanged.

- Upstream `8bb9d8b3`: missing plug/location telemetry cannot cancel a
  verified running Generic or EVAC session while fresh power at its exact
  loadpoint confirms draw. Explicit disconnection, an actual away reading,
  a selector change, or a stale sample does not get that exception.
  It grants no planning eligibility or start permission, and does not relax
  tariffs, demand windows, mode transitions, or physical stop verification.

- Upstream `1f427b5a`: Smart's own missing-tariff refusal can retain the
  exact running solar-window or previously free-grid session. It cannot
  extend a paid window that ended, renew free-grid authority, grant a new
  allocation, change sources, or bypass live demand/physical limits.

- Upstream `16e6d855`: the provider forecast tail uses the preceding day's
  estimated price shape instead of repeating one final price. Short or
  sparse series keep carry-forward. Actual provider/Android display coverage,
  signed export settlement, and EV eligibility masks remain distinct from
  the full-horizon solver input. This does not create a second forecast or
  a dispatch permission from an estimated price.

- Upstream `4367372a`: the existing energy-update listener feeds valid
  paired SoC/power acquisitions to the closed-cycle learner between solves.
  Passive gaps do not discard the cycle, while solve-time stale rejection,
  acquisition deduplication, capacity/topology checks and the existing
  coalesced checkpoint remain. A recorded cycle does not enable the learning
  application toggle or revise an already adopted plan.

- Upstream `4c2ce462`: the dashboard Run for presets save to the existing
  Force Charge and Force Discharge selects when offered, one write at a time.
  Reopened cards follow the saved Charge duration, including non-chip values,
  until a chip is picked. The separate Hold/Self select and Custom minutes
  stay intact. The 8h/12h quick picks still send the selected time from the
  card but are not saved as switch defaults; service protections are unchanged.
  Check both select options before writing; save Charge first and do not touch
  Discharge if Charge is refused. The card warns on an incomplete save and
  shows differing live switch defaults even after reopening. A later preset
  can retry both; no automatic rollback overwrites another client's settings.

- Upstream `5a7964bf`: a manual discharge keeps its own export permission in
  the plan below the optimizer reserve, only within the user timer and the
  existing site, AC, battery power and hardware reserve limits. Automatic
  slots still pass reserve recovery, and the optimizer does not dispatch a
  projected manual action. Do not assume Powerwall-specific charging from
  solar above the export limit on Sigenergy.

- Upstream `b67b7ebe`: below the optimizer reserve, daytime slots that look
  profitable but cannot yet sell can contribute allowed solar recharge toward
  a later sale. Admitted export slots still contribute no recharge; profitable
  bids do not become assumed grid refills. Keep the per-slot reserve, hard
  charge blocks, tariff and import-credit gates, and live export checks;
  a forecast refill is not proof of delivered charge.

- Upstream `cad7be4c`: estimate the acquisition cost of exportable stored
  energy without pricing the unknown-origin portion held below the minimum
  automatic sale floor. Auto-Apply's manual reference floor can be lower
  than the opening reserve. The estimate does not prove zero-cost origin or
  change reserve, export permission, or dispatch limits. A partially caught-up
  SOC sample no longer undoes ordered measured home use or solar export;
  real telemetry gaps, a rise in SOC, and lower-than-meter levels still
  reconcile conservatively. The fork has no upstream controlled-calibration
  reserve override to refresh.

## Custom import tariff allowances

- Upstream `4d34243b`: a delayed reset of the site's known daily import
  counter no longer disables a custom tariff's remaining allowance if the
  total falls by more than 10% and no eligible window overlaps the interval.
  Keep settled usage and earlier faults; small corrections and resets that
  could hide eligible energy still disable the allowance. Flow Power's
  existing reset policy, lifetime counters, and CovaU are unchanged.
  Keep the quota dependency with the adopted schedule, and recheck the
  current slot, tariff and measured balance before a dependent charge or
  refresh, including after the Sigenergy connection wait. This does not
  change manual control or prove physical import.

## Directly coupled files

- `custom_components/power_sync/automations/shared_loadpoint.py`
- `custom_components/power_sync/automations/actions.py`
- `custom_components/power_sync/automations/ev_charging_planner.py`
- `custom_components/power_sync/automations/external_session_reconciler.py`
- `custom_components/power_sync/automations/ev_ownership.py`
- `custom_components/power_sync/automations/ev_charging_session.py`
- `custom_components/power_sync/automations/shared_loadpoint_diagnostics.py`
- `custom_components/power_sync/automations/ev_vehicle_capacity.py`
- `custom_components/power_sync/config_flow.py`
- `custom_components/power_sync/frontend/power-sync-strategy.js`
- `custom_components/power_sync/__init__.py`
- `tests/test_shared_loadpoint_*.py`, `tests/test_shared_logical_vehicle_api.py`,
  `tests/test_ev_vehicle_capacity.py`, `tests/test_config_flow_weather_options.py`,
  `tests/test_auto_schedule_settings.py`, `tests/test_external_session_reconciler.py`,
  `tests/test_android_app_contract.py`, and
  `tests/test_android_app_multi_vehicle_contract.py`

Run `python scripts/private-fork/validate_local_architecture.py` for the
read-only deterministic gate, or `scripts/private-fork/run_private_tests.sh`
for the focused suite.
