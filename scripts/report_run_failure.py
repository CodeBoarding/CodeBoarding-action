#!/usr/bin/env python3
"""Report a failed or cancelled run, or a nonfatal findings failure on an otherwise successful run.

It goes through Core's own telemetry client, so Core's opt-outs (DO_NOT_TRACK=1,
CODEBOARDING_TELEMETRY=false), origin properties (the run's id and attempt among them) and
distinct id apply. Its properties are facts about the run, never a message, a path or a name. Before Core is installed there is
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
    properties = {
        "mode": env.get("MODE", ""),
        "llm_tier": env.get("LLM_TIER", ""),
        "action_ref": env.get("ACTION_REF", ""),
    }
    reason = env.get("FINDINGS_FAILURE")
    if reason in ("missing_permission", "timed_out", "review_read_failed", "failed"):
        properties["findings_failure"] = reason
    if env.get("FINDINGS_ONLY") == "true":
        telemetry.capture("action_findings_failed", properties)
    else:
        if env.get("FINDINGS_PUBLICATION_FAILED") == "true":
            properties["findings_publication_failed"] = True
        telemetry.capture(
            "action_run_failed",
            {
                **properties,
                "status": "cancelled" if env.get("JOB_STATUS") == "cancelled" else "failure",
                "failed_steps": env.get("FAILED_STEPS", "").split(),
            },
        )
    telemetry.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
