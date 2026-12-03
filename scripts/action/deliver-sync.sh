#!/usr/bin/env bash
# Installs generated state and delivers it to the analysis branch, or, when there
# is none, commits it to the synced branch itself.
set -euo pipefail
cd "$CHECKOUT_DIR"
# shellcheck disable=SC2153 # REPOSITORY comes from the step's env.
REMOTE="${GITHUB_SERVER_URL%/}/${REPOSITORY}.git"
ASKPASS="$RUNNER_TEMP/codeboarding-git-askpass.sh"
GENERATED_PATHS="$RUNNER_TEMP/codeboarding-sync-paths"
BASE_SHA="$(git rev-parse HEAD)"
cat > "$ASKPASS" <<'SH'
#!/bin/sh
case "$1" in
  *Username*) echo x-access-token ;;
  *Password*) printf '%s\n' "$GITHUB_TOKEN" ;;
esac
SH
chmod 700 "$ASKPASS"
export GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0
trap 'rm -f "$ASKPASS"' EXIT
# baseline_sha is the commit written on top of the analyzed one, set only when
# in_place writes one. It differs only in .codeboarding files the fingerprint
# ignores, so the analysis is published under it too: a pull request opened
# either side of it still gets an exact hit.
emit_result() {
  printf 'files_written=%s\ncommitted=%s\nbaseline_sha=%s\n' "$1" "$2" "${3:-}" >> "$GITHUB_OUTPUT"
}
classify_push_failure() {
  local expected="$1" branch="$2" push_output="$3" current
  current="$(git ls-remote "$REMOTE" "refs/heads/$branch" | awk '{print $1; exit}')"
  [ "$current" != "$(git rev-parse HEAD)" ] || return 0
  if [ "$current" != "$expected" ]; then
    emit_result "$files_written" false
    echo "::notice::A newer run updated $branch; leaving it untouched."
    exit 0
  fi
  if refused_by_rule "$push_output"; then
    # Only the default branch's analysis can live on codeboarding/baseline.
    if [ "$branch" = "${DEFAULT_BRANCH:-}" ]; then
      baseline_fail "GitHub refused the push to $branch: a ruleset or branch protection covers it. Remove \`codeboarding_analysis_location: in_place\` from both CodeBoarding jobs, and sync saves the analysis to \`codeboarding/baseline\`, a branch of its own: https://github.com/CodeBoarding/CodeBoarding-action#keep-the-baseline-current"
    fi
    baseline_fail "GitHub refused the push to $branch: a ruleset or branch protection covers it. Add GitHub Actions (or the CodeBoarding app, if github_token is its token) as a bypass actor: https://github.com/CodeBoarding/CodeBoarding-action#keep-the-analysis-on-the-code-branch"
  fi
  baseline_fail "Could not push the CodeBoarding baseline to $branch."
}

# shellcheck source=scripts/action/codeboarding-baseline.sh
source "$ACTION_PATH/scripts/action/codeboarding-baseline.sh"
if [ -n "${BASELINE_BRANCH:-}" ]; then
  # The synced branch is never written from here, so its old copy can only be pointed out.
  if git ls-files --error-unmatch .codeboarding/analysis.json >/dev/null 2>&1; then
    echo "::warning::$SYNCED_BRANCH still has an old analysis in .codeboarding/ that sync no longer updates; it is saved to $BASELINE_BRANCH now. You can delete it from $SYNCED_BRANCH, keeping .codeboarding/.codeboardingignore and the health configuration."
  fi
  save_to_codeboarding_baseline
fi

"$ACTION_PATH/scripts/action/install-sync.sh" > "$GENERATED_PATHS"
stage_paths=()
while IFS= read -r path; do
  if [ -e "$path" ] || git ls-files --error-unmatch "$path" >/dev/null 2>&1; then
    stage_paths+=("$path")
  fi
done < "$GENERATED_PATHS"
git config user.name 'codeboarding-review[bot]'
git config user.email 'codeboarding-review[bot]@users.noreply.github.com'
git add -f -A -- "${stage_paths[@]}"

files_written="$(find "$CHECKOUT_DIR/.codeboarding" -maxdepth 1 -type f \
  \( -name analysis.json -o -name fingerprint.json -o -name static_analysis.pkl -o -name static_analysis.sha \
  -o -name codeboarding_version.json \) | wc -l)"

git fetch "$REMOTE" "$SYNCED_BRANCH"
remote_sha="$(git rev-parse FETCH_HEAD)"
if [ "$remote_sha" != "$BASE_SHA" ]; then
  emit_result "$files_written" false
  echo "::notice::$SYNCED_BRANCH advanced during analysis; a newer run should update its baseline."
  exit 0
fi

# The -I filters keep a run that changed nothing from committing: analysis.json
# carries generated_at and health_report.json carries timestamp, both rewritten
# every run. Dropping either filter turns every sync into a commit.
if git diff --cached --quiet || git diff --cached --quiet -I '"generated_at"' -I '"timestamp"'; then
  git reset -q
  emit_result "$files_written" false
  echo "::notice::The CodeBoarding baseline is unchanged."
  exit 0
fi

git commit -m 'chore(codeboarding): sync analysis baseline' >/dev/null

push_status=0
push_output="$(git push "$REMOTE" "HEAD:refs/heads/$SYNCED_BRANCH" 2>&1)" || push_status=$?
echo "$push_output" >&2
[ "$push_status" = 0 ] || classify_push_failure "$BASE_SHA" "$SYNCED_BRANCH" "$push_output"
emit_result "$files_written" true "$(git rev-parse HEAD)"
