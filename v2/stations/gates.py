"""Deterministic gates: checks every task's change must pass before any AI review.

In order: protected paths are reverted, the change must not be empty (nor consist of empty files), existing tests
must not be deleted, lint must not get worse, tests must not gain new failures or
disappear (compared with Scout's baseline), a code task must add or change a test, and the
change must not ADD something an applicable project standard forbids (e.g. another login library).
The result says why it failed, in words the coder can act on in its next attempt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from v2.commands import failing_test_ids, parse_test_counts, run_cmd
from v2.engine import EMPTY_MARKERS, changed_files
from v2.repo import exclude_locally, revert_paths, tracked_files, working_change
from v2.standards import applicable_standards, enforced, find_violations
from v2.runctx2 import RunV2
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task

# Test-runner configuration: changing it could switch tests off, so it is protected too.
TEST_CONFIG = ("pytest.ini", "conftest.py", "setup.cfg", "tox.ini", "jest.config.*", "vitest.config.*", ".mocharc*")
# The coder may never change these (any of them is allowed when the task lists the path).
PROTECTED = ("factory-logs/", ".github/", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
             "Cargo.lock", "go.sum", *TEST_CONFIG)
# Caches and reports that running tests or lint leaves behind; never part of a task's change.
TOOL_CACHES = ["__pycache__/", "*.pyc", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", "node_modules/",
               ".coverage", "coverage/", "htmlcov/", "junit*.xml", ".nyc_output/", ".venv/"]
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
# test_x.py, tests.py, x_test.go, x.test.js, x.spec.ts, CalcTest.java (but not latest.py)
TEST_NAME = re.compile(r"^(test_|tests?\.|spec_)|[._-](test|tests|spec)\.|[A-Za-z0-9](Test|Tests|Spec)\.")
OUTPUT_TAIL = 3000
# Fix attempts rewrite files within the same second; cached Python bytecode could then hide the change.
GATE_ENV = {"PYTHONDONTWRITEBYTECODE": "1"}


@dataclass
class GateResult:
    ok: bool
    lint_ok: bool = True
    tests_ok: bool = True
    tests_run: bool = False  # tests were really executed; without it, `tests_ok` only means "nothing blocks"
    new_failures: list[str] = field(default_factory=list)
    test_touched: bool = False
    protected_touched: list[str] = field(default_factory=list)
    tests_counts: tuple[int, int] | None = None  # (passed, failed) when the test output had counts
    standards_ok: bool = True
    standards_violations: list[str] = field(default_factory=list)
    output: str = ""  # what went wrong, written for the coder's next attempt
    summary: str = ""  # one line for the event stream, the review and the PR body


def looks_like_test(path: str) -> bool:
    """True for test files by name, or for anything under a tests/, test/, __tests__/ or spec/ folder."""
    parts = PurePosixPath(path).parts
    if any(part in TEST_DIRS for part in parts[:-1]):
        return True
    return bool(TEST_NAME.search(parts[-1])) if parts else False


def is_protected(path: str, task: Task) -> bool:
    """Factory files, CI config, lockfiles and test-runner config are off limits unless the task lists the path."""
    if path in task.files_to_edit:
        return False
    name = PurePosixPath(path).name
    for rule in PROTECTED:
        if rule.endswith("/"):
            if path.startswith(rule):
                return True
        elif fnmatch(name, rule):
            return True
    return False


def _is_blank(path: Path) -> bool:
    """True for a file with nothing but whitespace in it."""
    return path.is_file() and not path.read_bytes().strip()


def _tail(text: str) -> str:
    return text if len(text) <= OUTPUT_TAIL else "...\n" + text[-OUTPUT_TAIL:]


LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml")


SCHEMA_PATH = re.compile(r"(^|/)(drizzle|migrations?|db|schema)(/|\.|$)|schema\.[jt]s$|\.sql$", re.I)


def _db_steps(install: str) -> str:
    """The database part of the install command (`docker compose up ... && <tool> run db:...`), or ""."""
    start = install.find("docker compose")
    return install[start:] if start != -1 and " run db:" in install[start:] else ""


def _unfrozen(install: str) -> str:
    """The install command allowed to update the lockfile (a task added a dependency)."""
    return install.replace(" --frozen-lockfile", "").replace("npm ci", "npm install").replace(" --immutable", "")


def run_gates(run: RunV2, task: Task, info: CodebaseInfo, base: str) -> GateResult:
    """Check the task's uncommitted change against `base` (the commit the task branch started from)."""
    exclude_locally(run.repo, TOOL_CACHES)
    result = GateResult(ok=False)

    # --- Gate 1: protected paths are put back the way they were --------------------------------
    changed = changed_files(run.repo)
    manifest_changed = any(PurePosixPath(p).name == "package.json" for p in changed)
    result.protected_touched = [p for p in changed if is_protected(p, task)
                                and not (manifest_changed and PurePosixPath(p).name in LOCKFILES)]
    if result.protected_touched:
        revert_paths(run.repo, base, result.protected_touched)
        for path in result.protected_touched:
            run.log.emit("decision", text=f"{task.id}: reverted protected path {path} (not in files_to_edit)")
        changed = [p for p in changed if p not in result.protected_touched]

    # --- Gate 2: there must be a change at all ----------------------------------------------------
    if not changed:
        result.output = "no changes: the edit produced an empty diff (after reverting protected paths)."
        return _finish(run, task, result, "no changes")
    blank = [p for p in changed if _is_blank(Path(run.repo) / p)]
    if len(blank) == len(changed):
        result.output = f"no real change: every changed file is empty ({', '.join(blank)}). Write the implementation."
        return _finish(run, task, result, "no real change")
    empty = [p for p in blank if PurePosixPath(p).name not in EMPTY_MARKERS]

    problems = []
    if empty:
        problems.append(f"These files are empty: {', '.join(empty)}. Write their complete content "
                        "(or delete a file that is not needed).")
    if manifest_changed and info.commands.get("install"):  # a new dependency: install it (lockfile updated)
        install = _unfrozen(info.commands["install"])
        res = run_cmd(install, run.repo, run.settings.timeouts.install_s)
        run.log.emit("decision", text=f"{task.id}: package.json changed → reinstalled ({'ok' if res.ok else 'FAILED'})")
        if not res.ok:
            problems.append(f"Install failed after the package.json change (`{install}`):\n{_tail(res.output)}")
    db_steps = _db_steps(info.commands.get("install", ""))
    if db_steps and not manifest_changed and any(SCHEMA_PATH.search(p) for p in changed):
        res = run_cmd(db_steps, run.repo, run.settings.timeouts.install_s)  # migrate / reset before the tests
        run.log.emit("decision", text=f"{task.id}: database schema or migration changed → `{db_steps}` "
                                      f"({'ok' if res.ok else 'FAILED'})")
        if not res.ok:
            problems.append(f"Database step failed after the schema change (`{db_steps}`):\n{_tail(res.output)}")
    if result.protected_touched:
        problems.append("These paths are protected and were reverted; do not edit them: "
                        + ", ".join(result.protected_touched))

    # --- Gate 3: existing test files may not be deleted --------------------------------------------
    present = [p for p in changed if (Path(run.repo) / p).is_file()]
    at_base = set(tracked_files(run.repo, base))
    deleted_tests = [p for p in changed if p not in present and p in at_base and looks_like_test(p)
                     and p not in task.files_to_edit]
    if deleted_tests:
        problems.append("deleted existing test file(s): " + ", ".join(deleted_tests) + ". Keep existing tests.")

    # --- Gate 4: lint must not get worse ---------------------------------------------------------
    lint_blocks = False
    if info.lint_available and info.commands.get("lint"):
        lint = run_cmd(info.commands["lint"], run.repo, run.settings.timeouts.lint_s, GATE_ENV)
        result.lint_ok = lint.ok
        if not lint.ok and info.baseline_lint_ok:
            lint_blocks = True
            problems.append(f"Lint failed (`{info.commands['lint']}`):\n{_tail(lint.output)}")
        elif not lint.ok:
            run.log.emit("decision", text=f"{task.id}: baseline lint already failing → lint is not a blocker")

    # --- Gate 5: no new test failures, no tests gone, compared with the baseline -----------------
    test_required = info.tests_available and not task.no_test
    if info.tests_available:
        result.tests_ok, reason, output = check_tests(run, info, result)
        if not result.tests_ok:
            problems.append(f"Tests failed ({reason}):\n{_tail(output)}")
    else:
        run.log.emit("decision", text=f"{task.id}: tests unavailable → lint + review only")

    # --- Gate 6: a code task adds or changes a (non-empty) test -----------------------------------
    result.test_touched = any(looks_like_test(p) and p not in blank for p in present)
    if test_required and not result.test_touched:
        problems.append("no test was added or changed: add or update a test for this task "
                        f"({task.test_expectation or 'cover the acceptance criteria'}).")

    # --- Gate 7: applicable project standards (only what the change ADDS is checked) ----------------
    standards = applicable_standards(info, run.settings, run.log)
    if standards:
        _, diff = working_change(run.repo, base)
        found = find_violations(enforced(standards, info.advisory), diff)  # requested terms: review only
        result.standards_violations = [v.message() for v in found]
        result.standards_ok = not found
        problems += result.standards_violations
        for message in result.standards_violations:
            run.log.emit("decision", text=f"{task.id}: {message}")

    result.ok = (not empty and result.tests_ok and not lint_blocks and not deleted_tests and result.standards_ok
                 and (result.test_touched or not test_required))
    result.output = "\n\n".join(problems)
    return _finish(run, task, result, _notes(result, lint_blocks, test_required, deleted_tests, bool(standards), empty))


def check_tests(run: RunV2, info: CodebaseInfo, result: GateResult) -> tuple[bool, str, str]:
    """Run the tests; return (ok, reason, output). Fills result.new_failures, tests_counts and tests_run.

    A non-zero exit passes only when it is explained by failures that were already failing at baseline.
    """
    command = info.commands.get("test", "")
    tests = run_cmd(command, run.repo, run.settings.timeouts.test_s, GATE_ENV)
    if tests.timed_out:
        return False, "timed out", tests.output
    counts = parse_test_counts(tests.output)
    result.tests_counts = counts
    failing_now = failing_test_ids(tests.output)
    result.new_failures = sorted(failing_now - set(info.baseline_failing))
    baseline_total = info.baseline_passed + info.baseline_failed
    # no counts: believe exit code 0 only from a runner that printed none at baseline either (e.g. `mvn -q`)
    result.tests_run = sum(counts) > 0 if counts else bool(command.strip()) and tests.ok and not baseline_total
    if counts and baseline_total and sum(counts) < baseline_total:
        return False, f"tests disappeared ({baseline_total} → {sum(counts)})", tests.output
    if tests.ok:
        return True, "", tests.output
    if counts is None or counts[1] == 0:
        return False, f"exit code {tests.code} without a recognised test failure (build or setup error?)", tests.output
    if result.new_failures:
        return False, f"new failures: {', '.join(result.new_failures)}", tests.output
    if not failing_now:
        return False, "can't verify the failures are pre-existing (no failing test names found)", tests.output
    if counts[1] > info.baseline_failed:
        return False, f"{counts[1]} failing now vs {info.baseline_failed} at baseline", tests.output
    return True, "", tests.output


def _tests_note(result: GateResult) -> str:
    if not result.tests_run:
        return "tests NOT RUN" + ("" if result.tests_ok else " (the test command failed)")
    return "tests ok" if result.tests_ok else "tests FAILED"


def _notes(result: GateResult, lint_blocks: bool, test_required: bool, deleted_tests: list[str],
           standards_checked: bool = False, empty: list[str] | None = None) -> str:
    """A one-line summary for the event stream, the review and the PR body."""
    parts = [f"lint {'ok' if result.lint_ok else ('FAILED' if lint_blocks else 'failing (as at baseline)')}",
             _tests_note(result)]
    if empty:
        parts.append(f"empty files: {', '.join(empty)}")
    if standards_checked:
        parts.append(f"standards {'ok' if result.standards_ok else 'FAILED'}")
    if result.new_failures:
        parts.append(f"new failures: {', '.join(result.new_failures[:5])}")
    if deleted_tests:
        parts.append(f"deleted tests: {', '.join(deleted_tests)}")
    if test_required and not result.test_touched:
        parts.append("no test changed")
    if result.protected_touched:
        parts.append(f"reverted protected: {', '.join(result.protected_touched)}")
    return "; ".join(parts)


def _finish(run: RunV2, task: Task, result: GateResult, notes: str) -> GateResult:
    result.summary = notes
    run.log.emit("gate_result", id=task.id, ok=result.ok, lint_ok=result.lint_ok, tests_ok=result.tests_ok,
                 tests_run=result.tests_run,
                 new_failures=result.new_failures, test_touched=result.test_touched,
                 available=result.tests_counts is not None,
                 passed=result.tests_counts[0] if result.tests_counts else 0,
                 failed=result.tests_counts[1] if result.tests_counts else 0,
                 protected=result.protected_touched, standards_ok=result.standards_ok, notes=notes)
    return result
