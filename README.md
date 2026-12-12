# AutoMind v2 (buildathon edition)

v2 works on an **existing git repo**: it reads the code (Scout), writes a spec and a task list, then for each task
edits with Aider, runs deterministic gates (lint/typecheck/build, tests against the baseline, standards, protected
paths), gets an AI review, merges the task into `main` and pushes it under its own git name. New GitHub issues and
change requests are absorbed mid-run. It writes `FACTORY.md` and `factory-logs/` into the repo, reports progress to
a URL (Bearer team token) and shows a live dashboard. Any OpenAI-compatible endpoint, with provider failover.

**To reuse it, start with [INSTRUCTION.md](INSTRUCTION.md)** (prerequisites, configuration, running, outputs).

```
python automind.py ui                       # Setup & Start page: model, key, reporting, test, repo + problem, Start
python automind.py run --repo <path|git-url> --problem <file|text|url> [--ui] [--auto]
python automind.py change-request --repo <path> "<what should change>"
python automind.py replay <repo> --ui
python automind.py run --fake --ui          # scripted rehearsal, no models, no key
python rehearsal/make_practice_repo.py      # practice repos in workspaces/
python tools/mock_report_server.py          # stand-in for the central report server
```

Step-by-step: [INSTRUCTION.md](INSTRUCTION.md). Rehearsal checklist: [REHEARSAL.md](REHEARSAL.md). How it works: [LEARN.md](LEARN.md)
(v2 section). Config: `factory.example.toml`; project rules: `standards/README.md`. The v1 docs follow.

---

# Mini Software Factory

A small, readable Python program that shows how an AI "software factory" works. You give it a
plain-language request. A chain of stations, each one a single LLM call with one job, turns it
into a spec, a plan, code and tests, a test run, a review and a packaged app. When tests fail,
the work goes back to the coder. You can watch it in the terminal or in a live browser dashboard,
and open any station to see exactly what was sent to the AI and what came back.

It is a learning and demo tool, not a product. Start with [LEARN.md](LEARN.md).

## Install

Needs Python 3.10+ (developed on 3.14).

```
pip install -r requirements.txt
```

## API key

The factory uses Google Gemini through its OpenAI-compatible endpoint. Create a free key in
Google AI Studio, then either:

- create a file named `.env` next to `factory.py` containing `Gemini_API_Key=your-key-here`, or
- set the environment variable `GEMINI_API_KEY`.

`.env` is git-ignored. Never commit a key. The model is set in `config.py` (`MODEL`).

## Commands

```
python factory.py "a command-line to-do list that saves to a JSON file"   # run in the terminal
python factory.py --auto "<request>"           # never ask a human; assume instead
python factory.py --approve-spec "<request>"   # pause so a human can approve / edit / stop the spec
python factory.py --ui                         # browser dashboard at http://127.0.0.1:8765
python factory.py --fake "<request>"           # scripted model, no key needed (rehearsal)
python factory.py --replay demo-runs/expense-splitter --ui   # replay a recorded run, no key, no AI calls
```

`--replay` also works without `--ui` (plays in the terminal) and accepts `--speed 2` to go faster.
`--ui` combines with `--auto` and `--approve-spec` (e.g. `python factory.py --ui --approve-spec`):
the dashboard then never asks, or shows approve / edit / stop buttons for the spec.

By default the factory works on its own: it records its assumptions in the spec and asks a human
only when the request is too unclear to assume anything (a `BLOCKER` question).

Final statuses: `DELIVERED`, `DELIVERED_WITH_REVIEW_NOTES`, `FAILED_TESTS`, `STOPPED_BY_USER`,
`BLOCKED`, `CRASHED`.

## Where the output goes

Each run creates `runs/<timestamp>-<slug>/` (git-ignored) holding one file per station
(`01-request.md`, `02-spec.md`, ...), the generated app in `app/`, a zip in `dist/`, the
`events.jsonl` stream, `factory-log.md` and every prompt and reply in `llm-calls/`.
One recorded real run is kept in `demo-runs/expense-splitter/`.

## Run the generated app

```
cd runs/<run-id>/app
python main.py      # some apps need arguments; see the generated app/README.md
python -m pytest -q      # its tests
```

## Two warnings

1. **Free-tier Gemini may use your prompts for training.** Never send client or company code or
   data through this tool. Use made-up examples only.
2. **The generated code runs on your machine.** Glance at it before you run it. Tests run in a
   separate pytest process with a timeout, but that is not a sandbox.

## v2 setup

1. Install Aider (the coding node), then check it:

```
uv tool install --python 3.12 aider-chat
aider --version
```

2. Copy `factory.example.toml` to `factory.toml` and fill in your model endpoints. Put API keys
   in `.env` under the names given by each role's `key_env` (e.g. `OPENWEIGHT_API_KEY`), and the report
   team token as `FACTORY_TOKEN`. Full steps: [INSTRUCTION.md](INSTRUCTION.md).

License: MIT ([LICENSE](LICENSE)).
