#!/usr/bin/env bash
# Analyzes one checkout into a state directory with one Core call. Core continues
# from whatever the directory holds: an analysis, a failed run's static analysis, or
# nothing. fresh_analysis builds from nothing instead, except a head, which still
# grows from the base this run built: a head analyzed apart from its base need not
# name components alike, and would diff as changes.
#
# Usage: analyze.sh base|head|sync <checkout> <state>
# Prints analysis_mode= (full or incremental), reuse= (how much of the directory Core
# reused, as unchanged) and analysis_path= on stdout; everything else goes to stderr.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"
role="$1" checkout="$2" state="$3"

command=incremental
[ "${FRESH_ANALYSIS:-false}" != true ] || [ "$role" = head ] || command=full

# Tags Core's own telemetry with this run and the analysis it belongs to, so its
# events can be read per run.
run_id=""
[ -z "${GITHUB_RUN_ID:-}" ] || run_id="gh-$GITHUB_RUN_ID-${GITHUB_RUN_ATTEMPT:-1}-$role"
mkdir -p "$state"
CODEBOARDING_RUN_ID="$run_id" python3 "$ACTION_PATH/scripts/analyze_repository.py" "$command" \
  --depth-cap "$DEPTH_CAP" --checkout "$checkout" --output-dir "$state"
