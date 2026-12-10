# shellcheck shell=bash
# Helpers for the directories that hold analysis state and the artifacts that store
# them. Sourced, not run.
#
# Every stored analysis is an artifact named codeboarding-base-<commit>-<tree>: the
# commit it describes and that commit's normalised tree (normalized_tree). Core decides
# how much of one it can reuse; the action only picks which one to hand it.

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

# A depth above 1 also deepens a commit the shallow checkout already holds.
fetch_commit() {
  local repository="$1" sha="$2" depth="${3:-1}"
  if git -C "$CHECKOUT_DIR" cat-file -e "$sha^{commit}" 2>/dev/null; then
    [ "$depth" -gt 1 ] && [ "$(git -C "$CHECKOUT_DIR" rev-parse --is-shallow-repository)" = true ] || return 0
  fi
  local auth
  auth="$(printf 'x-access-token:%s' "${GIT_TOKEN:-}" | base64 -w0)"
  git -C "$CHECKOUT_DIR" -c "http.extraheader=AUTHORIZATION: basic $auth" fetch \
    "${GITHUB_SERVER_URL%/}/${repository}.git" "$sha" --depth="$depth"
}

# Commits whose trees are compared, fetched without file contents into a scratch
# repository that borrows the checkout's objects: a tree costs a few kilobytes
# however far the commit is from the checkout. Best effort; check what arrived.
TREES="${RUNNER_TEMP:-}/codeboarding-trees.git"
fetch_trees() {
  local repository="$1" sha auth missing=() fetch
  shift
  if [ ! -d "$TREES" ]; then
    git init -q --bare "$TREES"
    echo "$(git -C "$CHECKOUT_DIR" rev-parse --path-format=absolute --git-common-dir)/objects" > "$TREES/objects/info/alternates"
  fi
  for sha; do
    git -C "$TREES" cat-file -e "$sha^{commit}" 2>/dev/null || missing+=("$sha")
  done
  [ "${#missing[@]}" -gt 0 ] || return 0
  auth="$(printf 'x-access-token:%s' "${GIT_TOKEN:-}" | base64 -w0)"
  fetch=(git -C "$TREES" -c "http.extraheader=AUTHORIZATION: basic $auth" fetch -q --filter=blob:none --depth=1
    "${GITHUB_SERVER_URL%/}/${repository}.git")
  # One unreachable commit fails a fetch of them all, so then one at a time.
  "${fetch[@]}" "${missing[@]}" >/dev/null 2>&1 ||
    for sha in "${missing[@]}"; do "${fetch[@]}" "$sha" >/dev/null 2>&1 || true; done
}

# The git tree hash of commit $1 (fetched by fetch_trees) without .codeboarding/,
# except the user configuration: everything an analysis of it depends on, and
# nothing the analysis itself adds when sync commits it there.
normalized_tree() {
  local index="$TREES/normalized-index"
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

api() {
  local host="${GH_HOST:-github.com}" token="${GH_TOKEN:-${GIT_TOKEN:-}}"
  GH_HOST="${host#*://}" GH_TOKEN="$token" GH_ENTERPRISE_TOKEN="$token" \
    gh api -H 'Accept: application/vnd.github+json' "$@"
}

# The one artifact lister: "<created_at> <id> <name> <expires_at> <run id>" for each
# unexpired artifact named $1 (any name when empty) in the first $2 listing pages,
# newest first. Best effort: a failure lists nothing.
#
# Only artifacts from a run on this repository's own code. Names are predictable,
# and a pull request from a fork can add a workflow that uploads under one: its run
# is hosted here, so the artifact lands in this repository's store, and loading it
# would hand a fork's bytes to a pickle loader inside a run holding this
# repository's credentials. Paginated, so a fork that keeps uploading under a name
# cannot push the trusted one off the first page.
list_artifacts() {
  local name="$1" pages="$2" page=1 query="" listing rejected=0
  [ -z "$name" ] || query="name=$name&"
  {
    while [ "$page" -le "$pages" ]; do
      if ! listing="$(api "repos/${REPOSITORY:?}/actions/artifacts?${query}per_page=100&page=$page" 2>/dev/null)"; then
        # A denied listing and an empty one are otherwise the same silence, and the
        # denial is permanent: uploading needs no permission, so a repository could
        # look always cold and never learn why.
        echo "::warning::Could not list artifacts in $REPOSITORY. Add 'actions: read' to the job's permissions to reuse stored analyses." >&2
        break
      fi
      jq -r '.artifacts[]? | select(.expired == false and .workflow_run != null)
        | select(.workflow_run.head_repository_id == .workflow_run.repository_id)
        | "\(.created_at) \(.id) \(.name) \(.expires_at) \(.workflow_run.id)"' <<< "$listing" 2>/dev/null || true
      rejected=$(( rejected + $(jq -r '[.artifacts[]? | select(.workflow_run.head_repository_id != .workflow_run.repository_id)] | length' <<< "$listing" 2>/dev/null || echo 0) ))
      [ "$(jq -r '.artifacts | length' <<< "$listing" 2>/dev/null || echo 0)" -eq 100 ] || break
      page=$(( page + 1 ))
    done
    [ -z "$name" ] || [ "$rejected" -eq 0 ] ||
      echo "::warning::Ignored $rejected artifact(s) named $name produced by a run on code this repository does not control." >&2
  } | sort -r
}

# Lays out what an upload step stores, and names it in the step's store_name output.
# A run that failed ($4 is not true) stores only its static analysis, as
# <name>-partial, for the next run that builds this commit from nothing; with none
# it stores nothing. The label is written here rather than carried in the state, so
# an analysis never inherits the label of the one it grew from.
stage() {
  local state="$1" kind="$2" name="$3" ok="$4" dest
  [ -n "${STAGE_DIR:-}" ] && [ -n "$name" ] && [ -d "$state" ] || return 0
  dest="$STAGE_DIR/$kind"
  rm -rf "$dest"
  mkdir -p "$STAGE_DIR"
  cp -a "$state" "$dest"
  # Run logs and lock files are the engine's scratch, not analysis state, and every
  # fetch pays for them. Health config stays: a run seeded from this reads it.
  rm -rf "$dest/logs"
  find "$dest" -name '*.lock' -delete
  if [ "$ok" != true ]; then
    # Any analysis here is the seed's, not one of this commit.
    rm -f "$dest/analysis.json"
    [ -f "$dest/static_analysis.pkl" ] || { rm -rf "$dest"; return 0; }
    name="$name-partial"
  fi
  # kind "base" is what the webview accepts as a base graph. A head records the base
  # graph it grew from, so the pull request's next run knows whether it may continue it.
  python3 -c 'import json,os,sys
_, _, commit, tree, *_ = sys.argv[2].split("-")
head = sys.argv[3] == "head"
json.dump({
    "kind": "base",
    "commit": commit,
    "tree": tree,
    "updated_from": os.environ.get("UPDATED_FROM", ""),
    "base_digest": os.environ.get("BASE_DIGEST", "") if head else "",
    "pr_number": os.environ.get("PR_NUMBER", "") if head else "",
}, open(sys.argv[1], "w"), indent=2)' "$dest/metadata.json" "$name" "$kind"
  echo "store_name=$name" >> "$GITHUB_OUTPUT"
}
