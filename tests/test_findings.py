"""Briefing: the merged pull requests' Flow findings a sync run lists, and the list it hands to the
baseline commit."""

import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("findings", ROOT / "scripts" / "findings.py")
ph = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = ph
_SPEC.loader.exec_module(ph)

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
ENV = {"REPOSITORY": "o/r", "BRANCH": "main", "ANALYSIS_BRANCH": "codeboarding/baseline", "GITHUB_TOKEN": "t"}
FINDINGS = [
    {
        "id": "charge-twice",
        "kind": "risk",
        "category": "product",
        "title": "Charges twice",
        "description": "Why.",
        "check": "Is a retry idempotent?",
        "origin": ["L1"],
        "affected": [],
    },
    {
        "id": "new-owner",
        "kind": "warning",
        "category": "architecture",
        "title": "Billing owns refunds now",
        "description": "Refunds moved.",
        "check": "Should billing own refunds?",
        "origin": ["L2"],
        "affected": [],
    },
]


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, value in files.items():
            z.writestr(name, json.dumps(value))
    return buf.getvalue()


def pr_node(number, merged):
    return {
        "number": number,
        "title": f"Change {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "mergedAt": merged,
        "updatedAt": merged,
        "headRefOid": f"head{number}",
        "author": {"login": "dev"},
    }


class FakeGitHub(ph.GitHub):
    """The baseline branch's list, merged pull requests, review runs and artifacts, in memory."""

    def __init__(self, stored=None):
        self.api, self.graphql_url, self.token = "https://api.test", "https://api.test/graphql", "t"
        self.stored, self.merged, self.runs, self.archives, self.queries = stored, [], {}, {}, []

    def add_review(
        self,
        pr,
        run,
        status="ok",
        head=None,
        findings=FINDINGS,
        event="pull_request",
        at="2026-11-05T00:00:00Z",
        title=None,
        file="findings.json",
    ):
        # A /codeboarding or pull_request_target run is on the base branch's commit, named after the pull request.
        key = f"head{pr}" if event == "pull_request" else event
        self.runs.setdefault(key, []).append(
            {
                "id": run,
                "name": "CodeBoarding review",
                "display_title": title or f"Change {pr}",
                "run_attempt": 1,
                "run_started_at": at,
                "head_repository": {"full_name": "o/r"},
            }
        )
        review = {
            "repo": "o/r",
            "pr": pr,
            "headSha": head or f"head{pr}",
            "status": status,
            "issues": [],
            "findings": findings,
        }
        self.archives[run] = _zip({"metadata.json": {"pr_number": str(pr)}, file: review})

    def graphql(self, query, variables):
        self.queries.append(variables)
        if query is ph.LEDGER_REF_QUERY:
            file = {"oid": "blob1"} if self.stored is not None else None
            return {"repository": {"ref": {"target": {"oid": "tip", "file": file}}}}
        # The merged pull request search: `merged:lo..hi`, both ends included, all on one page.
        lo, hi = (ph._parse(t) for t in re.search(r"merged:(\S+)\.\.(\S+)", variables["q"]).group(1, 2))
        nodes = [n for n in self.merged if lo <= ph._parse(n["mergedAt"]) <= hi]
        return {"search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": False}, "nodes": nodes}}

    def call(self, method, path, payload=None, accept=None):
        assert method == "GET" and path == "/repos/o/r/git/blobs/blob1", (method, path)
        return json.dumps(self.stored).encode()

    def json(self, path):
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": self.runs.get(re.search(r"head_sha=(\w+)", path).group(1), [])}
        if "/actions/runs?event=" in path:
            # Pages of per_page runs, in the order they were added.
            runs = self.runs.get(re.search(r"event=(\w+)", path).group(1), [])
            per = int(re.search(r"per_page=(\d+)", path).group(1))
            page = int((re.search(r"[?&]page=(\d+)", path) or [None, "1"])[1])
            return {"workflow_runs": runs[(page - 1) * per : page * per]}
        run = int(re.search(r"runs/(\d+)/", path).group(1))
        return {"artifacts": [{"name": f"codeboarding-review-{run}-1", "archive_download_url": str(run)}]}

    def download(self, url):
        return self.archives[int(url)]


class _Run(unittest.TestCase):
    def env(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.findings_file, self.output = Path(tmp.name, "findings.json"), Path(tmp.name, "output")
        self.output.write_text("", encoding="utf-8")
        return {**ENV, "FINDINGS_FILE": str(self.findings_file), "GITHUB_OUTPUT": str(self.output)}

    def run_update(self, gh, now=NOW):
        ph.update(gh, self.env(), now)
        return json.loads(self.findings_file.read_text(encoding="utf-8"))

    def handed_over(self):
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())


class FindingsTests(_Run):
    def test_every_warning_and_risk_of_a_merged_review_is_listed_with_its_pull_request(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1)
        out = self.run_update(gh)
        self.assertEqual(out["schema"], 2)
        self.assertEqual(
            out["findings"][1],
            {
                "id": "o/r#41:charge-twice",
                "pr": 41,
                "prTitle": "Change 41",
                "prUrl": "https://github.com/o/r/pull/41",
                "mergedAt": "2026-11-06T00:00:00Z",
                "headSha": "head41",
                "author": "dev",
                "kind": "risk",
                "category": "product",
                "title": "Charges twice",
                "description": "Why.",
                "check": "Is a retry idempotent?",
            },
        )
        self.assertEqual([f["kind"] for f in out["findings"]], ["warning", "risk"])
        self.assertNotIn("priority", json.dumps(out))
        self.assertEqual(
            self.handed_over(), {"findings_file": str(self.findings_file), "findings_base": "", "findings_base_at": ""}
        )

    def test_only_a_checked_review_of_the_merged_head_counts(self):
        for status, head in (("unchecked", None), ("ok", "headOLD")):
            with self.subTest(status=status, head=head):
                gh = FakeGitHub()
                gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
                gh.add_review(41, 1, status=status, head=head)
                out = self.run_update(gh)
                self.assertEqual(out["findings"], [])
                self.assertEqual(out["merged"][0]["reviewed"], False)

    def test_the_last_list_is_kept_and_an_unread_merge_is_read_again(self):
        stored = {
            "schema": 2,
            "mergedThrough": "2026-11-05T00:00:00Z",
            "merged": [
                {
                    "number": 40,
                    "title": "Change 40",
                    "url": "u",
                    "mergedAt": "2026-11-05T00:00:00Z",
                    "headSha": "head40",
                    "reviewed": False,
                }
            ],
            "findings": [
                {"id": "o/r#39:old", "pr": 39, "kind": "warning", "title": "Old", "mergedAt": "2026-11-01T00:00:00Z"}
            ],
        }
        gh = FakeGitHub(stored)
        gh.add_review(40, 2, findings=FINDINGS[:1])
        out = self.run_update(gh)
        self.assertEqual({f["id"] for f in out["findings"]}, {"o/r#39:old", "o/r#40:charge-twice"})
        self.assertEqual(self.handed_over()["findings_base"], "blob1")
        # A later run starts from the last merge read, less the overlap, not from scratch.
        self.assertIn("base:main", gh.queries[-1]["q"])

    def test_a_sustained_backlog_larger_than_one_run_is_worked_through_oldest_first(self):
        # Five merges listed per run, twelve waiting, and two more merging before every run.
        gh = FakeGitHub()
        stamp = lambda h: ph._iso(NOW - timedelta(days=10) + timedelta(hours=h))  # noqa: E731
        gh.merged = [pr_node(n, stamp(n)) for n in range(1, 13)]
        seen, now = set(), NOW
        with mock.patch.object(ph, "MAX_SCANNED", 5):
            for run in range(8):
                gh.merged += [pr_node(100 + 2 * run + k, ph._iso(now - timedelta(minutes=30 - k))) for k in range(2)]
                out = self.run_update(gh, now)
                listed = {m["number"] for m in out["merged"]}
                self.assertTrue(seen <= listed, "nothing listed is dropped again")
                seen = listed
                gh.stored = out
                now += timedelta(hours=1)
        self.assertEqual(seen, {n["number"] for n in gh.merged}, "every merge is listed in the end")
        self.assertGreaterEqual(ph._parse(gh.stored["mergedThrough"]), now - timedelta(hours=2))

    def test_a_burst_of_merges_larger_than_one_run_is_listed_with_no_new_merges(self):
        # Twelve merges in half an hour and five listed per run: the overlap re-read after a cut-short scan
        # must not take every later run's budget.
        gh = FakeGitHub()
        gh.merged = [pr_node(n, ph._iso(NOW - timedelta(days=2, minutes=60 - 2 * n))) for n in range(1, 13)]
        now = NOW
        with mock.patch.object(ph, "MAX_SCANNED", 5):
            for _ in range(6):
                gh.stored = self.run_update(gh, now)
                now += timedelta(hours=1)
        self.assertEqual({m["number"] for m in gh.stored["merged"]}, set(range(1, 13)))
        self.assertEqual(gh.stored["mergedThrough"], gh.merged[-1]["mergedAt"])

    def test_a_merge_the_last_search_did_not_show_yet_is_listed_later(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-07T11:00:00Z")]
        gh.stored = self.run_update(gh)
        # #40 merged before #41 but reached the search index only after the last run.
        gh.merged.append(pr_node(40, "2026-11-07T10:30:00Z"))
        out = self.run_update(gh, NOW + timedelta(hours=1))
        self.assertEqual({m["number"] for m in out["merged"]}, {40, 41})

    def test_every_changed_list_is_later_than_the_one_it_replaces(self):
        # Two syncs within one second, or a clock behind the last list: a changed list's updatedAt still
        # differs, so a sync never takes another sync's list for a decision.
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1, findings=FINDINGS[:1])
        first = self.run_update(gh)
        gh.stored = first
        gh.merged.append(pr_node(42, "2026-11-07T11:30:00Z"))
        gh.add_review(42, 2, findings=FINDINGS[1:])
        second = self.run_update(gh, NOW + timedelta(milliseconds=500))
        third_gh = FakeGitHub({**second, "merged": second["merged"][:1]})
        third_gh.merged, third_gh.runs, third_gh.archives = gh.merged, gh.runs, gh.archives
        third = self.run_update(third_gh, NOW)  # the clock is behind the list it read
        self.assertNotEqual(first["findings"], second["findings"])
        self.assertLess(ph._parse(first["updatedAt"]), ph._parse(second["updatedAt"]))
        self.assertLess(ph._parse(second["updatedAt"]), ph._parse(third["updatedAt"]))

    def test_a_review_artifact_made_before_the_rename_is_read(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1, file="warnings.json")
        self.assertEqual(len(self.run_update(gh)["findings"]), 2)

    def test_a_command_review_counts_whatever_its_run_is_named(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(3, "2026-11-06T00:00:00Z")]
        gh.add_review(3, 1, event="issue_comment", title="Review PR #3")  # a workflow's own run-name
        out = self.run_update(gh)
        self.assertEqual(len(out["findings"]), 2)

    def test_a_command_review_behind_a_page_of_other_runs_counts(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        for n in range(101):  # newer /codeboarding runs on other pull requests, listed first
            gh.add_review(500 + n, 1000 + n, event="issue_comment", at="2026-11-05T12:00:00Z")
        gh.add_review(41, 1, event="issue_comment")
        out = self.run_update(gh)
        self.assertEqual(len(out["findings"]), 2)

    def test_a_command_review_counts_after_the_pull_request_was_renamed(self):
        gh = FakeGitHub()
        renamed = pr_node(41, "2026-11-06T00:00:00Z")
        renamed["title"] = "Renamed before merge"
        renamed["timelineItems"] = {"nodes": [{"previousTitle": "Change 41"}]}
        gh.merged = [renamed]
        gh.add_review(41, 1, event="issue_comment")  # the run is named "Change 41"
        out = self.run_update(gh)
        self.assertEqual(len(out["findings"]), 2)
        self.assertEqual(out["merged"][0]["titles"], ["Change 41"])

    def test_the_newest_review_of_the_merged_head_wins_across_triggers(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1, findings=FINDINGS[:1], at="2026-11-05T00:00:00Z")
        gh.add_review(41, 2, findings=FINDINGS[1:], event="issue_comment", at="2026-11-05T12:00:00Z")
        out = self.run_update(gh)
        self.assertEqual([f["id"] for f in out["findings"]], ["o/r#41:new-owner"])

    def test_a_decision_saved_on_a_finding_survives_later_merges_and_rereads(self):
        decision = {"action": "discarded", "by": "ivan", "at": "2026-11-06T10:00:00Z"}
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1)
        first = self.run_update(gh)
        # The webview saves the decision on the finding in the list on the branch.
        for f in first["findings"]:
            if f["id"] == "o/r#41:charge-twice":
                f["decision"] = decision
        # A later merge, and #41 read again as though its review had not been read.
        first["merged"][0]["reviewed"] = False
        gh.stored = first
        gh.merged = [pr_node(42, "2026-11-07T11:30:00Z")]
        gh.add_review(42, 2, findings=FINDINGS[1:])
        second = self.run_update(gh)
        by_id = {f["id"]: f for f in second["findings"]}
        self.assertEqual(set(by_id), {"o/r#41:charge-twice", "o/r#41:new-owner", "o/r#42:new-owner"})
        self.assertEqual(by_id["o/r#41:charge-twice"]["decision"], decision)
        self.assertNotIn("decision", by_id["o/r#41:new-owner"])

    def test_a_replayed_run_lists_each_finding_once(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        gh.add_review(41, 1)
        first = self.run_update(gh)
        gh.stored = first
        second = self.run_update(gh, NOW + timedelta(hours=1))
        # Byte for byte, so the replay adds no baseline commit: the unchanged list keeps its time.
        self.assertEqual(self.findings_file.read_text(encoding="utf-8"), json.dumps(first, separators=(",", ":")))
        self.assertEqual(second["findings"], first["findings"])

    def test_a_review_refreshed_by_a_codeboarding_comment_counts(self):
        for event in ph.COMMAND_EVENTS:
            with self.subTest(event=event):
                gh = FakeGitHub()
                gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
                gh.add_review(41, 1, event=event)
                out = self.run_update(gh)
                self.assertEqual({f["id"] for f in out["findings"]}, {"o/r#41:charge-twice", "o/r#41:new-owner"})

    def test_reviews_that_never_turn_up_do_not_keep_older_merges_unread(self):
        unread = [
            {
                "number": n,
                "title": f"Change {n}",
                "url": "u",
                "mergedAt": f"2026-11-06T{n:02d}:00:00Z",
                "headSha": f"head{n}",
                "reviewed": False,
            }
            for n in range(1, ph.MAX_RETRIES + 2)
        ]
        gh = FakeGitHub({"schema": 2, "mergedThrough": "2026-11-06T23:00:00Z", "merged": unread, "findings": []})
        gh.add_review(1, 1)  # the oldest merge's review is there; the newer ones never get one
        first = self.run_update(gh)
        self.assertEqual(first["findings"], [])
        gh.stored = first
        second = self.run_update(gh)
        self.assertEqual({f["pr"] for f in second["findings"]}, {1})
        # A merge stops being retried after MAX_TRIES runs, so the list stops changing.
        for _ in range(ph.MAX_TRIES):
            gh.stored = self.run_update(gh)
        self.assertEqual(self.run_update(gh), gh.stored)

    def test_a_failed_update_hands_over_nothing(self):
        gh = FakeGitHub()
        env = self.env()
        with (
            mock.patch.object(ph, "GitHub", return_value=gh),
            mock.patch.object(gh, "graphql", side_effect=RuntimeError("down")),
            mock.patch("builtins.print") as out,
        ):
            self.assertEqual(ph.main(env), 0)
        self.assertTrue(out.call_args.args[0].startswith("::warning::Updating the Briefing failed"))
        self.assertEqual((self.findings_file.exists(), self.handed_over()), (False, {"findings_failure": "failed"}))

    def test_a_review_read_error_still_hands_over_the_ledger(self):
        gh = FakeGitHub()
        gh.merged = [pr_node(41, "2026-11-06T00:00:00Z")]
        with mock.patch.object(gh, "json", side_effect=RuntimeError("private detail")):
            self.run_update(gh)
        self.assertEqual(self.handed_over()["findings_failure"], "review_read_failed")
        self.assertEqual(self.handed_over()["findings_file"], str(self.findings_file))

    def test_a_missing_permission_keeps_the_saved_list_and_says_which(self):
        stored = {
            "schema": 2,
            "merged": [],
            "findings": [{"id": "o/r#39:old", "pr": 39, "kind": "warning", "title": "Old"}],
        }
        denied_runs = HTTPError("https://api.test/repos/o/r/actions/runs?head_sha=head41", 403, "Forbidden", {}, None)
        denied_prs = ph.GraphQLError([{"message": "Resource not accessible by integration"}])
        for denied, permission in ((denied_runs, "actions: read"), (denied_prs, "pull-requests: read")):
            with self.subTest(permission=permission):
                gh = FakeGitHub(stored)
                # main() reads the clock, so the merge is a recent one.
                gh.merged = [pr_node(41, ph._iso(datetime.now(timezone.utc) - timedelta(days=1)))]
                env = self.env()
                if permission == "actions: read":
                    patch = mock.patch.object(gh, "json", side_effect=denied)
                else:
                    real = gh.graphql
                    patch = mock.patch.object(
                        gh,
                        "graphql",
                        side_effect=lambda q, v: (
                            real(q, v) if q is ph.LEDGER_REF_QUERY else (_ for _ in ()).throw(denied)
                        ),
                    )
                with mock.patch.object(ph, "GitHub", return_value=gh), patch, mock.patch("builtins.print") as out:
                    self.assertEqual(ph.main(env), 0)
                said = out.call_args.args[0]
                self.assertTrue(said.startswith("::warning::The Briefing was not updated"), said)
                self.assertIn(permission, said)
                self.assertIn("pull-requests: read", said)
                # Nothing handed over, so Deliver baseline keeps the list already on the branch.
                self.assertFalse(self.findings_file.exists())
                self.assertEqual(self.handed_over(), {"findings_failure": "missing_permission"})

    def test_in_place_reads_the_synced_branch_and_hands_over_its_history(self):
        gh = FakeGitHub()
        env = {**self.env(), "ANALYSIS_BRANCH": "", "BRANCH": "release/next"}
        with mock.patch.object(ph, "GitHub", return_value=gh), mock.patch("builtins.print") as out:
            self.assertEqual(ph.main(env), 0)
        self.assertIn("release/next", out.call_args.args[0])
        self.assertEqual(gh.queries[0]["ref"], "refs/heads/release/next")
        self.assertEqual(self.handed_over()["findings_file"], str(self.findings_file))

    def test_no_older_branch_is_read(self):
        gh = FakeGitHub()
        self.run_update(gh)
        self.assertEqual(gh.queries[0]["ref"], "refs/heads/codeboarding/baseline")


class WiringTests(unittest.TestCase):
    ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")

    def test_on_unless_false_runs_before_delivery_and_never_fails_the_run(self):
        start = self.ACTION.index("    - name: Update findings history\n")
        step = self.ACTION[start : self.ACTION.index("\n\n", start)]
        for wired in (
            "steps.guard.outputs.mode == 'sync'",
            "inputs.problem_history != 'false'",
            "ANALYSIS_BRANCH: ${{ steps.guard.outputs.analysis_branch }}",
            "continue-on-error: true",
        ):
            self.assertIn(wired, step)
        start = self.ACTION.index("  problem_history:\n")
        self.assertIn("default: 'true'", self.ACTION[start : self.ACTION.index("\n  github_token:", start)])
        order = [self.ACTION.index(f"- name: {n}\n") for n in ("Update findings history", "Deliver baseline")]
        self.assertEqual(order, sorted(order))


if __name__ == "__main__":
    unittest.main()
