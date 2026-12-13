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
                "ENGINE_VERSION": "0.14.5",
                "CFG_HASH": "cfg",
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
        self.assertEqual(values["baseline_sha"], "", "nothing is written on main to publish under")
        files = set(git(self.remote, "ls-tree", "-r", "--name-only", BRANCH).splitlines())
        self.assertEqual(
            files,
            {
                ".codeboarding/analysis.json",
                ".codeboarding/fingerprint.json",
                ".codeboarding/static_analysis.pkl",
                ".codeboarding/source.json",
            },
        )
        source = json.loads(git(self.remote, "show", f"{BRANCH}:.codeboarding/source.json"))
        self.assertEqual(source["schema"], 1)
        self.assertEqual(source["synced_branch"], "main")
        self.assertEqual(source["source_sha"], main_before)
        self.assertEqual(source["engine_version"], "0.14.5")
        self.assertEqual(source["config"], "cfg")
        self.assertRegex(source["generated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        message = git(self.remote, "log", "-1", "--format=%B", BRANCH)
        self.assertEqual(
            message,
            f"chore(codeboarding): diagram of main @{main_before[:7]}\n\n"
            f"CodeBoarding-Source: {main_before}\nCodeBoarding-Branch: main\nCodeBoarding-Config: cfg",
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

    def test_a_rerun_on_the_same_commit_adds_nothing(self) -> None:
        self._deliver()

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "false")
        self.assertEqual(len(self._branch_log()), 1)

    def test_the_interface_this_run_read_is_in_its_baseline_commit_and_a_rerun_adds_nothing(self) -> None:
        # remote_features.py sync writes it beside the analysis directory, never in it.
        interface = '{"schema": 1, "extractor": "2026.12.2", "sha": "s",  "entries": []}'
        (self.analysis.parent / "interface.json").write_text(interface, encoding="utf-8")

        self._deliver()
        _result, values = self._deliver()

        self.assertEqual(git(self.remote, "show", f"{BRANCH}:.codeboarding/interface.json"), interface)
        self.assertEqual(values["committed"], "false")
        self.assertEqual(len(self._branch_log()), 1)

    def test_a_changed_interface_on_the_same_commit_is_committed_whatever_names_it_lists(self) -> None:
        # One line: a line filter on "timestamp" would hide any change to it.
        interface = self.analysis.parent / "interface.json"
        interface.write_text('{"extractor": "1", "entries": [{"meta": {"names": ["timestamp"]}}]}', encoding="utf-8")
        self._deliver()
        interface.write_text('{"extractor": "2", "entries": [{"meta": {"names": ["timestamp"]}}]}', encoding="utf-8")

        _result, values = self._deliver()

        self.assertEqual(values["committed"], "true")
        self.assertIn('"extractor": "2"', git(self.remote, "show", f"{BRANCH}:.codeboarding/interface.json"))

    def test_a_run_without_an_interface_commits_none(self) -> None:
        self._deliver()

        files = git(self.remote, "ls-tree", "-r", "--name-only", BRANCH).splitlines()
        self.assertNotIn(".codeboarding/interface.json", files)

    def test_the_error_document_a_failed_read_saved_replaces_the_last_interface(self) -> None:
        # remote_features.py sync saves it in place of the interface: never an older commit's interface.
        interface = self.analysis.parent / "interface.json"
        interface.write_text('{"sha": "first", "entries": []}', encoding="utf-8")
        self._deliver()
        sha = self._push_code("feature")
        self._analysis("second")
        failed = {"repo": "owner/repo", "sha": sha, "error": "over_budget", "detail": "the service answered 422"}
        interface.write_text(json.dumps(failed), encoding="utf-8")

        _result, values = self._deliver(INTERFACE="failed")

        self.assertEqual((values["committed"], values["files_written"]), ("true", "3"), "the engine wrote three")
        self.assertEqual(json.loads(git(self.remote, "show", f"{BRANCH}:.codeboarding/interface.json")), failed)

    def test_a_step_that_stopped_before_saving_anything_commits_an_error_document(self) -> None:
        # INTERFACE=failed with no file: the step crashed. The branch says so rather than keep the last one.
        interface = self.analysis.parent / "interface.json"
        interface.write_text('{"sha": "first", "entries": []}', encoding="utf-8")
        self._deliver()
        interface.unlink()
        sha = self._push_code("feature")
        self._analysis("second")

        result, values = self._deliver(INTERFACE="failed")

        self.assertEqual((values["committed"], values["files_written"]), ("true", "3"), "the engine wrote three")
        self.assertIn("second", git(self.remote, "show", f"{BRANCH}:.codeboarding/analysis.json"))
        detail = "the interface step stopped before storing a result"
        self.assertEqual(
            git(self.remote, "show", f"{BRANCH}:.codeboarding/interface.json"),
            json.dumps({"repo": "owner/repo", "sha": sha, "error": "request_failed", "detail": detail}),
            "remote_features.py's error document, byte for byte",
        )
        line = f"::notice::Interface of {sha[:7]} failed, storing its error document: request_failed: {detail}"
        self.assertIn(line, result.stdout)
        _result, values = self._deliver(INTERFACE="failed")
        self.assertEqual(values["committed"], "false", "a rerun with the same error document adds nothing")

    def test_a_later_run_that_did_not_ask_for_the_interface_drops_it(self) -> None:
        # Turning the interface off (source off, no service URL, the step skipped) is no outage: nothing stale
        # stays behind.
        interface = self.analysis.parent / "interface.json"
        interface.write_text('{"sha": "first", "entries": []}', encoding="utf-8")
        self._deliver(INTERFACE="read")
        interface.unlink()
        self._push_code("feature")
        self._analysis("second")

        _result, values = self._deliver(INTERFACE="off")

        self.assertEqual((values["committed"], values["files_written"]), ("true", "3"))
        files = git(self.remote, "ls-tree", "-r", "--name-only", BRANCH).splitlines()
        self.assertNotIn(".codeboarding/interface.json", files)

    def test_in_place_never_commits_the_interface_to_the_code_branch(self) -> None:
        # Its sha would change on every push, and in_place would commit to the code branch every time.
        (self.analysis.parent / "interface.json").write_text("{}", encoding="utf-8")

        self._deliver(BASELINE_BRANCH="")

        files = git(self.remote, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertIn(".codeboarding/analysis.json", files)
        self.assertNotIn(".codeboarding/interface.json", files)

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
        self.assertIn(f"GitHub refused the push to {BRANCH}", result.stdout)
        self.assertIn("bypass actor", result.stdout)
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
        self.assertIn("has a branch named codeboarding, so git cannot create codeboarding/baseline", result.stdout)

    def test_the_check_before_the_install_refuses_a_code_branch_with_the_name(self) -> None:
        git(self.checkout, "push", "-q", "origin", f"main:refs/heads/{BRANCH}")

        result = self._check("main")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{BRANCH} already exists and is not a CodeBoarding analysis branch", result.stdout)
        reason = (self.root / "check-output").read_text(encoding="utf-8")
        self.assertIn(f"failure_reason={BRANCH} already exists", reason, "for the job summary")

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

    def test_a_deleted_branch_is_recreated_as_a_new_orphan(self) -> None:
        self._deliver()
        git(self.remote, "branch", "-D", BRANCH)
        self._push_code("later")

        self._deliver()

        (only,) = self._branch_log()
        self.assertEqual(len(only.split()), 1, "a recreated branch starts a new history")

    def test_an_existing_branch_that_is_not_a_baseline_branch_is_never_written(self) -> None:
        # A code branch that happens to have the analysis branch's name: building on it would
        # leave it holding nothing but .codeboarding/.
        git(self.checkout, "push", "-q", "origin", f"main:refs/heads/{BRANCH}")
        before = git(self.remote, "rev-parse", BRANCH)

        result, values = self._deliver(expect_ok=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{BRANCH} already exists and is not a CodeBoarding baseline branch", result.stdout)
        self.assertIn("codeboarding_analysis_location: in_place", result.stdout)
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
    """Reviews and sync read the branch: commits c0..c4 on main, branch entries for c1 and c3
    made under configuration `cfg`."""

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
                json.dumps({"metadata": {"depth_cap": 2}, "components": [source]}), encoding="utf-8"
            )
            (board / "static_analysis.pkl").write_text("pickle", encoding="utf-8")
            (board / "source.json").write_text(json.dumps({"schema": 1, "source_sha": source}), encoding="utf-8")
            git(work, "add", "-A")
            git(
                work,
                "commit",
                "-q",
                "-m",
                f"chore(codeboarding): diagram of main @{source[:7]}",
                "-m",
                f"CodeBoarding-Source: {source}\nCodeBoarding-Config: cfg",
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
                "REVIEW_HEAD_SHA": "head-sha",
                "REVIEW_BASE_REPO": "origin",
                "REPOSITORY": "origin",
                "GITHUB_SERVER_URL": f"file://{self.root}",
                "PR_NUMBER": "42",
                "ENGINE_VERSION": "0.14.5",
                "CFG_HASH": "cfg",
                "BASELINE_BRANCH": BRANCH,
                "BASELINE_RETRY_DELAY": "0",
                "BASE_DIR": str(self.root / "state" / "base"),
                "WARMSTART_DIR": str(self.root / "state" / "warmstart"),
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

    def _modes(self) -> list[str]:
        return [json.loads(line)["mode"] for line in self.engine_log.read_text().splitlines()]

    def _base_modes(self) -> list[str]:
        calls = [json.loads(line) for line in self.engine_log.read_text().splitlines()]
        return [c["mode"] for c in calls if c["run_id"].endswith("-base")]

    def test_a_branch_entry_for_the_merge_base_is_reused(self) -> None:
        values = self._analyze(REVIEW_BASE_SHA=self.shas[3])

        self.assertEqual(self._base_modes(), [], "only the head is analyzed")
        self.assertEqual(self._modes(), ["incremental"])
        base = json.loads(Path(values["base_analysis_path"]).read_text())
        self.assertEqual(base["components"], [self.shas[3]])
        self.assertFalse(Path(values["base_analysis_path"]).with_name("source.json").exists())
        # No artifact holds it yet, so it is published under the merge base's name.
        self.assertEqual(values["publish_base"], "true")

    def test_a_branch_that_cannot_be_read_fails_and_the_review_comment_says_why(self) -> None:
        # A token without access looks like this too: it must not read as a missing branch.
        self._analyze(False, REVIEW_BASE_SHA=self.shas[4], GITHUB_SERVER_URL=f"file://{self.root}/missing")

        self.assertIn(f"Could not read {BRANCH}", self._outputs().get("failure_reason", ""))
        self.assertEqual(self._modes(), [])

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
        self.assertEqual(self._base_modes(), [], "the retry found the entry")

    def test_the_nearest_branch_entry_below_the_merge_base_is_caught_up(self) -> None:
        self._analyze(REVIEW_BASE_SHA=self.shas[4])

        self.assertIn(f"Starting from the analysis of {self.shas[3][:7]} saved on {BRANCH}.", self.log)
        self.assertEqual(self._base_modes(), ["incremental"])
        self.assertEqual(self._modes(), ["incremental", "incremental"])

    def test_an_entry_made_under_another_configuration_is_never_reused(self) -> None:
        # Another engine version or model: reusing it as is would diff an old
        # configuration's base against a new head.
        self._analyze(REVIEW_BASE_SHA=self.shas[3], CFG_HASH="othercfg")

        self.assertEqual(self._modes(), ["full", "incremental"])

    def test_without_a_configuration_hash_no_entry_is_trusted(self) -> None:
        self._analyze(REVIEW_BASE_SHA=self.shas[3], CFG_HASH="")

        self.assertEqual(self._base_modes(), ["full"])

    def test_without_the_branch_the_base_is_a_full_analysis(self) -> None:
        self._analyze(REVIEW_BASE_SHA=self.shas[4], BASELINE_BRANCH="codeboarding/none")

        self.assertIn("codeboarding/none does not exist yet", self.log)
        self.assertEqual(self._modes(), ["full", "incremental"])

    def test_a_branch_that_cannot_be_read_fails_instead_of_analyzing_from_scratch(self) -> None:
        # A token without access looks like this too: it must not read as a missing branch.
        self._analyze(False, REVIEW_BASE_SHA=self.shas[4], GITHUB_SERVER_URL=f"file://{self.root}/missing")

        self.assertIn(f"Could not read {BRANCH}", self.log)
        self.assertEqual(self._modes(), [])

    def test_a_code_branch_named_as_the_analysis_branch_is_said_and_skipped(self) -> None:
        # A code branch read as the analysis branch, as a review into another branch could.
        self._analyze(REVIEW_BASE_SHA=self.shas[4], BASELINE_BRANCH="main")

        self.assertIn("main is not a CodeBoarding analysis branch", self.log)
        self.assertEqual(self._modes(), ["full", "incremental"])

    def test_the_branch_outranks_a_baseline_committed_at_the_merge_base(self) -> None:
        # Its entries are pinned to this configuration; a committed baseline is not,
        # so one left behind after switching to the baseline branch must not win.
        board = self.checkout / ".codeboarding"
        board.mkdir()
        (board / "analysis.json").write_text(json.dumps({"metadata": {"depth_cap": 2}, "components": ["stale"]}))
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-q", "-m", "stale baseline")
        merge_base = git(self.checkout, "rev-parse", "HEAD")
        git(self.checkout, "push", "-q", "origin", "HEAD:main")

        values = self._analyze(REVIEW_BASE_SHA=merge_base)

        self.assertIn(f"saved on {BRANCH}.", self.log)
        base = json.loads(Path(values["base_analysis_path"]).read_text())
        self.assertNotEqual(base["components"], ["stale"])

    def test_sync_continues_from_the_branch_tip(self) -> None:
        values = self._analyze(ANALYSIS_KIND="sync")

        self.assertEqual(self._modes(), ["incremental"])
        # Named before delivery, so the analysis is published even when delivery fails.
        self.assertEqual(values["analyzed_sha"], git(self.checkout, "rev-parse", "HEAD"))

    def test_sync_replaces_the_committed_state_with_the_branch_tip(self) -> None:
        # Switching from push: the checkout still holds the old committed baseline.
        # Only its user configuration may survive; generated files come from the tip.
        board = self.checkout / ".codeboarding"
        board.mkdir()
        (board / "analysis.json").write_text(json.dumps({"metadata": {"depth_cap": 2}, "old": True}))
        (board / "static_analysis.pkl").write_text("old pickle")
        (board / "static_analysis.sha").write_text("stale\n")
        (board / ".codeboardingignore").write_text("docs/\n")

        values = self._analyze(ANALYSIS_KIND="sync")

        state = Path(values["analysis_dir"])
        self.assertEqual((state / "static_analysis.pkl").read_text(), "pickle", "the tip's engine state")
        self.assertFalse((state / "static_analysis.sha").exists(), "a generated file from the old baseline")
        self.assertFalse((state / "source.json").exists())
        self.assertEqual((state / ".codeboardingignore").read_text(), "docs/\n")

    def test_sync_does_not_continue_from_a_tip_made_under_another_configuration(self) -> None:
        self._analyze(ANALYSIS_KIND="sync", CFG_HASH="othercfg")

        self.assertEqual(self._modes(), ["full"])

    def test_sync_refuses_to_run_on_the_analysis_branch(self) -> None:
        # Committing an analysis onto it, code-branch style, would make it unreadable as one.
        analysis_checkout = self.root / "analysis-checkout"
        git(self.root, "clone", "-q", "--branch", BRANCH, f"file://{self.root}/origin.git", str(analysis_checkout))

        self._analyze(False, ANALYSIS_KIND="sync", CHECKOUT_DIR=str(analysis_checkout))

        self.assertIn("This run is on a CodeBoarding analysis branch", self.log)
        self.assertIn("This run is on a CodeBoarding analysis branch", self._outputs().get("failure_reason", ""))
        self.assertEqual(self._modes(), [])

    def test_sync_continues_from_the_analysis_the_head_commit_removed(self) -> None:
        # The commit that moves a repository to the analysis branch deletes .codeboarding/.
        work = self.root / "move"
        git(self.root, "clone", "-q", f"file://{self.root}/origin.git", str(work))
        (work / ".codeboarding").mkdir()
        (work / ".codeboarding" / "analysis.json").write_text(json.dumps({"metadata": {"depth_cap": 2}}))
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "committed analysis")
        git(work, "rm", "-rq", ".codeboarding")
        git(work, "commit", "-q", "-m", "move to the analysis branch")
        git(work, "push", "-q", "origin", "HEAD:main")
        shutil.rmtree(self.checkout)
        git(
            self.root,
            "clone",
            "-q",
            "--depth=1",
            "--branch",
            "main",
            f"file://{self.root}/origin.git",
            str(self.checkout),
        )

        self._analyze(ANALYSIS_KIND="sync", BASELINE_BRANCH="codeboarding/none")

        self.assertEqual(self._modes(), ["incremental"])
        self.assertRegex(self.log, r"Starting from the analysis committed on \w{7}, which \w{7} removed")

    def test_sync_without_the_branch_analyzes_from_scratch(self) -> None:
        self._analyze(
            ANALYSIS_KIND="sync",
            BASELINE_BRANCH="codeboarding/none",
        )

        self.assertEqual(self._modes(), ["full"])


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
