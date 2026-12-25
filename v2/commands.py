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
SAVED_OUTPUT_LIMIT = 1_000_000  # characters kept when a command's output is saved to a file (it is committed)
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


def _execute(popen_args, shell: bool, cwd: Path, timeout: int, env: dict | None,
             save_to: Path | None = None) -> CmdResult:
    """Start the process, wait with a timeout, kill the whole tree on timeout; `save_to` gets the full output."""
    start = time.time()
    try:
        proc = subprocess.Popen(
            popen_args, shell=shell, cwd=str(cwd), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=(sys.platform != "win32"))
    except OSError as exc:
        _save_output(save_to, popen_args, f"could not start: {exc}", "")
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
    text = (raw or b"").decode("utf-8", errors="replace")
    code = None if timed_out else proc.returncode
    _save_output(save_to, popen_args, "timed out" if timed_out else f"exit code {code}", text)
    return CmdResult(ok=(code == 0), code=code, output=text[-OUTPUT_LIMIT:],
                     seconds=round(time.time() - start, 2), timed_out=timed_out)


def _save_output(path: Path | None, command, outcome: str, output: str) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    text = ANSI.sub("", output.replace("\r\n", "\n"))[-SAVED_OUTPUT_LIMIT:]
    path.write_text(f"$ {command}\n[{outcome}]\n\n{text}", encoding="utf-8", newline="\n")


# Defaults for every target command and the coder (the user's own environment wins):
# pnpm 11 fails install (and every `pnpm run`, which re-checks deps) on ignored build scripts such as esbuild's;
# Aider's console output crashes on a cp1252 Windows console without UTF-8.
TOOL_ENV = {"pnpm_config_strict_dep_builds": "false", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def safe_environ() -> dict[str, str]:
    """Our environment without anything secret-looking (API keys, tokens): the target's code is not ours."""
    return {**TOOL_ENV, **{k: v for k, v in os.environ.items() if not any(w in k.upper() for w in SECRET_WORDS)}}


def run_cmd(cmd: str, cwd: Path, timeout: int, env: dict | None = None, save_to: Path | None = None) -> CmdResult:
    """Run a target-repo shell command (install/test/lint) without our secrets in its environment;
    combined output (last 20 000 chars, all of it in the file `save_to`); kill the tree on timeout."""
    if not cmd.strip():
        return CmdResult(True, None, "(no command)", 0.0, False)
    return _execute(cmd, True, cwd, timeout, {**safe_environ(), **(env or {})}, save_to)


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


# ------------------------------------------- commands proposed by a model
#
# A repaired install/test command is model output that we execute, so everything here is an allowlist: known
# tools, known subcommands and known options. Anything else is refused, with a reason the model can act on.

SAFE_ARGUMENTS = re.compile(r"[\w@./:=,+\-\[\] ]*", re.ASCII)  # no quotes, globs, `;|&<>$%^`, backslashes or newlines
MAX_COMMAND_CHARS = 500
NODE_INSTALL = ("install", "ci")
NODE_FLAGS = {"--frozen-lockfile", "--no-frozen-lockfile", "--immutable", "--no-immutable", "--legacy-peer-deps",
              "--force", "--ignore-scripts", "--no-audit", "--no-fund", "--include=dev", "--prod=false",
              "--production=false", "--shamefully-hoist", "--if-present", "--silent", "-r", "--recursive",
              "--workspaces", "--workspace=", "--filter=", "--prefix="}
# the repo's own scripts a repair may run (never deploy, release, publish, ...)
NODE_SCRIPT = re.compile(r"(pre|post)?(test|unit|build|compile|generate|codegen|prisma|db|migrate|seed|setup)"
                         r"([:._-][\w:.-]+)?")
OUTWARD = re.compile(r"deploy|publish|release|prod|remote|push", re.I)
PIP_FLAGS = {"-r", "-e", "-q", "-U", "--upgrade", "--no-deps", "--no-cache-dir", "--requirement", "--editable"}
PIP_PACKAGES = {"pip", "setuptools", "wheel", "pytest", "pytest-asyncio", "pytest-cov", "pytest-django",
                "pytest-mock", "pytest-xdist", "ruff", "flake8"}  # anything else belongs in the repo's manifest
BUILD_FLAGS = {"-q", "-B", "-U", "-v", "--quiet", "--batch-mode", "--no-daemon", "--stacktrace", "--info",
               "--continue", "--offline"}
GO_FLAGS = {"-v", "-short", "-race", "-cover", "-count=", "-timeout=", "-tags=", "-p="}
CARGO_FLAGS = {"-q", "--quiet", "--all", "--workspace", "--all-features", "--all-targets", "--no-fail-fast",
               "--release", "--locked", "--lib"}
COMPOSE_FLAGS = {"-d", "--detach", "--wait", "--build", "--quiet-pull"}
VENV_ALIAS = re.compile(r"(\./)?\.venv[\\/]+(Scripts|bin)[\\/]+python(\.exe)?(?= |$)")


def normalise_proposal(command: str) -> str:
    """The repo's virtualenv python, however the model wrote it, in this platform's form."""
    return " && ".join(VENV_ALIAS.sub(lambda _: VENV_PYTHON, part.strip(), count=1) for part in command.split("&&"))


def refuse_command(command: str, repo: Path) -> str:
    """Why a command proposed by a model must not run in `repo`; "" when it is acceptable."""
    if len(command) > MAX_COMMAND_CHARS or not command.isprintable():
        return "too long or not a single line"
    for part in command.split("&&"):
        tool, _, rest = part.strip().partition(" ")
        if not SAFE_ARGUMENTS.fullmatch(rest):
            return "quotes and shell metacharacters other than && are not allowed"
        args = rest.split()
        outside = next((a for a in args if _leaves_repo(a, Path(repo))), None)
        if outside:
            return f"'{outside}' is a URL or a path outside the repo"
        check = _TOOL_CHECKS.get(tool)
        if check is None:
            return f"'{tool}' is not an allowed tool"
        reason = check(tool, args, Path(repo))
        if reason:
            return f"`{part.strip()}`: {reason}"
    return ""


def _leaves_repo(arg: str, repo: Path) -> bool:
    """A URL, an absolute path, a `..`, a link that points outside, or git's own folder; option values
    (`--x=path`, `-xpath`) too."""
    if "://" in arg:
        return True
    values = [arg.split("=", 1)[-1]]
    if arg.startswith("-") and not arg.startswith("--"):
        values.append(arg[2:])
    return any(v.startswith("/") or re.match(r"[A-Za-z]:", v) or {"..", ".git"} & set(v.split("/"))
               or not (repo / v).resolve().is_relative_to(repo.resolve()) for v in values)


def _words(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def _bad_flag(args: list[str], allowed: set[str]) -> str:
    """The first option that is not in `allowed` (`--x=` there means any value), as a refusal; else ""."""
    for arg in args:
        if arg.startswith("-") and arg not in allowed and f"{arg.split('=', 1)[0]}=" not in allowed:
            return f"option {arg} is not allowed"
        if "=" in arg and arg not in allowed and f"{arg.split('=', 1)[0]}=" not in allowed:
            return f"'{arg}' is not allowed"
    return ""


def _check_node(tool: str, args: list[str], repo: Path) -> str:
    words = _words(args)
    verb = words[0] if words else ""
    if verb in NODE_INSTALL:
        extra = words[1:]
        return f"only the packages in the manifest may be installed, not {extra[0]}" if extra else \
            _bad_flag(args, NODE_FLAGS)
    if verb == "run":
        script = words[1] if len(words) > 1 else ""
        if not NODE_SCRIPT.fullmatch(script) or OUTWARD.search(script):
            return f"script '{script}' is not a test, build or database script"
    elif verb != "test":
        return f"'{tool} {verb}' is not allowed"
    own = args[:args.index("--")] if "--" in args else args  # what follows `--` goes to the repo's own script
    return _bad_flag(own, NODE_FLAGS)


def _check_pip(args: list[str]) -> str:
    """The arguments of `pip install`: the repo itself, its requirements files and the usual test tools."""
    previous = ""
    for arg in args:
        if not arg.startswith("-"):
            local = previous in ("-r", "--requirement", "-e", "--editable") or re.fullmatch(r"\.(\[[\w,.-]+\])?", arg)
            if not local and arg not in PIP_PACKAGES:
                return f"package {arg} is not in the repo's manifest or a known test tool"
        previous = arg
    return _bad_flag(args, PIP_FLAGS)


def _check_python(tool: str, args: list[str], repo: Path) -> str:
    if args[:2] in (["-m", "pytest"], ["-m", "unittest"]):
        return ""
    if args[:3] == ["-m", "pip", "install"]:
        if tool != VENV_PYTHON and find_uv():
            return "this would install into the global Python: use `uv pip install -p .venv`"
        return _check_pip(args[3:])
    if args and args[0].endswith(".py") and (repo / args[0]).is_file():  # e.g. `python manage.py test`
        return ""
    return "only -m pytest, -m unittest, -m pip install or a script of the repo"


def _check_uv(tool: str, args: list[str], repo: Path) -> str:
    if args[:2] == ["venv", ".venv"]:
        rest = args[2:]
        if rest[:1] == ["--python"]:
            rest = rest[2:] if re.fullmatch(r"3\.\d+", " ".join(rest[1:2])) else ["--python"]
        return "" if rest in ([], ["--allow-existing"]) else "only `uv venv .venv --python 3.x --allow-existing`"
    if args[:4] == ["pip", "install", "-p", ".venv"]:
        return _check_pip(args[4:])
    if args[:1] == ["sync"]:
        return "unexpected argument" if _words(args[1:]) else \
            _bad_flag(args[1:], {"--all-extras", "--all-groups", "--dev", "--frozen", "--extra=", "--group="})
    return "only `uv venv .venv`, `uv pip install -p .venv` or `uv sync`"


def _check_build(tool: str, args: list[str], repo: Path) -> str:
    words = _words(args)
    if not words or not all(re.fullmatch(r"(:?[\w-]+:)*(clean|test|check|build|compile|verify)", w) for w in words):
        return "only the clean, compile, test, check, build and verify goals"
    return _bad_flag(args, BUILD_FLAGS)


def _check_go(tool: str, args: list[str], repo: Path) -> str:
    if args in (["mod", "download"], ["mod", "tidy"]):
        return ""
    if args[:1] not in (["test"], ["build"], ["vet"]):
        return "only go mod download, go test, go build and go vet"
    return _bad_flag(args, GO_FLAGS)


def _check_cargo(tool: str, args: list[str], repo: Path) -> str:
    if _words(args)[:1] not in (["test"], ["build"], ["fetch"]):
        return "only cargo test, build and fetch"
    return _bad_flag(args, CARGO_FLAGS)


def _check_docker(tool: str, args: list[str], repo: Path) -> str:
    if args[:2] != ["compose", "up"] or not {"-d", "--detach"} & set(args):
        return "only `docker compose up -d`"
    return _bad_flag(args, COMPOSE_FLAGS)


_TOOL_CHECKS = {
    **dict.fromkeys(("npm", "pnpm", "yarn"), _check_node),
    **dict.fromkeys(("python", VENV_PYTHON), _check_python),
    "uv": _check_uv,
    **dict.fromkeys(("mvn", "gradle", "gradlew.bat", "./gradlew"), _check_build),
    "go": _check_go,
    "cargo": _check_cargo,
    "docker": _check_docker,
}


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
