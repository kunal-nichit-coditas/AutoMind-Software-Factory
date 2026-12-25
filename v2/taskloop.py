"""The per-task loop, the heart of v2.

For one task: branch from the integration branch → the code engine edits → deterministic
gates (fix attempts feed the gate output back) → AI review (with a bounded rework) →
commit → PR / merge into the integration branch. A task that cannot pass its gates or its
review, or crashes, is thrown away: its branch is deleted and the integration branch is left exactly
as it was, so the run carries on with the next task.
"""
from __future__ import annotations

import re

from v2.engine import CodeEngine, EditResult
from v2.engine import changed_files as engine_changed_files
from v2.repo import (ChecksFailed, GitError, GitHub, clean_worktree, commit_all, exclude_locally, git, integrate, revert_paths,
                     start_branch, tracked_files, working_change)
from v2.runctx2 import RunV2
from v2.standards import guidance_for
from v2.stations.deliver import LIVE_FILES
from v2.stations.gates import GateResult, looks_like_test, run_gates
from v2.stations.review2 import criteria_text, review_task
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task, save_tasks

REVIEW_IN_PR_CHARS = 1500
REVIEW_IN_NOTES_CHARS = 400
CI_LOG_IN_NOTES_CHARS = 600
REWORK_ATTEMPTS = 2  # edit attempts allowed for one review rework round
CRASH_NOTE = "crashed"  # a failed task's notes start with this when it crashed (vs. failing its gates)


# ------------------------------------------------------------------ what the coder is told

def build_instructions(task: Task, info: CodebaseInfo, attempt_feedback: str, settings=None,
                       criteria: list[str] | None = None) -> str:
    """The message for the code engine: the task, its tests, the house style, the rules, past feedback.
    `criteria` is the full text of the acceptance criteria (default: `task.acs` as they are)."""
    acs = "\n".join(f"- {ac}" for ac in criteria or task.acs) or "- (none listed)"
    if task.no_test:
        tests = "No test change is required for this task."
        test_rule = "- Keep the existing tests passing."
    else:
        tests = f"Add or update tests: {task.test_expectation or 'cover the acceptance criteria above.'}"
        test_rule = ("- add or update tests for this task, next to the existing tests and in their style.\n"
                     "- existing test files not listed under Edit are read-only (changes to them are reverted): "
                     "put new tests in a new test file.")
    parts = [
        f"# Task {task.id}: {task.title}",
        f"## Goal\n{task.goal}",
        f"## Acceptance criteria\n{acs}",
        f"## Files\nEdit: {', '.join(task.files_to_edit) or '(choose the right files)'}\n"
        f"Read for context: {', '.join(task.files_to_read) or '(none)'}",
        f"## Tests\n{tests}",
        f"## Codebase conventions (from factory-logs/01-codebase.md)\n{info.conventions() or '(none recorded)'}",
        "## Rules\n"
        "- Work autonomously and never ask questions: nobody can answer. Where something is unclear, choose the\n"
        "  most reasonable option consistent with this codebase and implement it.\n"
        "- Every new file listed under Edit must contain a complete implementation: no empty files, no stubs.\n"
        "- Follow the existing style, naming and structure of this codebase; keep the change small.\n"
        f"{test_rule}\n"
        "- Never edit factory-logs/, CI config (.github/) or lockfiles.\n"
        "- Do not weaken or delete existing tests to make them pass; fix the code instead.\n"
        "- If an installed package ships rules for coding agents (an attached llms.txt, e.g. the UI component\n"
        "  library), follow them exactly: build every screen from its components and never restyle them.",
    ]
    standards = guidance_for(info, settings) if settings is not None else ""
    if standards:
        parts.insert(-1, standards)  # right before the rules
    if attempt_feedback:
        parts.append("## Previous attempt\nThe previous attempt was rejected. Fix these problems:\n\n"
                     + attempt_feedback.strip())
    return "\n\n".join(parts) + "\n"


def task_label(task: Task) -> str:
    """`task-<NN>` from the task id (T01 -> task-01): the scope of the task's commit and PR title."""
    digits = re.sub(r"\D", "", task.id)
    return f"task-{int(digits):02d}" if digits else f"task-{task.id.lower()}"


def branch_name(task: Task, run_id: str = "") -> str:
    """`automind/task-<NN>-<slug>-<run id>`. The run id keeps a branch left on the remote by an earlier run
    (e.g. its CI failed) from blocking this run's push, which would skip the pull request and its CI."""
    slug = re.sub(r"[^a-z0-9]+", "-", task.title.lower()).strip("-")[:40].strip("-") or "task"
    return f"automind/{task_label(task)}-{slug}" + (f"-{run_id}" if run_id else "")


def unfinished_feedback(edit: EditResult) -> str:
    """Why this edit cannot count as finished work, in words for the next attempt ("" when it can)."""
    if edit.truncated:
        return ("Your reply was cut off at the output limit before the work was complete. Do not deliberate at "
                "length: write the files straight away. Files changed so far are kept: check that they are "
                "complete and finish the rest.")
    if edit.asked_questions:
        return ("You asked for clarification and changed no file. Nobody can answer questions: choose the most "
                "reasonable option consistent with the codebase, and implement it now. If the task is already "
                "fully implemented, say so without asking anything.")
    return ""


# ------------------------------------------------------------------ the loop

class TaskFailed(Exception):
    """The task cannot be finished (gates keep failing, review not satisfied, merge refused); the message says why."""


def run_task(run: RunV2, task: Task, engine: CodeEngine, info: CodebaseInfo, integration: str,
             github: GitHub | None, tasks: list[Task] | None = None) -> str:
    """Run one task end to end and return its final status: `done`, `failed` or `skipped`.

    Never raises for a task-level problem: any failure or crash discards the task's work and
    leaves the repo clean on the integration branch, so the run can go on with the next task.
    `tasks` is the full task list; when given, every status change is saved to tasks.json.
    """
    if run.deadline_passed():
        run.log.emit("decision", text=f"{task.id}: deadline passed before the task started → skipped")
        _set_status(run, task, tasks, "skipped")
        run.log.emit("task_finished", id=task.id, status="skipped")
        return "skipped"

    exclude_locally(run.repo, LIVE_FILES)  # the live logs stay out of task commits (Deliver copies them)
    branch = branch_name(task, run.run_id)
    try:
        _set_status(run, task, tasks, "running")
        outcome = _build_and_merge(run, task, engine, info, integration, github, branch)
    except TaskFailed as exc:
        return _give_up(run, task, tasks, branch, integration, str(exc))
    except Exception as exc:  # a crash (model down, git error, bug) fails this task, not the run
        return _give_up(run, task, tasks, branch, integration, f"{CRASH_NOTE}: {type(exc).__name__}: {exc}")

    run.log.emit("pr", id=task.id, mode=outcome["mode"], url=outcome["pr_url"], merged=outcome["merged"],
                 sha=outcome["sha"], pr_open=outcome["pr_open"])
    git(["branch", "-D", branch], run.repo, check=False)
    _set_status(run, task, tasks, "done")
    run.log.emit("task_finished", id=task.id, status="done")
    return "done"


def _build_and_merge(run: RunV2, task: Task, engine: CodeEngine, info: CodebaseInfo, integration: str,
                     github: GitHub | None, branch: str) -> dict:
    """The happy path, phase by phase. Raises TaskFailed when the task cannot pass; returns integrate()'s outcome."""
    limits = run.settings.limits

    # --- Phase 1: a fresh branch from the integration branch ---------------------------------
    clean_worktree(run.repo)
    start_branch(run.repo, branch, integration)
    base = git(["rev-parse", "HEAD"], run.repo)

    # --- Phase 2: code, then deterministic gates (fix attempts get the gate output) ------------
    attempts = _Attempts(run, task, engine, info, base)
    gate = attempts.code_until_green(feedback="", max_attempts=limits.task_attempts)
    if attempts.nothing_to_do:
        run.log.emit("decision", text=f"{task.id}: no changes needed (already covered by earlier tasks) → done; "
                                      "Accept still checks the acceptance criteria")
        git(["checkout", integration], run.repo)
        return {"mode": "none", "pr_url": None, "merged": False, "sha": None, "pr_open": False}
    if not gate.ok:
        raise TaskFailed(f"gates still failing after {attempts.count} attempt(s) ({gate.summary})")

    # --- Phase 3: AI review, with at most `review_reworks` rework rounds ----------------------
    files, diff = working_change(run.repo, base)
    verdict, review = _review(run, task, diff, info, gate)
    for rework in range(1, limits.review_reworks + 1):
        if verdict != "CHANGES_REQUESTED":
            break
        run.log.emit("decision", text=f"{task.id}: review requested changes → rework {rework}/{limits.review_reworks}")
        gate = attempts.code_until_green(feedback=f"The reviewer requested changes:\n\n{review}",
                                         max_attempts=REWORK_ATTEMPTS)
        if not gate.ok:
            raise TaskFailed(f"gates failing after the review rework ({gate.summary}); "
                             f"outstanding review: {review_excerpt(review)}")
        files, diff = working_change(run.repo, base)
        verdict, review = _review(run, task, diff, info, gate)
    if verdict == "CHANGES_REQUESTED":
        raise TaskFailed(f"review still requests changes after {limits.review_reworks} rework(s): "
                         f"{review_excerpt(review)}")

    # --- Phase 4: commit (with the factory's notes, not the live logs) and integrate ----------
    title = f"feat({task_label(task)}): {task.title}"
    commit_all(run.repo, title, exclude=LIVE_FILES)
    body = pr_body(task, files, gate, attempts.count, verdict, review, criteria_text(run, task))
    try:
        cfg = run.settings.git
        outcome = integrate(run.repo, branch, integration, title, body, github, squash=cfg.squash,
                            wait_for_checks=cfg.wait_for_checks, checks_timeout_s=cfg.checks_timeout_s)
    except ChecksFailed as exc:
        raise TaskFailed(f"CI checks failed on {exc.pr_url}: {', '.join(exc.checks) or 'unknown'}. "
                         f"{exc.log[-CI_LOG_IN_NOTES_CHARS:]}".strip()) from exc
    except GitError as exc:
        raise TaskFailed(f"could not merge: {str(exc)[-300:]}") from exc
    if outcome.get("error"):  # merged, but something needs attention (push failed, CI not finished, ...)
        run.log.emit("decision", text=f"{task.id}: {outcome['error']}")
    return outcome


def _review(run: RunV2, task: Task, diff: str, info: CodebaseInfo, gate: GateResult) -> tuple[str, str]:
    """The AI review; when the reviewer model is down, the gates (which passed) decide: UNAVAILABLE.
    Without a reviewer and without a test run nobody has checked the work, so the task fails."""
    try:
        return review_task(run, task, diff, info, gate.summary)
    except Exception as error:
        if not gate.tests_run:
            raise TaskFailed(f"review unavailable ({type(error).__name__}) and tests did not run: "
                             "nothing has verified this task") from error
        run.log.emit("decision", text=f"{task.id}: review unavailable ({type(error).__name__}) → merging (gates passed)")
        return "UNAVAILABLE", f"(the AI review was unavailable: {type(error).__name__}; the gates passed)"


class _Attempts:
    """Edit → frozen-test check → gates, up to `max_attempts` times per call; counts attempts for the task."""

    def __init__(self, run: RunV2, task: Task, engine: CodeEngine, info: CodebaseInfo, base: str):
        self.run, self.task, self.engine, self.info, self.base = run, task, engine, info, base
        self.count = 0
        self.nothing_to_do = False

    def code_until_green(self, feedback: str, max_attempts: int) -> GateResult:
        """`feedback` is the reason for this round (empty, or the review); gate output is added per fix."""
        run, task = self.run, self.task
        gate = GateResult(ok=False, output="no attempt was made", summary="no attempt was made")
        criteria = criteria_text(run, task)
        next_feedback, gate_failures = feedback, ""
        for _ in range(max_attempts):
            if run.deadline_passed():
                run.log.emit("decision", text=f"{task.id}: deadline passed → no more attempts")
                break
            self.count += 1
            run.log.emit("task_started", id=task.id, title=task.title, attempt=self.count)

            edit = self.engine.edit(run, task, build_instructions(task, self.info, next_feedback, run.settings,
                                                                    criteria))
            if not edit.ok:
                run.log.emit("decision", text=f"{task.id}: code engine failed on attempt {self.count} "
                                              f"({edit.log.strip()[-200:]}) → checking what it left anyway")
            reverted = self._restore_frozen_tests()

            unfinished = unfinished_feedback(edit)
            if unfinished:  # not worth running the gates: even if they pass, the work is not complete
                what = "was cut off at the token limit" if edit.truncated else "asked questions instead of editing"
                run.log.emit("decision", text=f"{task.id}: the coder {what} → attempt {self.count} failed")
                gate = GateResult(ok=False, output=unfinished, summary=f"the coder {what}")
            else:
                gate = run_gates(run, task, self.info, self.base)
                gate_failures = "Gate failures:\n" + gate.output
            if gate.ok:
                return gate
            if (gate.summary == "no changes" and edit.clean and not feedback
                    and not reverted and not gate.protected_touched):
                self.nothing_to_do = True  # the coder ran fine and found nothing to change: earlier tasks did it
                return gate
            frozen = (f"Your changes to these existing test files were reverted (they are read-only): "
                      f"{', '.join(reverted)}. Put new tests in a new test file." if reverted else "")
            next_feedback = "\n\n".join(part for part in (feedback, frozen, unfinished, gate_failures) if part)
        return gate

    def _restore_frozen_tests(self) -> list[str]:
        """Existing tests are frozen: test files that existed at the base commit and are not listed in
        files_to_edit go back to their base version. The coder fixes the code, not the tests.
        (Tests created during this task stay editable.) Returns the reverted paths."""
        at_base = set(tracked_files(self.run.repo, self.base))
        touched = [p for p in engine_changed_files(self.run.repo)
                   if p in at_base and looks_like_test(p) and p not in self.task.files_to_edit]
        if touched:
            revert_paths(self.run.repo, self.base, touched)
        for path in touched:
            self.run.log.emit("decision", text=f"{self.task.id}: frozen test file {path} was changed → "
                                               "change reverted (existing tests are frozen)")
        return touched


# ------------------------------------------------------------------ helpers

def review_excerpt(review: str) -> str:
    """The start of the review on one line, without the verdict: short enough for a task's notes."""
    text = " ".join(line.strip() for line in review.splitlines() if "VERDICT:" not in line.upper() and line.strip())
    return text if len(text) <= REVIEW_IN_NOTES_CHARS else text[:REVIEW_IN_NOTES_CHARS] + "…"


def pr_body(task: Task, files: list[str], gate: GateResult, attempts: int, verdict: str, review: str,
            criteria: list[str] | None = None) -> str:
    """What a human reviewer of the PR needs: goal, ACs, files, gate results, the AI review."""
    acs = "\n".join(f"- {ac}" for ac in criteria or task.acs) or "- (none listed)"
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
    if git(["rev-parse", "HEAD"], run.repo) != git(["rev-parse", integration], run.repo):
        git(["reset", "-q", "--mixed", integration], run.repo)  # undo a task commit, keep files for the clean-up
    clean_worktree(run.repo)  # like reset --hard + clean -fd, but keeps factory-logs/ (the run's own record)
    git(["checkout", integration], run.repo)
    git(["branch", "-D", branch], run.repo, check=False)
    task.notes = reason  # the orchestrator reads it to count crashes in a row
    _set_status(run, task, tasks, "failed")
    run.log.emit("task_finished", id=task.id, status="failed")
    return "failed"
