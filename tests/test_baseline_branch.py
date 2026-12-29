"""codeboarding_analysis_location: codeboarding_branch saves the analysis to an orphan branch, and reviews read
their base from it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_action_state import ENGINE_STUB, run_steps
from test_action_sync import write_core

ROOT = Path(__file__).resolve().parent.parent
DELIVER = ROOT / "scripts" / "action" / "deliver-sync.sh"
# The webview reads the latest diagram from this branch, so the name is part of the contract.
BRANCH = "codeboarding/baseline"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class BaselineBranchDeliveryTests(unittest.TestCase):
    """deliver-sync.sh against a real local remote."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.remote = self.root / "owner" / "repo.git"
        self.remote.mkdir(parents=True)
        git(self.remote, "init", "-q", "--bare", "-b", "main")
        self.checkout = self.root / "checkout"
        git(self.root, "clone", "-q", str(self.remote), str(self.checkout))
        (self.checkout / "app.py").write_text("print('hi')\n", encoding="utf-8")
        self._push_code("initial")
        self.analysis = self.root / "analysis"
        self.analysis.mkdir()
        self._analysis("first")
        self.core = self.root / "core"
        write_core(self.core)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _push_code(self, message: str) -> str:
        (self.checkout / f"{message}.py").write_text("pass\n", encoding="utf-8")
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-q", "-m", message)
        git(self.checkout, "push", "-q", "origin", "HEAD:main")
        return git(self.checkout, "rev-parse", "HEAD")

    def _analysis(self, content: str) -> None:
        for name in ("analysis.json", "fingerprint.json", "static_analysis.pkl"):
            (self.analysis / name).write_text(f"{content} {name}\n", encoding="utf-8")

    def _deliver(self, expect_ok: bool = True, **extra: str) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
        output = self.root / "github-output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            [str(DELIVER)],
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(self.core),
                "ACTION_PATH": str(ROOT),
                "ANALYSIS_DIR": str(self.analysis),
                "CHECKOUT_DIR": str(self.checkout),
                "GITHUB_OUTPUT": str(output),
                "RUNNER_TEMP": str(self.root),
                "GITHUB_SERVER_URL": str(self.root),
                "GITHUB_TOKEN": "unused",
                "GH_HOST": "github.com",
                "REPOSITORY": "owner/repo",
                "SYNCED_BRANCH": "main",
                "BASELINE_BRANCH": BRANCH,
                **extra,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        if expect_ok:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if "=" in line)
        return result, values

    def _branch_log(self) -> list[str]:
        return git(self.remote, "log", "--format=%H %P", BRANCH).splitlines()

    def test_the_first_sync_creates_an_orphan_branch_with_its_provenance(self) -> None:
        main_before = git(self.remote, "rev-parse", "main")

        _result, values = self._deliver()

        (only,) = self._branch_log()
        self.assertEqual(only.split(), [git(self.remote, "rev-parse", BRANCH)], "the branch must have no parent")
        self.assertEqual(values["committed"], "true")
        files = set(git(self.remote, "ls-tree", "-r", "--name-only", BRANCH).splitlines())
        self.assertEqual(
            files,
            {
                ".codeboarding/analysis.json",
                ".codeboarding/fingerprint.json",
                ".codeboarding/static_analysis.pkl",
            },
        )
        message = git(self.remote, "log", "-1", "--format=%B", BRANCH)
        self.assertEqual(
            message,
            f"chore(codeboarding): diagram of main @{main_before[:7]}\n\n"
            f"CodeBoarding-Source: {main_before}\nCodeBoarding-Branch: main",
        )
        # The synced branch is never written when the baseline has a branch of its own.
        self.assertEqual(git(self.remote, "rev-parse", "main"), main_before)

    def test_the_next_sync_appends_a_fast_forward_commit(self) -> None:
        self._deliver()
        first = git(self.remote, "rev-parse", BRANCH)
        new_main = self._push_code("feature")
        self._analysis("second")

        _result, values = self._deliver()

        log = self._branch_log()
        self.assertEqual(len(log), 2)
        self.assertEqual(log[0].split()[1:], [first])
        message = git(self.remote, "log", "-1", "--format=%B", BRANCH)
        self.assertIn(f"CodeBoarding-Source: {new_main}", message)
        self.assertIn("CodeBoarding-Branch: main", message, "the branch it keeps the analysis of")

    def _ledger(self, name: str, findings: list | None = None) -> dict[str, str]:
        """The findings history step's hand-over: a ledger file, the blob it started from and that
        list's updatedAt."""
        path = self.root / f"findings-{name}.json"
        ledger = {"schema": 2, "repo": "owner/repo", "run": name, "updatedAt": name, "findings": findings or []}
        path.write_text(json.dumps(ledger), encoding="utf-8")
        held = subprocess.run(
            ["git", "rev-parse", "-q", "--verify", f"{BRANCH}:.codeboarding/findings.json"],
            cwd=self.remote,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        base_at = json.loads(git(self.remote, "cat-file", "blob", held))["updatedAt"] if held else ""
        return {"FINDINGS_FILE": str(path), "FINDINGS_BASE": held, "FINDINGS_BASE_AT": base_at}

    def _findings(self, ref: str = BRANCH) -> str | None:
        shown = subprocess.run(
            ["git", "show", f"{ref}:.codeboarding/findings.json"], cwd=self.remote, capture_output=True, text=True
        )
        return json.loads(shown.stdout)["run"] if shown.returncode == 0 else None

    def test_in_place_commits_findings_with_analysis_and_keeps_them_without_an_update(self) -> None:
        before = git(self.remote, "rev-parse", "main")
        self._deliver(BASELINE_BRANCH="", **self._ledger("first"))
        self.assertEqual(git(self.remote, "rev-parse", "main^"), before)
        self.assertEqual(self._findings("main"), "first")
        self.assertEqual(git(self.remote, "show", "main:.codeboarding/analysis.json"), "first analysis.json")
        self._analysis("second")
        self._deliver(BASELINE_BRANCH="")
        self.assertEqual(self._findings("main"), "first")
        self.assertEqual(git(self.remote, "show", "main:.codeboarding/analysis.json"), "second analysis.json")

    def test_the_findings_are_saved_in_the_same_commit_as_the_analysis(self) -> None:
        self._deliver(**self._ledger("first"))
        (only,) = self._branch_log()
        self.assertEqual(self._findings(), "first")
        self.assertEqual(git(self.remote, "show", f"{BRANCH}:.codeboarding/analysis.json"), "first analysis.json")

        self._push_code("feature")
        self._analysis("second")
        self._deliver(**self._ledger("second"))

        log = self._branch_log()
        self.assertEqual(len(log), 2)
        self.assertEqual(log[0].split()[1:], [only.split()[0]], "a fast-forward on the last baseline")
        self.assertEqual((self._findings(), self._findings(f"{BRANCH}~1")), ("second", "first"))
        self.assertEqual(git(self.remote, "show", f"{BRANCH}:.codeboarding/analysis.json"), "second analysis.json")

    def test_a_sync_without_an_update_keeps_the_last_findings(self) -> None:
        # The update failed, timed out or is off: the analysis is saved, the list stays.
        self._deliver(**self._ledger("first"))
        self._push_code("feature")
        self._analysis("second")

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "true")
        self.assertEqual(len(self._branch_log()), 2)
        self.assertEqual(self._findings(), "first")
        self.assertEqual(git(self.remote, "show", f"{BRANCH}:.codeboarding/analysis.json"), "second analysis.json")

    def test_a_ledger_made_from_an_older_history_never_replaces_a_newer_one(self) -> None:
        # Two syncs read the same history; the other saved its update first.
        self._deliver(**self._ledger("first"))
        stale = self._ledger("stale")
        self._push_code("other")
        self._analysis("other")
        self._deliver(**self._ledger("newer"))
        self._push_code("mine")
        self._analysis("mine")

        result, values = self._deliver(**stale)

        self.assertEqual(values["committed"], "true", "the analysis is still saved")
        self.assertEqual(self._findings(), "newer")
        self.assertIn("Another sync updated the findings history", result.stdout)

    def test_a_replayed_sync_adds_no_commit_and_no_duplicate(self) -> None:
        self._deliver(**self._ledger("first"))
        replay = self._ledger("first")
        self.assertEqual(
            replay["FINDINGS_BASE"], git(self.remote, "rev-parse", f"{BRANCH}:.codeboarding/findings.json")
        )

        _result, values = self._deliver(**replay)

        self.assertEqual(values["committed"], "false")
        self.assertEqual(len(self._branch_log()), 1)

    def _decide(self, finding: str, *, withdraw: bool = False) -> None:
        """What the webview does: a commit on the branch tip that saves a decision on one finding of
        findings.json and leaves the rest of the list, its updatedAt included, as it was."""
        other = self.root / f"decide-{finding}"
        git(self.root, "clone", "-q", "-b", BRANCH, str(self.remote), str(other))
        path = other / ".codeboarding" / "findings.json"
        ledger = json.loads(path.read_text(encoding="utf-8"))
        for f in ledger["findings"]:
            if f["id"] == finding and withdraw:
                del f["decision"]
            elif f["id"] == finding:
                f["decision"] = {"action": "discarded", "by": "ivan", "at": "2026-12-18T12:30:00Z"}
        path.write_text(json.dumps(ledger), encoding="utf-8")
        git(other, "commit", "-q", "-am", "Discard", "--trailer", "CodeBoarding-Source: keep")
        git(other, "push", "-q", "origin", f"HEAD:{BRANCH}")

    def _decisions(self) -> dict:
        ledger = json.loads(git(self.remote, "show", f"{BRANCH}:.codeboarding/findings.json"))
        return {f["id"]: f.get("decision", {}).get("by") for f in ledger["findings"]}

    def test_a_decision_saved_during_a_sync_is_kept_with_that_sync_s_list(self) -> None:
        self._deliver(**self._ledger("first", [{"id": "a"}]))
        # The sync reads the list, then the webview discards `a` before the sync delivers.
        update = self._ledger("second", [{"id": "a"}, {"id": "b"}])
        self._decide("a")
        self._push_code("feature")
        self._analysis("second")

        result, values = self._deliver(**update)

        self.assertEqual(values["committed"], "true")
        self.assertEqual(self._findings(), "second", "the sync's update is not dropped")
        self.assertEqual(self._decisions(), {"a": "ivan", "b": None}, "nor is the decision")
        self.assertIn("A decision was saved", result.stdout)

    def test_a_sync_does_not_reinstate_a_withdrawn_issue_claim(self) -> None:
        claimed = {"id": "a", "decision": {"action": "issue", "by": "ivan", "at": "2026-12-18T12:30:00Z"}}
        self._deliver(**self._ledger("first", [claimed]))
        update = self._ledger("second", [claimed, {"id": "b"}])
        self._decide("a", withdraw=True)
        self._push_code("feature")
        self._analysis("second")
        self._deliver(**update)
        self.assertEqual(self._decisions(), {"a": None, "b": None})

    def test_a_sync_that_keeps_no_history_keeps_the_decisions(self) -> None:
        # problem_history: 'false' or a missing permission hands over nothing.
        self._deliver(**self._ledger("first", [{"id": "a"}]))
        self._decide("a")
        self._push_code("feature")
        self._analysis("second")

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "true")
        self.assertEqual(self._decisions(), {"a": "ivan"})

    def test_a_rerun_on_the_same_commit_adds_nothing(self) -> None:
        self._deliver()

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "false")
        self.assertEqual(len(self._branch_log()), 1)

    def test_a_push_refused_by_a_branch_rule_says_how_to_fix_it(self) -> None:
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\nwhile read old new ref; do\n"
            f'  [ "$ref" != refs/heads/{BRANCH} ] || {{ echo "GH013: Repository rule violations found"; exit 1; }}\n'
            "done\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        result, values = self._deliver(expect_ok=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"GitHub refused the push to {BRANCH}", result.stderr)
        self.assertIn("bypass actor", result.stderr)
        # The sync summary repeats it, so it says why without opening the log.
        self.assertIn("a ruleset or branch protection covers it", values["failure_reason"])
        self.assertIn("COMMIT_STRATEGY.md#the-baseline-branch", values["failure_reason"])

    def _check(self, synced: str) -> subprocess.CompletedProcess:
        (self.root / "check-output").write_text("", encoding="utf-8")
        return subprocess.run(
            [str(ROOT / "scripts" / "action" / "check-analysis-branch.sh")],
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_OUTPUT": str(self.root / "check-output"),
                "RUNNER_TEMP": str(self.root),
                "GITHUB_SERVER_URL": str(self.root),
                "GIT_TOKEN": "unused",
                "REPOSITORY": "owner/repo",
                "BASELINE_BRANCH": BRANCH,
                "SYNCED_BRANCH": synced,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_check_before_the_install_lets_the_first_and_the_same_branch_through(self) -> None:
        self.assertEqual(self._check("main").returncode, 0, "no analysis branch yet: the first sync creates it")
        self._deliver()
        result = self._check("main")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_the_check_before_the_install_refuses_a_branch_that_blocks_creating_it(self) -> None:
        # Otherwise the full analysis runs and the push fails, blaming a branch rule.
        git(self.checkout, "push", "-q", "origin", "main:refs/heads/codeboarding")

        result = self._check("main")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has a branch named codeboarding, so git cannot create codeboarding/baseline", result.stderr)

    def test_the_check_before_the_install_refuses_a_code_branch_with_the_name(self) -> None:
        git(self.checkout, "push", "-q", "origin", f"main:refs/heads/{BRANCH}")

        result = self._check("main")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{BRANCH} already exists and is not a CodeBoarding analysis branch", result.stderr)
        reason = (self.root / "check-output").read_text(encoding="utf-8")
        self.assertIn(f"failure_reason={BRANCH} already exists", reason, "for the job summary")

    def test_a_deleted_branch_is_recreated_as_a_new_orphan(self) -> None:
        self._deliver()
        git(self.remote, "branch", "-D", BRANCH)
        self._push_code("later")

        self._deliver()

        (only,) = self._branch_log()
        self.assertEqual(len(only.split()), 1, "a recreated branch starts a new history")

    def test_an_old_analysis_left_on_the_synced_branch_is_pointed_out(self) -> None:
        # The synced branch is never written from here, so its old copy can only be pointed out.
        board = self.checkout / ".codeboarding"
        board.mkdir()
        (board / "analysis.json").write_text("{}\n", encoding="utf-8")
        self._push_code("committed-baseline")

        result, values = self._deliver()

        self.assertEqual(values["committed"], "true")
        self.assertIn("main still has an old analysis in .codeboarding/", result.stdout)
        self.assertIn("keeping .codeboarding/.codeboardingignore", result.stdout)

    def test_an_existing_branch_that_is_not_a_baseline_branch_is_never_written(self) -> None:
        # A code branch that happens to have the analysis branch's name: building on it would
        # leave it holding nothing but .codeboarding/.
        git(self.checkout, "push", "-q", "origin", f"main:refs/heads/{BRANCH}")
        before = git(self.remote, "rev-parse", BRANCH)

        result, values = self._deliver(expect_ok=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{BRANCH} already exists and is not a CodeBoarding baseline branch", result.stderr)
        self.assertIn("codeboarding_analysis_location: in_place", result.stderr)
        self.assertEqual(git(self.remote, "rev-parse", BRANCH), before)
        self.assertEqual(values.get("committed", "false"), "false")

    def _push_elsewhere(self) -> None:
        other = self.root / "other"
        git(self.root, "clone", "-q", str(self.remote), str(other))
        (other / "x.py").write_text("pass\n", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "x")
        git(other, "push", "-q", "origin", "HEAD:main")

    def test_a_synced_branch_that_moved_during_analysis_still_saves_it(self) -> None:
        # A branch that merges faster than sync runs would otherwise never be saved.
        self._deliver()
        analyzed = self._push_code("feature")
        self._push_elsewhere()
        self._analysis("second")

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "true")
        self.assertIn(f"CodeBoarding-Source: {analyzed}", git(self.remote, "log", "-1", "--format=%B", BRANCH))

    def test_an_older_analysis_never_replaces_a_newer_one(self) -> None:
        first = git(self.checkout, "rev-parse", "HEAD")
        self._push_code("feature")
        self._deliver()
        before = git(self.remote, "rev-parse", BRANCH)
        git(self.checkout, "checkout", "-q", first)
        self._analysis("older")

        result, values = self._deliver()

        self.assertEqual(values["committed"], "false")
        self.assertIn("already holds the analysis of a newer commit", result.stdout)
        self.assertEqual(git(self.remote, "rev-parse", BRANCH), before)


class BaselineBranchReadTests(unittest.TestCase):
    """Reviews and sync read the branch: commits c0..c4 on main, branch entries for c1 and c3."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        work = self.root / "work"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        self.shas = []
        for index in range(5):
            (work / f"f{index}.py").write_text("pass\n", encoding="utf-8")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", f"c{index}")
            self.shas.append(git(work, "rev-parse", "HEAD"))
        git(work, "checkout", "-q", "--orphan", BRANCH)
        git(work, "rm", "-rq", "--cached", ".")
        for path in work.glob("f*.py"):
            path.unlink()
        board = work / ".codeboarding"
        board.mkdir()
        for source in (self.shas[1], self.shas[3]):
            (board / "analysis.json").write_text(
                json.dumps({"id": source, "metadata": {"depth_cap": 2}}), encoding="utf-8"
            )
            (board / "static_analysis.pkl").write_text("pickle", encoding="utf-8")
            if source == self.shas[3]:
                # Written by an older action version; the entry for shas[1] has none.
                (board / "source.json").write_text(json.dumps({"schema": 1, "source_sha": source}), encoding="utf-8")
            git(work, "add", "-A")
            git(
                work,
                "commit",
                "-q",
                "-m",
                f"chore(codeboarding): diagram of main @{source[:7]}",
                "-m",
                f"CodeBoarding-Source: {source}\nCodeBoarding-Branch: main",
            )
        git(work, "checkout", "-q", "main")
        bare = self.root / "origin.git"
        git(self.root, "clone", "-q", "--bare", str(work), str(bare))
        git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(bare, "config", "uploadpack.allowFilter", "true")
        self.checkout = self.root / "checkout"
        git(self.root, "clone", "-q", "--depth=1", "--branch", "main", f"file://{bare}", str(self.checkout))

        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        (self.bin_dir / "codeboarding").write_text(ENGINE_STUB, encoding="utf-8")
        (self.bin_dir / "codeboarding").chmod(0o755)
        self.engine_log = self.root / "engine.log"
        self.engine_log.write_text("", encoding="utf-8")
        self.runner = self.root / "runner"
        self.runner.mkdir()
        self.output = self.root / "github-output"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _analyze(self, expect_ok: bool = True, **extra: str) -> dict[str, str]:
        code, self.log, values = run_steps(
            {
                "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(self.runner),
                "CB_ENGINE_LOG": str(self.engine_log),
                "ACTION_PATH": str(ROOT),
                "GITHUB_RUN_ID": "1",
                "CHECKOUT_DIR": str(self.checkout),
                "REVIEW_BASE_REPO": "origin",
                "REPOSITORY": "origin",
                "GITHUB_SERVER_URL": f"file://{self.root}",
                "PR_NUMBER": "42",
                "BASE_REF": "main",
                "SYNCED_BRANCH": "main",
                "BASELINE_BRANCH": BRANCH,
                "BASELINE_RETRY_DELAY": "0",
                "BASE_DIR": str(self.root / "state" / "base"),
                "STAGE_DIR": str(self.root / "state" / "out"),
                "DEPTH_CAP": "2",
                **extra,
            },
            self.output,
        )
        self.assertEqual(code == 0, expect_ok, self.log)
        return values

    def _outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if "=" in line)

    def _seeds(self) -> list[str | None]:
        """What each engine call continued from: the id of the analysis it was given."""
        return [json.loads(line)["seed"] for line in self.engine_log.read_text().splitlines()]

    def test_a_branch_entry_for_the_merge_base_is_reused(self) -> None:
        values = self._analyze(REVIEW_BASE_SHA=self.shas[3])

        self.assertEqual(self._seeds(), [self.shas[3], "base analysis"])
        self.assertIn(f"Starting from the analysis of {self.shas[3][:7]} saved on {BRANCH}.", self.log)
        self.assertFalse(Path(values["base_analysis_path"]).with_name("source.json").exists())

    def test_an_entry_without_source_json_is_restored(self) -> None:
        values = self._analyze(REVIEW_BASE_SHA=self.shas[1])

        self.assertEqual(self._seeds()[0], self.shas[1])
        self.assertIn(f"Starting from the analysis of {self.shas[1][:7]} saved on {BRANCH}.", self.log)
        self.assertFalse(Path(values["base_analysis_path"]).with_name("source.json").exists())

    def test_a_branch_that_cannot_be_read_fails_and_the_review_comment_says_why(self) -> None:
        # A token without access looks like this too: it must not read as a missing branch.
        self._analyze(False, REVIEW_BASE_SHA=self.shas[4], GITHUB_SERVER_URL=f"file://{self.root}/missing")

        self.assertIn(f"Could not read {BRANCH}", self._outputs().get("failure_reason", ""))
        self.assertEqual(self._seeds(), [])

    def test_a_single_failed_lookup_is_retried(self) -> None:
        real_git = shutil.which("git")
        marker = self.root / "blipped"
        wrapper = self.bin_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'for a in "$@"; do [ "$a" = ls-remote ] && [ ! -e {marker} ] && touch {marker} && exit 128; done\n'
            f'exec {real_git} "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        self._analyze(REVIEW_BASE_SHA=self.shas[3])

        self.assertTrue(marker.exists(), "the first lookup failed")
        self.assertEqual(self._seeds()[0], self.shas[3], "the retry found the entry")

    def test_without_an_entry_for_the_merge_base_the_nearest_one_is_caught_up(self) -> None:
        self._analyze(REVIEW_BASE_SHA=self.shas[4])

        self.assertEqual(self._seeds()[0], self.shas[3], "one file away, against three for the older entry")
        self.assertIn(f"{self.shas[3][:7]}, 1 file(s) away from {self.shas[4][:7]}", self.log)

    def test_without_the_branch_the_base_is_built_from_scratch(self) -> None:
        self._analyze(REVIEW_BASE_SHA=self.shas[4], BASELINE_BRANCH="codeboarding/none")

        self.assertIn("codeboarding/none does not exist yet", self.log)
        self.assertEqual(self._seeds(), [None, "base analysis"])

    def test_a_code_branch_named_as_the_analysis_branch_is_said_and_skipped(self) -> None:
        # A code branch read as the analysis branch, as a review into another branch could.
        self._analyze(REVIEW_BASE_SHA=self.shas[4], BASELINE_BRANCH="main")

        self.assertIn("main is not a CodeBoarding analysis branch", self.log)
        self.assertEqual(self._seeds(), [None, "base analysis"])

    def test_the_branch_outranks_a_baseline_committed_at_the_merge_base(self) -> None:
        # One left behind after switching to the analysis branch is no longer updated.
        board = self.checkout / ".codeboarding"
        board.mkdir()
        (board / "analysis.json").write_text(json.dumps({"id": "stale"}))
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-q", "-m", "stale baseline")
        merge_base = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "push", "-q", "origin", "HEAD:main")

        self._analyze(REVIEW_BASE_SHA=merge_base)

        self.assertIn(f"saved on {BRANCH}.", self.log)
        self.assertEqual(self._seeds()[0], self.shas[3])

    def test_sync_continues_from_the_branchs_newest_entry(self) -> None:
        self._analyze(ANALYSIS_KIND="sync")

        self.assertEqual(self._seeds(), [self.shas[3]])

    def test_sync_replaces_the_committed_state_with_the_branch_tip(self) -> None:
        # Switching from in_place: the checkout still holds the old committed baseline.
        # Only its user configuration may survive; generated files come from the tip.
        board = self.checkout / ".codeboarding"
        board.mkdir()
        (board / "analysis.json").write_text(json.dumps({"id": "old"}))
        (board / "static_analysis.pkl").write_text("old pickle")
        (board / "static_analysis.sha").write_text("stale\n")
        (board / ".codeboardingignore").write_text("docs/\n")

        values = self._analyze(ANALYSIS_KIND="sync")

        state = Path(values["analysis_dir"])
        call = json.loads(self.engine_log.read_text().splitlines()[0])
        self.assertEqual((call["seed"], call["static"]), (self.shas[3], "pickle"), "the tip's engine state")
        self.assertFalse((state / "static_analysis.sha").exists(), "a generated file from the old baseline")
        self.assertFalse((state / "source.json").exists())
        self.assertEqual((state / ".codeboardingignore").read_text(), "docs/\n")

    def test_sync_refuses_to_run_on_the_analysis_branch(self) -> None:
        # Committing an analysis onto it, code-branch style, would make it unreadable as one.
        analysis_checkout = self.root / "analysis-checkout"
        git(self.root, "clone", "-q", "--branch", BRANCH, f"file://{self.root}/origin.git", str(analysis_checkout))

        self._analyze(False, ANALYSIS_KIND="sync", CHECKOUT_DIR=str(analysis_checkout))

        self.assertIn("This run is on a CodeBoarding analysis branch", self.log)
        self.assertIn("This run is on a CodeBoarding analysis branch", self._outputs().get("failure_reason", ""))
        self.assertEqual(self._seeds(), [])

    def test_sync_without_the_branch_analyzes_from_scratch(self) -> None:
        self._analyze(ANALYSIS_KIND="sync", BASELINE_BRANCH="codeboarding/none")

        self.assertEqual(self._seeds(), [None])


class BaselineBranchGuardTests(unittest.TestCase):
    def _guard(self, **extra: str) -> tuple[subprocess.CompletedProcess, str]:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "github-output"
            output.write_text("", encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "scripts" / "action" / "resolve-github-event.sh")],
                env={
                    "PATH": os.environ["PATH"],
                    "GITHUB_OUTPUT": str(output),
                    "MODE": "sync",
                    "EVENT": "push",
                    "REF_NAME": "main",
                    "REF_TYPE": "branch",
                    "HEAD_AUTHOR_EMAIL": "dev@example.com",
                    "ANALYSIS_LOCATION": "codeboarding_branch",
                    "REPOSITORY": "owner/repo",
                    "DEFAULT_BRANCH": "main",
                    **extra,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            return result, output.read_text(encoding="utf-8")

    def test_sync_saves_to_the_analysis_branch_by_default(self) -> None:
        result, values = self._guard()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("synced_branch=main\n", values)
        self.assertIn(f"analysis_branch={BRANCH}\n", values)

    def test_sync_from_any_branch_but_the_default_fails_before_the_install(self) -> None:
        # A manual run or a second push branch would otherwise make another branch's
        # analysis the latest diagram.
        result, values = self._guard(REF_NAME="feature-x")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("default branch, main, and this run is on feature-x", result.stdout)
        self.assertIn("failure_reason=Sync keeps the analysis of the default branch", values)

    def test_a_renamed_default_branch_keeps_syncing(self) -> None:
        # Entries are keyed by commit, so a master -> main rename just continues.
        result, values = self._guard(REF_NAME="trunk", DEFAULT_BRANCH="trunk")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"analysis_branch={BRANCH}\n", values)

    def test_in_place_syncs_any_branch(self) -> None:
        result, values = self._guard(REF_NAME="dev", ANALYSIS_LOCATION="in_place")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("synced_branch=dev\n", values)

    def test_in_place_commits_the_analysis_to_the_code_branch_in_both_modes(self) -> None:
        with tempfile.TemporaryDirectory() as bin_dir:
            gh = Path(bin_dir) / "gh"
            gh.write_text("#!/bin/sh\nprintf 'base-sha\\t0\\n'\n", encoding="utf-8")
            gh.chmod(0o755)
            review = {
                "EVENT": "pull_request",
                "EVENT_PR_NUMBER": "42",
                "PULL_BASE_SHA": "base-sha",
                "PULL_HEAD_SHA": "head-sha",
                "PULL_BASE_REPO": "owner/repo",
                "PULL_HEAD_REPO": "owner/repo",
                "PULL_BASE_REF": "develop",
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
            }
            for mode, extra in (("sync", {}), ("review", review)):
                with self.subTest(mode=mode):
                    result, values = self._guard(MODE=mode, ANALYSIS_LOCATION="in_place", **extra)
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertIn("analysis_branch=\n", values, result.stdout)
            result, values = self._guard(MODE="review", **review)
            self.assertIn(f"analysis_branch={BRANCH}\n", values, "a review reads the analysis branch")


if __name__ == "__main__":
    unittest.main()
