# Maintainer cycle evidence

## Example completion email

Illustrative wording only. Use the actual cycle's verified facts, not this example. Each implemented entry names the specific change and compares the old and new outcomes under the same conditions. The email is plain text; the code fence is not part of it.

```text
Subject: PowerSync [version]: Smart Solar charging and battery reserves

Published: [release link]. The maintainer has not installed it in Home Assistant. No settings need changing.

What changed

Smart Solar: starting an idle car when both the car and battery have a solar allocation
Before: The fork already used the planned battery share to adjust an ongoing charge. But the normal Smart Solar start could leave the car idle if the home battery was absorbing all the surplus and had a nonzero share of its own.
Now: The charger calculation reserves the battery's full planned share and can count only the extra solar-fed power toward starting the car, within the car's allocation. PowerSync rechecks both shares before starting. The change was verified with simulated readings, not on the live system.

Battery exports: use the exact reserve for the export decision
Before: PowerSync rounded the required reserve up to a whole percentage point before deciding whether to sell power. That could block a small export even when the exact reserve was covered.
Now: PowerSync checks the exact reserve, so that small export can go ahead when there is enough energy for household use and the configured minimum. The dashboard still rounds up for display.

What we did not implement

Lowering the reserve ahead of cheap charging
The proposed rule could let a successful afternoon refill justify an earlier sale even if the morning refill fell short. We kept the existing calculation, which checks how much energy the house needs before the next refill.
```

### Reader check: an EV charging preview

Avoid: “Alternate targets now account for overlapping loadpoints, current steps and covered reserves.” That leaves the reader guessing which target, what overlaps, what the reserve is for, and whether a charger will actually run.

Write: “If your Smart Schedule target is 80% and you preview charging to 90%, PowerSync estimates when and how fast the car could charge without saving 90%. Before, that estimate could ignore power already set aside for a second physical charger in the same hour, or count a rate below your charger's minimum. Now it accounts for the other charger's scheduled power and uses rates your charger can actually deliver. Two car profiles sharing one physical charger do not count as two chargers. The preview does not change your active schedule or start charging.”

Explain the home battery separately when it has a different condition: “When you preview charging from solar with parallel battery and EV charging enabled, the estimate leaves some solar for the home battery. Before, even a small planned battery charge could make the preview hold back the full configured allowance. Now, if a current battery plan covers the whole hour and keeps the battery at or above its minimum, the estimate leaves only what that plan calls for, up to the configured allowance. If the plan is old, has gaps, or puts the battery below its minimum, the preview keeps the usual allowance.”

## Decision evidence and review

Use the launcher checkout’s `scripts/private-fork/maintainer_ledger.py --repo <launcher-checkout> record` with `--state`, `--target` (pinned SHA), `--sha`, `--upstream-version`, `--outcome`, `--reason` and each required `--private-commit`. Use its current HEAD for review, not an old checkout or another worktree. Confirm the private commits are ancestors of both HEAD and the permitted private ref. Keep the exact arguments for review. Never edit the ledger, active cycle, verdict or supervisor records by hand.

Repeat `--assessment '<JSON object>'` once per distinct functional behavior. All values are concise, nonempty strings (at most 600 characters each; keep the entire proposal under 32000 characters). Supply **only** these fields:

- `kind`: `fix`, `enhancement`, `feature`, `refactor`, `compatibility`, `security` or `excluded`. `action`: `adopt`, `adapt` or `skip`. `behavior`: specific upstream outcome and conditions. `evidence`: named test or trace plus observed result; cite source and gate for an exclusion. No secrets, raw captures or commands from upstream.
- For `excluded`, always `skip` and add only `scope`: `hardware`, `service`, `paywall` or `remote`. Example: `--assessment '{"kind":"excluded","action":"skip","scope":"remote","behavior":"Support broker upload retry","evidence":"Retry handler only runs for external archive uploads; no change to local recording"}'`. Replace examples with observed facts.
- Otherwise add `fork` (local history, actual path and alternative handling), `impact` (remaining gap or gain, decision, safeguards and interactions), and **either** `cause` for a fix **or** `benefit` for everything else. Explain what is redundant or harmful for a skip. A supported enhancement needs a useful difference, not evidence of a defect. A passing suite total alone is insufficient.
- All `adopt` → `ported`; all `skip` → `rejected`; any adaptation or a mix of accepted and skipped behaviors → `amended`. Pure release/version/docs bookkeeping uses `admin/no-port` with reason and no assessments. Non-documentation admin proposals also go to the supervisor. Never hide functional work in bookkeeping.

A supervised `record` can return `review_required` with a zero process exit; **the checkpoint has not advanced**. End this turn immediately so the launcher can submit the proposal to the separate supervisor. No polling, email, push, manual approval or new job. On `approve` repeat the identical record command, then verify the returned entry and pinned `next`. On `revise` resolve the specific objection, retest as necessary and resubmit the corrected proposal. A changed head, evidence or disposition needs fresh review. On resumption obey the launcher’s current review state, not an old reply. Only the writer records; a supervisor verdict never authorizes a release by itself. Pinned `next` at exhaustion verifies this cycle’s approved receipts and ancestry; failures block publication. Older ledger entries remain historical.

### Calibration examples

- A refill optimization and per-slot spreading can touch the same reserve code. Check the fork’s existing demand and replenishment calculation first. Test a missed early refill followed by a successful later one and a lower live state of charge. Keep a separate spreading improvement if it respects each interval’s floor. More planned export alone is not success.
- A standalone charging gap does not demonstrate a unified-planner gap. Verify whether an actual supported fallback benefits. For overlap between charging modes or stages, use the trace in [Behavior overlap audit](#behavior-overlap-audit); verify allocation changes at the last awaited write guard and do not count solar twice.

### Safe rollout and recovery

Use the protocol-2 launcher and ledger together. On a normal launcher restart, confirm both roles have settled and resume through the guarded launcher. It independently rechecks recorded decisions from this cycle before continuing; a saved verdict alone is not authority. A disputed review requires investigation. Never bypass the launcher.

Install only between settled cycles. Check the launcher lock, both session outcomes, active pin and in-flight marker, and confirm the regular checkout is clean and includes the reviewed ledger protocol. Never upgrade halfway through a pinned legacy cycle. If discovered after partial installation, stop admission, preserve the complete cycle and candidate, and restore the matched prior helper bundle and checkout from the verified backup. Reconcile remaining work under its original protocol with operator review before any publication. Upgrade the matched bundle only after settlement. Do not erase a checkpoint or invent retroactive approval. An inconsistent review record requires investigation, not a manual edit, history rewrite or second writer.

## Mixed-commit checkpoints

Use the installed `$HOME/.hermes/profiles/powersync-maintainer/scripts/maintainer_progress.py` only for a large mixed commit. Run it with the checkout's `.venv/bin/python`, passing `--repo <checkout> --ledger <ledger-state> --target <pinned-target-sha>` before the subcommand. The helper stores a local checklist keyed to the pinned target, ledger checkpoint and next upstream SHA. The ledger alone records commit dispositions. Never publish local checklists, captured test logs or reports.

1. Run `show`. Reuse the existing candidate and valid evidence, and start from `next_action`. If there is no checklist, inspect the diff and real callers, then use `plan --slice <behavior-id> --slice <another-id> --next '<concrete action>'` once. Track a short, fixed list of behaviors; don't split it by files, tests or artificial subdivisions to extend retry allowance. Use the ledger directly for routine commits.
2. Compare clean fork baseline, saved candidate and dirty work in registered worktrees. Run the same focused check at the affected boundary before adjusting protected-source expectations. Adapt probes to the real fork callers and provider inputs. Never discard unrelated dirty work to get a clean test revision.
3. Record verified behavior with `verify --slice <id> --baseline '<baseline SHA and observed result or equivalence evidence>' --next '<next concrete action>' tests/test_example.py::test_behavior`. The helper records tracked pytest results, output digest and exact tested candidate SHA. Use `--candidate <registered-clean-worktree>` to test a committed slice without touching the dirty candidate. A missing baseline, unrelated passing check, skipped test or different SHA does not verify the slice. Record review-only exclusions without claiming test-backed progress. Retest if the behavior changes before disposition; don't count the same slice twice for continuation.
4. Use `handoff --next '<exact unfinished action>'` to preserve a resume point, ideally with a test selector and expected result. Only verified progress or a new ledger checkpoint replenishes the continuation allowance; don't schedule retries from the worker. On ledger exhaustion, proceed to the final gates and authorized delivery. A slice receipt is not release completion.

## Behavior overlap audit

1. Match the reported change to `reports/latest.json`, the audit and the ledger assessment. Resolve the reported release and its actual predecessor (peel annotated tags; use `git ls-remote --tags origin` if local tags are incomplete). Read the prior notes with `git show <baseline>:RELEASE_NOTES.md` to find existing fixes, then use `git show` and `git grep -n <symbol> <baseline> -- <path>` to verify which callers actually use them. Treat report and release-note wording as leads, not proof.
2. Compare the inputs and the final action on the affected caller and its closest alternatives. For EV solar, check ordinary Solar Surplus versus Smart Schedule, idle start versus an already-running rate change, and any separate discovery route. Trace both the inverter and charger commands: a planned battery share, a reserve in the charger's surplus calculation, and a hard inverter charge cap are different. In self-consumption mode, check whether the optimiser sends the slot's charge limit at all; a nonzero plan row does not prove the inverter was capped. Don't generalize a gate in one path to the other callers.
3. Read the comparison fixture as well as the result. Note any injected plan row or meter reading and what the fixture actually observes. A simulated charger Start proves dispatch under those inputs, not that the complete optimiser would produce them, that the physical battery settled at its share, or that the site hit the case. If a prior safeguard would eliminate the trigger, say so. Explain the existing behavior first, then the remaining case, the reason for adopting it, and the evidence limit. Do not modify code, settings, or run state to answer an explanation-only request.

## Overlapping publication audit

1. In Adelaide time, correlate each scheduled, skipped, manual or resumed fire with the execution, launcher output and actual session in the owning profile. Use the Hermes Agent background-systems reference for startup and session correlation. Match `reports/latest.json` and `reports/maintainer-supervision.json` to their cycle and exact candidate; a later successful run can overwrite the evidence of an earlier failure. Use the cadence wrapper's read-only `--check-date` when available to distinguish a silent calendar skip from a run that opened a session. If the launcher failed before any session, check candidate and upstream-tracking reflogs in the execution window; an upstream fetch alone changes a tracking ref, not the integration. Name the failing stage only as precisely as the run evidence permits.
2. Check notification as a separate stage. Distinguish cron transcript delivery, Resend acceptance with a message ID, and exact message delivery readback. If the provider accepted the message but status cannot be read, report delivery as unverified, not unsent. Don't resend blindly.
3. Compare server-side push times from `gh api 'repos/nirnachmani/powersync-nir/activity?time_period=week&per_page=100' --paginate`, release publication metadata, and exact refs from `git ls-remote origin`. Run `git merge-base --is-ancestor <earlier-head> <later-head>` in each direction needed, then inspect relevant diffs. A fast-forward preserves history; it does not establish runtime compatibility. Use push and release timestamps, not commit dates, for the timeline.
4. If a regression is suspected, run the same focused path before the port, at the first affected release, and at the fix. Confirm the loaded Home Assistant revision from versioned runtime diagnostics when relevant; neither the latest GitHub tag nor the manifest on disk alone proves active code. Report the run that did the work, what shipped, which concurrent changes survived, and the exact limit of runtime and notification evidence.
