"""Accept's evidence and the follow-up tasks made from it."""
import json

from tests.v2.taskloop_helpers import decisions, make_info, make_run, make_task, write
from tests.v2.test_scout import BROKEN
from v2.orchestrator import final_status
from v2.repo import commit_all
from v2.stations.accept import AcceptResult, accept, parse_ac_evidence, parse_ac_verdicts
from v2.stations.followup import follow_up_tasks

SPEC = "## Acceptance criteria\n" + "".join(f"{n}. AC{n}: thing {n} works\n" for n in range(1, 6))


def result(unmet, **over):
    acs = {f"AC{n}": n not in unmet for n in range(1, 6)}
    return AcceptResult(**{"acs": acs, "tests_ok": True, "lint_ok": True, **over})


def repo_with_files(tmp_path, *paths):
    run, repo, _ = make_run(tmp_path)
    for path in paths:
        write(repo, path, "x\n")
    commit_all(repo, "files")
    return run, repo


# ------------------------------------------------------------------ evidence

def test_evidence_per_criterion_is_read():
    reply = json.dumps({"AC1": {"met": True, "evidence": "calc.py: ok"}, "AC2": {"met": False, "evidence": "div missing"}})
    assert parse_ac_verdicts(reply, ["AC1", "AC2"]) == ({"AC1": True, "AC2": False}, "")
    assert parse_ac_evidence(reply, ["AC1", "AC2"]) == {"AC1": "calc.py: ok", "AC2": "div missing"}


def test_evidence_of_the_short_form_comes_from_the_notes():
    reply = '{"AC1": false, "AC2": true, "AC3": false, "notes": "AC1: no budget. AC3 & AC4: strips text."}'
    assert parse_ac_evidence(reply, ["AC1", "AC2", "AC3"]) == {"AC1": "AC1: no budget.", "AC3": "AC3 & AC4: strips text."}
    assert parse_ac_evidence('{"AC2": false, "notes": "div missing"}', ["AC2"]) == {"AC2": "div missing"}
    assert parse_ac_evidence("no json", ["AC1"]) == {}


# ------------------------------------------------------------------ follow-ups

def test_one_follow_up_per_criterion_with_only_its_own_files_and_notes(tmp_path):
    run, _ = repo_with_files(tmp_path, "a.py", "b.py", "c.py")
    tasks = [make_task(id="T01", files_to_edit=["a.py"], acs=["AC1"], status="done"),
             make_task(id="T02", files_to_edit=["b.py", "never_made.py"], acs=["AC2: thing 2 works"], status="done")]
    acceptance = result({1, 2}, evidence={"AC1": "a.py: wrong", "AC2": "b.py: missing"})
    first, second = follow_up_tasks(run, SPEC, tasks, acceptance)
    assert (first.id, first.acs, first.files_to_edit) == ("T03", ["AC1"], ["a.py"])
    assert (second.id, second.acs, second.files_to_edit) == ("T04", ["AC2"], ["b.py"])
    assert "AC1: thing 1 works" in first.goal and "a.py: wrong" in first.goal and "b.py" not in first.goal


def test_at_most_three_follow_ups_the_last_takes_the_rest(tmp_path):
    run, _ = repo_with_files(tmp_path, "a.py")
    tasks = follow_up_tasks(run, SPEC, [make_task(files_to_edit=["a.py"], status="done")], result({1, 2, 3, 4, 5}))
    assert [t.acs for t in tasks] == [["AC1"], ["AC2"], ["AC3", "AC4", "AC5"]]


def test_files_named_by_the_reviewer_when_no_task_lists_the_criterion(tmp_path):
    run, _ = repo_with_files(tmp_path, "src/a.py", "src/b.py")
    done = make_task(files_to_edit=["src/b.py"], acs=["AC1"], status="done")
    task, = follow_up_tasks(run, SPEC, [done], result({2}, evidence={"AC2": "In `a.py`: missing; nowhere.py too"}))
    assert task.files_to_edit == ["src/a.py"]


def test_at_most_five_touched_files_as_a_last_resort_and_six_related_ones(tmp_path):
    names = [f"m{i}.py" for i in range(8)]
    run, _ = repo_with_files(tmp_path, *names)
    task, = follow_up_tasks(run, SPEC, [make_task(files_to_edit=names, acs=["AC1"], status="done")], result({2}))
    assert task.files_to_edit == names[:5]
    task, = follow_up_tasks(run, SPEC, [make_task(files_to_edit=names, acs=["AC2"], status="done")],
                            result({2}, evidence={"AC2": "m7.py is wrong"}))
    assert task.files_to_edit == ["m7.py", *names[:5]] and task.files_to_read == ["m5.py", "m6.py"]


def test_the_notes_of_a_failed_task_reach_its_follow_up(tmp_path):
    run, _ = repo_with_files(tmp_path, "a.py")
    failed = make_task(files_to_edit=["a.py", "new.py"], acs=["AC1"], status="failed", notes="reviewer: SQL injection in a.py")
    task, = follow_up_tasks(run, SPEC, [failed], result({1}))
    assert "SQL injection" in task.goal and task.files_to_edit == ["a.py", "new.py"]


def test_failing_tests_with_every_criterion_met_get_a_follow_up(tmp_path):
    run, _ = repo_with_files(tmp_path, "a.py")
    failing = result(set(), tests_ok=False, test_summary="1 passed, 1 failed", test_output="a.py:3: AssertionError")
    task, = follow_up_tasks(run, SPEC, [make_task(files_to_edit=["calc.py"], status="done")], failing)
    assert "AssertionError" in task.goal and task.files_to_edit == ["a.py"] and task.no_test
    not_run = result(set(), tests_ok=False, tests_not_run="broken")
    assert follow_up_tasks(run, SPEC, [], not_run) == follow_up_tasks(run, SPEC, [], result(set())) == []


# ------------------------------------------------------------------ tests that did not run

def accepted(tmp_path, command):
    run, repo, reviewer = make_run(tmp_path, {"accept": ['{"AC1": true}']})
    info = make_info(tests_available=False, tests_problem="exit code 1", baseline_passed=0,
                     commands={"install": "", "test": command, "lint": ""})
    return accept(run, "AC1: mul works", info, run.integration_branch, "main"), repo, reviewer, info


def test_tests_that_never_ran_are_not_ok_and_never_done(tmp_path):
    outcome, repo, reviewer, _ = accepted(tmp_path, BROKEN)
    assert not outcome.tests_ok and "exit code 1" in outcome.tests_not_run
    assert final_status([make_task(status="done")], outcome) == "PARTIAL"
    page = (repo / "factory-logs/acceptance.md").read_text(encoding="utf-8")
    assert "Tests: NOT RUN" in page and "tests NOT RUN" in decisions(repo) and "NOT RUN" in reviewer.calls[0][1]


def test_tests_that_work_by_accept_are_used(tmp_path):
    outcome, repo, _, info = accepted(tmp_path, "python -m pytest -q")
    assert outcome.tests_ok and outcome.passed == 2 and not outcome.tests_not_run
    assert info.tests_available and info.baseline_passed == 2  # follow-up tasks are gated with them
    assert final_status([make_task(status="done")], outcome) == "DONE"


def test_no_test_command_keeps_the_status_but_is_never_called_ok(tmp_path):
    outcome, repo, _, _ = accepted(tmp_path, "")
    assert final_status([make_task(status="done")], outcome) == "DONE"
    page = (repo / "factory-logs/acceptance.md").read_text(encoding="utf-8")
    assert "NOT RUN" in page and "tests ok" not in decisions(repo)
