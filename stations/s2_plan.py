"""Station 2: turn the spec into a build plan."""
from runctx import Run

SYSTEM = """You are a software architect. Turn the spec into a concrete plan that a developer can follow without guessing.

Write the plan in Markdown with these parts:
1. File list: always main.py, plus one or more test_*.py files. All files live at the app root (no subfolders).
2. Functions per file: for each function, its signature and a one-line purpose.
3. Test table: a table mapping every acceptance criterion (AC1, AC2, ...) to the test function that covers it. Every AC must appear.

Design rule: keep logic and input/output apart. All logic lives in functions that take arguments and return values. input() and print() appear only inside main(). This way tests call the logic functions directly and never wait for keyboard input.

main.py must end with: if __name__ == "__main__": main()
Importing main.py must have no side effects (tests do `from main import ...`), so nothing runs at import time except definitions.

Use the Python standard library only. Do not write the code itself.\n\nReply with the plan only: no preamble, no wrapping code fence."""


def make_plan(run: Run, spec: str) -> str:
    """Write the plan for the spec and save it as 03-plan.md."""
    run.log.emit("station_started", station="plan", attempt=1)
    plan = run.call_llm("plan", SYSTEM, f"Spec:\n{spec}\n")
    run.save("03-plan.md", plan)
    run.log.emit("station_finished", station="plan", status="passed")
    return plan
