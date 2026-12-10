#!/usr/bin/env bash
# One build per stored analysis. A review about to build BASE_NAME has published a
# claim, CLAIM_NAME, from its job; a sync with no analysis to continue from only
# waits. The lowest claim, by artifact id, whose job is still going builds it; every
# other run waits for it, checking about every POLL_SECONDS. When that job ends
# without storing it, the next claimant still going builds it. After
# BASE_WAIT_MINUTES a run stops waiting.
#
# When the analysis appears it is downloaded into DEST, with fetch-state.sh's
# outputs; otherwise this leaves nothing and the caller builds it. Best effort: any
# API failure means building.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"
: "${REPOSITORY:?}" "${BASE_NAME:?}" "${CLAIM_NAME:?}" "${DEST:?}" "${GITHUB_RUN_ID:?}"
wait_minutes="${BASE_WAIT_MINUTES:-30}" poll="${POLL_SECONDS:-60}" tick="${PROGRESS_SECONDS:-30}"
[ "$wait_minutes" -gt 0 ] || exit 0

build() {
  echo "$1"
  exit 0
}
# Whether job $2 of run $1 is still going, or the run when the claim named no job:
# 0 going, 1 ended, 2 unknown.
going() {
  local status path="runs/$1"
  [ -z "$2" ] || path="jobs/$2"
  status="$(api "repos/$REPOSITORY/actions/$path" --jq .status 2>/dev/null)" || return 2
  [ -n "$status" ] && [ "$status" != null ] || return 2
  [ "$status" != completed ]
}
# "<run> <job>" of the lowest claim whose job is still going; this run's own when no
# claim below it is.
builder() {
  local id run job status archive="$RUNNER_TEMP/codeboarding-claim.zip"
  while read -r _ id _ _ run; do
    [ "$run" != "$GITHUB_RUN_ID" ] || break
    job="$(api "repos/$REPOSITORY/actions/artifacts/$id/zip" > "$archive" 2>/dev/null &&
      unzip -p "$archive" claim.json 2>/dev/null | jq -r '.job_id // empty' 2>/dev/null || true)"
    status=0
    going "$run" "$job" || status=$?
    [ "$status" != 2 ] || return 1
    [ "$status" != 0 ] || { echo "$run $job"; return 0; }
  done < <(list_artifacts "$CLAIM_NAME" 1 | sort -k2,2n)
  echo "$GITHUB_RUN_ID"
}

# A claim uploaded at the same moment as this one is listed a little later.
sleep "${CLAIM_SETTLE_SECONDS:-10}"
start=$SECONDS next_poll=$SECONDS run="" job=""
while :; do
  if [ "$SECONDS" -ge "$next_poll" ]; then
    if [ -n "$(list_artifacts "$BASE_NAME" 1)" ]; then
      echo "::notice::$BASE_NAME was stored while this run waited; using it."
      ARTIFACT_NAME="$BASE_NAME" "$(dirname "$0")/fetch-state.sh"
      exit 0
    fi
    # Who builds is decided again only when the run building it has ended.
    status=1
    if [ -n "$run" ]; then
      status=0
      going "$run" "$job" || status=$?
    fi
    [ "$status" != 2 ] || build "::warning::Could not read run $run; building $BASE_NAME here."
    if [ "$status" = 1 ]; then
      [ -z "$run" ] || echo "Run $run ended without storing $BASE_NAME."
      claimant="$(builder)" || build "::warning::Could not read the claims on $BASE_NAME; building it here."
      read -r run job <<< "$claimant"
    fi
    [ "$run" != "$GITHUB_RUN_ID" ] || build "::notice::No other run is building $BASE_NAME; building it here."
    next_poll=$(( SECONDS + poll ))
  fi
  waited=$(( SECONDS - start ))
  [ "$waited" -lt "${BASE_WAIT_SECONDS:-$(( wait_minutes * 60 ))}" ] ||
    build "::notice::Waited $wait_minutes minutes for run $run to store $BASE_NAME; building it here."
  echo "Waiting for run $run (${GITHUB_SERVER_URL:-https://github.com}/$REPOSITORY/actions/runs/$run) to store $BASE_NAME: $(( waited / 60 ))m$(( waited % 60 ))s of ${wait_minutes}m."
  sleep "$tick"
done
