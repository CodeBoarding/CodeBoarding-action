# shellcheck shell=bash
# The analysis branch (codeboarding_analysis_location: codeboarding_branch, BASELINE_BRANCH
# here, codeboarding/baseline): an orphan branch holding one commit per sync, each with trailers naming the
# commit it analysed (CodeBoarding-Source), the branch that commit is on
# (CodeBoarding-Branch) and the configuration it ran under (CodeBoarding-Config).
# Sync writes it; sync and review read it. Sourced, not run; needs analysis-state.sh.

# How far below a commit a reader looks for an entry describing it or an ancestor.
CATCHUP_BOUND="${CATCHUP_BOUND:-100}"
BASELINE_BRANCH_DEPTH="${BASELINE_BRANCH_DEPTH:-100}"

# Fails the run with a reason the review comment and the sync summary repeat.
baseline_fail() {
  echo "::error::$1"
  echo "failure_reason=$1" >> "$GITHUB_OUTPUT"
  exit 1
}

# True when git push output $1 is GitHub refusing a branch rule: GH006 is classic
# branch protection, GH013 a ruleset.
refused_by_rule() { grep -qiE 'protected branch|GH006|GH013|rule violation' <<< "$1"; }

# Returns 0 when branch $2 (BASELINE_BRANCH by default) exists in repository $1 and
# 2 when it does not. Any other failure is retried once, so one network blip does
# not fail the run.
baseline_branch_exists() {
  local repository="$1" branch="${2:-$BASELINE_BRANCH}" auth status
  auth="$(printf 'x-access-token:%s' "${GIT_TOKEN:-}" | base64 -w0)"
  for attempt in 1 2; do
    status=0
    git -c "http.extraheader=AUTHORIZATION: basic $auth" ls-remote --exit-code \
      "${GITHUB_SERVER_URL%/}/${repository}.git" "refs/heads/$branch" >/dev/null || status=$?
    case "$status" in
      0 | 2) return "$status" ;;
    esac
    [ "$attempt" = 2 ] || sleep "${BASELINE_RETRY_DELAY:-2}"
  done
  baseline_fail "Could not read $branch from $repository. Check that github_token can read the repository."
}

# ---- Reading ----

# Lists the branch's entries as "<branch commit> <source sha> <config>", newest
# first; an entry without a config has none to compare. Fetched without blobs
# into a scratch repository: the lookup needs messages, and a hundred pickles
# would cost more than it saves.
codeboarding_baseline_index() {
  local repository="$1" scratch="$RUNNER_TEMP/codeboarding-baseline-index.git" auth
  rm -rf "$scratch"
  git init -q --bare "$scratch"
  auth="$(printf 'x-access-token:%s' "${GIT_TOKEN:-}" | base64 -w0)"
  git -C "$scratch" -c "http.extraheader=AUTHORIZATION: basic $auth" fetch -q --filter=blob:none \
    --depth="$BASELINE_BRANCH_DEPTH" "${GITHUB_SERVER_URL%/}/${repository}.git" "refs/heads/$BASELINE_BRANCH" || return 1
  git -C "$scratch" log --format='%H %(trailers:key=CodeBoarding-Source,valueonly,separator=%x20) %(trailers:key=CodeBoarding-Config,valueonly,separator=%x20)' FETCH_HEAD |
    awk 'NF >= 2 {print $1, $2, (NF >= 3 ? $3 : "-")}'
}

# Seeds $3 from the branch's entry for $2, or for its nearest first-parent
# ancestor, made under this run's configuration: the trailer pins it the way the
# name pins a saved artifact, and without a configuration hash no entry is
# trusted. Keeps checkout $4's user configuration. Sets SEED_SHA to the commit
# the seed describes.
from_codeboarding_baseline() {
  local repository="$1" tip="$2" state="$3" config_from="$4" index commit entry="" scratch="$RUNNER_TEMP/codeboarding-baseline-restore"
  local status=0
  [ -n "${BASELINE_BRANCH:-}" ] || return 1
  [ -n "${CFG_HASH:-}" ] || return 1
  # A branch that does not exist yet is a miss: the first sync creates it. Any other
  # failure to read it is an error, not a reason to quietly analyze from scratch.
  baseline_branch_exists "$repository" || status=$?
  if [ "$status" = 2 ]; then
    echo "::notice::$BASELINE_BRANCH does not exist yet; the first sync creates it."
    return 1
  fi
  index="$(codeboarding_baseline_index "$repository")" ||
    baseline_fail "Could not fetch $BASELINE_BRANCH from $repository."
  if [ -z "$index" ]; then
    # A code branch, as when a review into another branch names the one that holds the analysis.
    echo "::warning::$BASELINE_BRANCH is not a CodeBoarding analysis branch, so its analysis is not read here."
    return 1
  fi
  fetch_commit "$repository" "$tip" "$(( CATCHUP_BOUND + 1 ))" ||
    baseline_fail "Could not fetch the history of ${tip:0:7} to look for its analysis."
  for commit in $(git -C "$CHECKOUT_DIR" rev-list --first-parent --max-count=$(( CATCHUP_BOUND + 1 )) "$tip" 2>/dev/null); do
    entry="$(awk -v source="$commit" -v cfg="$CFG_HASH" '$2 == source && $3 == cfg {print $1; exit}' <<< "$index")"
    [ -z "$entry" ] || break
  done
  if [ -z "$entry" ]; then
    echo "::notice::$BASELINE_BRANCH has no analysis of ${tip:0:7} or its last $CATCHUP_BOUND ancestors made with this configuration."
    return 1
  fi
  # The entry is known to exist from here on, so failing to read it is an error.
  fetch_commit "$repository" "$entry" ||
    baseline_fail "Could not fetch the analysis ${entry:0:7} from $BASELINE_BRANCH."
  rm -rf "$scratch"
  mkdir -p "$scratch"
  git -C "$CHECKOUT_DIR" archive "$entry" .codeboarding | tar -x -C "$scratch" ||
    baseline_fail "Could not extract the analysis ${entry:0:7} from $BASELINE_BRANCH."
  # source.json is provenance, not engine state.
  rm -f "$scratch/.codeboarding/source.json"
  compatible_state "$scratch/.codeboarding" || return 1
  replace_state "$scratch/.codeboarding" "$state" "$config_from"
  # shellcheck disable=SC2034 # read by the scripts that source this file
  SEED_SHA="$commit"
  echo "::notice::Starting from the analysis of ${commit:0:7} saved on $BASELINE_BRANCH."
}

# ---- Writing ----

# Saves the analysis installed by install-sync.sh as one fast-forward commit on
# BASELINE_BRANCH, never writing to the synced branch. Called by deliver-sync.sh,
# whose REMOTE, BASE_SHA and emit_result it uses; always exits.
save_to_codeboarding_baseline() {
  local branch="$BASELINE_BRANCH" tree="$RUNNER_TEMP/codeboarding-baseline-tree"
  local index="$RUNNER_TEMP/codeboarding-baseline-index" git_dir files interface failed new_tree tip tip_source parent commit push_output now
  git_dir="$(git rev-parse --absolute-git-dir)"
  rm -rf "$tree" "$index"
  mkdir -p "$tree"
  CHECKOUT_DIR="$tree" "$ACTION_PATH/scripts/action/install-sync.sh" > /dev/null
  # The analysed commit's interface, when this run read one: remote_features.py sync writes it beside the
  # analysis directory, not in it, so it is never one a seed carried over from another commit. When it
  # tried and could not, it writes interface.failed there instead.
  interface="$(dirname "$ANALYSIS_DIR")/interface.json"
  failed="$(dirname "$ANALYSIS_DIR")/interface.failed"
  [ ! -f "$interface" ] || cp "$interface" "$tree/.codeboarding/interface.json"
  # Engine output is never edited; which commit it describes, and under which
  # configuration, lives here and in the commit's trailers only.
  python3 -c 'import datetime,json,os,sys
json.dump({
    "schema": 1,
    "synced_branch": os.environ["SYNCED_BRANCH"],
    "source_sha": sys.argv[2],
    "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "engine_version": os.environ.get("ENGINE_VERSION", ""),
    "config": os.environ.get("CFG_HASH", ""),
}, open(sys.argv[1], "w"), indent=2)' "$tree/.codeboarding/source.json" "$BASE_SHA"
  write_tree() {
    GIT_INDEX_FILE="$index" git --git-dir="$git_dir" --work-tree="$tree" -C "$tree" add -A -f .codeboarding
    new_tree="$(GIT_INDEX_FILE="$index" git --git-dir="$git_dir" write-tree)"
    # source.json is provenance, not a file the engine wrote.
    files="$(find "$tree/.codeboarding" -maxdepth 1 -type f ! -name source.json | wc -l | tr -d ' ')"
  }
  write_tree
  git config user.name 'codeboarding-review[bot]'
  git config user.email 'codeboarding-review[bot]@users.noreply.github.com'
  # Readers trust only entries made under their own configuration.
  [ -n "${CFG_HASH:-}" ] || baseline_fail "No configuration hash to record with the analysis."
  local trailers=(-m "CodeBoarding-Source: $BASE_SHA
CodeBoarding-Branch: $SYNCED_BRANCH
CodeBoarding-Config: $CFG_HASH")

  # Two tries: a concurrent sync that moved the branch for an older commit is
  # built on top of once. A second move means a newer run is handling it.
  # The synced branch moving on during the analysis is no reason to drop it:
  # entries are keyed by the commit they describe, and a branch that merges
  # faster than sync runs would otherwise never be saved.
  for _ in 1 2; do
    tip="" parent=()
    if [ -n "$(git ls-remote "$REMOTE" "refs/heads/$branch")" ]; then
      git fetch -q --depth=1 "$REMOTE" "refs/heads/$branch"
      # The parent is what was fetched, not what ls-remote saw: the branch may move in between.
      tip="$(git rev-parse FETCH_HEAD)"
      tip_source="$(git log -1 --format='%(trailers:key=CodeBoarding-Source,valueonly)' "$tip" | tr -d '[:space:]')"
      # Building on any other branch would leave it holding nothing but .codeboarding/.
      if [ -z "$tip_source" ] || [ "$(git ls-tree --name-only "$tip")" != .codeboarding ]; then
        baseline_fail "$branch already exists and is not a CodeBoarding baseline branch, so sync will not write to it. Rename that branch, or set codeboarding_analysis_location: in_place."
      fi
      parent=(-p "$tip")
      # A run whose interface step failed (the service down, say) keeps the branch's last one rather than
      # dropping it: other repositories' pull requests read it to find this one as a consumer. It names
      # the commit it describes, so a reader can tell it is older than the analysis beside it. A run that
      # did not ask (the workflow turned it off) drops it. On a second try the tip is another commit, so a
      # copy from the first goes when this tip holds none.
      if [ ! -f "$interface" ]; then
        if [ -f "$failed" ] &&
          git show "$tip:.codeboarding/interface.json" > "$tree/.codeboarding/interface.json" 2>/dev/null; then
          echo "Interface: reading it failed this run; keeping the one already on $branch."
        else
          rm -f "$tree/.codeboarding/interface.json"
        fi
        write_tree
      fi
      # interface.json is one line, and a name it lists may be "timestamp": compared whole.
      if [ "$tip_source" = "$BASE_SHA" ] &&
        git diff --quiet -I '"generated_at"' -I '"timestamp"' "$tip" "$new_tree" -- . ':!.codeboarding/interface.json' &&
        git diff --quiet "$tip" "$new_tree" -- .codeboarding/interface.json; then
        emit_result "$files" false
        echo "::notice::$branch already holds this analysis of $SYNCED_BRANCH @${BASE_SHA:0:7}."
        exit 0
      fi
      # The tip is the latest diagram, so an older analysis never replaces a newer one.
      if [ "$tip_source" != "$BASE_SHA" ]; then
        git fetch -q --depth="$(( CATCHUP_BOUND + 1 ))" "$REMOTE" "$SYNCED_BRANCH"
        if git merge-base --is-ancestor "$BASE_SHA" "$tip_source" 2>/dev/null; then
          emit_result "$files" false
          echo "::notice::$branch already holds the analysis of a newer commit, ${tip_source:0:7}; leaving it."
          exit 0
        fi
      fi
    fi
    commit="$(git commit-tree "$new_tree" ${parent[@]+"${parent[@]}"} \
      -m "chore(codeboarding): diagram of $SYNCED_BRANCH @${BASE_SHA:0:7}" "${trailers[@]}")"
    # Never forced: the parent is the tip just read, so this only ever fast-forwards.
    if push_output="$(git push -q "$REMOTE" "$commit:refs/heads/$branch" 2>&1)"; then
      emit_result "$files" true
      exit 0
    fi
    echo "$push_output" >&2
    if refused_by_rule "$push_output"; then
      baseline_fail "GitHub refused the push to $branch: a ruleset or branch protection covers it. Add GitHub Actions (or the CodeBoarding app, if github_token is its token) as a bypass actor: https://github.com/CodeBoarding/CodeBoarding-action/blob/main/docs/COMMIT_STRATEGY.md#the-baseline-branch"
    fi
    now="$(git ls-remote "$REMOTE" "refs/heads/$branch" | awk '{print $1; exit}')"
    if [ "$now" = "$tip" ]; then
      baseline_fail "GitHub refused the push to $branch. Check that github_token may push to it and that no branch rule covers it."
    fi
  done
  emit_result "$files" false
  echo "::notice::Another sync keeps updating $branch; leaving it to that run."
  exit 0
}
