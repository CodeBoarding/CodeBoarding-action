#!/usr/bin/env bash
# Runs fixture or repository review previews and writes diagram.md plus preview.html.
set -euo pipefail
# Two modes:
#   1) FAST review preview (no repo analysis):
#      tests/run_local.sh --base-json BASE.json --head-json HEAD.json
#   2) REVIEW LOCAL (the action's analysis calls, run locally):
#      tests/run_local.sh --repo /path/to/repo --base <base-ref> --head <head-ref> [--depth-cap N]
#      The base continues from the analysis committed on it, if any, and the head from
#      the base, as in the action; Core works out what to redo, at depth N.
#
# Output:
#   diagram.md   Mermaid payload posted by the action
#   preview.html browser preview

ACTION_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${ACTION_DIR}/.cb-local"
DEPTH="1"
DIRECTION="LR"
OPEN="auto"
REPO="" BASE_REF="" HEAD_REF=""
BASE_JSON="" HEAD_JSON=""

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2;;
    --base) BASE_REF="$2"; shift 2;;
    --head) HEAD_REF="$2"; shift 2;;
    --base-json) BASE_JSON="$2"; shift 2;;
    --head-json) HEAD_JSON="$2"; shift 2;;
    --out) OUT="$2"; shift 2;;
    --depth-cap) DEPTH="$2"; shift 2;;
    --direction) DIRECTION="$2"; shift 2;;
    --no-open) OPEN="no"; shift;;
    -h|--help)
      sed -n '1,80p' "${BASH_SOURCE[0]}"
      exit 0
      ;;
    *)
      echo "Unknown arg: $1" >&2
      exit 2
      ;;
  esac
done

mkdir -p "$OUT"

# Analyzes checkout $1 into state $2, continuing from what $2 holds, and prints the analysis path.
analyze() {
  python3 "$ACTION_DIR/scripts/analyze_repository.py" incremental \
    --checkout "$1" \
    --output-dir "$2" \
    --depth-cap "$DEPTH" |
    awk -F= '$1 == "analysis_path" {print substr($0, length($1) + 2)}'
}

if [ -n "$BASE_JSON" ] && [ -n "$HEAD_JSON" ]; then
  BASE_ANALYSIS="$BASE_JSON"
  HEAD_ANALYSIS="$HEAD_JSON"
else
  if [ -z "$REPO" ] || [ -z "$BASE_REF" ] || [ -z "$HEAD_REF" ]; then
    echo "Need either --base-json/--head-json, or --repo/--base/--head." >&2
    exit 2
  fi

  if [[ ! "$DEPTH" =~ ^[1-9][0-9]*$ ]]; then
    echo "depth must be a positive integer." >&2
    exit 2
  fi

  WORK="$OUT/work"
  rm -rf "$WORK"
  BASE_DIR="$WORK/base"
  HEAD_DIR="$WORK/head"
  BASE_STATE="$WORK/base-state"
  HEAD_STATE="$WORK/head-state"
  mkdir -p "$BASE_DIR" "$HEAD_DIR" "$BASE_STATE" "$HEAD_STATE"

  REPO="$(cd "$REPO" && pwd)"

  git -C "$REPO" rev-parse -q --verify "$BASE_REF^{commit}" >/dev/null 2>&1 || git -C "$REPO" fetch origin "$BASE_REF" --depth=1
  git -C "$REPO" rev-parse -q --verify "$HEAD_REF^{commit}" >/dev/null 2>&1 || git -C "$REPO" fetch origin "$HEAD_REF" --depth=1
  BASE_SHA="$(git -C "$REPO" rev-parse "$BASE_REF^{commit}")"
  HEAD_SHA="$(git -C "$REPO" rev-parse "$HEAD_REF^{commit}")"

  git -C "$REPO" worktree add --detach "$BASE_DIR" "$BASE_SHA" >/dev/null
  git -C "$REPO" worktree add --detach "$HEAD_DIR" "$HEAD_SHA" >/dev/null

  cleanup() {
    git -C "$REPO" worktree remove --force "$BASE_DIR" >/dev/null 2>&1 || true
    git -C "$REPO" worktree remove --force "$HEAD_DIR" >/dev/null 2>&1 || true
    rm -rf "$WORK"
  }
  trap cleanup EXIT

  if [ -f "$BASE_DIR/.codeboarding/analysis.json" ]; then
    cp -a "$BASE_DIR/.codeboarding/." "$BASE_STATE/"
  fi
  BASE_PATH="$(analyze "$BASE_DIR" "$BASE_STATE")"
  [ -f "$BASE_PATH" ] || { echo "::error::Missing generated base analysis.json." >&2; exit 1; }
  cp -a "$BASE_STATE/." "$HEAD_STATE/"
  HEAD_PATH="$(analyze "$HEAD_DIR" "$HEAD_STATE")"
  [ -f "$HEAD_PATH" ] || { echo "::error::Missing generated head analysis.json." >&2; exit 1; }

  BASE_ANALYSIS="$BASE_PATH"
  HEAD_ANALYSIS="$HEAD_PATH"
fi

if [ -z "$BASE_ANALYSIS" ] || [ ! -f "$BASE_ANALYSIS" ]; then
  echo "::error::Missing review base analysis.json." >&2
  exit 1
fi
if [ -z "$HEAD_ANALYSIS" ] || [ ! -f "$HEAD_ANALYSIS" ]; then
  echo "::error::Missing review head analysis.json." >&2
  exit 1
fi

DIAGRAM_OUT="$OUT/diagram.md"
python3 "$ACTION_DIR/scripts/diff_to_mermaid.py" \
  --base "$BASE_ANALYSIS" \
  --head "$HEAD_ANALYSIS" \
  --out "$DIAGRAM_OUT" \
  --direction "$DIRECTION" \
  --render-depth 1

python3 - "$DIAGRAM_OUT" "$OUT/preview.html" <<'PY'
import html, sys
src, dst = sys.argv[1], sys.argv[2]
body = open(src, encoding="utf-8").read().strip()
lines = body.splitlines()
if lines and lines[0].startswith("```"):
  lines = lines[1:]
if lines and lines[-1].startswith("```"):
  lines = lines[:-1]
graph = html.escape("\n".join(lines))
open(dst, "w", encoding="utf-8").write(f"""<!doctype html><html><head><meta charset=\"utf-8\"><title>CodeBoarding architecture diff</title>
<style>body{{font-family:system-ui,-apple-system,sans-serif;margin:2rem;color:#1f2328}}
.legend span{{margin-right:1.25rem;font-weight:600}}
.mermaid{{margin-top:1rem}}</style></head><body>
<h2>Architecture diff preview</h2>
<div class=\"legend\">
  <span style=\"color:#1f883d\">■ added</span>
  <span style=\"color:#bf8700\">■ modified</span>
  <span style=\"color:#cf222e\">■ deleted</span>
</div>
<pre class=\"mermaid\">\n{graph}\n</pre>
<script type=\"module\">
import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.esm.min.mjs';
mermaid.initialize({{ startOnLoad: true, securityLevel: 'strict' }});
</script></body></html>""")
print(f"  wrote {dst}")
PY

echo

echo "diagram : $DIAGRAM_OUT"
echo "preview : $OUT/preview.html"
if [ "$OPEN" != "no" ]; then
  if command -v open >/dev/null 2>&1; then
    open "$OUT/preview.html"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$OUT/preview.html"
  else
    echo "(open $OUT/preview.html in your browser)"
  fi
fi
