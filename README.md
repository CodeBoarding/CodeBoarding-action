# CodeBoarding Action

One GitHub Action with two modes:

- **`review`** (default) compares a pull request's head with its merge base, posts an inline Mermaid architecture diff, and uploads both analyses as a workflow artifact.
- **`sync`** updates the versioned analysis state used by future incremental runs. By default it saves to a branch of its own, so code branches are never written.

The action is a thin wrapper around the [CodeBoarding](https://github.com/CodeBoarding/CodeBoarding) CLI. Analysis logic and provider defaults live in Core, not in this repository.

[CodeBoarding](https://github.com/CodeBoarding/CodeBoarding) · [Website](https://codeboarding.org) · [Examples](https://codeboarding.org/diagrams) · [VS Code extension](https://marketplace.visualstudio.com/items?itemName=Codeboarding.codeboarding) · [Discord](https://discord.gg/T5zHTJYFuy)

## Set up

CodeBoarding runs from one workflow, `.github/workflows/codeboarding.yml`, with a `review` job and a `sync` job. Each job asks only for the permissions it needs. Replace `main` with your default branch:

```yaml
name: CodeBoarding

on:
  pull_request:
    types: [opened, reopened, synchronize]
  issue_comment:
    types: [created]
  push:
    branches: [main]

permissions: {}

# One review at a time per pull request, and one sync at a time per branch. Two
# pushes in quick succession would otherwise analyze concurrently, both starting
# from the same older analysis instead of the newer one continuing from its
# predecessor, and both writing the one sticky comment, so the run for the older
# commit could win. Queue rather than cancel, so a /codeboarding command waits for
# a running review instead of killing it.
concurrency:
  group: codeboarding-${{ github.event.pull_request.number || github.event.issue.number || github.ref_name }}
  cancel-in-progress: false

jobs:
  review:
    if: >
      (github.event_name == 'pull_request' &&
       github.event.pull_request.head.repo.full_name == github.repository) ||
      (github.event_name == 'issue_comment' && github.event.issue.pull_request != null &&
       startsWith(github.event.comment.body, '/codeboarding') &&
       contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association))
    runs-on: ubuntu-latest
    timeout-minutes: 180
    permissions:
      contents: read
      actions: read        # download the analysis an earlier run published
      pull-requests: write
      issues: write
      id-token: write
    steps:
      - uses: CodeBoarding/CodeBoarding-action@v1
        with:
          llm: hosted   # or license, or a provider name -- see Authentication

  sync:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    timeout-minutes: 180
    permissions:
      contents: write
      actions: read        # catch up from an analysis a review saved
      id-token: write
    steps:
      - uses: CodeBoarding/CodeBoarding-action@v1
        with:
          mode: sync
          llm: hosted
```

A first analysis of a large repository, around a million lines, can take over an hour, hence `timeout-minutes: 180`; GitHub bills the minutes used, not the limit.

Both jobs use the default `codeboarding_analysis_location`, so review always reads the analysis where sync saves it. If you set it, set it in both jobs. Keep both jobs in this one file: a repository running CodeBoarding from more than one workflow file is an [older setup](#moving-an-existing-setup), which the CodeBoarding dashboard flags and offers to fold into one.

## Review pull requests

The `review` job's automatic runs review both draft and non-draft pull requests and update one sticky **CodeBoarding review** comment. Opening, reopening, or pushing a commit runs analysis; changing only the draft state does not. A trusted repository owner, member, or collaborator can comment `/codeboarding` to analyze the current PR head again, including on fork PRs; every command creates a new result comment.

`synchronize` re-runs the review on every push to the branch. Each of those runs covers only the commits pushed since the previous one, so a push costs a fraction of a first analysis — and a pushed commit is the only thing that builds the reusable analysis, since GitHub gives comment-triggered runs a read-only cache. Drop `synchronize` from the list if you would rather spend one analysis per pull request than one per push.

Keep the `concurrency` block if you keep `synchronize`: it is what makes a push continue from the push before it, and what stops a slower run for an older commit from overwriting the review comment for a newer one. Set `cancel-in-progress: true` instead to abandon a superseded run rather than queue it, which costs less when branches are pushed to rapidly, at the price of no analysis for the commits in between.

`/codeboarding` analyzes the current head, reusing this pull request's previous analysis when there is one. It takes no arguments.

The action checks out and analyzes the exact PR head SHA, and compares it with the PR's **merge base** — the commit the branch forked from, which is what GitHub's own "Files changed" tab uses. Commits pushed to the base branch after the fork point are therefore not reported as this PR's changes; the comment notes how far behind the branch is instead. It does not commit generated files to either branch.

Automatic fork runs are skipped because the `pull_request` event does not receive hosted OIDC credentials. A trusted `/codeboarding` command runs the released action code from the base repository and checks the fork's source into a separate analysis directory; it never executes an action definition from the fork with privileged credentials.

A review run uploads `codeboarding-review-<run_id>-<attempt>`:

| File | Contents |
|---|---|
| `analysis.json` | the head analysis, at `head_sha` |
| `health_report.json` | the head's health findings, when the engine produced any |
| `metadata.json` | which commits that graph describes, and the name of the base artifact — see [the field list](docs/COMMIT_STRATEGY.md#what-a-run-publishes) |

The graph it was compared against is published separately, named for the commit
it describes, because the merge base rarely changes during a pull request and a
copy per run would store the same bytes over and over. Read
`metadata.base_artifact` and fetch that artifact by name; the graph inside it is
`analysis.json`, and `metadata.base_artifact_id` records exactly which artifact
this review used, since two can share a name and disagree.

Every artifact the action publishes carries a `metadata.json` with a `kind`: `review`
for the review artifact, `base` for every stored analysis, `service` for the review
service's answers. Check it rather than
inferring from the payload: a stored analysis is otherwise indistinguishable from a
review artifact.

The action requests 14-day retention for it; a repository or organisation policy can shorten that, so treat an artifact's own `expired` flag as the truth rather than any fixed window. When a pull request outlives its review artifact, `/codeboarding` regenerates it at the cost of one incremental over the pull request — the base graph is kept longer and does not need re-analyzing.

### Reused analysis

Every analysis a run makes is stored as a workflow artifact named `codeboarding-base-<commit>-<tree>`, for the commit it describes and that commit's tree without the analysis files `sync` commits. A run hands Core the nearest stored analysis it may use, and Core brings it up to date: nothing to do when nothing changed, a replay when the depth changed, a regrouping when the CodeBoarding version or the model changed, otherwise an incremental update of the files that changed.

Each review seeds the head analysis from this pull request's own previous run, so a run only covers the commits pushed since it; a small `codeboarding-warmstart-pr<N>` artifact points the next run at it. With nothing to continue, the head starts from the merge base's analysis: the one stored for that commit, the analysis branch's entry for it, or the analysis of the base branch fewest files away from it, older or newer. Only when there is none is the base built from scratch, once: a second review that needs the same base waits for the first one's job instead: it takes the base when that job has stored it, fails with a link to that run when it failed, and builds the base itself only when that run was cancelled or timed out. Sync continues from the analysis branch's latest entry, or from a stored analysis of the same files grown from it, such as a pull request's head after a squash merge. A run that fails keeps its static analysis briefly, so the next one starting from scratch does not redo it. `fresh_analysis: true` reuses nothing.

A missing artifact, an expired one, or a token without `actions: read` all mean the run looks further, and at worst analyzes from scratch. Any other GitHub API error is retried once, and then fails the run rather than paying for an analysis from scratch. The token is `github_token`, even when the workflow also exports `GH_TOKEN`. Stored analyses are read only when the run that produced them worked on this repository's own code, so a fork cannot leave one behind for a later run to load. On GitHub Enterprise Server, where `actions/upload-artifact@v4` is unsupported, nothing is stored or reused and every review derives from the committed baseline.

Because artifacts are readable and writable from every trigger, all paths behave the same: an automatic run, a `/codeboarding` command and a manual dispatch each reuse the previous analysis and publish their own. A head analysis is continued only when it grew from the very base graph this run compares against: two analyses of one commit need not name components alike.

The review service's answers (journeys, architecture and merge-risk checks) are kept per pull request as `codeboarding-service-pr<N>`, when all three answered as fully as asking again could make them, under a key of what the three requests send (both analyses as the service reads them, the head and merge base, the pull request's text, changed files and source), the service URL and who calls it (hosted, license or the run's own provider and model). A review whose key is equal, such as a rerun, a `/codeboarding` command or a reopen with nothing pushed, puts those answers in its artifact and comment and sends the service nothing. The service reports no version before it answers, so a redeployment at the same URL is not noticed until a push or the artifact's expiry.

Fork pull requests never carry an analysis forward. They are reviewed on request, each review starts from the base, and nothing they produce is read by a run on this repository's own code: untrusted code must not shape state that a later run loads. The action also accepts `pull_request_target`, which runs on the base branch ref and lets both share one chain; that trigger has its own trade-offs (a PR that adds this workflow will not run it until merged, and the fork gate becomes load-bearing), so `pull_request` remains the recommended default.

### Pull requests that change nothing analysed

A pull request whose changed files are all outside what the engine analyses (docs, configuration, CI, tests the ignore file excludes, or a language the engine does not read) cannot have moved the architecture. The action says so by comparing the two analyses it already holds: the engine records a content hash for every file a component owns, and the review counts the analysed files whose hash differs between the base and the head, including files added or removed. At zero, no byte of analysed code changed, and the comment says `(no analysed file changed)` after the component count. If the count of changed components is not zero at the same time, the analysis grouped the same code differently, and the comment says that too rather than presenting it as a change. The review artifact's `metadata.json` carries the count as `analysed_files_changed` (a string, like every other field there, and `unknown` when either analysis has a file without a hash).

Every review comment ends with a machine-readable HTML comment, `<!-- codeboarding: platform_url=… changed=… analysed_files_changed=… head=… -->`, for readers that should not parse the prose or the diagram. The progress comment carries the platform link from the start, so a pull request can be opened there while the run is still going.

## Authentication and providers

The `llm` input is required and says where analysis credentials come from. There are
three answers, and the action never picks one for you:

```yaml
    with:
      llm: hosted                                        # CodeBoarding's free tier
```
```yaml
    with:
      llm: license                                       # a CodeBoarding plan
      license_key: ${{ secrets.CODEBOARDING_LICENSE }}
```
```yaml
    with:
      llm: anthropic                                     # your own provider key
      anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
```

`hosted` and `license` run through CodeBoarding's proxy and need `id-token: write`, which
mints short-lived credentials per request and stores no LLM secret in your repository. A
provider key is used directly and needs no OIDC permission.

**An empty value is never a fallback.** If you name a provider and its key is missing --
because the secret does not exist yet, or is misspelt — the run fails in its first
seconds and says which input and which secret to fix. It does not quietly analyze on
CodeBoarding's hosted tier instead. That was the old behaviour, and it meant a repository
could report an Anthropic review that Anthropic never produced.

The same rule makes the combinations explicit rather than order-dependent:

| Workflow says | Result |
|---|---|
| nothing | refused: `llm` is required |
| `llm: hosted` | the free tier |
| `llm: hosted` + any provider key | refused: pick one |
| `llm: hosted` + `license_key` | refused: use `llm: license` |
| `llm: license` without `license_key` | refused: names the secret to add |
| `llm: hosted` or `license` + `model`, `agent_model` or `parsing_model` | refused: CodeBoarding picks the model on its own key; bring your own key to choose one |
| `llm: anthropic` + `anthropic_api_key` | Anthropic, directly |
| `llm: anthropic`, key empty or absent | refused: names the input and the secret |
| `llm: anthropic` + `openai_api_key` | refused: a second provider's key |
| `llm: anthropic` + key + `license_key` | Anthropic, on a CodeBoarding plan |

A licence alongside your own key is deliberately allowed: it says "my CodeBoarding plan,
my own tokens". **Your key always wins.** The analysis calls your provider directly, so
the licence is recorded and reported but not spent, and nothing meters that combination
today. The job summary says so on every run, rather than leaving you to infer it from the
tier name.

The review guide and architecture checks are the exception to "directly": their code
runs on CodeBoarding's service, so your key travels with that request, is used for that run
and is neither stored nor logged. A provider the service cannot call, such as a custom base
URL, LiteLLM or a self-hosted Ollama, keeps its key on the runner: those features make no
model call, and the run never falls back to CodeBoarding's model.

The action independently calls `POST /v1/review-guide` and `POST /v1/architecture` on the
same `review_guide_url` base URL. There is no discovery request. Both receive the same
required analysis inputs. The guide endpoint returns `{guide, usage, timingsMs}`; the action
saves the bare guide as `review_guide.json`. Architecture returns `{envelope, usage}`; its
envelope is saved unchanged as `closed/architecture.json`, including partial, skipped and
failed results. Failure of either request does not prevent the other or fail the review.
The guide's request body, the same xz-compressed bytes the service receives, is saved as
`closed/bundle.json.xz`, so the guide can be generated again later from the same inputs. It
never carries `source.json`, and it is left out when no guide request goes out.

A third request, `POST /v1/merge-risk`, goes to the same base URL at the same time and sends
no analysis: only the pull request's title, description and changed files with their patches, as
GitHub lists them. The service counts size and tests itself, asks a fixed eight-question checklist
about the diff (sign-in and access, billing, stored data, releases, dependency and platform versions,
public interfaces), has a model decide each answer and a second pass drop the false alarms, with a
sentence and the changed line behind each risk it keeps. With your own provider key it sends the
same provider headers as the guide: your model makes the decision and the review, and the
checklist's classifier, which only CodeBoarding's key can reach, is skipped. The request says
`"version": 2`; the service lets no model read an earlier version's diff, since that Action sent no
provider headers even for a run with its own key. With
`closed_features_source: false` it sends neither patches nor the description, only each file's
path, additions and deletions; a diff too large to send with its patches goes the same way.
Without patches the checklist cannot run: the answer comes back `partial` with size and tests only,
the run logs a notice, and the web platform shows the level as not assessed rather than reading the
silence as clean. This input does not keep code from the review guide, whose request carries the
changed files at both commits.
The answer is saved as `closed/merge_risk.json` with the head it describes, and summed up in one
hidden line of the review comment, `<!-- codeboarding:merge_risk {json} -->`, which the web
platform's dashboard reads. When the request fails, or the pull request moved on to a newer head
during the run, neither is written and the run logs one notice.

Only architecture receives optional `source.json`: tracked Python, JavaScript/TypeScript
and C# files (`.py`, `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.cs`, `.csproj`), excluding
dependency/build directories, docs/public/fixtures, minified JS and TypeScript declarations.
Symlinks are not read. Individual files are capped at 300 KB and source at 16 MB. If adding
source exceeds the 4.3 MB compressed request limit, it is omitted with a reason; architecture
still runs with the required inputs. `closed_features_source: false` also omits source, and
merge risk then sends its file list without patches and leaves out the pull request's description.
An unsupported provider skips the guide, but architecture can still return measured findings, and
merge risk returns size and tests only (`unchecked: no_model`).

A fourth request, `POST /v1/interface`, reads what one commit provides to and requires from other
repositories: the packages it publishes and depends on, the symbols it imports, the HTTP routes it
serves and calls, the services and hosts it runs or reaches, and the repositories and actions it uses.
The service parses and calls no model, so no provider headers are sent. The request carries the
analysis's component tree (which component holds each file, nothing more), the repository's newest 100
tag names, and `dependency-evidence.json`: evidence of its dependencies, which holds code only as the
statements and the few picked lines below, each a few lines long. It is every tracked path; the full
text of its manifests and lockfiles (npm, yarn, pnpm, pyproject, setup.cfg, requirements, uv, poetry,
Maven, Gradle with its properties and version catalogs, .NET project and package files) and TypeScript
configs; the full text of its configuration files (Docker Compose files, `.env.example`,
`appsettings*.json`, Spring's `application*` and `bootstrap*` files, `.gitmodules`, `CNAME`, Kubernetes
manifests and Helm templates, and a Helm chart's `values*.yaml`), but a Kubernetes `Secret` document,
which is sent as empty lines; the full text of its JSON Schemas (`*.schema.json`); the install lines
(`pip`, `uv`, `npm`, `yarn`, `pnpm`, `dotnet` and the like, with their `\` continuations) of workflows,
Dockerfiles, CI files and shell scripts; the import, package and namespace statements of `.py`, `.ts`,
`.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.java`, `.kt` and `.cs` files, each with its
line, read past comments and strings (minified JS and TypeScript declarations are not read); and from
the same files and the step files, the few lines that hold an address (a string with a `/` or a dotted
name such as a host or a file name), a decorator's, annotation's or attribute's strings and what it
decorates, an environment or configuration read, a route handler's export, or in a step file a URL or
`uses`, `curl`, `git`, `docker` and the like, each with the lines that open and close its call (five at
most), or with its whole run of decorators and their declaration (twelve at most). A line over 2,000
characters is never sent. Every configuration file but a JSON Schema (which holds no values), statement
and line is sent with its secrets blanked: the value of every key named like a password, secret, token,
key, credential or signature (a Kubernetes env `value:` under such a `name:` too), the userinfo of every
URL (`user:password@`, a DSN's key) and every bearer token. A `.env` file, or any `.env.*` but
`.env.example`, is never read. Vendored directories and `dist/` are left out, and so is a path with a
backslash or over 4,096 characters, which the service would refuse. A test path (in a test, fixture or
benchmark folder, a .NET `*.Tests` or `*.IntegrationTests` project, or a test's file name) sends its
path and nothing else, and so does a `setup.py` at any depth (its path marks a Python project), and an
example folder's lockfiles are not sent. A manifest, configuration or other YAML file over 8 MB, and a
code file or step file over 1 MB, is not read, and a file whose statements or lines cannot be read, or
with a line too long to send, does not send them; each is listed as left out rather than failing the
request. A repository of 10,000 to 17,000 files measured 0.6 to 0.8 MB compressed without lines. The
request as sent must fit both of the service's limits, 4.3 MB compressed and 64 MiB of JSON; when it
does not, lines are dropped one file at a time, then configuration files, then statements, then package
manifests, each from the end of path order. The request lists every path left out, so the service can
tell a cut interface from a whole one, and the log names how many and which.
The answer, `interface.json`, is saved byte for byte, so an unchanged repository gives the same file:

- In a review, the head's goes in the artifact as `closed/interface.json` and the merge base's as
  `closed/interface.base.json`. The two are compared, so a stored base interface from another extractor
  version than the head's is asked for again. When the head's interface failed, the base is not asked
  for and no `closed/interface.base.json` is saved, since there is nothing to compare it with.
- In sync, it is saved beside `analysis.json` in the same commit on `codeboarding/baseline` (a rerun that
  changes nothing commits nothing). With `codeboarding_analysis_location: in_place` it is not committed
  to the code branch, since the commit it names changes on every push and every push would become a
  commit; on GitHub Enterprise Server, which stores nothing, in_place does not read it at all. Sync sends
  only the run's OIDC token, never `github_token`, which can write to the repository, so the sync job
  needs `id-token: write`.

Each interface is read after the run's analyses are stored, so a slow or failing service never delays or
loses an analysis: in sync in a step of its own before delivery, and in a review beside the journeys,
architecture and merge-risk requests, so the review comment waits for it no longer than for them. It is
bound to 5 minutes, evidence collection, checkout of the merge base and the service call included, and
never fails the run. Every answer is kept in the interface store, a workflow artifact named
`codeboarding-interface-<commit>-<tree>` beside the stored analysis of the same commit, with the request
as sent (`request.json.xz`) and a key of what decides that request beyond the commit and tree: the
service URL, the tags, the analysis it carries and the version of the evidence rules. Sync and a review's
merge base share it, so the base of a review is the one sync stored, or the one the first review of that
base stored. A rerun for the same commit and tree compares keys before it reads anything:

- an equal key with a final answer (an interface, or `too_many_entries` or `over_budget`, which the same
  request always gets again) reuses that answer, with no checkout, no evidence and no call;
- an equal key without one sends the stored request again as it is;
- any other key, such as a new tag, collects the evidence and asks with a new request.

Any other answer (a timeout, a 5xx, a network failure, a refused caller) is stored as
`codeboarding-interface-<commit>-<tree>-partial` for 3 days and never replaces a final one: when a run
gets no final answer and a final one is stored for its commit, that one is saved and committed, in a
review only when it is from the head's extractor. A review's two interfaces always come from one
extractor: a stored side from another is asked for again. A final interface is kept 30 days, a review
head's as long as its analysis. A run on a fork stores neither its head nor its base, and
`fresh_analysis: true` reuses nothing.

**Sync now sends this repository's manifests, configuration files (secrets blanked), import statements, address lines and file list to the service on every push** while
`closed_features_source` is on, which is the default. Set it to `false` to keep them on the runner.

When the service gives no interface, an error document is saved in its place, wherever the interface
would have been, so a reader can tell a failed read from none:

```json
{"repo": "owner/name", "sha": "<commit>", "error": "too_many_entries", "family": "npm", "detail": "too many npm entries to read (the service answered 422)"}
```

When the service answered with an error that names its code, `error` is that code as the service sent it:
`auth` for a refused caller, `bad_bundle` for a request it could not read, `not_found` for a missing
route, `over_budget` for an extraction over its time or memory, `too_many_entries` for a family over its
cap on entries (the only code that also carries the service's `family`), `too_large` for an interface too
large to answer and `failed` when the service broke. `error` is `request_failed` for anything else: an
error answer that names no code, a `too_many_entries` answer without its family, no answer within 3
minutes, an answer that is no interface of the commit asked about, a request too large to send, the
step's 5 minutes running out, or in sync a missing `id-token: write`. `detail` is one line for people, at
most 500 characters, a cut one ending in `...`. Each is one line in the log, a notice unless the service
answered 401, 402, 403 or 404 or the request was not sent; none fails the run or the step. A sync whose
interface step was killed before saving anything commits none, so `codeboarding/baseline` never keeps an
older commit's interface.
With `closed_features_source: false`, or an empty `review_guide_url`, it is not asked for and nothing is
saved: a sync removes it from the baseline.

### Providers

Each provider has its own inputs, so which key a workflow uses is readable from the file
without knowing any precedence rules.

| `llm` | Provider | Inputs | Needs at least one of |
|---|---|---|---|
| `anthropic` | Anthropic | `anthropic_api_key` | `anthropic_api_key` |
| `aws_bedrock` | AWS Bedrock | `aws_bedrock_api_key`, `aws_bedrock_region` | `aws_bedrock_api_key` |
| `cerebras` | Cerebras | `cerebras_api_key` | `cerebras_api_key` |
| `deepseek` | DeepSeek | `deepseek_api_key`, `deepseek_base_url` | `deepseek_api_key` or `deepseek_base_url` |
| `glm` | GLM | `glm_api_key`, `glm_base_url` | `glm_api_key` or `glm_base_url` |
| `google` | Google Gemini | `google_api_key` | `google_api_key` |
| `kimi` | Kimi | `kimi_api_key`, `kimi_base_url` | `kimi_api_key` or `kimi_base_url` |
| `litellm` | LiteLLM | `litellm_api_key`, `litellm_base_url` | `litellm_base_url` |
| `ollama` | Ollama | `ollama_api_key`, `ollama_base_url` | `ollama_base_url` |
| `openai` | OpenAI | `openai_api_key`, `openai_base_url` | `openai_api_key` or `openai_base_url` |
| `openrouter` | OpenRouter | `openrouter_api_key` | `openrouter_api_key` |
| `opper` | Opper | `opper_api_key` | `opper_api_key` |
| `orcarouter` | OrcaRouter | `orcarouter_api_key` | `orcarouter_api_key` |
| `requesty` | Requesty | `requesty_api_key`, `requesty_base_url` | `requesty_api_key` |
| `vercel` | Vercel AI Gateway | `vercel_api_key`, `vercel_base_url` | `vercel_api_key` or `vercel_base_url` |

Each provider has exactly one accepted spelling, and its inputs are named after it, so
`llm: X` always pairs with `X_api_key`. There are no aliases: a second spelling is another
thing to document and keep in step, and an unrecognised value is refused with the accepted
list. `ollama` and `litellm` are selected by their endpoint rather than a key, which is why
a key alone does not configure them — that mirrors how Core itself decides.

This table is generated from [`scripts/action/supported-providers.json`](scripts/action/supported-providers.json),
which mirrors the CodeBoarding release this action pins. `tests/test_provider_table_drift.py`
installs that release in CI and fails if the two disagree, so a provider cannot be added
to Core and silently stay unreachable here.

### Reporting

Every run reports what it resolved, so the answer never has to be inferred from behaviour:

- outputs `llm_tier` (`hosted`, `license`, `byok`, `byok+license`), `llm_provider` (empty
  on the hosted tiers, where the upstream is ours rather than yours), and
  `llm_config_error` (empty when configured);
- a job-summary table naming the tier and provider;
- on a configuration failure, an error annotation and — in review mode — a pull request
  comment with the fix, so the person who has to add the secret sees it where they are.
- when the provider rejects the key or its quota runs out during the analysis, the run fails
  with an error annotation saying which, and in review mode the failure comment says it too.
  No partial analysis is published.

When your CodeBoarding quota is exhausted, the failure reason links to
[buy a CodeBoarding license](https://codeboarding.org/pricing) or suggests waiting for your
weekly reset. If CodeBoarding's hosted provider runs out of quota, the failure reason identifies
a CodeBoarding service issue. Own-provider quota failures retain their provider billing guidance.

## Model selection

All model inputs are optional and are passed directly to Core. The action checks one thing: with
`llm: hosted` or `license` it refuses them, because CodeBoarding picks the model on its own key.
Bring your own key to choose one:

```yaml
        with:
          model: google/gemini-3.7-flash
          agent_model: anthropic/claude-sonnet-4 # optional analysis-only override
          parsing_model: openai/gpt-5-mini       # optional parsing-only override
```

Precedence is intentionally simple:

| Work | Resolution |
|---|---|
| Analysis | `agent_model` → `model` → active provider's Core default |
| Parsing | `parsing_model` → `model` → active provider's Core default |

Set only `model` when both jobs should use the same model. Set either specialized input only when that job needs a different model. Model identifiers are not secrets and can be stored in GitHub repository variables.

## Keep the baseline current

Sync mode saves Core's persisted incremental-analysis state under `.codeboarding/`:

- `analysis.json`
- `fingerprint.json`
- `static_analysis.pkl`
- `static_analysis.sha`
- `codeboarding_version.json` when emitted by Core
- `health/health_report.json`

It does **not** render or commit architecture Markdown, and leaves every other file alone, including user-authored CodeBoarding configuration such as `health/health_config.json` and `health/.healthignore`.

Sync keeps the analysis of your repository's default branch current. `codeboarding_analysis_location` decides where that analysis is stored, `codeboarding/baseline` by default. The `sync` job does this, on pushes to the default branch: a sync that runs on any other branch, from any event, fails in seconds, before anything is installed.

`main` is only read. Each sync adds one commit to `codeboarding/baseline` in the same repository, an orphan branch that shares no history with `main`. It holds the `.codeboarding/` files listed above, plus `.codeboarding/source.json` naming the commit they describe and the configuration that made them; the commit message carries both as `CodeBoarding-Source:` and `CodeBoarding-Config:` trailers. Pushes only ever fast-forward, and no code branch is ever written, so the `push` trigger needs no `paths-ignore` and a protected `main` needs no exception. Reviews read their base from the branch, and the web platform reads the latest diagram from it. The [analysis branch section](docs/COMMIT_STRATEGY.md#the-baseline-branch) covers what happens if the branch is deleted, and a ruleset you should import to protect it: sync and review load a pickle from it.

The branch push itself needs nothing beyond `contents: write`: the first sync creates the branch with an ordinary push. If you import the ruleset that protects it, import the [GitHub Actions variant](docs/baseline-branch-ruleset-actions.json): the example pushes with the default `github.token`, which the CodeBoarding app ruleset refuses, so the sync would fail at the push after a full analysis.

If sync pushes with an App token or a personal access token rather than the default `github.token`, its push to `codeboarding/baseline` starts your own `on: push` workflows, which then run on a branch with no code and fail. Exclude it from them:

```yaml
on:
  push:
    branches-ignore: ['codeboarding/**']
```

Entries are keyed by the commit they describe, so renaming the default branch, say `master` to `main`, just continues incrementally.

The first run, or one without a compatible saved analysis to continue from, is a full analysis. Otherwise sync asks Core for an incremental update. If the generated state is unchanged, no commit is created. If the synced branch advances while analysis is running, the result is still saved for the commit it analyzed, unless the analysis branch already holds a newer commit's.

### Keep the analysis on the code branch

Set `codeboarding_analysis_location: in_place` to commit `.codeboarding/` to the synced branch itself instead, next to the code. Set it on the review job as well, so reviews read it from there, and add a `paths-ignore` so sync's own commit does not trigger another sync:

```yaml
on:
  push:
    branches: [main]
    paths-ignore:
      - '.codeboarding/analysis.json'
      - '.codeboarding/fingerprint.json'
      - '.codeboarding/static_analysis.pkl'
      - '.codeboarding/static_analysis.sha'
      - '.codeboarding/codeboarding_version.json'
      - '.codeboarding/health/health_report.json'

# ...
      - uses: CodeBoarding/CodeBoarding-action@v1
        with:
          mode: sync
          llm: hosted
          codeboarding_analysis_location: in_place
```

The list names only generated files on purpose: an edit to `.codeboarding/.codeboardingignore` or the health configuration changes what is analyzed, and must still trigger a sync. Sync pushes to `main` directly, so a branch rule protecting `main` needs the identity sync pushes with (the CodeBoarding app, or GitHub Actions for the default token) as a bypass actor, or a `github_token` that may push there.

### Moving an existing setup

Before this release sync committed `.codeboarding/` to the synced branch by default; it now saves to `codeboarding/baseline`, and runs on the default branch only. A workflow that set `sync_strategy: push` keeps committing to the code branch, and one that set `sync_strategy: pull_request` moves to the analysis branch, each with a warning. A `target_branch` naming a branch other than the one sync runs on fails, since sync now analyzes the branch it runs on. A workflow that set none of them moves to the analysis branch; the `.codeboarding/` committed on the code branch is then no longer updated. Separate review and sync workflow files still run, but belong in [one file](#set-up). The CodeBoarding dashboard flags all of these and opens the pull request that moves them; to make the move yourself, paste this into your coding agent:

```text
Move this repository's CodeBoarding sync to the codeboarding/baseline analysis branch.
1. Put the review and sync jobs that run CodeBoarding/CodeBoarding-action in one
   file, .github/workflows/codeboarding.yml, as the action README's "Set up" shows,
   and delete the workflow files they came from once nothing else is left in them.
2. In those jobs, remove the sync_strategy, target_branch, force_full and
   codeboarding_analysis_location inputs if set, and any workflow_dispatch trigger
   that starts the sync job. Keep every other input. List only the default branch
   under the push trigger.
3. Delete the files sync generated from the default branch:
   .codeboarding/analysis.json, fingerprint.json, static_analysis.pkl,
   static_analysis.sha, codeboarding_version.json and health/health_report.json.
   Leave everything else under .codeboarding/.
4. Remove the paths-ignore entries for those files from the push trigger, and any
   .gitattributes lines that mark them as linguist-generated.
5. Open a pull request with these changes. After it merges, close any open
   pull request from the codeboarding/sync branch and delete that branch.
```

The first sync after the merge creates `codeboarding/baseline`, catching up from a saved analysis when there is one. To keep committing to the code branch instead, set `codeboarding_analysis_location: in_place`, as [above](#keep-the-analysis-on-the-code-branch).

## Problem history

Off by default. With `problem_history: 'true'` on the sync job, every sync (a push to the analysed branch) keeps a list of this repository's problems for the CodeBoarding Briefing: issues that report a bug, and merged changes that later needed a fix. Without it nothing is sent and nothing is written.

```yaml
  sync:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    timeout-minutes: 180
    permissions:
      contents: write        # also writes codeboarding/briefing
      actions: read          # also reads merged pull requests' review artifacts
      issues: read
      pull-requests: read
      id-token: write
    steps:
      - uses: CodeBoarding/CodeBoarding-action@v1
        with:
          mode: sync
          llm: hosted
          problem_history: 'true'
```

What is sent to `POST /v1/briefing` on `review_guide_url`, authenticated with the run's OIDC token (plus `license_key`, when set) and never with its `GITHUB_TOKEN`:

- **Issues**, never pull requests. The first run reads the open issues and those closed in the last 90 days, at most 1000 of each; later runs read those updated since, at most 1000, plus up to 100 stored open issues whose linked pull request is still open, taking turns when there are more. Later runs pick up what a limit skipped. For each: number, title, the first 2000 characters of the body, URL, state, open, close and update times, the author's login, bot flag and association, labels, assignees, the closing pull request, and linked pull requests (number, title, URL, state, draft, review decision, checks, author, last update, whether it closes the issue).
- **Every open issue's number** (up to 5000), by the first update of each day (UTC), so the service can drop one that was deleted, transferred or made a discussion.
- **Merged pull requests** into the analysed branch: the last 56 days on the first run, then those merged since, scanning at most the 1000 most recently updated. At most 500 a run, oldest first, so later runs read the rest. For each: number, title, URL, author, merge time, approvers and up to 300 changed paths. No code and no diffs.
- **Architecture findings**: the `closed/architecture.json` from each one's newest successful CodeBoarding review artifact, for at most 40 merges per run plus 10 merged in the last 14 days (the artifact's retention) whose findings were not found yet. Only a review of this repository's own branch counts, never a fork's, and only when the artifact's `metadata.json` names that pull request. Artifacts over 50 MB are not downloaded, and neither file is read past 1 MB. Findings that would take the request over the service's size limit wait for a later run.
- **The current problem list**, which the service updates and sends back. It keeps none of this.

What is written: one file, `problems.json`, on `codeboarding/briefing`, one commit per update (`Update problem history (<n> problems, through #<pr>)`) through the git data API. Like `codeboarding/baseline`, that branch is an orphan that is never merged and holds no workflow, so writing it runs nothing. It holds the last 56 days of merged pull requests, the issues above without their body (only the first sentence, and a `Priority:` line or CodeBoarding marker), High and Medium architecture findings, and the problems derived from them with a short status and priority history. The CodeBoarding web platform reads it from there.

The update runs after the baseline is saved, stops itself after 10 minutes and never fails the run: a missing permission, an unreachable service, a busy branch or a ruleset on `codeboarding/briefing` is a notice or warning in the log. Without `id-token: write` the update is skipped with a notice rather than sending the `GITHUB_TOKEN` in its place, since that token can write to this repository. `review_guide_url: ''` turns it off with the review features. Delete the branch to drop the history; the next sync starts it again.

## Inputs

| Input | Mode | Default | Description |
|---|---|---|---|
| `mode` | both | `review` | `review` or `sync`. |
| `llm` | both | **required** | `hosted`, `license`, or a provider name. No default. |
| `<provider>_api_key` | both | empty | That provider's key, e.g. `anthropic_api_key`. See [Providers](#providers). |
| `<provider>_base_url` | both | empty | That provider's endpoint, where it has one. |
| `aws_bedrock_region` | both | empty | Bedrock region. Core defaults to `us-east-1`. |
| `license_key` | both | empty | CodeBoarding license. Required by `llm: license`. |
| `model` | both | empty | Default model for both analysis and parsing. |
| `agent_model` | both | empty | Analysis-only override for `model`. |
| `parsing_model` | both | empty | Parsing-only override for `model`. |
| `depth_cap` | both | `2` | Positive integer maximum analysis depth. Write it as a positive whole number (`4`, not `04` or an expression), the same on every CodeBoarding step in the repository; the action refuses to run otherwise. Changing it re-analyses each stored analysis to the new depth as it is next used. |
| `fresh_analysis` | both | `false` | With `'true'`, the run reuses nothing stored, not even static analysis, and stores what it builds as usual. A review's head still grows from the base it built. |
| `github_token` | both | `${{ github.token }}` | Token for comments and sync delivery. |
| `codeboarding_analysis_location` | both | `codeboarding_branch` | Where the synced branch's analysis is stored: `codeboarding_branch` (on `codeboarding/baseline`, for the default branch; the code is never written) or `in_place` (committed as `.codeboarding/` on the synced branch). Sync saves it there and review reads it from there. |
| `warmstart_retention_days` | review | `5` | Days to keep a pull request head's analysis. Only the pull request's next runs read it; one idle for longer starts again from the base. |
| `review_guide_url` | both | `https://jxivqwx4or6oip3krgdmdaiunm0iaybf.lambda-url.us-east-1.on.aws/` | Experimental. Shared base URL for `/v1/review-guide`, `/v1/architecture`, `/v1/merge-risk` and `/v1/interface`, and for sync's `/v1/briefing` when `problem_history` is on. Saves `review_guide.json`, `closed/architecture.json`, `closed/merge_risk.json`, `closed/interface.json` and `closed/interface.base.json` and the guide's request (`closed/bundle.json.xz`) in the review artifact; sync saves `interface.json` beside `analysis.json` on `codeboarding/baseline`. Interfaces are kept as `codeboarding-interface-<commit>-<tree>` and reused by a rerun. Set to `''` to disable them all. Never fails the run. |
| `closed_features_source` | both | `true` | Whether architecture checks and the interface may read this repository's source. Only the architecture and interface requests carry it, capped in size, and the service keeps nothing. The model sees code around a finding, never the tree. With `false`, source-dependent checks and model review do not run, and the result says so; merge risk sends the changed files' paths and line counts without their patches, and not the pull request's description; the interface is not read, in review or sync. It does not change what the review guide's request carries. |
| `problem_history` | sync | `false` | Opt-in. With `'true'`, each sync sends this repository's issues and merged pull requests to `review_guide_url` and commits the returned problem list as `problems.json` on the orphan branch `codeboarding/briefing`. Needs `contents: write`, `issues: read`, `pull-requests: read`, `actions: read` and `id-token: write` on the sync job. See [Problem history](#problem-history). Never fails the run. |

`target_branch` and `sync_strategy` are deprecated, and read as the `codeboarding_analysis_location` they stand for, with a warning: `sync_strategy: push` as `in_place`, `sync_strategy: pull_request` as `codeboarding_branch`. `target_branch` is accepted only when it names the branch the run is on: the push trigger picks the branch. `force_full: true` is ignored with a warning. Anything the new input cannot express fails, linking to [moving an existing setup](#moving-an-existing-setup).

The `/codeboarding` command, comment heading, Mermaid direction (`LR`), hosted webview URL, commit message, and CodeBoarding 0.16.0 version are intentionally fixed rather than exposed as configuration.

Review mode needs no sync job or committed `.codeboarding` directory. If nothing
stored is near the merge base, it analyses the merge base from scratch, then grows
the PR head's analysis from it and stores both. Later runs continue the PR head's
analysis, while the review still compares the merge base with the current head.

Set `depth_cap` in the action's `with:` block (for example, `depth_cap: 4`), as a
positive whole number, and set the same value on every CodeBoarding step: the review job, the
sync job, and any other workflow that uses the action. A stored analysis made at another
depth is re-analysed to the run's depth before use, so a review at depth 4 next to a sync at
the default 2 would pay for that on every base while every run looked fine. So both modes read the workflows GitHub started the run from
(for a `pull_request` run, the pull request merged into its base, so a branch made before a
depth change still passes; for `pull_request_target` and a `/codeboarding` comment, the base
branch, so a pull request that changes one job's depth fails from the first run after merge)
and fail, naming each step and its depth, unless every
`CodeBoarding/CodeBoarding-action` step has the depth the run was given. Jobs and steps
marked `if: false` are skipped. A step without `depth_cap` counts as the default 2. An expression is
refused, even when every step writes the same one, because it can resolve differently in each job.
This configuration is authoritative: every Core call gets `--depth-cap`, and Core replays a
stored analysis to it, deeper or shallower; a stored `metadata.depth_cap` is never inherited.

`metadata.depth_cap` records the configured maximum; `metadata.depth_level`
records the depth actually reached, which can be shallower. Comparing the cap
avoids rejecting valid state or reducing future rebuild depth when a run stops
early. The action input matches the metadata name and the engine receives only
`--depth-cap`. There are no old-name input aliases. Historical workflows using
the removed `depth_level` action input must switch to `depth_cap`.

This action pins Core 0.14.3 for the `--depth-cap` CLI contract. Publish that Core
release before releasing the action. Earlier eShop evidence predates this final
breaking CLI migration.

## Outputs

| Output | Mode | Description |
|---|---|---|
| `llm_tier` | both | `hosted`, `license`, `byok`, or `byok+license`. |
| `llm_provider` | both | Provider the run used. Empty on `hosted` and `license`: which upstream the proxy routes to is CodeBoarding's decision, not your configuration. |
| `llm_config_error` | both | Configuration failure code, empty when configured. |
| `diagram_md` | review | Path to the rendered Mermaid block on the runner. |
| `n_changed` | review | Number of changed components. |
| `truncated` | review | Whether the graph was reduced to fit GitHub limits. |
| `review_artifact_url` | review | URL of the uploaded head analysis. |
| `seed_source` | review | `pr-chain` when the head grew from this PR's previous analysis, `base` otherwise. |
| `merge_base_sha` | review | Merge base used as the comparison baseline. |
| `analysis_mode` | sync | `incremental` or `full`. |
| `files_written` | sync | Number of persisted analysis artifacts produced. |
| `committed` | sync | Whether a baseline commit was delivered. |

## GitHub Enterprise Server

Repository fetches, comments, and pushes use `github.server_url`; GitHub.com is not hardcoded for repository operations. The hosted CodeBoarding webview and LLM proxy remain CodeBoarding-operated production services.

## Local test harness

Render a diff without making LLM calls:

```bash
tests/run_local.sh --base-json /tmp/base.json --head-json /tmp/head.json
```

Run the local analysis pipeline:

```bash
export OPENROUTER_API_KEY=sk-or-...
python -m pip install codeboarding==0.16.0
tests/run_local.sh --repo /path/to/repo --base main --head feature
```

## License

MIT. See [LICENSE](LICENSE).
