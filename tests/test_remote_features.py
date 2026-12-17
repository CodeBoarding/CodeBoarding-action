"""Direct endpoint, source and provider contracts for the optional review requests."""

import importlib.util
import io
import json
import lzma
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from contextlib import nullcontext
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
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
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

    def test_oidc_bearer_includes_license_and_writes_no_file(self):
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
            # InterfaceProcessTests run it in a process of its own.
            ("start_interface", {"return_value": None}),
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
        # The Flow review moves out of the guide into warnings.json, with what it describes.
        self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE)
        self.assertEqual(_read(self.env, "warnings.json"), WARNINGS)
        artifact = Path(self.env["ARTIFACT_DIR"])
        self.assertEqual(
            sorted(p.relative_to(artifact).as_posix() for p in artifact.rglob("*") if p.is_file()),
            ["closed/bundle.json.xz", "metadata.json", "review_guide.json", "warnings.json"],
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
                warnings = Path(self.env["ARTIFACT_DIR"]) / "warnings.json"
                if review:
                    self.assertEqual(
                        _read(self.env, "warnings.json"), {"repo": "o/r", "pr": 7, "headSha": "H", **review}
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
        for name, value in (("review_guide.json", guide), ("warnings.json", warnings)):
            path = self.state / name
            if value is False:
                path.unlink(missing_ok=True)
            else:
                path.write_text(json.dumps(value or getattr(self, name.split(".")[0].replace("review_", ""))))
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
        remote = steps["Generate review journeys and Flow review and read the interface"]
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
            order.index("Generate review journeys and Flow review and read the interface"),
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
            # InterfaceProcessTests run it in a process of its own.
            ("start_interface", {"return_value": None}),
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

    def test_partial_reviews_keep_omitted_ids_only_in_history_until_a_complete_review(self):
        a, b, c, d = ({"id": key} for key in "abcd")
        partial = {"status": "partial", "issues": ["incomplete_diff"]}
        self.push(0, {"status": "ok", "issues": [], "findings": [a, b, c]})
        latest = {**a, "title": "Updated"}
        _, files, _ = self.push(1, {**partial, "findings": [latest, d]})
        self.assertEqual(files["warnings.json"]["findings"], [latest, d])
        self.assertNotIn("carried", files["warnings.json"])
        body, _, pointer = self.push(2, {**partial, "findings": [b]})
        previous = body["previousWarnings"]
        self.assertEqual(previous["from"], self.shas[1])
        self.assertEqual(previous["warnings"]["findings"], [latest, d])
        self.assertEqual(previous["warnings"]["carried"], [b, c])
        self.assertEqual(pointer["warnings.json"]["carried"], [latest, d, c])
        _, files, pointer = self.push(3, {"status": "ok", "issues": [], "findings": [a]})
        self.assertEqual(pointer["warnings.json"], files["warnings.json"])

    def test_delta_keeps_non_ascii_paths_readable(self):
        (self.checkout / "café.py").write_text("pass\n")
        self.git("add", "café.py")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "unicode")
        delta = remote_features._delta({"CHECKOUT_DIR": str(self.checkout)}, self.shas[-1], "HEAD")
        self.assertIn("diff --git a/café.py b/café.py", delta)

    def test_partial_findings_survive_an_empty_partial_review(self):
        partial = {**FLOW_REVIEW, "status": "partial", "issues": ["incomplete_diff"]}
        _, files, pointer = self.push(0, partial)
        saved = files["warnings.json"]
        self.assertEqual(pointer["warnings.json"], saved)
        body, files, pointer = self.push(1, {**partial, "findings": []})
        self.assertEqual(body["previousWarnings"]["warnings"], saved)
        self.assertEqual(files["warnings.json"]["findings"], [])
        self.assertEqual(pointer["warnings.json"], saved)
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
        self.assertEqual(files["warnings.json"], {"repo": "o/r", "pr": 7, "headSha": A, **good})
        self.assertEqual(pointer["warnings.json"], files["warnings.json"])

        body, files, pointer = self.push(1, unchecked)
        self.assertEqual((body["previous"]["from"], body["previousWarnings"]["from"]), (A, A))
        self.assertEqual(files["warnings.json"]["status"], "unchecked", "the artifact says what this push got")
        # B's guide is the latest; A's complete review stays on the pointer.
        self.assertEqual(pointer["review_guide.json"]["headSha"], B)
        self.assertEqual(pointer["warnings.json"], {"repo": "o/r", "pr": 7, "headSha": A, **good})

        body, files, pointer = self.push(2, empty)
        self.assertEqual(body["previous"]["from"], B)
        self.assertEqual(body["previous"]["guide"]["journeys"], [{"id": "J1"}])
        self.assertNotIn("flowReview", body["previous"]["guide"])
        self.assertEqual(body["previousWarnings"]["from"], A)
        self.assertEqual(body["previousWarnings"]["warnings"]["findings"], good["findings"])
        self.assertIn("-A\n+C", body["previousWarnings"]["delta"])
        self.assertIn("-B\n+C", body["previous"]["delta"])
        # A successful empty review is complete: it replaces A's findings.
        self.assertEqual(pointer["warnings.json"], {"repo": "o/r", "pr": 7, "headSha": C, **empty})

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
        # Only the review-mode step runs main, which keeps the bundle; sync runs the script's `sync` entry,
        # which reads the interface alone, and its problem history writes no artifact at all.
        action = (_SCRIPT.parent.parent / "action.yml").read_text(encoding="utf-8")
        steps = [step for step in action.split("\n    - name: ") if 'scripts/remote_features.py"\n' in step]
        self.assertEqual(len(steps), 1)
        self.assertIn("steps.guard.outputs.mode == 'review'", steps[0])
        self.assertNotIn("'sync'", steps[0])
        problem_history = (_SCRIPT.parent / "problem_history.py").read_text(encoding="utf-8")
        for writes in ("bundle.json", "keep_bundle", "run_review_guide", "write_bytes"):
            self.assertNotIn(writes, problem_history)


class CheckoutTests(unittest.TestCase):
    def test_symlink_parent_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "link").symlink_to(root, target_is_directory=True)
            for name in ("link/a.py", "../a.py", "/tmp/a.py"):
                with self.assertRaises(OSError):
                    remote_features._checkout_file(root, name)


EXTRACTOR = "2026.12.2"


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(checkout: Path, files: dict) -> str:
    for name, content in files.items():
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-q", "-m", "change")
    return _git(checkout, "rev-parse", "HEAD")


def _sent(request) -> dict:
    return json.loads(lzma.decompress(request["body"]))


def _evidence(request) -> dict:
    return json.loads(_sent(request)["files"]["dependency-evidence.json"])


def _interface_answer(path, body):
    """The service's answer for the commit a request names, spaced as json.dumps never would, so a file
    that holds these bytes holds them as sent."""
    sha = json.loads(lzma.decompress(body))["sha"]
    return 200, ('{"schema": 1, "extractor": "%s", "sha": "%s",  "entries": []}' % (EXTRACTOR, sha)).encode()


class InterfaceRequestTests(unittest.TestCase):
    """read_side cuts the evidence until the whole request as sent fits, the analysis beside it included."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name)
        _git(self.checkout, "init", "-q")
        rng = random.Random(190)
        self.code = {f"src/m{i:02}.py": f"import m{rng.randbytes(1500).hex()}\n" for i in range(20)}
        _commit(self.checkout, {"package.json": "{}", **self.code})
        self.component = rng.randbytes(20_000).hex()  # an analysis that takes room the evidence alone had

    def read(self, limit: int) -> tuple[object, mock.Mock]:
        """A side read_side read under a compressed limit of `limit`, and its _send."""
        answer = json.dumps({"extractor": EXTRACTOR, "sha": "S"}).encode()
        side = remote_features.Side("head", "S", Path("a"), "")
        env = {"REPOSITORY": "o/r", "CLOSED_FUNCTIONS_URL": "https://service"}
        with (
            mock.patch.object(
                remote_features, "read_analysis", return_value=(_analysis([_component(self.component)]), {})
            ),
            mock.patch.object(remote_features, "MAX_COMPRESSED_BYTES", limit),
            mock.patch.object(remote_features.dependency_evidence, "MAX_COMPRESSED_BYTES", limit),
            mock.patch.object(remote_features, "_interface_bearer", return_value={}),
            mock.patch.object(remote_features, "_send", return_value=answer) as send,
            mock.patch("builtins.print"),
        ):
            remote_features.read_side(side, env, lambda _sha: nullcontext(self.checkout), ["v1"])
        return side, send

    def interface(self, limit: int) -> tuple[mock.Mock, dict]:
        """The request read_side sends under a compressed limit of `limit`, and its evidence."""
        _side, send = self.read(limit)
        files = json.loads(lzma.decompress(send.call_args.args[1]))["files"]
        return send, json.loads(files["dependency-evidence.json"])

    def test_evidence_the_analysis_takes_over_the_limit_is_cut_from_the_end(self):
        alone = len(lzma.compress(json.dumps(remote_features.dependency_evidence.collect(self.checkout)).encode()))
        send, evidence = self.interface(alone + 5_000)
        data = send.call_args.args[1]
        self.assertLessEqual(len(data), alone + 5_000)
        body = json.loads(lzma.decompress(data))
        self.assertEqual(
            {key: body[key] for key in ("version", "repo", "sha", "tags")},
            {"version": 1, "repo": "o/r", "sha": "S", "tags": ["v1"]},
        )
        self.assertIn(self.component, body["files"]["analysis.json"])
        self.assertEqual(list(body["files"]), ["analysis.json", "dependency-evidence.json"])
        self.assertEqual(evidence["paths"], sorted(["package.json", *self.code]), "every path is still sent")
        self.assertTrue(evidence["left_out"])
        self.assertEqual(sorted(evidence["statements"]) + evidence["left_out"], sorted(self.code), "code from the end")
        self.assertEqual(evidence["manifests"], {"package.json": "{}"})

    def test_too_large_when_not_even_the_analysis_fits(self):
        side, send = self.read(1_000)
        send.assert_not_called()
        self.assertEqual(json.loads(side.answer)["error"], "request_failed")
        self.assertIn("over the service's limit", json.loads(side.answer)["detail"])

    def test_tags_are_one_sorted_page_or_none_when_github_does_not_give_them(self):
        env = {"REPOSITORY": "o/r", "GITHUB_TOKEN": "t", "GITHUB_GRAPHQL_URL": "https://api.example/graphql"}
        page = {"data": {"repository": {"refs": {"nodes": [{"name": "v2"}, {"name": "v10"}, {"name": "v1"}]}}}}
        with mock.patch.object(remote_features, "_github", return_value=json.dumps(page).encode()) as github:
            self.assertEqual(remote_features.repository_tags(env), ["v1", "v10", "v2"])
        self.assertEqual(github.call_args.args[0], "https://api.example/graphql")
        for answer in ({"errors": [{"message": "rate limited"}]}, {"data": {"repository": None}}):
            with mock.patch.object(remote_features, "_github", return_value=json.dumps(answer).encode()):
                with mock.patch("builtins.print"):
                    self.assertIsNone(remote_features.repository_tags(env))
        with mock.patch.object(remote_features, "_github", side_effect=OSError("down")), mock.patch("builtins.print"):
            self.assertIsNone(remote_features.repository_tags(env))


class InterfaceCommandTests(unittest.TestCase):
    """`remote_features.py interface-request`: the request a run would send, and the shared limits (SPEC §4)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name) / "repo"
        self.checkout.mkdir()
        _git(self.checkout, "init", "-q")
        _commit(self.checkout, {"package.json": '{"name": "a"}', "src/a.py": "import os\n"})
        tree = (_analysis([_component("1", "App", {"src/a.py": ["a.f"]})]), {})
        patch = mock.patch.object(remote_features, "read_analysis", return_value=tree)
        self.read_analysis = patch.start()
        self.addCleanup(patch.stop)

    def run_command(self, *argv: str) -> tuple[int, str]:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch("sys.stderr", new=io.StringIO()):
            status = remote_features.interface_request_command(list(argv))
        return status, out.getvalue()

    def test_a_checkout_gives_the_request_a_run_sends(self):
        status, out = self.run_command(str(self.checkout), "--repo", "o/r", "--sha", "S")
        self.assertEqual(status, 0)
        request = json.loads(out)
        self.assertEqual(out, json.dumps(request, indent=2) + "\n", "two-space indent, final newline, nothing else")
        self.assertEqual(list(request), ["version", "repo", "sha", "files"], "no --tags, no tags")
        self.assertEqual((request["version"], request["repo"], request["sha"]), (1, "o/r", "S"))
        self.assertEqual(
            json.loads(request["files"]["analysis.json"]),
            {"components": [{"component_id": "1", "file_methods": [{"file_path": "src/a.py"}], "components": []}]},
        )
        evidence = {
            "paths": ["package.json", "src/a.py"],
            "manifests": {"package.json": '{"name": "a"}'},
            "statements": {"src/a.py": [[1, "import os"]]},
            "lines": {},
            "left_out": [],
        }
        self.assertEqual(list(request["files"]), ["analysis.json", "dependency-evidence.json"])
        self.assertEqual(json.loads(request["files"]["dependency-evidence.json"]), evidence)
        self.read_analysis.assert_called_once_with(self.checkout / ".codeboarding" / "analysis.json")

    def test_tags_and_analysis_are_read_from_the_files_named(self):
        tags, analysis = self.checkout.parent / "tags.json", self.checkout.parent / "analysis.json"
        tags.write_text('["v2.0.0", "v1.0.0"]')
        status, out = self.run_command(
            str(self.checkout), "--repo", "o/r", "--sha", "S", "--tags", str(tags), "--analysis", str(analysis)
        )
        self.assertEqual((status, json.loads(out)["tags"]), (0, ["v2.0.0", "v1.0.0"]))
        self.read_analysis.assert_called_once_with(analysis)

    def test_a_refusal_is_an_error_and_exit_1(self):
        bad_tags = self.checkout.parent / "tags.json"
        bad_tags.write_text('{"v1": true}')
        cases = {
            "no sha": [str(self.checkout), "--repo", "o/r"],
            "tags not a list": [str(self.checkout), "--repo", "o/r", "--sha", "S", "--tags", str(bad_tags)],
        }
        for case, argv in cases.items():
            with self.subTest(case):
                status, out = self.run_command(*argv)
                self.assertEqual(status, 1)
                self.assertEqual(list(json.loads(out)), ["error"])
        with mock.patch.object(remote_features.dependency_evidence, "MAX_JSON_BYTES", 10):
            status, out = self.run_command(str(self.checkout), "--repo", "o/r", "--sha", "S")
        self.assertEqual(status, 1, "over the limits however it is cut, as a run would refuse it")
        self.assertIn("TooLarge", json.loads(out)["error"])

    def test_the_limits_both_sides_share(self):
        status, out = self.run_command("--limits")
        self.assertEqual(status, 0)
        limits = json.loads(out)
        self.assertEqual(out, json.dumps(limits, indent=2) + "\n")
        expected = {"max_compressed_bytes": 4_300_000, "max_json_bytes": 67_108_864, "max_path_chars": 4096}
        self.assertEqual({key: limits[key] for key in expected}, expected)
        self.assertEqual(
            list(limits)[3:],
            ["manifests", "lockfiles", "code", "test_paths"]
            + ["config_files", "env_reads", "step_words", "route_exports", "address_literal"],
        )
        self.assertIn("tsconfig*.json", limits["manifests"])
        self.assertLessEqual(set(limits["lockfiles"]), set(limits["manifests"]))
        self.assertEqual(limits["code"], sorted(remote_features.dependency_evidence.CODE))
        self.assertEqual(limits["test_paths"], remote_features.dependency_evidence.TESTS.pattern)
        self.assertRegex("src/tests/test_app.py", limits["test_paths"])
        self.assertIn("appsettings*.json", limits["config_files"])
        self.assertIn("*.schema.json", limits["config_files"])
        self.assertNotIn(".env", limits["config_files"])
        self.assertIn("values*.yaml", limits["config_files"])
        self.assertIn("Configuration[", limits["env_reads"])
        self.assertEqual(
            limits["step_words"],
            ["curl", "docker", "gh", "git", "image", "repository", "tags", "uses", "wget", "workflow_call"],
        )
        self.assertEqual(limits["route_exports"], ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"])
        self.assertRegex("https://api.stripe.com/v1/charges", limits["address_literal"])
        self.assertNotRegex("v1.2", limits["address_literal"])
        for key in ("manifests", "lockfiles", "code", "config_files", "env_reads", "step_words", "route_exports"):
            self.assertEqual(limits[key], sorted(limits[key]), key)


def _keep(stored: dict):
    """A download_stored that finds what `stored` holds under a store name, `(answer, key)`, laid out as
    the store keeps it, and nothing under any other name."""

    def download(env, name, dest):
        if name in stored:
            answer, key = stored[name]
            dest.mkdir(parents=True)
            (dest / "interface.json").write_text(answer if isinstance(answer, str) else json.dumps(answer))
            (dest / "metadata.json").write_text(json.dumps({"kind": "interface", "key": key}))

    return download


class _SyncCase(unittest.TestCase):
    """remote_features.py sync against a checkout of one commit and a local service."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        checkout = root / "checkout"
        checkout.mkdir()
        _git(checkout, "init", "-q")
        self.sha = _commit(checkout, {"package.json": '{"name": "a"}', "src/a.ts": "import x from 'y'\n"})
        self.analysis = root / "codeboarding-sync" / "analysis"
        self.analysis.mkdir(parents=True)
        (self.analysis / "analysis.json").write_text("{}")
        top = _analysis([_component("1", "App", {"src/a.ts": ["a.f"]}, "d")])
        parsed = (top, {"1": _analysis([_component("1.1", "Inner")])})
        self.work = root / "interface"
        self.env = {
            "REPOSITORY": "o/r",
            "CHECKOUT_DIR": str(checkout),
            "ANALYSIS_DIR": str(self.analysis),
            "INTERFACE_DIR": str(self.work),
            "ANALYZED_SHA": self.sha,
            "GITHUB_TOKEN": "ghs_can_write",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
            "RUNNER_TEMP": str(root),
            "GITHUB_OUTPUT": str(root / "github-output"),
        }
        self.stored = {}  # what the interface store holds, by name: (answer, key)
        stubs = (
            ("_bearer", {"return_value": {"Authorization": "Bearer oidc"}}),
            ("repository_tags", {"return_value": ["v1.0.0"]}),
            ("read_analysis", {"return_value": parsed}),
            ("download_stored", {"side_effect": _keep(self.stored)}),
        )
        for name, kwargs in stubs:
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def sync(self, env: dict, state: str, store: str | None = None) -> None:
        """sync() exits 0 and sets the step output `interface` to `state`, which delivery reads, and
        `base_store` to `store`, the name the interface is stored under."""
        output = Path(env["GITHUB_OUTPUT"])
        output.write_text("")
        self.assertEqual(remote_features.sync(env), 0)
        stored = "" if store is None else f"base_store={store}\n"
        self.assertEqual(output.read_text(), f"interface={state}\n{stored}")

    def run_sync(self, respond, state: str, store: str | None = None):
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        with mock.patch("builtins.print") as printed:
            self.sync(self.env, state, store)
        return service, [str(call.args[0]) for call in printed.call_args_list if "nterface" in str(call.args[0])]

    def written(self) -> list[bytes]:
        """What delivery commits: the one interface.json sync hands on."""
        path = self.work / "closed" / "interface.json"
        return [path.read_bytes()] if path.exists() else []

    def error_document(self) -> dict:
        """The error document sync handed on."""
        [written] = self.written()
        document = json.loads(written)
        family = ["family"] if document["error"] == "too_many_entries" else []
        self.assertEqual(list(document), ["repo", "sha", "error", *family, "detail"], "family for too_many_entries")
        self.assertEqual((document["repo"], document["sha"]), ("o/r", self.sha))
        return document


class InterfaceSyncTests(_SyncCase):
    def test_the_answer_is_handed_on_as_sent_for_delivery(self):
        service, printed = self.run_sync(_interface_answer, "read")
        [request] = service.requests
        self.assertEqual((request["path"], request["headers"]["Authorization"]), ("/v1/interface", "Bearer oidc"))
        body = _sent(request)
        self.assertEqual((body["version"], body["repo"], body["sha"], body["tags"]), (1, "o/r", self.sha, ["v1.0.0"]))
        inner = {"component_id": "1.1", "file_methods": [], "components": []}
        component = {"component_id": "1", "file_methods": [{"file_path": "src/a.ts"}]}
        self.assertEqual(
            json.loads(body["files"]["analysis.json"]), {"components": [{**component, "components": [inner]}]}
        )
        evidence = {
            "paths": ["package.json", "src/a.ts"],
            "manifests": {"package.json": '{"name": "a"}'},
            "statements": {"src/a.ts": [[1, "import x from 'y'"]]},
            "lines": {},
            "left_out": [],
        }
        self.assertEqual(json.loads(body["files"]["dependency-evidence.json"]), evidence)
        answer = _interface_answer("", request["body"])[1]
        self.assertEqual(self.written(), [answer])
        self.assertEqual(printed, [f"Interface: read the interface of {self.sha[:7]}."])
        self.assertFalse((self.analysis.parent / "interface.json").exists(), "only in its own directory")
        self.assertFalse((self.work / "base").exists(), "nothing to store without a name")

    def test_every_try_that_gives_no_interface_stores_its_error_document_in_one_line(self):
        def slow(path, body):
            time.sleep(1)
            return _interface_answer(path, body)

        notice, plain = "::notice::Interface of", "Interface of"
        no_interface = f"ValueError: the service returned no interface of {self.sha[:7]}"
        long = "the service answered 500: " + "x" * (remote_features.MAX_DETAIL_CHARS - 29) + "..."
        cases = {
            "server error": (
                lambda p, b: (500, {"message": "broken"}),
                notice,
                "request_failed",
                "the service answered 500: broken",
            ),
            "a message over lines": (
                lambda p, b: (500, {"message": "broken\n  at  one\r\n\tplace"}),
                notice,
                "request_failed",
                "the service answered 500: broken at one place",
            ),
            "a message over the cap": (
                lambda p, b: (500, {"message": "x" * 600}),
                notice,
                "request_failed",
                long,
            ),
            "a message that is an object": (
                lambda p, b: (500, {"message": {"why": "busy"}}),
                notice,
                "request_failed",
                'the service answered 500: {"why": "busy"}',
            ),
            "an error answer that is no JSON": (
                lambda p, b: (502, b"<html>bad gateway</html>"),
                notice,
                "request_failed",
                "the service answered 502: Bad Gateway",
            ),
            "an error code that is no string": (
                lambda p, b: (422, {"error": 5, "message": "five"}),
                notice,
                "request_failed",
                "the service answered 422: five",
            ),
            "too many entries": (
                lambda p, b: (422, {"error": "too_many_entries", "family": "npm"}),
                notice,
                "too_many_entries",
                "too many npm entries to read (the service answered 422)",
            ),
            "too many entries without the family": (
                lambda p, b: (422, {"error": "too_many_entries"}),
                notice,
                "request_failed",
                "ValueError: the service answered 422 too_many_entries without a family",
            ),
            "over budget": (
                lambda p, b: (422, {"error": "over_budget"}),
                notice,
                "over_budget",
                "the service answered 422: over_budget",
            ),
            "no licence": (
                lambda p, b: (403, {"error": "auth", "message": "no licence"}),
                plain,
                "auth",
                "the service answered 403: no licence",
            ),
            "quota": (lambda p, b: (402, {"error": "quota"}), plain, "quota", "the service answered 402: quota"),
            "no route": (
                lambda p, b: (404, {"message": "Not Found"}),
                plain,
                "request_failed",
                "the service answered 404: Not Found",
            ),
            "garbage": (
                lambda p, b: (200, b"<html>bad gateway</html>"),
                notice,
                "request_failed",
                "JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
            ),
            "no extractor": (lambda p, b: (200, {"sha": self.sha}), notice, "request_failed", no_interface),
            "another commit": (
                lambda p, b: (200, {"extractor": EXTRACTOR, "sha": "other"}),
                notice,
                "request_failed",
                no_interface,
            ),
            "timeout": (slow, notice, "request_failed", "TimeoutError: timed out"),
        }
        self.assertEqual(len(long), remote_features.MAX_DETAIL_CHARS)
        for case, (respond, line, code, detail) in cases.items():
            with self.subTest(case), mock.patch.object(remote_features, "INTERFACE_TIMEOUT", 0.2):
                _service, printed = self.run_sync(respond, "failed")
                document = self.error_document()
                self.assertEqual(document["error"], code)
                self.assertEqual(document.get("family"), "npm" if code == "too_many_entries" else None)
                self.assertEqual(document["detail"], detail)
                self.assertEqual(len(printed), 1, printed)
                self.assertTrue(printed[0].startswith(line), printed)
                self.assertIn(f"{code}: {document['detail']}", printed[0])

    def test_a_request_that_could_not_be_built_stores_its_error_document(self):
        with mock.patch.object(remote_features.dependency_evidence, "MAX_JSON_BYTES", 10):
            service, printed = self.run_sync(_interface_answer, "failed")
        self.assertEqual(service.requests, [])
        document = self.error_document()
        self.assertEqual(document["error"], "request_failed")
        self.assertIn("over the service's limit", document["detail"])
        self.assertEqual(len(printed), 1, printed)

    def test_nothing_is_sent_without_a_url_or_an_oidc_token(self):
        # Turning it off is `off`: nothing is written, so the baseline drops its interface.
        env = {**self.env, "CLOSED_FUNCTIONS_URL": " "}
        with mock.patch.object(remote_features, "_send") as send, mock.patch("builtins.print"):
            self.sync(env, "off")
        send.assert_not_called()
        self.assertEqual(self.written(), [])
        # A job without the token tried and got none: its error document says why.
        env = {**self.env, "CLOSED_FUNCTIONS_URL": "http://127.0.0.1:9", "ACTIONS_ID_TOKEN_REQUEST_URL": ""}
        with mock.patch.object(remote_features, "_send") as send, mock.patch("builtins.print"):
            self.sync(env, "failed")
        send.assert_not_called()
        document = self.error_document()
        self.assertEqual(document["error"], "request_failed")
        self.assertIn("id-token: write", document["detail"])


class InterfaceStoreTests(_SyncCase):
    """The interface store under sync: what is stored, what a later run reuses, and what it hands on."""

    NAME = "codeboarding-interface-c-t"

    def setUp(self):
        super().setUp()
        self.env["INTERFACE_BASE_NAME"] = self.NAME

    def key(self, service: str) -> dict:
        """The key sync's request to `service` has."""
        components = remote_features.interface_components(self.analysis / "analysis.json")
        return remote_features.interface_key(service, ["v1.0.0"], components)

    def serve(self, respond=_interface_answer) -> _Server:
        """A service whose URL the key names before anything is asked."""
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        return service

    def staged(self) -> tuple[bytes, dict]:
        """What the store step uploads: the answer and its metadata."""
        directory = self.work / "base"
        return (directory / "interface.json").read_bytes(), json.loads((directory / "metadata.json").read_text())

    def interface(self, extractor: str = EXTRACTOR) -> dict:
        return {"schema": 1, "extractor": extractor, "sha": self.sha, "entries": []}

    def test_a_final_answer_is_stored_under_the_commits_name_with_its_key(self):
        service = self.serve()
        with mock.patch("builtins.print"):
            self.sync(self.env, "read", self.NAME)
        [request] = service.requests
        answer, metadata = self.staged()
        self.assertEqual(answer, _interface_answer("", request["body"])[1])
        self.assertEqual(metadata, {"kind": "interface", "commit": self.sha, "key": self.key(service.url)})
        self.assertEqual(self.written(), [answer], "delivery commits the same bytes")

    def test_a_final_answer_of_the_same_key_is_reused_without_asking_or_storing(self):
        service = self.serve()
        final_error = {"repo": "o/r", "sha": self.sha, "error": "over_budget", "detail": "over its time"}
        for answer, state in ((self.interface(), "read"), (final_error, "failed")):
            with self.subTest(answer["sha"] and state):
                self.stored[self.NAME] = (answer, self.key(service.url))
                with (
                    mock.patch.object(remote_features.dependency_evidence, "collect") as collect,
                    mock.patch("builtins.print") as printed,
                ):
                    self.sync(self.env, state)
                collect.assert_not_called()
                self.assertEqual(service.requests, [])
                self.assertEqual([json.loads(w) for w in self.written()], [answer])
                self.assertFalse((self.work / "base").exists(), "already stored")
                self.assertIn(
                    f"Interface: reused the stored interface of {self.sha[:7]}: its inputs are unchanged.",
                    [str(call.args[0]) for call in printed.call_args_list],
                )

    def test_any_other_key_asks_again(self):
        service = self.serve()
        for part, value in (("tags", ["v2"]), ("analysis", "0"), ("evidence", "0"), ("schema", 0), ("service", "x")):
            with self.subTest(part):
                service.requests.clear()
                self.stored[self.NAME] = (self.interface("2025.1.1"), {**self.key(service.url), part: value})
                with mock.patch("builtins.print") as printed:
                    self.sync(self.env, "read", self.NAME)
                self.assertEqual(len(service.requests), 1)
                self.assertEqual(json.loads(self.written()[0])["extractor"], EXTRACTOR)
                self.assertEqual(self.staged()[1]["key"], self.key(service.url))
                self.assertIn(
                    f"Interface: asking again for {self.sha[:7]}: {part} changed.",
                    [str(call.args[0]) for call in printed.call_args_list],
                )

    def test_only_a_final_answer_is_stored(self):
        cases = (
            ((422, {"error": "too_many_entries", "family": "npm"}), "failed", self.NAME),
            ((422, {"error": "over_budget"}), "failed", self.NAME),
            ((500, {"message": "broken"}), "failed", None),
            ((403, {"error": "auth"}), "failed", None),
            ((200, {"sha": self.sha}), "failed", None),
        )
        for answer, state, store in cases:
            with self.subTest(answer[1]):
                self.serve(lambda p, b: answer)
                with mock.patch("builtins.print"):
                    self.sync(self.env, state, store)
                self.assertEqual((self.work / "base").exists(), store is not None)

    def test_with_no_final_answer_the_stored_final_one_is_handed_on(self):
        stored = self.interface("2025.1.1")
        self.stored[self.NAME] = (stored, {"tags": "older"})
        for respond in (lambda p, b: (500, {"message": "broken"}), lambda p, b: (200, b"{")):
            with self.subTest():
                self.serve(respond)
                with mock.patch("builtins.print") as printed:
                    self.sync(self.env, "read")
                self.assertEqual([json.loads(w) for w in self.written()], [stored])
                self.assertFalse((self.work / "base").exists(), "the stored one is not stored again")
                self.assertIn(
                    f"::notice::Interface of {self.sha[:7]}: handing on the final answer it had,"
                    " this one is not final.",
                    [str(call.args[0]) for call in printed.call_args_list],
                )

    def test_a_fresh_analysis_reads_nothing_stored_and_still_stores_its_answer(self):
        service = self.serve()
        self.stored[self.NAME] = (self.interface(), self.key(service.url))
        with mock.patch("builtins.print"):
            self.sync({**self.env, "FRESH_ANALYSIS": "true"}, "read", self.NAME)
        remote_features.download_stored.assert_not_called()
        self.assertEqual(len(service.requests), 1)

    def test_an_answer_stored_for_another_commit_or_not_final_is_never_taken(self):
        for answer in (
            {**self.interface(), "sha": "another"},
            {"repo": "o/r", "sha": self.sha, "error": "request_failed", "detail": "x"},
            "{",
        ):
            with self.subTest(answer):
                service = self.serve()
                self.stored[self.NAME] = (answer, self.key(service.url))
                with mock.patch("builtins.print"):
                    self.sync(self.env, "read", self.NAME)
                self.assertEqual(len(service.requests), 1)

    def test_the_step_stops_itself_and_hands_on_an_error_document_or_the_stored_answer(self):
        def slow(path, body):
            time.sleep(2)
            return _interface_answer(path, body)

        for stored in (None, self.interface("2025.1.1")):
            with self.subTest(stored=stored is not None):
                self.stored.clear()
                if stored:
                    self.stored[self.NAME] = (stored, {"tags": "older"})
                self.serve(slow)
                with mock.patch.object(remote_features, "INTERFACE_STEP_SECONDS", 0.5), mock.patch("builtins.print"):
                    self.sync(self.env, "read" if stored else "failed")
                if stored:
                    self.assertEqual([json.loads(w) for w in self.written()], [stored])
                else:
                    self.assertEqual(
                        self.error_document()["detail"], "OutOfTime: no interface within the step's 0.5 seconds"
                    )
                self.assertFalse((self.work / "base").exists())


class InterfaceReviewTests(unittest.TestCase):
    """review_interface, in this process, against a shallow checkout of the head, whose merge base it
    fetches into a repository of its own when it needs it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        work = root / "work"
        work.mkdir()
        _git(work, "init", "-q")
        self.base = _commit(work, {"package.json": '{"version": "1"}'})
        self.head = _commit(work, {"package.json": '{"version": "2"}', "a.py": "import os\n"})
        self.remote = root / "o" / "r.git"
        _git(root, "clone", "-q", "--bare", str(work), str(self.remote))
        self.checkout = root / "checkout"
        _git(root, "clone", "-q", "--depth=1", f"file://{self.remote}", str(self.checkout))
        self.artifact, head, base = root / "artifact", root / "head", root / "base"
        for directory in (self.artifact, head, base):
            directory.mkdir()
            (directory / "analysis.json").write_text('{"components": []}')
        self.work = root / "interface"
        self.work.mkdir()
        self.env = {
            "REPOSITORY": "o/r",
            "ARTIFACT_DIR": str(self.artifact),
            "CHECKOUT_DIR": str(self.checkout),
            "HEAD_ANALYSIS_PATH": str(head / "analysis.json"),
            "BASE_ANALYSIS_PATH": str(base / "analysis.json"),
            "INTERFACE_DIR": str(self.work),
            "INTERFACE_HEAD_NAME": "codeboarding-interface-head",
            "INTERFACE_BASE_NAME": "codeboarding-interface-base",
            "GITHUB_TOKEN": "ghs_run",
            "GITHUB_SERVER_URL": str(root),
            "GITHUB_OUTPUT": str(root / "github-output"),
            "RUNNER_TEMP": str(root),
        }
        self.metadata({"head_sha": self.head, "base_sha": "TIP", "merge_base_sha": self.base})
        self.stored = {}  # what the interface store holds, by name: (answer, key)
        stubs = (
            ("repository_tags", {"return_value": []}),
            ("read_analysis", {"return_value": (_analysis([]), {})}),
            ("_bearer", {"return_value": {"Authorization": "Bearer ghs_run"}}),
            ("download_stored", {"side_effect": _keep(self.stored)}),
        )
        for name, kwargs in stubs:
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def metadata(self, metadata: dict) -> None:
        (self.artifact / "metadata.json").write_text(json.dumps(metadata))

    def run_interface(self, respond):
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        Path(self.env["GITHUB_OUTPUT"]).write_text("")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(remote_features.review_interface(self.env), 0)
        return service, [str(call.args[0]) for call in printed.call_args_list]

    def closed(self) -> list[str]:
        closed = self.work / "closed"
        return sorted(path.name for path in closed.iterdir()) if closed.exists() else []

    def handed_on(self, name: str) -> dict:
        return json.loads((self.work / "closed" / name).read_text())

    def staged(self) -> dict:
        """What the store steps upload, by role, and the step outputs that name it."""
        outputs = dict(line.split("=", 1) for line in Path(self.env["GITHUB_OUTPUT"]).read_text().splitlines())
        staged = {}
        for role in ("head", "base"):
            if (self.work / role).exists():
                self.assertEqual(outputs.pop(f"{role}_store"), self.env[f"INTERFACE_{role.upper()}_NAME"])
                staged[role] = json.loads((self.work / role / "interface.json").read_text())
        self.assertEqual(outputs, {})
        return staged

    def key(self, side: str) -> dict:
        """The key both sides' requests have: the same tags and component tree."""
        components = remote_features.interface_components(Path(self.env[f"{side.upper()}_ANALYSIS_PATH"]))
        return remote_features.interface_key(self.env["CLOSED_FUNCTIONS_URL"], [], components)

    def interface(self, sha: str, extractor: str = EXTRACTOR) -> dict:
        return {"schema": 1, "extractor": extractor, "sha": sha, "entries": []}

    def asked(self, service) -> list[str]:
        return [_sent(request)["sha"] for request in service.requests]

    def test_both_sides_are_handed_on_and_staged_for_the_store(self):
        service, _ = self.run_interface(_interface_answer)
        self.assertEqual(self.asked(service), [self.head, self.base])
        evidence = {_sent(r)["sha"]: _evidence(r) for r in service.requests}
        self.assertEqual(evidence[self.base]["manifests"], {"package.json": '{"version": "1"}'}, "at the merge base")
        self.assertEqual(evidence[self.base]["paths"], ["package.json"])
        self.assertEqual(evidence[self.head]["manifests"], {"package.json": '{"version": "2"}'})
        self.assertEqual(evidence[self.head]["statements"], {"a.py": [[1, "import os"]]})
        self.assertEqual(self.closed(), ["interface.base.json", "interface.json"])
        answers = {sha: _interface_answer("", r["body"])[1] for sha, r in zip(self.asked(service), service.requests)}
        self.assertEqual((self.work / "closed" / "interface.json").read_bytes(), answers[self.head])
        self.assertEqual((self.work / "closed" / "interface.base.json").read_bytes(), answers[self.base])
        self.assertEqual(
            self.staged(), {"head": self.handed_on("interface.json"), "base": self.handed_on("interface.base.json")}
        )

    def test_the_base_is_fetched_into_a_repository_of_its_own_and_the_checkouts_is_untouched(self):
        git_dir = self.checkout / ".git"
        before = {path: path.read_bytes() for path in (git_dir / "shallow", git_dir / "config")}
        self.run_interface(_interface_answer)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertFalse((git_dir / "worktrees").exists())
        present = subprocess.run(["git", "-C", str(self.checkout), "cat-file", "-e", self.base], capture_output=True)
        self.assertNotEqual(present.returncode, 0, "never fetched there")
        self.assertEqual([path.name for path in self.work.glob("checkout-*")], [], "its own repository is removed")

    def test_no_merge_base_in_the_metadata_skips_the_base_and_fetches_nothing(self):
        self.metadata({"head_sha": self.head})
        with mock.patch.object(remote_features, "_checkout") as checkout:
            service, printed = self.run_interface(_interface_answer)
        checkout.assert_not_called()
        self.assertEqual((len(service.requests), self.closed()), (1, ["interface.json"]))
        self.assertEqual(printed[-1], "Base interface skipped: the review's metadata names no merge base")

    def test_the_merge_base_checkout_the_review_left_is_read_without_fetching(self):
        left = Path(self.env["RUNNER_TEMP"]) / "codeboarding-review" / "base"
        _git(left.parent.parent, "clone", "-q", str(self.remote), str(left))
        _git(left, "checkout", "-q", "--detach", self.base)
        index = (left / ".git" / "index").read_bytes()
        self.env["GITHUB_SERVER_URL"] = str(left.parent / "nowhere")
        service, printed = self.run_interface(_interface_answer)
        evidence = {_sent(r)["sha"]: _evidence(r) for r in service.requests}
        self.assertEqual(evidence[self.base]["manifests"], {"package.json": '{"version": "1"}'}, printed)
        self.assertTrue(left.is_dir(), "not ours to remove")
        self.assertEqual((left / ".git" / "index").read_bytes(), index, "not even its index is written")

    def test_a_failed_head_is_handed_on_as_its_error_document_and_leaves_the_base_unasked(self):
        # With no head there is no extractor to match and nothing to compare with, so the base is not read.
        too_many = (422, {"error": "too_many_entries", "family": "maven"})
        with mock.patch.object(remote_features, "_checkout") as checkout:
            service, printed = self.run_interface(lambda p, b: too_many)
        checkout.assert_not_called()
        self.assertEqual(self.asked(service), [self.head])
        self.assertEqual(self.closed(), ["interface.json"])
        detail = "too many maven entries to read (the service answered 422)"
        handed_on = self.handed_on("interface.json")
        self.assertEqual(
            handed_on,
            {"repo": "o/r", "sha": self.head, "error": "too_many_entries", "family": "maven", "detail": detail},
        )
        self.assertEqual(list(handed_on), ["repo", "sha", "error", "family", "detail"], "family after error")
        self.assertEqual(self.staged(), {"head": handed_on}, "a final error is stored like an interface")
        self.assertEqual(
            printed,
            [
                f"::notice::Interface of {self.head[:7]} failed, storing its error document: too_many_entries: {detail}",
                "Base interface skipped: the head's interface failed",
            ],
        )

    def test_a_failed_base_is_handed_on_as_its_error_document(self):
        def base_fails(path, body):
            return (500, {}) if _sent({"body": body})["sha"] == self.base else _interface_answer(path, body)

        _service, printed = self.run_interface(base_fails)
        self.assertEqual(self.handed_on("interface.json")["sha"], self.head)
        self.assertIn("extractor", self.handed_on("interface.json"))
        self.assertEqual(self.handed_on("interface.base.json")["error"], "request_failed")
        self.assertEqual(
            self.handed_on("interface.base.json")["detail"], "the service answered 500: Internal Server Error"
        )
        self.assertEqual(list(self.staged()), ["head"], "a failure is not stored")
        self.assertTrue(printed[-1].startswith(f"::notice::Interface of {self.base[:7]} failed"), printed)

    def test_a_head_whose_bearer_cannot_be_had_is_its_error_document_and_sends_nothing(self):
        with mock.patch.object(remote_features, "_bearer", side_effect=OSError("no token")):
            service, _printed = self.run_interface(_interface_answer)
        self.assertEqual(service.requests, [])
        self.assertEqual(self.closed(), ["interface.json"])
        self.assertEqual(
            self.handed_on("interface.json"),
            {"repo": "o/r", "sha": self.head, "error": "request_failed", "detail": "OSError: no token"},
        )

    def test_a_base_that_cannot_be_checked_out_is_handed_on_as_its_error_document(self):
        self.env["GITHUB_SERVER_URL"] = str(Path(self.env["RUNNER_TEMP"]) / "nowhere")
        self.run_interface(_interface_answer)
        self.assertEqual(
            self.handed_on("interface.base.json"),
            {
                "repo": "o/r",
                "sha": self.base,
                "error": "request_failed",
                "detail": f"RuntimeError: could not fetch {self.base[:7]}",
            },
        )

    def serve_stored(self, side: str, answer: dict):
        """A review whose store holds `answer` for `side`, with the key this run's request has."""
        service = _Server(_interface_answer)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        self.stored[f"codeboarding-interface-{side}"] = (answer, self.key(side))
        Path(self.env["GITHUB_OUTPUT"]).write_text("")
        with mock.patch("builtins.print"):
            remote_features.review_interface(self.env)
        return service

    def test_a_stored_base_from_the_heads_extractor_is_reused(self):
        stored = self.interface(self.base)
        service = self.serve_stored("base", stored)
        self.assertEqual(self.asked(service), [self.head])
        self.assertEqual(self.handed_on("interface.base.json"), stored)
        self.assertEqual(list(self.staged()), ["head"])

    def test_a_stored_base_from_another_extractor_is_asked_again(self):
        service = self.serve_stored("base", self.interface(self.base, "2025.1.1"))
        self.assertEqual(self.asked(service), [self.head, self.base])
        self.assertEqual(self.handed_on("interface.base.json")["extractor"], EXTRACTOR)
        self.assertEqual(self.staged()["base"]["extractor"], EXTRACTOR, "the newer one replaces it in the store")

    def serve_stored_head(self, respond):
        """A review whose head the store holds from an older extractor, with an equal key, and whose base it
        does not hold: the service reads the base with EXTRACTOR, so the head is asked again."""
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        self.stored["codeboarding-interface-head"] = (self.interface(self.head, "2025.1.1"), self.key("head"))
        Path(self.env["GITHUB_OUTPUT"]).write_text("")
        with mock.patch("builtins.print") as printed:
            remote_features.review_interface(self.env)
        return service, [str(call.args[0]) for call in printed.call_args_list]

    def test_a_stored_head_is_asked_again_when_the_service_read_the_base_with_another_extractor(self):
        service, printed = self.serve_stored_head(_interface_answer)
        self.assertEqual(self.asked(service), [self.base, self.head])
        self.assertIn(f"Interface: asking again for {self.head[:7]}: the other side's is from {EXTRACTOR}.", printed)
        self.assertEqual(self.handed_on("interface.json")["extractor"], EXTRACTOR)
        self.assertEqual(self.handed_on("interface.base.json")["extractor"], EXTRACTOR)
        self.assertEqual(
            {role: answer["extractor"] for role, answer in self.staged().items()},
            {"head": EXTRACTOR, "base": EXTRACTOR},
        )

    def test_a_failed_retry_keeps_the_good_head_and_never_hands_on_two_extractors(self):
        # The retry of the head fails: the stored head stays this run's head, still in the store, and the base,
        # from another extractor, is stored but not handed on beside it.
        for failure in ((500, {"message": "broken"}), (200, b"{"), (403, {"error": "auth"})):
            with self.subTest(failure[0]):
                shutil.rmtree(self.work)
                self.work.mkdir()

                def respond(path, body):
                    return failure if _sent({"body": body})["sha"] == self.head else _interface_answer(path, body)

                service, printed = self.serve_stored_head(respond)
                self.assertEqual(self.asked(service), [self.base, self.head])
                self.assertEqual(self.handed_on("interface.json"), self.interface(self.head, "2025.1.1"))
                self.assertEqual(self.closed(), ["interface.json"])
                self.assertIn("Base interface left out: it is not from the head's extractor, 2025.1.1", printed)
                staged = self.staged()
                self.assertEqual(list(staged), ["base"], "the head is still the stored one, so it is not stored again")
                self.assertEqual(staged["base"]["extractor"], EXTRACTOR)

    def test_a_fork_stores_no_head(self):
        self.env["INTERFACE_HEAD_NAME"] = ""
        self.run_interface(_interface_answer)
        self.assertEqual(list(self.staged()), ["base"])
        self.assertEqual(self.closed(), ["interface.base.json", "interface.json"])

    def test_the_bound_stops_the_base_and_keeps_the_head_with_no_checkout_left(self):
        def slow_base(path, body):
            if _sent({"body": body})["sha"] == self.base:
                time.sleep(3)
            return _interface_answer(path, body)

        with mock.patch.object(remote_features, "INTERFACE_STEP_SECONDS", 1.5):
            _service, printed = self.run_interface(slow_base)
        self.assertEqual(self.handed_on("interface.json")["extractor"], EXTRACTOR)
        self.assertEqual(
            self.handed_on("interface.base.json")["detail"], "OutOfTime: no interface within the step's 1.5 seconds"
        )
        self.assertEqual(list(self.staged()), ["head"])
        self.assertEqual([path.name for path in self.work.glob("checkout-*")], [])


class InterfaceProcessTests(unittest.TestCase):
    """The review step runs the interface in a process of its own beside the guide's request: nothing either
    does reaches the other, and the step waits for it no longer than its bound."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {**os.environ, **_workspace(self.root)}
        checkout = Path(self.env["CHECKOUT_DIR"])
        _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "head")
        self.head = _git(checkout, "rev-parse", "HEAD")
        (Path(self.env["ARTIFACT_DIR"]) / "metadata.json").write_text(json.dumps({"head_sha": self.head}))
        # The interface process cannot see this process's stubs: a stand-in for the engine's parser, first on
        # its path, reads any analysis as an empty component tree.
        stub = self.root / "stub" / "diagram_analysis"
        stub.mkdir(parents=True)
        (stub / "__init__.py").write_text("")
        (stub / "analysis_json.py").write_text(
            "from types import SimpleNamespace\n\n\n"
            "def parse_unified_analysis(document):\n"
            "    return SimpleNamespace(components=[]), {}\n"
        )
        self.env.update(
            INTERFACE_DIR=str(self.root / "interface"),
            PYTHONPATH=str(stub.parent),
            GITHUB_OUTPUT=str(self.root / "github-output"),
            LICENSE_KEY="LIC",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="request-token",
        )
        for name in ("STAGE_DIR", "GUIDE_STATE", "LLM", "GITHUB_ACTIONS"):
            self.env.pop(name, None)
        for name, kwargs in (
            ("_github_json", {"side_effect": _github_json}),
            ("_contents", {"return_value": "base"}),
            ("call_graph", {"return_value": {"nodes": {}, "edges": []}}),
            ("read_analysis", {"return_value": (_analysis([]), {})}),
        ):
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def serve(self, respond) -> _Server:
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env.update(
            CLOSED_FUNCTIONS_URL=service.url,
            ACTIONS_ID_TOKEN_REQUEST_URL=f"{service.url}/oidc",
            GITHUB_GRAPHQL_URL=f"{service.url}/graphql",
        )
        return service

    def run_main(self) -> list[str]:
        Path(self.env["GITHUB_OUTPUT"]).write_text("")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(remote_features.main(self.env), 0)
        return [str(call.args[0]) for call in printed.call_args_list]

    def test_the_guide_keeps_its_credentials_while_the_interface_mints_its_own_beside_it(self):
        # Whoever mints first is held until the other has minted its token, read its license and sent its
        # request: a credential file the two shared would be gone by then, and the first request would go
        # without its license or not at all.
        minted, sent = threading.Event(), threading.Event()
        mints = []

        def respond(path, body):
            if path.startswith("/oidc"):
                mints.append(path)
                if len(mints) == 1:
                    sent.wait(30)
                else:
                    minted.set()
                return 200, {"value": "oidc"}
            if path == "/graphql":
                return 200, {"data": {"repository": {"refs": {"nodes": []}}}}
            if minted.is_set():
                sent.set()
            return _interface_answer(path, body) if path == "/v1/interface" else (200, {"guide": GUIDE})

        service = self.serve(respond)
        self.run_main()
        authorization = {
            r["path"]: r["headers"]["Authorization"] for r in service.requests if r["path"].startswith("/v1/")
        }
        bearer = "Bearer oidc~codeboarding-license~LIC"
        self.assertEqual(authorization, {"/v1/review-guide": bearer, "/v1/interface": bearer})
        self.assertEqual(len(mints), 2, "each mints its own token")
        self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE)
        self.assertEqual(_read(self.env, "closed/interface.json")["sha"], self.head)
        self.assertEqual(list(self.root.glob("**/codeboarding-guide-license.txt")), [], "nothing on disk")

    def test_its_log_files_and_outputs_reach_the_review_only_once_it_is_done(self):
        # What the process left in its own directory, and nothing before it ended.
        work = Path(self.env["INTERFACE_DIR"])
        (work / "closed").mkdir(parents=True)
        (work / "closed" / "interface.json").write_text('{"sha": "H",  "extractor": "x"}')
        (work / "closed" / "interface.base.json").write_text('{"sha": "B",  "extractor": "x"}')
        (work / "log").write_text("Interface: read the interface of H.\n")
        (work / "outputs").write_text("head_store=codeboarding-interface-h-t\n")
        done = subprocess.Popen([sys.executable, "-c", "pass"])
        done.wait()
        Path(self.env["GITHUB_OUTPUT"]).write_text("pointer=true\n")
        with mock.patch("builtins.print") as printed:
            remote_features.finish_interface((done, time.monotonic()), self.env, {"head": "H"})
        self.assertEqual(printed.call_args_list, [mock.call("Interface: read the interface of H.\n", end="")])
        closed = Path(self.env["ARTIFACT_DIR"]) / "closed"
        for name in ("interface.json", "interface.base.json"):
            self.assertEqual((closed / name).read_bytes(), (work / "closed" / name).read_bytes())
        self.assertEqual(
            Path(self.env["GITHUB_OUTPUT"]).read_text(), "pointer=true\nhead_store=codeboarding-interface-h-t\n"
        )

    def test_an_interface_past_its_bound_is_stopped_and_its_head_gets_an_error_document(self):
        self.serve(lambda path, body: (200, {"value": "oidc"} if path.startswith("/oidc") else {"guide": GUIDE}))
        sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
        real_popen = subprocess.Popen
        with (
            mock.patch.object(remote_features, "INTERFACE_STEP_SECONDS", 0.5),
            mock.patch.object(remote_features, "INTERFACE_GRACE_SECONDS", 0.5),
            mock.patch.object(
                remote_features.subprocess, "Popen", lambda _argv, **kwargs: real_popen(sleeper, **kwargs)
            ),
        ):
            started = time.monotonic()
            printed = self.run_main()
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("::notice::Interface stopped: still reading after its 0.5 seconds", printed)
        document = _read(self.env, "closed/interface.json")
        self.assertEqual((document["sha"], document["error"]), (self.head, "request_failed"))
        self.assertIn("stopped (exit -9) before saving a result", document["detail"])
        self.assertEqual(_read(self.env, "review_guide.json"), SAVED_GUIDE, "the guide is untouched")

    def test_nothing_is_started_without_a_url(self):
        self.env["CLOSED_FUNCTIONS_URL"] = ""
        with mock.patch.object(remote_features.subprocess, "Popen") as popen:
            self.run_main()
        popen.assert_not_called()
        self.assertFalse(Path(self.env["INTERFACE_DIR"]).exists())


if __name__ == "__main__":
    unittest.main()
