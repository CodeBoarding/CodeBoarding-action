#!/usr/bin/env bash
# Analyzes the pull request head. It continues from this pull request's newest
# analysis grown from the same base graph, so a push only costs the commits pushed
# since: the stored analysis of this head, else the one the pull request's pointer
# names. Otherwise it starts from the base. A head grown from another base graph
# cannot be diffed against this one: two analyses of one commit need not name
# components alike, so keeping it would report changes to code nobody touched.
set -euo pipefail
# shellcheck source=scripts/action/seed-sources.sh
source "$(dirname "$0")/seed-sources.sh"
work="$RUNNER_TEMP/codeboarding-review"
state="$work/head-state" found="$work/head-found" pointer="$work/head-pointer"
rm -rf "$state"
BASE_DIGEST="$(analysis_digest "$BASE_ANALYSIS_PATH")"
export BASE_DIGEST
grown_from_base() { [ "$(json_field "$1/metadata.json" base_digest)" = "$BASE_DIGEST" ]; }

seed_source=base exact=false
if [ "${FRESH_ANALYSIS:-false}" != true ] && [ -n "${HEAD_NAME:-}" ]; then
  if fetch_stored "$HEAD_NAME" "$found" && grown_from_base "$found"; then
    exact=true
  elif fetch_stored "${WARMSTART_NAME:-}" "$pointer" && grown_from_base "$pointer"; then
    fetch_stored "codeboarding-base-$(json_field "$pointer/metadata.json" commit)-$(json_field "$pointer/metadata.json" tree)" "$found" || true
  fi
  [ -f "$found/analysis.json" ] && grown_from_base "$found" && seed_source=pr-chain
fi
if [ "$seed_source" = pr-chain ]; then
  commit="$(json_field "$found/metadata.json" commit)"
  replace_state "$found" "$state" "$CHECKOUT_DIR"
  echo "::notice::Continuing from this pull request's analysis of ${commit:0:7}."
else
  replace_state "$(dirname "$BASE_ANALYSIS_PATH")" "$state" "$CHECKOUT_DIR"
fi

UPDATED_FROM="$(analysis_digest "$state/analysis.json")"
export UPDATED_FROM
unset GIT_TOKEN
# A failed run stores what static analysis it finished, for the next one.
if ! result="$("$ACTION_PATH/scripts/action/analyze.sh" head "$CHECKOUT_DIR" "$state")"; then
  stage "$state" head "${HEAD_NAME:-}" false
  exit 1
fi
if [ "$exact" != true ] || ! grep -qx analysis_mode=unchanged <<< "$result"; then
  stage "$state" head "${HEAD_NAME:-}" true
fi

{
  echo "$result"
  echo "seed_source=$seed_source"
} >> "$GITHUB_OUTPUT"
