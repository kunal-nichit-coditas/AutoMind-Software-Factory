"""Follow-up tasks after Accept: one per unmet criterion, each with only what matters for that criterion."""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from v2.repo import tracked_files
from v2.runctx2 import RunV2
from v2.stations.accept import AcceptResult, ac_lines
from v2.tasks import Task

MAX_FOLLOW_UPS = 3  # more unmet criteria than this: the last task takes the rest
MAX_FILES = 6  # files to edit per follow-up; further relevant files are listed as context
MAX_TOUCHED = 5  # files offered when nothing says which ones matter
TASK_NOTES_CHARS = 3000
FILE_NAME = re.compile(r"[\w@.\[\]()/-]*[\w\])]\.\w+")


def follow_up_tasks(run: RunV2, spec: str, tasks: list[Task], acceptance: AcceptResult) -> list[Task]:
    """New tasks for the unmet criteria, or one for failing tests when every criterion is met; [] if neither."""
    number = max((int(t.id[1:]) for t in tasks if t.id[1:].isdigit()), default=0) + 1
    failed = acceptance.failed_acs()
    if failed:
        groups = [[ac] for ac in failed[:MAX_FOLLOW_UPS - 1]] + [failed[MAX_FOLLOW_UPS - 1:]]
        new = [_for_criteria(run, f"T{number + i:02d}", group, spec, tasks, acceptance)
               for i, group in enumerate(g for g in groups if g)]
        run.log.emit("decision", text=f"acceptance: {', '.join(failed)} not met → follow-up task(s) "
                                      f"{[t.id for t in new]}")
        return new
    if not acceptance.tests_ok and not acceptance.tests_not_run:
        task = _for_tests(run, f"T{number:02d}", tasks, acceptance)
        run.log.emit("decision", text=f"acceptance: every criterion met but tests failing → follow-up task {task.id}")
        return [task]
    return []


def _for_criteria(run: RunV2, task_id: str, group: list[str], spec: str, tasks: list[Task],
                  acceptance: AcceptResult) -> Task:
    texts = ac_lines(spec)
    parts = [f"- {texts.get(ac, ac)}\n  Reviewer: {acceptance.evidence.get(ac, '(gave no details)')}" for ac in group]
    earlier = [t for t in tasks if t.status == "failed" and t.notes and t.criteria() & set(group)]
    attempts = "\n\n".join(f"{t.id} ({t.title}) was tried for this and its work was thrown away:\n"
                           f"{t.notes[:TASK_NOTES_CHARS]}" for t in earlier)
    goal = "The acceptance check found this not met yet:\n" + "\n".join(parts)
    if attempts:
        goal += f"\n\n{attempts}"
    evidence = " ".join(acceptance.evidence.get(ac, "") for ac in group)
    edit, read = _relevant_files(run, tasks, evidence, [t for t in tasks if t.criteria() & set(group)])
    return Task(id=task_id, title=f"Follow-up: meet {', '.join(group)}", goal=f"{goal}\n\nMake it pass.",
                files_to_edit=edit, files_to_read=read, acs=list(group),
                test_expectation=f"A test that proves {', '.join(group)}.")


def _for_tests(run: RunV2, task_id: str, tasks: list[Task], acceptance: AcceptResult) -> Task:
    edit, read = _relevant_files(run, tasks, acceptance.test_output, [])
    return Task(id=task_id, title="Follow-up: fix the failing tests",
                goal=(f"Every acceptance criterion is met, but the full test run fails: {acceptance.test_summary}.\n\n"
                      f"```\n{acceptance.test_output}\n```\n\nFix the cause in the code."),
                files_to_edit=edit, files_to_read=read, acs=[], no_test=True,
                test_expectation="The existing tests pass.")


def _relevant_files(run: RunV2, tasks: list[Task], text: str, related: list[Task]) -> tuple[list[str], list[str]]:
    """(files to edit, further files to read): the files of the `related` tasks, else the files named in `text`,
    else a few files the finished tasks touched. Files named in `text` come first."""
    tracked = tracked_files(run.repo, "HEAD")
    named = _named_files(text, tracked)
    # a file a finished task planned but never created is not relevant; an unfinished task's still may be
    files = [f for t in related for f in t.files_to_edit if f in tracked or t.status != "done"]
    if not files:
        files = named or [f for t in tasks if t.status == "done" for f in t.files_to_edit if f in tracked][:MAX_TOUCHED]
    files = sorted(dict.fromkeys(files), key=lambda f: f not in named)  # stable: named ones first
    return files[:MAX_FILES], [f for f in files[MAX_FILES:] if f in tracked]


def _named_files(text: str, tracked: list[str]) -> list[str]:
    """Repo files mentioned in the text by path, or by a file name that only one file has."""
    by_name: dict[str, list[str]] = {}
    for path in tracked:
        if not path.startswith("factory-logs/"):
            by_name.setdefault(PurePosixPath(path).name, []).append(path)
    found = []
    for mention in FILE_NAME.findall(text.replace("\\", "/")):
        same_name = by_name.get(PurePosixPath(mention).name, [])
        matches = [p for p in same_name if p == mention or p.endswith("/" + mention) or mention.endswith("/" + p)]
        if len(matches) == 1:
            found.append(matches[0])
    return list(dict.fromkeys(found))
