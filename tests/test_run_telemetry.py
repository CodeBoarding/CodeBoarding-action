"""action_run_started / action_run_finished: every run is visible, including the ones Core never saw."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "run_telemetry.py"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")


def _steps() -> dict[str, str]:
    runs = ACTION[ACTION.index("\nruns:\n") :]
    return {step.splitlines()[0]: step for step in re.split(r"\n    - name: ", runs)[1:]}


class _PostHog(BaseHTTPRequestHandler):
    status = 200
    received: list[tuple[str, dict]] = []

    def do_POST(self):
        self.received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        self.send_response(self.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        pass


class RunTelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        _PostHog.status, _PostHog.received = 200, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _PostHog)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.host = f"http://127.0.0.1:{server.server_port}"

    def _run(self, which: str, **extra: str) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ["PATH"],
            "GITHUB_OUTPUT": str(self.root / "outputs"),
            "CODEBOARDING_POSTHOG_HOST": self.host,
            "CODEBOARDING_TELEMETRY_USER_ID": "device-1",
            "ACTION_PATH": str(ROOT),
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_REPOSITORY": "Acme-Corp/Billing",
            "GITHUB_EVENT_NAME": "pull_request",
            "EVENT_ACTION": "synchronize",
            "MODE": "review",
            "PR_NUMBER": "418",
            "IS_SETUP_PR": "true",
            **extra,
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT), which], env=env, capture_output=True, text=True, check=False
        )

    def _sent(self) -> dict:
        ((path, body),) = _PostHog.received
        self.assertEqual(path, "/i/v0/e/")
        return body

    def test_the_finished_event_describes_the_run_and_nothing_else(self) -> None:
        steps = {
            "guard": {"outcome": "success", "conclusion": "success", "outputs": {"mode": "review"}},
            "llm": {"outcome": "failure", "conclusion": "success", "outputs": {}},
            "review_analyze": {"outcome": "failure", "conclusion": "failure", "outputs": {}},
            "clear_auth": {"outcome": "success", "conclusion": "success", "outputs": {}},
        }
        result = self._run("finished", JOB_STATUS="success", STEPS=json.dumps(steps), PREVIEWS="3", STARTED_AT="1000")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        body = self._sent()
        self.assertEqual(body["api_key"][:4], "phc_", "Core's public ingestion key")
        self.assertEqual(body["event"], "action_run_finished")
        self.assertEqual(body["distinct_id"], "device-1", "the id Core uses, so the run joins the engine's events")
        props = body["properties"]
        duration = props.pop("duration_ms")
        self.assertGreater(duration, 0)
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
        engine = re.search(r"codeboarding==([\w.]+)", ACTION).group(1)
        self.assertEqual(
            props,
            {
                "source": "github_action",
                "internal": False,
                "$geoip_disable": True,
                "run_id": "gh-42-2",
                "org": "acme-corp",
                "repository": "acme-corp/billing",
                "event_name": "pull_request",
                "event_action": "synchronize",
                "mode": "review",
                "pr_number": 418,
                "is_setup_pr": True,
                "previews": 3,
                "conclusion": "failure",
                "failed_step": "review_analyze",
                "action_version": manifest,
                "engine_version": engine,
            },
        )

    def test_the_started_event_records_when_the_run_began(self) -> None:
        result = self._run("started", PR_NUMBER="", IS_SETUP_PR="false", MODE="sync", GITHUB_EVENT_NAME="push")
        self.assertEqual(result.returncode, 0, result.stderr)
        props = self._sent()["properties"]
        self.assertEqual(self._sent()["event"], "action_run_started")
        self.assertNotIn("pr_number", props)
        self.assertNotIn("conclusion", props)
        self.assertEqual((props["mode"], props["is_setup_pr"]), ("sync", False))
        self.assertRegex((self.root / "outputs").read_text(), r"^started_at=\d{13}\n$")

    def test_a_cancelled_run_says_so(self) -> None:
        self._run("finished", JOB_STATUS="cancelled", STEPS="{}")
        props = self._sent()["properties"]
        self.assertEqual(props["conclusion"], "cancelled")
        self.assertNotIn("failed_step", props)

    def test_a_failure_that_continue_on_error_absorbed_is_a_success(self) -> None:
        steps = {"preview_1": {"outcome": "failure", "conclusion": "success"}}
        self._run("finished", JOB_STATUS="success", STEPS=json.dumps(steps))
        self.assertEqual(self._sent()["properties"]["conclusion"], "success")

    def test_core_opt_outs_send_nothing(self) -> None:
        for opt_out in ({"DO_NOT_TRACK": "1"}, {"DO_NOT_TRACK": "true"}, {"CODEBOARDING_TELEMETRY": "false"}):
            with self.subTest(opt_out):
                result = self._run("started", **opt_out)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
        self.assertEqual(_PostHog.received, [])
        self.assertIn("started_at=", (self.root / "outputs").read_text(), "the duration does not depend on sending")

    def test_a_failed_send_never_fails_the_run(self) -> None:
        _PostHog.status = 500
        result = self._run("finished", JOB_STATUS="success", STEPS="{}")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::notice::Could not send CodeBoarding run telemetry", result.stdout)
        unreachable = self._run("started", CODEBOARDING_POSTHOG_HOST="http://127.0.0.1:9")
        self.assertEqual(unreachable.returncode, 0)
        self.assertIn("::notice::", unreachable.stdout)


class RunTelemetryWiringTests(unittest.TestCase):
    def test_started_follows_the_event_check_and_finished_runs_last_even_on_cancellation(self) -> None:
        steps = _steps()
        names = list(steps)
        self.assertEqual(names.index("Report the run started"), names.index("Resolve event") + 1)
        self.assertEqual(names[-1], "Report the run finished")
        started, finished = steps["Report the run started"], steps["Report the run finished"]
        self.assertIn("if: \"!cancelled() && steps.guard.outputs.skip != 'true'\"", started)
        self.assertIn("if: always() && steps.guard.outputs.skip != 'true'", finished)
        self.assertIn("JOB_STATUS: ${{ job.status }}", finished)
        self.assertIn("STEPS: ${{ toJSON(steps) }}", finished)
        self.assertIn("STARTED_AT: ${{ steps.telemetry.outputs.started_at }}", finished)
        for step in (started, finished):
            self.assertIn("continue-on-error: true", step, "telemetry must never fail the run")

    def test_every_step_that_can_fail_the_run_has_an_id_to_report(self) -> None:
        for name, step in _steps().items():
            if "continue-on-error: true" in step:
                continue
            with self.subTest(name):
                self.assertRegex(step, r"\n      id: \w+")


if __name__ == "__main__":
    unittest.main()
