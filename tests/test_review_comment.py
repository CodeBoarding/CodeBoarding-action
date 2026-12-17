"""The review comment: the lines the web platform reads, the Flow review's findings and flows, and the
history it carries from push to push."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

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


def build(tmp: Path, *, findings=None, status="ok", journeys=JOURNEYS, history=None, head="b" * 40, **env):
    artifact = tmp / "artifact"
    artifact.mkdir(exist_ok=True)
    if findings is not None:
        (artifact / "warnings.json").write_text(json.dumps({"status": status, "issues": [], "findings": findings}))
    (artifact / "review_guide.json").write_text(json.dumps({"version": 3, "journeys": journeys}))
    (tmp / "diff.json").write_text(json.dumps(DIFF))
    (tmp / "history.json").write_text(json.dumps(history or {}))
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
            "HISTORY": str(tmp / "history.json"),
            **env,
        }
    )


def history_of(body: str) -> dict:
    return rc.read_history(body)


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
            f" analysed_files_changed=unknown head={'b' * 40} flow_review=ok risks=0 warnings=0 flows=1 push=1 -->",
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
        self.assertIn("**Confirm before merge**", body)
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


class HistoryTests(unittest.TestCase):
    def test_the_next_push_tags_what_is_new_and_folds_what_was_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = build(Path(tmp), findings=[finding("rounding")], head="a" * 40)
            second = build(
                Path(tmp),
                findings=[finding("double-refund", kind="risk")],
                history=history_of(first),
                head="b" * 40,
                journeys=[
                    {**JOURNEYS[0], "title": "Refund retries, reworded"},
                    {**JOURNEYS[0], "id": "J2", "title": "Refund settlement"},
                ],
            )
        self.assertIn(f"Reviewed [`bbbbbbb`](https://github.com/owner/repo/pull/605/commits/{'b' * 40})", second)
        self.assertIn("🆕 [**Title of double-refund**]", second)
        self.assertIn("<details><summary>✓ Resolved (1)</summary>", second)
        self.assertIn(
            f"~~Title of rounding~~ · warning · fixed in [`bbbbbbb`](https://github.com/owner/repo/pull/605/commits/{'b' * 40})",
            second,
        )
        self.assertIn("🆕 [**Refund settlement**]", second)
        # Matched by id: a reworded flow is neither new nor gone.
        self.assertIn("- [**Refund retries, reworded**]", second)
        self.assertNotIn("no longer changed", second)
        self.assertIn(
            f"Since [`aaaaaaa`](https://github.com/owner/repo/pull/605/commits/{'a' * 40}): 1 new risk · 1 resolved · 1 new flow · [see only these changes]",
            second,
        )
        self.assertIn(f"range={'a' * 40}..{'b' * 40}", second)

    def test_a_flow_whose_id_is_retired_is_no_longer_touched_for_one_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = build(Path(tmp), findings=[], head="a" * 40)
            second = build(
                Path(tmp),
                findings=[],
                history=history_of(first),
                journeys=[{**JOURNEYS[0], "id": "J2", "title": "Other"}],
            )
            third = build(
                Path(tmp),
                findings=[],
                history=history_of(second),
                head="c" * 40,
                journeys=[{**JOURNEYS[0], "id": "J2", "title": "Other"}],
            )
        self.assertIn("1 flow no longer changed", second)
        self.assertNotIn("no longer changed", third)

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

    def test_an_incomplete_review_resolves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = build(
                Path(tmp), findings=[finding("rounding"), finding("double-refund", kind="risk")], head="a" * 40
            )
            second = build(Path(tmp), findings=[finding("rounding")], status="partial", history=history_of(first))
        self.assertNotIn("Resolved", second)
        self.assertIn("**Not rechecked on this push**", second)
        self.assertIn("risk · Title of double-refund · first seen in [`aaaaaaa`]", second)
        self.assertIn("partly reviewed", second)

    def test_a_rerun_of_the_same_head_keeps_its_push_and_its_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = build(Path(tmp), findings=[finding("rounding")], head="a" * 40)
            second = build(Path(tmp), findings=[finding("double-refund", kind="risk")], history=history_of(first))
            again = build(Path(tmp), findings=[finding("double-refund", kind="risk")], history=history_of(second))
        self.assertEqual(history_of(again)["push"], 2)
        self.assertIn("🆕 [**Title of double-refund**]", again)
        self.assertIn("fixed in [`bbbbbbb`]", again)
        self.assertIn(f"range={'a' * 40}..{'b' * 40}", again)

    def test_the_history_line_survives_titles_that_would_end_an_html_comment(self):
        history = {"push": 3, "head": "c", "findings": [{"id": "x", "title": "a --> b", "first": 1}], "flows": []}
        line = rc.history_line(history)
        self.assertEqual(line.count("-->"), 1)
        self.assertEqual(rc.read_history(f"text\n{line}\n"), history)

    def test_without_access_to_the_comment_history_starts_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            rc.history_command({"RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(output)})
            self.assertEqual(output.read_text(), "block=\n")
            self.assertEqual(json.loads((Path(tmp) / rc.HISTORY_FILE).read_text()), {})


if __name__ == "__main__":
    unittest.main()
