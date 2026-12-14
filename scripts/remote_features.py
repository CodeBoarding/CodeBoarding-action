#!/usr/bin/env python3
"""Ask the CodeBoarding service for a pull request's review guide, architecture checks and merge risk, and
for the interface of each commit a run analyses (`remote_features.py interface`, see interface_step).
`remote_features.py interface-request` writes the interface request for a checkout without sending it,
and `interface-request --limits` the limits it is cut to, for tests run from outside.

Runs after the review analysis. The three requests go out in parallel and independently: any one
failing leaves the others alone, and nothing here fails the run. The guide is stored as
review_guide.json and the architecture envelope as closed/architecture.json in the review artifact,
including partial, skipped and failed results. The guide's request, exactly as sent, is stored as
closed/bundle.json.xz, so a guide can be generated again from the same inputs. Merge risk is stored as
closed/merge_risk.json when the service answered, and nothing is written when it did not. It sends
only the pull request's title, description and changed files with their patches, never the
analysis, and neither patches nor description when the workflow turns source off, in which case the
service answers with size and tests alone and says its checklist did not run.

The interface (what a commit provides to and requires from other repositories) is read after the run's
analyses are stored: in a step of its own for sync, and for a review in a process of its own beside the
three requests (start_interface). A review saves its head's as closed/interface.json, the service's
answer byte for byte, and its merge base's as closed/interface.base.json; sync saves the analysed
commit's for the baseline commit to carry. Each is kept in the interface store,
codeboarding-interface-<commit>-<tree>, with the request that was sent and a key of its inputs, and a
rerun for the same commit and tree reuses a final answer to equal inputs without asking (see
interface_step).
Its request sends the component tree (which component holds each file), the repository's newest tag
names and dependency-evidence.json, collected by dependency_evidence.py: the manifests, configuration files,
import, package and namespace statements and tracked paths the service reads, and the few lines of code and
steps around each address, decorator and configuration read, all but the package manifests with their
secrets blanked. No other code leaves the runner. When the service gives no interface (any refusal or error,
a network failure, a request that could not be built), an error document is stored in its place (see
failed_interface). Without source it is not asked for.

What a request sends
--------------------
One JSON object of named files, compressed with xz. Both requests send the same files, and the same
bytes unless architecture's carries source:

- head.json and base.json: one side document per commit (see side_document). It holds what the
  service reads from that commit's analysis.json and call graph (static_analysis.pkl), each fact once:
  the methods and graph nodes as one table per file, the calls, the component tree, and the few
  analysis edges that are no call. Analyses are read through the installed engine's parser, never as a
  document, so whatever format the pinned release writes is read.
- metadata.json: the head commit, the merge base as base_sha, and the pull request's number: what the
  service reads of the review artifact's metadata. The rest describes the run (how it was seeded, how
  long its chain is), which no answer depends on and which would make every run's request differ.
- pr.json: the pull request's title, body, head commit and commit subjects.
- pr-files.json: the files changed between the two analysed commits, as GitHub's compare API lists them.
- files.json: those files' contents at both commits, keyed `<sha>:<path>`.

Architecture also sends source.json, the repository's tracked source, unless the workflow turns it off
or it does not fit.

Why it is packed this way
-------------------------
On a large repository such as crate, the two analyses and two call graphs are about 680 MB of JSON.
Most of it repeats itself: the analysis edges are the calls again, the analysis and the graph each list
every method, and the head is nearly the base. A side document writes each fact once (crate: 7 MB per
side). xz then sees the base repeat the head, because its window is 64 MB where gzip's is 32 KB:
crate's whole request is 1.4 MB.

Size limits
-----------
- The service sets two limits on every request, and _encode checks both before anything is sent: the
  JSON, measured first because that is cheap, against MAX_FEATURE_JSON_BYTES (MAX_BRIEFING_JSON_BYTES
  for the problem history), then the xz once against MAX_COMPRESSED_BYTES. The JSON limit is 62 times
  the compressed one, so the cheap check already turns away whatever could only fit at better than 62:1.
  These bundles compress about 10:1, but no tighter cut-off holds for every request.
- xz at this preset takes about 700 MB and seconds per 10 MB, so a run compresses one body at a time and
  each at most once: the body without source, which both features send, and architecture's with source
  when there is source. When that one does not fit, architecture sends the shared one. Merge risk's
  request compresses beside them at MERGE_RISK_PRESET, which needs a few MB of memory.
- MAX_FILES: how many changed files have their contents sent; past it a feature reads diffs only.
- MAX_FILE_BYTES: a larger file is sent neither in files.json nor in source.json.
- MAX_SOURCE_BYTES: the most source.json holds; past it source is not sent.

Credentials
-----------
Credentials follow the analysis. A run that chose its own provider uses its own key and model for every
feature, and a hosted or licensed run uses CodeBoarding's hosted model. A run whose provider the service
cannot call (a self-hosted endpoint) makes no model call at all: its results report what they can
without one, and it never falls back to the hosted model. Either way the service needs to know the
caller is this repository's run: a fresh GitHub Actions OIDC token (plus the license, the same bearer the
hosted proxy gets), or the run's GITHUB_TOKEN when the workflow cannot mint one.

Reuse
-----
A review that would send the same requests again (a rerun, a `/codeboarding` comment, a reopen) takes the
last run's answers instead. All three requests are built first, and the key is a digest of each input they
send, the service URL and who calls it (see results_key). Answers are kept, in SAVE_RESULTS_DIR, only when
asking again could not better them: short of `ok` only for reasons the request decides (see _final); the
next run of the pull request finds them in PREVIOUS_RESULTS_DIR and sends nothing when its own key is
equal. Anything missing, unreadable or for other inputs means asking the service, as a run without them
does; merge risk then goes as soon as its own request differs. The service tells no version before it
answers, so a new deployment at the same URL is not seen: the per-PR artifact expires with
warmstart_retention_days, and a push asks again.

Environment: CLOSED_FUNCTIONS_URL, REPOSITORY, PR_NUMBER, ARTIFACT_DIR, HEAD_ANALYSIS_PATH,
BASE_ANALYSIS_PATH, CHECKOUT_DIR, GITHUB_TOKEN, GITHUB_API_URL, GITHUB_OUTPUT, and optionally LICENSE_KEY,
CLOSED_FEATURES_SOURCE, LLM, MODEL, AGENT_MODEL, <PROVIDER>_API_KEY, <PROVIDER>_BASE_URL,
ACTIONS_ID_TOKEN_REQUEST_URL/_TOKEN, PREVIOUS_RESULTS_DIR, SAVE_RESULTS_DIR, and what the interface
process it starts reads. The interface step reads
CLOSED_FUNCTIONS_URL, CLOSED_FEATURES_SOURCE, MODE, REPOSITORY, CHECKOUT_DIR, STAGE_DIR, STORED_DIR,
BASE_SHA, BASE_ANALYSIS_PATH, BASE_STORE_NAME, and for a review HEAD_SHA, HEAD_ANALYSIS_PATH,
HEAD_STORE_NAME and ARTIFACT_DIR, with GITHUB_TOKEN, LICENSE_KEY, ACTIONS_ID_TOKEN_REQUEST_URL/_TOKEN and
GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import lzma
import os
import pickle
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))  # however this script was loaded
import dependency_evidence  # noqa: E402

# The service's limits on a request, which move with it. A Function URL takes 6 MB, measured after
# base64, and a compressed body goes through base64 on the way in: 4.5 MB of it arrives, and 5 MB is
# refused with a 413. Decompressed, the service refuses a feature request over 256 MiB and a problem
# history request over 32 MiB: MAX_BUNDLE_BYTES and MAX_BRIEFING_BYTES in licensing-aws
# closed_functions/handler.py. The compressed limit is the one the dependency evidence is defined against
# too, so it is kept with the evidence.
MAX_COMPRESSED_BYTES = dependency_evidence.MAX_COMPRESSED_BYTES
MAX_FEATURE_JSON_BYTES = 256 * 1024 * 1024
MAX_BRIEFING_JSON_BYTES = 32 * 1024 * 1024
# Changed files whose contents are sent at both commits; past this a feature reads diffs only.
MAX_FILES = 300
# A file larger than this is sent neither as a changed file's contents nor as source.
MAX_FILE_BYTES = 300_000
# Fixed hosts matching closed_functions/llm.py; never supplied by a remote service.
PROVIDER_HOSTS = {
    "ollama": "ollama.com",
    "openrouter": "openrouter.ai",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "aws_bedrock": "bedrock-runtime.{region}.amazonaws.com",
    "google": "generativelanguage.googleapis.com",
    "cerebras": "api.cerebras.ai",
    "deepseek": "api.deepseek.com",
    "glm": "open.bigmodel.cn",
    "kimi": "api.moonshot.cn",
    "vercel": "ai-gateway.vercel.sh",
    "orcarouter": "api.orcarouter.ai",
    "requesty": "router.requesty.ai",
    "opper": "api.opper.ai",
}
SOURCE_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".cs", ".csproj")
SOURCE_EXCLUDE = re.compile(r"(^|/)(node_modules|dist|build|vendor|__fixtures__|docs|public)/|\.min\.js$|\.d\.ts$")
MAX_SOURCE_BYTES = 16_000_000
# The review guide's request as sent, kept in the review artifact's closed/ directory (see keep_bundle).
BUNDLE_NAME = "bundle.json.xz"
# The service refuses a merge-risk request over 64 MiB of JSON: MAX_MERGE_RISK_BYTES in licensing-aws
# remote_analysis/handler.py.
MAX_MERGE_RISK_JSON_BYTES = 64 * 1024 * 1024
MERGE_RISK_NAME = "merge_risk.json"
MERGE_RISK_FIELDS = ("filename", "additions", "deletions", "patch")
# Merge risk keeps no request, so it compresses at xz's fast preset (about 60 MB/s, where 9e is 3 MB/s).
# A file list over this many times the compressed limit needs a better ratio than patches get at that
# preset, so its patches go before compressing rather than after.
MERGE_RISK_PRESET = 1
MERGE_RISK_PATCH_RATIO = 10
# Why the checklist did not run, worded for the log; a code the service adds later reads as itself.
MERGE_RISK_UNCHECKED = {
    "no_patches": "the diff was too large to send",
    "no_model": "no model was available to answer it",
    "quota": "the model's quota ran out",
    "timeout": "the model took too long to answer",
}
# The most the hidden line may take of the review comment, whose body GitHub caps at 65,536 characters.
MAX_MARKER_CHARS = 8_000
# The service parses and calls no model; past this the run stores an error document for the interface.
INTERFACE_TIMEOUT = 180
# The interface step's own bound, for evidence collection, git and the service call of every side together.
INTERFACE_STEP_SECONDS = 300
# Bump when interface_request changes what a request holds for the same analysis, tags and evidence rules
# (see interface_key).
INTERFACE_KEY_SCHEMA = 1
# The error codes the same request always gets again (licensing-aws's interface handler): with an interface,
# the only answers a rerun reuses rather than asks for again.
FINAL_ERRORS = ("too_many_entries", "over_budget")
# The interface request as sent, kept beside the answer in the interface store.
REQUEST_NAME = "request.json.xz"
# The most an error document's detail and its log line keep of the reason, "..." included.
MAX_DETAIL_CHARS = 500
# The newest hundred tag names, one page: the service keeps the versions they release for a package it
# publishes, and a version a product depends on is a recent one.
TAGS_QUERY = """
query($owner:String!,$name:String!){ repository(owner:$owner, name:$name){
  refs(refPrefix:"refs/tags/", first:100, orderBy:{field:TAG_COMMIT_DATE, direction:DESC}){ nodes{ name } } } }"""
INTERFACE_NAME = "interface.json"
INTERFACE_BASE_NAME = "interface.base.json"
# Bump when the guide's and architecture's fixed fields or the kept answers change shape (see results_key).
RESULTS_SCHEMA = 1
# The steps of the service's warnings engine that can fall back, each naming why (licensing-aws
# remote_analysis/pull_request/warnings/engine.py).
FALLBACK_STEPS = ("unchecked", "unhinted", "undecided", "unreviewed")
# Why a step fell back when the request itself decided it, so asking again gets the same: the run's own
# provider keeps its code from the specialists, and a file list without patches leaves no line to read.
# `no_model` is one only for a provider the service cannot call (see _settled).
REQUEST_CODES = ("own_model", "no_patches")


class Skip(Exception):
    """A step that did not happen, for a reason worth one line in the log."""


class TooLarge(Skip):
    """A request over one of the service's limits. Over the compressed one, `fits` is how much JSON the
    compression ratio just measured would bring under it."""

    def __init__(self, message: str, fits: int | None = None):
        super().__init__(message)
        self.fits = fits


# --- GitHub ---------------------------------------------------------------------------------------


def _github(
    path: str,
    accept: str = "application/vnd.github+json",
    *,
    method: str = "GET",
    payload=None,
    api: str | None = None,
    token: str | None = None,
    timeout: int = 30,
) -> bytes:
    """A GitHub API call: `path` under `api` (default GITHUB_API_URL), or a full URL."""
    api = (api or os.environ.get("GITHUB_API_URL", "https://api.github.com")).rstrip("/")
    request = Request(
        path if path.startswith("http") else f"{api}{path}",
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token or os.environ['GITHUB_TOKEN']}",
            "Accept": accept,
            "User-Agent": "codeboarding-action",
        },
    )
    with urlopen(request, timeout=timeout) as response:  # nosec B310 - GitHub API URL
        return response.read()


def _error_body(error: HTTPError) -> dict:
    """An error answer's JSON body, or {} when it has none. The body can be read once."""
    try:
        body = json.loads(error.read())
    except (ValueError, AttributeError, OSError):
        return {}
    return body if isinstance(body, dict) else {}


def _error_message(error: HTTPError) -> str:
    """The `message` of an error answer's JSON body, or "" when it has none."""
    return str(_error_body(error).get("message") or "")


def _github_json(path: str):
    return json.loads(_github(path))


def _diff(repo: str, base_sha: str, head_sha: str) -> list[dict]:
    """The files changed between the two analysed commits, in the shape of a pull request's files
    (the compare API returns the same fields), so a feature reads exactly what was analysed."""
    compared = _github_json(f"/repos/{repo}/compare/{base_sha}...{head_sha}")
    fields = ("filename", "status", "additions", "deletions", "changes", "patch", "previous_filename")
    return [{field: changed[field] for field in fields if field in changed} for changed in compared.get("files") or []]


def _contents(repo: str, sha: str, path: str) -> str | None:
    """A file's text at a commit, or None when GitHub has no such file or it is not UTF-8."""
    try:
        raw = _github(f"/repos/{repo}/contents/{quote(path)}?ref={sha}", accept="application/vnd.github.raw")
    except HTTPError:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


# --- Side documents -------------------------------------------------------------------------------


def call_graph(pickle_path: Path) -> dict:
    """A static_analysis.pkl's call graph as the service reads it: each node's file, span and whether
    it is a callback, and each call's site lines. A site's file is always its caller's and no reader
    takes the column, so neither is kept. The pickle holds CodeBoarding's own classes, which the
    installed engine provides."""
    with pickle_path.open("rb") as f:
        results = pickle.load(f)  # nosec B301 - written by this run's own analysis
    nodes, edges = {}, []
    for language in results.results.values():
        graph = language.cfg.graph
        for name, node in graph.nodes.items():
            nodes[name] = {
                "file": node.file_path,
                "start": node.line_start,
                "end": node.line_end,
                "cb": bool(node.is_callback_or_anonymous()),
            }
        for edge in graph.edges:
            edges.append({"s": edge.get_source(), "d": edge.get_destination(), "lines": _site_lines(edge)})
    return {"nodes": nodes, "edges": edges}


def _site_lines(edge) -> list:
    """The line of each place the call is made; a site may be a dict or an object."""
    sites = vars(edge).get("_call_sites") or []
    return [site.get("line") if isinstance(site, dict) else getattr(site, "line", None) for site in sites]


@dataclass(eq=False)
class _Row:
    """One row of a side document's file table: a method of the analysis, a call-graph node that is no
    method, or a method that is also a node."""

    name: str
    start: int | None
    end: int | None
    method: tuple | None  # (type, content_hash) for a method of the analysis
    callback: int = -1  # 1 or 0 once a graph node shares the row; -1 for a method that is no node
    number: int = -1  # the row's position across all files, set by _Table.number_rows

    def written(self, path: str) -> list:
        name = _short_name(self.name, path)
        if self.method is None:
            return [name, self.start, self.end, self.callback]
        return [name, self.start, self.end, *self.method, self.callback]


def _short_name(name: str, path: str) -> str:
    """A qualified name as a row writes it: `~.rest` when it is the file's dotted path plus `.rest`,
    and a leading `~` doubled so a name of its own that starts with one reads back unchanged."""
    stem = path.rsplit(".", 1)[0].replace("/", ".")
    if name.startswith(stem + "."):
        return "~" + name[len(stem) :]
    return "~" + name if name.startswith("~") else name


class _Table:
    """The rows of one side, per file: every method of the analysis, then every call-graph node, which
    shares the row of a method with its name."""

    def __init__(self, files: dict):
        self.rows_by_file: dict[str, list[_Row]] = {}
        self.row_of_key: dict[str, _Row] = {}
        self.methods_named: dict[str, list[tuple[str, _Row]]] = {}  # qualified name -> (file, row)
        self.row_of_node: dict[str, _Row] = {}
        self.row_count = 0
        for path, entry in files.items():
            for method in entry.methods:
                self._add_method(path, method)

    def _add_method(self, path: str, method) -> None:
        name = method.qualified_name
        row = _Row(name, start=method.start_line, end=method.end_line, method=(method.node_type, method.content_hash))
        self.rows_by_file.setdefault(path, []).append(row)
        self.row_of_key[f"{path}|{name}"] = row
        self.methods_named.setdefault(name, []).append((path, row))

    def add_node(self, name: str, node: dict) -> _Row:
        """The row of the method with the node's name, preferring the one in the node's file, or a new
        row for a node that is no method."""
        methods = self.methods_named.get(name) or []
        row = next((row for path, row in methods if path == node.get("file")), methods[0][1] if methods else None)
        if row is None:
            row = _Row(name, start=node.get("start"), end=node.get("end"), method=None)
            self.rows_by_file.setdefault(node.get("file") or "", []).append(row)
        row.callback = int(node["cb"])
        self.row_of_node[name] = row
        return row

    def number_rows(self) -> list:
        """Number the rows, files in path order and each file's rows by start line, and return the
        files as the document writes them: `[path, [row, ...]]`."""
        written = []
        for path in sorted(self.rows_by_file):
            rows = sorted(self.rows_by_file[path], key=lambda row: (row.start is None, row.start or 0, row.name))
            for row in rows:
                row.number = self.row_count
                self.row_count += 1
            written.append([path, [row.written(path) for row in rows]])
        return written

    def member(self, key: str) -> int | str:
        """A method's `path|qualified_name` key as a component member or edge end: its row number, or
        the key itself when the analysis lacks the method."""
        row = self.row_of_key.get(key)
        return key if row is None else row.number


def side_document(root, sub_analyses: dict, graph: dict) -> dict:
    """One commit's analysis, as Core parses it (the root and each component's sub-analysis by id), and
    its call graph as the service reads them, each fact once. The service's bundle.expand_side turns it
    back into both, in every field a feature reads.

    - files: per file, rows for the analysis's methods `[name, start, end, type, content_hash, cb]`
      and for call-graph nodes that are no method `[name, start, end, cb]`. A method and the graph node of
      the same name share a row; cb is -1 for a method that is no graph node. A name under its file's
      dotted path is written `~.rest`. Rows are numbered in order across files; `unplaced` continues the
      numbering for call ends that are no node.
    - graph_spans: `[row, start, end]` for a node whose span is not its method's.
    - calls: per caller, `[callee, line, ...]`, one line per call site.
    - components: `[id, name, description, parent, members, relations]` in tree order. Members are rows
      (a key where the analysis lacks the method), or null for a parent holding exactly its children's.
    - extra_edges: the analysis's edges that are no call. The rest repeat the calls: on crate one of
      149,316 is not a call."""
    table = _Table(root.files)
    spans = []
    for name, node in (graph.get("nodes") or {}).items():
        row = table.add_node(name, node)
        if (row.start, row.end) != (node.get("start"), node.get("end")):
            spans.append((row, node.get("start"), node.get("end")))
    files = table.number_rows()
    calls, unplaced = _calls(graph.get("edges") or [], table)
    called = {(caller, callee) for caller, callees in calls for callee, *_ in callees}
    edges = {(table.member(source), table.member(target)) for source, target in _analysis_edges(root, sub_analyses)}
    return {
        "version": 1,
        "files": files,
        "unplaced": unplaced,
        "graph_spans": [[row.number, start, end] for row, start, end in spans],
        "components": _components(root, sub_analyses, table),
        "relations": _relations(root.components_relations),
        "calls": calls,
        "extra_edges": sorted(edges - called, key=repr),
    }


def _calls(edges: list[dict], table: _Table) -> tuple[list, list[str]]:
    """The calls grouped by caller, `[caller, [[callee, line, ...], ...]]` in row order, and the call
    ends that are no node, numbered after the last row."""
    number_of = {name: row.number for name, row in table.row_of_node.items()}
    unplaced: list[str] = []
    by_caller: dict[int, list] = {}
    for edge in edges:
        for name in (edge["s"], edge["d"]):
            if name not in number_of:
                number_of[name] = table.row_count + len(unplaced)
                unplaced.append(name)
        by_caller.setdefault(number_of[edge["s"]], []).append([number_of[edge["d"]], *edge["lines"]])
    return [[caller, by_caller[caller]] for caller in sorted(by_caller)], unplaced


def _components(root, sub_analyses: dict, table: _Table) -> list:
    """The component tree in pre-order, each `[id, name, description, parent, members, relations]`.
    A parent's members are null when they are exactly its children's, which the service rebuilds."""
    flat = _flatten(root, sub_analyses)
    children: list[list[int]] = [[] for _ in flat]
    for position, (_, parent, _) in enumerate(flat):
        if parent >= 0:
            children[parent].append(position)
    members = [
        [
            table.member(f"{group.file_path}|{method.qualified_name}")
            for group in component.file_methods
            for method in group.methods
        ]
        for component, _, _ in flat
    ]
    written = []
    for position, (component, parent, relations) in enumerate(flat):
        from_children = set().union(*(members[child] for child in children[position]))
        implied = children[position] and set(members[position]) == from_children
        written.append(
            [
                component.component_id,
                component.name,
                component.description,
                parent,
                None if implied else members[position],
                _relations(relations),
            ]
        )
    return written


def _flatten(root, sub_analyses: dict) -> list[tuple[object, int, list]]:
    """The component tree in pre-order, each component with its parent's position (-1 at the top) and
    the relations among its children."""
    flat: list[tuple[object, int, list]] = []

    def visit(analysis, parent: int) -> None:
        for component in analysis.components:
            sub_analysis = sub_analyses.get(component.component_id)
            flat.append((component, parent, sub_analysis.components_relations if sub_analysis else []))
            if sub_analysis is not None:
                visit(sub_analysis, len(flat) - 1)

    visit(root, -1)
    return flat


def _relations(relations: list) -> list:
    """Each relation as `[src_id, dst_id, label]`."""
    return [[relation.src_id, relation.dst_id, relation.relation] for relation in relations]


def _analysis_edges(root, sub_analyses: dict):
    """Every method edge of every relation in the analysis, top level and nested, as `path|qualified_name`
    keys."""
    for analysis in (root, *sub_analyses.values()):
        for relation in analysis.components_relations:
            for edge in relation.all_edges:
                yield _method_key(edge.source), _method_key(edge.target)


def _method_key(reference) -> str:
    return f"{reference.reference_file or ''}|{reference.qualified_name}"


# --- Collecting the inputs ------------------------------------------------------------------------


def collect(env: dict) -> dict:
    """The files both requests send, named as the service reads them."""
    repo, pr = env["REPOSITORY"], int(env["PR_NUMBER"])
    head_analysis, base_analysis = Path(env["HEAD_ANALYSIS_PATH"]), Path(env["BASE_ANALYSIS_PATH"])
    metadata = json.loads((Path(env["ARTIFACT_DIR"]) / "metadata.json").read_text())
    head_sha = metadata["head_sha"]
    # The analysis compared against the merge base, so that is the base every feature reads too.
    base_sha = metadata.get("merge_base_sha") or metadata.get("base_sha")
    for analysis_path in (head_analysis, base_analysis):
        pickle_path = analysis_path.parent / "static_analysis.pkl"
        if not pickle_path.is_file():
            raise Skip(f"no call graph at {pickle_path}")

    pull = _github_json(f"/repos/{repo}/pulls/{pr}")
    commits = _github_json(f"/repos/{repo}/pulls/{pr}/commits?per_page=100")
    changed = _diff(repo, base_sha, head_sha)
    contents = _changed_contents(repo, changed, Path(env["CHECKOUT_DIR"]), head_sha, base_sha)
    return {
        "head.json": _side(head_analysis),
        "base.json": _side(base_analysis),
        "metadata.json": json.dumps({"base_sha": base_sha, "head_sha": head_sha, "pr_number": str(pr)}),
        "pr.json": json.dumps(
            {
                "title": pull.get("title") or "",
                "body": pull.get("body") or "",
                "headRefOid": head_sha,
                "commits": [(commit.get("commit") or {}).get("message", "").split("\n")[0] for commit in commits],
            }
        ),
        "pr-files.json": json.dumps(changed),
        "files.json": json.dumps(contents),
    }


def _side(analysis_path: Path) -> str:
    """The side document of the commit whose analysis this is; its call graph lies beside it."""
    root, sub_analyses = read_analysis(analysis_path)
    graph = call_graph(analysis_path.parent / "static_analysis.pkl")
    return json.dumps(side_document(root, sub_analyses, graph), separators=(",", ":"))


def read_analysis(analysis_path: Path) -> tuple:
    """The analysis as the installed engine parses it: the root and each component's sub-analysis by id.
    The run analysed both commits with that engine, so both are in the format it reads."""
    from diagram_analysis.analysis_json import parse_unified_analysis

    return parse_unified_analysis(json.loads(analysis_path.read_text()))


def _changed_contents(repo: str, changed: list[dict], checkout: Path, head_sha: str, base_sha: str) -> dict:
    """The first MAX_FILES changed files at both commits, keyed `<sha>:<path>`: the head from the
    checkout, the base from GitHub. A file over MAX_FILE_BYTES or not UTF-8 is left out."""
    contents: dict[str, str] = {}
    for change in changed[:MAX_FILES]:
        if change.get("status") != "removed":
            text = _checkout_text(checkout, change["filename"])
            if text is not None:
                contents[f"{head_sha}:{change['filename']}"] = text
        if change.get("status") != "added":
            base_name = change.get("previous_filename") or change["filename"]
            text = _contents(repo, base_sha, base_name)
            if text is not None and len(text.encode()) <= MAX_FILE_BYTES:
                contents[f"{base_sha}:{base_name}"] = text
    return contents


def _checkout_text(checkout: Path, name: str) -> str | None:
    """A checked-out file's text, or None when it is unsafe to read, over MAX_FILE_BYTES or not UTF-8."""
    try:
        path = _checkout_file(checkout, name)
        if path.stat().st_size <= MAX_FILE_BYTES:
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        pass
    return None


def _checkout_file(checkout: Path, name: str) -> Path:
    """Reject traversal and symlinks (including parent directories) before reading source."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise OSError("path outside checkout")
    path = checkout
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise OSError("symlink in checkout")
    return path


def source_allowed(env: dict) -> bool:
    """Whether the workflow lets the service read this repository's source (`closed_features_source`)."""
    return env.get("CLOSED_FEATURES_SOURCE", "true").strip().lower() != "false"


def collect_source(env: dict) -> tuple[str | None, str | None]:
    """Tracked architecture source, within fixed size and extension limits, or an omission reason."""
    if not source_allowed(env):
        return None, "turned off by the workflow"
    checkout = Path(env["CHECKOUT_DIR"])
    listed = subprocess.run(["git", "-C", str(checkout), "ls-files", "-z"], capture_output=True, check=True).stdout
    total = 0
    files: dict[str, str] = {}
    for name in listed.decode("utf-8", "replace").split("\0"):
        if not name or not name.endswith(SOURCE_EXTENSIONS) or SOURCE_EXCLUDE.search(name):
            continue
        try:
            path = _checkout_file(checkout, name)
            size = path.stat().st_size
            if size > MAX_FILE_BYTES or not path.is_file():
                continue
            files[name] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        total += size
        if total > MAX_SOURCE_BYTES:
            return None, f"its source is over the {MAX_SOURCE_BYTES / 1e6:.0f} MB limit"
    return json.dumps(files), None


# --- Credentials ----------------------------------------------------------------------------------


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)  # its dataclass looks its own module up while it is defined
    spec.loader.exec_module(sys.modules[spec.name])
    return sys.modules[spec.name]


def _relay():
    return _load("oidc_relay", Path(__file__).with_name("oidc_relay.py"))


def _api_key(env: dict, llm: str) -> str:
    """The key as the analysis read it, so a pasted `VAR="..."` that worked there works here too."""
    check = _load("credential_check", Path(__file__).parent / "action" / "credential_check.py")
    inputs = check.load_table()["providers"].get(llm, {}).get("inputs", {})
    env_var = inputs.get(f"{llm}_api_key", f"{llm.upper()}_API_KEY")
    return check._clean_key(env.get(f"{llm.upper()}_API_KEY", ""), env_var)


def model_headers(env: dict) -> dict[str, str]:
    """What tells the service which model this run uses. Nothing for a hosted or licensed run, which
    use CodeBoarding's model and settings as they stand. A run's own provider sends its key and model;
    one the service cannot reach sends its name alone, which the service reads as "no model here", so a
    run that chose its own provider is never sent to ours. A base URL elsewhere is a provider the
    service cannot reach: it calls fixed hosts only."""
    llm = env.get("LLM", "").strip().lower()
    if llm in ("", "hosted", "license"):
        return {}
    key = _api_key(env, llm)
    base_url = env.get(f"{llm.upper()}_BASE_URL", "").strip()
    host = PROVIDER_HOSTS.get(llm)
    if host and llm == "aws_bedrock":
        host = host.format(region=env.get("AWS_BEDROCK_REGION", "").strip())
    if not key or not host or (base_url and urlparse(base_url).hostname != host):
        return {"x-llm-provider": llm}
    headers = {"x-llm-api-key": key, "x-llm-provider": llm}
    if env.get(f"{llm.upper()}_REGION", "").strip():
        headers["x-llm-region"] = env[f"{llm.upper()}_REGION"].strip()
    # The analysis's own order, so a run's remote features use its analysis model.
    model = env.get("AGENT_MODEL", "").strip() or env.get("MODEL", "").strip()
    if model:
        headers["x-llm-model"] = model
    return headers


def _bearer(env: dict) -> dict[str, str]:
    url, token = env.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""), env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not url or not token:
        # Without `id-token: write` the run's own token proves the same thing: it can read this
        # repository. It carries no license, so the owner's free bucket pays.
        return {"Authorization": f"Bearer {env['GITHUB_TOKEN']}"}
    relay = _relay()
    license_file = None
    if env.get("LICENSE_KEY", "").strip():
        license_file = Path(env.get("RUNNER_TEMP", "/tmp")) / "codeboarding-guide-license.txt"
        license_file.write_text(env["LICENSE_KEY"].strip())
    try:
        config = relay.RelayConfig(
            upstream_base_url="", id_token_request_url=url, id_token_request_token=token, license_file=license_file
        )
        return {"Authorization": relay._authorization(config)}
    finally:
        if license_file is not None:
            license_file.unlink(missing_ok=True)


# --- Requests -------------------------------------------------------------------------------------


def _send(url: str, body: bytes, headers: dict[str, str], timeout: int) -> bytes:
    """The answer's bytes as the service sent them; an error answer raises HTTPError."""
    request = Request(
        url,
        data=body,
        headers={**headers, "Content-Type": "application/x-xz", "User-Agent": "codeboarding-action"},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:  # nosec B310 - service URL from workflow configuration
        return response.read()


def _post(url: str, body: bytes, headers: dict[str, str], timeout: int = 600) -> dict:
    try:
        return json.loads(_send(url, body, headers, timeout))
    except HTTPError as error:
        reason = f"the service answered {error.code}: {_error_message(error) or error.reason}"
        if error.code == 402:
            raise Skip(reason) from error
        raise RuntimeError(reason) from error


def _encode(body: dict, max_json_bytes: int, what: str = "bundle", preset: int = 9 | lzma.PRESET_EXTREME) -> bytes:
    """The request as sent, xz-compressed JSON, or TooLarge when it is over either of the service's
    limits. The JSON is measured before compressing it, which is the slow part, and it is compressed once."""
    text = json.dumps(body).encode()
    if len(text) > max_json_bytes:
        raise TooLarge(f"its {what} is {len(text) / 1e6:.0f} MB of JSON, over the service's limit")
    data = lzma.compress(text, preset=preset)
    if len(data) > MAX_COMPRESSED_BYTES:
        message = f"its {what} is {len(data) / 1e6:.1f} MB compressed, over the service's limit"
        raise TooLarge(message, fits=len(text) * MAX_COMPRESSED_BYTES // len(data))
    return data


def feature_bodies(ctx: dict, env: dict) -> tuple[dict, dict | None]:
    """The review guide's request body, which architecture sends too when there is no source, and
    architecture's with source when there is. The first says why source is missing, which only
    architecture reads."""
    print("Journey analysis: preparing the analysis bundle.")
    inputs = collect(env)
    try:
        source, why = collect_source(env)
    except Exception as error:
        source, why = None, f"reading it failed: {type(error).__name__}"
    body = {"version": 1, "repo": ctx["repo"], "pr": ctx["pr"], "files": inputs}
    missing = (why or "the source was not collected") if source is None else "the repository is too large to send"
    with_source = None if source is None else {**body, "files": {**inputs, "source.json": source}}
    return {**body, "omitted": {"source.json": missing}}, with_source


def _requests(shared: dict, with_source: dict | None) -> tuple[bytes, bytes]:
    """The review guide's request and architecture's, compressed one after the other. The shared body is
    compressed once; architecture's with source only when there is source, and the shared one stands in
    when it does not fit. TooLarge when not even the shared one fits."""
    data = _encode(shared, MAX_FEATURE_JSON_BYTES)
    if with_source is None:
        return data, data
    try:
        return data, _encode(with_source, MAX_FEATURE_JSON_BYTES)
    except TooLarge:
        return data, data


def _no_architecture(ctx: dict, status: str, reason: str) -> dict:
    """Preserve the architecture envelope even when the request cannot complete."""
    return {
        "feature": "architecture",
        "schema": 2,
        "status": status,
        "repo": ctx["repo"],
        "pr": ctx["pr"],
        "headSha": ctx["head"],
        "generator": None,
        "coverage": None,
        "data": None,
        "reason": reason,
    }


def keep_bundle(artifact: Path, data: bytes | None) -> None:
    """Save the review guide's request, the very bytes sent, as closed/bundle.json.xz, so the guide can
    be generated again later from the same inputs. A missing or oversized body is left out with one
    line in the log; this never fails the run or changes the guide."""
    try:
        if not data:
            raise Skip("no request body")
        if len(data) > MAX_COMPRESSED_BYTES:
            raise Skip(f"{len(data) / 1e6:.1f} MB is over the service's limit")
        path = artifact / "closed" / BUNDLE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except Exception as error:
        print(f"::notice::review-guide bundle not saved: {error}")


def run_review_guide(service_url: str, data: bytes, headers: dict, artifact: Path) -> str | None:
    """Write the guide the service returned and return its status (`ok`, or `partial` when some journeys
    could not be written), or None when there is no guide."""
    try:
        if "x-llm-provider" in headers and "x-llm-api-key" not in headers:
            raise Skip("the service cannot call this run's provider")
        keep_bundle(artifact, data)
        # Allow the 20-minute journey Lambda to finish and return its response.
        print("Journey analysis: sending /v1/review-guide request; waiting for the service response.")
        answer = _post(f"{service_url.rstrip('/')}/v1/review-guide", data, headers, timeout=21 * 60)
        guide = answer.get("guide")
        if not isinstance(guide, dict):
            raise ValueError("the service returned no guide")
        (artifact / "review_guide.json").write_text(json.dumps(guide, ensure_ascii=False, indent=1))
        journeys = guide.get("journeys")
        count = f" ({len(journeys)} journeys)" if isinstance(journeys, list) else ""
        print(f"Journey analysis: saved review_guide.json{count}.")
        return answer.get("status")
    except Exception as error:
        print(f"::notice::review-guide {'skipped' if isinstance(error, Skip) else 'failed'}: {error}")
        return None


def run_architecture(service_url: str, ctx: dict, data: bytes, headers: dict) -> dict:
    try:
        answer = _post(f"{service_url.rstrip('/')}/v1/architecture", data, headers)
        envelope = answer.get("envelope")
        if not isinstance(envelope, dict) or envelope.get("status") not in ("ok", "partial", "skipped", "failed"):
            raise ValueError("the service returned no architecture result")
        return envelope
    except Exception as error:
        return _no_architecture(ctx, "skipped" if isinstance(error, Skip) else "failed", str(error))


def merge_risk_pull(ctx: dict) -> tuple[str, str, list[dict]]:
    """The pull request's title, description and changed files as GitHub lists them (at most 3,000, a very large
    file without its patch), or Skip when the head moved on, since a newer run answers for that head."""
    files: list[dict] = []
    for page in range(1, 31):
        listed = _github_json(f"/repos/{ctx['repo']}/pulls/{ctx['pr']}/files?per_page=100&page={page}")
        files += [{field: changed.get(field) for field in MERGE_RISK_FIELDS} for changed in listed]
        if len(listed) < 100:
            break
    pull = _github_json(f"/repos/{ctx['repo']}/pulls/{ctx['pr']}")
    if pull["head"]["sha"] != ctx["head"]:
        raise Skip("the pull request moved on to a newer head")
    return pull.get("title") or "", pull.get("body") or "", files


def merge_risk_line(result: dict) -> str | None:
    """The review comment's hidden merge-risk line, for the web platform's dashboard. Compact JSON with
    `<`, `>` and `=` escaped, so nothing in it can end the comment (no `>`, so no `-->`) or match the
    status line's `key=value` reader; a JSON parser reads the escapes back. It carries what the level
    needs (the checklist's sensitive yeses, size, the reasons' codes) and leaves the explanations to
    the artifact. None when it would be over MAX_MARKER_CHARS, since a comment has room for 65,536
    characters in all."""
    compact = {
        "v": 2,
        "head": result["headSha"],
        "checked": result["checklist"] is not None,
        "sensitive": result["sensitive"],
        "srcLines": result["facts"]["srcLines"],
        "sourceFiles": result["facts"]["sourceFiles"],
        "reasons": [
            {"level": reason["level"], "code": reason["code"], "params": reason.get("params") or {}}
            for reason in result["reasons"]
        ],
    }
    text = json.dumps(compact, separators=(",", ":"))
    for char in "<>=":
        text = text.replace(char, f"\\u{ord(char):04x}")
    line = f"<!-- codeboarding:merge_risk {text} -->"
    return line if len(line) <= MAX_MARKER_CHARS else None


def merge_risk_request(ctx: dict, title: str, description: str, files: list[dict], with_patches: bool) -> bytes:
    """The merge-risk request, compressed at MERGE_RISK_PRESET. Its patches go when the workflow turns
    source off, or when the file list is over either limit with them: before compressing when the JSON
    alone is over MERGE_RISK_PATCH_RATIO times the compressed limit. Sizes and paths count without them."""
    body = {
        "version": 2,
        "repo": ctx["repo"],
        "pr": ctx["pr"],
        "title": title,
        "description": description,
        "files": files,
    }
    if with_patches:
        clearly_over = MERGE_RISK_PATCH_RATIO * MAX_COMPRESSED_BYTES
        try:
            return _encode(body, min(MAX_MERGE_RISK_JSON_BYTES, clearly_over), "file list", MERGE_RISK_PRESET)
        except TooLarge:
            pass
    without_patches = [{**file, "patch": None} for file in files]
    return _encode({**body, "files": without_patches}, MAX_MERGE_RISK_JSON_BYTES, "file list", MERGE_RISK_PRESET)


def prepared_merge_risk(ctx: dict, env: dict) -> bytes:
    """The merge-risk request as it is sent, from the pull request as GitHub lists it now."""
    title, description, files = merge_risk_pull(ctx)
    source = source_allowed(env)
    # With source off the description stays on the runner too: it can quote code.
    return merge_risk_request(ctx, title, description if source else "", files, source)


def run_merge_risk(service_url: str, ctx: dict, headers: dict, env: dict, artifact: Path, prepared) -> None:
    """Merge risk at this head, sending `prepared` (the future of prepared_merge_risk), written to
    closed/merge_risk.json and handed to the review comment as the step's `merge_risk_line` output. It needs
    neither the analysis nor the guide, so it runs whatever happens to them, and a failure is one line in
    the log."""
    try:
        data = prepared.result()
        source = source_allowed(env)
        answer = _post(f"{service_url.rstrip('/')}/v1/merge-risk", data, headers, timeout=120)
        if not isinstance(answer, dict) or not isinstance(answer.get("facts"), dict):
            raise ValueError("the service returned no merge-risk facts")
        for fact in ("srcLines", "sourceFiles", "patches"):
            if fact not in answer["facts"]:
                raise ValueError(f"the service returned merge-risk facts without {fact}")
        if answer.get("status") not in ("ok", "partial"):
            raise ValueError(f"the service returned merge-risk status {answer.get('status')!r}")
        for field in ("reasons", "sensitive"):
            if not isinstance(answer.get(field), list):
                raise ValueError(f"the service returned no merge-risk {field} list")
        for reason in answer["reasons"]:
            if not isinstance(reason, dict) or "level" not in reason or "code" not in reason:
                raise ValueError("the service returned a merge-risk reason without a level and a code")
        if not all(isinstance(question, str) for question in answer["sensitive"]):
            raise ValueError("the service returned a merge-risk sensitive question that is not a string")
        checklist = answer.get("checklist")
        if checklist is not None and not isinstance(checklist, dict):
            raise ValueError("the service returned a merge-risk checklist that is not an object")
        result = {
            "feature": "merge-risk",
            "schema": 2,
            "repo": ctx["repo"],
            "pr": ctx["pr"],
            "headSha": ctx["head"],
            "status": answer["status"],
            "facts": answer["facts"],
            "checklist": checklist,
            # Verbatim, so keys the line does not read (an engine id, relatedTo) reach the artifact.
            "reasons": answer["reasons"],
            "sensitive": answer["sensitive"],
        }
        for step in FALLBACK_STEPS:
            if isinstance(answer.get(step), str):
                result[step] = answer[step]
        if "unchecked" in result:
            code = result["unchecked"]
            why = MERGE_RISK_UNCHECKED.get(code, code) if source else "source is off for this workflow"
            print(f"::notice::merge-risk checklist did not run ({why}): the level reads as not assessed")
        elif result["facts"]["patches"] != "all":
            print("::notice::merge-risk read some of the patches: GitHub left some out")
        # Both are built before either is written, so the artifact and the comment never disagree.
        line, stored = merge_risk_line(result), json.dumps(result, ensure_ascii=False, indent=1)
        path = artifact / "closed" / MERGE_RISK_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(stored)
        if line is None:
            print(f"::notice::merge-risk line left out of the comment: over {MAX_MARKER_CHARS} characters")
        elif env.get("GITHUB_OUTPUT"):
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"merge_risk_line={line}\n")
    except Exception as error:
        print(f"::notice::merge-risk {'skipped' if isinstance(error, Skip) else 'failed'}: {error}")


# --- Interface ------------------------------------------------------------------------------------


@dataclass
class Side:
    """One commit's interface in the interface step. `role` is `head` for a review's head and `base` for its
    merge base or for the commit sync analysed, as the analysis store names them (resolve-cache-keys.sh);
    `name` is its name in the interface store, empty where nothing is stored (a fork's run, GitHub
    Enterprise Server), and `stored` what the store held for it, by `final` and `partial` (see
    stored_interface). `answer` is set last, once the side is read: a side the step's bound stops has
    none, and keeps the request it got to."""

    role: str
    sha: str
    analysis: Path
    name: str
    stored: dict
    key: dict | None = None
    request: bytes | None = None
    answer: bytes | None = None
    reused: bool = False


def interface_request(repo: str, sha: str, tags: list[str] | None, checkout: Path, analysis_path: Path) -> tuple:
    """The interface request for the commit checked out at `checkout`, before it is encoded, and the dependency
    evidence it carries, cut until the request as sent fits the service's limits. When the analysis alone is
    over them, encoding says so."""

    # The service reads only which component holds each file, so the rest of the analysis stays here.
    root, sub_analyses = read_analysis(analysis_path)

    def components(scope) -> list[dict]:
        return [
            {
                "component_id": component.component_id,
                "file_methods": [{"file_path": group.file_path} for group in component.file_methods],
                "components": (
                    components(sub_analyses[component.component_id]) if component.component_id in sub_analyses else []
                ),
            }
            for component in scope.components
        ]

    analysis = json.dumps({"components": components(root)})

    def request(evidence: dict) -> dict:
        files = {"analysis.json": analysis, "dependency-evidence.json": json.dumps(evidence, separators=(",", ":"))}
        return {"version": 1, "repo": repo, "sha": sha, **({} if tags is None else {"tags": tags}), "files": files}

    evidence = dependency_evidence.collect(checkout, lambda evidence: dependency_evidence.fits(request(evidence)))
    return request(evidence), evidence


def repository_tags(env: dict) -> list[str] | None:
    """The repository's newest hundred tag names, sorted, so an unchanged repository sends the same list.
    None when GitHub does not give them: the request then says nothing about releases, where an empty
    list would say there are none."""
    owner, name = env["REPOSITORY"].split("/", 1)
    url = env.get("GITHUB_GRAPHQL_URL") or f"{env.get('GITHUB_API_URL', 'https://api.github.com')}/graphql"
    payload = {"query": TAGS_QUERY, "variables": {"owner": owner, "name": name}}
    try:
        answer = json.loads(_github(url, method="POST", payload=payload, token=env["GITHUB_TOKEN"]))
        return sorted(ref["name"] for ref in answer["data"]["repository"]["refs"]["nodes"])
    except Exception as error:
        print(f"Interface: sending no tags, reading them failed: {type(error).__name__}: {error}")
        return None


def interface_key(service_url: str, tags: list[str] | None, analysis: Path) -> dict:
    """What decides a side's request beyond its commit and tree, which its store's name holds: the service
    asked, the tags sent, the analysis whose component tree it carries, and the rules its evidence is
    collected and cut by (dependency_evidence.py, limits included). Built without collecting anything, so a
    rerun decides on it first."""
    return {
        "schema": INTERFACE_KEY_SCHEMA,
        "service": service_url,
        "tags": tags,
        "analysis": hashlib.sha256(analysis.read_bytes()).hexdigest(),
        "evidence": hashlib.sha256(Path(dependency_evidence.__file__).read_bytes()).hexdigest(),
    }


def fits(answer: bytes, extractor: str | None) -> bool:
    """Whether `answer` can stand beside an interface from `extractor` (None: beside anything). A review
    compares its two sides, so an interface must come from the same extractor; an error document has none to
    differ."""
    return extractor is None or _extractor(answer) in (None, extractor)


def read_interface(side: Side, service_url: str, env: dict, checkout, tags, headers, extractor=None) -> None:
    """Fills in `side`, deciding on its key (interface_key) before any work: an equal key whose stored final
    answer fits `extractor` is that answer, reused with nothing checked out or sent; an equal key without one
    sends the stored request again as it is; any other checks the commit out (`checkout(sha)`, a context
    manager of its path), collects its evidence and sends a new request. `headers()` is called only when a
    request goes out. An error answer raises HTTPError, for failed_interface."""
    side.key = interface_key(service_url, tags, side.analysis)
    final, partial = side.stored.get("final"), side.stored.get("partial")
    if final and final["key"] == side.key and fits(final["answer"], extractor):
        side.reused, side.answer = True, final["answer"]
        print(f"Interface: reused the stored interface of {side.sha[:7]}: its inputs are unchanged.")
        return
    kept = next((stored for stored in (final, partial) if stored and stored["key"] == side.key), None)
    if kept:
        side.request = kept["request"]
        print(f"Interface: sending the stored request of {side.sha[:7]} again.")
    else:
        if last := final or partial:
            changed = sorted(
                part for part in side.key.keys() | last["key"].keys() if side.key.get(part) != last["key"].get(part)
            )
            print(f"Interface: the stored interface of {side.sha[:7]} was for other inputs ({', '.join(changed)}).")
        with checkout(side.sha) as path:
            body, evidence = interface_request(env["REPOSITORY"], side.sha, tags, path, side.analysis)
        side.request = _encode(body, dependency_evidence.MAX_JSON_BYTES, "request", dependency_evidence.PRESET)
        if left_out := evidence["left_out"]:
            shown = ", ".join(left_out[:5]) + (", ..." if len(left_out) > 5 else "")
            total = len(evidence["paths"])
            print(
                f"Interface: {len(left_out)} of {total} paths' evidence left out of {side.sha[:7]}'s request: {shown}"
            )
    answer = _send(f"{service_url}/v1/interface", side.request, headers(), INTERFACE_TIMEOUT)
    if not is_interface(json.loads(answer), side.sha):
        raise ValueError(f"the service returned no interface of {side.sha[:7]}")
    side.answer = answer


def is_interface(document, sha: str) -> bool:
    """Whether `document` is an interface of `sha`, and not the error document stored when there was none."""
    return isinstance(document, dict) and isinstance(document.get("extractor"), str) and document.get("sha") == sha


def failed_interface(repo: str, sha: str, error: Exception) -> bytes:
    """The error document (error_document) stored in place of the interface of `sha` that the service did
    not give. Its code is the service's own when its error answer named one (too_many_entries, over_budget,
    auth, failed, ...) and request_failed for anything else: an error answer that names none, an answer that
    is no interface or a broken error answer (too_many_entries without its family), a network failure, a
    request that could not be built. A refused caller and a request not sent (Skip: too large, no token)
    are a plain line in the log, the rest a notice."""
    body = _error_body(error) if isinstance(error, HTTPError) else {}
    named = body.get("error") if isinstance(body.get("error"), str) else ""
    if named == "too_many_entries" and not isinstance(body.get("family"), str):
        # The service always names the family with this code, so an answer without it is a broken one.
        error = ValueError(f"the service answered {error.code} too_many_entries without a family")
    if not isinstance(error, HTTPError):
        code, family = "request_failed", None
        detail = str(error) if isinstance(error, Skip) else f"{type(error).__name__}: {error}"
    elif named == "too_many_entries":
        code, family = named, body["family"]
        detail = f"too many {family} entries to read (the service answered {error.code})"
    else:
        code, family, message = named or "request_failed", None, body.get("message")
        message = message if message is None or isinstance(message, str) else json.dumps(message, ensure_ascii=False)
        detail = f"the service answered {error.code}: {message or named or error.reason}"
    quiet = isinstance(error, Skip) or isinstance(error, HTTPError) and error.code in (401, 402, 403, 404)
    return error_document(repo, sha, code, detail, family, quiet)


def error_document(repo: str, sha: str, code: str, detail: str, family: str | None = None, quiet=False) -> bytes:
    """The error document stored in place of an interface, after one line in the log, a notice unless
    `quiet`: {"repo", "sha", "error", "detail"}, where `error` is `code` and `detail` one line for people, at
    most MAX_DETAIL_CHARS. too_many_entries alone also carries the service's `family`, after `error`, for
    readers to name it."""
    detail = " ".join(detail.split())
    if len(detail) > MAX_DETAIL_CHARS:
        detail = detail[: MAX_DETAIL_CHARS - 3] + "..."
    print(f"{'' if quiet else '::notice::'}Interface of {sha[:7]} failed, storing its error document: {code}: {detail}")
    named = {} if family is None else {"family": family}
    return json.dumps({"repo": repo, "sha": sha, "error": code, **named, "detail": detail}).encode()


@contextmanager
def _worktree(env: dict, sha: str):
    """A checkout of `sha`: the merge base's that review-generate-baseline.sh left, when it is at that
    commit and unchanged, or else a worktree of the checkout, fetched first when the shallow checkout does
    not hold the commit."""
    left = Path(env.get("RUNNER_TEMP") or tempfile.gettempdir()) / "codeboarding-review" / "base"
    if left.is_dir():
        git_left = ["git", "-C", str(left)]
        head = subprocess.run([*git_left, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        if head == sha and not subprocess.run([*git_left, "diff", "--quiet", "HEAD"], capture_output=True).returncode:
            yield left
            return
    git = ["git", "-C", env["CHECKOUT_DIR"]]
    if subprocess.run([*git, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode:
        auth = base64.b64encode(f"x-access-token:{env['GITHUB_TOKEN']}".encode()).decode()
        remote = f"{env.get('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}/{env['REPOSITORY']}.git"
        # The header goes in the environment, never the command line an error would print.
        config = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader"}
        config["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {auth}"
        fetch = [*git, "fetch", "-q", "--depth=1", remote, sha]
        if subprocess.run(fetch, env={**os.environ, **config}, capture_output=True, timeout=300).returncode:
            raise RuntimeError(f"could not fetch {sha[:7]}")
    path = Path(tempfile.mkdtemp(prefix="codeboarding-interface-", dir=env.get("RUNNER_TEMP")))
    try:
        subprocess.run([*git, "worktree", "add", "-q", "--detach", str(path), sha], capture_output=True, check=True)
        yield path
    finally:
        # Whatever stopped it, the step's bound included, git keeps no worktree of it: the bound's SIGALRM
        # waits until this is done.
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        try:
            subprocess.run([*git, "worktree", "remove", "--force", str(path)], capture_output=True)
            shutil.rmtree(path, ignore_errors=True)
            subprocess.run([*git, "worktree", "prune"], capture_output=True)
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})


def is_final(answer: bytes, sha: str) -> bool:
    """Whether the same request asked again could not change `answer`: an interface of `sha`, or an error the
    request itself decides (FINAL_ERRORS). Anything else, a timeout, an outage or a refused caller, is asked
    again by the next run."""
    document = json.loads(answer)
    return is_interface(document, sha) or document.get("error") in FINAL_ERRORS


def _extractor(answer: bytes) -> str | None:
    """The extractor an interface came from; None for an error document."""
    return json.loads(answer).get("extractor")


def stored_interface(directory: Path) -> dict | None:
    """What the interface store held, as fetch-interface.sh downloaded it to `directory`: the key of its request
    (interface_key), the request as sent and the answer. None when nothing was fetched or it cannot be read."""
    try:
        return {
            "key": json.loads((directory / "metadata.json").read_text())["key"],
            "request": (directory / REQUEST_NAME).read_bytes(),
            "answer": (directory / INTERFACE_NAME).read_bytes(),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def handed_on(side: Side, extractor: str | None = None) -> bytes:
    """What this run hands on for a read side: its answer when that is final, else the store's final answer
    when it fits `extractor`, since a final answer is never replaced by one that is not, else its answer."""
    final = side.stored.get("final")
    if side.reused or is_final(side.answer, side.sha) or not (final and fits(final["answer"], extractor)):
        return side.answer
    return final["answer"]


class OutOfTime(BaseException):
    """The interface step's own bound ran out. A BaseException, so no `except Exception` on the way swallows it
    and reads on."""


def _out_of_time(_signum, _frame):
    raise OutOfTime(f"no interface within the step's {INTERFACE_STEP_SECONDS} seconds")


def _guide_and_architecture(
    pool, service_url: str, ctx: dict, headers: dict, artifact: Path, bodies
) -> tuple[str | None, dict]:
    """Ask for the guide and architecture side by side, from `bodies` (the future of feature_bodies), and
    return the guide's status and architecture's envelope, which records why when neither request went out."""
    try:
        guide_request, architecture_request = _requests(*bodies.result())
    except TooLarge as error:
        print(f"::notice::review-guide skipped: {error}")
        return None, _no_architecture(ctx, "skipped", str(error))
    except Exception as error:
        reason = f"collecting inputs failed: {type(error).__name__}: {error}"
        print(f"::notice::review-guide failed: {reason}")
        return None, _no_architecture(ctx, "failed", reason)
    guide = pool.submit(run_review_guide, service_url, guide_request, headers, artifact)
    architecture = pool.submit(run_architecture, service_url, ctx, architecture_request, headers)
    return guide.result(), architecture.result()


# --- Reuse ----------------------------------------------------------------------------------------


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def merge_risk_digest(prepared) -> str | None:
    """The digest of the merge-risk request as sent, from `prepared` (the future of prepared_merge_risk),
    or None when there is none; run_merge_risk then says why."""
    try:
        return hashlib.sha256(prepared.result()).hexdigest()
    except Exception:
        return None


def results_key(env: dict, service_url: str, headers: dict, bodies, merge_risk: str | None) -> dict | None:
    """What the three requests send, one digest per input, so an equal key means the service would be asked
    exactly the same: each file of the guide's body (both side documents, metadata.json, pr.json,
    pr-files.json, files.json), the source architecture adds or why it is missing, and merge risk's request
    as sent (`merge_risk`, see merge_risk_digest). Then where the requests go and who calls: CodeBoarding's
    hosted model, a license, the run's own provider (its model, not its key) or one the service cannot
    reach. The bearer changes on every run and is left out, and the service tells no version before it
    answers. None when an input could not be had; each feature then says why."""
    try:
        shared, with_source = bodies.result()
    except Exception:
        return None
    if merge_risk is None:
        return None
    if "x-llm-provider" in headers:
        caller = "own provider" if "x-llm-api-key" in headers else "unreachable provider"
    else:  # the license goes only beside an OIDC token (see _bearer)
        names = ("LICENSE_KEY", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        caller = "license" if all(env.get(name, "").strip() for name in names) else "hosted"
    return {
        "schema": RESULTS_SCHEMA,
        "service": service_url.rstrip("/"),
        "caller": caller,
        "model": {
            name: value for name, value in headers.items() if name in ("x-llm-provider", "x-llm-region", "x-llm-model")
        },
        **{name: _digest(text) for name, text in shared["files"].items()},
        # The source, or why it is missing: off, unreadable or too large.
        "source.json": _digest(
            with_source["files"]["source.json"] if with_source else shared["omitted"]["source.json"]
        ),
        "merge-risk": merge_risk,
    }


def _settled(answer: dict | None, unreachable: bool) -> bool:
    """Whether asking again could not better architecture's or merge risk's `answer`: `ok`, or `partial` only
    for reasons the request itself decides. Each step that fell back names why (FALLBACK_STEPS): REQUEST_CODES,
    and `no_model` when the service cannot call the run's provider, come again on the same request; `quota`,
    `timeout`, `model_error` and a `no_model` of a caller it can reach are asked again. What else makes
    architecture partial is measured from the request: files it could not read in one run, checks that the
    missing source or the changed languages rule out, a check that fails on these inputs."""
    if not answer or answer.get("status") not in ("ok", "partial"):
        return False
    codes = REQUEST_CODES + (("no_model",) if unreachable else ())
    return all(answer[step] in codes for step in FALLBACK_STEPS if step in answer)


def _final(key: dict, guide_status: str | None, architecture: dict, merge_risk: dict | None) -> bool:
    """Whether the answers are as complete as asking again could make them: a guide that is `ok`, or none
    when the service cannot call the run's provider, and architecture and merge risk settled (see _settled)."""
    unreachable = key["caller"] == "unreachable provider"
    return (
        (guide_status == "ok" or (unreachable and guide_status is None))
        and _settled(architecture, unreachable)
        and _settled(merge_risk, unreachable)
    )


def stored_key(env: dict) -> dict | None:
    """The key the last run's answers were kept under, or None, saying why when there are some, when none
    were fetched or they cannot be read. Nothing from a run on a fork reaches PREVIOUS_RESULTS_DIR (see
    fetch-state.sh)."""
    if not env.get("PREVIOUS_RESULTS_DIR"):
        return None
    try:
        stored = json.loads((Path(env["PREVIOUS_RESULTS_DIR"]) / "metadata.json").read_text())
        if stored.get("kind") != "service" or not isinstance(stored.get("key"), dict):
            raise ValueError("not a review-service bundle")
        return stored["key"]
    except Exception as error:
        print(
            f"::notice::Asking the review service: its last answers could not be read ({type(error).__name__}: {error})."
        )
        return None


def reuse_results(env: dict, stored: dict | None, key: dict | None, artifact: Path) -> bool:
    """Put the last run's answers into this review when they were kept under this very key (`stored`, see
    stored_key), and hand on its merge-risk line. False, saying why, when they are for other inputs or cannot
    be read. Every file is read and checked before any is written, so answers that cannot be used leave
    nothing behind in the review."""
    if stored is None or key is None:
        return False
    changed = sorted(part for part in key.keys() | stored.keys() if key.get(part) != stored.get(part))
    if changed:
        print(f"::notice::Asking the review service: its last answers were for other inputs ({', '.join(changed)}).")
        return False
    previous = Path(env["PREVIOUS_RESULTS_DIR"])
    try:
        names = [Path("review_guide.json")] if (previous / "review_guide.json").is_file() else []
        names += sorted(path.relative_to(previous) for path in (previous / "closed").rglob("*") if path.is_file())
        kept = {name: (previous / name).read_bytes() for name in names}
        guide = kept.get(Path("review_guide.json"))
        if guide is not None and not isinstance(json.loads(guide), dict):
            raise ValueError("the guide is not an object")
        architecture = json.loads(kept[Path("closed", "architecture.json")])
        merge_risk = json.loads(kept[Path("closed", MERGE_RISK_NAME)])
        # Only a complete guide is kept, so one that is there is `ok`.
        if not _final(key, "ok" if guide is not None else None, architecture, merge_risk):
            raise ValueError("the answers are not complete")
        line = merge_risk_line(merge_risk)
        for name, data in kept.items():
            (artifact / name).parent.mkdir(parents=True, exist_ok=True)
            (artifact / name).write_bytes(data)
    except Exception as error:
        print(
            f"::notice::Asking the review service: its last answers could not be read ({type(error).__name__}: {error})."
        )
        return False
    if line is not None and env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"merge_risk_line={line}\n")
    print(
        "::notice::Reused the review service's answers from this pull request's last run: nothing it depends on changed."
    )
    return True


def keep_results(env: dict, key: dict | None, artifact: Path, guide_status: str | None) -> None:
    """Stage this review's answers, under their key, for the next run of the pull request: only when they
    are final (see _final), so one that is partial, skipped or failed for any other reason is asked again."""
    if not env.get("SAVE_RESULTS_DIR"):
        return
    kept = Path(env["SAVE_RESULTS_DIR"])
    try:
        # A fixed path: a second use of the action in one job must not publish the first one's answers.
        shutil.rmtree(kept, ignore_errors=True)
        guide, merge_risk = artifact / "review_guide.json", artifact / "closed" / MERGE_RISK_NAME
        architecture = json.loads((artifact / "closed" / "architecture.json").read_text())
        # merge_risk.json is written only when the service answered.
        risk = json.loads(merge_risk.read_text()) if merge_risk.is_file() else None
        if key is None or not _final(key, guide_status if guide.is_file() else None, architecture, risk):
            return
        shutil.copytree(artifact / "closed", kept / "closed")
        if guide.is_file():
            shutil.copy2(guide, kept / "review_guide.json")
        (kept / "metadata.json").write_text(json.dumps({"kind": "service", "key": key}, indent=1))
    except Exception as error:
        print(f"::notice::The review service's answers were not kept for the next run: {type(error).__name__}: {error}")


def start_interface(env: dict) -> subprocess.Popen:
    """The review's interface step (interface_step) in a process of its own, started before the review
    service's requests and waited for after them, so the review waits for it no longer than for them. Its
    own process: the SIGALRM that bounds it needs a main thread."""
    return subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve()), "interface"], env=env)


def main(env: dict | None = None) -> int:
    env = dict(os.environ if env is None else env)
    interface = start_interface(env)
    try:
        return _review_service(env)
    finally:
        interface.wait()


def _review_service(env: dict) -> int:
    try:
        artifact = Path(env["ARTIFACT_DIR"])
        metadata = json.loads((artifact / "metadata.json").read_text())
        ctx = {"repo": env["REPOSITORY"], "pr": int(env["PR_NUMBER"]), "head": metadata.get("head_sha")}
        service_url = env["CLOSED_FUNCTIONS_URL"]
        if not service_url.strip():
            return 0
        key, guide_status = None, None
        try:
            # The run's own provider for every feature: its model decides, and its code reaches no
            # other model. Headers that cannot be built fail them all rather than fall back to ours.
            headers = {**_bearer(env), **model_headers(env)}
        except Exception as error:  # every request needs them, so each feature says it did not run
            reason = f"getting credentials failed: {type(error).__name__}: {error}"
            print(f"::notice::merge-risk failed: {reason}")
            print(f"::notice::review-guide failed: {reason}")
            architecture = _no_architecture(ctx, "failed", reason)
        else:
            with ThreadPoolExecutor(max_workers=3) as pool:
                # Every request is built first, side by side: the key is made of them.
                prepared = pool.submit(prepared_merge_risk, ctx, env)
                bodies = pool.submit(feature_bodies, ctx, env)
                stored, merge_risk = stored_key(env), merge_risk_digest(prepared)
                # Kept answers for another merge-risk request cannot be reused, so merge risk is sent at
                # once rather than after the analysis's inputs.
                sent = stored is None or merge_risk is None or stored.get("merge-risk") != merge_risk
                if sent:
                    pool.submit(run_merge_risk, service_url, ctx, headers, env, artifact, prepared)
                key = results_key(env, service_url, headers, bodies, merge_risk)
                if reuse_results(env, stored, key, artifact):
                    keep_results(env, key, artifact, "ok")  # only an `ok` guide is kept
                    return 0
                if not sent:
                    pool.submit(run_merge_risk, service_url, ctx, headers, env, artifact, prepared)
                guide_status, architecture = _guide_and_architecture(pool, service_url, ctx, headers, artifact, bodies)
        path = artifact / "closed" / "architecture.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(architecture, ensure_ascii=False, indent=1))
        if architecture["status"] not in ("ok", "partial"):
            print(f"::notice::architecture {architecture['status']}: {architecture.get('reason')}")
        keep_results(env, key, artifact, guide_status)
    except Exception as error:  # never fail the review over a remote feature
        print(f"::warning::Running the remote features failed: {type(error).__name__}: {error}")
    return 0


def stage_interface(side: Side, directory: Path, extractor: str | None, outputs: dict) -> bytes:
    """Lays out a read side in `directory` and returns its interface.json, what this run hands on (handed_on).
    When this run asked the service and the side has a name, `directory` is also what the interface store
    keeps: the request as sent, the answer, and metadata.json with the request's key. `outputs` then gets
    `<role>_store`, the name to store it under: the side's name for a final answer, `<name>-partial` for any
    other, so it never replaces a final one."""
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    answer = handed_on(side, extractor)
    (directory / INTERFACE_NAME).write_bytes(answer)
    if answer != side.answer:
        print(f"::notice::Interface of {side.sha[:7]}: kept the stored one, this run's answer is not final.")
        return answer
    if not side.reused and is_interface(json.loads(answer), side.sha):
        print(f"Interface: read the interface of {side.sha[:7]}.")
    if side.name and side.request is not None:
        (directory / REQUEST_NAME).write_bytes(side.request)
        metadata = {"kind": "interface", "commit": side.sha, "key": side.key}
        (directory / "metadata.json").write_text(json.dumps(metadata, indent=1))
        outputs[f"{side.role}_store"] = side.name if is_final(answer, side.sha) else f"{side.name}-partial"
    return answer


def interface_step(env: dict | None = None) -> int:
    """`remote_features.py interface`: the interface of each commit this run analysed, read after its analysis
    is stored, so a slow or failing service never costs the analysis. Sync reads the commit it analysed, as
    a step of its own; a review its head and then its merge base, in a process the review-service step starts
    beside its requests (start_interface). A review skips the base when the head has no interface, since
    there is nothing to compare it with, and asks for the head again when the base came from another
    extractor than a stored head. The whole step is bound by INTERFACE_STEP_SECONDS, with one SIGALRM:
    a side it stops is its error document, a side already read keeps its answer. Each side lands in
    STAGE_DIR/interface-<side> (see stage_interface for what is stored): its interface.json is what this
    run hands on, which delivery commits and a review copies into its artifact as closed/interface.json and
    closed/interface.base.json, the latter only beside a head from the same extractor. Sync sends only an
    OIDC token, since its GITHUB_TOKEN can write to the repository. Without source nothing is read. Always
    exits 0."""
    env = dict(os.environ if env is None else env)
    if not source_allowed(env):
        print("Interface skipped: source is off for this workflow")
        return 0
    outputs: dict[str, str] = {}
    try:
        service_url, review = env["CLOSED_FUNCTIONS_URL"].strip().rstrip("/"), env["MODE"] == "review"
        repo, stage, fetched = env["REPOSITORY"], Path(env["STAGE_DIR"]), Path(env["STORED_DIR"])
        here = lambda _sha: nullcontext(Path(env["CHECKOUT_DIR"]))  # noqa: E731
        there = lambda sha: _worktree(env, sha)  # noqa: E731

        def side(role: str) -> Side:
            stored = ((kind, stored_interface(fetched / role / kind)) for kind in ("final", "partial"))
            prefix = role.upper()
            return Side(
                role,
                env[f"{prefix}_SHA"],
                Path(env[f"{prefix}_ANALYSIS_PATH"]),
                env.get(f"{prefix}_STORE_NAME", ""),
                {kind: kept for kind, kept in stored if kept},
            )

        def headers() -> dict:
            if not review and not (
                env.get("ACTIONS_ID_TOKEN_REQUEST_URL") and env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
            ):
                raise Skip("the job cannot mint an OIDC token; add `id-token: write` to its permissions")
            return _bearer(env)

        def read(this: Side, checkout, tags, extractor=None) -> None:
            try:
                read_interface(this, service_url, env, checkout, tags, headers, extractor)
            except Exception as error:
                this.answer = failed_interface(repo, this.sha, error)

        head, base = (side("head"), side("base")) if review else (None, side("base"))
        started = [base] if not review else [head]
        previous = signal.signal(signal.SIGALRM, _out_of_time)
        try:
            try:
                signal.setitimer(signal.ITIMER_REAL, INTERFACE_STEP_SECONDS)
                tags = repository_tags(env)
                if not review:
                    read(base, here, tags)
                else:
                    read(head, here, tags)
                    if (extractor := _extractor(handed_on(head))) is not None:
                        started.append(base)
                        read(base, there, tags, extractor)
                        if (other := _extractor(handed_on(base, extractor))) not in (None, extractor):
                            head = side("head")
                            started.append(head)
                            read(head, here, tags, other)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
        # Outside the disarm, so an alarm that rings before it still lands here, where it only fills in the
        # sides that have no answer yet.
        except OutOfTime as error:
            for stopped in started:
                if stopped.answer is None:
                    stopped.answer = failed_interface(repo, stopped.sha, error)
        finally:
            signal.signal(signal.SIGALRM, previous)
        if not review:
            stage_interface(base, stage / "interface-base", None, outputs)
            return 0
        closed = Path(env["ARTIFACT_DIR"]) / "closed"
        closed.mkdir(parents=True, exist_ok=True)
        answer = stage_interface(head, stage / "interface-head", None, outputs)
        (closed / INTERFACE_NAME).write_bytes(answer)
        if base not in started:
            print("Base interface skipped: the head's interface failed")
            return 0
        extractor = _extractor(answer)
        answer = stage_interface(base, stage / "interface-base", extractor, outputs)
        if extractor is not None and fits(answer, extractor):
            (closed / INTERFACE_BASE_NAME).write_bytes(answer)
        else:
            print("Base interface left out: the head's interface is from another extractor, or failed")
    except Exception as error:  # never fail the run over the interface
        print(f"::notice::interface failed: {type(error).__name__}: {error}")
    finally:
        if outputs and env.get("GITHUB_OUTPUT"):
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.writelines(f"{name}={value}\n" for name, value in outputs.items())
    return 0


def interface_limits() -> dict:
    """The limits the collector and the service must share (SPEC §4, Limits)."""
    return {
        "max_compressed_bytes": dependency_evidence.MAX_COMPRESSED_BYTES,
        "max_json_bytes": dependency_evidence.MAX_JSON_BYTES,
        "max_path_chars": dependency_evidence.MAX_PATH_CHARS,
        "manifests": sorted(dependency_evidence.MANIFEST_NAMES),
        "lockfiles": sorted(dependency_evidence.LOCKFILE_NAMES),
        "code": sorted(dependency_evidence.CODE),
        "test_paths": dependency_evidence.TESTS.pattern,
        "config_files": sorted((*dependency_evidence.CONFIG_NAMES, dependency_evidence.HELM_VALUES_NAME)),
        "env_reads": sorted(dependency_evidence.ENV_READS),
        "step_words": sorted(dependency_evidence.STEP_WORDS),
        "route_exports": sorted(dependency_evidence.ROUTE_EXPORTS),
        "address_literal": dependency_evidence.ADDRESS_LITERAL.pattern,
    }


def interface_request_command(argv: list[str]) -> int:
    """`interface-request <checkout> --repo <owner/name> --sha <sha> [--tags <tags.json>] [--analysis
    <analysis.json>]` writes the request POST /v1/interface would get for that checkout, before compression,
    and `interface-request --limits` the limits (SPEC §4). JSON on stdout and exit 0; a refusal is written
    as {"error": ...} and exits 1. Whatever the code prints on the way goes to stderr."""
    parser = argparse.ArgumentParser(prog="remote_features.py interface-request")
    parser.add_argument("checkout", nargs="?", type=Path)
    parser.add_argument("--repo")
    parser.add_argument("--sha")
    parser.add_argument("--tags", type=Path, help="a JSON list of tag names; without it the request has no tags")
    parser.add_argument("--analysis", type=Path, help="default: <checkout>/.codeboarding/analysis.json")
    parser.add_argument("--limits", action="store_true")
    args = parser.parse_args(argv)
    try:
        with redirect_stdout(sys.stderr):
            if args.limits:
                document = interface_limits()
            else:
                if not (args.checkout and args.repo and args.sha):
                    raise ValueError("a checkout, --repo and --sha are required")
                tags = None if args.tags is None else json.loads(args.tags.read_text(encoding="utf-8"))
                if tags is not None and not (isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)):
                    raise ValueError("--tags must hold a JSON list of tag names")
                analysis = args.analysis or args.checkout / ".codeboarding" / "analysis.json"
                document, _evidence = interface_request(args.repo, args.sha, tags, args.checkout, analysis)
                # Refused as a run would refuse it.
                _encode(document, dependency_evidence.MAX_JSON_BYTES, "request", dependency_evidence.PRESET)
        status = 0
    except Exception as error:
        document, status = {"error": f"{type(error).__name__}: {error}"}, 1
    sys.stdout.write(json.dumps(document, indent=2) + "\n")
    return status


if __name__ == "__main__":
    if sys.argv[1:2] == ["interface-request"]:
        sys.exit(interface_request_command(sys.argv[2:]))
    sys.exit(interface_step() if sys.argv[1:] == ["interface"] else main())
