# EV charging actions in Home Assistant

Use these PowerSync actions in Home Assistant automations or Developer Tools → Actions:

| Action | Setting controlled |
| --- | --- |
| `power_sync.set_solar_surplus_charging` | Solar Surplus enabled, household buffer, export price, battery minimum and start/stop delays |
| `power_sync.set_scheduled_charging` | Scheduled Charging enabled |
| `power_sync.set_price_level_charging` | Price Level enabled, recovery charge level, price thresholds, battery minimum and grid/battery policy |
| `power_sync.set_smart_schedule_charging` | Smart Schedule enabled for one configured vehicle |

Select your PowerSync integration. Set **Enabled** to true or false unless you only want to update Solar Surplus or Price Level thresholds. Those two actions keep the existing enabled state when **Enabled** is omitted. Smart Schedule also requires the exact configured vehicle ID. These actions set a desired state rather than toggling it, so retrying an automation does not reverse the setting. Omitted options are retained, except that selecting one of the mutually exclusive Price Level battery/grid policies turns the other off.

New setups use actions rather than adding EV mode switches to the integration screen. Existing Solar Surplus EV Charging switches retain their entity IDs and visibility, so current automations keep working, including device- or area-targeted switch actions. They are not automatically hidden or removed. You can migrate switch-based automations to `power_sync.set_solar_surplus_charging` at your convenience. Only hide an old entity after updating indirect automation targets too. Saved charging settings and the app's charging controls are preserved.

For example, an automation can disable Scheduled Charging when the home battery reaches your chosen minimum:

```yaml
action: power_sync.set_scheduled_charging
data:
  entry_id: YOUR_POWERSYNC_ENTRY_ID
  enabled: false
```

Re-enable it with the same action and `enabled: true`. Check battery charge both when your morning window begins and when it crosses the minimum; a numeric-state crossing alone misses a battery already below the threshold. Include an appropriate check after Home Assistant restarts. Use a margin above the battery's absolute minimum because telemetry and charging evaluation are periodic.

These actions change the mode's saved eligibility, not the physical charger directly. Scheduled Charging, Price Level and Smart Schedule apply changes on the normal EV evaluation cycle. Solar Surplus also uses its existing disable cleanup. Enabling a mode does not force a charging start, and disabling one mode does not disable other eligible charging modes. A successful action confirms the setting was saved, not that the charger physically stopped. Monitoring Mode and existing ownership and provider safeguards still apply.

## Solar Surplus stop delay on Sigenergy

In PowerSync's Home Assistant integration options, open **EV charging** and turn on **Pause Solar Surplus without the stop delay when the Sigenergy battery discharges**. It is off by default. When spare solar can no longer sustain the charger's minimum and fresh, matching meter readings show the home battery discharging into the site, PowerSync can pause its running Solar Surplus session on the next evaluation instead of waiting out the stop delay. It still lowers the charge rate rather than pausing if enough solar remains for a lower rate.

This applies to PowerSync-managed Generic and Sigenergy EVAC sessions, not Smart Solar, manual charging, or Boost. A Generic charger needs a configured power meter. Missing, stale or conflicting measurements leave the existing rules in force. A shared pause still waits for confirmed idle before a new start, and the normal start delay applies when solar returns. Expect more pauses on cloudy days if you enable it.

## Price Level on an already-running Generic charger

For a standalone Generic charger, grid-eligible Price Level can take over an already-running charge without sending another Start. It needs an on switch and a charging status or positive power reading no more than an hour old, with no contradictory reading. If PowerSync recently asked the switch to turn off, it needs a later switch-on report and charging feedback from that new on period. If evidence is missing, it does not take over or send a compensating Stop. A new Start still requires post-command confirmation, and a shared charger still needs fresh physical evidence for the selected logical vehicle.

## Smart Schedule charging rules

After you press Stop on a Generic or Sigenergy EVAC charger, Smart Schedule waits 15 minutes before starting that charger again, even in a planned grid window. An explicit Start or Boost still works immediately if the charger is otherwise ready and any previous Stop has been confirmed.

On a shared Generic or Sigenergy EVAC, a Solar Surplus or Smart Solar session that has paused at 0 A cannot count time from before the charger was confirmed idle toward its next sustained-surplus start. Waiting for that Stop confirmation does not put Smart Schedule into its charger-failure retry delay.

In the EV dashboard, open **Smart Schedule → Charging rules** for the logical vehicle you want to edit. Set its default strategy, import price limit, and battery or grid protections. A blank weekday override inherits that vehicle's default. Strategy and price use the Home Assistant weekday of the next departure (or today if none is set); battery and grid protections use the local weekday when charging runs. **Meet Deadline** can use grid energy above the price limit. Saving the rules does not select another vehicle or start a charge.

If the planned solar and ordinary grid windows together fall short of a **Meet Deadline** target, Smart Schedule can plan to use spare solar first and buy only the missing energy in those solar windows, even above **Maximum grid price**. It does not bypass no-grid settings, demand windows that block grid charging, or the site's import and charger limits. If the charging strategy, selected vehicle, or active plan changes before the charger command, the old top-up cannot authorize a paid start.

In a Smart Schedule preview, a current battery plan that covers the full forecast hour reserves only the battery charge planned for that hour, up to the configured parallel-charge reserve. If the battery plan is stale, incomplete, or below the solar battery floor, the preview keeps the configured reserve. This changes the preview, not the site's adopted plan or charger commands.

When the home battery has priority during a free-grid Smart Schedule window, PowerSync can slow or pause a Generic or Sigenergy EVAC charger to give a Sigenergy home battery room for its planned grid charge. A battery command reduced by the site import limit is not treated as battery taper. Once the battery command recovers, PowerSync briefly keeps that room available while the battery ramps up. If fresh readings still show lower battery intake and spare import capacity afterward, the EV can use the spare room. The vehicle's charging rules and the site's import limit still apply.

**Learn from my trips** treats the target saved for each logical vehicle as its floor. For example, a week of short trips won't lower a saved 80% target; a learned target must be at least 10 percentage points higher to be suggested. To lower the target, edit it under **Advanced** or explicitly accept the lower target offered for a no-grid conflict. See [Smart Schedule trip learning](wiki/Smart-Optimization.md#smart-schedule-setup-in-home-assistant) for how PowerSync uses local trip history.

During managed grid charging, a running Generic or Sigenergy EVAC charger can keep its current rate if the home battery is already charging more than 200 W above its reserve and fresh, matching site and charger measurements show grid import up to and including 100 W over its limit. This cannot start or speed up the car. If readings are stale or out of sync, or the overrun exceeds 100 W, the usual reductions apply. Battery reserve and lower EV plan limits still apply. The allowance does not apply to no-grid charging or when per-phase load management applies.

### Off-grid charging on Sigenergy

When the Sigenergy plant reports that it is off-grid, Scheduled Charging, Price Level, and Smart Schedule wait rather than start or increase automatic charging on a Generic or Sigenergy EVAC charger. PowerSync requests Stop for automatic sessions it already owns. An unavailable grid reading does not release an active hold; the plant must report that it is back on-grid. If the grid returns or you turn the hold off before the Stop is sent, PowerSync skips that Stop. Once sent, a shared charger still needs a fresh idle reading to settle it.

This setting is on by default. To turn it off, open **EV charging** in PowerSync's integration options and switch off **Pause automatic EV charging while Sigenergy is off-grid**. On its own it does not stop manual charging, Boost, ordinary Solar Surplus, or charging started outside PowerSync.

To include those charges, turn on **Stop all EV charging while Sigenergy is off-grid** in the same menu. It is off by default and overrides the narrower pause while enabled. It blocks new PowerSync starts and positive rate changes during a confirmed island, and requests Stop for a managed session or fresh evidence of charging at a configured Generic or Sigenergy EVAC loadpoint. If a shared charger has no confirmed selected profile, PowerSync will not send an anonymous Stop.

For a standalone charger that still reports charging, PowerSync retries after one minute if a sent Stop failed, or after five minutes if it was accepted. With no current charger evidence it does not send an untracked retry. Shared chargers keep their existing pending-Stop checks and require fresh evidence of idle before the fence is removed. The option does not control cars away from home, run in monitoring mode, or restart a manual or external charge when the grid returns. It is not a substitute for the inverter's own backup protection.

## Manual Starts

If a manual Start on a Generic or Sigenergy EVAC takes more than 20 seconds, the dashboard or app may report that the request was accepted. This does not mean charging has started. Check the charger status. A Stop from the dashboard or app cancels a pending Start, and an old Start request cannot take over a replacement charger session.

## Keep the home battery during a manual charge

In the EV dashboard, **Limited Grid + Solar** and **Full Grid + Solar** manual Start offer **Keep home battery for the house**. It is off by default. When PowerSync controls the inverter and confirms the selected charger is drawing power, it can hold home-battery discharge while continuing to allow battery charging. The hold is site-wide: household demand can also move to the grid while it applies. It does not override a manual inverter command or remove EV site limits.

The latest accepted dashboard grid Start updates the choice; Solar Only and Boost do not use the checkbox. A timed Full Grid + Solar session saves its choice. On a shared charger it only resumes when PowerSync can still identify the original selection and verify live draw. Limited Grid + Solar is not resumed as a fixed-rate charge after restart. If the dashboard does not show a resumed session, verify the charger state before requesting another Start.
