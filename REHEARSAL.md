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
| T+2 to 5 | watch Spec, Plan | `.factory/02-spec.md`, 3-5 tasks on the board |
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
- Stuck more than 10 min on one task: the Aider timeout (600 s) will end it; the task fails and the run continues.

Where things end up (all inside the target repo, `workspaces/practice-py/`):
- `.factory/REPORT.md`: final report. `.factory/01-codebase.md`, `02-spec.md`, `tasks.md`/`tasks.json`,
  `reviews/`, `changes/CR-<n>.md`, `acceptance.md`: the handoffs.
- `.factory/events.jsonl` and `.factory/runs/<id>/`: the event stream; `.factory/reports.jsonl`: every report sent.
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
timeout_s = 900
```

Gemini models themselves are NOT allowed on Saturday; only open-weight ones. Gemma 4 is slow (about 30-100 s per
reply) and emits inline `<thought>` text, which the factory strips from every role reply; `timeout_s` raises the request timeout
(also passed to Aider as `--timeout`). For Aider the factory writes `.factory/aider/model-settings.yml` (`reasoning_tag`) and passes `--model-settings-file`,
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

### Rehearsal results (fill in)

| Date | Model | Wall time | Tokens in/out | Tasks done/failed | CR applied? | Reports sent | Notes |
|---|---|---|---|---|---|---|---|
|  |  |  |  |  |  |  |  |

Real model run: not yet done because no key was configured when this kit was written. Do Section C once with the
real key before Saturday and note the timings here.

## D. Saturday checklist

Morning (once the protocol and endpoints are shared):
1. In `factory.toml`: the organisers' endpoint(s) and model ids under `[models.*]` (use the exact base URL the organisers give; OpenAI-compatible endpoints differ, e.g. Google's is `/v1beta/openai/`),
   and the key in `.env`.
2. Reporting protocol: edit `report_payload(m)` in `v2/reporter.py` (it receives the metrics dict and returns the
   request body; currently it sends the metrics as they are). Set `[report] url`, `team`, and `auth_header` as
   `"Header-Name: value"` if auth is needed. Test with the mock server first (change the mock only if you must).
3. If you obtained the Sunset UI docs: fill the TODOs in `standards/sunset-ui.md` and set its `required_text`.
4. Run the smoke test (B), then a quick `--repo workspaces/practice-js` run against the mock server.

2-3 pm, when the repo is revealed:
1. `python automind.py run --repo <github-url> --fork --problem <file|text|url> --ui`
   (or `git clone <url> workspaces/<name>` and pass `--repo workspaces/<name>`; a clean working tree (ignoring `.factory/`) on a non-`automind/` branch is required).
2. Walk away. When the change request arrives, post it once:
   `python automind.py change-request --repo workspaces/<name> "<text>"` (or the dashboard form, or drop a file into
   `<repo>/.factory/inbox/`).
3. **Never edit the repo by hand during the run**: every human input has to be reported. Only answer a BLOCKER
   question if one appears (it is reported automatically).

Recovery:
- Crash or Ctrl+C: a `CRASHED` report is sent and REPORT.md written. Re-running the same command is safe: it starts
  a new `automind/run-*` branch from the default branch (earlier run branches are left untouched).
- Refusal "uncommitted changes": run `git stash -u` (or commit) in the repo, then rerun.
- Refusal "on the factory branch automind/...": `git checkout main` (the default branch), then rerun.
- Reports not arriving: see `.factory/reports.jsonl` and the Decisions feed (failures are logged, never fatal).
- Show what happened afterwards: `python automind.py replay <repo> --ui`.
- Deadline (150 min) reached: the factory stops starting tasks, accepts what is merged and reports `partial`.

## E. What judges see

| Criterion | Where it is visible |
|---|---|
| The feature works | Dashboard banner status and Accept stage (`.factory/acceptance.md`); merged task PRs; the repo's own tests in REPORT.md |
| Code standards | Lint and standards gates in each task's Decisions; reviews in `.factory/reviews/`; applicable standards in REPORT.md |
| Autonomy | Human inputs box (empty) and REPORT.md "human inputs"; no gates waiting for a person |
| Clear handoffs | `.factory/01-codebase.md`, `02-spec.md`, `tasks.json`/`tasks.md`, `reviews/`, `changes/`, committed in git |
| Tests its own work | Baseline counts at Scout, per-task test gate, final run in REPORT.md; "no new failures" rule |
| Reads the codebase first | Scout is the first stage; `01-codebase.md` and `codebase.json` |
| Tokens and time | Metrics bar (tokens per role, cost, elapsed), REPORT.md totals, `llm_usage` events |
| Observability and gates | Stage row, task board, event stream, `reports.jsonl`, replay; gates run before the AI review |
| Change request | Change requests panel, `changes/CR-<n>.md`, updated spec and task board |
