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

On the Home Assistant EV panel, open **Car settings** to edit a saved EV on
a Generic or Sigenergy EVAC charger. The Solar Charging switch, priority,
minimum and maximum charge rates, phases and voltage use the same profile as
the mobile app. Each car on a shared charger keeps its own settings. Saving
another car's preferences does not select it or send a charger command.

```yaml
action: switch.turn_on
target:
  entity_id: switch.power_sync_solar_surplus_ev_charging
```
