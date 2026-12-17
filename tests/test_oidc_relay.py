"""Tests for the stdlib loopback relay used by the hosted OIDC tier."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection, parse_headers
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen


_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "oidc_relay.py"
_SPEC = importlib.util.spec_from_file_location("oidc_relay", _SCRIPT)
assert _SPEC and _SPEC.loader
oidc_relay = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = oidc_relay
_SPEC.loader.exec_module(oidc_relay)


class _Server:
    def __init__(self, handler):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}"

    def start(self):
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class TestOidcRelay(unittest.TestCase):
    def test_each_forwarded_request_mints_a_fresh_token(self):
        issued_tokens = []
        received = []

        class OidcIssuer(BaseHTTPRequestHandler):
            def do_GET(self):
                issued_tokens.append(self.path)
                payload = json.dumps({"value": f"jwt-{len(issued_tokens)}"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(
                    (self.path, self.headers.get("Authorization"), self.rfile.read(int(self.headers["Content-Length"])))
                )
                payload = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        issuer = _Server(OidcIssuer)
        upstream = _Server(Upstream)
        issuer.start()
        upstream.start()
        relay = oidc_relay.RelayServer(
            oidc_relay.RelayConfig(
                upstream_base_url=f"{upstream.url}/api/v1",
                id_token_request_url=f"{issuer.url}/token?existing=value",
                id_token_request_token="request-token",
            )
        )
        relay_thread = threading.Thread(target=relay.serve_forever, daemon=True)
        relay_thread.start()
        try:
            relay_url = f"http://127.0.0.1:{relay.server_port}/chat/completions?model=test"
            for _ in range(2):
                with urlopen(Request(relay_url, data=b'{"prompt":"hello"}', method="POST")) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b'{"ok":true}')
        finally:
            relay.shutdown()
            relay.server_close()
            relay_thread.join(timeout=2)
            issuer.close()
            upstream.close()

        self.assertEqual(issued_tokens, ["/token?existing=value&audience=codeboarding-proxy"] * 2)
        self.assertEqual([auth for _, auth, _ in received], ["Bearer jwt-1", "Bearer jwt-2"])
        self.assertEqual([path for path, _, _ in received], ["/api/v1/chat/completions?model=test"] * 2)

    def test_audience_replaces_an_existing_value(self):
        self.assertEqual(
            oidc_relay._with_audience("https://issuer.example/token?audience=old&x=1"),
            "https://issuer.example/token?x=1&audience=codeboarding-proxy",
        )


def _answer(handler, status: int, body: bytes) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class _Issuer(BaseHTTPRequestHandler):
    def do_GET(self):
        _answer(self, 200, b'{"value": "jwt-secret"}')

    def log_message(self, *_args):
        pass


class _RawUpstream:
    """A socket that reads a request, then answers with `reply` and closes (or, given None, says nothing)."""

    def __init__(self, reply: bytes | None):
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.reply = reply
        self.done = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.socket.getsockname()[1]}"

    def _serve(self):
        connection, _ = self.socket.accept()
        # The whole request first: closing on unread bytes resets the connection instead.
        with connection, connection.makefile("rb") as request:
            request.readline()
            request.read(int(parse_headers(request).get("Content-Length", 0)))
            if self.reply is None:
                self.done.wait(5)
            else:
                connection.sendall(self.reply)

    def close(self):
        self.done.set()
        self.socket.close()


class RelayFailureTests(unittest.TestCase):
    """When the relay answers itself, its 502 says why with a fixed code and message."""

    def setUp(self):
        self.issuer = _Server(_Issuer)
        self.issuer.start()
        self.addCleanup(self.issuer.close)
        self.license = Path(tempfile.mkdtemp()) / "license"
        self.license.write_text("license-secret", encoding="utf-8")
        self.addCleanup(shutil.rmtree, self.license.parent)

    def _relay(self, upstream_url: str, requests: int = 1, **config) -> list[tuple[int, bytes]]:
        relay = oidc_relay.RelayServer(
            oidc_relay.RelayConfig(
                **{
                    "upstream_base_url": upstream_url,
                    "id_token_request_url": f"{self.issuer.url}/token",
                    "id_token_request_token": "request-secret",
                    "license_file": self.license,
                    **config,
                }
            )
        )
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        answers = []
        self.stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(self.stderr):
                connection = HTTPConnection("127.0.0.1", relay.server_port, timeout=10)
                for _ in range(requests):  # on one kept-alive connection
                    connection.request("POST", "/chat/completions", body=b'{"prompt":"hello"}')
                    response = connection.getresponse()
                    answers.append((response.status, response.read()))
                connection.close()
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join(timeout=2)
        return answers

    def _assert_failure(self, answer: tuple[int, bytes], code: str) -> None:
        status, body = answer
        self.assertEqual(status, 502)
        error = json.loads(body)["error"]
        self.assertEqual((error["type"], error["code"]), ("oidc_relay", code))
        self.assertEqual(error["message"], f"CodeBoarding OIDC relay request failed: {oidc_relay._REASONS[code]}")
        # Never a credential, and never the exception's own text, which can hold either.
        for leak in (b"secret", b"127.0.0.1", b"Errno", b"Error", b"Incomplete", b"timed out", b"refused"):
            self.assertNotIn(leak, body)
        self.assertIn("OIDC relay request failed: ", self.stderr.getvalue())

    def test_a_failed_mint(self):
        answers = self._relay(_closed_port_url(), requests=2, id_token_request_url=f"{_closed_port_url()}/token")
        # Both answered: the first request's body was read, not taken for the second request.
        for answer in answers:
            self._assert_failure(answer, "oidc_mint_failed")

    def test_a_missing_or_empty_license(self):
        self._assert_failure(
            self._relay(self.issuer.url, license_file=self.license.parent / "missing")[0], "license_unreadable"
        )
        self.license.write_text("\n", encoding="utf-8")
        self._assert_failure(self._relay(self.issuer.url)[0], "license_unreadable")

    def test_an_unreachable_proxy(self):
        self._assert_failure(self._relay(_closed_port_url())[0], "upstream_unreachable")

    def test_a_proxy_that_does_not_answer_in_time(self):
        silent = _RawUpstream(None)
        self.addCleanup(silent.close)
        self._assert_failure(self._relay(silent.url, upstream_timeout=0.3)[0], "upstream_timeout")

    def test_an_answer_cut_short(self):
        short = _RawUpstream(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{"choi')
        self.addCleanup(short.close)
        self._assert_failure(self._relay(short.url)[0], "upstream_incomplete")

    def test_a_proxy_refusal_passes_through_unchanged(self):
        refusal = b'{"error": {"message": "quota exhausted", "code": "quota_exhausted"}}'

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                _answer(self, 429, refusal)

            def log_message(self, *_args):
                pass

        refusals = []

        def recording_urlopen(*args, **kwargs):
            try:
                return urlopen(*args, **kwargs)
            except HTTPError as error:
                refusals.append(error)
                raise

        upstream = _Server(Upstream)
        upstream.start()
        self.addCleanup(upstream.close)
        with mock.patch.object(oidc_relay, "urlopen", recording_urlopen):
            self.assertEqual(self._relay(upstream.url), [(429, refusal)])
        self.assertEqual(self.stderr.getvalue(), "")
        # An unclosed refusal leaks its connection; only some Python versions warn about it, and
        # then at garbage collection in the relay's thread, so check the response itself.
        self.assertEqual(len(refusals), 1)
        self.assertTrue(refusals[0].closed)


def _closed_port_url() -> str:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return f"http://127.0.0.1:{listener.getsockname()[1]}"
