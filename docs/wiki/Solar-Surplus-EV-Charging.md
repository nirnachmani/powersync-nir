# Solar Surplus EV Charging

Use **Solar Surplus EV Charging** on the PowerSync **EV Charging** device to
control the same setting as the app's Solar Surplus toggle. Its suggested entity
ID is `switch.power_sync_solar_surplus_ev_charging`; Home Assistant may assign a
suffix if that ID is already in use. The switch supports `switch.turn_on`,
`switch.turn_off`, and `switch.toggle` in dashboards, scripts, and automations.

Turning it on enables automatic Solar Surplus evaluation using your existing
vehicle, surplus, battery SOC, and export-price settings. Charging starts when
those conditions are met. Turning it off saves the disabled setting and
immediately requests a stop for Solar Surplus sessions; other charging modes
keep their own controls. A failed charger stop is logged, so an off switch is
not confirmation that the physical charger stopped.

When the Solar Surplus export-price limit pauses a session, the status shows
the export value and limit, or reports that the export price is unavailable.
If the PV reading shows almost no generation, such as at night, it instead
says **No solar generation right now**. This message does not change the
charging rules or confirm that a stop has completed.

When the home battery level is unavailable, Solar Surplus and Smart Schedule
wait before starting or resuming. A running session can continue if its other
conditions still allow charging. A real 0% reading still applies the configured
battery floors; price, surplus, site limits, and pending Stops remain in force
even when the battery level is unknown.

The setting survives restarts and stays synchronized with app changes. It is
off by default on installations without a saved Solar Surplus setting and is
unavailable while automation storage is not ready. Configure your EVs and
chargers before enabling it.

```yaml
action: switch.turn_on
target:
  entity_id: switch.power_sync_solar_surplus_ev_charging
```

## Running Sigenergy EVAC at zero export

With site optimisation disabled, Solar Surplus can test one extra amp on an
already charging, non-shared Sigenergy EVAC when the home battery is full and
the site confirms zero export. This test does not change the inverter's export
limit or start an idle charger. It keeps the higher rate only if fresh charger
and site readings show solar covering the increase; otherwise it returns to a
safe rate or stops charging if that rate cannot be verified. Configured charging
and site limits still apply. If site optimisation takes over during a test,
its current decision for that vehicle takes precedence.

## Per-car settings

On the Home Assistant EV panel, open **Car settings** for a saved EV on a
Generic or Sigenergy EVAC charger. You can edit Solar Charging, priority,
minimum and maximum charge rates, phases and voltage. The mobile app's
**Your EVs & Chargers** reads the same saved profile. Solar Charging opts
that car into automatic Solar Surplus; the site-wide mode must also be on.
Turning it off is handled on the next control update. Use charger power to
confirm that a running charge has stopped.

On a shared charger, saving an inactive car's settings does not start it or
change the active car's settings. The saved limits apply when that profile is
selected and the charger is available after any outstanding handover.
