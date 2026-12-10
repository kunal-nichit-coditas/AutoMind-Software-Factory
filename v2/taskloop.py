"""The per-task loop, the heart of v2.

For one task: branch from the integration branch → the code engine edits → deterministic
gates (fix attempts feed the gate output back) → AI review (with a bounded rework) →
commit → PR / merge into the integration branch. A task that cannot pass its gates is
thrown away: its branch is deleted and the integration branch is left exactly as it was.
"""
from __future__ import annotations

import re
from pathlib import Path

from v2.engine import CodeEngine
from v2.repo import GitError, GitHub, clean_worktree, commit_all, git, integrate, start_branch, working_change
from v2.runctx2 import RunV2
from v2.stations.gates import GateResult, looks_like_test, run_gates
from v2.stations.review2 import review_task
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task, save_tasks

REVIEW_IN_PR_CHARS = 1500


# ------------------------------------------------------------------ what the coder is told

def build_instructions(task: Task, info: CodebaseInfo, attempt_feedback: str) -> str:
    """The message for the code engine: the task, its tests, the house style, the rules, past feedback."""
    acs = "\n".join(f"- {ac}" for ac in task.acs) or "- (none listed)"
    if task.no_test:
        tests = "No test change is required for this task."
        test_rule = "- Keep the existing tests passing."
    else:
        tests = f"Add or update tests: {task.test_expectation or 'cover the acceptance criteria above.'}"
        test_rule = "- add or update tests for this task, next to the existing tests and in their style."
    parts = [
        f"# Task {task.id}: {task.title}",
        f"## Goal\n{task.goal}",
        f"## Acceptance criteria\n{acs}",
        f"## Files\nEdit: {', '.join(task.files_to_edit) or '(choose the right files)'}\n"
        f"Read for context: {', '.join(task.files_to_read) or '(none)'}",
        f"## Tests\n{tests}",
        f"## Codebase conventions (from .factory/01-codebase.md)\n{info.conventions() or '(none recorded)'}",
        "## Rules\n"
        "- Follow the existing style, naming and structure of this codebase; keep the change small.\n"
        f"{test_rule}\n"
        "- Never edit .factory/, CI config (.github/) or lockfiles.\n"
        "- Do not weaken or delete existing tests to make them pass; fix the code instead.",
    ]
    if attempt_feedback:
        parts.append("## Previous attempt\nThe previous attempt was rejected. Fix these problems:\n\n"
                     + attempt_feedback.strip())
    return "\n\n".join(parts) + "\n"


def branch_name(task: Task) -> str:
    """`automind/task-<NN>-<slug>` from the task id and title."""
    digits = re.sub(r"\D", "", task.id)
    number = f"{int(digits):02d}" if digits else task.id.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", task.title.lower()).strip("-")[:40].strip("-") or "task"
    return f"automind/task-{number}-{slug}"


# ------------------------------------------------------------------ the loop

def run_task(run: RunV2, task: Task, engine: CodeEngine, info: CodebaseInfo, integration: str,
             github: GitHub | None, tasks: list[Task] | None = None) -> str:
    """Run one task end to end and return its final status: `done` or `failed`.

    `tasks` is the full task list; when given, every status change is saved to tasks.json.
    """
    limits = run.settings.limits

    # --- Phase 1: a fresh branch from the integration branch ---------------------------------
    branch = branch_name(task)
    start_branch(run.repo, branch, integration)
    base = git(["rev-parse", "HEAD"], run.repo)
    _set_status(run, task, tasks, "running")

    # --- Phase 2: code, then deterministic gates (fix attempts get the gate output) ------------
    attempts = _Attempts(run, task, engine, info, base)
    gate = attempts.code_until_green(feedback="")
    if not gate.ok:
        return _give_up(run, task, tasks, branch, integration, f"gates still failing after {attempts.count} attempt(s)")

    # --- Phase 3: AI review, with at most `review_reworks` rework rounds ----------------------
    files, diff = working_change(run.repo, base)
    verdict, review = review_task(run, task, diff, info)
    for rework in range(1, limits.review_reworks + 1):
        if verdict == "APPROVE":
            break
        run.log.emit("decision", text=f"{task.id}: review requested changes → rework {rework}/{limits.review_reworks}")
        gate = attempts.code_until_green(feedback=f"The reviewer requested changes:\n\n{review}")
        if not gate.ok:
            return _give_up(run, task, tasks, branch, integration, "gates failing after the review rework")
        files, diff = working_change(run.repo, base)
        verdict, review = review_task(run, task, diff, info)
    if verdict != "APPROVE":
        run.log.emit("decision", text=f"{task.id}: review still requests changes after {limits.review_reworks} "
                                      "rework(s) → merging anyway (gates pass); the review is in the PR")

    # --- Phase 4: commit (with the factory's notes) and integrate via PR or local merge -------
    # Nothing may be logged between the commit and the merge: the event log is committed too.
    title = f"feat({task.id}): {task.title}"
    body = pr_body(task, files, gate, attempts.count, verdict, review)
    try:
        commit_all(run.repo, title)
        outcome = integrate(run.repo, branch, integration, title, body, github)
    except GitError as exc:
        return _give_up(run, task, tasks, branch, integration, f"could not merge: {str(exc)[-300:]}")
    run.log.emit("pr", id=task.id, mode=outcome["mode"], url=outcome["pr_url"], merged=outcome["merged"],
                 sha=outcome["sha"], pr_open=outcome["pr_open"])
    git(["branch", "-D", branch], run.repo, check=False)

    # --- Phase 5: done --------------------------------------------------------------------------
    _set_status(run, task, tasks, "done")
    run.log.emit("task_finished", id=task.id, status="done")
    return "done"


class _Attempts:
    """Edit → gates, up to `task_attempts` times per call; counts attempts across the whole task."""

    def __init__(self, run: RunV2, task: Task, engine: CodeEngine, info: CodebaseInfo, base: str):
        self.run, self.task, self.engine, self.info, self.base = run, task, engine, info, base
        self.count = 0

    def code_until_green(self, feedback: str) -> GateResult:
        """`feedback` is the reason for this round (empty, or the review); gate output is added per fix."""
        run, task = self.run, self.task
        gate = GateResult(ok=False, output="no attempt was made")
        next_feedback = feedback
        for fix_round in range(run.settings.limits.task_attempts):
            if run.deadline_passed():
                run.log.emit("decision", text=f"{task.id}: deadline passed → no more attempts")
                break
            self.count += 1
            run.log.emit("task_started", id=task.id, title=task.title, attempt=self.count)
            frozen = self._snapshot_tests() if fix_round > 0 else {}

            edit = self.engine.edit(run, task, build_instructions(task, self.info, next_feedback))
            if not edit.ok:
                run.log.emit("decision", text=f"{task.id}: code engine failed on attempt {self.count} "
                                              f"({edit.log.strip()[-200:]}) → checking what it left anyway")
            self._restore_frozen(frozen)

            gate = run_gates(run, task, self.info, self.base)
            if gate.ok:
                return gate
            next_feedback = "\n\n".join(part for part in (feedback, "Gate failures:\n" + gate.output) if part)
        return gate

    # Existing tests are frozen in fix attempts: the coder must fix the code, not the tests.

    def _snapshot_tests(self) -> dict[str, bytes | None]:
        """Contents of the test files that existed at the base commit (and are not listed for editing)."""
        at_base = git(["-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", self.base], self.run.repo)
        snapshot = {}
        for path in at_base.splitlines():
            if looks_like_test(path) and path not in self.task.files_to_edit:
                file = Path(self.run.repo) / path
                snapshot[path] = file.read_bytes() if file.exists() else None
        return snapshot

    def _restore_frozen(self, snapshot: dict[str, bytes | None]) -> None:
        for path, before in snapshot.items():
            file = Path(self.run.repo) / path
            now = file.read_bytes() if file.exists() else None
            if now == before:
                continue
            if before is None:
                file.unlink()
            else:
                file.write_bytes(before)
            self.run.log.emit("decision", text=f"{self.task.id}: frozen test file {path} was changed in a "
                                               "fix attempt → change reverted")


# ------------------------------------------------------------------ helpers

def pr_body(task: Task, files: list[str], gate: GateResult, attempts: int, verdict: str, review: str) -> str:
    """What a human reviewer of the PR needs: goal, ACs, files, gate results, the AI review."""
    acs = "\n".join(f"- {ac}" for ac in task.acs) or "- (none listed)"
    changed = "\n".join(f"- `{path}`" for path in files) or "- (none)"
    excerpt = review.strip()[:REVIEW_IN_PR_CHARS]
    if len(review.strip()) > REVIEW_IN_PR_CHARS:
        excerpt += "\n…"
    return (f"## {task.id}: {task.title}\n\n{task.goal}\n\n"
            f"### Acceptance criteria\n{acs}\n\n"
            f"### Files changed\n{changed}\n\n"
            f"### Gates\n{gate.summary or 'passed'} (after {attempts} attempt(s))\n\n"
            f"### Review: {verdict}\n\n{excerpt}\n\n"
            "_Opened by the AutoMind factory._\n")


def _set_status(run: RunV2, task: Task, tasks: list[Task] | None, status: str) -> None:
    task.status = status
    if tasks is not None:
        save_tasks(run, tasks)


def _give_up(run: RunV2, task: Task, tasks: list[Task] | None, branch: str, integration: str, reason: str) -> str:
    """Throw the task's work away: clean tree, back on the integration branch, task branch deleted."""
    run.log.emit("decision", text=f"{task.id}: {reason} → task failed; discarding branch {branch}")
    git(["merge", "--abort"], run.repo, check=False)
    clean_worktree(run.repo)  # like reset --hard + clean -fd, but keeps .factory/ (the run's own record)
    git(["checkout", integration], run.repo)
    git(["branch", "-D", branch], run.repo, check=False)
    _set_status(run, task, tasks, "failed")
    run.log.emit("task_finished", id=task.id, status="failed")
    return "failed"
