"""Change station (v2): absorb a mid-run change request without losing finished work."""
import json
import re

from v2.runctx2 import RunV2
from v2.stations.plan2 import _clean_depends, _clean_paths, _extract_json_array
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task, save_tasks

LOCKED = ("done", "failed", "running", "skipped", "cancelled")  # finished tasks are never rewritten; a follow-up task is added instead
CHANGE_ERRORS = (Exception,)  # bad replies AND model/transport failures both end in the fallback task

SYSTEM = """You are a software architect. A change request arrived while a build is in progress. Update the spec and the task list.

Reply with a JSON object ONLY (no prose, no code fence):
{"spec": "<the FULL updated spec markdown>", "summary": "<one or two sentences>",
 "ops": {"keep": ["T01"], "update": [{"id": "T03", "title": "...", "goal": "..."}], "cancel": ["T04"],
         "add": [{"title": "...", "goal": "...", "files_to_edit": [], "files_to_read": [], "acs": [],
                  "test_expectation": "...", "no_test": false, "depends_on": []}]}}

Rules: tasks with status done or failed cannot be updated or cancelled; add a new task for follow-up work instead.
"update" entries carry the task id plus only the fields that change (title, goal, files_to_edit, files_to_read,
acs, test_expectation, no_test, depends_on). Keep changes minimal.
An added task holds its code AND its tests, and at most about 5 files_to_edit."""

UPDATABLE = ("title", "goal", "test_expectation")


def _describe(tasks: list[Task]) -> str:
    return "\n".join(f"- {t.id} [{t.status}] {t.title} | files: {', '.join(t.files_to_edit)} | acs: {', '.join(t.acs)}"
                     for t in tasks)


def _check_spec(old: str, new: str) -> None:
    """Refuse a truncated or lossy spec: keep its size, its `## ` headings and every AC id."""
    if len(new) < len(old) * 0.5:
        raise ValueError("the new spec is less than half the length of the old one")
    old_headings = re.findall(r"^##\s.*$", old, re.M)
    if old_headings and not any(h in new for h in old_headings):
        raise ValueError("the new spec lost every section heading of the old one")
    lost = sorted(set(re.findall(r"AC\d+", old)) - set(re.findall(r"AC\d+", new)))
    if lost:
        raise ValueError(f"the new spec dropped acceptance criteria {lost}; keep them all")


def _parse_reply(reply: str, old_spec: str) -> tuple[str, str, dict]:
    items = _extract_json_array(reply)
    data = items[0] if len(items) == 1 and isinstance(items[0], dict) else None
    if data is None or not str(data.get("spec", "")).strip() or not isinstance(data.get("ops"), dict):
        raise ValueError('expected a JSON object with "spec" and "ops"')
    _check_spec(old_spec, str(data["spec"]))
    return str(data["spec"]), str(data.get("summary", "")), data["ops"]


def _number(task_id: str) -> int:
    return max((int(d) for d in re.findall(r"\d+", task_id)), default=0)


def _next_number(tasks: list[Task]) -> int:
    return max((int(d) for t in tasks for d in re.findall(r"\d+", t.id)), default=0) + 1


def _apply_ops(run: RunV2, ops: dict, tasks: list[Task]) -> tuple[list[Task], list[str]]:
    """Apply update/cancel/add to the task list; returns the new list and a readable log of what happened."""
    by_id = {t.id: t for t in tasks}
    applied = []

    def editable(task_id, what) -> Task | None:
        task = by_id.get(str(task_id))
        if task is None or task.status in LOCKED:
            reason = "unknown" if task is None else task.status
            run.log.emit("decision", text=f"change request: cannot {what} {task_id} ({reason}) → ignored")
            return None
        return task

    for item in ops.get("update") or []:
        if not isinstance(item, dict):
            run.log.emit("decision", text=f"change request: ignored a malformed update entry {item!r}")
            continue
        task = editable(item.get("id"), "update")
        if task is None:
            continue
        for key in UPDATABLE:
            if key in item:
                setattr(task, key, str(item[key]))
        if "no_test" in item:
            task.no_test = bool(item["no_test"])
        if "acs" in item:
            task.acs = [str(a) for a in item["acs"] or []]
        if "files_to_edit" in item:
            task.files_to_edit = _clean_paths(run, task.id, item["files_to_edit"], must_exist=False)
        if "files_to_read" in item:
            task.files_to_read = _clean_paths(run, task.id, item["files_to_read"], must_exist=True)
        if "depends_on" in item:
            ids = {t.id: t.id for t in tasks}
            task.depends_on = _clean_depends(run, task.id, item["depends_on"], ids, _number(task.id))
        task.status = "pending"
        applied.append(f"updated {task.id}")
    if ops.get("update"):
        run.log.emit("decision", text=f"change request: updated {[a[8:] for a in applied]}")

    cancelled = []
    for task_id in ops.get("cancel") or []:
        task = editable(task_id, "cancel")
        if task is not None:
            task.status = "cancelled"
            task.notes = "cancelled by change request"
            cancelled.append(task.id)
    if ops.get("cancel"):
        run.log.emit("decision", text=f"change request: cancelled {cancelled}")
    applied += [f"cancelled {i}" for i in cancelled]

    number = _next_number(tasks)
    ids = {t.id: t.id for t in tasks}
    added = []
    for item in ops.get("add") or []:
        if not isinstance(item, dict) or not str(item.get("title", "")).strip():
            run.log.emit("decision", text="change request: dropped an added task without a title")
            continue
        new_id = f"T{number:02d}"
        ids[str(item.get("id", new_id))] = new_id
        number += 1
        added.append(Task(
            id=new_id, title=str(item["title"]), goal=str(item.get("goal") or item["title"]),
            files_to_edit=_clean_paths(run, new_id, item.get("files_to_edit"), must_exist=False),
            files_to_read=_clean_paths(run, new_id, item.get("files_to_read"), must_exist=True),
            acs=[str(a) for a in item.get("acs") or []], test_expectation=str(item.get("test_expectation", "")),
            no_test=bool(item.get("no_test", False)),
            depends_on=_clean_depends(run, new_id, item.get("depends_on"), ids, _number(new_id))))
    if ops.get("add"):
        run.log.emit("decision", text=f"change request: added {[t.id for t in added]}")
    applied += [f"added {t.id}: {t.title}" for t in added]
    return tasks + added, applied


def _fallback(spec: str, cr_id: str, text: str) -> tuple[str, str, dict]:
    """Keep the spec, record the request in it and add one task that applies the request."""
    new_spec = f"{spec.rstrip()}\n\n## Change requests\n- {cr_id}: {text}\n"
    summary = "Fallback: change request recorded in the spec and added as one task."
    ops = {"add": [{"title": f"Apply change request {cr_id}", "goal": text, "acs": [], "files_to_edit": []}]}
    return new_spec, summary, ops


def apply_change(run: RunV2, cr_id: str, text: str, spec: str, tasks: list[Task],
                 info: CodebaseInfo) -> tuple[str, list[Task]]:
    """Ask the planner how the change request alters spec and tasks; fall back to one extra task."""
    run.log.emit("station_started", station="change", attempt=1)
    prompt = (f"Change request {cr_id}:\n{text}\n\nCurrent spec:\n{spec}\n\nCurrent tasks:\n{_describe(tasks)}\n")
    # Model and transport errors (RateLimited included) are deliberately NOT re-raised: a change
    # request must never be lost. If the model is really down, the next task's call will surface it.
    try:
        reply = run.call("planner", "change", SYSTEM, prompt)
    except Exception as error:
        run.log.emit("decision", text=f"change station call failed: {type(error).__name__} → fallback task")
        new_spec, summary, ops = _fallback(spec, cr_id, text)
    else:
        try:
            new_spec, summary, ops = _parse_reply(reply, spec)
        except CHANGE_ERRORS as first_error:
            run.log.emit("decision", text=f"change reply invalid ({first_error}) → asking for a repair")
            repair = (f"{prompt}\nYour previous reply was rejected. Error: {first_error}\n"
                      f"Previous reply:\n{reply[:3000]}\n\nReply again with a valid JSON object only.")
            try:
                new_spec, summary, ops = _parse_reply(run.call("planner", "change", SYSTEM, repair), spec)
            except CHANGE_ERRORS as second_error:
                run.log.emit("decision", text=f"change reply still invalid ({second_error}) → fallback task")
                new_spec, summary, ops = _fallback(spec, cr_id, text)
    new_tasks, applied = _apply_ops(run, ops, tasks)
    run.save(f"changes/{cr_id}-spec-before.md", spec)
    run.save("02-spec.md", new_spec)
    save_tasks(run, new_tasks)
    run.save(f"changes/{cr_id}.md", f"# {cr_id}\n\n## Request\n\n{text}\n\n## Summary\n\n{summary}\n\n"
                                    f"## Ops applied\n\n" + ("\n".join(f"- {a}" for a in applied) or "- none") + "\n")
    run.log.emit("change_request_applied", id=cr_id, summary=summary)
    run.log.emit("station_finished", station="change", status="passed")
    return new_spec, new_tasks
