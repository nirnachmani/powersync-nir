# Android app contract baseline

This directory protects compatibility with the released Android app before private backend changes.

## Static baseline

`fixtures/android-1.0.7-336-static-routes.json` was derived by intersecting HTTP view URLs registered by PowerSync `v2.12.1363` with strings in the released `com.powersync.mobile` 1.0.7 build 336 APK. It contains no capture data or credentials.

The vehicle-list field list comes from decoded app code. It is intentionally limited to fields actually observed as copied into the app model.

## Smart Schedule settings adapter

`fixtures/upstream-2.12.1903-smart-schedule.json` describes the server contract from upstream PR [#244](https://github.com/bolagnaise/PowerSync/pull/244); it is not a mobile capture. The real settings and status views return the canonical fields for configured Generic/EVAC profiles. The canonical source fields describe the vehicle defaults; they do not supersede this fork's detailed weekday settings and do not change the behavior of an existing schedule.

The same settings POST accepts target, weekday departure times, price cap, enabled state and the explicit trip-learning preference. It also maps a deadline toggle for a simple Cheapest policy to the existing Cost Optimized/Time Critical setting. A POST that changes a source, floor, grid-after-floor or a deadline that cannot be represented safely is rejected atomically; use the detailed Home Assistant editor for those policies. In particular, this fork retains its saved minimum-start and per-day rules and its existing free-grid exception for the legacy Solar Only policy. Reading or saving an unchanged canonical projection does not migrate anything or change the charger. `expected_settings` uses the same transaction as the write, and retired physical vehicle IDs cannot edit the logical profiles.

The automated tests exercise both supported shared charger backends through the real API and storage/reload paths. The current Android build's gating predicate and UI round trip still need on-device verification; do not infer them from the server fixture or the integration release number.

## Controlled physical capture

When a user-owned HA/app capture is available, run:

```bash
python scripts/private-fork/capture_android_contract.py raw.json sanitised.json
```

The script retains JSON object/list structure and non-sensitive values while redacting sensitive keys and IP-address strings. Review the result before committing it. Do not commit raw captures.

## Manual smoke checklist

Before a private release:

1. Remove or disable original PowerSync, then install PowerSync Nir.
2. Confirm the app loads and shows the existing Generic or Sigenergy EVAC charger view.
3. Save an existing schedule control and confirm it persists.
4. Open status and history views.
5. Confirm no app-facing error is shown.
