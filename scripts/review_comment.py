#!/usr/bin/env python3
"""The review comment: one sticky comment per pull request, rewritten on every push.

Two commands, run at two points of a review:

- ``history``, before anything writes the comment: reads the comment this pull request already has and
  keeps its history block (see below) in ``$RUNNER_TEMP``, and as the step output ``block``, so the
  progress and failure messages that replace the comment while the run works can carry it forward.
- ``build``, once the Flow review is in: writes the comment's Markdown and outputs its path.

The comment says, in this order: what the review found (risks, then warnings to confirm), the flows
the pull request changes, the component diagram, what changed since the last push, and the findings
resolved on earlier pushes. Everything above the footer describes the pull request as it is now.

History. GitHub keeps no record of a comment's earlier bodies that a workflow can read, so the comment
carries its own, in one hidden line: the push count, the head it was written for, each finding seen
(kind, title, the push and commit it first appeared in, the push and commit that resolved it) and each
flow (id, title, first push). The next run
reads it to tag what is new, list what was resolved and say what changed since the last push. A run
of the same head again (a re-run) keeps the push number and its tags. Only a complete Flow review
(status ``ok``) resolves a finding: what an incomplete one does not report stays open, shown as not
rechecked, because a review that stopped early says nothing about what it did not reach.

The comment keeps two contracts with the web platform (src/lib/pr-signals.ts): the line
``### <logo> CodeBoarding review`` and ``**Status:** N changed components``, and the diagram's ``linkStyle``
stroke colours. The last line is the machine-readable summary, one line of ``key=value`` pairs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diff_to_mermaid import render_mermaid  # noqa: E402

PLATFORM = "https://app.codeboarding.org"
# Every heading the Action writes leads with the logo; the web platform's patterns allow it.
LOGO = f'<img src="{PLATFORM}/icon.svg" width="20" height="20" align="top" alt="">'
UTM = {"utm_source": "github", "utm_medium": "pr_comment", "utm_campaign": "gh_action"}
HISTORY = re.compile(r"^<!-- codeboarding-history: (\{.*\}) -->$", re.M)
HISTORY_FILE = "codeboarding-review-history.json"
MAX_RESOLVED = 30
SHOWN_FLOWS = 3


# --------------------------------------------------------------------------- #
# history
# --------------------------------------------------------------------------- #
def history_line(history: dict) -> str:
    """The hidden line. ``--`` would end the HTML comment early, so it is escaped inside JSON strings,
    the only place it can occur."""
    text = json.dumps(history, ensure_ascii=False, separators=(",", ":")).replace("--", "-\\u002d")
    return f"<!-- codeboarding-history: {text} -->"


def read_history(body: str) -> dict:
    match = HISTORY.search(body or "")
    try:
        history = json.loads(match.group(1)) if match else {}
    except ValueError:
        return {}
    return history if isinstance(history, dict) and isinstance(history.get("push"), int) else {}


def _sticky_body(env: dict) -> str:
    """The body of this pull request's sticky comment, found by the marker the posting action writes."""
    marker = f"<!-- Sticky Pull Request Comment{env['COMMENT_HEADER']} -->"
    api = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api}/repos/{env['GITHUB_REPOSITORY']}/issues/{env['PR_NUMBER']}/comments?per_page=100"
    found = ""
    while url:
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {env['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            for comment in json.load(response):
                if marker in (comment.get("body") or ""):
                    found = comment["body"]
            links = response.headers.get("Link") or ""
        url = next((part.split(";")[0].strip("<> ") for part in links.split(",") if 'rel="next"' in part), "")
    return found


def history_command(env: dict) -> int:
    """Never fails the run: without history the comment counts from push 1 again."""
    history = {}
    try:
        if env.get("PR_NUMBER") and env.get("COMMENT_HEADER") and env.get("GITHUB_TOKEN"):
            history = read_history(_sticky_body(env))
    except Exception as error:  # noqa: BLE001
        print(f"::notice::Could not read the review comment's history ({type(error).__name__})")
    (Path(env["RUNNER_TEMP"]) / HISTORY_FILE).write_text(json.dumps(history))
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print(f"block={history_line(history) if history else ''}", file=output)
    return 0


def advance(history: dict, head: str, review: dict | None, journeys: list) -> dict:
    """This push's history from the last one, the Flow review (None when there is none) and the guide's
    journeys."""
    same = bool(history) and history.get("head") == head
    push = history.get("push", 0) if same else history.get("push", 0) + 1
    seen = {f["id"]: dict(f) for f in history.get("findings", []) if isinstance(f, dict) and f.get("id")}
    current = (review or {}).get("findings") or []
    complete = (review or {}).get("status") == "ok"
    for finding in current:
        old = seen.get(finding["id"])
        reopened = old is not None and old.get("resolved") and old["resolved"] != push
        fresh = old is None or reopened
        seen[finding["id"]] = {
            "id": finding["id"],
            "kind": finding.get("kind"),
            "title": finding.get("title"),
            "first": push if fresh else old["first"],
            "first_head": head if fresh else old.get("first_head", ""),
        }
    current_ids = {f["id"] for f in current}
    for fid, finding in seen.items():
        if fid not in current_ids and not finding.get("resolved") and complete:
            finding["resolved"], finding["resolved_head"] = push, head
    open_ = [f for f in seen.values() if not f.get("resolved")]
    resolved = sorted((f for f in seen.values() if f.get("resolved")), key=lambda f: -f["resolved"])[:MAX_RESOLVED]

    # Flows by id: the guide sent back as `previous` keeps a flow's id when it rewords its title, and
    # retires the id when the pull request stops touching the flow.
    before = {f["id"]: f for f in history.get("flows", []) if isinstance(f, dict) and f.get("id")}
    flows = [
        {"id": j["id"], "title": j.get("title"), "first": before.get(j["id"], {}).get("first", push)}
        for j in journeys
        if j.get("id")
    ]
    now = {f["id"] for f in flows}
    gone = [f.get("title") for fid, f in before.items() if fid not in now and f.get("title")]
    if same:
        gone = list(dict.fromkeys(history.get("gone", []) + gone))
    return {
        "push": push,
        "head": head,
        "prev_head": history.get("prev_head", "") if same else history.get("head", ""),
        "findings": open_ + resolved,
        "flows": flows,
        "gone": gone,
    }


# --------------------------------------------------------------------------- #
# links
# --------------------------------------------------------------------------- #
def platform_link(env: dict, content: str = "", **focus: str) -> str:
    query = {k: v for k, v in focus.items() if v} | UTM | ({"utm_content": content} if content else {})
    return f"{PLATFORM}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}?{urlencode(query)}"


def line_link(env: dict, anchor: dict) -> str:
    """The anchor's line in the pull request's Files tab: one diff per file, addressed by its path's
    SHA-256, R for the head side and L for the base."""
    digest = hashlib.sha256(anchor["file"].encode()).hexdigest()
    side = "L" if anchor.get("side") == "base" else "R"
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return (
        f"{server}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}/files#diff-{digest}{side}{anchor.get('line', '')}"
    )


def lead_anchor(finding: dict) -> dict | None:
    anchors = [a for a in finding.get("anchors") or [] if isinstance(a, dict) and a.get("file")]
    origins = [a for a in anchors if a.get("role") == "origin"]
    return (origins or anchors or [None])[0]


def risky_components(review: dict | None) -> frozenset:
    """The components a risk starts in; a risk with no origin component marks the ones it affects."""
    marked = set()
    for finding in (review or {}).get("findings") or []:
        if finding.get("kind") != "risk":
            continue
        anchors = [a for a in finding.get("anchors") or [] if isinstance(a, dict) and a.get("component")]
        origins = [a for a in anchors if a.get("role") == "origin"]
        marked.update(a["component"] for a in origins or anchors)
    return frozenset(marked)


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #
def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def one_line(text: str) -> str:
    return " ".join((text or "").split()).replace("|", "\\|")


def first_sentence(text: str, cap: int = 160) -> str:
    text = one_line(text)
    end = re.search(r"(?<=[.!?])\s", text)
    text = text[: end.start()] if end else text
    return text if len(text) <= cap else text[: cap - 1].rstrip() + "…"


def finding_link(env: dict, finding: dict, content: str) -> str:
    """The finding on the platform: its id, and the component, file and line it starts at."""
    anchor = lead_anchor(finding) or {}
    return platform_link(
        env,
        content,
        finding=finding["id"],
        c=anchor.get("component") or "",
        f=anchor.get("file") or "",
        l=str(anchor.get("line") or "") if anchor.get("file") else "",
    )


def line_ref(env: dict, finding: dict) -> str:
    anchor = lead_anchor(finding)
    if not anchor:
        return ""
    name = f"{Path(anchor['file']).name}:{anchor['line']}" if anchor.get("line") else Path(anchor["file"]).name
    return f" · [`{name}`]({line_link(env, anchor)})"


def commit_ref(env: dict, sha: str) -> str:
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    url = f"{server}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}/commits/{sha}"
    return f"[`{sha[:7]}`]({url})" if sha else "an earlier push"


def new_tag(entry: dict | None, push: int) -> str:
    return "🆕 " if entry and push > 1 and entry.get("first") == push else ""


def risk_section(env: dict, risks: list, seen: dict, push: int) -> list:
    lines = []
    for finding in risks:
        lines += [
            "> [!CAUTION]",
            f"> {new_tag(seen.get(finding['id']), push)}[**{one_line(finding.get('title'))}**]"
            f"({finding_link(env, finding, 'risk')})",
            f"> {one_line(finding.get('description'))}",
            ">",
            f"> **Ask:** {one_line(finding.get('check'))}{line_ref(env, finding)}",
            "",
        ]
    return lines


def warning_section(env: dict, warnings: list, seen: dict, push: int) -> list:
    if not warnings:
        return []
    lines = ["**Confirm before merge**", ""]
    for finding in warnings:
        lines.append(
            f"- {new_tag(seen.get(finding['id']), push)}[**{one_line(finding.get('title'))}**]"
            f"({finding_link(env, finding, 'warning')})  \n"
            f"  {one_line(finding.get('check'))}{line_ref(env, finding)}"
        )
    return lines + [""]


def stale_section(env: dict, stale: list) -> list:
    if not stale:
        return []
    lines = ["**Not rechecked on this push**", ""]
    lines += [
        f"- {f.get('kind') or 'finding'} · {one_line(f.get('title'))} · first seen in {commit_ref(env, f.get('first_head', ''))}"
        for f in stale
    ]
    return lines + [""]


def flow_path(journey: dict, names: dict) -> str:
    """The components a flow passes through, in order, each run of steps in one component once."""
    path: list = []
    for step in journey.get("steps") or []:
        name = names.get(step.get("component") or "")
        if name and (not path or path[-1] != name):
            path.append(name)
    if len(path) > 4:
        path = path[:3] + ["…", path[-1]]
    return " → ".join(path)


def touching(findings: list, jid: str) -> list:
    return [
        f
        for f in findings
        if any(s.get("journey") == jid for a in f.get("anchors") or [] for s in a.get("steps") or [])
    ]


def flow_line(env: dict, journey: dict, findings: list, firsts: dict, push: int, names: dict, full: bool) -> str:
    jid = journey.get("id") or ""
    hits = touching(findings, jid)
    risks = [f for f in hits if f.get("kind") == "risk"]
    warnings = [f for f in hits if f.get("kind") != "risk"]
    marks = []
    # Each count opens the platform on the first finding it counts.
    if risks:
        marks.append(f"[⚠ {plural(len(risks), 'risk')}]({finding_link(env, risks[0], 'flow_risk')})")
    if warnings:
        marks.append(f"[{plural(len(warnings), 'warning')}]({finding_link(env, warnings[0], 'flow_warning')})")
    steps = len(journey.get("steps") or [])
    parts = [flow_path(journey, names), plural(steps, "step") if steps else ""] if full else []
    detail = " · ".join(x for x in parts + marks if x)
    first_component = next((s.get("component") for s in journey.get("steps") or [] if s.get("component")), "")
    link = platform_link(env, "flow", flow=jid, c=first_component or "")
    kind = journey.get("kind")
    label = f" <sub>{kind}</sub>" if kind and kind != "flow" else ""
    line = f"- {new_tag(firsts.get(jid), push)}[**{one_line(journey.get('title'))}**]({link}){label}"
    line += f" · {detail}" if detail else ""
    if full and journey.get("description"):
        line += f"  \n  {first_sentence(journey.get('description'))}"
    return line


def flow_section(env: dict, journeys: list, findings: list, history: dict, names: dict) -> list:
    """The flows with the most to look at first: risks, then warnings, then flows before tests,
    configuration and the like. The first few in full; the rest folded, one line each."""
    if not journeys:
        return []
    push = history["push"]
    firsts = {f["id"]: f for f in history["flows"]}

    def weight(item):
        index, journey = item
        hits = touching(findings, journey.get("id") or "")
        risks = sum(1 for f in hits if f.get("kind") == "risk")
        return (-risks, -(len(hits) - risks), journey.get("kind") != "flow", index)

    ranked = [j for _, j in sorted(enumerate(journeys), key=weight)]
    lines = ["**Flows this PR changes**", ""]
    lines += [flow_line(env, j, findings, firsts, push, names, True) for j in ranked[:SHOWN_FLOWS]]
    rest = ranked[SHOWN_FLOWS:]
    if rest:
        lines += ["", f"<details><summary>{plural(len(rest), 'more flow')}</summary>", ""]
        lines += [flow_line(env, j, findings, firsts, push, names, False) for j in rest]
        lines += ["", "</details>"]
    return lines + [""]


def since_line(env: dict, history: dict) -> str:
    push = history["push"]
    findings = history["findings"]
    parts = []
    for kind in ("risk", "warning"):
        new = sum(1 for f in findings if f.get("kind") == kind and f.get("first") == push and not f.get("resolved"))
        if new:
            parts.append(f"{plural(new, 'new ' + kind)}")
    fixed = sum(1 for f in findings if f.get("resolved") == push)
    if fixed:
        parts.append(f"{fixed} resolved")
    new_flows = sum(1 for f in history["flows"] if f["first"] == push)
    if new_flows:
        parts.append(plural(new_flows, "new flow"))
    if history["gone"]:
        # A flow the last review listed that this pull request no longer changes.
        parts.append(plural(len(history["gone"]), "flow") + " no longer changed")
    head, prev = history["head"], history["prev_head"]
    if prev and head and prev != head:
        parts.append(f"[see only these changes]({platform_link(env, 'since', range=f'{prev}..{head}')})")
    return f"Since {commit_ref(env, prev)}: " + (" · ".join(parts) if parts else "nothing new found")


def resolved_section(env: dict, history: dict) -> list:
    resolved = [f for f in history["findings"] if f.get("resolved")]
    if not resolved:
        return []
    lines = [f"<details><summary>✓ Resolved ({len(resolved)})</summary>", ""]
    lines += [
        f"- ~~{one_line(f.get('title'))}~~ · {f.get('kind')} · fixed in {commit_ref(env, f.get('resolved_head', ''))}"
        for f in resolved
    ]
    return lines + ["", "</details>", ""]


def component_names(components: list, names: dict | None = None) -> dict:
    names = {} if names is None else names
    for component in components or []:
        if component.get("component_id"):
            names[component["component_id"]] = component.get("name", "")
        component_names(component.get("components") or [], names)
    return names


def _load(path: str):
    try:
        return json.loads(Path(path).read_text()) if path else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# build
# --------------------------------------------------------------------------- #
def build(env: dict) -> str:
    artifact = Path(env.get("ARTIFACT_DIR") or "/nonexistent")
    review = _load(str(artifact / "warnings.json"))
    if not isinstance(review, dict) or review.get("status") not in ("ok", "partial", "unchecked"):
        review = None
    guide = _load(str(artifact / "review_guide.json")) or {}
    journeys = [j for j in guide.get("journeys") or [] if isinstance(j, dict)]
    diff = _load(env.get("DIFF", "")) or {}
    head = env.get("HEAD_SHA", "")
    history = advance(_load(env.get("HISTORY", "")) or {}, head, review, journeys)
    push = history["push"]
    seen = {f["id"]: f for f in history["findings"]}

    findings = [f for f in (review or {}).get("findings") or [] if isinstance(f, dict) and f.get("id")]
    risks = [f for f in findings if f.get("kind") == "risk"]
    warnings = [f for f in findings if f.get("kind") != "risk"]
    current = {f["id"] for f in findings}
    stale = [f for f in history["findings"] if not f.get("resolved") and f["id"] not in current]

    n_changed = int(env.get("N_CHANGED") or 0)
    analysed = env.get("ANALYSED_FILES_CHANGED") or "unknown"
    status = f"{n_changed} changed {'component' if n_changed == 1 else 'components'}"
    if analysed == "0":
        status += " (no analysed file changed)"
    verdict = [f"**Status:** {status}"]
    if risks:
        verdict.append(f"**{plural(len(risks), 'risk')} to resolve**")
    if warnings:
        verdict.append(plural(len(warnings), "warning") + " to confirm")
    if review is None:
        verdict.append("not checked for risks")
    elif review["status"] == "partial":
        verdict.append("partly reviewed")
    elif review["status"] == "unchecked":
        verdict.append("not checked for risks")
    elif not findings:
        verdict.append("no risks found")
    if journeys:
        verdict.append(plural(len(journeys), "flow"))
    short = head[:7]
    tag = f"<sub>`{short}` · push {push}</sub>" if short else f"<sub>push {push}</sub>"

    lines = [
        f"### {LOGO} CodeBoarding review",
        "",
        " · ".join(verdict) + f" &nbsp; {tag}",
        "",
    ]
    if analysed == "0" and n_changed:
        lines += [
            "No file CodeBoarding analyses changed in this pull request, so the components marked below differ"
            " only because the analysis grouped the same code differently.",
            "",
        ]
    if review and review["status"] == "partial":
        issues = ", ".join(one_line(str(i)) for i in review.get("issues") or []) or "it stopped early"
        lines += [f"<sub>The review did not finish ({issues}). Nothing is marked resolved until one does.</sub>", ""]
    lines += risk_section(env, risks, seen, push)
    lines += warning_section(env, warnings, seen, push)
    lines += stale_section(env, stale)
    names = component_names(diff.get("components") or [])
    lines += flow_section(env, journeys, findings, history, names)

    base_ref = env.get("BASE_REF") or "the base branch"
    behind = int(env.get("BEHIND_BY") or 0) if (env.get("BEHIND_BY") or "0").isdigit() else 0
    if env.get("MERGE_BASE_RESOLVED", "true") != "true":
        lines += [
            "> [!WARNING]",
            f"> The merge base could not be resolved, so this compares against the tip of `{base_ref}`."
            f" Changes made on `{base_ref}` since this branch forked may appear here as this pull request's changes.",
            "",
        ]
    diagram, _ = (
        render_mermaid(diff, direction="LR", render_depth=1, risky=risky_components(review)) if diff else (None, {})
    )
    if diagram:
        caption = "Changed components, whole PR against the merge base"
        if behind > 0:
            caption += f" ({plural(behind, 'commit')} behind `{base_ref}`)"
        if risks:
            caption += " · ⚠ marks where a risk starts"
        lines += [f"<sub>{caption}</sub>", "", diagram, ""]

    run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env['GITHUB_REPOSITORY']}/actions/runs/{env.get('GITHUB_RUN_ID', '')}"
    footer = []
    if push > 1:
        footer.append(since_line(env, history))
    footer.append(f"[Open the full review]({platform_link(env, 'footer')})")
    if env.get("ARTIFACT_URL"):
        footer.append(f"[artifacts]({env['ARTIFACT_URL']})")
    footer.append(f"run [{env.get('GITHUB_RUN_ID', '')}]({run_url})")
    footer.append("React 👍 or 👎 to tell us if this helped")
    lines += [f"<sub>{' · '.join(footer)}</sub>", ""]
    lines += resolved_section(env, history)

    flow_status = review["status"] if review else "missing"
    lines.append(history_line(history))
    lines.append(
        f"<!-- codeboarding: platform_url={PLATFORM}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}"
        f" changed={n_changed} analysed_files_changed={analysed} head={head} flow_review={flow_status}"
        f" risks={len(risks)} warnings={len(warnings)} flows={len(journeys)} push={push} -->"
    )
    return "\n".join(lines) + "\n"


def build_command(env: dict) -> int:
    body = Path(env["RUNNER_TEMP"]) / "review-comment.md"
    body.write_text(build(env), encoding="utf-8")
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print(f"path={body}", file=output)
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in ("history", "build"):
        sys.exit("usage: review_comment.py history|build")
    sys.exit(history_command(dict(os.environ)) if command == "history" else build_command(dict(os.environ)))
