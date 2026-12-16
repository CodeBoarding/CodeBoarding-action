#!/usr/bin/env python3
"""Sends one `action_run_failed` event when a run fails or is cancelled.

It goes through Core's own telemetry client, so Core's opt-outs (DO_NOT_TRACK=1,
CODEBOARDING_TELEMETRY=false), origin properties and distinct id apply. Its properties are
facts about the run, never a message, a path or a name. Before Core is installed there is
no client, and it sends nothing. It never fails the run.
"""

from __future__ import annotations

import os


def main() -> int:
    try:
        from infra.monitoring.telemetry.service import telemetry
    except Exception:  # the run stopped before Core was installed, or it cannot start
        return 0
    env = os.environ
    telemetry.capture(
        "action_run_failed",
        {
            "status": "cancelled" if env.get("JOB_STATUS") == "cancelled" else "failure",
            "mode": env.get("MODE", ""),
            "failed_steps": env.get("FAILED_STEPS", "").split(),
            "llm_tier": env.get("LLM_TIER", ""),
            "action_ref": env.get("ACTION_REF", ""),
            "github_run_id": env.get("GITHUB_RUN_ID", ""),
            "github_run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        },
    )
    telemetry.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
