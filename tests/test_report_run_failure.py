"""The one event a failed or cancelled run sends, and when it sends nothing."""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "report_run_failure.py"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")


def _report_step_run() -> str:
    """The `run:` of the action's report step, as bash runs it."""
    step = ACTION.split("\n    - name: Report the failed run to CodeBoarding\n", 1)[1].split("\n    - name: ", 1)[0]
    return textwrap.dedent(step.split("      run: |\n", 1)[1].split("\n\n", 1)[0])


class MissingCoreTests(unittest.TestCase):
    def test_a_run_that_stopped_before_the_install_exits_quietly(self) -> None:
        # -S leaves site-packages out, so Core cannot be imported even where it is installed.
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(SCRIPT)], env={"PATH": os.environ["PATH"]}, capture_output=True, text=True
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


@unittest.skipUnless(importlib.util.find_spec("infra"), "the pinned CodeBoarding release is not installed")
class InstalledCoreTests(unittest.TestCase):
    """The step's own command, through the telemetry client of the release action.yml pins, sent
    to a local stand-in for PostHog. It runs in the `core-compatibility` CI job."""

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
        inherited = {
            key: value
            for key, value in os.environ.items()
            if not re.match(r"DO_NOT_TRACK$|CODEBOARDING_|GITHUB_|PYTHON", key)
        }
        result = subprocess.run(
            ["bash", "-c", _report_step_run()],
            env={
                **inherited,
                # `python` is this interpreter, which has the pinned release installed.
                "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_ACTION_PATH": str(ROOT),
                # Core adds the run's id and attempt only on a runner.
                "GITHUB_ACTIONS": "true",
                "GITHUB_REPOSITORY": "Acme/widgets",
                "GITHUB_REPOSITORY_OWNER_ID": "42",
                "GITHUB_RUN_ID": "7",
                "GITHUB_RUN_ATTEMPT": "2",
                "CODEBOARDING_SOURCE": "github_action",
                "CODEBOARDING_POSTHOG_HOST": f"http://127.0.0.1:{server.server_port}",
                "MODE": "review",
                # In a composite action job.status can read success when the action failed.
                "JOB_STATUS": "success",
                "ACTION_REF": "v1",
                "LLM_TIER": "hosted",
                "FAILED_STEPS": "  review_analyze   review_render ",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return received

    def test_the_event_joins_the_runs_other_events(self) -> None:
        events = self._send()
        self.assertEqual([event["event"] for event in events], ["action_run_failed"])
        self.assertEqual(events[0]["distinct_id"], "github-owner:42")
        expected = {
            "source": "github_action",
            "internal": False,
            "org": "acme",
            "status": "failure",
            "mode": "review",
            "failed_steps": ["review_analyze", "review_render"],
            "llm_tier": "hosted",
            "action_ref": "v1",
            "github_run_id": "7",
            "github_run_attempt": "2",
        }
        properties = events[0]["properties"]
        self.assertEqual({key: properties.get(key) for key in expected}, expected)

        cancelled = self._send(JOB_STATUS="cancelled", CODEBOARDING_TELEMETRY_USER_ID="mine")
        self.assertEqual([(e["distinct_id"], e["properties"]["status"]) for e in cancelled], [("mine", "cancelled")])

    def test_findings_warning_and_failed_delivery_each_send_one_report(self) -> None:
        (warning,) = self._send(MODE="sync", FINDINGS_ONLY="true", FINDINGS_FAILURE="timed_out", FAILED_STEPS="")
        self.assertEqual(warning["event"], "action_findings_failed")
        self.assertEqual(warning["properties"]["findings_failure"], "timed_out")
        (failure,) = self._send(MODE="sync", FINDINGS_PUBLICATION_FAILED="true", FAILED_STEPS="sync_commit")
        self.assertEqual(failure["event"], "action_run_failed")
        self.assertTrue(failure["properties"]["findings_publication_failed"])
        self.assertEqual(failure["properties"]["failed_steps"], ["sync_commit"])

    def test_nothing_is_sent_when_telemetry_is_off(self) -> None:
        self.assertEqual(self._send(FINDINGS_ONLY="true", FINDINGS_FAILURE="failed", DO_NOT_TRACK="1"), [])
        self.assertEqual(self._send(DO_NOT_TRACK="1"), [])
        self.assertEqual(self._send(CODEBOARDING_TELEMETRY="false"), [])


if __name__ == "__main__":
    unittest.main()
