"""The rehearsal kit: practice repos start green and the problem/CR files exist."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from rehearsal.make_practice_repo import make_practice_repos

REHEARSAL = Path(__file__).resolve().parents[2] / "rehearsal"


def _run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120)


def test_practice_repos_are_committed_on_main(tmp_path):
    for repo in make_practice_repos(tmp_path):
        assert _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() == "main"
        assert _run(["git", "status", "--porcelain"], repo).stdout == ""


def test_practice_py_baseline_passes(tmp_path):
    py, _ = make_practice_repos(tmp_path)
    result = _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], py)
    assert result.returncode == 0, result.stdout


@pytest.mark.skipif(shutil.which("npm") is None, reason="node/npm not installed")
def test_practice_js_baseline_passes(tmp_path):
    _, js = make_practice_repos(tmp_path)
    result = subprocess.run("npm test", cwd=js, shell=True, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout


def test_rebuilding_overwrites(tmp_path):
    py, _ = make_practice_repos(tmp_path)
    (py / "junk.txt").write_text("x", encoding="utf-8")
    py, _ = make_practice_repos(tmp_path)
    assert not (py / "junk.txt").exists()


@pytest.mark.parametrize("name", ["problem-py.md", "problem-js.md", "change-request-py.md", "change-request-js.md"])
def test_problem_and_change_request_files_exist(name):
    assert (REHEARSAL / name).read_text(encoding="utf-8").strip()
