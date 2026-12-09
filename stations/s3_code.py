"""Station 3: write the program and its tests (or fix the program when tests fail)."""
from pathlib import PurePosixPath

import files
from runctx import Run

SYSTEM = """You are a Python developer. Write the program and its tests from the spec and plan.

Reply with files only, in exactly this format, every file complete (never a diff or a fragment):
=== FILE: relative/path.py ===
<full file content>

Rules:
- Standard library only. No third-party packages.
- main.py is the entry point. It must import with no side effects and end with:
  if __name__ == "__main__":
      main()
- Put the logic in functions that take arguments and return values. Use input() and print() only inside main().
- Write tests in test_*.py files at the app root. They import from the app's modules (for example: from main import add).
- Tests never call input(), never wait on the user, and are deterministic (no real clock, no unseeded randomness).
- Cover every acceptance criterion in the spec with at least one test."""

FIX_INSTRUCTION = (
    "The tests failed. You may not change test files; change the program so the tests pass. "
    "Reply with the full program files again, in the same format."
)


PYTEST_CONFIG_FILES = {"conftest.py", "pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml"}


def write_code(run: Run, spec: str, plan: str, attempt: int, feedback: str | None = None) -> list[str]:
    """Ask the coder for files and write them. With feedback, tests are frozen and source is replaced."""
    run.log.emit("station_started", station="code", attempt=attempt)
    fix_mode = feedback is not None
    prompt = f"Spec:\n{spec}\n\nPlan:\n{plan}\n"
    if fix_mode:
        current = files.read_tree(run.app_dir)  # read before clearing
        prompt += f"\nCurrent files:\n{current}\n\nTest output:\n{feedback}\n\n{FIX_INSTRUCTION}"
    reply = run.call_llm("code", SYSTEM, prompt)
    parsed = files.parse_file_blocks(reply)
    refused: list[str] = []
    if fix_mode:
        # Fix mode: no test files at all (new ones could weaken the suite) and no pytest config.
        for name in list(parsed):
            if files.is_test_file(name):
                run.log.emit("decision", text=f"refused to overwrite frozen test {name}")
            elif PurePosixPath(name.replace("\\", "/")).name in PYTEST_CONFIG_FILES:
                run.log.emit("decision", text=f"refused pytest config file {name} in fix mode")
            else:
                continue
            refused.append(name)
            del parsed[name]
        if parsed:
            files.clear_source_files(run.app_dir)
    written, refused_by_files = files.write_files(run.app_dir, parsed, freeze_tests=fix_mode)
    refused += refused_by_files
    run.log.emit("files_written", station="code", written=written, refused=refused)
    if not parsed:
        run.log.emit("decision", text="coder returned no files")
        run.log.emit("station_finished", station="code", status="failed")
        return []
    run.log.emit("station_finished", station="code", status="passed")
    return written
