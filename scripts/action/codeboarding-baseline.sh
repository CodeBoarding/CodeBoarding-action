# shellcheck shell=bash
# The analysis branch (codeboarding_analysis_location: codeboarding_branch, BASELINE_BRANCH
# here, codeboarding/baseline): an orphan branch holding one commit per sync, each with trailers naming the
# commit it analysed (CodeBoarding-Source) and the branch that commit is on
# (CodeBoarding-Branch). Sync writes it; sync and review read it. Sourced, not run;
# needs analysis-state.sh.

# How far back the synced branch is fetched to tell an older analysis from a newer one.
CATCHUP_BOUND="${CATCHUP_BOUND:-100}"
BASELINE_BRANCH_DEPTH="${BASELINE_BRANCH_DEPTH:-100}"

# True when git push output $1 is GitHub refusing a branch rule: GH006 is classic
# branch protection, GH013 a ruleset.
refused_by_rule() { grep -qiE 'protected branch|GH006|GH013|rule violation' <<< "$1"; }

# Returns 0 when branch $2 (BASELINE_BRANCH by default) exists in repository $1 and
# 2 when it does not. Any other failure is retried once, so one network blip does
# not fail the run.
baseline_branch_exists() {
  local repository="$1" branch="${2:-$BASELINE_BRANCH}" status
  for attempt in 1 2; do
    status=0
    git -c "$(git_auth)" ls-remote --exit-code \
      "${GITHUB_SERVER_URL%/}/${repository}.git" "refs/heads/$branch" >/dev/null || status=$?
    case "$status" in
      0 | 2) return "$status" ;;
    esac
    [ "$attempt" = 2 ] || sleep "${BASELINE_RETRY_DELAY:-2}"
  done
  fail "Could not read $branch from $repository. Check that github_token can read the repository."
}

# ---- Reading ----

# Fills BASELINE_INDEX, a file, with the branch's entries as "<entry commit>
# <analysed commit> <branch>", newest first, once per run; empty when there is no
# analysis branch. Fetched without blobs into a scratch repository: the lookup
# needs messages, and a hundred pickles would cost more than it saves.
BASELINE_INDEX="${RUNNER_TEMP:-}/codeboarding-baseline-entries"
baseline_index() {
  local repository="$1" scratch="$RUNNER_TEMP/codeboarding-baseline-index.git" status=0
  [ ! -f "$BASELINE_INDEX" ] || return 0
  : > "$BASELINE_INDEX"
  [ -n "${BASELINE_BRANCH:-}" ] || return 0
  # A branch that does not exist yet is a miss: the first sync creates it. Any other
  # failure to read it is an error, not a reason to quietly analyze from scratch.
  baseline_branch_exists "$repository" || status=$?
  if [ "$status" = 2 ]; then
    echo "::notice::$BASELINE_BRANCH does not exist yet; the first sync creates it."
    return 0
  fi
  rm -rf "$scratch"
  git init -q --bare "$scratch"
  git -C "$scratch" -c "$(git_auth)" fetch -q --filter=blob:none \
    --depth="$BASELINE_BRANCH_DEPTH" "${GITHUB_SERVER_URL%/}/${repository}.git" "refs/heads/$BASELINE_BRANCH" ||
    fail "Could not fetch $BASELINE_BRANCH from $repository."
  git -C "$scratch" log --format='%H %(trailers:key=CodeBoarding-Source,valueonly,separator=%x20) %(trailers:key=CodeBoarding-Branch,valueonly,separator=%x20)' FETCH_HEAD |
    awk 'NF == 3' > "$BASELINE_INDEX"
  # A code branch, as when a review into another branch names the one that holds the analysis.
  [ -s "$BASELINE_INDEX" ] ||
    echo "::warning::$BASELINE_BRANCH is not a CodeBoarding analysis branch, so its analysis is not read here."
}

# Seeds $2 from the newest entry whose column $4 (2: the analysed commit, 3: its
# branch) is $5, keeping checkout $3's user configuration. An entry the index lists
# but that cannot be read is an error.
from_codeboarding_baseline() {
  local repository="$1" state="$2" config_from="$3" entry="" analysed scratch="$RUNNER_TEMP/codeboarding-baseline-restore"
  baseline_index "$repository"
  read -r entry analysed < <(awk -v column="$4" -v value="$5" '$column == value {print $1, $2; exit}' "$BASELINE_INDEX") || true
  [ -n "$entry" ] || return 1
  fetch_commit "$repository" "$entry" ||
    fail "Could not fetch the analysis ${entry:0:7} from $BASELINE_BRANCH."
  rm -rf "$scratch"
  mkdir -p "$scratch"
  git -C "$CHECKOUT_DIR" archive "$entry" .codeboarding | tar -x -C "$scratch" ||
    fail "Could not extract the analysis ${entry:0:7} from $BASELINE_BRANCH."
  # source.json is provenance, and problems.json the Briefing's, not engine state.
  rm -f "$scratch/.codeboarding/source.json" "$scratch/$PROBLEMS_PATH"
  replace_state "$scratch/.codeboarding" "$state" "$config_from"
  echo "::notice::Starting from the analysis of ${analysed:0:7} saved on $BASELINE_BRANCH."
}

# ---- Writing ----

# Where the Briefing's findings live in each commit, beside the analysis. The
# webview also commits this file on BASELINE_BRANCH, to record a decision on a
# finding (Discard, Open issue), so its path is part of the webview's contract.
PROBLEMS_PATH=.codeboarding/problems.json

# Writes the problem history of the commit being built to $1/$PROBLEMS_PATH: this
# run's, from PROBLEMS_FILE, when it was made from the history tip $2 holds
# (PROBLEMS_BASE, the blob id it was read as, empty when there was none), and
# otherwise tip $2's own, unchanged, so a run whose update failed, was off, or
# started from an older history never drops or rewinds it. One exception: when
# the tip moved only by a decision the webview saved on a finding (its updatedAt
# is still PROBLEMS_BASE_AT), this run's list is kept with the tip's decisions on
# it, so neither the update nor the decision is lost.
place_problem_history() {
  local tree="$1" tip="$2" held=""
  [ -z "$tip" ] || held="$(git rev-parse -q --verify "$tip:$PROBLEMS_PATH" || true)"
  rm -f "$tree/$PROBLEMS_PATH"
  if [ -n "${PROBLEMS_FILE:-}" ] && [ -f "$PROBLEMS_FILE" ]; then
    if [ "$held" = "${PROBLEMS_BASE:-}" ]; then
      cp "$PROBLEMS_FILE" "$tree/$PROBLEMS_PATH"
      return 0
    fi
    if [ -n "$held" ] && [ -n "${PROBLEMS_BASE_AT:-}" ] &&
      git cat-file blob "$held" | python3 -c 'import json,os,sys
tip, ours = json.load(sys.stdin), json.load(open(sys.argv[1], encoding="utf-8"))
if tip.get("updatedAt") != os.environ["PROBLEMS_BASE_AT"]:
    sys.exit(1)
decided = {f["id"]: f["decision"] for f in tip.get("findings") or [] if isinstance(f, dict) and f.get("decision")}
for f in ours.get("findings") or []:
    if f.get("id") in decided:
        f["decision"] = decided[f["id"]]
json.dump(ours, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))' "$PROBLEMS_FILE" "$tree/$PROBLEMS_PATH"; then
      echo "::notice::A decision was saved on $BASELINE_BRANCH during this sync; keeping it with this run's list."
      return 0
    fi
    echo "::notice::Another sync updated the problem history on $BASELINE_BRANCH first; keeping that one."
  fi
  [ -z "$held" ] || git cat-file blob "$held" > "$tree/$PROBLEMS_PATH"
}

# Saves the analysis installed by install-sync.sh as one fast-forward commit on
# BASELINE_BRANCH, never writing to the synced branch, with the problem history
# place_problem_history picks. Called by deliver-sync.sh, whose REMOTE, BASE_SHA
# and emit_result it uses; always exits.
save_to_codeboarding_baseline() {
  local branch="$BASELINE_BRANCH" tree="$RUNNER_TEMP/codeboarding-baseline-tree"
  local index="$RUNNER_TEMP/codeboarding-baseline-index" git_dir files new_tree tip tip_source parent commit push_output now
  git_dir="$(git rev-parse --absolute-git-dir)"
  rm -rf "$tree" "$index"
  mkdir -p "$tree"
  CHECKOUT_DIR="$tree" "$ACTION_PATH/scripts/action/install-sync.sh" > /dev/null
  files="$(find "$tree/.codeboarding" -maxdepth 1 -type f | wc -l | tr -d ' ')"
  # Engine output is never edited; which commit it describes lives here and in the
  # commit's trailers only.
  python3 -c 'import datetime,json,os,sys
json.dump({
    "schema": 1,
    "synced_branch": os.environ["SYNCED_BRANCH"],
    "source_sha": sys.argv[2],
    "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}, open(sys.argv[1], "w"), indent=2)' "$tree/.codeboarding/source.json" "$BASE_SHA"
  git config user.name 'codeboarding-review[bot]'
  git config user.email 'codeboarding-review[bot]@users.noreply.github.com'
  local trailers=(-m "CodeBoarding-Source: $BASE_SHA
CodeBoarding-Branch: $SYNCED_BRANCH")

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
    fi
    # Built for each try: the problem history to keep depends on the tip.
    place_problem_history "$tree" "$tip"
    rm -f "$index"
    GIT_INDEX_FILE="$index" git --git-dir="$git_dir" --work-tree="$tree" -C "$tree" add -A -f .codeboarding
    new_tree="$(GIT_INDEX_FILE="$index" git --git-dir="$git_dir" write-tree)"
    if [ -n "$tip" ]; then
      tip_source="$(git log -1 --format='%(trailers:key=CodeBoarding-Source,valueonly)' "$tip" | tr -d '[:space:]')"
      # Building on any other branch would leave it holding nothing but .codeboarding/.
      if [ -z "$tip_source" ] || [ "$(git ls-tree --name-only "$tip")" != .codeboarding ]; then
        fail "$branch already exists and is not a CodeBoarding baseline branch, so sync will not write to it. Rename that branch, or set codeboarding_analysis_location: in_place."
      fi
      parent=(-p "$tip")
      if [ "$tip_source" = "$BASE_SHA" ] &&
        git diff --quiet -I '"generated_at"' -I '"timestamp"' "$tip" "$new_tree"; then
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
      fail "GitHub refused the push to $branch: a ruleset or branch protection covers it. Add GitHub Actions (or the CodeBoarding app, if github_token is its token) as a bypass actor: https://github.com/CodeBoarding/CodeBoarding-action/blob/main/docs/COMMIT_STRATEGY.md#the-baseline-branch"
    fi
    now="$(git ls-remote "$REMOTE" "refs/heads/$branch" | awk '{print $1; exit}')"
    if [ "$now" = "$tip" ]; then
      fail "GitHub refused the push to $branch. Check that github_token may push to it and that no branch rule covers it."
    fi
  done
  emit_result "$files" false
  echo "::notice::Another sync keeps updating $branch; leaving it to that run."
  exit 0
}
