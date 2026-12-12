"""Shared setup for the gate / review / task-loop tests: a fixture repo on an integration branch."""
import json

from tests.fakes import FakeLLM
from tests.v2.fixtures import _commit_repo, make_python_repo
from v2.repo import git, start_branch
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task

MUL_CODE = ("def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n\n\n"
            "def mul(a, b):\n    return a * b\n")
MUL_TEST = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
NOTES = "## Overview\nA calculator.\n## Conventions\nsnake_case functions, pytest tests in test_*.py\n## Risks\nNone.\n"


def make_task(**over) -> Task:
    fields = dict(id="T01", title="Add mul", goal="Add a mul(a, b) function.",
                  files_to_edit=["calc.py", "test_mul.py"], files_to_read=["README.md"],
                  acs=["AC1: mul(2, 3) == 6"], test_expectation="test_mul in test_mul.py")
    fields.update(over)
    return Task(**fields)


def make_info(**over) -> CodebaseInfo:
    fields = dict(commands={"install": "", "test": "python -m pytest -q", "lint": ""},
                  tests_available=True, baseline_passed=2, baseline_failed=0, notes=NOTES)
    fields.update(over)
    return CodebaseInfo(**fields)


def make_run(tmp_path, replies=None, settings=None, repo=None):
    """A RunV2 on a fresh python fixture repo, checked out on its integration branch."""
    repo = repo or make_python_repo(tmp_path)
    reviewer = FakeLLM(replies or {})
    run = RunV2.create(repo, settings or Settings(), {"reviewer": reviewer}, echo=False, run_id="T")
    run.save("01-codebase.md", NOTES)
    start_branch(repo, run.integration_branch, "main")
    return run, repo, reviewer


def make_failing_repo(tmp_path):
    """The python fixture plus one test that already fails (the baseline is red)."""
    return _commit_repo(tmp_path / "redrepo", {
        "calc.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
        "test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "test_broken.py": "def test_broken():\n    assert False\n",
    })


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def head(repo, ref="HEAD") -> str:
    return git(["rev-parse", ref], repo)


def events(repo, kind=None):
    lines = (repo / "factory-logs/events.jsonl").read_text(encoding="utf-8").splitlines()
    evs = [json.loads(line) for line in lines if line.strip()]
    return [e for e in evs if kind is None or e["type"] == kind]


def decisions(repo) -> str:
    return "\n".join(e["text"] for e in events(repo, "decision"))
