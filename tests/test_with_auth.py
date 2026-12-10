"""Credentials last exactly as long as the analysis steps that need them."""

from __future__ import annotations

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

    def _run(self, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(WITH_AUTH), "true"],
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

    def test_the_relay_log_goes_into_the_job_log_and_outlives_the_credentials(self) -> None:
        line = "relay: POST /chat/completions -> 400 in 12 ms request_bytes=25 run_id=- scope=-"
        # Anything but the relay's own lines stays out: a traceback can quote the Authorization header.
        traceback = "Traceback (most recent call last):\nValueError: Invalid header value b'Bearer token~codeboarding-license~key'\n"
        (self.auth / "relay.log").write_text(line + "\n" + traceback, encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, f"::group::CodeBoarding relay log\n{line}\n::endgroup::\n")
        self.assertFalse(self.auth.exists())
        # The copy the failure report reads.
        self.assertEqual((self.runner_temp / "codeboarding-relay.log").read_text(encoding="utf-8"), line + "\n")
        # An empty log, every request answered, prints nothing.
        self.setUp()
        (self.auth / "relay.log").touch()
        self.assertEqual(self._run().stdout, "")
        self.assertFalse((self.runner_temp / "codeboarding-relay.log").exists())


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
        self.assertNotIn("mode ==", cleanup, "sync's relay log needs printing too")
        self.assertGreater(names.index("Remove analysis credentials"), names.index("Analyze pull request"))

    def test_a_failed_or_cancelled_run_is_reported(self) -> None:
        names = [s.splitlines()[0] for s in self._steps()]
        report = self._steps()[names.index("Report the failed run to CodeBoarding")]
        # Without a status function GitHub adds success(), and the step never runs after a failure.
        self.assertIn("if: (failure() || cancelled()) && ", report)
        self.assertIn("continue-on-error: true", report)
        # After the relay has stopped and clear-auth.sh has copied its log.
        self.assertGreater(
            names.index("Report the failed run to CodeBoarding"), names.index("Remove analysis credentials")
        )
        ids = set(re.findall(r"^      id: (\S+)$", ACTION, re.MULTILINE))
        listed = re.findall(r"steps\.(\w+)\.outcome == 'failure' && '(\w+)'", report)
        self.assertIn(("review_analyze", "review_analyze"), listed)
        for step_id, reported in listed:
            self.assertIn(step_id, ids)
            self.assertEqual(step_id, reported)


if __name__ == "__main__":
    unittest.main()
