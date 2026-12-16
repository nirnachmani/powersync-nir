# Local control compatibility after v2.12.2118-nir.1

Base: `42d40ef3`. Compare with `dc51c6a8` (v2.12.2096-nir.10). All examples below use offline fixtures, not observations of a live equipment command.

## Battery reserve

- Keep the fork's `4ffefd5b` per-interval reserve, including intervening net household demand, assigned charging net of EV use, and the manual and hardware minima. Remove the separate grid-refill candidate pass from `03a90675` (upstream #323). Its validation only considered windows used by the predicted trajectory, then exposed lowered live floors for other windows too. In the two-window regression the first recharge finishes at 92.3%, the later one reaches 100%, and a measured 68% must still block the initial sale projecting below the energy needed before the first refill.
- Keep the per-slot Spread Export change. With 70% then 50% required, the old maximum-across-window logic cut two 4 kW slots to 2 kW each. Each original slot respects its own floor.
- Preserve fractional energy requirements instead of applying the upward rounding intended for the whole-percent display to the solver. A 27 kWh battery starting at 27%, 20% manual floor and 1.5 kWh net household demand before charging needs 26.03865% after export at 92% efficiency. A rounded 27% blocks the sale. Using the exact requirement allows 0.1888 kWh at 48 c/kWh before a -4 c/kWh refill, saving about 10 cents including the extra grid charge. A lower measured SoC must veto the same command. This is not permission to count hypothetical grid headroom as stored energy.

## EV charging

- `b15a25e1` / `7bb9effd` already use the battery reservation for a shared Solar Surplus opportunity (`solar_surplus`). The shared Smart paid-source code (`d75b86f3`) can also redirect uptake when evaluating a metered paid window (`smart_schedule`). Neither supplies a zero battery reservation to the separate Smart solar-surplus controller (`smart_schedule_solar_surplus`). Keep `4295ded0` for this third path. It uses the same surplus calculation, not a second energy credit. Require a positive solar allocation for this vehicle and an explicit near-zero scheduled battery charge, not missing data.
- Recheck the same schedule, plan, selected vehicle, interval, allocation and battery reservation through the existing write guards. The tests change the allocation or battery reservation while awaiting the limit or charge-complete check, and cover Generic and native Sigenergy EVAC. A stable 2 kW solar allocation with 0.3 kW household buffer permits a 7 A start after the configured two-minute delay despite incidental battery absorption.
- Remove `3a23231c` (standalone paid-window gap). It is excluded when site optimization is enabled. The existing optimizer-controlled late-plan, ownership and Solar handover paths stay in place.

No manual-setting migration, hardware settings, Android endpoint changes, maintainer changes or deployment. The retired trial's optional diagnostic is removed with its dashboard text. Keep the remaining 2118 ports, including physical profile selection and the settlement-price floor.
