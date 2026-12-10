"""The one event a failed or cancelled run sends: what it holds, and when it is not sent."""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "report_run_failure.py"
_SPEC = importlib.util.spec_from_file_location("report_run_failure", SCRIPT)
assert _SPEC and _SPEC.loader
report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report)

# One line of each kind oidc_relay.py writes: the front door's empty 400, OpenRouter's
# moderation refusal, and a request the relay could not forward.
RELAY_LOG = "\n".join(
    (
        'relay: POST /chat/completions -> 400 in 31 ms request_bytes=18211 run_id=gh-7-2-head scope=1.2 headers={"x-amzn-requestid": "req-1", "x-amzn-errortype": "InvalidRequestException", "content-length": "0"} body_bytes=0 body=""',
        'relay: POST /chat/completions -> 403 in 802 ms request_bytes=9120 run_id=gh-7-2-head scope=1.3 headers={"content-type": "application/json"} body_bytes=310 body={"code": 403, "message": "your input was flagged"}',
        'relay: POST /chat/completions -> 502 in 15 ms request_bytes=40 run_id=- scope=- headers={"content-type": "application/json"} body_bytes=68 body={"message": "CodeBoarding OIDC relay request failed."} error="could not mint a GitHub OIDC token"',
        "",
    )
)

ENV = {
    "GITHUB_RUN_ID": "7",
    "GITHUB_RUN_ATTEMPT": "2",
    "GITHUB_EVENT_NAME": "pull_request",
    "RUNNER_OS": "Linux",
    "RUNNER_ARCH": "X64",
    "JOB_STATUS": "failure",
    "MODE": "review",
    "LLM_TIER": "hosted",
    "FAILED_STEPS": " review_analyze  ",
    "FAILURE_REASON": "The model provider refused the request.",
    "ACTION_REF": "v1",
}


class PropertiesTests(unittest.TestCase):
    def test_the_event_holds_the_run_and_what_the_relay_was_refused(self) -> None:
        with tempfile.TemporaryDirectory() as runner_temp:
            (Path(runner_temp) / "codeboarding-relay.log").write_text(RELAY_LOG, encoding="utf-8")
            relay_log = report.take_relay_log(runner_temp)
            # Taken, so a second CodeBoarding step in the job does not count these again.
            self.assertEqual(os.listdir(runner_temp), [])
            self.assertEqual(report.take_relay_log(runner_temp), "")
        self.assertEqual(
            report.properties(ENV, relay_log),
            {
                "run_id": "gh-7-2",
                "status": "failure",
                "mode": "review",
                "llm_tier": "hosted",
                "failed_steps": ["review_analyze"],
                "failure_reason": "The model provider refused the request.",
                "action_ref": "v1",
                "action_version": json.loads((ROOT / ".release-please-manifest.json").read_text())["."],
                "event_name": "pull_request",
                "runner_os": "Linux",
                "runner_arch": "X64",
                "relay_failures": 3,
                "relay_statuses": ["400", "403", "502"],
                "relay_error_types": ["InvalidRequestException"],
                "relay_error_codes": ["403"],
                "relay_errors": ["could not mint a GitHub OIDC token"],
            },
        )
        # Without a relay log nothing was refused. In a composite action job.status can read
        # success when the action itself failed, so anything but cancelled is a failure.
        cancelled = report.properties({**ENV, "JOB_STATUS": "cancelled"}, "")
        self.assertEqual(
            (cancelled["status"], cancelled["relay_failures"], cancelled["relay_statuses"]), ("cancelled", 0, [])
        )
        self.assertEqual(report.properties({**ENV, "JOB_STATUS": "success"}, "")["status"], "failure")

    def test_free_text_is_bounded_and_stops_before_flagged_input(self) -> None:
        reason = 'OpenRouter refused: {"reasons": ["harassment"], "flagged_input": "def customer_code():"}'
        self.assertEqual(
            report.properties({**ENV, "FAILURE_REASON": reason}, "")["failure_reason"],
            'OpenRouter refused: {"reasons": ["harassment"], "',
        )
        self.assertEqual(len(report.properties({**ENV, "FAILURE_REASON": "x" * 2000}, "")["failure_reason"]), 500)
        errors = "".join(f'relay: POST / -> 502 in 1 ms body="" error="{n}{"x" * 300}"\n' for n in range(5))
        self.assertEqual([len(error) for error in report.relay_summary(errors)["relay_errors"]], [200] * 3)


class MissingEngineTests(unittest.TestCase):
    def test_a_run_that_stopped_before_the_install_exits_cleanly(self) -> None:
        # -S leaves site-packages out, so Core cannot be imported even where it is installed.
        result = subprocess.run(
            [sys.executable, "-S", str(SCRIPT)], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Not reporting this failure to CodeBoarding: its engine is not installed", result.stdout)


@unittest.skipUnless(importlib.util.find_spec("infra"), "the pinned CodeBoarding release is not installed")
class InstalledCoreTests(unittest.TestCase):
    """The event through the telemetry client of the release action.yml pins, sent to a local
    stand-in for PostHog. It runs in the `core-compatibility` CI job."""

    def _send(self, **env: str) -> list[dict]:
        received: list[dict] = []

        class PostHog(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                payload = json.loads(data)
                received.extend(payload.get("batch", [payload]))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), PostHog)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as runner_temp:
            base = {
                key: value for key, value in os.environ.items() if key not in ("DO_NOT_TRACK", "CODEBOARDING_TELEMETRY")
            }
            result = subprocess.run(
                [sys.executable, str(SCRIPT)],
                env={
                    **base,
                    **ENV,
                    "RUNNER_TEMP": runner_temp,
                    "GITHUB_REPOSITORY": "Acme/widgets",
                    "CODEBOARDING_SOURCE": "github_action",
                    "CODEBOARDING_POSTHOG_HOST": f"http://127.0.0.1:{server.server_port}",
                    **env,
                },
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return received

    def test_the_event_carries_cores_identity(self) -> None:
        events = self._send()
        self.assertEqual([event["event"] for event in events], ["action_run_failed"])
        properties = events[0]["properties"]
        self.assertEqual(properties["run_id"], "gh-7-2")
        # Core's origin properties, as on its own events in the same run.
        self.assertEqual(
            (properties["source"], properties["internal"], properties["org"]), ("github_action", False, "acme")
        )
        core_id = subprocess.run(
            [sys.executable, "-c", "from infra.monitoring.telemetry import telemetry; print(telemetry.user_id)"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(events[0]["distinct_id"], core_id)

    def test_nothing_is_sent_when_telemetry_is_off(self) -> None:
        self.assertEqual(self._send(DO_NOT_TRACK="1"), [])
        self.assertEqual(self._send(CODEBOARDING_TELEMETRY="false"), [])


if __name__ == "__main__":
    unittest.main()
