# Retiring `source.json`: findings for #209

**Recommendation.** The `CodeBoarding-Source` and `CodeBoarding-Branch` commit
trailers are the authoritative provenance record. A file record is only a copy
for readers that cannot read the commit. Do not move that copy into
`fingerprint.json` yet. Checks 2 and 3 pass, but check 1 needs a webview change
and check 4 fails today: the engine overwrites `fingerprint.json` without the
block. Keep `source.json` until the owners agree on one of the options below.

[#209](https://github.com/CodeBoarding/CodeBoarding-action/issues/209) proposes
to retire `.codeboarding/source.json` and keep its fields in optional metadata
in `fingerprint.json`. The issue lists four checks that must pass first. This
document gives the result of each check, with evidence from the action, the
engine release the action pins, and the webview. It ends with the decisions
and verifications that are still open. It proposes no code change.

Evidence revisions:

| Repository | Revision | Note |
|---|---|---|
| CodeBoarding-action | [`bcafb09`](https://github.com/CodeBoarding/CodeBoarding-action/tree/bcafb09eca88ca369fde39691d5d1bc58a57d18c) | `main` at the time of writing |
| CodeBoarding (engine) | `codeboarding==0.16.1` from PyPI, and [`80f3fa4`](https://github.com/CodeBoarding/CodeBoarding/tree/80f3fa449bda7f21d82ffa8bdadccd648b29dd08) | `action.yml` pins 0.16.1. The repository has no `v0.16.1` tag. `main` at `80f3fa4` declares `version = "0.16.1"`, and its fingerprint, diff and hash modules are identical to the wheel's, so the links point there. |
| CodeBoarding-webview | [`1e8c98e`](https://github.com/CodeBoarding/CodeBoarding-webview/tree/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9) | private repository |

## Three provenance records exist today

| Record | Where | Written by | Fields | Read by |
|---|---|---|---|---|
| Commit trailers | each commit on `codeboarding/baseline` | action, [`codeboarding-baseline.sh#L110-L111`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L110-L111) | `CodeBoarding-Source`, `CodeBoarding-Branch` | action (index, dedupe, lineage, branch guard), webview |
| `source.json` | `.codeboarding/` on `codeboarding/baseline` | action, [`codeboarding-baseline.sh#L97-L105`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L97-L105) | `schema`, `synced_branch`, `source_sha`, `generated_at` | webview only |
| `metadata.json` | each stored analysis artifact | action, [`analysis-state.sh#L197-L212`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/analysis-state.sh#L197-L212) | `commit`, `tree`, `updated_from`, `base_digest`, `pr_number` | action (seeding), webview (review artifacts) |

`in_place` sync writes none of these records. Its provenance is the commit on
the synced branch itself.

## The trailers are the record to treat as authoritative

- **The action reads only the trailers.** It builds its index of analyses from
  them ([`#L57`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L57)),
  decides "already saved" and "newer analysis on the tip" from the tip's trailer
  ([`#L124`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L124)),
  and recognizes an analysis branch by it
  ([`check-analysis-branch.sh#L33`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/check-analysis-branch.sh#L33),
  [`sync-generate-baseline.sh#L30`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/sync-generate-baseline.sh#L30)).
  On restore it deletes `source.json` unread
  ([`#L78-L79`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L78-L79)).
- **A trailer cannot drift from the tree it describes.** It is part of the
  commit object, so no copy, extract or edit of `.codeboarding/` can change it.
  A file can be copied to another commit.
- **The webview needs the trailers anyway.** For any ref other than the default
  branch, it finds the diagram only by trailer
  ([`analysis-branch.ts#L157`](https://github.com/CodeBoarding/CodeBoarding-webview/blob/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9/src/lib/analysis-branch.ts#L157)).

The webview applies the opposite precedence for the default branch. It takes the
sha from `source.json` first and falls back to the trailer
([`analysis-branch.ts#L149`](https://github.com/CodeBoarding/CodeBoarding-webview/blob/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9/src/lib/analysis-branch.ts#L149),
[`github.ts#L1304`](https://github.com/CodeBoarding/CodeBoarding-webview/blob/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9/src/lib/github.ts#L1304),
[`setup-status.ts#L561`](https://github.com/CodeBoarding/CodeBoarding-webview/blob/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9/src/lib/setup-status.ts#L561)).
The action writes both from the same `$BASE_SHA`, so the two cannot differ
today. If the trailers become authoritative, the webview must prefer the
trailer when the records disagree.

## Check 1: the only `source.json` reader needs a change

A code search of the CodeBoarding organization finds one reader: the webview.
The `source.json` in `preprod-licensing-aws` is an unrelated file in a request
bundle.

The webview reads `.codeboarding/source.json` at the tip of
`codeboarding/baseline` through the GitHub API, in three places: the read-path
GraphQL query, the REST fallback, and the setup probe
([`generate-analysis.ts#L110`](https://github.com/CodeBoarding/CodeBoarding-webview/blob/1e8c98e3a37da8ae0e807a4d3506e0c939e11ed9/src/lib/generate-analysis.ts#L110)).
It uses `source_sha` (with a trailer fallback) and `synced_branch` (with a
fallback to the repository's default branch name). It parses `generated_at` but
uses it nowhere else.

The webview can read the same fields from `fingerprint.json` only after a
webview change. That change also brings a size risk:

- `fingerprint.json` grows by about 58 bytes per analyzed file: 2.7 KB for 47
  files in this repository, 11.6 KB for 197 files in the engine. A
  100,000-file repository makes it about 6 MB. The webview would download all
  of it to read three fields, on every diagram read.
- GitHub's GraphQL `Blob.text` can be truncated (`Blob.isTruncated` exists), and
  GitHub does not document the limit. Truncated JSON does not parse, so the
  webview silently falls back: the sha comes from the trailer, and the branch
  label becomes the default branch name.

The git-free consumers that #209 names do not read `source.json`:

- A downloaded analysis artifact holds `metadata.json` with `commit` and `tree`,
  not `source.json`
  ([`stage-analysis.sh#L35`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/stage-analysis.sh#L35)).
- The action extracts the branch with `git archive`, then deletes `source.json`.
- No other reader was found. Code search indexes default branches only, so
  readers in customer scripts, other branches or the VS Code extension's
  unreleased code remain unverified.

## Check 2: extra metadata does not change file comparisons

The engine reads only the `files` key and ignores every other key:
[`read_fingerprint`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/diagram_analysis/io_utils.py#L264-L273).
The incremental change set compares only those two path-to-hash maps
([`fingerprint_diff.py#L34-L50`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/codeboarding_workflows/fingerprint_diff.py#L34-L50)).

A probe ran the 0.16.1 wheel's own functions against a `fingerprint.json` with
a `provenance` block, and with flat top-level keys beside `files`.
`read_fingerprint` returned exactly the `files` map in both cases. An unchanged
tree gave an empty change set, and a real edit to one file still appeared as
that one file.

## Check 3: metadata alone cannot invalidate the engine cache

- The engine never hashes `.codeboarding/`. The tree walk always skips it
  ([`ignore.py#L147-L150`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/infra/repo_utils/ignore.py#L147-L150)).
- The source tree hash is SHA-256 over sorted `path:hash` lines of the file map
  ([`content_hash.py#L91-L101`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/agents/content_hash.py#L91-L101)).
  The static-analysis cache tag stores that hash
  ([`analysis_cache.py#L250`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/static_analyzer/analysis_cache.py#L250)).
- In the probe, a change to `source_sha` and `generated_at` alone left the tree
  hash and the change set unchanged.

The action has two cases where metadata in `fingerprint.json` causes trouble.
Neither is a cache invalidation, but an implementation must handle both:

- **Stale metadata survives an unchanged run.** When nothing changed, the engine
  returns `Reuse.UNCHANGED` and does not rewrite `fingerprint.json`
  ([`analysis.py#L278-L280`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/codeboarding_workflows/analysis.py#L278-L280)).
  A partial run also leaves it unchanged
  ([`diagram_generator.py#L1806-L1813`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/diagram_analysis/diagram_generator.py#L1806-L1813)).
  A restored block would then name an older commit, and stored artifacts would
  carry it. The action would have to strip the block on restore, as it deletes
  `source.json` today.
- **`in_place` would commit on every push.** The "nothing changed" filter
  ignores only `generated_at` and `timestamp` lines
  ([`deliver-sync.sh#L81`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/deliver-sync.sh#L81)).
  A `source_sha` in `fingerprint.json` changes on every push, so the block must
  stay on `codeboarding/baseline` only. The baseline branch's own dedupe is safe:
  it compares trees only when the tip's trailer already equals `$BASE_SHA`
  ([`codeboarding-baseline.sh#L130-L131`](https://github.com/CodeBoarding/CodeBoarding-action/blob/bcafb09eca88ca369fde39691d5d1bc58a57d18c/scripts/action/codeboarding-baseline.sh#L130-L131)).

## Check 4: ownership fails today

- **The engine drops the block.** Every full or incremental run writes
  `{"files": ...}` and nothing else
  ([`write_fingerprint`](https://github.com/CodeBoarding/CodeBoarding/blob/80f3fa449bda7f21d82ffa8bdadccd648b29dd08/diagram_analysis/io_utils.py#L256-L261)).
  The probe confirmed that an engine write removes the block. So the action
  must add it after each install, and editing engine output breaks the rule in
  [The baseline branch](COMMIT_STRATEGY.md#the-baseline-branch): "Engine output
  is never edited".
- **No engine contract covers unknown keys.** `read_fingerprint` ignores them by
  implementation, not by a documented contract. No engine test asserts it. The
  only fingerprint test checks the file name
  (`tests/test_persisted_analysis_artifacts.py`).
- **The engine has no input for the fields.** It knows a commit
  (`get_current_commit` in the CLI) but not the synced branch, and it skips the
  write on unchanged and partial runs.
- **Old baselines keep working on the read side.** A `fingerprint.json` without
  the block reads exactly as it does now. The webview would need a fallback to
  `source.json` and then to the trailers for older entries, and it already has
  the trailer fallback.

## What needs agreement or verification

| Item | Owner | Type |
|---|---|---|
| The trailers are authoritative. The webview prefers the trailer over a file record when they disagree. | action and webview | agreement |
| Who writes the block: the engine (needs a new input and a write on every run path) or the action (edits engine output, strips the block on restore). | engine and action | agreement |
| The engine documents and tests that `fingerprint.json` readers ignore keys other than `files`, and that writers keep the block (or define its key). | engine | agreement |
| The block's shape: a nested object with its own `schema`, or flat keys. | engine and action | agreement |
| Is retiring `source.json` worth the change? Trailers-only (webview reads `CodeBoarding-Branch` and the commit date) also removes the file, with no change to engine output. | action and webview | agreement |
| Webview cost of reading `fingerprint.json` on large repositories, and GitHub's `Blob.text` truncation limit. | webview | verification |
| No other reader of `source.json`: VS Code extension, non-default branches, customer scripts. | all | verification |

## Options

| Option | Files on the branch | Engine output edited | Webview change | Engine change |
|---|---|---|---|---|
| Keep `source.json` | unchanged | no | none | none |
| Trailers only | one fewer | no | read branch and date from the commit | none |
| Block in `fingerprint.json`, written by the action | one fewer | yes, on write and on restore | new path and parse, size risk | contract for unknown keys |
| Block in `fingerprint.json`, written by the engine | one fewer | no | new path and parse, size risk | new input, write on every path, contract |

If the goal is one fewer file, "Trailers only" meets it with the fewest moving
parts. It needs one confirmed fact: no reader of `.codeboarding/` exists that
lacks access to the commit.
