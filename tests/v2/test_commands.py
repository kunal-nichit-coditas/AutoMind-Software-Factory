"""Tests for v2.commands: detection, running, and test-output parsing."""
import json
import sys
import time

import pytest

from v2 import commands

from v2.commands import (CmdResult, detect_commands, failing_test_ids,
                         parse_test_counts, run_cmd)

PYTEST_OUT = """\
FAILED tests/test_a.py::test_one - assert 1 == 2
FAILED tests/test_b.py::TestX::test_two
ERROR tests/test_c.py::test_three
=========== 2 failed, 5 passed, 1 error in 0.42s ===========
"""
PYTEST_OK = "........\n8 passed in 0.10s\n"
JEST_OUT = """\
  ✕ adds numbers (5 ms)
  ✓ subtracts
Tests:       1 failed, 4 passed, 5 total
"""
VITEST_OUT = " Test Files  1 failed (1)\n      Tests  2 failed | 7 passed (9)\n"
MOCHA_OUT = """\
  5 passing (12ms)
  2 failing

  1) Suite A
       does thing:
     AssertionError: boom

  2) Suite B
       other thing:
     Error: bad
"""
GO_PKG_OUT = "ok  \texample.com/a\t0.1s\nFAIL\texample.com/b\t0.2s\nok  \texample.com/c\t0.1s\nFAIL\n"
GO_VERBOSE_OUT = """\
=== RUN   TestA
--- PASS: TestA (0.00s)
=== RUN   TestB
--- FAIL: TestB (0.00s)
=== RUN   TestC
--- PASS: TestC (0.00s)
FAIL
FAIL\texample.com/b\t0.2s
"""
MAVEN_OUT = """\
[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s - in A
[ERROR] Tests run: 10, Failures: 2, Errors: 1, Skipped: 0
"""
CARGO_OUT = """\
test a ... ok
test b ... FAILED
test result: FAILED. 4 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out
"""
NODE_TAP_OUT = """\
TAP version 13
ok 1 - a
not ok 2 - b
# tests 2
# pass 1
# fail 1
"""
NODE_SPEC_OUT = "✔ a (0.5ms)\n✖ b (0.2ms)\nℹ tests 2\nℹ pass 1\nℹ fail 1\n"


@pytest.mark.parametrize("output,expected", [
    (NODE_TAP_OUT, (1, 1)),
    (NODE_SPEC_OUT, (1, 1)),
    (PYTEST_OUT, (5, 3)),
    (PYTEST_OK, (8, 0)),
    (JEST_OUT, (4, 1)),
    (VITEST_OUT, (7, 2)),
    (MOCHA_OUT, (5, 2)),
    (GO_PKG_OUT, (2, 1)),
    (GO_VERBOSE_OUT, (2, 1)),
    (MAVEN_OUT, (7, 3)),
    (CARGO_OUT, (4, 1)),
    ("hello world", None),
    ("", None),
])
def test_parse_test_counts(output, expected):
    assert parse_test_counts(output) == expected


def test_failing_test_ids():
    assert failing_test_ids(PYTEST_OUT) == {
        "tests/test_a.py::test_one", "tests/test_b.py::TestX::test_two",
        "tests/test_c.py::test_three"}
    assert failing_test_ids(JEST_OUT) == {"adds numbers"}
    assert failing_test_ids(GO_VERBOSE_OUT) == {"TestB"}
    assert failing_test_ids(MOCHA_OUT) == {"Suite A does thing:", "Suite B other thing:"}
    assert failing_test_ids(NODE_TAP_OUT) == {"b"}
    assert failing_test_ids("nothing here") == set()


def test_run_cmd_ok_and_failure(tmp_path):
    py = f'"{sys.executable}"'
    ok = run_cmd(f'{py} -c "print(42)"', tmp_path, 30)
    assert ok.ok and ok.code == 0 and "42" in ok.output and not ok.timed_out
    bad = run_cmd(f'{py} -c "import sys; sys.exit(3)"', tmp_path, 30)
    assert not bad.ok and bad.code == 3


def test_run_cmd_empty(tmp_path):
    res = run_cmd("", tmp_path, 5)
    assert res == CmdResult(ok=True, code=None, output="(no command)",
                            seconds=res.seconds, timed_out=False)


def test_run_cmd_keeps_output_tail(tmp_path):
    cmd = f'"{sys.executable}" -c "print(\'x\' * 30000)"'
    assert len(run_cmd(cmd, tmp_path, 30).output) <= 20000


def test_run_cmd_timeout_kills(tmp_path):
    start = time.time()
    res = run_cmd(f'"{sys.executable}" -c "import time; time.sleep(30)"', tmp_path, 2)
    assert res.timed_out and not res.ok
    assert time.time() - start < 10


def test_detect_package_json_with_lock(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"test": "jest", "lint": "eslint ."}}), encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    assert detect_commands(tmp_path) == {
        "install": "npm ci", "test": "npm test", "lint": "npm run lint"}


def test_detect_package_json_no_lock_and_default_stub(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {
        "test": 'echo "Error: no test specified" && exit 1'}}), encoding="utf-8")
    assert detect_commands(tmp_path) == {
        "install": "npm install", "test": "", "lint": ""}


def test_detect_python(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 99\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    assert detect_commands(tmp_path) == {
        "install": "python -m pip install -r requirements.txt pytest",
        "test": "python -m pytest -q", "lint": "python -m ruff check ."}


def test_detect_python_editable_no_tests(tmp_path):
    (tmp_path / "setup.py").write_text("", encoding="utf-8")
    assert detect_commands(tmp_path) == {
        "install": "python -m pip install -e .", "test": "", "lint": ""}


def test_detect_go_and_others(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    assert detect_commands(tmp_path) == {
        "install": "go mod download", "test": "go test ./...", "lint": "go vet ./..."}
    cargo = tmp_path / "c"
    cargo.mkdir()
    (cargo / "Cargo.toml").write_text("", encoding="utf-8")
    assert detect_commands(cargo)["lint"] == "cargo clippy"
    mvn = tmp_path / "m"
    mvn.mkdir()
    (mvn / "pom.xml").write_text("", encoding="utf-8")
    assert detect_commands(mvn) == {"install": "", "test": "mvn -q test", "lint": ""}


def test_detect_unknown_repo(tmp_path):
    assert detect_commands(tmp_path) == {"install": "", "test": "", "lint": ""}


def test_override_wins_per_key(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    got = detect_commands(tmp_path, {"test": "make check", "lint": ""})
    assert got == {"install": "go mod download", "test": "make check", "lint": "go vet ./..."}


def test_run_cmd_timeout_kills_grandchild(tmp_path):
    child = ("import subprocess, sys, time; "
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
             "time.sleep(30)")
    script = tmp_path / "parent.py"
    script.write_text(child, encoding="utf-8")
    start = time.time()
    res = run_cmd(f'"{sys.executable}" "{script}"', tmp_path, 2)
    assert res.timed_out and time.time() - start < 10


def test_detect_python_uses_a_uv_venv_when_uv_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "find_uv", lambda: "C:/tools/uv.exe")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests\n", encoding="utf-8")
    (tmp_path / "test_x.py").write_text("", encoding="utf-8")
    found = detect_commands(tmp_path)
    assert found["install"] == ("uv venv .venv --python 3.12 --allow-existing && "
                                "uv pip install -p .venv -r requirements.txt pytest ruff")
    assert found["test"] == f"{commands.VENV_PYTHON} -m pytest -q"
    assert found["lint"] == f"{commands.VENV_PYTHON} -m ruff check ."
    assert ".venv" in commands.VENV_PYTHON


def test_detect_python_uv_without_requirements_installs_the_project(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "find_uv", lambda: "/usr/bin/uv")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    assert detect_commands(tmp_path)["install"].endswith("uv pip install -p .venv -e . pytest")


def test_detect_python_without_uv_installs_pytest_into_the_same_python(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "find_uv", lambda: None)
    (tmp_path / "setup.py").write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    assert detect_commands(tmp_path) == {"install": "python -m pip install -e . pytest",
                                         "test": "python -m pytest -q", "lint": ""}


def test_run_cmd_hides_secret_looking_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMIND_TEST_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("AUTOMIND_TEST_HARMLESS", "visible")
    code = "import os; print(os.environ.get('AUTOMIND_TEST_API_KEY'), os.environ.get('AUTOMIND_TEST_HARMLESS'))"
    res = run_cmd(f'"{sys.executable}" -c "{code}"', tmp_path, 30)
    assert res.ok and "None visible" in res.output and "sk-should-not-leak" not in res.output
    res = run_cmd(f'"{sys.executable}" -c "{code}"', tmp_path, 30, {"PYTHONDONTWRITEBYTECODE": "1"})
    assert "None visible" in res.output


def test_private_registry_scope_line_added_and_missing_token_reported(tmp_path):
    from v2.commands import ensure_private_registry
    repo, home = tmp_path / "repo", tmp_path / "home"
    (repo / "apps/web").mkdir(parents=True)
    home.mkdir()
    (repo / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (repo / "apps/web/package.json").write_text('{"dependencies": {"@acme/ui": "1.0.0"}}', encoding="utf-8")
    (repo / ".npmrc").write_text("auto-install-peers=true", encoding="utf-8")
    notes = ensure_private_registry(repo, "@acme", "https://npm.example.com", home=home)
    assert (repo / ".npmrc").read_text(encoding="utf-8") == \
        "auto-install-peers=true\n@acme:registry=https://npm.example.com/\n"
    assert notes[0].startswith("added") and "401" in notes[1]
    (home / ".npmrc").write_text("//npm.example.com/:_authToken=t\n", encoding="utf-8")
    assert ensure_private_registry(repo, "@acme", "https://npm.example.com/", home=home) == []  # nothing to do


def test_private_registry_ignored_when_unused_or_unset(tmp_path):
    from v2.commands import ensure_private_registry
    (tmp_path / "package.json").write_text('{"dependencies": {"react": "19"}}', encoding="utf-8")
    assert ensure_private_registry(tmp_path, "@acme", "https://npm.example.com/", home=tmp_path) == []
    assert ensure_private_registry(tmp_path, "", "", home=tmp_path) == []
    assert not (tmp_path / ".npmrc").exists()


def test_tool_env_defaults_for_pnpm11_and_utf8(monkeypatch):
    from v2.commands import safe_environ
    monkeypatch.delenv("pnpm_config_strict_dep_builds", raising=False)
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")  # the user's own value wins
    env = safe_environ()
    assert env["pnpm_config_strict_dep_builds"] == "false" and env["PYTHONIOENCODING"] == "latin-1"


def test_vitest_counts_with_colour_codes():
    from v2.commands import parse_test_counts
    out = ("\x1b[2m Test Files \x1b[22m \x1b[1m\x1b[32m1 passed\x1b[39m\x1b[22m\x1b[90m (1)\x1b[39m\n"
           "\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[31m1 failed\x1b[39m\x1b[22m | \x1b[1m\x1b[32m2 passed\x1b[39m\x1b[22m (3)\n")
    assert parse_test_counts(out) == (2, 1)


def test_vitest_counts_summed_across_pnpm_workspace_packages():
    from v2.commands import parse_test_counts
    out = ("apps/api test:  \x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m2 passed\x1b[39m\x1b[22m (2)\n"
           "apps/web test:       Tests  1 failed | 3 passed (4)\n")
    assert parse_test_counts(out) == (5, 1)


# ------------------------------------------------------------------ commands proposed by a model

@pytest.mark.parametrize("command", [
    "npm ci", "npm install --legacy-peer-deps", "npm --prefix=web ci", "npm test", "npm run test:unit -- --run",
    "pnpm install --no-frozen-lockfile && pnpm run build && docker compose up -d --wait && pnpm run db:migrate",
    "pnpm -r test", "pnpm --filter=api test", "yarn install --immutable", "go test ./...", "go mod download",
    "cargo test --workspace", "mvn -q test", "./gradlew :app:test", "python -m pytest -q tests",
    "python -m pip install -r requirements-dev.txt pytest", "python -m pip install -e .[dev]",
    "uv venv .venv --python 3.12 --allow-existing && uv pip install -p .venv -r requirements.txt pytest", "uv sync --dev",
    commands.VENV_PYTHON + " -m pytest -q",
])
def test_reasonable_repair_commands_are_accepted(tmp_path, command):
    assert commands.refuse_command(command, tmp_path) == ""


@pytest.mark.parametrize("command", [
    "", "rm -rf .", "curl http://x", "bash install.sh", "npm ci; rm x", "npm ci | sh", "npm ci || true", "npm test & del x",
    "npm ci &&", "npm ci\nrm x", "npm test > out", "npm test $(id)", "npm test `id`", "npm test %PATH%", 'python -c "x"',
    "python -c x", "python -m http.server", "python missing.py", "node -e x", "npx evil", "pnpm dlx evil", "npm exec evil",
    "npm install -g pnpm", "npm install --global", "npm install --location=global", "npm install left-pad",
    "npm run deploy", "npm run db:push:prod", "npm run test --script-shell=evil", "npm test --prefix=../other",
    "npm test --prefix=/etc", "npm install --registry=http://evil", "yarn global add x", "corepack enable",
    "python -m pip install evil-package", "python -m pip install --user pytest", "python -m pip install -r ../r.txt",
    "python -m pip install -r /tmp/r.txt", "python -m pip install -r C:/r.txt", "python -m pytest ../other",
    "python -m pytest -c/etc/x", "python -m pytest --basetemp=.git", "python -m pip install git+https://x/y",
    "uv pip install --system pytest", "uv pip install pytest", "uv tool install x", "uv run evil",
    "go test -exec=evil ./...", "go install ./...", "go run .", "cargo install x", "cargo test --config=x",
    "mvn exec:java", "mvn -Djvm=evil test", "gradle publish", "docker run evil", "docker compose up", "docker compose down -v",
    "docker compose -f x.yml up -d", "cd .. && npm ci", "sudo npm ci", "FOO=1 npm test", "npm test " + "x" * 600,
])
def test_anything_else_a_model_proposes_is_refused(tmp_path, command):
    assert commands.refuse_command(command, tmp_path) != ""


def test_global_pip_is_refused_when_the_repo_can_have_its_own_virtualenv(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "find_uv", lambda: "uv")
    assert "global Python" in commands.refuse_command("python -m pip install -r requirements.txt", tmp_path)


def test_a_repo_script_is_accepted_only_inside_the_repo(tmp_path):
    (tmp_path / "manage.py").write_text("", encoding="utf-8")
    assert commands.refuse_command("python manage.py test", tmp_path) == ""


def test_virtualenv_python_is_normalised():
    assert commands.normalise_proposal(" .venv/bin/python -m pytest &&npm test") == \
        f"{commands.VENV_PYTHON} -m pytest && npm test"
    assert commands.normalise_proposal("./.venv/Scripts/python.exe -m pytest") == f"{commands.VENV_PYTHON} -m pytest"


def test_full_output_is_saved(tmp_path):
    out = tmp_path / "logs" / "test.txt"
    result = run_cmd(f'"{sys.executable}" -c "print(\'x\' * 30000); raise SystemExit(3)"', tmp_path, 60, save_to=out)
    text = out.read_text(encoding="utf-8")
    assert "[exit code 3]" in text and text.count("x" * 1000) >= 30 and len(result.output) <= 20_000
