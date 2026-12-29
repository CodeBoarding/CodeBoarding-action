#!/usr/bin/env bash
# Renders the base/head analysis diff and outputs its Mermaid path and change counts.
set -euo pipefail
BASE_ANALYSIS="$BASE_ANALYSIS_PATH"
HEAD_ANALYSIS="$HEAD_ANALYSIS_PATH"
if [ -z "$BASE_ANALYSIS" ] || [ ! -f "$BASE_ANALYSIS" ]; then
  echo "::error::Review baseline missing."
  exit 1
fi
if [ -z "$HEAD_ANALYSIS" ] || [ ! -f "$HEAD_ANALYSIS" ]; then
  echo "::error::Review head analysis missing."
  exit 1
fi
DIAGRAM_OUT="${RUNNER_TEMP}/diagram.md"
META="${RUNNER_TEMP}/diagram_meta.json"
# The diff itself too: the review comment draws the diagram again once the Flow review has marked
# where its risks start, which is only known after the artifact this step's counts go into.
DIFF_JSON="${RUNNER_TEMP}/diagram_diff.json"
DIFF="$(python3 "$ACTION_PATH/scripts/diff_to_mermaid.py" --base "$BASE_ANALYSIS" --head "$HEAD_ANALYSIS" --out "$DIAGRAM_OUT" --direction LR --render-depth 1 --diff-out "$DIFF_JSON")"
printf '%s' "$DIFF" > "$META"

read -r N_CHANGED TRUNCATED RENDERED EMPTY ANALYSED_FILES_CHANGED < <(jq -r '[.n_changed, .truncated, .rendered, .empty, (.analysed_files_changed // "unknown")] | @tsv' "$META")
[ "$RENDERED" = true ] || [ "$EMPTY" = true ] || { echo "::error::The architecture diff is too large to render."; exit 1; }
{
  echo "diagram_md=$DIAGRAM_OUT"
  echo "diff_json=$DIFF_JSON"
  echo "n_changed=$N_CHANGED"
  echo "truncated=$TRUNCATED"
  echo "analysed_files_changed=$ANALYSED_FILES_CHANGED"
} >> "$GITHUB_OUTPUT"
