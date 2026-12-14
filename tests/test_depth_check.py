"""Every CodeBoarding step in a repository runs at one depth_cap (scripts/action/depth_check.py).

The check reads YAML with the PyYAML the CodeBoarding engine installs, so its behaviour tests run
where that release is installed (the core-compatibility CI job); the wiring tests run everywhere.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "action" / "depth_check.py"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
HAS_YAML = importlib.util.find_spec("yaml") is not None


def run(files: dict[str, str], depth: str = "", repository: str = "acme/app") -> tuple[int, str, str]:
    """Runs the check with this run's depth_cap over the workflows this run started from."""
    with tempfile.TemporaryDirectory() as root:
        workflows = Path(root, ".github", "workflows")
        workflows.mkdir(parents=True)
        for name, text in files.items():
            Path(workflows, name).write_text(textwrap.dedent(text), encoding="utf-8")
        output = Path(root, "output")
        output.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "ACTION_PATH": str(ROOT),
            "CHECKOUT_DIR": root,
            "REPOSITORY": repository,
            "DEPTH_CAP": depth,
            "GITHUB_OUTPUT": str(output),
        }
        result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
        written = output.read_text(encoding="utf-8")
        match = re.fullmatch(r"failure_reason<<(\S+)\n(.*)\n\1\n", written, re.S)
        assert written == "" or match, written
        reason = match.group(2) if match else ""
        return result.returncode, result.stdout + result.stderr, reason


def job(mode: str | None = None, depth: str | None = None, uses: str = "CodeBoarding/CodeBoarding-action@v1") -> str:
    lines = [f"      - uses: {uses}", "        with:", "          llm: license"]
    if mode:
        lines.append(f"          mode: {mode}")
    if depth is not None:
        lines.append(f"          depth_cap: {depth}")
    return "jobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n" + "\n".join(lines) + "\n"


# CodeBoarding/CodeBoarding's workflow as #701 merged it: review at 4, sync at the default.
CORE_701 = """\
    jobs:
      review:
        runs-on: ubuntu-latest
        steps:
          - uses: CodeBoarding/CodeBoarding-action@v1
            with:
              codeboarding_analysis_location: in_place
              depth_cap: 4
              llm: license
      sync:
        if: github.event_name == 'push'
        runs-on: ubuntu-latest
        steps:
          - uses: CodeBoarding/CodeBoarding-action@v1
            with:
              mode: sync
              codeboarding_analysis_location: in_place
              llm: license
    """


# PROTECTED TEST: a review starts from what sync saved only at the same depth. CodeBoarding's
# own review ran at depth 4 next to a sync at the default 2: every review rebuilt its base from
# scratch, every run went green, and nothing said why. Whenever two CodeBoarding steps in a
# repository can run at different depths, both of them must fail instead.
@unittest.skipUnless(HAS_YAML, "PyYAML comes with the pinned CodeBoarding release")
class OneDepthContractTests(unittest.TestCase):
    def test_a_review_at_4_next_to_a_sync_at_the_default_fails_both(self):
        for depth in ("4", "2"):
            with self.subTest(running=depth):
                code, log, reason = run({"codeboarding.yml": CORE_701}, depth=depth)
                self.assertEqual(code, 1, log)
                self.assertIn("`.github/workflows/codeboarding.yml` job `review` has depth_cap 4", reason)
                self.assertIn("job `sync` has no depth_cap, so the default 2", reason)
                self.assertIn("To fix it, set `depth_cap: 4` in the `with:` block of every CodeBoarding step", reason)
                self.assertIn("https://github.com/CodeBoarding/CodeBoarding-action#inputs", reason)
                self.assertIn("::error title=CodeBoarding depth_cap::", log)

    def test_steps_in_different_files_must_agree(self):
        code, _, reason = run({"codeboarding.yml": job(depth="4"), "codeboarding-sync.yml": job("sync", "3")}, "4")
        self.assertEqual(code, 1)
        self.assertIn("`.github/workflows/codeboarding-sync.yml` job `run` has depth_cap 3", reason)

    def test_steps_that_agree_with_each_other_but_not_with_this_run_fail(self):
        code, _, reason = run({"a.yml": job(depth="4"), "b.yml": job("sync", "4")}, "2")
        self.assertEqual(code, 1)
        self.assertIn("This run has depth_cap 2", reason)


@unittest.skipUnless(HAS_YAML, "PyYAML comes with the pinned CodeBoarding release")
class PlainNumberTests(unittest.TestCase):
    """depth_cap is read as the text GitHub passes to the action, and only a whole number counts."""

    def test_an_expression_is_refused_even_when_every_step_writes_the_same_one(self):
        expression = "${{ github.event_name == 'push' && 2 || 4 }}"
        code, _, reason = run({"a.yml": job(depth=f'"{expression}"'), "b.yml": job("sync", f'"{expression}"')}, "4")
        self.assertEqual(code, 1)
        self.assertIn("needs depth_cap as a positive whole number", reason)
        self.assertIn("write a number such as `depth_cap: 4` on every CodeBoarding step", reason)

    def test_values_that_are_not_whole_numbers_are_refused(self):
        for written in ("true", "4.0", "[4]", "{a: 4}", "0", "04", "'²'"):
            with self.subTest(depth_cap=written):
                code, log, reason = run({"a.yml": job(depth=written)}, "4")
                self.assertEqual(code, 1, log)
                self.assertIn("needs depth_cap as a positive whole number", reason)


@unittest.skipUnless(HAS_YAML, "PyYAML comes with the pinned CodeBoarding release")
class AgreeingWorkflowsTests(unittest.TestCase):
    def test_the_same_depth_everywhere_passes(self):
        code, log, reason = run({"a.yml": job(depth="4"), "b.yml": job("sync", "'4'")}, "4")
        self.assertEqual((code, reason), (0, ""), log)
        self.assertEqual(log.count("depth_cap 4"), 2, log)

    def test_no_depth_anywhere_is_the_default_everywhere(self):
        self.assertEqual(run({"a.yml": job(), "b.yml": job("sync")}, "2")[0], 0)

    def test_the_default_written_out_matches_a_step_that_leaves_it_out(self):
        self.assertEqual(run({"a.yml": job(depth="2"), "b.yml": job("sync")}, "2")[0], 0)

    def test_any_yaml_layout_is_read(self):
        text = """\
            x-shared: &shared {llm: license, depth_cap: 5}
            jobs:
              review:
                steps:
                  - name: Review
                    uses: codeboarding/codeboarding-action@0123abc
                    with: *shared
              sync:
                steps:
                  - {uses: CodeBoarding/CodeBoarding-action@v1, with: {<<: *shared, mode: sync}}
            """
        code, log, _ = run({"a.yaml": text}, "5")
        self.assertEqual(code, 0, log)
        self.assertEqual(log.count("depth_cap 5"), 2, log)

    def test_other_actions_and_unreadable_files_are_not_read(self):
        other = job(depth="9", uses="someone/other-action@v1")
        self.assertEqual(run({"a.yml": job(depth="4"), "b.yml": other, "c.yml": "jobs: [\n"}, "4")[0], 0)

    def test_only_codeboardings_own_action_counts(self):
        namesake = job(depth="9", uses="someone/CodeBoarding-action@v1")
        self.assertEqual(run({"a.yml": job(depth="4"), "b.yml": namesake}, "4")[0], 0)

    def test_a_job_or_step_that_never_runs_is_not_read(self):
        for condition in ("false", "${{ false }}"):
            with self.subTest(condition=condition):
                off = job("sync", "9").replace("    runs-on:", f"    if: {condition}\n    runs-on:")
                self.assertEqual(run({"a.yml": job(depth="4"), "b.yml": off}, "4")[0], 0)
        step_off = job("sync", "9").replace("      - uses:", "      - if: false\n        uses:")
        self.assertEqual(run({"a.yml": job(depth="4"), "b.yml": step_off}, "4")[0], 0)
        conditional = job("sync", "9").replace("    runs-on:", "    if: github.event_name == 'push'\n    runs-on:")
        self.assertEqual(run({"a.yml": job(depth="4"), "b.yml": conditional}, "4")[0], 1)

    def test_a_job_named_on_keeps_its_name(self):
        code, _, reason = run({"a.yml": job(depth="4").replace("  run:", "  on:"), "b.yml": job("sync")}, "4")
        self.assertEqual(code, 1)
        self.assertIn("`.github/workflows/a.yml` job `on` has depth_cap 4", reason)

    def test_text_from_a_workflow_cannot_start_a_log_command_or_an_output(self):
        crafted = 'jobs:\n  "x\\n::warning::forged\\nfailure_reason=forged":\n' + job(depth="9").split("  run:\n", 1)[1]
        code, log, reason = run({"a.yml": job(depth="4"), "b.yml": crafted}, "4")
        self.assertEqual(code, 1, log)
        self.assertFalse([line for line in log.splitlines() if line.startswith("::") and "::error " not in line], log)
        self.assertIn("job `x ::warning::forged failure_reason=forged` has depth_cap 9", reason)

    def test_the_local_action_counts_only_in_the_actions_own_repository(self):
        files = {"a.yml": job(depth="4"), "b.yml": job("sync", uses="./")}
        self.assertEqual(run(files, "4", repository="acme/app")[0], 0)
        self.assertEqual(run(files, "4", repository="CodeBoarding/CodeBoarding-action")[0], 1)

    def test_the_actions_own_workflows_agree(self):
        files = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "workflows").glob("*.yml")}
        code, log, reason = run(files, "2", repository="CodeBoarding/CodeBoarding-action")
        self.assertEqual((code, reason), (0, ""), log)


class WiringTests(unittest.TestCase):
    """The check runs in both modes, after the engine install that brings PyYAML and before any analysis."""

    def test_it_runs_after_the_install_and_before_the_first_analysis_step(self):
        step = ACTION.index("- name: Check every CodeBoarding step runs at one depth")
        self.assertLess(ACTION.index("- name: Install CodeBoarding"), step)
        self.assertLess(step, ACTION.index("id: state"))
        block = ACTION[step : ACTION.index("- name:", step + 10)]
        self.assertIn("id: depth\n", block)
        self.assertIn("if: steps.guard.outputs.skip != 'true'\n", block)
        self.assertIn("DEPTH_CAP: ${{ inputs.depth_cap }}", block)
        self.assertNotIn("continue-on-error", block)

    def test_it_reads_the_workflows_this_run_started_from_not_the_pull_request_head(self):
        checkout = ACTION.index("- name: Checkout the workflows this run started from")
        step = ACTION.index("- name: Check every CodeBoarding step runs at one depth")
        self.assertLess(checkout, step)
        block = ACTION[checkout:step]
        self.assertIn("repository: ${{ github.repository }}\n", block)
        self.assertIn("ref: ${{ github.sha }}\n", block)
        self.assertIn("path: .codeboarding-workflows\n", block)
        check = ACTION[step : ACTION.index("- name:", step + 10)]
        self.assertIn("CHECKOUT_DIR: ${{ github.workspace }}/.codeboarding-workflows\n", check)
        self.assertNotIn(".codeboarding-target", check)

    def test_its_reason_reaches_the_pull_request_and_the_sync_summary(self):
        review = ACTION[ACTION.index("- name: Post review failure") :]
        self.assertIn("steps.depth.outputs.failure_reason", review)
        start = ACTION.index("- name: Write sync summary")
        summary = ACTION[start : ACTION.index("\n    - name: ", start)]
        self.assertIn("steps.depth.outputs.failure_reason", summary)

    def test_ci_runs_the_behaviour_tests_where_pyyaml_is_installed(self):
        ci = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        install = ci.index("- name: Install pinned CodeBoarding release")
        self.assertLess(install, ci.index("python -m unittest tests.test_depth_check -v"))


if __name__ == "__main__":
    unittest.main()
