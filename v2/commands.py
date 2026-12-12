"""Detect a repo's install/test/lint commands, run them safely, parse test output.

The target repo is unknown (any language), so everything here is defensive:
unrecognised output gives None / empty results, never an exception.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

OUTPUT_LIMIT = 20_000
NPM_STUB = "no test specified"  # the default `npm init` test script
SECRET_WORDS = ("KEY", "TOKEN", "SECRET")  # environment variables named like this never reach target commands


@dataclass
class CmdResult:
    ok: bool
    code: int | None
    output: str
    seconds: float
    timed_out: bool


# ---------------------------------------------------------------- running

def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the shell and everything it started."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # process may already be gone
        proc.kill()


def _execute(popen_args, shell: bool, cwd: Path, timeout: int, env: dict | None) -> CmdResult:
    """Start the process, wait with a timeout, kill the whole tree on timeout."""
    start = time.time()
    try:
        proc = subprocess.Popen(
            popen_args, shell=shell, cwd=str(cwd), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=(sys.platform != "win32"))
    except OSError as exc:
        return CmdResult(False, None, f"could not start command: {exc}", 0.0, False)
    timed_out = False
    try:
        raw, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            raw, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            raw = b""
    text = (raw or b"").decode("utf-8", errors="replace")[-OUTPUT_LIMIT:]
    code = None if timed_out else proc.returncode
    return CmdResult(ok=(code == 0), code=code, output=text,
                     seconds=round(time.time() - start, 2), timed_out=timed_out)


# Defaults for every target command and the coder (the user's own environment wins):
# pnpm 11 fails install (and every `pnpm run`, which re-checks deps) on ignored build scripts such as esbuild's;
# Aider's console output crashes on a cp1252 Windows console without UTF-8.
TOOL_ENV = {"pnpm_config_strict_dep_builds": "false", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def safe_environ() -> dict[str, str]:
    """Our environment without anything secret-looking (API keys, tokens): the target's code is not ours."""
    return {**TOOL_ENV, **{k: v for k, v in os.environ.items() if not any(w in k.upper() for w in SECRET_WORDS)}}


def run_cmd(cmd: str, cwd: Path, timeout: int, env: dict | None = None) -> CmdResult:
    """Run a target-repo shell command (install/test/lint) without our secrets in its environment;
    combined output (last 20 000 chars); kill the tree on timeout."""
    if not cmd.strip():
        return CmdResult(True, None, "(no command)", 0.0, False)
    return _execute(cmd, True, cwd, timeout, {**safe_environ(), **(env or {})})


def run_args(args: list[str], cwd: Path, timeout: int, env: dict) -> CmdResult:
    """Run a program from a list (no shell) with exactly `env` as its environment."""
    return _execute(args, False, cwd, timeout, env)


# -------------------------------------------------------------- detection

def find_uv() -> str | None:
    """Path of the `uv` tool, or None (tests replace this)."""
    return shutil.which("uv")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


COMPOSE_FILES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
DB_SCRIPTS = ("db:reset", "db:setup", "db:migrate", "db:seed")          # the first one found prepares the database
CHECK_SCRIPTS = (("lint",), ("typecheck", "type-check", "check-types", "types", "tsc"), ("build",))


def _detect_node(repo: Path) -> dict:
    """npm / pnpm / yarn commands. With a Docker Compose file the database is started (and prepared with the
    first db:* script) as part of install, because API tests need it. Lint, typecheck and build are one gate."""
    try:
        package = json.loads(_read(repo / "package.json"))
        scripts = package.get("scripts") or {}
        manager = str(package.get("packageManager") or "")
    except (ValueError, AttributeError):
        scripts, manager = {}, ""
    if not isinstance(scripts, dict):
        scripts = {}
    if (repo / "pnpm-lock.yaml").exists() or manager.startswith("pnpm"):
        tool, install = "pnpm", "pnpm install --frozen-lockfile" if (repo / "pnpm-lock.yaml").exists() else "pnpm install"
    elif (repo / "yarn.lock").exists() or manager.startswith("yarn"):
        tool, install = "yarn", "yarn install"
    else:
        tool, install = "npm", "npm ci" if (repo / "package-lock.json").exists() else "npm install"
    steps = [install]
    if any((repo / name).exists() for name in COMPOSE_FILES):
        steps.append("docker compose up -d --wait")
        db_script = next((name for name in DB_SCRIPTS if name in scripts), "")
        if db_script:
            steps.append(f"{tool} run {db_script}")
    test = scripts.get("test", "")
    if not isinstance(test, str):
        test = ""
    has_test = bool(test) and NPM_STUB not in test
    checks = []
    for names in CHECK_SCRIPTS:
        found = next((name for name in names if name in scripts), "")
        if found:
            checks.append(f"{tool} run {found}")
    return {
        "install": " && ".join(steps),
        "test": f"{tool} test" if has_test else "",
        "lint": " && ".join(checks),
    }


def _uses_scope(repo: Path, scope: str) -> bool:
    """Does any package.json (root or up to two workspace levels, not node_modules) depend on `scope/...`?"""
    for pattern in ("package.json", "*/package.json", "*/*/package.json"):
        for path in repo.glob(pattern):
            if "node_modules" not in path.parts and f'"{scope}/' in _read(path):
                return True
    return False


def ensure_private_registry(repo: Path, scope: str, registry: str, home: Path | None = None) -> list[str]:
    """Private npm packages (agents.md of the registry): the scope line goes into the project's `.npmrc`
    (committed); the personal token lives only in ~/.npmrc (or NPM_<...>_TOKEN for Yarn 2+/Bun), never here.

    Returns what was done or is missing, for the run log. Never raises.
    """
    try:
        scope, registry = scope.strip(), registry.strip()
        if not scope or not registry or not _uses_scope(repo, scope):
            return []
        registry = registry if registry.endswith("/") else registry + "/"
        notes = []
        npmrc = repo / ".npmrc"
        text = _read(npmrc) if npmrc.is_file() else ""
        if f"{scope}:registry=" not in text:
            line = f"{scope}:registry={registry}"
            npmrc.write_text((text if not text or text.endswith("\n") else text + "\n") + line + "\n", encoding="utf-8")
            notes.append(f"added `{line}` to the project's .npmrc")
        host = registry.split("://", 1)[-1]
        home_rc = (home or Path.home()) / ".npmrc"
        has_token = home_rc.is_file() and f"//{host}:_authToken=" in _read(home_rc)
        if not has_token:
            notes.append(f"no token for {host} in ~/.npmrc → {scope} packages will fail to install (401); "
                         "log in on the registry's setup page and add the token line to ~/.npmrc")
        return notes
    except OSError as error:
        return [f"could not set up the private npm registry ({error})"]


VENV_PYTHON = r".venv\Scripts\python.exe" if sys.platform == "win32" else ".venv/bin/python"


def _detect_python(repo: Path) -> dict:
    """pytest/ruff/flake8 commands. With `uv` on PATH everything runs in the repo's own `.venv` (Python 3.12),
    so the target's dependencies never mix with the factory's; otherwise the `python` on PATH is used."""
    requirements = sorted(repo.glob("requirements*.txt"))
    if (repo / "requirements.txt").exists():
        packages = "-r requirements.txt"
    elif (repo / "pyproject.toml").exists() or (repo / "setup.py").exists():
        packages = "-e ."
    else:
        packages = f"-r {requirements[0].name}"
    has_tests = ((repo / "tests").is_dir() or (repo / "test").is_dir()
                 or any(repo.glob("test_*.py")))
    pyproject = _read(repo / "pyproject.toml")
    if "[tool.ruff" in pyproject or (repo / "ruff.toml").exists() or (repo / ".ruff.toml").exists():
        linter = "ruff"
    elif (repo / ".flake8").exists() or any(
            "[flake8]" in _read(repo / name) for name in ("setup.cfg", "tox.ini")):
        linter = "flake8"
    else:
        linter = ""
    tools = " ".join(t for t in ("pytest" if has_tests else "", linter) if t)
    if find_uv():
        python = VENV_PYTHON
        install = f"uv venv .venv --python 3.12 --allow-existing && uv pip install -p .venv {packages} {tools}".strip()
    else:
        python = "python"
        install = f"python -m pip install {packages} {'pytest' if has_tests else ''}".strip()
    lint = {"ruff": f"{python} -m ruff check .", "flake8": f"{python} -m flake8", "": ""}[linter]
    return {"install": install, "test": f"{python} -m pytest -q" if has_tests else "", "lint": lint}


def _detect_gradle(repo: Path) -> dict:
    if sys.platform == "win32" and (repo / "gradlew.bat").exists():
        test = "gradlew.bat test"
    elif (repo / "gradlew").exists():
        test = "./gradlew test"
    else:
        test = "gradle test"
    return {"install": "", "test": test, "lint": ""}


def detect_commands(repo: Path, overrides: dict | None = None) -> dict[str, str]:
    """Return {install, test, lint} for the repo; non-empty overrides win per key."""
    repo = Path(repo)
    if (repo / "package.json").exists():
        found = _detect_node(repo)
    elif (any((repo / n).exists() for n in ("pyproject.toml", "setup.py"))
          or list(repo.glob("requirements*.txt"))):
        found = _detect_python(repo)
    elif (repo / "go.mod").exists():
        found = {"install": "go mod download", "test": "go test ./...", "lint": "go vet ./..."}
    elif (repo / "pom.xml").exists():
        found = {"install": "", "test": "mvn -q test", "lint": ""}
    elif list(repo.glob("build.gradle*")):
        found = _detect_gradle(repo)
    elif (repo / "Cargo.toml").exists():
        found = {"install": "", "test": "cargo test", "lint": "cargo clippy"}
    else:
        found = {"install": "", "test": "", "lint": ""}
    for key, value in (overrides or {}).items():
        if value and key in found:
            found[key] = value
    return found


# ---------------------------------------------------------------- parsing

def _count(pattern: str, text: str) -> int:
    return sum(int(n) for n in re.findall(pattern, text))


def _parse_cargo(output: str):
    # cargo: "test result: ok. 4 passed; 1 failed; ..." (one line per test binary: sum them)
    lines = re.findall(r"^test result: .*$", output, re.M)
    if not lines:
        return None
    text = "\n".join(lines)
    return _count(r"(\d+) passed", text), _count(r"(\d+) failed", text)


def _parse_maven(output: str):
    # maven surefire: "Tests run: X, Failures: Y, Errors: Z, Skipped: W" (last line is the total)
    found = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)(?:, Skipped: (\d+))?"
                       r"(?!.*Time elapsed)", output)
    if not found:
        return None
    run, failures, errors, skipped = (int(n or 0) for n in found[-1])
    return max(run - failures - errors - skipped, 0), failures + errors


def _parse_jest_vitest(output: str):
    # jest: "Tests:  1 failed, 4 passed, 5 total"; vitest: "Tests  2 failed | 7 passed (9)"
    # pnpm -r / workspaces prefix each line ("apps/api test:   Tests  2 passed (2)") and print one per package: sum
    lines = re.findall(r"^(?:[\w@./-]+ test:)?[ \t]*Tests:?[ \t]+(.*(?:passed|failed).*)$", output, re.M)
    if not lines:
        return None
    return sum(_count(r"(\d+) passed", line) for line in lines), sum(_count(r"(\d+) failed", line) for line in lines)


def _parse_pytest(output: str):
    # pytest: "=== 2 failed, 5 passed, 1 error in 0.42s ===" (last summary line)
    lines = re.findall(r"^.*\b(?:passed|failed|errors?)\b.* in [\d.]+s.*$", output, re.M)
    if not lines:
        return None
    return (_count(r"(\d+) passed", lines[-1]),
            _count(r"(\d+) (?:failed|errors?)\b", lines[-1]))


def _parse_mocha(output: str):
    # mocha: "  5 passing (12ms)" / "  2 failing"
    passing = re.findall(r"^[ \t]*(\d+) passing\b", output, re.M)
    failing = re.findall(r"^[ \t]*(\d+) failing\b", output, re.M)
    if not passing and not failing:
        return None
    return int(passing[-1]) if passing else 0, int(failing[-1]) if failing else 0


def _parse_node_test(output: str):
    # node --test: TAP "# pass 1" / "# fail 1", spec reporter "ℹ pass 1" / "ℹ fail 1"
    passed = re.findall(r"^(?:#|ℹ) pass (\d+)", output, re.M)
    failed = re.findall(r"^(?:#|ℹ) fail (\d+)", output, re.M)
    if not passed and not failed:
        return None
    return int(passed[-1]) if passed else 0, int(failed[-1]) if failed else 0


def _parse_go(output: str):
    # go test -v: count "--- PASS"/"--- FAIL" lines; otherwise "ok pkg" / "FAIL pkg" lines
    passed = len(re.findall(r"^[ \t]*--- PASS", output, re.M))
    failed = len(re.findall(r"^[ \t]*--- FAIL", output, re.M))
    if passed or failed:
        return passed, failed
    passed = len(re.findall(r"^ok {0,2}\t\S+", output, re.M))
    failed = len(re.findall(r"^FAIL\t\S+", output, re.M))
    return (passed, failed) if passed or failed else None


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # colour codes (vitest colours even when piped)


def parse_test_counts(output: str) -> tuple[int, int] | None:
    """Return (passed, failed) from a known runner's output, else None."""
    output = ANSI.sub("", output or "")
    for parser in (_parse_cargo, _parse_maven, _parse_jest_vitest,
                   _parse_pytest, _parse_mocha, _parse_node_test, _parse_go):
        try:
            result = parser(output or "")
        except (ValueError, TypeError):
            result = None
        if result is not None:
            return result
    return None


def failing_test_ids(output: str) -> set[str]:
    """Best-effort set of failing test names (pytest, jest, go, mocha)."""
    output = ANSI.sub("", output or "")
    ids = set()
    # pytest: "FAILED path::test - message" / "ERROR path::test"
    ids.update(re.findall(r"^(?:FAILED|ERROR) (\S+::\S+)", output, re.M))
    # jest: "✕ name (5 ms)"
    for name in re.findall(r"^[ \t]*[✕×✗] (.+?)(?: \(\d+ ?ms\))?[ \t]*$", output, re.M):
        ids.add(name)
    # go: "--- FAIL: TestName (0.00s)"
    ids.update(re.findall(r"^[ \t]*--- FAIL: (\S+)", output, re.M))
    # node --test (TAP): "not ok 2 - name"
    ids.update(m.strip() for m in re.findall(r"^[ \t]*not ok \d+ - (.+?)(?: # .*)?$", output, re.M))
    # mocha: numbered entries after the "N failing" line; title may wrap onto the next line
    marker = re.search(r"^[ \t]*\d+ failing\b", output, re.M)
    if marker:
        lines = output[marker.end():].splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^[ \t]*\d+\) (.+)$", line)
            if m:
                name = m.group(1).strip()
                if i + 1 < len(lines) and lines[i + 1].strip().endswith(":"):
                    name += " " + lines[i + 1].strip()
                ids.add(name)
    return ids
