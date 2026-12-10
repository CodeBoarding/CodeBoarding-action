#!/usr/bin/env bash
# Lays out what the next upload stores: the analysis an analysis step left in
# STATE_DIR, under the label it wrote (label in analysis-state.sh) for KIND and NAME.
# A step of its own, so it runs even when the analysis step failed, timed out or was
# cancelled: OK says whether Core finished. Without that, only the static analysis
# is stored, as NAME-partial, for the next run that builds this commit from nothing,
# since any analysis.json there is the seed's; with none, nothing is. Nothing either
# when the analysis step said the stored one is still current (CURRENT), or never got
# as far as Core (no label). Outputs store_name.
set -euo pipefail
dest="$STAGE_DIR/$KIND" label="$STAGE_DIR/$KIND-metadata.json" name="${NAME:-}"
rm -rf "$dest"
[ "${CURRENT:-false}" != true ] && [ -n "$name" ] && [ -d "$STATE_DIR" ] && [ -f "$label" ] || exit 0
cp -a "$STATE_DIR" "$dest"
# Run logs and lock files are the engine's scratch, not analysis state, and every
# fetch pays for them. Health config stays: a run seeded from this reads it.
rm -rf "$dest/logs"
find "$dest" -name '*.lock' -delete
if [ "${OK:-false}" != true ]; then
  rm -f "$dest/analysis.json"
  [ -f "$dest/static_analysis.pkl" ] || { rm -rf "$dest"; exit 0; }
  name="$name-partial"
fi
mv "$label" "$dest/metadata.json"
echo "store_name=$name" >> "$GITHUB_OUTPUT"
