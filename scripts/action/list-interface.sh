#!/usr/bin/env bash
# Lists what a commit offers to other repositories and uses of them (repo_interface.py), starting
# from the last list on the analysis branch and reading only what changed since.
#
#   list-interface.sh sync     the synced commit's list, beside the analysis directory, for
#                              deliver-sync.sh to commit with the analysis. When it cannot be made,
#                              the last one stays: it names the commit it describes, and the next
#                              sync continues from it.
#   list-interface.sh review   the merge base's and the head's, in the review artifact. What differs
#                              between them is what the pull request changes for other repositories.
#                              With no list on the analysis branch there is nothing to start from,
#                              and a review never makes the first one, nor one from scratch.
set -euo pipefail
# shellcheck source=scripts/action/analysis-state.sh
source "$(dirname "$0")/analysis-state.sh"
# shellcheck source=scripts/action/codeboarding-baseline.sh
source "$(dirname "$0")/codeboarding-baseline.sh"

# Writes the list of the commit checked out at $1 to $2, updated from the list at $3 when there is one.
# Any further arguments go to repo_interface.py.
list() {
  local checkout="$1" output="$2" last="$3" listed previous=()
  shift 3
  if [ -f "$last" ]; then
    previous=(--previous "$last")
    # The checkout is shallow, and what changed is read from git.
    listed="$(json_field "$last" commit)"
    [ -z "$listed" ] || fetch_commit "$REPOSITORY" "$listed" ||
      echo "::notice::${listed:0:7}, which the last list describes, is not in the repository any more."
  fi
  # The model's process never sees the token.
  env -u GIT_TOKEN timeout "$LIST_TIMEOUT" python3 -u "$ACTION_PATH/scripts/repo_interface.py" \
    "$checkout" "$output" ${previous[@]+"${previous[@]}"} "$@" && return
  echo "::warning::Could not list what this repository offers and uses. The analysis is not affected."
  return 1
}

if [ "$1" = sync ]; then
  LIST_TIMEOUT="${LIST_TIMEOUT:-1200}"
  output="$RUNNER_TEMP/codeboarding-sync/interface.json" last="$RUNNER_TEMP/codeboarding-sync/latest/interface.json"
  [ ! -f "$last" ] || cp "$last" "$output"
  list "$CHECKOUT_DIR" "$output" "$last" || true
  exit 0
fi

LIST_TIMEOUT="${LIST_TIMEOUT:-300}"
work="$RUNNER_TEMP/codeboarding-interface"
rm -rf "$work"
mkdir -p "$work" "$ARTIFACT_DIR/closed"
baseline_index "$REPOSITORY"
# The merge base's own list, else the newest of the base branch, else the newest of any: a list can be
# updated from any commit, whichever side of the merge base it is on.
last=""
while read -r entry; do
  if fetch_commit "$REPOSITORY" "$entry" &&
    git -C "$CHECKOUT_DIR" show "$entry:.codeboarding/interface.json" > "$work/last.json" 2>/dev/null; then
    last="$work/last.json"
    break
  fi
done < <(awk -v sha="$MERGE_BASE_SHA" -v branch="$BASE_REF" \
  '$2 == sha && !own {own = $1} $3 == branch && !newest {newest = $1} !any {any = $1}
   END {n = split(own " " newest " " any, e, " "); for (i = 1; i <= n; i++) if (!seen[e[i]]++) print e[i]}' "$BASELINE_INDEX")
if [ -z "$last" ]; then
  echo "::notice::No sync has listed what this repository offers and uses yet, so this review does not say what it changes for other repositories."
  exit 0
fi
fetch_commit "$REPOSITORY" "$MERGE_BASE_SHA"
git -C "$CHECKOUT_DIR" worktree add -q --force --detach "$work/base" "$MERGE_BASE_SHA"
trap 'git -C "$CHECKOUT_DIR" worktree remove --force "$work/base"' EXIT
if list "$work/base" "$work/base.json" "$last" --update-only &&
  list "$CHECKOUT_DIR" "$work/head.json" "$work/base.json" --update-only; then
  cp "$work/base.json" "$ARTIFACT_DIR/closed/interface.base.json"
  cp "$work/head.json" "$ARTIFACT_DIR/closed/interface.json"
fi
