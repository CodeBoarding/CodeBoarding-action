#!/usr/bin/env bash
# Produces the analysis of the synced branch's head, continuing from the nearest
# saved analysis. First match wins:
#
#   1. an entry on the baseline branch for this commit or an ancestor
#   2. the analysis committed on the branch, or on the parent of a commit that removed it
#   3. the saved analysis of this commit or the nearest ancestor
#   4. nothing: analyzed from scratch
set -euo pipefail
# shellcheck source=scripts/action/seed-sources.sh
source "$(dirname "$0")/seed-sources.sh"
state="$RUNNER_TEMP/codeboarding-sync/analysis"
rm -rf "$RUNNER_TEMP/codeboarding-sync"
head_sha="$(git -C "$CHECKOUT_DIR" rev-parse HEAD)"
# An analysis branch holds only analysis: analyzing it, and committing the result
# onto it, would leave it unreadable as one.
if [ -n "$(git -C "$CHECKOUT_DIR" log -1 --format='%(trailers:key=CodeBoarding-Source,valueonly)' | tr -d '[:space:]')" ]; then
  reason="This run is on a CodeBoarding analysis branch. Run sync on the code branch it analyzes."
  echo "::error::$reason"
  echo "failure_reason=$reason" >> "$GITHUB_OUTPUT"
  exit 1
fi

if ! from_codeboarding_baseline "${REPOSITORY:-}" "$head_sha" "$state" "$CHECKOUT_DIR" &&
  ! from_committed_baseline "$CHECKOUT_DIR" "$state" &&
  ! from_parent_committed_baseline "${REPOSITORY:-}" "$head_sha" "$state" "$CHECKOUT_DIR" &&
  ! from_ancestor_artifact "${REPOSITORY:-}" "$head_sha" "$state" true "$CHECKOUT_DIR"; then
  keep_user_config "$CHECKOUT_DIR" "$state"
fi

# Core never sees the token.
unset GIT_TOKEN
result="$("$ACTION_PATH/scripts/action/analyze.sh" sync "$CHECKOUT_DIR" "$state")"
# Sync already computes the graph every review of this branch compares against,
# so publish it instead of making the first pull request recompute it.
stage "$state" base
{
  echo "$result"
  echo "analysis_dir=$state"
  # The base is published under this commit whatever the delivery does.
  echo "analyzed_sha=$head_sha"
} >> "$GITHUB_OUTPUT"
