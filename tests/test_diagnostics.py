"""A failed run hands CodeBoarding what it needs to explain it: logs, never credentials or analysis output."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts" / "action"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")


def _steps() -> dict[str, str]:
    runs = ACTION[ACTION.index("\nruns:\n") :]
    return {step.splitlines()[0]: step for step in re.split(r"\n    - name: ", runs)[1:]}


class CollectDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.runner_temp = Path(temp_dir.name)
        self.outputs = self.runner_temp / "outputs"
        self.env = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(self.runner_temp),
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_JOB": "review",
            "GITHUB_OUTPUT": str(self.outputs),
            "ACTION_PATH": str(ROOT),
        }

    def _write(self, relative: str, text: str) -> None:
        path = self.runner_temp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _run(self, script: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(SCRIPTS / script)], env={**self.env, **extra}, capture_output=True, text=True, check=False
        )

    def test_clearing_credentials_keeps_the_relay_log(self) -> None:
        self._write("codeboarding-auth/relay.log", "relay: POST /chat/completions -> 400\n")
        self._write("codeboarding-auth/license.txt", "license-secret")
        self.assertEqual(self._run("clear-auth.sh").returncode, 0)
        self.assertFalse((self.runner_temp / "codeboarding-auth").exists())
        self.assertEqual(
            (self.runner_temp / "codeboarding-diagnostics" / "relay.log").read_text(encoding="utf-8"),
            "relay: POST /chat/completions -> 400\n",
        )

    def test_the_bundle_holds_logs_and_a_summary_only(self) -> None:
        self._write("codeboarding-auth/relay.log", "relay: POST /chat/completions -> 400 run_id=gh-42-2-head\n")
        self._write("codeboarding-auth/env/OPENROUTER_API_KEY", "provider-secret")
        self.assertEqual(self._run("clear-auth.sh").returncode, 0)
        self._write("codeboarding-review/head-state/logs/20261210.log", "engine log line\n")
        self._write("codeboarding-review/head-state/analysis.json", "{}")
        self._write("codeboarding-sync/analysis/logs/20261210.log.1", "rotated\n")
        # The customer's own checkouts, beside the state directories, can hold logs/ too.
        self._write("codeboarding-review/base/src/logs/settings.py", "customer code\n")
        self._write("codeboarding-preview/tree-1/app/logs/handler.py", "customer code\n")
        self._write(
            "codeboarding-states",
            "".join(
                f"{self.runner_temp / state}\n"
                for state in (
                    "codeboarding-review/base-state",
                    "codeboarding-review/head-state",
                    "codeboarding-sync/analysis",
                    "codeboarding-review/head-state",
                )
            ),
        )
        steps = {
            "review_analyze": {"outcome": "failure", "outputs": {"failure_reason": "x"}},
            "llm": {"outcome": "success"},
        }

        result = self._run(
            "collect-diagnostics.sh",
            STEPS=json.dumps(steps),
            MODE="review",
            FAILURE_REASON="Core failed.",
            LLM_TIER="hosted",
            JOB_STATUS="success",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        bundle = self.runner_temp / "codeboarding-diagnostics"
        files = sorted(str(p.relative_to(bundle)) for p in bundle.rglob("*") if p.is_file())
        self.assertEqual(
            files,
            [
                "engine-logs/codeboarding-review/head-state/logs/20261210.log",
                "engine-logs/codeboarding-sync/analysis/logs/20261210.log.1",
                "failure.json",
                "relay.log",
            ],
        )
        failure = json.loads((bundle / "failure.json").read_text(encoding="utf-8"))
        self.assertEqual(failure["run_id"], "gh-42-2")
        # A failure inside this composite action is not the job's status yet.
        self.assertEqual(failure["status"], "failure")
        self.assertEqual(failure["failed_steps"], ["review_analyze"])
        self.assertEqual(failure["cancelled_steps"], [])
        self.assertEqual(failure["failure_reason"], "Core failed.")
        self.assertEqual(failure["llm_tier"], "hosted")
        self.assertTrue(failure["action_version"])
        self.assertNotIn("outputs", json.dumps(failure))

        self.assertIn("::group::CodeBoarding relay log\nrelay: POST /chat/completions -> 400", result.stdout)
        outputs = self.outputs.read_text(encoding="utf-8")
        self.assertIn(f"dir={bundle}\n", outputs)
        self.assertIn("name=codeboarding-diagnostics-42-2-review\n", outputs)
        self.assertIn("run_id=gh-42-2\n", outputs)

    def test_a_run_without_engine_logs_or_relay_still_gets_a_summary(self) -> None:
        result = self._run("collect-diagnostics.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("relay log", result.stdout)
        self.assertTrue((self.runner_temp / "codeboarding-diagnostics" / "failure.json").is_file())

    def test_a_cancelled_run_says_so(self) -> None:
        # The job's timeout-minutes cancels it; the step running then ends cancelled.
        steps = {"review_analyze": {"outcome": "cancelled"}, "llm": {"outcome": "success"}}
        result = self._run("collect-diagnostics.sh", STEPS=json.dumps(steps), JOB_STATUS="cancelled")
        self.assertEqual(result.returncode, 0, result.stderr)
        failure = json.loads((self.runner_temp / "codeboarding-diagnostics" / "failure.json").read_text())
        self.assertEqual(failure["status"], "cancelled")
        self.assertEqual(failure["failed_steps"], [])
        self.assertEqual(failure["cancelled_steps"], ["review_analyze"])


class DiagnosticsWiringTests(unittest.TestCase):
    def test_diagnostics_are_collected_after_the_relay_stops_in_both_modes(self) -> None:
        steps = _steps()
        names = list(steps)
        self.assertNotIn("mode ==", steps["Remove analysis credentials"].split("\n")[1])
        self.assertLess(names.index("Remove analysis credentials"), names.index("Collect diagnostics"))
        self.assertLess(names.index("Collect diagnostics"), names.index("Upload diagnostics"))
        upload = steps["Upload diagnostics"]
        self.assertIn("continue-on-error: true", upload)
        self.assertIn("path: ${{ steps.diagnostics.outputs.dir }}", upload)

    def test_the_diagnostics_chain_runs_on_failure_and_on_cancellation(self) -> None:
        # Diagnostics exist only once a step has failed or the job was cancelled (its timeout-minutes).
        # An `if:` without a status function gets an implicit success(), false by then, and a
        # failure()-only one skips a timed-out run.
        steps = _steps()
        names = list(steps)
        chain = [
            name
            for name in names[names.index("Collect diagnostics") :]
            if name == "Collect diagnostics" or re.search(r"\n      if: .*steps\.\w*diagnostics\.", steps[name])
        ]
        self.assertIn("Upload diagnostics", chain)
        self.assertIn("Point the job summary at the diagnostics", chain)
        for name in chain:
            with self.subTest(step=name):
                self.assertIn("\n      if: (failure() || cancelled()) && ", steps[name])

    def test_the_failure_comment_names_the_run_and_the_artifact(self) -> None:
        comment = _steps()["Post review failure"]
        self.assertIn("gh-${{ github.run_id }}-${{ github.run_attempt }}", comment)
        self.assertIn("steps.diagnostics.outputs.name", comment)
        self.assertLess(list(_steps()).index("Upload diagnostics"), list(_steps()).index("Post review failure"))


if __name__ == "__main__":
    unittest.main()
