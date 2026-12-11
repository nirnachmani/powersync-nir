# Maintainer-server bootstrap

Scheduler execution status is not a maintenance outcome. After a run exits,
check `maintainer_ledger.py next` at the same pinned SHA and the current
structured report described in the installed skill. Keep the existing
candidate and resume pending review or finalization with a single verified
successor when authorized. Do not enable a paused recurring job as a side
effect of catch-up. Surface evidenced blockers and repeated exits without
new verified behavior or ledger progress rather than retrying indefinitely.

This guide prepares a dedicated Hermes profile on the separate always-on
maintainer server. It is a manual procedure; this repository does not create a
profile, configure credentials, schedule a job, contact a remote, or deploy
PowerSync.

## Manual prerequisites

Before installing the tracked skill, an operator must provide:

- An Ubuntu server with Hermes already installed and the fork checkout.
- A named Hermes profile, `powersync-maintainer`, at
  `~/.hermes/profiles/powersync-maintainer/`; do not use the default profile.
- A working Python environment for the private fork and the required local test
  dependencies.
- A GitHub credential with repository-scoped read/write access only to
  `nirnachmani/powersync-nir`. Do not grant organisation administration or
  broader scopes than this repository requires.
- A documented, separately authorised deployment/rollback procedure. It is not
  installed or invoked by this bootstrap.

Create the profile manually if it does not already exist:

```bash
hermes profile create powersync-maintainer
hermes profile show powersync-maintainer
```

Set that profile's terminal working directory to the fork checkout using
the server's reviewed Hermes configuration. Keep the profile isolated: do not
clone default-profile credentials, Home Assistant tools, cron jobs, or existing
sessions into it.

## Verify approved remote before authorising any write

From the fork checkout, inspect every configured remote and identify the
intended approved deploy remote. Do not rely on repository visibility.

```bash
git remote -v
git remote get-url origin
git remote get-url --push origin
gh repo view nirnachmani/powersync-nir --json nameWithOwner,url
```

Continue only when the returned owner/name is exactly `nirnachmani/powersync-nir`
and both origin URLs identify that approved GitHub repository. If any result
is missing, unexpected, or inaccessible, stop and repair the server
configuration outside an autonomous maintenance run. Never push to the
`upstream` remote, force-push, delete branches, or change repository
visibility.

## Least-privilege profile policy

Enable only the capabilities necessary for source maintenance:

- terminal and file tools, constrained to the fork checkout and
  disposable candidate worktrees;
- web/GitHub read tools for explicit upstream review and approved-origin
  verification;
- GitHub credentials restricted to the approved repository.

Do not enable general Home Assistant control tools, deployment credentials,
cron-management tools, public-repository credentials, or secrets-discovery
capabilities. A separately reviewed deployment wrapper may be made available
later only if it is limited to the PowerSync integration and validates candidate
gates first; this bootstrap does not add one.

## Install the tracked skill

Run the repository script from a reviewed checkout, supplying the full named
profile path explicitly. The script copies the tracked `SKILL.md`, its linked
`references/cycle-evidence.md`,
`maintainer_progress.py`, `maintainer_catchup_monitor.py`,
`maintainer_completion.py`, and `maintainer_supervisor.py` locally. It
performs no network operation and makes no cron, Home Assistant, Git remote, or
deployment change.

```bash
cd /path/to/private-fork
scripts/private-fork/install_maintainer_skill.sh \
  "$HOME/.hermes/profiles/powersync-maintainer"
```

The script refuses a missing argument, a path not named
`powersync-maintainer`, and a nonexistent profile directory. It never targets
the default `~/.hermes` profile.

## Verify installation and maintenance readiness

```bash
PROFILE_HOME="$HOME/.hermes/profiles/powersync-maintainer"
test -f "$PROFILE_HOME/skills/powersync-private-updates/SKILL.md"
cmp docs/private-fork/hermes-skill/powersync-private-updates/SKILL.md \
  "$PROFILE_HOME/skills/powersync-private-updates/SKILL.md"
cmp docs/private-fork/hermes-skill/powersync-private-updates/references/cycle-evidence.md \
  "$PROFILE_HOME/skills/powersync-private-updates/references/cycle-evidence.md"
for helper in maintainer_progress.py maintainer_catchup_monitor.py maintainer_completion.py maintainer_supervisor.py; do
  cmp "scripts/private-fork/$helper" "$PROFILE_HOME/scripts/$helper"
done
hermes profile show powersync-maintainer
python scripts/private-fork/validate_local_architecture.py
scripts/private-fork/run_private_tests.sh
```

The file comparisons verify the installed policy and helpers are exactly the
repository source. The remaining commands verify profile identity and local source gates;
they do not authorise a candidate merge, push, release, or deployment. Review
`docs/private-fork/hermes-skill/powersync-private-updates/SKILL.md` before any
maintenance run. Deployment remains prohibited until a separate operator
authorisation and the approved server procedure are both present.

## Install the paused review cron explicitly

The repository supplies a portable installer, but it does nothing unless the
operator passes `--apply`. Run it only on the dedicated remote server after the
skill installation and approved-origin checks above. All artifact paths are
explicit and must remain inside the named profile home; the ledger state must
remain outside the reports directory (including `latest.json` and `latest.md`),
and the checkout root is the job's fixed work directory.

The cron launcher opens distinct supervisor and maintainer chats in the same
profile. It samples the pinned ledger and receipts during work and feeds the
supervisor after each worker return. The supervisor has no repository tools.
Read the role IDs, last verdict, and approved blocker in
`reports/maintainer-supervision.json`. A separate
`maintainer-completion.in-flight.json` fence survives a detached or interrupted
CLI. Before clearing it, verify the associated Gateway turn is no longer
running (use the CLI submission timestamp when the first session ID was never
returned). Do not clear the fence just because the cron execution has ended.
The supervision record also fences an unconfirmed supervisor turn; verify it
settled before manually recovering that supervisor. The writer runs foreground
commands; a live Hermes background process in the profile blocks replacement.

To enable decision email only, provision a private `state/maintainer-decision-email.json`
with the owner's approved `from` and `to` addresses. The launcher uses the named
profile's existing `mcp_servers.resend.env.RESEND_API_KEY` (PyYAML is required for
the launcher interpreter). Never commit the route or credential. A current
`needs_decision` attempts one email, even if later cron ticks see the same request.
The email contains only the decision ID. Review the question and alternatives in
Hermes rather than forwarding the potentially sensitive worker evidence by email.
Check `decision_alert` in the supervision record or cron output. `accepted` is
provider acceptance, not inbox delivery; check with the provider before manually
retrying an unconfirmed attempt. Routine cron output can stay local.

On `needs_decision`, resolve the decision in the operator workflow
(for example, apply a reviewed change to the fork policy or candidate). Then
reopen the exact request so the supervisor can reassess the actual state. A
local report or free-form answer never gives the maintainer new authority.

```bash
python3 "$PROFILE_HOME/scripts/maintainer_completion.py" --recheck-decision \
  "$PROFILE_HOME" '<request-id>'
```

Specify `--launcher <basename>` for a catch-up or nondefault launcher. After
verifying an external service or access is restored, use
`--recheck-operational "$PROFILE_HOME"` to permit another attempt; this does not
start a run or authorize a product decision.
The worker uses only the explicit PowerSync tool allowlist (terminal, files,
skills, web, todo, Resend). Set the named profile's
`cron.script_timeout_seconds` to at least `21600` and verify effective config
before activation; this job's script limit is a wall-clock limit for the whole
guarded run, not the per-turn agent inactivity limit.

When migrating an existing paused job, preserve its prompt and paths in the
launcher config, then set the existing job to `--no-agent --script <launcher>`.
If a cycle is unfinished, adopt its confirmed full `target` and original
starting checkpoint (`start`) in `state/maintainer_ledger.active-cycle.json`
before activating either launcher. Verify both against the saved cycle and
ledger. Do not substitute the current checkpoint when a cycle already recorded
unpublished outcomes. New cycles fetch and pin only after the active pin clears.
Verify its paused state and the installed helper hashes. The desktop's catch-up
monitor config must also pin the published `policy_commit`, `skill_sha256`,
`monitor_sha256`, `progress_sha256`, `completion_sha256`, and
`supervisor_sha256` before inspection.

```bash
PROFILE_HOME="$HOME/.hermes/profiles/powersync-maintainer"
cd /path/to/private-fork
scripts/private-fork/install_maintainer_cron.sh --dry-run \
  --repo "$PWD" \
  --profile-home "$PROFILE_HOME" \
  --ledger-state "$PROFILE_HOME/state/maintainer_ledger.json" \
  --reports-dir "$PROFILE_HOME/reports"

scripts/private-fork/install_maintainer_cron.sh --apply \
  --repo "$PWD" \
  --profile-home "$PROFILE_HOME" \
  --ledger-state "$PROFILE_HOME/state/maintainer_ledger.json" \
  --reports-dir "$PROFILE_HOME/reports"
```

Create the `state/` and `reports/` directories first. If this server has the
old `$PROFILE_HOME/state/upstream.json`, inspect and back it up, then migrate it
once to the distinct ledger output:

```bash
python scripts/private-fork/maintainer_ledger.py --repo "$PWD" migrate \
  --state "$PROFILE_HOME/state/maintainer_ledger.json" \
  --legacy-state "$PROFILE_HOME/state/upstream.json" \
  --baseline <exact-legacy-checkpoint-sha> \
  --migration-boundary v2.12.1418 \
  --migration-reference <honest-pre-ledger-reference>
```

`upstream.json` remains read-only backup/reference and is never a ledger output.
The installer verifies
that `origin` fetch and push URLs identify the approved GitHub repository, that the installed
`powersync-private-updates` skill exists, and that no active job with the same
name exists. It creates `powersync-private-upstream-review` **paused**, at
01:00 every third calendar date (`0 1 */3 * *`, host local time; month boundaries
reset the date pattern), with local/suppressed delivery only. It prints, but never runs, this
resume command:

```bash
hermes --profile powersync-maintainer cron resume powersync-private-upstream-review
```

Review the rendered dry-run command and the paused job before resuming it. Do
not change delivery to `origin`; review artifacts remain local.
