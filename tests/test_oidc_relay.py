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


class _OidcIssuer(BaseHTTPRequestHandler):
    issued: list[str] = []

    def do_GET(self):
        self.issued.append(self.path)
        payload = json.dumps({"value": f"jwt-{len(self.issued)}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class TestOidcRelay(unittest.TestCase):
    def _relay(self, upstream_handler, issuer_url: str | None = None) -> str:
        """Starts issuer, upstream and relay; returns the relay's base URL. Relay stderr goes to self.log."""
        _OidcIssuer.issued = []
        servers = [_Server(_OidcIssuer), _Server(upstream_handler)]
        for server in servers:
            server.start()
            self.addCleanup(server.close)
        relay = oidc_relay.RelayServer(
            oidc_relay.RelayConfig(
                upstream_base_url=f"{servers[1].url}/api/v1",
                id_token_request_url=issuer_url or f"{servers[0].url}/token?existing=value",
                id_token_request_token="request-token",
            )
        )
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        self.log = io.StringIO()
        redirect = contextlib.redirect_stderr(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        return f"http://127.0.0.1:{relay.server_port}"

    def test_each_forwarded_request_mints_a_fresh_token(self):
        received = []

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

        relay_url = self._relay(Upstream) + "/chat/completions?model=test"
        for _ in range(2):
            with urlopen(Request(relay_url, data=b'{"prompt":"hello"}', method="POST")) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b'{"ok":true}')

        self.assertEqual(_OidcIssuer.issued, ["/token?existing=value&audience=codeboarding-proxy"] * 2)
        self.assertEqual([auth for _, auth, _ in received], ["Bearer jwt-1", "Bearer jwt-2"])
        self.assertEqual([path for path, _, _ in received], ["/api/v1/chat/completions?model=test"] * 2)
        self.assertEqual(self.log.getvalue(), "", "a successful request is logged")

    def test_a_refused_request_is_logged_with_its_ids_and_without_credentials(self):
        forwarded = []

        class FrontDoor(BaseHTTPRequestHandler):
            # What the Lambda Function URL answers before the proxy runs: 400, no body.
            def do_POST(self):
                forwarded.append((self.headers.get("X-CodeBoarding-Run-Id"), self.headers.get("X-CodeBoarding-Scope")))
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(400)
                self.send_header("x-amzn-RequestId", "req-123")
                self.send_header("x-amzn-ErrorType", "InvalidRequestException")
                self.send_header("Set-Cookie", "session=front-door-secret")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        request = Request(
            self._relay(FrontDoor) + "/chat/completions",
            data=b'{"messages":"the prompt"}',
            headers={
                "Authorization": "Bearer github-actions-oidc-relay",
                "X-CodeBoarding-Run-Id": "gh-7-1-head",
                "X-CodeBoarding-Scope": "details:Parser",
            },
            method="POST",
        )
        with self.assertRaises(HTTPError) as answer:
            urlopen(request)
        answer.exception.close()
        self.assertEqual(answer.exception.code, 400)

        self.assertEqual(forwarded, [("gh-7-1-head", "details:Parser")], "the run id and scope reach the proxy")
        line = self.log.getvalue()
        self.assertEqual(len(line.splitlines()), 1, line)
        for expected in (
            "POST /chat/completions -> 400",
            "request_bytes=25",
            "run_id=gh-7-1-head",
            "scope=details:Parser",
            '"x-amzn-requestid": "req-123"',
            '"x-amzn-errortype": "InvalidRequestException"',
            "body_bytes=0",
        ):
            self.assertIn(expected, line)
        for leaked in (
            "jwt-1",
            "request-token",
            "github-actions-oidc-relay",
            "Authorization",
            "the prompt",
            "front-door-secret",
        ):
            self.assertNotIn(leaked, line)

    def test_a_request_the_relay_cannot_forward_is_logged(self):
        class Unreached(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            dead_issuer = f"http://127.0.0.1:{closed.getsockname()[1]}/token"
        request = Request(
            self._relay(Unreached, issuer_url=dead_issuer) + "/chat/completions", data=b"{}", method="POST"
        )
        with self.assertRaises(HTTPError) as answer:
            urlopen(request)
        answer.exception.close()
        self.assertEqual(answer.exception.code, 502)
        line = self.log.getvalue()
        self.assertIn("POST /chat/completions -> 502", line)
        self.assertIn('error="could not mint a GitHub OIDC token; caused by:', line)
        self.assertNotIn("request-token", line)

    def test_a_malformed_request_is_logged_without_its_headers(self):
        relay_url = self._relay(BaseHTTPRequestHandler)
        port = int(relay_url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port)) as client:
            client.sendall(b"NOT A REQUEST AT ALL\r\nAuthorization: Bearer secret-value\r\n\r\n")
            self.assertIn(b" 400 ", client.recv(4096).split(b"\r\n")[0])
        line = self.log.getvalue()
        self.assertIn("relay: code 400, message Bad request", line)
        self.assertNotIn("secret-value", line)

    def test_audience_replaces_an_existing_value(self):
        self.assertEqual(
            oidc_relay._with_audience("https://issuer.example/token?audience=old&x=1"),
            "https://issuer.example/token?x=1&audience=codeboarding-proxy",
        )
