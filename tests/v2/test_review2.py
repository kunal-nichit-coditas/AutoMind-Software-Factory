from stations.s5_review import parse_verdict
from tests.v2.taskloop_helpers import decisions, make_info, make_run, make_task
from v2.stations.review2 import review_task

DIFF = "diff --git a/calc.py b/calc.py\n+def mul(a, b):\n+    return a * b\n"


def test_parse_verdict():
    assert parse_verdict("ok\nVERDICT: APPROVE") == "APPROVE"
    assert parse_verdict("**VERDICT: changes_requested**") == "CHANGES_REQUESTED"
    assert parse_verdict("VERDICT: APPROVE\nlater\nVERDICT: CHANGES_REQUESTED") == "CHANGES_REQUESTED"
    assert parse_verdict("no verdict here") is None


def test_review_task_approves_and_saves(tmp_path):
    run, repo, reviewer = make_run(tmp_path, {"review": ["Looks right.\nVERDICT: APPROVE"]})
    verdict, text = review_task(run, make_task(), DIFF, make_info())
    assert verdict == "APPROVE" and "Looks right." in text
    saved = (repo / "factory-logs/reviews/T01-1.md").read_text(encoding="utf-8")
    assert "VERDICT: APPROVE" in saved
    prompt = reviewer.calls[0][1]
    assert "Add a mul(a, b) function." in prompt and "AC1: mul(2, 3) == 6" in prompt
    assert "def mul(a, b)" in prompt and "snake_case functions" in prompt


def test_review_numbers_rounds_and_defaults_to_changes(tmp_path):
    run, repo, _ = make_run(tmp_path, {"review": ["VERDICT: APPROVE", "I am not sure."]})
    review_task(run, make_task(), DIFF, make_info())
    verdict, _ = review_task(run, make_task(), DIFF, make_info())
    assert verdict == "CHANGES_REQUESTED"
    assert (repo / "factory-logs/reviews/T01-2.md").exists()
    assert "no verdict" in decisions(repo)


def test_review_prompt_carries_the_gate_summary(tmp_path):
    run, _, reviewer = make_run(tmp_path, {"review": ["VERDICT: APPROVE"]})
    review_task(run, make_task(), DIFF, make_info(), "lint ok; tests ok")
    assert "## Gate results\nlint ok; tests ok" in reviewer.calls[0][1]
