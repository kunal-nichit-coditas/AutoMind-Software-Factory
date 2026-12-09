from runctx import Run
from stations import s3_code, s4_test
from tests.fakes import FakeLLM, GOOD, BAD, HANG


def test_first_attempt_writes_all_files(tmp_path):
    run = Run.create("x", FakeLLM({"code": [GOOD]}), tmp_path, echo=False)
    assert sorted(s3_code.write_code(run, "spec", "plan", attempt=1)) == ["main.py", "test_main.py"]


def test_fix_mode_freezes_tests_and_replaces_source(tmp_path):
    weakened = "=== FILE: main.py ===\ndef add(a, b):\n    return a + b\n=== FILE: test_main.py ===\ndef test_add():\n    pass\n"
    fake = FakeLLM({"code": [BAD, weakened]})
    run = Run.create("x", fake, tmp_path, echo=False)
    s3_code.write_code(run, "spec", "plan", attempt=1)
    written = s3_code.write_code(run, "spec", "plan", attempt=2, feedback="1 failed")
    assert written == ["main.py"]
    assert "assert add(2, 3) == 5" in (run.app_dir / "test_main.py").read_text(encoding="utf-8")
    assert "1 failed" in fake.calls[-1][1] and "return a - b" in fake.calls[-1][1]
    assert any(e["type"] == "decision" and "test_main.py" in e["text"] for e in run.log.since(0))


def test_code_station_no_files_counts_as_failure(tmp_path):
    run = Run.create("x", FakeLLM({"code": ["I cannot do that"]}), tmp_path, echo=False)
    assert s3_code.write_code(run, "s", "p", attempt=1) == []
    assert run.log.since(0)[-1]["status"] == "failed"


def test_run_tests_pass_and_fail(tmp_path):
    run = Run.create("x", FakeLLM({"code": [GOOD]}), tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    r = s4_test.run_tests(run, attempt=1)
    assert (r.ok, r.passed, r.failed) == (True, 1, 0)
    (run.app_dir / "main.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    r2 = s4_test.run_tests(run, attempt=2)
    assert (r2.ok, r2.failed) == (False, 1)
    assert (run.run_dir / "05-test-attempt-2.txt").exists()


def test_run_tests_no_tests_is_not_ok(tmp_path):
    run = Run.create("x", FakeLLM({}), tmp_path, echo=False)
    (run.app_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    assert s4_test.run_tests(run, attempt=1).ok is False


def test_run_tests_times_out(tmp_path):
    run = Run.create("x", FakeLLM({"code": [HANG]}), tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    r = s4_test.run_tests(run, attempt=1, timeout=3)
    assert r.ok is False and "TIMEOUT" in r.output
