#!/usr/bin/env bash
# Produces the analysis of the synced branch's head. It stays on the lineage of the
# branch's latest analysis (its newest entry on the analysis branch, or the analysis
# committed in place), so first match wins:
#
#   1. a stored analysis of this tree on that lineage: the latest analysis itself, or
#      one grown from it, like this commit's own or a pull request's head
#      squash-merged after it caught up with the branch. This commit's comes first.
#   2. the latest analysis
#   3. with none, the stored analysis of this commit, a review's analysis of it if
#      one is being built, else what a review base starts from
#      (review-generate-baseline.sh)
#
# A failed sync costs the next one nothing extra: it starts from the branch's newest
# entry on the analysis branch, whichever commit that is, and Core works out what
# changed since from the fingerprint.
#
# fresh_analysis reads none of them. Outputs analysis_mode=, reuse=, analysis_path=,
# analysis_dir=, analyzed_sha=, and current=true when the stored analysis of this commit needs no
# storing again.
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

# The stored analyses of this tree on the latest analysis's lineage: it, or grown
# from it. Its digest is all a sync can check, so this is what keeps an analysis of
# another lineage out, such as a pull request's head that a fast-forward made this
# commit.
from_lineage() {
  local digest name stored tree="${BASE_NAME##*-}"
  digest="$(analysis_digest "$latest/analysis.json")"
  [ -n "$digest" ] || return 1
  stored="$(stored_analyses)" || exit 1
  for name in "$BASE_NAME" $(grep -e "-$tree\$" <<< "$stored" | grep -vx "$BASE_NAME" | head -n 3); do
    fetch_stored "$name" "$found" && [ -f "$found/analysis.json" ] || continue
    case "$digest" in
      "$(analysis_digest "$found/analysis.json")" | "$(json_field "$found/metadata.json" base_digest)" | \
        "$(json_field "$found/metadata.json" updated_from)") ;;
      *) continue ;;
    esac
    replace_state "$found" "$state" "$CHECKOUT_DIR"
    [ "$name" != "$BASE_NAME" ] || exact=true
    echo "::notice::Starting from $name, an analysis of this tree on the branch's latest analysis's lineage."
    return 0
  done
  return 1
}

exact=false
if [ "${FRESH_ANALYSIS:-false}" = true ]; then
  keep_user_config "$CHECKOUT_DIR" "$state"
elif from_codeboarding_baseline "$REPOSITORY" "$latest" "$CHECKOUT_DIR" 3 "$SYNCED_BRANCH" ||
  from_committed_baseline "$CHECKOUT_DIR" "$latest"; then
  { [ -n "${BASE_NAME:-}" ] && from_lineage; } || replace_state "$latest" "$state" "$CHECKOUT_DIR"
elif [ -n "${BASE_NAME:-}" ] && fetch_stored "$BASE_NAME" "$found" && [ -f "$found/analysis.json" ]; then
  replace_state "$found" "$state" "$CHECKOUT_DIR"
  exact=true
  echo "::notice::Starting from the stored analysis of ${head_sha:0:7}."
elif [ -n "${BASE_NAME:-}" ] && from_claimant "$found"; then
  replace_state "$found" "$state" "$CHECKOUT_DIR"
elif ! from_nearest "$REPOSITORY" "$head_sha" "$SYNCED_BRANCH" "$state" "$CHECKOUT_DIR"; then
  from_partial "${BASE_NAME:-}" "$state" "$CHECKOUT_DIR"
fi

label "$state" base "${BASE_NAME:-}"
# Core never sees the token.
unset GIT_TOKEN
result="$("$ACTION_PATH/scripts/action/analyze.sh" sync "$CHECKOUT_DIR" "$state")"
if [ "$exact" = true ] && grep -qx reuse=unchanged <<< "$result"; then
  echo current=true >> "$GITHUB_OUTPUT"
fi
{
  echo "$result"
  echo "analysis_dir=$state"
  echo "analyzed_sha=$head_sha"
} >> "$GITHUB_OUTPUT"
