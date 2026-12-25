"""REPORT.md and FACTORY.md say what really happened in the run: tests, models, branches."""
from tests.v2.fake_engine import FakeEngine
from tests.v2.fixtures import make_no_tests_repo, make_python_repo
from tests.v2.taskloop_helpers import make_info, make_run
from tests.v2.test_orchestrator import DIV_EDIT, MUL_EDIT, fake, go
from tests.v2.test_scout import BROKEN
from v2.settings import ModelRole, Settings
from v2.stations.accept import AcceptResult
from v2.stations.deliver import factory_intro

OK = AcceptResult(acs={"AC1": True}, tests_ok=True, lint_ok=True, test_summary="3 passed, 0 failed")


def pages(repo):
    return [(repo / name).read_text(encoding="utf-8")
            for name in ("factory-logs/REPORT.md", "FACTORY.md", "factory-logs/acceptance.md")]


def test_run_whose_tests_never_ran_is_partial_and_says_so(tmp_path):
    settings = Settings()
    settings.commands["test"] = BROKEN
    llm, asks = fake(repair=["{}"], accept=['{"AC1": true, "AC2": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}), settings=settings)
    assert status == "PARTIAL"
    for page in pages(repo):
        assert "NOT RUN" in page and "exit code 1" in page
    assert "were NOT RUN**" in pages(repo)[1]


def test_run_without_a_test_command_says_not_run(tmp_path):
    llm, asks = fake(accept=['{"AC1": true, "AC2": true}'])
    status, repo = go(tmp_path, asks, FakeEngine({"T01": [MUL_EDIT], "T02": [DIV_EDIT]}), repo=make_no_tests_repo(tmp_path))
    assert status == "DONE"
    for page in pages(repo):
        assert "NOT RUN" in page and "no test command" in page


def intro(tmp_path, coder="", reviewer="", branch="main"):
    settings = Settings()
    if coder:
        settings.models = {"coder": ModelRole("http://x", coder, "K"), "reviewer": ModelRole("http://x", reviewer, "K")}
    run, _, _ = make_run(tmp_path, settings=settings)
    run.integration_branch = branch
    run.save("codebase.json", make_info().to_json())
    return factory_intro(run, OK)


def test_intro_names_the_models_and_the_branch(tmp_path):
    text = intro(tmp_path, "model-a", "model-b")
    assert "a second model (`model-b`; the coder is `model-a`)" in text
    assert "the default branch (`main`)" in text and "and pushed" not in text  # there is no origin
    assert "3 passed, 0 failed (ok)" in text and "NOT RUN" not in text


def test_intro_does_not_claim_a_second_model_when_there_is_one(tmp_path):
    text = intro(tmp_path, "model-a", "model-a", branch="automind/run-T")
    assert "second model" not in text and "the same model that wrote the code (`model-a`)" in text
    assert "the run branch (`automind/run-T`)" in text


def test_intro_of_a_run_without_models(tmp_path):
    assert "second model" not in intro(tmp_path)


def test_tests_that_ran_only_at_the_end_are_reported_as_such(tmp_path):
    from v2.stations.deliver import tests_statement
    run, _, _ = make_run(tmp_path, repo=make_python_repo(tmp_path))
    run.save("codebase.json", make_info(tests_problem="timed out").to_json())
    assert "They ran only at the end" in tests_statement(run, OK)
