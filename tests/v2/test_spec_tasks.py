import json

from tests.fakes import FakeLLM
from tests.v2.fixtures import make_python_repo
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.stations.plan2 import make_tasks
from v2.stations.scout import CodebaseInfo
from v2.stations.spec2 import make_spec
from v2.tasks import Task, load_tasks, save_tasks

SPEC = "## Goal\nAdd a mul function.\n## Acceptance criteria\nAC1: mul(2,3) == 6\nAC2: mul(0,5) == 0\n"


def make_run(tmp_path, replies):
    repo = make_python_repo(tmp_path)
    llm = FakeLLM(replies)
    run = RunV2.create(repo, Settings(), {"planner": llm}, echo=False, run_id="T")
    return run, llm, repo


def info():
    return CodebaseInfo(commands={"test": "python -m pytest -q"}, tests_available=True, notes="notes")


def task_json(**over):
    task = {"id": "T01", "title": "Add mul", "goal": "g", "files_to_edit": ["calc.py"],
            "files_to_read": ["README.md"], "acs": ["AC1"], "test_expectation": "test_mul"}
    task.update(over)
    return task


def events(repo):
    lines = (repo / "factory-logs/events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_make_spec_saves_and_uses_notes(tmp_path):
    run, llm, repo = make_run(tmp_path, {"spec": [SPEC]})
    (repo / "factory-logs").mkdir(exist_ok=True)
    (repo / "factory-logs/01-codebase.md").write_text("MODULE-NOTES", encoding="utf-8")
    assert make_spec(run, "add mul", info()) == SPEC
    assert (repo / "factory-logs/02-spec.md").read_text(encoding="utf-8") == SPEC
    prompt = llm.calls[0][1]
    assert "add mul" in prompt and "MODULE-NOTES" in prompt and "python -m pytest -q" in prompt
    assert any(e["type"] == "stage" and e["name"] == "spec" for e in events(repo))


def test_make_spec_feedback(tmp_path):
    run, llm, repo = make_run(tmp_path, {"spec": [SPEC, SPEC + "AC3: x"]})
    make_spec(run, "add mul", info())
    make_spec(run, "add mul", info(), feedback="add AC3", attempt=2)
    assert "add AC3" in llm.calls[1][1] and "AC2: mul(0,5)" in llm.calls[1][1]


def test_tasks_valid_json(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([task_json()])]})
    tasks = make_tasks(run, SPEC, info())
    assert [t.id for t in tasks] == ["T01"] and tasks[0].depends_on == []
    assert json.loads((repo / "factory-logs/tasks.json").read_text(encoding="utf-8"))[0]["title"] == "Add mul"
    assert "| T01 |" in (repo / "factory-logs/tasks.md").read_text(encoding="utf-8")
    assert load_tasks(run) == tasks


def test_tasks_fenced_json_and_id_remap(tmp_path):
    reply = "Here:\n```json\n" + json.dumps([task_json(id="a"), task_json(id="b", depends_on=["a"])]) + "\n```"
    run, llm, repo = make_run(tmp_path, {"plan": [reply]})
    tasks = make_tasks(run, SPEC, info())
    assert [t.id for t in tasks] == ["T01", "T02"] and tasks[1].depends_on == ["T01"]


def test_tasks_repair_then_fallback(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": ["not json", "still not json"]})
    tasks = make_tasks(run, SPEC, info())
    assert len(llm.calls) == 2 and "error" in llm.calls[1][1].lower()
    assert len(tasks) == 1 and tasks[0].id == "T01" and tasks[0].title == "Implement the feature"
    assert tasks[0].acs == ["AC1", "AC2"] and tasks[0].goal == "Add a mul function."
    texts = [e.get("text", "") for e in events(repo) if e["type"] == "decision"]
    assert any("repair" in t for t in texts) and any("fallback" in t for t in texts)


def test_tasks_repair_succeeds(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": ["nope", json.dumps([task_json()])]})
    assert make_tasks(run, SPEC, info())[0].title == "Add mul"


def test_tasks_path_validation(tmp_path):
    bad = task_json(files_to_edit=["../x", "factory-logs/x", "/abs.py", "calc.py", "new_file.py"],
                    files_to_read=["missing.py", ".git/config", "README.md"])
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([bad])]})
    task = make_tasks(run, SPEC, info())[0]
    assert task.files_to_edit == ["calc.py", "new_file.py"] and task.files_to_read == ["README.md"]
    assert any(e["type"] == "decision" and "dropped" in e["text"] for e in events(repo))


def test_tasks_capped(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([task_json(id=f"T{i}") for i in range(12)])]})
    assert len(make_tasks(run, SPEC, info())) == run.settings.limits.max_tasks


def test_save_load_roundtrip(tmp_path):
    run, llm, repo = make_run(tmp_path, {})
    save_tasks(run, [Task("T01", "t", "g", [], [], ["AC1"], "x")])
    assert load_tasks(run)[0].status == "pending"


def test_dot_paths_dropped_and_case_insensitive(tmp_path):
    bad = task_json(files_to_edit=[".", "./", "Factory-Logs/x", ".GIT/y", "calc.py"])
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([bad])]})
    assert make_tasks(run, SPEC, info())[0].files_to_edit == ["calc.py"]


def test_depends_on_validation(tmp_path):
    items = [task_json(id="a", depends_on=["b", "a", "zzz"]), task_json(id="b", depends_on=["a"]),
             task_json(id="c", depends_on="b")]
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps(items)]})
    tasks = make_tasks(run, SPEC, info())
    assert [t.depends_on for t in tasks] == [[], ["T01"], []]
    assert any("dropped dependency" in e.get("text", "") for e in events(repo))


def test_wrapper_and_single_object(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps({"tasks": [task_json()]})]})
    assert len(make_tasks(run, SPEC, info())) == 1
    run, llm, repo = make_run(tmp_path / "b", {"plan": [json.dumps(task_json())]})
    assert make_tasks(run, SPEC, info())[0].files_to_edit == ["calc.py"]


def test_duplicate_ids_and_malformed_goes_to_repair(tmp_path):
    items = [task_json(id="x"), task_json(id="x", depends_on=["x"])]
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps(items)]})
    assert make_tasks(run, SPEC, info())[1].depends_on == ["T01"]
    run, llm, repo = make_run(tmp_path / "c", {"plan": ['[{"title": "t", "files_to_edit": 5}, 3]', "x"]})
    assert make_tasks(run, SPEC, info())[0].id == "T01" and len(llm.calls) == 2


def test_fallback_status_and_spec_feedback_without_spec(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": ["a", "b"], "spec": [SPEC]})
    make_tasks(run, SPEC, info())
    done = [e for e in events(repo) if e["type"] == "station_finished" and e["station"] == "plan"]
    assert done[-1]["status"] == "fallback"
    run.asks["planner"] = llm
    assert make_spec(run, "p", info(), feedback="fix") == SPEC


def test_check_only_tasks_are_dropped(tmp_path):
    work = task_json(files_to_edit=["calc.py"])
    check = task_json(id="T02", title="Run typecheck and build", files_to_edit=[], depends_on=["T01"])
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([work, check])]})
    tasks = make_tasks(run, SPEC, info())
    assert [t.title for t in tasks] == [work["title"]]
    assert "dropped 1 check-only task" in "\n".join(e.get("text", "") for e in run.log.since(0) if e["type"] == "decision")


def test_code_only_task_does_not_need_a_test_when_a_test_task_exists(tmp_path):
    code = task_json(files_to_edit=["calc.py"])
    tests = task_json(id="T02", title="Test mul", files_to_edit=["test_mul.py"])
    export = task_json(id="T03", title="Export mul", files_to_edit=["calc.py"])
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([code, tests, export])]})
    assert [t.no_test for t in make_tasks(run, SPEC, info())] == [True, False, True]  # before or after the test task


def test_code_task_still_needs_a_test_without_any_test_task(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([task_json(files_to_edit=["calc.py"])])]})
    assert [t.no_test for t in make_tasks(run, SPEC, info())] == [False]
