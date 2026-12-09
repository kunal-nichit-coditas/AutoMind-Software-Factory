"""Station 4: run the tests with pytest, in a separate process with a time limit."""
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


def run_tests(run: Run, attempt: int, timeout: int = config.PYTEST_TIMEOUT) -> TestResult:
    run.log.emit("station_started", station="test", attempt=attempt)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            cwd=run.app_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        output = proc.stdout + proc.stderr
        passed = _count(r"(\d+) passed", output)
        failed = _count(r"(\d+) (?:failed|error)", output)
        ok = proc.returncode == 0 and passed > 0
    except subprocess.TimeoutExpired:
        output, passed, failed, ok = f"TIMEOUT after {timeout}s", 0, 0, False
    file = run.save(f"05-test-attempt-{attempt}.txt", output)
    run.log.emit("tests_result", attempt=attempt, ok=ok, passed=passed, failed=failed, file=file)
    run.log.emit("station_finished", station="test", status="passed" if ok else "failed")
    return TestResult(ok, passed, failed, output, file)


def _count(pattern: str, text: str) -> int:
    """Sum every number matched by the pattern (pytest prints e.g. '1 failed, 2 errors')."""
    return sum(int(n) for n in re.findall(pattern, text))
