# Mini Software Factory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A small, readable Python "software factory" that turns a one-line request into a spec, plan, tested code, review and packaged app via Gemini, viewable live in a browser dashboard and replayable offline for demos.

**Architecture:** A plain-Python orchestrator (`factory.py`) runs six stations in order; five of them make one LLM call each through a single `ask` function, the test station runs pytest. Every step is recorded as an event in `<run>/events.jsonl`; the terminal printer, the stdlib web dashboard and replay all consume that one event stream.

**Tech Stack:** Python 3.14, `openai` package (client for Gemini's OpenAI-compatible endpoint), `pytest`, stdlib `http.server`, one vanilla HTML/CSS/JS page.

**Spec:** `docs/superpowers/specs/2026-12-09-software-factory-design.md`

## Global Constraints

- Factory dependencies: `openai`, `pytest` only (in `requirements.txt`). No python-dotenv, no web framework, no JS build step or packages.
- Gemini endpoint: `https://generativelanguage.googleapis.com/v1beta/openai/`. Key read from `.env` (user's name: `Gemini_API_Key`) or the environment, name matched case-insensitively against `GEMINI_API_KEY`. The key is never printed, logged or written to run files.
- Generated apps: standard-library Python only, entry point `main.py`, pytest tests in files named `test_*.py`.
- Loop limits: `MAX_TEST_ATTEMPTS = 3` per test loop; `MAX_REVIEW_REWORKS = 1`.
- Final statuses (exact strings): `DELIVERED`, `DELIVERED_WITH_REVIEW_NOTES`, `FAILED_TESTS`, `STOPPED_BY_USER`, `BLOCKED`.
- Human intervention only when necessary: by default nothing waits for a person. The factory asks a human only for a spec-station `BLOCKER:` question (never with `--auto`); spec approval exists only behind `--approve-spec`.
- Review reply's verdict line: `VERDICT: APPROVE` or `VERDICT: CHANGES_REQUESTED`.
- File block format: a line `=== FILE: relative/path ===` followed by the file content up to the next such line or end of text.
- Dashboard: `127.0.0.1:8765`, polling once a second; replay caps any gap at 3 seconds and shows a REPLAY badge.
- Run folder: `runs/<YYYYMMDD-HHMMSS>-<slug>/`; recorded demo run under `demo-runs/` (git-tracked). `runs/`, `.env` git-ignored.
- Readability over line count; no base classes or plugin systems; every decision the factory takes is emitted as a `decision` event.
- All file I/O uses `encoding="utf-8"`.

## Review Focus

1. LLM reply with no `=== FILE:` blocks, or with the whole reply wrapped in a ``` fence → zero files is a failed code attempt with a `decision` event saying so (never a crash); a fence line directly around file content is stripped. Tests: Task 2 `test_parse_strips_code_fences`, Task 6 `test_code_station_no_files_counts_as_failure`.
2. Generated code that waits on `input()` or loops forever → pytest runs with stdin closed and a timeout; a timeout is a failed attempt with output "TIMEOUT". Test: Task 6 `test_run_tests_times_out`.
3. Missing key → a clear message naming `.env` and `GEMINI_API_KEY`, exit before any run folder is created. Test: Task 4 `test_make_gemini_ask_without_key_raises_clear_error`.
4. Browser refresh mid-run, or Start clicked while a run is active → page rebuilds from `since=0`; second start gets HTTP 409. Test: Task 9 `test_start_while_running_returns_409`.
5. Non-ASCII in LLM replies (₹, emoji) on a Windows cp1252 console → files written as UTF-8, terminal printing never raises. Test: Task 3 `test_terminal_print_survives_unicode`.

---

### Task 1: Project scaffold and config

**Files:**
- Create: `.gitignore`, `requirements.txt`, `pytest.ini`, `config.py`, `tests/test_config.py`

**Interfaces:**
- Produces (`config.py`):
  - constants: `BASE_URL: str`, `MODEL: str`, `API_KEY_NAME = "GEMINI_API_KEY"`, `MAX_TEST_ATTEMPTS = 3`, `MAX_REVIEW_REWORKS = 1`, `PYTEST_TIMEOUT = 60`, `UI_HOST = "127.0.0.1"`, `UI_PORT = 8765`, `ROOT: Path` (folder of config.py), `RUNS_DIR = ROOT / "runs"`, `DEMO_RUNS_DIR = ROOT / "demo-runs"`
  - `read_env_file(path: Path) -> dict[str, str]` — parses `KEY=VALUE` lines; skips blanks and `#` comments; strips surrounding quotes from values; missing file → `{}`.
  - `get_api_key(env_file: Path = ROOT / ".env") -> str | None` — case-insensitive lookup of `API_KEY_NAME`, real environment first, then the env file; empty string → `None`.

- [ ] **Step 1: Initialise git and scaffold files**

```bash
git init
```
`.gitignore`: `.env`, `runs/`, `__pycache__/`, `.pytest_cache/`, `*.pyc`.
`requirements.txt`: `openai` and `pytest`.
`pytest.ini`: `[pytest]` with `testpaths = tests` (so generated apps under `runs/` and `demo-runs/` are never collected).
Run: `pip install -r requirements.txt` → installs without error.

- [ ] **Step 2: Write failing tests** in `tests/test_config.py`

```python
def test_read_env_file_parses_and_strips_quotes(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# comment\n\nGemini_API_Key="abc123"\nOTHER=x=y\n', encoding="utf-8")
    assert config.read_env_file(f) == {"Gemini_API_Key": "abc123", "OTHER": "x=y"}

def test_read_env_file_missing_returns_empty(tmp_path):
    assert config.read_env_file(tmp_path / "nope") == {}

def test_get_api_key_from_env_file_case_insensitive(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=k1\n", encoding="utf-8")
    assert config.get_api_key(f) == "k1"

def test_get_api_key_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fromenv")
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=fromfile\n", encoding="utf-8")
    assert config.get_api_key(f) == "fromenv"

def test_get_api_key_missing_or_blank_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=\n", encoding="utf-8")
    assert config.get_api_key(f) is None
```

- [ ] **Step 3: Run** `python -m pytest tests/test_config.py -v` → FAIL (no module `config`).
- [ ] **Step 4: Implement `config.py`** per Interfaces. Set `MODEL` to a placeholder `"gemini-2.5-flash"`; Task 11 confirms it against the live model list.
- [ ] **Step 5: Run** `python -m pytest tests/test_config.py -v` → 5 passed.
- [ ] **Step 6: Commit**

```bash
git add .gitignore requirements.txt pytest.ini config.py tests/test_config.py docs/
git commit -m "feat: project scaffold and config with .env loader"
```

---

### Task 2: File blocks, safe writing, test freezing (`files.py`)

**Files:**
- Create: `files.py`, `tests/test_files.py`

**Interfaces:**
- Produces:
  - `parse_file_blocks(text: str) -> dict[str, str]` — keys are relative paths (forward slashes, stripped), values are file contents. If a block's content starts with a ```` ``` ```` line (optionally with a language) and ends with a ```` ``` ```` line, those two lines are removed. Content ends with exactly one trailing newline.
  - `is_test_file(rel_path: str) -> bool` — basename starts with `test_` and ends with `.py`.
  - `safe_path(root: Path, rel_path: str) -> Path` — raises `ValueError` for absolute paths, drive letters, or any `..` part; returns `root / rel_path`.
  - `write_files(root: Path, files: dict[str, str], freeze_tests: bool) -> tuple[list[str], list[str]]` — returns `(written, refused)`. With `freeze_tests=True`, test files that **already exist** are refused (not overwritten). Unsafe paths are refused, never raised. Creates parent dirs.
  - `clear_source_files(root: Path) -> list[str]` — deletes every file under `root` that is not a test file, skipping `__pycache__` and `.pytest_cache`; returns deleted relative paths.
  - `read_tree(root: Path) -> str` — all files under `root` (sorted, skipping caches and `README.md`) rendered back in `=== FILE: path ===` format.

- [ ] **Step 1: Write failing tests** in `tests/test_files.py`

```python
def test_parse_two_blocks():
    text = "intro\n=== FILE: main.py ===\nprint(1)\n=== FILE: test_main.py ===\ndef test_x():\n    assert True\n"
    assert files.parse_file_blocks(text) == {
        "main.py": "print(1)\n",
        "test_main.py": "def test_x():\n    assert True\n",
    }

def test_parse_strips_code_fences():
    text = "=== FILE: main.py ===\n```python\nprint(1)\n```\n"
    assert files.parse_file_blocks(text) == {"main.py": "print(1)\n"}

def test_parse_no_blocks_returns_empty():
    assert files.parse_file_blocks("sorry, here is some prose") == {}

@pytest.mark.parametrize("bad", ["../x.py", "/etc/x.py", "C:/x.py", "a/../../x.py"])
def test_safe_path_rejects(tmp_path, bad):
    with pytest.raises(ValueError):
        files.safe_path(tmp_path, bad)

def test_write_files_refuses_unsafe_and_writes_rest(tmp_path):
    written, refused = files.write_files(tmp_path, {"main.py": "x\n", "../evil.py": "y\n"}, freeze_tests=False)
    assert written == ["main.py"] and refused == ["../evil.py"]
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "x\n"

def test_freeze_tests_refuses_existing_test_file(tmp_path):
    (tmp_path / "test_a.py").write_text("orig\n", encoding="utf-8")
    written, refused = files.write_files(
        tmp_path, {"test_a.py": "weakened\n", "test_new.py": "n\n", "main.py": "m\n"}, freeze_tests=True)
    assert refused == ["test_a.py"]
    assert sorted(written) == ["main.py", "test_new.py"]
    assert (tmp_path / "test_a.py").read_text(encoding="utf-8") == "orig\n"

def test_clear_source_files_keeps_tests(tmp_path):
    for name in ["main.py", "util/helpers.py", "test_main.py"]:
        p = tmp_path / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x", encoding="utf-8")
    deleted = files.clear_source_files(tmp_path)
    assert sorted(deleted) == ["main.py", "util/helpers.py"]
    assert (tmp_path / "test_main.py").exists()

def test_read_tree_roundtrips(tmp_path):
    files.write_files(tmp_path, {"main.py": "a\n", "test_main.py": "b\n"}, freeze_tests=False)
    assert files.parse_file_blocks(files.read_tree(tmp_path)) == {"main.py": "a\n", "test_main.py": "b\n"}

def test_unicode_written_as_utf8(tmp_path):
    files.write_files(tmp_path, {"main.py": "print('₹ 🎉')\n"}, freeze_tests=False)
    assert (tmp_path / "main.py").read_bytes().decode("utf-8") == "print('₹ 🎉')\n"
```

- [ ] **Step 2: Run** `python -m pytest tests/test_files.py -v` → FAIL (no module `files`).
- [ ] **Step 3: Implement `files.py`** per Interfaces. Parse with `re.split(r"^=== FILE: (.+?) ===[ \t]*$", text, flags=re.M)`.
- [ ] **Step 4: Run** `python -m pytest tests/test_files.py -v` → all pass.
- [ ] **Step 5: Commit** `git add files.py tests/test_files.py && git commit -m "feat: file block parsing, safe writes, test freezing"`

---

### Task 3: Event log and terminal printer (`events.py`)

**Files:**
- Create: `events.py`, `tests/test_events.py`

**Interfaces:**
- Event shape: `{"i": int (0-based index), "t": float (time.time()), "type": str, ...data}`. Types and their data fields:
  `run_started{request, run_id, replay: bool}`, `station_started{station, attempt}`, `llm_call{station, file}`, `files_written{station, written, refused}`, `tests_result{attempt, ok, passed, failed, file}`, `decision{text}`, `checkpoint_waiting{kind, question, file}` (kind `"question"` for a blocker, `"approve_spec"` for opt-in approval; `question` empty for approval), `checkpoint_answered{kind, decision, feedback}` (decision `"answered"` for questions, else `approve|edit|stop`), `station_finished{station, status}` (status `passed`|`failed`), `run_finished{status}`. Station names: `spec`, `plan`, `code`, `test`, `review`, `package`. All `file` values are paths relative to the run folder, forward slashes.
- Produces:
  - `class EventLog` with `__init__(self, path: Path | None, echo: bool = True)`, `emit(self, type: str, **data) -> dict`, `since(self, n: int) -> list[dict]`, and `load(path: Path) -> list[dict]` as a `@staticmethod`. Thread-safe (a `threading.Lock`); appends one JSON line per event when `path` is set; `i` and `t` are always assigned by `emit` (callers never pass them); prints via `print_event` when `echo` is true.
  - `format_event(event: dict) -> str` — one human line, e.g. `"▶ CODE (attempt 2)"`, `"  ⚖ tests failed 2/5 → back to coder, attempt 2 of 3"`, `"■ RUN FINISHED: DELIVERED"`.
  - `print_event(event: dict) -> None` — prints `format_event`; on `UnicodeEncodeError` prints the line encoded with `errors="replace"`.

- [ ] **Step 1: Write failing tests** in `tests/test_events.py`

```python
def test_emit_appends_jsonl_with_index(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl", echo=False)
    log.emit("run_started", request="r", run_id="id", replay=False)
    log.emit("decision", text="hello")
    loaded = events.EventLog.load(tmp_path / "events.jsonl")
    assert [e["i"] for e in loaded] == [0, 1]
    assert loaded[1]["type"] == "decision" and loaded[1]["text"] == "hello"

def test_since_returns_tail():
    log = events.EventLog(None, echo=False)
    for k in range(3): log.emit("decision", text=str(k))
    assert [e["text"] for e in log.since(1)] == ["1", "2"]

def test_format_event_covers_all_types():
    for e in [{"type": "station_started", "station": "code", "attempt": 2},
              {"type": "decision", "text": "x"}, {"type": "run_finished", "status": "DELIVERED"}]:
        assert isinstance(events.format_event(e), str) and events.format_event(e)

def test_terminal_print_survives_unicode(monkeypatch):
    import io, sys
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    events.print_event({"type": "decision", "text": "owes ₹ 🎉"})
    sys.stdout.flush()
    assert b"owes" in raw.getvalue()
```

- [ ] **Step 2: Run** `python -m pytest tests/test_events.py -v` → FAIL.
- [ ] **Step 3: Implement `events.py`** per Interfaces. `format_event` must return a non-empty line for every type listed above (unknown types → `f"· {type}"`).
- [ ] **Step 4: Run** `python -m pytest tests/test_events.py -v` → all pass.
- [ ] **Step 5: Commit** `git add events.py tests/test_events.py && git commit -m "feat: event log and terminal printer"`

---

### Task 4: LLM access and the run context (`llm.py`, `runctx.py`)

**Files:**
- Create: `llm.py`, `runctx.py`, `tests/__init__.py` (empty — makes `from tests.fakes import FakeLLM` work from tests and from `factory.py --fake`), `tests/fakes.py`, `tests/test_runctx.py`

**Interfaces:**
- Consumes: `config.get_api_key`, `config.BASE_URL`, `config.MODEL`, `events.EventLog`.
- Produces:
  - `Ask = Callable[[str, str, str], str]` — `(station, system, prompt) -> reply text`. Defined in `llm.py`.
  - `class MissingKeyError(Exception)` in `llm.py`; message: `"No Gemini key found. Put Gemini_API_Key=<your key> in .env (project folder) or set GEMINI_API_KEY."`
  - `make_gemini_ask() -> Ask` — raises `MissingKeyError` if `config.get_api_key()` is `None`; builds one `openai.OpenAI(base_url=config.BASE_URL, api_key=key)`; returned function calls `chat.completions.create(model=config.MODEL, messages=[system, user])` and returns the message text. On `openai.RateLimitError`, waits 20 s and retries, up to 3 retries, printing `"rate limited by Gemini, waiting 20s (retry n/3)"` each time; then re-raises.
  - `runctx.Run` (plain class): attributes `run_dir: Path`, `app_dir: Path` (= `run_dir / "app"`), `log: EventLog`, `ask: Ask`. Methods:
    - `@classmethod create(cls, request: str, ask: Ask, runs_dir: Path, echo: bool = True) -> Run` — makes `runs_dir/<YYYYMMDD-HHMMSS>-<slug>/` (slug: request lowercased, non-alphanumerics → `-`, max 40 chars, stripped of `-`), creates `app/` and `llm-calls/`, opens `EventLog(run_dir / "events.jsonl")`, saves `01-request.md`, emits `run_started`.
    - `call_llm(self, station: str, system: str, prompt: str) -> str` — calls `ask`, saves `llm-calls/NN-<station>.md` (NN = 2-digit counter from 01) containing `## System`, `## Prompt`, `## Reply` sections, emits `llm_call{station, file}`, returns the reply.
    - `save(self, rel_path: str, text: str) -> str` — writes UTF-8 under `run_dir`, returns `rel_path`.
    - `rel(self, path: Path) -> str` — path relative to `run_dir`, forward slashes.
- `tests/fakes.py`: `class FakeLLM` with `__init__(self, replies: dict[str, list[str]])` and `__call__(self, station, system, prompt) -> str` popping the next reply for that station (raises `AssertionError` naming the station if none left); records `self.calls: list[tuple[str, str]]` of `(station, prompt)`.

- [ ] **Step 1: Write failing tests** in `tests/test_runctx.py`

```python
def test_create_makes_folder_and_events(tmp_path):
    run = runctx.Run.create("An Expense Splitter!", FakeLLM({}), tmp_path, echo=False)
    assert run.run_dir.name.endswith("-an-expense-splitter")
    assert (run.run_dir / "01-request.md").read_text(encoding="utf-8").strip() == "An Expense Splitter!"
    assert run.app_dir.is_dir()
    assert events.EventLog.load(run.run_dir / "events.jsonl")[0]["type"] == "run_started"

def test_call_llm_saves_transcript_and_emits(tmp_path):
    run = runctx.Run.create("x", FakeLLM({"spec": ["the reply"]}), tmp_path, echo=False)
    assert run.call_llm("spec", "SYS", "PROMPT") == "the reply"
    saved = (run.run_dir / "llm-calls" / "01-spec.md").read_text(encoding="utf-8")
    assert "SYS" in saved and "PROMPT" in saved and "the reply" in saved
    assert run.log.since(0)[-1] == {**run.log.since(0)[-1], "type": "llm_call", "file": "llm-calls/01-spec.md"}

def test_make_gemini_ask_without_key_raises_clear_error(monkeypatch):
    monkeypatch.setattr(config, "get_api_key", lambda *a, **k: None)
    with pytest.raises(llm.MissingKeyError, match=".env"):
        llm.make_gemini_ask()
```

- [ ] **Step 2: Run** `python -m pytest tests/test_runctx.py -v` → FAIL.
- [ ] **Step 3: Implement `llm.py`, `runctx.py`, `tests/fakes.py`** per Interfaces.
- [ ] **Step 4: Run** `python -m pytest tests -v` → all pass.
- [ ] **Step 5: Commit** `git add llm.py runctx.py tests/ && git commit -m "feat: gemini ask function and run context"`

---

### Task 5: Spec and plan stations

**Files:**
- Create: `stations/__init__.py` (empty), `stations/s1_spec.py`, `stations/s2_plan.py`, `tests/test_stations_spec_plan.py`

**Interfaces:**
- Consumes: `Run.call_llm`, `Run.save`, `Run.log`.
- Produces:
  - `s1_spec.make_spec(run: Run, request: str, feedback: str | None = None, attempt: int = 1) -> str` — emits `station_started{station:"spec", attempt}` (the orchestrator passes 2, 3, … for each edit round), calls LLM station `"spec"`, saves `02-spec.md`, emits `station_finished{status:"passed"}`, returns spec text. When `feedback` is given, the prompt includes the previous spec (read from `02-spec.md`) and the feedback.
  - `s1_spec.blocker_question(spec_text: str) -> str | None` — if the first non-blank line matches `^BLOCKER:\s*(.+)$`, returns the question; else `None`.
  - `s2_plan.make_plan(run: Run, spec: str) -> str` — station `"plan"`, saves `03-plan.md`.
- Prompts live as module-level constants `SYSTEM` at the top of each file. Spec `SYSTEM` must require sections `Purpose`, `Features`, `Inputs and outputs`, `Acceptance criteria` (numbered `AC1`, `AC2`, … each testable), `Assumptions`, `Out of scope`; tell it to decide on its own and record each decision under Assumptions, and to reply with a first line `BLOCKER: <one question>` (and nothing else) only when the request is so unclear that no reasonable assumption allows a spec (e.g. it names no program at all); and state the limit: a command-line program in standard-library Python only, entry point `main.py`; if the request needs more (web, database, GUI), narrow it to the core logic and list the rest under Out of scope. Plan `SYSTEM` must require: file list (always `main.py` plus `test_*.py` files at the app root), functions per file with one-line purpose, and a table mapping each AC to the test function that covers it; logic must be in functions that take arguments and return values, with `input()`/`print()` only in `main()`.

- [ ] **Step 1: Write failing tests**

```python
def test_make_spec_saves_and_emits(tmp_path):
    fake = FakeLLM({"spec": ["# Spec\nAC1: works"]})
    run = Run.create("splitter", fake, tmp_path, echo=False)
    assert s1_spec.make_spec(run, "splitter") == "# Spec\nAC1: works"
    assert (run.run_dir / "02-spec.md").read_text(encoding="utf-8") == "# Spec\nAC1: works"
    types = [e["type"] for e in run.log.since(0)]
    assert types[-3:] == ["station_started", "llm_call", "station_finished"]

def test_make_spec_with_feedback_includes_previous_and_feedback(tmp_path):
    fake = FakeLLM({"spec": ["v1", "v2"]})
    run = Run.create("splitter", fake, tmp_path, echo=False)
    s1_spec.make_spec(run, "splitter")
    s1_spec.make_spec(run, "splitter", feedback="support 3 people")
    prompt = fake.calls[-1][1]
    assert "v1" in prompt and "support 3 people" in prompt

@pytest.mark.parametrize("text,q", [
    ("BLOCKER: What should the app do?", "What should the app do?"),
    ("\n  BLOCKER:   Which game?\n", "Which game?"),
    ("# Spec\nBLOCKER: not first line", None),
])
def test_blocker_question(text, q):
    assert s1_spec.blocker_question(text) == q

def test_make_plan_saves(tmp_path):
    run = Run.create("x", FakeLLM({"plan": ["the plan"]}), tmp_path, echo=False)
    assert s2_plan.make_plan(run, "spec") == "the plan"
    assert (run.run_dir / "03-plan.md").exists()
```

- [ ] **Step 2: Run** `python -m pytest tests/test_stations_spec_plan.py -v` → FAIL.
- [ ] **Step 3: Implement** both stations per Interfaces.
- [ ] **Step 4: Run** → all pass.
- [ ] **Step 5: Commit** `git commit -am "feat: spec and plan stations"` (add new files first).

---

### Task 6: Code and test stations

**Files:**
- Create: `stations/s3_code.py`, `stations/s4_test.py`, `tests/test_stations_code_test.py`

**Interfaces:**
- Consumes: `files.parse_file_blocks`, `files.write_files`, `files.clear_source_files`, `files.read_tree`, `Run`.
- Produces:
  - `s3_code.write_code(run: Run, spec: str, plan: str, attempt: int, feedback: str | None = None) -> list[str]` — emits `station_started{station:"code", attempt}`. First mode (`feedback is None`): prompt = spec + plan; writes with `freeze_tests=False`. Fix mode: prompt = spec + plan + `files.read_tree(run.app_dir)` (read **before** clearing) + feedback; after the reply arrives calls `clear_source_files`, then writes with `freeze_tests=True`. Emits `files_written{station:"code", written, refused}`; for each refused test file emits `decision{text: "refused to overwrite frozen test <name>"}`. If no files parsed: emits `decision{text:"coder returned no files"}` and `station_finished{status:"failed"}`, returns `[]`; otherwise `station_finished{status:"passed"}` and returns `written`.
  - `SYSTEM` (code) requires the `=== FILE: path ===` format, every file in full, stdlib only, `main.py` entry point with `if __name__ == "__main__": main()`, tests import from the app's modules, tests never call `input()`; in fix mode: "you may not change test files; change the program so the tests pass".
  - `@dataclass TestResult: ok: bool; passed: int; failed: int; output: str; file: str`
  - `s4_test.run_tests(run: Run, attempt: int, timeout: int = config.PYTEST_TIMEOUT) -> TestResult` — emits `station_started{station:"test", attempt}`; runs `[sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]` with `cwd=run.app_dir`, `stdin=subprocess.DEVNULL`, `capture_output=True`, `text=True`, `encoding="utf-8"`, `errors="replace"`, `timeout=timeout`. Counts from the summary via regexes `(\d+) passed` and `(\d+) (failed|error)` (sum failed+errors). `ok` is `returncode == 0 and passed > 0` (exit code 5 "no tests collected" → not ok). On `TimeoutExpired`: `ok=False`, output `"TIMEOUT after <n>s"`. Saves output to `05-test-attempt-<attempt>.txt`; emits `tests_result{attempt, ok, passed, failed, file}` and `station_finished`.

- [ ] **Step 1: Write failing tests**

```python
GOOD = "=== FILE: main.py ===\ndef add(a, b):\n    return a + b\n=== FILE: test_main.py ===\nfrom main import add\ndef test_add():\n    assert add(2, 3) == 5\n"
BAD = GOOD.replace("return a + b", "return a - b")
HANG = "=== FILE: main.py ===\nx = 1\n=== FILE: test_main.py ===\ndef test_hang():\n    while True: pass\n"

def test_first_attempt_writes_all_files(tmp_path):
    run = Run.create("x", FakeLLM({"code": [GOOD]}), tmp_path, echo=False)
    assert sorted(s3_code.write_code(run, "spec", "plan", attempt=1)) == ["main.py", "test_main.py"]

def test_fix_mode_freezes_tests_and_replaces_source(tmp_path):
    weakened = "=== FILE: main.py ===\ndef add(a, b):\n    return a + b\n=== FILE: test_main.py ===\ndef test_add():\n    pass\n"
    fake = FakeLLM({"code": [BAD, weakened]})
    run = Run.create("x", fake, tmp_path, echo=False)
    s3_code.write_code(run, "spec", "plan", attempt=1)
    written = s3_code.write_code(run, "spec", "plan", attempt=2, feedback="1 failed")
    assert written == ["main.py"]
    assert "assert add(2, 3) == 5" in (run.app_dir / "test_main.py").read_text(encoding="utf-8")
    assert "1 failed" in fake.calls[-1][1] and "return a - b" in fake.calls[-1][1]
    assert any(e["type"] == "decision" and "test_main.py" in e["text"] for e in run.log.since(0))

def test_code_station_no_files_counts_as_failure(tmp_path):
    run = Run.create("x", FakeLLM({"code": ["I cannot do that"]}), tmp_path, echo=False)
    assert s3_code.write_code(run, "s", "p", attempt=1) == []
    assert run.log.since(0)[-1]["status"] == "failed"

def test_run_tests_pass_and_fail(tmp_path):
    run = Run.create("x", FakeLLM({"code": [GOOD]}), tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    r = s4_test.run_tests(run, attempt=1)
    assert (r.ok, r.passed, r.failed) == (True, 1, 0)
    (run.app_dir / "main.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    r2 = s4_test.run_tests(run, attempt=2)
    assert (r2.ok, r2.failed) == (False, 1)
    assert (run.run_dir / "05-test-attempt-2.txt").exists()

def test_run_tests_no_tests_is_not_ok(tmp_path):
    run = Run.create("x", FakeLLM({}), tmp_path, echo=False)
    (run.app_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    assert s4_test.run_tests(run, attempt=1).ok is False

def test_run_tests_times_out(tmp_path):
    run = Run.create("x", FakeLLM({"code": [HANG]}), tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    r = s4_test.run_tests(run, attempt=1, timeout=3)
    assert r.ok is False and "TIMEOUT" in r.output
```

- [ ] **Step 2: Run** `python -m pytest tests/test_stations_code_test.py -v` → FAIL.
- [ ] **Step 3: Implement** both stations per Interfaces.
- [ ] **Step 4: Run** → all pass.
- [ ] **Step 5: Commit** `git add stations tests && git commit -m "feat: code and test stations with frozen tests"`

---

### Task 7: Review and package stations

**Files:**
- Create: `stations/s5_review.py`, `stations/s6_package.py`, `tests/test_stations_review_package.py`

**Interfaces:**
- Produces:
  - `s5_review.review(run: Run, spec: str, test_output: str, round_no: int) -> tuple[str, str]` — returns `(verdict, review_text)`; verdict is `"APPROVE"` or `"CHANGES_REQUESTED"`, parsed from the **last** line matching `^VERDICT:\s*(APPROVE|CHANGES_REQUESTED)\s*$` (case-insensitive). No verdict line → `"CHANGES_REQUESTED"` plus `decision{text:"reviewer gave no verdict; treating as CHANGES_REQUESTED"}`. Saves `06-review-<round_no>.md`. Emits `station_started{station:"review", attempt: round_no}` / `station_finished` (status `passed` on APPROVE, `failed` otherwise). `SYSTEM` asks it to check each AC against the code and tests, list concrete required changes (if any), and end with the verdict line; it must only request changes for real defects against the spec, not style.
  - `s6_package.package(run: Run, spec: str) -> Path` — LLM station `"package"` writes the app README (what it is, how to run `python main.py`, how to test `python -m pytest`); saved to `app/README.md` (strip a surrounding ```` ``` ```` fence if the whole reply is fenced). Zips `app/` (excluding `__pycache__`, `.pytest_cache`) to `dist/<slug>.zip` where slug is the run folder name after the timestamp; returns the zip path. Emits `files_written{station:"package", written:["app/README.md", "dist/<slug>.zip"], refused:[]}`.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("reply,verdict", [
    ("ok\nVERDICT: APPROVE", "APPROVE"),
    ("VERDICT: APPROVE\nmore\nverdict: changes_requested", "CHANGES_REQUESTED"),
    ("no verdict here", "CHANGES_REQUESTED"),
])
def test_review_verdict_parsing(tmp_path, reply, verdict):
    run = Run.create("x", FakeLLM({"review": [reply]}), tmp_path, echo=False)
    assert s5_review.review(run, "spec", "1 passed", round_no=1)[0] == verdict
    assert (run.run_dir / "06-review-1.md").exists()

def test_package_writes_readme_and_zip(tmp_path):
    run = Run.create("expense splitter", FakeLLM({"package": ["# Expense splitter\nRun: python main.py"]}), tmp_path, echo=False)
    (run.app_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    zip_path = s6_package.package(run, "spec")
    assert zip_path.name.endswith("expense-splitter.zip")
    names = zipfile.ZipFile(zip_path).namelist()
    assert "main.py" in names and "README.md" in names
```

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → all pass.
- [ ] **Step 5: Commit** `git commit -m "feat: review and package stations"` (after `git add`).

---

### Task 8: Orchestrator and terminal CLI (`factory.py`)

**Files:**
- Create: `factory.py`, `tests/test_factory.py`

**Interfaces:**
- Consumes: all stations, `Run`, `config` limits, `llm.make_gemini_ask`, `llm.MissingKeyError`.
- Produces:
  - `HumanAsk = Callable[[str], str]` — given a blocker question, returns the person's answer.
  - `Checkpoint = Callable[[str], tuple[str, str]]` — opt-in spec approval: given spec text, returns `(decision, feedback)`, decision in `"approve" | "edit" | "stop"`.
  - `terminal_question(question: str) -> str` — prints `The factory is blocked and needs one answer:` + question, returns `input("> ")`.
  - `terminal_checkpoint(spec: str) -> tuple[str, str]` — prints spec, asks `Approve spec? [y]es / [n]o (stop) / [e]dit: `; on `e` asks `What should change? `.
  - `NO_HUMAN_FEEDBACK = "No human is available to answer. Make your best reasonable assumption, record it under Assumptions, and do not reply with BLOCKER."`
  - `build_until_green(run: Run, spec: str, plan: str, feedback: str | None) -> TestResult | None` — the test-gate loop: up to `MAX_TEST_ATTEMPTS` code→test attempts; attempt 1 uses `feedback` as given (None on the very first build), later attempts use feedback `"Tests failed:\n" + output`. Emits a `decision` after each failure: `"tests failed {failed}/{passed+failed} → back to coder, attempt {n+1} of {max}"`, or on the last failure `"tests still failing after {max} attempts"`. After a passing run copies `app/` to `app-last-passing/` (replacing it) and emits `decision{text:"tests passed → saved as last passing version"}`. Returns the passing `TestResult`, or `None`. Attempt numbers keep counting up across calls within one run (store a counter on `run`, e.g. `run.code_attempts`), so attempt files never overwrite each other.
  - `run_factory(request: str, ask: Ask, human: HumanAsk | None = None, approve_spec: Checkpoint | None = None, runs_dir: Path = config.RUNS_DIR, echo: bool = True, on_run_created: Callable[[Run], None] | None = None) -> str` — returns final status and emits `run_finished{status}`. Flow (spec §5.2): spec → **blocker handling**: while `blocker_question(spec)` is not None: if `human` is None or 2 questions were already asked → `decision("no human answer available → factory will assume")`, re-run spec with `NO_HUMAN_FEEDBACK`; else emit `checkpoint_waiting{kind:"question", question, file:"02-spec.md"}`, `answer = human(question)`, emit `checkpoint_answered{kind:"question", decision:"answered", feedback:answer}`, re-run spec with feedback `"Answer from the human: " + answer`. If the spec still starts with BLOCKER after the forced-assumption re-run → `decision("spec station could not proceed even with assumptions")` and end with status `BLOCKED`. → **optional approval** only when `approve_spec` is given: `checkpoint_waiting{kind:"approve_spec", question:"", file:"02-spec.md"}` → `checkpoint_answered{kind:"approve_spec", ...}` (edit → make_spec with feedback, ask again; stop → `STOPPED_BY_USER`) → plan → `build_until_green(feedback=None)` (None → `FAILED_TESTS`) → review round 1 → if CHANGES_REQUESTED and reworks left: `decision("reviewer requested changes → one rework round")`, `build_until_green(feedback=review_text)`; if that returns None: restore `app-last-passing/` into `app/`, `decision("rework broke the tests → restored last passing version")`, status `DELIVERED_WITH_REVIEW_NOTES`; else review round 2: APPROVE → `DELIVERED`, otherwise `DELIVERED_WITH_REVIEW_NOTES`. APPROVE in round 1 → `DELIVERED`. Package runs for both DELIVERED statuses. Also writes `factory-log.md` at the end: one line per event via `events.format_event`, then `Final status: <status>`. `on_run_created` is called right after `Run.create` (dashboard uses it).
  - `main(argv: list[str] | None = None) -> int` — argparse: positional `request` (optional), `--ui`, `--auto`, `--replay RUN_DIR`, `--speed FLOAT` (default 1.0), `--approve-spec` (passes `terminal_checkpoint` / dashboard approval as `approve_spec`), `--fake` (uses `tests.fakes.FakeLLM` with `tests.fakes.DEMO_REPLIES` instead of Gemini — no key needed; for rehearsing the UI). `DEMO_REPLIES` lives in `tests/fakes.py`: `{"spec": ["# Spec\nAC1: add works"], "plan": ["main.py, test_main.py"], "code": [BAD, GOOD], "review": ["Looks right.\nVERDICT: APPROVE"], "package": ["# Demo app\nRun: python main.py"]}`; `FakeLLM` must copy the lists so the constant is not mutated, and `--fake` adds a 1.5 s sleep per call so the dashboard is watchable. Terminal mode requires `request`; it passes `human=terminal_question`, or `human=None` with `--auto`. `--ui` and `--replay` dispatch to Tasks 9 and 10 (wire those branches in those tasks). Catches `MissingKeyError`: prints its message, returns 2. At start calls `sys.stdout.reconfigure(errors="replace")`.

- [ ] **Step 1: Write failing tests** in `tests/test_factory.py` (use `GOOD`/`BAD` from Task 6 — move them into `tests/fakes.py` as module constants first)

```python
def never_ask(question):
    raise AssertionError("factory asked a human without being blocked")

def run_with(tmp_path, replies, human=never_ask, approve_spec=None):
    status = factory.run_factory("expense splitter", FakeLLM(replies), human=human, approve_spec=approve_spec,
                                 runs_dir=tmp_path, echo=False)
    run_dir = next(tmp_path.iterdir())
    return status, run_dir, events.EventLog.load(run_dir / "events.jsonl")

BASE = {"spec": ["spec"], "plan": ["plan"], "package": ["# readme"]}

def test_happy_path_delivered(tmp_path):
    status, run_dir, ev = run_with(tmp_path, {**BASE, "code": [GOOD], "review": ["VERDICT: APPROVE"]})
    assert status == "DELIVERED" and ev[-1] == {**ev[-1], "type": "run_finished", "status": "DELIVERED"}
    assert any((run_dir / "dist").glob("*.zip")) and (run_dir / "factory-log.md").exists()

def test_test_gate_loops_back_then_passes(tmp_path):
    status, _, ev = run_with(tmp_path, {**BASE, "code": [BAD, GOOD], "review": ["VERDICT: APPROVE"]})
    assert status == "DELIVERED"
    assert any(e["type"] == "decision" and "attempt 2 of 3" in e["text"] for e in ev)

def test_three_failures_stop_with_failed_tests(tmp_path):
    status, run_dir, _ = run_with(tmp_path, {**BASE, "code": [BAD, BAD, BAD]})
    assert status == "FAILED_TESTS" and not (run_dir / "dist").exists()

def test_review_rework_then_approve(tmp_path):
    status, _, _ = run_with(tmp_path, {**BASE, "code": [GOOD, GOOD], "review": ["VERDICT: CHANGES_REQUESTED", "VERDICT: APPROVE"]})
    assert status == "DELIVERED"

def test_rework_breaks_tests_restores_last_passing(tmp_path):
    status, run_dir, _ = run_with(tmp_path, {**BASE, "code": [GOOD, BAD, BAD, BAD], "review": ["VERDICT: CHANGES_REQUESTED"]})
    assert status == "DELIVERED_WITH_REVIEW_NOTES"
    assert "return a + b" in (run_dir / "app" / "main.py").read_text(encoding="utf-8")

def test_second_changes_requested_still_delivers_with_notes(tmp_path):
    status, _, _ = run_with(tmp_path, {**BASE, "code": [GOOD, GOOD], "review": ["VERDICT: CHANGES_REQUESTED"] * 2})
    assert status == "DELIVERED_WITH_REVIEW_NOTES"

def test_no_human_pause_by_default(tmp_path):
    status, _, ev = run_with(tmp_path, {**BASE, "code": [GOOD], "review": ["VERDICT: APPROVE"]})  # never_ask would raise
    assert status == "DELIVERED" and not any(e["type"] == "checkpoint_waiting" for e in ev)

def test_blocker_asks_human_once_then_continues(tmp_path):
    asked = []
    status, _, ev = run_with(tmp_path, {**BASE, "spec": ["BLOCKER: Which game?", "spec"], "code": [GOOD],
                                        "review": ["VERDICT: APPROVE"]},
                             human=lambda q: asked.append(q) or "tic tac toe")
    assert status == "DELIVERED" and asked == ["Which game?"]
    assert [e["feedback"] for e in ev if e["type"] == "checkpoint_answered"] == ["tic tac toe"]

def test_blocker_without_human_makes_assumption(tmp_path):
    fake = FakeLLM({**BASE, "spec": ["BLOCKER: Which game?", "spec"], "code": [GOOD], "review": ["VERDICT: APPROVE"]})
    status = factory.run_factory("make something", fake, human=None, runs_dir=tmp_path, echo=False)
    assert status == "DELIVERED"
    assert factory.NO_HUMAN_FEEDBACK in [p for s, p in fake.calls if s == "spec"][1]

def test_blocker_twice_without_human_ends_blocked(tmp_path):
    status, _, _ = run_with(tmp_path, {"spec": ["BLOCKER: a?", "BLOCKER: b?"]}, human=None)
    assert status == "BLOCKED"

def test_opt_in_approval_stop(tmp_path):
    status, _, _ = run_with(tmp_path, {"spec": ["spec"]}, approve_spec=lambda s: ("stop", ""))
    assert status == "STOPPED_BY_USER"

def test_opt_in_approval_edit_reruns_spec(tmp_path):
    answers = iter([("edit", "add currency"), ("approve", "")])
    status, _, ev = run_with(tmp_path, {**BASE, "spec": ["v1", "v2"], "code": [GOOD], "review": ["VERDICT: APPROVE"]},
                             approve_spec=lambda s: next(answers))
    assert status == "DELIVERED"
    assert [e["decision"] for e in ev if e["type"] == "checkpoint_answered"] == ["edit", "approve"]

def test_main_without_key_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(config, "get_api_key", lambda *a, **k: None)
    assert factory.main(["hello"]) == 2
    assert ".env" in capsys.readouterr().out
```

- [ ] **Step 2: Run** `python -m pytest tests/test_factory.py -v` → FAIL.
- [ ] **Step 3: Implement `factory.py`** per Interfaces.
- [ ] **Step 4: Run** `python -m pytest tests -v` → all pass.
- [ ] **Step 5: Commit** `git add factory.py tests && git commit -m "feat: orchestrator with test and review gates, terminal CLI"`

---

### Task 9: Dashboard (`dashboard.py`, `ui/index.html`)

**Files:**
- Create: `dashboard.py`, `ui/index.html`, `tests/test_dashboard.py`
- Modify: `factory.py` (`main`: `--ui` branch)

**Interfaces:**
- Consumes: `factory.run_factory`, `Run`, `EventLog`, `files.safe_path`.
- Produces:
  - `class Dashboard` with `__init__(self, start_run: Callable[[str, "Dashboard"], None])`, attributes `log: EventLog | None`, `run_dir: Path | None`, `running: bool`, `replay: bool`; methods `checkpoint(self, spec: str) -> tuple[str, str]` (opt-in spec approval) and `ask_human(self, question: str) -> str` (blocker question; returns the `feedback` field), both blocking on one `queue.Queue` until `POST /api/checkpoint`, `attach(self, run: Run) -> None` (sets `log`, `run_dir`), `serve(self, host: str, port: int) -> ThreadingHTTPServer` (starts in a daemon thread, returns the server).
  - HTTP API (all JSON except `/`):
    - `GET /` → `ui/index.html`.
    - `GET /api/state` → `{"running": bool, "replay": bool, "default_request": "an expense splitter: enter who paid what, it prints who owes whom"}`.
    - `GET /api/events?since=N` → `{"events": [...]}` (`[]` when no run yet).
    - `GET /api/file?path=REL` → `{"path", "content"}` from `run_dir` via `safe_path`; unsafe path → 400; missing → 404.
    - `POST /api/start {request}` → 202 and starts `start_run(request, dashboard)` in a thread with `running=True` (reset to False when it returns); if already running → 409 `{"error": "a run is already in progress"}`; empty request → 400.
    - `POST /api/checkpoint {decision, feedback}` → 200, puts the answer on the queue.
  - `factory.main --ui`: builds `ask = make_gemini_ask()` (MissingKeyError → exit 2 before serving), `start_run = lambda req, d: run_factory(req, ask, human=None if --auto else d.ask_human, approve_spec=d.checkpoint if --approve-spec else None, on_run_created=d.attach)`, serves on `config.UI_HOST/UI_PORT`, opens `webbrowser`, and if a request was given on the command line starts it immediately; then blocks until Ctrl+C. Port in use → print `"port 8765 is busy — close the other factory window or change UI_PORT in config.py"` and return 1.
- `ui/index.html` (single file, inline CSS/JS, no external resources): request box pre-filled from `/api/state` + Start button; row of 7 boxes (Request, Spec, Plan, Code, Test, Review, Package) with states waiting/running/passed/failed and attempt badge; a loop-back arrow under Code→Test with a counter that increments on each `decision` containing "back to coder", and a second counter for review reworks; details panel opened by clicking a box, with tabs Prompt / AI reply / Files / Test output loaded through `/api/file` from that station's latest `llm_call`, `files_written` and `tests_result` events (Prompt and AI reply are the `## System`/`## Prompt` and `## Reply` parts of the llm-calls file); checkpoint panel shown on `checkpoint_waiting` and hidden on `checkpoint_answered` — for kind `question`: a highlighted "Factory is blocked" panel with the question, an answer box and Send (posts `{decision:"answered", feedback}`); for kind `approve_spec`: spec text + Approve / Request changes with textbox / Stop; decision feed (newest at bottom, timestamps HH:MM:SS); final status banner on `run_finished`, colour per status; a "REPLAY" badge when `run_started.replay` is true. Polls `/api/events?since=<count>` every 1000 ms and rebuilds all state from events (so a refresh shows the same picture). Base font ≥ 18px for projectors.

- [ ] **Step 1: Write failing tests** in `tests/test_dashboard.py` (start server on port 0, read the real port from `server.server_address`, call with `urllib.request`)

```python
def test_events_empty_before_run(server_url): assert get_json(server_url + "/api/events?since=0") == {"events": []}

def test_start_runs_and_events_flow(server_url, dash):
    assert post_json(server_url + "/api/start", {"request": "x"})[0] == 202
    wait_until(lambda: not dash.running)
    types = [e["type"] for e in get_json(server_url + "/api/events?since=0")["events"]]
    assert types[0] == "run_started" and types[-1] == "run_finished"

def test_start_while_running_returns_409(tmp_path):
    release = threading.Event()
    d = dashboard.Dashboard(start_run=lambda req, d: release.wait(5))
    url = serve(d)
    assert post_json(url + "/api/start", {"request": "a"})[0] == 202
    assert post_json(url + "/api/start", {"request": "b"})[0] == 409
    release.set()

def test_checkpoint_post_unblocks(tmp_path):
    got = []
    d = dashboard.Dashboard(start_run=lambda req, d: got.append(d.checkpoint("spec")))
    url = serve(d)
    post_json(url + "/api/start", {"request": "a"})
    post_json(url + "/api/checkpoint", {"decision": "approve", "feedback": ""})
    wait_until(lambda: got == [("approve", "")])

def test_file_endpoint_rejects_traversal(server_url, dash):
    post_json(server_url + "/api/start", {"request": "x"}); wait_until(lambda: not dash.running)
    assert get_status(server_url + "/api/file?path=../../secret") == 400
    assert get_json(server_url + "/api/file?path=02-spec.md")["content"] == "spec"

def test_index_served(server_url): assert b"<html" in get_raw(server_url + "/").lower()
```

Helpers in the test file: `serve(d) -> str` (port 0, returns base URL), `get_json`, `get_raw`, `get_status`, `post_json -> (status, body)` (catching `HTTPError` to return its code), `wait_until(pred, timeout=10)`. The `dash` fixture: `Dashboard(start_run=lambda req, d: factory.run_factory(req, FakeLLM(DEMO_REPLIES), human=None, runs_dir=tmp_path, echo=False, on_run_created=d.attach))`; `server_url` serves it.

- [ ] **Step 2: Run** `python -m pytest tests/test_dashboard.py -v` → FAIL.
- [ ] **Step 3: Implement `dashboard.py`, `ui/index.html`, `--ui` branch.**
- [ ] **Step 4: Run** `python -m pytest tests -v` → all pass.
- [ ] **Step 5: Manual check with the fake LLM:** run `python factory.py --ui --fake`, click Start (no other clicks). Expected in the browser: boxes go running→passed in order, Code/Test show the loop counter at 1, feed shows "attempt 2 of 3", banner says DELIVERED, clicking Code shows the prompt/reply. Refresh mid-run → same picture.
- [ ] **Step 6: Commit** `git add dashboard.py ui factory.py tests && git commit -m "feat: live browser dashboard"`

---

### Task 10: Replay (`replay.py`)

**Files:**
- Create: `replay.py`, `tests/test_replay.py`
- Modify: `factory.py` (`main`: `--replay` branch, with and without `--ui`)

**Interfaces:**
- Consumes: `EventLog`, `Checkpoint`, `Dashboard.attach`-like fields.
- Produces:
  - `replay_gaps(events: list[dict], speed: float, cap: float = 3.0) -> list[float]` — seconds to wait before each event: `0` for the first, then `min((t_i - t_{i-1}) / speed, cap)`.
  - `replay(run_dir: Path, log: EventLog, speed: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> str` — loads `run_dir/events.jsonl`, re-emits each event's data (without `i`/`t`) into `log`, with `replay=True` forced on `run_started`; never pauses for a person (recorded answers are simply re-emitted). Returns the recorded final status. Missing `events.jsonl` → `FileNotFoundError` with a message naming the folder. The source folder is never written to.
  - `factory.main --replay DIR`: terminal mode → `EventLog(None, echo=True)`; with `--ui` → dashboard whose `start_run` ignores the request text and runs `replay`, with `run_dir = DIR` and `replay=True` (no key required).

- [ ] **Step 1: Write failing tests**

```python
def test_gaps_scaled_and_capped():
    ev = [{"t": 0.0}, {"t": 2.0}, {"t": 12.0}]
    assert replay.replay_gaps(ev, speed=2) == [0, 1.0, 3.0]

def test_replay_reemits_without_pausing(tmp_path):
    factory.run_factory("x", FakeLLM(DEMO_REPLIES), human=None, runs_dir=tmp_path, echo=False)
    run_dir = next(tmp_path.iterdir())
    out = events.EventLog(None, echo=False)
    result = replay.replay(run_dir, out, sleep=lambda s: None)
    assert result == "DELIVERED"
    assert out.since(0)[0]["replay"] is True
    assert [e["type"] for e in out.since(0)] == [e["type"] for e in events.EventLog.load(run_dir / "events.jsonl")]

def test_replay_missing_folder(tmp_path):
    with pytest.raises(FileNotFoundError, match=str(tmp_path.name)):
        replay.replay(tmp_path, events.EventLog(None, echo=False))
```

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** `replay.py` and the `--replay` branches. **Step 4: Run** `python -m pytest tests -v` → all pass.
- [ ] **Step 5: Manual check:** `python factory.py --replay runs/<a run made by --fake> --ui --speed 2` → dashboard replays end to end with the REPLAY badge, without pausing.
- [ ] **Step 6: Commit** `git add replay.py factory.py tests && git commit -m "feat: replay mode"`

---

### Task 11: Docs, real Gemini run, recorded demo

**Files:**
- Create: `README.md`, `LEARN.md`, `demo-runs/expense-splitter/` (copied run)
- Modify: `config.py` (`MODEL` if needed)

- [ ] **Step 1: Confirm model.** With the user's key (already in `.env`), list models through the OpenAI-compatible endpoint (`client.models.list()`), printing only ids. Pick the current free-tier Flash model; update `config.MODEL` if the placeholder is not listed. Never print the key.
- [ ] **Step 2: README.md** — what it is (one paragraph), install (`pip install -r requirements.txt`), key setup (`.env` with `Gemini_API_Key=...` or `GEMINI_API_KEY`), the four commands (`python factory.py "<request>"`, `--ui`, `--auto`, `--replay demo-runs/expense-splitter --ui`), where outputs go, how to run the generated app (`cd runs/<id>/app && python main.py`), and two warnings: free tier may use prompts for training so never send client or company code; generated code runs on your machine — glance at it first.
- [ ] **Step 3: LEARN.md** — guided tour per spec §5.6: one run, then open the run folder file by file in order (`01-request.md` … `factory-log.md`, `llm-calls/`); table mapping stations to real roles (spec→product manager/BA, plan→tech lead, code→developer, test→CI, review→code reviewer, package→release engineer); explain the two gates, frozen tests, last-passing restore, autonomy with assumptions and the blocker question (plus opt-in `--approve-spec`), and the event stream that powers terminal/dashboard/replay; a 10-minute demo script (open dashboard, start expense splitter, show the Assumptions the spec station made on its own, narrate the loop, click into Code to show the prompt, run the app at the end; fallback: replay); "ideas to extend" list.
- [ ] **Step 4: Real run:** `python factory.py --auto "an expense splitter: enter who paid what, it prints who owes whom"`. Expected: final line `RUN FINISHED: DELIVERED` (or `DELIVERED_WITH_REVIEW_NOTES`); then `cd runs/<id>/app && python -m pytest -q` passes and `python main.py` runs. If it ends `FAILED_TESTS`, read the attempt files and adjust station prompts, re-run (at most 3 real runs to stay inside free-tier limits).
- [ ] **Step 5: Live UI check:** `python factory.py --ui`, start the default request, watch it run to the banner with no clicks needed.
- [ ] **Step 6: Record demo:** copy the best real run folder to `demo-runs/expense-splitter/` (no `.env`, no key in any file — verify with `git grep -i -n "<first 6 chars of key>"` returning nothing; do not print the key itself). Check `python factory.py --replay demo-runs/expense-splitter --ui` plays end to end.
- [ ] **Step 7: Full test suite:** `python -m pytest -v` → all pass.
- [ ] **Step 8: Commit** `git add README.md LEARN.md demo-runs config.py && git commit -m "docs: README, LEARN guide and recorded demo run"`
