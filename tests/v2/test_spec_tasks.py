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


def test_test_only_task_is_merged_into_the_code_task_it_covers(tmp_path):
    code = task_json(files_to_edit=["calc.py"])
    tests = task_json(id="T02", title="Test mul", files_to_edit=["test_mul.py"])
    export = task_json(id="T03", title="Export mul", files_to_edit=["calc.py"], depends_on=["T02"])
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([code, tests, export])]})
    first, second = make_tasks(run, SPEC, info())
    assert first.id == "T01" and first.title == "Add mul" and not first.no_test
    assert first.files_to_edit == ["calc.py", "test_mul.py"] and first.files_to_read == ["README.md"]
    assert (second.id, second.title, second.depends_on, second.no_test) == ("T02", "Export mul", ["T01"], False)


def test_code_task_still_needs_a_test_without_any_test_task(tmp_path):
    run, llm, repo = make_run(tmp_path, {"plan": [json.dumps([task_json(files_to_edit=["calc.py"])])]})
    assert [t.no_test for t in make_tasks(run, SPEC, info())] == [False]


def texts(run):
    return "\n".join(e.get("text", "") for e in run.log.since(0) if e["type"] == "decision")


def plan_of(tmp_path, *items, spec=SPEC):
    run, llm, _ = make_run(tmp_path, {"plan": [json.dumps(list(items))]})
    return run, make_tasks(run, spec, info())


def test_merged_task_joins_goals_and_criteria(tmp_path):
    code = task_json(acs=["AC1"], goal="write mul", test_expectation="")
    tests = task_json(id="T02", title="Tests", goal="check mul(0,5)", files_to_edit=["test_calc.py"], acs=["AC2"],
                      files_to_read=["calc.py"], test_expectation="zero case", depends_on=["T01"])
    _, (task,) = plan_of(tmp_path, code, tests)
    assert "write mul" in task.goal and "check mul(0,5)" in task.goal
    assert task.acs == ["AC1", "AC2"] and task.test_expectation == "zero case" and task.depends_on == []
    assert task.files_to_read == ["README.md"]  # calc.py is edited, not only read


def test_tests_for_two_code_tasks_join_the_last_one(tmp_path):
    a = task_json(files_to_edit=["model.py"])
    b = task_json(id="T02", files_to_edit=["api.py"], depends_on=["T01"])
    tests = task_json(id="T03", files_to_edit=["tests/test_all.py"], depends_on=["T01", "T02"], acs=["AC2"])
    run, tasks = plan_of(tmp_path, a, b, tests)
    assert [t.files_to_edit for t in tasks] == [["model.py"], ["api.py", "tests/test_all.py"]]
    assert [t.no_test for t in tasks] == [True, False]
    assert "T01: its tests are planned in T02" in texts(run)


def test_no_merge_when_the_task_would_get_too_big(tmp_path):
    code = task_json(files_to_edit=[f"m{i}.py" for i in range(5)])
    tests = task_json(id="T02", files_to_edit=["tests/test_a.py", "tests/test_b.py"], depends_on=["T01"], acs=["AC2"])
    run, tasks = plan_of(tmp_path, code, tests)
    assert len(tasks) == 2 and [t.no_test for t in tasks] == [True, False]  # the old marking


def test_no_merge_when_it_would_break_the_order(tmp_path):
    code = task_json(files_to_edit=["calc.py"])
    helper = task_json(id="T02", files_to_edit=["helper.py", "test_helper.py"], acs=["AC2"])
    tests = task_json(id="T03", files_to_edit=["test_calc.py"], depends_on=["T02"])
    _, tasks = plan_of(tmp_path, code, helper, tests)
    assert len(tasks) == 3 and tasks[0].no_test and not tasks[2].no_test


def test_tests_planned_before_the_code_join_it(tmp_path):
    tests = task_json(files_to_edit=["test_calc.py"], acs=["AC2"])
    code = task_json(id="T02", files_to_edit=["calc.py"], depends_on=["T01"])
    _, (task,) = plan_of(tmp_path, tests, code)
    assert task.id == "T01" and task.files_to_edit == ["calc.py", "test_calc.py"] and task.depends_on == []


def test_a_task_whose_tests_are_elsewhere_for_other_code_still_needs_a_test(tmp_path):
    one = task_json(files_to_edit=["calc.py", "test_calc.py"])
    other = task_json(id="T02", files_to_edit=["api.py"], acs=["AC2"])
    _, tasks = plan_of(tmp_path, one, other)
    assert [t.no_test for t in tasks] == [False, False]  # used to be True for api.py: merged untested


def test_documentation_only_task_needs_no_test(tmp_path):
    _, tasks = plan_of(tmp_path, task_json(acs=["AC1", "AC2"]), task_json(id="T02", files_to_edit=["README.md"]))
    assert [t.no_test for t in tasks] == [False, True]


def test_plan_is_capped_after_merging(tmp_path):
    pairs = []
    for i in range(6):
        pairs += [task_json(id=f"C{i}", files_to_edit=[f"m{i}.py"], acs=["AC1", "AC2"]),
                  task_json(id=f"X{i}", files_to_edit=[f"test_m{i}.py"], depends_on=[f"C{i}"])]
    _, tasks = plan_of(tmp_path, *pairs)
    assert len(tasks) == 6 and all(len(t.files_to_edit) == 2 and not t.no_test for t in tasks)


def test_uncovered_criterion_is_repaired_once(tmp_path):
    better = [task_json(), task_json(id="T02", title="Zero", acs=["AC2: mul(0,5) == 0"])]
    run, llm, _ = make_run(tmp_path, {"plan": [json.dumps([task_json()]), json.dumps(better)]})
    assert [t.title for t in make_tasks(run, SPEC, info())] == ["Add mul", "Zero"]
    assert len(llm.calls) == 2 and "AC2" in llm.calls[1][1].split("No task lists")[1]
    assert "no task covers AC2" in texts(run) and "still no task" not in texts(run)


def test_criterion_still_uncovered_after_the_repair_is_logged(tmp_path):
    run, llm, _ = make_run(tmp_path, {"plan": [json.dumps([task_json()])] * 2})
    assert len(make_tasks(run, SPEC, info())) == 1 and len(llm.calls) == 2
    assert "still no task for AC2" in texts(run)


def test_planner_is_asked_for_small_tasks():
    from v2.stations.plan2 import SYSTEM
    assert "at most about 5 files_to_edit" in SYSTEM


def test_two_test_tasks_join_the_same_code_task(tmp_path):
    code = task_json(files_to_edit=["calc.py"])
    unit = task_json(id="T02", files_to_edit=["test_calc.py"], acs=["AC2"], depends_on=["T01"])
    more = task_json(id="T03", files_to_edit=["tests/test_more.py"], depends_on=["T01"])
    _, (task,) = plan_of(tmp_path, code, unit, more)
    assert task.files_to_edit == ["calc.py", "test_calc.py", "tests/test_more.py"]
