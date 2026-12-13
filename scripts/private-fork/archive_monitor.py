"""Kuma producer, user timer every two minutes. Never calls Home Assistant."""

import json
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import archive_warehouse as w

HOME = Path.home() / "powersync-archive"
ROOT = Path("/media/backup/power_sync_archive")


def status():
    if not ROOT.parent.is_mount():
        raise ValueError("NAS mount missing")
    for name in ["powersync-archive.timer", "powersync-archive.service"]:
        state = subprocess.run(
            ["systemctl", "--user", "is-active", name],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        ).stdout.strip()
        if state == "failed" or (name.endswith("timer") and state != "active"):
            raise ValueError(name + " " + state)
    return w.health(
        ROOT, Path("/media/ha/main/custom_components/power_sync/research_archive.py")
    )


def main():
    try:
        message = status()
        state = "up"
    except Exception as exc:  # noqa: BLE001 - Report failure without including a push URL or raw exception.
        message = str(exc)[:120] if type(exc) is ValueError else type(exc).__name__
        state = "down"
        # At most one repair per half-hour. Only the server archive unit may be retried.
        last = HOME / "repair.at"
        if (
            "conversion" in message
            or "archive.service" in message
            or "archive.timer" in message
            or message == "FileNotFoundError"
        ) and (not last.exists() or time.time() - last.stat().st_mtime > 1800):
            last.touch()
            subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "start",
                    "--no-block",
                    "powersync-archive.timer",
                    "powersync-archive.service",
                ],
                timeout=8,
                check=False,
            )
    token = (HOME / "push").read_text().strip()
    query = urllib.parse.urlencode({"status": state, "msg": message})
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:3002/api/push/" + token + "?" + query, timeout=10
        ) as r:
            if not json.load(r).get("ok"):
                raise ValueError()
    except Exception:  # noqa: BLE001 - Report failure without including a push URL or raw exception.
        raise SystemExit("Kuma push failed") from None
    print(state, message)


if __name__ == "__main__":
    main()
