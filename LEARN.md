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
