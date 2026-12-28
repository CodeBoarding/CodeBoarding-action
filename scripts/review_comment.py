#!/usr/bin/env python3
"""Render the sticky comment from this run's component diff, findings and guide.

The comment keeps two contracts with the web platform (src/lib/pr-signals.ts): the line
``### <logo> CodeBoarding review`` and ``**Status:** N changed components``, and the diagram's ``linkStyle``
stroke colours. The last line is the machine-readable summary, one line of ``key=value`` pairs.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diff_to_mermaid import render_mermaid  # noqa: E402

PLATFORM = "https://app.codeboarding.org"
# Every heading the Action writes leads with the logo; the web platform's patterns allow it.
LOGO = f'<img src="{PLATFORM}/icon.svg" width="20" height="20" align="top" alt="">'
UTM = {"utm_source": "github", "utm_medium": "pr_comment", "utm_campaign": "gh_action"}
SHOWN_PER_SECTION = 3
# GitHub refuses a comment body over 65,536 characters, and the posting step would then fail the
# run. The comment is fitted under this, leaving room for the marker the posting action adds.
MAX_BODY = 60_000


def linked_items(items) -> list:
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]]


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


def risky_components(risks: list) -> frozenset:
    """The components a risk starts in; a risk with no origin component marks the ones it affects."""
    marked = set()
    for finding in risks:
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
    server = env.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return f"[`{sha[:7]}`]({server}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}/commits/{sha})"


def finding_block(env: dict, finding: dict, new: bool = False) -> str:
    risk = finding.get("kind") == "risk"
    link = finding_link(env, finding, "risk" if risk else "warning")
    title = f"[**{one_line(finding.get('title'))}**]({link})"
    check = one_line(finding.get("check")) + line_ref(env, finding)
    if risk:
        if new:
            title = "🆕 " + title
        return f"> [!CAUTION]\n> {title}\n> {one_line(finding.get('description'))}\n>\n> **Ask:** {check}"
    return f"- {title}  \n  {check}"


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


def flow_line(env: dict, journey: dict, findings: list, names: dict, full: bool) -> str:
    jid = journey.get("id") or ""
    hits = touching(findings, jid)
    risks = [f for f in hits if f.get("kind") == "risk"]
    warnings = [f for f in hits if f.get("kind") != "risk"]
    marks = []
    # Each count opens the platform on the first finding it counts.
    if risks:
        marks.append(f"[⚠ {plural(len(risks), 'risk')}]({finding_link(env, risks[0], 'flow_risk')})")
    if warnings:
        count = plural(len(warnings), "product consideration")
        marks.append(f"[{count}]({finding_link(env, warnings[0], 'flow_warning')})")
    kind = journey.get("kind")
    kind_word = KIND_WORDS.get(kind, one_line(kind)) if kind != "flow" else ""
    steps = len(journey.get("steps") or [])
    parts = [flow_path(journey, names), plural(steps, "step") if steps else ""] if full else []
    detail = " · ".join(x for x in [kind_word, *parts, *marks] if x)
    first_component = next(
        (s["component"] for s in journey.get("steps") or [] if isinstance(s, dict) and s.get("component")), ""
    )
    link = platform_link(env, "flow", flow=jid, c=first_component or "")
    line = f"- [**{one_line(journey.get('title'))}**]({link})"
    line += f" · {detail}" if detail else ""
    if full and journey.get("description"):
        line += f"  \n  {first_sentence(journey.get('description'))}"
    return line


def dropdown(summary: str, lines: list[str]) -> str:
    details = "\n".join(lines)
    return f"<details><summary>{summary}</summary>\n\n{details}\n\n</details>"


def folded_section(heading: str, item: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    shown, rest = lines[:SHOWN_PER_SECTION], lines[SHOWN_PER_SECTION:]
    shown[0] = f"**{heading}**\n\n" + shown[0]
    if rest:
        shown.append(dropdown(plural(len(rest), f"more {item}"), rest))
    return shown


def flow_section(env: dict, journeys: list, findings: list, names: dict) -> list:
    """The flows with the most to look at first: risks, then warnings, then flows before tests,
    configuration and the like. The first few in full; the rest folded, one line each."""

    def weight(item):
        index, journey = item
        hits = touching(findings, journey.get("id") or "")
        risks = sum(1 for f in hits if f.get("kind") == "risk")
        return (-risks, -(len(hits) - risks), journey.get("kind") != "flow", index)

    ranked = [j for _, j in sorted(enumerate(journeys), key=weight)]
    lines = [flow_line(env, j, findings, names, i < SHOWN_PER_SECTION) for i, j in enumerate(ranked)]
    return folded_section("Flows this PR changes", "flow", lines)


def component_names(components: list, names: dict | None = None) -> dict:
    names = {} if names is None else names
    for component in components or []:
        # Flow steps use head IDs. A deleted subtree can reuse those IDs from the base.
        if component.get("diff_status") == "deleted":
            continue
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
    artifact = Path(env["ARTIFACT_DIR"])
    findings = artifact / "findings.json"
    review = _load(str(findings if findings.is_file() else artifact / "warnings.json"))
    if not isinstance(review, dict) or review.get("status") not in ("ok", "partial", "unchecked"):
        review = None
    guide = _load(str(artifact / "review_guide.json"))
    flows = guide.get("journeys") if isinstance(guide, dict) else None
    journeys = linked_items(flows)
    diff = _load(env.get("DIFF", ""))
    diff = diff if isinstance(diff, dict) else {}
    head = env.get("HEAD_SHA", "")

    findings = linked_items((review or {}).get("findings"))
    risks = [f for f in findings if f.get("kind") == "risk"]
    warnings = [f for f in findings if f.get("kind") != "risk"]

    n_changed = int(env.get("N_CHANGED") or 0) if (env.get("N_CHANGED") or "0").isdigit() else 0
    analysed = env.get("ANALYSED_FILES_CHANGED") or "unknown"
    status = f"{n_changed} changed {'component' if n_changed == 1 else 'components'}"
    if analysed == "0":
        status += " (no analysed file changed)"
    verdict = [f"**Status:** {status}"]
    if risks:
        verdict.append(f"**{plural(len(risks), 'risk')} to resolve**")
    if warnings:
        verdict.append(plural(len(warnings), "product consideration"))
    if review is None or review["status"] == "unchecked":
        verdict.append("not checked for risks")
    elif review["status"] == "partial":
        verdict.append("partly reviewed")
    elif not findings:
        verdict.append("no risks found")
    if isinstance(flows, list):
        verdict.append(plural(len(journeys), "flow"))
    elif env.get("GUIDE_ENABLED") == "true":
        verdict.append("flows unavailable")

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
    base_ref = env.get("BASE_REF") or "the base branch"
    behind = int(env.get("BEHIND_BY") or 0) if (env.get("BEHIND_BY") or "0").isdigit() else 0
    resolved = env.get("MERGE_BASE_RESOLVED", "true") == "true"
    if not resolved:
        head_lines += [
            "> [!WARNING]",
            f"> The merge base could not be resolved, so this compares against the tip of `{base_ref}`."
            f" Changes made on `{base_ref}` since this branch forked may appear here as this pull request's changes.",
            "",
        ]
    # The ⚠ marks lengthen the labels; a diagram they push past the renderer's limit is drawn without them.
    marked = risky_components(risks)
    diagram = render_mermaid(diff, direction="LR", render_depth=1, risky=marked)[0] if diff else None
    if diff and not diagram and marked:
        diagram, marked = render_mermaid(diff, direction="LR", render_depth=1)[0], frozenset()
    blocks = []
    if diagram:
        caption = "Changed components, whole PR against the merge base" if resolved else "Changed components"
        if resolved and behind > 0:
            caption += f" ({plural(behind, 'commit')} behind `{base_ref}`)"
        if marked:
            caption += " · ⚠ marks where a risk starts"
        blocks.append(f"<sub>{caption}</sub>\n\n{diagram}")
    previous = _load(env.get("PREVIOUS_RISKS", ""))
    for risk in risks:
        new = isinstance(previous, dict) and risk["id"] not in previous
        blocks.append(finding_block(env, risk, new=new))
    if isinstance(previous, dict) and review and review["status"] == "ok":
        active = {f["id"] for f in findings}
        gone = [f"- ~~{one_line(title)}~~" for fid, title in previous.items() if fid not in active]
        if gone:
            blocks.append(dropdown(f"Resolved risks ({len(gone)})", gone))
    lines = [finding_block(env, w) for w in warnings]
    blocks.extend(folded_section("Product considerations", "product consideration", lines))
    blocks.extend(flow_section(env, journeys, findings, component_names(diff.get("components"))))

    footer = [f"Reviewed {commit_ref(env, head)}"] if head else []
    footer.append("React 👍 or 👎 to tell us if this helped")
    tail = [f"<sub>{' · '.join(footer)}</sub>", ""]
    flow_status = review["status"] if review else "missing"
    tail += [
        f"<!-- codeboarding: platform_url={PLATFORM}/{env['GITHUB_REPOSITORY']}/pull/{env['PR_NUMBER']}"
        f" changed={n_changed} analysed_files_changed={analysed} head={head} flow_review={flow_status}"
        f" risks={len(risks)} warnings={len(warnings)} flows={len(journeys)} -->",
    ]

    # Never cut through a Mermaid fence, finding, link or folded flow list.
    body = "\n".join(head_lines) + "\n"
    ending = "\n".join(tail) + "\n"
    more = f"[Read more in CodeBoarding →]({platform_link(env, 'more')})\n\n"
    for block in blocks:
        if len(body) + len(block) + 2 + len(more) + len(ending) > MAX_BODY:
            body += more
            break
        body += block + "\n\n"
    return body + ending


if __name__ == "__main__":
    body = Path(os.environ["RUNNER_TEMP"]) / "review-comment.md"
    body.write_text(build(dict(os.environ)), encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"path={body}", file=output)
