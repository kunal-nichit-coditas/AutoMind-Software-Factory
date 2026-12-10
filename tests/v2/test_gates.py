from tests.v2.taskloop_helpers import (MUL_CODE, MUL_TEST, decisions, events, head, make_failing_repo,
                                       make_info, make_run, make_task, write)
from v2.stations.gates import PROTECTED, is_protected, looks_like_test, run_gates

FAIL_LINT = 'python -c "import sys; sys.exit(1)"'


def test_looks_like_test():
    for path in ("test_calc.py", "tests/helpers.py", "src/__tests__/a.js", "greet.spec.ts",
                 "pkg/calc_test.go", "test/x.c"):
        assert looks_like_test(path), path
    for path in ("calc.py", "src/latest.py", "contest/x.py"):
        assert not looks_like_test(path), path


def test_is_protected_unless_listed():
    task = make_task(files_to_edit=["calc.py", "poetry.lock"])
    assert ".factory/" in PROTECTED
    assert is_protected(".github/workflows/ci.yml", task)
    assert is_protected("web/package-lock.json", task)
    assert not is_protected("poetry.lock", task)
    assert not is_protected("calc.py", task)


def test_gates_pass_for_code_plus_test(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    result = run_gates(run, make_task(), make_info(), base)
    assert result.ok and result.tests_ok and result.lint_ok and result.test_touched
    assert result.new_failures == [] and result.protected_touched == []
    gate = events(repo, "gate_result")[-1]
    assert gate["ok"] and gate["id"] == "T01"


def test_gate_empty_diff_fails(tmp_path):
    run, repo, _ = make_run(tmp_path)
    result = run_gates(run, make_task(), make_info(), head(repo))
    assert not result.ok and "no changes" in result.output


def test_gate_rejects_protected_paths(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    write(repo, ".github/workflows/ci.yml", "on: push\n")
    write(repo, "package-lock.json", "{}\n")
    result = run_gates(run, make_task(), make_info(), base)
    assert sorted(result.protected_touched) == [".github/workflows/ci.yml", "package-lock.json"]
    assert not (repo / ".github/workflows/ci.yml").exists()
    assert not (repo / "package-lock.json").exists()
    assert "reverted protected path .github/workflows/ci.yml" in decisions(repo)
    assert result.ok  # the rest of the change is fine once the protected edits are undone


def test_gate_protected_only_change_is_empty(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "go.sum", "x\n")
    result = run_gates(run, make_task(), make_info(), base)
    assert result.protected_touched == ["go.sum"]
    assert not result.ok and "no changes" in result.output


def test_new_failure_vs_baseline_blocks(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST.replace("== 6", "== 7"))
    result = run_gates(run, make_task(), make_info(), base)
    assert not result.ok and not result.tests_ok
    assert result.new_failures == ["test_mul.py::test_mul"]
    assert "test_mul.py::test_mul" in result.output


def test_known_baseline_failure_does_not_block(tmp_path):
    repo = make_failing_repo(tmp_path)
    run, repo, _ = make_run(tmp_path, repo=repo)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    info = make_info(baseline_passed=1, baseline_failed=1, baseline_failing={"test_broken.py::test_broken"})
    result = run_gates(run, make_task(), info, base)
    assert result.ok and result.tests_ok and result.new_failures == []


def test_code_task_without_test_change_fails(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    result = run_gates(run, make_task(), make_info(), base)
    assert not result.ok and result.tests_ok and not result.test_touched
    assert "no test" in result.output


def test_no_test_task_needs_no_test_change(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "README.md", "# Calc\n\nNow with docs.\n")
    result = run_gates(run, make_task(no_test=True), make_info(), base)
    assert result.ok


def test_tests_unavailable_means_lint_and_review_only(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    result = run_gates(run, make_task(), make_info(tests_available=False), base)
    assert result.ok and result.tests_ok
    assert "tests unavailable → lint + review only" in decisions(repo)


def test_lint_must_stay_clean_when_baseline_was_clean(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    info = make_info(commands={"test": "python -m pytest -q", "lint": FAIL_LINT}, lint_available=True)
    result = run_gates(run, make_task(), info, base)
    assert not result.ok and not result.lint_ok


def test_lint_is_not_a_blocker_when_baseline_lint_failed(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    info = make_info(commands={"test": "python -m pytest -q", "lint": FAIL_LINT},
                     lint_available=True, baseline_lint_ok=False)
    result = run_gates(run, make_task(), info, base)
    assert result.ok and not result.lint_ok
    assert "baseline lint already failing → lint is not a blocker" in decisions(repo)
