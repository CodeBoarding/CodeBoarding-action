#!/usr/bin/env bash
# Names the stored analyses this run reads and writes (see analysis-state.sh):
#   base_name       the analysis of the merge base for a review, of the pushed commit for sync
#   claim_name      the claim a review takes before it builds that analysis
#   head_name       the analysis of the pull request head
#   warmstart_name  the pull request's pointer to its newest head analysis
# and the interfaces of the same two commits, in a store of their own beside them
# (remote_features.py): interface_base_name, interface_head_name
# Nothing on a server without artifacts. A review also lays out its claim.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"
[ "${STORE:-false}" = true ] || exit 0

head="$(git -C "$CHECKOUT_DIR" rev-parse HEAD)"
commit="${MERGE_BASE_SHA:-$head}"
fetch_trees "$REPOSITORY" "$commit"
if ! tree="$(normalized_tree "$commit")"; then
  echo "::warning::Could not read the tree of ${commit:0:7}; not reusing or storing analyses."
  exit 0
fi
{
  echo "base_name=codeboarding-base-$commit-$tree"
  echo "claim_name=codeboarding-building-$commit"
  echo "interface_base_name=codeboarding-interface-$commit-$tree"
} >> "$GITHUB_OUTPUT"

# A fork's analysis is never stored: untrusted code must not shape a pickle that a
# later run loads. Fork pull requests are reviewed on request, each from the base.
[ -n "${MERGE_BASE_SHA:-}" ] && [ -n "${PR_NUMBER:-}" ] && [ "${IS_FORK:-false}" != true ] || exit 0
head_tree="$(normalized_tree "$head")"
{
  echo "head_name=codeboarding-base-$head-$head_tree"
  echo "warmstart_name=codeboarding-warmstart-pr$PR_NUMBER"
  echo "interface_head_name=codeboarding-interface-$head-$head_tree"
} >> "$GITHUB_OUTPUT"
mkdir -p "$STAGE_DIR/claim"
# The job, not just the run: a failed job ends its claim while the rest of its
# workflow still runs.
printf '{"run_id": "%s", "run_attempt": "%s", "job_id": "%s"}\n' "${GITHUB_RUN_ID:-}" "${GITHUB_RUN_ATTEMPT:-}" "${JOB_ID:-}" > "$STAGE_DIR/claim/claim.json"
