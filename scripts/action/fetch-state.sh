#!/usr/bin/env bash
# Downloads the newest stored artifact named ARTIFACT_NAME into DEST. A miss, an
# expired artifact or a token without actions:read leave DEST absent, and the caller
# looks elsewhere; an API error that persists fails, since looking elsewhere can end
# in a paid analysis from scratch. Outputs artifact_id, and renew when
# RENEW_WITHIN_DAYS is set. OPTIONAL=true is for a fetch the run does as well
# without (the interface store): a miss says nothing, and an API error is one plain
# line rather than a failure.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"

# Cleared on every path. These destinations are fixed, so a second use of the
# action in one job would otherwise inherit the first one's files.
rm -rf "${DEST:?}"
[ -n "${ARTIFACT_NAME:-}" ] || exit 0

optional="${OPTIONAL:-false}"
# Fails, or for an optional fetch says why it goes on without the artifact.
give_up() {
  [ "$optional" = true ] || fail "$1 Re-run the job."
  echo "Going on without $ARTIFACT_NAME: $1"
  exit 0
}

listing="$(list_artifacts "$ARTIFACT_NAME" 10)" || give_up "Could not list the stored analyses in $REPOSITORY."
read -r _ selected _ expires _ <<< "$listing" || true
if [ -z "${selected:-}" ]; then
  [ "$optional" = true ] || echo "::notice::No stored $ARTIFACT_NAME to reuse."
  exit 0
fi

# A review artifact references a base by id for its whole retention, so say when
# this one would expire first and the caller can store it again.
if [ -n "${RENEW_WITHIN_DAYS:-}" ] && [ -n "${GITHUB_OUTPUT:-}" ]; then
  renew="$(python3 -c 'import datetime,sys
expires = datetime.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
horizon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=int(sys.argv[2]))
print("true" if expires < horizon else "false")' "$expires" "$RENEW_WITHIN_DAYS" 2>/dev/null || echo false)"
  echo "renew=$renew" >> "$GITHUB_OUTPUT"
fi

archive="$RUNNER_TEMP/$ARTIFACT_NAME.zip"
status=0
api_to "$archive" "repos/$REPOSITORY/actions/artifacts/$selected/zip" || status=$?
if [ "$status" != 0 ]; then
  rm -f "$archive"
  # Listed a moment ago, so a denial is the artifact expiring or being deleted since.
  [ "$status" = 3 ] || give_up "Could not download $ARTIFACT_NAME from $REPOSITORY."
  echo "::warning::$ARTIFACT_NAME is gone since it was listed."
  exit 0
fi

mkdir -p "$DEST"
# Which one was used, not just which name was asked for: two artifacts can share a
# name and disagree, since the engine is not deterministic.
[ -z "${GITHUB_OUTPUT:-}" ] || echo "artifact_id=$selected" >> "$GITHUB_OUTPUT"
if ! unzip -qo "$archive" -d "$DEST"; then
  echo "::warning::$ARTIFACT_NAME could not be unpacked."
  rm -rf "${DEST:?}"
fi
rm -f "$archive"
