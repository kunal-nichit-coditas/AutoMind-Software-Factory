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


def go(tmp_path, llm_asks, engine, settings=None, github=None, human=None, reporter=None, repo=None,
       run_id="T", proxy=None):
    repo = repo or make_python_repo(tmp_path)
    status = run_v2(repo, "Add mul and div", settings or Settings(), llm_asks, engine, github, human,
                    reporter, run_id=run_id, echo=False, proxy=proxy)
    return status, repo


def porcelain(repo):
    return git(["status", "--porcelain", "-uall"], repo)


def statuses(repo, ref="HEAD"):
    tasks = json.loads(git(["show", f"{ref}:factory-logs/tasks.json"], repo))
    return {t["id"]: t["status"] for t in tasks}


# ------------------------------------------------------------------ the whole cycle

def test_done_path_merges_everything_into_main(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    reporter = Recorder()

    class Proxy:
        log = None

    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}),
                      github=FakeGitHub(), reporter=reporter, proxy=Proxy)
    assert status == "DONE"
    assert Proxy.log is not None and Proxy.log.path == repo / "factory-logs/events.jsonl"  # usage → this run's log
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    assert porcelain(repo) == ""
    assert "def div" in (repo / "calc.py").read_text(encoding="utf-8")
    log = git(["log", "--format=%s", "main"], repo).splitlines()
    assert log.index("chore(factory): run report") < log.index("feat(task-02): Add div")
    assert log.index("feat(task-01): Add mul") < log.index("chore(factory): codebase notes, spec and task plan")
    for path in ("factory-logs/REPORT.md", "factory-logs/runs/T/events.jsonl", "factory-logs/02-spec.md", "factory-logs/tasks.json"):
        assert git(["ls-files", path], repo) == path
    assert git(["ls-files", "factory-logs/events.jsonl"], repo) == ""  # the live log is never tracked
    snapshot = (repo / "factory-logs/runs/T/events.jsonl").read_text(encoding="utf-8")
    assert '"run_finished"' in snapshot
    assert statuses(repo, "main") == {"T01": "done", "T02": "done"}
    report = (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")
    for part in ("DONE", "| AC1 | yes |", "| AC2 | yes |", "| T02 | Add div | done |", "Tokens", "passed"):
        assert part in report, part
    assert events(repo, "run_finished")[-1]["status"] == "DONE"
    final = [e for e in events(repo, "pr") if e["id"] == "final"]
    assert final and final[0]["merged"] and final[0]["mode"] == "direct"  # tasks merged into main as they finished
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
    report = (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")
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
    assert "CR-1" in (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")


def test_deadline_zero_delivers_right_after_planning(tmp_path):
    llm, asks = fake()  # no "accept" reply: Accept must not even be called
    status, repo = go(tmp_path, asks, FakeEngine({}), settings=Settings(limits=Limits(deadline_minutes=0)))
    assert status == "FAILED"
    assert set(statuses(repo, "main").values()) == {"skipped"}
    assert "deadline passed → no more tasks are started" in decisions(repo)
    assert "FAILED" in git(["show", "main:factory-logs/REPORT.md"], repo)
    assert events(repo, "run_finished")[-1]["status"] == "FAILED"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    assert "chore(factory): run report" in git(["log", "--format=%s", "main"], repo)
    assert porcelain(repo) == ""


def test_crash_writes_report_and_reraises(tmp_path):
    llm, asks = fake(plan=[])  # the planner has no reply → an unexpected exception
    reporter = Recorder()
    repo = make_python_repo(tmp_path)
    with pytest.raises(AssertionError):
        go(tmp_path, asks, FakeEngine({}), reporter=reporter, repo=repo)
    assert events(repo, "run_finished")[-1]["status"] == "CRASHED"
    assert "run crashed: AssertionError" in decisions(repo)
    # the crash record is committed on the run branch, then main is checked out again
    assert "CRASHED" in git(["show", "main:factory-logs/REPORT.md"], repo)
    assert reporter.calls[-1] == "stop"
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"


def test_keyboard_interrupt_is_logged_as_crashed(tmp_path):
    llm, asks = fake()

    class InterruptedEngine(FakeEngine):
        def repo_map(self, run):
            raise KeyboardInterrupt  # Ctrl+C during Scout

    repo = make_python_repo(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        go(tmp_path, asks, InterruptedEngine({}), repo=repo)
    assert events(repo, "run_finished")[-1]["status"] == "CRASHED"
    assert "CRASHED" in git(["show", "main:factory-logs/REPORT.md"], repo)


def test_two_runs_on_the_same_repo_both_finish(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}), run_id="R1")
    assert status == "DONE" and porcelain(repo) == ""

    pow_code = DIV_CODE + "\n\ndef power(a, b):\n    return a ** b\n"
    pow_test = "from calc import power\n\n\ndef test_power():\n    assert power(2, 3) == 8\n"
    spec = SPEC.replace("2. AC2: div(6, 3) returns 2", "2. AC2: div(6, 3) returns 2\n3. AC3: power(2, 3) returns 8")
    plan = json.dumps([task_json("T01", "Add power", ["calc.py", "test_power.py"], ["AC3"])])
    llm2, asks2 = fake(spec=[spec], plan=[plan], accept=['{"AC1": true, "AC2": true, "AC3": true}'])
    status, _ = go(tmp_path, asks2, FakeEngine({"T01": [{"calc.py": pow_code, "test_power.py": pow_test}]}),
                   repo=repo, run_id="R2")
    assert status == "DONE" and porcelain(repo) == ""
    assert "def power" in (repo / "calc.py").read_text(encoding="utf-8")
    live = [e for e in events(repo) if e["type"] == "run_started"]
    assert [e["run_id"] for e in live] == ["R2"] and events(repo)[0]["i"] == 0  # a fresh live log
    for run_id in ("R1", "R2"):
        assert git(["ls-files", f"factory-logs/runs/{run_id}/events.jsonl"], repo)


def test_failed_follow_up_passes_and_run_is_done(tmp_path):
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"])])
    llm, asks = fake(plan=[plan], accept=['{"AC1": true, "AC2": false, "notes": "div missing"}',
                                          '{"AC1": true, "AC2": true}'])
    engine = FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]})
    status, repo = go(tmp_path, asks, engine)
    assert status == "DONE"
    follow_up = json.loads(git(["show", "main:factory-logs/tasks.json"], repo))[1]
    assert follow_up["id"] == "T02" and follow_up["status"] == "done"
    assert follow_up["files_to_edit"] == ["calc.py", "test_mul.py"] and follow_up["files_to_read"] == []
    assert follow_up["acs"] == ["AC2"] and "div(6, 3) returns 2" in follow_up["goal"]
    assert "div missing" in engine.calls[-1][1]


def test_work_lands_on_main_directly_without_a_final_pr(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    github = FakeGitHub()
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}), github=github)
    assert status == "DONE"
    final = [e for e in events(repo, "pr") if e["id"] == "final"][0]
    assert final["mode"] == "direct" and final["merged"] and not final["pr_open"]
    assert not [c for c in github.calls if c[0] == "open_pr" and c[2] == "main" and c[1].startswith("automind/run")]
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    assert "def mul" in git(["show", "main:calc.py"], repo)


def test_two_crashes_in_a_row_stop_the_run(tmp_path):
    plan = json.dumps([task_json(f"T0{n}", f"Task {n}", ["calc.py"], ["AC1"]) for n in (1, 2, 3)])
    llm, asks = fake(plan=[plan])

    class CrashingEngine(FakeEngine):
        def edit(self, run, task, instructions):
            raise RuntimeError("model down")

    status, repo = go(tmp_path, asks, CrashingEngine({}))
    assert status == "FAILED"
    assert statuses(repo, "main") == {"T01": "failed", "T02": "failed", "T03": "skipped"}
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
    report = git(["show", "main:factory-logs/REPORT.md"], repo)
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
    assert (repo / "factory-logs/REPORT.md").exists()
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 0  # fresh each time


def test_cli_missing_model_config_exits_2_before_touching_the_repo(tmp_path, monkeypatch, capsys):
    repo = make_python_repo(tmp_path)
    assert automind.main(["run", "--repo", str(repo), "--problem", "x", "--config", str(tmp_path / "no.toml")]) == 2
    assert "no.toml" in capsys.readouterr().out
    assert not (repo / "factory-logs").exists()

    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "AUTOMIND_TEST_NO_SUCH_KEY"\n',
                    encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: None)
    assert automind.main(["run", "--repo", str(repo), "--problem", "x", "--config", str(toml)]) == 2
    assert "AUTOMIND_TEST_NO_SUCH_KEY" in capsys.readouterr().out
    assert not (repo / "factory-logs").exists()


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
    assert (repo / "factory-logs/inbox/CR-1.md").read_text(encoding="utf-8") == "also add div"
    assert "CR-1" in capsys.readouterr().out


def test_cli_refuses_to_start_on_a_factory_branch(tmp_path, monkeypatch, capsys):
    repo = make_python_repo(tmp_path)
    git(["checkout", "-q", "-b", "automind/run-old"], repo)
    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n', encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    assert automind.main(["run", "--repo", str(repo), "--problem", "x", "--config", str(toml)]) == 2
    assert "automind/run-old" in capsys.readouterr().out
    assert not (repo / "factory-logs").exists()


@pytest.mark.parametrize("use_github", [True, False])
def test_cli_real_mode_wiring(tmp_path, monkeypatch, use_github):
    repo = make_python_repo(tmp_path)
    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n'
                    f'[git]\nuse_github_prs = {"true" if use_github else "false"}\n'
                    '[inbox]\npoll_url = "http://from-config"\n', encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    seen = {}

    class Proxy:
        def __init__(self, roles, log):
            seen["roles"] = sorted(roles)
            self.started = self.stopped = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

    def fake_run_v2(repo_dir, problem, settings, asks, engine, github, human, reporter=None, **kw):
        seen.update(repo=repo_dir, problem=problem, asks=sorted(asks), engine=engine, github=github,
                    human=human, proxy=kw["proxy"], started=kw["proxy"].started, change_url=kw["change_url"])
        return "DONE"

    monkeypatch.setattr(automind, "UsageProxy", Proxy)
    monkeypatch.setattr(automind, "AiderEngine", lambda settings, proxy: ("aider", proxy))
    monkeypatch.setattr(automind, "GitHub", lambda: "github")
    monkeypatch.setattr(automind, "make_role_ask", lambda proxy, role, model: f"ask-{role}-{model}")
    monkeypatch.setattr(automind, "run_v2", fake_run_v2)
    argv = ["run", "--repo", str(repo), "--problem", "Add mul", "--config", str(toml), "--auto",
            "--change-url", "http://cr"]
    assert automind.main(argv) == 0
    assert seen["roles"] == ["coder", "planner", "reviewer", "scout"] == seen["asks"]
    assert seen["started"] and seen["proxy"].stopped and seen["engine"] == ("aider", seen["proxy"])
    assert seen["github"] == ("github" if use_github else None)
    assert seen["problem"] == "Add mul" and seen["human"] is None and seen["change_url"] == "http://cr"


def test_inbox_poll_url_from_settings(tmp_path):
    toml = tmp_path / "f.toml"
    toml.write_text('[inbox]\npoll_url = "http://cr"\n', encoding="utf-8")
    assert automind.load_settings(toml).inbox.poll_url == "http://cr"


def test_replay_folder_finds_the_latest_archived_run(tmp_path):
    runs = tmp_path / "repo" / "factory-logs" / "runs"
    (runs / "R1").mkdir(parents=True)
    (runs / "R1" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    assert automind.replay_folder(tmp_path / "repo") == runs / "R1"
    assert automind.replay_folder(tmp_path / "repo" / "factory-logs") == runs / "R1"
    assert automind.replay_folder(runs / "R1") == runs / "R1"


def test_cli_replay(tmp_path, capsys):
    folder = tmp_path / "repo" / "factory-logs"
    folder.mkdir(parents=True)
    lines = [{"type": "run_started", "i": 0, "t": 1.0}, {"type": "run_finished", "status": "DONE", "i": 1, "t": 1.1}]
    (folder / "events.jsonl").write_text("\n".join(json.dumps(e) for e in lines) + "\n", encoding="utf-8")
    assert automind.main(["replay", str(tmp_path / "repo"), "--speed", "100"]) == 0
    assert "Final status: DONE" in capsys.readouterr().out


def test_a_rerun_never_shows_the_previous_runs_tasks(tmp_path, monkeypatch):
    from v2 import orchestrator
    repo = make_python_repo(tmp_path)
    old = repo / "factory-logs"
    old.mkdir(exist_ok=True)
    (old / "tasks.json").write_text('[{"id": "T01", "status": "failed"}]', encoding="utf-8")
    (old / "REPORT.md").write_text("old", encoding="utf-8")
    seen = {}

    def stop_after_start(*a, **k):
        seen["tasks"] = (old / "tasks.json").exists()
        seen["report"] = (old / "REPORT.md").exists()
        raise RuntimeError("stop")
    monkeypatch.setattr(orchestrator, "default_branch", stop_after_start)
    llm, asks = fake()
    with pytest.raises(RuntimeError):
        go(tmp_path, asks, FakeEngine({}), repo=repo)
    assert seen == {"tasks": False, "report": False}
