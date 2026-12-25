"""Resume: continue a run that crashed or was killed instead of starting from zero.

`factory-logs/run-state.json` (see `RunV2.save_state`) is written once the plan exists and says how the run ended.
A run that never got to an end, for the same problem, is continued: its spec, tasks and codebase facts are used again.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from stations.s1_spec import blocker_question
from v2.repo import git
from v2.runctx2 import STATE_FILE, problem_fingerprint
from v2.stations.scout import CodebaseInfo
from v2.taskloop import CRASH_NOTE
from v2.tasks import Task, read_tasks

UNFINISHED = ("RUNNING", "CRASHED")  # RUNNING without a live process: the run was killed


@dataclass
class InterruptedRun:
    """Everything a new run needs to continue where the interrupted one stopped."""
    run_ids: list[str]  # the interrupted run, after the ones it had continued itself
    default: str
    base_sha: str
    spec: str
    tasks: list[Task]
    info: CodebaseInfo


def find_interrupted(repo: Path, problem: str) -> tuple[InterruptedRun | None, str]:
    """(the run to continue or None, the decision in words)."""
    folder = Path(repo) / "factory-logs"
    if not (folder / STATE_FILE).is_file():
        return None, "no interrupted run to resume → fresh run"
    try:
        state = json.loads((folder / STATE_FILE).read_text(encoding="utf-8"))
        if state["status"] not in UNFINISHED:
            return None, f"the previous run {state['run_id']} finished ({state['status']}) → fresh run"
        if state["problem_sha256"] != problem_fingerprint(problem):
            return None, f"the interrupted run {state['run_id']} was for a different problem → fresh run"
        base, default = str(state["base_sha"]), str(state["default"])
        if not base or git(["merge-base", base, f"refs/heads/{default}"], Path(repo), check=False) != base:
            return None, f"the interrupted run's base commit {base[:10]} is not in {default} (any more) → fresh run"
        spec = (folder / "02-spec.md").read_text(encoding="utf-8")
        tasks = read_tasks(folder)
        info = CodebaseInfo.load(folder)
        if not spec.strip() or blocker_question(spec) is not None or not tasks or info is None:
            raise ValueError("spec, tasks or codebase facts are missing")
        run_ids = [*map(str, state.get("resumed_from") or []), str(state["run_id"])]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return None, f"the interrupted run's state is unreadable ({type(error).__name__}: {error}) → fresh run"
    _reset(tasks)
    done = sum(t.status == "done" for t in tasks)
    return (InterruptedRun(run_ids, default, base, spec, tasks, info),
            f"resuming interrupted run {run_ids[-1]}: {done} of {len(tasks)} task(s) done; scout, spec and plan are "
            "reused, with a new deadline")


def _reset(tasks: list[Task]) -> None:
    """Tasks the interruption or a crash stopped are open again. So are the skipped ones: whatever they waited
    for (a dependency, the deadline, a model that was down) may work now, or they are skipped again."""
    for task in tasks:
        if task.status in ("running", "skipped") or (task.status == "failed" and task.notes.startswith(CRASH_NOTE)):
            task.status, task.notes = "pending", ""
