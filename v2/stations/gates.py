"""Deterministic gates: checks every task's change must pass before any AI review.

In order: protected paths are reverted, the change must not be empty, lint must not
get worse, tests must not gain new failures (compared with Scout's baseline), and a
code task must add or change a test. The result says why it failed, in words the
coder can act on in its next attempt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from v2.commands import failing_test_ids, parse_test_counts, run_cmd
from v2.engine import changed_files
from v2.repo import exclude_locally, revert_paths
from v2.runctx2 import RunV2
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task

# The coder may never change these (a lockfile is allowed when the task lists it).
PROTECTED = (".factory/", ".github/", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
             "Cargo.lock", "go.sum")
# Caches that running tests or lint leaves behind; never part of a task's change.
TOOL_CACHES = ["__pycache__/", "*.pyc", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", "node_modules/"]
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
# test_x.py, tests.py, x_test.go, x.test.js, x.spec.ts, CalcTest.java (but not latest.py)
TEST_NAME = re.compile(r"^(test_|tests?\.|spec_)|[._-](test|tests|spec)\.|[A-Za-z0-9](Test|Tests|Spec)\.")
OUTPUT_TAIL = 3000


@dataclass
class GateResult:
    ok: bool
    lint_ok: bool = True
    tests_ok: bool = True
    new_failures: list[str] = field(default_factory=list)
    test_touched: bool = False
    protected_touched: list[str] = field(default_factory=list)
    output: str = ""  # what went wrong, written for the coder's next attempt
    summary: str = ""  # one line for the event stream and the PR body


def looks_like_test(path: str) -> bool:
    """True for test files by name, or for anything under a tests/, test/, __tests__/ or spec/ folder."""
    parts = PurePosixPath(path).parts
    if any(part in TEST_DIRS for part in parts[:-1]):
        return True
    return bool(TEST_NAME.search(parts[-1])) if parts else False


def is_protected(path: str, task: Task) -> bool:
    """Factory files, CI config and lockfiles are off limits unless the task lists the path."""
    if path in task.files_to_edit:
        return False
    for rule in PROTECTED:
        if rule.endswith("/"):
            if path.startswith(rule):
                return True
        elif PurePosixPath(path).name == rule:
            return True
    return False


def _tail(text: str) -> str:
    return text if len(text) <= OUTPUT_TAIL else "...\n" + text[-OUTPUT_TAIL:]


def run_gates(run: RunV2, task: Task, info: CodebaseInfo, base: str) -> GateResult:
    """Check the task's uncommitted change against `base` (the commit the task branch started from)."""
    exclude_locally(run.repo, TOOL_CACHES)
    result = GateResult(ok=False)

    # --- Gate 1: protected paths are put back the way they were --------------------------------
    changed = changed_files(run.repo)
    result.protected_touched = [p for p in changed if is_protected(p, task)]
    if result.protected_touched:
        revert_paths(run.repo, base, result.protected_touched)
        for path in result.protected_touched:
            run.log.emit("decision", text=f"{task.id}: reverted protected path {path} (not in files_to_edit)")
        changed = [p for p in changed if p not in result.protected_touched]

    # --- Gate 2: there must be a change at all ----------------------------------------------------
    if not changed:
        result.output = "no changes: the edit produced an empty diff (after reverting protected paths)."
        return _finish(run, task, result, "no changes")

    problems = []
    if result.protected_touched:
        problems.append("These paths are protected and were reverted; do not edit them: "
                        + ", ".join(result.protected_touched))

    # --- Gate 3: lint must not get worse ---------------------------------------------------------
    lint_blocks = False
    if info.lint_available and info.commands.get("lint"):
        lint = run_cmd(info.commands["lint"], run.repo, run.settings.timeouts.lint_s)
        result.lint_ok = lint.ok
        if not lint.ok and info.baseline_lint_ok:
            lint_blocks = True
            problems.append(f"Lint failed (`{info.commands['lint']}`):\n{_tail(lint.output)}")
        elif not lint.ok:
            run.log.emit("decision", text=f"{task.id}: baseline lint already failing → lint is not a blocker")

    # --- Gate 4: no new test failures compared with the baseline ----------------------------------
    test_required = info.tests_available and not task.no_test
    if info.tests_available:
        tests = run_cmd(info.commands.get("test", ""), run.repo, run.settings.timeouts.test_s)
        counts = parse_test_counts(tests.output)
        result.new_failures = sorted(failing_test_ids(tests.output) - set(info.baseline_failing))
        if tests.ok:
            result.tests_ok = True
        elif tests.timed_out or counts is None:
            result.tests_ok = False
        else:
            result.tests_ok = not result.new_failures and counts[1] <= info.baseline_failed
        if not result.tests_ok:
            reason = "timed out" if tests.timed_out else f"new failures: {', '.join(result.new_failures) or 'see output'}"
            problems.append(f"Tests failed ({reason}):\n{_tail(tests.output)}")
    else:
        run.log.emit("decision", text=f"{task.id}: tests unavailable → lint + review only")

    # --- Gate 5: a code task adds or changes a test -----------------------------------------------
    result.test_touched = any(looks_like_test(p) for p in changed)
    if test_required and not result.test_touched:
        problems.append("no test was added or changed: add or update a test for this task "
                        f"({task.test_expectation or 'cover the acceptance criteria'}).")

    result.ok = result.tests_ok and not lint_blocks and (result.test_touched or not test_required)
    result.output = "\n\n".join(problems)
    return _finish(run, task, result, _notes(result, lint_blocks, test_required))


def _notes(result: GateResult, lint_blocks: bool, test_required: bool) -> str:
    """A one-line summary for the event stream and the PR body."""
    parts = [f"lint {'ok' if result.lint_ok else ('FAILED' if lint_blocks else 'failing (as at baseline)')}",
             f"tests {'ok' if result.tests_ok else 'FAILED'}"]
    if result.new_failures:
        parts.append(f"new failures: {', '.join(result.new_failures[:5])}")
    if test_required and not result.test_touched:
        parts.append("no test changed")
    if result.protected_touched:
        parts.append(f"reverted protected: {', '.join(result.protected_touched)}")
    return "; ".join(parts)


def _finish(run: RunV2, task: Task, result: GateResult, notes: str) -> GateResult:
    result.summary = notes
    run.log.emit("gate_result", id=task.id, ok=result.ok, lint_ok=result.lint_ok, tests_ok=result.tests_ok,
                 new_failures=result.new_failures, test_touched=result.test_touched,
                 protected=result.protected_touched, notes=notes)
    return result
