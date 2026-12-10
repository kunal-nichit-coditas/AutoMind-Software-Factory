import pytest

from runctx import Run
from tests.fakes import FakeLLM
from stations import s1_spec, s2_plan


def test_make_spec_saves_and_emits(tmp_path):
    fake = FakeLLM({"spec": ["# Spec\nAC1: works"]})
    run = Run.create("splitter", fake, tmp_path, echo=False)
    assert s1_spec.make_spec(run, "splitter") == "# Spec\nAC1: works"
    assert (run.run_dir / "02-spec.md").read_text(encoding="utf-8") == "# Spec\nAC1: works"
    types = [e["type"] for e in run.log.since(0)]
    assert types[-3:] == ["station_started", "llm_call", "station_finished"]


def test_make_spec_with_feedback_includes_previous_and_feedback(tmp_path):
    fake = FakeLLM({"spec": ["v1", "v2"]})
    run = Run.create("splitter", fake, tmp_path, echo=False)
    s1_spec.make_spec(run, "splitter")
    s1_spec.make_spec(run, "splitter", feedback="support 3 people", attempt=2)
    prompt = fake.calls[-1][1]
    assert "v1" in prompt and "support 3 people" in prompt
    started = [e for e in run.log.since(0) if e["type"] == "station_started"]
    assert started[-1]["attempt"] == 2


@pytest.mark.parametrize("text,q", [
    ("BLOCKER: What should the app do?", "What should the app do?"),
    ("\n  BLOCKER:   Which game?\n", "Which game?"),
    ("**BLOCKER:** Which game?", "Which game?"),
    ("# BLOCKER: Which game?", "Which game?"),
    ("# Spec\nBLOCKER: not first line", None),
])
def test_blocker_question(text, q):
    assert s1_spec.blocker_question(text) == q


def test_make_plan_saves(tmp_path):
    run = Run.create("x", FakeLLM({"plan": ["the plan"]}), tmp_path, echo=False)
    assert s2_plan.make_plan(run, "spec") == "the plan"
    assert (run.run_dir / "03-plan.md").exists()
