# AutoMind v2: the factory on an existing codebase

v1 (below) builds a new app from one sentence. v2 takes an **existing repo and a problem statement**, reads the code,
implements the feature in small tasks, absorbs a change request mid-run and reports progress. Same rule of thumb:
the LLM thinks, our Python code acts (git, tests, gates, counting, deciding).

## The v2 cycle

```
 intake -> SCOUT -> SPEC -> PLAN -> [ per task: CODE (Aider) -> GATES -> REVIEW -> MERGE ] -> ACCEPT -> DELIVER
                                        ^                                                       |
                                        +-- CHANGE REQUEST: update spec, replan the rest <------+ (checked before every task)
```

## Stations and the handoff files (all in `<repo>/factory-logs/`, committed on the run branch)

| Station | Module | Output |
|---|---|---|
| Scout (reads the codebase first, runs the baseline) | `v2/stations/scout.py` | `01-codebase.md`, `codebase.json` |
| Spec | `v2/stations/spec2.py` | `02-spec.md` (acceptance criteria AC1...) |
| Plan | `v2/stations/plan2.py` | `tasks.json`, `tasks.md` (max 8 small tasks) |
| Task loop | `v2/taskloop.py` | per task: Aider log and message in `aider/`, `reviews/T01-1.md`, one PR |
| Gates | `v2/stations/gates.py` | pass/fail text fed back to the coder |
| Change | `v2/stations/change.py` | `changes/CR-<n>.md`, updated spec and tasks |
| Accept | `v2/stations/accept.py` | `acceptance.md`; up to 2 follow-up tasks |
| Deliver | `v2/stations/deliver.py` | `REPORT.md`, final PR |

Work happens on `automind/run-<date>`; each task is a branch `automind/task-NN-<slug>` merged into it by a PR; the
default branch is only touched by the final PR.

## Gates

- **Deterministic before AI**: protected paths are reverted, the diff must not be empty, lint, then tests, then the
  standards gate. Only then does the reviewer model read the diff.
- **Frozen tests**: in fix mode the coder may not edit existing tests to make a gate pass.
- **Baseline-aware**: Scout records which tests already fail; a task fails only on new failures, and code tasks must
  add or change a test (unless marked `no_test`). No runnable tests: gates are lint and review, reported as unavailable.
- Failing gates loop back to the coder (max 3 attempts); then the task fails and the run continues (dependents are skipped).

## Change requests

Sent from the dashboard form, `automind.py change-request`, a file in `factory-logs/inbox/` or a polled URL. A running
task finishes; the CR is applied before the next task: the spec is updated, done tasks are kept, pending ones are
edited, cancelled or added. Everything is recorded in `changes/` and the events.

## Standards pack

`standards/*.md` hold rules (company SSO login, Company UI). Scout detects which apply; the spec, plan, coder and reviewer
prompts include them; the standards gate rejects a task that adds a banned dependency or text. See
`standards/README.md`.

## Observability

- **Events**: one append-only `factory-logs/events.jsonl` (task, gate, PR, CR, human input, `llm_usage`, report events).
- **Metrics**: derived only from events (`v2/metrics.py`): stage, tasks, commits, tests, tokens per role, cost, time.
- **Usage proxy**: every model call, ours and Aider's, goes through a localhost proxy (`v2/usage_proxy.py`) that records
  exact token counts.
- **Reporter**: posts the metrics to `[report] url` on a timer and on key events (`v2/reporter.py`, payload shape in
  `report_payload()`); copies in `factory-logs/reports.jsonl`; failures never stop the run.
- **Dashboard and replay**: `--ui` shows stages, task board, metrics, CR form; `replay` re-plays a finished run with no models.

## Security choices

- API keys reach models only through the proxy: they are passed in the environment, never on a command line or in a file
  that is committed, and error text is redacted.
- `.env` and `.env.*` files are never staged or committed.
- Protected paths (`factory-logs/`, `.github/`, lockfiles, test-runner config) are reverted if a task touches them.
- The reporter's auth header is never written to `reports.jsonl` and is not forwarded on redirects.
- The dashboard binds to localhost only and accepts only same-origin JSON posts.
- Still: generated code runs on your machine, and there is no sandbox.

Rehearse with [REHEARSAL.md](REHEARSAL.md). The v1 guide follows.

---

# Learn how a software factory works

A software factory turns a request into working, tested software through a fixed chain of
stations, with quality gates that send work back when it is not good enough. This repo is the
smallest version of that idea. The rule of thumb: **the LLM thinks, our Python code acts.**
Python writes files, runs pytest, counts attempts and decides what happens next.

## The cycle

```
request -> [1 spec] -> [2 plan] -> [3 code] -> [4 test] -> [5 review] -> [6 package] -> app + zip
                                      ^           |            |
                                      |  tests fail (max 3)    |
                                      +-----------+            |
                                      |  changes requested (1 rework)
                                      +------------------------+
```

## Stations and their real-world roles

| Station | File | Real-world role | Output |
|---|---|---|---|
| 1 spec | `stations/s1_spec.py` | Product manager / business analyst | `02-spec.md` |
| 2 plan | `stations/s2_plan.py` | Tech lead | `03-plan.md` |
| 3 code | `stations/s3_code.py` | Developer | `app/` source + tests |
| 4 test | `stations/s4_test.py` | CI server (no LLM) | `05-test-attempt-N.txt` |
| 5 review | `stations/s5_review.py` | Code reviewer | `06-review-1.md` (and `06-review-2.md` after a rework) |
| 6 package | `stations/s6_package.py` | Release engineer | `app/README.md`, `dist/*.zip` |

Each station file holds its own prompt near the top. Reading one file tells you exactly what
that station asks the AI.

## Guided tour (15 minutes)

1. Install and set your key (see README). No key yet? Use `--fake`.
2. Run one example:
   `python factory.py --auto "an expense splitter: enter who paid what, it prints who owes whom"`
3. Open the newest `runs/<id>/` folder and read it in order:
   - `01-request.md`: what you asked.
   - `02-spec.md`: purpose, features, acceptance criteria and an **Assumptions** section. The factory
     decided those itself instead of asking you.
   - `03-plan.md`: files, functions, and which acceptance criterion each test covers.
   - `app/`: the generated source and tests.
   - `05-test-attempt-1.txt` (and 2, 3 if tests failed): raw pytest output.
   - `06-review-1.md` (and `06-review-2.md` after a rework): the reviewer's notes, ending in
     `VERDICT: APPROVE` or `CHANGES_REQUESTED`.
   - `dist/`: the zip, plus `app/README.md` written for the generated app.
   - `factory-log.md`: every step with its clock time, how long each station took, and every
     decision taken.
   - `llm-calls/`: the exact prompt sent and reply received for each AI call. This is the most
     instructive folder.
4. Run the result: `cd runs/<id>/app && python main.py` (some apps need arguments; see `app/README.md`).

## The ideas worth teaching

**Two gates.** The test gate: failing tests send the work back to the code station with the pytest
output (max 3 attempts, then `FAILED_TESTS`). The review gate: if the reviewer asks for changes,
the code gets one rework round, is re-tested and re-reviewed. A second rejection still ships, as
`DELIVERED_WITH_REVIEW_NOTES`, with the notes kept.

**Frozen tests.** After the first code attempt, fix mode may change source files only. The
factory refuses to overwrite `test_*.py` and says so. Otherwise the AI could "pass" the gate by
weakening the tests.

**Last-passing restore.** The factory keeps a copy of the last version whose tests passed
(`app-last-passing/`). If a review rework breaks things and cannot be fixed, it restores that
version, so a rework never leaves you with something worse.

**Autonomy with an escape hatch.** Nobody approves the spec by default. The spec station makes
reasonable decisions and records them as assumptions. Only if the request is too unclear does it
reply `BLOCKER: <one question>`, and the factory asks a human (terminal or dashboard). With
`--auto` it never asks and assumes instead. `--approve-spec` is opt-in and adds an
approve / edit / stop step, which is useful to demo human-in-the-loop.

**One event stream.** Every step is appended to `events.jsonl`. The terminal printer, the browser
dashboard and replay all just read that stream. That is why `--replay` can re-show a run with no
AI calls.

**Security choices.** Tests run in a separate pytest process with a timeout, without the API key. Generated
file paths are checked so the AI cannot write outside the run folder. The dashboard binds to
localhost, serves only files from the current run folder, and accepts only same-origin JSON
posts. Still, generated code runs on your machine: read it first.

## 10-minute demo script

1. (1 min) State the idea: request in, tested app out, loops when quality is not met.
2. (1 min) `python factory.py --ui`. Open the dashboard on the projector.
3. (1 min) Start the pre-filled request, the expense splitter.
4. (2 min) When the spec station finishes, click **Spec** and show the Assumptions it made on its own.
   Point out that nobody was asked.
5. (3 min) Narrate the stations lighting up. Explain the loop if tests fail and watch the
   attempt counter and loop-back arrow. Click **Code** and show the prompt the AI received.
6. (1 min) At the banner, open the app README, then run the app as it says (`cd runs/<id>/app`,
   then `python main.py` plus any arguments it needs). The recorded expense splitter reads a JSON
   file: `cd demo-runs/expense-splitter/app && python main.py sample_expenses.json`.
7. (1 min) Questions. Mention what to extend.

Fallback if the network or rate limit fails: `python factory.py --replay demo-runs/expense-splitter --ui`
plays a recorded real run, marked with a REPLAY badge. Or use `--fake` for a scripted run.

## Ideas to extend

- Add a lint or formatting station after the code station.
- Add a security-scan station (for example run `bandit` on the generated code).
- Swap the provider in `config.py` (Groq, OpenRouter or Ollama expose the same interface).
- Add classic CI/CD stations: build, deploy to a test folder, smoke test.
- Let the plan station split work into several coding tasks.
- Add a cost and token counter to the dashboard.
