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
## Baseline
## Risks
"""


@dataclass
class CodebaseInfo:
    commands: dict = field(default_factory=dict)
    languages: dict[str, int] = field(default_factory=dict)
    tests_available: bool = False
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

def _run_baseline(run: RunV2, commands: dict) -> tuple[bool, int, int, set[str], bool, bool, str]:
    """Install, test and lint once.

    Returns (tests_available, passed, failed, failing, lint_available, lint_clean, summary).
    """
    t = run.settings.timeouts
    for note in ensure_private_registry(run.repo, run.settings.npm.scope, run.settings.npm.registry):
        run.log.emit("decision", text=f"private npm registry: {note}")
        if note.startswith("added"):
            try:
                commit_paths(run.repo, [".npmrc"], "chore: project .npmrc for the private npm registry")
            except Exception as error:  # the file stays; install still reads it
                run.log.emit("decision", text=f"could not commit .npmrc ({str(error)[-150:]})")
    if commands.get("install"):
        res = run_cmd(commands["install"], run.repo, t.install_s)
        if not res.ok:
            run.log.emit("decision", text=f"install failed ({'timed out' if res.timed_out else res.code}) → "
                                          "continuing anyway, trying tests")
    tests_available, passed, failed, failing = False, 0, 0, set()
    summary = "no test command"
    if commands.get("test"):
        res = run_cmd(commands["test"], run.repo, t.test_s)
        counts = parse_test_counts(res.output)
        tests_available = not res.timed_out and (counts is not None or res.code == 0)
        if tests_available:
            passed, failed = counts or (0, 0)
            failing = failing_test_ids(res.output)
            summary = f"{passed} passed, {failed} failed"
            run.log.emit("decision", text=f"baseline: {summary}")
        else:
            reason = "timed out" if res.timed_out else f"exit code {res.code}, unrecognised output"
            summary = f"tests not runnable ({reason})"
            run.log.emit("decision", text=f"baseline: {summary} → continuing without tests")
    else:
        run.log.emit("decision", text="no test command found → continuing without tests")
    lint_available, lint_clean = False, True
    if commands.get("lint"):
        res = run_cmd(commands["lint"], run.repo, t.lint_s)
        missing = res.code in (127, 9009) or re.search(r"not recognized|not found", res.output, re.I)
        lint_available = not res.timed_out and res.code is not None and not missing
        lint_clean = res.ok
        run.log.emit("decision", text=f"lint: {'clean' if res.ok else 'has existing findings'}"
                                      if lint_available else "lint unavailable (timed out or tool missing) → skipping lint")
    return tests_available, passed, failed, failing, lint_available, lint_clean, summary


# ------------------------------------------------------------ prompt

def _build_prompt(repo: Path, files: list[str], languages: dict, commands: dict,
                  baseline: str, repo_map: str) -> str:
    manifests = sorted((f for f in files if _is_manifest(f)), key=lambda f: (f.count("/"), f))[:MAX_MANIFESTS]
    tests = [f for f in files if TEST_FILE.search(f)][:MAX_TEST_FILES]
    manifest_text = "\n\n".join(
        f"--- {m} ---\n" + "\n".join(line[:MANIFEST_LINE_CHARS] for line in _head(repo / m, MANIFEST_LINES).splitlines())
        for m in manifests)
    top_languages = list(languages.items())[:LANGUAGES_SHOWN]
    # Most valuable first; every section is clipped on its own so none can crowd out another.
    parts = [
        ("Detected commands", "\n".join(f"{k}: {v or '(none)'}" for k, v in commands.items())),
        ("Baseline", baseline),
        ("Languages (files per extension)", ", ".join(f"{k}: {v}" for k, v in top_languages)),
        ("File tree", _tree_text(files)),
        ("Manifests", _clip(manifest_text, MANIFEST_CHARS)),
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

    tests_available, passed, failed, failing, lint_available, lint_clean, baseline = _run_baseline(run, commands)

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

    info = CodebaseInfo(commands=commands, languages=languages, tests_available=tests_available,
                        baseline_passed=passed, baseline_failed=failed, baseline_failing=failing,
                        lint_available=lint_available, baseline_lint_ok=lint_clean, notes=notes,
                        standards=standards)
    run.save("codebase.json", info.to_json())
    return info
