"""Problem history: the facts a sync run collects, the request it sends, and the ledger commit it makes."""

import importlib.util
import io
import json
import lzma
import random
import re
import sys
import threading
import unittest
import zipfile
from contextlib import nullcontext
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("problem_history", ROOT / "scripts" / "problem_history.py")
problem_history = ph = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = problem_history
_SPEC.loader.exec_module(problem_history)

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
ENV = {
    "REPOSITORY": "o/r",
    "BRANCH": "main",
    "PUSH_SHA": "abc1234def",
    "PUSH_BEFORE": "0001112223",
    "CLOSED_FUNCTIONS_URL": "https://svc.test/",
    "GITHUB_TOKEN": "t",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.test/token",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc",
}
REVIEW = {
    "repo": "o/r",
    "pr": 41,
    "headSha": "head41",
    "status": "ok",
    "issues": [],
    "findings": [{"id": "charge-twice", "kind": "risk", "anchors": []}],
}


def ledger(**fields):
    return {"schema": 1, "repo": "o/r", **fields}


def numbers(items):
    return [i["number"] for i in items]


def _http_error(code, message=None):
    body = json.dumps({"message": message}).encode() if message else b""
    return HTTPError("https://api.test", code, "error", {}, io.BytesIO(body))


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, value in files.items():
            z.writestr(name, value if isinstance(value, str) else json.dumps(value))
    return buf.getvalue()


def issue_node(number, state="OPEN", updated="2026-11-07T10:00:00Z", closed=None, **extra):
    return {
        "number": number,
        "title": f"Issue {number} crashes",
        "body": "It breaks when saving.",
        "url": f"https://github.com/o/r/issues/{number}",
        "state": state,
        "createdAt": "2026-10-01T00:00:00Z",
        "closedAt": closed,
        "updatedAt": updated,
        "authorAssociation": "NONE",
        "author": {"__typename": "User", "login": "reporter"},
        "repository": {"nameWithOwner": "o/r"},
        "labels": {"nodes": []},
        "assignees": {"nodes": []},
        "timelineItems": {"nodes": []},
        **extra,
    }


def closed_node(number, closed="2026-10-20T00:00:00Z", **extra):
    return issue_node(number, "CLOSED", closed=closed, **extra)


def pr_node(number, merged, updated=None, paths=("a.py",), approvers=(), more=False):
    return {
        "number": number,
        "title": f"Fix {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "mergedAt": merged,
        "updatedAt": updated or merged,
        "headRefOid": f"head{number}",
        "author": {"login": "dev"},
        "reviews": {"nodes": [{"author": {"login": a}} for a in approvers]},
        "files": {"pageInfo": {"hasNextPage": more, "endCursor": "0"}, "nodes": [{"path": p} for p in paths]},
    }


def review_run(run, name="CodeBoarding", head_repo="o/r", **extra):
    return {
        "id": run,
        "name": name,
        "event": "pull_request",
        "run_attempt": 1,
        "head_repository": {"full_name": head_repo},
        **extra,
    }


def _page(pages, cursor):
    i = int(cursor or 0)
    nodes = pages[i] if i < len(pages) else []
    return {"pageInfo": {"hasNextPage": i + 1 < len(pages), "endCursor": str(i + 1)}, "nodes": nodes}


class FakeGitHub(problem_history.GitHub):
    """The ledger branch, issues, pull requests, runs and artifacts of one repository, in memory."""

    def __init__(self, head=None, stored=None):
        self.api, self.graphql_url, self.token = "https://api.test", "https://api.test/graphql", "t"
        self.head = head
        self.ledgers = {head: stored} if head and stored is not None else {}
        self.issue_pages, self.merged_pages, self.file_pages = {}, [], {}
        self.open_pages, self.oldest_open, self.by_number = [], None, {}
        self.runs, self.artifacts, self.archives, self.downloads, self.listed = {}, {}, {}, [], []
        self.graphql_calls, self.writes, self.commits = [], [], {}
        self.updates = 1 if head else 0  # commits on the ledger branch
        self.races = []  # (head, ledger) another run writes just before our next ref update
        self.refusal = None  # the message of a 422 every ref update gets, like a ruleset's

    def add_review(self, pr, run, review=REVIEW, **artifact):
        """A successful CodeBoarding run on head{pr} whose review artifact's warnings.json holds `review`."""
        self.runs.setdefault(f"head{pr}", []).append(review_run(run))
        url = f"zip{run}"
        self.artifacts[run] = [{"name": f"codeboarding-review-{run}-1", "archive_download_url": url, **artifact}]
        warnings = {**review, "pr": pr, "headSha": f"head{pr}"}
        self.archives[url] = _zip({"metadata.json": {"pr_number": str(pr)}, "warnings.json": warnings})

    def calls(self, needle):
        """The variables of every GraphQL request whose query contains `needle`."""
        return [v for q, v in self.graphql_calls if needle in q]

    def graphql(self, query, variables):
        self.graphql_calls.append((query, variables))
        if query is ph.LEDGER_REF_QUERY:
            target = {"oid": self.head, "history": {"totalCount": self.updates}}
            return {"repository": {"ref": {"target": target} if self.head else None}}
        if query is ph.OPEN_NUMBERS_QUERY:
            return {"repository": {"issues": _page(self.open_pages, variables["c"])}}
        if query is ph.OLDEST_OPEN_QUERY:
            return {"repository": {"issues": {"nodes": [{"updatedAt": self.oldest_open}]}}}
        asked = {f"a{k[1:]}": v for k, v in variables.items() if re.fullmatch(r"n\d+", k)}
        if "issue(number:" in query:
            return {"repository": {k: self.by_number.get(n) for k, n in asked.items()}}
        if "a0: pullRequest(number:$n0){ headRefOid }" in query:
            return {"repository": {k: {"headRefOid": f"head{n}"} for k, n in asked.items()}}
        if "issues(" in query:
            key = (tuple(variables["states"]) if variables["states"] else None, variables["dir"])
            return {"repository": {"issues": _page(self.issue_pages.get(key, []), variables["c"])}}
        if "pullRequests(" in query:
            return {"repository": {"pullRequests": _page(self.merged_pages, variables["c"])}}
        return {"repository": {"pullRequest": {"files": _page(self.file_pages[variables["n"]], variables["c"])}}}

    def download(self, url):
        self.downloads.append(url)
        return self.archives[url]

    def call(self, method, path, payload=None, accept="application/vnd.github+json"):
        return json.dumps(self._route(method, path, payload)).encode()

    def _route(self, method, path, payload):
        if method == "GET" and "/contents/problems.json?ref=" in path:
            ref = path.split("ref=")[1]
            if ref not in self.ledgers:
                raise _http_error(404)
            return self.ledgers[ref]
        if method == "GET" and "/actions/runs?head_sha=" in path:
            self.listed.append(path)
            runs = self.runs.get(re.search(r"head_sha=(\w+)", path).group(1), [])
            return {
                "workflow_runs": [r for r in runs if "event=pull_request&" not in path or r["event"] == "pull_request"]
            }
        if method == "GET" and "/artifacts?name=" in path:
            return {"artifacts": self.artifacts.get(int(re.search(r"runs/(\d+)/", path).group(1)), [])}
        self.writes.append((method, path, payload))
        if path.endswith("/git/blobs"):
            return {"sha": "blob1"}
        if path.endswith("/git/trees"):
            return {"sha": "tree1"}
        if path.endswith("/git/commits"):
            sha = f"commit{len(self.commits) + 1}"
            self.commits[sha] = payload
            return {"sha": sha}
        if self.races:
            self.head, raced = self.races.pop(0)
            self.ledgers[self.head] = raced
            self.updates += 1
        if self.refusal:
            raise _http_error(422, self.refusal)
        if method == "PATCH" and path.endswith("/git/refs/heads/codeboarding/briefing"):
            if self.commits[payload["sha"]]["parents"] != [self.head] or payload["force"]:
                raise _http_error(422, "Update is not a fast forward")
        elif method == "POST" and path.endswith("/git/refs"):
            if self.head is not None:
                raise _http_error(422, "Reference already exists")
        else:
            raise AssertionError(f"unexpected {method} {path}")
        self.head = payload["sha"]
        self.updates += 1
        self.ledgers[self.head] = json.loads(self.writes[-4][2]["content"])
        return {}


def _patched(**names):
    return mock.patch.multiple(problem_history, **names) if names else nullcontext()


def _service(seen, problems=3):
    def post(url, data, headers, timeout=None):
        body = json.loads(lzma.decompress(data))
        seen.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        merged = (body["ledger"] or {}).get("merged", []) + body["merged"]
        answer = {"schema": 1, "repo": body["repo"], "merged": merged, "problems": [{}] * problems}
        return {"ledger": answer, "summary": {"problems": problems, "open": 2, "added": 1}}

    return post


class _Patched(unittest.TestCase):
    """The service and its credentials faked; `seen` holds every request sent."""

    def setUp(self):
        self.seen = []
        for name, kwargs in (("_post", {"side_effect": _service(self.seen)}), ("_bearer", {"return_value": {}})):
            patch = mock.patch.object(problem_history, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    @property
    def body(self):
        return self.seen[0]["body"]

    def run_update(self, gh, **caps):
        with mock.patch("builtins.print"), _patched(**caps):
            return problem_history.update(gh, dict(ENV), NOW)

    def run_main(self, gh):
        with mock.patch.object(problem_history, "GitHub", return_value=gh), mock.patch("builtins.print") as out:
            self.assertEqual(problem_history.main(dict(ENV)), 0)
        return out.call_args.args[0]


class RequestTests(_Patched):
    def test_first_run_reads_open_issues_recent_closed_and_56_days_of_merges(self):
        gh = FakeGitHub()
        gh.issue_pages[(("OPEN",), "DESC")] = [[issue_node(1)], [issue_node(2)]]
        gh.issue_pages[(("CLOSED",), "DESC")] = [
            [closed_node(3), closed_node(4, closed="2026-07-01T00:00:00Z", updated="2026-10-01T00:00:00Z")]
        ]
        gh.merged_pages = [
            [
                pr_node(41, "2026-11-06T00:00:00Z", approvers=("ana", "ana", "bo")),
                pr_node(40, "2026-08-01T00:00:00Z", updated="2026-11-05T00:00:00Z"),
                pr_node(39, "2026-07-01T00:00:00Z"),
            ]
        ]
        self.run_update(gh)

        self.assertEqual(self.seen[0]["url"], "https://svc.test/v1/briefing")
        self.assertEqual(
            {k: self.body[k] for k in ("version", "repo", "now", "branch", "push", "ledger", "issuesThrough")},
            {
                "version": 1,
                "repo": "o/r",
                "now": "2026-11-07T12:00:00Z",
                "branch": "main",
                "push": {"sha": "abc1234def", "before": "0001112223"},
                "ledger": None,
                "issuesThrough": "2026-11-07T12:00:00Z",
            },
        )
        self.assertEqual(numbers(self.body["issues"]), [1, 2, 3])
        closed_pass = [v["since"] for v in gh.calls(ph.ISSUES_QUERY) if v["states"] == ["CLOSED"]]
        self.assertEqual(closed_pass, ["2026-08-09T12:00:00Z"])
        self.assertEqual(
            self.body["merged"],
            [
                {
                    "number": 41,
                    "title": "Fix 41",
                    "url": "https://github.com/o/r/pull/41",
                    "author": "dev",
                    "mergedAt": "2026-11-06T00:00:00Z",
                    "approvers": ["ana", "bo"],
                    "paths": ["a.py"],
                }
            ],
        )
        self.assertEqual(self.body["findings"], {})

    def test_later_run_reads_since_the_ledger_with_overlap(self):
        stored = ledger(
            issuesThrough="2026-11-07T09:00:00Z",
            updatedAt="2026-11-07T09:00:00Z",
            through={"sha": "s", "mergedAt": "2026-11-07T08:30:00Z"},
            merged=[{"number": 50, "mergedAt": "2026-11-07T08:30:00Z"}],
        )
        gh = FakeGitHub("h1", stored)
        gh.issue_pages[(None, "ASC")] = [[issue_node(9, updated="2026-11-07T11:00:00Z")]]
        gh.merged_pages = [
            [
                pr_node(51, "2026-11-07T11:50:00Z"),
                pr_node(50, "2026-11-07T08:30:00Z"),
                pr_node(49, "2026-11-07T07:00:00Z", updated="2026-11-07T07:20:00Z"),
                pr_node(48, "2026-11-07T06:00:00Z"),
            ]
        ]
        self.run_update(gh)

        self.assertEqual(
            [(v["states"], v["since"]) for v in gh.calls(ph.ISSUES_QUERY)], [(None, "2026-11-07T08:55:00Z")]
        )
        self.assertEqual(self.body["ledger"], stored)
        self.assertEqual(numbers(self.body["issues"]), [9])
        self.assertEqual(self.body["issuesThrough"], "2026-11-07T12:00:00Z")
        # An hour of overlap re-reads #50; #49 merged earlier and the list stops at it.
        self.assertEqual(numbers(self.body["merged"]), [51, 50])

    def test_findings_only_for_merges_the_ledger_has_not_folded_in(self):
        stored = ledger(
            issuesThrough="2026-11-07T11:00:00Z",
            merged=[{"number": 50, "warningsRead": True}],
            through={"mergedAt": "2026-11-07T11:00:00Z"},
        )
        gh = FakeGitHub("h1", stored)
        gh.merged_pages = [[pr_node(51, "2026-11-07T11:50:00Z"), pr_node(50, "2026-11-07T11:00:00Z")]]
        gh.add_review(50, 50)
        gh.add_review(51, 51)
        self.run_update(gh)
        self.assertEqual(list(self.body["findings"]), ["51"])

    def test_capped_later_run_records_where_it_stopped(self):
        gh = FakeGitHub("h1", ledger(issuesThrough="2026-11-01T00:00:00Z"))
        gh.issue_pages[(None, "ASC")] = [
            [issue_node(1, updated="2026-11-02T00:00:00Z"), issue_node(2, updated="2026-11-03T00:00:00Z")],
            [issue_node(3, updated="2026-11-04T00:00:00Z")],
        ]
        notice = self.run_update(gh, MAX_ISSUES=2)
        self.assertEqual(numbers(self.body["issues"]), [1, 2])
        self.assertEqual(self.body["issuesThrough"], "2026-11-03T00:00:00Z")
        self.assertIn("first 2 issues", notice)

    def test_a_bulk_edit_past_the_cap_does_not_stall_later_runs(self):
        # 1500 issues edited within two minutes, then 50 ordinary updates days later.
        bulk = [issue_node(n, updated=f"2026-11-01T10:0{n // 750}:00Z") for n in range(1500)]
        later = [issue_node(2000 + n, updated=f"2026-11-05T{10 + n % 10}:00:00Z") for n in range(50)]
        rows = sorted(bulk + later, key=lambda i: (i["updatedAt"], i["number"]))
        through, runs = "2026-11-01T09:59:00Z", []
        for _ in range(4):
            gh = FakeGitHub()
            since = ph._parse(through) - ph.ISSUE_OVERLAP
            window = [i for i in rows if ph._parse(i["updatedAt"]) >= since]
            gh.issue_pages[(None, "ASC")] = [window[k : k + 50] for k in range(0, len(window), 50)]
            issues, through, _ = ph.collect_issues(gh, "o/r", ledger(issuesThrough=through), NOW)
            runs.append(sum(i["number"] >= 2000 for i in issues))
        self.assertEqual(runs, [0, 0, 50, 0])
        self.assertEqual(through, "2026-11-07T12:00:00Z")

    def test_past_the_merged_cap_the_oldest_are_sent_so_the_next_run_reads_the_rest(self):
        gh = FakeGitHub()
        # Newest update first, as the query orders them; #7 was merged first but updated last.
        merged = [pr_node(n, f"2026-11-0{n}T00:00:00Z") for n in (6, 5, 4, 3, 2)]
        gh.merged_pages = [[pr_node(7, "2026-11-01T00:00:00Z", updated="2026-11-07T00:00:00Z"), *merged]]
        notice = self.run_update(gh, MAX_MERGED=3)
        self.assertEqual(numbers(self.body["merged"]), [7, 3, 2])
        self.assertIn("read the 3 oldest of 6 merged pull requests", notice)
        self.assertEqual(ph._newest_pr(self.body["merged"]), 3)

    def test_changed_paths_page_and_stop_at_the_cap(self):
        gh = FakeGitHub()
        gh.merged_pages = [[pr_node(41, "2026-11-06T00:00:00Z", paths=[f"a{i}" for i in range(100)], more=True)]]
        gh.file_pages[41] = [[{"path": f"{p}{i}"} for i in range(100)] for p in "bcd"] + [[{"path": "never"}]]
        self.run_update(gh)
        paths = self.body["merged"][0]["paths"]
        self.assertEqual((len(paths), paths[0], paths[-1]), (300, "a0", "c99"))
        self.assertEqual([v["c"] for v in gh.calls(ph.FILES_QUERY)], ["0", "1"])

    def test_every_body_is_cut_to_2000_characters_and_an_oversized_request_is_refused(self):
        gh = FakeGitHub()
        gh.issue_pages[(("OPEN",), "DESC")] = [[issue_node(1, body="x" * 5000), issue_node(2)]]
        self.run_update(gh)
        self.assertEqual([i["body"] for i in self.body["issues"]], ["x" * 2000, "It breaks when saving."])
        with mock.patch.dict(ph._encode.__globals__, {"MAX_COMPRESSED_BYTES": 10}):
            with self.assertRaisesRegex(problem_history.Skip, "its request is .* compressed"):
                problem_history.pack({"issues": []})
        with mock.patch.object(ph, "MAX_BRIEFING_JSON_BYTES", 10):
            with self.assertRaisesRegex(problem_history.Skip, "its request is .* of JSON"):
                problem_history.pack({"issues": []})

    def test_a_cut_counts_utf16_units_and_never_splits_a_surrogate_pair(self):
        smile = "\U0001f600"  # two UTF-16 code units
        for text, want in (
            ("a" * 1999 + smile, "a" * 1999),
            ("a" * 1998 + smile + "b", "a" * 1998 + smile),
            (smile * 1500, smile * 1000),
            ("x\ud83dy", "xy"),
        ):
            self.assertEqual(problem_history.cut(text), want)

    def test_limits_stay_under_the_service_caps_and_inside_the_step(self):
        self.assertLessEqual(max(ph.MAX_FIRST_OPEN + ph.MAX_FIRST_CLOSED, ph.MAX_ISSUES + ph.MAX_RELINKED), 3000)
        self.assertLessEqual(ph.MAX_MERGED, 1000)
        self.assertLessEqual(ph.MAX_ARTIFACTS + ph.MAX_FINDINGS_RETRIES, 200)
        self.run_update(FakeGitHub())
        self.assertEqual(self.seen[0]["timeout"], 300)
        self.assertLess(ph.SERVICE_TIMEOUT, ph.STEP_LIMIT_SECONDS)


class OpenIssuesTests(_Patched):
    def test_every_open_number_is_sent_as_complete(self):
        gh = FakeGitHub()
        gh.open_pages = [[{"number": n} for n in range(1, 101)], [{"number": 205}]]
        self.run_update(gh)
        self.assertEqual(self.body["openIssues"], {"numbers": [*range(1, 101), 205], "complete": True})
        self.assertEqual([v["c"] for v in gh.calls(ph.OPEN_NUMBERS_QUERY)], [None, "1"])
        self.assertIn("first:100", ph.OPEN_NUMBERS_QUERY)
        self.assertIn("nodes{ number }", ph.OPEN_NUMBERS_QUERY)

    def test_5000_is_complete_and_past_it_the_list_is_incomplete(self):
        for pages, complete in ((50, True), (51, False)):
            with self.subTest(pages=pages):
                self.seen.clear()
                gh = FakeGitHub()
                gh.open_pages = [[{"number": p * 100 + k} for k in range(100)] for p in range(pages)]
                notice = self.run_update(gh)
                sent = self.body["openIssues"]
                self.assertEqual((sent["complete"], len(sent["numbers"])), (complete, 5000 if complete else 0))
                self.assertEqual(len(gh.calls(ph.OPEN_NUMBERS_QUERY)), 50)
                self.assertEqual("over 5000 open issues" in notice, not complete)

    def test_a_capped_issue_read_or_a_retry_lets_the_service_drop_nothing(self):
        gh = FakeGitHub("h1", ledger(issuesThrough="2026-11-01T00:00:00Z"))
        gh.open_pages = [[{"number": 1}]]
        gh.issue_pages[(None, "ASC")] = [[issue_node(1), issue_node(2)]]
        self.run_update(gh, MAX_ISSUES=1)
        self.assertEqual(self.body["openIssues"]["complete"], False)

        self.seen.clear()
        gh = FakeGitHub("h1", ledger(merged=[]))
        gh.open_pages = [[{"number": 1}]]
        gh.races.append(("h2", ledger(merged=[])))
        self.run_update(gh)
        self.assertEqual([s["body"]["openIssues"]["complete"] for s in self.seen], [True, False])

    def test_the_list_is_read_by_the_first_update_of_each_day(self):
        for updated, read in (
            (None, True),
            ("2026-11-06T23:59:00Z", True),
            ("2026-11-07T00:01:00Z", False),
            ("2026-11-07T13:00:00+02:00", False),
        ):
            with self.subTest(updated=updated):
                self.seen.clear()
                gh = FakeGitHub("h1", ledger(updatedAt=updated) if updated else ledger())
                gh.open_pages = [[{"number": 1}]]
                self.run_update(gh)
                self.assertEqual(len(gh.calls(ph.OPEN_NUMBERS_QUERY)), int(read))
                self.assertEqual(self.body["openIssues"]["complete"], read)

    def test_an_unreadable_list_is_a_note(self):
        with mock.patch.object(problem_history, "open_issue_numbers", side_effect=RuntimeError("boom")):
            notice = self.run_update(FakeGitHub())
        self.assertEqual(self.body["openIssues"], {"numbers": [], "complete": False})
        self.assertIn("open issues not listed (RuntimeError: boom)", notice)


class FirstRunCapTests(_Patched):
    def test_each_pass_has_its_own_cap_and_never_claims_what_it_skipped(self):
        for open_cap, closed_cap, read, through, note in (
            # A cut open pass stops at the oldest open issue's update.
            (2, 3, [1, 2, 11, 12, 13], "2025-01-01T00:00:00Z", "first 2 open issues"),
            # A cut closed pass stops at the start of its 90 days.
            (3, 1, [1, 2, 3, 11], "2026-08-09T12:00:00Z", "first 1 recently closed issues"),
            (3, 3, [1, 2, 3, 11, 12, 13], "2026-11-07T12:00:00Z", None),
        ):
            with self.subTest(open_cap=open_cap, closed_cap=closed_cap):
                self.seen.clear()
                gh = FakeGitHub()
                gh.oldest_open = "2025-01-01T00:00:00Z"
                gh.issue_pages[(("OPEN",), "DESC")] = [[issue_node(1), issue_node(2), issue_node(3)]]
                gh.issue_pages[(("CLOSED",), "DESC")] = [[closed_node(n) for n in (11, 12, 13)]]
                notice = self.run_update(gh, MAX_FIRST_OPEN=open_cap, MAX_FIRST_CLOSED=closed_cap)
                self.assertEqual((numbers(self.body["issues"]), self.body["issuesThrough"]), (read, through))
                if note:
                    self.assertIn(note, notice)
                else:
                    self.assertNotIn("issues only", notice)


class RelinkedTests(_Patched):
    @staticmethod
    def stored(number, state="OPEN", linked=()):
        links = [{"repo": "o/r", "number": n, "state": s, "updatedAt": u} for n, s, u in linked]
        return {"repo": "o/r", "number": number, "state": state, "updatedAt": "2026-10-01T00:00:00Z", "linked": links}

    def test_open_issues_with_an_open_pull_request_are_read_again(self):
        day = "2026-11-01T00:00:00Z"
        stored = ledger(issuesThrough="2026-11-07T11:00:00Z")
        stored["issues"] = [
            self.stored(1, linked=[(40, "OPEN", day)]),
            self.stored(2, linked=[(41, "MERGED", day)]),
            self.stored(3, "CLOSED", linked=[(42, "OPEN", day)]),
            self.stored(4, linked=[(43, "OPEN", day)]),
            self.stored(5),
            {**self.stored(6, linked=[(44, "OPEN", day)]), "repo": "o/other"},
            self.stored(7, linked=[(45, "OPEN", day)]),
        ]
        gh = FakeGitHub("h1", stored)
        gh.issue_pages[(None, "ASC")] = [[issue_node(4, updated="2026-11-07T11:30:00Z")]]
        gh.by_number = {1: issue_node(1), 7: issue_node(7, repository={"nameWithOwner": "o/elsewhere"})}
        gh.updates = 0
        self.run_update(gh)
        self.assertEqual(gh.calls("issue(number:"), [{"owner": "o", "name": "r", "n0": 1, "n1": 7}])
        # #4 was read as updated already; #7 now answers from another repository and is left out.
        self.assertEqual(numbers(self.body["issues"]), [4, 1])

    def test_past_100_they_take_turns_so_each_is_read_again(self):
        stored = {
            "issues": [self.stored(n, linked=[(1000 + n, "OPEN", "2026-01-01T00:00:00Z")]) for n in range(1, 251)]
        }
        seen = set()
        for turn, first, last in ((0, 1, 100), (1, 101, 200), (2, 201, 50), (3, 51, 150)):
            picked = problem_history.relinked(stored, "o/r", set(), turn)
            self.assertEqual((len(picked), picked[0], picked[-1]), (100, first, last))
            seen.update(picked)
        self.assertEqual(seen, set(range(1, 251)))
        # One read this run already is passed over, and the turn reaches one further.
        self.assertEqual(problem_history.relinked(stored, "o/r", {5}, 0)[-2:], [100, 101])
        gh = FakeGitHub()
        problem_history.issues_by_number(gh, "o/r", picked)
        self.assertEqual(len(gh.graphql_calls), 4)

    def test_the_turn_is_the_number_of_updates_on_the_ledger_branch(self):
        stored = ledger(issuesThrough="2026-11-07T11:00:00Z")
        stored["issues"] = [self.stored(n, linked=[(1000 + n, "OPEN", "2026-01-01T00:00:00Z")]) for n in range(1, 151)]
        gh = FakeGitHub("h1", stored)
        gh.updates = 7
        self.run_update(gh)
        asked = [v for c in gh.calls("issue(number:") for k, v in c.items() if re.fullmatch(r"n\d+", k)]
        self.assertEqual((len(asked), asked[0]), (100, 101))  # 7 * 100 % 150 = 100, the 101st issue

    def test_a_first_run_reads_nothing_again(self):
        gh = FakeGitHub()
        self.run_update(gh)
        self.assertEqual(gh.calls("issue(number:"), [])


class IssueFactsTests(unittest.TestCase):
    @staticmethod
    def pr(number, repo="o/r", **extra):
        return {
            "__typename": "PullRequest",
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/{repo}/pull/{number}",
            "state": "OPEN",
            "isDraft": False,
            "reviewDecision": None,
            "updatedAt": "2026-11-05T00:00:00Z",
            "author": {"login": "dev"},
            "repository": {"nameWithOwner": repo},
            **extra,
        }

    def test_node_maps_to_issue_facts(self):
        issue = {"__typename": "Issue"}
        rollup = {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}
        merged = self.pr(6, state="MERGED", reviewDecision="APPROVED", commits=rollup)
        closer = {"__typename": "PullRequest", "number": 6, "author": None, "repository": {"nameWithOwner": "o/r"}}
        timeline = [
            {"__typename": "CrossReferencedEvent", "willCloseTarget": False, "source": self.pr(5)},
            {"__typename": "CrossReferencedEvent", "willCloseTarget": True, "source": merged},
            {"__typename": "ConnectedEvent", "subject": issue, "source": self.pr(7, isDraft=True)},
            {"__typename": "ConnectedEvent", "subject": self.pr(8, "o/other"), "source": issue},
            {"__typename": "DisconnectedEvent", "subject": self.pr(8, "o/other"), "source": issue},
            {"__typename": "CrossReferencedEvent", "willCloseTarget": True, "source": None},
            {"__typename": "CrossReferencedEvent", "source": {"__typename": "Issue", "number": 2}},
            {"__typename": "ClosedEvent", "closer": closer},
            {
                "__typename": "CrossReferencedEvent",
                "source": self.pr(9, reviewDecision="CHANGES_REQUESTED", author=None),
            },
        ]
        node = closed_node(
            12,
            closed="2026-11-06T00:00:00Z",
            body=None,
            author={"__typename": "Bot", "login": "renovate"},
            authorAssociation="CONTRIBUTOR",
            labels={"nodes": [{"name": "bug"}]},
            assignees={"nodes": [{"login": "ana"}]},
            timelineItems={"nodes": timeline},
        )
        facts = problem_history.issue_facts(node)
        linked = {p["number"]: p for p in facts.pop("linked")}
        self.assertEqual(
            facts,
            {
                "repo": "o/r",
                "number": 12,
                "title": "Issue 12 crashes",
                "body": "",
                "url": "https://github.com/o/r/issues/12",
                "state": "CLOSED",
                "createdAt": "2026-10-01T00:00:00Z",
                "closedAt": "2026-11-06T00:00:00Z",
                "updatedAt": "2026-11-07T10:00:00Z",
                "author": "renovate",
                "authorBot": True,
                "association": "CONTRIBUTOR",
                "labels": ["bug"],
                "assignees": ["ana"],
                "closedBy": {"repo": "o/r", "number": 6},
            },
        )
        self.assertEqual(list(linked), [5, 6, 7, 8, 9])
        self.assertEqual(
            linked[6],
            {
                "repo": "o/r",
                "number": 6,
                "title": "PR 6",
                "url": "https://github.com/o/r/pull/6",
                "state": "MERGED",
                "draft": False,
                "updatedAt": "2026-11-05T00:00:00Z",
                "review": "approved",
                "checks": "SUCCESS",
                "closes": True,
                "author": "dev",
            },
        )
        self.assertEqual({n: p["closes"] for n, p in linked.items()}, {5: False, 6: True, 7: True, 8: False, 9: False})
        self.assertTrue(linked[7]["draft"])
        self.assertEqual(linked[8]["repo"], "o/other")
        self.assertEqual((linked[9]["review"], "author" in linked[9]), ("changes", False))
        self.assertIsNone(linked[5]["checks"])

    def test_an_issue_with_no_closer_or_author(self):
        facts = problem_history.issue_facts(issue_node(3, author=None, authorAssociation=None))
        self.assertNotIn("author", facts)
        self.assertEqual((facts["authorBot"], facts["association"], facts["closedBy"]), (False, "NONE", None))

    def test_graphql_keeps_partial_answers_and_refuses_missing_ones(self):
        gh = problem_history.GitHub(ENV)
        deep = ["repository", "issues", "nodes", 0, "timelineItems", "nodes", 2, "source"]
        partial = {
            "data": {"repository": {"x": 1}},
            "errors": [{"type": "FORBIDDEN", "path": deep, "message": "Resource not accessible"}],
        }
        with mock.patch.object(gh, "call", return_value=json.dumps(partial).encode()):
            self.assertEqual(gh.graphql("q", {}), {"repository": {"x": 1}})
        for answer, message, types in (
            ({"data": {"repository": None}, "errors": [{"message": "Could not resolve"}]}, "Could not resolve", set()),
            (
                {
                    "data": {"repository": {"issues": None}},
                    "errors": [{"type": "FORBIDDEN", "path": ["repository", "issues"], "message": "Not accessible"}],
                },
                "Not accessible",
                {"FORBIDDEN"},
            ),
        ):
            with self.subTest(message=message), mock.patch.object(gh, "call", return_value=json.dumps(answer).encode()):
                with self.assertRaisesRegex(ph.GraphQLError, message) as caught:
                    gh.graphql("q", {})
                self.assertEqual(caught.exception.types - {None}, types)


class ArtifactTests(_Patched):
    def test_only_a_checked_flow_review_of_this_pr_is_read_unchanged(self):
        meta = {"metadata.json": {"pr_number": "41"}}
        partial = {**REVIEW, "status": "partial", "issues": ["incomplete_diff"]}
        empty = {**REVIEW, "findings": []}
        for files, want in (
            ({**meta, "warnings.json": REVIEW}, REVIEW),
            ({**meta, "warnings.json": partial}, partial),
            ({**meta, "warnings.json": empty}, empty),
            # Unchecked or missing says nothing about the change: never read as a clean review.
            ({**meta, "warnings.json": {**REVIEW, "status": "unchecked", "findings": []}}, None),
            ({**meta, "warnings.json": {**REVIEW, "status": None}}, None),
            ({**meta, "warnings.json": {**REVIEW, "findings": None}}, None),
            # A review of another merge never imports its findings into this one.
            ({**meta, "warnings.json": {**REVIEW, "pr": 7}}, None),
            ({**meta, "warnings.json": {**REVIEW, "pr": "41"}}, None),
            ({**meta, "warnings.json": {**REVIEW, "repo": "o/other"}}, None),
            ({**meta, "warnings.json": {**REVIEW, "repo": None}}, None),
            ({**meta, "warnings.json": {**REVIEW, "headSha": "head40"}}, None),
            ({**meta, "warnings.json": {**REVIEW, "headSha": None}}, None),
            ({**meta, "warnings.json": {**REVIEW, "repo": "O/R"}}, {**REVIEW, "repo": "O/R"}),
            ({**meta, "warnings.json": []}, None),
            # The review lives in warnings.json only; a guide is not read for it.
            ({**meta, "review_guide.json": {"flowReview": REVIEW}}, None),
            ({"metadata.json": {"pr_number": "7"}, "warnings.json": REVIEW}, None),
            ({"warnings.json": REVIEW}, None),
        ):
            with self.subTest(files=files):
                self.assertEqual(problem_history.read_flow_review(_zip(files), "o/r", 41, "head41"), want)

    def test_an_oversized_file_in_an_artifact_is_not_read(self):
        big = {**REVIEW, "findings": ["x" * (6 << 20)]}
        for files, limit in (
            ({"metadata.json": {"pr_number": "41", "pad": "x" * (1 << 20)}, "warnings.json": {}}, "1 MB"),
            ({"metadata.json": {"pr_number": "41"}, "warnings.json": big}, "6 MB"),
        ):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, f"over {limit}, not read"):
                problem_history.read_flow_review(_zip(files), "o/r", 41, "head41")
        # Warnings past metadata's limit are still read.
        large = {**REVIEW, "findings": ["x" * (2 << 20)]}
        files = {"metadata.json": {"pr_number": "41"}, "warnings.json": large}
        self.assertEqual(problem_history.read_flow_review(_zip(files), "o/r", 41, "head41"), large)

    def test_an_unchecked_review_falls_back_to_an_older_run_of_the_same_head(self):
        gh = FakeGitHub()
        gh.add_review(41, 2, {**REVIEW, "status": "unchecked", "findings": []})
        gh.add_review(41, 1)
        self.assertEqual(problem_history.review_findings(gh, "o/r", 41, "head41"), REVIEW)
        gh = FakeGitHub()
        gh.add_review(41, 1, {**REVIEW, "status": "unchecked", "findings": []})
        self.assertIsNone(problem_history.review_findings(gh, "o/r", 41, "head41"))

    def test_newest_codeboarding_run_of_this_repository_with_a_live_artifact(self):
        gh = FakeGitHub()
        gh.runs["h"] = [
            review_run(1, name="Tests"),
            review_run(4, head_repo="fork/r"),  # a fork's workflow can upload any artifact under the name
            review_run(5, event="issue_comment"),
            review_run(2, run_attempt=2),
            review_run(3),
        ]
        for run in (1, 4, 5):
            gh.artifacts[run] = [{"name": f"codeboarding-review-{run}-1", "archive_download_url": "forged"}]
        gh.artifacts[2] = [{"name": "codeboarding-review-2-2", "expired": True, "archive_download_url": "z2"}]
        gh.artifacts[3] = [
            {"name": "codeboarding-review-3-1-extra", "archive_download_url": "nope"},
            {"name": "codeboarding-review-3-1", "archive_download_url": "z3"},
        ]
        gh.archives["z3"] = _zip({"metadata.json": {"pr_number": "41"}, "warnings.json": {**REVIEW, "headSha": "h"}})
        self.assertEqual(problem_history.review_findings(gh, "o/r", 41, "h"), {**REVIEW, "headSha": "h"})
        self.assertEqual(gh.downloads, ["z3"])
        self.assertIn("&event=pull_request&status=success&", gh.listed[0])

    def test_an_artifact_over_50_mb_is_not_downloaded(self):
        gh = FakeGitHub()
        gh.add_review(41, 2, size_in_bytes=50 * 2**20 + 1)
        gh.add_review(41, 1, size_in_bytes=900)
        del gh.runs["head41"][1]["run_attempt"]  # read as the first attempt
        self.assertEqual(problem_history.review_findings(gh, "o/r", 41, "head41"), REVIEW)
        self.assertEqual(gh.downloads, ["zip1"])
        gh.artifacts[1] = []
        with self.assertRaisesRegex(ValueError, "over 50 MB"):
            problem_history.review_findings(gh, "o/r", 41, "head41")
        self.assertEqual(gh.downloads, ["zip1"])

    def test_unreadable_artifacts_are_counted_not_fatal(self):
        gh = FakeGitHub()
        merged = [{"number": 41, "mergedAt": "2026-11-06T00:00:00Z"}]
        with mock.patch.object(gh, "_route", side_effect=_http_error(403)):
            findings, errors = problem_history.collect_findings(gh, "o/r", merged, {41: "h"}, None, NOW)
        self.assertEqual((findings, len(errors)), ({}, 1))

    def asked(self, merged, heads, stored=None, gh=None):
        """The (pr, head) pairs collect_findings looks up a review for."""
        with mock.patch.object(problem_history, "review_findings", return_value=None) as rf:
            problem_history.collect_findings(gh or FakeGitHub(), "o/r", merged, heads, stored, NOW)
        return [c.args[2:] for c in rf.call_args_list]

    def test_first_run_reads_at_most_40_artifacts_newest_first(self):
        merged = [{"number": n, "mergedAt": f"2026-10-{n % 28 + 1:02d}T{n % 24:02d}:00:00Z"} for n in range(1, 61)]
        asked = self.asked(merged, {n: f"h{n}" for n in range(1, 61)})
        newest = sorted(merged, key=lambda m: m["mergedAt"], reverse=True)[:40]
        self.assertEqual([n for n, _ in asked], numbers(newest))

    def test_unread_merges_are_asked_again_newest_first_at_most_10(self):
        merged = [{"number": n, "mergedAt": f"2026-11-01T{n:02d}:00:00Z"} for n in range(1, 21)]
        merged[19]["warningsRead"] = True  # #20 read
        merged[18]["warningsRead"] = False  # #19 not
        stored = {"merged": merged}
        new = [{"number": 30, "mergedAt": "2026-11-06T00:00:00Z"}]
        gh = FakeGitHub()
        asked = self.asked(new, {30: "h30"}, stored, gh)
        self.assertEqual([number for number, _ in asked], [30, 19, 18, 17, 16, 15, 14, 13, 12, 11, 10])
        self.assertEqual([head for _, head in asked][:3], ["h30", "head19", "head18"])
        # The ten head commits come from one query.
        self.assertEqual(len(gh.calls("pullRequest(number:")), 1)

    def test_an_unread_merge_older_than_the_review_artifacts_is_not_asked_again(self):
        stored = {
            "merged": [
                {"number": 1, "mergedAt": "2026-10-24T11:00:00Z"},
                {"number": 2, "mergedAt": "2026-10-24T13:00:00Z"},
                {"number": 3},
            ]
        }
        self.assertEqual([n for n, _ in self.asked([], {}, stored)], [2])
        upload = WiringTests.ACTION[WiringTests.ACTION.index("- name: Upload review artifact") :]
        retention = re.search(r"retention-days: (\d+)", upload).group(1)
        self.assertEqual(int(retention), ph.REVIEW_RETENTION_DAYS)

    def pack_counting(self, body, **limits):
        """pack(body) under `limits` (MAX_BRIEFING_JSON_BYTES, MAX_COMPRESSED_BYTES), and how often it compressed."""
        compress = mock.Mock(wraps=lzma.compress)
        with (
            mock.patch.object(
                ph, "MAX_BRIEFING_JSON_BYTES", limits.get("MAX_BRIEFING_JSON_BYTES", ph.MAX_BRIEFING_JSON_BYTES)
            ),
            mock.patch.dict(ph._encode.__globals__, limits),
            mock.patch.object(lzma, "compress", compress),
        ):
            data, dropped = ph.pack(body)
        return json.loads(lzma.decompress(data))["findings"], dropped, compress.call_count

    def test_findings_over_the_services_json_limit_are_left_out_before_compressing(self):
        # xz takes these to almost nothing, so only their JSON is over the service's limit.
        small, big = {**REVIEW, "findings": ["a"]}, {**REVIEW, "findings": ["b" * 3000]}
        body = {"issues": [], "findings": {"41": small, "42": big, "43": small}}
        limit = len(json.dumps({**body, "findings": {"41": small, "43": small}}))
        kept, dropped, compressions = self.pack_counting(body, MAX_BRIEFING_JSON_BYTES=limit)
        self.assertEqual((kept, dropped, compressions), ({"41": small, "43": small}, ["42"], 1))

    def test_findings_over_the_compressed_limit_are_left_out_in_a_few_compressions(self):
        rnd = random.Random(1)
        findings = {str(pr): {**REVIEW, "findings": [rnd.randbytes(100 + 20 * pr).hex()]} for pr in range(60)}
        kept, dropped, compressions = self.pack_counting(
            {"issues": [], "findings": findings}, MAX_COMPRESSED_BYTES=20_000
        )
        self.assertLessEqual(compressions, ph.MAX_COMPRESSIONS)
        self.assertTrue(dropped and kept)
        self.assertEqual(list(kept), [pr for pr in findings if pr not in dropped])
        self.assertLess(max(map(int, kept)), min(map(int, dropped)))

        small, big = {**REVIEW, "findings": ["a"]}, {
            **REVIEW,
            "findings": [random.Random(1).randbytes(3000).hex()],
        }
        gh = FakeGitHub()
        gh.merged_pages = [[pr_node(41, "2026-11-06T00:00:00Z"), pr_node(42, "2026-11-05T00:00:00Z")]]
        gh.add_review(41, 41, small)
        gh.add_review(42, 42, big)
        with mock.patch.dict(ph._encode.__globals__, {"MAX_COMPRESSED_BYTES": 1200}):
            notice = self.run_update(gh)
        self.assertEqual(list(self.body["findings"]), ["41"])
        self.assertIn("left out the findings of #42 to stay under the request limit", notice)

    def test_a_retried_merge_sends_what_it_found(self):
        stored = ledger(
            issuesThrough="2026-11-07T11:00:00Z",
            merged=[{"number": 50, "mergedAt": "2026-11-01T00:00:00Z", "warningsRead": False}],
        )
        gh = FakeGitHub("h1", stored)
        gh.add_review(50, 5)
        self.run_update(gh)
        self.assertEqual(list(self.body["findings"]), ["50"])

    def test_download_does_not_send_the_token_to_the_storage_redirect(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/zip":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/blob")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "3")
                self.end_headers()
                self.wfile.write(b"zip")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            gh = problem_history.GitHub(ENV)
            self.assertEqual(gh.download(f"http://127.0.0.1:{server.server_port}/zip"), b"zip")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(seen, [("/zip", "Bearer t"), ("/blob", None)])


class CommitTests(_Patched):
    def test_each_update_is_one_commit_of_one_file_on_the_branch(self):
        branch = "refs/heads/codeboarding/briefing"
        created = ("POST", "/repos/o/r/git/refs", {"ref": branch, "sha": "commit1"})
        moved = ("PATCH", f"/repos/o/r/git/{branch}", {"sha": "commit1", "force": False})
        last = ledger(merged=[{"number": 40, "mergedAt": "2026-11-01T00:00:00Z"}])
        for head, stored, merged, through, ref in (
            (None, None, [[pr_node(41, "2026-11-06T00:00:00Z")]], "#41", created),  # an orphan branch
            ("h1", last, [], "#40", moved),  # fast-forwarded
            (None, None, [], "abc1234", created),  # no merged pull request names the push
        ):
            with self.subTest(through=through):
                gh = FakeGitHub(head, stored)
                gh.merged_pages = merged
                notice = self.run_update(gh)
                blob, tree, commit, written = gh.writes
                self.assertEqual(blob[1], "/repos/o/r/git/blobs")
                self.assertEqual(
                    tree[2]["tree"], [{"path": "problems.json", "mode": "100644", "type": "blob", "sha": "blob1"}]
                )
                message = f"Update problem history (3 problems, through {through})"
                self.assertEqual(commit[2], {"message": message, "tree": "tree1", "parents": [head] if head else []})
                self.assertEqual((written, gh.head, gh.ledgers[gh.head]["repo"]), (ref, "commit1", "o/r"))
                summary = f"Problem history: 3 problems (2 open, 1 new), through {through}"
                self.assertEqual(notice, f"{summary}; committed commit1 to codeboarding/briefing")

    def test_a_concurrent_update_is_reread_and_the_request_rebuilt_once(self):
        gh = FakeGitHub("h1", ledger(merged=[]))
        theirs = ledger(merged=[{"number": 44, "mergedAt": "2026-11-07T11:00:00Z"}])
        gh.races.append(("h2", theirs))
        self.run_update(gh)
        first, second = (s["body"] for s in self.seen)
        self.assertEqual((first["ledger"]["merged"], second["ledger"]), ([], theirs))
        self.assertEqual(first["issuesThrough"], second["issuesThrough"])
        self.assertEqual((gh.commits["commit2"]["parents"], gh.head), (["h2"], "commit2"))

    def test_two_conflicts_give_up_without_failing_the_run(self):
        gh = FakeGitHub("h1", ledger())
        gh.races += [("h2", ledger()), ("h3", ledger())]
        line = self.run_main(gh)
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(
            line,
            "::notice::Problem history skipped: codeboarding/briefing moved twice while this run updated it;"
            " the next sync carries on",
        )
        self.assertEqual(gh.head, "h3")

    def test_a_ruleset_refusal_is_a_clear_notice_and_not_retried(self):
        for head, message in (
            ("h1", "Repository rule violations found\n\nCannot update this protected ref.\n\n"),
            (None, "Reference update failed"),
        ):
            with self.subTest(message=message):
                self.seen.clear()
                gh = FakeGitHub(head, ledger() if head else None)
                gh.refusal = message
                line = self.run_main(gh)
                self.assertEqual(len(self.seen), 1)
                self.assertTrue(line.startswith("::notice::Problem history skipped: GitHub refused to write"))
                self.assertIn(" ".join(message.split()), line)
                self.assertIn("a branch named codeboarding", line)
                self.assertNotIn("\n", line)

    def test_a_ledger_for_another_repository_is_not_committed(self):
        gh = FakeGitHub()
        with mock.patch.object(problem_history, "_post", return_value={"ledger": ledger(repo="x/y")}):
            with self.assertRaisesRegex(ValueError, "no ledger"):
                self.run_update(gh)
        self.assertEqual(gh.writes, [])


class MainTests(unittest.TestCase):
    def run_main(self, env=ENV, update=None, **patches):
        if update is not None:
            patches["update"] = mock.Mock(side_effect=update)
        with mock.patch("builtins.print") as out, _patched(**patches):
            self.assertEqual(problem_history.main(dict(env)), 0)
        return [c.args[0] for c in out.call_args_list]

    def test_never_raises_and_says_why(self):
        failed = "::warning::Updating the problem history failed"
        no_token = {k: v for k, v in ENV.items() if k != "GITHUB_TOKEN"}
        for env, error, want in (
            (ENV, _http_error(403), failed),
            (ENV, RuntimeError("the service answered 500: failed"), failed),
            (ENV, KeyError("BRANCH"), failed),
            (ENV, ValueError("bad json"), failed),
            (no_token, None, failed),
            (ENV, ph.Skip("the service answered 402"), "::notice::Problem history skipped: the service answered 402"),
        ):
            with self.subTest(error=error):
                lines = self.run_main(env, error)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith(want))
        self.assertIn("issues: read", self.run_main(update=_http_error(403))[0])
        denied = ph.GraphQLError([{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}])
        for error, hinted in ((denied, True), (ph.GraphQLError([{"type": "NOT_FOUND"}]), False)):
            self.assertEqual("id-token: write" in self.run_main(update=error)[0], hinted)

    def test_without_an_oidc_token_nothing_is_read_or_sent(self):
        for missing in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
            with self.subTest(missing=missing):
                gh, post = FakeGitHub(), mock.Mock()
                env = {k: v for k, v in ENV.items() if k != missing}
                lines = self.run_main(env, GitHub=mock.Mock(return_value=gh), _post=post)
                self.assertEqual(len(lines), 1)
                self.assertTrue(
                    lines[0].startswith("::notice::Problem history skipped: the service is sent only an OIDC")
                )
                self.assertIn("Add `id-token: write` to the sync job's permissions", lines[0])
                self.assertEqual((gh.graphql_calls, post.called), ([], False))

    def test_the_script_stops_itself_at_the_step_limit(self):
        gate = threading.Event()

        def stuck(*_args):
            gate.wait(5)
            return "late"

        exit_ = mock.Mock(side_effect=lambda code: gate.set())
        with mock.patch.object(problem_history.os, "_exit", exit_):
            lines = self.run_main(update=stuck, STEP_LIMIT_SECONDS=0.05)
        exit_.assert_called_once_with(0)
        self.assertEqual(lines[0], "::warning::Updating the problem history stopped after 0 minutes")

    def test_empty_url_does_nothing(self):
        github = mock.Mock()
        self.assertEqual(self.run_main({**ENV, "CLOSED_FUNCTIONS_URL": " "}, GitHub=github), [])
        github.assert_not_called()


class WiringTests(unittest.TestCase):
    ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")

    def step(self):
        start = self.ACTION.index("    - name: Update problem history\n")
        return self.ACTION[start : self.ACTION.index("\n\n", start)]

    def test_opt_in_sync_only_and_never_fails_the_run(self):
        block = self.ACTION[self.ACTION.index("  problem_history:\n") :]
        self.assertIn("default: 'false'", block[: block.index("\n  github_token:")])
        for wired in (
            "steps.guard.outputs.mode == 'sync'",
            "inputs.problem_history == 'true'",
            "inputs.review_guide_url != ''",
            "continue-on-error: true",
            'scripts/problem_history.py"',
        ):
            self.assertIn(wired, self.step())
        self.assertLess(
            self.ACTION.index("- name: Store the analysis\n"),
            self.ACTION.index("- name: Update problem history"),
        )

    def test_the_step_uses_only_keys_a_composite_run_step_accepts(self):
        # The runner refuses an action.yml whose composite step has any other key, timeout-minutes included,
        # which would break every workflow using the action.
        allowed = {"name", "id", "if", "run", "env", "continue-on-error", "working-directory", "shell"}
        keys = set(re.findall(r"^ {4}-? ?\s*([a-z-]+):", self.step(), re.M))
        self.assertLessEqual(keys, allowed)
        self.assertIn("continue-on-error", keys)

    def test_shares_the_remote_features_transport(self):
        for shared in (ph._bearer, ph._post, ph._github, ph._encode, ph._error_message):
            self.assertEqual(shared.__module__, "remote_features")


if __name__ == "__main__":
    unittest.main()
