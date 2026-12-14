"""action.yml must expose, and wire, exactly the contract the provider table describes.

The resolver only ever sees what action.yml hands it. A provider in the table with no
input declared is unreachable; an input declared but not wired reads as empty and is
refused as "you did not set your key" when the user did. Both are silent, so they are
checked here rather than discovered in a repository.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
TABLE = json.loads((ROOT / "scripts" / "action" / "supported-providers.json").read_text(encoding="utf-8"))
DOGFOOD = (ROOT / ".github" / "workflows" / "codeboarding.yml").read_text(encoding="utf-8")


def declared_inputs() -> dict[str, str]:
    """Input name -> its declaration block, read from action.yml's inputs section."""
    section = ACTION[ACTION.index("\ninputs:\n") : ACTION.index("\noutputs:\n")]
    blocks = re.split(r"\n {2}(?=[a-z0-9_]+:\n)", section)
    found = {}
    for block in blocks:
        match = re.match(r"\s*([a-z0-9_]+):\n", block)
        if match:
            found[match.group(1)] = block
    return found


def table_inputs() -> set[str]:
    return {i for p in TABLE["providers"].values() for i in p["inputs"]}


class ActionInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inputs = declared_inputs()

    def test_every_provider_input_is_declared(self) -> None:
        missing = sorted(table_inputs() - set(self.inputs))
        self.assertEqual(missing, [], f"provider inputs missing from action.yml: {missing}")

    def test_every_provider_input_is_wired_to_the_resolver(self) -> None:
        for name in sorted(table_inputs()):
            with self.subTest(input=name):
                self.assertIn(
                    f"CB_IN_{name.upper()}: ${{{{ inputs.{name} }}}}",
                    ACTION,
                    f"{name} is declared but never reaches the resolver",
                )

    def test_no_declared_provider_input_is_absent_from_the_table(self) -> None:
        """An input the table does not own can never be read, so it would mislead."""
        suffixes = ("_api_key", "_base_url", "_region")
        declared = {n for n in self.inputs if n.endswith(suffixes) and n not in {"license_key", "github_token"}}
        self.assertEqual(sorted(declared - table_inputs()), [])

    def test_llm_is_required_and_has_no_default(self) -> None:
        block = self.inputs["llm"]
        self.assertIn("required: true", block)
        self.assertNotIn("default:", block)

    def test_depth_and_fresh_analysis_reach_every_analysis(self) -> None:
        self.assertIn("default: '2'", self.inputs["depth_cap"])
        self.assertNotIn("depth_level", self.inputs)
        self.assertIn("default: 'false'", self.inputs["fresh_analysis"])
        for identifier in ("id: sync_analyze", "id: review_baseline", "id: review_analyze"):
            start = ACTION.index(identifier)
            block = ACTION[start : ACTION.index("\n      run:", start)]
            self.assertIn("DEPTH_CAP: ${{ inputs.depth_cap }}", block)
            self.assertIn("FRESH_ANALYSIS: ${{ inputs.fresh_analysis }}", block)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("| `fresh_analysis` |", readme)

    def test_every_store_upload_skips_forks(self) -> None:
        """A stored analysis is read by later runs' pickle loader, and stored service answers and interfaces end
        up in their review, so a fork's run never writes any."""
        steps = ACTION.split("\n    - name: ")
        uploads = [
            step
            for step in steps
            if "actions/upload-artifact" in step
            and "codeboarding-review-" not in step
            and "codeboarding-preview-" not in step
        ]
        self.assertEqual(len(uploads), 7, [step.splitlines()[0] for step in uploads])
        for step in uploads:
            self.assertIn("steps.guard.outputs.is_fork != 'true'", step, step.splitlines()[0])
            # A re-run attempt stores under the same names, which a plain upload refuses, except
            # the analysis: other reviews may name attempt 1's by id, so attempt 2's is refused.
            overwrite = "overwrite: false" if step.startswith("Store the analysis") else "overwrite: true"
            self.assertIn(overwrite, step, step.splitlines()[0])

    def test_the_analysis_is_staged_and_stored_whatever_happened_before(self) -> None:
        """A timed-out or cancelled analysis still stores the static analysis Core wrote."""
        steps = {step.splitlines()[0]: step for step in ACTION.split("\n    - name: ")}
        for name in ("Stage the analysis", "Store the analysis"):
            self.assertIn("if: always() && ", steps[name], name)
        self.assertIn("steps.review_analyze.outcome == 'success'", steps["Stage the head analysis"])

    def test_the_interface_is_read_after_the_analyses_are_stored_and_beside_the_review_requests(self) -> None:
        """A slow or failing service never delays or loses a stored analysis: both modes fetch the interface
        store once both analyses are stored; sync reads in a step before delivery, which commits it, and a
        review in the review-service step, which starts it beside its requests, so the comment waits no longer
        than for them. One store step per side serves both modes and runs whatever happened in the read."""
        names = [step.splitlines()[0] for step in ACTION.split("\n    - name: ")]
        steps = {step.splitlines()[0]: step for step in ACTION.split("\n    - name: ")}
        order = names.index
        review = "Generate review journeys, run architecture and merge-risk checks and read the interfaces"
        fetch = "Fetch the stored interfaces"
        for store in ("Store the analysis", "Store the head analysis", "Point this pull request's next run at it"):
            self.assertLess(order(store), order(fetch), store)
        self.assertLess(order(fetch), order("Read the interface"))
        self.assertLess(order("Read the interface"), order("Deliver baseline"))
        self.assertLess(order(fetch), order(review))
        self.assertEqual([name for name in names if "interface" in name.lower()].count(fetch), 1)
        self.assertIn("inputs.closed_features_source != 'false'", steps[fetch])
        self.assertIn('remote_features.py" interface', steps["Read the interface"])
        self.assertIn("continue-on-error: true", steps["Read the interface"])
        self.assertIn("MODE: review", steps[review])
        self.assertIn("HEAD_STORE_NAME: ${{ steps.state.outputs.interface_head_name }}", steps[review])
        for name, side, read in (
            ("Store the interface", "base", "interface"),
            ("Store the head interface", "head", None),
        ):
            self.assertLess(order(review), order(name), name)
            self.assertLess(order(name), order("Deliver baseline"), name)
            self.assertLess(order(name), order("Upload review artifact"), name)
            self.assertIn("if: always() && ", steps[name], name)
            self.assertIn(f"out/interface-{side}\n", steps[name], name)
            self.assertIn(f"steps.remote_features.outputs.{side}_store", steps[name], name)
            if read:
                self.assertIn(f"steps.{read}.outputs.{side}_store", steps[name], name)
        self.assertIn("out/interface-base/interface.json", steps["Deliver baseline"])

    def test_default_workflow_reviews_drafts_on_open_and_new_commits(self) -> None:
        self.assertNotIn("github.event.pull_request.draft", DOGFOOD)
        start = DOGFOOD.index("types:")
        types = DOGFOOD[start : DOGFOOD.index("\n", start)]
        for event in ("opened", "reopened", "synchronize"):
            self.assertIn(event, types)
        for state_change in ("ready_for_review", "converted_to_draft"):
            self.assertNotIn(state_change, types)

    def test_the_inferred_credential_inputs_are_gone(self) -> None:
        """`llm_api_key`/`llm_provider` are what made a fallback expressible at all."""
        for stale in ("llm_api_key", "llm_provider"):
            self.assertNotIn(stale, self.inputs)
            self.assertNotIn(f"inputs.{stale}", ACTION)

    def test_every_sync_setup_can_read_saved_analyses(self) -> None:
        """Sync catches up from an analysis a review saved; without actions: read it silently analyzes in full."""
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        sync_setups = [block for block in readme.split("```yaml")[1:] if "mode: sync" in block]
        sync_setups.append(DOGFOOD[DOGFOOD.index("\n  sync:\n") :])
        for block in sync_setups:
            if "permissions:" in block:
                self.assertIn("actions: read", block, block[:200])

    def test_deprecated_inputs_are_read_only_by_the_migrator(self) -> None:
        """Backward compatibility lives in one script; every other step reads its outputs."""
        for old in ("target_branch", "sync_strategy"):
            self.assertIn("deprecationMessage:", self.inputs[old])
            self.assertEqual(ACTION.count(f"inputs.{old} }}}}"), 1, f"only the migrator may read {old}")
        new = "codeboarding_analysis_location"
        self.assertEqual(ACTION.count(f"inputs.{new} }}}}"), 1, f"only the migrator may read {new}")
        self.assertLess(ACTION.index("- name: Translate deprecated inputs"), ACTION.index("- name: Resolve event"))

    def test_credentials_resolve_before_the_checkout_and_the_engine_install(self) -> None:
        """Fail-fast is positional: preflight is worth little after a minute of setup."""
        preflight = ACTION.index("- name: Check LLM configuration")
        for later in ("- name: Checkout analysis target", "- name: Install CodeBoarding"):
            self.assertLess(preflight, ACTION.index(later), f"{later} runs before preflight")

    def test_the_review_reaches_the_job_summary_as_well_as_the_comment(self) -> None:
        """The comment is the product, but it is not always reachable: a manual dispatch has
        no pull request, and a token without `pull-requests: write` cannot write one. Job
        summaries are excluded from the artifact storage allowance, so the record is free."""
        start = ACTION.index("- name: Add the review to the job summary")
        block = ACTION[start : ACTION.index("- name: Post review failure", start)]
        self.assertIn("GITHUB_STEP_SUMMARY", block)
        self.assertIn("steps.review_body.outputs.path", block)
        # Never fail a good review because the summary write did not work.
        self.assertIn("continue-on-error: true", block)
        self.assertLess(ACTION.index("- name: Post review comment"), start, "comment first")

    def test_a_crashed_credential_check_still_stops_the_run(self) -> None:
        """The check is `continue-on-error` so a refusal can be reported before the job
        dies. That same flag would let a crash in it through: no `error` output written,
        so a condition keyed only on the code is false and the run reaches the checkout
        and the engine install. The stop must also watch the step's outcome."""
        start = ACTION.index("- name: Stop on LLM configuration failure")
        condition = ACTION[start : ACTION.index("run:", start)]
        self.assertIn("steps.llm.outputs.error != ''", condition)
        self.assertIn("steps.llm.outcome != 'success'", condition)

    def test_the_generic_failure_comment_never_buries_the_actionable_one(self) -> None:
        """Both write the same sticky comment, and the generic one runs on `failure()`.

        Without the guard, a run stopped for a missing secret posts the input and secret to
        fix, then immediately replaces it with "see the workflow logs" -- sending the reader
        to hunt for what they had just been told.
        """
        start = ACTION.index("- name: Post review failure")
        condition = ACTION[start : ACTION.index("message:", start)]
        self.assertIn("steps.llm.outputs.error == ''", condition)

    def test_python_is_available_before_the_credential_check_runs(self) -> None:
        """The check is a Python program, so a runner without a system python3 would fail a
        configuration that is perfectly valid."""
        self.assertLess(
            ACTION.index("- name: Setup Python"),
            ACTION.index("- name: Check LLM configuration"),
        )

    def test_a_refused_run_reports_and_then_fails(self) -> None:
        report = ACTION.index("- name: Report LLM configuration failure")
        stop = ACTION.index("- name: Stop on LLM configuration failure")
        self.assertLess(report, stop, "the run fails before it explains why")
        self.assertIn("continue-on-error: true", ACTION[ACTION.index("id: llm") : report])


if __name__ == "__main__":
    unittest.main()
