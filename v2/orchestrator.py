"""The v2 orchestrator: one hands-off run, from an existing repo and a problem statement to a final PR.

    (an interrupted run is continued: its finished stations and tasks are kept)
    scout → spec → plan → [ change requests? → task → task → ... ] → accept (→ one follow-up loop)
          (→ late change requests: one more round of tasks and accept) → deliver

`run_v2` below reads top to bottom as that cycle. Every station lives in `v2/stations/`; the per-task
loop (code → gates → review → merge) lives in `v2/taskloop.py`.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from factory import NO_HUMAN_FEEDBACK, HumanAsk
from llm import Ask
from stations.s1_spec import blocker_question
from v2.engine import CodeEngine
from v2.inbox import ChangeInbox
from v2.repo import GitError, GitHub, clean_worktree, commit_paths, current_branch, default_branch, diff, exclude_locally, git, start_branch
from v2.resume import InterruptedRun, find_interrupted
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.standards import load_standards, mentions_marker, requested_terms, standards_dir
from v2.stations.accept import AcceptResult, accept
from v2.stations.change import apply_change
from v2.stations.deliver import LIVE_FILES, archive_live_log, build_report, clear_previous_plan, deliver
from v2.stations.followup import follow_up_tasks
from v2.stations.gates import TOOL_CACHES
from v2.stations.plan2 import make_tasks
from v2.stations.scout import CodebaseInfo, dependencies_missing, refresh_baseline, scout
from v2.stations.spec2 import make_spec
from v2.taskloop import CRASH_NOTE, run_task
from v2.tasks import Task, save_tasks

MAX_QUESTIONS = 2          # blocker questions to the human before giving up
MAX_CONSECUTIVE_CRASHES = 2  # a model or tool that keeps crashing: stop starting tasks
GIVE_UP_DEPENDENCY = ("failed", "skipped", "cancelled")


@dataclass
class RunRecord:
    """What the run knows so far; the crash path writes its report from this."""
    problem: str
    default: str = ""
    spec: str = ""
    tasks: list[Task] = field(default_factory=list)
    acceptance: AcceptResult | None = None


def run_v2(repo_dir: Path, problem: str, settings: Settings, asks: dict[str, Ask], engine: CodeEngine,
           github: GitHub | None, human: HumanAsk | None, reporter=None, *, run_id: str | None = None,
           echo: bool = True, proxy=None, change_url: str = "",
           on_run_created: Callable[[RunV2, ChangeInbox], None] | None = None, resume: bool = True) -> str:
    """Run the whole factory on `repo_dir`; returns DONE, PARTIAL, FAILED or BLOCKED (CRASHED re-raises).

    `on_run_created(run, inbox)` lets the dashboard follow the run and post change requests to it.
    With `resume`, a crashed or killed run for the same problem is continued instead of started again.
    """
    previous, decision = find_interrupted(Path(repo_dir), problem) if resume else (None, "resume is off → fresh run")
    archive_live_log(Path(repo_dir) / "factory-logs")  # a rerun starts a fresh live event log
    # ... and never shows the previous run's tasks (unless they are continued)
    clear_previous_plan(Path(repo_dir) / "factory-logs", keep_plan=previous is not None)
    run = RunV2.create(Path(repo_dir), settings, asks, human=human, echo=echo, run_id=run_id,
                       resumed_from=previous.run_ids if previous else None)
    run.log.emit("decision", text=decision)
    if proxy is not None:
        proxy.log = run.log  # every model call's token usage lands in this run's event log
    if hasattr(reporter, "attach"):
        reporter.attach(run)  # the reporter reads this run's event log
    record = RunRecord(problem)

    with _crash_guard(run, record, reporter):
        inbox = ChangeInbox(run, change_url or settings.inbox.poll_url)  # open from the start: CRs may come early
        if on_run_created is not None:
            on_run_created(run, inbox)

        # --- Phase 1: work straight on the default branch: each finished task is merged into it and
        # pushed, so the remote main always holds the latest working state (what is judged at a freeze)
        record.default = previous.default if previous else default_branch(run.repo)
        run.integration_branch = record.default
        if previous:
            _leave_interrupted_task(run)
        start_branch(run.repo, run.integration_branch, record.default)
        run.base_sha = previous.base_sha if previous else git(["rev-parse", "HEAD"], run.repo)  # where the work began
        run.save("problem.md", problem)  # the run's input, next to its outputs (replay shows it too)
        # the live logs (events, reports) are never tracked: the reporter thread appends at any moment
        git(["rm", "--cached", "-q", "--ignore-unmatch", *LIVE_FILES], run.repo)
        exclude_locally(run.repo, [*LIVE_FILES, *TOOL_CACHES])  # nor are the caches Scout's baseline leaves

        if previous:
            # --- Phases 2 to 4 were done by the interrupted run ------------------------------------
            info = _take_over(run, record, previous, problem)
        else:
            # --- Phase 2: Scout reads the codebase and runs the baseline -------------------------
            info = scout(run, engine, problem)
            _notify(reporter)

            # --- Phase 3: Spec, asking the human only on a BLOCKER --------------------------------
            record.spec = _spec_without_blockers(run, problem, info)
            _standards_from_spec(run, info, problem, record.spec)
            _notify(reporter)
            if blocker_question(record.spec) is not None:
                return deliver(run, "BLOCKED", problem, record.spec, [], None, record.default, github)

            # --- Phase 4: Plan, then put the factory's notes on the integration branch ------------
            record.tasks = make_tasks(run, record.spec, info)
            run.save_state(problem)  # from here on the run can be resumed
            commit_paths(run.repo, ["factory-logs"], "chore(factory): codebase notes, spec and task plan")
        _notify(reporter)

        # --- Phase 5: the tasks, one at a time, change requests checked before each ---------------
        _work_through_tasks(run, record, engine, info, github, inbox, reporter)

        # --- Phase 6: Accept; failing criteria get one follow-up loop if time allows ---------------
        _accept_phase(run, record, engine, info, github, inbox, reporter, follow_ups=True)

        # --- Phase 6b: change requests that arrived after the last task: one more round ------------
        if inbox.poll() and not run.deadline_passed():
            run.log.emit("decision", text="change request(s) arrived after the last task → applying them, "
                                          "running the new tasks, then accepting once more")
            _work_through_tasks(run, record, engine, info, github, inbox, reporter)
            _accept_phase(run, record, engine, info, github, inbox, reporter, follow_ups=False)

        # --- Phase 7: Deliver: report, final commit, final PR ------------------------------------
        status = final_status(record.tasks, record.acceptance)
        status = deliver(run, status, problem, record.spec, record.tasks, record.acceptance, record.default, github)
        _notify(reporter)
        return status


# ------------------------------------------------------------------ phases in detail

def _accept_phase(run: RunV2, record: RunRecord, engine: CodeEngine, info: CodebaseInfo, github: GitHub | None,
                  inbox: ChangeInbox, reporter, follow_ups: bool) -> None:
    """Accept the finished work; with `follow_ups`, unmet criteria (or failing tests) get one follow-up loop if
    time allows."""
    # tasks rejected by their gates or review get a second chance through the follow-ups, crashed ones do not
    rejected = follow_ups and any(t.status == "failed" and not t.notes.startswith(CRASH_NOTE) for t in record.tasks)
    if (not rejected and not any(t.status == "done" for t in record.tasks)
            and not diff(run.repo, run.base_sha, skip="factory-logs")):
        run.log.emit("decision", text="no task finished and nothing changed → nothing to accept")
        return
    record.acceptance = accept(run, record.spec, info, run.integration_branch, record.default)
    _notify(reporter)
    if not follow_ups or record.acceptance.unavailable or run.deadline_passed():
        return
    new = follow_up_tasks(run, record.spec, record.tasks, record.acceptance)
    if new:
        record.tasks += new
        save_tasks(run, record.tasks)
        _work_through_tasks(run, record, engine, info, github, inbox, reporter)
        record.acceptance = accept(run, record.spec, info, run.integration_branch, record.default)
        _notify(reporter)


def _leave_interrupted_task(run: RunV2) -> None:
    """A killed run (no crash clean-up) may have left the repo on a task branch, perhaps in the middle of a merge."""
    git(["merge", "--abort"], run.repo, check=False)
    if current_branch(run.repo).startswith("automind/"):
        _to_integration_keeping_factory(run)


def _take_over(run: RunV2, record: RunRecord, previous: InterruptedRun, problem: str) -> CodebaseInfo:
    """Continue the interrupted run's plan; what it installed is installed again when it is gone."""
    record.spec, record.tasks, info = previous.spec, previous.tasks, previous.info
    run.save("02-spec.md", record.spec)  # leaving a task branch may have brought older versions back
    run.save("codebase.json", info.to_json())
    save_tasks(run, record.tasks)
    run.save_state(problem)
    if dependencies_missing(run.repo, info.commands):
        run.log.emit("decision", text="dependencies are not installed (any more) → running install and tests again")
        refresh_baseline(run, info)
    return info


def _standards_from_spec(run: RunV2, info: CodebaseInfo, problem: str, spec: str) -> None:
    """A spec that mentions a standard's markers makes that standard applicable too (plan, coder, review see it).

    A violation term the problem or spec explicitly asks for (e.g. "use Auth0") is demoted to review-only
    for this run: the organisers' request wins over the house rule, and the decision is logged.
    """
    if not run.settings.standards.enabled or blocker_question(spec) is not None:
        return
    loaded = load_standards(standards_dir(run.settings), run.log)
    added = [i for i in mentions_marker(loaded, spec) if i not in info.standards]
    if added:
        info.standards += added
        run.log.emit("decision", text=f"the spec mentions project standards → also applying: {', '.join(added)}")
    applicable = [s for s in loaded if s.id in info.standards]
    advisory = requested_terms(applicable, f"{problem}\n{spec}")
    for sid, terms in advisory.items():
        for term in terms:
            run.log.emit("decision", text=f"standard {sid}: '{term}' requested by the problem → advisory")
    if added or advisory:
        info.advisory = advisory
        run.save("codebase.json", info.to_json())


def _spec_without_blockers(run: RunV2, problem: str, info: CodebaseInfo) -> str:
    """Write the spec; on `BLOCKER:` ask the human (at most twice), or assume when nobody answers.

    Returns the last spec; it still starts with `BLOCKER:` when the run is blocked.
    """
    spec = make_spec(run, problem, info)
    attempt, questions = 1, 0
    while (question := blocker_question(spec)) is not None:
        if questions >= MAX_QUESTIONS:
            run.log.emit("decision", text=f"still blocked after {questions} answers → BLOCKED")
            break
        answer = run.ask_human(question)
        questions += 1
        attempt += 1
        if answer is None:  # no human (or --auto): decide, and record the assumptions in the spec
            spec = make_spec(run, problem, info, feedback=NO_HUMAN_FEEDBACK, attempt=attempt)
            if blocker_question(spec) is not None:
                run.log.emit("decision", text="spec still blocked even with assumptions → BLOCKED")
            break
        spec = make_spec(run, problem, info, feedback=f"Answer from the human: {answer}", attempt=attempt)
    return spec


def _work_through_tasks(run: RunV2, record: RunRecord, engine: CodeEngine, info: CodebaseInfo,
                        github: GitHub | None, inbox: ChangeInbox, reporter) -> None:
    """Run every pending task in order. Before each one (and once after the last), apply change requests."""
    run.log.emit("stage", name="tasks")
    crashes_in_a_row = 0
    while True:
        _apply_change_requests(run, record, inbox, info, reporter)
        task = next((t for t in record.tasks if t.status == "pending"), None)
        if task is None:
            return
        if run.deadline_passed():
            return _skip_pending(run, record.tasks, "deadline passed")
        if crashes_in_a_row >= MAX_CONSECUTIVE_CRASHES:
            return _skip_pending(run, record.tasks, "stopping: repeated crashes")

        blocker = next((d for d in task.depends_on if _status_of(record.tasks, d) in GIVE_UP_DEPENDENCY), None)
        if blocker:
            _skip(run, record.tasks, task, f"depends on {blocker}, which was {_status_of(record.tasks, blocker)}")
            continue

        status = run_task(run, task, engine, info, run.integration_branch, github, tasks=record.tasks)
        crashed = status == "failed" and task.notes.startswith(CRASH_NOTE)
        crashes_in_a_row = crashes_in_a_row + 1 if crashed else 0
        _notify(reporter)


def _apply_change_requests(run: RunV2, record: RunRecord, inbox: ChangeInbox, info: CodebaseInfo, reporter) -> None:
    """Fold every waiting change request into the spec and the task list."""
    for cr_id, text in inbox.poll():
        record.spec, record.tasks = apply_change(run, cr_id, text, record.spec, record.tasks, info)
        inbox.mark_done(cr_id)
        _notify(reporter)


def final_status(tasks: list[Task], acceptance: AcceptResult | None) -> str:
    """DONE: at least one AC checked, every AC met and tests ok. PARTIAL: some task done. FAILED: nothing done.

    `tests_ok` is False too when the project has tests that could not be run: unverified work is never DONE.

    Zero evaluated criteria is never DONE: then nobody verified the work (REPORT.md says so).
    """
    done = [t for t in tasks if t.status == "done"]
    if not done:
        return "FAILED"
    if acceptance is not None and acceptance.tests_ok and acceptance.acs and all(acceptance.acs.values()):
        return "DONE"
    return "PARTIAL"


# ------------------------------------------------------------------ helpers

def _status_of(tasks: list[Task], task_id: str) -> str:
    return next((t.status for t in tasks if t.id == task_id), "unknown")


def _skip(run: RunV2, tasks: list[Task], task: Task, reason: str) -> None:
    task.status = "skipped"
    task.notes = reason
    save_tasks(run, tasks)
    run.log.emit("decision", text=f"{task.id}: {reason} → skipped")
    run.log.emit("task_finished", id=task.id, status="skipped")


def _skip_pending(run: RunV2, tasks: list[Task], reason: str) -> None:
    run.log.emit("decision", text=f"{reason} → no more tasks are started")
    for task in [t for t in tasks if t.status == "pending"]:
        _skip(run, tasks, task, reason)


def _notify(reporter) -> None:
    if reporter is not None:
        reporter.notify()


def _back_to_default(run: RunV2, record: RunRecord) -> None:
    """After a crash: commit the run's record on the run's integration branch, then check out the default branch.

    Best effort, never raises. If git still refuses, the exact recovery command is logged instead.
    """
    try:
        if not record.default or git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], run.repo, check=False):
            return  # unknown default branch, or a merge in progress: leave the repo as it is
        branch = current_branch(run.repo)
        if branch.startswith("automind/task-"):  # the record belongs on the run branch, not the task's
            _to_integration_keeping_factory(run)
            branch = run.integration_branch
        if branch.startswith("automind/") or branch == run.integration_branch:  # the run's own branch (main today)
            commit_paths(run.repo, ["factory-logs"], "chore(factory): crashed run record")
        git(["checkout", record.default], run.repo)
    except (GitError, OSError) as error:
        run.log.emit("decision", text=f"could not go back to {record.default} after the crash ({str(error)[-200:]}) "
                                      f"→ recover with: git stash -u && git checkout {record.default}")
    except Exception:  # best effort: never hide the original crash
        pass


def _to_integration_keeping_factory(run: RunV2) -> None:
    """Leave a crashed task branch for the integration branch: the task's code is dropped, the
    factory's uncommitted notes (`factory-logs/`) are carried over."""
    changed = [p for p in git(["-c", "core.quotepath=false", "diff", "--name-only", "HEAD", "--", "factory-logs"],
                              run.repo, check=False).splitlines() if (run.repo / p).is_file()]
    notes = {p: (run.repo / p).read_bytes() for p in changed}
    git(["checkout", "-f", run.integration_branch], run.repo)
    clean_worktree(run.repo)  # untracked task files go too; `factory-logs/` stays
    for path, data in notes.items():
        (run.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (run.repo / path).write_bytes(data)


@contextmanager
def _crash_guard(run: RunV2, record: RunRecord, reporter):
    """Start/stop the reporter; on any exception (Ctrl+C too) log CRASHED, write REPORT.md, go back to
    the default branch when that is safe, and re-raise."""
    if reporter is not None:
        reporter.start()
    try:
        yield
    except BaseException as error:
        run.log.emit("decision", text=f"run crashed: {type(error).__name__}: {error}")
        run.log.emit("run_finished", status="CRASHED")
        try:
            run.mark_ended("CRASHED")  # a later run may continue it
        except Exception as state_error:
            run.log.emit("decision", text=f"could not update run-state.json: {state_error}")
        try:
            run.save("REPORT.md", build_report(run, "CRASHED", record.problem, record.spec, record.tasks,
                                               record.acceptance, None))
        except Exception as report_error:  # best effort: never hide the original crash
            run.log.emit("decision", text=f"could not write REPORT.md: {report_error}")
        _back_to_default(run, record)
        raise
    finally:
        if reporter is not None:
            reporter.stop()
