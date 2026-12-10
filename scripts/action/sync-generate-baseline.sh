#!/usr/bin/env bash
# Produces the analysis of the synced branch's head. It stays on the lineage of the
# branch's latest analysis, so first match wins:
#
#   1. the stored analysis of this commit
#   2. a stored analysis of the same tree grown from the branch's latest analysis:
#      a pull request's head, squash-merged after it caught up with the branch
#   3. the branch's latest analysis: its newest entry on the analysis branch, or the
#      analysis committed in place
#   4. with neither, a review's analysis of this commit if one is being built, else
#      what a review base starts from (review-generate-baseline.sh)
#
# fresh_analysis reads none of them. Outputs analysis_mode=, analysis_path=,
# analysis_dir=, analyzed_sha= and store_name=.
set -euo pipefail
# shellcheck source=scripts/action/seed-sources.sh
source "$(dirname "$0")/seed-sources.sh"
work="$RUNNER_TEMP/codeboarding-sync"
state="$work/analysis" latest="$work/latest" found="$work/found"
rm -rf "$work" "$BASELINE_INDEX"
head_sha="$(git -C "$CHECKOUT_DIR" rev-parse HEAD)"
# An analysis branch holds only analysis: analyzing it, and committing the result
# onto it, would leave it unreadable as one.
if [ -n "$(git -C "$CHECKOUT_DIR" log -1 --format='%(trailers:key=CodeBoarding-Source,valueonly)' | tr -d '[:space:]')" ]; then
  reason="This run is on a CodeBoarding analysis branch. Run sync on the code branch it analyzes."
  echo "::error::$reason"
  echo "failure_reason=$reason" >> "$GITHUB_OUTPUT"
  exit 1
fi

# Same tree, and grown from the base graph the branch's latest analysis is: the
# stored analysis already describes this commit on this lineage.
from_same_tree() {
  local digest name tree="${BASE_NAME##*-}"
  digest="$(analysis_digest "$latest/analysis.json")"
  for name in $(list_artifacts "" 2 | awk '{print $3}' |
    grep -E "^codeboarding-base-[0-9a-f]{40}-$tree\$" | grep -vx "$BASE_NAME" | head -n 3); do
    fetch_stored "$name" "$found" && [ -f "$found/analysis.json" ] || continue
    [ "$(json_field "$found/metadata.json" base_digest)" = "$digest" ] || continue
    replace_state "$found" "$state" "$CHECKOUT_DIR"
    echo "::notice::Starting from $name, an analysis of this tree grown from the branch's latest analysis."
    return 0
  done
  return 1
}

exact=false
if [ "${FRESH_ANALYSIS:-false}" = true ]; then
  keep_user_config "$CHECKOUT_DIR" "$state"
elif [ -n "${BASE_NAME:-}" ] && fetch_stored "$BASE_NAME" "$found" && [ -f "$found/analysis.json" ]; then
  replace_state "$found" "$state" "$CHECKOUT_DIR"
  exact=true
  echo "::notice::Starting from the stored analysis of ${head_sha:0:7}."
elif from_codeboarding_baseline "$REPOSITORY" "$latest" "$CHECKOUT_DIR" 3 "$SYNCED_BRANCH" ||
  from_committed_baseline "$CHECKOUT_DIR" "$latest"; then
  { [ -n "${BASE_NAME:-}" ] && from_same_tree; } || replace_state "$latest" "$state" "$CHECKOUT_DIR"
elif [ -n "${BASE_NAME:-}" ] && GITHUB_OUTPUT="" DEST="$found" "$HERE/wait-for-base.sh" >&2 && [ -f "$found/analysis.json" ]; then
  replace_state "$found" "$state" "$CHECKOUT_DIR"
elif ! from_nearest "$REPOSITORY" "$head_sha" "$SYNCED_BRANCH" "$state" "$CHECKOUT_DIR"; then
  from_partial "${BASE_NAME:-}" "$state" "$CHECKOUT_DIR"
fi

UPDATED_FROM="$(analysis_digest "$state/analysis.json")"
export UPDATED_FROM
# Core never sees the token.
unset GIT_TOKEN
# A failed run stores what static analysis it finished, for the next one.
if ! result="$("$ACTION_PATH/scripts/action/analyze.sh" sync "$CHECKOUT_DIR" "$state")"; then
  stage "$state" base "${BASE_NAME:-}" false
  exit 1
fi
# Stored again only when it differs from what was stored under this name.
if [ "$exact" != true ] || ! grep -qx analysis_mode=unchanged <<< "$result"; then
  stage "$state" base "${BASE_NAME:-}" true
fi
{
  echo "$result"
  echo "analysis_dir=$state"
  echo "analyzed_sha=$head_sha"
} >> "$GITHUB_OUTPUT"
