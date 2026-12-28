#!/usr/bin/env python3
"""Ask the CodeBoarding service for a pull request's review guide, with its Flow review.

Runs after the review analysis, and nothing here fails the run. POST /v1/review-guide answers with
the guide, whose `flowReview` holds the review's status and findings. The review artifact gets two files
from it: review_guide.json, the guide without `flowReview`, and findings.json, that review with the
repository, pull request and head it describes (see save_guide). The request, exactly as sent, is stored
as closed/bundle.json.xz, so a guide can be generated again from the same inputs.

This pull request's warmstart pointer (GUIDE_STATE) keeps the latest guide and the latest complete
review or nonempty partial review. Only the sticky comment uses the separate map of risk titles.
The request sends them independently, each with the diff
from the commit it was made for: the guide as `previous`, so the service can repair the journeys, and
the review as `previousWarnings`, so findings keep their IDs. Each is sent only when it answers for this
repository and this pull request, and was made for an earlier commit than this head.

What a request sends
--------------------
One JSON object of named files, compressed with xz:

- head.json and base.json: one side document per commit (see side_document). It holds what the
  service reads from that commit's analysis.json and call graph (static_analysis.pkl), each fact once:
  the methods and graph nodes as one table per file, the calls, the component tree, and the few
  analysis edges that are no call. Analyses are read through the installed engine's parser, never as a
  document, so whatever format the pinned release writes is read.
- metadata.json: the review artifact's metadata, with the merge base as the base.
- pr.json: the pull request's title, body, head commit and commit subjects.
- pr-files.json: the files changed between the two analysed commits, as GitHub's compare API lists them.
- files.json: those files' contents at both commits, keyed `<sha>:<path>`.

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
  JSON, measured first because that is cheap, against MAX_FEATURE_JSON_BYTES, then the xz once against MAX_COMPRESSED_BYTES. The JSON limit is 62 times
  the compressed one, so the cheap check already turns away whatever could only fit at better than 62:1.
  These bundles compress about 10:1, but no tighter cut-off holds for every request.
- xz at this preset takes about 700 MB and seconds per 10 MB, so the request is compressed once.
- MAX_FILES: how many changed files have their contents sent; past it the guide reads diffs only.
- MAX_FILE_BYTES: a larger file's contents are not sent.

Credentials
-----------
Credentials follow the analysis. A run that chose its own provider uses its own key and model, and a
hosted or licensed run uses CodeBoarding's hosted model. A run whose provider the service cannot call
(a self-hosted endpoint) sends no request: the service would refuse it, and it never falls back to the
hosted model. Either way the service needs to know the caller is this repository's run: a fresh GitHub
Actions OIDC token (plus the license, the same bearer the hosted proxy gets), or the run's GITHUB_TOKEN
when the workflow cannot mint one.

Environment: CLOSED_FUNCTIONS_URL, REPOSITORY, PR_NUMBER, ARTIFACT_DIR, HEAD_ANALYSIS_PATH,
BASE_ANALYSIS_PATH, CHECKOUT_DIR, GITHUB_TOKEN, GITHUB_API_URL, and optionally GUIDE_STATE, LICENSE_KEY,
LLM, MODEL, AGENT_MODEL, <PROVIDER>_API_KEY, <PROVIDER>_BASE_URL, ACTIONS_ID_TOKEN_REQUEST_URL/_TOKEN.
"""

from __future__ import annotations

import importlib.util
import json
import lzma
import os
import pickle
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

# The service's limits on a request, which move with it. A Function URL takes 6 MB, measured after
# base64, and a compressed body goes through base64 on the way in: 4.5 MB of it arrives, and 5 MB is
# refused with a 413. Decompressed, the service refuses a guide request over 256 MiB:
# MAX_BUNDLE_BYTES in licensing-aws remote_analysis/handler.py.
MAX_COMPRESSED_BYTES = 4_300_000
MAX_FEATURE_JSON_BYTES = 256 * 1024 * 1024
# Changed files whose contents are sent at both commits; past this the guide reads diffs only.
MAX_FILES = 300
# A changed file larger than this is not sent.
MAX_FILE_BYTES = 300_000
# Fixed hosts matching licensing-aws remote_analysis/llm.py; never supplied by a remote service.
PROVIDER_HOSTS = {
    "openrouter": "openrouter.ai",
    "openai": "api.openai.com",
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
# The review guide's request as sent, kept in the review artifact's closed/ directory (see keep_bundle).
BUNDLE_NAME = "bundle.json.xz"
# The review artifact's guide, without its Flow review, and that review's findings on their own. An
# artifact or saved state from before the rename holds them as LEGACY_FINDINGS_NAME, which is still read.
GUIDE_NAME = "review_guide.json"
FINDINGS_NAME = "findings.json"
LEGACY_FINDINGS_NAME = "warnings.json"
MAX_CARRIED_FINDINGS = 6
# The most of the push since the previous guide that is sent; the service reads no more.
MAX_DELTA_CHARS = 18_000
SHA = re.compile(r"[0-9a-f]{40}")


class Skip(Exception):
    """A step that did not happen, for a reason worth one line in the log."""


class TooLarge(Skip):
    """A request over one of the service's limits."""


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


def _error_message(error: HTTPError) -> str:
    """The `message` of an error answer's JSON body, or "" when it has none."""
    try:
        return str(json.loads(error.read()).get("message") or "")
    except (ValueError, AttributeError, OSError):
        return ""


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
        "metadata.json": json.dumps({**metadata, "base_sha": base_sha, "head_sha": head_sha, "pr_number": str(pr)}),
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
    if not key or not host or (base_url and urlparse(base_url).hostname != host):
        return {"x-llm-provider": llm}
    headers = {"x-llm-api-key": key, "x-llm-provider": llm}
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


def _post(url: str, body: bytes, headers: dict[str, str], timeout: int = 600) -> dict:
    request = Request(
        url,
        data=body,
        headers={**headers, "Content-Type": "application/x-xz", "User-Agent": "codeboarding-action"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:  # nosec B310 - service URL from workflow configuration
            return json.loads(response.read())
    except HTTPError as error:
        reason = f"the service answered {error.code}: {_error_message(error) or error.reason}"
        if error.code == 402:
            raise Skip(reason) from error
        raise RuntimeError(reason) from error


def _encode(body: dict, max_json_bytes: int, what: str = "bundle") -> bytes:
    """The request as sent, xz-compressed JSON, or TooLarge when it is over either of the service's
    limits. The JSON is measured before compressing it, which is the slow part, and it is compressed once."""
    text = json.dumps(body).encode()
    if len(text) > max_json_bytes:
        raise TooLarge(f"its {what} is {len(text) / 1e6:.0f} MB of JSON, over the service's limit")
    data = lzma.compress(text, preset=9 | lzma.PRESET_EXTREME)
    if len(data) > MAX_COMPRESSED_BYTES:
        message = f"its {what} is {len(data) / 1e6:.1f} MB compressed, over the service's limit"
        raise TooLarge(message)
    return data


def _is_ancestor(env: dict, old: str, head: str) -> bool:
    result = subprocess.run(
        ["git", "-C", env["CHECKOUT_DIR"], "merge-base", "--is-ancestor", old, head],
        check=False,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _delta(env: dict, old: str, head: str) -> str:
    """The diff pushed from commit `old` to this head, cut to what the service reads."""
    delta = subprocess.check_output(
        ["git", "-C", env["CHECKOUT_DIR"], "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv"]
        + ["--no-renames", "--stat", "-p", "-U2", old, head, "--"],
        stderr=subprocess.DEVNULL,
    )
    # One extra character lets the service distinguish an exact fit from a clipped push.
    return delta.decode(errors="replace")[: MAX_DELTA_CHARS + 1]


def _usable(path: Path, ctx: dict) -> dict | None:
    """Only store history we would send back for this repository and pull request."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("headSha"), str) or not SHA.fullmatch(data["headSha"]):
        return None
    source = data
    if path.name == GUIDE_NAME:
        if data.get("version") != 3 or not isinstance(data.get("journeys"), list):
            return None
        source = data.get("provenance")
    else:
        findings, issues = data.get("findings"), data.get("issues")
        if not isinstance(findings, list) or not isinstance(issues, list):
            return None
        carried = data.get("carried", [])
        if not isinstance(carried, list) or len(carried) > MAX_CARRIED_FINDINGS:
            return None
        ids = {f["id"] for f in findings + carried if isinstance(f, dict) and isinstance(f.get("id"), str)}
        if len(ids) != len(findings) + len(carried):
            return None
        if data.get("status") == "partial":
            if not issues or not findings:
                return None
        elif data.get("status") != "ok" or issues or carried:
            return None
    if not isinstance(source, dict) or type(source.get("pr")) is not int:
        return None
    return data if (source.get("repo"), source["pr"]) == (ctx["repo"], ctx["pr"]) else None


def _risk_titles(review: dict) -> dict:
    return {
        f["id"]: f["title"]
        for f in review["findings"] + review.get("carried", [])
        if f.get("kind") == "risk" and isinstance(f.get("title"), str) and f["title"]
    }


def _seen_risks(state: Path, saved: dict) -> dict:
    try:
        seen = json.loads((state / "seen-risks.json").read_text())
        if isinstance(seen, dict) and all(isinstance(title, str) for title in seen.values()):
            return seen
    except (OSError, ValueError):
        pass
    # Older pointers contain only the last review.
    return _risk_titles(saved)


def _stage_pointer(ctx: dict, env: dict, artifact: Path) -> None:
    stage = Path(env["STAGE_DIR"])
    metadata = stage / "head/metadata.json"
    if not metadata.is_file() and env.get("CURRENT") == "true":
        metadata = Path(env["HEAD_FOUND"]) / "metadata.json"
    if not metadata.is_file():
        return
    pointer = stage / "pointer"
    pointer.mkdir(exist_ok=True)
    shutil.copyfile(metadata, pointer / "metadata.json")
    state = Path(env["GUIDE_STATE"])
    (pointer / LEGACY_FINDINGS_NAME).unlink(missing_ok=True)
    for name in (GUIDE_NAME, FINDINGS_NAME):
        current = _usable(artifact / name, ctx)
        saved = _saved(env, name, ctx)
        if not current or current["headSha"] != ctx["head"]:
            current = saved
            if name == FINDINGS_NAME and saved:
                (pointer / "seen-risks.json").write_text(json.dumps(_seen_risks(state, saved)))
        elif name == FINDINGS_NAME:
            titles = {}
            if saved and env.get("FRESH_ANALYSIS") != "true" and _is_ancestor(env, saved["headSha"], ctx["head"]):
                titles = _seen_risks(state, saved)
                (stage / "previous-risks.json").write_text(json.dumps(titles))
                if current["status"] == "partial":
                    # Keep one review's worth of omitted IDs, newest first, outside the published findings.
                    seen = {f["id"] for f in current["findings"]}
                    omitted = [f for f in saved["findings"] + saved.get("carried", []) if f["id"] not in seen]
                    if omitted:
                        current["carried"] = omitted[:MAX_CARRIED_FINDINGS]
            (pointer / "seen-risks.json").write_text(json.dumps(titles | _risk_titles(current)))
        if current:
            (pointer / name).write_text(json.dumps(current))
        else:
            (pointer / name).unlink(missing_ok=True)
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print("pointer=true", file=output)


def _saved(env: dict, name: str, ctx: dict) -> dict | None:
    """The guide or findings this pull request's last run saved, under the name it used then."""
    state = Path(env["GUIDE_STATE"])
    saved = _usable(state / name, ctx)
    if saved is None and name == FINDINGS_NAME:
        saved = _usable(state / LEGACY_FINDINGS_NAME, ctx)
    return saved


def guide_request(ctx: dict, inputs: dict[str, str], env: dict) -> bytes:
    """The review guide's request, compressed once, with the previous guide and the previous
    warnings when each is usable, independently. Without both when they do not fit; TooLarge when even the
    request without them does not fit."""
    body = {"version": 1, "repo": ctx["repo"], "pr": ctx["pr"], "files": inputs}
    extra = {}
    if env.get("FRESH_ANALYSIS") == "true" or not env.get("GUIDE_STATE") or not SHA.fullmatch(ctx["head"] or ""):
        return _encode(body, MAX_FEATURE_JSON_BYTES)
    deltas = {}
    # previousWarnings is the service's name for the previous findings (licensing-aws /v1/review-guide).
    for key, name, what in (("previous", GUIDE_NAME, "guide"), ("previousWarnings", FINDINGS_NAME, "warnings")):
        saved = _saved(env, name, ctx)
        if not saved:
            continue
        old, head = saved["headSha"], ctx["head"]
        if old == head:
            print(f"Journey analysis: regenerating {what} for the same head.")
            continue
        if old not in deltas:
            try:
                deltas[old] = _delta(env, old, head) if _is_ancestor(env, old, head) else None
            except (OSError, subprocess.CalledProcessError):
                deltas[old] = None
            if deltas[old] is None:
                print(f"::notice::Cannot confirm history from {old[:7]} or read its diff; reviewing afresh")
        if deltas[old] is not None:
            print(f"Journey analysis: continuing from the {what} of {old[:7]}.")
            extra[key] = {"from": old, "to": head, what: saved, "delta": deltas[old]}
    if extra:
        try:
            return _encode({**body, **extra}, MAX_FEATURE_JSON_BYTES)
        except TooLarge as error:
            print(f"::notice::Previous guide and warnings left out: {error}")
    return _encode(body, MAX_FEATURE_JSON_BYTES)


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


def save_guide(artifact: Path, guide: dict) -> None:
    """The service's guide as two files in the review artifact: review_guide.json, the guide without its
    Flow review, and findings.json, that review with the repository, pull request and head it describes:
    `{repo, pr, headSha, status, issues, findings}`. A guide without a Flow review writes no
    findings.json: the change was not reviewed."""
    review = guide.get("flowReview")
    guide = {key: value for key, value in guide.items() if key != "flowReview"}
    (artifact / GUIDE_NAME).write_text(json.dumps(guide, ensure_ascii=False, indent=1))
    journeys = guide.get("journeys")
    count = f" ({len(journeys)} journeys)" if isinstance(journeys, list) else ""
    print(f"Journey analysis: saved {GUIDE_NAME}{count}.")
    if not isinstance(review, dict):
        print("::notice::Flow review missing: this change was not checked")
        return
    source = guide.get("provenance") or {}
    warnings = {
        "repo": source.get("repo"),
        "pr": source.get("pr"),
        "headSha": guide.get("headSha"),
        "status": review.get("status"),
        "issues": review.get("issues"),
        "findings": review.get("findings"),
    }
    (artifact / FINDINGS_NAME).write_text(json.dumps(warnings, ensure_ascii=False, indent=1))
    findings = warnings["findings"] if isinstance(warnings["findings"], list) else []
    if warnings["status"] == "ok":
        print(f"Flow review: {len(findings)} findings.")
    elif warnings["status"] == "partial":
        issues = ", ".join(map(str, warnings["issues"] or []))
        print(f"::notice::Flow review partial ({issues}): {len(findings)} findings")
    else:
        # Unchecked: no finding is not the same as no problem.
        print(f"::notice::Flow review {warnings['status'] or 'missing'}: this change was not checked")


def run_review_guide(service_url: str, data: bytes, headers: dict, artifact: Path) -> None:
    try:
        keep_bundle(artifact, data)
        # Allow the 20-minute journey Lambda to finish and return its response.
        print("Journey analysis: sending /v1/review-guide request; waiting for the service response.")
        answer = _post(f"{service_url.rstrip('/')}/v1/review-guide", data, headers, timeout=21 * 60)
        guide = answer.get("guide")
        if not isinstance(guide, dict):
            raise ValueError("the service returned no guide")
        save_guide(artifact, guide)
    except Exception as error:
        print(f"::notice::review-guide {'skipped' if isinstance(error, Skip) else 'failed'}: {error}")


def main(env: dict | None = None) -> int:
    env = dict(os.environ if env is None else env)
    ctx = None
    try:
        artifact = Path(env["ARTIFACT_DIR"])
        metadata = json.loads((artifact / "metadata.json").read_text())
        ctx = {"repo": env["REPOSITORY"], "pr": int(env["PR_NUMBER"]), "head": metadata.get("head_sha")}
        service_url = env["CLOSED_FUNCTIONS_URL"]
        if not service_url.strip():
            return 0
        try:
            # The run's own provider: its model decides, and its code reaches no other model. Headers
            # that cannot be built fail the guide rather than fall back to ours.
            headers = {**_bearer(env), **model_headers(env)}
        except Exception as error:
            print(f"::notice::review-guide failed: getting credentials failed: {type(error).__name__}: {error}")
            return 0
        if "x-llm-provider" in headers and "x-llm-api-key" not in headers:
            print("::notice::review-guide skipped: the service cannot call this run's provider")
            return 0
        try:
            print("Journey analysis: preparing the analysis bundle.")
            data = guide_request(ctx, collect(env), env)
        except TooLarge as error:
            print(f"::notice::review-guide skipped: {error}")
            return 0
        except Exception as error:
            print(f"::notice::review-guide failed: collecting inputs failed: {type(error).__name__}: {error}")
            return 0
        run_review_guide(service_url, data, headers, artifact)
    except Exception as error:  # never fail the review over the guide
        print(f"::warning::Requesting the review guide failed: {type(error).__name__}: {error}")
    finally:
        if env.get("STAGE_DIR") and ctx:
            try:
                _stage_pointer(ctx, env, artifact)
            except (OSError, ValueError, KeyError) as error:
                print(f"::notice::Could not stage review history ({type(error).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
