import zipfile

import pytest

from runctx import Run
from stations import s5_review, s6_package
from tests.fakes import FakeLLM


@pytest.mark.parametrize("reply,verdict", [
    ("ok\nVERDICT: APPROVE", "APPROVE"),
    ("VERDICT: APPROVE\nmore\nverdict: changes_requested", "CHANGES_REQUESTED"),
    ("no verdict here", "CHANGES_REQUESTED"),
    ("**VERDICT: APPROVE**", "APPROVE"),
    ("`VERDICT: CHANGES_REQUESTED`", "CHANGES_REQUESTED"),
    ("Verdict: approve.", "APPROVE"),
    ("VERDICT:\nAPPROVE", "CHANGES_REQUESTED"),
])
def test_review_verdict_parsing(tmp_path, reply, verdict):
    run = Run.create("x", FakeLLM({"review": [reply]}), tmp_path, echo=False)
    assert s5_review.review(run, "spec", "1 passed", round_no=1)[0] == verdict
    assert (run.run_dir / "06-review-1.md").exists()


def test_package_writes_readme_and_zip(tmp_path):
    run = Run.create("expense splitter", FakeLLM({"package": ["# Expense splitter\nRun: python main.py"]}), tmp_path, echo=False)
    (run.app_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    zip_path = s6_package.package(run, "spec")
    assert zip_path.name.endswith("expense-splitter.zip")
    names = zipfile.ZipFile(zip_path).namelist()
    assert "main.py" in names and "README.md" in names


def test_review_without_verdict_logs_decision(tmp_path):
    run = Run.create("x", FakeLLM({"review": ["no verdict here"]}), tmp_path, echo=False)
    s5_review.review(run, "spec", "1 passed", round_no=1)
    texts = [e.get("text") for e in run.log.since(0) if e["type"] == "decision"]
    assert "reviewer gave no verdict; treating as CHANGES_REQUESTED" in texts


def test_package_strips_fence_and_filters_zip(tmp_path):
    reply = "```markdown\n# App\nRun: python main.py\n```"
    run = Run.create("my app", FakeLLM({"package": [reply]}), tmp_path, echo=False)
    (run.app_dir / "sub").mkdir()
    (run.app_dir / "sub" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (run.app_dir / "__pycache__").mkdir()
    (run.app_dir / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    zip_path = s6_package.package(run, "spec")
    names = zipfile.ZipFile(zip_path).namelist()
    assert "sub/a.py" in names
    assert not any("__pycache__" in n for n in names)
    assert (run.app_dir / "README.md").read_text(encoding="utf-8") == "# App\nRun: python main.py\n"
    written = [e for e in run.log.since(0) if e["type"] == "files_written"][-1]
    assert written["written"] == ["app/README.md", "dist/my-app.zip"]


def test_package_zip_uses_fallback_slug(tmp_path):
    run = Run.create("!!!", FakeLLM({"package": ["# App"]}), tmp_path, echo=False)
    assert s6_package.package(run, "spec").name == "run.zip"
