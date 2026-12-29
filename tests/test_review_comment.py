import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import review_comment as rc  # noqa: E402

DIFF = {
    "components": [
        {
            "name": "Ledger",
            "component_id": "1",
            "diff_status": "modified",
            "components": [{"name": "Retry Scheduler", "component_id": "1.2", "diff_status": "added"}],
        },
        {"name": "Payments", "component_id": "2", "diff_status": "unchanged"},
    ],
    "components_relations": [
        {
            "relation": "settles",
            "src_name": "Payments",
            "dst_name": "Ledger",
            "src_id": "2",
            "dst_id": "1",
            "diff_status": "added",
        }
    ],
}


def finding(fid, kind="warning", component="1.2", journey="J1"):
    return {
        "id": fid,
        "kind": kind,
        "category": "product",
        "title": f"Title of {fid}",
        "description": f"What {fid} means.",
        "check": f"Is {fid} intended?",
        "anchors": [
            {
                "role": "origin",
                "side": "head",
                "file": "src/ledger/retry.ts",
                "line": 52,
                "component": component,
                "steps": [{"journey": journey, "step": 1}],
            }
        ],
    }


JOURNEYS = [
    {
        "id": "J1",
        "kind": "flow",
        "title": "Refund retries",
        "description": "Failed refunds are retried. Then more.",
        "steps": [{"component": "2"}, {"component": "1"}, {"component": "1"}, {"component": "1.2"}],
    },
]


def build(tmp: Path, *, findings=None, status="ok", journeys=JOURNEYS, head="b" * 40, **env):
    artifact = tmp / "artifact"
    artifact.mkdir(exist_ok=True)
    if findings is not None:
        (artifact / "warnings.json").write_text(json.dumps({"status": status, "issues": [], "findings": findings}))
    if journeys is not None:
        (artifact / "review_guide.json").write_text(json.dumps({"version": 3, "journeys": journeys}))
    (tmp / "diff.json").write_text(json.dumps(DIFF))
    return rc.build(
        {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "1234",
            "PR_NUMBER": "605",
            "HEAD_SHA": head,
            "N_CHANGED": "3",
            "ARTIFACT_DIR": str(artifact),
            "DIFF": str(tmp / "diff.json"),
            **env,
        }
    )


class RiskComparisonTests(unittest.TestCase):
    def test_resolved_risks_before_three_visible_product_considerations(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.json"
            previous.write_text(json.dumps({str(i): f"Old {i}" for i in range(5)}))
            findings = [finding("new", "risk")] + [finding(c) for c in "abcd"]
            body = build(Path(tmp), findings=findings, PREVIOUS_RISKS=str(previous))
        self.assertIn("4 product considerations · 1 flow", body)
        risks, rest = body.split("<details><summary>Resolved risks (5)</summary>")
        self.assertIn("> 🆕 [**Title of new**]", risks)
        self.assertNotIn("🆕", rest)
        resolved, products = rest.split("**Product considerations**")
        shown, more = products.split("<details><summary>1 more product consideration</summary>")
        self.assertEqual(shown.count("[**Title of"), 3)
        self.assertIn("[**Title of d**]", more.split("</details>")[0])
        self.assertIn("[4 product considerations]", more.split("**Flows this PR changes**")[1])
        self.assertNotIn("~~", risks)
        self.assertEqual(resolved.split("</details>")[0].count("- ~~"), 5)
        self.assertNotIn("<details>", resolved)

    def test_a_risk_still_reported_as_a_product_consideration_is_not_crossed_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.json"
            previous.write_text(json.dumps({"a": "Earlier risk", "b": "Check @team </details>"}))
            body = build(Path(tmp), findings=[finding("a"), finding("c", "risk")], PREVIOUS_RISKS=str(previous))
        self.assertIn("<details><summary>Resolved risks (1)</summary>", body)
        self.assertIn("~~Check `@team` &lt;/details&gt;~~", body)
        self.assertNotIn("Earlier risk", body)
        self.assertIn("🆕 [**Title of c**]", body)
        self.assertIn(" risks=1 warnings=1 flows=1", body)


class WebPlatformContractTests(unittest.TestCase):
    def test_heading_status_and_summary_line_as_the_web_platform_reads_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[])
        # The web platform's pattern, with the logo it allows ahead of the title.
        self.assertRegex(body, re.compile(r"^###\s+(?:<img[^>]*>\s*)?CodeBoarding review\s*$", re.M))
        match = re.search(r"\*\*Status:\*\*\s*(\d+)\s+changed\s+components?", body)
        self.assertEqual(match.group(1) if match else None, "3")
        self.assertEqual(
            body.rstrip("\n").splitlines()[-1],
            "<!-- codeboarding: platform_url=https://app.codeboarding.org/owner/repo/pull/605 changed=3"
            f" analysed_files_changed=unknown head={'b' * 40} flow_review=ok risks=0 warnings=0 flows=1 -->",
        )
        self.assertIn("```mermaid", body)
        self.assertIn("no risks found", body)

    def test_the_status_line_is_the_verdict_alone_and_the_footer_names_the_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[], ARTIFACT_URL="https://example.com/artifact")
        status = next(line for line in body.splitlines() if line.startswith("**Status:**"))
        self.assertEqual(status, "**Status:** 3 changed components · no risks found · 1 flow")
        self.assertIn(f"<sub>Reviewed [`bbbbbbb`](https://github.com/owner/repo/pull/605/commits/{'b' * 40}) · ", body)
        self.assertNotIn("actions/runs", body)
        self.assertNotIn("artifact", body.lower().replace("codeboarding", ""))
        # The way into the platform comes right after the verdict, in bold, and only there.
        lines = body.splitlines()
        link = lines[lines.index(status) + 2]
        self.assertTrue(
            link.startswith(
                "**[Review this pull request in CodeBoarding →](https://app.codeboarding.org/owner/repo/pull/605?"
            ),
            link,
        )
        self.assertIn("utm_content=header", link)
        self.assertNotIn("Open the full review", body)

    def test_no_analysed_file_changed_is_said_and_explained(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[], ANALYSED_FILES_CHANGED="0")
        self.assertIn("**Status:** 3 changed components (no analysed file changed)", body)
        self.assertIn("grouped the same code differently", body)
        self.assertIn("analysed_files_changed=0 ", body)

    def test_without_a_flow_review_the_comment_says_it_was_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=None)
        self.assertIn("not checked for risks", body)
        self.assertIn("flow_review=missing", body)

    def test_unavailable_guide_is_distinct_from_an_empty_or_disabled_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = build(Path(tmp), journeys=None, GUIDE_ENABLED="true")
            disabled = build(Path(tmp), journeys=None, GUIDE_ENABLED="false")
            empty = build(Path(tmp), journeys=[], GUIDE_ENABLED="true")
        self.assertIn("flows unavailable", missing)
        self.assertNotIn("flows unavailable", disabled)
        self.assertIn("0 flows", empty)

    def test_partial_review_shows_the_diagram_then_only_the_current_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), status="partial", findings=[finding("a"), finding("b", kind="risk")])
        self.assertIn("partly reviewed", body)
        order = [
            "```mermaid",
            "[!CAUTION]",
            "**Product considerations**",
            "Flows this PR changes",
            "Reviewed [`bbbbbbb`]",
        ]
        self.assertEqual(sorted(order, key=body.index), order)
        self.assertNotRegex(body, r"codeboarding-history|push=|Since |Resolved|🆕|Not rechecked")


class FindingsTests(unittest.TestCase):
    def test_a_risk_is_an_alert_with_its_line_and_its_place_on_the_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[finding("double-refund", kind="risk")])
        self.assertIn(
            "> [!CAUTION]\n> [**Title of double-refund**](https://app.codeboarding.org/owner/repo/pull/605?finding=double-refund&c=1.2&f=src%2Fledger%2Fretry.ts&l=52&",
            body,
        )
        self.assertIn("**1 risk to resolve**", body)
        # The file and line open the platform too; only commits link to GitHub.
        self.assertIn("· [`retry.ts:52`](https://app.codeboarding.org/owner/repo/pull/605?finding=double-refund&", body)
        self.assertNotIn("/files#diff-", body)

    def test_the_diagram_marks_the_drawn_component_a_risk_starts_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[finding("double-refund", kind="risk", component="1.2")])
        self.assertIn('n_Ledger["⚠ Ledger"]', body)
        self.assertIn("class n_Ledger risk;", body)
        self.assertNotIn("⚠ Payments", body)

    def test_a_warning_marks_no_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[finding("slow-retry")])
        self.assertIn("**Product considerations**", body)
        self.assertNotIn("class n_Ledger risk;", body)

    def test_flows_link_to_their_summary_and_count_what_touches_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[finding("double-refund", kind="risk")])
        self.assertIn("[**Refund retries**](https://app.codeboarding.org/owner/repo/pull/605?flow=J1&c=2&", body)
        self.assertIn(
            "Payments → Ledger → Retry Scheduler · 4 steps · [⚠ 1 risk](https://app.codeboarding.org/owner/repo/pull/605?finding=double-refund&",
            body,
        )
        self.assertIn("Failed refunds are retried.\n", body)

    def test_deleted_subtrees_stay_in_the_diagram_but_do_not_name_current_flow_steps(self):
        deleted = {
            "name": "Legacy",
            "component_id": "1",
            "diff_status": "deleted",
            "components": [{"name": "Old Scheduler", "component_id": "1.2"}],
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(DIFF, components=[*DIFF["components"], deleted]):
            body = build(Path(tmp), findings=[])
        self.assertIn("Payments → Ledger → Retry Scheduler", body)
        self.assertIn("class del_Legacy deleted;", body)

    def test_a_flow_that_is_not_a_call_path_says_its_kind_in_words(self):
        config = {
            "id": "J2",
            "kind": "config",
            "title": "Point the workflow at a branch",
            "steps": [],
            "description": "Pins it.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[], journeys=[JOURNEYS[0], config])
        self.assertIn(
            "[**Point the workflow at a branch**](https://app.codeboarding.org/owner/repo/pull/605?flow=J2&", body
        )
        self.assertRegex(body, r"\[\*\*Point the workflow at a branch\*\*\]\([^)]*\) · configuration  \n  Pins it\.")
        self.assertNotIn("<sub>config", body)
        # A flow, the default, says nothing.
        self.assertNotRegex(body, r"\[\*\*Refund retries\*\*\]\([^)]*\) · flow")

    def test_three_flows_in_full_the_riskiest_first_and_the_rest_folded(self):
        journeys = [
            {**JOURNEYS[0], "id": f"J{n}", "title": f"Flow {n}", "kind": "tests" if n == 1 else "flow"}
            for n in range(1, 6)
        ]
        risk = finding("double-refund", kind="risk", journey="J4")
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[risk], journeys=journeys)
        shown, folded = body.split("<details><summary>2 more flows</summary>")
        self.assertLess(shown.index("Flow 4"), shown.index("Flow 2"))
        self.assertIn("Flow 3", shown)
        self.assertIn("Flow 1", folded.split("</details>")[0])
        self.assertIn("Flow 5", folded.split("</details>")[0])


class ModelTextTests(unittest.TestCase):
    """The Flow review and the guide are a model's words: nothing in them may act on the comment."""

    def test_html_markdown_and_mentions_in_findings_and_flows_are_inert(self):
        hostile = finding("x", kind="risk")
        hostile["title"] = "Ends <!-- here </details> [click](https://evil.example) *bold*"
        hostile["description"] = "Uses @Autowired; see owner/repo#12 and #7; keep `@Bean <T>` as code"
        hostile["check"] = "<img src=x onerror=alert(1)>"
        journeys = [{**JOURNEYS[0], "title": "Flow </details> @octocat"}]
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[hostile], journeys=journeys)
        self.assertNotIn("<!-- here", body)
        self.assertIn("&lt;!-- here &lt;/details&gt; \\[click\\](https://evil.example) \\*bold\\*", body)
        self.assertNotIn("<img src=x", body)
        self.assertIn("Uses `@Autowired`; see `owner/repo#12` and `#7`; keep `@Bean <T>` as code", body)
        self.assertIn("Flow &lt;/details&gt; `@octocat`", body)
        # Every mention left is inside a code span, or in the hidden lines GitHub does not render.
        prose = re.sub(r"`[^`]*`|<!--.*?-->", "", body, flags=re.S)
        self.assertNotRegex(prose, r"(?<![\w/])@[A-Za-z]")
        self.assertRegex(body, r"<!-- codeboarding: platform_url=\S+ changed=3 .* risks=1 warnings=0 flows=1 -->\n$")

    def test_a_sentence_cut_inside_a_code_span_shows_its_backtick(self):
        self.assertEqual(rc.first_sentence("Calls `foo(bar) and goes on. Next."), "Calls \\`foo(bar) and goes on.")

    def test_malformed_findings_and_journeys_are_left_out_not_fatal(self):
        findings = [finding("good"), {"kind": "risk", "title": "no id"}, "text", {"id": "", "title": "empty"}]
        findings[0]["anchors"].append("not an anchor")
        findings[0]["anchors"][0]["steps"].append("not a step")
        journeys = [
            JOURNEYS[0],
            {"title": "no id"},
            "text",
            {**JOURNEYS[0], "id": "J2", "steps": ["x", {"component": "2"}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=findings, journeys=journeys)
        self.assertIn("1 product consideration · 2 flows", body)


class LengthTests(unittest.TestCase):
    """GitHub refuses a body over 65,536 characters, which would fail the run."""

    def test_a_long_review_is_shortened_to_fit_and_says_where_the_rest_is(self):
        findings = [finding(f"r{i}", kind="risk") for i in range(40)] + [finding(f"w{i}") for i in range(40)]
        for f in findings:
            f["description"] = "Long words. " * 120
        journeys = [{**JOURNEYS[0], "id": f"J{i}", "title": f"Flow {i} " + "x" * 300} for i in range(60)]
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=findings, journeys=journeys)
        self.assertLessEqual(len(body), rc.MAX_BODY)
        self.assertIn("**40 risks to resolve** · 40 product considerations · 60 flows", body)
        self.assertIn("[Read more in CodeBoarding →](https://app.codeboarding.org/owner/repo/pull/605?utm_", body)
        self.assertGreater(body.count("[!CAUTION]"), 0)
        self.assertEqual(body.count("[!CAUTION]"), body.count("**Ask:**"))
        self.assertIn("```mermaid", body)
        self.assertIn(" risks=40 warnings=40 flows=60 -->", body)

    def test_a_single_oversized_finding_is_omitted_without_cutting_the_footer(self):
        risk = {**finding("large", kind="risk"), "description": "x" * 70000}
        with tempfile.TemporaryDirectory() as tmp:
            body = build(Path(tmp), findings=[risk])
        self.assertLessEqual(len(body), rc.MAX_BODY)
        self.assertNotIn("[!CAUTION]", body)
        self.assertIn("Read more in CodeBoarding", body)
        self.assertIn(" risks=1 warnings=0 flows=1 -->", body)

    def test_a_diagram_the_risk_marks_push_past_the_limit_is_drawn_without_them(self):
        def render(diff, direction, render_depth, risky=frozenset()):
            return (None, {}) if risky else ("```mermaid\ngraph LR\n    A --> B\n```", {})

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rc, "render_mermaid", side_effect=render):
            body = build(Path(tmp), findings=[finding("r", kind="risk", component="1")])
        self.assertIn("A --> B", body)
        self.assertNotIn("⚠ marks where a risk starts", body)


class ProgressScriptTests(unittest.TestCase):
    """update-review-progress.sh edits the same comment while a base is built."""

    def _run(self, tmp, **env):
        tmp = Path(tmp)
        fake = tmp / "bin" / "gh"
        fake.parent.mkdir()
        fake.write_text(
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$GH_LOG"\n'
            'if [ "$2" = "--paginate" ]; then printf "User 5\\nBot 7\\nBot 9\\n"; fi\n'
        )
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        log = tmp / "gh.log"
        run_env = {
            **os.environ,
            "PATH": f"{fake.parent}:{os.environ['PATH']}",
            "GH_LOG": str(log),
            "RUNNER_TEMP": str(tmp),
            "PROGRESS_HEADER": "cb",
            "PR_NUMBER": "605",
            "REPOSITORY": "owner/repo",
            "REVIEW_BASE_SHA": "a" * 40,
            **env,
        }
        subprocess.run(
            ["bash", str(ROOT / "scripts/action/update-review-progress.sh"), "base"], env=run_env, check=True
        )
        return log.read_text() if log.exists() else ""

    def test_it_edits_the_bots_first_comment_and_keeps_the_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = self._run(tmp)
        self.assertIn("-X PATCH repos/owner/repo/issues/comments/7 -f body=", log)
        self.assertIn("<!-- Sticky Pull Request Commentcb -->", log)

    def test_it_leaves_the_comment_alone_when_asked_to_keep_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._run(tmp, KEEP_COMMENT="true"), "")


if __name__ == "__main__":
    unittest.main()
