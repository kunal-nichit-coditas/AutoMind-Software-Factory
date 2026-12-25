import json

import pytest

from tests.v2.fake_engine import FakeEngine
from tests.v2.fake_github import FakeGitHub
from tests.v2.taskloop_helpers import (MUL_CODE, MUL_TEST, decisions, events, head, make_info, make_run,
                                       make_task)
from v2 import taskloop
from v2.repo import GitError, git
from v2.settings import Settings
from v2.taskloop import branch_name, build_instructions, run_task

APPROVE = "Meets AC1.\nVERDICT: APPROVE"
CHANGES = "calc.py: mul must reject strings.\nVERDICT: CHANGES_REQUESTED"
GOOD_EDIT = {"calc.py": MUL_CODE, "test_mul.py": MUL_TEST}


def saved_status(repo, task_id="T01"):
    tasks = json.loads((repo / "factory-logs/tasks.json").read_text(encoding="utf-8"))
    return next(t["status"] for t in tasks if t["id"] == task_id)


def branches(repo):
    return git(["branch", "--format=%(refname:short)"], repo).splitlines()


def tree_is_clean(repo):
    """Nothing changed outside `factory-logs/` (the factory's own notes may still be uncommitted)."""
    status = git(["status", "--porcelain", "-uall", "--", ".", ":(exclude)factory-logs"], repo)
    return status == ""


def test_branch_name():
    assert branch_name(make_task(id="T03", title="Add a Mul() function!")) == "automind/task-03-add-a-mul-function"
    assert branch_name(make_task(), "20261225-1") == "automind/task-01-add-mul-20261225-1"  # unique per run


def test_build_instructions_has_everything_the_coder_needs():
    text = build_instructions(make_task(), make_info(), "")
    for part in ("Add a mul(a, b) function.", "AC1: mul(2, 3) == 6", "calc.py", "test_mul in test_mul.py",
                 "snake_case functions", "Follow the existing style", "add or update tests", "factory-logs/"):
        assert part in text, part
    assert "Previous attempt" not in text
    again = build_instructions(make_task(), make_info(), "tests failed: test_mul")
    assert "Previous attempt" in again and "tests failed: test_mul" in again


def test_build_instructions_for_no_test_task():
    text = build_instructions(make_task(no_test=True), make_info(), "")
    assert "add or update tests" not in text and "No test change is required" in text


def test_happy_path_merges_and_marks_done(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    task = make_task()
    github = FakeGitHub()
    status = run_task(run, task, FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch,
                      github, tasks=[task])
    assert status == "done" and task.status == "done" and saved_status(repo) == "done"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == run.integration_branch
    assert "def mul" in (repo / "calc.py").read_text(encoding="utf-8")
    log = git(["log", "--format=%s", run.integration_branch], repo)
    assert "feat(task-01): Add mul" in log
    assert not any(b.startswith("automind/task-") for b in branches(repo))
    assert (repo / "factory-logs/reviews/T01-1.md").exists()
    assert git(["ls-files", "factory-logs/reviews/T01-1.md"], repo)  # the factory's notes ship with the task
    title, body = next((c[3], c[4]) for c in github.calls if c[0] == "open_pr")
    assert title == "feat(task-01): Add mul"
    for part in ("Add a mul(a, b) function.", "AC1", "calc.py", "test_mul.py", "Gates", "APPROVE", "Meets AC1."):
        assert part in body, part
    pr = events(repo, "pr")[-1]
    assert pr["id"] == "T01" and pr["merged"] and pr["url"].startswith("https://github.com/fake")
    assert [e["status"] for e in events(repo, "task_finished")] == ["done"]
    assert events(repo, "task_started")[0] == {**events(repo, "task_started")[0],
                                               "id": "T01", "title": "Add mul", "attempt": 1}


def test_local_merge_without_github(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    status = run_task(run, make_task(), FakeEngine({"T01": [GOOD_EDIT]}), make_info(),
                      run.integration_branch, None)
    assert status == "done"
    assert events(repo, "pr")[-1]["mode"] == "local"


def test_gate_fails_then_passes(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    engine = FakeEngine({"T01": [{"calc.py": MUL_CODE}, {"test_mul.py": MUL_TEST}]})
    status = run_task(run, make_task(), engine, make_info(), run.integration_branch, None)
    assert status == "done"
    assert [e["attempt"] for e in events(repo, "task_started")] == [1, 2]
    assert [e["ok"] for e in events(repo, "gate_result")] == [False, True]
    assert "Previous attempt" in engine.calls[1][1] and "no test" in engine.calls[1][1]


def test_existing_tests_are_frozen_in_every_attempt(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    weakened = {**GOOD_EDIT, "test_calc.py": "def test_add():\n    assert True\n"}
    status = run_task(run, make_task(), FakeEngine({"T01": [weakened]}), make_info(),
                      run.integration_branch, None)
    assert status == "done"
    assert "add(1, 2) == 3" in (repo / "test_calc.py").read_text(encoding="utf-8")
    assert "frozen test file test_calc.py" in decisions(repo)


def test_tests_created_by_the_task_stay_editable(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    broken = {"calc.py": MUL_CODE, "test_mul.py": MUL_TEST.replace("== 6", "== 7")}
    status = run_task(run, make_task(), FakeEngine({"T01": [broken, {"test_mul.py": MUL_TEST}]}), make_info(),
                      run.integration_branch, None)
    assert status == "done"
    assert "== 6" in (repo / "test_mul.py").read_text(encoding="utf-8")


def test_review_changes_then_rework_then_approve(tmp_path):
    run, repo, reviewer = make_run(tmp_path, {"review": [CHANGES, APPROVE]})
    rework = {"calc.py": MUL_CODE + "\n\ndef _checked(x):\n    return x\n"}
    engine = FakeEngine({"T01": [GOOD_EDIT, rework]})
    status = run_task(run, make_task(), engine, make_info(), run.integration_branch, None)
    assert status == "done" and len(reviewer.calls) == 2
    assert "mul must reject strings" in engine.calls[1][1]
    assert (repo / "factory-logs/reviews/T01-2.md").exists()
    assert "_checked" in (repo / "calc.py").read_text(encoding="utf-8")


def test_review_still_unhappy_after_the_reworks_fails_the_task(tmp_path):
    settings = Settings()
    settings.limits.review_reworks = 2
    run, repo, reviewer = make_run(tmp_path, {"review": [CHANGES] * 3}, settings=settings)
    before = head(repo, run.integration_branch)
    reworks = [{"calc.py": MUL_CODE + f"\n# rework {n}\n"} for n in (1, 2)]
    task = make_task()
    engine = FakeEngine({"T01": [GOOD_EDIT, *reworks]})
    status = run_task(run, task, engine, make_info(), run.integration_branch, None, tasks=[task])
    assert status == "failed" and len(reviewer.calls) == 3 and len(engine.calls) == 3
    assert head(repo, run.integration_branch) == before and tree_is_clean(repo)
    assert "still requests changes after 2 rework(s)" in decisions(repo)
    notes = json.loads((repo / "factory-logs/tasks.json").read_text(encoding="utf-8"))[0]["notes"]
    assert "still requests changes" in notes and "mul must reject strings" in notes and "VERDICT" not in notes


def test_failing_task_leaves_integration_branch_untouched(tmp_path):
    settings = Settings()
    settings.limits.task_attempts = 2
    run, repo, reviewer = make_run(tmp_path, settings=settings)
    before = head(repo, run.integration_branch)
    task = make_task()
    engine = FakeEngine({"T01": [{"calc.py": MUL_CODE}, {"calc.py": MUL_CODE + "# still no test\n"}]})
    status = run_task(run, task, engine, make_info(), run.integration_branch, None, tasks=[task])
    assert status == "failed" and task.status == "failed" and saved_status(repo) == "failed"
    assert head(repo, run.integration_branch) == before
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == run.integration_branch
    assert not any(b.startswith("automind/task-") for b in branches(repo))
    assert tree_is_clean(repo)
    assert "def mul" not in (repo / "calc.py").read_text(encoding="utf-8")
    assert reviewer.calls == [] and len(engine.calls) == 2
    assert events(repo, "task_finished")[-1]["status"] == "failed"
    assert (repo / "factory-logs/events.jsonl").exists()  # the factory's own files survive the cleanup


def test_engine_failure_counts_as_an_attempt(tmp_path):
    settings = Settings()
    settings.limits.task_attempts = 1
    run, repo, _ = make_run(tmp_path, settings=settings)
    status = run_task(run, make_task(), FakeEngine({}), make_info(), run.integration_branch, None)
    assert status == "failed"
    assert "engine" in decisions(repo)


def test_two_tasks_in_a_row_build_on_each_other(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE, APPROVE]})
    first, second = make_task(), make_task(id="T02", title="Add div", files_to_edit=["calc.py", "test_div.py"])
    div_code = MUL_CODE + "\n\ndef div(a, b):\n    return a / b\n"
    div_test = "from calc import div\n\n\ndef test_div():\n    assert div(6, 3) == 2\n"
    engine = FakeEngine({"T01": [GOOD_EDIT], "T02": [{"calc.py": div_code, "test_div.py": div_test}]})
    tasks = [first, second]
    for task in tasks:
        assert run_task(run, task, engine, make_info(), run.integration_branch, None, tasks=tasks) == "done"
    log = git(["log", "--format=%s", run.integration_branch], repo)
    assert "feat(task-01): Add mul" in log and "feat(task-02): Add div" in log
    assert (saved_status(repo, "T01"), saved_status(repo, "T02")) == ("done", "done")
    assert tree_is_clean(repo)


def test_event_log_is_never_committed_with_a_task(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    run_task(run, make_task(), FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch, None)
    assert git(["ls-files", "factory-logs/events.jsonl"], repo) == ""
    assert git(["ls-files", "factory-logs/tasks.md", "factory-logs/reviews"], repo)  # other notes are committed


def test_crash_during_commit_fails_the_task_cleanly(tmp_path, monkeypatch):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    before = head(repo, run.integration_branch)
    task = make_task()

    def crash(*args, **kwargs):
        raise AssertionError("a bug while committing")

    monkeypatch.setattr(taskloop, "commit_all", crash)  # (a reviewer outage no longer fails the task)
    status = run_task(run, task, FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch, None,
                      tasks=[task])
    assert status == "failed" and saved_status(repo) == "failed"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == run.integration_branch
    assert head(repo, run.integration_branch) == before and tree_is_clean(repo)
    assert "crashed: AssertionError" in decisions(repo)


def test_merge_failure_after_commit_returns_to_integration(tmp_path, monkeypatch):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    before = head(repo, run.integration_branch)

    def refuse(*args, **kwargs):
        raise GitError("merge refused")
    monkeypatch.setattr(taskloop, "integrate", refuse)
    status = run_task(run, make_task(), FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch, None)
    assert status == "failed"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == run.integration_branch
    assert head(repo, run.integration_branch) == before and tree_is_clean(repo)
    assert not any(b.startswith("automind/task-") for b in branches(repo))
    assert "could not merge: merge refused" in decisions(repo)
    assert [e["id"] for e in events(repo, "task_started")] == ["T01"]  # the task's events survived


def test_deadline_before_the_task_skips_it(tmp_path):
    settings = Settings()
    settings.limits.deadline_minutes = 0
    run, repo, _ = make_run(tmp_path, settings=settings)
    task = make_task()
    engine = FakeEngine({"T01": [GOOD_EDIT]})
    status = run_task(run, task, engine, make_info(), run.integration_branch, None, tasks=[task])
    assert status == "skipped" and saved_status(repo) == "skipped" and engine.calls == []
    assert "deadline passed" in decisions(repo)


def test_review_rework_gets_two_attempts(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [CHANGES]})
    no_test_change = {"calc.py": MUL_CODE + "\n# rework\n", "test_mul.py": ""}
    engine = FakeEngine({"T01": [GOOD_EDIT, no_test_change, no_test_change, no_test_change]})
    status = run_task(run, make_task(), engine, make_info(), run.integration_branch, None)
    assert status == "failed" and len(engine.calls) == 1 + 2


def test_task_with_nothing_left_to_change_is_done_without_a_commit(tmp_path):
    run, repo, _ = make_run(tmp_path)
    before = head(repo, run.integration_branch)
    engine = FakeEngine({"T01": [{}]})  # the coder runs fine and changes nothing: earlier work covered it
    status = run_task(run, make_task(), engine, make_info(), run.integration_branch, None)
    assert status == "done" and len(engine.calls) == 1
    assert "no changes needed" in decisions(repo)
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == run.integration_branch
    assert head(repo, run.integration_branch) == before


# ------------------------------------------------------------------ "done" needs real, verified work

TRUNCATED, ASKED = {"truncated": True}, {"asked_questions": True}


def one_attempt():
    settings = Settings()
    settings.limits.task_attempts = 1
    return settings


@pytest.mark.parametrize("flags", [TRUNCATED, ASKED, {"completed": False}, {"ok": False}])
def test_an_unclean_edit_without_changes_is_never_done(tmp_path, flags):
    run, repo, _ = make_run(tmp_path, settings=one_attempt())
    status = run_task(run, make_task(), FakeEngine({"T01": [({}, flags)]}), make_info(), run.integration_branch, None)
    assert status == "failed" and "no changes needed" not in decisions(repo)


@pytest.mark.parametrize("flags, told", [(TRUNCATED, "cut off"), (ASKED, "Nobody can answer questions")])
def test_unfinished_edits_get_specific_feedback(tmp_path, flags, told):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    engine = FakeEngine({"T01": [({}, flags), GOOD_EDIT]})
    assert run_task(run, make_task(), engine, make_info(), run.integration_branch, None) == "done"
    assert told in engine.calls[1][1]


def test_a_truncated_edit_with_files_is_continued_not_merged(tmp_path):
    run, repo, reviewer = make_run(tmp_path, {"review": [APPROVE]})
    engine = FakeEngine({"T01": [(GOOD_EDIT, TRUNCATED), {"calc.py": MUL_CODE + "\n# finished\n"}]})
    assert run_task(run, make_task(), engine, make_info(), run.integration_branch, None) == "done"
    assert len(engine.calls) == 2 and len(reviewer.calls) == 1
    assert "are kept" in engine.calls[1][1]
    assert (repo / "test_mul.py").is_file() and "# finished" in (repo / "calc.py").read_text(encoding="utf-8")


def test_unfinished_edit_keeps_the_earlier_gate_failures_in_the_feedback(tmp_path):
    run, _, _ = make_run(tmp_path, {"review": [APPROVE]})
    engine = FakeEngine({"T01": [{"calc.py": MUL_CODE}, ({}, TRUNCATED), {"test_mul.py": MUL_TEST}]})
    assert run_task(run, make_task(), engine, make_info(), run.integration_branch, None) == "done"
    assert "cut off" in engine.calls[2][1] and "no test was added" in engine.calls[2][1]


def test_empty_files_are_never_merged(tmp_path):
    run, repo, reviewer = make_run(tmp_path, settings=one_attempt())
    before = head(repo, run.integration_branch)
    engine = FakeEngine({"T01": [{"solver.py": "", "test_solver.py": ""}]})
    status = run_task(run, make_task(), engine, make_info(tests_available=False), run.integration_branch, None)
    assert status == "failed" and reviewer.calls == [] and head(repo, run.integration_branch) == before


def test_only_reverted_edits_are_not_nothing_to_do(tmp_path):
    run, _, _ = make_run(tmp_path, settings=one_attempt())
    for edit in ({"go.sum": "x\n"}, {"test_calc.py": "def test_add():\n    pass\n"}):
        assert run_task(run, make_task(), FakeEngine({"T01": [edit]}), make_info(), run.integration_branch, None) == "failed"


def test_no_reviewer_and_no_tests_fails_the_task(tmp_path):
    run, repo, _ = make_run(tmp_path, {})  # no review reply: the reviewer call raises
    task = make_task()
    status = run_task(run, task, FakeEngine({"T01": [GOOD_EDIT]}), make_info(tests_available=False),
                      run.integration_branch, None)
    assert status == "failed" and "nothing has verified" in task.notes


def test_coder_and_pr_see_the_criterion_text(tmp_path):
    run, _, _ = make_run(tmp_path, {"review": [APPROVE]})
    run.save("02-spec.md", "## Acceptance criteria\n1. AC1: mul(2, 3) returns 6\n")
    engine, github = FakeEngine({"T01": [GOOD_EDIT]}), FakeGitHub()
    assert run_task(run, make_task(acs=["AC1"]), engine, make_info(), run.integration_branch, github) == "done"
    body = next(c[4] for c in github.calls if c[0] == "open_pr")
    assert "- AC1: mul(2, 3) returns 6" in engine.calls[0][1] and "- AC1: mul(2, 3) returns 6" in body


def test_instructions_demand_autonomy_and_complete_files():
    text = build_instructions(make_task(), make_info(), "")
    assert "never ask questions" in text and "complete implementation" in text


def test_failed_ci_fails_the_task_and_merges_nothing(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    before = head(repo, run.integration_branch)
    task, github = make_task(), FakeGitHub(checks="failed")
    status = run_task(run, task, FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch, github, tasks=[task])
    assert status == "failed"
    assert "CI checks failed" in task.notes and "build" in task.notes and "boom" in task.notes
    assert head(repo, run.integration_branch) == before
    assert not any(c[0] == "merge_pr" for c in github.calls)


def test_ci_settings_reach_integrate_and_a_timeout_is_logged(tmp_path):
    settings = Settings()
    settings.git.checks_timeout_s = 7
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]}, settings=settings)
    github = FakeGitHub(checks="timeout")
    assert run_task(run, make_task(), FakeEngine({"T01": [GOOD_EDIT]}), make_info(), run.integration_branch, github) == "done"
    assert any(c[0] == "wait_for_checks" and c[2] == 7 for c in github.calls)
    assert "not verified by CI" in decisions(repo)
