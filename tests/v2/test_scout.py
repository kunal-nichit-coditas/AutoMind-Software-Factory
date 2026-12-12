import json
import shutil

import pytest

from tests.fakes import FakeLLM
from tests.v2.fixtures import make_no_tests_repo, make_node_repo, make_python_repo
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.stations.scout import scout

NOTES = "## Overview\nA calculator.\n## Risks\nNone."


def make_run(repo, settings=None):
    llm = FakeLLM({"scout": [NOTES]})
    run = RunV2.create(repo, settings or Settings(), {"scout": llm}, echo=False, run_id="T")
    return run, llm


def events(repo):
    lines = (repo / "factory-logs/events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_scout_python_repo(tmp_path):
    repo = make_python_repo(tmp_path)
    run, llm = make_run(repo)
    info = scout(run)
    assert info.commands["test"] == "python -m pytest -q"
    assert info.tests_available and (info.baseline_passed, info.baseline_failed) == (2, 0)
    assert info.baseline_failing == set()
    assert info.languages[".py"] == 2
    assert (repo / "factory-logs/01-codebase.md").read_text(encoding="utf-8") == NOTES
    saved = json.loads((repo / "factory-logs/codebase.json").read_text(encoding="utf-8"))
    assert saved["baseline_passed"] == 2 and saved["baseline_failing"] == []
    prompt = llm.calls[0][1]
    assert "calc.py" in prompt and "test_calc.py" in prompt and "2 passed" in prompt
    assert len(prompt) <= 24_000
    evs = events(repo)
    assert evs[1]["type"] == "stage" and evs[1]["name"] == "scout"
    assert any(e["type"] == "decision" and "detected test command" in e["text"] for e in evs)


@pytest.mark.skipif(shutil.which("node") is None or shutil.which("npm") is None, reason="node not installed")
def test_scout_node_repo(tmp_path):
    repo = make_node_repo(tmp_path)
    run, _ = make_run(repo)
    info = scout(run)
    assert info.commands["test"] == "npm test"
    assert info.tests_available and info.baseline_passed == 1


def test_scout_without_runnable_tests(tmp_path):
    repo = make_no_tests_repo(tmp_path)
    run, _ = make_run(repo)
    info = scout(run)
    assert not info.tests_available and info.baseline_passed == 0
    assert (repo / "factory-logs/01-codebase.md").exists()
    assert any("without tests" in e.get("text", "") for e in events(repo))


def test_scout_repo_map_used_and_failure_skipped(tmp_path):
    repo = make_no_tests_repo(tmp_path)

    class Engine:
        def repo_map(self, run):
            return "tool.py:\n  def main"

    run, llm = make_run(repo)
    scout(run, engine=Engine())
    assert "def main" in llm.calls[0][1]

    class Broken:
        def repo_map(self, run):
            raise RuntimeError("aider missing")

    run, _ = make_run(repo)
    scout(run, engine=Broken())
    assert any("repo map unavailable" in e.get("text", "") for e in events(repo))


def test_scout_override_command_unparsable_output(tmp_path):
    repo = make_python_repo(tmp_path)
    settings = Settings()
    settings.commands["test"] = "python -c \"print('FAILED t.py::test_x'); raise SystemExit(1)\""
    run, _ = make_run(repo, settings)
    info = scout(run)
    assert info.commands["test"].startswith("python -c")
    assert not info.tests_available  # exit 1 and no parsable counts


def test_scout_prompt_keeps_key_sections_on_huge_repo(tmp_path):
    from tests.v2.fixtures import _commit_repo
    files = {f"pkg{i % 30}/sub/module_number_{i}.py": "x = 1\n" for i in range(3000)}
    files["README.md"] = "# Big\n"
    repo = _commit_repo(tmp_path / "big", files)
    run, llm = make_run(repo)
    scout(run)
    prompt = llm.calls[0][1]
    assert "## Baseline" in prompt and "## Detected commands" in prompt
    assert prompt.index("## Detected commands") < prompt.index("## File tree")
    assert "files; per top-level directory" in prompt
    assert len(prompt) <= 24_000


def test_scout_install_failure_still_runs_tests(tmp_path):
    repo = make_python_repo(tmp_path)
    settings = Settings()
    settings.commands["install"] = "python -c \"raise SystemExit(3)\""
    run, _ = make_run(repo, settings)
    info = scout(run)
    assert info.tests_available and info.baseline_passed == 2
    assert any("install failed" in e.get("text", "") for e in events(repo))


def test_scout_missing_lint_tool_is_not_available(tmp_path):
    repo = make_python_repo(tmp_path)
    settings = Settings()
    settings.commands["lint"] = "definitely-not-a-real-linter-xyz"
    run, _ = make_run(repo, settings)
    assert not scout(run).lint_available


def test_scout_records_whether_baseline_lint_was_clean(tmp_path):
    repo = make_python_repo(tmp_path)
    settings = Settings()
    settings.commands["lint"] = 'python -c "import sys; sys.exit(1)"'
    run, _ = make_run(repo, settings)
    info = scout(run)
    assert info.lint_available and not info.baseline_lint_ok


def test_codebase_info_conventions_excerpt():
    from v2.stations.scout import CodebaseInfo
    info = CodebaseInfo(notes="## Overview\nx\n## Conventions\nsnake_case\n## Risks\nnone\n")
    assert info.conventions() == "## Conventions\nsnake_case"
    assert CodebaseInfo(notes="plain notes " * 400).conventions() == ("plain notes " * 400)[:3000].strip()
