#!/usr/bin/env python3
"""Run one pinned maintenance cycle; a model reply is only a proposed stop."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

SHA = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"v[0-9]+(?:\.[0-9]+){2}-nir\.[0-9]+")
MAX_TURNS = 4  # one initial turn, then at most three same-session continuations
MIN_CRON_TIMEOUT = 21600  # leave multi-hour jobs their working time
PROFILE = "powersync-maintainer"
SKILL = "powersync-private-updates"
SAFE_TOOLSETS = ("terminal", "file", "skills", "web", "todo", "resend")
UPSTREAM_REF = "refs/remotes/upstream/main"
UPSTREAM_URLS = {
    "https://github.com/bolagnaise/PowerSync.git", "https://github.com/bolagnaise/PowerSync",
    "git@github.com:bolagnaise/PowerSync.git",
}
ORIGIN_URLS = {
    "https://github.com/nirnachmani/powersync-nir.git", "https://github.com/nirnachmani/powersync-nir",
    "git@github.com:nirnachmani/powersync-nir.git",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write(path, text, mode=0o600):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def configure(profile, name, config):
    """Create an explicit cron script and its private config, without activating it."""
    if profile.name != PROFILE or not re.fullmatch(r"maintainer-(?:regular|catchup)-[a-z0-9-]+", name):
        raise ValueError("Unapproved profile or launcher name")
    path = profile / "scripts" / f"{name}.py"
    config_path = path.with_suffix(".json")
    if config_path.exists() and read_json(config_path) != config:
        raise ValueError("An existing launcher has different settings; reconcile the paused job explicitly")
    atomic_write(config_path, json.dumps(config))
    atomic_write(path, "from pathlib import Path\nfrom maintainer_completion import main\n"
                       "raise SystemExit(main(Path(__file__)))\n", mode=0o700)
    return path.name


def run_output(repo, *args, timeout=15):
    return subprocess.check_output(args, cwd=repo, timeout=timeout, text=True,
                                   stderr=subprocess.DEVNULL).strip()


def git(repo, *args, timeout=15):
    return run_output(repo, "git", "--no-optional-locks", *args, timeout=timeout)


def ledger_next(repo, ledger, target):
    value = json.loads(run_output(repo, str(repo / ".venv/bin/python"),
                                  "scripts/private-fork/maintainer_ledger.py", "--repo", str(repo),
                                  "next", "--state", str(ledger), "--target", target))
    if (value.get("target") != target or not SHA.fullmatch(value.get("checkpoint", ""))
            or type(value.get("remaining")) is not int or value["remaining"] < 0
            or (value.get("next") is None) != (value["remaining"] == 0)):
        raise ValueError("Unexpected response from the pinned ledger")
    return value


def substantive_since(state, start):
    entries = state["entries"]
    if start != state.get("baseline"):
        for i, entry in enumerate(entries):
            if entry["upstream"]["sha"] == start:
                entries = entries[i + 1:]
                break
        else:
            raise ValueError("Cycle start checkpoint is not recorded in the ledger")
    return any(entry["outcome"] in {"ported", "amended"} for entry in entries)


def current_report(path, started_ns):
    try:
        with path.open(encoding="utf-8") as file:
            if os.fstat(file.fileno()).st_mtime_ns < started_ns:
                return {}
            result = json.load(file)
            return result if isinstance(result, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def verify_release(tag, head):
    from maintainer_catchup_monitor import latest_matches
    try:
        return latest_matches(tag, head)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def verdict(ledger, head, dirty, report, *, substantive, release_check, version=None):
    """Verify artifacts independently of the model's final prose and exit code."""
    if (report.get("target") != ledger["target"] or report.get("checkpoint") != ledger["checkpoint"]
            or report.get("candidate_head") != head or type(report.get("remaining")) is not int
            or report["remaining"] != ledger["remaining"]):
        return "continue"
    if report.get("status") == "blocked" and report.get("blocker_kind") in {"user_decision", "external_failure"}:
        if all(isinstance(report.get(k), str) and report[k].strip() for k in ("interruption_reason", "next_action")):
            return "blocked"
    if dirty or ledger["remaining"] or report.get("status") != "complete":
        return "continue"
    if report.get("completion") == "no_release_required" and report.get("published") is False and not substantive:
        return "complete"
    tag = report.get("release_tag")
    if (report.get("completion") == "published" and report.get("published") is True
            and report.get("final_gates") == "passed" and isinstance(tag, str) and TAG.fullmatch(tag)
            and (version is None or tag.startswith(version + "-nir.")) and release_check(tag, head)):
        return "complete"
    return "continue"


def selected_toolsets(config):
    configured = config.get("enabled_toolsets")
    if configured is not None:
        configured = expand_toolsets(configured)
    disabled = expand_toolsets(config.get("disabled_toolsets") or ())
    allowed = [t for t in SAFE_TOOLSETS if t not in disabled and (configured is None or t in configured)]
    if not allowed:
        raise ValueError("No approved PowerSync worker tools under the configured tool policy")
    return ",".join(allowed)


def expand_toolsets(names):
    # Expand only reviewed built-in bundles into the safe worker surface; never
    # pass a bundle or an unrecognized alias through to the child unchanged.
    selected = set(names)
    if selected.intersection({"hermes-cron", "hermes-cli", "coding"}):
        selected.update(t for t in SAFE_TOOLSETS if t != "resend")
    if "mcp-resend" in selected:
        selected.add("resend")
    return selected


def chat_turn(repo, hermes, prompt, session, config):
    with tempfile.TemporaryDirectory(prefix="powersync-turn-") as directory:
        usage = Path(directory) / "usage.json"
        return reported_turn(repo, hermes, prompt, session, config, usage)


def reported_turn(repo, hermes, prompt, session, config, usage):
    cmd = [str(hermes), "--profile", PROFILE, "--in", str(repo), "--usage-file", str(usage), "chat", "--oneshot",
           "--format", "stream-json"]
    if session:
        cmd += ["--resume", session]
    else:
        cmd += ["--skills", SKILL, "--toolsets", selected_toolsets(config)]
        for field, flag in (("model", "--model"), ("model_provider", "--provider"),
                            ("reasoning_effort", "--reasoning")):
            if config.get(field):
                cmd += [flag, config[field]]
    # Pass the instructions on stdin, not in process arguments. Never forward raw events/tool data.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as query:
        query.write(prompt)
        query.seek(0)
        with subprocess.Popen(cmd + ["--query-file", "-"], cwd=repo, stdin=query,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, errors="replace") as child:
            result = None
            assert child.stdout is not None
            for line in child.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("type") == "result":
                    result = event
            code = child.wait()
    if not result or not isinstance(result.get("session_id"), str) or not result["session_id"]:
        return None, False, False
    sid = result["session_id"]
    try:
        receipt = read_json(usage)
    except (FileNotFoundError, ValueError):
        receipt = {}
    canonical = settled_session(Path.home() / ".hermes/profiles" / PROFILE / "state.db", sid, receipt)
    return canonical or sid, code == 0 and result.get("exit_code") == 0, canonical is not None


def settled_session(db_path, attached, receipt):
    if not isinstance(receipt, dict):
        return None
    sid = receipt.get("session_id")
    if not isinstance(sid, str) or not sid or receipt.get("failure") == "unknown":
        return None
    # Stream JSON alone can also describe detach. The usage file is written only
    # after the Gateway view obtains a settlement, except its explicit unknown
    # outcome above. Confirmed startup/provider failures may lack an exit reason.
    if (receipt.get("completed") is not True and receipt.get("failed") is not True
            and receipt.get("interrupted") is not True and not receipt.get("turn_exit_reason")):
        return None
    if same_session(db_path, attached, sid):
        return sid
    if same_session(db_path, sid, attached):
        return attached
    return None


def same_session(db_path, previous, received):
    if previous == received:
        return True
    if not received:
        return False
    # Hermes may advance the physical row on compression. Only follow a verified
    # compression lineage, never an unrelated fork, reset, or freshly created chat.
    try:
        with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
            for _ in range(32):
                row = db.execute("SELECT p.id, p.end_reason FROM sessions s JOIN sessions p "
                                 "ON p.id=s.parent_session_id WHERE s.id=?", (received,)).fetchone()
                if not row or row[1] != "compression":
                    return False
                received = row[0]
                if received == previous:
                    return True
    except sqlite3.Error:
        return False
    return False


def guarded_turn(marker, turn, prompt, session, matches=lambda a, b: a == b):
    # A Gateway-backed CLI can detach while accepted work continues. Leave a durable fence
    # before submission; only a confirmed settled turn clears it. Crash/cancel fails closed.
    atomic_write(marker, json.dumps({"session_id": session, "submitted_at_ns": time.time_ns()}))
    received, ok, settled = turn(prompt, session)
    if settled and received and (session is None or matches(session, received)):
        atomic_write(marker.with_name("maintainer-completion.last-session.json"),
                     json.dumps({"session_id": received, "finished_at_ns": time.time_ns()}))
        marker.unlink()
    elif received:
        atomic_write(marker, json.dumps({**read_json(marker), "observed_session_id": received}))
    return received, ok, settled


def cycle_state(repo, ledger, active, config):
    if active.exists():
        state = read_json(active)
        if not all(SHA.fullmatch(state[k]) for k in ("target", "start")):
            raise ValueError("Invalid saved cycle pin")
        if config.get("target") and (state["target"], state["start"]) != (config["target"], config["start_checkpoint"]):
            raise ValueError("Another pinned maintenance cycle is already recorded; reconcile before starting")
        return state
    target = config.get("target")
    if not target:
        if git(repo, "remote", "get-url", "upstream") not in UPSTREAM_URLS:
            raise ValueError("Unapproved upstream fetch destination")
        git(repo, "fetch", "--no-tags", "upstream", f"refs/heads/main:{UPSTREAM_REF}", timeout=90)
        target = git(repo, "rev-parse", "--verify", f"{UPSTREAM_REF}^{{commit}}")
    if not SHA.fullmatch(target):
        raise ValueError("Expected full upstream target SHA")
    current = ledger_next(repo, ledger, target)
    start = config.get("start_checkpoint", current["checkpoint"])
    if not SHA.fullmatch(start):
        raise ValueError("Expected full start checkpoint SHA")
    state = {"target": target, "start": start}
    atomic_write(active, json.dumps(state))
    return state


def run_cycle(repo, ledger, report, config, turn, *, release_check=verify_release, matches=lambda a, b: a == b):
    for option in (("origin",), ("--push", "origin")):
        if git(repo, "remote", "get-url", *option) not in ORIGIN_URLS:
            raise ValueError("Unapproved fork origin")
    active = ledger.with_suffix(".active-cycle.json")
    state = cycle_state(repo, ledger, active, config)
    target, start = state["target"], state["start"]
    guard = (f"\n\nGuarded cycle: target {target}; starting ledger checkpoint {start}. Use only this full "
             f"target SHA and do not refetch or repin. Ledger: {ledger}. Final structured report: {report}. "
             "Continue from the saved candidate and receipts. Reconcile any existing release or email "
             "acceptance before sending or publishing again. A saved handoff is not a final result.")
    started_ns = time.time_ns()
    prompt, session = config["prompt"] + guard, None
    snapshot = None
    for _ in range(MAX_TURNS):
        received_session, ok, settled = turn(prompt, session)
        snapshot = ledger_next(repo, ledger, target)
        if not settled or not received_session or (session is not None and not matches(session, received_session)):
            return "unverified_detach", 1, snapshot
        head = git(repo, "rev-parse", "HEAD")
        dirty = bool(git(repo, "status", "--porcelain"))
        current = current_report(report, started_ns)
        substantive = snapshot["remaining"] > 0 or substantive_since(read_json(ledger), start)
        result = verdict(snapshot, head, dirty, current, substantive=substantive,
                         release_check=release_check, version=config.get("version"))
        if result == "complete":
            active.unlink()
            return result, 0, snapshot
        if result == "blocked":
            return result, 1, snapshot
        if not ok or not received_session:
            return "interrupted", 1, snapshot
        session = received_session
        next_item = snapshot["next"]
        action = (f"continue the oldest pending commit {next_item['sha']} at its saved next action"
                  if next_item else "finish or reconcile final gates, publication if required, and the final report")
        prompt = (f"Completion guard: the previous reply did not satisfy the on-disk completion contract. "
                  f"The exact ledger has {snapshot['remaining']} remaining; {action}. "
                  "Perform that work now with tools in this session. Keep the candidate and verified receipts. "
                  "Return only after a verified outcome or a current evidenced blocker." + guard)
    return "stalled", 1, snapshot


def profile_setting(repo, hermes, key, *, optional=False):
    result = subprocess.run([str(hermes), "--profile", PROFILE, "config", "get", key], cwd=repo,
                            timeout=15, text=True, capture_output=True)
    if optional and result.returncode == 1 and f"Config key not set: {key}" in result.stdout + result.stderr:
        return None
    if result.returncode != 0:
        raise ValueError(f"Could not read profile setting: {key}")
    return result.stdout.strip()


def configured_list(value):
    if value is None:
        return None
    if value == "[]":
        return []
    if value and all(re.fullmatch(r"\s*-\s+[a-zA-Z0-9_-]+\s*", line) for line in value.splitlines()):
        return [line.strip()[2:].strip() for line in value.splitlines()]
    raise ValueError("Expected a simple profile toolset list")


def main(launcher):
    profile = launcher.resolve().parent.parent
    try:
        if profile.name != PROFILE:
            raise ValueError("Requires the isolated powersync-maintainer profile")
        config = read_json(launcher.with_suffix(".json"))
        repo, ledger, report = (Path(config[k]).resolve() for k in ("repo", "ledger", "report"))
        if not (ledger.is_relative_to(profile) and report.is_relative_to(profile)) or ledger == report:
            raise ValueError("Ledger and report must be distinct paths inside the named profile")
        with (profile / "state/maintainer-completion.lock").open("a") as guard_lock:
            fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            marker = profile / "state/maintainer-completion.in-flight.json"
            if marker.exists():
                print('{"status":"unverified_detach","action":"Confirm the previous Gateway turn ended before clearing the fence"}')
                return 1
            hermes = Path.home() / ".local/bin/hermes"
            configured_timeout = profile_setting(repo, hermes, "cron.script_timeout_seconds")
            timeout = min(int(os.environ.get("HERMES_CRON_SCRIPT_TIMEOUT", MIN_CRON_TIMEOUT)),
                          int(configured_timeout or 0))
            if timeout < MIN_CRON_TIMEOUT:
                print('{"status":"guard_error","action":"Set cron.script_timeout_seconds to at least 21600 for this profile"}')
                return 1
            if config.get("enabled_toolsets") is None:
                config["enabled_toolsets"] = configured_list(profile_setting(repo, hermes, "platform_toolsets.cron", optional=True))
            config["disabled_toolsets"] = configured_list(profile_setting(repo, hermes, "agent.disabled_toolsets"))
            selected_toolsets(config)  # refuse before marking any Gateway admission in flight

            def matches(previous, received):
                return same_session(profile / "state.db", previous, received)

            def turn(prompt, session):
                return guarded_turn(marker, lambda text, sid: chat_turn(repo, hermes, text, sid, config),
                                    prompt, session, matches)

            status, code, snapshot = run_cycle(repo, ledger, report, config, turn, matches=matches)
        print(json.dumps({"status": status, **{k: snapshot[k] for k in ("target", "checkpoint", "remaining")}}
                         if snapshot else {"status": status}))
        return code
    except BlockingIOError:
        print('{"status":"busy"}')
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "guard_error", "error_type": type(error).__name__}))
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", nargs=2, required=True, metavar=("PROFILE_HOME", "NAME"))
    args = parser.parse_args()
    import sys
    home, name = args.configure
    print(configure(Path(home), name, json.load(sys.stdin)))
