# INSTRUCTION.md: run AutoMind on your own repo

AutoMind is an autonomous software factory. Give it an existing git repo and a problem statement; it reads the
code, writes a spec and a task plan, codes each task with Aider, checks every task with deterministic gates and an
AI review, merges each finished task into `main` and pushes it, then checks the acceptance criteria and writes a
report. It runs on any OpenAI-compatible endpoint (open-weight models), asks a human only on a real blocker, and
reports its progress to a URL.

## 1. Prerequisites (once per machine)

| Tool | Why | Check |
|---|---|---|
| Python 3.11+ | the factory itself | `python --version` |
| `pip install -r requirements.txt` | the `openai` SDK and pytest | |
| [uv](https://docs.astral.sh/uv/) + Aider: `uv tool install --python 3.12 aider-chat` | the coding agent | `aider --version` |
| git, and the GitHub CLI logged in (`gh auth login`) | clone, push, read new issues | `gh auth status` |
| For Node repos: Node 22+, pnpm (or npm/yarn) | install, test, typecheck, build | `node -v`, `pnpm -v` |
| Docker, running (only if the repo has a compose file) | the database the tests need | `docker info` |
| Optional: `npx playwright install chromium` | browser tests in the target repo | |

Private npm packages: put your personal token in `~/.npmrc` only (`//<registry host>/:_authToken=<token>`),
never in a project. Then set `[npm] scope` and `registry` in `factory.toml` (step 2): the factory adds the
scope line to the target repo's `.npmrc` when the repo uses that scope.

## 2. Configure (once)

```
cp factory.example.toml factory.toml      # factory.toml is git-ignored
```

Edit `factory.toml`, or use the Setup page (step 3), which writes the same file:

- **Models**: one `[providers.<name>]` block per endpoint (`base_url`, `model`, `key_env`), then
  `[models.default] provider = "<name>"` and `fallbacks = ["<backup>", ...]`. When a provider times out, fails
  or runs out of quota, the factory switches to the next one and switches back after `cooldown_s`.
- **Keys**: in `.env` next to `automind.py` (git-ignored), under the names given by `key_env`, e.g.
  `OPENWEIGHT_API_KEY=...`. Keys never go in `factory.toml`, on a command line or in the logs.
- **Reporting** (optional): `[report] url` (for example `http://SERVER:8787/v1/events`) and `team`. The team
  token goes in `.env` as `FACTORY_TOKEN` and is sent as `Authorization: Bearer <token>`.
- **Time**: `[limits] deadline_minutes` = minutes from Start to your hard stop, minus about 15. After it the factory
  starts no new task and delivers what is done. `max_tasks` caps the plan (default 8).

## 3. Start a run

**From the browser (recommended):**

```
python automind.py ui
```

The Setup page opens at http://127.0.0.1:8765. Check the models (Test button), enter the repo URL (or a local path)
and paste the problem statement, then press **Start**. The live dashboard follows the run.

**From the command line:**

```
python automind.py run --repo <git-url|path> --problem <file|text|url> --ui --auto
```

The repo is cloned into `workspaces/<name>/`. Its working tree must be clean.

## 4. While it runs

- **New stories**: open a GitHub issue on the target repo. The factory polls issues opened after the run started
  (about once a minute) and turns each into a change request: it re-plans, adds or changes tasks, and runs them.
- **Change requests** can also be sent with
  `python automind.py change-request --repo workspaces/<name> "<what should change>"` or the dashboard form.
- **Do not commit to the target repo yourself.** The factory commits and pushes under its own git name
  ("AutoMind Factory").
- **Human input** is asked only for a real blocker (the dashboard shows the question). Every answer is reported.

## 5. What you get

In the target repo, on `main`:

- the code and tests, one commit per task (`feat(task-NN): ...`), each checked by the gates before the merge;
- `FACTORY.md`: how the factory works, how it tested its own work, the decisions it made and where it got stuck;
- `factory-logs/`: the spec (`02-spec.md`), the plan (`tasks.json`), every prompt and reply (`llm-calls/`),
  the coder's history (`aider/`), the run report (`REPORT.md`) and the full event log of each run (`runs/<id>/`).

Final status: `DONE` (all acceptance criteria met), `PARTIAL`, `FAILED`, `BLOCKED` or `CRASHED`.

## 6. How it checks its own work

Every task passes, before it is merged:

1. **Protected paths**: files outside the task's list, lockfiles and test-runner configs are put back.
2. **A real change**: an empty change is accepted only when earlier tasks already covered the task.
3. **Lint, typecheck and build**, compared with the baseline taken before any change.
4. **Tests**: no new failures and no tests removed compared with the baseline; existing test files are read-only;
   new behaviour needs a new or changed test.
5. **Project standards** (`standards/*.md`, optional).
6. **AI review**, with one rework round.

At the end, **Accept** checks every acceptance criterion against the code and the test run, and adds up to two
follow-up tasks for any criterion that is not met.

## 7. Other commands

```
python automind.py replay workspaces/<name> --ui    # replay a finished run in the dashboard
python automind.py run --fake --ui                  # scripted rehearsal: no models, no key
python rehearsal/make_practice_repo.py              # practice repos in workspaces/
python tools/mock_report_server.py                  # a local stand-in for the report server
python -m pytest -q                                 # the factory's own tests
```

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| Report sent → HTTP 401/403 | check the team token in `.env` (`FACTORY_TOKEN`) and the URL |
| `npm` / `pnpm` 401 on a private package | the token in `~/.npmrc` is missing or expired; `npm whoami --registry <url>` |
| "all providers exhausted" | every model endpoint failed at once; the factory retries after `cooldown_s`; add a fallback |
| A run refuses to start | the clone in `workspaces/` has uncommitted changes: commit or discard them |
| Want to stop | Ctrl+C in the terminal: the run record is committed and the repo returns to `main` |

More detail: [LEARN.md](LEARN.md) (how it works) and [REHEARSAL.md](REHEARSAL.md) (a rehearsal checklist).
