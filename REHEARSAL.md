# Rehearsal and Saturday guide

Run everything from the factory folder. Never open, print or commit `.env`.

## A. One-time setup (15 min)

```
pip install -r requirements.txt                     # factory deps, Python 3.14
uv tool install --python 3.12 aider-chat            # the coding node (needs Python 3.12)
aider --version                                     # must print a version
copy factory.example.toml factory.toml              # PowerShell/cmd; Git Bash: cp
```

Put the key in `.env` (next to `automind.py`, git-ignored), one line:

```
OPENWEIGHT_API_KEY=your-key-here
```

Edit `factory.toml`: set `[models.default]` `base_url` and `model` (all four roles use it unless you add
`[models.scout|planner|coder|reviewer]` tables; keep `key_env = "OPENWEIGHT_API_KEY"`). The providers in the file
(Groq, OpenRouter, Ollama) are examples only; use the endpoint and model id you were actually given.
Open-weight models only. Check `git --version` and `gh auth status` work.

Build the practice repos (deletes and recreates them):

```
python rehearsal/make_practice_repo.py
```

## B. Smoke test (2 min, no key, no network)

```
python automind.py run --fake --ui
```

Pass: the browser opens the dashboard, stages light up Scout to Deliver, tasks T01 and T02 end Done (a change
request is injected by the script), the pill shows DONE and **Open REPORT.md** works. The page stays up after the run; press Ctrl+C in the terminal to end.

## C. Full rehearsal (about 40 min)

Terminal 1, the stand-in for the organisers' server:

```
python tools/mock_report_server.py
```

Open http://127.0.0.1:9900 (latest report per team, refreshes every 5 s). In `factory.toml` set
`[report] url = "http://127.0.0.1:9900/report"` (leave `auth_header` blank; no `[commands]` overrides needed).

Terminal 2, the run (use `practice-js` and the `-js` files for the Node repo, which also exercises the Potato standard):

```
python automind.py run --repo workspaces/practice-py --problem rehearsal/problem-py.md --ui
```

Dashboard: http://127.0.0.1:8765 (opens by itself; `--no-browser` stops that, `--port N` changes it).

Timeline:

| When | Do | Expect |
|---|---|---|
| T+0 | start the mock server, then the run | Scout reads the repo, baseline tests pass (6 py / 4 js) |
| T+2 to 5 | watch Spec, Plan | `factory-logs/02-spec.md`, 3-5 tasks on the board |
| about half the tasks done | send the change request (below) | CR banner; applied before the next task |
| until done | watch tasks, PR links, reports | each task: branch, gates, review, merge |
| end | open REPORT.md from the banner | status DONE or PARTIAL, ACs listed |

Terminal 3, the change request (bash; use the `-js` file for practice-js):

```
python automind.py change-request --repo workspaces/practice-py "$(cat rehearsal/change-request-py.md)"
```

PowerShell:

```
python automind.py change-request --repo workspaces/practice-py (Get-Content rehearsal/change-request-py.md -Raw)
```

If the text contains double quotes, PowerShell mangles them: use the dashboard form instead.

The dashboard form also works. Say "CR received" out loud in the demo: it must show in **Change requests**.

What to watch:
- Stage row and task board move; the metrics bar counts tokens, commits and tests.
- **Decisions** feed: gate failures, retries, review verdicts. Human inputs box should stay empty.
- Mock server page: a new report every `interval_s` (180 s) and on key events.
- A stuck model request: the usage proxy ends it after the provider's effective timeout (adaptive, see the Gemma
  section) and fails over; Aider waits for the whole failover chain (`--timeout` = the proxy's client timeout), and one
  Aider run is capped at `max(aider_s, that timeout + 120 s)`. If that cap is hit the attempt fails and the task
  carries on with its next attempt (or fails, and the run continues).
- Known harmless warning in Aider logs: `Summarization failed ... cannot schedule new futures after shutdown`
  (Aider's background chat summary racing its own exit at the end of a `--message-file` run). Ignore it.

Where things end up (all inside the target repo, `workspaces/practice-py/`):
- `factory-logs/REPORT.md`: final report. `factory-logs/01-codebase.md`, `02-spec.md`, `tasks.md`/`tasks.json`,
  `reviews/`, `changes/CR-<n>.md`, `acceptance.md`: the handoffs.
- `factory-logs/events.jsonl` (live, untracked) and `factory-logs/runs/<id>/events.jsonl` (committed copy): the event stream;
  `factory-logs/reports.jsonl` (live, untracked) and `factory-logs/runs/<id>/reports.jsonl` (committed copy): every report sent.
- Branch `automind/run-<date>` with one merged PR per task plus a final PR (local-only repos: `git log --graph`).
- `mock_reports.jsonl` (factory folder): what the mock server received.

Replay a finished run (no models):

```
python automind.py replay workspaces/practice-py --ui
```

Record: start/finish times, tokens in/out per role (metrics bar), tasks done/failed, number of reports. Reset with
`python rehearsal/make_practice_repo.py`.

Optional: rehearse the real GitHub PR path (needs `gh auth status` OK). Without this, the push / PR / merge path is
only exercised on Saturday; the local-only runs above merge with `git merge --no-ff`.

```
cd workspaces/practice-py
gh repo create practice-py-rehearsal --private --source . --push
cd ../..
python automind.py run --repo workspaces/practice-py --problem rehearsal/problem-py.md --ui
```

(JS: the same with `practice-js` / `practice-js-rehearsal`.) The run then opens and merges real PRs on that repo.
Afterwards delete it: `gh repo delete <owner>/practice-py-rehearsal --yes`.

### Rehearsal with Gemma 4 (free, open-weight) via your Gemini key

Put the key in `.env` as `Gemini_API_Key=...` and use this in `factory.toml`:

```
[models.default]
base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
model = "gemma-4-31b-it"
key_env = "Gemini_API_Key"
edit_format = "whole"
reasoning_tag = "thought"
timeout_s = 200     # max observed answer 151 s × 1.3; a hung request then costs 200 s, not 900 s
cooldown_s = 300    # after persistent 5xx/timeouts, try this provider again after 5 min (503 bursts lasted ~3 min)
```

Gemini models themselves are NOT allowed on Saturday; only open-weight ones. Gemma 4 is slow and emits inline
`<thought>` text, which the factory strips from every role reply. Measured in the 2026-12-11 rehearsal: successful
calls p50 49 s, p90 87 s, p95 93 s, max 151 s; hung requests never answered (they ran the full 900 s); 503 bursts
lasted about 3 min; the primary came back after the (then fixed) 10-min cooldown.

Timeouts are adaptive per role and provider (only for roles with backup providers; a single-provider role always
uses `timeout_s`): the proxy remembers the last 30 successful latencies and, once it has 8, uses
`clamp(max(2 × p95, 1.5 × slowest), 60 s, timeout_s)` as the upstream timeout (with the rehearsal's Gemma numbers, 1.5 × 151 s hits the 200 s ceiling).
A request cut by that learned limit is retried once with the full `timeout_s` (decision `adaptive timeout too tight
(coder/gemma) → retrying with 200 s`) before it counts as a failure, so a learned limit never takes a healthy provider
down. A change of more than 20 % shows as a decision, e.g. `timeout (coder/gemma) now 186 s (p95 93 s, slowest 93 s)`.
`timeout_s` is the ceiling. Aider's `--timeout` is the proxy's client timeout: the worst case of the whole failover
chain (per provider the learned limit plus the full-timeout retry, plus the 45 s retry budget), so Aider never gives up
before the proxy. `cooldown_s` (default 300 s) is per provider and applies to 5xx/timeouts only; quota and credit
exhaustion keep their own rules (the reset time, at least 10 min for daily limits). For Aider the factory writes `factory-logs/aider/model-settings.yml` (`reasoning_tag`) and passes `--model-settings-file`,
so Aider strips the tag itself. Upstream 5xx/timeout errors are retried like rate limits.

### Backup providers (failover)

A free tier can run out mid-run. Add `[providers.*]` blocks and `fallbacks = [...]` to a role (see the commented
examples in `factory.example.toml`; keys go in `.env`, e.g. `GROQ_API_KEY=...`). The usage proxy then switches on its
own: 402, a 429 that mentions a daily limit/quota/credits, or 5xx/timeouts that persist after two retries move the role to
the next provider and replay the same request; Aider and the role prompts just see a slower answer. A fallback with no
key set, or one that answers 401/403, is skipped for the rest of the run.
A role with its own `[models.<role>]` table must list its own `fallbacks` (only roles without a table use
default's). The proxy also strips inline reasoning tags from replies, so a backup that writes `<think>` while the
primary writes `<thought>` does not confuse Aider.

How a switch shows up:
- Terminal and dashboard decision feed: `provider switch (coder): gemma → groq — HTTP 402: ...` (and
  `all providers exhausted (coder)` if every backup is gone; then the usual rate-limit handling applies).
- Event log: a `provider_switched` event; every `llm_usage` event names its `provider`.
- Central report: `providers` (the active provider per role) and `provider_switches`.
- `REPORT.md`: a "Model providers" section listing every switch with its reason.

To check the switching without spending quota, run `python -m pytest -q tests/v2/test_failover.py`: it simulates
Groq, OpenRouter, Gemini and Ollama quota answers on local fake servers. (A wrong model name is a 400 and is passed
through on purpose, so it does not trigger a switch.)

### Rehearsal results

| Date | Model | Wall time | Tokens in/out | Tasks done/failed | CR applied? | Reports sent | Notes |
|---|---|---|---|---|---|---|---|
| 2026-12-11 | gemma-4-31b-it (+ gemma-4-26b-a4b-it backup), Gemini API free tier | 48.3 min | ≈ 32.6k / ≈ 6.7k (estimated where Gemma under-reports) | 2 / 0 (T02 needed 2 attempts after a failing test) | yes, CR-1 mid-run as T02 | ~45 to the mock server, all OK | 17 model calls (coder 10, planner 3, reviewer 3, scout 1); 3 provider switches (timeouts → backup → back); status DONE was FALSE, see below |
| 2026-12-11 (run 2, after fixes) | gemma-4-31b-it (+ gemma-4-26b-a4b-it backup), timeout_s 200, cooldown_s 300 | 20.1 min | ≈ 32.2k / ≈ 7.7k | 3 / 0 (all first attempt) | yes, CR-1 mid-run as T03 | every minute to the mock server, all OK | 17 model calls (coder 9, reviewer 4, planner 3, scout 1); no provider switches; AC1–AC8 all verified met (honest DONE); repo left clean on main; generated functions checked by hand |

What the rehearsal found, and what was fixed afterwards:
- False DONE: Gemma wrote the acceptance criteria as a plain numbered list without `AC1` labels, so no criteria were
  checked and an empty table counted as "all met", although the acceptance reviewer had flagged AC1, AC7 and AC8 as
  unmet. Now the spec station labels such lists `AC1:`, `AC2:`..., Accept falls back to the ids in the reviewer's
  reply, and a run with zero checked criteria is PARTIAL ("acceptance criteria could not be verified").
- `factory-logs/reports.jsonl` was tracked and left modified on main: it is now a live log like `events.jsonl` (never
  tracked; Deliver commits a copy to `factory-logs/runs/<id>/reports.jsonl`).
- A hung free-tier request blocked about 14 min (`timeout_s = 900`): now `timeout_s = 200` plus the adaptive timeout.
- "all providers exhausted (reviewer)" occurred once (the retry loop recovered): a task review outage now merges
  with the decision "review unavailable → merging (gates passed)"; an Accept outage gives PARTIAL, Deliver still runs.

## D. Saturday checklist

**The Setup & Start page (no hand-editing of `factory.toml`):**
1. `python automind.py ui` (options: `--config factory.toml`, `--port 8765`, `--no-browser`). The browser opens the
   Setup & Start page.
2. Model: base URL (the exact one the organisers give; e.g. Google's is `/v1beta/openai/`), model name, key variable
   name; optionally a backup provider. Paste the key and press **Save key** (it goes to `.env`; the page only ever
   shows "key set ✓"). Reporting: URL and team. Timeout, reasoning tag, edit format and an auth header are not on the
   page: they keep their values in `factory.toml` (edit it by hand only if the organisers require an auth header).
   Press **Save settings** (the previous file is kept as
   `factory.toml.bak`; limits, timeouts, git, standards, commands and role overrides are left as they are).
3. **Test connection**: one tiny request through the usage proxy for the coder role; it shows the answer and seconds,
   or a readable error.
4. Repo (a GitHub URL you can push to, or a local path; the page clones it — no fork), the problem statement (paste it or "Load from file"; it is kept
   in `runs-input/`), "Hands-off" (on: the factory assumes instead of asking).
5. **Start**: the repo is prepared (the same refusals as the CLI: dirty working tree, an `automind/` branch, shown on
   the page), then the page switches to the live dashboard (change-request box etc.). Ctrl+C in the terminal stops
   the run exactly like `run --ui`. After the run, the "Setup & Start" link (or `/setup`) starts another one.

Fallback, the CLI (unchanged): edit `factory.toml` / `.env` by hand and use `python automind.py run ... --ui --auto`
(step 2 below).

Morning (once the protocol and endpoints are shared):
1. Endpoint(s), model ids and key: on the Setup & Start page (above), or by hand in `factory.toml` (`[models.*]`)
   and `.env`.
2. Reporting protocol: edit `report_payload(m)` in `v2/reporter.py` (it receives the metrics dict and returns the
   request body; currently it sends the metrics as they are). Set the report URL, team and auth header
   (`"Header-Name: value"`) on the page or in `[report]`. Test with the mock server first (change the mock only if
   you must).
3. If you obtained the Sunset UI docs: fill the TODOs in `standards/sunset-ui.md` and set its `required_text`.
4. Run the smoke test (B), then a quick `--repo workspaces/practice-js` run against the mock server.

2-3 pm, when the repo is revealed:
1. Look at the repo for two minutes before starting:
   - Standards: decide `[standards] enabled` in `factory.toml` (keep it `true` for Coditas apps; set `false` if the
     repo has nothing to do with Coditas login/UI). A term the problem statement itself asks for (e.g. a named login
     library) is automatically advisory for that run (decision: `standard <id>: '<term>' requested by the problem → advisory`).
   - Commands: Scout detects install/test/lint. For Python with `uv` on PATH it builds the repo's own `.venv`
     (Python 3.12). If detection is wrong (or the repo needs something special), override in `factory.toml`:

     ```
     [commands]
     install = "uv venv .venv --python 3.12 --allow-existing && uv pip install -p .venv -r requirements.txt pytest"
     test = ".venv\\Scripts\\python.exe -m pytest -q"     # Linux/macOS: .venv/bin/python -m pytest -q
     lint = ""
     ```
2. On the Setup & Start page: repo URL (yours, with push access), problem statement, Hands-off on, **Start**. CLI fallback:
   `python automind.py run --repo <github-url> --problem <file|text|url> --ui --auto`
   (or `git clone <url> workspaces/<name>` and pass `--repo workspaces/<name>`; a clean working tree (ignoring
   `factory-logs/`) on a non-`automind/` branch is required). Drop `--auto` only if someone will watch the page: a BLOCKER
   question then waits up to 10 min for an answer on the page before the factory assumes and goes on. Without `--ui`,
   the terminal asks only when it is interactive (a TTY); otherwise the factory assumes.
3. Walk away. When the change request arrives, post it once:
   `python automind.py change-request --repo workspaces/<name> "<text>"` (or the dashboard form, or drop a file into
   `<repo>/factory-logs/inbox/`). A request that arrives after the last task (even during Accept) still gets one more
   round: it is applied, its tasks run, and Accept runs once more (if the deadline allows).
4. **Never edit the repo by hand during the run**: every human input has to be reported. Only answer a BLOCKER
   question if one appears (it is reported automatically).

Recovery:
- Crash or Ctrl+C: a `CRASHED` report is sent, REPORT.md written and the run's `factory-logs/` record committed on its
  branch (`chore(factory): crashed run record`), then the factory checks out the default branch. If checkout
  refuses (the Decisions feed then shows the command): `git stash -u` then `git checkout main`. Re-running the same
  command is safe: it starts a new `automind/run-*` branch from the default branch (earlier run branches are left
  untouched). **Re-submit any change request already received** (the new run starts from the problem statement).
- Refusal "uncommitted changes": run `git stash -u` (or commit) in the repo, then rerun.
- Refusal "on the factory branch automind/...": `git checkout main` (the default branch), then rerun.
- Reports not arriving: see `factory-logs/reports.jsonl` and the Decisions feed (failures are logged, never fatal).
- Show what happened afterwards: `python automind.py replay <repo> --ui`.
- Deadline (150 min) reached: the factory stops starting tasks, accepts what is merged and reports the result:
  DONE if every acceptance criterion is met by then, otherwise PARTIAL.
- A change request that came too late for the run (after Deliver): run it as its own problem on the default branch,
  `python automind.py run --repo workspaces/<name> --problem "<CR text>" --ui --auto`.

## E. What judges see

| Criterion | Where it is visible |
|---|---|
| The feature works | Dashboard banner status and Accept stage (`factory-logs/acceptance.md`); merged task PRs; the repo's own tests in REPORT.md |
| Code standards | Lint and standards gates in each task's Decisions; reviews in `factory-logs/reviews/`; applicable standards in REPORT.md |
| Autonomy | Human inputs box (empty) and REPORT.md "human inputs"; no gates waiting for a person |
| Clear handoffs | `factory-logs/01-codebase.md`, `02-spec.md`, `tasks.json`/`tasks.md`, `reviews/`, `changes/`, committed in git |
| Tests its own work | Baseline counts at Scout, per-task test gate, final run in REPORT.md; "no new failures" rule |
| Reads the codebase first | Scout is the first stage; `01-codebase.md` and `codebase.json` |
| Tokens and time | Metrics bar (tokens per role, cost, elapsed), REPORT.md totals, `llm_usage` events |
| Observability and gates | Stage row, task board, event stream, `reports.jsonl`, replay; gates run before the AI review |
| Change request | Change requests panel, `changes/CR-<n>.md`, updated spec and task board |

## Buildathon day rules (built in)

- The factory works on `main`: each task is merged and pushed as it finishes, under the git name "AutoMind Factory".
- Logs and prompts go to `factory-logs/`; Deliver writes `FACTORY.md` at the repo root.
- New GitHub issues opened after the start are picked up as change requests.
- Reporting: Setup page → Report URL `http://SERVER:8787/v1/events` plus the Team token (saved as `FACTORY_TOKEN` in `.env`).
- Before starting: `~/.npmrc` with the npm.therixai.com token, `npx playwright install chromium`, Docker running.
