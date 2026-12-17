#!/usr/bin/env bash
# Copies Core's persisted artifacts, and the analysed commit's interface, into .codeboarding, and prints
# each path it installs or removes for delivery to stage. INTERFACE is the interface step's state
# (read, off or failed); REPOSITORY and ANALYZED_SHA name the commit an error document is stored for.
set -euo pipefail
# Stdout is captured by the caller, so the error goes to stderr; the reason goes
# to the step's outputs for the job summary.
fail() { echo "::error::$1" >&2; echo "failure_reason=$1" >> "${GITHUB_OUTPUT:-/dev/null}"; exit 1; }
output="$CHECKOUT_DIR/.codeboarding"
mkdir -p "$output"
# Core exposes one canonical manifest. Read from the action's directory, never the
# analyzed repository's, which may have an infra package of its own.
manifest="$(cd "$ACTION_PATH" && python3 - <<'PY'
from infra.constants import ANALYSIS_FILENAME, PERSISTED_ANALYSIS_ARTIFACT_FILENAMES as artifacts
print(ANALYSIS_FILENAME)
print(*artifacts, sep="\n")
PY
)" || fail "Could not read Core's persisted artifact manifest."
[ -n "$manifest" ] || fail "Core's persisted artifact manifest is empty."
# Read into an array without mapfile, which needs bash 4: macOS ships bash 3.2,
# so mapfile made this script, and its tests, unrunnable for local development.
manifest_entries=()
while IFS= read -r entry; do
  manifest_entries+=("$entry")
done <<< "$manifest"
required="${manifest_entries[0]}"
artifacts=("${manifest_entries[@]:1}")
[ -f "$ANALYSIS_DIR/$required" ] || fail "Core did not produce $required."

installed=0
for name in "${artifacts[@]}"; do
  source="$ANALYSIS_DIR/$name"
  target="$output/$name"
  if [ -f "$source" ]; then
    cp "$source" "$target"
    installed=$((installed + 1))
  elif [ -e "$target" ]; then
    rm -f "$target"
  fi
  printf '%s\n' "$target"
done

# The engine writes a health report on every run, full or incremental. Install it
# beside the analysis so the extension and webview can read warnings without
# regenerating, and remove a stale one when a run produced none.
health_source="$ANALYSIS_DIR/health/health_report.json"
health_target="$output/health/health_report.json"
if [ -f "$health_source" ]; then
  mkdir -p "$output/health"
  cp "$health_source" "$health_target"
elif [ -e "$health_target" ]; then
  rm -f "$health_target"
fi
printf '%s\n' "$health_target"

# The analysed commit's interface, or the error document stored when the service gave none:
# remote_features.py sync writes it beside the analysis directory, not in it, so it is never one a seed
# carried over from another commit. A step that tried and stopped before writing either (INTERFACE=failed,
# a crash) gets an error document here, so the commit never keeps an older commit's interface. A run that
# did not ask (off) removes the last one. The error document's notice goes to stderr: stdout is the path list.
interface_source="$(dirname "$ANALYSIS_DIR")/interface.json"
interface_target="$output/interface.json"
if [ -f "$interface_source" ]; then
  cp "$interface_source" "$interface_target"
elif [ "$INTERFACE" = failed ]; then
  python3 "$ACTION_PATH/scripts/remote_features.py" interface-error "$interface_target" \
    "$REPOSITORY" "$ANALYZED_SHA" "the interface step stopped before storing a result" >&2
elif [ -e "$interface_target" ]; then
  rm -f "$interface_target"
fi
printf '%s\n' "$interface_target"
echo "installed=$installed" >> "$GITHUB_OUTPUT"
