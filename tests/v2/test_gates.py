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
    assert "factory-logs/" in PROTECTED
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
    assert result.tests_run and gate["tests_run"] and "tests ok" in result.summary
    assert gate["available"] and gate["passed"] >= 1 and gate["failed"] == 0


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
    assert result.ok and result.tests_ok and not result.tests_run
    assert "tests NOT RUN" in result.summary and "tests ok" not in result.summary
    assert events(repo, "gate_result")[-1]["tests_run"] is False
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


JEST_LIKE = 'python -c "print(\'Tests: 2 passed, 2 total\'); raise SystemExit(1)"'
JEST_ONE_FAILED = 'python -c "print(\'Tests: 1 failed, 1 passed, 2 total\'); raise SystemExit(1)"'


def test_test_runner_config_is_protected(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    write(repo, "conftest.py", "collect_ignore = ['test_calc.py']\n")
    write(repo, "pytest.ini", "[pytest]\naddopts = -k nothing\n")
    write(repo, "web/jest.config.js", "module.exports = {}\n")
    result = run_gates(run, make_task(), make_info(), base)
    assert sorted(result.protected_touched) == ["conftest.py", "pytest.ini", "web/jest.config.js"]
    assert not (repo / "conftest.py").exists() and result.ok
    assert not is_protected("conftest.py", make_task(files_to_edit=["conftest.py"]))


def test_empty_or_deleted_test_files_do_not_count_as_test_changes(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", "")
    result = run_gates(run, make_task(), make_info(), base)
    assert not result.ok and not result.test_touched


def test_deleting_an_existing_test_file_fails(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    (repo / "test_calc.py").unlink()
    result = run_gates(run, make_task(), make_info(baseline_passed=0), base)
    assert not result.ok and "deleted existing test file(s): test_calc.py" in result.output


def test_tests_that_disappear_fail_the_gate(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    result = run_gates(run, make_task(), make_info(baseline_passed=5), base)
    assert not result.ok and not result.tests_ok
    assert "tests disappeared (5 → 3)" in result.output


def test_nonzero_exit_without_failures_fails(tmp_path):
    """A jest suite that does not compile prints only passes but exits 1."""
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    info = make_info(commands={"test": JEST_LIKE, "lint": ""})
    result = run_gates(run, make_task(), info, base)
    assert not result.ok and not result.tests_ok and "exit code 1" in result.output
    assert result.tests_run and "tests FAILED" in result.summary


def test_unnamed_failures_cannot_be_matched_to_the_baseline(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    info = make_info(commands={"test": JEST_ONE_FAILED, "lint": ""}, baseline_passed=1, baseline_failed=1,
                     baseline_failing={"old test"})
    result = run_gates(run, make_task(), info, base)
    assert not result.ok and "can't verify" in result.output


def test_new_dependency_reinstalls_and_keeps_the_lockfile(tmp_path):
    from v2.stations.gates import _unfrozen
    assert _unfrozen("pnpm install --frozen-lockfile && docker compose up -d --wait") == \
        "pnpm install && docker compose up -d --wait"
    assert _unfrozen("npm ci") == "npm install"


def test_package_json_change_reinstalls_and_lockfile_stays(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    write(repo, "package.json", '{"dependencies": {"left-pad": "1.3.0"}}')
    write(repo, "pnpm-lock.yaml", "lockfileVersion: 9\n")
    install = 'python -c "open(\'installed.flag\', \'w\').write(\'x\')"'
    info = make_info(commands={"install": install, "test": "python -m pytest -q", "lint": ""})
    result = run_gates(run, make_task(files_to_edit=["calc.py", "test_mul.py", "package.json"]), info, base)
    assert result.ok, result.output
    assert (repo / "installed.flag").is_file() and (repo / "pnpm-lock.yaml").is_file()
    assert "package.json changed → reinstalled (ok)" in decisions(repo)


def test_schema_change_reruns_the_database_steps(tmp_path):
    from v2.stations.gates import SCHEMA_PATH, _db_steps
    assert _db_steps("pnpm install --frozen-lockfile && docker compose up -d --wait && pnpm run db:reset") == \
        "docker compose up -d --wait && pnpm run db:reset"
    assert _db_steps("pnpm install") == "" and _db_steps("pnpm install && docker compose up -d --wait") == ""
    for path in ("apps/api/src/db/schema.ts", "apps/api/drizzle/0003_add.sql", "packages/db/migrations/x.ts"):
        assert SCHEMA_PATH.search(path), path
    assert not SCHEMA_PATH.search("apps/web/src/pages/Counter.tsx")


# ------------------------------------------------------------------ empty files are not work

def test_only_empty_new_files_are_no_real_change(tmp_path):
    """The real failure: placeholders the coder never filled were merged as a finished task."""
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "plan/solver.py", "")
    write(repo, "plan/__init__.py", "")
    result = run_gates(run, make_task(), make_info(tests_available=False), base)
    assert not result.ok and result.summary == "no real change"
    assert "plan/solver.py" in result.output


def test_a_new_empty_file_next_to_real_work_fails(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    write(repo, "helpers.py", " \n\n")
    result = run_gates(run, make_task(), make_info(), base)
    assert not result.ok and "helpers.py" in result.output and "empty" in result.output
    assert "empty files: helpers.py" in result.summary


def test_empty_marker_files_are_fine(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    for name in ("pkg/__init__.py", "data/.gitkeep", "pkg/py.typed"):
        write(repo, name, "")
    assert run_gates(run, make_task(), make_info(), base).ok


def test_emptying_an_existing_file_fails(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "README.md", "")
    write(repo, "calc.py", MUL_CODE)
    result = run_gates(run, make_task(no_test=True), make_info(), base)
    assert not result.ok and "README.md" in result.output


def test_deleting_a_file_is_a_real_change(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    (repo / "README.md").unlink()
    assert run_gates(run, make_task(no_test=True), make_info(), base).ok


def test_a_test_command_that_runs_nothing_is_not_tests_ok(tmp_path):
    run, repo, _ = make_run(tmp_path)
    base = head(repo)
    write(repo, "calc.py", MUL_CODE)
    write(repo, "test_mul.py", MUL_TEST)
    for command in ("", 'python -c "print(\'nothing to do\')"'):
        result = run_gates(run, make_task(), make_info(commands={"test": command, "lint": ""}), base)
        assert not result.tests_run and "tests NOT RUN" in result.summary, command
