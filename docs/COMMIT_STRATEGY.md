# Baseline, cache, and artifact strategy

Where CodeBoarding keeps analysis state, and how a review run finds the two
graphs it compares.

## Where analysis is stored

| Store | Holds | Lifetime | Who can read it |
|---|---|---|---|
| **Git, analysis branch** (`codeboarding_analysis_location: codeboarding_branch`, the default) | one commit per sync on `codeboarding/baseline` | forever | anyone with repo read |
| **Git, code branch** (`codeboarding_analysis_location: in_place`) | `.codeboarding/` on the synced branch | forever | anyone with repo read |
| **Workflow artifacts** | every analysis this action reuses or publishes | a retention window | any run with `actions: read`, plus humans |
| ~~Actions cache~~ | — | — | not used |

The cache is deliberately not used. GitHub gives comment-triggered runs a
read-only cache token, so a `/codeboarding` run — which is what a webview refresh
posts — could never save what it computed, and cache entries written by a pull
request run are invisible to every other ref. Artifacts are readable and writable
from every trigger, so one store serves all of them.

The cost of that choice: reading another run's artifact needs `actions: read` on
the consumer's token, and artifact storage is billed past a plan allowance while
cache was free. Retention is the lever — see below.

## What a run publishes

Every stored analysis is one artifact, `codeboarding-base-<commit>-<tree>`: the
commit it describes, by full sha, and that commit's normalised tree, the git tree
hash of the commit with `.codeboarding/` removed except the user configuration
(`.codeboardingignore`, `health/health_config.json`, `health/.healthignore`). The
analysis sync commits under `.codeboarding/` therefore leaves the tree unchanged.
Nothing else is in the name: which engine, model or depth made an analysis is for
Core to compare, and it brings any analysis it is handed up to date.

| Artifact | Contents | Retention | Read by |
|---|---|---|---|
| `codeboarding-review-<run>-<attempt>` | `analysis.json`, `health_report.json`, `metadata.json` | 14 days | the webview, humans |
| `codeboarding-base-<commit>-<tree>` (sync's commit, a review's merge base) | the working directory: graph, pickle, fingerprint, `metadata.json` | 30 days, renewed while still referenced | any later run |
| `codeboarding-base-<commit>-<tree>` (a review's head) | the same | **5 days**, `warmstart_retention_days` | that pull request's later runs, the sync of its squash merge |
| `codeboarding-warmstart-pr<N>` | the head's `metadata.json` only: a pointer to its newest head analysis | `warmstart_retention_days` | that pull request's next run |
| `codeboarding-base-<commit>-<tree>-partial` | the static analysis of a sync or review base that failed, timed out or was cancelled, no graph | 3 days | the next run that builds that commit from scratch |
| `codeboarding-building-<commit>` | a claim: this run is building that commit's base | 1 day | reviews and syncs that need the same base |
| `codeboarding-interface-<commit>-<tree>` (sync's commit, a review's merge base) | the commit's interface, or an error the same request always gets again (`too_many_entries`, `over_budget`), with the request as sent and its key (service, tags, analysis, evidence rules) | 30 days | any later run of that commit and tree, which reuses it on an equal key without reading anything |
| `codeboarding-interface-<commit>-<tree>` (a review's head) | the same | `warmstart_retention_days` | that pull request's later runs |
| `codeboarding-interface-<commit>-<tree>-partial` | an answer that was not final (a timeout, an outage, a refused caller), with the request as sent and its key | 3 days | the next run of that commit and tree, which sends that request again on an equal key |
| `codeboarding-service-pr<N>` | the review service's answers and the key of the requests they answered, when all three answered as fully as asking again could make them; with them the guide's request, `closed/bundle.json.xz` (up to 4.3 MB), so a review that reuses them is as complete as one that asked, and each reuse stores them again | `warmstart_retention_days` | that pull request's next run, which reuses them on an equal key |

Stored analyses carry analysis state, not the engine's scratch: run logs and lock
files are stripped, since no reader inflates them and every fetch pays for them.
Health configuration stays, because a run seeded from one reads it.

Every stored analysis carries a `metadata.json` with `kind: "base"` (the webview
accepts no other kind for a base graph), `commit`, `tree`, `updated_from` (the
digest of the `analysis.json` it was updated from, empty when built from
scratch), and for a head `base_digest` (the digest of the base graph it grew from)
and `pr_number`. The review artifact's own `metadata.json` says `kind: "review"`.
The review service's answers carry `kind: "service"` and the key they answered.

A run stores an analysis whenever it produced one that differs from what is
stored under that name, or the stored one is about to expire while a review
artifact still points at it. A review's base is stored before the head is
analyzed: building a base from scratch can take most of a job's time limit, and a
run that then fails on the head still keeps it. Staging runs in a step of its own
that runs whatever happened before it, so a timeout or a cancel still stores the
static analysis Core wrote. A rerun attempt stores no analysis under a name the
first attempt stored: other reviews may already name that one by id. When no
artifact holds the base, because the upload failed, as it does on a rerun, or
because a fork review stores nothing, or when Core
changed the stored one and storing the new one failed, the review
artifact carries the graph inline and leaves `base_artifact` empty: a reader
should prefer an inline `base_analysis.json` and fall back to the named artifact.

`metadata.json` in the review artifact names the base artifact so a reader can
fetch it without reconstructing the name:

Types are part of the contract, not an accident of how the file is written:
`merge_base_resolved` is a JSON **boolean**, everything else is a string. A
string `"false"` is truthy in most consumers, so a caveat keyed on it silently
never fires.

| Field | Type | Meaning |
|---|---|---|
| `head_sha` | string | the commit `analysis.json` describes |
| `pr_base_sha` | string | the merge base, under the name the webview resolves |
| `merge_base_sha` | string | the same value under this action's own name |
| `base_artifact` | string | the artifact holding the graph that was compared against |
| `base_artifact_id` | string | **which one**, since two artifacts can share that name and disagree: the engine is not deterministic, and a sync run publishes bases for the same commit |
| `merge_base_resolved` | **boolean** | `false` means the merge base could not be resolved, so the comparison is against `base_sha` |
| `base_sha` | string | the base branch tip when the event fired — *not* what was compared against |
| `kind` | string | always `review`, so a reader can tell this artifact from a stored analysis |
| `analysed_files_changed` | string | analysed files whose content hash differs between base and head; `unknown` when the analyses cannot say |
| `pr_number`, `mode`, `seed_source` | string | provenance; nothing rendering a diagram needs them. `mode` is the head's engine mode, `incremental` or `full` |

**A sync run** stores its analysis under the commit it analyzed whether or not
delivering it succeeds, so a push the remote refuses does not throw it away.

## Retention is what costs

Artifacts are charged by size × time, so the three windows are set by what reads
them:

- **14 days** for the review artifact — the dominant cost, since it is the one
  kept for weeks. A pull request open longer loses its rendered analysis until
  someone asks for it again, which costs one incremental over the pull request:
  the base graph is still published, so nothing re-analyzes the base.
- **30 days** for a base graph, which must outlive every review that names it.
  The renewal threshold is the review's own retention, so the surplus — 16 days
  here — is how long a base is reused before being republished.
- **5 days** for a head's analysis and its pointer. Only the pull request's
  later runs read them, but a pull request left alone longer than the window
  starts again from the base, and that run re-analyzes every file the pull
  request changed rather than the last push.
  One day lost the chain over every weekend and every pause in review. Each push
  stores its own copy (about 1.4 MB on a mid-size repository) until it expires,
  so the cost is pushes × days. This is `warmstart_retention_days`.

## How a run finds what to continue from

Core decides how much of an analysis it can reuse: nothing changed, a re-save, a
replay to another depth, a regrouping after a version moved, or an incremental
update of the files that changed. The action only picks which analysis to hand
it, by role, and makes one Core call: `codeboarding incremental --depth-cap N`, or
`codeboarding full --force --depth-cap N` under `fresh_analysis`, which reads
nothing stored.

**Review base**, first match wins. This is `review-generate-baseline.sh`:

1. the stored analysis of the merge base, by exact name;
2. the analysis branch's entry for the merge base, or, `in_place`, the analysis
   committed at the merge base;
3. the analysis of a commit of the base branch that differs from the merge base
   in the fewest files, older or newer: the branch's newest analysis-branch
   entries, which win ties, and the stored analyses in the newest two listing
   pages, each checked to be on the base branch with the compare API, so a pull
   request's head is never taken for it;
4. the analysis another review is building under a claim, taken once that
   review's job ends, for as long as the job runs; when the job failed without
   storing it, this run fails too, and only a cancelled or timed-out one leaves
   it to the next claimant;
5. a failed run's `-partial` static analysis, or nothing: built from scratch.

Only trees are compared: the commits are fetched without file contents into a
scratch repository that borrows the checkout's objects. While a base is built
from scratch, the progress comment says so in two steps: building the base, then
analysing the pull request.

**Review head**, first match wins. This is `review-analyze-head.sh`:

1. the stored analysis of the head, if its `base_digest` is this run's base graph;
2. the analysis the pull request's pointer names, if its `base_digest` matches;
3. the base.

Two runs of the engine over one commit need not name components identically, so a
head grown from one base graph and diffed against another would report changes
nobody made. Under `fresh_analysis` the head still grows from the fresh base.

**Sync**, first match wins. This is `sync-generate-baseline.sh`, and it stays on
the lineage of the branch's latest analysis: its newest analysis-branch entry, or,
`in_place`, the analysis committed on it.

1. a stored analysis of the same tree on that lineage, the commit's own first, then
   those in the newest two listing pages: the latest analysis itself, or one whose
   `base_digest` or `updated_from` is it, such as a sync whose delivery failed or
   a pull request's head squash merged after it caught up with the branch. An
   analysis of this commit grown elsewhere, like a pull request's head that a
   fast-forward made this commit, is passed over;
2. the latest analysis;
3. with neither, the stored analysis of the commit, then the analysis a review is
   building of it, then the review base's steps 3 and 5.

**Telemetry.** Every engine run carries `CODEBOARDING_RUN_ID=gh-<run id>-<attempt>-<role>`,
the role being `base`, `head` or `sync`, so the engine's own `analysis_started` /
`analysis_completed` events (mode, duration, tokens) can be read per run.

## The baseline branch

By default sync saves the analysis to a branch of its own in the same
repository, `codeboarding/baseline`, which the webview also reads. It holds the
default branch's analysis: a sync on any other branch fails before anything is
installed, so a manual run elsewhere cannot make another branch's analysis the
latest diagram. Entries are keyed by commit, so a renamed default branch just
continues. The synced branch is then only read.
`codeboarding_analysis_location: in_place` commits the analysis to the synced
branch instead, and skips everything below.

**What lives where.** The branch is an orphan: it shares no history with the code.
Each sync adds one commit holding the same `.codeboarding/` files
sync would otherwise commit to the synced branch, plus
`.codeboarding/source.json`:

```json
{"schema": 1, "synced_branch": "main", "source_sha": "<sha analysed>", "generated_at": "<iso>"}
```

The commit is `chore(codeboarding): diagram of main @<sha7>` with two trailers:
`CodeBoarding-Source: <sha>` and `CodeBoarding-Branch: main`. Engine output is
never edited; which commit it describes lives only in `source.json` and the
trailers. The synced branch is never written, not even `.gitattributes`. The
analysis is still stored as an artifact, named for the analysed commit.

**How a sync writes it.** It continues from the branch's newest entry (see above). The generated files are replaced
wholesale; only the checkout's own `.codeboardingignore` and health configuration
are kept. The push is a fast-forward onto the tip it fetched, never forced. Sync
refuses to write to an existing branch that is not a baseline branch (its tip has
no `CodeBoarding-Source` trailer, or holds anything besides `.codeboarding/`), so
a code branch that happens to be named `codeboarding/baseline` fails, before anything is installed, instead of being emptied, as does a branch named
`codeboarding`, next to which git cannot create it. If the synced branch moved
during the analysis, the result is still saved for the commit it analyzed:
entries are keyed by commit, and a branch that merges faster than sync runs would
otherwise never be saved. Only an analysis of an older commit than the tip's is
dropped, so the tip stays the latest diagram. If another sync moved the baseline branch, it builds on that tip once. A push GitHub
refuses with a branch rule error (`GH006` for branch protection, `GH013` for a
ruleset) fails the run naming the bypass to add; any other refusal while the tip
did not move fails it asking to check the token. On github.com the analysis is
still published as an artifact.

The tip is compared just before the push, not in the same transaction: if a sync
of a newer commit lands in that window, the push is no longer a fast-forward and
is retried on top of it once.

**How a review reads it.** Right after an exact artifact, a review lists the newest
100 commits of the branch (fetched without file contents, so the listing costs
commit messages only) and takes the entry for the merge base. Without one, the
branch's newest entries compete with the stored analyses for the fewest changed
files (see above).

**If the branch is deleted**, the next sync creates it again as a new orphan,
starting from the nearest stored analysis of the branch when there is one and
analyzing from scratch otherwise. The history is lost; the current diagram is not.

**Protecting it.** Sync and review load `static_analysis.pkl` from this branch, and
a pickle runs code when loaded, so whoever can write the branch can run code in
the sync and review workflows. Import
[`baseline-branch-ruleset.json`](baseline-branch-ruleset.json) under Settings,
Rules, Rulesets, New ruleset, Import a ruleset. It blocks creating, updating,
deleting and force-pushing `codeboarding/baseline` for everyone except the
CodeBoarding Review app (`4021464`), so only the workflows you give the app's key
can write it; sync must then push with the app's token as `github_token`. That
token is only available to CodeBoarding's own workflows: the app's private key is
never shipped to other repositories.

If sync uses the default `github.token`, as the README's examples do, import
[`baseline-branch-ruleset-actions.json`](baseline-branch-ruleset-actions.json)
instead, whose bypass actor is GitHub Actions (integration `15368`). **It only stops
people pushing by hand:** any workflow with `contents: write`, including one run
from a same-repository pull request branch, can still push to the branch and plant
the pickle sync loads.

Creation is covered too, so the bypass actor must be the identity sync pushes as
before the first sync, or that sync fails on the rule, saying which bypass to add. Rulesets on a private repository need a paid GitHub plan
(Pro, Team or Enterprise); on Free they apply to public repositories only.

## Trust boundary

`static_analysis.pkl` is a Python pickle, so state derived from code the
repository does not control must never be loaded by a privileged run. With the
cache, GitHub enforced that. With artifacts there is no platform boundary, so the
rule is simply that **a fork pull request has no lineage**: it is reviewed on
request, every review starts from the base, and it stores no analysis and takes
no claim. Nothing it produces is ever read.

Reading is guarded too, not just publishing. These artifact names are
predictable, and a pull request from a fork can add a workflow that uploads one:
its run is hosted here, so the artifact lands in this repository's store. A
bundle is therefore only read when the run that produced it had the same head
repository as the repository it ran in. Anything else is ignored, with a warning.

One consequence for readers: a fork review that had to compute the base itself
publishes nothing, so it carries `base_analysis.json` inside its own review
artifact and leaves `base_artifact` empty. Prefer the inline copy when it is
there, and fall back to the named artifact otherwise.

Reuse is best effort throughout. A missing or expired artifact, or a token
without `actions: read`, falls back to deriving the base directly — which is what
every run did before any of this existed.

**GitHub Enterprise Server.** `actions/upload-artifact@v4` is not supported
there, which is why the review artifact has always been restricted to
github.com. The stored analyses are restricted the same way, so a GHES review
derives the base from the committed baseline on every run. That is the same work
it did before, just without the reuse.
