"""Plan station (v2): spec + codebase notes -> ordered small tasks in `factory-logs/tasks.json`."""
import json
import re
from dataclasses import asdict, replace
from pathlib import PurePosixPath

from v2.runctx2 import RunV2
from v2.standards import guidance_for
from v2.stations.accept import ac_ids
from v2.stations.gates import looks_like_test
from v2.stations.scout import CodebaseInfo
from v2.stations.spec2 import NOTES_CHARS
from v2.tasks import Task, save_tasks

MAX_MERGED_FILES = 6  # a test-only task is not folded into its code task beyond this many files to edit
DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt"}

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
Keep each task to at most about 5 files_to_edit (tests included): split a bigger piece of work into tasks that each deliver working, tested code. Never put the tests of a task's code in another task.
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
    tasks = _join_tests_with_code(run, tasks)
    max_tasks = run.settings.limits.max_tasks
    if len(tasks) > max_tasks:
        run.log.emit("decision", text=f"plan has {len(tasks)} tasks → keeping the first {max_tasks}")
        tasks = tasks[:max_tasks]
    return _renumber(tasks)


# ------------------------------------------------------------ code and its tests belong in one task

def _is_test_only(task: Task) -> bool:
    return bool(task.files_to_edit) and all(looks_like_test(f) for f in task.files_to_edit)


def _is_docs_only(task: Task) -> bool:
    return bool(task.files_to_edit) and all(PurePosixPath(f).suffix.lower() in DOC_SUFFIXES for f in task.files_to_edit)


def _is_code_only(task: Task) -> bool:
    return (not task.no_test and bool(task.files_to_edit) and not _is_docs_only(task)
            and not any(looks_like_test(f) for f in task.files_to_edit))


def _subject(path: str) -> str:
    """What a file is about, by name: `calc` for calc.py, test_calc.py and calc.test.ts."""
    name = PurePosixPath(path).name.split(".")[0].lower()
    return re.sub(r"^tests?_|[_-]?(tests?|spec)$", "", name)


def _covered_by(test: Task, tasks: list[Task], joined: set[str]) -> list[Task]:
    """The code tasks a test-only task tests: by dependency, files or names, else by shared criteria. They are
    code-only, or (`joined`) were so until another test-only task was merged into them."""
    code = [t for t in tasks if _is_code_only(t) or t.id in joined]
    subjects = {_subject(f) for f in test.files_to_edit} - {""}
    direct = [t for t in code if t.id in test.depends_on or set(t.files_to_edit) & set(test.files_to_read)
              or subjects & {_subject(f) for f in t.files_to_edit}]
    return direct or [t for t in code if t.criteria() & test.criteria()] or (code if len(code) == 1 else [])


def _union(*lists: list[str]) -> list[str]:
    return list(dict.fromkeys(item for items in lists for item in items))


def _merged(code: Task, test: Task) -> Task:
    """The code task with the test task's work added."""
    edit = _union(code.files_to_edit, test.files_to_edit)
    return replace(code, goal=f"{code.goal}\n\nTests, in this same task: {test.goal}", files_to_edit=edit,
                   files_to_read=[f for f in _union(code.files_to_read, test.files_to_read) if f not in edit],
                   acs=_union(code.acs, test.acs), no_test=False,
                   test_expectation=" ".join(_union([code.test_expectation], [test.test_expectation])).strip(),
                   depends_on=[d for d in _union(code.depends_on, test.depends_on) if d not in (code.id, test.id)])


def _merge_into(tasks: list[Task], code: Task, test: Task) -> list[Task] | None:
    """The task list with `test` folded into `code`; None when that would be too big or break the order."""
    joined = _merged(code, test)
    if len(joined.files_to_edit) > MAX_MERGED_FILES:
        return None
    result, seen = [], set()
    for task in tasks:
        if task.id == test.id:
            continue
        task = joined if task.id == code.id else replace(
            task, depends_on=_union([code.id if d == test.id else d for d in task.depends_on]))
        if not set(task.depends_on) <= seen:  # it would need a later task (or itself)
            return None
        seen.add(task.id)
        result.append(task)
    return result


def _join_tests_with_code(run: RunV2, tasks: list[Task]) -> list[Task]:
    """Fold a test-only task into the code task it covers, so that no code is merged untested.

    With several covered tasks the tests join the last one written before them (all the code exists by then);
    the earlier ones, and the covered tasks of a test task that cannot be merged, need no test of their own."""
    joined: set[str] = set()
    for test in [t for t in tasks if _is_test_only(t)]:
        order = [t.id for t in tasks]
        covered = _covered_by(test, tasks, joined)
        before = [t for t in covered if order.index(t.id) < order.index(test.id)]
        target = before[-1] if before else covered[0] if covered else None
        merged = _merge_into(tasks, target, test) if target else None
        if merged:
            tasks = merged
            joined.add(target.id)
            run.log.emit("decision", text=f"plan: merged test-only task {test.id} into {target.id} → code and its "
                                          "tests are one task")
            untested = before[:-1]
        else:
            untested = covered
        for task in tasks:
            if task.id in {t.id for t in untested} and _is_code_only(task):
                task.no_test = True
                run.log.emit("decision", text=f"{task.id}: its tests are planned in "
                                              f"{target.id if merged else test.id} → no test change required here")
    for task in tasks:
        if _is_docs_only(task) and not task.no_test:
            task.no_test = True
            run.log.emit("decision", text=f"{task.id}: documentation only → no test change required")
    return tasks


def _renumber(tasks: list[Task]) -> list[Task]:
    """Ids T01, T02, ... in order again, `depends_on` following."""
    ids = {t.id: f"T{number:02d}" for number, t in enumerate(tasks, 1)}
    return [replace(t, id=ids[t.id], depends_on=[ids[d] for d in t.depends_on]) for t in tasks]


def uncovered_acs(spec: str, tasks: list[Task]) -> list[str]:
    """The spec's criteria that no task lists."""
    listed = {ac for t in tasks for ac in t.criteria()}
    return [ac for ac in ac_ids(spec) if ac not in listed]


def _fallback_task(spec: str) -> Task:
    """One task covering the whole spec, used when the planner cannot produce a usable list."""
    match = re.search(r"#+\s*Goal\s*\n(.*?)(?=\n#+\s|\Z)", spec, re.S | re.I)
    goal = (match.group(1).strip() if match else "") or spec.strip()[:500]
    acs = list(dict.fromkeys(re.findall(r"AC\d+", spec)))
    return Task("T01", "Implement the feature", goal, [], [], acs, "Add or update tests covering the acceptance criteria.")


def _cover_all_criteria(run: RunV2, spec: str, tasks: list[Task], system: str, prompt: str) -> list[Task]:
    """Every criterion needs a task: ask once for a plan that covers the missing ones, then log what is left."""
    missing = uncovered_acs(spec, tasks)
    if not missing:
        return tasks
    run.log.emit("decision", text=f"plan: no task covers {', '.join(missing)} → asking for a repair")
    repair = (f"{prompt}\nYour previous plan:\n{json.dumps([asdict(t) for t in tasks], ensure_ascii=False)}\n\n"
              f"No task lists these acceptance criteria in its \"acs\": {', '.join(missing)}. Reply with the full "
              "JSON array again, in which every criterion is covered by some task.")
    try:
        repaired = _parse_tasks(run, run.call("planner", "plan", system, repair))
    except Exception as error:  # a usable plan is already there: keep it
        run.log.emit("decision", text=f"plan: the repair is not usable ({type(error).__name__}) → keeping the plan")
        repaired = tasks
    if len(uncovered_acs(spec, repaired)) < len(missing):
        tasks = repaired
    still_missing = uncovered_acs(spec, tasks)
    if still_missing:
        run.log.emit("decision", text=f"plan: still no task for {', '.join(still_missing)} → Accept checks them")
    return tasks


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
    tasks = _cover_all_criteria(run, spec, tasks, system, prompt)
    save_tasks(run, tasks)
    run.log.emit("station_finished", station="plan", status="fallback" if fell_back else "passed")
    return tasks
