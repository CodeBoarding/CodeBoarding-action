"""Direct endpoint, source and provider contracts for the optional review requests."""

import contextlib
import hashlib
import importlib.util
import io
import json
import lzma
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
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
# The real one, which _ServiceCase stubs: StartInterfaceTests runs it.
START_INTERFACE = remote_features.start_interface
# Run alone, as tests.test_remote_features, the tests directory is not on the path.
sys.path.insert(0, str(_SCRIPT.parent.parent / "tests"))
from test_action_state import GH_STUB  # noqa: E402  the artifact store fetch-state.sh reads

INPUTS = {"head.json", "base.json", "metadata.json", "pr.json", "pr-files.json", "files.json"}
GUIDE = {"version": 1, "changes": [{"id": "u1"}]}
ENVELOPE = {
    "feature": "architecture",
    "schema": 2,
    "status": "partial",
    "repo": "o/r",
    "pr": 7,
    "headSha": "H",
    "generator": {"model": "m", "hosted": True, "version": "v"},
    "coverage": {"languages": ["Python"], "files": {"seen": 2, "total": 2}},
    "data": {"findings": []},
    "reason": "source omitted",
}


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
            self.assertEqual(json.loads(bundle["metadata.json"]), {"head_sha": "H", "base_sha": "B", "pr_number": "7"})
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
                self.assertEqual(
                    json.loads(remote_features.collect(env)["files.json"]),
                    {"H:app.py": "head content"},
                )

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
                if provider == "aws_bedrock":
                    env["AWS_BEDROCK_REGION"] = "eu-west-1"
                    host = host.format(region="eu-west-1")
                env[f"{provider.upper()}_BASE_URL"] = f"https://{host}/v1"
                headers = remote_features.model_headers(env)
                self.assertEqual(headers["x-llm-api-key"], "k")
                self.assertEqual(headers["x-llm-model"], "analysis")
                if provider == "aws_bedrock":
                    self.assertEqual(headers["x-llm-region"], "eu-west-1")

    def test_key_is_unwrapped_the_way_the_analysis_reads_it(self):
        bedrock = {"LLM": "aws_bedrock", "AWS_BEDROCK_REGION": "us-east-1"}
        for env, want in (
            ({"LLM": "anthropic", "ANTHROPIC_API_KEY": ' ANTHROPIC_API_KEY="sk-ant-test"\n'}, "sk-ant-test"),
            ({"LLM": "openai", "OPENAI_API_KEY": "'sk-test'"}, "sk-test"),
            ({**bedrock, "AWS_BEDROCK_API_KEY": "AWS_BEARER_TOKEN_BEDROCK=abc="}, "abc="),
        ):
            with self.subTest(llm=env["LLM"]):
                self.assertEqual(remote_features.model_headers(env)["x-llm-api-key"], want)

    def test_unsupported_self_hosted_and_missing_key_never_fall_back(self):
        for env in (
            {"LLM": "litellm", "LITELLM_API_KEY": "k"},
            {"LLM": "ollama", "OLLAMA_API_KEY": "k", "OLLAMA_BASE_URL": "http://10.0.0.5:11434"},
            {"LLM": "openai", "OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "https://gateway.corp/v1"},
            {"LLM": "anthropic"},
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
            # MergeRiskTests gives the pull request some files.
            ("merge_risk_pull", {"side_effect": remote_features.Skip("no files in this stub")}),
            # InterfaceSyncTests and InterfaceReviewTests read it; StartInterfaceTests start it.
            ("start_interface", {}),
        ):
            patch = mock.patch.object(remote_features, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def run_service(self, respond=None):
        service = _Server(
            respond
            or (
                lambda p, b: (
                    200,
                    (
                        {"guide": GUIDE, "usage": {}, "timingsMs": {}}
                        if p == "/v1/review-guide"
                        else {"envelope": ENVELOPE, "usage": {}}
                    ),
                )
            )
        )
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url + "/"
        with mock.patch("builtins.print"):
            self.assertEqual(remote_features.main(self.env), 0)
        return service


class EndpointTests(_ServiceCase):
    def test_exactly_two_posts_shared_inputs_and_fixed_outputs(self):
        service = self.run_service()
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)
        self.assertEqual(
            sorted(written.name for written in (Path(self.env["ARTIFACT_DIR"]) / "closed").iterdir()),
            ["architecture.json", "bundle.json.xz"],
        )
        self.assertEqual(sorted(r["path"] for r in service.requests), ["/v1/architecture", "/v1/review-guide"])
        bodies = {}
        for request in service.requests:
            self.assertEqual(request["method"], "POST")
            self.assertEqual(request["headers"]["Authorization"], "Bearer ghs_run")
            bodies[request["path"]] = json.loads(lzma.decompress(request["body"]))
        guide, arch = bodies["/v1/review-guide"], bodies["/v1/architecture"]
        self.assertEqual(set(guide["files"]), INPUTS)
        self.assertEqual(set(arch["files"]), INPUTS | {"source.json"})
        self.assertEqual({k: arch["files"][k] for k in INPUTS}, guide["files"])
        self.assertEqual((arch["version"], arch["repo"], arch["pr"]), (1, "o/r", 7))

    def test_http_failures_isolated_in_both_directions(self):
        self.run_service(
            lambda p, b: (500, {"message": "broken"}) if p.endswith("architecture") else (200, {"guide": GUIDE})
        )
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "failed")
        (Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").unlink()
        self.run_service(lambda p, b: (500, {}) if p.endswith("review-guide") else (200, {"envelope": ENVELOPE}))
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").exists())

    def test_malformed_responses_do_not_block_other_call(self):
        self.run_service(lambda p, b: (200, []) if p.endswith("architecture") else (200, {"guide": GUIDE}))
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "failed")

    def test_quota_is_skipped(self):
        self.run_service(lambda p, b: (402, {"message": "token limit"}))
        self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "skipped")

    def test_all_architecture_statuses_preserved(self):
        for status in ("ok", "partial", "skipped", "failed"):
            envelope = {**ENVELOPE, "status": status}
            self.run_service(lambda p, b: (200, {"guide": GUIDE, "envelope": envelope}))
            self.assertEqual(_read(self.env, "closed/architecture.json"), envelope)

    def test_unsupported_provider_still_gets_measured_architecture(self):
        self.env.update(LLM="litellm", LITELLM_API_KEY="secret")
        service = self.run_service()
        self.assertEqual([r["path"] for r in service.requests], ["/v1/architecture"])
        headers = {k.lower(): v for k, v in service.requests[0]["headers"].items()}
        self.assertEqual(headers["x-llm-provider"], "litellm")
        self.assertNotIn("x-llm-api-key", headers)
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").exists())

    def test_missing_shared_input_records_failure_without_requests(self):
        (Path(self.env["HEAD_ANALYSIS_PATH"]).parent / "static_analysis.pkl").unlink()
        self.assertEqual(self.run_service().requests, [])
        self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "failed")

    def test_both_requests_can_run_concurrently(self):
        barrier = threading.Barrier(2)

        def respond(path, body):
            barrier.wait(timeout=5)
            return 200, {"guide": GUIDE, "envelope": ENVELOPE}

        self.run_service(respond)
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)

    def test_empty_url_disables_both(self):
        self.env["CLOSED_FUNCTIONS_URL"] = ""
        with mock.patch.object(remote_features, "_post") as post:
            self.assertEqual(remote_features.main(self.env), 0)
            post.assert_not_called()
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "closed").exists())

    def run_counting(self, **patches):
        """run_service with `patches` on remote_features, and how often it compressed."""
        compress = mock.Mock(wraps=lzma.compress)
        with mock.patch.object(lzma, "compress", compress), mock.patch.dict(remote_features.__dict__, patches):
            service = self.run_service()
        return {r["path"]: r["body"] for r in service.requests}, compress.call_count

    def test_without_source_both_send_one_body_compressed_once(self):
        for failure in (False, True):
            self.env["CLOSED_FEATURES_SOURCE"] = "false"
            patches = {"collect_source": mock.Mock(side_effect=OSError())} if failure else {}
            bodies, compressions = self.run_counting(**patches)
            self.assertEqual((compressions, len(set(bodies.values()))), (1, 1))
            body = json.loads(lzma.decompress(bodies["/v1/architecture"]))
            self.assertNotIn("source.json", body["files"])
            self.assertIn("reading it failed" if failure else "turned off", body["omitted"]["source.json"])

    def test_source_is_compressed_once_more_and_only_for_architecture(self):
        bodies, compressions = self.run_counting(collect_source=mock.Mock(return_value=("{}", None)))
        self.assertEqual(compressions, 2)
        self.assertNotEqual(bodies["/v1/architecture"], bodies["/v1/review-guide"])

    def test_either_limit_omits_source_then_skips_if_required_inputs_too_large(self):
        with mock.patch.object(remote_features, "collect_source", return_value=(None, "off")):
            without_source = max(len(lzma.decompress(r["body"])) for r in self.run_service().requests)
        # Random source is over the compressed limit; repeated source compresses to almost nothing and is
        # over the JSON limit only.
        for limit, room, source in (
            ("MAX_COMPRESSED_BYTES", 1000, random.Random(572).randbytes(2000).hex()),
            ("MAX_FEATURE_JSON_BYTES", without_source + 1000, "x" * 100_000),
        ):
            bodies, compressions = self.run_counting(
                **{limit: room, "collect_source": mock.Mock(return_value=(source, None))}
            )
            # Architecture sends the guide's body, which already says why source is missing.
            self.assertEqual(bodies["/v1/architecture"], bodies["/v1/review-guide"])
            self.assertEqual(compressions, 2 if limit == "MAX_COMPRESSED_BYTES" else 1)
            body = json.loads(lzma.decompress(bodies["/v1/architecture"]))
            self.assertNotIn("source.json", body["files"])
            self.assertIn("too large", body["omitted"]["source.json"])
            with mock.patch.object(remote_features, limit, 1):
                self.assertEqual(self.run_service().requests, [])
            self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "skipped")


RISK_CHECKLIST = {
    "model": "typesafe/jev-1.14-20261014",
    "version": 1,
    "probabilities": {"signin": 0.1, "billing": 0.95},
    "cut": False,
    "yes": ["billing"],
    "decided": True,
    "reviewed": True,
}
RISK_ANSWER = {
    "status": "ok",
    "facts": {"files": 1, "sourceFiles": 1, "srcLines": 60, "tests": 0, "patches": "all"},
    "checklist": RISK_CHECKLIST,
    "reasons": [
        {
            "level": "medium",
            "code": "checklist",
            "params": {"question": "billing"},
            "explanation": "Changes what an order is charged.",
            "file": "app.py",
            "line": 1,
            "side": "RIGHT",
            "id": "W1",
            "shown": True,
        },
        {"level": "low", "code": "no_tests", "params": {"srcLines": 60}},
    ],
    "sensitive": ["billing"],
    "usage": {"checklist": {"inputTokens": 900, "cost": 0.00004}},
}
RISK_FILES = [{"filename": "app.py", "additions": 60, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+x"}]


def _answer(path, body):
    if path == "/v1/merge-risk":
        return 200, RISK_ANSWER
    return 200, {"guide": GUIDE, "envelope": ENVELOPE}


class MergeRiskTests(_ServiceCase):
    """Merge risk is a third request beside the guide and architecture, from the pull request's files
    rather than the analysis, and no failure of one reaches another."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(
            remote_features, "merge_risk_pull", return_value=("Add a route", "Adds GET /items.", RISK_FILES)
        )
        self.files = patch.start()
        self.addCleanup(patch.stop)
        self.env["GITHUB_OUTPUT"] = str(Path(self.env["ARTIFACT_DIR"]).parent / "github_output")

    def result(self):
        path = Path(self.env["ARTIFACT_DIR"]) / "closed" / "merge_risk.json"
        return json.loads(path.read_text()) if path.exists() else None

    def output(self):
        path = Path(self.env["GITHUB_OUTPUT"])
        return path.read_text() if path.exists() else ""

    def sent(self, service):
        """The merge-risk request the service received, decoded."""
        [request] = [sent for sent in service.requests if sent["path"] == "/v1/merge-risk"]
        return json.loads(lzma.decompress(request["body"]))

    def test_sends_the_file_list_and_keeps_the_answer_with_the_head_it_describes(self):
        service = self.run_service(_answer)
        self.files.assert_called_once_with({"repo": "o/r", "pr": 7, "head": "H"})
        self.assertEqual(
            self.sent(service),
            {
                "version": 2,
                "repo": "o/r",
                "pr": 7,
                "title": "Add a route",
                "description": "Adds GET /items.",
                "files": RISK_FILES,
            },
        )
        stored = {key: value for key, value in RISK_ANSWER.items() if key != "usage"}
        expected = {"feature": "merge-risk", "schema": 2, "repo": "o/r", "pr": 7, "headSha": "H", **stored}
        self.assertEqual(self.result(), expected)
        self.assertEqual(self.output(), f"merge_risk_line={remote_features.merge_risk_line(expected)}\n")
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)

    def test_a_failed_merge_risk_writes_nothing_and_leaves_the_others_alone(self):
        self.run_service(lambda path, body: (500, {}) if path == "/v1/merge-risk" else _answer(path, body))
        self.assertIsNone(self.result())
        self.assertEqual(self.output(), "")
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)
        self.files.side_effect = remote_features.Skip("the pull request moved on to a newer head")
        self.run_service(_answer)
        self.assertIsNone(self.result())

    def test_merge_risk_does_not_need_the_analysis_or_the_guide(self):
        (Path(self.env["HEAD_ANALYSIS_PATH"]).parent / "static_analysis.pkl").unlink()
        service = self.run_service(_answer)
        self.assertEqual([sent["path"] for sent in service.requests], ["/v1/merge-risk"])
        self.assertEqual(self.result()["reasons"], RISK_ANSWER["reasons"])
        self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "failed")

    def test_without_room_for_patches_it_sends_the_files_without_them(self):
        patch = random.Random(693).randbytes(3000).hex()
        self.files.return_value = ("Add a route", "", [{**RISK_FILES[0], "patch": patch}])
        with mock.patch.object(remote_features, "MAX_COMPRESSED_BYTES", 2000):
            service = self.run_service(_answer)
        self.assertEqual(self.sent(service)["files"], [{**RISK_FILES[0], "patch": None}])

    def test_with_source_turned_off_it_sends_the_files_without_patches(self):
        for setting in ("false", " False\n"):
            self.env["CLOSED_FEATURES_SOURCE"] = setting
            sent = self.sent(self.run_service(_answer))
            self.assertEqual(sent["files"], [{**RISK_FILES[0], "patch": None}])
            self.assertEqual(sent["description"], "")
            self.assertEqual(self.result()["facts"], RISK_ANSWER["facts"])
        self.env["CLOSED_FEATURES_SOURCE"] = "true"
        self.assertEqual(self.sent(self.run_service(_answer))["files"], RISK_FILES)

    def run_logged(self, respond):
        """run_service, and the lines it printed."""
        service = _Server(respond)
        self.addCleanup(service.close)
        self.env["CLOSED_FUNCTIONS_URL"] = service.url
        with mock.patch("builtins.print") as log:
            self.assertEqual(remote_features.main(self.env), 0)
        return service, [call.args[0] for call in log.call_args_list]

    def test_a_checklist_that_did_not_run_is_logged_stored_and_rides_on_the_line(self):
        unchecked = {
            **RISK_ANSWER,
            "status": "partial",
            "unchecked": "no_patches",
            "checklist": None,
            "facts": {**RISK_ANSWER["facts"], "patches": "none"},
            "reasons": [RISK_ANSWER["reasons"][1]],
        }
        self.env["CLOSED_FEATURES_SOURCE"] = "false"
        _, printed = self.run_logged(
            lambda path, body: (200, unchecked) if path == "/v1/merge-risk" else _answer(path, body)
        )
        self.assertIn(
            "::notice::merge-risk checklist did not run (source is off for this workflow): "
            "the level reads as not assessed",
            printed,
        )
        self.assertEqual((self.result()["status"], self.result()["unchecked"]), ("partial", "no_patches"))
        self.assertIn('"checked":false', self.output())
        self.env["CLOSED_FEATURES_SOURCE"] = "true"
        _, printed = self.run_logged(_answer)
        self.assertFalse([line for line in printed if "merge-risk" in line])
        for code, why in (
            ("no_patches", "the diff was too large to send"),
            ("no_model", "no model was available to answer it"),
            ("a_new_code", "a_new_code"),
        ):
            answer = {**unchecked, "unchecked": code}
            _, printed = self.run_logged(
                lambda path, body: (200, answer) if path == "/v1/merge-risk" else _answer(path, body)
            )
            self.assertIn(
                f"::notice::merge-risk checklist did not run ({why}): the level reads as not assessed", printed
            )
        some = {**RISK_ANSWER, "facts": {**RISK_ANSWER["facts"], "patches": "some"}}
        _, printed = self.run_logged(
            lambda path, body: (200, some) if path == "/v1/merge-risk" else _answer(path, body)
        )
        self.assertIn("::notice::merge-risk read some of the patches: GitHub left some out", printed)

    def test_credentials_that_cannot_be_had_fail_every_feature(self):
        for name in ("_bearer", "model_headers"):
            with self.subTest(name=name):
                with mock.patch.object(remote_features, name, side_effect=RuntimeError("no credentials")):
                    service, printed = self.run_logged(_answer)
                reason = "getting credentials failed: RuntimeError: no credentials"
                self.assertIn(f"::notice::merge-risk failed: {reason}", printed)
                self.assertIn(f"::notice::review-guide failed: {reason}", printed)
                self.assertEqual(service.requests, [])
                self.assertIsNone(self.result())
                self.assertEqual(_read(self.env, "closed/architecture.json")["status"], "failed")

    def test_every_feature_carries_the_runs_own_credentials_and_provider(self):
        self.env.update({"LLM": "openai", "OPENAI_API_KEY": "sk-their", "AGENT_MODEL": "gpt-5.5"})
        service = self.run_service(_answer)
        headers = [{name.lower(): value for name, value in sent["headers"].items()} for sent in service.requests]
        self.assertEqual(
            [
                (sent["authorization"], sent["x-llm-provider"], sent["x-llm-api-key"], sent["x-llm-model"])
                for sent in headers
            ],
            [("Bearer ghs_run", "openai", "sk-their", "gpt-5.5")] * 3,
        )

    def test_an_answer_without_a_known_status_facts_or_lists_is_refused(self):
        facts = RISK_ANSWER["facts"]
        refused = {
            "status": ({"status": "done"}, "the service returned merge-risk status 'done'"),
            "no status": ({"status": None}, "the service returned merge-risk status None"),
            "reasons": ({"reasons": None}, "the service returned no merge-risk reasons list"),
            "sensitive": ({"sensitive": "billing"}, "the service returned no merge-risk sensitive list"),
            "sensitive non-string": (
                {"sensitive": ["billing", 3]},
                "the service returned a merge-risk sensitive question that is not a string",
            ),
            "reason without level": (
                {"reasons": [{"code": "no_tests"}]},
                "the service returned a merge-risk reason without a level and a code",
            ),
            "reason without code": (
                {"reasons": [{"level": "low"}]},
                "the service returned a merge-risk reason without a level and a code",
            ),
            "reason not an object": (
                {"reasons": ["no_tests"]},
                "the service returned a merge-risk reason without a level and a code",
            ),
            **{
                f"facts without {fact}": (
                    {"facts": {key: value for key, value in facts.items() if key != fact}},
                    f"the service returned merge-risk facts without {fact}",
                )
                for fact in ("srcLines", "sourceFiles", "patches")
            },
            "checklist": (
                {"checklist": ["contract"]},
                "the service returned a merge-risk checklist that is not an object",
            ),
        }
        for case, (change, message) in refused.items():
            with self.subTest(case=case):
                answer = {**RISK_ANSWER, **change}
                _, printed = self.run_logged(
                    lambda path, body: (200, answer) if path == "/v1/merge-risk" else _answer(path, body)
                )
                self.assertIsNone(self.result())
                self.assertEqual(self.output(), "")
                self.assertIn(f"::notice::merge-risk failed: {message}", printed)

    def test_merge_risk_compresses_fast_and_the_guide_as_before(self):
        presets = {}
        compress = lzma.compress

        def recording(data, preset):
            presets[json.loads(data).get("files").__class__.__name__] = preset
            return compress(data, preset=preset)

        with mock.patch.object(lzma, "compress", side_effect=recording):
            self.run_service(_answer)
        # Merge risk sends a list of files; the guide and architecture a dict of named files.
        self.assertEqual(presets, {"list": remote_features.MERGE_RISK_PRESET, "dict": 9 | lzma.PRESET_EXTREME})

    def test_a_huge_diff_goes_without_patches_compressed_once_and_quickly(self):
        clearly_over = remote_features.MERGE_RISK_PATCH_RATIO * remote_features.MAX_COMPRESSED_BYTES
        patch_bytes = 1_000_000
        files = [
            {"filename": f"gen/f{index}.py", "additions": 20_000, "deletions": 0, "patch": "+" * patch_bytes}
            for index in range(clearly_over // patch_bytes + 1)
        ]
        compressed = []
        compress = lzma.compress

        def recording(data, preset):
            compressed.append(len(data))
            return compress(data, preset=preset)

        started = time.monotonic()
        with mock.patch.object(lzma, "compress", side_effect=recording):
            data = remote_features.merge_risk_request({"repo": "o/r", "pr": 7}, "t", "", files, with_patches=True)
        elapsed = time.monotonic() - started
        sent = json.loads(lzma.decompress(data))["files"]
        self.assertEqual(sent, [{**file, "patch": None} for file in files])
        self.assertEqual(len(compressed), 1)  # only the list without patches
        self.assertLess(compressed[0], 10_000)
        self.assertLess(elapsed, 5)


@contextlib.contextmanager
def _written(path, text):
    """`path` holding `text` for the duration."""
    before = path.read_text()
    path.write_text(text)
    try:
        yield
    finally:
        path.write_text(before)


# Architecture's envelope as the service writes it when it read everything and every check ran.
SERVED_ENVELOPE = {
    **{name: value for name, value in ENVELOPE.items() if name != "reason"},
    "status": "ok",
    "coverage": {
        "languages": ["Python"],
        "files": {"seen": 2, "total": 2},
        "unread": [],
        "partlyRead": 0,
        "skippedFiles": 0,
        "source": True,
    },
}


def _complete(path, body):
    """Every feature answering in full."""
    if path == "/v1/merge-risk":
        return 200, RISK_ANSWER
    return 200, {"guide": GUIDE, "status": "ok", "envelope": SERVED_ENVELOPE}


def _served(architecture: dict, merge_risk: dict):
    """The service answering with these changes to architecture's envelope and merge risk's answer, and the
    guide in full."""

    def respond(path, body):
        if path == "/v1/merge-risk":
            return 200, {**RISK_ANSWER, **merge_risk}
        return 200, {"guide": GUIDE, "status": "ok", "envelope": {**SERVED_ENVELOPE, **architecture}}

    return respond


class ReuseTests(_ServiceCase):
    """A review that would send the pull request's last requests again takes that run's answers and asks the
    service nothing; anything else asks it, as before."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(
            remote_features, "merge_risk_pull", return_value=("Add a route", "Adds GET /items.", RISK_FILES)
        )
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = Path(self.env["RUNNER_TEMP"])
        self.respond = _complete
        self.service = _Server(lambda path, body: self.respond(path, body))
        self.addCleanup(self.service.close)
        self.env.update(
            CLOSED_FUNCTIONS_URL=self.service.url + "/",
            GITHUB_OUTPUT=str(self.tmp / "github_output"),
            SAVE_RESULTS_DIR=str(self.tmp / "out" / "service"),
            PREVIOUS_RESULTS_DIR=str(self.tmp / "service"),
        )
        sent, _ = self.run_review()
        self.assertEqual(sorted(r["path"] for r in sent), ["/v1/architecture", "/v1/merge-risk", "/v1/review-guide"])
        self.answers = self.written()
        self.next_run()

    def run_review(self):
        """The requests one review sent and its log."""
        before = len(self.service.requests)
        with mock.patch("builtins.print") as printed:
            self.assertEqual(remote_features.main(self.env), 0)
        return self.service.requests[before:], "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)

    def written(self):
        """What the review holds from the service, and the line it hands to the comment."""
        artifact = Path(self.env["ARTIFACT_DIR"])
        files = {
            str(path.relative_to(artifact)): path.read_bytes()
            for path in artifact.rglob("*")
            if path.is_file() and path.name != "metadata.json"
        }
        return files, Path(self.env["GITHUB_OUTPUT"]).read_text()

    def next_run(self):
        """The next run of the pull request: the kept answers fetched, none of this review's files."""
        previous = Path(self.env["PREVIOUS_RESULTS_DIR"])
        shutil.rmtree(previous, ignore_errors=True)
        if Path(self.env["SAVE_RESULTS_DIR"]).exists():
            shutil.copytree(self.env["SAVE_RESULTS_DIR"], previous)
        artifact = Path(self.env["ARTIFACT_DIR"])
        shutil.rmtree(artifact / "closed", ignore_errors=True)
        (artifact / "review_guide.json").unlink(missing_ok=True)
        Path(self.env["GITHUB_OUTPUT"]).unlink(missing_ok=True)

    def assert_asked(self, parts=None):
        sent, log = self.run_review()
        self.assertEqual(len(sent), 3, log)
        if parts:
            self.assertIn(f"other inputs ({parts}).", log)
        else:  # the same inputs answered afresh
            self.assertEqual(self.written(), self.answers)

    def test_the_same_requests_take_the_last_answers_and_send_nothing(self):
        # How this run was seeded is not sent, so it does not stand in the way.
        metadata = Path(self.env["ARTIFACT_DIR"]) / "metadata.json"
        run_fields = {"mode": "incremental", "seed_source": "pr-chain", "chain_depth": "2", "base_artifact_id": "9"}
        for _ in range(2):  # kept again, so a third run reuses too
            sent, log = self.run_review()
            self.assertEqual(sent, [])
            self.assertIn("Reused the review service's answers", log)
            self.assertEqual(self.written(), self.answers)
            self.next_run()
            metadata.write_text(json.dumps({**json.loads(metadata.read_text()), **run_fields}))

    def test_each_input_a_request_sends_asks_again(self):
        checkout = Path(self.env["CHECKOUT_DIR"]) / "app.py"
        metadata = Path(self.env["ARTIFACT_DIR"]) / "metadata.json"
        node = {"file": "app.py", "start": 1, "end": 2, "cb": False}
        graphs = {"head": {"nodes": {"app.main": node}, "edges": []}, "base": {"nodes": {}, "edges": []}}
        edited = lambda path: {"title": "Two", "body": "Edited"} if path.endswith("/pulls/7") else _github_json(path)
        licensed = {"LICENSE_KEY": "lic", "ACTIONS_ID_TOKEN_REQUEST_URL": "u", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t"}
        changes = {
            "head.json": mock.patch.object(
                remote_features, "call_graph", side_effect=lambda path: graphs[path.parent.name]
            ),
            "files.json, metadata.json": _written(
                metadata, json.dumps({"head_sha": "H", "base_sha": "TIP", "merge_base_sha": "B2"})
            ),
            "files.json, source.json": _written(checkout, "edited head content"),
            "pr.json": mock.patch.object(remote_features, "_github_json", side_effect=edited),
            # Merge risk sends neither the description nor the patches then.
            "merge-risk, source.json": mock.patch.dict(self.env, CLOSED_FEATURES_SOURCE="false"),
            "merge-risk": mock.patch.object(
                remote_features, "merge_risk_pull", return_value=("Add a route", "Edited.", RISK_FILES)
            ),
            "caller, model": mock.patch.dict(self.env, LLM="openai", OPENAI_API_KEY="sk-test", MODEL="gpt-x"),
            "caller": mock.patch.dict(self.env, licensed),
        }
        for parts, change in changes.items():
            with self.subTest(parts), mock.patch.object(remote_features, "_bearer", return_value={}):
                with change:
                    self.assert_asked(parts)
                self.next_run()
                # Back as it was: the kept answers are the changed run's now.
                self.assert_asked(parts)
                self.next_run()

    def test_what_merge_risk_does_not_send_does_not_ask_again(self):
        with mock.patch.dict(self.env, CLOSED_FEATURES_SOURCE="false"):
            self.assert_asked("merge-risk, source.json")
            self.answers = self.written()
            self.next_run()
            # With source off neither the description nor the patches go.
            unsent = [{**RISK_FILES[0], "patch": "@@ -0,0 +1 @@\n+y"}]
            with mock.patch.object(remote_features, "merge_risk_pull", return_value=("Add a route", "Edited.", unsent)):
                sent, log = self.run_review()
            self.assertEqual(sent, [], log)

    def test_merge_risk_goes_before_the_analysis_when_its_request_changed(self):
        asked, waited, bodies = threading.Event(), [], remote_features.feature_bodies

        def respond(path, body):
            if path == "/v1/merge-risk":
                asked.set()
            return _complete(path, body)

        def after_merge_risk(ctx, env):
            waited.append(asked.wait(10))
            return bodies(ctx, env)

        self.respond = respond
        with (
            mock.patch.object(remote_features, "feature_bodies", side_effect=after_merge_risk),
            mock.patch.object(remote_features, "merge_risk_pull", return_value=("Add a route", "Edited.", RISK_FILES)),
        ):
            sent, log = self.run_review()
        self.assertEqual(waited, [True])
        self.assertEqual(len(sent), 3, log)

    def test_missing_or_unreadable_answers_ask_again(self):
        previous = Path(self.env["PREVIOUS_RESULTS_DIR"])
        breaks = {
            "nothing fetched": lambda: shutil.rmtree(previous),
            "no key": lambda: (previous / "metadata.json").unlink(),
            "corrupt key": lambda: (previous / "metadata.json").write_text("{"),
            "another kind": lambda: (previous / "metadata.json").write_text('{"kind": "warmstart"}'),
            "no guide": lambda: (previous / "review_guide.json").unlink(),
            "corrupt merge risk": lambda: (previous / "closed" / "merge_risk.json").write_text("{}"),
            "failed architecture": lambda: (previous / "closed" / "architecture.json").write_text(
                json.dumps({**ENVELOPE, "status": "failed"})
            ),
            "partial architecture": lambda: (previous / "closed" / "architecture.json").write_text(
                json.dumps({**SERVED_ENVELOPE, "status": "partial", "undecided": "timeout"})
            ),
            "partial merge risk": lambda: (previous / "closed" / "merge_risk.json").write_text(
                json.dumps(
                    {
                        **json.loads((previous / "closed" / "merge_risk.json").read_text()),
                        "status": "partial",
                        "unchecked": "quota",
                    }
                )
            ),
        }
        for name, damage in breaks.items():
            with self.subTest(name):
                damage()
                self.assert_asked()
                self.next_run()

    def test_answers_that_cannot_all_be_read_leave_nothing_behind(self):
        unreadable = Path(self.env["PREVIOUS_RESULTS_DIR"]) / "closed" / "bundle.json.xz"
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o644)
        self.respond = lambda path, body: (500, {})
        sent, log = self.run_review()
        self.assertEqual(len(sent), 3, log)
        artifact = Path(self.env["ARTIFACT_DIR"])
        # Nothing of the last run's answers stands beside answers that failed.
        self.assertFalse((artifact / "review_guide.json").exists())
        self.assertFalse((artifact / "closed" / "merge_risk.json").exists())

    def test_answers_that_are_not_all_complete_are_not_kept(self):
        partial = {
            "/v1/merge-risk": {**RISK_ANSWER, "status": "partial", "unchecked": "timeout", "checklist": None},
            "/v1/review-guide": {"guide": GUIDE, "status": "partial"},
            "/v1/architecture": {"envelope": {**SERVED_ENVELOPE, "status": "partial", "unreviewed": "model_error"}},
        }
        cases = [(path, (500, {})) for path in partial] + [(path, (200, answer)) for path, answer in partial.items()]
        for failing, answer in cases:
            with self.subTest(failing=failing, status=answer[0]):
                self.respond = lambda path, body: answer if path == failing else _complete(path, body)
                shutil.rmtree(self.env["PREVIOUS_RESULTS_DIR"])
                self.assertEqual(len(self.run_review()[0]), 3)
                self.assertFalse(Path(self.env["SAVE_RESULTS_DIR"]).exists())
                self.next_run()
                self.respond = _complete
                self.assert_asked()
                self.next_run()

    def test_partial_answers_kept_only_when_the_request_decided_them(self):
        """Each case is what the service answers for these settings (licensing-aws handler.py and its
        warnings engine): a step that falls back names why, and only a reason of the request is kept."""
        own = {"LLM": "openai", "OPENAI_API_KEY": "sk-test"}
        unreachable = {"LLM": "litellm", "LITELLM_API_KEY": "secret"}
        source_off = {"CLOSED_FEATURES_SOURCE": "false"}
        partial = {"status": "partial"}
        # Merge risk with no line to read, or no model to read it: facts only.
        unchecked = {**partial, "checklist": None, "reasons": [RISK_ANSWER["reasons"][1]], "sensitive": []}
        no_source = {
            **partial,
            "coverage": {**SERVED_ENVELOPE["coverage"], "source": False},
            "reason": "Whole-repository checks did not run: source is off for this workflow.",
        }
        own_risk = {**partial, "unhinted": "own_model", "checklist": {**RISK_CHECKLIST, "model": None}}
        cases = {
            # The run's own model decides, and the specialists are skipped for it every time.
            "own provider": (own, {**partial, "unhinted": "own_model"}, own_risk, True),
            "own provider, review timed out": (
                own,
                {**partial, "unhinted": "own_model", "unreviewed": "timeout"},
                own_risk,
                False,
            ),
            # No patches go, so merge risk has no line to read; whole-repository checks have no source.
            "source off": (source_off, no_source, {**unchecked, "unchecked": "no_patches"}, True),
            "source off, own provider": (
                {**source_off, **own},
                {**no_source, "unhinted": "own_model"},
                {**unchecked, "unchecked": "no_patches"},
                True,
            ),
            # No model the service can call: no guide, and nothing judges the diff.
            "unreachable provider": (
                unreachable,
                {**partial, "unchecked": "no_model"},
                {**unchecked, "unchecked": "no_model"},
                True,
            ),
            # More than the warnings read in one run, which another run reads no more of.
            "large pull request": (
                {},
                {
                    **partial,
                    "coverage": {**SERVED_ENVELOPE["coverage"], "files": {"seen": 1, "total": 2}, "unread": ["b.py"]},
                    "reason": "This pull request is larger than the warnings read in one run.",
                },
                {},
                True,
            ),
            # The hosted model out of reach, out of quota or failing this once: asking again may reach it.
            "hosted no_model": (
                {},
                {**partial, "unchecked": "no_model"},
                {**unchecked, "unchecked": "no_model"},
                False,
            ),
            "hosted quota": ({}, {}, {**unchecked, "unchecked": "quota"}, False),
            "specialists' key unread": ({}, {**partial, "unhinted": "model_error"}, {}, False),
        }
        for name, (settings, architecture, risk, kept) in cases.items():
            requests = 2 if settings is unreachable else 3
            with self.subTest(name), mock.patch.dict(self.env, settings):
                self.respond = _served(architecture, risk)
                self.next_run()  # nothing of the case before, and nothing kept yet
                shutil.rmtree(self.env["PREVIOUS_RESULTS_DIR"], ignore_errors=True)
                self.assertEqual(len(self.run_review()[0]), requests)
                self.assertEqual(Path(self.env["SAVE_RESULTS_DIR"]).exists(), kept)
                self.next_run()
                sent, log = self.run_review()
                self.assertEqual(len(sent), 0 if kept else requests, log)
                guide = Path(self.env["ARTIFACT_DIR"]) / "review_guide.json"
                self.assertEqual(guide.exists(), settings is not unreachable)

    def test_answers_from_a_run_on_a_fork_are_never_read(self):
        bundle = self.tmp / "service.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            for path in Path(self.env["PREVIOUS_RESULTS_DIR"]).rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(self.env["PREVIOUS_RESULTS_DIR"]))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(GH_STUB)
        (bin_dir / "gh").chmod(0o755)
        for fork, calls in ((True, 3), (False, 0)):
            with self.subTest(fork=fork):
                config = self.tmp / "gh.json"
                artifact = {
                    "id": 1,
                    "name": "codeboarding-service-pr7",
                    "expired": False,
                    "created_at": "2026-12-01T00:00:00Z",
                    "expires_at": "2026-12-06T00:00:00Z",
                    "workflow_run": {"id": 1, "repository_id": 1, "head_repository_id": 2 if fork else 1},
                }
                config.write_text(json.dumps({"artifacts": [artifact], "zips": {"1": str(bundle)}}))
                subprocess.run(
                    [str(Path(__file__).resolve().parent.parent / "scripts" / "action" / "fetch-state.sh")],
                    env={
                        **os.environ,
                        "PATH": f"{bin_dir}:{os.environ['PATH']}",
                        "CB_GH_CONFIG": str(config),
                        "CB_GH_LOG": str(self.tmp / "gh.log"),
                        "ARTIFACT_NAME": artifact["name"],
                        "DEST": self.env["PREVIOUS_RESULTS_DIR"],
                        "REPOSITORY": "o/r",
                        "GH_HOST": "github.com",
                        "RUNNER_TEMP": str(self.tmp),
                    },
                    check=True,
                    capture_output=True,
                )
                sent, log = self.run_review()
                self.assertEqual(len(sent), calls, log)
                self.assertEqual(self.written(), self.answers)
                self.next_run()


class MergeRiskPullTests(unittest.TestCase):
    """The file list is the pull request's, page by page, and only while its head is the run's."""

    def test_reads_every_page_and_keeps_the_fields_the_service_reads(self):
        changed = [
            {"filename": f"f{index}.py", "status": "added", "additions": index, "deletions": 0} for index in range(130)
        ]
        pages = {"page=1": changed[:100], "page=2": changed[100:]}

        def github(path):
            if path.endswith("/pulls/7"):
                return {"head": {"sha": "H"}, "title": "Add files", "body": "Why."}
            return pages[path.rsplit("&", 1)[1]]

        with mock.patch.object(remote_features, "_github_json", side_effect=github):
            title, description, files = remote_features.merge_risk_pull({"repo": "o/r", "pr": 7, "head": "H"})
        self.assertEqual((title, description, len(files)), ("Add files", "Why.", 130))
        self.assertEqual(files[129], {"filename": "f129.py", "additions": 129, "deletions": 0, "patch": None})

    def test_a_head_that_moved_on_is_skipped(self):
        def github(path):
            return {"head": {"sha": "newer"}} if path.endswith("/pulls/7") else []

        with mock.patch.object(remote_features, "_github_json", side_effect=github):
            with self.assertRaises(remote_features.Skip):
                remote_features.merge_risk_pull({"repo": "o/r", "pr": 7, "head": "H"})


class MergeRiskLineTests(unittest.TestCase):
    def test_a_negative_number_reads_back_and_an_oversized_line_is_left_out(self):
        result = {
            "headSha": "abc123",
            "sensitive": [],
            "checklist": None,
            "facts": {"srcLines": 3, "sourceFiles": 1},
            "reasons": [{"level": "low", "code": "future_rule", "params": {"delta": -4}}],
        }
        line = remote_features.merge_risk_line(result)
        payload = re.fullmatch(r"<!-- codeboarding:merge_risk (\{.*\}) -->", line).group(1)
        self.assertEqual(json.loads(payload)["reasons"][0]["params"], {"delta": -4})
        huge = {**result, "reasons": [{"level": "low", "code": "x" * 9000, "params": {}}]}
        self.assertIsNone(remote_features.merge_risk_line(huge))

    def test_nothing_in_the_line_can_end_the_comment_and_json_reads_it_back(self):
        reason = {
            "level": "medium",
            "code": "checklist",
            "params": {"question": "a-->b<c>=d"},
            "file": "x",
            "line": 3,
            "explanation": "Calls --> the <billing> service.",
        }
        result = {
            "headSha": "abc123",
            "sensitive": ["signin"],
            "checklist": RISK_CHECKLIST,
            "facts": {"srcLines": 1815, "sourceFiles": 31, "tests": 0, "patches": "some"},
            "reasons": [reason],
        }
        match = re.fullmatch(r"<!-- codeboarding:merge_risk (\{.*\}) -->", remote_features.merge_risk_line(result))
        payload = match.group(1) if match else ""
        for char in "<>=":
            self.assertNotIn(char, payload)
        self.assertEqual(
            json.loads(payload),
            {
                "v": 2,
                "head": "abc123",
                "checked": True,
                "sensitive": ["signin"],
                "srcLines": 1815,
                "sourceFiles": 31,
                "reasons": [{"level": "medium", "code": "checklist", "params": reason["params"]}],
            },
        )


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

    def test_kept_without_architectures_source(self):
        with mock.patch.object(remote_features, "collect_source", return_value=('{"a.py": "x"}', None)):
            service = self.run_service()
        architecture = next(request["body"] for request in service.requests if request["path"] == "/v1/architecture")
        self.assertNotEqual(self.bundle().read_bytes(), architecture)
        self.assertNotIn("source.json", json.loads(lzma.decompress(self.bundle().read_bytes()))["files"])

    def test_kept_when_the_guide_request_went_out_but_failed(self):
        self.run_service(
            lambda path, body: (500, {}) if path.endswith("review-guide") else (200, {"envelope": ENVELOPE})
        )
        self.assertTrue(self.bundle().is_file())
        self.assertFalse((Path(self.env["ARTIFACT_DIR"]) / "review_guide.json").exists())

    def assert_not_kept(self):
        self.assertFalse(self.bundle().exists())
        self.assertTrue((Path(self.env["ARTIFACT_DIR"]) / "closed" / "architecture.json").is_file())

    def test_not_written_when_inputs_are_missing(self):
        (Path(self.env["HEAD_ANALYSIS_PATH"]).parent / "static_analysis.pkl").unlink()
        self.assertEqual(self.run_service().requests, [])
        self.assert_not_kept()

    def test_not_written_when_the_guide_cannot_call_the_provider(self):
        self.env.update(LLM="litellm", LITELLM_API_KEY="secret")
        self.assertEqual([request["path"] for request in self.run_service().requests], ["/v1/architecture"])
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
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(_read(self.env, "closed/architecture.json"), ENVELOPE)


class SourceTests(unittest.TestCase):
    def test_tracked_extensions_exclusions_limits_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            names = [
                "a.py",
                "a.ts",
                "a.tsx",
                "a.js",
                "a.jsx",
                "a.mjs",
                "a.cjs",
                "a.cs",
                "a.csproj",
                "b.txt",
                "docs/d.py",
                "node_modules/n.js",
                "a.min.js",
                "a.d.ts",
                "binary.py",
                "big.py",
            ]
            for name in names:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
            (root / "binary.py").write_bytes(b"\xff")
            (root / "big.py").write_text("x" * 300_001)
            (root / "link.py").symlink_to(root / "a.py")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True)
            (root / "untracked.py").write_text("not tracked")
            text, why = remote_features.collect_source({"CHECKOUT_DIR": tmp})
            self.assertEqual(set(json.loads(text)), set(names[:9]))
            self.assertIsNone(why)
            with mock.patch.object(remote_features, "MAX_SOURCE_BYTES", 1):
                text, why = remote_features.collect_source({"CHECKOUT_DIR": tmp})
                self.assertIsNone(text)
                self.assertIn("limit", why)

    def test_symlink_parent_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "link").symlink_to(root, target_is_directory=True)
            for name in ("link/a.py", "../a.py", "/tmp/a.py"):
                with self.assertRaises(OSError):
                    remote_features._checkout_file(root, name)

    def test_disabled_source_does_not_read_checkout(self):
        self.assertEqual(
            remote_features.collect_source({"CLOSED_FEATURES_SOURCE": "false"}), (None, "turned off by the workflow")
        )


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
    """read_interface cuts the evidence until the whole request as sent fits, the analysis beside it included."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name)
        _git(self.checkout, "init", "-q")
        rng = random.Random(190)
        self.code = {f"src/m{i:02}.py": f"import m{rng.randbytes(1500).hex()}\n" for i in range(20)}
        _commit(self.checkout, {"package.json": "{}", **self.code})
        self.component = rng.randbytes(20_000).hex()  # an analysis that takes room the evidence alone had
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        self.analysis = Path(elsewhere.name) / "analysis.json"
        self.analysis.write_text("{}")

    def interface(self, limit: int) -> tuple[mock.Mock, dict]:
        """The request read_interface sends under a compressed limit of `limit`, and its evidence."""
        answer = json.dumps({"extractor": EXTRACTOR, "sha": "S"}).encode()
        with (
            mock.patch.object(
                remote_features, "read_analysis", return_value=(_analysis([_component(self.component)]), {})
            ),
            mock.patch.object(remote_features, "MAX_COMPRESSED_BYTES", limit),
            mock.patch.object(remote_features.dependency_evidence, "MAX_COMPRESSED_BYTES", limit),
            mock.patch.object(remote_features, "_send", return_value=answer) as send,
            mock.patch("builtins.print"),
        ):
            side = remote_features.Side("base", "S", self.analysis, "", {})
            checkout = lambda _sha: contextlib.nullcontext(self.checkout)  # noqa: E731
            remote_features.read_interface(side, "https://service", {"REPOSITORY": "o/r"}, checkout, ["v1"], dict)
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
        with self.assertRaises(remote_features.TooLarge):
            self.interface(1_000)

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


class _InterfaceStepCase(unittest.TestCase):
    """interface_step against one local service for the whole test, so the runs of a test share its URL as reruns
    do, and the interface store as fetch-interface.sh lays it out in STORED_DIR."""

    def setUp(self):
        self.respond = _interface_answer
        self.service = _Server(lambda path, body: self.respond(path, body))
        self.addCleanup(self.service.close)

    def run_step(self, respond=_interface_answer, **change) -> tuple[list, list[str], dict]:
        """One run of the step answered by `respond`: what it sent, what it printed and its step outputs."""
        self.respond = respond
        self.service.requests.clear()
        env = {**self.env, "CLOSED_FUNCTIONS_URL": self.service.url + "/", **change}
        output = Path(env["GITHUB_OUTPUT"])
        output.write_text("")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(remote_features.interface_step(env), 0)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return list(self.service.requests), [str(call.args[0]) for call in printed.call_args_list], outputs

    def staged(self, role: str) -> Path:
        return Path(self.env["STAGE_DIR"]) / f"interface-{role}"

    def carry(self, outputs: dict) -> None:
        """What the store steps upload and fetch-interface.sh downloads for the next run: each side staged under
        the name its output gives, as the final or the partial one."""
        for role in ("base", "head"):
            if name := outputs.get(f"{role}_store"):
                kept = Path(self.env["STORED_DIR"]) / role / ("partial" if name.endswith("-partial") else "final")
                shutil.rmtree(kept, ignore_errors=True)
                shutil.copytree(self.staged(role), kept)

    def fetch(self, stored: dict, **change) -> subprocess.CompletedProcess:
        """fetch-interface.sh against a store holding `stored`, artifact name to the directory uploaded under
        it, as the store steps upload a side's stage."""
        archives, artifacts = {}, []
        for number, (name, directory) in enumerate(stored.items(), start=1):
            archive = self.root / f"{number}.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                for path in directory.iterdir():
                    bundle.write(path, path.name)
            archives[str(number)] = str(archive)
            run = {"id": number, "repository_id": 1, "head_repository_id": 1}
            artifact = {"id": number, "name": name, "expired": False, "workflow_run": run}
            artifacts.append({**artifact, "created_at": "2026-12-01T00:00:00Z", "expires_at": "2026-12-30T00:00:00Z"})
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text(GH_STUB)
        (bin_dir / "gh").chmod(0o755)
        config = self.root / "gh.json"
        config.write_text(json.dumps({"artifacts": artifacts, "zips": archives, **change.pop("gh", {})}))
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CB_GH_CONFIG": str(config),
            "CB_GH_LOG": str(self.root / "gh.log"),
            "STORED_DIR": self.env["STORED_DIR"],
            "REPOSITORY": "o/r",
            "GH_HOST": "github.com",
            "RUNNER_TEMP": str(self.root),
            **change,
        }
        script = _SCRIPT.parent / "action" / "fetch-interface.sh"
        return subprocess.run([str(script)], env=env, check=True, capture_output=True, text=True)


class InterfaceSyncTests(_InterfaceStepCase):
    def setUp(self):
        super().setUp()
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
        self.name = f"codeboarding-interface-{self.sha}-tree"
        self.env = {
            "MODE": "sync",
            "REPOSITORY": "o/r",
            "CHECKOUT_DIR": str(checkout),
            "BASE_SHA": self.sha,
            "BASE_ANALYSIS_PATH": str(self.analysis / "analysis.json"),
            "BASE_STORE_NAME": self.name,
            "STAGE_DIR": str(root / "out"),
            "STORED_DIR": str(root / "stored"),
            "GITHUB_TOKEN": "ghs_can_write",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
            "RUNNER_TEMP": str(root),
            "GITHUB_OUTPUT": str(root / "github-output"),
        }
        self.root = root
        stubs = (
            ("_bearer", {"Authorization": "Bearer oidc"}),
            ("repository_tags", ["v1.0.0"]),
            ("read_analysis", parsed),
        )
        for name, value in stubs:
            patch = mock.patch.object(remote_features, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def written(self) -> bytes:
        return (self.staged("base") / "interface.json").read_bytes()

    def test_the_answer_and_the_request_sent_are_staged_for_the_store(self):
        [request], _printed, outputs = self.run_step()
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
        self.assertEqual(self.written(), _interface_answer("", request["body"])[1], "the answer byte for byte")
        self.assertEqual((self.staged("base") / "request.json.xz").read_bytes(), request["body"], "the request as sent")
        metadata = json.loads((self.staged("base") / "metadata.json").read_text())
        self.assertEqual((metadata["kind"], metadata["commit"]), ("interface", self.sha))
        key = metadata["key"]
        self.assertEqual(
            sorted(key), ["analysis", "evidence", "schema", "service", "tags"], "the inputs, not the request"
        )
        self.assertEqual((key["service"], key["tags"]), (self.service.url, ["v1.0.0"]))
        self.assertEqual(key["analysis"], hashlib.sha256((self.analysis / "analysis.json").read_bytes()).hexdigest())
        self.assertEqual(outputs, {"base_store": self.name}, "a final answer under the side's own name")
        self.assertFalse((self.analysis.parent / "interface.json").exists(), "never beside or in the analysis")

    def error_document(self) -> dict:
        """The error document staged for the analysed commit."""
        document = json.loads(self.written())
        family = ["family"] if document["error"] == "too_many_entries" else []
        self.assertEqual(list(document), ["repo", "sha", "error", *family, "detail"], "family for too_many_entries")
        self.assertEqual((document["repo"], document["sha"]), ("o/r", self.sha))
        return document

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
                _requests, printed, outputs = self.run_step(respond)
                document = self.error_document()
                self.assertEqual(document["error"], code)
                self.assertEqual(document.get("family"), "npm" if code == "too_many_entries" else None)
                self.assertEqual(document["detail"], detail)
                printed = [text for text in printed if "nterface" in text]
                self.assertEqual(len(printed), 1, printed)
                self.assertTrue(printed[0].startswith(line), printed)
                self.assertIn(f"{code}: {document['detail']}", printed[0])
                # Only the answers the same request gets again are final; the rest are asked again.
                final = code in ("too_many_entries", "over_budget")
                self.assertEqual(outputs, {"base_store": self.name if final else f"{self.name}-partial"})

    def test_a_request_that_could_not_be_built_stores_its_error_document_and_nothing_else(self):
        with mock.patch.object(remote_features.dependency_evidence, "MAX_JSON_BYTES", 10):
            requests, printed, outputs = self.run_step()
        self.assertEqual(requests, [])
        document = self.error_document()
        self.assertEqual(document["error"], "request_failed")
        self.assertIn("over the service's limit", document["detail"])
        self.assertEqual(len(printed), 1, printed)
        self.assertEqual(outputs, {}, "no request, nothing to store")

    def test_nothing_is_read_without_source_and_nothing_sent_without_an_oidc_token(self):
        requests, printed, outputs = self.run_step(CLOSED_FEATURES_SOURCE="false")
        self.assertEqual((requests, outputs, printed), ([], {}, ["Interface skipped: source is off for this workflow"]))
        self.assertFalse(self.staged("base").exists(), "delivery then commits none")
        # A job without the token got none: its error document says why, and its request is kept for a rerun.
        requests, _printed, outputs = self.run_step(ACTIONS_ID_TOKEN_REQUEST_URL="")
        self.assertEqual(requests, [])
        document = self.error_document()
        self.assertEqual(document["error"], "request_failed")
        self.assertIn("id-token: write", document["detail"])
        self.assertEqual(outputs, {"base_store": f"{self.name}-partial"})

    def test_a_rerun_with_an_equal_request_reuses_a_final_answer_without_asking(self):
        too_many = (422, {"error": "too_many_entries", "family": "npm"})
        for respond in (_interface_answer, lambda p, b: too_many):
            with self.subTest(respond=respond):
                shutil.rmtree(self.env["STORED_DIR"], ignore_errors=True)
                _requests, _printed, outputs = self.run_step(respond)
                first = self.written()
                self.carry(outputs)
                # A checkout that is gone: nothing is collected before the reuse is decided.
                requests, printed, outputs = self.run_step(lambda p, b: (500, {}), CHECKOUT_DIR=str(self.root / "gone"))
                self.assertEqual(requests, [], "the service is not asked")
                self.assertEqual(self.written(), first)
                self.assertEqual(outputs, {}, "nothing new to store")
                reused = f"Interface: reused the stored interface of {self.sha[:7]}: its inputs are unchanged."
                self.assertIn(reused, printed)
                self.assertFalse((self.staged("base") / "request.json.xz").exists())

    def test_a_rerun_after_a_transient_failure_sends_the_stored_request_again(self):
        _requests, _printed, outputs = self.run_step(lambda p, b: (503, {}))
        self.assertEqual(outputs, {"base_store": f"{self.name}-partial"})
        stored = (self.staged("base") / "request.json.xz").read_bytes()
        self.carry(outputs)
        # A checkout that is gone: the stored request is sent without collecting anything again.
        [request], printed, outputs = self.run_step(CHECKOUT_DIR=str(self.root / "gone"))
        self.assertEqual(request["body"], stored, "the stored request, byte for byte")
        self.assertIn(f"Interface: sending the stored request of {self.sha[:7]} again.", printed)
        self.assertEqual(self.written(), _interface_answer("", stored)[1])
        self.assertEqual(outputs, {"base_store": self.name}, "now final, under the side's own name")

    def test_a_failure_never_replaces_a_stored_final_answer(self):
        _requests, _printed, outputs = self.run_step()
        final = self.written()
        self.carry(outputs)
        # A new tag changes the request, so the service is asked, and it is down.
        for respond in (lambda p, b: (500, {}), lambda p, b: (200, b"<html>")):
            with (
                self.subTest(respond=respond),
                mock.patch.object(remote_features, "repository_tags", return_value=["v2"]),
            ):
                [request], printed, outputs = self.run_step(respond)
                self.assertEqual(_sent(request)["tags"], ["v2"])
                self.assertIn(
                    f"Interface: the stored interface of {self.sha[:7]} was for other inputs (tags).", printed
                )
                self.assertEqual(self.written(), final, "the stored final answer is handed on")
                self.assertEqual(outputs, {}, "and nothing is stored over it")
                kept = f"::notice::Interface of {self.sha[:7]}: kept the stored one, this run's answer is not final."
                self.assertIn(kept, printed)

    def test_the_step_bounds_evidence_collection_and_the_service_call_together(self):
        def slow(path, body):
            time.sleep(3)
            return _interface_answer(path, body)

        with mock.patch.object(remote_features, "INTERFACE_STEP_SECONDS", 1):
            started = time.monotonic()
            _requests, _printed, outputs = self.run_step(slow)
            self.assertLess(time.monotonic() - started, 2.5, "the service call is cut")
            document = self.error_document()
            self.assertEqual(document["error"], "request_failed", "a timeout is never final")
            self.assertEqual(document["detail"], "OutOfTime: no interface within the step's 1 seconds")
            self.assertEqual(outputs, {"base_store": f"{self.name}-partial"}, "the request it built is kept")
            started = time.monotonic()
            with mock.patch.object(
                remote_features.dependency_evidence, "collect", side_effect=lambda *a: time.sleep(3)
            ):
                requests, _printed, outputs = self.run_step()
            self.assertLess(time.monotonic() - started, 2.5, "evidence collection is cut")
            self.assertEqual((requests, outputs), ([], {}))
            self.assertIn("OutOfTime", self.error_document()["detail"])

    def test_the_store_is_read_as_fetch_interface_sh_downloads_it(self):
        # The final answer under the side's name, and the newest other one under <name>-partial.
        _requests, _printed, outputs = self.run_step()
        final = self.written()
        staged = self.staged("base")
        fetched = self.fetch({self.name: staged, f"{self.name}-partial": staged}, BASE_NAME=self.name, HEAD_NAME="")
        self.assertEqual(fetched.stdout, "", "an optional fetch says nothing about what it found")
        stored = Path(self.env["STORED_DIR"])
        self.assertEqual(sorted(path.name for path in stored.iterdir()), ["base"])
        for kind in ("final", "partial"):
            self.assertEqual((stored / "base" / kind / "interface.json").read_bytes(), final, kind)
        requests, _printed, outputs = self.run_step()
        self.assertEqual((requests, outputs, self.written()), ([], {}, final))

    def test_a_store_that_cannot_be_listed_is_read_without(self):
        _requests, _printed, outputs = self.run_step()
        fetched = self.fetch(
            {self.name: self.staged("base")}, BASE_NAME=self.name, HEAD_NAME="", gh={"fail": ["/actions/artifacts?"]}
        )
        missing = "Could not list the stored analyses in o/r."
        self.assertEqual(
            fetched.stdout.splitlines(),
            [f"Going on without {self.name}: {missing}", f"Going on without {self.name}-partial: {missing}"],
        )
        self.assertNotIn("::error", fetched.stdout + fetched.stderr)
        self.assertFalse(Path(self.env["STORED_DIR"]).exists())
        [request], _printed, outputs = self.run_step()
        self.assertEqual(outputs, {"base_store": self.name}, "asked again, as with nothing stored")


class InterfaceReviewTests(_InterfaceStepCase):
    """interface_step in a review, against a shallow checkout of the head whose merge base it fetches."""

    def setUp(self):
        super().setUp()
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
        self.artifact, head, self.base_dir = root / "artifact", root / "head", root / "base"
        for directory in (self.artifact, head, self.base_dir):
            directory.mkdir()
            (directory / "analysis.json").write_text('{"components": []}')
        self.root = root
        self.env = {
            "MODE": "review",
            "REPOSITORY": "o/r",
            "ARTIFACT_DIR": str(self.artifact),
            "CHECKOUT_DIR": str(self.checkout),
            "HEAD_SHA": self.head,
            "HEAD_ANALYSIS_PATH": str(head / "analysis.json"),
            "HEAD_STORE_NAME": f"codeboarding-interface-{self.head}-headtree",
            "BASE_SHA": self.base,
            "BASE_ANALYSIS_PATH": str(self.base_dir / "analysis.json"),
            "BASE_STORE_NAME": f"codeboarding-interface-{self.base}-basetree",
            "STAGE_DIR": str(root / "out"),
            "STORED_DIR": str(root / "stored"),
            "GITHUB_TOKEN": "ghs_run",
            "GITHUB_SERVER_URL": str(root),
            "RUNNER_TEMP": str(root),
            "GITHUB_OUTPUT": str(root / "github-output"),
        }
        self.names = {"head_store": self.env["HEAD_STORE_NAME"], "base_store": self.env["BASE_STORE_NAME"]}
        for name, value in (("repository_tags", []), ("read_analysis", (_analysis([]), {}))):
            patch = mock.patch.object(remote_features, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def closed(self) -> list[str]:
        closed = self.artifact / "closed"
        return sorted(path.name for path in closed.iterdir()) if closed.exists() else []

    def stored(self, name: str) -> dict:
        return json.loads((self.artifact / "closed" / name).read_text())

    def test_both_sides_go_in_the_artifact_and_the_store_with_the_base_read_at_the_merge_base(self):
        requests, printed, outputs = self.run_step()
        evidence = {_sent(r)["sha"]: _evidence(r) for r in requests}
        self.assertEqual(list(evidence), [self.head, self.base], "the head first")
        self.assertEqual(evidence[self.base]["manifests"], {"package.json": '{"version": "1"}'}, "at the merge base")
        self.assertEqual(evidence[self.base]["paths"], ["package.json"])
        self.assertEqual(evidence[self.head]["manifests"], {"package.json": '{"version": "2"}'})
        self.assertEqual(evidence[self.head]["statements"], {"a.py": [[1, "import os"]]})
        self.assertEqual(self.closed(), ["interface.base.json", "interface.json"])
        for name, request in zip(("interface.json", "interface.base.json"), requests):
            self.assertEqual((self.artifact / "closed" / name).read_bytes(), _interface_answer("", request["body"])[1])
        for role, request in zip(("head", "base"), requests):
            self.assertEqual((self.staged(role) / "request.json.xz").read_bytes(), request["body"])
        self.assertEqual(outputs, self.names)
        self.assertEqual(
            printed,
            [
                f"Interface: read the interface of {self.head[:7]}.",
                f"Interface: read the interface of {self.base[:7]}.",
            ],
        )
        self.assertEqual(len(_git(self.checkout, "worktree", "list").splitlines()), 1, "the base worktree is removed")

    def test_the_review_sends_the_runs_token_and_no_model_key(self):
        requests, _printed, _outputs = self.run_step(LLM="openai", OPENAI_API_KEY="sk-secret")
        for request in requests:
            headers = {name.lower(): value for name, value in request["headers"].items()}
            self.assertEqual(headers["authorization"], "Bearer ghs_run")
            self.assertFalse([name for name in headers if name.startswith("x-llm")])

    def test_the_merge_base_checkout_the_review_left_is_read_without_fetching(self):
        left = Path(self.env["RUNNER_TEMP"]) / "codeboarding-review" / "base"
        _git(left.parent.parent, "clone", "-q", str(self.remote), str(left))
        _git(left, "checkout", "-q", "--detach", self.base)
        requests, printed, _outputs = self.run_step(GITHUB_SERVER_URL=str(left.parent / "nowhere"))
        evidence = {_sent(r)["sha"]: _evidence(r) for r in requests}
        self.assertEqual(evidence[self.base]["manifests"], {"package.json": '{"version": "1"}'}, printed)
        self.assertTrue(left.is_dir(), "not ours to remove")

    def test_the_base_sync_stored_is_reused_and_only_the_head_is_asked(self):
        # The sync of the merge base stored it under the name this review looks it up by.
        synced = self.root / "synced"
        _git(self.root, "clone", "-q", str(self.remote), str(synced))
        _git(synced, "checkout", "-q", "--detach", self.base)
        sync = {"MODE": "sync", "CHECKOUT_DIR": str(synced), "ACTIONS_ID_TOKEN_REQUEST_URL": "https://t"}
        with mock.patch.object(remote_features, "_bearer", return_value={"Authorization": "Bearer oidc"}):
            [synced_request], _printed, outputs = self.run_step(**sync, ACTIONS_ID_TOKEN_REQUEST_TOKEN="t")
        self.assertEqual(outputs, {"base_store": self.env["BASE_STORE_NAME"]})
        base = (self.staged("base") / "interface.json").read_bytes()
        self.carry(outputs)
        requests, printed, outputs = self.run_step()
        self.assertEqual([_sent(r)["sha"] for r in requests], [self.head], "the base is not asked for again")
        self.assertEqual((self.artifact / "closed" / "interface.base.json").read_bytes(), base)
        self.assertEqual(outputs, {"head_store": self.env["HEAD_STORE_NAME"]}, "the base is stored once")
        self.assertIn(f"Interface: reused the stored interface of {self.base[:7]}: its inputs are unchanged.", printed)

    def test_a_rerun_reuses_both_sides(self):
        _requests, _printed, outputs = self.run_step()
        first = {name: self.stored(name) for name in self.closed()}
        self.carry(outputs)
        requests, _printed, outputs = self.run_step(lambda p, b: (500, {}))
        self.assertEqual((requests, outputs), ([], {}))
        self.assertEqual({name: self.stored(name) for name in self.closed()}, first)

    def test_a_stored_base_from_another_extractor_is_asked_again_with_its_request(self):
        # The two sides are compared, so they must come from one extractor.
        _requests, _printed, outputs = self.run_step()
        self.carry(outputs)
        kept = Path(self.env["STORED_DIR"]) / "base" / "final"
        (kept / "interface.json").write_text(json.dumps({"sha": self.base, "extractor": "2025.1.1"}))
        [request], _printed, outputs = self.run_step()
        self.assertEqual(request["body"], (kept / "request.json.xz").read_bytes(), "only the base, its stored request")
        self.assertEqual(self.stored("interface.base.json")["extractor"], EXTRACTOR)
        self.assertEqual(outputs, {"base_store": self.env["BASE_STORE_NAME"]})

    def test_a_head_and_base_from_two_extractors_are_never_handed_on_together(self):
        _requests, _printed, outputs = self.run_step()
        self.carry(outputs)
        old = json.dumps({"sha": self.base, "extractor": "2025.1.1"})
        (Path(self.env["STORED_DIR"]) / "base" / "final" / "interface.json").write_text(old)

        def base_fails(path, body):
            return (500, {}) if _sent({"body": body})["sha"] == self.base else _interface_answer(path, body)

        # This run gets no final base and the stored one is from another extractor than the head's: the
        # base handed on is this run's error document, never the stored one.
        [request], printed, outputs = self.run_step(base_fails)
        self.assertEqual(_sent(request)["sha"], self.base)
        self.assertEqual(self.stored("interface.base.json")["error"], "request_failed")
        self.assertEqual(json.loads((self.staged("base") / "interface.json").read_bytes())["error"], "request_failed")
        self.assertFalse([line for line in printed if "kept the stored one" in line], printed)
        self.assertEqual(outputs, {"base_store": f"{self.env['BASE_STORE_NAME']}-partial"})

    def test_a_head_stored_from_an_older_extractor_is_asked_again_beside_a_new_base(self):
        _requests, _printed, outputs = self.run_step()
        self.carry(outputs)
        stored = Path(self.env["STORED_DIR"])
        old = json.dumps({"sha": self.head, "extractor": "2025.1.1"})
        (stored / "head" / "final" / "interface.json").write_text(old)
        shutil.rmtree(stored / "base")
        # The base is asked for, the service now answers from another extractor, so the head is asked again
        # with its stored request.
        requests, _printed, outputs = self.run_step()
        self.assertEqual([_sent(r)["sha"] for r in requests], [self.base, self.head])
        self.assertEqual(requests[1]["body"], (stored / "head" / "final" / "request.json.xz").read_bytes())
        for name in ("interface.json", "interface.base.json"):
            self.assertEqual(self.stored(name)["extractor"], EXTRACTOR, name)
        self.assertEqual(outputs, self.names)
        # When the head cannot be asked again, the stored head is handed on and the base is left out.

        def head_fails(path, body):
            return (500, {}) if _sent({"body": body})["sha"] == self.head else _interface_answer(path, body)

        shutil.rmtree(self.artifact / "closed")  # each run builds its artifact anew
        _requests, printed, outputs = self.run_step(head_fails)
        self.assertEqual(self.closed(), ["interface.json"])
        self.assertEqual(self.stored("interface.json")["extractor"], "2025.1.1")
        left_out = "Base interface left out: the head's interface is from another extractor, or failed"
        self.assertIn(left_out, printed)
        self.assertEqual(outputs, {"base_store": self.env["BASE_STORE_NAME"]}, "the base is still kept")

    def test_a_final_base_error_is_reused_beside_the_head(self):
        too_many = (422, {"error": "over_budget"})

        def base_over_budget(path, body):
            return too_many if _sent({"body": body})["sha"] == self.base else _interface_answer(path, body)

        _requests, _printed, outputs = self.run_step(base_over_budget)
        self.assertEqual(outputs, self.names, "a final error, under the base's own name")
        first = self.stored("interface.base.json")
        self.assertEqual(first["error"], "over_budget")
        self.carry(outputs)
        requests, _printed, outputs = self.run_step(lambda p, b: (500, {}))
        self.assertEqual((requests, outputs), ([], {}), "neither side is asked again")
        self.assertEqual(self.stored("interface.base.json"), first)

    def test_fetch_interface_sh_fetches_both_sides_by_name(self):
        _requests, _printed, outputs = self.run_step()
        first = {name: self.stored(name) for name in self.closed()}
        fetched = self.fetch(
            {outputs["head_store"]: self.staged("head"), outputs["base_store"]: self.staged("base")},
            BASE_NAME=self.env["BASE_STORE_NAME"],
            HEAD_NAME=self.env["HEAD_STORE_NAME"],
        )
        self.assertEqual(fetched.stdout, "")
        stored = Path(self.env["STORED_DIR"])
        self.assertEqual(
            sorted(p.relative_to(stored).as_posix() for p in stored.glob("*/*")), ["base/final", "head/final"]
        )
        requests, _printed, outputs = self.run_step(lambda p, b: (500, {}))
        self.assertEqual((requests, outputs), ([], {}))
        self.assertEqual({name: self.stored(name) for name in self.closed()}, first)

    def test_a_failed_head_is_stored_as_its_error_document_and_leaves_the_base_unasked(self):
        # With no head there is no extractor to match and nothing to compare with, so the base is not read.
        too_many = (422, {"error": "too_many_entries", "family": "maven"})
        with mock.patch.object(remote_features, "_worktree") as worktree:
            requests, printed, outputs = self.run_step(lambda p, b: too_many)
        worktree.assert_not_called()
        self.assertEqual([_sent(r)["sha"] for r in requests], [self.head])
        self.assertEqual(self.closed(), ["interface.json"])
        detail = "too many maven entries to read (the service answered 422)"
        stored = self.stored("interface.json")
        self.assertEqual(
            stored, {"repo": "o/r", "sha": self.head, "error": "too_many_entries", "family": "maven", "detail": detail}
        )
        self.assertEqual(list(stored), ["repo", "sha", "error", "family", "detail"], "family after error")
        self.assertEqual(
            printed,
            [
                f"::notice::Interface of {self.head[:7]} failed, storing its error document: too_many_entries: {detail}",
                "Base interface skipped: the head's interface failed",
            ],
        )
        self.assertEqual(outputs, {"head_store": self.env["HEAD_STORE_NAME"]}, "a final error")

    def test_a_failed_base_is_stored_as_its_error_document(self):
        def base_fails(path, body):
            return (500, {}) if _sent({"body": body})["sha"] == self.base else _interface_answer(path, body)

        _requests, printed, outputs = self.run_step(base_fails)
        self.assertEqual(self.stored("interface.json")["sha"], self.head)
        self.assertIn("extractor", self.stored("interface.json"))
        self.assertEqual(self.stored("interface.base.json")["error"], "request_failed")
        self.assertEqual(
            self.stored("interface.base.json")["detail"], "the service answered 500: Internal Server Error"
        )
        failed = [line for line in printed if line.startswith(f"::notice::Interface of {self.base[:7]} failed")]
        self.assertEqual(len(failed), 1, printed)
        self.assertEqual(outputs, {**self.names, "base_store": f"{self.env['BASE_STORE_NAME']}-partial"})

    def test_no_credentials_store_the_heads_error_document_and_send_nothing(self):
        failure = RuntimeError("no token")
        with (
            mock.patch.object(remote_features, "_bearer", side_effect=failure),
            mock.patch.object(remote_features, "_worktree") as worktree,
        ):
            requests, _printed, outputs = self.run_step()
        worktree.assert_not_called()
        self.assertEqual(requests, [])
        self.assertEqual(self.closed(), ["interface.json"])
        self.assertEqual(
            self.stored("interface.json"),
            {"repo": "o/r", "sha": self.head, "error": "request_failed", "detail": "RuntimeError: no token"},
        )
        self.assertEqual(outputs, {"head_store": f"{self.env['HEAD_STORE_NAME']}-partial"})

    def test_a_base_that_cannot_be_checked_out_is_stored_as_its_error_document(self):
        with mock.patch.object(remote_features, "_worktree", side_effect=RuntimeError("could not fetch it")):
            _requests, _printed, outputs = self.run_step()
        self.assertEqual(
            self.stored("interface.base.json"),
            {"repo": "o/r", "sha": self.base, "error": "request_failed", "detail": "RuntimeError: could not fetch it"},
        )
        self.assertEqual(outputs, {"head_store": self.env["HEAD_STORE_NAME"]}, "no request, nothing to store")

    def test_a_forks_head_has_no_name_and_is_not_stored(self):
        _requests, _printed, outputs = self.run_step(HEAD_STORE_NAME="")
        self.assertEqual(outputs, {"base_store": self.env["BASE_STORE_NAME"]})
        self.assertEqual(self.closed(), ["interface.base.json", "interface.json"])

    def test_source_off_sends_nothing(self):
        requests, printed, outputs = self.run_step(CLOSED_FEATURES_SOURCE="false")
        self.assertEqual((requests, self.closed(), outputs), ([], [], {}))
        self.assertEqual(printed, ["Interface skipped: source is off for this workflow"])


class StartInterfaceTests(_ServiceCase):
    """The review's interface is read in a process main starts before the review service's requests and waits
    for after them."""

    def test_main_starts_the_interface_first_and_waits_for_it_on_every_path(self):
        events = []

        class Process:
            def wait(self):
                events.append("waited")

        def start(env):
            events.append("started")
            return Process()

        def respond(path, body):
            events.append(path)
            return 200, {"guide": GUIDE, "usage": {}, "timingsMs": {}, "envelope": ENVELOPE}

        with mock.patch.object(remote_features, "start_interface", side_effect=start):
            self.run_service(respond)
            self.assertEqual((events[0], events[-1]), ("started", "waited"))
            self.assertEqual(len(events), 4, events)
            events.clear()
            with mock.patch.object(remote_features, "_bearer", side_effect=RuntimeError("no token")):
                self.run_service(respond)
            self.assertEqual(events, ["started", "waited"], "no requests, still waited for")

    def test_the_interface_runs_beside_the_requests_in_the_review_service_step(self):
        stage, stored = Path(self.env["RUNNER_TEMP"]) / "out", Path(self.env["RUNNER_TEMP"]) / "stored"
        head, base = Path(self.env["HEAD_ANALYSIS_PATH"]), Path(self.env["BASE_ANALYSIS_PATH"])

        def respond(path, body):
            time.sleep(1)
            if path == "/graphql":
                return 200, {"data": {"repository": {"refs": {"nodes": [{"name": "v1"}]}}}}
            return 200, {"guide": GUIDE, "usage": {}, "timingsMs": {}, "envelope": ENVELOPE}

        service = _Server(respond)
        self.addCleanup(service.close)
        # Both sides stored for these inputs, so the process reads only the tags: no engine, no service call.
        for role, sha, analysis in (("head", "H", head), ("base", "B", base)):
            kept = stored / role / "final"
            kept.mkdir(parents=True)
            key = remote_features.interface_key(service.url, ["v1"], analysis)
            (kept / "metadata.json").write_text(json.dumps({"kind": "interface", "commit": sha, "key": key}))
            (kept / "request.json.xz").write_bytes(b"request")
            (kept / "interface.json").write_text(json.dumps({"sha": sha, "extractor": EXTRACTOR}))
        self.env.update(
            MODE="review",
            HEAD_SHA="H",
            BASE_SHA="B",
            HEAD_STORE_NAME="codeboarding-interface-H-t",
            BASE_STORE_NAME="codeboarding-interface-B-t",
            STAGE_DIR=str(stage),
            STORED_DIR=str(stored),
            GITHUB_GRAPHQL_URL=f"{service.url}/graphql",
        )
        self.env["CLOSED_FUNCTIONS_URL"] = service.url + "/"
        with mock.patch.object(remote_features, "start_interface", START_INTERFACE), mock.patch("builtins.print"):
            started = time.monotonic()
            self.assertEqual(remote_features.main(self.env), 0)
            elapsed = time.monotonic() - started
        closed = Path(self.env["ARTIFACT_DIR"]) / "closed"
        self.assertEqual(json.loads((closed / "interface.json").read_text())["sha"], "H", "done when main returns")
        self.assertEqual(json.loads((closed / "interface.base.json").read_text())["sha"], "B")
        self.assertEqual(_read(self.env, "review_guide.json"), GUIDE)
        self.assertEqual(
            sorted(r["path"] for r in service.requests), ["/graphql", "/v1/architecture", "/v1/review-guide"]
        )
        self.assertLess(elapsed, 1.9, "the interface waits beside the requests, not after them")


if __name__ == "__main__":
    unittest.main()
