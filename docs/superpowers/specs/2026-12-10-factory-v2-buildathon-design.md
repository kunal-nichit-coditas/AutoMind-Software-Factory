# AutoMind Factory v2 — Buildathon Design

Date: 2026-12-10
Status: draft
Builds on: `2026-12-09-software-factory-design.md` (v1, merged in PR #1)

## 1. Intent (the why)

v1 builds small new Python apps from a one-line request. The buildathon (Saturday) needs
something different: **a hands-off factory that takes an unknown existing codebase plus a
problem statement, reads the codebase, implements the feature, absorbs a change request that
arrives mid-run, and reports its progress to a central URL**, all on free open-weight models.
Prior work is allowed, so v2 is built and rehearsed before Saturday.

### Buildathon rules that bind the design
- Morning: guidelines + reporting protocol are shared; open-weight model access is shared.
- ~2-3 pm: problem statement + codebase revealed; we fork the repo; the factory runs hands-off.
- Midway: a change request arrives; the factory must absorb it.
- Every few minutes the factory reports to a central URL: tasks done, stage, cost, commits, tests.
- Free open-weight models only (not Claude, not Gemini).
- Human input only when truly needed; **every input is reported**.
- No cloud infrastructure needed.

### Judging criteria → where v2 answers each
| Criterion | v2 answer |
|---|---|
| The feature works | Aider as the editing engine; per-task test gate; final acceptance gate |
| Code standards | Project's own lint/format commands as a gate; reviewer checks conventions captured by Scout |
| Autonomy | No human gates by default; only `BLOCKER` questions; all inputs reported |
| Clear handoffs | Every station hands over a named file in `.factory/`; tasks live in `.factory/tasks.json` |
| Factory tests its own work | Baseline test run, per-task tests (new tests required), final full run |
| Reads the codebase first | Scout station runs before any planning; output `.factory/01-codebase.md` |
| Tokens and time | Every LLM call (ours and Aider's) records tokens; times per station/task |
| Observability and gates | Event stream → dashboard, reporter, replay; deterministic gates before AI review |

## 2. Goals, non-goals, anti-goals

**Goals**
- Work on any forked repo whose test/lint commands can be detected or configured.
- Read the codebase before planning; record what it learned.
- Break the feature into small ordered tasks; each task: branch → edit → gates → PR → merge.
- Accept a change request at any time; replan the remaining work without losing done work.
- Report progress to a configurable URL on a timer and on key events.
- Count tokens and time for every model call and station; estimate cost.
- Run on open-weight models through OpenAI-compatible endpoints, one model per role.
- Keep v1's strengths: readable stations, event stream, dashboard, replay, gates.

**Non-goals**
- Parallel task execution (sequential keeps tokens, merges and the story simple).
- Sandboxing / Docker; cloud deployment.
- Supporting repos whose tests cannot be run locally (we report and continue with lint + review only).
- Rewriting v1's greenfield mode (it stays as-is, reachable as before).

**Anti-goals**
- A run that "finishes" with failing tests it introduced and doesn't say so.
- Silent human input, silent retries, or silent scope changes.
- Agents that edit test expectations to make a gate pass (frozen-test rule from v1 carries over).

## 3. Constraints

- Factory: Python 3.14 (existing). Aider: separate tool, Python 3.12, installed with
  `uv tool install --python 3.12 aider-chat` (verified: aider-chat 0.86.2 resolves on 3.12; only
  0.16 resolves on 3.14). The factory calls the `aider` CLI as a subprocess.
- Models: OpenAI-compatible endpoints only. Config holds, per role (`scout`, `planner`, `coder`,
  `reviewer`): base URL, model id, key env-var name. Rehearsal provider is chosen by the user
  (see §8); on Saturday the organisers' endpoint replaces it by config only.
- Git + GitHub CLI (`gh`, logged in) available. Target repo may be GitHub (PR flow) or local-only
  (local merge flow).
- Windows 11 dev machine; must also work on whatever laptop runs on Saturday (same machine).
- Free models are slower and weaker: prompts must be short and structured; outputs parsed
  defensively; every loop bounded.

## 4. Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. Extend v1 and write our own code-editing step (search/replace blocks) | Fully ours and readable; editing existing code with open models needs much tuning — biggest risk to "feature works" | Rejected as default; the editing step stays swappable |
| **B. v1-style orchestrator + Aider as the bounded coding node** | Proven editing + repo map with open models; adds one external tool whose internals are less visible | **Chosen by user** |
| C. Adopt a whole open-source factory (e.g. CodeAF) + reporting | Least to build; little control or ownership on the day | Rejected |

## 5. The design

### 5.1 Run inputs

```
python automind.py run --repo <git URL or local path> --problem <file|text|URL>
                       [--fork] [--config factory.toml] [--ui] [--auto]
```
- `--fork`: for a GitHub URL, `gh repo fork --clone` into `workspaces/<repo>`; otherwise clone.
  A local path is used in place.
- The factory never touches `main` directly: it creates an integration branch
  `automind/run-<YYYYMMDD-HHMM>` from the default branch; every task merges into it; at the end
  one PR from the integration branch to the default branch is opened (merged only if
  `merge_final = true` in config — default true for the buildathon).
- All factory artifacts live in `<repo>/.factory/` (committed on the integration branch, so the
  judges see the handoffs in git): codebase notes, spec, tasks, reviews, reports, events.

### 5.2 Stations and flow

```
 intake → SCOUT → SPEC → PLAN → [ for each task: CODE(aider) → GATES → REVIEW → MERGE ] → ACCEPT → DELIVER
                                     ↑                                                   |
                                     └──── CHANGE REQUEST: update spec, replan remaining ┘  (checked before every task)
```

1. **Scout (reads the codebase first)** — deterministic part, then one LLM call.
   - `git ls-files` tree (trimmed), languages by extension, manifests found
     (`package.json`, `pyproject.toml`, `requirements*.txt`, `pom.xml`, `build.gradle*`,
     `go.mod`, `Cargo.toml`, `*.csproj`, `Makefile`), README head, existing test files.
   - Detect commands: install, test, lint/format (e.g. npm scripts `test`/`lint`; `pytest`;
     `ruff`/`flake8`; `go test ./...`; `mvn -q test`; `cargo test`). Config can override.
   - Aider repo map (`aider --show-repo-map` with the scout model) for symbols.
   - **Baseline**: run install + tests + lint once; record pass/fail counts and the list of
     already-failing tests (so later gates only fail on *new* failures).
   - LLM summarises → `.factory/01-codebase.md`: architecture, key modules, conventions
     (naming, style, test layout), where the feature likely goes, risks.
2. **Spec** — problem statement + codebase notes → `.factory/02-spec.md`: goal, acceptance
   criteria (AC1…, each testable), assumptions, out of scope. `BLOCKER:` rule from v1.
3. **Plan** — spec + codebase notes → `.factory/tasks.json` (+ rendered `tasks.md`): ordered
   small tasks, each `{id, title, goal, files_to_edit, files_to_read, acs, test_expectation,
   status}`. Max ~8 tasks; each small enough for one Aider session.
4. **Per task** (sequential):
   - **Branch** `automind/task-<NN>-<slug>` from the integration branch.
   - **Code**: Aider with `--message` built from the task (goal, ACs, conventions, "add or update
     tests for this task"), `--file` for files_to_edit, `--read` for files_to_read +
     `.factory/01-codebase.md`, the coder model, `--no-auto-commits`, `--yes-always`, no
     interactive prompts, a timeout. Aider's token/cost line is parsed and recorded.
   - **Gates (deterministic, before any AI review)**: lint/format command; test command;
     compare with baseline (no new failures; at least one test added or changed for code
     tasks unless the task is marked `no_test`); diff not empty; no edits to protected files
     (CI config, lockfiles unless the task names them, `.factory/` except by the factory).
     Fail → feed the gate output back to Aider (fix mode, existing tests frozen as in v1),
     max 3 attempts; then mark task `failed`, restore branch, continue with the next task
     (dependent tasks are skipped and reported).
   - **Review**: reviewer model (ideally a different model family) reads task, ACs,
     conventions and the diff → `APPROVE` / `CHANGES_REQUESTED` (v1 verdict parsing).
     One rework round via Aider, then gates again.
   - **Merge**: commit (conventional message `feat(task-NN): …`, trailer naming the factory),
     push branch, open PR to the integration branch with the task summary + gate results +
     review as body, merge (`gh pr merge --merge`). Local-only repo → `git merge --no-ff`.
5. **Change request (any time)** — sources: dashboard form, a file dropped into
   `.factory/inbox/`, CLI `automind.py change-request <text>`, or a polled URL if the
   organisers provide one. Checked before each task and at the end of each gate loop.
   Change station: CR + current spec + task list → updated `02-spec.md` (CR recorded in
   `.factory/changes/CR-<n>.md`) and a revised `tasks.json` (done tasks kept; pending tasks
   kept, edited, cancelled or added; may add a follow-up task to modify done work).
6. **Accept** — full test + lint run; reviewer checks every AC against the whole diff vs the
   default branch; failing ACs become up to 2 follow-up tasks (one extra loop), then stop.
7. **Deliver** — `.factory/REPORT.md` (what was built, ACs status, tasks, CRs, human inputs,
   tokens, time, commits, test results), final PR integration → default branch, final report
   post with `status: done`.

### 5.3 Observability

- **Events**: v1 event stream extended with `task_started/finished`, `gate_result`,
  `pr_opened/merged`, `change_request_received/applied`, `human_input`, `llm_usage`
  `{role, model, prompt_tokens, completion_tokens, seconds}`, `report_sent`.
- **Metrics** (derived from events, single source of truth): stage, tasks done/total, current
  task, commits, PRs merged, tests passed/failed (latest), tokens in/out per role, est. cost
  (per-model price table in config, 0 for free), elapsed time, human inputs, CRs.
- **Reporter**: every `report_interval_s` (default 180) and on key events, POST JSON to
  `report_url` with the metrics. Payload shape lives in one function (`report_payload()`) so it
  can be adapted to the protocol revealed on Saturday; optional auth header from config.
  Failures are retried later, never crash the run; every attempt is logged.
- **Dashboard**: v1 dashboard extended: stage row (Scout, Spec, Plan, Tasks, Accept, Deliver),
  task board (pending / running / done / failed / cancelled), metrics bar (tokens, time,
  commits, tests), CR form + CR banner, human-input box. Replay keeps working.
- **Mock central server** for rehearsal: `tools/mock_report_server.py` receives and shows reports.

### 5.4 Human input

Default fully autonomous. Only the spec `BLOCKER:` path asks a person (dashboard or terminal).
Every answer is a `human_input` event, included in every subsequent report, and listed in
REPORT.md. With `--auto`, blockers are resolved by assumption, as in v1.

### 5.5 Configuration (`factory.toml`, keys in `.env`)

```toml
[models.scout]    base_url = "..." ; model = "..." ; key_env = "OPENWEIGHT_API_KEY"
[models.planner]  ...
[models.coder]    ...
[models.reviewer] ...
[commands]        # optional overrides of detected commands
install = ""  ; test = ""  ; lint = ""
[report]          url = "" ; interval_s = 180 ; team = "AutoMind" ; auth_header = ""
[git]             merge_final = true ; use_github_prs = true
[limits]          max_tasks = 8 ; task_attempts = 3 ; review_reworks = 1 ; deadline_minutes = 150
[timeouts]        install_s = 600 ; test_s = 300 ; lint_s = 120 ; aider_s = 600
```

### 5.6 Rehearsal kit

- A practice target repo (small, real, with tests; one JS and one Python) + a problem statement
  + a mid-run change request, scripted in `rehearsal/`.
- `tools/mock_report_server.py` + a rehearsal checklist (`REHEARSAL.md`) timing a full run.
- Recorded rehearsal run for replay.

### 5.7 Provider failover

The user's rule (2026-12-11): a provider running out of tokens or quota must not stop a hands-off run.
Failover lives in the usage proxy, so every client (role asks and any coding engine) benefits.

- Config: named `[providers.<name>]` blocks (same fields as a model role); a role says `provider = "<name>"`
  and `fallbacks = [...]` (inline roles still work). `Settings.chain(role)` = primary + fallbacks;
  `Settings.role(role)` stays the primary.
- One pure function `classify(status, headers, body) -> ok | retry | switch | fail`:
  switch = 402; a 429 with hard words (per day / per-day / perday / credits / insufficient); a 429 with soft signals
  ("quota", Gemini RESOURCE_EXHAUSTED + QuotaFailure) unless its reset is known and <= 30 s (per-minute limits retry);
  any other 429 whose reset is > 300 s. Retry = other 429, 408, 500, 502, 503, 504 (and connection errors);
  fail = other 4xx, passed through. OpenRouter's 200-with-`error` is classified by its `code`. The reset is read
  from retry-after, else Gemini's retryDelay, else the x-ratelimit-reset* matching the limit named in the body
  (else the soonest) - never the max of unrelated limits (Groq always sends a minutes-long reset-requests).
- Retry-class: at most 2 proxy-side retries (2 s, 5 s; a retry-after <= 30 s is honoured) within a 45 s budget per
  provider and request; the budget counts the upstream calls' own time as well as the waits. A timeout switches at
  once (it already used the provider's whole `timeout_s`). 401/403 on a fallback and a fallback without its key
  disable it for the run.
- Streaming (SSE) replies are passed through as they are: an error inside a stream is not classified.
- On switch: the provider is out of rotation until its reset (at least 60 s; 10 min for daily/credit limits), else
  for the run; an OpenRouter 402 "can only afford" (too many max_tokens for the balance) and a provider that kept
  failing are out for 10 min. `decision` + `provider_switched{role, from, to, reason}` events (provider error text
  with URLs redacted); the same request is replayed on the next provider. All exhausted: the last answer is passed
  through (normal rate-limit handling) plus `decision "all providers exhausted (<role>)"`. A recovered primary is
  used again (switch event "available again").
- The proxy strips inline reasoning (`<think>`, `<thought>`, ...) from 200 non-streaming completion replies, so a
  backup with a different tag than the primary is clean for every client, Aider included; replies without tags
  are passed byte for byte, and token usage is recorded on the original reply.
- The upstream call uses the active provider's `timeout_s`; clients wait for the whole chain.
- `llm_usage` names its `provider`; cost uses that provider's prices (a role's own price overrides win for its
  primary). A role with its own `[models.<role>]` table must list its own `fallbacks` (it does not inherit default's). Metrics/report: `providers`,
  `provider_switches`; REPORT.md lists the switches. A chain of one behaves exactly as before (no proxy retries).

### 5.8 Multiple coding engines

Skipped by user: Aider only. (`CodeEngine` stays a small interface, so another engine could be added later.)

## 6. Decided by the user
- Approach B (our orchestrator + Aider as coding node).
- Prior work allowed; build and rehearse before Saturday.
- Git workflow: branch per task → PR → review → fix → merge, also inside the factory.
- Minimal human intervention; every input reported.

## 7. Calls made by Claude (open to correction)
- Sequential tasks, not parallel.
- Factory artifacts committed under `<repo>/.factory/` on an integration branch.
- One PR per task into the integration branch, one final PR to the default branch.
- Deterministic gates run before the AI reviewer; baseline-aware test comparison.
- Failed task → skip and continue (with dependents skipped), not abort the run.
- New entry point `automind.py`; v1 `factory.py` stays for greenfield mode.
- Reporter payload isolated in one function for Saturday's protocol.
- **Code engine interface**: `CodeEngine.edit(task_ctx) -> EditResult(changed_files, log,
  ok)`; Aider is the default implementation, so the editing step stays swappable. Aider gets
  the coder model as `--model openai/<model>` and endpoint/key through the subprocess env
  (`OPENAI_API_BASE`, `OPENAI_API_KEY`; never on the command line); `edit_format` is a per-role
  config key (default `diff`, fallback `whole` for models that struggle with diffs); `--no-stream`.
- **Exact token accounting via a local usage proxy**: every model call (ours and Aider's) goes
  through `usage_proxy.py`, a small stdlib HTTP server on localhost that forwards to the real
  OpenAI-compatible endpoint and records `usage` from each response as an `llm_usage` event
  (role identified by a per-role proxy path, e.g. `/coder/v1`). One place counts everything;
  no parsing of Aider's console output.
- **No runnable tests**: if the baseline can't run tests, the "test added" rule is dropped,
  gates are lint + review, and REPORT.md / reports state `tests: unavailable`. A red baseline is
  fine: gates compare against the recorded baseline failures.
- **Change-request timing**: a running task finishes its bounded gate/review loop; the CR is
  applied before the next task starts. No mid-task abort, so no rollback logic.
- **Fork and delivery**: "default branch" = the fork's default branch. Task PRs and the final
  PR are opened and merged on the fork; if merging is blocked (branch protection), the PR is
  left open and reported.
- **v1/v2 contract**: v2 reuses and extends shared modules (`events`, `llm`, `files`,
  dashboard server pieces); v2 stations are new modules under `v2/`. All v1 tests stay green.
- **Time limits**: per-command timeouts (install 600 s, tests 300 s, lint 120 s, Aider 600 s)
  and a total run deadline (`deadline_minutes`, default 150). After the deadline the factory
  stops starting tasks, runs Accept on what is merged, and delivers a partial result, reported
  as `status: partial`.

## 8. Left to the builder / open
- Exact Aider flags (verify against the installed 0.86.x `--help`).
- Rehearsal model provider and model ids (user to provide a free open-weight endpoint key).
- Prompt wording per station.
- Practice repos for rehearsal.
