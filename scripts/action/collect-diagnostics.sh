#!/usr/bin/env bash
# Gathers what CodeBoarding needs to explain a failed or cancelled run into one directory for the
# diagnostics artifact: Core's log files, the credential relay's log and failure.json.
# Logs only: no analysis output (it can be large and is the customer's), and nothing
# from the credentials directory, which clear-auth.sh has removed by now anyway.
#
# Prints the relay log into the job log too, since that log is otherwise invisible.
# Outputs dir=, name= and run_id=.
set -euo pipefail
dir="$RUNNER_TEMP/codeboarding-diagnostics"
# The prefix of the CODEBOARDING_RUN_ID analyze.sh gives Core (gh-<run>-<attempt>-<role>),
# which Core sends with every LLM request and the relay logs.
run_id="gh-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}"
mkdir -p "$dir"

# clear-auth.sh moved it here; a direct-provider run has no relay.
if [ -f "$dir/relay.log" ]; then
  echo "::group::CodeBoarding relay log"
  if [ -s "$dir/relay.log" ]; then
    cat "$dir/relay.log"
  else
    echo "(empty: the proxy answered every request with a success)"
  fi
  echo "::endgroup::"
fi

# Core writes <output-dir>/logs/<timestamp>.log, and analyze.sh records each output directory
# it gives Core. Only those logs/ directories: a search under RUNNER_TEMP would also reach the
# customer's checkouts (codeboarding-review/base, codeboarding-preview/tree-<n>).
states="$RUNNER_TEMP/codeboarding-states"
[ ! -f "$states" ] || sort -u "$states" | while IFS= read -r state; do
  [ -d "$state/logs" ] || continue
  find "$state/logs" -type f | while IFS= read -r log; do
    relative="${log#"$RUNNER_TEMP"/}"
    mkdir -p "$dir/engine-logs/$(dirname "$relative")"
    cp "$log" "$dir/engine-logs/$relative"
  done
done

python3 -c 'import importlib.metadata, json, os, sys
# STEPS is the whole steps context; only which steps failed or were cancelled leaves this process.
steps = json.loads(os.environ.get("STEPS") or "{}")
try:
    engine = importlib.metadata.version("codeboarding")
except importlib.metadata.PackageNotFoundError:
    engine = ""
try:
    action = json.load(open(os.path.join(os.environ["ACTION_PATH"], ".release-please-manifest.json")))["."]
except (OSError, ValueError, KeyError):
    action = ""
json.dump({
    "run_id": sys.argv[2],
    # The action runs this after a failure or a job cancellation, a job timeout included.
    "status": "cancelled" if os.environ.get("JOB_STATUS") == "cancelled" else "failure",
    "repository": os.environ.get("GITHUB_REPOSITORY", ""),
    "event": os.environ.get("GITHUB_EVENT_NAME", ""),
    "mode": os.environ.get("MODE", ""),
    "llm_tier": os.environ.get("LLM_TIER", ""),
    "failed_steps": sorted(name for name, step in steps.items() if step.get("outcome") == "failure"),
    "cancelled_steps": sorted(name for name, step in steps.items() if step.get("outcome") == "cancelled"),
    "failure_reason": os.environ.get("FAILURE_REASON", ""),
    "action_ref": os.environ.get("ACTION_REF", ""),
    "action_version": action,
    "engine_version": engine,
    "runner": os.environ.get("RUNNER_OS", "") + "/" + os.environ.get("RUNNER_ARCH", ""),
}, open(sys.argv[1], "w"), indent=2)' "$dir/failure.json" "$run_id"

{
  echo "dir=$dir"
  echo "name=codeboarding-diagnostics-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}-${GITHUB_JOB:-job}"
  echo "run_id=$run_id"
} >> "$GITHUB_OUTPUT"
