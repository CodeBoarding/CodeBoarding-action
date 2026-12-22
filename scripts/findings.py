#!/usr/bin/env python3
"""Keep this repository's Briefing beside its analysis on codeboarding/baseline. On unless the workflow
sets problem_history: 'false'.

For each pull request merged into the synced branch, reads the Flow review of its merged head commit
(findings.json in its CodeBoarding review artifact, warnings.json in one made before the rename) and lists every finding it holds, warnings and risks
alike, as the review wrote them. Nothing is inferred, ranked or grouped here, and no issue is read. The
list goes to FINDINGS_FILE with the blob it was made from, each finding keeping the `decision` the
webview saved on it (who discarded it or opened an issue, and when); the Deliver baseline step commits it as
.codeboarding/findings.json in the same codeboarding/baseline commit as the analysis, or keeps the branch's
own when that moved on. Nothing here fails the run: a run that cannot update the list hands over
nothing, so the list already saved stays, and says why in a warning.

Environment: REPOSITORY, BRANCH, ANALYSIS_BRANCH (empty with in_place), FINDINGS_FILE, GITHUB_TOKEN, GITHUB_OUTPUT, GITHUB_API_URL, GITHUB_GRAPHQL_URL.
Outputs findings_file, findings_base (the blob id of the list it started from, empty for none) and
findings_base_at (that list's updatedAt, which a decision the webview saves leaves unchanged).
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from remote_features import _github  # noqa: E402

# The webview reads the list from here; codeboarding-baseline.sh FINDINGS_PATH names the same file.
LEDGER_BRANCH = "codeboarding/baseline"
LEDGER_PATH = ".codeboarding/findings.json"
SCHEMA = 2
KINDS = ("warning", "risk")
CATEGORIES = ("product", "architecture")
FINDING_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
# The review artifact's retention-days in action.yml: a merge older than this has no review left to read.
REVIEW_RETENTION_DAYS = 14
# A pull request merged moments before the last one read may have been missed by that run.
MERGED_OVERLAP = timedelta(hours=1)
# Merged pull requests listed per run at most. The scan reads windows of merge time oldest first, each
# one whole, so a backlog larger than this is worked through over the next runs, never skipped.
MAX_SCANNED = 1000
# Reviews read per run: merges not read before, then earlier ones whose review was not found yet.
MAX_ARTIFACTS = 40
MAX_RETRIES = 10
# Runs a merge's review is looked for in before it is no longer retried, so the list stops changing.
MAX_TRIES = 8
# Events that review a pull request in a run on the base branch's commit, not on the pull request's head.
COMMAND_EVENTS = ("issue_comment", "pull_request_target")
# The list keeps the newest findings past this many.
MAX_FINDINGS = 2000
# Successful runs on a head commit whose artifacts are listed before giving up on its review.
MAX_RUNS_PER_PR = 6
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
# metadata.json is read from an artifact only up to this size, and findings.json up to the service's
# response limit (MAX_RESPONSE_BYTES in licensing-aws remote_analysis/handler.py), which bounds it.
MAX_MEMBER_BYTES = 1024 * 1024
MAX_WARNINGS_BYTES = 6 * 1024 * 1024
# A composite action's step cannot set timeout-minutes, so the script stops itself at the step's budget.
STEP_LIMIT_SECONDS = 600
PERMISSIONS = "contents: write, actions: read and pull-requests: read"
# A GitHub answer that means the token lacks a permission, not that a review is missing.
DENIED = re.compile(r"not accessible by integration|resource not accessible|must have (push|read) access", re.I)

# The baseline branch's head and the blob id of the list it holds.
LEDGER_REF_QUERY = """
query($owner:String!,$name:String!,$ref:String!,$path:String!){
  repository(owner:$owner, name:$name){ ref(qualifiedName:$ref){ target{ oid ... on Commit{
    file(path:$path){ oid } } } } } }"""
MERGED_QUERY = """
query($q:String!,$c:String){
  search(query:$q, type:ISSUE, first:100, after:$c){
    issueCount pageInfo{ hasNextPage endCursor }
    nodes{ ... on PullRequest{ number title url mergedAt headRefOid author{ login }
      timelineItems(itemTypes:[RENAMED_TITLE_EVENT], first:20){ nodes{ ... on RenamedTitleEvent{ previousTitle } } } } } } }"""


class GraphQLError(RuntimeError):
    def __init__(self, errors: list):
        errors = [e for e in errors if isinstance(e, dict)]
        super().__init__(f"GitHub GraphQL: {'; '.join(e.get('message', '') for e in errors) or 'no data'}")


class MissingPermission(RuntimeError):
    """The sync job's token cannot read what the update needs. Raised instead of skipping a merge, so
    no merge is marked tried and the saved list stays as it is."""


def _denied(e: Exception) -> bool:
    if isinstance(e, HTTPError):
        return e.code == 403 or (e.code == 404 and "/actions/" in str(e.filename or ""))
    return isinstance(e, GraphQLError) and bool(DENIED.search(str(e)))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class GitHub:
    def __init__(self, env: dict):
        self.api = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
        self.graphql_url = env.get("GITHUB_GRAPHQL_URL") or f"{self.api}/graphql"
        self.token = env["GITHUB_TOKEN"]

    def call(self, method: str, path: str, payload=None, accept: str = "application/vnd.github+json") -> bytes:
        return _github(path, accept, method=method, payload=payload, api=self.api, token=self.token, timeout=60)

    def json(self, path: str):
        return json.loads(self.call("GET", path) or b"null")

    def graphql(self, query: str, variables: dict) -> dict:
        out = json.loads(self.call("POST", self.graphql_url, {"query": query, "variables": variables}))
        data = out.get("data")
        if not data or any(v is None for v in data.values()):
            raise GraphQLError(out.get("errors") or [])
        return data

    def download(self, url: str) -> bytes:
        """An artifact archive. The redirect goes to storage that must not receive the token."""
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "*/*", "User-Agent": "codeboarding-action"}
        try:
            with build_opener(_NoRedirect).open(Request(url, headers=headers), timeout=60) as res:
                return res.read()
        except HTTPError as e:
            if e.code not in (301, 302, 303, 307, 308) or not e.headers.get("Location"):
                raise
            location = e.headers["Location"]
            e.close()
        storage = Request(location, headers={"User-Agent": "codeboarding-action"})
        with urlopen(storage, timeout=300) as res:  # nosec B310 - the artifact URL GitHub redirected to
            return res.read()


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(now: datetime, previous) -> str:
    """The list's updatedAt, to the millisecond and always later than the list it replaces: a sync that
    finds the tip still at its input's updatedAt takes the tip to differ only by decisions."""
    last = _parse(previous)
    t = max(now, last + timedelta(milliseconds=1)) if last else now
    return t.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(s) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _text(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def read_ledger(gh: GitHub, repo: str) -> tuple[str, dict | None]:
    """The blob id of the list at the baseline branch's head and the list it holds; ("", None) when there is
    none. A list of another schema is started over. Nothing else is read: a repository whose history is
    only on an older branch starts fresh."""
    owner, name = repo.split("/", 1)
    variables = {"owner": owner, "name": name, "ref": f"refs/heads/{LEDGER_BRANCH}", "path": LEDGER_PATH}
    target = (gh.graphql(LEDGER_REF_QUERY, variables)["repository"].get("ref") or {}).get("target") or {}
    blob = (target.get("file") or {}).get("oid") or ""
    if not target.get("oid") or not blob:
        return "", None
    # Read by blob id, so the text is exactly the file the id names even when the branch moves meanwhile.
    ledger = json.loads(gh.call("GET", f"/repos/{repo}/git/blobs/{blob}", accept="application/vnd.github.raw"))
    if not isinstance(ledger, dict) or ledger.get("schema") != SCHEMA:
        return blob, None
    return blob, ledger


def _search(gh: GitHub, repo: str, branch: str, lo: datetime, hi: datetime, read: bool) -> tuple[int, list[dict]]:
    """How many pull requests merged into `branch` between `lo` and `hi`, both included, and with `read`
    the pull requests themselves."""
    stamp = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")  # noqa: E731
    q = f"repo:{repo} is:pr is:merged base:{branch} merged:{stamp(lo)}..{stamp(hi)}"
    nodes, cursor = [], None
    while True:
        conn = gh.graphql(MERGED_QUERY, {"q": q, "c": cursor})["search"]
        if not read:
            return int(conn.get("issueCount") or 0), []
        nodes += [n for n in conn.get("nodes") or [] if n]
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return int(conn.get("issueCount") or 0), nodes
        cursor = page.get("endCursor")


def _earlier_titles(n: dict) -> list[str]:
    events = ((n.get("timelineItems") or {}).get("nodes")) or []
    return sorted({e["previousTitle"] for e in events if isinstance(e, dict) and e.get("previousTitle")})


def collect_merged(
    gh: GitHub, repo: str, branch: str, since: datetime, now: datetime, budget: int = MAX_SCANNED
) -> tuple[list[dict], datetime, int]:
    """Pull requests merged into `branch` from `since` to `now`, oldest first, the time through which every
    merge was listed, and how many were read. Windows of merge time are read oldest first, each halved
    until it fits what is left of `budget`, so a run that stops early has still listed everything before
    the time it returns, and the next run carries on from there."""
    found, lo, left = {}, since, budget
    while lo < now and left > 0:
        hi = now
        count, _ = _search(gh, repo, branch, lo, hi, read=False)
        while count > left and hi - lo > timedelta(minutes=1):
            hi = lo + (hi - lo) / 2
            count, _ = _search(gh, repo, branch, lo, hi, read=False)
        if count > left:
            break
        _, nodes = _search(gh, repo, branch, lo, hi, read=True)
        for n in nodes:
            if _parse(n.get("mergedAt")) and n.get("headRefOid"):
                found[n["number"]] = {
                    "number": n["number"],
                    "title": n.get("title") or "",
                    "url": n.get("url"),
                    "mergedAt": n["mergedAt"],
                    "headSha": n["headRefOid"],
                    **({"author": n["author"]["login"]} if (n.get("author") or {}).get("login") else {}),
                    # Titles it had before: a /codeboarding run is named after the title of its day.
                    **({"titles": earlier} if (earlier := _earlier_titles(n)) else {}),
                    "reviewed": False,
                }
        left -= count
        lo = hi
    return sorted(found.values(), key=lambda m: m["mergedAt"]), lo, budget - left


def _member(z: zipfile.ZipFile, name: str, limit: int = MAX_MEMBER_BYTES):
    """A JSON file in the archive, or None when it has none. A zip entry reads no further than the size
    it declares, so checking that size bounds what is read."""
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > limit:
        raise ValueError(f"its {name} is over {limit >> 20} MB, not read")
    return json.loads(z.read(info))


def read_flow_review(archive: bytes, repo: str, pr: int, sha: str) -> dict | None:
    """A review artifact's findings.json (warnings.json before the rename), unchanged, when it names this repository, pull request and
    merged head commit, the artifact's metadata.json names this pull request, and the review was checked
    (`ok` or `partial`). A review of an earlier push, or an unchecked one, says nothing about what merged."""
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        meta = _member(z, "metadata.json")
        if not isinstance(meta, dict) or str(meta.get("pr_number")) != str(pr):
            return None
        review = _member(z, "findings.json", MAX_WARNINGS_BYTES)
        if review is None:
            review = _member(z, "warnings.json", MAX_WARNINGS_BYTES)
    if not isinstance(review, dict) or review.get("status") not in ("ok", "partial"):
        return None
    if (str(review.get("repo") or "").lower(), review.get("pr"), review.get("headSha")) != (repo.lower(), pr, sha):
        return None
    return review if isinstance(review.get("findings"), list) else None


def _own_review(run: dict, repo: str) -> bool:
    """A CodeBoarding run on this repository's own branch. A fork's pull request runs the fork's workflow,
    which can upload anything under the review artifact's name."""
    head_repo = str((run.get("head_repository") or {}).get("full_name") or "")
    return bool(re.search("codeboarding", run.get("name") or "", re.I)) and head_repo.lower() == repo.lower()


def review_runs(gh: GitHub, repo: str, merge: dict, since: datetime) -> list[dict]:
    """Successful CodeBoarding runs that may have reviewed this merge: the pull_request runs on its head
    commit and the /codeboarding and pull_request_target runs named after it before it merged, newest first
    across triggers, so a review refreshed by a command wins over the automatic one it replaced; then the
    newest command runs named otherwise, as a workflow's run-name can. A command run is on the base
    branch's commit, so only its artifact says which pull request and head it reviewed."""
    sha = quote(merge["headSha"])
    listed = gh.json(f"/repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&status=success&per_page=30")
    runs = [r for r in listed.get("workflow_runs") or [] if _own_review(r, repo)]
    window = quote(f"{_iso(since)}..{merge['mergedAt']}")
    titles = {merge["title"], *merge.get("titles", [])}
    other = []
    for event in COMMAND_EVENTS:
        for r in _all_runs(gh, f"/repos/{repo}/actions/runs?event={event}&status=success&created={window}"):
            if _own_review(r, repo):
                (runs if r.get("display_title") in titles else other).append(r)
    newest = lambda rs: sorted(
        rs, key=lambda r: str(r.get("run_started_at") or r.get("created_at") or ""), reverse=True
    )  # noqa: E731
    return newest(runs)[: MAX_RUNS_PER_PR * (1 + len(COMMAND_EVENTS))] + newest(other)[:MAX_RUNS_PER_PR]


def _all_runs(gh: GitHub, path: str) -> list[dict]:
    """Every run a listing has, page by page. GitHub lists no more than 1,000 runs for one query."""
    out = []
    for page in range(1, 11):
        got = (gh.json(f"{path}&per_page=100&page={page}") or {}).get("workflow_runs") or []
        out += got
        if len(got) < 100:
            break
    return out


def review_findings(gh: GitHub, repo: str, merge: dict, since: datetime) -> dict | None:
    """The Flow review of this merge's head commit from the first of its review runs that has one."""
    pr, sha = merge["number"], merge["headSha"]
    too_big = False
    for run in review_runs(gh, repo, merge, since):
        want = f"codeboarding-review-{run['id']}-{run.get('run_attempt') or 1}"
        listed = gh.json(f"/repos/{repo}/actions/runs/{run['id']}/artifacts?name={quote(want)}")
        for artifact in listed.get("artifacts") or []:
            if artifact.get("name") != want or artifact.get("expired"):
                continue
            if (artifact.get("size_in_bytes") or 0) > MAX_ARTIFACT_BYTES:
                too_big = True
                continue
            review = read_flow_review(gh.download(artifact["archive_download_url"]), repo, pr, sha)
            if review:
                return review
    if too_big:
        raise ValueError(f"its review artifact is over {MAX_ARTIFACT_BYTES >> 20} MB, not downloaded")
    return None


def findings_of(repo: str, merge: dict, review: dict) -> list[dict]:
    """Every warning and risk of a merged pull request's Flow review, with the pull request it came from."""
    out = []
    for f in review["findings"]:
        if not isinstance(f, dict) or f.get("kind") not in KINDS or not _text(f.get("title")):
            continue
        if not isinstance(f.get("id"), str) or not FINDING_ID.match(f["id"]):
            continue
        item = {
            "id": f"{repo}#{merge['number']}:{f['id']}",
            "pr": merge["number"],
            "prTitle": merge["title"],
            "prUrl": merge["url"],
            "mergedAt": merge["mergedAt"],
            "headSha": merge["headSha"],
            "author": merge.get("author"),
            "kind": f["kind"],
            "category": f.get("category") if f.get("category") in CATEGORIES else None,
            "title": _text(f["title"]),
            "description": _text(f.get("description")),
            "check": _text(f.get("check")),
        }
        out.append({k: v for k, v in item.items() if v is not None})
    return out


def build(gh: GitHub, env: dict, ledger: dict | None, now: datetime) -> tuple[dict, list[str]]:
    """The new list from the last one and the merges since; and a note per review that could not be read."""
    repo, branch = env["REPOSITORY"], env["BRANCH"]
    ledger = ledger or {}
    retained = now - timedelta(days=REVIEW_RETENTION_DAYS)
    merged = {
        m["number"]: dict(m)
        for m in ledger.get("merged") or []
        if isinstance(m, dict) and isinstance(m.get("number"), int) and _parse(m.get("mergedAt")) and m.get("headSha")
    }
    findings = {
        f["id"]: f for f in ledger.get("findings") or [] if isinstance(f, dict) and isinstance(f.get("id"), str)
    }
    through = _parse(ledger.get("mergedThrough"))
    start = max(through, retained) if through else retained
    try:
        # From the watermark first, so merges already listed never take the budget a backlog needs; then
        # the overlap before it, for a merge the last run's search did not show yet, with what is left.
        listed, scanned, spent = collect_merged(gh, repo, branch, start, now)
        if start > retained and spent < MAX_SCANNED:
            late = collect_merged(gh, repo, branch, max(start - MERGED_OVERLAP, retained), start, MAX_SCANNED - spent)
            listed += late[0]
    except Exception as e:
        if _denied(e):
            raise MissingPermission("pull-requests: read") from e
        raise
    new = list({m["number"]: m for m in listed if m["number"] not in merged}.values())
    newest = lambda items: sorted(items, key=lambda m: m["mergedAt"], reverse=True)  # noqa: E731
    # The least tried first, so merges whose review never turns up cannot keep the others waiting.
    retries = sorted(
        newest(
            m
            for m in merged.values()
            if not m.get("reviewed") and m.get("tries", 0) < MAX_TRIES and _parse(m["mergedAt"]) > retained
        ),
        key=lambda m: m.get("tries", 0),
    )
    notes = []
    for m in newest(new)[:MAX_ARTIFACTS] + retries[:MAX_RETRIES]:
        try:
            review = review_findings(gh, repo, m, retained)
        except Exception as e:  # its review is looked for again on a later run
            if _denied(e):
                raise MissingPermission("actions: read") from e
            notes.append(f"#{m['number']}: {type(e).__name__}: {e}")
            review = None
        if review:
            m["reviewed"] = True
            m.pop("tries", None)
            for f in findings_of(repo, m, review):
                # A decision is the webview's, saved on the finding; reading the review again keeps it.
                kept = (findings.get(f["id"]) or {}).get("decision")
                findings[f["id"]] = {**f, "decision": kept} if kept else f
        else:
            m["tries"] = m.get("tries", 0) + 1
    merged.update((m["number"], m) for m in new)
    if scanned < now:
        notes.append(f"more than {MAX_SCANNED} merged pull requests to list; merges after {_iso(scanned)} are next")
    # A whole scan ends at the newest merge, so an unchanged replay keeps its watermark. A scan cut short
    # ends where its last whole window did: every merge before it was listed, none after it is claimed.
    stamps = [m["mergedAt"] for m in merged.values()] if scanned >= now else [_iso(scanned)]
    stamps += [ledger["mergedThrough"]] if through else []
    # A merge outside the review's retention can no longer be read, so it is not kept to be retried.
    keep = [m for m in merged.values() if _parse(m["mergedAt"]) > retained - timedelta(days=1)]
    out = {
        "schema": SCHEMA,
        "repo": repo,
        "branch": branch,
        "updatedAt": _stamp(now, ledger.get("updatedAt")),
        **({"mergedThrough": max(stamps, key=lambda s: _parse(s))} if stamps else {}),
        "merged": sorted(keep, key=lambda m: m["mergedAt"]),
        "findings": sorted(findings.values(), key=lambda f: (f.get("mergedAt", ""), f["id"]), reverse=True)[
            :MAX_FINDINGS
        ],
    }
    # An unchanged list keeps its time, so a replayed sync adds no baseline commit for it.
    if ledger.get("updatedAt") and {**ledger, "updatedAt": None} == {**out, "updatedAt": None}:
        out["updatedAt"] = ledger["updatedAt"]
    return out, notes


def hand_over(env: dict, ledger: dict, base: str, base_at: str = "") -> None:
    """Writes the list to FINDINGS_FILE, then names it and its starting blob in the step's outputs, which
    is what the Deliver baseline step reads. Renamed into place, so a run stopped midway hands over nothing."""
    path = Path(env["FINDINGS_FILE"])
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(ledger, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    partial.replace(path)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"findings_file={path}\nfindings_base={base}\nfindings_base_at={base_at}\n")


def update(gh: GitHub, env: dict, now: datetime | None = None) -> str:
    """Read the last list and the new merges' reviews, hand the new list over; the notice to print."""
    now = now or datetime.now(timezone.utc)
    blob, ledger = read_ledger(gh, env["REPOSITORY"])
    before = len((ledger or {}).get("findings") or [])
    new, notes = build(gh, env, ledger, now)
    hand_over(env, new, blob, str((ledger or {}).get("updatedAt") or ""))
    line = (
        f"Briefing: {len(new['findings'])} Flow findings on merged pull requests"
        f" ({len(new['findings']) - before} new); saved with the analysis on {LEDGER_BRANCH}"
    )
    if notes:
        line += f"; {len(notes)} reviews not read yet ({notes[0]})"
    return line


def _stop() -> None:
    print(f"::warning::Updating the Briefing stopped after {int(STEP_LIMIT_SECONDS // 60)} minutes", flush=True)
    os._exit(0)


def main(env: dict | None = None) -> int:
    env = dict(os.environ if env is None else env)
    if not env.get("ANALYSIS_BRANCH"):
        # in_place keeps the analysis on the code branch; the Briefing is never committed there.
        print(
            "::notice::The Briefing is not kept with codeboarding_analysis_location: in_place: its list would be"
            f" committed to the code branch. Use the default location ({LEDGER_BRANCH}) to keep it."
        )
        return 0
    timer = threading.Timer(STEP_LIMIT_SECONDS, _stop)
    timer.daemon = True
    timer.start()
    try:
        print(f"::notice::{update(GitHub(env), env)}")
    except MissingPermission as e:
        print(
            f"::warning::The Briefing was not updated: the sync job's token lacks {e}. Add these under the sync"
            f" job's permissions: {PERMISSIONS}. The analysis is saved, and the Briefing saved before is kept."
        )
    except Exception as e:  # never fail the sync over the Briefing
        hint = f" (the sync job needs {PERMISSIONS})" if isinstance(e, HTTPError) and e.code in (403, 404) else ""
        print(f"::warning::Updating the Briefing failed: {type(e).__name__}: {e}{hint}")
    finally:
        timer.cancel()
    return 0


if __name__ == "__main__":
    sys.exit(main())
