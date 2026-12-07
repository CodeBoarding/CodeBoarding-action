#!/usr/bin/env python3
"""Every CodeBoarding step in the repository runs at one depth_cap, or the run fails.

The depth is part of every stored analysis's name (resolve-cache-keys.sh), so a review starts
from what sync saved only when both ran at the same depth. Two jobs at different depths still
go green, while every review silently analyses its base from scratch. This reads the workflows
of the commit being analysed and refuses to run unless every step that uses this action writes
the same depth_cap, as a plain number, and it is the depth this run was given. An expression is
refused, because it can resolve differently in each job.

It runs after the engine install and reads YAML with the PyYAML the engine depends on.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import yaml

OWN_REPOSITORY = "codeboarding/codeboarding-action"
README = "https://github.com/CodeBoarding/CodeBoarding-action#inputs"
USES = re.compile(r"^[\w.-]+/codeboarding-action(@|$)", re.I)


def _uses_this_action(uses: object, repository: str) -> bool:
    uses = str(uses or "").strip()
    return bool(USES.match(uses)) or (uses.rstrip("/") in (".", "./") and repository.lower() == OWN_REPOSITORY)


def steps(root: Path, repository: str):
    """Where each CodeBoarding step is, and its `with:` inputs."""
    workflows = root / ".github" / "workflows"
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        try:
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue  # GitHub cannot run it either
        jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
        for job_id, job in (jobs if isinstance(jobs, dict) else {}).items():
            listed = job.get("steps") if isinstance(job, dict) else None
            for step in listed if isinstance(listed, list) else []:
                if isinstance(step, dict) and _uses_this_action(step.get("uses"), repository):
                    inputs = step.get("with")
                    yield f"`{path.relative_to(root).as_posix()}` job `{job_id}`", (
                        inputs if isinstance(inputs, dict) else {}
                    )


def check(root: Path, repository: str, default: str, running: str) -> tuple[list[str], str | None]:
    """The depth of each CodeBoarding step, as lines for the log, and the reason to refuse, if any."""
    found = []
    for where, inputs in steps(root, repository):
        written = inputs.get("depth_cap")
        if written is None or str(written).strip() == "":
            found.append((where, int(default), f"no depth_cap, so the default {default}"))
            continue
        text = str(written).strip()
        if isinstance(written, bool) or not text.isdigit() or int(text) < 1:
            suggested = str(int(running)) if running.isdigit() else default
            return [], (
                f"{where} sets depth_cap to `{text}`. CodeBoarding needs depth_cap as a plain number, the "
                "same on every CodeBoarding step, because an expression can resolve differently in each job "
                "and a review reuses what sync saved only at the same depth. To fix it, write a number such "
                f"as `depth_cap: {suggested}` on every CodeBoarding step under `.github/workflows/`, then "
                f"run this again. More: {README}"
            )
        found.append((where, int(text), f"depth_cap {int(text)}"))
    log = [f"{where}: {said}" for where, _, said in found]
    if {str(depth) for _, depth, _ in found} <= {str(int(running)) if running.isdigit() else running}:
        return log, None
    listed = "; ".join(f"{where} has {said}" for where, _, said in found)
    highest = max([depth for _, depth, _ in found] + ([int(running)] if running.isdigit() else []))
    return log, (
        "CodeBoarding steps in this repository run at different depths, so a review never starts from "
        f"the analysis sync saved and every run fails until they match. This run has depth_cap {running}; "
        f"{listed}. To fix it, set `depth_cap: {highest}` in the `with:` block of every CodeBoarding step "
        f"under `.github/workflows/` (or remove depth_cap from all of them for the default {default}), "
        f"then run this again. More: {README}"
    )


def main() -> int:
    action = yaml.safe_load((Path(os.environ["ACTION_PATH"]) / "action.yml").read_text(encoding="utf-8"))
    default = str(action["inputs"]["depth_cap"]["default"])
    log, reason = check(
        Path(os.environ["CHECKOUT_DIR"]),
        os.environ.get("REPOSITORY", ""),
        default,
        os.environ.get("DEPTH_CAP") or default,
    )
    for line in log:
        print(line.replace("`", ""))
    if reason is None:
        return 0
    print(f"::error title=CodeBoarding depth_cap::{reason.replace('`', '')}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"failure_reason={reason}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
