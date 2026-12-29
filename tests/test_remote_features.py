"""Direct endpoint, source and provider contracts for the optional review requests."""

import importlib.util
import json
import lzma
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "remote_features.py"
_SPEC = importlib.util.spec_from_file_location("remote_features", _SCRIPT)
remote_features = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = remote_features
_SPEC.loader.exec_module(remote_features)

INPUTS = {"head.json", "base.json", "metadata.json", "pr.json", "pr-files.json", "files.json"}
FLOW_REVIEW = {
    "status": "ok",
    "issues": [],
    "findings": [{"id": "refund-twice", "kind": "risk", "category": "product", "title": "t", "anchors": []}],
}
GUIDE = {
    "version": 3,
    "headSha": "H",
    "journeys": [{"id": "J1"}],
    "provenance": {"repo": "o/r", "pr": 7},
    "flowReview": FLOW_REVIEW,
}
# What the review artifact holds: the guide without its Flow review, and that review on its own.
SAVED_GUIDE = {key: value for key, value in GUIDE.items() if key != "flowReview"}
WARNINGS = {"repo": "o/r", "pr": 7, "headSha": "H", **FLOW_REVIEW}


def _step_script():
    """The shell block of the guide step in action.yml."""
    action = (_SCRIPT.parent.parent / "action.yml").read_text(encoding="utf-8")
    step = action[action.index("- name: Generate review journeys and Flow review") :]
    lines = step[step.index("      run: |\n") :].splitlines()[1:]
    return "\n".join(line[8:] for line in lines[: next(i for i, l in enumerate(lines) if not l.startswith("        "))])


def _run_step(**env):
    """Runs the guide step's shell block without a service URL, so only its staging runs."""
    base = {
        **os.environ,
        "GITHUB_ACTION_PATH": str(_SCRIPT.parent.parent),
        "CLOSED_FUNCTIONS_URL": "",
        "REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "GITHUB_TOKEN": "x",
    }
    subprocess.run(["bash", "-e", "-c", _step_script()], env={**base, **env}, check=True, capture_output=True)


class _Server:
    def __init__(self, respond):
        outer = self
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append(
                    {"path": self.path, "method": self.command, "headers": dict(self.headers), "body": body}
                )
                status, payload = respond(self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def _workspace(tmp):
    artifact, head, base, checkout = (tmp / n for n in ("artifact", "head", "base", "checkout"))
    for directory in (artifact, head, base, checkout):
        directory.mkdir()
    (artifact / "metadata.json").write_text(json.dumps({"head_sha": "H", "base_sha": "TIP", "merge_base_sha": "B"}))
    for directory in (head, base):
        (directory / "analysis.json").write_text('{"components": []}')
        (directory / "static_analysis.pkl").touch()
    (checkout / "app.py").write_text("head content")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "app.py"], check=True)
    return {
        "CLOSED_FUNCTIONS_URL": "http://127.0.0.1:9",
        "REPOSITORY": "o/r",
        "PR_NUMBER": "7",
        "ARTIFACT_DIR": str(artifact),
        "HEAD_ANALYSIS_PATH": str(head / "analysis.json"),
        "BASE_ANALYSIS_PATH": str(base / "analysis.json"),
        "CHECKOUT_DIR": str(checkout),
        "GITHUB_TOKEN": "ghs_run",
        "RUNNER_TEMP": str(tmp),
    }


def _github_json(path):
    if "/compare/" in path:
        return {"files": [{"filename": "app.py", "status": "modified"}, {"filename": "new.py", "status": "added"}]}
    if "/commits?" in path:
        return [{"commit": {"message": "Return two\n\nbody"}}]
    return {"title": "Two", "body": "Returns two"}


def _read(env, name):
    return json.loads((Path(env["ARTIFACT_DIR"]) / name).read_text())


class BundleTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(remote_features, "read_analysis", return_value=(_analysis([]), {}))
        patch.start()
        self.addCleanup(patch.stop)

    def test_analysed_commits_and_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _workspace(Path(tmp))
            with (
                mock.patch.object(remote_features, "_github_json", side_effect=_github_json) as gh,
                mock.patch.object(remote_features, "_contents", return_value="base content") as base,
                mock.patch.object(remote_features, "call_graph", return_value={"nodes": {}, "edges": []}),
            ):
                bundle = remote_features.collect(env)
            self.assertIn("/repos/o/r/compare/B...H", [c.args[0] for c in gh.call_args_list])
            self.assertEqual(json.loads(bundle["files.json"]), {"H:app.py": "head content", "B:app.py": "base content"})
            base.assert_called_once_with("o/r", "B", "app.py")
            self.assertEqual(json.loads(bundle["metadata.json"])["base_sha"], "B")
            self.assertEqual(json.loads(bundle["pr.json"])["commits"], ["Return two"])
            self.assertEqual(set(bundle), INPUTS)
            self.assertEqual(json.loads(bundle["head.json"])["version"], 1)

    def test_a_changed_file_over_the_size_limit_is_left_out_only_at_that_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _workspace(Path(tmp))
            with (
                mock.patch.object(remote_features, "_github_json", side_effect=_github_json),
                mock.patch.object(remote_features, "_contents", return_value="b" * 13),
                mock.patch.object(remote_features, "call_graph", return_value={"nodes": {}, "edges": []}),
                mock.patch.object(remote_features, "MAX_FILE_BYTES", 12),
            ):
                self.assertEqual(json.loads(remote_features.collect(env)["files.json"]), {"H:app.py": "head content"})

    def test_changed_file_symlink_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = _workspace(Path(tmp))
            path = Path(env["CHECKOUT_DIR"]) / "app.py"
            path.unlink()
            path.symlink_to(Path(env["ARTIFACT_DIR"]) / "metadata.json")
            with (
                mock.patch.object(remote_features, "_github_json", side_effect=_github_json),
                mock.patch.object(remote_features, "_contents", return_value=None),
                mock.patch.object(remote_features, "call_graph", return_value={}),
            ):
                self.assertEqual(json.loads(remote_features.collect(env)["files.json"]), {})


def _method(name, start, end, content_hash):
    return SimpleNamespace(
        qualified_name=name, start_line=start, end_line=end, node_type="FUNCTION", content_hash=content_hash
    )


def _component(cid, name=None, members=None, description=None):
    """A component as Core parses it; members are qualified names by file."""
    groups = [
        SimpleNamespace(file_path=path, methods=[SimpleNamespace(qualified_name=q) for q in names])
        for path, names in (members or {}).items()
    ]
    return SimpleNamespace(component_id=cid, name=name, description=description, file_methods=groups)


def _relation(src, dst, label, *edges):
    """A relation as Core parses it; edges are `path|qualified_name` pairs."""

    def reference(key):
        path, name = key.split("|")
        return SimpleNamespace(reference_file=path, qualified_name=name)

    return SimpleNamespace(
        src_id=src,
        dst_id=dst,
        relation=label,
        all_edges=[SimpleNamespace(source=reference(s), target=reference(t)) for s, t in edges],
    )


def _analysis(components, relations=(), files=None):
    """A scope as Core parses it: the root carries the file index, a sub-analysis does not need one."""
    return SimpleNamespace(
        components=list(components),
        components_relations=list(relations),
        files={path: SimpleNamespace(methods=methods) for path, methods in (files or {}).items()},
    )


class SideDocumentTests(unittest.TestCase):
    """The service's bundle.expand_side reads this exact document back (its tests hold the same one)."""

    ROOT = _analysis(
        [
            _component(
                "1",
                "Core",
                {"pkg/a.py": ["pkg.a.run", "pkg.a.helper"], "pkg/b.py": ["pkg.b.save", "~Weird"]},
                description="d1",
            ),
            _component("2", "Also", {"pkg/b.py": ["pkg.b.save"], "pkg/c.py": ["pkg.c.gone"]}),
        ],
        [_relation("1", "2", "uses", ("pkg/a.py|pkg.a.run", "pkg/b.py|pkg.b.save"))],
        files={
            "pkg/a.py": [_method("pkg.a.run", 1, 5, "h1"), _method("pkg.a.helper", 6, 8, "h2")],
            "pkg/b.py": [_method("pkg.b.save", 1, 4, "h3"), _method("~Weird", 10, 12, "h4")],
        },
    )
    SUB_ANALYSES = {
        "1": _analysis(
            [
                _component("1.1", "Run", {"pkg/a.py": ["pkg.a.run", "pkg.a.helper"]}),
                _component("1.2", "Store", {"pkg/b.py": ["pkg.b.save", "~Weird"]}),
            ],
            [
                _relation(
                    "1.1",
                    "1.2",
                    "saves",
                    ("pkg/a.py|pkg.a.run", "pkg/b.py|pkg.b.save"),
                    ("pkg/a.py|pkg.a.helper", "pkg/b.py|pkg.b.save"),
                )
            ],
        )
    }
    GRAPH = {
        "nodes": {
            "pkg.a.run": {"file": "pkg/a.py", "start": 1, "end": 5, "cb": False},
            "pkg.a.helper": {"file": "pkg/a.py", "start": 6, "end": 9, "cb": False},
            "pkg.b.save": {"file": "pkg/b.py", "start": 1, "end": 4, "cb": False},
            "pkg.x.Only": {"file": "pkg/x.py", "start": 1, "end": 2, "cb": True},
        },
        "edges": [
            {"s": "pkg.a.run", "d": "pkg.b.save", "lines": [3, 4]},
            {"s": "pkg.a.run", "d": "pkg.a.helper", "lines": [2]},
            {"s": "pkg.b.save", "d": "pkg.a.run", "lines": [2]},
            {"s": "pkg.x.Only", "d": "ext.lib.call", "lines": []},
        ],
    }
    DOCUMENT = {
        "version": 1,
        "files": [
            ["pkg/a.py", [["~.run", 1, 5, "FUNCTION", "h1", 0], ["~.helper", 6, 8, "FUNCTION", "h2", 0]]],
            ["pkg/b.py", [["~.save", 1, 4, "FUNCTION", "h3", 0], ["~~Weird", 10, 12, "FUNCTION", "h4", -1]]],
            ["pkg/x.py", [["~.Only", 1, 2, 1]]],
        ],
        "unplaced": ["ext.lib.call"],
        "graph_spans": [[1, 6, 9]],
        "components": [
            ["1", "Core", "d1", -1, None, [["1.1", "1.2", "saves"]]],
            ["1.1", "Run", None, 0, [0, 1], []],
            ["1.2", "Store", None, 0, [2, 3], []],
            ["2", "Also", None, -1, [2, "pkg/c.py|pkg.c.gone"], []],
        ],
        "relations": [["1", "2", "uses"]],
        "calls": [[0, [[2, 3, 4], [1, 2]]], [2, [[0, 2]]], [4, [[5]]]],
        "extra_edges": [[1, 2]],
    }

    def test_each_fact_once_and_only_what_the_service_reads(self):
        doc = json.loads(json.dumps(remote_features.side_document(self.ROOT, self.SUB_ANALYSES, self.GRAPH)))
        self.assertEqual(doc, self.DOCUMENT)

    def test_a_parent_is_left_out_only_when_its_childrens_members_rebuild_it(self):
        # The service rebuilds a parent from its children's members, so a parent holding fewer than a
        # child does is written out even though its leaves hold exactly its members.
        def component(cid, names):
            return _component(cid, members={"a.py": list(names)})

        root = _analysis(
            [component("G", "xy"), component("P", "xy")],
            files={"a.py": [_method(q, i, i, "h") for i, q in enumerate("xyz", 1)]},
        )
        sub_analyses = {
            "G": _analysis([component("M", "xyz")]),
            "M": _analysis([component("L1", "x"), component("L2", "y")]),
            "P": _analysis([component("C1", "x"), component("C2", "y")]),
        }
        members = [c[4] for c in remote_features.side_document(root, sub_analyses, {})["components"]]
        self.assertEqual(members, [[0, 1], [0, 1, 2], [0], [1], None, [0], [1]])


def _core_installed() -> bool:
    try:
        metadata.version("codeboarding")
    except metadata.PackageNotFoundError:
        return False
    return True


@unittest.skipUnless(_core_installed(), "the pinned CodeBoarding release is not installed")
class InstalledCoreTests(unittest.TestCase):
    """read_analysis and side_document against the release action.yml pins. It runs in the
    `core-compatibility` CI job.

    tests/fixtures/analysis holds one analysis as two Core releases wrote it: core-0.15.5.json and
    core-9cf50fb9.json (main after #571). Each release reads only its own, so the pinned one must read at
    least one, and every one it reads must give the same document. A pin whose release reads none needs
    that analysis written by it, which is the point: the document has not been checked against its parser."""

    GRAPH = {
        "nodes": {
            **SideDocumentTests.GRAPH["nodes"],
            "pkg.c.load": {"file": "pkg/c.py", "start": 1, "end": 3, "cb": False},
        },
        "edges": [*SideDocumentTests.GRAPH["edges"], {"s": "pkg.c.load", "d": "pkg.b.save", "lines": [2]}],
    }
    DOCUMENT = {
        "version": 1,
        "files": [
            ["pkg/a.py", [["~.run", 1, 5, "FUNCTION", "h1", 0], ["~.helper", 6, 8, "FUNCTION", "h2", 0]]],
            ["pkg/b.py", [["~.save", 1, 4, "FUNCTION", "h3", 0], ["~~Weird", 10, 12, "FUNCTION", "h4", -1]]],
            ["pkg/c.py", [["~.load", 1, 3, "FUNCTION", "h5", 0]]],
            ["pkg/x.py", [["~.Only", 1, 2, 1]]],
        ],
        "unplaced": ["ext.lib.call"],
        "graph_spans": [[1, 6, 9]],
        "components": [
            ["1", "Core", "d1", -1, None, [["1.1", "1.2", "saves"]]],
            ["1.1", "Run", "", 0, [0, 1], []],
            ["1.2", "Store", "", 0, [2, 3], []],
            ["2", "Also", "", -1, [4], []],
        ],
        "relations": [["1.1", "1.2", "saves"], ["1.1", "2", "uses"], ["1.2", "2", "loads"], ["2", "1.2", "reads"]],
        "calls": [[0, [[2, 3, 4], [1, 2]]], [2, [[0, 2]]], [4, [[2, 2]]], [5, [[6]]]],
        # Of the analysis's edges, the calls are left to the graph: load -> save is one.
        "extra_edges": [[0, 4], [1, 2], [3, 4]],
    }

    def test_the_pinned_release_reads_an_analysis_it_wrote_into_the_side_document(self):
        read = []
        for fixture in sorted((Path(__file__).parent / "fixtures" / "analysis").glob("*.json")):
            try:
                root, sub_analyses = remote_features.read_analysis(fixture)
            except (TypeError, ValueError):  # another release's format
                continue
            read.append(fixture.name)
            with self.subTest(fixture=fixture.name):
                doc = json.loads(json.dumps(remote_features.side_document(root, sub_analyses, self.GRAPH)))
                self.assertEqual(doc, self.DOCUMENT)
        self.assertTrue(
            read, "the pinned release reads none of tests/fixtures/analysis; add the analysis as it writes it"
        )


class CredentialTests(unittest.TestCase):
    def test_without_oidc_the_runs_own_token_proves_the_repository(self):
        self.assertEqual(remote_features._bearer({"GITHUB_TOKEN": "ghs_run"}), {"Authorization": "Bearer ghs_run"})

    def test_oidc_bearer_includes_license_and_removes_temporary_file(self):
        mint = _Server(lambda p, b: (200, {"value": "jwt.token.sig"}))
        self.addCleanup(mint.close)
        with tempfile.TemporaryDirectory() as tmp:
            headers = remote_features._bearer(
                {
                    "ACTIONS_ID_TOKEN_REQUEST_URL": f"{mint.url}/token?x=1",
                    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req",
                    "LICENSE_KEY": "LIC",
                    "RUNNER_TEMP": tmp,
                }
            )
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.assertEqual(headers, {"Authorization": "Bearer jwt.token.sig~codeboarding-license~LIC"})
        self.assertIn("audience=codeboarding-proxy", mint.requests[0]["path"])

    def test_hosted_and_license_send_no_model(self):
        for llm in ("", "hosted", "license"):
            self.assertEqual(remote_features.model_headers({"LLM": llm, "OPENAI_API_KEY": "leftover"}), {})

    def test_each_fixed_provider_and_analysis_model(self):
        for provider, host in remote_features.PROVIDER_HOSTS.items():
            with self.subTest(provider=provider):
                env = {
                    "LLM": provider,
                    f"{provider.upper()}_API_KEY": " k ",
                    "MODEL": "general",
                    "AGENT_MODEL": "analysis",
                }
                env[f"{provider.upper()}_BASE_URL"] = f"https://{host}/v1"
                headers = remote_features.model_headers(env)
                self.assertEqual(headers["x-llm-api-key"], "k")
                self.assertEqual(headers["x-llm-model"], "analysis")

    def test_key_is_unwrapped_the_way_the_analysis_reads_it(self):
        for env, want in (
            ({"LLM": "openai", "OPENAI_API_KEY": "'sk-test'"}, "sk-test"),
            ({"LLM": "openai", "OPENAI_API_KEY": "OPENAI_API_KEY=abc="}, "abc="),
        ):
            with self.subTest(llm=env["LLM"]):
                self.assertEqual(remote_features.model_headers(env)["x-llm-api-key"], want)

    def test_unsupported_self_hosted_and_missing_key_never_fall_back(self):
        for env in (
            {"LLM": "litellm", "LITELLM_API_KEY": "k"},
            {"LLM": "ollama", "OLLAMA_API_KEY": "k", "OLLAMA_BASE_URL": "http://10.0.0.5:11434"},
            {"LLM": "openai", "OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "https://gateway.corp/v1"},
            {"LLM": "anthropic", "ANTHROPIC_API_KEY": "k"},
            {"LLM": "aws_bedrock", "AWS_BEDROCK_API_KEY": "k"},
            {"LLM": "ollama", "OLLAMA_API_KEY": "k"},
            {"LLM": "openai"},
        ):
            self.assertEqual(remote_features.model_headers(env), {"x-llm-provider": env["LLM"]})


class _ServiceCase(unittest.TestCase):
    """A workspace whose inputs are stubbed, and main run against a local service."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = _workspace(Path(tmp.name))
        for name, kwargs in (
            ("_github_json", {"side_effect": _github_json}),
            ("_contents", {"return_value": "base"}),
            ("call_graph", {"return_value": {"nodes": {}, "edges": []}}),
            ("read_analysis", {"return_value": (_analysis([]), {})}),
        ):
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def run_logged(self, respond=None):
        """main against a local service answering with `respond`, and the lines it printed."""
        service = _Server(respond or (lambda p, b: (200, {"guide": GUIDE, "status": "ok", "usage": {}})))
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url + "/"
        with mock.patch("builtins.print") as log:
            self.assertEqual(remote_features.main(self.env), 0)
        return service, [str(call.args[0]) for call in log.call_args_list]

    def run_service(self, respond=None):
        return self.run_logged(respond)[0]


class EndpointTests(_ServiceCase):
    def test_one_review_guide_request_and_the_guide_saved_unchanged(self):
        service = self.run_service()
        self.assertEqual([(r["method"], r["path"]) for r in service.requests], [("POST", "/v1/review-guide")])
        self.assertEqual(service.requests[0]["headers"]["Authorization"], "Bearer ghs_run")
        body = json.loads(lzma.decompress(service.requests[0]["body"]))
        self.assertEqual(set(body), {"version", "repo", "pr", "files"})
        self.assertEqual((body["version"], body["repo"], body["pr"], set(body["files"])), (1, "o/r", 7, INPUTS))
        # The Flow review moves out of the guide into findings.json, with what it describes.
        self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE)
        self.assertEqual(_read(self.env, "findings.json"), WARNINGS)
        artifact = Path(self.env["ARTIFACT_DIR"])
        self.assertEqual(
            sorted(p.relative_to(artifact).as_posix() for p in artifact.rglob("*") if p.is_file()),
            ["closed/bundle.json.xz", "findings.json", "metadata.json", "review_guide.json"],
        )

    def test_a_failed_refused_or_malformed_answer_writes_no_guide(self):
        for status, answer, said in (
            (500, {"message": "broken"}, "review-guide failed: the service answered 500: broken"),
            (402, {"message": "token limit"}, "review-guide skipped: the service answered 402: token limit"),
            (200, {"guide": []}, "review-guide failed: the service returned no guide"),
        ):
            with self.subTest(status=status, answer=answer):
                _, printed = self.run_logged(lambda p, b: (status, answer))
                self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").exists())
                self.assertIn(f"::notice::{said}", printed)

    def test_a_missing_or_unchecked_flow_review_is_never_logged_as_clean(self):
        for review, said in (
            (FLOW_REVIEW, "Flow review: 1 findings."),
            (
                {**FLOW_REVIEW, "status": "partial", "issues": ["incomplete_diff"]},
                "::notice::Flow review partial (incomplete_diff): 1 findings",
            ),
            (
                {"status": "unchecked", "issues": ["review_failed"], "findings": []},
                "::notice::Flow review unchecked: this change was not checked",
            ),
            (None, "::notice::Flow review missing: this change was not checked"),
        ):
            with self.subTest(review=review):
                guide = (
                    {**GUIDE, "flowReview": review} if review else {k: v for k, v in GUIDE.items() if k != "flowReview"}
                )
                _, printed = self.run_logged(lambda p, b: (200, {"guide": guide}))
                self.assertIn(said, printed)
                self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE)
                warnings = Path(self.env["ARTIFACT_DIR"]) / "findings.json"
                if review:
                    self.assertEqual(
                        _read(self.env, "findings.json"), {"repo": "o/r", "pr": 7, "headSha": "H", **review}
                    )
                else:
                    self.assertFalse(warnings.exists())
                warnings.unlink(missing_ok=True)

    def test_a_provider_the_service_cannot_call_sends_nothing(self):
        self.env.update(LLM="litellm", LITELLM_API_KEY="secret")
        with mock.patch.object(remote_features, "collect") as collect:
            service, printed = self.run_logged()
        self.assertEqual(service.requests, [])
        collect.assert_not_called()
        self.assertIn("::notice::review-guide skipped: the service cannot call this run's provider", printed)

    def test_credentials_that_cannot_be_had_send_nothing(self):
        for name in ("_bearer", "model_headers"):
            with self.subTest(name=name), mock.patch.object(remote_features, name, side_effect=RuntimeError("no")):
                service, printed = self.run_logged()
            self.assertEqual(service.requests, [])
            self.assertIn("::notice::review-guide failed: getting credentials failed: RuntimeError: no", printed)

    def test_the_runs_own_credentials_and_provider(self):
        self.env.update({"LLM": "openai", "OPENAI_API_KEY": "sk-their", "AGENT_MODEL": "gpt-5.5"})
        [sent] = self.run_service().requests
        headers = {name.lower(): value for name, value in sent["headers"].items()}
        self.assertEqual(
            (headers["authorization"], headers["x-llm-provider"], headers["x-llm-api-key"], headers["x-llm-model"]),
            ("Bearer ghs_run", "openai", "sk-their", "gpt-5.5"),
        )

    def test_missing_inputs_or_a_request_over_the_limit_send_nothing(self):
        with mock.patch.object(remote_features, "MAX_COMPRESSED_BYTES", 1):
            self.assertEqual(self.run_service().requests, [])
        (Path(self.env["HEAD_ANALYSIS_PATH"]).parent / "static_analysis.pkl").unlink()
        self.assertEqual(self.run_service().requests, [])
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "closed").exists())

    def test_empty_url_disables_it(self):
        self.env["CLOSED_FUNCTIONS_URL"] = ""
        with mock.patch.object(remote_features, "_post") as post:
            self.assertEqual(remote_features.main(self.env), 0)
            post.assert_not_called()
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "closed").exists())


class WarmstartTests(unittest.TestCase):
    """The pointer's latest guide goes back as `previous` and its latest usable Flow review as
    `previousWarnings`, independently, each with the push since the commit it was made for."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.checkout, self.state = self.root / "checkout", self.root / "pointer"
        self.checkout.mkdir()
        self.state.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.checkout), *args], text=True).strip()

        git("init", "-q")
        shas = []
        for text in ("base", "previous", "current"):
            (self.checkout / "a.py").write_text(text + "\n")
            git("add", "a.py")
            git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", text)
            shas.append(git("rev-parse", "HEAD"))
        self.base, self.old, self.head = shas
        self.guide = {**SAVED_GUIDE, "headSha": self.old, "provenance": {"repo": "o/r", "pr": 7, "baseSha": self.base}}
        self.warnings = {**WARNINGS, "headSha": self.old}
        self.pointer = {"kind": "base", "commit": self.old, "tree": "t", "pr_number": "7"}
        self.ctx = {"repo": "o/r", "pr": 7, "head": self.head}
        self.env = {"CHECKOUT_DIR": str(self.checkout), "GUIDE_STATE": str(self.state)}
        self.inputs = {"metadata.json": "{}"}

    def sent(self, guide=None, warnings=None, pointer=None, ctx=None):
        for name, value, default in (
            ("review_guide.json", guide, self.guide),
            ("findings.json", warnings, self.warnings),
        ):
            path = self.state / name
            if value is False:
                path.unlink(missing_ok=True)
            else:
                path.write_text(json.dumps(value or default))
        (self.state / "metadata.json").write_text(json.dumps(pointer or self.pointer))
        with mock.patch("builtins.print"):
            return json.loads(lzma.decompress(remote_features.guide_request(ctx or self.ctx, self.inputs, self.env)))

    def test_both_go_back_whole_and_independently_with_the_push_since(self):
        body = self.sent()
        previous, warnings = body["previous"], body["previousWarnings"]
        self.assertEqual(set(previous), {"from", "to", "guide", "delta"})
        self.assertEqual(set(warnings), {"from", "to", "delta", "warnings"})
        self.assertEqual((previous["from"], previous["to"], previous["guide"]), (self.old, self.head, self.guide))
        self.assertNotIn("flowReview", previous["guide"])
        self.assertEqual((warnings["from"], warnings["to"], warnings["warnings"]), (self.old, self.head, self.warnings))
        self.assertIn("-previous\n+current", previous["delta"])
        self.assertIn("-previous\n+current", warnings["delta"])
        self.assertNotIn("previousWarnings", self.sent(warnings=False))
        self.assertNotIn("previous", self.sent(guide=False))

    def test_each_diff_starts_at_the_commit_it_was_made_for(self):
        # The guide is from the last push; the warnings from the last complete review, one push earlier.
        body = self.sent(warnings={**self.warnings, "headSha": self.base})
        self.assertEqual(body["previous"]["from"], self.old)
        self.assertEqual(body["previousWarnings"]["from"], self.base)
        self.assertIn("-previous\n+current", body["previous"]["delta"])
        self.assertIn("-base\n+current", body["previousWarnings"]["delta"])

    def test_a_pointer_reused_from_another_pull_request_still_sends_this_ones_guide(self):
        # Two pull requests on one head share its stored analysis, and so its metadata's pr_number.
        body = self.sent(pointer={**self.pointer, "pr_number": "8"})
        self.assertEqual((body["previous"]["guide"], body["previousWarnings"]["warnings"]), (self.guide, self.warnings))

    def test_a_guide_that_does_not_answer_for_this_push_is_not_sent(self):
        source = self.guide["provenance"]
        for case, change in {
            "another pull request": {"ctx": {**self.ctx, "pr": 8}},
            "another repository": {"guide": {**self.guide, "provenance": {**source, "repo": "o/other"}}},
            "a guide of another pull request": {"guide": {**self.guide, "provenance": {**source, "pr": 8}}},
            "this head again": {"guide": {**self.guide, "headSha": self.head}},
            "an older guide format": {"guide": {**self.guide, "version": 2}},
            "no provenance": {"guide": {k: v for k, v in self.guide.items() if k != "provenance"}},
        }.items():
            with self.subTest(case=case):
                self.assertNotIn("previous", self.sent(**change))

    def test_warnings_that_do_not_answer_for_this_push_are_not_sent(self):
        for case, change in {
            "another pull request": {"ctx": {**self.ctx, "pr": 8}},
            "another repository": {"repo": "o/other"},
            "warnings of another pull request": {"pr": 8},
            "this head again": {"headSha": self.head},
            "no head": {"headSha": None},
            "partial": {"status": "partial"},
            "unchecked": {"status": "unchecked", "findings": []},
            "no findings list": {"findings": None},
        }.items():
            with self.subTest(case=case):
                ctx = change.pop("ctx", None)
                body = self.sent(warnings={**self.warnings, **change}, ctx=ctx)
                self.assertNotIn("previousWarnings", body)
                if ctx is None:
                    self.assertIn("previous", body, "the guide does not depend on the warnings")

    def test_findings_saved_before_the_rename_still_go_back(self):
        # A pull request's last run saved them as warnings.json; its next run, after the upgrade, sends them.
        (self.state / "warnings.json").write_text(json.dumps(self.warnings))
        self.assertEqual(self.sent(warnings=False)["previousWarnings"]["warnings"], self.warnings)

    def test_fresh_analysis_reads_no_previous_context(self):
        self.env["FRESH_ANALYSIS"] = "true"
        self.assertEqual(set(self.sent()), {"version", "repo", "pr", "files"})

    def test_divergent_push_omits_both_deltas(self):
        git = ["git", "-C", str(self.checkout)]
        subprocess.run([*git, "checkout", "-q", "--detach", self.base], check=True)
        subprocess.run(
            [*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "rebased"], check=True
        )
        head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        body = self.sent(ctx={**self.ctx, "head": head})
        self.assertNotIn("previous", body)
        self.assertNotIn("previousWarnings", body)

    def test_without_saved_state_or_room_both_are_left_out(self):
        empty = json.loads(lzma.decompress(remote_features.guide_request(self.ctx, self.inputs, self.env)))
        self.assertEqual(set(empty), {"version", "repo", "pr", "files"})
        unknown = "f" * 40
        body = self.sent(guide={**self.guide, "headSha": unknown}, warnings={**self.warnings, "headSha": unknown})
        self.assertEqual(set(body), {"version", "repo", "pr", "files"})
        room = len(json.dumps({"version": 1, "repo": "o/r", "pr": 7, "files": self.inputs})) + 100
        with mock.patch.object(remote_features, "MAX_FEATURE_JSON_BYTES", room):
            self.assertEqual(set(self.sent()), {"version", "repo", "pr", "files"})

    def test_the_action_saves_both_on_the_pointer_after_requesting_the_guide(self):
        action = (_SCRIPT.parent.parent / "action.yml").read_text(encoding="utf-8")
        steps = {step.split("\n", 1)[0]: step for step in action.split("\n    - name: ")}
        remote = steps["Generate review journeys and Flow review"]
        self.assertIn("GUIDE_STATE: ${{ runner.temp }}/codeboarding-review/head-pointer", remote)
        self.assertIn("steps.review_analyze.outputs.current", remote)
        kept = steps["Keep the guide for this pull request's next run"]
        self.assertIn("steps.remote_features.outputs.pointer == 'true'", kept)
        self.assertIn("name: ${{ steps.state.outputs.warmstart_name }}", kept)
        self.assertIn("out/pointer", kept)
        self.assertIn("overwrite: true", kept)
        order = list(steps)
        self.assertEqual(action.count("name: ${{ steps.state.outputs.warmstart_name }}"), 1)
        self.assertLess(
            order.index("Generate review journeys and Flow review"),
            order.index("Keep the guide for this pull request's next run"),
        )

    def test_the_pointer_is_staged_whether_the_head_was_stored_or_reused(self):
        last = self.guide
        new = {**last, "headSha": self.head}
        for case, staged, current, made, want in (
            ("stored this run", True, "", new, ("staged", new)),
            ("reused unchanged", False, "true", new, ("found", new)),
            ("guide request failed", True, "", False, ("staged", last)),
            ("missing provenance", True, "", {**new, "provenance": None}, ("staged", last)),
            ("wrong commit", True, "", {**new, "headSha": self.base}, ("staged", last)),
            ("not analysed", False, "", new, None),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in ("out/head", "found", "artifact", "state"):
                    (root / name).mkdir(parents=True)
                (root / "artifact/metadata.json").write_text(json.dumps({"head_sha": self.head}))
                if staged:
                    (root / "out/head/metadata.json").write_text('{"commit": "staged"}')
                (root / "found/metadata.json").write_text('{"commit": "found"}')
                if made:
                    (root / "artifact/review_guide.json").write_text(json.dumps(made))
                (root / "state/review_guide.json").write_text(json.dumps(last))
                _run_step(
                    GUIDE_STATE=str(root / "state"),
                    STAGE_DIR=str(root / "out"),
                    HEAD_FOUND=str(root / "found"),
                    CURRENT=current,
                    ARTIFACT_DIR=str(root / "artifact"),
                    GITHUB_OUTPUT=str(root / "output"),
                )
                pointer = root / "out/pointer"
                output = (root / "output").read_text() if (root / "output").exists() else ""
                if want is None:
                    self.assertFalse(pointer.exists())
                    self.assertNotIn("pointer=true", output)
                else:
                    self.assertEqual(json.loads((pointer / "metadata.json").read_text())["commit"], want[0])
                    self.assertEqual(json.loads((pointer / "review_guide.json").read_text()), want[1])
                    self.assertIn("pointer=true", output)


class PushChainTests(unittest.TestCase):
    """Three pushes through main() and the guide step, against a local service that answers with a
    scripted guide per push: what each push sends, saves in its artifact and keeps on its pointer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.git("init", "-q")
        self.shas = []
        for text in ("A", "B", "C", "D"):
            (self.checkout / "a.py").write_text(text + "\n")
            self.git("add", "a.py")
            self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", text)
            self.shas.append(self.git("rev-parse", "HEAD"))
        self.pointer = None  # the warmstart artifact's files, as the last push uploaded them
        for name, kwargs in (
            ("_github_json", {"side_effect": _github_json}),
            ("_contents", {"return_value": "base"}),
            ("call_graph", {"return_value": {"nodes": {}, "edges": []}}),
            ("read_analysis", {"return_value": (_analysis([]), {})}),
        ):
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.checkout), *args], text=True).strip()

    def push(self, n, review):
        """Push number `n` (0 = A); the service answers with a guide of that head and `review`."""
        head = self.shas[n]
        run = self.root / f"run{n}"
        artifact, state, out = run / "artifact", run / "head-pointer", run / "out"
        for directory in (artifact, state, out / "head", run / "head", run / "base"):
            directory.mkdir(parents=True)
        for side in ("head", "base"):
            (run / side / "analysis.json").write_text('{"components": []}')
            (run / side / "static_analysis.pkl").touch()
        if self.pointer:  # review-analyze-head.sh downloads the pointer here
            for name, text in self.pointer.items():
                (state / name).write_text(text)
        (artifact / "metadata.json").write_text(json.dumps({"head_sha": head, "base_sha": self.shas[0]}))
        (out / "head" / "metadata.json").write_text(json.dumps({"commit": head, "pr_number": "7"}))
        guide = {"version": 3, "headSha": head, "journeys": [{"id": f"J{n}"}], "provenance": {"repo": "o/r", "pr": 7}}
        sent = []

        def respond(path, body):
            sent.append(json.loads(lzma.decompress(body)))
            return 200, {"guide": {**guide, "flowReview": review}}

        service = _Server(respond)
        self.addCleanup(service.close)
        env = {
            "CLOSED_FUNCTIONS_URL": service.url,
            "REPOSITORY": "o/r",
            "PR_NUMBER": "7",
            "ARTIFACT_DIR": str(artifact),
            "HEAD_ANALYSIS_PATH": str(run / "head" / "analysis.json"),
            "BASE_ANALYSIS_PATH": str(run / "base" / "analysis.json"),
            "CHECKOUT_DIR": str(self.checkout),
            "GITHUB_TOKEN": "ghs_run",
            "RUNNER_TEMP": str(run),
            "GUIDE_STATE": str(state),
            "STAGE_DIR": str(out),
            "GITHUB_OUTPUT": str(run / "output"),
        }
        with mock.patch("builtins.print"):
            remote_features.main(env)
        self.pointer = {p.name: p.read_text() for p in (out / "pointer").iterdir()}
        [body] = sent
        files = {p.name: json.loads(p.read_text()) for p in artifact.glob("*.json")}
        return body, files, {k: json.loads(v) for k, v in self.pointer.items()}

    def test_comment_remembers_only_risks_without_sending_the_map_to_the_service(self):
        from scripts.review_comment import build

        def comment(n):
            run = self.root / f"run{n}"
            return build(
                {
                    "GITHUB_REPOSITORY": "o/r",
                    "PR_NUMBER": "7",
                    "ARTIFACT_DIR": str(run / "artifact"),
                    "PREVIOUS_RISKS": str(run / "out/previous-risks.json"),
                }
            )

        a = {"id": "a", "kind": "risk", "title": "First"}
        b = {"id": "b", "kind": "risk", "title": "Second"}
        product = {"id": "c", "kind": "warning", "title": "Intentional change"}
        ok = {"status": "ok", "issues": []}
        self.push(0, {**ok, "findings": [a, product]})
        self.assertIn("**1 risk to resolve**", comment(0))
        self.assertIn("[**First**]", comment(0))
        self.assertNotIn("🆕", comment(0))
        del self.pointer["seen-risks.json"]  # Upgrade from an older action.
        self.pointer["seen-warnings.json"] = json.dumps({"c": product["title"]})
        self.push(1, {"status": "partial", "issues": ["incomplete_diff"], "findings": [b]})
        self.assertIn("🆕 [**Second**]", comment(1))
        self.assertNotIn("Resolved", comment(1))
        _, files, pointer = self.push(2, {**ok, "findings": []})
        self.assertEqual(pointer["seen-risks.json"], {"a": "First", "b": "Second"})
        self.assertNotIn("seen-risks.json", files)
        self.assertNotIn(product["title"], comment(2))
        self.assertIn("- ~~First~~\n- ~~Second~~", comment(2))
        body, _, pointer = self.push(3, {**ok, "findings": [{**a, "title": "Updated"}]})
        self.assertEqual(body["previousWarnings"]["warnings"], files["findings.json"])
        self.assertEqual(pointer["seen-risks.json"], {"a": "Updated", "b": "Second"})
        latest = comment(3)
        self.assertIn("**1 risk to resolve** · 1 flow", latest)
        self.assertIn("> [**Updated**]", latest)
        self.assertIn("~~Second~~", latest)
        self.assertNotIn("First", latest)
        self.assertNotIn("🆕", latest)

    def test_partial_reviews_keep_omitted_ids_only_in_history_until_a_complete_review(self):
        a, b, c, d = ({"id": key} for key in "abcd")
        partial = {"status": "partial", "issues": ["incomplete_diff"]}
        self.push(0, {"status": "ok", "issues": [], "findings": [a, b, c]})
        latest = {**a, "title": "Updated"}
        _, files, _ = self.push(1, {**partial, "findings": [latest, d]})
        self.assertEqual(files["findings.json"]["findings"], [latest, d])
        self.assertNotIn("carried", files["findings.json"])
        body, _, pointer = self.push(2, {**partial, "findings": [b]})
        previous = body["previousWarnings"]
        self.assertEqual(previous["from"], self.shas[1])
        self.assertEqual(previous["warnings"]["findings"], [latest, d])
        self.assertEqual(previous["warnings"]["carried"], [b, c])
        self.assertEqual(pointer["findings.json"]["carried"], [latest, d, c])
        _, files, pointer = self.push(3, {"status": "ok", "issues": [], "findings": [a]})
        self.assertEqual(pointer["findings.json"], files["findings.json"])

    def test_delta_keeps_non_ascii_paths_readable(self):
        (self.checkout / "café.py").write_text("pass\n")
        self.git("add", "café.py")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "unicode")
        delta = remote_features._delta({"CHECKOUT_DIR": str(self.checkout)}, self.shas[-1], "HEAD")
        self.assertIn("diff --git a/café.py b/café.py", delta)

    def test_partial_findings_survive_an_empty_partial_review(self):
        partial = {**FLOW_REVIEW, "status": "partial", "issues": ["incomplete_diff"]}
        _, files, pointer = self.push(0, partial)
        saved = files["findings.json"]
        self.assertEqual(pointer["findings.json"], saved)
        body, files, pointer = self.push(1, {**partial, "findings": []})
        self.assertEqual(body["previousWarnings"]["warnings"], saved)
        self.assertEqual(files["findings.json"]["findings"], [])
        self.assertEqual(pointer["findings.json"], saved)
        body, _, _ = self.push(2, FLOW_REVIEW)
        self.assertEqual(body["previousWarnings"]["from"], self.shas[0])
        self.assertEqual(body["previous"]["from"], self.shas[1])

    def test_a_good_review_survives_an_unchecked_one_and_an_empty_one_clears_it(self):
        A, B, C, D = self.shas
        good = {"status": "ok", "issues": [], "findings": [{"id": "refund-twice", "kind": "risk"}]}
        unchecked = {"status": "unchecked", "issues": ["review_failed"], "findings": []}
        empty = {"status": "ok", "issues": [], "findings": []}

        body, files, pointer = self.push(0, good)
        self.assertNotIn("previous", body)
        self.assertNotIn("previousWarnings", body)
        self.assertNotIn("flowReview", files["review_guide.json"])
        self.assertEqual(files["findings.json"], {"repo": "o/r", "pr": 7, "headSha": A, **good})
        self.assertEqual(pointer["findings.json"], files["findings.json"])

        body, files, pointer = self.push(1, unchecked)
        self.assertEqual((body["previous"]["from"], body["previousWarnings"]["from"]), (A, A))
        self.assertEqual(files["findings.json"]["status"], "unchecked", "the artifact says what this push got")
        # B's guide is the latest; A's complete review stays on the pointer.
        self.assertEqual(pointer["review_guide.json"]["headSha"], B)
        self.assertEqual(pointer["findings.json"], {"repo": "o/r", "pr": 7, "headSha": A, **good})

        body, files, pointer = self.push(2, empty)
        self.assertEqual(body["previous"]["from"], B)
        self.assertEqual(body["previous"]["guide"]["journeys"], [{"id": "J1"}])
        self.assertNotIn("flowReview", body["previous"]["guide"])
        self.assertEqual(body["previousWarnings"]["from"], A)
        self.assertEqual(body["previousWarnings"]["warnings"]["findings"], good["findings"])
        self.assertIn("-A\n+C", body["previousWarnings"]["delta"])
        self.assertIn("-B\n+C", body["previous"]["delta"])
        # A successful empty review is complete: it replaces A's findings.
        self.assertEqual(pointer["findings.json"], {"repo": "o/r", "pr": 7, "headSha": C, **empty})

        body, _, _ = self.push(3, empty)
        self.assertEqual((body["previousWarnings"]["from"], body["previousWarnings"]["warnings"]["findings"]), (C, []))


class KeptBundleTests(_ServiceCase):
    """The review guide's request is kept in the review artifact as closed/bundle.json.xz, byte for byte,
    so a guide can be generated again from the same inputs. Keeping it never fails or changes the run."""

    def bundle(self) -> Path:
        return Path(self.env["ARTIFACT_DIR"]) / "closed" / "bundle.json.xz"

    def test_written_as_the_exact_bytes_the_guide_sent(self):
        service = self.run_service()
        sent = next(request["body"] for request in service.requests if request["path"] == "/v1/review-guide")
        self.assertEqual(self.bundle().read_bytes(), sent)
        self.assertEqual(set(json.loads(lzma.decompress(sent))["files"]), INPUTS)

    def test_kept_when_the_guide_request_went_out_but_failed(self):
        self.run_service(lambda path, body: (500, {}))
        self.assertTrue(self.bundle().is_file())
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").exists())

    def assert_not_kept(self):
        self.assertFalse(self.bundle().exists())

    def test_not_written_when_inputs_are_missing(self):
        (Path(self.env["HEAD_ANALYSIS_PATH"]).parent / "static_analysis.pkl").unlink()
        self.assertEqual(self.run_service().requests, [])
        self.assert_not_kept()

    def test_not_written_when_the_guide_cannot_call_the_provider(self):
        self.env.update(LLM="litellm", LITELLM_API_KEY="secret")
        self.assertEqual(self.run_service().requests, [])
        self.assert_not_kept()

    def test_not_written_over_the_service_limit(self):
        with mock.patch.object(remote_features, "MAX_COMPRESSED_BYTES", 1):
            self.assertEqual(self.run_service().requests, [])
        self.assert_not_kept()

    def test_missing_or_oversized_body_is_skipped_with_one_line(self):
        artifact = Path(self.env["ARTIFACT_DIR"])
        for data in (None, b"", b"x" * (remote_features.MAX_COMPRESSED_BYTES + 1)):
            with mock.patch("builtins.print") as printed:
                remote_features.keep_bundle(artifact, data)
            self.assertEqual(printed.call_count, 1)
            self.assertIn("bundle not saved", printed.call_args.args[0])
            self.assertFalse(self.bundle().exists())

    def test_a_failed_write_changes_nothing_else(self):
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            self.run_service()
        self.assertFalse(self.bundle().exists())
        self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE)

    def test_never_in_sync_mode(self):
        # Only the review-mode step runs this script; sync's one remote call is the findings history, which
        # writes no artifact at all.
        action = (_SCRIPT.parent.parent / "action.yml").read_text(encoding="utf-8")
        steps = [step for step in action.split("\n    - name: ") if "scripts/remote_features.py" in step]
        self.assertEqual(len(steps), 1)
        self.assertIn("steps.guard.outputs.mode == 'review'", steps[0])
        self.assertNotIn("'sync'", steps[0])
        briefing = (_SCRIPT.parent / "findings.py").read_text(encoding="utf-8")
        for writes in ("bundle.json", "keep_bundle", "run_review_guide", "write_bytes"):
            self.assertNotIn(writes, briefing)


class CheckoutTests(unittest.TestCase):
    def test_symlink_parent_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "link").symlink_to(root, target_is_directory=True)
            for name in ("link/a.py", "../a.py", "/tmp/a.py"):
                with self.assertRaises(OSError):
                    remote_features._checkout_file(root, name)


if __name__ == "__main__":
    unittest.main()
