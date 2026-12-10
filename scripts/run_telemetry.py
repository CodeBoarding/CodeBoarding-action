#!/usr/bin/env python3
"""Sends action_run_started or action_run_finished to the PostHog project Core reports to.

Core's events say what the engine did, so a run that was cancelled, or stopped before the
engine started, left no trace at all. These two events bracket every run that got past the
event check, whatever happens in between: the finished one comes from a step that also runs
on failure and cancellation.

Same project, host, opt-outs (DO_NOT_TRACK, CODEBOARDING_TELEMETRY=false) and distinct_id as
Core, so a run's events and the engine's join up. Sends run metadata only: no secrets, no pull
request titles, no file names. Never fails: a send that does not go through is a notice.

Usage: run_telemetry.py started|finished. started also writes started_at= (epoch ms) to the
step's outputs, which the finished event reads back as STARTED_AT for duration_ms.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

# Core's public, write-only ingestion key and host (infra/monitoring/telemetry/service.py),
# overridable the same way.
POSTHOG_KEY = os.environ.get("CODEBOARDING_POSTHOG_KEY", "phc_BQWpoXuPYQhW7mPWQcRv4yzSfuoAmh48EmXuUpeXPUB2")
POSTHOG_HOST = os.environ.get("CODEBOARDING_POSTHOG_HOST", "https://us.i.posthog.com")
ACTION_PATH = Path(os.environ.get("ACTION_PATH") or Path(__file__).resolve().parents[1])


def disabled() -> bool:
    """Core's opt-outs, read the same way."""
    if os.environ.get("DO_NOT_TRACK", "").strip().lower() in ("1", "true", "yes"):
        return True
    return os.environ.get("CODEBOARDING_TELEMETRY", "true").strip().lower() == "false"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def device_id() -> str:
    """Core's distinct_id: CODEBOARDING_TELEMETRY_USER_ID, else its device id on this runner.

    The device id is Core's generate_device_id() for Linux, the runner GitHub hosts: the
    machine id and CPU model hashed exactly as Core does. Elsewhere it is Core's own fallback.
    """
    if user_id := os.environ.get("CODEBOARDING_TELEMETRY_USER_ID", "").strip():
        return user_id
    if not sys.platform.startswith("linux"):
        return _sha256(socket.gethostname() + getpass.getuser())
    try:
        try:
            machine = Path("/var/lib/dbus/machine-id").read_text()
        except OSError:
            machine = Path("/etc/machine-id").read_text()
        system_uuid = _sha256(re.sub(r"UUID", "", machine.strip(), flags=re.IGNORECASE).strip())
    except OSError:
        system_uuid = _sha256("default-system-uuid")
    try:
        disk = _sha256(
            re.sub(r"SerialNumber|UUID", "", Path("/etc/machine-id").read_text(), flags=re.IGNORECASE).strip()
        )
    except OSError:
        disk = "fallback-disk-" + socket.gethostname()
    cpu = "unknown"
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as cpuinfo:
            cpu = next(
                (line.split(":", 1)[1].strip() for line in cpuinfo if line.lower().startswith("model name")), cpu
            )
    except OSError:
        pass
    return _sha256(re.sub(r"\s", "", f"{system_uuid}-{disk}-{cpu}").lower())


def _versions() -> tuple[str, str]:
    """This action's release and the engine release it pins."""
    try:
        action = json.loads((ACTION_PATH / ".release-please-manifest.json").read_text())["."]
    except (OSError, ValueError, KeyError):
        action = ""
    try:
        pin = re.search(r"codeboarding==([\w.]+)", (ACTION_PATH / "action.yml").read_text())
    except OSError:
        pin = None
    return action, pin.group(1) if pin else ""


def _failed_step(steps: dict) -> str:
    """The first step that failed the run. A continue-on-error step's failure did not."""
    return next((step_id for step_id, step in steps.items() if step.get("conclusion") == "failure"), "")


def properties(event: str, now_ms: int) -> dict:
    env = os.environ
    repository = env.get("GITHUB_REPOSITORY", "").lower()
    action_version, engine_version = _versions()
    props = {
        "source": "github_action",
        "internal": False,
        "$geoip_disable": True,
        "run_id": f"gh-{env.get('GITHUB_RUN_ID', '')}-{env.get('GITHUB_RUN_ATTEMPT') or '1'}",
        "org": repository.partition("/")[0],
        "repository": repository,
        "event_name": env.get("GITHUB_EVENT_NAME", ""),
        "event_action": env.get("EVENT_ACTION", ""),
        "mode": env.get("MODE", ""),
        "is_setup_pr": env.get("IS_SETUP_PR") == "true",
        "action_version": action_version,
        "engine_version": engine_version,
    }
    if pr_number := env.get("PR_NUMBER"):
        props["pr_number"] = int(pr_number)
    if event == "finished":
        steps = json.loads(env.get("STEPS") or "{}")
        failed_step = _failed_step(steps)
        status = env.get("JOB_STATUS", "")
        # job.status inside a composite action does not see this action's own failed steps.
        props["conclusion"] = (
            "cancelled" if status == "cancelled" else "failure" if status == "failure" or failed_step else "success"
        )
        if failed_step:
            props["failed_step"] = failed_step
        if env.get("PREVIEWS"):
            props["previews"] = int(env["PREVIEWS"])
        if env.get("STARTED_AT"):
            props["duration_ms"] = now_ms - int(env["STARTED_AT"])
    return props


def send(event: str, props: dict) -> None:
    body = {"api_key": POSTHOG_KEY, "event": event, "distinct_id": device_id(), "properties": props}
    request = Request(
        POSTHOG_HOST.rstrip("/") + "/i/v0/e/",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=5):  # nosec B310 - PostHog's ingestion host
        pass


def main() -> int:
    which = sys.argv[1]
    now_ms = int(time.time() * 1000)
    if which == "started":
        with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as outputs:
            outputs.write(f"started_at={now_ms}\n")
    if disabled() or not POSTHOG_KEY:
        return 0
    try:
        send(f"action_run_{which}", properties(which, now_ms))
    except Exception as error:  # noqa: BLE001 - telemetry must never fail the run
        print(f"::notice::Could not send CodeBoarding run telemetry: {error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
