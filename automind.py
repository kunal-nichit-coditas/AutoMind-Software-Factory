"""AutoMind v2 command line: point the factory at an existing repo and a problem, and walk away.

    python automind.py ui [--config factory.toml] [--port 8765] [--no-browser]
    python automind.py run --repo <git URL or path> --problem <file|URL|text> [--fork] [--config factory.toml]
                           [--ui [--port 8765] [--no-browser]] [--auto] [--fresh] [--fake]
    python automind.py change-request --repo <path> "also support division"
    python automind.py replay <repo>/factory-logs [--ui] [--speed 2]

With `--ui` the run starts at once and the live dashboard (`ui/automind.html`) follows it in the
browser; it stays open after the run until Ctrl+C. `ui` opens the Setup & Start page (`ui/setup.html`)
instead: model, key and reporting settings, a connection test, then repo + problem and Start; the run
itself is the same as `run --ui` (see `prepare_run`).
"""
from __future__ import annotations

import argparse
import errno
import json
import shutil
import stat
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import config
import events
from factory import positive_float, terminal_question
from v2.awake import keep_awake
from v2.engine import AiderEngine
from v2.inbox import ChangeInbox, submit_to_repo
from v2.llm_roles import make_role_ask
from v2.metrics import metrics
from v2.orchestrator import run_v2
from v2.reporter import Reporter
from v2.resume import find_interrupted
from v2.repo import GitError, GitHub, current_branch, git, prepare_workspace
from v2.runctx2 import RunV2
from v2.settings import ROLES, Settings, load_settings
from v2.tasks import Task
from v2.usage_proxy import UsageProxy

ROOT = Path(__file__).resolve().parent
WORKSPACES = ROOT / "workspaces"
PROBLEM_FETCH_TIMEOUT_S = 30
FAKE_DELAY_S = 1.0  # per scripted model call with --fake, so a person can follow along
FAKE_PROBLEM = "Add a mul(a, b) function to calc.py that multiplies two numbers."
FAKE_CHANGE_REQUEST = "Also add div(a, b)"  # the rehearsal's change request: post it on the page mid-run
INTERRUPTED = "Final status: CRASHED (interrupted)"
EXIT_INTERRUPTED = 130  # the usual exit code after Ctrl+C


# ---------------------------------------------------------------- inputs

def read_problem(value: str) -> str:
    """`--problem` is an http(s) URL (fetched), a path to a file, or the problem text itself."""
    if value.startswith(("http://", "https://")):
        with urllib.request.urlopen(value, timeout=PROBLEM_FETCH_TIMEOUT_S) as response:
            return response.read().decode("utf-8", errors="replace")
    try:
        path = Path(value)
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):  # text that cannot be a path
        pass
    return value


def missing_model_config(settings: Settings, config_path: Path) -> str | None:
    """A clear message when a role has no model or its API key is not set; None when all is well."""
    for role in ROLES:
        try:
            model = settings.role(role)
        except KeyError:
            return (f"No model configured for role '{role}' in {config_path}. "
                    "Copy factory.example.toml to factory.toml and fill in [models.default] (or one per role).")
        if not config.get_env(model.key_env):
            return (f"API key {model.key_env} (for role '{role}') is not set. Put it in .env "
                    f"(e.g. OPENWEIGHT_API_KEY=...) or the environment; see {config_path}.")
    return None


def same_model_warning(settings: Settings) -> str | None:
    """A note when the reviewer is the coder's own model: it tends to miss its own mistakes. Not an error."""
    coder, reviewer = settings.role("coder"), settings.role("reviewer")
    if coder.model.lower() != reviewer.model.lower():
        return None
    return (f"Warning: the coder and the reviewer use the same model ({coder.model}), so the review is not "
            "independent. Give [models.reviewer] another provider (see factory.example.toml).")


def looks_like_a_missing_folder(repo: str) -> bool:
    """An absolute or ./-relative path that does not exist (a URL or `owner/name` is left to git)."""
    if "://" in repo or repo.startswith("git@"):
        return False
    path = Path(repo)
    return (path.is_absolute() or repo.startswith((".", "~"))) and not path.expanduser().is_dir()


def uncommitted_changes(repo: Path) -> bool:
    """True when the repo has work a task's clean-up would throw away (the factory's own folder aside)."""
    return git(["status", "--porcelain", "--", ".", ":(exclude)factory-logs"], repo, check=False) != ""


# ---------------------------------------------------------------- run

def cmd_run(args: argparse.Namespace) -> int:
    if args.fake:
        return run_fake(args)
    if not args.repo or not args.problem:
        print("run needs --repo and --problem (or --fake for a scripted practice run)")
        return 2
    try:
        prepared = prepare_run(Path(args.config), args.repo, args.fork, lambda: read_problem(args.problem),
                               args.change_url, resume=not args.fresh)
    except RunRefused as error:
        print(error)
        return 2
    return launch(args, prepared.repo, prepared.problem, prepared.settings, prepared.execute,
                  terminal_human=terminal_question)


class RunRefused(Exception):
    """A real run that cannot start; the message says why (printed by the CLI, shown by the setup page)."""


@dataclass
class PreparedRun:
    repo: Path
    problem: str
    settings: Settings
    execute: Callable  # execute(human, on_run_created) -> final status


def prepare_run(config_path: Path, repo_arg: str, fork: bool, get_problem: Callable[[], str],
                change_url: str = "", resume: bool = True) -> PreparedRun:
    """Everything a real run needs before it starts, shared by `run` and the setup page's Start.

    Checks the model settings (before the repo is touched), reads the problem, prepares the repo (clone or
    fork) and refuses a dirty working tree or a factory branch, unless a killed run left it on its task branch and
    this run continues it. Raises RunRefused with a readable reason.
    """
    try:
        settings = load_settings(config_path)
    except (OSError, ValueError) as error:  # tomllib.TOMLDecodeError is a ValueError
        raise RunRefused(f"could not read {config_path}: {error}") from None
    problem_message = missing_model_config(settings, config_path)
    if problem_message:
        raise RunRefused(problem_message)
    try:
        problem = get_problem()
    except OSError as error:  # an unreachable URL (urllib's errors are OSErrors)
        raise RunRefused(f"could not fetch the problem statement: {error}") from None

    if looks_like_a_missing_folder(repo_arg):  # otherwise git would try to clone it
        raise RunRefused(f"could not prepare the repo: no such folder: {repo_arg}")
    try:
        repo = prepare_workspace(repo_arg, fork, WORKSPACES)
        dirty = uncommitted_changes(repo)
        branch = current_branch(repo)
        # only on a factory task branch: a dirty default branch may hold a person's work, which is never discarded
        killed = resume and branch.startswith("automind/task-") and find_interrupted(repo, problem)[0] is not None
    except GitError as error:
        raise RunRefused(f"could not prepare the repo: {error}") from None
    if killed:
        print(f"Continuing the interrupted run in {repo}; the unfinished task on {branch} is started again.", flush=True)
    if dirty and not killed:
        raise RunRefused(f"{repo} has uncommitted changes; commit or stash them first "
                         "(the factory cleans the working tree).")
    if branch.startswith("automind/") and not killed:
        raise RunRefused(f"{repo} is on the factory branch {branch}; check out the default branch first "
                         "(e.g. git checkout main) so the new run does not build on top of an old one.")
    warning = same_model_warning(settings)
    if warning:
        print(warning, flush=True)

    def execute(human, on_run_created) -> str:
        proxy = UsageProxy({role: settings.chain(role) for role in ROLES}, events.EventLog(None, echo=False))
        with keep_awake(print):
            proxy.start()
            try:
                asks = {role: make_role_ask(proxy, role, settings.role(role).model) for role in ROLES}
                github = GitHub() if settings.git.use_github_prs else None
                return run_v2(repo, problem, settings, asks, AiderEngine(settings, proxy), github,
                              human=human, reporter=make_reporter(settings), proxy=proxy,
                              change_url=change_url, on_run_created=on_run_created, resume=resume)
            finally:
                proxy.stop()

    return PreparedRun(repo, problem, settings, execute)


def make_reporter(settings: Settings) -> Reporter | None:
    """The progress reporter when `[report] url` is set; otherwise None (nothing is reported)."""
    return Reporter(settings) if settings.report.url else None


# The smoke test needs no network: no virtualenv, the factory's own python (a blank value would not override).
FAKE_COMMANDS = {"install": "python --version", "test": "python -m pytest -q", "lint": ""}


def run_fake(args: argparse.Namespace) -> int:
    """A scripted rehearsal: a fresh practice repo, a fake model and a fake coder. No keys, no network.

    With --ui, post FAKE_CHANGE_REQUEST ("Also add div(a, b)") on the page before the first task ends:
    the fake planner adds task T02 "Add div" and the fake coder completes it.
    """
    repo = make_practice_repo(WORKSPACES / "fake-practice")
    asks = {role: _slowed(ask) for role, ask in fake_asks().items()}
    settings = load_settings(Path(args.config)) if args.config and Path(args.config).exists() else Settings()
    settings.git.merge_final = True
    settings.commands = {**FAKE_COMMANDS, **{k: v for k, v in settings.commands.items() if v}}  # never a venv
    problem = read_problem(args.problem) if args.problem else FAKE_PROBLEM

    def execute(human, on_run_created) -> str:
        return run_v2(repo, problem, settings, asks, fake_engine(), github=None, human=human,
                      on_run_created=on_run_created)

    return launch(args, repo, problem, settings, execute, terminal_human=None)


def launch(args: argparse.Namespace, repo: Path, problem: str, settings: Settings, execute,
           terminal_human) -> int:
    """Run headless (asking `terminal_human` on a blocker), or with `--ui` in front of the live dashboard.

    `execute(human, on_run_created)` runs the factory and returns its final status.
    """
    if args.ui:
        return run_with_dashboard(args, repo, problem, settings, execute)
    try:
        status = execute(None if args.auto else headless_human(terminal_human), None)
    except KeyboardInterrupt:  # the run already wrote its CRASHED report
        print(INTERRUPTED)
        return EXIT_INTERRUPTED
    print_outcome(repo, status)
    return 0 if status == "DONE" else 1


def headless_human(terminal_human):
    """Ask on the terminal only when someone can type there (stdin is a TTY); otherwise nobody: assume."""
    stdin = sys.stdin
    return terminal_human if stdin is not None and stdin.isatty() else None


def print_outcome(repo: Path, status: str) -> None:
    """The final status and where to read this run's report (it is committed on the run's branch)."""
    branches = git(["branch", "--list", "automind/run-*", "--sort=-committerdate", "--format=%(refname:short)"],
                   repo, check=False).splitlines()
    where = f"git show {branches[0]}:factory-logs/REPORT.md" if branches else str(repo / "factory-logs" / "REPORT.md")
    print(f"Final status: {status}  (report: {where})")


def make_practice_repo(folder: Path) -> Path:
    """Recreate the practice repo (a tiny calculator with tests) under `folder`."""
    from tests.v2.fixtures import make_python_repo

    if folder.exists():
        if sys.version_info >= (3, 12):  # git marks some object files read-only
            shutil.rmtree(folder, onexc=_make_writable_and_retry)
        else:
            shutil.rmtree(folder, onerror=_make_writable_and_retry)
    return make_python_repo(folder)


def _make_writable_and_retry(function, path, _error) -> None:
    Path(path).chmod(stat.S_IWRITE)
    function(path)


def fake_asks() -> dict:
    """One scripted model for every role, replying per station."""
    import json

    from tests.fakes import FakeLLM

    spec = ("## Goal\nAdd mul(a, b) to calc.py.\n\n## Acceptance criteria\n1. AC1: mul(2, 3) returns 6\n\n"
            "## Assumptions\n- Integers only.\n\n## Out of scope\n- Division.\n")
    plan = json.dumps([{"id": "T01", "title": "Add mul", "goal": "Add mul(a, b) to calc.py with a test.",
                        "files_to_edit": ["calc.py", "test_mul.py"], "files_to_read": ["calc.py"],
                        "acs": ["AC1"], "test_expectation": "test_mul in test_mul.py", "no_test": False,
                        "depends_on": []}])
    change = json.dumps({  # the reply to the rehearsal's change request ("Also add div(a, b)")
        "spec": spec + "\n## Change requests\n- CR: add div(a, b)\n",
        "summary": "Added div(a, b) as one new task; the mul work is unchanged.",
        "ops": {"keep": ["T01"], "add": [{
            "title": "Add div", "goal": "Add div(a, b) to calc.py with a test.",
            "files_to_edit": ["calc.py", "test_div.py"], "files_to_read": ["calc.py"], "acs": [],
            "test_expectation": "test_div in test_div.py", "no_test": False, "depends_on": []}]}})
    fake = FakeLLM({
        "scout": ["## Overview\nA tiny calculator.\n## Conventions\nsnake_case; pytest tests in test_*.py\n"],
        "spec": [spec], "plan": [plan], "change": [change],
        "review": ["The change is correct and tested.\nVERDICT: APPROVE"] * 2,  # one per task
        "accept": ['{"AC1": true, "notes": "mul(2, 3) == 6 is tested"}'],
    })
    return {role: fake for role in ROLES}


def fake_engine():
    from tests.v2.fake_engine import FakeEngine

    code = ("def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n\n\n"
            "def mul(a, b):\n    return a * b\n")
    test = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    with_div = code + "\n\ndef div(a, b):\n    return a / b\n"
    div_test = "from calc import div\n\n\ndef test_div():\n    assert div(6, 3) == 2\n"
    return FakeEngine({"T01": [{"calc.py": code, "test_mul.py": test}],
                       "T02": [{"calc.py": with_div, "test_div.py": div_test}]})  # after "Also add div(a, b)"


def _slowed(ask):
    def slowed(station: str, system: str, prompt: str) -> str:
        time.sleep(FAKE_DELAY_S)
        return ask(station, system, prompt)
    return slowed


# ---------------------------------------------------------------- live dashboard

def run_with_dashboard(args: argparse.Namespace, repo: Path, problem: str, settings: Settings, execute) -> int:
    """Serve the AutoMind page, then run the factory in this thread (so Ctrl+C still reaches it).

    The page shows the run as it happens, takes change requests and answers blocker questions.
    After the run the page stays up with the final picture until Ctrl+C.
    """
    from dashboard import Dashboard

    dash = Dashboard(None, page="automind.html")
    server = open_dashboard(dash, args)
    if server is None:
        return 1
    try:
        try:
            status = run_on_dashboard(dash, repo, problem, settings, execute, auto=args.auto)
        except KeyboardInterrupt:  # the run already wrote its CRASHED report
            print(INTERRUPTED)
            return EXIT_INTERRUPTED
        print_outcome(repo, status)
        print("The dashboard stays open with the final picture; press Ctrl+C to stop it.", flush=True)
        wait_for_ctrl_c()
    finally:
        server.shutdown()
    return 0 if status == "DONE" else 1


def run_on_dashboard(dash, repo: Path, problem: str, settings: Settings, execute, auto: bool) -> str:
    """Run the factory in this thread in front of `dash` (already serving); returns the final status.

    The page follows the run, takes change requests and (unless `auto`) answers blocker questions.
    """
    live: dict = {}  # filled by the run: its change inbox and its final status

    def start_run(_problem: str, dash) -> None:
        def created(run: RunV2, inbox: ChangeInbox) -> None:
            live["inbox"] = inbox
            dash.attach_v2(run)

        human = None if auto else (lambda question: ask_on_page(dash, question))
        live["status"] = execute(human, created)

    dash.start_run = start_run
    dash.inbox_submit = lambda text: live["inbox"].submit(text, "dashboard")
    dash.metrics_fn = lambda: dashboard_metrics(dash, settings)
    dash.default_request = problem  # shown read-only at the top of the page
    dash.run_here(problem)  # a crash is printed by the dashboard and leaves no status
    return live.get("status", "CRASHED")


def ask_on_page(dash, question: str) -> str | None:
    """A blocker question for the person at the dashboard; waits up to 10 min for the answer typed on the page.

    (The run then records the answer as a `human_input` event.) No answer in time: None, so the run assumes.
    """
    dash.log.emit("checkpoint_waiting", kind="question", question=question, file="02-spec.md")
    answer = dash.ask_human(question)
    if answer is None:
        dash.log.emit("checkpoint_answered", kind="question", answered=False)  # the page hides the answer box
        dash.log.emit("decision", text="no answer within 10 min → assuming")
    return answer


def dashboard_metrics(dash, settings: Settings) -> dict:
    """`v2.metrics` for the page: the clock stops at `run_finished`; a replay uses events only."""
    recorded = dash.events_since(0)["events"]
    if not recorded:
        return {}
    finished = next((e["t"] for e in recorded if e["type"] == "run_finished"), None)
    tasks = None if dash.replay else read_task_list(dash.run_dir)
    return metrics(recorded, settings, finished or time.time(), tasks)


def read_task_list(factory_dir: Path | None) -> list[Task] | None:
    """The tasks in `factory-logs/tasks.json` (pending ones included), or None before the plan exists."""
    try:
        return [Task(**item) for item in json.loads((factory_dir / "tasks.json").read_text(encoding="utf-8"))]
    except (OSError, TypeError, ValueError):
        return None


def open_dashboard(dash, args: argparse.Namespace):
    """Start the web server (and the browser unless `--no-browser`); None when the port is busy."""
    import webbrowser

    try:
        server = dash.serve(config.UI_HOST, args.port)
    except OSError as error:
        if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
            print(f"port {args.port} is busy: close the other dashboard or pick another with --port")
        else:
            print(f"could not start the dashboard on {config.UI_HOST}:{args.port}: {error}")
        return None
    url = f"http://{config.UI_HOST}:{server.server_address[1]}/"
    print(f"Dashboard: {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    return server


def wait_for_ctrl_c() -> None:
    """Keep the process (and so the dashboard) alive until the person presses Ctrl+C."""
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping the dashboard.")


# ---------------------------------------------------------------- the Setup & Start page

def cmd_ui(args: argparse.Namespace) -> int:
    """Serve the setup page; each Start on it runs here, on the main thread (so Ctrl+C reaches the run)."""
    from dashboard import Dashboard
    from v2.setup_ui import SetupService

    setup = SetupService(Path(args.config).absolute(), env_path=config.ROOT / ".env",
                         inputs_dir=config.ROOT / "runs-input", example_path=config.ROOT / "factory.example.toml")
    dash = Dashboard(None, page="automind.html", setup=setup)
    server = open_dashboard(dash, args)
    if server is None:
        return 1
    print("Fill in the settings on the page, test the connection, then press Start. Ctrl+C stops.", flush=True)
    last = ""
    try:
        while True:
            try:
                request = next_start_request(setup)
            except KeyboardInterrupt:
                print("Stopping the dashboard.")
                return 0 if last in ("", "DONE") else 1
            try:
                last = start_from_page(dash, setup, request, Path(args.config)) or last
            except StoppedBeforeRun:
                print("Stopped before the run started.")
                return EXIT_INTERRUPTED
            except KeyboardInterrupt:  # the run already wrote its CRASHED report
                print(INTERRUPTED)
                return EXIT_INTERRUPTED
            except Exception as error:  # the page shows it; the page stays up for another Start
                message = f"the run could not start: {type(error).__name__}: {error}"
                print(message)
                setup.finish(error=message)
    finally:
        server.shutdown()


class StoppedBeforeRun(KeyboardInterrupt):
    """Ctrl+C while the page's repo was being prepared: no run existed, so there is no CRASHED report."""


def next_start_request(setup):
    """Wait for the page's Start in short steps, so Ctrl+C is noticed at once (also on Windows)."""
    while True:
        request = setup.next_start(timeout=0.5)
        if request is not None:
            return request


def start_from_page(dash, setup, request, config_path: Path) -> str:
    """Run what the page asked for, exactly as `run --ui` would; "" when the run was refused (shown on the page)."""
    setup.set_phase("preparing")
    print(f"Start from the page: {request.repo} (problem statement saved as {request.problem_file})", flush=True)
    try:
        prepared = prepare_run(config_path, request.repo, request.fork, lambda: request.problem)
    except RunRefused as error:
        print(error)
        setup.finish(error=str(error))
        return ""
    except KeyboardInterrupt:
        setup.finish(error="stopped before the run started")
        raise StoppedBeforeRun from None
    setup.set_phase("running")
    status = "CRASHED"
    try:
        status = run_on_dashboard(dash, prepared.repo, prepared.problem, prepared.settings, prepared.execute,
                                  auto=request.auto)
    finally:
        setup.finish(status=status)
    print_outcome(prepared.repo, status)
    print("The page shows the final picture; open /setup there to start another run, or press Ctrl+C.", flush=True)
    return status


# ---------------------------------------------------------------- change request, replay

def cmd_change_request(args: argparse.Namespace) -> int:
    cr_id = submit_to_repo(Path(args.repo), args.text)
    print(f"Submitted {cr_id}; the factory applies it before its next task.")
    return 0


def replay_folder(path: Path) -> Path:
    """The folder holding the events to replay: a run folder as given, else the repo's latest run.

    `<repo>` → its live log if there is one, else the newest `factory-logs/runs/<id>/`.
    """
    path = Path(path)
    if (path / "events.jsonl").is_file():
        return path
    factory = path if path.name == "factory-logs" else path / "factory-logs"
    if (factory / "events.jsonl").is_file():
        return factory
    runs = sorted((factory / "runs").glob("*/events.jsonl"), key=lambda p: p.stat().st_mtime)
    return runs[-1].parent if runs else path


def cmd_replay(args: argparse.Namespace) -> int:
    """Replay a run's events in the terminal (a run folder, `<repo>/factory-logs` or the repo may be given)."""
    from replay import replay

    folder = replay_folder(Path(args.dir))
    if args.ui:
        return replay_with_dashboard(args, folder)
    try:
        status = replay(folder, events.EventLog(None, echo=True), args.speed)
    except FileNotFoundError as error:
        print(error)
        return 1
    print(f"Final status: {status}")
    return 0 if status == "DONE" else 1


def replay_with_dashboard(args: argparse.Namespace, folder: Path) -> int:
    """Play a recorded run back on the AutoMind page (REPLAY badge; no models, nothing waits for a person)."""
    from dashboard import Dashboard
    from replay import replay

    if not (folder / "events.jsonl").is_file():
        print(f"no events.jsonl in {folder} - is it a run folder?")
        return 1
    # Files (spec, tasks, reviews, ...) are read from the repo's factory-logs/, also for a runs/<id>/ snapshot.
    factory_dir = folder.parent.parent if folder.parent.name == "runs" else folder
    settings = load_settings(Path(args.config)) if Path(args.config).is_file() else Settings()
    result: dict = {}

    def start_run(_request: str, dash: Dashboard) -> None:
        dash.attach_replay(events.EventLog(None, echo=True), factory_dir)
        result["status"] = replay(folder, dash.log, args.speed)

    dash = Dashboard(start_run, page="automind.html", metrics=lambda: dashboard_metrics(dash, settings))
    problem_file = factory_dir / "problem.md"
    dash.default_request = problem_file.read_text(encoding="utf-8").strip() if problem_file.is_file() else ""
    server = open_dashboard(dash, args)
    if server is None:
        return 1
    try:
        dash.run_here("replay")
        status = result.get("status", "")
        print(f"Final status: {status}")
        print("The dashboard stays open with the final picture; press Ctrl+C to stop it.", flush=True)
        wait_for_ctrl_c()
    finally:
        server.shutdown()
    return 0 if status == "DONE" else 1


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    if getattr(sys.stdout, "reconfigure", None):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="AutoMind: an AI software factory for existing repos.")
    sub = parser.add_subparsers(dest="command", required=True)

    ui = sub.add_parser("ui", help="open the Setup & Start page (settings, key, connection test, Start)")
    ui.add_argument("--config", default="factory.toml", help="settings file the page reads and writes")
    ui.add_argument("--port", type=int, default=config.UI_PORT, help=f"page port (default {config.UI_PORT})")
    ui.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    ui.set_defaults(handler=cmd_ui)

    run = sub.add_parser("run", help="run the factory on a repo")
    run.add_argument("--repo", help="git URL or local path")
    run.add_argument("--problem", help="problem statement: a file, an http(s) URL or the text itself")
    run.add_argument("--fork", action="store_true", help="fork a GitHub repo (gh) instead of cloning it")
    run.add_argument("--config", default="factory.toml", help="settings file (default factory.toml)")
    run.add_argument("--ui", action="store_true", help="show the live dashboard")
    run.add_argument("--port", type=int, default=config.UI_PORT, help=f"dashboard port (default {config.UI_PORT})")
    run.add_argument("--no-browser", action="store_true", help="with --ui: do not open a browser window")
    run.add_argument("--auto", action="store_true", help="never ask a human; assume instead")
    run.add_argument("--fresh", action="store_true",
                     help="start from zero even when an interrupted run for the same problem could be continued")
    run.add_argument("--fake", action="store_true", help="scripted rehearsal on a practice repo (no models)")
    run.add_argument("--change-url", default="", help="an http(s) URL polled for change requests "
                                                      "(default: [inbox] poll_url in the config)")
    run.set_defaults(handler=cmd_run)

    change = sub.add_parser("change-request", help="send a change request to a running factory")
    change.add_argument("--repo", required=True, help="the repo the factory is working on")
    change.add_argument("text", help="what should change")
    change.set_defaults(handler=cmd_change_request)

    replay_cmd = sub.add_parser("replay", help="replay a finished run",
                                description="Replay a finished run. With --ui the page reads the spec, tasks, "
                                            "reviews and report from the repo's current factory-logs/ folder, so "
                                            "replaying an older runs/<id>/ snapshot shows the latest run's files.")
    replay_cmd.add_argument("dir", help="a run folder (<repo>/factory-logs/runs/<id>), <repo>/factory-logs or the repo")
    replay_cmd.add_argument("--ui", action="store_true", help="replay in the dashboard")
    replay_cmd.add_argument("--speed", type=positive_float, default=1.0, help="replay speed (more than 0)")
    replay_cmd.add_argument("--port", type=int, default=config.UI_PORT, help=f"dashboard port (default {config.UI_PORT})")
    replay_cmd.add_argument("--no-browser", action="store_true", help="with --ui: do not open a browser window")
    replay_cmd.add_argument("--config", default="factory.toml", help="settings file, for model prices (optional)")
    replay_cmd.set_defaults(handler=cmd_replay)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
