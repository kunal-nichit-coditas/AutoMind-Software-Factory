# AutoMind Factory v2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A hands-off factory that forks an unknown repo, reads it, plans tasks from a problem statement, implements each task with Aider through gates/review/PR/merge, absorbs a mid-run change request, and reports progress to a central URL, on open-weight models.

**Architecture:** Deterministic Python orchestrator (`automind.py` + `v2/`) owns the workflow; LLM calls and Aider are bounded nodes. All model traffic goes through a local usage proxy that counts tokens. Every step is an event in `<repo>/.factory/events.jsonl`; dashboard, reporter, replay and metrics read that one stream.

**Tech Stack:** Python 3.14 (factory, stdlib + `openai`), Aider 0.86.x on Python 3.12 via `uv tool install`, git + `gh`, pytest. Node 24 available for a JS practice repo.

**Spec:** `docs/superpowers/specs/2026-12-10-factory-v2-buildathon-design.md`

## Global Constraints

- v1 (`factory.py`, `stations/`, `runctx.py`) keeps working; **all existing tests stay green**. v2 code lives in `v2/` + `automind.py`; shared modules (`events`, `llm`, `files`, `config`, `dashboard`) may be extended, not broken.
- Open-weight models only, OpenAI-compatible endpoints; roles `scout`, `planner`, `coder`, `reviewer`, falling back to `[models.default]`.
- API keys only in `.env`/environment, looked up case-insensitively; never printed, logged, put on a command line, or written to `.factory/`. Aider gets a dummy key and the **proxy** URL; the proxy adds the real key.
- All model calls go through `UsageProxy`; every chat completion emits `llm_usage`.
- Every human input emits `human_input`; every decision emits `decision`.
- Factory artifacts live in `<repo>/.factory/`; the coder may never modify `.factory/`, CI config (`.github/`), or lockfiles unless the task lists them.
- Branch names: integration `automind/run-<YYYYMMDD-HHMM>`, task `automind/task-<NN>-<slug>`. Commit messages: conventional (`feat(task-NN): …`, `chore(factory): …`), ending with `Co-Authored-By: AutoMind Factory <automind@localhost>`.
- Final statuses (exact): `DONE`, `PARTIAL`, `FAILED`, `BLOCKED`, `CRASHED`. Task statuses: `pending`, `running`, `done`, `failed`, `skipped`, `cancelled`.
- Limits/timeouts default to spec §5.5 values; every subprocess has a timeout; all loops bounded.
- Tests never call real models, never touch the network, never use real GitHub: fakes for `Ask`, `CodeEngine`, and `GitHub`.
- UTF-8 everywhere, `newline="\n"` when writing; readability over cleverness (teaching + judging material).

## Review Focus

1. Model returns non-JSON / partial JSON for the task list → one repair retry with the parse error, then a single-task fallback plan; never a crash. Test: Task 7 `test_tasks_repair_then_fallback`.
2. Target repo's tests hang or need network/install that fails → timeouts, `tests_available=False`, run continues with lint+review. Test: Task 3 `test_run_cmd_timeout_kills`, Task 6 `test_scout_without_runnable_tests`.
3. Aider edits files it must not (`.factory/`, `.github/`, lockfile) → gate rejects and reverts those paths. Test: Task 9 `test_gate_rejects_protected_paths`.
4. Change request arrives while a task runs → applied before the next task; pending tasks replanned; done tasks untouched. Test: Task 10 `test_change_request_replans_pending_only`.
5. Central URL down or slow → reporter retries next tick, never blocks or crashes the run, logs `report_sent{ok:false}`. Test: Task 12 `test_reporter_survives_dead_url`.

---

### Task 1: Settings, env lookup, Aider install docs

**Files:** Create `v2/__init__.py`, `v2/settings.py`, `factory.example.toml`, `tests/v2/__init__.py`, `tests/v2/test_settings.py`. Modify `config.py`.

**Interfaces — Produces:**
- `config.get_env(name: str, env_file: Path = ROOT / ".env") -> str | None` — case-insensitive, real environment first, then `.env`; blank → None. `get_api_key` delegates to it.
- `v2/settings.py` dataclasses: `ModelRole(base_url: str, model: str, key_env: str, edit_format: str = "diff", price_in_per_m: float = 0.0, price_out_per_m: float = 0.0)`; `ReportSettings(url="", interval_s=180, team="AutoMind", auth_header="")`; `GitSettings(merge_final=True, use_github_prs=True)`; `Limits(max_tasks=8, task_attempts=3, review_reworks=1, deadline_minutes=150)`; `Timeouts(install_s=600, test_s=300, lint_s=120, aider_s=600)`; `Settings(models: dict[str, ModelRole], commands: dict[str, str], report, git, limits, timeouts)` with `role(name) -> ModelRole` (falls back to `default`; raises `KeyError` naming the role if neither exists).
- `load_settings(path: Path | None) -> Settings` — `tomllib`; missing file → all defaults with no models; unknown keys ignored; `commands` keys `install`, `test`, `lint` default `""`.
- `factory.example.toml` — full example with comments; provider placeholders; `.gitignore` adds `factory.toml` and `workspaces/`.

**Tests (key assertions):** role fallback to default; missing role → KeyError mentioning role; defaults when file missing; `get_env` case-insensitive and env-wins; example toml loads.

- [ ] Write tests → RED → implement → GREEN → full suite → commit `feat(v2): settings and env lookup`.
- [ ] Append to README a "v2 setup" section: `uv tool install --python 3.12 aider-chat`, `aider --version` check, copy `factory.example.toml` → `factory.toml`.

---

### Task 2: Usage proxy and role-based Ask

**Files:** Create `v2/usage_proxy.py`, `v2/llm_roles.py`, `tests/v2/test_usage_proxy.py`.

**Interfaces — Consumes:** `Settings.role`, `config.get_env`, `EventLog`, `llm.Ask`, `llm.RateLimited`.
**Produces:**
- `UsageProxy(roles: dict[str, ModelRole], log: EventLog, key_lookup: Callable[[str], str | None] = config.get_env)`; `start() -> None` (ThreadingHTTPServer on 127.0.0.1:0, daemon thread); `url_for(role: str) -> str` = `http://127.0.0.1:<port>/<role>/v1`; `stop()`.
- Forwarding: any method on `/<role>/v1/<rest>` → `<roles[role].base_url without trailing />/<rest>`, copying body and `Content-Type`, replacing `Authorization` with `Bearer <real key>`; unknown role → 404 JSON; missing key → 500 JSON naming the env var (not the value). Upstream status and body passed back unchanged (so 429 reaches clients as 429). Upstream timeout 600 s.
- If the request body is JSON with `"stream": true`, forward unchanged and emit `llm_usage` with `prompt_tokens=None, completion_tokens=None` (Aider is configured `--no-stream`, so this is the exception path).
- For JSON responses containing `usage`: emit `llm_usage{role, model, prompt_tokens, completion_tokens, seconds, status}`.
- `make_role_ask(proxy: UsageProxy, role: str, model: str) -> Ask` — `openai.OpenAI(base_url=proxy.url_for(role), api_key="via-proxy", max_retries=0)`; `RateLimitError` → `llm.RateLimited`.

**Tests:** spin a fake upstream (stdlib server returning a canned completion with usage) → call through `make_role_ask` → reply text returned, `llm_usage` emitted with exact counts, upstream saw the real key from `key_lookup` and the client's dummy key never reached it; 429 upstream → `RateLimited`; unknown role → 404; key value never appears in any emitted event.

- [ ] RED → implement → GREEN → commit `feat(v2): usage proxy with per-role token accounting`.

---

### Task 3: Command detection and runner

**Files:** Create `v2/commands.py`, `tests/v2/test_commands.py`.

**Produces:**
- `@dataclass CmdResult(ok: bool, code: int | None, output: str, seconds: float, timed_out: bool)`.
- `run_cmd(cmd: str, cwd: Path, timeout: int, env: dict | None = None) -> CmdResult` — `shell=True`, stdin DEVNULL, stdout+stderr combined, output kept as last 20 000 chars; on timeout kill the whole process tree (Windows: `taskkill /T /F /PID`; else `os.killpg`), `ok=False, timed_out=True`. Empty `cmd` → `CmdResult(ok=True, code=None, output="(no command)", …)`.
- `detect_commands(repo: Path) -> dict[str, str]` keys `install`, `test`, `lint`:
  | Found | install | test | lint |
  |---|---|---|---|
  | `package.json` | `npm ci` if `package-lock.json` else `npm install` | `npm test` if scripts.test and not the npm default stub | `npm run lint` if scripts.lint |
  | `pyproject.toml`/`setup.py`/`requirements*.txt` | `python -m pip install -r requirements.txt` if present, else `python -m pip install -e .` | `python -m pytest -q` if tests dir/`test_*.py` exist | `python -m ruff check .` if ruff configured, else `python -m flake8` if configured, else `""` |
  | `go.mod` | `go mod download` | `go test ./...` | `go vet ./...` |
  | `pom.xml` | `""` | `mvn -q test` | `""` |
  | `build.gradle*` | `""` | `gradlew test` (`gradlew.bat` on Windows if present) | `""` |
  | `Cargo.toml` | `""` | `cargo test` | `cargo clippy` |
  First matching row wins (order as listed); `settings.commands` overrides each key when non-empty.
- `parse_test_counts(output: str) -> tuple[int, int] | None` (passed, failed) for pytest (`N passed`, `N failed`/`error`), jest/vitest (`Tests: … N failed, M passed`), mocha (`N passing`, `M failing`), go (`ok`/`FAIL` package lines: count `--- PASS`/`--- FAIL` if `-v`, else packages), maven (`Tests run: X, Failures: Y, Errors: Z`), cargo (`test result: … N passed; M failed`). Use the last match. Unknown → None.
- `failing_test_ids(output: str) -> set[str]` best effort: pytest `FAILED x::y`, jest `✕ name`, go `--- FAIL: Name`, mocha numbered failures.

**Tests:** one parametrized case per runner format; `test_run_cmd_timeout_kills` (a `python -c "import time; time.sleep(30)"` with timeout 2 → timed_out, returns < 10 s); detection for package.json (with/without lock, default-stub test), pyproject+tests, go.mod; override wins.

- [ ] RED → implement → GREEN → commit `feat(v2): detect and run project commands`.

---

### Task 4: Git and GitHub helpers

**Files:** Create `v2/repo.py`, `tests/v2/test_repo.py`.

**Produces:**
- `git(args: list[str], cwd: Path, check: bool = True) -> str` (raises `GitError` with stderr on failure).
- `prepare_workspace(repo: str, fork: bool, workspaces_dir: Path) -> Path` — local dir → used in place (must be a git repo); URL → `gh repo fork <url> --clone=true` into `workspaces/` when `fork`, else `git clone`.
- `default_branch(repo) -> str` (origin HEAD, else current branch), `start_branch(repo, name, base)`, `commit_all(repo, message) -> str | None` (None if nothing to commit), `changed_files(repo, base) -> list[str]`, `diff(repo, base, max_chars=60000) -> str`, `merge_local(repo, branch, into, message) -> str`, `revert_paths(repo, base, paths)`, `commit_count(repo, base) -> int`.
- `class GitHub` with `available(repo) -> bool` (origin is github.com and `gh auth status` ok), `push(repo, branch)`, `open_pr(repo, head, base, title, body) -> str` (URL), `merge_pr(repo, url) -> bool` (False if blocked), `comment(repo, url, body)`. Body passed via `--body-file` temp file.
- `integrate(repo, branch, into, title, body, github: GitHub | None) -> dict` — PR flow when `github` available (push, open, merge, then `git pull` on `into`; if merge blocked → local merge and report `pr_open=True`), else local merge. Returns `{mode, pr_url, merged, sha}`.

**Tests:** temp repos via `git init` (set user.name/email locally); branch/commit/merge/changed_files/revert_paths; `integrate` with a `FakeGitHub` (records calls) and with `None` (local merge).

- [ ] RED → implement → GREEN → commit `feat(v2): git and GitHub helpers`.

---

### Task 5: v2 run context and event formats

**Files:** Create `v2/runctx2.py`, `tests/v2/test_runctx2.py`. Modify `events.py` (`format_event` lines for new types).

**Produces:**
- `RunV2(repo: Path, settings: Settings, asks: dict[str, Ask], log: EventLog, human: HumanAsk | None)`; `create(repo, settings, asks, human=None, echo=True) -> RunV2` makes `.factory/` (+ `llm-calls/`, `inbox/`, `changes/`), opens `EventLog(.factory/events.jsonl)`, emits `run_started{repo, mode:"v2"}`, records `started=time.time()`.
- `call(role, station, system, prompt) -> str` — like v1 `call_llm` (retries on `RateLimited` with visible decisions), saves `.factory/llm-calls/NN-<station>.md`.
- `save(rel, text) -> str` (under `.factory/`), `ask_human(question) -> str | None` (emits `human_input{question, answer}`; None when `human` is None), `deadline_passed() -> bool`, `elapsed_s() -> float`.
- New event types and fields: `stage{name}`, `task_started{id, title, attempt}`, `task_finished{id, status}`, `gate_result{task, ok, lint_ok, tests_ok, new_failures, test_touched, notes}`, `pr{task, url, merged, mode}`, `change_request_received{id, text}`, `change_request_applied{id, summary}`, `human_input{question, answer}`, `llm_usage{…}`, `report_sent{ok, status_code, error}`; `format_event` gives each a readable line.

- [ ] RED → implement → GREEN → commit `feat(v2): run context and events`.

---

### Task 6: Scout station (reads the codebase first)

**Files:** Create `v2/stations/__init__.py`, `v2/stations/scout.py`, `tests/v2/test_scout.py`, `tests/v2/fixtures.py` (helpers that build tiny git repos: Python+pytest, Node+jest-less `node --test`, and one with no tests).

**Produces:** `@dataclass CodebaseInfo(commands: dict, languages: dict[str, int], tests_available: bool, baseline_passed: int, baseline_failed: int, baseline_failing: set[str], lint_available: bool, notes: str)`; `scout(run: RunV2) -> CodebaseInfo`:
1. emit `stage{name:"scout"}`; tree via `git ls-files` (cap 400 paths, then counts per dir); language counts by extension; manifests; README first 80 lines; test file list (cap 50).
2. commands = detect + overrides; run install (timeout), tests (timeout), lint (timeout) → baseline. `tests_available` = test cmd non-empty and (counts parsed or exit code 0/1) and not timed out.
3. repo map: `aider --show-repo-map` via `CodeEngine.repo_map()` if available (engine passed in optional; skip on failure).
4. one `scout`-role LLM call → `.factory/01-codebase.md` sections: Overview, Architecture, Key modules, Conventions (naming, style, test layout), Where this kind of change goes, Commands, Baseline, Risks. Also `.factory/codebase.json` with the dataclass fields.
**Tests:** fixture Python repo → commands detected, baseline counts right, notes saved; `test_scout_without_runnable_tests`.

- [ ] RED → implement → GREEN → commit `feat(v2): scout station`.

---

### Task 7: Spec and task-plan stations

**Files:** Create `v2/stations/spec2.py`, `v2/stations/plan2.py`, `v2/tasks.py`, tests.

**Produces:**
- `make_spec(run, problem: str, info: CodebaseInfo, feedback: str | None = None, attempt: int = 1) -> str` → `.factory/02-spec.md` (Goal, Acceptance criteria AC1…, Assumptions, Out of scope; `BLOCKER:` rule; reuse `stations.s1_spec.blocker_question`).
- `@dataclass Task(id: str, title: str, goal: str, files_to_edit: list[str], files_to_read: list[str], acs: list[str], test_expectation: str, no_test: bool = False, depends_on: list[str] = [], status: str = "pending", notes: str = "")`; `save_tasks(run, tasks)` → `.factory/tasks.json` + `tasks.md` table; `load_tasks(run) -> list[Task]`.
- `make_tasks(run, spec, info) -> list[Task]` — planner prompt demands a JSON array only; parse (strip fences, take outermost `[...]`); validate (ids `T01…`, paths relative and inside repo and not under `.factory/`, ≤ `max_tasks`); on failure one repair call including the error; then fallback single task covering all ACs; emits decisions for repair/fallback.
**Tests:** valid JSON → tasks; fenced JSON; `test_tasks_repair_then_fallback`; path validation drops `../x` and `.factory/x`.

- [ ] RED → implement → GREEN → commit `feat(v2): spec and task planning`.

---

### Task 8: Code engine (Aider) + fake engine

**Files:** Create `v2/engine.py`, `tests/v2/test_engine.py`, `tests/v2/fake_engine.py`.

**Produces:**
- `@dataclass EditResult(ok: bool, changed_files: list[str], log: str, seconds: float)`.
- `class CodeEngine(Protocol)`: `edit(run, task: Task, instructions: str) -> EditResult`; `repo_map(run) -> str`.
- `AiderEngine(settings: Settings, proxy: UsageProxy)`: builds the command (`aider_command(task, message_file) -> list[str]`, unit-tested): `aider --model openai/<coder.model> --edit-format <coder.edit_format> --no-stream --no-auto-commits --yes-always --no-pretty --no-check-update --analytics-disable --no-show-model-warnings --no-gitignore --map-tokens 1024 --message-file <f>` + `--file` per files_to_edit (created empty if missing) + `--read` per files_to_read + `--read .factory/01-codebase.md`. Env: `OPENAI_API_BASE=proxy.url_for("coder")`, `OPENAI_API_KEY=via-proxy`. Runs with `aider_s` timeout in repo cwd; `changed_files` from `git status --porcelain`; full log saved to `.factory/aider/<task>-<attempt>.log`. **Verify every flag against `aider --help` of the installed version and drop/rename any that don't exist; record the check in the report.**
- `FakeEngine(script: dict[str, list[dict[str, str]]])` — per task id, a list of `{path: content}` edits applied per call.
**Tests:** command list contents (no key anywhere in argv or env except the dummy); fake engine applies edits; an optional integration test `@pytest.mark.skipif(shutil.which("aider") is None or not os.environ.get("AUTOMIND_LIVE"))`.

- [ ] RED → implement → GREEN → commit `feat(v2): aider code engine`.

---

### Task 9: Gates, task review and the per-task loop

**Files:** Create `v2/stations/gates.py`, `v2/stations/review2.py`, `v2/taskloop.py`, tests.

**Produces:**
- `PROTECTED = (".factory/", ".github/", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock", "go.sum")` (a lockfile is allowed when listed in the task's files_to_edit).
- `run_gates(run, task, info, base: str) -> GateResult(ok, lint_ok, tests_ok, new_failures: list[str], test_touched: bool, protected_touched: list[str], output: str)` — revert protected paths first (decision event per path); empty diff → not ok ("no changes"); lint (ok if lint unavailable); tests: ok if exit 0, or if failing ids ⊆ baseline_failing and failed count ≤ baseline_failed; `test_touched` = any changed path looks like a test (`test`/`spec` in name or under `tests/`, `__tests__/`, `test/`) — required when `info.tests_available and not task.no_test`. Emits `gate_result`.
- `review_task(run, task, diff, info) -> tuple[str, str]` — reviewer role; v1 verdict parsing (`stations.s5_review` parser reused) → `.factory/reviews/<task>-<n>.md`.
- `run_task(run, task, engine, info, integration: str, github: GitHub | None) -> str` — status: branch → up to `task_attempts` of (engine.edit with instructions = goal, ACs, conventions excerpt, test expectation, previous gate output; then gates) → if ok: review (≤ `review_reworks` rework via engine with review text, gates again) → commit `feat(<task id>): <title>` → `integrate()` → `pr` event → `done`. Gate failure after attempts → reset branch, delete it, `failed`. Existing test files frozen in fix attempts (revert edits to test files that existed at base unless task lists them).
**Tests (FakeEngine + FakeGitHub + fixture repo):** happy path merges and status done; gate fails then passes; `test_gate_rejects_protected_paths`; new failure vs baseline blocks; review CHANGES → rework → APPROVE; failing task leaves integration branch untouched.

- [ ] RED → implement → GREEN → commit `feat(v2): gates, review and task loop`.

---

### Task 10: Change requests

**Files:** Create `v2/inbox.py`, `v2/stations/change.py`, tests.

**Produces:**
- `ChangeInbox(run)`: `submit(text, source) -> str` (writes `.factory/inbox/CR-<n>.md`, emits `change_request_received`), `poll() -> list[tuple[str, str]]` (unprocessed id+text, including files dropped manually into `inbox/`), `mark_done(id)`; optional `poll_url` from config (GET, text body; ignored on error).
- `apply_change(run, cr_id, text, spec, tasks, info) -> tuple[str, list[Task]]` — planner call: returns updated spec + JSON of task operations `{"keep": [...], "update": [{id, …}], "cancel": [...], "add": [Task…]}`; done tasks can't be updated/cancelled (a follow-up task is added instead); writes `.factory/changes/CR-<n>.md` (CR, summary, ops); emits `change_request_applied`. Parse failure → repair once → fallback: append one task "Apply change request CR-n" covering it.
- CLI hook (used in Task 11): `automind.py change-request --repo <path> "<text>"` writes into the inbox.
**Tests:** `test_change_request_replans_pending_only`; file dropped into inbox is picked up; fallback task on garbage reply.

- [ ] RED → implement → GREEN → commit `feat(v2): change requests`.

---

### Task 11: Accept, deliver, orchestrator CLI

**Files:** Create `v2/stations/accept.py`, `v2/stations/deliver.py`, `v2/orchestrator.py`, `automind.py`, `tests/v2/test_orchestrator.py`.

**Produces:**
- `accept(run, spec, info, integration, default) -> AcceptResult(acs: dict[str, bool], tests_ok, lint_ok, notes)` — full tests + lint; reviewer checks each AC against `diff(default)` → JSON `{AC1: true/false, …}` (robust parse; missing = false).
- `deliver(run, status, …) -> str` — writes `.factory/REPORT.md` (summary, ACs, tasks table, CRs, human inputs, tokens by role, cost, time, commits, tests, links to PRs), commits `.factory/` (`chore(factory): run report`), opens final PR integration → default (merge if `merge_final`), emits `run_finished{status}`.
- `run_v2(repo_dir, problem, settings, asks, engine, github, human, reporter=None) -> str` — stages: scout → spec (+ blocker via `run.ask_human`, `--auto` → assumption, as v1) → plan → loop: before each task poll inbox and apply CRs; skip tasks whose `depends_on` failed; stop starting tasks when `deadline_passed()` → accept (≤ 2 follow-up tasks for failed ACs if time allows) → deliver. Status: DONE (all ACs true, tests ok), PARTIAL (some tasks done), FAILED (none done), BLOCKED, CRASHED (exception: emit + REPORT.md + re-raise, like v1).
- `automind.py`: subcommands `run --repo --problem [--fork] [--config factory.toml] [--ui] [--auto] [--fake]`, `change-request --repo <path> TEXT`, `replay DIR [--ui] [--speed]`. Builds settings, proxy (+ starts), asks per role via `make_role_ask`, `AiderEngine`, `GitHub()`, `Reporter`. `--fake` uses FakeLLM/FakeEngine scripted demo (no models) on a generated practice repo for rehearsal.
**Tests:** end-to-end on fixture repo with FakeLLM + FakeEngine + FakeGitHub: DONE path; one task fails → PARTIAL; CR submitted between tasks is applied; deadline 0 → delivers PARTIAL immediately after planning; crash → CRASHED + REPORT.md.

- [ ] RED → implement → GREEN → commit `feat(v2): orchestrator and automind CLI`.

---

### Task 12: Metrics, reporter, mock central server

**Files:** Create `v2/metrics.py`, `v2/reporter.py`, `tools/mock_report_server.py`, tests.

**Produces:**
- `metrics(events: list[dict], settings: Settings, now: float) -> dict` — `{team, run_id, status, stage, current_task, tasks:{total, done, failed, skipped, cancelled}, commits, prs_merged, tests:{available, passed, failed}, tokens:{prompt, completion, total, by_role}, cost_usd, elapsed_s, human_inputs:[{question, answer}], change_requests:[{id, applied}], last_event, updated_at}` — pure function of events.
- `report_payload(m: dict) -> dict` — the one place to adapt to Saturday's protocol (identity for now).
- `Reporter(run, settings)`: `start()` thread: every `interval_s` POST payload (JSON, optional auth header, timeout 10 s); `notify()` sends soon after key events (stage change, task finished, CR applied, run finished); failures emit `report_sent{ok:false, error}` and never raise; `stop()` sends a final report. No URL → disabled, logs once.
- `tools/mock_report_server.py [--port 9900]` — stores posted payloads in memory + `mock_reports.jsonl`; `GET /` shows the latest payload as a simple HTML table.
**Tests:** metrics from a scripted event list; `test_reporter_survives_dead_url`; reporter posts to the mock server and payload has the required keys.

- [ ] RED → implement → GREEN → commit `feat(v2): progress reporter and mock server`.

---

### Task 13: Dashboard for v2

**Files:** Create `ui/automind.html`. Modify `dashboard.py` (page choice, `POST /api/change-request`, `GET /api/metrics`), `automind.py` (`--ui`), tests.

**Produces:** `Dashboard(start_run, approve_spec=False, page="index.html", inbox_submit: Callable[[str], str] | None = None, metrics: Callable[[], dict] | None = None)`. `POST /api/change-request {text}` (same Host/Origin/JSON checks) → `inbox_submit` → `{id}`; 409 if no run. `GET /api/metrics` → metrics dict. Page: stage row (Scout, Spec, Plan, Tasks, Accept, Deliver), task board (cards per task with status + attempts + PR link), metrics bar (elapsed, tokens, cost, commits, tests), CR form + list, human-input panel, decision feed, final banner; rebuilt from events like v1; `textContent` only.
**Tests:** CR endpoint (ok, 409 without run, 415/403 like v1), metrics endpoint, page served.

- [ ] RED → implement → GREEN → manual check over HTTP with `automind.py run --fake --ui` → commit `feat(v2): automind dashboard`.

---

### Task 14: Rehearsal kit and docs

**Files:** Create `rehearsal/make_practice_repo.py` (builds `workspaces/practice-py` — small Python library + CLI with pytest — and `workspaces/practice-js` — small Node module with `node --test` and an eslint-free `npm test`), `rehearsal/problem-py.md`, `rehearsal/change-request-py.md`, `rehearsal/problem-js.md`, `rehearsal/change-request-js.md`, `REHEARSAL.md`. Modify `README.md`, `LEARN.md` (v2 section).

- `REHEARSAL.md`: checklist with timings — install Aider, set provider in `factory.toml`, start mock server, `automind.py run --repo workspaces/practice-py --problem rehearsal/problem-py.md --ui`, at ~midpoint `automind.py change-request …`, watch reports, check REPORT.md + PRs, record timings/tokens; Saturday-morning steps (put organiser endpoint in config, adapt `report_payload`, run against a toy repo once).
- Real rehearsal run (needs the user's open-weight endpoint key; skip with a note if absent).

- [ ] Build kit → `automind.py run --fake` end-to-end on practice repo → commit `docs(v2): rehearsal kit and guides`.
