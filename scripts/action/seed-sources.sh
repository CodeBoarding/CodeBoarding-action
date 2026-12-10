# shellcheck shell=bash
# Where an analysis to continue from can come from. Sourced, not run.
#
# Each from_* function fills a state directory with an analysis to continue from
# and returns 0, or leaves it alone and returns 1. Core works out what changed
# since, so any analysis of any commit is a valid seed; they differ in how much is
# left to redo.
HERE="$(dirname "${BASH_SOURCE[0]}")"
# shellcheck source=scripts/action/analysis-state.sh
source "$HERE/analysis-state.sh"
# shellcheck source=scripts/action/codeboarding-baseline.sh
source "$HERE/codeboarding-baseline.sh"

# Downloads stored artifact $1 into $2 through fetch-state.sh, true when it arrived.
fetch_stored() {
  GITHUB_OUTPUT="" ARTIFACT_NAME="$1" DEST="$2" "$HERE/fetch-state.sh" >&2
  [ -d "$2" ]
}

# The analysis in_place sync committed under .codeboarding/ on the branch itself.
from_committed_baseline() {
  local checkout="$1" state="$2"
  [ -z "${BASELINE_BRANCH:-}" ] && [ -f "$checkout/.codeboarding/analysis.json" ] || return 1
  replace_state "$checkout/.codeboarding" "$state" "$checkout"
  echo "::notice::Starting from the analysis committed on this branch."
}

# Seeds $4 from the analysed commit of branch $3 that differs from commit $2 in the
# fewest files, older or newer: the newest entries on the analysis branch, which
# win ties, and the stored analyses in the newest listing pages. Only trees are
# compared (fetch_trees). Keeps checkout $5's user configuration.
from_nearest() {
  local repository="$1" target="$2" branch="$3" state="$4" config_from="$5" candidates ranked
  local commit kind locator count found="$RUNNER_TEMP/codeboarding-nearest"
  baseline_index "$repository"
  candidates="$({
    awk -v branch="$branch" '$3 == branch {print $2, "entry", $2}' "$BASELINE_INDEX" | head -n 10
    [ -z "${BASE_NAME:-}" ] || list_artifacts "" 2 | awk '{print $3}' |
      sed -nE 's/^codeboarding-base-([0-9a-f]{40})-[0-9a-f]{40}$/\1 artifact &/p' | head -n 20
  } | awk '!seen[$1]++')"
  [ -n "$candidates" ] || return 1
  # shellcheck disable=SC2046 # one commit per word
  fetch_trees "$repository" "$target" $(awk '{print $1}' <<< "$candidates")
  git -C "$TREES" cat-file -e "$target^{commit}" 2>/dev/null || return 1
  # .codeboarding/ is analysis output, which a committed baseline puts in the tree.
  ranked="$(while read -r commit kind locator; do
    git -C "$TREES" cat-file -e "$commit^{commit}" 2>/dev/null || continue
    count="$(git -C "$TREES" diff --no-renames --name-only "$commit" "$target" -- . ':(exclude).codeboarding' | wc -l)"
    echo "$(( count )) $kind $locator $commit"
  done <<< "$candidates" | sort -s -n -k1,1)"
  while read -r count kind locator commit; do
    case "$kind" in
      entry) from_codeboarding_baseline "$repository" "$state" "$config_from" 2 "$commit" || continue ;;
      artifact)
        # Only the branch's own analyses: of a commit it contains, and not a pull
        # request's head, which holds work the branch never took even when its
        # merge commit is on the branch. Checked from the best down, so only what
        # is ranked above the winner is downloaded.
        [ "$(api "repos/$repository/compare/$commit...$branch" --jq .behind_by 2>/dev/null)" = 0 ] || continue
        fetch_stored "$locator" "$found" && [ -f "$found/analysis.json" ] && [ -f "$found/metadata.json" ] &&
          [ -z "$(json_field "$found/metadata.json" pr_number)" ] || continue
        replace_state "$found" "$state" "$config_from"
        ;;
      *) continue ;;
    esac
    echo "::notice::Starting from the analysis of ${commit:0:7}, $count file(s) away from ${target:0:7}."
    return 0
  done <<< "$ranked"
  return 1
}

# The static analysis a failed run kept of the commit stored analysis $1 describes,
# or nothing; either way $2 is ready for an analysis from scratch.
from_partial() {
  local found="$RUNNER_TEMP/codeboarding-partial"
  if [ -n "$1" ] && fetch_stored "$1-partial" "$found"; then
    replace_state "$found" "$2" "$3"
    echo "::notice::Analyzing from scratch, reusing the static analysis a failed run kept."
  else
    keep_user_config "$3" "$2"
    echo "::notice::No stored analysis to start from; analyzing from scratch."
  fi
}
