#!/usr/bin/env python3
"""Every CodeBoarding step in the repository runs at one depth_cap, or the run fails.

Core replays a stored analysis to the depth a run asks for, so a review continues from what sync
saved at any depth, but not for free: two jobs at different depths still go green, while every
review re-analyses its base to its own depth and every sync back to the other. This reads the workflows
GitHub started this run from (github.sha) and refuses to run unless every step that uses this
action writes the same depth_cap, as a positive whole number, and it is the depth this run was given. An
expression is refused, because it can resolve differently in each job.

It runs after the engine install and reads YAML with the PyYAML the engine depends on.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from pathlib import Path

import yaml

OWN_REPOSITORY = "codeboarding/codeboarding-action"
README = "https://github.com/CodeBoarding/CodeBoarding-action#inputs"
USES = re.compile(r"^codeboarding/codeboarding-action(@|$)", re.I)
KEEP = {"tag:yaml.org,2002:null", "tag:yaml.org,2002:merge"}
WHOLE = re.compile(r"[1-9][0-9]*")  # what analysis-state.sh accepts


class TextLoader(yaml.SafeLoader):
    """Reads every scalar as the text GitHub passes to the action: `010` is 10 and `on` stays `on`."""


TextLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag in KEEP]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _plain(text: object, limit: int = 120) -> str:
    """One line of at most `limit` characters, so nothing from a workflow can start a log command."""
    line = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text)).strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _uses_this_action(uses: object, repository: str) -> bool:
    uses = str(uses or "").strip()
    return bool(USES.match(uses)) or (uses.rstrip("/") in (".", "./") and repository.lower() == OWN_REPOSITORY)


def _disabled(block: dict) -> bool:
    """A job or step that GitHub never runs."""
    return re.sub(r"\s+", "", str(block.get("if", ""))) in ("false", "${{false}}")


def steps(root: Path, repository: str):
    """Where each CodeBoarding step is, and its `with:` inputs."""
    workflows = root / ".github" / "workflows"
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        try:
            workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=TextLoader)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue  # GitHub cannot run it either
        jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
        for job_id, job in (jobs if isinstance(jobs, dict) else {}).items():
            if not isinstance(job, dict) or _disabled(job):
                continue
            listed = job.get("steps")
            for step in listed if isinstance(listed, list) else []:
                if isinstance(step, dict) and not _disabled(step) and _uses_this_action(step.get("uses"), repository):
                    inputs = step.get("with")
                    where = f"`{_plain(path.relative_to(root).as_posix())}` job `{_plain(job_id)}`"
                    yield where, (inputs if isinstance(inputs, dict) else {})


def check(root: Path, repository: str, default: str, running: str) -> tuple[list[str], str | None]:
    """The depth of each CodeBoarding step, as lines for the log, and the reason to refuse, if any."""
    found = []
    for where, inputs in steps(root, repository):
        written = inputs.get("depth_cap")
        text = "" if written is None else _plain(written)
        if text == "":
            found.append((where, int(default), f"no depth_cap, so the default {default}"))
            continue
        if not isinstance(written, str) or not WHOLE.fullmatch(text):
            suggested = running if WHOLE.fullmatch(running) else default
            return [], (
                f"{where} sets depth_cap to `{text}`. CodeBoarding needs depth_cap as a positive whole number, the "
                "same on every CodeBoarding step, because an expression can resolve differently in each job "
                "and a review reuses what sync saved only at the same depth. To fix it, write a number such "
                f"as `depth_cap: {suggested}` on every CodeBoarding step under `.github/workflows/`, then "
                f"run this again. More: {README}"
            )
        found.append((where, int(text), f"depth_cap {int(text)}"))
    log = [f"{where}: {said}" for where, _, said in found]
    if {str(depth) for _, depth, _ in found} <= {running}:
        return log, None
    listed = "; ".join(f"{where} has {said}" for where, _, said in found)
    highest = max([depth for _, depth, _ in found] + ([int(running)] if WHOLE.fullmatch(running) else []))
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
        _plain(os.environ.get("DEPTH_CAP") or default),
    )
    for line in log:
        print(line.replace("`", ""))
    if reason is None:
        return 0
    annotation = reason.replace("`", "").replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title=CodeBoarding depth_cap::{annotation}")
    delimiter = f"EOF_{uuid.uuid4().hex}"
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"failure_reason<<{delimiter}\n{reason}\n{delimiter}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
