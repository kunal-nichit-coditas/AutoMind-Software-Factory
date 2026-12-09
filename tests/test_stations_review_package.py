import zipfile

import pytest

from runctx import Run
from stations import s5_review, s6_package
from tests.fakes import FakeLLM


@pytest.mark.parametrize("reply,verdict", [
    ("ok\nVERDICT: APPROVE", "APPROVE"),
    ("VERDICT: APPROVE\nmore\nverdict: changes_requested", "CHANGES_REQUESTED"),
    ("no verdict here", "CHANGES_REQUESTED"),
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
