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
\"\"\"gh stand-in: claims, an analysis that appears after some lookups, and runs that end.\"\"\"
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
if any(part in path for part in config.get("fail", [])):
    sys.exit(1)
# Lookups of one name count together, whatever their paging.
key = url.path + "?" + parse_qs(url.query).get("name", [""])[0]
counts[key] = counts.get(key, 0) + 1
json.dump(counts, open(counts_path, "w"))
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
    # A run or a job, by id.
    run = url.path.rsplit("/", 1)[-1]
    ends_after = config["runs"].get(run)
    done = ends_after is not None and counts[key] > ends_after
    body = {"id": int(run), "status": "completed" if done else "in_progress"}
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
        self.gh_log.write_text("", encoding="utf-8")
        self.output = self.root / "github-output"
        self.output.write_text("", encoding="utf-8")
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
        **extra: str,
    ):
        config = {
            "claims": claims,
            "runs": runs or {},
            "base": _artifact(7, 200, BASE),
            "zip": str(self.bundle),
            "zips": zips or {},
        }
        if base_after is not None:
            config["base_after"] = base_after
        config["fail"] = json.loads(extra.pop("FAIL", "[]"))
        self.config.write_text(json.dumps(config), encoding="utf-8")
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
                "PROGRESS_SECONDS": "1",
                "BASE_WAIT_SECONDS": "5",
                **extra,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.log = result.stdout + result.stderr
        return result

    def _builds(self) -> bool:
        return not (self.dest / "analysis.json").exists()

    def test_the_lowest_claim_builds_and_later_ones_wait(self) -> None:
        self._wait([_artifact(9, 200), _artifact(5, ME)], runs={})

        self.assertIn("No other run is building", self.log)
        self.assertTrue(self._builds())
        self.assertNotIn("/actions/runs/", self.gh_log.read_text(), "nobody below it to ask about")

    def test_a_waiting_run_takes_the_analysis_once_it_is_stored(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], base_after=2)

        self.assertFalse(self._builds())
        self.assertIn("artifact_id=7", self.output.read_text())
        self.assertIn(f"Waiting for run 200 (https://github.com/owner/repo/actions/runs/200) to store {BASE}", self.log)

    def test_when_the_builder_ends_without_it_the_next_claimant_builds(self) -> None:
        # Run 300 ended before this run looked; run 200 ends while it waits.
        self._wait([_artifact(3, 300), _artifact(5, 200), _artifact(9, ME)], runs={"300": 0, "200": 2})

        self.assertIn("Run 200 ended without storing", self.log)
        self.assertIn("No other run is building", self.log)
        self.assertTrue(self._builds())

    def test_a_claim_ends_with_its_job_while_the_rest_of_its_workflow_runs(self) -> None:
        claim = self.root / "claim.zip"
        with zipfile.ZipFile(claim, "w") as archive:
            archive.writestr("claim.json", json.dumps({"run_id": "200", "job_id": "2001"}))

        self._wait([_artifact(5, 200), _artifact(9, ME)], runs={"2001": 0}, zips={"5": str(claim)})

        self.assertIn("/actions/jobs/2001", self.gh_log.read_text())
        self.assertNotIn("/actions/runs/200", self.gh_log.read_text(), "run 200 is still going")
        self.assertIn("No other run is building", self.log)
        self.assertTrue(self._builds())

    def test_a_claimant_behind_a_live_one_keeps_waiting_when_an_earlier_one_ends(self) -> None:
        self._wait([_artifact(3, 300), _artifact(5, 200), _artifact(9, ME)], runs={"300": 0}, base_after=3)

        self.assertFalse(self._builds())

    def test_a_run_without_a_claim_of_its_own_waits_for_a_live_one(self) -> None:
        """Sync never claims: it waits for a review building the same commit."""
        self._wait([_artifact(5, 200)], base_after=2)

        self.assertFalse(self._builds())

    def test_waiting_stops_at_the_cap(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], BASE_WAIT_SECONDS="2")

        self.assertIn("Waited 30 minutes for run 200", self.log)
        self.assertTrue(self._builds())

    def test_any_api_failure_means_building(self) -> None:
        for failing in ("/actions/runs/", "name=codeboarding-building-"):
            with self.subTest(failing=failing):
                self._wait([_artifact(5, 200), _artifact(9, ME)], FAIL=json.dumps([failing]))
                self.assertIn("::warning::Could not", self.log)
                self.assertTrue(self._builds())

    def test_a_claim_from_a_run_on_forked_code_is_ignored(self) -> None:
        self._wait([_artifact(5, 200, fork=True), _artifact(9, ME)])

        self.assertIn("No other run is building", self.log)

    def test_zero_minutes_never_waits(self) -> None:
        self._wait([_artifact(5, 200), _artifact(9, ME)], BASE_WAIT_MINUTES="0")

        self.assertEqual(self.gh_log.read_text(), "")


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

    def test_the_wait_is_bounded_by_an_input(self) -> None:
        inputs = (ROOT / "action.yml").read_text(encoding="utf-8").split("\nruns:")[0]
        self.assertIn("  base_wait_minutes:", inputs)
        for step in ("Generate review baseline", "Generate sync baseline"):
            self.assertIn("BASE_WAIT_MINUTES: ${{ inputs.base_wait_minutes }}", self._step(step))


if __name__ == "__main__":
    unittest.main()
