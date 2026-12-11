"""End-to-end runs of the v2 orchestrator on fixture repos: FakeLLM + FakeEngine (+ FakeGitHub), no models."""
import json

import pytest

import automind
from tests.fakes import FakeLLM
from tests.v2.fake_engine import FakeEngine
from tests.v2.fake_github import FakeGitHub
from tests.v2.fixtures import make_python_repo
from tests.v2.taskloop_helpers import MUL_CODE, MUL_TEST, decisions, events
from v2.inbox import submit_to_repo
from v2.orchestrator import final_status, run_v2
from v2.repo import git
from v2.settings import Limits, ModelRole, Settings
from v2.stations.accept import AcceptResult, parse_ac_verdicts
from v2.tasks import Task

NOTES = "## Overview\nA calculator.\n## Conventions\nsnake_case; pytest tests in test_*.py\n"
SPEC = ("## Goal\nAdd mul and div.\n\n## Acceptance criteria\n1. AC1: mul(2, 3) returns 6\n"
        "2. AC2: div(6, 3) returns 2\n\n## Assumptions\n- none\n\n## Out of scope\n- nothing\n")
APPROVE = "Looks right.\nVERDICT: APPROVE"
DIV_CODE = MUL_CODE + "\n\ndef div(a, b):\n    return a / b\n"
DIV_TEST = "from calc import div\n\n\ndef test_div():\n    assert div(6, 3) == 2\n"
MUL_EDIT = {"calc.py": MUL_CODE, "test_mul.py": MUL_TEST}
DIV_EDIT = {"calc.py": DIV_CODE, "test_div.py": DIV_TEST}


def task_json(id, title, files, acs, depends_on=()):
    return {"id": id, "title": title, "goal": title, "files_to_edit": files, "files_to_read": [],
            "acs": acs, "test_expectation": "a test", "no_test": False, "depends_on": list(depends_on)}


PLAN_2 = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"]),
                     task_json("T02", "Add div", ["calc.py", "test_div.py"], ["AC2"])])


def fake(**replies):
    base = {"scout": [NOTES], "spec": [SPEC], "plan": [PLAN_2], "review": [APPROVE] * 6}
    base.update(replies)
    llm = FakeLLM(base)
    return llm, {role: llm for role in ("scout", "planner", "coder", "reviewer")}


class Recorder:
    """A reporter stand-in: counts the calls."""

    def __init__(self):
        self.calls = []

    def start(self):
        self.calls.append("start")

    def notify(self):
        self.calls.append("notify")

    def stop(self):
        self.calls.append("stop")


def go(tmp_path, llm_asks, engine, settings=None, github=None, human=None, reporter=None, repo=None):
    repo = repo or make_python_repo(tmp_path)
    status = run_v2(repo, "Add mul and div", settings or Settings(), llm_asks, engine, github, human,
                    reporter, run_id="T", echo=False)
    return status, repo


def statuses(repo, ref="HEAD"):
    tasks = json.loads(git(["show", f"{ref}:.factory/tasks.json"], repo))
    return {t["id"]: t["status"] for t in tasks}


# ------------------------------------------------------------------ the whole cycle

def test_done_path_merges_everything_into_main(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    reporter = Recorder()
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}),
                      github=FakeGitHub(), reporter=reporter)
    assert status == "DONE"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    assert "def div" in (repo / "calc.py").read_text(encoding="utf-8")
    log = git(["log", "--format=%s", "main"], repo).splitlines()
    assert log.index("chore(factory): run report") < log.index("feat(T02): Add div")
    assert log.index("feat(T01): Add mul") < log.index("chore(factory): codebase notes, spec and task plan")
    for path in (".factory/REPORT.md", ".factory/events.jsonl", ".factory/02-spec.md", ".factory/tasks.json"):
        assert git(["ls-files", path], repo) == path
    assert statuses(repo, "main") == {"T01": "done", "T02": "done"}
    report = (repo / ".factory/REPORT.md").read_text(encoding="utf-8")
    for part in ("DONE", "| AC1 | yes |", "| AC2 | yes |", "| T02 | Add div | done |", "Tokens", "passed"):
        assert part in report, part
    assert events(repo, "run_finished")[-1]["status"] == "DONE"
    final = [e for e in events(repo, "pr") if e["id"] == "final"]
    assert final and final[0]["merged"] and final[0]["url"].startswith("https://github.com/fake")
    assert reporter.calls[0] == "start" and reporter.calls[-1] == "stop" and "notify" in reporter.calls
    stages = [e["name"] for e in events(repo, "stage")]
    assert stages[:3] == ["scout", "spec", "plan"] and "accept" in stages and stages[-1] == "deliver"


def test_failed_task_gives_partial_and_skips_its_dependents(tmp_path):
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"]),
                       task_json("T02", "Add div", ["calc.py", "test_div.py"], ["AC2"]),
                       task_json("T03", "Use div", ["calc.py"], ["AC2"], depends_on=["T02"])])
    # T02 never edits anything → its gates fail → follow-up for AC2 also fails → PARTIAL
    llm, asks = fake(plan=[plan], accept=['{"AC1": true, "AC2": false, "notes": "no div"}',
                                          '{"AC1": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT]}))
    assert status == "PARTIAL"
    final = statuses(repo, "main")
    assert final["T01"] == "done" and final["T02"] == "failed" and final["T03"] == "skipped"
    assert final["T04"] == "failed"  # the one follow-up task for AC2
    assert "T03: depends on T02, which was failed → skipped" in decisions(repo)
    assert "follow-up task(s) ['T04']" in decisions(repo)
    report = (repo / ".factory/REPORT.md").read_text(encoding="utf-8")
    assert "| AC2 | NO |" in report and "PARTIAL" in report


def test_change_request_between_tasks_is_applied(tmp_path):
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"])])
    change = json.dumps({"spec": SPEC + "\n## Change requests\n- CR-1: add div\n", "summary": "div added",
                         "ops": {"add": [task_json("X", "Add div", ["calc.py", "test_div.py"], ["AC2"])]}})
    llm, asks = fake(plan=[plan], change=[change], accept=['{"AC1": true, "AC2": true}'])

    class SubmittingEngine(FakeEngine):
        def edit(self, run, task, instructions):
            if task.id == "T01":
                submit_to_repo(run.repo, "Please also add div(a, b).")
            return super().edit(run, task, instructions)

    status, repo = go(tmp_path, asks, SubmittingEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}))
    assert status == "DONE"
    assert statuses(repo, "main") == {"T01": "done", "T02": "done"}
    assert [e["id"] for e in events(repo, "change_request_applied")] == ["CR-1"]
    assert "def div" in (repo / "calc.py").read_text(encoding="utf-8")
    assert "CR-1" in (repo / ".factory/REPORT.md").read_text(encoding="utf-8")


def test_deadline_zero_delivers_right_after_planning(tmp_path):
    llm, asks = fake()  # no "accept" reply: Accept must not even be called
    status, repo = go(tmp_path, asks, FakeEngine({}), settings=Settings(limits=Limits(deadline_minutes=0)))
    assert status == "FAILED"
    assert set(statuses(repo).values()) == {"skipped"}
    assert "deadline passed → no more tasks are started" in decisions(repo)
    assert "FAILED" in (repo / ".factory/REPORT.md").read_text(encoding="utf-8")
    assert events(repo, "run_finished")[-1]["status"] == "FAILED"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "automind/run-T"  # nothing merged into main
    assert "chore(factory): run report" not in git(["log", "--format=%s", "main"], repo)


def test_crash_writes_report_and_reraises(tmp_path):
    llm, asks = fake(plan=[])  # the planner has no reply → an unexpected exception
    reporter = Recorder()
    repo = make_python_repo(tmp_path)
    with pytest.raises(AssertionError):
        go(tmp_path, asks, FakeEngine({}), reporter=reporter, repo=repo)
    assert events(repo, "run_finished")[-1]["status"] == "CRASHED"
    assert "run crashed: AssertionError" in decisions(repo)
    assert "CRASHED" in (repo / ".factory/REPORT.md").read_text(encoding="utf-8")
    assert reporter.calls[-1] == "stop"


def test_two_crashes_in_a_row_stop_the_run(tmp_path):
    plan = json.dumps([task_json(f"T0{n}", f"Task {n}", ["calc.py"], ["AC1"]) for n in (1, 2, 3)])
    llm, asks = fake(plan=[plan])

    class CrashingEngine(FakeEngine):
        def edit(self, run, task, instructions):
            raise RuntimeError("model down")

    status, repo = go(tmp_path, asks, CrashingEngine({}))
    assert status == "FAILED"
    assert statuses(repo) == {"T01": "failed", "T02": "failed", "T03": "skipped"}
    assert "stopping: repeated crashes → no more tasks are started" in decisions(repo)


def test_blocker_without_human_assumes(tmp_path):
    llm, asks = fake(spec=["BLOCKER: mul of what?", SPEC], accept=['{"AC1": true, "AC2": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}))
    assert status == "DONE"
    assert "no human available → assuming" in decisions(repo)


def test_blocker_with_human_answers_then_blocked(tmp_path):
    llm, asks = fake(spec=["BLOCKER: q1?", "BLOCKER: q2?", "BLOCKER: q3?"])
    status, repo = go(tmp_path, asks, FakeEngine({}), human=lambda q: "an answer")
    assert status == "BLOCKED"
    assert [e["question"] for e in events(repo, "human_input")] == ["q1?", "q2?"]
    assert events(repo, "run_finished")[-1]["status"] == "BLOCKED"
    report = (repo / ".factory/REPORT.md").read_text(encoding="utf-8")
    assert "BLOCKED" in report and "q1?" in report


# ------------------------------------------------------------------ small pieces

def test_parse_ac_verdicts_is_robust():
    ids = ["AC1", "AC2", "AC3", "AC4"]
    verdicts, notes = parse_ac_verdicts('Sure!\n{"AC1": true, "AC2": "yes", "AC3": false, "notes": "AC3 missing"}',
                                        ids)
    assert verdicts == {"AC1": True, "AC2": True, "AC3": False, "AC4": False} and notes == "AC3 missing"
    assert parse_ac_verdicts("no json here", ["AC1"]) == ({"AC1": False}, "")
    assert parse_ac_verdicts('{"AC1": {"met": true}}', ["AC1"])[0] == {"AC1": True}


def test_final_status():
    done, failed = Task("T01", "a", "g", [], [], [], "", status="done"), Task("T02", "b", "g", [], [], [], "",
                                                                                   status="failed")
    ok = AcceptResult(acs={"AC1": True}, tests_ok=True, lint_ok=True)
    assert final_status([done], ok) == "DONE"
    assert final_status([done, failed], AcceptResult(acs={"AC1": False}, tests_ok=True, lint_ok=True)) == "PARTIAL"
    assert final_status([done], AcceptResult(acs={"AC1": True}, tests_ok=False, lint_ok=True)) == "PARTIAL"
    assert final_status([failed], None) == "FAILED"


# ------------------------------------------------------------------ the command line

def test_cli_fake_run_reaches_done(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(automind, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(automind, "FAKE_DELAY_S", 0)
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 0
    assert "Final status: DONE" in capsys.readouterr().out
    repo = tmp_path / "workspaces" / "fake-practice" / "pyrepo"
    assert (repo / ".factory/REPORT.md").exists()
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 0  # fresh each time


def test_cli_missing_model_config_exits_2_before_touching_the_repo(tmp_path, monkeypatch, capsys):
    repo = make_python_repo(tmp_path)
    assert automind.main(["run", "--repo", str(repo), "--problem", "x", "--config", str(tmp_path / "no.toml")]) == 2
    assert "no.toml" in capsys.readouterr().out
    assert not (repo / ".factory").exists()

    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "AUTOMIND_TEST_NO_SUCH_KEY"\n',
                    encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: None)
    assert automind.main(["run", "--repo", str(repo), "--problem", "x", "--config", str(toml)]) == 2
    assert "AUTOMIND_TEST_NO_SUCH_KEY" in capsys.readouterr().out
    assert not (repo / ".factory").exists()


def test_missing_model_config_message(monkeypatch):
    assert "factory.toml" in automind.missing_model_config(Settings(), automind.Path("factory.toml"))
    settings = Settings(models={"default": ModelRole("http://x", "m", "OPENWEIGHT_API_KEY")})
    monkeypatch.setattr(automind.config, "get_env", lambda name: None)
    assert "OPENWEIGHT_API_KEY" in automind.missing_model_config(settings, automind.Path("f.toml"))
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    assert automind.missing_model_config(settings, automind.Path("f.toml")) is None


def test_read_problem_file_text_and_url(tmp_path, monkeypatch):
    path = tmp_path / "problem.md"
    path.write_text("Add mul.", encoding="utf-8")
    assert automind.read_problem(str(path)) == "Add mul."
    assert automind.read_problem("Add a tip calculator") == "Add a tip calculator"

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"From the web."

    monkeypatch.setattr(automind.urllib.request, "urlopen", lambda url, timeout: Response())
    assert automind.read_problem("https://example.com/problem") == "From the web."


def test_cli_change_request_drops_into_the_inbox(tmp_path, capsys):
    repo = make_python_repo(tmp_path)
    assert automind.main(["change-request", "--repo", str(repo), "also add div"]) == 0
    assert (repo / ".factory/inbox/CR-1.md").read_text(encoding="utf-8") == "also add div"
    assert "CR-1" in capsys.readouterr().out


def test_cli_replay(tmp_path, capsys):
    folder = tmp_path / "repo" / ".factory"
    folder.mkdir(parents=True)
    lines = [{"type": "run_started", "i": 0, "t": 1.0}, {"type": "run_finished", "status": "DONE", "i": 1, "t": 1.1}]
    (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in lines) + "\n", encoding="utf-8")
    assert automind.main(["replay", str(tmp_path / "repo"), "--speed", "100"]) == 0
    assert "Final status: DONE" in capsys.readouterr().out
