# shellcheck shell=bash
# Helpers for the directories that hold analysis state and the artifacts that store
# them. Sourced, not run.
#
# Every stored analysis is an artifact named codeboarding-base-<commit>-<tree>: the
# commit it describes and that commit's normalised tree (normalized_tree). Core decides
# how much of one it can reuse; the action only picks which one to hand it.

# Commits this action checks out itself (a review's merge base, a preview's tree) keep
# Git LFS files as pointers, as actions/checkout leaves the analysis target. GitHub's
# runners run the LFS filter on every checkout, and the token goes only to fetch, so
# in a private repository a download would fail the run; nothing here reads the
# files' contents.
export GIT_LFS_SKIP_SMUDGE=1

DEPTH_CAP="${DEPTH_CAP:-2}"
if [[ ! "$DEPTH_CAP" =~ ^[1-9][0-9]*$ ]]; then
  echo "::error::depth_cap must be a positive integer."
  exit 1
fi

# What the user writes under .codeboarding/ belongs to the commit being analysed,
# not to whichever analysis seeded it.
USER_CONFIG=(.codeboardingignore health/health_config.json health/.healthignore)
keep_user_config() {
  local checkout="$1" state="$2" file
  mkdir -p "$state"
  for file in "${USER_CONFIG[@]}"; do
    rm -f "${state:?}/$file"
    [ ! -f "$checkout/.codeboarding/$file" ] || {
      mkdir -p "$(dirname "$state/$file")"
      cp "$checkout/.codeboarding/$file" "$state/$file"
    }
  done
}
# Replaces $2 with $1, keeping checkout $3's user configuration. A stored analysis's
# label describes that analysis, not the one about to grow from it.
replace_state() {
  local from="$1" state="$2" config_from="$3"
  rm -rf "$state"
  mkdir -p "$(dirname "$state")"
  cp -a "$from" "$state"
  rm -f "$state/metadata.json"
  keep_user_config "$config_from" "$state"
}

# Fails the run with reason $1, which the review comment and the sync summary repeat.
fail() {
  echo "::error::$1" >&2
  [ -z "${GITHUB_OUTPUT:-}" ] || echo "failure_reason=$1" >> "$GITHUB_OUTPUT"
  exit 1
}

# The git -c setting that authenticates a fetch from the repository with github_token.
git_auth() {
  printf 'http.extraheader=AUTHORIZATION: basic %s' "$(printf 'x-access-token:%s' "${GIT_TOKEN:-}" | base64 -w0)"
}

fetch_commit() {
  local repository="$1" sha="$2"
  ! git -C "$CHECKOUT_DIR" cat-file -e "$sha^{commit}" 2>/dev/null || return 0
  git -C "$CHECKOUT_DIR" -c "$(git_auth)" fetch "${GITHUB_SERVER_URL%/}/${repository}.git" "$sha" --depth=1
}

# Commits whose trees are compared, fetched without file contents into a scratch
# repository that borrows the checkout's objects: a tree costs a few kilobytes
# however far the commit is from the checkout. Best effort; check what arrived.
TREES="${RUNNER_TEMP:-}/codeboarding-trees.git"
fetch_trees() {
  local repository="$1" sha missing=() fetch
  shift
  if [ ! -d "$TREES" ]; then
    git init -q --bare "$TREES"
    echo "$(git -C "$CHECKOUT_DIR" rev-parse --path-format=absolute --git-common-dir)/objects" > "$TREES/objects/info/alternates"
  fi
  for sha; do
    git -C "$TREES" cat-file -e "$sha^{commit}" 2>/dev/null || missing+=("$sha")
  done
  [ "${#missing[@]}" -gt 0 ] || return 0
  fetch=(git -C "$TREES" -c "$(git_auth)" fetch -q --filter=blob:none --depth=1
    "${GITHUB_SERVER_URL%/}/${repository}.git")
  # One unreachable commit fails a fetch of them all, so then one at a time.
  "${fetch[@]}" "${missing[@]}" >/dev/null 2>&1 ||
    for sha in "${missing[@]}"; do "${fetch[@]}" "$sha" >/dev/null 2>&1 || true; done
}

# The git tree hash of commit $1 (fetched by fetch_trees; fails without it) without .codeboarding/,
# except the user configuration: everything an analysis of it depends on, and
# nothing the analysis itself adds when sync commits it there.
normalized_tree() {
  local index="$TREES/normalized-index"
  git -C "$TREES" cat-file -e "$1^{commit}" 2>/dev/null || return 1
  rm -f "$index"
  git -C "$TREES" ls-tree -r -z --full-tree "$1" | python3 -c 'import sys
keep = {".codeboarding/" + name for name in sys.argv[1:]}
for entry in sys.stdin.buffer.read().split(b"\0"):
    path = entry.partition(b"\t")[2].decode("utf-8", "surrogateescape")
    if entry and (not path.startswith(".codeboarding/") or path in keep):
        sys.stdout.buffer.write(entry + b"\0")' "${USER_CONFIG[@]}" |
    GIT_INDEX_FILE="$index" git -C "$TREES" update-index -z --index-info
  GIT_INDEX_FILE="$index" git -C "$TREES" write-tree --missing-ok
}

# Two independently generated analyses of the same commit need not name the same
# components, so a head that grew from one base cannot be diffed against another.
analysis_digest() {
  local analysis="$1"
  [ -f "$analysis" ] || return 0
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$analysis" | cut -c1-16
  else
    shasum -a 256 "$analysis" | cut -c1-16
  fi
}

json_field() {
  [ -f "$1" ] || return 0
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$1" "$2" 2>/dev/null || true
}

# github_token first: a token the workflow exports, such as a PAT without
# actions: read, must not decide what this run can read.
api() {
  local host="${GH_HOST:-github.com}" token="${GIT_TOKEN:-${GH_TOKEN:-}}"
  GH_HOST="${host#*://}" GH_TOKEN="$token" GH_ENTERPRISE_TOKEN="$token" \
    gh api -H 'Accept: application/vnd.github+json' "$@"
}

# api "${@:2}" into file $1, retried once: a blip must not cost a paid analysis from
# scratch. Returns 3 when GitHub denied the request (HTTP 403 or 404, not a rate
# limit), which no retry fixes. GitHub's message goes to stderr.
api_to() {
  local out="$1" attempt
  shift
  for attempt in 1 2; do
    if api "$@" > "$out" 2> "$out.err"; then
      rm -f "$out.err"
      return 0
    fi
    if grep -q '(HTTP 40[34])' "$out.err" && ! grep -qi 'rate limit' "$out.err"; then
      cat "$out.err" >&2
      return 3
    fi
    [ "$attempt" = 2 ] || sleep "${API_RETRY_SECONDS:-5}"
  done
  cat "$out.err" >&2
  return 1
}

# The one artifact lister: "<created_at> <id> <name> <expires_at> <run id>" for each
# unexpired artifact named $1 (any name when empty) in the first $2 listing pages,
# newest first. A token that may not list artifacts lists nothing, with a warning.
# Any other failure fails: listing nothing would build a stored analysis again.
#
# Only artifacts from a run on this repository's own code. Names are predictable,
# and a pull request from a fork can add a workflow that uploads under one: its run
# is hosted here, so the artifact lands in this repository's store, and loading it
# would hand a fork's bytes to a pickle loader inside a run holding this
# repository's credentials. Paginated, so a fork that keeps uploading under a name
# cannot push the trusted one off the first page.
list_artifacts() {
  local name="$1" pages="$2" page=1 query="" listing found="" rejected=0 status=0
  [ -z "$name" ] || query="name=$name&"
  listing="$(mktemp)"
  while [ "$page" -le "$pages" ]; do
    api_to "$listing" "repos/${REPOSITORY:?}/actions/artifacts?${query}per_page=100&page=$page" || status=$?
    if [ "$status" = 3 ]; then
      # A denied listing and an empty one are otherwise the same silence, and the
      # denial is permanent: uploading needs no permission, so a repository could
      # look always cold and never learn why.
      echo "::warning::Could not list artifacts in $REPOSITORY. Add 'actions: read' to the job's permissions to reuse stored analyses." >&2
      status=0
      break
    fi
    [ "$status" = 0 ] || break
    found+="$(jq -r '.artifacts[] | select(.expired == false and .workflow_run != null)
      | select(.workflow_run.head_repository_id == .workflow_run.repository_id)
      | "\(.created_at) \(.id) \(.name) \(.expires_at) \(.workflow_run.id)"' "$listing")"$'\n' || { status=1; break; }
    rejected=$(( rejected + $(jq -r '[.artifacts[] | select(.workflow_run.head_repository_id != .workflow_run.repository_id)] | length' "$listing") ))
    [ "$(jq -r '.artifacts | length' "$listing")" -eq 100 ] || break
    page=$(( page + 1 ))
  done
  rm -f "$listing"
  [ "$status" = 0 ] || return 1
  [ -z "$name" ] || [ "$rejected" -eq 0 ] ||
    echo "::warning::Ignored $rejected artifact(s) named $name produced by a run on code this repository does not control." >&2
  grep -v '^$' <<< "$found" | sort -r || true
}

# Writes the label of the analysis about to grow in state $1, as kind $2 under name
# $3, for stage-analysis.sh to put on it, and the digest of the static analysis it
# starts with. Written before Core runs, so a run that
# times out still stores what it got to, and outside the state, so an analysis never
# inherits the label of the one it grew from. kind "base" is what the webview
# accepts as a base graph; a head also records the base graph it grew from, so the
# pull request's next run knows whether it may continue it.
label() {
  local state="$1" kind="$2" name="$3"
  [ -n "${STAGE_DIR:-}" ] && [ -n "$name" ] || return 0
  mkdir -p "$STAGE_DIR"
  python3 -c 'import json,os,sys
_, _, commit, tree = sys.argv[2].split("-")
head = sys.argv[3] == "head"
json.dump({
    "kind": "base",
    "commit": commit,
    "tree": tree,
    "updated_from": sys.argv[4],
    "base_digest": os.environ.get("BASE_DIGEST", "") if head else "",
    "pr_number": os.environ.get("PR_NUMBER", "") if head else "",
}, open(sys.argv[1], "w"), indent=2)' "$STAGE_DIR/$kind-metadata.json" "$name" "$kind" "$(analysis_digest "$state/analysis.json")"
  # The seed's static analysis, so a failed run stores one only when Core wrote it.
  analysis_digest "$state/static_analysis.pkl" > "$STAGE_DIR/$kind-static"
}
