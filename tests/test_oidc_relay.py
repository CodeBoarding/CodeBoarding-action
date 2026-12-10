"""Tests for the stdlib loopback relay used by the hosted OIDC tier."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import socket
import sys
import threading
import unittest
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
_REPORT = importlib.util.spec_from_file_location("report_run_failure", _SCRIPT.with_name("report_run_failure.py"))
assert _REPORT and _REPORT.loader
report_run_failure = importlib.util.module_from_spec(_REPORT)
_REPORT.loader.exec_module(report_run_failure)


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
        log = self.enterContext(mock.patch.object(oidc_relay, "_log"))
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
        log.assert_not_called()

    def test_audience_replaces_an_existing_value(self):
        self.assertEqual(
            oidc_relay._with_audience("https://issuer.example/token?audience=old&x=1"),
            "https://issuer.example/token?x=1&audience=codeboarding-proxy",
        )


class _Issuer(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = b'{"value": "jwt-1"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


def _upstream(status: int, headers: dict[str, str], body: bytes):
    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return Upstream


class TestFailureLog(unittest.TestCase):
    """What the relay logs about an answer that is not a 2xx: one line, never a credential or the request."""

    def _refused(self, upstream, issuer_url: str = "", **headers: str) -> tuple[int, str]:
        """Sends one request through a relay to `upstream`; returns the status the client got and the relay's log."""
        servers = [_Server(_Issuer), _Server(upstream)]
        for server in servers:
            server.start()
            self.addCleanup(server.close)
        relay = oidc_relay.RelayServer(
            oidc_relay.RelayConfig(servers[1].url, issuer_url or f"{servers[0].url}/token", "request-token")
        )
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        request = Request(
            f"http://127.0.0.1:{relay.server_port}/chat/completions",
            data=b'{"messages":"the prompt"}',
            headers=headers,
            method="POST",
        )
        with contextlib.redirect_stderr(io.StringIO()) as log, self.assertRaises(HTTPError) as answer:
            urlopen(request, timeout=10)
        answer.exception.close()
        return answer.exception.code, log.getvalue()

    def test_a_front_door_refusal_is_logged_with_its_ids_and_without_credentials(self):
        # What the Lambda Function URL answers before the proxy runs: 400, no body.
        front_door = _upstream(
            400,
            {
                "x-amzn-RequestId": "req-123",
                "x-amzn-ErrorType": "InvalidRequestException",
                "Set-Cookie": "session=front-door-secret",
            },
            b"",
        )
        status, log = self._refused(
            front_door,
            **{
                "Authorization": "Bearer github-actions-oidc-relay",
                "X-CodeBoarding-Run-Id": "gh-7-1-head",
                "X-CodeBoarding-Scope": "1.2",
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(len(log.splitlines()), 1, log)
        self.assertRegex(
            log, r"^relay: POST /chat/completions -> 400 in \d+ ms request_bytes=25 run_id=gh-7-1-head scope=1.2 "
        )
        self.assertIn('"x-amzn-requestid": "req-123", "x-amzn-errortype": "InvalidRequestException"', log)
        self.assertIn('body_bytes=0 body=""', log)
        for leaked in ("jwt-1", "request-token", "github-actions-oidc-relay", "the prompt", "front-door-secret"):
            self.assertNotIn(leaked, log)
        # The failure report reads the line back.
        summary = report_run_failure.relay_summary(log)
        self.assertEqual(
            (summary["relay_statuses"], summary["relay_error_types"]), (["400"], ["InvalidRequestException"])
        )

    def test_a_request_the_relay_cannot_forward_is_a_logged_502_with_its_cause(self):
        class CutShort(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"partial"')
                self.close_connection = True

            def log_message(self, *_args):
                pass

        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            dead_issuer = f"http://127.0.0.1:{closed.getsockname()[1]}/token"
        for upstream, issuer_url, cause in (
            (_upstream(200, {}, b""), dead_issuer, 'error="could not mint a GitHub OIDC token; caused by:'),
            (CutShort, "", "IncompleteRead"),
        ):
            status, log = self._refused(upstream, issuer_url)
            self.assertEqual(status, 502)
            self.assertIn("POST /chat/completions -> 502", log)
            self.assertIn("run_id=- scope=-", log)
            self.assertIn(cause, log)

    def test_a_moderation_refusal_logs_its_message_never_the_flagged_input(self):
        payload = {
            "error": {
                "code": 403,
                "message": "model requires moderation; your input was flagged for harassment",
                "metadata": {"reasons": ["harassment"], "flagged_input": "def customer_secret_code():"},
            },
            "user_id": "user_abc",
        }
        status, log = self._refused(_upstream(403, {"Content-Type": "application/json"}, json.dumps(payload).encode()))
        self.assertEqual(status, 403)
        self.assertIn(
            'body={"code": 403, "message": "model requires moderation; your input was flagged for harassment"}', log
        )
        for leaked in ("customer_secret_code", "flagged_input", "metadata", "user_abc"):
            self.assertNotIn(leaked, log)

    def test_other_bodies_are_logged_short(self):
        self.assertEqual(oidc_relay._logged_body(b"<html>" + b"x" * 500), "<html>" + "x" * 194)
        self.assertEqual(oidc_relay._logged_body(b'{"Message": "Forbidden"}'), {"Message": "Forbidden"})
        self.assertEqual(oidc_relay._logged_body(b'["the prompt"]'), "JSON list")
        self.assertEqual(
            oidc_relay._logged_body(b'{"error": {"message": "' + b"m" * 400 + b'"}}'), {"message": "m" * 300}
        )

    def test_a_failure_to_log_never_withholds_the_answer(self):
        # The error still surfaces, after the answer, as socketserver's traceback; silenced here.
        self.enterContext(mock.patch.object(oidc_relay, "_log", side_effect=OSError("stderr is gone")))
        self.enterContext(mock.patch.object(oidc_relay.RelayServer, "handle_error"))
        self.assertEqual(self._refused(_upstream(429, {}, b""))[0], 429)
