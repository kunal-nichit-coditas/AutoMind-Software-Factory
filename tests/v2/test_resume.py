"""An interrupted run is continued: finished stations and tasks are not done again."""
import json

import pytest

from tests.v2.fake_engine import FakeEngine
from tests.v2.fixtures import make_python_repo
from tests.v2.taskloop_helpers import decisions, events
from tests.v2.test_orchestrator import DIV_EDIT, MUL_EDIT, fake, porcelain, statuses
from v2.orchestrator import run_v2
from v2.repo import commit_all, git
from v2.resume import find_interrupted
from v2.settings import Settings

PROBLEM = "Add mul and div"
ACCEPTED = ['{"AC1": true, "AC2": true}']


class Interrupting(FakeEngine):
    """Finishes T01, then the process is interrupted while T02 is half done."""

    def edit(self, run, task, instructions):
        result = super().edit(run, task, instructions)
        if task.id == "T02":
            raise KeyboardInterrupt
        return result


def start(repo, asks, engine, run_id, problem=PROBLEM, **kw):
    return run_v2(repo, problem, Settings(), asks, engine, None, None, run_id=run_id, echo=False, **kw)


@pytest.fixture
def crashed(tmp_path):
    repo = make_python_repo(tmp_path)
    base = git(["rev-parse", "HEAD"], repo)
    with pytest.raises(KeyboardInterrupt):
        start(repo, fake()[1], Interrupting({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}), "R1")
    return repo, base


def state(repo):
    return json.loads((repo / "factory-logs/run-state.json").read_text(encoding="utf-8"))


def test_crashed_run_continues_with_the_open_task(crashed):
    repo, base = crashed
    assert state(repo)["status"] == "CRASHED" and state(repo)["base_sha"] == base
    llm, asks = fake(scout=[], spec=[], plan=[], accept=ACCEPTED)  # asking any of them again would crash
    engine = FakeEngine({"T02": [DIV_EDIT]})
    created = []
    assert start(repo, asks, engine, "R2", on_run_created=lambda run, inbox: created.append(run)) == "DONE"
    assert {task for task, _ in engine.calls} == {"T02"}
    assert statuses(repo, "main") == {"T01": "done", "T02": "done"} and porcelain(repo) == ""
    assert "resuming interrupted run R1: 1 of 2 task(s) done" in decisions(repo)
    assert events(repo, "run_started")[0]["resumed_from"] == ["R1"]
    assert created[0].base_sha == base and created[0].elapsed_s() < 3600
    assert state(repo)["status"] == "DONE"
    report = (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")
    assert "Continues interrupted run(s): `R1`" in report
    assert "| T01 | Add mul | done | local |" in report  # its merge is in the interrupted run's log
    assert git(["ls-files", "factory-logs/runs/R1/events.jsonl"], repo)


def test_killed_run_on_a_task_branch_continues(crashed):
    repo, _ = crashed
    # what a kill leaves: no clean-up, a task branch with half-done work and uncommitted notes
    git(["checkout", "-q", "-B", "automind/task-02-add-div"], repo)
    (repo / "half.py").write_text("committed on the task branch only\n", encoding="utf-8")
    commit_all(repo, "half a task")
    (repo / "calc.py").write_text("half done\n", encoding="utf-8")
    (repo / "factory-logs/run-state.json").write_text(json.dumps({**state(repo), "status": "RUNNING"}), encoding="utf-8")
    llm, asks = fake(scout=[], spec=[], plan=[], accept=ACCEPTED)
    assert start(repo, asks, FakeEngine({"T02": [DIV_EDIT]}), "R2") == "DONE"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main" and porcelain(repo) == ""
    assert not (repo / "half.py").exists() and "def div" in (repo / "calc.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("change,reason", [
    ({"problem": "Something else"}, "different problem"),
    ({"resume": False}, "resume is off"),
])
def test_other_problem_or_no_resume_starts_fresh(crashed, change, reason):
    repo, _ = crashed
    llm, asks = fake(accept=ACCEPTED)
    kw = {"problem": PROBLEM, **change}
    start(repo, asks, FakeEngine({"T02": [DIV_EDIT]}), "R2", **kw)
    assert [station for station, _ in llm.calls][:3] == ["scout", "spec", "plan"]
    assert reason in decisions(repo)


def test_what_cannot_be_resumed(crashed):
    repo, _ = crashed
    path = repo / "factory-logs/run-state.json"
    good = state(repo)

    def reason(**change):
        path.write_text(json.dumps({**good, **change}), encoding="utf-8")
        found, why = find_interrupted(repo, PROBLEM)
        assert found is None
        return why

    assert find_interrupted(repo, f"  {PROBLEM}\r\n")[0] is not None  # the same text
    for status in ("DONE", "PARTIAL", "FAILED", "BLOCKED"):
        assert "finished" in reason(status=status)
    assert "base commit" in reason(base_sha="1" * 40)
    path.write_text("{broken", encoding="utf-8")
    assert "unreadable" in find_interrupted(repo, PROBLEM)[1]
    path.write_text(json.dumps(good), encoding="utf-8")
    (repo / "factory-logs/tasks.json").write_text('[{"id": 1}]', encoding="utf-8")
    assert "unreadable" in find_interrupted(repo, PROBLEM)[1]
    path.unlink()
    assert "no interrupted run" in find_interrupted(repo, PROBLEM)[1]


def test_task_statuses_after_an_interruption(crashed):
    repo, _ = crashed
    path = repo / "factory-logs/tasks.json"
    template = json.loads(path.read_text(encoding="utf-8"))[0]
    cases = [("done", ""), ("running", ""), ("failed", "crashed: model down"), ("failed", "review: wrong"),
             ("skipped", "deadline passed"), ("cancelled", "")]
    path.write_text(json.dumps([{**template, "id": f"T0{i}", "status": s, "notes": n}
                                for i, (s, n) in enumerate(cases, 1)]), encoding="utf-8")
    found, _ = find_interrupted(repo, PROBLEM)
    assert [t.status for t in found.tasks] == ["done", "pending", "pending", "failed", "pending", "cancelled"]


def test_missing_dependencies_are_installed_again_and_the_old_baseline_kept(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run
    from v2.stations.scout import dependencies_missing, refresh_baseline
    run, repo, _ = make_run(tmp_path)
    assert not dependencies_missing(repo, {"install": "python --version", "test": "python -m pytest -q"})
    assert dependencies_missing(repo, {"install": "uv venv .venv", "test": ""})
    assert dependencies_missing(repo, {"install": "npm ci && docker compose up -d --wait", "test": ""})
    (repo / "package.json").write_text("{}", encoding="utf-8")
    assert dependencies_missing(repo, {"install": "npm ci", "test": ""})

    info = make_info(baseline_passed=1, baseline_failed=1, baseline_failing={"old::one"})
    refresh_baseline(run, info)
    assert info.tests_available and info.baseline_failing == {"old::one"} and info.baseline_failed == 1
