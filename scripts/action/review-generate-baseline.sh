#!/usr/bin/env bash
# Produces the analysis of the review's merge base, the graph the pull request is
# compared against. First match wins:
#
#   1. the stored analysis of the merge base (fetched by the step before)
#   2. the analysis branch's entry for the merge base, or, in place, the analysis
#      committed there
#   3. the stored analysis of the base branch fewest files away from it
#   4. the analysis another review is building under the claim, once it is stored
#   5. a failed run's static analysis of it, or nothing: built from scratch
#
# Whichever it is, Core brings it up to date. fresh_analysis reads none of them.
# Outputs base_analysis_path, and store_name when there is something to store.
set -euo pipefail
# shellcheck source=scripts/action/seed-sources.sh
source "$(dirname "$0")/seed-sources.sh"
work="$RUNNER_TEMP/codeboarding-review"
checkout="$work/base" state="$work/base-state"
rm -rf "$work" "$BASELINE_INDEX"
mkdir -p "$work"
token="${GIT_TOKEN:-}"

progress() {
  GH_TOKEN="$token" GH_ENTERPRISE_TOKEN="$token" \
    "$ACTION_PATH/scripts/action/update-review-progress.sh" "$1" >/dev/null 2>&1 || true
}

fetch_commit "$REVIEW_BASE_REPO" "$REVIEW_BASE_SHA"
git -C "$CHECKOUT_DIR" worktree add --force --detach "$checkout" "$REVIEW_BASE_SHA" >/dev/null
exact=false scratch=false
if [ "${FRESH_ANALYSIS:-false}" = true ]; then
  keep_user_config "$checkout" "$state"
elif [ -n "${BASE_NAME:-}" ] && [ -f "${BASE_DIR:-}/analysis.json" ]; then
  replace_state "$BASE_DIR" "$state" "$checkout"
  exact=true
  echo "::notice::Starting from the stored analysis of ${REVIEW_BASE_SHA:0:7}."
elif ! from_codeboarding_baseline "$REVIEW_BASE_REPO" "$state" "$checkout" 2 "$REVIEW_BASE_SHA" &&
  ! from_committed_baseline "$checkout" "$state" &&
  ! from_nearest "$REVIEW_BASE_REPO" "$REVIEW_BASE_SHA" "${BASE_REF:-}" "$state" "$checkout"; then
  # Its outputs are this step's: a base another review stored is the one the
  # review artifact names.
  if [ -n "${CLAIM_NAME:-}" ] && DEST="$BASE_DIR" "$HERE/wait-for-base.sh" >&2 && [ -f "$BASE_DIR/analysis.json" ]; then
    replace_state "$BASE_DIR" "$state" "$checkout"
    exact=true
  else
    from_partial "${BASE_NAME:-}" "$state" "$checkout"
    scratch=true
    progress base
  fi
fi

UPDATED_FROM="$(analysis_digest "$state/analysis.json")"
export UPDATED_FROM
# Core never sees the token.
unset GIT_TOKEN
# A failed run stores what static analysis it finished, for the next one.
if ! result="$("$ACTION_PATH/scripts/action/analyze.sh" base "$checkout" "$state")"; then
  stage "$state" base "${BASE_NAME:-}" false
  exit 1
fi
[ "$scratch" != true ] || progress head
# A stored base is stored again only when Core changed it, or when it is about to
# expire: a review artifact references it by id for its whole retention.
if [ "$exact" != true ] || ! grep -qx analysis_mode=unchanged <<< "$result" || [ "${RENEW_BASE:-false}" = true ]; then
  stage "$state" base "${BASE_NAME:-}" true
fi
printf 'base_analysis_path=%s\n' "$state/analysis.json" >> "$GITHUB_OUTPUT"
