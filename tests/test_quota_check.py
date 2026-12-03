"""The quota check stops a run whose LLM cannot be called, and nothing else."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "action" / "quota_check.py"


class _Upstream:
    """Answers every request with one status and body, and records what was asked."""

    def __init__(self, status: int, body: bytes) -> None:
        requests: list[dict[str, str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "content_length": self.headers.get("Content-Length"),
                    }
                )
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                return

        self.requests = requests
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class QuotaCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.auth = self.root / "codeboarding-auth"
        (self.auth / "env").mkdir(parents=True)

    def _plan(self, tier: str, provider: str, **env: str) -> None:
        (self.auth / "tier").write_text(tier)
        (self.auth / "provider-name").write_text(provider)
        for name, value in env.items():
            (self.auth / "env" / name).write_text(value)

    def _upstream(self, status: int, body: object = b"") -> _Upstream:
        upstream = _Upstream(status, body if isinstance(body, bytes) else json.dumps(body).encode())
        self.addCleanup(upstream.close)
        return upstream

    def _check(self) -> tuple[subprocess.CompletedProcess, str]:
        output = self.root / "github-output"
        output.write_text("")
        result = subprocess.run(
            ["python3", str(SCRIPT)],
            env={"PATH": os.environ["PATH"], "RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output)},
            capture_output=True,
            text=True,
            check=False,
        )
        return result, output.read_text()

    def test_a_spent_hosted_quota_stops_the_run_with_the_reason(self) -> None:
        proxy = self._upstream(402, {"error": {"message": "Resource exhausted: token limit reached"}})
        self._plan("hosted", "openrouter", OPENROUTER_BASE_URL=proxy.url)

        result, output = self._check()

        self.assertEqual(result.returncode, 1)
        self.assertIn("failure_reason=Your CodeBoarding quota is used up", output)
        self.assertIn("https://codeboarding.org/pricing", output)
        self.assertIn("::error title=CodeBoarding LLM quota::", result.stdout)
        # No body, so the proxy runs no model.
        self.assertEqual([request["path"] for request in proxy.requests], ["/models"])
        self.assertIn(proxy.requests[0]["content_length"], (None, "0"))

    def test_a_hosted_quota_with_room_lets_the_run_go_on(self) -> None:
        proxy = self._upstream(200, {"data": []})
        self._plan("license", "openrouter", OPENROUTER_BASE_URL=proxy.url)

        result, output = self._check()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(output, "")

    def test_any_other_answer_is_no_reason_to_stop(self) -> None:
        for status in (401, 500, 502):
            with self.subTest(status=status):
                proxy = self._upstream(status, {"error": {"message": "no"}})
                self._plan("hosted", "openrouter", OPENROUTER_BASE_URL=proxy.url)

                result, output = self._check()

                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(output, "")
                self.assertIn("::notice::", result.stdout)

    def test_an_unreachable_proxy_is_no_reason_to_stop(self) -> None:
        proxy = self._upstream(200)
        url = proxy.url
        proxy.close()
        self._plan("hosted", "openrouter", OPENROUTER_BASE_URL=url)

        result, output = self._check()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(output, "")
        self.assertIn("::notice::", result.stdout)

    def test_a_direct_provider_other_than_openrouter_is_not_asked(self) -> None:
        self._plan("byok", "anthropic", ANTHROPIC_API_KEY="sk-ant")

        result, output = self._check()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(output, "")


class OpenRouterKeyTests(unittest.TestCase):
    """The key's own limit, read in-process so the URL can point at a local server."""

    def setUp(self) -> None:
        module_spec = importlib.util.spec_from_file_location("quota_check", SCRIPT)
        assert module_spec and module_spec.loader
        self.module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(self.module)
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.auth = Path(temp_dir.name)
        (self.auth / "env").mkdir()
        (self.auth / "tier").write_text("byok")
        (self.auth / "provider-name").write_text("openrouter")
        (self.auth / "env" / "OPENROUTER_API_KEY").write_text("sk-or-user")

    def _verdict(self, key_data: dict) -> tuple[str | None, list[dict[str, str | None]]]:
        upstream = _Upstream(200, json.dumps({"data": key_data}).encode())
        self.addCleanup(upstream.close)
        self.module.OPENROUTER_KEY_URL = f"{upstream.url}/api/v1/key"
        return self.module.verdict(self.auth), upstream.requests

    def test_a_key_at_its_limit_stops_the_run(self) -> None:
        reason, requests = self._verdict({"limit": 5, "limit_remaining": 0})

        self.assertEqual(reason, self.module.KEY_SPENT)
        self.assertEqual(requests[0]["path"], "/api/v1/key")
        self.assertEqual(requests[0]["authorization"], "Bearer sk-or-user")

    def test_a_key_with_room_or_no_limit_lets_the_run_go_on(self) -> None:
        for remaining in (3.5, None):
            with self.subTest(limit_remaining=remaining):
                reason, _requests = self._verdict({"limit_remaining": remaining})
                self.assertIsNone(reason)


if __name__ == "__main__":
    unittest.main()
