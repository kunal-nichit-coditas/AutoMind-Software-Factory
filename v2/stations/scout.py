"""Scout station: read the codebase before touching it.

Deterministic part first (file tree, languages, manifests, commands, a baseline test run),
then one LLM call that turns those facts into `factory-logs/01-codebase.md`.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from v2.commands import detect_commands, ensure_private_registry, failing_test_ids, parse_test_counts, run_cmd
from v2.repo import commit_paths, git
from v2.runctx2 import RunV2
from v2.stations.repair import propose_commands
from v2.standards import detect_applicable, load_standards, scout_section, standards_dir

MAX_TREE_PATHS = 400
MAX_TEST_FILES = 50
MAX_MANIFESTS = 4
MANIFEST_LINES = 60
README_LINES = 80
PROMPT_CHARS = 24_000  # free models have small contexts; each section has its own budget below
TREE_CHARS = 6000
MANIFEST_CHARS = 6000
MANIFEST_LINE_CHARS = 300
README_CHARS = 3000
TEST_FILES_CHARS = 2000
REPO_MAP_CHARS = 6000
LANGUAGES_SHOWN = 15
CI_CHARS = 4000
FAILURE_CHARS = 3000  # of a failing command's output, for the repair and the scout prompt
MAX_REPAIRS = 2  # rounds of model-proposed install/test commands when the tests do not run
BASELINE_DIR = "baseline"  # factory-logs/baseline/: the full install, test and lint output
NO_TEST_COMMAND = "the project has no test command"
NO_TESTS_YET = re.compile(r"no tests? (ran|found)|no test files found|no tests to run", re.I)
CI_FILE = re.compile(r"^(\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|azure-pipelines\.yml|\.circleci/config\.yml"
                     r"|\.travis\.yml|Jenkinsfile)$")

MANIFEST_NAMES = ("package.json", "pyproject.toml", "setup.py", "go.mod", "pom.xml", "Cargo.toml", "Makefile")
MANIFEST_PATTERNS = (re.compile(r"requirements.*\.txt$"), re.compile(r"build\.gradle.*$"),
                     re.compile(r".*\.csproj$"))
TEST_FILE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.(py|go)$|[^/]*\.(test|spec)\.[jt]sx?$|[^/]*Tests?\.java$)")

SYSTEM = """You are the Scout of a software factory. You read facts about an existing codebase and write
short, concrete notes that later stages (spec, plan, coder) rely on. Be specific: name real files and
commands from the facts given; never invent files. If something is unknown, say so.

Reply in markdown with exactly these sections, in this order:
## Overview
## Architecture
## Key modules
## Conventions   (naming, style, test layout)
## Where this kind of change goes
## Commands
## Baseline   (when the tests do not run: the cause, from the output given)
## Risks
"""


@dataclass
class CodebaseInfo:
    commands: dict = field(default_factory=dict)
    languages: dict[str, int] = field(default_factory=dict)
    tests_available: bool = False
    tests_problem: str = ""  # why the tests could not run at the baseline (or NO_TEST_COMMAND)
    baseline_passed: int = 0
    baseline_failed: int = 0
    baseline_failing: set[str] = field(default_factory=set)
    lint_available: bool = False
    baseline_lint_ok: bool = True  # lint was clean before we started, so it must stay clean
    notes: str = ""
    standards: list[str] = field(default_factory=list)  # ids of the project standards that apply
    advisory: dict[str, list[str]] = field(default_factory=dict)  # standard id -> violation terms the problem asked for

    def conventions(self, limit: int = 3000) -> str:
        """The `## Conventions` section of the notes (01-codebase.md), else the notes' head; at most `limit` chars."""
        match = re.search(r"^##[ \t]*Conventions\b.*?(?=^##[ \t]|\Z)", self.notes or "", re.M | re.S)
        text = match.group(0) if match else (self.notes or "")
        return text.strip()[:limit].strip()

    def to_json(self) -> str:
        data = asdict(self)
        data["baseline_failing"] = sorted(self.baseline_failing)
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "CodebaseInfo":
        """Read `to_json`'s output back; raises ValueError/TypeError when it is not that."""
        data = json.loads(text)
        info = cls(**data)
        info.baseline_failing = set(info.baseline_failing)
        return info

    @classmethod
    def load(cls, factory_dir: Path) -> "CodebaseInfo | None":
        """The run's `codebase.json`; None when it is missing or unreadable."""
        try:
            return cls.from_json((factory_dir / "codebase.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None


# ------------------------------------------------------------ deterministic facts

def _list_files(repo: Path) -> list[str]:
    return [line for line in git(["ls-files"], repo, check=False).splitlines() if line]


def _tree_text(files: list[str]) -> str:
    """The file list, or (when it would not fit the budget) file counts per top directory."""
    full = "\n".join(files)
    if len(full) <= TREE_CHARS and len(files) <= MAX_TREE_PATHS:
        return full
    per_dir = Counter(f.split("/")[0] if "/" in f else "(root)" for f in files)
    counts = "\n".join(f"{name}: {n} files" for name, n in per_dir.most_common())
    return _clip(f"{len(files)} files; per top-level directory:\n{counts}", TREE_CHARS)


def _clip(text: str, limit: int) -> str:
    """Cut text to `limit` chars, marking the cut."""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... (truncated)"


def _language_counts(files: list[str]) -> dict[str, int]:
    return dict(Counter(Path(f).suffix.lower() or "(none)" for f in files).most_common())


def _is_manifest(path: str) -> bool:
    name = Path(path).name
    return name in MANIFEST_NAMES or any(p.match(name) for p in MANIFEST_PATTERNS)


def _head(path: Path, lines: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[:lines])


def _readme(repo: Path, files: list[str]) -> str:
    for f in files:
        if "/" not in f and f.lower().startswith("readme"):
            return _head(repo / f, README_LINES)
    return ""


# ------------------------------------------------------------ baseline

@dataclass
class SuiteRun:
    """One run of the project's test command. `usable`: it ran, and its result means something."""
    usable: bool
    ok: bool = False
    passed: int = 0
    failed: int = 0
    failing: set[str] = field(default_factory=set)
    counted: bool = False  # the output had pass/fail counts
    reason: str = ""  # why it is not usable
    output: str = ""


def run_suite(run: RunV2, command: str, save_as: str = "", env: dict | None = None) -> SuiteRun:
    """Run the test command. Not usable: it timed out, its output is not recognised, or nothing passed and no
    failing test has a name (every test file fails to load: a setup problem, not a test result)."""
    save_to = run.factory_dir / BASELINE_DIR / f"{save_as}.txt" if save_as else None
    res = run_cmd(command, run.repo, run.settings.timeouts.test_s, env, save_to)
    counts = parse_test_counts(res.output)
    suite = SuiteRun(usable=False, ok=res.ok, counted=bool(counts and sum(counts)), output=res.output,
                     failing=failing_test_ids(res.output))
    suite.passed, suite.failed = counts or (0, 0)
    if res.timed_out:
        suite.reason = "timed out"
    elif not res.ok and counts is None:
        suite.reason = f"exit code {res.code}, unrecognised output"
    elif not res.ok and not suite.passed and not suite.failing:
        suite.reason = f"exit code {res.code}, no test could be loaded"
    suite.usable = not suite.reason
    return suite


def _install(run: RunV2, command: str, save_as: str) -> str:
    """Run the install command; returns what went wrong ("" when it worked or there is none)."""
    if not command:
        return ""
    res = run_cmd(command, run.repo, run.settings.timeouts.install_s,
                  save_to=run.factory_dir / BASELINE_DIR / f"{save_as}.txt")
    if res.ok:
        return ""
    problem = "timed out" if res.timed_out else str(res.code)
    run.log.emit("decision", text=f"install failed ({problem}) → continuing anyway, trying tests")
    return f"install `{command}` failed ({problem}):\n{res.output[-FAILURE_CHARS:]}"


def _failure(install_problem: str, command: str, suite: SuiteRun) -> str:
    """The end of the failing output, for the repair and for Scout's notes."""
    tests = f"tests `{command}`: {suite.reason}\n{suite.output[-FAILURE_CHARS:]}"
    return f"{install_problem}\n\n{tests}" if install_problem else tests


def _repair(run: RunV2, commands: dict, failure: str, facts: str) -> tuple[SuiteRun | None, str]:
    """At most MAX_REPAIRS rounds of model-proposed commands. On success `commands` is updated in place and the
    working test run is returned; otherwise (None, the last failure)."""
    tried = dict(commands)
    for number in range(1, MAX_REPAIRS + 1):
        if run.deadline_passed():
            break
        proposal, refusal = propose_commands(run, tried, failure, facts)
        if refusal:
            failure = f"{refusal}\n\n{failure}"
        if not proposal:
            if refusal:
                continue
            break
        working_install = tried.get("install", "")
        tried.update(proposal)
        for key, command in proposal.items():
            run.log.emit("decision", text=f"baseline repair {number}/{MAX_REPAIRS}: trying {key} command: {command}")
        problem = _install(run, proposal.get("install", ""), f"install-repair-{number}")
        suite = run_suite(run, tried["test"], f"test-repair-{number}")
        if suite.usable and suite.counted:  # without counts any command that exits 0 would look like passing tests
            run.log.emit("decision", text=f"baseline repair {number}/{MAX_REPAIRS}: the tests run now → "
                                          "using these commands from here on")
            commands.update(tried)
            if problem:  # the tests run without it: do not keep an install command that fails
                commands["install"] = working_install
            return suite, ""
        suite.reason = suite.reason or "the output shows no pass/fail counts"
        run.log.emit("decision", text=f"baseline repair {number}/{MAX_REPAIRS}: still not runnable ({suite.reason})")
        failure = _failure(problem, tried["test"], suite)
    return None, failure


def _run_baseline(run: RunV2, commands: dict, facts: str) -> tuple[CodebaseInfo, str]:
    """Install, test (repairing the commands when the tests do not run) and lint once; the full outputs go to
    `factory-logs/baseline/`. Returns the facts found and a summary for the scout prompt."""
    for old in (run.factory_dir / BASELINE_DIR).glob("*.txt"):  # a previous run's outputs
        old.unlink(missing_ok=True)
    for note in ensure_private_registry(run.repo, run.settings.npm.scope, run.settings.npm.registry):
        run.log.emit("decision", text=f"private npm registry: {note}")
        if note.startswith("added"):
            try:
                commit_paths(run.repo, [".npmrc"], "chore: project .npmrc for the private npm registry")
            except Exception as error:  # the file stays; install still reads it
                run.log.emit("decision", text=f"could not commit .npmrc ({str(error)[-150:]})")

    info = CodebaseInfo(commands=commands)
    install_problem = _install(run, commands.get("install", ""), "install")
    if commands.get("test"):
        suite = run_suite(run, commands["test"], "test")
        failure = ""
        if not suite.usable:
            run.log.emit("decision", text=f"baseline: tests not runnable ({suite.reason})")
            failure = _failure(install_problem, commands["test"], suite)
            if not NO_TESTS_YET.search(suite.output):  # an empty suite needs tests, not other commands
                repaired, failure = _repair(run, commands, failure, facts)
                suite = repaired or suite
        if suite.usable:
            info.tests_available = True
            info.baseline_passed, info.baseline_failed = suite.passed, suite.failed
            info.baseline_failing = suite.failing
            summary = f"{suite.passed} passed, {suite.failed} failed"
            run.log.emit("decision", text=f"baseline: {summary}")
        else:
            info.tests_problem = suite.reason
            summary = f"tests not runnable ({suite.reason}). Name the likely cause in your notes.\n\n{failure}"
            run.log.emit("decision", text=f"baseline: tests not runnable ({suite.reason}) → continuing without tests; "
                                          "this run cannot end as DONE unless they run at Accept")
    else:
        info.tests_problem = summary = NO_TEST_COMMAND
        run.log.emit("decision", text="no test command found → continuing without tests")
    _lint_baseline(run, info)
    return info, summary


def _lint_baseline(run: RunV2, info: CodebaseInfo) -> None:
    if not info.commands.get("lint"):
        return
    res = run_cmd(info.commands["lint"], run.repo, run.settings.timeouts.lint_s,
                  save_to=run.factory_dir / BASELINE_DIR / "lint.txt")
    missing = res.code in (127, 9009) or re.search(r"not recognized|not found", res.output, re.I)
    info.lint_available = not res.timed_out and res.code is not None and not missing
    info.baseline_lint_ok = res.ok
    run.log.emit("decision", text=f"lint: {'clean' if res.ok else 'has existing findings'}"
                                  if info.lint_available else "lint unavailable (timed out or tool missing) → skipping lint")


def dependencies_missing(repo: Path, commands: dict) -> bool:
    """Is what the install command provides (virtualenv, node_modules, running containers) not there (any more)?"""
    install, test = commands.get("install", ""), commands.get("test", "")
    return ((".venv" in f"{install} {test}" and not (repo / ".venv").is_dir())
            or ((repo / "package.json").is_file() and not (repo / "node_modules").is_dir())
            or "docker compose up" in install)  # containers do not survive a reboot


def refresh_baseline(run: RunV2, info: CodebaseInfo) -> None:
    """A resumed run without its dependencies: install and test again.

    The original baseline numbers stay: by now the repo holds the factory's own work, and a test that work broke
    must not count as "already failing"."""
    now, _ = _run_baseline(run, info.commands, _project_facts(run.repo, _list_files(run.repo)))
    if now.tests_available and not info.tests_available:
        if now.baseline_failed:
            now.tests_available = False
            now.tests_problem = f"{now.baseline_failed} test(s) fail and no earlier baseline tells which are old"
        else:
            info.baseline_passed = now.baseline_passed
    info.tests_available = now.tests_available
    info.tests_problem = now.tests_problem or info.tests_problem  # an old problem stays: tasks were built without tests
    run.save("codebase.json", info.to_json())


# ------------------------------------------------------------ prompt

def _manifest_text(repo: Path, files: list[str]) -> str:
    manifests = sorted((f for f in files if _is_manifest(f)), key=lambda f: (f.count("/"), f))[:MAX_MANIFESTS]
    text = "\n\n".join(
        f"--- {m} ---\n" + "\n".join(line[:MANIFEST_LINE_CHARS] for line in _head(repo / m, MANIFEST_LINES).splitlines())
        for m in manifests)
    return _clip(text, MANIFEST_CHARS)


def _project_facts(repo: Path, files: list[str]) -> str:
    """What the repair needs to know about the repo: manifests, README head and the CI workflow (it runs the tests)."""
    ci = "\n\n".join(f"--- {f} ---\n{_head(repo / f, 200)}" for f in [f for f in files if CI_FILE.match(f)][:2])
    return (f"## Manifests\n{_manifest_text(repo, files) or '(none)'}\n\n"
            f"## README (head)\n{_clip(_readme(repo, files), README_CHARS) or '(none)'}\n\n"
            f"## CI workflow\n{_clip(ci, CI_CHARS) or '(none)'}")


def _build_prompt(repo: Path, files: list[str], languages: dict, commands: dict,
                  baseline: str, repo_map: str) -> str:
    tests = [f for f in files if TEST_FILE.search(f)][:MAX_TEST_FILES]
    top_languages = list(languages.items())[:LANGUAGES_SHOWN]
    # Most valuable first; every section is clipped on its own so none can crowd out another.
    parts = [
        ("Detected commands", "\n".join(f"{k}: {v or '(none)'}" for k, v in commands.items())),
        ("Baseline", baseline),
        ("Languages (files per extension)", ", ".join(f"{k}: {v}" for k, v in top_languages)),
        ("File tree", _tree_text(files)),
        ("Manifests", _manifest_text(repo, files)),
        ("README (head)", _clip(_readme(repo, files), README_CHARS)),
        ("Test files", _clip("\n".join(tests) or "(none found)", TEST_FILES_CHARS)),
        ("Repo map", _clip(repo_map or "(not available)", REPO_MAP_CHARS)),
    ]
    sections = [f"## {title}\n{body}" for title, body in parts]
    return "\n\n".join(sections)[:PROMPT_CHARS]


# ------------------------------------------------------------ station

def scout(run: RunV2, engine=None, problem: str = "") -> CodebaseInfo:
    """Read the repo, run the baseline, find applicable project standards, ask the model for notes; save 01-codebase.md and codebase.json."""
    run.log.emit("stage", name="scout")
    files = _list_files(run.repo)
    languages = _language_counts(files)
    commands = detect_commands(run.repo, run.settings.commands)
    for key in ("install", "test", "lint"):
        if commands.get(key):
            run.log.emit("decision", text=f"detected {key} command: {commands[key]}")

    info, baseline = _run_baseline(run, commands, _project_facts(run.repo, files))

    repo_map = ""
    if engine is not None:
        try:
            repo_map = engine.repo_map(run) or ""
        except Exception as exc:  # the map is a nice-to-have
            run.log.emit("decision", text=f"repo map unavailable ({exc}) → skipping it")

    prompt = _build_prompt(run.repo, files, languages, commands, baseline, repo_map)
    notes = run.call("scout", "scout", SYSTEM, prompt)
    standards, section = [], ""
    if run.settings.standards.enabled:
        loaded = load_standards(standards_dir(run.settings), run.log)
        standards = detect_applicable(loaded, run.repo, files, problem)
        section = scout_section([s for s in loaded if s.id in standards], run.repo, files)
        run.log.emit("decision", text=f"project standards that apply: {', '.join(standards) or 'none'}")
    if section:
        notes = notes.rstrip() + "\n\n" + section
    run.save("01-codebase.md", notes)

    info.languages, info.notes, info.standards = languages, notes, standards
    run.save("codebase.json", info.to_json())
    return info
