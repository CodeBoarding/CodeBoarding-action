"""Tests for the analysis store: the names, the lookups by role and what each run stores."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts" / "action"
NAMES = SCRIPTS / "resolve-cache-keys.sh"
STAGE = SCRIPTS / "stage-analysis.sh"
# The analysis steps of each mode, in the order action.yml runs them: each script, the
# state directory it leaves for its stage step, the kind it is staged as, and the name
# it is stored under. A head is staged only when its analysis finished.
STEPS = {
    "review": (
        (SCRIPTS / "review-generate-baseline.sh", "codeboarding-review/base-state", "base", "BASE_NAME"),
        (SCRIPTS / "review-analyze-head.sh", "codeboarding-review/head-state", "head", "HEAD_NAME"),
    ),
    "sync": ((SCRIPTS / "sync-generate-baseline.sh", "codeboarding-sync/analysis", "base", "BASE_NAME"),),
}


def read_outputs(output: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


def run_steps(env: dict[str, str], output: Path) -> tuple[int, str, dict[str, str]]:
    """Runs one mode's analysis steps as action.yml does, each seeing the outputs before it,
    and after each its stage step, as action.yml does even when the analysis failed.

    Returns the first failing exit code (or 0), everything the steps logged, and their
    outputs; a stage step's store_name is <kind>_store_name.
    """
    env = dict(env)
    mode = env.pop("ANALYSIS_KIND", "review")
    values: dict[str, str] = {}
    log = ""
    for script, state, kind, name in STEPS[mode]:
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            [str(script)],
            env={**env, "GITHUB_OUTPUT": str(output), "BASE_ANALYSIS_PATH": values.get("base_analysis_path", "")},
            capture_output=True,
            text=True,
            check=False,
        )
        log += result.stdout + result.stderr
        step = read_outputs(output)
        values.update(step)
        ok = result.returncode == 0
        if "STAGE_DIR" in env and (ok or kind == "base"):
            staged = output.with_name(output.name + "-stage")
            staged.write_text("", encoding="utf-8")
            stage = {
                "STATE_DIR": f"{env['RUNNER_TEMP']}/{state}",
                "KIND": kind,
                "NAME": env.get(name, ""),
                "OK": "true" if ok else "false",
                "CURRENT": step.get("current", ""),
                "GITHUB_OUTPUT": str(staged),
            }
            subprocess.run([str(STAGE)], env={**env, **stage}, check=True)
            values.update({f"{kind}_{key}": value for key, value in read_outputs(staged).items()})
        if not ok:
            return result.returncode, log, values
    return 0, log, values


ENGINE_STUB = '''#!/usr/bin/env python3
"""CodeBoarding CLI stand-in: records what each call was given, and continues from it."""
import json, os, sys

argv = sys.argv[1:]
output = argv[argv.index("--output-dir") + 1]
os.makedirs(output, exist_ok=True)
analysis = os.path.join(output, "analysis.json")
static = os.path.join(output, "static_analysis.pkl")
seed = json.load(open(analysis)) if os.path.isfile(analysis) else None
role = os.environ.get("CODEBOARDING_RUN_ID", "").rsplit("-", 1)[-1]
with open(os.environ["CB_ENGINE_LOG"], "a") as log:
    log.write(json.dumps({
        "mode": argv[0],
        "force": "--force" in argv,
        "checkout": argv[argv.index("--local") + 1],
        "depth": argv[argv.index("--depth-cap") + 1] if "--depth-cap" in argv else None,
        "run_id": os.environ.get("CODEBOARDING_RUN_ID", ""),
        "seed": seed and seed.get("id"),
        "static": open(static).read() if os.path.isfile(static) else None,
        "config": sorted(f for f in (".codeboardingignore", "health/health_config.json", "health/.healthignore")
                         if os.path.isfile(os.path.join(output, f))),
    }) + "\\n")
if role in os.environ.get("CB_REFUSE", "").split(","):
    sys.exit(2)  # refused before doing anything, as argparse refuses an unknown flag
with open(static, "w") as handle:
    handle.write(f"static of the {role}")
if role in os.environ.get("CB_FAIL", "").split(","):
    sys.exit(1)
reuse = "full" if seed is None else os.environ.get("CB_REUSE", "incremental")
if reuse != "unchanged":
    with open(analysis, "w") as handle:
        json.dump({"id": f"{role} analysis", "metadata": {"depth_cap": int(argv[argv.index("--depth-cap") + 1])}}, handle)
mode = "full" if reuse in ("full", "regrouped") else "incremental"
print(json.dumps({"requiresFullAnalysis": False, "analysis_path": analysis, "mode": mode, "reuse": reuse}))
'''

GH_STUB = '''#!/usr/bin/env python3
"""gh stand-in: an artifact store, the compare API and a progress comment, from a JSON config."""
import json, os, subprocess, sys
from urllib.parse import parse_qs, urlparse

argv = sys.argv[1:]
config = json.load(open(os.environ["CB_GH_CONFIG"]))
with open(os.environ["CB_GH_LOG"], "a") as log:
    log.write(f"token={os.environ.get('GH_TOKEN', '')} " + " ".join(argv) + "\\n")
path = next(a for a in argv if a.startswith("repos/"))
url = urlparse(path)
query = parse_qs(url.query)
if any(part in path for part in config.get("fail", [])):
    sys.exit("gh: Server Error (HTTP 502)")
if any(part in path for part in config.get("deny", [])):
    sys.exit("gh: Resource not accessible by integration (HTTP 403)")
if url.path.endswith("/zip"):
    sys.stdout.buffer.write(open(config["zips"][url.path.split("/")[-2]], "rb").read())
    sys.exit(0)
if url.path.endswith("/actions/artifacts"):
    artifacts = [a for a in config["artifacts"] if "name" not in query or a["name"] == query["name"][0]]
    page = int(query.get("page", ["1"])[0])
    body = {"artifacts": artifacts[(page - 1) * 100 : page * 100]}
elif "/compare/" in url.path:
    body = {"behind_by": config.get("behind", {}).get(url.path.split("/compare/")[1].split("...")[0], 0)}
elif url.path.endswith("/comments"):
    body = [{"id": 77, "body": "### CodeBoarding review <!-- Sticky Pull Request Commentcodeboarding-review -->"}]
else:
    body = {}
if "--jq" in argv:
    expr = argv[argv.index("--jq") + 1]
    sys.stdout.write(subprocess.run(["jq", "-r", expr], input=json.dumps(body), capture_output=True, text=True).stdout)
else:
    print(json.dumps(body))
'''


def digest(data: bytes) -> str:
    """analysis_digest in analysis-state.sh: sha256 of the file, first 16 hex characters."""
    return hashlib.sha256(data).hexdigest()[:16]


class StoreTestCase(unittest.TestCase):
    """A repository with a remote, a checkout of it, and an artifact store served by the gh stub."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        for name, body in (("codeboarding", ENGINE_STUB), ("gh", GH_STUB)):
            (self.bin_dir / name).write_text(body, encoding="utf-8")
            (self.bin_dir / name).chmod(0o755)
        self.engine_log = self.root / "engine.log"
        self.engine_log.write_text("", encoding="utf-8")
        self.gh_log = self.root / "gh.log"
        self.gh_log.write_text("", encoding="utf-8")
        self.gh = {"artifacts": [], "zips": {}, "behind": {}}
        self.output = self.root / "github-output"
        self.runner_temp = self.root / "runner"
        self.runner_temp.mkdir()
        self.stage_dir = self.root / "out"
        self.base_dir = self.root / "fetched-base"
        self.remote = self.root / "owner" / "repo.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        self.work = self.root / "work"
        self._git(self.root, "clone", "-q", str(self.remote), str(self.work))
        self.checkout = self.root / "checkout"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _git(self, where: Path, *args: str) -> str:
        identity = ["-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", "-C", str(where), *identity, *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        """Commits `files` on main, None deleting one, pushes it and returns its sha."""
        for name, content in files.items():
            path = self.work / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self._git(self.work, "add", "-A")
        self._git(self.work, "commit", "-q", "--allow-empty", "-m", "change")
        self._git(self.work, "push", "-q", "origin", "HEAD:main")
        return self._git(self.work, "rev-parse", "HEAD")

    def check_out(self, sha: str) -> None:
        if not self.checkout.exists():
            self._git(self.root, "clone", "-q", str(self.remote), str(self.checkout))
        self._git(self.checkout, "fetch", "-q", "origin")
        self._git(self.checkout, "checkout", "-q", "--detach", sha)

    def store(self, name: str, files: dict[str, str], *, fork: bool = False) -> None:
        """Adds an artifact holding `files` to the store, newest last."""
        artifact_id = str(len(self.gh["artifacts"]) + 1)
        archive = self.root / f"artifact-{artifact_id}.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            for member, content in files.items():
                zipped.writestr(member, content)
        self.gh["zips"][artifact_id] = str(archive)
        self.gh["artifacts"].append(
            {
                "id": int(artifact_id),
                "name": name,
                "expired": False,
                "created_at": f"2026-12-10T00:00:{int(artifact_id):02d}Z",
                "expires_at": "2027-01-10T00:00:00Z",
                "workflow_run": {"id": 9, "repository_id": 1, "head_repository_id": 2 if fork else 1},
            }
        )

    def env(self, **extra: str) -> dict[str, str]:
        config = self.root / "gh.json"
        config.write_text(json.dumps(self.gh), encoding="utf-8")
        return {
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(self.runner_temp),
            "CB_ENGINE_LOG": str(self.engine_log),
            "CB_GH_CONFIG": str(config),
            "CB_GH_LOG": str(self.gh_log),
            "ACTION_PATH": str(ROOT),
            "GITHUB_RUN_ID": "1",
            "CHECKOUT_DIR": str(self.checkout),
            "REPOSITORY": "owner/repo",
            "REVIEW_BASE_REPO": "owner/repo",
            "GITHUB_SERVER_URL": f"file://{self.root}",
            "GIT_TOKEN": "token",
            "STAGE_DIR": str(self.stage_dir),
            "BASE_DIR": str(self.base_dir),
            "CLAIM_SETTLE_SECONDS": "0",
            "API_RETRY_SECONDS": "0",
            **extra,
        }

    def names(self, **extra: str) -> dict[str, str]:
        output = self.root / "names-output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            [str(NAMES)],
            env={**self.env(STORE="true", **extra), "GITHUB_OUTPUT": str(output)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return read_outputs(output)

    def analyze(self, *, expect: int = 0, **extra: str) -> dict[str, str]:
        code, self.log, values = run_steps(self.env(**extra), self.output)
        self.assertEqual(code, expect, self.log)
        return values

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.engine_log.read_text(encoding="utf-8").splitlines()]

    def staged(self, kind: str) -> dict:
        return json.loads((self.stage_dir / kind / "metadata.json").read_text(encoding="utf-8"))


class NameTests(StoreTestCase):
    def test_a_sync_names_its_commit_and_the_tree_without_analysis_output(self) -> None:
        plain = self.commit({"app.py": "pass\n", ".codeboarding/.codeboardingignore": "build/\n"})
        analysed = self.commit({".codeboarding/analysis.json": "{}", ".codeboarding/health/health_report.json": "{}"})
        self.check_out(analysed)

        names = self.names()

        tree = self._git(self.work, "rev-parse", f"{plain}^{{tree}}")
        self.assertEqual(names["base_name"], f"codeboarding-base-{analysed}-{tree}")
        self.assertEqual(names["claim_name"], f"codeboarding-building-{analysed}")
        self.assertEqual(names["interface_base_name"], f"codeboarding-interface-{analysed}-{tree}")
        self.assertNotIn("head_name", names)
        self.assertNotIn("interface_head_name", names)

    def test_the_user_configuration_is_part_of_the_tree(self) -> None:
        first = self.commit({"app.py": "pass\n"})
        second = self.commit({".codeboarding/.codeboardingignore": "build/\n"})
        self.check_out(second)
        tree = self.names()["base_name"].rsplit("-", 1)[1]

        self.assertNotEqual(tree, self._git(self.work, "rev-parse", f"{first}^{{tree}}"))
        self.assertEqual(tree, self._git(self.work, "rev-parse", f"{second}^{{tree}}"))

    def test_a_review_names_its_merge_base_its_head_and_its_pointer(self) -> None:
        base = self.commit({"app.py": "pass\n"})
        head = self.commit({"feature.py": "pass\n"})
        self.check_out(head)

        names = self.names(MERGE_BASE_SHA=base, PR_NUMBER="7", IS_FORK="false")

        tree = lambda sha: self._git(self.work, "rev-parse", f"{sha}^{{tree}}")  # noqa: E731
        self.assertEqual(names["base_name"], f"codeboarding-base-{base}-{tree(base)}")
        self.assertEqual(names["head_name"], f"codeboarding-base-{head}-{tree(head)}")
        self.assertEqual(names["warmstart_name"], "codeboarding-warmstart-pr7")
        self.assertEqual(names["claim_name"], f"codeboarding-building-{base}")
        self.assertEqual(names["interface_base_name"], f"codeboarding-interface-{base}-{tree(base)}")
        self.assertEqual(names["interface_head_name"], f"codeboarding-interface-{head}-{tree(head)}")
        self.assertTrue((self.stage_dir / "claim" / "claim.json").is_file())

    def test_a_fork_gets_no_name_it_could_store_under(self) -> None:
        base = self.commit({"app.py": "pass\n"})
        self.check_out(self.commit({"feature.py": "pass\n"}))

        names = self.names(MERGE_BASE_SHA=base, PR_NUMBER="7", IS_FORK="true")

        self.assertIn("base_name", names, "a fork review still reads the stored base")
        self.assertIn("interface_base_name", names, "and its stored interface")
        self.assertNotIn("head_name", names)
        self.assertNotIn("interface_head_name", names)
        self.assertNotIn("warmstart_name", names)
        self.assertFalse((self.stage_dir / "claim").exists())

    def test_a_merge_base_whose_tree_cannot_be_read_gets_no_name(self) -> None:
        self.check_out(self.commit({"app.py": "pass\n"}))
        output = self.root / "names-output"
        output.write_text("", encoding="utf-8")
        env = self.env(STORE="true", MERGE_BASE_SHA="f" * 40, PR_NUMBER="7", IS_FORK="false")

        result = subprocess.run([str(NAMES)], env={**env, "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Could not read the tree of {'f' * 7}", result.stdout)
        self.assertEqual(output.read_text(encoding="utf-8"), "")

    def test_without_an_artifact_store_there_are_no_names(self) -> None:
        self.check_out(self.commit({"app.py": "pass\n"}))
        output = self.root / "names-output"
        output.write_text("", encoding="utf-8")
        subprocess.run([str(NAMES)], env={**self.env(STORE="false"), "GITHUB_OUTPUT": str(output)}, check=True)
        self.assertEqual(output.read_text(encoding="utf-8"), "")


class ReviewTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.base_sha = self.commit({"app.py": "pass\n"})
        self.head_sha = self.commit({"feature.py": "pass\n"})
        self.check_out(self.head_sha)
        self.names_ = self.names(MERGE_BASE_SHA=self.base_sha, PR_NUMBER="42", IS_FORK="false")
        self.stored_base = json.dumps({"id": "stored base"})

    def review(self, **extra: str) -> dict[str, str]:
        return self.analyze(
            REVIEW_BASE_SHA=self.base_sha,
            PR_NUMBER="42",
            BASE_REF="main",
            BASE_NAME=self.names_["base_name"],
            CLAIM_NAME=self.names_["claim_name"],
            HEAD_NAME=self.names_["head_name"],
            WARMSTART_NAME=self.names_["warmstart_name"],
            **extra,
        )

    def fetched_base(self) -> None:
        """What the fetch step leaves when the merge base's analysis is stored."""
        self.base_dir.mkdir()
        (self.base_dir / "analysis.json").write_text(self.stored_base, encoding="utf-8")
        (self.base_dir / "static_analysis.pkl").write_text("stored static", encoding="utf-8")
        (self.base_dir / "metadata.json").write_text('{"kind": "base"}', encoding="utf-8")

    def test_a_stored_base_is_brought_up_to_date_and_stored_again_only_when_it_changed(self) -> None:
        self.fetched_base()

        self.review(CB_REUSE="unchanged")

        base, head = self.calls()
        self.assertEqual((base["mode"], base["seed"], base["static"]), ("incremental", "stored base", "stored static"))
        self.assertEqual((head["mode"], head["seed"]), ("incremental", "stored base"))
        self.assertFalse((self.stage_dir / "base").exists(), "nothing new to store")

        self.review(CB_REUSE="resaved")
        self.assertEqual(self.staged("base")["commit"], self.base_sha)

    def test_a_stored_base_about_to_expire_is_stored_again(self) -> None:
        self.fetched_base()

        self.review(CB_REUSE="unchanged", RENEW_BASE="true")

        self.assertTrue((self.stage_dir / "base" / "analysis.json").is_file())

    def test_a_base_with_nothing_to_start_from_is_built_and_stored(self) -> None:
        values = self.review()

        base, head = self.calls()
        self.assertEqual(
            (base["mode"], base["force"], base["seed"], base["static"]), ("incremental", False, None, None)
        )
        self.assertEqual(head["seed"], "base analysis")
        self.assertEqual(Path(values["base_analysis_path"]).parent.name, "base-state")
        stored = self.staged("base")
        self.assertEqual(stored["kind"], "base", "the only kind the webview accepts as a base graph")
        self.assertEqual((stored["commit"], stored["tree"]), tuple(self.names_["base_name"].split("-")[2:4]))
        self.assertEqual((stored["updated_from"], stored["base_digest"], stored["pr_number"]), ("", "", ""))

    def test_a_failed_runs_static_analysis_seeds_the_next_build_from_scratch(self) -> None:
        self.store(f"{self.names_['base_name']}-partial", {"static_analysis.pkl": "kept static"})

        self.review()

        self.assertEqual(self.calls()[0]["static"], "kept static")
        self.assertIn("reusing the static analysis a failed run kept", self.log)

    def test_a_failed_run_stores_only_its_static_analysis(self) -> None:
        self.fetched_base()
        # The seed's caches, for another commit, and what a killed write leaves.
        (self.base_dir / "incremental_cache.json").write_text("{}", encoding="utf-8")
        (self.base_dir / "static_analysis.pkl.tmp").write_text("half a pickle", encoding="utf-8")

        values = self.review(expect=1, CB_FAIL="base")

        self.assertEqual(values["base_store_name"], f"{self.names_['base_name']}-partial")
        partial = self.stage_dir / "base"
        self.assertEqual((partial / "static_analysis.pkl").read_text(encoding="utf-8"), "static of the base")
        self.assertEqual(
            sorted(path.name for path in partial.rglob("*") if path.is_file()),
            ["metadata.json", "static_analysis.pkl"],
        )

    def test_an_api_error_fails_the_run_instead_of_building_from_scratch(self) -> None:
        self.gh["fail"] = ["/actions/artifacts?"]

        values = self.review(expect=1)

        self.assertEqual(self.calls(), [], "no paid analysis")
        self.assertIn("Could not list the stored analyses in owner/repo", values["failure_reason"])

    def test_a_token_that_may_not_list_artifacts_analyzes_from_scratch_with_a_warning(self) -> None:
        self.gh["deny"] = ["/actions/artifacts?"]

        self.review()

        self.assertIn("Add 'actions: read'", self.log)
        self.assertEqual(self.calls()[0]["seed"], None)

    def test_github_token_wins_over_a_token_the_workflow_exports(self) -> None:
        self.review(GH_TOKEN="exported")

        calls = self.gh_log.read_text(encoding="utf-8")
        self.assertIn("token=token api", calls)
        self.assertNotIn("token=exported", calls)

    def test_a_failed_head_stores_nothing(self) -> None:
        # No run builds a head from scratch, so its static analysis alone is never read.
        self.fetched_base()

        values = self.review(expect=1, CB_FAIL="head")

        self.assertFalse((self.stage_dir / "head").exists())
        self.assertNotIn("head_store_name", values)
        self.assertEqual(values["base_store_name"], self.names_["base_name"], "the base it built is kept")

    def test_a_stored_base_is_renewed_only_near_its_expiry(self) -> None:
        # It expires on 10 January 2027; a review artifact names it for 14 days.
        self.store(self.names_["base_name"], {"analysis.json": self.stored_base})
        output = self.root / "fetch-output"
        for within, renew in (("1", "false"), ("400", "true")):
            with self.subTest(within=within):
                output.write_text("", encoding="utf-8")
                env = self.env(
                    ARTIFACT_NAME=self.names_["base_name"], DEST=str(self.base_dir), RENEW_WITHIN_DAYS=within
                )
                subprocess.run([str(SCRIPTS / "fetch-state.sh")], env={**env, "GITHUB_OUTPUT": str(output)}, check=True)
                self.assertEqual(read_outputs(output), {"renew": renew, "artifact_id": "1"})

    def test_a_core_that_never_ran_stores_no_partial(self) -> None:
        # The static analysis there is the seed's, not one of this commit.
        self.fetched_base()

        values = self.review(expect=1, CB_REFUSE="base")

        self.assertFalse((self.stage_dir / "base").exists())
        self.assertNotIn("base_store_name", values)

    def test_scratch_files_are_not_stored(self) -> None:
        self.fetched_base()
        (self.base_dir / "logs").mkdir()
        (self.base_dir / "logs" / "run.log").write_text("noise", encoding="utf-8")
        (self.base_dir / "static_analysis.lock").write_text("", encoding="utf-8")

        self.review()

        self.assertFalse((self.stage_dir / "base" / "logs").exists())
        self.assertFalse((self.stage_dir / "base" / "static_analysis.lock").exists())

    def head_analysis(self, base_digest: str) -> dict[str, str]:
        return {
            "analysis.json": json.dumps({"id": "stored head"}),
            "metadata.json": json.dumps(
                {"kind": "base", "commit": "c" * 40, "tree": "d" * 40, "base_digest": base_digest}
            ),
        }

    def test_the_head_continues_this_pull_requests_analysis_of_the_same_base(self) -> None:
        self.fetched_base()
        self.store(self.names_["head_name"], self.head_analysis(digest(self.stored_base.encode())))

        values = self.review(CB_REUSE="unchanged")

        self.assertEqual(self.calls()[1]["seed"], "stored head")
        self.assertEqual(values["seed_source"], "pr-chain")
        self.assertFalse((self.stage_dir / "head").exists(), "the stored head analysis is still current")

    def test_a_head_grown_from_another_base_starts_again_from_this_one(self) -> None:
        self.fetched_base()
        self.store(self.names_["head_name"], self.head_analysis("another base"))

        values = self.review()

        self.assertEqual(self.calls()[1]["seed"], "base analysis")
        self.assertEqual(values["seed_source"], "base")

    def test_the_pointer_names_the_pull_requests_newest_head_analysis(self) -> None:
        self.fetched_base()
        stored = self.head_analysis(digest(self.stored_base.encode()))
        self.store(f"codeboarding-base-{'c' * 40}-{'d' * 40}", stored)
        self.store(self.names_["warmstart_name"], {"metadata.json": stored["metadata.json"]})

        values = self.review(CB_REUSE="unchanged")

        self.assertEqual(self.calls()[1]["seed"], "stored head")
        self.assertEqual(values["seed_source"], "pr-chain")

    def test_the_pointer_and_its_guide_arrive_even_when_this_head_is_stored(self) -> None:
        self.fetched_base()
        self.store(self.names_["head_name"], self.head_analysis(digest(self.stored_base.encode())))
        guide = json.dumps({"version": 3, "headSha": "e" * 40})
        self.store(self.names_["warmstart_name"], {"metadata.json": "{}", "review_guide.json": guide})

        values = self.review(CB_REUSE="unchanged")

        self.assertEqual(values["seed_source"], "pr-chain")
        pointer = self.runner_temp / "codeboarding-review" / "head-pointer" / "review_guide.json"
        self.assertEqual(pointer.read_text(encoding="utf-8"), guide)

    def test_a_stored_head_says_which_base_graph_it_grew_from(self) -> None:
        self.fetched_base()

        self.review(CB_REUSE="resaved")

        head = self.staged("head")
        base_graph = (self.runner_temp / "codeboarding-review" / "base-state" / "analysis.json").read_bytes()
        self.assertEqual(head["kind"], "base")
        self.assertEqual((head["commit"], head["tree"]), tuple(self.names_["head_name"].split("-")[2:4]))
        self.assertEqual(head["base_digest"], digest(base_graph))
        self.assertEqual(head["updated_from"], digest(base_graph), "the head grew from the base")
        self.assertEqual(head["pr_number"], "42")

    def test_fresh_analysis_reuses_nothing_but_the_head_still_grows_from_its_base(self) -> None:
        self.fetched_base()
        self.store(self.names_["head_name"], self.head_analysis(digest(self.stored_base.encode())))
        self.store(f"{self.names_['base_name']}-partial", {"static_analysis.pkl": "kept static"})
        self.store(self.names_["warmstart_name"], {"metadata.json": "{}", "warnings.json": "saved review"})

        self.review(FRESH_ANALYSIS="true")

        base, head = self.calls()
        self.assertEqual((base["mode"], base["force"], base["seed"], base["static"]), ("full", True, None, None))
        self.assertEqual((head["mode"], head["force"], head["seed"]), ("incremental", False, "base analysis"))
        pointer = self.runner_temp / "codeboarding-review" / "head-pointer"
        self.assertEqual((pointer / "warnings.json").read_text(), "saved review")
        self.assertTrue((self.stage_dir / "base" / "analysis.json").is_file(), "a fresh analysis is stored as usual")

    def test_every_core_call_gets_the_depth_and_is_tagged_with_its_run(self) -> None:
        self.review(DEPTH_CAP="3", GITHUB_RUN_ATTEMPT="2")

        self.assertEqual(
            [(c["depth"], c["run_id"]) for c in self.calls()], [("3", "gh-1-2-base"), ("3", "gh-1-2-head")]
        )

    def test_building_the_base_from_scratch_rewrites_the_progress_comment(self) -> None:
        self.review(PROGRESS_HEADER="codeboarding-review")

        calls = self.gh_log.read_text(encoding="utf-8")
        self.assertEqual(calls.count("api -X PATCH repos/owner/repo/issues/comments/77"), 2, calls)
        self.assertIn(f"Building the diagram of `main` @{self.base_sha[:7]} from scratch", calls)

    def test_a_stored_base_leaves_the_progress_comment_alone(self) -> None:
        self.fetched_base()

        self.review(PROGRESS_HEADER="codeboarding-review")

        self.assertNotIn("PATCH", self.gh_log.read_text(encoding="utf-8"))

    def test_invalid_depth_fails_before_analysis(self) -> None:
        result = subprocess.run(
            [str(STEPS["review"][0][0])],
            env={"PATH": os.environ["PATH"], "DEPTH_CAP": "-1"},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("depth_cap must be a positive integer", result.stdout + result.stderr)


# git-lfs as a GitHub-hosted runner has it, filtering every checkout, for a private
# repository: the token goes only to fetch, so a download is refused.
LFS_STUB = """#!/bin/sh
echo "$1 skip=${GIT_LFS_SKIP_SMUDGE:-}" >> "$CB_LFS_LOG"
if [ "$1" = smudge ] && [ "${GIT_LFS_SKIP_SMUDGE:-}" != 1 ]; then
  echo "Error downloading object: Smudge error: missing protocol credentials" >&2
  exit 2
fi
exec cat
"""

POINTER = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 12\n"


class LfsTests(StoreTestCase):
    # The stub, configured on the checkout, is the only LFS filter: a machine's own
    # git-lfs, which GitHub's runners configure for every repository, would filter the
    # fixture's commits too and refuse to push a pointer with no object behind it.
    NO_MACHINE_CONFIG = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def setUp(self) -> None:
        patch = unittest.mock.patch.dict(os.environ, self.NO_MACHINE_CONFIG)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()

    def env(self, **extra: str) -> dict[str, str]:
        return {**super().env(**extra), **self.NO_MACHINE_CONFIG}

    def test_a_merge_base_with_lfs_files_is_checked_out_without_downloading_them(self) -> None:
        base = self.commit(
            {
                ".gitattributes": "*.bin filter=lfs diff=lfs merge=lfs -text\n",
                "model.bin": POINTER,
                "app.py": "pass\n",
            }
        )
        head = self.commit({"feature.py": "pass\n"})
        self.check_out(head)
        (self.bin_dir / "git-lfs").write_text(LFS_STUB, encoding="utf-8")
        (self.bin_dir / "git-lfs").chmod(0o755)
        for key, value in (("smudge", "git-lfs smudge -- %f"), ("clean", "git-lfs clean -- %f"), ("required", "true")):
            self._git(self.checkout, "config", f"filter.lfs.{key}", value)
        lfs_log = self.root / "lfs.log"
        names = self.names(MERGE_BASE_SHA=base, PR_NUMBER="42", IS_FORK="false")

        self.analyze(
            REVIEW_BASE_SHA=base,
            PR_NUMBER="42",
            BASE_REF="main",
            BASE_NAME=names["base_name"],
            CLAIM_NAME=names["claim_name"],
            HEAD_NAME=names["head_name"],
            WARMSTART_NAME=names["warmstart_name"],
            CB_LFS_LOG=str(lfs_log),
        )

        smudges = [line for line in lfs_log.read_text(encoding="utf-8").splitlines() if line.startswith("smudge")]
        self.assertTrue(smudges, "the merge base's checkout ran the LFS filter")
        self.assertEqual(set(smudges), {"smudge skip=1"})
        checkout = Path(self.calls()[0]["checkout"])
        self.assertEqual(
            (checkout / "model.bin").read_text(encoding="utf-8"), POINTER, "the pointer, as the head has it"
        )


class NearestTests(StoreTestCase):
    """A review base without a stored analysis of its own starts from the base branch's
    stored analysis fewest files away from it, older or newer."""

    def setUp(self) -> None:
        super().setUp()
        self.older = self.commit({"a.py": "pass\n"})
        self.commit({"b.py": "pass\n"})
        self.merge_base = self.commit({"c.py": "pass\n"})
        self.newer = self.commit({"d.py": "pass\n"})
        self.check_out(self.commit({"feature.py": "pass\n"}))

    def stored(self, sha: str, *, fork: bool = False, pr_number: str = "") -> None:
        tree = self._git(self.work, "rev-parse", f"{sha}^{{tree}}")
        self.store(
            f"codeboarding-base-{sha}-{tree}",
            {
                "analysis.json": json.dumps({"id": sha}),
                "metadata.json": json.dumps({"kind": "base", "pr_number": pr_number}),
            },
            fork=fork,
        )

    def review(self) -> None:
        names = self.names(MERGE_BASE_SHA=self.merge_base, PR_NUMBER="42", IS_FORK="false")
        self.analyze(
            REVIEW_BASE_SHA=self.merge_base,
            PR_NUMBER="42",
            BASE_REF="main",
            BASE_NAME=names["base_name"],
            CLAIM_NAME=names["claim_name"],
        )

    def test_the_nearest_stored_analysis_wins_older_or_newer(self) -> None:
        self.stored(self.older)
        self.stored(self.newer)

        self.review()

        self.assertEqual(self.calls()[0]["seed"], self.newer, "one file away, against two")
        self.assertIn(f"{self.newer[:7]}, 1 file(s) away", self.log)

    def test_a_stored_analysis_off_the_base_branch_is_passed_over(self) -> None:
        self.stored(self.older)
        self.stored(self.newer)
        self.gh["behind"][self.newer] = 1

        self.review()

        self.assertEqual(self.calls()[0]["seed"], self.older)

    def test_a_pull_requests_head_is_never_taken_for_the_branchs_own(self) -> None:
        # Its merge commit can be on the branch while the head itself holds work it never took.
        self.stored(self.older)
        self.stored(self.newer, pr_number="9")

        self.review()

        self.assertEqual(self.calls()[0]["seed"], self.older)

    def test_an_analysis_stored_by_a_run_on_forked_code_is_never_read(self) -> None:
        self.stored(self.older)
        self.stored(self.newer, fork=True)

        self.review()

        self.assertEqual(self.calls()[0]["seed"], self.older)


class SyncTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.latest = json.dumps({"id": "committed analysis"})
        self.sha = self.commit({"app.py": "pass\n", ".codeboarding/analysis.json": self.latest})
        self.check_out(self.sha)
        self.names_ = self.names()

    def sync(self, **extra: str) -> dict[str, str]:
        return self.analyze(
            ANALYSIS_KIND="sync",
            SYNCED_BRANCH="main",
            BASE_NAME=self.names_["base_name"],
            CLAIM_NAME=self.names_["claim_name"],
            **extra,
        )

    def stored_here(self, metadata: dict) -> None:
        """This commit's stored analysis, labelled with `metadata`."""
        self.store(
            self.names_["base_name"],
            {"analysis.json": json.dumps({"id": "stored"}), "metadata.json": json.dumps(metadata)},
        )

    def test_the_stored_analysis_of_the_commit_is_stored_again_only_when_it_changed(self) -> None:
        # A sync whose delivery failed: it grew from the branch's latest analysis.
        self.stored_here({"updated_from": digest(self.latest.encode())})

        values = self.sync(CB_REUSE="unchanged")

        self.assertEqual(self.calls()[0]["seed"], "stored")
        self.assertEqual((values["analysis_mode"], values["reuse"]), ("incremental", "unchanged"))
        self.assertNotIn("base_store_name", values)

    def test_the_stored_analysis_of_the_commit_off_the_latest_lineage_is_passed_over(self) -> None:
        # A pull request's head that a fast-forward made this commit, grown from another base.
        self.stored_here({"base_digest": "another base", "updated_from": "another base"})

        values = self.sync(CB_REUSE="unchanged")

        self.assertEqual(self.calls()[0]["seed"], "committed analysis")
        self.assertEqual(values["base_store_name"], self.names_["base_name"])

    def test_without_a_latest_analysis_the_stored_analysis_of_the_commit_is_taken(self) -> None:
        self.check_out(self.commit({".codeboarding/analysis.json": None}))
        self.names_ = self.names()
        self.stored_here({"base_digest": "another base"})

        self.sync()

        self.assertEqual(self.calls()[0]["seed"], "stored")

    def test_fresh_analysis_keeps_the_user_configuration(self) -> None:
        self.check_out(
            self.commit({".codeboarding/health/health_config.json": "{}", ".codeboarding/.codeboardingignore": "x/\n"})
        )
        self.names_ = self.names()

        self.sync(FRESH_ANALYSIS="true")

        call = self.calls()[0]
        self.assertEqual((call["mode"], call["seed"]), ("full", None))
        self.assertEqual(call["config"], [".codeboardingignore", "health/health_config.json"])

    def test_a_squash_merged_head_grown_from_the_latest_analysis_is_reused(self) -> None:
        tree = self.names_["base_name"].rsplit("-", 1)[1]
        for commit, label, base_digest in (("a", "pr head", digest(self.latest.encode())), ("b", "elsewhere", "x")):
            self.store(
                f"codeboarding-base-{commit * 40}-{tree}",
                {"analysis.json": json.dumps({"id": label}), "metadata.json": json.dumps({"base_digest": base_digest})},
            )

        values = self.sync()

        self.assertEqual(self.calls()[0]["seed"], "pr head")
        self.assertEqual(self.staged("base")["updated_from"], digest(json.dumps({"id": "pr head"}).encode()))
        self.assertEqual(values["base_store_name"], self.names_["base_name"])

    def test_the_branchs_latest_analysis_is_the_seed_otherwise(self) -> None:
        self.sync()

        self.assertEqual(self.calls()[0]["seed"], "committed analysis")

    def test_with_no_analysis_of_the_branch_a_failed_runs_static_analysis_seeds_it(self) -> None:
        self.check_out(self.commit({".codeboarding/analysis.json": None}))
        self.names_ = self.names()
        self.store(f"{self.names_['base_name']}-partial", {"static_analysis.pkl": "kept static"})

        self.sync()

        self.assertEqual((self.calls()[0]["seed"], self.calls()[0]["static"]), (None, "kept static"))


class InterfaceFetchTests(StoreTestCase):
    """fetch-state.sh with OPTIONAL=true, as the interface reads its store: never a failure, and quiet on a miss."""

    def fetch(self, name: str) -> subprocess.CompletedProcess:
        env = self.env(ARTIFACT_NAME=name, DEST=str(self.root / "stored"), OPTIONAL="true", GITHUB_OUTPUT="")
        return subprocess.run([str(SCRIPTS / "fetch-state.sh")], env=env, capture_output=True, text=True, check=False)

    def test_a_stored_interface_is_fetched(self) -> None:
        self.store("codeboarding-interface-b", {"interface.json": "final", "metadata.json": "{}"})

        result = self.fetch("codeboarding-interface-b")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "stored" / "interface.json").read_text(), "final")

    def test_a_miss_says_nothing(self) -> None:
        self.store("codeboarding-interface-h", {"interface.json": "head final"})

        result = self.fetch("codeboarding-interface-b")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "stored").exists())
        self.assertNotIn("::", result.stdout + result.stderr)

    def test_an_api_error_is_one_plain_line_and_no_failure(self) -> None:
        self.gh["fail"] = ["actions/artifacts"]

        result = self.fetch("codeboarding-interface-b")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "Going on without codeboarding-interface-b: Could not list the stored analyses in owner/repo.",
            result.stdout,
        )
        self.assertNotIn("::error::", result.stdout + result.stderr)


class InterfaceWiringTests(unittest.TestCase):
    def _steps(self) -> list[str]:
        return (ROOT / "action.yml").read_text(encoding="utf-8").split("\n    - name: ")

    def _step(self, name: str) -> str:
        return next(s for s in self._steps() if s.startswith(f"{name}\n"))

    def _condition(self, name: str) -> str:
        return next(line for line in self._step(name).splitlines() if line.strip().startswith("if:"))

    def test_sync_reads_the_interface_after_storing_the_analysis_and_before_delivery(self) -> None:
        # in_place commits interface.json beside analysis.json too, on GitHub Enterprise Server as on GitHub.com.
        names = [s.split("\n", 1)[0] for s in self._steps()]
        order = ["Store the analysis", "Read the interface", "Store the interface", "Deliver baseline"]
        self.assertEqual([names.index(name) for name in order], sorted(names.index(name) for name in order))
        condition = self._condition("Read the interface")
        self.assertIn("inputs.review_guide_url != ''", condition)
        self.assertNotIn("analysis_branch", condition)
        self.assertNotIn("server_url", condition)

    def test_delivery_commits_what_the_interface_step_handed_on(self) -> None:
        handed_on = "${{ runner.temp }}/codeboarding-interface/closed/interface.json"
        self.assertIn(f"INTERFACE_PATH: {handed_on}\n", self._step("Deliver baseline"))
        for step in ("Read the interface", "Generate review journeys and Flow review and read the interface"):
            self.assertIn("INTERFACE_DIR: ${{ runner.temp }}/codeboarding-interface\n", self._step(step))

    def test_each_interface_upload_stores_what_its_step_staged_under_the_name_it_gives(self) -> None:
        for upload, output, role in (
            ("Store the interface", "steps.interface.outputs.base_store", "base"),
            ("Store the head interface", "steps.remote_features.outputs.head_store", "head"),
            ("Store the base interface", "steps.remote_features.outputs.base_store", "base"),
        ):
            with self.subTest(upload):
                step = self._step(upload)
                self.assertIn(f"name: ${{{{ {output} }}}}\n", step)
                self.assertIn(f"path: ${{{{ runner.temp }}}}/codeboarding-interface/{role}\n", step)
                self.assertIn("retention-days: 30\n", step)
                self.assertIn("steps.guard.outputs.is_fork != 'true'", self._condition(upload))
                self.assertIn("github.server_url == 'https://github.com'", self._condition(upload))

    def test_the_store_is_read_only_where_it_is_kept_and_not_on_a_fresh_analysis(self) -> None:
        for step, names in (
            ("Read the interface", ("INTERFACE_BASE_NAME",)),
            (
                "Generate review journeys and Flow review and read the interface",
                ("INTERFACE_BASE_NAME", "INTERFACE_HEAD_NAME"),
            ),
        ):
            with self.subTest(step):
                text = self._step(step)
                self.assertIn("FRESH_ANALYSIS: ${{ inputs.fresh_analysis }}\n", text)
                for name in names:
                    line = next(line for line in text.splitlines() if line.strip().startswith(f"{name}:"))
                    self.assertIn("github.server_url == 'https://github.com' && steps.state.outputs.", line)


if __name__ == "__main__":
    unittest.main()
