"""Station 4: run the tests with pytest, in a separate process with a time limit."""
import os
import re
import subprocess
import sys
from dataclasses import dataclass

import config
from runctx import Run


@dataclass
class TestResult:
    __test__ = False  # not a pytest test class
    ok: bool
    passed: int
    failed: int
    output: str
    file: str
    timed_out: bool = False


def run_tests(run: Run, attempt: int, timeout: int = config.PYTEST_TIMEOUT) -> TestResult:
    run.log.emit("station_started", station="test", attempt=attempt)
    # An ini file outside app/ stops pytest from finding the factory's own pytest.ini in a parent folder.
    ini = run.run_dir / "pytest-run.ini"
    ini.write_text("[pytest]\n", encoding="utf-8", newline="\n")
    # Generated code never needs the API key, so it does not get it (the name is matched in any case).
    env = {name: value for name, value in os.environ.items() if name.lower() != config.API_KEY_NAME.lower()}
    timed_out = False
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "-c", str(ini), "--rootdir", str(run.app_dir)],
            cwd=run.app_dir, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        output = proc.stdout + proc.stderr
        summary = _summary_line(output)
        passed = _count(r"(\d+) passed", summary)
        failed = _count(r"(\d+) (?:failed|error)", summary)
        ok = proc.returncode == 0 and passed > 0
    except subprocess.TimeoutExpired:
        output, passed, failed, ok, timed_out = f"TIMEOUT after {timeout}s", 0, 0, False, True
    file = run.save(f"05-test-attempt-{attempt}.txt", output)
    run.log.emit("tests_result", attempt=attempt, ok=ok, passed=passed, failed=failed, timed_out=timed_out, file=file)
    run.log.emit("station_finished", station="test", status="passed" if ok else "failed")
    return TestResult(ok, passed, failed, output, file, timed_out)


def _count(pattern: str, text: str) -> int:
    """Sum every number matched by the pattern (pytest prints e.g. '1 failed, 2 errors')."""
    return sum(int(n) for n in re.findall(pattern, text))


def _summary_line(output: str) -> str:
    """The last pytest summary line (the one ending in 'in 0.12s'); test output above it is ignored."""
    lines = [l for l in output.splitlines() if re.search(r"\bin \d+(\.\d+)?s\b", l)]
    return lines[-1] if lines else ""
