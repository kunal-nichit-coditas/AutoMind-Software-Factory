"""Plan station (v2): spec + codebase notes -> ordered small tasks in `factory-logs/tasks.json`."""
import json
import re
from pathlib import PurePosixPath

from v2.runctx2 import RunV2
from v2.standards import guidance_for
from v2.stations.scout import CodebaseInfo
from v2.stations.spec2 import NOTES_CHARS
from v2.tasks import Task, save_tasks

SYSTEM = """You are a software architect planning changes to an EXISTING codebase. Break the spec into a short ordered list of small tasks; each must fit one coding-assistant session.

Reply with a JSON array ONLY (no prose, no code fence). Each element is an object with exactly these keys:
  "id": "T01", "T02", ... in order
  "title": short title
  "goal": what to implement, concrete enough to follow without guessing
  "files_to_edit": repo-relative paths to change or create
  "files_to_read": repo-relative paths of existing files worth reading for context
  "acs": the acceptance criteria ids this task covers, e.g. ["AC1"]
  "test_expectation": which tests to add or update, and what they check
  "no_test": true only when the task has no meaningful test (docs, config)
  "depends_on": ids of earlier tasks this one needs ([] if none)

Every acceptance criterion must be covered by some task. Reuse existing modules and conventions. Use at most {max_tasks} tasks.
Every task must change files: never plan a task that only runs tests, typecheck, build, lint or a review (the factory runs all of those after every task). Keep a function, its export and its tests in ONE task; fewer, complete tasks are better than many tiny ones.
The README must describe the new feature: put README.md in the files_to_edit of the last task (or of the one that finishes the feature)."""


def _extract_json_array(text: str) -> list:
    """Parse the reply: an array, a {"tasks": [...]} wrapper or one bare task object."""
    starts = [i for i in (text.find("["), text.find("{")) if i != -1]
    if not starts:
        raise ValueError("no JSON found in the reply")
    start = min(starts)
    end = text.rfind("]" if text[start] == "[" else "}")
    if end <= start:
        raise ValueError("unterminated JSON in the reply")
    data = json.loads(text[start:end + 1])
    if isinstance(data, dict):
        data = data["tasks"] if isinstance(data.get("tasks"), list) else [data]
    return data


def _clean_paths(run: RunV2, task_id: str, paths, must_exist: bool) -> list[str]:
    """Keep relative, in-repo, non-factory-logs/.git paths (existing ones when `must_exist`)."""
    kept = []
    for raw in paths if isinstance(paths, list) else []:
        text = str(raw).replace("\\", "/")
        pure = PurePosixPath(text)
        parts = pure.parts
        first = parts[0].lower() if parts else ""
        resolved = (run.repo / text).resolve()
        reason = None
        if not parts:
            reason = "empty path"
        elif pure.is_absolute() or re.match(r"^[A-Za-z]:", text) or ".." in parts:
            reason = "not a relative path inside the repo"
        elif first in ("factory-logs", ".git"):
            reason = "under factory-logs/ or .git/"
        elif run.repo.resolve() not in resolved.parents:
            reason = "outside the repo"
        elif must_exist and not resolved.is_file():
            reason = "file does not exist"
        if reason:
            run.log.emit("decision", text=f"{task_id}: dropped path '{raw}' ({reason})")
        else:
            kept.append(text)
    return kept


def _clean_depends(run: RunV2, task_id: str, raw, new_ids: dict[str, str], number: int) -> list[str]:
    """Keep only dependencies on EARLIER tasks (by their new ids); log anything dropped."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        run.log.emit("decision", text=f"{task_id}: depends_on is not a list → ignored")
        return []
    kept = []
    for dep in map(str, raw):
        new = new_ids.get(dep)
        if new and int(new[1:]) < number:
            kept.append(new)
        else:
            run.log.emit("decision", text=f"{task_id}: dropped dependency '{dep}' (unknown, forward or self reference)")
    return kept


def _parse_tasks(run: RunV2, reply: str) -> list[Task]:
    """Turn the model reply into validated tasks; raise ValueError when it is unusable."""
    items = _extract_json_array(reply)
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        raise ValueError("expected a non-empty JSON array of task objects")
    editing = [item for item in items if not isinstance(item, dict) or item.get("files_to_edit")]
    if editing and len(editing) < len(items):
        dropped = [str(item.get("title", "")) for item in items if isinstance(item, dict) and not item.get("files_to_edit")]
        run.log.emit("decision", text=f"dropped {len(dropped)} check-only task(s) with no files to edit "
                                      f"({'; '.join(dropped)[:150]}) → the gates check every task anyway")
        items = editing
    max_tasks = run.settings.limits.max_tasks
    if len(items) > max_tasks:
        run.log.emit("decision", text=f"plan has {len(items)} tasks → keeping the first {max_tasks}")
        items = items[:max_tasks]
    new_ids = {}
    for number, item in enumerate(items, 1):
        old = str(item.get("id", ""))
        if old in new_ids:
            run.log.emit("decision", text=f"duplicate task id '{old}' → depends_on will point at the first one")
        else:
            new_ids[old] = f"T{number:02d}"
    tasks = []
    for number, item in enumerate(items, 1):
        if not str(item.get("title", "")).strip():
            raise ValueError(f"task {number} has no title")
        task_id = f"T{number:02d}"
        depends = _clean_depends(run, task_id, item.get("depends_on"), new_ids, number)
        tasks.append(Task(
            id=task_id, title=str(item["title"]), goal=str(item.get("goal") or item["title"]),
            files_to_edit=_clean_paths(run, task_id, item.get("files_to_edit"), must_exist=False),
            files_to_read=_clean_paths(run, task_id, item.get("files_to_read"), must_exist=True),
            acs=[str(a) for a in item.get("acs") or []], test_expectation=str(item.get("test_expectation", "")),
            no_test=bool(item.get("no_test", False)), depends_on=depends))
    _tests_in_their_own_task(run, tasks)
    return tasks


def _tests_in_their_own_task(run: RunV2, tasks: list[Task]) -> None:
    """When the plan puts tests in a task of their own, a code-only task cannot add a test (it may only edit its
    own files): it must not be failed for "no test changed". The test task and Accept still check the code."""
    from v2.stations.gates import looks_like_test
    test_tasks = [t for t in tasks if any(looks_like_test(f) for f in t.files_to_edit)]
    for task in tasks:
        if task.no_test or not task.files_to_edit or any(looks_like_test(f) for f in task.files_to_edit):
            continue
        if test_tasks:
            task.no_test = True
            run.log.emit("decision", text=f"{task.id}: tests are planned in their own task "
                                          f"({', '.join(t.id for t in test_tasks)}) → no test change required here")


def _fallback_task(spec: str) -> Task:
    """One task covering the whole spec, used when the planner cannot produce a usable list."""
    match = re.search(r"#+\s*Goal\s*\n(.*?)(?=\n#+\s|\Z)", spec, re.S | re.I)
    goal = (match.group(1).strip() if match else "") or spec.strip()[:500]
    acs = list(dict.fromkeys(re.findall(r"AC\d+", spec)))
    return Task("T01", "Implement the feature", goal, [], [], acs, "Add or update tests covering the acceptance criteria.")


def make_tasks(run: RunV2, spec: str, info: CodebaseInfo) -> list[Task]:
    """Ask the planner for tasks; repair once on a bad reply, then fall back to a single task."""
    run.log.emit("stage", name="plan")
    run.log.emit("station_started", station="plan", attempt=1)
    notes_path = run.factory_dir / "01-codebase.md"
    notes = notes_path.read_text(encoding="utf-8") if notes_path.exists() else info.notes
    system = SYSTEM.format(max_tasks=run.settings.limits.max_tasks)
    prompt = f"Spec:\n{spec}\n\nCodebase notes:\n{notes[:NOTES_CHARS]}\n"
    standards = guidance_for(info, run.settings)
    if standards:
        prompt += f"\n{standards}\n\nPlan tasks that comply with these standards.\n"
    fell_back = False
    reply = run.call("planner", "plan", system, prompt)
    try:
        tasks = _parse_tasks(run, reply)
    except (ValueError, TypeError, IndexError, KeyError, AttributeError) as first_error:
        run.log.emit("decision", text=f"task plan invalid ({first_error}) → asking for a repair")
        repair = (f"{prompt}\nYour previous reply was rejected. Error: {first_error}\n"
                  f"Previous reply:\n{reply[:3000]}\n\nReply again with a valid JSON array only.")
        try:
            tasks = _parse_tasks(run, run.call("planner", "plan", system, repair))
        except (ValueError, TypeError, IndexError, KeyError, AttributeError) as second_error:
            run.log.emit("decision", text=f"task plan still invalid ({second_error}) → fallback to one task")
            tasks = [_fallback_task(spec)]
            fell_back = True
    save_tasks(run, tasks)
    run.log.emit("station_finished", station="plan", status="fallback" if fell_back else "passed")
    return tasks
