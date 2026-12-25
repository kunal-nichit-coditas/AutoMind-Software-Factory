"""The parts working together: killed runs continue from the CLI, rejected tasks get a second chance."""
import json

import pytest

import automind
from tests.v2.fake_engine import FakeEngine
from tests.v2.fixtures import make_python_repo
from tests.v2.taskloop_helpers import decisions
from tests.v2.test_orchestrator import MUL_EDIT, fake, task_json
from v2.orchestrator import run_v2
from v2.repo import git, start_branch
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task, save_tasks

PROBLEM = "Add mul"
REJECT = "calc.py: mul is missing.\nVERDICT: CHANGES_REQUESTED"
APPROVE = "Meets AC1.\nVERDICT: APPROVE"
SPEC = "## Goal\nAdd mul.\n\n## Acceptance criteria\n1. AC1: mul(2, 3) returns 6\n"


@pytest.fixture
def killed(tmp_path, monkeypatch):
    """A repo as a killed run leaves it: on a task branch, with half a change."""
    monkeypatch.setenv("K_KEY", "x")
    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x/v1"\nmodel = "m"\nkey_env = "K_KEY"\n', encoding="utf-8")
    repo = make_python_repo(tmp_path)
    run = RunV2.create(repo, Settings(), {}, echo=False, run_id="R1")
    run.integration_branch, run.base_sha = "main", git(["rev-parse", "HEAD"], repo)
    run.save("02-spec.md", SPEC)
    run.save("codebase.json", CodebaseInfo().to_json())
    save_tasks(run, [Task("T01", "Add mul", "Add mul", ["calc.py"], [], ["AC1"], "a test", status="running")])
    run.save_state(PROBLEM)
    start_branch(repo, "automind/task-01-add-mul-R1", "main")
    (repo / "calc.py").write_text("half a change", encoding="utf-8")
    return toml, repo


def prepare(toml, repo, problem=PROBLEM, **kw):
    return automind.prepare_run(toml, str(repo), False, lambda: problem, **kw)


def test_a_killed_run_can_be_continued(killed, capsys):
    toml, repo = killed
    assert prepare(toml, repo).repo == repo
    assert "Continuing the interrupted run" in capsys.readouterr().out


def test_nothing_is_discarded_for_another_problem_a_fresh_run_or_on_main(killed):
    toml, repo = killed
    for problem, options in (("Something else", {}), (PROBLEM, {"resume": False})):
        with pytest.raises(automind.RunRefused):
            prepare(toml, repo, problem, **options)
    git(["checkout", "-q", "main"], repo)  # carries the edit along: now it could be a person's work
    with pytest.raises(automind.RunRefused, match="uncommitted"):
        prepare(toml, repo)


def test_a_run_whose_only_task_was_rejected_gets_a_follow_up(tmp_path):
    settings = Settings()
    settings.limits.review_reworks = 0
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"])])
    llm, asks = fake(spec=[SPEC], plan=[plan], review=[REJECT, APPROVE], accept=['{"AC1": false}', '{"AC1": true}'])
    engine = FakeEngine({"T01": [MUL_EDIT], "T02": [MUL_EDIT]})
    repo = make_python_repo(tmp_path)
    assert run_v2(repo, PROBLEM, settings, asks, engine, None, None, run_id="R1", echo=False) == "DONE"
    assert "follow-up task(s) ['T02']" in decisions(repo)
    assert any(task == "T02" and "mul is missing" in text for task, text in engine.calls)  # it knows why T01 failed
