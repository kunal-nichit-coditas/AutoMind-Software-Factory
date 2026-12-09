# Mini Software Factory — Design

Date: 2026-12-09
Status: draft, awaiting approval

## 1. Intent (the why)

The user wants to **understand the whole working cycle of an AI software factory** by building a
small, simple one and watching it run, and to **demo it to their internal team** so the team
understands how a software factory works. This is a learning and demo tool, not a product. Every
design choice favours *readability and visibility* over power, speed, or robustness.

Demo success: someone on the team, after watching, can say what each station does, what it hands
to the next, and where the quality gates and loops are — and can open a station to see exactly what
was sent to the AI and what came back.

A "software factory" here means: a plain-language request goes in, a chain of stations (each an
LLM call with one job) turns it into a spec, a plan, code, tests, a review, and a packaged,
runnable result, with feedback loops when something fails.

## 2. Goals, non-goals, anti-goals

**Goals**
- Show the full cycle end to end: request → spec → plan → code → test → review → package.
- Every station leaves a readable file behind, so the user can open a run folder and follow it.
- Show the two key factory ideas: **quality gates with feedback loops** (failed tests go back to
  the coder; review can send work back once) and **autonomy with a human escape hatch** (the
  factory decides and records assumptions; it asks a person only when genuinely blocked).
- Small enough to read in one sitting: one file per station, total a few hundred lines.
- Switchable LLM provider through one config block (Gemini by default).
- **Demo-ready:** a live browser dashboard of the pipeline, and a replay mode that plays a saved
  run without calling the LLM (safety net for rate limits, slow responses, no network).

**Non-goals**
- Generating web apps, databases, front-ends, or anything outside plain Python.
- Parallel stations, multiple agents talking to each other, queues.
- A UI framework, build step, or JavaScript package manager for the dashboard.
- Real deployment to a server or cloud.
- Production hardening (retries beyond the basics, sandboxing, auth).

**Anti-goals (would be a failure even if it works)**
- Clever abstractions (frameworks, plugin systems, base classes) that hide what happens.
- Stations whose behaviour can't be understood by reading that one file.
- Silent magic: if the factory makes a decision (retry, give up, loop back), it prints it.

## 3. Constraints

- Machine: Windows 11, Python 3.14 available.
- LLM: Google Gemini free tier, key in env var `GEMINI_API_KEY` (user has created a key).
  Free tier has rate limits and Google may use prompts for training → **do not run client or
  company code through it**; README must say so.
- One third-party dependency for the factory itself: the `openai` Python package, used only as a
  client for Gemini's OpenAI-compatible endpoint
  (`https://generativelanguage.googleapis.com/v1beta/openai/`). This keeps provider switching to
  a config change (Groq, OpenRouter, Ollama expose the same interface).
- `pytest` is needed to run the generated tests.

## 4. Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. AI-agent factory (request → spec → plan → code → test → review → package) | Shows the modern meaning and the whole cycle; needs an LLM; output varies run to run | **Chosen** |
| B. Classic CI/CD pipeline factory (templates → lint → test → build → deploy), no AI | Deterministic, no key; only teaches the delivery half | Rejected for now; can be bolted on later as extra stations |
| C. A + B combined | Most complete; twice the size, harder to follow first time | Rejected for v1 |

How stations call the LLM:

| Option | Trade-off | Decision |
|---|---|---|
| Claude Code headless (`claude -p`) with `CLAUDE_CODE_OAUTH_TOKEN` | Agents edit files and run tests themselves; less visible, tied to Claude Code | Rejected — user prefers a free API key |
| **Single LLM calls via a free API (Gemini), Python orchestrator does file writing and test running** | Clear split: "LLM thinks, our code acts"; very transparent | **Chosen** |
| Gemini native SDK (`google-genai`) | Gemini-specific; switching provider means code changes | Rejected in favour of the OpenAI-compatible endpoint |

## 5. The design

### 5.1 Folder layout

```
Software-Factory/
  README.md            how to install, set key, run; data-privacy warning
  LEARN.md             walkthrough of the cycle, mapped to real-world factories
  requirements.txt     openai, pytest
  config.py            provider settings: base_url, model, api_key env var name, limits
  factory.py           the orchestrator: runs stations in order, owns the loops
  llm.py               ask_llm(system, prompt) -> str   (the only place that talks to the LLM)
  files.py             parse "=== FILE: path ===" blocks, write them safely, read a folder back
  events.py            emit(event) -> appends to <run>/events.jsonl and prints to the terminal
  dashboard.py         tiny local web server (stdlib http.server) for --ui
  replay.py            re-plays a saved run's events.jsonl for --replay
  ui/index.html        the dashboard page: plain HTML + CSS + vanilla JS, no build step
  stations/
    s1_spec.py         request -> spec.md
    s2_plan.py         spec -> plan.md
    s3_code.py         spec + plan (+ feedback) -> source + test files
    s4_test.py         runs pytest, no LLM
    s5_review.py       spec + code + test results -> review.md with verdict
    s6_package.py      README for the generated app + zip
  runs/                one folder per factory run (git-ignored)
```

Each station file holds its own prompt text inline, near the top, so reading one file shows
exactly what that station asks the LLM.

### 5.2 How a run works

```
python factory.py "a command-line to-do list that saves to a JSON file"
```

1. **Intake.** Create `runs/<YYYYMMDD-HHMMSS>-<short-slug>/`, save `01-request.md`.
2. **Spec station.** LLM turns the request into `02-spec.md`: purpose, features, inputs/outputs,
   acceptance criteria (each one testable), out-of-scope.
3. **Human only when blocked.** The factory runs without waiting for a person. The spec station
   makes its own reasonable decisions and records them in an `Assumptions` section. Only if the
   request is too unclear to assume anything sensible does it reply with a first line
   `BLOCKER: <one question>`; then the factory pauses and asks the human that one question
   (terminal prompt or dashboard box) and re-runs the spec with the answer (max 2 rounds, then it
   must assume). With `--auto` (no human present) a blocker is never asked: the spec station is
   told to make its best assumption instead. Optional flag `--approve-spec` restores a spec
   approval step (`approve / edit / stop`) for demos that want to show human-in-the-loop.
4. **Plan station.** LLM writes `03-plan.md`: file list, functions per file, which acceptance
   criterion each test covers.
5. **Code station.** LLM returns every file of the app — source and pytest tests — in
   `=== FILE: relative/path.py ===` blocks. `files.py` writes them into `<run>/app/`.
6. **Test station (no LLM).** Runs `python -m pytest` in `<run>/app/` with a timeout; saves output
   to `05-test-attempt-<n>.txt`.
   - **Loop 1 — test gate:** if tests fail, the code station runs again in *fix mode*, given the
     spec, the current code, and the pytest output. Max **3** attempts total. If still failing,
     the run stops with status `FAILED_TESTS`.
7. **Review station.** LLM reads spec, code, and final test output and writes `06-review.md`
   ending with a line `VERDICT: APPROVE` or `VERDICT: CHANGES_REQUESTED`.
   - **Loop 2 — review gate:** on `CHANGES_REQUESTED`, one rework round: code station in fix mode
     with the review as feedback → test station (with its own 3-attempt loop) → review again.
     A second `CHANGES_REQUESTED` ends the run with status `DELIVERED_WITH_REVIEW_NOTES`
     (still packaged, notes kept).
8. **Package station.** LLM writes `app/README.md` (what it is, how to run it, how to test it);
   factory zips `app/` into `<run>/dist/<slug>.zip`.
9. **Run log.** Throughout, `factory-log.md` records each station: start time, duration, input
   files, output files, decision taken (e.g. "tests failed 2/5 → sending back to coder,
   attempt 2 of 3"). Final status written at the end.

Console output mirrors the log: a banner per station, what it produced, and every decision.

### 5.2a Events: one stream feeds terminal, dashboard and replay

Every step of a run is recorded as an event appended to `<run>/events.jsonl` (one JSON object
per line, with a timestamp). Event types:
`run_started`, `station_started`, `llm_call` (points to its saved prompt/reply file),
`files_written`, `tests_result` (passed/failed counts), `decision` (human-readable text, e.g.
"tests failed 2/5 → back to coder, attempt 2 of 3"), `checkpoint_waiting`,
`checkpoint_answered`, `station_finished` (status: passed/failed), `run_finished` (final status).

The terminal printer, the dashboard and replay all read this same stream. That is the one
concept that ties the demo together, and LEARN.md explains it.

### 5.2b Dashboard (`--ui`)

`python factory.py --ui "<request>"` (or `--ui` with no request: the page shows a request box
and a Start button) starts a local server on `127.0.0.1:8765` and opens the browser.

```
[Request] → [Spec ✓] → [Plan ✓] → [Code ⟳ attempt 2] → [Test ✗ 3/5] → [Review] → [Package]
                                        ↑________ failing tests sent back ________|
───────────────────────────────────────────────────────────────────────────────────
 Station details (click any box):  Prompt | AI reply | Files produced | Test output
 Blocker question box (only if the factory is truly blocked) / spec approval (only with --approve-spec)
 Decision feed:  12:01:03 tests failed 2/5 → back to coder, attempt 2 of 3 ...
 Final status banner when done: DELIVERED / ... with link to the zip and app README
```

- Station boxes show state: waiting / running (animated) / passed / failed, plus attempt count.
- The loop-back arrow highlights each time work is sent back, with a counter.
- Details panel shows the saved files for that station, read-only, with code in monospace.
- Large readable fonts for a projector; works in a current Chrome/Edge.
- Server endpoints (localhost only):
  - `GET /` → `ui/index.html`
  - `GET /api/events?since=N` → events after index N (page polls once a second; polling chosen
    over websockets/SSE because it is easier to read)
  - `GET /api/file?path=...` → a file from the current run folder only (path checked)
  - `POST /api/start` `{request}` → starts a run in a background thread
  - `POST /api/checkpoint` `{decision: approve|edit|stop, feedback}` → answers the checkpoint
- In UI mode a blocker question (or spec approval, if enabled) is answered in the page instead of
  the terminal.

### 5.2c Replay (`--replay`)

`python factory.py --replay runs/<run-id> [--ui] [--speed 2]` re-emits that run's events with
their original spacing divided by `--speed`, with any single gap capped at 3 seconds, and serves
its saved files. No LLM calls and no pauses: recorded human answers (if any) are played back. The dashboard shows a small "REPLAY" badge so nobody is misled.
The repo ships one known-good recorded run in `demo-runs/` (git-tracked, unlike `runs/`),
produced during the real test run.

### 5.2d Demo request

Default demo request (also the pre-filled text in the dashboard): a small command-line program
with visible output, e.g. **"an expense splitter: enter who paid what, it prints who owes whom"**.
Chosen because its tests are easy to follow on screen and the final app is quick to run live.

### 5.3 What the generated apps are

- Python only, **standard library only**, plus pytest tests. Small programs: CLI tools, utility
  modules, simple games, calculators, text processors.
- The spec station is told this limit and narrows bigger requests to fit (e.g. "REST API" →
  told to say it is out of scope, or to build the core logic as a library with tests).

### 5.4 LLM call

- `llm.py` exposes one function: `ask_llm(system: str, prompt: str) -> str`.
- Uses `openai.OpenAI(base_url=config.BASE_URL, api_key=os.environ[config.API_KEY_ENV])`,
  `chat.completions.create(model=config.MODEL, ...)`.
- On a rate-limit error, wait and retry a small fixed number of times, printing that it did.
- Every call's prompt and raw reply are saved under `<run>/llm-calls/NN-<station>.md` so the
  user can see exactly what went to and came back from the model.
- Missing key → clear message telling the user how to set `GEMINI_API_KEY`.

### 5.5 Safety of written files

- `files.py` rejects any path that is absolute or contains `..`; files are only written inside
  `<run>/app/`.
- Generated code is only executed via pytest inside its run folder, with a timeout. README notes
  that generated code runs on the user's machine and should be glanced at first.

### 5.6 LEARN.md

Short guided tour: run one example, then open the run folder file by file. Maps each station to
its real-world counterpart (product manager/BA, tech lead, developer, CI, code reviewer, release
engineer) and explains the gates and loops. Ends with "ideas to extend": add a lint station,
add a security-scan station, swap provider, add Option B's pipeline stations.

## 6. Decided by the user

- AI-agent factory (Approach A).
- Free LLM API instead of Claude Code token; provider: Google Gemini; key already created.
- Purpose includes a demo for the internal team on how a software factory works.
- Demo surface: option C — live web dashboard plus replay mode (terminal output included).
- Human intervention only when truly necessary (a blocker); otherwise the factory decides and
  records its assumptions. Spec approval is opt-in only.

## 7. Calls made by Claude (open to correction)

- Python for the factory; `openai` client against Gemini's OpenAI-compatible endpoint.
- Generated apps limited to standard-library Python + pytest.
- Loop limits: 3 test attempts, 1 review rework round.
- File-block format `=== FILE: path ===` rather than JSON (easier to read in the saved LLM calls).
- Not a git repo yet; plan will `git init` it.
- **Tests are frozen after the first code attempt.** In fix mode the code station may change
  source files only; `files.py` refuses to overwrite `test_*.py` files then, and the factory
  prints when it refused. Reason: otherwise the LLM could "pass" the gate by weakening tests,
  which defeats the lesson. If tests themselves are wrong, the run ends `FAILED_TESTS` and the
  log says the tests may be at fault. Before each rewrite, existing source files are replaced
  by the new set (tests kept).
- **Last passing version is kept.** After any passing test run the factory copies `app/` to
  `app-last-passing/`. If the review rework round breaks tests and its 3 attempts run out, the
  factory restores the last passing version and ends `DELIVERED_WITH_REVIEW_NOTES`.
  Final statuses: `DELIVERED`, `DELIVERED_WITH_REVIEW_NOTES`, `FAILED_TESTS`, `STOPPED_BY_USER`.
- **Demo details:** one events stream (`events.jsonl`) feeds terminal, dashboard and replay;
  dashboard uses stdlib `http.server` + one vanilla-JS page polling once a second; port 8765,
  localhost only; replay shows a REPLAY badge;
  a recorded known-good run ships in `demo-runs/`; default demo request is the expense splitter.
- **Key from `.env`:** the user keeps the key in `.env` as `Gemini_API_Key`. A small stdlib
  loader in `config.py` reads `.env` (no python-dotenv); the key name is matched
  case-insensitively so `GEMINI_API_KEY` in the real environment also works. `.env` is
  git-ignored and the key is never printed or saved in run files.
- **"A few hundred lines" is a guide, not a limit**: readability wins over line count.
- **Checking the factory itself:** small pytest suite for the factory's own code — `files.py`
  (parsing, path safety, test freezing) and the orchestrator's loops using a scripted fake
  `ask_llm` (no network). Final check is one real run of the to-do example against Gemini.

## 8. Left to the builder

- Exact Gemini model name: check the currently available free-tier models at build time
  (list models via the endpoint) and put the chosen one in `config.py`.
- Exact prompt wording for each station.
- Slug generation, timestamp format details, console formatting.
