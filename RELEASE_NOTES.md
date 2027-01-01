<!-- release: v2.12.2261-nir.3 -->

## Keep the planned battery priority when solar drops

- When the EV and Sigenergy home battery are charging together on free or negative import, PowerSync can reduce the battery's extra, solar-backed charging within the same slot before throttling the EV. It still protects the planned battery charge and applies the existing grid and charger limits.
- At a tariff rollover, PowerSync still rejects a joint plan made with an outdated Price-Level EV request, but waits for a fresh EV policy decision instead of immediately solving the same request again.

<!-- release: v2.12.2261-nir.2 -->

## Use solar to supplement negative-price grid charging

- With native Sigenergy PV production control enabled, PowerSync no longer uses the inverter's grid-only battery charge limit as the total the battery can accept. An acknowledged charge on an attested hybrid can leave room for solar above the available grid input without opening export.
- When the joint plan allocates power to the EV, the live battery command now leaves room for that allocation instead of claiming it for the home battery. Only measured solar can support an increase beyond the remaining grid headroom, and the command falls back when that solar disappears. The existing site limit, charger controls and Spread Import limits are unchanged.

<!-- release: v2.12.2261-nir.1 -->

## Battery planning, shared EV charging and dashboard history

- With **Learn battery efficiency** enabled, the optimiser can learn low-load overnight battery losses. After enough qualifying observations, it can reserve extra stored energy before selling so the battery can still serve the house until refill. The Battery Power Forecast shows the measured and applied loss; the allowance does not create fictitious house or EV demand or authorize grid charging on its own.
- When the battery starts below the export reserve, the optimiser can count forecast solar in daytime slots that are not yet allowed to export. That can recover a later sale if the battery recharges. Profitable export bids do not become assumed grid refills, and live export and reserve checks still apply.
- A custom import allowance can survive a confirmed daily meter reset outside the eligible window while preserving settled usage. PowerSync rechecks the current allowance, tariff and plan before sending or refreshing a battery charge that depends on the allowance. Ambiguous resets remain blocked; manual control and other tariff paths are unchanged.
- With the home battery just above the selected car's battery-use floor, the joint optimiser no longer falls back merely because of that narrow margin. It can keep the car idle at the floor and still allocate later solar if available. The car's allowed sources, minimum current and shared-charger safeguards are unchanged.
- PowerSync keeps up to 30 days of observed temperatures from the primary weather entity locally for household load forecasting. Home Assistant Recorder wins where they overlap. Changing source or units does not mix histories, and removing the integration entry removes its archive.
- The Cost Neutral daily target accepts four decimal places, matching the existing API precision. Hardware backup reserve help now explains that the value should match the battery's own setting: saving it does not immediately write to the battery, but a later restore can use it.
- In the Optimiser plan, each past 15-minute battery block shows its dominant recorded activity, so a brief pause does not blank the entire block. Missing data stays blank. Time labels spread out on narrow charts, and the separate, exact recorded and planned EV spans are unchanged.
- Open the existing local history chart by tapping a Home, Battery, Grid or Solar label in **Energy since midnight**, or its matching daily total in **Today so far**, when the corresponding power sensor is available.

No settings migration is required. Verified offline; publication does not install PowerSync, restart Home Assistant or operate any devices.

<!-- release: v2.12.2237-nir.6 -->

## Keep hidden-solar tests out of EV charging history

- A bounded hidden-solar test from idle on a shared Generic or Sigenergy EVAC loadpoint is no longer reported as an EV charging session. Tests that stop without qualifying for normal charging do not send a start push, create a charging-history entry, or appear in the Plan chart's EV charging band.
- When the same test verifies a rate that can continue under the normal charging rules, PowerSync begins reporting at that point and sends the usual start notification once if enabled. There is no extra Stop or Start.
- Raw charger measurements, actual site energy totals and discovery diagnostics are unchanged. Existing history is not rewritten. No settings migration is required.

<!-- release: v2.12.2237-nir.5 -->

## Retained Heat: separate household use and update overnight AC demand

- On eligible Model 1 nights, estimate non-AC consumption from paired household and AC history without applying whole-house temperature and recent-use adjustments. This can lower the household forecast.
- For sustained extreme heat, raise the initial AC estimate by up to 4 kWh. From 20:30, completed evening observations replace the afternoon estimate rather than adding another allowance.
- From 00:30, use completed hourly AC consumption and temperature trends to revise remaining demand up or down on subsequent forecasts. The historical AC component remains a floor. Missing observations keep the previous estimate.
- Forecast diagnostics distinguish measured AC, remaining AC, non-AC demand and the net household change. Off, Model 2 and Away Mode retain their existing load behavior.

Existing Model 1 setups require no migration. For the indoor trend, optionally select a bedroom temperature sensor with hourly Recorder statistics in °C under Advanced settings → Weather & solar forecast. Without it the update uses AC power and outdoor temperature. Configure before 21:30 for the evening reference.

Publishing does not install PowerSync or restart Home Assistant.

<!-- release: v2.12.2237-nir.4 -->

## Smoother EV handovers and negative-import PV control

- Native Sigenergy EVAC Solar recovery uses the selected vehicle's effective electrical settings, matching the settings Price Level uses for a running handover.
- A running Solar Surplus or Price Level session is not stopped just because the incoming controller lacks fresh physical readback. Existing mode and safety limits remain in effect.
- When the optimizer declines a Price Level purchase, a verified solar-fed session can wait briefly for its own Solar Surplus allocation and transfer without Stop/Start. A lower authorized current is checked before transfer; a session without supported supply still stops.
- An already verified native PV cap can stay in place for up to 90 seconds after a confirmed negative import quote expires. This does not delay a planned return to self-consumption. Under a confirmed negative price, verified PV First mode and fresh site measurements allow PV control without a new battery charge acknowledgment for that tariff slot. Export curtailment remains separate.

No settings migration is required. Publishing does not install PowerSync or restart Home Assistant.

<!-- release: v2.12.2237-nir.3 -->

## Solar Surplus handover at zero or negative import prices

- A running Solar Surplus controller no longer replaces a fresh, eligible grid-backed Price Level request while the optimizer is evaluating it. The EV can continue at its supported solar rate until Price Level has a usable allocation. When the existing charge meets the incoming mode's checks, Price Level can take over without stopping and restarting the charger.
- Positive-price arbitration, battery and grid limits, and hidden-solar discovery are unchanged. This release includes the import-price transition fixes from `v2.12.2237-nir.2`.

No settings migration is required. Publishing does not install PowerSync or restart Home Assistant.

<!-- release: v2.12.2237-nir.2 -->

## EV charging and solar through import-price changes

- A verified running Smart Schedule charge can hold or reduce its rate for up to 90 seconds after an Amber import price expires, until the next confirmed price arrives. This does not authorize a new Start or an increase, and live power limits still apply.
- During a confirmed nonpositive import price, eligible Smart Schedule can be allocated charging in the current optimizer slot even without a draft window. Price Level can qualify when Smart has no executable allocation. A verified same-session transfer from Solar Surplus or Price Level Recovery to Smart can keep the charger running.
- Price Level Opportunity can preserve a supported running rate while an independently eligible new price is being solved. A committed zero or lost source permission still stops it. When Opportunity finishes and Recovery has no executable allocation, a confirmed idle charger can be released for another mode.
- Negative-import solar control preserves PV while there is no acknowledged battery charge command. With confirmed PV First and a current battery charge command, the PV limit uses live site demand and usable battery intake, including the case where a full battery takes no charge. The export cap remains separate.
- EV rate calculations distinguish an acknowledged native charge ceiling from a larger battery plan, and log the live power budget and reasons behind reductions and holds.

No settings migration is required. Publishing does not install PowerSync or restart Home Assistant.

<!-- release: v2.12.2237-nir.1 -->

## Away Mode, battery export, and EV charging protections

- Away Mode uses the household's observed half-hour pattern where there is enough history. With Cost Neutral selected it temporarily plans as Standard, shows the saved selection and active policy separately, and resumes Cost Neutral on return. Reserve, export limits and export permission still apply.
- Energy of unknown origin held inside the automatic sale reserve no longer raises the estimated cost of the energy available to sell. Lagging battery percentages no longer relabel already measured home use and solar exports as unknown energy. Manual discharge keeps its own plan projection below the software reserve without granting automatic export.
- Smart Schedule's Meet Deadline can buy only the missing energy alongside solar when necessary, even above the normal price limit. No-grid, demand, site and charger limits still apply. Read-only Smart previews use the charger's real power steps, account for other eligible loadpoints, and reserve only the supported amount of planned home-battery solar charge. A preview never changes the adopted plan.
- Automatic grid EV charging pauses during a confirmed Sigenergy outage unless opted out. An additional default-off option also stops supported manual, Boost and Solar Surplus charging. Shared Stops still require confirmed idle; returning grid power does not restart an external charge.
- Shared Solar charging requalifies from confirmed idle rather than using surplus from before a pause. The same stale site reading no longer causes repeated cuts after the charger meter confirms the reduction. Ordinary Solar Surplus can optionally pause without waiting out the stop delay if measured surplus is insufficient and the Sigenergy battery is discharging. A running standalone native EVAC can test one extra amp to reveal hidden PV with a full battery and zero export, without starting a car or opening export.
- Automatic Smart starts respect the existing manual Stop hold. Slow manual or policy Starts may complete after the HTTP request is accepted, but not after losing their original authority. Acceptance does not mean the car is charging.
- Small gaps in Home Load no longer hide reliable daily or monthly average cost. The Today card identifies material gaps. Manual battery Run for presets save to both supported Force switches, and optimizer diagnostics distinguish a zero target from a real mains limit.

No settings migration is required by this release. Verification was offline. Publishing does not install PowerSync or restart Home Assistant.

<!-- release: v2.12.2211-nir.1 -->

## Per-car charging settings and steadier charging alongside a Sigenergy battery

- In the Home Assistant EV panel, **Car settings** now lets you edit Solar Charging, priority, minimum and maximum current, phases and voltage for saved Generic and Sigenergy EVAC profiles. Saving does not switch vehicles, start charging or transfer control. On an older profile, a minimum or maximum current edit from Android now takes effect even if an older saved value was overriding it. Editing one limit leaves the other unchanged.
- With **Yield** selected, Scheduled and Price Level charging leave a verified external charge alone on the shared charger. While a previous Stop awaits confirmation, an eligible retry keeps the original lease and issues no new command.
- On a standalone Generic charger, grid-eligible Price Level can take over an already-running charge without replaying Start. It needs consistent charging feedback from the current switch-on period, at most one hour old; a previous Stop requires a later switch-on and corresponding feedback. Shared charger and new Start checks are unchanged.
- When the optimizer has already committed more grid power to the Sigenergy home battery than the planned reserve, managed Generic and EVAC charging can slow to protect that commitment. A pending Start or idle handover waits for a fresh budget if the commitment changes. Conversely, if the site import limit temporarily reduces the battery command below its plan, the EV no longer treats that as taper. After the command recovers, PowerSync holds the space briefly for the battery to ramp up before letting fresh readings show whether spare power is available.
- A running managed EV can hold its rate through up to 100 W of import meter noise when fresh, matched readings show that the home battery is charging more than 200 W above its reserve. This cannot start or speed up the car. Larger overruns, no-grid and per-phase rules, lower EV allocations and battery shortfalls keep their existing protections.
- Priority battery export can account for a later solar refill already in the optimizer plan even when a separate grid refill is scheduled. Reserve, tariff, export permission and live device checks still apply.
- The Battery Health card no longer claims every pack contributed to the source-reported capacity when individual readings are incomplete. Capacity and health calculations are unchanged.

No settings migration is required. Verified offline; publishing does not install or restart Home Assistant.

<!-- release: v2.12.2187-nir.5 -->

## Smart Solar restarts, idle handoff, and Solar planning refreshes

- A paused Smart Solar controller needs an approved allocation for the current interval before it can restart. A later forecast row cannot restart the charger just because its time has arrived.
- When Smart Solar is confirmed idle after an optimizer pause and has no executable allocation, it yields live priority. Standalone Solar Surplus can qualify under its existing rules while Smart still plans for the departure.
- A valid battery-percentage update alone no longer discards an in-flight plan for the selected standalone Solar Surplus EV. Optimize economically queues a refresh using the latest reading; Use available surplus uses it at the next normal solve. Existing charge-continuation and safety rules are unchanged.

No settings migration is required.

<!-- release: v2.12.2187-nir.4 -->

## Solar Surplus charging and session history

- Use available surplus can allocate solar to the selected shared EV now even if its battery percentage is unavailable. Only the current slot is added; household demand, battery protections and live charging limits still apply.
- Under zero export, a short-lived increase in household demand during a failed solar test no longer counts as a later load drop. A retry based on lower household demand must be supported by sustained readings while the charger is idle.
- Charging history starts when the charger confirms the session, not when the controller starts waiting. A long wait no longer causes stale cleanup to drop the first confirmed charge.

No settings migration is required.

<!-- release: v2.12.2187-nir.3 -->

## Steadier Smart charging and solar for planned departures

- Near a tariff boundary, the optimizer can keep a verified paid Smart session at the charger minimum instead of stopping and restarting for the next paid slot. The solver moves only the equivalent energy from that adjacent slot, under the same site, battery and deadline constraints. It cannot start or resume charging on this continuation.
- Shared Battery Boost sessions use the existing meter tolerance to verify or keep an already-delivered minimum. The tolerance does not increase the planned grid budget or authorize a higher current.
- The running paid Smart price check uses the selected physical charger identity, and waiting for optimizer allocation no longer invalidates an otherwise current solve.
- Smart departure planning considers PV left after household demand, even when its grid price limit blocks grid charging and standalone Solar Surplus is disabled or would reserve the PV. The optimizer weighs that PV against battery charging and export. The live charger still requires an adopted allocation and measured supply.

No settings migration is required.

<!-- release: v2.12.2187-nir.2 -->

## Keep verified Smart Schedule sessions steady across brief data gaps

- A verified, already-running paid Smart Schedule session can ride through a brief missing Amber price without starting or raising charging. Replacing the plan cannot restart that grace period. If fresh measurements support only a lower valid current, PowerSync can reduce to it rather than stop.
- When a lower confirmed Amber price arrives before the replacement solve, PowerSync can briefly defer a stop based on the older forecast. The new solve still decides, and tariff, site, battery and session protections still take precedence.
- If measured supply drops just below the charger's minimum, Smart Schedule can request a fresh solve with a grid top-up capped at the shortfall. The request cannot authorize a charger command on its own.
- A brief unknown shared-vehicle selection keeps the last known demand pending for planning only. The old allocation cannot command the charger; a confirmed selection and a fresh plan are required.

No settings migration is required.

<!-- release: v2.12.2187-nir.1 -->

## Safer scheduled updates, steadier EV charging, and Solcast restart reuse

- Scheduled HACS updates compare the cached listing with the latest published fork release, and request the newer exact version from the verified fork entity. If GitHub is unavailable, a verified, explicitly pinnable HACS tag still works. The scheduler confirms the requested download finished before clearing its Repairs warning or restarting. A refused or unconfirmed download leaves a warning instead of restarting an older one. An existing warning also stays if the fork's update entity cannot be verified.
- Turning off Smart Optimization stops the optimizer and attempts battery cleanup before reloading. If EVAC delays reload, switching on again can resume the loaded optimizer without dropping charger Stop protection. Separately, disabling optimizer battery export or grid charging withdraws that permission immediately: the optimizer attempts to release its matching active force without waiting for a new plan, and outdated work cannot renew that force. Manual battery control is unchanged.
- A standalone native Sigenergy EVAC can show and use its own Home Assistant EV battery percentage and fallback sensors. Configure them under EV Charging → Generic charger with Generic charger control off. With configured sensors but no valid reading, Smart Schedule waits rather than assuming 50%. Shared EVs keep their individual sensors.
- A grid Smart Schedule session retaining control at 0 A shows waiting when there is no fresh evidence of charging. Ordinary Scheduled charging no longer repeatedly toggles “Keep home battery for the house” when a Start is refused before dispatch. A permitted attempt still requests the hold before the charger command; inverter confirmation remains asynchronous.
- Running Generic or Sigenergy EVAC Solar Surplus charging waits for the site meter to reflect its last rate change before raising the rate again. Reductions and fenced Stops still apply, including a severe shortfall during a trial at optimizer-slot rollover.
- The built-in direct Solcast client can reuse a complete, matching forecast saved earlier in the same UTC day after restart, without advancing the next poll or counting elapsed solar as remaining. The full-day total, HA Solcast integration and configured proxy cadence are unchanged. Quota notices identify the local midnight UTC reset without promising a reset time for provider refusals.

No settings migration is required. Verified offline; this GitHub publication does not install or restart Home Assistant.

<!-- release: v2.12.2152-nir.8 -->

## Keep proven live Solar charging and check the battery reserve to the slot end

- An already-running native EVAC in Solar Surplus priority can keep its current rate when a smaller positive forecast allowance arrives but fresh measurements still prove the rate fits. This does not start or raise charging or change the forecast. A real solar shortfall, protected battery charging or export, a stop or a site limit still takes precedence.
- When Sigenergy starts or continues a planned export partway through an interval, the live reserve check uses the time remaining. If export is only safe for that shorter interval, the existing boundary controller ends the forced discharge unless a new live check grants further export. The reserve floor is unchanged.

No settings migration is required.

<!-- release: v2.12.2152-nir.7 -->

## Value surplus solar before choosing evening export and overnight holds

- In ordinary grid-enabled cost optimization, forecast PV can refill the home battery in eligible low feed-in price intervals without authorizing paid grid refill or bypassing explicit charge blocks.
- Before adopting a converged schedule, give near-term household holds and evening export eligibility a bounded second look. Keep the alternative only when the rendered commands are cheaper at known tariffs, preserve ending battery energy and EV delivery, and pass the source and physical limits.

No settings migration is required.

<!-- release: v2.12.2152-nir.6 -->

## Keep Solar Surplus charging after the home battery fills

- Stop counting planned battery watts as live demand when fresh Sigenergy readings show a full battery no longer accepting charge. The EV controller still responds to actual grid import and battery discharge.
- Judge the one-amp recovery test on paired power readings that account for changes in household load and small export. Keep existing charging protections, session checks and rollback when an increase cannot be verified.
- For running, solar-only charging on an attested native EVAC with a full home battery and zero export, the optimizer uses fresh measured house demand in the current interval when available. The inverter's AC rating and all later forecasts stay unchanged.

No settings migration is required.

<!-- release: v2.12.2152-nir.5 -->

## Coordinate Solar Surplus and Sigenergy battery charging under zero export

- A priority Solar Surplus opportunity fits inside the hybrid's AC capacity left after household demand, instead of preserving EV watts by shifting household demand to the grid. Native DC battery charging remains outside the AC output budget.
- An idle zero-export Solar monitor uses bounded discovery without publishing its configured maximum as present demand. Above the configured battery floor, a load-only test can share solar being absorbed by the battery in ordinary self-consumption without opening export or treating a forecast as a sustained charging grant.
- A running Solar controller separates an unsettled EV/battery transition from a measured shortfall. A fresh battery target cannot repeatedly manufacture a large EV cut from a sample taken before the transition. Charger, site and source checks still apply.

No settings migration is required.

<!-- release: v2.12.2152-nir.4 -->

## External EV charging no longer inherits idle Solar Surplus ownership

- An idle Solar Surplus monitor is not a physical Start. If the charger begins drawing independently, the monitor no longer prevents External Override from stopping an unapproved charge. Yield remains hands-off, and an allowed charge can still be adopted without restarting it.
- A real Start awaiting confirmation, a paused managed session, and a verified no-stop handover are not treated as an idle monitor. Smart Schedule and Solar Surplus keep the same managed charging session when they hand over without a restart.

No settings migration is required.

<!-- release: v2.12.2152-nir.3 -->

## Charge Now respects measured solar and preserves running Solar Surplus

- **While Solar Surplus is charging:** An all-solar forecast no longer lets Charge Now take over the shared charger or stop the Solar Surplus session. An approved paid grid top-up can still take over when the existing handover checks pass.
- **Starting under zero export:** If the existing Solar Surplus load test measures less PV than the charger needs, Charge Now can use that measurement in a fresh optimizer decision. It waits for verified idle after the test, a matching paid allocation and current site checks before starting. The charger, site and home-battery protections still apply.

No settings migration is required.

<!-- release: v2.12.2152-nir.2 -->

## Price Level uses measured solar before buying a top-up

- With Solar Surplus enabled, Price Level can find additional solar under native zero export at an approved start or with a brief, guarded one-amp test while charging. This does not open export. PowerSync checks separate site and charger readings and protects household demand, the home battery's agreed charge and electrical limits.
- Optimize Timing reconsiders a measured change once per optimizer slot instead of solving again for every cloud. A prior grid allowance cannot increase the approved total; a higher rate with paid import needs a fresh allocation. Charge Now recalculates the grid power needed for its current target.
- A running Solar Surplus session keeps its plan while PowerSync compares a paid top-up. A verified, compatible transfer can keep the same charging session and current. A paid Sigenergy top-up needs confirmation of the existing battery no-discharge hold; the hold still permits charging the battery. A verified decision to buy no power releases an unneeded Price Level session.

No settings migration is required.

<!-- release: v2.12.2152-nir.1 -->

## Smarter EV charging and Amber export planning

- **Smart Schedule:** With a fixed departure, Cheapest takes equally valuable solar first and schedules equally priced paid grid top-ups closer to departure. Free energy and plans without a departure still charge early. Learn no longer suggests a lower target than the one you saved; you can still lower it yourself.
- **Shared charger:** Smart Solar uses the car's allocation without taking the battery share reserved by the same plan. Disabling Sigenergy EVAC stops new EVAC work. A Generic replacement waits until the outgoing charger is confirmed idle; unplugging is not required.
- **Manual charging:** Dashboard Start offers **Keep home battery for the house** in Limited Grid + Solar and Full Grid + Solar. The choice is for that session. In Cost Neutral, an adopted shared grid-only Smart slot needs a verified Sigenergy battery hold; it will not start that allocation if Disable Idle prevents the hold.
- **Optimizer:** Manual battery exports are forecast at the rate the site can actually export, not the requested rate; automatic control resumes from a fresh plan. Charge By Time can keep a verified plan that falls short rather than drop it when the optimizer alternates between plans. The saved target is unchanged.
- **Maximum grid import:** Blank removes the custom site cap, not hardware limits. Zero blocks planned grid import while allowing solar charging; it cannot prevent unavoidable household import. Old saved zeros that meant no custom limit are cleared. Set a deliberate zero in Home Assistant or the PowerSync dashboard; older Android clients still use zero to clear the cap.
- **History:** The generated Optimiser card distinguishes measured solar charging from generic Charge. EV session history estimates grid and solar costs separately when site readings support the split, without pricing the unexplained share or counting the same grid import twice.
- **Amber Forecast Confidence:** On when no choice was saved. It may export earlier rather than wait for a forecast spike, and can miss a real later spike. Saved off stays off; switch it off in Optimiser settings for the old preference. Tariffs and dispatch safeguards are unchanged.

<!-- release: v2.12.2118-nir.6 -->

## Inverter AC input and Solar Surplus continuity

- Battery charging now accounts for the hybrid inverter’s AC input limit separately from the site's total import cap. The attested SigenStor EC 10.0 SP AU is recognized at 10 kW when matched to the same plant; other attested installations can enter a verified AC input rating under Grid and Site Constraints. The house and AC EV charger still draw under the site cap, and PV can lift battery charging above the AC input limit. Negative-price PV curtailment and charge dispatch use the same limits.
- When Solar Surplus takes over an already-running Sigenergy EVAC charge, it keeps the verified current while a matching optimizer allocation is pending, subject to live surplus and the existing stop protections. A matching optimizer decision still governs the slot once applied.
- After a Home Assistant restart, a verified running Solar Surplus session is reattached without another Start or a rate increase. Brief grid or battery support does not make it an external charge. The usual Solar Surplus policy still decides whether to hold, reduce or stop.

No settings migration is required.

<!-- release: v2.12.2118-nir.5 -->

## Keep Solar Surplus charging through an inconclusive rate test

- If a running Sigenergy AC charger cannot verify a one-amp solar test while waiting for the next optimizer decision, PowerSync can return to the previously supported rate, or lower it further when fresh site measurements require it, instead of stopping the whole charge.
- This is a reduction only. It cannot start charging, approve the experimental increase, override a current optimizer refusal, or bypass battery, site or charger limits. Missing or unsafe measurements still use the existing guarded Stop.

No settings migration is required.

<!-- release: v2.12.2118-nir.4 -->

## Paid Smart Schedule charging across five-minute price changes

- The optimizer prices grid energy for the EV using only the time remaining in the current interval, matching the EV energy it can deliver. Site, battery and charger power limits are unchanged.
- For a shared charger already delivering a paid Smart charge, an accepted upcoming grid slot is reconsidered at its own price even if the advisory Smart draft drops it on an hourly average. This neither starts a charge nor overrides a fresh optimizer decision, the price cap, or a site or charger restriction.
- An approved paid Smart start can take over an idle shared charger without sending a redundant Stop when a fresh physical reading proves it is idle. An active charger or an uncertain reading still requires normal stop confirmation.

No settings migration is required.

<!-- release: v2.12.2118-nir.3 -->

## Smart Schedule charging at tariff and departure boundaries

- The site-specific solar forecast correction uses the time of the forecast period, not the time the optimizer runs.
- Smart Schedule considers the charging time left before a tariff change or departure, even when it is under six minutes. The tariff, site limits and charger minimum still apply.
- Vehicle location history can update future trip forecasts without erasing the selected, connected car's current optimizer allocation.
- Smart Schedule no longer treats an expired Amber quote as the current price. With the optimizer enabled, a new paid shared-charger start needs a current allocation for the selected EV. If Amber has already replaced the price used to approve the start, Smart waits for the updated plan. Existing running-session protections and charger limits are unchanged.

No settings migration is required.

<!-- release: v2.12.2118-nir.2 -->

## Precise battery reserves and Smart Solar charging

- Auto-Apply keeps the energy needed for household demand and the saved minimum without rounding each interval up to a whole percentage point. The displayed recommendation still rounds up. A later grid refill no longer relaxes protection for an earlier, unrelated export.
- Spread Export continues to respect each interval’s reserve rather than applying the highest reserve to the whole window.
- Smart Solar can use solar assigned to the vehicle that the home battery is absorbing without a planned charge. Generic and Sigenergy EVAC recheck the allocation and battery reservation before starting or increasing the rate.
- Standalone Smart charging returns to its previous behavior between paid windows. Optimizer-controlled handovers are unchanged.

No settings migration is required. The `power_sync` integration domain and Android `/api/power_sync/...` contracts are unchanged.

<!-- release: v2.12.2118-nir.1 -->

## Battery export planning and Smart charging

- Preserve evening export when midday PV is curtailed. Auto-Apply can ease an earlier export reserve only when the accepted schedule refills that same day; the hardware and manual reserves remain in force.
- Cost Neutral accepts an optional fixed target per local day. Blank retains the existing supply-charge target; zero is valid. Metered bills do not change.
- Keep a verified standalone Smart charge running across a short gap before a no-dearer grid window. For adopted Smart Solar, use PV assigned to the car rather than reserving it for an unplanned battery charge. Shared profile selection and charger ownership remain in force.
- Respect the live settlement export floor when a current Amber or Localvolts price undercuts the forecast. Profit Max can use fresh site readings in the current slot. The curtailment sensor shows the same price source as control, and detailed optimizer traces remain available live without filling the recorder.

Compatibility: the `power_sync` integration domain and Android `/api/power_sync/...` contracts are unchanged. Generic and Sigenergy EVAC retain one physical charger lease for the selected logical EV. The previously released Smart Schedule Charge from migration is not repeated by this update.

<!-- release: v2.12.2096-nir.10 -->

## Time-based export reserves and EVAC battery holds

- Auto-Apply now plans an export reserve for each interval. A later sale no longer blocks an earlier one when the battery can refill in between. The calculation credits planned battery charging rather than gross solar, accounts for household demand and EV use, and carries unmet requirements back into earlier slots. The selected minimum and hardware reserve remain protected. No spike override is required.
- Smart charging with a configured Sigenergy EVAC Battery Boost cutoff can keep the house in self-consumption at or below the cutoff. PowerSync checks live battery SoC before releasing an EV-only hold. Independent economic holds, manual commands and explicit battery protection remain in place.

No new settings are required. The configured EVAC cutoff must match the charger setting in mySigen.

<!-- release: v2.12.2096-nir.9 -->

## Earlier Amber prices and fewer brief household battery holds

PowerSync still plans ahead using forecasts. Before starting a new household Idle hold, it now waits for a plan that used the confirmed five-minute import price. If the price is still missing two minutes into the interval, it can use the latest valid plan. A price already being processed is not permission to start an older plan. Ongoing holds, exits, EV protection and battery trade rules are unchanged.

**Optional:** In PowerSync’s Amber Electric options, turn on **Use earlier confirmed prices from Home Assistant Amber**. Leave both sensors blank for automatic same-site matching or choose the native current import and feed-in sensors. This is off by default. PowerSync still retrieves its own prices and forecasts. The supplementary source only fills missing confirmations; matching reports do not request another optimisation. Direct WebSocket and Sigenergy export curtailment controls are unchanged.

<!-- release: v2.12.2096-nir.8 -->

## Keep overnight cooling in restart forecasts

A restart or history refresh late in a half-hour could drop the remaining overnight cooling allowance. The household meter already had enough data for that interval, but the matching hourly AC statistic was not yet available.

When there are enough fully paired historical samples, PowerSync now uses those same completed samples for both forecasts instead of using the interval it is still predicting. Missing historical readings still disable the correction. The saved nightly target, elapsed budget, cooling formulas and Idle settings are unchanged. Includes the battery and EV planning corrections in v2.12.2096-nir.7.

<!-- release: v2.12.2096-nir.7 -->

## Grid and battery planning with EV charging

- Record EV grid holds in decision captures without dropping the plan during strict replay.
- Treat Battery Boost as permission to use stored energy, not a requirement. With Idle enabled, eligible grid EV holds on Sigenergy prevent site discharge while still allowing solar charging. Battery-assisted charging uses normal self-consumption, not forced export. Manual commands and explicit battery protections stay separate.
- Distinguish the export reserve from the inverter’s self-consumption floor. Use planned future household demand and refills rather than a price spike alone to decide when to save energy.
- With No Idle enabled, allow one bounded extra joint solve for a cheaper household top-up. Retain the alternative only after checking cost, EV delivery and battery constraints.
- Prevent profitable simultaneous grid imports and exports and account for native inverter AC headroom in each five-minute projection. Reconcile EV allocations at the precision of the published schedule.

No new setting is needed for Sigenergy EV discharge prevention. Existing Idle preferences are unchanged by installation.

<!-- release: v2.12.2096-nir.6 -->

## Long-term energy history on a NAS

PowerSync can now save Amber price forecasts, weather and meter readings alongside committed optimisation plans. This lets you compare what PowerSync knew when it made a decision with what happened later. This release does not change optimisation, battery dispatch or EV charging rules.

Collection requires Amber, decision diagnostics and a preconfigured NAS archive with site-specific sensor mappings. If storage is unavailable, samples can be lost rather than queued on Home Assistant’s disk. No new Home Assistant database or DuckDB dependency is required.

Separate server tools verify Parquet files before deleting the corresponding compressed batches, retain two calendar years of history, support DuckDB queries and report archive health to Uptime Kuma. HACS does not install those tools. See `scripts/private-fork/ARCHIVE.md` for setup and query examples.

<!-- release: v2.12.2096-nir.5 -->

## Refresh overnight AC inputs when the afternoon ends

PowerSync now checks for the final outdoor temperature and dew-point readings on the first forecast request from 18:30 local time, even if the household history was cached just before then. If Home Assistant is still preparing the hourly statistics, later forecast requests retry at least a minute apart until the readings arrive or the 21:30 window closes.

The refresh runs in the background. A solve uses the new data if ready, otherwise the next solve can use it. No changes to cooling formulas, existing selections, battery controls or the EV planning and Solar AC limits from `v2.12.2096-nir.4`. The load forecast sensor now reports `history_diagnostics.cooling.observations_as_of` separately from the household snapshot time.

<!-- release: v2.12.2096-nir.3 -->

## Choose an overnight AC forecast

Under **Advanced settings → Weather & solar forecast → Overnight AC correction**, choose:

- **Off** (default): keep the original household forecast.
- **1 — Retained Heat (48 hours)**: account for heat accumulated over two days and temperatures in both halves of the night.
- **2 — Hot Afternoon & Evening**: respond more strongly when a hot afternoon is followed by a warm evening.

Select a dedicated AC circuit power sensor (W or kW, already included in house load), outdoor temperature and dew point (°C), with hourly Recorder statistics and hourly weather forecasts. Configure before 21:30. Leave the sensors selected in Off to compare both predictions without adding load.

These site-specific models cover hot November–March nights from 21:30 to 07:30 local time, with half-hour-offset local statistics. Only demand missing from the native forecast is added. Missing required inputs or away mode leave the original load unchanged. The load forecast sensor’s `history_diagnostics.cooling` shows both estimates, the selected mode and the actual adjustment. This does not switch the AC or change battery reserve settings.

<!-- release: v2.12.2096-nir.2 -->

## Count manual EV charging correctly in the battery plan

- PowerSync forecasts a fixed-rate manual charge on Generic and Sigenergy EVAC only when fresh charger measurements confirm the car is drawing power. A still-plugged car with a nonzero current setting or an active timer is not enough.
- On a shared charger, Solar Surplus and Price-Level forecasts no longer hide an active manual charge. A prior automatic request for that charger cannot replace the manual session in the plan.
- This changes EV load forecasting, not how a manual charge starts or stops. It includes the [other changes from `v2.12.2096-nir.1`](https://github.com/nirnachmani/powersync-nir/releases/tag/v2.12.2096-nir.1).

<!-- release: v2.12.2096-nir.1 -->

## EV forecasts, battery control and tariff fixes

- The site optimiser accounts for eligible Scheduled Charging and confirmed fixed-rate manual sessions on Generic and Sigenergy EVAC. These forecasts cannot start a charger. Parallel Solar Surplus keeps the configured home-battery charging allocation throughout a below-floor session, not just at the start.
- Price-Level Charging can be evaluated while the optimiser owns a forced battery charge, subject to the existing site and charger limits. A user force or battery discharge still blocks it. A deferred start at zero amps no longer sends a start notification before charging begins.
- Monitoring-only battery profiles block optimiser writes. Sigenergy time-of-use tariff parsing recognises half-hour windows beginning at midnight. Changing away from Amber removes only that entry’s Amber-only entities.
- Older Home Assistant cores show a local Repair recommending Core 2026.12.2 or later. DEBUG logs can record bounded inputs from a failed command projection with vehicle identifiers replaced by aliases. Logging failures cannot discard a feasible plan.

<!-- release: v2.12.2061-nir.10 -->

## Faster planning for future EV charging

- Overlap repeated independent EV checks with site planning after a timeout on eligible multi-core systems. The first check stays serial. Wait for all workers, replay the chain when evidence changes, and never use a timeout as charging permission.
- Stop a speculative solar comparison earlier when an independent EV check has already forced a retry. Keep the full planning horizon, departure requirements and site limits.
- Speed up historical arrival matching using the same inclusive 30-minute window. Add private request timing, history costs, worker limits and retry counters to the existing opt-in optimizer diagnostics.

<!-- release: v2.12.2061-nir.9 -->

## Keep a running Sigenergy Solar Surplus charge through a restart

- After a PowerSync reload or Home Assistant restart, PowerSync can resume managing an existing shared Sigenergy AC charging session without sending Stop or Start. It must verify the same selected EV, the retained charger current limit, and fresh measurements showing solar can support the existing draw.
- While waiting for a fresh matching plan, the recovered controller can hold or reduce the verified rate, but cannot increase it. Battery and site protections and genuinely external charging policy remain in effect.

<!-- release: v2.12.2061-nir.8 -->

## Use hourly weather for household load and protect the overnight battery reserve

- In **Weather & solar forecast**, an optional **Hourly weather forecast fallback** supplies hourly temperatures when the primary weather entity does not. Measured history and weather display still use the primary entity.
- The load model reads recorded temperature-only updates at their actual update times, even when the weather condition text did not change.
- With automatic reserve enabled, PowerSync checks the adopted plan against the energy forecast to be needed after each export slot until charging can resume. The check can stop or prevent forced battery export without changing the reference reserve calculation, the hardware reserve, or ordinary self-consumption.

<!-- release: v2.12.2061-nir.7 -->

## Stop reporting slow diagnostic writes as missing records

- PowerSync waits for a diagnostic write to return instead of treating a slow reply from storage as lost data. It does not retry the same write or block battery and EV control while waiting.
- Diagnostics distinguish records that were definitely dropped from writes whose outcome could not be confirmed. Actual errors report where they occurred without logging record contents or private exception details.
- A log cleanup error no longer discards a valid record. Charging, battery dispatch and tariff handling are unchanged.

<!-- release: v2.12.2061-nir.6 -->

## Keep planned battery charging and export on track when Amber prices update

- For Sigenergy with Amber, the optimiser runs a separate background price check when it commits a current-interval battery grid charge or export. A price update uses that comparison when it is ready instead of starting another full optimisation for the trade.
- The committed trade continues while the check is pending or inconclusive, subject to existing hard limits. It is stopped on economic grounds only when the settled price for that interval makes a verified alternative cheaper.
- The check cannot replace the published battery or EV plan. A newer main optimisation cancels the old check, and manual control remains separate.

<!-- release: v2.12.2061-nir.5 -->

## Keep the optimizer running while forecasts refresh

- Household demand history and its temperature adjustment refresh in the background. The optimizer uses the last compatible history for up to 24 hours if the refresh is slow or fails, then uses the existing fallback forecast. New history is used on the next solve once it is ready.
- The optional Open-Meteo site correction loads its model off Home Assistant's main loop. The optimizer uses the original forecast until the model is ready; the correction itself is unchanged.

<!-- release: v2.12.2061-nir.4 -->

## Keep planned export and solar charging on track while inputs update

- On Sigenergy with Amber, a committed battery export can start while its interval's feed-in price is pending. Arrival or correction of the actual price triggers a fresh comparison against keeping the energy for later, even during an export. The committed window and existing reserve, export-floor and site protections still apply.
- Shared Solar Surplus uses the home-battery charging budget from the accepted plan. Keep a proven rate while the replacement plan is late and live solar still supports it; a fresh stop decision or loss of solar still takes effect.
- An optional setting for an explicitly confirmed single Sigenergy hybrid inverter limits total AC output shared by the house, native EVAC and grid export. It does not lower the site export permission, clip the solar forecast or cap direct DC charging of the home battery. Leave it off for unsupported or unknown topology.

<!-- release: v2.12.2061-nir.3 -->

## Discover more solar without interrupting an established charge

- Standalone Solar Surplus can retain a measured solar-supported rate and test one additional amp above a positive solar-only plan under zero export. Keep the increase only when fresh measurements confirm extra PV and EV draw. Restore the proven rate when safe if the test fails, and honour explicit no-charge decisions and battery protection.
- A confirmed running Solar Surplus session no longer repeats its start delay when the Price Level arbitration record expires. The underlying tariff thresholds are unchanged.

<!-- release: v2.12.2061-nir.2 -->

## Keep verified Solar Surplus charging independent of optimiser timing

- Standalone zero-export discovery measures actual battery charging, not its configured reserve. The initial test stays bounded; a confirmed lower current gets time for a fresh paired charger and site reading.
- End discovery as soon as the measured charging rate is solar-supported. Continue at that rate without waiting for an optimiser result or opening export. A fresh denial or real loss of supply still applies; an absent or slow plan cannot authorise an increase.
- Record verified discovery as successful. Recheck repeated inconclusive standalone tests at low frequency when a strong forecast persists, without relaxing the physical attempt budget or retrying a measured shortage on that basis.

<!-- release: v2.12.2061-nir.1 -->

## Refine battery and EV scheduling

- No Idle can recover lower-cost battery charging slots and prefer a cheaper verified schedule if command-mode projection cycles. Charge By Time still sets a minimum, not a capacity limit. Profit Max now accounts for clipped solar when valuing an export hold, and confirmed EPEX day-ahead rates retain their objective value through the published window.
- Smart Schedule previews account for the battery's actual planned charging intervals. Solar Surplus forecasts respect the configured export price ceiling. An eligible standalone Generic or Sigenergy EVAC car can contribute a solar-only forecast, without granting permission to start charging.
- Sigenergy can hold rather than discharge a scheduled battery charge slot when fresh readings show that household demand fits the mains limit but leaves no charging headroom. Home Assistant Actions report confirmed Sigenergy force and restore results.
- The dashboard exposes more optimizer settings, solar details and longer manual battery presets. Existing Android charging endpoints and shared EV safeguards remain in place; the site name is optional and cosmetic.

<!-- release: v2.12.2001-nir.12 -->

## Improve idle solar discovery and Smart departure planning

- Sigenergy EVAC's EV Ready state no longer counts as charging by itself. Fresh measured power remains separate evidence of physical draw.
- Smart Schedule and Solar Surplus now use forecast and measured changes to decide when to retry idle solar discovery under zero export. Normal attempts are limited to two in 15 minutes; a sustained household load drop that closes the last measured shortfall can permit a third. Local EV decision logs record the reason, inputs, and verified or inconclusive outcome.
- When a connected shared EV is idle, an approved Smart solar start can use solar the home battery is only absorbing incidentally. Planned battery charging remains protected.
- Smart departure planning credits only the time left in the current slot, without reducing the charger's executable power limit.

<!-- release: v2.12.2001-nir.11 -->

## Use live solar in Smart Schedule on shared EVAC chargers

- A Sigenergy EVAC controlled through Generic Charger can now try the planned rate when Smart Schedule calls for both solar and home-battery discharge with no planned grid contribution. If the battery does not supply the required power, charging falls back to the supported solar-only rate where possible.
- Smart Schedule can use measured surplus above its forecast, including solar absorbed incidentally by the home battery. Household demand, planned battery charging, and the authorized grid share remain protected.
- Under zero export, a running solar-only Smart session can test hidden surplus in one-amp steps without opening export. Fresh paired measurements must support the step; otherwise the controller rolls it back or stops if it cannot restore a safe rate. Local decision logs record these outcomes.

<!-- release: v2.12.2001-nir.10 -->

## Keep Smart charging capped during battery percentage updates

- A valid EV battery percentage update refreshes trip forecasts without clearing the committed charging allocation. The existing rate cap remains subject to normal eligibility and freshness checks until a new plan replaces it. Vehicle-selection and presence changes still invalidate the allocation.
- Local diagnostics now identify failed Smart and opportunity checks, early solar-trial exits, native charger write outcomes, and late battery dispatch decisions. Records distinguish charger acknowledgment from measured charging.

<!-- release: v2.12.2001-nir.9 -->

## Respect Sigenergy battery force gaps and late plans

- An optimizer-owned charge or export can carry across at most one short slot, and only when the rate for the gap is at least as favorable as the upcoming run's, with protections still satisfied. A later forecast cannot roll the gap forward. Longer gaps return to normal control.
- A late routine Sigenergy plan can start charging or exporting when at least two minutes remain in its current slot, the tariff still supports it, and the existing controls permit it. No change to EV charging policy, the site export ceiling, manual force modes, or other inverter backends.

<!-- release: v2.12.2001-nir.8 -->

## Plan Smart Schedule at the native Sigenergy charger minimum

- Smart Schedule and the site optimizer now use the native Sigenergy EVAC's existing 6 A minimum, even if 5 A is saved. Higher configured minimums remain in effect; saved settings, tariffs and charging permissions are unchanged.
- The optimizer no longer counts below-minimum charging allocations toward the Smart departure target.

<!-- release: v2.12.2001-nir.7 -->

## Let shared Smart charging verify solar and battery supply on native EVAC

- For a matching solar-and-battery allocation with no planned EV grid import, try the allocated rate within charger and site limits. Allow up to 60 seconds from measured draw at that rate for the battery to follow, and keep the rate only when paired readings confirm supply.
- If battery support is not established, fall back to measured solar: surplus the inverter was absorbing is available, but battery charging reserved by the plan remains protected. The Battery Boost cutoff, site limits, telemetry and session guards still apply.
- No inverter-mode, tariff policy or opportunistic Solar planning changes. Previous release: `v2.12.2001-nir.6`.

<!-- release: v2.12.2001-nir.6 -->

## Keep fresh Smart Schedule allocations usable across tariff boundaries

- Shared Smart Schedule now checks the age of the optimizer inputs without changing the tariff rows. It still requires the same vehicle-selection episode and only uses the current allocation.
- Local optimizer diagnostics record the first final publication guard that rejected a plan, together with its trace and solve and tariff timestamps.
- No settings or tariff policies changed. Previous release: `v2.12.2001-nir.5`.

<!-- release: v2.12.2001-nir.5 -->

## Respect battery export permissions in joint EV plans

- Solar can export while the battery supplies local demand. In a joint EV plan, PowerSync no longer treats that combination as permission to command forced battery export. Slots that permit battery export remain eligible.
- No settings or solver tolerances changed. Previous release: `v2.12.2001-nir.4`.

<!-- release: v2.12.2001-nir.4 -->

## Make shared Smart Schedule charging plans executable

- The optimizer uses the configured Battery Boost cutoff for native Sigenergy EVAC when planning shared Smart Schedule charging. It no longer plans on battery power below that cutoff where the same EV demand can use permitted grid power instead.
- A verified charger pause reports waiting and is not carried into the next optimization as active charging. Smart keeps control of the same session and can resume when permitted; an acknowledged command alone does not establish resumed charging.
- A Start deferred by the current plan or live rate checks can be reevaluated without charger-failure backoff. Unconfirmed charger attempts still back off.
- No new settings. Previous release: `v2.12.2001-nir.3`.

<!-- release: v2.12.2001-nir.3 -->

## Apply committed export reductions and preserve running Solar handovers

- Sigenergy follows reductions and end times for optimizer-owned forced export even while a replacement plan is calculating. A newer committed plan can extend export, and valid anti-cycling holds remain in effect. The boundary handler cannot start export, raise the current export ceiling, or override a separately owned limit.
- A routine vehicle battery-level refresh no longer discards a still-valid shared Smart Schedule allocation. A tentative Smart decision does not stop an already-running Solar Surplus session; Smart must qualify for the handover first.
- No new settings. Previous release: `v2.12.2001-nir.2`.

<!-- release: v2.12.2001-nir.2 -->

## Keep shared EV charging running through brief plan and mode changes

- Smart Schedule and Solar Surplus can transfer an already-charging shared Generic or Sigenergy EVAC session without stopping and restarting when the new mode permits the measured rate. If Smart was relying on grid power, PowerSync verifies a lower, solar-supported rate before transferring, or uses the existing confirmed-stop procedure.
- A verified running rate can continue briefly while a replacement plan is pending. An adopted decision not to charge, lost eligibility or insufficient measured solar ends that allowance. The optimizer keeps compatible near-term solar under an eligible running Smart Solar schedule without removing later independent charging opportunities.
- When zero export hides available solar, an authorized Smart Solar window can test for it by briefly charging the EV, without opening the export cap. The controller confirms a sustainable rate before continuing. Active Solar discovery also preserves a verified step across a late slot transition where permitted.
- No new settings, changes to export limits, or changes to charger ownership rules for manual charging. Previous release: `v2.12.2001-nir.1`.

<!-- release: v2.12.2001-nir.1 -->

## Smart Schedule, demand windows and battery export

- Cheapest Smart Schedule can top up a solar charging window with grid power when the retail price and site limits allow it. One site allocation still controls shared Generic and Sigenergy EVAC chargers. A current plan that cannot meet its target is shown separately from a stale plan.
- In eligible cheap EV grid windows, the optimizer's Sigenergy hold can prevent battery discharge without blocking solar charging. Demand-window protection returns the battery to self-consumption ahead of the window when appropriate and accounts for battery losses in the solve without changing displayed retail prices.
- The new **Block battery export** switch is off by default. When on, it stops automatic battery export, including AEMO spike discharge, without blocking solar export or changing manual controls. Profit Max defers solar-export holds during confirmed native AC zero export.
- The dashboard combines solar and load forecasts. Amber plan explanations only call a price event an Amber spike when the tariff data supports that attribution. AEMO spot prices no longer use the retired JSON fallback.
- The Home Assistant domain and Android API routes are unchanged. This release publishes code only; Home Assistant was not updated. Previous release: `v2.12.1984-nir.13`.

<!-- release: v2.12.1984-nir.13 -->

## Stop unapproved plug-in charging on shared chargers

- Solar Surplus no longer claims an already-charging shared Generic or Sigenergy EVAC loadpoint just because the selected car is plugged in. If no charging mode authorizes the external session, PowerSync's override policy sends its guarded Stop and waits for measured confirmation.
- The hands-off external policy, idle Solar Surplus monitoring, and existing authorized charging decisions are unchanged.

<!-- release: v2.12.1984-nir.12 -->

## See measured and planned car charging on the Optimiser chart

- Solid blue shows measured charging over the last 12 hours, even while the Optimiser has no current plan.
- Outlined blue shows planned charging at its actual slot boundaries over the next 24 hours, so short charging windows no longer disappear between quarter-hour samples.
- This is a dashboard-only change; charging control and optimisation are unchanged.

<!-- release: v2.12.1984-nir.11 -->

## See when the EV is discovering solar

- The **Right now** EV tile displays **Discovering Solar** during an active solar discovery test, alongside the battery percentage and measured charging power. It returns to the normal status when the test ends or hands off to ordinary charging.
- Charging and export controls are unchanged.

<!-- release: v2.12.1984-nir.10 -->

## Keep export and EV charging aligned when Amber prices change

- Same-interval Amber tariff corrections now queue the latest optimizer input instead of being discarded as duplicate updates. Sigenergy tightens its export limit on a current uneconomic price without waiting for the next scheduled check, and briefly retains an existing cap while a favourable tariff is settling.
- Keep a shared Solar Surplus request available to the optimizer across repeated charger updates, including when Optimize economically is selected. Preserve measured charging and surplus qualification while waiting for a plan for the actual session. A confirmed decline, a different eligible mode, and grid, battery and charger limits still apply.
- A zero-export discovery reduction now gets time for physical readback before the original trial timer can stop it. An already-charging EV can test the next amp on a new sample after a verified gain, without waiting through a failed-test cooldown or opening export.

<!-- release: v2.12.1984-nir.9 -->

## Keep Solar Surplus charging during optimizer refreshes

- With solar priority, an established shared Generic or Sigenergy EVAC session follows live solar while the optimizer catches up. It holds its current rate when solar covers it and reduces if needed, without stopping on a plan that omitted the session. A current decision for the session, manual stops, and charging limits still apply.
- Zero-export discovery no longer waits 15 minutes after a successful trial. Unsuccessful trials retry after two minutes, backing off to five after repeated misses. A measured solar-supported rate can wait briefly for the optimizer without extending the initial test load or opening export. The cooldown for tests that open export is unchanged.

<!-- release: v2.12.1984-nir.8 -->

## Solar discovery during tariff updates

- A change or temporary gap in the import tariff no longer cancels the bounded zero-export Solar Surplus test. Continued charging still needs measured solar support and a valid Solar allocation. Export, production-stop and trial timeout safeguards are unchanged.

<!-- release: v2.12.1984-nir.7 -->

## Native Sigenergy solar discovery

- Preserve a fresh, measured idle reading from a connected EVAC so Solar Surplus can run the zero-export discovery trial. Unplugged, unavailable, stale, or contradictory readings still cannot start a trial. Solar discovery no longer depends on the optional Battery Boost cutoff being configured.

<!-- release: v2.12.1984-nir.6 -->

## Solar Surplus connection check

- Check the bound Sigenergy EVAC when a shared logical EV is selected for Solar Surplus. A connected vehicle is no longer rejected because the logical profile ID is not a physical charger ID. An unplugged vehicle or unavailable charger read still blocks admission. Charging settings are unchanged.

<!-- release: v2.12.1984-nir.5 -->

## Solar Surplus discovery at zero export

- An idle shared EV can test for curtailed solar from the configured home-battery minimum, without opening export. Continuing the charge requires measured solar support, the existing optimizer authorization and protection of the battery's pre-trial charging allocation.
- An already-charging shared EV can test one amp of extra solar headroom with either surplus measurement setting. Keep the step only if fresh readings show additional PV, without a new grid or battery deficit or a drop in protected battery charging.
- Avoid repeatedly reducing a verified idle-trial charge rate just because zero export makes PV follow the new load. No installation or live charger trial was performed.

<!-- release: v2.12.1984-nir.4 -->

## Shared EV charging fixes

- Shared Generic and Sigenergy EVAC charging now distinguish a requested start from observed charging. Charging status, history and notifications use fresh evidence for the selected vehicle. Automatic shared Generic starts require configured charger feedback; setup can suggest a matching Sigenergy EVAC power sensor.
- Eligible free or negative Price-Level charging uses the current site allocation. Refresh Solar and Price decisions at tariff rollover, avoid continuing an expired EV solve, and keep compatible Price/Solar handovers in the same session without restarting the charger.
- Improve Solar Surplus at zero export: test usable solar with the EV load without opening export, and verify active rate changes. Standalone Solar no longer stops at Smart Schedule's departure target. Count native EVAC load once when it also appears on a Generic meter.
- Existing battery-before-EV priorities, the `power_sync` integration domain and Android API contract are unchanged. Verified offline on both supported charger paths; not installed or tested on live hardware.

<!-- release: v2.12.1984-nir.3 -->

## v2.12.1984-nir.3 — restore optimizer publication

- Fix the export buyback diagnostic clock lookup that could abort publication after a feasible solve. The diagnostic and its warning throttle are unchanged. Retains the optimizer timing improvement from nir.2.

<!-- release: v2.12.1984-nir.2 -->

## v2.12.1984-nir.2 — reduce repeated work in EV opportunity planning

- When the previous feasible primary solve hit its time limit and the stored solar energy estimate has changed, avoid starting a speculative parallel solar comparison for opportunistic-only EV plans with future charging capacity. Run the normal comparison instead. Departure requirements, charging policies and solver tolerances are unchanged.
- This targets recurring slow requests; it is not a general fix for long Smart Schedule solves. No settings change is required.

<!-- release: v2.12.1984-nir.1 -->

## v2.12.1984-nir.1 — reviewed upstream catch-up

- Smart Schedule now uses one vehicle-wide Charge from policy. For the reviewed Profile A, migration selects Cheapest, removes Thursday/Saturday Solar Only overrides, and changes the home-battery consume floor from 35% to 0%. The 35 c/kWh ceiling and departure times stay. To restore the floor, choose Solar + home battery and set it to 35%; that mode applies every day and is not Cheapest.
- Preserve the selected logical EV and existing shared charger handoff. Queued Smart stops no longer tear down a Boost that acquires the charger while they wait. Price-Level rate changes continue to respect live limits and the owned session.
- Queue fresh Amber price intervals through the same site optimizer. Improve battery efficiency learning, local plan diagnostics, and the dashboard and AI plan explanations. The fork does not patch a second battery-only schedule into the accepted EV/site plan.
- Expose weather and forecast-source settings and optionally use an administrator-configured Solcast caching proxy. Keep existing Android routes and direct Solcast behavior.
- Source release only. No Home Assistant installation or device operation was performed.

<!-- release: v2.12.1895-nir.18 -->

## v2.12.1895-nir.18 — Sigenergy export handoffs

- Reconsider a current-slot battery export that was blocked by PowerSync's zero-export curtailment after a confirmed release and positive limit readback. Reuse normal dispatch safeguards, not a cached hardware command.
- Verify the Sigenergy EMS mode before applying a solar-only export hold, and clear a lingering optimizer-owned forced discharge without canceling manual control or raising the export cap.
- Report intentional discharge anti-cycling holds separately from the plan, including the command's expiry. The anti-cycling policy is unchanged.

<!-- release: v2.12.1895-nir.16 -->

## v2.12.1895-nir.16 — Smart Schedule starts and handover

- Allow Smart Schedule grid and solar starts below the legacy home-battery start minimum. The inverter can use its battery under its own settings; the separate Smart Schedule consume floor and the standalone Solar Surplus and Price-Level settings are unchanged.
- Keep an accepted optimizer schedule executable when the preview refreshes during a solve. A change to the charge request, settings or selected vehicle still invalidates the old handover.

<!-- release: v2.12.1895-nir.1 -->

## v2.12.1895-nir.1 — reviewed upstream catch-up

- Bring the private fork through upstream v2.12.1895. Preserve the selected logical EV, one physical shared charger, verified Stop and handoff, Sigenergy export control, and the existing Android API.
- Simplify Smart Schedule setup with source presets and Advanced controls. Add local trip suggestions and expected-return planning without replacing the unified site allocation. Use measured EV charging for the daily energy display.
- Improve Amber forecast handling, battery reserve and Cost Neutral planning, and separation between planned and accepted dashboard actions. Temporary missing telemetry cannot authorize new charging.
- Support `input_boolean` helpers as Generic charger controls and use the current entry binding instead of stale app settings on the synthetic Generic profile. Reserve the configured phase margin in standalone Smart Schedule forecasts.
- Remote support and optimizer licensing are excluded. This is a source release only; Home Assistant installation and physical behavior were not verified.

<!-- release: v2.12.1784-nir.4 -->

## v2.12.1784-nir.4 — Solar forecast correction
- Add an opt-in, site-specific Open-Meteo forecast correction and integrate it with live nowcasting and the Charge By Time solar shortfall allowance.
- Save compact forecast snapshots and observed production to the NAS for up to two years; leave existing decision-log retention unchanged.
- No automatic long-term retraining. The model is off by default and does not change other providers.
- Source release only; Home Assistant installation and live behavior have not been verified.

<!-- release: v2.12.1784-nir.3 -->

## v2.12.1784-nir.3 — Shared EV charging history
- Keep waiting shared EV controllers out of active charging history until measured charging is observed; discard pending entries when verified idle without evidence of charging.
- Preserve uncertain records when telemetry cannot establish what happened, and retain shared session identity and stop confirmation.
- Source release only; live charger behavior remains to be verified after installation.

<!-- release: v2.12.1784-nir.2 -->

## v2.12.1784-nir.2 — Smart Schedule availability and shared EV priority
- Align the current optimizer EV slot with the selected profile's live Smart Schedule decision while preserving its future departure plan and allowing eligible opportunity charging.
- Resolve Smart's active owner using the physical shared charger; preserve the existing solar stop delay and avoid interpreting a start wait or optimizer pause as an unavailable session.
- Refresh and fence optimization results when Smart availability changes. Preserve existing shared stop confirmation and mode-specific charging constraints.
- Source release only; physical charging behavior remains to be verified after installation.

<!-- release: v2.12.1784-nir.1 -->

## v2.12.1784-nir.1 — reviewed upstream and shared EV compatibility
- Integrate relevant upstream fixes through v2.12.1784: paired battery-efficiency learning, solar and Smart Schedule planning, Cost Neutral EV source checks, live import limits and tariff alerts.
- Preserve shared logical EV selection and physical stop fences while improving Solar Surplus opt-out, EVAC unplug recovery and optional switch-only Price-Level priority.
- Keep Sigenergy export ownership, fork-only HACS targeting and Android routes. Exclude remote support, licensing and unsupported provider/vendor features.
- Source release only; no Home Assistant deployment, restart or physical hardware validation was performed.

<!-- release: v2.12.1744-nir.4 -->

## v2.12.1744-nir.4 — EV plan diagnostic capture
- Capture reviewed Smart Schedule EV charging-window sources in optimizer diagnostics; previously these values caused the EV plan input to be omitted.
- Preserve privacy filtering and strict replay validation, with a full-horizon real-solver-to-disk test of mixed EV window sources.

<!-- release: v2.12.1744-nir.3 -->

## v2.12.1744-nir.3 — solver decision capture
- Capture the negative-import PV input introduced in the previous release and record safe error reason codes.
- Retain partial local diagnostics when an input is unrecognised or cannot be captured, while clearly marking incomplete records; strict solver replay remains unchanged.
- Include solver capture and contract tests in the private optimizer gate.

<!-- release: v2.12.1744-nir.2 -->

## v2.12.1744-nir.2 — useful solar at negative import prices
- When the existing negative-import solar control is enabled, allow Sigenergy PV above the grid-import limit for planned battery charging, sized with site load and preserving the saved PV limit.
- Account for potentially useful solar in the optimizer and curtailment in schedule/grid estimates. Preserve the existing import/export controls, Spread Import target and control cadence.
- Source release only; actual inverter and battery response has not been verified on the installation.

<!-- release: v2.12.1698-nir.1 -->

## v2.12.1698-nir.1 — reviewed upstream and shared EV compatibility
- Integrate reviewed upstream changes through v2.12.1698, including EV mode automation actions, energy-flow and tariff displays, and battery charge-origin tracking.
- Preserve shared logical EV ownership, post-stop confirmation, Sigenergy export control and Android contracts. Reconcile unshared EVAC stop telemetry without bypassing shared stop fences.
- Add local-only optimizer replay for developer use. Remote diagnostics and fleet sharing remain excluded.
- Source release only: no Home Assistant deployment, restart or physical hardware operation was performed.

<!-- release: v2.12.1671-nir.4 -->

## v2.12.1671-nir.4 — Sigenergy 2.0 grid status
- Recognize Sigenergy Local Modbus 2.0's `on_grid` sensor state for negative-import solar production control. Preserve existing grid freshness and off-grid safeguards.

<!-- release: v2.12.1671-nir.3 -->

## v2.12.1671-nir.3 — shared EV stop bookkeeping
- Clear the matching outgoing charging-mode state when a shared Generic Charger or Sigenergy EVAC stop is confirmed, including stops initiated by an incoming mode. Preserve newer sessions and temporary pauses.
- Record pre-dispatch ownership conflicts separately from physical stop failures, without dismissing existing stop warnings or weakening stop confirmation.
- Source release only; no Home Assistant installation, restart or physical charging test was performed.

<!-- release: v2.12.1671-nir.2 -->

## v2.12.1671-nir.2 — negative-price PV stop in self-consumption mode
- Allow the native Sigenergy PV-limit stop in Remote EMS mode 2 as well as modes 3–6; preserve the existing checks, saved limit and restoration behavior.
- Source release only; register readback and actual solar generation remain separate observations.

<!-- release: v2.12.1671-nir.1 -->

## v2.12.1671-nir.1 — upstream compatibility and solar EV safeguards
- Retain the published shared-EV charging-mode handover while integrating reviewed upstream changes through v2.12.1671.
- Improve optimizer cost settlement, EV selector constraints, solver performance and Cost Neutral export planning. Update tariff and inverter dashboard presentation.
- Add opt-in accounting for separately measured solar generation and bound solar EV headroom discovery at negative export prices. Preserve private Sigenergy export ownership and shared logical-EV selection and stop fencing.
- Remote support and remote diagnostic sharing are excluded. Source release only: no Home Assistant installation, restart or physical hardware test was performed.

<!-- release: v2.12.1649-nir.5 -->

## v2.12.1649-nir.5 — shared EV charging mode handover
- Keep an eligible incoming charging mode's place while a shared Generic Charger or Sigenergy EVAC stop is being verified. This prevents Solar Surplus from repeatedly reclaiming the charger before Smart Schedule can start.
- Re-evaluate the successor's policy and selected EV before starting; do not treat a pending stop as a failed Smart Schedule start. Existing post-stop readback and ownership safeguards remain in place. Source release only: no Home Assistant installation, restart, or physical charging test was performed.

<!-- release: v2.12.1649-nir.4 -->

## v2.12.1649-nir.4 — shared EV pause and charging history
- Route shared Generic Charger and Sigenergy EVAC zero-amp pauses through the fenced stop lifecycle. Retain the active controller after fresh post-dispatch idle evidence, so it can resume or hand off safely.
- Recover the matching Price-Level executor after its pending stop is confirmed, and repair charging-history saves when Home Assistant returns a Future from its executor API.
- A stop that cannot be confirmed remains fenced and may require attention. Recovery after a restart depends on the saved stop and matching identity; uncertain writes are not blindly retried. Source release only: no Home Assistant installation, restart or charger operation was performed.

<!-- release: v2.12.1649-nir.3 -->

## v2.12.1649-nir.3 — recognise Sigenergy grid connection
- Accept the Sigenergy grid connection sensor's `On Grid` state for negative-import solar production stopping. The existing freshness and off-grid safety checks remain in place.

<!-- release: v2.12.1649-nir.2 -->

## v2.12.1649-nir.2 — simplify maintainer scope
- Rework maintainer instructions into one relevance, equivalence, minimal-port and fork-compatibility decision process. Trial maintenance without subagents; fix regressions introduced by an update and avoid unrelated pre-existing issues.
- Remove contradictory merge and testing directions, keep approved AI explanation providers, preserve safety gates and explain blockers in plain language. No integration runtime behavior changes.

<!-- release: v2.12.1649-nir.1 -->

## v2.12.1649-nir.1 — reviewed upstream through v2.12.1649
- Preserve available solar in optimizer dispatch and prefer solar over redundant grid top-ups in fallback plans. Parse Solcast cache data off the Home Assistant event loop.
- Periodically checkpoint energy and cost totals during continuous telemetry. Clean up expired force charge and discharge listeners during recovery.
- Retire deleted EV schedules from persistent storage while preserving sibling profiles and shared physical sessions. Refresh EV battery-preservation intent and distinguish accepted charging policy from actual charging in responses.
- Restore the dashboard manual power-limit slider, improve energy-flow contrast, and identify measured solar charging in plan history.
- Relevant upstream changes were ported or adapted while preserving the private shared-EV and no-paywall boundaries; unavailable vendor-specific and entitlement-only changes were excluded. Architecture and focused private compatibility gates passed. Source release only: no Home Assistant installation, restart, or physical control was performed.

<!-- release: v2.12.1616-nir.4 -->

## v2.12.1616-nir.4 — maintainer autonomy and reporting
- Clarify that a failed release check blocks publication, not investigation: the maintainer must diagnose and resolve ordinary issues autonomously without weakening safety checks.
- Escalate significant functional choices and genuine operational interruptions with context; start email reports with a plain-language explanation of the affected feature, consequences and whether a decision is needed. No integration runtime behavior changes.

<!-- release: v2.12.1616-nir.3 -->

## v2.12.1616-nir.3 — shared EV stop and handoff
- Keep the outgoing Generic Charger or Sigenergy EVAC owner and session fenced while an actual stop is unverified. Release only the matching owner after a qualifying post-stop observation, including mode changes, logical-vehicle handoffs and stops without an immediate successor. This fixes a stop path that could reacquire and strand Smart Schedule ownership.
- Preserve existing charging-mode decisions, priorities and Android routes. An unresolved stop raises a Home Assistant persistent warning after two minutes; observed continued charging and unavailable evidence are distinguished. Already-idle command-neutral handoffs remain separate from a physical stop.
- A confirmed EVAC connection rejection before any stop write may be retried at most twice, at least 30 seconds apart; timeouts and uncertain writes are not blindly retried. A reported HA storage failure does not prevent an authorized stop and raises a warning. HA Store can suppress or defer some failures, so restart recovery cannot be guaranteed after an unsuccessful save; a crash before a dispatch timestamp is saved can also leave a stop fenced for manual attention.
- Generic post-stop verification requires a new HA-reported low-power value; missing or delayed telemetry can delay release. This is an observation of low power, not proof of an open contactor. Source release only: no Home Assistant installation, restart or charger command was performed.

<!-- release: v2.12.1616-nir.2 -->

## v2.12.1616-nir.2 — correct hourly Amber Smart Schedule forecasts
- Smart Schedule now converts Amber's short import and feed-in forecast intervals into duration-weighted local-hour prices rather than taking the first interval in a misaligned hour. Current-hour forecasts use the remaining covered portion; incomplete or conflicting channel coverage uses the existing 30c/8c estimates.
- The Smart Schedule remains hourly and retains its existing live-price checks. More accurate EV plans can change the EV demand passed to the battery optimizer; the shared Amber feed, optimizer price model, Flow Power and Android/API contracts are unchanged. Existing planner limitations around the repeated daylight-saving hour and the final partial departure hour are not addressed by this correction.
- Source publication only: no Home Assistant installation, restart or charger command was performed.

<!-- release: v2.12.1616-nir.1 -->

## v2.12.1616-nir.1 — reviewed upstream through v2.12.1616
- Solar forecasts remain visible during fallback planning; Solcast quota exhaustion uses Open-Meteo when available and recovers after the daily reset. The no-paywall optimizer credits actually stored solar toward later protected exports and retains measured provenance through unchanged-SoC solves.
- The dashboard highlights active flows, fits midnight labels, displays the full 48-hour battery plan, and distinguishes measured battery flow from a conditional plan in monitoring mode.
- Failed Generic/Sigenergy shared-EV stop requests publish HA events and persistent warnings keyed by the canonical physical loadpoint. A fresh, newer idle observation clears the warning; a later accepted start rearms a new failure episode without asserting that the prior stop was confirmed. Private selector, lease, session, and Android routes remain guarded.
- Tesla, GloBird, AGL, GoodWe, and optimizer-entitlement-only outcomes were excluded. Architecture, optimizer-continuity, Android-contract, and focused private compatibility gates passed. This is source publication only: no Home Assistant installation, restart, or physical control was performed.

<!-- release: v2.12.1581-nir.3 -->

## v2.12.1581-nir.3 — show saved Smart Schedule price ceilings correctly
- EV Charging Options now reads logical EV A/B grid-price ceilings from Home Assistant's loaded schedule store. The previous form inspected HA Store's transient write buffer, so it displayed the 25 c/kWh default even when a custom ceiling (such as 32 c/kWh) had been saved. A price-only save need not reload the integration because it changes the schedule store rather than config-entry options.
- Existing saved prices, app/API settings and charging policy are unchanged. Source publication only: no Home Assistant installation, restart or physical charger command was performed.

<!-- release: v2.12.1581-nir.2 -->

## v2.12.1581-nir.2 — per-EV Smart Schedule grid-price ceiling in Options
- PowerSync Options → EV Charging now displays separate maximum Smart Schedule grid-import prices for logical EV A and B, prefilled from each EV's saved Smart Schedule settings (25 c/kWh if unset). Changing one does not enable that EV or alter its sibling's settings.
- Options and the existing app/API edit the same per-EV schedule record; the saved ceiling is restored after reload/restart. A newly lowered ceiling also governs execution while an older plan is cached. Saving errors are shown rather than falsely reporting a complete save.
- Source publication only: no Home Assistant installation, restart, or charger command was performed.

<!-- release: v2.12.1581-nir.1 -->

## v2.12.1581-nir.1 — reviewed upstream through v2.12.1581
- The generated energy-flow card can read canonical EV loadpoint status. A shared Generic/Sigenergy EVAC charger appears as the selected logical vehicle only, without duplicate physical rows or a guessed vehicle when selection is unknown; stale or unavailable API data falls back to configured entities.
- Battery mode and dashboard labels identify the recorded command source instead of claiming every active force command was manual. The no-paywall optimiser reconciles stored battery provenance only from measured, ready SoC telemetry and attempts cost and provenance saves even when shutdown cleanup fails.
- Manual Sigenergy force charge/discharge supports validated custom minutes or a finish time in Home Assistant's timezone. Invalid timing is rejected before export ownership, timer or hardware changes. Tesla-only EV/recovery and optimiser-entitlement paths remain excluded.
- Architecture, optimiser-continuity, Android contract, shared-loadpoint and focused private gates passed. Source release only: no Home Assistant installation, restart or physical commands were attempted.

<!-- release: v2.12.1572-nir.3 -->

## v2.12.1572-nir.3 — recheck fork HACS identity after refresh
- Revalidate the HACS repository ID, current fork release URL, and tag after the awaited HACS entity refresh and again after the GitHub fallback lookup. If the repository changes during either wait, do not call `update.install` or restart HA. This completes the fork-only scheduled update boundary introduced in v2.12.1572-nir.2; no manual HACS behaviour is changed.
- Source release only; no HA installation, restart, or physical control was performed.

<!-- release: v2.12.1572-nir.2 -->

## v2.12.1572-nir.2 — fork-only scheduled HACS updates
- Restrict the optional scheduled updater to the HACS update entity registered for `nirnachmani/powersync-nir`, checking both its GitHub repository ID and HACS-generated release URL, even when an old upstream entity remains or the fork entity is renamed. The GitHub fallback now checks the fork's releases, accepts only newer `-nir.<serial>` tags, and pins the validated tag in `update.install` so HACS cannot switch versions between check and action. Unknown/upstream-only tags fail closed; a newer fork release supersedes an older pending download before restart.
- Update the maintainer policy and private-architecture inventory to trace a newly exposed setting through existing side-effecting code, including repository identity and install/physical-command boundaries. Manual HACS updates are unchanged. Source release only: no HA installation, restart, or device control was performed.

<!-- release: v2.12.1572-nir.1 -->

## v2.12.1572-nir.1 — reviewed upstream through v2.12.1572
- The approved upstream live solar-forecast correction is now opt-in, including default-off on upgrade. Dashboard settings use themed dialogs and retain the private selected-logical-EV panel and command guard; solar-versus-grid charging windows now show their distinct site costs without importing the unused Zerohero premium-cap display.
- Existing AI explanations gain an automatic interval option. Shared Sigenergy EVAC observations, unplugged price-level holds, and legacy departure clearing retain private physical ownership and logical-profile attribution. The optimizer retains measured solar through export replans and excludes cached EV demand when EV integration is disabled without deleting either logical vehicle's plan.
- Upstream Tesla-only and optimiser-entitlement hunks were not imported. Private architecture, optimizer continuity, Android-app contract, and shared-loadpoint gates passed in the maintainer checkout. This is source publication only; Home Assistant installation/restart, storage edits, charger and inverter commands were not attempted.

<!-- release: v2.12.1517-nir.5 -->

## v2.12.1517-nir.5 — clarify upstream-maintenance decision boundary
- The maintainer skill now directs applicable inherited upstream feature updates to be ported as upstream intended, including settings and changed upgrade defaults. It no longer treats an upstream product decision as a reason to ask for approval or invent a fork-specific migration; user input is reserved for a concrete conflict with this fork's intentional changes that cannot be safely adapted.
- Skill-policy and version-metadata release only. No PowerSync runtime behavior or HA configuration changed; there is no reason to install this version in HA for the maintainer-policy update.

<!-- release: v2.12.1517-nir.4 -->

## v2.12.1517-nir.4 — align PowerSync maintainer policy
- Consolidate the tracked maintainer skill with the server's branch-reconciliation and merge-ledger rules and the fork's hunk-by-hunk divergence safeguard. Make upstream relevance explicitly outcome-first: identify the issue fixed or enhancement delivered, then port compatible behavior or adapt it to private invariants, while recording redundancy and excluding entitlement code.
- Document exact tracked/profile skill synchronisation so future server-only edits cannot silently diverge. No PowerSync runtime behavior or HA configuration is changed by this source release; updating HA through HACS is unnecessary for the maintainer-policy change.

<!-- release: v2.12.1517-nir.3 -->

## v2.12.1517-nir.3 — Sigenergy zero-export event-loop correction
- Mark the Sigenergy export-limit state-change listener as a Home Assistant event-loop callback. Previously the synchronous handler ran in an executor, where scheduling the guarded zero-export repair raised a thread-safety error before any Modbus work began. The existing `dc_zero` ownership, retry bounds, register readback and restore semantics are unchanged.
- A regression using Home Assistant's actual state-change event helper reproduced the thread-safety error before the correction and passed afterward; the Sigenergy test suite passed. Publication makes the fix installable through HACS; no Home Assistant installation, restart or inverter write is part of this source release.

<!-- release: v2.12.1517-nir.2 -->

## v2.12.1517-nir.2 — HACS-only PowerSync updates
- Retire PowerSync's notification-only `update.power_sync_update` platform, which checked the original upstream repository but could not install updates. HACS's install-capable update entity for the configured repository is now the only PowerSync update source; on integration setup, remove only the old PowerSync-owned update registry entry, leaving HACS update entities untouched.
- The separate scheduled auto-update feature is unchanged and remains opt-in; this release does not fix its upstream-release fallback or enable unattended installation/restarts. Existing `power_sync` configuration and Android routes are unchanged. Source release only; no Home Assistant installation, restart, or physical device command was performed.

<!-- release: v2.12.1517-nir.1 -->

## v2.12.1517-nir.1 — reviewed upstream through v2.12.1517
- Amber optimiser ignores timestamped price intervals outside its forecast horizon instead of rebasing them onto the current slot (adapted from upstream `9b5a62e6`); the exact no-paywall continuity gate and upstream pricing regressions passed.
- Sigenergy site energy estimates now include configured daily/monthly supply costs and keep local-day/month totals separate at midnight (vendor-neutral part of `ccf8f688`). GloBird ZeroHero bonus and credit logic was excluded.
- Solar Surplus offers an HA switch sharing the app's stored setting; disabling it still uses the private selected-logical-EV stop and physical ownership guard (`97c37ec4`). Existing Android POST behavior and routes remain compatible.
- The maintainer ledger now handles merge-branch upstream commits without replaying prior outcomes. The published Sigenergy export-limit ownership/repair fixes from the previous release were retained when reconciling the private branches.
- Private architecture, optimiser continuity, Android contract, shared-loadpoint and reconciliation gates passed. This is a source release only: no Home Assistant installation/restart, storage edit, or charger command was performed.

<!-- release: v2.12.1492-nir.5 -->

## v2.12.1492-nir.5 — Sigenergy export-limit ownership and fast zero repair
- The existing five-minute Sigenergy DC-curtailment handler remains the sole price/EV decision-maker. It grants zero-export ownership only after a confirmed write. A rise in the polled export-limit entity then triggers a guarded register-40038 read and zero repair only while that ownership is current; the event listener does not calculate tariff freshness or EV headroom independently. Fast attempts are limited to three in a rolling five minutes with at least ten seconds between attempts.
- Manual Force Discharge takes priority for its duration; ending it successfully invokes the existing DC check once. Unrelated Force Charge cleanup preserves a held zero. Standalone native handoff and optional export-cap actions are one-shot; durable Controls cap edits preserve current zero without overriding manual force. In-flight Modbus writes recheck ownership; ambiguous zero-write acknowledgements are reconciled on a later policy check. Disabling DC control fences scheduled writes during restore, while disabling only battery curtailment does not release DC zero. A same-endpoint AC Sigenergy controller cannot independently command this plant register.
- The owner is entry-local. After a restart, an already-zero physical limit without identifiable provenance is not automatically lifted on a profitable-price check; durable cross-restart recovery is not part of this release. Local focused regressions and the private architecture/optimizer gates passed. Source release only: no Home Assistant installation, restart or live inverter command was performed.

<!-- release: v2.12.1492-nir.4 -->

## v2.12.1492-nir.4 — Sigenergy zero-export drift correction
- When SAPN/Grid Service raises the Sigenergy plant export-limit register during active PowerSync DC curtailment, a change in the Sigen HA number now triggers one guarded native-register check and zero-export reassertion rather than waiting for the next periodic check. A successful write requires a zero register readback; retries are bounded and retain the original normal-export restore target.
- The fast path requires a current price in its applicable slot, the existing uneconomic-export decision, enabled native DC control, and no solar-surplus EV headroom, force/export ownership, or conflicting monitoring mode. It does nothing for profitable or stale prices, normal export operation, an absent number entity, or a legitimate release; the five-minute check remains the fallback. It does not suppress DNSP commands or guarantee uninterrupted zero if the inverter gives them priority.
- Source release only: no Home Assistant installation/restart or physical inverter command was performed during development.

## v2.12.1492-nir.3 — shared EV Scheduled and Price-Level commands
- Scheduled Charging and its external-session stop now resolve the currently selected logical EV before issuing Generic Charger or Sigenergy EVAC commands. The coordinator's direct start/stop paths do the same. Unavailable or unmapped selection issues no shared command; retired physical IDs remain rejected at the command boundary.
- Price-Level Charging now tracks A/B by logical identity, uses only the selected EV's SoC for recovery/opportunity decisions, and routes starts/stops through that profile. A selector change mid-decision cannot authorise the other EV. External-session adoption seeds the same logical state, avoiding a duplicate start; a sibling's decision cannot clear the old home-battery hold until a fresh idle observation confirms that the origin EV no longer owns the charger.
- Scheduled Charging retries the new selected EV after an A/B handoff within the same charging window instead of treating A's global charging flag as proof that B has started. Smart Schedule's existing physical-command path was verified for both A/B and Generic/EVAC. The nonshared/Tesla paths retain their prior selection. Focused charging-path and private architecture gates passed. Source publication only: no Home Assistant installation, restart, setting change, or charger action.

## v2.12.1492-nir.2 — Solar Surplus logical-EV selection
- With a shared Generic Charger or Sigenergy EVAC, Solar Surplus now considers only the currently selected logical EV for that physical charger. A retained, enabled legacy charger record can no longer win the first priority slot and have its start rejected by the shared safety guard. An unknown selector starts neither logical EV; saved legacy records are not deleted or changed.
- Focused A/B and Generic/EVAC selection regressions plus private compatibility gates passed. This release is source publication only; it does not install or restart Home Assistant or operate the charger.

## v2.12.1492-nir.1 — reviewed upstream through v2.12.1492
- Optimizer logs distinguish acceptance of a requested charge command from measured charging (reviewed part of upstream `9595199b`); the Powerwall-only SOC logic was excluded.
- After selecting Amber, a stale GloBird pricing device can be removed without permitting removal of an active provider or changing legacy pack cleanup (adapted from `731f0403`).
- The dashboard displays today's recorded import/export prices alongside the tariff model, with historical spikes and blank future hours (from `8d2e37f4`).
- Private architecture, optimizer continuity, Android app-contract, shared-loadpoint and reconciliation gates passed. This release is source publication only; it does not install or restart Home Assistant or operate the charger.

## Previously released: v2.12.1478-nir.5

## PowerSync Nir fork
- Both logical EVs now display the physical Generic Charger entities configured in integration options. Physical switch/current/status/power settings (or selected Sigenergy EVAC transport) remain owned by the integration, not separate per-EV app records; conflicting app edits are rejected and stale vehicle overrides cannot drive shared commands.
- Logical EV A and B usable capacities can be edited or explicitly cleared in integration options. They use the same per-EV vehicle records as the app/dashboard; an omitted field preserves its existing capacity. The old charger-wide Generic capacity no longer applies to bound logical EVs.
- Charging-schedule preview and Price-Level projection use each logical EV's own capacity instead of treating a Generic-backed logical EV as an anonymous charger.
- The fork's maintainer inventory and repository instructions now identify this split as an intentional upstream divergence requiring hunk-by-hunk review.
- Local private regression gates and focused capacity/app/preview tests passed. This release does not install or restart Home Assistant and does not operate the charger; update through HACS in an idle, backed-up window.
