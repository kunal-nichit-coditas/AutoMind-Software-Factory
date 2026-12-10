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


def _fix_reply(tmp_path, reply):
    fake = FakeLLM({"code": [BAD, reply]})
    run = Run.create("x", fake, tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    written = s3_code.write_code(run, "s", "p", attempt=2, feedback="1 failed")
    return run, written


def test_fix_mode_refuses_conftest(tmp_path):
    run, written = _fix_reply(tmp_path, "=== FILE: main.py ===\nx = 1\n=== FILE: sub/conftest.py ===\nz = 1\n")
    assert written == ["main.py"]
    assert not (run.app_dir / "sub" / "conftest.py").exists()
    assert any(e["type"] == "decision" and "sub/conftest.py" in e["text"] for e in run.log.since(0))


def test_fix_mode_refuses_new_test_file(tmp_path):
    run, written = _fix_reply(tmp_path, "=== FILE: main.py ===\nx = 1\n=== FILE: test_extra.py ===\ndef test_x(): pass\n")
    assert written == ["main.py"]
    assert not (run.app_dir / "test_extra.py").exists()


def test_fix_mode_empty_reply_keeps_program(tmp_path):
    run, written = _fix_reply(tmp_path, "sorry")
    assert written == [] and (run.app_dir / "main.py").exists()


def test_run_is_isolated_from_factory_files(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    (tmp_path / "secret_mod.py").write_text("X = 1\n", encoding="utf-8")
    run = Run.create("x", FakeLLM({}), tmp_path / "runs", echo=False)
    (run.app_dir / "test_leak.py").write_text("def test_leak():\n    import secret_mod\n", encoding="utf-8")
    assert s4_test.run_tests(run, attempt=1).ok is False


def test_syntax_error_in_tests_counts_as_failed(tmp_path):
    run = Run.create("x", FakeLLM({}), tmp_path, echo=False)
    (run.app_dir / "test_bad.py").write_text("def test_x(:\n", encoding="utf-8")
    r = s4_test.run_tests(run, attempt=1)
    assert r.ok is False and r.failed >= 1


def test_fix_mode_accepts_tests_when_none_exist_yet(tmp_path):
    run = Run.create("x", FakeLLM({"code": [GOOD]}), tmp_path, echo=False)
    written = s3_code.write_code(run, "s", "p", attempt=2, feedback="Your last reply contained no files.")
    assert sorted(written) == ["main.py", "test_main.py"]
    assert "No test files exist yet" in run.ask.calls[-1][1]  # the coder is told to add tests


def test_fix_mode_still_refuses_pytest_config_without_tests(tmp_path):
    reply = GOOD + "=== FILE: conftest.py ===\nx = 1\n"
    run = Run.create("x", FakeLLM({"code": [reply]}), tmp_path, echo=False)
    written = s3_code.write_code(run, "s", "p", attempt=2, feedback="no files")
    assert "conftest.py" not in written and not (run.app_dir / "conftest.py").exists()


def test_timeout_is_marked_in_the_event(tmp_path):
    run = Run.create("x", FakeLLM({"code": [HANG]}), tmp_path, echo=False)
    s3_code.write_code(run, "s", "p", attempt=1)
    s4_test.run_tests(run, attempt=1, timeout=3)
    result = [e for e in run.log.since(0) if e["type"] == "tests_result"][-1]
    assert result["timed_out"] is True


def test_api_key_is_not_passed_to_generated_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-KEY-123")
    run = Run.create("x", FakeLLM({}), tmp_path, echo=False)
    (run.app_dir / "test_env.py").write_text(
        "import os\ndef test_no_key():\n"
        "    assert not [k for k in os.environ if k.lower() == 'gemini_api_key']\n", encoding="utf-8")
    assert s4_test.run_tests(run, attempt=1).ok is True
