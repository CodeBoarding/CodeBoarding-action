"""Credentials last exactly as long as the analysis steps that need them."""

from __future__ import annotations

import itertools
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WITH_AUTH = ROOT / "scripts" / "action" / "with-auth.sh"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")


class WithAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.runner_temp = Path(self.temp_dir.name)
        self.auth = self.runner_temp / "codeboarding-auth"
        self.auth.mkdir()
        (self.auth / "tier").write_text("byok", encoding="utf-8")
        (self.auth / "provider-name").write_text("openai", encoding="utf-8")

    def _run(self, *command: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(WITH_AUTH), *(command or ["true"])],
            env={"PATH": os.environ["PATH"], "RUNNER_TEMP": str(self.runner_temp), **extra},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_credentials_are_removed_after_the_command(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        self.assertFalse(self.auth.exists())

    def test_a_step_that_keeps_them_leaves_them_for_the_next(self) -> None:
        self.assertEqual(self._run(KEEP_AUTH="true").returncode, 0)
        self.assertTrue((self.auth / "tier").exists())
        # The next step analyzes, then removes them.
        self.assertEqual(self._run().returncode, 0, "the second analysis step found no credentials")
        self.assertFalse(self.auth.exists())

    def test_core_reports_under_the_repository_owner(self) -> None:
        """One telemetry id per GitHub account, the one the hosted proxy and the failure report use."""
        show = ("sh", "-c", 'printf %s "$CODEBOARDING_TELEMETRY_USER_ID"')
        owner = {"KEEP_AUTH": "true", "GITHUB_REPOSITORY_OWNER_ID": "42"}
        self.assertEqual(self._run(*show, **owner).stdout, "github-owner:42")
        self.assertEqual(self._run(*show, **owner, CODEBOARDING_TELEMETRY_USER_ID="mine").stdout, "mine")
        # Off a runner there is no owner, and Core keeps its own device id.
        self.assertEqual(self._run(*show).stdout, "")


class ActionWiringTests(unittest.TestCase):
    def _steps(self) -> list[str]:
        runs = ACTION[ACTION.index("\nruns:\n") :]
        return re.split(r"\n    - name: ", runs)[1:]

    def test_every_step_but_the_last_of_a_mode_keeps_credentials(self) -> None:
        """with-auth.sh consumes credentials; a second analysis step in one run needs them kept."""
        for mode in ("review", "sync"):
            steps = [s for s in self._steps() if "with-auth.sh" in s and f"mode == '{mode}'" in s]
            self.assertTrue(steps, mode)
            for step in steps[:-1]:
                # The head analysis keeps them only on a setup PR's run, which goes on to preview
                # other pull requests; elsewhere it is the last analysis and removes them.
                keeps = "KEEP_AUTH: 'true'" in step or (
                    step.startswith("Analyze pull request")
                    and "KEEP_AUTH: ${{ github.event_name == 'pull_request' && github.head_ref == 'codeboarding/setup-action' }}"
                    in step
                )
                self.assertTrue(keeps, f"{mode}: {step.splitlines()[0]} consumes the credentials")
            self.assertNotIn("KEEP_AUTH", steps[-1], f"{mode}: the last analysis step must remove them")

    def test_kept_credentials_are_always_removed(self) -> None:
        names = [s.splitlines()[0] for s in self._steps()]
        cleanup = self._steps()[names.index("Remove analysis credentials")]
        self.assertIn("clear-auth.sh", cleanup)
        self.assertIn("always()", cleanup)
        self.assertGreater(names.index("Remove analysis credentials"), names.index("Analyze pull request"))

    def test_a_failed_or_cancelled_run_is_reported_after_the_credentials_are_gone(self) -> None:
        steps = self._steps()
        names = [s.splitlines()[0] for s in steps]
        report = steps[names.index("Report the failed run to CodeBoarding")]
        self.assertIn("if: (failure() || cancelled()) && steps.guard.outputs.skip != 'true'", report)
        self.assertIn("continue-on-error: true", report)
        self.assertIn('python -I "$GITHUB_ACTION_PATH/scripts/report_run_failure.py"', report)
        self.assertGreater(
            names.index("Report the failed run to CodeBoarding"), names.index("Remove analysis credentials")
        )
        # Each step by id, one line each: toJSON(steps) would print every step's outputs in the log.
        lines = report.split("FAILED_STEPS: >-\n", 1)[1].splitlines()
        failed_steps = list(itertools.takewhile(lambda line: line.startswith("          "), lines))
        ids = set(re.findall(r"\n      id: (\w+)", ACTION))
        self.assertGreaterEqual(len(failed_steps), 2)
        for line in failed_steps:
            match = re.fullmatch(r"          \$\{\{ steps\.(\w+)\.outcome == 'failure' && '(\w+)' \|\| '' \}\}", line)
            self.assertIsNotNone(match, line)
            self.assertEqual(match[1], match[2], line)
            self.assertIn(match[1], ids, f"FAILED_STEPS names a step that does not exist: {match[1]}")


if __name__ == "__main__":
    unittest.main()
