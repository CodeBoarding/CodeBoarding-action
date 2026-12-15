"""One build per stored analysis: runs that need the same missing analysis elect one builder."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WAIT = ROOT / "scripts" / "action" / "wait-for-base.sh"
ME = 100
BASE = f"codeboarding-base-{'a' * 40}-{'b' * 40}"
CLAIM = "codeboarding-building-" + "a" * 40

GH_STUB = """#!/usr/bin/env python3
\"\"\"gh stand-in: claims, an analysis that appears after some lookups, and jobs that end.\"\"\"
import json, os, subprocess, sys
from urllib.parse import parse_qs, urlparse

argv = sys.argv[1:]
config = json.load(open(os.environ["CB_GH_CONFIG"]))
counts_path = os.environ["CB_GH_COUNTS"]
counts = json.load(open(counts_path)) if os.path.exists(counts_path) else {}
path = next(a for a in argv if a.startswith("repos/"))
with open(os.environ["CB_GH_LOG"], "a") as log:
    log.write(path + "\\n")
url = urlparse(path)
# Lookups of one name count together, whatever their paging.
key = url.path + "?" + parse_qs(url.query).get("name", [""])[0]
counts[key] = counts.get(key, 0) + 1
json.dump(counts, open(counts_path, "w"))
# Lookups first to last (counted per name) of anything matching part fail; all when None.
for part, lookups in config.get("fail", {}).items():
    if part in path and (lookups is None or lookups[0] <= counts[key] <= lookups[1]):
        print('{"message": "Server Error"}')
        sys.exit("gh: Server Error (HTTP 502)")
if any(part in path for part in config.get("deny", [])):
    sys.exit("gh: Resource not accessible by integration (HTTP 403)")
if url.path.endswith("/zip"):
    artifact = url.path.split("/")[-2]
    sys.stdout.buffer.write(open(config.get("zips", {}).get(artifact, config["zip"]), "rb").read())
    sys.exit(0)
if url.path.endswith("/actions/artifacts"):
    name = parse_qs(url.query)["name"][0]
    if name.startswith("codeboarding-building-"):
        body = {"artifacts": config["claims"]}
    else:
        found = counts[key] > config.get("base_after", 10**9)
        body = {"artifacts": [config["base"]] if found else []}
else:
    # A run or a job, by id: [lookups it is still going for, its conclusion].
    run = url.path.rsplit("/", 1)[-1]
    ends_after, conclusion = config["runs"].get(run, [None, None])
    done = ends_after is not None and counts[key] > ends_after
    body = {"id": int(run), "status": "completed" if done else "in_progress", "conclusion": conclusion if done else None}
if "--jq" in argv:
    expr = argv[argv.index("--jq") + 1]
    sys.stdout.write(subprocess.run(["jq", "-r", expr], input=json.dumps(body), capture_output=True, text=True).stdout)
else:
    print(json.dumps(body))
"""


def _artifact(artifact_id: int, run: int, name: str = CLAIM, *, fork: bool = False) -> dict:
    return {
        "id": artifact_id,
        "name": name,
        "expired": False,
        "created_at": f"2026-12-10T00:00:{artifact_id:02d}Z",
        "expires_at": "2027-01-10T00:00:00Z",
        "workflow_run": {"id": run, "repository_id": 1, "head_repository_id": 2 if fork else 1},
    }


class BaseClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        (self.bin_dir / "gh").write_text(GH_STUB, encoding="utf-8")
        (self.bin_dir / "gh").chmod(0o755)
        self.config = self.root / "gh.json"
        self.gh_log = self.root / "gh.log"
        self.output = self.root / "github-output"
        self.dest = self.root / "base"
        self.bundle = self.root / "base.zip"
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("analysis.json", json.dumps({"metadata": {"depth_cap": 2}}))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _wait(
        self,
        claims: list[dict],
        *,
        runs: dict | None = None,
        base_after: int | None = None,
        zips: dict | None = None,
        fail: dict | None = None,
        deny: list | None = None,
        expect: int = 0,
        **extra: str,
    ):
        config = {
            "claims": claims,
            "runs": runs or {},
            "base": _artifact(7, 200, BASE),
            "zip": str(self.bundle),
            "zips": zips or {},
            "fail": fail or {},
            "deny": deny or [],
        }
        if base_after is not None:
            config["base_after"] = base_after
        self.config.write_text(json.dumps(config), encoding="utf-8")
        for path in (self.gh_log, self.output):
            path.write_text("", encoding="utf-8")
        (self.root / "counts.json").unlink(missing_ok=True)
        result = subprocess.run(
            [str(WAIT)],
            env={
                "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
                "CB_GH_CONFIG": str(self.config),
                "CB_GH_COUNTS": str(self.root / "counts.json"),
                "CB_GH_LOG": str(self.gh_log),
                "GITHUB_OUTPUT": str(self.output),
                "RUNNER_TEMP": str(self.root),
                "REPOSITORY": "owner/repo",
                "BASE_NAME": BASE,
                "CLAIM_NAME": CLAIM,
                "DEST": str(self.dest),
                "GITHUB_RUN_ID": str(ME),
                "CLAIM_SETTLE_SECONDS": "0",
                "POLL_SECONDS": "0",
                "SLOW_POLL_SECONDS": "0",
                "PROGRESS_SECONDS": "0",
                "API_RETRY_SECONDS": "0",
                **extra,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.log = result.stdout + result.stderr
        self.assertEqual(result.returncode, expect, self.log)
        return result

    def _builds(self) -> bool:
        return not (self.dest / "analysis.json").exists()

    def _lookups(self, part: str) -> int:
        return sum(part in line for line in self.gh_log.read_text().splitlines())

    def test_the_lowest_claim_builds_and_later_ones_wait(self) -> None:
        self._wait([_artifact(9, 200), _artifact(5, ME)])

        self.assertIn("No other run is building", self.log)
        self.assertTrue(self._builds())
        self.assertEqual(self._lookups("/actions/runs/"), 0, "nobody below it to ask about")

    def test_a_waiting_run_takes_the_analysis_once_the_builders_job_ends(self) -> None:
        # Stored before the claimant analyzes its head, so before its job ends.
        self._wait([_artifact(5, 200), _artifact(9, ME)], runs={"200": [3, "success"]}, base_after=1)

        self.assertFalse(self._builds())
        self.assertIn("artifact_id=7", self.output.read_text())
        self.assertIn(f"Waiting for run 200 (https://github.com/owner/repo/actions/runs/200) to store {BASE}", self.log)
        # Before waiting, once the job ended, and to download it: never while the job ran.
        self.assertEqual(self._lookups(f"name={BASE}"), 3)

    def test_a_long_wait_polls_at_the_slow_interval(self) -> None:
        """Why: GITHUB_TOKEN gets 1,000 API calls an hour per repository; a few waiters polling every 10s through a
        long base build would spend them all. Fast polls of 30s would outlast the harness timeout here."""
        self._wait(
            [_artifact(5, 200), _artifact(9, ME)],
            runs={"200": [3, "success"]},
            base_after=1,
            POLL_SECONDS="30",
            FAST_POLL_SECONDS="0",
        )

        self.assertFalse(self._builds())

    def test_an_analysis_stored_before_the_wait_is_taken_at_once(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], base_after=0)

        self.assertFalse(self._builds())
        self.assertEqual(self._lookups("name=codeboarding-building-"), 0)

    def test_a_failed_builder_fails_this_run_with_a_link_to_it(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], runs={"200": [1, "failure"]}, expect=1)

        reason = "Run 200, which was building " + BASE + ", failed: https://github.com/owner/repo/actions/runs/200."
        self.assertIn(f"failure_reason={reason}", self.output.read_text())
        self.assertIn(f"::error::{reason}", self.log)

    def test_a_builder_that_failed_after_storing_it_still_hands_it_over(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], runs={"200": [1, "failure"]}, base_after=1)

        self.assertFalse(self._builds())

    def test_a_cancelled_or_timed_out_builder_hands_over_to_the_next_claimant(self) -> None:
        for conclusion in ("cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                # Run 300 ended before this run looked; run 200 ends while it waits.
                self._wait(
                    [_artifact(3, 300), _artifact(5, 200), _artifact(9, ME)],
                    runs={"300": [0, "cancelled"], "200": [2, conclusion]},
                )

                self.assertIn(f"Run 200 ended ({conclusion}) without storing", self.log)
                self.assertIn("No other run is building", self.log)
                self.assertTrue(self._builds())

    def test_a_claim_is_followed_by_its_job_while_the_rest_of_its_workflow_runs(self) -> None:
        claim = self.root / "claim.zip"
        with zipfile.ZipFile(claim, "w") as archive:
            archive.writestr("claim.json", json.dumps({"run_id": "200", "job_id": "2001"}))

        self._wait(
            [_artifact(5, 200), _artifact(9, ME)],
            runs={"2001": [2, "failure"]},
            zips={"5": str(claim)},
            expect=1,
        )

        self.assertGreater(self._lookups("/actions/jobs/2001"), 2)
        self.assertEqual(self._lookups("/actions/runs/200"), 0, "run 200 is still going")
        self.assertIn("https://github.com/owner/repo/actions/runs/200/job/2001", self.output.read_text())

    def test_a_claimant_behind_a_live_one_keeps_waiting_when_an_earlier_one_ends(self) -> None:
        self._wait(
            [_artifact(3, 300), _artifact(5, 200), _artifact(9, ME)],
            runs={"300": [0, "cancelled"], "200": [2, "success"]},
            base_after=1,
        )

        self.assertFalse(self._builds())

    def test_a_run_without_a_claim_of_its_own_waits_for_a_live_one(self) -> None:
        """Sync never claims: it waits for a review building the same commit."""
        self._wait([_artifact(5, 200)], runs={"200": [2, "success"]}, base_after=1)

        self.assertFalse(self._builds())

    def test_a_listing_error_is_retried_once_then_fails_instead_of_building(self) -> None:
        self._wait(
            [_artifact(5, 200), _artifact(9, ME)],
            runs={"200": [1, "success"]},
            fail={"name=codeboarding-building-": [1, 1]},
            base_after=1,
        )
        self.assertEqual(self._lookups("name=codeboarding-building-"), 2)
        self.assertFalse(self._builds())

        self._wait([_artifact(5, 200), _artifact(9, ME)], fail={"name=codeboarding-building-": None}, expect=1)
        self.assertIn("failure_reason=Could not list the claims", self.output.read_text())
        self.assertIn("HTTP 502", self.log)

    def test_a_token_that_may_not_list_artifacts_warns_and_builds(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], deny=["/actions/artifacts?"])

        self.assertIn("Add 'actions: read'", self.log)
        self.assertTrue(self._builds())

    def test_a_status_error_is_waited_out_and_fails_the_run_when_it_persists(self) -> None:
        # The first lookup elects run 200; its retry included, the next poll fails.
        self._wait(
            [_artifact(5, 200), _artifact(9, ME)],
            runs={"200": [6, "success"]},
            fail={"/actions/runs/200": [2, 4]},
            base_after=1,
        )
        self.assertFalse(self._builds())

        self._wait(
            [_artifact(5, 200), _artifact(9, ME)],
            fail={"/actions/runs/200": [2, 10**9]},
            expect=1,
            API_OUTAGE_SECONDS="0",
        )
        self.assertIn(
            "failure_reason=Could not read https://github.com/owner/repo/actions/runs/200, which is building",
            self.output.read_text(),
        )

    def test_a_claim_from_a_run_on_forked_code_is_ignored(self) -> None:
        self._wait([_artifact(5, 200, fork=True), _artifact(9, ME)])

        self.assertIn("No other run is building", self.log)


class BaseClaimWiringTests(unittest.TestCase):
    def _step(self, name: str) -> str:
        steps = (ROOT / "action.yml").read_text(encoding="utf-8").split("\n    - name: ")
        return next(s for s in steps if s.startswith(name))

    def test_only_a_run_that_would_store_the_base_claims_it(self) -> None:
        claim = self._step("Claim the base analysis")
        self.assertIn("steps.guard.outputs.is_fork != 'true'", claim)
        self.assertIn("steps.fetch_base.outputs.artifact_id == ''", claim)
        self.assertIn("continue-on-error: true", claim)
        fetch = self._step("Fetch the stored analysis of the merge base")
        for clause in ("inputs.fresh_analysis != 'true'", "steps.guard.outputs.mode == 'review'"):
            self.assertIn(clause, fetch)

    def test_a_base_a_waiter_took_is_the_one_the_review_names(self) -> None:
        self.assertIn("steps.review_baseline.outputs.artifact_id", self._step("Build review artifact"))

    def test_a_stored_base_core_changed_is_never_named(self) -> None:
        # Resaved, regrouped or replayed, it is no longer what the review compared
        # against: the review names the copy it stored, or carries the base inline.
        build = self._step("Build review artifact")
        self.assertIn(
            "BASE_ARTIFACT_ID: ${{ steps.publish_base.outputs.artifact-id || "
            "(steps.review_baseline.outputs.current == 'true' && ",
            build,
        )
        self.assertIn(
            "INLINE_BASE: ${{ steps.publish_base.outputs.artifact-id == '' && "
            "(steps.review_baseline.outputs.current != 'true' || ",
            build,
        )

    def test_the_wait_is_bounded_by_the_builders_job_not_an_input(self) -> None:
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertNotIn("base_wait_minutes", action)
        self.assertNotIn("BASE_WAIT", action)


if __name__ == "__main__":
    unittest.main()
