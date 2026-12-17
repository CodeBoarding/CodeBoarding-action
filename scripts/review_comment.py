#!/usr/bin/env python3
"""The review comment: one sticky comment per pull request, rewritten on every push.

Two commands, run at two points of a review:

- ``history``, before anything writes the comment: reads the comment this pull request already has and
  keeps its history block (see below) in ``$RUNNER_TEMP``, and as the step output ``block``, so the
  progress and failure messages that replace the comment while the run works can carry it forward.
  It also says when those messages must leave the comment alone (``keep``): on a re-run of a commit
  the pull request has moved past (``stale``: no comment at all) and when the comment could not be
  read (``unreadable``: ``build`` reads it again).
- ``build``, once the Flow review is in: writes the comment's Markdown, fitted under GitHub's length
  limit, and outputs its path. Everything the Flow review and the guide wrote is escaped: it is a
  model's text, and HTML or a mention in it would break the comment or notify a stranger.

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

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diff_to_mermaid import render_mermaid  # noqa: E402

PLATFORM = "https://app.codeboarding.org"
# Every heading the Action writes leads with the logo; the web platform's patterns allow it.
LOGO = f'<img src="{PLATFORM}/icon.svg" width="20" height="20" align="top" alt="">'
UTM = {"utm_source": "github", "utm_medium": "pr_comment", "utm_campaign": "gh_action"}
# `\r?`: a body edited on github.com comes back with CRLF line ends.
HISTORY = re.compile(r"^<!-- codeboarding-history: (\{.*\}) -->\r?$", re.M)
HISTORY_FILE = "codeboarding-review-history.json"
MAX_RESOLVED = 30
# Seconds to wait before each retry of a GitHub API read; None is the last try.
RETRY_WAITS = (2, 5, None)
SHOWN_FLOWS = 3
# GitHub refuses a comment body over 65,536 characters, and the posting step would then fail the
# run. The comment is fitted under this, leaving room for the marker the posting action adds.
MAX_BODY = 60_000
# What gives way, in order, when the comment is too long: the folded flows, then most findings
# (each still counted, the rest one link away), then the diagram, then all but a few findings.
FITS = (
    {"flows_folded": True, "findings": None, "diagram": True},
    {"flows_folded": False, "findings": 10, "diagram": True},
    {"flows_folded": False, "findings": 10, "diagram": False},
    {"flows_folded": False, "findings": 3, "diagram": False},
)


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


def _get(env: dict, url: str):
    """One GitHub API read, retried on what passes (a 5xx, a rate limit, a dropped connection)."""
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {env['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
    )
    for wait in RETRY_WAITS:
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response), response.headers.get("Link") or ""
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code not in (403, 429):
                raise
            if wait is None:
                raise
        except (urllib.error.URLError, TimeoutError):
            if wait is None:
                raise
        time.sleep(wait)


def _api(env: dict) -> str:
    return f"{env.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')}/repos/{env['GITHUB_REPOSITORY']}"


def _sticky_body(env: dict) -> str:
    """The body of this pull request's sticky comment, found as the posting action finds it: the first
    comment with its marker, the bot's before anyone else's (a person may quote the marker)."""
    marker = f"<!-- Sticky Pull Request Comment{env['COMMENT_HEADER']} -->"
    url = f"{_api(env)}/issues/{env['PR_NUMBER']}/comments?per_page=100"
    found = []
    while url:
        page, links = _get(env, url)
        found += [c for c in page if isinstance(c, dict) and marker in (c.get("body") or "")]
        url = next((part.split(";")[0].strip("<> ") for part in links.split(",") if 'rel="next"' in part), "")
    by_bot = [c for c in found if (c.get("user") or {}).get("type") == "Bot"]
    return ((by_bot or found or [{}])[0]).get("body") or ""


def read_comment_history(env: dict) -> dict | None:
    """The history the comment carries ({} when it has none), or None when it cannot be read."""
    if not (env.get("PR_NUMBER") and env.get("COMMENT_HEADER") and env.get("GITHUB_TOKEN")):
        return {}
    try:
        return read_history(_sticky_body(env))
    except Exception as error:  # noqa: BLE001
        print(f"::warning::Could not read the review comment's history ({type(error).__name__}: {error})")
        return None


def is_stale(env: dict) -> bool:
    """Whether this run reviews a commit the pull request has moved past: a re-run of an old run. Its
    comment would describe old code and set the history back, so it writes none. Unknown is not stale."""
    if not (env.get("PR_NUMBER") and env.get("HEAD_SHA") and env.get("GITHUB_TOKEN")):
        return False
    try:
        pull, _ = _get(env, f"{_api(env)}/pulls/{env['PR_NUMBER']}")
    except Exception:  # noqa: BLE001
        return False
    current = ((pull or {}).get("head") or {}).get("sha") or ""
    return bool(current) and current != env["HEAD_SHA"]


def history_command(env: dict) -> int:
    """Never fails the run. Outputs the history line to carry (``block``) and, as ``keep``, whether the
    messages that replace the comment while the run works must leave it alone: when the run is stale
    (``stale``, which also skips the final comment) or the history could not be read (``unreadable``;
    the final comment then reads it again rather than start counting from push 1)."""
    stale = is_stale(env)
    history = {} if stale else read_comment_history(env)
    unreadable = history is None
    history = history or {}
    if stale:
        print(f"::notice::Not updating the review comment: the pull request has moved past {env['HEAD_SHA'][:7]}.")
    (Path(env["RUNNER_TEMP"]) / HISTORY_FILE).write_text(json.dumps(history))
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print(f"block={history_line(history) if history else ''}", file=output)
        print(f"stale={'true' if stale else 'false'}", file=output)
        print(f"unreadable={'true' if unreadable else 'false'}", file=output)
        print(f"keep={'true' if stale or unreadable else 'false'}", file=output)
    return 0


def findings_of(review: dict | None) -> list:
    """The Flow review's findings that can be told apart: a finding without an id is left out, not a crash."""
    found = (review or {}).get("findings")
    return (
        [f for f in found if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"]]
        if isinstance(found, list)
        else []
    )


def journeys_of(guide) -> list:
    found = guide.get("journeys") if isinstance(guide, dict) else None
    return (
        [j for j in found if isinstance(j, dict) and isinstance(j.get("id"), str) and j["id"]]
        if isinstance(found, list)
        else []
    )


def advance(history: dict, head: str, review: dict | None, journeys: list) -> dict:
    """This push's history from the last one, the Flow review (None when there is none) and the guide's
    journeys."""
    same = bool(history) and history.get("head") == head
    push = history.get("push", 0) if same else history.get("push", 0) + 1
    seen = {f["id"]: dict(f) for f in history.get("findings", []) if isinstance(f, dict) and f.get("id")}
    current = findings_of(review)
    complete = (review or {}).get("status") == "ok"
    for finding in current:
        old = seen.get(finding["id"])
        reopened = old is not None and old.get("resolved") and old["resolved"] != push
        fresh = old is None or reopened
        seen[finding["id"]] = {
            "id": finding["id"],
            "kind": finding.get("kind"),
            "title": " ".join(str(finding.get("title") or "").split())[:200],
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
        {
            "id": j["id"],
            "title": " ".join(str(j.get("title") or "").split())[:200],
            "first": before.get(j["id"], {}).get("first", push),
        }
        for j in journeys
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


def lead_anchor(finding: dict) -> dict | None:
    anchors = [a for a in finding.get("anchors") or [] if isinstance(a, dict) and a.get("file")]
    origins = [a for a in anchors if a.get("role") == "origin"]
    return (origins or anchors or [None])[0]


def risky_components(review: dict | None) -> frozenset:
    """The components a risk starts in; a risk with no origin component marks the ones it affects."""
    marked = set()
    for finding in findings_of(review):
        if finding.get("kind") != "risk":
            continue
        anchors = [a for a in finding.get("anchors") or [] if isinstance(a, dict) and a.get("component")]
        origins = [a for a in anchors if a.get("role") == "origin"]
        marked.update(str(a["component"]) for a in origins or anchors)
    return frozenset(marked)


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #
def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# A code span the model wrote, kept as it is: Markdown, HTML and mentions are inert inside one.
CODE_SPAN = re.compile(r"`[^`]+`")
# A mention (`@Autowired` would notify the GitHub user of that name) or an issue reference
# (`#12`, `owner/repo#12` would cross-link that issue): shown as code, which GitHub leaves alone.
REFERENCE = re.compile(r"(?<![\w`])(?:@[A-Za-z0-9][\w-]*(?:/[\w.-]+)?|(?:[\w.-]+/[\w.-]+)?#\d+\b)")
MARKUP = re.compile(r"([\\`*_\[\]|~])")


def _plain(text: str) -> str:
    out, last = [], 0
    for match in REFERENCE.finditer(text):
        out.append(_escape(text[last : match.start()]))
        out.append(f"`{match.group(0)}`")
        last = match.end()
    return "".join(out) + _escape(text[last:])


def _escape(text: str) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return MARKUP.sub(r"\\\1", text)


def one_line(text) -> str:
    """Text the Flow review or the guide wrote (a model's words), as inert Markdown on one line: HTML
    such as ``<!--`` or ``</details>`` would hide or break the rest of the comment, and a mention would
    notify a stranger. Its code spans stay code; a stray backtick shows as one."""
    text = " ".join(str(text or "").split())
    out, last = [], 0
    for match in CODE_SPAN.finditer(text):
        out.append(_plain(text[last : match.start()]))
        out.append(match.group(0))
        last = match.end()
    return "".join(out) + _plain(text[last:])


def first_sentence(text, cap: int = 160) -> str:
    """Cut before escaping, so a cut never splits an escape; a code span cut in two shows its backtick."""
    text = " ".join(str(text or "").split())
    end = re.search(r"(?<=[.!?])\s", text)
    text = text[: end.start()] if end else text
    return one_line(text if len(text) <= cap else text[: cap - 1].rstrip() + "…")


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
    name = Path(str(anchor["file"])).name.replace("`", "")
    name = f"{name}:{anchor['line']}" if isinstance(anchor.get("line"), int) else name
    return f" · [`{name}`]({finding_link(env, finding, 'line')})"


def commit_ref(env: dict, sha: str) -> str:
    """A commit, linked to it in the pull request: the one link in the comment that stays on GitHub."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return "an earlier push"
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return f"[`{sha[:7]}`]({server}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}/commits/{sha})"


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
        f"- {one_line(f.get('kind') or 'finding')} · {one_line(f.get('title'))}"
        f" · first seen in {commit_ref(env, f.get('first_head', ''))}"
        for f in stale
    ]
    return lines + [""]


def flow_path(journey: dict, names: dict) -> str:
    """The components a flow passes through, in order, each run of steps in one component once."""
    path: list = []
    for step in journey.get("steps") or []:
        name = names.get(step.get("component") or "") if isinstance(step, dict) else ""
        if name and (not path or path[-1] != name):
            path.append(name)
    if len(path) > 4:
        path = path[:3] + ["…", path[-1]]
    return " → ".join(one_line(name) for name in path)


def touching(findings: list, jid: str) -> list:
    return [
        f
        for f in findings
        if any(
            isinstance(s, dict) and s.get("journey") == jid
            for a in f.get("anchors") or []
            if isinstance(a, dict)
            for s in a.get("steps") or []
        )
    ]


# A journey's kind as a reader says it; a flow is the default and goes unsaid.
KIND_WORDS = {
    "restructure": "restructuring",
    "docs": "docs",
    "tests": "tests",
    "config": "configuration",
    "other": "other",
}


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
    kind = journey.get("kind")
    kind_word = KIND_WORDS.get(kind, one_line(kind)) if kind != "flow" else ""
    steps = len(journey.get("steps") or [])
    parts = [flow_path(journey, names), plural(steps, "step") if steps else ""] if full else []
    detail = " · ".join(x for x in [kind_word, *parts, *marks] if x)
    first_component = next(
        (s["component"] for s in journey.get("steps") or [] if isinstance(s, dict) and s.get("component")), ""
    )
    link = platform_link(env, "flow", flow=jid, c=first_component or "")
    line = f"- {new_tag(firsts.get(jid), push)}[**{one_line(journey.get('title'))}**]({link})"
    line += f" · {detail}" if detail else ""
    if full and journey.get("description"):
        line += f"  \n  {first_sentence(journey.get('description'))}"
    return line


def flow_section(env: dict, journeys: list, findings: list, history: dict, names: dict, folded: bool = True) -> list:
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
    if rest and folded:
        lines += ["", f"<details><summary>{plural(len(rest), 'more flow')}</summary>", ""]
        lines += [flow_line(env, j, findings, firsts, push, names, False) for j in rest]
        lines += ["", "</details>"]
    elif rest:
        lines += [f"- [{plural(len(rest), 'more flow')} in CodeBoarding]({platform_link(env, 'more_flows')})"]
    return lines + [""]


def more_findings(env: dict, shown: int, total: int, kind: str) -> list:
    """The findings a long comment leaves out, one link away. Counted in the status line all the same."""
    if total <= shown:
        return []
    return [
        f"…and {plural(total - shown, 'more ' + kind)} [in CodeBoarding]({platform_link(env, 'more_' + kind + 's')})",
        "",
    ]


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
        f"- ~~{one_line(f.get('title'))}~~ · {one_line(f.get('kind'))} · fixed in {commit_ref(env, f.get('resolved_head', ''))}"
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
    journeys = journeys_of(_load(str(artifact / "review_guide.json")))
    diff = _load(env.get("DIFF", ""))
    diff = diff if isinstance(diff, dict) else {}
    head = env.get("HEAD_SHA", "")
    # The history the run started with; one it could not read then is read again now.
    before = read_comment_history(env) if env.get("HISTORY_UNREADABLE") == "true" else _load(env.get("HISTORY", ""))
    history = advance(before if isinstance(before, dict) else {}, head, review, journeys)
    push = history["push"]
    seen = {f["id"]: f for f in history["findings"]}

    findings = findings_of(review)
    risks = [f for f in findings if f.get("kind") == "risk"]
    warnings = [f for f in findings if f.get("kind") != "risk"]
    current = {f["id"] for f in findings}
    stale = [f for f in history["findings"] if not f.get("resolved") and f["id"] not in current]

    n_changed = int(env.get("N_CHANGED") or 0) if (env.get("N_CHANGED") or "0").isdigit() else 0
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

    head_lines = [
        f"### {LOGO} CodeBoarding review",
        "",
        " · ".join(verdict),
        "",
        f"**[Review this pull request in CodeBoarding →]({platform_link(env, 'header')})**",
        "",
    ]
    if analysed == "0" and n_changed:
        head_lines += [
            "No file CodeBoarding analyses changed in this pull request, so the components marked below differ"
            " only because the analysis grouped the same code differently.",
            "",
        ]
    if review and review["status"] == "partial":
        issues = ", ".join(one_line(i) for i in review.get("issues") or [] if i) or "it stopped early"
        head_lines += [
            f"<sub>The review did not finish ({issues}). Nothing is marked resolved until one does.</sub>",
            "",
        ]
    names = component_names(diff.get("components") or [])

    base_ref = env.get("BASE_REF") or "the base branch"
    behind = int(env.get("BEHIND_BY") or 0) if (env.get("BEHIND_BY") or "0").isdigit() else 0
    merge_base = []
    if env.get("MERGE_BASE_RESOLVED", "true") != "true":
        merge_base = [
            "> [!WARNING]",
            f"> The merge base could not be resolved, so this compares against the tip of `{base_ref}`."
            f" Changes made on `{base_ref}` since this branch forked may appear here as this pull request's changes.",
            "",
        ]
    # The ⚠ marks lengthen the labels; a diagram they push past the renderer's limit is drawn without them.
    marked = risky_components(review)
    diagram = render_mermaid(diff, direction="LR", render_depth=1, risky=marked)[0] if diff else None
    if diff and not diagram and marked:
        diagram, marked = render_mermaid(diff, direction="LR", render_depth=1)[0], frozenset()
    diagram_lines = []
    if diagram:
        caption = "Changed components, whole PR against the merge base"
        if behind > 0:
            caption += f" ({plural(behind, 'commit')} behind `{base_ref}`)"
        if marked:
            caption += " · ⚠ marks where a risk starts"
        diagram_lines = [f"<sub>{caption}</sub>", "", diagram, ""]

    # The commit this describes, then what changed since the last one. The run and its artifacts are
    # one click away on the check, so the comment leaves them out.
    footer = [f"Reviewed {commit_ref(env, head)}"] if head else []
    if push > 1:
        footer.append(since_line(env, history))
    footer.append("React 👍 or 👎 to tell us if this helped")
    tail = [f"<sub>{' · '.join(footer)}</sub>", ""] + resolved_section(env, history)
    flow_status = review["status"] if review else "missing"
    tail += [
        history_line(history),
        f"<!-- codeboarding: platform_url={PLATFORM}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}"
        f" changed={n_changed} analysed_files_changed={analysed} head={head} flow_review={flow_status}"
        f" risks={len(risks)} warnings={len(warnings)} flows={len(journeys)} push={push} -->",
    ]

    def compose(fit: dict) -> str:
        cap = fit["findings"]
        shown_risks = risks if cap is None else risks[:cap]
        shown_warnings = warnings if cap is None else warnings[: max(cap - len(shown_risks), 0)]
        lines = list(head_lines)
        lines += risk_section(env, shown_risks, seen, push) + more_findings(env, len(shown_risks), len(risks), "risk")
        lines += warning_section(env, shown_warnings, seen, push)
        lines += more_findings(env, len(shown_warnings), len(warnings), "warning")
        lines += stale_section(env, stale if cap is None else stale[:cap])
        lines += flow_section(env, journeys, findings, history, names, folded=fit["flows_folded"])
        lines += merge_base
        if fit["diagram"]:
            lines += diagram_lines
        elif diagram_lines:
            lines += [
                f"<sub>The diagram is too large for this comment: [see it in CodeBoarding]({platform_link(env, 'diagram')}).</sub>",
                "",
            ]
        return "\n".join(lines + tail) + "\n"

    for fit in FITS:
        body = compose(fit)
        if len(body) <= MAX_BODY:
            break
    return body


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
