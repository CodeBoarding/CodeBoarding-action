#!/usr/bin/env bash
# One build per stored analysis. A review about to build BASE_NAME has published a
# claim, CLAIM_NAME, from its job; a sync with no analysis to continue from only
# waits. The lowest claim, by artifact id, whose job is still going builds it; every
# other run waits for as long as that job runs, its own timeout the bound, checking
# its status every POLL_SECONDS for the first FAST_POLL_SECONDS, then every
# SLOW_POLL_SECONDS. Why slow down: GITHUB_TOKEN gets 1,000 API calls an hour per
# repository, shared with the claimant and every other workflow, and a long base
# build polled every 10s by a few waiters would spend them all. Once the job has ended:
#
#   - BASE_NAME stored, which a review does before it analyzes its head: downloaded
#     into DEST, with fetch-state.sh's outputs;
#   - the job failed without storing it: this run fails too, pointing at that run,
#     since it would most likely fail the same way;
#   - otherwise, as when it was cancelled or timed out: the next claimant still
#     going builds it, and with none, this run does. That leaves DEST absent.
#
# A GitHub API error is retried, and fails the run when it persists: it is no reason
# to build an analysis another run is building.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"
: "${REPOSITORY:?}" "${BASE_NAME:?}" "${CLAIM_NAME:?}" "${DEST:?}" "${GITHUB_RUN_ID:?}"
poll="${POLL_SECONDS:-10}" fast="${FAST_POLL_SECONDS:-300}" slow="${SLOW_POLL_SECONDS:-60}"
tick="${PROGRESS_SECONDS:-30}" outage="${API_OUTAGE_SECONDS:-300}"
server="${GITHUB_SERVER_URL:-https://github.com}"

# Downloads BASE_NAME and exits when it is stored.
take_stored() {
  local listing
  listing="$(list_artifacts "$BASE_NAME" 1)" || fail "Could not list the stored analyses in $REPOSITORY. Re-run the job."
  [ -n "$listing" ] || return 0
  echo "::notice::$1"
  ARTIFACT_NAME="$BASE_NAME" "$(dirname "$0")/fetch-state.sh"
  exit 0
}

# "<status> <conclusion>" of job $2 of run $1, or of the run when the claim named no job.
state_of() {
  local path="runs/$1" out="$RUNNER_TEMP/codeboarding-claimant"
  [ -z "$2" ] || path="jobs/$2"
  api_to "$out" "repos/$REPOSITORY/actions/$path" --jq '"\(.status) \(.conclusion)"' || return 1
  cat "$out"
}

# "<run> <job>" of the lowest claim whose job is still going; this run's own when no
# claim below it is.
builder() {
  local claims id run job state archive="$RUNNER_TEMP/codeboarding-claim.zip"
  claims="$(list_artifacts "$CLAIM_NAME" 1)" || fail "Could not list the claims on $BASE_NAME in $REPOSITORY. Re-run the job."
  while read -r _ id _ _ run; do
    [ -n "$id" ] || continue
    [ "$run" != "$GITHUB_RUN_ID" ] || break
    job=""
    # A claim gone since it was listed (404) names no job; its run still says.
    if api_to "$archive" "repos/$REPOSITORY/actions/artifacts/$id/zip"; then
      job="$(unzip -p "$archive" claim.json 2>/dev/null | jq -r '.job_id // empty' 2>/dev/null || true)"
    elif [ $? != 3 ]; then
      fail "Could not read the claim on $BASE_NAME of run $run. Re-run the job."
    fi
    state="$(state_of "$run" "$job")" || fail "Could not read run $run, which claimed $BASE_NAME. Re-run the job."
    [ "${state%% *}" = completed ] || { echo "$run $job"; return 0; }
  done < <(sort -k2,2n <<< "$claims")
  echo "$GITHUB_RUN_ID"
}

# A claim uploaded at the same moment as this one is listed a little later.
sleep "${CLAIM_SETTLE_SECONDS:-10}"
take_stored "$BASE_NAME is stored; using it."
claimant="$(builder)" || exit 1
read -r run job <<< "$claimant"
start=$SECONDS next_tick=$SECONDS failing_since=""
while [ "$run" != "$GITHUB_RUN_ID" ]; do
  link="$server/$REPOSITORY/actions/runs/$run${job:+/job/$job}"
  if state="$(state_of "$run" "$job")"; then
    failing_since=""
  else
    state="" failing_since="${failing_since:-$SECONDS}"
    [ $(( SECONDS - failing_since )) -lt "$outage" ] ||
      fail "Could not read $link, which is building $BASE_NAME, for $(( outage / 60 )) minutes. Re-run the job."
  fi
  read -r status conclusion <<< "$state" || true
  if [ "${status:-}" = completed ]; then
    take_stored "Run $run stored $BASE_NAME; using it."
    [ "$conclusion" != failure ] ||
      fail "Run $run, which was building $BASE_NAME, failed: $link. This run would most likely fail the same way, so it stops here; re-run it once that run is fixed."
    echo "Run $run ended ($conclusion) without storing $BASE_NAME."
    claimant="$(builder)" || exit 1
    read -r run job <<< "$claimant"
    continue
  fi
  if [ "$SECONDS" -ge "$next_tick" ]; then
    waited=$(( SECONDS - start ))
    echo "Waiting for run $run ($link) to store $BASE_NAME: $(( waited / 60 ))m$(( waited % 60 ))s so far."
    next_tick=$(( SECONDS + tick ))
  fi
  if [ $(( SECONDS - start )) -lt "$fast" ]; then sleep "$poll"; else sleep "$slow"; fi
done
echo "::notice::No other run is building $BASE_NAME; building it here."
