#!/usr/bin/env bash
# Downloads what the interface store holds for each side the interface step reads
# (interface_step in remote_features.py): the final answer, stored under the side's
# name, into STORED_DIR/<side>/final, and the newest one that was not, stored under
# <name>-partial, into STORED_DIR/<side>/partial. BASE_NAME and HEAD_NAME name the
# sides; a side without a name is not stored and so not fetched. Each is fetched by
# fetch-state.sh as an optional fetch: the step reads without what it could not get.
set -euo pipefail
rm -rf "${STORED_DIR:?}"
for side in "base:${BASE_NAME:-}" "head:${HEAD_NAME:-}"; do
  role="${side%%:*}" name="${side#*:}"
  [ -n "$name" ] || continue
  # The step's outputs say nothing about these fetches.
  for kind in final partial; do
    suffix=""
    [ "$kind" = final ] || suffix="-partial"
    ARTIFACT_NAME="$name$suffix" DEST="$STORED_DIR/$role/$kind" GITHUB_OUTPUT='' OPTIONAL=true \
      "$(dirname "$0")/fetch-state.sh"
  done
done
