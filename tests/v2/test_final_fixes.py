"""Fixes from the v2 final review and the live Gemma rehearsal (2026-12-11)."""
import json
import subprocess

import pytest

from tests.fakes import FakeLLM
from tests.v2.fake_engine import FakeEngine
from tests.v2.fake_github import FakeGitHub
from tests.v2.fixtures import make_python_repo
from tests.v2.taskloop_helpers import MUL_CODE, MUL_TEST, decisions, events
from tests.v2.test_orchestrator import APPROVE, DIV_EDIT, MUL_EDIT, SPEC, fake, go, porcelain, task_json
from v2 import orchestrator, repo as repo_mod, taskloop
from v2.repo import git
from v2.settings import Settings


def sh(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def with_origin(repo, tmp_path):
    bare = tmp_path / "origin.git"
    sh(tmp_path, "init", "--bare", "-b", "main", str(bare))
    sh(repo, "remote", "add", "origin", str(bare))
    sh(repo, "push", "-u", "origin", "main")


# ------------------------------------------------------------------ 1. reports.jsonl is a live log

def test_reporter_appending_between_commit_and_integrate_does_not_break_the_merge(tmp_path, monkeypatch):
    repo = make_python_repo(tmp_path)
    (repo / "factory-logs").mkdir()
    (repo / "factory-logs/reports.jsonl").write_text('{"old": 1}\n', encoding="utf-8")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-m", "an earlier run tracked its reports log")  # how the rehearsal repo looked
    with_origin(repo, tmp_path)

    real_integrate = repo_mod.integrate

    def integrate_while_reporting(repo_dir, *args, **kwargs):
        with open(repo_dir / "factory-logs/reports.jsonl", "a", encoding="utf-8") as f:
            f.write('{"report": "sent by the reporter thread"}\n')  # the reporter thread, at a bad moment
        return real_integrate(repo_dir, *args, **kwargs)

    monkeypatch.setattr(taskloop, "integrate", integrate_while_reporting)
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}),
                      github=FakeGitHub(), repo=repo)
    assert status == "DONE"
    assert all(e["merged"] for e in events(repo, "pr")), events(repo, "pr")
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    assert porcelain(repo) == ""  # no `M factory-logs/reports.jsonl` left behind
    assert git(["ls-files", "factory-logs/reports.jsonl"], repo) == ""  # untracked from now on
    assert git(["ls-files", "factory-logs/runs/T/reports.jsonl"], repo)  # the run's copy is committed
    assert "sent by the reporter thread" in (repo / "factory-logs/runs/T/reports.jsonl").read_text(encoding="utf-8")


def test_task_commits_never_contain_the_reports_log(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])

    class ReportingEngine(FakeEngine):
        def edit(self, run, task, instructions):
            with open(run.factory_dir / "reports.jsonl", "a", encoding="utf-8") as f:
                f.write("{}\n")
            return super().edit(run, task, instructions)

    status, repo = go(tmp_path, asks, ReportingEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}))
    assert status == "DONE"
    touched = git(["log", "--format=", "--name-only", "main"], repo).splitlines()
    assert "factory-logs/reports.jsonl" not in touched


# ------------------------------------------------------------------ 3. crash recovery

def test_crash_commits_the_factory_record_and_returns_to_main(tmp_path):
    llm, asks = fake()

    class InterruptedPlan:
        def __call__(self, station, system, prompt):
            if station == "plan":
                (tmp_path / "pyrepo/factory-logs/extra-note.md").write_text("a note\n", encoding="utf-8")
                raise KeyboardInterrupt
            return llm(station, system, prompt)

    asks = {role: InterruptedPlan() for role in asks}
    repo = make_python_repo(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        go(tmp_path, asks, FakeEngine({}), repo=repo)
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main"
    subjects = git(["log", "--format=%s", "main"], repo)
    assert "chore(factory): crashed run record" in subjects
    assert "CRASHED" in git(["show", "main:factory-logs/REPORT.md"], repo)
    assert porcelain(repo) == ""


def test_crash_on_main_commits_only_the_factory_record(tmp_path, monkeypatch):
    llm, asks = fake()
    repo = make_python_repo(tmp_path)
    before = git(["rev-parse", "main"], repo)
    monkeypatch.setattr(orchestrator, "start_branch", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        go(tmp_path, asks, FakeEngine({}), repo=repo)
    new = git(["log", "--format=%s", f"{before}..main"], repo).splitlines()
    assert new in ([], ["chore(factory): crashed run record"])  # no code, only the factory's record


def test_checkout_refused_after_a_crash_logs_the_recovery_command(tmp_path, monkeypatch):
    llm, asks = fake(plan=[])  # the planner has no reply → crash
    repo = make_python_repo(tmp_path)
    real_git = orchestrator.git

    def refusing_git(args, cwd, check=True):
        if args[:1] == ["checkout"]:
            raise repo_mod.GitError("`git checkout main` failed (1): your local changes would be overwritten")
        return real_git(args, cwd, check)

    monkeypatch.setattr(orchestrator, "git", refusing_git)
    with pytest.raises(AssertionError):
        go(tmp_path, asks, FakeEngine({}), repo=repo)
    assert "git stash -u" in decisions(repo) and "git checkout main" in decisions(repo)


# ------------------------------------------------------------------ 10. the false DONE (Gemma's unlabelled ACs)

REHEARSAL_SPEC = """Goal: Implement budget setting, overspend calculation, and CSV export functions in `expenses.py`.

Acceptance criteria:
1. `set_budget({}, "food", 100)` returns `{"food": 100}`.
2. `set_budget({}, "food", 0)` raises `ValueError`.
3. `set_budget({}, "food", -50)` raises `ValueError`.
4. `over_budget([{"category": "food", "amount": 112.5}], {"food": 100})` returns `{"food": 12.5}`.
5. `over_budget([{"category": "food", "amount": 50}, {"category": "transport", "amount": 20}], {"food": 100, "transport": 10})` returns `{"transport": 10.0}`.
6. `over_budget([{"category": "food", "amount": 150}], {})` returns `{}`.
7. `to_csv([{"amount": 10, "category": "food", "note": "apple, pear"}])` returns `"amount,category,note\\n10,food,\\"apple, pear\\"\\n"`.
8. `to_csv([])` returns `"amount,category,note\\n"`.

Assumptions:
- `items` is a list of dictionaries, where each dictionary contains at least the keys `"category"` and `"amount"`. For `to_csv`, it also includes `"note"`.
- `budgets` is a dictionary where keys are category strings and values are numeric limits.

Out of scope:
- Modifying `cli.py` to add budget-related commands."""

REHEARSAL_REPLY = """```json
{
  "AC1": false,
  "AC2": true,
  "AC3": true,
  "AC4": true,
  "AC5": true,
  "AC6": true,
  "AC7": false,
  "AC8": false,
  "notes": "AC1: set_budget in expenses.py returns None instead of the budgets dictionary. AC7 & AC8: to_csv uses .strip()."
}
```"""


def test_unlabelled_criteria_get_ac_ids():
    from v2.stations.accept import ac_ids, ac_lines, label_acceptance_criteria
    labelled = label_acceptance_criteria(REHEARSAL_SPEC)
    assert ac_ids(labelled) == [f"AC{n}" for n in range(1, 9)]
    assert "1. AC1: `set_budget({}, \"food\", 100)` returns" in labelled
    assert "8. AC8: `to_csv([])`" in labelled
    assert "- `items` is a list" in labelled and "AC9" not in labelled  # assumptions stay as they were
    assert ac_lines(REHEARSAL_SPEC)["AC7"].startswith("7. AC7: `to_csv(")  # the report finds the text too
    assert label_acceptance_criteria(SPEC) == SPEC  # already labelled: unchanged


@pytest.mark.parametrize("heading", ["## Acceptance criteria", "### Acceptance Criteria:", "**Acceptance criteria**",
                                     "**Acceptance criteria:**", "Acceptance criteria"])
def test_labelling_accepts_any_heading_style(heading):
    from v2.stations.accept import ac_ids, label_acceptance_criteria
    spec = f"## Goal\nx\n\n{heading}\n- a works\n- b works\n  (continued)\n\n## Assumptions\n- none\n"
    labelled = label_acceptance_criteria(spec)
    assert ac_ids(labelled) == ["AC1", "AC2"]
    assert "- AC2: b works\n  (continued)" in labelled and "- none" in labelled


def test_spec_station_saves_the_labelled_spec(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run
    from v2.stations.spec2 import SYSTEM, make_spec
    run, repo, _ = make_run(tmp_path)
    run.asks["planner"] = FakeLLM({"spec": [REHEARSAL_SPEC]})
    spec = make_spec(run, "budgets", make_info())
    assert "AC1:" in spec and "1. AC8" not in spec and "8. AC8:" in spec
    assert (repo / "factory-logs/02-spec.md").read_text(encoding="utf-8") == spec
    assert "AC1, AC2" in SYSTEM and "label" in SYSTEM.lower()


def test_accept_falls_back_to_the_reviewers_ids(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run
    from v2.stations.accept import accept
    run, repo, reviewer = make_run(tmp_path, {"accept": [REHEARSAL_REPLY]})
    result = accept(run, "Goal: x\n\nThe criteria are in the problem statement.", make_info(tests_available=False),
                    run.integration_branch, "main")
    assert result.acs == {f"AC{n}": n not in (1, 7, 8) for n in range(1, 9)}
    assert result.failed_acs() == ["AC1", "AC7", "AC8"]
    assert "reviewer's" in decisions(repo)


def test_rehearsal_spec_and_reply_give_partial_not_done(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run
    from v2.orchestrator import final_status
    from v2.stations.accept import accept
    from v2.tasks import Task
    run, repo, reviewer = make_run(tmp_path, {"accept": [REHEARSAL_REPLY]})
    result = accept(run, REHEARSAL_SPEC, make_info(tests_available=False), run.integration_branch, "main")
    assert result.failed_acs() == ["AC1", "AC7", "AC8"]
    done = Task("T01", "a", "g", [], [], [], "", status="done")
    assert final_status([done], result) == "PARTIAL"
    assert "| AC7 | NO |" in (repo / "factory-logs/acceptance.md").read_text(encoding="utf-8")


def test_zero_evaluated_criteria_is_never_done(tmp_path):
    from v2.orchestrator import final_status
    from v2.stations.accept import AcceptResult
    from v2.tasks import Task
    done = Task("T01", "a", "g", [], [], [], "", status="done")
    assert final_status([done], AcceptResult(acs={}, tests_ok=True, lint_ok=True)) == "PARTIAL"


def test_run_with_unverifiable_criteria_reports_partial(tmp_path):
    spec = "## Goal\nAdd mul.\n\n## Notes\nNo criteria were written.\n"
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], [])])
    llm, asks = fake(spec=[spec], plan=[plan], accept=['{"notes": "nothing to judge"}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT]}))
    assert status == "PARTIAL"
    assert "acceptance criteria could not be verified" in (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ 4. acceptance reviewer down

def test_accept_survives_a_reviewer_outage(tmp_path):
    llm, asks = fake()

    class DownAtAccept:
        def __call__(self, station, system, prompt):
            if station == "accept":
                raise ConnectionError("all providers exhausted (reviewer)")
            return llm(station, system, prompt)

    asks = {role: DownAtAccept() for role in asks}
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}))
    assert status == "PARTIAL"
    report = (repo / "factory-logs/REPORT.md").read_text(encoding="utf-8")
    assert "| AC1 | NO |" in report and "acceptance check unavailable: ConnectionError" in report
    assert events(repo, "run_finished")[-1]["status"] == "PARTIAL"  # Deliver still ran


# ------------------------------------------------------------------ 5. nobody answers a blocker

def test_unanswered_page_question_times_out_and_the_run_assumes(tmp_path, monkeypatch):
    import automind
    import dashboard
    from v2.runctx2 import RunV2
    run = RunV2.create(make_python_repo(tmp_path), Settings(), {}, echo=False, run_id="T")
    d = dashboard.Dashboard(lambda request, d: None, page="automind.html")
    d.attach_v2(run)
    assert dashboard.ANSWER_TIMEOUT_S == 600
    monkeypatch.setattr(dashboard, "ANSWER_TIMEOUT_S", 0.05)  # 10 min → 50 ms
    run.human = lambda question: automind.ask_on_page(d, question)
    assert run.ask_human("Which currency?") is None
    assert d._waiting_for is None and d.answer("answered", "late")[0] == 409
    kinds = [e["type"] for e in run.log.since(0)]
    assert "checkpoint_answered" in kinds and "human_input" not in kinds
    assert any(e.get("text") == "no answer within 10 min → assuming" for e in run.log.since(0))


def test_terminal_questions_only_when_stdin_is_a_tty(monkeypatch):
    import automind

    class Stdin:
        def __init__(self, tty):
            self.tty = tty

        def isatty(self):
            return self.tty

    ask = object()
    monkeypatch.setattr(automind.sys, "stdin", Stdin(True))
    assert automind.headless_human(ask) is ask
    monkeypatch.setattr(automind.sys, "stdin", Stdin(False))
    assert automind.headless_human(ask) is None
    monkeypatch.setattr(automind.sys, "stdin", None)
    assert automind.headless_human(ask) is None


# ------------------------------------------------------------------ 6. frozen tests are explained to the coder

def test_instructions_say_existing_tests_are_read_only():
    from tests.v2.taskloop_helpers import make_info, make_task
    text = taskloop.build_instructions(make_task(), make_info(), "")
    assert "existing test files not listed under Edit are read-only" in text
    assert "put new tests in a new test file" in text


def test_reverted_test_files_are_named_in_the_next_attempts_feedback(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run, make_task
    run, repo, _ = make_run(tmp_path, {"review": [APPROVE]})
    edits = [{"calc.py": MUL_CODE, "test_calc.py": "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"},
             {"test_mul.py": MUL_TEST}]
    engine = FakeEngine({"T01": edits})
    status = taskloop.run_task(run, make_task(), engine, make_info(), run.integration_branch, None)
    assert status == "done"
    second = engine.calls[1][1]
    assert "test_calc.py" in second and "read-only" in second and "reverted" in second


# ------------------------------------------------------------------ minor: review outage inside a task

def test_review_outage_merges_because_the_gates_passed(tmp_path):
    from tests.v2.taskloop_helpers import make_info, make_run, make_task
    run, repo, reviewer = make_run(tmp_path, {})  # no review reply: the reviewer call raises
    status = taskloop.run_task(run, make_task(), FakeEngine({"T01": [MUL_EDIT | {"test_mul.py": MUL_TEST}]}),
                               make_info(), run.integration_branch, None)
    assert status == "done"
    assert "T01: review unavailable (AssertionError) → merging (gates passed)" in decisions(repo)
    assert "feat(task-01): Add mul" in git(["log", "--format=%s", run.integration_branch], repo)


# ------------------------------------------------------------------ 9. the problem asks for a "forbidden" term

def test_problem_requesting_a_violation_term_makes_it_advisory(tmp_path, monkeypatch):
    from v2 import orchestrator as orch
    from v2.stations.scout import CodebaseInfo
    from tests.v2.taskloop_helpers import make_run
    run, repo, _ = make_run(tmp_path)
    info = CodebaseInfo(standards=["potato-auth"])
    orch._standards_from_spec(run, info, "Add sign-in using keycloak-js (the client insists).", "## Goal\nlogin\n")
    assert info.advisory == {"potato-auth": ["keycloak-js"]}
    assert "standard potato-auth: 'keycloak-js' requested by the problem → advisory" in decisions(repo)
    assert json.loads((repo / "factory-logs/codebase.json").read_text(encoding="utf-8"))["advisory"] == info.advisory


# ------------------------------------------------------------------ 8. change requests after the last task

def test_change_request_during_accept_gets_one_more_round(tmp_path):
    from v2.inbox import submit_to_repo
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1"])])
    spec = SPEC.replace("2. AC2: div(6, 3) returns 2\n", "")
    change = json.dumps({"spec": spec + "\n2. AC2: div(6, 3) returns 2\n", "summary": "div added",
                         "ops": {"add": [task_json("X", "Add div", ["calc.py", "test_div.py"], ["AC2"])]}})
    llm, asks = fake(spec=[spec], plan=[plan], change=[change],
                     accept=['{"AC1": true}', '{"AC1": true, "AC2": true}'])

    class LateRequest:
        def __call__(self, station, system, prompt):
            if station == "accept" and len(llm.replies["accept"]) == 2:
                submit_to_repo(tmp_path / "pyrepo", "Please also add div(a, b).")  # arrives during Accept
            return llm(station, system, prompt)

    asks = {role: LateRequest() for role in asks}
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}))
    assert status == "DONE"
    assert [e["id"] for e in events(repo, "change_request_applied")] == ["CR-1"]
    assert "change request(s) arrived after the last task" in decisions(repo)
    assert "def div" in (repo / "calc.py").read_text(encoding="utf-8")
    assert len([e for e in events(repo, "stage") if e["name"] == "accept"]) == 2


def test_late_change_request_round_is_bounded_to_one(tmp_path):
    from v2.inbox import submit_to_repo
    plan = json.dumps([task_json("T01", "Add mul", ["calc.py", "test_mul.py"], ["AC1", "AC2"])])
    llm, asks = fake(plan=[plan], change=["not json", "not json"],
                     accept=['{"AC1": true, "AC2": true}'] * 2)

    class AlwaysLate:
        def __call__(self, station, system, prompt):
            if station == "accept":
                submit_to_repo(tmp_path / "pyrepo", "one more thing")
            return llm(station, system, prompt)

    asks = {role: AlwaysLate() for role in asks}
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT]}))
    assert len([e for e in events(repo, "stage") if e["name"] == "accept"]) == 2  # not a third time
    assert events(repo, "run_finished")[-1]["status"] in ("DONE", "PARTIAL")


# ------------------------------------------------------------------ minors

def test_report_token_totals_use_the_estimate_like_the_metrics(tmp_path):
    from tests.v2.taskloop_helpers import make_run
    from v2.stations.deliver import _tokens_by_role
    run, repo, _ = make_run(tmp_path)
    run.log.emit("llm_usage", role="coder", provider="gemma", status=200, prompt_tokens=50, completion_tokens=1,
                 completion_tokens_est=400, usage_estimated=True)
    assert _tokens_by_role(run)["coder"][:3] == [1, 50, 400]


def test_fake_run_never_builds_a_virtualenv(tmp_path, monkeypatch):
    import automind
    from v2 import commands
    monkeypatch.setattr(commands, "find_uv", lambda: "uv")  # even with uv installed: no network in the smoke test
    found = commands.detect_commands(make_python_repo(tmp_path), automind.FAKE_COMMANDS)
    assert "uv" not in found["install"] and ".venv" not in found["test"]


def test_gitignore_covers_the_mock_servers_log():
    import config
    assert "mock_reports.jsonl" in (config.ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_metrics_bar_shows_providers_and_switches():
    import config
    page = (config.ROOT / "ui/automind.html").read_text(encoding="utf-8")
    assert '"Providers", providerText(m.providers)' in page and "m.provider_switches.length} switches" in page


def test_crash_inside_a_task_commits_the_record_on_the_run_branch(tmp_path):
    llm, asks = fake()

    class InterruptedEdit(FakeEngine):
        def edit(self, run, task, instructions):
            super().edit(run, task, instructions)  # half-done work on the task branch
            raise KeyboardInterrupt

    repo = make_python_repo(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        go(tmp_path, asks, InterruptedEdit({"T01": [MUL_EDIT]}), repo=repo)
    assert git(["rev-parse", "--abbrev-ref", "HEAD"], repo) == "main" and porcelain(repo) == ""
    assert "chore(factory): crashed run record" in git(["log", "--format=%s", "main"], repo)
    report = git(["show", "main:factory-logs/REPORT.md"], repo)  # where print_outcome points
    assert "CRASHED" in report
    tasks = json.loads(git(["show", "main:factory-logs/tasks.json"], repo))
    assert tasks[0]["status"] == "running"  # the task branch's uncommitted notes were carried over
    assert "def mul" not in git(["show", "main:calc.py"], repo)  # the half-done code was not
