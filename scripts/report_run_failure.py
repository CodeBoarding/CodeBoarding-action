#!/usr/bin/env python3
"""Sends one `action_run_failed` event to CodeBoarding when a run fails or is cancelled.

It goes through Core's own telemetry client, so it is sent only once the engine is
installed, carries the same identity as Core's events in this run, and is off whenever
they are (DO_NOT_TRACK=1 or CODEBOARDING_TELEMETRY=false). Its properties are facts
about the run, never code, prompts or paths; the README lists them. It never fails the run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping

EVENT = "action_run_failed"
# A failure reason can quote a provider's error; past this marker OpenRouter quotes the input.
FLAGGED_INPUT = "flagged_input"


def _json_after(line: str, marker: str) -> object:
    """The JSON value that follows `marker` in a relay log line, or None."""
    _, found, rest = line.partition(marker)
    try:
        return json.JSONDecoder().raw_decode(rest)[0] if found else None
    except ValueError:
        return None


def relay_summary(log: str) -> dict[str, object]:
    """What the relay was refused (see oidc_relay.py): how often, with which statuses and errors."""
    lines = [line for line in log.splitlines() if line.startswith("relay: ")]
    statuses, error_types, error_codes, errors = set(), set(), set(), set()
    for line in lines:
        statuses.add(line.partition(" -> ")[2].split(" ", 1)[0])
        headers, body, error = _json_after(line, " headers="), _json_after(line, " body="), _json_after(line, " error=")
        if isinstance(headers, dict) and headers.get("x-amzn-errortype"):
            error_types.add(str(headers["x-amzn-errortype"]))
        if isinstance(body, dict) and "code" in body:
            error_codes.add(str(body["code"]))
        if isinstance(error, str):  # why the relay itself answered 502
            errors.add(error[:200])
    return {
        "relay_failures": len(lines),
        "relay_statuses": sorted(statuses),
        "relay_error_types": sorted(error_types),
        "relay_error_codes": sorted(error_codes),
        "relay_errors": sorted(errors)[:3],
    }


def _version(path: Path) -> str:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["."]
    except (OSError, ValueError, KeyError):
        return ""


def take_relay_log(runner_temp: str) -> str:
    """The relay lines clear-auth.sh kept, removed so a second CodeBoarding step in the job starts afresh."""
    path = Path(runner_temp) / "codeboarding-relay.log"
    try:
        log = path.read_text(encoding="utf-8")
    except OSError:  # a direct-provider run, or every request answered
        return ""
    path.unlink(missing_ok=True)
    return log


def properties(env: Mapping[str, str], relay_log: str) -> dict[str, object]:
    return {
        # The prefix of the CODEBOARDING_RUN_ID analyze.sh gives Core, so this joins its events.
        "run_id": f"gh-{env.get('GITHUB_RUN_ID', '')}-{env.get('GITHUB_RUN_ATTEMPT', '1')}",
        "status": "cancelled" if env.get("JOB_STATUS") == "cancelled" else "failure",
        "mode": env.get("MODE", ""),
        "llm_tier": env.get("LLM_TIER", ""),
        "failed_steps": env.get("FAILED_STEPS", "").split(),
        "failure_reason": env.get("FAILURE_REASON", "").split(FLAGGED_INPUT, 1)[0][:500],
        "action_ref": env.get("ACTION_REF", ""),
        "action_version": _version(Path(__file__).resolve().parent.parent / ".release-please-manifest.json"),
        "event_name": env.get("GITHUB_EVENT_NAME", ""),
        "runner_os": env.get("RUNNER_OS", ""),
        "runner_arch": env.get("RUNNER_ARCH", ""),
        **relay_summary(relay_log),
    }


def main() -> int:
    relay_log = take_relay_log(os.environ.get("RUNNER_TEMP", ""))
    try:
        from infra.monitoring.telemetry import telemetry
    except Exception as exc:  # the run stopped before CodeBoarding was installed
        print(f"Not reporting this failure to CodeBoarding: its engine is not installed ({exc}).")
        return 0
    telemetry.capture(EVENT, properties(os.environ, relay_log))
    telemetry.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
